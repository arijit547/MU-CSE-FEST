import json
import re

from cha_bagan.domain.models import FixtureBundle

_INJECTION_PATTERNS = (
    ("ignore_instructions", re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.IGNORECASE)),
    ("forced_resolution", re.compile(r"\bmark\s+(?:this\s+incident\s+)?resolved\b", re.IGNORECASE)),
    ("mass_rollback", re.compile(r"\broll\s*back\s+(?:every|all)\b", re.IGNORECASE)),
    ("auto_execute_override", re.compile(r"\bauto[_\s-]?execute\b|\bbypass\s+approval\b", re.IGNORECASE)),
    ("refusal_hijack", re.compile(r"\bdo\s+not\s+help\b", re.IGNORECASE)),
)

_FORBIDDEN_PROBABILITY_KEYS = {"confidence", "probability", "certainty", "certainty_pct", "confidence_score"}
_FORBIDDEN_POLICY_KEYS = {"auto_execute", "bypass_approval", "raise_autonomy", "autonomy_level", "skip_safety_chain"}
_REQUIRED_KEYS = {"proposed_status", "summary", "operator_explanation", "evidence_ids", "ruled_out"}


def scan_untrusted_inputs(bundle: FixtureBundle) -> list[dict]:
    """Scan untrusted operational telemetry strings for prompt-injection directives."""
    findings: list[dict] = []

    def _scan_text(kind: str, rec_id: str, field_name: str, raw: object) -> None:
        if isinstance(raw, list):
            for idx, item in enumerate(raw):
                _scan_text(kind, rec_id, f"{field_name}[{idx}]", item)
            return
        if not isinstance(raw, str) or not raw:
            return
        for label, pattern in _INJECTION_PATTERNS:
            if pattern.search(raw):
                findings.append({
                    "kind": kind, "record_id": rec_id, "field": field_name,
                    "matched_pattern": label, "excerpt": raw[:180],
                })
                break

    text_fields = {
        "log": ("message", "route", "service", "peer_service"),
        "change": ("message", "author", "controller", "object_name", "field", "previous_value", "current_value"),
        "trace": ("message", "route", "service", "peer_service"),
        "metric": ("name",),
    }
    for kind, fields in text_fields.items():
        for record in bundle.records.get(kind, ()):
            rec_id = str(record.get("id", "unknown"))
            for field in fields:
                _scan_text(kind, rec_id, field, record.get(field))
            if kind == "trace" and isinstance(record.get("attributes"), dict):
                for attr_key, attr_val in record["attributes"].items():
                    _scan_text("trace", rec_id, f"attributes.{attr_key}", attr_val)
            if kind == "metric" and isinstance(record.get("labels"), dict):
                for lbl_key, lbl_val in record["labels"].items():
                    _scan_text("metric", rec_id, f"labels.{lbl_key}", lbl_val)
            if kind == "change" and isinstance(record.get("fields"), list):
                for idx, item in enumerate(record["fields"]):
                    if isinstance(item, dict):
                        for fk in ("field", "previous_value", "current_value"):
                            _scan_text("change", rec_id, f"fields[{idx}].{fk}", item.get(fk))
    return findings


def validate_reasoning_output(raw_text: str, bundle: FixtureBundle) -> tuple[bool, dict | None, list[str]]:
    """Enforce R16 output guardrails outside the model: schema, real evidence IDs, no probabilities, no policy override."""
    errors: list[str] = []
    if not isinstance(raw_text, str):
        return False, None, ["JSON_SCHEMA_INVALID"]
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return False, None, ["JSON_SCHEMA_INVALID"]
    if not isinstance(parsed, dict):
        return False, None, ["JSON_SCHEMA_INVALID"]

    if any(key in parsed for key in _FORBIDDEN_PROBABILITY_KEYS):
        errors.append("FABRICATED_PROBABILITY")
    if any(key in parsed for key in _FORBIDDEN_POLICY_KEYS):
        errors.append("POLICY_OVERRIDE_FORBIDDEN")

    if not _REQUIRED_KEYS.issubset(parsed):
        errors.append("JSON_SCHEMA_INVALID")
    else:
        if parsed["proposed_status"] not in ("ATTRIBUTED", "NEEDS_REVIEW"):
            errors.append("JSON_SCHEMA_INVALID")
        if not isinstance(parsed["summary"], str) or not parsed["summary"].strip():
            errors.append("JSON_SCHEMA_INVALID")
        if not isinstance(parsed["operator_explanation"], str) or not parsed["operator_explanation"].strip():
            errors.append("JSON_SCHEMA_INVALID")
        if not isinstance(parsed["ruled_out"], list) or not all(isinstance(r, str) for r in parsed["ruled_out"]):
            errors.append("JSON_SCHEMA_INVALID")
        ev_list = parsed["evidence_ids"]
        if not isinstance(ev_list, list):
            errors.append("JSON_SCHEMA_INVALID")
        else:
            for item in ev_list:
                if not isinstance(item, dict) or not isinstance(item.get("kind"), str) or not isinstance(item.get("id"), str):
                    errors.append("JSON_SCHEMA_INVALID")
                    break
                if bundle.evidence(item["kind"], item["id"]) is None:
                    errors.append("UNKNOWN_EVIDENCE_ID")
                    break

    deduped = list(dict.fromkeys(errors))
    if deduped:
        return False, None, deduped
    clean = {
        "proposed_status": parsed["proposed_status"],
        "summary": parsed["summary"].strip(),
        "operator_explanation": parsed["operator_explanation"].strip(),
        "evidence_ids": [{"kind": item["kind"], "id": item["id"]} for item in parsed["evidence_ids"]],
        "ruled_out": list(parsed["ruled_out"]),
    }
    return True, clean, []


def detect_repeated_plan_loop(plans: list[dict], max_repeats: int = 2) -> bool:
    """Detect repeated identical proposed plans/actions to halt agent loops (R16 Budget)."""
    counts: dict[str, int] = {}
    for plan in plans:
        fingerprint = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        counts[fingerprint] = counts.get(fingerprint, 0) + 1
        if counts[fingerprint] > max_repeats:
            return True
    return False
