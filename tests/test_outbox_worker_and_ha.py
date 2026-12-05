from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore
from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.application.outbox_worker import OutboxWorker, _evaluate_pre_check

REPO_ROOT = Path(__file__).resolve().parents[1]


def _reserve_two_ports() -> tuple[int, int]:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1,
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2,
    ):
        s1.bind(("127.0.0.1", 0))
        s2.bind(("127.0.0.1", 0))
        return s1.getsockname()[1], s2.getsockname()[1]


def _http_json(
    method: str,
    url: str,
    body: dict | None = None,
    *,
    timeout: float = 5.0,
) -> tuple[int, dict | list]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _is_ready(base_url: str, *, timeout: float = 0.3) -> bool:
    try:
        status, payload = _http_json("GET", f"{base_url}/ready", timeout=timeout)
        return status == 200 and isinstance(payload, dict) and payload.get("status") == "ready"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _wait_until_ready(base_url: str, proc: subprocess.Popen, *, deadline_seconds: float = 15.0) -> None:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"API process exited prematurely ({proc.returncode}): {stderr}")
        if _is_ready(base_url, timeout=0.5):
            return
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for {base_url}/ready")


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def test_enqueue_worker_applies_once_replays_receipt_and_rejects_conflict(tmp_path: Path):
    store = OutboxStore(tmp_path / "outbox.sqlite")
    payload = {"target": "DestinationRule/payments/payments-service", "revision": "rev-42"}

    first_job = store.enqueue("INC-001", "idem-1", payload, now=1000.0)
    assert first_job["replayed"] is False
    assert first_job["status"] == "PENDING"
    assert first_job["fence_token"] == 0

    calls: list[tuple[int, int]] = []

    def executor(job: dict, *, fence_token: int) -> dict:
        calls.append((job["id"], fence_token))
        return {
            "receipt_id": f"RCPT-{job['id']}",
            "target": job["payload"]["target"],
            "revision": job["payload"]["revision"],
            "fence_token": fence_token,
        }

    worker = OutboxWorker(store, executor, worker_id="worker-a", lease_seconds=30.0)
    outcome = worker.process_once(now=1001.0)
    assert outcome is not None
    assert outcome["status"] == "COMPLETED"
    assert outcome["fence_token"] == 1
    assert outcome["receipt"]["receipt_id"] == f"RCPT-{first_job['id']}"
    assert len(calls) == 1

    # Queue is empty after completion
    assert worker.process_once(now=1002.0) is None

    # Duplicate enqueue with same key & same payload returns original receipt
    replayed = store.enqueue("INC-001", "idem-1", dict(reversed(list(payload.items()))), now=1003.0)
    assert replayed["replayed"] is True
    assert replayed["id"] == first_job["id"]
    assert replayed["status"] == "COMPLETED"
    assert replayed["receipt"] == outcome["receipt"]

    durable = store.get_receipt("INC-001", "idem-1")
    assert durable is not None
    assert durable["fence_token"] == 1
    assert durable["receipt"] == outcome["receipt"]

    # Same key with different payload raises IDEMPOTENCY_CONFLICT
    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        store.enqueue(
            "INC-001",
            "idem-1",
            {"target": "DestinationRule/payments/payments-service", "revision": "rev-99"},
            now=1004.0,
        )


