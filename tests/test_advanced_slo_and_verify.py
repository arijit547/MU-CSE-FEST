from datetime import datetime, timedelta
from random import Random

import pytest

from cha_bagan.composition.config_loader import load_config
from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.services.advanced_slo import (
    detect_scrape_gap,
    evaluate_latency_sli,
    evaluate_merchant_sli,
    evaluate_verification_hold,
)
from cha_bagan.domain.services.slo_evaluator import evaluate

BASE_START = datetime.fromisoformat("2026-12-03T02:05:00+06:00")
SERVICE = "payments-api"


def _req(
    idx: int,
    offset_seconds: int,
    *,
    route: str = "/v1/payments/charge",
    service: str = SERVICE,
    outcome: str = "success",
    attempt_number: int = 1,
    is_canary: bool = False,
    mesh_rejected: bool = False,
    latency_ms: float = 45.0,
    start: datetime = BASE_START,
) -> RequestObservation:
    return RequestObservation(
        raw_id=f"REQ-{idx}",
        scoped_id=f"synthetic:test:REQ-{idx}",
        timestamp=start + timedelta(seconds=offset_seconds),
        route=route,
        service=service,
        outcome=outcome,
        attempt_number=attempt_number,
        is_canary=is_canary,
        mesh_rejected=mesh_rejected,
        latency_ms=latency_ms,
    )


def _bundle(
    requests: list[RequestObservation],
    *,
    start: datetime = BASE_START,
    duration_seconds: int = 300,
    metrics: list[dict] | None = None,
    dataset_id: str = "test-dataset",
) -> FixtureBundle:
    return FixtureBundle(
        provenance={"source_profile": "synthetic", "dataset_id": dataset_id, "sha256": "0" * 64},
        start=start,
        end=start + timedelta(seconds=duration_seconds),
        requests=tuple(requests),
        records={"metric": metrics or [], "log": [], "trace": [], "change": []},
    )


def test_scenario_n_gray_failure_latency_sli_and_low_traffic_guard():
    # Scenario N: 2 slow routes breach p99 (>500ms) while availability is 100%;
    # healthy route stays healthy; low-traffic slow route (<20 reqs) is guarded.
    config = {**load_config()["slo"], "latency_p99_threshold_ms": 500.0, "low_traffic_min_requests": 20}
    rows: list[RequestObservation] = []
    idx = 0
    for sec in range(300):
        # Healthy route: 300 requests, all 40ms
        rows.append(_req(idx, sec, route="/v1/payments/status", latency_ms=40.0))
        idx += 1
        # Slow route 1: 100 requests (every 3rd sec), latencies 100..1090ms -> p99 > 500ms
        if sec % 3 == 0:
            step = sec // 3
            lat = 100.0 + step * 10.0  # 100..1090 (100 samples: p50=590, p95=1040, p99=1080)
            rows.append(_req(idx, sec, route="/v1/payments/charge", latency_ms=lat))
            idx += 1
        # Slow route 2: 50 requests (every 6th sec), mostly fast with 5% tail at 900ms -> p99=900ms
        if sec % 6 == 0:
            step = sec // 6
            lat = 900.0 if step >= 48 else 60.0
            rows.append(_req(idx, sec, route="/v1/payments/capture", latency_ms=lat))
            idx += 1
        # Low-traffic slow route: only 15 requests (<20 guard), all 1200ms
        if sec < 15:
            rows.append(_req(idx, sec, route="/v1/payments/refund", latency_ms=1200.0))
            idx += 1

    # Add excluded slow requests (canary, mesh_rejected, retry) on healthy route — must not cause breach
    for extra in range(30):
        rows.append(_req(idx, extra, route="/v1/payments/status", is_canary=True, latency_ms=2500.0))
        idx += 1
        rows.append(_req(idx, extra, route="/v1/payments/status", mesh_rejected=True, latency_ms=2500.0))
        idx += 1
        rows.append(_req(idx, extra, route="/v1/payments/status", attempt_number=2, latency_ms=2500.0))
        idx += 1

    bundle = _bundle(rows, duration_seconds=300)

    # Availability stays 100% and no burn tier fires
    avail = evaluate(bundle, config)
    assert avail["sli"]["edge"]["availability"] == pytest.approx(1.0)
    assert all(not tier["fired"] for tier in avail["burn"])

    # Latency SLI fires strictly on the 2 slow routes
    lat_result = evaluate_latency_sli(bundle, config)
    assert lat_result["threshold_ms"] == pytest.approx(500.0)
    assert lat_result["fired"] is True
    assert lat_result["breaching_routes"] == ["/v1/payments/capture", "/v1/payments/charge"]

    charge = lat_result["routes"]["/v1/payments/charge"]
    assert charge["count"] == 100
    assert charge["p50_ms"] == pytest.approx(590.0)
    assert charge["p95_ms"] == pytest.approx(1040.0)
    assert charge["p99_ms"] == pytest.approx(1080.0)
    assert charge["breached"] is True

    capture = lat_result["routes"]["/v1/payments/capture"]
    assert capture["count"] == 50
    assert capture["p50_ms"] == pytest.approx(60.0)
    assert capture["p95_ms"] == pytest.approx(60.0)
    assert capture["p99_ms"] == pytest.approx(900.0)
    assert capture["breached"] is True

    status_route = lat_result["routes"]["/v1/payments/status"]
    assert status_route["count"] == 300
    assert status_route["p99_ms"] == pytest.approx(40.0)
    assert status_route["breached"] is False

    refund = lat_result["routes"]["/v1/payments/refund"]
    assert refund["count"] == 15
    assert refund["p99_ms"] == pytest.approx(1200.0)
    assert refund["breached"] is False

    # Shuffling request order yields identical output
    shuffled = list(rows)
    Random(42).shuffle(shuffled)
    assert evaluate_latency_sli(_bundle(shuffled, duration_seconds=300), config) == lat_result


