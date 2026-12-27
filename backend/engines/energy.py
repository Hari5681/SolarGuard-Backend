"""E03 — Solar energy intelligence & normalized performance analytics.

Stage A/B correctness guarantees:
- Actual vs expected power ratios are computed ONLY on comparable paired samples
  where BOTH power_w and expected_power_w are valid, finite, and expected_power_w > 0.
- Cumulative energy_wh handles counter resets monotonically (never simple max - min).
- Missing intervals (gaps > max_gap_seconds) are counted explicitly.
- Separate origins and separate simulation runs are NEVER combined into misleading
  energy counters; mixed simulation runs are partitioned under `by_run`.
"""
import datetime as dt
import json
from backend.engines.quality import PANELS, is_finite_number, parse_utc


def _empty_panel_stats():
    return {
        'samples': 0,
        'valid_samples': 0,
        'invalid_samples': 0,
        'paired_samples': 0,
        'unpaired_samples': 0,
        'avg_power_w': None,
        'avg_expected_power_w': None,
        'relative_performance': None,
        'normalized_deficit': None,
        'estimated_loss_w': None,
        'energy_delta_wh': None,
        'counter_resets': 0,
        'missing_intervals': 0,
        '_power_sum': 0.0,
        '_paired_power_sum': 0.0,
        '_paired_exp_sum': 0.0,
        '_prev_energy': None,
        '_energy_accum': 0.0,
        '_energy_seen': False,
        '_prev_ts': None,
    }


def _finalize_panel_map(per_panel):
    for stats in per_panel.values():
        if stats['valid_samples'] > 0:
            stats['avg_power_w'] = round(stats['_power_sum'] / stats['valid_samples'], 4)
        if stats['paired_samples'] > 0:
            avg_pair_pwr = stats['_paired_power_sum'] / stats['paired_samples']
            avg_pair_exp = stats['_paired_exp_sum'] / stats['paired_samples']
            stats['avg_expected_power_w'] = round(avg_pair_exp, 4)
            if avg_pair_exp > 0:
                rel = avg_pair_pwr / avg_pair_exp
                stats['relative_performance'] = round(rel, 4)
                stats['normalized_deficit'] = round(max(0.0, 1.0 - rel), 4)
                stats['estimated_loss_w'] = round(max(0.0, avg_pair_exp - avg_pair_pwr), 4)
        if stats['_energy_seen']:
            stats['energy_delta_wh'] = round(stats['_energy_accum'], 4)
        for k in list(stats.keys()):
            if k.startswith('_'):
                stats.pop(k, None)
    return per_panel


def _accumulate_row(stats, p, ts, max_gap_seconds):
    stats['samples'] += 1
    pwr = p.get('power_w')
    exp = p.get('expected_power_w')
    if p.get('quality') != 'valid' or not is_finite_number(pwr):
        stats['invalid_samples'] += 1
        return None
    pwr = float(pwr)
    stats['valid_samples'] += 1
    stats['_power_sum'] += pwr

    if is_finite_number(exp) and float(exp) > 0:
        stats['paired_samples'] += 1
        stats['_paired_power_sum'] += pwr
        stats['_paired_exp_sum'] += float(exp)
    else:
        stats['unpaired_samples'] += 1

    ewh = p.get('energy_wh')
    if is_finite_number(ewh) and float(ewh) >= 0:
        ewh_f = float(ewh)
        stats['_energy_seen'] = True
        prev_e = stats['_prev_energy']
        if prev_e is not None:
            if ewh_f < prev_e:
                stats['counter_resets'] += 1
                stats['_energy_accum'] += ewh_f
            else:
                stats['_energy_accum'] += (ewh_f - prev_e)
        stats['_prev_energy'] = ewh_f

    if ts is not None:
        prev_ts = stats['_prev_ts']
        if prev_ts is not None and (ts - prev_ts).total_seconds() > max_gap_seconds:
            stats['missing_intervals'] += 1
        stats['_prev_ts'] = ts
    return pwr


