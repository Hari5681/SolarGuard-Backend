"""E04 — Hybrid anomaly detection (Level 1 physics/rules + Level 2 contiguous persistence & common-cause)."""
import statistics
from backend.engines.quality import PANELS, is_finite_number

DETECTOR_VERSION = 'rules-v1.2'
LOW_PERF_THRESHOLD = 0.80
RECOVERY_PERF_THRESHOLD = 0.88
MIN_LIGHT_THRESHOLD = 0.25
PERSISTENCE_SAMPLES = 3


def evaluate_panel_samples(samples, low_perf_ratio=LOW_PERF_THRESHOLD, min_light=MIN_LIGHT_THRESHOLD,
                           persistence=PERSISTENCE_SAMPLES, recovery_ratio=RECOVERY_PERF_THRESHOLD,
                           prev_status=None):
    """Evaluate recent telemetry samples using STRICTLY contiguous valid readings (E0.3)
    plus configurable hysteresis (enter below `low_perf_ratio`, exit above `recovery_ratio`).

    Any missing, invalid, or low-light sample resets the contiguous run so stale
    measurements can never be stitched across gaps.
    """
    if not samples:
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'insufficient_data',
            'anomaly_detected': False,
            'severity': 'info',
            'reason_codes': ['INSUFFICIENT_VALID_SAMPLES'],
            'sample_count': 0,
            'median_relative_performance': None,
        }

    tail = samples[-persistence:]
    if len(tail) < persistence:
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'insufficient_data',
            'anomaly_detected': False,
            'severity': 'info',
            'reason_codes': ['INSUFFICIENT_VALID_SAMPLES'],
            'sample_count': len(tail),
            'median_relative_performance': None,
        }

    # Check every sample in the contiguous tail window
    ratios = []
    lights = []
    for s in tail:
        if (
            not isinstance(s, dict)
            or s.get('quality') != 'valid'
            or not is_finite_number(s.get('power_w'))
            or not is_finite_number(s.get('expected_power_w'))
            or s['expected_power_w'] <= 0
        ):
            return {
                'detector_version': DETECTOR_VERSION,
                'status': 'insufficient_data',
                'anomaly_detected': False,
                'severity': 'info',
                'reason_codes': ['NON_CONTIGUOUS_OR_INVALID_SAMPLE'],
                'sample_count': 0,
                'median_relative_performance': None,
            }
        if is_finite_number(s.get('reference_light_value')):
            lights.append(float(s['reference_light_value']))
        ratios.append(float(s['power_w']) / float(s['expected_power_w']))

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

    med_ratio = statistics.median(ratios)
    persistent_low = all(r < low_perf_ratio for r in ratios)
    in_hysteresis_band = (
        prev_status == 'persistent_anomaly'
        and med_ratio < max(low_perf_ratio, recovery_ratio)
    )
    if persistent_low or in_hysteresis_band:
        severity = 'warning' if med_ratio >= 0.50 else 'critical'
        codes = ['PERSISTENT_LOW_RELATIVE_PERFORMANCE'] if persistent_low else ['HYSTERESIS_HOLD_BELOW_RECOVERY']
        return {
            'detector_version': DETECTOR_VERSION,
            'status': 'persistent_anomaly',
            'anomaly_detected': True,
            'severity': severity,
            'reason_codes': codes,
            'sample_count': len(tail),
            'median_relative_performance': round(med_ratio, 4),
            'hysteresis_active': bool(in_hysteresis_band and not persistent_low),
        }
    return {
        'detector_version': DETECTOR_VERSION,
        'status': 'normal',
        'anomaly_detected': False,
        'severity': 'info',
        'reason_codes': [],
        'sample_count': len(tail),
        'median_relative_performance': round(med_ratio, 4),
        'hysteresis_active': False,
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
