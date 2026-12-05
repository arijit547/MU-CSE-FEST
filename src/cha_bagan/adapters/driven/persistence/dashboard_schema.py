SCHEMA = """
CREATE TABLE IF NOT EXISTS dashboard_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT,
    event TEXT NOT NULL,
    audit_sequence INTEGER
);
CREATE INDEX IF NOT EXISTS dashboard_incident_sequence ON dashboard_events(incident_id, sequence);
CREATE INDEX IF NOT EXISTS dashboard_reset_sequence ON dashboard_events(sequence) WHERE event = 'dashboard_reset';
CREATE INDEX IF NOT EXISTS dashboard_outbox_incident ON outbox_jobs(incident_id, id DESC);
CREATE TABLE IF NOT EXISTS dashboard_platform (
    instance_id TEXT PRIMARY KEY,
    sampled_at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_workers (
    worker_id TEXT PRIMARY KEY,
    seen_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_health (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS dashboard_incident_created AFTER INSERT ON incidents_view BEGIN
    INSERT INTO dashboard_events(incident_id, event) VALUES (NEW.id, 'incident_created');
END;
CREATE TRIGGER IF NOT EXISTS dashboard_incident_event AFTER INSERT ON incident_events BEGIN
    INSERT INTO dashboard_events(incident_id, event, audit_sequence)
    VALUES (NEW.incident_id, COALESCE(json_extract(NEW.payload, '$.event_type'), 'incident_updated'), NEW.sequence);
END;
CREATE TRIGGER IF NOT EXISTS dashboard_control_insert AFTER INSERT ON control_state
WHEN NEW.key IN ('autonomy_level', 'kill_switch') BEGIN
    INSERT INTO dashboard_events(event) VALUES (CASE NEW.key WHEN 'autonomy_level' THEN 'autonomy_changed'
        ELSE 'kill_switch_changed' END);
END;
CREATE TRIGGER IF NOT EXISTS dashboard_control_update AFTER UPDATE ON control_state
WHEN NEW.key IN ('autonomy_level', 'kill_switch') AND OLD.value != NEW.value BEGIN
    INSERT INTO dashboard_events(event) VALUES (CASE NEW.key WHEN 'autonomy_level' THEN 'autonomy_changed'
        ELSE 'kill_switch_changed' END);
END;
CREATE TRIGGER IF NOT EXISTS dashboard_calibration AFTER INSERT ON operator_corrections BEGIN
    INSERT INTO dashboard_events(event) VALUES ('calibration_changed');
END;
CREATE TRIGGER IF NOT EXISTS dashboard_job_insert AFTER INSERT ON outbox_jobs BEGIN
    INSERT INTO dashboard_events(incident_id, event) VALUES (NEW.incident_id, 'worker_job_queued');
END;
CREATE TRIGGER IF NOT EXISTS dashboard_job_update AFTER UPDATE ON outbox_jobs
WHEN OLD.status != NEW.status OR OLD.fence_token != NEW.fence_token BEGIN
    INSERT INTO dashboard_events(incident_id, event) VALUES (NEW.incident_id, CASE NEW.status
        WHEN 'CLAIMED' THEN 'worker_job_claimed'
        WHEN 'PENDING' THEN 'worker_retry_scheduled'
        WHEN 'COMPLETED' THEN 'worker_job_completed'
        WHEN 'FAILED' THEN 'worker_job_failed'
        ELSE 'worker_job_changed' END);
END;
CREATE TRIGGER IF NOT EXISTS dashboard_retention AFTER INSERT ON dashboard_events
WHEN NEW.sequence % 1000 = 0 BEGIN
    DELETE FROM dashboard_events WHERE sequence <= NEW.sequence - 10000;
END;
"""
