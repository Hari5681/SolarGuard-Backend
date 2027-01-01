"""Configurable performance, anomaly, trend, and cleaning-optimization thresholds.

Persisted in SQLite `threshold_config` (schema v8) with strict bounds so operators
can tune diagnostic sensitivity without bypassing safety interlocks.
"""
import datetime as dt
import math

DEFAULT_THRESHOLDS = {
    'low_perf_ratio': 0.80,
    'recovery_perf_ratio': 0.88,
    'critical_perf_ratio': 0.50,
    'min_light_threshold': 0.25,
    'persistence_samples': 3,
    'temp_warning_c': 65.0,
    'decline_slope_threshold': -0.005,
    'cleaning_window_hours': 4.0,
    'robot_energy_wh': 3.2,
    'battery_reserve_pct': 25.0,
}

BOUNDS = {
    'low_perf_ratio': (0.50, 0.95, float),
    'recovery_perf_ratio': (0.60, 0.99, float),
    'critical_perf_ratio': (0.20, 0.75, float),
    'min_light_threshold': (0.05, 0.80, float),
    'persistence_samples': (2, 10, int),
    'temp_warning_c': (40.0, 95.0, float),
    'decline_slope_threshold': (-0.10, -0.0005, float),
    'cleaning_window_hours': (0.5, 24.0, float),
    'robot_energy_wh': (0.1, 50.0, float),
    'battery_reserve_pct': (15.0, 80.0, float),
}


def validate_thresholds(updates, base=None):
    """Validate and merge partial threshold updates, enforcing cross-field invariants."""
    if not isinstance(updates, dict):
        raise ValueError('Thresholds payload must be a JSON object')
    merged = dict(DEFAULT_THRESHOLDS)
    if base:
        for k in DEFAULT_THRESHOLDS:
            if k in base and base[k] is not None:
                merged[k] = base[k]

    unknown = sorted(set(updates.keys()) - set(BOUNDS.keys()))
    if unknown:
        raise ValueError(f'Unknown threshold key(s): {", ".join(unknown)}')

    for key, val in updates.items():
        lo, hi, expected_type = BOUNDS[key]
        if type(val) is bool or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f'Threshold {key} must be a finite number')
        if expected_type is int:
            if type(val) is not int:
                raise ValueError(f'Threshold {key} must be an integer')
            parsed = int(val)
        else:
            parsed = float(val)
        if not lo <= parsed <= hi:
            raise ValueError(f'Threshold {key} must be between {lo} and {hi}')
        merged[key] = parsed

    if merged['recovery_perf_ratio'] < merged['low_perf_ratio']:
        raise ValueError('recovery_perf_ratio must be >= low_perf_ratio')
    if merged['critical_perf_ratio'] >= merged['low_perf_ratio']:
        raise ValueError('critical_perf_ratio must be < low_perf_ratio')
    return merged


def load_thresholds(conn):
    """Read active threshold configuration from SQLite, falling back cleanly to defaults."""
    try:
        row = conn.execute("SELECT * FROM threshold_config WHERE config_id='default'").fetchone()
    except Exception:
        return dict(DEFAULT_THRESHOLDS)
    if not row:
        return dict(DEFAULT_THRESHOLDS)
    out = dict(DEFAULT_THRESHOLDS)
    for k in DEFAULT_THRESHOLDS:
        if k in row.keys() and row[k] is not None:
            out[k] = int(row[k]) if BOUNDS[k][2] is int else float(row[k])
    out['updated_at'] = row['updated_at']
    out['updated_by'] = row['updated_by']
    return out


def save_thresholds(conn, updates, actor='operator'):
    """Validate and atomically persist updated thresholds to SQLite."""
    current = load_thresholds(conn)
    merged = validate_thresholds(updates, base=current)
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    conn.execute(
        'INSERT INTO threshold_config('
        'config_id,low_perf_ratio,recovery_perf_ratio,critical_perf_ratio,'
        'min_light_threshold,persistence_samples,temp_warning_c,decline_slope_threshold,'
        'cleaning_window_hours,robot_energy_wh,battery_reserve_pct,updated_by,updated_at'
        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) '
        'ON CONFLICT(config_id) DO UPDATE SET '
        'low_perf_ratio=excluded.low_perf_ratio,'
        'recovery_perf_ratio=excluded.recovery_perf_ratio,'
        'critical_perf_ratio=excluded.critical_perf_ratio,'
        'min_light_threshold=excluded.min_light_threshold,'
        'persistence_samples=excluded.persistence_samples,'
        'temp_warning_c=excluded.temp_warning_c,'
        'decline_slope_threshold=excluded.decline_slope_threshold,'
        'cleaning_window_hours=excluded.cleaning_window_hours,'
        'robot_energy_wh=excluded.robot_energy_wh,'
        'battery_reserve_pct=excluded.battery_reserve_pct,'
        'updated_by=excluded.updated_by,'
        'updated_at=excluded.updated_at',
        (
            'default',
            merged['low_perf_ratio'],
            merged['recovery_perf_ratio'],
            merged['critical_perf_ratio'],
            merged['min_light_threshold'],
            merged['persistence_samples'],
            merged['temp_warning_c'],
            merged['decline_slope_threshold'],
            merged['cleaning_window_hours'],
            merged['robot_energy_wh'],
            merged['battery_reserve_pct'],
            actor,
            stamp,
        ),
    )
    merged['updated_by'] = actor
    merged['updated_at'] = stamp
    return merged
