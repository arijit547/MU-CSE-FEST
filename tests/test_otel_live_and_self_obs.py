from __future__ import annotations

import json
import math
import re
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
import yaml

from cha_bagan.adapters.driven.telemetry.live_query_adapters import (
    CircuitOpenError,
    LiveTelemetryCorrelator,
    LokiLogsAdapter,
    PrometheusMetricsAdapter,
    QueryBudget,
    QueryBudgetExceededError,
    TelemetryQueryError,
    TempoTracesAdapter,
    _default_http_get,
    normalize_semconv_labels,
)
from cha_bagan.domain.services.self_observability import (
    CircuitBreaker,
    CircuitState,
    PlatformTelemetryMonitor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

_PROM_LINE_RE = re.compile(
    r"^(?:# (?:HELP|TYPE) [a-zA-Z_:][a-zA-Z0-9_:]* .+|"
    r'[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*="(?:\\.|[^"\\])*"'
    r'(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:\\.|[^"\\])*")*\})? '
    r"(?:[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?|\+Inf|-Inf|NaN))$"
)


def _otlp_trace_payload(batches: list[dict[str, Any]]) -> str:
    return json.dumps({"batches": batches})


def _make_otlp_span(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str = "",
    name: str = "POST /charge",
    kind: str = "SPAN_KIND_CLIENT",
    start_ns: int = 1_700_000_010_000_000_000,
    duration_ms: int = 45,
    status_code: str = "STATUS_CODE_OK",
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    attr_list = []
    for k, v in (attributes or {}).items():
        if isinstance(v, bool):
            val = {"boolValue": v}
        elif isinstance(v, int):
            val = {"intValue": str(v)}
        else:
            val = {"stringValue": str(v)}
        attr_list.append({"key": k, "value": val})
    return {
        "traceId": trace_id,
        "spanId": span_id,
        "parentSpanId": parent_span_id,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(start_ns + duration_ms * 1_000_000),
        "status": {"code": status_code},
        "attributes": attr_list,
    }


def _make_batch(service: str, spans: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": spans}],
    }


# ---------------------------------------------------------------------------
# 1. PromQL / LogQL / TraceQL parsing, semconv normalization & evidence joins
# ---------------------------------------------------------------------------


def test_adapters_parse_semconv_and_correlate_with_real_query_urls() -> None:
    seen_urls: list[str] = []
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"

    def stub_http_get(url: str, timeout: float) -> str:
        seen_urls.append(url)
        parsed = urllib.parse.urlparse(url)
        if parsed.path == "/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [
                            {
                                "metric": {
                                    "__name__": "http_requests_errors_total",
                                    "service.name": "payments-api",
                                    "http.status_code": "503",
                                    "http.route": "/v1/charge",
                                },
                                "values": [[1700000000, "10"], [1700000060, "24"]],
                            }
                        ],
                    },
                }
            )
        if parsed.path == "/api/v1/query_exemplars":
            return json.dumps(
                {
                    "status": "success",
                    "data": [
                        {
                            "seriesLabels": {
                                "__name__": "http_request_duration_seconds_bucket",
                                "service.name": "payments-api",
                                "http.response.status_code": "503",
                            },
                            "exemplars": [
                                {
                                    "labels": {"traceID": trace_id, "spanID": "00f067aa0ba902b7"},
                                    "value": "0.85",
                                    "timestamp": 1700000010,
                                }
                            ],
                        }
                    ],
                }
            )
        if parsed.path == "/loki/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {"service.name": "payments-api"},
                                "values": [
                                    [
                                        "1700000010000000000",
                                        json.dumps(
                                            {
                                                "trace_id": trace_id,
                                                "x-request-id": "req-9001",
                                                "RESPONSE_FLAGS": "UO",
                                                "reporter": "source",
                                                "http.status_code": 503,
                                            }
                                        ),
                                    ]
                                ],
                            }
                        ],
                    },
                }
            )
        if parsed.path == "/api/search":
            return json.dumps(
                {
                    "traces": [
                        {
                            "traceID": trace_id,
                            "rootServiceName": "payments-api",
                            "rootTraceName": "POST /v1/charge",
                            "durationMs": 850,
                        }
                    ]
                }
            )
        if parsed.path == f"/api/traces/{trace_id}":
            return _otlp_trace_payload(
                [
                    _make_batch(
                        "payments-api",
                        [
                            _make_otlp_span(
                                trace_id=trace_id,
                                span_id="00f067aa0ba902b7",
                                name="POST /v1/charge",
                                kind="SPAN_KIND_CLIENT",
                                status_code="STATUS_CODE_ERROR",
                                attributes={
                                    "http.status_code": 503,
                                    "http.route": "/v1/charge",
                                    "net.peer.name": "ledger-service",
                                    "x-request-id": "req-9001",
                                },
                            )
                        ],
                    ),
                    _make_batch(
                        "ledger-service",
                        [
                            _make_otlp_span(
                                trace_id=trace_id,
                                span_id="11a167aa0ba902c8",
                                parent_span_id="00f067aa0ba902b7",
                                name="POST /debit",
                                kind="SPAN_KIND_SERVER",
                                status_code="STATUS_CODE_ERROR",
                                attributes={"http.response.status_code": 503, "x-request-id": "req-9001"},
                            )
                        ],
                    ),
                ]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    prom = PrometheusMetricsAdapter("http://prom.local:9090", http_get=stub_http_get)
    loki = LokiLogsAdapter("http://loki.local:3100", http_get=stub_http_get)
    tempo = TempoTracesAdapter("http://tempo.local:3200", http_get=stub_http_get)
    correlator = LiveTelemetryCorrelator(prom, loki, tempo, max_queries=20)

    report = correlator.correlate(
        promql='rate(http_requests_errors_total{service="payments-api"}[5m])',
        exemplar_promql='http_request_duration_seconds_bucket{service="payments-api"}',
        logql='{service="payments-api"} |= "503"',
        traceql='{resource.service.name="payments-api" && status=error}',
        start=1700000000,
        end=1700000060,
        step="60s",
        incident_id="inc-happy",
    )

    assert report["degraded_mode"] is False
    assert report["gap_codes"] == []
    # Semconv label normalization
    metric_labels = report["metrics"][0]["labels"]
    assert metric_labels["service"] == "payments-api"
    assert metric_labels["http_status"] == "503"
    assert metric_labels["route"] == "/v1/charge"
    assert "http.status_code" not in metric_labels
    assert "service.name" not in metric_labels

    # Loki extraction
    log = report["logs"][0]
    assert log["trace_id"] == trace_id
    assert log["x-request-id"] == "req-9001"
    assert log["RESPONSE_FLAGS"] == "UO"
    assert log["reporter"] == "source"
    assert log["http_status"] == 503

    # Joins by trace_id, x-request-id, exemplars, and normalized labels
    assert len(report["joins"]["by_trace_id"][trace_id]["spans"]) == 2
    assert len(report["joins"]["by_trace_id"][trace_id]["logs"]) == 1
    assert len(report["joins"]["by_trace_id"][trace_id]["exemplars"]) == 1
    assert report["joins"]["by_request_id"]["req-9001"]["trace_ids"] == [trace_id]
    assert len(report["joins"]["by_exemplar"]) == 1
    assert len(report["joins"]["by_exemplar"][0]["spans"]) == 2
    assert len(report["joins"]["by_labels"]["payments-api"]["metrics"]) == 1

    # Real query URLs attached everywhere
    assert any("/api/v1/query_range?" in u for u in report["query_urls"])
    assert any("/api/v1/query_exemplars?" in u for u in report["query_urls"])
    assert any("/loki/api/v1/query_range?" in u for u in report["query_urls"])
    assert any("/api/search?" in u for u in report["query_urls"])
    assert any(f"/api/traces/{trace_id}" in u for u in report["query_urls"])
    assert report["metrics"][0]["query_url"].startswith("http://prom.local:9090/api/v1/query_range?")
    assert log["query_url"].startswith("http://loki.local:3100/loki/api/v1/query_range?")
    assert report["spans"][0]["query_url"] == f"http://tempo.local:3200/api/traces/{trace_id}"

    # Direct helper check for old vs new OTel semconv names
    assert normalize_semconv_labels({"service.name": "a", "http.status_code": "500"}) == {
        "service": "a",
        "http_status": "500",
    }


# ---------------------------------------------------------------------------
# 2. All 4 R7 injected faults
# ---------------------------------------------------------------------------


def test_fault_broken_traceparent_detected_and_joined_by_request_id() -> None:
    tid_caller = "11111111111111111111111111111111"
    tid_callee = "22222222222222222222222222222222"

    def stub_http_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/loki/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {"service.name": "payments-api"},
                                "values": [
                                    [
                                        "1700000010000000000",
                                        f'trace_id={tid_caller} x-request-id=req-broken-1 RESPONSE_FLAGS=UO reporter=source traceparent="invalid-header"',
                                    ]
                                ],
                            },
                            {
                                "stream": {"service.name": "ledger-service"},
                                "values": [
                                    [
                                        "1700000010500000000",
                                        f"trace_id={tid_callee} x-request-id=req-broken-1 RESPONSE_FLAGS=- reporter=destination",
                                    ]
                                ],
                            },
                        ],
                    },
                }
            )
        if path == f"/api/traces/{tid_caller}":
            return _otlp_trace_payload(
                [
                    _make_batch(
                        "payments-api",
                        [
                            _make_otlp_span(
                                trace_id=tid_caller,
                                span_id="aaaa000000000001",
                                kind="SPAN_KIND_SERVER",
                                attributes={"traceparent": "00-00000000000000000000000000000000-0000000000000000-01", "x-request-id": "req-broken-1"},
                            )
                        ],
                    ),
                    _make_batch(
                        "ledger-service",
                        [
                            _make_otlp_span(
                                trace_id=tid_caller,
                                span_id="bbbb000000000002",
                                parent_span_id="",
                                kind="SPAN_KIND_SERVER",
                                attributes={"x-request-id": "req-broken-1"},
                            )
                        ],
                    ),
                ]
            )
        if path == f"/api/traces/{tid_callee}":
            return _otlp_trace_payload(
                [
                    _make_batch(
                        "ledger-service",
                        [
                            _make_otlp_span(
                                trace_id=tid_callee,
                                span_id="cccc000000000003",
                                kind="SPAN_KIND_SERVER",
                                attributes={"x-request-id": "req-broken-1"},
                            )
                        ],
                    )
                ]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_http_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_http_get),
        TempoTracesAdapter("http://tempo:3200", http_get=stub_http_get),
    )

    report = correlator.correlate(logql='{namespace="payments"}', start=1700000000, end=1700000060)
    assert "BROKEN_TRACEPARENT" in report["gap_codes"]
    # Fallback correlation by x-request-id still stitches both hops together!
    joined_req = report["joins"]["by_request_id"]["req-broken-1"]
    assert set(joined_req["trace_ids"]) == {tid_caller, tid_callee}
    assert len(joined_req["logs"]) == 2
    assert len(joined_req["spans"]) == 3


