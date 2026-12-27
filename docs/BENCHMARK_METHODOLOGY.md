# SolarGuard AI — Synthetic Policy Benchmark Methodology & Actual Results (Stage C)

**Evidence state:** `SYNTHETIC / HOST-TESTED` — **NOT** measured physical hardware performance, **NOT** field energy savings, **NOT** trained AI model accuracy.

## Experimental Design
- **Strategies evaluated:** `no_clean`, `fixed_schedule` (every 10 steps, rotating SG-P01→SG-P03), `electrical_threshold` (3 consecutive valid samples < 0.80 expected, low-light/common-cause gated), `evidence_gated` (same electrical gate + camera fixture ROI/class confirmation + cooldown/max attempts).
- **Fairness controls:** Identical initial conditions, scenario manifests, and seeds `(11, 22, 33)` across all 13 benchmarked scenarios (39 paired runs per policy = 156 total runs). Separate RNG streams (`rng_sensor`, `rng_network`) ensure policy-specific actions do not alter sensor noise.
- **Ground-truth isolation:** Policies only receive `PolicyObservation` (public telemetry, optional camera fixture, robot/battery status, own cooldown/attempts). Hidden labels (`true_label`, `cleanable`, `expected_outcome`) are evaluated strictly post-hoc.
- **Energy accounting boundary:** `net_energy_wh = (total_generated_wh - baseline_no_clean_wh) - robot_energy_wh` (uncalibrated synthetic parameters: 10 W nominal panel, 3.2 Wh/mission robot energy, 10 s virtual step, 0.90 removable-soiling effectiveness).

## Actual Synthetic Benchmark Results — v2.0 (2026-12-27, after D0 fixes, 13 scenarios × 3 seeds)
| Policy | Runs | Cleanings | False Dispatches | Missed Cleanable Episodes | Abstentions | Recovered (Wh) | Robot (Wh) | Net (Wh) |
|---|---|---|---|---|---|---|---|---|
| `no_clean` | 39 | 0 | 0 | 30 | 0 | 0.0000 | 0.0000 | 0.0000 |
| `fixed_schedule` | 39 | 33 | 27 | 30 | 0 | 1.6088 | 105.6000 | -103.9912 |
| `electrical_threshold` | 39 | 36 | 9 | 18 | 0 | 3.0707 | 115.2000 | -112.1293 |
| `evidence_gated` | 39 | 21 | 0 | 24 | 213 | 2.8281 | 67.2000 | -64.3719 |

> **v1.0 → v2.0 metric correction (D0.4):** Benchmark v1.0 used a single run-wide `first_cleanable_step` flag (`missed`: fixed=18, threshold=9, evidence_gated=15). Benchmark v2.0 tracks per-panel and per-episode cleanable opportunities accurately, revealing that `fixed_schedule` cleaned panels blindly on rotation while missing all 30 actual cleanable episodes!

## Honest Interpretation & Limitations
1. **Why net Wh is negative for all active policies here:** Each synthetic episode spans only 10–48 steps × 10 s (1.7–8 minutes). A 10 W module cannot generate 3.2 Wh in a few minutes; multi-hour or multi-day horizons with measured robot Wh are required to observe positive net energy recovery.
2. **Trade-off observed (synthetic fixtures only):** `evidence_gated` eliminated false dispatches (`0` vs `9` threshold, `27` fixed) and reduced robot energy (`67.20 Wh` vs `115.20 Wh` threshold) at the cost of higher missed cleanable count (`15` vs `9` threshold) due to conservative abstention on uncertain/glare/wrong-ROI fixtures.
3. **Uncalibrated fixture caveat:** `CameraFixtureModel` uses `model_version='SIM-FIXTURE-NO-MODEL'` (`score=None`); real RGB camera confusion matrices will change false-dispatch and missed-cleanable rates substantially once measured data is collected.
