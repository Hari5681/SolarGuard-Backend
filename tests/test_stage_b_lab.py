"""Stage B tests: 5 additional review findings, modular simulation lab, checkpoints, and REST APIs."""
import datetime as dt
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.core import InvalidEvent, Store
from backend.server import create_server
from simulator.lab import SimulationRunner, list_scenarios
from simulator.run import envelope


class StageBReviewAndLabTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'stage_b.sqlite3')

    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()

    def test_mandatory_evidence_binding_and_freshness(self):
        for i in range(1, 4):
            e = envelope('panel.telemetry', i, 'SG-P02', 'SG-PANEL')
            e.update(data_origin='device', voltage_v=5.0, current_a=1.0, power_w=5.0, expected_power_w=10.0, reference_light_value=0.8)
            self.store.ingest(e)

        # Missing event_id / config_rev / roi_id rejected
        ev_missing = self.store.record_evidence(
            'SG-P02', {'storage_key': 'm.png', 'sha256': 'b' * 64, 'mime_type': 'image/png', 'size_bytes': 10},
            event_id=None, roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling', data_origin='device', config_rev='CFG-1',
        )
        self.store.review_evidence(ev_missing['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')
        r1 = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-X', evidence_id=ev_missing['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(r1['decision']['reason_codes'], ['MISSING_EVENT_BINDING'])

        # Missing config_rev rejected
        ev_nocfg = self.store.record_evidence(
            'SG-P02', {'storage_key': 'c.png', 'sha256': 'c' * 64, 'mime_type': 'image/png', 'size_bytes': 10},
            event_id='EVT-Y', roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling', data_origin='device', config_rev=None,
        )
        self.store.review_evidence(ev_nocfg['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')
        r2 = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-Y', evidence_id=ev_nocfg['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(r2['decision']['reason_codes'], ['MISSING_CONFIG_REV'])

        # Wrong ROI rejected
        ev_roi = self.store.record_evidence(
            'SG-P02', {'storage_key': 'r.png', 'sha256': 'd' * 64, 'mime_type': 'image/png', 'size_bytes': 10},
            event_id='EVT-R', roi_id='SG-P01-ROI', quality='valid', vision_class='visible_soiling', data_origin='device', config_rev='CFG-1',
        )
        self.store.review_evidence(ev_roi['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')
        r3 = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-R', evidence_id=ev_roi['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(r3['decision']['reason_codes'], ['EVIDENCE_ROI_MISMATCH'])

        # Stale evidence rejected (persist file bytes so freshness check is actually reached!)
        import hashlib
        ev_dir = Path(self.temp.name) / 'ev_b'
        ev_dir.mkdir(exist_ok=True)
        self.store.evidence_dir = ev_dir
        raw_s = b'stage-b-stale-sample'
        sha_s = hashlib.sha256(raw_s).hexdigest()
        (ev_dir / 's.png').write_bytes(raw_s)
        ev_stale = self.store.record_evidence(
            'SG-P02', {'storage_key': 's.png', 'sha256': sha_s, 'mime_type': 'image/png', 'size_bytes': len(raw_s)},
            event_id='EVT-S', roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling', data_origin='device', config_rev='CFG-1',
        )
        self.store.review_evidence(ev_stale['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=600)).isoformat(timespec='seconds')
        with self.store.connection:
            self.store.connection.execute('UPDATE evidence_items SET created_at=? WHERE evidence_id=?', (old, ev_stale['evidence_id']))
        r4 = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-S', evidence_id=ev_stale['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(r4['decision']['reason_codes'], ['EVIDENCE_STALE'])

    def test_recurring_resolved_critical_fault_reopens_alarm(self):
        a1 = envelope('panel.anomaly', 1, 'SG-P01', 'SG-PANEL')
        a1.update(data_origin='device', fault_id='CRIT-REC', event_id='CRIT-REC', fault_code='OVERTEMP', severity='critical')
        self.store.ingest(a1)
        self.assertTrue(self.store.overview('device')['alarm']['critical'])

        self.store.change_fault('CRIT-REC', 'resolved', actor='tech', reason='cooled')
        self.assertFalse(self.store.overview('device')['alarm']['critical'])

        # Recurrence restores state='open' and restores critical alarm!
        a2 = envelope('panel.anomaly', 2, 'SG-P01', 'SG-PANEL')
        a2.update(data_origin='device', fault_id='CRIT-REC', event_id='CRIT-REC', fault_code='OVERTEMP', severity='critical')
        self.store.ingest(a2)
        self.assertEqual(self.store.faults('device')[0]['state'], 'open')
        self.assertIsNone(self.store.faults('device')[0]['resolved_at'])
        self.assertTrue(self.store.overview('device')['alarm']['critical'])

    def test_origin_and_run_scoped_event_uniqueness(self):
        # Same (node_id, boot_id, seq) accepted independently across device, simulated run A, and run B
        e_dev = envelope('heartbeat', 1, node='SG-HUB')
        e_dev.update(data_origin='device', boot_id='shared-boot')
        e_sim_a = envelope('heartbeat', 1, node='SG-HUB')
        e_sim_a.update(data_origin='simulated', boot_id='shared-boot', sim_run_id='SIM-A')
        e_sim_b = envelope('heartbeat', 1, node='SG-HUB')
        e_sim_b.update(data_origin='simulated', boot_id='shared-boot', sim_run_id='SIM-B')

        self.assertTrue(self.store.ingest(e_dev)['accepted'])
        self.assertTrue(self.store.ingest(e_sim_a)['accepted'])
        self.assertTrue(self.store.ingest(e_sim_b)['accepted'])
        # Exact repeat within same origin+run is deduplicated
        self.assertTrue(self.store.ingest(e_sim_a)['duplicate'])

    def test_simulated_enroll_cannot_overwrite_real_device(self):
        real = self.store.enroll_device('SG-PANEL', data_origin='device')
        with self.assertRaises(InvalidEvent):
            self.store.enroll_device('SG-PANEL', data_origin='simulated')
        # Real device credential stays intact and active
        self.assertIsNotNone(self.store.verify_device_token(real['token']))
        self.assertEqual(self.store.list_devices('device')[0]['data_origin'], 'device')

    def test_energy_partitioned_by_run_and_origin(self):
        for seq, run, pwr, ewh in ((1, 'SIM-1', 8.0, 1.0), (2, 'SIM-1', 8.0, 2.0), (1, 'SIM-2', 4.0, 10.0), (2, 'SIM-2', 4.0, 10.5)):
            e = envelope('panel.telemetry', seq, 'SG-P01', 'SG-PANEL')
            e.update(data_origin='simulated', boot_id=run, sim_run_id=run, voltage_v=5.0, current_a=pwr / 5.0, power_w=pwr, expected_power_w=10.0, energy_wh=ewh)
            self.store.ingest(e)

        sim_all = self.store.energy_summary(origin='simulated')
        self.assertTrue(sim_all['mixed_simulation_runs'])
        self.assertIsNone(sim_all['panels']['SG-P01']['avg_power_w'])  # never merged!
        self.assertAlmostEqual(sim_all['by_run']['SIM-1']['SG-P01']['energy_delta_wh'], 1.0)
        self.assertAlmostEqual(sim_all['by_run']['SIM-2']['SG-P01']['energy_delta_wh'], 0.5)

        all_origins = self.store.energy_summary(origin='all')
        self.assertIn('by_origin', all_origins)
        self.assertIn('simulated', all_origins['by_origin'])

    def test_all_scenarios_determinism_ground_truth_and_checkpoint_resume(self):
        names = [s['scenario'] for s in list_scenarios()]
        self.assertGreaterEqual(len(names), 13)
        for name in names:
            runner = SimulationRunner(scenario=name, seed=123)
            res = runner.run_all()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['data_origin'], 'simulated')
            # Observations never expose hidden ground truth labels
            for ev in runner.emitted_events:
                self.assertNotIn('true_label', ev)
                self.assertNotIn('cleanable', ev)

        # Determinism: same seed produces identical summary & event count
        r1 = SimulationRunner(scenario='gradual_dust', seed=99, run_id='SIM-DET').run_all()
        r2 = SimulationRunner(scenario='gradual_dust', seed=99, run_id='SIM-DET').run_all()
        self.assertEqual(r1, r2)

        # Checkpoint save/resume mid-scenario
        part = SimulationRunner(scenario='restart_recovery', seed=77, run_id='SIM-CKPT')
        for _ in range(5):
            part.step()
        ckpt = part.checkpoint()
        resumed = SimulationRunner.from_checkpoint(ckpt)
        self.assertEqual(resumed.step_index, 5)
        final = resumed.run_all()
        self.assertEqual(final['state'], 'completed')
        self.assertEqual(final['step_index'], final['total_steps'])

    def test_simulation_management_rest_apis(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        op_tok, sim_tok = 'stage-b-op-token', 'stage-b-sim-token'
        srv = create_server(host='127.0.0.1', port=port, db_path=Path(self.temp.name) / 'http.sqlite3',
                            operator_token=op_tok, device_token=sim_tok)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path, token=None, data=None):
                headers = {'Authorization': 'Bearer ' + token} if token else {}
                body = None
                if data is not None:
                    headers['Content-Type'] = 'application/json'
                    body = json.dumps(data).encode('utf-8')
                r = Request(f'http://127.0.0.1:{port}{path}', data=body, headers=headers)
                try:
                    with urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except HTTPError as err:
                    return err.code, json.loads(err.read())

            code, data = req('/api/v1/simulation/scenarios', token=op_tok)
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(data['scenarios']), 13)

            # Create paused run, step, pause, resume, reset
            code, run = req('/api/v1/simulation/runs', token=op_tok, data={'scenario': 'cloud_cover', 'seed': 11, 'auto_run': False})
            self.assertEqual(code, 201)
            rid = run['run_id']

            code, stepped = req(f'/api/v1/simulation/runs/{rid}/control', token=op_tok, data={'action': 'step'})
            self.assertEqual(code, 200)
            self.assertEqual(stepped['step_index'], 1)

            code, paused = req(f'/api/v1/simulation/runs/{rid}/control', token=op_tok, data={'action': 'pause'})
            self.assertEqual(paused['state'], 'paused')

            code, reset = req(f'/api/v1/simulation/runs/{rid}/control', token=op_tok, data={'action': 'reset'})
            self.assertEqual(reset['step_index'], 0)

            # Diagnostic GET omits ground_truth
            code, fetched = req(f'/api/v1/simulation/runs/{rid}', token=op_tok)
            self.assertEqual(code, 200)
            self.assertNotIn('ground_truth', fetched)

            # Viewer cannot create simulation runs
            req('/api/v1/users', token=op_tok, data={'username': 'v_sim', 'password': 'ViewerPassword!9', 'role': 'viewer'})
            _, login = req('/api/v1/auth/login', data={'username': 'v_sim', 'password': 'ViewerPassword!9'})
            self.assertEqual(req('/api/v1/simulation/runs', token=login['token'], data={'scenario': 'healthy'})[0], 403)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
