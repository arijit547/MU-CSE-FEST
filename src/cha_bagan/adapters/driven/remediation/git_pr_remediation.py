import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from cha_bagan.domain.services.lifecycle import CommandError
from cha_bagan.domain.services.remediation_saga import (
    SagaStep,
    _strict_eq,
    predict_silent_regression,
    resolve_field_level_patch,
    run_remediation_saga,
)

DEFAULT_MANIFEST_RELPATH = "mesh/ledger-service.yaml"
STATE_DIR_NAME = ".gitops-state"
RECEIPTS_FILE_NAME = "receipts.json"
PRS_FILE_NAME = "prs.json"
CONTROLLER_FILE_NAME = "controller.json"
CLUSTER_STATE_FILE_NAME = "cluster_state.json"

_WORKSPACE_ROOT = Path(__file__).resolve().parents[5]
_BASE_REVISION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._/-]{0,127}$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_FORBIDDEN_PATH_SEGMENTS = frozenset({".git", STATE_DIR_NAME.lower()})
_FAILURE_STATUSES = frozenset({"FAILED", "ERROR", "COMPENSATED", "COMPENSATION_FAILED"})

_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[Path, threading.Lock] = {}


def _get_repo_lock(repo_path: Path) -> threading.Lock:
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(repo_path)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[repo_path] = lock
        return lock


def _assert_isolated_repo(repo_dir: Path) -> Path:
    resolved = Path(repo_dir).resolve()
    if resolved.is_relative_to(_WORKSPACE_ROOT) or _WORKSPACE_ROOT.is_relative_to(resolved):
        raise ValueError(f"Refusing to run Git remediation inside the project workspace: {resolved}")
    return resolved


def _git_proc(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    resolved = _assert_isolated_repo(repo_dir)
    return subprocess.run(
        ["git", *args],
        cwd=resolved,
        check=check,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(resolved.parent)},
    )


def _git(repo_dir: Path, *args: str) -> str:
    return _git_proc(repo_dir, *args, check=True).stdout.strip()


def _validate_base_revision(base_revision: Any) -> str:
    if not isinstance(base_revision, str) or not _BASE_REVISION_RE.fullmatch(base_revision):
        raise ValueError(f"INVALID_BASE_REVISION: {base_revision!r}")
    if (
        base_revision.startswith("-")
        or ".." in base_revision
        or "@{" in base_revision
        or ".lock" in base_revision
        or "//" in base_revision
        or base_revision.endswith("/")
    ):
        raise ValueError(f"INVALID_BASE_REVISION: {base_revision!r}")
    return base_revision


def _validate_idempotency_key(idempotency_key: Any) -> str:
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency_key must be non-empty.")
    clean_key = idempotency_key.strip()
    if (
        not _IDEMPOTENCY_KEY_RE.fullmatch(clean_key)
        or clean_key.startswith("-")
        or ".." in clean_key
        or ".lock" in clean_key
        or clean_key.endswith(".")
    ):
        raise ValueError(f"INVALID_IDEMPOTENCY_KEY: {idempotency_key!r}")
    return clean_key


