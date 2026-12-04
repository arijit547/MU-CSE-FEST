from hashlib import sha256

from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.ports import Clock, Reasoning
from cha_bagan.domain.services.attribution_engine import attribute
from cha_bagan.domain.services.guardrails import scan_untrusted_inputs
from cha_bagan.domain.services.lifecycle import record, transition
from cha_bagan.domain.services.safety_chain import propose, safety_decision
from cha_bagan.domain.services.slo_evaluator import evaluate


def classify_severity(result: dict, cause: dict | None = None) -> tuple[str, str]:
    if any(tier["fired"] and tier["notification"] == "page" for tier in result["burn"]):
        return "SEV-1", "A paging tier crossed both burn windows."
    if result["impact"]["failed_edge_requests"]:
        return "SEV-2", "Measured edge impact on the affected route. No paging tier met both windows."
    if cause and cause.get("cause_type") in ("canary_fault", "rate_limit_shed", "replica_fault"):
        return "SEV-2", f"Subset degradation ({cause['cause_type'].replace('_', ' ')}) without edge SLO page burn."
    return "SEV-3", "No eligible request failures were observed in the display window."


def collect_incident(
    bundle: FixtureBundle,
    slo: dict,
    policy: dict,
    clock: Clock,
    reasoning: Reasoning | None = None,
    corrections: list[dict] | None = None,
) -> tuple[dict, list[dict]]:
    provenance = bundle.provenance
    identity = ":".join(provenance[key] for key in ("source_profile", "dataset_id", "sha256"))
    incident_id = "INC-" + sha256(identity.encode()).hexdigest()[:16]
    injection_flags = scan_untrusted_inputs(bundle)
    result = evaluate(bundle, slo)
    cause = attribute(bundle)
    reasoning_report = (
        reasoning.analyze(bundle, cause, result, corrections or [])
        if reasoning is not None else None
    )
    impact = result["impact"]
    severity, severity_reason = classify_severity(result, cause)
    decision = safety_decision(cause, policy, clock)
    plan = propose(cause, decision, impact)
    incident = {
        **result, "incident_id": incident_id, "status": "DETECTED", "review_status": "UNREVIEWED",
        "severity": severity, "severity_reason": severity_reason, "provenance": provenance,
        "attributed_cause": cause, "reasoning": reasoning_report,
        "input_guardrail_flags": injection_flags, "safety_decision": decision, "plan": plan,
        "approval": None, "recovery": None, "closure": None,
        "updated_at": clock.now().isoformat(), "remediation_mode": "simulated",
        "_evidence": bundle.records, "_receipts": {}, "_slo_config": slo,
        "_target": {"revision": plan["revision"], "fields": {field["path"]: field["expected"] for field in plan["diff"]}}
        if plan else None,
    }
    events = []
    record(incident, events, "incident_detected", dataset=provenance["dataset_id"], severity=severity)
    if injection_flags:
        record(incident, events, "prompt_injection_detected", findings=injection_flags)
    transition(incident, events, "ATTRIBUTING", "attribution_started")
    if reasoning_report is not None:
        record(
            incident, events, "reasoning_completed",
            mode=reasoning_report["mode"], provider=reasoning_report["provider"],
            fallback_reason=reasoning_report["fallback_reason"],
            guardrail_violations=reasoning_report["guardrail_violations"],
        )
    if plan is None:
        transition(incident, events, "NEEDS_REVIEW", "attribution_needs_review", gaps=cause["gaps"])
    else:
        transition(incident, events, "ATTRIBUTED", "cause_attributed", revision=cause.get("revision"), evidence=cause["evidence"])
        transition(incident, events, "PLANNING", "plan_proposed", target=plan["target"])
        if decision["refusing_guard"]:
            transition(incident, events, "ESCALATED", "action_refused", **decision)
        else:
            transition(incident, events, "AWAITING_APPROVAL", "approval_requested", **decision)
    return incident, events
