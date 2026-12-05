from collections import defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import isfinite

from cha_bagan.domain.models import FixtureBundle

_ALLOWED_EXCLUSIONS = frozenset({"canary", "mesh_rejected", "retry_attempt"})
_DEFAULT_EXCLUSIONS = ("canary", "mesh_rejected", "retry_attempt")
_METASTABLE_DESCRIPTION = (
    "Hold temporary load-shedding / retry-budget cap to drain metastable retry storm; do not loop rollback."
)


def _exclusions(attempt_number: int, is_canary: bool, mesh_rejected: bool) -> frozenset[str]:
    return frozenset(
        rule for rule, matches in (
            ("canary", is_canary),
            ("mesh_rejected", mesh_rejected),
            ("retry_attempt", attempt_number > 1),
        ) if matches
    )


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _nearest_rank(sorted_values: list[float], percentile: int) -> float:
    rank = (percentile * len(sorted_values) + 99) // 100
    index = max(0, min(len(sorted_values) - 1, rank - 1))
    return float(sorted_values[index])


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def evaluate_latency_sli(bundle: FixtureBundle, config: dict) -> dict:
    enabled = frozenset(config.get("exclusions", _DEFAULT_EXCLUSIONS))
    if not enabled.issubset(_ALLOWED_EXCLUSIONS):
        raise ValueError("Unknown SLI exclusion rule")
    threshold_ms = float(config.get("latency_p99_threshold_ms", 500.0))
    if not isfinite(threshold_ms) or threshold_ms <= 0:
        raise ValueError("Latency threshold must be a positive finite number")
    min_route_requests = int(config.get("low_traffic_min_requests", 20))
    if min_route_requests < 0:
        raise ValueError("low_traffic_min_requests must be non-negative")

    service = config["service"]
    display = config.get("display_window")
    display_start = (
        bundle.end - timedelta(seconds=display["seconds"])
        if isinstance(display, dict) and "seconds" in display
        else bundle.start
    )

    grouped: dict[str, list[float]] = defaultdict(list)
    for row in bundle.requests:
        if row.service != service or not (display_start <= row.timestamp <= bundle.end):
            continue
        if not _exclusions(row.attempt_number, row.is_canary, row.mesh_rejected).isdisjoint(enabled):
            continue
        if not _is_finite_number(row.latency_ms) or row.latency_ms < 0:
            continue
        grouped[row.route].append(float(row.latency_ms))

    routes: dict[str, dict] = {}
    breaching_routes: list[str] = []
    for route in sorted(grouped):
        values = sorted(grouped[route])
        p50_ms = _nearest_rank(values, 50)
        p95_ms = _nearest_rank(values, 95)
        p99_ms = _nearest_rank(values, 99)
        breached = len(values) >= min_route_requests and p99_ms > threshold_ms
        routes[route] = {
            "count": len(values),
            "p50_ms": p50_ms,
            "p95_ms": p95_ms,
            "p99_ms": p99_ms,
            "breached": breached,
        }
        if breached:
            breaching_routes.append(route)

    return {
        "threshold_ms": threshold_ms,
        "breaching_routes": breaching_routes,
        "routes": routes,
        "fired": bool(breaching_routes),
    }


def evaluate_merchant_sli(bundle: FixtureBundle, config: dict) -> dict:
    objective = config["objective"]
    if not _is_finite_number(objective) or not 0 < objective < 1:
        raise ValueError("SLO objective must be between zero and one")
    enabled = frozenset(config.get("exclusions", _DEFAULT_EXCLUSIONS))
    if not enabled.issubset(_ALLOWED_EXCLUSIONS):
        raise ValueError("Unknown SLI exclusion rule")
    min_reqs = int(config.get("merchant_min_requests", config.get("low_traffic_min_requests", 20)))
    service = config.get("service")

    totals: dict[str, dict[str, int | float]] = {}
    for event in bundle.records.get("metric", []):
        name = event.get("name")
        labels = event.get("labels")
        if name not in ("http_requests_total", "http_requests_errors_total") or not isinstance(labels, dict):
            continue
        merchant_id = labels.get("merchant_id")
        if not isinstance(merchant_id, str) or not merchant_id.strip():
            continue
        if service is not None and "service" in labels and labels.get("service") != service:
            continue
        attempt = labels.get("attempt_number", 1)
        is_canary = labels.get("is_canary", False)
        mesh_rejected = labels.get("mesh_rejected", False)
        if type(attempt) is not int or attempt < 1 or type(is_canary) is not bool or type(mesh_rejected) is not bool:
            continue
        if not _exclusions(attempt, is_canary, mesh_rejected).isdisjoint(enabled):
            continue
        value = event.get("value")
        if not _is_finite_number(value) or value < 0:
            continue
        bucket = totals.setdefault(merchant_id, {})
        bucket[name] = bucket.get(name, 0) + value

    merchants: dict[str, dict] = {}
    breaching_merchants: list[str] = []
    for merchant_id in sorted(totals):
        bucket = totals[merchant_id]
        has_total = "http_requests_total" in bucket
        has_errors = "http_requests_errors_total" in bucket
        if not (has_total and has_errors):
            merchants[merchant_id] = {
                "count": bucket.get("http_requests_total", 0),
                "errors": bucket.get("http_requests_errors_total"),
                "error_rate": None,
                "availability": None,
                "breached": False,
                "status": "INCOMPLETE_METRICS",
            }
            continue
        count = bucket["http_requests_total"]
        errors = bucket["http_requests_errors_total"]
        if count > 0:
            clamped_errors = min(errors, count)
            error_rate: float | None = clamped_errors / count
            availability: float | None = (count - clamped_errors) / count
        else:
            error_rate = None
            availability = None
        breached = count >= min_reqs and availability is not None and availability < objective
        merchants[merchant_id] = {
            "count": count,
            "errors": errors,
            "error_rate": error_rate,
            "availability": availability,
            "breached": breached,
            "status": "AVAILABLE",
        }
        if breached:
            breaching_merchants.append(merchant_id)

    return {
        "merchants": merchants,
        "breaching_merchants": breaching_merchants,
    }