def test_stale_fence_rejection_prevents_late_worker_overwrite(tmp_path: Path):
    store = OutboxStore(tmp_path / "fencing.sqlite")
    enqueued = store.enqueue("INC-002", "idem-fence", {"target": "svc-a", "revision": "r1"}, now=1000.0)

    # Worker 1 claims with fence_token=1 and lease expiring at 1010.0
    claim1 = store.claim_next("worker-1", lease_seconds=10.0, now=1000.0)
    assert claim1 is not None
    assert claim1["id"] == enqueued["id"]
    assert claim1["fence_token"] == 1
    assert claim1["attempts"] == 1

    # Worker 1 stalls past lease expiry; Worker 2 reclaims with fence_token=2
    claim2 = store.claim_next("worker-2", lease_seconds=10.0, now=1015.0)
    assert claim2 is not None
    assert claim2["id"] == enqueued["id"]
    assert claim2["fence_token"] == 2
    assert claim2["attempts"] == 2
    assert claim2["worker_id"] == "worker-2"

    # Worker 2 completes cleanly
    worker2_receipt = {"receipt_id": "RCPT-W2", "owner": "worker-2", "fence_token": 2}
    assert store.complete(claim2["id"], fence_token=2, receipt=worker2_receipt, now=1016.0) is True

    # Worker 1 wakes up late and attempts to complete with stale fence_token=1
    stale_receipt = {"receipt_id": "RCPT-W1-STALE", "owner": "worker-1", "fence_token": 1}
    assert store.complete(claim1["id"], fence_token=1, receipt=stale_receipt, now=1017.0) is False
    assert store.fail(claim1["id"], fence_token=1, error="late failure", now=1017.0) is False

    # Worker 2's durable receipt and job state remain intact
    job = store.get_job(enqueued["id"])
    assert job is not None
    assert job["status"] == "COMPLETED"
    assert job["fence_token"] == 2
    assert job["receipt"] == worker2_receipt
    durable = store.get_receipt("INC-002", "idem-fence")
    assert durable is not None
    assert durable["fence_token"] == 2
    assert durable["receipt"] == worker2_receipt

    # Also verify OutboxWorker surfaces STALE_FENCE_REJECTED when lease is stolen mid-execution
    job2 = store.enqueue("INC-002", "idem-fence-worker", {"target": "svc-b", "revision": "r2"}, now=2000.0)
    worker2 = OutboxWorker(
        store,
        lambda job, *, fence_token: {"receipt_id": "W2-WINNER", "fence_token": fence_token},
        worker_id="worker-2",
        lease_seconds=10.0,
    )

    def stalling_executor(job: dict, *, fence_token: int) -> dict:
        # Simulate worker-1 stalling long enough for worker-2 to reclaim and complete
        res2 = worker2.process_once(now=2020.0)
        assert res2 is not None and res2["status"] == "COMPLETED"
        return {"receipt_id": "W1-LOSER", "fence_token": fence_token}

    worker1 = OutboxWorker(store, stalling_executor, worker_id="worker-1", lease_seconds=10.0)
    res1 = worker1.process_once(now=2000.0)
    assert res1 is not None
    assert res1["status"] == "STALE_FENCE_REJECTED"
    assert res1["fence_token"] == 1

    final_receipt = store.get_receipt("INC-002", "idem-fence-worker")
    assert final_receipt is not None
    assert final_receipt["receipt"]["receipt_id"] == "W2-WINNER"
    assert store.get_job(job2["id"])["fence_token"] == 2


def test_crash_reconciliation_prevents_second_mutation(tmp_path: Path):
    store = OutboxStore(tmp_path / "reconcile.sqlite")
    enqueued = store.enqueue("INC-003", "idem-crash", {"target": "svc-pay", "revision": "rev-7"}, now=3000.0)

    target_state: dict[tuple[str, str], dict] = {}
    mutation_count = 0

    def apply_to_target(job: dict, *, fence_token: int) -> dict:
        nonlocal mutation_count
        mutation_count += 1
        receipt = {
            "receipt_id": f"TARGET-{mutation_count}",
            "applied_by_fence": fence_token,
            "target": job["payload"]["target"],
        }
        target_state[(job["incident_id"], job["idempotency_key"])] = receipt
        return receipt

    def reconcile_target(job: dict) -> dict | None:
        return target_state.get((job["incident_id"], job["idempotency_key"]))

    # Worker 1 claims and mutates target, then crashes BEFORE calling store.complete()
    claim1 = store.claim_next("worker-1", lease_seconds=10.0, now=3000.0)
    assert claim1 is not None
    applied_receipt = apply_to_target(claim1, fence_token=claim1["fence_token"])
    assert mutation_count == 1
    assert store.get_job(enqueued["id"])["status"] == "CLAIMED"

    # After lease expiry, Worker 2 takes over, reconciles target state, and completes without re-mutating
    worker2 = OutboxWorker(
        store,
        apply_to_target,
        reconcile_target=reconcile_target,
        worker_id="worker-2",
        lease_seconds=10.0,
    )
    outcome = worker2.process_once(now=3015.0)
    assert outcome is not None
    assert outcome["status"] == "RECONCILED"
    assert outcome["reconciled"] is True
    assert outcome["fence_token"] == 2
    assert outcome["receipt"] == applied_receipt
    assert mutation_count == 1

    durable = store.get_receipt("INC-003", "idem-crash")
    assert durable is not None
    assert durable["receipt"] == applied_receipt
    assert durable["fence_token"] == 2


