from __future__ import annotations

import json
import math
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from cha_bagan.adapters.driven.telemetry.fixture_catalog import (
    parse_compact_observations,
    parse_time,
)
from cha_bagan.adapters.driven.telemetry.live_query_adapters import (
    normalize_otel_id,
    normalize_semconv_labels,
    normalize_span_kind,
    normalize_status_code,
    otlp_attributes_to_dict,
    parse_log_line,
    parse_otlp_attr_value,
)
from cha_bagan.adapters.driven.telemetry.request_counters import (
    is_request_counter,
    request_counter_intervals,
)
from cha_bagan.domain.models import (
    FixtureBundle,
    RequestCountInterval,
    RequestObservation,
)

MAX_OTLP_RECORDS = 5000
_MAX_CONTAINER_ITERATIONS = 10_000
_MAX_ATTR_COUNT = 64
_MAX_STRING_LEN = 4096
_MIN_VALID_EPOCH = 0.0
_MAX_VALID_EPOCH = 4_102_444_800.0  # 2100-01-01T00:00:00Z
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_CONTROL_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_CANONICAL_METRIC_NAMES: dict[str, str] = {
    "upstream_cx_overflow_total": "upstream_cx_overflow",
    "upstream_rq_pending_overflow_total": "upstream_rq_pending_overflow",
}


def _canonical_metric_name(raw_name: Any) -> str:
    cleaned = _sanitize_text(raw_name or "unknown_metric", max_len=128).strip() or "unknown_metric"
    return _CANONICAL_METRIC_NAMES.get(cleaned, cleaned)


def _sanitize_text(value: Any, *, max_len: int = _MAX_STRING_LEN) -> str:
    cleaned = _CONTROL_BIDI_RE.sub("", str(value))
    return cleaned[:max_len]


def _sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 8:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, list):
        return [_sanitize_value(item, _depth=_depth + 1) for item in value[:64]]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_ATTR_COUNT:
                break
            sanitized = _sanitize_value(v, _depth=_depth + 1)
            if sanitized is not None or v is None:
                result[_sanitize_text(k, max_len=128)] = sanitized
        return result
    return _sanitize_text(value)


def _to_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    text = str(value).strip()
    if not text or len(text) > 32:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            fval = float(text)
            return int(fval) if math.isfinite(fval) else None
        except ValueError:
            return None


def _to_float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def _validate_epoch(epoch: float, label: str = "timestamp") -> float:
    if isinstance(epoch, bool) or not math.isfinite(epoch) or not (_MIN_VALID_EPOCH <= epoch <= _MAX_VALID_EPOCH):
        raise ValueError(f"{label} out of valid UTC epoch bounds [0, 2100-01-01].")
    return float(epoch)


def _ns_to_epoch(raw_ns: Any, fallback: float) -> float:
    if raw_ns is None or raw_ns == "":
        return _validate_epoch(fallback)
    if isinstance(raw_ns, bool):
        raise TypeError("Timestamp must be numeric, not bool.")
    if isinstance(raw_ns, str):
        stripped = raw_ns.strip()
        if len(stripped) > 30:
            raise ValueError("Timestamp string exceeds valid precision bounds.")
        raw_num: int | float
        try:
            raw_num = int(stripped)
        except ValueError:
            raw_num = float(stripped)
    elif isinstance(raw_ns, (int, float)):
        raw_num = raw_ns
    else:
        raise TypeError("Unsupported timestamp type.")

    if isinstance(raw_num, float) and not math.isfinite(raw_num):
        raise ValueError("Timestamp must be finite.")
    if raw_num <= 0:
        return _validate_epoch(fallback)
    if raw_num >= 1_000_000_000_000_000:
        epoch = raw_num / 1_000_000_000
    elif raw_num >= 1_000_000_000_000:
        epoch = raw_num / 1_000
    else:
        epoch = float(raw_num)
    return _validate_epoch(float(epoch))


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(_validate_epoch(epoch), tz=UTC).isoformat()


def _stable_id(prefix: str, seed: str, index: int) -> str:
    digest = sha256(f"{seed}:{index}".encode()).hexdigest()[:10]
    return f"{prefix}-{digest}"


def compute_change_id(record: dict[str, Any]) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)
    return "CHG-" + sha256(canonical.encode("utf-8")).hexdigest()[:10]


def _normalize_change_record(raw: dict[str, Any]) -> dict[str, Any]:
    item = _sanitize_value(raw)
    if not isinstance(item, dict):
        raise TypeError("Change record must be a JSON object.")
    if not isinstance(item.get("id"), str) or not item["id"].strip():
        item["id"] = compute_change_id(item)
    if "path" not in item and isinstance(item.get("file"), str):
        item["path"] = item["file"]
    return item


def _extract_series_values(series: dict[str, Any]) -> list[tuple[float | None, float]]:
    """Support both PrometheusMetricsAdapter dicts ({timestamp, value}) and [ts, val] pairs."""
    points: list[tuple[float | None, float]] = []
    for entry in series.get("values") or []:
        if isinstance(entry, dict):
            val = _to_float_or_none(entry.get("value"))
            ts = _to_float_or_none(entry.get("timestamp"))
            if val is not None:
                points.append((ts, val))
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            val = _to_float_or_none(entry[1])
            ts = _to_float_or_none(entry[0])
            if val is not None:
                points.append((ts, val))
    return points


