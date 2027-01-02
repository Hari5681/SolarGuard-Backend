"""Origin-isolated, run-scoped Experiment & Analytics Laboratory summary engine (v0.8.4).

Computes fault distribution, power loss & recovery timeline, robot energy consumption,
net energy benefit, fault detection/response latencies, per-panel energy contribution,
and latest paired policy benchmark strictly from real SQLite records.

Never fabricates field measurements or mixes simulated runs with real hardware data.
"""
from __future__ import annotations

import datetime as dt
import json

from backend.engines.quality import PANELS, is_finite_number
from backend.engines.thresholds import load_thresholds


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        d = dt.datetime.fromisoformat(ts.replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def build_lab_summary(conn, *, origin: str = 'simulated', sim_run_id: str | None = None, limit: int = 180) -> dict:
    """Return complete, denominator-accurate analytics for the requested origin & run scope."""
    thresholds = load_thresholds(conn)
    robot_wh_per_job = float(thresholds.get('robot_energy_wh', 3.2))
    window_hours = float(thresholds.get('cleaning_window_hours', 4.0))

    # 1) Fault distribution
    f_sql = 'SELECT fault_id, panel_id, code, severity, state, first_seen, last_seen, resolved_at, sim_run_id FROM faults WHERE origin=?'
    f_params: list = [origin]
    if origin == 'simulated' and sim_run_id:
        f_sql += ' AND sim_run_id=?'
        f_params.append(sim_run_id)
    fault_rows = [dict(r) for r in conn.execute(f_sql, f_params).fetchall()]
    by_code: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    by_state: dict[str, int] = {}
    fault_first_seen: dict[str, dt.datetime] = {}
    for fr in fault_rows:
        code = str(fr.get('code') or 'UNKNOWN')
        sev = str(fr.get('severity') or 'unknown')
        st = str(fr.get('state') or 'unknown')
        by_code[code] = by_code.get(code, 0) + 1
        by_severity[sev] = by_severity.get(sev, 0) + 1
        by_state[st] = by_state.get(st, 0) + 1
        t0 = _parse_iso(fr.get('first_seen'))
        if t0 is not None:
            fault_first_seen[fr['fault_id']] = t0

    # 2) Paired cleaning jobs & response times (sim_jobs strictly for simulated origin)
    cleaning_metrics = {
        'total_jobs': 0,
        'verified_jobs': 0,
        'escalated_jobs': 0,
        'active_jobs': 0,
        'avg_before_pct': None,
        'avg_after_pct': None,
        'avg_recovery_delta_pct': None,
        'total_robot_energy_wh': 0.0,
        'total_estimated_recovery_wh': 0.0,
        'net_energy_benefit_wh': 0.0,
        'energy_assumptions': f'Robot energy={robot_wh_per_job:.2f} Wh/mission; recovery horizon={window_hours:.1f} h (uncalibrated simulation assumption).',
    }
    response_times = {
        'mean_fault_to_job_s': None,
        'mean_job_duration_s': None,
        'samples': 0,
    }
    if origin == 'simulated':
        j_sql = 'SELECT * FROM sim_jobs'
        j_params: list = []
        if sim_run_id:
            j_sql += ' WHERE run_id=?'
            j_params.append(sim_run_id)
        j_sql += ' ORDER BY created_at DESC LIMIT 100'
        job_rows = [dict(r) for r in conn.execute(j_sql, j_params).fetchall()]
        b_pcts, a_pcts, d_pcts = [], [], []
        ftj_s, dur_s = [], []
        total_rec_wh = 0.0
        for jr in job_rows:
            cleaning_metrics['total_jobs'] += 1
            st = jr['state']
            if st == 'verified':
                cleaning_metrics['verified_jobs'] += 1
            elif st == 'escalated':
                cleaning_metrics['escalated_jobs'] += 1
            else:
                cleaning_metrics['active_jobs'] += 1
            before = json.loads(jr['before_json']) if jr.get('before_json') else None
            after = json.loads(jr['after_json']) if jr.get('after_json') else None
            b_ratio = (
                before['power_w'] / before['expected_power_w']
                if before and is_finite_number(before.get('power_w')) and is_finite_number(before.get('expected_power_w')) and before['expected_power_w'] > 0
                else None
            )
            a_ratio = (
                after['power_w'] / after['expected_power_w']
                if after and is_finite_number(after.get('power_w')) and is_finite_number(after.get('expected_power_w')) and after['expected_power_w'] > 0
                else None
            )
            if b_ratio is not None:
                b_pcts.append(b_ratio * 100.0)
            if a_ratio is not None:
                a_pcts.append(a_ratio * 100.0)
            if b_ratio is not None and a_ratio is not None:
                d_pcts.append((a_ratio - b_ratio) * 100.0)
                gain_w = max(0.0, float(after['power_w']) - float(before['power_w']))
                total_rec_wh += gain_w * window_hours
            t_created = _parse_iso(jr.get('created_at'))
            t_updated = _parse_iso(jr.get('updated_at'))
            t_fault = fault_first_seen.get(jr.get('fault_id'))
            if t_fault and t_created and t_created >= t_fault:
                ftj_s.append((t_created - t_fault).total_seconds())
            if st in ('verified', 'escalated') and t_created and t_updated and t_updated >= t_created:
                dur_s.append((t_updated - t_created).total_seconds())

        # Count missions that actually dispatched (accepted/running/returning/verifying/verified)
        energy_missions = sum(1 for jr in job_rows if jr['state'] in ('running', 'returning', 'verifying', 'verified', 'escalated'))
        total_robot_wh = energy_missions * robot_wh_per_job
        cleaning_metrics['avg_before_pct'] = round(sum(b_pcts) / len(b_pcts), 1) if b_pcts else None
        cleaning_metrics['avg_after_pct'] = round(sum(a_pcts) / len(a_pcts), 1) if a_pcts else None
        cleaning_metrics['avg_recovery_delta_pct'] = round(sum(d_pcts) / len(d_pcts), 1) if d_pcts else None
        cleaning_metrics['total_robot_energy_wh'] = round(total_robot_wh, 3)
        cleaning_metrics['total_estimated_recovery_wh'] = round(total_rec_wh, 3)
        cleaning_metrics['net_energy_benefit_wh'] = round(total_rec_wh - total_robot_wh, 3)
        if ftj_s:
            response_times['mean_fault_to_job_s'] = round(sum(ftj_s) / len(ftj_s), 2)
        if dur_s:
            response_times['mean_job_duration_s'] = round(sum(dur_s) / len(dur_s), 2)
        response_times['samples'] = max(len(ftj_s), len(dur_s))

    # 3) Chronological power loss & recovery series + per-panel energy contribution
    e_sql = "SELECT panel_id, received_at, payload FROM events WHERE origin=? AND message_type='panel.telemetry'"
    e_params: list = [origin]
    if origin == 'simulated' and sim_run_id:
        e_sql += ' AND sim_run_id=?'
        e_params.append(sim_run_id)
    e_sql += ' ORDER BY id DESC LIMIT ?'
    e_params.append(max(30, min(900, int(limit) * 3)))
    ev_rows = list(reversed(conn.execute(e_sql, e_params).fetchall()))

    buckets: dict[str, dict[str, dict]] = {}
    energy_contrib: dict[str, float | None] = {pid: None for pid in PANELS}
    for row in ev_rows:
        try:
            p = json.loads(row['payload'])
        except (ValueError, TypeError):
            continue
        if p.get('quality') != 'valid':
            continue
        pid = p.get('panel_id')
        if pid not in PANELS:
            continue
        ts = p.get('source_time_utc') or row['received_at']
        buckets.setdefault(ts, {})[pid] = p
        if is_finite_number(p.get('energy_wh')):
            val = float(p['energy_wh'])
            if energy_contrib[pid] is None or val >= energy_contrib[pid]:
                energy_contrib[pid] = round(val, 4)

    power_loss_series = []
    for ts in sorted(buckets.keys())[-60:]:
        b = buckets[ts]
        if len(b) != len(PANELS):
            continue
        act = [b[pid].get('power_w') for pid in PANELS]
        exp = [b[pid].get('expected_power_w') for pid in PANELS]
        if all(is_finite_number(x) for x in act) and all(is_finite_number(x) for x in exp):
            a_sum = sum(float(x) for x in act)
            e_sum = sum(float(x) for x in exp)
            power_loss_series.append({
                'ts': ts,
                'actual_w': round(a_sum, 3),
                'expected_w': round(e_sum, 3),
                'loss_w': round(max(0.0, e_sum - a_sum), 3),
                'performance_pct': round((a_sum / e_sum) * 100.0, 1) if e_sum > 0 else None,
            })

    # 4) Latest benchmark summary (simulated origin only)
    latest_bench = None
    if origin == 'simulated':
        brow = conn.execute('SELECT bench_id, created_at, report_json FROM sim_benchmarks ORDER BY created_at DESC LIMIT 1').fetchone()
        if brow:
            try:
                rep = json.loads(brow['report_json'])
                latest_bench = {
                    'bench_id': brow['bench_id'],
                    'created_at': brow['created_at'],
                    'scenarios': rep.get('scenarios', []),
                    'seeds': rep.get('seeds', []),
                    'aggregates': rep.get('aggregates', {}),
                }
            except (ValueError, TypeError):
                latest_bench = None

    return {
        'origin_filter': origin,
        'sim_run_id': sim_run_id,
        'fault_distribution': {
            'total': len(fault_rows),
            'by_code': by_code,
            'by_severity': by_severity,
            'by_state': by_state,
        },
        'cleaning_metrics': cleaning_metrics,
        'response_times': response_times,
        'energy_contribution_wh': energy_contrib,
        'power_loss_series': power_loss_series,
        'latest_benchmark': latest_bench,
        'assumptions': {
            'robot_energy_wh_per_mission': robot_wh_per_job,
            'recovery_window_hours': window_hours,
            'data_note': (
                'Synthetic simulation records — uncalibrated bench units, not measured hardware performance.'
                if origin == 'simulated'
                else 'Real-device or replay records only; never contaminated with simulation.'
            ),
        },
    }
