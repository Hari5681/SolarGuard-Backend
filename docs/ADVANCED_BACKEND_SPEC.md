# SolarGuard AI — Advanced Backend Architecture & Specification

**Version:** 0.2.0 (2026-12-27) | **Evidence state:** `HOST-TESTED / SYNTHETIC` — **NOT** hardware-connected, **NOT** safety-certified, **NOT** production LAN/WAN hardened.

## 1. FastAPI Migration Evaluation
| Criterion | Pure Python Stdlib (Current) | FastAPI + Uvicorn + Pydantic (Optional Phase 2) |
|---|---|---|
| Zero-dependency Windows setup & CI | **Yes** (`python -m unittest`, `START_WINDOWS.bat`) | Requires `pip install fastapi uvicorn pydantic` |
| Automatic OpenAPI / Swagger UI | Hand-authored `protocol/openapi.json` served at `/api/v1/openapi.json` | Native auto-generated `/docs` & `/openapi.json` |
| Validation & typing | Explicit, unit-tested validators in `backend/engines/quality.py` | Declarative Pydantic v2 models |
| Async SSE / WebSockets | Single-shot SSE snapshot endpoint implemented | Native async streaming SSE & WebSockets |
| Risk to working baseline | Zero — preserves all 18 unit tests + 6 HTTP scenarios | Moderate rewrite of `server.py` & CI workflow |

**Decision:** Keep the **stdlib runtime** for Milestone 1/2 so fresh Windows laptops and GitHub Actions CI run with zero external packages. Because all business logic is decoupled into `backend/database.py`, `backend/security.py`, `backend/core.py`, `backend/workflow.py`, and `backend/engines/*`, a thin FastAPI adapter can be added later without rewriting any domain engine.

## 2. Specialized Engine Responsibility Matrix (E01–E17)
| Engine | Module / Location | Responsibility | Status |
|---|---|---|---|
| E01 — Device Identity & Connectivity | `backend/database.py`, `backend/core.py`, `backend/engines/quality.py` | Device enrollment, per-node credentials, rotation/revocation, heartbeat/online/stale/offline status | **IMPLEMENTED (HOST-TESTED)** |
| E02 — Telemetry Quality | `backend/engines/quality.py` | Envelope/type validation, V·I consistency, temp bounds, `parse_utc()` Py3.10+, stuck-sensor detector, origin separation | **IMPLEMENTED (HOST-TESTED)** |
| E03 — Energy Intelligence | `backend/engines/energy.py` | Hourly/daily/weekly/monthly per-panel summaries, expected vs actual, relative performance, deficit | **IMPLEMENTED (HOST-TESTED)** |
| E04 — Hybrid Anomaly Detection | `backend/engines/anomaly.py` | Physics/rules + persistence hysteresis + common-cause irradiance drop detector (`rules-v1.0`) | **IMPLEMENTED (HOST-TESTED)**; ML deferred pending real data |
| E05 — Computer Vision AI | `backend/engines/vision.py` | ROI/config identity validation, image metadata check, explicit abstention when no model installed | **INTERFACE ONLY / BLOCKED** (no trained RGB model/dataset) |
| E06 — Multimodal Evidence Fusion | `backend/engines/fusion.py` | Explainable electrical + vision + quality + common-cause + safety decision matrix (`fusion-rules-v1.0`) | **IMPLEMENTED (HOST-TESTED)** |
| E07 — Fault Intelligence & Risk | `backend/core.py`, `backend/database.py` | Persistent fault lifecycle, recurrence tracking, `fault_audit`, ack ≠ resolution, origin-isolated alarms | **IMPLEMENTED (HOST-TESTED)** |
| E08 — Selective Cleaning Optimization | `backend/workflow.py`, `backend/engines/fusion.py` | Evidence-gated dispatch policy (simulation only); benchmark comparison harness planned | **PARTIAL (SIMULATION-ONLY)** |
| E09 — Robot Mission Management | `backend/workflow.py` | Persistent `sim_jobs` state machine, idempotency, expiry, ACK matching, safety interlocks | **IMPLEMENTED (SIMULATION-ONLY)** |
| E10 — Warehouse & Docking | `backend/workflow.py`, `backend/core.py` | Dock contact, charge permission vs status separation, movement/charge veto | **IMPLEMENTED (SIMULATION-ONLY)** |
| E11 — Recovery Verification | `backend/workflow.py` | Comparable light/temp pre/post averages, recovery threshold check, escalation on failure | **IMPLEMENTED (SIMULATION-ONLY)** |
| E12 — Predictive Maintenance | Planned (`backend/engines/prediction.py`) | Longitudinal degradation/recurrence trends; no fake remaining-useful-life claims | **PLANNED (needs real historical data)** |
| E13 — Digital Asset Simulation | `simulator/run.py`, `simulator/closed_loop.py` | Repeatable scenarios with isolated `SIM-` run IDs | **IMPLEMENTED (SYNTHETIC)** |
| E14 — Notifications & Maintenance | `backend/core.py`, `backend/database.py` | Deduplicated persistent alerts, ack tracking, validated maintenance tickets | **IMPLEMENTED (HOST-TESTED)** |
| E15 — Analytics & Reporting | `backend/engines/reporting.py`, `backend/engines/energy.py` | Formula-safe CSV export, pure-Python PDF 1.4 summary report, energy summaries | **IMPLEMENTED (HOST-TESTED)** |
| E16 — AI Model Management | `backend/database.py` (`model_registry`), `backend/engines/vision.py` | Model versioning, status flags, zero fabricated weights/metrics | **SKELETON IMPLEMENTED** |
| E17 — Security & Reliability | `backend/security.py`, `backend/database.py`, `backend/server.py` | `scrypt` password hashing, RBAC, session expiry/revocation, rate limit, CSV/upload safety, `security_audit`, WAL/migrations/backup | **IMPLEMENTED (HOST-TESTED, localhost-only)** |

