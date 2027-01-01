"""Repeatable simulation runner for SolarGuard v0.6 intelligent warehouse alerts.

Exercises all 9 alert conditions, duplicate suppression, priority preemption,
acknowledgement, device disconnect -> reconnect recovery, and strict real vs
simulated alarm isolation without touching physical hardware or speakers.
"""
import datetime as dt

from backend.engines.alerts import ALERT_CONDITIONS, AlertManager
from backend.engines.quality import assess_connectivity


def run_alert_scenarios(sim_run_id='SIM-ALERTS-1'):
    """Run deterministic simulated alert lifecycle scenarios and return a structured report."""
    spoken_capture = []

    def dry_speaker(text, volume=80):
        spoken_capture.append({'text': text, 'volume': volume})
        return {'ok': True, 'backend': 'dry_run'}

    mgr = AlertManager(speaker_fn=dry_speaker, voice_enabled=True, volume=70, auto_start_worker=False)
    results = {}

    # 1. All 9 conditions emitted under simulated origin
    emitted = {}
    for cond in ALERT_CONDITIONS:
        res = mgr.emit(cond, panel_id='SG-P02', data_origin='simulated', sim_run_id=sim_run_id)
        emitted[cond] = {
            'suppressed': res['suppressed'],
            'hardware_alarm_allowed': res['alert']['hardware_alarm_allowed'],
            'led_color': res['alert']['led_color'],
            'led_pattern': res['alert']['led_pattern'],
            'buzzer_preview': res['alert']['buzzer_pattern'],
            'priority': res['alert']['priority'],
        }
    results['all_9_conditions'] = {
        'count': len(emitted),
        'all_hw_alarms_blocked': all(not v['hardware_alarm_allowed'] for v in emitted.values()),
        'conditions': emitted,
    }

    # 2. Duplicate suppression within cooldown
    dup = mgr.emit('verified_soiling', panel_id='SG-P02', data_origin='simulated', sim_run_id=sim_run_id)
    results['duplicate_suppression'] = {'suppressed': dup['suppressed'], 'reason': dup.get('reason')}

    # 3. Priority preemption: top of heap must be critical_fault (-10)
    top_priority = -mgr._heap[0][0] if mgr._heap else None
    wh_sim = mgr.current_warehouse_state(origin='simulated')
    results['priority_preemption'] = {
        'top_queue_priority': top_priority,
        'active_condition': wh_sim['condition'],
        'real_buzzer_pattern': wh_sim['buzzer_pattern'],
        'preview_buzzer_pattern': wh_sim['buzzer_preview'],
    }

    # 4. Real-device warehouse state stays isolated & normal
    wh_real = mgr.current_warehouse_state(origin='device')
    results['origin_isolation'] = {
        'device_condition': wh_real['condition'],
        'device_alert_id': wh_real['alert_id'],
    }

    # 5. Acknowledgement clears critical top alert without touching device origin
    acked = mgr.acknowledge(wh_sim['alert_id'], actor='sim-operator')
    wh_after_ack = mgr.current_warehouse_state(origin='simulated')
    results['acknowledgement'] = {
        'acked_id': acked['alert_id'] if acked else None,
        'acknowledged': bool(acked and acked['acknowledged']),
        'next_active_condition': wh_after_ack['condition'],
    }

    # 6. Device disconnect -> reconnect recovery check using assess_connectivity()
    now = dt.datetime.now(dt.timezone.utc)
    stale_ts = (now - dt.timedelta(seconds=90)).isoformat(timespec='seconds')
    fresh_ts = (now - dt.timedelta(seconds=2)).isoformat(timespec='seconds')
    offline_state = assess_connectivity(stale_ts, now_dt=now)
    online_state = assess_connectivity(fresh_ts, now_dt=now)
    if offline_state['status'] in ('stale', 'offline'):
        mgr.emit('device_offline', panel_id='SG-P01', data_origin='simulated', sim_run_id=sim_run_id, force=True)
    if online_state['status'] == 'online':
        mgr.emit('normal', panel_id='SG-P01', data_origin='simulated', sim_run_id=sim_run_id, force=True)
    results['reconnect_recovery'] = {
        'before_status': offline_state['status'],
        'after_status': online_state['status'],
        'recovered': online_state['status'] == 'online',
    }

    return {
        'sim_run_id': sim_run_id,
        'ok': (
            results['all_9_conditions']['count'] == 9
            and results['all_9_conditions']['all_hw_alarms_blocked']
            and results['duplicate_suppression']['suppressed']
            and results['priority_preemption']['top_queue_priority'] == 10
            and results['priority_preemption']['real_buzzer_pattern'] == 'off'
            and results['origin_isolation']['device_condition'] == 'normal'
            and results['acknowledgement']['acknowledged']
            and results['reconnect_recovery']['recovered']
        ),
        'results': results,
    }


if __name__ == '__main__':
    import json
    print(json.dumps(run_alert_scenarios(), indent=2))
