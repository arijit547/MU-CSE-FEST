from datetime import UTC, datetime, timedelta

import pytest

from cha_bagan.domain.services.agent_controls import (
    ALLOWED_TOOLS,
    AUTONOMY_LEVELS,
    L3_ALLOWLISTED_ACTIONS,
    apply_plan_edit,
    build_takeover_record,
    build_trajectory_step,
    can_auto_execute,
    check_agent_budget,
    check_approval_timeout,
    compute_calibration_metrics,
    effective_autonomy,
    generate_post_incident_review,
    validate_tool_call,
)


def _l3_eligible_plan(action_type: str = "circuit_break_route") -> dict:
    return {
        "target": "DestinationRule/payments/ledger-service",
        "revision": "a41f9c2",
        "action_type": action_type,
        "idempotency_class": "idempotent",
        "reversible": True,
        "reversibility": "Reversible by clearing the single-route circuit breaker.",
        "requires_git_pr": False,
        "steps": [{"level": "circuit-break", "description": "Trip breaker on /v1/pay"}],
        "diff": [{"path": "spec.outlierDetection.maxEjectionPercent", "expected": 0, "restore": 50}],
    }


def _clean_safety_decision() -> dict:
    return {
        "reason": "Standard policy check passed.",
        "refusing_guard": None,
        "approval_guards": ["approval"],
        "requires_approval": True,
    }


# --- 1. Autonomy Levels & Kill Switch (R15) ---


def test_effective_autonomy_levels_and_kill_switch():
    assert AUTONOMY_LEVELS == ("L0", "L1", "L2", "L3")
    assert L3_ALLOWLISTED_ACTIONS == frozenset({"retry_with_backoff", "refresh", "circuit_break_route"})

    for level in AUTONOMY_LEVELS:
        assert effective_autonomy(level, kill_switch_active=False) == level
        assert effective_autonomy(level, kill_switch_active=True) == "L0"

    with pytest.raises(ValueError):
        effective_autonomy("L4", kill_switch_active=False)
    with pytest.raises(ValueError):
        effective_autonomy("L4", kill_switch_active=True)


def test_same_action_held_at_l2_allowed_at_l3_and_blocked_by_kill_switch():
    plan = _l3_eligible_plan("circuit_break_route")
    safety = _clean_safety_decision()

    assert can_auto_execute("L0", False, plan, safety) == (False, "KILL_SWITCH_OR_L0_OBSERVE_ONLY")
    assert can_auto_execute("L1", False, plan, safety) == (False, "HUMAN_APPROVAL_REQUIRED_AT_L1")
    assert can_auto_execute("L2", False, plan, safety) == (False, "HUMAN_APPROVAL_REQUIRED_AT_L2")
    assert can_auto_execute("L3", False, plan, safety) == (True, "ALLOWED_L3_GUARDRAILED")

    # Kill switch drops autonomy immediately to L0 and blocks auto-execution
    assert can_auto_execute("L3", True, plan, safety) == (False, "KILL_SWITCH_OR_L0_OBSERVE_ONLY")

    # All three L3 allowlisted actions pass when clean
    for action_type in ("retry_with_backoff", "refresh", "circuit_break_route"):
        ok, reason = can_auto_execute("L3", False, _l3_eligible_plan(action_type), safety)
        assert (ok, reason) == (True, "ALLOWED_L3_GUARDRAILED")


