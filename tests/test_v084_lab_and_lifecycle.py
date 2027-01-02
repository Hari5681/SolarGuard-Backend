"""End-to-end tests for SolarGuard v0.8.4:
- Full 8-stage AutoDemoController lifecycle reaching sim_jobs.state == 'verified'
  with paired before_json & after_json under ONE simulation run ID.
- Pause / resume controls.
- build_lab_summary() fault distribution, power loss/recovery series, robot energy,
  net energy benefit, response times, and strict origin/run isolation.
- HTTP endpoints /api/v1/analytics/lab-summary and /api/v1/simulation/demo/pause|resume.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from backend.core import Store
from backend.engines.lab_analytics import build_lab_summary
from backend.server import create_server
from simulator.lab.auto_demo import DEMO_SEQUENCE_STEPS, AutoDemoController


class TestV084LifecycleAndAnalytics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'v084.sqlite3')

    def tearDown(self):
        self.store.connection.close()
        self.tmp.cleanup()

    def test_full_19_step_sequence_verifies_paired_cleaning_and_analytics(self):
        ctrl = AutoDemoController()
        ctrl._store = self.store
        ctrl._loop = False
        ctrl._seed = 77
        ctrl._init_cycle()
        run_id = ctrl._run_id
        for _ in range(DEMO_SEQUENCE_STEPS):
            ctrl._step_once()
            time.sleep(0.006)  # ensures distinct microsecond timestamps > workflow updated_at

        snap = self.store.simulation(run_id=run_id)
        self.assertEqual(len(snap['jobs']), 1)
        job = snap['jobs'][0]
        self.assertEqual(job['state'], 'verified', f'Expected verified, got {job["state"]}: {job["reason"]}')
        self.assertIsNotNone(job['before'])
        self.assertIsNotNone(job['after'])
        self.assertLess(job['before']['power_w'], job['after']['power_w'])

        # Analytics summary strictly scoped to this simulated run
        with self.store.lock:
            sim_sum = build_lab_summary(self.store.connection, origin='simulated', sim_run_id=run_id)
            dev_sum = build_lab_summary(self.store.connection, origin='device')

        self.assertEqual(sim_sum['fault_distribution']['total'], 1)
        self.assertEqual(sim_sum['fault_distribution']['by_state'].get('resolved'), 1)
        self.assertEqual(sim_sum['cleaning_metrics']['verified_jobs'], 1)
        self.assertGreater(sim_sum['cleaning_metrics']['avg_recovery_delta_pct'], 15.0)
        self.assertGreater(sim_sum['cleaning_metrics']['total_robot_energy_wh'], 0.0)
        self.assertIsNotNone(sim_sum['response_times']['mean_fault_to_job_s'])
        self.assertIsNotNone(sim_sum['response_times']['mean_job_duration_s'])
        self.assertGreater(len(sim_sum['power_loss_series']), 10)
        self.assertTrue(all(v is not None for v in sim_sum['energy_contribution_wh'].values()))

        # Real device view MUST remain completely clean
        self.assertEqual(dev_sum['fault_distribution']['total'], 0)
        self.assertEqual(dev_sum['cleaning_metrics']['total_jobs'], 0)
        self.assertEqual(dev_sum['power_loss_series'], [])

        # Cleaning comparisons endpoint returns genuine paired comparison
        comps = self.store.cleaning_comparisons(origin='simulated', sim_run_id=run_id)
        self.assertEqual(len(comps['comparisons']), 1)
        self.assertGreater(comps['comparisons'][0]['recovery_delta_pct'], 15.0)

    def test_demo_pause_resume_and_lab_summary_http(self):
        srv = create_server(
            host='127.0.0.1',
            port=0,
            db_path=Path(self.tmp.name) / 'http.sqlite3',
            operator_token='op-v084',
            device_token='dev-v084',
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def req(path, method='GET', body=None):
            data = json.dumps(body).encode('utf-8') if body is not None else None
            hdrs = {'Authorization': 'Bearer op-v084'}
            if data is not None:
                hdrs['Content-Type'] = 'application/json'
            r = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))

        try:
            code, st = req('/api/v1/simulation/demo/start', 'POST', {'prime_steps': 2, 'interval_seconds': 0.8})
            self.assertEqual(code, 200)
            self.assertTrue(st['running'])
            code, ps = req('/api/v1/simulation/demo/pause', 'POST', {})
            self.assertEqual(code, 200)
            self.assertTrue(ps['paused'])
            code, rs = req('/api/v1/simulation/demo/resume', 'POST', {})
            self.assertEqual(code, 200)
            self.assertFalse(rs['paused'])
            code, ls = req('/api/v1/analytics/lab-summary?origin=simulated')
            self.assertEqual(code, 200)
            self.assertIn('fault_distribution', ls)
            self.assertIn('cleaning_metrics', ls)
            self.assertIn('power_loss_series', ls)
            req('/api/v1/simulation/demo/stop', 'POST', {})
        finally:
            srv.auto_demo.stop()
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