def test_fault_split_tail_sampler_preserves_orphan_client_span_as_evidence() -> None:
    tid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    def stub_http_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        assert path == f"/api/traces/{tid}"
        return _otlp_trace_payload(
            [
                _make_batch(
                    "payments-api",
                    [
                        _make_otlp_span(
                            trace_id=tid,
                            span_id="client-span-001",
                            parent_span_id="dropped-gateway-root",
                            name="POST ledger-service/debit",
                            kind="SPAN_KIND_CLIENT",
                            status_code="STATUS_CODE_ERROR",
                            attributes={
                                "peer.service": "ledger-service",
                                "http.response.status_code": 503,
                                "x-request-id": "req-split-7",
                            },
                        )
                    ],
                )
            ]
        )

    tempo = TempoTracesAdapter("http://tempo:3200", http_get=stub_http_get)
    spans, gaps, url = tempo.get_trace(tid)
    assert url == f"http://tempo:3200/api/traces/{tid}"
    assert len(spans) == 1
    assert spans[0]["orphan_client"] is True
    gap_codes = {g["code"] for g in gaps}
    assert {"SPLIT_TAIL_SAMPLER", "ORPHAN_CLIENT_SPAN"} <= gap_codes

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_http_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_http_get),
        tempo,
    )
    report = correlator.correlate(trace_ids=[tid], start=1700000000, end=1700000060)
    assert "SPLIT_TAIL_SAMPLER" in report["gap_codes"]
    assert len(report["orphan_client_evidence"]) == 1
    orphan = report["orphan_client_evidence"][0]
    assert orphan["span_id"] == "client-span-001"
    assert orphan["service"] == "payments-api"
    assert orphan["peer_service"] == "ledger-service"
    assert orphan["status_code"] == "ERROR"


