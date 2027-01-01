"""E01/E02 — Device connectivity, strict envelope validation, and telemetry quality checks."""
import datetime as dt
import json
import math

PANELS = ('SG-P01', 'SG-P02', 'SG-P03')
NODES = {'SG-PANEL', 'SG-ROBOT', 'SG-HUB', 'SG-VISION', 'SG-DOCK'}
TYPES = {
    'panel.telemetry', 'panel.anomaly', 'vision.inspect.result',
    'robot.status', 'dock.status', 'heartbeat', 'job.ack', 'job.result',
}
VISION_CLASSES = (
    'visible_soiling', 'shade', 'obstruction', 'visible_damage', 'apparently_clean', 'unknown',
)
QUALITY_STATES = ('valid', 'invalid', 'stale', 'unknown')
SEVERITIES = ('info', 'warning', 'critical')
PRODUCERS = {
    'panel.telemetry': 'SG-PANEL',
    'panel.anomaly': 'SG-PANEL',
    'vision.inspect.result': 'SG-VISION',
    'robot.status': 'SG-ROBOT',
    'dock.status': 'SG-DOCK',
    'job.ack': 'SG-ROBOT',
    'job.result': 'SG-ROBOT',
}

# Sanity bounds (generous for bench/small PV modules and Phase 02 robot sensors; reject corrupted values)
TEMP_MIN_C = -40.0
TEMP_MAX_C = 120.0
ROBOT_DISTANCE_MIN_CM = 0.0
ROBOT_DISTANCE_MAX_CM = 500.0
ROBOT_ANGLE_MIN_DEG = -180.0
ROBOT_ANGLE_MAX_DEG = 180.0
DEFAULT_STALE_SECONDS = 20.0
DEFAULT_OFFLINE_SECONDS = 60.0


class InvalidEvent(ValueError):
    """Raised when an incoming message violates the shared SolarGuard v0.1 contract."""


