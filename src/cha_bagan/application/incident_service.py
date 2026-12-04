from collections.abc import Callable
from datetime import datetime
from hashlib import sha256

from cha_bagan.application.pipeline import classify_severity, collect_incident
from cha_bagan.domain.ports import (
    AuditStore,
    Clock,
    FixtureSource,
    Reasoning,
    Remediation,
)
from cha_bagan.domain.services.lifecycle import (
    CommandError,
    NotFoundError,
    record,
    transition,
)
from cha_bagan.domain.services.slo_evaluator import evaluate


def _public(incident: dict) -> dict:
    return {key: value for key, value in incident.items() if not key.startswith("_")}


class IncidentService:
    def __init__(self, fixtures: FixtureSource, store: AuditStore, cluster: Remediation,
                 clock_for: Callable[[datetime], Clock], config: dict, reasoning: Reasoning | None = None):
        self.fixtures, self.store, self.cluster = fixtures, store, cluster
        self.clock_for = clock_for
        self.config = config
        self.reasoning = reasoning

    def scenarios(self) -> list[dict]:
        return self.fixtures.list_scenarios()

    def run_scenario(self, dataset_id: str) -> dict:
        if not any(item["id"] == dataset_id for item in self.fixtures.list_scenarios(include_variants=True)):
            raise NotFoundError(dataset_id)
        bundle = self.fixtures.load(dataset_id)
        if bundle.provenance["source_profile"] != "synthetic":
            raise CommandError("SOURCE_UNSUPPORTED", "This replay accepts the synthetic source profile.")
        corrections = self.store.list_corrections()
        incident, events = collect_incident(
            bundle, self.config["slo"], self.config["policies"],
            self.clock_for(bundle.end), reasoning=self.reasoning, corrections=corrections,
        )
        return _public(self.store.create(incident, events))

    def get_incident(self, incident_id: str) -> dict:
        return _public(self.store.get(incident_id))

    def list_incidents(self) -> list[dict]:
        return [_public(incident) for incident in self.store.list()]

    def history(self, incident_id: str) -> list[dict]:
        return self.store.history(incident_id)

    def evidence(self, incident_id: str, kind: str, record_id: str) -> dict:
        incident = self.store.get(incident_id)
        for item in incident["_evidence"].get(kind, ()):
            if item["id"] == record_id:
                return item
        raise NotFoundError(record_id)

    def health(self) -> bool:
        self.fixtures.list_scenarios()
        return self.store.ping()

    def recompute_slo(self, incident_id: str, objective: float) -> dict:
        incident = self.store.get(incident_id)
        stored = incident["provenance"]
        bundle = self.fixtures.load(stored["dataset_id"])
        if bundle.provenance["sha256"] != stored["sha256"]:
            raise CommandError("FIXTURE_CHANGED", "Restore the original fixture to recompute this replay.")
        base_slo = incident.get("_slo_config") or self.config["slo"]
        result = evaluate(bundle, {**base_slo, "objective": objective})
        severity, severity_reason = classify_severity(result)
        return {**result, "severity": severity, "severity_reason": severity_reason, "provenance": stored}

    def review_attribution(
        self,
        incident_id: str,
        actor: str,
        decision: str,
        rationale: str,
        override: dict | None = None,
    ) -> dict:
        if decision not in ("confirm", "correct"):
            raise CommandError("INVALID_DECISION", f"Unsupported attribution review decision: {decision}.", 422)
        saved_correction: dict | None = None

        def apply(incident: dict, events: list[dict]) -> dict:
            nonlocal saved_correction
            prior = dict(incident["attributed_cause"])
            if decision == "confirm":
                incident["review_status"] = "CONFIRMED"
                record(incident, events, "attribution_confirmed", actor, rationale=rationale)
            else:
                updated = {**prior}
                override_fields = override or {}
                for key in ("object_kind", "object_name", "revision", "file", "namespace"):
                    if override_fields.get(key):
                        updated[key] = override_fields[key]
                if override_fields.get("field"):
                    updated["fields"] = [{
                        "path": override_fields["field"],
                        "before": override_fields.get("previous_value"),
                        "after": override_fields.get("current_value"),
                    }]
                updated["operator_rationale"] = rationale
                incident["attributed_cause"] = updated
                incident["review_status"] = "CORRECTED"
                saved_correction = {
                    "incident_id": incident_id, "dataset_id": incident["provenance"]["dataset_id"],
                    "actor": actor, "rationale": rationale, "before": prior, "after": updated,
                    "timestamp": incident["updated_at"],
                }
                record(incident, events, "attribution_corrected", actor, rationale=rationale, override=override_fields)
            return _public(incident)

        result = self.store.mutate(incident_id, apply)
        if saved_correction is not None:
            self.store.save_correction(saved_correction)
        return result

    def approve(self, incident_id: str, actor: str, decision: str) -> dict:
        if decision not in ("approve", "reject"):
            raise CommandError("INVALID_DECISION", f"Unsupported approval decision: {decision}.", 422)

        def apply(incident: dict, events: list[dict]) -> dict:
            guard = incident["safety_decision"]["refusing_guard"]
            if guard:
                raise CommandError("ACTION_REFUSED", incident["safety_decision"]["reason"])
            if incident["status"] != "AWAITING_APPROVAL" or incident["approval"] is not None:
                raise CommandError("INVALID_STATE_TRANSITION", "This incident has no pending approval.")
            incident["approval"] = {"actor": actor, "decision": decision, "at": incident["updated_at"]}
            if decision == "approve":
                record(incident, events, "plan_approved", actor)
            else:
                transition(incident, events, "NEEDS_REVIEW", "plan_rejected", actor=actor)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def act(self, incident_id: str, request: dict) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            plan = incident["plan"]
            if plan is None:
                record(incident, events, "action_refused", reason="No executable remediation plan exists.")
                return {"error": "INVALID_STATE_TRANSITION", "message": "No executable remediation plan exists."}

            key = request["idempotency_key"]
            payload = {"target": request["target"], "revision": request["revision"]}
            prior = incident["_receipts"].get(key)
            if prior:
                if prior["payload"] != payload:
                    record(incident, events, "action_refused",
                           reason="This key already belongs to a different action payload.", idempotency_key=key)
                    return {"error": "IDEMPOTENCY_CONFLICT",
                            "message": "This key already belongs to a different action payload."}
                record(incident, events, "action_replayed", receipt_id=prior["outcome"]["receipt_id"])
                return {**prior["outcome"], "replayed": True}

            known_revisions = {
                plan["revision"],
                *(item.get("commit_sha") for item in incident["_evidence"].get("change", ())),
            }
            if request["target"] != plan["target"]:
                raise NotFoundError(request["target"])
            if request["revision"] not in known_revisions:
                raise NotFoundError(request["revision"])

            decision = incident["safety_decision"]
            guard = decision["refusing_guard"]
            if guard:
                record(incident, events, "action_refused", guard=guard, reason=decision["reason"])
                return {"error": "ACTION_REFUSED", "guard": guard, "message": decision["reason"]}

            if incident["status"] != "AWAITING_APPROVAL":
                msg = f"Cannot execute action while incident is {incident['status']}."
                record(incident, events, "action_refused", reason=msg)
                return {"error": "INVALID_STATE_TRANSITION", "message": msg}

            approval = incident["approval"]
            if not approval or approval["decision"] != "approve":
                record(incident, events, "action_refused", guard=None, reason=decision["reason"])
                return {"error": "APPROVAL_REQUIRED", "guard": None, "message": decision["reason"]}

            if request["revision"] != plan["revision"]:
                msg = "Requested revision does not match the approved proposal."
                record(incident, events, "action_refused", reason=msg)
                return {"error": "TARGET_DRIFT", "message": msg}

            actor = approval["actor"]
            receipt_id = "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16]
            transition(incident, events, "EXECUTING", "action_started", actor=actor, receipt_id=receipt_id)
            try:
                incident["_target"] = self.cluster.apply(incident["_target"], plan)
            except CommandError as error:
                transition(incident, events, "ESCALATED", "action_failed", reason=str(error), receipt_id=receipt_id)
                failure = {"error": error.code, "message": str(error), "receipt_id": receipt_id}
                incident["_receipts"][key] = {"payload": payload, "outcome": failure}
                return failure
            transition(incident, events, "VERIFYING", "action_applied", actor=actor, receipt_id=receipt_id,
                       target=plan["target"], diff=plan["diff"], evidence=incident["attributed_cause"]["evidence"])
            outcome = {
                "receipt_id": receipt_id, "status": incident["status"], "target": plan["target"],
                "simulated": True, "replayed": False, "actor": actor, "applied_at": incident["updated_at"],
                "diff": plan["diff"],
            }
            incident["_receipts"][key] = {"payload": payload, "outcome": outcome}
            return outcome
        return self.store.mutate(incident_id, apply)

    def verify(self, incident_id: str, actor: str) -> dict:
        current = self.store.get(incident_id)
        if current["recovery"] is not None:
            return _public(current)
        if current["status"] != "VERIFYING":
            raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")
        dataset = (
            self.config["fixtures"].get("recovery_dataset_override")
            or self.fixtures.recovery_for(current["provenance"]["dataset_id"])
            or self.config["fixtures"]["recovery_dataset"]
        )
        try:
            bundle = self.fixtures.load(dataset)
            result = evaluate(bundle, current["_slo_config"])
        except (NotFoundError, KeyError, OSError, ValueError) as error:
            raise CommandError("RECOVERY_DATA_UNAVAILABLE", "The configured recovery sample is unavailable.", 503) from error

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["recovery"] is not None:
                return _public(incident)
            if incident["status"] != "VERIFYING":
                raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")

            action_at = datetime.fromisoformat(incident["updated_at"])
            sli = result["sli"]
            readback = incident["_target"]["fields"]
            cause_removed = all(readback.get(field["path"]) == field["restore"] for field in incident["plan"]["diff"])
            post_action = bundle.provenance["source_profile"] == "synthetic" and bundle.start >= action_at
            observed = sli["edge"]["availability"]
            affected_routes = incident["impact"]["routes"]
            observed_routes = result["impact"]["eligible_routes"]
            recovery_failures = result["impact"]["routes"]
            same_scope = bool(affected_routes) and all(route in observed_routes for route in affected_routes)
            routes_healthy = same_scope and all(
                observed_routes[route] > 0
                and (observed_routes[route] - recovery_failures.get(route, 0)) / observed_routes[route] >= sli["objective"]
                for route in affected_routes
            )
            symptom_resolved = (post_action and routes_healthy and sli["coverage_status"] == "AVAILABLE"
                                and observed is not None and observed >= sli["objective"])
            verified = cause_removed and symptom_resolved
            incident["updated_at"] = max(action_at, self.clock_for(bundle.end).now()).isoformat()
            incident["recovery"] = {
                "verified": verified, "cause_removed": cause_removed, "symptom_resolved": symptom_resolved,
                "post_action_observations": post_action, "availability": observed, "objective": sli["objective"],
                "affected_routes_observed": same_scope,
                "observed_requests": sli["edge"]["count"], "window_start": sli["window_start"],
                "window_end": sli["window_end"], "dataset": bundle.provenance,
            }
            if verified:
                record(incident, events, "recovery_verified", actor, **incident["recovery"])
            else:
                transition(incident, events, "ESCALATED", "recovery_failed", actor=actor, **incident["recovery"])
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def close(self, incident_id: str, actor: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                msg = "A human already closed this incident."
                record(incident, events, "closure_refused", actor, reason=msg)
                return {"error": "INVALID_STATE_TRANSITION", "message": msg}
            if incident["status"] != "VERIFYING" or not (incident["recovery"] or {}).get("verified"):
                msg = "Observed recovery is required before human closure."
                record(incident, events, "closure_refused", actor, reason=msg)
                return {"error": "VERIFICATION_REQUIRED", "message": msg}
            incident["closure"] = {"actor": actor, "at": incident["updated_at"], "budget": incident["budget"]}
            transition(incident, events, "RESOLVED", "incident_resolved", actor=actor, budget=incident["budget"])
            return _public(incident)
        return self.store.mutate(incident_id, apply)