def test_latency_sli_respects_display_window_and_service_filter():
    config = {**load_config()["slo"], "latency_p99_threshold_ms": 500.0, "low_traffic_min_requests": 20}
    start = BASE_START - timedelta(seconds=600)
    rows: list[RequestObservation] = []
    idx = 0
    # Slow traffic outside the 5-minute (300s) display window
    for sec in range(30):
        rows.append(_req(idx, sec, route="/v1/payments/charge", latency_ms=1500.0, start=start))
        idx += 1
    # Fast traffic inside the display window (last 300s: offsets 600..899)
    for sec in range(600, 900):
        rows.append(_req(idx, sec, route="/v1/payments/charge", latency_ms=55.0, start=start))
        idx += 1
    # Slow traffic for a different service inside display window
    for sec in range(600, 630):
        rows.append(_req(idx, sec, route="/v1/payments/charge", service="other-service", latency_ms=2000.0, start=start))
        idx += 1

    bundle = _bundle(rows, start=start, duration_seconds=900)
    res = evaluate_latency_sli(bundle, config)
    assert res["fired"] is False
    assert res["breaching_routes"] == []
    assert res["routes"]["/v1/payments/charge"]["count"] == 300
    assert res["routes"]["/v1/payments/charge"]["p99_ms"] == pytest.approx(55.0)


