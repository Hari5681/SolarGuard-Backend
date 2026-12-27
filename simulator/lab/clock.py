"""Controllable deterministic virtual clock for reproducible simulation runs."""
import datetime as dt


class VirtualClock:
    """Deterministic simulation clock supporting step, pause/resume, speed, and checkpoints."""
    def __init__(self, start_utc='2026-12-27T06:00:00+00:00', step_seconds=10.0, speed=1.0):
        self.start_utc = start_utc
        self._current = dt.datetime.fromisoformat(start_utc.replace('Z', '+00:00')).astimezone(dt.timezone.utc)
        self.step_seconds = max(0.1, float(step_seconds))
        self.speed = max(0.1, float(speed))
        self.paused = False
        self.tick_count = 0

    def now(self):
        return self._current

    def now_iso(self):
        return self._current.isoformat(timespec='seconds')

    def uptime_ms(self):
        return int(self.tick_count * self.step_seconds * 1000)

    def advance(self, seconds=None):
        if self.paused:
            return self._current
        delta = self.step_seconds if seconds is None else max(0.0, float(seconds))
        self._current = self._current + dt.timedelta(seconds=delta)
        self.tick_count += 1
        return self._current

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def reset(self):
        self._current = dt.datetime.fromisoformat(self.start_utc.replace('Z', '+00:00')).astimezone(dt.timezone.utc)
        self.paused = False
        self.tick_count = 0

    def checkpoint(self):
        return {
            'start_utc': self.start_utc,
            'current_utc': self.now_iso(),
            'step_seconds': self.step_seconds,
            'speed': self.speed,
            'paused': self.paused,
            'tick_count': self.tick_count,
        }

    @classmethod
    def from_checkpoint(cls, data):
        clock = cls(data['start_utc'], data['step_seconds'], data['speed'])
        clock._current = dt.datetime.fromisoformat(data['current_utc'].replace('Z', '+00:00')).astimezone(dt.timezone.utc)
        clock.paused = bool(data.get('paused', False))
        clock.tick_count = int(data.get('tick_count', 0))
        return clock
