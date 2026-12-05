import time

from cha_bagan.domain.ports import DashboardStore


class DashboardStream:
    """Bounded, read-only notifications over committed dashboard and audit events."""

    batch_size = 100

    def __init__(self, store: DashboardStore):
        self.store = store

    def resume(self, incident_id: str | None, cursor: int | None) -> tuple[int, bool]:
        return self.store.dashboard_cursor(incident_id, cursor)

    def events_after(self, incident_id: str | None, cursor: int) -> list[dict]:
        return self.store.dashboard_events_after(incident_id, cursor, self.batch_size)

    def incidents(self) -> list[dict]:
        return self.store.dashboard_incidents()

    def latest_job(self, incident_id: str) -> dict | None:
        self.resume(incident_id, None)
        return self.store.dashboard_job(incident_id)

    def platform_status(self) -> dict:
        state = self.store.dashboard_platform_status(time.time())
        reports = state.pop("replicas")
        return {
            **state,
            "sampled": bool(reports),
            "degraded_mode": any(report["degraded_mode"] for report in reports),
            "alerts": sorted({name for report in reports for name in report["alerts"]}),
        }

    def sample_platform(self, instance_id: str, observed: dict) -> None:
        now = time.time()
        report = {
            "degraded_mode": bool(observed.get("degraded_mode")),
            "alerts": sorted(name for name, alert in observed.get("alerts", {}).items() if alert.get("firing")),
        }
        self.store.dashboard_record_platform(instance_id, report, now)
