"""Stage C closed-loop Simulation Laboratory Runner.

Key guarantees:
- Independent RNG streams (`rng_sensor`, `rng_network`) so policy actions never
  alter environmental/sensor noise for paired benchmark comparisons.
- Complete mission lifecycle: telemetry -> anomaly -> camera fixture -> policy ->
  job.ack -> cleaning -> return -> docking -> post-clean recovery verification.
- Strict hidden ground-truth isolation: policies receive `PolicyObservation` only;
  public API projections omit `ground_truth_log` and checkpoint internals.
- Exact deterministic checkpoint/restore including RNG states, mission, policy,
  network counters, and event history.
"""
import ast
import random
import uuid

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
from simulator.lab.policies import PolicyObservation, build_policy
from simulator.lab.scenarios import get_scenario


class SimulationRunner:
    """Runs one isolated, seeded virtual SolarGuard scenario with optional closed-loop policy."""
    def __init__(self, scenario='healthy', seed=42, run_id=None, speed=1.0, step_seconds=10.0,
                 overrides=None, policy=None, policy_name='no_clean'):
        self.scenario_name = scenario
        self.seed = int(seed)
        self._base_run_id = run_id or ('SIM-LAB-' + uuid.uuid4().hex[:12])
        self._revision = 0
        self.run_id = self._base_run_id
        self.manifest = get_scenario(scenario)
        if overrides:
            self.manifest.update(overrides)
        self.total_steps = int(self.manifest.get('total_steps', 12))
        self.policy_name = policy.name if policy is not None else policy_name
        self.policy = policy if policy is not None else build_policy(self.policy_name)

        # Independent deterministic random streams for fair cross-policy comparison
        self.rng_sensor = random.Random(self.seed + 1009)
        self.rng_network = random.Random(self.seed + 2017)
        self.clock = VirtualClock(step_seconds=step_seconds, speed=speed)
        self.step_index = 0
        self.seq = 0
        self.state = 'created'

        self.env = EnvironmentModel(**self.manifest.get('env', {}))
        p_cfg = self.manifest.get('panels', {})
        self.panels = {pid: PanelModel(pid, **p_cfg.get(pid, {})) for pid in PANEL_IDS}
        self.sensor = SensorModel(**self.manifest.get('sensor', {}))
        self.camera = CameraFixtureModel(**self.manifest.get('camera', {}))
        self.robot = RobotModel(**self.manifest.get('robot', {}))
        self.battery = BatteryModel(**self.manifest.get('battery', {}))
        self.warehouse = WarehouseModel(**self.manifest.get('warehouse', {}))
        self.network = NetworkModel(**self.manifest.get('network', {}))

        # Mission & policy tracking state (no hidden ground truth!)
        self.mission = None
        self.attempts_by_panel = {p: 0 for p in PANEL_IDS}
        self.cooldown_until_by_panel = {p: -1 for p in PANEL_IDS}
        self.escalated_panels = set()
        self.metrics = {
            'inspection_count': 0,
            'cleaning_count': 0,
            'mission_successes': 0,
            'failed_docking': 0,
            'maintenance_escalations': 0,
            'abstentions': 0,
            'blocked_safety': 0,
            'false_dispatches': 0,
            'decision_latencies': [],
            'first_cleanable_step': None,
            'first_clean_decision_step': None,
            # D0.4: per-panel & per-episode cleanable opportunity tracking
            'cleanable_panels_seen': [],
            'cleaned_cleanable_panels': [],
            'cleanable_episodes': 0,
            'cleanable_episodes_cleaned': 0,
            '_prev_cleanable': {p: False for p in PANEL_IDS},
            '_episode_cleaned': {p: False for p in PANEL_IDS},
        }

        self.emitted_events = []
        self.ground_truth_log = []
        self.decision_log = []  # (step, panel_id, action, reason) for post-hoc evaluator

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

    def _deliver(self, ev, sink):
        delivered = []
        actions = self.network.transmit(self.rng_network, ev['message_type'])
        for _ in actions:
            delivered.append(ev)
            self.emitted_events.append(ev)
            if sink is not None:
                sink(ev)
        return delivered

    def _advance_mission(self, delivered_obs, step_truth, sink):
        """Advance active mission, rechecking safety interlocks at EVERY stage (D0.2)."""
        m = self.mission
        if not m:
            return []
        out = []
        stage = m['stage']
        pid = m['panel_id']
        job_id = m['job_id']

    # D0.2/E0.2: Recheck hardware/safety interlocks, target validity, expiry & comm loss at EVERY stage
        if pid not in PANEL_IDS:
            self.metrics['blocked_safety'] += 1
            self.metrics['maintenance_escalations'] += 1
            self.robot.state = 'stopped_safe'
            self.robot.target_panel = None
            out.extend(self._deliver(self._envelope(
                'job.result', 'SG-ROBOT', 'SG-P01', job_id=job_id,
                status='failed', cleaning_outcome='aborted_invalid_panel', dock_outcome='unknown',
                reason_codes=['INVALID_PANEL_ID'],
            ), sink))
            self.mission = None
            return out

        if self.step_index > m.get('expires_step', self.step_index + 1):
            self.metrics['maintenance_escalations'] += 1
            self.escalated_panels.add(pid)
            self.robot.state = 'docked'
            self.robot.target_panel = None
            out.extend(self._deliver(self._envelope(
                'job.result', 'SG-ROBOT', pid, job_id=job_id,
                status='cancelled', cleaning_outcome='expired', dock_outcome='unknown',
                reason_codes=['COMMAND_EXPIRED'],
            ), sink))
            self.mission = None
            return out

        if pid not in delivered_obs:
            m['comm_loss_ticks'] = m.get('comm_loss_ticks', 0) + 1
            if m['comm_loss_ticks'] >= 2 or stage == 'verifying':
                self.metrics['maintenance_escalations'] += 1
                self.escalated_panels.add(pid)
                self.robot.state = 'stopped_safe'
                self.robot.target_panel = None
                out.extend(self._deliver(self._envelope(
                    'job.result', 'SG-ROBOT', pid, job_id=job_id,
                    status='failed', cleaning_outcome='aborted_comm_loss', dock_outcome='unknown',
                    reason_codes=['COMMUNICATION_LOST'],
                ), sink))
                self.mission = None
                return out
        else:
            m['comm_loss_ticks'] = 0

        safety_ok = self.robot.can_move(self.battery) and (not self.warehouse.charge_allowed)
        if stage in ('cleaning', 'returning') and not safety_ok:
            self.metrics['blocked_safety'] += 1
            self.metrics['maintenance_escalations'] += 1
            self.escalated_panels.add(pid)
            self.robot.state = 'stopped_safe'
            self.robot.target_panel = None
            out.extend(self._deliver(self._envelope(
                'job.result', 'SG-ROBOT', pid, job_id=job_id,
                status='failed', cleaning_outcome='aborted_safety', dock_outcome='unknown',
                reason_codes=['SAFETY_INTERLOCK_TRIPPED'],
            ), sink))
            self.mission = None
            return out

        if stage == 'requested':
            if not safety_ok:
                self.metrics['blocked_safety'] += 1
                out.extend(self._deliver(self._envelope(
                    'job.ack', 'SG-ROBOT', pid, job_id=job_id, status='rejected', interlock_status='BLOCKED'
                ), sink))
                self.mission = None
                self.robot.state = 'docked'
                return out
            ack = self._envelope('job.ack', 'SG-ROBOT', pid, job_id=job_id, status='accepted', interlock_status='SIM_CLEAR')
            sent = self._deliver(ack, sink)
            if not sent:
                # Dropped ACK -> safely escalate without moving!
                self.metrics['maintenance_escalations'] += 1
                self.escalated_panels.add(pid)
                self.mission = None
                self.robot.state = 'docked'
                return out
            out.extend(sent)
            m['stage'] = 'cleaning'
            self.robot.state = 'cleaning'
            self.robot.target_panel = pid
            self.robot.missions_attempted += 1
            self.warehouse.contact_confirmed = False
            self.warehouse.motion_disabled = False

        elif stage == 'cleaning':
            if step_truth['panels'][pid]['cleanable']:
                if pid not in self.metrics['cleaned_cleanable_panels']:
                    self.metrics['cleaned_cleanable_panels'].append(pid)
                if not self.metrics['_episode_cleaned'][pid]:
                    self.metrics['_episode_cleaned'][pid] = True
                    self.metrics['cleanable_episodes_cleaned'] += 1
            else:
                self.metrics['false_dispatches'] += 1
            self.metrics['cleaning_count'] += 1
            self.attempts_by_panel[pid] += 1
            self.battery.consume_wh(self.robot.energy_per_mission_wh * 0.6)
            obs_p = delivered_obs.get(pid)
            m['before_ratio'] = obs_p.get('relative_performance') if obs_p else None
            # Apply physical cleaning (only reduces removable soiling; non-cleanable faults persist!)
            target_model = self.panels[pid]
            if self.robot.wrong_panel:
                other = 'SG-P01' if pid != 'SG-P01' else 'SG-P02'
                target_model = self.panels[other]
            target_model.apply_cleaning(effectiveness=0.90)
            m['stage'] = 'returning'
            self.robot.state = 'returning'

        elif stage == 'returning':
            self.battery.consume_wh(self.robot.energy_per_mission_wh * 0.4)
            docked_ok = self.warehouse.dock_robot()
            self.robot.state = 'docked'
            self.robot.target_panel = None
            if not docked_ok:
                self.metrics['failed_docking'] += 1
                self.metrics['maintenance_escalations'] += 1
                self.escalated_panels.add(pid)
                out.extend(self._deliver(self._envelope(
                    'job.result', 'SG-ROBOT', pid, job_id=job_id,
                    status='failed', cleaning_outcome='completed', dock_outcome='failed'
                ), sink))
                self.mission = None
                return out
            out.extend(self._deliver(self._envelope(
                'job.result', 'SG-ROBOT', pid, job_id=job_id,
                status='completed', cleaning_outcome='completed', dock_outcome='confirmed'
            ), sink))
            m['stage'] = 'verifying'

        elif stage == 'verifying':
            obs_p = delivered_obs.get(pid)
            if obs_p is None:
                # D0.2/D0.3: Communication loss during verification -> safe escalation
                self.metrics['maintenance_escalations'] += 1
                self.escalated_panels.add(pid)
                self.mission = None
                return out
            after_ratio = obs_p.get('relative_performance')
            before_ratio = m.get('before_ratio')
            recovered = (
                before_ratio is not None and after_ratio is not None
                and (after_ratio - before_ratio) >= 0.15
                and after_ratio >= 0.85
            )
            if recovered:
                self.metrics['mission_successes'] += 1
                self.robot.missions_completed += 1
                self.cooldown_until_by_panel[pid] = self.step_index + 4
            else:
                self.metrics['maintenance_escalations'] += 1
                self.escalated_panels.add(pid)
            self.mission = None

        return out

    def step(self, sink=None):
        """Advance one virtual tick through telemetry -> mission/policy -> observation emission."""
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
        delivered = []
        # D0.3: Separate generated observations from network-delivered observations!
        delivered_obs = {}
        step_truth = {'step': self.step_index, 'virtual_time_utc': self.clock.now_iso(), 'env': env_sample, 'panels': {}}

        for pid in PANEL_IDS:
            phys = self.panels[pid].step(light, self.clock.step_seconds)
            truth = self.panels[pid].hidden_ground_truth()
            step_truth['panels'][pid] = truth
            is_cleanable = bool(truth['cleanable'])
            prev_cleanable = bool(self.metrics['_prev_cleanable'].get(pid, False))
            if is_cleanable:
                if self.metrics['first_cleanable_step'] is None:
                    self.metrics['first_cleanable_step'] = self.step_index
                if pid not in self.metrics['cleanable_panels_seen']:
                    self.metrics['cleanable_panels_seen'].append(pid)
                if not prev_cleanable:
                    self.metrics['cleanable_episodes'] += 1
                    self.metrics['_episode_cleaned'][pid] = False
            self.metrics['_prev_cleanable'][pid] = is_cleanable

            obs = self.sensor.measure(self.rng_sensor, pid, phys, self.step_index, temp_c)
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
            sent = self._deliver(ev, sink)
            delivered.extend(sent)
            # Only packets actually delivered by NetworkModel are visible to policies!
            if sent:
                delivered_obs[pid] = sent[0]

        # Common-cause check computed strictly from DELIVERED public telemetry observations
        valid_ratios = [
            delivered_obs[p]['relative_performance']
            for p in PANEL_IDS
            if p in delivered_obs and delivered_obs[p]['quality'] == 'valid'
            and delivered_obs[p]['relative_performance'] is not None
        ]
        common_cause = (len(valid_ratios) == len(PANEL_IDS) and all(r < 0.80 for r in valid_ratios))

        # Advance active mission if any; otherwise ask policy using restricted PolicyObservation
        if self.mission is not None:
            delivered.extend(self._advance_mission(delivered_obs, step_truth, sink))
        else:
            cam_events = []

            def _camera_fn(pid):
                cam = self.camera.observe(pid, step_truth['panels'][pid], self.seq + 1, self.run_id)
                cam_ev = self._envelope(
                    'vision.inspect.result', 'SG-VISION', pid,
                    quality=cam['quality'],
                    reason_codes=cam['reason_codes'],
                    event_id=f'{self.run_id}-EVT-{self.step_index}-{pid}',
                    roi_id=cam['roi_id'],
                    identity_confirmed=cam['identity_confirmed'],
                    evidence_id=cam['evidence_id'],
                    model_version=cam['model_version'],
                    score=cam['score'],
                    **{'class': cam['class']},
                )
                # E0.1: Deliver vision packet through NetworkModel BEFORE policy sees it!
                sent_cam = self._deliver(cam_ev, sink)
                if not sent_cam:
                    return {
                        'class': 'unknown',
                        'quality': 'unknown',
                        'roi_id': None,
                        'identity_confirmed': False,
                        'reason_codes': ['VISION_PACKET_DROPPED'],
                    }
                return sent_cam[0]

            pol_obs = PolicyObservation(
                step=self.step_index,
                telemetry=delivered_obs,
                common_cause_drop=common_cause,
                battery_soc=self.battery.soc,
                robot_docked=(self.robot.state == 'docked' and self.warehouse.contact_confirmed),
                mission_active=False,
                camera_fn=_camera_fn,
                attempts_by_panel=dict(self.attempts_by_panel),
                cooldown_until_by_panel=dict(self.cooldown_until_by_panel),
                escalated_panels=tuple(sorted(self.escalated_panels)),
            )
            dec = self.policy.decide(pol_obs)
            self.metrics['inspection_count'] += int(dec.get('inspections', 0))
            if dec.get('abstained'):
                self.metrics['abstentions'] += 1
            target = dec.get('target_panel')
            self.decision_log.append({'step': self.step_index, 'target_panel': target, 'reason': dec.get('reason')})
            if target in PANEL_IDS:
                if self.metrics['first_clean_decision_step'] is None:
                    self.metrics['first_clean_decision_step'] = self.step_index
                    if self.metrics['first_cleanable_step'] is not None:
                        self.metrics['decision_latencies'].append(self.step_index - self.metrics['first_cleanable_step'])
                job_id = f'{self.run_id}-JOB-{self.step_index}'
                fid = f'{self.run_id}-FAULT-{self.step_index}-{target}'
                delivered.extend(self._deliver(self._envelope(
                    'panel.anomaly', 'SG-PANEL', target,
                    fault_id=fid, event_id=fid, fault_code='PERFORMANCE_ANOMALY', severity='warning'
                ), sink))
                self.mission = {
                    'job_id': job_id,
                    'panel_id': target,
                    'stage': 'requested',
                    'before_ratio': None,
                    'expires_step': self.step_index + 8,
                    'comm_loss_ticks': 0,
                }

        delivered.extend(self._deliver(self._envelope(
            'robot.status', 'SG-ROBOT',
            state=self.robot.state, target_panel=self.robot.target_panel,
            position_valid=self.robot.position_valid, battery_soc=self.battery.soc,
            obstacle=self.robot.obstacle, stop_active=self.robot.stop_active, safety_state='SIMULATION_ONLY',
        ), sink))
        delivered.extend(self._deliver(self._envelope(
            'dock.status', 'SG-DOCK',
            contact_confirmed=self.warehouse.contact_confirmed, motion_disabled=self.warehouse.motion_disabled,
            charge_allowed=self.warehouse.charge_allowed, charger_status='SIMULATED_DISABLED',
        ), sink))

        self.ground_truth_log.append(step_truth)
        self.step_index += 1
        self.clock.advance()
        if self.step_index >= self.total_steps:
            self.state = 'completed'
        return delivered

    def run_all(self, sink=None):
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
        """Reset into a NEW run revision so previous event identities are never reused."""
        self._revision += 1
        self.run_id = f'{self._base_run_id}-r{self._revision}'
        self.rng_sensor = random.Random(self.seed + 1009)
        self.rng_network = random.Random(self.seed + 2017)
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
        self.policy = build_policy(self.policy_name)
        self.mission = None
        self.attempts_by_panel = {p: 0 for p in PANEL_IDS}
        self.cooldown_until_by_panel = {p: -1 for p in PANEL_IDS}
        self.escalated_panels = set()
        self.metrics = {
            'inspection_count': 0, 'cleaning_count': 0, 'mission_successes': 0,
            'failed_docking': 0, 'maintenance_escalations': 0, 'abstentions': 0,
            'blocked_safety': 0, 'false_dispatches': 0, 'decision_latencies': [],
            'first_cleanable_step': None, 'first_clean_decision_step': None,
            'cleanable_panels_seen': [], 'cleaned_cleanable_panels': [],
            'cleanable_episodes': 0, 'cleanable_episodes_cleaned': 0,
            '_prev_cleanable': {p: False for p in PANEL_IDS},
            '_episode_cleaned': {p: False for p in PANEL_IDS},
        }
        self.emitted_events = []
        self.ground_truth_log = []
        self.decision_log = []

    def total_generated_wh(self):
        return round(sum(p.energy_wh for p in self.panels.values()), 6)

    def checkpoint(self):
        return {
            'run_id': self.run_id,
            'base_run_id': self._base_run_id,
            'revision': self._revision,
            'scenario': self.scenario_name,
            'seed': self.seed,
            'policy_name': self.policy_name,
            'policy_state': self.policy.checkpoint(),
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
            'network': self.network.checkpoint(),
            'mission': dict(self.mission) if self.mission else None,
            'attempts_by_panel': dict(self.attempts_by_panel),
            'cooldown_until_by_panel': dict(self.cooldown_until_by_panel),
            'escalated_panels': sorted(self.escalated_panels),
            'metrics': dict(self.metrics),
            'emitted_events': list(self.emitted_events),
            'decision_log': list(self.decision_log),
            'ground_truth_log': list(self.ground_truth_log),
            'rng_sensor_state': repr(self.rng_sensor.getstate()),
            'rng_network_state': repr(self.rng_network.getstate()),
        }

    @classmethod
    def from_checkpoint(cls, data):
        runner = cls(
            scenario=data['scenario'],
            seed=data['seed'],
            run_id=data['run_id'],
            overrides=data.get('manifest'),
            policy_name=data.get('policy_name', 'no_clean'),
        )
        runner._base_run_id = data.get('base_run_id', data['run_id'])
        runner._revision = int(data.get('revision', 0))
        runner.step_index = int(data['step_index'])
        runner.total_steps = int(data['total_steps'])
        runner.seq = int(data['seq'])
        runner.state = data['state']
        runner.clock = VirtualClock.from_checkpoint(data['clock'])
        runner.panels = {pid: PanelModel.from_checkpoint(pdata) for pid, pdata in data['panels'].items()}
        b = data['battery']
        runner.battery = BatteryModel(b['soc'], b['capacity_wh'], b['reserve_min_soc'])
        runner.battery.consumed_wh = float(b['consumed_wh'])
        runner.robot = RobotModel.from_checkpoint(data['robot'])
        runner.warehouse = WarehouseModel.from_checkpoint(data['warehouse'])
        runner.network = NetworkModel.from_checkpoint(data['network'])
        runner.policy.restore(data.get('policy_state', {}))
        runner.mission = dict(data['mission']) if data.get('mission') else None
        runner.attempts_by_panel = dict(data.get('attempts_by_panel', {p: 0 for p in PANEL_IDS}))
        runner.cooldown_until_by_panel = dict(data.get('cooldown_until_by_panel', {p: -1 for p in PANEL_IDS}))
        runner.escalated_panels = set(data.get('escalated_panels', []))
        runner.metrics = dict(data.get('metrics', runner.metrics))
        runner.emitted_events = list(data.get('emitted_events', []))
        runner.decision_log = list(data.get('decision_log', []))
        runner.ground_truth_log = list(data.get('ground_truth_log', []))
        if 'rng_sensor_state' in data:
            runner.rng_sensor.setstate(ast.literal_eval(data['rng_sensor_state']))
        if 'rng_network_state' in data:
            runner.rng_network.setstate(ast.literal_eval(data['rng_network_state']))
        return runner

    def result_summary(self):
        lat = self.metrics['decision_latencies']
        ep_total = self.metrics['cleanable_episodes']
        ep_cleaned = self.metrics['cleanable_episodes_cleaned']
        panels_seen = len(self.metrics['cleanable_panels_seen'])
        panels_cleaned = len(self.metrics['cleaned_cleanable_panels'])
        missed_episodes = max(0, ep_total - ep_cleaned)
        missed_panels = max(0, panels_seen - panels_cleaned)
        return {
            'run_id': self.run_id,
            'scenario': self.scenario_name,
            'policy': self.policy_name,
            'seed': self.seed,
            'state': self.state,
            'step_index': self.step_index,
            'total_steps': self.total_steps,
            'virtual_time_utc': self.clock.now_iso(),
            'events_emitted': len(self.emitted_events),
            'total_generated_wh': self.total_generated_wh(),
            'robot_energy_wh': round(self.battery.consumed_wh, 4),
            'battery_soc': self.battery.soc,
            'network_dropped': self.network.dropped_count,
            'network_duplicated': self.network.duplicated_count,
            'inspection_count': self.metrics['inspection_count'],
            'cleaning_count': self.metrics['cleaning_count'],
            'false_dispatches': self.metrics['false_dispatches'],
            'cleanable_episodes': ep_total,
            'cleanable_panels': panels_seen,
            'missed_cleanable_episodes': missed_episodes,
            'missed_cleanable_panels': missed_panels,
            'missed_cleanable_events': missed_episodes,
            'abstentions': self.metrics['abstentions'],
            'blocked_safety': self.metrics['blocked_safety'],
            'mission_successes': self.metrics['mission_successes'],
            'failed_docking': self.metrics['failed_docking'],
            'maintenance_escalations': self.metrics['maintenance_escalations'],
            'avg_decision_latency_ticks': round(sum(lat) / len(lat), 2) if lat else None,
            'data_origin': 'simulated',
            'note': 'Synthetic uncalibrated experiment output; NOT physical hardware measurement.',
        }
