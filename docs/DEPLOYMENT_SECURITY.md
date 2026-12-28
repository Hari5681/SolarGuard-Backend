# SolarGuard-Backend — Deployment & Security Guide (Stage E)

## Localhost Development (Default)
The built-in `backend.server` uses Python's `ThreadingHTTPServer` and intentionally refuses non-loopback binds (`127.0.0.1`, `localhost`, `::1` only). **Never expose `backend.server` directly to a LAN or WAN.**

## Future LAN / Mobile HTTPS Deployment Design
When connecting real phones or ESP32 nodes on a private lab Wi-Fi:
1. Keep `backend.server` bound to `127.0.0.1:8765`.
2. Terminate TLS 1.3 at a maintained reverse proxy (**Caddy** or **nginx**) with a locally trusted lab CA or pinned certificate.
3. Configure same-origin web proxying (`/api/v1/*` → `127.0.0.1:8765`), or set `SOLARGUARD_ALLOWED_ORIGINS` strictly to exact HTTPS origins (never `*`).
4. Disable/rotate the legacy shared `SOLARGUARD_TOKEN` once named admin accounts are bootstrapped via `POST /api/v1/users`.
5. Enroll **distinct per-node credentials** (`SG-PANEL`, `SG-ROBOT`, `SG-DOCK`, `SG-VISION`) with `data_origin='device'`. Never let `SOLARGUARD_DEVICE_TOKEN` (simulation-only) authenticate real hardware.

## Built-in Protections (Implemented & Host-Tested)
- Salted `scrypt` password hashes + SHA-256 hashed bearer tokens + expiring/revocable sessions.
- Dedicated login rate limiter (`10 / 60s` per client IP → `429`) + general API rate limiter (`600 / 60s` → `429`).
- Socket request timeout (`10s`), JSON payload cap (`32 KB`), image upload cap (`5 MB` + pixel cap + maintained decoder required).
- `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`, CSP, `Cache-Control: no-store`.
- Formula-injection neutralization on CSV exports; unsafe pickle model formats rejected.
- Physical motor/charging commands hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).

## Security Disclaimer
Passing host unit and smoke tests does **not** certify production security. Perform a dedicated TLS/network/penetration review before any LAN or remote exposure.
