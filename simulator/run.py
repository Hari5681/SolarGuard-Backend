"""Deterministic synthetic messages: not field measurements."""
import argparse
import datetime as dt
import json
import math
import os
import random
import time
from urllib.request import Request,urlopen
PANELS=('SG-P01','SG-P02','SG-P03')
def envelope(kind,seq,panel=None,node='SG-PANEL'):
    e={'schema_version':'0.1','message_type':kind,'node_id':node,'boot_id':'sim-fixture','seq':seq,'source_time_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'time_quality':'synced','source_uptime_ms':seq*1000,'quality':'valid','reason_codes':[],'data_origin':'simulated'}
    if panel:e['panel_id']=panel
    return e
def frames(seed=17,count=60):
    rng=random.Random(seed);seq=0
    for step in range(count):
        for i,pid in enumerate(PANELS):
            seq+=1;light=max(.08,.88+.12*math.sin(step/12))
            loss=.48 if i==1 and 15<=step<43 else (.3 if i==2 and 34<=step<49 else 0)
            expected=10.5*light*(1+i*.035);p=expected*(1-loss)*rng.uniform(.985,1.015)
            v=5.25*(.97+.03*light)
            e=envelope('panel.telemetry',seq,pid)
            e.update(voltage_v=round(v,3),current_a=round(p/v,4),power_w=round(p,3),energy_wh=round(p*step/3600,4),panel_temp_c=round(31+5*light+rng.uniform(-.4,.4),2),expected_power_w=round(expected,3),relative_performance=round(p/expected,3),reference_light_value=round(light,3),reference_light_unit='relative_uncalibrated',calibration_id='SIM-NOT-CALIBRATED')
            yield e
        if step in (18,37):
            seq+=1;idx=1 if step==18 else 2
            a=envelope('panel.anomaly',seq,PANELS[idx]);a.update(fault_id=f'SIM-FAULT-{idx+1}',event_id=f'SIM-FAULT-{idx+1}',fault_code='PERFORMANCE_ANOMALY',severity='warning');yield a
        if step==20:
            seq+=1;v=envelope('vision.inspect.result',seq,'SG-P02','SG-VISION')
            v.update({'class':'visible_soiling','event_id':'SIM-FAULT-2','evidence_id':'SIM-DEMO-NO-IMAGE','model_version':None,'score':None,'quality':'unknown','reason_codes':['NO_REAL_IMAGE']})
            yield v
        seq+=1;r=envelope('robot.status',seq,node='SG-ROBOT')
        r.update(state='docked' if step<15 or step>52 else 'simulated_navigation',target_panel='SG-P02' if 15<=step<=52 else None,battery_soc=round(88-step*.18,1),position_valid=False,safety_state='SIMULATION_ONLY')
        yield r
        seq+=1;d=envelope('dock.status',seq,node='SG-DOCK')
        d.update(contact_confirmed=False,charge_allowed=False,charger_status='SIMULATED_DISABLED')
        yield d
def main():
    parser=argparse.ArgumentParser();parser.add_argument('--count',type=int,default=60);parser.add_argument('--interval',type=float,default=.5);parser.add_argument('--port',type=int,default=int(os.getenv('SOLARGUARD_PORT','8765')));args=parser.parse_args()
    token=os.getenv('SOLARGUARD_DEVICE_TOKEN')
    if not token:raise SystemExit('Set SOLARGUARD_DEVICE_TOKEN')
    for e in frames(count=args.count):
        req=Request(f'http://127.0.0.1:{args.port}/api/v1/ingest',data=json.dumps(e).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST')
        with urlopen(req,timeout=4) as response:response.read()
        if e['message_type']=='dock.status' and args.interval>0:time.sleep(args.interval)
    print('Synthetic telemetry delivered. Nothing was measured or actuated.')
if __name__=='__main__':main()
