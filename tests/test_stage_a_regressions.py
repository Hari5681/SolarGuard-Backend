"""Stage A regression tests covering all 5 reproduced v0.2 correctness & isolation issues."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from backend.core import Store
from backend.database import backup_database
from simulator.closed_loop import Scenario
from simulator.run import envelope


class StageARegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / 'stage_a.sqlite3'
        self.ev_dir = Path(self.temp.name) / 'evidence'
        self.ev_dir.mkdir()
        self.store = Store(self.db_path, evidence_dir=self.ev_dir)

    def tearDown(self):
        self.store.connection.close()
        self.temp.cleanup()

    def _emit_panel_telemetry(self, seq, panel, power_w, expected_power_w=10.0, origin='device',
                              boot_id='b1', energy_wh=None, sim_run_id=None, light=0.8):
        e = envelope('panel.telemetry', seq, panel, 'SG-PANEL')
        e.update(
            data_origin=origin,
            boot_id=boot_id,
            voltage_v=5.0,
            current_a=round(power_w / 5.0, 4),
            power_w=power_w,
            expected_power_w=expected_power_w,
            energy_wh=energy_wh,
            panel_temp_c=32.0,
            reference_light_value=light,
        )
        if sim_run_id:
            e['sim_run_id'] = sim_run_id
        self.store.ingest(e)
        return e

    # Issue #1: Default operational view strictly isolated by origin
    def test_issue1_default_overview_never_overwritten_by_simulation_or_replay(self):
        self.assertEqual(self.store.schema_version, 8)
        self._emit_panel_telemetry(1, 'SG-P01', 9.0, origin='device', boot_id='dev-1')
        self._emit_panel_telemetry(2, 'SG-P01', 2.0, origin='simulated', boot_id='sim-1')
        self._emit_panel_telemetry(3, 'SG-P01', 4.0, origin='replay', boot_id='rep-1')

        default_ov = self.store.overview()
        self.assertEqual(default_ov['origin_filter'], 'device')
        self.assertEqual(default_ov['panels']['SG-P01']['power_w'], 9.0)
        self.assertEqual(default_ov['panels']['SG-P01']['data_origin'], 'device')

        all_ov = self.store.overview(origin='all')
        self.assertIn('by_origin', all_ov)
        self.assertEqual(all_ov['by_origin']['device']['panels']['SG-P01']['power_w'], 9.0)
        self.assertEqual(all_ov['by_origin']['simulated']['panels']['SG-P01']['power_w'], 2.0)
        self.assertEqual(all_ov['by_origin']['replay']['panels']['SG-P01']['power_w'], 4.0)

    # Issue #2: AI fusion evidence trust
    def test_issue2_ai_fusion_rejects_untrusted_inline_and_requires_verified_evidence(self):
        for i in range(1, 4):
            self._emit_panel_telemetry(i, 'SG-P02', 5.0, expected_power_w=10.0, origin='device', boot_id='dev-f')

        # 2a) Inline vision_event claiming valid visible_soiling is NEVER trusted
        inline_res = self.store.run_fusion(
            'SG-P02',
            origin='device',
            vision_event={'class': 'visible_soiling', 'quality': 'valid', 'evidence_id': 'FAKE-1'},
        )
        self.assertFalse(inline_res['decision']['vision_trusted'])
        self.assertEqual(inline_res['decision']['recommended_action'], 'unknown_no_dispatch')
        self.assertIn('UNTRUSTED_INLINE_VISION', inline_res['decision']['reason_codes'])

        # 2b) Stored evidence without human review or evaluated model is untrusted
        import hashlib
        img_bytes = b'stage-a-sample-image'
        img_sha = hashlib.sha256(img_bytes).hexdigest()
        (self.ev_dir / 'k1.png').write_bytes(img_bytes)
        ev = self.store.record_evidence(
            'SG-P02',
            {'storage_key': 'k1.png', 'sha256': img_sha, 'mime_type': 'image/png', 'size_bytes': len(img_bytes)},
            event_id='EVT-1',
            roi_id='SG-P02-ROI',
            quality='valid',
            vision_class='visible_soiling',
            model_version='SIM-FIXTURE-NO-MODEL',
            data_origin='device',
            config_rev='CFG-1',
        )
        unrev = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
        self.assertFalse(unrev['decision']['vision_trusted'])
        self.assertEqual(unrev['decision']['recommended_action'], 'unknown_no_dispatch')

        # 2c) Wrong panel or origin or config_rev rejected
        self.store.review_evidence(ev['evidence_id'], 'visible_soiling', quality='valid', reviewer='tech-1')
        wrong_panel = self.store.run_fusion('SG-P01', origin='device', event_id='EVT-1', evidence_id=ev['evidence_id'])
        self.assertFalse(wrong_panel['decision']['vision_trusted'])
        wrong_origin = self.store.run_fusion('SG-P02', origin='simulated', event_id='EVT-1', evidence_id=ev['evidence_id'])
        self.assertFalse(wrong_origin['decision']['vision_trusted'])
        wrong_cfg = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-OTHER')
        self.assertFalse(wrong_cfg['decision']['vision_trusted'])

        # 2d) Correctly bound human-reviewed stored evidence IS trusted for recommendation (still no actuation)
        ok = self.store.run_fusion('SG-P02', origin='device', event_id='EVT-1', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
        self.assertTrue(ok['decision']['vision_trusted'])
        self.assertEqual(ok['decision']['recommended_action'], 'cleaning_candidate')
        self.assertFalse(ok['decision']['physical_actuation_authorized'])

    # Issue #3: Device connectivity isolation across origins
    def test_issue3_simulated_heartbeat_does_not_update_real_device_registry(self):
        self.store.enroll_device('SG-PANEL', data_origin='device')
        before = self.store.list_devices(origin='device')[0]
        self.assertIsNone(before['last_seen'])

        sim_hb = envelope('heartbeat', 10, node='SG-PANEL')
        sim_hb.update(data_origin='simulated', boot_id='sim-hb-boot')
        self.store.ingest(sim_hb)

        after = self.store.list_devices(origin='device')[0]
        self.assertIsNone(after['last_seen'])
        self.assertEqual(after['connectivity']['status'], 'offline')
        # Simulated connectivity is tracked separately under connectivity_by_origin
        self.assertEqual(after['connectivity_by_origin']['simulated']['status'], 'online')

    # Issue #4: Independent simulation runs do not block each other
    def test_issue4_parallel_independent_simulation_runs(self):
        s1 = Scenario(self.store.ingest, self.store.simulation, 'recovery')
        s2 = Scenario(self.store.ingest, self.store.simulation, 'recovery')
        j1 = s1.prepare()
        j2 = s2.prepare()
        self.assertIsNotNone(j1)
        self.assertIsNotNone(j2)
        self.assertNotEqual(j1['job_id'], j2['job_id'])
        self.assertEqual(len(self.store.simulation(run_id=s1.run)['jobs']), 1)
        self.assertEqual(len(self.store.simulation(run_id=s2.run)['jobs']), 1)

        # Critical fault in s1 does NOT block s2
        s1.emit('panel.anomaly', 'SG-PANEL', 'SG-P01', fault_id='CRIT-S1', event_id='CRIT-S1',
                fault_code='TEST_CRITICAL', severity='critical')
        self.assertIsNotNone(self.store.workflow.critical(run=s1.run))
        self.assertIsNone(self.store.workflow.critical(run=s2.run))

    # Issue #5: Energy calculation paired samples, resets, missing intervals, mixed sim runs
    def test_issue5_energy_paired_resets_gaps_and_run_separation(self):
        # Unpaired valid sample (expected_power_w=None) must NOT skew paired ratio
        self._emit_panel_telemetry(1, 'SG-P01', 10.0, expected_power_w=None, origin='device', boot_id='e1', energy_wh=5.0)
        self._emit_panel_telemetry(2, 'SG-P01', 5.0, expected_power_w=10.0, origin='device', boot_id='e1', energy_wh=7.5)
        # Simulated counter reset (energy_wh drops from 7.5 -> 2.0)
        self._emit_panel_telemetry(3, 'SG-P01', 5.0, expected_power_w=10.0, origin='device', boot_id='e1', energy_wh=2.0)
        # Force a missing interval (>30s gap)
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=120)).isoformat(timespec='seconds')
        with self.store.connection:
            self.store.connection.execute('UPDATE events SET received_at=? WHERE seq=1', (old_ts,))

        summary = self.store.energy_summary(origin='device')
        p1 = summary['panels']['SG-P01']
        self.assertEqual(p1['paired_samples'], 2)
        self.assertEqual(p1['unpaired_samples'], 1)
        self.assertAlmostEqual(p1['relative_performance'], 0.5, places=4)
        self.assertEqual(p1['counter_resets'], 1)
        self.assertAlmostEqual(p1['energy_delta_wh'], 4.5, places=4)  # (7.5-5.0) + 2.0
        self.assertEqual(p1['missing_intervals'], 1)

        # Mixed simulation runs are explicitly flagged
        self._emit_panel_telemetry(1, 'SG-P02', 8.0, origin='simulated', boot_id='r1', sim_run_id='SIM-AAA')
        self._emit_panel_telemetry(1, 'SG-P02', 4.0, origin='simulated', boot_id='r2', sim_run_id='SIM-BBB')
        sim_sum = self.store.energy_summary(origin='simulated')
        self.assertTrue(sim_sum['mixed_simulation_runs'])
        filtered = self.store.energy_summary(origin='simulated', sim_run_id='SIM-AAA')
        self.assertFalse(filtered['mixed_simulation_runs'])
        self.assertAlmostEqual(filtered['panels']['SG-P02']['avg_power_w'], 8.0)

    # Extra: recurrence after resolution + backup/restore + restart reconciliation
    def test_recurrence_after_resolution_and_backup_restore(self):
        a1 = envelope('panel.anomaly', 1, 'SG-P03', 'SG-PANEL')
        a1.update(data_origin='device', fault_id='DEV-REC', event_id='DEV-REC', fault_code='SHADE', severity='warning')
        self.store.ingest(a1)
        self.store.change_fault('DEV-REC', 'resolved', actor='tech', reason='cleared')
        self.store.ack_notification(self.store.notifications('device')[0]['id'], actor='tech')

        a2 = envelope('panel.anomaly', 2, 'SG-P03', 'SG-PANEL')
        a2.update(data_origin='device', fault_id='DEV-REC', event_id='DEV-REC', fault_code='SHADE', severity='warning')
        self.store.ingest(a2)
        audit_states = [r['to_state'] for r in self.store.fault_audit('DEV-REC')]
        self.assertIn('recurred', audit_states)
        self.assertEqual(self.store.notifications('device')[0]['state'], 'open')

        # Backup and reopen preserves full state
        bak = Path(self.temp.name) / 'restored.sqlite3'
        backup_database(self.store.connection, bak)
        restored = Store(bak)
        try:
            self.assertEqual(restored.schema_version, 8)
            self.assertEqual(restored.faults('device')[0]['recurrence_count'], 2)
        finally:
            restored.connection.close()


if __name__ == '__main__':
    unittest.main()
