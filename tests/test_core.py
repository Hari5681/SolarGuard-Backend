import tempfile
import unittest
from pathlib import Path
from backend.core import Store,InvalidEvent,validate
from simulator.run import frames
class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.temp.name)/'data.sqlite3')
    def tearDown(self):
        self.store.connection.close();self.temp.cleanup()
    def test_three_panel_replay(self):
        for event in frames(count=3): self.store.ingest(event)
        # Default overview() is strictly real-device; simulated data requires explicit origin='simulated'
        self.assertFalse(any(self.store.overview()['panels'].values()))
        sim_ov = self.store.overview(origin='simulated')
        self.assertTrue(all(sim_ov['panels'].values()))
        self.assertTrue(sim_ov['simulation_present'])
    def test_idempotency(self):
        event=next(frames(count=1))
        self.assertTrue(self.store.ingest(event)['accepted'])
        self.assertTrue(self.store.ingest(event)['duplicate'])
        self.assertEqual(len(self.store.recent()),1)
    def test_reject_nan(self):
        e=next(frames(count=1));e['power_w']=float('nan')
        with self.assertRaises(InvalidEvent): validate(e)
    def test_reject_panel_unknown(self):
        e=next(frames(count=1));e['panel_id']='SG-P99'
        with self.assertRaises(InvalidEvent): validate(e)
    def test_power_invariant(self):
        e=next(frames(count=1));e['power_w']*=2
        with self.assertRaises(InvalidEvent): validate(e)
    def test_ack_preserves_fault(self):
        e=next(e for e in frames(count=20) if e['message_type']=='panel.anomaly')
        self.store.ingest(e);self.store.change_fault(e['fault_id'],'acknowledged')
        self.assertEqual(self.store.faults()[0]['state'],'acknowledged')
    def test_manual_maintenance(self):
        ident=self.store.report_issue('SG-P03','Inspect connectors')
        self.assertEqual(self.store.maintenance()[0]['id'],ident)
if __name__=='__main__':unittest.main()
