import datetime as dt
import tempfile
import unittest
from pathlib import Path

from backend.core import Store, InvalidEvent
from simulator.closed_loop import Scenario
from simulator.run import frames

class ClosedLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'test.sqlite3'
        self.store=Store(self.path)
    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()
    def scenario(self,name='recovery'):
        return Scenario(self.store.ingest,self.store.simulation,name)
    def test_recovery(self):
        s=self.scenario()
        self.assertEqual(s.execute(),'verified')
        j=s.job()
        self.assertAlmostEqual(j['before']['power_w'],5.2)
        self.assertAlmostEqual(j['after']['power_w'],9.5)
        self.assertEqual(self.store.faults()[0]['state'],'resolved')
        states=[a['state'] for a in reversed(self.store.simulation()['audit'])]
        self.assertEqual(states,['requested','accepted','running','returning','verifying','verified'])
        self.store.connection.close()
        self.store=Store(self.path)
        self.assertEqual(self.store.simulation()['jobs'][0]['state'],'verified')
    def test_glare(self):
        self.assertEqual(self.scenario('glare').execute(),'blocked')
        self.assertEqual(self.store.simulation()['audit'][0]['reason'],'VISION_NOT_CONFIRMED_CLEANABLE')
    def test_wrong_roi(self):
        self.assertEqual(self.scenario('wrong-roi').execute(),'blocked')
    def test_low_battery(self):
        self.assertEqual(self.scenario('low-battery').execute(),'blocked')
        self.assertEqual(self.store.simulation()['audit'][0]['reason'],'LOW_OR_UNKNOWN_RESERVE')
    def test_obstacle(self):
        self.assertEqual(self.scenario('obstacle').execute(),'escalated')
        self.assertEqual(self.store.faults()[0]['state'],'open')
    def test_no_recovery(self):
        self.assertEqual(self.scenario('no-recovery').execute(),'escalated')
        self.assertEqual(self.store.faults()[0]['state'],'open')
    def test_wrong_ack_and_duplicate_vision(self):
        s=self.scenario();j=s.prepare()
        s.vision('visible_soiling')
        self.assertEqual(len(self.store.simulation()['jobs']),1)
        s.emit('job.ack','SG-ROBOT',s.panel,job_id='WRONG',status='accepted',interlock_status='SIM_CLEAR')
        self.assertEqual(s.job()['state'],'requested')
        s.emit('job.ack','SG-ROBOT',s.panel,job_id=j['job_id'],status='rejected',interlock_status='STOP')
        self.assertEqual(s.job()['state'],'escalated')
    def test_expiry(self):
        s=self.scenario();s.prepare()
        with self.store.connection:
            self.store.connection.execute("UPDATE sim_jobs SET expires_at='2000-01-01T00:00:00+00:00'")
        self.assertEqual(s.job()['state'],'escalated')
    def test_stale_and_wrong_producer(self):
        e=next(frames(count=1));e['sim_run_id']='SIM-TEST'
        e['source_time_utc']='2000-01-01T00:00:00+00:00'
        with self.assertRaises(InvalidEvent):self.store.ingest(e)
        e=next(frames(count=1));e['node_id']='SG-ROBOT'
        with self.assertRaises(InvalidEvent):self.store.ingest(e)
    def test_nonfixture_never_dispatches(self):
        for e in frames(count=60):self.store.ingest(e)
        self.assertEqual(self.store.simulation()['jobs'],[])
    def test_critical_blocks(self):
        s=self.scenario()
        s.emit('panel.anomaly','SG-PANEL','SG-P01',fault_id='CRITICAL',event_id='CRITICAL',
               fault_code='TEST_CRITICAL',severity='critical')
        self.assertEqual(s.execute(),'blocked')
        self.assertEqual(self.store.simulation()['audit'][0]['reason'],'CRITICAL_FAULT')

if __name__=='__main__':unittest.main()
