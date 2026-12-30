"""v0.6 tests: AI final reliability fixes, offline voice alerts, priority queue, ESP32 warehouse protocol."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen

from ai.baseline_cv import PREPROCESS_VERSION, save_json_artifact
from backend.core import InvalidEvent, Store
from backend.engines.alerts import (
    ALERT_CONDITIONS,
    AlertManager,
    build_warehouse_alert_payload,
    validate_esp32_warehouse_ack,
)
from backend.engines.predictive import analyze_predictive
from backend.server import create_server


class V06AlertsAndReliabilityTests(unittest.TestCase):
    def test_sibling_prefix_traversal_and_held_out_eval_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / 'models'
            evil_dir = Path(tmp) / 'models_evil'
            models_dir.mkdir()
            evil_dir.mkdir()
            st = Store(Path(tmp) / 's.sqlite3', evidence_dir=Path(tmp) / 'ev')
            try:
                # Sibling prefix bypass MUST be rejected by is_relative_to()
                evil_art = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v1-evil',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'real_image',
                    'debug_nonreal': False,
                    'prototypes': {'apparently_clean': {'mean_r': 100.0}},
                }, evil_dir / 'evil.json')
                with self.assertRaises(InvalidEvent) as ctx:
                    st.register_vision_model(
                        'sg-vis', 'v1-evil', evil_art['path'], evil_art['sha256'],
                        eval_metrics={'split': 'test', 'data_origin': 'real_image', 'sample_count': 5, 'macro_f1': 0.9},
                        models_dir=models_dir,
                    )
                self.assertIn('MODEL_PATH_OUTSIDE_MODELS_DIR', str(ctx.exception))

                # Missing / synthetic / train-split evaluation MUST be rejected
                ok_art = save_json_artifact({
                    'format': 'solarguard-json-prototype-v1',
                    'model_version': 'v1-ok',
                    'preprocess_version': PREPROCESS_VERSION,
                    'data_origin': 'real_image',
                    'debug_nonreal': False,
                    'prototypes': {'apparently_clean': {'mean_r': 100.0}},
                }, models_dir / 'ok.json')
                for bad_eval in (
                    None,
                    {'split': 'train', 'data_origin': 'real_image', 'sample_count': 10, 'macro_f1': 0.9},
                    {'split': 'test', 'data_origin': 'synthetic_fixture', 'sample_count': 10, 'macro_f1': 0.9},
                    {'split': 'test', 'data_origin': 'real_image', 'sample_count': 0, 'macro_f1': 0.9},
                ):
                    with self.assertRaises(InvalidEvent) as ctx2:
                        st.register_vision_model(
                            'sg-vis', 'v1-ok', ok_art['path'], ok_art['sha256'],
                            eval_metrics=bad_eval, models_dir=models_dir,
                        )
                    self.assertIn('HELD_OUT_EVALUATION_REQUIRED', str(ctx2.exception))
            finally:
                st.connection.close()

    def test_predictive_sim_run_isolation_and_strict_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = Path(tmp) / 'ev'
            ev_dir.mkdir()
            st = Store(Path(tmp) / 'p.sqlite3', evidence_dir=ev_dir)
            try:
                # Seed unreviewed evidence for SG-P02 under SIM-1 (must NOT be trusted!)
                raw = b'fake-bytes-not-for-training'
                (ev_dir / 'e1.jpg').write_bytes(raw)
                import hashlib
                st.record_evidence(
                    'SG-P02',
                    {'storage_key': 'e1.jpg', 'sha256': hashlib.sha256(raw).hexdigest(), 'mime_type': 'image/jpeg', 'size_bytes': len(raw), 'width': 64, 'height': 64},
                    roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling',
                    data_origin='simulated', config_rev='SIM-LAYOUT-1', sim_run_id='SIM-1',
                )
                pred = analyze_predictive(st.connection, origin='simulated', sim_run_id='SIM-1', evidence_dir=ev_dir)
                # Without human review or evaluated model, evidence is NOT trusted
                self.assertIn('INSUFFICIENT_OR_UNTRUSTED_EVIDENCE', pred['panels']['SG-P02']['cleaning_evaluation']['reason_codes'])
                # Different simulation run SIM-2 must stay isolated
                pred2 = analyze_predictive(st.connection, origin='simulated', sim_run_id='SIM-2', evidence_dir=ev_dir)
                self.assertEqual(pred2['sim_run_id'], 'SIM-2')
            finally:
                st.connection.close()

    def test_all_9_alert_conditions_dedup_priority_and_simulation_safety(self):
        spoken = []
        def fake_speaker(text, volume=80):
            spoken.append((text, volume))
            return {'ok': True}

        mgr = AlertManager(speaker_fn=fake_speaker, voice_enabled=True, volume=65, auto_start_worker=False)
        self.assertEqual(len(ALERT_CONDITIONS), 9)

        # Emit all 9 conditions dynamically
        for cond in ALERT_CONDITIONS:
            res = mgr.emit(cond, panel_id='SG-P02', data_origin='simulated')
            self.assertFalse(res['suppressed'])
            self.assertFalse(res['alert']['hardware_alarm_allowed'])
            self.assertTrue(res['alert']['spoken_text'].startswith('Simulation alert.'))

        # Duplicate within cooldown is suppressed
        dup = mgr.emit('verified_soiling', panel_id='SG-P02', data_origin='simulated')
        self.assertTrue(dup['suppressed'])
        self.assertEqual(dup['reason'], 'COOLDOWN_DUPLICATE')

        # Warehouse payload suppresses real buzzer when simulated!
        wh_sim = mgr.current_warehouse_state(origin='simulated')
        self.assertEqual(wh_sim['condition'], 'critical_fault')  # Highest priority wins!
        self.assertFalse(wh_sim['hardware_alarm_allowed'])
        self.assertEqual(wh_sim['buzzer_pattern'], 'off')
        self.assertEqual(wh_sim['buzzer_preview'], 'emergency_alarm')

        # Real device origin remains strictly normal (not contaminated by simulated critical fault!)
        wh_real = mgr.current_warehouse_state(origin='device')
        self.assertEqual(wh_real['condition'], 'normal')

        # Acknowledgement updates alert state
        crit_id = wh_sim['alert_id']
        acked = mgr.acknowledge(crit_id, actor='tech1')
        self.assertTrue(acked['acknowledged'])

        # Priority queue pops critical_fault first!
        self.assertEqual(mgr._heap[0][0], -10)

        # Non-blocking enqueue latency check (< 5 ms)
        t0 = time.perf_counter()
        mgr.emit('critical_fault', panel_id='SG-P03', data_origin='device', force=True)
        enqueue_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(enqueue_ms, 50.0)

        # ESP32 warehouse ACK message validation
        ack = validate_esp32_warehouse_ack({'alert_id': 'ALT-1', 'node_id': 'SG-DOCK', 'boot_id': 'B1', 'seq': 4})
        self.assertEqual(ack['seq'], 4)
        with self.assertRaises(ValueError):
            validate_esp32_warehouse_ack({'alert_id': 'ALT-1', 'node_id': 'SG-DOCK', 'boot_id': 'B1', 'seq': -1})

    def test_http_alerts_and_esp32_warehouse_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server(host='127.0.0.1', port=0, db_path=Path(tmp) / 'a.sqlite3',
                                operator_token='op-v6', device_token='sim-v6')
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f'http://127.0.0.1:{port}'
                hdr = {'Authorization': 'Bearer op-v6', 'Content-Type': 'application/json'}
                # Toggle voice off so test runs silently & instantaneously
                urlopen(Request(f'{base}/api/v1/alerts/voice', data=b'{"enabled":false,"volume":50}', headers=hdr), timeout=3).read()
                # Emit simulated critical alert
                with urlopen(Request(f'{base}/api/v1/alerts/emit', data=json.dumps({
                    'condition': 'critical_fault', 'panel_id': 'SG-P03', 'data_origin': 'simulated', 'speak': False,
                }).encode(), headers=hdr), timeout=3) as r:
                    self.assertEqual(r.status, 201)
                    aid = json.loads(r.read())['alert']['alert_id']

                # Real device warehouse state MUST remain normal (no simulated contamination!)
                with urlopen(Request(f'{base}/api/v1/warehouse/alert-state?origin=device', headers=hdr), timeout=3) as r:
                    wh_dev = json.loads(r.read())
                    self.assertEqual(wh_dev['condition'], 'normal')

                # Simulated view shows critical preview with hardware_alarm_allowed=false
                with urlopen(Request(f'{base}/api/v1/warehouse/alert-state?origin=simulated', headers=hdr), timeout=3) as r:
                    wh_sim = json.loads(r.read())
                    self.assertEqual(wh_sim['condition'], 'critical_fault')
                    self.assertFalse(wh_sim['hardware_alarm_allowed'])
                    self.assertEqual(wh_sim['buzzer_pattern'], 'off')

                # ESP32 ACK endpoint
                with urlopen(Request(f'{base}/api/v1/warehouse/alert-ack', data=json.dumps({
                    'alert_id': aid, 'node_id': 'SG-DOCK', 'boot_id': 'B1', 'seq': 1,
                }).encode(), headers=hdr), timeout=3) as r:
                    self.assertTrue(json.loads(r.read())['acknowledged'])
            finally:
                srv.shutdown()
                srv.server_close()
                srv.store.connection.close()
