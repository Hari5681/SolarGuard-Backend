# SolarGuard-Backend — Web & Mobile Integration Guide

- **OpenAPI 3.1 contract:** `GET /api/v1/openapi.json` (`protocol/openapi.json`)
- **Base URL (local dev):** `http://127.0.0.1:8765/api/v1`
- **Authentication:** `POST /api/v1/auth/login` → `Authorization: Bearer <token>`. Check active identity with `GET /api/v1/auth/me`. Revoke on logout with `POST /api/v1/auth/logout`.
- **Origin separation:** `GET /api/v1/status` defaults strictly to `origin=device`. Pass `?origin=simulated` for demo data or `?origin=all` to receive partitioned `by_origin`. Never render simulated records as real hardware measurements.
- **Real-time updates:**
  - Single snapshot: `GET /api/v1/events`
  - **Continuous SSE stream:** `GET /api/v1/events/stream?interval=1&max_events=30&origin=simulated`
  - Or authenticated polling of `GET /api/v1/status`.
- **Error codes:** `400` bad query, `401` unauthenticated, `403` insufficient role or `HARDWARE_ACTUATION_DISABLED`, `404` not found, `422` validation/schema error, `429` rate limit, `503` optional image decoder unavailable (`IMAGE_DECODER_UNAVAILABLE`).
- **Mobile LAN note:** On a phone, `127.0.0.1` is the phone itself. Put TLS/reverse proxy in front per [DEPLOYMENT_SECURITY.md](DEPLOYMENT_SECURITY.md) before connecting real mobile devices.
