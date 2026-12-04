import re
from datetime import datetime

from cha_bagan.domain.ports import Clock


def safety_decision(cause: dict, policy: dict, clock: Clock) -> dict:
    if cause["status"] != "ATTRIBUTED":
        return {"reason": "Evidence does not support an executable proposal.", "refusing_guard": "evidence_required",
                "approval_guards": [], "requires_approval": False}

    change = cause["change"]
    age = (clock.now() - datetime.fromisoformat(change["committed_at"])).total_seconds()
    recency = policy["human_recency_seconds"]
    guards, reasons = [], []
    if change.get("actor_type") == "human" and 0 <= age <= recency:
        guards.append("human_recency")
        author = change.get("author") or "unknown-actor"
        reasons.append(f"{author} committed the change {age / 60:g} min before this decision "
                       f"(approval required within {recency / 60:g} min).")
    identifier = change.get("change_record_id")
    pattern = policy["emergency_pattern"]
    raw_message = change.get("message")
    message = raw_message if isinstance(raw_message, str) else ""
    if isinstance(identifier, str) and re.fullmatch(pattern, identifier) and identifier in re.findall(pattern, message):
        guards.append("emergency_record")
        reasons.append(f"Emergency change record {identifier} requires human approval.")

    for blocked, guard, reason in (
        (change.get("self_heal"), "self_heal_ownership",
         f"{change.get('controller') or 'The owning controller'} will revert this out-of-band action."),
        (change.get("sync_in_progress"), "sync_window", "An active sync controls this target."),
    ):
        if blocked:
            return {"reason": " ".join([*reasons, reason]), "refusing_guard": guard,
                    "approval_guards": guards, "requires_approval": False}
    if not reasons:
        reasons.append("Operator approval is required by the simulated rollback policy.")
    return {"reason": " ".join(reasons), "refusing_guard": None,
            "approval_guards": guards or ["approval"], "requires_approval": True}


def propose(cause: dict, decision: dict, impact: dict) -> dict | None:
    if cause["status"] != "ATTRIBUTED":
        return None
    target = "/".join(value for value in (cause["object_kind"], cause["namespace"], cause["object_name"]) if value)
    return {
        "target": target, "revision": cause["revision"], "idempotency_class": "idempotent",
        "reversibility": "Reversible by restoring the captured pre-action field values with a new approved plan.",
        "blast_radius": {"target": target, "caller": cause["caller"], "callee": cause["callee"], "routes": impact["routes"]},
        "requires_approval": decision["requires_approval"],
        "steps": [
            {"level": "roll back", "description": "Restore the two observed pool fields on one simulated object."},
            {"level": "escalate to a human", "description": "Stop and escalate if post-action recovery checks fail."},
        ],
        "diff": [{"path": field["path"], "expected": field["after"], "restore": field["before"]}
                 for field in cause["fields"]],
    }