def parse_utc(ts):
    """Parse an ISO 8601 timezone-aware timestamp, including trailing 'Z' on Python 3.10+."""
    if not isinstance(ts, str) or not ts:
        raise ValueError('Timestamp must be a non-empty string')
    parsed = dt.datetime.fromisoformat(ts.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timestamp must include timezone info')
    return parsed.astimezone(dt.timezone.utc)


def is_finite_number(val):
    return type(val) in (int, float) and math.isfinite(val)


def validate_envelope_and_payload(e):
    """Validate canonical v0.1 envelope and message-type-specific payload fields."""
    fields = (
        'schema_version', 'message_type', 'node_id', 'boot_id', 'seq',
        'source_time_utc', 'time_quality', 'source_uptime_ms', 'quality',
        'reason_codes', 'data_origin',
    )
    if not isinstance(e, dict) or any(k not in e for k in fields):
        raise InvalidEvent('Missing envelope field')
    if e['schema_version'] != '0.1' or e['message_type'] not in TYPES or e['node_id'] not in NODES:
        raise InvalidEvent('Unknown version, type or node')
    mtype = e['message_type']
    if mtype in PRODUCERS and e['node_id'] != PRODUCERS[mtype]:
        raise InvalidEvent('Unexpected producer')
    if not isinstance(e['boot_id'], str) or not 1 <= len(e['boot_id']) <= 80:
        raise InvalidEvent('Invalid boot ID')
    if (type(e['seq']) is not int or not 0 <= e['seq'] < 2**63
            or type(e['source_uptime_ms']) is not int or not 0 <= e['source_uptime_ms'] < 2**63):
        raise InvalidEvent('Invalid seq/uptime')
    if e['time_quality'] not in ('synced', 'unsynced') or e['quality'] not in QUALITY_STATES:
        raise InvalidEvent('Invalid quality')
    if not isinstance(e['reason_codes'], list) or any(not isinstance(x, str) for x in e['reason_codes']):
        raise InvalidEvent('Invalid reason codes')
    if e['data_origin'] not in ('simulated', 'device', 'replay'):
        raise InvalidEvent('Unknown provenance')

    t = e['source_time_utc']
    if t is not None:
        try:
            parse_utc(t)
        except (ValueError, TypeError, AttributeError):
            raise InvalidEvent('Invalid time')
    elif e['time_quality'] == 'synced':
        raise InvalidEvent('Synced timestamp required')

    pid = e.get('panel_id')
    if pid is not None and pid not in PANELS:
        raise InvalidEvent('Unknown panel')
    if mtype in ('panel.telemetry', 'panel.anomaly', 'vision.inspect.result') and pid not in PANELS:
        raise InvalidEvent('Missing panel')

    if mtype == 'panel.telemetry':
        _validate_telemetry(e)
    elif mtype == 'panel.anomaly':
        _validate_anomaly(e)
    elif mtype == 'vision.inspect.result':
        _validate_vision(e)
    elif mtype == 'robot.status':
        _validate_robot(e)
    elif mtype == 'dock.status':
        _validate_dock(e)
    elif mtype == 'job.ack':
        _validate_job_ack(e)
    elif mtype == 'job.result':
        _validate_job_result(e)

    try:
        json.dumps(e, allow_nan=False)
    except (ValueError, TypeError):
        raise InvalidEvent('Invalid JSON value')

    if 'sim_run_id' in e and (
        e['data_origin'] != 'simulated'
        or not isinstance(e['sim_run_id'], str)
        or not e['sim_run_id'].startswith('SIM-')
        or len(e['sim_run_id']) > 80
    ):
        raise InvalidEvent('Invalid fixture identity')
    return e


def _validate_telemetry(e):
    numeric_keys = (
        'voltage_v', 'current_a', 'power_w', 'energy_wh',
        'panel_temp_c', 'expected_power_w', 'relative_performance',
        'reference_light_value',
    )
    for k in numeric_keys:
        v = e.get(k)
        if v is not None and not is_finite_number(v):
            raise InvalidEvent('Invalid ' + k)
    for k in ('voltage_v', 'current_a', 'power_w', 'energy_wh', 'expected_power_w', 'relative_performance', 'reference_light_value'):
        if e.get(k) is not None and e[k] < 0:
            raise InvalidEvent('Negative ' + k)
    temp = e.get('panel_temp_c')
    if temp is not None and not (TEMP_MIN_C <= temp <= TEMP_MAX_C):
        raise InvalidEvent('Out-of-range panel_temp_c')
    if e['quality'] == 'valid':
        if any(e.get(k) is None for k in ('voltage_v', 'current_a', 'power_w')):
            raise InvalidEvent('Missing electrical sample')
        if abs(e['voltage_v'] * e['current_a'] - e['power_w']) > max(0.03, 0.05 * e['power_w']):
            raise InvalidEvent('Inconsistent power')


def _validate_anomaly(e):
    fid = e.get('fault_id')
    code = e.get('fault_code', 'PERFORMANCE_ANOMALY')
    sev = e.get('severity', 'warning')
    if fid is not None and (not isinstance(fid, str) or not 1 <= len(fid) <= 100):
        raise InvalidEvent('Invalid fault')
    if not isinstance(code, str) or not 1 <= len(code) <= 60 or sev not in SEVERITIES:
        raise InvalidEvent('Invalid fault')


def _validate_vision(e):
    if e.get('class') not in VISION_CLASSES:
        raise InvalidEvent('Invalid vision class')
    score = e.get('score')
    if score is not None and (not is_finite_number(score) or not 0.0 <= score <= 1.0):
        raise InvalidEvent('Invalid vision score')
    ev_id = e.get('evidence_id')
    if ev_id is not None and (not isinstance(ev_id, str) or len(ev_id) > 120):
        raise InvalidEvent('Invalid evidence_id')
    mv = e.get('model_version')
    if mv is not None and (not isinstance(mv, str) or len(mv) > 80):
        raise InvalidEvent('Invalid model_version')


def _validate_robot(e):
    soc = e.get('battery_soc')
    if soc is not None and (not is_finite_number(soc) or not 0.0 <= soc <= 100.0):
        raise InvalidEvent('Invalid battery_soc')
    for flag in (
        'position_valid', 'obstacle', 'stop_active',
        'obstacle_warning', 'tilt_warning', 'sensor_fault',
        'mpu6050_ok', 'hcsr04_ok', 'led_green_on', 'buzzer_active',
    ):
        val = e.get(flag)
        if val is not None and type(val) is not bool:
            raise InvalidEvent(f'Invalid {flag}')
    motor_enabled = e.get('motor_control_enabled')
    if motor_enabled is not None:
        if type(motor_enabled) is not bool:
            raise InvalidEvent('Invalid motor_control_enabled')
        if motor_enabled is True:
            raise InvalidEvent('Motor control must remain disabled')
    state = e.get('state')
    if state is not None and (not isinstance(state, str) or not 1 <= len(state) <= 40):
        raise InvalidEvent('Invalid robot state')
    dist = e.get('distance_cm')
    if dist is not None and (not is_finite_number(dist) or not ROBOT_DISTANCE_MIN_CM <= dist <= ROBOT_DISTANCE_MAX_CM):
        raise InvalidEvent('Invalid distance_cm')
    for angle_key in ('roll_deg', 'pitch_deg'):
        ang = e.get(angle_key)
        if ang is not None and (not is_finite_number(ang) or not ROBOT_ANGLE_MIN_DEG <= ang <= ROBOT_ANGLE_MAX_DEG):
            raise InvalidEvent(f'Invalid {angle_key}')
    if e.get('hcsr04_ok') is False and dist is not None:
        raise InvalidEvent('Unavailable ultrasonic reading must be null when hcsr04_ok is false')
    if e.get('hcsr04_ok') is True and dist is None:
        raise InvalidEvent('Missing distance_cm when hcsr04_ok is true')
    if e.get('mpu6050_ok') is False and (e.get('roll_deg') is not None or e.get('pitch_deg') is not None):
        raise InvalidEvent('Unavailable IMU reading must be null when mpu6050_ok is false')
    if e.get('mpu6050_ok') is True and (e.get('roll_deg') is None or e.get('pitch_deg') is None):
        raise InvalidEvent('Missing IMU angle when mpu6050_ok is true')
    if (
        e.get('obstacle_warning') is not None
        and e.get('obstacle') is not None
        and e.get('obstacle_warning') != e.get('obstacle')
    ):
        raise InvalidEvent('Inconsistent obstacle and obstacle_warning flags')
    if e['quality'] == 'valid' and (
        e.get('sensor_fault') is True or e.get('mpu6050_ok') is False or e.get('hcsr04_ok') is False
    ):
        raise InvalidEvent('Quality cannot be valid when a sensor fault is reported')
    target = e.get('target_panel')
    if target is not None and target not in PANELS:
        raise InvalidEvent('Unknown target_panel')


def _validate_dock(e):
    for flag in ('contact_confirmed', 'charge_allowed', 'motion_disabled'):
        val = e.get(flag)
        if val is not None and type(val) is not bool:
            raise InvalidEvent(f'Invalid {flag}')


def _validate_job_ack(e):
    if not isinstance(e.get('job_id'), str) or not e['job_id']:
        raise InvalidEvent('Invalid job_id')
    if e.get('status') not in ('accepted', 'rejected', 'duplicate', 'expired'):
        raise InvalidEvent('Invalid job.ack status')


def _validate_job_result(e):
    if not isinstance(e.get('job_id'), str) or not e['job_id']:
        raise InvalidEvent('Invalid job_id')
    if e.get('status') not in ('completed', 'failed', 'cancelled', 'unknown'):
        raise InvalidEvent('Invalid job.result status')


def assess_connectivity(last_received_at, now_dt=None, stale_s=DEFAULT_STALE_SECONDS, offline_s=DEFAULT_OFFLINE_SECONDS):
    """Classify a node or panel connectivity state from its last received UTC timestamp."""
    if not last_received_at:
        return {'status': 'offline', 'age_s': None, 'last_received_at': None}
    now_dt = now_dt or dt.datetime.now(dt.timezone.utc)
    try:
        age = max(0.0, (now_dt - parse_utc(last_received_at)).total_seconds())
    except (ValueError, TypeError):
        return {'status': 'unknown', 'age_s': None, 'last_received_at': last_received_at}
    if age <= stale_s:
        status = 'online'
    elif age <= offline_s:
        status = 'stale'
    else:
        status = 'offline'
    return {'status': status, 'age_s': round(age, 2), 'last_received_at': last_received_at}


def detect_stuck_sensor(values, min_samples=5, tolerance=1e-6):
    """Flag potential stuck/frozen sensor reading when recent valid values are identical."""
    cleaned = [v for v in values if is_finite_number(v)]
    if len(cleaned) < min_samples:
        return False
    tail = cleaned[-min_samples:]
    return (max(tail) - min(tail)) <= tolerance
