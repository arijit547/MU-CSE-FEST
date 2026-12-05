"""GitHub and Argo CD webhook parsers, signature verification, and K8s/Istio YAML diff extraction."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import yaml

from cha_bagan.domain.services.lifecycle import CommandError

_CONTROL_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_YAML_SUFFIXES = (".yaml", ".yml")
_MAX_DIFF_DEPTH = 16
_MAX_DIFF_FIELDS = 64
_MAX_WEBHOOK_FILES = 50
_MAX_YAML_DEPTH = 32
_MAX_YAML_NODES = 4096
_MAX_YAML_DOCS = 32
_MAX_YAML_BYTES = 128 * 1024
_KNOWN_KIND_HINTS: tuple[tuple[str, str], ...] = (
    ("destinationrule", "DestinationRule"),
    ("virtualservice", "VirtualService"),
    ("peerauthentication", "PeerAuthentication"),
    ("authorizationpolicy", "AuthorizationPolicy"),
    ("deployment", "Deployment"),
    ("rollout", "Rollout"),
    ("statefulset", "StatefulSet"),
    ("configmap", "ConfigMap"),
    ("service", "Service"),
)


def _sanitize_text(value: Any, *, max_len: int = 256) -> str:
    if value is None or isinstance(value, (dict, list, set, tuple)):
        return ""
    return _CONTROL_BIDI_RE.sub("", str(value)).strip()[:max_len]


def _sanitize_rel_path(raw: Any) -> str | None:
    text = _sanitize_text(raw, max_len=256).replace("\\", "/")
    if not text or text.startswith("/") or ".." in PurePosixPath(text).parts:
        return None
    return text


def _is_yaml_path(path: str) -> bool:
    return path.lower().endswith(_YAML_SUFFIXES)


def _normalize_iso_or_none(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).isoformat()


def verify_github_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub X-Hub-Signature-256 header using constant-time HMAC-SHA256 comparison."""
    if not secret or not signature_header:
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    supplied = signature_header[len(prefix):].strip().lower()
    if len(supplied) != 64:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def verify_argocd_token(
    authorization: str | None,
    custom_token: str | None,
    secret: str,
) -> bool:
    """Verify Argo CD webhook shared token from X-ArgoCD-Webhook-Token or Authorization: Bearer."""
    if not secret:
        return False
    candidates: list[str] = []
    if custom_token and custom_token.strip():
        candidates.append(custom_token.strip())
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer "):].strip()
        if token:
            candidates.append(token)
    expected_bytes = secret.encode("utf-8")
    return any(hmac.compare_digest(candidate.encode("utf-8"), expected_bytes) for candidate in candidates)


def _is_scalar(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str)


def _to_safe_scalar(value: Any) -> int | float | str | bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    return _sanitize_text(value, max_len=256)


def _diff_mapping(
    before: Any,
    after: Any,
    prefix: str,
    out: list[dict[str, Any]],
    *,
    depth: int = 0,
) -> None:
    if depth > _MAX_DIFF_DEPTH or len(out) >= _MAX_DIFF_FIELDS:
        return
    if before is None and isinstance(after, (dict, list)):
        before = type(after)()
    if after is None and isinstance(before, (dict, list)):
        after = type(before)()
    if isinstance(before, dict) and isinstance(after, dict):
        keys = sorted(set(before) | set(after), key=lambda k: (type(k).__name__, str(k)))
        for key in keys:
            if len(out) >= _MAX_DIFF_FIELDS:
                break
            key_str = _sanitize_text(key, max_len=96)
            if not key_str:
                continue
            path = f"{prefix}.{key_str}" if prefix else key_str
            _diff_mapping(before.get(key), after.get(key), path, out, depth=depth + 1)
        return
    if isinstance(before, list) and isinstance(after, list):
        max_len = min(max(len(before), len(after)), 32)
        for idx in range(max_len):
            if len(out) >= _MAX_DIFF_FIELDS:
                break
            b_item = before[idx] if idx < len(before) else None
            a_item = after[idx] if idx < len(after) else None
            path = f"{prefix}[{idx}]"
            _diff_mapping(b_item, a_item, path, out, depth=depth + 1)
        return
    if (_is_scalar(before) or before is None) and (_is_scalar(after) or after is None):
        if type(before) is type(after) and before == after:
            return
        out.append(
            {
                "field": prefix,
                "previous_value": _to_safe_scalar(before) if before is not None else None,
                "current_value": _to_safe_scalar(after) if after is not None else None,
            }
        )


