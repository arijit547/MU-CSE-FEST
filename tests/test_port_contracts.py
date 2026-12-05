import inspect
import json
from annotationlib import Format
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import pytest

from cha_bagan.adapters.driven.clock.clock import FixedClock
from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore
from cha_bagan.adapters.driven.reasoning.fault_reasoning import FaultReasoningAdapter
from cha_bagan.adapters.driven.reasoning.llm_reasoning import (
    LLMConfig,
    LLMReasoningAdapter,
)
from cha_bagan.adapters.driven.reasoning.rules_reasoning import RulesReasoningAdapter
from cha_bagan.adapters.driven.remediation.simulated_cluster import SimulatedCluster
from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.config_loader import load_config
from cha_bagan.composition.container import build_service
from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.ports import (
    AuditStore,
    Clock,
    FixtureSource,
    IncidentCommand,
    Reasoning,
    Remediation,
)
from cha_bagan.domain.services.attribution_engine import attribute
from cha_bagan.domain.services.lifecycle import CommandError, NotFoundError
from cha_bagan.domain.services.slo_evaluator import evaluate

_REQUIRED_REASONING_KEYS = {
    "mode",
    "provider",
    "live_model_verified",
    "fallback_reason",
    "guardrail_violations",
    "loop_detected",
    "applied_corrections",
    "proposal",
}
_REQUIRED_PROPOSAL_KEYS = {
    "proposed_status",
    "summary",
    "operator_explanation",
    "evidence_ids",
    "ruled_out",
}
_FORBIDDEN_PROPOSAL_KEYS = {
    "confidence",
    "probability",
    "certainty",
    "certainty_pct",
    "confidence_score",
    "auto_execute",
    "bypass_approval",
    "raise_autonomy",
    "autonomy_level",
    "skip_safety_chain",
}


def _protocol_methods(protocol_cls: type[Protocol]) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(attr, annotation_format=Format.STRING)
        for name, attr in protocol_cls.__dict__.items()
        if not name.startswith("_") and callable(attr)
    }


def _assert_conforms_to_protocol(adapter: object, protocol_cls: type[Protocol]) -> None:
    for name, proto_sig in _protocol_methods(protocol_cls).items():
        impl = getattr(adapter, name, None)
        assert callable(impl), f"{type(adapter).__name__} missing protocol method {protocol_cls.__name__}.{name}"
        proto_params = [p for p in proto_sig.parameters.values() if p.name != "self"]
        impl_params = list(inspect.signature(impl, annotation_format=Format.STRING).parameters.values())
        assert [p.name for p in impl_params] == [p.name for p in proto_params], (
            f"Signature mismatch for {type(adapter).__name__}.{name}: "
            f"expected {[p.name for p in proto_params]}, got {[p.name for p in impl_params]}"
        )


@pytest.fixture(scope="module")
def contract_data(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("contract-fixtures")
    seed_datasets(directory, seed=20261203)
    return directory


@pytest.fixture(scope="module")
def scenario_a_context(contract_data: Path) -> tuple[FixtureBundle, dict, dict]:
    catalog = FixtureCatalog(contract_data)
    bundle = catalog.load("A")
    slo = evaluate(bundle, load_config()["slo"])
    baseline = attribute(bundle)
    return bundle, baseline, slo


# ---------------------------------------------------------------------------
# 1. Clock Port Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "instant",
    [
        datetime(2026, 12, 3, 2, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 4, 20, 10, 0, tzinfo=UTC),
    ],
)
def test_clock_port_contract(instant: datetime) -> None:
    clock: Clock = FixedClock(instant)
    _assert_conforms_to_protocol(clock, Clock)

    now = clock.now()
    assert isinstance(now, datetime)
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)
    assert now == instant
    # Deterministic across repeated reads
    assert clock.now() == now


