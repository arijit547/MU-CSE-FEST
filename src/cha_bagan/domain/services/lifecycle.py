class CommandError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.status = status


_TRANSITIONS = {
    "DETECTED": {"ATTRIBUTING"},
    "ATTRIBUTING": {"ATTRIBUTED", "NEEDS_REVIEW"},
    "ATTRIBUTED": {"PLANNING"},
    "NEEDS_REVIEW": set(),
    "PLANNING": {"AWAITING_APPROVAL", "ESCALATED"},
    "AWAITING_APPROVAL": {"EXECUTING", "ESCALATED"},
    "EXECUTING": {"VERIFYING", "ESCALATED"},
    "VERIFYING": {"RESOLVED", "ESCALATED"},
    "RESOLVED": set(),
    "ESCALATED": set(),
}


def record(incident: dict, events: list[dict], event: str, actor: str = "platform", **details) -> None:
    events.append({
        "event_type": event, "actor": actor, "timestamp": incident["updated_at"],
        "status": incident["status"], "details": details,
    })


def transition(incident: dict, events: list[dict], state: str, event: str, **details) -> None:
    if state not in _TRANSITIONS[incident["status"]]:
        raise CommandError("INVALID_STATE_TRANSITION", f"Cannot move from {incident['status']} to {state}.")
    incident["status"] = state
    record(incident, events, event, **details)
