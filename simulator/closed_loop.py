"""Repeatable simulated workflow over the same REST ingest interface as telemetry."""
import argparse
import json
import os
import time
import uuid
from urllib.request import Request, urlopen
from simulator.run import envelope, PANELS

SCENARIOS=('recovery','glare','low-battery','obstacle','no-recovery','wrong-roi')


class Scenario:
    def __init__(self, send, snapshot, name='recovery', interval=0):
        self.send,self.snapshot,self.name,self.interval=send,snapshot,name,interval
        self.run='SIM-'+uuid.uuid4().hex
        self.fault=self.run+'-FAULT'
        self.seq=0
        self.panel='SG-P02'

    def emit(self,kind,node,panel=None,**kwargs):
        self.seq+=1
        e=envelope(kind,self.seq,panel,node)
        e.update(boot_id=self.run+'-'+node,sim_run_id=self.run,config_rev='SIM-LAYOUT-1',**kwargs)
        self.send(e)
        return e

    def telemetry(self,power,job=None):
        for p in PANELS:
            output=power if p==self.panel else 10
            self.emit('panel.telemetry','SG-PANEL',p,voltage_v=5,current_a=output/5,power_w=output,
                      energy_wh=round(output*self.seq/3600,4),panel_temp_c=34,expected_power_w=10,
                      relative_performance=output/10,reference_light_value=.8,reference_light_unit='relative_uncalibrated',
                      calibration_id='SIM-NOT-CALIBRATED',load_id='SIM-LOAD',shadow_state='clear',job_id=job)

    def robot(self,state='docked',job=None,obstacle=False):
        self.emit('robot.status','SG-ROBOT',job_id=job,state=state,target_panel=self.panel,
                  position_valid=True,battery_soc=20 if self.name=='low-battery' else 80,
                  obstacle=obstacle,stop_active=False,safety_state='SIMULATION_ONLY')

    def dock(self,contact=True,job=None):
        self.emit('dock.status','SG-DOCK',job_id=job,contact_confirmed=contact,motion_disabled=contact,
                  charge_allowed=False,charger_status='SIMULATED_DISABLED')

    def vision(self,label,job=None):
        self.emit('vision.inspect.result','SG-VISION',self.panel,event_id=self.fault,job_id=job,
                  request_id=self.fault+'-INSPECT',roi_id=('SG-P01-ROI' if self.name=='wrong-roi' else self.panel+'-ROI'),
                  identity_confirmed=True,evidence_id=self.run+'-IMAGE-'+str(self.seq),
                  model_version='SIM-FIXTURE-NO-MODEL',score=None,**{'class':label})

    def pause(self):
        if self.interval:
            time.sleep(self.interval)
        else:
            # Ensure Windows UTC clock ticks past previous state transition timestamp
            time.sleep(0.005)

    def job(self):
        return next((x for x in self.snapshot()['jobs'] if x['run_id']==self.run),None)

    def prepare(self):
        for _ in range(3):self.telemetry(5.2)
        self.robot();self.dock()
        self.emit('panel.anomaly','SG-PANEL',self.panel,fault_id=self.fault,event_id=self.fault,
                  fault_code='PERFORMANCE_ANOMALY',severity='warning')
        self.vision('unknown' if self.name=='glare' else 'visible_soiling')
        return self.job()

    def execute(self):
        j=self.prepare()
        if not j:return 'blocked'
        job=j['job_id']
        self.pause()
        self.emit('job.ack','SG-ROBOT',self.panel,job_id=job,status='accepted',interlock_status='SIM_CLEAR')
        if self.job()['state']!='accepted':return self.job()['state']
        self.pause()
        self.dock(False,job);self.robot('cleaning',job,obstacle=self.name=='obstacle')
        if self.job()['state']!='running':return self.job()['state']
        self.pause()
        self.robot('returning',job)
        self.pause()
        self.robot('docked',job);self.dock(True,job)
        self.emit('job.result','SG-ROBOT',self.panel,job_id=job,status='completed',
                  cleaning_outcome='completed',dock_outcome='confirmed')
        if self.job()['state']!='verifying':return self.job()['state']
        self.pause()
        for _ in range(3):self.telemetry(5.4 if self.name=='no-recovery' else 9.5,job)
        self.vision('apparently_clean',job)
        return self.job()['state']


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--scenario',choices=SCENARIOS,default='recovery')
    p.add_argument('--interval',type=float,default=2)
    p.add_argument('--port',type=int,default=int(os.getenv('SOLARGUARD_PORT','8765')))
    args=p.parse_args()
    if not 0<=args.interval<=3:p.error('interval must be 0–3 seconds for fresh demo fixtures')
    token=os.getenv('SOLARGUARD_DEVICE_TOKEN')
    if not token:raise SystemExit('Set SOLARGUARD_DEVICE_TOKEN')
    def api(path,event=None):
        data=json.dumps(event).encode() if event is not None else None
        req=Request(f'http://127.0.0.1:{args.port}'+path,data=data,
                    headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
        with urlopen(req,timeout=5) as response:return json.load(response)
    scenario=Scenario(lambda e:api('/api/v1/ingest',e),lambda:api('/api/v1/sim/jobs'),args.scenario,args.interval)
    result=scenario.execute()
    print(f'{scenario.run}: {args.scenario} -> {result} (synthetic; no image inference or motion)')


if __name__=='__main__':main()
