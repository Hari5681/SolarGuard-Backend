# Open-Source Dependency Evaluation — SolarGuard AI v0.8

Evaluation conducted against official upstream repositories, late-2026 stable releases, Python/browser compatibility, SPDX licenses, maintenance posture, resource profile, and security considerations.

> **Guiding principle:** Keep the core SolarGuard backend runnable with **Python 3.10+ stdlib only** and the web dashboard runnable with **Flask + Jinja2 + dependency-free HTML/CSS/SVG/JS** (strict CSP `script-src 'self'`, offline-first, zero CDN supply-chain risk). External libraries are integrated strictly as **optional, pinned extras** behind clean adapters with safe fallbacks and honest status reporting.

## Evaluation Matrix

| Official Repository | Verified Release | License | Compatibility | Maintenance & Resource Profile | Security / Advisory Notes | Decision in v0.8 |
|---|---|---|---|---|---|---|
| [pvlib/pvlib-python](https://github.com/pvlib/pvlib-python) | `0.16.2` (Dec 2026) | BSD-3-Clause | Python `>=3.11` (`numpy`/`pandas`/`scipy` stack) | Active NumFOCUS project; moderate install (~80–150 MB with SciPy) | Pure computation, low attack surface; pin exact version | **Optional adapter** in `backend/engines/solar_physics.py`. Core uses PVWatts-style stdlib equations; enables `pvlib` transparently when installed. |
| [opencv/opencv](https://github.com/opencv/opencv) (`opencv-python-headless`) | `5.1.0.95` (Nov 2026) | Apache-2.0 | Python `>=3.9` (verified in `.venv-ai` on Python 3.13/Win64) | Very active; headless wheel avoids GUI libs (~40–60 MB) | Use `opencv-python-headless` with strict decode pixel/size limits | **Adopted (optional AI extra)** in `ai/` (`capture.py`, `quality.py`, `baseline_cv.py`). |
| [scikit-learn/scikit-learn](https://github.com/scikit-learn/scikit-learn) | `1.10.0` (Dec 2026) | BSD-3-Clause | Python `>=3.11` (`numpy`/`scipy`/`joblib`) | Very active; ~45–80 MB | Avoid loading untrusted `pickle`/`joblib` artifacts — verify SHA-256 & `models_dir` containment | **Optional adapter** in `backend/engines/ml_candidates.py` (`IsolationForest` baseline candidate, deferred until real labeled telemetry exists). |
| [microsoft/onnxruntime](https://github.com/microsoft/onnxruntime) | `1.32.0` (Nov 2026) | MIT | Python `>=3.10`, CPU wheels | Very active; ~20–35 MB CPU wheel | Validate artifact SHA-256 & `is_relative_to(models_dir)` before `InferenceSession` | **Optional adapter** in `backend/engines/ml_candidates.py` (CPU provider only; activated only once a MobileNetV3-Small/lightweight ONNX model is trained on real images). |
| [online-ml/river](https://github.com/online-ml/river) | `0.28.0` (Dec 2026) | BSD-3-Clause | Python `>=3.10` | Active research-maintained streaming ML library; small footprint | Lightweight pure-Python/Cython; keep model state bounded in memory | **Optional adapter** in `backend/engines/ml_candidates.py` (`HalfSpaceTrees` / `ADWIN` streaming drift candidate, deferred until real continuous logs exist). |
| [chartjs/Chart.js](https://github.com/chartjs/Chart.js) | `4.6.3` / `4.6.4` (Dec 2026) | MIT | Modern ES2020+ browsers (~65 KB gzipped) | Very active; well-documented Canvas charting | Zero backend exposure; if used, must be self-hosted (never unpinned CDN) to preserve offline CSP | **Evaluated — not vendored.** Existing dependency-free SVG/Canvas engine (`app/static/js/charts.js`) now covers line, donut, bar, scatter, timeline, and confusion matrix with zero JS supply-chain cost, instant load, and missing-data gap integrity. Revisit if >50k live points/chart are required. |
| [leeoniya/uPlot](https://github.com/leeoniya/uPlot) | `1.6.32` | MIT | Modern browsers (~45 KB min, ~16 KB gzipped) | Mature, very low CPU/memory Canvas time-series renderer | Small self-hosted bundle | **Deferred.** Useful only for high-frequency multi-month (>100k sample) zooming; current SQLite views stay well within SVG/Canvas performance budgets. |
| [eclipse-mosquitto/mosquitto](https://github.com/eclipse-mosquitto/mosquitto) | `2.1.4` | EPL-2.0 / EDL-1.0 dual | Native broker (Windows/Linux/Docker) | Industry-standard lightweight C broker (<10 MB RAM) | Require TLS + per-device credentials + ACLs (`allow_anonymous false`) on LAN; never expose unauthenticated port `1883` | **Optional external broker.** Not required for localhost HTTP REST mode; supported via optional `mqtt_adapter.py`. |
| [eclipse-paho/paho.mqtt.python](https://github.com/eclipse-paho/paho.mqtt.python) | `2.2.0` (Nov 2026) | EPL-2.0 / EDL-1.0 dual | Python `>=3.8` (`CallbackAPIVersion.VERSION2`) | Active Eclipse project; tiny pure-Python wheel (<1 MB) | Enforce payload size caps, strict JSON `allow_nan=False`, TLS, and canonical envelope validation before `store.ingest()` | **Optional adapter** in `backend/communication/mqtt_adapter.py` using the exact same `v0.1` contract as REST `/api/v1/ingest`. |
| [open-telemetry/opentelemetry-python](https://github.com/open-telemetry/opentelemetry-python) | `1.46.2` (Dec 2026) | Apache-2.0 | Python `>=3.10` | Very active CNCF project; moderate dependency tree (API/SDK/OTLP exporters) | Avoid leaking bearer tokens/secrets in span attributes or headers | **Deferred (lightweight stdlib timing kept).** Current single-node REST latency is measured directly via stdlib `time.perf_counter()` and structured security audit logs without collector overhead. |

## Attribution & License Notices

No external repository source code has been copied into SolarGuard-Backend or SolarGuard-Web. All optional dependencies above are consumed strictly through their documented public APIs if installed in a local virtual environment:

- **Apache-2.0:** OpenCV (`opencv-python-headless`), OpenTelemetry Python (deferred)
- **BSD-3-Clause:** `pvlib-python`, `scikit-learn`, `river`, `numpy`
- **MIT:** `onnxruntime`, `Chart.js` (evaluated), `uPlot` (evaluated), `Pillow` (MIT-CMU / HPND)
- **EPL-2.0 / EDL-1.0:** `eclipse-mosquitto`, `paho-mqtt`
- **Core Stack (already installed):** Python 3 (PSF), Flask (BSD-3-Clause), Jinja2 (BSD-3-Clause), Werkzeug (BSD-3-Clause), httpx (BSD-3-Clause)

## Why No Mandatory Heavy Stack

1. **Reproducibility & Grading:** Any reviewer can clone and run `python -m unittest discover -s tests` on pure Python stdlib with zero network access or multi-hundred-MB downloads.
2. **Offline Hardware Safety:** On a laptop connected directly to an ESP32 LAN, there is no dependency on cloud brokers, CDNs, or GPU drivers.
3. **Honest AI Readiness:** Installing `scikit-learn`, `river`, or `onnxruntime` does not create accuracy. Every adapter explicitly abstains or reports `not_installed` / `untrained` until genuine labeled hardware data is collected and held-out evaluated.

## v0.8.3 Measured Verification (`pvlib 0.16.2` & OpenCV `5.1.0.95`)

- **pvlib parity check** (6 points across `G=200–1000 W/m²`, `T_amb=22–38 °C`, `soiling=0–0.30`, `shading=0–0.25`, uncalibrated 10 Wp synthetic bench spec): **`max_diff = 0.000000 W`** between `pvwatts_stdlib` (`0.09 ms` for 6 calls) and `pvlib.pvsystem.pvwatts_dc` (`1086.58 ms` including first import).
- **Metadata latency & memory optimization:** Switched `_pvlib_version()` from `import pvlib` to `importlib.metadata.version('pvlib')`. Measured `/web-api/physics/model` dropped from **`1921 ms` → `12 ms`**, and idle backend working-set RAM dropped from **`125.9 MB` → `29.6 MB`**.
- **OpenCV CPU probe (`640×480` synthetic frame, 10 iterations):** 9-feature baseline `p50=2.065 ms`, `p95=2.623 ms`; 14-feature extended `p50=4.142 ms`, `p95=4.574 ms`; centroid lookup `p50=0.023 ms`. **`accuracy_claim: null`** (NOT trained model accuracy).
