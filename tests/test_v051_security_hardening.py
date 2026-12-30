"""v0.5.1 AI reliability & security hardening regression tests."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.baseline_cv import PREPROCESS_VERSION, extract_classical_features, save_json_artifact, train_centroid_baseline
from ai.capture import validate_and_crop_roi
from ai.dataset_store import add_labeled_sample, apply_grouped_split, dataset_summary
from ai.inference import predict_panel_image
from ai.train_cli import train_and_evaluate
from backend.core import InvalidEvent, Store
from backend.database import SCHEMA_VERSION
from backend.server import create_server


def _textured_png(cv2, np, bgr, seed=0):
    rng = np.random.default_rng(seed)
    base = np.full((120, 160, 3), bgr, dtype=np.uint8)
    grid = ((np.indices((120, 160)).sum(axis=0) // 6) % 2) * 35
    frame = np.clip(base.astype(np.int16) + grid[:, :, None] + rng.integers(-8, 9, size=(120, 160, 1)), 40, 215).astype(np.uint8)
    ok, buf = cv2.imencode('.png', frame)
    assert ok
    return frame, buf.tobytes()


class V051SecurityHardeningTests(unittest.TestCase):
    def test_schema_v7_and_model_registration_activation_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / 'models'
            models_dir.mkdir()
            st = Store(Path(tmp) / 's.sqlite3', evidence_dir=Path(tmp) / 'ev')
            try:
                self.assertEqual(st.connection.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(SCHEMA_VERSION, 7)

                # Non-real debug artifact must be REJECTED
                bad = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v0-bad',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'synthetic_fixture',
                    'debug_nonreal': True,
                    'prototypes': {},
                }, models_dir / 'bad.json')
                with self.assertRaises(InvalidEvent):
                    st.register_vision_model('sg-vis', 'v0-bad', bad['path'], bad['sha256'], models_dir=models_dir)

                # Path traversal outside models_dir must be REJECTED
                outside = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v0-out',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'real_image',
                    'debug_nonreal': False,
                    'prototypes': {'apparently_clean': {'mean_r': 100.0}},
                }, Path(tmp) / 'outside.json')
                with self.assertRaises(InvalidEvent):
                    st.register_vision_model('sg-vis', 'v0-out', outside['path'], outside['sha256'], models_dir=models_dir)

                # Register two valid evaluated real-image metadata artifacts, activate v1 -> v2 -> rollback to v1
                m1 = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v1.0',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'real_image',
                    'debug_nonreal': False,
                    'prototypes': {'apparently_clean': {'mean_r': 120.0}},
                }, models_dir / 'm1.json')
                m2 = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v2.0',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'real_image',
                    'debug_nonreal': False,
                    'prototypes': {'apparently_clean': {'mean_r': 125.0}},
                }, models_dir / 'm2.json')
                good_eval = {'split': 'test', 'data_origin': 'real_image', 'sample_count': 12, 'macro_f1': 0.84}
                st.register_vision_model('sg-vis', 'v1.0', m1['path'], m1['sha256'], eval_metrics=good_eval, models_dir=models_dir)
                st.register_vision_model('sg-vis', 'v2.0', m2['path'], m2['sha256'], eval_metrics=good_eval, models_dir=models_dir)
                self.assertIsNone(st.get_active_vision_model('sg-vis'))

                st.activate_vision_model('sg-vis', 'v1.0', actor='admin1')
                self.assertEqual(st.get_active_vision_model('sg-vis')['version'], 'v1.0')

                st.activate_vision_model('sg-vis', 'v2.0', actor='admin1')
                self.assertEqual(st.get_active_vision_model('sg-vis')['version'], 'v2.0')

                rb = st.rollback_vision_model('sg-vis', actor='admin1')
                self.assertEqual(rb['version'], 'v1.0')
                self.assertEqual(st.get_active_vision_model('sg-vis')['version'], 'v1.0')
                actions = [r['action'] for r in st.list_model_audit('sg-vis')]
                self.assertIn('rollback', actions)
                self.assertIn('deactivate', actions)
            finally:
                st.connection.close()

    def test_http_blocks_client_artifact_override_and_verifies_evidence(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('OpenCV/NumPy required')

        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = Path(tmp) / 'ev'
            models_dir = Path(tmp) / 'models'
            ev_dir.mkdir()
            models_dir.mkdir()
            os.environ['SOLARGUARD_MODELS_DIR'] = str(models_dir)
            srv = create_server(host='127.0.0.1', port=0, db_path=Path(tmp) / 'h.sqlite3',
                                operator_token='op-v51', device_token='dev-v51', evidence_dir=ev_dir)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f'http://127.0.0.1:{port}'
                hdr = {'Authorization': 'Bearer op-v51', 'Content-Type': 'application/json'}

                # 1. Client-supplied artifact_path/expected_sha256 MUST return 403
                bad_req = Request(
                    f'{base}/api/v1/ai/infer',
                    data=json.dumps({'panel_id': 'SG-P01', 'artifact_path': '/etc/passwd', 'expected_sha256': '0' * 64}).encode(),
                    headers=hdr,
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 403)
                self.assertIn(b'CLIENT_ARTIFACT_OVERRIDE_FORBIDDEN', ctx.exception.read())

                # 2. Record evidence for SG-P01 under simulated run SIM-A
                _, raw = _textured_png(cv2, np, (140, 110, 90), seed=3)
                up = Request(f'{base}/api/v1/evidence/upload', data=json.dumps({
                    'panel_id': 'SG-P01',
                    'roi_id': 'SG-P01-ROI',
                    'data_origin': 'simulated',
                    'sim_run_id': 'SIM-A',
                    'config_rev': 'CFG-1',
                    'filename': 'cap.png',
                    'data_base64': base64.b64encode(raw).decode('ascii'),
                }).encode(), headers=hdr)
                with urlopen(up, timeout=3) as r:
                    ev = json.loads(r.read())

                # Cross-panel inference must abstain & persist
                req_xp = Request(f'{base}/api/v1/ai/infer', data=json.dumps({
                    'panel_id': 'SG-P02', 'data_origin': 'simulated', 'sim_run_id': 'SIM-A', 'evidence_id': ev['evidence_id'],
                }).encode(), headers=hdr)
                with urlopen(req_xp, timeout=3) as r:
                    res = json.loads(r.read())
                    self.assertIn('EVIDENCE_PANEL_MISMATCH', res['reason_codes'])
                    self.assertTrue(res['inference_id'].startswith('INF-'))

                # Cross-run inference must abstain
                req_xr = Request(f'{base}/api/v1/ai/infer', data=json.dumps({
                    'panel_id': 'SG-P01', 'data_origin': 'simulated', 'sim_run_id': 'SIM-B', 'evidence_id': ev['evidence_id'],
                }).encode(), headers=hdr)
                with urlopen(req_xr, timeout=3) as r:
                    self.assertIn('EVIDENCE_SIM_RUN_MISMATCH', json.loads(r.read())['reason_codes'])

                # Verify persisted inference log endpoint
                with urlopen(Request(f'{base}/api/v1/ai/inferences', headers=hdr), timeout=3) as r:
                    infs = json.loads(r.read())['inferences']
                    self.assertGreaterEqual(len(infs), 2)
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.connection.close()
                os.environ.pop('SOLARGUARD_MODELS_DIR', None)

    def test_strict_roi_poor_quality_nonreal_and_concurrent_manifest(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('OpenCV/NumPy required')

        frame, _ = _textured_png(cv2, np, (140, 110, 90), seed=1)
        for bad_roi in (
            {'x': -1, 'y': 0, 'w': 40, 'h': 40},
            {'x': 150, 'y': 0, 'w': 40, 'h': 40},
            {'x': 0, 'y': 0, 'w': 8, 'h': 40},
            {'x': 0, 'y': 0, 'w': '40', 'h': 40},
        ):
            with self.assertRaises(ValueError):
                validate_and_crop_roi(frame, bad_roi)

        with tempfile.TemporaryDirectory() as tmp:
            ds_dir = Path(tmp) / 'ds'
            # Dark poor-quality frame must be rejected
            dark = np.zeros((120, 160, 3), dtype=np.uint8)
            _, dark_bytes = cv2.imencode('.png', dark)
            with self.assertRaises(ValueError) as ctx:
                add_labeled_sample(ds_dir, dark_bytes.tobytes(), 'SG-P01', 'apparently_clean', 'S0')
            self.assertIn('IMAGE_QUALITY_REJECTED', str(ctx.exception))

            # Concurrent writes across 8 threads must not lose samples or corrupt JSON
            samples = [_textured_png(cv2, np, (120 + i * 5, 110, 90), seed=20 + i)[1] for i in range(8)]
            def worker(idx):
                return add_labeled_sample(ds_dir, samples[idx], 'SG-P01', 'apparently_clean', f'SESS-{idx % 4}', data_origin='synthetic_fixture')
            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(worker, range(8)))
            summ = dataset_summary(ds_dir)
            self.assertEqual(summ['total_items'], 8)
            self.assertTrue(summ['valid'])

            # Grouped split verifies all three splits are non-empty
            sp = apply_grouped_split(ds_dir, seed=12)
            self.assertTrue(all(v > 0 for v in sp['splits'].values()))

            # Non-real samples forbidden for verified training unless debug flag passed
            refused = train_and_evaluate(ds_dir, Path(tmp) / 'out', allow_nonreal_debug=False)
            self.assertFalse(refused['ok'])
            self.assertEqual(refused['reason'], 'NONREAL_SAMPLES_FORBIDDEN')

            # Preprocess version mismatch rejected at inference
            ok, probe = cv2.imencode('.png', frame)
            m_bad_prep = save_json_artifact({
                'format': 'solarguard-json-prototype-v1',
                'model_version': 'old-prep',
                'preprocess_version': 'legacy-v0',
                'prototypes': {'apparently_clean': {'mean_r': 100.0}},
            }, Path(tmp) / 'old.json')
            out = predict_panel_image(probe.tobytes(), 'SG-P01', {
                'status': 'evaluated', 'version': 'old-prep', 'artifact_path': m_bad_prep['path'], 'sha256': m_bad_prep['sha256'],
            })
            self.assertIn('PREPROCESS_VERSION_MISMATCH', out['reason_codes'])
