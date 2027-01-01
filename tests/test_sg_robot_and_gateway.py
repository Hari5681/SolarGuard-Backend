"""Targeted tests for Phase 02 SG-ROBOT telemetry schema and minimal LAN device gateway.

All HTTP and telemetry tests here are SIMULATED integration tests using synthetic payloads
and ephemeral loopback servers — they are NOT physical ESP32 hardware tests.
"""
import datetime as dt
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from backend.core import InvalidEvent, Store, validate
from backend.engines.quality import assess_connectivity
from backend.gateway import (
    create_gateway_server,
    is_allowed_bind_host,
    is_allowed_client_ip,
    parse_loopback_upstream,
)
from backend.security import RateLimiter
from backend.server import create_server


def _robot_payload(**overrides):
    base = {
        'schema_version': '0.1',
        'message_type': 'robot.status',
        'node_id': 'SG-ROBOT',
        'boot_id': 'sg-robot-test-boot-01',
        'seq': 0,
        'source_time_utc': None,
        'time_quality': 'unsynced',
        'source_uptime_ms': 4200,
        'quality': 'valid',
        'reason_codes': ['MOTORS_DISABLED'],
        'data_origin': 'device',
        'state': 'bench_standby',
        'target_panel': None,
        'battery_soc': None,
        'position_valid': False,
        'obstacle': False,
        'obstacle_warning': False,
        'tilt_warning': False,
        'stop_active': True,
        'sensor_fault': False,
        'mpu6050_ok': True,
        'hcsr04_ok': True,
        'distance_cm': 48.5,
        'roll_deg': 1.2,
        'pitch_deg': -0.8,
        'led_green_on': True,
        'buzzer_active': False,
        'motor_control_enabled': False,
    }
    base.update(overrides)
    return base


class SgRobotValidationTests(unittest.TestCase):
    def test_valid_phase02_robot_payload_and_disconnected_nulls(self):
        validate(_robot_payload())
        validate(_robot_payload(
            seq=1,
            quality='invalid',
            state='sensor_fault',
            mpu6050_ok=False,
            hcsr04_ok=False,
            roll_deg=None,
            pitch_deg=None,
            distance_cm=None,
            obstacle=None,
            obstacle_warning=None,
            tilt_warning=None,
            sensor_fault=True,
            reason_codes=['MPU6050_DISCONNECTED', 'HCSR04_TIMEOUT', 'MOTORS_DISABLED'],
        ))

    def test_legacy_simulated_robot_status_remains_compatible(self):
        validate({
            'schema_version': '0.1',
            'message_type': 'robot.status',
            'node_id': 'SG-ROBOT',
            'boot_id': 'sim-boot',
            'seq': 1,
            'source_time_utc': None,
            'time_quality': 'unsynced',
            'source_uptime_ms': 100,
            'quality': 'valid',
            'reason_codes': [],
            'data_origin': 'simulated',
            'state': 'docked',
            'battery_soc': 80,
            'position_valid': True,
            'obstacle': False,
            'stop_active': False,
        })

    def test_reject_invalid_values_zero_substituted_faults_and_motor_enable(self):
        invalid_cases = [
            {'distance_cm': -1.0},
            {'distance_cm': 999.0},
            {'distance_cm': float('nan')},
            {'distance_cm': True},
            {'distance_cm': '42.0'},
            {'roll_deg': 181.0},
            {'pitch_deg': -181.0},
            {'roll_deg': float('inf')},
            {'hcsr04_ok': False, 'distance_cm': 0.0, 'quality': 'invalid', 'sensor_fault': True},
            {'hcsr04_ok': True, 'distance_cm': None},
            {'mpu6050_ok': False, 'roll_deg': 0.0, 'pitch_deg': None, 'quality': 'invalid', 'sensor_fault': True},
            {'mpu6050_ok': False, 'roll_deg': None, 'pitch_deg': 0.0, 'quality': 'invalid', 'sensor_fault': True},
            {'mpu6050_ok': True, 'roll_deg': None, 'pitch_deg': 1.0},
            {'sensor_fault': True, 'quality': 'valid'},
            {'obstacle': False, 'obstacle_warning': True},
            {'obstacle': True, 'obstacle_warning': False},
            {'motor_control_enabled': True},
            {'motor_control_enabled': 'false'},
            {'state': ''},
            {'state': 'x' * 41},
        ]
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(InvalidEvent):
                    validate(_robot_payload(**overrides))

    def test_connectivity_online_stale_offline_transitions(self):
        base_dt = dt.datetime(2026, 12, 31, 10, 0, 0, tzinfo=dt.timezone.utc)
        ts = base_dt.isoformat(timespec='seconds')
        self.assertEqual(assess_connectivity(ts, now_dt=base_dt + dt.timedelta(seconds=5))['status'], 'online')
        self.assertEqual(assess_connectivity(ts, now_dt=base_dt + dt.timedelta(seconds=25))['status'], 'stale')
        self.assertEqual(assess_connectivity(ts, now_dt=base_dt + dt.timedelta(seconds=75))['status'], 'offline')
        self.assertEqual(assess_connectivity(None, now_dt=base_dt)['status'], 'offline')


