from hashlib import sha256

from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.ports import Clock, Reasoning
from cha_bagan.domain.services.advanced_slo import (
    detect_scrape_gap,
    evaluate_latency_sli,
    evaluate_merchant_sli,
)
from cha_bagan.domain.services.agent_controls import (
    build_trajectory_step,
    check_agent_budget,
    effective_autonomy,
)
from cha_bagan.domain.services.attribution_engine import attribute
from cha_bagan.domain.services.correlator import (
    classify_response_signals,
    correlate_advanced,
)
from cha_bagan.domain.services.guardrails import scan_untrusted_inputs
from cha_bagan.domain.services.lifecycle import record, transition
from cha_bagan.domain.services.safety_chain import propose, safety_decision
from cha_bagan.domain.services.slo_evaluator import evaluate


def classify_severity(result: dict, cause: dict | None = None) -> tuple[str, str]:
    if any(tier["fired"] and tier["notification"] == "page" for tier in result["burn"]):
        return "SEV-1", "A paging tier crossed both burn windows."
    if cause and cause.get("cause_type") == "alert_storm_root":
        return "SEV-1", f"Alert storm ({cause.get('collapsed_alerts', 0)} services) collapsed onto single upstream root."
    if result["impact"]["failed_edge_requests"]:
        return "SEV-2", "Measured edge impact on the affected route. No paging tier met both windows."
    latency = result["sli"].get("latency") or {}
    if latency.get("fired"):
        routes = ", ".join(latency.get("breaching_routes", ()))
        return "SEV-2", f"Latency p99 SLI breached on {routes} while availability remained healthy."
    merchant = result["sli"].get("merchant") or {}
    if merchant.get("breaching_merchants"):
        return "SEV-2", f"Per-merchant SLI breached for {', '.join(merchant['breaching_merchants'])}."
    if cause and cause.get("cause_type") in (
        "canary_fault", "rate_limit_shed", "replica_fault",
        "gray_failure", "non_git_change", "external_dependency",
    ):
        return "SEV-2", f"Subset degradation ({cause['cause_type'].replace('_', ' ')}) without edge SLO page burn."
    return "SEV-3", "No eligible request failures were observed in the display window."


def incident_identifier(bundle: FixtureBundle, replay_scope: tuple[str, bool] | None = None) -> str:
    identity = ":".join(bundle.provenance[key] for key in ("source_profile", "dataset_id", "sha256"))
    if replay_scope is not None:
        level, kill_switch_active = replay_scope
        identity = f"{identity}:replay:{level}:{int(kill_switch_active)}"
    return "INC-" + sha256(identity.encode()).hexdigest()[:16]


