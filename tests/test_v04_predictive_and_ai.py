"""Tests for v0.4 additions: anomaly hysteresis, fusion labels, predictive stats, MobileNet pipeline."""
import tempfile
import unittest
from pathlib import Path

from ai.mobilenet_pipeline import (
    evaluate_mobilenet_readiness,
    get_pipeline_status,
    run_training_pipeline,
)
from backend.core import Store
from backend.database import SCHEMA_VERSION
from backend.engines.anomaly import evaluate_panel_samples
from backend.engines.fusion import FUSION_VERSION, RECOMMENDATION_LABELS, fuse_evidence
from backend.engines.predictive import (
    compute_degradation_trend,
    evaluate_cleaning_worthwhileness,
)


class V04PredictiveAndAITests(unittest.TestCase):
    def test_anomaly_hysteresis_holds_until_recovery(self):
        # Borderline 0.84 ratio: normal if previously normal, held anomalous if previously anomalous
        samples = [
            {'quality': 'valid', 'power_w': 8.4, 'expected_power_w': 10.0, 'reference_light_value': 0.8}
            for _ in range(3)
        ]
        n = evaluate_panel_samples(samples, low_perf_ratio=0.80, recovery_ratio=0.88, prev_status='normal')
        self.assertEqual(n['status'], 'normal')
        self.assertFalse(n['hysteresis_active'])

        h = evaluate_panel_samples(samples, low_perf_ratio=0.80, recovery_ratio=0.88, prev_status='persistent_anomaly')
        self.assertEqual(h['status'], 'persistent_anomaly')
        self.assertTrue(h['hysteresis_active'])

        recovered = [
            {'quality': 'valid', 'power_w': 9.1, 'expected_power_w': 10.0, 'reference_light_value': 0.8}
            for _ in range(3)
        ]
        r = evaluate_panel_samples(recovered, low_perf_ratio=0.80, recovery_ratio=0.88, prev_status='persistent_anomaly')
        self.assertEqual(r['status'], 'normal')
        self.assertFalse(r['hysteresis_active'])

    def test_fusion_v13_recommendation_labels_cover_all_seven(self):
        self.assertEqual(FUSION_VERSION, 'fusion-rules-v1.3')
        expected_labels = {
            'Continue monitoring',
            'Request inspection',
            'Recommend cleaning',
            'Investigate shading',
            'Investigate electrical faults',
            'Request manual maintenance',
            'Raise a critical safety alert',
        }
        self.assertTrue(expected_labels.issubset(set(RECOMMENDATION_LABELS.values())))

        d_clean = fuse_evidence(
            'SG-P02', 'persistent_anomaly',
            vision_event={'class': 'visible_soiling', 'quality': 'valid', 'model_version': 'v1'},
            vision_trusted=True,
        )
        self.assertEqual(d_clean['recommendation_label'], 'Recommend cleaning')
        self.assertFalse(d_clean['physical_actuation_authorized'])

        d_crit = fuse_evidence('SG-P01', 'normal', critical_fault=True)
        self.assertEqual(d_crit['recommendation_label'], 'Raise a critical safety alert')

    def test_degradation_trend_and_worthwhileness_honest_abstention(self):
        # Fewer than 5 samples -> insufficient_data
        short = compute_degradation_trend([0.9, 0.85, 0.80])
        self.assertEqual(short['status'], 'insufficient_data')
        self.assertIsNone(short['slope_per_sample'])

        declining = compute_degradation_trend([0.98, 0.94, 0.90, 0.85, 0.80, 0.76])
        self.assertEqual(declining['status'], 'declining')
        self.assertLess(declining['slope_per_sample'], -0.005)

        # Missing loss -> worthwhile is None (never fabricated)
        miss = evaluate_cleaning_worthwhileness('SG-P01', estimated_loss_w=None, battery_soc=80)
        self.assertIsNone(miss['worthwhile'])
        self.assertIn('LOSS_ESTIMATE_UNAVAILABLE', miss['reason_codes'])

        # Valid recovery > robot energy with trusted evidence and reserve -> worthwhile True
        good = evaluate_cleaning_worthwhileness(
            'SG-P02', estimated_loss_w=2.5, expected_window_hours=4.0,
            robot_energy_wh=3.2, battery_soc=78, evidence_reliable=True,
        )
        self.assertTrue(good['worthwhile'])
        self.assertEqual(good['estimated_net_wh'], 6.8)
        self.assertEqual(good['recommendation'], 'Recommend cleaning')

        # Repeated ineffective cleans -> escalate manual maintenance
        esc = evaluate_cleaning_worthwhileness(
            'SG-P02', estimated_loss_w=3.0, battery_soc=90, evidence_reliable=True, ineffective_cleans=2
        )
        self.assertFalse(esc['worthwhile'])
        self.assertEqual(esc['recommendation'], 'Request manual maintenance')

    def test_mobilenet_pipeline_status_and_missing_manifest(self):
        status = get_pipeline_status()
        self.assertIn('dependencies', status)
        mb = evaluate_mobilenet_readiness()
        self.assertIn('ready', mb)
        res = run_training_pipeline('does-not-exist-manifest.json', '/tmp/sg_out', model_choice='mobilenet_v3_small')
        self.assertFalse(res['ok'])
        self.assertIn('MANIFEST_NOT_FOUND', res['reason_codes'])

    def test_store_schema_v6_and_predictive_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / 'test.sqlite3')
            try:
                ver = st.connection.execute('PRAGMA user_version').fetchone()[0]
                self.assertEqual(ver, SCHEMA_VERSION)
                self.assertEqual(ver, 6)
                idx = st.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_events_origin_type_panel_id'"
                ).fetchone()
                self.assertIsNotNone(idx)
                pred = st.predictive_summary(origin='device')
                self.assertEqual(pred['origin_filter'], 'device')
                self.assertIn('SG-P01', pred['panels'])
                self.assertEqual(pred['panels']['SG-P01']['trend']['status'], 'insufficient_data')
            finally:
                st.connection.close()
