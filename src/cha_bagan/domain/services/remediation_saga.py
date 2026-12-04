from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_SAGA_ORDER = (
    "open_pr",
    "ci_check",
    "approval_gate",
    "merge_pr",
    "confirm_sync_readback",
)


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _deep_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_deep_copy(item) for item in value]
    return value


def _strict_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_strict_eq(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_strict_eq(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _split_path(path: Any) -> tuple[str, ...]:
    if not isinstance(path, str) or not path:
        raise ValueError(f"INVALID_FIELD_PATH: {path!r}")
    parts = tuple(path.split("."))
    if any(not part for part in parts):
        raise ValueError(f"INVALID_FIELD_PATH: {path!r}")
    return parts


def _get_nested(doc: dict[str, Any], path: str) -> tuple[bool, Any]:
    parts = _split_path(path)
    cursor: Any = doc
    for part in parts:
        if isinstance(cursor, dict) and part in cursor:
            cursor = cursor[part]
        else:
            return False, None
    return True, cursor


def _set_nested(doc: dict[str, Any], path: str, value: Any) -> None:
    parts = _split_path(path)
    cursor: Any = doc
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if nxt is None:
            nxt = {}
            cursor[part] = nxt
        elif not isinstance(nxt, dict):
            raise ValueError(f"FIELD_CONFLICT: non-mapping segment {part!r} along {path}")
        cursor = nxt
    cursor[parts[-1]] = _deep_copy(value)


def predict_silent_regression(controller: str | None, reconcile_interval_seconds: int) -> dict[str, Any]:
    if reconcile_interval_seconds < 0:
        raise ValueError("reconcile_interval_seconds must be non-negative.")

    name = (controller or "").strip()
    lowered = name.lower()
    is_flux_style = ("flux" in lowered) or reconcile_interval_seconds >= 300
    is_argo_style = (not is_flux_style) and (
        "argo" in lowered or (0 < reconcile_interval_seconds <= 60)
    )

    if is_flux_style:
        window_s = reconcile_interval_seconds if reconcile_interval_seconds > 0 else 600
        window_min = round(window_s / 60, 2)
        label = name or "Flux-style GitOps controller"
        return {
            "controller": label,
            "controller_class": "flux_long_reconcile",
            "reconcile_interval_seconds": reconcile_interval_seconds,
            "predicted_regression_window_seconds": window_s,
            "predicted_regression_window_minutes": window_min,
            "silent_regression_risk": True,
            "risk_level": "HIGH",
            "require_readback_confirmation": True,
            "warning": (
                f"{label} reconciles on a long {window_s}s ({window_min:g} min) interval: "
                "remediation may appear healthy briefly before a silent regression overwrites it. "
                "Do not declare sync confirmed until controller readback matches the merged revision."
            ),
        }

    if is_argo_style:
        window_s = reconcile_interval_seconds if reconcile_interval_seconds > 0 else 30
        window_min = round(window_s / 60, 2)
        label = name or "Argo CD"
        return {
            "controller": label,
            "controller_class": "argo_fast_self_heal",
            "reconcile_interval_seconds": reconcile_interval_seconds,
            "predicted_regression_window_seconds": window_s,
            "predicted_regression_window_minutes": window_min,
            "silent_regression_risk": False,
            "risk_level": "MODERATE",
            "require_readback_confirmation": True,
            "warning": (
                f"{label} enforces fast ~{window_s}s self-heal reconciliation: "
                "apply changes through Git PR and do not declare sync confirmed until controller readback matches."
            ),
        }

    window_s = reconcile_interval_seconds
    window_min = round(window_s / 60, 2)
    label = name or "unmanaged"
    managed = window_s > 0
    return {
        "controller": label,
        "controller_class": "custom" if managed else "unmanaged",
        "reconcile_interval_seconds": reconcile_interval_seconds,
        "predicted_regression_window_seconds": window_s,
        "predicted_regression_window_minutes": window_min,
        "silent_regression_risk": False,
        "risk_level": "MODERATE" if managed else "LOW",
        "require_readback_confirmation": managed,
        "warning": (
            f"{label} reconciles every {window_s}s: "
            "do not declare sync confirmed until controller readback matches."
            if managed
            else "No GitOps controller reconciliation interval configured; verify live readback after apply."
        ),
    }


def resolve_field_level_patch(
    base_doc: dict[str, Any],
    current_doc: dict[str, Any],
    diff: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    seen_paths: list[tuple[tuple[str, ...], str]] = []
    for item in diff:
        path = item["path"]
        parts = _split_path(path)
        for prev_parts, prev_path in seen_paths:
            prefix_len = min(len(parts), len(prev_parts))
            if parts[:prefix_len] == prev_parts[:prefix_len]:
                raise ValueError(
                    f"OVERLAPPING_DIFF_PATH: {path!r} conflicts with {prev_path!r}"
                )
        seen_paths.append((parts, path))

    patched = _deep_copy(current_doc)
    applied: list[dict[str, Any]] = []

    for item in diff:
        path = item["path"]
        expected = item["expected"]
        restore = item["restore"]

        exists, current_val = _get_nested(current_doc, path)
        base_exists, base_val = _get_nested(base_doc, path)

        if exists and _strict_eq(current_val, restore):
            applied.append({
                "path": path,
                "previous": _deep_copy(current_val),
                "restored": _deep_copy(restore),
                "base_value": _deep_copy(base_val) if base_exists else None,
                "status": "ALREADY_RESTORED",
            })
            continue

        matches_expected = (exists and _strict_eq(current_val, expected)) or (
            not exists and expected is None
        )
        if not matches_expected:
            raise ValueError(
                f"FIELD_CONFLICT: {path} drifted to {current_val!r} (exists={exists}), "
                f"expected {expected!r} before restoring {restore!r}"
            )

        _set_nested(patched, path, restore)
        applied.append({
            "path": path,
            "previous": _deep_copy(current_val),
            "restored": _deep_copy(restore),
            "base_value": _deep_copy(base_val) if base_exists else None,
            "status": "APPLIED",
        })

    return patched, applied


@dataclass(frozen=True)
class SagaStep:
    name: str
    execute_fn: Callable[[dict[str, Any]], Any]
    compensate_fn: Callable[[dict[str, Any]], Any] | None = None
    compensation_name: str | None = None


_FAILURE_STATUSES = frozenset({"FAILED", "ERROR", "COMPENSATED", "COMPENSATION_FAILED"})


def _extract_failure(step_name: str, result: Any) -> str | None:
    if result is False:
        return f"Step {step_name} returned False."
    if isinstance(result, dict) and (
        result.get("ok") is False
        or result.get("passed") is False
        or bool(result.get("error"))
        or result.get("status") in _FAILURE_STATUSES
    ):
        return str(result.get("error") or result.get("reason") or f"Step {step_name} failed.")
    return None


def run_remediation_saga(
    steps: Sequence[SagaStep],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx = context if context is not None else {}
    step_records: list[dict[str, Any]] = []
    completed: list[SagaStep] = []
    failure_error: str | None = None
    failed_step: str | None = None

    for step in steps:
        try:
            result = step.execute_fn(ctx)
        except Exception as exc:  # noqa: BLE001 — Saga must compensate on any step failure
            failure_error = str(exc) or exc.__class__.__name__
            failed_step = step.name
            step_records.append({
                "step": step.name,
                "status": "FAILED",
                "result": None,
                "error": failure_error,
            })
            break

        step_error = _extract_failure(step.name, result)
        if step_error is not None:
            failure_error = step_error
            failed_step = step.name
            step_records.append({
                "step": step.name,
                "status": "FAILED",
                "result": result,
                "error": step_error,
            })
            break

        step_records.append({
            "step": step.name,
            "status": "COMPLETED",
            "result": result,
            "error": None,
        })
        completed.append(step)

    if failure_error is None:
        return {
            "status": "COMPLETED",
            "steps": step_records,
            "compensations": [],
            "error": None,
            "failed_step": None,
        }

    compensation_records: list[dict[str, Any]] = []
    compensation_failed = False

    for step in reversed(completed):
        if step.compensate_fn is None:
            continue
        comp_name = step.compensation_name or f"compensate_{step.name}"
        try:
            comp_result = step.compensate_fn(ctx)
        except Exception as exc:  # noqa: BLE001 — Saga must compensate on any step failure
            compensation_failed = True
            compensation_records.append({
                "step": step.name,
                "compensation": comp_name,
                "status": "FAILED",
                "result": None,
                "error": str(exc) or exc.__class__.__name__,
            })
            continue

        comp_error = _extract_failure(comp_name, comp_result)
        if comp_error is not None:
            compensation_failed = True
            compensation_records.append({
                "step": step.name,
                "compensation": comp_name,
                "status": "FAILED",
                "result": comp_result,
                "error": comp_error,
            })
        else:
            compensation_records.append({
                "step": step.name,
                "compensation": comp_name,
                "status": "COMPENSATED",
                "result": comp_result,
                "error": None,
            })

    top_error = failure_error
    if compensation_failed:
        comp_summary = "; ".join(
            f"{rec['compensation']}: {rec['error']}"
            for rec in compensation_records
            if rec["status"] == "FAILED"
        )
        top_error = f"{failure_error} | compensation failed: {comp_summary}"

    return {
        "status": "COMPENSATION_FAILED" if compensation_failed else "COMPENSATED",
        "steps": step_records,
        "compensations": compensation_records,
        "error": top_error,
        "failed_step": failed_step,
    }
