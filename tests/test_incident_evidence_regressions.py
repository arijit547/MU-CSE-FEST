from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.live_bundle_builder import (
    build_bundle_from_correlated,
    build_bundle_from_otlp,
)
from cha_bagan.adapters.driving.api.app import build_http
from cha_bagan.adapters.driving.api.webhooks import extract_k8s_yaml_diffs
from cha_bagan.application.pipeline import collect_incident
from cha_bagan.composition.config_loader import ROOT, load_config
from cha_bagan.composition.container import build_service
from cha_bagan.domain.services.lifecycle import CommandError
from cha_bagan.domain.services.slo_evaluator import evaluate

BASE = 1796263500.0


@pytest.mark.parametrize("levels", [("L0", "L1", "L2", "L3", "L0"), ("L3", "L2", "L1", "L0", "L3")])
def test_same_scenario_replay_tracks_effective_autonomy(tmp_path, monkeypatch, levels):
    service, _, _ = build_service(db_path=tmp_path / "ops.sqlite", reasoning_adapter="rules")
    analyze = service.reasoning.analyze
    calls = []

    def track_reasoning(*args, **kwargs):
        calls.append(1)
        return analyze(*args, **kwargs)

    monkeypatch.setattr(service.reasoning, "analyze", track_reasoning)
    client = TestClient(build_http(service, tmp_path))
    incidents = {}
    for level in levels:
        assert client.post("/control/autonomy", json={"level": level, "actor": "operator", "rationale": "Replay comparison"}).is_success
        response = client.post("/scenarios/A/run", json={"source": "synthetic"})
        assert response.status_code == 201
        incident = response.json()
        assert incident["autonomy_level"] == level
        assert (incident["reasoning"] is None) == (level == "L0")
        assert (incident["plan"] is None) == (level == "L0")
        history = client.get(f"/history/{incident['incident_id']}").json()
        if level in incidents:
            assert incidents[level] == (incident["incident_id"], history)
        incidents[level] = (incident["incident_id"], history)
    assert len({item[0] for item in incidents.values()}) == 4
    assert client.post("/control/autonomy", json={"level": "L3", "actor": "operator", "rationale": "Test kill switch"}).is_success
    assert client.post("/control/kill-switch", json={"active": True, "actor": "operator", "rationale": "Pause automation"}).is_success
    halted = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
    assert halted["autonomy_level"] == "L0" and halted["reasoning"] is None
    assert halted["kill_switch_active"] is True and halted["incident_id"] != incidents["L0"][0]
    assert client.post("/control/kill-switch", json={"active": False, "actor": "operator", "rationale": "Restore control"}).is_success
    resumed = client.post("/scenarios/A/run", json={"source": "synthetic"}).json()
    assert resumed["incident_id"] == incidents["L3"][0]
    assert len(calls) == 3


def test_replay_preserves_legacy_incident_only_for_its_original_mode(tmp_path):
    service, store, _ = build_service(db_path=tmp_path / "ops.sqlite", reasoning_adapter="rules")
    bundle = service.fixtures.load("A")
    legacy, events = collect_incident(bundle, service.config["slo"], service.config["policies"],
                                      service.clock_for(bundle.end), autonomy_level="L0")
    store.create(legacy, events)
    service.set_autonomy("L1", "operator", "Review proposals")
    l1 = service.run_scenario("A")
    assert l1["incident_id"] != legacy["incident_id"]
    assert l1["reasoning"] is not None
    service.set_autonomy("L0", "operator", "Observe")
    l0 = service.run_scenario("A")
    assert l0["incident_id"] == legacy["incident_id"]
    assert l0["reasoning"] is None


def test_live_counts_use_counter_deltas_even_when_traces_are_sampled():
    metrics = [
        {"name": "http_requests_total", "values": [[BASE, 1000], [BASE + 300, 2000]]},
        {"name": "http_requests_errors_total", "values": [[BASE, 400], [BASE + 300, 410]]},
    ]
    spans = [{"kind": "SERVER", "name": "/pay", "http_status": 500, "start_ns": int((BASE + 10) * 1e9)}]
    bundle = build_bundle_from_correlated("payments-api", BASE, BASE + 300, {"metrics": metrics, "spans": spans})
    slo = load_config(ROOT / "config")["slo"]
    assert evaluate(bundle, slo)["sli"]["raw"]["count"] == 1000
    assert evaluate(bundle, slo)["sli"]["raw"]["error_rate"] == pytest.approx(0.01)
    metrics[1]["values"][1][1] = 400
    bundle = build_bundle_from_correlated("payments-api", BASE, BASE + 300, {"metrics": metrics})
    assert evaluate(bundle, slo)["sli"]["raw"]["error_rate"] == 0


