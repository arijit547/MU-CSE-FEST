from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from cha_bagan.adapters.driving.api.webhooks import (
    extract_k8s_yaml_diffs,
    verify_argocd_token,
    verify_github_signature,
)
from cha_bagan.composition.container import build_app

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import sync_git_changes

DR_BEFORE = """apiVersion: networking.istio.io/v1beta1
kind: DestinationRule
metadata:
  name: ledger-service
  namespace: payments
spec:
  host: ledger-service
  trafficPolicy:
    connectionPool:
      tcp:
        maxConnections: 200
      http:
        http1MaxPendingRequests: 100
"""

DR_AFTER = """apiVersion: networking.istio.io/v1beta1
kind: DestinationRule
metadata:
  name: ledger-service
  namespace: payments
spec:
  host: ledger-service
  trafficPolicy:
    connectionPool:
      tcp:
        maxConnections: 20
      http:
        http1MaxPendingRequests: 10
"""


def _gh_sig(raw: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _sample_otlp_outage(base_epoch: float, service: str = "payments-api", peer: str = "ledger-service") -> dict:
    t0_ns = int(base_epoch * 1e9)
    spans = []
    for i in range(20):
        is_err = i >= 16
        start_ns = t0_ns + i * 5_000_000_000
        dur_ns = (550 if is_err else 35) * 1_000_000
        spans.append(
            {
                "traceId": f"{int(base_epoch) + i:032x}",
                "spanId": f"{int(base_epoch) + i:016x}",
                "name": "POST /v1/payments/charge",
                "kind": 2,
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(start_ns + dur_ns),
                "status": {"code": 2 if is_err else 1},
                "attributes": [
                    {"key": "http.response.status_code", "value": {"intValue": "503" if is_err else "200"}},
                    {"key": "http.route", "value": {"stringValue": "/v1/payments/charge"}},
                    {"key": "peer.service", "value": {"stringValue": peer}},
                ],
            }
        )
    err_tid = f"{int(base_epoch) + 16:032x}"
    spans.append(
        {
            "traceId": err_tid,
            "spanId": f"{int(base_epoch) + 999:016x}",
            "name": f"POST {peer}/debit",
            "kind": 3,
            "startTimeUnixNano": str(t0_ns + 80_000_000_000),
            "endTimeUnixNano": str(t0_ns + 80_000_000_000 + 25_000_000),
            "status": {"code": 2},
            "attributes": [
                {"key": "http.response.status_code", "value": {"intValue": "503"}},
                {"key": "peer.service", "value": {"stringValue": peer}},
            ],
        }
    )
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeSpans": [{"spans": spans}],
            }
        ],
        "resourceMetrics": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "upstream_cx_overflow",
                                "sum": {
                                    "dataPoints": [
                                        {
                                            "timeUnixNano": str(t0_ns + 90_000_000_000),
                                            "asInt": "64",
                                            "attributes": [
                                                {"key": "reporter", "value": {"stringValue": "source"}},
                                                {"key": "caller", "value": {"stringValue": service}},
                                                {"key": "callee", "value": {"stringValue": peer}},
                                            ],
                                        }
                                    ]
                                },
                            },
                            {
                                "name": "upstream_rq_pending_overflow",
                                "sum": {
                                    "dataPoints": [
                                        {
                                            "timeUnixNano": str(t0_ns + 90_000_000_000),
                                            "asInt": "4",
                                            "attributes": [
                                                {"key": "reporter", "value": {"stringValue": "source"}},
                                                {"key": "caller", "value": {"stringValue": service}},
                                                {"key": "callee", "value": {"stringValue": peer}},
                                            ],
                                        }
                                    ]
                                },
                            },
                        ]
                    }
                ],
            }
        ],
        "resourceLogs": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(t0_ns + 80_000_000_000),
                                "traceId": err_tid,
                                "body": {"stringValue": f"upstream overflow 503 UO calling {peer}"},
                                "attributes": [
                                    {"key": "reporter", "value": {"stringValue": "source"}},
                                    {"key": "peer.service", "value": {"stringValue": peer}},
                                    {"key": "http.response.status_code", "value": {"intValue": "503"}},
                                    {"key": "response_flags", "value": {"stringValue": "UO"}},
                                    {"key": "http.route", "value": {"stringValue": "/v1/payments/charge"}},
                                ],
                            }
                        ]
                    }
                ],
            }
        ],
    }


