import json
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from random import Random

SEED = 20261203
COLUMNS = ["timestamp", "route", "service", "outcome", "attempt_number", "is_canary", "mesh_rejected", "latency_ms"]
ROUTE = "/v1/payments/charge"
CALLER = "payments-api"
CALLEE = "ledger-service"
BASE_ONSET = datetime.fromisoformat("2026-12-03T02:05:00+06:00")


def _evidence(case: str, random: Random, onset: datetime) -> dict:
    trace_id = f"{random.getrandbits(128):032x}"
    target = "ledger-v2-pool" if case == "A-variant" else CALLEE
    revision = "c50d771" if case == "A-variant" else "a41f9c2"
    evidence_time = (onset + timedelta(seconds=10)).isoformat()
    labels = {"reporter": "source", "caller": CALLER, "callee": CALLEE}
    change = {
        "repository": "synthetic/mesh-config", "path": f"mesh/{target}.yaml", "object_kind": "DestinationRule",
        "object_name": target, "namespace": "payments", "host": CALLEE, "commit_sha": revision,
        "author": "mesh-operator", "actor_type": "human",
        "committed_at": (onset - timedelta(minutes=4)).isoformat(),
        "merged_at": (onset - timedelta(minutes=2)).isoformat(),
        "synced_at": (onset - timedelta(minutes=1)).isoformat(),
        "message": "EMERGENCY-521 tighten pool" if case == "A-emergency" else "Tighten upstream limits",
        "change_record_id": "EMERGENCY-521" if case == "A-emergency" else None,
        "controller": "Argo CD" if case == "A-controller" else None,
        "self_heal": case == "A-controller", "sync_in_progress": False,
    }
    fields = [
        ("spec.trafficPolicy.connectionPool.tcp.maxConnections", 200, 24 if case == "A-variant" else 20),
        ("spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", 100, 10),
    ]
    changes = [
        {**change, "id": f"CHG-{random.getrandbits(40):010x}", "field": field,
         "previous_value": before, "current_value": after}
        for field, before, after in fields
    ]
    metrics = [
        {"id": f"MET-{random.getrandbits(40):010x}", "name": name, "labels": labels,
         "window_start": evidence_time, "window_end": (onset + timedelta(seconds=60)).isoformat(), "value": value}
        for name, value in (
            ("upstream_cx_overflow", 175), ("upstream_rq_pending_overflow", 4260 if case != "A-queue-only" else 0)
        )
    ]
    logs = [{
        "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id,
        "timestamp": evidence_time, "service": CALLER, "peer_service": CALLEE, "reporter": "source",
        "level": "ERROR", "http_status": 503, "response_flags": "UO",
        "message": "outbound proxy response 503 RESPONSE_FLAGS=UO",
    }]
    spans = [{
        "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
        "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
        "service": CALLER, "span_kind": "CLIENT", "status_code": "ERROR",
        "attributes": {"peer.service": CALLEE, "http.response.status_code": 503},
    }]
    if case == "A-missing":
        changes, spans = [], []
    return {"metric_series": metrics, "log_lines": logs, "trace_spans": spans, "config_revisions": changes}


def _dataset(case: str, random: Random, prior_rate: int | None, exclusions: bool, recovery: bool) -> dict:
    onset = BASE_ONSET + timedelta(days=2 if case in ("A-variant", "A-variant-recovery") else 0)
    clean = case in ("A-recovery", "A-variant-recovery")
    if recovery:
        onset += timedelta(minutes=5)
    history = 0 if prior_rate is None else 3300
    start, end = onset - timedelta(seconds=history), onset + timedelta(minutes=5)
    columns = ["service", "timestamp", *[column for column in COLUMNS if column not in ("service", "timestamp")]]
    positions = [COLUMNS.index(column) for column in columns]
    rows = []
    for second in range(history + 300):
        rate = (prior_rate or 0) if second < history else (0 if clean else 14 + int((second - history) % 5 == 4))
        phase = random.randrange(100)
        for attempt in range(100):
            error = (attempt + phase) % 100 < rate
            item = [second, ROUTE, CALLER, "error" if error else "success", 1, False, False, 80 if error else 52]
            rows.append([item[index] for index in positions])

    extra_groups = [(1, True, False, 3), (1, True, True, 2), (1, False, True, 3), (2, False, False, 4)]
    if exclusions:
        for number, canary, limiter, count in extra_groups:
            for _ in range(count):
                item = [history + 1, ROUTE, CALLER, "error", number, canary, limiter, 45]
                rows.append([item[index] for index in positions])

    data = {"window": {"start": start.isoformat(), "end": end.isoformat()},
            "request_observations": {"columns": columns, "rows": rows}}
    data.update({"metric_series": []} if recovery else _evidence(case, random, onset))
    # Counter totals are constructed from the traffic profile independently of the request rows.
    groups = [(1, False, False, 30000, 0 if clean else 4260)]
    if exclusions:
        groups.extend((number, canary, limiter, count, count) for number, canary, limiter, count in extra_groups)
    for number, canary, limiter, total, errors in groups:
        for name, value in (("http_requests_total", total), ("http_requests_errors_total", errors)):
            data["metric_series"].append({
                "id": f"MET-{random.getrandbits(40):010x}", "name": name, "window_start": onset.isoformat(),
                "window_end": end.isoformat(), "value": value,
                "labels": {"service": CALLER, "attempt_number": number, "is_canary": canary, "mesh_rejected": limiter},
            })
    return data


def seed_datasets(path: Path, seed: int = SEED) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source_profile": "synthetic", "label": "Synthetic Dev", "seed": seed,
        "generator": "cha_bagan.adapters.driven.telemetry.seed",
        "provenance": "Generated from Appendix A.2 and section 17 corrected Scenario A semantics. All records are synthetic.",
        "official_status": "PENDING_ORGANIZER_DATA", "scenarios": [],
    }
    scenarios = [
        ("A", "Scenario A · Five-minute spike", None),
        ("A-clean-hour", "Scenario A · Clean prior 55 minutes", 0),
        ("A-sustained", "Scenario A · Sustained burn", 2),
        ("A-exclusions", "Scenario A · Overlapping exclusions", None),
        ("A-variant", "Scenario A · Changed target and limits", None),
        ("A-missing", "Scenario A · Missing evidence", None),
        ("A-queue-only", "Scenario A · Queueing without proven rejection", None),
        ("A-controller", "Scenario A · Controller ownership", None),
        ("A-emergency", "Scenario A · Emergency change record", None),
        ("A-recovery", "Scenario A · Clean post-action observations", None),
        ("A-recovery-failed", "Scenario A · Failed post-action observations", None),
        ("A-variant-recovery", "Scenario A · Clean post-action observations (variant)", None),
    ]
    for case, title, prior in scenarios:
        recovery = case in ("A-recovery", "A-recovery-failed", "A-variant-recovery")
        data = _dataset(case, Random(f"{seed}:{case}"), prior, case == "A-exclusions", recovery)
        filename = f"scenario-{case}.compact.json"
        content = json.dumps(data, separators=(",", ":")).encode()
        (path / filename).write_bytes(content)
        entry = {
            "id": case, "title": title, "file": filename, "sha256": sha256(content).hexdigest(),
            "rows": len(data["request_observations"]["rows"]), "recovery_only": recovery,
        }
        if case == "A-variant":
            entry["recovery_dataset"] = "A-variant-recovery"
        manifest["scenarios"].append(entry)
    (path / "index.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest
