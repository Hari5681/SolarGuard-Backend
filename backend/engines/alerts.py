"""E14/E10 — Dynamic offline warehouse voice alerts & ESP32 notification protocol engine.

- Zero prerecorded MP3 files, zero paid cloud TTS APIs.
- Uses built-in Windows offline SAPI (`System.Speech.Synthesis.SpeechSynthesizer`) on a
  non-blocking priority background worker thread; passes speech text via env var (zero
  shell injection risk). Gracefully degrades to queue-only mode on headless Linux/CI.
- Simulated alerts are ALWAYS labeled `data_origin='simulated'` and carry
  `hardware_alarm_allowed=False` so they can never trigger real hardware alarms.
"""
import datetime as dt
import heapq
import os
import subprocess
import sys
import threading
import time
import uuid

ALERT_PROTOCOL_VERSION = '0.2'

PANEL_SPOKEN = {
    'SG-P01': 'one',
    'SG-P02': 'two',
    'SG-P03': 'three',
}

ALERT_CONDITIONS = {
    'normal': {
        'led_color': 'green', 'rgb': [0, 200, 120], 'led_pattern': 'solid',
        'buzzer_pattern': 'off', 'severity': 'info', 'priority': 0, 'ack_required': False,
        'cooldown_s': 60, 'template': 'All solar panels are operating normally.',
        'oled1': 'SOLARGUARD OK',
    },
    'cleaning_verified': {
        'led_color': 'green', 'rgb': [0, 200, 120], 'led_pattern': 'solid',
        'buzzer_pattern': 'short_beep', 'severity': 'info', 'priority': 1, 'ack_required': False,
        'cooldown_s': 30, 'template': 'Panel {spoken} performance has recovered.',
        'oled1': 'RECOVERED {short}',
    },
    'docking': {
        'led_color': 'blue', 'rgb': [26, 115, 232], 'led_pattern': 'solid',
        'buzzer_pattern': 'short_beep', 'severity': 'info', 'priority': 2, 'ack_required': False,
        'cooldown_s': 20, 'template': 'Robot has returned to the warehouse.',
        'oled1': 'ROBOT DOCKED',
    },
    'cleaning': {
        'led_color': 'blue', 'rgb': [26, 115, 232], 'led_pattern': 'solid',
        'buzzer_pattern': 'off', 'severity': 'info', 'priority': 2, 'ack_required': False,
        'cooldown_s': 30, 'template': 'Robot is cleaning panel {spoken}.',
        'oled1': 'CLEANING {short}',
    },
    'reduced_performance': {
        'led_color': 'yellow', 'rgb': [234, 179, 8], 'led_pattern': 'solid',
        'buzzer_pattern': 'short_beep', 'severity': 'warning', 'priority': 4, 'ack_required': True,
        'cooldown_s': 45, 'template': 'Panel {spoken} has reduced performance.',
        'oled1': 'LOW OUTPUT {short}',
    },
    'verified_soiling': {
        'led_color': 'yellow', 'rgb': [234, 179, 8], 'led_pattern': 'blink',
        'buzzer_pattern': 'short_beep', 'severity': 'warning', 'priority': 5, 'ack_required': True,
        'cooldown_s': 45, 'template': 'Dust detected on panel {spoken}. Cleaning requested.',
        'oled1': 'DUST {short}',
    },
    'device_offline': {
        'led_color': 'amber', 'rgb': [245, 158, 11], 'led_pattern': 'solid',
        'buzzer_pattern': 'warning_beep', 'severity': 'warning', 'priority': 6, 'ack_required': True,
        'cooldown_s': 45, 'template': 'Solar monitoring device disconnected.',
        'oled1': 'DEVICE OFFLINE',
    },
    'maintenance': {
        'led_color': 'red', 'rgb': [220, 38, 38], 'led_pattern': 'solid',
        'buzzer_pattern': 'alert', 'severity': 'warning', 'priority': 7, 'ack_required': True,
        'cooldown_s': 60, 'template': 'Manual maintenance is required.',
        'oled1': 'MAINT REQUIRED',
    },
    'critical_fault': {
        'led_color': 'red', 'rgb': [220, 38, 38], 'led_pattern': 'blink',
        'buzzer_pattern': 'emergency_alarm', 'severity': 'critical', 'priority': 10, 'ack_required': True,
        'cooldown_s': 15, 'template': 'Critical fault detected on panel {spoken}.',
        'oled1': 'CRITICAL {short}',
    },
}


def utc_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def _format_oled(text):
    return str(text or '')[:21]


