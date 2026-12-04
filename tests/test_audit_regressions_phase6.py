"""Regression tests reproducing Phase 6 confirmed review gaps before fixing them."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.container import build_app
from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.services.advanced_slo import evaluate_verification_hold
from cha_bagan.domain.services.agent_controls import compute_calibration_metrics
from cha_bagan.domain.services.safety_chain import (
    RECOVERY_LADDER,
    SafetyChain,
    propose,
)

BST = timezone(timedelta(hours=6))
BASE_START = datetime(2026, 12, 3, 2, 5, 0, tzinfo=BST)


class _AbstainingLLMAdapter:
    mode = "llm"

    def analyze(self, bundle, baseline, slo, corrections):
        return {
            "mode": "llm",
            "provider": "openai_compat:gpt-5.6-terra",
            "live_model_verified": True,
            "fallback_reason": None,
            "guardrail_violations": [],
            "loop_detected": False,
            "applied_corrections": 0,
            "proposal": {
                "proposed_status": "NEEDS_REVIEW",
                "summary": "Ambiguous telemetry; abstaining from automatic attribution",
                "operator_explanation": "Trace sampling prevents confirming upstream pool ownership.",
                "evidence_ids": [],
                "ruled_out": [],
            },
        }


def test_l0_observe_only_and_l1_suggest_only_enforced(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "autonomy.sqlite"
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        # L0: read telemetry and explain only — NO attribution proposal, NO plan
        assert client.post(
            "/control/autonomy",
            json={"level": "L0", "actor": "ic-alice", "rationale": "Observe only drill"},
        ).status_code == 200
        inc_l0 = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        assert inc_l0["autonomy_level"] == "L0"
        assert inc_l0["status"] == "NEEDS_REVIEW"
        assert inc_l0["attributed_cause"]["status"] == "NEEDS_REVIEW"
        assert inc_l0["plan"] is None
        assert inc_l0["safety_decision"]["refusing_guard"] == "autonomy_l0_observe_only"

        # L1: propose attribution + plan, but BLOCK execution (suggest-only)
        assert client.post(
            "/control/autonomy",
            json={"level": "L1", "actor": "ic-alice", "rationale": "Suggest only"},
        ).status_code == 200
        inc_l1 = client.post("/scenarios/B/run", json={"source": "synthetic"}).json()
        iid_b = inc_l1["incident_id"]
        assert inc_l1["attributed_cause"]["status"] == "ATTRIBUTED"
        assert inc_l1["plan"] is not None
        assert client.post(f"/incidents/{iid_b}/approvals", json={"actor": "ic-alice", "decision": "approve"}).status_code == 200
        act_l1 = client.post(
            f"/incidents/{iid_b}/actions",
            json={"idempotency_key": "l1-block", "target": inc_l1["plan"]["target"], "revision": inc_l1["plan"]["revision"]},
        )
        assert act_l1.status_code == 409
        assert act_l1.json()["error"] == "AUTONOMY_L1_SUGGEST_ONLY"

        # Also lowering back to L0 after creating an L2 incident must block act() even with kill switch OFF
        assert client.post("/control/autonomy", json={"level": "L2", "actor": "ic-alice", "rationale": "L2"}).status_code == 200
        inc_c = client.post("/scenarios/C/run", json={"source": "synthetic"}).json()
        iid_c = inc_c["incident_id"]
        assert client.post(f"/incidents/{iid_c}/approvals", json={"actor": "ic-alice", "decision": "approve"}).status_code == 200
        assert client.post("/control/autonomy", json={"level": "L0", "actor": "ic-alice", "rationale": "Drop to L0"}).status_code == 200
        act_l0 = client.post(
            f"/incidents/{iid_c}/actions",
            json={"idempotency_key": "l0-block", "target": inc_c["plan"]["target"], "revision": inc_c["plan"]["revision"]},
        )
        assert act_l0.status_code == 409
        assert act_l0.json()["error"] == "AUTONOMY_L0_OBSERVE_ONLY"


def test_r2_ai_abstention_downgrades_to_needs_review(tmp_path: Path):
    from cha_bagan.adapters.driven.clock.clock import FixedClock
    from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
    from cha_bagan.application.pipeline import collect_incident
    from cha_bagan.composition.config_loader import load_config

    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    bundle = FixtureCatalog(data_dir).load("A")
    cfg = load_config()
    incident, _events = collect_incident(
        bundle, cfg["slo"], cfg["policies"], FixedClock(bundle.end),
        reasoning=_AbstainingLLMAdapter(), autonomy_level="L2",
    )
    assert incident["status"] == "NEEDS_REVIEW"
    assert incident["attributed_cause"]["status"] == "NEEDS_REVIEW"
    assert incident["attributed_cause"]["ai_abstained"] is True
    assert incident["plan"] is None


def test_r4_seven_level_recovery_ladder_and_pluggable_safety_chain():
    assert RECOVERY_LADDER == (
        "retry with backoff",
        "refresh",
        "circuit-break",
        "fall back",
        "roll back",
        "quarantine",
        "escalate to a human",
    )

    plan_retry = propose(
        {"status": "ATTRIBUTED", "cause_type": "transient_upstream", "object_kind": "Service", "object_name": "fx-rates"},
        {"requires_approval": True, "approval_guards": []},
        {"routes": {"/v1/fx": 10}},
    )
    assert plan_retry["ladder_level"] == "retry with backoff"
    assert plan_retry["ladder_rank"] == 1
    assert plan_retry["recovery_ladder"] == list(RECOVERY_LADDER)

    plan_refresh = propose(
        {"status": "ATTRIBUTED", "cause_type": "stale_config_cache", "object_kind": "ConfigMap", "object_name": "rates-cache"},
        {"requires_approval": True, "approval_guards": []},
        {"routes": {"/v1/fx": 10}},
    )
    assert plan_refresh["ladder_level"] == "refresh"
    assert plan_refresh["ladder_rank"] == 2

    # Extensible Chain of Responsibility: a custom guard plugs in without editing existing guards
    class _FreezeWindowGuard:
        name = "maintenance_freeze"

        def evaluate(self, cause, policy, clock, *, remediation_mode, guards, reasons):
            return {
                "reason": "Change freeze window active.",
                "refusing_guard": self.name,
                "approval_guards": list(guards),
                "requires_approval": False,
            }

    from cha_bagan.adapters.driven.clock.clock import FixedClock
    chain = SafetyChain([_FreezeWindowGuard()])
    res = chain.evaluate({"status": "ATTRIBUTED", "change": {}}, {"human_recency_seconds": 1800, "emergency_pattern": "EMERGENCY-\\d+"}, FixedClock(BASE_START))
    assert res["refusing_guard"] == "maintenance_freeze"


def test_r12_verification_checks_original_violated_latency_and_merchant_slis():
    # Scenario N gray failure: edge availability is 100%, but latency p99 and merchant M-1007 were breached
    incident = {
        "attributed_cause": {"cause_type": "gray_failure", "fields": []},
        "plan": {"diff": []},
        "_target": {"fields": {}},
        "sli": {
            "latency": {"fired": True, "breaching_routes": ["/v1/payments/charge"]},
            "merchant": {"breaching_merchants": ["M-1007"]},
        },
        "impact": {"routes": {}},
    }
    post_bundle = FixtureBundle(
        provenance={"source_profile": "synthetic", "dataset_id": "rec", "sha256": "x", "seed": 1},
        start=BASE_START + timedelta(minutes=10),
        end=BASE_START + timedelta(minutes=12),
        requests=(
            RequestObservation(
                raw_id="R1", scoped_id="s:r:R1", timestamp=BASE_START + timedelta(minutes=10),
                route="/v1/payments/charge", service="payments-api", outcome="success",
                attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=900.0,
            ),
        ),
        records={"metric": [], "log": [], "trace": [], "change": []},
    )
    post_slo_still_slow = {
        "sli": {
            "objective": 0.999,
            "edge": {"availability": 1.0, "count": 100},
            "coverage_status": "AVAILABLE",
            "latency": {"fired": True, "breaching_routes": ["/v1/payments/charge"]},
            "merchant": {"breaching_merchants": ["M-1007"]},
        },
        "impact": {"eligible_routes": {"/v1/payments/charge": 100}, "routes": {}, "retry_attempts": 0, "load_amplification_factor": 1.0},
    }
    verdict = evaluate_verification_hold(incident, post_bundle, post_slo_still_slow, BASE_START + timedelta(minutes=6), hold_seconds=60)
    assert verdict["symptom_resolved"] is False
    assert verdict["verified"] is False


def test_r14_calibration_separates_attribution_precision_and_correct_abstention_rate():
    incidents = [
        {"incident_id": "I1", "review_status": "CONFIRMED", "attributed_cause": {"status": "ATTRIBUTED", "evidence": []}, "_evidence": {}},
        {"incident_id": "I2", "review_status": "CORRECTED", "attributed_cause": {"status": "ATTRIBUTED", "evidence": []}, "_evidence": {}},
        {"incident_id": "I3", "review_status": "CONFIRMED", "attributed_cause": {"status": "NEEDS_REVIEW", "evidence": []}, "_evidence": {}},
        {"incident_id": "I4", "review_status": "CONFIRMED", "attributed_cause": {"status": "NEEDS_REVIEW", "evidence": []}, "_evidence": {}},
        {"incident_id": "I5", "review_status": "CORRECTED", "attributed_cause": {"status": "NEEDS_REVIEW", "evidence": []}, "_evidence": {}},
    ]
    cal = compute_calibration_metrics(incidents, [])
    # Attributed precision only considers attributed incidents (1 confirmed / 2 reviewed = 0.5)
    assert cal["attribution_precision"] == pytest.approx(0.5)
    # Correct abstention rate considers reviewed abstentions (2 confirmed / 3 reviewed = 2/3)
    assert cal["correct_abstention_rate"] == pytest.approx(2 / 3)


def test_s11_services_reopen_and_resume_endpoints(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "apis.sqlite"
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        # 1. GET /services exposes edge and internal-only service registry
        svcs = client.get("/services")
        assert svcs.status_code == 200
        body = svcs.json()
        assert "payments-api" in body["edge_services"]
        assert "settlement-service" in body["internal_only_services"]

        # 2. POST /incidents/{id}/reopen moves RESOLVED -> ATTRIBUTING preserving original closure record
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"})
        client.post(f"/incidents/{iid}/actions", json={"idempotency_key": "r-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]})
        client.post(f"/incidents/{iid}/verification", json={"actor": "sre-alice"})
        client.post(f"/incidents/{iid}/closure", json={"actor": "sre-alice"})

        reopened = client.post(
            f"/incidents/{iid}/reopen",
            json={"actor": "sre-bob", "role": "sre-oncall", "rationale": "Error rate returned after traffic spike"},
        )
        assert reopened.status_code == 200
        assert reopened.json()["status"] == "ATTRIBUTING"
        assert reopened.json()["closure"]["actor"] == "sre-alice"
        hist = client.get(f"/history/{iid}").json()
        assert any(ev["event_type"] == "incident_reopened" for ev in hist)

        # 3. POST /incidents/{id}/resume releases operator takeover when kill switch is off
        inc_d = client.post("/scenarios/D/run", json={"source": "synthetic"}).json()
        iid_d = inc_d["incident_id"]
        client.post(f"/incidents/{iid_d}/takeover", json={"actor": "ic-bob", "role": "commander", "rationale": "Manual inspection"})
        resumed = client.post(
            f"/incidents/{iid_d}/resume",
            json={"actor": "ic-bob", "role": "commander", "rationale": "Handing back to L2"},
        )
        assert resumed.status_code == 200
        assert resumed.json()["taken_over"] is False
        assert resumed.json()["autonomy_level"] == "L2"
