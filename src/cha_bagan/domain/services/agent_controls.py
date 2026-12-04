import json
from datetime import datetime
from hashlib import sha256
from typing import Any

from cha_bagan.domain.services.guardrails import detect_repeated_plan_loop

AUTONOMY_LEVELS: tuple[str, ...] = ("L0", "L1", "L2", "L3")
L3_ALLOWLISTED_ACTIONS: frozenset[str] = frozenset(
    {"retry_with_backoff", "refresh", "circuit_break_route"}
)
_L3_BLOCKING_APPROVAL_GUARDS: frozenset[str] = frozenset(
    {"human_recency", "emergency_record", "self_heal_git_pr"}
)

ALLOWED_TOOLS: dict[str, dict[str, Any]] = {
    "query_metrics": {"write": False, "required_args": ("service",)},
    "query_logs": {"write": False, "required_args": ("service",)},
    "get_trace": {"write": False, "required_args": ("trace_id",)},
    "list_changes": {"write": False, "required_args": ("service",)},
    "propose_attribution": {"write": False, "required_args": ("incident_id", "evidence_ids")},
    "propose_plan": {"write": False, "required_args": ("incident_id", "target")},
    "open_revert_pr": {"write": True, "required_args": ("target", "revision")},
}

_ACTION_EVENT_TYPES: frozenset[str] = frozenset(
    {"action_started", "action_applied", "action_failed", "action_refused", "action_replayed"}
)
_CHECKPOINT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "attribution_confirmed",
        "attribution_corrected",
        "plan_approved",
        "plan_rejected",
        "plan_edited",
        "agent_taken_over",
        "operator_takeover",
        "kill_switch_activated",
        "autonomy_changed",
        "incident_resolved",
    }
)


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string.")
    return value.strip()


def effective_autonomy(requested_level: str, kill_switch_active: bool) -> str:
    """Resolve effective autonomy level; kill switch drops any level to L0 immediately."""
    if requested_level not in AUTONOMY_LEVELS:
        raise ValueError(f"Unsupported autonomy level: {requested_level!r}")
    return "L0" if kill_switch_active else requested_level


def can_auto_execute(
    autonomy_level: str,
    kill_switch_active: bool,
    plan: dict,
    safety_decision: dict,
) -> tuple[bool, str]:
    """Evaluate R15 autonomy and safety-chain policy outside the model."""
    level = effective_autonomy(autonomy_level, kill_switch_active)
    if kill_switch_active or level == "L0":
        return False, "KILL_SWITCH_OR_L0_OBSERVE_ONLY"

    safety = safety_decision or {}
    refusing_guard = safety.get("refusing_guard")
    if refusing_guard:
        return False, f"REFUSED_BY_{refusing_guard}"

    if level in ("L1", "L2"):
        return False, f"HUMAN_APPROVAL_REQUIRED_AT_{level}"

    if not isinstance(plan, dict):
        return False, "L3_REQUIRES_HUMAN_APPROVAL"

    reversibility = plan.get("reversibility")
    has_reversibility = isinstance(reversibility, str) and bool(reversibility.strip())
    approval_guards = set(safety.get("approval_guards") or ())
    allowed_at_l3 = (
        plan.get("idempotency_class") == "idempotent"
        and plan.get("reversible") is True
        and has_reversibility
        and plan.get("action_type") in L3_ALLOWLISTED_ACTIONS
        and approval_guards.isdisjoint(_L3_BLOCKING_APPROVAL_GUARDS)
        and not plan.get("requires_git_pr", False)
    )
    if allowed_at_l3:
        return True, "ALLOWED_L3_GUARDRAILED"
    return False, "L3_REQUIRES_HUMAN_APPROVAL"


def validate_tool_call(tool: str, arguments: dict) -> tuple[bool, list[str]]:
    """Enforce R16 tool allowlist, required arguments, and write-tool safety flags."""
    spec = ALLOWED_TOOLS.get(tool)
    if spec is None:
        return False, ["TOOL_NOT_ALLOWLISTED"]
    if not isinstance(arguments, dict):
        return False, ["INVALID_TOOL_ARGUMENTS"]

    violations: list[str] = []
    for arg in spec["required_args"]:
        val = arguments.get(arg)
        if arg not in arguments or val is None or (isinstance(val, str) and not val.strip()):
            violations.append(f"MISSING_TOOL_ARG:{arg}")

    if spec["write"]:
        idem_key = arguments.get("idempotency_key")
        if not isinstance(idem_key, str) or not idem_key.strip():
            violations.append("WRITE_TOOL_REQUIRES_IDEMPOTENCY_KEY")
        if not isinstance(arguments.get("dry_run"), bool):
            violations.append("WRITE_TOOL_REQUIRES_DRY_RUN_FLAG")

    return len(violations) == 0, violations


