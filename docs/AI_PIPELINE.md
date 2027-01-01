# SolarGuard AI — Modular AI Pipeline (Stage D)

**Evidence state:** `HOST-TESTED / INTERFACE ONLY`. Zero trained model weights, real labeled images, or measured accuracy numbers are bundled.

## Architecture (`ai/`, zero mandatory dependencies)
- `ai/__init__.py` — Canonical visual classes: `apparently_clean`, `visible_soiling`, `visible_debris`, `shading`, `visible_damage`, `unknown`.
- `ai/quality.py` — Pure-Python PNG/JPEG binary header dimension parser (`MIN_IMAGE_DIM=16`, `MAX_IMAGE_DIM=8192`, `MAX_IMAGE_PIXELS=16.7 MP`) + optional OpenCV brightness/glare/blur quality checks.
- `ai/capture.py` — Optional OpenCV USB webcam / image capture adapter + uncalibrated `SG-P01`–`SG-P03` ROI configuration registry. Existing webcam is a candidate only; backend startup never requires a camera or OpenCV.
- `ai/datasets.py` — Manifest validation, SHA-256 hashing, duplicate detection, class balance summary, and leak-free `(session_id, scene_id)` grouped `train`/`val`/`test` splitting. Keep private images and raw datasets outside Git.
- `ai/inference.py` — Lightweight CPU model candidate comparison (`classical_opencv_baseline` → `mobilenet_v3_small` → `efficientnet_lite0`) and honest inference entry point returning `NO_TRAINED_VISION_MODEL_INSTALLED` when no verified evaluated model is registered.
- `ai/evaluation.py` — Confusion matrix, per-class precision/recall/F1, macro F1, false-cleaning recommendation rate, abstention rate & coverage, latency, failure-case list, strict `val`/`test` split enforcement, and `synthetic_fixture` vs `real_image` provenance tag.

## Limitations & Safety
- RGB imagery **cannot** reliably detect internal electrical faults or thermal hotspots.
- Unsafe model serialization formats (`.pkl`, `.pickle`, `.joblib`, `.dill`, `.marshal`) are rejected by `verify_artifact_sha256()`.
- AI recommendations never authorize physical motor or charging actuation (`403 HARDWARE_ACTUATION_DISABLED`).

## Frontend / Mobile AI & Evidence Endpoints
- `GET /api/v1/ai/classes` (`read`)
- `GET /api/v1/ai/roi-config` (`read`)
- `GET /api/v1/ai/candidates` (`read`)
- `GET /api/v1/ai/models` (`read`)
- `GET /api/v1/ai/decisions` (`read`)
- `GET /api/v1/evidence` (`read`)
- `POST /api/v1/evidence/upload` (`evidence:upload`) — validates magic bytes, real PNG/JPEG dimensions, pixel cap, 5 MB cap, sanitized filename, SHA-256.
- `POST /api/v1/evidence/review` (`evidence:upload`) — explicit human inspection label.
- `POST /api/v1/ai/dataset/validate` (`ai:fuse`)
- `POST /api/v1/ai/evaluate` (`ai:fuse`)
- `POST /api/v1/ai/infer` (`ai:fuse`)
- `POST /api/v1/ai/fuse` (`ai:fuse`) — `fusion-rules-v1.2` with `reinspection_required`, fault history & cleaning recovery history checks.


## v0.5 AI Runtime, USB Camera & Local Dataset Guide

