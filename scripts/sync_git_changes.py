"""Extract real K8s/Istio YAML diffs from Git commits and push them to CHA-BAGAN POST /changes.

Examples:
    # Preview diffs for the latest commit without posting:
    uv run python scripts/sync_git_changes.py --dry-run

    # Push commit range diffs from CI (GitHub Actions / GitLab CI) to CHA-BAGAN:
    uv run python scripts/sync_git_changes.py --base HEAD~1 --head HEAD --api-url http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

# Allow running directly as `python scripts/sync_git_changes.py` without editable install.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from cha_bagan.adapters.driving.api.webhooks import extract_k8s_yaml_diffs

_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/~^-]{0,127}$")
_SAFE_HOST_RE = re.compile(r"^[a-z0-9._:-]{1,253}$")
_YAML_SUFFIXES = (".yaml", ".yml")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_ref(ref: str, label: str) -> str:
    cleaned = ref.strip()
    if not _SAFE_GIT_REF_RE.fullmatch(cleaned):
        raise ValueError(f"Unsafe git ref for {label}: {ref!r}")
    return cleaned


def _run_git(repo: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_show_file(repo: Path, ref: str, rel_path: str) -> str:
    proc = _run_git(repo, ["show", f"{ref}:{rel_path}"], check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _git_commit_metadata(repo: Path, head_ref: str) -> dict[str, str]:
    proc = _run_git(repo, ["log", "-1", "--format=%H%n%an%n%aI%n%cI", head_ref], check=True)
    lines = proc.stdout.splitlines()
    commit_sha = lines[0].strip().lower() if len(lines) > 0 else ""
    author = lines[1].strip() if len(lines) > 1 else "git-ci"
    authored_at = lines[2].strip() if len(lines) > 2 else ""
    committed_at = lines[3].strip() if len(lines) > 3 else authored_at
    return {
        "commit_sha": commit_sha,
        "author": author,
        "committed_at": authored_at or committed_at,
        "merged_at": committed_at or authored_at,
    }


def collect_git_yaml_changes(
    repo: Path,
    *,
    base_ref: str | None = None,
    head_ref: str = "HEAD",
    synced_at: str | None = None,
) -> list[dict[str, Any]]:
    """Inspect git diff between base_ref and head_ref and build CHA-BAGAN change events."""
    head = _validate_ref(head_ref, "head")
    meta = _git_commit_metadata(repo, head)

    effective_base: str | None = None
    if base_ref and set(base_ref.strip()) != {"0"}:
        effective_base = _validate_ref(base_ref, "base")
    else:
        parent_check = _run_git(repo, ["rev-parse", "--verify", f"{head}~1"], check=False)
        if parent_check.returncode == 0:
            effective_base = f"{head}~1"

    if effective_base is not None:
        diff_proc = _run_git(repo, ["diff", "--name-status", "--no-renames", effective_base, head, "--"], check=True)
    else:
        diff_proc = _run_git(repo, ["diff-tree", "--no-commit-id", "--name-status", "-r", "--root", head], check=True)

    events: list[dict[str, Any]] = []
    for raw_line in diff_proc.stdout.splitlines():
        parts = raw_line.split("\t")
        if len(parts) < 2:
            continue
        status_code = parts[0].strip().upper()
        rel_path = parts[-1].strip().replace("\\", "/")
        if not rel_path.lower().endswith(_YAML_SUFFIXES):
            continue
        before_yaml = "" if status_code == "A" or effective_base is None else _git_show_file(repo, effective_base, rel_path)
        after_yaml = "" if status_code == "D" else _git_show_file(repo, head, rel_path)
        extracted = extract_k8s_yaml_diffs(before_yaml, after_yaml, rel_path)
        for item in extracted:
            record = {
                **item,
                "commit_sha": meta["commit_sha"],
                "author": meta["author"],
                "committed_at": meta["committed_at"],
                "merged_at": meta["merged_at"],
                **({"synced_at": synced_at} if synced_at else {}),
                "source": "gitops" if synced_at else "git",
            }
            events.append(record)
    return events


def _allowed_api_hosts() -> frozenset[str]:
    allowed = set(_LOOPBACK_HOSTS)
    env_hosts = os.environ.get("CHA_BAGAN_ALLOWED_API_HOSTS", "")
    for item in env_hosts.split(","):
        cleaned = item.strip().lower()
        if cleaned and _SAFE_HOST_RE.fullmatch(cleaned):
            allowed.add(cleaned)
    env_url = os.environ.get("CHA_BAGAN_API_URL", "").strip()
    if env_url:
        env_host = (urllib.parse.urlsplit(env_url).hostname or "").lower()
        if env_host and _SAFE_HOST_RE.fullmatch(env_host):
            allowed.add(env_host)
    return frozenset(allowed)


def _validate_target_endpoint(api_url: str, *, token: str | None) -> tuple[str, str, int, str]:
    parts = urllib.parse.urlsplit(api_url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in {"http", "https"} or not host or not _SAFE_HOST_RE.fullmatch(host):
        raise RuntimeError(f"Refusing non-HTTP(S) or invalid URL: {api_url!r}")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise RuntimeError("API URL must not contain credentials, query parameters, or fragments.")
    if token and scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise RuntimeError(f"Refusing to send Bearer token over cleartext HTTP to non-loopback host {host!r}; use https://.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_link_local or ip.is_multicast or ip.is_unspecified):
        raise RuntimeError(f"Refusing link-local/metadata IP host: {host!r}")
    allowed = {h: h for h in _allowed_api_hosts()}
    if host not in allowed:
        raise RuntimeError(
            f"Host {host!r} is not in allowed API hosts {sorted(allowed)}; "
            "configure CHA_BAGAN_API_URL or CHA_BAGAN_ALLOWED_API_HOSTS."
        )
    safe_host = allowed[host]
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise RuntimeError(f"Invalid port in API URL: {api_url!r}") from exc
    if not (1 <= port <= 65535):
        raise RuntimeError(f"Port out of range in API URL: {port}")
    base_path = parts.path.rstrip("/")
    if ".." in base_path.split("/"):
        raise RuntimeError("API URL path must not contain '..'.")
    return scheme, safe_host, port, f"{base_path}/changes"


def _post_change(api_url: str, payload: dict[str, Any], token: str | None = None, timeout: float = 10.0) -> tuple[int, dict]:
    scheme, host, port, path = _validate_target_endpoint(api_url, token=token)
    data = json.dumps(payload, allow_nan=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        conn.request("POST", path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if 300 <= resp.status < 400:
            raise RuntimeError(f"POST {scheme}://{host}:{port}{path} redirect ({resp.status}) refused")
        if resp.status >= 400:
            raise RuntimeError(f"POST {scheme}://{host}:{port}{path} failed ({resp.status}): {raw}")
        return resp.status, json.loads(raw) if raw.strip() else {}
    except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"POST {scheme}://{host}:{port}{path} failed: {exc}") from exc
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync K8s/Istio YAML diffs from Git into CHA-BAGAN /changes.")
    parser.add_argument("--repo", default=".", help="Path to Git repository (default: current directory)")
    parser.add_argument("--base", default=os.environ.get("GITHUB_EVENT_BEFORE"), help="Base Git ref/SHA")
    parser.add_argument("--head", default=os.environ.get("GITHUB_SHA") or "HEAD", help="Head Git ref/SHA")
    parser.add_argument("--api-url", default=os.environ.get("CHA_BAGAN_API_URL", "http://127.0.0.1:8765"))
    parser.add_argument("--token", default=os.environ.get("CHA_BAGAN_API_TOKEN"))
    parser.add_argument("--synced-at", default=None, help="Optional ISO-8601 UTC sync timestamp")
    parser.add_argument("--dry-run", action="store_true", help="Print extracted change JSON without POSTing")
    args = parser.parse_args(argv)

    try:
        events = collect_git_yaml_changes(
            Path(args.repo).resolve(),
            base_ref=args.base,
            head_ref=args.head,
            synced_at=args.synced_at,
        )
        if args.dry_run:
            print(json.dumps(events, indent=2))
            return 0
        if not events:
            print("NO_K8S_YAML_CHANGES")
            return 0
        for ev in events:
            status, body = _post_change(args.api_url, ev, token=args.token)
            print(
                f"CHANGE_SYNC_STATUS={status} ID={body.get('id')} "
                f"TARGET={ev['object_kind']}/{ev['object_name']} FIELDS={len(ev.get('fields') or [])}"
            )
        return 0
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
