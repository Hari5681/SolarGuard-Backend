"""Reproducible 8-stage closed-loop demonstration controller (v0.8.4).

Drives the EXACT canonical v0.1 `backend.workflow.Workflow` state machine through:
1. Healthy panels (P01, P02, P03 operating normally, robot docked)
2. Gradual dust accumulation on target panel (PR drops steadily)
3. Electrical anomaly (`panel.anomaly` severity=warning, fault_id=event_id)
4. Simulated camera verification (`vision.inspect.result` class=visible_soiling fixture)
   -> `backend/workflow.py` creates a genuine `sim_jobs` row with paired `before_json`!
5. Cleaning request acknowledgement (`job.ack` matching `job_id`)
6. Robot mission (`cleaning` -> `returning` with battery draw & dock release)
7. Warehouse return & docking (`dock.status` contact_confirmed=True + `job.result`)
8. Performance verification (3 post-clean `panel.telemetry` samples tagged with `job_id`
   + post-clean `vision.inspect.result` class=apparently_clean)
   -> `backend/workflow.py` persists `after_json` and transitions `sim_jobs.state = 'verified'`!

Guarantees:
- Zero physical motor or charging actuation (`charge_allowed=False`).
- Strictly `data_origin='simulated'`, single `SIM-DEMO-*` run_id per cycle.
- Paired `before_json` and `after_json` recorded under the exact same simulation run.
"""
from __future__ import annotations

import datetime as dt
import random
import threading
import time
import uuid

from backend.engines.quality import PANELS
from simulator.lab.scenarios import SCENARIO_MANIFESTS

DEMO_SEQUENCE_STEPS = 19
CONFIG_REV = 'SIM-LAYOUT-1'


