# SolarGuard AI — Simulation & Experiment Laboratory (Stage B)

**Evidence state:** `SYNTHETIC / HOST-TESTED`. All virtual models produce uncalibrated synthetic fixtures. They do **not** represent physical hardware measurements, real camera predictions, or motor safety validation.

## Architecture (`simulator/lab/`)
- `clock.py` — Controllable `VirtualClock` (`start_utc`, `step_seconds`, `speed`, `pause`, `resume`, `reset`, checkpoint serialization).
- `models.py` — Independent virtual models: `EnvironmentModel`, `PanelModel`, `SensorModel`, `CameraFixtureModel` (`SIM-FIXTURE-NO-MODEL`, `score=None`), `RobotModel`, `BatteryModel`, `WarehouseModel`, `NetworkModel`.
- `scenarios.py` — 13 deterministic scenario manifests: `healthy`, `daylight_variation`, `cloud_cover`, `gradual_dust`, `shading`, `conflicting_evidence`, `mixed_faults`, `low_battery`, `emergency_stop`, `wrong_panel`, `failed_docking`, `missing_ack`, `restart_recovery`.
- `runner.py` — `SimulationRunner` enforcing strict separation between emitted SolarGuard v0.1 observations and hidden ground truth (`ground_truth_log`), JSON checkpoint save/restore, and Stage C `CleaningPolicy` protocol.

## REST Management APIs (Separate from Physical Device Controls)
- `GET /api/v1/simulation/scenarios` (`read`) — List scenario catalog & manifests.
- `GET /api/v1/simulation/runs` (`read`) — List persisted laboratory runs & summaries.
- `GET /api/v1/simulation/runs/<run_id>` (`read`) — Run status/checkpoint/result (**excludes** hidden `ground_truth`).
- `POST /api/v1/simulation/runs` (`simulation:manage` — `admin`/`operator`) — Launch seeded scenario run.
- `POST /api/v1/simulation/runs/<run_id>/control` (`simulation:manage`) — `pause`, `resume`, `reset`, or `step`.

Physical motor and charging actuation remain hard-disabled (`403 HARDWARE_ACTUATION_DISABLED`).

## Stage C Preparation
`SimulationRunner` exposes the `CleaningPolicy` protocol (`decide(step, observations, robot_state, battery_soc) -> str | None`) so Stage C can benchmark fixed-schedule, threshold-based, and evidence-gated selective cleaning policies over identical seeded episodes without leaking hidden fault labels.