def test_evaluate_merchant_sli_catches_100pct_failing_merchant_inside_healthy_aggregate():
    # R8: M-1007 at 100% failure (40/40) while aggregate availability across all merchants is 50000/50040 = 0.9992 >= 0.999
    config = {**load_config()["slo"], "low_traffic_min_requests": 20}
    win_start = BASE_START.isoformat()
    win_end = (BASE_START + timedelta(seconds=300)).isoformat()
    metrics = [
        # Aggregate metric without merchant_id must be ignored
        {
            "id": "MET-AGG-1", "name": "http_requests_total",
            "labels": {"service": SERVICE}, "window_start": win_start, "window_end": win_end, "value": 50040,
        },
        # Healthy merchants
        {
            "id": "MET-M1-T", "name": "http_requests_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1001"},
            "window_start": win_start, "window_end": win_end, "value": 25000,
        },
        {
            "id": "MET-M1-E", "name": "http_requests_errors_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1001"},
            "window_start": win_start, "window_end": win_end, "value": 0,
        },
        {
            "id": "MET-M2-T", "name": "http_requests_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1002"},
            "window_start": win_start, "window_end": win_end, "value": 25000,
        },
        {
            "id": "MET-M2-E", "name": "http_requests_errors_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1002"},
            "window_start": win_start, "window_end": win_end, "value": 0,
        },
        # Failing merchant M-1007 split across two 1m buckets (20 + 20 = 40 total, 40 errors)
        {
            "id": "MET-M7-T1", "name": "http_requests_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1007"},
            "window_start": win_start, "window_end": win_end, "value": 20,
        },
        {
            "id": "MET-M7-T2", "name": "http_requests_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1007"},
            "window_start": win_start, "window_end": win_end, "value": 20,
        },
        {
            "id": "MET-M7-E1", "name": "http_requests_errors_total",
            "labels": {"service": SERVICE, "merchant_id": "M-1007"},
            "window_start": win_start, "window_end": win_end, "value": 40,
        },
        # Low-traffic failing merchant below low_traffic_min_requests=20 guard
        {
            "id": "MET-MLOW-T", "name": "http_requests_total",
            "labels": {"service": SERVICE, "merchant_id": "M-LOW"},
            "window_start": win_start, "window_end": win_end, "value": 10,
        },
        {
            "id": "MET-MLOW-E", "name": "http_requests_errors_total",
            "labels": {"service": SERVICE, "merchant_id": "M-LOW"},
            "window_start": win_start, "window_end": win_end, "value": 10,
        },
        # Other service merchant must be ignored
        {
            "id": "MET-OTHER-T", "name": "http_requests_total",
            "labels": {"service": "other-svc", "merchant_id": "M-OTHER"},
            "window_start": win_start, "window_end": win_end, "value": 50,
        },
        {
            "id": "MET-OTHER-E", "name": "http_requests_errors_total",
            "labels": {"service": "other-svc", "merchant_id": "M-OTHER"},
            "window_start": win_start, "window_end": win_end, "value": 50,
        },
    ]

    res = evaluate_merchant_sli(_bundle([], metrics=metrics), config)
    assert res["breaching_merchants"] == ["M-1007"]
    assert "M-OTHER" not in res["merchants"]

    m7 = res["merchants"]["M-1007"]
    assert m7["count"] == 40
    assert m7["errors"] == 40
    assert m7["error_rate"] == pytest.approx(1.0)
    assert m7["availability"] == pytest.approx(0.0)
    assert m7["breached"] is True

    assert res["merchants"]["M-1001"]["availability"] == pytest.approx(1.0)
    assert res["merchants"]["M-1001"]["breached"] is False
    assert res["merchants"]["M-LOW"]["availability"] == pytest.approx(0.0)
    assert res["merchants"]["M-LOW"]["breached"] is False

    # Zero-request merchant and excluded canary merchant errors do not crash or breach
    edge_metrics = [
        {"id": "MET-Z", "name": "http_requests_total", "labels": {"service": SERVICE, "merchant_id": "M-ZERO"}, "value": 0},
        {"id": "MET-C1", "name": "http_requests_total", "labels": {"service": SERVICE, "merchant_id": "M-CAN", "is_canary": True}, "value": 50},
        {"id": "MET-C2", "name": "http_requests_errors_total", "labels": {"service": SERVICE, "merchant_id": "M-CAN", "is_canary": True}, "value": 50},
    ]
    edge_res = evaluate_merchant_sli(_bundle([], metrics=edge_metrics), config)
    assert edge_res["breaching_merchants"] == []
    assert edge_res["merchants"]["M-ZERO"] == {
        "count": 0, "errors": None, "error_rate": None, "availability": None,
        "breached": False, "status": "INCOMPLETE_METRICS",
    }
    assert "M-CAN" not in edge_res["merchants"]


