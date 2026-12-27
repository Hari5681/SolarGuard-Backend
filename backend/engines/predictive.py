"""E12/E08 — Explainable statistical predictive maintenance & cleaning worthwhileness engine.

Uses ONLY recorded, paired, origin-scoped observations. Never fabricates degradation
rates, recovery estimates, battery reserves, or remaining-useful-life claims.
"""
import datetime as dt
import json
import statistics
from backend.engines.quality import PANELS, is_finite_number

PREDICTIVE_VERSION = 'stats-predictive-v1.0'
MIN_TREND_SAMPLES = 5
DECLINE_SLOPE_THRESHOLD = -0.005


def compute_degradation_trend(ratios, min_samples=MIN_TREND_SAMPLES):
    """Ordinary least squares slope on chronological paired performance ratios."""
    clean = [float(r) for r in ratios if is_finite_number(r) and float(r) >= 0]
    n = len(clean)
    if n < min_samples:
        return {
            'status': 'insufficient_data',
            'sample_count': n,
            'slope_per_sample': None,
            'first_ratio': None,
            'latest_ratio': None,
            'median_ratio': None,
        }
    mean_x = (n - 1) / 2.0
    mean_y = sum(clean) / n
    denom = sum((i - mean_x) ** 2 for i in range(n))
    slope = (sum((i - mean_x) * (clean[i] - mean_y) for i in range(n)) / denom) if denom > 0 else 0.0
    if slope <= DECLINE_SLOPE_THRESHOLD:
        status = 'declining'
    elif slope >= abs(DECLINE_SLOPE_THRESHOLD):
        status = 'improving'
    else:
        status = 'stable'
    return {
        'status': status,
        'sample_count': n,
        'slope_per_sample': round(slope, 6),
        'first_ratio': round(clean[0], 4),
        'latest_ratio': round(clean[-1], 4),
        'median_ratio': round(statistics.median(clean), 4),
    }


def evaluate_cleaning_worthwhileness(
    panel_id,
    estimated_loss_w=None,
    expected_window_hours=4.0,
    robot_energy_wh=3.2,
    battery_soc=None,
    battery_reserve_pct=25.0,
    evidence_reliable=False,
    recent_fault_count=0,
    ineffective_cleans=0,
):
    """Estimate whether cleaning is economically & operationally worthwhile.

    Returns `worthwhile: None` when essential inputs are missing rather than inventing numbers.
    """
    reasons = []
    if ineffective_cleans >= 2:
        reasons.append('REPEATED_INEFFECTIVE_CLEANING')
        return {
            'panel_id': panel_id,
            'worthwhile': False,
            'estimated_recovery_wh': None,
            'robot_energy_wh': round(float(robot_energy_wh), 3),
            'estimated_net_wh': None,
            'reason_codes': reasons,
            'recommendation': 'Request manual maintenance',
        }
    if not evidence_reliable:
        reasons.append('INSUFFICIENT_OR_UNTRUSTED_EVIDENCE')
    if battery_soc is None or not is_finite_number(battery_soc):
        reasons.append('BATTERY_SOC_UNKNOWN')
    elif float(battery_soc) < float(battery_reserve_pct):
        reasons.append('BATTERY_BELOW_RESERVE')

    if estimated_loss_w is None or not is_finite_number(estimated_loss_w):
        reasons.append('LOSS_ESTIMATE_UNAVAILABLE')
        return {
            'panel_id': panel_id,
            'worthwhile': None,
            'estimated_recovery_wh': None,
            'robot_energy_wh': round(float(robot_energy_wh), 3),
            'estimated_net_wh': None,
            'reason_codes': reasons,
            'recommendation': 'Request inspection' if recent_fault_count > 0 else 'Continue monitoring',
        }

    loss_w = max(0.0, float(estimated_loss_w))
    est_recovery_wh = loss_w * max(0.1, float(expected_window_hours))
    net_wh = est_recovery_wh - float(robot_energy_wh)

    if net_wh <= 0:
        reasons.append('NET_ENERGY_NOT_POSITIVE')

    worthwhile = (
        evidence_reliable
        and is_finite_number(battery_soc)
        and float(battery_soc) >= float(battery_reserve_pct)
        and net_wh > 0
    )
    if worthwhile:
        rec = 'Recommend cleaning'
    elif 'BATTERY_BELOW_RESERVE' in reasons:
        rec = 'Request inspection'
    elif not evidence_reliable and loss_w > 0.5:
        rec = 'Request inspection'
    else:
        rec = 'Continue monitoring'

    return {
        'panel_id': panel_id,
        'worthwhile': worthwhile,
        'estimated_recovery_wh': round(est_recovery_wh, 4),
        'robot_energy_wh': round(float(robot_energy_wh), 3),
        'estimated_net_wh': round(net_wh, 4),
        'reason_codes': reasons,
        'recommendation': rec,
    }


