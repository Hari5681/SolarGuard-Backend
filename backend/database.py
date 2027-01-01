"""SQLite reliability, versioned schema migrations, backup and retention helpers.

Keeps pure Python standard library sqlite3 so local Windows setup and CI require
zero external database services or packages.
"""
import datetime as dt
import json
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 8

DEFAULT_PANELS = (
    ('SG-P01', 'P01', 'SIM-LAYOUT-1', 'SIM-LOAD', 'SIM-NOT-CALIBRATED', None, None, None),
    ('SG-P02', 'P02', 'SIM-LAYOUT-1', 'SIM-LOAD', 'SIM-NOT-CALIBRATED', None, None, None),
    ('SG-P03', 'P03', 'SIM-LAYOUT-1', 'SIM-LOAD', 'SIM-NOT-CALIBRATED', None, None, None),
)


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def configure_connection(conn):
    """Apply safe SQLite durability and concurrency pragmas."""
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL;')
    conn.execute('PRAGMA synchronous=NORMAL;')
    conn.execute('PRAGMA foreign_keys=ON;')
    conn.execute('PRAGMA busy_timeout=5000;')


def _column_names(conn, table):
    return {row['name'] for row in conn.execute(f'PRAGMA table_info({table})').fetchall()}


def _add_column_if_missing(conn, table, column, definition):
    if column not in _column_names(conn, table):
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')


def _migrate_v1(conn):
    """Baseline v1 tables compatible with original backend."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY,
        node_id TEXT,
        boot_id TEXT,
        seq INTEGER,
        message_type TEXT,
        panel_id TEXT,
        received_at TEXT,
        origin TEXT,
        payload TEXT,
        UNIQUE(node_id, boot_id, seq)
    );
    CREATE TABLE IF NOT EXISTS faults(
        fault_id TEXT PRIMARY KEY,
        panel_id TEXT,
        code TEXT,
        severity TEXT,
        state TEXT,
        first_seen TEXT,
        last_seen TEXT,
        origin TEXT
    );
    CREATE TABLE IF NOT EXISTS maintenance(
        id INTEGER PRIMARY KEY,
        panel_id TEXT,
        fault_id TEXT,
        description TEXT,
        created_at TEXT,
        state TEXT DEFAULT 'open'
    );
    CREATE TABLE IF NOT EXISTS sim_jobs(
        job_id TEXT PRIMARY KEY,
        run_id TEXT,
        fault_id TEXT UNIQUE,
        panel_id TEXT,
        state TEXT,
        reason TEXT,
        created_at TEXT,
        expires_at TEXT,
        updated_at TEXT,
        before_json TEXT,
        after_json TEXT
    );
    CREATE TABLE IF NOT EXISTS sim_audit(
        id INTEGER PRIMARY KEY,
        run_id TEXT,
        fault_id TEXT,
        job_id TEXT,
        state TEXT,
        reason TEXT,
        created_at TEXT
    );
    """)