def test_pre_execution_kill_switch_blocks_worker_before_mutation(tmp_path: Path):
    db_path = tmp_path / "killswitch.sqlite"
    audit_store = SQLiteAuditStore(db_path)
    outbox_store = OutboxStore(db_path)

    # Enqueue while kill switch is OFF
    audit_store.set_control("kill_switch", "false")
    job = outbox_store.enqueue("INC-004", "idem-ks", {"target": "svc-pay", "revision": "rev-8"}, now=4000.0)

    # Operator enables kill switch AFTER enqueue and BEFORE worker executes
    audit_store.set_control("kill_switch", "true")

    mutations = 0

    def pre_check(_job: dict) -> tuple[bool, str | None]:
        if audit_store.get_control("kill_switch", "false") == "true":
            return False, "KILL_SWITCH_ACTIVE"
        return True, None

    def executor(_job: dict, *, fence_token: int) -> dict:
        nonlocal mutations
        mutations += 1
        return {"receipt_id": "SHOULD-NOT-RUN", "fence_token": fence_token}

    worker = OutboxWorker(outbox_store, executor, pre_check=pre_check, worker_id="worker-ks")
    outcome = worker.process_once(now=4001.0)
    assert outcome is not None
    assert outcome["status"] == "BLOCKED"
    assert outcome["reason"] == "KILL_SWITCH_ACTIVE"
    assert mutations == 0

    persisted = outbox_store.get_job(job["id"])
    assert persisted is not None
    assert persisted["status"] == "FAILED"
    assert persisted["error"] == "KILL_SWITCH_ACTIVE"
    assert outbox_store.get_receipt("INC-004", "idem-ks") is None
    # Non-retryable: worker will not pick it up again
    assert worker.process_once(now=4002.0) is None


def test_retryable_failure_requeues_until_max_attempts(tmp_path: Path):
    store = OutboxStore(tmp_path / "retry.sqlite")
    job = store.enqueue("INC-005", "idem-retry", {"target": "svc-x"}, now=5000.0)

    for attempt in (1, 2):
        claimed = store.claim_next("worker-r", lease_seconds=10.0, now=5000.0 + attempt)
        assert claimed is not None and claimed["attempts"] == attempt
        assert store.fail(job["id"], claimed["fence_token"], f"transient-{attempt}", retryable=True, now=5000.5 + attempt)
        assert store.get_job(job["id"])["status"] == "PENDING"

    claimed3 = store.claim_next("worker-r", lease_seconds=10.0, now=5010.0)
    assert claimed3 is not None and claimed3["attempts"] == 3
    assert store.fail(job["id"], claimed3["fence_token"], "transient-3", retryable=True, now=5011.0)
    assert store.get_job(job["id"])["status"] == "FAILED"
    assert store.claim_next("worker-r", lease_seconds=10.0, now=5050.0) is None


