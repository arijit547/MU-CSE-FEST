import hmac
import os
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from cha_bagan.domain.ports import IncidentCommand
from cha_bagan.domain.services.lifecycle import CommandError

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class SourceRequest(BaseModel):
    source: Literal["synthetic"] = "synthetic"


class OperatorRequest(BaseModel):
    actor: Name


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
    if not hmac.compare_digest(supplied, expected):
        raise CommandError("UNAUTHORIZED", "Valid Bearer token required.", 401)


def build_http(commands: IncidentCommand, web_dir: Path) -> FastAPI:
    app = FastAPI(title="Cha-Bagan Ops AI", version="0.1.0")
    auth_dep = [Depends(_require_operator_auth)]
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
    def verification(incident_id: str, body: OperatorRequest):
        return commands.verify(incident_id, body.actor)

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
            commands.prometheus_metrics(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    return app