def build_trajectory_step(
    step_number: int,
    role: str,
    input_data: object,
    reasoning_summary: str,
    tool: str,
    arguments: dict,
    result_summary: str,
    guardrail_decisions: list[str],
    duration_ms: int,
    tokens: int = 0,
) -> dict:
    """Create a deterministic, replayable R15 agent trajectory step."""
    canonical = json.dumps(input_data, sort_keys=True, separators=(",", ":"), default=str)
    input_digest = sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {
        "step_number": step_number,
        "role": role,
        "input_digest": input_digest,
        "reasoning_summary": reasoning_summary,
        "tool": tool,
        "arguments": _clone(arguments) if isinstance(arguments, dict) else {},
        "result_summary": result_summary,
        "guardrail_decisions": list(guardrail_decisions),
        "duration_ms": duration_ms,
        "tokens": tokens,
    }


def check_agent_budget(
    trajectory: list[dict],
    *,
    max_steps: int = 8,
    max_tool_calls: int = 12,
    max_tokens: int = 16000,
    max_wall_ms: int = 60000,
    actions_this_hour: int = 0,
    max_actions_per_hour: int = 6,
) -> tuple[bool, list[str]]:
    """Enforce R15/R16 per-incident step, tool, token, wall-clock, hourly rate, and loop budgets."""
    violations: list[str] = []

    if len(trajectory) > max_steps:
        violations.append("MAX_STEPS_EXCEEDED")

    tool_invocations = [
        {"tool": step["tool"], "arguments": step.get("arguments") or {}}
        for step in trajectory
        if step.get("tool")
    ]
    if len(tool_invocations) > max_tool_calls:
        violations.append("MAX_TOOL_CALLS_EXCEEDED")

    total_tokens = sum(int(step.get("tokens") or 0) for step in trajectory)
    if total_tokens > max_tokens:
        violations.append("MAX_TOKENS_EXCEEDED")

    total_wall_ms = sum(int(step.get("duration_ms") or 0) for step in trajectory)
    if total_wall_ms > max_wall_ms:
        violations.append("MAX_WALL_TIME_EXCEEDED")

    if actions_this_hour > max_actions_per_hour:
        violations.append("MAX_ACTIONS_PER_HOUR_EXCEEDED")

    if detect_repeated_plan_loop(tool_invocations, max_repeats=2):
        violations.append("REPEATED_PLAN_LOOP")

    return len(violations) == 0, violations