def _migrate_v2(conn):
    """v2 reliability, security, device registry, AI audit and indexing."""
    _add_column_if_missing(conn, 'faults', 'event_id', 'TEXT')
    _add_column_if_missing(conn, 'faults', 'ack_at', 'TEXT')
    _add_column_if_missing(conn, 'faults', 'resolved_at', 'TEXT')
    _add_column_if_missing(conn, 'faults', 'updated_at', 'TEXT')
    _add_column_if_missing(conn, 'faults', 'recurrence_count', 'INTEGER DEFAULT 1')
    _add_column_if_missing(conn, 'faults', 'evidence_json', 'TEXT')

    _add_column_if_missing(conn, 'maintenance', 'data_origin', "TEXT DEFAULT 'operator'")
    _add_column_if_missing(conn, 'maintenance', 'updated_at', 'TEXT')
    _add_column_if_missing(conn, 'maintenance', 'assigned_to', 'TEXT')
    _add_column_if_missing(conn, 'maintenance', 'notes', 'TEXT')

    conn.executescript("""
    CREATE TABLE IF NOT EXISTS schema_migrations(
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL,
        description TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS fault_audit(
        id INTEGER PRIMARY KEY,
        fault_id TEXT NOT NULL,
        from_state TEXT,
        to_state TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS panels(
        panel_id TEXT PRIMARY KEY,
        display_label TEXT NOT NULL,
        config_rev TEXT NOT NULL,
        load_id TEXT,
        calibration_id TEXT,
        rated_voltage_v REAL,
        rated_current_a REAL,
        rated_power_w REAL,
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS users(
        user_id TEXT PRIMARY KEY,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin','operator','technician','viewer')),
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions(
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        role TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        revoked_at TEXT,
        FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS devices(
        node_id TEXT PRIMARY KEY,
        device_class TEXT NOT NULL,
        data_origin TEXT NOT NULL CHECK(data_origin IN ('device','simulated','replay')),
        capabilities_json TEXT NOT NULL DEFAULT '[]',
        firmware_rev TEXT,
        config_rev TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        last_seen TEXT,
        last_boot_id TEXT,
        last_seq INTEGER,
        enrolled_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS device_credentials(
        cred_id TEXT PRIMARY KEY,
        node_id TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        data_origin TEXT NOT NULL CHECK(data_origin IN ('device','simulated','replay')),
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        expires_at TEXT,
        revoked_at TEXT,
        FOREIGN KEY(node_id) REFERENCES devices(node_id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS evidence_items(
        evidence_id TEXT PRIMARY KEY,
        panel_id TEXT NOT NULL,
        event_id TEXT,
        storage_key TEXT,
        sha256 TEXT,
        mime_type TEXT,
        size_bytes INTEGER,
        width INTEGER,
        height INTEGER,
        roi_id TEXT,
        quality TEXT NOT NULL,
        vision_class TEXT,
        score REAL,
        model_version TEXT,
        data_origin TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS model_registry(
        model_id TEXT NOT NULL,
        version TEXT NOT NULL,
        kind TEXT NOT NULL,
        dataset_id TEXT,
        status TEXT NOT NULL CHECK(status IN ('planned','experimental','evaluated','deprecated','blocked')),
        metrics_json TEXT,
        notes TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY(model_id, version)
    );
    CREATE TABLE IF NOT EXISTS ai_decisions(
        decision_id TEXT PRIMARY KEY,
        panel_id TEXT NOT NULL,
        event_id TEXT,
        detector_version TEXT NOT NULL,
        model_version TEXT,
        fault_category TEXT NOT NULL,
        uncertainty TEXT NOT NULL,
        severity TEXT NOT NULL,
        recommended_action TEXT NOT NULL,
        reason TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        data_origin TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS notifications(
        id INTEGER PRIMARY KEY,
        dedup_key TEXT UNIQUE,
        panel_id TEXT,
        fault_id TEXT,
        severity TEXT NOT NULL CHECK(severity IN ('info','warning','critical')),
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','acknowledged','resolved')),
        data_origin TEXT NOT NULL,
        created_at TEXT NOT NULL,
        ack_at TEXT,
        ack_by TEXT
    );
    CREATE TABLE IF NOT EXISTS security_audit(
        id INTEGER PRIMARY KEY,
        event_type TEXT NOT NULL,
        actor TEXT,
        resource TEXT,
        outcome TEXT NOT NULL,
        detail TEXT,
        created_at TEXT NOT NULL
    );

    -- Performance indexes for hot queries
    CREATE INDEX IF NOT EXISTS idx_events_type_panel_id ON events(message_type, panel_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_events_origin_type_id ON events(origin, message_type, id DESC);
    CREATE INDEX IF NOT EXISTS idx_events_node_boot_seq ON events(node_id, boot_id, seq DESC);
    CREATE INDEX IF NOT EXISTS idx_events_received_at ON events(received_at DESC);
    CREATE INDEX IF NOT EXISTS idx_faults_origin_state_sev ON faults(origin, state, severity);
    CREATE INDEX IF NOT EXISTS idx_fault_audit_fault_id ON fault_audit(fault_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_sim_jobs_run_state ON sim_jobs(run_id, state);
    CREATE INDEX IF NOT EXISTS idx_sim_audit_job_id ON sim_audit(job_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_ai_decisions_panel_ts ON ai_decisions(panel_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_security_audit_ts ON security_audit(created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_notifications_state_origin ON notifications(state, data_origin, id DESC);
    """)

    stamp = utc_now()
    for row in DEFAULT_PANELS:
        conn.execute(
            'INSERT OR IGNORE INTO panels(panel_id,display_label,config_rev,load_id,calibration_id,rated_voltage_v,rated_current_a,rated_power_w,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?)',
            (*row, stamp),
        )
    # Seed placeholder model registry entries honestly marked without fake metrics
    conn.execute(
        'INSERT OR IGNORE INTO model_registry(model_id,version,kind,dataset_id,status,metrics_json,notes,created_at) '
        'VALUES(?,?,?,?,?,?,?,?)',
        (
            'sg-vision-rgb',
            'SIM-FIXTURE-NO-MODEL',
            'vision',
            None,
            'blocked',
            json.dumps({'status': 'NO_TRAINED_MODEL'}),
            'No real camera dataset or trained weights yet; placeholder for simulation fixtures only.',
            stamp,
        ),
    )
    conn.execute(
        'INSERT OR IGNORE INTO model_registry(model_id,version,kind,dataset_id,status,metrics_json,notes,created_at) '
        'VALUES(?,?,?,?,?,?,?,?)',
        (
            'sg-anomaly-hybrid',
            'rules-v1.0',
            'anomaly',
            None,
            'experimental',
            json.dumps({'type': 'physics_and_hysteresis_baseline'}),
            'Deterministic rule/persistence baseline; ML IsolationForest deferred until measured healthy dataset exists.',
            stamp,
        ),
    )


