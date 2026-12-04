from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.telemetry.seed import seed_datasets
from cha_bagan.composition.container import build_app


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    directory = tmp_path_factory.mktemp("api-fixtures")
    seed_datasets(directory, seed=321)
    return directory


@pytest.fixture
def api(data, tmp_path):
    db = tmp_path / "ops.sqlite"
    with TestClient(build_app(data_dir=data, db_path=db)) as client:
        yield client, db


def replay(client, scenario="A"):
    response = client.post(f"/scenarios/{scenario}/run", json={"source": "synthetic"})
    assert response.status_code == 201, response.text
    return response.json()


def command(client, incident, suffix, body):
    return client.post(f"/incidents/{incident['incident_id']}/{suffix}", json=body)


def action_request(incident):
    plan = incident["plan"]
    return {"target": plan["target"], "revision": plan["revision"], "idempotency_key": "test-action-key"}


def test_read_only_incident_exposes_resolvable_evidence(api):
    client, _ = api
    report = replay(client)
    assert report["provenance"]["seed"] == 321
    assert report["provenance"]["label"] == "Synthetic Dev"
    assert report["sli"]["user_visible_error_rate"] == pytest.approx(0.142)
    assert report["severity"] == "SEV-2"
    assert report["impact"]["routes"] == {"/v1/payments/charge": 4260}
    for item in report["attributed_cause"]["evidence"]:
        response = client.get(f"/incidents/{report['incident_id']}/evidence/{item['kind']}/{item['id']}")
        assert response.status_code == 200
        assert response.json()["id"] == item["id"]
    assert replay(client, "A-sustained")["severity"] == "SEV-1"


@pytest.mark.parametrize(("case", "guard"), [("A", "human_recency"), ("A-emergency", "emergency_record")])
def test_recent_human_and_emergency_require_approval(api, case, guard):
    client, _ = api
    incident = replay(client, case)
    assert guard in incident["safety_decision"]["approval_guards"]
    response = command(client, incident, "actions", action_request(incident))
    assert response.status_code == 409
    assert response.json()["error"] == "APPROVAL_REQUIRED"


def test_controller_ownership_refuses_out_of_band_action(api):
    client, _ = api
    incident = replay(client, "A-controller")
    assert incident["safety_decision"]["refusing_guard"] == "self_heal_ownership"
    assert "Argo CD" in incident["safety_decision"]["reason"]
    assert command(client, incident, "approvals", {"actor": "test-operator", "decision": "approve"}).status_code == 409
    rejected = command(client, incident, "actions", action_request(incident))
    assert rejected.status_code == 409
    assert rejected.json()["guard"] == "self_heal_ownership"


def test_approval_replay_verification_closure_and_restart(data, api):
    client, db = api
    incident = replay(client)
    operator = {"actor": "test-operator"}
    approved = command(client, incident, "approvals", {**operator, "decision": "approve"})
    assert approved.status_code == 200
    payload = action_request(incident)
    first = command(client, incident, "actions", payload)
    assert first.status_code == 200
    assert first.json()["status"] == "VERIFYING"
    duplicate = command(client, incident, "actions", payload)
    assert duplicate.json() == {**first.json(), "replayed": True}
    conflict = command(client, incident, "actions", {**payload, "revision": "alternate"})
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"
    premature = command(client, incident, "closure", operator)
    assert premature.json()["error"] == "VERIFICATION_REQUIRED"
    checked = command(client, incident, "verification", operator)
    assert checked.json()["recovery"]["verified"] is True
    assert checked.json()["status"] == "VERIFYING"

    with TestClient(build_app(data_dir=data, db_path=db)) as restarted:
        recovered = restarted.get(f"/incidents/{incident['incident_id']}").json()
        assert recovered["recovery"]["verified"]
        closed = command(restarted, incident, "closure", operator)
        assert closed.json()["status"] == "RESOLVED"
        assert command(restarted, incident, "actions", payload).json()["replayed"]
    with TestClient(build_app(data_dir=data, db_path=db)) as restarted:
        current = restarted.get(f"/incidents/{incident['incident_id']}").json()
        assert current["status"] == "RESOLVED"
        assert current["closure"]["actor"] == "test-operator"
        assert replay(restarted)["incident_id"] == incident["incident_id"]
        assert replay(restarted)["status"] == "RESOLVED"
        events = restarted.get(f"/history/{incident['incident_id']}").json()
        names = [event["event_type"] for event in events]
        assert names.count("action_applied") == 1
        assert names.count("action_replayed") == 2
        assert names.index("recovery_verified") < names.index("incident_resolved")


def test_concurrent_duplicate_requests_apply_once(api):
    client, _ = api
    incident = replay(client)
    command(client, incident, "approvals", {"actor": "test-operator", "decision": "approve"})
    payload = action_request(incident)
    with ThreadPoolExecutor(2) as pool:
        calls = list(pool.map(lambda _: command(client, incident, "actions", payload), range(2)))
    assert [response.status_code for response in calls] == [200, 200]
    assert {response.json()["replayed"] for response in calls} == {True, False}
    assert len({response.json()["receipt_id"] for response in calls}) == 1


@pytest.mark.parametrize(("sample", "post_action"), [("A", False), ("A-recovery-failed", True)])
def test_failed_recovery_stays_open(data, tmp_path, sample, post_action):
    with TestClient(build_app(data_dir=data, db_path=tmp_path / "failure.sqlite", recovery_dataset=sample)) as client:
        incident = replay(client)
        command(client, incident, "approvals", {"actor": "test-operator", "decision": "approve"})
        command(client, incident, "actions", action_request(incident))
        result = command(client, incident, "verification", {"actor": "test-operator"}).json()
        assert result["status"] == "ESCALATED"
        assert result["recovery"]["verified"] is False
        assert result["recovery"]["post_action_observations"] is post_action
        assert result["recovery"]["availability"] == pytest.approx(0.858)
        assert command(client, incident, "closure", {"actor": "test-operator"}).status_code == 409
