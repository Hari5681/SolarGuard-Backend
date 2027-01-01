# SolarGuard AI — Authenticated Local LAN Device Gateway

`backend.server` intentionally refuses non-loopback binds (`127.0.0.1`, `localhost`, `::1` only).
To receive real ESP32 telemetry over a trusted local Wi-Fi network **without** exposing the
development server, operator login, admin APIs, or simulation routes, run `backend.gateway` as a
separate minimal reverse-gateway process.

## What `backend.gateway` exposes
- `GET /api/v1/health` — minimal readiness JSON (`status`, `gateway`, `hardware_actuation_enabled: false`).
- `POST /api/v1/ingest` — authenticated real-device telemetry forwarding ONLY.

All other endpoints (`/api/v1/command`, `/api/v1/status`, `/api/v1/auth/login`, `/api/v1/users`,
`/api/v1/devices/*`, `/api/v1/simulation/*`, `/api/v1/export.csv`, etc.) return `404`.

## Reused backend security & storage
- Forwards the exact `Authorization: Bearer <token>` header to `http://127.0.0.1:8765/api/v1/ingest`.
- `backend.server` performs authoritative SHA-256 credential lookup (`device_credentials`), node-ID
  binding (`SG-ROBOT`), `data_origin='device'` enforcement, payload validation, monotonic sequence
  checks, `security_audit` logging, and SQLite WAL persistence.
- `backend.gateway` reuses `backend.security.RateLimiter` and `hash_token` at the edge (default:
  120 req/min per client IP, 60 req/min per token digest).
- Rejects wildcard (`0.0.0.0`, `::`) and public bind addresses, non-private client IPs, non-loopback
  upstream URLs (anti-SSRF), `data_origin` other than `'device'`, `sim_run_id`, and oversized JSON
  (`> 16384` bytes).

## Step 1 — Start the localhost-only backend
```powershell
$env:SOLARGUARD_TOKEN = '<long-random-operator-secret>'
$env:SOLARGUARD_DEVICE_TOKEN = '<different-long-random-sim-secret>'
python -m backend.server
```

## Step 2 — Enroll a dedicated `SG-ROBOT` credential
```powershell
$headers = @{ Authorization = "Bearer $env:SOLARGUARD_TOKEN"; 'Content-Type' = 'application/json' }
$body = @{ node_id = 'SG-ROBOT'; data_origin = 'device'; device_class = 'esp32'; capabilities = @('mpu6050','hcsr04','led_green','buzzer') } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8765/api/v1/devices/enroll -Headers $headers -Body $body
```
Save the returned `sgd_...` token directly into the excluded local firmware header
`03_ESP32_Firmware/Robot/SG_ROBOT_Telemetry/config.local.h`. Never commit tokens or reuse
`SOLARGUARD_DEVICE_TOKEN`.

## Step 3 — Start the LAN gateway

### Preferred: TLS enabled (with local lab CA / certificate)
```powershell
$env:SOLARGUARD_GATEWAY_BIND = '192.168.1.50'   # replace with laptop private LAN IPv4
$env:SOLARGUARD_GATEWAY_PORT = '8766'
$env:SOLARGUARD_GATEWAY_ALLOWED_NODES = 'SG-ROBOT'
$env:SOLARGUARD_GATEWAY_TLS_CERT = '<path-to-server-cert.pem>'
$env:SOLARGUARD_GATEWAY_TLS_KEY = '<path-to-server-key.pem>'
python -m backend.gateway
```
Pin the corresponding CA certificate in `SG_TLS_CA_CERT` inside `config.local.h` on the ESP32.

### Lab bench fallback: plain HTTP (explicit opt-in required)
Plain HTTP is refused by default on non-loopback binds. On an isolated, password-protected lab
Wi-Fi hotspot only, you can explicitly opt in:
```powershell
$env:SOLARGUARD_GATEWAY_BIND = '192.168.137.1'  # example Windows Mobile Hotspot IPv4
$env:SOLARGUARD_GATEWAY_ALLOWED_NODES = 'SG-ROBOT'
$env:SOLARGUARD_GATEWAY_ALLOW_PLAIN_HTTP = '1'
python -m backend.gateway
```
> **Security limitation:** In plain HTTP mode, the `SG-ROBOT` bearer token and sensor telemetry are
> transmitted unencrypted across the local Wi-Fi link. Do not use plain HTTP on public, campus, or
> shared Wi-Fi networks; rotate the `SG-ROBOT` credential after bench testing or enable TLS.

## Windows Firewall (least privilege)
Allow inbound TCP port `8766` only on the **Private** network profile for your local lab subnet;
never open port `8765` or port `8766` to Public networks or router port-forwarding.

## Alternative reverse proxy (Caddy example)
If you prefer Caddy to terminate TLS 1.3 in front of `backend.server`, expose only `/api/v1/ingest`
and `/api/v1/health`:
```text
https://192.168.1.50:8766 {
  tls internal
  @allowed path /api/v1/ingest /api/v1/health
  handle @allowed {
    reverse_proxy 127.0.0.1:8765
  }
  respond 404
}
```
