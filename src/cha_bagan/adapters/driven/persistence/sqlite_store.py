import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from cha_bagan.domain.services.lifecycle import NotFoundError


class SQLiteAuditStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(5):
            try:
                with self.connection() as connection:
                    connection.execute("PRAGMA journal_mode = WAL")
                    connection.executescript("""
                        CREATE TABLE IF NOT EXISTS incidents_view (
                            id TEXT PRIMARY KEY,
                            snapshot TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS incident_events (
                            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                            incident_id TEXT NOT NULL REFERENCES incidents_view(id) ON DELETE CASCADE,
                            payload TEXT NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS incident_event_stream ON incident_events(incident_id, sequence);
                        CREATE TABLE IF NOT EXISTS operator_corrections (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            incident_id TEXT NOT NULL,
                            payload TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS control_state (
                            key TEXT PRIMARY KEY,
                            value TEXT NOT NULL
                        );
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
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout = 10000")
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _load(self, connection: sqlite3.Connection, incident_id: str) -> dict:
        row = connection.execute("SELECT snapshot FROM incidents_view WHERE id = ?", (incident_id,)).fetchone()
        if row is None:
            raise NotFoundError(incident_id)
        return json.loads(row[0])

    def _append(self, connection: sqlite3.Connection, incident_id: str, events: list[dict]) -> None:
        connection.executemany("INSERT INTO incident_events (incident_id, payload) VALUES (?, ?)",
                               [(incident_id, json.dumps(event, allow_nan=False)) for event in events])

    def create(self, incident: dict, events: list[dict]) -> dict:
        incident_id = incident["incident_id"]
        with self.connection(write=True) as connection:
            change = connection.execute("INSERT OR IGNORE INTO incidents_view VALUES (?, ?)",
                                        (incident_id, json.dumps(incident, allow_nan=False)))
            if change.rowcount:
                self._append(connection, incident_id, events)
                return incident
            return self._load(connection, incident_id)

    def mutate(self, incident_id: str, update: Callable[[dict, list[dict]], dict]) -> dict:
        # Target state, audit events, and any transactional outbox job commit in one atomic transaction.
        with self.connection(write=True) as connection:
            incident = self._load(connection, incident_id)
            events: list[dict] = []
            result = update(incident, events)
            pending_job = incident.pop("_pending_outbox_job", None)
            if pending_job is not None:
                payload_json = json.dumps(
                    pending_job["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False,
                )
                payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
                now_ts = time.time()
                existing = connection.execute(
                    "SELECT id, payload_hash FROM outbox_jobs WHERE incident_id = ? AND idempotency_key = ?",
                    (pending_job["incident_id"], pending_job["idempotency_key"]),
                ).fetchone()
                if existing is not None:
                    if existing[1] != payload_hash:
                        raise ValueError("IDEMPOTENCY_CONFLICT")
                    job_id = int(existing[0])
                else:
                    cursor = connection.execute(
                        """
                        INSERT INTO outbox_jobs (
                            incident_id, idempotency_key, payload_hash, payload_json,
                            status, fence_token, worker_id, attempts, lease_until,
                            receipt_json, error, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'PENDING', 0, NULL, 0, NULL, NULL, NULL, ?, ?)
                        """,
                        (
                            pending_job["incident_id"], pending_job["idempotency_key"],
                            payload_hash, payload_json, now_ts, now_ts,
                        ),
                    )
                    job_id = int(cursor.lastrowid)
                if isinstance(result, dict):
                    result["outbox_job_id"] = job_id
                receipt_entry = incident.get("_receipts", {}).get(pending_job["idempotency_key"])
                if isinstance(receipt_entry, dict) and isinstance(receipt_entry.get("outcome"), dict):
                    receipt_entry["outcome"]["outbox_job_id"] = job_id
            connection.execute("UPDATE incidents_view SET snapshot = ? WHERE id = ?",
                               (json.dumps(incident, allow_nan=False), incident_id))
            self._append(connection, incident_id, events)
            return result

    def get(self, incident_id: str) -> dict:
        with self.connection() as connection:
            return self._load(connection, incident_id)

    def list(self) -> list[dict]:
        with self.connection() as connection:
            rows = connection.execute("SELECT snapshot FROM incidents_view ORDER BY rowid DESC")
            return [json.loads(row[0]) for row in rows]

    def history(self, incident_id: str) -> list[dict]:
        with self.connection() as connection:
            self._load(connection, incident_id)
            rows = connection.execute("SELECT sequence, payload FROM incident_events WHERE incident_id = ? ORDER BY sequence",
                                      (incident_id,))
            return [{"sequence": sequence, **json.loads(event)} for sequence, event in rows]

    def save_correction(self, correction: dict) -> None:
        with self.connection(write=True) as connection:
            connection.execute(
                "INSERT INTO operator_corrections (incident_id, payload) VALUES (?, ?)",
                (correction["incident_id"], json.dumps(correction, allow_nan=False)),
            )

    def list_corrections(self) -> list[dict]:
        with self.connection() as connection:
            rows = connection.execute("SELECT payload FROM operator_corrections ORDER BY id DESC")
            return [json.loads(row[0]) for row in rows]

    def get_control(self, key: str, default: str | None = None) -> str | None:
        with self.connection() as connection:
            row = connection.execute("SELECT value FROM control_state WHERE key = ?", (key,)).fetchone()
            return row[0] if row is not None else default

    def set_control(self, key: str, value: str) -> None:
        self.set_controls({key: value})

    def get_controls(self) -> dict[str, str]:
        with self.connection() as connection:
            rows = connection.execute("SELECT key, value FROM control_state")
            return {k: v for k, v in rows}

    def set_controls(self, values: dict[str, str]) -> None:
        with self.connection(write=True) as connection:
            connection.executemany(
                "INSERT INTO control_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )

    def ping(self) -> bool:
        try:
            with self.connection() as connection:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('incidents_view', 'incident_events')"
                    )
                }
                return tables == {"incidents_view", "incident_events"}
        except sqlite3.Error:
            return False

    def reset(self) -> None:
        with self.connection(write=True) as connection:
            connection.execute("DELETE FROM incidents_view")
            connection.execute("DELETE FROM operator_corrections")
            connection.execute("DELETE FROM control_state")
            connection.execute("DELETE FROM outbox_jobs")
            connection.execute("DELETE FROM action_receipts")
