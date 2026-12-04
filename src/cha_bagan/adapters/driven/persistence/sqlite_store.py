import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from cha_bagan.domain.services.lifecycle import NotFoundError


class SQLiteAuditStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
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
            """)

    @contextmanager
    def connection(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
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
        # The simulator's target, receipts, incident state and audit events commit in one transaction.
        with self.connection(write=True) as connection:
            incident = self._load(connection, incident_id)
            events: list[dict] = []
            result = update(incident, events)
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
