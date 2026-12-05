from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_MAX_ATTEMPTS = 3
_SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _validate_sqlite_path(path: Path | str) -> Path:
    raw = os.fspath(path)
    if not raw or "\x00" in raw or "?" in raw or "#" in raw or raw.lower().startswith("file:"):
        raise ValueError(f"Unsafe SQLite database path: {raw!r}")
    candidate = Path(raw)
    if ".." in candidate.parts:
        raise ValueError(f"SQLite database path must not contain '..': {raw!r}")
    resolved = candidate.expanduser().resolve()
    if not _SAFE_DB_NAME_RE.fullmatch(resolved.name):
        raise ValueError(f"Unsafe SQLite database filename: {resolved.name!r}")
    return resolved


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash_payload(payload_json: str) -> str:
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _timestamp(now: float | None) -> float:
    ts = time.time() if now is None else float(now)
    if not math.isfinite(ts):
        raise ValueError("timestamp must be finite")
    return ts


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    return {
        "id": data["id"],
        "incident_id": data["incident_id"],
        "idempotency_key": data["idempotency_key"],
        "payload_hash": data["payload_hash"],
        "payload": json.loads(data["payload_json"]),
        "payload_json": data["payload_json"],
        "status": data["status"],
        "fence_token": data["fence_token"],
        "worker_id": data["worker_id"],
        "attempts": data["attempts"],
        "lease_until": data["lease_until"],
        "receipt": json.loads(data["receipt_json"]) if data["receipt_json"] is not None else None,
        "error": data["error"],
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
    }


