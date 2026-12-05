import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src"
PURE = {
    "__future__", "abc", "collections", "dataclasses", "datetime", "decimal", "enum", "functools",
    "hashlib", "itertools", "json", "math", "re", "statistics", "typing", "uuid",
}
DYNAMIC = {"importlib", "__import__", "exec", "eval"}


def imports(file):
    parts = file.relative_to(ROOT).with_suffix("").parts
    package = ".".join(parts[:-1])
    for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parent = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                yield parent
                if not node.module:
                    yield from (f"{parent}.{alias.name}" for alias in node.names)
            else:
                yield node.module
        elif isinstance(node, ast.Name) and node.id in DYNAMIC:
            yield node.id


def test_source_import_boundaries():
    for layer in ("domain", "application", "adapters/driving", "adapters/driven"):
        directory = ROOT / "cha_bagan" / layer
        assert directory.is_dir()
        for file in directory.rglob("*.py"):
            for name in imports(file):
                root = name.split(".")[0]
                if layer == "domain":
                    assert root in PURE or name.startswith("cha_bagan.domain."), (file, name)
                elif layer == "application":
                    assert root in PURE | {"time", "logging"} or name.startswith(
                        ("cha_bagan.domain.", "cha_bagan.application.")
                    ), (file, name)
                elif root == "cha_bagan":
                    own = "cha_bagan.adapters." + layer.split("/")[-1] + "."
                    if layer == "adapters/driven":
                        own += file.relative_to(directory).parts[0] + "."
                    assert name.startswith((own, "cha_bagan.domain.")), (file, name)


def test_domain_import_has_no_framework_side_effects():
    modules = sorted(
        ".".join(file.relative_to(ROOT).with_suffix("").parts)
        for file in (ROOT / "cha_bagan" / "domain").rglob("*.py")
        if file.name != "__init__.py"
    )
    assert "cha_bagan.domain.services.slo_evaluator" in modules
    statement = (
        f"import importlib, sys; "
        f"[importlib.import_module(name) for name in {modules!r}]; "
        "assert not {'fastapi', 'yaml', 'sqlite3', 'pydantic', 'uvicorn', 'starlette', 'httpx2'} & set(sys.modules)"
    )
    check = subprocess.run(
        [sys.executable, "-c", statement],
        check=False, capture_output=True, text=True,
    )
    assert check.returncode == 0, check.stderr
