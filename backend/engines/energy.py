"""E03 — Solar energy intelligence & normalized performance analytics."""
import datetime as dt
import json
from backend.engines.quality import PANELS, parse_utc


def summarize_energy(conn, origin='device', bucket='daily', limit=2000):
    """Compute per-panel power/energy summaries without fabricating missing values.

    `origin` restricts provenance strictly (`device`, `simulated`, `replay`, or `all`).
    """
    params = ['panel.telemetry']
    sql = 'SELECT panel_id, received_at, origin, payload FROM events WHERE message_type=?'
    if origin and origin != 'all':
        sql += ' AND origin=?'
        params.append(origin)
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(max(1, min(5000, int(limit))))

    rows = conn.execute(sql, params).fetchall()
    per_panel = {p: {'samples': 0, 'valid_samples': 0, 'power_sum': 0.0, 'expected_sum': 0.0,
                     'expected_count': 0, 'max_energy_wh': None, 'min_energy_wh': None,
                     'avg_power_w': None, 'avg_expected_power_w': None,
                     'relative_performance': None, 'normalized_deficit': None,
                     'estimated_loss_w': None} for p in PANELS}
    buckets = {}

    for row in rows:
        pid = row['panel_id']
        if pid not in per_panel:
            continue
        p = json.loads(row['payload'])
        stats = per_panel[pid]
        stats['samples'] += 1
        if p.get('quality') != 'valid' or p.get('power_w') is None:
            continue
        stats['valid_samples'] += 1
        stats['power_sum'] += float(p['power_w'])
        if p.get('expected_power_w') is not None and p['expected_power_w'] > 0:
            stats['expected_sum'] += float(p['expected_power_w'])
            stats['expected_count'] += 1
        ewh = p.get('energy_wh')
        if ewh is not None:
            ewh = float(ewh)
            stats['min_energy_wh'] = ewh if stats['min_energy_wh'] is None else min(stats['min_energy_wh'], ewh)
            stats['max_energy_wh'] = ewh if stats['max_energy_wh'] is None else max(stats['max_energy_wh'], ewh)

        try:
            ts = parse_utc(row['received_at'])
        except ValueError:
            continue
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
        b['power_sum'] += float(p['power_w'])

    for pid, stats in per_panel.items():
        if stats['valid_samples'] > 0:
            stats['avg_power_w'] = round(stats['power_sum'] / stats['valid_samples'], 4)
        if stats['expected_count'] > 0:
            avg_exp = stats['expected_sum'] / stats['expected_count']
            stats['avg_expected_power_w'] = round(avg_exp, 4)
            if avg_exp > 0 and stats['avg_power_w'] is not None:
                rel = stats['avg_power_w'] / avg_exp
                stats['relative_performance'] = round(rel, 4)
                stats['normalized_deficit'] = round(max(0.0, 1.0 - rel), 4)
                stats['estimated_loss_w'] = round(max(0.0, avg_exp - stats['avg_power_w']), 4)
        stats.pop('power_sum', None)
        stats.pop('expected_sum', None)
        stats.pop('expected_count', None)

    series = [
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
        'bucket': bucket,
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'panels': per_panel,
        'series': series,
        'note': (
            'Relative performance and estimated loss are computed only when expected_power_w '
            'is present and positive; simulated baselines are uncalibrated.'
        ),
    }
