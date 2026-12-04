import time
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
from cha_bagan.domain.services.advanced_slo import evaluate_verification_hold
from cha_bagan.domain.services.agent_controls import (
    apply_plan_edit,
    build_takeover_record,
    can_auto_execute,
    check_approval_timeout,
    compute_calibration_metrics,
    effective_autonomy,
    generate_post_incident_review,
)
from cha_bagan.domain.services.lifecycle import (
    CommandError,
    NotFoundError,
    record,
    transition,
)
from cha_bagan.domain.services.self_observability import PlatformTelemetryMonitor
from cha_bagan.domain.services.slo_evaluator import evaluate


def _public(incident: dict) -> dict:
    return {key: value for key, value in incident.items() if not key.startswith("_")}


class IncidentService:
    def __init__(self, fixtures: FixtureSource, store: AuditStore, cluster: Remediation,
                 clock_for: Callable[[datetime], Clock], config: dict, reasoning: Reasoning | None = None,
                 fault_reasoning: Reasoning | None = None, monitor: PlatformTelemetryMonitor | None = None):
        self.fixtures, self.store, self.cluster = fixtures, store, cluster
        self.clock_for = clock_for
        self.config = config
        self.reasoning = reasoning
        self.fault_reasoning = fault_reasoning
        self.monitor = monitor or PlatformTelemetryMonitor()
        self.monitor.record_heartbeat(time.time())

    def get_control_state(self) -> dict:
        controls = self.store.get_controls()
        configured = controls.get("autonomy_level", "L2")
        kill_switch = controls.get("kill_switch", "false") == "true"
        return {
            "configured_autonomy": configured,
            "kill_switch_active": kill_switch,
            "effective_autonomy": effective_autonomy(configured, kill_switch),
        }

    def set_autonomy(self, level: str, actor: str, rationale: str) -> dict:
        try:
            effective_autonomy(level, False)
        except ValueError as err:
            raise CommandError("INVALID_AUTONOMY_LEVEL", str(err), 422) from err
        self.store.set_controls({
            "autonomy_level": level, "autonomy_updated_by": actor, "autonomy_rationale": rationale,
        })
        return {**self.get_control_state(), "actor": actor, "rationale": rationale}

    def set_kill_switch(self, active: bool, actor: str, rationale: str) -> dict:
        self.store.set_controls({
            "kill_switch": "true" if active else "false",
            "kill_switch_updated_by": actor, "kill_switch_rationale": rationale,
        })
        return {**self.get_control_state(), "actor": actor, "rationale": rationale}

    def platform_observability(self) -> dict:
        return self.monitor.evaluate_platform_slo(time.time())

    def prometheus_metrics(self) -> str:
        now = time.time()
        self.monitor.record_scrape(now)
        return self.monitor.render_prometheus_metrics(now)

    def remediation_mode(self) -> str:
        return str(self.config.get("adapters", {}).get("remediation", "simulated"))

    def scenarios(self) -> list[dict]:
        return self.fixtures.list_scenarios()

    def run_scenario(self, dataset_id: str) -> dict:
        started = time.perf_counter()
        if not any(item["id"] == dataset_id for item in self.fixtures.list_scenarios(include_variants=True)):
            self.monitor.record_stage_span(
                "collect", (time.perf_counter() - started) * 1000, False,
                {"dataset_id": dataset_id}, timestamp_epoch=time.time(),
            )
            raise NotFoundError(dataset_id)
        try:
            bundle = self.fixtures.load(dataset_id)
            if bundle.provenance["source_profile"] != "synthetic":
                raise CommandError("SOURCE_UNSUPPORTED", "This replay accepts the synthetic source profile.")
            corrections = self.store.list_corrections()
            control = self.get_control_state()
            active_reasoning = (
                self.fault_reasoning
                if bundle.provenance.get("reasoning_adapter") == "fault" and self.fault_reasoning is not None
                else self.reasoning
            )
            incident, events = collect_incident(
                bundle, self.config["slo"], self.config["policies"],
                self.clock_for(bundle.end), reasoning=active_reasoning, corrections=corrections,
                autonomy_level=control["configured_autonomy"], kill_switch_active=control["kill_switch_active"],
            )
            stored = self.store.create(incident, events)
        except Exception:
            self.monitor.record_stage_span(
                "pipeline", (time.perf_counter() - started) * 1000, False,
                {"dataset_id": dataset_id}, timestamp_epoch=time.time(),
            )
            raise
        now = time.time()
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.monitor.record_stage_span(
            "pipeline", elapsed_ms, True, {"dataset_id": dataset_id}, timestamp_epoch=now,
        )
        self.monitor.record_heartbeat(now)
        reasoning_rep = incident.get("reasoning") or {}
        if reasoning_rep:
            degraded = "fallback" in str(reasoning_rep.get("mode", ""))
            self.monitor.record_dependency_call(
                "reasoning", elapsed_ms, ok=not degraded, degraded=degraded, timestamp_epoch=now,
            )
        return _public(stored)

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

    def trajectory(self, incident_id: str) -> list[dict]:
        return list(self.store.get(incident_id).get("trajectory", ()))

    def pir(self, incident_id: str) -> dict:
        incident = self.store.get(incident_id)
        events = self.store.history(incident_id)
        return generate_post_incident_review(_public(incident), events)

    def calibration(self) -> dict:
        incidents = self.store.list()
        corrections = self.store.list_corrections()
        return compute_calibration_metrics(incidents, corrections)

    def edit_plan(self, incident_id: str, actor: str, role: str, rationale: str,
                  step_updates: list[dict] | None = None, diff_updates: list[dict] | None = None) -> dict:
        saved_correction: dict | None = None

        def apply(incident: dict, events: list[dict]) -> dict:
            nonlocal saved_correction
            if incident["plan"] is None or incident["status"] in ("EXECUTING", "VERIFYING", "RESOLVED"):
                raise CommandError("INVALID_STATE_TRANSITION", "Plan can only be edited before execution.")
            if incident["approval"] is not None:
                raise CommandError("INVALID_STATE_TRANSITION", "Approved plans cannot be edited after approval.")
            if diff_updates is not None:
                existing_diff = incident["plan"].get("diff") or []
                target_fields = (incident.get("_target") or {}).get("fields") or {}
                if existing_diff and not diff_updates:
                    raise CommandError("INVALID_PLAN_EDIT", "Cannot clear required restoration diff fields.", 422)
                for item in diff_updates:
                    if item.get("path") not in target_fields:
                        raise CommandError(
                            "INVALID_PLAN_EDIT", f"Unknown target diff field: {item.get('path')}.", 422,
                        )
            try:
                updated_plan, correction = apply_plan_edit(
                    incident["plan"], actor, role, rationale,
                    step_updates=step_updates, diff_updates=diff_updates, edited_at=incident["updated_at"],
                )
            except (TypeError, ValueError) as err:
                raise CommandError("INVALID_PLAN_EDIT", str(err), 422) from err
            incident["plan"] = updated_plan
            saved_correction = {"incident_id": incident_id, "kind": "plan_edit", **correction}
            record(incident, events, "plan_edited", actor, role=role, rationale=rationale)
            return _public(incident)

        result = self.store.mutate(incident_id, apply)
        if saved_correction is not None:
            self.store.save_correction(saved_correction)
        return result

    def takeover(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Resolved incidents cannot be taken over.")
            rec = build_takeover_record(incident_id, actor, role, rationale, incident["updated_at"])
            incident["taken_over"] = True
            incident["takeover"] = rec
            incident["autonomy_level"] = "L0"
            record(incident, events, "operator_takeover", actor, role=role, rationale=rationale)
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def check_timeout(self, incident_id: str, now_iso: str | None = None) -> dict:
        parsed_now: datetime | None = None
        if now_iso is not None:
            try:
                parsed_now = datetime.fromisoformat(now_iso)
            except ValueError as err:
                raise CommandError("INVALID_TIMESTAMP", "now_iso must be a valid ISO-8601 timestamp.", 422) from err
            if parsed_now.tzinfo is None:
                raise CommandError("INVALID_TIMESTAMP", "now_iso must include a timezone offset.", 422)

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] != "AWAITING_APPROVAL":
                return {"timed_out": False, "status": incident["status"], "auto_approved": False}
            requested_at = datetime.fromisoformat(incident["updated_at"])
            now = parsed_now if parsed_now is not None else requested_at
            timeout_s = int(self.config["policies"].get("approval_timeout_seconds", 900))
            verdict = check_approval_timeout(requested_at, now, timeout_seconds=timeout_s)
            if verdict["timed_out"]:
                incident["updated_at"] = now.isoformat()
                transition(incident, events, "ESCALATED", "approval_timed_out", reason=verdict["reason"])
            return {**verdict, "status": incident["status"]}
        return self.store.mutate(incident_id, apply)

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

            control = self.get_control_state()
            if control["kill_switch_active"]:
                msg = "Kill switch is active (autonomy forced to L0); automated execution is halted."
                record(incident, events, "action_refused", guard="kill_switch", reason=msg)
                return {"error": "KILL_SWITCH_ACTIVE", "guard": "kill_switch", "message": msg}
            if incident.get("taken_over"):
                msg = "An operator has taken over this incident (autonomy forced to L0)."
                record(incident, events, "action_refused", guard="operator_takeover", reason=msg)
                return {"error": "OPERATOR_TAKEOVER_ACTIVE", "guard": "operator_takeover", "message": msg}

            approval = incident["approval"]
            auto_ok, _auto_reason = can_auto_execute(
                control["configured_autonomy"], control["kill_switch_active"], plan, decision,
            )
            if (not approval or approval["decision"] != "approve") and not auto_ok:
                record(incident, events, "action_refused", guard=None, reason=decision["reason"])
                return {"error": "APPROVAL_REQUIRED", "guard": None, "message": decision["reason"]}

            if request["revision"] != plan["revision"]:
                msg = "Requested revision does not match the approved proposal."
                record(incident, events, "action_refused", reason=msg)
                return {"error": "TARGET_DRIFT", "message": msg}

            actor = approval["actor"] if approval and approval["decision"] == "approve" else "agent-L3"
            receipt_id = "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16]
            transition(incident, events, "EXECUTING", "action_started", actor=actor, receipt_id=receipt_id)
            target_payload = {
                **(incident["_target"] or {}),
                "idempotency_key": key,
                "approved_by": actor,
            }
            plan_payload = {
                **plan,
                **({"file": incident["attributed_cause"]["file"]}
                   if incident["attributed_cause"].get("file") and "file" not in plan else {}),
            }
            try:
                incident["_target"] = self.cluster.apply(target_payload, plan_payload)
            except CommandError as error:
                transition(incident, events, "ESCALATED", "action_failed", reason=str(error), receipt_id=receipt_id)
                failure = {"error": error.code, "message": str(error), "receipt_id": receipt_id}
                incident["_receipts"][key] = {"payload": payload, "outcome": failure}
                return failure
            transition(incident, events, "VERIFYING", "action_applied", actor=actor, receipt_id=receipt_id,
                       target=plan["target"], diff=plan["diff"], evidence=incident["attributed_cause"]["evidence"])
            git_receipt = incident["_target"].get("git_pr_receipt") if isinstance(incident["_target"], dict) else None
            outcome = {
                "receipt_id": receipt_id, "status": incident["status"], "target": plan["target"],
                "simulated": git_receipt is None, "replayed": False, "actor": actor,
                "applied_at": incident["updated_at"], "diff": plan["diff"],
                **({"git_pr_receipt": git_receipt} if git_receipt is not None else {}),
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
            hold_seconds = int(self.config["policies"].get("verification_hold_seconds", 60))
            verdict = evaluate_verification_hold(incident, bundle, result, action_at, hold_seconds=hold_seconds)
            verified = verdict["verified"]
            incident["updated_at"] = max(action_at, self.clock_for(bundle.end).now()).isoformat()
            incident["recovery"] = {
                **verdict,
                "window_start": sli["window_start"], "window_end": sli["window_end"], "dataset": bundle.provenance,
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