def _resolve_manifest_path(repo_path: Path, relpath: Any) -> tuple[str, Path]:
    if not isinstance(relpath, str) or not relpath.strip() or "\x00" in relpath:
        raise ValueError(f"INVALID_MANIFEST_PATH: {relpath!r}")
    if relpath.startswith(("/", "\\", "-")) or PurePosixPath(relpath).is_absolute():
        raise ValueError(f"INVALID_MANIFEST_PATH: {relpath!r}")
    raw_path = Path(relpath)
    if raw_path.is_absolute() or raw_path.drive or raw_path.anchor:
        raise ValueError(f"INVALID_MANIFEST_PATH: {relpath!r}")

    raw_segments = relpath.replace("\\", "/").split("/")
    if any(seg == ".." for seg in raw_segments):
        raise ValueError(f"INVALID_MANIFEST_PATH: path traversal not allowed: {relpath!r}")
    if any(seg.lower() in _FORBIDDEN_PATH_SEGMENTS for seg in raw_segments):
        raise ValueError(f"INVALID_MANIFEST_PATH: forbidden path segment in {relpath!r}")

    clean_parts = [seg for seg in raw_segments if seg and seg != "."]
    if not clean_parts:
        raise ValueError(f"INVALID_MANIFEST_PATH: {relpath!r}")
    posix_rel = "/".join(clean_parts)
    if posix_rel.startswith("-"):
        raise ValueError(f"INVALID_MANIFEST_PATH: leading dash not allowed: {relpath!r}")

    repo_resolved = repo_path.resolve()
    candidate = repo_resolved
    for part in clean_parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise ValueError(f"INVALID_MANIFEST_PATH: symlink not allowed: {relpath!r}")

    resolved = candidate.resolve()
    if not resolved.is_relative_to(repo_resolved) or resolved == repo_resolved:
        raise ValueError(f"INVALID_MANIFEST_PATH: path escapes repository: {relpath!r}")
    return posix_rel, resolved


def _compute_plan_hash(plan: dict[str, Any], manifest_relpath: str) -> str:
    canonical = {
        "target": plan.get("target"),
        "revision": plan.get("revision"),
        "diff": list(plan.get("diff", [])),
        "manifest_relpath": manifest_relpath,
    }
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return sha256(payload).hexdigest()


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _lookup_nested(doc: dict[str, Any], path: str) -> tuple[bool, Any]:
    cursor: Any = doc
    for part in path.split("."):
        if isinstance(cursor, dict) and part in cursor:
            cursor = cursor[part]
        else:
            return False, None
    return True, cursor


def _default_destination_rule(max_connections: int, max_pending: int) -> dict[str, Any]:
    return {
        "apiVersion": "networking.istio.io/v1beta1",
        "kind": "DestinationRule",
        "metadata": {
            "name": "ledger-service",
            "namespace": "payments",
        },
        "spec": {
            "host": "ledger-service",
            "trafficPolicy": {
                "connectionPool": {
                    "tcp": {"maxConnections": max_connections},
                    "http": {"http1MaxPendingRequests": max_pending},
                }
            },
        },
    }


def init_gitops_repo(
    repo_dir: Path | str,
    *,
    controller: str = "Argo CD",
    reconcile_interval_seconds: int = 30,
) -> dict[str, Any]:
    repo_path = _assert_isolated_repo(Path(repo_dir))
    repo_path.mkdir(parents=True, exist_ok=True)

    _git(repo_path, "init", "-b", "main")
    _git(repo_path, "config", "user.name", "cha-bagan-ops")
    _git(repo_path, "config", "user.email", "ops@cha-bagan.local")
    _git(repo_path, "config", "commit.gpgsign", "false")
    _git(repo_path, "config", "core.autocrlf", "false")

    (repo_path / ".gitignore").write_text(f"{STATE_DIR_NAME}/\n", encoding="utf-8")
    manifest_relpath, manifest_file = _resolve_manifest_path(repo_path, DEFAULT_MANIFEST_RELPATH)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)

    healthy_doc = _default_destination_rule(max_connections=200, max_pending=100)
    manifest_file.write_text(yaml.safe_dump(healthy_doc, sort_keys=False), encoding="utf-8")
    _git(repo_path, "add", "--", ".gitignore", manifest_relpath)
    _git(repo_path, "commit", "-m", "chore(mesh): healthy baseline for ledger-service")
    base_sha = _git(repo_path, "rev-parse", "HEAD")

    faulty_doc = _default_destination_rule(max_connections=20, max_pending=10)
    manifest_file.write_text(yaml.safe_dump(faulty_doc, sort_keys=False), encoding="utf-8")
    _git(repo_path, "add", "--", manifest_relpath)
    _git(repo_path, "commit", "-m", "mesh: tighten ledger-service pool limits")
    faulty_sha = _git(repo_path, "rev-parse", "HEAD")

    _write_json(
        repo_path / STATE_DIR_NAME / CONTROLLER_FILE_NAME,
        {
            "controller": controller,
            "reconcile_interval_seconds": reconcile_interval_seconds,
            "auto_sync_enabled": True,
        },
    )
    _write_json(
        repo_path / STATE_DIR_NAME / CLUSTER_STATE_FILE_NAME,
        {
            "controller": controller,
            "manifest_path": DEFAULT_MANIFEST_RELPATH,
            "synced_revision": faulty_sha,
            "document": faulty_doc,
            "reverted": False,
        },
    )

    return {
        "repo_dir": str(repo_path),
        "manifest_path": DEFAULT_MANIFEST_RELPATH,
        "branch": "main",
        "base_commit_sha": base_sha,
        "faulty_commit_sha": faulty_sha,
        "controller": controller,
        "reconcile_interval_seconds": reconcile_interval_seconds,
        "silent_regression_prediction": predict_silent_regression(controller, reconcile_interval_seconds),
    }