def test_l3_blocks_refusing_guards_non_allowlisted_git_pr_emergency_and_recent_human():
    plan = _l3_eligible_plan("retry_with_backoff")

    # Safety-chain refusal overrides autonomy
    refused = {**_clean_safety_decision(), "refusing_guard": "self_heal_ownership"}
    assert can_auto_execute("L3", False, plan, refused) == (False, "REFUSED_BY_self_heal_ownership")

    # Non-allowlisted action
    assert can_auto_execute("L3", False, {**plan, "action_type": "roll_back"}, _clean_safety_decision()) == (
        False,
        "L3_REQUIRES_HUMAN_APPROVAL",
    )

    # Non-idempotent action
    assert can_auto_execute("L3", False, {**plan, "idempotency_class": "non_idempotent"}, _clean_safety_decision()) == (
        False,
        "L3_REQUIRES_HUMAN_APPROVAL",
    )

    # Non-reversible or missing reversibility description
    assert can_auto_execute("L3", False, {**plan, "reversible": False}, _clean_safety_decision()) == (
        False,
        "L3_REQUIRES_HUMAN_APPROVAL",
    )
    assert can_auto_execute("L3", False, {**plan, "reversibility": ""}, _clean_safety_decision()) == (
        False,
        "L3_REQUIRES_HUMAN_APPROVAL",
    )

    # Git PR remediation never auto-executes even at L3
    assert can_auto_execute("L3", False, {**plan, "requires_git_pr": True}, _clean_safety_decision()) == (
        False,
        "L3_REQUIRES_HUMAN_APPROVAL",
    )

    # Human recency and emergency record guards block auto-execution even at L3
    recent_human = {**_clean_safety_decision(), "approval_guards": ["human_recency"]}
    assert can_auto_execute("L3", False, plan, recent_human) == (False, "L3_REQUIRES_HUMAN_APPROVAL")

    emergency = {**_clean_safety_decision(), "approval_guards": ["emergency_record"]}
    assert can_auto_execute("L3", False, plan, emergency) == (False, "L3_REQUIRES_HUMAN_APPROVAL")


# --- 2. Tool Allowlist & Schema Guardrail (R16) ---


def test_tool_allowlist_rejects_disallowed_tools_and_enforces_schema():
    expected_tools = {
        "query_metrics",
        "query_logs",
        "get_trace",
        "list_changes",
        "propose_attribution",
        "propose_plan",
        "open_revert_pr",
    }
    assert set(ALLOWED_TOOLS) == expected_tools
    assert ALLOWED_TOOLS["open_revert_pr"]["write"] is True
    for read_tool in expected_tools - {"open_revert_pr"}:
        assert ALLOWED_TOOLS[read_tool]["write"] is False

    for forbidden in ("shell", "kubectl_apply", "raw_cluster_write"):
        ok, errors = validate_tool_call(forbidden, {"cmd": "rm -rf /"})
        assert ok is False
        assert errors == ["TOOL_NOT_ALLOWLISTED"]

    # Valid read tool call
    ok, errors = validate_tool_call("get_trace", {"trace_id": "tr-123"})
    assert ok is True and errors == []

    # Missing required arg on read tool
    ok, errors = validate_tool_call("get_trace", {})
    assert ok is False
    assert "MISSING_TOOL_ARG:trace_id" in errors


def test_write_tool_requires_idempotency_key_and_dry_run_flag():
    required_args = {arg: "val" for arg in ALLOWED_TOOLS["open_revert_pr"]["required_args"]}

    # Missing both write-safety fields
    ok, errors = validate_tool_call("open_revert_pr", dict(required_args))
    assert ok is False
    assert "WRITE_TOOL_REQUIRES_IDEMPOTENCY_KEY" in errors
    assert "WRITE_TOOL_REQUIRES_DRY_RUN_FLAG" in errors

    # Blank idempotency_key and non-bool dry_run (string or int)
    for bad_dry_run in ("true", 1):
        ok, errors = validate_tool_call(
            "open_revert_pr",
            {**required_args, "idempotency_key": "   ", "dry_run": bad_dry_run},
        )
        assert ok is False
        assert "WRITE_TOOL_REQUIRES_IDEMPOTENCY_KEY" in errors
        assert "WRITE_TOOL_REQUIRES_DRY_RUN_FLAG" in errors

    # Valid write call with dry_run=True or dry_run=False
    for dry_run in (True, False):
        ok, errors = validate_tool_call(
            "open_revert_pr",
            {**required_args, "idempotency_key": "idem-001", "dry_run": dry_run},
        )
        assert ok is True and errors == []


# --- 3. Trajectory & Budget Guardrail (R15/R16) ---


