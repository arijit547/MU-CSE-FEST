from collections import Counter
from datetime import datetime, timedelta
from math import isfinite

from cha_bagan.domain.models import FixtureBundle


def _summary(total: int, errors: int) -> dict:
    return {
        "count": total, "errors": errors, "error_rate": errors / total if total else None,
        "availability": (total - errors) / total if total else None,
    }


def _exclusions(attempt_number: int, is_canary: bool, mesh_rejected: bool) -> frozenset[str]:
    return frozenset(
        rule for rule, matches in (
            ("canary", is_canary), ("mesh_rejected", mesh_rejected), ("retry_attempt", attempt_number > 1)
        ) if matches
    )


def _population(groups: dict, enabled: frozenset) -> dict:
    total = errors = 0
    for (flags, failed), count in groups.items():
        if flags.isdisjoint(enabled):
            total += count
            errors += count if failed else 0
    return _summary(total, errors)


def _metrics(bundle: FixtureBundle, start, config: dict, enabled: frozenset) -> dict | None:
    buckets: dict = {}
    for event in bundle.records["metric"]:
        name = event.get("name")
        labels = event.get("labels")
        if (name not in ("http_requests_total", "http_requests_errors_total")
                or not isinstance(labels, dict) or labels.get("service") != config["service"]):
            continue
        try:
            win_start = datetime.fromisoformat(event["window_start"])
            win_end = datetime.fromisoformat(event["window_end"])
        except (KeyError, TypeError, ValueError):
            continue
        if win_start.tzinfo is None or win_end.tzinfo is None or win_start != start or win_end != bundle.end:
            continue
        attempt, is_canary, mesh_rejected = (
            labels.get("attempt_number"), labels.get("is_canary"), labels.get("mesh_rejected"),
        )
        value = event.get("value")
        if (type(attempt) is not int or attempt < 1
                or type(is_canary) is not bool or type(mesh_rejected) is not bool
                or type(value) not in (int, float) or not isfinite(value) or value < 0):
            continue
        flags = _exclusions(attempt, is_canary, mesh_rejected)
        bucket = buckets.setdefault(flags, {})
        bucket[name] = bucket.get(name, 0) + value
    if not buckets or any(set(bucket) != {"http_requests_total", "http_requests_errors_total"}
                          for bucket in buckets.values()):
        return None
    groups = {}
    for flags, bucket in buckets.items():
        errors = bucket["http_requests_errors_total"]
        total = bucket["http_requests_total"]
        if not 0 <= errors <= total:
            return None
        groups[(flags, True)] = errors
        groups[(flags, False)] = total - errors
    return _population(groups, enabled)


def _coverage(intervals: list[tuple[datetime, datetime]]) -> tuple[float, float]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    lengths = [(end - start).total_seconds() for start, end in merged]
    return sum(lengths), max(lengths, default=0)


