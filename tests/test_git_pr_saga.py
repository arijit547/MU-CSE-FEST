import json
import subprocess
from pathlib import Path

import pytest
import yaml

from cha_bagan.adapters.driven.remediation.git_pr_remediation import (
    GitPRRemediation,
    _assert_isolated_repo,
    init_gitops_repo,
)
from cha_bagan.domain.services.lifecycle import CommandError
from cha_bagan.domain.services.remediation_saga import (
    SagaStep,
    predict_silent_regression,
    resolve_field_level_patch,
    run_remediation_saga,
)


def _git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _sample_plan(faulty_sha: str, base_sha: str | None = None) -> dict:
    plan = {
        "target": "DestinationRule/payments/ledger-service",
        "file": "mesh/ledger-service.yaml",
        "revision": faulty_sha,
        "evidence": ["MET-overflow-01", "LOG-503-UO-01", "CHG-pool-tighten"],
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
    if base_sha is not None:
        plan["base_revision"] = base_sha
    return plan


def _read_manifest(repo_dir: Path) -> dict:
    return yaml.safe_load((repo_dir / "mesh" / "ledger-service.yaml").read_text(encoding="utf-8"))


def test_happy_path_pr_saga_restores_manifest_in_real_git_repo(tmp_path: Path):
    repo_dir = tmp_path / "gitops-repo"
    info = init_gitops_repo(repo_dir, controller="Argo CD", reconcile_interval_seconds=30)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])

    remediator = GitPRRemediation(repo_dir=repo_dir)
    receipt = remediator.execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-001-restore",
        approved_by="sre.lead@kolapata.example",
    )

    assert receipt["status"] == "COMPLETED"
    assert receipt["pr_status"] == "MERGED"
    assert receipt["pr_closed"] is False
    assert receipt["error"] is None
    assert receipt["compensations"] == []
    assert [step["step"] for step in receipt["steps"]] == [
        "open_pr",
        "ci_check",
        "approval_gate",
        "merge_pr",
        "confirm_sync_readback",
    ]
    assert all(step["status"] == "COMPLETED" for step in receipt["steps"])
    assert receipt["branch"] == "revert/inc-001-restore"
    assert receipt["approved_by"] == "sre.lead@kolapata.example"
    assert receipt["merge_commit_sha"] == _git(repo_dir, "rev-parse", "main")
    assert "revert/inc-001-restore" in _git(repo_dir, "branch", "--list")

    commit_body = _git(repo_dir, "log", "-1", "--pretty=%B", "main")
    assert "inc-001-restore" in commit_body
    assert "MET-overflow-01" in commit_body

    manifest = _read_manifest(repo_dir)
    pool = manifest["spec"]["trafficPolicy"]["connectionPool"]
    assert pool["tcp"]["maxConnections"] == 200
    assert pool["http"]["http1MaxPendingRequests"] == 100

    ctrl_state = json.loads((repo_dir / ".gitops-state" / "controller.json").read_text(encoding="utf-8"))
    assert ctrl_state["auto_sync_enabled"] is True


