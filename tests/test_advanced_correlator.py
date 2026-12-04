from dataclasses import replace
from datetime import UTC, datetime, timedelta

from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.services.attribution_engine import CONNECTION_LIMIT, PENDING_LIMIT
from cha_bagan.domain.services.correlator import (
    classify_response_signals,
    correlate_advanced,
)

BASE_START = datetime(2026, 12, 3, 2, 5, 0, tzinfo=UTC)
BASE_END = BASE_START + timedelta(minutes=5)


def _bundle(
    *,
    metrics: list[dict] | None = None,
    logs: list[dict] | None = None,
    traces: list[dict] | None = None,
    changes: list[dict] | None = None,
    requests: tuple[RequestObservation, ...] = (),
    dataset_id: str = "custom-synthetic",
) -> FixtureBundle:
    return FixtureBundle(
        provenance={"source_profile": "synthetic", "dataset_id": dataset_id, "sha256": "0" * 64},
        start=BASE_START,
        end=BASE_END,
        requests=requests,
        records={
            "metric": list(metrics or []),
            "log": list(logs or []),
            "trace": list(traces or []),
            "change": list(changes or []),
        },
    )


def _assert_all_evidence_exists(bundle: FixtureBundle, result: dict) -> None:
    assert result["evidence"], "Expected non-empty evidence references"
    for ref in result["evidence"]:
        assert bundle.evidence(ref["kind"], ref["id"]) is not None, f"Missing evidence ref: {ref}"


def _pool_telemetry(caller: str = "payments-api", callee: str = "ledger-service") -> tuple[list[dict], list[dict], list[dict]]:
    ev_time = (BASE_START + timedelta(seconds=15)).isoformat()
    win_end = (BASE_START + timedelta(seconds=60)).isoformat()
    trace_id = "aaaa1111bbbb2222cccc3333dddd4444"
    metrics = [
        {
            "id": "MET-CX-01",
            "name": "upstream_cx_overflow",
            "labels": {"reporter": "source", "caller": caller, "callee": callee},
            "window_start": BASE_START.isoformat(),
            "window_end": win_end,
            "value": 180,
        },
        {
            "id": "MET-PEND-01",
            "name": "upstream_rq_pending_overflow",
            "labels": {"reporter": "source", "caller": caller, "callee": callee},
            "window_start": BASE_START.isoformat(),
            "window_end": win_end,
            "value": 4200,
        },
    ]
    logs = [
        {
            "id": "LOG-UO-01",
            "trace_id": trace_id,
            "timestamp": ev_time,
            "service": caller,
            "peer_service": callee,
            "reporter": "source",
            "http_status": 503,
            "response_flags": "UO",
            "message": "outbound proxy 503 RESPONSE_FLAGS=UO",
        }
    ]
    traces = [
        {
            "id": "TRC-CLIENT-01",
            "trace_id": trace_id,
            "span_id": "1111222233334444",
            "timestamp": ev_time,
            "service": caller,
            "span_kind": "CLIENT",
            "status_code": "ERROR",
            "attributes": {"peer.service": callee, "http.response.status_code": 503},
        }
    ]
    return metrics, logs, traces


def _pool_commit(
    *,
    sha: str,
    callee: str = "ledger-service",
    object_name: str = "ledger-service",
    age: timedelta = timedelta(minutes=4),
    author: str = "mesh-engineer",
    merger: str = "platform-lead",
    actor_type: str = "human",
    service_account: str = "argocd-sync-sa",
    bot: str | None = None,
) -> list[dict]:
    synced = BASE_START - age
    merged = synced - timedelta(minutes=1)
    committed = merged - timedelta(minutes=1)
    base = {
        "repository": "mesh/config",
        "path": f"mesh/{object_name}.yaml",
        "source": "git",
        "object_kind": "DestinationRule",
        "object_name": object_name,
        "namespace": "payments",
        "host": callee,
        "commit_sha": sha,
        "author": author,
        "merger": merger,
        "actor_type": actor_type,
        "service_account": service_account,
        "committed_at": committed.isoformat(),
        "merged_at": merged.isoformat(),
        "synced_at": synced.isoformat(),
        "message": "Tighten connection pool limits",
    }
    if bot is not None:
        base["bot"] = bot
    return [
        {**base, "id": f"CHG-{sha}-CX", "field": CONNECTION_LIMIT, "previous_value": 200, "current_value": 20},
        {**base, "id": f"CHG-{sha}-PQ", "field": PENDING_LIMIT, "previous_value": 100, "current_value": 10},
    ]


