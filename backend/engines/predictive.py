"""E12/E08 — Explainable statistical predictive maintenance & cleaning worthwhileness engine.

Uses ONLY recorded, paired, origin-scoped observations. Never fabricates degradation
rates, recovery estimates, battery reserves, or remaining-useful-life claims.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import statistics
from backend.engines.quality import PANELS, is_finite_number

PREDICTIVE_VERSION = 'stats-predictive-v1.1'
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


def _evidence_is_strictly_verified(conn, row, panel_id, origin, sim_run_id=None,
                                   evidence_dir=None, max_age_seconds=120):
    if not row:
        return False
    if row['panel_id'] != panel_id or row['data_origin'] != origin:
        return False
    if origin == 'simulated' and sim_run_id and row['sim_run_id'] != sim_run_id:
        return False
    if row['roi_id'] != f'{panel_id}-ROI':
        return False
    if row['quality'] != 'valid' or row['vision_class'] != 'visible_soiling':
        return False
    if not row['storage_key'] or not isinstance(row['sha256'], str) or len(row['sha256']) != 64:
        return False
    try:
        ts = dt.datetime.fromisoformat(str(row['created_at']).replace('Z', '+00:00'))
        age = (dt.datetime.now(dt.timezone.utc) - ts).total_seconds()
        if age < -5 or age > max_age_seconds:
            return False
    except (ValueError, TypeError):
        return False
    human_ok = bool(row['reviewed_by'] and row['reviewed_at'])
    model_ok = False
    if row['model_version']:
        mrow = conn.execute(
            "SELECT 1 FROM model_registry WHERE version=? AND status='evaluated'",
            (row['model_version'],),
        ).fetchone()
        model_ok = mrow is not None
    if not (human_ok or model_ok):
        return False
    if evidence_dir is not None:
        base = Path(evidence_dir).resolve()
        fp = (base / row['storage_key']).resolve()
        if not fp.is_relative_to(base) or not fp.is_file():
            return False
        if hashlib.sha256(fp.read_bytes()).hexdigest().lower() != row['sha256'].lower():
            return False
    return True


def analyze_predictive(conn, origin='device', sim_run_id=None, limit=600, robot_energy_wh=3.2,
                       evidence_dir=None, max_evidence_age_seconds=120):
    """Build per-panel statistical degradation, recurrence, and cleaning worthwhileness summary."""
    if origin not in ('device', 'simulated', 'replay'):
        origin = 'device'

    # Detect mixed simulation runs and never silently combine separate runs
    mixed_runs = False
    runs_seen = []
    if origin == 'simulated' and not sim_run_id:
        rrows = conn.execute(
            "SELECT DISTINCT COALESCE(sim_run_id, json_extract(payload, '$.sim_run_id')) AS rid "
            "FROM events WHERE message_type='panel.telemetry' AND origin='simulated' ORDER BY rid"
        ).fetchall()
        runs_seen = [r['rid'] for r in rrows if r['rid']]
        if len(runs_seen) > 1:
            mixed_runs = True
            latest_r = conn.execute(
                "SELECT COALESCE(sim_run_id, json_extract(payload, '$.sim_run_id')) AS rid "
                "FROM events WHERE message_type='panel.telemetry' AND origin='simulated' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            sim_run_id = latest_r['rid'] if latest_r else None
        elif len(runs_seen) == 1:
            sim_run_id = runs_seen[0]

    # Pull latest robot battery strictly from same origin and sim_run_id
    r_sql = 'SELECT payload FROM events WHERE message_type=? AND origin=?'
    r_params = ['robot.status', origin]
    if sim_run_id:
        r_sql += " AND COALESCE(sim_run_id, json_extract(payload, '$.sim_run_id'))=?"
        r_params.append(sim_run_id)
    r_sql += ' ORDER BY id DESC LIMIT 1'
    r_row = conn.execute(r_sql, r_params).fetchone()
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

        ev_sql = 'SELECT * FROM evidence_items WHERE panel_id=? AND data_origin=?'
        ev_params = [pid, origin]
        if sim_run_id:
            ev_sql += ' AND sim_run_id=?'
            ev_params.append(sim_run_id)
        ev_sql += ' ORDER BY created_at DESC LIMIT 1'
        ev_row = conn.execute(ev_sql, ev_params).fetchone()
        ev_reliable = _evidence_is_strictly_verified(
            conn, ev_row, pid, origin, sim_run_id=sim_run_id,
            evidence_dir=evidence_dir, max_age_seconds=max_evidence_age_seconds,
        )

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
        'mixed_simulation_runs': mixed_runs,
        'simulation_runs_seen': runs_seen,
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
