"""Targeted tests for v0.8 Advanced Engineering Edition: artifact caching, CPU timing probe,
SQL index presence, and interactive physics simulation lab via canonical v0.1 contract."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.baseline_cv import clear_artifact_cache, load_verified_json_artifact, save_json_artifact
from ai.inference import benchmark_cv_runtime
from backend.core import Store
from backend.server import create_server


class V08EngineeringLabTests(unittest.TestCase):
    def test_verified_artifact_cache_hits_and_invalidates_on_tamper(self):
        clear_artifact_cache()
        with tempfile.TemporaryDirectory() as tmp:
            art = {
                'format': 'solarguard-json-prototype-v1',
                'model_version': 'cache-test-v1',
                'prototypes': {'apparently_clean': {'mean_r': 100.0}},
            }
            saved = save_json_artifact(art, Path(tmp) / 'model.json')
            first = load_verified_json_artifact(saved['path'], saved['sha256'])
            second = load_verified_json_artifact(saved['path'], saved['sha256'])
            self.assertIs(first, second)
            # Tampering file size/mtime MUST invalidate cache and fail SHA-256 check
            Path(saved['path']).write_text('{"format":"tampered"}', encoding='utf-8')
            with self.assertRaises(ValueError):
                load_verified_json_artifact(saved['path'], saved['sha256'])

    def test_sql_node_trend_index_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / 'idx.sqlite3')
            try:
                names = {r[1] for r in st.connection.execute("PRAGMA index_list(events)").fetchall()}
                self.assertIn('idx_events_origin_type_node_id', names)
            finally:
                st.connection.close()

    def test_cpu_benchmark_probe_honest_no_accuracy_claim(self):
        res = benchmark_cv_runtime(width=160, height=120, iterations=4)
        if not res.get('ok'):
            self.assertIn('OPTIONAL_AI_DEPS_MISSING', res.get('reason_codes', []))
            self.assertIsNone(res['accuracy_claim'])
            return
        self.assertIsNone(res['accuracy_claim'])
        self.assertGreaterEqual(res['baseline_9_feat_p50_ms'], 0.0)
        self.assertGreaterEqual(res['extended_14_feat_p50_ms'], 0.0)

    def test_interactive_lab_http_streams_simulated_only_and_handles_fault_and_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server(host='127.0.0.1', port=0, db_path=Path(tmp) / 'lab.sqlite3',
                                operator_token='op-lab-tok', device_token='sim-lab-tok')
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f'http://127.0.0.1:{port}'

                def call(method, path, token, body=None):
                    hdr = {'Authorization': f'Bearer {token}'}
                    data = None
                    if body is not None:
                        hdr['Content-Type'] = 'application/json'
                        data = json.dumps(body).encode()
                    req = Request(f'{base}{path}', data=data, headers=hdr, method=method)
                    try:
                        with urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read())
                    except HTTPError as err:
                        return err.code, json.loads(err.read())

                # Create viewer and confirm RBAC blocks simulation:manage
                self.assertEqual(call('POST', '/api/v1/users', 'op-lab-tok', {'username': 'vlab', 'password': 'ViewerPass!9', 'role': 'viewer'})[0], 201)
                vtok = call('POST', '/api/v1/auth/login', 'op-lab-tok', {'username': 'vlab', 'password': 'ViewerPass!9'})[1]['token']
                self.assertEqual(call('POST', '/api/v1/simulation/interactive/step', vtok, {'sunlight': 0.8})[0], 403)

                # Step with dust + obstacle + fault on SG-P03
                c1, s1 = call('POST', '/api/v1/simulation/interactive/step', 'op-lab-tok', {
                    'sunlight': 0.9, 'ambient_temp_c': 32, 'dust_pct': 45, 'shading_pct': 0,
                    'target_panel': 'SG-P02', 'sensor_fault_panel': 'SG-P03',
                    'robot_battery_soc': 72, 'obstacle': True, 'speed': 2,
                })
                self.assertEqual(c1, 200)
                self.assertEqual(s1['data_origin'], 'simulated')
                self.assertEqual(s1['events_emitted'], 5)
                self.assertIsNone(s1['panels']['SG-P03']['power_w'])
                self.assertFalse(s1['physical_actuation_enabled'])

                # Verify real device origin remains completely untouched
                _, dev = call('GET', '/api/v1/status?origin=device', 'op-lab-tok')
                self.assertFalse(any(dev['panels'].values()))
                self.assertIsNone(dev['robot'])

                # Verify simulated origin received exact readings
                _, sim = call('GET', '/api/v1/status?origin=simulated', 'op-lab-tok')
                self.assertEqual(sim['robot']['battery_soc'], 72.0)
                self.assertTrue(sim['robot']['obstacle'])
                self.assertEqual(sim['panels']['SG-P03']['quality'], 'invalid')
                self.assertIsNone(sim['panels']['SG-P03']['power_w'])

                # Connectivity offline mode emits 0 events cleanly
                c2, s2 = call('POST', '/api/v1/simulation/interactive/step', 'op-lab-tok', {'connectivity_offline': True})
                self.assertEqual(c2, 200)
                self.assertEqual(s2['events_emitted'], 0)

                # Reset generates a fresh SIM-LIVE run id
                c3, r3 = call('POST', '/api/v1/simulation/interactive/reset', 'op-lab-tok', {})
                self.assertEqual(c3, 200)
                self.assertTrue(r3['run_id'].startswith('SIM-LIVE-'))
                self.assertNotEqual(r3['run_id'], s1['run_id'])
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
