"""Tests for v0.5 AI runtime, camera utilities, dataset store, and end-to-end CPU training."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai.capture import crop_roi, probe_cameras
from ai.dataset_store import add_labeled_sample, apply_grouped_split, dataset_summary
from ai.inference import predict_panel_image
from ai.train_cli import train_and_evaluate


def _make_textured_frame(cv2, np, color_bgr, seed=0):
    rng = np.random.default_rng(seed)
    base = np.full((120, 160, 3), color_bgr, dtype=np.uint8)
    # Add deterministic crisp checkerboard texture so blur_variance passes quality gate
    grid = ((np.indices((120, 160)).sum(axis=0) // 6) % 2) * 35
    noise = rng.integers(-8, 9, size=(120, 160), dtype=np.int16)
    out = np.clip(base.astype(np.int16) + grid[:, :, None] + noise[:, :, None], 40, 215).astype(np.uint8)
    return out


class V05CameraAndRuntimeTests(unittest.TestCase):
    def test_no_model_and_missing_opencv_abstain(self):
        res = predict_panel_image(panel_id='SG-P01', registered_model=None)
        self.assertEqual(res['class'], 'unknown')
        self.assertIn('NO_TRAINED_VISION_MODEL_INSTALLED', res['reason_codes'])
        self.assertFalse(res['physical_actuation_authorized'])

        with mock.patch.dict('sys.modules', {'cv2': None}):
            p = probe_cameras()
            self.assertFalse(p['ok'])
            self.assertEqual(p['reason'], 'OPENCV_NOT_INSTALLED')

    def test_end_to_end_dataset_train_verify_infer_and_abstentions(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest('OpenCV/NumPy not installed in pure-stdlib environment')

        with tempfile.TemporaryDirectory() as tmp:
            ds_dir = Path(tmp) / 'ds'
            out_dir = Path(tmp) / 'models'

            # Populate 4 distinct sessions across 2 synthetic-color test classes
            for i in range(4):
                clean = _make_textured_frame(cv2, np, (165, 110, 70), seed=10 + i)
                soiled = _make_textured_frame(cv2, np, (75, 120, 155), seed=50 + i)
                ok1, b1 = cv2.imencode('.png', clean)
                ok2, b2 = cv2.imencode('.png', soiled)
                self.assertTrue(ok1 and ok2)
                add_labeled_sample(ds_dir, b1.tobytes(), 'SG-P01', 'apparently_clean', f'SESS-{i}')
                add_labeled_sample(ds_dir, b2.tobytes(), 'SG-P02', 'visible_soiling', f'SESS-{i}')

                # Duplicate rejection check
                if i == 0:
                    with self.assertRaises(ValueError):
                        add_labeled_sample(ds_dir, b1.tobytes(), 'SG-P01', 'apparently_clean', f'SESS-{i}')

            summary = dataset_summary(ds_dir)
            self.assertEqual(summary['total_items'], 8)
            self.assertTrue(summary['ready_for_grouped_split'])
            self.assertTrue(summary['valid'])

            split_res = apply_grouped_split(ds_dir, seed=7)
            self.assertTrue(split_res['ok'])
            self.assertEqual(sum(split_res['splits'].values()), 8)

            # Train, validate, test, export verified JSON artifact
            report = train_and_evaluate(ds_dir, out_dir, seed=7, abstention_distance=90.0)
            self.assertTrue(report['ok'], report)
            art = report['artifact']
            self.assertEqual(len(art['sha256']), 64)
            self.assertIsNotNone(report['test_evaluation'])

            # Real CPU inference using SHA-256 verified artifact
            probe_img = _make_textured_frame(cv2, np, (163, 112, 72), seed=99)
            ok, raw_probe = cv2.imencode('.png', probe_img)
            self.assertTrue(ok)
            reg_model = {
                'status': 'evaluated',
                'version': 'classical-rgb-v1.0',
                'artifact_path': art['path'],
                'sha256': art['sha256'],
            }
            pred = predict_panel_image(
                image_bytes=raw_probe.tobytes(),
                panel_id='SG-P01',
                registered_model=reg_model,
                evidence_id='EVID-TEST',
                roi={'x': 0, 'y': 0, 'w': 140, 'h': 100},
                abstention_distance=90.0,
            )
            self.assertEqual(pred['quality'], 'valid', pred)
            self.assertEqual(pred['class'], 'apparently_clean')
            self.assertIsNotNone(pred['inference_ms'])
            self.assertEqual(pred['evidence_id'], 'EVID-TEST')
            self.assertFalse(pred['physical_actuation_authorized'])

            # Tampered SHA-256 must safely abstain
            bad_reg = dict(reg_model, sha256='0' * 64)
            tampered = predict_panel_image(image_bytes=raw_probe.tobytes(), panel_id='SG-P01', registered_model=bad_reg)
            self.assertEqual(tampered['class'], 'unknown')
            self.assertIn('ARTIFACT_INTEGRITY_FAILED', tampered['reason_codes'])

            # Dark frame must safely abstain on image quality gate
            dark = np.zeros((120, 160, 3), dtype=np.uint8)
            _, dark_bytes = cv2.imencode('.png', dark)
            q_fail = predict_panel_image(image_bytes=dark_bytes.tobytes(), panel_id='SG-P01', registered_model=reg_model)
            self.assertEqual(q_fail['class'], 'unknown')
            self.assertIn('IMAGE_QUALITY_ABSTENTION', q_fail['reason_codes'])
            self.assertIn('IMAGE_TOO_DARK', q_fail['reason_codes'])

            # ROI validation rejects negative/out-of-bounds ROIs strictly
            with self.assertRaises(ValueError):
                crop_roi(probe_img, {'x': -10, 'y': 10, 'w': 500, 'h': 50})
            cropped = crop_roi(probe_img, {'x': 0, 'y': 10, 'w': 140, 'h': 50})
            self.assertEqual(cropped.shape[:2], (50, 140))

    def test_camera_disconnect_and_http_ai_routes(self):
        import os
        import threading
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from backend.server import create_server

        with tempfile.TemporaryDirectory() as tmp:
            os.environ['SOLARGUARD_DATASET_DIR'] = str(Path(tmp) / 'ds')
            srv = create_server(host='127.0.0.1', port=0, db_path=Path(tmp) / 'api.sqlite3',
                                operator_token='op-tok-v5', device_token='dev-tok-v5',
                                evidence_dir=Path(tmp) / 'ev')
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f'http://127.0.0.1:{port}'
                hdr = {'Authorization': 'Bearer op-tok-v5', 'Content-Type': 'application/json'}
                with urlopen(Request(f'{base}/api/v1/ai/dataset/summary', headers=hdr), timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(json.loads(r.read())['total_items'], 0)
                with mock.patch('backend.server.capture_from_webcam', return_value={'ok': False, 'reason': 'CAMERA_NOT_AVAILABLE'}):
                    req = Request(f'{base}/api/v1/ai/camera/capture', data=b'{"panel_id":"SG-P01"}', headers=hdr)
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(req, timeout=3)
                    self.assertEqual(ctx.exception.code, 503)
                # Inference abstains honestly when no evaluated model registered
                req_inf = Request(f'{base}/api/v1/ai/infer', data=b'{"panel_id":"SG-P01"}', headers=hdr)
                with urlopen(req_inf, timeout=3) as r:
                    body = json.loads(r.read())
                    self.assertEqual(body['class'], 'unknown')
                    self.assertIn('NO_TRAINED_VISION_MODEL_INSTALLED', body['reason_codes'])
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.connection.close()
                os.environ.pop('SOLARGUARD_DATASET_DIR', None)
