import argparse
import json
import os
from pathlib import Path

import uvicorn

from cha_bagan.adapters.driven.clock.clock import FixedClock
from cha_bagan.adapters.driven.persistence.sqlite_store import SQLiteAuditStore
from cha_bagan.adapters.driven.remediation.simulated_cluster import SimulatedCluster
from cha_bagan.adapters.driven.telemetry.fixture_catalog import FixtureCatalog
from cha_bagan.adapters.driven.telemetry.seed import SEED, seed_datasets
from cha_bagan.adapters.driving.api.app import build_http
from cha_bagan.application.incident_service import IncidentService
from cha_bagan.composition.config_loader import ROOT, load_config


def build_service(data_dir: Path | None = None, db_path: Path | None = None, recovery_dataset: str | None = None):
    config = load_config(Path(os.environ.get("CHA_BAGAN_CONFIG_DIR", ROOT / "config")))
    data = data_dir or Path(os.environ.get("CHA_BAGAN_DATA_DIR", ROOT / config["fixtures"]["data_dir"]))
    database = db_path or Path(os.environ.get("CHA_BAGAN_DB", ROOT / ".ops" / "scenario-a.sqlite"))
    if config["adapters"]["remediation"] != "simulated":
        raise ValueError("Only the simulated remediation adapter is available")
    override = recovery_dataset or os.environ.get("CHA_BAGAN_RECOVERY_DATASET")
    config["fixtures"]["recovery_dataset_override"] = override
    config["fixtures"]["recovery_dataset"] = override or config["fixtures"]["recovery_dataset"]
    store = SQLiteAuditStore(database)
    fixtures = FixtureCatalog(data)
    return IncidentService(fixtures, store, SimulatedCluster(), FixedClock, config), store, fixtures


def build_app(data_dir: Path | None = None, db_path: Path | None = None, recovery_dataset: str | None = None):
    service, _, _ = build_service(data_dir, db_path, recovery_dataset)
    return build_http(service, ROOT / "web" / "dist")


def main() -> None:
    parser = argparse.ArgumentParser(prog="cha-bagan")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "reset-seed"):
        commands.add_parser(name).add_argument("--seed", type=int, default=SEED)
    commands.add_parser("replay").add_argument("dataset", default="A", nargs="?")
    commands.add_parser("serve").add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.command == "serve":
        uvicorn.run(build_app(args.data_dir, args.db), host="127.0.0.1", port=args.port)
        return
    service, store, catalog = build_service(args.data_dir, args.db)
    if args.command in ("seed", "reset-seed"):
        manifest = seed_datasets(catalog.path, args.seed)
        if args.command == "reset-seed":
            store.reset()
        print(json.dumps({"label": manifest["label"], "seed": manifest["seed"], "data_dir": str(catalog.path),
                          "datasets": len(manifest["scenarios"]), "official_status": manifest["official_status"]}))
    else:
        incident = service.run_scenario(args.dataset)
        print(json.dumps(incident, indent=2, ensure_ascii=True))
