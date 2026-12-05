from __future__ import annotations

import base64
import binascii
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cha_bagan.domain.services.self_observability import CircuitBreaker

HttpGet = Callable[[str, float], str | bytes | dict[str, Any]]
NowFn = Callable[[], float]

SEMCONV_LABEL_MAP: dict[str, str] = {
    "service.name": "service",
    "service_name": "service",
    "http.status_code": "http_status",
    "http_status_code": "http_status",
    "http.response.status_code": "http_status",
    "http_response_status_code": "http_status",
    "http.route": "route",
    "http_route": "route",
    "http.method": "http_method",
    "http.request.method": "http_method",
    "http_request_method": "http_method",
    "net.peer.name": "peer_service",
    "server.address": "peer_service",
    "peer.service": "peer_service",
    "peer_service": "peer_service",
    "k8s.pod.name": "pod",
    "k8s_pod_name": "pod",
    "k8s.namespace.name": "namespace",
    "k8s_namespace_name": "namespace",
    "traceID": "trace_id",
    "traceId": "trace_id",
    "spanID": "span_id",
    "spanId": "span_id",
}

_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_LOGFMT_RE = re.compile(r'([A-Za-z0-9_.-]+)=("[^"]*"|\S+)')
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h)$")
_VALID_TRACE_ID_RE = re.compile(r"[0-9a-fA-F]{16,32}|[A-Za-z0-9_-]{8,64}")
_MAX_HTTP_RESPONSE_BYTES = 5_000_000

_OTLP_SPAN_KIND_INT: dict[int, str] = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}

_OTLP_STATUS_INT: dict[int, str] = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


class TelemetryQueryError(RuntimeError):
    """Raised when a live telemetry backend query fails."""


class CircuitOpenError(TelemetryQueryError):
    """Raised when a telemetry adapter's circuit breaker is OPEN."""


class QueryBudgetExceededError(TelemetryQueryError):
    """Raised when an incident's bounded telemetry query budget is exhausted."""


class QueryBudget:
    """Bounds total telemetry backend queries issued for a single incident."""

    def __init__(self, max_queries: int = 20) -> None:
        if type(max_queries) is not int or max_queries < 1:
            raise ValueError("max_queries must be an integer >= 1")
        self.max_queries = max_queries
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_queries - self.used)

    def consume(self, count: int = 1) -> None:
        if self.used + count > self.max_queries:
            raise QueryBudgetExceededError(
                f"Query budget exhausted ({self.used}/{self.max_queries} queries used)."
            )
        self.used += count


