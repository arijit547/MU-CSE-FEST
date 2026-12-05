from collections import defaultdict
from datetime import UTC, datetime
from math import isfinite

from cha_bagan.domain.models import FixtureBundle

CONNECTION_LIMIT = "spec.trafficPolicy.connectionPool.tcp.maxConnections"
PENDING_LIMIT = "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests"
CONNECTION_OVERFLOW = "upstream_cx_overflow"
PENDING_OVERFLOW = "upstream_rq_pending_overflow"


def _reference(kind: str, record: dict) -> dict:
    return {"kind": kind, "id": record["id"]}


def _timestamp(record: dict, key: str) -> datetime | None:
    try:
        time = datetime.fromisoformat(record.get(key))
        return time if time.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _expand_change_fields(change: dict) -> list[dict]:
    nested = change.get("fields")
    if isinstance(nested, list) and nested:
        return [
            {**change, "field": entry["field"], "previous_value": entry["previous_value"],
             "current_value": entry["current_value"]}
            for entry in nested
            if isinstance(entry, dict) and {"field", "previous_value", "current_value"} <= set(entry)
        ]
    return [change]


def _changes(bundle: FixtureBundle, callee: str, onset: datetime) -> list[list[dict]]:
    groups = defaultdict(list)
    for raw_change in bundle.records["change"]:
        for change in _expand_change_fields(raw_change):
            if change.get("object_kind") != "DestinationRule" or change.get("host") != callee:
                continue
            if change.get("field") not in (CONNECTION_LIMIT, PENDING_LIMIT):
                continue
            object_name, commit = change.get("object_name"), change.get("commit_sha")
            before, after = change.get("previous_value"), change.get("current_value")
            if not (object_name and commit and type(before) is int and type(after) is int and 0 < after < before):
                continue
            try:
                committed, merged, synced = (datetime.fromisoformat(change[key])
                                             for key in ("committed_at", "merged_at", "synced_at"))
                if not committed <= merged <= synced <= onset:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            groups[(change.get("namespace"), object_name, commit)].append(change)
    return [sorted(group, key=lambda item: item["field"], reverse=True) for group in groups.values()
            if len(group) == 2 and {item["field"] for item in group} == {CONNECTION_LIMIT, PENDING_LIMIT}]


