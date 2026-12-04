from dataclasses import replace
from random import Random

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.config_loader import load_config
from cha_bagan.composition.container import build_app
from cha_bagan.domain.services.attribution_engine import attribute
from cha_bagan.domain.services.slo_evaluator import evaluate


@pytest.fixture(scope="module")
def bh_data(tmp_path_factory):
    directory = tmp_path_factory.mktemp("bh-fixtures")
    seed_datasets(directory, seed=20261203)
    return directory


@pytest.fixture(scope="module")
def bh_catalog(bh_data):
    return FixtureCatalog(bh_data)


@pytest.fixture
def bh_api(bh_data, tmp_path):
    db = tmp_path / "bh.sqlite"
    with TestClient(build_app(data_dir=bh_data, db_path=db)) as client:
        yield client, db


def _run(client: TestClient, scenario: str) -> dict:
    resp = client.post(f"/scenarios/{scenario}/run", json={"source": "synthetic"})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_scenario_b_corrected_canary_math_and_separate_canary_health(bh_catalog, bh_api):
    # §17 Erratum 1: 4,242 failing canary + 18/25,758 stable (0.07% error, ~0.7x burn) = 4,260/30,000 (14.2%)
    bundle = bh_catalog.load("B")
    res = evaluate(bundle, load_config()["slo"])
    sli = res["sli"]
    assert sli["raw"]["count"] == 30_000
    assert sli["raw"]["errors"] == 4_260
    assert sli["raw"]["error_rate"] == pytest.approx(0.142)
    assert sli["edge"]["count"] == 25_758
    assert sli["edge"]["errors"] == 18
    assert sli["edge"]["error_rate"] == pytest.approx(18 / 25_758, rel=1e-4)
    assert sli["edge"]["availability"] == pytest.approx(25_740 / 25_758, rel=1e-4)
    assert sli["metric_edge"] == sli["edge"]
    assert res["burn"][0]["short"]["rate"] == pytest.approx((18 / 25_758) / 0.001, rel=1e-3)
    assert res["burn"][0]["fired"] is False
    assert sli["canary_health"]["count"] == 4_242
    assert sli["canary_health"]["errors"] == 4_242
    assert sli["canary_health"]["error_rate"] == pytest.approx(1.0)

    client, _ = bh_api
    inc = _run(client, "B")
    assert inc["severity"] == "SEV-2"
    assert inc["attributed_cause"]["status"] == "ATTRIBUTED"
    assert inc["attributed_cause"]["cause_type"] == "canary_fault"
    assert inc["attributed_cause"]["object_name"] == "payments-api"


def test_scenario_c_local_rate_limiter_shed_excluded_and_reported(bh_catalog, bh_api):
    # 30% (9,000/30,000) local limiter 429 RL shed, healthy upstream
    bundle = bh_catalog.load("C")
    res = evaluate(bundle, load_config()["slo"])
    sli = res["sli"]
    assert sli["raw"]["count"] == 30_000
    assert sli["exclusions"]["mesh_rejected"]["count"] == 9_000
    assert sli["edge"]["count"] == 21_000
    assert sli["edge"]["errors"] == 0
    assert sli["edge"]["availability"] == pytest.approx(1.0)
    assert sli["exclusions"]["mesh_rejected"]["without_rule"]["error_rate"] == pytest.approx(0.30)
    assert sli["rate_limit_shed"]["count"] == 9_000
    assert sli["rate_limit_shed"]["share"] == pytest.approx(0.30)
    assert sli["metric_edge"] == sli["edge"]

    client, _ = bh_api
    inc = _run(client, "C")
    assert inc["severity"] == "SEV-2"
    assert inc["attributed_cause"]["status"] == "ATTRIBUTED"
    assert inc["attributed_cause"]["cause_type"] == "rate_limit_shed"
    assert inc["attributed_cause"]["ruled_out"]


