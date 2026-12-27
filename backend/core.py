"""SolarGuard event validator and durable SQLite state. Simulation is not measurement."""
import datetime as dt
import json
import math
import sqlite3
import threading
PANELS = ('SG-P01','SG-P02','SG-P03')
NODES = {'SG-PANEL','SG-ROBOT','SG-HUB','SG-VISION','SG-DOCK'}
TYPES = {'panel.telemetry','panel.anomaly','vision.inspect.result','robot.status','dock.status','heartbeat','job.ack','job.result'}
class InvalidEvent(ValueError): pass
def utc(): return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
def validate(e):
    fields=('schema_version','message_type','node_id','boot_id','seq','source_time_utc','time_quality','source_uptime_ms','quality','reason_codes','data_origin')
    if not isinstance(e,dict) or any(k not in e for k in fields): raise InvalidEvent('Missing envelope field')
    if e['schema_version']!='0.1' or e['message_type'] not in TYPES or e['node_id'] not in NODES: raise InvalidEvent('Unknown version, type or node')
    if not isinstance(e['boot_id'],str) or not 1<=len(e['boot_id'])<=80: raise InvalidEvent('Invalid boot ID')
    if type(e['seq']) is not int or not 0<=e['seq']<2**63 or type(e['source_uptime_ms']) is not int or not 0<=e['source_uptime_ms']<2**63: raise InvalidEvent('Invalid seq/uptime')
    if e['time_quality'] not in ('synced','unsynced') or e['quality'] not in ('valid','invalid','stale','unknown'): raise InvalidEvent('Invalid quality')
    if not isinstance(e['reason_codes'],list) or any(not isinstance(x,str) for x in e['reason_codes']): raise InvalidEvent('Invalid reason codes')
    if e['data_origin'] not in ('simulated','device','replay'): raise InvalidEvent('Unknown provenance')
    t=e['source_time_utc']
    if t is not None:
        try:
            parsed=dt.datetime.fromisoformat(t.replace('Z','+00:00'))
            if parsed.tzinfo is None: raise ValueError()
        except (ValueError,TypeError,AttributeError): raise InvalidEvent('Invalid time')
    elif e['time_quality']=='synced': raise InvalidEvent('Synced timestamp required')
    pid=e.get('panel_id')
    if pid is not None and pid not in PANELS: raise InvalidEvent('Unknown panel')
    if e['message_type'] in ('panel.telemetry','panel.anomaly','vision.inspect.result') and pid not in PANELS: raise InvalidEvent('Missing panel')
    if e['message_type']=='panel.telemetry':
        for k in ('voltage_v','current_a','power_w','energy_wh','panel_temp_c','expected_power_w','relative_performance'):
            v=e.get(k)
            if v is not None and (type(v) not in (int,float) or not math.isfinite(v)): raise InvalidEvent('Invalid '+k)
        for k in ('voltage_v','current_a','power_w','energy_wh','expected_power_w','relative_performance'):
            if e.get(k) is not None and e[k]<0: raise InvalidEvent('Negative '+k)
        if e['quality']=='valid':
            if any(e.get(k) is None for k in ('voltage_v','current_a','power_w')): raise InvalidEvent('Missing electrical sample')
            if abs(e['voltage_v']*e['current_a']-e['power_w'])>max(.03,.05*e['power_w']): raise InvalidEvent('Inconsistent power')
    if e['message_type']=='vision.inspect.result' and e.get('class') not in ('visible_soiling','shade','obstruction','visible_damage','apparently_clean','unknown'): raise InvalidEvent('Invalid vision class')
    return e

