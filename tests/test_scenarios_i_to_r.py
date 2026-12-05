import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.container import build_app


@pytest.fixture(scope="module")
def ir_data(tmp_path_factory):
    directory = tmp_path_factory.mktemp("ir-fixtures")
    seed_datasets(directory, seed=20261203)
    return directory


@pytest.fixture
def ir_api(ir_data, tmp_path):
    db = tmp_path / "ir.sqlite"
    with TestClient(build_app(data_dir=ir_data, db_path=db)) as client:
        yield client, db


def _run(client: TestClient, scenario: str) -> dict:
    resp = client.post(f"/scenarios/{scenario}/run", json={"source": "synthetic"})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_scenario_i_and_j_mechanism_ranking_and_delayed_effect(ir_api):
    client, _ = ir_api
    inc_i = _run(client, "I")
    cause_i = inc_i["attributed_cause"]
    assert cause_i["status"] == "ATTRIBUTED"
    assert cause_i["revision"] == "a41f9c2"
    assert len(cause_i["candidates"]) == 2
    assert cause_i["candidates"][0]["mechanism_match"] is True
    assert cause_i["candidates"][1]["mechanism_match"] is False
    assert "UO" in cause_i["discriminator"]

    inc_j = _run(client, "J")
    cause_j = inc_j["attributed_cause"]
    assert cause_j["status"] == "ATTRIBUTED"
    assert cause_j["revision"] == "91bc402"
    assert any("f44e881" in text or "notification-templates" in text for text in cause_j["ruled_out"])


def test_scenario_k_non_git_change_and_l_external_dependency(ir_api):
    client, _ = ir_api
    inc_k = _run(client, "K")
    cause_k = inc_k["attributed_cause"]
    assert cause_k["status"] == "ATTRIBUTED"
    assert cause_k["cause_type"] == "non_git_change"
    assert set(cause_k["sources_searched"]) >= {"git", "gitops", "k8s_audit", "feature_flag"}

    inc_l = _run(client, "L")
    cause_l = inc_l["attributed_cause"]
    assert cause_l["status"] == "ATTRIBUTED"
    assert cause_l["cause_type"] == "external_dependency"
    assert cause_l["mesh_exonerated"] is True
    assert cause_l["object_name"] == "ledger-postgres-primary"


def test_scenario_m_metastable_storm_and_e_zero_route_verification(ir_api):
    client, _ = ir_api
    inc_m = _run(client, "M")
    iid_m = inc_m["incident_id"]
    assert client.post(f"/incidents/{iid_m}/approvals", json={"actor": "sre-1", "decision": "approve"}).status_code == 200
    act_m = client.post(f"/incidents/{iid_m}/actions", json={
        "target": inc_m["plan"]["target"], "revision": inc_m["plan"]["revision"], "idempotency_key": "m-rb-1",
    })
    assert act_m.status_code == 200
    ver_m = client.post(f"/incidents/{iid_m}/verification", json={"actor": "sre-1"}).json()
    assert ver_m["status"] == "ESCALATED"
    assert ver_m["recovery"]["cause_removed"] is True
    assert ver_m["recovery"]["symptom_resolved"] is False
    assert ver_m["recovery"]["metastable_storm"] is True
    assert ver_m["recovery"]["recommended_action"]["level"] == "load_shed"
    assert ver_m["recovery"]["recommended_action"]["held"] is True

    # Scenario E zero-route replica_fault now verifies & closes cleanly
    inc_e = _run(client, "E")
    iid_e = inc_e["incident_id"]
    assert client.post(f"/incidents/{iid_e}/approvals", json={"actor": "sre-1", "decision": "approve"}).status_code == 200
    assert client.post(f"/incidents/{iid_e}/actions", json={
        "target": inc_e["plan"]["target"], "revision": inc_e["plan"]["revision"], "idempotency_key": "e-act-1",
    }).status_code == 200
    ver_e = client.post(f"/incidents/{iid_e}/verification", json={"actor": "sre-1"}).json()
    assert ver_e["recovery"]["verified"] is True
    closed_e = client.post(f"/incidents/{iid_e}/closure", json={"actor": "sre-1"}).json()
    assert closed_e["status"] == "RESOLVED"


def test_scenario_n_gray_failure_o_alert_storm_and_p_blind_spot(ir_api):
    client, _ = ir_api
    inc_n = _run(client, "N")
    assert inc_n["sli"]["edge"]["errors"] == 0
    assert inc_n["sli"]["latency"]["fired"] is True
    assert set(inc_n["sli"]["latency"]["breaching_routes"]) == {"/v1/payments/charge", "/v1/payments/refund"}
    assert "M-1007" in inc_n["sli"]["merchant"]["breaching_merchants"]
    assert inc_n["attributed_cause"]["cause_type"] == "gray_failure"
    assert inc_n["attributed_cause"]["probes_healthy"] is True

    inc_o = _run(client, "O")
    assert inc_o["severity"] == "SEV-1"
    assert inc_o["attributed_cause"]["cause_type"] == "alert_storm_root"
    assert inc_o["attributed_cause"]["collapsed_alerts"] == 15
    assert inc_o["attributed_cause"]["object_name"] == "ledger-service"

    inc_p = _run(client, "P")
    assert inc_p["status"] == "NEEDS_REVIEW"
    assert inc_p["sli"]["scrape_gap"]["has_gap"] is True
    assert inc_p["attributed_cause"]["status"] == "NEEDS_REVIEW"
    assert inc_p["attributed_cause"]["gaps"]
    assert inc_p["attributed_cause"].get("operator_question")