def summarize_energy(conn, origin='device', bucket='daily', limit=2000, sim_run_id=None, max_gap_seconds=30):
    """Compute per-panel power/energy summaries strictly partitioned by origin and simulation run."""
    if origin not in ('device', 'simulated', 'replay', 'all'):
        origin = 'device'
    if origin == 'all':
        # Never merge unrelated origins' energy counters
        return {
            'origin_filter': 'all',
            'sim_run_id': None,
            'mixed_simulation_runs': False,
            'simulation_runs_seen': [],
            'bucket': bucket,
            'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
            'by_origin': {
                orig: summarize_energy(conn, origin=orig, bucket=bucket, limit=limit, max_gap_seconds=max_gap_seconds)
                for orig in ('device', 'simulated', 'replay')
            },
            'panels': {p: _finalize_panel_map({p: _empty_panel_stats()})[p] for p in PANELS},
            'series': [],
            'note': 'origin=all partitions energy summaries under by_origin without combining counters.',
        }

    params = ['panel.telemetry', origin]
    sql = 'SELECT id, panel_id, received_at, origin, sim_run_id, payload FROM events WHERE message_type=? AND origin=?'
    if sim_run_id:
        sql += " AND COALESCE(sim_run_id, json_extract(payload, '$.sim_run_id'))=?"
        params.append(sim_run_id)
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(max(1, min(5000, int(limit))))

    rows = list(reversed(conn.execute(sql, params).fetchall()))

    per_panel = {p: _empty_panel_stats() for p in PANELS}
    by_run = {}
    buckets = {}
    sim_runs_seen = set()

    for row in rows:
        pid = row['panel_id']
        if pid not in per_panel:
            continue
        p = json.loads(row['payload'])
        run_key = row['sim_run_id'] or p.get('sim_run_id') or '_no_run_id'
        if origin == 'simulated':
            sim_runs_seen.add(run_key)
        try:
            ts = parse_utc(row['received_at'])
        except ValueError:
            ts = None

        if origin == 'simulated':
            run_map = by_run.setdefault(run_key, {pp: _empty_panel_stats() for pp in PANELS})
            pwr = _accumulate_row(run_map[pid], p, ts, max_gap_seconds)
        else:
            pwr = _accumulate_row(per_panel[pid], p, ts, max_gap_seconds)

        if pwr is not None and ts is not None:
            if bucket == 'hourly':
                key = ts.strftime('%Y-%m-%dT%H:00Z')
            elif bucket == 'weekly':
                iso = ts.isocalendar()
                key = f'{iso.year}-W{iso.week:02d}'
            elif bucket == 'monthly':
                key = ts.strftime('%Y-%m')
            else:
                key = ts.strftime('%Y-%m-%d')
            b = buckets.setdefault((key, pid), {'bucket': key, 'panel_id': pid, 'samples': 0, 'power_sum': 0.0})
            b['samples'] += 1
            b['power_sum'] += pwr

    final_by_run = {rk: _finalize_panel_map(rmap) for rk, rmap in sorted(by_run.items())}
    mixed_runs = origin == 'simulated' and not sim_run_id and len(final_by_run) > 1

    if origin == 'simulated':
        if mixed_runs:
            # Do NOT merge separate simulation runs' energy counters into top-level panels
            panels_out = {p: _finalize_panel_map({p: _empty_panel_stats()})[p] for p in PANELS}
            series_out = []
        elif len(final_by_run) == 1:
            panels_out = next(iter(final_by_run.values()))
            series_out = [
                {
                    'bucket': b['bucket'],
                    'panel_id': b['panel_id'],
                    'samples': b['samples'],
                    'avg_power_w': round(b['power_sum'] / b['samples'], 4),
                }
                for _, b in sorted(buckets.items())
            ]
        else:
            panels_out = {p: _finalize_panel_map({p: _empty_panel_stats()})[p] for p in PANELS}
            series_out = []
    else:
        panels_out = _finalize_panel_map(per_panel)
        series_out = [
            {
                'bucket': b['bucket'],
                'panel_id': b['panel_id'],
                'samples': b['samples'],
                'avg_power_w': round(b['power_sum'] / b['samples'], 4),
            }
            for _, b in sorted(buckets.items())
        ]

    return {
        'origin_filter': origin,
        'sim_run_id': sim_run_id,
        'mixed_simulation_runs': mixed_runs,
        'simulation_runs_seen': sorted(sim_runs_seen),
        'by_run': final_by_run if origin == 'simulated' else {},
        'bucket': bucket,
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'panels': panels_out,
        'series': series_out,
        'note': (
            'Relative performance and estimated loss use ONLY paired samples where both '
            'power_w and positive expected_power_w are valid. Cumulative energy_wh accounts '
            'for counter resets. Separate origins and simulation runs are never combined.'
        ),
    }
