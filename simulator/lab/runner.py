"""Deterministic Simulation Laboratory Runner with checkpoints & hidden ground truth separation.

Emits canonical SolarGuard v0.1 envelopes ONLY (data_origin='simulated').
Stage C policy benchmarking plugs in via the CleaningPolicy interface below.
"""
import random
import uuid
from typing import Protocol

from simulator.lab.clock import VirtualClock
from simulator.lab.models import (
    PANEL_IDS,
    BatteryModel,
    CameraFixtureModel,
    EnvironmentModel,
    NetworkModel,
    PanelModel,
    RobotModel,
    SensorModel,
    WarehouseModel,
)
from simulator.lab.scenarios import get_scenario


class CleaningPolicy(Protocol):
    """Interface for Stage C cleaning-policy benchmarks (must NEVER read hidden ground truth)."""
    name: str

    def decide(self, step, observations, robot_state, battery_soc) -> str | None:
        """Return target panel_id to request cleaning, or None."""


class SimulationRunner:
    """Runs one isolated, seeded virtual SolarGuard scenario with strict observation/truth separation."""
    def __init__(self, scenario='healthy', seed=42, run_id=None, speed=1.0, step_seconds=10.0, overrides=None):
        self.scenario_name = scenario
        self.seed = int(seed)
        self.run_id = run_id or ('SIM-LAB-' + uuid.uuid4().hex[:12])
        self.manifest = get_scenario(scenario)
        if overrides:
            self.manifest.update(overrides)
        self.total_steps = int(self.manifest.get('total_steps', 12))
        self.rng = random.Random(self.seed)
        self.clock = VirtualClock(step_seconds=step_seconds, speed=speed)
        self.step_index = 0
        self.seq = 0
        self.state = 'created'

        env_cfg = self.manifest.get('env', {})
        self.env = EnvironmentModel(**env_cfg)
        p_cfg = self.manifest.get('panels', {})
        self.panels = {pid: PanelModel(pid, **p_cfg.get(pid, {})) for pid in PANEL_IDS}
        self.sensor = SensorModel(**self.manifest.get('sensor', {}))
        self.camera = CameraFixtureModel(**self.manifest.get('camera', {}))
        self.robot = RobotModel(**self.manifest.get('robot', {}))
        self.battery = BatteryModel(**self.manifest.get('battery', {}))
        self.warehouse = WarehouseModel(**self.manifest.get('warehouse', {}))
        self.network = NetworkModel(**self.manifest.get('network', {}))

        # Separate logs: observations are emitted to backend; ground_truth stays hidden from diagnostics
        self.emitted_events = []
        self.ground_truth_log = []

    def _envelope(self, kind, node_id, panel_id=None, **payload):
        self.seq += 1
        env = {
            'schema_version': '0.1',
            'message_type': kind,
            'node_id': node_id,
            'boot_id': f'{self.run_id}-{node_id}',
            'seq': self.seq,
            'source_time_utc': self.clock.now_iso(),
            'time_quality': 'synced',
            'source_uptime_ms': self.clock.uptime_ms(),
            'quality': payload.pop('quality', 'valid'),
            'reason_codes': payload.pop('reason_codes', []),
            'data_origin': 'simulated',
            'sim_run_id': self.run_id,
            'config_rev': 'SIM-LAYOUT-1',
        }
        if panel_id is not None:
            env['panel_id'] = panel_id
        env.update(payload)
        return env

    def step(self, sink=None):
        """Advance one virtual tick; emits ONLY observations (no hidden labels) to `sink`."""
        if self.clock.paused:
            self.state = 'paused'
            return []
        if self.step_index >= self.total_steps:
            self.state = 'completed'
            return []

        self.state = 'running'
        env_sample = self.env.sample(self.step_index, self.total_steps)
        light = env_sample['light']
        temp_c = env_sample['temp_c']
        step_events = []
        step_truth = {'step': self.step_index, 'virtual_time_utc': self.clock.now_iso(), 'env': env_sample, 'panels': {}}

        for pid in PANEL_IDS:
            phys = self.panels[pid].step(light, self.clock.step_seconds)
            step_truth['panels'][pid] = self.panels[pid].hidden_ground_truth()
            obs = self.sensor.measure(self.rng, pid, phys, self.step_index, temp_c)
            ev = self._envelope(
                'panel.telemetry', 'SG-PANEL', pid,
                quality=obs['quality'],
                reason_codes=obs['reason_codes'],
                voltage_v=obs['voltage_v'],
                current_a=obs['current_a'],
                power_w=obs['power_w'],
                energy_wh=obs['energy_wh'],
                panel_temp_c=obs['panel_temp_c'],
                expected_power_w=obs['expected_power_w'],
                relative_performance=obs['relative_performance'],
                reference_light_value=light,
                reference_light_unit='relative_uncalibrated',
                calibration_id='SIM-NOT-CALIBRATED',
                load_id='SIM-LOAD',
                shadow_state='clear' if not env_sample['cloud_active'] else 'cloud',
            )
            step_events.append(ev)

        # Robot & dock status envelopes
        step_events.append(self._envelope(
            'robot.status', 'SG-ROBOT',
            state=self.robot.state,
            target_panel=self.robot.target_panel,
            position_valid=self.robot.position_valid,
            battery_soc=self.battery.soc,
            obstacle=self.robot.obstacle,
            stop_active=self.robot.stop_active,
            safety_state='SIMULATION_ONLY',
        ))
        step_events.append(self._envelope(
            'dock.status', 'SG-DOCK',
            contact_confirmed=self.warehouse.contact_confirmed,
            motion_disabled=self.warehouse.motion_disabled,
            charge_allowed=self.warehouse.charge_allowed,
            charger_status='SIMULATED_DISABLED',
        ))

        # Apply network model (drops & duplicates) before delivering observations
        delivered = []
        for ev in step_events:
            actions = self.network.transmit(self.rng, ev['message_type'])
            for _ in actions:
                delivered.append(ev)
                self.emitted_events.append(ev)
                if sink is not None:
                    sink(ev)

        self.ground_truth_log.append(step_truth)
        self.step_index += 1
        self.clock.advance()
        if self.step_index >= self.total_steps:
            self.state = 'completed'
        return delivered

    def run_all(self, sink=None):
        """Execute remaining ticks to completion and return machine-readable summary."""
        while self.step_index < self.total_steps and not self.clock.paused:
            self.step(sink=sink)
        return self.result_summary()

    def pause(self):
        self.clock.pause()
        self.state = 'paused'

    def resume(self):
        self.clock.resume()
        if self.step_index < self.total_steps:
            self.state = 'running'

    def reset(self):
        self.rng = random.Random(self.seed)
        self.clock.reset()
        self.step_index = 0
        self.seq = 0
        self.state = 'reset'
        p_cfg = self.manifest.get('panels', {})
        self.panels = {pid: PanelModel(pid, **p_cfg.get(pid, {})) for pid in PANEL_IDS}
        self.battery = BatteryModel(**self.manifest.get('battery', {}))
        self.robot = RobotModel(**self.manifest.get('robot', {}))
        self.warehouse = WarehouseModel(**self.manifest.get('warehouse', {}))
        self.network = NetworkModel(**self.manifest.get('network', {}))
        self.emitted_events = []
        self.ground_truth_log = []

    def checkpoint(self):
        return {
            'run_id': self.run_id,
            'scenario': self.scenario_name,
            'seed': self.seed,
            'step_index': self.step_index,
            'total_steps': self.total_steps,
            'seq': self.seq,
            'state': self.state,
            'manifest': self.manifest,
            'clock': self.clock.checkpoint(),
            'panels': {pid: p.checkpoint() for pid, p in self.panels.items()},
            'battery': self.battery.checkpoint(),
            'robot': self.robot.checkpoint(),
            'warehouse': self.warehouse.checkpoint(),
            'rng_state': repr(self.rng.getstate()),
        }

    @classmethod
    def from_checkpoint(cls, data):
        runner = cls(
            scenario=data['scenario'],
            seed=data['seed'],
            run_id=data['run_id'],
            overrides=data.get('manifest'),
        )
        runner.step_index = int(data['step_index'])
        runner.total_steps = int(data['total_steps'])
        runner.seq = int(data['seq'])
        runner.state = data['state']
        runner.clock = VirtualClock.from_checkpoint(data['clock'])
        runner.panels = {pid: PanelModel.from_checkpoint(pdata) for pid, pdata in data['panels'].items()}
        b = data['battery']
        runner.battery = BatteryModel(b['soc'], b['capacity_wh'], b['reserve_min_soc'])
        runner.battery.consumed_wh = float(b['consumed_wh'])
        return runner

    def result_summary(self):
        return {
            'run_id': self.run_id,
            'scenario': self.scenario_name,
            'seed': self.seed,
            'state': self.state,
            'step_index': self.step_index,
            'total_steps': self.total_steps,
            'virtual_time_utc': self.clock.now_iso(),
            'events_emitted': len(self.emitted_events),
            'network_dropped': self.network.dropped_count,
            'network_duplicated': self.network.duplicated_count,
            'battery_soc': self.battery.soc,
            'battery_consumed_wh': round(self.battery.consumed_wh, 4),
            'expected_outcome': self.manifest.get('expected_outcome'),
            'data_origin': 'simulated',
            'note': 'Synthetic uncalibrated experiment output; NOT physical hardware measurement.',
        }
