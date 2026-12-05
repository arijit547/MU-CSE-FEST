import argparse
import json
import os
import time
from pathlib import Path

import uvicorn

from cha_bagan.adapters.driven.clock.clock import FixedClock
from cha_bagan.adapters.driven.notification.in_app import InAppNotifier
from cha_bagan.adapters.driven.persistence.outbox_store import OutboxStore
from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore
from cha_bagan.adapters.driven.reasoning.fault_reasoning import FaultReasoningAdapter
from cha_bagan.adapters.driven.reasoning.llm_reasoning import (
    LLMConfig,
    LLMReasoningAdapter,
)
from cha_bagan.adapters.driven.reasoning.rules_reasoning import RulesReasoningAdapter
from cha_bagan.adapters.driven.remediation.git_pr_remediation import GitPRRemediation
from cha_bagan.adapters.driven.remediation.simulated_cluster import SimulatedCluster
from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.live_bundle_builder import (
    LiveTelemetryBundleBuilder,
)
from cha_bagan.adapters.driven.telemetry.live_query_adapters import (
    LiveTelemetryCorrelator,
    LokiLogsAdapter,
    PrometheusMetricsAdapter,
    TempoTracesAdapter,
)
from cha_bagan.adapters.driven.telemetry.seed import SEED, seed_datasets
from cha_bagan.adapters.driving.api.app import build_http
from cha_bagan.application.dashboard_stream import DashboardStream
from cha_bagan.application.incident_service import IncidentService
from cha_bagan.application.outbox_worker import OutboxWorker
from cha_bagan.composition.config_loader import ROOT, load_config
from cha_bagan.domain.services.self_observability import PlatformTelemetryMonitor


