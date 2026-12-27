# SolarGuard AI — Frozen Shared Telemetry Protocol v0.1 (ESP32 Contract)

## Canonical Identities
- **Panels:** `SG-P01`, `SG-P02`, `SG-P03`
- **Nodes:** `SG-PANEL`, `SG-ROBOT`, `SG-HUB`, `SG-VISION`, `SG-DOCK`
- **Provenance (`data_origin`):** `device` (real hardware), `simulated` (synthetic fixtures), `replay` (historical playback)
- **Authentication:** `Authorization: Bearer <node-bound-token>` enrolled via `POST /api/v1/devices/enroll` (`data_origin='device'`). Legacy `SOLARGUARD_DEVICE_TOKEN` is rejected for `data_origin='device'`.

## Common Envelope (All Messages)
| Field | Type | Notes |
|---|---|---|
| `schema_version` | `"0.1"` | Fixed |
| `message_type` | enum | `panel.telemetry`, `panel.anomaly`, `vision.inspect.result`, `robot.status`, `dock.status`, `heartbeat`, `job.ack`, `job.result` |
| `node_id` | enum | Bound to authenticated credential |
| `boot_id` | string (1–80) | New unique ID on every ESP32 reset |
| `seq` | int ≥ 0 | Monotonic per `(origin, sim_run_id, node_id, boot_id)` |
| `source_time_utc` | ISO 8601 UTC or `null` | Required when `time_quality="synced"` |
| `time_quality` | `"synced"` \| `"unsynced"` | Explicit clock sync state |
| `source_uptime_ms` | int ≥ 0 | Monotonic `millis()` |
| `quality` | `"valid"` \| `"invalid"` \| `"stale"` \| `"unknown"` | Never silently replace missing data with `0` |
| `reason_codes` | string[] | Diagnostics (e.g. `SENSOR_DISCONNECTED`) |
| `data_origin` | `"device"` \| `"simulated"` \| `"replay"` | Bound to credential |

## ESP32 Synthetic Example (`panel.telemetry`)
```json
{
  "schema_version": "0.1",
  "message_type": "panel.telemetry",
  "node_id": "SG-PANEL",
  "boot_id": "esp32-boot-0001",
  "seq": 12,
  "source_time_utc": "2026-12-27T12:00:00Z",
  "time_quality": "synced",
  "source_uptime_ms": 120000,
  "quality": "valid",
  "reason_codes": [],
  "data_origin": "device",
  "panel_id": "SG-P02",
  "voltage_v": 5.20,
  "current_a": 1.05,
  "power_w": 5.46,
  "energy_wh": 1.82,
  "panel_temp_c": 34.2,
  "reference_light_value": 0.84,
  "reference_light_unit": "relative_uncalibrated",
  "expected_power_w": 10.0,
  "relative_performance": 0.546,
  "calibration_id": "UNSET-BENCH-CAL"
}
```
## Connectivity Loss & Actuation Safety
- Hub marks nodes `online` (≤ 20 s), `stale` (20–60 s), `offline` (> 60 s).
- On link loss, ESP32 nodes must rely on local hardware watchdogs and independent safety interlocks.
- `POST /api/v1/command` is **always 403 `HARDWARE_ACTUATION_DISABLED`**.