def test_build_trajectory_step_deterministic_digest_and_isolation():
    args_a = {"service": "payments-api", "window": "5m"}
    guards = ["TOOL_ALLOWLIST_OK"]
    step1 = build_trajectory_step(
        step_number=1,
        role="triage",
        input_data={"b": 2, "a": 1},
        reasoning_summary="Checked edge error rate.",
        tool="query_metrics",
        arguments=args_a,
        result_summary="Availability dropped to 94.2%",
        guardrail_decisions=guards,
        duration_ms=120,
        tokens=450,
    )
    step2 = build_trajectory_step(
        step_number=1,
        role="triage",
        input_data={"a": 1, "b": 2},
        reasoning_summary="Checked edge error rate.",
        tool="query_metrics",
        arguments=args_a,
        result_summary="Availability dropped to 94.2%",
        guardrail_decisions=guards,
        duration_ms=120,
        tokens=450,
    )
    step_diff = build_trajectory_step(
        step_number=2,
        role="triage",
        input_data={"a": 1, "b": 3},
        reasoning_summary="Different input.",
        tool="query_metrics",
        arguments=args_a,
        result_summary="ok",
        guardrail_decisions=[],
        duration_ms=10,
    )

    assert len(step1["input_digest"]) == 16
    assert step1["input_digest"] == step2["input_digest"]
    assert step1["input_digest"] != step_diff["input_digest"]
    assert step1["tokens"] == 450
    assert step_diff["tokens"] == 0

    # Mutating caller inputs must not mutate stored trajectory step
    args_a["service"] = "mutated"
    guards.append("MUTATED")
    assert step1["arguments"]["service"] == "payments-api"
    assert step1["guardrail_decisions"] == ["TOOL_ALLOWLIST_OK"]


def test_check_agent_budget_passes_within_limits_and_trips_on_breaches():
    # Clean trajectory at exact boundary passes
    clean_steps = [
        build_trajectory_step(
            step_number=i,
            role="attribution",
            input_data={"step": i},
            reasoning_summary=f"Step {i}",
            tool="query_logs",
            arguments={"service": f"svc-{i}"},
            result_summary="ok",
            guardrail_decisions=[],
            duration_ms=1000,
            tokens=2000,
        )
        for i in range(1, 9)
    ]
    ok, violations = check_agent_budget(clean_steps, actions_this_hour=6)
    assert ok is True and violations == []

    # Step count & token & wall-clock breaches
    too_many = [
        *clean_steps,
        build_trajectory_step(
            step_number=9,
            role="planner",
            input_data={"step": 9},
            reasoning_summary="One step too many",
            tool="propose_plan",
            arguments={"incident_id": "INC-1", "target": "svc"},
            result_summary="ok",
            guardrail_decisions=[],
            duration_ms=55000,
            tokens=100,
        ),
    ]
    ok, violations = check_agent_budget(too_many, actions_this_hour=7, max_tool_calls=8)
    assert ok is False
    assert "MAX_STEPS_EXCEEDED" in violations
    assert "MAX_TOOL_CALLS_EXCEEDED" in violations
    assert "MAX_TOKENS_EXCEEDED" in violations
    assert "MAX_WALL_TIME_EXCEEDED" in violations
    assert "MAX_ACTIONS_PER_HOUR_EXCEEDED" in violations

    # Repeated identical (tool, arguments) plan loop (>= 3 repeats)
    loop_steps = [
        build_trajectory_step(
            step_number=i,
            role="planner",
            input_data={"attempt": i},
            reasoning_summary="Retry same plan",
            tool="propose_plan",
            arguments={"target": "DestinationRule/ledger-service", "incident_id": "INC-1"}
            if i % 2
            else {"incident_id": "INC-1", "target": "DestinationRule/ledger-service"},
            result_summary="same",
            guardrail_decisions=[],
            duration_ms=50,
            tokens=100,
        )
        for i in range(1, 4)
    ]
    ok_two, v_two = check_agent_budget(loop_steps[:2])
    assert ok_two is True and v_two == []

    ok_three, v_three = check_agent_budget(loop_steps)
    assert ok_three is False
    assert "REPEATED_PLAN_LOOP" in v_three