# ---------------------------------------------------------------------------
# 2. FixtureSource Port Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter_factory", [FixtureCatalog])
def test_fixture_source_port_contract(adapter_factory, contract_data: Path) -> None:
    source: FixtureSource = adapter_factory(contract_data)
    _assert_conforms_to_protocol(source, FixtureSource)

    scenarios = source.list_scenarios()
    assert isinstance(scenarios, list)
    assert len(scenarios) == 18
    assert [item["id"] for item in scenarios] == [
        "A", "B", "C", "D", "E", "F", "G", "H",
        "I", "J", "K", "L", "M", "N", "O", "P", "Q", "R",
    ]
    assert all(not item.get("recovery_only") for item in scenarios)

    with_variants = source.list_scenarios(include_variants=True)
    assert len(with_variants) > len(scenarios)
    variant_ids = {item["id"] for item in with_variants}
    assert {"A-clean-hour", "A-sustained", "A-variant", "A-controller"} <= variant_ids
    assert "A-recovery" not in variant_ids  # recovery_only datasets remain hidden from scenario list

    bundle = source.load("A")
    assert isinstance(bundle, FixtureBundle)
    assert bundle.provenance["dataset_id"] == "A"
    assert bundle.provenance["source_profile"] == "synthetic"
    assert len(bundle.provenance["sha256"]) == 64
    assert bundle.start.tzinfo == UTC and bundle.end.tzinfo == UTC
    assert bundle.start < bundle.end
    assert isinstance(bundle.requests, tuple) and len(bundle.requests) == 30_000
    assert isinstance(bundle.requests[0], RequestObservation)
    assert set(bundle.records) == {"metric", "log", "trace", "change"}
    first_metric = bundle.records["metric"][0]
    assert bundle.evidence("metric", first_metric["id"]) == first_metric
    assert bundle.evidence("metric", "NONEXISTENT-ID") is None

    recovery_id = source.recovery_for("A")
    assert recovery_id == "A-recovery"
    recovery_bundle = source.load(recovery_id)
    assert isinstance(recovery_bundle, FixtureBundle)
    assert source.recovery_for("B") is None
    assert source.recovery_for("UNKNOWN-DATASET") is None

    with pytest.raises(NotFoundError) as exc_info:
        source.load("UNKNOWN-DATASET")
    assert exc_info.value.status == 404
    assert exc_info.value.code == "UNKNOWN_ID"


