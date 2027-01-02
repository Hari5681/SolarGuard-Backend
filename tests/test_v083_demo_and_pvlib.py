"""Tests for v0.8.3 continuous AutoDemoController, demo REST routes, graceful shutdown & physics."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from backend.core import Store
from backend.engines.solar_physics import estimate_expected_power, pvlib_available
from backend.server import create_server
from simulator.lab.auto_demo import AutoDemoController


class TestAutoDemoController(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'demo.sqlite3')

    def tearDown(self):
        self.store.connection.close()
        self.tmp.cleanup()

    def test_start_prime_tick_and_stop_isolates_device_origin(self):
        ctrl = AutoDemoController()
        st = ctrl.start(self.store, scenario='gradual_dust', policy='evidence_gated', seed=42, interval_seconds=0.5, prime_steps=4)
        try:
            self.assertTrue(st['running'])
            self.assertEqual(st['data_origin'], 'simulated')
            self.assertTrue(st['run_id'].startswith('SIM-DEMO-'))
            self.assertGreaterEqual(st['ticks_emitted'], 4)
            # Simulated overview populated immediately; real-device overview untouched!
            sim_ov = self.store.overview(origin='simulated')
            dev_ov = self.store.overview(origin='device')
            self.assertTrue(all(sim_ov['panels'].values()))
            self.assertFalse(any(dev_ov['panels'].values()))
            self.assertIsNotNone(sim_ov['robot'])
            self.assertIsNotNone(sim_ov['dock'])
            time.sleep(0.7)
            st2 = ctrl.status()
            self.assertGreater(st2['ticks_emitted'], st['ticks_emitted'])
        finally:
            stopped = ctrl.stop()
        self.assertFalse(stopped['running'])
        self.assertFalse(stopped['hardware_actuation_enabled'])


class TestDemoHttpAndPhysicsComparison(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = create_server(
            host='127.0.0.1',
            port=0,
            db_path=Path(self.tmp.name) / 'srv.sqlite3',
            operator_token='op-demo-tok',
            device_token='dev-demo-tok',
        )
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.auto_demo.stop()
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.connection.close()
        self.tmp.cleanup()

    def _req(self, path, method='GET', body=None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        headers = {'Authorization': 'Bearer op-demo-tok'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def test_demo_rest_endpoints(self):
        code, st0 = self._req('/api/v1/simulation/demo/status')
        self.assertEqual(code, 200)
        self.assertFalse(st0['running'])

        code, started = self._req('/api/v1/simulation/demo/start', method='POST', body={'scenario': 'gradual_dust', 'interval_seconds': 0.8, 'prime_steps': 3})
        self.assertEqual(code, 200)
        self.assertTrue(started['running'])

        code, stopped = self._req('/api/v1/simulation/demo/stop', method='POST', body={})
        self.assertEqual(code, 200)
        self.assertFalse(stopped['running'])

    def test_stdlib_matches_pvlib_when_installed(self):
        std = estimate_expected_power(panel_id='SG-P01', irradiance_wm2=850.0, ambient_temp_c=31.0, soiling_loss=0.12, use_pvlib=False)
        if pvlib_available():
            pv = estimate_expected_power(panel_id='SG-P01', irradiance_wm2=850.0, ambient_temp_c=31.0, soiling_loss=0.12, use_pvlib=True)
            self.assertEqual(pv['engine'], 'pvlib_pvwatts_dc')
            self.assertAlmostEqual(std['expected_power_w'], pv['expected_power_w'], places=4)
        else:
            self.assertEqual(std['engine'], 'pvwatts_stdlib')


if __name__ == '__main__':
    unittest.main()