def _extract_host(doc: dict[str, Any]) -> str | None:
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        return None
    if isinstance(spec.get("host"), str) and spec["host"].strip():
        return _sanitize_text(spec["host"], max_len=128)
    hosts = spec.get("hosts")
    if isinstance(hosts, list) and hosts and isinstance(hosts[0], str) and hosts[0].strip():
        return _sanitize_text(hosts[0], max_len=128)
    return None


class _BoundedSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects anchors/aliases and enforces node/depth caps (YAML bomb defense)."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._node_count = 0
        self._depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed.")
        event = self.peek_event()
        if getattr(event, "anchor", None):
            raise yaml.YAMLError("YAML anchors are not allowed.")
        self._node_count += 1
        if self._node_count > _MAX_YAML_NODES:
            raise yaml.YAMLError("YAML node count exceeds maximum limit.")
        self._depth += 1
        if self._depth > _MAX_YAML_DEPTH:
            raise yaml.YAMLError("YAML nesting depth exceeds maximum limit.")
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def _parse_k8s_docs(yaml_text: str) -> dict[tuple[str, str, str], dict[str, Any]]:
    if not yaml_text or not yaml_text.strip() or len(yaml_text.encode("utf-8", errors="ignore")) > _MAX_YAML_BYTES:
        return {}
    indexed: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        loader = _BoundedSafeLoader(yaml_text)
        try:
            doc_count = 0
            while loader.check_data():
                doc_count += 1
                if doc_count > _MAX_YAML_DOCS:
                    break
                doc = loader.get_data()
                if not isinstance(doc, dict):
                    continue
                kind = _sanitize_text(doc.get("kind"), max_len=64)
                meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
                name = _sanitize_text(meta.get("name"), max_len=128)
                namespace = _sanitize_text(meta.get("namespace") or "default", max_len=64)
                if not kind or not name:
                    continue
                indexed[(kind, namespace, name)] = doc
        finally:
            loader.dispose()
    except (yaml.YAMLError, RecursionError, ValueError, TypeError):
        return {}
    return indexed


def extract_k8s_yaml_diffs(
    before_yaml: str,
    after_yaml: str,
    file_path: str,
) -> list[dict[str, Any]]:
    """Extract structured CHA-BAGAN change events with exact field diffs from before/after K8s or Istio YAML."""
    safe_path = _sanitize_rel_path(file_path) or "manifest.yaml"
    before_docs = _parse_k8s_docs(before_yaml)
    after_docs = _parse_k8s_docs(after_yaml)
    keys = sorted(set(before_docs) | set(after_docs))
    changes: list[dict[str, Any]] = []
    for key in keys:
        kind, namespace, name = key
        b_doc = before_docs.get(key) or {}
        a_doc = after_docs.get(key) or {}
        fields: list[dict[str, Any]] = []
        for section in ("spec", "data"):
            if section in b_doc or section in a_doc:
                _diff_mapping(b_doc.get(section), a_doc.get(section), section, fields)
        if not fields and (key in before_docs and key in after_docs):
            continue
        host = _extract_host(a_doc) or _extract_host(b_doc)
        entry: dict[str, Any] = {
            "object_kind": kind,
            "object_name": name,
            "namespace": namespace,
            "file": safe_path,
            "path": safe_path,
            "source": "git",
        }
        if host:
            entry["host"] = host
        if fields:
            entry["fields"] = fields
        changes.append(entry)
    return changes