class DeviceGatewayPolicyTests(unittest.TestCase):
    def test_bind_and_client_ip_and_upstream_guards(self):
        self.assertTrue(is_allowed_bind_host('127.0.0.1'))
        self.assertTrue(is_allowed_bind_host('localhost'))
        self.assertTrue(is_allowed_bind_host('192.168.1.50'))
        self.assertTrue(is_allowed_bind_host('10.0.0.5'))
        self.assertTrue(is_allowed_bind_host('172.16.0.10'))
        self.assertFalse(is_allowed_bind_host('0.0.0.0'))
        self.assertFalse(is_allowed_bind_host('::'))
        self.assertFalse(is_allowed_bind_host('8.8.8.8'))
        self.assertFalse(is_allowed_bind_host('169.254.1.1'))

        self.assertTrue(is_allowed_client_ip('192.168.137.42'))
        self.assertTrue(is_allowed_client_ip('::ffff:192.168.1.12'))
        self.assertFalse(is_allowed_client_ip('203.0.113.10'))

        self.assertEqual(parse_loopback_upstream('http://127.0.0.1:8765'), ('127.0.0.1', 8765))
        for bad in ('http://192.168.1.10:8765', 'https://127.0.0.1:8765', 'http://127.0.0.1:8765/api', 'http://u:p@127.0.0.1:8765'):
            with self.assertRaises(ValueError):
                parse_loopback_upstream(bad)

        with self.assertRaises(ValueError):
            create_gateway_server('192.168.1.50', port=0, allow_plain_http=False)
        with self.assertRaises(ValueError):
            create_gateway_server('0.0.0.0', port=0, allow_plain_http=True)
        with self.assertRaises(ValueError):
            create_gateway_server('127.0.0.1', port=0, tls_cert='missing-cert.pem')