def check_approval_timeout(
    requested_at: datetime,
    now: datetime,
    timeout_seconds: int = 900,
) -> dict:
    """Escalate timed-out approval requests without ever auto-approving."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive.")
    elapsed = (now - requested_at).total_seconds()
    if elapsed >= timeout_seconds:
        return {
            "timed_out": True,
            "next_status": "ESCALATED",
            "auto_approved": False,
            "reason": "Approval request timed out; escalated without auto-approval.",
        }
    remaining = max(0.0, timeout_seconds - max(0.0, elapsed))
    return {
        "timed_out": False,
        "next_status": "AWAITING_APPROVAL",
        "auto_approved": False,
        "remaining_seconds": remaining,
    }


def apply_plan_edit(
    plan: dict,
    actor: str,
    role: str,
    rationale: str,
    step_updates: list[dict] | None = None,
    diff_updates: list[dict] | None = None,
    edited_at: str = "",
) -> tuple[dict, dict]:
    """Return an immutable edited plan and a structured correction record."""
    if not isinstance(plan, dict):
        raise TypeError("plan must be a dict.")
    clean_actor = _require_non_empty(actor, "actor")
    clean_role = _require_non_empty(role, "role")
    clean_rationale = _require_non_empty(rationale, "rationale")

    before_steps = _clone(plan.get("steps", []))
    before_diff = _clone(plan.get("diff", []))
    updated_plan = _clone(plan)

    if step_updates is not None:
        if not isinstance(step_updates, list) or not step_updates:
            raise ValueError("step_updates must be a non-empty list of step dicts.")
        for item in step_updates:
            if not isinstance(item, dict):
                raise TypeError("Each step update must be a dict.")
            _require_non_empty(item.get("level", ""), "step.level")
            _require_non_empty(item.get("description", ""), "step.description")
        updated_plan["steps"] = _clone(step_updates)
    if diff_updates is not None:
        if not isinstance(diff_updates, list):
            raise ValueError("diff_updates must be a list of diff dicts.")
        seen_paths: set[str] = set()
        for item in diff_updates:
            if not isinstance(item, dict):
                raise TypeError("Each diff update must be a dict.")
            path = _require_non_empty(item.get("path", ""), "diff.path")
            if path in seen_paths or "expected" not in item or "restore" not in item:
                raise ValueError("Each diff update requires unique path, expected, and restore keys.")
            seen_paths.add(path)
        updated_plan["diff"] = _clone(diff_updates)

    after_steps = _clone(updated_plan.get("steps", []))
    after_diff = _clone(updated_plan.get("diff", []))

    edit_entry = {
        "edited_by": clean_actor,
        "role": clean_role,
        "rationale": clean_rationale,
        "edited_at": edited_at,
        "steps_changed": step_updates is not None and after_steps != before_steps,
        "diff_changed": diff_updates is not None and after_diff != before_diff,
    }
    updated_plan["edited_by"] = clean_actor
    updated_plan["edited_role"] = clean_role
    updated_plan["edit_rationale"] = clean_rationale
    updated_plan["edited_at"] = edited_at
    updated_plan["edits"] = [*updated_plan.get("edits", []), edit_entry]

    correction_record = {
        "correction_type": "plan_edit",
        "target": plan.get("target"),
        "revision": plan.get("revision"),
        "edited_by": clean_actor,
        "actor": clean_actor,
        "role": clean_role,
        "rationale": clean_rationale,
        "edited_at": edited_at,
        "before": {"steps": before_steps, "diff": before_diff},
        "after": {"steps": after_steps, "diff": after_diff},
        "diff": {
            "steps": {"before": before_steps, "after": after_steps},
            "diff": {"before": before_diff, "after": after_diff},
        },
    }
    return updated_plan, correction_record


def build_takeover_record(
    incident_id: str,
    actor: str,
    role: str,
    rationale: str,
    at: str,
) -> dict:
    """Build an auditable human takeover record dropping autonomy to L0."""
    return {
        "incident_id": _require_non_empty(incident_id, "incident_id"),
        "taken_over": True,
        "autonomy_level": "L0",
        "actor": _require_non_empty(actor, "actor"),
        "role": _require_non_empty(role, "role"),
        "rationale": _require_non_empty(rationale, "rationale"),
        "at": at,
    }


def _cited_evidence_refs(incident: dict) -> list[Any]:
    cause = incident.get("attributed_cause") or {}
    proposal = (incident.get("reasoning") or {}).get("proposal") or {}
    return [*(cause.get("evidence") or ()), *(proposal.get("evidence_ids") or ())]


def _has_valid_evidence_path(incident: dict) -> bool:
    reasoning = incident.get("reasoning") or {}
    violations = reasoning.get("guardrail_violations") or ()
    if "UNKNOWN_EVIDENCE_ID" in violations:
        return False

    evidence_catalog = incident.get("_evidence")
    has_catalog = isinstance(evidence_catalog, dict)
    for ref in _cited_evidence_refs(incident):
        if not isinstance(ref, dict):
            return False
        kind, rec_id = ref.get("kind"), ref.get("id")
        if not isinstance(kind, str) or not kind.strip() or not isinstance(rec_id, str) or not rec_id.strip():
            return False
        if has_catalog:
            records = evidence_catalog.get(kind, ())
            found = any(
                (rec.get("id") == rec_id if isinstance(rec, dict) else rec == rec_id)
                for rec in records
            )
            if not found:
                return False
    return True


def compute_calibration_metrics(incidents: list[dict], corrections: list[dict]) -> dict:
    """Compute R14 calibration metrics from recorded incidents and operator corrections."""
    total = len(incidents)
    attributed = 0
    abstentions = 0
    confirmed = 0
    corrected = 0
    confirmed_attributed = 0
    corrected_attributed = 0
    confirmed_abstentions = 0
    corrected_abstentions = 0
    unreviewed = 0
    valid_evidence = 0
    reused_corrections = 0

    for inc in incidents:
        cause_status = (inc.get("attributed_cause") or {}).get("status") or inc.get("status")
        is_attributed = cause_status == "ATTRIBUTED"
        is_abstention = cause_status == "NEEDS_REVIEW"
        if is_attributed:
            attributed += 1
        elif is_abstention:
            abstentions += 1

        review_status = inc.get("review_status") or "UNREVIEWED"
        if review_status == "CONFIRMED":
            confirmed += 1
            if is_attributed:
                confirmed_attributed += 1
            elif is_abstention:
                confirmed_abstentions += 1
        elif review_status == "CORRECTED":
            corrected += 1
            if is_attributed:
                corrected_attributed += 1
            elif is_abstention:
                corrected_abstentions += 1
        else:
            unreviewed += 1

        if _has_valid_evidence_path(inc):
            valid_evidence += 1

        if ((inc.get("reasoning") or {}).get("applied_corrections") or 0) > 0:
            reused_corrections += 1

    reviewed_attributed = confirmed_attributed + corrected_attributed
    reviewed_abstentions = confirmed_abstentions + corrected_abstentions
    return {
        "total_incidents": total,
        "attributed_count": attributed,
        "abstention_count": abstentions,
        "confirmed_count": confirmed,
        "corrected_count": corrected,
        "unreviewed_count": unreviewed,
        "attribution_precision": (
            confirmed_attributed / reviewed_attributed if reviewed_attributed > 0 else None
        ),
        "correct_abstention_rate": (
            confirmed_abstentions / reviewed_abstentions if reviewed_abstentions > 0 else None
        ),
        "abstention_rate": abstentions / total if total > 0 else None,
        "evidence_path_validity": valid_evidence / total if total > 0 else None,
        "corrections_stored": len(corrections),
        "corrections_reused_incidents": reused_corrections,
    }


def generate_post_incident_review(incident: dict, events: list[dict]) -> dict:
    """Generate a structured R14 post-incident review (PIR) from incident state and event log."""
    incident_id = incident.get("incident_id", "unknown")
    severity = incident.get("severity", "UNKNOWN")
    status = incident.get("status", "UNKNOWN")
    review_status = incident.get("review_status", "UNREVIEWED")
    cause = incident.get("attributed_cause") or {}
    proposal = (incident.get("reasoning") or {}).get("proposal") or {}
    service = (incident.get("sli") or {}).get("service") or (incident.get("provenance") or {}).get("dataset_id")

    target = "/".join(
        part for part in (cause.get("object_kind"), cause.get("namespace"), cause.get("object_name")) if part
    ) or None

    if incident.get("title"):
        title = incident["title"]
    elif cause.get("status") == "ATTRIBUTED":
        subject = target or cause.get("cause_type") or "attributed cause"
        title = f"{severity}: {service} — {subject}" if service else f"{severity}: {subject}"
    else:
        title = f"{severity}: {service} — Needs Review" if service else f"{severity}: {incident_id} — Needs Review"

    timeline_summary = [
        {
            "timestamp": ev.get("timestamp"),
            "event_type": ev.get("event_type"),
            "status": ev.get("status"),
            "actor": ev.get("actor"),
        }
        for ev in events
    ]

    mechanism = cause.get("mechanism") or {}
    fallback_explanation = (
        " ".join(part for part in (mechanism.get("queueing"), mechanism.get("rejection")) if part)
        or "; ".join(cause.get("gaps") or ())
        or None
    )
    root_cause = {
        "status": cause.get("status", "NEEDS_REVIEW"),
        "cause_type": cause.get("cause_type"),
        "target": target,
        "revision": cause.get("revision"),
        "summary": proposal.get("summary") or target or "Insufficient evidence for automatic attribution",
        "explanation": proposal.get("operator_explanation") or fallback_explanation,
        "ruled_out": list(cause.get("ruled_out") or proposal.get("ruled_out") or ()),
        "gaps": list(cause.get("gaps") or ()),
    }

    seen_evidence: set[tuple[str, str]] = set()
    evidence_ids: list[dict[str, str]] = []
    for ref in _cited_evidence_refs(incident):
        if isinstance(ref, dict) and isinstance(ref.get("kind"), str) and isinstance(ref.get("id"), str):
            key = (ref["kind"], ref["id"])
            if key not in seen_evidence:
                seen_evidence.add(key)
                evidence_ids.append({"kind": ref["kind"], "id": ref["id"]})

    actions_taken = [
        {
            "event_type": ev.get("event_type"),
            "timestamp": ev.get("timestamp"),
            "actor": ev.get("actor"),
            "details": _clone(ev.get("details") or {}),
        }
        for ev in events
        if ev.get("event_type") in _ACTION_EVENT_TYPES
    ]

    recovery = incident.get("recovery")
    if isinstance(recovery, dict):
        verification_outcome = {
            "verified": bool(recovery.get("verified")),
            "cause_removed": recovery.get("cause_removed"),
            "symptom_resolved": recovery.get("symptom_resolved"),
            "availability": recovery.get("availability"),
            "objective": recovery.get("objective"),
        }
    else:
        verification_outcome = {
            "verified": False,
            "cause_removed": None,
            "symptom_resolved": None,
            "availability": None,
            "objective": None,
        }

    human_checkpoints = [
        {
            "event_type": ev.get("event_type"),
            "actor": ev.get("actor"),
            "timestamp": ev.get("timestamp"),
            "details": _clone(ev.get("details") or {}),
        }
        for ev in events
        if ev.get("event_type") in _CHECKPOINT_EVENT_TYPES
    ]
    recorded_cp_types = {cp["event_type"] for cp in human_checkpoints}
    approval = incident.get("approval")
    if isinstance(approval, dict) and not ({"plan_approved", "plan_rejected"} & recorded_cp_types):
        human_checkpoints.append({
            "event_type": "plan_approved" if approval.get("decision") == "approve" else "plan_rejected",
            "actor": approval.get("actor"),
            "timestamp": approval.get("at"),
            "details": {"decision": approval.get("decision")},
        })
    takeover = incident.get("takeover")
    if isinstance(takeover, dict) and not ({"agent_taken_over", "operator_takeover"} & recorded_cp_types):
        human_checkpoints.append({
            "event_type": "operator_takeover",
            "actor": takeover.get("actor"),
            "timestamp": takeover.get("at"),
            "details": {"role": takeover.get("role"), "rationale": takeover.get("rationale")},
        })
    closure = incident.get("closure")
    if isinstance(closure, dict) and "incident_resolved" not in recorded_cp_types:
        human_checkpoints.append({
            "event_type": "incident_resolved",
            "actor": closure.get("actor"),
            "timestamp": closure.get("at"),
            "details": {},
        })

    follow_up_items: list[str] = []
    if cause.get("status") != "ATTRIBUTED" or cause.get("gaps"):
        gap_detail = "; ".join(cause.get("gaps") or ("complete manual root-cause review",))
        follow_up_items.append(f"Close telemetry/attribution gaps: {gap_detail}.")
    if review_status == "UNREVIEWED":
        follow_up_items.append("Complete operator attribution review (confirm or correct) for R14 calibration.")
    elif review_status == "CORRECTED":
        follow_up_items.append("Verify saved operator correction is reflected in subsequent triage runs.")
    if incident.get("input_guardrail_flags"):
        follow_up_items.append("Audit flagged prompt-injection telemetry sources and sanitize upstream inputs.")
    if status == "ESCALATED" or (isinstance(recovery, dict) and not recovery.get("verified")):
        follow_up_items.append("Investigate unresolved escalation and add regression guardrail or runbook coverage.")
    refusing_guard = (incident.get("safety_decision") or {}).get("refusing_guard")
    if refusing_guard:
        follow_up_items.append(f"Coordinate remediation through owning workflow (refused by {refusing_guard}).")
    if (incident.get("plan") or {}).get("edits"):
        follow_up_items.append("Capture operator plan edits into reusable remediation templates.")
    if not follow_up_items:
        follow_up_items.append("Archive PIR and continue monitoring post-recovery SLO burn windows.")

    return {
        "incident_id": incident_id,
        "title": title,
        "severity": severity,
        "status": status,
        "review_status": review_status,
        "timeline_summary": timeline_summary,
        "root_cause": root_cause,
        "evidence_ids": evidence_ids,
        "actions_taken": actions_taken,
        "verification_outcome": verification_outcome,
        "error_budget_consumed_fraction": (incident.get("budget") or {}).get("observed_consumed_fraction"),
        "human_checkpoints": human_checkpoints,
        "follow_up_items": follow_up_items,
    }
