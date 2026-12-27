"""Stage E tests: E0 correctness fixes, E1 classical baseline, E2/E3/E4/E5 API & security."""
import hashlib
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.baseline_cv import (
    load_verified_json_artifact,
    predict_with_centroid,
    save_json_artifact,
    train_centroid_baseline,
)
from ai.datasets import group_split_items, validate_manifest
from ai.quality import DecoderUnavailableError, decode_image_safely
from backend.core import Store
from backend.engines.anomaly import evaluate_panel_samples
from backend.server import create_server
from simulator.lab.runner import SimulationRunner
from simulator.run import envelope


def _make_png(w=64, h=64):
    return b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>II', w, h) + b'\x08\x02\x00\x00\x00'


class StageEReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ev_dir = Path(self.temp.name) / 'evidence'
        self.ev_dir.mkdir()
        self.store = Store(Path(self.temp.name) / 'e.sqlite3', evidence_dir=self.ev_dir)

    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()

    # E0.1: Dropped camera packet must NOT be consumed by EvidenceGatedPolicy
    def test_e0_dropped_vision_packet_prevents_cleaning(self):
        runner = SimulationRunner(scenario='gradual_dust', seed=11, policy_name='evidence_gated')
        runner.network.drop_rate = 0.0
        orig_transmit = runner.network.transmit

        def drop_vision(rng, msg_type):
            if msg_type == 'vision.inspect.result':
                runner.network.dropped_count += 1
                return []
            return orig_transmit(rng, msg_type)

        runner.network.transmit = drop_vision
        res = runner.run_all()
        self.assertEqual(res['cleaning_count'], 0)
        self.assertGreater(res['network_dropped'], 0)

    # E0.2: Active mission aborts on command expiry, invalid panel, and sustained comm loss
    def test_e0_active_mission_expiry_invalid_panel_and_comm_loss(self):
        r1 = SimulationRunner(scenario='gradual_dust', seed=11, policy_name='evidence_gated')
        r1.mission = {'job_id': 'J1', 'panel_id': 'SG-P02', 'stage': 'cleaning', 'expires_step': 0, 'comm_loss_ticks': 0}
        r1.step_index = 2
        r1.step()
        self.assertIsNone(r1.mission)
        self.assertGreaterEqual(r1.metrics['maintenance_escalations'], 1)

        r2 = SimulationRunner(scenario='gradual_dust', seed=11, policy_name='evidence_gated')
        r2.mission = {'job_id': 'J2', 'panel_id': 'SG-P99', 'stage': 'cleaning', 'expires_step': 99, 'comm_loss_ticks': 0}
        r2.step()
        self.assertIsNone(r2.mission)
        self.assertEqual(r2.robot.state, 'stopped_safe')

        r3 = SimulationRunner(scenario='gradual_dust', seed=11, policy_name='evidence_gated', overrides={'network': {'drop_rate': 1.0}})
        r3.mission = {'job_id': 'J3', 'panel_id': 'SG-P02', 'stage': 'cleaning', 'expires_step': 99, 'comm_loss_ticks': 1}
        r3.step()
        self.assertIsNone(r3.mission)
        self.assertEqual(r3.robot.state, 'stopped_safe')

    # E0.3: Backend anomaly engine requires contiguous valid tail
    def test_e0_anomaly_engine_rejects_non_contiguous_tail(self):
        samples = [
            {'quality': 'valid', 'power_w': 5.0, 'expected_power_w': 10.0, 'reference_light_value': 0.8},
            {'quality': 'invalid', 'power_w': None, 'expected_power_w': 10.0, 'reference_light_value': 0.8},
            {'quality': 'valid', 'power_w': 5.0, 'expected_power_w': 10.0, 'reference_light_value': 0.8},
        ]
        res = evaluate_panel_samples(samples)
        self.assertFalse(res['anomaly_detected'])
        self.assertIn('NON_CONTIGUOUS_OR_INVALID_SAMPLE', res['reason_codes'])

    # E0.4 & E0.5: File hash check, duplicate rejection, and minimum 3 groups for split
    def test_e0_dataset_hash_mismatch_and_min_groups(self):
        img = Path(self.temp.name) / 'sample.png'
        img.write_bytes(b'real-content')
        bad_manifest = {
            'dataset_version': 'v1',
            'items': [{'session_id': 'S1', 'label': 'visible_soiling', 'sha256': '0' * 64, 'path': 'sample.png'}],
        }
        res = validate_manifest(bad_manifest, base_dir=self.temp.name)
        self.assertFalse(res['valid'])
        self.assertEqual(len(res['hash_mismatches']), 1)

        with self.assertRaises(ValueError):
            group_split_items([
                {'session_id': 'S1', 'label': 'apparently_clean', 'sha256': 'a' * 64},
                {'session_id': 'S2', 'label': 'visible_soiling', 'sha256': 'b' * 64},
            ])

    # E0.6: Full decoder fails safely when Pillow/OpenCV unavailable
    def test_e0_decoder_unavailable_fails_safely(self):
        from unittest import mock
        with mock.patch.dict('sys.modules', {'PIL': None, 'cv2': None, 'numpy': None}):
            with self.assertRaises(DecoderUnavailableError):
                decode_image_safely(_make_png(64, 64))

    # E0.7: Evidence trust verifies persisted image bytes & SHA-256 hash
    def test_e0_evidence_requires_persisted_verified_file(self):
        for i in range(1, 4):
            e = envelope('panel.telemetry', i, 'SG-P02', 'SG-PANEL')
            e.update(data_origin='device', voltage_v=5.0, current_a=1.0, power_w=5.0, expected_power_w=10.0, reference_light_value=0.8)
            self.store.ingest(e)

        data = b'sample-image-bytes'
        sha = hashlib.sha256(data).hexdigest()
        ev = self.store.record_evidence(
            'SG-P02', {'storage_key': 'ev1.png', 'sha256': sha, 'mime_type': 'image/png', 'size_bytes': len(data)},
            event_id='EV-1', roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling',
            data_origin='device', config_rev='CFG-1',
        )
        self.store.review_evidence(ev['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')

        # Missing file on disk -> untrusted
        miss = self.store.run_fusion('SG-P02', origin='device', event_id='EV-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(miss['decision']['reason_codes'], ['EVIDENCE_FILE_MISSING'])

        # Tampered file -> hash mismatch
        (self.ev_dir / 'ev1.png').write_bytes(b'tampered')
        bad = self.store.run_fusion('SG-P02', origin='device', event_id='EV-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
        self.assertEqual(bad['decision']['reason_codes'], ['EVIDENCE_HASH_MISMATCH'])

        # Correct persisted bytes -> trusted
        (self.ev_dir / 'ev1.png').write_bytes(data)
        ok = self.store.run_fusion('SG-P02', origin='device', event_id='EV-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
        self.assertTrue(ok['decision']['vision_trusted'])

    # E1: Classical baseline train, safe JSON artifact save/verify/load, abstention
    def test_e1_classical_baseline_and_safe_artifact(self):
        trained = train_centroid_baseline([
            {'label': 'apparently_clean', 'features': {'mean_val': 180.0, 'glare_ratio': 0.02}},
            {'label': 'visible_soiling', 'features': {'mean_val': 90.0, 'glare_ratio': 0.01}},
        ])
        self.assertTrue(trained['ok'])
        saved = save_json_artifact(trained, Path(self.temp.name) / 'baseline.json')
        loaded = load_verified_json_artifact(saved['path'], saved['sha256'])
        self.assertEqual(predict_with_centroid(loaded, {'mean_val': 92.0, 'glare_ratio': 0.01})['class'], 'visible_soiling')
        self.assertEqual(predict_with_centroid(loaded, {'mean_val': 999.0, 'glare_ratio': 0.0})['class'], 'unknown')

        with self.assertRaises(ValueError):
            save_json_artifact(trained, Path(self.temp.name) / 'bad.pkl')

    # E2/E3/E4/E5: auth/me, login rate limit, continuous SSE stream, stop, bounded benchmark, history pagination
    def test_e2_e3_e4_e5_server_hardening(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        op_tok, sim_tok = 'stage-e-op-tok', 'stage-e-sim-tok'
        srv = create_server(host='127.0.0.1', port=port, db_path=Path(self.temp.name) / 'srv.sqlite3',
                            operator_token=op_tok, device_token=sim_tok, evidence_dir=self.ev_dir)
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

            # /api/v1/auth/me
            code, body = req('/api/v1/auth/me', op_tok)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['role'], 'admin')

            # Continuous SSE stream returns multiple events
            code, stream_body = req('/api/v1/events/stream?interval=0.2&max_events=2&origin=simulated', op_tok)
            self.assertEqual(code, 200)
            self.assertIn(b'id: 1\n', stream_body)
            self.assertIn(b'id: 2\n', stream_body)

            # Bounded benchmark rejects >10 seeds
            code, _ = req('/api/v1/simulation/benchmarks', op_tok, {'seeds': list(range(12))})
            self.assertEqual(code, 422)

            # History pagination
            code, _ = req('/api/v1/history?limit=10&offset=0&origin=simulated', op_tok)
            self.assertEqual(code, 200)

            # Simulation stop control
            _, rraw = req('/api/v1/simulation/runs', op_tok, {'scenario': 'healthy', 'auto_run': False})
            rid = json.loads(rraw)['run_id']
            code, sraw = req(f'/api/v1/simulation/runs/{rid}/control', op_tok, {'action': 'stop'})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(sraw)['state'], 'stopped')

            # Login rate limiter returns 429 after 10 bad attempts
            statuses = [req('/api/v1/auth/login', data={'username': 'x', 'password': 'y'})[0] for _ in range(11)]
            self.assertIn(429, statuses)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