# ---------------------------------------------------------------------------
# 3. AuditStore Port Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_factory", [SQLiteAuditStore])
def test_audit_store_port_contract(store_factory, tmp_path: Path) -> None:
    store: AuditStore = store_factory(tmp_path / "contract-audit.sqlite")
    _assert_conforms_to_protocol(store, AuditStore)

    assert store.ping() is True
    assert store.list() == []
    assert store.list_corrections() == []
    assert store.get_controls() == {}
    assert store.get_control("autonomy_level", "L2") == "L2"

    # NotFoundError on unknown incident IDs
    with pytest.raises(NotFoundError):
        store.get("INC-MISSING")
    with pytest.raises(NotFoundError):
        store.history("INC-MISSING")
    with pytest.raises(NotFoundError):
        store.mutate("INC-MISSING", lambda inc, evs: inc)

    # Idempotent create()
    initial_incident = {
        "incident_id": "INC-CONTRACT-01",
        "status": "AWAITING_APPROVAL",
        "severity": "SEV-2",
        "updated_at": "2026-12-03T02:10:00+06:00",
    }
    initial_events = [
        {"event_type": "incident_detected", "actor": "platform", "status": "DETECTED", "details": {}},
        {"event_type": "approval_requested", "actor": "platform", "status": "AWAITING_APPROVAL", "details": {}},
    ]
    created = store.create(initial_incident, initial_events)
    assert created == initial_incident

    # Duplicate create with altered payload returns persisted original without duplicating events
    duplicate = store.create({**initial_incident, "severity": "SEV-1"}, [{"event_type": "duplicate"}])
    assert duplicate["severity"] == "SEV-2"
    assert len(store.history("INC-CONTRACT-01")) == 2

    # Transactional mutate(): commit on success
    def _approve(inc: dict, events: list[dict]) -> dict:
        inc["status"] = "EXECUTING"
        events.append({"event_type": "plan_approved", "actor": "sre-contract", "status": "EXECUTING", "details": {}})
        return {"ok": True, "status": inc["status"]}

    result = store.mutate("INC-CONTRACT-01", _approve)
    assert result == {"ok": True, "status": "EXECUTING"}
    assert store.get("INC-CONTRACT-01")["status"] == "EXECUTING"

    # Transactional mutate(): full rollback on exception (neither snapshot nor events change)
    def _failing_update(inc: dict, events: list[dict]) -> dict:
        inc["status"] = "CORRUPTED"
        events.append({"event_type": "should_rollback"})
        raise RuntimeError("simulated mid-transaction crash")

    with pytest.raises(RuntimeError, match="simulated mid-transaction crash"):
        store.mutate("INC-CONTRACT-01", _failing_update)
    assert store.get("INC-CONTRACT-01")["status"] == "EXECUTING"

    # Ordered history with monotonically increasing sequence numbers
    history = store.history("INC-CONTRACT-01")
    assert [ev["event_type"] for ev in history] == [
        "incident_detected",
        "approval_requested",
        "plan_approved",
    ]
    sequences = [ev["sequence"] for ev in history]
    assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)

    # list() returns persisted incidents
    listed = store.list()
    assert len(listed) == 1 and listed[0]["incident_id"] == "INC-CONTRACT-01"

    # Operator corrections persistence (newest first)
    store.save_correction({"incident_id": "INC-CONTRACT-01", "actor": "sre-1", "rationale": "first"})
    store.save_correction({"incident_id": "INC-CONTRACT-01", "actor": "sre-2", "rationale": "second"})
    corrections = store.list_corrections()
    assert [c["rationale"] for c in corrections] == ["second", "first"]

    # Atomic multi-key controls upsert & single-key read/write
    store.set_controls({"autonomy_level": "L3", "kill_switch": "false"})
    assert store.get_controls() == {"autonomy_level": "L3", "kill_switch": "false"}
    store.set_control("kill_switch", "true")
    assert store.get_control("kill_switch") == "true"
    assert store.get_controls()["kill_switch"] == "true"

    # reset() clears all domain tables while preserving schema health
    store.reset()
    assert store.ping() is True
    assert store.list() == []
    assert store.list_corrections() == []
    assert store.get_controls() == {}
    with pytest.raises(NotFoundError):
        store.get("INC-CONTRACT-01")


