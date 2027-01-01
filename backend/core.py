"""SolarGuard event validator and durable SQLite state. Simulation is not measurement."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from backend.database import SCHEMA_VERSION, apply_migrations, utc_now
from backend.engines.anomaly import detect_common_cause, evaluate_panel_samples
from backend.engines.energy import summarize_energy
from backend.engines.fusion import fuse_evidence, record_decision
from backend.engines.predictive import analyze_predictive, build_cleaning_comparisons
from backend.engines.thresholds import load_thresholds, save_thresholds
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
    def __init__(self, path, evidence_dir=None):
        self.db_path = str(path)
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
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
            existing = self.connection.execute(
                'SELECT data_origin FROM devices WHERE node_id=?', (node_id,)
            ).fetchone()
            if existing and existing['data_origin'] != data_origin:
                self.connection.execute(
                    'INSERT INTO security_audit(event_type,actor,resource,outcome,detail,created_at) VALUES(?,?,?,?,?,?)',
                    ('device.enroll', actor, node_id, 'denied',
                     f'cross_origin_conflict existing={existing["data_origin"]} requested={data_origin}', stamp),
                )
                raise InvalidEvent(
                    f'Cannot overwrite {existing["data_origin"]} device registration with {data_origin}'
                )
            self.connection.execute(
                'INSERT INTO devices(node_id,device_class,data_origin,capabilities_json,firmware_rev,config_rev,active,enrolled_at,updated_at) '
                'VALUES(?,?,?,?,?,?,1,?,?) '
                'ON CONFLICT(node_id) DO UPDATE SET device_class=excluded.device_class, '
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

    def list_devices(self, origin=None):
        with self.lock:
            if origin and origin != 'all':
                rows = [dict(r) for r in self.connection.execute('SELECT * FROM devices WHERE data_origin=? ORDER BY node_id', (origin,)).fetchall()]
            else:
                rows = [dict(r) for r in self.connection.execute('SELECT * FROM devices ORDER BY node_id').fetchall()]
            origin_rows = self.connection.execute('SELECT * FROM device_origin_status').fetchall()
        by_node_origin = {}
        for orow in origin_rows:
            by_node_origin.setdefault(orow['node_id'], {})[orow['data_origin']] = {
                'last_seen': orow['last_seen'],
                'last_boot_id': orow['last_boot_id'],
                'last_seq': orow['last_seq'],
            }
        now_dt = dt.datetime.now(dt.timezone.utc)
        for r in rows:
            r['capabilities'] = json.loads(r.pop('capabilities_json', '[]'))
            r['connectivity'] = assess_connectivity(r.get('last_seen'), now_dt=now_dt)
            r['connectivity_by_origin'] = {
                orig: assess_connectivity(info['last_seen'], now_dt=now_dt)
                for orig, info in by_node_origin.get(r['node_id'], {}).items()
            }
        return rows

    def list_panels(self):
        with self.lock:
            return [dict(r) for r in self.connection.execute('SELECT * FROM panels ORDER BY panel_id').fetchall()]

    # ── Event Ingestion ───────────────────────────────────────────────────────
    def ingest_simulated_virtual(self, e):
        """Authorized simulation-only virtual-clock ingestion (NEVER relaxes real device validation)."""
        validate(e)
        if e['data_origin'] != 'simulated' or not e.get('sim_run_id'):
            raise InvalidEvent('Virtual-clock ingestion restricted strictly to simulated runs')
        return self.ingest(e, auth_context={'node_id': None, 'data_origin': 'simulated'}, _allow_virtual_clock=True)

    def ingest(self, e, auth_context=None, _allow_virtual_clock=False):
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
        sim_run_id = e.get('sim_run_id') if e['data_origin'] == 'simulated' else None
        run_scope = sim_run_id or ''
        with self.lock, self.connection:
            enforce_seq = (
                (sim_run_id and e['data_origin'] == 'simulated')
                or e['data_origin'] == 'device'
            )
            if enforce_seq:
                if (not _allow_virtual_clock) and sim_run_id and e['data_origin'] == 'simulated' and not clock_fresh(e):
                    raise InvalidEvent('Stale or unsynced fixture event')
                if e['data_origin'] == 'device' and e['time_quality'] == 'synced' and not clock_fresh(e, max_age_s=60, max_skew_s=10):
                    raise InvalidEvent('Stale or out-of-window device event')
                previous = self.connection.execute(
                    "SELECT MAX(seq) FROM events WHERE origin=? AND COALESCE(sim_run_id, '')=? AND node_id=? AND boot_id=?",
                    (e['data_origin'], run_scope, e['node_id'], e['boot_id']),
                ).fetchone()[0]
                if previous is not None and e['seq'] < previous:
                    duplicate = self.connection.execute(
                        "SELECT 1 FROM events WHERE origin=? AND COALESCE(sim_run_id, '')=? AND node_id=? AND boot_id=? AND seq=?",
                        (e['data_origin'], run_scope, e['node_id'], e['boot_id'], e['seq']),
                    ).fetchone()
                    if not duplicate:
                        raise InvalidEvent('Out-of-order event sequence')

            c = self.connection.execute(
                'INSERT OR IGNORE INTO events(node_id,boot_id,seq,message_type,panel_id,received_at,origin,sim_run_id,payload) VALUES(?,?,?,?,?,?,?,?,?)',
                (e['node_id'], e['boot_id'], e['seq'], e['message_type'], e.get('panel_id'), stamp, e['data_origin'], sim_run_id, json.dumps(e, allow_nan=False)),
            )
            inserted = c.rowcount == 1
            if inserted:
                # Track per-(node_id, data_origin) connectivity separately so simulated or
                # replay heartbeats NEVER overwrite a real device's last_seen/boot/seq state.
                self.connection.execute(
                    'INSERT INTO device_origin_status(node_id,data_origin,last_seen,last_boot_id,last_seq,updated_at) '
                    'VALUES(?,?,?,?,?,?) '
                    'ON CONFLICT(node_id,data_origin) DO UPDATE SET '
                    'last_seen=excluded.last_seen, last_boot_id=excluded.last_boot_id, '
                    'last_seq=excluded.last_seq, updated_at=excluded.updated_at',
                    (e['node_id'], e['data_origin'], stamp, e['boot_id'], e['seq'], stamp),
                )
                self.connection.execute(
                    'UPDATE devices SET last_seen=?, last_boot_id=?, last_seq=?, updated_at=? WHERE node_id=? AND data_origin=?',
                    (stamp, e['boot_id'], e['seq'], stamp, e['node_id'], e['data_origin']),
                )
            if inserted and e['message_type'] == 'panel.anomaly':
                fid = e.get('fault_id')
                code = e.get('fault_code', 'PERFORMANCE_ANOMALY')
                sev = e.get('severity', 'warning')
                if not isinstance(fid, str) or not 1 <= len(fid) <= 100 or not isinstance(code, str) or not 1 <= len(code) <= 60 or sev not in ('info', 'warning', 'critical'):
                    raise InvalidEvent('Invalid fault')
                existing = self.connection.execute(
                    'SELECT panel_id,origin,sim_run_id,code,severity,state,recurrence_count FROM faults WHERE fault_id=?',
                    (fid,),
                ).fetchone()
                if existing and (
                    existing['panel_id'], existing['origin'], existing['sim_run_id'] or '', existing['code'], existing['severity']
                ) != (e['panel_id'], e['data_origin'], run_scope, code, sev):
                    raise InvalidEvent('Conflicting fault identity')
                if existing:
                    new_count = (existing['recurrence_count'] or 1) + 1
                    if existing['state'] == 'resolved':
                        # Reopen recurring resolved fault so applicable alarms are restored!
                        self.connection.execute(
                            "UPDATE faults SET state='open', resolved_at=NULL, last_seen=?, updated_at=?, recurrence_count=? WHERE fault_id=?",
                            (stamp, stamp, new_count, fid),
                        )
                        self.connection.execute(
                            'INSERT INTO fault_audit(fault_id,from_state,to_state,actor,reason,created_at) VALUES(?,?,?,?,?,?)',
                            (fid, 'resolved', 'recurred', e['node_id'], f'{code} (count={new_count})', stamp),
                        )
                        self.connection.execute(
                            'INSERT INTO fault_audit(fault_id,from_state,to_state,actor,reason,created_at) VALUES(?,?,?,?,?,?)',
                            (fid, 'recurred', 'open', e['node_id'], f'reopened_on_recurrence (count={new_count})', stamp),
                        )
                        self.connection.execute(
                            "UPDATE notifications SET state='open', ack_at=NULL, ack_by=NULL, message=? WHERE dedup_key=?",
                            (f'Fault {fid} recurred on {e["panel_id"]} (count={new_count})', f'fault:{fid}'),
                        )
                    else:
                        self.connection.execute(
                            'UPDATE faults SET last_seen=?, updated_at=?, recurrence_count=? WHERE fault_id=?',
                            (stamp, stamp, new_count, fid),
                        )
                else:
                    self.connection.execute(
                        'INSERT INTO faults(fault_id,panel_id,code,severity,state,first_seen,last_seen,origin,sim_run_id,event_id,updated_at,recurrence_count) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,1)',
                        (fid, e['panel_id'], code, sev, 'open', stamp, stamp, e['data_origin'], sim_run_id, e.get('event_id'), stamp),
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
    def recent(self, kind=None, limit=120, origin=None, offset=0, since=None, until=None):
        limit = max(1, min(2000, int(limit)))
        offset = max(0, int(offset))
        clauses, params = [], []
        if kind:
            clauses.append('message_type=?')
            params.append(kind)
        if origin and origin != 'all':
            clauses.append('origin=?')
            params.append(origin)
        if since:
            clauses.append('received_at>=?')
            params.append(since)
        if until:
            clauses.append('received_at<=?')
            params.append(until)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.extend([limit, offset])
        with self.lock:
            rows = self.connection.execute(f'SELECT * FROM events{where} ORDER BY id DESC LIMIT ? OFFSET ?', params)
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
                        vision_class='unknown', score=None, model_version=None, data_origin='device',
                        config_rev=None, sim_run_id=None):
        ev_id = 'EVID-' + uuid.uuid4().hex[:16]
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO evidence_items(evidence_id,panel_id,event_id,storage_key,sha256,mime_type,size_bytes,'
                'width,height,roi_id,quality,vision_class,score,model_version,data_origin,config_rev,sim_run_id,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    ev_id, panel_id, event_id, meta.get('storage_key'), meta.get('sha256'),
                    meta.get('mime_type'), meta.get('size_bytes'), meta.get('width'), meta.get('height'),
                    roi_id, quality, vision_class, score, model_version, data_origin, config_rev, sim_run_id, stamp,
                ),
            )
        return {'evidence_id': ev_id, 'panel_id': panel_id, 'sha256': meta.get('sha256'),
                'width': meta.get('width'), 'height': meta.get('height'),
                'storage_key': meta.get('storage_key'), 'quality': quality, 'data_origin': data_origin,
                'config_rev': config_rev, 'sim_run_id': sim_run_id, 'created_at': stamp}

    def list_evidence(self, panel_id=None, origin=None, limit=100):
        limit = max(1, min(500, int(limit)))
        clauses, params = [], []
        if panel_id:
            clauses.append('panel_id=?')
            params.append(panel_id)
        if origin and origin != 'all':
            clauses.append('data_origin=?')
            params.append(origin)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(limit)
        with self.lock:
            return [dict(r) for r in self.connection.execute(f'SELECT * FROM evidence_items{where} ORDER BY created_at DESC LIMIT ?', params).fetchall()]

    def review_evidence(self, evidence_id, vision_class, quality='valid', reviewer='operator'):
        """Explicitly record a human inspection label on a stored evidence item."""
        valid_classes = ('visible_soiling', 'visible_debris', 'shade', 'shading', 'obstruction', 'visible_damage', 'apparently_clean', 'unknown')
        if vision_class not in valid_classes:
            raise InvalidEvent('Invalid vision_class')
        if quality not in ('valid', 'invalid', 'stale', 'unknown'):
            raise InvalidEvent('Invalid quality')
        stamp = utc()
        with self.lock, self.connection:
            c = self.connection.execute(
                'UPDATE evidence_items SET vision_class=?, quality=?, reviewed_by=?, reviewed_at=? WHERE evidence_id=?',
                (vision_class, quality, reviewer, stamp, evidence_id),
            )
            if c.rowcount == 0:
                raise InvalidEvent('Evidence item not found')
            row = dict(self.connection.execute('SELECT * FROM evidence_items WHERE evidence_id=?', (evidence_id,)).fetchone())
        self.log_security('evidence.review', 'allowed', actor=reviewer, resource=evidence_id, detail=f'class={vision_class} quality={quality}')
        return row

    def get_evidence(self, evidence_id):
        with self.lock:
            row = self.connection.execute('SELECT * FROM evidence_items WHERE evidence_id=?', (evidence_id,)).fetchone()
            return dict(row) if row else None

    def _verify_stored_evidence(self, panel_id, origin, evidence_id=None, event_id=None,
                                expected_config_rev=None, max_age_seconds=120, require_persisted_file=False):
        """Strictly verify stored evidence: event_id, config_rev, ROI, freshness, origin, hash & persisted bytes (E0.7)."""
        if not evidence_id:
            return None, False, 'NO_STORED_EVIDENCE_ID'
        row = self.connection.execute('SELECT * FROM evidence_items WHERE evidence_id=?', (evidence_id,)).fetchone()
        if not row:
            return None, False, 'EVIDENCE_NOT_FOUND'
        if row['panel_id'] != panel_id:
            return None, False, 'EVIDENCE_PANEL_MISMATCH'
        if row['data_origin'] != origin:
            return None, False, 'EVIDENCE_ORIGIN_MISMATCH'
        if not event_id or not row['event_id']:
            return dict(row), False, 'MISSING_EVENT_BINDING'
        if row['event_id'] != event_id:
            return dict(row), False, 'EVIDENCE_EVENT_MISMATCH'
        if not expected_config_rev or not row['config_rev']:
            return dict(row), False, 'MISSING_CONFIG_REV'
        if row['config_rev'] != expected_config_rev:
            return dict(row), False, 'EVIDENCE_CONFIG_REV_MISMATCH'
        if not row['roi_id'] or row['roi_id'] != f'{panel_id}-ROI':
            return dict(row), False, 'EVIDENCE_ROI_MISMATCH'
        if row['quality'] != 'valid':
            return dict(row), False, f'EVIDENCE_QUALITY_{str(row["quality"]).upper()}'
        if not row['storage_key'] or not isinstance(row['sha256'], str) or len(row['sha256']) != 64:
            return dict(row), False, 'EVIDENCE_METADATA_INCOMPLETE'
        if origin == 'device' or self.evidence_dir is not None or require_persisted_file:
            if self.evidence_dir is None:
                return dict(row), False, 'EVIDENCE_FILE_MISSING'
            fpath = (self.evidence_dir / row['storage_key']).resolve()
            if fpath.parent != self.evidence_dir.resolve() or not fpath.is_file():
                return dict(row), False, 'EVIDENCE_FILE_MISSING'
            actual_sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
            if actual_sha.lower() != row['sha256'].lower():
                return dict(row), False, 'EVIDENCE_HASH_MISMATCH'
        # Enforce capture freshness
        try:
            age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row['created_at'].replace('Z', '+00:00'))).total_seconds()
            if age < -5 or age > max_age_seconds:
                return dict(row), False, 'EVIDENCE_STALE'
        except (ValueError, TypeError, AttributeError):
            return dict(row), False, 'EVIDENCE_INVALID_TIMESTAMP'
        human_reviewed = bool(row['reviewed_by'] and row['reviewed_at'])
        model_evaluated = False
        if row['model_version']:
            mrow = self.connection.execute(
                "SELECT status FROM model_registry WHERE version=? AND status='evaluated'",
                (row['model_version'],),
            ).fetchone()
            model_evaluated = mrow is not None
        if not (human_reviewed or model_evaluated):
            return dict(row), False, 'UNVERIFIED_MODEL_OR_NO_HUMAN_REVIEW'
        ev = {
            'evidence_id': row['evidence_id'],
            'class': row['vision_class'] or 'unknown',
            'quality': row['quality'],
            'model_version': row['model_version'],
            'reviewed_by': row['reviewed_by'],
        }
        return ev, True, 'HUMAN_REVIEWED' if human_reviewed else 'EVALUATED_MODEL'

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

    def run_fusion(self, panel_id, origin='device', event_id=None, evidence_id=None,
                   expected_config_rev=None, vision_event=None):
        if panel_id not in PANELS:
            raise InvalidEvent('Unknown panel_id')
        if origin not in ('device', 'simulated', 'replay'):
            raise InvalidEvent('Invalid origin')
        rows = self.recent('panel.telemetry', limit=10, origin=origin)
        panel_samples = [json.loads(r['payload']) for r in reversed(rows) if r['panel_id'] == panel_id]
        with self.lock:
            thr = load_thresholds(self.connection)
        diag = evaluate_panel_samples(
            panel_samples,
            low_perf_ratio=thr['low_perf_ratio'],
            min_light=thr['min_light_threshold'],
            persistence=thr['persistence_samples'],
            recovery_ratio=thr['recovery_perf_ratio'],
            critical_ratio=thr['critical_perf_ratio'],
            temp_warning_c=thr['temp_warning_c'],
        )
        latest_all = self._latest_panels_by_origin(origin)
        common = detect_common_cause(latest_all, drop_ratio=thr['low_perf_ratio'])
        with self.lock, self.connection:
            if vision_event is not None and not evidence_id:
                # Never trust arbitrary inline vision metadata as a confirmed inspection!
                verified_ev, trusted, trust_reason = None, False, 'UNTRUSTED_INLINE_VISION'
            else:
                verified_ev, trusted, trust_reason = self._verify_stored_evidence(
                    panel_id=panel_id,
                    origin=origin,
                    evidence_id=evidence_id,
                    event_id=event_id,
                    expected_config_rev=expected_config_rev,
                )
            has_crit = self.connection.execute(
                "SELECT 1 FROM faults WHERE origin=? AND severity='critical' AND state!='resolved'", (origin,)
            ).fetchone() is not None
            recent_fault_count = self.connection.execute(
                'SELECT COUNT(*) FROM faults WHERE origin=? AND panel_id=?', (origin, panel_id)
            ).fetchone()[0]
            last_clean_failed = False
            if origin == 'simulated':
                row_j = self.connection.execute(
                    "SELECT state, reason FROM sim_jobs WHERE panel_id=? ORDER BY updated_at DESC LIMIT 1",
                    (panel_id,),
                ).fetchone()
                last_clean_failed = bool(row_j and row_j['reason'] == 'RECOVERY_NOT_CONFIRMED')
            data_qual = panel_samples[-1]['quality'] if panel_samples else 'unknown'
            decision = fuse_evidence(
                panel_id=panel_id,
                electrical_status=diag['status'],
                vision_event=verified_ev,
                data_quality=data_qual,
                common_cause=common['detected'],
                critical_fault=has_crit,
                data_origin=origin,
                event_id=event_id,
                vision_trusted=trusted,
                vision_trust_reason=trust_reason,
                recent_fault_count=recent_fault_count,
                last_clean_failed=last_clean_failed,
            )
            record_decision(self.connection, decision)
        return {'diagnostics': diag, 'common_cause': common, 'decision': decision}

    def energy_summary(self, origin='device', bucket='daily', limit=2000, sim_run_id=None):
        with self.lock:
            return summarize_energy(self.connection, origin=origin, bucket=bucket, limit=limit, sim_run_id=sim_run_id)

    def get_thresholds(self):
        with self.lock:
            return load_thresholds(self.connection)

    def update_thresholds(self, updates, actor='operator'):
        with self.lock, self.connection:
            saved = save_thresholds(self.connection, updates, actor=actor)
        self.log_security('thresholds.update', 'allowed', actor=actor, resource='threshold_config')
        return saved

    def cleaning_comparisons(self, origin='device', sim_run_id=None, limit=30):
        with self.lock:
            return build_cleaning_comparisons(self.connection, origin=origin, sim_run_id=sim_run_id, limit=limit)

    def predictive_summary(self, origin='device', sim_run_id=None, limit=600):
        with self.lock:
            thr = load_thresholds(self.connection)
            return analyze_predictive(
                self.connection, origin=origin, sim_run_id=sim_run_id,
                limit=limit, evidence_dir=self.evidence_dir, thresholds=thr,
            )

    def models(self):
        with self.lock:
            return list_models(self.connection)

    # ── v0.5.1 Secure Evidence Inference & Model Lifecycle ────────────────────
    def verify_evidence_for_inference(self, evidence_id, panel_id, data_origin='device',
                                      expected_config_rev=None, sim_run_id=None, max_age_seconds=120):
        """Verify stored evidence identity, disk SHA-256, ROI, config_rev, origin, sim_run_id & freshness."""
        with self.lock:
            row = self.connection.execute('SELECT * FROM evidence_items WHERE evidence_id=?', (evidence_id,)).fetchone()
        if not row:
            return None, None, 'EVIDENCE_NOT_FOUND'
        rec = dict(row)
        if rec['panel_id'] != panel_id:
            return rec, None, 'EVIDENCE_PANEL_MISMATCH'
        if rec['data_origin'] != data_origin:
            return rec, None, 'EVIDENCE_ORIGIN_MISMATCH'
        if data_origin == 'simulated' and rec.get('sim_run_id') != sim_run_id:
            return rec, None, 'EVIDENCE_SIM_RUN_MISMATCH'
        if rec.get('roi_id') != f'{panel_id}-ROI':
            return rec, None, 'EVIDENCE_ROI_MISMATCH'
        if expected_config_rev and rec.get('config_rev') != expected_config_rev:
            return rec, None, 'EVIDENCE_CONFIG_REV_MISMATCH'
        try:
            ts = dt.datetime.fromisoformat(str(rec['created_at']).replace('Z', '+00:00'))
            age = (dt.datetime.now(dt.timezone.utc) - ts).total_seconds()
            if age < -5 or age > max_age_seconds:
                return rec, None, 'EVIDENCE_STALE'
        except (ValueError, TypeError):
            return rec, None, 'EVIDENCE_INVALID_TIMESTAMP'
        if not self.evidence_dir or not rec.get('storage_key') or not rec.get('sha256'):
            return rec, None, 'EVIDENCE_FILE_MISSING'
        fpath = (self.evidence_dir / rec['storage_key']).resolve()
        if fpath.parent != self.evidence_dir.resolve() or not fpath.is_file():
            return rec, None, 'EVIDENCE_FILE_MISSING'
        raw = fpath.read_bytes()
        if hashlib.sha256(raw).hexdigest().lower() != str(rec['sha256']).lower():
            return rec, None, 'EVIDENCE_HASH_MISMATCH'
        return rec, raw, None

    def register_vision_model(self, model_id, version, artifact_path, sha256, dataset_id=None,
                              eval_metrics=None, notes='', actor='admin', models_dir=None):
        """Register an evaluated, SHA-256-verified real-image JSON prototype model (inactive by default)."""
        from ai.baseline_cv import PREPROCESS_VERSION, load_verified_json_artifact
        if not model_id or not version:
            raise InvalidEvent('model_id and version are required')
        if not models_dir:
            raise InvalidEvent('MODELS_DIR_NOT_CONFIGURED')
        base = Path(models_dir).resolve()
        ap = Path(artifact_path).resolve()
        if not ap.is_relative_to(base):
            raise InvalidEvent('MODEL_PATH_OUTSIDE_MODELS_DIR')
        # Require genuine held-out real-image test evaluation before registering as evaluated
        ev = eval_metrics if isinstance(eval_metrics, dict) else {}
        macro_f1 = ev.get('macro_f1')
        sample_count = ev.get('sample_count')
        if (
            ev.get('split') != 'test'
            or ev.get('data_origin') != 'real_image'
            or isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count < 1
            or isinstance(macro_f1, bool) or not isinstance(macro_f1, (int, float))
            or not (0.0 <= float(macro_f1) <= 1.0)
        ):
            raise InvalidEvent('HELD_OUT_EVALUATION_REQUIRED')
        artifact = load_verified_json_artifact(ap, sha256)
        if artifact.get('debug_nonreal') or artifact.get('data_origin') != 'real_image':
            raise InvalidEvent('NONREAL_ARTIFACT_FORBIDDEN_FOR_EVALUATED')
        if artifact.get('preprocess_version') != PREPROCESS_VERSION:
            raise InvalidEvent('PREPROCESS_VERSION_MISMATCH')
        metrics = dict(eval_metrics or {})
        metrics.update({
            'artifact_path': str(ap),
            'sha256': sha256.lower(),
            'preprocess_version': PREPROCESS_VERSION,
            'data_origin': 'real_image',
        })
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT OR REPLACE INTO model_registry(model_id,version,kind,dataset_id,status,metrics_json,notes,is_active,created_at) '
                'VALUES(?,?,?,?,?,?,?,0,?)',
                (model_id, version, 'vision', dataset_id, 'evaluated', json.dumps(metrics), notes, stamp),
            )
            self.connection.execute(
                'INSERT INTO model_audit(model_id,version,action,actor,detail,created_at) VALUES(?,?,?,?,?,?)',
                (model_id, version, 'register', actor, f'sha256={sha256[:12]}', stamp),
            )
        self.log_security('model.register', 'allowed', actor=actor, resource=f'{model_id}:{version}', detail=f'sha256={sha256[:12]}')
        return {'model_id': model_id, 'version': version, 'status': 'evaluated', 'is_active': False, 'sha256': sha256.lower()}

    def activate_vision_model(self, model_id, version, actor='admin'):
        """Atomically activate an evaluated vision model, recording prior active version for rollback."""
        stamp = utc()
        with self.lock, self.connection:
            target = self.connection.execute(
                "SELECT * FROM model_registry WHERE model_id=? AND version=? AND kind='vision' AND status='evaluated'",
                (model_id, version),
            ).fetchone()
            if not target:
                raise InvalidEvent('EVALUATED_MODEL_NOT_FOUND')
            prev = self.connection.execute(
                "SELECT version FROM model_registry WHERE model_id=? AND kind='vision' AND is_active=1",
                (model_id,),
            ).fetchall()
            for p in prev:
                if p['version'] != version:
                    self.connection.execute(
                        'UPDATE model_registry SET is_active=0 WHERE model_id=? AND version=?',
                        (model_id, p['version']),
                    )
                    self.connection.execute(
                        'INSERT INTO model_audit(model_id,version,action,actor,detail,created_at) VALUES(?,?,?,?,?,?)',
                        (model_id, p['version'], 'deactivate', actor, f'replaced_by={version}', stamp),
                    )
            self.connection.execute(
                'UPDATE model_registry SET is_active=1, activated_at=?, activated_by=? WHERE model_id=? AND version=?',
                (stamp, actor, model_id, version),
            )
            self.connection.execute(
                'INSERT INTO model_audit(model_id,version,action,actor,detail,created_at) VALUES(?,?,?,?,?,?)',
                (model_id, version, 'activate', actor, 'active', stamp),
            )
        self.log_security('model.activate', 'allowed', actor=actor, resource=f'{model_id}:{version}')
        return {'model_id': model_id, 'version': version, 'is_active': True, 'activated_at': stamp}

    def rollback_vision_model(self, model_id, actor='admin'):
        """Atomically roll back to the most recently deactivated evaluated vision model."""
        stamp = utc()
        with self.lock, self.connection:
            prev_row = self.connection.execute(
                "SELECT version FROM model_audit WHERE model_id=? AND action='deactivate' ORDER BY id DESC LIMIT 1",
                (model_id,),
            ).fetchone()
            if not prev_row:
                raise InvalidEvent('NO_PREVIOUS_MODEL_FOR_ROLLBACK')
            target_ver = prev_row['version']
            exists = self.connection.execute(
                "SELECT 1 FROM model_registry WHERE model_id=? AND version=? AND status='evaluated'",
                (model_id, target_ver),
            ).fetchone()
            if not exists:
                raise InvalidEvent('PREVIOUS_MODEL_UNAVAILABLE')
            self.connection.execute('UPDATE model_registry SET is_active=0 WHERE model_id=?', (model_id,))
            self.connection.execute(
                'UPDATE model_registry SET is_active=1, activated_at=?, activated_by=? WHERE model_id=? AND version=?',
                (stamp, actor, model_id, target_ver),
            )
            self.connection.execute(
                'INSERT INTO model_audit(model_id,version,action,actor,detail,created_at) VALUES(?,?,?,?,?,?)',
                (model_id, target_ver, 'rollback', actor, 'restored', stamp),
            )
        self.log_security('model.rollback', 'allowed', actor=actor, resource=f'{model_id}:{target_ver}')
        return {'model_id': model_id, 'version': target_ver, 'is_active': True, 'rolled_back_at': stamp}

    def get_active_vision_model(self, model_id=None):
        with self.lock:
            if model_id:
                row = self.connection.execute(
                    "SELECT * FROM model_registry WHERE model_id=? AND kind='vision' AND status='evaluated' AND is_active=1 LIMIT 1",
                    (model_id,),
                ).fetchone()
            else:
                row = self.connection.execute(
                    "SELECT * FROM model_registry WHERE kind='vision' AND status='evaluated' AND is_active=1 ORDER BY activated_at DESC LIMIT 1"
                ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            meta = json.loads(d.get('metrics_json') or '{}')
        except ValueError:
            meta = {}
        d['artifact_path'] = meta.get('artifact_path')
        d['sha256'] = meta.get('sha256')
        return d

    def record_inference(self, result, evidence_id=None, event_id=None, config_rev=None,
                         data_origin='device', sim_run_id=None, model_id=None, actor='system'):
        inf_id = 'INF-' + uuid.uuid4().hex[:16]
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO ai_inferences(inference_id,evidence_id,panel_id,event_id,config_rev,data_origin,'
                'sim_run_id,model_id,model_version,artifact_sha256,vision_class,quality,uncertainty,distance,'
                'inference_ms,reason_codes_json,actor,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    inf_id, evidence_id, result.get('panel_id') or 'unknown', event_id, config_rev,
                    data_origin, sim_run_id, model_id, result.get('model_version'), result.get('artifact_sha256'),
                    result.get('class', 'unknown'), result.get('quality', 'unknown'),
                    result.get('uncertainty', 'high'), result.get('distance'), result.get('inference_ms'),
                    json.dumps(result.get('reason_codes', [])), actor, stamp,
                ),
            )
            if evidence_id and result.get('quality') == 'valid' and result.get('class') != 'unknown':
                self.connection.execute(
                    'UPDATE evidence_items SET vision_class=?, quality=?, model_version=?, score=NULL WHERE evidence_id=?',
                    (result['class'], 'valid', result.get('model_version'), evidence_id),
                )
        out = dict(result)
        out['inference_id'] = inf_id
        return out

    def list_inferences(self, panel_id=None, origin=None, limit=100):
        limit = max(1, min(500, int(limit)))
        clauses, params = [], []
        if panel_id:
            clauses.append('panel_id=?')
            params.append(panel_id)
        if origin and origin != 'all':
            clauses.append('data_origin=?')
            params.append(origin)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(limit)
        with self.lock:
            rows = self.connection.execute(f'SELECT * FROM ai_inferences{where} ORDER BY created_at DESC LIMIT ?', params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['reason_codes'] = json.loads(d.pop('reason_codes_json', '[]'))
            out.append(d)
        return out

    def list_model_audit(self, model_id=None, limit=100):
        limit = max(1, min(500, int(limit)))
        with self.lock:
            if model_id:
                rows = self.connection.execute('SELECT * FROM model_audit WHERE model_id=? ORDER BY id DESC LIMIT ?', (model_id, limit)).fetchall()
            else:
                rows = self.connection.execute('SELECT * FROM model_audit ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]

    def simulation(self, run_id=None):
        with self.lock, self.connection:
            return self.workflow.snapshot(run_id=run_id)

    # ── Simulation Lab Persistence ────────────────────────────────────────────
    def save_sim_lab_run(self, run_id, scenario, seed, state, virtual_time_utc, step_index,
                         total_steps, config, checkpoint=None, result=None, ground_truth=None):
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO sim_lab_runs(run_id,scenario,seed,state,virtual_time_utc,step_index,total_steps,'
                'config_json,checkpoint_json,result_json,ground_truth_json,created_at,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(run_id) DO UPDATE SET state=excluded.state, virtual_time_utc=excluded.virtual_time_utc, '
                'step_index=excluded.step_index, total_steps=excluded.total_steps, '
                'checkpoint_json=excluded.checkpoint_json, result_json=excluded.result_json, '
                'ground_truth_json=excluded.ground_truth_json, updated_at=excluded.updated_at',
                (
                    run_id, scenario, int(seed), state, virtual_time_utc, int(step_index), int(total_steps),
                    json.dumps(config),
                    json.dumps(checkpoint) if checkpoint is not None else None,
                    json.dumps(result) if result is not None else None,
                    json.dumps(ground_truth) if ground_truth is not None else None,
                    stamp, stamp,
                ),
            )

    def list_sim_lab_runs(self, limit=50):
        limit = max(1, min(200, int(limit)))
        with self.lock:
            rows = self.connection.execute(
                'SELECT run_id,scenario,seed,state,virtual_time_utc,step_index,total_steps,config_json,result_json,created_at,updated_at '
                'FROM sim_lab_runs ORDER BY updated_at DESC LIMIT ?',
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['config'] = json.loads(d.pop('config_json'))
            d['result'] = json.loads(d.pop('result_json') or 'null')
            out.append(d)
        return out

    def get_sim_lab_run(self, run_id, include_ground_truth=False, include_checkpoint=False):
        with self.lock:
            row = self.connection.execute('SELECT * FROM sim_lab_runs WHERE run_id=?', (run_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d['config'] = json.loads(d.pop('config_json'))
        ckpt = json.loads(d.pop('checkpoint_json') or 'null')
        d['result'] = json.loads(d.pop('result_json') or 'null')
        gt = json.loads(d.pop('ground_truth_json') or 'null')
        if include_checkpoint:
            d['checkpoint'] = ckpt
        if include_ground_truth:
            d['ground_truth'] = gt
        return d

    def save_benchmark(self, report):
        bench_id = 'BENCH-' + uuid.uuid4().hex[:12]
        stamp = utc()
        with self.lock, self.connection:
            self.connection.execute(
                'INSERT INTO sim_benchmarks(bench_id,created_at,scenarios_json,seeds_json,policies_json,report_json) '
                'VALUES(?,?,?,?,?,?)',
                (
                    bench_id, stamp,
                    json.dumps(report['assumptions']['scenarios']),
                    json.dumps(report['assumptions']['seeds']),
                    json.dumps(report['assumptions']['policies']),
                    json.dumps(report),
                ),
            )
        return {'bench_id': bench_id, 'created_at': stamp, **report}

    def list_benchmarks(self, limit=25):
        limit = max(1, min(100, int(limit)))
        with self.lock:
            rows = self.connection.execute(
                'SELECT bench_id,created_at,scenarios_json,seeds_json,policies_json FROM sim_benchmarks ORDER BY created_at DESC LIMIT ?',
                (limit,),
            ).fetchall()
        return [
            {
                'bench_id': r['bench_id'],
                'created_at': r['created_at'],
                'scenarios': json.loads(r['scenarios_json']),
                'seeds': json.loads(r['seeds_json']),
                'policies': json.loads(r['policies_json']),
            }
            for r in rows
        ]

    def get_benchmark(self, bench_id):
        with self.lock:
            row = self.connection.execute('SELECT * FROM sim_benchmarks WHERE bench_id=?', (bench_id,)).fetchone()
        if not row:
            return None
        return {'bench_id': row['bench_id'], 'created_at': row['created_at'], **json.loads(row['report_json'])}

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

    def _view_for_origin(self, single_origin, now_dt):
        panels = self._latest_panels_by_origin(origin=single_origin)
        vision = self._latest_event('vision.inspect.result', origin=single_origin)
        robot = self._latest_event('robot.status', origin=single_origin)
        dock = self._latest_event('dock.status', origin=single_origin)
        origin_faults = self.faults(origin=single_origin)
        return {
            'origin': single_origin,
            'panels': panels,
            'vision': vision,
            'robot': robot,
            'dock': dock,
            'faults': origin_faults,
            'alarm': self._alarm_for_faults(origin_faults),
            'connectivity': {
                'panels': {p: assess_connectivity(panels[p]['received_at'] if panels[p] else None, now_dt=now_dt) for p in PANELS},
                'robot': assess_connectivity(robot['received_at'] if robot else None, now_dt=now_dt),
                'dock': assess_connectivity(dock['received_at'] if dock else None, now_dt=now_dt),
                'vision': assess_connectivity(vision['received_at'] if vision else None, now_dt=now_dt),
            },
            'common_cause': detect_common_cause(panels),
        }

    def overview(self, origin=None):
        """Return system overview defaulting strictly to `device` provenance.

        Simulated or replay events NEVER overwrite default real-device operational views.
        When `origin='all'` is requested explicitly, provenance is partitioned under
        `by_origin` rather than silently merged.
        """
        now_dt = dt.datetime.now(dt.timezone.utc)
        effective = origin or 'device'
        simulation = self.simulation()
        sim_view = self._view_for_origin('simulated', now_dt)
        device_view = self._view_for_origin('device', now_dt)

        primary = device_view if effective == 'all' else self._view_for_origin(effective, now_dt)
        sim_present = any(
            (
                self.connection.execute("SELECT 1 FROM events WHERE origin='simulated' LIMIT 1").fetchone(),
                bool(sim_view['faults']),
                bool(simulation['jobs']),
            )
        )

        result = {
            'now': utc(),
            'schema_version': SCHEMA_VERSION,
            'origin_filter': effective,
            'panels': primary['panels'],
            'vision': primary['vision'],
            'simulation': simulation,
            'robot': primary['robot'],
            'dock': primary['dock'],
            'faults': primary['faults'],
            'maintenance': self.maintenance(),
            'alarm': device_view['alarm'],
            'simulated_alarm': sim_view['alarm'],
            'connectivity': primary['connectivity'],
            'common_cause': primary['common_cause'],
            'simulation_present': sim_present,
            'hardware_actuation_enabled': False,
        }
        if effective == 'all':
            result['by_origin'] = {
                'device': device_view,
                'simulated': sim_view,
                'replay': self._view_for_origin('replay', now_dt),
            }
        return result