def test_remediation_protocol_apply_compatibility(tmp_path: Path):
    repo_dir = tmp_path / "gitops-apply"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])

    target = {
        "revision": info["faulty_commit_sha"],
        "approved_by": "oncall@kolapata.example",
        "idempotency_key": "apply-compat-01",
        "fields": {
            "spec.trafficPolicy.connectionPool.tcp.maxConnections": 20,
            "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
        },
    }
    remediator = GitPRRemediation(repo_dir=repo_dir)
    updated = remediator.apply(target, plan)

    assert updated["fields"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 200
    assert updated["fields"]["spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests"] == 100
    assert updated["revision"] == _git(repo_dir, "rev-parse", "main")
    assert updated["git_pr_receipt"]["status"] == "COMPLETED"

    with pytest.raises(CommandError) as exc_info:
        remediator.apply({**target, "revision": "stale-rev"}, plan)
    assert exc_info.value.code == "TARGET_DRIFT"


def test_field_level_conflict_resolution_preserves_concurrent_main_edits(tmp_path: Path):
    repo_dir = tmp_path / "gitops-concurrent"
    info = init_gitops_repo(repo_dir)

    # Simulate an unrelated concurrent commit on main adding TLS config.
    manifest = _read_manifest(repo_dir)
    manifest["spec"]["trafficPolicy"]["tls"] = {"mode": "ISTIO_MUTUAL"}
    (repo_dir / "mesh" / "ledger-service.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    _git(repo_dir, "add", "mesh/ledger-service.yaml")
    _git(repo_dir, "commit", "-m", "security(mesh): enforce ISTIO_MUTUAL TLS on ledger-service")
    concurrent_sha = _git(repo_dir, "rev-parse", "HEAD")

    plan = _sample_plan(concurrent_sha, info["base_commit_sha"])
    remediator = GitPRRemediation(repo_dir=repo_dir)
    receipt = remediator.execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-002-field-patch",
        approved_by="mesh.owner@kolapata.example",
    )

    assert receipt["status"] == "COMPLETED"
    merged_manifest = _read_manifest(repo_dir)
    traffic = merged_manifest["spec"]["trafficPolicy"]
    assert traffic["tls"]["mode"] == "ISTIO_MUTUAL"
    assert traffic["connectionPool"]["tcp"]["maxConnections"] == 200
    assert traffic["connectionPool"]["http"]["http1MaxPendingRequests"] == 100


def test_field_level_patch_raises_on_true_drift_and_allows_already_restored():
    base_doc = {
        "spec": {"trafficPolicy": {"connectionPool": {"tcp": {"maxConnections": 200}}}}
    }
    drifted_doc = {
        "spec": {"trafficPolicy": {"connectionPool": {"tcp": {"maxConnections": 75}}}}
    }
    diff = [{
        "path": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
        "expected": 20,
        "restore": 200,
    }]

    with pytest.raises(ValueError, match=r"^FIELD_CONFLICT:"):
        resolve_field_level_patch(base_doc, drifted_doc, diff)
    assert drifted_doc["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] == 75

    already_restored_doc = {
        "spec": {
            "trafficPolicy": {
                "tls": {"mode": "ISTIO_MUTUAL"},
                "connectionPool": {"tcp": {"maxConnections": 200}},
            }
        }
    }
    patched, applied = resolve_field_level_patch(base_doc, already_restored_doc, diff)
    assert patched["spec"]["trafficPolicy"]["tls"]["mode"] == "ISTIO_MUTUAL"
    assert applied[0]["status"] == "ALREADY_RESTORED"


def test_sync_readback_mismatch_runs_strict_reverse_compensation(tmp_path: Path):
    repo_dir = tmp_path / "gitops-compensate"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])

    def stale_controller_readback(_repo: Path, _state: dict) -> dict:
        return {
            "ok": True,
            "synced": True,
            "controller": "Argo CD",
            "fields": {
                "spec.trafficPolicy.connectionPool.tcp.maxConnections": 20,
                "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
            },
        }

    remediator = GitPRRemediation(repo_dir=repo_dir)
    receipt = remediator.execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-003-readback-mismatch",
        approved_by="sre.lead@kolapata.example",
        sync_readback=stale_controller_readback,
    )

    assert receipt["status"] == "COMPENSATED"
    assert receipt["failed_step"] == "confirm_sync_readback"
    assert "SYNC_READBACK_MISMATCH" in receipt["error"]
    assert receipt["pr_status"] == "COMPENSATED"
    assert receipt["pr_closed"] is True
    assert receipt["revert_commit_sha"] is not None
    assert receipt["revert_commit_sha"] == _git(repo_dir, "rev-parse", "main")

    # Strict reverse order of completed compensable steps: merge_pr -> approval_gate -> open_pr
    assert [comp["compensation"] for comp in receipt["compensations"]] == [
        "reapply_previous_revision",
        "reenable_auto_sync",
        "close_pr",
    ]
    assert all(comp["status"] == "COMPENSATED" for comp in receipt["compensations"])

    # main manifest is reverted cleanly back to pre-merge revision (20 / 10)
    reverted_manifest = _read_manifest(repo_dir)
    pool = reverted_manifest["spec"]["trafficPolicy"]["connectionPool"]
    assert pool["tcp"]["maxConnections"] == 20
    assert pool["http"]["http1MaxPendingRequests"] == 10

    # Auto-sync is re-enabled and PR state persisted as COMPENSATED
    ctrl_state = json.loads((repo_dir / ".gitops-state" / "controller.json").read_text(encoding="utf-8"))
    assert ctrl_state["auto_sync_enabled"] is True
    prs = json.loads((repo_dir / ".gitops-state" / "prs.json").read_text(encoding="utf-8"))
    assert prs[receipt["pr_id"]]["status"] == "COMPENSATED"