def _load_base_doc(
    repo_path: Path,
    manifest_relpath: str,
    base_revision: str | None,
    fallback: dict[str, Any],
) -> dict[str, Any]:
    explicit = base_revision is not None
    if explicit:
        ref = _validate_base_revision(base_revision)
    else:
        roots = _git(repo_path, "rev-list", "--max-parents=0", "HEAD").splitlines()
        ref = roots[0] if roots else None
    if not ref:
        return fallback
    try:
        raw = _git(repo_path, "show", f"{ref}:{manifest_relpath}")
    except subprocess.CalledProcessError as exc:
        if explicit:
            detail = exc.stderr.strip() if exc.stderr else str(exc)
            raise ValueError(
                f"BASE_REVISION_LOAD_FAILED: unable to read {manifest_relpath!r} at {ref!r}: {detail}"
            ) from exc
        return fallback
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        if explicit:
            raise ValueError(
                f"BASE_REVISION_INVALID_YAML: {manifest_relpath!r} at {ref!r} is not valid YAML: {exc}"
            ) from exc
        return fallback
    if not isinstance(parsed, dict):
        if explicit:
            raise ValueError(
                f"BASE_REVISION_INVALID: {manifest_relpath!r} at {ref!r} is not a YAML mapping."
            )
        return fallback
    return parsed


