"""Send real OTLP/HTTP JSON telemetry (traces, metrics, logs) to OTel Collector or CHA-BAGAN directly.

Examples:
    # 1) Direct zero-Docker ingest into CHA-BAGAN API:
    uv run python scripts/send_otlp_demo.py --mode direct --api-url http://127.0.0.1:8765

    # 2) Full OTel Collector (:4318) -> Prometheus + Loki + Tempo -> CHA-BAGAN /incidents/live:
    uv run python scripts/send_otlp_demo.py --mode collector --collector-url http://127.0.0.1:4318 --api-url http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect ({code}) refused", headers, fp)

    http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = redirect_request


def _post_json(url: str, payload: dict, token: str | None = None, timeout: float = 10.0) -> tuple[int, dict]:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise RuntimeError(f"Refusing non-HTTP(S) URL: {url!r}")
    data = json.dumps(payload, allow_nan=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"POST {url} failed ({exc.code}): {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"POST {url} failed: {exc}") from exc


def build_otlp_outage(
    service: str,
    peer: str,
    base_epoch: float,
    *,
    span_step_seconds: float = 5.0,
) -> tuple[dict, dict, dict, dict]:
    t0_ns = int(base_epoch * 1e9)
    step_ns = int(span_step_seconds * 1_000_000_000)
    spans = []
    for i in range(20):
        is_err = i >= 16
        start_ns = t0_ns + i * step_ns
        dur_ns = (580 if is_err else 38) * 1_000_000
        spans.append(
            {
                "traceId": f"{int(base_epoch) + i:032x}",
                "spanId": f"{int(base_epoch) + i:016x}",
                "name": "POST /v1/payments/charge",
                "kind": 2,
                "startTimeUnixNano": str(start_ns),
                "endTimeUnixNano": str(start_ns + dur_ns),
                "status": {"code": 2 if is_err else 1},
                "attributes": [
                    {"key": "http.response.status_code", "value": {"intValue": "503" if is_err else "200"}},
                    {"key": "http.route", "value": {"stringValue": "/v1/payments/charge"}},
                    {"key": "http.request.method", "value": {"stringValue": "POST"}},
                    {"key": "peer.service", "value": {"stringValue": peer}},
                ],
            }
        )
    err_trace_id = f"{int(base_epoch) + 16:032x}"
    err_start_ns = t0_ns + 16 * step_ns
    metric_end_ns = t0_ns + 18 * step_ns
    spans.append(
        {
            "traceId": err_trace_id,
            "spanId": f"{int(base_epoch) + 999:016x}",
            "name": f"POST {peer}/debit",
            "kind": 3,
            "startTimeUnixNano": str(err_start_ns),
            "endTimeUnixNano": str(err_start_ns + 22_000_000),
            "status": {"code": 2},
            "attributes": [
                {"key": "http.response.status_code", "value": {"intValue": "503"}},
                {"key": "peer.service", "value": {"stringValue": peer}},
            ],
        }
    )
    traces = {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }
    metrics = {
        "resourceMetrics": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "upstream_cx_overflow",
                                "sum": {
                                    "aggregationTemporality": 2,
                                    "isMonotonic": True,
                                    "dataPoints": [
                                        {
                                            "startTimeUnixNano": str(t0_ns),
                                            "timeUnixNano": str(metric_end_ns),
                                            "asInt": "64",
                                            "attributes": [
                                                {"key": "reporter", "value": {"stringValue": "source"}},
                                                {"key": "caller", "value": {"stringValue": service}},
                                                {"key": "callee", "value": {"stringValue": peer}},
                                            ],
                                        }
                                    ],
                                },
                            },
                            {
                                "name": "upstream_rq_pending_overflow",
                                "sum": {
                                    "aggregationTemporality": 2,
                                    "isMonotonic": True,
                                    "dataPoints": [
                                        {
                                            "startTimeUnixNano": str(t0_ns),
                                            "timeUnixNano": str(metric_end_ns),
                                            "asInt": "4",
                                            "attributes": [
                                                {"key": "reporter", "value": {"stringValue": "source"}},
                                                {"key": "caller", "value": {"stringValue": service}},
                                                {"key": "callee", "value": {"stringValue": peer}},
                                            ],
                                        }
                                    ],
                                },
                            },
                        ]
                    }
                ],
            }
        ]
    }
    logs = {
        "resourceLogs": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(err_start_ns),
                                "traceId": err_trace_id,
                                "body": {"stringValue": f"upstream overflow 503 UO calling {peer}"},
                                "attributes": [
                                    {"key": "reporter", "value": {"stringValue": "source"}},
                                    {"key": "peer.service", "value": {"stringValue": peer}},
                                    {"key": "http.response.status_code", "value": {"intValue": "503"}},
                                    {"key": "response_flags", "value": {"stringValue": "UO"}},
                                    {"key": "http.route", "value": {"stringValue": "/v1/payments/charge"}},
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    onset = datetime.fromtimestamp(base_epoch, tz=UTC)
    change = {
        "object_kind": "DestinationRule",
        "object_name": peer,
        "host": peer,
        "namespace": "payments",
        "file": f"mesh/{peer}.yaml",
        "commit_sha": f"live{int(base_epoch):x}"[:12],
        "author": "mesh-operator",
        "committed_at": (onset - timedelta(minutes=7)).isoformat(),
        "merged_at": (onset - timedelta(minutes=4)).isoformat(),
        "synced_at": (onset - timedelta(minutes=1)).isoformat(),
        "fields": [
            {
                "field": "spec.trafficPolicy.connectionPool.tcp.maxConnections",
                "previous_value": 200,
                "current_value": 20,
            },
            {
                "field": "spec.trafficPolicy.connectionPool.http.http1MaxPendingRequests",
                "previous_value": 100,
                "current_value": 10,
            },
        ],
    }
    return traces, metrics, logs, change


def main() -> int:
    parser = argparse.ArgumentParser(description="Send live OTLP telemetry to OTel Collector or CHA-BAGAN.")
    parser.add_argument("--mode", choices=["direct", "collector"], default="direct")
    parser.add_argument("--service", default="payments-api")
    parser.add_argument("--peer", default="ledger-service")
    parser.add_argument("--api-url", default="http://127.0.0.1:8765")
    parser.add_argument("--collector-url", default="http://127.0.0.1:4318")
    parser.add_argument("--token", default=os.environ.get("CHA_BAGAN_API_TOKEN"))
    parser.add_argument("--wait-seconds", type=float, default=18.0, help="Wait for collector tail-sampling and Prometheus scrape")
    args = parser.parse_args()

    try:
        now = time.time()
        api = args.api_url.rstrip("/")

        if args.mode == "direct":
            base_epoch = now - 110.0
            traces, metrics, logs, change = build_otlp_outage(args.service, args.peer, base_epoch)
            combined = {**traces, **metrics, **logs}
            status, body = _post_json(
                f"{api}/incidents/ingest/otlp",
                {
                    "service": args.service,
                    "title": f"Live OTLP · {args.service} pool exhaustion",
                    "otlp": combined,
                    "changes": [change],
                },
                token=args.token,
            )
            print(f"DIRECT_INGEST_STATUS={status} INCIDENT_ID={body.get('incident_id')} CAUSE={body.get('attributed_cause', {}).get('status')}")
            return 0

        # Collector mode: Prometheus exposes pushed metrics at scrape time (now), so emit a tight live burst
        # aligned with the scrape window to avoid artificial leading scrape gaps on newly created series.
        base_epoch = now - 18.0
        traces, metrics, logs, change = build_otlp_outage(args.service, args.peer, base_epoch, span_step_seconds=0.8)
        collector = args.collector_url.rstrip("/")
        for signal_path, payload in (("/v1/traces", traces), ("/v1/metrics", metrics), ("/v1/logs", logs)):
            st, _ = _post_json(f"{collector}{signal_path}", payload)
            print(f"OTLP_PUSH {signal_path} -> HTTP {st}")
        st_ch, ch_resp = _post_json(f"{api}/changes", change, token=args.token)
        print(f"CHANGE_EVENT -> HTTP {st_ch} ID={ch_resp.get('id')}")
        if args.wait_seconds > 0:
            time.sleep(args.wait_seconds)
        st_live, inc = _post_json(
            f"{api}/incidents/live",
            {
                "service": args.service,
                "start": base_epoch - 5.0,
                "end": time.time() + 5.0,
                "title": f"Live OTel Stack · {args.service}",
            },
            token=args.token,
        )
        print(f"LIVE_INCIDENT_STATUS={st_live} INCIDENT_ID={inc.get('incident_id')} CAUSE={inc.get('attributed_cause', {}).get('status')}")
        return 0
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