class SimulatedGatewayEndToEndTests(unittest.TestCase):
    """Simulated HTTP integration tests (gateway -> localhost backend -> SQLite WAL)."""

    def _http(self, method, url, token=None, payload=None, raw_body=None):
        headers = {}
        if token is not None:
            headers['Authorization'] = f'Bearer {token}'
        data = None
        if raw_body is not None:
            data = raw_body
            headers['Content-Type'] = 'application/json'
        elif payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=4) as r:
                return r.status, json.loads(r.read().decode('utf-8'))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode('utf-8'))

    def test_end_to_end_auth_validation_persistence_isolation_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'gw.sqlite3'
            op_tok = 'op-secret-gw-test-123456'
            sim_tok = 'sim-secret-gw-test-654321'
            backend = create_server(host='127.0.0.1', port=0, db_path=db_path,
                                    operator_token=op_tok, device_token=sim_tok)
            be_port = backend.server_address[1]
            gateway = create_gateway_server(
                host='127.0.0.1',
                port=0,
                upstream_url=f'http://127.0.0.1:{be_port}',
                allowed_nodes=['SG-ROBOT'],
                ip_limiter=RateLimiter(max_requests=50, window_seconds=60),
                token_limiter=RateLimiter(max_requests=25, window_seconds=60),
            )
            gw_port = gateway.server_address[1]
            t_be = threading.Thread(target=backend.serve_forever, daemon=True)
            t_gw = threading.Thread(target=gateway.serve_forever, daemon=True)
            t_be.start()
            t_gw.start()
            try:
                be = f'http://127.0.0.1:{be_port}'
                gw = f'http://127.0.0.1:{gw_port}'

                # Enroll real SG-ROBOT credential via localhost backend
                code, enrolled = self._http(
                    'POST', f'{be}/api/v1/devices/enroll', token=op_tok,
                    payload={'node_id': 'SG-ROBOT', 'data_origin': 'device', 'device_class': 'esp32'},
                )
                self.assertEqual(code, 201)
                robot_tok = enrolled['token']
                self.assertTrue(robot_tok.startswith('sgd_'))

                # Health probe exposed; operator/admin/command routes blocked on gateway
                code, health = self._http('GET', f'{gw}/api/v1/health')
                self.assertEqual(code, 200)
                self.assertFalse(health['hardware_actuation_enabled'])
                for blocked_method, blocked_path in (
                    ('GET', '/api/v1/status'),
                    ('POST', '/api/v1/command'),
                    ('POST', '/api/v1/auth/login'),
                    ('POST', '/api/v1/devices/enroll'),
                    ('GET', '/api/v1/export.csv'),
                ):
                    b_code, _ = self._http(
                        blocked_method,
                        f'{gw}{blocked_path}',
                        token=op_tok,
                        payload={} if blocked_method == 'POST' else None,
                    )
                    self.assertEqual(b_code, 404, blocked_path)

                # Backend /api/v1/command remains 403 HARDWARE_ACTUATION_DISABLED
                c_code, c_body = self._http('POST', f'{be}/api/v1/command', token=op_tok, payload={'action': 'move'})
                self.assertEqual(c_code, 403)
                self.assertEqual(c_body['reason'], 'HARDWARE_ACTUATION_DISABLED')

                # Missing / invalid credentials rejected
                self.assertEqual(self._http('POST', f'{gw}/api/v1/ingest', payload=_robot_payload())[0], 401)
                self.assertEqual(self._http('POST', f'{gw}/api/v1/ingest', token='sgd_wrong', payload=_robot_payload())[0], 401)

                # Legacy shared sim token rejected for device AND simulated origins via gateway
                self.assertEqual(self._http('POST', f'{gw}/api/v1/ingest', token=sim_tok, payload=_robot_payload())[0], 422)
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=sim_tok, payload=_robot_payload(data_origin='simulated'))[0],
                    403,
                )

                # Node allowlist rejects SG-PANEL on SG-ROBOT-only gateway
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(node_id='SG-PANEL'))[0],
                    403,
                )

                # Valid telemetry accepted and stored in SQLite
                ok_code, ok_body = self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(seq=0, distance_cm=15.4, obstacle=True, obstacle_warning=True, buzzer_active=True, led_green_on=False, reason_codes=['OBSTACLE_DETECTED', 'MOTORS_DISABLED']))
                self.assertEqual(ok_code, 200)
                self.assertTrue(ok_body['accepted'])

                # Duplicate seq is idempotent
                dup_code, dup_body = self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(seq=0, distance_cm=15.4, obstacle=True, obstacle_warning=True, buzzer_active=True, led_green_on=False, reason_codes=['OBSTACLE_DETECTED', 'MOTORS_DISABLED']))
                self.assertEqual(dup_code, 200)
                self.assertTrue(dup_body['duplicate'])

                # Malformed measurement rejected
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(seq=1, distance_cm=-2.5))[0],
                    422,
                )
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(seq=1, hcsr04_ok=False, distance_cm=0, quality='invalid', sensor_fault=True))[0],
                    422,
                )
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, raw_body=b'{not-json')[0],
                    422,
                )
                self.assertEqual(
                    self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, raw_body=b'{"node_id":"SG-ROBOT","data_origin":"device","distance_cm":NaN}')[0],
                    422,
                )

                # Verify real-device status surfaces exact readings and stays isolated from simulated
                s_code, dev_status = self._http('GET', f'{be}/api/v1/status?origin=device', token=op_tok)
                self.assertEqual(s_code, 200)
                self.assertEqual(dev_status['robot']['distance_cm'], 15.4)
                self.assertTrue(dev_status['robot']['obstacle_warning'])
                self.assertEqual(dev_status['connectivity']['robot']['status'], 'online')

                _, sim_status = self._http('GET', f'{be}/api/v1/status?origin=simulated', token=op_tok)
                self.assertIsNone(sim_status['robot'])

                # Disconnected sensor frame stored with null values (not zero)
                f_code, f_body = self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(
                    seq=2, quality='invalid', state='sensor_fault',
                    mpu6050_ok=False, hcsr04_ok=False,
                    roll_deg=None, pitch_deg=None, distance_cm=None,
                    obstacle=None, obstacle_warning=None, tilt_warning=None,
                    sensor_fault=True, reason_codes=['MPU6050_DISCONNECTED', 'HCSR04_TIMEOUT', 'MOTORS_DISABLED'],
                ))
                self.assertEqual(f_code, 200)
                self.assertTrue(f_body['accepted'])
                # Out-of-order seq=1 after seq=2 rejected
                self.assertEqual(self._http('POST', f'{gw}/api/v1/ingest', token=robot_tok, payload=_robot_payload(seq=1))[0], 422)

                _, dev_status2 = self._http('GET', f'{be}/api/v1/status?origin=device', token=op_tok)
                self.assertIsNone(dev_status2['robot']['distance_cm'])
                self.assertIsNone(dev_status2['robot']['roll_deg'])
                self.assertTrue(dev_status2['robot']['sensor_fault'])
                self.assertIn('MPU6050_DISCONNECTED', dev_status2['robot']['reason_codes'])

                # Verify row exists directly in SQLite WAL store
                row_count = backend.store.connection.execute(
                    "SELECT COUNT(*) FROM events WHERE origin='device' AND node_id='SG-ROBOT'"
                ).fetchone()[0]
                self.assertEqual(row_count, 2)

                # Rate limit triggers 429 on gateway
                saw_429 = False
                for _ in range(30):
                    rc, _ = self._http('POST', f'{gw}/api/v1/ingest', token='sgd_ratelimit_probe', payload=_robot_payload(seq=99))
                    if rc == 429:
                        saw_429 = True
                        break
                self.assertTrue(saw_429)
            finally:
                gateway.shutdown()
                gateway.server_close()
                backend.shutdown()
                backend.server_close()
                backend.store.connection.close()


if __name__ == '__main__':
    unittest.main()
