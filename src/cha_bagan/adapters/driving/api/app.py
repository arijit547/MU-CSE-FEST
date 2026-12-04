from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints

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
    object_kind: str | None = None
    object_name: str | None = None
    field: str | None = None
    previous_value: int | str | None = None
    current_value: int | str | None = None
    revision: str | None = None


class ActionRequest(BaseModel):
    target: Name
    revision: Name
    idempotency_key: Name


class ObjectiveRequest(BaseModel):
    objective: float = Field(gt=0, lt=1)


def build_http(commands: IncidentCommand, web_dir: Path) -> FastAPI:
    app = FastAPI(title="Cha-Bagan Ops AI", version="0.1.0")
    if (web_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

    @app.exception_handler(CommandError)
    def command_error(_request: Request, error: CommandError):
        return JSONResponse({"error": error.code, "message": str(error)}, status_code=error.status)

    @app.get("/", include_in_schema=False)
    def operator_screen():
        index = web_dir / "index.html"
        if index.is_file():
            return FileResponse(index)
        return JSONResponse({"message": "Build the operator screen with npm ci and npm run build in web/."},
                            status_code=503)

    @app.get("/health")
    def liveness():
        return {"status": "alive", "remediation": "simulated"}

    @app.get("/ready")
    def readiness(response: Response):
        try:
            ready = commands.health()
        except (OSError, KeyError, ValueError):
            ready = False
        response.status_code = 200 if ready else 503
        return {"status": "ready" if ready else "unavailable", "remediation": "simulated"}

    @app.get("/scenarios")
    def scenarios():
        return commands.scenarios()

    @app.post("/scenarios/{dataset_id}/run", status_code=201)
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

    @app.post("/incidents/{incident_id}/attribution")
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

    @app.post("/incidents/{incident_id}/approvals")
    def approval(incident_id: str, body: ApprovalRequest):
        return commands.approve(incident_id, body.actor, body.decision)

    @app.post("/incidents/{incident_id}/actions")
    def action(incident_id: str, body: ActionRequest, response: Response):
        result = commands.act(incident_id, body.model_dump())
        if "error" in result:
            response.status_code = 409
        return result

    @app.post("/incidents/{incident_id}/verification")
    def verification(incident_id: str, body: OperatorRequest):
        return commands.verify(incident_id, body.actor)

    @app.post("/incidents/{incident_id}/closure")
    def closure(incident_id: str, body: OperatorRequest, response: Response):
        result = commands.close(incident_id, body.actor)
        if "error" in result:
            response.status_code = 409
        return result

    @app.post("/incidents/{incident_id}/slo/recompute")
    def recompute(incident_id: str, body: ObjectiveRequest):
        return commands.recompute_slo(incident_id, body.objective)

    return app
