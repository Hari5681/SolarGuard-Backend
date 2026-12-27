# Local protocol mapping to canonical SolarGuard v0.1

Keep `00_Project_Master/INTERFACE_CONTRACT.md` authoritative for all workstreams. This software-specific adapter chooses REST ingestion at `POST /api/v1/ingest`; a future ESP32 or MQTT bridge must send the **same** JSON envelope. No new independent device protocol should be invented.

Identities: `SG-P01`, `SG-P02`, `SG-P03`; nodes `SG-PANEL`, `SG-ROBOT`, `SG-HUB`, `SG-VISION`, `SG-DOCK`.

Envelope: `schema_version: "0.1"`, `message_type`, `node_id`, `boot_id`, `seq`, `source_time_utc` (timezone-aware ISO UTC or null), `time_quality`, `source_uptime_ms`, `quality`, `reason_codes`, and `panel_id` for panel/vision messages. Implementation adds explicit `data_origin: simulated|device|replay` to label provenance; reconcile this extension with all controllers before a final v0.2 freeze. Hub stamps separate receipt time and deduplicates (node_id, boot_id, seq).

Event payloads:
- `panel.telemetry`: voltage_v, current_a, power_w, energy_wh, panel_temp_c, expected_power_w, relative_performance, reference_light_value, reference_light_unit, calibration_id.
- `panel.anomaly`: fault_id, event_id, fault_code, severity (info/warning/critical).
- `vision.inspect.result`: event_id, class (visible_soiling/shade/obstruction/visible_damage/apparently_clean/unknown), score nullable, model_version nullable, quality, evidence_id.
- `robot.status`: state, target_panel, battery_soc nullable, position_valid, safety_state.
- `dock.status`: contact_confirmed, charge_allowed, charger_status.

Reject incompatible versions, unknown IDs, missing fields, NaN/Infinity, inconsistent V*I/power, and invalid timestamps. Unavailable values must be null, not zero. Quality/staleness and calibration must be visible to users.

REST initial endpoints:
`GET /api/v1/status`, `GET /api/v1/history`, `GET /api/v1/export.csv`, `POST /api/v1/ingest`, `POST /api/v1/fault/state`, `POST /api/v1/maintenance`, and `POST /api/v1/command` (always 403 while hardware actuation is disabled).

Security limitations: localhost bearer-token demo is not production authentication; device identity/sequence binding, trusted clock window, replay controls, user roles, TLS, audit, and safe command acknowledgments remain required before real hardware.

Emergency stop must be independent of web/AI/network, and uncertain vision never issues cleaning. Critical alarms trigger independently of count; warning escalation candidate is >3 *unique unresolved warning faults*, not repeated samples. Ack is not resolution.

PWA caches only static shell. Lost gateway = OFFLINE, never pretend old data is live.

## Backend closed-loop fixture extension
Optional `sim_run_id` (SIM- prefix) isolates repeat runs. Only simulated, synced fixture messages can result in a synthetic job. `config_rev=SIM-LAYOUT-1`, synthetic load/calibration/ROI and evidence identities tie verification to the requested panel. Producer/type binding applies to existing types; fixture events also check clock age and out-of-order sequence per boot. Job acknowledgement uses job_id, panel_id, status, interlock_status; status/result messages reference the same job ID, with separate cleaning and dock outcomes. GET /api/v1/sim/jobs (device bearer) exposes queue projections and audit; operator GET /api/v1/status exposes the same simulation state for display. This does not change the canonical hardware transport or approve a new real message schema. See CLIENT_DEVELOPMENT.md for policy and explicit limitations.
