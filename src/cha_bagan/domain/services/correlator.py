from collections import defaultdict, deque
from datetime import UTC, datetime
from math import isfinite

from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.services.attribution_engine import (
    CONNECTION_LIMIT,
    CONNECTION_OVERFLOW,
    PENDING_LIMIT,
    PENDING_OVERFLOW,
)

STANDARD_CHANGE_SOURCES = ("git", "gitops", "k8s_audit", "feature_flag")
NON_GIT_SOURCES = ("feature_flag", "k8s_audit")
DEPENDENCY_SATURATION_METRICS = (
    "db_connection_pool_active",
    "db_connection_pool_saturation",
    "external_dependency_pool_exhausted",
)
SLOW_POD_METRICS = (
    "pod_request_duration_p99_ms",
    "http_server_duration_p99_ms",
    "pod_latency_p99_ms",
)
APP_DEPLOY_KINDS = ("Deployment", "Rollout", "StatefulSet", "DaemonSet", "Application", "Pod")
DEFAULT_LATENCY_THRESHOLD_MS = 250.0


def _reference(kind: str, record: dict) -> dict | None:
    record_id = record.get("id")
    return {"kind": kind, "id": record_id} if record_id else None


def _dedupe(refs: list[dict | None]) -> list[dict]:
    unique = {(ref["kind"], ref["id"]): ref for ref in refs if ref is not None}
    return [unique[key] for key in sorted(unique)]


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _positive_number(value: object) -> bool:
    return _finite_number(value) and value > 0


def _timestamp(record: dict, key: str) -> datetime | None:
    raw = record.get(key)
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _change_time(change: dict) -> datetime | None:
    for key in ("synced_at", "applied_at", "timestamp", "updated_at", "committed_at"):
        parsed = _timestamp(change, key)
        if parsed is not None:
            return parsed
    return None


def _parse_flags(raw: object) -> tuple[str, set[str]]:
    text = "" if raw is None else str(raw).strip()
    tokens = {token.strip() for token in text.split(",") if token.strip() and token.strip() != "-"}
    return text, tokens


def _expand_change_fields(change: dict) -> list[dict]:
    nested = change.get("fields")
    if isinstance(nested, list) and nested:
        expanded = [
            {
                **change,
                "field": entry["field"],
                "previous_value": entry["previous_value"],
                "current_value": entry["current_value"],
            }
            for entry in nested
            if isinstance(entry, dict) and {"field", "previous_value", "current_value"} <= set(entry)
        ]
        if expanded:
            return expanded
    return [change]


def _extract_field_diffs(rows: list[dict]) -> list[dict]:
    diffs = []
    for row in rows:
        path = row.get("field") or row.get("flag_name") or row.get("key")
        if path and "previous_value" in row and "current_value" in row:
            diffs.append({
                "path": path,
                "before": row["previous_value"],
                "after": row["current_value"],
            })
    return diffs


def _sources_searched(changes: list[dict]) -> list[str]:
    observed = [
        c.get("source", "git")
        for c in changes
        if isinstance(c.get("source", "git"), str) and c.get("source", "git")
    ]
    return list(dict.fromkeys([*STANDARD_CHANGE_SOURCES, *sorted(set(observed))]))


def _actor_fields(change: dict) -> dict:
    actor_type = change.get("actor_type")
    if actor_type is None and change.get("bot"):
        actor_type = "bot"
    actors = {
        "author": change.get("author"),
        "merger": change.get("merger") or change.get("merged_by"),
        "actor_type": actor_type,
        "service_account": change.get("service_account"),
    }
    if "bot" in change:
        actors["bot"] = change.get("bot")
    return actors


def _has_errors(bundle: FixtureBundle, slo_report: dict | None) -> bool:
    if slo_report:
        sli = slo_report.get("sli") or {}
        if (sli.get("edge") or {}).get("errors", 0) > 0 or (sli.get("raw") or {}).get("errors", 0) > 0:
            return True
    if any(req.outcome == "error" for req in bundle.requests):
        return True
    for log in bundle.records.get("log", []):
        status = log.get("http_status")
        if type(status) is int and status >= 400:
            return True
    for metric in bundle.records.get("metric", []):
        if metric.get("name") == "http_requests_errors_total" and _positive_number(metric.get("value")):
            return True
    return False


def _is_standard_non_pool(bundle: FixtureBundle) -> bool:
    metrics = bundle.records.get("metric", [])
    logs = bundle.records.get("log", [])
    has_rl = any(m.get("name") == "envoy_http_local_rate_limited" and _positive_number(m.get("value")) for m in metrics)
    if has_rl and any(lg.get("http_status") == 429 and "RL" in _parse_flags(lg.get("response_flags"))[1] for lg in logs):
        return True
    has_canary = any(
        m.get("name") == "http_requests_errors_total"
        and (m.get("labels") or {}).get("is_canary") is True
        and _positive_number(m.get("value"))
        for m in metrics
    )
    if has_canary and any(lg.get("rollout") == "canary" for lg in logs):
        return True
    has_crash = any(
        m.get("name") == "kube_pod_container_status_waiting_reason"
        and (m.get("labels") or {}).get("reason") == "CrashLoopBackOff"
        and _positive_number(m.get("value"))
        for m in metrics
    )
    return has_crash and not bundle.records.get("change", [])