def speak_offline_windows(text, volume=80, timeout_s=12.0):
    """Speak text offline via Windows System.Speech without shell string interpolation."""
    if sys.platform != 'win32':
        return {'ok': False, 'reason': 'TTS_PLATFORM_UNSUPPORTED'}
    env = dict(os.environ, SG_SPEECH_TEXT=str(text)[:240], SG_SPEECH_VOL=str(max(0, min(100, int(volume)))))
    script = (
        'Add-Type -AssemblyName System.Speech; '
        '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; '
        '$s.Volume = [int]$env:SG_SPEECH_VOL; '
        '$s.Speak($env:SG_SPEECH_TEXT); '
        '$s.Dispose()'
    )
    try:
        res = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            env=env, capture_output=True, text=True, timeout=timeout_s,
        )
        return {'ok': res.returncode == 0, 'backend': 'windows_sapi', 'returncode': res.returncode}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'ok': False, 'backend': 'windows_sapi', 'reason': type(exc).__name__}


def validate_esp32_warehouse_ack(payload):
    """Validate an ESP32 warehouse alert acknowledgement message."""
    if not isinstance(payload, dict):
        raise ValueError('Payload must be a JSON object')
    for field in ('alert_id', 'node_id', 'seq', 'boot_id'):
        if payload.get(field) is None or str(payload.get(field)).strip() == '':
            raise ValueError(f'Missing required field: {field}')
    if isinstance(payload['seq'], bool) or not isinstance(payload['seq'], int) or payload['seq'] < 0:
        raise ValueError('seq must be a non-negative integer')
    return {
        'alert_id': str(payload['alert_id']),
        'node_id': str(payload['node_id']),
        'boot_id': str(payload['boot_id']),
        'seq': payload['seq'],
        'acknowledged_at': utc_iso(),
    }


def build_warehouse_alert_payload(alert, robot_state=None, dock_state=None, heartbeat_status='unknown'):
    """Build ESP32-compatible warehouse LED/buzzer/OLED notification payload."""
    is_real = alert.get('data_origin') == 'device'
    return {
        'schema_version': ALERT_PROTOCOL_VERSION,
        'alert_id': alert['alert_id'],
        'condition': alert['condition'],
        'severity': alert['severity'],
        'priority': alert['priority'],
        'panel_id': alert.get('panel_id'),
        'data_origin': alert.get('data_origin', 'device'),
        'hardware_alarm_allowed': bool(is_real),
        'rgb_led': {
            'color': alert['led_color'],
            'rgb': alert['rgb'],
            'pattern': alert['led_pattern'],
        },
        'buzzer_pattern': alert['buzzer_pattern'] if is_real else 'off',
        'buzzer_preview': alert['buzzer_pattern'],
        'oled_line1': _format_oled(alert['oled_line1']),
        'oled_line2': _format_oled(alert['oled_line2']),
        'message': alert['message'],
        'robot_state': robot_state,
        'dock_state': dock_state,
        'ack_required': bool(alert['ack_required']),
        'acknowledged': bool(alert.get('acknowledged')),
        'heartbeat_status': heartbeat_status,
        'created_at': alert['created_at'],
    }