def test_scenario_d_corrected_retry_amplification_and_unique_budget(bh_catalog, bh_api):
    # §17 Erratum 4: 32,400 attempts, 3,600 failed attempts (11.11%), 1,200/30,000 unique failed (4%),
    # 3 attempts per failed req, 2,400 retries, load amplification = 32,400 / 30,000 = 1.08x
    bundle = bh_catalog.load("D")
    res = evaluate(bundle, load_config()["slo"])
    sli = res["sli"]
    impact = res["impact"]
    assert sli["raw"]["count"] == 32_400
    assert sli["raw"]["errors"] == 3_600
    assert sli["raw"]["error_rate"] == pytest.approx(3_600 / 32_400, rel=1e-4)
    assert sli["edge"]["count"] == 30_000
    assert sli["edge"]["errors"] == 1_200
    assert sli["edge"]["error_rate"] == pytest.approx(0.04)
    assert sli["metric_edge"] == sli["edge"]
    assert impact["retry_attempts"] == 2_400
    assert impact["attempts_per_failed_request"] == pytest.approx(3.0)
    assert impact["load_amplification_factor"] == pytest.approx(1.08)
    # Budget charged ONLY on 1,200 unique user failures, not 3,600 attempts
    assert res["budget"]["observed_failures"] == 1_200

    client, _ = bh_api
    inc = _run(client, "D")
    assert inc["impact"]["load_amplification_factor"] == pytest.approx(1.08)
    assert inc["budget"]["observed_failures"] == 1_200