def test_detect_scrape_gap_missing_timestamps_and_up_zero():
    # 1. Healthy 300s coverage -> no gap
    healthy_rows = [_req(sec, sec) for sec in range(300)]
    healthy_metrics = [{
        "id": "MET-UP-OK", "name": "up", "labels": {"service": SERVICE},
        "window_start": BASE_START.isoformat(),
        "window_end": (BASE_START + timedelta(seconds=300)).isoformat(),
        "value": 1,
    }]
    healthy = detect_scrape_gap(_bundle(healthy_rows, metrics=healthy_metrics), max_gap_seconds=30)
    assert healthy == {"has_gap": False, "max_missing_seconds": 0, "gap_windows": [], "no_data_alert": False}

    # 2. Missing 29 seconds (< 30 threshold) -> below threshold, no alert
    short_gap_rows = [_req(sec, sec) for sec in range(300) if not (100 <= sec < 129)]
    short_res = detect_scrape_gap(_bundle(short_gap_rows), max_gap_seconds=30)
    assert short_res["has_gap"] is False
    assert short_res["no_data_alert"] is False
    assert short_res["max_missing_seconds"] == 29
    assert short_res["gap_windows"] == []

    # 3. Missing 45 seconds (100..144) >= 30s -> triggers gap and no_data_alert
    gap_rows = [_req(sec, sec) for sec in range(300) if not (100 <= sec < 145)]
    gap_res = detect_scrape_gap(_bundle(gap_rows), max_gap_seconds=30)
    assert gap_res["has_gap"] is True
    assert gap_res["no_data_alert"] is True
    assert gap_res["max_missing_seconds"] == 45
    assert len(gap_res["gap_windows"]) == 1
    assert gap_res["gap_windows"][0]["start"] == (BASE_START + timedelta(seconds=100)).isoformat()
    assert gap_res["gap_windows"][0]["end"] == (BASE_START + timedelta(seconds=145)).isoformat()
    assert gap_res["gap_windows"][0]["duration_seconds"] == 45

    # 4. Prometheus up == 0 metric windows (contiguous 15s windows merged into 45s)
    up_zero_metrics = [
        {
            "id": "MET-UP-0A", "name": "up", "labels": {"service": SERVICE},
            "window_start": (BASE_START + timedelta(seconds=60)).isoformat(),
            "window_end": (BASE_START + timedelta(seconds=75)).isoformat(),
            "value": 0,
        },
        {
            "id": "MET-UP-0B", "name": "up", "labels": {"service": SERVICE},
            "window_start": (BASE_START + timedelta(seconds=75)).isoformat(),
            "window_end": (BASE_START + timedelta(seconds=105)).isoformat(),
            "value": 0,
        },
    ]
    up_res = detect_scrape_gap(_bundle(healthy_rows, metrics=up_zero_metrics), max_gap_seconds=30)
    assert up_res["has_gap"] is True
    assert up_res["no_data_alert"] is True
    assert up_res["max_missing_seconds"] == 45
    assert len(up_res["gap_windows"]) == 1
    assert up_res["gap_windows"][0]["start"] == (BASE_START + timedelta(seconds=60)).isoformat()
    assert up_res["gap_windows"][0]["end"] == (BASE_START + timedelta(seconds=105)).isoformat()
    assert up_res["gap_windows"][0]["duration_seconds"] == 45

    # 5. Empty requests across a 60s window and explicit scrape_gap metadata metric
    empty_res = detect_scrape_gap(_bundle([], duration_seconds=60), max_gap_seconds=30)
    assert empty_res["has_gap"] is True
    assert empty_res["no_data_alert"] is True
    assert empty_res["max_missing_seconds"] == 60

    meta_gap_metrics = [{
        "id": "MET-GAP-1", "name": "scrape_gap", "labels": {"service": SERVICE},
        "window_start": (BASE_START + timedelta(seconds=10)).isoformat(),
        "window_end": (BASE_START + timedelta(seconds=50)).isoformat(),
        "value": 40,
    }]
    meta_res = detect_scrape_gap(_bundle(healthy_rows, metrics=meta_gap_metrics), max_gap_seconds=30)
    assert meta_res["has_gap"] is True
    assert meta_res["no_data_alert"] is True
    assert meta_res["max_missing_seconds"] == 40