def test_unapproved_and_failing_ci_halt_before_merge_and_close_pr(tmp_path: Path):
    # Case A: missing approval halts at approval_gate before merge
    repo_unapproved = tmp_path / "gitops-unapproved"
    info_a = init_gitops_repo(repo_unapproved)
    plan_a = _sample_plan(info_a["faulty_commit_sha"], info_a["base_commit_sha"])

    receipt_a = GitPRRemediation(repo_dir=repo_unapproved).execute_saga(
        repo_unapproved,
        plan_a,
        idempotency_key="inc-004a-unapproved",
        approved_by=None,
    )

    assert receipt_a["status"] == "COMPENSATED"
    assert receipt_a["failed_step"] == "approval_gate"
    assert "APPROVAL_REQUIRED" in receipt_a["error"]
    assert receipt_a["pr_status"] == "CLOSED"
    assert receipt_a["pr_closed"] is True
    assert receipt_a["merge_commit_sha"] is None
    assert [c["compensation"] for c in receipt_a["compensations"]] == ["close_pr"]
    assert _git(repo_unapproved, "rev-parse", "main") == info_a["faulty_commit_sha"]
    assert _read_manifest(repo_unapproved)["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] == 20

    # Case B: failing CI halts at ci_check before approval_gate and merge
    repo_ci_fail = tmp_path / "gitops-ci-fail"
    info_b = init_gitops_repo(repo_ci_fail)
    plan_b = _sample_plan(info_b["faulty_commit_sha"], info_b["base_commit_sha"])

    def failing_ci(_repo: Path, _state: dict) -> dict:
        return {"ok": False, "passed": False, "error": "policy-lint: manifest rejected"}

    receipt_b = GitPRRemediation(repo_dir=repo_ci_fail).execute_saga(
        repo_ci_fail,
        plan_b,
        idempotency_key="inc-004b-ci-fail",
        approved_by="sre.lead@kolapata.example",
        ci_runner=failing_ci,
    )

    assert receipt_b["status"] == "COMPENSATED"
    assert receipt_b["failed_step"] == "ci_check"
    assert "policy-lint" in receipt_b["error"]
    assert receipt_b["pr_status"] == "CLOSED"
    assert receipt_b["pr_closed"] is True
    assert receipt_b["merge_commit_sha"] is None
    assert [s["step"] for s in receipt_b["steps"]] == ["open_pr", "ci_check"]
    assert [c["compensation"] for c in receipt_b["compensations"]] == ["close_pr"]
    assert _git(repo_ci_fail, "rev-parse", "main") == info_b["faulty_commit_sha"]


def test_flux_10_minute_silent_regression_prediction(tmp_path: Path):
    flux_pred = predict_silent_regression("Flux", 600)
    assert flux_pred["controller"] == "Flux"
    assert flux_pred["controller_class"] == "flux_long_reconcile"
    assert flux_pred["predicted_regression_window_seconds"] == 600
    assert flux_pred["predicted_regression_window_minutes"] == 10.0
    assert flux_pred["silent_regression_risk"] is True
    assert flux_pred["risk_level"] == "HIGH"
    assert flux_pred["require_readback_confirmation"] is True
    assert "readback" in flux_pred["warning"].lower()
    assert "10 min" in flux_pred["warning"]

    argo_pred = predict_silent_regression("Argo CD", 30)
    assert argo_pred["controller_class"] == "argo_fast_self_heal"
    assert argo_pred["predicted_regression_window_seconds"] == 30
    assert argo_pred["silent_regression_risk"] is False
    assert argo_pred["require_readback_confirmation"] is True

    # Ensure long reconcile interval >= 300s is flagged even when controller name is generic
    generic_long = predict_silent_regression(None, 300)
    assert generic_long["silent_regression_risk"] is True
    assert generic_long["predicted_regression_window_seconds"] == 300

    # End-to-end Flux saga receipt carries the 600s prediction
    repo_flux = tmp_path / "gitops-flux"
    info = init_gitops_repo(repo_flux, controller="Flux", reconcile_interval_seconds=600)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    receipt = GitPRRemediation(repo_dir=repo_flux).execute_saga(
        repo_flux,
        plan,
        idempotency_key="inc-005-flux",
        approved_by="platform@kolapata.example",
        controller="Flux",
        reconcile_interval_seconds=600,
    )
    assert receipt["status"] == "COMPLETED"
    assert receipt["silent_regression_prediction"]["predicted_regression_window_seconds"] == 600
    assert receipt["silent_regression_prediction"]["silent_regression_risk"] is True


def test_duplicate_idempotency_key_returns_exact_receipt_with_zero_duplicate_git_ops(tmp_path: Path):
    repo_dir = tmp_path / "gitops-idempotent"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    remediator = GitPRRemediation(repo_dir=repo_dir)

    first = remediator.execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-006-idem",
        approved_by="sre.lead@kolapata.example",
    )
    commit_count_after_first = _git(repo_dir, "rev-list", "--count", "main")
    branches_after_first = _git(repo_dir, "branch", "--list")
    head_after_first = _git(repo_dir, "rev-parse", "HEAD")

    second = remediator.execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-006-idem",
        approved_by="sre.lead@kolapata.example",
    )

    assert second == first
    assert _git(repo_dir, "rev-list", "--count", "main") == commit_count_after_first
    assert _git(repo_dir, "branch", "--list") == branches_after_first
    assert _git(repo_dir, "rev-parse", "HEAD") == head_after_first