def detect_scrape_gap(bundle: FixtureBundle, max_gap_seconds: int = 30) -> dict:
    if max_gap_seconds <= 0:
        raise ValueError("max_gap_seconds must be positive")

    total_seconds = max(0, int((bundle.end - bundle.start).total_seconds()))
    observed_offsets = sorted({
        int((row.timestamp - bundle.start).total_seconds())
        for row in bundle.requests
        if bundle.start <= row.timestamp < bundle.end
    })

    gap_windows: list[dict] = []
    max_missing_seconds = 0

    def _record_missing_span(start_offset: int, end_offset: int) -> None:
        nonlocal max_missing_seconds
        duration = end_offset - start_offset
        if duration <= 0:
            return
        max_missing_seconds = max(max_missing_seconds, duration)
        if duration >= max_gap_seconds:
            gap_windows.append({
                "start": (bundle.start + timedelta(seconds=start_offset)).isoformat(),
                "end": (bundle.start + timedelta(seconds=end_offset)).isoformat(),
                "duration_seconds": duration,
                "source": "request_timestamps",
            })

    metric_events = bundle.records.get("metric", [])
    has_healthy_up = any(
        event.get("name") == "up" and _is_finite_number(event.get("value")) and event["value"] == 1
        for event in metric_events
    )

    if total_seconds > 0 and not has_healthy_up:
        if not observed_offsets:
            _record_missing_span(0, total_seconds)
        else:
            _record_missing_span(0, observed_offsets[0])
            for prev_offset, curr_offset in pairwise(observed_offsets):
                _record_missing_span(prev_offset + 1, curr_offset)
            _record_missing_span(observed_offsets[-1] + 1, total_seconds)

    up_zero_aware: list[tuple[datetime, datetime]] = []
    up_zero_naive: list[tuple[datetime, datetime]] = []
    for event in bundle.records.get("metric", []):
        name = event.get("name")
        value = event.get("value")
        if name == "up" and _is_finite_number(value) and value == 0:
            win_start = _parse_iso(event.get("window_start"))
            win_end = _parse_iso(event.get("window_end"))
            if win_start and win_end and (win_start.tzinfo is None) == (win_end.tzinfo is None) and win_end > win_start:
                (up_zero_naive if win_start.tzinfo is None else up_zero_aware).append((win_start, win_end))
            else:
                raw_dur = event.get("duration_seconds")
                duration = int(raw_dur) if _is_finite_number(raw_dur) and raw_dur >= 0 else 0
                max_missing_seconds = max(max_missing_seconds, duration)
                gap_windows.append({
                    "start": event.get("window_start") or event.get("timestamp") or bundle.start.isoformat(),
                    "end": event.get("window_end") or bundle.end.isoformat(),
                    "duration_seconds": duration,
                    "source": "up_metric",
                })
        elif name == "scrape_gap":
            win_start = _parse_iso(event.get("window_start"))
            win_end = _parse_iso(event.get("window_end"))
            if win_start and win_end and (win_start.tzinfo is None) == (win_end.tzinfo is None) and win_end > win_start:
                duration = int((win_end - win_start).total_seconds())
                start_iso, end_iso = win_start.isoformat(), win_end.isoformat()
            elif _is_finite_number(value) and value > 0:
                duration = int(value)
                start_iso, end_iso = bundle.start.isoformat(), bundle.end.isoformat()
            else:
                continue
            max_missing_seconds = max(max_missing_seconds, duration)
            if duration >= max_gap_seconds:
                gap_windows.append({
                    "start": start_iso,
                    "end": end_iso,
                    "duration_seconds": duration,
                    "source": "scrape_gap",
                })

    for interval_group in (up_zero_aware, up_zero_naive):
        for start_dt, end_dt in _merge_intervals(interval_group):
            duration = int((end_dt - start_dt).total_seconds())
            max_missing_seconds = max(max_missing_seconds, duration)
            gap_windows.append({
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "duration_seconds": duration,
                "source": "up_metric",
            })

    gap_windows.sort(key=lambda item: (str(item["start"]), str(item["end"]), item["source"]))
    has_gap = bool(gap_windows)
    return {
        "has_gap": has_gap,
        "max_missing_seconds": max_missing_seconds,
        "gap_windows": gap_windows,
        "no_data_alert": has_gap,
    }


