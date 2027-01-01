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
## Phase 02 `SG-ROBOT` Telemetry Extension (`robot.status`, Envelope v0.1)
Optional Phase 02 sensor fields validated strictly by `backend/engines/quality.py` (`_validate_robot`):

| Field | Type | Validation / Honesty Rule |
|---|---|---|
| `state` | string (1–40) or `null` | e.g. `bench_standby`, `obstacle_hold`, `tilt_hold`, `sensor_fault` |
| `distance_cm` | number (`0.0–500.0`) or `null` | HC-SR04 distance in cm; **must be `null`** when `hcsr04_ok=false` |
| `roll_deg` | number (`-180.0–180.0`) or `null` | MPU6050 roll in degrees; **must be `null`** when `mpu6050_ok=false` |
| `pitch_deg` | number (`-180.0–180.0`) or `null` | MPU6050 pitch in degrees; **must be `null`** when `mpu6050_ok=false` |
| `mpu6050_ok` | bool or `null` | `false` forces `roll_deg=null`, `pitch_deg=null`, `quality != "valid"` |
| `hcsr04_ok` | bool or `null` | `false` forces `distance_cm=null`, `quality != "valid"` |
| `obstacle` | bool or `null` | Canonical obstacle flag; `null` when ultrasonic sensor is unavailable |
| `obstacle_warning` | bool or `null` | Must match `obstacle` when both are non-null |
| `tilt_warning` | bool or `null` | `true` when `|roll_deg|` or `|pitch_deg|` exceeds threshold; `null` when IMU unavailable |
| `sensor_fault` | bool or `null` | `true` forbids `quality="valid"` |
| `led_green_on` | bool or `null` | Local GPIO25 green LED state |
| `buzzer_active` | bool or `null` | Local GPIO26 buzzer active state |
| `motor_control_enabled` | `false` or `null` | `true` is **rejected** (`422`); TB6612FNG not installed |

```json
{
  "schema_version": "0.1",
  "message_type": "robot.status",
  "node_id": "SG-ROBOT",
  "boot_id": "sg-robot-00a1b2c3d4e5f607",
  "seq": 14,
  "source_time_utc": null,
  "time_quality": "unsynced",
  "source_uptime_ms": 28000,
  "quality": "valid",
  "reason_codes": ["MOTORS_DISABLED"],
  "data_origin": "device",
  "state": "bench_standby",
  "target_panel": null,
  "battery_soc": null,
  "position_valid": false,
  "obstacle": false,
  "obstacle_warning": false,
  "tilt_warning": false,
  "stop_active": true,
  "sensor_fault": false,
  "mpu6050_ok": true,
  "hcsr04_ok": true,
  "distance_cm": 48.5,
  "roll_deg": 1.2,
  "pitch_deg": -0.8,
  "led_green_on": true,
  "buzzer_active": false,
  "motor_control_enabled": false
}
```
Use `python -m backend.gateway` (see [LAN_GATEWAY.md](LAN_GATEWAY.md)) to accept `POST /api/v1/ingest` from a private LAN without changing `backend.server`'s localhost-only bind.

## Connectivity Loss & Actuation Safety
- Hub marks nodes `online` (≤ 20 s), `stale` (20–60 s), `offline` (> 60 s).
- On link loss, ESP32 nodes must rely on local hardware watchdogs and independent safety interlocks.
- `POST /api/v1/command` is **always 403 `HARDWARE_ACTUATION_DISABLED`**.


## v0.6 Warehouse Alert & Notification Protocol (REST)

See `protocol/warehouse_alert_protocol.json` for the complete machine-readable contract.

- **Architecture decision:** Continue using **HTTP REST polling/ACK** instead of adding an MQTT broker for the three-ESP32 prototype (Phase 01: `SG-PANEL`, Phase 02: `SG-ROBOT`, Phase 03: `SG-DOCK`).
- **Offline voice playback:** Runs on the local backend computer via Windows `System.Speech.Synthesis.SpeechSynthesizer` (no MP3 files, no cloud APIs, configurable volume `0-100`, non-blocking priority queue). ESP32 onboard audio output is deferred pending speaker/amplifier electrical review.
- **Safety isolation:**
  - `GET /api/v1/warehouse/alert-state` forces `origin='device'` for enrolled real-device ESP32 tokens so simulated faults can **never** trigger a real warehouse alarm.
  - Simulated alerts always return `hardware_alarm_allowed: false` and `buzzer_pattern: "off"`.
- **Hardware-only tests still pending physical build:**
  - Actual ESP32 Wi-Fi reconnect & power-loss behavior across Phases 01/02/03.
  - Physical RGB LED, buzzer drive circuit, and SSD1306 OLED rendering.
  - Physical robot navigation, emergency-stop interlock, and warehouse charging contacts.
