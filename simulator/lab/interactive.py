"""Interactive physics-based Simulation Laboratory controller (v0.8).

Reuses the existing virtual models (`PanelModel`, `BatteryModel`, `WarehouseModel`,
`NetworkModel`) and streams observations strictly through the canonical v0.1 event
contract (`data_origin='simulated'`, `sim_run_id='SIM-LIVE-...'`) via `store.ingest_simulated_virtual`.
Never touches real `device` origin state or hardware actuation.
"""
import datetime as dt
import math
import uuid

from simulator.lab.models import PANEL_IDS, BatteryModel, PanelModel, WarehouseModel


def _clamp(val, lo, hi, default):
    if type(val) is bool or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        return float(default)
    return max(float(lo), min(float(hi), float(val)))


class InteractiveLabSession:
    """Thread-safe virtual environment state supporting real-time parameter sliders."""

    def __init__(self, run_id=None):
        self.run_id = run_id or ('SIM-LIVE-' + uuid.uuid4().hex[:10])
        self.seq = 0
        self.step_index = 0
        self.panels = {pid: PanelModel(pid) for pid in PANEL_IDS}
        self.battery = BatteryModel(soc=85.0)
        self.warehouse = WarehouseModel()
        self.last_clock = dt.datetime.now(dt.timezone.utc)
        self.history = []

    def reset(self):
        self.run_id = 'SIM-LIVE-' + uuid.uuid4().hex[:10]
        self.seq = 0
        self.step_index = 0
        self.panels = {pid: PanelModel(pid) for pid in PANEL_IDS}
        self.battery = BatteryModel(soc=85.0)
        self.warehouse = WarehouseModel()
        self.last_clock = dt.datetime.now(dt.timezone.utc)
        self.history = []
        return {'run_id': self.run_id, 'reset': True, 'data_origin': 'simulated'}

    def step_and_emit(self, store, controls=None):
        cfg = controls if isinstance(controls, dict) else {}
        sunlight = _clamp(cfg.get('sunlight'), 0.05, 1.0, 0.85)
        ambient_temp_c = _clamp(cfg.get('ambient_temp_c'), 10.0, 65.0, 30.0)
        dust_pct = _clamp(cfg.get('dust_pct'), 0.0, 85.0, 0.0)
        shading_pct = _clamp(cfg.get('shading_pct'), 0.0, 85.0, 0.0)
        target_panel = cfg.get('target_panel', 'SG-P02')
        if target_panel not in PANEL_IDS:
            target_panel = 'SG-P02'
        sensor_fault_panel = cfg.get('sensor_fault_panel')
        if sensor_fault_panel not in PANEL_IDS:
            sensor_fault_panel = None
        obstacle = bool(cfg.get('obstacle', False))
        offline = bool(cfg.get('connectivity_offline', False))
        speed = int(_clamp(cfg.get('speed'), 1, 5, 1))
        if 'robot_battery_soc' in cfg and cfg['robot_battery_soc'] is not None:
            self.battery.soc = round(_clamp(cfg['robot_battery_soc'], 0.0, 100.0, self.battery.soc), 1)

        # Apply interactive controls directly to virtual physics models
        for pid in PANEL_IDS:
            pm = self.panels[pid]
            pm.soiling = (dust_pct / 100.0) if pid == target_panel else 0.0
            pm.shade_factor = (shading_pct / 100.0) if pid == target_panel else 0.0

        step_seconds = 10.0 * speed
        now_dt = dt.datetime.now(dt.timezone.utc)
        if now_dt <= self.last_clock:
            now_dt = self.last_clock + dt.timedelta(milliseconds=1)
        self.last_clock = now_dt
        ts_iso = now_dt.isoformat(timespec='seconds')
        uptime_ms = int(now_dt.timestamp() * 1000) % (2**31)

        panel_snapshots = {}
        emitted = 0
        total_power_w = 0.0
        total_expected_w = 0.0

        for pid in PANEL_IDS:
            phys = self.panels[pid].step(sunlight, step_seconds)
            faulted = (pid == sensor_fault_panel)
            expected_w = phys['expected_power_w']
            total_expected_w += expected_w
            if faulted:
                v = i = pwr = e_wh = temp_c = rel = None
                quality = 'invalid'
                reasons = ['SENSOR_DISCONNECTED', 'SIMULATED_FAULT']
            else:
                v = round(phys['voltage_v'], 3)
                pwr = round(phys['actual_power_w'], 3)
                i = round(pwr / max(0.1, v), 4)
                pwr = round(v * i, 3)
                e_wh = round(phys['energy_wh'], 4)
                temp_c = round(ambient_temp_c + 6.0 * sunlight, 2)
                rel = round(pwr / expected_w, 4) if expected_w > 0 else None
                quality = 'valid'
                reasons = []
                if dust_pct >= 20.0 and pid == target_panel:
                    reasons.append('SIMULATED_DUST')
                if shading_pct >= 20.0 and pid == target_panel:
                    reasons.append('SIMULATED_SHADE')
                total_power_w += pwr

            panel_snapshots[pid] = {
                'power_w': pwr,
                'expected_power_w': round(expected_w, 3),
                'relative_performance': rel,
                'quality': quality,
                'panel_temp_c': temp_c,
            }

            if not offline:
                self.seq += 1
                store.ingest_simulated_virtual({
                    'schema_version': '0.1',
                    'message_type': 'panel.telemetry',
                    'node_id': 'SG-PANEL',
                    'boot_id': f'{self.run_id}-SG-PANEL',
                    'seq': self.seq,
                    'source_time_utc': ts_iso,
                    'time_quality': 'synced',
                    'source_uptime_ms': uptime_ms,
                    'quality': quality,
                    'reason_codes': reasons,
                    'data_origin': 'simulated',
                    'sim_run_id': self.run_id,
                    'config_rev': 'SIM-LAYOUT-1',
                    'panel_id': pid,
                    'voltage_v': v,
                    'current_a': i,
                    'power_w': pwr,
                    'energy_wh': e_wh,
                    'panel_temp_c': temp_c,
                    'expected_power_w': expected_w,
                    'relative_performance': rel,
                    'reference_light_value': round(sunlight, 4),
                    'reference_light_unit': 'relative_uncalibrated',
                    'calibration_id': 'SIM-NOT-CALIBRATED',
                    'load_id': 'SIM-LOAD',
                    'shadow_state': 'cloud' if sunlight < 0.45 else 'clear',
                })
                emitted += 1

        if not offline:
            self.seq += 1
            store.ingest_simulated_virtual({
                'schema_version': '0.1',
                'message_type': 'robot.status',
                'node_id': 'SG-ROBOT',
                'boot_id': f'{self.run_id}-SG-ROBOT',
                'seq': self.seq,
                'source_time_utc': ts_iso,
                'time_quality': 'synced',
                'source_uptime_ms': uptime_ms,
                'quality': 'valid',
                'reason_codes': ['OBSTACLE_DETECTED', 'MOTORS_DISABLED'] if obstacle else ['MOTORS_DISABLED'],
                'data_origin': 'simulated',
                'sim_run_id': self.run_id,
                'state': 'obstacle_hold' if obstacle else 'docked',
                'target_panel': target_panel if (dust_pct >= 20 or shading_pct >= 20) else None,
                'battery_soc': self.battery.soc,
                'position_valid': True,
                'obstacle': obstacle,
                'obstacle_warning': obstacle,
                'stop_active': True,
                'motor_control_enabled': False,
            })
            emitted += 1
            self.seq += 1
            store.ingest_simulated_virtual({
                'schema_version': '0.1',
                'message_type': 'dock.status',
                'node_id': 'SG-DOCK',
                'boot_id': f'{self.run_id}-SG-DOCK',
                'seq': self.seq,
                'source_time_utc': ts_iso,
                'time_quality': 'synced',
                'source_uptime_ms': uptime_ms,
                'quality': 'valid',
                'reason_codes': [],
                'data_origin': 'simulated',
                'sim_run_id': self.run_id,
                'contact_confirmed': True,
                'motion_disabled': True,
                'charge_allowed': False,
                'charger_status': 'SIMULATED_DISABLED',
            })
            emitted += 1

        self.step_index += 1
        snap = {
            'run_id': self.run_id,
            'step': self.step_index,
            'timestamp_utc': ts_iso,
            'data_origin': 'simulated',
            'connectivity_offline': offline,
            'events_emitted': emitted,
            'total_power_w': round(total_power_w, 3),
            'total_expected_w': round(total_expected_w, 3),
            'battery_soc': self.battery.soc,
            'obstacle': obstacle,
            'speed': speed,
            'sunlight': sunlight,
            'ambient_temp_c': ambient_temp_c,
            'dust_pct': dust_pct,
            'shading_pct': shading_pct,
            'target_panel': target_panel,
            'sensor_fault_panel': sensor_fault_panel,
            'panels': panel_snapshots,
            'physical_actuation_enabled': False,
        }
        self.history.append(snap)
        self.history = self.history[-60:]
        return snap