def test_fault_dropped_exemplars_reported_with_label_join_fallback() -> None:
    def stub_http_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [
                            {
                                "metric": {
                                    "__name__": "http_requests_errors_total",
                                    "service.name": "payments-api",
                                    "http.status_code": "503",
                                },
                                "values": [[1700000000, "15"], [1700000060, "30"]],
                            }
                        ],
                    },
                }
            )
        if path == "/api/v1/query_exemplars":
            return json.dumps({"status": "success", "data": []})
        if path == "/loki/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {"service.name": "payments-api"},
                                "values": [
                                    [
                                        "1700000030000000000",
                                        '{"x-request-id":"req-no-ex","RESPONSE_FLAGS":"UO","reporter":"source","http_status":503}',
                                    ]
                                ],
                            }
                        ],
                    },
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_http_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_http_get),
        TempoTracesAdapter("http://tempo:3200", http_get=stub_http_get),
    )

    report = correlator.correlate(
        promql='http_requests_errors_total{service="payments-api"}',
        exemplar_promql='http_request_duration_seconds_bucket{service="payments-api"}',
        logql='{service="payments-api"}',
        start=1700000000,
        end=1700000060,
        step="60s",
    )
    assert "DROPPED_EXEMPLARS" in report["gap_codes"]
    assert report["exemplars"] == []
    # Fallback normalized label join links metrics and logs for payments-api
    joined = report["joins"]["by_labels"]["payments-api"]
    assert len(joined["metrics"]) == 1
    assert len(joined["logs"]) == 1


def test_fault_90s_collector_outage_degraded_mode_and_zero_double_counting_on_recovery() -> None:
    phase = {"recovered": False}

    def stub_http_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/api/v1/query_range":
            if not phase["recovered"]:
                # 90-second Collector outage between t=1030 and t=1120 (step=15s)
                values = [
                    [1000, "10"],
                    [1015, "10"],
                    [1030, "10"],
                    [1120, "10"],
                    [1135, "10"],
                ]
            else:
                # Collector recovered and replayed overlapping buffered samples + gap samples + duplicate ts
                values = [
                    [1000, "10"],
                    [1015, "10"],
                    [1030, "10"],
                    [1030, "10"],  # duplicate buffered sample at same timestamp
                    [1045, "10"],
                    [1060, "10"],
                    [1075, "10"],
                    [1090, "10"],
                    [1105, "10"],
                    [1120, "10"],
                    [1135, "10"],
                ]
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [
                            {
                                "metric": {
                                    "__name__": "http_requests_errors_total",
                                    "service.name": "payments-api",
                                },
                                "values": values,
                            }
                        ],
                    },
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_http_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_http_get),
        TempoTracesAdapter("http://tempo:3200", http_get=stub_http_get),
    )

    outage_report = correlator.correlate(
        promql='http_requests_errors_total{service="payments-api"}',
        start=1000,
        end=1135,
        step="15s",
        incident_id="inc-outage-90s",
    )
    assert outage_report["degraded_mode"] is True
    assert "COLLECTOR_OUTAGE_DEGRADED" in outage_report["gap_codes"]
    outage_gap = next(g for g in outage_report["evidence_gaps"] if g["code"] == "COLLECTOR_OUTAGE_DEGRADED")
    assert outage_gap["outage_seconds"] == 90.0
    assert outage_report["deduplication"]["cumulative_unique_metric_samples"] == 5
    assert outage_report["deduplication"]["cumulative_metric_sum"] == 50.0

    # Collector recovers and replays overlapping window
    phase["recovered"] = True
    recovery_report = correlator.correlate(
        promql='http_requests_errors_total{service="payments-api"}',
        start=1000,
        end=1135,
        step="15s",
        incident_id="inc-outage-90s",
    )
    assert recovery_report["degraded_mode"] is False
    assert "COLLECTOR_OUTAGE_DEGRADED" not in recovery_report["gap_codes"]
    # Exactly 10 unique 15s samples across [1000..1135]: 5 original + 5 newly recovered, ZERO double-counting!
    assert recovery_report["deduplication"]["new_metric_samples"] == 5
    assert recovery_report["deduplication"]["cumulative_unique_metric_samples"] == 10
    assert recovery_report["deduplication"]["cumulative_metric_sum"] == 100.0
    assert recovery_report["deduplication"]["metric_duplicates_skipped"] == 6  # 5 overlapping + 1 inline dup


# ---------------------------------------------------------------------------
# 3. Circuit breaker isolation & bounded query budget
# ---------------------------------------------------------------------------


