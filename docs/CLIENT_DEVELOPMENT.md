# Backend-first development (web and mobile)
**Decision, 2026-12-27:** build/test backend first, then build the web and mobile clients independently in Codex locally. Keep this repository as the authoritative code and contract; the current frontend remains an early proof-of-concept until the web phase. Do not fork business rules into the clients.

## 1. Backend (current)
Python 3.10+, standard library, SQLite (persistent event/fault/job audit). No heavyweight build dependencies; no hardware required. GitHub stores code, not a live REST server or database. Checkout the software feature branch and run from `software/`. Windows PowerShell:

```powershell
git clone https://github.com/Hari5681/SolarGuard-AI.git
cd SolarGuard-AI
git switch feature/software-local-hub-simulator-dashboard-20261227
cd software
python -m unittest discover -s tests -v
$env:SOLARGUARD_TOKEN = 'replace-with-long-local-operator-secret'
$env:SOLARGUARD_DEVICE_TOKEN = 'replace-with-different-long-local-device-secret'
python -m backend.server
```

If the repository already exists locally, fetch the branch instead of cloning again; do not overwrite uncommitted work. In a second terminal in `software/`:
```powershell
$env:SOLARGUARD_DEVICE_TOKEN = 'replace-with-different-long-local-device-secret'
python -m simulator.closed_loop --scenario recovery --interval 2
```
Other scenarios: `glare`, `low-battery`, `obstacle`, `no-recovery`, `wrong-roi`. Use a separate temporary database for clean test runs (set SOLARGUARD_DB). The previous `simulator.run` still generates generic telemetry; it never creates jobs.

## Shared API for clients
Base URL on the development laptop: http://127.0.0.1:8765/api/v1.
All API requests use `Authorization: Bearer <token>`; operator token for clients, device token for ingestion and fixture queue only.
- GET /status: panels by canonical ID, robot/dock/vision latest events, received_at, alarm, faults, maintenance, simulation.jobs, simulation.audit.
- GET /history?type=panel.telemetry&limit=500: event records (payload is a JSON string).
- GET /export.csv: bounded event CSV export.
- POST /maintenance: panel_id, description, optional fault_id.
- POST /fault/state: fault_id, state (acknowledged does not mean resolved).
- POST /ingest: device only; shared v0.1 envelope.
- GET /sim/jobs: device only; simulated requests and lifecycle audit. Not a physical command queue.
- POST /command: always 403. No hardware motor or charge actuation.

`simulation.jobs` entries contain job_id, run_id, fault_id, panel_id, state, reason, created_at, expires_at, updated_at, data_origin, request projection, before and after sample averages (or null for after). `simulation.audit` records state transitions and blocked requests. The request projection is not a full device wire envelope. Render `verified` only as simulated recovery, not physical success. Never infer healthy from absent records. Display the source, timestamps, stale/unknown and alarm states; display blocked/escalated jobs and reason codes.

Fixture policy: three valid comparable telemetry samples, matched anomaly and vision fixture (ROI/config/event), docked and clear interlocks, synthetic reserve >=40%, charge disabled, 120-second expiry. Post comparison requires matching run/job, sampling after return, similar light (within 5%), temperature (within 3 C), relative output improvement >=15 percentage points and final relative output >=90%. These thresholds are illustrative, not calibrated or approved for physical control. No retries after an escalated run. Requests have one synthetic pass; no motion profile for real motors. Backend begins from a safe no-actuation policy and remains localhost only.

## 2. Web (next)
Separately developed browser client consuming only the operator API. Start with panel overview, jobs/verification, status badges, charting, fault/maintenance, responsive navigation and reports. Keep same-origin local serving or configure a carefully scoped development proxy; do not expose device tokens to browsers. Choose framework only after assessing the existing web proof-of-concept and the needed functionality.

## 3. Mobile app (after web/API stabilization)
Build a separate client using same endpoint contracts (not a separate backend or DB). Choose PWA or native/cross-platform based on final demonstration needs and Codex environment. A phone's localhost is **the phone**, not the laptop. LAN/TLS access, identity, permissions, CORS where needed, and an authenticated offline/reconnect strategy must be designed and tested before connecting real phones; current backend intentionally refuses LAN binding. Do not hardcode laptop IP or secrets in client code.

## Test evidence and remaining work
18/18 unit tests passed on 2026-12-27, including prior 7. HTTP smoke ran six scenarios over the localhost API and checked operator/device separation, status, history, CSV, and 403 command denial. Recovery fixture: 5.2 W -> 9.5 W, same synthetic expected power 10 W; other scenario outcomes were blocked or escalated. No real images, motors, batteries, or solar measurements used.
Remaining backend release gates: device-specific credentials, full envelope sequencing and freshness for real traffic, strict reconciliation after process/network loss, calibrated camera inference and anomaly policy, full formal PDF/report API, complete schema/error/versioning, LAN deployment security. No physical integration approval.