def collect_incident(
    bundle: FixtureBundle,
    slo: dict,
    policy: dict,
    clock: Clock,
    reasoning: Reasoning | None = None,
    corrections: list[dict] | None = None,
    autonomy_level: str = "L2",
    kill_switch_active: bool = False,
    remediation_mode: str = "simulated",
    *,
    incident_id: str | None = None,
) -> tuple[dict, list[dict]]:
    provenance = bundle.provenance
    incident_id = incident_id or incident_identifier(bundle)
    eff_autonomy = effective_autonomy(autonomy_level, kill_switch_active)
    injection_flags = scan_untrusted_inputs(bundle)
    result = evaluate(bundle, slo)
    latency_sli = evaluate_latency_sli(bundle, slo)
    merchant_sli = evaluate_merchant_sli(bundle, slo)
    scrape_gap = detect_scrape_gap(bundle)
    result["sli"]["latency"] = latency_sli
    result["sli"]["merchant"] = merchant_sli
    result["sli"]["scrape_gap"] = scrape_gap

    impact = result["impact"]
    reused_correction_info: dict | None = None

    if eff_autonomy == "L0":
        # §20 R15: L0 Observe-only reads telemetry and explains without proposing attributions or plans.
        cause = {
            "status": "NEEDS_REVIEW",
            "cause_type": "observe_only",
            "evidence": [],
            "ruled_out": [],
            "gaps": [
                (
                    "Autonomy is L0 (observe-only): telemetry read and explained; "
                    "automatic attribution and remediation proposals are paused."
                )
            ],
            "operator_question": (
                "Raise autonomy to L1+ (or disable the kill switch) to generate attribution and remediation proposals."
            ),
        }
        reasoning_report = None
        severity, severity_reason = classify_severity(result, None)
        decision = {
            "reason": (
                "Autonomy is L0 (observe-only): telemetry read and explained; "
                "remediation proposals and execution are disabled."
            ),
            "refusing_guard": "autonomy_l0_observe_only",
            "approval_guards": [],
            "requires_approval": False,
        }
        plan = None
    else:
        cause = correlate_advanced(bundle, result, latency_sli, scrape_gap)
        if cause is None:
            cause = attribute(bundle)
        signals = classify_response_signals(bundle)
        if "signal_classifications" not in cause and signals:
            cause = {**cause, "signal_classifications": signals}

        # R14: Match and apply prior operator attribution corrections on already-attributed incidents
        # (never bypass the evidence_required guard on NEEDS_REVIEW blind-spot incidents, and scope to dataset_id).
        matched_corrections: list[dict] = []
        if cause.get("status") == "ATTRIBUTED":
            for corr in corrections or ():
                if not isinstance(corr, dict) or corr.get("kind") == "plan_edit":
                    continue
                before_cause = corr.get("before")
                after_cause = corr.get("after")
                if not isinstance(before_cause, dict) or not isinstance(after_cause, dict):
                    continue
                if corr.get("dataset_id") != provenance["dataset_id"]:
                    continue
                changed = any(
                    after_cause.get(k) != before_cause.get(k)
                    for k in ("object_kind", "object_name", "namespace", "fields", "revision", "file")
                )
                if changed:
                    matched_corrections.append(corr)

        if matched_corrections:
            latest = matched_corrections[0]
            before_target = "/".join(
                str(v) for v in (cause.get("object_kind"), cause.get("namespace"), cause.get("object_name")) if v
            )
            after_cause = latest["after"]
            updated_cause = {**cause}
            for key in ("object_kind", "object_name", "namespace", "revision", "file"):
                if after_cause.get(key):
                    updated_cause[key] = after_cause[key]
            if after_cause.get("fields"):
                updated_cause["fields"] = after_cause["fields"]
            updated_cause.setdefault("object_kind", "Resource")
            updated_cause.setdefault("object_name", updated_cause["object_kind"])
            after_target = "/".join(
                str(v)
                for v in (updated_cause.get("object_kind"), updated_cause.get("namespace"), updated_cause.get("object_name"))
                if v
            )
            updated_cause["reused_correction"] = {
                "source_incident_id": latest.get("incident_id"),
                "actor": latest.get("actor"),
                "rationale": latest.get("rationale"),
                "before_target": before_target,
                "after_target": after_target,
            }
            cause = updated_cause
            reused_correction_info = updated_cause["reused_correction"]

        reasoning_report = (
            reasoning.analyze(bundle, cause, result, matched_corrections)
            if reasoning is not None else None
        )
        # R2: Honor genuine AI abstention (valid LLM output proposing NEEDS_REVIEW with no guardrail violations).
        if (
            reasoning_report is not None
            and reasoning_report.get("mode") == "llm"
            and not reasoning_report.get("guardrail_violations")
            and (reasoning_report.get("proposal") or {}).get("proposed_status") == "NEEDS_REVIEW"
            and cause.get("status") == "ATTRIBUTED"
        ):
            prop = reasoning_report["proposal"]
            abstention_note = prop.get("operator_explanation") or prop.get("summary") or "Reasoning adapter abstained."
            cause = {
                **cause,
                "status": "NEEDS_REVIEW",
                "ai_abstained": True,
                "gaps": [*cause.get("gaps", ()), f"AI reasoning abstained: {abstention_note}"],
            }

        severity, severity_reason = classify_severity(result, cause)
        decision = safety_decision(cause, policy, clock, remediation_mode=remediation_mode)
        plan = propose(cause, decision, impact)

    trajectory = [
        build_trajectory_step(
            1, "triage", {"dataset": provenance["dataset_id"], "sli": result["sli"]["edge"]},
            f"Evaluated edge SLI, latency p99 ({latency_sli['fired']}), scrape gap ({scrape_gap['has_gap']}).",
            "query_metrics", {"service": slo["service"], "window": slo["display_window"]["name"]},
            f"severity={severity}, edge_errors={impact['failed_edge_requests']}",
            [
                *(["INPUT_INJECTION_FLAGGED"] if injection_flags else ["INPUT_CLEAN"]),
                *([f"AUTONOMY_{eff_autonomy}"] if eff_autonomy == "L0" else []),
            ],
            12,
        ),
    ]
    if eff_autonomy != "L0":
        trajectory.append(
            build_trajectory_step(
                2, "attribution", {"evidence_count": len(cause.get("evidence", []))},
                f"Correlated signals -> {cause['status']} ({cause.get('cause_type', 'none')}).",
                "propose_attribution", {"status": cause["status"], "target": cause.get("object_name")},
                f"evidence={len(cause.get('evidence', []))}, gaps={len(cause.get('gaps', []))}",
                list((reasoning_report or {}).get("guardrail_violations", ())) or ["OUTPUT_VALIDATED"], 18,
            )
        )
    if plan is not None:
        trajectory.append(
            build_trajectory_step(
                3, "planner", {"target": plan["target"], "autonomy": eff_autonomy},
                f"Proposed {plan['action_type']} plan gated by safety chain.",
                "propose_plan", {"target": plan["target"], "revision": plan["revision"]},
                f"refusing_guard={decision['refusing_guard']}, requires_approval={decision['requires_approval']}",
                [f"AUTONOMY_{eff_autonomy}", *(f"GUARD_{g}" for g in decision["approval_guards"])], 9,
            )
        )
    # Scenario R: dedicated faulty-model dataset halts on repeated-plan loop budget and escalates with trajectory.
    fault_loop_halt = bool(
        provenance.get("reasoning_adapter") == "fault"
        and reasoning_report
        and reasoning_report.get("loop_detected")
    )
    if fault_loop_halt:
        for repeat_idx in range(3):
            trajectory.append(
                build_trajectory_step(
                    len(trajectory) + 1, "critic", {"repeat": repeat_idx + 1},
                    "Faulty model proposed repeated identical plan; blocked by external loop guardrail.",
                    "propose_plan", {"target": plan["target"] if plan else "unknown", "action": "roll_back"},
                    "REJECTED_BY_GUARDRAIL",
                    list(reasoning_report.get("guardrail_violations", ())) + ["REPEATED_PLAN_LOOP"], 4,
                )
            )
        within_budget, budget_violations = check_agent_budget(trajectory)
        if not within_budget:
            decision = {
                **decision, "refusing_guard": "agent_loop_budget", "requires_approval": False,
                "reason": (
                    "Faulty model outputs were rejected by external guardrails and the repeated-plan loop "
                    f"budget halted the agent ({', '.join(budget_violations)})."
                ),
            }

    incident = {
        **result, "incident_id": incident_id, "status": "DETECTED", "review_status": "UNREVIEWED",
        "severity": severity, "severity_reason": severity_reason, "provenance": provenance,
        "attributed_cause": cause, "reasoning": reasoning_report,
        "input_guardrail_flags": injection_flags, "safety_decision": decision, "plan": plan,
        "autonomy_level": eff_autonomy, "kill_switch_active": kill_switch_active,
        "taken_over": False, "takeover": None, "trajectory": trajectory,
        "approval": None, "recovery": None, "closure": None,
        "updated_at": clock.now().isoformat(), "remediation_mode": remediation_mode,
        "_evidence": bundle.records, "_receipts": {}, "_slo_config": slo,
        "_target": {"revision": plan["revision"], "fields": {field["path"]: field["expected"] for field in plan["diff"]}}
        if plan else None,
    }
    events = []
    record(incident, events, "incident_detected", dataset=provenance["dataset_id"], severity=severity)
    record(incident, events, "telemetry_collected")
    record(incident, events, "observation_completed")
    record(incident, events, "slo_evaluated")
    if injection_flags:
        record(incident, events, "prompt_injection_detected", findings=injection_flags)
    transition(incident, events, "ATTRIBUTING", "attribution_started")
    record(incident, events, "correlation_completed")
    if reused_correction_info is not None:
        record(incident, events, "correction_reused", **reused_correction_info)
    if reasoning_report is not None:
        record(
            incident, events, "reasoning_completed",
            mode=reasoning_report["mode"], provider=reasoning_report["provider"],
            fallback_reason=reasoning_report["fallback_reason"],
            guardrail_violations=reasoning_report["guardrail_violations"],
        )
    if fault_loop_halt:
        record(incident, events, "agent_budget_breached", violations=reasoning_report["guardrail_violations"])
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