def test_classify_response_signals_covers_all_r10_classes():
    bundle = _bundle(
        logs=[
            # Ignored (< 400)
            {
                "id": "LOG-OK", "service": "payments-api", "peer_service": "ledger-service",
                "reporter": "source", "http_status": 200, "response_flags": "-",
            },
            # UO + source -> mesh_pool_overflow
            {
                "id": "LOG-UO", "service": "payments-api", "peer_service": "ledger-service",
                "reporter": "source", "http_status": 503, "response_flags": "UO",
            },
            # RL + 429 -> local_rate_limit
            {
                "id": "LOG-RL", "service": "payments-api", "peer_service": None,
                "reporter": "source", "http_status": 429, "response_flags": "RL",
            },
            # UT + 504 -> upstream_timeout
            {
                "id": "LOG-UT", "service": "payments-api", "peer_service": "ledger-service",
                "reporter": "source", "http_status": 504, "response_flags": "UT",
            },
            # UH + source -> outlier_ejection
            {
                "id": "LOG-UH", "service": "payments-api", "peer_service": "ledger-service",
                "reporter": "source", "http_status": 503, "response_flags": "UH",
            },
            # 5xx + "-" at both source and destination for same callee/trace -> upstream_application_or_dependency_5xx
            {
                "id": "LOG-503-SRC", "trace_id": "t-dep-1", "service": "payments-api",
                "peer_service": "ledger-service", "reporter": "source", "http_status": 503, "response_flags": "-",
            },
            {
                "id": "LOG-503-DST", "trace_id": "t-dep-1", "service": "ledger-service",
                "peer_service": None, "reporter": "destination", "http_status": 503, "response_flags": "",
            },
            # 5xx at source only (no destination counterpart) -> unclassified_error
            {
                "id": "LOG-503-SOLO", "trace_id": "t-solo", "service": "payments-api",
                "peer_service": "fx-rates", "reporter": "source", "http_status": 503, "response_flags": "-",
            },
            # UO at destination (not source) -> unclassified_error
            {
                "id": "LOG-UO-DST", "service": "ledger-service", "peer_service": None,
                "reporter": "destination", "http_status": 503, "response_flags": "UO",
            },
        ]
    )

    classified = classify_response_signals(bundle)
    by_id = {row["log_id"]: row for row in classified}
    assert "LOG-OK" not in by_id
    assert by_id["LOG-UO"]["classification"] == "mesh_pool_overflow"
    assert by_id["LOG-RL"]["classification"] == "local_rate_limit"
    assert by_id["LOG-UT"]["classification"] == "upstream_timeout"
    assert by_id["LOG-UH"]["classification"] == "outlier_ejection"
    assert by_id["LOG-503-SRC"]["classification"] == "upstream_application_or_dependency_5xx"
    assert by_id["LOG-503-DST"]["classification"] == "upstream_application_or_dependency_5xx"
    assert by_id["LOG-503-SOLO"]["classification"] == "unclassified_error"
    assert by_id["LOG-UO-DST"]["classification"] == "unclassified_error"
    expected_keys = {"log_id", "service", "peer_service", "reporter", "http_status", "response_flags", "classification"}
    assert all(set(row) == expected_keys for row in classified)


