import json
from collections import defaultdict
from datetime import UTC, datetime
from math import isfinite

from cha_bagan.adapters.driven.telemetry.live_query_adapters import (
    normalize_semconv_labels,
)
from cha_bagan.domain.models import RequestCountInterval

_REQUESTS = {"http_requests_total", "http.server.request.duration", "http_server_request_duration_seconds_count"}
_ERRORS = {"http_requests_errors_total"}


def is_request_counter(name: str) -> bool:
    return name in _REQUESTS or name in _ERRORS


def _number(raw) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        result = float(raw)
        return result if isfinite(result) and result >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _deltas(points: dict, mode: str, start: float, end: float):
    previous = None
    for timestamp, (value, origin) in sorted(points.items()):
        interval_start = origin if mode == "delta" else None
        delta = value
        if previous is not None and mode != "delta":
            old_time, old_value, old_origin = previous
            if origin is not None and origin != old_origin and old_time <= origin < timestamp:
                interval_start = origin
            elif origin is None or origin == old_origin:
                # Prometheus counters may reset between successive samples.
                interval_start = old_time
                delta = value - old_value if value >= old_value else value
        elif mode == "cumulative" and origin is not None and origin >= start:
            interval_start = origin
        previous = (timestamp, value, origin)
        if interval_start is not None and start <= interval_start < timestamp <= end and delta.is_integer():
            yield (interval_start, timestamp), int(delta)


def request_counter_intervals(metrics: list[dict], service: str, start: float, end: float) -> tuple[RequestCountInterval, ...]:
    series: dict = defaultdict(dict)
    for metric in metrics:
        name = metric.get("name") or metric.get("metric")
        if not is_request_counter(name):
            continue
        labels = normalize_semconv_labels(metric.get("labels") or {})
        if labels.get("service") not in (None, "", service):
            continue
        mode = metric.get("temporality", "prometheus")
        if mode not in ("delta", "cumulative", "prometheus"):
            continue
        for point in metric.get("values") or ():
            if isinstance(point, dict):
                timestamp, value, origin = point.get("timestamp"), point.get("value"), point.get("start")
            elif isinstance(point, (list, tuple)) and len(point) >= 2:
                timestamp, value, origin = point[0], point[1], None
            else:
                continue
            timestamp, value, origin = _number(timestamp), _number(value), _number(origin)
            if timestamp is None or value is None:
                continue
            identity = json.dumps(labels, sort_keys=True, default=str)
            series[(name, mode, identity)][timestamp] = (value, origin)

    def intervals(family: str) -> tuple[RequestCountInterval, ...]:
        buckets: dict = defaultdict(dict)
        for (name, mode, identity), points in series.items():
            if name not in ({family} | _ERRORS if family == "http_requests_total" else {family}):
                continue
            labels = json.loads(identity)
            route = labels.get("route") or None
            exclusions = tuple(flag for flag, matches in (
                ("canary", str(labels.get("is_canary", "")).lower() == "true"),
                ("mesh_rejected", str(labels.get("mesh_rejected", "")).lower() == "true"),
                ("retry_attempt", (_number(labels.get("attempt_number")) or 1) > 1),
            ) if matches)
            status = _number(labels.get("http_status") or labels.get("status") or labels.get("code"))
            role = "errors" if name in _ERRORS else "total" if status is None else "status_total"
            for (left, right), number in _deltas(points, mode, start, end):
                bucket = buckets[(left, right, route, exclusions)]
                bucket[role] = bucket.get(role, 0) + number
                if role == "status_total":
                    bucket["status_errors"] = bucket.get("status_errors", 0) + (number if status >= 500 else 0)
        rows = []
        for (left, right, route, flags), bucket in buckets.items():
            total = bucket.get("total", bucket.get("status_total"))
            errors = bucket.get("errors", bucket.get("status_errors") if "total" not in bucket else None)
            if total is not None and errors is not None and errors <= total:
                rows.append(RequestCountInterval(datetime.fromtimestamp(left, UTC), datetime.fromtimestamp(right, UTC),
                                                 total, errors, route, flags))
        cohorts = defaultdict(list)
        for row in rows:
            cohorts[row.start, row.end, row.exclusions].append(row)
        selected = []
        for cohort in cohorts.values():
            # Avoid counting a global total and its route populations twice.
            routes = [row for row in cohort if row.route is not None]
            aggregate = [row for row in cohort if row.route is None]
            if not routes or sum(row.total for row in aggregate) > sum(row.total for row in routes):
                selected.extend(aggregate)
            else:
                selected.extend(routes)
        return tuple(selected)

    return (intervals("http_requests_total") or intervals("http_server_request_duration_seconds_count")
            or intervals("http.server.request.duration"))