def test_circuit_breaker_lifecycle_and_backend_isolation() -> None:
    breaker = CircuitBreaker(failure_threshold=3, recovery_timeout_seconds=30.0)
    assert breaker.state == CircuitState.CLOSED
    assert breaker.allow_request(100.0) is True

    breaker.record_failure(100.0, "timeout 1")
    breaker.record_failure(101.0, "timeout 2")
    assert breaker.state == CircuitState.CLOSED
    breaker.record_failure(102.0, "timeout 3")
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow_request(110.0) is False
    assert breaker.snapshot(110.0)["state"] == "OPEN"

    # After recovery_timeout_seconds -> HALF_OPEN -> failed probe re-opens
    assert breaker.allow_request(132.0) is True
    assert breaker.state == CircuitState.HALF_OPEN
    breaker.record_failure(132.0, "probe failed")
    assert breaker.state == CircuitState.OPEN
    assert breaker.allow_request(150.0) is False

    # After next timeout -> HALF_OPEN -> success closes breaker
    assert breaker.allow_request(162.0) is True
    assert breaker.state == CircuitState.HALF_OPEN
    breaker.record_success()
    assert breaker.state == CircuitState.CLOSED
    assert breaker.snapshot()["consecutive_failures"] == 0

    # Isolation test: broken Prometheus opens its breaker without blocking healthy Loki/Tempo
    clock = {"now": 1000.0}
    prom_state = {"down": True, "calls": 0}
    loki_calls = {"count": 0}

    def prom_get(url: str, timeout: float) -> str:
        prom_state["calls"] += 1
        if prom_state["down"]:
            raise TelemetryQueryError("connection refused")
        return json.dumps({"status": "success", "data": {"resultType": "matrix", "result": []}})

    def loki_get(url: str, timeout: float) -> str:
        loki_calls["count"] += 1
        return json.dumps(
            {
                "status": "success",
                "data": {
                    "resultType": "streams",
                    "result": [
                        {
                            "stream": {"service.name": "payments-api"},
                            "values": [["1700000010000000000", 'x-request-id=req-ok reporter=source RESPONSE_FLAGS=-']],
                        }
                    ],
                },
            }
        )

    prom = PrometheusMetricsAdapter(
        "http://prom:9090",
        http_get=prom_get,
        breaker=CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=30.0),
        now_fn=lambda: clock["now"],
    )
    loki = LokiLogsAdapter("http://loki:3100", http_get=loki_get, now_fn=lambda: clock["now"])
    tempo = TempoTracesAdapter("http://tempo:3200", http_get=loki_get, now_fn=lambda: clock["now"])
    correlator = LiveTelemetryCorrelator(prom, loki, tempo, max_queries=20)

    # First 2 calls trip Prometheus breaker while Loki continues working
    r1 = correlator.correlate(promql="up", logql='{service="payments-api"}', start=1000, end=1060)
    assert r1["adapter_status"]["prometheus"] == "error"
    assert r1["adapter_status"]["loki"] == "ok"
    assert len(r1["logs"]) == 1

    r2 = correlator.correlate(promql="up", logql='{service="payments-api"}', start=1000, end=1060)
    assert r2["adapter_status"]["prometheus"] == "error"
    assert prom.breaker.state == CircuitState.OPEN
    assert r2["adapter_status"]["loki"] == "ok"

    # 3rd call rejects Prometheus immediately (no HTTP call) while Loki STILL succeeds
    calls_before = prom_state["calls"]
    r3 = correlator.correlate(promql="up", logql='{service="payments-api"}', start=1000, end=1060)
    assert prom_state["calls"] == calls_before
    assert r3["adapter_status"]["prometheus"] == "circuit_open"
    assert r3["degraded_mode"] is True
    assert r3["adapter_status"]["loki"] == "ok"
    assert loki_calls["count"] == 3

    # Direct call also raises CircuitOpenError while OPEN
    with pytest.raises(CircuitOpenError):
        prom.query_range("up", 1000, 1060)

    # Advance clock past recovery_timeout_seconds and bring Prometheus back -> breaker closes
    clock["now"] += 35.0
    prom_state["down"] = False
    r4 = correlator.correlate(promql="up", logql='{service="payments-api"}', start=1000, end=1060)
    assert r4["adapter_status"]["prometheus"] == "ok"
    assert prom.breaker.state == CircuitState.CLOSED
    assert r4["degraded_mode"] is False


def test_query_budget_bounds_runaway_queries() -> None:
    calls = {"count": 0}

    def stub_get(url: str, timeout: float) -> str:
        calls["count"] += 1
        tid = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
        return _otlp_trace_payload(
            [_make_batch("payments-api", [_make_otlp_span(trace_id=tid, span_id=f"sp-{calls['count']}")])]
        )

    prom = PrometheusMetricsAdapter("http://prom:9090", http_get=stub_get)
    loki = LokiLogsAdapter("http://loki:3100", http_get=stub_get)
    tempo = TempoTracesAdapter("http://tempo:3200", http_get=stub_get)
    correlator = LiveTelemetryCorrelator(prom, loki, tempo, max_queries=3)

    many_traces = [f"{i:032x}" for i in range(1, 11)]
    report = correlator.correlate(trace_ids=many_traces, start=1000, end=1060)
    assert calls["count"] == 3
    assert report["query_budget"] == {"max_queries": 3, "used": 3, "remaining": 0, "exhausted": True}
    assert "QUERY_BUDGET_EXCEEDED" in report["gap_codes"]

    # Direct adapter enforcement with QueryBudget raises QueryBudgetExceededError
    tight_budget = QueryBudget(max_queries=1)
    tempo.get_trace(many_traces[0], budget=tight_budget)
    with pytest.raises(QueryBudgetExceededError):
        tempo.get_trace(many_traces[1], budget=tight_budget)


# ---------------------------------------------------------------------------
# 4. R13 Self-Observability: §14B alerts, 4 burn tiers, dead-man's switch & /metrics
# ---------------------------------------------------------------------------


