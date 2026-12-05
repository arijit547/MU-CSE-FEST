from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from typing import Any

_PROM_LABEL_CTRL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f\u2028\u2029]")
_MAX_STAGE_SPANS = 5000
_MAX_DEPENDENCY_LATENCIES = 1000


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


_DEFAULT_BURN_TIERS: tuple[dict[str, Any], ...] = (
    {
        "name": "Tier 1",
        "notification": "page",
        "threshold": 14.4,
        "long": {"name": "1h", "seconds": 3600},
        "short": {"name": "5m", "seconds": 300},
    },
    {
        "name": "Tier 2",
        "notification": "page",
        "threshold": 6.0,
        "long": {"name": "6h", "seconds": 21600},
        "short": {"name": "30m", "seconds": 1800},
    },
    {
        "name": "Tier 3",
        "notification": "ticket",
        "threshold": 3.0,
        "long": {"name": "24h", "seconds": 86400},
        "short": {"name": "2h", "seconds": 7200},
    },
    {
        "name": "Tier 4",
        "notification": "ticket",
        "threshold": 1.0,
        "long": {"name": "72h", "seconds": 259200},
        "short": {"name": "6h", "seconds": 21600},
    },
)


def _nearest_rank(sorted_values: list[float], percentile: int) -> float:
    rank = (percentile * len(sorted_values) + 99) // 100
    index = max(0, min(len(sorted_values) - 1, rank - 1))
    return float(sorted_values[index])


def _require_finite_float(value: Any, name: str, *, min_value: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    val = float(value)
    if not isfinite(val):
        raise ValueError(f"{name} must be a finite number")
    if min_value is not None and val < min_value:
        raise ValueError(f"{name} must be >= {min_value:g}")
    return val


def _escape_prom_label(value: str) -> str:
    sanitized = _PROM_LABEL_CTRL_RE.sub("", str(value))
    return sanitized.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class CircuitBreaker:
    """Pure state-machine circuit breaker with explicit caller-supplied timestamps."""

    def __init__(self, failure_threshold: int = 3, recovery_timeout_seconds: float = 30.0) -> None:
        if type(failure_threshold) is not int or failure_threshold < 1:
            raise ValueError("failure_threshold must be an integer >= 1")
        timeout_f = _require_finite_float(
            recovery_timeout_seconds, "recovery_timeout_seconds", min_value=0.0
        )

        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = timeout_f
        self._state: CircuitState = CircuitState.CLOSED
        self._consecutive_failures: int = 0
        self._total_failures: int = 0
        self._total_successes: int = 0
        self._opened_at: float | None = None
        self._last_error: str | None = None

    @property
    def state(self) -> CircuitState:
        return self._state

    def allow_request(self, now: float) -> bool:
        now_f = _require_finite_float(now, "now")
        if self._state is CircuitState.CLOSED:
            return True
        if self._state is CircuitState.HALF_OPEN:
            return True
        if self._opened_at is not None and (now_f - self._opened_at) >= self.recovery_timeout_seconds:
            self._state = CircuitState.HALF_OPEN
            return True
        return False

    def record_success(self) -> None:
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at = None
        self._last_error = None
        self._total_successes += 1

    def record_failure(self, now: float, error: str | None = None) -> None:
        now_f = _require_finite_float(now, "now")
        self._consecutive_failures += 1
        self._total_failures += 1
        if error is not None:
            self._last_error = error
        if self._state is CircuitState.HALF_OPEN or self._consecutive_failures >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = now_f

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now_f: float | None = None
        if now is not None:
            now_f = _require_finite_float(now, "now")
        effective = self._state
        remaining = 0.0
        if self._state is CircuitState.OPEN and self._opened_at is not None and now_f is not None:
            elapsed = now_f - self._opened_at
            if elapsed >= self.recovery_timeout_seconds:
                effective = CircuitState.HALF_OPEN
            else:
                remaining = max(0.0, self.recovery_timeout_seconds - elapsed)
        return {
            "state": str(effective),
            "failure_threshold": self.failure_threshold,
            "recovery_timeout_seconds": self.recovery_timeout_seconds,
            "consecutive_failures": self._consecutive_failures,
            "total_failures": self._total_failures,
            "total_successes": self._total_successes,
            "opened_at": self._opened_at,
            "remaining_recovery_seconds": remaining,
            "last_error": self._last_error,
        }


@dataclass(frozen=True, slots=True)
class _StageSpanRecord:
    stage: str
    duration_ms: float
    ok: bool
    attributes: dict[str, Any]
    timestamp_epoch: float | None


@dataclass(slots=True)
class _DependencyState:
    calls: int = 0
    errors: int = 0
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=_MAX_DEPENDENCY_LATENCIES))
    last_ok: bool = True
    last_degraded: bool = False
    last_call_epoch: float | None = None


