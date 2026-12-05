import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path

from cha_bagan.domain.models import FixtureBundle, RequestObservation
from cha_bagan.domain.services.lifecycle import NotFoundError

_REQUIRED = {"timestamp", "route", "service", "outcome", "attempt_number", "is_canary", "mesh_rejected", "latency_ms"}
_BLOCKS = {"metric": "metric_series", "log": "log_lines", "trace": "trace_spans", "change": "config_revisions"}


def parse_time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Fixture timestamps require a timezone")
    return timestamp.astimezone(UTC)


def parse_compact_observations(raw: dict, source_id: str, dataset_id: str) -> tuple[RequestObservation, ...]:
    start, end = (parse_time(raw["window"][key]) for key in ("start", "end"))
    if start >= end:
        raise ValueError("Fixture window end must follow its start")
    block = raw["request_observations"]
    columns = block["columns"]
    if not isinstance(columns, list) or not all(isinstance(column, str) for column in columns):
        raise ValueError("Invalid compact columns")
    if len(set(columns)) != len(columns) or not _REQUIRED.issubset(columns):
        raise ValueError("Invalid compact columns")
    observations = []
    for number, row in enumerate(block["rows"], 1):
        if not isinstance(row, list) or len(row) != len(columns):
            raise ValueError(f"Compact row {number} does not match columns")
        item = dict(zip(columns, row, strict=True))
        seconds = item["timestamp"]
        if type(seconds) is not int or not 0 <= seconds < (end - start).total_seconds():
            raise ValueError(f"Compact row {number} timestamp is outside the fixture window")
        outcome = item["outcome"]
        attempt = item["attempt_number"]
        route, service, latency = (item[key] for key in ("route", "service", "latency_ms"))
        if (outcome not in ("success", "error") or type(attempt) is not int or attempt < 1
                or any(type(item[key]) is not bool for key in ("is_canary", "mesh_rejected"))
                or not all(isinstance(text, str) and text for text in (route, service))
                or type(latency) not in (int, float) or not isfinite(latency) or latency < 0):
            raise ValueError(f"Invalid request values in compact row {number}")
        raw_id = f"REQ-{number:05d}"
        observations.append(RequestObservation(
            raw_id, f"{source_id}:{dataset_id}:{raw_id}", start + timedelta(seconds=seconds),
            route, service, outcome, attempt, item["is_canary"], item["mesh_rejected"], latency,
        ))
    return tuple(observations)


class FixtureCatalog:
    def __init__(self, path: Path):
        self.path = path.resolve()

    def manifest(self) -> dict:
        return json.loads((self.path / "index.json").read_text(encoding="utf-8"))

    def _entries(self, manifest: dict) -> list[dict]:
        return [*manifest["scenarios"], *manifest.get("variants", [])]

    def list_scenarios(self, *, include_variants: bool = False) -> list[dict]:
        manifest = self.manifest()
        pool = self._entries(manifest) if include_variants else manifest["scenarios"]
        return [item for item in pool if not item.get("recovery_only")]

    def recovery_for(self, dataset_id: str) -> str | None:
        entry = next((item for item in self._entries(self.manifest()) if item["id"] == dataset_id), None)
        return entry.get("recovery_dataset") if entry else None

    def load(self, dataset_id: str) -> FixtureBundle:
        manifest = self.manifest()
        entry = next((item for item in self._entries(manifest) if item["id"] == dataset_id), None)
        if entry is None:
            raise NotFoundError(dataset_id)
        path = (self.path / entry["file"]).resolve()
        if not path.is_relative_to(self.path):
            raise ValueError("Fixture path must be inside the data directory")
        content = path.read_bytes()
        raw = json.loads(content)
        profile = manifest["source_profile"]
        provenance = {
            "source_profile": profile, "label": manifest["label"], "dataset_id": dataset_id,
            "seed": manifest.get("seed"), "generator": manifest.get("generator"),
            "file": entry["file"], "title": entry["title"], "official_status": manifest["official_status"],
            "sha256": sha256(content).hexdigest(),
            **({"reasoning_adapter": entry["reasoning_adapter"]} if entry.get("reasoning_adapter") else {}),
        }
        records = {kind: raw.get(block, []) for kind, block in _BLOCKS.items()}
        for kind, entries in records.items():
            ids = [record.get("id") for record in entries]
            if any(not isinstance(item, str) or not item for item in ids) or len(set(ids)) != len(ids):
                raise ValueError(f"Missing or repeated {kind} evidence IDs")
        return FixtureBundle(
            provenance, parse_time(raw["window"]["start"]), parse_time(raw["window"]["end"]),
            parse_compact_observations(raw, profile, dataset_id), records,
        )