def analyze_predictive(conn, origin='device', sim_run_id=None, limit=600, robot_energy_wh=3.2):
    """Build per-panel statistical degradation, recurrence, and cleaning worthwhileness summary."""
    if origin not in ('device', 'simulated', 'replay'):
        origin = 'device'

    # Pull latest robot battery strictly from same origin
    r_row = conn.execute(
        'SELECT payload FROM events WHERE message_type=? AND origin=? ORDER BY id DESC LIMIT 1',
        ('robot.status', origin),
    ).fetchone()
    battery_soc = None
    if r_row:
        try:
            rp = json.loads(r_row['payload'])
            if is_finite_number(rp.get('battery_soc')):
                battery_soc = float(rp['battery_soc'])
        except (ValueError, TypeError):
            battery_soc = None

    params = ['panel.telemetry', origin]
    sql = 'SELECT panel_id, payload FROM events WHERE message_type=? AND origin=?'
    if sim_run_id:
        sql += " AND COALESCE(sim_run_id, json_extract(payload, '$.sim_run_id'))=?"
        params.append(sim_run_id)
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(max(10, min(3000, int(limit))))
    rows = list(reversed(conn.execute(sql, params).fetchall()))

    ratios_by_panel = {pid: [] for pid in PANELS}
    latest_loss_by_panel = {pid: None for pid in PANELS}
    for row in rows:
        pid = row['panel_id']
        if pid not in ratios_by_panel:
            continue
        try:
            p = json.loads(row['payload'])
        except (ValueError, TypeError):
            continue
        if p.get('quality') != 'valid':
            continue
        pw, ew = p.get('power_w'), p.get('expected_power_w')
        if is_finite_number(pw) and is_finite_number(ew) and float(ew) > 0:
            ratios_by_panel[pid].append(float(pw) / float(ew))
            latest_loss_by_panel[pid] = max(0.0, float(ew) - float(pw))

    panels_out = {}
    for pid in PANELS:
        trend = compute_degradation_trend(ratios_by_panel[pid])
        f_params = [pid, origin]
        f_sql = 'SELECT COUNT(*) AS cnt, COALESCE(SUM(COALESCE(recurrence_count, 1)), 0) AS rec FROM faults WHERE panel_id=? AND origin=?'
        if sim_run_id:
            f_sql += ' AND sim_run_id=?'
            f_params.append(sim_run_id)
        frow = conn.execute(f_sql, f_params).fetchone()
        fault_count = int(frow['cnt']) if frow else 0
        recurrence_total = int(frow['rec']) if frow else 0

        j_params = [pid]
        j_sql = "SELECT COUNT(*) AS cnt FROM sim_jobs WHERE panel_id=? AND state IN ('escalated','failed')"
        if sim_run_id:
            j_sql += ' AND run_id=?'
            j_params.append(sim_run_id)
        jrow = conn.execute(j_sql, j_params).fetchone()
        ineffective = int(jrow['cnt']) if jrow and origin == 'simulated' else 0

        ev_row = conn.execute(
            'SELECT quality, vision_class FROM evidence_items WHERE panel_id=? AND data_origin=? ORDER BY created_at DESC LIMIT 1',
            (pid, origin),
        ).fetchone()
        ev_reliable = bool(ev_row and ev_row['quality'] == 'valid' and ev_row['vision_class'] == 'visible_soiling')

        worth = evaluate_cleaning_worthwhileness(
            panel_id=pid,
            estimated_loss_w=latest_loss_by_panel[pid],
            robot_energy_wh=robot_energy_wh,
            battery_soc=battery_soc,
            evidence_reliable=ev_reliable,
            recent_fault_count=fault_count,
            ineffective_cleans=ineffective,
        )
        panels_out[pid] = {
            'trend': trend,
            'fault_count': fault_count,
            'recurrence_total': recurrence_total,
            'ineffective_cleans': ineffective,
            'cleaning_evaluation': worth,
        }

    return {
        'engine_version': PREDICTIVE_VERSION,
        'origin_filter': origin,
        'sim_run_id': sim_run_id,
        'robot_battery_soc': battery_soc,
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'panels': panels_out,
        'assumptions': {
            'expected_window_hours': 4.0,
            'robot_energy_wh': float(robot_energy_wh),
            'battery_reserve_pct': 25.0,
            'note': 'Statistical baseline only — not a remaining-useful-life ML forecast.',
        },
    }
