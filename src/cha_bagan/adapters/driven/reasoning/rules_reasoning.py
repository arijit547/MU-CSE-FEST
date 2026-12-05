import json

from cha_bagan.domain.models import FixtureBundle
from cha_bagan.domain.services.guardrails import validate_reasoning_output


class RulesReasoningAdapter:
    mode = "rules"

    def analyze(self, bundle: FixtureBundle, baseline: dict, slo: dict, corrections: list[dict]) -> dict:
        if baseline["status"] == "ATTRIBUTED":
            target = "/".join(
                value for value in (baseline.get("object_kind"), baseline.get("namespace"), baseline.get("object_name"))
                if value
            )
            mechanism = baseline.get("mechanism") or {}
            explanation = " ".join(part for part in (mechanism.get("queueing"), mechanism.get("rejection")) if part)
            if not explanation:
                explanation = f"Evidence attributes the anomaly to {target}."
            summary = f"{target} ({baseline.get('cause_type', 'mesh_config')})"
        else:
            summary = "Insufficient evidence for automatic attribution"
            gaps = "; ".join(baseline.get("gaps", ()))
            explanation = f"Requires operator review: {gaps or 'missing correlated telemetry'}."

        raw = json.dumps({
            "proposed_status": baseline["status"],
            "summary": summary,
            "operator_explanation": explanation,
            "evidence_ids": baseline.get("evidence", []),
            "ruled_out": baseline.get("ruled_out", []),
        })
        ok, proposal, violations = validate_reasoning_output(raw, bundle)
        return {
            "mode": self.mode,
            "provider": "deterministic-rules",
            "live_model_verified": False,
            "fallback_reason": None,
            "guardrail_violations": violations,
            "loop_detected": False,
            "applied_corrections": len(corrections),
            "proposal": proposal if ok else {
                "proposed_status": "NEEDS_REVIEW", "summary": summary,
                "operator_explanation": explanation, "evidence_ids": [], "ruled_out": [],
            },
        }