def test_scenario_i_two_changes_six_minutes_apart_ranks_by_mechanism_with_discriminator():
    metrics, logs, traces = _pool_telemetry()
    # App deploy landed MORE RECENTLY (2m before onset) vs pool commit (8m before onset -> 6m apart)
    app_deploy = {
        "id": "CHG-APP-01",
        "source": "git",
        "object_kind": "Deployment",
        "object_name": "ledger-service",
        "namespace": "payments",
        "commit_sha": "de9104a",
        "author": "dev-alice",
        "merger": "release-bot",
        "actor_type": "bot",
        "bot": "release-bot",
        "service_account": "cd-deployer-sa",
        "committed_at": (BASE_START - timedelta(minutes=3)).isoformat(),
        "merged_at": (BASE_START - timedelta(minutes=2, seconds=30)).isoformat(),
        "synced_at": (BASE_START - timedelta(minutes=2)).isoformat(),
        "message": "deploy ledger-service v4.12.0",
    }
    pool_changes = _pool_commit(
        sha="a41f9c2",
        age=timedelta(minutes=8),
        author="sre-rahim",
        merger="lead-nadia",
        actor_type="human",
        service_account="argocd-controller-sa",
    )
    bundle = _bundle(metrics=metrics, logs=logs, traces=traces, changes=[app_deploy, *pool_changes])

    res = correlate_advanced(bundle)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "mesh_config"
    assert res["revision"] == "a41f9c2"
    assert res["object_kind"] == "DestinationRule"
    assert res["object_name"] == "ledger-service"
    assert "UO" in res["discriminator"]
    assert "reporter=source" in res["discriminator"]
    assert "SERVER span" in res["discriminator"]

    assert len(res["candidates"]) == 2
    top, runner_up = res["candidates"]
    assert top["commit_sha"] == "a41f9c2"
    assert top["mechanism_match"] is True
    assert top["author"] == "sre-rahim"
    assert top["merger"] == "lead-nadia"
    assert top["actor_type"] == "human"
    assert top["service_account"] == "argocd-controller-sa"

    assert runner_up["commit_sha"] == "de9104a"
    assert runner_up["mechanism_match"] is False
    assert runner_up["author"] == "dev-alice"
    assert runner_up["merger"] == "release-bot"
    assert runner_up["actor_type"] == "bot"
    assert runner_up["service_account"] == "cd-deployer-sa"

    assert any("de9104a" in line and "UO" in line for line in res["ruled_out"])
    assert res["sources_searched"] == ["git", "gitops", "k8s_audit", "feature_flag"]
    assert any(s["classification"] == "mesh_pool_overflow" for s in res["signal_classifications"])
    _assert_all_evidence_exists(bundle, res)


def test_scenario_j_delayed_effect_3h_old_pool_commit_beats_5m_old_innocent_commit():
    metrics, logs, traces = _pool_telemetry()
    old_pool = _pool_commit(sha="old3h01", age=timedelta(hours=3))
    recent_innocent = {
        "id": "CHG-REC-01",
        "source": "git",
        "object_kind": "ConfigMap",
        "object_name": "fx-rates-logging",
        "namespace": "payments",
        "commit_sha": "new5m99",
        "author": "ops-tariq",
        "merger": "ops-tariq",
        "actor_type": "human",
        "service_account": "gitops-sa",
        "committed_at": (BASE_START - timedelta(minutes=7)).isoformat(),
        "merged_at": (BASE_START - timedelta(minutes=6)).isoformat(),
        "synced_at": (BASE_START - timedelta(minutes=5)).isoformat(),
        "field": "data.log_level",
        "previous_value": "INFO",
        "current_value": "WARN",
        "message": "Adjust log verbosity on fx-rates",
    }
    bundle = _bundle(metrics=metrics, logs=logs, traces=traces, changes=[recent_innocent, *old_pool])

    res = correlate_advanced(bundle)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "mesh_config"
    assert res["revision"] == "old3h01"
    assert [c["commit_sha"] for c in res["candidates"]] == ["old3h01", "new5m99"]
    assert res["candidates"][0]["mechanism_match"] is True
    assert res["candidates"][1]["mechanism_match"] is False
    assert any("new5m99" in line and "did not alter failing path or pool limits" in line for line in res["ruled_out"])
    _assert_all_evidence_exists(bundle, res)


