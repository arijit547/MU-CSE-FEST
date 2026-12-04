"""Regression tests reproducing Phase 4 audit bugs (#8, #9, #11, #13) before fixing them."""

from pathlib import Path

from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.container import build_app, build_service
from cha_bagan.domain import ports as domain_ports
from cha_bagan.domain.services.self_observability import PlatformTelemetryMonitor


def test_bug8_live_telemetry_wired_in_runtime_and_valid_otel_collector_tag(tmp_path: Path, monkeypatch):
    # 1. Observability compose must not pin nonexistent 0.115.0 tag
    obs_compose = (Path(__file__).resolve().parents[1] / "infra" / "docker-compose.observability.yml").read_text(encoding="utf-8")
    assert "otel/opentelemetry-collector-contrib:0.115.0" not in obs_compose
    assert "otel/opentelemetry-collector-contrib:0.116.0" in obs_compose

    # 2. Live telemetry correlator must be wired into runtime container/service when CHA_BAGAN_TELEMETRY_MODE=live
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    monkeypatch.setenv("CHA_BAGAN_TELEMETRY_MODE", "live")
    service, _store, _fixtures = build_service(data_dir=data_dir, db_path=tmp_path / "live.sqlite")
    assert service.live_telemetry is not None
    assert hasattr(service, "query_live_telemetry")


def test_bug9_single_failed_span_does_not_fire_72h_tier_and_s14b_alerts_wired(tmp_path: Path):
    # 1. A single failed span must NOT fire the 72h burn tier (or any tier without coverage/min samples)
    monitor = PlatformTelemetryMonitor()
    monitor.record_heartbeat(1000.0)
    monitor.record_scrape(1000.0)
    monitor.record_stage_span("pipeline", 50.0, ok=False, timestamp_epoch=1000.0)
    report = monitor.evaluate_platform_slo(1005.0, objective=0.99)
    tier4 = next(t for t in report["burn_tiers"] if t["name"] == "Tier 4")
    assert tier4["fired"] is False
    assert report["alerts"]["platform_slo_burn_high"]["firing"] is False

    # 2. Required §14B alerts: worker_stalled_or_queue_aged and controller_reverted_action must exist and fire
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "alerts.sqlite"
    service, _store, _fixtures = build_service(data_dir=data_dir, db_path=db_path)
    outbox = OutboxStore(db_path)
    # Enqueue an aged pending job (> 60s old)
    outbox.enqueue("INC-STALL", "key-stall", {"target": "DestinationRule/a"}, now=100.0)
    obs = service.platform_observability()
    assert "worker_stalled_or_queue_aged" in obs["alerts"]
    assert "controller_reverted_action" in obs["alerts"]
    assert obs["alerts"]["worker_stalled_or_queue_aged"]["firing"] is True

    # Record controller revert and confirm alert fires
    service.monitor.record_controller_revert(
        "DestinationRule/payments/ledger-service", "Argo CD reverted out-of-band patch", timestamp_epoch=1000.0,
    )
    obs2 = service.platform_observability()
    assert obs2["alerts"]["controller_reverted_action"]["firing"] is True


def test_bug11_correction_alters_subsequent_decision_and_trajectory_tracks_full_lifecycle(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "learning.sqlite"
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        # 1. Run Scenario A to RESOLVED and verify trajectory includes execution, verification, and closure
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"}).status_code == 200
        assert client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": "traj-key-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]},
        ).status_code == 200
        assert client.post(f"/incidents/{iid}/verification", json={"actor": "sre-alice"}).status_code == 200
        assert client.post(f"/incidents/{iid}/closure", json={"actor": "sre-alice"}).status_code == 200

        traj = client.get(f"/incidents/{iid}/trajectory").json()
        roles = [step["role"] for step in traj]
        assert "execution" in roles
        assert "verification" in roles
        assert "closure" in roles

        # 2. Record a human correction on Scenario A, then replay into a fresh incident stream:
        #    the subsequent incident MUST apply the correction so its attributed cause and plan actually change!
        corr = client.post(
            f"/incidents/{iid}/attribution",
            json={
                "actor": "platform-bob",
                "decision": "correct",
                "rationale": "Canonical mesh pool owner is ledger-v2-pool",
                "object_kind": "DestinationRule",
                "object_name": "ledger-v2-pool",
            },
        )
        assert corr.status_code == 200

    # Use a fresh incident id (clear incidents_view while keeping operator_corrections) and replay A
    import sqlite3
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM incidents_view")
        conn.commit()

    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client2:
        inc2 = client2.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        assert inc2["attributed_cause"]["object_name"] == "ledger-v2-pool"
        assert "ledger-v2-pool" in inc2["plan"]["target"]
        assert inc2["reasoning"]["applied_corrections"] >= 1
        hist2 = client2.get(f"/history/{inc2['incident_id']}").json()
        assert any(ev["event_type"] == "correction_reused" for ev in hist2)


