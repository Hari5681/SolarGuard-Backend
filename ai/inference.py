"""D4 — Lightweight CV architecture comparison & REAL SHA-256-verified CPU inference runtime.

No fake weights, fabricated datasets, or invented accuracy metrics are bundled.
When an evaluated, SHA-256-verified JSON prototype artifact is supplied, this runtime
decodes the real image, crops optional panel ROI, checks blur/glare/darkness quality,
extracts classical OpenCV features, runs classification, measures actual latency,
and safely abstains on unreliable evidence.
"""
import datetime as dt
import time

from ai.baseline_cv import (
    PREPROCESS_VERSION,
    extract_classical_features,
    extract_extended_features,
    load_verified_json_artifact,
    predict_with_centroid,
)
from ai.capture import validate_and_crop_roi
from ai.quality import MAX_IMAGE_PIXELS, assess_frame_quality, parse_image_dimensions

MODEL_CANDIDATE_COMPARISON = [
    {
        'approach': 'classical_opencv_baseline',
        'cpu_feasibility': 'high',
        'data_requirement': 'low',
        'strengths': 'Interpretable color/texture/edge features, tiny footprint, fast CPU.',
        'limitations': 'Sensitive to lighting shifts, shadows, and glare; limited generalization.',
        'status': 'implemented_cpu_runtime',
    },
    {
        'approach': 'mobilenet_v3_small',
        'cpu_feasibility': 'medium_high',
        'data_requirement': 'medium (hundreds+ labeled session-diverse images per class)',
        'strengths': 'Strong accuracy/size balance via transfer learning; ONNX/TFLite CPU export.',
        'limitations': 'Requires real diverse dataset and calibration before deployment.',
        'status': 'optional_transfer_learning_candidate',
    },
    {
        'approach': 'efficientnet_lite0',
        'cpu_feasibility': 'medium',
        'data_requirement': 'medium_high',
        'strengths': 'Competitive top-1 efficiency on edge CPUs.',
        'limitations': 'Higher latency than MobileNetV3-Small on modest CPUs.',
        'status': 'optional_comparison_candidate',
    },
]


def recommend_candidates():
    return {
        'selected_initial_path': 'classical_opencv_baseline -> mobilenet_v3_small (ONNX/TFLite CPU)',
        'gpu_required': False,
        'cloud_required': False,
        'candidates': MODEL_CANDIDATE_COMPARISON,
        'note': 'Final model selection must wait for real labeled session data and held-out metrics.',
    }


def _abstain(panel_id, reason_codes, stamp, model_version=None, evidence_id=None,
             quality_metrics=None, inference_ms=None, distance=None):
    return {
        'panel_id': panel_id,
        'evidence_id': evidence_id,
        'quality': 'unknown',
        'quality_metrics': quality_metrics,
        'class': 'unknown',
        'score': None,
        'distance': distance,
        'uncertainty': 'high',
        'model_version': model_version,
        'inference_ms': round(inference_ms, 3) if inference_ms is not None else None,
        'reason_codes': list(reason_codes),
        'inferred_at': stamp,
        'physical_actuation_authorized': False,
    }


def _distance_uncertainty(best_dist, threshold):
    if best_dist is None or not threshold or threshold <= 0:
        return 'high'
    ratio = float(best_dist) / float(threshold)
    if ratio <= 0.45:
        return 'low'
    if ratio <= 0.80:
        return 'medium'
    return 'high'