def _infer_kind_and_name(file_path: str) -> tuple[str, str]:
    lower = file_path.lower()
    for token, kind in _KNOWN_KIND_HINTS:
        if token in lower:
            return kind, _sanitize_text(PurePosixPath(file_path).stem, max_len=128) or "manifest"
    return "Manifest", _sanitize_text(PurePosixPath(file_path).stem, max_len=128) or "manifest"


def parse_github_webhook(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Parse GitHub push / pull_request / ping webhook payload into CHA-BAGAN change events."""
    if not isinstance(payload, dict):
        raise CommandError("INVALID_WEBHOOK_PAYLOAD", "GitHub webhook payload must be a JSON object.", 422)
    ev = _sanitize_text(event_type, max_len=64).lower()
    if ev == "ping":
        return {"event": "ping", "ignored": False, "events": []}

    now_iso = datetime.now(tz=UTC).isoformat()
    repo_obj = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    repo_name = _sanitize_text(repo_obj.get("full_name") or repo_obj.get("name"), max_len=128)

    if ev == "push":
        head = payload.get("head_commit") if isinstance(payload.get("head_commit"), dict) else {}
        commit_sha = _sanitize_text(head.get("id") or payload.get("after"), max_len=64).lower()
        if not commit_sha or set(commit_sha) == {"0"}:
            return {"event": "push", "ignored": True, "reason": "branch_deleted_or_no_commit", "events": []}
        author_obj = head.get("author") if isinstance(head.get("author"), dict) else {}
        pusher_obj = payload.get("pusher") if isinstance(payload.get("pusher"), dict) else {}
        sender_obj = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        author = _sanitize_text(
            author_obj.get("username") or author_obj.get("name") or pusher_obj.get("name") or sender_obj.get("login"),
            max_len=128,
        ) or "github-push"
        committed_at = _normalize_iso_or_none(head.get("timestamp")) or now_iso
        history_rewritten = bool(payload.get("forced"))
        base_meta: dict[str, Any] = {
            "commit_sha": commit_sha,
            "author": author,
            "committed_at": committed_at,
            "merged_at": committed_at,
            "source": "git",
            **({"history_rewritten": True} if history_rewritten else {}),
            **({"repository": repo_name} if repo_name else {}),
        }

        events: list[dict[str, Any]] = []
        raw_manifest_diffs = payload.get("manifest_diffs")
        if isinstance(raw_manifest_diffs, list):
            for diff_item in raw_manifest_diffs[:_MAX_WEBHOOK_FILES]:
                if not isinstance(diff_item, dict):
                    continue
                safe_path = _sanitize_rel_path(diff_item.get("path") or diff_item.get("file"))
                if not safe_path or not _is_yaml_path(safe_path):
                    continue
                extracted = extract_k8s_yaml_diffs(
                    str(diff_item.get("before") or ""),
                    str(diff_item.get("after") or ""),
                    safe_path,
                )
                for item in extracted:
                    events.append({**base_meta, **item})

        if not events:
            commits = payload.get("commits") if isinstance(payload.get("commits"), list) else []
            if not commits and head:
                commits = [head]
            seen_paths: set[str] = set()
            for commit in commits[:20]:
                if not isinstance(commit, dict):
                    continue
                c_sha = _sanitize_text(commit.get("id") or commit_sha, max_len=64).lower()
                c_ts = _normalize_iso_or_none(commit.get("timestamp")) or committed_at
                c_author_obj = commit.get("author") if isinstance(commit.get("author"), dict) else {}
                c_author = _sanitize_text(c_author_obj.get("username") or c_author_obj.get("name") or author, max_len=128)
                for bucket in ("added", "modified", "removed"):
                    raw_paths = commit.get(bucket)
                    if not isinstance(raw_paths, list):
                        continue
                    for raw_path in raw_paths[:_MAX_WEBHOOK_FILES]:
                        safe_path = _sanitize_rel_path(raw_path)
                        if not safe_path or not _is_yaml_path(safe_path) or safe_path in seen_paths:
                            continue
                        seen_paths.add(safe_path)
                        kind, name = _infer_kind_and_name(safe_path)
                        events.append(
                            {
                                **base_meta,
                                "commit_sha": c_sha,
                                "author": c_author,
                                "committed_at": c_ts,
                                "merged_at": c_ts,
                                "object_kind": kind,
                                "object_name": name,
                                "file": safe_path,
                                "path": safe_path,
                            }
                        )
        return {"event": "push", "ignored": len(events) == 0, "events": events[:_MAX_WEBHOOK_FILES]}

    if ev == "pull_request":
        action = _sanitize_text(payload.get("action"), max_len=32).lower()
        pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
        if action != "closed" or not bool(pr.get("merged")):
            return {"event": "pull_request", "ignored": True, "reason": "not_merged", "events": []}
        head_obj = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        user_obj = pr.get("user") if isinstance(pr.get("user"), dict) else {}
        merged_by_obj = pr.get("merged_by") if isinstance(pr.get("merged_by"), dict) else {}
        commit_sha = _sanitize_text(pr.get("merge_commit_sha") or head_obj.get("sha"), max_len=64).lower()
        if not commit_sha:
            raise CommandError("INVALID_WEBHOOK_PAYLOAD", "Merged pull_request missing merge_commit_sha.", 422)
        author = _sanitize_text(user_obj.get("login"), max_len=128) or "github-pr"
        merger = _sanitize_text(merged_by_obj.get("login") or author, max_len=128)
        committed_at = _normalize_iso_or_none(pr.get("created_at")) or now_iso
        merged_at = _normalize_iso_or_none(pr.get("merged_at")) or now_iso
        base_meta = {
            "commit_sha": commit_sha,
            "author": author,
            "merger": merger,
            "committed_at": committed_at,
            "merged_at": merged_at,
            "source": "git",
            **({"repository": repo_name} if repo_name else {}),
        }
        events = []
        raw_manifest_diffs = payload.get("manifest_diffs")
        if isinstance(raw_manifest_diffs, list):
            for diff_item in raw_manifest_diffs[:_MAX_WEBHOOK_FILES]:
                if not isinstance(diff_item, dict):
                    continue
                safe_path = _sanitize_rel_path(diff_item.get("path") or diff_item.get("file"))
                if not safe_path or not _is_yaml_path(safe_path):
                    continue
                for item in extract_k8s_yaml_diffs(
                    str(diff_item.get("before") or ""),
                    str(diff_item.get("after") or ""),
                    safe_path,
                ):
                    events.append({**base_meta, **item})
        if not events:
            pr_number = pr.get("number")
            events.append(
                {
                    **base_meta,
                    "object_kind": "PullRequest",
                    "object_name": _sanitize_text(f"pr-{pr_number}" if pr_number is not None else commit_sha[:12], max_len=128),
                    "file": _sanitize_text(pr.get("title") or f"PR #{pr_number}", max_len=128),
                }
            )
        return {"event": "pull_request", "ignored": False, "events": events[:_MAX_WEBHOOK_FILES]}

    return {"event": ev or "unknown", "ignored": True, "reason": "unsupported_event", "events": []}


def parse_argocd_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse Argo CD Notifications webhook payload into commit_sha, synced_at, and fallback resource events."""
    if not isinstance(payload, dict):
        raise CommandError("INVALID_WEBHOOK_PAYLOAD", "Argo CD webhook payload must be a JSON object.", 422)

    app = payload.get("application") if isinstance(payload.get("application"), dict) else None
    environment = payload.get("environment")
    cluster = payload.get("cluster")
    if app is not None:
        meta = app.get("metadata") if isinstance(app.get("metadata"), dict) else {}
        spec = app.get("spec") if isinstance(app.get("spec"), dict) else {}
        status = app.get("status") if isinstance(app.get("status"), dict) else {}
        op_state = status.get("operationState") if isinstance(status.get("operationState"), dict) else {}
        sync_result = op_state.get("syncResult") if isinstance(op_state.get("syncResult"), dict) else {}
        sync_info = status.get("sync") if isinstance(status.get("sync"), dict) else {}
        dest = spec.get("destination") if isinstance(spec.get("destination"), dict) else {}
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        environment = environment or labels.get("deployment.environment.name") or labels.get("environment")
        cluster = cluster or dest.get("name") or dest.get("server")

        argocd_app = _sanitize_text(meta.get("name") or payload.get("app_name"), max_len=128) or "argocd-app"
        default_ns = _sanitize_text(dest.get("namespace") or meta.get("namespace") or "default", max_len=64)
        commit_sha = _sanitize_text(
            sync_result.get("revision") or sync_info.get("revision") or payload.get("revision"),
            max_len=64,
        ).lower()
        synced_at = (
            _normalize_iso_or_none(op_state.get("finishedAt"))
            or _normalize_iso_or_none(payload.get("synced_at"))
        )
        sync_status = _sanitize_text(
            op_state.get("phase") or sync_info.get("status") or payload.get("sync_status") or "Succeeded",
            max_len=32,
        )
        raw_resources = sync_result.get("resources") if isinstance(sync_result.get("resources"), list) else []
        if not raw_resources and isinstance(status.get("resources"), list):
            raw_resources = status["resources"]
    else:
        argocd_app = _sanitize_text(payload.get("app_name") or payload.get("application_name"), max_len=128) or "argocd-app"
        default_ns = _sanitize_text(payload.get("namespace") or "default", max_len=64)
        commit_sha = _sanitize_text(payload.get("revision") or payload.get("commit_sha"), max_len=64).lower()
        synced_at = _normalize_iso_or_none(payload.get("synced_at") or payload.get("finished_at"))
        sync_status = _sanitize_text(payload.get("sync_status") or payload.get("phase") or "Succeeded", max_len=32)
        raw_resources = payload.get("resources") if isinstance(payload.get("resources"), list) else []

    if not commit_sha:
        raise CommandError("INVALID_WEBHOOK_PAYLOAD", "Argo CD payload must include revision / commit_sha.", 422)
    if sync_status.lower() not in ("succeeded", "synced") or synced_at is None:
        raise CommandError("INVALID_WEBHOOK_PAYLOAD", "Argo CD must report a successful sync with a completion time.", 422)

    fallback_events: list[dict[str, Any]] = []
    for res in raw_resources[:_MAX_WEBHOOK_FILES]:
        if not isinstance(res, dict):
            continue
        kind = _sanitize_text(res.get("kind"), max_len=64)
        name = _sanitize_text(res.get("name"), max_len=128)
        if not kind or not name:
            continue
        ns = _sanitize_text(res.get("namespace") or default_ns, max_len=64)
        fallback_events.append(
            {
                "object_kind": kind,
                "object_name": name,
                "namespace": ns,
                "host": name if kind in ("DestinationRule", "VirtualService") else None,
                "source": "gitops",
                "commit_sha": commit_sha,
                "synced_at": synced_at,
                "argocd_app": argocd_app,
                "sync_status": sync_status,
            }
        )
    if not fallback_events:
        fallback_events.append(
            {
                "object_kind": "Application",
                "object_name": argocd_app,
                "namespace": default_ns,
                "source": "gitops",
                "commit_sha": commit_sha,
                "synced_at": synced_at,
                "argocd_app": argocd_app,
                "sync_status": sync_status,
            }
        )

    scope = {key: _sanitize_text(value, max_len=128) for key, value in (("environment", environment), ("cluster", cluster))
             if isinstance(value, str) and value.strip()}
    cleaned_fallbacks = [{**{k: v for k, v in item.items() if v is not None}, **scope} for item in fallback_events]
    return {
        "commit_sha": commit_sha,
        "synced_at": synced_at,
        "argocd_app": argocd_app,
        "sync_status": sync_status,
        "fallback_events": cleaned_fallbacks,
    }