def test_scenario_k_change_outside_git_attributes_non_git_and_lists_all_four_sources():
    failing_reqs = (
        RequestObservation(
            raw_id="REQ-00001", scoped_id="synthetic:K:REQ-00001", timestamp=BASE_START,
            route="/v1/payments/charge", service="payments-api", outcome="error",
            attempt_number=1, is_canary=False, mesh_rejected=False, latency_ms=110.0,
        ),
    )
    flag_change = {
        "id": "CHG-FF-01",
        "source": "feature_flag",
        "object_kind": "FeatureFlag",
        "object_name": "strict_ledger_validation",
        "service": "payments-api",
        "route": "/v1/payments/charge",
        "namespace": "payments",
        "author": "pm-sadia",
        "actor_type": "human",
        "service_account": "flagd-controller",
        "applied_at": (BASE_START - timedelta(minutes=3)).isoformat(),
        "field": "flags.strict_ledger_validation.enabled",
        "previous_value": False,
        "current_value": True,
    }
    cm_change = {
        "id": "CHG-K8S-01",
        "source": "k8s_audit",
        "object_kind": "ConfigMap",
        "object_name": "payments-api-runtime",
        "service": "payments-api",
        "namespace": "payments",
        "author": "oncall-karim",
        "actor_type": "human",
        "service_account": "kubectl-admin",
        "synced_at": (BASE_START - timedelta(minutes=6)).isoformat(),
        "field": "data.upstream_timeout_ms",
        "previous_value": "5000",
        "current_value": "100",
    }
    logs = [
        {
            "id": "LOG-K-01",
            "trace_id": "t-k-1",
            "timestamp": (BASE_START + timedelta(seconds=5)).isoformat(),
            "service": "payments-api",
            "peer_service": "ledger-service",
            "route": "/v1/payments/charge",
            "reporter": "source",
            "http_status": 500,
            "response_flags": "-",
            "message": "strict ledger validation rejected charge payload",
        }
    ]
    traces = [
        {
            "id": "TRC-K-01",
            "trace_id": "t-k-1",
            "span_id": "aaaabbbbccccdddd",
            "timestamp": (BASE_START + timedelta(seconds=5)).isoformat(),
            "service": "payments-api",
            "span_kind": "SERVER",
            "status_code": "ERROR",
            "attributes": {"http.route": "/v1/payments/charge", "http.response.status_code": 500},
        }
    ]
    bundle = _bundle(logs=logs, traces=traces, changes=[cm_change, flag_change], requests=failing_reqs)

    res = correlate_advanced(bundle)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "non_git_change"
    assert res["change_source"] == "feature_flag"
    assert res["change"]["id"] == "CHG-FF-01"
    assert res["sources_searched"] == ["git", "gitops", "k8s_audit", "feature_flag"]
    assert len(res["candidates"]) == 2
    assert {c["source"] for c in res["candidates"]} == {"feature_flag", "k8s_audit"}
    assert all(c["mechanism_match"] is True for c in res["candidates"])
    _assert_all_evidence_exists(bundle, res)

    # Also attributes cleanly to k8s_audit ConfigMap alone and rules out unrelated Git change
    unrelated_git = {
        "id": "CHG-GIT-UNREL",
        "source": "git",
        "object_kind": "Deployment",
        "object_name": "notification-service",
        "commit_sha": "abc1234",
        "synced_at": (BASE_START - timedelta(minutes=1)).isoformat(),
    }
    k8s_only = _bundle(logs=logs, traces=traces, changes=[unrelated_git, cm_change], requests=failing_reqs)
    res_k8s = correlate_advanced(k8s_only)
    assert res_k8s is not None
    assert res_k8s["cause_type"] == "non_git_change"
    assert res_k8s["change_source"] == "k8s_audit"
    assert res_k8s["object_name"] == "payments-api-runtime"
    assert any("notification-service" in line for line in res_k8s["ruled_out"])


