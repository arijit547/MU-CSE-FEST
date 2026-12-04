from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)

_BLOCKED_PRE_CHECK_STATUSES = frozenset({"BLOCKED", "FAILED"})
_FAILED_RECEIPT_STATUSES = frozenset({"FAILED", "COMPENSATED", "COMPENSATION_FAILED"})


class OutboxPort(Protocol):
    """Minimal persistence port required by OutboxWorker (hexagonal boundary)."""

    def claim_next(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        now: float | None = None,
    ) -> dict[str, Any] | None: ...

    def complete(
        self,
        job_id: int,
        fence_token: int,
        receipt: dict[str, Any],
        now: float | None = None,
    ) -> bool: ...

    def fail(
        self,
        job_id: int,
        fence_token: int,
        error: str,
        *,
        retryable: bool = False,
        now: float | None = None,
    ) -> bool: ...


def _evaluate_pre_check(outcome: Any) -> tuple[bool, str | None]:
    """Normalize pre-check outcomes into (allowed, block_reason), failing closed on ambiguous dicts."""
    if outcome is None or outcome is True:
        return True, None
    if outcome is False:
        return False, "PRE_CHECK_BLOCKED"
    if isinstance(outcome, tuple) and len(outcome) == 2 and isinstance(outcome[0], bool):
        allowed, reason = outcome
        return allowed, None if allowed else str(reason or "PRE_CHECK_BLOCKED")
    if isinstance(outcome, dict):
        reason = (
            outcome.get("reason")
            or outcome.get("guard")
            or outcome.get("error")
            or outcome.get("message")
        )
        if outcome.get("blocked"):
            return False, str(reason or "PRE_CHECK_BLOCKED")
        status = outcome.get("status")
        if isinstance(status, str) and status.upper() in _BLOCKED_PRE_CHECK_STATUSES:
            return False, str(reason or status.upper())
        if outcome.get("error"):
            return False, str(reason or "PRE_CHECK_BLOCKED")
        if "allowed" in outcome:
            allowed = bool(outcome["allowed"])
        elif "ok" in outcome:
            allowed = bool(outcome["ok"])
        else:
            return False, str(reason or "PRE_CHECK_UNRECOGNIZED_OUTCOME")
        if allowed:
            return True, None
        return False, str(reason or "PRE_CHECK_BLOCKED")
    if isinstance(outcome, str):
        return (False, outcome) if outcome else (True, None)
    return bool(outcome), None if outcome else "PRE_CHECK_BLOCKED"


def _receipt_error(receipt: Any) -> str | None:
    """Return an error description if receipt is invalid or signals failure, otherwise None."""
    if not isinstance(receipt, dict):
        return f"INVALID_RECEIPT_TYPE: expected dict, got {type(receipt).__name__}"
    if receipt.get("error"):
        err = receipt["error"]
        message = receipt.get("message")
        if message and str(message) != str(err):
            return f"{err}: {message}"
        return str(err)
    if receipt.get("ok") is False:
        reason = receipt.get("reason") or receipt.get("message") or "EXECUTOR_REPORTED_FAILURE"
        return str(reason)
    status = receipt.get("status")
    if isinstance(status, str) and status.upper() in _FAILED_RECEIPT_STATUSES:
        reason = receipt.get("reason") or receipt.get("message") or status.upper()
        return str(reason)
    return None


