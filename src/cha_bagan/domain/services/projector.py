"""Pure Event Sourcing + CQRS projector rebuilding incident state from incident_events."""

from collections.abc import Sequence
from typing import Any


def replay_incident_stream(events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically reconstruct an incident projection solely from its ordered audit events."""
    state: dict[str, Any] = {
        "incident_id": None,
        "dataset_id": None,
        "status": "DETECTED",
        "review_status": "UNREVIEWED",
        "severity": None,
        "approval": None,
        "taken_over": False,
        "outbox_job_id": None,
        "fence_token": None,
        "action_receipt_id": None,
        "recovery_verified": False,
        "closed_by": None,
        "closed_at": None,
        "correction_reused_count": 0,
        "event_count": 0,
        "event_types": [],
        "updated_at": None,
    }

    for event in events:
        if not isinstance(event, dict):
            continue
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        state["event_count"] += 1
        etype = str(event.get("event_type") or "")
        state["event_types"].append(etype)
        if event.get("incident_id") and state["incident_id"] is None:
            state["incident_id"] = event["incident_id"]
        if event.get("timestamp"):
            state["updated_at"] = event["timestamp"]
        if event.get("status"):
            state["status"] = event["status"]

        if etype == "incident_detected":
            state["dataset_id"] = details.get("dataset", state["dataset_id"])
            state["severity"] = details.get("severity", state["severity"])
        elif etype == "attribution_confirmed":
            state["review_status"] = "CONFIRMED"
        elif etype == "attribution_corrected":
            state["review_status"] = "CORRECTED"
        elif etype == "correction_reused":
            state["correction_reused_count"] += 1
        elif etype == "plan_approved":
            state["approval"] = {
                "actor": event.get("actor"),
                "decision": "approve",
                "at": event.get("timestamp"),
            }
        elif etype == "plan_rejected":
            state["approval"] = {
                "actor": event.get("actor"),
                "decision": "reject",
                "at": event.get("timestamp"),
            }
        elif etype == "approval_invalidated":
            state["approval"] = None
        elif etype in ("operator_takeover", "agent_taken_over"):
            state["taken_over"] = True
        elif etype == "action_queued":
            state["action_receipt_id"] = details.get("receipt_id", state["action_receipt_id"])
            if "outbox_job_id" in details:
                state["outbox_job_id"] = details["outbox_job_id"]
        elif etype == "action_applied":
            state["action_receipt_id"] = details.get("receipt_id", state["action_receipt_id"])
            if "outbox_job_id" in details:
                state["outbox_job_id"] = details["outbox_job_id"]
            if "fence_token" in details:
                state["fence_token"] = details["fence_token"]
        elif etype == "recovery_verified":
            state["recovery_verified"] = bool(details.get("verified", True))
        elif etype == "recovery_failed":
            state["recovery_verified"] = False
        elif etype == "incident_resolved":
            state["closed_by"] = event.get("actor")
            state["closed_at"] = event.get("timestamp")

    return state
