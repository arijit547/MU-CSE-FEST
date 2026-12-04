"""Regression tests reproducing Phase 2 audit bugs (Bugs #1 & #7) before fixing them."""

from pathlib import Path

from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore
from cha_bagan.adapters.driven.remediation.git_pr_remediation import (
    STATE_DIR_NAME,
    GitPRRemediation,
    init_gitops_repo,
)
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.application.outbox_worker import OutboxWorker
from cha_bagan.composition.container import build_app, build_service


def test_bug1_api_action_writes_to_outbox_and_async_worker_executes_once_with_fencing(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    db_path = tmp_path / "ops.sqlite"

    # 1. Even in default standalone mode, POST /actions MUST persist a real row in outbox_jobs (never 0 rows)
    with TestClient(build_app(data_dir=data_dir, db_path=db_path)) as client:
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"}).status_code == 200
        act = client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": "sync-outbox-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]},
        )
        assert act.status_code == 200
        assert act.json()["status"] == "VERIFYING"
        outbox = OutboxStore(db_path)
        jobs = outbox.list_jobs(incident_id=iid)
        assert len(jobs) == 1
        assert jobs[0]["status"] == "COMPLETED"
        assert jobs[0]["fence_token"] >= 1

    # 2. In async HA dispatch mode, API ONLY enqueues (status=EXECUTING, outbox=PENDING); separate worker applies once
    db_ha = tmp_path / "ops-ha.sqlite"
    monkeypatch.setenv("CHA_BAGAN_DISPATCH_MODE", "async")
    with TestClient(build_app(data_dir=data_dir, db_path=db_ha)) as client:
        inc = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
        iid = inc["incident_id"]
        assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"}).status_code == 200
        act = client.post(
            f"/incidents/{iid}/actions",
            json={"idempotency_key": "ha-outbox-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]},
        )
        assert act.status_code in (200, 202)
        body = act.json()
        assert body["status"] == "EXECUTING"
        assert body["queued"] is True

        outbox = OutboxStore(db_ha)
        jobs = outbox.list_jobs(incident_id=iid)
        assert len(jobs) == 1
        assert jobs[0]["status"] == "PENDING"
        # Target must NOT have been applied inline by API
        assert client.get(f"/incidents/{iid}").json()["status"] == "EXECUTING"

        # Now run the separate fenced worker once
        service, _store, _fixtures = build_service(data_dir=data_dir, db_path=db_ha)
        worker = OutboxWorker(outbox, service.execute_outbox_job, worker_id="worker-ha-1")
        outcome = worker.process_once()
        assert outcome is not None
        assert outcome["status"] == "COMPLETED"

        # Incident is now VERIFYING and outbox job is COMPLETED
        assert client.get(f"/incidents/{iid}").json()["status"] == "VERIFYING"
        assert outbox.list_jobs(incident_id=iid)[0]["status"] == "COMPLETED"

        # Stale fence token must be rejected BEFORE mutating the target
        stale_job = outbox.list_jobs(incident_id=iid)[0]
        assert outbox.is_fence_active(stale_job["id"], stale_job["fence_token"] - 1) is False


def test_bug7_scenario_g_git_pr_mode_allows_git_native_recovery_and_reads_controller_state(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir)
    repo_dir = tmp_path / "gitops-g"
    init_gitops_repo(repo_dir, controller="Argo CD", reconcile_interval_seconds=30)

    # 1. In git_pr mode, Scenario G (self_heal=True) must NOT be blocked by self_heal_ownership;
    #    it must proceed through approval -> Git PR Saga -> VERIFYING.
    db_path = tmp_path / "ops-g.sqlite"
    app = build_app(
        data_dir=data_dir,
        db_path=db_path,
        remediation_adapter="git_pr",
    )
    import os
    old_repo = os.environ.get("CHA_BAGAN_GITOPS_REPO")
    os.environ["CHA_BAGAN_GITOPS_REPO"] = str(repo_dir)
    try:
        app = build_app(data_dir=data_dir, db_path=db_path, remediation_adapter="git_pr")
        with TestClient(app) as client:
            inc = client.post("/scenarios/G/run", json={"source": "synthetic"}).json()
            assert inc["safety_decision"]["refusing_guard"] is None
            assert inc["status"] == "AWAITING_APPROVAL"
            iid = inc["incident_id"]
            assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-alice", "decision": "approve"}).status_code == 200
            act = client.post(
                f"/incidents/{iid}/actions",
                json={"idempotency_key": "g-git-pr-1", "target": inc["plan"]["target"], "revision": inc["plan"]["revision"]},
            )
            assert act.status_code == 200
            assert act.json()["status"] == "VERIFYING"
            assert act.json()["git_pr_receipt"]["status"] == "COMPLETED"
    finally:
        if old_repo is None:
            os.environ.pop("CHA_BAGAN_GITOPS_REPO", None)
        else:
            os.environ["CHA_BAGAN_GITOPS_REPO"] = old_repo

    # 2. Default sync readback must read controller cluster_state.json, NOT raw Git checkout:
    #    when controller sync is paused/reverted, confirm_sync_readback must FAIL and compensate.
    repo_stale = tmp_path / "gitops-stale"
    info = init_gitops_repo(repo_stale, controller="Argo CD", reconcile_interval_seconds=30)
    import json
    ctrl_file = repo_stale / STATE_DIR_NAME / "controller.json"
    ctrl_cfg = json.loads(ctrl_file.read_text(encoding="utf-8"))
    ctrl_cfg["simulate_sync_stale"] = True
    ctrl_file.write_text(json.dumps(ctrl_cfg, indent=2), encoding="utf-8")

    remediator = GitPRRemediation(repo_dir=repo_stale)
    plan = {
        "target": "DestinationRule/payments/ledger-service",
        "file": "mesh/ledger-service.yaml",
        "revision": info["faulty_commit_sha"],
        "diff": [
            {"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "expected": 20, "restore": 200},
            {"path": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", "expected": 10, "restore": 100},
        ],
    }
    receipt = remediator.execute_saga(
        repo_stale, plan, idempotency_key="stale-sync-check", approved_by="sre-alice",
    )
    assert receipt["status"] == "COMPENSATED"
    assert receipt["failed_step"] == "confirm_sync_readback"