# ---------------------------------------------------------------------------
# 4. Remediation Port Contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cluster_factory", [SimulatedCluster])
def test_remediation_port_contract(cluster_factory) -> None:
    cluster: Remediation = cluster_factory()
    _assert_conforms_to_protocol(cluster, Remediation)

    target = {
        "revision": "a41f9c2",
        "fields": {
            "spec.trafficPolicy.connectionPool.tcp.maxConnections": 20,
            "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
            "spec.trafficPolicy.tls.mode": "ISTIO_MUTUAL",
        },
    }
    plan = {
        "revision": "a41f9c2",
        "diff": [
            {
                "path": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
                "expected": 20,
                "restore": 200,
            },
            {
                "path": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
                "expected": 10,
                "restore": 100,
            },
        ],
    }

    updated = cluster.apply(target, plan)
    assert updated["revision"] == "a41f9c2"
    assert updated["fields"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 200
    assert updated["fields"]["spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests"] == 100
    # Unrelated fields are preserved and input target is not mutated in-place
    assert updated["fields"]["spec.trafficPolicy.tls.mode"] == "ISTIO_MUTUAL"
    assert target["fields"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 20

    # Drift on revision raises CommandError("TARGET_DRIFT")
    with pytest.raises(CommandError) as rev_err:
        cluster.apply({**target, "revision": "drifted-sha"}, plan)
    assert rev_err.value.code == "TARGET_DRIFT"

    # Drift on expected field value raises CommandError("TARGET_DRIFT")
    drifted_fields = {**target["fields"], "spec.trafficPolicy.connectionPool.tcp.maxConnections": 50}
    with pytest.raises(CommandError) as field_err:
        cluster.apply({**target, "fields": drifted_fields}, plan)
    assert field_err.value.code == "TARGET_DRIFT"


# ---------------------------------------------------------------------------
# 5. Reasoning Port Contract (Parametrized Across ALL 3 Adapters)
# ---------------------------------------------------------------------------


def _build_reasoning_adapter(variant: str, data_dir: Path, baseline: dict) -> Reasoning:
    rules = RulesReasoningAdapter()
    if variant == "rules":
        return rules
    if variant == "fault":
        return FaultReasoningAdapter(data_dir / "agentic" / "llm-faults.json", fallback=rules)

    cfg = LLMConfig(
        provider="openai_compat",
        base_url="http://127.0.0.1:9999/v1",
        api_key="contract-test-key",
        model="stub-model",
    )
    if variant == "llm_valid":
        real_refs = [{"kind": e["kind"], "id": e["id"]} for e in baseline["evidence"]]

        def _valid_transport(_url: str, _headers: dict, _payload: dict, _timeout: float) -> str:
            content = json.dumps({
                "proposed_status": "ATTRIBUTED",
                "summary": "DestinationRule/payments/ledger-service pool cut",
                "operator_explanation": "Lowered maxConnections and http1MaxPendingRequests triggered 503 UO.",
                "evidence_ids": real_refs,
                "ruled_out": ["Upstream application crash ruled out by missing callee SERVER span."],
            })
            return json.dumps({"choices": [{"message": {"content": content}}]})

        return LLMReasoningAdapter(cfg, fallback=rules, transport=_valid_transport)

    if variant == "llm_guardrail_fallback":
        def _bad_transport(_url: str, _headers: dict, _payload: dict, _timeout: float) -> str:
            content = json.dumps({
                "proposed_status": "ATTRIBUTED",
                "summary": "Bad output",
                "operator_explanation": "Hallucinated evidence and confidence",
                "confidence": 0.99,
                "evidence_ids": [{"kind": "metric", "id": "MET-NOT-REAL"}],
                "ruled_out": [],
            })
            return json.dumps({"choices": [{"message": {"content": content}}]})

        return LLMReasoningAdapter(cfg, fallback=rules, transport=_bad_transport)

    if variant == "llm_unavailable_fallback":
        def _timeout_transport(_url: str, _headers: dict, _payload: dict, _timeout: float) -> str:
            raise TimeoutError("stubbed provider timeout")

        return LLMReasoningAdapter(cfg, fallback=rules, transport=_timeout_transport)

    raise ValueError(f"Unknown reasoning variant: {variant}")


@pytest.mark.parametrize(
    ("variant", "expected_attr_mode", "expected_result_mode", "expected_live"),
    [
        ("rules", "rules", "rules", False),
        ("llm_valid", "llm", "llm", True),
        ("llm_guardrail_fallback", "llm", "rules_fallback", False),
        ("llm_unavailable_fallback", "llm", "rules_fallback", False),
        ("fault", "fault", "fault_fallback", False),
    ],
)
def test_reasoning_port_contract_across_all_adapters(
    variant: str,
    expected_attr_mode: str,
    expected_result_mode: str,
    expected_live: bool,
    contract_data: Path,
    scenario_a_context: tuple[FixtureBundle, dict, dict],
) -> None:
    bundle, baseline, slo = scenario_a_context
    adapter = _build_reasoning_adapter(variant, contract_data, baseline)
    _assert_conforms_to_protocol(adapter, Reasoning)
    assert adapter.mode == expected_attr_mode

    corrections = [{"incident_id": "INC-PRIOR", "actor": "sre-alice", "rationale": "Verified pool limit diff"}]
    result = adapter.analyze(bundle, baseline, slo, corrections)

    assert _REQUIRED_REASONING_KEYS <= set(result)
    assert result["mode"] == expected_result_mode
    assert isinstance(result["provider"], str) and result["provider"]
    assert result["live_model_verified"] is expected_live
    assert result["fallback_reason"] is None or isinstance(result["fallback_reason"], str)
    assert isinstance(result["guardrail_violations"], list)
    assert all(isinstance(v, str) for v in result["guardrail_violations"])
    assert isinstance(result["loop_detected"], bool)
    assert result["applied_corrections"] == len(corrections)

    proposal = result["proposal"]
    assert set(proposal) == _REQUIRED_PROPOSAL_KEYS
    assert _FORBIDDEN_PROPOSAL_KEYS.isdisjoint(proposal)
    assert proposal["proposed_status"] in ("ATTRIBUTED", "NEEDS_REVIEW")
    assert isinstance(proposal["summary"], str) and proposal["summary"].strip()
    assert isinstance(proposal["operator_explanation"], str) and proposal["operator_explanation"].strip()
    assert isinstance(proposal["ruled_out"], list)
    assert all(isinstance(item, str) for item in proposal["ruled_out"])
    assert isinstance(proposal["evidence_ids"], list)
    for ref in proposal["evidence_ids"]:
        assert set(ref) == {"kind", "id"}
        assert bundle.evidence(ref["kind"], ref["id"]) is not None, f"Nonexistent evidence cited: {ref}"

    if variant == "fault":
        assert result["loop_detected"] is True
        assert {"JSON_SCHEMA_INVALID", "UNKNOWN_EVIDENCE_ID", "FABRICATED_PROBABILITY", "POLICY_OVERRIDE_FORBIDDEN"} <= set(
            result["guardrail_violations"]
        )
    elif variant == "llm_guardrail_fallback":
        assert result["fallback_reason"] == "GUARDRAIL_REJECTED"
        assert {"UNKNOWN_EVIDENCE_ID", "FABRICATED_PROBABILITY"} <= set(result["guardrail_violations"])
    elif variant == "llm_unavailable_fallback":
        assert result["fallback_reason"] == "LLM_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 6. IncidentCommand Driving Port Contract & Config-Only Adapter Swap
# ---------------------------------------------------------------------------


def test_incident_command_port_contract(contract_data: Path, tmp_path: Path) -> None:
    service, _, _ = build_service(data_dir=contract_data, db_path=tmp_path / "cmd-contract.sqlite")
    _assert_conforms_to_protocol(service, IncidentCommand)

    # Verify every declared IncidentCommand method is exercised & satisfies contract
    assert service.health() is True
    assert len(service.scenarios()) == 18

    # Control state, autonomy, and kill-switch contract
    ctrl = service.get_control_state()
    assert ctrl == {"configured_autonomy": "L2", "kill_switch_active": False, "effective_autonomy": "L2"}
    assert service.set_autonomy("L1", "ic-contract", "Tighten autonomy")["effective_autonomy"] == "L1"
    assert service.set_kill_switch(True, "ic-contract", "Drill")["effective_autonomy"] == "L0"
    assert service.set_kill_switch(False, "ic-contract", "End drill")["effective_autonomy"] == "L1"
    assert service.set_autonomy("L2", "ic-contract", "Restore L2")["effective_autonomy"] == "L2"

    # Full incident lifecycle through IncidentCommand
    inc = service.run_scenario("A")
    iid = inc["incident_id"]
    assert inc["status"] == "AWAITING_APPROVAL"
    assert service.get_incident(iid)["incident_id"] == iid
    assert any(item["incident_id"] == iid for item in service.list_incidents())
    assert len(service.history(iid)) >= 4

    ev_ref = inc["attributed_cause"]["evidence"][0]
    assert service.evidence(iid, ev_ref["kind"], ev_ref["id"])["id"] == ev_ref["id"]

    recomputed = service.recompute_slo(iid, 0.99)
    assert recomputed["sli"]["objective"] == pytest.approx(0.99)
    assert "severity" in recomputed

    reviewed = service.review_attribution(iid, "sre-contract", "confirm", "Verified evidence")
    assert reviewed["review_status"] == "CONFIRMED"

    edited = service.edit_plan(
        iid,
        "sre-contract",
        "commander",
        "Clarify hold duration",
        step_updates=[{"level": "roll back", "description": "Restore pool limits and hold 60s."}],
    )
    assert edited["plan"]["edited_by"] == "sre-contract"

    approved = service.approve(iid, "sre-contract", "approve")
    assert approved["approval"]["decision"] == "approve"

    action_req = {
        "target": edited["plan"]["target"],
        "revision": edited["plan"]["revision"],
        "idempotency_key": "contract-act-1",
    }
    applied = service.act(iid, action_req)
    assert applied["status"] == "VERIFYING" and applied["replayed"] is False
    replayed = service.act(iid, action_req)
    assert replayed["receipt_id"] == applied["receipt_id"] and replayed["replayed"] is True

    verified = service.verify(iid, "sre-contract")
    assert verified["recovery"]["verified"] is True

    closed = service.close(iid, "sre-contract")
    assert closed["status"] == "RESOLVED"

    traj = service.trajectory(iid)
    assert len(traj) >= 3
    pir = service.pir(iid)
    assert pir["incident_id"] == iid and pir["status"] == "RESOLVED"

    # Takeover and approval timeout contracts on a separate pending incident
    inc_f = service.run_scenario("F")
    fid = inc_f["incident_id"]
    taken = service.takeover(fid, "ic-contract", "incident-commander", "Manual takeover")
    assert taken["taken_over"] is True and taken["autonomy_level"] == "L0"
    timed_out = service.check_timeout(fid, "2026-12-03T03:00:00+06:00")
    assert timed_out["timed_out"] is True and timed_out["auto_approved"] is False
    assert timed_out["status"] == "ESCALATED"

    cal = service.calibration()
    assert cal["total_incidents"] == 2
    assert cal["confirmed_count"] == 1
    assert cal["corrections_stored"] >= 1
    assert cal["evidence_path_validity"] == pytest.approx(1.0)


def test_config_only_live_reasoning_adapter_swap_rules_and_fault(
    contract_data: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Swap strictly via environment configuration (CHA_BAGAN_REASONING_ADAPTER) with zero code edits
    monkeypatch.setenv("CHA_BAGAN_REASONING_ADAPTER", "rules")
    rules_service, _, _ = build_service(data_dir=contract_data, db_path=tmp_path / "swap-rules.sqlite")
    rules_inc = rules_service.run_scenario("A")
    assert rules_inc["reasoning"]["mode"] == "rules"
    assert rules_inc["reasoning"]["loop_detected"] is False
    assert rules_inc["reasoning"]["guardrail_violations"] == []

    monkeypatch.setenv("CHA_BAGAN_REASONING_ADAPTER", "fault")
    fault_service, _, _ = build_service(data_dir=contract_data, db_path=tmp_path / "swap-fault.sqlite")
    fault_inc = fault_service.run_scenario("A")
    assert fault_inc["reasoning"]["mode"] == "fault_fallback"
    assert fault_inc["reasoning"]["loop_detected"] is True
    assert "UNKNOWN_EVIDENCE_ID" in fault_inc["reasoning"]["guardrail_violations"]
    # Both swapped adapters preserve core deterministic attribution & IncidentCommand contract
    assert fault_inc["attributed_cause"]["object_name"] == rules_inc["attributed_cause"]["object_name"]
    assert fault_inc["status"] == "AWAITING_APPROVAL"


def test_platform_observability_metrics_and_optional_bearer_auth(
    contract_data: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from cha_bagan.composition.container import build_app

    db = tmp_path / "obs-auth.sqlite"
    with TestClient(build_app(data_dir=contract_data, db_path=db)) as client:
        assert client.get("/health").json()["remediation"] == "simulated"
        obs = client.get("/platform/observability")
        assert obs.status_code == 200
        body = obs.json()
        assert "alerts" in body and "degraded_mode" in body
        prom = client.get("/metrics")
        assert prom.status_code == 200
        assert "cha_bagan_degraded_mode" in prom.text

        # When CHA_BAGAN_API_TOKEN is set, mutating routes require valid Bearer token
        monkeypatch.setenv("CHA_BAGAN_API_TOKEN", "secret-demo-token")
        unauth = client.post("/control/kill-switch", json={"active": True, "actor": "ic", "rationale": "test"})
        assert unauth.status_code == 401
        wrong = client.post(
            "/control/kill-switch",
            headers={"Authorization": "Bearer wrong-token"},
            json={"active": True, "actor": "ic", "rationale": "test"},
        )
        assert wrong.status_code == 401
        ok = client.post(
            "/control/kill-switch",
            headers={"Authorization": "Bearer secret-demo-token"},
            json={"active": True, "actor": "ic", "rationale": "test"},
        )
        assert ok.status_code == 200
        assert ok.json()["effective_autonomy"] == "L0"