class PlatformTelemetryMonitor:
    """Self-observability monitor for CHA-BAGAN platform SLOs, §14B alerts, and Prometheus export."""

    def __init__(
        self,
        *,
        breakers: dict[str, CircuitBreaker] | None = None,
        failure_threshold: int = 3,
        recovery_timeout_seconds: float = 30.0,
        default_objective: float = 0.99,
        max_silence_seconds: float = 120.0,
        max_scrape_age_seconds: float = 90.0,
    ) -> None:
        if type(failure_threshold) is not int or failure_threshold < 1:
            raise ValueError("failure_threshold must be an integer >= 1")
        recovery_f = _require_finite_float(
            recovery_timeout_seconds, "recovery_timeout_seconds", min_value=0.0
        )
        objective_f = _require_finite_float(default_objective, "default_objective")
        if objective_f <= 0.0 or objective_f >= 1.0:
            raise ValueError("default_objective must be between 0 and 1")
        silence_f = _require_finite_float(max_silence_seconds, "max_silence_seconds", min_value=0.0)
        scrape_f = _require_finite_float(
            max_scrape_age_seconds, "max_scrape_age_seconds", min_value=0.0
        )

        self._failure_threshold = failure_threshold
        self._recovery_timeout_seconds = recovery_f
        self._default_objective = objective_f
        self._default_max_silence_seconds = silence_f
        self._default_max_scrape_age_seconds = scrape_f
        self._last_collector_outage_seconds: float = 0.0
        self._last_evaluated_objective: float = objective_f
        self._last_evaluated_max_silence: float = silence_f

        self._breakers: dict[str, CircuitBreaker] = dict(breakers) if breakers else {}
        self._spans: deque[_StageSpanRecord] = deque(maxlen=_MAX_STAGE_SPANS)
        self._total_requests: int = 0
        self._total_errors: int = 0
        self._stage_totals: dict[str, int] = defaultdict(int)
        self._stage_errors: dict[str, int] = defaultdict(int)
        self._dependencies: dict[str, _DependencyState] = {}
        self._last_heartbeat: float | None = None
        self._last_scrape: float | None = None
        self._earliest_span_epoch: float | None = None
        self._min_burn_samples: int = 5
        self._controller_reverts: list[dict[str, Any]] = []
        self._last_queue_stats: dict[str, Any] | None = None

    def register_breaker(self, name: str, breaker: CircuitBreaker) -> None:
        self._breakers[name] = breaker

    def record_stage_span(
        self,
        stage: str,
        duration_ms: float,
        ok: bool,
        attributes: dict[str, Any] | None = None,
        *,
        timestamp_epoch: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(stage, str) or not stage:
            raise ValueError("stage must be a non-empty string")
        duration = _require_finite_float(duration_ms, "duration_ms", min_value=0.0)
        if timestamp_epoch is not None:
            ts: float | None = _require_finite_float(timestamp_epoch, "timestamp_epoch")
        else:
            ts = self._last_heartbeat
        attrs = dict(attributes) if attributes else {}
        ok_bool = bool(ok)
        record = _StageSpanRecord(
            stage=stage, duration_ms=duration, ok=ok_bool, attributes=attrs, timestamp_epoch=ts
        )
        self._spans.append(record)
        if ts is not None:
            self._earliest_span_epoch = ts if self._earliest_span_epoch is None else min(self._earliest_span_epoch, ts)
        self._total_requests += 1
        self._stage_totals[stage] += 1
        if not ok_bool:
            self._total_errors += 1
            self._stage_errors[stage] += 1
        return {
            "stage": record.stage,
            "duration_ms": record.duration_ms,
            "ok": record.ok,
            "attributes": record.attributes,
            "timestamp_epoch": record.timestamp_epoch,
        }

    def record_dependency_call(
        self,
        name: str,
        duration_ms: float,
        ok: bool,
        degraded: bool = False,
        *,
        timestamp_epoch: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise ValueError("dependency name must be a non-empty string")
        duration = _require_finite_float(duration_ms, "duration_ms", min_value=0.0)

        if timestamp_epoch is not None:
            ts = _require_finite_float(timestamp_epoch, "timestamp_epoch")
        elif self._last_heartbeat is not None and isfinite(self._last_heartbeat):
            ts = self._last_heartbeat
        else:
            raise ValueError("timestamp_epoch must be a finite number when no heartbeat has been recorded")

        dep = self._dependencies.setdefault(name, _DependencyState())
        dep.calls += 1
        if not ok:
            dep.errors += 1
        dep.latencies_ms.append(duration)
        dep.last_ok = bool(ok)
        dep.last_degraded = bool(degraded)
        dep.last_call_epoch = ts

        breaker = self._breakers.get(name)
        if breaker is None:
            breaker = CircuitBreaker(
                failure_threshold=self._failure_threshold,
                recovery_timeout_seconds=self._recovery_timeout_seconds,
            )
            self._breakers[name] = breaker
        if ok:
            breaker.record_success()
        else:
            breaker.record_failure(ts, error=f"dependency {name} call failed")

        return {
            "name": name,
            "duration_ms": duration,
            "ok": bool(ok),
            "degraded": bool(degraded),
            "breaker_state": str(breaker.state),
        }

    def record_heartbeat(self, timestamp_epoch: float) -> float:
        ts = _require_finite_float(timestamp_epoch, "timestamp_epoch")
        self._last_heartbeat = ts if self._last_heartbeat is None else max(self._last_heartbeat, ts)
        return self._last_heartbeat

    def record_scrape(self, timestamp_epoch: float) -> float:
        ts = _require_finite_float(timestamp_epoch, "timestamp_epoch")
        self._last_scrape = ts if self._last_scrape is None else max(self._last_scrape, ts)
        return self._last_scrape

    def record_controller_revert(
        self,
        target: str,
        reason: str,
        *,
        timestamp_epoch: float,
    ) -> dict[str, Any]:
        ts = _require_finite_float(timestamp_epoch, "timestamp_epoch")
        entry = {"target": str(target), "reason": str(reason), "timestamp_epoch": ts}
        self._controller_reverts.append(entry)
        return entry

    def clear_controller_reverts(self) -> None:
        self._controller_reverts.clear()

    def _window_spans(self, now_epoch: float, window_seconds: int) -> list[_StageSpanRecord]:
        matched: list[_StageSpanRecord] = []
        for span in self._spans:
            if span.timestamp_epoch is None or not isfinite(span.timestamp_epoch):
                continue
            age = now_epoch - span.timestamp_epoch
            if 0.0 <= age <= window_seconds:
                matched.append(span)
        return matched

    def _evaluate_burn_window(
        self, now_epoch: float, window: dict[str, Any], allowed_error: float
    ) -> dict[str, Any]:
        seconds = int(window["seconds"])
        spans = self._window_spans(now_epoch, seconds)
        count = len(spans)
        errors = sum(1 for span in spans if not span.ok)
        horizon = (
            max(0.0, now_epoch - self._earliest_span_epoch)
            if self._earliest_span_epoch is not None
            else 0.0
        )
        if count == 0:
            status = "NO_DATA"
            rate: float | None = None
        elif count < self._min_burn_samples:
            status = "INSUFFICIENT_SAMPLES"
            rate = None
        elif seconds > 300 and horizon < seconds:
            status = "COVERAGE_UNAVAILABLE"
            rate = None
        else:
            status = "AVAILABLE"
            rate = errors / count / allowed_error
        return {
            "name": window["name"],
            "seconds": seconds,
            "count": count,
            "errors": errors,
            "error_rate": (errors / count) if count > 0 else 0.0,
            "rate": rate,
            "status": status,
        }

    def evaluate_platform_slo(
        self,
        now_epoch: float,
        *,
        objective: float | None = None,
        max_silence_seconds: float | None = None,
        collector_outage_seconds: float | None = None,
        scrape_age_seconds: float | None = None,
        max_scrape_age_seconds: float | None = None,
        queue_stats: dict[str, Any] | None = None,
        max_queue_age_seconds: float = 60.0,
    ) -> dict[str, Any]:
        now_f = _require_finite_float(now_epoch, "now_epoch")
        eff_objective = (
            self._default_objective
            if objective is None
            else _require_finite_float(objective, "objective")
        )
        if not 0 < eff_objective < 1:
            raise ValueError("objective must be between 0 and 1")
        eff_max_silence = (
            self._default_max_silence_seconds
            if max_silence_seconds is None
            else _require_finite_float(max_silence_seconds, "max_silence_seconds", min_value=0.0)
        )
        eff_collector_outage = (
            self._last_collector_outage_seconds
            if collector_outage_seconds is None
            else _require_finite_float(
                collector_outage_seconds, "collector_outage_seconds", min_value=0.0
            )
        )
        eff_scrape_age_arg = (
            None
            if scrape_age_seconds is None
            else _require_finite_float(scrape_age_seconds, "scrape_age_seconds", min_value=0.0)
        )
        scrape_limit = (
            self._default_max_scrape_age_seconds
            if max_scrape_age_seconds is None
            else _require_finite_float(
                max_scrape_age_seconds, "max_scrape_age_seconds", min_value=0.0
            )
        )

        self._last_collector_outage_seconds = eff_collector_outage
        self._last_evaluated_objective = eff_objective
        self._last_evaluated_max_silence = eff_max_silence

        allowed_error = 1.0 - eff_objective

        # Stage metrics (overall & per-stage) — cumulative totals remain exact across ring-buffer rollovers
        stage_latencies: dict[str, list[float]] = defaultdict(list)
        all_latencies: list[float] = []

        for span in self._spans:
            stage_latencies[span.stage].append(span.duration_ms)
            all_latencies.append(span.duration_ms)

        total_requests = self._total_requests
        total_errors = self._total_errors
        error_rate = (total_errors / total_requests) if total_requests > 0 else 0.0
        availability = (1.0 - error_rate) if total_requests > 0 else 1.0
        p99_overall = _nearest_rank(sorted(all_latencies), 99) if all_latencies else 0.0

        stages: dict[str, dict[str, Any]] = {}
        for stage in sorted(self._stage_totals):
            count = self._stage_totals[stage]
            errs = self._stage_errors[stage]
            latencies = stage_latencies.get(stage)
            stages[stage] = {
                "requests": count,
                "errors": errs,
                "error_rate": errs / count if count else 0.0,
                "p99_latency_ms": _nearest_rank(sorted(latencies), 99) if latencies else 0.0,
            }

        # 4 visible multi-window burn tiers (Tier 1..4)
        burn_tiers: list[dict[str, Any]] = []
        for tier in _DEFAULT_BURN_TIERS:
            long_eval = self._evaluate_burn_window(now_f, tier["long"], allowed_error)
            short_eval = self._evaluate_burn_window(now_f, tier["short"], allowed_error)
            threshold = float(tier["threshold"])
            fired = (
                long_eval["status"] == "AVAILABLE"
                and short_eval["status"] == "AVAILABLE"
                and long_eval["rate"] is not None
                and short_eval["rate"] is not None
                and long_eval["rate"] >= threshold
                and short_eval["rate"] >= threshold
            )
            burn_tiers.append(
                {
                    "name": tier["name"],
                    "notification": tier["notification"],
                    "threshold": threshold,
                    "long": long_eval,
                    "short": short_eval,
                    "fired": fired,
                    "logic": "AND",
                }
            )

        # Degraded mode & reasons
        degraded_reasons: list[str] = []
        if eff_collector_outage > 0:
            degraded_reasons.append(f"collector_outage:{eff_collector_outage:g}s")

        effective_scrape_age: float | None = eff_scrape_age_arg
        if effective_scrape_age is None and self._last_scrape is not None:
            effective_scrape_age = max(0.0, now_f - self._last_scrape)
        if effective_scrape_age is not None and effective_scrape_age > scrape_limit:
            degraded_reasons.append(
                f"telemetry_scrape_stale:{effective_scrape_age:.1f}s>{scrape_limit:.1f}s"
            )

        breaker_snapshots: dict[str, dict[str, Any]] = {}
        degraded_breaker_names: set[str] = set()
        for name in sorted(self._breakers):
            breaker = self._breakers[name]
            snap = breaker.snapshot(now_f)
            breaker_snapshots[name] = snap
            if snap["state"] != str(CircuitState.CLOSED):
                degraded_breaker_names.add(name)
                if snap["state"] == str(CircuitState.OPEN):
                    degraded_reasons.append(f"circuit_breaker_open:{name}")
                else:
                    degraded_reasons.append(f"circuit_breaker_half_open:{name}")

        dependency_summary: dict[str, dict[str, Any]] = {}
        for name in sorted(self._dependencies):
            dep = self._dependencies[name]
            dep_p99 = _nearest_rank(sorted(dep.latencies_ms), 99) if dep.latencies_ms else 0.0
            dependency_summary[name] = {
                "calls": dep.calls,
                "errors": dep.errors,
                "p99_latency_ms": dep_p99,
                "last_ok": dep.last_ok,
                "last_degraded": dep.last_degraded,
                "last_call_epoch": dep.last_call_epoch,
            }
            if dep.last_degraded:
                degraded_reasons.append(f"dependency_degraded:{name}")
            elif not dep.last_ok and name not in degraded_breaker_names:
                degraded_reasons.append(f"dependency_failed:{name}")

        degraded_mode = bool(degraded_reasons)

        # Alert 1: platform_telemetry_stale_or_degraded
        alert_stale_or_degraded = {
            "firing": degraded_mode,
            "severity": "page",
            "reason": (
                "Platform telemetry is stale or degraded: " + "; ".join(degraded_reasons)
                if degraded_mode
                else "All telemetry collectors, scrapes, and backend dependencies are healthy."
            ),
        }

        # Alert 2: platform_slo_burn_high
        firing_tiers = [tier["name"] for tier in burn_tiers if tier["fired"]]
        alert_burn_high = {
            "firing": bool(firing_tiers),
            "severity": "page" if any(t["fired"] and t["notification"] == "page" for t in burn_tiers) else "ticket",
            "reason": (
                f"Platform SLO burn threshold exceeded on {', '.join(firing_tiers)} "
                f"(objective={eff_objective:.4g}, error_rate={error_rate:.4f})."
                if firing_tiers
                else f"Platform SLO burn within objective ({eff_objective:.4g}); no burn tiers firing."
            ),
        }

        # Alert 3: platform_dead_man_switch
        if self._last_heartbeat is None:
            heartbeat_age: float | None = None
            dead_man_firing = True
            dead_man_reason = "No platform evaluation heartbeat has been recorded."
        else:
            heartbeat_age = max(0.0, now_f - self._last_heartbeat)
            dead_man_firing = (now_f - self._last_heartbeat) > eff_max_silence
            dead_man_reason = (
                f"Evaluation heartbeat silent for {heartbeat_age:.1f}s (threshold {eff_max_silence:.1f}s)."
                if dead_man_firing
                else f"Evaluation heartbeat fresh ({heartbeat_age:.1f}s <= {eff_max_silence:.1f}s)."
            )
        alert_dead_man = {
            "firing": dead_man_firing,
            "severity": "page",
            "reason": dead_man_reason,
        }

        # §14B Alert (2): worker stall or action queue age exceeds threshold
        eff_queue = queue_stats if queue_stats is not None else self._last_queue_stats
        if queue_stats is not None:
            self._last_queue_stats = dict(queue_stats)
        oldest_pending = float((eff_queue or {}).get("oldest_pending_age_seconds", 0.0))
        expired_leases = int((eff_queue or {}).get("expired_leases", 0))
        pending_count = int((eff_queue or {}).get("pending_count", 0))
        worker_stalled = oldest_pending > max_queue_age_seconds or expired_leases > 0
        alert_worker_stall = {
            "firing": worker_stalled,
            "severity": "page",
            "reason": (
                f"Outbox worker stalled or queue aged (pending={pending_count}, "
                f"oldest_pending_age={oldest_pending:.1f}s, expired_leases={expired_leases})."
                if worker_stalled
                else f"Outbox queue healthy (pending={pending_count}, oldest_pending_age={oldest_pending:.1f}s)."
            ),
        }

        # §14B Alert (3): self-healing controller reverted a platform action
        revert_firing = bool(self._controller_reverts)
        latest_revert = self._controller_reverts[-1] if revert_firing else None
        alert_controller_revert = {
            "firing": revert_firing,
            "severity": "page",
            "reason": (
                f"Controller reverted platform action on {latest_revert['target']}: {latest_revert['reason']}"
                if latest_revert is not None
                else "No self-healing controller reverts detected."
            ),
        }

        return {
            "now_epoch": now_f,
            "objective": eff_objective,
            "total_requests": total_requests,
            "total_errors": total_errors,
            "error_rate": error_rate,
            "availability": availability,
            "p99_stage_latency_ms": p99_overall,
            "stages": stages,
            "burn_tiers": burn_tiers,
            "degraded_mode": degraded_mode,
            "degraded_reasons": degraded_reasons,
            "collector_outage_seconds": eff_collector_outage,
            "scrape_age_seconds": effective_scrape_age,
            "heartbeat_age_seconds": heartbeat_age,
            "breakers": breaker_snapshots,
            "dependencies": dependency_summary,
            "outbox_queue": eff_queue,
            "alerts": {
                "platform_telemetry_stale_or_degraded": alert_stale_or_degraded,
                "platform_slo_burn_high": alert_burn_high,
                "platform_dead_man_switch": alert_dead_man,
                "worker_stalled_or_queue_aged": alert_worker_stall,
                "controller_reverted_action": alert_controller_revert,
            },
        }

    def render_prometheus_metrics(
        self,
        now_epoch: float,
        *,
        objective: float | None = None,
        max_silence_seconds: float | None = None,
        collector_outage_seconds: float | None = None,
        queue_stats: dict[str, Any] | None = None,
    ) -> str:
        report = self.evaluate_platform_slo(
            now_epoch,
            objective=self._last_evaluated_objective if objective is None else objective,
            max_silence_seconds=self._last_evaluated_max_silence if max_silence_seconds is None else max_silence_seconds,
            collector_outage_seconds=(
                self._last_collector_outage_seconds if collector_outage_seconds is None else collector_outage_seconds
            ),
            queue_stats=queue_stats,
        )
        lines: list[str] = [
            "# HELP cha_bagan_stage_requests_total Total CHA-BAGAN pipeline stage executions.",
            "# TYPE cha_bagan_stage_requests_total counter",
        ]
        for stage, stats in report["stages"].items():
            escaped = _escape_prom_label(stage)
            lines.append(f'cha_bagan_stage_requests_total{{stage="{escaped}"}} {stats["requests"]}')

        lines.extend(
            [
                "# HELP cha_bagan_stage_errors_total Total CHA-BAGAN pipeline stage errors.",
                "# TYPE cha_bagan_stage_errors_total counter",
            ]
        )
        for stage, stats in report["stages"].items():
            escaped = _escape_prom_label(stage)
            lines.append(f'cha_bagan_stage_errors_total{{stage="{escaped}"}} {stats["errors"]}')

        lines.extend(
            [
                "# HELP cha_bagan_stage_latency_p99_milliseconds Stage p99 execution latency in milliseconds.",
                "# TYPE cha_bagan_stage_latency_p99_milliseconds gauge",
            ]
        )
        for stage, stats in report["stages"].items():
            escaped = _escape_prom_label(stage)
            lines.append(f'cha_bagan_stage_latency_p99_milliseconds{{stage="{escaped}"}} {stats["p99_latency_ms"]:.3f}')

        degraded_value = 1 if report["degraded_mode"] else 0
        lines.extend(
            [
                "# HELP cha_bagan_degraded_mode Whether the platform is operating in degraded telemetry mode (1=yes, 0=no).",
                "# TYPE cha_bagan_degraded_mode gauge",
                f"cha_bagan_degraded_mode {degraded_value}",
                "# HELP cha_bagan_alert_firing Whether a platform §14B self-observability alert is firing (1=firing, 0=clear).",
                "# TYPE cha_bagan_alert_firing gauge",
            ]
        )
        for alert_name in (
            "platform_telemetry_stale_or_degraded",
            "platform_slo_burn_high",
            "platform_dead_man_switch",
            "worker_stalled_or_queue_aged",
            "controller_reverted_action",
        ):
            firing_val = 1 if report["alerts"][alert_name]["firing"] else 0
            lines.append(f'cha_bagan_alert_firing{{alert="{alert_name}"}} {firing_val}')

        hb_age = report["heartbeat_age_seconds"]
        hb_str = "+Inf" if hb_age is None else f"{hb_age:.3f}"
        lines.extend(
            [
                "# HELP cha_bagan_dead_man_heartbeat_age_seconds Seconds since the last platform evaluation heartbeat.",
                "# TYPE cha_bagan_dead_man_heartbeat_age_seconds gauge",
                f"cha_bagan_dead_man_heartbeat_age_seconds {hb_str}",
            ]
        )
        return "\n".join(lines) + "\n"