def test_cumulative_otlp_does_not_count_pre_window_totals():
    def metric(name, first, last):
        return {"name": name, "sum": {"aggregationTemporality": 2, "isMonotonic": True, "dataPoints": [
            {"startTimeUnixNano": str(int((BASE - 600) * 1e9)), "timeUnixNano": str(int(timestamp * 1e9)),
             "asInt": str(value)} for timestamp, value in ((BASE, first), (BASE + 300, last))
        ]}}
    payload = {"resourceMetrics": [{"scopeMetrics": [{"metrics": [
        metric("http_requests_total", 1000, 2000), metric("http_requests_errors_total", 400, 400),
    ]}]}]}
    bundle = build_bundle_from_otlp(payload)
    report = evaluate(bundle, load_config(ROOT / "config")["slo"])
    assert report["sli"]["raw"]["count"] == 1000
    assert report["sli"]["raw"]["errors"] == 0
    assert not bundle.requests


def test_git_merge_cannot_supply_deployed_change_and_partial_ingest_is_atomic(tmp_path):
    service, store, _ = build_service(db_path=tmp_path / "ops.sqlite")
    timestamp = datetime.fromtimestamp(BASE, UTC).isoformat()
    change = {"object_kind": "DestinationRule", "object_name": "ledger", "merged_at": timestamp, "source": "git"}
    assert not service.record_change_event(change).get("synced_at")
    end = datetime.fromtimestamp(BASE + 300, UTC).isoformat()
    assert store.list_change_events(timestamp, end) == []
    with pytest.raises(CommandError, match="synced_at"):
        service.ingest_otlp_incident({"resourceSpans": []}, service="payments-api", changes=[
            {**change, "source": "manual", "synced_at": timestamp},
            {**change, "source": "manual", "synced_at": "invalid"},
        ])
    assert store.list_change_events(timestamp, end) == []


def test_same_commit_has_separate_staging_and_production_rollouts(tmp_path):
    service, store, _ = build_service(db_path=tmp_path / "ops.sqlite")
    start = datetime.fromtimestamp(BASE, UTC)
    sha = "abcd1234" * 5
    change = {"object_kind": "DestinationRule", "object_name": "ledger", "namespace": "payments"}
    service.record_change_event({**change, "commit_sha": sha, "source": "git", "merged_at": start.isoformat()})
    for env, minutes in [("staging", 1), ("production", 10)]:
        service.record_gitops_sync(sha, (start + timedelta(minutes=minutes)).isoformat(), argocd_app=env,
                                   fallback_events=[{**change, "environment": env}])
    [staging] = store.list_change_events(start.isoformat(), (start + timedelta(minutes=5)).isoformat())
    assert staging["argocd_app"] == "staging"
    assert staging["synced_at"] == (start + timedelta(minutes=1)).isoformat()
    end = (start + timedelta(minutes=20)).isoformat()
    all_rollouts = store.list_change_events(start.isoformat(), end)
    assert {item["environment"] for item in all_rollouts} == {"staging", "production"}
    timestamp = int((BASE + 720) * 1e9)
    otlp = {"resourceSpans": [{
        "resource": {"attributes": [{"key": "deployment.environment.name", "value": {"stringValue": "staging"}}]},
        "scopeSpans": [{"spans": [{"kind": 2, "startTimeUnixNano": str(timestamp)}]}],
    }]}
    bundle = service.telemetry_ingest.build_from_otlp(otlp, service="payments-api")
    assert [item["environment"] for item in service._scoped_changes(bundle, all_rollouts)] == ["staging"]


def test_git_diff_can_add_and_remove_entire_mapping():
    before = "kind: DestinationRule\nmetadata: {name: ledger}\nspec: {host: ledger}\n"
    after = "kind: DestinationRule\nmetadata: {name: ledger}\nspec:\n  host: ledger\n  connectionPool:\n    tcp: {maxConnections: 20}\n"
    path = "spec.connectionPool.tcp.maxConnections"
    assert extract_k8s_yaml_diffs(before, after, "dr.yaml")[0]["fields"] == [
        {"field": path, "previous_value": None, "current_value": 20},
    ]
    assert extract_k8s_yaml_diffs(after, before, "dr.yaml")[0]["fields"] == [
        {"field": path, "previous_value": 20, "current_value": None},
    ]