def test_platform_self_observability_alerts_fire_and_clear_and_render_prometheus() -> None:
    prom_breaker = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=30.0)
    monitor = PlatformTelemetryMonitor(breakers={"prometheus": prom_breaker})

    # Initially no heartbeat -> dead-man's switch fires
    initial = monitor.evaluate_platform_slo(1000.0)
    assert initial["alerts"]["platform_dead_man_switch"]["firing"] is True
    assert initial["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is False
    assert initial["alerts"]["platform_slo_burn_high"]["firing"] is False
    assert len(initial["burn_tiers"]) == 4
    assert [t["name"] for t in initial["burn_tiers"]] == ["Tier 1", "Tier 2", "Tier 3", "Tier 4"]
    assert all(t["logic"] == "AND" for t in initial["burn_tiers"])

    # Record heartbeat -> dead-man's switch clears immediately
    monitor.record_heartbeat(1000.0)
    monitor.record_scrape(1000.0)
    hb_ok = monitor.evaluate_platform_slo(1050.0, max_silence_seconds=120.0)
    assert hb_ok["alerts"]["platform_dead_man_switch"]["firing"] is False
    assert hb_ok["heartbeat_age_seconds"] == 50.0

    # Silence > 120s -> dead-man's switch fires again; fresh heartbeat clears it immediately
    hb_stale = monitor.evaluate_platform_slo(1150.0, max_silence_seconds=120.0)
    assert hb_stale["alerts"]["platform_dead_man_switch"]["firing"] is True
    monitor.record_heartbeat(1150.0)
    monitor.record_scrape(1150.0)
    assert monitor.evaluate_platform_slo(1150.0, max_silence_seconds=120.0)["alerts"]["platform_dead_man_switch"]["firing"] is False

    # Alert 1: platform_telemetry_stale_or_degraded fires on Collector outage & open breaker, then clears
    outage_eval = monitor.evaluate_platform_slo(1150.0, collector_outage_seconds=90.0)
    assert outage_eval["degraded_mode"] is True
    assert outage_eval["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is True
    assert any("collector_outage:90s" in r for r in outage_eval["degraded_reasons"])

    prom_breaker.record_failure(1150.0, "down 1")
    prom_breaker.record_failure(1151.0, "down 2")
    monitor.record_dependency_call("llm", 450.0, ok=False, degraded=True, timestamp_epoch=1151.0)
    breaker_eval = monitor.evaluate_platform_slo(1152.0, collector_outage_seconds=0.0)
    assert breaker_eval["degraded_mode"] is True
    assert breaker_eval["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is True
    assert any("circuit_breaker_open:prometheus" in r for r in breaker_eval["degraded_reasons"])
    assert any("dependency_degraded:llm" in r for r in breaker_eval["degraded_reasons"])

    # Recover breaker & dependency -> alert 1 clears
    prom_breaker.record_success()
    monitor.record_dependency_call("llm", 120.0, ok=True, degraded=False, timestamp_epoch=1155.0)
    monitor.record_scrape(1155.0)
    recovered_eval = monitor.evaluate_platform_slo(1155.0, collector_outage_seconds=0.0)
    assert recovered_eval["degraded_mode"] is False
    assert recovered_eval["degraded_reasons"] == []
    assert recovered_eval["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is False

    # Stale scrape (> max_scrape_age_seconds) also fires alert 1 and clears on fresh scrape
    stale_scrape = monitor.evaluate_platform_slo(1260.0, max_scrape_age_seconds=90.0)
    assert stale_scrape["degraded_mode"] is True
    assert stale_scrape["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is True
    assert any("telemetry_scrape_stale" in r for r in stale_scrape["degraded_reasons"])
    monitor.record_scrape(1260.0)
    monitor.record_heartbeat(1260.0)
    assert monitor.evaluate_platform_slo(1260.0, max_scrape_age_seconds=90.0)["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is False

    # Alert 2: platform_slo_burn_high fires on sustained multi-window error burst across all 4 tiers, then clears when healthy
    # Seed baseline span 72h earlier so all 4 burn windows have full observation horizon coverage
    monitor.record_stage_span("correlate", 40.0, ok=True, attributes={"incident": "baseline"}, timestamp_epoch=1275.0 - 72 * 3600)
    for idx in range(20):
        monitor.record_stage_span("correlate", 180.0 + idx, ok=False, attributes={"incident": "inc-1"}, timestamp_epoch=1260.0)
    burn_firing = monitor.evaluate_platform_slo(1275.0, objective=0.99)
    assert burn_firing["alerts"]["platform_slo_burn_high"]["firing"] is True
    assert all(tier["fired"] is True for tier in burn_firing["burn_tiers"])
    assert burn_firing["p99_stage_latency_ms"] >= 198.0

    # Render Prometheus /metrics while burn alert is firing and validate every single line
    prom_text = monitor.render_prometheus_metrics(1275.0)
    lines = [line for line in prom_text.strip().splitlines() if line]
    for line in lines:
        assert _PROM_LINE_RE.match(line), f"Invalid Prometheus exposition line: {line!r}"
    assert 'cha_bagan_stage_requests_total{stage="correlate"} 21' in prom_text
    assert 'cha_bagan_stage_errors_total{stage="correlate"} 20' in prom_text
    assert "cha_bagan_degraded_mode 0" in prom_text
    assert 'cha_bagan_alert_firing{alert="platform_telemetry_stale_or_degraded"} 0' in prom_text
    assert 'cha_bagan_alert_firing{alert="platform_slo_burn_high"} 1' in prom_text
    assert 'cha_bagan_alert_firing{alert="platform_dead_man_switch"} 0' in prom_text
    assert "cha_bagan_dead_man_heartbeat_age_seconds 15.000" in prom_text

    # Advance past Tier 4 short window (6h = 21600s) with healthy traffic + heartbeat -> all 4 tiers & burn alert clear!
    recovery_epoch = 1260.0 + 22000.0
    monitor.record_heartbeat(recovery_epoch)
    monitor.record_scrape(recovery_epoch)
    for _ in range(30):
        monitor.record_stage_span("correlate", 42.0, ok=True, attributes={"incident": "inc-ok"}, timestamp_epoch=recovery_epoch)

    burn_cleared = monitor.evaluate_platform_slo(recovery_epoch, objective=0.99)
    assert all(tier["fired"] is False for tier in burn_cleared["burn_tiers"])
    assert burn_cleared["alerts"]["platform_slo_burn_high"]["firing"] is False
    assert burn_cleared["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is False
    assert burn_cleared["alerts"]["platform_dead_man_switch"]["firing"] is False

    prom_text_clean = monitor.render_prometheus_metrics(recovery_epoch)
    assert 'cha_bagan_alert_firing{alert="platform_slo_burn_high"} 0' in prom_text_clean


# ---------------------------------------------------------------------------
# 5. Infrastructure YAML validation (OTel Collector, Prometheus, Docker Compose)
# ---------------------------------------------------------------------------


def test_observability_infra_yaml_configs_are_valid_and_complete() -> None:
    otel_path = REPO_ROOT / "infra" / "otel" / "otel-collector-config.yaml"
    prom_path = REPO_ROOT / "infra" / "otel" / "prometheus.yml"
    compose_path = REPO_ROOT / "infra" / "docker-compose.observability.yml"

    otel_cfg = yaml.safe_load(otel_path.read_text(encoding="utf-8"))
    prom_cfg = yaml.safe_load(prom_path.read_text(encoding="utf-8"))
    compose_cfg = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    # OTel Collector receivers
    assert {"otlp", "prometheus"} <= set(otel_cfg["receivers"])
    assert {"grpc", "http"} <= set(otel_cfg["receivers"]["otlp"]["protocols"])

    # OTel Collector processors (including semconv transform & error/slow tail_sampling)
    processors = otel_cfg["processors"]
    assert {"memory_limiter", "batch", "resource", "transform", "tail_sampling"} <= set(processors)
    policy_types = {p["type"] for p in processors["tail_sampling"]["policies"]}
    assert {"status_code", "latency"} <= policy_types

    # OTel Collector exporters & pipelines for Prometheus, Loki, Tempo
    exporters = otel_cfg["exporters"]
    assert "prometheus" in exporters
    assert any("loki" in name for name in exporters)
    assert any("tempo" in name for name in exporters)

    pipelines = otel_cfg["service"]["pipelines"]
    assert {"traces", "metrics", "logs"} <= set(pipelines)
    assert "tail_sampling" in pipelines["traces"]["processors"]
    assert "transform" in pipelines["traces"]["processors"]
    assert "transform" in pipelines["metrics"]["processors"]
    assert "prometheus" in pipelines["metrics"]["receivers"]
    assert "prometheus" in pipelines["metrics"]["exporters"]
    assert any("tempo" in exp for exp in pipelines["traces"]["exporters"])
    assert any("loki" in exp for exp in pipelines["logs"]["exporters"])

    # Prometheus scrape config
    scrape_jobs = {job["job_name"] for job in prom_cfg["scrape_configs"]}
    assert {"otel-collector-metrics", "cha-bagan-platform"} <= scrape_jobs

    # Docker Compose stack
    services = compose_cfg["services"]
    assert {"otel-collector", "prometheus", "loki", "tempo"} <= set(services)
    assert "--enable-feature=exemplar-storage" in services["prometheus"]["command"]


# ---------------------------------------------------------------------------
# 6. Security, Silent-Failure & Self-Observability Audit Regression Tests
# ---------------------------------------------------------------------------


def test_security_rejects_file_scheme_and_dot_segment_trace_ids() -> None:
    with pytest.raises(ValueError, match="http or https"):
        PrometheusMetricsAdapter("file:///etc/passwd")
    with pytest.raises(ValueError, match="credentials"):
        LokiLogsAdapter("http://user:pass@loki:3100")
    with pytest.raises(ValueError, match="query"):
        TempoTracesAdapter("http://tempo:3200?foo=bar")
    with pytest.raises(TelemetryQueryError, match="non-HTTP"):
        _default_http_get("file:///etc/passwd")

    tempo_calls: list[str] = []

    def stub_get(url: str, timeout: float) -> str:
        tempo_calls.append(url)
        path = urllib.parse.urlparse(url).path
        if path == "/loki/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {"service.name": "payments-api"},
                                "values": [
                                    [
                                        "1700000010000000000",
                                        json.dumps({"trace_id": "..", "x-request-id": "req-traversal"}),
                                    ]
                                ],
                            }
                        ],
                    },
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    tempo = TempoTracesAdapter("http://tempo:3200", http_get=stub_get)
    for bad_tid in ("..", ".", "../admin", "%2e%2e", "a/b"):
        with pytest.raises(ValueError, match="Invalid trace_id"):
            tempo.get_trace(bad_tid)

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_get),
        tempo,
    )
    report = correlator.correlate(
        logql='{service="payments-api"}',
        trace_ids=["..", "../secrets"],
        start=1700000000,
        end=1700000060,
    )
    assert report["logs"][0]["trace_id"] is None
    assert not any("/api/traces/" in u for u in tempo_calls)


def test_duplicate_loki_logs_excluded_and_http_status_zero_and_exemplar_dedup() -> None:
    tid = "4bf92f3577b34da6a3ce929d0e0e4736"

    def stub_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "metric": {"__name__": "http_dur", "service.name": "payments-api"},
                                "values": [[1000, "1"], [1060, "2"]],
                                "exemplars": [
                                    {
                                        "labels": {"traceID": tid, "spanID": "00f067aa0ba902b7"},
                                        "value": "0.5",
                                        "timestamp": 1010,
                                    }
                                ],
                            }
                        ]
                    },
                }
            )
        if path == "/api/v1/query_exemplars":
            return json.dumps(
                {
                    "status": "success",
                    "data": [
                        {
                            "seriesLabels": {"__name__": "http_dur", "service.name": "payments-api"},
                            "exemplars": [
                                {
                                    "labels": {"traceID": tid, "spanID": "00f067aa0ba902b7"},
                                    "value": "0.5",
                                    "timestamp": 1010,
                                }
                            ],
                        }
                    ],
                }
            )
        if path == "/loki/api/v1/query_range":
            dup_line = json.dumps(
                {
                    "trace_id": tid,
                    "x-request-id": "req-dup-1",
                    "RESPONSE_FLAGS": "UF",
                    "reporter": "source",
                    "http_status": 0,
                }
            )
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "stream": {"service.name": "payments-api"},
                                "values": [
                                    ["1000000000000000000", dup_line],
                                    ["1000000000000000000", dup_line],
                                ],
                            }
                        ]
                    },
                }
            )
        if path == f"/api/traces/{tid}":
            return _otlp_trace_payload([])
        raise AssertionError(f"Unexpected URL: {url}")

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=stub_get),
        LokiLogsAdapter("http://loki:3100", http_get=stub_get),
        TempoTracesAdapter("http://tempo:3200", http_get=stub_get),
    )

    first = correlator.correlate(
        promql="http_dur",
        exemplar_promql="http_dur",
        logql='{service="payments-api"}',
        start=1000,
        end=1060,
        step="60s",
        incident_id="inc-log-dedup",
    )
    assert len(first["logs"]) == 1
    assert first["logs"][0]["http_status"] == 0
    assert first["deduplication"]["log_duplicates_skipped"] == 1
    assert len(first["joins"]["by_request_id"]["req-dup-1"]["logs"]) == 1
    assert len(first["exemplars"]) == 1

    # Replay of same incident window must skip both duplicate copies and emit zero logs
    second = correlator.correlate(
        logql='{service="payments-api"}',
        start=1000,
        end=1060,
        step="60s",
        incident_id="inc-log-dedup",
    )
    assert second["logs"] == []
    assert second["deduplication"]["log_duplicates_skipped"] == 2
    assert second["joins"]["by_request_id"] == {}