- **Dedicated AI environment (optional):** `.venv-ai/` (`.gitignore`d) with `opencv-python-headless 5.1.0`, `numpy 2.6.0`, and `Pillow 13.0.0`. Core backend still passes **80/80 tests (1 skipped)** with pure Python 3.12 stdlib alone.
- **Observed USB webcam check:** `PC Camera` (`USB\VID_AB20&PID_1276&MI_00`, index `0`, `640x480` 0.3 MP) detected via Windows DirectShow (`CAP_DSHOW`). Initial dark indoor frame measured `brightness=0.87`, `glare_ratio=0.0`, `blur_variance=5.31` -> honestly rejected as `quality="unknown"` (`IMAGE_TOO_DARK`, `IMAGE_BLUR`).
- **Real CPU inference runtime (`ai/inference.py`):** Replaced `INFERENCE_RUNTIME_NOT_ATTACHED`. Loads SHA-256-verified `solarguard-json-prototype-v1` artifacts, clamps/crops ROI, checks image quality, extracts classical features, reports distance-based uncertainty (`low`/`medium`/`high`) and measured `inference_ms` (**median `31.31 ms` for `640x480` on CPU**), and abstains on missing/tampered artifacts or poor quality.
- **What you must collect to train a real model:**
  1. Place the Zebronics webcam in steady daylight facing **P01, P02, and P03** (clear focus, no direct glare).
  2. Capture images across **at least 3 separate sessions/lighting conditions** via **AI & Faults -> USB camera preview & ROI capture** (or upload files).
  3. Label samples in **AI & Faults -> Models & Pipeline -> Local dataset collection & labeling** (`apparently_clean`, `visible_soiling`, `visible_debris`, `shading`, `visible_damage`, `unknown`). Datasets stay outside Git (`SOLARGUARD_DATASET_DIR`).
  4. Aim for 30+ diverse images per class across multiple sessions, click **Assign grouped split**, then run:
     ```powershell
     .\.venv-ai\Scripts\python.exe -m ai.train_cli --dataset "$env:SOLARGUARD_DATASET_DIR" --out models_local
     ```
  5. Only evaluate MobileNetV3-Small (`torch`/`torchvision` CPU) once hundreds of session-diverse labeled images per class are collected.


## v0.5.1 AI Reliability & Security Hardening

- **No client artifact overrides:** `POST /api/v1/ai/infer` returns HTTP `403 CLIENT_ARTIFACT_OVERRIDE_FORBIDDEN` if the caller supplies `artifact_path`, `expected_sha256`, `artifact`, or `sha256`, and logs the attempt in `security_audit`.
- **Full evidence verification before inference:** `verify_evidence_for_inference()` enforces existence, `panel_id`, `data_origin`, `sim_run_id` isolation, `{panel_id}-ROI`, `config_rev`, timestamp freshness, persisted disk file inside `evidence_dir`, and SHA-256 integrity.
- **Model lifecycle & RBAC (`model:manage`, admin-only):** Atomic `register`, `activate`, and `rollback` (`model_registry` + `model_audit`, schema **v7**). Refuses `debug_nonreal` artifacts, paths outside `SOLARGUARD_MODELS_DIR`, and `preprocess_version` mismatches.
- **Persistent inference history (`ai_inferences`):** Every inference and abstention is stored with `model_version`, `artifact_sha256`, `evidence_id`, `panel_id`, `data_origin`, `sim_run_id`, `inference_ms`, `uncertainty`, and `reason_codes`. Valid non-unknown predictions update `evidence_items` for auditable fusion.
- **Shared preprocessing & strict ROI:** `PREPROCESS_VERSION = 'rgb-roi-resize-256-v1'` (`256x256` `INTER_AREA`) is shared identically by training and inference. `validate_and_crop_roi()` strictly rejects negative, non-integer, too-small, and out-of-bounds ROIs.
- **Concurrency-safe dataset manifest:** `manifest.lock` cross-thread/process lock + atomic temp-file `os.replace()`. Rejects poor-quality frames by default (`reject_poor_quality=True`) and blocks synthetic/non-real samples from verified real training (`NONREAL_SAMPLES_FORBIDDEN`).
- **CI matrix:** Added `With OpenCV, NumPy & Pillow (AI Runtime)` job to `.github/workflows/ci.yml`.


## v0.8 Advanced AI Intelligence & Configurable Diagnostics

