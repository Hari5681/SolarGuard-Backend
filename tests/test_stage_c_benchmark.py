"""Stage C tests: closed-loop mission execution, deterministic checkpoints, GT isolation, 4 policies & benchmarks."""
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
from simulator.lab.benchmark import benchmark_to_csv, benchmark_to_markdown, run_benchmark
from simulator.lab.policies import PolicyObservation
from simulator.lab.runner import SimulationRunner
from simulator.run import envelope


class StageCClosedLoopAndBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'stage_c.sqlite3')

    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()

    def test_virtual_clock_sink_accepts_sim_but_keeps_device_strict(self):
        runner = SimulationRunner(scenario='gradual_dust', seed=10, policy_name='evidence_gated')
        res = runner.run_all(sink=self.store.ingest_simulated_virtual)
        self.assertEqual(res['state'], 'completed')
        self.assertGreater(len(self.store.recent(origin='simulated', limit=500)), 20)
        # Default device view stays strictly empty!
        self.assertFalse(any(self.store.overview()['panels'].values()))

        # Virtual sink rejects real device events
        dev = envelope('heartbeat', 1, node='SG-PANEL')
        dev.update(data_origin='device', source_time_utc='2020-01-01T00:00:00+00:00')
        with self.assertRaises(InvalidEvent):
            self.store.ingest_simulated_virtual(dev)
        # Normal device ingest still rejects stale device timestamps
        with self.assertRaises(InvalidEvent):
            self.store.ingest(dev)

    def test_cleaning_effect_and_non_cleanable_fault_persists(self):
        # Soiled panel recovers after evidence-gated cleaning
        dust = SimulationRunner(scenario='long_gradual_dust', seed=11, policy_name='evidence_gated')
        dust_res = dust.run_all()
        self.assertGreaterEqual(dust_res['cleaning_count'], 1)
        self.assertGreaterEqual(dust_res['mission_successes'], 1)
        self.assertGreater(dust_res['robot_energy_wh'], 0)
        self.assertLess(dust_res['battery_soc'], 90.0)

        # Shading cannot be fixed by cleaning; evidence-gated abstains instead of falsely cleaning
        shade = SimulationRunner(scenario='shading', seed=11, policy_name='evidence_gated')
        shade_res = shade.run_all()
        self.assertEqual(shade_res['cleaning_count'], 0)
        self.assertEqual(shade_res['false_dispatches'], 0)
        self.assertGreater(shade_res['abstentions'], 0)

        # Electrical threshold attempts cleaning on shading -> recorded as false_dispatch & escalated
        shade_thr = SimulationRunner(scenario='shading', seed=11, policy_name='electrical_threshold')
        shade_thr_res = shade_thr.run_all()
        self.assertGreaterEqual(shade_thr_res['false_dispatches'], 1)
        self.assertGreaterEqual(shade_thr_res['maintenance_escalations'], 1)

    def test_safety_refusal_dock_failure_and_missing_ack(self):
        estop = SimulationRunner(scenario='emergency_stop', seed=5, policy_name='evidence_gated').run_all()
        self.assertEqual(estop['cleaning_count'], 0)
        self.assertGreaterEqual(estop['blocked_safety'], 1)

        low_bat = SimulationRunner(scenario='low_battery', seed=5, policy_name='evidence_gated').run_all()
        self.assertEqual(low_bat['cleaning_count'], 0)
        self.assertGreaterEqual(low_bat['blocked_safety'], 1)

        dock_fail = SimulationRunner(scenario='failed_docking', seed=5, policy_name='evidence_gated').run_all()
        self.assertGreaterEqual(dock_fail['failed_docking'], 1)
        self.assertGreaterEqual(dock_fail['maintenance_escalations'], 1)

        miss_ack = SimulationRunner(scenario='missing_ack', seed=5, policy_name='evidence_gated').run_all()
        self.assertEqual(miss_ack['cleaning_count'], 0)
        self.assertGreaterEqual(miss_ack['maintenance_escalations'], 1)

    def test_exact_deterministic_checkpoint_equivalence_and_reset_revision(self):
        # Uninterrupted execution
        full = SimulationRunner(scenario='long_gradual_dust', seed=42, run_id='SIM-EQ', policy_name='evidence_gated')
        full_res = full.run_all()

        # Interrupted at step 15, checkpointed, serialized to JSON, restored, finished
        part = SimulationRunner(scenario='long_gradual_dust', seed=42, run_id='SIM-EQ', policy_name='evidence_gated')
        for _ in range(15):
            part.step()
        raw = json.dumps(part.checkpoint())
        resumed = SimulationRunner.from_checkpoint(json.loads(raw))
        res_res = resumed.run_all()

        self.assertEqual(full_res, res_res)
        self.assertEqual(full.emitted_events, resumed.emitted_events)

        # Reset creates a NEW run revision rather than reusing old event IDs
        old_id = resumed.run_id
        resumed.reset()
        self.assertNotEqual(resumed.run_id, old_id)
        self.assertTrue(resumed.run_id.endswith('-r1'))
        self.assertEqual(resumed.step_index, 0)

    def test_ground_truth_isolation_from_policy_observation(self):
        forbidden = {'true_label', 'cleanable', 'expected_outcome', 'scenario_name', 'manifest', 'checkpoint'}
        fields = set(PolicyObservation.__dataclass_fields__.keys())
        self.assertFalse(fields & forbidden)

    def test_four_policy_benchmark_energy_accounting_and_exports(self):
        report = run_benchmark(
            scenarios=('healthy', 'shading', 'long_gradual_dust', 'long_mixed_soiling_and_shade'),
            seeds=(11, 22),
        )
        self.assertEqual(report['data_origin'], 'simulated')
        self.assertFalse(report['calibrated'])
        self.assertEqual(set(report['aggregates'].keys()), {'no_clean', 'fixed_schedule', 'electrical_threshold', 'evidence_gated'})

        for row in report['rows']:
            expected_net = round(row['recovered_energy_wh'] - row['robot_energy_wh'], 6)
            self.assertAlmostEqual(row['net_energy_wh'], expected_net, places=5)

        csv_bytes = benchmark_to_csv(report)
        self.assertIn(b'net_energy_wh', csv_bytes)
        md = benchmark_to_markdown(report)
        self.assertIn('Synthetic uncalibrated', md)

    def test_benchmark_and_live_run_rest_apis(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        op_tok, sim_tok = 'stage-c-op-tok', 'stage-c-sim-tok'
        srv = create_server(host='127.0.0.1', port=port, db_path=Path(self.temp.name) / 'http.sqlite3',
                            operator_token=op_tok, device_token=sim_tok)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path, token=None, data=None):
                headers = {'Authorization': 'Bearer ' + token} if token else {}
                body = json.dumps(data).encode('utf-8') if data is not None else None
                if body is not None:
                    headers['Content-Type'] = 'application/json'
                r = Request(f'http://127.0.0.1:{port}{path}', data=body, headers=headers)
                try:
                    with urlopen(r, timeout=10) as resp:
                        return resp.status, resp.read()
                except HTTPError as err:
                    return err.code, err.read()

            # Run with policy + live virtual ingestion
            code, raw = req('/api/v1/simulation/runs', op_tok, {
                'scenario': 'gradual_dust', 'seed': 12, 'policy': 'evidence_gated', 'ingest_events': True,
            })
            self.assertEqual(code, 201)
            rid = json.loads(raw)['run_id']

            # Public run projection excludes BOTH ground_truth AND checkpoint
            code, run_body = req(f'/api/v1/simulation/runs/{rid}', op_tok)
            parsed_run = json.loads(run_body)
            self.assertEqual(code, 200)
            self.assertNotIn('ground_truth', parsed_run)
            self.assertNotIn('checkpoint', parsed_run)

            # Create & export benchmark
            code, b_raw = req('/api/v1/simulation/benchmarks', op_tok, {
                'scenarios': ['shading', 'long_gradual_dust'], 'seeds': [11],
            })
            self.assertEqual(code, 201)
            bid = json.loads(b_raw)['bench_id']
            code, csv_raw = req(f'/api/v1/simulation/benchmarks/{bid}/export.csv', op_tok)
            self.assertEqual(code, 200)
            self.assertIn(b'evidence_gated', csv_raw)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