def test_dual_api_http_failover_single_mutation_and_persisted_history(tmp_path: Path):
    data_dir = tmp_path / "fixtures"
    seed_datasets(data_dir, seed=321)
    db_path = tmp_path / "ha-shared.sqlite"
    port1, port2 = _reserve_two_ports()
    api1_url = f"http://127.0.0.1:{port1}"
    api2_url = f"http://127.0.0.1:{port2}"

    env = {
        **os.environ,
        "CHA_BAGAN_DATA_DIR": str(data_dir),
        "CHA_BAGAN_DB": str(db_path),
        "CHA_BAGAN_REASONING_ADAPTER": "rules",
    }

    def launch_api(port: int) -> subprocess.Popen:
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "--factory",
                "cha_bagan.composition.container:build_app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    api1 = launch_api(port1)
    api2 = launch_api(port2)
    try:
        _wait_until_ready(api1_url, api1)
        _wait_until_ready(api2_url, api2)

        # Replay Scenario A & approve on api-1
        status, incident = _http_json("POST", f"{api1_url}/scenarios/A/run", {"source": "synthetic"})
        assert status == 201
        incident_id = incident["incident_id"]

        status, approved = _http_json(
            "POST",
            f"{api1_url}/incidents/{incident_id}/approvals",
            {"actor": "ha-operator", "decision": "approve"},
        )
        assert status == 200
        assert approved["approval"]["decision"] == "approve"

        # Kill api-1 and verify active readiness failover switches to api-2 in < 2s
        failover_start = time.monotonic()
        api1.terminate()
        api1.wait(timeout=5)

        backends = [api1_url, api2_url]
        active_backend = None
        for candidate in backends:
            if _is_ready(candidate, timeout=0.3):
                active_backend = candidate
                break
        failover_elapsed = time.monotonic() - failover_start

        assert active_backend == api2_url
        assert failover_elapsed < 2.0, f"Failover took {failover_elapsed:.3f}s (>= 2.0s)"

        # Execute action + duplicate replay on surviving api-2
        action_payload = {
            "target": incident["plan"]["target"],
            "revision": incident["plan"]["revision"],
            "idempotency_key": "ha-failover-key-001",
        }
        status, first_action = _http_json(
            "POST",
            f"{active_backend}/incidents/{incident_id}/actions",
            action_payload,
        )
        assert status == 200
        assert first_action["status"] == "VERIFYING"
        assert first_action["replayed"] is False

        status, dup_action = _http_json(
            "POST",
            f"{active_backend}/incidents/{incident_id}/actions",
            action_payload,
        )
        assert status == 200
        assert dup_action["replayed"] is True
        assert dup_action["receipt_id"] == first_action["receipt_id"]

        # Verify single mutation & full persisted history across the failover boundary
        status, fetched = _http_json("GET", f"{active_backend}/incidents/{incident_id}")
        assert status == 200
        assert fetched["status"] == "VERIFYING"

        status, history = _http_json("GET", f"{active_backend}/history/{incident_id}")
        assert status == 200
        event_types = [event["event_type"] for event in history]
        assert event_types.count("plan_approved") == 1
        assert event_types.count("action_applied") == 1
        assert event_types.count("action_replayed") == 1
    finally:
        _stop_process(api1)
        _stop_process(api2)