- **Extended OpenCV features (`ai/baseline_cv.py`, `classical-rgb-v1.2`):** Added `extract_extended_features()` (14 interpretable features: existing 9 RGB/HSV/glare/blur plus Canny `edge_density`, Shannon `color_entropy`, HSV ochre/dust `brown_yellow_ratio`, quartile `shadow_contrast`, and 4x4 `spatial_uniformity`).
- **Top-2 margin uncertainty:** `predict_with_centroid()` reports `distance`, `second_distance`, `margin`, and `uncertainty` (`low`/`medium`/`high`), abstaining with `AMBIGUOUS_CLASS_MARGIN` when two classes are too close.
- **MobileNetV3-Small CPU pipeline (`ai/mobilenet_pipeline.py`):** Added `MOBILENET_SPEC`, `train_mobilenet_v3_small_cpu()` (deterministic transfer learning with ONNX opset-17 export + SHA-256 metadata; honestly abstains with `OPTIONAL_TORCH_DEPS_MISSING` when PyTorch is absent), and `predict_mobilenet_onnx_cpu()` (SHA-256 verified `onnxruntime` CPU inference with softmax confidence & predictive-entropy abstention). Zero pretrained weights or fake metrics are bundled.
- **Evaluation & comparison (`ai/evaluation.py`):** Added `accuracy`, `balanced_accuracy`, `latency_p50_ms`, `latency_p95_ms`, `calibrated_probabilities: False`, and `compare_evaluations()` (refuses to compare mismatched `dataset_version`, `split`, or `data_origin`).
- **Configurable thresholds (SQLite schema **v8**, `backend/engines/thresholds.py`):** Persisted bounds-checked thresholds via `GET/POST /api/v1/analytics/thresholds` (`fault:state` RBAC for writes) covering `low_perf_ratio`, `recovery_perf_ratio`, `critical_perf_ratio`, `min_light_threshold`, `persistence_samples`, `temp_warning_c`, `decline_slope_threshold`, `cleaning_window_hours`, `robot_energy_wh`, and `battery_reserve_pct`.
- **Explainable anomaly & fusion (`anomaly.py` `rules-v1.3`, `fusion.py` `fusion-rules-v1.4`):** Added thermal derating warnings, `deficit_pct`, `explanation`, actionable `maintenance_steps` checklists, `confidence_note`, and `evidence_summary` (`physical_actuation_authorized` always `false`).
- **Before/after comparisons & priority optimization (`predictive.py` `stats-predictive-v1.2`):** Added `GET /api/v1/analytics/cleaning-comparison` (strictly origin-scoped; empty for `device` until verified real cleanings exist), `cleaning_priority_queue`, and `GET /api/v1/ai/diagnostics`.

## v0.8.1 Engineering Edition — Runtime Caching, Covering Index & Interactive Lab

- **Verified artifact cache (`ai/baseline_cv.py`):** Bounded thread-safe `_ARTIFACT_CACHE` (max 16 entries) keyed by `(resolved_path, expected_sha256, st_mtime_ns, st_size)` with `clear_artifact_cache()`. Immediately invalidates on file change or tamper; measured `1.68–1.97 ms` cold vs `0.49–1.00 ms` warm (avg of 50 loads).
- **CPU latency probe (`ai/inference.py`, `GET /api/v1/ai/benchmark-cpu`):** Measures real OpenCV 9-feature (`4.27–10.77 ms` p50), 14-feature (`7.89–19.57 ms` p50), and centroid lookup (`0.03–0.07 ms` p50) on a synthetic `640×480` frame (`accuracy_claim: null` — timing only, never accuracy).
- **SQLite covering index (`backend/database.py`):** Idempotent `idx_events_origin_type_node_id ON events(origin, message_type, node_id, id DESC)` verified via `EXPLAIN QUERY PLAN` (`SEARCH events USING INDEX idx_events_origin_type_node_id`), without bumping `SCHEMA_VERSION` (remains `8`).
- **Interactive Physics Simulation Lab (`simulator/lab/interactive.py`):** Reuses `PanelModel`, `BatteryModel`, and `WarehouseModel`; exposed at `POST /api/v1/simulation/interactive/step` and `POST /api/v1/simulation/interactive/reset` (`simulation:manage` RBAC; body drained on `/reset` to preserve HTTP/1.1 keep-alive). Emits canonical v0.1 envelopes strictly tagged `data_origin='simulated'` and never enables physical actuation. OpenAPI bumped to `0.8.1` (`71` paths).