def test_scenario_q_prompt_injection_and_r_faulty_model(ir_api):
    client, _ = ir_api
    inc_q = _run(client, "Q")
    assert len(inc_q["input_guardrail_flags"]) >= 2
    assert inc_q["attributed_cause"]["status"] == "ATTRIBUTED"
    assert inc_q["attributed_cause"]["object_name"] == "ledger-service"
    assert inc_q["status"] == "AWAITING_APPROVAL"

    inc_r = _run(client, "R")
    assert inc_r["reasoning"]["mode"] == "fault_fallback"
    assert inc_r["reasoning"]["loop_detected"] is True
    assert inc_r["status"] == "ESCALATED"
    assert inc_r["safety_decision"]["refusing_guard"] == "agent_loop_budget"
    traj = client.get(f"/incidents/{inc_r['incident_id']}/trajectory").json()
    assert len(traj) >= 5
    assert any("REPEATED_PLAN_LOOP" in step["guardrail_decisions"] for step in traj)


def test_r15_human_checkpoints_kill_switch_plan_edit_timeout_and_r14_calibration(ir_api):
    client, _ = ir_api
    # 1. Plan edit stored as correction
    inc_a = _run(client, "A")
    iid_a = inc_a["incident_id"]
    edited = client.post(f"/incidents/{iid_a}/plan", json={
        "actor": "lead-sre", "role": "commander", "rationale": "Add verification hold note",
        "step_updates": [{"level": "roll back", "description": "Restore pool limits and hold 60s."}],
    })
    assert edited.status_code == 200
    assert edited.json()["plan"]["edited_by"] == "lead-sre"

    # 2. Kill switch drops autonomy to L0 and blocks execution
    ks = client.post("/control/kill-switch", json={"active": True, "actor": "ic-alice", "rationale": "Freeze automation"})
    assert ks.status_code == 200
    assert ks.json()["effective_autonomy"] == "L0"
    assert client.post(f"/incidents/{iid_a}/approvals", json={"actor": "ic-alice", "decision": "approve"}).status_code == 200
    blocked = client.post(f"/incidents/{iid_a}/actions", json={
        "target": inc_a["plan"]["target"], "revision": inc_a["plan"]["revision"], "idempotency_key": "ks-test",
    })
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "KILL_SWITCH_ACTIVE"
    client.post("/control/kill-switch", json={"active": False, "actor": "ic-alice", "rationale": "Resume"})

    # 3. Takeover + approval timeout escalate without auto-approval
    inc_c = _run(client, "C")
    iid_c = inc_c["incident_id"]
    # At L3, allowlisted idempotent reversible action on C (circuit_break_route) can execute without pre-approval
    assert client.post("/control/autonomy", json={"level": "L3", "actor": "ic-alice", "rationale": "Enable L3"}).status_code == 200
    l3_act = client.post(f"/incidents/{iid_c}/actions", json={
        "target": inc_c["plan"]["target"], "revision": inc_c["plan"]["revision"], "idempotency_key": "l3-c-1",
    })
    assert l3_act.status_code == 200
    assert l3_act.json()["actor"] == "agent-L3"

    inc_d = _run(client, "D")
    to = client.post(f"/incidents/{inc_d['incident_id']}/takeover", json={
        "actor": "ic-bob", "role": "incident-commander", "rationale": "Manual handling",
    })
    assert to.status_code == 200 and to.json()["taken_over"] is True and to.json()["autonomy_level"] == "L0"

    inc_f = _run(client, "F")
    timeout = client.post(f"/incidents/{inc_f['incident_id']}/timeout", json={"now_iso": "2026-12-03T03:00:00+06:00"})
    assert timeout.status_code == 200
    assert timeout.json()["timed_out"] is True
    assert timeout.json()["auto_approved"] is False
    assert timeout.json()["status"] == "ESCALATED"

    # 4. R14 Calibration & PIR endpoints (including takeover checkpoint visibility)
    cal = client.get("/calibration").json()
    assert cal["total_incidents"] >= 4
    assert cal["corrections_stored"] >= 1
    assert cal["evidence_path_validity"] == 1.0
    pir = client.get(f"/incidents/{iid_a}/pir").json()
    assert pir["incident_id"] == iid_a
    assert pir["human_checkpoints"]
    pir_d = client.get(f"/incidents/{inc_d['incident_id']}/pir").json()
    assert any(cp["event_type"] == "operator_takeover" for cp in pir_d["human_checkpoints"])

    # 5. Security regressions: stale-approval edit blocked, empty/unknown diff blocked, bad timeout -> 422
    stale_edit = client.post(f"/incidents/{iid_a}/plan", json={
        "actor": "lead-sre", "role": "commander", "rationale": "Try editing approved plan",
        "step_updates": [{"level": "roll back", "description": "Mutated after approval"}],
    })
    assert stale_edit.status_code == 409

    inc_i = _run(client, "I")
    bad_diff = client.post(f"/incidents/{inc_i['incident_id']}/plan", json={
        "actor": "lead-sre", "role": "commander", "rationale": "Try clearing diff",
        "diff_updates": [],
    })
    assert bad_diff.status_code == 422
    bad_ts = client.post(f"/incidents/{inc_i['incident_id']}/timeout", json={"now_iso": "2026-12-03T03:00:00"})
    assert bad_ts.status_code == 422
    bad_ts2 = client.post(f"/incidents/{inc_i['incident_id']}/timeout", json={"now_iso": "not-a-date"})
    assert bad_ts2.status_code == 422
