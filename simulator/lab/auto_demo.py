"""Continuous background demo simulator (v0.8.3).

Wraps the existing closed-loop `SimulationRunner` so one click starts seeded,
continuous `data_origin='simulated'` telemetry, fault anomalies, camera evidence
fixtures, robot missions, warehouse docking, and post-cleaning verification.

Guarantees:
- Never contaminates real `device` or `replay` records.
- Uses a single active `SIM-DEMO-<hex>` run_id per cycle so live dashboards stay coherent.
- Stamps live UTC timestamps monotonically so real-time charts advance cleanly.
- Never enables physical motor or charging actuation.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
import uuid

from simulator.lab.policies import POLICY_REGISTRY
from simulator.lab.runner import SimulationRunner
from simulator.lab.scenarios import SCENARIO_MANIFESTS


class AutoDemoController:
    """Thread-safe daemon controller advancing `SimulationRunner` on a fixed interval."""

    def __init__(self):
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._runner: SimulationRunner | None = None
        self._store = None
        self._interval_s = 2.0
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

    def _stamp_live_utc(self) -> str:
        now_dt = dt.datetime.now(dt.timezone.utc)
        if self._last_clock is not None and now_dt <= self._last_clock:
            now_dt = self._last_clock + dt.timedelta(milliseconds=1)
        self._last_clock = now_dt
        return now_dt.isoformat(timespec='seconds')

    def _new_runner(self) -> SimulationRunner:
        self._cycle += 1
        rid = f'SIM-DEMO-{uuid.uuid4().hex[:10]}'
        return SimulationRunner(
            scenario=self._scenario,
            seed=self._seed,
            run_id=rid,
            step_seconds=10.0,
            policy_name=self._policy,
        )

    def _step_once(self) -> int:
        with self._lock:
            if self._runner is None or self._store is None:
                return 0
            if self._runner.step_index >= self._runner.total_steps:
                if not self._loop:
                    return 0
                self._runner = self._new_runner()
            runner = self._runner
            store = self._store
            ts_iso = self._stamp_live_utc()

            def _sink(ev):
                patched = dict(ev)
                patched['source_time_utc'] = ts_iso
                store.ingest_simulated_virtual(patched)

            delivered = runner.step(sink=_sink)
            self._ticks_emitted += 1
            self._events_emitted += len(delivered)
            self._last_tick_utc = ts_iso
            self._last_error = None
            return len(delivered)

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                self._step_once()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
            # Check stop flag frequently for crisp shutdown
            self._stop_event.wait(self._interval_s)

    def start(
        self,
        store,
        *,
        scenario: str = 'long_gradual_dust',
        policy: str = 'evidence_gated',
        seed: int = 42,
        interval_seconds: float = 2.0,
        loop: bool = True,
        prime_steps: int = 3,
    ) -> dict:
        if scenario not in SCENARIO_MANIFESTS:
            raise ValueError(f'Unknown scenario: {scenario}')
        if policy not in POLICY_REGISTRY:
            raise ValueError(f'Unknown policy: {policy}')
        interval = max(0.5, min(15.0, float(interval_seconds)))
        prime = max(0, min(10, int(prime_steps)))

        with self._lock:
            already_running = self._thread is not None and self._thread.is_alive()
            if already_running:
                return self.status()
            self._store = store
            self._scenario = scenario
            self._policy = policy
            self._seed = int(seed)
            self._interval_s = interval
            self._loop = bool(loop)
            self._cycle = 0
            self._ticks_emitted = 0
            self._events_emitted = 0
            self._last_error = None
            self._last_clock = None
            self._stop_event.clear()
            self._runner = self._new_runner()

        # Prime initial ticks synchronously so charts render live data immediately on click
        for i in range(prime):
            self._step_once()
            if i + 1 < prime:
                time.sleep(0.01)

        with self._lock:
            self._thread = threading.Thread(target=self._run_loop, name='solarguard-auto-demo', daemon=True)
            self._thread.start()
            return self.status()

    def stop(self) -> dict:
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._thread = None
            return self.status()

    def status(self) -> dict:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            r = self._runner
            return {
                'running': running,
                'data_origin': 'simulated',
                'run_id': r.run_id if r else None,
                'scenario': self._scenario,
                'policy': self._policy,
                'seed': self._seed,
                'interval_seconds': self._interval_s,
                'loop': self._loop,
                'cycle': self._cycle,
                'step_index': r.step_index if r else 0,
                'total_steps': r.total_steps if r else 0,
                'ticks_emitted': self._ticks_emitted,
                'events_emitted': self._events_emitted,
                'last_tick_utc': self._last_tick_utc,
                'last_error': self._last_error,
                'hardware_actuation_enabled': False,
            }