def classify_response_signals(bundle: FixtureBundle) -> list[dict]:
    logs = bundle.records.get("log", [])
    trace_reporters: dict[str, set[str]] = defaultdict(set)
    callee_reporters: dict[str, set[str]] = defaultdict(set)
    peer_reporters: dict[str, set[str]] = defaultdict(set)

    for log in logs:
        status = log.get("http_status")
        reporter = log.get("reporter")
        raw_flags, flags = _parse_flags(log.get("response_flags"))
        if type(status) is not int or status < 500 or raw_flags not in ("-", "") or flags:
            continue
        if reporter not in ("source", "destination"):
            continue
        trace_id = log.get("trace_id")
        if trace_id:
            trace_reporters[trace_id].add(reporter)
        callee = (log.get("peer_service") or log.get("service")) if reporter == "source" else log.get("service")
        if callee:
            callee_reporters[callee].add(reporter)
        peer = log.get("peer_service")
        if peer:
            peer_reporters[peer].add(reporter)

    results = []
    for log in logs:
        status = log.get("http_status")
        if type(status) is not int or status < 400:
            continue
        reporter = log.get("reporter")
        raw_flags, flags = _parse_flags(log.get("response_flags"))
        if "UO" in flags and reporter == "source":
            classification = "mesh_pool_overflow"
        elif "RL" in flags and status == 429:
            classification = "local_rate_limit"
        elif "UT" in flags and status == 504:
            classification = "upstream_timeout"
        elif "UH" in flags and reporter == "source":
            classification = "outlier_ejection"
        elif status >= 500 and raw_flags in ("-", "") and not flags and reporter in ("source", "destination"):
            trace_id = log.get("trace_id")
            callee = (log.get("peer_service") or log.get("service")) if reporter == "source" else log.get("service")
            peer = log.get("peer_service")
            both_present = (
                (bool(trace_id) and {"source", "destination"} <= trace_reporters[trace_id])
                or (bool(callee) and {"source", "destination"} <= callee_reporters[callee])
                or (bool(peer) and {"source", "destination"} <= peer_reporters[peer])
            )
            classification = "upstream_application_or_dependency_5xx" if both_present else "unclassified_error"
        else:
            classification = "unclassified_error"

        results.append({
            "log_id": log.get("id"),
            "service": log.get("service"),
            "peer_service": log.get("peer_service"),
            "reporter": reporter,
            "http_status": status,
            "response_flags": raw_flags,
            "classification": classification,
        })
    return results


def _extract_gap_seconds(gap_report: dict | None) -> int | float | None:
    if not gap_report:
        return None
    for key in (
        "gap_seconds",
        "max_missing_seconds",
        "missing_seconds",
        "total_gap_seconds",
        "max_gap_seconds",
    ):
        val = gap_report.get(key)
        if _positive_number(val):
            return val
    items = gap_report.get("gap_windows") or gap_report.get("gaps") or gap_report.get("missing_windows")
    if isinstance(items, list):
        total = 0.0
        found = False
        for item in items:
            if isinstance(item, dict):
                for key in ("seconds", "duration_seconds", "gap_seconds"):
                    if _positive_number(item.get(key)):
                        total += item[key]
                        found = True
                        break
        if found:
            return int(total) if total.is_integer() else total
    return None


def _correlate_blind_spot(
    bundle: FixtureBundle,
    gap_report: dict | None,
    sources: list[str],
    classifications: list[dict],
) -> dict:
    metrics = bundle.records.get("metric", [])
    logs = bundle.records.get("log", [])
    traces = bundle.records.get("trace", [])
    changes = bundle.records.get("change", [])

    gaps: list[str] = []
    gap_seconds = _extract_gap_seconds(gap_report)
    has_scrape_gap = bool(gap_report and gap_report.get("has_gap"))
    if has_scrape_gap:
        if gap_seconds is not None:
            gaps.append(
                f"Metric scrape gap of {gap_seconds:g}s detected over the incident window; counter continuity is incomplete."
            )
        else:
            gaps.append("Metric scrape gap detected over the incident window; counter continuity is incomplete.")

    if not traces:
        gaps.append("Correlated trace spans are unavailable (traces sampled out or missing).")
    else:
        span_traces = {sp.get("trace_id") for sp in traces if sp.get("trace_id")}
        unlinked = [lg for lg in logs if lg.get("trace_id") and lg.get("trace_id") not in span_traces]
        if unlinked:
            gaps.append("Error log trace IDs have no matching trace spans (traces sampled out).")

    rewritten = any(c.get("history_rewritten") is True for c in changes)
    if rewritten:
        gaps.append("Change history was rewritten (history_rewritten=true); commit and sync provenance is unreliable.")
    elif not changes:
        gaps.append("No configuration or deployment change events were found across searched sources.")

    if not metrics:
        gaps.append("Metric series are unavailable for the incident window.")
    elif any(item["classification"] == "mesh_pool_overflow" for item in classifications):
        metric_names = {m.get("name") for m in metrics}
        if CONNECTION_OVERFLOW not in metric_names or PENDING_OVERFLOW not in metric_names:
            gaps.append("Envoy overflow metrics are missing or trimmed for the affected window.")

    if not logs:
        gaps.append("Access and proxy logs are unavailable for the incident window.")

    if has_scrape_gap and rewritten:
        duration_text = f" {gap_seconds:g}s" if gap_seconds is not None else ""
        question = (
            f"Can you provide the un-rewritten change audit log and raw telemetry covering the{duration_text} "
            "scrape gap before attributing a cause or proposing remediation?"
        )
    elif has_scrape_gap:
        duration_text = f" {gap_seconds:g}s" if gap_seconds is not None else ""
        question = (
            f"Can you verify whether any mesh or application change occurred during the{duration_text} scrape gap "
            "and share unsampled traces or sidecar stats before taking action?"
        )
    elif rewritten:
        question = (
            "Can you confirm the original pre-rewrite Git/GitOps diff and sync timestamp over the error onset "
            "window before we attribute a cause?"
        )
    else:
        question = (
            "Can you supply the missing trace spans and change audit records covering the error onset window "
            "before we proceed with attribution?"
        )

    refs: list[dict | None] = []
    for kind in ("metric", "log", "trace", "change"):
        refs.extend(_reference(kind, rec) for rec in bundle.records.get(kind, []))

    return {
        "status": "NEEDS_REVIEW",
        "cause_type": "insufficient_evidence",
        "gaps": list(dict.fromkeys(gaps)),
        "operator_question": question,
        "evidence": _dedupe(refs),
        "sources_searched": sources,
        "signal_classifications": classifications,
        "candidates": [],
    }


