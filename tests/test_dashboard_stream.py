import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore
from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore
from cha_bagan.adapters.driving.api.app import build_http
from cha_bagan.application.dashboard_stream import DashboardStream


def test_notifications_follow_commit_order_and_are_visible_to_another_store(tmp_path):
    writer = SQLiteAuditStore(tmp_path / "shared.sqlite")
    reader = DashboardStream(SQLiteAuditStore(writer.path))
    incident_id = "INC-0000000000000001"
    cursor = reader.resume(None, None)[0]
    with writer.connection(write=True) as tx:
        tx.execute("INSERT INTO incidents_view VALUES (?, ?)", (incident_id, "{}"))
        assert reader.events_after(None, cursor) == []
    writer.set_controls({"kill_switch": "true"})
    events = reader.events_after(None, cursor)
    assert [event["event"] for event in events] == ["incident_created", "kill_switch_changed"]
    assert [event["id"] for event in events] == sorted({event["id"] for event in events})
    assert reader.events_after(incident_id, events[0]["id"]) == []
    assert reader.resume(None, events[0]["id"]) == (events[0]["id"], False)
    assert reader.resume(None, 99999) == (events[-1]["id"], True)


def test_rollback_bounded_replay_and_reset(tmp_path):
    store = SQLiteAuditStore(tmp_path / "shared.sqlite")
    stream = DashboardStream(store)
    incident_id = "INC-0000000000000001"
    store.create({"incident_id": incident_id, "status": "DETECTED"}, [{"event_type": "incident_detected"}])
    watermark, _ = stream.resume(incident_id, None)

    def abort(incident, events):
        events.append({"event_type": "should_rollback"})
        incident["invalid"] = float("nan")
        return incident

    with pytest.raises(ValueError):
        store.mutate(incident_id, abort)
    assert stream.events_after(incident_id, watermark) == []
    with pytest.raises(RuntimeError), store.connection(write=True) as tx:
        tx.execute("INSERT INTO incident_events (incident_id, payload) VALUES (?, ?)",
                   (incident_id, '{"event_type":"rolled_back_after_insert"}'))
        raise RuntimeError("abort")
    assert stream.events_after(incident_id, watermark) == []
    for _ in range(105):
        store.mutate(incident_id, lambda inc, events: events.append({"event_type": "incident_updated"}) or inc)
    page = stream.events_after(incident_id, watermark)
    assert len(page) == 100
    assert len(stream.events_after(incident_id, page[-1]["id"])) == 5
    store.reset()
    assert stream.resume(None, page[-1]["id"])[1] is True
    assert stream.events_after(incident_id, page[-1]["id"])[0]["event"] == "dashboard_reset"


def test_worker_updates_are_visible_to_all_readers(tmp_path):
    store = SQLiteAuditStore(tmp_path / "shared.sqlite")
    outbox = OutboxStore(store.path)
    stream = DashboardStream(SQLiteAuditStore(store.path))
    incident_id = "INC-0000000000000001"
    store.create({"incident_id": incident_id}, [])
    cursor = stream.resume(incident_id, None)[0]
    outbox.enqueue(incident_id, "test", {"target": "ledger"}, now=1)
    first = outbox.claim_next("worker", 30, now=2)
    assert outbox.fail(first["id"], first["fence_token"], "retry", retryable=True, now=3)
    second = outbox.claim_next("worker", 30, now=4)
    assert outbox.complete(second["id"], second["fence_token"], {"status": "ok"}, now=5)
    assert [update["event"] for update in stream.events_after(incident_id, cursor)] == [
        "worker_job_queued", "worker_job_claimed", "worker_retry_scheduled",
        "worker_job_claimed", "worker_job_completed",
    ]
    assert stream.latest_job(incident_id)["status"] == "COMPLETED"


def test_replica_alerts_and_worker_heartbeat_expire(tmp_path):
    store = SQLiteAuditStore(tmp_path / "shared.sqlite")
    stream = DashboardStream(store)
    store.dashboard_worker_heartbeat("worker", 100)
    store.dashboard_record_platform("api-1", {"degraded_mode": True, "alerts": ["bad"]}, 100)
    store.dashboard_record_platform("api-2", {"degraded_mode": False, "alerts": []}, 110)
    cursor = stream.resume(None, None)[0]
    store.dashboard_record_platform("api-2", {"degraded_mode": False, "alerts": []}, 121)
    assert not store.dashboard_platform_status(121)["worker_online"]
    assert [event["event"] for event in stream.events_after(None, cursor)] == [
        "platform_degraded_changed", "platform_alerts_changed", "worker_health_changed",
    ]


def test_stream_frames_and_disconnect(tmp_path):
    from cha_bagan.adapters.driving.api.dashboard_sse import event_frames

    store = SQLiteAuditStore(tmp_path / "shared.sqlite")
    source = DashboardStream(store)

    async def collect():
        gone = False

        async def disconnected():
            return gone

        frames = event_frames(source, None, 0, True, disconnected, heartbeat=0.01, poll=0.005)
        initial = await anext(frames)
        assert "event: snapshot" in initial
        store.set_controls({"autonomy_level": "L1"})
        update = await anext(frames)
        fields = dict(line.split(": ", 1) for line in update.strip().splitlines())
        assert fields["event"] == "autonomy_changed"
        assert int(fields["id"]) > 0
        assert json.loads(fields["data"]) == {}
        assert (await anext(frames)).startswith(": heartbeat")
        gone = True
        assert await anext(frames, None) is None

    asyncio.run(collect())


def test_sse_routes_require_configured_token_and_validate_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_API_TOKEN", "stream-test-token")
    commands = SimpleNamespace(platform_observability=lambda: {"alerts": {}})
    app = build_http(commands, tmp_path, DashboardStream(SQLiteAuditStore(tmp_path / "shared.sqlite")))
    with TestClient(app) as client:
        assert client.get("/platform/stream").status_code == 401
        headers = {"Authorization": "Bearer stream-test-token", "Last-Event-ID": "invalid"}
        assert client.get("/platform/stream", headers=headers).status_code == 422
        headers.pop("Last-Event-ID")
        assert client.get("/incidents/INC-0000000000000001/stream", headers=headers).status_code == 404