def test_approval_uses_wall_clock_and_reopened_incident_requires_fresh_approval(tmp_path):
    service, store, _ = build_service(db_path=tmp_path / "ops.sqlite")
    opened = service.run_scenario("A")
    iid = opened["incident_id"]
    past = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    store.mutate(iid, lambda inc, _: inc.update(_approval_requested_at=past) or inc)
    assert service.check_timeout(iid)["timed_out"] is True
    store.mutate(iid, lambda inc, _: inc.update(status="AWAITING_APPROVAL") or inc)
    service.approve(iid, "operator", "approve")
    assert service.check_timeout(iid, "2099-01-01T00:00:00+00:00")["timed_out"] is False
    store.mutate(iid, lambda inc, _: inc.update(status="RESOLVED", closure={"actor": "operator"}) or inc)
    assert service.reopen(iid, "operator", "sre-oncall", "New regression")["approval"] is None
    reviewed = service.review_attribution(iid, "operator", "confirm", "Evidence checked")
    assert reviewed["status"] == "AWAITING_APPROVAL"
    assert reviewed["closure"]["actor"] == "operator"
    assert service.approve(iid, "operator", "approve")["approval"]["decision"] == "approve"


def test_tagged_synthetic_otlp_cannot_add_global_change_evidence(tmp_path):
    service, store, _ = build_service(db_path=tmp_path / "ops.sqlite")
    payload = {"resourceSpans": [{
        "resource": {"attributes": [{"key": "cha_bagan.synthetic", "value": {"boolValue": True}}]},
        "scopeSpans": [{"spans": [{"kind": 2, "startTimeUnixNano": str(int(BASE * 1e9))}]}],
    }]}
    window_start = datetime.fromtimestamp(BASE - 10, UTC).isoformat()
    window_end = datetime.fromtimestamp(BASE + 10, UTC).isoformat()
    incident = service.ingest_otlp_incident(payload, changes=[{
        "object_name": "fake-application", "object_kind": "Deployment", "synced_at": window_start,
    }])
    assert incident["provenance"]["source_profile"] == "synthetic_otlp"
    assert store.list_change_events(window_start, window_end) == []


def test_reopen_can_apply_new_approved_revision_without_reusing_previous_action(tmp_path):
    service, _, _ = build_service(db_path=tmp_path / "ops.sqlite")
    opened = service.run_scenario("A")
    iid = opened["incident_id"]
    original_plan = opened["plan"]
    service.approve(iid, "operator", "approve")
    first = service.act(iid, {"target": original_plan["target"], "revision": original_plan["revision"],
                              "idempotency_key": "first-cycle"})
    assert first["status"] == "VERIFYING"
    assert service.verify(iid, "operator")["recovery"]["verified"] is True
    assert service.close(iid, "operator")["status"] == "RESOLVED"
    service.reopen(iid, "operator", "sre-oncall", "Observed a new configuration change")
    corrected = service.review_attribution(iid, "operator", "correct", "Checked the changed connection limit", {
        "revision": "abcdef123456", "field": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
        "previous_value": 200, "current_value": 40,
    })
    assert corrected["status"] == "AWAITING_APPROVAL" and corrected["approval"] is None
    service.approve(iid, "operator", "approve")
    result = service.act(iid, {"target": corrected["plan"]["target"], "revision": "abcdef123456",
                              "idempotency_key": "second-cycle"})
    assert result["status"] == "VERIFYING"
    assert result["receipt_id"] != first["receipt_id"]


def test_cached_llm_unavailable_replay_refreshes_when_llm_recovers(tmp_path, monkeypatch):
    service, _, _ = build_service(db_path=tmp_path / "ops.sqlite", reasoning_adapter="rules")
    base_rules = service.reasoning
    calls = {"n": 0}

    class RecoveringLLM:
        mode = "llm"

        def analyze(self, bundle, baseline, slo, corrections):
            calls["n"] += 1
            fb = base_rules.analyze(bundle, baseline, slo, corrections)
            if calls["n"] == 1:
                return {**fb, "mode": "rules_fallback", "provider": "openai_compat:test", "fallback_reason": "LLM_UNAVAILABLE"}
            return {
                **fb,
                "mode": "llm",
                "provider": "openai_compat:test",
                "live_model_verified": True,
                "fallback_reason": None,
            }

    monkeypatch.setattr(service, "reasoning", RecoveringLLM())
    service.set_autonomy("L1", "operator", "Test LLM recovery")
    first = service.run_scenario("A")
    assert first["reasoning"]["mode"] == "rules_fallback"
    assert first["reasoning"]["fallback_reason"] == "LLM_UNAVAILABLE"

    second = service.run_scenario("A")
    assert second["incident_id"] == first["incident_id"]
    assert second["reasoning"]["mode"] == "llm"
    assert second["reasoning"]["live_model_verified"] is True
    assert second["reasoning"]["fallback_reason"] is None

    third = service.run_scenario("A")
    assert third["incident_id"] == first["incident_id"]
    assert calls["n"] == 2
