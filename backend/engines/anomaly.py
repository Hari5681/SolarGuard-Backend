"""E04 — Hybrid anomaly detection (Level 1 physics/rules + Level 2 persistence & common-cause)."""
import statistics
from backend.engines.quality import PANELS, is_finite_number

DETECTOR_VERSION = 'rules-v1.0'
LOW_PERF_THRESHOLD = 0.80
MIN_LIGHT_THRESHOLD = 0.25
PERSISTENCE_SAMPLES = 3


def evaluate_panel_samples(samples, low_perf_ratio=LOW_PERF_THRESHOLD, min_light=MIN_LIGHT_THRESHOLD,
                           persistence=PERSISTENCE_SAMPLES):
    """Evaluate recent telemetry samples for one panel using physics + persistence hysteresis.

    Returns a structured diagnostic record with detector_version and explicit evidence.
    """
    valid = [
        s for s in samples
        if s.get('quality') == 'valid'
        and is_finite_number(s.get('power_w'))
        and is_finite_number(s.get('expected_power_w'))
        and s['expected_power_w'] > 0
    ]
    if len(valid) < persistence:
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'insufficient_data',
            'anomaly_detected': False,
            'severity': 'info',
            'reason_codes': ['INSUFFICIENT_VALID_SAMPLES'],
            'sample_count': len(valid),
            'median_relative_performance': None,
        }

    tail = valid[-persistence:]
    # Check light availability before blaming the panel
    lights = [s['reference_light_value'] for s in tail if is_finite_number(s.get('reference_light_value'))]
    if lights and statistics.median(lights) < min_light:
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'low_light',
            'anomaly_detected': False,
            'severity': 'info',
            'reason_codes': ['LOW_REFERENCE_LIGHT'],
            'sample_count': len(tail),
            'median_relative_performance': None,
        }

    ratios = [s['power_w'] / s['expected_power_w'] for s in tail]
    med_ratio = statistics.median(ratios)
    persistent_low = all(r < low_perf_ratio for r in ratios)
    if persistent_low:
        severity = 'warning' if med_ratio >= 0.50 else 'critical'
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'persistent_anomaly',
            'anomaly_detected': True,
            'severity': severity,
            'reason_codes': ['PERSISTENT_LOW_RELATIVE_PERFORMANCE'],
            'sample_count': len(tail),
            'median_relative_performance': round(med_ratio, 4),
        }
    return {
        'detector_version': DETECTOR_VERSION,
        'status': 'normal',
        'anomaly_detected': False,
        'severity': 'info',
        'reason_codes': [],
        'sample_count': len(tail),
        'median_relative_performance': round(med_ratio, 4),
    }


def detect_common_cause(latest_by_panel, drop_ratio=0.80):
    """Detect simultaneous power drop across all 3 panels (likely shared irradiance/cloud event)."""
    ratios = {}
    for pid in PANELS:
        s = latest_by_panel.get(pid)
        if not s or s.get('quality') != 'valid':
            return {'detected': False, 'reason': 'INCOMPLETE_PANEL_DATA', 'panel_ratios': {}}
        exp = s.get('expected_power_w')
        pwr = s.get('power_w')
        if not is_finite_number(exp) or not is_finite_number(pwr) or exp <= 0:
            return {'detected': False, 'reason': 'NO_EXPECTED_BASELINE', 'panel_ratios': {}}
        ratios[pid] = round(pwr / exp, 4)

    all_low = all(r < drop_ratio for r in ratios.values())
    return {
        'detected': all_low,
        'reason': 'SIMULTANEOUS_MULTI_PANEL_DROP' if all_low else 'NO_COMMON_CAUSE_DROP',
        'panel_ratios': ratios,
    }
