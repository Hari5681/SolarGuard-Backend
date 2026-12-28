# SolarGuard AI software handover — 2026-12-27

## Reviewed sources
Main HEAD `58357dbc52d7c6403ffc1023b5117685f94cac6e`; original CSV offline dashboard only. Follow `00_Project_Master/FINAL_FUNCTIONAL_SCOPE.md`, `INTERFACE_CONTRACT.md`, `INTEGRATION_AND_ACCEPTANCE.md` and existing ML/firmware starters. Concurrent hardware PRs stay untouched.

## Completed in local development workspace
Created independent frontend, backend, SQLite event/fault store, seed-controlled synthetic simulator, API contract and tests. Tested with `python -m unittest discover -s tests -v`: **7/7 passed locally**. A local server replay test returned HTTP 200 for status, history, CSV export and homepage; motor command returned **403 HARDWARE_ACTUATION_DISABLED**. This evidence is local synthetic software testing only, not an ESP32 upload or hardware result.

## Running package (from downloaded software folder)
Python 3.10+ is recommended. In PowerShell in the extracted folder:
```powershell
$env:SOLARGUARD_TOKEN = 'choose-long-operator-token'
$env:SOLARGUARD_DEVICE_TOKEN = 'choose-different-long-device-token'
python -m backend.server
```
In another window:
```powershell
$env:SOLARGUARD_DEVICE_TOKEN = 'choose-different-long-device-token'
python -m simulator.run --count 60 --interval 0.4
```
Open http://127.0.0.1:8765, enter the operator token, click Connect. Run tests: `python -m unittest discover -s tests -v`. Do not commit tokens.

## Explicitly incomplete
Real camera model/ROI, calibrated anomaly detection and fusion, automatic cleaning dispatch, hardware-backed robot trajectory, safety interlocks, charge approvals, image evidence, normalized before/after analysis, proper PDF analytics, login accounts/roles, durable signed command ack, WAN deployment and ESP32 device security. A print-to-PDF UI action is not a formal PDF report. Robot position is a schematic and is explicitly unverified.

## Hardware integration contract
Keep `data_origin=device` for measured telemetry; ensure real node identity and calibrated panel labels; publish unique boot+seq; maintain ISO timestamps with clock-quality flag. Use a bridge/gateway for local Wi-Fi to preserve validation and persistence; never route AI directly to motor control. Test link outages, invalid samples, partial updates, reboot reconciliation, low battery, stop, dock/charge veto, and wrong-panel requests with a supervised dummy rig before integrating physical actuators.

## Next software milestone
Implement authenticated stateful command/ACK test harness with a strict disabled-by-default dispatch policy, real fixed-camera quality/ROI adapter, persistent sensor-fault hysteresis, and repeatable mock closed-loop recovery scenarios. Update all 3 workstreams when making breaking contract changes.

## Backend-first increment — 2026-12-27
The draft software branch now adds persistent **simulation-only** closed-loop jobs, a fixture runner and regression tests. See `CLIENT_DEVELOPMENT.md` for exact client-facing API and local Codex setup. The six HTTP scenarios passed; unit test suite grew from 7 to 18 passing tests. The previous "explicitly incomplete" items remain incomplete for real hardware. The automatic job queue, matched ACK, audit and normalized comparison are implemented only for synthetic fixtures; actual camera inference and physical actuation remain disabled. Web and mobile work are deliberately deferred until backend review.

