"""Stage D tests: D0 mandatory simulation corrections + D1-D7 AI pipeline, evaluation & security."""
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.capture import get_roi_config
from ai.datasets import group_split_items, validate_manifest
from ai.evaluation import evaluate_predictions
from ai.inference import predict_panel_image, recommend_candidates
from ai.quality import parse_image_dimensions
from backend.engines.fusion import fuse_evidence
from backend.security import validate_image_upload, verify_artifact_sha256
from backend.server import create_server
from simulator.lab.benchmark import run_benchmark
from simulator.lab.policies import PolicyObservation, ThresholdPolicy
from simulator.lab.runner import SimulationRunner


def _make_png(width, height):
    return b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>II', width, height) + b'\x08\x02\x00\x00\x00'


class StageDD0AndAITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    # D0.1: Persistence MUST reset on missing, invalid, or low-light observation
    def test_d0_persistence_resets_across_invalid_or_missing_readings(self):
        policy = ThresholdPolicy()
        low = {'quality': 'valid', 'power_w': 5.0, 'expected_power_w': 10.0, 'reference_light_value': 0.8}
        bad = {'quality': 'invalid', 'power_w': None, 'expected_power_w': 10.0, 'reference_light_value': 0.8}
        # 2 low samples
        policy.decide(PolicyObservation(0, {'SG-P02': low}, False, 85.0, True, False))
        policy.decide(PolicyObservation(1, {'SG-P02': low}, False, 85.0, True, False))
        # Gap / invalid resets persistence
        policy.decide(PolicyObservation(2, {'SG-P02': bad}, False, 85.0, True, False))
        # 1 more low sample MUST NOT trigger persistence=3!
        dec = policy.decide(PolicyObservation(3, {'SG-P02': low}, False, 85.0, True, False))
        self.assertIsNone(dec['target_panel'])

        # Missing dropped packet also resets persistence
        policy.decide(PolicyObservation(4, {'SG-P02': low}, False, 85.0, True, False))
        policy.decide(PolicyObservation(5, {}, False, 85.0, True, False))
        dec2 = policy.decide(PolicyObservation(6, {'SG-P02': low}, False, 85.0, True, False))
        self.assertIsNone(dec2['target_panel'])

    # D0.2: Safety interlocks rechecked during active mission stages (cleaning/returning)
    def test_d0_active_stage_safety_abort(self):
        runner = SimulationRunner(scenario='gradual_dust', seed=11, policy_name='evidence_gated')
        # Advance until mission enters cleaning stage
        for _ in range(12):
            runner.step()
            if runner.mission and runner.mission['stage'] == 'cleaning':
                break
        self.assertIsNotNone(runner.mission)
        self.assertEqual(runner.mission['stage'], 'cleaning')
        # Trip hardware emergency stop mid-mission!
        runner.robot.stop_active = True
        runner.step()
        self.assertIsNone(runner.mission)
        self.assertEqual(runner.robot.state, 'stopped_safe')
        self.assertGreaterEqual(runner.metrics['blocked_safety'], 1)
        self.assertGreaterEqual(runner.metrics['maintenance_escalations'], 1)

    # D0.3: Dropped packets are NOT delivered to policy
    def test_d0_dropped_packets_not_seen_by_policy(self):
        seen_steps = []

        class SpyPolicy:
            name = 'spy'
            def decide(self, obs):
                seen_steps.append(bool(obs.telemetry))
                return {'target_panel': None, 'reason': 'SPY', 'inspections': 0, 'abstained': False}
            def checkpoint(self): return {}
            def restore(self, d): pass

        runner = SimulationRunner(scenario='healthy', seed=7, policy=SpyPolicy(), overrides={'network': {'drop_rate': 1.0}})
        runner.run_all()
        self.assertTrue(len(seen_steps) > 0)
        self.assertFalse(any(seen_steps))

    # D0.4 & D0.5: Per-panel/per-episode missed-cleaning metrics & benchmark v2.0
    def test_d0_missed_metrics_and_benchmark_v2(self):
        report = run_benchmark(scenarios=('healthy', 'mixed_faults', 'long_gradual_dust'), seeds=(11,))
        self.assertEqual(report['benchmark_version'], '2.0')
        dust_nc = next(r for r in report['rows'] if r['scenario'] == 'long_gradual_dust' and r['policy'] == 'no_clean')
        self.assertEqual(dust_nc['cleanable_panels'], 1)
        self.assertEqual(dust_nc['missed_cleanable_panels'], 1)
        self.assertGreaterEqual(dust_nc['cleanable_episodes'], 1)

    # D2/D7: Image binary header dimension parsing, pixel limit & unsafe model artifact rejection
    def test_d7_image_dimensions_and_artifact_security(self):
        self.assertEqual(parse_image_dimensions(_make_png(128, 96)), (128, 96, 'image/png'))
        with self.assertRaises(ValueError):
            validate_image_upload(_make_png(8, 8), 'tiny.png')
        with self.assertRaises(ValueError):
            validate_image_upload(_make_png(5000, 5000), 'bomb.png')

        # Reject pickle deserialization formats
        bad_pkl = Path(self.temp.name) / 'evil.pkl'
        bad_pkl.write_bytes(b'data')
        with self.assertRaises(ValueError):
            verify_artifact_sha256(bad_pkl, '0' * 64)

        good_onnx = Path(self.temp.name) / 'model.onnx'
        good_onnx.write_bytes(b'onnx-placeholder')
        import hashlib
        good_sha = hashlib.sha256(b'onnx-placeholder').hexdigest()
        self.assertTrue(verify_artifact_sha256(good_onnx, good_sha)['verified'])
        with self.assertRaises(ValueError):
            verify_artifact_sha256(good_onnx, 'f' * 64)

    # D3: Dataset manifest validation, duplicates & leak-free grouped split
    def test_d3_dataset_manifest_duplicates_and_leakage(self):
        items = [
            {'session_id': 'S1', 'scene_id': 'A', 'label': 'visible_soiling', 'sha256': '1' * 64, 'split': 'train'},
            {'session_id': 'S1', 'scene_id': 'A', 'label': 'visible_soiling', 'sha256': '1' * 64, 'split': 'test'},
            {'session_id': 'S2', 'scene_id': 'B', 'label': 'visible_debris', 'sha256': '2' * 64, 'split': 'val'},
        ]
        res = validate_manifest({'dataset_version': 'ds-v0.1', 'items': items})
        self.assertFalse(res['valid'])
        self.assertEqual(len(res['duplicates']), 1)
        self.assertGreaterEqual(len(res['split_leakage']), 2)
        self.assertEqual(res['class_balance']['visible_debris'], 1)

        clean_items = [
            {'session_id': f'S{i}', 'scene_id': f'C{i}', 'label': 'apparently_clean', 'sha256': f'{i}' * 64}
            for i in range(1, 7)
        ]
        split_out = group_split_items(clean_items, seed=42)
        self.assertEqual(set(x['split'] for x in split_out), {'train', 'val', 'test'})

    # D4/D5/D6: Honest no-model inference, evaluation metrics & extended fusion
    def test_d4_d5_d6_inference_evaluation_and_fusion(self):
        inf = predict_panel_image(panel_id='SG-P01', registered_model=None)
        self.assertEqual(inf['reason_codes'], ['NO_TRAINED_VISION_MODEL_INSTALLED'])
        self.assertFalse(inf['physical_actuation_authorized'])
        self.assertFalse(recommend_candidates()['gpu_required'])

        ev = evaluate_predictions([
            {'y_true': 'visible_soiling', 'y_pred': 'visible_soiling', 'latency_ms': 12.0},
            {'y_true': 'shading', 'y_pred': 'visible_soiling', 'latency_ms': 10.0},
            {'y_true': 'visible_damage', 'y_pred': 'unknown', 'latency_ms': 11.0},
        ], dataset_version='ds-test', model_version='cand-v0', split='test', data_origin='synthetic_fixture')
        self.assertAlmostEqual(ev['false_cleaning_recommendation_rate'], 0.5)
        self.assertAlmostEqual(ev['abstention_rate'], round(1 / 3, 4), places=4)
        self.assertEqual(len(ev['failure_cases']), 2)

        # Extended fusion: last_clean_failed escalates; repeated unknown requests reinspection
        d_fail = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'visible_soiling', 'quality': 'valid'}, last_clean_failed=True)
        self.assertEqual(d_fail['recommended_action'], 'manual_inspection')
        d_re = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'unknown', 'quality': 'unknown'}, recent_fault_count=3)
        self.assertEqual(d_re['recommended_action'], 'reinspection_required')
        self.assertEqual(get_roi_config()['calibration_status'], 'uncalibrated')

    # D7 API smoke
    def test_d7_ai_and_evidence_endpoints(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        op_tok, sim_tok = 'stage-d-op-tok', 'stage-d-sim-tok'
        srv = create_server(host='127.0.0.1', port=port, db_path=Path(self.temp.name) / 'd.sqlite3',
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
                    with urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except HTTPError as err:
                    return err.code, json.loads(err.read())

            self.assertEqual(req('/api/v1/evidence')[0], 401)
            self.assertEqual(req('/api/v1/evidence', op_tok)[0], 200)
            code, classes = req('/api/v1/ai/classes', op_tok)
            self.assertEqual(code, 200)
            self.assertIn('visible_debris', classes['classes'])
            self.assertEqual(req('/api/v1/ai/roi-config', op_tok)[0], 200)
            self.assertEqual(req('/api/v1/ai/candidates', op_tok)[0], 200)
            code, inf = req('/api/v1/ai/infer', op_tok, {'panel_id': 'SG-P01'})
            self.assertEqual(code, 200)
            self.assertEqual(inf['reason_codes'], ['NO_TRAINED_VISION_MODEL_INSTALLED'])
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