def test_bug13_all_ten_s19_ports_and_pure_event_sourcing_projector(tmp_path: Path):
    # 1. All 10 §19 mandatory domain ports must exist in cha_bagan.domain.ports
    required_ports = {
        "IncidentCommand",
        "MetricsQuery",
        "LogQuery",
        "TraceQuery",
        "ChangeEvent",
        "Remediation",
        "Reasoning",
        "Notification",
        "AuditStore",
        "Clock",
    }
    for name in required_ports:
        assert hasattr(domain_ports, name), f"Missing §19 mandatory port: {name}"

    # 2. Pure event projector must rebuild exact status/review/closure from incident_events alone
    from cha_bagan.domain.services.projector import replay_incident_stream

    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "proj.sqlite"
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        client.post(f"/incidents/{iid}/attribution", json={"actor": "sre-alice", "decision": "confirm", "rationale": "Confirmed"})
        client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"})
        client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": "proj-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]},
        )
        client.post(f"/incidents/{iid}/verification", json={"actor": "sre-alice"})
        closed = client.post(f"/incidents/{iid}/closure", json={"actor": "sre-alice"}).json()
        events = client.get(f"/history/{iid}").json()

    rebuilt = replay_incident_stream(events)
    assert rebuilt["status"] == closed["status"] == "RESOLVED"
    assert rebuilt["review_status"] == closed["review_status"] == "CONFIRMED"
    assert rebuilt["recovery_verified"] is True
    assert rebuilt["closed_by"] == "sre-alice"
    assert rebuilt["event_count"] == len(events)


def test_ecc_review_hardening_live_query_injection_reset_partial_correction_and_l3_git_pr(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "hardened.sqlite"
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        # 1. PromQL/LogQL/TraceQL injection in /telemetry/live must be rejected with 422
        bad = client.get('/telemetry/live?service=x"})+or+({__name__=~".%2B&start=0&end=60')
        assert bad.status_code == 422
        bad_win = client.get("/telemetry/live?service=payments-api&start=100&end=50")
        assert bad_win.status_code == 422

        # 2. Correcting NEEDS_REVIEW (Scenario P) without object_kind must NOT raise 500 KeyError
        inc_p = client.post("/scenarios/P/run", json={"source": "synthetic"}).json()
        assert inc_p["status"] == "NEEDS_REVIEW"
        corr_p = client.post(
            f"/incidents/{inc_p['incident_id']}/attribution",
            json={
                "actor": "sre-alice",
                "decision": "correct",
                "rationale": "Operator manually identified target after blind spot",
                "object_name": "payments-api-pool",
            },
        )
        assert corr_p.status_code == 200
        assert "payments-api-pool" in corr_p.json()["plan"]["target"]

        # 3. Reset clears outbox_jobs & action_receipts so re-running an incident never wedges
        inc_a = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc_a["incident_id"]
        assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"}).status_code == 200
        assert client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": f"rollback-{iid}", "target": inc_a["plan"]["target"], "revision": inc_a["plan"]["revision"]},
        ).status_code == 200
        outbox = OutboxStore(db_path)
        assert len(outbox.list_jobs()) == 1

    _service, store, _fixtures = build_service(data_dir=data_dir, db_path=db_path)
    store.reset()
    assert OutboxStore(db_path).list_jobs() == []

    # 4. In git_pr mode, Scenario G sets requires_git_pr=True and blocks L3 auto-execution
    from cha_bagan.domain.services.agent_controls import can_auto_execute
    svc_g, _st_g, _fx_g = build_service(
        data_dir=data_dir, db_path=tmp_path / "g-l3.sqlite", remediation_adapter="git_pr",
    )
    inc_g = svc_g.run_scenario("G")
    assert inc_g["plan"]["requires_git_pr"] is True
    allowed, _reason = can_auto_execute("L3", False, {**inc_g["plan"], "action_type": "circuit_break_route"}, inc_g["safety_decision"])
    assert allowed is False