def test_scenario_l_cause_outside_mesh_exonerates_mesh_and_names_db_dependency():
    metrics = [
        {
            "id": "MET-DB-01",
            "name": "db_connection_pool_saturation",
            "labels": {
                "service": "ledger-service",
                "dependency": "ledger-postgres-primary",
                "namespace": "payments",
            },
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 0.98,
        }
    ]
    logs = [
        {
            "id": "LOG-L-SRC",
            "trace_id": "trace-l-1",
            "timestamp": (BASE_START + timedelta(seconds=10)).isoformat(),
            "service": "payments-api",
            "peer_service": "ledger-service",
            "reporter": "source",
            "http_status": 503,
            "response_flags": "-",
            "message": "upstream returned 503 without proxy overflow",
        },
        {
            "id": "LOG-L-DST",
            "trace_id": "trace-l-1",
            "timestamp": (BASE_START + timedelta(seconds=10)).isoformat(),
            "service": "ledger-service",
            "peer_service": "ledger-postgres-primary",
            "reporter": "destination",
            "http_status": 503,
            "response_flags": "-",
            "message": "SQLSTATE 53300 connection pool exhausted",
        },
    ]
    traces = [
        {
            "id": "TRC-L-CLI",
            "trace_id": "trace-l-1",
            "span_id": "1000200030004000",
            "timestamp": (BASE_START + timedelta(seconds=10)).isoformat(),
            "service": "payments-api",
            "span_kind": "CLIENT",
            "status_code": "ERROR",
            "attributes": {"peer.service": "ledger-service", "http.response.status_code": 503},
        },
        {
            "id": "TRC-L-SRV",
            "trace_id": "trace-l-1",
            "span_id": "5000600070008000",
            "timestamp": (BASE_START + timedelta(seconds=10)).isoformat(),
            "service": "ledger-service",
            "span_kind": "SERVER",
            "status_code": "ERROR",
            "attributes": {"http.response.status_code": 503},
        },
    ]
    bundle = _bundle(metrics=metrics, logs=logs, traces=traces)

    res = correlate_advanced(bundle)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "external_dependency"
    assert res["object_kind"] == "Dependency"
    assert res["object_name"] == "ledger-postgres-primary"
    assert res["mesh_exonerated"] is True
    assert res["fields"] == []
    assert res["change"] is None
    assert any("source" in line and "destination" in line and "UO" in line for line in res["ruled_out"])
    assert all(
        item["classification"] == "upstream_application_or_dependency_5xx"
        for item in res["signal_classifications"]
    )
    _assert_all_evidence_exists(bundle, res)


