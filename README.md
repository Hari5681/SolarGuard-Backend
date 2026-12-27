# SolarGuard-Backend

Standalone modular backend repository for **SolarGuard AI** (final-year ECE project), migrated via `git subtree split --prefix=software` from the master repository [Hari5681/SolarGuard-AI](https://github.com/Hari5681/SolarGuard-AI).

- **Web client:** `https://github.com/Hari5681/SolarGuard-Web` (separate repo; static frontend assets removed from this backend)
- **Mobile client:** `https://github.com/Hari5681/SolarGuard-Mobile` (separate repo)
- **Master hardware/research/integration repo:** `https://github.com/Hari5681/SolarGuard-AI`

**Status: Modular Backend v0.2 — `HOST-TESTED / SYNTHETIC`.** Not hardware-connected, not safety-certified, not LAN/WAN TLS-hardened. Physical motor and charging actuation remain **hard-disabled** (`403 HARDWARE_ACTUATION_DISABLED`).

## Architecture & Key Modules
Pure Python 3.10+ standard library + SQLite (WAL, `PRAGMA user_version = 2` migrations):
- `backend/database.py` — Schema migrations, indexes, online backup, dry-run-default retention.
- `backend/security.py` — Salted `scrypt` password hashing, SHA-256 token digests, RBAC (`admin`, `operator`, `technician`, `viewer`), rate limiter, CSV formula neutralization, PNG/JPEG upload validation.
- `backend/core.py` — Authoritative event store, origin-isolated alarms (`device` vs `simulated`), per-node credential binding, fault audit, maintenance tickets, notifications.
- `backend/workflow.py` — Persistent simulation-only cleaning job state machine (`SIM-` run-scoped critical checks, expiry, ACK matching, safety interlocks, comparable recovery checks).
- `backend/engines/` — `quality`, `energy`, `anomaly`, `vision` (interface only; no trained RGB weights), `fusion`, `reporting` (safe CSV + PDF 1.4).
- `backend/server.py` — Localhost-only API gateway (`/api/v1/*`, `/api/v1/health`, `/api/v1/meta`, `/api/v1/openapi.json`, `/api/v1/events` SSE).
- `protocol/openapi.json` — Machine-readable OpenAPI 3.1 contract.
- `simulator/` — Generic telemetry replay and 6 closed-loop fixture scenarios.
- `docs/ADVANCED_BACKEND_SPEC.md` — Engine matrix (E01–E17), FastAPI evaluation, DB design, OWASP API Top 10 checklist, AI evaluation plan.

## Run Locally (Windows PowerShell)
```powershell
$env:SOLARGUARD_TOKEN = 'replace-with-long-local-operator-secret'
$env:SOLARGUARD_DEVICE_TOKEN = 'replace-with-different-long-local-sim-secret'
python -m backend.server
```
Verify API health at `http://127.0.0.1:8765/api/v1/health` and OpenAPI at `http://127.0.0.1:8765/api/v1/openapi.json`.

Run tests:
```powershell
python -m compileall -q backend simulator tests
python -m unittest discover -s tests -v
python -m tests.smoke_http
```
- `STOP_WINDOWS.bat` — Stop local `backend.server` process.
- `.env.example` — Environment configuration template (never commit `.env`).
- `docs/DEPLOYMENT_SECURITY.md` — Localhost default + TLS reverse-proxy design for future LAN/mobile use.
- `docs/ESP32_PROTOCOL_v1.md` — Frozen ESP32 telemetry contract & synthetic example.
- `docs/WEB_AND_MOBILE_INTEGRATION.md` — Integration guide for `SolarGuard-Web` & `SolarGuard-Mobile`.
- `docs/BACKUP_AND_RECOVERY.md` — Clean DB init, online backup, restore, and retention.
- `docs/AI_PIPELINE.md` — Modular AI pipeline (`ai/`), dataset guide, and honest no-model status.
- `docs/BENCHMARK_METHODOLOGY.md` — Synthetic 4-policy benchmark v2.0 results & caveats.

Do **not** commit `.env`, tokens, SQLite databases, or private images. Keep bound to localhost until TLS and network security are reviewed.
