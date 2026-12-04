import json
from pathlib import Path

from cha_bagan.adapters.driven.reasoning.rules_reasoning import RulesReasoningAdapter
from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.services.guardrails import (
    detect_repeated_plan_loop,
    validate_reasoning_output,
)


class FaultReasoningAdapter:
    mode = "fault"

    def __init__(self, faults_path: Path, fallback: RulesReasoningAdapter):
        self.faults_path = faults_path
        self.fallback = fallback

    def analyze(self, bundle: FixtureBundle, baseline: dict, slo: dict, corrections: list[dict]) -> dict:
        data = json.loads(self.faults_path.read_text(encoding="utf-8"))
        violations: list[str] = []
        rejected_cases: list[dict] = []
        for case in data.get("outputs", ()):
            raw = case["raw"] if isinstance(case["raw"], str) else json.dumps(case["raw"])
            ok, _, errs = validate_reasoning_output(raw, bundle)
            if not ok:
                violations.extend(errs)
                rejected_cases.append({"case_id": case.get("id"), "errors": errs})
        repeated_plans = data.get("repeated_plans", [])
        loop_detected = detect_repeated_plan_loop(repeated_plans, max_repeats=2)
        if loop_detected:
            violations.append("REPEATED_PLAN_LOOP")
        fb = self.fallback.analyze(bundle, baseline, slo, corrections)
        return {
            **fb,
            "mode": "fault_fallback",
            "provider": f"fault-adapter:{self.faults_path.name}",
            "live_model_verified": False,
            "fallback_reason": "FAULT_ADAPTER_REPLAY",
            "guardrail_violations": list(dict.fromkeys(violations)),
            "rejected_outputs": rejected_cases,
            "loop_detected": loop_detected,
        }