def _row_to_receipt(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    return {
        "incident_id": data["incident_id"],
        "idempotency_key": data["idempotency_key"],
        "payload_hash": data["payload_hash"],
        "fence_token": data["fence_token"],
        "receipt": json.loads(data["receipt_json"]),
        "created_at": data["created_at"],
    }


class OutboxStore:
    """Shared SQLite WAL transactional outbox and durable action receipt store."""

    def __init__(self, path: Path | str) -> None:
        self.path = _validate_sqlite_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(5):
            try:
                with self.connection() as connection:
                    connection.execute("PRAGMA journal_mode = WAL")
                    connection.executescript("""
                        CREATE TABLE IF NOT EXISTS outbox_jobs (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            incident_id TEXT NOT NULL,
                            idempotency_key TEXT NOT NULL,
                            payload_hash TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            status TEXT NOT NULL,
                            fence_token INTEGER NOT NULL DEFAULT 0,
                            worker_id TEXT,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            lease_until REAL,
                            receipt_json TEXT,
                            error TEXT,
                            created_at REAL NOT NULL,
                            updated_at REAL NOT NULL,
                            UNIQUE(incident_id, idempotency_key)
                        );
                        CREATE INDEX IF NOT EXISTS idx_outbox_jobs_claimable
                            ON outbox_jobs(status, lease_until, id);
                        CREATE TABLE IF NOT EXISTS action_receipts (
                            incident_id TEXT NOT NULL,
                            idempotency_key TEXT NOT NULL,
                            payload_hash TEXT NOT NULL,
                            fence_token INTEGER NOT NULL,
                            receipt_json TEXT NOT NULL,
                            created_at REAL NOT NULL,
                            PRIMARY KEY(incident_id, idempotency_key)
                        );
                    """)
                break
            except sqlite3.OperationalError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        db_file = _validate_sqlite_path(self.path)
        connection = sqlite3.connect(os.fspath(db_file), timeout=10, isolation_level=None, uri=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 10000")
            connection.execute("PRAGMA synchronous = NORMAL")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def enqueue(
        self,
        incident_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
        now: float | None = None,
    ) -> dict[str, Any]:
        payload_json = _canonical_json(payload)
        payload_hash = _hash_payload(payload_json)
        ts = _timestamp(now)

        with self.connection(write=True) as connection:
            existing = connection.execute(
                "SELECT * FROM outbox_jobs WHERE incident_id = ? AND idempotency_key = ?",
                (incident_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return {**_row_to_job(existing), "replayed": True}

            cursor = connection.execute(
                """
                INSERT INTO outbox_jobs (
                    incident_id,
                    idempotency_key,
                    payload_hash,
                    payload_json,
                    status,
                    fence_token,
                    worker_id,
                    attempts,
                    lease_until,
                    receipt_json,
                    error,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, 'PENDING', 0, NULL, 0, NULL, NULL, NULL, ?, ?)
                """,
                (incident_id, idempotency_key, payload_hash, payload_json, ts, ts),
            )
            inserted = connection.execute(
                "SELECT * FROM outbox_jobs WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            assert inserted is not None
            return {**_row_to_job(inserted), "replayed": False}

    def claim_next(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        now: float | None = None,
        *,
        job_id: int | None = None,
    ) -> dict[str, Any] | None:
        lease = float(lease_seconds)
        if not math.isfinite(lease) or lease < 0:
            raise ValueError("lease_seconds must be finite and non-negative")
        ts = _timestamp(now)
        lease_until = ts + lease
        if not math.isfinite(lease_until):
            raise ValueError("lease_until must be finite")

        with self.connection(write=True) as connection:
            connection.execute(
                """
                UPDATE outbox_jobs
                SET status = 'FAILED',
                    lease_until = NULL,
                    error = 'MAX_ATTEMPTS_EXCEEDED_ON_LEASE_EXPIRY',
                    updated_at = ?
                WHERE status = 'CLAIMED'
                  AND lease_until IS NOT NULL
                  AND lease_until <= ?
                  AND attempts >= ?
                """,
                (ts, ts, _MAX_ATTEMPTS),
            )

            if job_id is not None:
                candidate = connection.execute(
                    """
                    SELECT id FROM outbox_jobs
                    WHERE id = ?
                      AND (
                          status = 'PENDING'
                          OR (
                              status = 'CLAIMED'
                              AND lease_until IS NOT NULL
                              AND lease_until <= ?
                              AND attempts < ?
                          )
                      )
                    LIMIT 1
                    """,
                    (job_id, ts, _MAX_ATTEMPTS),
                ).fetchone()
            else:
                candidate = connection.execute(
                    """
                    SELECT id FROM outbox_jobs
                    WHERE status = 'PENDING'
                       OR (
                           status = 'CLAIMED'
                           AND lease_until IS NOT NULL
                           AND lease_until <= ?
                           AND attempts < ?
                       )
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (ts, _MAX_ATTEMPTS),
                ).fetchone()
            if candidate is None:
                return None

            claimed_job_id = candidate["id"]
            updated = connection.execute(
                """
                UPDATE outbox_jobs
                SET status = 'CLAIMED',
                    fence_token = fence_token + 1,
                    worker_id = ?,
                    attempts = attempts + 1,
                    lease_until = ?,
                    updated_at = ?
                WHERE id = ?
                  AND (
                      status = 'PENDING'
                      OR (
                          status = 'CLAIMED'
                          AND lease_until IS NOT NULL
                          AND lease_until <= ?
                          AND attempts < ?
                      )
                  )
                """,
                (worker_id, lease_until, ts, claimed_job_id, ts, _MAX_ATTEMPTS),
            )
            if updated.rowcount != 1:
                return None

            row = connection.execute(
                "SELECT * FROM outbox_jobs WHERE id = ?",
                (claimed_job_id,),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def complete(
        self,
        job_id: int,
        fence_token: int,
        receipt: dict[str, Any],
        now: float | None = None,
    ) -> bool:
        receipt_json = _canonical_json(receipt)
        ts = _timestamp(now)

        with self.connection(write=True) as connection:
            row = connection.execute(
                """
                SELECT incident_id, idempotency_key, payload_hash, status, fence_token
                FROM outbox_jobs
                WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
            if row is None or row["status"] != "CLAIMED" or row["fence_token"] != fence_token:
                return False

            updated = connection.execute(
                """
                UPDATE outbox_jobs
                SET status = 'COMPLETED',
                    lease_until = NULL,
                    receipt_json = ?,
                    error = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'CLAIMED' AND fence_token = ?
                """,
                (receipt_json, ts, job_id, fence_token),
            )
            if updated.rowcount != 1:
                return False

            connection.execute(
                """
                INSERT INTO action_receipts (
                    incident_id,
                    idempotency_key,
                    payload_hash,
                    fence_token,
                    receipt_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    row["incident_id"],
                    row["idempotency_key"],
                    row["payload_hash"],
                    fence_token,
                    receipt_json,
                    ts,
                ),
            )
            return True

    def fail(
        self,
        job_id: int,
        fence_token: int,
        error: str,
        *,
        retryable: bool = False,
        now: float | None = None,
    ) -> bool:
        ts = _timestamp(now)

        with self.connection(write=True) as connection:
            row = connection.execute(
                "SELECT status, fence_token, attempts FROM outbox_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None or row["status"] != "CLAIMED" or row["fence_token"] != fence_token:
                return False

            next_status = "PENDING" if (retryable and row["attempts"] < _MAX_ATTEMPTS) else "FAILED"
            updated = connection.execute(
                """
                UPDATE outbox_jobs
                SET status = ?,
                    worker_id = CASE WHEN ? = 'PENDING' THEN NULL ELSE worker_id END,
                    lease_until = NULL,
                    error = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'CLAIMED' AND fence_token = ?
                """,
                (next_status, next_status, str(error), ts, job_id, fence_token),
            )
            return updated.rowcount == 1

    def get_receipt(self, incident_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM action_receipts WHERE incident_id = ? AND idempotency_key = ?",
                (incident_id, idempotency_key),
            ).fetchone()
            return _row_to_receipt(row) if row is not None else None

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM outbox_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return _row_to_job(row) if row is not None else None

    def is_fence_active(self, job_id: int, fence_token: int) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT status, fence_token FROM outbox_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return row is not None and row["status"] == "CLAIMED" and row["fence_token"] == fence_token

    def list_jobs(self, incident_id: str | None = None) -> list[dict[str, Any]]:
        with self.connection() as connection:
            if incident_id is not None:
                rows = connection.execute(
                    "SELECT * FROM outbox_jobs WHERE incident_id = ? ORDER BY id ASC",
                    (incident_id,),
                ).fetchall()
            else:
                rows = connection.execute("SELECT * FROM outbox_jobs ORDER BY id ASC").fetchall()
            return [_row_to_job(row) for row in rows]

    def queue_stats(self, now: float | None = None) -> dict[str, Any]:
        ts = _timestamp(now)
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT status, created_at, updated_at, lease_until FROM outbox_jobs"
            ).fetchall()
        counts = {"PENDING": 0, "CLAIMED": 0, "COMPLETED": 0, "FAILED": 0}
        oldest_pending_age = 0.0
        oldest_claimed_age = 0.0
        expired_leases = 0
        for row in rows:
            status = row["status"]
            if status in counts:
                counts[status] += 1
            if status == "PENDING":
                oldest_pending_age = max(oldest_pending_age, max(0.0, ts - float(row["created_at"])))
            elif status == "CLAIMED":
                oldest_claimed_age = max(oldest_claimed_age, max(0.0, ts - float(row["updated_at"])))
                if row["lease_until"] is not None and float(row["lease_until"]) <= ts:
                    expired_leases += 1
        return {
            "pending_count": counts["PENDING"],
            "claimed_count": counts["CLAIMED"],
            "completed_count": counts["COMPLETED"],
            "failed_count": counts["FAILED"],
            "oldest_pending_age_seconds": oldest_pending_age,
            "oldest_claimed_age_seconds": oldest_claimed_age,
            "expired_leases": expired_leases,
        }