class AlertManager:
    """Thread-safe priority alert hub with deduplication, cooldowns, escalation & non-blocking TTS."""

    def __init__(self, speaker_fn=None, voice_enabled=True, volume=80, max_history=200, auto_start_worker=True):
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._speaker_fn = speaker_fn or speak_offline_windows
        self.voice_enabled = bool(voice_enabled)
        self.volume = max(0, min(100, int(volume)))
        self.max_history = max(20, int(max_history))
        self._history = []
        self._last_sent = {}  # (condition, panel_id, origin) -> monotonic_ts
        self._heap = []       # (-priority, seq, alert_id, text)
        self._seq = 0
        self._spoken_log = []
        self._stop = False
        self._worker = None
        if auto_start_worker:
            self._worker = threading.Thread(target=self._run_worker, name='sg-voice-worker', daemon=True)
            self._worker.start()

    def _run_worker(self):
        while True:
            with self._cv:
                while not self._heap and not self._stop:
                    self._cv.wait(timeout=0.5)
                if self._stop and not self._heap:
                    return
                _, _, alert_id, text = heapq.heappop(self._heap)
                enabled = self.voice_enabled
                vol = self.volume
            if enabled:
                res = self._speaker_fn(text, volume=vol)
                with self._lock:
                    self._spoken_log.append({
                        'alert_id': alert_id,
                        'text': text,
                        'volume': vol,
                        'result': res,
                        'spoken_at': utc_iso(),
                    })
                    self._spoken_log = self._spoken_log[-100:]

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._worker:
            self._worker.join(timeout=2.0)

    def configure_voice(self, enabled=None, volume=None):
        with self._lock:
            if enabled is not None:
                self.voice_enabled = bool(enabled)
            if volume is not None:
                self.volume = max(0, min(100, int(volume)))
            return self.voice_status()

    def voice_status(self):
        return {
            'voice_enabled': self.voice_enabled,
            'volume': self.volume,
            'tts_platform': 'windows_sapi' if sys.platform == 'win32' else 'headless_unavailable',
            'queue_depth': len(self._heap),
            'spoken_count': len(self._spoken_log),
            'recent_spoken': list(self._spoken_log[-5:]),
        }

    def emit(self, condition, panel_id=None, data_origin='device', detail='', force=False,
             sim_run_id=None, speak=True):
        if condition not in ALERT_CONDITIONS:
            raise ValueError(f'Unknown alert condition: {condition}')
        if data_origin not in ('device', 'simulated', 'replay'):
            raise ValueError('Invalid data_origin')
        spec = ALERT_CONDITIONS[condition]
        dedup_key = (condition, panel_id or 'ARRAY', data_origin)
        now_m = time.monotonic()

        with self._cv:
            last = self._last_sent.get(dedup_key)
            cooldown = float(spec['cooldown_s'])
            is_critical = spec['priority'] >= 10
            if not force and last is not None and (now_m - last) < cooldown and not (is_critical and (now_m - last) >= 5.0):
                return {'suppressed': True, 'reason': 'COOLDOWN_DUPLICATE', 'condition': condition, 'panel_id': panel_id}
            self._last_sent[dedup_key] = now_m

            spoken_name = PANEL_SPOKEN.get(panel_id, 'array')
            short = panel_id.replace('SG-', '') if panel_id else 'ALL'
            base_msg = spec['template'].format(spoken=spoken_name, short=short)
            if detail:
                base_msg = f'{base_msg} {str(detail).strip()}'
            spoken_msg = f'Simulation alert. {base_msg}' if data_origin == 'simulated' else base_msg
            oled2 = f'[SIM] {short}' if data_origin == 'simulated' else (detail[:21] if detail else spec['severity'].upper())

            alert = {
                'alert_id': 'ALT-' + uuid.uuid4().hex[:12],
                'condition': condition,
                'panel_id': panel_id,
                'data_origin': data_origin,
                'sim_run_id': sim_run_id,
                'hardware_alarm_allowed': data_origin == 'device',
                'led_color': spec['led_color'],
                'rgb': list(spec['rgb']),
                'led_pattern': spec['led_pattern'],
                'buzzer_pattern': spec['buzzer_pattern'],
                'severity': spec['severity'],
                'priority': spec['priority'],
                'ack_required': spec['ack_required'],
                'acknowledged': False,
                'ack_by': None,
                'ack_at': None,
                'oled_line1': _format_oled(spec['oled1'].format(short=short)),
                'oled_line2': _format_oled(oled2),
                'message': base_msg,
                'spoken_text': spoken_msg,
                'created_at': utc_iso(),
            }
            self._history.insert(0, alert)
            if len(self._history) > self.max_history:
                self._history = self._history[:self.max_history]

            if speak and self.voice_enabled:
                self._seq += 1
                heapq.heappush(self._heap, (-spec['priority'], self._seq, alert['alert_id'], spoken_msg))
                self._cv.notify()
            return {'suppressed': False, 'alert': dict(alert)}

    def acknowledge(self, alert_id, actor='operator'):
        with self._lock:
            for alert in self._history:
                if alert['alert_id'] == alert_id:
                    alert['acknowledged'] = True
                    alert['ack_by'] = actor
                    alert['ack_at'] = utc_iso()
                    return dict(alert)
        return None

    def list_alerts(self, origin=None, limit=50):
        with self._lock:
            rows = self._history
            if origin and origin != 'all':
                rows = [a for a in rows if a.get('data_origin') == origin]
            return [dict(a) for a in rows[:max(1, min(200, int(limit)))]]

    def current_warehouse_state(self, origin='device', robot_state=None, dock_state=None, heartbeat_status='unknown'):
        alerts = self.list_alerts(origin=origin, limit=50)
        active = [a for a in alerts if not a['acknowledged']]
        top = max(active, key=lambda a: (a['priority'], a['created_at'])) if active else None
        if top is None:
            spec = ALERT_CONDITIONS['normal']
            top = {
                'alert_id': 'NONE',
                'condition': 'normal',
                'panel_id': None,
                'data_origin': origin,
                'led_color': spec['led_color'],
                'rgb': list(spec['rgb']),
                'led_pattern': spec['led_pattern'],
                'buzzer_pattern': spec['buzzer_pattern'],
                'severity': 'info',
                'priority': 0,
                'ack_required': False,
                'acknowledged': True,
                'oled_line1': 'SOLARGUARD OK',
                'oled_line2': '[SIM] READY' if origin == 'simulated' else 'ALL NORMAL',
                'message': spec['template'],
                'created_at': utc_iso(),
            }
        return build_warehouse_alert_payload(top, robot_state=robot_state, dock_state=dock_state, heartbeat_status=heartbeat_status)