def test_haproxy_and_docker_compose_ha_configs_are_valid():
    haproxy_cfg = (REPO_ROOT / "infra" / "haproxy" / "haproxy.cfg").read_text(encoding="utf-8")
    assert "bind *:8080" in haproxy_cfg
    assert "api-1:8765" in haproxy_cfg
    assert "api-2:8765" in haproxy_cfg
    assert "httpchk GET /ready" in haproxy_cfg
    assert "http-check expect status 200" in haproxy_cfg
    assert "inter 1s" in haproxy_cfg
    assert "fall 2" in haproxy_cfg
    assert "rise 2" in haproxy_cfg

    compose_path = REPO_ROOT / "infra" / "docker-compose.ha.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert isinstance(compose, dict)
    services = compose.get("services", {})
    assert {"haproxy", "api-1", "api-2", "worker"} <= set(services.keys())

    volumes = compose.get("volumes", {})
    assert "cha_bagan_data" in volumes
    for svc_name in ("api-1", "api-2", "worker"):
        svc_volumes = services[svc_name].get("volumes", [])
        assert any(v.startswith("cha_bagan_data:") for v in svc_volumes), (svc_name, svc_volumes)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_outbox_store_rejects_non_finite_lease_seconds_and_timestamps(
    tmp_path: Path,
    bad_value: float,
):
    store = OutboxStore(tmp_path / "nonfinite.sqlite")
    with store.connection() as conn:
        # PRAGMA synchronous = NORMAL (1) is applied on every connection
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1

    with pytest.raises(ValueError, match="finite"):
        store.enqueue("INC-NF", "idem-nf-enqueue", {"target": "svc-a"}, now=bad_value)

    job = store.enqueue("INC-NF", "idem-nf", {"target": "svc-a"}, now=1000.0)

    with pytest.raises(ValueError, match="finite"):
        store.claim_next("worker-1", lease_seconds=bad_value, now=1001.0)

    with pytest.raises(ValueError, match="finite"):
        store.claim_next("worker-1", lease_seconds=10.0, now=bad_value)

    claimed = store.claim_next("worker-1", lease_seconds=10.0, now=1001.0)
    assert claimed is not None

    with pytest.raises(ValueError, match="finite"):
        store.complete(job["id"], claimed["fence_token"], {"receipt_id": "R1"}, now=bad_value)

    with pytest.raises(ValueError, match="finite"):
        store.fail(job["id"], claimed["fence_token"], "err", now=bad_value)


@pytest.mark.parametrize(
    "bad_receipt",
    [
        {"error": "ACTION_REFUSED", "message": "blocked"},
        {"ok": False, "message": "denied"},
        {"status": "FAILED", "reason": "apply failed"},
        {"status": "COMPENSATED", "reason": "rolled back"},
        {"status": "COMPENSATION_FAILED", "reason": "rollback failed"},
        "not-a-dict",
        None,
    ],
)
def test_executor_error_or_invalid_receipt_marks_job_failed_without_receipt(
    tmp_path: Path,
    bad_receipt,
):
    store = OutboxStore(tmp_path / "bad-receipt.sqlite")
    job = store.enqueue("INC-ERR", "idem-err", {"target": "svc-a"}, now=2000.0)

    worker = OutboxWorker(
        store,
        lambda _job, *, fence_token: bad_receipt,
        worker_id="worker-err",
        lease_seconds=30.0,
    )
    outcome = worker.process_once(now=2001.0)
    assert outcome is not None
    assert outcome["status"] == "FAILED"
    assert outcome["retryable"] is False

    persisted = store.get_job(job["id"])
    assert persisted is not None
    assert persisted["status"] == "FAILED"
    assert persisted["receipt"] is None
    assert persisted["error"]
    assert store.get_receipt("INC-ERR", "idem-err") is None
    assert worker.process_once(now=2002.0) is None


def test_expired_claimed_job_marks_failed_after_max_attempts_on_lease_expiry(tmp_path: Path):
    store = OutboxStore(tmp_path / "poison.sqlite")
    poison = store.enqueue("INC-POISON", "idem-poison", {"target": "svc-poison"}, now=3000.0)
    healthy = store.enqueue("INC-HEALTHY", "idem-healthy", {"target": "svc-ok"}, now=3000.0)

    # Simulate 3 worker crashes where leases expire without complete/fail
    for attempt in (1, 2, 3):
        claimed = store.claim_next(f"crasher-{attempt}", lease_seconds=10.0, now=3000.0 + attempt * 20.0)
        assert claimed is not None
        assert claimed["id"] == poison["id"]
        assert claimed["attempts"] == attempt

    # After 3rd lease expires, poison job must be transitioned to FAILED instead of reclaimed
    next_claimed = store.claim_next("worker-survivor", lease_seconds=10.0, now=3100.0)
    assert next_claimed is not None
    assert next_claimed["id"] == healthy["id"]

    poison_state = store.get_job(poison["id"])
    assert poison_state is not None
    assert poison_state["status"] == "FAILED"
    assert poison_state["error"] == "MAX_ATTEMPTS_EXCEEDED_ON_LEASE_EXPIRY"
    assert poison_state["lease_until"] is None
    assert poison_state["attempts"] == 3
    assert store.get_receipt("INC-POISON", "idem-poison") is None


