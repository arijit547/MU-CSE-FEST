from typing import Any


class InAppNotifier:
    """Driven adapter for the Notification domain port capturing in-process alerts."""

    def __init__(self) -> None:
        self._alerts: list[dict[str, Any]] = []

    def publish(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        entry = {"event_type": event_type, "payload": dict(payload)}
        self._alerts.append(entry)
        return entry

    def list_alerts(self) -> list[dict[str, Any]]:
        return list(self._alerts)