def _correlate_alert_storm(
    bundle: FixtureBundle,
    sources: list[str],
    classifications: list[dict],
) -> dict | None:
    metrics = bundle.records.get("metric", [])
    alert_metrics: list[tuple[str, dict]] = []
    alerting_services: set[str] = set()
    namespaces: dict[str, str] = {}

    for metric in metrics:
        if metric.get("name") == "service_alert_firing" and _positive_number(metric.get("value")):
            labels = metric.get("labels") or {}
            service = labels.get("service") or labels.get("caller")
            if isinstance(service, str) and service:
                alerting_services.add(service)
                alert_metrics.append((service, metric))
                if isinstance(labels.get("namespace"), str) and labels["namespace"]:
                    namespaces.setdefault(service, labels["namespace"])

    if len(alerting_services) < 3:
        return None

    callees_of: dict[str, set[str]] = defaultdict(set)
    callers_of: dict[str, set[str]] = defaultdict(set)
    edge_metrics: list[dict] = []

    for metric in metrics:
        labels = metric.get("labels") or {}
        name = metric.get("name")
        if name == "service_dependency_edge":
            if not _positive_number(metric.get("value")):
                continue
            caller = labels.get("caller") or labels.get("source") or labels.get("service")
            callee = labels.get("callee") or labels.get("target") or labels.get("peer_service")
        elif "callee" in labels:
            caller = labels.get("caller") or labels.get("service") or labels.get("source")
            callee = labels.get("callee")
        else:
            continue
        if isinstance(caller, str) and isinstance(callee, str) and caller and callee and caller != callee:
            callees_of[caller].add(callee)
            callers_of[callee].add(caller)
            edge_metrics.append(metric)

    if not edge_metrics:
        return None

    def reachable_from(start: str) -> set[str]:
        visited: set[str] = set()
        queue = deque(callees_of.get(start, ()))
        while queue:
            node = queue.popleft()
            if node == start or node in visited:
                continue
            visited.add(node)
            queue.extend(callees_of.get(node, ()))
        return visited

    reachable = {svc: reachable_from(svc) for svc in alerting_services}
    firing_callees = {svc: reachable[svc] & alerting_services for svc in alerting_services}
    failing_ancestors = {
        svc: {other for other in alerting_services if other != svc and svc in reachable[other]}
        for svc in alerting_services
    }
    if not any(failing_ancestors.values()):
        return None
    direct_failing_callers = {
        svc: {c for c in callers_of.get(svc, ()) if c in alerting_services and c != svc}
        for svc in alerting_services
    }
    direct_firing_callees = {
        svc: {c for c in callees_of.get(svc, ()) if c in alerting_services and c != svc}
        for svc in alerting_services
    }

    sinks = [svc for svc in alerting_services if not firing_callees[svc]]
    pool = sinks if sinks else list(alerting_services)
    root_service = min(
        pool,
        key=lambda svc: (
            -len(failing_ancestors[svc]),
            -len(direct_failing_callers[svc]),
            len(direct_firing_callees[svc]),
            svc,
        ),
    )

    affected = sorted(alerting_services)
    cascading = [svc for svc in affected if svc != root_service]
    primary_caller = min(direct_failing_callers[root_service]) if direct_failing_callers[root_service] else root_service

    refs: list[dict | None] = [_reference("metric", m) for _, m in alert_metrics]
    refs.extend(_reference("metric", m) for m in edge_metrics)
    for log in bundle.records.get("log", []):
        if log.get("service") in alerting_services or log.get("peer_service") in alerting_services:
            refs.append(_reference("log", log))
    for span in bundle.records.get("trace", []):
        if span.get("service") in alerting_services:
            refs.append(_reference("trace", span))

    candidates = [
        {
            "object_kind": "Service",
            "object_name": svc,
            "mechanism_match": svc == root_service,
            "failing_callers": len(failing_ancestors[svc]),
            "failing_callees": len(firing_callees[svc]),
            "reason": (
                f"Deepest upstream firing service with {len(failing_ancestors[svc])} transitive failing callers "
                "and no failing downstream callee."
                if svc == root_service
                else f"Downstream cascading alert dependent on {root_service}."
            ),
        }
        for svc in sorted(
            alerting_services,
            key=lambda s: (
                s != root_service,
                len(firing_callees[s]),
                -len(failing_ancestors[s]),
                s,
            ),
        )
    ]

    preview = ", ".join(cascading[:5]) + (f", and {len(cascading) - 5} more" if len(cascading) > 5 else "")
    return {
        "status": "ATTRIBUTED",
        "cause_type": "alert_storm_root",
        "object_kind": "Service",
        "object_name": root_service,
        "namespace": namespaces.get(root_service),
        "revision": None,
        "file": None,
        "caller": primary_caller,
        "callee": root_service,
        "collapsed_alerts": len(alerting_services),
        "affected_services": affected,
        "fields": [],
        "change": None,
        "evidence": _dedupe(refs),
        "gaps": [],
        "mechanism": {
            "queueing": (
                f"Alert storm fired across {len(alerting_services)} services along the dynamic call graph."
            ),
            "rejection": (
                f"{root_service} is the deepest firing upstream dependency "
                f"({len(failing_ancestors[root_service])} transitive failing callers) with no failing downstream callee."
            ),
        },
        "ruled_out": [
            (
                f"Independent root causes on {len(cascading)} downstream alerting services ({preview}): "
                f"these alerts are cascading symptoms of upstream root {root_service}."
            ),
        ],
        "candidates": candidates,
        "sources_searched": sources,
        "signal_classifications": classifications,
    }