def test_r12_scenario_m_metastable_storm_cause_removed_symptom_persists():
    slo_cfg = load_config()["slo"]
    action_at = BASE_START + timedelta(minutes=5)
    # Incident whose DestinationRule fields WERE restored in readback
    incident = {
        "impact": {"routes": {"/v1/payments/charge": 4260}},
        "plan": {
            "diff": [
                {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "expected": 20, "restore": 200},
                {"path": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", "expected": 10, "restore": 100},
            ]
        },
        "_target": {
            "fields": {
                "spec.trafficPolicy.connectionPool.tcp.maxConnections": 200,
                "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 100,
            }
        },
    }

    # Post-action bundle (300s hold >= 60s): 10% edge failures + 2 retries per failure -> load amp 1.20x
    rows: list[RequestObservation] = []
    idx = 0
    for sec in range(300):
        for n in range(20):
            failed = n < 2
            rows.append(_req(idx, sec, outcome="error" if failed else "success", start=action_at))
            idx += 1
            if failed:
                for attempt in (2, 3):
                    rows.append(_req(idx, sec, outcome="error", attempt_number=attempt, start=action_at))
                    idx += 1

    post_bundle = _bundle(rows, start=action_at, duration_seconds=300, dataset_id="M-recovery")
    post_slo = evaluate(post_bundle, slo_cfg)

    verdict = evaluate_verification_hold(incident, post_bundle, post_slo, action_at=action_at, hold_seconds=60)
    assert verdict["cause_removed"] is True
    assert verdict["symptom_resolved"] is False
    assert verdict["verified"] is False
    assert verdict["post_action_observations"] is True
    assert verdict["hold_satisfied"] is True
    assert verdict["hold_elapsed_seconds"] == pytest.approx(300.0)
    assert verdict["metastable_storm"] is True
    assert verdict["recommended_action"] == {
        "level": "load_shed",
        "held": True,
        "description": "Hold temporary load-shedding / retry-budget cap to drain metastable retry storm; do not loop rollback.",
    }
    assert verdict["affected_routes_observed"] is True
    assert verdict["observed_requests"] == 6000
    assert verdict["availability"] == pytest.approx(0.9)
    assert verdict["objective"] == pytest.approx(0.999)

    # If cause was NOT removed, do NOT misclassify as post-removal metastable storm
    unrestored = {
        **incident,
        "_target": {
            "fields": {
                "spec.trafficPolicy.connectionPool.tcp.maxConnections": 20,
                "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
            }
        },
    }
    unrestored_verdict = evaluate_verification_hold(unrestored, post_bundle, post_slo, action_at=action_at, hold_seconds=60)
    assert unrestored_verdict["cause_removed"] is False
    assert unrestored_verdict["metastable_storm"] is False
    assert unrestored_verdict["recommended_action"] is None


def test_r12_hold_period_too_short_blocks_verification():
    slo_cfg = {**load_config()["slo"], "display_window": {"name": "30s", "seconds": 30}}
    action_at = BASE_START + timedelta(minutes=5)
    incident = {
        "impact": {"routes": {"/v1/payments/charge": 4260}},
        "plan": {
            "diff": [
                {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "expected": 20, "restore": 200},
            ]
        },
        "_target": {"fields": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200}},
    }

    # Only 30 seconds of clean post-action telemetry (< 60s hold period)
    rows = [_req(sec, sec, outcome="success", start=action_at) for sec in range(30)]
    post_bundle = _bundle(rows, start=action_at, duration_seconds=30, dataset_id="A-short-hold")
    post_slo = evaluate(post_bundle, slo_cfg)
    assert post_slo["sli"]["coverage_status"] == "AVAILABLE"
    assert post_slo["sli"]["edge"]["availability"] == pytest.approx(1.0)

    verdict = evaluate_verification_hold(incident, post_bundle, post_slo, action_at=action_at, hold_seconds=60)
    assert verdict["cause_removed"] is True
    assert verdict["post_action_observations"] is True
    assert verdict["hold_elapsed_seconds"] == pytest.approx(30.0)
    assert verdict["hold_satisfied"] is False
    assert verdict["symptom_resolved"] is False
    assert verdict["verified"] is False
    assert verdict["metastable_storm"] is False
    assert verdict["recommended_action"] is None


