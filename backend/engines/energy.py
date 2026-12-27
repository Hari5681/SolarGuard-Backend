"""E03 — Solar energy intelligence & normalized performance analytics.

Stage A correctness guarantees:
- Actual vs expected power ratios are computed ONLY on comparable paired samples
  where BOTH power_w and expected_power_w are valid, finite, and expected_power_w > 0.
- Cumulative energy_wh handles counter resets monotonically (never simple max - min).
- Missing intervals (gaps > max_gap_seconds) are counted explicitly.
- Separate origins and separate simulation runs are never silently mixed.
"""
import datetime as dt
import json
from backend.engines.quality import PANELS, is_finite_number, parse_utc


def summarize_energy(conn, origin='device', bucket='daily', limit=2000, sim_run_id=None, max_gap_seconds=30):
    """Compute per-panel power/energy summaries without fabricating missing values."""
    if origin not in ('device', 'simulated', 'replay', 'all'):
        origin = 'device'
    params = ['panel.telemetry']
    sql = 'SELECT id, panel_id, received_at, origin, payload FROM events WHERE message_type=?'
    if origin != 'all':
        sql += ' AND origin=?'
        params.append(origin)
    if sim_run_id:
        sql += " AND json_extract(payload, '$.sim_run_id')=?"
        params.append(sim_run_id)
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(max(1, min(5000, int(limit))))

    # Reverse into chronological order for monotonic energy & gap tracking
    rows = list(reversed(conn.execute(sql, params).fetchall()))

    per_panel = {
        p: {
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
        for p in PANELS
    }
    buckets = {}
    sim_runs_seen = set()

    for row in rows:
        pid = row['panel_id']
        if pid not in per_panel:
            continue
        p = json.loads(row['payload'])
        if row['origin'] == 'simulated' and p.get('sim_run_id'):
            sim_runs_seen.add(p['sim_run_id'])

        stats = per_panel[pid]
        stats['samples'] += 1
        pwr = p.get('power_w')
        exp = p.get('expected_power_w')
        if p.get('quality') != 'valid' or not is_finite_number(pwr):
            stats['invalid_samples'] += 1
            continue

        pwr = float(pwr)
        stats['valid_samples'] += 1
        stats['_power_sum'] += pwr

        # Paired actual-vs-expected comparison ONLY when both are valid & expected > 0
        if is_finite_number(exp) and float(exp) > 0:
            exp_f = float(exp)
            stats['paired_samples'] += 1
            stats['_paired_power_sum'] += pwr
            stats['_paired_exp_sum'] += exp_f
        else:
            stats['unpaired_samples'] += 1

        # Cumulative energy_wh with reset handling
        ewh = p.get('energy_wh')
        if is_finite_number(ewh) and float(ewh) >= 0:
            ewh_f = float(ewh)
            stats['_energy_seen'] = True
            prev_e = stats['_prev_energy']
            if prev_e is not None:
                if ewh_f < prev_e:
                    # Counter reset detected: accumulate from zero
                    stats['counter_resets'] += 1
                    stats['_energy_accum'] += ewh_f
                else:
                    stats['_energy_accum'] += (ewh_f - prev_e)
            stats['_prev_energy'] = ewh_f

        # Timestamp & missing-interval tracking
        try:
            ts = parse_utc(row['received_at'])
        except ValueError:
            continue
        prev_ts = stats['_prev_ts']
        if prev_ts is not None and (ts - prev_ts).total_seconds() > max_gap_seconds:
            stats['missing_intervals'] += 1
        stats['_prev_ts'] = ts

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

    for pid, stats in per_panel.items():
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

    series = [
        {
            'bucket': b['bucket'],
            'panel_id': b['panel_id'],
            'samples': b['samples'],
            'avg_power_w': round(b['power_sum'] / b['samples'], 4),
        }
        for _, b in sorted(buckets.items())
    ]

    mixed_runs = origin == 'simulated' and not sim_run_id and len(sim_runs_seen) > 1
    return {
        'origin_filter': origin,
        'sim_run_id': sim_run_id,
        'mixed_simulation_runs': mixed_runs,
        'simulation_runs_seen': sorted(sim_runs_seen),
        'bucket': bucket,
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'panels': per_panel,
        'series': series,
        'note': (
            'Relative performance and estimated loss use ONLY paired samples where both '
            'power_w and positive expected_power_w are valid. Cumulative energy_wh accounts '
            'for counter resets. Simulated baselines are uncalibrated.'
        ),
    }
