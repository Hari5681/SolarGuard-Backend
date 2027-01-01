"""E06/E07/E08 — Explainable multimodal AI evidence-fusion engine.

Stage A trust policy:
- Combines electrical evidence, TRUSTED vision evidence, data quality, common-cause
  irradiance drops, and critical fault interlocks.
- Arbitrary inline vision metadata is NEVER trusted as confirmed inspection evidence.
- Trusted vision evidence requires stored evidence verified by either an evaluated
  registered model OR an explicit human inspection record.
- AI recommends an action; it NEVER directly issues physical motor or charging commands.
"""
import datetime as dt
import json
import uuid

FUSION_VERSION = 'fusion-rules-v1.4'

RECOMMENDATION_LABELS = {
    'monitor': 'Continue monitoring',
    'investigate_irradiance': 'Continue monitoring',
    'sensor_investigation': 'Request inspection',
    'unknown_no_dispatch': 'Request inspection',
    'reinspection_required': 'Request inspection',
    'cleaning_candidate': 'Recommend cleaning',
    'investigate_shading': 'Investigate shading',
    'manual_electrical_inspection': 'Investigate electrical faults',
    'manual_inspection': 'Request manual maintenance',
    'manual_damage_inspection': 'Request manual maintenance',
    'immediate_alarm_inhibit': 'Raise a critical safety alert',
}

MAINTENANCE_GUIDANCE = {
    'normal': [
        'No intervention required; keep scheduled monitoring active.',
    ],
    'critical_safety_fault': [
        'Keep robot movement and charging disabled.',
        'Inspect the active critical fault before clearing or restarting.',
    ],
    'sensor_or_data_issue': [
        'Check sensor wiring, voltage divider levels, and communication freshness.',
        'Do not dispatch cleaning based on stale or invalid telemetry.',
    ],
    'environmental_drop': [
        'Verify ambient cloud cover or obstruction over the reference light sensor.',
        'Wait for stable irradiance before re-evaluating individual panels.',
    ],
    'post_clean_unresolved': [
        'Do not trigger another cleaning pass on the same panel.',
        'Inspect connectors, load resistance, shading, or cell degradation manually.',
    ],
    'unknown_insufficient_evidence': [
        'Capture a fresh, well-lit ROI image of the affected panel.',
        'Record a manual inspection label before deciding on cleaning.',
    ],
    'confirmed_visible_soiling': [
        'Confirm dry surface conditions and safe robot battery reserve.',
        'Queue supervised cleaning pass (physical motor actuation remains disabled in prototype).',
        'Verify post-clean recovery under comparable light and temperature.',
    ],
    'partial_shading': [
        'Identify external shade sources (poles, foliage, nearby structures).',
        'Do not clean a shaded panel unless visible soiling is also confirmed.',
    ],
    'obstruction_or_debris': [
        'Clear physical debris manually before any robotic pass.',
        'Inspect panel glass for scratches or edge seal damage.',
    ],
    'visible_damage': [
        'Inhibit cleaning immediately to avoid worsening surface cracks.',
        'Isolate electrical inspection and schedule panel replacement review.',
    ],
    'electrical_anomaly_clean_surface': [
        'Do not dispatch cleaning robot — surface appears visually clean.',
        'Test open-circuit voltage, current sensor calibration, connectors, and load.',
    ],
}