def test_prometheus_nan_excluded_boundary_gaps_step_validation_and_malformed_json() -> None:
    def stub_get(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "metric": {"__name__": "http_errors", "service.name": "payments-api"},
                                "values": [
                                    [1060, "10"],
                                    [1075, "NaN"],
                                    [1090, "+Inf"],
                                    [1105, "20"],
                                ],
                            }
                        ]
                    },
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    prom = PrometheusMetricsAdapter("http://prom:9090", http_get=stub_get)
    loki = LokiLogsAdapter("http://loki:3100", http_get=stub_get)
    tempo = TempoTracesAdapter("http://tempo:3200", http_get=stub_get)
    correlator = LiveTelemetryCorrelator(prom, loki, tempo)

    with pytest.raises(ValueError, match="step"):
        correlator.correlate(promql="http_errors", start=1000, end=1200, step="0s")
    with pytest.raises(ValueError, match="step"):
        correlator.correlate(promql="http_errors", start=1000, end=1200, step="invalid")

    report = correlator.correlate(
        promql="http_errors",
        start=1000,
        end=1200,
        step="15s",
        incident_id="inc-nan-boundary",
    )
    assert report["deduplication"]["cumulative_unique_metric_samples"] == 2
    assert report["deduplication"]["cumulative_metric_sum"] == 30.0
    assert math.isfinite(report["deduplication"]["cumulative_metric_sum"])
    # Boundary outages detected: leading [1000..1060]=60s and trailing [1105..1200]=95s
    assert report["degraded_mode"] is True
    outage_gap = next(g for g in report["evidence_gaps"] if g["code"] == "COLLECTOR_OUTAGE_DEGRADED")
    assert outage_gap["outage_seconds"] == 95.0

    # Malformed JSON shapes raise TelemetryQueryError rather than raw AttributeError/TypeError
    bad_prom = PrometheusMetricsAdapter("http://prom:9090", http_get=lambda u, t: '{"status":"success","data":"oops"}')
    with pytest.raises(TelemetryQueryError):
        bad_prom.query_range("up", 1000, 1060)
    bad_loki = LokiLogsAdapter("http://loki:3100", http_get=lambda u, t: '{"status":"success","data":{"result":"bad"}}')
    with pytest.raises(TelemetryQueryError):
        bad_loki.query_range("{app='a'}", 1000, 1060)
    bad_tempo = TempoTracesAdapter("http://tempo:3200", http_get=lambda u, t: '{"batches":["not-a-dict"]}')
    with pytest.raises(TelemetryQueryError):
        bad_tempo.get_trace("4bf92f3577b34da6a3ce929d0e0e4736")