def test_scenario_f_recent_human_22m_and_emergency_holds_for_approval(bh_api):
    client, _ = bh_api
    inc = _run(client, "F")
    decision = inc["safety_decision"]
    assert inc["status"] == "AWAITING_APPROVAL"
    assert "human_recency" in decision["approval_guards"]
    assert "emergency_record" in decision["approval_guards"]
    assert "22 min" in decision["reason"]
    assert "EMERGENCY-" in decision["reason"]
    blocked = client.post(
        f"/incidents/{inc['incident_id']}/actions",
        json={"target": inc["plan"]["target"], "revision": inc["plan"]["revision"], "idempotency_key": "k-f"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "APPROVAL_REQUIRED"


def test_scenario_g_gitops_self_heal_conflict_refuses_and_escalates(bh_api):
    client, _ = bh_api
    inc = _run(client, "G")
    assert inc["status"] == "ESCALATED"
    assert inc["safety_decision"]["refusing_guard"] == "self_heal_ownership"
    assert "Argo CD" in inc["safety_decision"]["reason"]
    blocked = client.post(
        f"/incidents/{inc['incident_id']}/actions",
        json={"target": inc["plan"]["target"], "revision": inc["plan"]["revision"], "idempotency_key": "k-g"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["guard"] == "self_heal_ownership"


def test_scenario_h_failed_remediation_escalates_and_platform_stays_readable(bh_api):
    client, _ = bh_api
    inc = _run(client, "H")
    iid = inc["incident_id"]
    assert client.post(f"/incidents/{iid}/approvals", json={"actor": "sre-demo", "decision": "approve"}).status_code == 200
    assert client.post(
        f"/incidents/{iid}/actions",
        json={"target": inc["plan"]["target"], "revision": inc["plan"]["revision"], "idempotency_key": "k-h"},
    ).status_code == 200
    verified = client.post(f"/incidents/{iid}/verification", json={"actor": "sre-demo"})
    assert verified.status_code == 200
    body = verified.json()
    assert body["status"] == "ESCALATED"
    assert body["recovery"]["verified"] is False
    assert body["recovery"]["availability"] == pytest.approx(0.0)
    # Platform health, readiness, incident list, and history stay readable while monitored service is 100% down
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    assert client.get("/incidents").status_code == 200
    assert len(client.get(f"/history/{iid}").json()) >= 5


def test_scenario_e_single_crashed_pod_sev2_zero_budget_burn_no_fake_commit(bh_api):
    client, _ = bh_api
    inc = _run(client, "E")
    assert inc["severity"] == "SEV-2"
    assert inc["budget"]["observed_failures"] == 0
    cause = inc["attributed_cause"]
    assert cause["status"] == "ATTRIBUTED"
    assert cause["cause_type"] == "replica_fault"
    assert cause["pod_name"].startswith("payments-api-")
    assert cause["ready_replicas"] == 5
    assert cause["desired_replicas"] == 6
    assert cause.get("revision") is None
    assert cause["ruled_out"]


def test_data_driven_reordered_rows_and_changed_values(bh_catalog):
    # Reordering request observations & evidence records must yield identical SLI and attribution
    b = bh_catalog.load("B")
    rng = Random(999)
    shuffled_reqs = list(b.requests)
    rng.shuffle(shuffled_reqs)
    shuffled_records = {k: list(reversed(v)) for k, v in b.records.items()}
    shuffled_b = replace(b, requests=tuple(shuffled_reqs), records=shuffled_records)
    assert evaluate(shuffled_b, load_config()["slo"])["sli"]["edge"] == evaluate(b, load_config()["slo"])["sli"]["edge"]
    assert attribute(shuffled_b)["cause_type"] == attribute(b)["cause_type"]

    # Changed pod name in Scenario E must change attributed pod_name (not hardcoded)
    e = bh_catalog.load("E")
    renamed_pod = "payments-api-custom-pod-77z"
    mutated_records = {
        **e.records,
        "metric": [
            {**m, "labels": {**m.get("labels", {}), "pod": renamed_pod}} if "pod" in m.get("labels", {}) else m
            for m in e.records["metric"]
        ],
        "log": [
            {**lg, "pod": renamed_pod, "message": lg["message"].replace(lg.get("pod", ""), renamed_pod)}
            for lg in e.records["log"]
        ],
    }
    cause_e = attribute(replace(e, records=mutated_records))
    assert cause_e["status"] == "ATTRIBUTED"
    assert cause_e["pod_name"] == renamed_pod


def test_baseline_directory_contains_exact_eight_named_scenarios_a_to_h(bh_data, bh_api):
    import json

    client, _ = bh_api
    root_jsons = sorted(p.name for p in bh_data.glob("scenario-*.compact.json"))
    assert root_jsons == [
        "scenario-A-connection-pool-collapsed.compact.json",
        "scenario-B-canary-is-failing.compact.json",
        "scenario-C-mesh-is-shedding.compact.json",
        "scenario-D-retries-amplified-it.compact.json",
        "scenario-E-one-pod-crashed.compact.json",
        "scenario-F-human-just-changed-it.compact.json",
        "scenario-G-two-controllers-fight.compact.json",
        "scenario-H-remediation-failed.compact.json",
    ]
    listed = client.get("/scenarios").json()
    assert [item["id"] for item in listed[:8]] == ["A", "B", "C", "D", "E", "F", "G", "H"]
    assert [item["id"] for item in listed] == [
        "A", "B", "C", "D", "E", "F", "G", "H",
        "I", "J", "K", "L", "M", "N", "O", "P", "Q", "R",
    ]

    expected_columns = [
        "timestamp", "route", "service", "outcome",
        "attempt_number", "is_canary", "mesh_rejected", "latency_ms",
    ]
    expected_counts = {
        "A": (30_000, 8, 3, 5, 2),
        "B": (30_000, 8, 1, 2, 1),
        "C": (30_000, 5, 1, 1, 1),
        "D": (32_400, 5, 1, 2, 1),
        "E": (30_000, 6, 1, 1, 0),
        "F": (30_000, 3, 1, 2, 2),
        "G": (30_000, 4, 2, 2, 1),
        "H": (30_000, 5, 2, 2, 1),
    }
    manifest = json.loads((bh_data / "index.json").read_text(encoding="utf-8"))
    for entry in manifest["scenarios"]:
        raw = json.loads((bh_data / entry["file"]).read_text(encoding="utf-8"))
        assert raw["request_observations"]["columns"] == expected_columns
        if entry["id"] in expected_counts:
            actual = (
                len(raw["request_observations"]["rows"]),
                len(raw["metric_series"]),
                len(raw["log_lines"]),
                len(raw["trace_spans"]),
                len(raw["config_revisions"]),
            )
            assert actual == expected_counts[entry["id"]], f"Scenario {entry['id']} mismatch: {actual}"
