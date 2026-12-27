"""Independent virtual physical/cyber models for SolarGuard AI simulation lab.

All values produced by these models are strictly SYNTHETIC and uncalibrated.
Hidden ground truth stays inside the model state; only emitted observations are
sent to diagnostic engines.
"""
import math

PANEL_IDS = ('SG-P01', 'SG-P02', 'SG-P03')


class EnvironmentModel:
    """Diurnal irradiance, ambient temperature, and cloud cover transients."""
    def __init__(self, base_light=0.85, diurnal_variation=False, cloud_window=None, base_temp_c=30.0):
        self.base_light = float(base_light)
        self.diurnal_variation = bool(diurnal_variation)
        self.cloud_window = tuple(cloud_window) if cloud_window else None
        self.base_temp_c = float(base_temp_c)

    def sample(self, step, total_steps):
        if self.diurnal_variation:
            phase = math.pi * (step / max(1, total_steps - 1))
            light = max(0.05, round(0.15 + 0.85 * math.sin(phase), 4))
        else:
            light = self.base_light
        cloud_active = bool(self.cloud_window and self.cloud_window[0] <= step <= self.cloud_window[1])
        if cloud_active:
            light = max(0.05, round(light * 0.45, 4))
        temp_c = round(self.base_temp_c + 6.0 * light, 2)
        return {'light': light, 'temp_c': temp_c, 'cloud_active': cloud_active}


class PanelModel:
    """Virtual PV module with gradual soiling, shading, obstruction, non-cleanable fault, and cleaning."""
    def __init__(self, panel_id, nominal_power_w=10.0, nominal_v=5.0,
                 soiling_rate=0.0, initial_soiling=0.0, shade_factor=0.0,
                 obstruction_factor=0.0, non_cleanable_loss=0.0):
        self.panel_id = panel_id
        self.nominal_power_w = float(nominal_power_w)
        self.nominal_v = float(nominal_v)
        self.soiling_rate = float(soiling_rate)
        self.soiling = max(0.0, min(0.85, float(initial_soiling)))
        self.shade_factor = max(0.0, min(0.85, float(shade_factor)))
        self.obstruction_factor = max(0.0, min(0.9, float(obstruction_factor)))
        self.non_cleanable_loss = max(0.0, min(0.9, float(non_cleanable_loss)))
        self.energy_wh = 0.0

    def step(self, light, step_seconds):
        self.soiling = min(0.85, self.soiling + self.soiling_rate)
        expected_w = self.nominal_power_w * light
        effective_factor = max(
            0.05,
            (1.0 - self.soiling) * (1.0 - self.shade_factor)
            * (1.0 - self.obstruction_factor) * (1.0 - self.non_cleanable_loss),
        )
        actual_w = expected_w * effective_factor
        self.energy_wh += actual_w * (step_seconds / 3600.0)
        return {
            'expected_power_w': round(expected_w, 4),
            'actual_power_w': round(actual_w, 4),
            'voltage_v': round(self.nominal_v * (0.95 + 0.05 * light), 4),
            'energy_wh': round(self.energy_wh, 6),
        }

    def apply_cleaning(self, effectiveness=0.9):
        """Reduce ONLY removable soiling; shading, obstruction & electrical faults persist."""
        self.soiling = max(0.0, round(self.soiling * (1.0 - max(0.0, min(1.0, effectiveness))), 4))

    def hidden_ground_truth(self):
        if self.non_cleanable_loss >= 0.2:
            label = 'non_cleanable_fault'
        elif self.obstruction_factor >= 0.2:
            label = 'obstruction'
        elif self.shade_factor >= 0.2:
            label = 'shade'
        elif self.soiling >= 0.2:
            label = 'visible_soiling'
        else:
            label = 'apparently_clean'
        return {
            'panel_id': self.panel_id,
            'true_label': label,
            'cleanable': label == 'visible_soiling',
            'soiling': round(self.soiling, 4),
            'shade_factor': round(self.shade_factor, 4),
            'obstruction_factor': round(self.obstruction_factor, 4),
            'non_cleanable_loss': round(self.non_cleanable_loss, 4),
        }

    def checkpoint(self):
        return {
            'panel_id': self.panel_id,
            'nominal_power_w': self.nominal_power_w,
            'nominal_v': self.nominal_v,
            'soiling_rate': self.soiling_rate,
            'soiling': self.soiling,
            'shade_factor': self.shade_factor,
            'obstruction_factor': self.obstruction_factor,
            'non_cleanable_loss': self.non_cleanable_loss,
            'energy_wh': self.energy_wh,
        }

    @classmethod
    def from_checkpoint(cls, d):
        m = cls(
            d['panel_id'], d['nominal_power_w'], d['nominal_v'], d['soiling_rate'],
            d['soiling'], d['shade_factor'], d['obstruction_factor'], d['non_cleanable_loss'],
        )
        m.energy_wh = float(d.get('energy_wh', 0.0))
        return m