def test_r12_scenario_e_zero_affected_routes_verification():
    slo_cfg = load_config()["slo"]
    action_at = BASE_START + timedelta(minutes=5)
    # Scenario E (replica_fault): 0 edge requests failed (impact.routes is empty) and plan.diff is empty
    incident = {
        "impact": {"routes": {}},
        "plan": {"diff": []},
        "_target": {"fields": {}},
    }

    clean_rows = [_req(sec, sec, outcome="success", start=action_at) for sec in range(300)]
    clean_bundle = _bundle(clean_rows, start=action_at, duration_seconds=300, dataset_id="E-recovery")
    clean_slo = evaluate(clean_bundle, slo_cfg)

    verdict = evaluate_verification_hold(incident, clean_bundle, clean_slo, action_at=action_at, hold_seconds=60)
    assert verdict["cause_removed"] is True
    assert verdict["symptom_resolved"] is True
    assert verdict["verified"] is True
    assert verdict["post_action_observations"] is True
    assert verdict["hold_satisfied"] is True
    assert verdict["hold_elapsed_seconds"] == pytest.approx(300.0)
    assert verdict["affected_routes_observed"] is True
    assert verdict["observed_requests"] == 300
    assert verdict["availability"] == pytest.approx(1.0)
    assert verdict["metastable_storm"] is False
    assert verdict["recommended_action"] is None

    # If crashing pod metric still > 0 in post_bundle, cause_removed must be False
    still_crashing_metrics = [{
        "id": "MET-POD-CRASH",
        "name": "kube_pod_container_status_waiting_reason",
        "labels": {"service": SERVICE, "pod": "payments-api-6d8f7b9c4-x9k2p", "reason": "CrashLoopBackOff"},
        "window_start": action_at.isoformat(),
        "window_end": (action_at + timedelta(seconds=300)).isoformat(),
        "value": 1,
    }]
    crashing_bundle = _bundle(
        clean_rows, start=action_at, duration_seconds=300, metrics=still_crashing_metrics, dataset_id="E-still-crashing"
    )
    crashing_verdict = evaluate_verification_hold(incident, crashing_bundle, clean_slo, action_at=action_at, hold_seconds=60)
    assert crashing_verdict["cause_removed"] is False
    assert crashing_verdict["verified"] is False


def test_r12_verification_happy_path_pre_action_and_non_retry_failure():
    slo_cfg = load_config()["slo"]
    action_at = BASE_START + timedelta(minutes=5)
    incident = {
        "impact": {"routes": {"/v1/payments/charge": 4260}},
        "plan": {
            "diff": [
                {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "expected": 20, "restore": 200},
            ]
        },
        "_target": {"fields": {"spec.trafficPolicy.connectionPool.tcp.maxConnections": 200}},
    }

    # 1. Clean 300s post-action recovery -> verified=True
    clean_rows = [_req(sec, sec, outcome="success", start=action_at) for sec in range(300)]
    clean_bundle = _bundle(clean_rows, start=action_at, duration_seconds=300, dataset_id="A-recovery")
    clean_slo = evaluate(clean_bundle, slo_cfg)
    ok = evaluate_verification_hold(incident, clean_bundle, clean_slo, action_at=action_at, hold_seconds=60)
    assert ok["verified"] is True
    assert ok["cause_removed"] is True
    assert ok["symptom_resolved"] is True
    assert ok["hold_satisfied"] is True
    assert ok["affected_routes_observed"] is True
    assert ok["metastable_storm"] is False
    assert ok["recommended_action"] is None

    # 2. Bundle starting before action_at -> post_action_observations=False -> verified=False
    early_bundle = _bundle(
        [_req(sec, sec, outcome="success", start=BASE_START) for sec in range(300)],
        start=BASE_START,
        duration_seconds=300,
    )
    early_slo = evaluate(early_bundle, slo_cfg)
    early = evaluate_verification_hold(incident, early_bundle, early_slo, action_at=action_at, hold_seconds=60)
    assert early["post_action_observations"] is False
    assert early["symptom_resolved"] is False
    assert early["verified"] is False

    # 3. Non-retry 100% failure (Scenario H style) -> cause_removed=True, symptom_resolved=False, metastable_storm=False
    down_rows = [_req(sec, sec, outcome="error", start=action_at) for sec in range(300)]
    down_bundle = _bundle(down_rows, start=action_at, duration_seconds=300, dataset_id="H-recovery-failed")
    down_slo = evaluate(down_bundle, slo_cfg)
    down = evaluate_verification_hold(incident, down_bundle, down_slo, action_at=action_at, hold_seconds=60)
    assert down["cause_removed"] is True
    assert down["symptom_resolved"] is False
    assert down["verified"] is False
    assert down["metastable_storm"] is False
    assert down["recommended_action"] is None