def _migrate_v3(conn):
    """v3 Stage A corrections: evidence review/config binding & per-origin device status."""
    _add_column_if_missing(conn, 'evidence_items', 'config_rev', 'TEXT')
    _add_column_if_missing(conn, 'evidence_items', 'reviewed_by', 'TEXT')
    _add_column_if_missing(conn, 'evidence_items', 'reviewed_at', 'TEXT')
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS device_origin_status(
        node_id TEXT NOT NULL,
        data_origin TEXT NOT NULL CHECK(data_origin IN ('device','simulated','replay')),
        last_seen TEXT,
        last_boot_id TEXT,
        last_seq INTEGER,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(node_id, data_origin)
    );
    CREATE INDEX IF NOT EXISTS idx_evidence_panel_origin ON evidence_items(panel_id, data_origin, created_at DESC);
    """)


def _migrate_v4(conn):
    """v4 Stage B: cross-origin/run event & fault scoping, sim_lab_runs persistence."""
    _add_column_if_missing(conn, 'events', 'sim_run_id', 'TEXT')
    _add_column_if_missing(conn, 'faults', 'sim_run_id', 'TEXT')
    # Backfill sim_run_id from existing payloads where present
    conn.execute(
        "UPDATE events SET sim_run_id = json_extract(payload, '$.sim_run_id') "
        "WHERE sim_run_id IS NULL AND origin='simulated' AND json_extract(payload, '$.sim_run_id') IS NOT NULL"
    )
    conn.executescript("""
    -- Rebuild events table with origin + sim_run_id scoped uniqueness so separate
    -- origins and simulation runs can never collide on (node_id, boot_id, seq).
    CREATE TABLE IF NOT EXISTS events_v4(
        id INTEGER PRIMARY KEY,
        node_id TEXT,
        boot_id TEXT,
        seq INTEGER,
        message_type TEXT,
        panel_id TEXT,
        received_at TEXT,
        origin TEXT,
        sim_run_id TEXT,
        payload TEXT
    );
    INSERT INTO events_v4(id,node_id,boot_id,seq,message_type,panel_id,received_at,origin,sim_run_id,payload)
        SELECT id,node_id,boot_id,seq,message_type,panel_id,received_at,origin,sim_run_id,payload FROM events;
    DROP TABLE events;
    ALTER TABLE events_v4 RENAME TO events;

    CREATE UNIQUE INDEX IF NOT EXISTS uq_events_origin_run_node_boot_seq
        ON events(origin, COALESCE(sim_run_id, ''), node_id, boot_id, seq);
    CREATE INDEX IF NOT EXISTS idx_events_type_panel_id ON events(message_type, panel_id, id DESC);
    CREATE INDEX IF NOT EXISTS idx_events_origin_type_id ON events(origin, message_type, id DESC);
    CREATE INDEX IF NOT EXISTS idx_events_origin_run_node_boot_seq ON events(origin, COALESCE(sim_run_id, ''), node_id, boot_id, seq DESC);
    CREATE INDEX IF NOT EXISTS idx_events_received_at ON events(received_at DESC);

    CREATE TABLE IF NOT EXISTS sim_lab_runs(
        run_id TEXT PRIMARY KEY,
        scenario TEXT NOT NULL,
        seed INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('created','running','paused','completed','failed','reset')),
        virtual_time_utc TEXT,
        step_index INTEGER NOT NULL DEFAULT 0,
        total_steps INTEGER NOT NULL DEFAULT 0,
        config_json TEXT NOT NULL,
        checkpoint_json TEXT,
        result_json TEXT,
        ground_truth_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_sim_lab_runs_state ON sim_lab_runs(state, updated_at DESC);
    """)


def _migrate_v5(conn):
    """v5 Stage C: persistent policy benchmark experiment results."""
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sim_benchmarks(
        bench_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        scenarios_json TEXT NOT NULL,
        seeds_json TEXT NOT NULL,
        policies_json TEXT NOT NULL,
        report_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_sim_benchmarks_ts ON sim_benchmarks(created_at DESC);
    """)