def _is_saturated_dep_metric(metric: dict) -> bool:
    if metric.get("name") not in DEPENDENCY_SATURATION_METRICS:
        return False
    labels = metric.get("labels") or {}
    if labels.get("saturated") is True:
        return True
    if labels.get("saturated") is False:
        return False
    value = metric.get("value")
    if not _finite_number(value):
        return False
    limit = labels.get("max") or labels.get("limit") or labels.get("capacity")
    if _positive_number(limit):
        return (value / limit) >= 0.9
    if metric.get("name") == "db_connection_pool_active":
        return False
    return value >= 0.9


def _dep_name(metric: dict) -> str:
    labels = metric.get("labels") or {}
    for key in ("dependency", "database", "db", "target", "pool", "peer_service", "name"):
        val = labels.get(key)
        if isinstance(val, str) and val:
            return val
    return str(metric.get("name"))


def _correlate_external_dependency(
    bundle: FixtureBundle,
    sources: list[str],
    classifications: list[dict],
) -> dict | None:
    saturated = [m for m in bundle.records.get("metric", []) if _is_saturated_dep_metric(m)]
    if not saturated:
        return None

    logs_by_id = {lg.get("id"): lg for lg in bundle.records.get("log", []) if lg.get("id")}
    genuine_503 = [
        item for item in classifications
        if item["classification"] == "upstream_application_or_dependency_5xx" and item["http_status"] == 503
    ]
    source_503 = [item for item in genuine_503 if item["reporter"] == "source"]
    dest_503 = [item for item in genuine_503 if item["reporter"] == "destination"]
    if not (source_503 and dest_503):
        return None

    saturated_sorted = sorted(saturated, key=lambda m: (_dep_name(m), str(m.get("id", ""))))
    primary = saturated_sorted[0]
    dep_name = _dep_name(primary)
    labels = primary.get("labels") or {}

    source_sorted = sorted(source_503, key=lambda x: (str(x.get("service", "")), str(x.get("log_id", ""))))
    dest_sorted = sorted(dest_503, key=lambda x: (str(x.get("service", "")), str(x.get("log_id", ""))))
    caller = source_sorted[0].get("service")
    callee = labels.get("service") or dest_sorted[0].get("service") or source_sorted[0].get("peer_service")

    refs: list[dict | None] = [_reference("metric", m) for m in saturated_sorted]
    trace_ids: set[str] = set()
    for item in (*source_sorted, *dest_sorted):
        raw_log = logs_by_id.get(item["log_id"])
        if raw_log is not None:
            refs.append(_reference("log", raw_log))
            if raw_log.get("trace_id"):
                trace_ids.add(raw_log["trace_id"])
    for span in bundle.records.get("trace", []):
        if span.get("trace_id") in trace_ids:
            refs.append(_reference("trace", span))

    return {
        "status": "ATTRIBUTED",
        "cause_type": "external_dependency",
        "object_kind": "Dependency",
        "object_name": dep_name,
        "namespace": labels.get("namespace"),
        "revision": None,
        "file": None,
        "caller": caller,
        "callee": callee,
        "mesh_exonerated": True,
        "fields": [],
        "change": None,
        "evidence": _dedupe(refs),
        "gaps": [],
        "mechanism": {
            "queueing": (
                f"External dependency {dep_name} saturated ({primary['name']}={primary.get('value')}) "
                f"behind {callee}."
            ),
            "rejection": (
                f"Genuine HTTP 503 responses appeared at both source ({caller}) and destination ({callee}) "
                "reporters without UO flag."
            ),
        },
        "ruled_out": [
            (
                f"Service mesh DestinationRule pool rejection on {callee}: genuine HTTP 503 appeared at both "
                "reporter=source and reporter=destination without UO flag, ruling out Envoy client-side pool overflow."
            ),
            "Mesh configuration regression: service mesh config is exonerated and zero mesh fields were implicated.",
        ],
        "candidates": [
            {
                "object_kind": "Dependency",
                "object_name": dep_name,
                "service": callee,
                "mechanism_match": True,
                "reason": f"{primary['name']}={primary.get('value')} with genuine 503 at both source and destination reporters.",
            },
        ],
        "sources_searched": sources,
        "signal_classifications": classifications,
    }


