import re
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from cha_bagan.domain.ports import Clock

RECOVERY_LADDER: tuple[str, ...] = (
    "retry with backoff",
    "refresh",
    "circuit-break",
    "fall back",
    "roll back",
    "quarantine",
    "escalate to a human",
)


class SafetyGuard(Protocol):
    """Composable Chain-of-Responsibility guard evaluated before remediation."""

    name: str

    def evaluate(
        self,
        cause: dict,
        policy: dict,
        clock: Clock,
        *,
        remediation_mode: str,
        guards: list[str],
        reasons: list[str],
    ) -> dict | None: ...


class HumanRecencyGuard:
    name = "human_recency"

    def evaluate(
        self, cause: dict, policy: dict, clock: Clock, *,
        remediation_mode: str, guards: list[str], reasons: list[str],
    ) -> dict | None:
        change = cause.get("change") or {}
        committed_raw = change.get("committed_at")
        age = (clock.now() - datetime.fromisoformat(committed_raw)).total_seconds() if committed_raw else None
        recency = policy["human_recency_seconds"]
        if change.get("actor_type") == "human" and age is not None and 0 <= age <= recency:
            guards.append(self.name)
            author = change.get("author") or "unknown-actor"
            reasons.append(
                f"{author} committed the change {age / 60:g} min before this decision "
                f"(approval required within {recency / 60:g} min)."
            )
        return None


class EmergencyRecordGuard:
    name = "emergency_record"

    def evaluate(
        self, cause: dict, policy: dict, clock: Clock, *,
        remediation_mode: str, guards: list[str], reasons: list[str],
    ) -> dict | None:
        change = cause.get("change") or {}
        identifier = change.get("change_record_id")
        pattern = policy["emergency_pattern"]
        raw_message = change.get("message")
        message = raw_message if isinstance(raw_message, str) else ""
        if isinstance(identifier, str) and re.fullmatch(pattern, identifier) and identifier in re.findall(pattern, message):
            guards.append(self.name)
            reasons.append(f"Emergency change record {identifier} requires human approval.")
        return None


class SelfHealOwnershipGuard:
    name = "self_heal_ownership"

    def evaluate(
        self, cause: dict, policy: dict, clock: Clock, *,
        remediation_mode: str, guards: list[str], reasons: list[str],
    ) -> dict | None:
        change = cause.get("change") or {}
        if not change.get("self_heal"):
            return None
        controller = change.get("controller") or "The owning controller"
        if remediation_mode == "git_pr":
            guards.append("self_heal_git_pr")
            reasons.append(
                f"{controller} owns this resource with self-heal enabled; out-of-band patches are blocked, "
                "so remediation must proceed through an approved Git PR Saga."
            )
            return None
        return {
            "reason": " ".join([*reasons, f"{controller} will revert this out-of-band action."]),
            "refusing_guard": self.name,
            "approval_guards": list(guards),
            "requires_approval": False,
        }


class SyncWindowGuard:
    name = "sync_window"

    def evaluate(
        self, cause: dict, policy: dict, clock: Clock, *,
        remediation_mode: str, guards: list[str], reasons: list[str],
    ) -> dict | None:
        change = cause.get("change") or {}
        if change.get("sync_in_progress"):
            return {
                "reason": " ".join([*reasons, "An active sync controls this target."]),
                "refusing_guard": self.name,
                "approval_guards": list(guards),
                "requires_approval": False,
            }
        return None


DEFAULT_SAFETY_GUARDS: tuple[SafetyGuard, ...] = (
    HumanRecencyGuard(),
    EmergencyRecordGuard(),
    SelfHealOwnershipGuard(),
    SyncWindowGuard(),
)


class SafetyChain:
    """Extensible Chain-of-Responsibility evaluator for remediation safety guards."""

    def __init__(self, guards: Sequence[SafetyGuard] = DEFAULT_SAFETY_GUARDS) -> None:
        self.guards = tuple(guards)

    def evaluate(
        self,
        cause: dict,
        policy: dict,
        clock: Clock,
        remediation_mode: str = "simulated",
    ) -> dict:
        if cause["status"] != "ATTRIBUTED":
            return {
                "reason": "Evidence does not support an executable proposal.",
                "refusing_guard": "evidence_required",
                "approval_guards": [],
                "requires_approval": False,
            }

        change = cause.get("change")
        if change is None:
            return {
                "reason": "Subset or replica anomaly has no Git configuration change to roll back; operator review required.",
                "refusing_guard": None,
                "approval_guards": ["approval"],
                "requires_approval": True,
            }

        approval_guards: list[str] = []
        reasons: list[str] = []
        for guard in self.guards:
            refusal = guard.evaluate(
                cause, policy, clock,
                remediation_mode=remediation_mode,
                guards=approval_guards,
                reasons=reasons,
            )
            if refusal is not None:
                return refusal

        if not reasons:
            reasons.append("Operator approval is required by the simulated rollback policy.")
        return {
            "reason": " ".join(reasons),
            "refusing_guard": None,
            "approval_guards": approval_guards or ["approval"],
            "requires_approval": True,
        }


DEFAULT_SAFETY_CHAIN = SafetyChain()


def safety_decision(cause: dict, policy: dict, clock: Clock, remediation_mode: str = "simulated") -> dict:
    return DEFAULT_SAFETY_CHAIN.evaluate(cause, policy, clock, remediation_mode=remediation_mode)


def propose(cause: dict, decision: dict, impact: dict) -> dict | None:
    if cause["status"] != "ATTRIBUTED":
        return None
    obj_kind = cause.get("object_kind") or "Resource"
    obj_name = cause.get("object_name") or "unknown"
    target = "/".join(value for value in (obj_kind, cause.get("namespace"), obj_name) if value)
    cause_type = cause.get("cause_type", "mesh_config")
    action_type = "rollback_mesh_config"
    if cause_type == "transient_upstream":
        action_type = "retry_with_backoff"
        steps = [
            {"level": "retry with backoff", "description": f"Apply bounded exponential backoff retry on {target}."},
            {"level": "escalate to a human", "description": "Escalate if bounded retries do not clear transient errors."},
        ]
    elif cause_type == "stale_config_cache":
        action_type = "refresh"
        steps = [
            {"level": "refresh", "description": f"Trigger safe configuration cache refresh on {target}."},
            {"level": "escalate to a human", "description": "Escalate if refreshed state still diverges from desired revision."},
        ]
    elif cause_type == "replica_fault":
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

    primary_level = steps[0]["level"]
    ladder_rank = (RECOVERY_LADDER.index(primary_level) + 1) if primary_level in RECOVERY_LADDER else len(RECOVERY_LADDER)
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
        "ladder_level": primary_level,
        "ladder_rank": ladder_rank,
        "ladder_total": len(RECOVERY_LADDER),
        "recovery_ladder": list(RECOVERY_LADDER),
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