def parse_otlp_http_payload(
    payload: dict[str, Any],
    *,
    default_service: str = "payments-api",
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Parse standard OTLP/HTTP JSON (`resourceSpans`, `resourceMetrics`, `resourceLogs`)."""
    if not isinstance(payload, dict):
        raise TypeError("OTLP payload must be a JSON object.")

    fallback_now = _validate_epoch(
        float(now_epoch) if now_epoch is not None else datetime.now(tz=UTC).timestamp(),
        "now_epoch",
    )
    spans: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []
    timestamps: list[float] = []
    counter_ends: list[float] = []
    detected_service: str | None = None
    container_steps = 0
    contains_synthetic = False

    def _bump_container() -> None:
        nonlocal container_steps
        container_steps += 1
        if container_steps > _MAX_CONTAINER_ITERATIONS:
            raise ValueError(f"OTLP container count exceeds maximum ({_MAX_CONTAINER_ITERATIONS}).")

    def _resource_attrs(container: dict[str, Any]) -> dict[str, Any]:
        nonlocal contains_synthetic
        res = container.get("resource")
        if not isinstance(res, dict):
            return {}
        attrs = normalize_semconv_labels(otlp_attributes_to_dict(res.get("attributes")))
        contains_synthetic = contains_synthetic or _to_bool(attrs.get("cha_bagan.synthetic"))
        return attrs

    # 1. resourceSpans
    raw_rs = payload.get("resourceSpans")
    if raw_rs is not None and not isinstance(raw_rs, list):
        raise ValueError("resourceSpans must be a list.")
    for rs in raw_rs or []:
        _bump_container()
        if not isinstance(rs, dict):
            continue
        res_attrs = _resource_attrs(rs)
        svc = _sanitize_text(res_attrs.get("service"), max_len=64).strip() if res_attrs.get("service") else None
        if svc and detected_service is None:
            detected_service = svc
        scope_spans = rs.get("scopeSpans")
        if scope_spans is not None and not isinstance(scope_spans, list):
            raise ValueError("scopeSpans must be a list.")
        for ss in scope_spans or []:
            _bump_container()
            if not isinstance(ss, dict):
                continue
            sp_list = ss.get("spans")
            if sp_list is not None and not isinstance(sp_list, list):
                raise ValueError("spans must be a list.")
            for sp in sp_list or []:
                if len(spans) >= MAX_OTLP_RECORDS:
                    raise ValueError(f"OTLP span count exceeds maximum ({MAX_OTLP_RECORDS}).")
                if not isinstance(sp, dict):
                    continue
                attrs = _sanitize_value(
                    normalize_semconv_labels({**res_attrs, **otlp_attributes_to_dict(sp.get("attributes"))})
                )
                start_epoch = _ns_to_epoch(sp.get("startTimeUnixNano"), fallback_now)
                end_epoch = max(start_epoch, _ns_to_epoch(sp.get("endTimeUnixNano"), start_epoch + 0.01))
                timestamps.extend([start_epoch, end_epoch])
                span_svc = _sanitize_text(attrs.get("service") or svc or default_service, max_len=64)
                http_status = _to_int_or_none(attrs.get("http_status"))
                status_str = normalize_status_code(sp.get("status"))
                if status_str == "UNSET" and http_status is not None and http_status >= 500:
                    status_str = "ERROR"
                spans.append(
                    {
                        "trace_id": _sanitize_text(normalize_otel_id(sp.get("traceId") or sp.get("trace_id") or "", 16), max_len=64),
                        "span_id": _sanitize_text(normalize_otel_id(sp.get("spanId") or sp.get("span_id") or "", 8), max_len=64),
                        "parent_span_id": _sanitize_text(
                            normalize_otel_id(sp.get("parentSpanId") or sp.get("parent_span_id"), 8), max_len=64
                        )
                        if (sp.get("parentSpanId") or sp.get("parent_span_id"))
                        else None,
                        "name": _sanitize_text(sp.get("name") or "", max_len=256),
                        "service": span_svc,
                        "peer_service": _sanitize_text(attrs.get("peer_service"), max_len=64)
                        if attrs.get("peer_service")
                        else None,
                        "route": _sanitize_text(attrs.get("route") or sp.get("name") or "/", max_len=256),
                        "http_method": _sanitize_text(attrs.get("http_method"), max_len=16)
                        if attrs.get("http_method")
                        else None,
                        "http_status": http_status,
                        "kind": normalize_span_kind(sp.get("kind")),
                        "status": status_str,
                        "status_code": status_str,
                        "start_ns": int(start_epoch * 1_000_000_000),
                        "end_ns": int(end_epoch * 1_000_000_000),
                        "duration_ms": round((end_epoch - start_epoch) * 1000.0, 3),
                        "is_canary": _to_bool(attrs.get("is_canary") or attrs.get("canary")),
                        "mesh_rejected": _to_bool(attrs.get("mesh_rejected"))
                        or ("RL" in str(attrs.get("response_flags") or "").split(",")),
                        "attempt_number": max(1, _to_int_or_none(attrs.get("attempt_number")) or 1),
                        "response_flags": _sanitize_text(attrs.get("response_flags"), max_len=64)
                        if attrs.get("response_flags")
                        else None,
                        "attributes": attrs,
                    }
                )

    # 2. resourceMetrics
    raw_rm = payload.get("resourceMetrics")
    if raw_rm is not None and not isinstance(raw_rm, list):
        raise ValueError("resourceMetrics must be a list.")
    for rm in raw_rm or []:
        _bump_container()
        if not isinstance(rm, dict):
            continue
        res_attrs = _resource_attrs(rm)
        svc = _sanitize_text(res_attrs.get("service"), max_len=64).strip() if res_attrs.get("service") else None
        if svc and detected_service is None:
            detected_service = svc
        scope_metrics = rm.get("scopeMetrics")
        if scope_metrics is not None and not isinstance(scope_metrics, list):
            raise ValueError("scopeMetrics must be a list.")
        for sm in scope_metrics or []:
            _bump_container()
            if not isinstance(sm, dict):
                continue
            m_list = sm.get("metrics")
            if m_list is not None and not isinstance(m_list, list):
                raise ValueError("metrics must be a list.")
            for metric in m_list or []:
                _bump_container()
                if not isinstance(metric, dict):
                    continue
                m_name = _canonical_metric_name(metric.get("name") or "")
                if m_name == "unknown_metric":
                    continue
                data_points: list[tuple[str, str, dict[str, Any]]] = []
                for container_key in ("sum", "gauge", "histogram", "summary"):
                    container = metric.get(container_key)
                    if isinstance(container, dict) and isinstance(container.get("dataPoints"), list):
                        temporality = str(container.get("aggregationTemporality") or "").upper()
                        mode = {"1": "delta", "2": "cumulative", "AGGREGATION_TEMPORALITY_DELTA": "delta",
                                "AGGREGATION_TEMPORALITY_CUMULATIVE": "cumulative"}.get(temporality, "unknown")
                        if container_key == "sum" and container.get("isMonotonic") is False:
                            mode = "unknown"
                        data_points.extend((container_key, mode, dp) for dp in container["dataPoints"] if isinstance(dp, dict))
                for kind, mode, dp in data_points:
                    if len(metrics) >= MAX_OTLP_RECORDS:
                        raise ValueError(f"OTLP metric datapoint count exceeds maximum ({MAX_OTLP_RECORDS}).")
                    dp_attrs = _sanitize_value(
                        normalize_semconv_labels({**res_attrs, **otlp_attributes_to_dict(dp.get("attributes"))})
                    )
                    if "service" not in dp_attrs:
                        dp_attrs["service"] = svc or default_service
                    ts_epoch = _ns_to_epoch(dp.get("timeUnixNano"), fallback_now)
                    timestamps.append(ts_epoch)
                    origin = _ns_to_epoch(dp["startTimeUnixNano"], ts_epoch) if dp.get("startTimeUnixNano") else None
                    if mode == "delta" and origin is not None:
                        timestamps.append(origin)
                    raw_val = dp.get("asDouble", dp.get("asInt")) if kind in ("sum", "gauge") else dp.get("count")
                    val = _to_float_or_none(raw_val)
                    if val is None:
                        continue
                    if mode in ("delta", "cumulative") and is_request_counter(m_name):
                        counter_ends.append(ts_epoch)
                    metrics.append(
                        {
                            "name": m_name,
                            "metric": m_name,
                            "labels": dp_attrs,
                            "temporality": mode,
                            "values": [{"timestamp": ts_epoch, "value": val, "start": origin}],
                        }
                    )

    # 3. resourceLogs
    raw_rl = payload.get("resourceLogs")
    if raw_rl is not None and not isinstance(raw_rl, list):
        raise ValueError("resourceLogs must be a list.")
    for rl in raw_rl or []:
        _bump_container()
        if not isinstance(rl, dict):
            continue
        res_attrs = _resource_attrs(rl)
        svc = _sanitize_text(res_attrs.get("service"), max_len=64).strip() if res_attrs.get("service") else None
        if svc and detected_service is None:
            detected_service = svc
        scope_logs = rl.get("scopeLogs")
        if scope_logs is not None and not isinstance(scope_logs, list):
            raise ValueError("scopeLogs must be a list.")
        for sl in scope_logs or []:
            _bump_container()
            if not isinstance(sl, dict):
                continue
            lr_list = sl.get("logRecords")
            if lr_list is not None and not isinstance(lr_list, list):
                raise ValueError("logRecords must be a list.")
            for rec in lr_list or []:
                if len(logs) >= MAX_OTLP_RECORDS:
                    raise ValueError(f"OTLP log count exceeds maximum ({MAX_OTLP_RECORDS}).")
                if not isinstance(rec, dict):
                    continue
                attrs = normalize_semconv_labels({**res_attrs, **otlp_attributes_to_dict(rec.get("attributes"))})
                body_val = parse_otlp_attr_value(rec.get("body"))
                line = _sanitize_text(body_val) if body_val is not None else ""
                parsed_line = parse_log_line(line)
                merged = _sanitize_value(normalize_semconv_labels({**parsed_line, **attrs}))
                ts_epoch = _ns_to_epoch(rec.get("timeUnixNano") or rec.get("observedTimeUnixNano"), fallback_now)
                timestamps.append(ts_epoch)
                flags_val = merged.get("response_flags") or merged.get("RESPONSE_FLAGS") or ""
                logs.append(
                    {
                        "timestamp_ns": int(ts_epoch * 1_000_000_000),
                        "service": _sanitize_text(merged.get("service") or svc or default_service, max_len=64),
                        "peer_service": _sanitize_text(merged.get("peer_service"), max_len=64)
                        if merged.get("peer_service")
                        else None,
                        "reporter": _sanitize_text(merged.get("reporter"), max_len=32)
                        if merged.get("reporter")
                        else None,
                        "response_flags": _sanitize_text(flags_val, max_len=64),
                        "http_status": _to_int_or_none(merged.get("http_status")),
                        "route": _sanitize_text(merged.get("route") or "/", max_len=256) or "/",
                        "trace_id": _sanitize_text(
                            normalize_otel_id(rec.get("traceId") or merged.get("trace_id"), 16), max_len=64
                        )
                        if (rec.get("traceId") or merged.get("trace_id"))
                        else None,
                        "line": line,
                        "labels": merged,
                    }
                )

    service_name = detected_service or default_service
    if not _SERVICE_NAME_RE.fullmatch(service_name):
        raise ValueError("OTLP resource service.name must match ^[A-Za-z0-9._-]{1,64}$.")

    if timestamps:
        win_start = min(timestamps)
        # The last counter timestamp closes a measured interval. Do not add a padding second to it.
        win_end = max(counter_ends) if counter_ends else max(timestamps) + 1.0
        win_end = max(win_end, win_start + 1.0)
    else:
        win_end = fallback_now
        win_start = max(0.0, fallback_now - 300.0)

    return {
        "service": service_name,
        "window_start": win_start,
        "window_end": win_end,
        "metrics": metrics,
        "logs": logs,
        "spans": spans,
        "evidence_gaps": [],
        "gap_codes": [],
        "degraded_mode": False,
        "adapter_status": {"otlp_direct": "ok"},
        "contains_synthetic": contains_synthetic,
    }


def _extract_observations(
    *,
    service: str,
    source_profile: str,
    dataset_id: str,
    start_epoch: float,
    end_epoch: float,
    spans: list[dict[str, Any]],
    logs: list[dict[str, Any]],
) -> tuple[tuple[RequestObservation, ...], float, float]:
    """Derive evidence samples from spans and logs. Counters are stored as intervals."""
    raw_items: list[tuple[float, str, str, str, int, bool, bool, float]] = []

    server_spans = [
        sp for sp in spans
        if str(sp.get("kind") or "").upper() in {"SERVER", "UNSPECIFIED", ""}
        and (not sp.get("service") or sp.get("service") == service)
    ]
    span_candidates = server_spans or [
        sp for sp in spans
        if str(sp.get("kind") or "").upper() != "CLIENT"
        and (not sp.get("service") or sp.get("service") == service)
    ]

    for sp in span_candidates[:MAX_OTLP_RECORDS]:
        ts = _ns_to_epoch(sp.get("start_ns"), start_epoch)
        end_ts = _ns_to_epoch(sp.get("end_ns"), ts + 0.01)
        latency_ms = _to_float_or_none(sp.get("duration_ms"))
        if latency_ms is None:
            latency_ms = max(0.0, (end_ts - ts) * 1000.0)
        http_status = _to_int_or_none(sp.get("http_status"))
        status_str = str(sp.get("status") or sp.get("status_code") or "").upper()
        outcome = "error" if (status_str == "ERROR" or (http_status is not None and http_status >= 500)) else "success"
        route = _sanitize_text(sp.get("route") or sp.get("name") or "/", max_len=256).strip() or "/"
        attrs = sp.get("attributes") if isinstance(sp.get("attributes"), dict) else {}
        is_canary = _to_bool(sp.get("is_canary") or attrs.get("is_canary") or attrs.get("canary"))
        resp_flags = str(sp.get("response_flags") or attrs.get("response_flags") or attrs.get("RESPONSE_FLAGS") or "")
        mesh_rejected = _to_bool(sp.get("mesh_rejected")) or (http_status == 429 and "RL" in resp_flags.split(","))
        attempt = max(1, _to_int_or_none(sp.get("attempt_number") or attrs.get("attempt_number")) or 1)
        raw_items.append((ts, route, service, outcome, attempt, is_canary, mesh_rejected, round(latency_ms, 3)))

    if not raw_items and logs:
        for lg in logs[:MAX_OTLP_RECORDS]:
            lg_svc = lg.get("service")
            if lg_svc and lg_svc != service:
                continue
            labels = lg.get("labels") if isinstance(lg.get("labels"), dict) else {}
            parsed_line = parse_log_line(str(lg.get("line") or ""))
            merged = normalize_semconv_labels({**parsed_line, **labels})
            http_status = _to_int_or_none(
                lg.get("http_status") if lg.get("http_status") is not None else merged.get("http_status")
            )
            if http_status is None:
                continue
            ts = _ns_to_epoch(lg.get("timestamp_ns"), start_epoch)
            route = _sanitize_text(lg.get("route") or merged.get("route") or "/", max_len=256).strip() or "/"
            outcome = "error" if http_status >= 500 else "success"
            resp_flags = str(
                lg.get("response_flags")
                or lg.get("RESPONSE_FLAGS")
                or merged.get("response_flags")
                or merged.get("RESPONSE_FLAGS")
                or ""
            )
            is_canary = _to_bool(merged.get("is_canary") or merged.get("canary"))
            mesh_rejected = _to_bool(merged.get("mesh_rejected")) or (http_status == 429 and "RL" in resp_flags.split(","))
            attempt = max(1, _to_int_or_none(merged.get("attempt_number")) or 1)
            latency_ms = max(0.0, _to_float_or_none(merged.get("latency_ms") or merged.get("duration_ms")) or 25.0)
            raw_items.append((ts, route, service, outcome, attempt, is_canary, mesh_rejected, round(latency_ms, 3)))

    raw_items.sort(key=lambda item: item[0])

    eff_start = _validate_epoch(start_epoch, "start")
    eff_end = _validate_epoch(end_epoch, "end")
    if eff_end <= eff_start:
        raise ValueError("Telemetry window end must be after its start.")

    observations = tuple(
        RequestObservation(
            raw_id=f"REQ-{idx:05d}",
            scoped_id=f"{source_profile}:{dataset_id}:REQ-{idx:05d}",
            timestamp=datetime.fromtimestamp(ts, tz=UTC),
            route=route,
            service=svc,
            outcome=outcome,
            attempt_number=attempt,
            is_canary=is_canary,
            mesh_rejected=mesh_rejected,
            latency_ms=latency_ms,
        )
        for idx, (ts, route, svc, outcome, attempt, is_canary, mesh_rejected, latency_ms) in enumerate(raw_items, 1)
        if eff_start <= ts < eff_end
    )
    return observations, eff_start, eff_end


def _build_records(
    *,
    service: str,
    win_start_iso: str,
    win_end_iso: str,
    start_epoch: float,
    correlated: dict[str, Any],
    changes: list[dict[str, Any]] | None,
) -> dict[str, list[dict[str, Any]]]:
    metric_records: list[dict[str, Any]] = []
    for idx, series in enumerate((correlated.get("metrics") or [])[:MAX_OTLP_RECORDS], 1):
        labels = _sanitize_value(
            normalize_semconv_labels(series.get("labels") if isinstance(series.get("labels"), dict) else {})
        )
        pts = _extract_series_values(series)
        value = pts[-1][1] if pts else 0.0
        m_name = _canonical_metric_name(series.get("metric") or series.get("name") or "unknown_metric")
        metric_records.append(
            {
                "id": _stable_id("MET", f"{m_name}:{json.dumps(labels, sort_keys=True, allow_nan=False)}:{value}", idx),
                "name": m_name,
                "labels": labels,
                "value": value,
                "window_start": win_start_iso,
                "window_end": win_end_iso,
            }
        )

    gap_codes = set(correlated.get("gap_codes") or ())
    has_up_metric = any(item.get("name") == "up" for item in metric_records)
    # Only emit synthetic `up=1` when real metrics were actually received and collector is not degraded.
    if metric_records and not has_up_metric and not correlated.get("degraded_mode") and "COLLECTOR_OUTAGE_DEGRADED" not in gap_codes:
        metric_records.append(
            {
                "id": _stable_id("MET", f"up:{service}:{win_start_iso}", len(metric_records) + 1),
                "name": "up",
                "labels": {"service": service, "job": "otel-collector"},
                "value": 1,
                "window_start": win_start_iso,
                "window_end": win_end_iso,
            }
        )

    log_records: list[dict[str, Any]] = []
    for idx, lg in enumerate((correlated.get("logs") or [])[:MAX_OTLP_RECORDS], 1):
        labels = normalize_semconv_labels(lg.get("labels") if isinstance(lg.get("labels"), dict) else {})
        line = _sanitize_text(lg.get("line") or "")
        parsed = normalize_semconv_labels(parse_log_line(line))
        merged = {**parsed, **labels}
        ts_epoch = _ns_to_epoch(lg.get("timestamp_ns"), start_epoch)
        raw_reporter = lg.get("reporter") if lg.get("reporter") is not None else merged.get("reporter")
        raw_flags = (
            lg.get("response_flags")
            or lg.get("RESPONSE_FLAGS")
            or merged.get("response_flags")
            or merged.get("RESPONSE_FLAGS")
            or ""
        )
        raw_status = lg.get("http_status") if lg.get("http_status") is not None else merged.get("http_status")
        log_item: dict[str, Any] = {
            "id": _stable_id("LOG", f"{ts_epoch}:{line}:{idx}", idx),
            "timestamp": _iso_utc(ts_epoch),
            "service": _sanitize_text(lg.get("service") or merged.get("service") or service, max_len=64),
            "peer_service": _sanitize_text(lg.get("peer_service") or merged.get("peer_service"), max_len=64)
            if (lg.get("peer_service") or merged.get("peer_service"))
            else None,
            "reporter": _sanitize_text(raw_reporter, max_len=32) if raw_reporter else None,
            "http_status": _to_int_or_none(raw_status),
            "response_flags": _sanitize_text(raw_flags, max_len=64),
            "route": _sanitize_text(lg.get("route") or merged.get("route") or "/", max_len=256),
            "trace_id": _sanitize_text(lg.get("trace_id") or merged.get("trace_id"), max_len=64)
            if (lg.get("trace_id") or merged.get("trace_id"))
            else None,
            "message": line,
        }
        log_records.append(log_item)

    trace_records: list[dict[str, Any]] = []
    for idx, sp in enumerate((correlated.get("spans") or [])[:MAX_OTLP_RECORDS], 1):
        ts_epoch = _ns_to_epoch(sp.get("start_ns"), start_epoch)
        trace_id = _sanitize_text(sp.get("trace_id") or "", max_len=64)
        span_id = _sanitize_text(sp.get("span_id") or "", max_len=64)
        span_kind = str(sp.get("kind") or "UNSPECIFIED").upper()
        status_str = str(sp.get("status") or sp.get("status_code") or "UNSET").upper()
        http_status = _to_int_or_none(sp.get("http_status"))
        peer_svc = _sanitize_text(sp.get("peer_service"), max_len=64) if sp.get("peer_service") else None
        route = _sanitize_text(sp.get("route") or sp.get("name") or "/", max_len=256)
        raw_attrs = _sanitize_value(sp.get("attributes")) if isinstance(sp.get("attributes"), dict) else {}
        if peer_svc and not raw_attrs.get("peer.service"):
            raw_attrs["peer.service"] = peer_svc
        if http_status is not None and raw_attrs.get("http.response.status_code") is None:
            raw_attrs["http.response.status_code"] = http_status
        if route and not raw_attrs.get("http.route"):
            raw_attrs["http.route"] = route
        trace_records.append(
            {
                "id": _stable_id("TRC", f"{trace_id}:{span_id}:{idx}", idx),
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_span_id": _sanitize_text(sp.get("parent_span_id"), max_len=64) if sp.get("parent_span_id") else None,
                "service": _sanitize_text(sp.get("service") or service, max_len=64),
                "peer_service": peer_svc,
                "kind": span_kind,
                "span_kind": span_kind,
                "status": status_str,
                "status_code": status_str,
                "http_status": http_status,
                "route": route,
                "duration_ms": _to_float_or_none(sp.get("duration_ms")) or 0.0,
                "timestamp": _iso_utc(ts_epoch),
                "attributes": raw_attrs,
            }
        )

    change_records = [
        _normalize_change_record(ch)
        for ch in (changes or [])[:200]
        if isinstance(ch, dict)
    ]

    return {
        "metric": metric_records,
        "log": log_records,
        "trace": trace_records,
        "change": change_records,
    }


def _finalize_bundle(
    *,
    service: str,
    source_profile: str,
    start_dt: datetime,
    end_dt: datetime,
    observations: tuple[RequestObservation, ...],
    records: dict[str, list[dict[str, Any]]],
    correlated: dict[str, Any],
    title: str | None,
    request_counts: tuple[RequestCountInterval, ...] | None = None,
) -> FixtureBundle:
    dataset_id = f"LIVE-{service}"
    fingerprint_payload = {
        "source_profile": source_profile,
        "service": service,
        "start": start_dt.isoformat(),
        "end": end_dt.isoformat(),
        "request_count": len(observations),
        "request_counts": [asdict(item) for item in request_counts] if request_counts is not None else None,
        "records": records,
    }
    digest = sha256(
        json.dumps(fingerprint_payload, sort_keys=True, allow_nan=False, default=str).encode("utf-8")
    ).hexdigest()
    label = {"live_otel": "Live OTel", "synthetic_otlp": "Synthetic Dev"}.get(source_profile, "OTLP Direct")
    provenance = {
        "source_profile": source_profile,
        "label": label,
        "dataset_id": dataset_id,
        "service": service,
        "seed": None,
        "generator": "live_bundle_builder",
        "file": f"{source_profile}:{service}",
        "title": _sanitize_text(title, max_len=128) if title else f"{label} · {service}",
        "official_status": "SELF_GENERATED_SYNTHETIC" if source_profile == "synthetic_otlp" else "live",
        "deployment_scope": correlated.get("deployment_scope", {}),
        "sha256": digest,
        "adapter_status": dict(correlated.get("adapter_status") or {}),
        "degraded_mode": bool(correlated.get("degraded_mode", False)),
        "gap_codes": list(correlated.get("gap_codes") or []),
    }
    return FixtureBundle(
        provenance=provenance,
        start=start_dt,
        end=end_dt,
        requests=observations,
        records=records,
        request_counts=request_counts,
    )


def build_bundle_from_correlated(
    service: str,
    start: float,
    end: float,
    correlated: dict[str, Any],
    changes: list[dict[str, Any]] | None = None,
    *,
    title: str | None = None,
    source_profile: str = "live_otel",
) -> FixtureBundle:
    """Convert correlated live telemetry (Prometheus/Loki/Tempo or OTLP) into a domain FixtureBundle."""
    if not isinstance(service, str) or not _SERVICE_NAME_RE.fullmatch(service):
        raise ValueError("service must match ^[A-Za-z0-9._-]{1,64}$.")
    dataset_id = f"LIVE-{service}"
    observations, eff_start, eff_end = _extract_observations(
        service=service,
        source_profile=source_profile,
        dataset_id=dataset_id,
        start_epoch=_validate_epoch(float(start), "start"),
        end_epoch=_validate_epoch(float(end), "end"),
        spans=list(correlated.get("spans") or []),
        logs=list(correlated.get("logs") or []),
    )
    metrics = list(correlated.get("metrics") or ())[:MAX_OTLP_RECORDS]
    counts = request_counter_intervals(metrics, service, eff_start, eff_end)
    scope_evidence = [item.get("labels") or {} for item in metrics] + [
        span.get("attributes") or {} for span in correlated.get("spans") or () if span.get("service") == service
    ]
    scope: dict[str, Any] = {}
    for key, aliases in (("environment", ("deployment.environment.name", "deployment_environment_name", "environment")),
                         ("cluster", ("k8s.cluster.name", "k8s_cluster_name", "cluster"))):
        present = {str(labels[alias]) for labels in scope_evidence for alias in aliases if labels.get(alias)}
        if len(present) == 1:
            scope[key] = present.pop()
        elif len(present) > 1:
            scope["ambiguous"] = True
    if scope.get("ambiguous"):
        counts = ()
    start_dt = datetime.fromtimestamp(eff_start, tz=UTC)
    end_dt = datetime.fromtimestamp(eff_end, tz=UTC)
    records = _build_records(
        service=service,
        win_start_iso=start_dt.isoformat(),
        win_end_iso=end_dt.isoformat(),
        start_epoch=eff_start,
        correlated=correlated,
        changes=changes,
    )
    return _finalize_bundle(
        service=service,
        source_profile=source_profile,
        start_dt=start_dt,
        end_dt=end_dt,
        observations=observations,
        records=records,
        correlated={**correlated, "deployment_scope": scope},
        title=title,
        request_counts=counts if counts or scope.get("ambiguous") or source_profile == "live_otel" else None,
    )


_COMPACT_BLOCKS: tuple[tuple[str, str], ...] = (
    ("metric", "metric_series"),
    ("log", "log_lines"),
    ("trace", "trace_spans"),
    ("change", "config_revisions"),
)
_OTLP_TOP_KEYS = frozenset({"resourceSpans", "resourceMetrics", "resourceLogs"})
_MAX_COMPACT_OBSERVATIONS = 100_000


def _build_bundle_from_compact_dataset(
    payload: dict[str, Any],
    changes: list[dict[str, Any]] | None,
    *,
    service: str | None,
    title: str | None,
) -> FixtureBundle:
    """Parse CHA-BAGAN compact telemetry JSON (`window` + `request_observations` + evidence blocks)."""
    window = payload.get("window")
    req_block = payload.get("request_observations")
    if not isinstance(window, dict) or not isinstance(req_block, dict):
        raise TypeError("Compact telemetry JSON requires 'window' and 'request_observations' objects.")
    raw_rows = req_block.get("rows")
    if not isinstance(raw_rows, list) or len(raw_rows) > _MAX_COMPACT_OBSERVATIONS:
        raise ValueError(f"Compact 'request_observations.rows' must be a list of at most {_MAX_COMPACT_OBSERVATIONS} rows.")
    start_dt = parse_time(str(window.get("start") or ""))
    end_dt = parse_time(str(window.get("end") or ""))
    if start_dt >= end_dt:
        raise ValueError("Compact telemetry window end must follow start.")

    records: dict[str, list[dict[str, Any]]] = {}
    for kind, block_key in _COMPACT_BLOCKS:
        raw_items = payload.get(block_key)
        if raw_items is None:
            records[kind] = []
            continue
        if not isinstance(raw_items, list):
            raise TypeError(f"Compact telemetry '{block_key}' must be a list.")
        cleaned_items: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items[:MAX_OTLP_RECORDS], 1):
            if not isinstance(item, dict):
                raise TypeError(f"Compact telemetry '{block_key}[{idx - 1}]' must be an object.")
            rec = _sanitize_value(item)
            if not isinstance(rec.get("id"), str) or not rec["id"].strip():
                rec["id"] = _stable_id(kind[:3].upper(), f"compact:{block_key}:{idx}", idx)
            if kind == "change":
                rec = _normalize_change_record(rec)
            cleaned_items.append(rec)
        records[kind] = cleaned_items

    if changes:
        seen_ids = {item.get("id") for item in records["change"] if item.get("id")}
        for ch in changes[:200]:
            if not isinstance(ch, dict):
                continue
            norm = _normalize_change_record(ch)
            if norm["id"] not in seen_ids:
                seen_ids.add(norm["id"])
                records["change"].append(norm)

    # Infer service: prefer caller-specified service if present in observations, else most common observation service.
    temp_obs = parse_compact_observations(payload, "otlp_direct", "UPLOAD")
    obs_services: dict[str, int] = {}
    for row in temp_obs:
        obs_services[row.service] = obs_services.get(row.service, 0) + 1
    if service and _SERVICE_NAME_RE.fullmatch(service) and (not obs_services or service in obs_services):
        target_service = service
    elif obs_services:
        target_service = max(obs_services.items(), key=lambda item: item[1])[0]
    else:
        target_service = service or "payments-api"
    if not _SERVICE_NAME_RE.fullmatch(target_service):
        raise ValueError("service must match ^[A-Za-z0-9._-]{1,64}$.")

    dataset_id = f"UPLOAD-{target_service}"
    observations = parse_compact_observations(payload, "otlp_direct", dataset_id)
    return _finalize_bundle(
        service=target_service,
        source_profile="otlp_direct",
        start_dt=start_dt,
        end_dt=end_dt,
        observations=observations,
        records=records,
        correlated={
            "adapter_status": {"compact_upload": "ok"},
            "degraded_mode": False,
            "gap_codes": [],
            "deployment_scope": {},
        },
        title=title or f"Uploaded Telemetry · {target_service}",
        request_counts=None,
    )


def build_bundle_from_otlp(
    payload: dict[str, Any],
    changes: list[dict[str, Any]] | None = None,
    *,
    service: str | None = None,
    title: str | None = None,
    now_epoch: float | None = None,
) -> FixtureBundle:
    """Parse standard OTLP/HTTP JSON or CHA-BAGAN compact telemetry JSON directly into a FixtureBundle."""
    if not isinstance(payload, dict):
        raise TypeError("Telemetry payload must be a JSON object.")
    if "request_observations" in payload and "window" in payload:
        return _build_bundle_from_compact_dataset(payload, changes, service=service, title=title)
    if not (_OTLP_TOP_KEYS & set(payload)):
        raise ValueError(
            "Unsupported telemetry JSON format: provide standard OTLP/HTTP JSON "
            "(resourceSpans, resourceMetrics, or resourceLogs) or CHA-BAGAN compact telemetry JSON "
            "(window + request_observations)."
        )
    parsed = parse_otlp_http_payload(payload, default_service=service or "payments-api", now_epoch=now_epoch)
    target_service = service or parsed["service"]
    return build_bundle_from_correlated(
        target_service,
        parsed["window_start"],
        parsed["window_end"],
        parsed,
        changes=changes,
        title=title or f"OTLP Ingest · {target_service}",
        source_profile="synthetic_otlp" if parsed["contains_synthetic"] else "otlp_direct",
    )


def attach_changes(bundle: FixtureBundle, changes: list[dict[str, Any]]) -> FixtureBundle:
    """Attach normalized change records to an already-built FixtureBundle without re-parsing."""
    existing = list(bundle.records.get("change") or ())
    seen_ids = {item.get("id") for item in existing if item.get("id")}
    merged_changes = list(existing)
    for ch in changes[:200]:
        if not isinstance(ch, dict):
            continue
        norm = _normalize_change_record(ch)
        if norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            merged_changes.append(norm)
    records = {**bundle.records, "change": merged_changes}
    correlated_stub = {
        "adapter_status": bundle.provenance.get("adapter_status", {}),
        "degraded_mode": bundle.provenance.get("degraded_mode", False),
        "gap_codes": bundle.provenance.get("gap_codes", []),
        "deployment_scope": bundle.provenance.get("deployment_scope", {}),
    }
    return _finalize_bundle(
        service=str(bundle.provenance.get("service") or "payments-api"),
        source_profile=str(bundle.provenance.get("source_profile") or "otlp_direct"),
        start_dt=bundle.start,
        end_dt=bundle.end,
        observations=bundle.requests,
        records=records,
        correlated=correlated_stub,
        title=bundle.provenance.get("title"),
        request_counts=bundle.request_counts,
    )


def serialize_bundle_snapshot(bundle: FixtureBundle) -> dict[str, Any]:
    """Serialize a live FixtureBundle into a compact JSON-safe snapshot for recompute_slo()."""
    return {
        "provenance": bundle.provenance,
        "start": bundle.start.isoformat(),
        "end": bundle.end.isoformat(),
        "requests": [
            {
                "raw_id": r.raw_id,
                "scoped_id": r.scoped_id,
                "timestamp": r.timestamp.isoformat(),
                "route": r.route,
                "service": r.service,
                "outcome": r.outcome,
                "attempt_number": r.attempt_number,
                "is_canary": r.is_canary,
                "mesh_rejected": r.mesh_rejected,
                "latency_ms": r.latency_ms,
            }
            for r in bundle.requests
        ],
        "records": bundle.records,
        "request_counts": None if bundle.request_counts is None else [
            {**asdict(item), "start": item.start.isoformat(), "end": item.end.isoformat()}
            for item in bundle.request_counts
        ],
    }


def deserialize_bundle_snapshot(snapshot: dict[str, Any]) -> FixtureBundle:
    """Reconstruct a FixtureBundle from its persisted compact snapshot."""
    start = datetime.fromisoformat(snapshot["start"]).astimezone(UTC)
    end = datetime.fromisoformat(snapshot["end"]).astimezone(UTC)
    if end <= start:
        end = start + timedelta(seconds=60)
    requests = tuple(
        RequestObservation(
            raw_id=str(item["raw_id"]),
            scoped_id=str(item["scoped_id"]),
            timestamp=datetime.fromisoformat(item["timestamp"]).astimezone(UTC),
            route=str(item["route"]),
            service=str(item["service"]),
            outcome=str(item["outcome"]),
            attempt_number=int(item["attempt_number"]),
            is_canary=bool(item["is_canary"]),
            mesh_rejected=bool(item["mesh_rejected"]),
            latency_ms=float(item["latency_ms"]),
        )
        for item in snapshot.get("requests", ())
    )
    raw_counts = snapshot.get("request_counts")
    counts = None if raw_counts is None else tuple(RequestCountInterval(
        datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"]),
        item["total"], item["errors"], item["route"], tuple(item["exclusions"]),
    ) for item in raw_counts)
    if counts is None and snapshot["provenance"].get("source_profile") == "live_otel":
        counts = ()
    return FixtureBundle(
        provenance=dict(snapshot["provenance"]),
        start=start,
        end=end,
        requests=requests,
        records=dict(snapshot.get("records") or {"metric": [], "log": [], "trace": [], "change": []}),
        request_counts=counts,
    )


class LiveTelemetryBundleBuilder:
    """Adapter implementing TelemetryIngestPort for live OTel and direct OTLP payloads."""

    def build_from_correlated(
        self,
        service: str,
        start: float,
        end: float,
        correlated: dict[str, Any],
        changes: list[dict[str, Any]] | None = None,
        *,
        title: str | None = None,
    ) -> FixtureBundle:
        return build_bundle_from_correlated(service, start, end, correlated, changes=changes, title=title)

    def build_from_otlp(
        self,
        payload: dict[str, Any],
        changes: list[dict[str, Any]] | None = None,
        *,
        service: str | None = None,
        title: str | None = None,
    ) -> FixtureBundle:
        return build_bundle_from_otlp(payload, changes=changes, service=service, title=title)

    def attach_changes(self, bundle: FixtureBundle, changes: list[dict[str, Any]]) -> FixtureBundle:
        return attach_changes(bundle, changes)

    def serialize_snapshot(self, bundle: FixtureBundle) -> dict[str, Any]:
        return serialize_bundle_snapshot(bundle)

    def deserialize_snapshot(self, snapshot: dict[str, Any]) -> FixtureBundle:
        return deserialize_bundle_snapshot(snapshot)
