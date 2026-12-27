"""Security, RBAC, device credential binding, DB migration/backup and upload tests."""
import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.core import InvalidEvent, Store
from backend.database import backup_database, prune_events
from backend.security import (
    RateLimiter,
    csv_safe,
    hash_password,
    validate_image_upload,
    verify_password,
)
from simulator.run import envelope


class SecurityAndDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / 'sec.sqlite3'
        self.store = Store(self.db_path)

    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()

    def test_schema_v2_and_backup_and_prune(self):
        self.assertEqual(self.store.schema_version, 6)
        tables = {
            r[0] for r in self.store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for required in ('users', 'sessions', 'devices', 'device_credentials', 'fault_audit',
                         'security_audit', 'ai_decisions', 'notifications', 'evidence_items', 'model_registry'):
            self.assertIn(required, tables)

        # Backup succeeds and is readable
        backup_path = Path(self.temp.name) / 'backup.sqlite3'
        backup_database(self.store.connection, backup_path)
        self.assertTrue(backup_path.is_file())
        check = sqlite3.connect(str(backup_path))
        try:
            self.assertEqual(check.execute('PRAGMA user_version').fetchone()[0], 6)
        finally:
            check.close()

        # Retention dry-run never deletes
        e = envelope('heartbeat', 1, node='SG-HUB')
        self.store.ingest(e)
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=45)).isoformat(timespec='seconds')
        with self.store.connection:
            self.store.connection.execute('UPDATE events SET received_at=?', (old_ts,))
        dry = prune_events(self.store.connection, max_age_days=30, origins=('simulated',), dry_run=True)
        self.assertEqual(dry['matched'], 1)
        self.assertEqual(dry['deleted'], 0)
        real = prune_events(self.store.connection, max_age_days=30, origins=('simulated',), dry_run=False)
        self.assertEqual(real['deleted'], 1)

    def test_scrypt_password_and_session_lifecycle(self):
        pw_hash = hash_password('StrongPass!2026')
        self.assertTrue(verify_password('StrongPass!2026', pw_hash))
        self.assertFalse(verify_password('wrong-password', pw_hash))

        user = self.store.create_user('alice', 'AliceStrong!99', role='operator', actor='admin')
        self.assertEqual(user['role'], 'operator')
        with self.assertRaises(InvalidEvent):
            self.store.create_user('alice', 'AnotherPass!1', role='viewer')

        self.assertIsNone(self.store.authenticate_user('alice', 'bad-pass'))
        session = self.store.authenticate_user('alice', 'AliceStrong!99', ttl_seconds=120)
        self.assertIsNotNone(session)
        verified = self.store.verify_session(session['token'])
        self.assertEqual(verified['user_id'], user['user_id'])
        self.assertTrue(self.store.revoke_session(session['token']))
        self.assertIsNone(self.store.verify_session(session['token']))

    def test_device_credential_binding_and_rotation_and_revocation(self):
        panel_dev = self.store.enroll_device('SG-PANEL', data_origin='device')
        sim_dev = self.store.enroll_device('SG-ROBOT', data_origin='simulated')

        # Bound panel token succeeds for SG-PANEL + device
        e = envelope('panel.telemetry', 1, 'SG-P01', 'SG-PANEL')
        e.update(data_origin='device', voltage_v=5.0, current_a=1.0, power_w=5.0)
        res = self.store.ingest(e, auth_context={'node_id': panel_dev['node_id'], 'data_origin': panel_dev['data_origin']})
        self.assertTrue(res['accepted'])

        # Spoofed node_id rejected
        bad_node = envelope('robot.status', 2, node='SG-ROBOT')
        bad_node.update(data_origin='device')
        with self.assertRaises(InvalidEvent):
            self.store.ingest(bad_node, auth_context={'node_id': panel_dev['node_id'], 'data_origin': panel_dev['data_origin']})

        # Simulated token cannot submit data_origin='device'
        spoof_origin = envelope('robot.status', 3, node='SG-ROBOT')
        spoof_origin.update(data_origin='device')
        with self.assertRaises(InvalidEvent):
            self.store.ingest(spoof_origin, auth_context={'node_id': sim_dev['node_id'], 'data_origin': sim_dev['data_origin']})

        # Rotation invalidates previous credential
        old_tok = panel_dev['token']
        rotated = self.store.rotate_device_credential('SG-PANEL', actor='admin')
        self.assertIsNone(self.store.verify_device_token(old_tok))
        self.assertIsNotNone(self.store.verify_device_token(rotated['token']))
        self.assertTrue(self.store.revoke_device_credential(rotated['cred_id'], actor='admin'))
        self.assertIsNone(self.store.verify_device_token(rotated['token']))

    def test_origin_isolation_for_alarms(self):
        # Simulated critical fault must NEVER trigger real device alarm.critical
        sim_fault = envelope('panel.anomaly', 1, 'SG-P01', 'SG-PANEL')
        sim_fault.update(data_origin='simulated', fault_id='SIM-CRIT-1', event_id='SIM-CRIT-1',
                         fault_code='TEST_CRITICAL', severity='critical')
        self.store.ingest(sim_fault)
        ov = self.store.overview()
        self.assertFalse(ov['alarm']['critical'])
        self.assertTrue(ov['simulated_alarm']['critical'])
        self.assertTrue(ov['simulation_present'])

    def test_fault_audit_and_recurrence(self):
        f1 = envelope('panel.anomaly', 1, 'SG-P02', 'SG-PANEL')
        f1.update(data_origin='device', fault_id='DEV-F1', event_id='DEV-F1', fault_code='LOW_POWER', severity='warning')
        self.store.ingest(f1)
        self.store.change_fault('DEV-F1', 'acknowledged', actor='op1', reason='reviewing')
        self.assertEqual(self.store.faults('device')[0]['state'], 'acknowledged')
        self.assertIsNotNone(self.store.faults('device')[0]['ack_at'])
        audit = self.store.fault_audit('DEV-F1')
        self.assertEqual(audit[0]['to_state'], 'acknowledged')
        self.assertEqual(audit[0]['actor'], 'op1')

        # Re-emitting same fault increments recurrence_count without erasing ack state
        f2 = envelope('panel.anomaly', 2, 'SG-P02', 'SG-PANEL')
        f2.update(data_origin='device', fault_id='DEV-F1', event_id='DEV-F1', fault_code='LOW_POWER', severity='warning')
        self.store.ingest(f2)
        self.assertEqual(self.store.faults('device')[0]['recurrence_count'], 2)
        self.assertEqual(self.store.faults('device')[0]['state'], 'acknowledged')

    def test_rate_limiter_csv_safe_and_image_validation(self):
        rl = RateLimiter(max_requests=2, window_seconds=60)
        self.assertTrue(rl.allow('127.0.0.1'))
        self.assertTrue(rl.allow('127.0.0.1'))
        self.assertFalse(rl.allow('127.0.0.1'))

        self.assertEqual(csv_safe('=CMD|calc'), "'=CMD|calc")
        self.assertEqual(csv_safe('normal'), 'normal')

        valid_png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00@\x00\x00\x00@\x08\x02\x00\x00\x00'
        meta = validate_image_upload(valid_png, filename='../../evil.png')
        self.assertEqual(meta['mime_type'], 'image/png')
        self.assertEqual((meta['width'], meta['height']), (64, 64))
        self.assertNotIn('..', meta['storage_key'])
        with self.assertRaises(ValueError):
            validate_image_upload(b'not-an-image', filename='bad.txt')


if __name__ == '__main__':
    unittest.main()