def _migrate_v6(conn):
    """v6: composite index for fast per-panel history and predictive queries."""
    conn.execute(
        'CREATE INDEX IF NOT EXISTS idx_events_origin_type_panel_id '
        'ON events(origin, message_type, panel_id, id DESC)'
    )


def _migrate_v7(conn):
    """v7: model activation/rollback, evidence sim_run_id isolation, and persistent ai_inferences."""
    _add_column_if_missing(conn, 'evidence_items', 'sim_run_id', 'TEXT')
    _add_column_if_missing(conn, 'model_registry', 'is_active', 'INTEGER NOT NULL DEFAULT 0')
    _add_column_if_missing(conn, 'model_registry', 'activated_at', 'TEXT')
    _add_column_if_missing(conn, 'model_registry', 'activated_by', 'TEXT')
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS model_audit(
        id INTEGER PRIMARY KEY,
        model_id TEXT NOT NULL,
        version TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('register','activate','deactivate','rollback')),
        actor TEXT NOT NULL,
        detail TEXT,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ai_inferences(
        inference_id TEXT PRIMARY KEY,
        evidence_id TEXT,
        panel_id TEXT NOT NULL,
        event_id TEXT,
        config_rev TEXT,
        data_origin TEXT NOT NULL,
        sim_run_id TEXT,
        model_id TEXT,
        model_version TEXT,
        artifact_sha256 TEXT,
        vision_class TEXT NOT NULL,
        quality TEXT NOT NULL,
        uncertainty TEXT NOT NULL,
        distance REAL,
        inference_ms REAL,
        reason_codes_json TEXT NOT NULL,
        actor TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_ai_inferences_panel_ts ON ai_inferences(panel_id, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_ai_inferences_origin ON ai_inferences(data_origin, created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_model_audit_model_id ON model_audit(model_id, id DESC);
    """)


def _migrate_v8(conn):
    """v8: configurable diagnostic, trend, and cleaning-optimization thresholds."""
    stamp = utc_now()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS threshold_config(
        config_id TEXT PRIMARY KEY,
        low_perf_ratio REAL NOT NULL DEFAULT 0.80,
        recovery_perf_ratio REAL NOT NULL DEFAULT 0.88,
        critical_perf_ratio REAL NOT NULL DEFAULT 0.50,
        min_light_threshold REAL NOT NULL DEFAULT 0.25,
        persistence_samples INTEGER NOT NULL DEFAULT 3,
        temp_warning_c REAL NOT NULL DEFAULT 65.0,
        decline_slope_threshold REAL NOT NULL DEFAULT -0.005,
        cleaning_window_hours REAL NOT NULL DEFAULT 4.0,
        robot_energy_wh REAL NOT NULL DEFAULT 3.2,
        battery_reserve_pct REAL NOT NULL DEFAULT 25.0,
        updated_by TEXT NOT NULL DEFAULT 'system',
        updated_at TEXT NOT NULL
    );
    """)
    conn.execute(
        'INSERT OR IGNORE INTO threshold_config(config_id,updated_by,updated_at) VALUES(?,?,?)',
        ('default', 'system', stamp),
    )


def apply_migrations(conn):
    """Apply pending schema migrations atomically and return final schema version."""
    configure_connection(conn)
    current = conn.execute('PRAGMA user_version').fetchone()[0]
    with conn:
        if current < 1:
            _migrate_v1(conn)
            conn.execute('PRAGMA user_version = 1')
            current = 1
        if current < 2:
            _migrate_v2(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (1, utc_now(), 'Baseline events, faults, maintenance, sim_jobs, sim_audit'),
            )
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (2, utc_now(), 'Security, RBAC, devices, evidence, AI audit, notifications, indexes'),
            )
            conn.execute('PRAGMA user_version = 2')
            current = 2
        if current < 3:
            _migrate_v3(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (3, utc_now(), 'Stage A: evidence trust/review fields and per-origin device status'),
            )
            conn.execute('PRAGMA user_version = 3')
            current = 3
        if current < 4:
            _migrate_v4(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (4, utc_now(), 'Stage B: origin/run-scoped event uniqueness, fault sim_run_id, sim_lab_runs'),
            )
            conn.execute('PRAGMA user_version = 4')
            current = 4
        if current < 5:
            _migrate_v5(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (5, utc_now(), 'Stage C: sim_benchmarks persistence table'),
            )
            conn.execute('PRAGMA user_version = 5')
            current = 5
        if current < 6:
            _migrate_v6(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (6, utc_now(), 'v0.4: composite per-panel telemetry index for fast predictive/history reads'),
            )
            conn.execute('PRAGMA user_version = 6')
            current = 6
        if current < 7:
            _migrate_v7(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (7, utc_now(), 'v0.5.1: model activation/rollback, evidence sim_run_id, ai_inferences table'),
            )
            conn.execute('PRAGMA user_version = 7')
            current = 7
        if current < 8:
            _migrate_v8(conn)
            conn.execute(
                'INSERT OR IGNORE INTO schema_migrations(version,applied_at,description) VALUES(?,?,?)',
                (8, utc_now(), 'v0.8: configurable anomaly, trend, and cleaning optimization thresholds'),
            )
            conn.execute('PRAGMA user_version = 8')
            current = 8
        # Idempotent query-acceleration index for robot/dock battery trend & history reads
        conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_events_origin_type_node_id '
            'ON events(origin, message_type, node_id, id DESC)'
        )
    return current


def backup_database(conn, destination_path):
    """Create a consistent SQLite backup using SQLite's online backup API."""
    dest = Path(destination_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    return str(dest)


def prune_events(conn, max_age_days=30, origins=('simulated',), dry_run=True):
    """Bound event table growth safely. Defaults to dry-run and simulated origin only."""
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(max_age_days)))).isoformat(timespec='seconds')
    if not origins:
        return {'cutoff': cutoff, 'dry_run': dry_run, 'deleted': 0}
    placeholders = ','.join('?' for _ in origins)
    params = (cutoff, *origins)
    count = conn.execute(
        f'SELECT COUNT(*) FROM events WHERE received_at < ? AND origin IN ({placeholders})',
        params,
    ).fetchone()[0]
    if not dry_run and count > 0:
        with conn:
            conn.execute(
                f'DELETE FROM events WHERE received_at < ? AND origin IN ({placeholders})',
                params,
            )
    return {'cutoff': cutoff, 'dry_run': dry_run, 'matched': count, 'deleted': 0 if dry_run else count}
