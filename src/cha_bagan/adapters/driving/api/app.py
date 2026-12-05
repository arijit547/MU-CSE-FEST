import hmac
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from cha_bagan.adapters.driving.api.dashboard_sse import (
    add_dashboard_routes,
    platform_sampler,
)
from cha_bagan.adapters.driving.api.http_metrics import ApiMetrics, ApiMetricsMiddleware
from cha_bagan.adapters.driving.api.webhooks import (
    parse_argocd_webhook,
    parse_github_webhook,
    verify_argocd_token,
    verify_github_signature,
)
from cha_bagan.domain.ports import DashboardQuery, IncidentCommand
from cha_bagan.domain.services.lifecycle import CommandError

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ServiceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")]
_MAX_OTLP_BODY_BYTES = 2 * 1024 * 1024
_MAX_CHANGE_BODY_BYTES = 256 * 1024
_MAX_JSON_DEPTH = 32


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _check_json_depth(value: Any, max_depth: int = _MAX_JSON_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds maximum ({max_depth}).")
        if isinstance(node, dict):
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            stack.extend((child, depth + 1) for child in node)


async def _read_bounded_bytes(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise CommandError("PAYLOAD_TOO_LARGE", f"Payload exceeds {max_bytes} bytes limit.", 413)
        except ValueError as exc:
            raise CommandError("INVALID_CONTENT_LENGTH", "Content-Length header must be an integer.", 400) from exc
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise CommandError("PAYLOAD_TOO_LARGE", f"Payload exceeds {max_bytes} bytes limit.", 413)
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_bounded_json(raw: bytes) -> Any:
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite)
        _check_json_depth(parsed)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise CommandError("INVALID_JSON", f"Invalid JSON payload: {exc}", 422) from exc
    return parsed


async def _read_bounded_json(request: Request, max_bytes: int) -> Any:
    raw = await _read_bounded_bytes(request, max_bytes)
    return _parse_bounded_json(raw)


class SourceRequest(BaseModel):
    source: Literal["synthetic"] = "synthetic"


class OperatorRequest(BaseModel):
    actor: Name


class VerificationRequest(OperatorRequest):
    recovery_otlp: dict[str, Any] | None = None


class ChangeFieldDiff(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    field: Name
    previous_value: int | float | str | bool | None
    current_value: int | float | str | bool | None


class ChangeEventRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: Name | None = None
    object_kind: Name
    object_name: Name
    host: Name | None = None
    service: ServiceName | None = None
    namespace: Name | None = None
    environment: Name | None = None
    cluster: Name | None = None
    argocd_app: Name | None = None
    repository: Name | None = None
    file: Name | None = None
    path: Name | None = None
    commit_sha: Name | None = None
    author: Name | None = None
    source: Name | None = None
    actor_type: Name | None = None
    change_record_id: Name | None = None
    message: Annotated[str, StringConstraints(strip_whitespace=True, max_length=512)] | None = None
    controller: Name | None = None
    self_heal: bool | None = None
    sync_in_progress: bool | None = None
    flag_name: Name | None = None
    route: Name | None = None
    routes: list[Name] | None = Field(default=None, max_length=50)
    services: list[ServiceName] | None = Field(default=None, max_length=50)
    labels: dict[str, str] | None = None
    committed_at: str | None = None
    merged_at: str | None = None
    synced_at: str | None = None
    field: Name | None = None
    previous_value: int | float | str | bool | None = None
    current_value: int | float | str | bool | None = None
    fields: list[ChangeFieldDiff] | None = Field(default=None, max_length=100)


class LiveIncidentRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    service: ServiceName = "payments-api"
    start: float
    end: float
    title: Name | None = None


class OtlpIngestRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    service: ServiceName | None = None
    title: Name | None = None
    otlp: dict[str, Any]
    source: Literal["otlp", "synthetic"] = "otlp"
    changes: list[ChangeEventRequest] | None = Field(default=None, max_length=100)


class ApprovalRequest(OperatorRequest):
    decision: Literal["approve", "reject"]


class AttributionReviewRequest(OperatorRequest):
    decision: Literal["confirm", "correct"]
    rationale: Name
    object_kind: Name | None = None
    object_name: Name | None = None
    field: Name | None = None
    previous_value: int | str | None = None
    current_value: int | str | None = None
    revision: Name | None = None


class ActionRequest(BaseModel):
    target: Name
    revision: Name
    idempotency_key: Name


class ObjectiveRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    objective: float = Field(gt=0, lt=1)


class PlanStepUpdate(BaseModel):
    level: Name
    description: Name


class PlanDiffUpdate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    path: Name
    expected: int | float | str | bool
    restore: int | float | str | bool


class PlanEditRequest(OperatorRequest):
    role: Name = "operator"
    rationale: Name
    step_updates: list[PlanStepUpdate] | None = None
    diff_updates: list[PlanDiffUpdate] | None = None


class TakeoverRequest(OperatorRequest):
    role: Name = "incident-commander"
    rationale: Name


class TimeoutCheckRequest(BaseModel):
    now_iso: str | None = None


class AutonomyRequest(OperatorRequest):
    level: Literal["L0", "L1", "L2", "L3"]
    rationale: Name


class KillSwitchRequest(OperatorRequest):
    active: bool
    rationale: Name


def _require_operator_auth(authorization: Annotated[str | None, Header()] = None) -> None:
    """Enforce Bearer token auth on mutating/control routes whenever CHA_BAGAN_API_TOKEN is configured."""
    expected = os.environ.get("CHA_BAGAN_API_TOKEN", "").strip()
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise CommandError("UNAUTHORIZED", "Valid Bearer token required.", 401)
    supplied = authorization[len("Bearer "):].strip()
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise CommandError("UNAUTHORIZED", "Valid Bearer token required.", 401)


def build_http(commands: IncidentCommand, web_dir: Path, dashboard: DashboardQuery | None = None) -> FastAPI:
    instance_id = os.environ.get("CHA_BAGAN_INSTANCE_ID", "standalone")

    @asynccontextmanager
    async def lifespan(_app):
        if dashboard is None:
            yield
            return
        async with platform_sampler(dashboard, instance_id, commands.platform_observability):
            yield

    app = FastAPI(title="Cha-Bagan Ops AI", version="0.1.0", lifespan=lifespan)
    http_metrics = ApiMetrics()
    app.add_middleware(ApiMetricsMiddleware, metrics=http_metrics)
    auth_dep = [Depends(_require_operator_auth)]
    if dashboard is not None:
        add_dashboard_routes(app, dashboard, _require_operator_auth, instance_id)
    if (web_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

    @app.exception_handler(CommandError)
    def command_error(_request: Request, error: CommandError):
        public_msg = (
            "GitOps remediation saga failed; see incident audit trail for details."
            if error.code == "REMEDIATION_SAGA_FAILED"
            else str(error)
        )
        return JSONResponse({"error": error.code, "message": public_msg}, status_code=error.status)

    @app.exception_handler(RequestValidationError)
    def validation_error(_request: Request, exc: RequestValidationError):
        safe_errors = [
            {"loc": err.get("loc"), "msg": err.get("msg"), "type": err.get("type")}
            for err in exc.errors()
        ]
        return JSONResponse({"detail": safe_errors}, status_code=422)

    @app.get("/", include_in_schema=False)
    def operator_screen():
        index = web_dir / "index.html"
        if index.is_file():
            return FileResponse(index)
        return JSONResponse({"message": "Build the operator screen with npm ci and npm run build in web/."},
                            status_code=503)

    @app.get("/health")
    def liveness():
        return {"status": "alive", "remediation": commands.remediation_mode()}

    @app.get("/ready")
    def readiness(response: Response):
        try:
            ready = commands.health()
        except (OSError, KeyError, ValueError):
            ready = False
        response.status_code = 200 if ready else 503
        return {"status": "ready" if ready else "unavailable", "remediation": commands.remediation_mode()}

    @app.get("/scenarios")
    def scenarios():
        return commands.scenarios()

    @app.get("/services")
    def services():
        return commands.services()

    @app.post("/scenarios/{dataset_id}/run", status_code=201, dependencies=auth_dep)
    def replay(dataset_id: str, _request: SourceRequest):
        return commands.run_scenario(dataset_id)

    @app.post("/changes", status_code=201, dependencies=auth_dep)
    async def record_change(request: Request):
        parsed_json = await _read_bounded_json(request, _MAX_CHANGE_BODY_BYTES)
        try:
            body = ChangeEventRequest.model_validate(parsed_json)
        except ValidationError as exc:
            raise CommandError("INVALID_CHANGE_EVENT", exc.errors()[0].get("msg", "Invalid change event."), 422) from exc
        return await run_in_threadpool(commands.record_change_event, body.model_dump(exclude_none=True))

    @app.post("/webhooks/github", status_code=201)
    async def github_webhook(
        request: Request,
        x_github_event: Annotated[str | None, Header(alias="X-GitHub-Event")] = None,
        x_hub_signature_256: Annotated[str | None, Header(alias="X-Hub-Signature-256")] = None,
        authorization: Annotated[str | None, Header()] = None,
    ):
        raw_body = await _read_bounded_bytes(request, _MAX_CHANGE_BODY_BYTES)
        gh_secret = os.environ.get("CHA_BAGAN_GITHUB_WEBHOOK_SECRET", "").strip()
        api_token = os.environ.get("CHA_BAGAN_API_TOKEN", "").strip()
        allow_insecure = os.environ.get("CHA_BAGAN_ALLOW_INSECURE_WEBHOOKS", "").strip() == "1"
        if gh_secret:
            if not verify_github_signature(raw_body, x_hub_signature_256, gh_secret):
                raise CommandError("INVALID_WEBHOOK_SIGNATURE", "Invalid GitHub webhook signature.", 401)
        elif api_token:
            _require_operator_auth(authorization)
        elif not allow_insecure:
            raise CommandError(
                "WEBHOOK_AUTH_NOT_CONFIGURED",
                "Set CHA_BAGAN_GITHUB_WEBHOOK_SECRET (or CHA_BAGAN_API_TOKEN) before accepting GitHub webhooks.",
                401,
            )
        parsed_json = _parse_bounded_json(raw_body)
        parsed = parse_github_webhook(x_github_event or "push", parsed_json)
        if parsed.get("event") == "ping":
            return JSONResponse({"ok": True, "event": "ping"}, status_code=200)
        if parsed.get("ignored") or not parsed.get("events"):
            return JSONResponse(
                {"ok": True, "event": parsed.get("event"), "ignored": True, "recorded": 0, "events": []},
                status_code=200,
            )

        def _persist_all(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [commands.record_change_event(item) for item in items]

        saved = await run_in_threadpool(_persist_all, parsed["events"])
        return {"ok": True, "event": parsed["event"], "recorded": len(saved), "events": saved}

    @app.post("/webhooks/argocd", status_code=201)
    async def argocd_webhook(
        request: Request,
        x_argocd_webhook_token: Annotated[str | None, Header(alias="X-ArgoCD-Webhook-Token")] = None,
        authorization: Annotated[str | None, Header()] = None,
    ):
        argo_secret = os.environ.get("CHA_BAGAN_ARGOCD_WEBHOOK_SECRET", "").strip()
        api_token = os.environ.get("CHA_BAGAN_API_TOKEN", "").strip()
        allow_insecure = os.environ.get("CHA_BAGAN_ALLOW_INSECURE_WEBHOOKS", "").strip() == "1"
        if argo_secret:
            if not verify_argocd_token(authorization, x_argocd_webhook_token, argo_secret):
                raise CommandError("UNAUTHORIZED", "Valid Argo CD webhook token required.", 401)
        elif api_token:
            _require_operator_auth(authorization)
        elif not allow_insecure:
            raise CommandError(
                "WEBHOOK_AUTH_NOT_CONFIGURED",
                "Set CHA_BAGAN_ARGOCD_WEBHOOK_SECRET (or CHA_BAGAN_API_TOKEN) before accepting Argo CD webhooks.",
                401,
            )
        parsed_json = await _read_bounded_json(request, _MAX_CHANGE_BODY_BYTES)
        parsed = parse_argocd_webhook(parsed_json)
        result = await run_in_threadpool(
            commands.record_gitops_sync,
            parsed["commit_sha"],
            parsed["synced_at"],
            argocd_app=parsed["argocd_app"],
            sync_status=parsed["sync_status"],
            fallback_events=parsed["fallback_events"],
        )
        return {"ok": True, "source": "argocd", **result}

    @app.post("/incidents/live", status_code=201, dependencies=auth_dep)
    async def run_live_incident(request: Request):
        parsed_json = await _read_bounded_json(request, _MAX_CHANGE_BODY_BYTES)
        try:
            body = LiveIncidentRequest.model_validate(parsed_json)
        except ValidationError as exc:
            raise CommandError("INVALID_LIVE_REQUEST", exc.errors()[0].get("msg", "Invalid live request."), 422) from exc
        return await run_in_threadpool(commands.run_live_incident, body.service, body.start, body.end, title=body.title)

    @app.post("/incidents/ingest/otlp", status_code=201, dependencies=auth_dep)
    async def ingest_otlp(request: Request):
        parsed_json = await _read_bounded_json(request, _MAX_OTLP_BODY_BYTES)
        try:
            body = OtlpIngestRequest.model_validate(parsed_json)
        except ValidationError as exc:
            raise CommandError("INVALID_OTLP_REQUEST", exc.errors()[0].get("msg", "Invalid OTLP request."), 422) from exc
        change_dicts = [c.model_dump(exclude_none=True) for c in body.changes] if body.changes else None
        return await run_in_threadpool(
            commands.ingest_otlp_incident,
            body.otlp,
            service=body.service,
            title=body.title,
            changes=change_dicts,
            source=body.source,
        )

    @app.get("/incidents")
    def incidents():
        return commands.list_incidents()

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: str):
        return commands.get_incident(incident_id)

    @app.get("/incidents/{incident_id}/attribution")
    def attribution(incident_id: str):
        return commands.get_incident(incident_id)["attributed_cause"]

    @app.post("/incidents/{incident_id}/attribution", dependencies=auth_dep)
    def review_attribution(incident_id: str, body: AttributionReviewRequest):
        override = {
            k: v for k, v in body.model_dump().items()
            if k not in ("actor", "decision", "rationale") and v is not None
        }
        return commands.review_attribution(incident_id, body.actor, body.decision, body.rationale, override or None)

    @app.get("/incidents/{incident_id}/evidence/{kind}/{record_id}")
    def evidence(incident_id: str, kind: str, record_id: str):
        return commands.evidence(incident_id, kind, record_id)

    @app.get("/history/{incident_id}")
    def history(incident_id: str):
        return commands.history(incident_id)

    @app.post("/incidents/{incident_id}/approvals", dependencies=auth_dep)
    def approval(incident_id: str, body: ApprovalRequest):
        return commands.approve(incident_id, body.actor, body.decision)

    @app.post("/incidents/{incident_id}/actions", dependencies=auth_dep)
    def action(incident_id: str, body: ActionRequest, response: Response):
        result = commands.act(incident_id, body.model_dump())
        if "error" in result:
            response.status_code = 409
        elif result.get("queued") and not result.get("replayed"):
            response.status_code = 202
        return result

    @app.post("/incidents/{incident_id}/verification", dependencies=auth_dep)
    async def verification(incident_id: str, request: Request):
        parsed_json = await _read_bounded_json(request, _MAX_OTLP_BODY_BYTES)
        try:
            body = VerificationRequest.model_validate(parsed_json)
        except ValidationError as exc:
            raise CommandError("INVALID_VERIFICATION_REQUEST", exc.errors()[0].get("msg", "Invalid verification request."), 422) from exc
        return await run_in_threadpool(commands.verify, incident_id, body.actor, recovery_otlp=body.recovery_otlp)

    @app.post("/incidents/{incident_id}/closure", dependencies=auth_dep)
    def closure(incident_id: str, body: OperatorRequest, response: Response):
        result = commands.close(incident_id, body.actor)
        if "error" in result:
            response.status_code = 409
        return result

    @app.post("/incidents/{incident_id}/slo/recompute", dependencies=auth_dep)
    def recompute(incident_id: str, body: ObjectiveRequest):
        return commands.recompute_slo(incident_id, body.objective)

    @app.post("/incidents/{incident_id}/plan", dependencies=auth_dep)
    def edit_plan(incident_id: str, body: PlanEditRequest):
        steps = [s.model_dump() for s in body.step_updates] if body.step_updates is not None else None
        diffs = [d.model_dump() for d in body.diff_updates] if body.diff_updates is not None else None
        return commands.edit_plan(incident_id, body.actor, body.role, body.rationale, steps, diffs)

    @app.post("/incidents/{incident_id}/takeover", dependencies=auth_dep)
    def takeover(incident_id: str, body: TakeoverRequest):
        return commands.takeover(incident_id, body.actor, body.role, body.rationale)

    @app.post("/incidents/{incident_id}/resume", dependencies=auth_dep)
    def resume(incident_id: str, body: TakeoverRequest):
        return commands.resume(incident_id, body.actor, body.role, body.rationale)

    @app.post("/incidents/{incident_id}/reopen", dependencies=auth_dep)
    def reopen(incident_id: str, body: TakeoverRequest):
        return commands.reopen(incident_id, body.actor, body.role, body.rationale)

    @app.post("/incidents/{incident_id}/timeout", dependencies=auth_dep)
    def timeout_check(incident_id: str, body: TimeoutCheckRequest):
        return commands.check_timeout(incident_id, body.now_iso)

    @app.get("/incidents/{incident_id}/trajectory")
    def trajectory(incident_id: str):
        return commands.trajectory(incident_id)

    @app.get("/incidents/{incident_id}/pir")
    def pir(incident_id: str):
        return commands.pir(incident_id)

    @app.get("/calibration")
    def calibration():
        return commands.calibration()

    @app.get("/control")
    def control_state():
        return commands.get_control_state()

    @app.post("/control/autonomy", dependencies=auth_dep)
    def set_autonomy(body: AutonomyRequest):
        return commands.set_autonomy(body.level, body.actor, body.rationale)

    @app.post("/control/kill-switch", dependencies=auth_dep)
    def set_kill_switch(body: KillSwitchRequest):
        return commands.set_kill_switch(body.active, body.actor, body.rationale)

    @app.get("/platform/observability")
    def platform_observability():
        return commands.platform_observability()

    @app.get("/telemetry/live", dependencies=auth_dep)
    def live_telemetry(service: str = "payments-api", start: float = 0.0, end: float = 300.0, incident_id: str | None = None):
        return commands.query_live_telemetry(service, start, end, incident_id=incident_id)

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics():
        return PlainTextResponse(
            commands.prometheus_metrics().rstrip("\n") + "\n" + http_metrics.render(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    return app
