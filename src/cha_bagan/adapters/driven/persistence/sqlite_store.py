import hashlib
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cha_bagan.adapters.driven.persistence.dashboard_schema import SCHEMA
from cha_bagan.domain.services.lifecycle import NotFoundError


def _parse_iso_epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include timezone offset.")
    return parsed.astimezone(UTC).timestamp()


def _commit_selector(sha: str) -> tuple[str, tuple[str, ...]]:
    if not re.fullmatch(r"[0-9a-f]{7,64}", sha):
        return "commit_sha = ?", (sha,)
    prefix = sha[:7]
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    return "commit_sha = ? OR (commit_sha >= ? AND commit_sha < ?)", (sha, prefix, upper)


def _same_commit(first: str, second: str) -> bool:
    shorter, longer = sorted((first, second), key=len)
    return first == second or bool(
        re.fullmatch(r"[0-9a-f]{7,64}", shorter) and re.fullmatch(r"[0-9a-f]{7,64}", longer)
        and longer.startswith(shorter)
    )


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
                        CREATE TABLE IF NOT EXISTS change_events (
                            id TEXT PRIMARY KEY,
                            service TEXT,
                            commit_sha TEXT,
                            synced_at TEXT NOT NULL,
                            synced_at_epoch REAL NOT NULL DEFAULT 0.0,
                            payload TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS gitops_syncs (
                            commit_sha TEXT PRIMARY KEY,
                            synced_at TEXT NOT NULL,
                            synced_at_epoch REAL NOT NULL,
                            argocd_app TEXT,
                            sync_status TEXT
                        );
                        CREATE TABLE IF NOT EXISTS gitops_rollouts (
                            commit_sha TEXT NOT NULL,
                            scope TEXT NOT NULL,
                            synced_at_epoch REAL NOT NULL,
                            payload TEXT NOT NULL,
                            PRIMARY KEY (commit_sha, scope, synced_at_epoch)
                        );
                    """)
                    connection.executescript(SCHEMA)
                    cols = {
                        row[1]
                        for row in connection.execute("PRAGMA table_info(change_events)")
                    }
                    if "synced_at_epoch" not in cols:
                        connection.execute(
                            "ALTER TABLE change_events ADD COLUMN synced_at_epoch REAL NOT NULL DEFAULT 0.0"
                        )
                    if "commit_sha" not in cols:
                        connection.execute(
                            "ALTER TABLE change_events ADD COLUMN commit_sha TEXT"
                        )
                    # Backfill commit_sha / synced_at_epoch on pre-existing DB rows
                    unbackfilled = connection.execute(
                        "SELECT id, synced_at, synced_at_epoch, commit_sha, payload FROM change_events "
                        "WHERE commit_sha IS NULL OR (synced_at_epoch = 0.0 AND synced_at != '')"
                    ).fetchall()
                    for row_id, row_synced, row_epoch, row_sha, raw_payload in unbackfilled:
                        try:
                            data = json.loads(raw_payload)
                        except json.JSONDecodeError:
                            continue
                        new_sha = row_sha
                        if new_sha is None and isinstance(data.get("commit_sha"), str) and data["commit_sha"].strip():
                            new_sha = data["commit_sha"].strip().lower()
                        new_epoch = row_epoch
                        if new_epoch <= 0.0 and isinstance(row_synced, str) and row_synced.strip():
                            try:
                                new_epoch = _parse_iso_epoch(row_synced)
                            except ValueError:
                                new_epoch = 0.0
                        if new_sha != row_sha or not math.isclose(new_epoch, row_epoch):
                            connection.execute(
                                "UPDATE change_events SET commit_sha = ?, synced_at_epoch = ? WHERE id = ?",
                                (new_sha, new_epoch, row_id),
                            )
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS idx_change_events_synced ON change_events(synced_at_epoch)"
                    )
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS idx_change_events_commit_sha ON change_events(commit_sha)"
                    )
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

    def create(self, incident: dict, events: list[dict], *, changes: list[dict] | None = None) -> dict:
        incident_id = incident["incident_id"]
        with self.connection(write=True) as connection:
            change = connection.execute("INSERT OR IGNORE INTO incidents_view VALUES (?, ?)",
                                        (incident_id, json.dumps(incident, allow_nan=False)))
            if change.rowcount:
                for event in changes or ():
                    self._save_change_event(connection, event)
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

    def dashboard_cursor(self, incident_id: str | None, cursor: int | None) -> tuple[int, bool]:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT (SELECT MAX(sequence) FROM dashboard_events), "
                "(SELECT MIN(sequence) FROM dashboard_events), "
                "EXISTS (SELECT 1 FROM dashboard_events WHERE sequence = ?), "
                "EXISTS (SELECT 1 FROM incidents_view WHERE id = ?)",
                (cursor, incident_id),
            ).fetchone()
        latest, earliest, retained, incident_exists = row
        if incident_id is not None and not incident_exists:
            raise NotFoundError(incident_id)
        if (cursor == 0 and earliest in (None, 1)) or retained:
            return cursor, False
        return latest or 0, True

    def dashboard_events_after(self, incident_id: str | None, cursor: int, limit: int) -> list[dict]:
        fields = "SELECT sequence, incident_id, event, audit_sequence FROM dashboard_events"
        sql, args = f"{fields} WHERE sequence > ?", (cursor,)
        if incident_id is not None:
            sql += f" AND incident_id = ? UNION ALL {fields} WHERE sequence > ? AND event = 'dashboard_reset'"
            args = (cursor, incident_id, cursor)
        with self.connection() as connection:
            rows = connection.execute(sql + " ORDER BY sequence LIMIT ?", (*args, limit)).fetchall()
        return [
            {"id": sequence, "event": event, **({"incident_id": ident} if ident else {}),
             **({"audit_sequence": audit_sequence} if audit_sequence is not None else {})}
            for sequence, ident, event, audit_sequence in rows
        ]

    def dashboard_incidents(self) -> list[dict]:
        with self.connection() as connection:
            rows = connection.execute("""
                SELECT id, json_extract(snapshot, '$.status'), json_extract(snapshot, '$.severity'),
                    json_extract(snapshot, '$.provenance.dataset_id'), json_extract(snapshot, '$.updated_at')
                FROM incidents_view ORDER BY rowid DESC LIMIT 100
            """).fetchall()
        return [dict(zip(("incident_id", "status", "severity", "dataset_id", "updated_at"), row, strict=True))
                for row in rows]

    def dashboard_job(self, incident_id: str) -> dict | None:
        with self.connection() as connection:
            row = connection.execute("""
                SELECT id, status, attempts, updated_at FROM outbox_jobs WHERE incident_id = ? ORDER BY id DESC LIMIT 1
            """, (incident_id,)).fetchone()
        return dict(zip(("id", "status", "attempts", "updated_at"), row, strict=True)) if row else None

    def dashboard_worker_heartbeat(self, worker_id: str, now: float) -> None:
        with self.connection(write=True) as connection:
            connection.execute("""
                INSERT INTO dashboard_workers VALUES (?, ?) ON CONFLICT(worker_id) DO UPDATE SET seen_at = excluded.seen_at
            """, (worker_id, now))
            connection.execute("DELETE FROM dashboard_workers WHERE seen_at < ?", (now - 86400,))

    def dashboard_platform_status(self, now: float) -> dict:
        with self.connection() as connection:
            replicas = connection.execute(
                "SELECT payload FROM dashboard_platform WHERE sampled_at >= ? ORDER BY instance_id", (now - 12,),
            ).fetchall()
            workers = connection.execute("SELECT COUNT(*) FROM dashboard_workers WHERE seen_at >= ?", (now - 20,))
            online = workers.fetchone()[0]
        reports = [json.loads(row[0]) for row in replicas]
        return {"worker_online": bool(online), "replicas": reports}

    def dashboard_record_platform(self, instance_id: str, report: dict, now: float) -> None:
        payload = json.dumps(report, sort_keys=True, allow_nan=False)
        with self.connection(write=True) as connection:
            connection.execute("DELETE FROM dashboard_platform WHERE sampled_at < ?", (now - 86400,))
            connection.execute("""
                INSERT INTO dashboard_platform VALUES (?, ?, ?) ON CONFLICT(instance_id) DO UPDATE SET
                    sampled_at = excluded.sampled_at, payload = excluded.payload
            """, (instance_id, now, payload))
            previous = connection.execute("SELECT payload FROM dashboard_health WHERE id = 1").fetchone()
            before = json.loads(previous[0]) if previous else {}
            replicas = connection.execute("SELECT payload FROM dashboard_platform WHERE sampled_at >= ?", (now - 12,))
            reports = [json.loads(row[0]) for row in replicas]
            online = connection.execute("SELECT EXISTS(SELECT 1 FROM dashboard_workers WHERE seen_at >= ?)",
                                        (now - 20,)).fetchone()[0]
            summary = {
                "worker_online": bool(online),
                "degraded_mode": any(item["degraded_mode"] for item in reports),
                "alerts": sorted({name for item in reports for name in item["alerts"]}),
            }
            if before == summary:
                return
            changes = [(name,) for key, name in (
                ("degraded_mode", "platform_degraded_changed"), ("alerts", "platform_alerts_changed"),
                ("worker_online", "worker_health_changed"),
            ) if key not in before or before[key] != summary[key]]
            connection.executemany("INSERT INTO dashboard_events(event) VALUES (?)", changes)
            connection.execute("INSERT OR REPLACE INTO dashboard_health VALUES (1, ?)", (json.dumps(summary),))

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

    @staticmethod
    def _write_change(connection: sqlite3.Connection, record: dict, synced_at: str | None) -> None:
        service = record.get("service") or record.get("host") or record.get("object_name")
        connection.execute(
            """
            INSERT INTO change_events (id, service, commit_sha, synced_at, synced_at_epoch, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET service = excluded.service, commit_sha = excluded.commit_sha,
                synced_at = excluded.synced_at, synced_at_epoch = excluded.synced_at_epoch, payload = excluded.payload
            """,
            (record["id"], str(service) if service else None, record.get("commit_sha"), synced_at or "",
             _parse_iso_epoch(synced_at) if synced_at else 0, json.dumps(record, allow_nan=False)),
        )

    @staticmethod
    def _rollout_matches(change: dict, rollout: dict) -> bool:
        for key in ("argocd_app", "environment", "cluster"):
            if change.get(key) and change[key] != rollout.get(key):
                return False
        resources = rollout.get("resources") or ()
        if not resources:
            return not change.get("namespace") or bool(change.get("argocd_app"))
        return any(
            resource.get("object_kind") == change.get("object_kind")
            and resource.get("object_name") == change.get("object_name")
            and (not change.get("namespace") or resource.get("namespace") == change.get("namespace"))
            for resource in resources
        )

    def _save_deployed_change(self, connection: sqlite3.Connection, change: dict, rollout: dict) -> dict:
        # Keep the observed deployment immutable across syncs to different applications or environments.
        scope_fields = {key: rollout[key] for key in ("argocd_app", "environment", "cluster", "sync_status")
                        if rollout.get(key)}
        evidence_key = json.dumps({
            "change": change["id"],
            "scope": [rollout.get(key) for key in ("argocd_app", "environment", "cluster")],
            "synced_at": rollout["synced_at"],
        }, sort_keys=True)
        deployed = {
            **change, **scope_fields, "id": "CHG-" + hashlib.sha256(evidence_key.encode()).hexdigest()[:16],
            "source": "gitops", "gitops_synced": True, "git_change_id": change["id"],
            "commit_sha": max((change.get("commit_sha", ""), rollout["commit_sha"]), key=len),
            "synced_at": rollout["synced_at"],
        }
        self._write_change(connection, deployed, rollout["synced_at"])
        return deployed

    def _save_change_event(self, connection: sqlite3.Connection, event: dict) -> dict:
        record = dict(event)
        if "path" not in record and isinstance(record.get("file"), str):
            record["path"] = record["file"]
        sha = record.get("commit_sha")
        if isinstance(sha, str) and sha.strip():
            sha = record["commit_sha"] = sha.strip().lower()
        else:
            sha = None
        pending_git = str(record.get("source") or "").lower() == "git" and not record.get("gitops_synced")
        synced_at = record.get("synced_at") if not pending_git else None
        if synced_at:
            synced_at = datetime.fromtimestamp(_parse_iso_epoch(synced_at), tz=UTC).isoformat()
        record["synced_at"] = synced_at
        if not isinstance(record.get("id"), str) or not record["id"].strip():
            canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
            record["id"] = "CHG-" + hashlib.sha256(canonical.encode()).hexdigest()[:10]
        self._write_change(connection, record, synced_at)
        if not sha or not pending_git:
            return record
        selector, args = _commit_selector(sha)
        rollouts = connection.execute(
            f"SELECT commit_sha, payload FROM gitops_rollouts WHERE {selector} ORDER BY synced_at_epoch DESC", args,
        ).fetchall()
        deployed = []
        for candidate_sha, payload in rollouts:
            rollout = json.loads(payload)
            if _same_commit(sha, candidate_sha) and self._rollout_matches(record, rollout):
                deployed.append(self._save_deployed_change(connection, record, rollout))
        scopes = {(item.get("argocd_app"), item.get("environment"), item.get("cluster")) for item in deployed}
        return deployed[0] if len(scopes) == 1 else record

    def save_change_event(self, event: dict) -> dict:
        with self.connection(write=True) as connection:
            return self._save_change_event(connection, event)

    def mark_change_synced(
        self,
        commit_sha: str,
        synced_at: str,
        *,
        argocd_app: str | None = None,
        sync_status: str | None = None,
        resources: list[dict] | None = None,
    ) -> list[dict]:
        needle = commit_sha.strip().lower()
        if not needle:
            return []
        synced_epoch = _parse_iso_epoch(synced_at)
        synced_utc = datetime.fromtimestamp(synced_epoch, tz=UTC).isoformat()
        groups: dict[tuple, list[dict]] = {}
        for resource in resources or [{}]:
            key = (resource.get("environment"), resource.get("cluster"))
            groups.setdefault(key, []).append(resource)
        deployed = []
        with self.connection(write=True) as connection:
            selector, args = _commit_selector(needle)
            rows = connection.execute(
                f"SELECT commit_sha, payload FROM change_events WHERE ({selector}) "
                "AND json_extract(payload, '$.source') = 'git'", args,
            ).fetchall()
            for (environment, cluster), group in groups.items():
                scope = json.dumps([argocd_app, environment, cluster])
                rollout = {
                    "commit_sha": needle, "synced_at": synced_utc, "argocd_app": argocd_app, "sync_status": sync_status,
                    "environment": environment, "cluster": cluster, "resources": [resource for resource in group if resource],
                }
                connection.execute(
                    "INSERT OR REPLACE INTO gitops_rollouts VALUES (?, ?, ?, ?)",
                    (needle, scope, synced_epoch, json.dumps(rollout, allow_nan=False)),
                )
                for stored_sha, payload in rows:
                    record = json.loads(payload)
                    if _same_commit(stored_sha, needle) and self._rollout_matches(record, rollout):
                        deployed.append(self._save_deployed_change(connection, record, rollout))
        return deployed

    def list_change_events(self, start_iso: str, end_iso: str, *, service: str | None = None) -> list[dict]:
        start_epoch = _parse_iso_epoch(start_iso)
        end_epoch = _parse_iso_epoch(end_iso)
        with self.connection() as connection:
            if service:
                rows = connection.execute(
                    """
                    SELECT payload FROM change_events
                    WHERE synced_at_epoch > 0 AND synced_at_epoch >= ? AND synced_at_epoch <= ?
                      AND COALESCE(json_extract(payload, '$.source'), '') != 'git'
                      AND (service IS NULL OR service = ?)
                    ORDER BY synced_at_epoch DESC
                    LIMIT 200
                    """,
                    (start_epoch, end_epoch, service),
                )
            else:
                rows = connection.execute(
                    """
                    SELECT payload FROM change_events
                    WHERE synced_at_epoch > 0 AND synced_at_epoch >= ? AND synced_at_epoch <= ?
                      AND COALESCE(json_extract(payload, '$.source'), '') != 'git'
                    ORDER BY synced_at_epoch DESC
                    LIMIT 200
                    """,
                    (start_epoch, end_epoch),
                )
            records = [json.loads(row[0]) for row in rows]
        def identity(item: dict) -> tuple:
            return tuple(item.get(key) for key in (
                "commit_sha", "object_kind", "object_name", "namespace", "argocd_app", "environment", "cluster", "synced_at",
            ))
        exact = {identity(item) for item in records if item.get("fields")}
        return [item for item in records if item.get("fields") or identity(item) not in exact]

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
            connection.execute("DELETE FROM change_events")
            connection.execute("DELETE FROM gitops_syncs")
            connection.execute("DELETE FROM gitops_rollouts")
            connection.execute("DELETE FROM dashboard_events")
            connection.execute("DELETE FROM dashboard_workers")
            connection.execute("DELETE FROM dashboard_platform")
            connection.execute("DELETE FROM dashboard_health")
            connection.execute("INSERT INTO dashboard_events(event) VALUES ('dashboard_reset')")