def test_argo_sync_before_diff_is_preserved(tmp_path: Path):
    from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore

    store = SQLiteAuditStore(tmp_path / "changes.sqlite")
    sha = "b1c2d3e" + "a" * 33
    assert store.mark_change_synced(sha, "2026-12-05T12:03:00+00:00", argocd_app="payments") == []
    event = store.save_change_event({
        "source": "git", "commit_sha": sha[:7], "synced_at": "2026-12-05T12:00:00+00:00",
        "object_kind": "DestinationRule", "object_name": "ledger-service",
        "fields": [{"path": "spec.trafficPolicy.connectionPool.tcp.maxConnections", "previous_value": 100,
                    "current_value": 10}],
    })
    assert event["source"] == "gitops"
    assert event["gitops_synced"] is True
    assert event["commit_sha"] == sha
    assert event["synced_at"] == "2026-12-05T12:03:00+00:00"
    store.mark_change_synced(sha, "2026-12-05T12:01:00+00:00", argocd_app="older")
    [recorded] = store.list_change_events("2026-12-05T12:02:00+00:00", "2026-12-05T12:04:00+00:00")
    assert recorded["argocd_app"] == "payments"


def test_yaml_diff_extractor_and_real_git_repo_sync(tmp_path: Path):
    # 1. Direct YAML diff extraction
    diffs = extract_k8s_yaml_diffs(DR_BEFORE, DR_AFTER, "mesh/ledger-service.yaml")
    assert len(diffs) == 1
    ev = diffs[0]
    assert ev["object_kind"] == "DestinationRule"
    assert ev["object_name"] == "ledger-service"
    assert ev["namespace"] == "payments"
    assert ev["host"] == "ledger-service"
    by_field = {f["field"]: (f["previous_value"], f["current_value"]) for f in ev["fields"]}
    assert by_field["spec.trafficPolicy.connectionPool.tcp.maxConnections"] == (200, 20)
    assert by_field["spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests"] == (100, 10)

    # 2. Real local Git repository commit diff extraction via scripts/sync_git_changes.py
    repo = tmp_path / "mesh-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "sre@kolapata.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "mesh-operator"], check=True, capture_output=True)

    manifest = repo / "mesh" / "ledger-service.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(DR_BEFORE, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial destination rule"], check=True, capture_output=True)

    manifest.write_text(DR_AFTER, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "tighten connection pool"], check=True, capture_output=True)

    events = sync_git_changes.collect_git_yaml_changes(repo, base_ref="HEAD~1", head_ref="HEAD")
    assert len(events) == 1
    assert events[0]["object_kind"] == "DestinationRule"
    assert events[0]["host"] == "ledger-service"
    assert events[0]["author"] == "mesh-operator"
    assert len(events[0]["commit_sha"]) == 40
    assert len(events[0]["fields"]) == 2

    # 3. Unsafe git ref is rejected
    with pytest.raises(ValueError, match="Unsafe git ref"):
        sync_git_changes.collect_git_yaml_changes(repo, base_ref="--upload-pack=evil", head_ref="HEAD")


