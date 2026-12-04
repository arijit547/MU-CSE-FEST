import re
from datetime import datetime

from cha_bagan.domain.ports import Clock


def safety_decision(cause: dict, policy: dict, clock: Clock) -> dict:
    if cause["status"] != "ATTRIBUTED":
        return {"reason": "Evidence does not support an executable proposal.", "refusing_guard": "evidence_required",
                "approval_guards": [], "requires_approval": False}

    change = cause.get("change")
    if not change:
        return {
            "reason": "Subset or replica anomaly has no Git configuration change to roll back; operator review required.",
            "refusing_guard": None, "approval_guards": ["approval"], "requires_approval": True,
        }
    committed_raw = change.get("committed_at")
    age = (clock.now() - datetime.fromisoformat(committed_raw)).total_seconds() if committed_raw else None
    recency = policy["human_recency_seconds"]
    guards, reasons = [], []
    if change.get("actor_type") == "human" and age is not None and 0 <= age <= recency:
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
    target = "/".join(value for value in (cause["object_kind"], cause.get("namespace"), cause["object_name"]) if value)
    cause_type = cause.get("cause_type", "mesh_config")
    if cause_type == "replica_fault":
        steps = [
            {"level": "quarantine", "description": f"Isolate crashing pod {cause.get('pod_name')} for crash-dump inspection."},
            {"level": "escalate to a human", "description": "Hand off to service owner; healthy replicas continue serving."},
        ]
    elif cause_type == "canary_fault":
        steps = [
            {"level": "fall back", "description": f"Shift canary traffic weight on {target} back to stable subset."},
            {"level": "escalate to a human", "description": "Hold rollout progression until canary defects are resolved."},
        ]
    elif cause_type == "rate_limit_shed":
        steps = [
            {"level": "circuit-break", "description": f"Verify local rate-limit threshold on {target}; do not restart healthy upstream."},
            {"level": "escalate to a human", "description": "Confirm intended shed rate with platform owner."},
        ]
    else:
        steps = [
            {"level": "roll back", "description": "Restore the observed pool fields on one simulated object."},
            {"level": "escalate to a human", "description": "Stop and escalate if post-action recovery checks fail."},
        ]
    return {
        "target": target, "revision": cause.get("revision") or "none", "idempotency_class": "idempotent",
        "reversibility": "Reversible by restoring the captured pre-action field values with a new approved plan.",
        "blast_radius": {
            "target": target, "caller": cause["caller"], "callee": cause["callee"],
            "routes": impact["routes"],
            **({"pod": cause["pod_name"], "ready_replicas": cause["ready_replicas"],
                "desired_replicas": cause["desired_replicas"]} if cause_type == "replica_fault" else {}),
        },
        "requires_approval": decision["requires_approval"],
        "steps": steps,
        "diff": [{"path": field["path"], "expected": field["after"], "restore": field["before"]}
                 for field in cause.get("fields", [])],
    }