def test_saga_reports_compensation_failed_and_continues_remaining_rollbacks():
    order: list[str] = []

    steps = [
        SagaStep(
            "open_pr",
            lambda _ctx: {"ok": True},
            lambda _ctx: order.append("close_pr") or {"ok": True},
            compensation_name="close_pr",
        ),
        SagaStep(
            "approval_gate",
            lambda _ctx: {"ok": True},
            lambda _ctx: order.append("reenable_auto_sync") or {"ok": True},
            compensation_name="reenable_auto_sync",
        ),
        SagaStep(
            "merge_pr",
            lambda _ctx: {"ok": True},
            lambda _ctx: (_ for _ in ()).throw(RuntimeError("revert failed")),
            compensation_name="reapply_previous_revision",
        ),
        SagaStep(
            "confirm_sync_readback",
            lambda _ctx: {"ok": False, "error": "sync mismatch"},
        ),
    ]

    result = run_remediation_saga(steps)
    assert result["status"] == "COMPENSATION_FAILED"
    assert [c["compensation"] for c in result["compensations"]] == [
        "reapply_previous_revision",
        "reenable_auto_sync",
        "close_pr",
    ]
    assert result["compensations"][0]["status"] == "FAILED"
    assert result["compensations"][1]["status"] == "COMPENSATED"
    assert result["compensations"][2]["status"] == "COMPENSATED"
    assert order == ["reenable_auto_sync", "close_pr"]


def test_git_executor_refuses_to_touch_project_workspace():
    workspace_root = Path(__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="project workspace"):
        init_gitops_repo(workspace_root)


def test_assert_isolated_repo_rejects_workspace_subdirectory_and_parent():
    workspace_root = Path(__file__).resolve().parents[1]
    subdir = workspace_root / ".ops" / "bad-repo"
    with pytest.raises(ValueError, match="project workspace"):
        _assert_isolated_repo(subdir)
    with pytest.raises(ValueError, match="project workspace"):
        _assert_isolated_repo(workspace_root.parent)


def test_execute_saga_rejects_non_git_directory_inside_parent_repo(tmp_path: Path):
    parent_repo = tmp_path / "parent-git"
    init_gitops_repo(parent_repo)
    child_non_git = parent_repo / "nested-no-git"
    child_non_git.mkdir()

    remediator = GitPRRemediation(repo_dir=child_non_git)
    with pytest.raises(ValueError, match="NOT_A_GIT_REPO"):
        remediator.execute_saga(
            child_non_git,
            _sample_plan("abc1234"),
            idempotency_key="inc-non-git-01",
            approved_by="sre@kolapata.example",
        )