def _correlate_gray_failure(
    bundle: FixtureBundle,
    slo_report: dict | None,
    latency_report: dict | None,
    sources: list[str],
    classifications: list[dict],
) -> dict | None:
    if not (latency_report and latency_report.get("fired")):
        return None
    if slo_report is not None and (slo_report.get("sli") or {}).get("edge", {}).get("errors", 0) != 0:
        return None

    threshold = DEFAULT_LATENCY_THRESHOLD_MS
    for key in ("threshold_ms", "target_ms", "p99_threshold_ms"):
        if _positive_number(latency_report.get(key)):
            threshold = float(latency_report[key])
            break

    metrics = bundle.records.get("metric", [])
    ready_pods: dict[str, dict] = {}
    ready_services: dict[str, dict] = {}
    for metric in metrics:
        if metric.get("name") == "kube_pod_status_ready" and _finite_number(metric.get("value")) and metric["value"] == 1:
            labels = metric.get("labels") or {}
            pod = labels.get("pod")
            svc = labels.get("service")
            if isinstance(pod, str) and pod:
                ready_pods[pod] = metric
            elif isinstance(svc, str) and svc:
                ready_services[svc] = metric

    slow_entries: list[tuple[str, float, dict, dict]] = []
    for metric in metrics:
        if metric.get("name") not in SLOW_POD_METRICS:
            continue
        labels = metric.get("labels") or {}
        pod = labels.get("pod")
        value = metric.get("value")
        if not (isinstance(pod, str) and pod and _finite_number(value) and value > threshold):
            continue
        ready_metric = ready_pods.get(pod) or ready_services.get(labels.get("service", ""))
        if ready_metric is not None:
            slow_entries.append((pod, float(value), metric, ready_metric))

    if not slow_entries:
        return None

    slow_entries.sort(key=lambda item: (-item[1], item[0]))
    slow_pod, slow_p99, slow_metric, ready_metric = slow_entries[0]
    labels = slow_metric.get("labels") or {}
    callee = labels.get("service") or (ready_metric.get("labels") or {}).get("service")
    namespace = labels.get("namespace") or (ready_metric.get("labels") or {}).get("namespace")
    breaching_routes = list(latency_report.get("breaching_routes", []))

    edge_service = (slo_report.get("sli") or {}).get("service") if slo_report else None
    if not edge_service and bundle.requests:
        edge_service = bundle.requests[0].service
    caller = edge_service or callee

    refs: list[dict | None] = []
    for _, _, sm, rm in slow_entries:
        refs.append(_reference("metric", sm))
        refs.append(_reference("metric", rm))
    for log in bundle.records.get("log", []):
        if log.get("pod") == slow_pod or log.get("route") in breaching_routes:
            refs.append(_reference("log", log))
    for span in bundle.records.get("trace", []):
        attrs = span.get("attributes") or {}
        if attrs.get("pod") == slow_pod or attrs.get("http.route") in breaching_routes:
            refs.append(_reference("trace", span))

    candidates = [
        {
            "object_kind": "Pod",
            "object_name": pod,
            "service": (sm.get("labels") or {}).get("service"),
            "p99_ms": val,
            "probes_healthy": True,
            "mechanism_match": True,
            "reason": f"{sm['name']}={val:g}ms exceeded {threshold:g}ms threshold while readiness probe stayed healthy.",
        }
        for pod, val, sm, _ in slow_entries
    ]

    route_summary = ", ".join(breaching_routes) if breaching_routes else "affected routes"
    return {
        "status": "ATTRIBUTED",
        "cause_type": "gray_failure",
        "object_kind": "Pod",
        "object_name": slow_pod,
        "pod_name": slow_pod,
        "namespace": namespace,
        "revision": None,
        "file": None,
        "caller": caller,
        "callee": callee,
        "breaching_routes": breaching_routes,
        "probes_healthy": True,
        "fields": [],
        "change": None,
        "evidence": _dedupe(refs),
        "gaps": [],
        "mechanism": {
            "queueing": (
                f"Slow pod {slow_pod} degraded tail latency ({slow_metric['name']}={slow_p99:g}ms > {threshold:g}ms) "
                "while kube_pod_status_ready stayed 1."
            ),
            "rejection": (
                f"Latency SLI breached only on {route_summary}; availability SLI remained at 100% (0 errors)."
            ),
        },
        "ruled_out": [
            "Availability SLI failure: edge availability SLI stayed green with 0 errors.",
            (
                f"Readiness probe failure on {slow_pod}: kube_pod_status_ready remained 1 (green), "
                "confirming health probes missed the gray failure."
            ),
        ],
        "candidates": candidates,
        "sources_searched": sources,
        "signal_classifications": classifications,
    }


def _failing_context(bundle: FixtureBundle, slo_report: dict | None) -> tuple[set[str], set[str], datetime]:
    services: set[str] = set()
    routes: set[str] = set()
    error_times: list[datetime] = []

    for req in bundle.requests:
        if req.outcome == "error":
            services.add(req.service)
            routes.add(req.route)
            error_times.append(req.timestamp)
    for log in bundle.records.get("log", []):
        status = log.get("http_status")
        if type(status) is int and status >= 400:
            for key in ("service", "peer_service"):
                if isinstance(log.get(key), str) and log[key]:
                    services.add(log[key])
            if isinstance(log.get("route"), str) and log["route"]:
                routes.add(log["route"])
            ts = _timestamp(log, "timestamp")
            if ts is not None:
                error_times.append(ts)
    for span in bundle.records.get("trace", []):
        attrs = span.get("attributes") or {}
        status = attrs.get("http.response.status_code")
        if span.get("status_code") == "ERROR" or (type(status) is int and status >= 400):
            if isinstance(span.get("service"), str) and span["service"]:
                services.add(span["service"])
            if isinstance(attrs.get("peer.service"), str) and attrs["peer.service"]:
                services.add(attrs["peer.service"])
            if isinstance(attrs.get("http.route"), str) and attrs["http.route"]:
                routes.add(attrs["http.route"])
            ts = _timestamp(span, "timestamp")
            if ts is not None:
                error_times.append(ts)
    if slo_report:
        sli = slo_report.get("sli") or {}
        if (sli.get("edge") or {}).get("errors", 0) > 0 and sli.get("service"):
            services.add(sli["service"])
        for route, count in (slo_report.get("impact") or {}).get("routes", {}).items():
            if count > 0:
                routes.add(route)

    onset = min(error_times) if error_times else bundle.start
    return services, routes, onset


def _non_git_match_score(change: dict, failing_services: set[str], failing_routes: set[str]) -> int:
    score = 0
    labels = change.get("labels") or {}
    direct_services = {
        val
        for val in (
            change.get("service"),
            change.get("host"),
            change.get("target_service"),
            labels.get("service"),
            labels.get("app"),
        )
        if isinstance(val, str) and val
    }
    if isinstance(change.get("services"), list):
        direct_services.update(s for s in change["services"] if isinstance(s, str) and s)

    object_name = change.get("object_name") if isinstance(change.get("object_name"), str) else ""
    if direct_services & failing_services or object_name in failing_services:
        score += 2
    elif object_name and any(svc in object_name for svc in failing_services):
        score += 1

    change_routes = set()
    if isinstance(change.get("route"), str) and change["route"]:
        change_routes.add(change["route"])
    if isinstance(change.get("routes"), list):
        change_routes.update(r for r in change["routes"] if isinstance(r, str) and r)
    if change_routes & failing_routes:
        score += 2

    return score


