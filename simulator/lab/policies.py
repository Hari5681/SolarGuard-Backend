"""Stage C — Restricted policy observations, cleaning optimizer, and 4 interchangeable policies.

Ground-truth isolation guarantee:
- Policies ONLY receive `PolicyObservation` (public telemetry, optional camera fixture
  observation, robot/battery status, and policy-owned cooldown/attempt counters).
- Policies NEVER receive `true_label`, `cleanable`, `scenario_name`, `expected_outcome`,
  or hidden panel parameters.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

PANEL_IDS = ('SG-P01', 'SG-P02', 'SG-P03')


@dataclass(frozen=True)
class PolicyObservation:
    """Strictly restricted observation projection exposed to cleaning policies."""
    step: int
    telemetry: Dict[str, dict]  # panel_id -> public panel.telemetry dict
    common_cause_drop: bool
    battery_soc: float
    robot_docked: bool
    mission_active: bool
    camera_fn: Optional[object] = None  # callable(panel_id) -> simulated camera.observe() dict
    attempts_by_panel: Dict[str, int] = field(default_factory=dict)
    cooldown_until_by_panel: Dict[str, int] = field(default_factory=dict)
    escalated_panels: tuple = ()


class CleaningOptimizer:
    """Prioritizes cleaning requests using sustained deficit, cooldown, reserve, and energy economics.

    Distinguishes `request_cleaning` (recommendation) from `mission_authorized` (safety veto).
    """
    def __init__(self, low_perf_threshold=0.80, min_light=0.25, persistence=3,
                 cooldown_steps=4, max_attempts_per_panel=2, horizon_hours=2.0,
                 mission_energy_wh=3.2, min_reserve_soc=40.0):
        self.low_perf_threshold = float(low_perf_threshold)
        self.min_light = float(min_light)
        self.persistence = int(persistence)
        self.cooldown_steps = int(cooldown_steps)
        self.max_attempts_per_panel = int(max_attempts_per_panel)
        self.horizon_hours = float(horizon_hours)
        self.mission_energy_wh = float(mission_energy_wh)
        self.min_reserve_soc = float(min_reserve_soc)

    def evaluate_candidate(self, panel_id, obs: PolicyObservation, history_ratios: List[float]):
        attempts = obs.attempts_by_panel.get(panel_id, 0)
        cooldown_until = obs.cooldown_until_by_panel.get(panel_id, -1)
        if panel_id in obs.escalated_panels:
            return {'request_cleaning': False, 'reason': 'MAINTENANCE_ESCALATED', 'priority': 0.0}
        if attempts >= self.max_attempts_per_panel:
            return {'request_cleaning': False, 'reason': 'MAX_ATTEMPTS_REACHED', 'priority': 0.0}
        if obs.step < cooldown_until:
            return {'request_cleaning': False, 'reason': 'COOLDOWN_ACTIVE', 'priority': 0.0}
        if len(history_ratios) < self.persistence or not all(r < self.low_perf_threshold for r in history_ratios[-self.persistence:]):
            return {'request_cleaning': False, 'reason': 'NO_PERSISTENT_DEFICIT', 'priority': 0.0}

        tel = obs.telemetry.get(panel_id, {})
        exp = tel.get('expected_power_w') or 0.0
        pwr = tel.get('power_w') or 0.0
        recoverable_wh = max(0.0, (exp - pwr) * self.horizon_hours)
        priority = round(recoverable_wh - self.mission_energy_wh * 0.25, 4)
        reserve_ok = obs.battery_soc >= self.min_reserve_soc
        return {
            'request_cleaning': True,
            'mission_authorized': bool(reserve_ok and obs.robot_docked and not obs.mission_active),
            'reason': 'PERSISTENT_DEFICIT_CANDIDATE' if reserve_ok else 'LOW_BATTERY_RESERVE',
            'estimated_recoverable_wh': round(recoverable_wh, 4),
            'priority': priority,
        }


class BasePolicy:
    name = 'base'

    def decide(self, obs: PolicyObservation) -> dict:
        raise NotImplementedError

    def checkpoint(self) -> dict:
        return {}

    def restore(self, data: dict):
        pass


class NoCleanPolicy(BasePolicy):
    """Strategy 1: Baseline that never requests cleaning."""
    name = 'no_clean'

    def decide(self, obs: PolicyObservation) -> dict:
        return {'target_panel': None, 'reason': 'NO_CLEAN_BASELINE', 'inspections': 0, 'abstained': False}


class FixedSchedulePolicy(BasePolicy):
    """Strategy 2: Configurable periodic cleaning rotating through SG-P01..SG-P03."""
    name = 'fixed_schedule'

    def __init__(self, interval_steps=10):
        self.interval_steps = max(1, int(interval_steps))
        self._cursor = 0

    def decide(self, obs: PolicyObservation) -> dict:
        if obs.mission_active or obs.step == 0 or (obs.step % self.interval_steps != 0):
            return {'target_panel': None, 'reason': 'SCHEDULE_WAIT', 'inspections': 0, 'abstained': False}
        panel = PANEL_IDS[self._cursor % len(PANEL_IDS)]
        self._cursor += 1
        return {'target_panel': panel, 'reason': 'FIXED_SCHEDULE_DUE', 'inspections': 0, 'abstained': False}

    def checkpoint(self) -> dict:
        return {'cursor': self._cursor, 'interval_steps': self.interval_steps}

    def restore(self, data: dict):
        self._cursor = int(data.get('cursor', 0))
        self.interval_steps = int(data.get('interval_steps', self.interval_steps))


class ThresholdPolicy(BasePolicy):
    """Strategy 3: Persistent electrical-performance-threshold cleaning (no camera)."""
    name = 'electrical_threshold'

    def __init__(self, optimizer: Optional[CleaningOptimizer] = None):
        self.optimizer = optimizer or CleaningOptimizer()
        self._ratios: Dict[str, List[float]] = {p: [] for p in PANEL_IDS}

    def _record(self, obs: PolicyObservation):
        for pid in PANEL_IDS:
            tel = obs.telemetry.get(pid)
            # D0.1: Reset persistence immediately on missing, invalid, dropped, or low-light readings
            if (
                not tel
                or tel.get('quality') != 'valid'
                or (tel.get('reference_light_value') or 0) < self.optimizer.min_light
            ):
                self._ratios[pid] = []
                continue
            exp = tel.get('expected_power_w')
            pwr = tel.get('power_w')
            if exp and exp > 0 and pwr is not None:
                self._ratios[pid].append(pwr / exp)
                self._ratios[pid] = self._ratios[pid][-10:]
            else:
                self._ratios[pid] = []

    def decide(self, obs: PolicyObservation) -> dict:
        self._record(obs)
        if obs.mission_active:
            return {'target_panel': None, 'reason': 'MISSION_ACTIVE', 'inspections': 0, 'abstained': False}
        if obs.common_cause_drop:
            return {'target_panel': None, 'reason': 'COMMON_CAUSE_DROP', 'inspections': 0, 'abstained': True}
        best_panel, best_prio = None, -1e9
        for pid in PANEL_IDS:
            ev = self.optimizer.evaluate_candidate(pid, obs, self._ratios[pid])
            if ev['request_cleaning'] and ev['priority'] > best_prio:
                best_panel, best_prio = pid, ev['priority']
        if best_panel:
            return {'target_panel': best_panel, 'reason': 'ELECTRICAL_THRESHOLD_EXCEEDED', 'inspections': 0, 'abstained': False}
        return {'target_panel': None, 'reason': 'WITHIN_THRESHOLD', 'inspections': 0, 'abstained': False}

    def checkpoint(self) -> dict:
        return {'ratios': {k: list(v) for k, v in self._ratios.items()}}

    def restore(self, data: dict):
        self._ratios = {p: list(data.get('ratios', {}).get(p, [])) for p in PANEL_IDS}


class EvidenceGatedPolicy(BasePolicy):
    """Strategy 4: Multimodal evidence-gated selective cleaning (electrical + camera ROI check)."""
    name = 'evidence_gated'

    def __init__(self, optimizer: Optional[CleaningOptimizer] = None):
        self.optimizer = optimizer or CleaningOptimizer()
        self._ratios: Dict[str, List[float]] = {p: [] for p in PANEL_IDS}

    def _record(self, obs: PolicyObservation):
        for pid in PANEL_IDS:
            tel = obs.telemetry.get(pid)
            # D0.1: Reset persistence immediately on missing, invalid, dropped, or low-light readings
            if (
                not tel
                or tel.get('quality') != 'valid'
                or (tel.get('reference_light_value') or 0) < self.optimizer.min_light
            ):
                self._ratios[pid] = []
                continue
            exp = tel.get('expected_power_w')
            pwr = tel.get('power_w')
            if exp and exp > 0 and pwr is not None:
                self._ratios[pid].append(pwr / exp)
                self._ratios[pid] = self._ratios[pid][-10:]
            else:
                self._ratios[pid] = []

    def decide(self, obs: PolicyObservation) -> dict:
        self._record(obs)
        if obs.mission_active:
            return {'target_panel': None, 'reason': 'MISSION_ACTIVE', 'inspections': 0, 'abstained': False}
        if obs.common_cause_drop:
            return {'target_panel': None, 'reason': 'COMMON_CAUSE_DROP', 'inspections': 0, 'abstained': True}

        inspections = 0
        abstained = False
        best_panel, best_prio = None, -1e9
        for pid in PANEL_IDS:
            ev = self.optimizer.evaluate_candidate(pid, obs, self._ratios[pid])
            if not ev['request_cleaning']:
                continue
            if obs.camera_fn is None:
                abstained = True
                continue
            inspections += 1
            cam = obs.camera_fn(pid)
            roi_ok = cam.get('roi_id') == f'{pid}-ROI' and cam.get('identity_confirmed') is True
            if not roi_ok or cam.get('quality') != 'valid' or cam.get('class') == 'unknown':
                abstained = True
                continue
            if cam.get('class') == 'visible_soiling' and ev['priority'] > best_prio:
                best_panel, best_prio = pid, ev['priority']
            else:
                # Non-cleanable visible fault (shade/obstruction/damage/apparently_clean) -> abstain from cleaning
                abstained = True

        if best_panel:
            return {'target_panel': best_panel, 'reason': 'EVIDENCE_GATED_SOILING_CONFIRMED', 'inspections': inspections, 'abstained': False}
        return {
            'target_panel': None,
            'reason': 'ABSTAIN_NON_CLEANABLE_OR_UNCERTAIN' if abstained else 'NO_CLEANABLE_CANDIDATE',
            'inspections': inspections,
            'abstained': abstained,
        }

    def checkpoint(self) -> dict:
        return {'ratios': {k: list(v) for k, v in self._ratios.items()}}

    def restore(self, data: dict):
        self._ratios = {p: list(data.get('ratios', {}).get(p, [])) for p in PANEL_IDS}


POLICY_REGISTRY = {
    'no_clean': NoCleanPolicy,
    'fixed_schedule': FixedSchedulePolicy,
    'electrical_threshold': ThresholdPolicy,
    'evidence_gated': EvidenceGatedPolicy,
}


def build_policy(name='evidence_gated', **kwargs) -> BasePolicy:
    if name not in POLICY_REGISTRY:
        raise ValueError(f'Unknown policy: {name}')
    return POLICY_REGISTRY[name](**kwargs)
