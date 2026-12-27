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
