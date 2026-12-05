from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class RequestObservation:
    raw_id: str
    scoped_id: str
    timestamp: datetime
    route: str
    service: str
    outcome: str
    attempt_number: int
    is_canary: bool
    mesh_rejected: bool
    latency_ms: float


@dataclass(frozen=True, slots=True)
class RequestCountInterval:
    start: datetime
    end: datetime
    total: int
    errors: int
    route: str | None
    exclusions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FixtureBundle:
    provenance: dict
    start: datetime
    end: datetime
    requests: tuple[RequestObservation, ...]
    records: dict[str, list[dict]]
    request_counts: tuple[RequestCountInterval, ...] | None = None

    def evidence(self, kind: str, record_id: str) -> dict | None:
        return next((record for record in self.records.get(kind, ()) if record.get("id") == record_id), None)
