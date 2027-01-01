"""Tests for simulator/alert_scenarios.py covering all 9 alerts, priority, ack & reconnect."""
import unittest

from simulator.alert_scenarios import run_alert_scenarios


class V06AlertSimulatorTests(unittest.TestCase):
    def test_alert_scenarios_all_pass_and_stay_isolated(self):
        report = run_alert_scenarios(sim_run_id='SIM-ALERTS-TEST')
        self.assertTrue(report['ok'], report)
        r = report['results']
        self.assertEqual(r['all_9_conditions']['count'], 9)
        self.assertTrue(r['all_9_conditions']['all_hw_alarms_blocked'])
        self.assertTrue(r['duplicate_suppression']['suppressed'])
        self.assertEqual(r['priority_preemption']['top_queue_priority'], 10)
        self.assertEqual(r['priority_preemption']['real_buzzer_pattern'], 'off')
        self.assertEqual(r['origin_isolation']['device_condition'], 'normal')
        self.assertTrue(r['acknowledgement']['acknowledged'])
        self.assertTrue(r['reconnect_recovery']['recovered'])