def fuse_evidence(panel_id, electrical_status, vision_event=None, data_quality='valid',
                  common_cause=False, critical_fault=False, data_origin='device',
                  event_id=None, vision_trusted=True, vision_trust_reason=None,
                  recent_fault_count=0, last_clean_failed=False):
    """Apply the SolarGuard evidence fusion matrix with strict trust gating & abstention."""
    vision_class = (vision_event or {}).get('class', 'unknown')
    vision_quality = (vision_event or {}).get('quality', 'unknown')
    model_version = (vision_event or {}).get('model_version')
    evidence_refs = []
    if event_id:
        evidence_refs.append(event_id)
    if (vision_event or {}).get('evidence_id'):
        evidence_refs.append(vision_event['evidence_id'])

    reason_codes = []
    if not vision_trusted:
        reason_codes.append(vision_trust_reason or 'UNTRUSTED_VISION_EVIDENCE')
        vision_quality = 'unknown'
        vision_class = 'unknown'

    if critical_fault:
        decision = ('critical_safety_fault', 'low', 'critical', 'immediate_alarm_inhibit',
                    'Active critical fault inhibits any automated cleaning recommendation.')
    elif data_quality != 'valid':
        decision = ('sensor_or_data_issue', 'high', 'warning', 'sensor_investigation',
                    f'Telemetry quality is {data_quality}; cannot trust readings for cleaning.')
    elif common_cause:
        decision = ('environmental_drop', 'medium', 'info', 'investigate_irradiance',
                    'All panels dropped simultaneously; investigate shared cloud/light condition.')
    elif electrical_status == 'normal' and vision_class in ('apparently_clean', 'unknown'):
        decision = ('normal', 'low', 'info', 'monitor',
                    'Electrical output is within expected range.')
    elif electrical_status == 'persistent_anomaly':
        if last_clean_failed:
            decision = ('post_clean_unresolved', 'medium', 'warning', 'manual_inspection',
                        'Previous cleaning did not resolve deficit; escalate instead of re-cleaning.')
        elif not vision_trusted or vision_quality != 'valid' or vision_class == 'unknown':
            extra = f' Trust check: {vision_trust_reason}.' if vision_trust_reason else ''
            act = 'reinspection_required' if recent_fault_count >= 2 else 'unknown_no_dispatch'
            decision = ('unknown_insufficient_evidence', 'high', 'warning', act,
                        f'Vision evidence is unavailable/unreliable (quality={vision_quality}, class={vision_class}).{extra}')
        elif vision_class == 'visible_soiling':
            decision = ('confirmed_visible_soiling', 'medium', 'warning', 'cleaning_candidate',
                        'Persistent electrical deficit corroborated by trusted visible soiling evidence.')
        elif vision_class in ('shade', 'shading'):
            decision = ('partial_shading', 'medium', 'warning', 'investigate_shading',
                        'Persistent deficit appears consistent with shading; cleaning not indicated.')
        elif vision_class in ('obstruction', 'visible_debris'):
            decision = ('obstruction_or_debris', 'medium', 'warning', 'manual_inspection',
                        'Visible obstruction/debris detected; manual clearance required.')
        elif vision_class == 'visible_damage':
            decision = ('visible_damage', 'low', 'critical', 'manual_damage_inspection',
                        'Visible surface damage detected; inhibit cleaning and inspect manually.')
        elif vision_class == 'apparently_clean':
            decision = ('electrical_anomaly_clean_surface', 'medium', 'warning', 'manual_electrical_inspection',
                        'Surface appears clean despite electrical deficit; inspect wiring/load/module.')
        else:
            decision = ('unknown_insufficient_evidence', 'high', 'warning', 'unknown_no_dispatch',
                        'Unrecognized vision class.')
    else:
        decision = ('unknown_insufficient_evidence', 'high', 'info', 'monitor',
                    f'Electrical status is {electrical_status}; continue monitoring.')

    category, uncertainty, severity, action, reason = decision
    conf_note = (
        'High uncertainty: abstained from automated cleaning recommendation.'
        if uncertainty == 'high'
        else 'Trusted human-reviewed or evaluated evidence corroborated with electrical rules.'
        if vision_trusted and vision_quality == 'valid'
        else 'Rule-based diagnostic summary without calibrated probability score.'
    )
    return {
        'decision_id': 'DEC-' + uuid.uuid4().hex[:16],
        'panel_id': panel_id,
        'event_id': event_id,
        'detector_version': FUSION_VERSION,
        'model_version': model_version,
        'vision_trusted': bool(vision_trusted),
        'reason_codes': reason_codes,
        'fault_category': category,
        'uncertainty': uncertainty,
        'confidence_note': conf_note,
        'severity': severity,
        'recommended_action': action,
        'recommendation_label': RECOMMENDATION_LABELS.get(action, 'Request inspection'),
        'maintenance_steps': list(MAINTENANCE_GUIDANCE.get(category, ['Inspect panel manually.'])),
        'evidence_summary': f'electrical={electrical_status}, quality={data_quality}, vision={vision_class} (trusted={bool(vision_trusted)})',
        'reason': reason,
        'evidence_refs': evidence_refs,
        'data_origin': data_origin,
        'physical_actuation_authorized': False,
        'created_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
    }


def record_decision(conn, decision):
    """Persist an explainable fusion decision to SQLite."""
    conn.execute(
        'INSERT INTO ai_decisions(decision_id,panel_id,event_id,detector_version,model_version,'
        'fault_category,uncertainty,severity,recommended_action,reason,evidence_json,data_origin,created_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            decision['decision_id'], decision['panel_id'], decision['event_id'],
            decision['detector_version'], decision['model_version'], decision['fault_category'],
            decision['uncertainty'], decision['severity'], decision['recommended_action'],
            decision['reason'], json.dumps(decision['evidence_refs']), decision['data_origin'],
            decision['created_at'],
        ),
    )
    return decision