def _correlate_non_git_change(
    bundle: FixtureBundle,
    slo_report: dict | None,
    sources: list[str],
    classifications: list[dict],
) -> dict | None:
    changes = bundle.records.get("change", [])
    if not changes:
        return None

    has_git_dr = any(
        c.get("object_kind") == "DestinationRule" and c.get("source", "git") == "git"
        for c in changes
    )
    if has_git_dr:
        return None

    failing_services, failing_routes, onset = _failing_context(bundle, slo_report)
    if not failing_services and not failing_routes:
        return None

    evaluated: list[tuple[bool, int, int, float, str, str, str, dict, str]] = []
    for change in changes:
        src = change.get("source", "git")
        ts = _change_time(change)
        spec_score = _non_git_match_score(change, failing_services, failing_routes)
        has_diff = int(bool(_extract_field_diffs(_expand_change_fields(change))))
        before_onset = ts is not None and ts <= onset
        matched = src in NON_GIT_SOURCES and before_onset and spec_score > 0
        delta = abs((onset - ts).total_seconds()) if ts is not None else float("inf")
        if matched:
            reason = f"Non-Git {src} change applied before onset matches failing service/route."
        elif src not in NON_GIT_SOURCES:
            reason = f"Change from source '{src}' did not match a failing DestinationRule pool regression."
        elif not before_onset:
            reason = f"Non-Git {src} change did not precede failure onset."
        else:
            reason = f"Non-Git {src} change does not target the failing service or route."

        evaluated.append((
            matched,
            spec_score,
            has_diff,
            delta,
            str(src),
            str(change.get("object_name") or ""),
            str(change.get("id") or ""),
            change,
            reason,
        ))

    matches = [item for item in evaluated if item[0]]
    if not matches:
        return None

    evaluated.sort(key=lambda item: (not item[0], -item[1], -item[2], item[3], item[4], item[5], item[6]))
    top_change = evaluated[0][7]
    top_source = top_change["source"]
    object_kind = top_change.get("object_kind") or ("FeatureFlag" if top_source == "feature_flag" else "ConfigMap")
    object_name = top_change.get("object_name") or top_change.get("flag_name") or top_change.get("service")

    error_logs = sorted(
        [lg for lg in bundle.records.get("log", []) if type(lg.get("http_status")) is int and lg["http_status"] >= 400],
        key=lambda lg: (str(lg.get("timestamp", "")), str(lg.get("id", ""))),
    )
    positive_metrics = [
        metric for metric in bundle.records.get("metric", []) if _positive_number(metric.get("value"))
    ]
    error_traces = [
        span for span in bundle.records.get("trace", []) if span.get("status_code") == "ERROR"
    ]
    # R2 / §13: refuse automatic attribution without concrete telemetry signals beyond raw requests.
    if not error_traces or not (error_logs or positive_metrics):
        return None
    caller = error_logs[0].get("service") if error_logs else (min(failing_services) if failing_services else None)
    callee = (
        top_change.get("service")
        or top_change.get("host")
        or (error_logs[0].get("peer_service") if error_logs else None)
        or caller
    )

    refs: list[dict | None] = [_reference("change", item[7]) for item in evaluated if item[0]]
    refs.extend(_reference("log", lg) for lg in error_logs)
    for metric in positive_metrics:
        refs.append(_reference("metric", metric))
    for span in error_traces:
        refs.append(_reference("trace", span))

    timeline = {
        key: datetime.fromisoformat(top_change[key]).astimezone(UTC).isoformat()
        for key in ("committed_at", "merged_at", "synced_at", "applied_at", "timestamp")
        if _timestamp(top_change, key) is not None
    }

    candidates = [
        {
            "commit_sha": ch.get("commit_sha"),
            "change_id": ch.get("id"),
            "source": ch.get("source", "git"),
            "object_kind": ch.get("object_kind"),
            "object_name": ch.get("object_name") or ch.get("flag_name"),
            "mechanism_match": matched,
            "reason": reason,
            **_actor_fields(ch),
        }
        for matched, _, _, _, _, _, _, ch, reason in evaluated
    ]

    ruled_out = [
        "Git DestinationRule configuration: infra/mesh Git repository had no DestinationRule revision before onset.",
    ]
    for matched, _, _, _, _, _, _, ch, reason in evaluated:
        if not matched:
            label = ch.get("object_name") or ch.get("id") or ch.get("commit_sha") or "change"
            ruled_out.append(f"{ch.get('source', 'git')} change {label}: {reason}")

    return {
        "status": "ATTRIBUTED",
        "cause_type": "non_git_change",
        "change_source": top_source,
        "object_kind": object_kind,
        "object_name": object_name,
        "namespace": top_change.get("namespace"),
        "revision": top_change.get("commit_sha") or top_change.get("revision") or top_change.get("id"),
        "file": top_change.get("path"),
        "caller": caller,
        "callee": callee,
        "fields": _extract_field_diffs(_expand_change_fields(top_change)),
        "timeline": timeline,
        "change": top_change,
        "actors": _actor_fields(top_change),
        "evidence": _dedupe(refs),
        "gaps": [],
        "mechanism": {
            "queueing": (
                f"Searched all change sources ({', '.join(sources)}) after finding no Git DestinationRule change."
            ),
            "rejection": (
                f"Non-Git {top_source} change on {object_kind}/{object_name} applied before onset correlates "
                f"with failures on {callee}."
            ),
        },
        "ruled_out": ruled_out,
        "candidates": candidates,
        "sources_searched": sources,
        "signal_classifications": classifications,
    }