def _build_reasoning(mode: str, data_dir: Path):
    rules = RulesReasoningAdapter()
    if mode == "rules":
        return rules
    if mode == "fault":
        return FaultReasoningAdapter(data_dir / "agentic" / "llm-faults.json", fallback=rules)
    if mode == "llm":
        provider = os.environ.get("CHA_BAGAN_LLM_PROVIDER", "openai_compat")
        api_key = os.environ.get("CHA_BAGAN_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        default_base = "https://api.openai.com/v1" if provider == "openai_compat" else ""
        cfg = LLMConfig(
            provider=provider,
            base_url=os.environ.get("CHA_BAGAN_LLM_BASE_URL") or default_base,
            api_key=api_key,
            model=os.environ.get("CHA_BAGAN_LLM_MODEL", "gpt-5.6-terra"),
            timeout_seconds=float(os.environ.get("CHA_BAGAN_LLM_TIMEOUT_SECONDS", "30")),
        )
        return LLMReasoningAdapter(cfg, fallback=rules)
    raise ValueError(f"Unsupported reasoning adapter: {mode}")


def _build_remediation(mode: str):
    if mode == "simulated":
        return SimulatedCluster()
    if mode == "git_pr":
        repo_env = os.environ.get("CHA_BAGAN_GITOPS_REPO")
        return GitPRRemediation(repo_dir=Path(repo_env) if repo_env else None)
    raise ValueError(f"Unsupported remediation adapter: {mode}")


def _build_live_telemetry(mode: str):
    if mode != "live":
        return None
    prom_url = os.environ.get("CHA_BAGAN_PROMETHEUS_URL", "http://127.0.0.1:9090")
    loki_url = os.environ.get("CHA_BAGAN_LOKI_URL", "http://127.0.0.1:3100")
    tempo_url = os.environ.get("CHA_BAGAN_TEMPO_URL", "http://127.0.0.1:3200")
    return LiveTelemetryCorrelator(
        PrometheusMetricsAdapter(prom_url),
        LokiLogsAdapter(loki_url),
        TempoTracesAdapter(tempo_url),
    )


def build_service(
    data_dir: Path | None = None,
    db_path: Path | None = None,
    recovery_dataset: str | None = None,
    reasoning_adapter: str | None = None,
    remediation_adapter: str | None = None,
):
    config = load_config(Path(os.environ.get("CHA_BAGAN_CONFIG_DIR", ROOT / "config")))
    data = data_dir or Path(os.environ.get("CHA_BAGAN_DATA_DIR", ROOT / config["fixtures"]["data_dir"]))
    database = db_path or Path(os.environ.get("CHA_BAGAN_DB", ROOT / ".ops" / "scenario-a.sqlite"))
    remediation_mode = (
        remediation_adapter
        or os.environ.get("CHA_BAGAN_REMEDIATION_ADAPTER")
        or config["adapters"].get("remediation", "simulated")
    )
    reasoning_mode = (
        reasoning_adapter
        or os.environ.get("CHA_BAGAN_REASONING_ADAPTER")
        or config["adapters"].get("reasoning", "rules")
    )
    override = recovery_dataset or os.environ.get("CHA_BAGAN_RECOVERY_DATASET")
    config["adapters"]["remediation"] = remediation_mode
    config["fixtures"]["recovery_dataset_override"] = override
    config["fixtures"]["recovery_dataset"] = override or config["fixtures"]["recovery_dataset"]
    store = SQLiteAuditStore(database)
    outbox = OutboxStore(database)
    dispatch_mode = os.environ.get("CHA_BAGAN_DISPATCH_MODE") or config["adapters"].get("dispatch_mode", "sync")
    telemetry_mode = os.environ.get("CHA_BAGAN_TELEMETRY_MODE") or config["adapters"].get("telemetry", "fixture")
    fixtures = FixtureCatalog(data)
    reasoning = _build_reasoning(reasoning_mode, data)
    remediation = _build_remediation(remediation_mode)
    live_telemetry = _build_live_telemetry(telemetry_mode)
    telemetry_ingest = LiveTelemetryBundleBuilder()
    notifier = InAppNotifier()
    fault_reasoning = FaultReasoningAdapter(data / "agentic" / "llm-faults.json", fallback=RulesReasoningAdapter())
    monitor = PlatformTelemetryMonitor()
    return (
        IncidentService(
            fixtures, store, remediation, FixedClock, config,
            reasoning=reasoning, fault_reasoning=fault_reasoning, monitor=monitor,
            outbox=outbox, dispatch_mode=dispatch_mode,
            live_telemetry=live_telemetry, telemetry_ingest=telemetry_ingest, notifier=notifier,
        ),
        store,
        fixtures,
    )


def build_app(
    data_dir: Path | None = None,
    db_path: Path | None = None,
    recovery_dataset: str | None = None,
    reasoning_adapter: str | None = None,
    remediation_adapter: str | None = None,
):
    service, store, _ = build_service(data_dir, db_path, recovery_dataset, reasoning_adapter, remediation_adapter)
    return build_http(service, ROOT / "web" / "dist", DashboardStream(store))


def main() -> None:
    parser = argparse.ArgumentParser(prog="cha-bagan")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "reset-seed"):
        commands.add_parser(name).add_argument("--seed", type=int, default=SEED)
    commands.add_parser("replay").add_argument("dataset", default="A", nargs="?")
    serve_cmd = commands.add_parser("serve")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8765)
    worker_cmd = commands.add_parser("worker")
    worker_cmd.add_argument("--worker-id", default=os.environ.get("CHA_BAGAN_INSTANCE_ID", "worker-1"))
    worker_cmd.add_argument("--once", action="store_true")
    args = parser.parse_args()
    db_arg: Path | None = None
    if args.db is not None:
        raw_db = os.fspath(args.db)
        if "\x00" in raw_db or "?" in raw_db or "#" in raw_db or raw_db.lower().startswith("file:") or ".." in args.db.parts:
            parser.error(f"Unsafe database path: {raw_db!r}")
        db_arg = args.db.expanduser().resolve()
    if args.command == "serve":
        uvicorn.run(build_app(args.data_dir, db_arg), host=args.host, port=args.port)
        return
    service, store, catalog = build_service(args.data_dir, db_arg)
    if args.command == "worker":
        from cha_bagan.domain.services.lifecycle import CommandError, NotFoundError

        outbox = OutboxStore(store.path)

        def pre_check(job: dict) -> tuple[bool, str | None]:
            state = service.get_control_state()
            if state["kill_switch_active"]:
                return False, "KILL_SWITCH_ACTIVE"
            try:
                inc = store.get(job["incident_id"])
            except NotFoundError:
                return False, "INCIDENT_NOT_FOUND"
            if inc.get("taken_over"):
                return False, "OPERATOR_TAKEOVER_ACTIVE"
            return True, None

        def reconcile_target(job: dict) -> dict | None:
            try:
                inc = store.get(job["incident_id"])
            except NotFoundError:
                return None
            prior = (inc.get("_receipts") or {}).get(job["idempotency_key"])
            if not prior:
                return None
            outcome = prior.get("outcome")
            if isinstance(outcome, dict) and "error" not in outcome and not outcome.get("queued"):
                return {**outcome, "reconciled": True}
            return None

        def execute(job: dict, *, fence_token: int) -> dict:
            result = service.execute_outbox_job(job, fence_token=fence_token)
            if isinstance(result, dict) and "error" in result:
                raise CommandError(result["error"], str(result.get("message") or result["error"]))
            return {**result, "fence_token": fence_token}

        worker = OutboxWorker(
            outbox, execute, pre_check=pre_check, reconcile_target=reconcile_target, worker_id=args.worker_id,
        )
        if args.once:
            print(json.dumps(worker.process_once() or {"status": "IDLE"}))
        else:
            worker.run_loop(heartbeat=lambda: store.dashboard_worker_heartbeat(args.worker_id, time.time()))
        return
    if args.command in ("seed", "reset-seed"):
        manifest = seed_datasets(catalog.path, args.seed)
        if args.command == "reset-seed":
            store.reset()
        print(json.dumps({"label": manifest["label"], "seed": manifest["seed"], "data_dir": str(catalog.path),
                          "datasets": len(manifest["scenarios"]), "official_status": manifest["official_status"]}))
    else:
        incident = service.run_scenario(args.dataset)
        print(json.dumps(incident, indent=2, ensure_ascii=True))