class SensorModel:
    """Adds configurable noise, linear drift, or sensor disconnection flags."""
    def __init__(self, noise_std=0.01, drift_per_step=0.0, disconnected_panels=()):
        self.noise_std = float(noise_std)
        self.drift_per_step = float(drift_per_step)
        self.disconnected_panels = set(disconnected_panels)

    def measure(self, rng, panel_id, phys, step, ambient_temp_c):
        if panel_id in self.disconnected_panels:
            return {
                'quality': 'invalid',
                'reason_codes': ['SENSOR_DISCONNECTED'],
                'voltage_v': None,
                'current_a': None,
                'power_w': None,
                'energy_wh': None,
                'panel_temp_c': None,
                'expected_power_w': phys['expected_power_w'],
                'relative_performance': None,
            }
        noise = rng.gauss(0.0, self.noise_std) if self.noise_std > 0 else 0.0
        drift = self.drift_per_step * step
        pwr = max(0.0, phys['actual_power_w'] * (1.0 + noise + drift))
        v = max(0.1, phys['voltage_v'] * (1.0 + noise * 0.25))
        i = pwr / v
        rel = (pwr / phys['expected_power_w']) if phys['expected_power_w'] > 0 else None
        return {
            'quality': 'valid',
            'reason_codes': ['SIMULATED_DRIFT'] if abs(drift) > 0.02 else [],
            'voltage_v': round(v, 3),
            'current_a': round(i, 4),
            'power_w': round(v * i, 3),
            'energy_wh': round(phys['energy_wh'], 4),
            'panel_temp_c': round(ambient_temp_c + (rng.uniform(-0.3, 0.3) if self.noise_std > 0 else 0.0), 2),
            'expected_power_w': phys['expected_power_w'],
            'relative_performance': round(rel, 4) if rel is not None else None,
        }


class CameraFixtureModel:
    """Synthetic camera fixture generator — explicitly NOT real AI inference."""
    def __init__(self, glare=False, blur=False, wrong_roi=False, conflicting_label=None):
        self.glare = bool(glare)
        self.blur = bool(blur)
        self.wrong_roi = bool(wrong_roi)
        self.conflicting_label = conflicting_label

    def observe(self, panel_id, hidden_truth, seq, run_id):
        reasons = ['SIM_FIXTURE_NOT_REAL_IMAGE']
        if self.glare:
            return {
                'class': 'unknown',
                'quality': 'unknown',
                'roi_id': f'{panel_id}-ROI',
                'identity_confirmed': True,
                'model_version': 'SIM-FIXTURE-NO-MODEL',
                'score': None,
                'evidence_id': f'{run_id}-IMG-{seq}',
                'reason_codes': reasons + ['IMAGE_GLARE'],
            }
        if self.blur:
            return {
                'class': 'unknown',
                'quality': 'unknown',
                'roi_id': f'{panel_id}-ROI',
                'identity_confirmed': False,
                'model_version': 'SIM-FIXTURE-NO-MODEL',
                'score': None,
                'evidence_id': f'{run_id}-IMG-{seq}',
                'reason_codes': reasons + ['IMAGE_BLUR'],
            }
        wrong_panel = 'SG-P01' if panel_id != 'SG-P01' else 'SG-P02'
        roi_id = f'{wrong_panel}-ROI' if self.wrong_roi else f'{panel_id}-ROI'
        label = self.conflicting_label or (
            'visible_damage' if hidden_truth['true_label'] == 'non_cleanable_fault'
            else hidden_truth['true_label']
        )
        return {
            'class': label,
            'quality': 'valid' if not self.wrong_roi else 'invalid',
            'roi_id': roi_id,
            'identity_confirmed': not self.wrong_roi,
            'model_version': 'SIM-FIXTURE-NO-MODEL',
            'score': None,
            'evidence_id': f'{run_id}-IMG-{seq}',
            'reason_codes': reasons + (['ROI_MISMATCH'] if self.wrong_roi else []),
        }


class BatteryModel:
    """Synthetic robot battery energy accounting (Wh / SOC %)."""
    def __init__(self, soc=85.0, capacity_wh=40.0, reserve_min_soc=40.0):
        self.soc = max(0.0, min(100.0, float(soc)))
        self.capacity_wh = float(capacity_wh)
        self.reserve_min_soc = float(reserve_min_soc)
        self.consumed_wh = 0.0

    def consume_wh(self, wh):
        wh = max(0.0, float(wh))
        self.consumed_wh += wh
        delta_soc = (wh / max(0.1, self.capacity_wh)) * 100.0
        self.soc = max(0.0, round(self.soc - delta_soc, 2))

    def charge_wh(self, wh):
        wh = max(0.0, float(wh))
        delta_soc = (wh / max(0.1, self.capacity_wh)) * 100.0
        self.soc = min(100.0, round(self.soc + delta_soc, 2))

    def has_reserve(self):
        return self.soc >= self.reserve_min_soc

    def checkpoint(self):
        return {'soc': self.soc, 'capacity_wh': self.capacity_wh, 'reserve_min_soc': self.reserve_min_soc, 'consumed_wh': self.consumed_wh}