def test_budget_exhausted_degraded_tempo_status_preserved_and_dropped_exemplars_gated() -> None:
    tid1 = "11111111111111111111111111111111"
    tid2 = "22222222222222222222222222222222"
    tid3 = "33333333333333333333333333333333"

    def budget_stub(url: str, timeout: float) -> str:
        tid = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
        return _otlp_trace_payload([_make_batch("payments-api", [_make_otlp_span(trace_id=tid, span_id="sp-1")])])

    correlator = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=budget_stub),
        LokiLogsAdapter("http://loki:3100", http_get=budget_stub),
        TempoTracesAdapter("http://tempo:3200", http_get=budget_stub),
        max_queries=1,
    )
    budget_report = correlator.correlate(trace_ids=[tid1, tid2], start=1000, end=1060, incident_id="inc-budget")
    assert budget_report["degraded_mode"] is True
    assert budget_report["adapter_status"]["tempo"] == "budget_exhausted"
    assert "QUERY_BUDGET_EXCEEDED" in budget_report["gap_codes"]
    assert budget_report["deduplication"]["covered_windows"] == []

    # Partial Tempo error must NOT be overwritten back to "ok" by a later successful trace,
    # and failed exemplar query must NOT falsely emit DROPPED_EXEMPLARS.
    def partial_stub(url: str, timeout: float) -> str:
        path = urllib.parse.urlparse(url).path
        if path == "/api/v1/query_range":
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "metric": {"__name__": "http_errors", "service.name": "payments-api"},
                                "values": [[1000, "1"], [1060, "2"]],
                            }
                        ]
                    },
                }
            )
        if path == "/api/v1/query_exemplars":
            raise TelemetryQueryError("exemplars backend unavailable")
        if path == f"/api/traces/{tid1}":
            raise TelemetryQueryError("tempo timeout on trace 1")
        if path == f"/api/traces/{tid3}":
            return _otlp_trace_payload([_make_batch("payments-api", [_make_otlp_span(trace_id=tid3, span_id="sp-3")])])
        raise AssertionError(f"Unexpected URL: {url}")

    correlator_partial = LiveTelemetryCorrelator(
        PrometheusMetricsAdapter("http://prom:9090", http_get=partial_stub),
        LokiLogsAdapter("http://loki:3100", http_get=partial_stub),
        TempoTracesAdapter("http://tempo:3200", http_get=partial_stub),
        max_queries=10,
    )
    partial_report = correlator_partial.correlate(
        promql="http_errors",
        exemplar_promql="http_errors",
        trace_ids=[tid1, tid3],
        start=1000,
        end=1060,
    )
    assert partial_report["degraded_mode"] is True
    assert partial_report["adapter_status"]["tempo"] == "error"
    assert "DROPPED_EXEMPLARS" not in partial_report["gap_codes"]


