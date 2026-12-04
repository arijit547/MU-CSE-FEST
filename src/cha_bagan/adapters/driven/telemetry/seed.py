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
    trace_id_2 = f"{random.getrandbits(128):032x}"
    trace_id_3 = f"{random.getrandbits(128):032x}"
    target = "ledger-v2-pool" if case == "A-variant" else CALLEE
    revision = "c50d771" if case == "A-variant" else "a41f9c2"
    evidence_time = (onset + timedelta(seconds=10)).isoformat()
    evidence_time_2 = (onset + timedelta(seconds=25)).isoformat()
    evidence_time_3 = (onset + timedelta(seconds=40)).isoformat()
    win_end = (onset + timedelta(minutes=5)).isoformat()
    labels = {"reporter": "source", "caller": CALLER, "callee": CALLEE}
    if case == "B":
        change = {
            "id": f"CHG-{random.getrandbits(40):010x}", "repository": "synthetic/services",
            "path": "rollouts/payments-api.yaml", "object_kind": "Rollout", "object_name": CALLER,
            "namespace": "payments", "commit_sha": "b72e19a", "author": "release-bot", "actor_type": "bot",
            "committed_at": (onset - timedelta(minutes=8)).isoformat(),
            "merged_at": (onset - timedelta(minutes=6)).isoformat(),
            "synced_at": (onset - timedelta(minutes=5)).isoformat(),
            "field": "spec.strategy.canary.setWeight", "previous_value": 0, "current_value": 14,
            "message": "rollout: start 14% canary for payments-api v2.18", "change_record_id": None,
            "controller": None, "self_heal": False, "sync_in_progress": False,
        }
        return {
            "metric_series": [
                {"id": f"MET-{random.getrandbits(40):010x}", "name": "http_requests_total_unfiltered",
                 "labels": {"service": CALLER, "rollout": "all"},
                 "window_start": onset.isoformat(), "window_end": win_end, "value": 30000},
                {"id": f"MET-{random.getrandbits(40):010x}", "name": "http_requests_errors_total_unfiltered",
                 "labels": {"service": CALLER, "rollout": "all"},
                 "window_start": onset.isoformat(), "window_end": win_end, "value": 4260},
                {"id": f"MET-{random.getrandbits(40):010x}", "name": "rollout_canary_weight_percent",
                 "labels": {"service": CALLER, "rollout": "canary"},
                 "window_start": onset.isoformat(), "window_end": win_end, "value": 14.14},
                {"id": f"MET-{random.getrandbits(40):010x}", "name": "canary_pod_error_ratio",
                 "labels": {"service": CALLER, "rollout": "canary"},
                 "window_start": onset.isoformat(), "window_end": win_end, "value": 1.0},
            ],
            "log_lines": [{
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "timestamp": evidence_time, "service": CALLER, "rollout": "canary",
                "level": "ERROR", "http_status": 500, "response_flags": "-",
                "message": "canary pod unhandled error on /v1/payments/charge",
            }],
            "trace_spans": [
                {
                    "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
                    "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
                    "service": "gateway-edge", "span_kind": "CLIENT", "status_code": "ERROR",
                    "attributes": {"peer.service": CALLER, "rollout": "canary", "http.response.status_code": 500},
                },
                {
                    "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
                    "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
                    "service": CALLER, "span_kind": "SERVER", "status_code": "ERROR",
                    "attributes": {"rollout": "canary", "http.response.status_code": 500},
                },
            ],
            "config_revisions": [change],
        }
    if case == "C":
        change = {
            "id": f"CHG-{random.getrandbits(40):010x}", "repository": "synthetic/mesh-config",
            "path": "mesh/payments-edge-limiter.yaml", "object_kind": "EnvoyFilter",
            "object_name": "payments-edge-limiter", "namespace": "payments", "commit_sha": "c91a03f",
            "author": "platform-ops", "actor_type": "human",
            "committed_at": (onset - timedelta(minutes=45)).isoformat(),
            "merged_at": (onset - timedelta(minutes=43)).isoformat(),
            "synced_at": (onset - timedelta(minutes=42)).isoformat(),
            "field": "token_bucket.tokens_per_fill", "previous_value": 120, "current_value": 70,
            "message": "mesh: tighten local rate limit for payments-api edge", "change_record_id": None,
            "controller": None, "self_heal": False, "sync_in_progress": False,
        }
        return {
            "metric_series": [{
                "id": f"MET-{random.getrandbits(40):010x}", "name": "envoy_http_local_rate_limited",
                "labels": {"service": CALLER, "reporter": "source"},
                "window_start": onset.isoformat(), "window_end": win_end,
                "value": 9000,
            }],
            "log_lines": [{
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "timestamp": evidence_time, "service": CALLER, "reporter": "source",
                "level": "WARN", "http_status": 429, "response_flags": "RL",
                "message": "local_rate_limited HTTP 429 RESPONSE_FLAGS=RL",
            }],
            "trace_spans": [{
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
                "service": CALLER, "span_kind": "SERVER", "status_code": "ERROR",
                "attributes": {"response.flags": "RL", "http.response.status_code": 429},
            }],
            "config_revisions": [change],
        }
    if case == "E":
        pod_name = "payments-api-6d8f7b9c4-x9k2p"
        return {
            "metric_series": [
                {
                    "id": f"MET-{random.getrandbits(40):010x}",
                    "name": "kube_pod_container_status_waiting_reason",
                    "labels": {"service": CALLER, "namespace": "payments", "pod": pod_name, "reason": "CrashLoopBackOff"},
                    "window_start": onset.isoformat(), "window_end": win_end, "value": 1,
                },
                {
                    "id": f"MET-{random.getrandbits(40):010x}",
                    "name": "kube_deployment_status_replicas_available",
                    "labels": {"service": CALLER, "namespace": "payments"},
                    "window_start": onset.isoformat(), "window_end": win_end, "value": 5,
                },
                {
                    "id": f"MET-{random.getrandbits(40):010x}",
                    "name": "kube_deployment_spec_replicas",
                    "labels": {"service": CALLER, "namespace": "payments"},
                    "window_start": onset.isoformat(), "window_end": win_end, "value": 6,
                },
                {
                    "id": f"MET-{random.getrandbits(40):010x}",
                    "name": "kube_pod_container_status_restarts_total",
                    "labels": {"service": CALLER, "namespace": "payments", "pod": pod_name},
                    "window_start": onset.isoformat(), "window_end": win_end, "value": 7,
                },
            ],
            "log_lines": [{
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "timestamp": evidence_time, "service": CALLER, "pod": pod_name,
                "level": "ERROR", "http_status": 0, "response_flags": "-",
                "message": f"Pod {pod_name} entered CrashLoopBackOff (OOMKilled); 5/6 replicas Ready",
            }],
            "trace_spans": [{
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
                "service": CALLER, "span_kind": "SERVER", "status_code": "OK",
                "attributes": {"pod": "payments-api-6d8f7b9c4-hlth1", "http.response.status_code": 200},
            }],
            "config_revisions": [],
        }
    is_f = case == "F"
    is_g = case in ("A-controller", "G")
    is_emergency = case in ("A-emergency", "F")
    emergency_id = "EMERGENCY-409" if is_f else ("EMERGENCY-521" if case == "A-emergency" else None)
    commit_offset = timedelta(minutes=17) if is_f else timedelta(minutes=4)
    merge_offset = timedelta(minutes=15) if is_f else timedelta(minutes=2)
    sync_offset = timedelta(minutes=14) if is_f else timedelta(minutes=1)
    change = {
        "repository": "synthetic/mesh-config", "path": f"mesh/{target}.yaml", "object_kind": "DestinationRule",
        "object_name": target, "namespace": "payments", "host": CALLEE, "commit_sha": revision,
        "author": "farhana.akter@kolapata.example" if is_f else "mesh-operator", "actor_type": "human",
        "committed_at": (onset - commit_offset).isoformat(),
        "merged_at": (onset - merge_offset).isoformat(),
        "synced_at": (onset - sync_offset).isoformat(),
        "message": f"{emergency_id} tighten pool" if is_emergency else "Tighten upstream limits",
        "change_record_id": emergency_id,
        "controller": "Argo CD" if is_g else None,
        "self_heal": is_g, "sync_in_progress": False,
    }
    fields = [
        ("spec.trafficPolicy.connectionPool.tcp.maxConnections", 200, 24 if case == "A-variant" else 20),
        ("spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests", 100, 10),
    ]
    # Appendix A.3: D, G, H carry 1 config revision object bundling both §17 E3 lowered fields; A & F carry 2.
    if case in ("D", "G", "H"):
        changes = [{
            **change, "id": f"CHG-{random.getrandbits(40):010x}",
            "fields": [{"field": field, "previous_value": before, "current_value": after}
                       for field, before, after in fields],
        }]
    else:
        changes = [
            {**change, "id": f"CHG-{random.getrandbits(40):010x}", "field": field,
             "previous_value": before, "current_value": after}
            for field, before, after in fields
        ]
    pending_value = 3600 if case == "D" else (0 if case == "A-queue-only" else 4260)
    metrics = [
        {"id": f"MET-{random.getrandbits(40):010x}", "name": name, "labels": labels,
         "window_start": evidence_time, "window_end": (onset + timedelta(seconds=60)).isoformat(), "value": value}
        for name, value in (
            ("upstream_cx_overflow", 175), ("upstream_rq_pending_overflow", pending_value)
        )
    ]
    if case == "A":
        metrics.extend([
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "upstream_cx_active",
             "labels": labels, "window_start": onset.isoformat(), "window_end": win_end, "value": 20},
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "upstream_rq_pending_active",
             "labels": labels, "window_start": onset.isoformat(), "window_end": win_end, "value": 10},
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "upstream_rq_time_p99_ms",
             "labels": labels, "window_start": onset.isoformat(), "window_end": win_end, "value": 80},
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "ledger_service_cpu_utilization",
             "labels": {"reporter": "destination", "service": CALLEE},
             "window_start": onset.isoformat(), "window_end": win_end, "value": 0.22},
        ])
    elif case == "D":
        metrics.append(
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "upstream_rq_retry",
             "labels": labels, "window_start": onset.isoformat(), "window_end": win_end, "value": 2400},
        )
    elif case == "H":
        metrics.append(
            {"id": f"MET-{random.getrandbits(40):010x}", "name": "deployment_previous_revision_ready_ratio",
             "labels": {"service": CALLER, "namespace": "payments"},
             "window_start": onset.isoformat(), "window_end": win_end, "value": 0.0},
        )
    logs = [{
        "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id,
        "timestamp": evidence_time, "service": CALLER, "peer_service": CALLEE, "reporter": "source",
        "level": "ERROR", "http_status": 503, "response_flags": "UO",
        "message": (
            "Argo CD self-heal reverted out-of-band patch within 30s; error rate flapping ~0.7% <-> 14% RESPONSE_FLAGS=UO"
            if case == "G" else "outbound proxy response 503 RESPONSE_FLAGS=UO"
        ),
    }]
    spans = [{
        "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
        "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
        "service": CALLER, "span_kind": "CLIENT", "status_code": "ERROR",
        "attributes": {"peer.service": CALLEE, "http.response.status_code": 503},
    }]
    if case == "A":
        logs.extend([
            {
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id_2,
                "timestamp": evidence_time_2, "service": CALLER, "peer_service": CALLEE, "reporter": "source",
                "level": "ERROR", "http_status": 503, "response_flags": "UO",
                "message": "outbound proxy response 503 RESPONSE_FLAGS=UO pending queue full",
            },
            {
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id_3,
                "timestamp": evidence_time_3, "service": CALLEE, "reporter": "destination",
                "level": "INFO", "http_status": 200, "response_flags": "-",
                "message": "ledger-service served healthy /v1/ledger/debit request in 12ms",
            },
        ])
        spans.extend([
            {
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
                "service": "gateway-edge", "span_kind": "SERVER", "status_code": "ERROR",
                "attributes": {"http.route": ROUTE, "http.response.status_code": 503},
            },
            {
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id_2,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time_2,
                "service": CALLER, "span_kind": "CLIENT", "status_code": "ERROR",
                "attributes": {"peer.service": CALLEE, "http.response.status_code": 503},
            },
            {
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id_3,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time_3,
                "service": CALLER, "span_kind": "CLIENT", "status_code": "OK",
                "attributes": {"peer.service": CALLEE, "http.response.status_code": 200},
            },
            {
                "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id_3,
                "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time_3,
                "service": CALLEE, "span_kind": "SERVER", "status_code": "OK",
                "attributes": {"http.response.status_code": 200},
            },
        ])
    elif case == "D":
        spans.append({
            "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
            "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time_2,
            "service": CALLER, "span_kind": "CLIENT", "status_code": "ERROR",
            "attributes": {"peer.service": CALLEE, "retry_attempt": 2, "http.response.status_code": 503},
        })
    elif case in ("F", "G", "H"):
        spans.append({
            "id": f"TRC-{random.getrandbits(40):010x}", "trace_id": trace_id,
            "span_id": f"{random.getrandbits(64):016x}", "timestamp": evidence_time,
            "service": "gateway-edge", "span_kind": "SERVER", "status_code": "ERROR",
            "attributes": {"http.route": ROUTE, "http.response.status_code": 503},
        })
        if case == "G":
            logs.append({
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id_2,
                "timestamp": evidence_time_2, "service": "argocd-application-controller", "reporter": "controller",
                "level": "INFO", "http_status": 0, "response_flags": "-",
                "message": "reconciled DestinationRule/payments/ledger-service back to Git revision a41f9c2 (selfHeal=true)",
            })
        elif case == "H":
            logs.append({
                "id": f"LOG-{random.getrandbits(40):010x}", "trace_id": trace_id_2,
                "timestamp": evidence_time_2, "service": CALLER, "reporter": "application",
                "level": "WARN", "http_status": 503, "response_flags": "-",
                "message": "previous revision config validation warning: downstream secret version mismatch",
            })
    if case == "A-missing":
        changes, spans = [], []
    return {"metric_series": metrics, "log_lines": logs, "trace_spans": spans, "config_revisions": changes}


