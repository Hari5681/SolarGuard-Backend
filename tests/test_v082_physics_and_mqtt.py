"""Regression & contract tests for SolarGuard Backend v0.8.2:
- Solar physics model (PVWatts stdlib + optional pvlib, missing data, uncalibrated flag)
- Optional ML candidates honest probes + artifact path/SHA-256 verification
- Optional MQTT telemetry adapter contract, origin isolation, NaN & size rejection
- REST API endpoints (/physics/model, /physics/estimate, /ai/ml-candidates, /communication/mqtt-status)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from backend.communication.mqtt_adapter import (
    MAX_MQTT_BYTES,
    mqtt_adapter_status,
    parse_mqtt_topic,
    process_mqtt_message,
)
from backend.core import InvalidEvent, Store
from backend.engines.ml_candidates import (
    IsolationForestCandidate,
    probe_ml_candidates,
    verify_model_artifact,
)
from backend.engines.solar_physics import (
    compare_actual_vs_expected,
    compare_before_after_cleaning,
    estimate_cell_temp_c,
    estimate_expected_power,
    physics_model_metadata,
)
from backend.server import create_server


def _sample_panel_event(origin='device', seq=1, power_w=7.5, expected_w=9.0):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    ev = {
        'schema_version': '0.1',
        'message_type': 'panel.telemetry',
        'node_id': 'SG-PANEL',
        'boot_id': 'BOOT-MQTT-1',
        'seq': seq,
        'source_time_utc': now,
        'time_quality': 'synced',
        'source_uptime_ms': 1000 * seq,
        'quality': 'valid',
        'reason_codes': [],
        'data_origin': origin,
        'panel_id': 'SG-P01',
        'voltage_v': 5.0,
        'current_a': round(power_w / 5.0, 4),
        'power_w': power_w,
        'energy_wh': 1.2,
        'panel_temp_c': 35.0,
        'expected_power_w': expected_w,
        'relative_performance': round(power_w / expected_w, 4),
        'reference_light_value': 0.9,
        'reference_light_unit': 'relative_uncalibrated',
        'calibration_id': 'CAL-BENCH-1',
        'load_id': 'LOAD-1',
        'shadow_state': 'clear',
    }
    if origin == 'simulated':
        ev['sim_run_id'] = 'SIM-MQTT-TEST'
    return ev


class TestSolarPhysicsEngine(unittest.TestCase):
    def test_noct_and_pvwatts_calculation(self):
        t_cell = estimate_cell_temp_c(ambient_temp_c=30.0, irradiance_wm2=800.0, noct_c=45.0)
        self.assertEqual(t_cell, 55.0)
        res = estimate_expected_power(
            panel_id='SG-P01',
            irradiance_wm2=800.0,
            ambient_temp_c=30.0,
            soiling_loss=0.10,
            shading_loss=0.20,
            use_pvlib=False,
        )
        # Clear sky = (800/1000) * 10 * (1 + (-0.004)*(55-25)) = 8.0 * 0.88 = 7.04 W
        self.assertAlmostEqual(res['clear_sky_expected_power_w'], 7.04, places=3)
        self.assertAlmostEqual(res['soiling_loss_w'], 0.704, places=3)
        self.assertAlmostEqual(res['shading_loss_w'], 1.2672, places=3)
        self.assertAlmostEqual(res['expected_power_w'], 5.0688, places=3)
        self.assertEqual(res['calibration_status'], 'uncalibrated')
        self.assertEqual(res['specs_source'], 'synthetic_bench_default')

    def test_missing_inputs_never_coerced_to_zero(self):
        res = estimate_expected_power(panel_id='SG-P02')
        self.assertIsNone(res['expected_power_w'])
        self.assertIn('irradiance_wm2_or_relative_light', res['missing_inputs'])
        cmp_bad = compare_actual_vs_expected(5.0, 8.0, quality='invalid')
        self.assertIsNone(cmp_bad['performance_ratio'])
        cmp_missing = compare_actual_vs_expected(None, 8.0)
        self.assertIsNone(cmp_missing['power_loss_w'])

    def test_relative_light_and_before_after_cleaning(self):
        res = estimate_expected_power(panel_id='SG-P03', relative_light=0.8, panel_temp_c=25.0, use_pvlib=False)
        self.assertEqual(res['irradiance_unit'], 'relative_uncalibrated_mapped_to_ref_wm2')
        self.assertAlmostEqual(res['expected_power_w'], 8.0, places=3)
        cmp_res = compare_before_after_cleaning(
            [{'power_w': 6.0, 'expected_power_w': 8.0, 'quality': 'valid'}, {'power_w': 0.0, 'expected_power_w': 8.0, 'quality': 'invalid'}],
            [{'power_w': 7.4, 'expected_power_w': 8.0, 'quality': 'valid'}],
        )
        self.assertEqual(cmp_res['before_sample_count'], 1)
        self.assertTrue(cmp_res['recovered'])
        self.assertAlmostEqual(cmp_res['delta_pr'], 0.175, places=3)

    def test_metadata_exposes_equations_and_assumptions(self):
        meta = physics_model_metadata()
        self.assertGreaterEqual(len(meta['equations']), 4)
        self.assertEqual(meta['calibration_status'], 'uncalibrated')


class TestMlCandidates(unittest.TestCase):
    def test_probe_is_honest_about_untrained_state(self):
        info = probe_ml_candidates()
        self.assertFalse(info['trained_neural_model_installed'])
        ids = {c['id']: c for c in info['candidates']}
        for key in ('pvlib', 'scikit_learn', 'river', 'onnxruntime', 'paho_mqtt'):
            self.assertIn(key, ids)
            self.assertIn(ids[key]['readiness'], ('not_installed', 'available_untrained', 'ready'))
        untrained = IsolationForestCandidate()
        self.assertEqual(untrained.score([1.0, 2.0])['status'], 'untrained')

    def test_verify_model_artifact_containment_and_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            models = Path(tmp) / 'models'
            models.mkdir()
            sibling = Path(tmp) / 'models_evil'
            sibling.mkdir()
            art = models / 'clf.bin'
            art.write_bytes(b'solarguard-test')
            digest = hashlib.sha256(b'solarguard-test').hexdigest()
            self.assertEqual(verify_model_artifact(art, models, digest), art.resolve())
            evil = sibling / 'clf.bin'
            evil.write_bytes(b'evil')
            with self.assertRaises(ValueError):
                verify_model_artifact(evil, models, hashlib.sha256(b'evil').hexdigest())
            with self.assertRaises(ValueError):
                verify_model_artifact(art, models, '0' * 64)


class TestMqttAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'mqtt.sqlite3')

    def tearDown(self):
        self.store.connection.close()
        self.tmp.cleanup()

    def test_topic_parsing_and_status(self):
        self.assertFalse(mqtt_adapter_status()['physical_actuation_topics_subscribed'])
        self.assertEqual(
            parse_mqtt_topic('solarguard/v1/device/SG-PANEL/panel.telemetry'),
            ('device', 'SG-PANEL', 'panel.telemetry'),
        )
        with self.assertRaises(InvalidEvent):
            parse_mqtt_topic('solarguard/v1/device/SG-PANEL/command.motor')

    def test_valid_ingestion_and_origin_isolation(self):
        sim_ev = _sample_panel_event(origin='simulated', seq=1, power_w=2.0)
        res = process_mqtt_message(
            'solarguard/v1/simulated/SG-PANEL/panel.telemetry',
            json.dumps(sim_ev),
            self.store,
        )
        self.assertTrue(res['accepted'])
        self.assertFalse(res['duplicate'])
        # Real device view MUST remain untouched by simulated MQTT message
        self.assertIsNone(self.store.overview(origin='device')['panels']['SG-P01'])
        # Spoofed topic origin rejected
        with self.assertRaises(InvalidEvent):
            process_mqtt_message(
                'solarguard/v1/device/SG-PANEL/panel.telemetry',
                json.dumps(sim_ev),
                self.store,
            )

    def test_rejects_nan_and_oversize_payloads(self):
        bad_json = '{"schema_version":"0.1","power_w":NaN}'
        with self.assertRaises(InvalidEvent):
            process_mqtt_message(
                'solarguard/v1/device/SG-PANEL/panel.telemetry',
                bad_json,
                self.store,
            )
        with self.assertRaises(InvalidEvent):
            process_mqtt_message(
                'solarguard/v1/device/SG-PANEL/panel.telemetry',
                b'{' + b' ' * MAX_MQTT_BYTES + b'}',
                self.store,
            )


class TestV082HttpEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = create_server(
            host='127.0.0.1',
            port=0,
            db_path=Path(self.tmp.name) / 'http.sqlite3',
            operator_token='op-tok-test',
            device_token='dev-tok-test',
        )
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.store.connection.close()
        self.tmp.cleanup()

    def _req(self, path, method='GET', body=None, token='op-tok-test'):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        headers = {'Authorization': f'Bearer {token}'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode('utf-8'))

    def test_physics_ml_mqtt_and_actuation_lock(self):
        st, model = self._req('/api/v1/physics/model')
        self.assertEqual(st, 200)
        self.assertEqual(model['calibration_status'], 'uncalibrated')

        st, est = self._req('/api/v1/physics/estimate', method='POST', body={
            'panel_id': 'SG-P01',
            'irradiance_wm2': 1000.0,
            'panel_temp_c': 25.0,
            'soiling_loss': 0.1,
            'actual_power_w': 8.1,
            'interval_hours': 0.5,
        })
        self.assertEqual(st, 200)
        self.assertAlmostEqual(est['expected_power_w'], 9.0, places=3)
        self.assertAlmostEqual(est['comparison']['performance_ratio'], 0.9, places=3)
        self.assertAlmostEqual(est['comparison']['lost_energy_wh'], 0.45, places=3)

        st, ml = self._req('/api/v1/ai/ml-candidates')
        self.assertEqual(st, 200)
        self.assertFalse(ml['trained_neural_model_installed'])

        st, mq = self._req('/api/v1/communication/mqtt-status')
        self.assertEqual(st, 200)
        self.assertFalse(mq['physical_actuation_topics_subscribed'])

        st, cmd = self._req('/api/v1/command', method='POST', body={'action': 'clean'})
        self.assertEqual(st, 403)
        self.assertEqual(cmd['reason'], 'HARDWARE_ACTUATION_DISABLED')


if __name__ == '__main__':
    unittest.main()