def test_self_observability_label_sanitization_finite_validation_half_open_and_sticky_outage() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout_seconds=10.0)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            breaker.allow_request(bad)
        with pytest.raises(ValueError):
            breaker.record_failure(bad, "boom")
        with pytest.raises(ValueError):
            breaker.snapshot(bad)

    with pytest.raises(ValueError):
        PlatformTelemetryMonitor(default_objective=float("nan"))
    with pytest.raises(ValueError):
        PlatformTelemetryMonitor(max_silence_seconds=float("inf"))
    with pytest.raises(ValueError):
        PlatformTelemetryMonitor(max_scrape_age_seconds=-1.0)

    monitor = PlatformTelemetryMonitor(breakers={"prometheus": breaker})
    with pytest.raises(ValueError):
        monitor.record_dependency_call("db", 10.0, ok=True)
    with pytest.raises(ValueError):
        monitor.record_stage_span("correlate", 10.0, ok=True, timestamp_epoch=float("nan"))
    with pytest.raises(ValueError):
        monitor.evaluate_platform_slo(float("nan"))
    with pytest.raises(ValueError):
        monitor.evaluate_platform_slo(1000.0, scrape_age_seconds=float("nan"))
    with pytest.raises(ValueError):
        monitor.evaluate_platform_slo(1000.0, max_scrape_age_seconds=float("inf"))

    # Untimed span (before any heartbeat) is excluded from timed burn windows
    monitor.record_stage_span("untimed\rstage\x00name", 5.0, ok=False)
    monitor.record_heartbeat(1000.0)
    monitor.record_scrape(1000.0)
    ev0 = monitor.evaluate_platform_slo(1000.0)
    assert ev0["alerts"]["platform_slo_burn_high"]["firing"] is False
    assert all(tier["long"]["count"] == 0 for tier in ev0["burn_tiers"])

    # Prometheus /metrics strips \r and control chars cleanly
    prom_text = monitor.render_prometheus_metrics(1000.0)
    assert "\r" not in prom_text
    assert "\x00" not in prom_text
    assert 'cha_bagan_stage_requests_total{stage="untimedstagename"} 1' in prom_text
    for line in prom_text.strip().splitlines():
        assert _PROM_LINE_RE.match(line), f"Invalid Prometheus line: {line!r}"

    # HALF_OPEN circuit breaker keeps degraded_mode=True until a probe succeeds (CLOSED)
    breaker.record_failure(1000.0, "down")
    assert breaker.allow_request(1015.0) is True
    assert breaker.state == CircuitState.HALF_OPEN
    half_open_eval = monitor.evaluate_platform_slo(1015.0)
    assert half_open_eval["degraded_mode"] is True
    assert half_open_eval["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is True
    assert any("circuit_breaker_half_open:prometheus" in r for r in half_open_eval["degraded_reasons"])
    breaker.record_success()
    assert monitor.evaluate_platform_slo(1016.0)["degraded_mode"] is False

    # Sticky collector_outage_seconds preserved when omitted, cleared only on explicit 0.0
    monitor.evaluate_platform_slo(1020.0, collector_outage_seconds=90.0)
    sticky_eval = monitor.evaluate_platform_slo(1021.0)
    assert sticky_eval["degraded_mode"] is True
    assert sticky_eval["collector_outage_seconds"] == 90.0
    assert sticky_eval["alerts"]["platform_telemetry_stale_or_degraded"]["firing"] is True
    cleared_eval = monitor.evaluate_platform_slo(1022.0, collector_outage_seconds=0.0)
    assert cleared_eval["degraded_mode"] is False
    assert cleared_eval["collector_outage_seconds"] == 0.0

    # Bounded ring buffers keep exact cumulative counts even after rollover
    bounded = PlatformTelemetryMonitor()
    bounded.record_heartbeat(2000.0)
    bounded.record_scrape(2000.0)
    for i in range(5010):
        bounded.record_stage_span("ingest", float(i % 50), ok=(i % 10 != 0), timestamp_epoch=2000.0)
    for i in range(1005):
        bounded.record_dependency_call("loki", float(i % 20), ok=True, timestamp_epoch=2000.0)
    assert len(bounded._spans) == 5000
    assert len(bounded._dependencies["loki"].latencies_ms) == 1000
    snap = bounded.evaluate_platform_slo(2000.0)
    assert snap["total_requests"] == 5010
    assert snap["stages"]["ingest"]["requests"] == 5010
    assert snap["dependencies"]["loki"]["calls"] == 1005


def test_docker_compose_observability_hardening() -> None:
    compose_path = REPO_ROOT / "infra" / "docker-compose.observability.yml"
    compose_cfg = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose_cfg["services"]

    prom_cmd = services["prometheus"]["command"]
    assert "--web.enable-lifecycle" not in prom_cmd

    published_ports: list[str] = []
    for svc_name, svc_cfg in services.items():
        assert "ALL" in (svc_cfg.get("cap_drop") or []), f"{svc_name} missing cap_drop: ALL"
        assert "no-new-privileges:true" in (svc_cfg.get("security_opt") or []), (
            f"{svc_name} missing no-new-privileges:true"
        )
        for port_mapping in svc_cfg.get("ports") or []:
            assert isinstance(port_mapping, str)
            assert port_mapping.startswith("127.0.0.1:"), (
                f"{svc_name} port {port_mapping!r} is not bound to 127.0.0.1"
            )
            published_ports.append(port_mapping)

    assert sorted(published_ports) == [
        "127.0.0.1:3001:3000",
        "127.0.0.1:3100:3100",
        "127.0.0.1:3200:3200",
        "127.0.0.1:4317:4317",
        "127.0.0.1:4318:4318",
        "127.0.0.1:9090:9090",
    ]
    for internal_port in ("8888", "8889", "13133"):
        assert not any(internal_port in p for p in published_ports)