## Modular Backend v0.2 Milestone — 2026-12-27 (Local, Uncommitted)
Implemented the first major milestone of [ADVANCED_BACKEND_SPEC.md](ADVANCED_BACKEND_SPEC.md) while preserving the pure Python stdlib + SQLite architecture (zero required pip dependencies) and all existing baseline tests:
- **Database reliability (`backend/database.py`):** WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=5000`, `PRAGMA user_version = 2` migrations, performance indexes, `fault_audit`, `security_audit`, `users`, `sessions`, `devices`, `device_credentials`, `panels`, `evidence_items`, `model_registry`, `ai_decisions`, `notifications`, online `backup_database()`, and `prune_events()` retention helper.
- **Security & RBAC (`backend/security.py`, `backend/server.py`):** Salted `scrypt` password hashing, SHA-256 token hashing, expiring/revocable sessions, least-privilege roles (`admin`, `operator`, `technician`, `viewer`), per-node/origin device credentials with rotation and revocation, legacy shared `SOLARGUARD_DEVICE_TOKEN` blocked from `data_origin='device'`, sliding-window rate limiter, non-dict JSON `422` fix, CSV formula-injection neutralization, image magic-byte/size validation, `X-Frame-Options: DENY` / `Referrer-Policy: no-referrer` headers, and `create_server()` factory removing import-time DB side effects.
- **Modular engines (`backend/engines/`):** `quality.py` (Python 3.10+ `parse_utc()`, strict per-type payload validation, connectivity/offline & stuck-sensor checks), `energy.py` (hourly/daily/weekly/monthly summaries), `anomaly.py` (persistence hysteresis + common-cause multi-panel drop detection), `vision.py` (ROI/config checks with explicit `NO_TRAINED_VISION_MODEL_INSTALLED` abstention), `fusion.py` (explainable multimodal decision matrix), `reporting.py` (safe CSV + dependency-free PDF 1.4 summary report).
- **Origin isolation:** `overview()` and `Workflow.critical()` strictly isolate `device` vs `simulated` faults/alarms; simulated critical faults never trigger real `alarm.critical`.
- **Shared API & CI:** Added OpenAPI 3.1 spec (`software/protocol/openapi.json`) served at `/api/v1/openapi.json`, `/api/v1/health`, `/api/v1/meta`, `/api/v1/events` (SSE), `/api/v1/energy/summary`, `/api/v1/ai/*`, `/api/v1/evidence/upload`, `/api/v1/reports/summary.pdf`, RBAC/device routes, and added `python -m tests.smoke_http` to `.github/workflows/software-ci.yml`.
- **Verified results (Python 3.12.10, HOST-TESTED / SYNTHETIC):** `compileall` passed; **32/32** unit & integration tests passed (`4.203s`); **6/6** HTTP smoke scenarios passed. Hardware actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`). Web/mobile UI, trained vision model, TLS/LAN deployment, and physical ESP32 integration remain intentionally unbuilt/gated.

## Modular Backend v0.3 — Stage A Corrections (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
Fixed all 5 reproduced v0.2 correctness & evidence-isolation issues (DB schema `PRAGMA user_version = 3`):
1. **Default operational view isolation:** `overview()` and `GET /api/v1/status` now default strictly to `origin='device'`; `origin='all'` partitions provenance under `by_origin` instead of merging measurements.
2. **AI fusion evidence trust (`fusion-rules-v1.1`):** Arbitrary inline `vision_event` metadata is rejected as `UNTRUSTED_INLINE_VISION`. Trusted vision requires stored `evidence_items` matching panel, origin, event, and `config_rev` AND either an `evaluated` registered model or explicit human review (`POST /api/v1/evidence/review`).
3. **Device connectivity isolation:** Added `device_origin_status(node_id, data_origin)` and scoped `UPDATE devices ... WHERE node_id=? AND data_origin=?` so simulated/replay heartbeats never overwrite real device registry entries.
4. **Simulation run independence:** Scoped `Workflow.active(run=run)`, `Workflow.critical(run=run)`, and `snapshot(run_id=...)` so independent `SIM-` runs never block or contaminate one another.
5. **Energy calculation accuracy:** `summarize_energy()` computes `relative_performance` / `normalized_deficit` / `estimated_loss_w` strictly on paired valid samples (`power_w` and positive `expected_power_w`), tracks monotonic `energy_wh` counter resets, counts missing intervals (`>30s`), flags `mixed_simulation_runs`, and supports `sim_run_id` filtering.
- **Additional Stage A:** Reopening notifications + `recurred` audit entries when resolved faults recur; verified backup/restore across schema v3.
- **Verified results (Python 3.12.10, HOST-TESTED / SYNTHETIC):** `compileall` exit 0; **38/38** unit/integration/regression tests passed (`3.216s`); **6/6** HTTP smoke scenarios passed. Hardware actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).

## Modular Backend v0.3 — Stage B Simulation Lab & Review Hardening (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
Addressed all 5 additional review findings (DB schema `PRAGMA user_version = 4`):
1. Mandatory evidence `event_id`, `config_rev`, `roi_id` (`<panel_id>-ROI`), origin, and freshness (`max_age_seconds=120`) binding in `_verify_stored_evidence()`.
2. Recurring resolved faults now reopen to `state='open'`, clear `resolved_at`, log `recurred` + `open` in `fault_audit`, and reopen notifications so alarms are restored.
3. Scoped event uniqueness (`uq_events_origin_run_node_boot_seq`), sequence checks, and fault identity across `origin` and `sim_run_id`.
4. Blocked cross-origin `enroll_device()` overwrites so simulated enrollment never replaces a real `device` registration or its credentials.
5. Partitioned `summarize_energy()` by `origin` (`by_origin`) and `sim_run_id` (`by_run`) so unrelated energy counters are never merged.
- Implemented modular simulation laboratory ([SIMULATION_LAB.md](SIMULATION_LAB.md)): `simulator/lab/` (`clock.py`, `models.py`, `scenarios.py`, `runner.py`) with 13 deterministic scenarios, virtual clock, hidden ground-truth separation, checkpoints, and REST simulation management APIs (`/api/v1/simulation/*`).
- Fixed Windows sub-millisecond clock-tie flake in `simulator/closed_loop.py` (`pause()` sleeps 5ms when `interval==0`) without relaxing `workflow.py`'s strict timestamp safety check.
- **Verified results (Python 3.12.10, HOST-TESTED / SYNTHETIC):** `compileall` exit 0; **45/45** unit/integration/regression tests passed (`4.135s`); **6/6** HTTP smoke scenarios passed. Physical actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).

## Modular Backend v0.3 — Stage C Closed-Loop Simulation & Benchmarking (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
Implemented Stage C (DB schema `PRAGMA user_version = 5`, adding `sim_benchmarks`):
- **Closed-loop simulation (`simulator/lab/runner.py`):** Connected `CameraFixtureModel`, `CleaningPolicy`, `CleaningOptimizer`, `RobotModel`, `BatteryModel`, `WarehouseModel`, `NetworkModel`, and `PanelModel.apply_cleaning()` into a full timed mission lifecycle with independent RNG streams (`rng_sensor`, `rng_network`), exact deterministic checkpoint save/restore (including RNG states, mission, policy, events, metrics), and revisioned `reset()` IDs (`<id>-r<N>`).
- **Authorized virtual-clock sink (`backend/core.py`):** Added `Store.ingest_simulated_virtual()` strictly limited to `data_origin='simulated'` + `sim_run_id` without relaxing real `device` timestamp validation.
- **Ground-truth isolation:** Policies only receive `PolicyObservation` (no hidden fault labels, scenario names, or expected outcomes); `GET /api/v1/simulation/runs/<id>` excludes both `ground_truth` and private `checkpoint`.
- **4 interchangeable policies & optimizer (`simulator/lab/policies.py`):** `no_clean`, `fixed_schedule`, `electrical_threshold`, `evidence_gated` + `CleaningOptimizer` (distinguishing `request_cleaning` from `mission_authorized`).
- **Benchmark engine & APIs (`simulator/lab/benchmark.py`, `backend/server.py`, [BENCHMARK_METHODOLOGY.md](BENCHMARK_METHODOLOGY.md)):** Paired 13-scenario × 3-seed synthetic benchmark (`POST/GET /api/v1/simulation/benchmarks`, `/export.csv`).
- **Verified results (Python 3.12.10, HOST-TESTED / SYNTHETIC):** `compileall` exit 0; **52/52** tests passed (`5.254s`); **6/6** HTTP smoke scenarios passed.
- **Actual synthetic benchmark summary (uncalibrated, 39 runs/policy):** `evidence_gated`: 0 false dispatches, 21 cleanings, 15 missed, 67.20 Wh robot energy, -64.37 Wh net; `electrical_threshold`: 9 false dispatches, 36 cleanings, 9 missed, 115.20 Wh robot, -112.13 Wh net; `fixed_schedule`: 27 false dispatches, 33 cleanings, 18 missed, 105.60 Wh robot, -103.99 Wh net. Net Wh is negative across short 1.7–8 min episodes with 3.2 Wh/mission assumption. Not physical hardware performance or trained-model accuracy.

## Modular Backend v0.3 — Stage D (D0 Fixes + AI Pipeline) (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
- **D0 mandatory simulation fixes:** Reset persistence on missing/invalid/dropped/low-light telemetry (`simulator/lab/policies.py`); recheck safety interlocks during EVERY active mission stage (`cleaning`/`returning` abort to `stopped_safe`); isolate dropped network packets so policies only receive delivered packets; fixed per-panel and per-episode missed-cleaning metrics; benchmark bumped to `2.0` (`docs/BENCHMARK_METHODOLOGY.md`).
- **D1–D5 modular AI pipeline (`ai/`, [AI_PIPELINE.md](AI_PIPELINE.md)):** `quality.py` (binary PNG/JPEG dimension & pixel-bomb enforcement + optional OpenCV quality), `capture.py` (optional OpenCV webcam/ROI registry), `datasets.py` (manifest validation, SHA-256 duplicates, class balance, leak-free session/scene splits), `inference.py` (candidate comparison + honest `NO_TRAINED_VISION_MODEL_INSTALLED`), `evaluation.py` (confusion matrix, precision/recall/F1, macro F1, false-clean rate, abstention/coverage, latency, failure cases, `val`/`test` split guard).
- **D6–D7 fusion & security:** `fusion-rules-v1.2` (`reinspection_required`, `last_clean_failed`, `visible_debris`/`shading`), `verify_artifact_sha256()` rejecting pickle formats, RBAC `GET /api/v1/evidence`, and `/api/v1/ai/{classes,roi-config,candidates,dataset/validate,evaluate,infer}`.
- **Verified results (Python 3.12.10, HOST-TESTED / SYNTHETIC):** `compileall` exit 0; **60/60** tests passed (`8.721s`); **6/6** HTTP smoke scenarios passed. Benchmark v2.0 (13 scenarios × 3 seeds): `fixed_schedule` missed=30 (27 false), `electrical_threshold` missed=18 (9 false), `evidence_gated` missed=24 (**0 false**, 213 abstentions, 67.20 Wh robot energy). Hardware actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).

## Modular Backend v0.3 — Stage E Release Hardening & Client Readiness (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
- **E0 correctness fixes:** Dropped camera packets never reach `EvidenceGatedPolicy`; active missions abort safely on command expiry, invalid panel ID, and sustained comm loss; backend `evaluate_panel_samples()` requires strictly contiguous valid readings; `validate_manifest()` rejects duplicate hashes, cross-split leakage, and bad file hashes; `group_split_items()` requires >= 3 distinct groups; `decode_image_safely()` fails safely with `503 IMAGE_DECODER_UNAVAILABLE` when Pillow/OpenCV unavailable; `_verify_stored_evidence()` verifies persisted image bytes & SHA-256 on disk.
- **E1–E5 hardening:** `ai/baseline_cv.py` (classical RGB centroid baseline + safe SHA-256 JSON artifact loader, no pickle), login-specific rate limit (`429`), socket timeout (`10s`), optional CORS allowlist, `GET /api/v1/auth/me`, `GET /api/v1/evidence/<id>/image`, continuous `GET /api/v1/events/stream` SSE, per-run simulation locking + `stop` action, bounded benchmark budgets (`422`), and history pagination (`offset`, `since`, `until`).
- **E6–E7 docs & ops:** `.env.example`, `STOP_WINDOWS.bat`, `docs/DEPLOYMENT_SECURITY.md`, `docs/ESP32_PROTOCOL_v1.md`, `docs/WEB_AND_MOBILE_INTEGRATION.md`, `docs/BACKUP_AND_RECOVERY.md`, updated `README.md` and `protocol/openapi.json`.
- Hardware actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`). No trained vision model or TLS LAN deployment claimed.

## SolarGuard Backend v0.3 — Final Release Patch (2026-12-27, branch `feature/v0.3-stage-a-isolation-correctness`)
- Fixed Pillow/OpenCV decode exception handling in `ai/quality.py`: corrupt/invalid images raise `ValueError` (`422`), missing decoder raises `DecoderUnavailableError` (`503`), valid images upload (`201`) and retrieve (`200`) cleanly.
- Enforced persisted, SHA-256-verified image bytes for ALL `data_origin='device'` trusted evidence even when `evidence_dir=None`.
- Strengthened `ai/datasets.py` to detect leakage independently on both `session_id` and `scene_id`, and split via connected components (`union-find`).
- Expanded `.github/workflows/ci.yml` to run both `test-stdlib` (dependency-free) and `test-with-pillow` (real image decode/upload/retrieve/422) jobs.
- Verified `.env.example` contains placeholder values only; no real secrets or private datasets committed. Physical actuation remains hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).
