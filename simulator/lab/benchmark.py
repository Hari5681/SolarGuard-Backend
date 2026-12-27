"""Stage C — Fair paired cleaning-policy benchmark engine & JSON/CSV/Markdown reporting.

IMPORTANT:
- Evaluates `no_clean`, `fixed_schedule`, `electrical_threshold`, and `evidence_gated`
  over identical starting configurations, scenarios, and independent random streams.
- All results are SYNTHETIC / UNCALIBRATED and must NEVER be presented as physical
  hardware performance or real trained-model accuracy.
"""
import csv
import datetime as dt
import io

from backend.security import csv_safe
from simulator.lab.policies import POLICY_REGISTRY
from simulator.lab.runner import SimulationRunner

DEFAULT_POLICIES = tuple(POLICY_REGISTRY.keys())
DEFAULT_SCENARIOS = (
    'healthy', 'cloud_cover', 'gradual_dust', 'shading',
    'conflicting_evidence', 'mixed_faults', 'low_battery',
    'emergency_stop', 'wrong_panel', 'failed_docking',
    'missing_ack', 'long_gradual_dust', 'long_mixed_soiling_and_shade',
)


def run_benchmark(scenarios=None, seeds=(11, 22, 33), policies=None, step_seconds=10.0):
    """Run paired experiments across scenarios, seeds, and policies with consistent energy accounting."""
    selected_scenarios = list(scenarios or DEFAULT_SCENARIOS)
    selected_policies = list(policies or DEFAULT_POLICIES)
    if 'no_clean' not in selected_policies:
        selected_policies = ['no_clean'] + selected_policies

    rows = []
    for scenario in selected_scenarios:
        for seed in seeds:
            # Always run no_clean baseline for the exact same (scenario, seed)
            base_runner = SimulationRunner(scenario=scenario, seed=seed, step_seconds=step_seconds, policy_name='no_clean')
            base_res = base_runner.run_all()
            base_wh = base_res['total_generated_wh']
            for pname in selected_policies:
                if pname == 'no_clean':
                    res = dict(base_res)
                else:
                    r = SimulationRunner(scenario=scenario, seed=seed, step_seconds=step_seconds, policy_name=pname)
                    res = r.run_all()
                recovered_wh = round(res['total_generated_wh'] - base_wh, 6)
                net_wh = round(recovered_wh - res['robot_energy_wh'], 6)
                rows.append({
                    'scenario': scenario,
                    'seed': int(seed),
                    'policy': pname,
                    'total_generated_wh': res['total_generated_wh'],
                    'baseline_no_clean_wh': base_wh,
                    'recovered_energy_wh': recovered_wh,
                    'robot_energy_wh': res['robot_energy_wh'],
                    'net_energy_wh': net_wh,
                    'inspection_count': res['inspection_count'],
                    'cleaning_count': res['cleaning_count'],
                    'false_dispatches': res['false_dispatches'],
                    'cleanable_episodes': res['cleanable_episodes'],
                    'cleanable_panels': res['cleanable_panels'],
                    'missed_cleanable_episodes': res['missed_cleanable_episodes'],
                    'missed_cleanable_panels': res['missed_cleanable_panels'],
                    'missed_cleanable_events': res['missed_cleanable_events'],
                    'abstentions': res['abstentions'],
                    'blocked_safety': res['blocked_safety'],
                    'mission_successes': res['mission_successes'],
                    'failed_docking': res['failed_docking'],
                    'maintenance_escalations': res['maintenance_escalations'],
                    'avg_decision_latency_ticks': res['avg_decision_latency_ticks'],
                })

    # Aggregate summary per policy
    aggregates = {}
    for pname in selected_policies:
        sub = [x for x in rows if x['policy'] == pname]
        n = max(1, len(sub))
        aggregates[pname] = {
            'runs': len(sub),
            'sum_recovered_wh': round(sum(x['recovered_energy_wh'] for x in sub), 6),
            'sum_robot_energy_wh': round(sum(x['robot_energy_wh'] for x in sub), 6),
            'sum_net_energy_wh': round(sum(x['net_energy_wh'] for x in sub), 6),
            'total_inspections': sum(x['inspection_count'] for x in sub),
            'total_cleanings': sum(x['cleaning_count'] for x in sub),
            'total_false_dispatches': sum(x['false_dispatches'] for x in sub),
            'total_missed_cleanable': sum(x['missed_cleanable_events'] for x in sub),
            'total_abstentions': sum(x['abstentions'] for x in sub),
            'total_mission_successes': sum(x['mission_successes'] for x in sub),
            'total_failed_docking': sum(x['failed_docking'] for x in sub),
            'total_escalations': sum(x['maintenance_escalations'] for x in sub),
            'mean_net_energy_wh': round(sum(x['net_energy_wh'] for x in sub) / n, 6),
        }

    return {
        'benchmark_version': '2.0',
        'generated_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'data_origin': 'simulated',
        'calibrated': False,
        'assumptions': {
            'energy_accounting_boundary': 'sum(panel_generated_wh) - baseline_no_clean_wh - robot_energy_wh',
            'step_seconds': step_seconds,
            'nominal_panel_power_w': 10.0,
            'robot_energy_per_mission_wh': 3.2,
            'cleaning_soiling_effectiveness': 0.90,
            'seeds': list(seeds),
            'scenarios': selected_scenarios,
            'policies': selected_policies,
        },
        'aggregates': aggregates,
        'rows': rows,
        'disclaimer': (
            'Synthetic uncalibrated simulation benchmark only. Do NOT report as physical '
            'hardware performance, field energy savings, or trained AI model accuracy.'
        ),
    }


def benchmark_to_csv(report):
    cols = [
        'scenario', 'seed', 'policy', 'total_generated_wh', 'baseline_no_clean_wh',
        'recovered_energy_wh', 'robot_energy_wh', 'net_energy_wh',
        'inspection_count', 'cleaning_count', 'false_dispatches',
        'cleanable_episodes', 'cleanable_panels', 'missed_cleanable_episodes', 'missed_cleanable_panels',
        'missed_cleanable_events',
        'abstentions', 'blocked_safety', 'mission_successes', 'failed_docking',
        'maintenance_escalations', 'avg_decision_latency_ticks',
    ]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(cols)
    for row in report.get('rows', []):
        writer.writerow([csv_safe(row.get(c)) for c in cols])
    return buf.getvalue().encode('utf-8-sig')


def benchmark_to_markdown(report):
    lines = [
        '# SolarGuard AI — Synthetic Policy Benchmark Summary',
        '',
        f'Generated: {report["generated_at"]} | Origin: `simulated` | Calibrated: `False`',
        '',
        f'> {report["disclaimer"]}',
        '',
        '| Policy | Runs | Cleanings | False Dispatches | Missed Cleanable | Abstentions | Recovered (Wh) | Robot (Wh) | Net (Wh) |',
        '|---|---|---|---|---|---|---|---|---|',
    ]
    for pname, agg in report.get('aggregates', {}).items():
        lines.append(
            f'| `{pname}` | {agg["runs"]} | {agg["total_cleanings"]} | {agg["total_false_dispatches"]} '
            f'| {agg["total_missed_cleanable"]} | {agg["total_abstentions"]} '
            f'| {agg["sum_recovered_wh"]:.4f} | {agg["sum_robot_energy_wh"]:.4f} | {agg["sum_net_energy_wh"]:.4f} |'
        )
    lines.append('')
    lines.append(f'Energy accounting boundary: `{report["assumptions"]["energy_accounting_boundary"]}`')
    return '\n'.join(lines) + '\n'