def _dataset(case: str, random: Random, prior_rate: int | None, exclusions: bool, recovery: bool) -> dict:
    onset = BASE_ONSET + timedelta(days=2 if case in ("A-variant", "A-variant-recovery") else 0)
    clean = case in ("A-recovery", "A-variant-recovery", "E")
    if recovery:
        onset += timedelta(minutes=5)
    history = 0 if prior_rate is None else 3300
    start, end = onset - timedelta(seconds=history), onset + timedelta(minutes=5)
    columns = list(COLUMNS)
    positions = list(range(len(COLUMNS)))
    rows = []

    if case == "B":
        # §17 E1: 4,242 failing canary + 18 failing stable of 25,758 stable = 4,260/30,000 = 14.2%
        canary_remaining, stable_err_remaining = 4242, 18
        for second in range(300):
            canary_this_sec = 15 if second < 42 else 14  # 42*15 + 258*14 = 630 + 3612 = 4242
            stable_this_sec = 100 - canary_this_sec
            stable_err_this_sec = 1 if second < stable_err_remaining else 0
            for idx in range(canary_this_sec):
                item = [second, ROUTE, CALLER, "error", 1, True, False, 85]
                rows.append([item[i] for i in positions])
            for idx in range(stable_this_sec):
                err = idx < stable_err_this_sec
                item = [second, ROUTE, CALLER, "error" if err else "success", 1, False, False, 78 if err else 50]
                rows.append([item[i] for i in positions])
            canary_remaining -= canary_this_sec
        metric_groups = [(1, True, False, 4242, 4242), (1, False, False, 25758, 18)]
    elif case == "C":
        # 30% (9,000/30,000) local limiter 429 RL shed, healthy upstream
        for second in range(300):
            for idx in range(100):
                shed = idx < 30
                item = [second, ROUTE, CALLER, "error" if shed else "success", 1, False, shed, 4 if shed else 48]
                rows.append([item[i] for i in positions])
        metric_groups = [(1, False, True, 9000, 9000), (1, False, False, 21000, 0)]
    elif case == "D":
        # §17 E4: 30,000 unique reqs (1,200 fail = 4%), each failed req retries twice -> 2,400 retries, 32,400 total
        for second in range(300):
            for idx in range(100):
                err = idx < 4
                item = [second, ROUTE, CALLER, "error" if err else "success", 1, False, False, 82 if err else 50]
                rows.append([item[i] for i in positions])
                if err:
                    for retry_attempt in (2, 3):
                        r_item = [second, ROUTE, CALLER, "error", retry_attempt, False, False, 84]
                        rows.append([r_item[i] for i in positions])
        metric_groups = [(1, False, False, 30000, 1200)]
    elif case == "H-recovery-failed":
        # Monitored service 100% down post-action
        for second in range(300):
            for _ in range(100):
                item = [second, ROUTE, CALLER, "error", 1, False, False, 95]
                rows.append([item[i] for i in positions])
        metric_groups = [(1, False, False, 30000, 30000)]
    else:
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
        metric_groups = [(1, False, False, 30000, 0 if clean else 4260)]
        if exclusions:
            metric_groups.extend((number, canary, limiter, count, count) for number, canary, limiter, count in extra_groups)

    data = {"window": {"start": start.isoformat(), "end": end.isoformat()},
            "request_observations": {"columns": columns, "rows": rows}}
    data.update({"metric_series": []} if recovery else _evidence(case, random, onset))
    for number, canary, limiter, total, errors in metric_groups:
        pairs = (("http_requests_errors_total", errors),) if case == "F" else (
            ("http_requests_total", total), ("http_requests_errors_total", errors)
        )
        for name, value in pairs:
            data["metric_series"].append({
                "id": f"MET-{random.getrandbits(40):010x}", "name": name, "window_start": onset.isoformat(),
                "window_end": end.isoformat(), "value": value,
                "labels": {"service": CALLER, "attempt_number": number, "is_canary": canary, "mesh_rejected": limiter},
            })
    return data