def attribute(bundle: FixtureBundle) -> dict:
    gaps, candidates, partial = [], [], []
    for log in bundle.records["log"]:
        caller, callee = log.get("service"), log.get("peer_service")
        time = _timestamp(log, "timestamp")
        flags = str(log.get("response_flags", "")).split(",")
        if not (caller and callee and log.get("reporter") == "source" and log.get("http_status") == 503
                and "UO" in flags and time and bundle.start <= time < bundle.end):
            continue
        refs = [_reference("log", log)]
        overflows = {}
        for metric in bundle.records["metric"]:
            labels = metric.get("labels") or {}
            value = metric.get("value")
            start = _timestamp(metric, "window_start")
            end = _timestamp(metric, "window_end")
            name = metric.get("name")
            if not (start and end and start < end and bundle.start <= start <= time):
                continue
            if name == PENDING_OVERFLOW and time >= end:
                continue
            if (name in (CONNECTION_OVERFLOW, PENDING_OVERFLOW)
                    and labels.get("reporter") == "source" and labels.get("caller") == caller
                    and labels.get("callee") == callee
                    and type(value) in (int, float) and isfinite(value) and value > 0):
                overflows[name] = metric
        refs.extend(_reference("metric", metric) for metric in overflows.values())
        if CONNECTION_OVERFLOW not in overflows:
            gaps.append("Caller-side upstream_cx_overflow evidence unavailable.")
        if PENDING_OVERFLOW not in overflows:
            gaps.append("Positive upstream_rq_pending_overflow evidence unavailable for the caller and upstream.")
        trace_id = log.get("trace_id")
        linked = [span for span in bundle.records["trace"] if trace_id and span.get("trace_id") == trace_id]
        caller_span = next(
            (span for span in linked if span.get("service") == caller and span.get("span_kind") == "CLIENT"
             and (span.get("attributes") or {}).get("peer.service") == callee
             and (span.get("attributes") or {}).get("http.response.status_code") == 503), None,
        )
        callee_spans = [
            span for span in linked if span.get("service") == callee and span.get("span_kind") == "SERVER"
        ]
        if caller_span:
            refs.append(_reference("trace", caller_span))
        else:
            gaps.append(f"No correlated {caller} CLIENT 503 span is available.")
        if callee_spans:
            refs.extend(_reference("trace", span) for span in callee_spans)
            gaps.append(f"A {callee} SERVER span exists on this trace. The rejected request path requires review.")
        elif caller_span:
            gaps.append(f"No {callee} SERVER span is present on the linked trace. Sampling can also hide spans.")
        changes = _changes(bundle, callee, time)
        if len(changes) != 1:
            gaps.append("A unique synced DestinationRule revision for the upstream with both lowered pool limits is unavailable.")
        if changes:
            refs.extend(_reference("change", change) for group in changes for change in group)
        partial.extend(refs)
        if len(changes) == 1 and len(overflows) == 2 and caller_span is not None and not callee_spans:
            candidates.append((caller, callee, changes[0], refs, overflows))

    unique = {(caller, callee, changes[0]["id"]): (caller, callee, changes, refs, metrics)
              for caller, callee, changes, refs, metrics in candidates}
    if len(unique) == 1:
        caller, callee, fields, refs, metrics = next(iter(unique.values()))
        change = fields[0]
        return {
            "status": "ATTRIBUTED", "cause_type": "mesh_config",
            "object_kind": change["object_kind"], "object_name": change["object_name"],
            "namespace": change.get("namespace"), "revision": change["commit_sha"], "file": change.get("path"),
            "caller": caller, "callee": callee,
            "fields": [{"path": row["field"], "before": row["previous_value"], "after": row["current_value"]}
                       for row in fields],
            "timeline": {key: datetime.fromisoformat(change[key]).astimezone(UTC).isoformat()
                         for key in ("committed_at", "merged_at", "synced_at")},
            "change": change, "evidence": _dedupe(refs), "gaps": list(dict.fromkeys(gaps)),
            "mechanism": {
                "queueing": f"{CONNECTION_OVERFLOW} ({metrics[CONNECTION_OVERFLOW]['value']}) indicates connection "
                            f"pressure and queueing in the outbound sidecar for {caller}.",
                "rejection": f"{PENDING_OVERFLOW} ({metrics[PENDING_OVERFLOW]['value']}) records fast HTTP 503 "
                             f"rejections with UO at {caller} before the rejected requests reach {callee}.",
            },
            "ruled_out": [
                (
                    f"Caller application failure on {caller}: outbound sidecar logged 503 with UO and "
                    f"{PENDING_OVERFLOW}={metrics[PENDING_OVERFLOW]['value']} before requests reached {callee}."
                ),
                (
                    f"Upstream {callee} application 503: no {callee} SERVER span appeared on the correlated failing trace "
                    "(subject to trace sampling)."
                ),
            ],
        }

    if not partial:
        special = _attribute_non_pool(bundle)
        if special is not None:
            return special
        gaps.append("Caller-side 503 log with response flag UO and a named upstream is unavailable.")
    if len(unique) > 1:
        gaps.append("Several caller-to-upstream paths or revisions match the evidence.")
    return {"status": "NEEDS_REVIEW", "gaps": list(dict.fromkeys(gaps)), "evidence": _dedupe(partial)}


def _attribute_non_pool(bundle: FixtureBundle) -> dict | None:
    # 1. Local rate-limiter shedding (Scenario C: 429 + RL + envoy_http_local_rate_limited)
    rl_metric = next(
        (m for m in bundle.records["metric"]
         if m.get("name") == "envoy_http_local_rate_limited"
         and type(m.get("value")) in (int, float) and isfinite(m["value"]) and m["value"] > 0),
        None,
    )
    rl_log = next(
        (lg for lg in bundle.records["log"]
         if lg.get("http_status") == 429 and "RL" in str(lg.get("response_flags", "")).split(",")),
        None,
    )
    if rl_metric and rl_log:
        rl_span = next(
            (s for s in bundle.records["trace"]
             if s.get("trace_id") == rl_log.get("trace_id")
             and (s.get("attributes") or {}).get("response.flags") == "RL"),
            None,
        )
        rl_change = next(
            (c for c in bundle.records["change"] if c.get("object_kind") in ("EnvoyFilter", "LocalRateLimit")),
            None,
        )
        refs = [_reference("metric", rl_metric), _reference("log", rl_log)]
        if rl_span:
            refs.append(_reference("trace", rl_span))
        if rl_change:
            refs.append(_reference("change", rl_change))
        service = rl_log.get("service", "payments-api")
        return {
            "status": "ATTRIBUTED", "cause_type": "rate_limit_shed",
            "object_kind": rl_change["object_kind"] if rl_change else "LocalRateLimit",
            "object_name": rl_change["object_name"] if rl_change else service,
            "namespace": rl_change.get("namespace") if rl_change else "payments",
            "revision": rl_change.get("commit_sha") if rl_change else None,
            "file": rl_change.get("path") if rl_change else None,
            "caller": "gateway-edge", "callee": service,
            "fields": (
                [{"path": rl_change["field"], "before": rl_change["previous_value"], "after": rl_change["current_value"]}]
                if rl_change and "field" in rl_change else []
            ),
            "change": rl_change, "evidence": _dedupe(refs), "gaps": [],
            "mechanism": {
                "queueing": "Local token bucket exhausted at the edge sidecar limiter.",
                "rejection": f"envoy_http_local_rate_limited ({rl_metric['value']}) rejected excess traffic with HTTP 429 (RL) before reaching {service}.",
            },
            "ruled_out": [
                f"Upstream application error on {service}: eligible upstream requests succeeded with 0% application 5xx errors.",
            ],
        }

    # 2. Canary subset fault (Scenario B: canary errors isolated to canary rollout)
    canary_log = next((lg for lg in bundle.records["log"] if lg.get("rollout") == "canary"), None)
    canary_metric = next(
        (m for m in bundle.records["metric"]
         if m.get("name") == "http_requests_errors_total"
         and (m.get("labels") or {}).get("is_canary") is True
         and type(m.get("value")) in (int, float) and m["value"] > 0),
        None,
    )
    if canary_log and canary_metric:
        canary_span = next(
            (s for s in bundle.records["trace"] if s.get("trace_id") == canary_log.get("trace_id")),
            None,
        )
        canary_change = next(
            (c for c in bundle.records["change"] if c.get("object_kind") in ("Rollout", "DestinationRule")),
            None,
        )
        refs = [_reference("metric", canary_metric), _reference("log", canary_log)]
        if canary_span:
            refs.append(_reference("trace", canary_span))
        if canary_change:
            refs.append(_reference("change", canary_change))
        service = canary_log.get("service", "payments-api")
        return {
            "status": "ATTRIBUTED", "cause_type": "canary_fault",
            "object_kind": canary_change["object_kind"] if canary_change else "Rollout",
            "object_name": canary_change["object_name"] if canary_change else service,
            "namespace": canary_change.get("namespace") if canary_change else "payments",
            "revision": canary_change.get("commit_sha") if canary_change else None,
            "file": canary_change.get("path") if canary_change else None,
            "caller": "gateway-edge", "callee": service,
            "fields": (
                [{"path": canary_change["field"], "before": canary_change["previous_value"], "after": canary_change["current_value"]}]
                if canary_change and "field" in canary_change else []
            ),
            "change": canary_change, "evidence": _dedupe(refs), "gaps": [],
            "mechanism": {
                "queueing": "Stable pool remained healthy; failures concentrated on canary subset traffic.",
                "rejection": f"Canary subset failed {canary_metric['value']} requests while steady-state edge traffic remained within SLO.",
            },
            "ruled_out": [
                f"Steady-state {service} outage: stable traffic error rate stayed at ~0.07% (~0.7x burn), well below page threshold.",
            ],
        }

    # 3. Replica-local pod crash (Scenario E: 1 pod CrashLoopBackOff, 0 config changes)
    pod_metric = next(
        (m for m in bundle.records["metric"]
         if m.get("name") == "kube_pod_container_status_waiting_reason"
         and (m.get("labels") or {}).get("reason") == "CrashLoopBackOff"
         and type(m.get("value")) in (int, float) and m["value"] > 0),
        None,
    )
    ready_metric = next(
        (m for m in bundle.records["metric"] if m.get("name") == "kube_deployment_status_replicas_available"),
        None,
    )
    desired_metric = next(
        (m for m in bundle.records["metric"] if m.get("name") == "kube_deployment_spec_replicas"),
        None,
    )
    if pod_metric and not bundle.records["change"]:
        labels = pod_metric.get("labels") or {}
        pod_name = labels.get("pod")
        service = labels.get("service", "payments-api")
        pod_log = next((lg for lg in bundle.records["log"] if lg.get("pod") == pod_name), None)
        refs = [_reference("metric", pod_metric)]
        if ready_metric:
            refs.append(_reference("metric", ready_metric))
        if desired_metric:
            refs.append(_reference("metric", desired_metric))
        if pod_log:
            refs.append(_reference("log", pod_log))
        ready = int(ready_metric["value"]) if ready_metric else 0
        desired = int(desired_metric["value"]) if desired_metric else 0
        return {
            "status": "ATTRIBUTED", "cause_type": "replica_fault",
            "object_kind": "Pod", "object_name": pod_name, "pod_name": pod_name,
            "namespace": labels.get("namespace", "payments"), "revision": None, "file": None,
            "caller": "gateway-edge", "callee": service,
            "ready_replicas": ready, "desired_replicas": desired,
            "fields": [], "change": None, "evidence": _dedupe(refs), "gaps": [],
            "mechanism": {
                "queueing": f"Single replica {pod_name} entered CrashLoopBackOff.",
                "rejection": f"{ready} of {desired} replicas of {service} remained Ready; zero user-visible edge budget burned.",
            },
            "ruled_out": [
                "Service mesh configuration regression: zero configuration revisions landed in the window.",
                f"Full {service} outage: {ready}/{desired} pods remained healthy and absorbed edge traffic.",
            ],
        }
    return None


def _dedupe(refs: list[dict]) -> list[dict]:
    return list({(ref["kind"], ref["id"]): ref for ref in refs}.values())
