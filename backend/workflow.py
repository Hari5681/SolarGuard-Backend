"""Persistent, simulation-only job policy. No physical command transport."""
import datetime as dt
import json
import uuid
from backend.engines.quality import PRODUCERS, parse_utc

CONFIG = 'SIM-LAYOUT-1'
ACTIVE = ('requested', 'accepted', 'running', 'returning', 'verifying')


def now():
    return dt.datetime.now(dt.timezone.utc)


def clock_fresh(e, max_age_s=15, max_skew_s=2):
    try:
        delta = (now() - parse_utc(e['source_time_utc'])).total_seconds()
        return e['time_quality'] == 'synced' and -max_skew_s <= delta <= max_age_s
    except (TypeError, ValueError, AttributeError, KeyError):
        return False


def fresh(e):
    return e.get('quality') == 'valid' and clock_fresh(e)


class Workflow:
    def __init__(self, db):
        self.db = db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sim_jobs(
            job_id TEXT PRIMARY KEY, run_id TEXT, fault_id TEXT UNIQUE, panel_id TEXT,
            state TEXT, reason TEXT, created_at TEXT, expires_at TEXT, updated_at TEXT,
            before_json TEXT, after_json TEXT);
        CREATE TABLE IF NOT EXISTS sim_audit(
            id INTEGER PRIMARY KEY, run_id TEXT, fault_id TEXT, job_id TEXT,
            state TEXT, reason TEXT, created_at TEXT);
        """)

    def latest(self, run, kind, panel=None, limit=1):
        sql = """SELECT payload,received_at FROM events WHERE origin='simulated'
            AND message_type=? AND json_extract(payload,'$.sim_run_id')=?"""
        args = [kind, run]
        if panel:
            sql += ' AND panel_id=?'
            args.append(panel)
        return [dict(json.loads(r['payload']), received_at=r['received_at'])
                for r in self.db.execute(sql + ' ORDER BY id DESC LIMIT ?', (*args, limit))]

    def one(self, run, kind, panel=None):
        return next(iter(self.latest(run, kind, panel)), {})

    def valid(self, e):
        try:
            recv_age = (now() - parse_utc(e['received_at'])).total_seconds()
        except (TypeError, ValueError, KeyError):
            return False
        return fresh(e) and 0 <= recv_age <= 15

    def active(self, run=None):
        if run:
            return self.db.execute(
                'SELECT * FROM sim_jobs WHERE run_id=? AND state IN (?,?,?,?,?)',
                (run, *ACTIVE),
            ).fetchall()
        return self.db.execute('SELECT * FROM sim_jobs WHERE state IN (?,?,?,?,?)', ACTIVE).fetchall()

    def audit(self, run, fault, job, state, reason):
        self.db.execute(
            'INSERT INTO sim_audit(run_id,fault_id,job_id,state,reason,created_at) VALUES(?,?,?,?,?,?)',
            (run, fault, job, state, reason, now().isoformat()),
        )

    def change(self, j, state, reason, after=None):
        stamp = now().isoformat()
        self.db.execute(
            'UPDATE sim_jobs SET state=?,reason=?,updated_at=?,after_json=COALESCE(?,after_json) WHERE job_id=?',
            (state, reason, stamp, json.dumps(after) if after else None, j['job_id']),
        )
        self.audit(j['run_id'], j['fault_id'], j['job_id'], state, reason)
        if state == 'verified':
            self.db.execute(
                "UPDATE faults SET state='resolved', resolved_at=?, updated_at=? WHERE fault_id=? AND origin='simulated'",
                (stamp, stamp, j['fault_id']),
            )

    def expire(self):
        for j in self.active():
            if now() >= parse_utc(j['expires_at']):
                self.change(j, 'escalated', 'EXPIRED_RECONCILIATION_REQUIRED')

    def critical(self, run=None):
        # Strictly scoped to simulated origin (and specific sim_run_id when provided)
        # so simulation never contaminates real device alarms or unrelated simulation runs.
        if run:
            return self.db.execute(
                """SELECT 1 FROM faults f
                WHERE f.origin='simulated' AND f.severity='critical' AND f.state!='resolved'
                AND EXISTS (
                    SELECT 1 FROM events e
                    WHERE e.message_type='panel.anomaly'
                    AND json_extract(e.payload, '$.fault_id') = f.fault_id
                    AND json_extract(e.payload, '$.sim_run_id') = ?
                )""",
                (run,),
            ).fetchone()
        return self.db.execute(
            "SELECT 1 FROM faults WHERE origin='simulated' AND severity='critical' AND state!='resolved'"
        ).fetchone()

    def safety(self, run, docked):
        r, d = self.one(run, 'robot.status'), self.one(run, 'dock.status')
        if self.critical(run):
            return 'CRITICAL_FAULT'
        if not self.valid(r) or not self.valid(d):
            return 'STALE_DEVICE_STATUS'
        if r.get('obstacle') is not False or r.get('stop_active') is not False or r.get('position_valid') is not True:
            return 'ROBOT_INTERLOCK'
        soc = r.get('battery_soc')
        if type(soc) not in (int, float) or not 40 <= soc <= 100:
            return 'LOW_OR_UNKNOWN_RESERVE'
        if d.get('charge_allowed') is not False:
            return 'CHARGING_INTERLOCK'
        if docked:
            if r.get('state') != 'docked' or d.get('contact_confirmed') is not True or d.get('motion_disabled') is not True:
                return 'DOCK_NOT_CONFIRMED'
        elif d.get('contact_confirmed') is not False or d.get('motion_disabled') is not False:
            return 'MOTION_INTERLOCK'
        return None

    def samples(self, run, panel, job=None):
        rows = self.latest(run, 'panel.telemetry', panel, 3)
        keys = ('power_w', 'expected_power_w', 'reference_light_value', 'panel_temp_c')
        if len(rows) != 3:
            return None
        for e in rows:
            if not self.valid(e) or e.get('config_rev') != CONFIG:
                return None
            if job and (
                e.get('job_id') != job['job_id']
                or parse_utc(e['source_time_utc']) <= parse_utc(job['updated_at'])
            ):
                return None
            if (e.get('load_id') != 'SIM-LOAD' or e.get('calibration_id') != 'SIM-NOT-CALIBRATED'
                    or e.get('shadow_state') != 'clear' or e.get('reference_light_unit') != 'relative_uncalibrated'):
                return None
            if any(type(e.get(k)) not in (int, float) for k in keys):
                return None
            if e['expected_power_w'] <= 0 or e['reference_light_value'] <= 0:
                return None
        return {k: sum(e[k] for e in rows) / 3 for k in keys}

    def evidence(self, e, label):
        return (
            fresh(e) and e.get('class') == label and e.get('config_rev') == CONFIG
            and e.get('roi_id') == e['panel_id'] + '-ROI' and e.get('identity_confirmed') is True
            and e.get('model_version') == 'SIM-FIXTURE-NO-MODEL'
            and isinstance(e.get('evidence_id'), str) and e['evidence_id'].startswith('SIM-')
        )

    def dispatch(self, e):
        run, panel, fid = e['sim_run_id'], e['panel_id'], e.get('event_id')
        if not isinstance(fid, str) or not fid:
            return
        if self.db.execute('SELECT 1 FROM sim_jobs WHERE fault_id=?', (fid,)).fetchone():
            return
        a = self.one(run, 'panel.anomaly', panel)
        before = self.samples(run, panel)
        if not self.valid(a) or a.get('fault_id') != fid or a.get('event_id') != fid or a.get('config_rev') != CONFIG or a.get('severity') != 'warning':
            reason = 'NO_MATCHING_ANOMALY'
        elif not self.db.execute("SELECT 1 FROM faults WHERE fault_id=? AND origin='simulated' AND state!='resolved'", (fid,)).fetchone():
            reason = 'FAULT_NOT_OPEN'
        elif not self.evidence(e, 'visible_soiling'):
            reason = 'VISION_NOT_CONFIRMED_CLEANABLE'
        elif not before or before['power_w'] / before['expected_power_w'] > 0.8:
            reason = 'ELECTRICAL_EVIDENCE_INSUFFICIENT'
        elif self.active(run=run):
            reason = 'JOB_ALREADY_ACTIVE'
        elif self.db.execute("SELECT 1 FROM sim_jobs WHERE run_id=? AND state='escalated'", (run,)).fetchone():
            reason = 'RUN_RECONCILIATION_REQUIRED'
        else:
            reason = self.safety(run, True)
        if reason:
            self.audit(run, fid, None, 'blocked', reason)
            return
        job = 'SIM-' + uuid.uuid4().hex
        stamp = now()
        self.db.execute(
            'INSERT INTO sim_jobs VALUES(?,?,?,?,?,?,?,?,?,?,NULL)',
            (
                job, run, fid, panel, 'requested', 'MATCHED_FIXTURE_EVIDENCE',
                stamp.isoformat(), (stamp + dt.timedelta(seconds=120)).isoformat(),
                stamp.isoformat(), json.dumps(before),
            ),
        )
        self.audit(run, fid, job, 'requested', 'MATCHED_FIXTURE_EVIDENCE')

    def ingest(self, e):
        self.expire()
        run = e.get('sim_run_id')
        if e['data_origin'] != 'simulated' or not isinstance(run, str) or not run.startswith('SIM-'):
            return
        if self.critical(run):
            for j in self.active():
                if j['run_id'] == run:
                    self.change(j, 'escalated', 'CRITICAL_FAULT')
        kind = e['message_type']
        if kind == 'vision.inspect.result' and not e.get('job_id'):
            self.dispatch(e)
            return
        for j in self.active():
            if j['run_id'] != run:
                continue
            if kind == 'robot.status':
                soc = e.get('battery_soc')
                if (not fresh(e) or e.get('obstacle') is not False or e.get('stop_active') is not False
                        or e.get('position_valid') is not True
                        or type(soc) not in (int, float) or not 40 <= soc <= 100):
                    self.change(j, 'escalated', 'ROBOT_INTERLOCK')
                    continue
            if kind == 'dock.status' and (not fresh(e) or e.get('charge_allowed') is not False):
                self.change(j, 'escalated', 'CHARGING_INTERLOCK')
                continue
            if e.get('job_id') != j['job_id'] or not fresh(e):
                continue
            state = j['state']
            if kind == 'job.ack' and state == 'requested' and e.get('panel_id') == j['panel_id']:
                reason = self.safety(run, True)
                if reason or e.get('status') != 'accepted' or e.get('interlock_status') != 'SIM_CLEAR':
                    self.change(j, 'escalated', reason or 'ACK_REJECTED')
                else:
                    self.change(j, 'accepted', 'MATCHED_ACK')
            elif kind == 'robot.status' and e.get('target_panel') == j['panel_id']:
                if state == 'accepted' and e.get('state') == 'cleaning':
                    reason = self.safety(run, False)
                    self.change(j, 'escalated' if reason else 'running', reason or 'SIM_CLEANING')
                elif state == 'running' and e.get('state') == 'returning':
                    self.change(j, 'returning', 'SIM_RETURNING')
            elif kind == 'job.result' and state in ('accepted', 'running', 'returning') and e.get('panel_id') == j['panel_id']:
                if (state == 'returning' and e.get('status') == 'completed'
                        and e.get('cleaning_outcome') == 'completed'
                        and e.get('dock_outcome') == 'confirmed'
                        and not self.safety(run, True)):
                    self.change(j, 'verifying', 'AWAITING_POST_EVIDENCE')
                else:
                    self.change(j, 'escalated', 'INCOMPLETE_OR_UNSAFE_RESULT')
            elif kind == 'vision.inspect.result' and state == 'verifying' and e.get('panel_id') == j['panel_id']:
                before = json.loads(j['before_json'])
                after = self.samples(run, j['panel_id'], j)
                if (not self.evidence(e, 'apparently_clean') or e.get('event_id') != j['fault_id']
                        or not after or parse_utc(e['source_time_utc']) <= parse_utc(j['updated_at'])):
                    self.change(j, 'escalated', 'POST_EVIDENCE_INSUFFICIENT', after)
                    continue
                comparable = (
                    abs(after['reference_light_value'] / before['reference_light_value'] - 1) <= 0.05
                    and abs(after['panel_temp_c'] - before['panel_temp_c']) <= 3
                )
                delta = after['power_w'] / after['expected_power_w'] - before['power_w'] / before['expected_power_w']
                ok = comparable and delta >= 0.15 and after['power_w'] / after['expected_power_w'] >= 0.9
                self.change(j, 'verified' if ok else 'escalated', 'SIM_RECOVERY_CONFIRMED' if ok else 'RECOVERY_NOT_CONFIRMED', after)

    def snapshot(self, run_id=None):
        self.expire()
        jobs = []
        if run_id:
            job_rows = self.db.execute('SELECT * FROM sim_jobs WHERE run_id=? ORDER BY created_at DESC LIMIT 100', (run_id,))
            audit_rows = self.db.execute('SELECT * FROM sim_audit WHERE run_id=? ORDER BY id DESC LIMIT 100', (run_id,))
        else:
            job_rows = self.db.execute('SELECT * FROM sim_jobs ORDER BY created_at DESC LIMIT 100')
            audit_rows = self.db.execute('SELECT * FROM sim_audit ORDER BY id DESC LIMIT 100')
        for r in job_rows:
            j = dict(r)
            j['before'] = json.loads(j.pop('before_json'))
            j['after'] = json.loads(j.pop('after_json') or 'null')
            j['data_origin'] = 'simulated'
            j['request'] = {
                'message_type': 'job.request', 'schema_version': '0.1', 'job_id': j['job_id'],
                'source_fault_ids': [j['fault_id']], 'panel_id': j['panel_id'], 'config_rev': CONFIG,
                'mode': 'simulation', 'expires_at': j['expires_at'], 'pass_count': 1,
                'motion_profile_id': 'SIM-NO-MOTORS',
            }
            jobs.append(j)
        return {
            'jobs': jobs,
            'audit': [dict(r) for r in audit_rows],
        }
