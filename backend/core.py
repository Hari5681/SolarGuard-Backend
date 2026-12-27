"""SolarGuard event validator and durable SQLite state. Simulation is not measurement."""
import datetime as dt
import json
import sqlite3
import threading
import uuid

from backend.database import SCHEMA_VERSION, apply_migrations, utc_now
from backend.engines.anomaly import detect_common_cause, evaluate_panel_samples
from backend.engines.energy import summarize_energy
from backend.engines.fusion import fuse_evidence, record_decision
from backend.engines.quality import (
    NODES,
    PANELS,
    PRODUCERS,
    TYPES,
    InvalidEvent,
    assess_connectivity,
    validate_envelope_and_payload,
)
from backend.engines.vision import list_models
from backend.security import ROLES, generate_token, hash_password, hash_token, verify_password
from backend.workflow import Workflow, clock_fresh


def utc():
    return utc_now()


def validate(e):
    """Public envelope and payload validator (backward-compatible entry point)."""
    return validate_envelope_and_payload(e)


class Store:
    def __init__(self, path):
        self.db_path = str(path)
        self.connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock:
            self.schema_version = apply_migrations(self.connection)
            with self.connection:
                self.workflow = Workflow(self.connection)

    # ── Security Audit ────────────────────────────────────────────────────────
    def log_security(self, event_type, outcome, actor=None, resource=None, detail=None):
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO security_audit(event_type,actor,resource,outcome,detail,created_at) VALUES(?,?,?,?,?,?)',
                (event_type, actor, resource, outcome, detail, utc()),
            )

    def security_audit(self, limit=100):
        limit = max(1, min(1000, int(limit)))
        with self.lock:
            return [
                dict(r)
                for r in self.connection.execute(
                    'SELECT * FROM security_audit ORDER BY id DESC LIMIT ?', (limit,)
                ).fetchall()
            ]

    # ── Users & Sessions (RBAC) ───────────────────────────────────────────────
    def create_user(self, username, password, role='viewer', actor='system'):
        if not isinstance(username, str) or not 3 <= len(username.strip()) <= 64:
            raise InvalidEvent('Invalid username')
        if role not in ROLES:
            raise InvalidEvent('Invalid role')
        uname = username.strip()
        pw_hash = hash_password(password)
        uid = 'USR-' + uuid.uuid4().hex[:16]
        stamp = utc()
        try:
            with self.lock, self.connection:
                self.connection.execute(
                    'INSERT INTO users(user_id,username,password_hash,role,active,created_at,updated_at) VALUES(?,?,?,?,1,?,?)',
                    (uid, uname, pw_hash, role, stamp, stamp),
                )
        except sqlite3.IntegrityError:
            raise InvalidEvent('Username already exists')
        self.log_security('user.create', 'allowed', actor=actor, resource=uid, detail=f'role={role}')
        return {'user_id': uid, 'username': uname, 'role': role, 'created_at': stamp}

    def authenticate_user(self, username, password, ttl_seconds=3600):
        with self.lock:
            row = self.connection.execute(
                'SELECT * FROM users WHERE username=? AND active=1', (username,)
            ).fetchone()
        if not row or not verify_password(password, row['password_hash']):
            self.log_security('auth.login', 'denied', actor=str(username)[:64], detail='invalid_credentials')
            return None
        token = generate_token('sgu')
        now_dt = dt.datetime.now(dt.timezone.utc)
        expires = (now_dt + dt.timedelta(seconds=max(60, int(ttl_seconds)))).isoformat(timespec='seconds')
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO sessions(token_hash,user_id,role,created_at,expires_at) VALUES(?,?,?,?,?)',
                (hash_token(token), row['user_id'], row['role'], now_dt.isoformat(timespec='seconds'), expires),
            )
        self.log_security('auth.login', 'allowed', actor=row['user_id'], detail=f'role={row["role"]}')
        return {'token': token, 'user_id': row['user_id'], 'username': row['username'], 'role': row['role'], 'expires_at': expires}

    def verify_session(self, token):
        if not token:
            return None
        th = hash_token(token)
        with self.lock:
            row = self.connection.execute(
                'SELECT s.user_id, s.role, s.expires_at, s.revoked_at, u.username, u.active '
                'FROM sessions s JOIN users u ON s.user_id = u.user_id WHERE s.token_hash=?',
                (th,),
            ).fetchone()
        if not row or row['revoked_at'] is not None or not row['active']:
            return None
        if dt.datetime.now(dt.timezone.utc) >= dt.datetime.fromisoformat(row['expires_at']):
            return None
        return {'user_id': row['user_id'], 'username': row['username'], 'role': row['role']}

    def revoke_session(self, token):
        if not token:
            return False
        with self.lock, self.connection:
            c = self.connection.execute(
                'UPDATE sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL',
                (utc(), hash_token(token)),
            )
        return c.rowcount > 0

    def user_count(self):
        with self.lock:
            return self.connection.execute('SELECT COUNT(*) FROM users').fetchone()[0]

    # ── Device Registry & Per-Node Credentials ────────────────────────────────
    def enroll_device(self, node_id, data_origin='device', device_class='esp32',
                      capabilities=None, firmware_rev=None, config_rev=None, actor='admin'):
        if node_id not in NODES:
            raise InvalidEvent('Unknown node_id')
        if data_origin not in ('device', 'simulated', 'replay'):
            raise InvalidEvent('Invalid data_origin')
        stamp = utc()
        token = generate_token('sgd' if data_origin == 'device' else 'sgs')
        cred_id = 'CRD-' + uuid.uuid4().hex[:16]
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO devices(node_id,device_class,data_origin,capabilities_json,firmware_rev,config_rev,active,enrolled_at,updated_at) '
                'VALUES(?,?,?,?,?,?,1,?,?) '
                'ON CONFLICT(node_id) DO UPDATE SET data_origin=excluded.data_origin, device_class=excluded.device_class, '
                'capabilities_json=excluded.capabilities_json, firmware_rev=excluded.firmware_rev, '
                'config_rev=excluded.config_rev, active=1, updated_at=excluded.updated_at',
                (node_id, device_class, data_origin, json.dumps(capabilities or []), firmware_rev, config_rev, stamp, stamp),
            )
            self.connection.execute(
                'INSERT INTO device_credentials(cred_id,node_id,token_hash,data_origin,active,created_at) VALUES(?,?,?,?,1,?)',
                (cred_id, node_id, hash_token(token), data_origin, stamp),
            )
        self.log_security('device.enroll', 'allowed', actor=actor, resource=node_id, detail=f'origin={data_origin} cred={cred_id}')
        return {'node_id': node_id, 'cred_id': cred_id, 'data_origin': data_origin, 'token': token, 'created_at': stamp}

    def verify_device_token(self, token):
        if not token:
            return None
        with self.lock:
            row = self.connection.execute(
                'SELECT c.cred_id, c.node_id, c.data_origin, c.expires_at, c.revoked_at, c.active, d.active AS dev_active '
                'FROM device_credentials c JOIN devices d ON c.node_id = d.node_id '
                'WHERE c.token_hash=?',
                (hash_token(token),),
            ).fetchone()
        if not row or not row['active'] or not row['dev_active'] or row['revoked_at'] is not None:
            return None
        if row['expires_at'] and dt.datetime.now(dt.timezone.utc) >= dt.datetime.fromisoformat(row['expires_at']):
            return None
        return {'cred_id': row['cred_id'], 'node_id': row['node_id'], 'data_origin': row['data_origin']}

    def revoke_device_credential(self, cred_id, actor='admin'):
        with self.lock, self.connection:
            c = self.connection.execute(
                'UPDATE device_credentials SET active=0, revoked_at=? WHERE cred_id=? AND revoked_at IS NULL',
                (utc(), cred_id),
            )
        self.log_security('device.revoke', 'allowed' if c.rowcount else 'noop', actor=actor, resource=cred_id)
        return c.rowcount > 0

    def rotate_device_credential(self, node_id, actor='admin'):
        with self.lock:
            dev = self.connection.execute('SELECT * FROM devices WHERE node_id=?', (node_id,)).fetchone()
        if not dev:
            raise InvalidEvent('Device not found')
        stamp = utc()
        new_token = generate_token('sgd' if dev['data_origin'] == 'device' else 'sgs')
        cred_id = 'CRD-' + uuid.uuid4().hex[:16]
        with self.lock, self.connection:
            self.connection.execute(
                'UPDATE device_credentials SET active=0, revoked_at=? WHERE node_id=? AND active=1',
                (stamp, node_id),
            )
            self.connection.execute(
                'INSERT INTO device_credentials(cred_id,node_id,token_hash,data_origin,active,created_at) VALUES(?,?,?,?,1,?)',
                (cred_id, node_id, hash_token(new_token), dev['data_origin'], stamp),
            )
        self.log_security('device.rotate', 'allowed', actor=actor, resource=node_id, detail=f'cred={cred_id}')
        return {'node_id': node_id, 'cred_id': cred_id, 'data_origin': dev['data_origin'], 'token': new_token, 'created_at': stamp}

    def list_devices(self):
        with self.lock:
            rows = [dict(r) for r in self.connection.execute('SELECT * FROM devices ORDER BY node_id').fetchall()]
        now_dt = dt.datetime.now(dt.timezone.utc)
        for r in rows:
            r['capabilities'] = json.loads(r.pop('capabilities_json', '[]'))
            r['connectivity'] = assess_connectivity(r.get('last_seen'), now_dt=now_dt)
        return rows

    def list_panels(self):
        with self.lock:
            return [dict(r) for r in self.connection.execute('SELECT * FROM panels ORDER BY panel_id').fetchall()]

    # ── Event Ingestion ───────────────────────────────────────────────────────
    def ingest(self, e, auth_context=None):
        validate(e)
        if auth_context:
            bound_node = auth_context.get('node_id')
            bound_origin = auth_context.get('data_origin')
            if bound_node and e['node_id'] != bound_node:
                self.log_security('ingest.spoof_node', 'denied', actor=bound_node, resource=e['node_id'])
                raise InvalidEvent('Token not authorized for node_id')
            if bound_origin and e['data_origin'] != bound_origin:
                self.log_security('ingest.spoof_origin', 'denied', actor=bound_node or 'shared_sim', resource=e['data_origin'])
                raise InvalidEvent('Token not authorized for data_origin')

        stamp = utc()
        with self.lock, self.connection:
            enforce_seq = (
                (e.get('sim_run_id') and e['data_origin'] == 'simulated')
                or e['data_origin'] == 'device'
            )
            if enforce_seq:
                if e.get('sim_run_id') and e['data_origin'] == 'simulated' and not clock_fresh(e):
                    raise InvalidEvent('Stale or unsynced fixture event')
                if e['data_origin'] == 'device' and e['time_quality'] == 'synced' and not clock_fresh(e, max_age_s=60, max_skew_s=10):
                    raise InvalidEvent('Stale or out-of-window device event')
                previous = self.connection.execute(
                    'SELECT MAX(seq) FROM events WHERE node_id=? AND boot_id=?',
                    (e['node_id'], e['boot_id']),
                ).fetchone()[0]
                if previous is not None and e['seq'] < previous:
                    duplicate = self.connection.execute(
                        'SELECT 1 FROM events WHERE node_id=? AND boot_id=? AND seq=?',
                        (e['node_id'], e['boot_id'], e['seq']),
                    ).fetchone()
                    if not duplicate:
                        raise InvalidEvent('Out-of-order event sequence')

            c = self.connection.execute(
                'INSERT OR IGNORE INTO events(node_id,boot_id,seq,message_type,panel_id,received_at,origin,payload) VALUES(?,?,?,?,?,?,?,?)',
                (e['node_id'], e['boot_id'], e['seq'], e['message_type'], e.get('panel_id'), stamp, e['data_origin'], json.dumps(e, allow_nan=False)),
            )
            inserted = c.rowcount == 1
            if inserted:
                self.connection.execute(
                    'UPDATE devices SET last_seen=?, last_boot_id=?, last_seq=?, updated_at=? WHERE node_id=?',
                    (stamp, e['boot_id'], e['seq'], stamp, e['node_id']),
                )
            if inserted and e['message_type'] == 'panel.anomaly':
                fid = e.get('fault_id')
                code = e.get('fault_code', 'PERFORMANCE_ANOMALY')
                sev = e.get('severity', 'warning')
                if not isinstance(fid, str) or not 1 <= len(fid) <= 100 or not isinstance(code, str) or not 1 <= len(code) <= 60 or sev not in ('info', 'warning', 'critical'):
                    raise InvalidEvent('Invalid fault')
                existing = self.connection.execute(
                    'SELECT panel_id,origin,code,severity,state,recurrence_count FROM faults WHERE fault_id=?',
                    (fid,),
                ).fetchone()
                if existing and (existing['panel_id'], existing['origin'], existing['code'], existing['severity']) != (e['panel_id'], e['data_origin'], code, sev):
                    raise InvalidEvent('Conflicting fault identity')
                if existing:
                    new_count = (existing['recurrence_count'] or 1) + 1
                    self.connection.execute(
                        'UPDATE faults SET last_seen=?, updated_at=?, recurrence_count=? WHERE fault_id=?',
                        (stamp, stamp, new_count, fid),
                    )
                else:
                    self.connection.execute(
                        'INSERT INTO faults(fault_id,panel_id,code,severity,state,first_seen,last_seen,origin,event_id,updated_at,recurrence_count) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,1)',
                        (fid, e['panel_id'], code, sev, 'open', stamp, stamp, e['data_origin'], e.get('event_id'), stamp),
                    )
                    self.connection.execute(
                        'INSERT INTO fault_audit(fault_id,from_state,to_state,actor,reason,created_at) VALUES(?,?,?,?,?,?)',
                        (fid, None, 'open', e['node_id'], code, stamp),
                    )
                    self.connection.execute(
                        'INSERT OR IGNORE INTO notifications(dedup_key,panel_id,fault_id,severity,title,message,state,data_origin,created_at) '
                        'VALUES(?,?,?,?,?,?,?,?,?)',
                        (f'fault:{fid}', e['panel_id'], fid, sev, f'{sev.upper()}: {code}', f'Fault {fid} on {e["panel_id"]}', 'open', e['data_origin'], stamp),
                    )
            if inserted:
                self.workflow.ingest(e)
        return {'accepted': inserted, 'duplicate': not inserted, 'received_at': stamp}

    # ── Queries ───────────────────────────────────────────────────────────────
    def recent(self, kind=None, limit=120, origin=None):
        limit = max(1, min(2000, int(limit)))
        clauses, params = [], []
        if kind:
            clauses.append('message_type=?')
            params.append(kind)
        if origin and origin != 'all':
            clauses.append('origin=?')
            params.append(origin)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(limit)
        with self.lock:
            rows = self.connection.execute(f'SELECT * FROM events{where} ORDER BY id DESC LIMIT ?', params)
            return [dict(r) for r in rows]

    def faults(self, origin=None):
        with self.lock:
            if origin and origin != 'all':
                return [dict(r) for r in self.connection.execute('SELECT * FROM faults WHERE origin=? ORDER BY last_seen DESC', (origin,))]
            return [dict(r) for r in self.connection.execute('SELECT * FROM faults ORDER BY last_seen DESC')]

    def fault_audit(self, fault_id=None, limit=100):
        limit = max(1, min(1000, int(limit)))
        with self.lock:
            if fault_id:
                return [dict(r) for r in self.connection.execute('SELECT * FROM fault_audit WHERE fault_id=? ORDER BY id DESC LIMIT ?', (fault_id, limit))]
            return [dict(r) for r in self.connection.execute('SELECT * FROM fault_audit ORDER BY id DESC LIMIT ?', (limit,))]

    def maintenance(self):
        with self.lock:
            return [dict(r) for r in self.connection.execute('SELECT * FROM maintenance ORDER BY id DESC')]

    def report_issue(self, panel, description, fault=None, actor='operator', data_origin='operator'):
        if panel not in PANELS or not isinstance(description, str) or not 3 <= len(description.strip()) <= 2000:
            raise InvalidEvent('Invalid maintenance report')
        stamp = utc()
        with self.lock, self.connection:
            if fault is not None:
                frow = self.connection.execute('SELECT panel_id FROM faults WHERE fault_id=?', (fault,)).fetchone()
                if not frow:
                    raise InvalidEvent('Referenced fault not found')
                if frow['panel_id'] != panel:
                    raise InvalidEvent('Fault panel mismatch')
            c = self.connection.execute(
                'INSERT INTO maintenance(panel_id,fault_id,description,created_at,updated_at,data_origin) VALUES(?,?,?,?,?,?)',
                (panel, fault, description.strip(), stamp, stamp, data_origin),
            )
            return c.lastrowid

    def change_fault(self, fid, state, actor='operator', reason=''):
        if state not in ('open', 'acknowledged', 'resolved'):
            raise InvalidEvent('Invalid state')
        stamp = utc()
        with self.lock, self.connection:
            row = self.connection.execute('SELECT state FROM faults WHERE fault_id=?', (fid,)).fetchone()
            if not row:
                raise InvalidEvent('Fault not found')
            ack_col = ', ack_at=?' if state == 'acknowledged' else ''
            res_col = ', resolved_at=?' if state == 'resolved' else ''
            params = [state, stamp]
            if state == 'acknowledged':
                params.append(stamp)
            elif state == 'resolved':
                params.append(stamp)
            params.append(fid)
            self.connection.execute(f'UPDATE faults SET state=?, updated_at=?{ack_col}{res_col} WHERE fault_id=?', params)
            self.connection.execute(
                'INSERT INTO fault_audit(fault_id,from_state,to_state,actor,reason,created_at) VALUES(?,?,?,?,?,?)',
                (fid, row['state'], state, actor, reason or 'manual_update', stamp),
            )

    def notifications(self, origin=None, limit=100):
        limit = max(1, min(1000, int(limit)))
        with self.lock:
            if origin and origin != 'all':
                return [dict(r) for r in self.connection.execute('SELECT * FROM notifications WHERE data_origin=? ORDER BY id DESC LIMIT ?', (origin, limit))]
            return [dict(r) for r in self.connection.execute('SELECT * FROM notifications ORDER BY id DESC LIMIT ?', (limit,))]

    def ack_notification(self, notif_id, actor='operator'):
        stamp = utc()
        with self.lock, self.connection:
            c = self.connection.execute(
                "UPDATE notifications SET state='acknowledged', ack_at=?, ack_by=? WHERE id=? AND state='open'",
                (stamp, actor, int(notif_id)),
            )
            return c.rowcount > 0

    def record_evidence(self, panel_id, meta, event_id=None, roi_id=None, quality='unknown',
                        vision_class='unknown', score=None, model_version=None, data_origin='device'):
        ev_id = 'EVID-' + uuid.uuid4().hex[:16]
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO evidence_items(evidence_id,panel_id,event_id,storage_key,sha256,mime_type,size_bytes,'
                'roi_id,quality,vision_class,score,model_version,data_origin,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    ev_id, panel_id, event_id, meta.get('storage_key'), meta.get('sha256'),
                    meta.get('mime_type'), meta.get('size_bytes'), roi_id, quality,
                    vision_class, score, model_version, data_origin, stamp,
                ),
            )
        return {'evidence_id': ev_id, 'panel_id': panel_id, 'sha256': meta.get('sha256'),
                'storage_key': meta.get('storage_key'), 'quality': quality, 'created_at': stamp}

    def ai_decisions(self, panel_id=None, limit=100):
        limit = max(1, min(1000, int(limit)))
        with self.lock:
            if panel_id:
                rows = self.connection.execute('SELECT * FROM ai_decisions WHERE panel_id=? ORDER BY created_at DESC LIMIT ?', (panel_id, limit)).fetchall()
            else:
                rows = self.connection.execute('SELECT * FROM ai_decisions ORDER BY created_at DESC LIMIT ?', (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['evidence_refs'] = json.loads(d.pop('evidence_json', '[]'))
            out.append(d)
        return out

    def run_fusion(self, panel_id, origin='simulated', event_id=None, vision_event=None):
        if panel_id not in PANELS:
            raise InvalidEvent('Unknown panel_id')
        rows = self.recent('panel.telemetry', limit=10, origin=origin)
        panel_samples = [json.loads(r['payload']) for r in reversed(rows) if r['panel_id'] == panel_id]
        diag = evaluate_panel_samples(panel_samples)
        latest_all = self._latest_panels_by_origin(origin)
        common = detect_common_cause(latest_all)
        if vision_event is None:
            v_rows = self.recent('vision.inspect.result', limit=10, origin=origin)
            vision_event = next((json.loads(r['payload']) for r in v_rows if r['panel_id'] == panel_id), None)
        with self.lock, self.connection:
            has_crit = self.connection.execute(
                "SELECT 1 FROM faults WHERE origin=? AND severity='critical' AND state!='resolved'", (origin,)
            ).fetchone() is not None
            data_qual = panel_samples[-1]['quality'] if panel_samples else 'unknown'
            decision = fuse_evidence(
                panel_id=panel_id,
                electrical_status=diag['status'],
                vision_event=vision_event,
                data_quality=data_qual,
                common_cause=common['detected'],
                critical_fault=has_crit,
                data_origin=origin,
                event_id=event_id,
            )
            record_decision(self.connection, decision)
        return {'diagnostics': diag, 'common_cause': common, 'decision': decision}

    def energy_summary(self, origin='device', bucket='daily', limit=2000):
        with self.lock:
            return summarize_energy(self.connection, origin=origin, bucket=bucket, limit=limit)

    def models(self):
        with self.lock:
            return list_models(self.connection)

    def simulation(self):
        with self.lock, self.connection:
            return self.workflow.snapshot()

    def _latest_panels_by_origin(self, origin=None):
        """Query the latest panel.telemetry per panel directly via SQL (no 600-row truncation)."""
        panels = {p: None for p in PANELS}
        with self.lock:
            for p in PANELS:
                if origin and origin != 'all':
                    row = self.connection.execute(
                        "SELECT payload, received_at FROM events WHERE message_type='panel.telemetry' AND panel_id=? AND origin=? ORDER BY id DESC LIMIT 1",
                        (p, origin),
                    ).fetchone()
                else:
                    row = self.connection.execute(
                        "SELECT payload, received_at FROM events WHERE message_type='panel.telemetry' AND panel_id=? ORDER BY id DESC LIMIT 1",
                        (p,),
                    ).fetchone()
                if row:
                    d = json.loads(row['payload'])
                    d['received_at'] = row['received_at']
                    panels[p] = d
        return panels

    def _latest_event(self, kind, origin=None):
        with self.lock:
            if origin and origin != 'all':
                row = self.connection.execute(
                    'SELECT payload, received_at FROM events WHERE message_type=? AND origin=? ORDER BY id DESC LIMIT 1',
                    (kind, origin),
                ).fetchone()
            else:
                row = self.connection.execute(
                    'SELECT payload, received_at FROM events WHERE message_type=? ORDER BY id DESC LIMIT 1',
                    (kind,),
                ).fetchone()
        if not row:
            return None
        d = json.loads(row['payload'])
        d['received_at'] = row['received_at']
        return d

    def _alarm_for_faults(self, fault_list):
        active = [f for f in fault_list if f['state'] != 'resolved']
        warn_count = sum(1 for f in active if f['severity'] == 'warning')
        crit_count = sum(1 for f in active if f['severity'] == 'critical')
        return {
            'critical': crit_count > 0,
            'critical_count': crit_count,
            'warning_count': warn_count,
            'warning_escalation': warn_count > 3,
        }

    def overview(self, origin=None):
        """Return system overview with strict origin isolation and node connectivity."""
        now_dt = dt.datetime.now(dt.timezone.utc)
        panels = self._latest_panels_by_origin(origin=origin)
        vision = self._latest_event('vision.inspect.result', origin=origin)
        robot = self._latest_event('robot.status', origin=origin)
        dock = self._latest_event('dock.status', origin=origin)
        simulation = self.simulation()
        all_faults = self.faults(origin=origin)

        # Device alarms are strictly isolated from simulated faults!
        device_faults = [f for f in all_faults if f['origin'] == 'device']
        sim_faults = [f for f in all_faults if f['origin'] == 'simulated']
        sim_present = any(
            (
                self.connection.execute("SELECT 1 FROM events WHERE origin='simulated' LIMIT 1").fetchone(),
                bool(sim_faults),
                bool(simulation['jobs']),
            )
        )

        connectivity = {
            'panels': {p: assess_connectivity(panels[p]['received_at'] if panels[p] else None, now_dt=now_dt) for p in PANELS},
            'robot': assess_connectivity(robot['received_at'] if robot else None, now_dt=now_dt),
            'dock': assess_connectivity(dock['received_at'] if dock else None, now_dt=now_dt),
            'vision': assess_connectivity(vision['received_at'] if vision else None, now_dt=now_dt),
        }

        return {
            'now': utc(),
            'schema_version': SCHEMA_VERSION,
            'origin_filter': origin or 'all',
            'panels': panels,
            'vision': vision,
            'simulation': simulation,
            'robot': robot,
            'dock': dock,
            'faults': all_faults,
            'maintenance': self.maintenance(),
            # Top-level alarm strictly reflects real device faults (never simulated!)
            'alarm': self._alarm_for_faults(device_faults),
            'simulated_alarm': self._alarm_for_faults(sim_faults),
            'connectivity': connectivity,
            'common_cause': detect_common_cause(panels),
            'simulation_present': sim_present,
            'hardware_actuation_enabled': False,
        }
