"""Tests for modular engines (quality, energy, anomaly, fusion, PDF) and hardened HTTP endpoints."""
import base64
import datetime as dt
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.engines.anomaly import detect_common_cause, evaluate_panel_samples
from backend.engines.fusion import fuse_evidence
from backend.engines.quality import InvalidEvent, assess_connectivity, detect_stuck_sensor, parse_utc, validate_envelope_and_payload
from backend.engines.reporting import build_csv, build_summary_pdf
from backend.server import create_server
from simulator.run import envelope


class EngineUnitTests(unittest.TestCase):
    def test_parse_utc_accepts_z_suffix(self):
        parsed = parse_utc('2026-12-27T10:00:00Z')
        self.assertEqual(parsed.tzinfo, dt.timezone.utc)

    def test_payload_validation_robot_dock_vision(self):
        r = envelope('robot.status', 1, node='SG-ROBOT')
        r.update(battery_soc=150, position_valid=True)
        with self.assertRaises(InvalidEvent):
            validate_envelope_and_payload(r)

        d = envelope('dock.status', 2, node='SG-DOCK')
        d.update(charge_allowed='yes')
        with self.assertRaises(InvalidEvent):
            validate_envelope_and_payload(d)

        v = envelope('vision.inspect.result', 3, 'SG-P01', 'SG-VISION')
        v.update({'class': 'visible_soiling', 'score': 1.5})
        with self.assertRaises(InvalidEvent):
            validate_envelope_and_payload(v)

        t = envelope('panel.telemetry', 4, 'SG-P02', 'SG-PANEL')
        t.update(voltage_v=5.0, current_a=1.0, power_w=5.0, reference_light_value=-0.5)
        with self.assertRaises(InvalidEvent):
            validate_envelope_and_payload(t)

    def test_connectivity_and_stuck_sensor(self):
        now = dt.datetime(2026, 12, 27, 12, 0, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(assess_connectivity('2026-12-27T11:59:55Z', now_dt=now)['status'], 'online')
        self.assertEqual(assess_connectivity('2026-12-27T11:59:20Z', now_dt=now)['status'], 'stale')
        self.assertEqual(assess_connectivity('2026-12-27T11:50:00Z', now_dt=now)['status'], 'offline')
        self.assertEqual(assess_connectivity(None, now_dt=now)['status'], 'offline')
        self.assertTrue(detect_stuck_sensor([5.0, 5.0, 5.0, 5.0, 5.0]))
        self.assertFalse(detect_stuck_sensor([5.0, 5.1, 5.2, 5.0, 4.9]))

    def test_anomaly_and_common_cause(self):
        low_samples = [
            {'quality': 'valid', 'power_w': 5.0, 'expected_power_w': 10.0, 'reference_light_value': 0.8}
            for _ in range(3)
        ]
        res = evaluate_panel_samples(low_samples)
        self.assertTrue(res['anomaly_detected'])
        self.assertEqual(res['status'], 'persistent_anomaly')

        low_light = [
            {'quality': 'valid', 'power_w': 1.0, 'expected_power_w': 10.0, 'reference_light_value': 0.1}
            for _ in range(3)
        ]
        self.assertEqual(evaluate_panel_samples(low_light)['status'], 'low_light')

        cc = detect_common_cause({
            'SG-P01': {'quality': 'valid', 'power_w': 5.0, 'expected_power_w': 10.0},
            'SG-P02': {'quality': 'valid', 'power_w': 5.2, 'expected_power_w': 10.0},
            'SG-P03': {'quality': 'valid', 'power_w': 4.8, 'expected_power_w': 10.0},
        })
        self.assertTrue(cc['detected'])

    def test_fusion_matrix_and_pdf_and_csv(self):
        d1 = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'visible_soiling', 'quality': 'valid'})
        self.assertEqual(d1['recommended_action'], 'cleaning_candidate')
        self.assertFalse(d1['physical_actuation_authorized'])

        d2 = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'unknown', 'quality': 'unknown'})
        self.assertEqual(d2['recommended_action'], 'unknown_no_dispatch')

        d3 = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'visible_soiling', 'quality': 'valid'}, critical_fault=True)
        self.assertEqual(d3['recommended_action'], 'immediate_alarm_inhibit')

        d4 = fuse_evidence('SG-P02', 'persistent_anomaly', {'class': 'visible_damage', 'quality': 'valid'})
        self.assertEqual(d4['recommended_action'], 'manual_damage_inspection')

        pdf = build_summary_pdf({'panels': {'SG-P01': None}, 'alarm': {}, 'faults': [], 'maintenance': [], 'simulation': {'jobs': []}})
        self.assertTrue(pdf.startswith(b'%PDF-1.4'))
        self.assertIn(b'%%EOF', pdf)

        csv_bytes = build_csv([{'received_at': 't', 'node_id': 'n', 'message_type': 'm', 'panel_id': 'SG-P01', 'origin': 'simulated', 'payload': '=evil'}])
        self.assertIn(b"'=evil", csv_bytes)


class ServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.op_tok = 'test-op-token-long'
        self.sim_tok = 'test-sim-token-long'
        self.server = create_server(
            host='127.0.0.1',
            port=self.port,
            db_path=Path(self.temp.name) / 'api.sqlite3',
            operator_token=self.op_tok,
            device_token=self.sim_tok,
            evidence_dir=Path(self.temp.name) / 'evidence',
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.store.connection.close()
        self.temp.cleanup()

    def _req(self, path, token=None, data=None, method=None):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        body = None
        if data is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(data).encode('utf-8')
        req = Request(f'http://127.0.0.1:{self.port}{path}', data=body, headers=headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except HTTPError as err:
            return err.code, err.headers, err.read()

    def test_health_meta_openapi_and_security_headers(self):
        code, headers, body = self._req('/api/v1/health')
        self.assertEqual(code, 200)
        self.assertEqual(headers.get('X-Frame-Options'), 'DENY')
        self.assertEqual(headers.get('Referrer-Policy'), 'no-referrer')
        self.assertFalse(json.loads(body)['hardware_actuation_enabled'])

        code, _, body = self._req('/api/v1/openapi.json')
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)['openapi'], '3.1.0')

    def test_non_dict_json_returns_422_and_shared_sim_blocked_for_device(self):
        code, _, _ = self._req('/api/v1/maintenance', token=self.op_tok, data=['not', 'a', 'dict'])
        self.assertEqual(code, 422)

        dev_ev = envelope('heartbeat', 1, node='SG-PANEL')
        dev_ev['data_origin'] = 'device'
        code, _, body = self._req('/api/v1/ingest', token=self.sim_tok, data=dev_ev)
        self.assertEqual(code, 422)
        self.assertIn(b'data_origin', body)

    def test_rbac_evidence_fusion_and_reports(self):
        # Admin creates viewer account, viewer can read but cannot write maintenance
        code, _, _ = self._req('/api/v1/users', token=self.op_tok, data={'username': 'viewer1', 'password': 'ViewerPassword!1', 'role': 'viewer'})
        self.assertEqual(code, 201)
        code, _, body = self._req('/api/v1/auth/login', data={'username': 'viewer1', 'password': 'ViewerPassword!1'})
        self.assertEqual(code, 200)
        v_tok = json.loads(body)['token']

        self.assertEqual(self._req('/api/v1/status', token=v_tok)[0], 200)
        self.assertEqual(self._req('/api/v1/maintenance', token=v_tok, data={'panel_id': 'SG-P01', 'description': 'blocked'})[0], 403)
        self.assertEqual(self._req('/api/v1/audit/security', token=v_tok)[0], 403)

        # E0.6: Without Pillow/OpenCV installed, upload endpoint fails safely with 503 instead of trusting headers
        png_b64 = base64.b64encode(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00@\x00\x00\x00@\x08\x02\x00\x00\x00').decode('ascii')
        code, _, body = self._req('/api/v1/evidence/upload', token=self.op_tok, data={'panel_id': 'SG-P01', 'filename': 'test.png', 'data_base64': png_b64})
        self.assertEqual(code, 503)
        self.assertIn(b'IMAGE_DECODER_UNAVAILABLE', body)

        # Fusion, PDF, CSV, energy, SSE
        code, _, body = self._req('/api/v1/ai/fuse', token=self.op_tok, data={'panel_id': 'SG-P02', 'origin': 'simulated'})
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)['decision']['physical_actuation_authorized'])

        code, headers, pdf = self._req('/api/v1/reports/summary.pdf', token=v_tok)
        self.assertEqual(code, 200)
        self.assertTrue(pdf.startswith(b'%PDF-1.4'))
        self.assertIn('attachment', headers.get('Content-Disposition', ''))

        code, _, sse = self._req('/api/v1/events', token=v_tok)
        self.assertEqual(code, 200)
        self.assertTrue(sse.startswith(b'event: status\n'))


if __name__ == '__main__':
    unittest.main()