## 3. Database Design (Schema v2 — SQLite WAL)
- Pragmas: `journal_mode=WAL`, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`.
- Version tracking: `PRAGMA user_version = 2` + `schema_migrations` table.
- Core tables: `events`, `faults`, `fault_audit`, `maintenance`, `sim_jobs`, `sim_audit`.
- v2 tables: `panels`, `users`, `sessions`, `devices`, `device_credentials`, `evidence_items`, `model_registry`, `ai_decisions`, `notifications`, `security_audit`.
- Online backup: `backend.database.backup_database(conn, dest_path)`.
- Retention: `backend.database.prune_events(conn, max_age_days=30, origins=('simulated',), dry_run=True)`.
- **Origin isolation guarantee:** `events.origin`, `faults.origin`, `notifications.data_origin`, `ai_decisions.data_origin`, and `device_credentials.data_origin` strictly isolate `device`, `simulated`, and `replay`. Top-level `alarm` in `/api/v1/status` reflects **only** `device` faults; `simulated_alarm` is reported separately.

## 4. Threat Model & OWASP API Security Top 10 Checklist
| OWASP Risk | Control Implemented | Residual Limitation |
|---|---|---|
| API1 BOLA / Object Auth | Token bound to `(node_id, data_origin)`; fault/panel mismatch check on maintenance tickets | Local operator env token still acts as admin on localhost |
| API2 Broken Auth | Salted `scrypt` password hashes; SHA-256 hashed bearer tokens; expiring/revocable sessions; legacy `SOLARGUARD_DEVICE_TOKEN` **blocked** from `data_origin='device'` | No MFA/OIDC yet (localhost prototype) |
| API3 Property Level Auth | Explicit field validation per message type; strict role permission matrix (`admin`, `operator`, `technician`, `viewer`) | Fine-grained per-panel user scopes deferred |
| API4 Unrestricted Resource | Payload byte caps (`32 KB` JSON, `5 MB` image), query `limit` caps (`1..2000`), in-memory sliding-window rate limiter (`429`) | No reverse-proxy DDoS protection (localhost only) |
| API5 Broken Function Auth | `POST /api/v1/command` hard-blocked (`403 HARDWARE_ACTUATION_DISABLED`); `/api/v1/audit/security`, `/users`, `/devices/*` require `admin` | Physical safety must remain in hardware interlocks |
| API7/API8 Misconfiguration | Localhost bind guard (`127.0.0.1`/`localhost`/`::1`); `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, CSP, `Cache-Control: no-store` | No TLS yet — **must** add TLS/reverse proxy before LAN/mobile use |
| API10 Unsafe Input / Injection | Parameterized SQL everywhere; strict JSON (`allow_nan=False`, dict-only check); CSV formula-injection neutralization; image magic-byte check | No automated antivirus scanning for uploaded files |

> **Security disclaimer:** Passing unit and smoke tests does **not** certify production security. Keep the server bound to localhost until TLS, network isolation, and an independent security review are completed.

## 5. AI Evaluation & Benchmark Plan (Future Real-Data Gate)
- **Dataset split rule:** Group by independent capture session/condition (never random adjacent-frame splits).
- **Planned benchmarks on held-out sessions:**
  1. Fixed threshold vs environment-aware expected-power anomaly detection (`rules-v1.0` vs calibrated baseline).
  2. Sensor-only vs vision-only vs multimodal fused decisions (`fusion-rules-v1.0`).
  3. Scheduled cleaning vs threshold-based cleaning vs evidence-gated selective cleaning.
- **Required metrics:** precision, recall, F1, false cleaning dispatch rate, missed anomaly rate, abstention rate, inference latency, and net energy balance (recovered Wh minus robot/dock Wh).
- **No fabricated claims:** Zero model weights, accuracy scores, or camera test results are included until actual labeled datasets are collected and evaluated.

## 6. Simulation Test Matrix
Covered right now via `tests/test_workflow.py`, `tests/smoke_http.py`, and new suites:
- `recovery` → `verified` (5.2 W → 9.5 W synthetic, comparable light/temp)
- `glare` → `blocked` (`VISION_NOT_CONFIRMED_CLEANABLE`)
- `wrong-roi` → `blocked` (`VISION_NOT_CONFIRMED_CLEANABLE`)
- `low-battery` → `blocked` (`LOW_OR_UNKNOWN_RESERVE`)
- `obstacle` → `escalated` (`ROBOT_INTERLOCK`)
- `no-recovery` → `escalated` (`RECOVERY_NOT_CONFIRMED`)
- Wrong ACK, duplicate vision, expiry, stale timestamp, wrong producer, critical fault block, non-fixture isolation.
- Origin isolation (simulated critical fault never raises `alarm.critical`), spoofed `node_id`/`data_origin` rejection, RBAC denial, session logout/expiry, CSV formula injection, image magic-byte validation.