class OutboxWorker:
    """Fenced outbox worker with pre-execution safety re-checks and crash reconciliation."""

    def __init__(
        self,
        outbox: OutboxPort,
        executor: Callable[..., dict[str, Any]],
        *,
        pre_check: Callable[[dict[str, Any]], Any] | None = None,
        reconcile_target: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        worker_id: str = "worker-1",
        lease_seconds: float = 30.0,
    ) -> None:
        self.outbox = outbox
        self.executor = executor
        self.pre_check = pre_check
        self.reconcile_target = reconcile_target
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds

    @staticmethod
    def _resolve_now(now: float | None, claim_ts: float) -> float:
        return claim_ts if now is not None else time.time()

    def _record_failure(
        self,
        base: dict[str, Any],
        error_msg: str,
        *,
        retryable: bool,
        now: float | None,
        claim_ts: float,
        status: str = "FAILED",
        reason_field: str = "error",
        log_context: str = "failing job",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_id = base["job_id"]
        fence_token = base["fence_token"]
        updated = self.outbox.fail(
            job_id,
            fence_token,
            error_msg,
            retryable=retryable,
            now=self._resolve_now(now, claim_ts),
        )
        if not updated:
            logger.warning(
                "Stale fence rejected while %s for job=%s fence=%s",
                log_context,
                job_id,
                fence_token,
            )
            stale: dict[str, Any] = {**base, "status": "STALE_FENCE_REJECTED"}
            if reason_field == "error":
                stale["error"] = error_msg
            if extra:
                stale.update(extra)
            return stale

        result: dict[str, Any] = {**base, "status": status, reason_field: error_msg}
        if status == "FAILED":
            result["retryable"] = retryable
        if extra:
            result.update(extra)
        return result

    def process_once(self, now: float | None = None) -> dict[str, Any] | None:
        claim_ts = time.time() if now is None else float(now)
        job = self.outbox.claim_next(self.worker_id, self.lease_seconds, now=claim_ts)
        if job is None:
            return None

        job_id = job["id"]
        fence_token = job["fence_token"]
        base = {
            "job_id": job_id,
            "incident_id": job["incident_id"],
            "idempotency_key": job["idempotency_key"],
            "fence_token": fence_token,
            "worker_id": self.worker_id,
        }

        if self.pre_check is not None:
            try:
                pre_outcome = self.pre_check(job)
            except Exception as exc:
                error_msg = f"PRE_CHECK_ERROR: {str(exc) or exc.__class__.__name__}"
                logger.exception(
                    "Pre-check raised unexpected error for job=%s fence=%s",
                    job_id,
                    fence_token,
                )
                return self._record_failure(
                    base,
                    error_msg,
                    retryable=False,
                    now=now,
                    claim_ts=claim_ts,
                    log_context="recording pre-check error",
                )

            allowed, reason = _evaluate_pre_check(pre_outcome)
            if not allowed:
                block_reason = reason or "PRE_CHECK_BLOCKED"
                outcome = self._record_failure(
                    base,
                    block_reason,
                    retryable=False,
                    now=now,
                    claim_ts=claim_ts,
                    status="BLOCKED",
                    reason_field="reason",
                    log_context="recording pre-check block",
                )
                if outcome["status"] == "BLOCKED":
                    logger.info(
                        "Pre-check blocked job=%s fence=%s reason=%s",
                        job_id,
                        fence_token,
                        block_reason,
                    )
                return outcome

        if job["attempts"] > 1 and self.reconcile_target is not None:
            try:
                existing_receipt = self.reconcile_target(job)
            except Exception as exc:
                error_msg = f"RECONCILE_ERROR: {str(exc) or exc.__class__.__name__}"
                logger.exception(
                    "Reconcile target raised unexpected error for job=%s fence=%s",
                    job_id,
                    fence_token,
                )
                return self._record_failure(
                    base,
                    error_msg,
                    retryable=True,
                    now=now,
                    claim_ts=claim_ts,
                    log_context="recording reconcile error",
                )

            if existing_receipt is not None:
                receipt_err = _receipt_error(existing_receipt)
                if receipt_err is not None:
                    logger.error(
                        "Reconcile target returned invalid or error receipt for job=%s fence=%s: %s",
                        job_id,
                        fence_token,
                        receipt_err,
                    )
                    return self._record_failure(
                        base,
                        receipt_err,
                        retryable=False,
                        now=now,
                        claim_ts=claim_ts,
                        log_context="recording invalid reconciled receipt",
                        extra={"reconciled": True},
                    )

                completed = self.outbox.complete(
                    job_id,
                    fence_token,
                    existing_receipt,
                    now=self._resolve_now(now, claim_ts),
                )
                if not completed:
                    logger.warning(
                        "Stale fence rejected during crash reconciliation for job=%s fence=%s",
                        job_id,
                        fence_token,
                    )
                    return {**base, "status": "STALE_FENCE_REJECTED", "reconciled": True}
                logger.info(
                    "Reconciled already-applied target action for job=%s fence=%s",
                    job_id,
                    fence_token,
                )
                return {
                    **base,
                    "status": "RECONCILED",
                    "reconciled": True,
                    "receipt": existing_receipt,
                }

        try:
            receipt = self.executor(job, fence_token=fence_token)
        except Exception as exc:
            error_msg = str(exc) or exc.__class__.__name__
            retryable = bool(getattr(exc, "retryable", False))
            logger.exception(
                "Executor raised exception for job=%s fence=%s retryable=%s",
                job_id,
                fence_token,
                retryable,
            )
            return self._record_failure(
                base,
                error_msg,
                retryable=retryable,
                now=now,
                claim_ts=claim_ts,
                log_context="failing job",
            )

        receipt_err = _receipt_error(receipt)
        if receipt_err is not None:
            logger.error(
                "Executor returned invalid or error receipt for job=%s fence=%s: %s",
                job_id,
                fence_token,
                receipt_err,
            )
            return self._record_failure(
                base,
                receipt_err,
                retryable=False,
                now=now,
                claim_ts=claim_ts,
                log_context="recording executor error receipt",
            )

        completed = self.outbox.complete(
            job_id,
            fence_token,
            receipt,
            now=self._resolve_now(now, claim_ts),
        )
        if not completed:
            logger.warning(
                "Stale fence rejected on complete for job=%s fence=%s",
                job_id,
                fence_token,
            )
            return {**base, "status": "STALE_FENCE_REJECTED", "receipt": receipt}

        return {
            **base,
            "status": "COMPLETED",
            "reconciled": False,
            "receipt": receipt,
        }

    def run_loop(
        self,
        *,
        poll_interval: float = 0.5,
        max_iterations: int | None = None,
    ) -> int:
        processed = 0
        iterations = 0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            try:
                result = self.process_once()
            except Exception:
                logger.exception("Outbox worker iteration failed; retrying after poll interval")
                time.sleep(poll_interval)
                continue
            if result is not None:
                processed += 1
            else:
                time.sleep(poll_interval)
        return processed