@pytest.mark.parametrize(
    "bad_file",
    [
        "../outside.yaml",
        "mesh/../../outside.yaml",
        "/etc/passwd",
        ".git/config",
        ".gitops-state/receipts.json",
        "-evil.yaml",
        "",
        "mesh/bad\x00.yaml",
    ],
)
def test_plan_file_path_traversal_and_forbidden_paths_are_rejected(tmp_path: Path, bad_file: str):
    repo_dir = tmp_path / "gitops-traversal"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    plan["file"] = bad_file

    remediator = GitPRRemediation(repo_dir=repo_dir)
    with pytest.raises(ValueError, match="INVALID_MANIFEST_PATH"):
        remediator.execute_saga(
            repo_dir,
            plan,
            idempotency_key="inc-path-traversal",
            approved_by="sre@kolapata.example",
        )


def test_plan_file_absolute_platform_path_is_rejected(tmp_path: Path):
    repo_dir = tmp_path / "gitops-abs-path"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    plan["file"] = str((tmp_path / "outside.yaml").resolve())

    remediator = GitPRRemediation(repo_dir=repo_dir)
    with pytest.raises(ValueError, match="INVALID_MANIFEST_PATH"):
        remediator.execute_saga(
            repo_dir,
            plan,
            idempotency_key="inc-abs-path",
            approved_by="sre@kolapata.example",
        )


@pytest.mark.parametrize(
    "bad_rev",
    [
        "--upload-pack=evil",
        "-HEAD",
        "main..HEAD",
        "HEAD@{0}",
        "refs/heads/main.lock",
        "",
    ],
)
def test_base_revision_rejects_option_injection_and_invalid_refs(tmp_path: Path, bad_rev: str):
    repo_dir = tmp_path / "gitops-bad-rev"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], bad_rev)

    remediator = GitPRRemediation(repo_dir=repo_dir)
    with pytest.raises(ValueError, match="INVALID_BASE_REVISION"):
        remediator.execute_saga(
            repo_dir,
            plan,
            idempotency_key="inc-bad-rev",
            approved_by="sre@kolapata.example",
        )


def test_explicit_nonexistent_base_revision_raises_instead_of_fallback(tmp_path: Path):
    repo_dir = tmp_path / "gitops-missing-base"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")

    remediator = GitPRRemediation(repo_dir=repo_dir)
    with pytest.raises(ValueError, match="BASE_REVISION_LOAD_FAILED"):
        remediator.execute_saga(
            repo_dir,
            plan,
            idempotency_key="inc-missing-base",
            approved_by="sre@kolapata.example",
        )


@pytest.mark.parametrize("bad_key", ["-flag", "--orphan", "bad..key", "key.lock", "bad/slash", "bad key"])
def test_idempotency_key_rejects_option_injection_and_invalid_chars(tmp_path: Path, bad_key: str):
    repo_dir = tmp_path / "gitops-bad-key"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])

    remediator = GitPRRemediation(repo_dir=repo_dir)
    with pytest.raises(ValueError, match="INVALID_IDEMPOTENCY_KEY"):
        remediator.execute_saga(
            repo_dir,
            plan,
            idempotency_key=bad_key,
            approved_by="sre@kolapata.example",
        )