def test_github_to_argocd_to_otlp_end_to_end_attribution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHA_BAGAN_LLM_PROVIDER", "rules")
    monkeypatch.setenv("CHA_BAGAN_REASONING_ADAPTER", "rules")
    monkeypatch.setenv("CHA_BAGAN_GITHUB_WEBHOOK_SECRET", "gh-webhook-secret-99")
    monkeypatch.setenv("CHA_BAGAN_ARGOCD_WEBHOOK_SECRET", "argo-webhook-secret-88")
    monkeypatch.delenv("CHA_BAGAN_API_TOKEN", raising=False)

    client = TestClient(build_app(db_path=tmp_path / "gitops_e2e.sqlite"))

    base_epoch = 1796263500.0
    onset = datetime.fromtimestamp(base_epoch, tz=UTC)
    full_sha = "abcdef1234567890abcdef1234567890abcdef12"

    # 1. Invalid GitHub HMAC rejected with 401
    gh_payload = {
        "ref": "refs/heads/main",
        "after": full_sha[:12],  # short SHA from CI/GitHub to verify prefix matching with Argo CD full SHA!
        "forced": False,
        "repository": {"full_name": "kolapata/mesh-config"},
        "head_commit": {
            "id": full_sha[:12],
            "timestamp": (onset - timedelta(minutes=12)).isoformat(),
            "author": {"username": "arijit-sre"},
            "modified": ["mesh/ledger-service.yaml"],
        },
        "manifest_diffs": [
            {"path": "mesh/ledger-service.yaml", "before": DR_BEFORE, "after": DR_AFTER},
        ],
    }
    raw_gh = json.dumps(gh_payload).encode("utf-8")
    bad_gh = client.post(
        "/webhooks/github",
        content=raw_gh,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": "sha256=" + ("0" * 64),
        },
    )
    assert bad_gh.status_code == 401

    # 2. Valid GitHub webhook records the Git change with exact YAML field diffs
    ok_gh = client.post(
        "/webhooks/github",
        content=raw_gh,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": _gh_sig(raw_gh, "gh-webhook-secret-99"),
        },
    )
    assert ok_gh.status_code == 201
    assert ok_gh.json()["recorded"] == 1
    assert ok_gh.json()["events"][0]["source"] == "git"

    # 3. Invalid Argo CD token rejected with 401
    argo_payload = {
        "application": {
            "metadata": {"name": "payments-mesh", "namespace": "argocd"},
            "spec": {"destination": {"namespace": "payments"}},
            "status": {
                "operationState": {
                    "phase": "Succeeded",
                    "finishedAt": (onset - timedelta(minutes=1)).isoformat(),
                    "syncResult": {
                        "revision": full_sha,
                        "resources": [
                            {"kind": "DestinationRule", "name": "ledger-service", "namespace": "payments"},
                        ],
                    },
                }
            },
        }
    }
    bad_argo = client.post(
        "/webhooks/argocd",
        json=argo_payload,
        headers={"X-ArgoCD-Webhook-Token": "wrong-token"},
    )
    assert bad_argo.status_code == 401

    # 4. Valid Argo CD sync webhook enriches the existing Git commit with real synced_at & source="gitops"
    ok_argo = client.post(
        "/webhooks/argocd",
        json=argo_payload,
        headers={"X-ArgoCD-Webhook-Token": "argo-webhook-secret-88"},
    )
    assert ok_argo.status_code == 201
    argo_body = ok_argo.json()
    assert argo_body["matched_commit"] is True
    assert argo_body["updated_count"] == 1
    assert argo_body["events"][0]["source"] == "gitops"
    assert argo_body["events"][0]["gitops_synced"] is True
    assert argo_body["events"][0]["argocd_app"] == "payments-mesh"
    assert argo_body["events"][0]["commit_sha"] == full_sha

    # 4b. Redelivering the original GitHub webhook must NOT clobber Argo CD gitops_synced state!
    redeliver = client.post(
        "/webhooks/github",
        content=raw_gh,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": _gh_sig(raw_gh, "gh-webhook-secret-99"),
        },
    )
    assert redeliver.status_code == 201
    re_ev = redeliver.json()["events"][0]
    assert re_ev["gitops_synced"] is True
    assert re_ev["source"] == "gitops"
    assert re_ev["argocd_app"] == "payments-mesh"
    assert re_ev["commit_sha"] == full_sha

    # 5. Live OTLP outage (NO inline changes!) automatically correlates the Git + Argo CD change!
    ing = client.post(
        "/incidents/ingest/otlp",
        json={
            "service": "payments-api",
            "title": "Git + Argo CD Correlated Outage",
            "otlp": _sample_otlp_outage(base_epoch),
        },
    )
    assert ing.status_code == 201
    inc = ing.json()
    assert inc["status"] == "AWAITING_APPROVAL"
    assert inc["attributed_cause"]["status"] == "ATTRIBUTED"
    assert inc["attributed_cause"]["object_kind"] == "DestinationRule"
    assert inc["attributed_cause"]["object_name"] == "ledger-service"
    assert inc["plan"]["target"] == "DestinationRule/payments/ledger-service"
    assert len(inc["plan"]["diff"]) == 2


