import math
import re
import time
from collections.abc import Callable
from datetime import datetime
from hashlib import sha256

from cha_bagan.application.outbox_worker import OutboxWorker
from cha_bagan.application.pipeline import classify_severity, collect_incident
from cha_bagan.domain.ports import (
    AuditStore,
    Clock,
    FixtureSource,
    LiveTelemetryPort,
    Notification,
    OutboxPort,
    Reasoning,
    Remediation,
)
from cha_bagan.domain.services.advanced_slo import (
    detect_scrape_gap,
    evaluate_latency_sli,
    evaluate_merchant_sli,
    evaluate_verification_hold,
)
from cha_bagan.domain.services.agent_controls import (
    apply_plan_edit,
    build_takeover_record,
    build_trajectory_step,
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
from cha_bagan.domain.services.safety_chain import propose, safety_decision
from cha_bagan.domain.services.self_observability import PlatformTelemetryMonitor
from cha_bagan.domain.services.slo_evaluator import evaluate


def _public(incident: dict) -> dict:
    return {key: value for key, value in incident.items() if not key.startswith("_")}


class IncidentService:
    def __init__(self, fixtures: FixtureSource, store: AuditStore, cluster: Remediation,
                 clock_for: Callable[[datetime], Clock], config: dict, reasoning: Reasoning | None = None,
                 fault_reasoning: Reasoning | None = None, monitor: PlatformTelemetryMonitor | None = None,
                 outbox: OutboxPort | None = None, dispatch_mode: str = "sync",
                 live_telemetry: LiveTelemetryPort | None = None, notifier: Notification | None = None):
        self.fixtures, self.store, self.cluster = fixtures, store, cluster
        self.clock_for = clock_for
        self.config = config
        self.reasoning = reasoning
        self.fault_reasoning = fault_reasoning
        self.monitor = monitor or PlatformTelemetryMonitor()
        self.outbox = outbox
        self.dispatch_mode = dispatch_mode
        self.live_telemetry = live_telemetry
        self.notifier = notifier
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
        now = time.time()
        q_stats = self.outbox.queue_stats(now=now) if self.outbox is not None else None
        return self.monitor.evaluate_platform_slo(now, queue_stats=q_stats)

    def prometheus_metrics(self) -> str:
        now = time.time()
        self.monitor.record_scrape(now)
        q_stats = self.outbox.queue_stats(now=now) if self.outbox is not None else None
        return self.monitor.render_prometheus_metrics(now, queue_stats=q_stats)

    def query_live_telemetry(self, service: str, start: float, end: float, incident_id: str | None = None) -> dict:
        if not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", service):
            raise CommandError("INVALID_SERVICE_NAME", "service must match ^[A-Za-z0-9._-]{1,64}$.", 422)
        if not (math.isfinite(start) and math.isfinite(end) and end > start):
            raise CommandError("INVALID_TIME_WINDOW", "start and end must be finite with end > start.", 422)
        if incident_id is not None:
            if not isinstance(incident_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", incident_id):
                raise CommandError("INVALID_INCIDENT_ID", "incident_id must match ^[A-Za-z0-9._-]{1,64}$.", 422)
            # Verify incident exists so unvalidated IDs cannot grow per-incident budget maps unboundedly.
            self.store.get(incident_id)
        if self.live_telemetry is None:
            return {
                "mode": "fixture",
                "degraded_mode": True,
                "gap_codes": ["LIVE_TELEMETRY_NOT_CONFIGURED"],
                "message": "Set CHA_BAGAN_TELEMETRY_MODE=live to query Prometheus, Loki, and Tempo.",
            }
        return self.live_telemetry.correlate(
            promql=f'rate(http_requests_errors_total{{service="{service}"}}[5m])',
            exemplar_promql=f'http_request_duration_seconds_bucket{{service="{service}"}}',
            logql=f'{{service="{service}"}}',
            traceql=f'{{resource.service.name="{service}" && status=error}}',
            start=start,
            end=end,
            step="60s",
            incident_id=incident_id,
        )

    def remediation_mode(self) -> str:
        return str(self.config.get("adapters", {}).get("remediation", "simulated"))

    def scenarios(self) -> list[dict]:
        return self.fixtures.list_scenarios()

    def services(self) -> dict:
        slo = self.config.get("slo", {})
        return {
            "default_service": slo.get("service", "payments-api"),
            "objective": slo.get("objective", 0.999),
            "budget_days": slo.get("budget_days", 30),
            "edge_services": list(slo.get("edge_services", ())),
            "internal_only_services": list(slo.get("internal_only_services", ())),
        }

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
                remediation_mode=self.remediation_mode(),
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
        recompute_cfg = {**base_slo, "objective": objective}
        result = evaluate(bundle, recompute_cfg)
        result["sli"]["latency"] = evaluate_latency_sli(bundle, recompute_cfg)
        result["sli"]["merchant"] = evaluate_merchant_sli(bundle, recompute_cfg)
        result["sli"]["scrape_gap"] = detect_scrape_gap(bundle)
        severity, severity_reason = classify_severity(result, incident.get("attributed_cause"))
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
                if override_fields.get("object_name") or override_fields.get("object_kind"):
                    updated["status"] = "ATTRIBUTED"
                    updated.setdefault("object_kind", "Resource")
                    updated.setdefault("object_name", updated["object_kind"])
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

                if incident["status"] not in ("EXECUTING", "VERIFYING", "RESOLVED"):
                    if incident["approval"] is not None:
                        prior_approval = incident["approval"]
                        incident["approval"] = None
                        record(
                            incident, events, "approval_invalidated", actor,
                            reason="Attribution corrected; prior approval invalidated and re-approval required.",
                            prior_actor=prior_approval.get("actor"),
                        )
                    rebound_clock = self.clock_for(datetime.fromisoformat(incident["updated_at"]))
                    new_decision = safety_decision(
                        updated, self.config["policies"], rebound_clock,
                        remediation_mode=self.remediation_mode(),
                    )
                    new_plan = propose(updated, new_decision, incident["impact"])
                    incident["safety_decision"] = new_decision
                    incident["plan"] = new_plan
                    incident["_target"] = (
                        {
                            "revision": new_plan["revision"],
                            "fields": {field["path"]: field["expected"] for field in new_plan["diff"]},
                        }
                        if new_plan else None
                    )
                    if new_plan is not None and new_decision["refusing_guard"] is None:
                        if incident["status"] == "NEEDS_REVIEW":
                            transition(incident, events, "ATTRIBUTING", "attribution_reopened", actor=actor)
                            transition(incident, events, "ATTRIBUTED", "cause_attributed", actor=actor,
                                       target=new_plan["target"])
                            transition(incident, events, "PLANNING", "planning_started", actor=actor)
                            transition(incident, events, "AWAITING_APPROVAL", "plan_proposed", actor=actor,
                                       target=new_plan["target"], revision=new_plan["revision"])
                        else:
                            record(
                                incident, events, "plan_regenerated", actor,
                                target=new_plan["target"], revision=new_plan["revision"],
                            )
                    elif new_decision["refusing_guard"] is not None and incident["status"] == "AWAITING_APPROVAL":
                        transition(
                            incident, events, "ESCALATED", "action_refused", actor=actor,
                            guard=new_decision["refusing_guard"], reason=new_decision["reason"],
                        )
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
                attributed_fields = (incident.get("attributed_cause") or {}).get("fields") or []
                required_paths = {
                    f["path"] for f in attributed_fields
                    if isinstance(f, dict) and f.get("path") and f.get("path") in target_fields
                }
                if not required_paths:
                    required_paths = {
                        f["path"] for f in existing_diff if isinstance(f, dict) and f.get("path")
                    }
                updated_paths = {item.get("path") for item in diff_updates if isinstance(item, dict)}
                missing_paths = sorted(required_paths - updated_paths)
                if missing_paths:
                    raise CommandError(
                        "INVALID_PLAN_EDIT",
                        f"Plan diff must preserve all attributed root-cause fields; missing: {', '.join(missing_paths)}.",
                        422,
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

    def resume(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        control = self.get_control_state()
        if control["kill_switch_active"]:
            raise CommandError("KILL_SWITCH_ACTIVE", "Cannot resume agent while kill switch is active.")

        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] == "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Resolved incidents must be reopened rather than resumed.")
            if not incident.get("taken_over") and incident["status"] != "ESCALATED":
                raise CommandError("INVALID_STATE_TRANSITION", "Incident is neither taken over nor escalated.")
            incident["taken_over"] = False
            incident["takeover"] = None
            incident["autonomy_level"] = control["effective_autonomy"]
            if incident["status"] == "ESCALATED":
                transition(incident, events, "PLANNING", "agent_resumed", actor=actor, role=role, rationale=rationale)
            else:
                record(incident, events, "agent_resumed", actor, role=role, rationale=rationale)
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
        enqueued_job: dict | None = None

        def enqueue_apply(incident: dict, events: list[dict]) -> dict:
            nonlocal enqueued_job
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
                outcome = prior["outcome"]
                if outcome.get("queued") and self.outbox is not None:
                    durable = self.outbox.get_receipt(incident_id, key)
                    if durable is not None and isinstance(durable.get("receipt"), dict):
                        outcome = durable["receipt"]
                        incident["_receipts"][key] = {"payload": payload, "outcome": outcome}
                record(incident, events, "action_replayed", receipt_id=outcome["receipt_id"])
                return {**outcome, "replayed": True}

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
            if control["effective_autonomy"] == "L0":
                msg = "Autonomy is L0 (observe-only); remediation execution is disabled."
                record(incident, events, "action_refused", guard="autonomy_level", reason=msg)
                return {"error": "AUTONOMY_L0_OBSERVE_ONLY", "guard": "autonomy_level", "message": msg}
            if control["effective_autonomy"] == "L1":
                msg = "Autonomy is L1 (suggest-only); raise autonomy to L2 (with approval) or L3 to execute actions."
                record(incident, events, "action_refused", guard="autonomy_level", reason=msg)
                return {"error": "AUTONOMY_L1_SUGGEST_ONLY", "guard": "autonomy_level", "message": msg}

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
            job_payload = {
                "target": request["target"],
                "revision": request["revision"],
                "actor": actor,
                "receipt_id": receipt_id,
            }
            if self.outbox is not None:
                incident["_pending_outbox_job"] = {
                    "incident_id": incident_id,
                    "idempotency_key": key,
                    "payload": job_payload,
                }
            enqueued_job = {
                "id": 0,
                "incident_id": incident_id,
                "idempotency_key": key,
                "payload": job_payload,
            }
            transition(
                incident, events, "EXECUTING", "action_queued",
                actor=actor, receipt_id=receipt_id,
            )
            queued_outcome = {
                "receipt_id": receipt_id,
                "outbox_job_id": None,
                "status": incident["status"],
                "queued": True,
                "target": plan["target"],
                "simulated": self.remediation_mode() != "git_pr",
                "replayed": False,
                "actor": actor,
                "queued_at": incident["updated_at"],
                "diff": plan["diff"],
            }
            incident["_receipts"][key] = {"payload": payload, "outcome": queued_outcome}
            return queued_outcome

        queued = self.store.mutate(incident_id, enqueue_apply)
        if "error" in queued or queued.get("replayed") or not queued.get("queued"):
            return queued

        # Fallback enqueue if a non-SQLite store did not commit _pending_outbox_job atomically.
        if self.outbox is not None and queued.get("outbox_job_id") is None:
            job_row = self.outbox.enqueue(
                incident_id,
                request["idempotency_key"],
                {
                    "target": request["target"],
                    "revision": request["revision"],
                    "actor": queued["actor"],
                    "receipt_id": queued["receipt_id"],
                },
            )
            queued["outbox_job_id"] = job_row["id"]

        if self.dispatch_mode == "async" and self.outbox is not None:
            return queued

        # Standalone sync mode still executes through the exact same fenced OutboxWorker path.
        if self.outbox is not None:
            def pre_check(job: dict) -> tuple[bool, str | None]:
                state = self.get_control_state()
                if state["kill_switch_active"]:
                    return False, "KILL_SWITCH_ACTIVE"
                inc = self.store.get(job["incident_id"])
                if inc.get("taken_over"):
                    return False, "OPERATOR_TAKEOVER_ACTIVE"
                return True, None

            worker = OutboxWorker(
                self.outbox, self.execute_outbox_job, pre_check=pre_check, worker_id="inline-outbox-worker",
            )
            worker_res = worker.process_once(job_id=queued.get("outbox_job_id"))
            if worker_res and worker_res.get("status") == "COMPLETED" and isinstance(worker_res.get("receipt"), dict):
                return worker_res["receipt"]
            refreshed = self.store.get(incident_id)
            prior = refreshed.get("_receipts", {}).get(request["idempotency_key"])
            if prior and isinstance(prior.get("outcome"), dict) and not prior["outcome"].get("queued"):
                return prior["outcome"]
            err_code = str((worker_res or {}).get("reason") or (worker_res or {}).get("error") or "OUTBOX_EXECUTION_FAILED")
            def mark_escalated(inc: dict, evs: list[dict]) -> dict:
                if inc["status"] == "EXECUTING":
                    transition(inc, evs, "ESCALATED", "action_failed", reason=err_code, receipt_id=queued["receipt_id"])
                failure = {"error": err_code, "message": err_code, "receipt_id": queued["receipt_id"]}
                inc["_receipts"][request["idempotency_key"]] = {
                    "payload": {"target": request["target"], "revision": request["revision"]},
                    "outcome": failure,
                }
                return failure
            return self.store.mutate(incident_id, mark_escalated)

        return self.execute_outbox_job(enqueued_job or {
            "id": 0, "incident_id": incident_id, "idempotency_key": request["idempotency_key"],
            "payload": {"target": request["target"], "revision": request["revision"], "actor": queued["actor"],
                        "receipt_id": queued["receipt_id"]},
        }, fence_token=0)

    def execute_outbox_job(self, job: dict, *, fence_token: int) -> dict:
        incident_id = job["incident_id"]
        key = job["idempotency_key"]
        job_id = int(job.get("id", 0))
        req_payload = job["payload"]

        # Re-check active fence BEFORE mutating the target so a stale worker can never apply.
        if self.outbox is not None and job_id > 0 and not self.outbox.is_fence_active(job_id, fence_token):
            raise CommandError("STALE_FENCE_REJECTED", f"Worker fence {fence_token} is no longer active for job {job_id}.")

        control = self.get_control_state()
        if control["kill_switch_active"]:
            raise CommandError("KILL_SWITCH_ACTIVE", "Kill switch is active; refusing target mutation.")
        if control["effective_autonomy"] in ("L0", "L1"):
            raise CommandError(
                f"AUTONOMY_{control['effective_autonomy']}_BLOCKED",
                f"Autonomy {control['effective_autonomy']} does not permit executing remediation.",
            )

        def apply_mutation(incident: dict, events: list[dict]) -> dict:
            if incident.get("taken_over"):
                raise CommandError("OPERATOR_TAKEOVER_ACTIVE", "Operator takeover active; refusing target mutation.")
            prior = incident["_receipts"].get(key)
            if prior and isinstance(prior.get("outcome"), dict) and not prior["outcome"].get("queued"):
                return prior["outcome"]
            if incident["status"] != "EXECUTING":
                raise CommandError(
                    "INVALID_STATE_TRANSITION",
                    f"Outbox job expects EXECUTING incident, found {incident['status']}.",
                )
            if self.outbox is not None and job_id > 0 and not self.outbox.is_fence_active(job_id, fence_token):
                raise CommandError("STALE_FENCE_REJECTED", f"Worker fence {fence_token} expired before apply.")

            plan = incident["plan"]
            if plan is None:
                raise CommandError("INVALID_STATE_TRANSITION", "No executable remediation plan exists.")
            actor = str(req_payload.get("actor") or "worker")
            receipt_id = str(req_payload.get("receipt_id") or "ACT-" + sha256(f"{incident_id}:{key}".encode()).hexdigest()[:16])
            payload_sig = {"target": req_payload["target"], "revision": req_payload["revision"]}

            target_payload = {
                **(incident["_target"] or {}),
                "idempotency_key": key,
                "approved_by": actor,
                "fence_token": fence_token,
            }
            plan_payload = {
                **plan,
                **({"file": incident["attributed_cause"]["file"]}
                   if incident["attributed_cause"].get("file") and "file" not in plan else {}),
            }
            try:
                incident["_target"] = self.cluster.apply(target_payload, plan_payload)
            except CommandError as error:
                if "CONTROLLER_REVERT" in str(error):
                    self.monitor.record_controller_revert(
                        plan["target"], str(error), timestamp_epoch=time.time(),
                    )
                transition(incident, events, "ESCALATED", "action_failed", reason=str(error), receipt_id=receipt_id)
                failure = {"error": error.code, "message": str(error), "receipt_id": receipt_id, "fence_token": fence_token}
                incident["_receipts"][key] = {"payload": payload_sig, "outcome": failure}
                return failure

            transition(
                incident, events, "VERIFYING", "action_applied",
                actor=actor, receipt_id=receipt_id, outbox_job_id=job_id, fence_token=fence_token,
                target=plan["target"], diff=plan["diff"], evidence=incident["attributed_cause"]["evidence"],
            )
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "execution",
                    {"target": plan["target"], "outbox_job_id": job_id, "fence_token": fence_token},
                    f"Executed {plan['action_type']} via fenced outbox worker (fence={fence_token}).",
                    "open_revert_pr" if self.remediation_mode() == "git_pr" else "execute_remediation",
                    {"target": plan["target"], "revision": plan["revision"], "idempotency_key": key},
                    f"status=VERIFYING, receipt_id={receipt_id}",
                    ["FENCE_VERIFIED", f"OUTBOX_JOB_{job_id}"], 15,
                )
            )
            incident["trajectory"] = traj
            git_receipt = incident["_target"].get("git_pr_receipt") if isinstance(incident["_target"], dict) else None
            outcome = {
                "receipt_id": receipt_id,
                "outbox_job_id": job_id,
                "fence_token": fence_token,
                "status": incident["status"],
                "queued": False,
                "target": plan["target"],
                "simulated": git_receipt is None,
                "replayed": False,
                "actor": actor,
                "applied_at": incident["updated_at"],
                "diff": plan["diff"],
                **({"git_pr_receipt": git_receipt} if git_receipt is not None else {}),
            }
            incident["_receipts"][key] = {"payload": payload_sig, "outcome": outcome}
            self.monitor.record_heartbeat(time.time())
            return outcome

        return self.store.mutate(incident_id, apply_mutation)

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
            result["sli"]["latency"] = evaluate_latency_sli(bundle, current["_slo_config"])
            result["sli"]["merchant"] = evaluate_merchant_sli(bundle, current["_slo_config"])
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
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "verification",
                    {"dataset": bundle.provenance.get("dataset_id"), "hold_seconds": hold_seconds},
                    f"Evaluated recovery hold: cause_removed={verdict['cause_removed']}, "
                    f"symptom_resolved={verdict['symptom_resolved']}.",
                    "verify_recovery",
                    {"incident_id": incident_id, "actor": actor},
                    f"verified={verified}, status={incident['status']}",
                    ["RECOVERY_VERIFIED"] if verified else ["RECOVERY_FAILED"], 11,
                )
            )
            incident["trajectory"] = traj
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
            traj = list(incident.get("trajectory") or ())
            traj.append(
                build_trajectory_step(
                    len(traj) + 1, "closure",
                    {"actor": actor, "verified": True},
                    f"Operator {actor} closed incident after verified recovery.",
                    "close_incident",
                    {"incident_id": incident_id, "actor": actor},
                    "status=RESOLVED",
                    ["HUMAN_CLOSURE_RECORDED"], 5,
                )
            )
            incident["trajectory"] = traj
            return _public(incident)
        return self.store.mutate(incident_id, apply)

    def reopen(self, incident_id: str, actor: str, role: str, rationale: str) -> dict:
        def apply(incident: dict, events: list[dict]) -> dict:
            if incident["status"] != "RESOLVED":
                raise CommandError("INVALID_STATE_TRANSITION", "Only RESOLVED incidents can be reopened.")
            # Preserve prior closure record and history while returning to ATTRIBUTING per §9.
            incident["reopened"] = {"actor": actor, "role": role, "rationale": rationale, "at": incident["updated_at"]}
            incident["recovery"] = None
            transition(incident, events, "ATTRIBUTING", "incident_reopened", actor=actor, role=role, rationale=rationale)
            return _public(incident)
        return self.store.mutate(incident_id, apply)
