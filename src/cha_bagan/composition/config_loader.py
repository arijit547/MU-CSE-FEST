from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]


def load_config(directory: Path = ROOT / "config") -> dict:
    return {
        name: yaml.safe_load((directory / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("slo", "fixtures", "policies", "adapters")
    }