def predict_panel_image(image_bytes=None, panel_id=None, registered_model=None,
                        artifact_path=None, expected_sha256=None, evidence_id=None,
                        roi=None, abstention_distance=60.0):
    """Run real SHA-256-verified CPU image inference, or safely abstain."""
    t0 = time.perf_counter()
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')

    if not registered_model or registered_model.get('status') != 'evaluated':
        return _abstain(panel_id, ['NO_TRAINED_VISION_MODEL_INSTALLED'], stamp,
                        evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    model_version = registered_model.get('version')
    art_path = artifact_path or registered_model.get('artifact_path')
    art_sha = expected_sha256 or registered_model.get('sha256')
    if not art_path or not art_sha:
        return _abstain(panel_id, ['MODEL_ARTIFACT_METADATA_MISSING'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    try:
        artifact = load_verified_json_artifact(art_path, art_sha)
    except ValueError as exc:
        return _abstain(panel_id, ['ARTIFACT_INTEGRITY_FAILED', str(exc)], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    if artifact.get('debug_nonreal'):
        return _abstain(panel_id, ['DEBUG_NONREAL_ARTIFACT_REJECTED'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    if artifact.get('preprocess_version') != PREPROCESS_VERSION:
        return _abstain(panel_id, ['PREPROCESS_VERSION_MISMATCH'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    if not image_bytes:
        return _abstain(panel_id, ['NO_IMAGE_SUPPLIED'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    try:
        w, h, _ = parse_image_dimensions(image_bytes)
        if w * h > MAX_IMAGE_PIXELS:
            raise ValueError('Image exceeds pixel cap')
    except ValueError as exc:
        return _abstain(panel_id, ['INVALID_IMAGE', str(exc)], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    try:
        import cv2
        import numpy as np
    except ImportError:
        return _abstain(panel_id, ['OPENCV_NOT_INSTALLED'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        return _abstain(panel_id, ['IMAGE_DECODE_FAILED'], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    try:
        target = validate_and_crop_roi(frame, roi) if roi is not None else frame
    except ValueError as exc:
        return _abstain(panel_id, ['INVALID_ROI', str(exc)], stamp,
                        model_version=model_version, evidence_id=evidence_id,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)
    q_metrics = assess_frame_quality(target)
    if q_metrics.get('quality') != 'valid':
        return _abstain(panel_id, ['IMAGE_QUALITY_ABSTENTION', *q_metrics.get('reason_codes', [])],
                        stamp, model_version=model_version, evidence_id=evidence_id,
                        quality_metrics=q_metrics,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    feat_res = extract_classical_features(target)
    if not feat_res.get('ok'):
        return _abstain(panel_id, [feat_res.get('reason', 'FEATURE_EXTRACTION_FAILED')],
                        stamp, model_version=model_version, evidence_id=evidence_id,
                        quality_metrics=q_metrics,
                        inference_ms=(time.perf_counter() - t0) * 1000.0)

    pred = predict_with_centroid(artifact, feat_res['features'], abstention_distance=abstention_distance)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if pred.get('class') == 'unknown' or pred.get('quality') != 'valid':
        return _abstain(panel_id, pred.get('reason_codes', ['LOW_CONFIDENCE_ABSTENTION']),
                        stamp, model_version=model_version, evidence_id=evidence_id,
                        quality_metrics=q_metrics, inference_ms=elapsed_ms,
                        distance=pred.get('distance'))

    return {
        'panel_id': panel_id,
        'evidence_id': evidence_id,
        'quality': 'valid',
        'quality_metrics': q_metrics,
        'class': pred['class'],
        'score': None,  # Distance-based prototype; NOT a calibrated probability
        'distance': pred.get('distance'),
        'uncertainty': _distance_uncertainty(pred.get('distance'), abstention_distance),
        'model_version': artifact.get('model_version') or model_version,
        'preprocess_version': PREPROCESS_VERSION,
        'artifact_sha256': art_sha,
        'inference_ms': round(elapsed_ms, 3),
        'reason_codes': [],
        'inferred_at': stamp,
        'physical_actuation_authorized': False,
    }


def benchmark_cv_runtime(width=640, height=480, iterations=10):
    """Measure real CPU latency of OpenCV feature extraction + centroid lookup.

    Uses a deterministic synthetic gradient probe solely for timing — NEVER reports
    accuracy or substitutes for real labeled-dataset evaluation.
    """
    try:
        import numpy as np
    except ImportError:
        return {'ok': False, 'reason_codes': ['OPTIONAL_AI_DEPS_MISSING'], 'accuracy_claim': None}

    iters = max(3, min(40, int(iterations)))
    w = max(64, min(1280, int(width)))
    h = max(64, min(720, int(height)))
    probe = np.zeros((h, w, 3), dtype=np.uint8)
    probe[:, :, 0] = np.linspace(40, 180, w, dtype=np.uint8)[None, :]
    probe[:, :, 1] = np.linspace(60, 200, h, dtype=np.uint8)[:, None]
    probe[:, :, 2] = 120

    base_times, ext_times, pred_times = [], [], []
    # Warm-up call
    f_warm = extract_classical_features(probe)
    if not f_warm.get('ok'):
        return {'ok': False, 'reason_codes': [f_warm.get('reason', 'OPTIONAL_AI_DEPS_MISSING')], 'accuracy_claim': None}
    dummy_proto = {
        'format': 'solarguard-json-prototype-v1',
        'model_version': 'timing-probe-only',
        'prototypes': {
            'apparently_clean': {k: float(v) for k, v in f_warm['features'].items()},
            'visible_soiling': {k: float(v) + 12.0 for k, v in f_warm['features'].items()},
        },
    }
    for _ in range(iters):
        t0 = time.perf_counter()
        fb = extract_classical_features(probe)
        base_times.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        extract_extended_features(probe)
        ext_times.append((time.perf_counter() - t1) * 1000.0)

        t2 = time.perf_counter()
        predict_with_centroid(dummy_proto, fb['features'])
        pred_times.append((time.perf_counter() - t2) * 1000.0)

    def _p(vals, q):
        sv = sorted(vals)
        return round(sv[min(len(sv) - 1, int(len(sv) * q))], 3)

    return {
        'ok': True,
        'probe_resolution': f'{w}x{h}',
        'iterations': iters,
        'baseline_9_feat_p50_ms': _p(base_times, 0.5),
        'baseline_9_feat_p95_ms': _p(base_times, 0.95),
        'extended_14_feat_p50_ms': _p(ext_times, 0.5),
        'extended_14_feat_p95_ms': _p(ext_times, 0.95),
        'centroid_lookup_p50_ms': _p(pred_times, 0.5),
        'accuracy_claim': None,
        'note': 'CPU timing probe using a synthetic frame only — NOT model accuracy.',
    }