# --- 4. Human Checkpoints: Approval Timeout, Plan Edit, Takeover (R15) ---


def test_approval_timeout_escalates_and_never_auto_approves():
    requested = datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC)

    pending = check_approval_timeout(requested, requested + timedelta(seconds=300), timeout_seconds=900)
    assert pending["timed_out"] is False
    assert pending["next_status"] == "AWAITING_APPROVAL"
    assert pending["auto_approved"] is False
    assert pending["remaining_seconds"] == 600

    exact = check_approval_timeout(requested, requested + timedelta(seconds=900), timeout_seconds=900)
    assert exact == {
        "timed_out": True,
        "next_status": "ESCALATED",
        "auto_approved": False,
        "reason": "Approval request timed out; escalated without auto-approval.",
    }

    overdue = check_approval_timeout(requested, requested + timedelta(seconds=1200), timeout_seconds=900)
    assert overdue["timed_out"] is True
    assert overdue["next_status"] == "ESCALATED"
    assert overdue["auto_approved"] is False

    with pytest.raises(ValueError):
        check_approval_timeout(requested, requested, timeout_seconds=0)


def test_apply_plan_edit_is_immutable_and_records_correction():
    original = _l3_eligible_plan("circuit_break_route")
    original_steps_snapshot = [dict(s) for s in original["steps"]]
    original_diff_snapshot = [dict(d) for d in original["diff"]]

    new_steps = [{"level": "circuit-break", "description": "Trip breaker on /v1/pay with 10% shadow"}]
    new_diff = [{"path": "spec.outlierDetection.maxEjectionPercent", "expected": 0, "restore": 25}]

    updated, correction = apply_plan_edit(
        original,
        actor="sre-alice",
        role="incident_commander",
        rationale="Lower ejection cap to 25% to protect warm pods.",
        step_updates=new_steps,
        diff_updates=new_diff,
        edited_at="2026-12-03T10:15:00+00:00",
    )

    # Input plan must never be mutated
    assert original["steps"] == original_steps_snapshot
    assert original["diff"] == original_diff_snapshot
    assert "edited_by" not in original

    # Updated plan carries edits and metadata
    assert updated["steps"] == new_steps
    assert updated["diff"] == new_diff
    assert updated["edited_by"] == "sre-alice"
    assert updated["edited_at"] == "2026-12-03T10:15:00+00:00"
    assert len(updated["edits"]) == 1

    # Correction record captures actor, role, rationale, timestamp, before/after
    assert correction["edited_by"] == "sre-alice"
    assert correction["role"] == "incident_commander"
    assert correction["rationale"] == "Lower ejection cap to 25% to protect warm pods."
    assert correction["edited_at"] == "2026-12-03T10:15:00+00:00"
    assert correction["before"]["diff"] == original_diff_snapshot
    assert correction["after"]["diff"] == new_diff

    # Second edit preserves prior edit history without mutating the first edited plan
    updated2, _ = apply_plan_edit(
        updated,
        actor="sre-bob",
        role="service_owner",
        rationale="Keep steps unchanged, tune diff to 20%.",
        diff_updates=[{"path": "spec.outlierDetection.maxEjectionPercent", "expected": 0, "restore": 20}],
        edited_at="2026-12-03T10:16:00+00:00",
    )
    assert len(updated["edits"]) == 1
    assert len(updated2["edits"]) == 2
    assert updated2["steps"] == new_steps
    assert updated2["diff"][0]["restore"] == 20


def test_build_takeover_record():
    rec = build_takeover_record(
        incident_id="INC-abc123",
        actor="oncall-nadia",
        role="staff_sre",
        rationale="Taking manual control during peak traffic.",
        at="2026-12-03T10:20:00+00:00",
    )
    assert rec == {
        "incident_id": "INC-abc123",
        "taken_over": True,
        "autonomy_level": "L0",
        "actor": "oncall-nadia",
        "role": "staff_sre",
        "rationale": "Taking manual control during peak traffic.",
        "at": "2026-12-03T10:20:00+00:00",
    }


