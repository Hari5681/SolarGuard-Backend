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