class AutoDemoController:
    """Thread-safe controller executing reproducible closed-loop cleaning demonstrations."""

    def __init__(self):
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused = False
        self._thread: threading.Thread | None = None
        self._store = None
        self._interval_s = 1.5
        self._loop = True
        self._seed = 42
        self._scenario = 'long_gradual_dust'
        self._policy = 'evidence_gated'
        self._cycle = 0
        self._ticks_emitted = 0
        self._events_emitted = 0
        self._last_error: str | None = None
        self._last_tick_utc: str | None = None
        self._last_clock: dt.datetime | None = None
        self._run_id: str | None = None
        self._seq = 0
        self._step = 0
        self._target = 'SG-P02'
        self._fault_id: str | None = None
        self._job_id: str | None = None
        self._stage_label = 'idle'
        self._rng = random.Random(42)
        self._energy_wh = {p: 0.0 for p in PANELS}
        self._battery_soc = 88.0

    def _stamp_live_utc(self) -> str:
        now_dt = dt.datetime.now(dt.timezone.utc)
        if self._last_clock is not None and now_dt <= self._last_clock:
            now_dt = self._last_clock + dt.timedelta(milliseconds=2)
        self._last_clock = now_dt
        return now_dt.isoformat()

    def _init_cycle(self):
        self._cycle += 1
        self._run_id = f'SIM-DEMO-{uuid.uuid4().hex[:10]}'
        self._seq = 0
        self._step = 0
        self._target = 'SG-P02' if (self._cycle % 2 == 1 or self._scenario != 'long_mixed_soiling_and_shade') else 'SG-P03'
        self._fault_id = f'{self._run_id}-FAULT-{self._cycle}'
        self._job_id = None
        self._stage_label = 'healthy'
        self._rng = random.Random(self._seed + self._cycle * 31)
        self._energy_wh = {p: 0.0 for p in PANELS}
        self._battery_soc = 88.0

    def _env(self, kind: str, node_id: str, ts_iso: str, panel_id: str | None = None, **payload) -> dict:
        self._seq += 1
        ev = {
            'schema_version': '0.1',
            'message_type': kind,
            'node_id': node_id,
            'boot_id': f'{self._run_id}-{node_id}',
            'seq': self._seq,
            'source_time_utc': ts_iso,
            'time_quality': 'synced',
            'source_uptime_ms': int(self._seq * 1500),
            'quality': payload.pop('quality', 'valid'),
            'reason_codes': payload.pop('reason_codes', []),
            'data_origin': 'simulated',
            'sim_run_id': self._run_id,
            'config_rev': CONFIG_REV,
        }
        if panel_id is not None:
            ev['panel_id'] = panel_id
        ev.update(payload)
        return ev

    def _emit_panels(self, store, ts_iso: str, target_pr: float, job_id: str | None = None) -> int:
        light = 0.88
        expected_w = 10.0 * light
        count = 0
        for pid in PANELS:
            noise = self._rng.uniform(-0.006, 0.006)
            pr = max(0.35, min(1.02, (target_pr if pid == self._target else 0.99) + noise))
            power_w = round(expected_w * pr, 3)
            voltage_v = round(4.96 + self._rng.uniform(-0.02, 0.02), 3)
            current_a = round(power_w / voltage_v, 4)
            power_w = round(voltage_v * current_a, 3)
            self._energy_wh[pid] = round(self._energy_wh[pid] + power_w * (10.0 / 3600.0), 4)
            temp_c = round(35.2 + self._rng.uniform(-0.2, 0.2), 2)
            payload = dict(
                voltage_v=voltage_v,
                current_a=current_a,
                power_w=power_w,
                energy_wh=self._energy_wh[pid],
                panel_temp_c=temp_c,
                expected_power_w=round(expected_w, 3),
                relative_performance=round(power_w / expected_w, 4),
                reference_light_value=light,
                reference_light_unit='relative_uncalibrated',
                calibration_id='SIM-NOT-CALIBRATED',
                load_id='SIM-LOAD',
                shadow_state='clear',
            )
            if job_id is not None and pid == self._target:
                payload['job_id'] = job_id
            store.ingest_simulated_virtual(self._env('panel.telemetry', 'SG-PANEL', ts_iso, pid, **payload))
            count += 1
        return count

    def _emit_robot_dock(self, store, ts_iso: str, *, robot_state='docked', target_panel=None, docked=True) -> int:
        store.ingest_simulated_virtual(self._env(
            'robot.status', 'SG-ROBOT', ts_iso,
            state=robot_state,
            target_panel=target_panel,
            battery_soc=round(self._battery_soc, 1),
            position_valid=True,
            obstacle=False,
            stop_active=False,
            safety_state='SIMULATION_ONLY',
        ))
        store.ingest_simulated_virtual(self._env(
            'dock.status', 'SG-DOCK', ts_iso,
            contact_confirmed=docked,
            motion_disabled=docked,
            charge_allowed=False,
            charger_status='SIMULATED_DISABLED',
        ))
        return 2

    def _step_once(self) -> int:
        with self._lock:
            if self._store is None or self._paused:
                return 0
            if self._run_id is None or self._step >= DEMO_SEQUENCE_STEPS:
                if not self._loop and self._run_id is not None:
                    return 0
                self._init_cycle()

            store = self._store
            ts_iso = self._stamp_live_utc()
            s = self._step
            emitted = 0

            # Dust/recovery profile across the 19-tick cycle
            if s <= 2:
                self._stage_label = 'healthy'
                emitted += self._emit_panels(store, ts_iso, 0.99)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
            elif s <= 7:
                self._stage_label = 'dust_accumulation'
                pr_curve = {3: 0.92, 4: 0.85, 5: 0.77, 6: 0.71, 7: 0.66}[s]
                emitted += self._emit_panels(store, ts_iso, pr_curve)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
            elif s == 8:
                # Emit anomaly AFTER 3 valid low-PR samples exist for Workflow.dispatch()
                self._stage_label = 'electrical_anomaly'
                emitted += self._emit_panels(store, ts_iso, 0.64)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
                store.ingest_simulated_virtual(self._env(
                    'panel.anomaly', 'SG-PANEL', ts_iso, self._target,
                    fault_id=self._fault_id,
                    event_id=self._fault_id,
                    fault_code='PERFORMANCE_ANOMALY',
                    severity='warning',
                    reason_codes=['SIMULATED_DUST', 'PERSISTENT_LOW_PR'],
                ))
                emitted += 1
            elif s == 9:
                # Camera fixture triggers backend Workflow.dispatch() -> creates real sim_jobs row!
                self._stage_label = 'camera_verification'
                emitted += self._emit_panels(store, ts_iso, 0.63)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
                store.ingest_simulated_virtual(self._env(
                    'vision.inspect.result', 'SG-VISION', ts_iso, self._target,
                    event_id=self._fault_id,
                    roi_id=f'{self._target}-ROI',
                    identity_confirmed=True,
                    evidence_id=f'SIM-FIX-{self._run_id}-{self._target}',
                    model_version='SIM-FIXTURE-NO-MODEL',
                    score=0.92,
                    **{'class': 'visible_soiling'},
                ))
                emitted += 1
                jobs = store.simulation(run_id=self._run_id).get('jobs', [])
                matched = next((j for j in jobs if j.get('fault_id') == self._fault_id), None)
                if matched:
                    self._job_id = matched['job_id']
            elif s == 10:
                self._stage_label = 'cleaning_request_ack'
                emitted += self._emit_panels(store, ts_iso, 0.63)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
                if self._job_id:
                    store.ingest_simulated_virtual(self._env(
                        'job.ack', 'SG-ROBOT', ts_iso, self._target,
                        job_id=self._job_id,
                        status='accepted',
                        interlock_status='SIM_CLEAR',
                    ))
                    emitted += 1
            elif s == 11:
                self._stage_label = 'robot_cleaning'
                self._battery_soc = max(45.0, self._battery_soc - 4.0)
                emitted += self._emit_panels(store, ts_iso, 0.72)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='cleaning', target_panel=self._target, docked=False)
                # Also tag job_id on cleaning robot.status for Workflow transition accepted -> running
                if self._job_id:
                    store.ingest_simulated_virtual(self._env(
                        'robot.status', 'SG-ROBOT', ts_iso,
                        job_id=self._job_id,
                        state='cleaning',
                        target_panel=self._target,
                        battery_soc=round(self._battery_soc, 1),
                        position_valid=True,
                        obstacle=False,
                        stop_active=False,
                        safety_state='SIMULATION_ONLY',
                    ))
                    emitted += 1
            elif s == 12:
                self._stage_label = 'robot_returning'
                self._battery_soc = max(45.0, self._battery_soc - 2.5)
                emitted += self._emit_panels(store, ts_iso, 0.96)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='returning', target_panel=self._target, docked=False)
                if self._job_id:
                    store.ingest_simulated_virtual(self._env(
                        'robot.status', 'SG-ROBOT', ts_iso,
                        job_id=self._job_id,
                        state='returning',
                        target_panel=self._target,
                        battery_soc=round(self._battery_soc, 1),
                        position_valid=True,
                        obstacle=False,
                        stop_active=False,
                        safety_state='SIMULATION_ONLY',
                    ))
                    emitted += 1
            elif s == 13:
                self._stage_label = 'warehouse_docking'
                emitted += self._emit_panels(store, ts_iso, 0.97)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
                if self._job_id:
                    store.ingest_simulated_virtual(self._env(
                        'job.result', 'SG-ROBOT', ts_iso, self._target,
                        job_id=self._job_id,
                        status='completed',
                        cleaning_outcome='completed',
                        dock_outcome='confirmed',
                    ))
                    emitted += 1
            elif s in (14, 15, 16):
                # 3 post-cleaning comparable telemetry samples strictly AFTER job updated_at
                self._stage_label = 'post_clean_verification'
                emitted += self._emit_panels(store, ts_iso, 0.97, job_id=self._job_id)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)
                if s == 16 and self._job_id:
                    # Emit post-clean vision fixture to finalize Workflow -> verified + paired after_json!
                    ts_post = self._stamp_live_utc()
                    store.ingest_simulated_virtual(self._env(
                        'vision.inspect.result', 'SG-VISION', ts_post, self._target,
                        job_id=self._job_id,
                        event_id=self._fault_id,
                        roi_id=f'{self._target}-ROI',
                        identity_confirmed=True,
                        evidence_id=f'SIM-POST-{self._run_id}-{self._target}',
                        model_version='SIM-FIXTURE-NO-MODEL',
                        score=0.95,
                        **{'class': 'apparently_clean'},
                    ))
                    emitted += 1
            else:
                self._stage_label = 'recovered_healthy'
                emitted += self._emit_panels(store, ts_iso, 0.98)
                emitted += self._emit_robot_dock(store, ts_iso, robot_state='docked', docked=True)

            self._step += 1
            self._ticks_emitted += 1
            self._events_emitted += emitted
            self._last_tick_utc = ts_iso
            self._last_error = None
            return emitted

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                if not self._paused:
                    self._step_once()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
            self._stop_event.wait(self._interval_s)

    def start(
        self,
        store,
        *,
        scenario: str = 'long_gradual_dust',
        policy: str = 'evidence_gated',
        seed: int = 42,
        interval_seconds: float = 1.5,
        loop: bool = True,
        prime_steps: int = 4,
    ) -> dict:
        if scenario not in SCENARIO_MANIFESTS:
            raise ValueError(f'Unknown scenario: {scenario}')
        interval = max(0.5, min(15.0, float(interval_seconds)))
        prime = max(0, min(DEMO_SEQUENCE_STEPS, int(prime_steps)))

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._paused = False
                return self.status()
            self._store = store
            self._scenario = scenario
            self._policy = policy
            self._seed = int(seed)
            self._interval_s = interval
            self._loop = bool(loop)
            self._paused = False
            self._cycle = 0
            self._ticks_emitted = 0
            self._events_emitted = 0
            self._last_error = None
            self._last_clock = None
            self._stop_event.clear()
            self._init_cycle()

        for idx in range(prime):
            self._step_once()
            if idx + 1 < prime:
                time.sleep(0.012)

        with self._lock:
            self._thread = threading.Thread(target=self._run_loop, name='solarguard-auto-demo', daemon=True)
            self._thread.start()
            return self.status()

    def pause(self) -> dict:
        with self._lock:
            self._paused = True
            return self.status()

    def resume(self) -> dict:
        with self._lock:
            self._paused = False
            return self.status()

    def stop(self) -> dict:
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._thread = None
            self._paused = False
            return self.status()

    def status(self) -> dict:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return {
                'running': running,
                'paused': self._paused,
                'stage': self._stage_label,
                'data_origin': 'simulated',
                'run_id': self._run_id,
                'job_id': self._job_id,
                'target_panel': self._target,
                'scenario': self._scenario,
                'policy': self._policy,
                'seed': self._seed,
                'interval_seconds': self._interval_s,
                'loop': self._loop,
                'cycle': self._cycle,
                'step_index': self._step,
                'total_steps': DEMO_SEQUENCE_STEPS,
                'ticks_emitted': self._ticks_emitted,
                'events_emitted': self._events_emitted,
                'last_tick_utc': self._last_tick_utc,
                'last_error': self._last_error,
                'hardware_actuation_enabled': False,
            }