def test_empty_commit_revert_compensation_succeeds_cleanly(tmp_path: Path):
    repo_dir = tmp_path / "gitops-empty-revert"
    info = init_gitops_repo(repo_dir)

    # Pre-restore manifest on main so open_pr creates an empty commit (ALREADY_RESTORED).
    manifest = _read_manifest(repo_dir)
    manifest["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] = 200
    manifest["spec"]["trafficPolicy"]["connectionPool"]["http"]["http1MaxPendingRequests"] = 100
    (repo_dir / "mesh" / "ledger-service.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    _git(repo_dir, "add", "--", "mesh/ledger-service.yaml")
    _git(repo_dir, "commit", "-m", "chore(mesh): pre-restored state")
    pre_sha = _git(repo_dir, "rev-parse", "HEAD")

    plan = _sample_plan(pre_sha, info["base_commit_sha"])

    def failing_readback(_repo: Path, _state: dict) -> dict:
        return {"ok": False, "synced": False, "error": "SYNC_READBACK_MISMATCH: simulated failure"}

    receipt = GitPRRemediation(repo_dir=repo_dir).execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-empty-commit-revert",
        approved_by="sre.lead@kolapata.example",
        sync_readback=failing_readback,
    )

    assert receipt["status"] == "COMPENSATED"
    assert receipt["failed_step"] == "confirm_sync_readback"
    assert receipt["revert_commit_sha"] == _git(repo_dir, "rev-parse", "main")
    assert all(comp["status"] == "COMPENSATED" for comp in receipt["compensations"])


def test_resolve_field_level_patch_strict_bool_int_and_overlapping_paths():
    base_doc = {"spec": {"retries": 0, "enabled": False}}
    current_doc = {"spec": {"retries": False, "enabled": 0}}

    # 0 != False in expected check
    with pytest.raises(ValueError, match=r"^FIELD_CONFLICT:"):
        resolve_field_level_patch(
            base_doc,
            current_doc,
            [{"path": "spec.retries", "expected": 0, "restore": 3}],
        )

    # 1 != True in ALREADY_RESTORED check
    with pytest.raises(ValueError, match=r"^FIELD_CONFLICT:"):
        resolve_field_level_patch(
            base_doc,
            {"spec": {"retries": True}},
            [{"path": "spec.retries", "expected": 0, "restore": 1}],
        )

    # Exact bool matches bool cleanly
    patched, applied = resolve_field_level_patch(
        base_doc,
        {"spec": {"enabled": False}},
        [{"path": "spec.enabled", "expected": False, "restore": True}],
    )
    assert patched["spec"]["enabled"] is True
    assert applied[0]["status"] == "APPLIED"

    # Duplicate and ancestor-descendant diff paths are rejected
    with pytest.raises(ValueError, match=r"^OVERLAPPING_DIFF_PATH:"):
        resolve_field_level_patch(
            base_doc,
            base_doc,
            [
                {"path": "spec.retries", "expected": 0, "restore": 2},
                {"path": "spec.retries", "expected": 0, "restore": 3},
            ],
        )

    with pytest.raises(ValueError, match=r"^OVERLAPPING_DIFF_PATH:"):
        resolve_field_level_patch(
            base_doc,
            base_doc,
            [
                {"path": "spec", "expected": {"retries": 0, "enabled": False}, "restore": {"retries": 1}},
                {"path": "spec.retries", "expected": 0, "restore": 2},
            ],
        )


def test_duplicate_idempotency_key_with_mutated_plan_raises_conflict(tmp_path: Path):
    repo_dir = tmp_path / "gitops-idem-conflict"
    info = init_gitops_repo(repo_dir)
    plan_a = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    remediator = GitPRRemediation(repo_dir=repo_dir)

    first = remediator.execute_saga(
        repo_dir,
        plan_a,
        idempotency_key="inc-idem-conflict",
        approved_by="sre.lead@kolapata.example",
    )
    assert first["status"] == "COMPLETED"

    mutated_plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    mutated_plan["diff"][0]["restore"] = 999

    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        remediator.execute_saga(
            repo_dir,
            mutated_plan,
            idempotency_key="inc-idem-conflict",
            approved_by="sre.lead@kolapata.example",
        )


def test_apply_requires_configured_repo_and_hardens_drift_and_errors(tmp_path: Path):
    plan = _sample_plan("rev-1")
    target = {
        "revision": "rev-1",
        "fields": {
            "spec.trafficPolicy.connectionPool.tcp.maxConnections": 20,
            "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests": 10,
        },
    }

    # Unconfigured repo_dir fails closed by default
    with pytest.raises(CommandError) as exc_info:
        GitPRRemediation().apply(target, plan)
    assert exc_info.value.code == "GITOPS_REPO_UNCONFIGURED"

    # Explicit opt-in allows in-memory fallback
    in_mem = GitPRRemediation(allow_in_memory_fallback=True).apply(target, plan)
    assert in_mem["fields"]["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == 200

    # Missing revision in target when plan sets revision triggers TARGET_DRIFT
    with pytest.raises(CommandError) as rev_err:
        GitPRRemediation(allow_in_memory_fallback=True).apply({"fields": target["fields"]}, plan)
    assert rev_err.value.code == "TARGET_DRIFT"

    # Missing key in target["fields"] when expected is None triggers TARGET_DRIFT
    none_expected_plan = {
        "target": "DestinationRule/payments/ledger-service",
        "revision": "rev-1",
        "diff": [{"path": "spec.optional", "expected": None, "restore": "enabled"}],
    }
    with pytest.raises(CommandError) as field_err:
        GitPRRemediation(allow_in_memory_fallback=True).apply({"revision": "rev-1", "fields": {}}, none_expected_plan)
    assert field_err.value.code == "TARGET_DRIFT"

    # Configured self.repo_dir cannot be overridden by target["repo_dir"]
    repo_dir = tmp_path / "gitops-configured"
    other_dir = tmp_path / "gitops-other"
    info = init_gitops_repo(repo_dir)
    init_gitops_repo(other_dir)
    real_plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])
    real_target = {
        "revision": info["faulty_commit_sha"],
        "repo_dir": str(other_dir),
        "idempotency_key": "apply-no-override",
        "approved_by": "oncall@kolapata.example",
        "fields": target["fields"],
    }
    updated = GitPRRemediation(repo_dir=repo_dir).apply(real_target, real_plan)
    assert updated["git_pr_receipt"]["status"] == "COMPLETED"
    assert _read_manifest(repo_dir)["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] == 200
    assert _read_manifest(other_dir)["spec"]["trafficPolicy"]["connectionPool"]["tcp"]["maxConnections"] == 20

    # Pre-saga ValueError is wrapped in CommandError("REMEDIATION_SAGA_FAILED", ...)
    bad_plan = {**real_plan, "file": "../escape.yaml"}
    with pytest.raises(CommandError) as wrap_err:
        GitPRRemediation(repo_dir=repo_dir).apply(real_target, bad_plan)
    assert wrap_err.value.code == "REMEDIATION_SAGA_FAILED"


def test_saga_extract_failure_signals_and_compensation_error_propagation():
    # passed=False, truthy error, and status="ERROR" must all trigger failure + compensation
    for bad_result in (
        {"passed": False},
        {"error": "boom"},
        {"status": "ERROR"},
        {"status": "COMPENSATED"},
    ):
        compensated: list[str] = []
        res = run_remediation_saga([
            SagaStep(
                "step1",
                lambda _ctx: {"ok": True},
                lambda _ctx, c=compensated: c.append("step1") or {"ok": True},
            ),
            SagaStep("step2", lambda _ctx, r=bad_result: r),
        ])
        assert res["status"] == "COMPENSATED"
        assert res["failed_step"] == "step2"
        assert compensated == ["step1"]

    # Compensation failure details must surface in top-level "error"
    failed_comp = run_remediation_saga([
        SagaStep(
            "merge_pr",
            lambda _ctx: {"ok": True},
            lambda _ctx: (_ for _ in ()).throw(RuntimeError("revert conflict")),
            compensation_name="reapply_previous_revision",
        ),
        SagaStep("confirm_sync_readback", lambda _ctx: {"ok": False, "error": "sync mismatch"}),
    ])
    assert failed_comp["status"] == "COMPENSATION_FAILED"
    assert "sync mismatch" in failed_comp["error"]
    assert "reapply_previous_revision" in failed_comp["error"]
    assert "revert conflict" in failed_comp["error"]


def test_unmerged_branch_is_deleted_on_close_pr(tmp_path: Path):
    repo_dir = tmp_path / "gitops-branch-cleanup"
    info = init_gitops_repo(repo_dir)
    plan = _sample_plan(info["faulty_commit_sha"], info["base_commit_sha"])

    receipt = GitPRRemediation(repo_dir=repo_dir).execute_saga(
        repo_dir,
        plan,
        idempotency_key="inc-cleanup-branch",
        approved_by=None,
    )
    assert receipt["status"] == "COMPENSATED"
    assert receipt["pr_status"] == "CLOSED"
    assert "revert/inc-cleanup-branch" not in _git(repo_dir, "branch", "--list")