def _pool_overflow_evidence(bundle: FixtureBundle) -> list[tuple[str, str, datetime, dict, dict[str, dict], dict]]:
    matches = []
    for log in bundle.records.get("log", []):
        caller, callee = log.get("service"), log.get("peer_service")
        time = _timestamp(log, "timestamp")
        _, flags = _parse_flags(log.get("response_flags"))
        if not (
            caller
            and callee
            and log.get("reporter") == "source"
            and log.get("http_status") == 503
            and "UO" in flags
            and time is not None
            and bundle.start <= time < bundle.end
        ):
            continue
        overflows: dict[str, dict] = {}
        for metric in bundle.records.get("metric", []):
            labels = metric.get("labels") or {}
            value = metric.get("value")
            start = _timestamp(metric, "window_start")
            end = _timestamp(metric, "window_end")
            name = metric.get("name")
            if not (start and end and start < end and bundle.start <= start <= time):
                continue
            if name == PENDING_OVERFLOW and time >= end:
                continue
            if (
                name in (CONNECTION_OVERFLOW, PENDING_OVERFLOW)
                and labels.get("reporter") == "source"
                and labels.get("caller") == caller
                and labels.get("callee") == callee
                and _positive_number(value)
            ):
                overflows[name] = metric
        if len(overflows) != 2:
            continue
        trace_id = log.get("trace_id")
        linked = [sp for sp in bundle.records.get("trace", []) if trace_id and sp.get("trace_id") == trace_id]
        caller_span = next(
            (
                sp
                for sp in linked
                if sp.get("service") == caller
                and sp.get("span_kind") == "CLIENT"
                and (sp.get("attributes") or {}).get("peer.service") == callee
                and (sp.get("attributes") or {}).get("http.response.status_code") == 503
            ),
            None,
        )
        callee_spans = [
            sp for sp in linked if sp.get("service") == callee and sp.get("span_kind") == "SERVER"
        ]
        if caller_span is not None and not callee_spans:
            matches.append((caller, callee, time, log, overflows, caller_span))
    matches.sort(key=lambda item: (item[0], item[1], item[2], str(item[3].get("id", ""))))
    return matches


def _valid_pool_change_timeline(change: dict, onset: datetime) -> bool:
    committed = _timestamp(change, "committed_at")
    merged = _timestamp(change, "merged_at")
    synced = _timestamp(change, "synced_at")
    if committed is None or synced is None:
        return False
    if merged is not None:
        return committed <= merged <= synced <= onset
    return committed <= synced <= onset


def _is_app_deploy(change: dict) -> bool:
    kind = change.get("object_kind")
    if kind in APP_DEPLOY_KINDS:
        return True
    if change.get("change_type") in ("deploy", "deployment", "release"):
        return True
    message = change.get("message")
    return isinstance(message, str) and "deploy" in message.lower()


