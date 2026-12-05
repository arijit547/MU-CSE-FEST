"""Regression tests reproducing Phase 1 audit bugs before fixing them."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.container import build_app
from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.services.advanced_slo import (
    detect_scrape_gap,
    evaluate_merchant_sli,
    evaluate_verification_hold,
)
from cha_bagan.domain.services.correlator import correlate_advanced
from cha_bagan.domain.services.slo_evaluator import evaluate

BST = timezone(timedelta(hours=6))
BASE_START = datetime(2026, 12, 3, 2, 5, 0, tzinfo=BST)


def _mini_bundle(
    *,
    requests=(),
    metrics=(),
    logs=(),
    traces=(),
    changes=(),
    start=BASE_START,
    duration_seconds=300,
) -> FixtureBundle:
    return FixtureBundle(
        provenance={"source_profile": "synthetic", "dataset_id": "test", "sha256": "abc123", "seed": 1},
        start=start,
        end=start + timedelta(seconds=duration_seconds),
        requests=tuple(requests),
        records={
            "metric": list(metrics),
            "log": list(logs),
            "trace": list(traces),
            "change": list(changes),
        },
    )


def test_bug3_partial_diff_edit_cannot_bypass_full_root_cause_verification(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    app = build_app(data_dir=data_dir, db_path=tmp_path / "ops.sqlite")
    with TestClient(app) as client:
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        assert len(inc["plan"]["diff"]) == 2

        # Attempting to drop one of the two attributed fields via plan edit must be rejected (422)
        only_one = [inc["plan"]["diff"][0]]
        resp = client.post(
            f"/incidents/{iid}/plan",
            json={
                "actor": "sre-alice",
                "role": "sre-oncall",
                "rationale": "Only restoring one pool limit",
                "diff_updates": only_one,
            },
        )
        assert resp.status_code == 422

    # Even directly in evaluate_verification_hold, restoring only 1 of 2 attributed fields must NOT verify
    partial_incident = {
        "attributed_cause": {
            "cause_type": "mesh_config",
            "fields": [
                {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "before": 200, "after": 20},
                {"path": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", "before": 100, "after": 10},
            ],
        },
        "plan": {
            "diff": [
                {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "expected": 20, "restore": 200},
            ],
        },
        "_target": {
            "fields": {
                "spec.trafficPolicy.connectionPool.tcp.maxConnections": 200,
                "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
            }
        },
        "impact": {"routes": {"/v1/payments/charge": 10}},
    }
    post_bundle = _mini_bundle(start=BASE_START + timedelta(minutes=10), duration_seconds=120)
    post_slo = {
        "sli": {
            "objective": 0.999,
            "edge": {"availability": 1.0, "count": 100},
            "coverage_status": "AVAILABLE",
            "latency": {"fired": False},
            "merchant": {"breaching_merchants": []},
        },
        "impact": {"eligible_routes": {"/v1/payments/charge": 100}, "routes": {}, "load_amplification_factor": 1.0},
    }
    verdict = evaluate_verification_hold(
        partial_incident, post_bundle, post_slo, BASE_START + timedelta(minutes=6), hold_seconds=60,
    )
    assert verdict["cause_removed"] is False
    assert verdict["verified"] is False


def test_bug4_attribution_correction_invalidates_stale_approval_and_rebinds_plan(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    app = build_app(data_dir=data_dir, db_path=tmp_path / "ops.sqlite")
    with TestClient(app) as client:
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        old_target = inc["plan"]["target"]
        old_rev = inc["plan"]["revision"]

        # Approve old plan
        appr = client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"})
        assert appr.status_code == 200
        assert appr.json()["approval"]["decision"] == "approve"

        # Operator corrects attribution to a different target object
        corr = client.post(
            f"/incidents/{iid}/attribution",
            json={
                "actor": "platform-bob",
                "decision": "correct",
                "rationale": "Actual culprit is ledger-v2-pool",
                "object_kind": "DestinationRule",
                "object_name": "ledger-v2-pool",
                "field": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": 200,
                "current_value": 15,
            },
        )
        assert corr.status_code == 200
        body = corr.json()
        assert body["review_status"] == "CORRECTED"
        assert body["approval"] is None
        assert "ledger-v2-pool" in body["plan"]["target"]
        assert body["plan"]["target"] != old_target

        # Old target action must no longer succeed under stale approval
        stale_act = client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": "stale-after-correct", "target": old_target, "revision": old_rev},
        )
        assert stale_act.status_code in (404, 409)

        # Even targeting the new plan without re-approval must be refused (APPROVAL_REQUIRED)
        unapproved = client.post(
            f"/incidents/{iid}/actions",
            json={
                "idempotency_key": "new-unapproved",
                "target": body["plan"]["target"],
                "revision": body["plan"]["revision"],
            },
        )
        assert unapproved.status_code == 409
        assert unapproved.json()["error"] == "APPROVAL_REQUIRED"


def test_bug5_scenario_i_does_not_merge_distinct_destination_rules_and_k_requires_telemetry():
    # Part 1: Same commit splits the two pool fields across two DIFFERENT DestinationRule objects/namespaces
    metrics = [
        {"id": "MET-1", "name": "envoy_cluster_upstream_cx_overflow", "labels": {"service": "payments-api", "peer_service": "ledger-service"}, "value": 100},
        {"id": "MET-2", "name": "envoy_cluster_upstream_rq_pending_overflow", "labels": {"service": "payments-api", "peer_service": "ledger-service"}, "value": 80},
    ]
    logs = [
        {
            "id": "LOG-1", "trace_id": "tr-1", "timestamp": (BASE_START + timedelta(seconds=5)).isoformat(),
            "service": "payments-api", "peer_service": "ledger-service", "reporter": "source",
            "http_status": 503, "response_flags": "UO", "message": "upstream overflow",
        }
    ]
    traces = [
        {
            "id": "TRC-1", "trace_id": "tr-1", "span_id": "span-1",
            "timestamp": (BASE_START + timedelta(seconds=5)).isoformat(),
            "service": "payments-api", "peer_service": "ledger-service",
            "span_kind": "CLIENT", "status_code": "ERROR",
        }
    ]
    split_changes = [
        {
            "id": "CHG-1", "source": "git", "commit_sha": "sha-split", "object_kind": "DestinationRule",
            "object_name": "ledger-dr-a", "namespace": "ns-a", "host": "ledger-service",
            "field": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
            "previous_value": 200, "current_value": 20,
            "committed_at": (BASE_START - timedelta(minutes=4)).isoformat(),
            "merged_at": (BASE_START - timedelta(minutes=2)).isoformat(),
            "synced_at": (BASE_START - timedelta(minutes=1)).isoformat(),
        },
        {
            "id": "CHG-2", "source": "git", "commit_sha": "sha-split", "object_kind": "DestinationRule",
            "object_name": "ledger-dr-b", "namespace": "ns-b", "host": "ledger-service",
            "field": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
            "previous_value": 100, "current_value": 10,
            "committed_at": (BASE_START - timedelta(minutes=4)).isoformat(),
            "merged_at": (BASE_START - timedelta(minutes=2)).isoformat(),
            "synced_at": (BASE_START - timedelta(minutes=1)).isoformat(),
        },
        {
            "id": "CHG-3", "source": "git", "commit_sha": "sha-other", "object_kind": "Deployment",
            "object_name": "payments-api", "namespace": "ns-a", "service": "payments-api",
            "field": "spec.template.spec.containers[0].image",
            "previous_value": "v1", "current_value": "v2",
            "committed_at": (BASE_START - timedelta(minutes=3)).isoformat(),
            "merged_at": (BASE_START - timedelta(minutes=2)).isoformat(),
            "synced_at": (BASE_START - timedelta(minutes=1)).isoformat(),
        },
    ]
    bundle_split = _mini_bundle(metrics=metrics, logs=logs, traces=traces, changes=split_changes)
    res_i = correlate_advanced(bundle_split)
    assert res_i is None or res_i["status"] != "ATTRIBUTED"

    # Part 2: Scenario K with NO metrics, logs, or traces must NOT return ATTRIBUTED
    failing_req = RequestObservation(
        raw_id="REQ-1", scoped_id="s:k:REQ-1", timestamp=BASE_START + timedelta(seconds=5),
        route="/v1/payments/charge", service="payments-api", outcome="error",
        attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=120.0,
    )
    ff_change = {
        "id": "CHG-FF-1", "source": "feature_flag", "object_kind": "FeatureFlag",
        "object_name": "strict_kyc_v2", "service": "payments-api", "route": "/v1/payments/charge",
        "applied_at": (BASE_START - timedelta(minutes=2)).isoformat(),
        "field": "enabled", "previous_value": False, "current_value": True,
    }
    bundle_k_empty = _mini_bundle(requests=[failing_req], metrics=[], logs=[], traces=[], changes=[ff_change])
    res_k = correlate_advanced(bundle_k_empty)
    assert res_k is None or res_k["status"] != "ATTRIBUTED"


def test_bug6_missing_merchant_error_metric_and_sparse_healthy_scrape_gap():
    # Missing error counter must NOT report 100% availability
    metrics_missing_err = [
        {
            "id": "M-1", "name": "http_requests_total", "value": 200,
            "labels": {"service": "payments-api", "merchant_id": "M-1007", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
        }
    ]
    res = evaluate_merchant_sli(_mini_bundle(metrics=metrics_missing_err), {"service": "payments-api", "objective": 0.999})
    m = res["merchants"]["M-1007"]
    assert m["availability"] is None
    assert m["status"] == "INCOMPLETE_METRICS"
    assert m["breached"] is False

    # Sparse requests with explicit healthy up==1 scrape metrics must NOT be flagged as a scrape gap
    sparse_rows = [
        RequestObservation(
            raw_id="REQ-1", scoped_id="s:1:REQ-1", timestamp=BASE_START + timedelta(seconds=5),
            route="/v1/payments/charge", service="payments-api", outcome="success",
            attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=40.0,
        ),
        RequestObservation(
            raw_id="REQ-2", scoped_id="s:1:REQ-2", timestamp=BASE_START + timedelta(seconds=120),
            route="/v1/payments/charge", service="payments-api", outcome="success",
            attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=40.0,
        ),
    ]
    healthy_up = [
        {
            "id": "UP-1", "name": "up", "value": 1,
            "window_start": BASE_START.isoformat(),
            "window_end": (BASE_START + timedelta(seconds=300)).isoformat(),
        }
    ]
    gap = detect_scrape_gap(_mini_bundle(requests=sparse_rows, metrics=healthy_up, duration_seconds=300), max_gap_seconds=30)
    assert gap["has_gap"] is False


def test_bug10_full_window_budget_uses_actual_eligible_requests():
    # 1 full day at 1 req/sec (86,400 eligible requests) with 100 failures, objective 99.9% -> allowed = 86.4 -> 115.74%
    duration = 86400
    rows = [
        RequestObservation(
            raw_id=f"REQ-{i}", scoped_id=f"s:1d:REQ-{i}", timestamp=BASE_START + timedelta(seconds=i),
            route="/v1/payments/charge", service="payments-api",
            outcome="error" if i < 100 else "success",
            attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=45.0,
        )
        for i in range(duration)
    ]
    config = {
        "service": "payments-api",
        "edge_services": ["payments-api"],
        "objective": 0.999,
        "budget_days": 1,
        "expected_requests_per_second": 100,
        "exclusions": ["canary", "mesh_rejected", "retry_attempt"],
        "display_window": {"name": "5m", "seconds": 300},
        "tiers": [
            {"name": "tier1", "notification": "page", "threshold": 14.4,
             "long": {"name": "1h", "seconds": 3600}, "short": {"name": "5m", "seconds": 300}},
        ],
    }
    res = evaluate(_mini_bundle(requests=rows, duration_seconds=duration), config)
    assert res["budget"]["budget_basis"] == "actual"
    assert res["budget"]["observed_consumed_fraction"] == pytest.approx(100 / 86.4, rel=1e-4)


def test_bug14_recompute_slo_preserves_advanced_sli_and_cause_severity(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    app = build_app(data_dir=data_dir, db_path=tmp_path / "ops.sqlite")
    with TestClient(app) as client:
        # Scenario O is alert_storm_root -> SEV-1; recomputing objective must preserve SEV-1
        inc_o = client.post("/scenarios/O/run", json={"source": "synthetic"}).json()
        assert inc_o["severity"] == "SEV-1"
        recomp_o = client.post(f"/incidents/{inc_o['incident_id']}/slo/recompute", json={"objective": 0.99})
        assert recomp_o.status_code == 200
        assert recomp_o.json()["severity"] == "SEV-1"

        # Scenario N is gray_failure / merchant breach -> SEV-2; recomputing must preserve SEV-2 & latency/merchant SLI
        inc_n = client.post("/scenarios/N/run", json={"source": "synthetic"}).json()
        assert inc_n["severity"] == "SEV-2"
        recomp_n = client.post(f"/incidents/{inc_n['incident_id']}/slo/recompute", json={"objective": 0.99})
        assert recomp_n.status_code == 200
        assert recomp_n.json()["severity"] == "SEV-2"
        assert "latency" in recomp_n.json()["sli"]
        assert "merchant" in recomp_n.json()["sli"]