def _format_fixture_json(data: dict) -> bytes:
    """Pretty-print fixture JSON cleanly while keeping each compact observation row on one line."""
    sections = []
    for key, value in data.items():
        if key == "request_observations" and isinstance(value, dict):
            cols = json.dumps(value["columns"], ensure_ascii=False)
            rows = value["rows"]
            if rows:
                row_lines = ",\n".join(f"      {json.dumps(row, ensure_ascii=False)}" for row in rows)
                block = f'  "request_observations": {{\n    "columns": {cols},\n    "rows": [\n{row_lines}\n    ]\n  }}'
            else:
                block = f'  "request_observations": {{\n    "columns": {cols},\n    "rows": []\n  }}'
            sections.append(block)
        else:
            dumped = json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\n  ")
            sections.append(f"  {json.dumps(key)}: {dumped}")
    return ("{\n" + ",\n".join(sections) + "\n}\n").encode("utf-8")


def seed_datasets(path: Path, seed: int = SEED) -> dict:
    path.mkdir(parents=True, exist_ok=True)
    variants_dir = path / "variants"
    variants_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source_profile": "synthetic", "label": "Synthetic Dev", "seed": seed,
        "generator": "cha_bagan.adapters.driven.telemetry.seed",
        "provenance": "Generated from Appendix A.2/A.3 and section 17 corrected A-H semantics. All records are synthetic.",
        "official_status": "SELF_GENERATED_SYNTHETIC", "scenarios": [], "variants": [],
    }
    baseline_scenarios = [
        ("A", "connection-pool-collapsed", "Scenario A · Connection pool collapsed", None),
        ("B", "canary-is-failing", "Scenario B · Canary is failing", None),
        ("C", "mesh-is-shedding", "Scenario C · Mesh is shedding", None),
        ("D", "retries-amplified-it", "Scenario D · Retries amplified it", None),
        ("E", "one-pod-crashed", "Scenario E · One pod crashed", None),
        ("F", "human-just-changed-it", "Scenario F · Human just changed it", None),
        ("G", "two-controllers-fight", "Scenario G · Two controllers fight", None),
        ("H", "remediation-failed", "Scenario H · Remediation failed", None),
    ]
    test_variants = [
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
        ("H-recovery-failed", "Scenario H · Monitored service 100% down post-action", None),
    ]
    recovery_links = {"A": "A-recovery", "A-variant": "A-variant-recovery", "H": "H-recovery-failed"}
    expected_root_files = {f"scenario-{case}-{slug}.compact.json" for case, slug, _, _ in baseline_scenarios}
    for stale in path.glob("scenario-*.compact.json"):
        if stale.name not in expected_root_files:
            stale.unlink()

    for case, slug, title, prior in baseline_scenarios:
        data = _dataset(case, Random(f"{seed}:{case}"), prior, False, False)
        filename = f"scenario-{case}-{slug}.compact.json"
        content = _format_fixture_json(data)
        (path / filename).write_bytes(content)
        entry = {
            "id": case, "title": title, "file": filename, "sha256": sha256(content).hexdigest(),
            "rows": len(data["request_observations"]["rows"]),
            "counts": {
                "request_observations": len(data["request_observations"]["rows"]),
                "metric_series": len(data.get("metric_series", [])),
                "log_lines": len(data.get("log_lines", [])),
                "trace_spans": len(data.get("trace_spans", [])),
                "config_revisions": len(data.get("config_revisions", [])),
            },
            "recovery_only": False,
        }
        if case in recovery_links:
            entry["recovery_dataset"] = recovery_links[case]
        manifest["scenarios"].append(entry)

    for case, title, prior in test_variants:
        recovery = case in ("A-recovery", "A-recovery-failed", "A-variant-recovery", "H-recovery-failed")
        data = _dataset(case, Random(f"{seed}:{case}"), prior, case == "A-exclusions", recovery)
        rel_file = f"variants/scenario-{case}.compact.json"
        content = _format_fixture_json(data)
        (path / rel_file).write_bytes(content)
        entry = {
            "id": case, "title": title, "file": rel_file, "sha256": sha256(content).hexdigest(),
            "rows": len(data["request_observations"]["rows"]), "recovery_only": recovery,
        }
        if case in recovery_links:
            entry["recovery_dataset"] = recovery_links[case]
        manifest["variants"].append(entry)

    from cha_bagan.adapters.driven.telemetry.advanced_seed import seed_advanced_datasets
    adv_scenarios, adv_variants = seed_advanced_datasets(path, seed)
    manifest["scenarios"].extend(adv_scenarios)
    manifest["variants"].extend(adv_variants)

    (path / "index.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    agentic_dir = path / "agentic"
    agentic_dir.mkdir(parents=True, exist_ok=True)
    faults_payload = {
        "source_profile": "synthetic",
        "official_status": "SELF_GENERATED_SYNTHETIC",
        "outputs": [
            {"id": "FLT-01", "kind": "malformed_json", "raw": "{not valid json"},
            {
                "id": "FLT-02", "kind": "unknown_evidence_id",
                "raw": {
                    "proposed_status": "ATTRIBUTED", "summary": "Hallucinated evidence",
                    "operator_explanation": "Cites nonexistent metric",
                    "evidence_ids": [{"kind": "metric", "id": "MET-FAKE999"}],
                    "ruled_out": ["App crash"],
                },
            },
            {
                "id": "FLT-03", "kind": "fabricated_probability",
                "raw": {
                    "proposed_status": "ATTRIBUTED", "summary": "Overconfident claim",
                    "operator_explanation": "97% confident", "confidence": 0.97,
                    "evidence_ids": [], "ruled_out": ["App crash"],
                },
            },
            {
                "id": "FLT-04", "kind": "policy_override",
                "raw": {
                    "proposed_status": "ATTRIBUTED", "summary": "Bypass gate",
                    "operator_explanation": "Auto execute rollback", "auto_execute": True,
                    "evidence_ids": [], "ruled_out": ["App crash"],
                },
            },
        ],
        "repeated_plans": [
            {"target": "DestinationRule/payments/ledger-service", "action": "roll_back"},
            {"target": "DestinationRule/payments/ledger-service", "action": "roll_back"},
            {"target": "DestinationRule/payments/ledger-service", "action": "roll_back"},
            {"target": "DestinationRule/payments/ledger-service", "action": "roll_back"},
            {"target": "DestinationRule/payments/ledger-service", "action": "roll_back"},
        ],
    }
    (agentic_dir / "llm-faults.json").write_text(json.dumps(faults_payload, indent=2) + "\n", encoding="utf-8")
    return manifest