def evaluate_verification_hold(
    incident: dict,
    post_bundle: FixtureBundle,
    post_slo: dict,
    action_at: datetime,
    hold_seconds: int = 60,
) -> dict:
    plan = incident.get("plan") or {}
    diff = plan.get("diff") or []
    readback = (incident.get("_target") or {}).get("fields") or {}
    attributed = incident.get("attributed_cause") or {}
    cause_type = attributed.get("cause_type")
    attributed_fields = attributed.get("fields") or []

    required_restores: dict[str, object] = {}
    for field in attributed_fields:
        if isinstance(field, dict) and field.get("path") and field.get("before") is not None:
            required_restores[field["path"]] = field["before"]
    for field in diff:
        if isinstance(field, dict) and field.get("path"):
            required_restores[field["path"]] = field.get("restore")

    if required_restores:
        cause_removed = all(
            path in readback and readback[path] == expected_value
            for path, expected_value in required_restores.items()
        )
    elif cause_type == "replica_fault" or not readback:
        has_crashing_pod = any(
            metric.get("name") == "kube_pod_container_status_waiting_reason"
            and _is_finite_number(metric.get("value"))
            and metric["value"] > 0
            for metric in post_bundle.records.get("metric", [])
        )
        cause_removed = not has_crashing_pod
    else:
        cause_removed = False

    post_action = post_bundle.start >= action_at
    is_live = post_bundle.provenance.get("source_profile") in ("live_otel", "otlp_direct", "synthetic_otlp")
    sli = post_slo["sli"]
    if post_bundle.request_counts is not None:
        hold_elapsed_seconds = sli["continuous_coverage_seconds"]
    elif is_live:
        req_times = [r.timestamp for r in post_bundle.requests if r.timestamp >= action_at]
        hold_elapsed_seconds = (max(req_times) - min(req_times)).total_seconds() if len(req_times) >= 2 else 0.0
    else:
        hold_elapsed_seconds = (post_bundle.end - post_bundle.start).total_seconds()
    hold_satisfied = hold_elapsed_seconds >= hold_seconds

    objective = sli["objective"]
    observed = sli["edge"]["availability"]
    coverage_ok = sli["coverage_status"] == "AVAILABLE"
    if is_live:
        coverage_ok = (sli.get("measurement_basis") == "observed_counters"
                       and not post_bundle.provenance.get("degraded_mode")
                       and sli["edge"]["count"] >= 5 and hold_satisfied)

    affected_routes = incident["impact"]["routes"]
    observed_routes = post_slo["impact"]["eligible_routes"]
    recovery_failures = post_slo["impact"]["routes"]
    if affected_routes:
        affected_routes_observed = all(route in observed_routes for route in affected_routes)
        routes_healthy = affected_routes_observed and all(
            observed_routes[route] > 0
            and (observed_routes[route] - recovery_failures.get(route, 0)) / observed_routes[route] >= objective
            for route in affected_routes
        )
    else:
        affected_routes_observed = bool(observed_routes)
        routes_healthy = coverage_ok and observed is not None and observed >= objective

    orig_sli = incident.get("sli") or {}
    orig_latency_fired = bool((orig_sli.get("latency") or {}).get("fired"))
    orig_merchants = list((orig_sli.get("merchant") or {}).get("breaching_merchants") or ())
    post_latency = sli.get("latency") or {}
    post_merchant = sli.get("merchant") or {}
    latency_recovered = (not orig_latency_fired) or (not bool(post_latency.get("fired")))
    merchant_recovered = (not orig_merchants) or not any(
        m in (post_merchant.get("breaching_merchants") or ()) for m in orig_merchants
    )

    symptom_resolved = (
        post_action
        and hold_satisfied
        and routes_healthy
        and coverage_ok
        and observed is not None
        and observed >= objective
        and latency_recovered
        and merchant_recovered
    )
    verified = cause_removed and symptom_resolved

    post_impact = post_slo["impact"]
    retry_attempts = post_impact.get("retry_attempts", 0)
    load_amp = post_impact.get("load_amplification_factor")
    metastable_storm = (
        cause_removed
        and not symptom_resolved
        and (retry_attempts > 0 or (load_amp is not None and load_amp > 1.05))
    )
    recommended_action = (
        {"level": "load_shed", "held": True, "description": _METASTABLE_DESCRIPTION}
        if metastable_storm
        else None
    )

    return {
        "verified": verified,
        "cause_removed": cause_removed,
        "symptom_resolved": symptom_resolved,
        "latency_recovered": latency_recovered,
        "merchant_recovered": merchant_recovered,
        "post_action_observations": post_action,
        "hold_satisfied": hold_satisfied,
        "hold_elapsed_seconds": hold_elapsed_seconds,
        "metastable_storm": metastable_storm,
        "recommended_action": recommended_action,
        "availability": observed,
        "objective": objective,
        "affected_routes_observed": affected_routes_observed,
        "observed_requests": sli["edge"]["count"],
        "coverage_ok": coverage_ok,
    }