class Store:
    def __init__(self,path):
        self.connection=sqlite3.connect(str(path),check_same_thread=False)
        self.connection.row_factory=sqlite3.Row
        self.lock=threading.RLock()
        with self.lock,self.connection:
            self.connection.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,node_id TEXT,boot_id TEXT,seq INTEGER,message_type TEXT,panel_id TEXT,received_at TEXT,origin TEXT,payload TEXT,UNIQUE(node_id,boot_id,seq));
            CREATE TABLE IF NOT EXISTS faults(fault_id TEXT PRIMARY KEY,panel_id TEXT,code TEXT,severity TEXT,state TEXT,first_seen TEXT,last_seen TEXT,origin TEXT);
            CREATE TABLE IF NOT EXISTS maintenance(id INTEGER PRIMARY KEY,panel_id TEXT,fault_id TEXT,description TEXT,created_at TEXT,state TEXT DEFAULT 'open');
            """)
    def ingest(self,e):
        validate(e); stamp=utc()
        with self.lock,self.connection:
            c=self.connection.execute('INSERT OR IGNORE INTO events(node_id,boot_id,seq,message_type,panel_id,received_at,origin,payload) VALUES(?,?,?,?,?,?,?,?)',(e['node_id'],e['boot_id'],e['seq'],e['message_type'],e.get('panel_id'),stamp,e['data_origin'],json.dumps(e,allow_nan=False)))
            inserted=c.rowcount==1
            if inserted and e['message_type']=='panel.anomaly':
                fid=e.get('fault_id');code=e.get('fault_code','PERFORMANCE_ANOMALY');sev=e.get('severity','warning')
                if not isinstance(fid,str) or not 1<=len(fid)<=100 or not isinstance(code,str) or not 1<=len(code)<=60 or sev not in ('info','warning','critical'): raise InvalidEvent('Invalid fault')
                self.connection.execute("INSERT INTO faults VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(fault_id) DO UPDATE SET last_seen=excluded.last_seen",(fid,e['panel_id'],code,sev,'open',stamp,stamp,e['data_origin']))
        return {'accepted':inserted,'duplicate':not inserted,'received_at':stamp}
    def recent(self,kind=None,limit=120):
        limit=max(1,min(2000,int(limit)))
        with self.lock:
            if kind: rows=self.connection.execute('SELECT * FROM events WHERE message_type=? ORDER BY id DESC LIMIT ?',(kind,limit))
            else: rows=self.connection.execute('SELECT * FROM events ORDER BY id DESC LIMIT ?',(limit,))
            return [dict(r) for r in rows]
    def faults(self):
        with self.lock: return [dict(r) for r in self.connection.execute('SELECT * FROM faults ORDER BY last_seen DESC')]
    def maintenance(self):
        with self.lock: return [dict(r) for r in self.connection.execute('SELECT * FROM maintenance ORDER BY id DESC')]
    def report_issue(self,panel,description,fault=None):
        if panel not in PANELS or not isinstance(description,str) or not 3<=len(description.strip())<=2000: raise InvalidEvent('Invalid maintenance report')
        with self.lock,self.connection:
            c=self.connection.execute('INSERT INTO maintenance(panel_id,fault_id,description,created_at) VALUES(?,?,?,?)',(panel,fault,description.strip(),utc()))
            return c.lastrowid
    def change_fault(self,fid,state):
        if state not in ('open','acknowledged','resolved'): raise InvalidEvent('Invalid state')
        with self.lock,self.connection:
            if not self.connection.execute('SELECT 1 FROM faults WHERE fault_id=?',(fid,)).fetchone(): raise InvalidEvent('Fault not found')
            self.connection.execute('UPDATE faults SET state=? WHERE fault_id=?',(state,fid))
    def overview(self):
        panels={p:None for p in PANELS}
        telemetry=self.recent('panel.telemetry',600)
        for row in telemetry:
            if panels[row['panel_id']] is None:
                d=json.loads(row['payload']);d['received_at']=row['received_at'];panels[row['panel_id']]=d
        others=self.recent(limit=150)
        def latest(kind):
            return next((json.loads(r['payload']) for r in others if r['message_type']==kind),None)
        faults=self.faults();active=[f for f in faults if f['state']!='resolved']
        return {'now':utc(),'panels':panels,'robot':latest('robot.status'),'dock':latest('dock.status'),'faults':faults,'maintenance':self.maintenance(),'alarm':{'critical':any(f['severity']=='critical' for f in active),'warning_escalation':sum(f['severity']=='warning' for f in active)>3},'simulation_present':any(r['origin']=='simulated' for r in telemetry)}