def _is_valid_trace_id(tid: Any) -> bool:
    if not isinstance(tid, str) or not tid:
        return False
    if tid in {".", ".."} or "/" in tid or "\\" in tid or "%" in tid or ".." in tid:
        return False
    return _VALID_TRACE_ID_RE.fullmatch(tid) is not None


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url must be a non-empty http(s) URL")
    cleaned = base_url.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"base_url contains whitespace or control characters: {base_url!r}")
    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"base_url must use http or https scheme, got {parts.scheme!r}")
    if not parts.hostname:
        raise ValueError(f"base_url must include a non-empty hostname: {base_url!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not include embedded credentials")
    if parts.query or parts.fragment:
        raise ValueError("base_url must not include query parameters or fragments")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"base_url has an invalid port: {base_url!r}") from exc
    return cleaned.rstrip("/")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect ({code}) refused for telemetry adapter",
            headers,
            fp,
        )

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect ({code}) refused for telemetry adapter",
            headers,
            fp,
        )

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _default_http_get(
    url: str,
    timeout: float = 5.0,
    *,
    max_bytes: int = _MAX_HTTP_RESPONSE_BYTES,
) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise TelemetryQueryError(f"Refusing non-HTTP(S) URL: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise TelemetryQueryError(f"Refusing URL with embedded credentials: {url!r}")
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TelemetryQueryError(f"HTTP GET failed for {url}: {exc}") from exc
    if len(raw) > max_bytes:
        raise TelemetryQueryError(
            f"HTTP response from {url} exceeded maximum allowed size ({max_bytes} bytes)"
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TelemetryQueryError(f"Invalid UTF-8 payload from {url}: {exc}") from exc


def _decode_json_payload(raw: str | bytes | dict[str, Any], url: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
        raise TelemetryQueryError(f"Invalid JSON payload from {url}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TelemetryQueryError(f"Expected JSON object payload from {url}")
    return parsed


def normalize_semconv_labels(labels: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize old and new OpenTelemetry semantic convention label/attribute keys."""
    if not labels:
        return {}
    normalized: dict[str, Any] = {}
    # Pass 1: copy already-canonical keys first so aliases do not clobber canonical values.
    for key, value in labels.items():
        if key not in SEMCONV_LABEL_MAP:
            normalized[key] = value
    # Pass 2: map legacy/new OTel semconv aliases to canonical names.
    for key, value in labels.items():
        canonical = SEMCONV_LABEL_MAP.get(key)
        if canonical is not None and (canonical not in normalized or normalized[canonical] in (None, "")):
            normalized[canonical] = value
    return normalized


def parse_traceparent(value: object) -> tuple[bool, str | None, str | None]:
    """Validate W3C traceparent header and extract (is_valid, trace_id, parent_span_id)."""
    if not isinstance(value, str):
        return False, None, None
    match = _TRACEPARENT_RE.match(value.strip().lower())
    if not match:
        return False, None, None
    trace_id, span_id = match.group(1), match.group(2)
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return False, None, None
    return True, trace_id, span_id


def _parse_step_seconds(step: str | float) -> float:
    if isinstance(step, bool):
        raise TypeError(f"Invalid step duration: {step!r}")
    if isinstance(step, (int, float)):
        val = float(step)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"step must be a positive finite number, got {step!r}")
        return val
    if not isinstance(step, str):
        raise TypeError(f"Invalid step duration: {step!r}")
    match = _DURATION_RE.match(step.strip())
    if not match:
        raise ValueError(f"Invalid step duration: {step!r}")
    amount = float(match.group(1))
    unit = match.group(2)
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
    val = amount * scale
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"step must be > 0, got {step!r}")
    return val


_MAX_OTLP_ATTR_DEPTH = 16


def _otlp_attr_value(raw_value: Any, _depth: int = 0) -> Any:
    if _depth > _MAX_OTLP_ATTR_DEPTH:
        raise ValueError(f"OTLP attribute nesting depth exceeds maximum ({_MAX_OTLP_ATTR_DEPTH}).")
    if not isinstance(raw_value, dict):
        return raw_value
    for key in ("stringValue", "boolValue", "doubleValue"):
        if key in raw_value:
            val = raw_value[key]
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError("OTLP attribute contains non-finite float.")
            return val
    if "intValue" in raw_value:
        try:
            return int(raw_value["intValue"])
        except (TypeError, ValueError):
            return raw_value["intValue"]
    if "arrayValue" in raw_value and isinstance(raw_value["arrayValue"], dict):
        return [_otlp_attr_value(v, _depth + 1) for v in raw_value["arrayValue"].get("values", [])]
    if "kvlistValue" in raw_value and isinstance(raw_value["kvlistValue"], dict):
        return {
            str(item["key"]): _otlp_attr_value(item.get("value"), _depth + 1)
            for item in raw_value["kvlistValue"].get("values", [])
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
    return raw_value


def parse_otlp_attr_value(raw_value: Any) -> Any:
    return _otlp_attr_value(raw_value, 0)


def otlp_attributes_to_dict(attrs: Any) -> dict[str, Any]:
    return _otlp_attributes_to_dict(attrs)


def normalize_span_kind(raw_kind: Any) -> str:
    return _normalize_span_kind(raw_kind)


def normalize_status_code(raw_status: Any) -> str:
    return _normalize_status_code(raw_status)


def parse_log_line(line: str) -> dict[str, Any]:
    return _parse_log_line(line)


_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]+$")


def normalize_otel_id(raw: Any, expected_bytes: int) -> str:
    """Normalize hex or Protobuf-JSON Base64 OTel trace/span IDs to lowercase hex."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) == expected_bytes * 2 and _HEX_ID_RE.fullmatch(text):
        return text.lower()
    # Protobuf JSON encoding for 16-byte traceId is 24 Base64 chars; 8-byte spanId is 12 Base64 chars.
    expected_b64_len = ((expected_bytes + 2) // 3) * 4
    if len(text) == expected_b64_len:
        try:
            decoded = base64.b64decode(text, validate=True)
            if len(decoded) == expected_bytes:
                return decoded.hex()
        except (binascii.Error, ValueError):
            pass
    return text


def _otlp_attributes_to_dict(attrs: Any) -> dict[str, Any]:
    if isinstance(attrs, dict):
        return dict(attrs)
    result: dict[str, Any] = {}
    if isinstance(attrs, list):
        for item in attrs:
            if isinstance(item, dict) and isinstance(item.get("key"), str):
                result[item["key"]] = _otlp_attr_value(item.get("value"))
    return result


def _normalize_span_kind(raw_kind: Any) -> str:
    if isinstance(raw_kind, int):
        return _OTLP_SPAN_KIND_INT.get(raw_kind, "UNSPECIFIED")
    text = str(raw_kind or "UNSPECIFIED").upper()
    if text.startswith("SPAN_KIND_"):
        return text.removeprefix("SPAN_KIND_")
    return text


def _normalize_status_code(raw_status: Any) -> str:
    code = raw_status.get("code") if isinstance(raw_status, dict) else raw_status
    if isinstance(code, int):
        return _OTLP_STATUS_INT.get(code, "UNSET")
    text = str(code or "UNSET").upper()
    if text.startswith("STATUS_CODE_"):
        return text.removeprefix("STATUS_CODE_")
    return text


def _parse_log_line(line: str) -> dict[str, Any]:
    stripped = line.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    extracted: dict[str, Any] = {}
    for match in _LOGFMT_RE.finditer(stripped):
        key = match.group(1)
        val = match.group(2)
        if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
            val = val[1:-1]
        extracted[key] = val
    return extracted


class _BaseHttpTelemetryAdapter:
    def __init__(
        self,
        base_url: str,
        http_get: HttpGet | None = None,
        breaker: CircuitBreaker | None = None,
        *,
        timeout: float = 5.0,
        now_fn: NowFn | None = None,
    ) -> None:
        self.base_url = _validate_base_url(base_url)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("timeout must be a positive finite number")
        timeout_f = float(timeout)
        if not math.isfinite(timeout_f) or timeout_f <= 0.0:
            raise ValueError("timeout must be a positive finite number")
        self._http_get = http_get or _default_http_get
        self.breaker = breaker or CircuitBreaker()
        self.timeout = timeout_f
        self._now_fn = now_fn or time.time

    def breaker_snapshot(self) -> dict[str, Any]:
        return self.breaker.snapshot(float(self._now_fn()))

    def _execute_get(
        self,
        url: str,
        *,
        budget: QueryBudget | None = None,
        require_success_status: bool = False,
    ) -> dict[str, Any]:
        now = float(self._now_fn())
        if not self.breaker.allow_request(now):
            raise CircuitOpenError(f"Circuit breaker OPEN for {self.base_url}; refusing query {url}")
        if budget is not None:
            budget.consume(1)
        try:
            raw = self._http_get(url, self.timeout)
            payload = _decode_json_payload(raw, url)
            if require_success_status and payload.get("status") != "success":
                raise TelemetryQueryError(f"Backend error for {url}: {payload.get('error', payload)}")
        except TelemetryQueryError as exc:
            self.breaker.record_failure(now, str(exc))
            raise
        except Exception as exc:
            self.breaker.record_failure(now, str(exc))
            raise TelemetryQueryError(f"Telemetry request failed for {url}: {exc}") from exc
        self.breaker.record_success()
        return payload


class PrometheusMetricsAdapter(_BaseHttpTelemetryAdapter):
    """Live Prometheus HTTP API adapter for PromQL range queries and exemplars."""

    def query_range(
        self,
        promql: str,
        start: float | str,
        end: float | str,
        step: str = "60s",
        *,
        budget: QueryBudget | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        params = urllib.parse.urlencode(
            {"query": promql, "start": str(start), "end": str(end), "step": str(step)}
        )
        query_url = f"{self.base_url}/api/v1/query_range?{params}"
        payload = self._execute_get(query_url, budget=budget, require_success_status=True)

        raw_data = payload.get("data")
        if raw_data is None:
            data: dict[str, Any] = {}
        elif isinstance(raw_data, dict):
            data = raw_data
        else:
            raise TelemetryQueryError(f"Malformed Prometheus data object from {query_url}")

        raw_results = data.get("result")
        if raw_results is None:
            results: list[Any] = []
        elif isinstance(raw_results, list):
            results = raw_results
        else:
            raise TelemetryQueryError(f"Malformed Prometheus result list from {query_url}")

        series: list[dict[str, Any]] = []
        for entry in results:
            if not isinstance(entry, dict):
                raise TelemetryQueryError(f"Malformed Prometheus series entry from {query_url}")
            raw_metric_obj = entry.get("metric")
            if raw_metric_obj is not None and not isinstance(raw_metric_obj, dict):
                raise TelemetryQueryError(f"Malformed Prometheus metric labels from {query_url}")
            raw_metric = dict(raw_metric_obj or {})
            metric_name = str(raw_metric.pop("__name__", "") or "")
            labels = normalize_semconv_labels(raw_metric)
            raw_values = entry.get("values")
            if raw_values is None and "value" in entry:
                raw_values = [entry["value"]]
            if raw_values is not None and not isinstance(raw_values, list):
                raise TelemetryQueryError(f"Malformed Prometheus series values from {query_url}")

            seen_timestamps: set[float] = set()
            points: list[dict[str, float]] = []
            duplicates_in_series = 0
            for pair in raw_values or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                try:
                    ts = float(pair[0])
                    val = float(pair[1])
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(ts) and math.isfinite(val)):
                    continue
                if ts in seen_timestamps:
                    duplicates_in_series += 1
                    continue
                seen_timestamps.add(ts)
                points.append({"timestamp": ts, "value": val})
            points.sort(key=lambda p: p["timestamp"])

            raw_inline_exemplars = entry.get("exemplars")
            if raw_inline_exemplars is not None and not isinstance(raw_inline_exemplars, list):
                raise TelemetryQueryError(f"Malformed Prometheus inline exemplars from {query_url}")
            inline_exemplars: list[dict[str, Any]] = []
            for ex in raw_inline_exemplars or []:
                if not isinstance(ex, dict):
                    raise TelemetryQueryError(f"Malformed Prometheus exemplar entry from {query_url}")
                raw_ex_labels = ex.get("labels")
                if raw_ex_labels is not None and not isinstance(raw_ex_labels, dict):
                    raise TelemetryQueryError(f"Malformed Prometheus exemplar labels from {query_url}")
                ex_labels = normalize_semconv_labels(raw_ex_labels)
                try:
                    ex_value = float(ex.get("value", 0.0))
                    ex_timestamp = float(ex.get("timestamp", 0.0))
                except (TypeError, ValueError) as exc:
                    raise TelemetryQueryError(
                        f"Malformed Prometheus exemplar numeric fields from {query_url}: {exc}"
                    ) from exc
                if not (math.isfinite(ex_value) and math.isfinite(ex_timestamp)):
                    continue
                inline_exemplars.append(
                    {
                        "metric": metric_name,
                        "series_labels": labels,
                        "labels": ex_labels,
                        "trace_id": ex_labels.get("trace_id"),
                        "span_id": ex_labels.get("span_id"),
                        "value": ex_value,
                        "timestamp": ex_timestamp,
                        "query_url": query_url,
                    }
                )

            series.append(
                {
                    "name": metric_name,
                    "labels": labels,
                    "values": points,
                    "exemplars": inline_exemplars,
                    "duplicates_collapsed": duplicates_in_series,
                    "query_url": query_url,
                }
            )
        return series, query_url

    def query_exemplars(
        self,
        promql: str,
        start: float | str,
        end: float | str,
        *,
        budget: QueryBudget | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        params = urllib.parse.urlencode({"query": promql, "start": str(start), "end": str(end)})
        query_url = f"{self.base_url}/api/v1/query_exemplars?{params}"
        payload = self._execute_get(query_url, budget=budget, require_success_status=True)

        raw_groups = payload.get("data")
        if raw_groups is None:
            groups: list[Any] = []
        elif isinstance(raw_groups, list):
            groups = raw_groups
        else:
            raise TelemetryQueryError(f"Malformed Prometheus exemplars data from {query_url}")

        exemplars: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict):
                raise TelemetryQueryError(f"Malformed Prometheus exemplar group from {query_url}")
            raw_series_labels_obj = group.get("seriesLabels")
            if raw_series_labels_obj is not None and not isinstance(raw_series_labels_obj, dict):
                raise TelemetryQueryError(
                    f"Malformed Prometheus exemplar seriesLabels from {query_url}"
                )
            raw_series_labels = dict(raw_series_labels_obj or {})
            metric_name = str(raw_series_labels.pop("__name__", "") or "")
            series_labels = normalize_semconv_labels(raw_series_labels)
            group_exemplars = group.get("exemplars")
            if group_exemplars is not None and not isinstance(group_exemplars, list):
                raise TelemetryQueryError(
                    f"Malformed Prometheus exemplar list from {query_url}"
                )
            for ex in group_exemplars or []:
                if not isinstance(ex, dict):
                    raise TelemetryQueryError(f"Malformed Prometheus exemplar entry from {query_url}")
                raw_ex_labels = ex.get("labels")
                if raw_ex_labels is not None and not isinstance(raw_ex_labels, dict):
                    raise TelemetryQueryError(f"Malformed Prometheus exemplar labels from {query_url}")
                ex_labels = normalize_semconv_labels(raw_ex_labels)
                try:
                    ex_value = float(ex.get("value", 0.0))
                    ex_timestamp = float(ex.get("timestamp", 0.0))
                except (TypeError, ValueError) as exc:
                    raise TelemetryQueryError(
                        f"Malformed Prometheus exemplar numeric fields from {query_url}: {exc}"
                    ) from exc
                if not (math.isfinite(ex_value) and math.isfinite(ex_timestamp)):
                    continue
                exemplars.append(
                    {
                        "metric": metric_name,
                        "series_labels": series_labels,
                        "labels": ex_labels,
                        "trace_id": ex_labels.get("trace_id"),
                        "span_id": ex_labels.get("span_id"),
                        "value": ex_value,
                        "timestamp": ex_timestamp,
                        "query_url": query_url,
                    }
                )
        return exemplars, query_url


class LokiLogsAdapter(_BaseHttpTelemetryAdapter):
    """Live Loki HTTP API adapter for LogQL range queries."""

    def query_range(
        self,
        logql: str,
        start: float | str,
        end: float | str,
        limit: int = 200,
        *,
        budget: QueryBudget | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        params = urllib.parse.urlencode(
            {"query": logql, "start": str(start), "end": str(end), "limit": str(limit)}
        )
        query_url = f"{self.base_url}/loki/api/v1/query_range?{params}"
        payload = self._execute_get(query_url, budget=budget, require_success_status=True)

        raw_data = payload.get("data")
        if raw_data is None:
            data: dict[str, Any] = {}
        elif isinstance(raw_data, dict):
            data = raw_data
        else:
            raise TelemetryQueryError(f"Malformed Loki data object from {query_url}")

        raw_streams = data.get("result")
        if raw_streams is None:
            streams: list[Any] = []
        elif isinstance(raw_streams, list):
            streams = raw_streams
        else:
            raise TelemetryQueryError(f"Malformed Loki result list from {query_url}")

        logs: list[dict[str, Any]] = []
        for stream_entry in streams:
            if not isinstance(stream_entry, dict):
                raise TelemetryQueryError(f"Malformed Loki stream entry from {query_url}")
            raw_stream_labels = stream_entry.get("stream")
            if raw_stream_labels is not None and not isinstance(raw_stream_labels, dict):
                raise TelemetryQueryError(f"Malformed Loki stream labels from {query_url}")
            stream_labels = normalize_semconv_labels(raw_stream_labels)
            raw_stream_values = stream_entry.get("values")
            if raw_stream_values is not None and not isinstance(raw_stream_values, list):
                raise TelemetryQueryError(f"Malformed Loki stream values from {query_url}")
            for pair in raw_stream_values or []:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                raw_ts, raw_line = pair[0], str(pair[1])
                try:
                    ts_ns = int(raw_ts)
                except (TypeError, ValueError) as exc:
                    raise TelemetryQueryError(
                        f"Malformed Loki log timestamp from {query_url}: {raw_ts!r}"
                    ) from exc
                ts_seconds = ts_ns / 1e9 if ts_ns > 1_000_000_000_000 else float(ts_ns)
                parsed = normalize_semconv_labels(_parse_log_line(raw_line))

                traceparent = parsed.get("traceparent") or stream_labels.get("traceparent")
                tp_valid: bool | None = None
                tp_trace_id: str | None = None
                if traceparent is not None:
                    tp_valid, tp_trace_id, _ = parse_traceparent(traceparent)

                valid_trace_id: str | None = None
                for raw_tid in (parsed.get("trace_id"), stream_labels.get("trace_id"), tp_trace_id):
                    if raw_tid is None:
                        continue
                    candidate_tid = str(raw_tid).strip()
                    if _is_valid_trace_id(candidate_tid):
                        valid_trace_id = candidate_tid
                        break

                request_id = (
                    parsed.get("x-request-id")
                    or parsed.get("x_request_id")
                    or parsed.get("request_id")
                    or stream_labels.get("x-request-id")
                    or stream_labels.get("x_request_id")
                )
                response_flags = (
                    parsed.get("RESPONSE_FLAGS")
                    or parsed.get("response_flags")
                    or stream_labels.get("RESPONSE_FLAGS")
                    or stream_labels.get("response_flags")
                )
                reporter = parsed.get("reporter") or stream_labels.get("reporter")
                service = parsed.get("service") or stream_labels.get("service")
                route = parsed.get("route") or stream_labels.get("route")
                peer_service = parsed.get("peer_service") or stream_labels.get("peer_service")

                raw_status: Any = None
                for candidate_status in (
                    parsed.get("http_status"),
                    parsed.get("status"),
                    stream_labels.get("http_status"),
                ):
                    if candidate_status is not None and candidate_status != "":
                        raw_status = candidate_status
                        break
                http_status: int | None = None
                if raw_status is not None and not isinstance(raw_status, bool):
                    try:
                        http_status = int(raw_status)
                    except (TypeError, ValueError):
                        http_status = None

                logs.append(
                    {
                        "timestamp": ts_seconds,
                        "timestamp_ns": ts_ns,
                        "line": raw_line,
                        "labels": stream_labels,
                        "service": service,
                        "peer_service": peer_service,
                        "route": route,
                        "trace_id": valid_trace_id,
                        "x-request-id": str(request_id) if request_id else None,
                        "x_request_id": str(request_id) if request_id else None,
                        "RESPONSE_FLAGS": str(response_flags) if response_flags is not None else None,
                        "response_flags": str(response_flags) if response_flags is not None else None,
                        "reporter": str(reporter) if reporter else None,
                        "http_status": http_status,
                        "traceparent": traceparent,
                        "traceparent_valid": tp_valid,
                        "query_url": query_url,
                    }
                )
        return logs, query_url


class TempoTracesAdapter(_BaseHttpTelemetryAdapter):
    """Live Tempo HTTP API adapter for trace lookup, TraceQL search, and trace-gap detection."""

    def get_trace(
        self,
        trace_id: str,
        *,
        budget: QueryBudget | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        if not _is_valid_trace_id(trace_id):
            raise ValueError(f"Invalid trace_id: {trace_id!r}")
        encoded_id = urllib.parse.quote(trace_id, safe="")
        query_url = f"{self.base_url}/api/traces/{encoded_id}"
        payload = self._execute_get(query_url, budget=budget)

        spans = self._parse_spans(payload, query_url)
        gaps = self._detect_trace_gaps(trace_id, spans)
        return spans, gaps, query_url

    def search_traces(
        self,
        traceql: str,
        start: float | str,
        end: float | str,
        *,
        limit: int = 20,
        budget: QueryBudget | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        start_param = str(int(start)) if isinstance(start, (int, float)) and math.isfinite(start) else str(start)
        end_param = str(int(end)) if isinstance(end, (int, float)) and math.isfinite(end) else str(end)
        params = urllib.parse.urlencode(
            {"q": traceql, "start": start_param, "end": end_param, "limit": str(limit)}
        )
        query_url = f"{self.base_url}/api/search?{params}"
        payload = self._execute_get(query_url, budget=budget)
        raw_traces = payload.get("traces")
        if raw_traces is not None and not isinstance(raw_traces, list):
            raise TelemetryQueryError(f"Malformed Tempo traces list from {query_url}")
        traces: list[dict[str, Any]] = []
        for item in raw_traces or []:
            if not isinstance(item, dict):
                raise TelemetryQueryError(f"Malformed Tempo trace search item from {query_url}")
            tid = item.get("traceID") or item.get("trace_id")
            if not tid or not _is_valid_trace_id(str(tid)):
                continue
            try:
                duration_ms = float(item.get("durationMs", 0.0))
            except (TypeError, ValueError) as exc:
                raise TelemetryQueryError(
                    f"Malformed Tempo durationMs from {query_url}: {exc}"
                ) from exc
            if not math.isfinite(duration_ms):
                duration_ms = 0.0
            traces.append(
                {
                    "trace_id": str(tid),
                    "root_service": item.get("rootServiceName") or item.get("service"),
                    "root_trace_name": item.get("rootTraceName"),
                    "duration_ms": duration_ms,
                    "query_url": query_url,
                }
            )
        return traces, query_url

    def _parse_spans(self, payload: dict[str, Any], query_url: str) -> list[dict[str, Any]]:
        spans: list[dict[str, Any]] = []
        batches = payload.get("batches")
        if batches is not None:
            if not isinstance(batches, list):
                raise TelemetryQueryError(f"Malformed Tempo batches list from {query_url}")
            for batch in batches:
                if not isinstance(batch, dict):
                    raise TelemetryQueryError(f"Malformed Tempo batch object from {query_url}")
                resource = batch.get("resource")
                if resource is not None and not isinstance(resource, dict):
                    raise TelemetryQueryError(f"Malformed Tempo resource object from {query_url}")
                res_attrs = normalize_semconv_labels(
                    _otlp_attributes_to_dict((resource or {}).get("attributes"))
                )
                service = res_attrs.get("service")
                scope_groups = (
                    batch.get("scopeSpans")
                    if batch.get("scopeSpans") is not None
                    else batch.get("instrumentationLibrarySpans")
                )
                if scope_groups is not None and not isinstance(scope_groups, list):
                    raise TelemetryQueryError(f"Malformed Tempo scopeSpans list from {query_url}")
                for group in scope_groups or []:
                    if not isinstance(group, dict):
                        raise TelemetryQueryError(f"Malformed Tempo scopeSpans group from {query_url}")
                    raw_spans = group.get("spans")
                    if raw_spans is not None and not isinstance(raw_spans, list):
                        raise TelemetryQueryError(f"Malformed Tempo spans list from {query_url}")
                    for raw_span in raw_spans or []:
                        if not isinstance(raw_span, dict):
                            raise TelemetryQueryError(f"Malformed Tempo span object from {query_url}")
                        spans.append(self._normalize_span(raw_span, service, res_attrs, query_url))
        elif "spans" in payload and payload.get("spans") is not None:
            raw_spans = payload.get("spans")
            if not isinstance(raw_spans, list):
                raise TelemetryQueryError(f"Malformed Tempo spans list from {query_url}")
            for raw_span in raw_spans:
                if not isinstance(raw_span, dict):
                    raise TelemetryQueryError(f"Malformed Tempo span object from {query_url}")
                spans.append(self._normalize_span(raw_span, raw_span.get("service"), {}, query_url))
        return spans

    def _normalize_span(
        self,
        raw_span: dict[str, Any],
        resource_service: Any,
        resource_attrs: dict[str, Any],
        query_url: str,
    ) -> dict[str, Any]:
        span_attrs = normalize_semconv_labels(_otlp_attributes_to_dict(raw_span.get("attributes")))
        merged_attrs = {**resource_attrs, **span_attrs}
        span_trace_id = normalize_otel_id(raw_span.get("traceId") or raw_span.get("trace_id") or "", 16)
        span_id = normalize_otel_id(raw_span.get("spanId") or raw_span.get("span_id") or "", 8)
        raw_parent = raw_span.get("parentSpanId") or raw_span.get("parent_span_id") or ""
        parent_span_id = normalize_otel_id(raw_parent, 8) if raw_parent else None
        service = span_attrs.get("service") or resource_service or raw_span.get("service")
        kind = _normalize_span_kind(raw_span.get("kind"))
        status_code = _normalize_status_code(raw_span.get("status") or raw_span.get("status_code"))

        start_ns = raw_span.get("startTimeUnixNano")
        end_ns = raw_span.get("endTimeUnixNano")
        try:
            if start_ns is not None and end_ns is not None:
                duration_ms = max(0.0, (int(end_ns) - int(start_ns)) / 1_000_000.0)
            else:
                duration_ms = float(raw_span.get("duration_ms", 0.0))
        except (TypeError, ValueError) as exc:
            raise TelemetryQueryError(
                f"Malformed Tempo span timing fields from {query_url}: {exc}"
            ) from exc
        if not math.isfinite(duration_ms):
            duration_ms = 0.0

        request_id = (
            merged_attrs.get("x-request-id")
            or merged_attrs.get("x_request_id")
            or merged_attrs.get("http.request.header.x-request-id")
            or raw_span.get("x-request-id")
        )
        traceparent = merged_attrs.get("traceparent") or raw_span.get("traceparent")
        return {
            "trace_id": span_trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "service": str(service) if service else None,
            "peer_service": merged_attrs.get("peer_service"),
            "route": merged_attrs.get("route"),
            "http_status": merged_attrs.get("http_status"),
            "name": str(raw_span.get("name") or ""),
            "kind": kind,
            "start_ns": int(start_ns) if start_ns is not None else None,
            "end_ns": int(end_ns) if end_ns is not None else None,
            "duration_ms": duration_ms,
            "status_code": status_code,
            "attributes": merged_attrs,
            "x-request-id": str(request_id) if request_id else None,
            "x_request_id": str(request_id) if request_id else None,
            "traceparent": traceparent,
            "orphan_client": False,
            "query_url": query_url,
        }

    def _detect_trace_gaps(self, requested_trace_id: str, spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
        gaps: list[dict[str, Any]] = []
        if not spans:
            return gaps

        span_ids = {sp["span_id"] for sp in spans if sp["span_id"]}
        children_by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for sp in spans:
            if sp["parent_span_id"]:
                children_by_parent[sp["parent_span_id"]].append(sp)

        # 1. Broken traceparent detection
        broken_reasons: list[str] = []
        distinct_trace_ids = {sp["trace_id"] for sp in spans if sp["trace_id"]}
        if len(distinct_trace_ids) > 1 or (requested_trace_id and any(tid != requested_trace_id for tid in distinct_trace_ids)):
            broken_reasons.append(
                f"Span trace_ids {sorted(distinct_trace_ids)} do not match requested trace_id={requested_trace_id}."
            )

        for sp in spans:
            tp = sp.get("traceparent")
            if tp is not None:
                valid, tp_tid, _ = parse_traceparent(tp)
                if not valid or (sp["trace_id"] and tp_tid != sp["trace_id"].lower()):
                    broken_reasons.append(f"Span {sp['span_id']} has invalid/mismatched traceparent={tp!r}.")
            if sp["attributes"].get("traceparent_broken") is True or sp["attributes"].get("traceparent_dropped") is True:
                broken_reasons.append(f"Span {sp['span_id']} flagged traceparent_broken.")

        roots = [sp for sp in spans if not sp["parent_span_id"]]
        root_services = {sp["service"] for sp in roots if sp["service"]}
        if len(roots) > 1 and len(root_services) > 1:
            broken_reasons.append(
                f"Multiple detached root spans across services {sorted(root_services)} indicate broken traceparent propagation."
            )

        if broken_reasons:
            gaps.append(
                {
                    "code": "BROKEN_TRACEPARENT",
                    "trace_id": requested_trace_id,
                    "reason": " ".join(broken_reasons),
                    "details": {"trace_ids": sorted(distinct_trace_ids), "root_span_ids": [r["span_id"] for r in roots]},
                }
            )

        # 2. Split tail sampler & orphan CLIENT span detection
        missing_parent_spans = [
            sp for sp in spans if sp["parent_span_id"] and sp["parent_span_id"] not in span_ids
        ]
        orphan_clients: list[dict[str, Any]] = []
        for sp in spans:
            if sp["kind"] == "CLIENT" and not children_by_parent.get(sp["span_id"]):
                sp["orphan_client"] = True
                orphan_clients.append(sp)

        if missing_parent_spans or orphan_clients:
            reasons: list[str] = []
            if missing_parent_spans:
                missing_ids = sorted({str(sp["parent_span_id"]) for sp in missing_parent_spans})
                reasons.append(f"Missing parent spans {missing_ids} (dropped by split tail sampler).")
            if orphan_clients:
                orphan_ids = [sp["span_id"] for sp in orphan_clients]
                reasons.append(
                    f"Orphan CLIENT spans {orphan_ids} have no child SERVER spans (callee dropped by tail sampler); "
                    "retaining CLIENT spans as fault evidence."
                )
            gaps.append(
                {
                    "code": "SPLIT_TAIL_SAMPLER",
                    "trace_id": requested_trace_id,
                    "reason": " ".join(reasons),
                    "details": {
                        "missing_parent_span_ids": sorted({str(sp["parent_span_id"]) for sp in missing_parent_spans}),
                        "orphan_client_span_ids": [sp["span_id"] for sp in orphan_clients],
                    },
                }
            )

        if orphan_clients:
            gaps.append(
                {
                    "code": "ORPHAN_CLIENT_SPAN",
                    "trace_id": requested_trace_id,
                    "reason": (
                        f"Retained {len(orphan_clients)} orphan CLIENT span(s) without callee SERVER spans as valid evidence."
                    ),
                    "details": {
                        "spans": [
                            {
                                "span_id": sp["span_id"],
                                "service": sp["service"],
                                "peer_service": sp["peer_service"],
                                "status_code": sp["status_code"],
                                "http_status": sp["http_status"],
                            }
                            for sp in orphan_clients
                        ]
                    },
                }
            )

        return gaps


@dataclass(slots=True)
class _IncidentDedupState:
    seen_metric_points: dict[tuple[str, tuple[tuple[str, str], ...], float], float] = field(default_factory=dict)
    seen_logs: set[tuple[int, str, str, str, str]] = field(default_factory=set)
    seen_spans: set[tuple[str, str]] = field(default_factory=set)
    covered_windows: list[tuple[float, float]] = field(default_factory=list)


def _merge_windows(windows: list[tuple[float, float]]) -> list[list[float]]:
    if not windows:
        return []
    ordered = sorted(windows)
    merged: list[list[float]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


class LiveTelemetryCorrelator:
    """Correlates live Prometheus, Loki, and Tempo evidence with bounded query budget and R7 fault detection."""

    def __init__(
        self,
        metrics_adapter: PrometheusMetricsAdapter,
        logs_adapter: LokiLogsAdapter,
        traces_adapter: TempoTracesAdapter,
        *,
        max_queries: int = 20,
    ) -> None:
        if type(max_queries) is not int or max_queries < 1:
            raise ValueError("max_queries must be an integer >= 1")
        self.metrics_adapter = metrics_adapter
        self.logs_adapter = logs_adapter
        self.traces_adapter = traces_adapter
        self.max_queries = max_queries
        self._incident_dedup: dict[str, _IncidentDedupState] = {}
        self._incident_budgets: dict[str, QueryBudget] = {}

    def _dedup_state(self, incident_id: str | None) -> _IncidentDedupState:
        if incident_id is None:
            return _IncidentDedupState()
        return self._incident_dedup.setdefault(incident_id, _IncidentDedupState())

    def _budget_for(self, incident_id: str | None) -> QueryBudget:
        if incident_id is None:
            return QueryBudget(self.max_queries)
        return self._incident_budgets.setdefault(incident_id, QueryBudget(self.max_queries))

    def correlate(
        self,
        *,
        promql: str | None = None,
        logql: str | None = None,
        trace_ids: list[str] | tuple[str, ...] | None = None,
        traceql: str | None = None,
        exemplar_promql: str | None = None,
        start: float,
        end: float,
        step: str = "60s",
        log_limit: int = 200,
        incident_id: str | None = None,
    ) -> dict[str, Any]:
        budget = self._budget_for(incident_id)
        dedup = self._dedup_state(incident_id)
        if isinstance(start, bool) or isinstance(end, bool):
            raise TypeError("start and end must be finite numbers")
        start_f = float(start)
        end_f = float(end)
        if not (math.isfinite(start_f) and math.isfinite(end_f)) or end_f < start_f:
            raise ValueError("start and end must be finite numbers with end >= start")
        step_seconds = _parse_step_seconds(step)

        query_urls: list[str] = []
        degraded_reasons: list[str] = []
        adapter_status: dict[str, str] = {"prometheus": "skipped", "loki": "skipped", "tempo": "skipped"}
        budget_exhausted = False
        evidence_gaps: list[dict[str, Any]] = []

        metrics_series: list[dict[str, Any]] = []
        exemplars: list[dict[str, Any]] = []
        logs: list[dict[str, Any]] = []
        spans: list[dict[str, Any]] = []

        # 1. Prometheus range query
        if promql:
            try:
                metrics_series, prom_url = self.metrics_adapter.query_range(
                    promql, start, end, step=step, budget=budget
                )
                query_urls.append(prom_url)
                adapter_status["prometheus"] = "ok"
                for series in metrics_series:
                    exemplars.extend(series.get("exemplars") or [])
            except QueryBudgetExceededError as exc:
                budget_exhausted = True
                adapter_status["prometheus"] = "budget_exhausted"
                degraded_reasons.append(f"prometheus_budget_exhausted:{exc}")
            except CircuitOpenError as exc:
                adapter_status["prometheus"] = "circuit_open"
                degraded_reasons.append(f"prometheus_circuit_open:{exc}")
            except TelemetryQueryError as exc:
                adapter_status["prometheus"] = "error"
                degraded_reasons.append(f"prometheus_error:{exc}")

        # 2. Prometheus exemplars query
        exemplars_queried_ok = False
        exemplars_query_failed = False
        if exemplar_promql:
            if budget_exhausted:
                exemplars_query_failed = True
            else:
                try:
                    fetched_exemplars, ex_url = self.metrics_adapter.query_exemplars(
                        exemplar_promql, start, end, budget=budget
                    )
                    query_urls.append(ex_url)
                    exemplars.extend(fetched_exemplars)
                    exemplars_queried_ok = True
                    if adapter_status["prometheus"] == "skipped":
                        adapter_status["prometheus"] = "ok"
                except QueryBudgetExceededError as exc:
                    budget_exhausted = True
                    exemplars_query_failed = True
                    adapter_status["prometheus"] = "budget_exhausted"
                    degraded_reasons.append(f"prometheus_exemplars_budget_exhausted:{exc}")
                except CircuitOpenError as exc:
                    exemplars_query_failed = True
                    adapter_status["prometheus"] = "circuit_open"
                    degraded_reasons.append(f"prometheus_exemplars_circuit_open:{exc}")
                except TelemetryQueryError as exc:
                    exemplars_query_failed = True
                    adapter_status["prometheus"] = "error"
                    degraded_reasons.append(f"prometheus_exemplars_error:{exc}")

        # 3. Loki log range query
        if logql and not budget_exhausted:
            try:
                logs, loki_url = self.logs_adapter.query_range(
                    logql, start, end, limit=log_limit, budget=budget
                )
                query_urls.append(loki_url)
                adapter_status["loki"] = "ok"
            except QueryBudgetExceededError as exc:
                budget_exhausted = True
                adapter_status["loki"] = "budget_exhausted"
                degraded_reasons.append(f"loki_budget_exhausted:{exc}")
            except CircuitOpenError as exc:
                adapter_status["loki"] = "circuit_open"
                degraded_reasons.append(f"loki_circuit_open:{exc}")
            except TelemetryQueryError as exc:
                adapter_status["loki"] = "error"
                degraded_reasons.append(f"loki_error:{exc}")

        # 4. Tempo TraceQL search + per-trace lookup
        discovered_trace_ids: list[str] = []
        seen_tid_order: set[str] = set()

        def _add_tid(candidate: Any) -> None:
            if _is_valid_trace_id(candidate) and candidate not in seen_tid_order:
                seen_tid_order.add(candidate)
                discovered_trace_ids.append(candidate)

        for tid in trace_ids or ():
            _add_tid(tid)
        for ex in exemplars:
            _add_tid(ex.get("trace_id"))
        for lg in logs:
            _add_tid(lg.get("trace_id"))

        if traceql and not budget_exhausted:
            try:
                found_traces, search_url = self.traces_adapter.search_traces(
                    traceql, start, end, budget=budget
                )
                query_urls.append(search_url)
                if adapter_status["tempo"] == "skipped":
                    adapter_status["tempo"] = "ok"
                for item in found_traces:
                    _add_tid(item.get("trace_id"))
            except QueryBudgetExceededError as exc:
                budget_exhausted = True
                adapter_status["tempo"] = "budget_exhausted"
                degraded_reasons.append(f"tempo_budget_exhausted:{exc}")
            except CircuitOpenError as exc:
                adapter_status["tempo"] = "circuit_open"
                degraded_reasons.append(f"tempo_circuit_open:{exc}")
            except TelemetryQueryError as exc:
                adapter_status["tempo"] = "error"
                degraded_reasons.append(f"tempo_error:{exc}")

        tempo_gaps: list[dict[str, Any]] = []
        for tid in discovered_trace_ids:
            if budget_exhausted:
                break
            try:
                trace_spans, t_gaps, trace_url = self.traces_adapter.get_trace(tid, budget=budget)
                query_urls.append(trace_url)
                spans.extend(trace_spans)
                tempo_gaps.extend(t_gaps)
                if adapter_status["tempo"] == "skipped":
                    adapter_status["tempo"] = "ok"
            except QueryBudgetExceededError as exc:
                budget_exhausted = True
                adapter_status["tempo"] = "budget_exhausted"
                degraded_reasons.append(f"tempo_budget_exhausted:{exc}")
                break
            except CircuitOpenError as exc:
                adapter_status["tempo"] = "circuit_open"
                degraded_reasons.append(f"tempo_circuit_open:{exc}")
                break
            except TelemetryQueryError as exc:
                adapter_status["tempo"] = "error"
                degraded_reasons.append(f"tempo_error:{exc}")

        # 5. Deduplication across single-query duplicates and recovery replays (zero double-counting!)
        metric_duplicates_skipped = 0
        new_metric_samples = 0
        outage_gap_windows: list[dict[str, float]] = []

        for series in metrics_series:
            metric_duplicates_skipped += int(series.get("duplicates_collapsed", 0))
            label_key = tuple(sorted((str(k), str(v)) for k, v in (series.get("labels") or {}).items()))
            timestamps: list[float] = []
            for point in series.get("values") or []:
                ts = float(point["timestamp"])
                val = float(point["value"])
                if not (math.isfinite(ts) and math.isfinite(val)):
                    continue
                timestamps.append(ts)
                sample_key = (str(series.get("name", "")), label_key, ts)
                if sample_key in dedup.seen_metric_points:
                    metric_duplicates_skipped += 1
                else:
                    dedup.seen_metric_points[sample_key] = val
                    new_metric_samples += 1

            timestamps.sort()
            if timestamps:
                leading_gap = timestamps[0] - start_f
                if leading_gap > step_seconds * 1.5:
                    outage_gap_windows.append(
                        {
                            "start": start_f,
                            "end": timestamps[0],
                            "duration_seconds": leading_gap,
                        }
                    )
                for idx in range(len(timestamps) - 1):
                    delta = timestamps[idx + 1] - timestamps[idx]
                    if delta > step_seconds * 1.5:
                        outage_gap_windows.append(
                            {
                                "start": timestamps[idx],
                                "end": timestamps[idx + 1],
                                "duration_seconds": delta,
                            }
                        )
                trailing_gap = end_f - timestamps[-1]
                if trailing_gap > step_seconds * 1.5:
                    outage_gap_windows.append(
                        {
                            "start": timestamps[-1],
                            "end": end_f,
                            "duration_seconds": trailing_gap,
                        }
                    )

        queried_statuses = [st for st in adapter_status.values() if st != "skipped"]
        if queried_statuses and not budget_exhausted and all(st == "ok" for st in queried_statuses):
            dedup.covered_windows.append((start_f, end_f))

        unique_exemplars: list[dict[str, Any]] = []
        seen_exemplars: set[tuple[str, str, str, float]] = set()
        for ex in exemplars:
            ex_key = (
                str(ex.get("metric") or ""),
                str(ex.get("trace_id") or ""),
                str(ex.get("span_id") or ""),
                float(ex.get("timestamp", 0.0)),
            )
            if ex_key in seen_exemplars:
                continue
            seen_exemplars.add(ex_key)
            unique_exemplars.append(ex)

        unique_logs: list[dict[str, Any]] = []
        log_duplicates_skipped = 0
        seen_in_call_logs: set[tuple[int, str, str, str, str]] = set()
        for lg in logs:
            key = (
                int(lg["timestamp_ns"]),
                str(lg.get("service") or ""),
                str(lg.get("x-request-id") or ""),
                str(lg.get("trace_id") or ""),
                str(lg.get("line") or ""),
            )
            if key in seen_in_call_logs or key in dedup.seen_logs:
                log_duplicates_skipped += 1
            else:
                seen_in_call_logs.add(key)
                dedup.seen_logs.add(key)
                unique_logs.append(lg)

        unique_spans: list[dict[str, Any]] = []
        span_duplicates_skipped = 0
        seen_in_call_spans: set[tuple[str, str]] = set()
        for sp in spans:
            key = (str(sp.get("trace_id") or ""), str(sp.get("span_id") or ""))
            if key in seen_in_call_spans:
                span_duplicates_skipped += 1
                continue
            seen_in_call_spans.add(key)
            if key in dedup.seen_spans:
                span_duplicates_skipped += 1
            else:
                dedup.seen_spans.add(key)
            unique_spans.append(sp)

        # 6. Evidence joins: by_trace_id, by_request_id, by_exemplar, by_labels
        by_trace_id: dict[str, dict[str, list[dict[str, Any]]]] = {}

        def _trace_bucket(tid: str) -> dict[str, list[dict[str, Any]]]:
            return by_trace_id.setdefault(tid, {"exemplars": [], "logs": [], "spans": []})

        for ex in unique_exemplars:
            if ex.get("trace_id"):
                _trace_bucket(str(ex["trace_id"]))["exemplars"].append(ex)
        for lg in unique_logs:
            if lg.get("trace_id"):
                _trace_bucket(str(lg["trace_id"]))["logs"].append(lg)
        for sp in unique_spans:
            if sp.get("trace_id"):
                _trace_bucket(str(sp["trace_id"]))["spans"].append(sp)

        by_request_id: dict[str, dict[str, Any]] = {}

        def _req_bucket(rid: str) -> dict[str, Any]:
            return by_request_id.setdefault(rid, {"trace_ids": [], "logs": [], "spans": []})

        for lg in unique_logs:
            rid = lg.get("x-request-id")
            if rid:
                bucket = _req_bucket(str(rid))
                bucket["logs"].append(lg)
                if lg.get("trace_id") and lg["trace_id"] not in bucket["trace_ids"]:
                    bucket["trace_ids"].append(lg["trace_id"])
        for sp in unique_spans:
            rid = sp.get("x-request-id")
            if rid:
                bucket = _req_bucket(str(rid))
                bucket["spans"].append(sp)
                if sp.get("trace_id") and sp["trace_id"] not in bucket["trace_ids"]:
                    bucket["trace_ids"].append(sp["trace_id"])

        by_exemplar: list[dict[str, Any]] = []
        for ex in unique_exemplars:
            tid = ex.get("trace_id")
            linked = by_trace_id.get(str(tid), {"logs": [], "spans": []}) if tid else {"logs": [], "spans": []}
            by_exemplar.append(
                {
                    "metric": ex.get("metric"),
                    "series_labels": ex.get("series_labels"),
                    "trace_id": tid,
                    "value": ex.get("value"),
                    "timestamp": ex.get("timestamp"),
                    "logs": linked["logs"],
                    "spans": linked["spans"],
                    "query_url": ex.get("query_url"),
                }
            )

        by_labels: dict[str, dict[str, list[dict[str, Any]]]] = {}

        def _label_bucket(service_name: str) -> dict[str, list[dict[str, Any]]]:
            return by_labels.setdefault(service_name, {"metrics": [], "logs": [], "spans": []})

        for series in metrics_series:
            svc = (series.get("labels") or {}).get("service")
            if svc:
                _label_bucket(str(svc))["metrics"].append(series)
        for lg in unique_logs:
            if lg.get("service"):
                _label_bucket(str(lg["service"]))["logs"].append(lg)
        for sp in unique_spans:
            if sp.get("service"):
                _label_bucket(str(sp["service"]))["spans"].append(sp)

        # 7. Assemble R7 named evidence gaps
        evidence_gaps.extend(tempo_gaps)

        # Cross-hop broken traceparent via x-request-id (e.g., trace_id changed or dropped across hops)
        for rid, bucket in by_request_id.items():
            tids = bucket["trace_ids"]
            has_missing_tid = any(lg.get("trace_id") is None for lg in bucket["logs"]) and bool(tids)
            has_invalid_tp = any(lg.get("traceparent_valid") is False for lg in bucket["logs"])
            if len(tids) > 1 or has_missing_tid or has_invalid_tp:
                evidence_gaps.append(
                    {
                        "code": "BROKEN_TRACEPARENT",
                        "request_id": rid,
                        "reason": (
                            f"Request x-request-id={rid} split across trace_ids={tids} "
                            "(broken traceparent); correlated via x-request-id fallback."
                        ),
                        "details": {"x-request-id": rid, "trace_ids": tids},
                    }
                )

        # Dropped exemplars detection (never falsely fire when exemplar query failed)
        has_telemetry_signal = bool(metrics_series or unique_logs or unique_spans)
        if (
            not unique_exemplars
            and not exemplars_query_failed
            and (exemplars_queried_ok or (metrics_series and has_telemetry_signal))
        ):
            evidence_gaps.append(
                {
                    "code": "DROPPED_EXEMPLARS",
                    "reason": (
                        "Zero metric exemplars returned for the incident window; "
                        "falling back to normalized label correlation (service/route/http_status)."
                    ),
                    "details": {"metrics_series_count": len(metrics_series), "joined_services": sorted(by_labels)},
                }
            )

        # Collector outage / degraded backend detection
        max_outage_seconds = max((w["duration_seconds"] for w in outage_gap_windows), default=0.0)
        if outage_gap_windows:
            degraded_reasons.append(f"collector_outage_gap:{max_outage_seconds:g}s")

        degraded_mode = bool(degraded_reasons)
        if degraded_mode:
            evidence_gaps.append(
                {
                    "code": "COLLECTOR_OUTAGE_DEGRADED",
                    "degraded_mode": True,
                    "outage_seconds": max_outage_seconds,
                    "reason": (
                        f"Telemetry operating in labelled degraded mode ({'; '.join(degraded_reasons)}); "
                        "deduplicated window tracking prevents double-counting on recovery."
                    ),
                    "details": {
                        "gap_windows": outage_gap_windows,
                        "degraded_reasons": list(degraded_reasons),
                        "adapter_status": dict(adapter_status),
                    },
                }
            )

        if budget_exhausted:
            evidence_gaps.append(
                {
                    "code": "QUERY_BUDGET_EXCEEDED",
                    "reason": f"Incident query budget capped at {budget.max_queries} queries.",
                    "details": {"used": budget.used, "max_queries": budget.max_queries},
                }
            )

        orphan_client_evidence = [sp for sp in unique_spans if sp.get("orphan_client")]
        gap_codes = sorted({str(gap["code"]) for gap in evidence_gaps if gap.get("code")})

        return {
            "incident_id": incident_id,
            "degraded_mode": degraded_mode,
            "degraded_reasons": degraded_reasons,
            "query_urls": query_urls,
            "query_budget": {
                "max_queries": budget.max_queries,
                "used": budget.used,
                "remaining": budget.remaining,
                "exhausted": budget_exhausted,
            },
            "adapter_status": adapter_status,
            "metrics": metrics_series,
            "exemplars": unique_exemplars,
            "logs": unique_logs,
            "spans": unique_spans,
            "orphan_client_evidence": orphan_client_evidence,
            "joins": {
                "by_trace_id": by_trace_id,
                "by_request_id": by_request_id,
                "by_exemplar": by_exemplar,
                "by_labels": by_labels,
            },
            "evidence_gaps": evidence_gaps,
            "gap_codes": gap_codes,
            "deduplication": {
                "new_metric_samples": new_metric_samples,
                "cumulative_unique_metric_samples": len(dedup.seen_metric_points),
                "cumulative_metric_sum": sum(dedup.seen_metric_points.values()),
                "metric_duplicates_skipped": metric_duplicates_skipped,
                "log_duplicates_skipped": log_duplicates_skipped,
                "span_duplicates_skipped": span_duplicates_skipped,
                "covered_windows": _merge_windows(dedup.covered_windows),
            },
            "breakers": {
                "prometheus": self.metrics_adapter.breaker_snapshot(),
                "loki": self.logs_adapter.breaker_snapshot(),
                "tempo": self.traces_adapter.breaker_snapshot(),
            },
        }


def build_default_correlator(
    *,
    prometheus_url: str = "http://localhost:9090",
    loki_url: str = "http://localhost:3100",
    tempo_url: str = "http://localhost:3200",
    http_get: HttpGet | None = None,
    max_queries: int = 20,
) -> LiveTelemetryCorrelator:
    """Convenience factory wiring default local observability stack adapters."""
    return LiveTelemetryCorrelator(
        PrometheusMetricsAdapter(prometheus_url, http_get=http_get),
        LokiLogsAdapter(loki_url, http_get=http_get),
        TempoTracesAdapter(tempo_url, http_get=http_get),
        max_queries=max_queries,
    )
