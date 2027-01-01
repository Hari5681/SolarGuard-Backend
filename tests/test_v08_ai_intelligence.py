"""v0.8 tests: extended OpenCV features, margin uncertainty, MobileNetV3 CPU pipeline honesty,
evaluation comparisons, configurable SQLite v8 thresholds, thermal derating, explainable
fusion checklists, before/after cleaning comparisons, priority ranking, and RBAC."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.baseline_cv import extract_extended_features, predict_with_centroid
from ai.evaluation import compare_evaluations, evaluate_predictions
from ai.mobilenet_pipeline import (
    MOBILENET_SPEC,
    get_pipeline_status,
    predict_mobilenet_onnx_cpu,
    train_mobilenet_v3_small_cpu,
)
from backend.core import Store
from backend.database import SCHEMA_VERSION
from backend.engines.anomaly import evaluate_panel_samples
from backend.engines.fusion import fuse_evidence
from backend.engines.predictive import build_cleaning_priority_queue
from backend.engines.thresholds import DEFAULT_THRESHOLDS, validate_thresholds
from backend.server import create_server


class V08AiIntelligenceTests(unittest.TestCase):
    def test_thresholds_validation_and_persistence(self):
        self.assertEqual(SCHEMA_VERSION, 8)
        merged = validate_thresholds({'low_perf_ratio': 0.75, 'persistence_samples': 4})
        self.assertEqual(merged['low_perf_ratio'], 0.75)
        self.assertEqual(merged['persistence_samples'], 4)
        for bad in (
            {'unknown_key': 1.0},
            {'low_perf_ratio': 0.90, 'recovery_perf_ratio': 0.85},
            {'low_perf_ratio': 0.55, 'critical_perf_ratio': 0.55},
            {'persistence_samples': True},
            {'persistence_samples': 1.5},
            {'robot_energy_wh': float('nan')},
        ):
            with self.assertRaises(ValueError):
                validate_thresholds(bad)

        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / 'v8.sqlite3')
            try:
                self.assertEqual(st.schema_version, 8)
                self.assertEqual(st.get_thresholds()['low_perf_ratio'], DEFAULT_THRESHOLDS['low_perf_ratio'])
                saved = st.update_thresholds({'low_perf_ratio': 0.72, 'temp_warning_c': 60.0}, actor='admin1')
                self.assertEqual(saved['low_perf_ratio'], 0.72)
                self.assertEqual(st.get_thresholds()['temp_warning_c'], 60.0)
            finally:
                st.connection.close()

    def test_anomaly_thermal_warning_and_fusion_maintenance_steps(self):
        samples = [
            {'quality': 'valid', 'power_w': 6.0, 'expected_power_w': 10.0, 'reference_light_value': 0.8, 'panel_temp_c': 68.0}
            for _ in range(3)
        ]
        res = evaluate_panel_samples(samples, low_perf_ratio=0.80, critical_ratio=0.50, temp_warning_c=65.0)
        self.assertTrue(res['anomaly_detected'])
        self.assertEqual(res['severity'], 'warning')
        self.assertTrue(res['temp_warning'])
        self.assertEqual(res['deficit_pct'], 40.0)
        self.assertIn('THERMAL_DERATING_WARNING', res['reason_codes'])
        self.assertIn('68.0', res['explanation'])

        dec = fuse_evidence(
            'SG-P02', 'persistent_anomaly',
            vision_event={'class': 'visible_soiling', 'quality': 'valid', 'evidence_id': 'EVID-1'},
            vision_trusted=True,
        )
        self.assertEqual(dec['recommended_action'], 'cleaning_candidate')
        self.assertTrue(len(dec['maintenance_steps']) >= 2)
        self.assertFalse(dec['physical_actuation_authorized'])
        self.assertIn('vision=visible_soiling', dec['evidence_summary'])

        abstained = fuse_evidence('SG-P02', 'persistent_anomaly', vision_trusted=False, vision_trust_reason='NO_STORED_EVIDENCE_ID')
        self.assertEqual(abstained['uncertainty'], 'high')
        self.assertIn('abstained', abstained['confidence_note'].lower())

    def test_centroid_margin_uncertainty_and_extended_opencv_features(self):
        art = {
            'format': 'solarguard-json-prototype-v1',
            'model_version': 'test-v1.2',
            'prototypes': {
                'visible_soiling': {'a': 10.0, 'b': 10.0},
                'shading': {'a': 12.0, 'b': 10.0},
            },
        }
        # Point equidistant between two classes must abstain on margin!
        amb = predict_with_centroid(art, {'a': 11.0, 'b': 10.0}, abstention_distance=60.0, min_margin=2.0)
        self.assertEqual(amb['class'], 'unknown')
        self.assertEqual(amb['uncertainty'], 'high')
        self.assertIn('AMBIGUOUS_CLASS_MARGIN', amb['reason_codes'])

        clear = predict_with_centroid(art, {'a': 10.0, 'b': 10.0}, abstention_distance=60.0, min_margin=1.0)
        self.assertEqual(clear['class'], 'visible_soiling')
        self.assertGreaterEqual(clear['margin'], 1.9)

        try:
            import cv2
            import numpy as np
        except ImportError:
            return
        frame = np.full((128, 128, 3), 120, dtype=np.uint8)
        cv2.rectangle(frame, (16, 16), (112, 112), (40, 140, 180), 2)
        ext = extract_extended_features(frame)
        self.assertTrue(ext['ok'])
        self.assertEqual(len(ext['features']), 14)
        for key in ('edge_density', 'color_entropy', 'brown_yellow_ratio', 'shadow_contrast', 'spatial_uniformity'):
            self.assertIn(key, ext['features'])

    def test_evaluation_metrics_comparison_and_mobilenet_honest_abstention(self):
        e1 = evaluate_predictions([
            {'y_true': 'visible_soiling', 'y_pred': 'visible_soiling', 'latency_ms': 10.0},
            {'y_true': 'shading', 'y_pred': 'unknown', 'latency_ms': 12.0},
            {'y_true': 'apparently_clean', 'y_pred': 'apparently_clean', 'latency_ms': 11.0},
        ], dataset_version='ds-1', model_version='m1', split='test', data_origin='synthetic_fixture')
        self.assertAlmostEqual(e1['accuracy'], 0.6667, places=3)
        self.assertFalse(e1['calibrated_probabilities'])
        self.assertEqual(e1['latency_p50_ms'], 11.0)

        e2 = evaluate_predictions([
            {'y_true': 'visible_soiling', 'y_pred': 'visible_soiling'},
            {'y_true': 'shading', 'y_pred': 'shading'},
            {'y_true': 'apparently_clean', 'y_pred': 'apparently_clean'},
        ], dataset_version='ds-1', model_version='m2', split='test', data_origin='synthetic_fixture')
        cmp_res = compare_evaluations(e1, e2)
        self.assertGreater(cmp_res['delta_macro_f1'], 0)

        # Must refuse comparing synthetic fixture against real_image
        e_real = dict(e2, data_origin='real_image')
        with self.assertRaises(ValueError):
            compare_evaluations(e1, e_real)

        pipe = get_pipeline_status()
        self.assertEqual(pipe['mobilenet_spec']['architecture'], MOBILENET_SPEC['architecture'])
        self.assertFalse(train_mobilenet_v3_small_cpu('missing_manifest.json', 'out_tmp')['ok'])
        onnx_miss = predict_mobilenet_onnx_cpu(b'', 'missing.onnx', 'abc')
        self.assertEqual(onnx_miss['class'], 'unknown')
        self.assertFalse(onnx_miss['physical_actuation_authorized'])

    def test_cleaning_priority_queue_ordering(self):
        queue = build_cleaning_priority_queue({
            'SG-P01': {'trend': {'status': 'stable'}, 'fault_count': 0, 'ineffective_cleans': 0, 'cleaning_evaluation': {'worthwhile': False, 'estimated_net_wh': -1.0, 'recommendation': 'Continue monitoring'}},
            'SG-P02': {'trend': {'status': 'declining'}, 'fault_count': 2, 'ineffective_cleans': 0, 'cleaning_evaluation': {'worthwhile': True, 'estimated_net_wh': 4.5, 'recommendation': 'Recommend cleaning'}},
            'SG-P03': {'trend': {'status': 'declining'}, 'fault_count': 3, 'ineffective_cleans': 2, 'cleaning_evaluation': {'worthwhile': False, 'estimated_net_wh': None, 'recommendation': 'Request manual maintenance'}},
        })
        self.assertEqual(queue[0]['panel_id'], 'SG-P02')
        self.assertFalse(queue[0]['physical_actuation_authorized'])
        self.assertIn('MANUAL_REVIEW_REQUIRED', next(x for x in queue if x['panel_id'] == 'SG-P03')['reason_codes'])

    def test_http_v08_endpoints_rbac_and_origin_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server(host='127.0.0.1', port=0, db_path=Path(tmp) / 'http8.sqlite3',
                                operator_token='op-v8-secret', device_token='sim-v8-secret')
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
                        with urlopen(req, timeout=4) as r:
                            return r.status, json.loads(r.read())
                    except HTTPError as err:
                        return err.code, json.loads(err.read())

                # Create viewer account
                self.assertEqual(call('POST', '/api/v1/users', 'op-v8-secret', {'username': 'v8view', 'password': 'ViewerPass!1', 'role': 'viewer'})[0], 201)
                v_tok = call('POST', '/api/v1/auth/login', 'op-v8-secret', {'username': 'v8view', 'password': 'ViewerPass!1'})[1]['token']

                # Health reports schema v8
                code, h = call('GET', '/api/v1/health', 'op-v8-secret')
                self.assertEqual(code, 200)
                self.assertEqual(h['schema_version'], 8)
                self.assertFalse(h['hardware_actuation_enabled'])

                # Thresholds read/write + viewer forbidden + invalid rejected
                code, thr = call('GET', '/api/v1/analytics/thresholds', v_tok)
                self.assertEqual(code, 200)
                self.assertEqual(thr['low_perf_ratio'], 0.80)
                self.assertEqual(call('POST', '/api/v1/analytics/thresholds', v_tok, {'low_perf_ratio': 0.75})[0], 403)
                self.assertEqual(call('POST', '/api/v1/analytics/thresholds', 'op-v8-secret', {'low_perf_ratio': 0.90, 'recovery_perf_ratio': 0.80})[0], 422)
                c_up, up = call('POST', '/api/v1/analytics/thresholds', 'op-v8-secret', {'low_perf_ratio': 0.78, 'robot_energy_wh': 2.5})
                self.assertEqual(c_up, 200)
                self.assertEqual(up['low_perf_ratio'], 0.78)

                # Cleaning comparison on device origin is honestly empty
                c_cc, cc = call('GET', '/api/v1/analytics/cleaning-comparison?origin=device', 'op-v8-secret')
                self.assertEqual(c_cc, 200)
                self.assertEqual(cc['comparisons'], [])

                # Combined AI diagnostics snapshot
                c_ad, ad = call('GET', '/api/v1/ai/diagnostics?origin=device', 'op-v8-secret')
                self.assertEqual(c_ad, 200)
                self.assertEqual(ad['thresholds']['low_perf_ratio'], 0.78)
                self.assertIn('mobilenet_spec', ad['pipeline'])
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