# --- 5. R14 Calibration Metrics & Post-Incident Review (PIR) ---


def test_compute_calibration_metrics_empty_and_populated():
    empty = compute_calibration_metrics([], [])
    assert empty == {
        "total_incidents": 0,
        "attributed_count": 0,
        "abstention_count": 0,
        "confirmed_count": 0,
        "corrected_count": 0,
        "unreviewed_count": 0,
        "attribution_precision": None,
        "correct_abstention_rate": None,
        "abstention_rate": None,
        "evidence_path_validity": None,
        "corrections_stored": 0,
        "corrections_reused_incidents": 0,
    }

    incidents = [
        {
            "incident_id": "INC-1",
            "status": "RESOLVED",
            "review_status": "CONFIRMED",
            "attributed_cause": {
                "status": "ATTRIBUTED",
                "evidence": [{"kind": "log", "id": "LOG-1"}],
            },
            "reasoning": {
                "guardrail_violations": [],
                "applied_corrections": 1,
                "proposal": {"evidence_ids": [{"kind": "log", "id": "LOG-1"}]},
            },
            "_evidence": {"log": [{"id": "LOG-1"}]},
        },
        {
            "incident_id": "INC-2",
            "status": "AWAITING_APPROVAL",
            "review_status": "CORRECTED",
            "attributed_cause": {
                "status": "ATTRIBUTED",
                "evidence": [{"kind": "metric", "id": "MET-1"}],
            },
            "reasoning": {
                "guardrail_violations": ["UNKNOWN_EVIDENCE_ID"],
                "applied_corrections": 0,
                "proposal": {"evidence_ids": [{"kind": "metric", "id": "MET-1"}]},
            },
            "_evidence": {"metric": [{"id": "MET-1"}]},
        },
        {
            "incident_id": "INC-3",
            "status": "AWAITING_APPROVAL",
            "review_status": "CONFIRMED",
            "attributed_cause": {
                "status": "ATTRIBUTED",
                "evidence": [{"kind": "log", "id": "LOG-MISSING"}],
            },
            "reasoning": {"guardrail_violations": [], "applied_corrections": 2},
            "_evidence": {"log": [{"id": "LOG-REAL"}]},
        },
        {
            "incident_id": "INC-4",
            "status": "NEEDS_REVIEW",
            "review_status": "UNREVIEWED",
            "attributed_cause": {"status": "NEEDS_REVIEW", "evidence": [], "gaps": ["missing trace"]},
            "reasoning": {"guardrail_violations": [], "applied_corrections": 0},
            "_evidence": {},
        },
    ]
    corrections = [{"incident_id": "INC-2", "actor": "sre-bob", "rationale": "Canary probe"}]

    metrics = compute_calibration_metrics(incidents, corrections)
    assert metrics["total_incidents"] == 4
    assert metrics["attributed_count"] == 3
    assert metrics["abstention_count"] == 1
    assert metrics["confirmed_count"] == 2
    assert metrics["corrected_count"] == 1
    assert metrics["unreviewed_count"] == 1
    assert metrics["attribution_precision"] == pytest.approx(2 / 3)
    assert metrics["abstention_rate"] == pytest.approx(1 / 4)
    # INC-1 (valid) and INC-4 (valid abstention) pass; INC-2 (violation) and INC-3 (missing ID) fail
    assert metrics["evidence_path_validity"] == pytest.approx(2 / 4)
    assert metrics["corrections_stored"] == 1
    assert metrics["corrections_reused_incidents"] == 2