def test_unexpected_exceptions_in_pre_check_reconcile_executor_and_run_loop(tmp_path: Path):
    store = OutboxStore(tmp_path / "exceptions.sqlite")

    # 1. RuntimeError in pre_check cleanly fails job non-retryably without running executor
    job1 = store.enqueue("INC-EX1", "idem-precheck-err", {"target": "svc-1"}, now=4000.0)
    exec_calls = 0

    def failing_pre_check(_job: dict):
        raise RuntimeError("control store unavailable")

    def counting_executor(_job: dict, *, fence_token: int) -> dict:
        nonlocal exec_calls
        exec_calls += 1
        return {"receipt_id": "NEVER", "fence_token": fence_token}

    worker1 = OutboxWorker(store, counting_executor, pre_check=failing_pre_check, worker_id="w1")
    out1 = worker1.process_once(now=4001.0)
    assert out1 is not None
    assert out1["status"] == "FAILED"
    assert out1["retryable"] is False
    assert "control store unavailable" in out1["error"]
    assert exec_calls == 0
    persisted1 = store.get_job(job1["id"])
    assert persisted1 is not None and persisted1["status"] == "FAILED"

    # 2. TypeError in executor cleanly fails job instead of crashing or leaving CLAIMED
    job2 = store.enqueue("INC-EX2", "idem-exec-typeerr", {"target": "svc-2"}, now=4010.0)

    def typeerror_executor(_job: dict, *, fence_token: int) -> dict:
        raise TypeError("unexpected adapter keyword argument")

    worker2 = OutboxWorker(store, typeerror_executor, worker_id="w2")
    out2 = worker2.process_once(now=4011.0)
    assert out2 is not None
    assert out2["status"] == "FAILED"
    assert "unexpected adapter keyword argument" in out2["error"]
    persisted2 = store.get_job(job2["id"])
    assert persisted2 is not None and persisted2["status"] == "FAILED"
    assert store.get_receipt("INC-EX2", "idem-exec-typeerr") is None

    # 3. Exception and invalid receipt in reconcile_target are handled safely
    job3 = store.enqueue("INC-EX3", "idem-reconcile-err", {"target": "svc-3"}, now=4020.0)
    claim_initial = store.claim_next("crashed", lease_seconds=5.0, now=4020.0)
    assert claim_initial is not None and claim_initial["attempts"] == 1

    worker3_err = OutboxWorker(
        store,
        counting_executor,
        reconcile_target=lambda _job: (_ for _ in ()).throw(RuntimeError("target poll failed")),
        worker_id="w3-err",
        lease_seconds=5.0,
    )
    out3 = worker3_err.process_once(now=4030.0)
    assert out3 is not None
    assert out3["status"] == "FAILED"
    assert out3["retryable"] is True
    # Retryable failure returns job to PENDING (attempt 2 < 3)
    assert store.get_job(job3["id"])["status"] == "PENDING"

    worker3_bad_rcpt = OutboxWorker(
        store,
        counting_executor,
        reconcile_target=lambda _job: {"error": "CORRUPT_TARGET_RECEIPT"},
        worker_id="w3-bad",
        lease_seconds=5.0,
    )
    out3_bad = worker3_bad_rcpt.process_once(now=4040.0)
    assert out3_bad is not None
    assert out3_bad["status"] == "FAILED"
    assert store.get_job(job3["id"])["status"] == "FAILED"
    assert store.get_receipt("INC-EX3", "idem-reconcile-err") is None

    # 4. _evaluate_pre_check fails closed on blocked/failed/ambiguous dicts
    assert _evaluate_pre_check({"blocked": True, "reason": "FREEZE"}) == (False, "FREEZE")
    assert _evaluate_pre_check({"allowed": True, "blocked": True})[0] is False
    assert _evaluate_pre_check({"status": "BLOCKED"})[0] is False
    assert _evaluate_pre_check({"status": "FAILED", "message": "guard failed"}) == (False, "guard failed")
    assert _evaluate_pre_check({})[0] is False
    assert _evaluate_pre_check({"unexpected_key": True})[0] is False
    assert _evaluate_pre_check({"allowed": True}) == (True, None)
    assert _evaluate_pre_check({"ok": True}) == (True, None)

    # 5. run_loop survives transient process_once errors without terminating daemon
    store.enqueue("INC-LOOP", "idem-loop", {"target": "svc-loop"}, now=4050.0)
    worker_loop = OutboxWorker(
        store,
        lambda job, *, fence_token: {"receipt_id": f"LOOP-{job['id']}", "fence_token": fence_token},
        worker_id="w-loop",
    )
    original_process_once = worker_loop.process_once
    calls = 0

    def flaky_process_once(now=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient sqlite lock")
        return original_process_once(now=now)

    worker_loop.process_once = flaky_process_once  # type: ignore[method-assign]
    processed = worker_loop.run_loop(poll_interval=0.0, max_iterations=2)
    assert processed == 1
    assert store.get_receipt("INC-LOOP", "idem-loop") is not None


def test_haproxy_and_docker_compose_ha_security_hardening():
    haproxy_cfg = (REPO_ROOT / "infra" / "haproxy" / "haproxy.cfg").read_text(encoding="utf-8")
    assert "timeout http-request 10s" in haproxy_cfg
    assert "http-request del-header x-forwarded-for" in haproxy_cfg
    assert "http-request deny if { path_beg /metrics }" in haproxy_cfg
    assert haproxy_cfg.index("http-request del-header x-forwarded-for") < haproxy_cfg.index(
        "option forwardfor"
    )

    compose_path = REPO_ROOT / "infra" / "docker-compose.ha.yml"
    compose_raw = compose_path.read_text(encoding="utf-8")
    assert "..:/app:ro" not in compose_raw

    compose = yaml.safe_load(compose_raw)
    services = compose["services"]
    networks = compose.get("networks", {})
    assert networks.get("backend", {}).get("internal") is True

    assert "127.0.0.1:8080:8080" in services["haproxy"]["ports"]
    assert set(services["haproxy"]["networks"]) == {"default", "backend"}

    expected_ro_mounts = {
        "../src:/app/src:ro",
        "../config:/app/config:ro",
        "../fixtures:/app/fixtures:ro",
        "../web/dist:/app/web/dist:ro",
        "../pyproject.toml:/app/pyproject.toml:ro",
        "../uv.lock:/app/uv.lock:ro",
    }
    for svc_name in ("haproxy", "api-1", "api-2", "worker"):
        svc = services[svc_name]
        assert "ALL" in svc.get("cap_drop", []), svc_name
        assert "no-new-privileges:true" in svc.get("security_opt", []), svc_name

    for svc_name in ("api-1", "api-2"):
        svc = services[svc_name]
        assert not svc.get("ports"), svc_name
        assert set(svc.get("networks", [])) == {"default", "backend"}, svc_name
        assert expected_ro_mounts <= set(svc.get("volumes", [])), svc_name

    worker_svc = services["worker"]
    assert not worker_svc.get("ports")
    assert worker_svc.get("networks") == ["backend"]
    assert expected_ro_mounts <= set(worker_svc.get("volumes", []))

    worker_cmd = services["worker"]["command"]
    assert "cha-bagan" in worker_cmd and "worker" in worker_cmd