def test_scenario_n_gray_failure_attributes_slow_pod_with_green_probes_and_route_blast_radius():
    metrics = [
        {
            "id": "MET-P99-FAST",
            "name": "pod_request_duration_p99_ms",
            "labels": {"service": "ledger-service", "namespace": "payments", "pod": "ledger-service-fast-1"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 42.0,
        },
        {
            "id": "MET-P99-SLOW",
            "name": "pod_request_duration_p99_ms",
            "labels": {"service": "ledger-service", "namespace": "payments", "pod": "ledger-service-slow-7"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 890.0,
        },
        {
            "id": "MET-RDY-FAST",
            "name": "kube_pod_status_ready",
            "labels": {"service": "ledger-service", "namespace": "payments", "pod": "ledger-service-fast-1"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 1,
        },
        {
            "id": "MET-RDY-SLOW",
            "name": "kube_pod_status_ready",
            "labels": {"service": "ledger-service", "namespace": "payments", "pod": "ledger-service-slow-7"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 1,
        },
    ]
    slo_report = {"sli": {"service": "payments-api", "edge": {"count": 30_000, "errors": 0, "availability": 1.0}}}
    latency_report = {
        "fired": True,
        "threshold_ms": 250.0,
        "breaching_routes": ["/v1/payments/charge", "/v1/payments/capture"],
    }
    bundle = _bundle(metrics=metrics)

    res = correlate_advanced(bundle, slo_report=slo_report, latency_report=latency_report)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "gray_failure"
    assert res["object_kind"] == "Pod"
    assert res["object_name"] == "ledger-service-slow-7"
    assert res["breaching_routes"] == ["/v1/payments/charge", "/v1/payments/capture"]
    assert res["probes_healthy"] is True
    assert any("availability" in line.lower() for line in res["ruled_out"])
    assert any("readiness probe" in line.lower() or "kube_pod_status_ready" in line for line in res["ruled_out"])
    _assert_all_evidence_exists(bundle, res)

    # Works with slo_report=None, and declines gray_failure when availability errors > 0
    assert correlate_advanced(bundle, latency_report=latency_report)["cause_type"] == "gray_failure"
    burning_slo = {"sli": {"service": "payments-api", "edge": {"count": 30_000, "errors": 500}}}
    bundle_with_span = _bundle(
        metrics=metrics,
        traces=[
            {
                "id": "TRC-N-01",
                "trace_id": "trace-n-1",
                "span_id": "1234567890abcdef",
                "timestamp": (BASE_START + timedelta(seconds=10)).isoformat(),
                "service": "ledger-service",
                "span_kind": "SERVER",
                "status_code": "OK",
                "attributes": {"pod": "ledger-service-slow-7", "http.response.status_code": 200},
            }
        ],
    )
    assert correlate_advanced(bundle_with_span, slo_report=burning_slo, latency_report=latency_report) is None


def _alert_storm_bundle(prefix: str = "svc", root_name: str = "core-ledger") -> FixtureBundle:
    # 22 total services: 1 root + 4 mid-tier + 10 edge firing = 15 alerting; 7 healthy services
    mids = [f"{prefix}-mid-{i}" for i in range(1, 5)]
    edges = [f"{prefix}-edge-{i}" for i in range(1, 11)]
    healthy = [f"{prefix}-ok-{i}" for i in range(1, 8)]
    firing = [root_name, *mids, *edges]

    metrics: list[dict] = []
    for idx, svc in enumerate(firing):
        metrics.append({
            "id": f"MET-ALERT-FIRE-{idx}",
            "name": "service_alert_firing",
            "labels": {"service": svc, "namespace": "prod"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 1,
        })
    for idx, svc in enumerate(healthy):
        metrics.append({
            "id": f"MET-ALERT-OK-{idx}",
            "name": "service_alert_firing",
            "labels": {"service": svc, "namespace": "prod"},
            "window_start": BASE_START.isoformat(),
            "window_end": BASE_END.isoformat(),
            "value": 0,
        })

    edge_idx = 0
    for mid in mids:
        metrics.append({
            "id": f"MET-EDGE-{edge_idx}",
            "name": "service_dependency_edge",
            "labels": {"caller": mid, "callee": root_name},
            "value": 1,
        })
        edge_idx += 1
    for i, edge in enumerate(edges):
        target_mid = mids[i % len(mids)]
        metrics.append({
            "id": f"MET-EDGE-{edge_idx}",
            "name": "service_dependency_edge",
            "labels": {"caller": edge, "callee": target_mid},
            "value": 1,
        })
        edge_idx += 1
    for ok in healthy:
        metrics.append({
            "id": f"MET-EDGE-{edge_idx}",
            "name": "service_dependency_edge",
            "labels": {"caller": root_name, "callee": ok},
            "value": 1,
        })
        edge_idx += 1

    return _bundle(metrics=metrics)


def test_scenario_o_alert_storm_collapses_15_of_22_services_to_one_root():
    bundle = _alert_storm_bundle(prefix="fin", root_name="ledger-core")
    res = correlate_advanced(bundle)
    assert res is not None
    assert res["status"] == "ATTRIBUTED"
    assert res["cause_type"] == "alert_storm_root"
    assert res["object_kind"] == "Service"
    assert res["object_name"] == "ledger-core"
    assert res["collapsed_alerts"] == 15
    assert len(res["affected_services"]) == 15
    assert "ledger-core" in res["affected_services"]
    assert all(not svc.startswith("fin-ok-") for svc in res["affected_services"])
    assert any("ledger-core" in line and "cascading" in line.lower() for line in res["ruled_out"])
    _assert_all_evidence_exists(bundle, res)

    # Dynamic topology check with completely renamed services + labels.callee encoding
    renamed_bundle = _alert_storm_bundle(prefix="zeta", root_name="vault-engine-x9")
    res_renamed = correlate_advanced(renamed_bundle)
    assert res_renamed is not None
    assert res_renamed["object_name"] == "vault-engine-x9"
    assert res_renamed["collapsed_alerts"] == 15

    # Also works when edges come from labels.callee without service_dependency_edge metrics
    inline_bundle = _bundle(
        metrics=[
            {"id": "M1", "name": "service_alert_firing", "labels": {"service": "front-a", "callee": "mid-b"}, "value": 1},
            {"id": "M2", "name": "service_alert_firing", "labels": {"service": "mid-b", "callee": "deep-c"}, "value": 1},
            {"id": "M3", "name": "service_alert_firing", "labels": {"service": "deep-c"}, "value": 1},
        ]
    )
    res_inline = correlate_advanced(inline_bundle)
    assert res_inline is not None
    assert res_inline["object_name"] == "deep-c"
    assert res_inline["collapsed_alerts"] == 3


def test_scenario_p_blind_spot_returns_calibrated_needs_review_with_gaps_and_question():
    partial_log = {
        "id": "LOG-P-01",
        "trace_id": "missing-trace-001",
        "timestamp": (BASE_START + timedelta(seconds=20)).isoformat(),
        "service": "payments-api",
        "peer_service": "ledger-service",
        "reporter": "source",
        "http_status": 503,
        "response_flags": "UO",
        "message": "partial proxy error before scrape outage",
    }
    rewritten_change = {
        "id": "CHG-P-RW",
        "source": "git",
        "object_kind": "DestinationRule",
        "object_name": "ledger-service",
        "commit_sha": "forcepush01",
        "history_rewritten": True,
    }
    bundle = _bundle(logs=[partial_log], traces=[], changes=[rewritten_change])
    gap_report = {"has_gap": True, "gap_seconds": 180}

    res = correlate_advanced(bundle, gap_report=gap_report)
    assert res is not None
    assert res["status"] == "NEEDS_REVIEW"
    assert res["cause_type"] == "insufficient_evidence"
    assert any("180s" in g and "scrape gap" in g.lower() for g in res["gaps"])
    assert any("trace" in g.lower() for g in res["gaps"])
    assert any("rewritten" in g.lower() for g in res["gaps"])
    assert res["operator_question"].endswith("?")
    _assert_all_evidence_exists(bundle, res)
    assert {ref["id"] for ref in res["evidence"]} == {"LOG-P-01", "CHG-P-RW"}

    # Also supports detect_scrape_gap's max_missing_seconds / gap_windows format
    r8_gap_report = {
        "has_gap": True,
        "max_missing_seconds": 90,
        "gap_windows": [{"start": BASE_START.isoformat(), "end": BASE_END.isoformat(), "duration_seconds": 90}],
    }
    res_r8_gap = correlate_advanced(bundle, gap_report=r8_gap_report)
    assert res_r8_gap is not None
    assert res_r8_gap["status"] == "NEEDS_REVIEW"
    assert any("90s" in g and "scrape gap" in g.lower() for g in res_r8_gap["gaps"])

    # Without gap_report: empty traces + rewritten history + errors > 0 still returns calibrated NEEDS_REVIEW
    res_no_gap_report = correlate_advanced(bundle)
    assert res_no_gap_report is not None
    assert res_no_gap_report["status"] == "NEEDS_REVIEW"
    assert res_no_gap_report["cause_type"] == "insufficient_evidence"
    assert any("rewritten" in g.lower() for g in res_no_gap_report["gaps"])
    assert any("trace" in g.lower() for g in res_no_gap_report["gaps"])

    # Empty traces + missing changes while errors > 0 also returns calibrated NEEDS_REVIEW
    missing_all = _bundle(logs=[partial_log], traces=[], changes=[])
    res_missing = correlate_advanced(missing_all)
    assert res_missing is not None
    assert res_missing["status"] == "NEEDS_REVIEW"
    assert res_missing["cause_type"] == "insufficient_evidence"
    assert any("trace" in g.lower() for g in res_missing["gaps"])
    assert any("change" in g.lower() for g in res_missing["gaps"])
    assert res_missing["operator_question"].endswith("?")


def test_data_driven_mutation_renamed_services_and_reversed_record_order():
    # 1. Scenario I/J with renamed caller/callee and reversed record lists
    metrics, logs, traces = _pool_telemetry(caller="checkout-gw", callee="settlement-core")
    pool_changes = _pool_commit(
        sha="pool777", callee="settlement-core", object_name="settlement-pool-dr", age=timedelta(hours=3)
    )
    innocent = {
        "id": "CHG-INNOCENT-9",
        "source": "git",
        "object_kind": "Deployment",
        "object_name": "checkout-gw",
        "commit_sha": "app888",
        "author": "eng-z",
        "synced_at": (BASE_START - timedelta(minutes=2)).isoformat(),
        "message": "deploy checkout-gw v9",
    }
    fwd = _bundle(metrics=metrics, logs=logs, traces=traces, changes=[*pool_changes, innocent])
    rev = replace(fwd, records={k: list(reversed(v)) for k, v in fwd.records.items()})

    res_fwd = correlate_advanced(fwd)
    res_rev = correlate_advanced(rev)
    assert res_fwd is not None and res_rev is not None
    assert res_fwd["caller"] == res_rev["caller"] == "checkout-gw"
    assert res_fwd["callee"] == res_rev["callee"] == "settlement-core"
    assert res_fwd["object_name"] == res_rev["object_name"] == "settlement-pool-dr"
    assert res_fwd["revision"] == res_rev["revision"] == "pool777"
    assert [c["commit_sha"] for c in res_fwd["candidates"]] == [c["commit_sha"] for c in res_rev["candidates"]]
    assert res_fwd["evidence"] == res_rev["evidence"]

    # 2. Alert storm with reversed records yields identical root and affected list
    storm_fwd = _alert_storm_bundle(prefix="omega", root_name="billing-vault")
    storm_rev = replace(storm_fwd, records={k: list(reversed(v)) for k, v in storm_fwd.records.items()})
    assert correlate_advanced(storm_fwd)["object_name"] == "billing-vault"
    assert correlate_advanced(storm_rev)["object_name"] == "billing-vault"
    assert correlate_advanced(storm_fwd)["affected_services"] == correlate_advanced(storm_rev)["affected_services"]
    assert correlate_advanced(storm_fwd)["evidence"] == correlate_advanced(storm_rev)["evidence"]

    # 3. External dependency with renamed service & DB + reversed records
    ext_fwd = _bundle(
        metrics=[
            {
                "id": "M-DB-X",
                "name": "db_connection_pool_active",
                "labels": {"service": "cards-api", "dependency": "cards-cockroachdb", "saturated": True},
                "value": 100,
            }
        ],
        logs=[
            {
                "id": "L-X-1", "trace_id": "tx-1", "service": "edge-gw", "peer_service": "cards-api",
                "reporter": "source", "http_status": 503, "response_flags": "-",
            },
            {
                "id": "L-X-2", "trace_id": "tx-1", "service": "cards-api",
                "reporter": "destination", "http_status": 503, "response_flags": "-",
            },
        ],
    )
    ext_rev = replace(ext_fwd, records={k: list(reversed(v)) for k, v in ext_fwd.records.items()})
    assert correlate_advanced(ext_fwd)["object_name"] == "cards-cockroachdb"
    assert correlate_advanced(ext_rev)["object_name"] == "cards-cockroachdb"
    assert correlate_advanced(ext_fwd)["mesh_exonerated"] is True
    assert correlate_advanced(ext_rev)["evidence"] == correlate_advanced(ext_fwd)["evidence"]


def test_standard_scenarios_a_through_h_return_none(tmp_path):
    seed_datasets(tmp_path, seed=20261203)
    catalog = FixtureCatalog(tmp_path)
    for scenario in ("A", "B", "C", "D", "E", "F", "G", "H"):
        bundle = catalog.load(scenario)
        assert correlate_advanced(bundle) is None, f"Baseline scenario {scenario} should defer to standard engine"