class RobotModel:
    """Virtual robot state, travel/cleaning duration, obstacle & E-stop simulation."""
    def __init__(self, stop_active=False, obstacle=False, wrong_panel=False, energy_per_mission_wh=3.2):
        self.state = 'docked'
        self.target_panel = None
        self.position_valid = True
        self.stop_active = bool(stop_active)
        self.obstacle = bool(obstacle)
        self.wrong_panel = bool(wrong_panel)
        self.energy_per_mission_wh = float(energy_per_mission_wh)
        self.missions_attempted = 0
        self.missions_completed = 0

    def can_move(self, battery):
        return (not self.stop_active) and (not self.obstacle) and self.position_valid and battery.has_reserve()

    def checkpoint(self):
        return {
            'state': self.state, 'target_panel': self.target_panel, 'position_valid': self.position_valid,
            'stop_active': self.stop_active, 'obstacle': self.obstacle, 'wrong_panel': self.wrong_panel,
            'energy_per_mission_wh': self.energy_per_mission_wh,
            'missions_attempted': self.missions_attempted, 'missions_completed': self.missions_completed,
        }

    @classmethod
    def from_checkpoint(cls, d):
        m = cls(d['stop_active'], d['obstacle'], d['wrong_panel'], d.get('energy_per_mission_wh', 3.2))
        m.state = d.get('state', 'docked')
        m.target_panel = d.get('target_panel')
        m.position_valid = bool(d.get('position_valid', True))
        m.missions_attempted = int(d.get('missions_attempted', 0))
        m.missions_completed = int(d.get('missions_completed', 0))
        return m


class WarehouseModel:
    """Virtual dock contact, charging interlock, and failed docking state."""
    def __init__(self, fail_docking=False, charge_interlock_fault=False):
        self.contact_confirmed = True
        self.motion_disabled = True
        self.charge_allowed = False
        self.fail_docking = bool(fail_docking)
        self.charge_interlock_fault = bool(charge_interlock_fault)

    def dock_robot(self):
        if self.fail_docking:
            self.contact_confirmed = False
            self.motion_disabled = False
            return False
        self.contact_confirmed = True
        self.motion_disabled = True
        self.charge_allowed = self.charge_interlock_fault  # normally False when mission gate checks
        return True

    def checkpoint(self):
        return {
            'contact_confirmed': self.contact_confirmed, 'motion_disabled': self.motion_disabled,
            'charge_allowed': self.charge_allowed, 'fail_docking': self.fail_docking,
            'charge_interlock_fault': self.charge_interlock_fault,
        }

    @classmethod
    def from_checkpoint(cls, d):
        m = cls(d['fail_docking'], d['charge_interlock_fault'])
        m.contact_confirmed = bool(d.get('contact_confirmed', True))
        m.motion_disabled = bool(d.get('motion_disabled', True))
        m.charge_allowed = bool(d.get('charge_allowed', False))
        return m


class NetworkModel:
    """Simulates packet loss, delay markers, duplicate delivery, and missing ACKs."""
    def __init__(self, drop_rate=0.0, duplicate_rate=0.0, delay_ms=0, drop_ack=False):
        self.drop_rate = max(0.0, min(1.0, float(drop_rate)))
        self.duplicate_rate = max(0.0, min(1.0, float(duplicate_rate)))
        self.delay_ms = max(0, int(delay_ms))
        self.drop_ack = bool(drop_ack)
        self.dropped_count = 0
        self.duplicated_count = 0

    def transmit(self, rng, message_type):
        if message_type == 'job.ack' and self.drop_ack:
            self.dropped_count += 1
            return []
        if self.drop_rate > 0 and rng.random() < self.drop_rate:
            self.dropped_count += 1
            return []
        if self.duplicate_rate > 0 and rng.random() < self.duplicate_rate:
            self.duplicated_count += 1
            return ['deliver', 'duplicate']
        return ['deliver']

    def checkpoint(self):
        return {
            'drop_rate': self.drop_rate,
            'duplicate_rate': self.duplicate_rate,
            'delay_ms': self.delay_ms,
            'drop_ack': self.drop_ack,
            'dropped_count': self.dropped_count,
            'duplicated_count': self.duplicated_count,
        }

    @classmethod
    def from_checkpoint(cls, d):
        m = cls(d['drop_rate'], d['duplicate_rate'], d['delay_ms'], d['drop_ack'])
        m.dropped_count = int(d.get('dropped_count', 0))
        m.duplicated_count = int(d.get('duplicated_count', 0))
        return m