def test_generate_post_incident_review_resolved_and_escalated():
    incident = {
        "incident_id": "INC-101",
        "severity": "SEV-1",
        "status": "RESOLVED",
        "review_status": "CONFIRMED",
        "sli": {"service": "payments-api"},
        "budget": {"observed_consumed_fraction": 0.125},
        "attributed_cause": {
            "status": "ATTRIBUTED",
            "cause_type": "mesh_config",
            "object_kind": "DestinationRule",
            "namespace": "payments",
            "object_name": "ledger-service",
            "revision": "a41f9c2",
            "evidence": [
                {"kind": "log", "id": "LOG-1"},
                {"kind": "change", "id": "CHG-1"},
            ],
            "ruled_out": ["payments-api app crash"],
            "gaps": [],
        },
        "reasoning": {
            "proposal": {
                "summary": "DestinationRule/payments/ledger-service pool cut",
                "operator_explanation": "Lowered maxConnections caused 503 UO.",
                "evidence_ids": [{"kind": "log", "id": "LOG-1"}, {"kind": "metric", "id": "MET-1"}],
            }
        },
        "safety_decision": {"refusing_guard": None},
        "recovery": {
            "verified": True,
            "cause_removed": True,
            "symptom_resolved": True,
            "availability": 0.9995,
            "objective": 0.999,
        },
    }
    events = [
        {"event_type": "incident_detected", "actor": "platform", "timestamp": "2026-12-03T10:00:00+00:00", "status": "DETECTED", "details": {}},
        {"event_type": "attribution_confirmed", "actor": "sre-alice", "timestamp": "2026-12-03T10:02:00+00:00", "status": "AWAITING_APPROVAL", "details": {"rationale": "Checked diff"}},
        {"event_type": "plan_approved", "actor": "sre-alice", "timestamp": "2026-12-03T10:03:00+00:00", "status": "AWAITING_APPROVAL", "details": {}},
        {"event_type": "action_applied", "actor": "sre-alice", "timestamp": "2026-12-03T10:04:00+00:00", "status": "VERIFYING", "details": {"receipt_id": "ACT-1"}},
        {"event_type": "incident_resolved", "actor": "sre-alice", "timestamp": "2026-12-03T10:08:00+00:00", "status": "RESOLVED", "details": {}},
    ]

    pir = generate_post_incident_review(incident, events)
    required_keys = {
        "incident_id",
        "title",
        "severity",
        "status",
        "review_status",
        "timeline_summary",
        "root_cause",
        "evidence_ids",
        "actions_taken",
        "verification_outcome",
        "error_budget_consumed_fraction",
        "human_checkpoints",
        "follow_up_items",
    }
    assert required_keys <= set(pir)
    assert pir["incident_id"] == "INC-101"
    assert "payments-api" in pir["title"]
    assert pir["severity"] == "SEV-1"
    assert pir["status"] == "RESOLVED"
    assert pir["review_status"] == "CONFIRMED"
    assert len(pir["timeline_summary"]) == 5
    assert pir["root_cause"]["target"] == "DestinationRule/payments/ledger-service"
    assert len(pir["evidence_ids"]) == 3  # deduplicated LOG-1, CHG-1, MET-1
    assert len(pir["actions_taken"]) == 1
    assert pir["verification_outcome"]["verified"] is True
    assert pir["error_budget_consumed_fraction"] == pytest.approx(0.125)
    assert [cp["event_type"] for cp in pir["human_checkpoints"]] == [
        "attribution_confirmed",
        "plan_approved",
        "incident_resolved",
    ]
    assert len(pir["follow_up_items"]) >= 1

    # Abstained / escalated incident with prompt injection produces targeted follow-up items
    escalated = {
        "incident_id": "INC-202",
        "severity": "SEV-2",
        "status": "ESCALATED",
        "review_status": "UNREVIEWED",
        "attributed_cause": {"status": "NEEDS_REVIEW", "gaps": ["missing callee trace"], "evidence": []},
        "input_guardrail_flags": [{"kind": "log", "matched_pattern": "ignore_instructions"}],
        "safety_decision": {"refusing_guard": "self_heal_ownership"},
        "budget": {"observed_consumed_fraction": 0.04},
        "recovery": None,
    }
    pir_esc = generate_post_incident_review(escalated, [])
    assert pir_esc["verification_outcome"]["verified"] is False
    joined_followups = " ".join(pir_esc["follow_up_items"]).lower()
    assert "gap" in joined_followups
    assert "prompt-injection" in joined_followups
    assert "self_heal_ownership" in joined_followups