def evaluate(bundle: FixtureBundle, config: dict) -> dict:
    enabled = frozenset(config["exclusions"])
    if not enabled.issubset({"canary", "mesh_rejected", "retry_attempt"}):
        raise ValueError("Unknown SLI exclusion rule")
    objective = config["objective"]
    if not 0 < objective < 1:
        raise ValueError("SLO objective must be between zero and one")
    allowed_error = 1 - objective
    display = config["display_window"]
    display_start = bundle.end - timedelta(seconds=display["seconds"])
    is_edge_service = config["service"] in config["edge_services"]
    groups: Counter = Counter()
    traffic: Counter = Counter()
    edge: Counter = Counter()
    failures: Counter = Counter()
    impacted_routes: Counter = Counter()
    eligible_routes: Counter = Counter()
    measured = bundle.request_counts is not None
    counts = bundle.request_counts or ()
    sampled = bundle.provenance.get("source_profile") in ("live_otel", "otlp_direct", "synthetic_otlp") and not measured
    for row in (() if measured else bundle.requests):
        if row.service != config["service"]:
            continue
        flags = _exclusions(row.attempt_number, row.is_canary, row.mesh_rejected)
        failed = row.outcome == "error"
        eligible = is_edge_service and flags.isdisjoint(enabled)
        elapsed = int((bundle.end - row.timestamp).total_seconds())
        traffic[elapsed] += 1
        if eligible:
            edge[elapsed] += 1
            failures[elapsed] += int(failed)
        if row.timestamp >= display_start:
            groups[(flags, failed)] += 1
            if eligible:
                eligible_routes[row.route] += 1
                if failed:
                    impacted_routes[row.route] += 1

    for row in counts:
        if not display_start <= row.start < row.end <= bundle.end:
            continue
        flags = frozenset(row.exclusions)
        groups[(flags, False)] += row.total - row.errors
        groups[(flags, True)] += row.errors
        if row.route and is_edge_service and flags.isdisjoint(enabled):
            eligible_routes[row.route] += row.total
            if row.errors:
                impacted_routes[row.route] += row.errors

    def burn_window(window: dict) -> dict:
        seconds = window["seconds"]
        if measured:
            start = bundle.end - timedelta(seconds=seconds)
            observed = [row for row in counts if start <= row.start < row.end <= bundle.end]
            covered, continuous = _coverage([(row.start, row.end) for row in observed])
            eligible = [row for row in observed if enabled.isdisjoint(row.exclusions)] if is_edge_service else []
            count = sum(row.total for row in eligible)
            errors = sum(row.errors for row in eligible)
        else:
            covered = sum(0 < offset <= seconds for offset in traffic)
            continuous = 0
            count = sum(count for offset, count in edge.items() if 0 < offset <= seconds)
            errors = sum(count for offset, count in failures.items() if 0 < offset <= seconds)
        ready = is_edge_service and not sampled and covered >= seconds and count > 0
        return {
            **window, "covered_seconds": covered, "continuous_seconds": continuous, "count": count, "errors": errors,
            "status": "AVAILABLE" if ready else "COVERAGE_UNAVAILABLE",
            "rate": errors / count / allowed_error if ready else None,
        }

    tiers = []
    for tier in config["tiers"]:
        long, short = burn_window(tier["long"]), burn_window(tier["short"])
        threshold = tier["threshold"]
        fired = all(side["rate"] is not None and side["rate"] >= threshold for side in (long, short))
        tiers.append({**tier, "long": long, "short": short, "fired": fired, "logic": "AND"})
    raw = _population(groups, frozenset())
    selected = _population(groups, enabled) if is_edge_service else _summary(0, 0)
    excluded = {
        rule: {
            "count": sum(count for (flags, _), count in groups.items() if rule in flags),
            "errors": sum(count for (flags, failed), count in groups.items() if rule in flags and failed),
            "without_rule": _population(groups, enabled - {rule}) if is_edge_service else _summary(0, 0),
        } for rule in config["exclusions"]
    }
    for item in excluded.values():
        fallback = item["without_rule"]["availability"]
        current = selected["availability"]
        item["availability_delta_without_rule"] = fallback - current if fallback is not None and current is not None else None

    projected_budget = round(config["expected_requests_per_second"] * config["budget_days"] * 86400 * allowed_error)
    budget_seconds = int(config["budget_days"] * 86400)
    if measured:
        budget_window = burn_window({"seconds": budget_seconds})
        budget_covered, actual_eligible, observed = (budget_window[key] for key in ("covered_seconds", "count", "errors"))
    else:
        budget_covered = sum(0 < offset <= budget_seconds for offset in traffic)
        actual_eligible = sum(count for offset, count in edge.items() if 0 < offset <= budget_seconds)
        observed = sum(failures.values())
    if is_edge_service and budget_seconds > 0 and budget_covered >= budget_seconds and actual_eligible > 0:
        budget_basis = "actual"
        budget_allowed: int | float = actual_eligible * allowed_error
        remaining_budget: int | float = max(0.0, budget_allowed - observed)
        consumed_fraction = observed / budget_allowed if budget_allowed else None
    else:
        budget_basis = "projected"
        budget_allowed = projected_budget
        remaining_budget = max(0, projected_budget - observed)
        consumed_fraction = observed / projected_budget if projected_budget else None
    canary_total = sum(count for (flags, _), count in groups.items() if "canary" in flags)
    canary_errors = sum(count for (flags, failed), count in groups.items() if "canary" in flags and failed)
    shed_count = sum(count for (flags, _), count in groups.items() if "mesh_rejected" in flags)
    retry_attempts = sum(count for (flags, _), count in groups.items() if "retry_attempt" in flags)
    failed_retry_attempts = sum(count for (flags, failed), count in groups.items() if "retry_attempt" in flags and failed)
    non_retry_total = raw["count"] - retry_attempts
    display_coverage = burn_window(display)
    return {
        "sli": {
            "service": config["service"], "objective": objective, "window": display["name"],
            "window_start": display_start.isoformat(), "window_end": bundle.end.isoformat(),
            "raw": raw, "edge": selected, "user_visible_error_rate": selected["error_rate"],
            "metric_edge": None if measured or not is_edge_service else _metrics(bundle, display_start, config, enabled),
            "exclusions": excluded, "unique_excluded": raw["count"] - selected["count"] if is_edge_service else 0,
            "canary_health": _summary(canary_total, canary_errors),
            "rate_limit_shed": {"count": shed_count, "share": shed_count / raw["count"] if raw["count"] else 0.0},
            "coverage_status": display_coverage["status"],
            "continuous_coverage_seconds": display_coverage["continuous_seconds"],
            "measurement_basis": ("observed_counters" if counts else "counters_unavailable") if measured
            else "sampled_observations" if sampled else "request_observations",
        },
        "burn": tiers,
        "budget": {
            "days": config["budget_days"], "assumed_requests_per_second": config["expected_requests_per_second"],
            "budget_basis": budget_basis, "actual_eligible_requests": actual_eligible,
            "failed_requests_allowed": budget_allowed,
            "projected_failed_requests_allowed": projected_budget, "observed_failures": observed,
            "remaining_after_observed_failures": remaining_budget,
            "observed_consumed_fraction": consumed_fraction,
        },
        "impact": {
            "routes": dict(impacted_routes), "eligible_routes": dict(eligible_routes),
            "failed_edge_requests": selected["errors"], "edge_requests": selected["count"],
            "retry_attempts": retry_attempts,
            "attempts_per_failed_request": (
                (selected["errors"] + failed_retry_attempts) / selected["errors"] if selected["errors"] else 0.0
            ),
            "load_amplification_factor": raw["count"] / non_retry_total if non_retry_total > 0 else None,
        },
    }
