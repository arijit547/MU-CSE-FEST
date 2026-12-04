import re
from datetime import datetime

from cha_bagan.domain.ports import Clock


def safety_decision(cause: dict, policy: dict, clock: Clock, remediation_mode: str = "simulated") -> dict:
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

    if change.get("self_heal"):
        controller = change.get("controller") or "The owning controller"
        if remediation_mode == "git_pr":
            guards.append("self_heal_git_pr")
            reasons.append(
                f"{controller} owns this resource with self-heal enabled; out-of-band patches are blocked, "
                "so remediation must proceed through an approved Git PR Saga."
            )
        else:
            return {
                "reason": " ".join([*reasons, f"{controller} will revert this out-of-band action."]),
                "refusing_guard": "self_heal_ownership",
                "approval_guards": guards, "requires_approval": False,
            }

    if change.get("sync_in_progress"):
        return {
            "reason": " ".join([*reasons, "An active sync controls this target."]),
            "refusing_guard": "sync_window",
            "approval_guards": guards, "requires_approval": False,
        }
    if not reasons:
        reasons.append("Operator approval is required by the simulated rollback policy.")
    return {"reason": " ".join(reasons), "refusing_guard": None,
            "approval_guards": guards or ["approval"], "requires_approval": True}


def propose(cause: dict, decision: dict, impact: dict) -> dict | None:
    if cause["status"] != "ATTRIBUTED":
        return None
    obj_kind = cause.get("object_kind") or "Resource"
    obj_name = cause.get("object_name") or "unknown"
    target = "/".join(value for value in (obj_kind, cause.get("namespace"), obj_name) if value)
    cause_type = cause.get("cause_type", "mesh_config")
    action_type = "rollback_mesh_config"
    if cause_type == "replica_fault":
        action_type = "quarantine_pod"
        steps = [
            {"level": "quarantine", "description": f"Isolate crashing pod {cause.get('pod_name')} for crash-dump inspection."},
            {"level": "escalate to a human", "description": "Hand off to service owner; healthy replicas continue serving."},
        ]
    elif cause_type == "canary_fault":
        action_type = "rollback_canary"
        steps = [
            {"level": "fall back", "description": f"Shift canary traffic weight on {target} back to stable subset."},
            {"level": "escalate to a human", "description": "Hold rollout progression until canary defects are resolved."},
        ]
    elif cause_type == "rate_limit_shed":
        action_type = "circuit_break_route"
        steps = [
            {"level": "circuit-break", "description": f"Verify local rate-limit threshold on {target}; do not restart healthy upstream."},
            {"level": "escalate to a human", "description": "Confirm intended shed rate with platform owner."},
        ]
    elif cause_type == "gray_failure":
        action_type = "quarantine_pod"
        breaching = ", ".join(cause.get("breaching_routes", ())) or "affected routes"
        steps = [
            {"level": "quarantine", "description": f"Drain slow pod {cause.get('object_name')} impacting p99 on {breaching}."},
            {"level": "escalate to a human", "description": "Inspect latency profile while readiness probes remain green."},
        ]
    elif cause_type == "alert_storm_root":
        action_type = "contain_upstream_root"
        steps = [
            {"level": "circuit-break", "description": f"Stabilize root upstream {cause.get('object_name')} causing {cause.get('collapsed_alerts', 0)} cascading alerts."},
            {"level": "escalate to a human", "description": "Coordinate single-incident mitigation; suppress duplicate downstream pages."},
        ]
    elif cause_type == "external_dependency":
        action_type = "protect_external_dependency"
        steps = [
            {"level": "circuit-break", "description": f"Mesh config exonerated; shed non-critical traffic to protect saturated dependency {cause.get('object_name')}."},
            {"level": "escalate to a human", "description": "Page database/dependency owner to relieve upstream pool exhaustion."},
        ]
    elif cause_type == "non_git_change":
        action_type = "revert_non_git_change"
        src = cause.get("change_source", "runtime")
        steps = [
            {"level": "roll back", "description": f"Revert {src} change on {target} without altering untouched Git mesh config."},
            {"level": "escalate to a human", "description": "Confirm runtime change rollback with service owner."},
        ]
    else:
        steps = [
            {"level": "roll back", "description": "Restore the observed pool fields on one simulated object."},
            {"level": "escalate to a human", "description": "Stop and escalate if post-action recovery checks fail."},
        ]
    routes = (
        {route: 0 for route in cause.get("breaching_routes", ())}
        if cause_type == "gray_failure"
        else impact["routes"]
    )
    requires_git_pr = "self_heal_git_pr" in (decision.get("approval_guards") or ())
    return {
        "target": target, "revision": cause.get("revision") or "none",
        "action_type": action_type, "idempotency_class": "idempotent", "reversible": True,
        "requires_git_pr": requires_git_pr,
        "reversibility": "Reversible by restoring the captured pre-action field values with a new approved plan.",
        "blast_radius": {
            "target": target, "caller": cause.get("caller") or "gateway-edge",
            "callee": cause.get("callee") or cause.get("object_name") or target,
            "routes": routes,
            **({"pod": cause["pod_name"], "ready_replicas": cause["ready_replicas"],
                "desired_replicas": cause["desired_replicas"]} if cause_type == "replica_fault" else {}),
            **({"collapsed_alerts": cause.get("collapsed_alerts"),
                "affected_services": cause.get("affected_services", [])} if cause_type == "alert_storm_root" else {}),
            **({"mesh_exonerated": True} if cause_type == "external_dependency" else {}),
        },
        "requires_approval": decision["requires_approval"],
        "steps": steps,
        "diff": [{"path": field["path"], "expected": field["after"], "restore": field["before"]}
                 for field in cause.get("fields", [])],
    }
