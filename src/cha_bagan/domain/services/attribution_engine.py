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


def _changes(bundle: FixtureBundle, callee: str, onset: datetime) -> list[list[dict]]:
    groups = defaultdict(list)
    for change in bundle.records["change"]:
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
    if len(unique) != 1:
        if not partial:
            gaps.append("Caller-side 503 log with response flag UO and a named upstream is unavailable.")
        if len(unique) > 1:
            gaps.append("Several caller-to-upstream paths or revisions match the evidence.")
        return {"status": "NEEDS_REVIEW", "gaps": list(dict.fromkeys(gaps)), "evidence": _dedupe(partial)}

    caller, callee, fields, refs, metrics = next(iter(unique.values()))
    change = fields[0]
    return {
        "status": "ATTRIBUTED", "object_kind": change["object_kind"], "object_name": change["object_name"],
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


def _dedupe(refs: list[dict]) -> list[dict]:
    return list({(ref["kind"], ref["id"]): ref for ref in refs}.values())