def _correlate_multi_candidate(
    bundle: FixtureBundle,
    sources: list[str],
    classifications: list[dict],
) -> dict | None:
    changes = bundle.records.get("change", [])
    by_commit: dict[str, list[dict]] = defaultdict(list)
    for change in changes:
        sha = change.get("commit_sha")
        if isinstance(sha, str) and sha:
            by_commit[sha].append(change)

    if len(by_commit) < 2:
        return None

    evidence_hits = _pool_overflow_evidence(bundle)
    if not evidence_hits:
        return None

    paths = {(caller, callee) for caller, callee, *_ in evidence_hits}
    if len(paths) != 1:
        return None

    caller, callee = next(iter(paths))
    onset = min(item[2] for item in evidence_hits)

    discriminator = (
        "UO at reporter=source without callee SERVER span discriminates proxy pool limit "
        "from application 503 at both reporters."
    )

    pool_winners: list[tuple[str, list[dict], list[dict]]] = []
    candidate_entries: list[tuple[bool, str, str, str, dict]] = []

    for sha in sorted(by_commit):
        raw_rows = sorted(by_commit[sha], key=lambda r: (str(r.get("field", "")), str(r.get("id", ""))))
        expanded = [row for raw in raw_rows for row in _expand_change_fields(raw)]
        pool_rows = [
            row
            for row in expanded
            if row.get("object_kind") == "DestinationRule"
            and row.get("host") == callee
            and row.get("field") in (CONNECTION_LIMIT, PENDING_LIMIT)
            and row.get("object_name")
            and type(row.get("previous_value")) is int
            and type(row.get("current_value")) is int
            and 0 < row["current_value"] < row["previous_value"]
            and _valid_pool_change_timeline(row, onset)
        ]
        by_object: dict[tuple[str | None, str], list[dict]] = defaultdict(list)
        for row in pool_rows:
            by_object[(row.get("namespace"), str(row["object_name"]))].append(row)
        matching_objects = [
            obj_rows
            for _obj_key, obj_rows in sorted(
                by_object.items(), key=lambda pair: (str(pair[0][0] or ""), pair[0][1]),
            )
            if len(obj_rows) == 2 and {r["field"] for r in obj_rows} == {CONNECTION_LIMIT, PENDING_LIMIT}
        ]
        matched = len(matching_objects) == 1
        rep = raw_rows[0]
        if matched:
            matched_rows = matching_objects[0]
            sorted_pool = sorted(matched_rows, key=lambda item: item["field"], reverse=True)
            rep = sorted_pool[0]
            pool_winners.append((sha, sorted_pool, raw_rows))
            reason = (
                f"DestinationRule/{sorted_pool[0]['object_name']} lowered both maxConnections and http1MaxPendingRequests "
                f"for {callee} prior to onset, matching 503 UO + overflow metrics + orphan CLIENT span."
            )
        elif _is_app_deploy(rep):
            reason = discriminator
        else:
            reason = "Recent commit did not alter failing path or pool limits."

        candidate_dict = {
            "commit_sha": sha,
            "object_kind": rep.get("object_kind"),
            "object_name": rep.get("object_name"),
            "namespace": rep.get("namespace"),
            "source": rep.get("source", "git"),
            "mechanism_match": matched,
            "reason": reason,
            **_actor_fields(rep),
            "committed_at": rep.get("committed_at"),
            "merged_at": rep.get("merged_at"),
            "synced_at": rep.get("synced_at"),
        }
        candidate_entries.append((
            matched,
            str(rep.get("object_kind") or ""),
            str(rep.get("object_name") or ""),
            sha,
            candidate_dict,
        ))

    if len(pool_winners) != 1:
        return None

    winner_sha, winner_fields, winner_raw_rows = pool_winners[0]
    winner = winner_fields[0]
    winner_time = _change_time(winner)

    ranked_candidates = [
        entry[4]
        for entry in sorted(candidate_entries, key=lambda item: (not item[0], item[1], item[2], item[3]))
    ]

    ruled_out: list[str] = []
    for cand in ranked_candidates:
        if cand["mechanism_match"]:
            continue
        label = f"{cand['object_kind'] or 'Change'}/{cand['object_name'] or cand['commit_sha']} ({cand['commit_sha']})"
        cand_rows = by_commit[cand["commit_sha"]]
        cand_time = _change_time(cand_rows[0])
        if _is_app_deploy(cand_rows[0]):
            ruled_out.append(f"{label}: {discriminator}")
        elif winner_time is not None and cand_time is not None and cand_time > winner_time:
            ruled_out.append(
                f"{label}: recent commit did not alter failing path or pool limits "
                f"(ruled out despite landing later than binding pool commit {winner_sha})."
            )
        else:
            ruled_out.append(f"{label}: commit did not alter failing path or pool limits.")

    refs: list[dict | None] = []
    for _, _, _, log, overflows, caller_span in evidence_hits:
        refs.append(_reference("log", log))
        refs.extend(_reference("metric", m) for m in overflows.values())
        refs.append(_reference("trace", caller_span))
    refs.extend(_reference("change", row) for row in winner_raw_rows)

    primary_metrics = evidence_hits[0][4]
    timeline = {
        key: datetime.fromisoformat(winner[key]).astimezone(UTC).isoformat()
        for key in ("committed_at", "merged_at", "synced_at")
        if _timestamp(winner, key) is not None
    }

    return {
        "status": "ATTRIBUTED",
        "cause_type": "mesh_config",
        "object_kind": winner["object_kind"],
        "object_name": winner["object_name"],
        "namespace": winner.get("namespace"),
        "revision": winner_sha,
        "file": winner.get("path"),
        "caller": caller,
        "callee": callee,
        "fields": _extract_field_diffs(winner_fields),
        "timeline": timeline,
        "change": winner,
        "actors": _actor_fields(winner),
        "evidence": _dedupe(refs),
        "gaps": [f"No {callee} SERVER span is present on the linked trace. Sampling can also hide spans."],
        "mechanism": {
            "queueing": (
                f"{CONNECTION_OVERFLOW} ({primary_metrics[CONNECTION_OVERFLOW]['value']}) indicates connection "
                f"pressure and queueing in the outbound sidecar for {caller}."
            ),
            "rejection": (
                f"{PENDING_OVERFLOW} ({primary_metrics[PENDING_OVERFLOW]['value']}) records fast HTTP 503 "
                f"rejections with UO at {caller} before the rejected requests reach {callee}."
            ),
        },
        "discriminator": discriminator,
        "ruled_out": ruled_out,
        "candidates": ranked_candidates,
        "sources_searched": sources,
        "signal_classifications": classifications,
    }


def correlate_advanced(
    bundle: FixtureBundle,
    slo_report: dict | None = None,
    latency_report: dict | None = None,
    gap_report: dict | None = None,
) -> dict | None:
    changes = bundle.records.get("change", [])
    traces = bundle.records.get("trace", [])
    sources = _sources_searched(changes)
    classifications = classify_response_signals(bundle)
    has_errors = _has_errors(bundle, slo_report)
    has_rewritten = any(c.get("history_rewritten") is True for c in changes)

    # 1. Explicit blind spot: scrape gap or missing traces with rewritten history
    if (gap_report and gap_report.get("has_gap")) or (not traces and has_rewritten and has_errors):
        return _correlate_blind_spot(bundle, gap_report, sources, classifications)

    # 2. Alert storm collapse (Scenario O)
    storm = _correlate_alert_storm(bundle, sources, classifications)
    if storm is not None:
        return storm

    # 3. External dependency outside the mesh (Scenario L)
    external = _correlate_external_dependency(bundle, sources, classifications)
    if external is not None:
        return external

    # 4. Gray failure / latency SLI breach without availability breach (Scenario N)
    gray = _correlate_gray_failure(bundle, slo_report, latency_report, sources, classifications)
    if gray is not None:
        return gray

    # 5. Change outside Git — 4 change sources (Scenario K)
    non_git = _correlate_non_git_change(bundle, slo_report, sources, classifications)
    if non_git is not None:
        return non_git

    # 6. Multi-candidate ranking & delayed effect (Scenarios I & J)
    ranked = _correlate_multi_candidate(bundle, sources, classifications)
    if ranked is not None:
        return ranked

    # 7. Fallback blind spot: empty traces AND empty changes while errors occurred
    if not traces and not changes and has_errors and not _is_standard_non_pool(bundle):
        return _correlate_blind_spot(bundle, gap_report, sources, classifications)

    return None