def _default_ci_check(manifest_file: Path, diff: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        parsed = yaml.safe_load(manifest_file.read_text(encoding="utf-8"))
    except yaml.YAMLError as err:
        return {"ok": False, "passed": False, "error": f"CI_YAML_INVALID: {err}"}
    if not isinstance(parsed, dict):
        return {"ok": False, "passed": False, "error": "CI_SCHEMA_INVALID: manifest must be a YAML mapping."}
    for required in ("apiVersion", "kind", "metadata", "spec"):
        if required not in parsed:
            return {"ok": False, "passed": False, "error": f"CI_SCHEMA_INVALID: missing {required}."}
    for item in diff:
        exists, val = _lookup_nested(parsed, item["path"])
        if not exists or not _strict_eq(val, item["restore"]):
            return {
                "ok": False,
                "passed": False,
                "error": f"CI_ASSERTION_FAILED: {item['path']} is {val!r}, expected {item['restore']!r}.",
            }
    return {"ok": True, "passed": True, "checks": ["yaml_parse", "manifest_schema", "restored_fields"]}


def _extract_observed_value(observed: dict[str, Any], path: str) -> tuple[bool, Any]:
    fields = observed.get("fields")
    if isinstance(fields, dict) and path in fields:
        return True, fields[path]
    if path in observed:
        return True, observed[path]
    doc = observed.get("document")
    if isinstance(doc, dict):
        return _lookup_nested(doc, path)
    return _lookup_nested(observed, path)


class GitPRRemediation:
    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        manifest_relpath: str = DEFAULT_MANIFEST_RELPATH,
        controller: str = "Argo CD",
        reconcile_interval_seconds: int = 30,
        default_approved_by: str | None = None,
        ci_runner: Callable[[Path, dict[str, Any]], Any] | None = None,
        sync_readback: Callable[[Path, dict[str, Any]], Any] | None = None,
        allow_in_memory_fallback: bool = False,
    ) -> None:
        self.repo_dir = Path(repo_dir) if repo_dir is not None else None
        self.manifest_relpath = manifest_relpath
        self.controller = controller
        self.reconcile_interval_seconds = reconcile_interval_seconds
        self.default_approved_by = default_approved_by
        self.ci_runner = ci_runner
        self.sync_readback = sync_readback
        self.allow_in_memory_fallback = allow_in_memory_fallback

    def apply(self, target: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
        diff = plan.get("diff", [])
        if plan.get("revision") is not None and target.get("revision") != plan["revision"]:
            raise CommandError("TARGET_DRIFT", "Target revision changed after planning.")
        if "fields" in target:
            target_fields = target["fields"]
            if not isinstance(target_fields, dict):
                raise CommandError("TARGET_DRIFT", "Target fields must be a mapping.")
            for item in diff:
                key = item["path"]
                expected_val = item["expected"]
                if key not in target_fields or not _strict_eq(target_fields[key], expected_val):
                    raise CommandError("TARGET_DRIFT", "Target fields changed after planning.")

        restored = {item["path"]: item["restore"] for item in diff}
        repo = self.repo_dir if self.repo_dir is not None else target.get("repo_dir")
        if repo is None:
            if not self.allow_in_memory_fallback:
                raise CommandError(
                    "GITOPS_REPO_UNCONFIGURED",
                    "GitPRRemediation requires a configured isolated repo_dir.",
                )
            return {
                **target,
                "revision": target.get("revision"),
                "fields": {**target.get("fields", {}), **restored},
            }

        idempotency_key = (
            target.get("idempotency_key")
            or plan.get("idempotency_key")
            or "plan-" + sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()[:12]
        )
        approved_by = (
            target.get("approved_by")
            or plan.get("approved_by")
            or self.default_approved_by
            or "operator"
        )
        try:
            receipt = self.execute_saga(
                Path(repo),
                plan,
                idempotency_key=idempotency_key,
                approved_by=approved_by,
                ci_runner=self.ci_runner,
                sync_readback=self.sync_readback,
                controller=target.get("controller", self.controller),
                reconcile_interval_seconds=int(
                    target.get("reconcile_interval_seconds", self.reconcile_interval_seconds)
                ),
            )
        except (ValueError, TypeError, OSError, subprocess.SubprocessError, yaml.YAMLError) as exc:
            raise CommandError("REMEDIATION_SAGA_FAILED", str(exc) or exc.__class__.__name__) from exc
        if receipt["status"] != "COMPLETED":
            raise CommandError(
                "REMEDIATION_SAGA_FAILED",
                receipt.get("error") or f"Git PR saga ended with status {receipt['status']}.",
            )
        return {
            **target,
            "revision": receipt["merge_commit_sha"],
            "fields": {**target.get("fields", {}), **restored},
            "git_pr_receipt": receipt,
        }

    def execute_saga(
        self,
        repo_dir: Path | str,
        plan: dict[str, Any],
        *,
        idempotency_key: str,
        approved_by: str | None,
        ci_runner: Callable[[Path, dict[str, Any]], Any] | None = None,
        sync_readback: Callable[[Path, dict[str, Any]], Any] | None = None,
        controller: str = "Argo CD",
        reconcile_interval_seconds: int = 30,
    ) -> dict[str, Any]:
        repo_path = _assert_isolated_repo(Path(repo_dir))
        if not (repo_path / ".git").exists():
            raise ValueError(f"NOT_A_GIT_REPO: {repo_path} does not contain a .git directory.")
        clean_key = _validate_idempotency_key(idempotency_key)

        if "file" in plan:
            raw_manifest_relpath = plan["file"]
        elif "manifest_path" in plan:
            raw_manifest_relpath = plan["manifest_path"]
        else:
            raw_manifest_relpath = self.manifest_relpath
        manifest_relpath, manifest_file = _resolve_manifest_path(repo_path, raw_manifest_relpath)
        plan_hash = _compute_plan_hash(plan, manifest_relpath)

        with _get_repo_lock(repo_path):
            state_dir = repo_path / STATE_DIR_NAME
            receipts_file = state_dir / RECEIPTS_FILE_NAME
            prs_file = state_dir / PRS_FILE_NAME
            controller_file = state_dir / CONTROLLER_FILE_NAME

            receipts = _read_json(receipts_file, {})
            if clean_key in receipts:
                prior = receipts[clean_key]
                if prior.get("plan_hash") != plan_hash:
                    raise ValueError(
                        f"IDEMPOTENCY_CONFLICT: idempotency_key {clean_key!r} already used for a different plan."
                    )
                return prior

            diff = list(plan.get("diff", []))
            branch_name = f"revert/{clean_key}"
            pr_id = "PR-" + sha256(f"{repo_path.name}:{clean_key}".encode()).hexdigest()[:10]
            receipt_id = "GITPR-" + sha256(clean_key.encode()).hexdigest()[:12]
            regression_prediction = predict_silent_regression(controller, reconcile_interval_seconds)

            raw_target = plan.get("target")
            safe_target = (
                str(raw_target).replace("\r", "").replace("\n", "").strip()
                if raw_target is not None
                else manifest_relpath
            ) or manifest_relpath

            _git(repo_path, "checkout", "main")
            pre_merge_sha = _git(repo_path, "rev-parse", "HEAD")
            current_doc = yaml.safe_load(manifest_file.read_text(encoding="utf-8"))
            if not isinstance(current_doc, dict):
                raise TypeError(f"Manifest {manifest_relpath} is not a YAML mapping.")
            base_doc = _load_base_doc(repo_path, manifest_relpath, plan.get("base_revision"), current_doc)

            ctx: dict[str, Any] = {
                "repo_dir": str(repo_path),
                "pr_id": pr_id,
                "branch": branch_name,
                "manifest_path": manifest_relpath,
                "pre_merge_sha": pre_merge_sha,
                "pr_commit_sha": None,
                "merge_commit_sha": None,
                "revert_commit_sha": None,
                "approved_by": None,
                "applied_changes": [],
                "pr_state": "PENDING",
                "merged": False,
            }

            def _save_pr_state(status: str) -> None:
                prs = _read_json(prs_file, {})
                prs[pr_id] = {
                    "pr_id": pr_id,
                    "idempotency_key": clean_key,
                    "branch": branch_name,
                    "status": status,
                    "pre_merge_sha": pre_merge_sha,
                    "pr_commit_sha": ctx["pr_commit_sha"],
                    "merge_commit_sha": ctx["merge_commit_sha"],
                    "revert_commit_sha": ctx["revert_commit_sha"],
                    "approved_by": ctx["approved_by"],
                }
                _write_json(prs_file, prs)

            def _set_auto_sync(enabled: bool) -> None:
                ctrl_state = _read_json(
                    controller_file,
                    {
                        "controller": controller,
                        "reconcile_interval_seconds": reconcile_interval_seconds,
                        "auto_sync_enabled": True,
                    },
                )
                ctrl_state["controller"] = controller
                ctrl_state["reconcile_interval_seconds"] = reconcile_interval_seconds
                ctrl_state["auto_sync_enabled"] = enabled
                _write_json(controller_file, ctrl_state)

            def open_pr(state: dict[str, Any]) -> dict[str, Any]:
                _git(repo_path, "checkout", "main")
                _git(repo_path, "checkout", "-b", branch_name)
                try:
                    patched_doc, applied_changes = resolve_field_level_patch(base_doc, current_doc, diff)
                    manifest_file.write_text(yaml.safe_dump(patched_doc, sort_keys=False), encoding="utf-8")
                    metadata = {
                        "pr_id": pr_id,
                        "idempotency_key": clean_key,
                        "target": safe_target,
                        "faulty_revision": plan.get("revision", pre_merge_sha),
                        "controller": controller,
                        "applied_changes": applied_changes,
                        "evidence": plan.get("evidence", []),
                    }
                    commit_message = (
                        f"revert(mesh): restore {safe_target} [{clean_key}]\n\n"
                        f"Remediation-Metadata: {json.dumps(metadata, sort_keys=True)}"
                    )
                    _git(repo_path, "add", "--", manifest_relpath)
                    staged = _git_proc(repo_path, "diff", "--cached", "--quiet", check=False)
                    if staged.returncode == 0:
                        _git(repo_path, "commit", "--allow-empty", "-m", commit_message)
                    else:
                        _git(repo_path, "commit", "-m", commit_message)

                    state["pr_commit_sha"] = _git(repo_path, "rev-parse", "HEAD")
                    state["applied_changes"] = applied_changes
                    state["patched_doc"] = patched_doc
                    state["pr_state"] = "OPEN"
                    _save_pr_state("OPEN")
                    return {
                        "ok": True,
                        "pr_id": pr_id,
                        "branch": branch_name,
                        "commit_sha": state["pr_commit_sha"],
                        "applied_changes": applied_changes,
                    }
                except Exception:
                    _git_proc(repo_path, "reset", "--hard", check=False)
                    _git_proc(repo_path, "checkout", "main", check=False)
                    _git_proc(repo_path, "branch", "-D", branch_name, check=False)
                    raise

            def close_pr(state: dict[str, Any]) -> dict[str, Any]:
                _git(repo_path, "checkout", "main")
                if not state["merged"]:
                    branch_exists = _git_proc(
                        repo_path,
                        "show-ref",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{branch_name}",
                        check=False,
                    )
                    if branch_exists.returncode == 0:
                        _git(repo_path, "branch", "-D", branch_name)
                final_pr_status = "COMPENSATED" if state["merged"] else "CLOSED"
                state["pr_state"] = final_pr_status
                _save_pr_state(final_pr_status)
                return {
                    "ok": True,
                    "pr_id": pr_id,
                    "branch": branch_name,
                    "pr_status": final_pr_status,
                }

            def ci_check(state: dict[str, Any]) -> dict[str, Any]:
                base_check = _default_ci_check(manifest_file, diff)
                if not base_check["ok"]:
                    return base_check
                if ci_runner is None:
                    return base_check
                custom = ci_runner(repo_path, state)
                if custom is False:
                    return {"ok": False, "passed": False, "error": "CI_CHECK_FAILED: custom CI runner rejected PR."}
                if isinstance(custom, dict) and (
                    custom.get("ok") is False
                    or custom.get("passed") is False
                    or bool(custom.get("error"))
                    or custom.get("status") in _FAILURE_STATUSES
                ):
                    return {
                        "ok": False,
                        "passed": False,
                        "error": custom.get("error") or custom.get("reason") or "CI_CHECK_FAILED",
                        "details": custom,
                    }
                return {"ok": True, "passed": True, "checks": base_check["checks"], "custom": custom}

            def approval_gate(state: dict[str, Any]) -> dict[str, Any]:
                if not approved_by or not isinstance(approved_by, str) or not approved_by.strip():
                    return {
                        "ok": False,
                        "approved": False,
                        "error": "APPROVAL_REQUIRED: approved_by operator is required before merge.",
                    }
                approver = approved_by.strip()
                state["approved_by"] = approver
                _set_auto_sync(False)
                return {"ok": True, "approved": True, "approved_by": approver, "auto_sync_paused": True}

            def reenable_auto_sync(state: dict[str, Any]) -> dict[str, Any]:
                _set_auto_sync(True)
                return {"ok": True, "auto_sync_enabled": True, "controller": controller}

            cluster_state_file = repo_path / STATE_DIR_NAME / CLUSTER_STATE_FILE_NAME

            def _sync_controller_state(commit_sha: str) -> None:
                ctrl_cfg = _read_json(controller_file, default={})
                if ctrl_cfg.get("simulate_sync_stale"):
                    return
                raw_manifest = _git(repo_path, "show", f"{commit_sha}:{manifest_relpath}")
                parsed_doc = yaml.safe_load(raw_manifest)
                if ctrl_cfg.get("simulate_controller_revert"):
                    existing_state = _read_json(cluster_state_file, default={})
                    existing_state["reverted"] = True
                    existing_state["controller"] = controller
                    _write_json(cluster_state_file, existing_state)
                    return
                _write_json(
                    cluster_state_file,
                    {
                        "controller": controller,
                        "manifest_path": manifest_relpath,
                        "synced_revision": commit_sha,
                        "document": parsed_doc,
                        "reverted": False,
                    },
                )

            def merge_pr(state: dict[str, Any]) -> dict[str, Any]:
                _git(repo_path, "checkout", "main")
                try:
                    _git(repo_path, "merge", branch_name)
                except subprocess.CalledProcessError:
                    _git_proc(repo_path, "merge", "--abort", check=False)
                    raise
                merge_sha = _git(repo_path, "rev-parse", "HEAD")
                state["merge_commit_sha"] = merge_sha
                state["merged"] = True
                state["pr_state"] = "MERGED"
                _save_pr_state("MERGED")
                _sync_controller_state(merge_sha)
                return {
                    "ok": True,
                    "merged_into": "main",
                    "merge_commit_sha": merge_sha,
                    "pre_merge_sha": pre_merge_sha,
                }

            def reapply_previous_revision(state: dict[str, Any]) -> dict[str, Any]:
                target_sha = state.get("merge_commit_sha")
                if not target_sha:
                    raise ValueError("REVERT_MISSING_COMMIT: merge_commit_sha is not set.")
                _git(repo_path, "checkout", "main")
                parents = _git(repo_path, "rev-list", "--parents", "-n", "1", target_sha).split()
                revert_args = (
                    ["revert", "-m", "1", "--no-edit", "--no-commit", target_sha]
                    if len(parents) > 2
                    else ["revert", "--no-edit", "--no-commit", target_sha]
                )
                try:
                    _git(repo_path, *revert_args)
                    _git(
                        repo_path,
                        "commit",
                        "--allow-empty",
                        "-m",
                        f"revert(mesh): rollback {safe_target} ({target_sha[:12]}) [{clean_key}]",
                    )
                except subprocess.CalledProcessError:
                    _git_proc(repo_path, "revert", "--abort", check=False)
                    _git_proc(repo_path, "reset", "--hard", check=False)
                    raise
                revert_sha = _git(repo_path, "rev-parse", "HEAD")
                state["revert_commit_sha"] = revert_sha
                _sync_controller_state(revert_sha)
                return {
                    "ok": True,
                    "reverted_commit_sha": target_sha,
                    "revert_commit_sha": revert_sha,
                    "previous_revision": pre_merge_sha,
                }

            def confirm_sync_readback(state: dict[str, Any]) -> dict[str, Any]:
                if sync_readback is not None:
                    observed = sync_readback(repo_path, state)
                else:
                    if not cluster_state_file.is_file():
                        return {
                            "ok": False,
                            "matched": False,
                            "error": "SYNC_READBACK_UNAVAILABLE: controller cluster state has not synced.",
                        }
                    cluster_state = _read_json(cluster_state_file, default={})
                    if cluster_state.get("reverted"):
                        return {
                            "ok": False,
                            "matched": False,
                            "error": f"CONTROLLER_REVERT_DETECTED: {controller} reverted applied manifest state.",
                            "observed": cluster_state,
                        }
                    live_doc = cluster_state.get("document")
                    if not isinstance(live_doc, dict):
                        return {
                            "ok": False,
                            "matched": False,
                            "error": "SYNC_READBACK_INVALID: controller cluster manifest is not a YAML mapping.",
                        }
                    live_fields: dict[str, Any] = {}
                    for item in diff:
                        found_live, live_val = _lookup_nested(live_doc, item["path"])
                        if found_live:
                            live_fields[item["path"]] = live_val
                    observed = {
                        "ok": True,
                        "synced": True,
                        "controller": controller,
                        "revision": cluster_state.get("synced_revision"),
                        "document": live_doc,
                        "fields": live_fields,
                        "readback_source": "controller_cluster_state",
                    }

                if observed is False:
                    return {
                        "ok": False,
                        "matched": False,
                        "error": "SYNC_READBACK_FAILED: controller reported sync failure.",
                    }

                if not isinstance(observed, dict):
                    return {
                        "ok": False,
                        "matched": False,
                        "error": f"SYNC_READBACK_INVALID: unexpected readback {observed!r}.",
                    }

                if (
                    observed.get("ok") is False
                    or observed.get("synced") is False
                    or observed.get("passed") is False
                    or bool(observed.get("error"))
                    or observed.get("status") in _FAILURE_STATUSES
                ):
                    return {
                        "ok": False,
                        "matched": False,
                        "error": observed.get("error") or "SYNC_READBACK_FAILED: controller did not confirm sync.",
                        "observed": observed,
                    }

                if "revision" in observed and observed["revision"] != state["merge_commit_sha"]:
                    return {
                        "ok": False,
                        "matched": False,
                        "error": (
                            f"SYNC_READBACK_MISMATCH: controller revision {observed['revision']!r} "
                            f"does not match merged commit {state['merge_commit_sha']!r}."
                        ),
                        "observed": observed,
                    }

                for item in diff:
                    found, observed_val = _extract_observed_value(observed, item["path"])
                    if not found or not _strict_eq(observed_val, item["restore"]):
                        return {
                            "ok": False,
                            "matched": False,
                            "error": (
                                f"SYNC_READBACK_MISMATCH: {item['path']} observed={observed_val!r}, "
                                f"expected={item['restore']!r}."
                            ),
                            "observed": observed,
                        }

                _set_auto_sync(True)
                return {
                    "ok": True,
                    "matched": True,
                    "controller": controller,
                    "observed": observed,
                }

            saga_steps = (
                SagaStep("open_pr", open_pr, close_pr, compensation_name="close_pr"),
                SagaStep("ci_check", ci_check),
                SagaStep("approval_gate", approval_gate, reenable_auto_sync, compensation_name="reenable_auto_sync"),
                SagaStep("merge_pr", merge_pr, reapply_previous_revision, compensation_name="reapply_previous_revision"),
                SagaStep("confirm_sync_readback", confirm_sync_readback),
            )
            saga_result = run_remediation_saga(saga_steps, context=ctx)

            pr_status = (
                "MERGED"
                if saga_result["status"] == "COMPLETED"
                else ("COMPENSATED" if ctx["merged"] else "CLOSED")
            )
            receipt = {
                "receipt_id": receipt_id,
                "idempotency_key": clean_key,
                "plan_hash": plan_hash,
                "pr_id": pr_id,
                "pr_status": pr_status,
                "pr_closed": saga_result["status"] != "COMPLETED",
                "branch": branch_name,
                "target": plan.get("target", manifest_relpath),
                "manifest_path": manifest_relpath,
                "status": saga_result["status"],
                "error": saga_result["error"],
                "failed_step": saga_result["failed_step"],
                "pre_merge_sha": pre_merge_sha,
                "pr_commit_sha": ctx["pr_commit_sha"],
                "merge_commit_sha": ctx["merge_commit_sha"],
                "revert_commit_sha": ctx["revert_commit_sha"],
                "approved_by": ctx["approved_by"],
                "applied_changes": ctx["applied_changes"],
                "steps": saga_result["steps"],
                "compensations": saga_result["compensations"],
                "controller": controller,
                "reconcile_interval_seconds": reconcile_interval_seconds,
                "silent_regression_prediction": regression_prediction,
            }

            receipts[clean_key] = receipt
            _write_json(receipts_file, receipts)
            return receipt
