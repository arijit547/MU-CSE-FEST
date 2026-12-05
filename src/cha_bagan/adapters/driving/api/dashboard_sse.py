import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from cha_bagan.domain.ports import DashboardQuery
from cha_bagan.domain.services.lifecycle import CommandError

logger = logging.getLogger(__name__)
_INCIDENT_ID = re.compile(r"INC-[0-9a-f]{16}")


def _setting(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _frame(event: str, seq: int, payload: dict) -> str:
    name = event if re.fullmatch(r"[a-z0-9_]{1,80}", event) else "incident_updated"
    return f"id: {seq}\nevent: {name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


async def event_frames(
    stream: DashboardQuery, incident_id: str | None, cursor: int, snapshot: bool,
    disconnected: Callable[[], Awaitable[bool]], *, heartbeat: float, poll: float,
) -> AsyncIterator[str]:
    if snapshot:
        yield _frame("snapshot", cursor, {})
    else:
        yield ": connected\n\n"
    last_sent = monotonic()
    while not await disconnected():
        updates = await run_in_threadpool(stream.events_after, incident_id, cursor)
        for item in updates:
            cursor = item.pop("id")
            yield _frame(item.pop("event"), cursor, item)
        if updates:
            last_sent = monotonic()
        elif monotonic() - last_sent >= heartbeat:
            yield ": heartbeat\n\n"
            last_sent = monotonic()
        if len(updates) < stream.batch_size:
            await asyncio.sleep(poll)


@asynccontextmanager
async def platform_sampler(stream: DashboardQuery, instance_id: str, observe: Callable[[], dict]):
    def sample():
        stream.sample_platform(instance_id, observe())

    async def run():
        while True:
            try:
                await run_in_threadpool(sample)
            except Exception:
                logger.exception("Dashboard platform sample failed")
            await asyncio.sleep(3)

    sampler = asyncio.create_task(run())
    try:
        yield
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)


def add_dashboard_routes(app: FastAPI, stream: DashboardQuery, authorize: Callable, instance_id: str) -> None:
    heartbeat = _setting("CHA_BAGAN_SSE_HEARTBEAT_SECONDS", 10, 1, 15)
    poll = _setting("CHA_BAGAN_SSE_POLL_SECONDS", 0.75, 0.2, 5)
    limit = int(_setting("CHA_BAGAN_SSE_MAX_CONNECTIONS", 32, 1, 256))
    active = 0

    def validated_id(incident_id: str) -> str:
        if not _INCIDENT_ID.fullmatch(incident_id):
            raise CommandError("INVALID_INCIDENT_ID", "Invalid incident identifier.", 422)
        return incident_id

    async def response(request: Request, incident_id: str | None = None):
        nonlocal active
        raw = request.headers.get("last-event-id")
        cursor = None
        if raw:
            if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) > 2**63 - 1:
                raise CommandError("INVALID_EVENT_CURSOR", "Last-Event-ID must be a valid event sequence.", 422)
            cursor = int(raw)
        start, snapshot = await run_in_threadpool(stream.resume, incident_id, cursor)
        if active >= limit:
            raise CommandError("STREAM_CAPACITY", "Dashboard stream capacity reached.", 503)
        active += 1

        frames = event_frames(stream, incident_id, start, snapshot, request.is_disconnected,
                              heartbeat=heartbeat, poll=poll)
        return LimitedStream(frames, media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-store, no-transform",
            "X-Accel-Buffering": "no",
            "X-CHA-BAGAN-Instance": instance_id,
        })

    class LimitedStream(StreamingResponse):
        async def __call__(self, scope, receive, send):
            nonlocal active
            try:
                await super().__call__(scope, receive, send)
            finally:
                active -= 1

    @app.get("/platform/stream", dependencies=[Depends(authorize)])
    async def platform_events(request: Request):
        return await response(request)

    @app.get("/incidents/{incident_id}/stream", dependencies=[Depends(authorize)])
    async def incident_events(request: Request, incident_id: str):
        return await response(request, validated_id(incident_id))

    @app.get("/platform/dashboard/status", dependencies=[Depends(authorize)])
    def platform_status():
        return stream.platform_status()

    @app.get("/platform/dashboard/incidents", dependencies=[Depends(authorize)])
    def recent_incidents():
        return stream.incidents()

    @app.get("/incidents/{incident_id}/worker", dependencies=[Depends(authorize)])
    def latest_job(incident_id: str):
        return stream.latest_job(validated_id(incident_id))
