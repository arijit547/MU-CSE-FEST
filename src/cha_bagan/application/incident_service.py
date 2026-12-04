from collections.abc import Callable
from datetime import datetime
from hashlib import sha256

from cha_bagan.application.pipeline import collect_incident
from cha_bagan.domain.ports import AuditStore, Clock, FixtureSource, Remediation
from cha_bagan.domain.services.lifecycle import CommandError, record, transition
from cha_bagan.domain.services.slo_evaluator import evaluate


def _public(incident: dict) -> dict:
    return {key: value for key, value in incident.items() if not key.startswith("_")}


class IncidentService:
    def __init__(self, fixtures: FixtureSource, store: AuditStore, cluster: Remediation,
                 clock_for: Callable[[datetime], Clock], config: dict):
        self.fixtures, self.store, self.cluster = fixtures, store, cluster
        self.clock_for = clock_for
        self.config = config

    def scenarios(self) -> list[dict]:
        return self.fixtures.list_scenarios()

    def run_scenario(self, dataset_id: str) -> dict:
        if not any(item["id"] == dataset_id for item in self.scenarios()):
            raise KeyError(dataset_id)
        bundle = self.fixtures.load(dataset_id)
        if bundle.provenance["source_profile"] != "synthetic":
            raise CommandError("SOURCE_UNSUPPORTED", "This replay accepts the synthetic source profile.")
        incident, events = collect_incident(bundle, self.config["slo"], self.config["policies"],
                                            self.clock_for(bundle.end))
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
        raise KeyError(record_id)

    def health(self) -> bool:
        self.fixtures.list_scenarios()
        return self.store.ping()

    def recompute_slo(self, incident_id: str, objective: float) -> dict:
        stored = self.store.get(incident_id)["provenance"]
        bundle = self.fixtures.load(stored["dataset_id"])
        if bundle.provenance["sha256"] != stored["sha256"]:
            raise CommandError("FIXTURE_CHANGED", "Restore the original fixture to recompute this replay.")
        result = evaluate(bundle, {**self.config["slo"], "objective": objective})
        return {**result, "provenance": stored}

    def approve(self, incident_id: str, actor: str, decision: str) -> dict:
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
                transition(incident, events, "ESCALATED", "plan_rejected", actor=actor)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def act(self, incident_id: str, request: dict) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            plan = incident["plan"]
            if plan is None or request["target"] != plan["target"]:
                raise KeyError(request["target"])

            key = request["idempotency_key"]
            payload = {"target": request["target"], "revision": request["revision"]}
            prior = incident["_receipts"].get(key)
            if prior:
                if prior["payload"] != payload:
                    raise CommandError("IDEMPOTENCY_CONFLICT", "This key already belongs to a different action payload.")
                record(incident, events, "action_replayed", receipt_id=prior["outcome"]["receipt_id"])
                return {**prior["outcome"], "replayed": True}

            decision = incident["safety_decision"]
            guard = decision["refusing_guard"]
            approval = incident["approval"]
            if guard or not approval or approval["decision"] != "approve":
                code = "ACTION_REFUSED" if guard else "APPROVAL_REQUIRED"
                record(incident, events, "action_refused", guard=guard, reason=decision["reason"])
                return {"error": code, "guard": guard, "message": decision["reason"]}

            if incident["status"] != "AWAITING_APPROVAL":
                raise CommandError("INVALID_STATE_TRANSITION", "An approved action is no longer pending.")
            if request["revision"] != plan["revision"]:
                raise CommandError("TARGET_DRIFT", "Requested revision does not match the approved proposal.")

            actor = approval["actor"]
            receipt_id = "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16]
            transition(incident, events, "EXECUTING", "action_started", actor=actor, receipt_id=receipt_id)
            try:
                incident["_target"] = self.cluster.apply(incident["_target"], plan)
            except CommandError as error:
                transition(incident, events, "ESCALATED", "action_failed", reason=str(error), receipt_id=receipt_id)
                return {"error": error.code, "message": str(error)}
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
        dataset = self.config["fixtures"]["recovery_dataset"]
        current = self.store.get(incident_id)
        if current["recovery"] is not None:
            return _public(current)
        if current["status"] != "VERIFYING":
            raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")
        try:
            bundle = self.fixtures.load(dataset)
        except (KeyError, OSError, ValueError) as error:
            raise CommandError("RECOVERY_DATA_UNAVAILABLE", "The configured recovery sample is unavailable.", 503) from error
        result = evaluate(bundle, current["_slo_config"])

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["recovery"] is not None:
                return _public(incident)
            if incident["status"] != "VERIFYING":
                raise CommandError("INVALID_STATE_TRANSITION", "An applied simulated action must be awaiting verification.")

            action_at = datetime.fromisoformat(incident["updated_at"])
            sli = result["sli"]
            readback = incident["_target"]["fields"]
            cause_removed = all(readback.get(field["path"]) == field["restore"] for field in incident["plan"]["diff"])
            post_action = (bundle.provenance["source_profile"] == "synthetic" and bundle.start >= action_at
                           and datetime.fromisoformat(sli["window_start"]) >= action_at)
            observed = sli["edge"]["availability"]
            affected_routes = incident["impact"]["routes"]
            observed_routes = result["impact"]["eligible_routes"]
            same_scope = all(route in observed_routes for route in affected_routes)
            symptom_resolved = (post_action and same_scope and sli["coverage_status"] == "AVAILABLE"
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
                raise CommandError("INVALID_STATE_TRANSITION", "A human already closed this incident.")
            if incident["status"] != "VERIFYING" or not (incident["recovery"] or {}).get("verified"):
                raise CommandError("VERIFICATION_REQUIRED", "Observed recovery is required before human closure.")
            incident["closure"] = {"actor": actor, "at": incident["updated_at"], "budget": incident["budget"]}
            transition(incident, events, "RESOLVED", "incident_resolved", actor=actor, budget=incident["budget"])
            return _public(incident)
        return self.store.mutate(incident_id, apply)