def test_webhook_edge_cases_force_push_pr_argocd_fallback_and_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHA_BAGAN_LLM_PROVIDER", "rules")
    monkeypatch.setenv("CHA_BAGAN_REASONING_ADAPTER", "rules")
    monkeypatch.delenv("CHA_BAGAN_GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("CHA_BAGAN_ARGOCD_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("CHA_BAGAN_API_TOKEN", raising=False)
    monkeypatch.delenv("CHA_BAGAN_ALLOW_INSECURE_WEBHOOKS", raising=False)

    client = TestClient(build_app(db_path=tmp_path / "webhook_edges.sqlite"))

    # Fail-closed when no webhook secret / API token is configured
    assert client.post("/webhooks/github", json={"zen": "hi"}, headers={"X-GitHub-Event": "ping"}).status_code == 401
    assert client.post("/webhooks/argocd", json={"revision": "abcdef1234567"}).status_code == 401

    monkeypatch.setenv("CHA_BAGAN_ALLOW_INSECURE_WEBHOOKS", "1")

    # Signature helper sanity
    assert verify_github_signature(b"{}", _gh_sig(b"{}", "s3cr3t"), "s3cr3t") is True
    assert verify_github_signature(b"{}", "sha1=deadbeef", "s3cr3t") is False
    assert verify_argocd_token("Bearer tok123", None, "tok123") is True
    assert verify_argocd_token(None, "tok123", "tok123") is True
    assert verify_argocd_token(None, "wrong", "tok123") is False

    # GitHub ping
    ping = client.post("/webhooks/github", json={"zen": "keep it simple"}, headers={"X-GitHub-Event": "ping"})
    assert ping.status_code == 200
    assert ping.json()["event"] == "ping"

    # GitHub force-push sets history_rewritten=True and drops path traversal entries
    forced = client.post(
        "/webhooks/github",
        json={
            "forced": True,
            "head_commit": {
                "id": "1111222233334444",
                "timestamp": "2026-12-05T04:00:00Z",
                "author": {"username": "ops-bot"},
                "modified": ["../../etc/passwd.yaml", "mesh/destinationrule-ledger.yaml"],
            },
        },
        headers={"X-GitHub-Event": "push"},
    )
    assert forced.status_code == 201
    assert forced.json()["recorded"] == 1
    ev = forced.json()["events"][0]
    assert ev["history_rewritten"] is True
    assert ev["object_kind"] == "DestinationRule"
    assert ev["file"] == "mesh/destinationrule-ledger.yaml"

    # GitHub unmerged PR ignored; merged PR recorded
    pr_open = client.post(
        "/webhooks/github",
        json={"action": "opened", "pull_request": {"merged": False, "number": 42}},
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert pr_open.status_code == 200
    assert pr_open.json()["ignored"] is True

    pr_merged = client.post(
        "/webhooks/github",
        json={
            "action": "closed",
            "pull_request": {
                "number": 42,
                "merged": True,
                "merge_commit_sha": "9999888877776666",
                "user": {"login": "dev-a"},
                "merged_by": {"login": "lead-b"},
                "created_at": "2026-12-05T03:50:00Z",
                "merged_at": "2026-12-05T04:05:00Z",
                "title": "Update mesh pool limits",
            },
        },
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert pr_merged.status_code == 201
    assert pr_merged.json()["events"][0]["merger"] == "lead-b"

    # Argo CD sync for an unseen commit creates fallback resource events
    argo_new = client.post(
        "/webhooks/argocd",
        json={
            "app_name": "checkout-mesh",
            "namespace": "checkout",
            "revision": "fedcba9876543210fedcba9876543210fedcba98",
            "synced_at": "2026-12-05T04:10:00Z",
            "sync_status": "Succeeded",
            "resources": [
                {"kind": "VirtualService", "name": "checkout-api", "namespace": "checkout"},
            ],
        },
    )
    assert argo_new.status_code == 201
    assert argo_new.json()["matched_commit"] is False
    assert argo_new.json()["created_count"] == 1
    assert argo_new.json()["events"][0]["object_kind"] == "VirtualService"

    # A failed or unfinished sync must not be recorded as a completed rollout.
    argo_result = {"revision": "fedcba9876543210fedcba9876543210fedcba98", "synced_at": "2026-12-05T04:11:00Z"}
    failed = client.post("/webhooks/argocd", json={**argo_result, "sync_status": "Failed"})
    assert failed.status_code == 422
    missing_time = client.post("/webhooks/argocd", json={"revision": argo_result["revision"], "sync_status": "Succeeded"})
    assert missing_time.status_code == 422

    # Oversized webhook body returns 413
    giant = b'{"x":"' + (b"a" * (256 * 1024 + 64)) + b'"}'
    assert client.post("/webhooks/github", content=giant, headers={"Content-Type": "application/json"}).status_code == 413

    # CI/CD config YAML templates parse cleanly and use safe toJson + https
    gh_wf = yaml.safe_load((ROOT / ".github" / "workflows" / "cha-bagan-change-sync.yml").read_text(encoding="utf-8"))
    assert "jobs" in gh_wf and "sync-k8s-changes" in gh_wf["jobs"]
    argo_raw = (ROOT / "infra" / "argocd" / "notifications-cm.yaml").read_text(encoding="utf-8")
    argo_cm = yaml.safe_load(argo_raw)
    assert argo_cm["kind"] == "ConfigMap"
    assert "service.webhook.cha-bagan" in argo_cm["data"]
    assert "https://" in argo_cm["data"]["service.webhook.cha-bagan"]
    assert "| toJson" in argo_cm["data"]["template.cha-bagan-sync"]

    # Security regression: YAML alias bomb safely rejected; mixed-type keys don't crash
    yaml_bomb = "a: &a [x, x, x]\nb: &b [*a, *a]\nkind: DestinationRule\nmetadata:\n  name: x\nspec:\n  c: [*b, *b]\n"
    assert extract_k8s_yaml_diffs("", yaml_bomb, "bomb.yaml") == []
    mixed_before = "kind: ConfigMap\nmetadata:\n  name: cm\ndata:\n  1: a\n  foo: b\n"
    mixed_after = "kind: ConfigMap\nmetadata:\n  name: cm\ndata:\n  1: a2\n  foo: b\n"
    mixed_diffs = extract_k8s_yaml_diffs(mixed_before, mixed_after, "cm.yaml")
    assert len(mixed_diffs) == 1

    # Security regression: non-hex ref prefix must NOT collide (release-1 != release-10)
    from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore

    store = SQLiteAuditStore(tmp_path / "prefix_guard.sqlite")
    store.save_change_event(
        {
            "object_kind": "Deployment",
            "object_name": "api",
            "commit_sha": "release-10",
            "synced_at": "2026-12-05T03:00:00+00:00",
        }
    )
    assert store.mark_change_synced("release-1", "2026-12-05T04:00:00+00:00") == []

    # Security regression: cleartext HTTP Bearer token, link-local SSRF, and unapproved host refused
    with pytest.raises(RuntimeError, match="cleartext HTTP"):
        sync_git_changes._post_change("http://ops.example.com:8000", {"object_kind": "X", "object_name": "Y"}, token="secret")
    with pytest.raises(RuntimeError, match="link-local|metadata"):
        sync_git_changes._post_change("https://169.254.169.254", {"object_kind": "X", "object_name": "Y"})
    with pytest.raises(RuntimeError, match="not in allowed API hosts"):
        sync_git_changes._post_change("https://evil.example.com", {"object_kind": "X", "object_name": "Y"})

    # Security regression: OutboxStore rejects SQLite URI connection-string injection
    from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore

    with pytest.raises(ValueError, match="Unsafe SQLite"):
        OutboxStore("file:/tmp/pwn.db?mode=rwc")
