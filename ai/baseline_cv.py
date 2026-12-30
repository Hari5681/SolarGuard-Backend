"""E1 — Reproducible classical image-feature baseline & safe JSON artifact loader.

No fake weights, fabricated datasets, or invented accuracy metrics are included.
Requires optional OpenCV + NumPy to extract features from real labeled images;
otherwise returns structured abstention codes cleanly without affecting core API.
"""
import hashlib
import json
from pathlib import Path

from ai import VISION_CLASSES

BASELINE_VERSION = 'classical-rgb-v1.1'
PREPROCESS_VERSION = 'rgb-roi-resize-256-v1'
PREPROCESS_SIZE = (256, 256)
FORBIDDEN_EXTS = ('.pkl', '.pickle', '.joblib', '.dill', '.marshal')


def preprocess_frame(frame_bgr):
    """Canonical preprocessing shared identically between training AND inference."""
    try:
        import cv2
    except ImportError:
        return None
    if frame_bgr is None:
        return None
    h, w = frame_bgr.shape[:2]
    if h < 16 or w < 16:
        raise ValueError(f'Frame too small for preprocessing ({w}x{h}; min 16x16)')
    return cv2.resize(frame_bgr, PREPROCESS_SIZE, interpolation=cv2.INTER_AREA)


def extract_classical_features(frame_bgr):
    """Extract simple interpretable RGB/luminance/edge features (requires optional cv2 + numpy)."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return {'ok': False, 'reason': 'OPTIONAL_AI_DEPS_MISSING'}
    proc = preprocess_frame(frame_bgr)
    hsv = cv2.cvtColor(proc, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(proc, cv2.COLOR_BGR2GRAY)
    return {
        'ok': True,
        'preprocess_version': PREPROCESS_VERSION,
        'features': {
            'mean_r': float(np.mean(proc[:, :, 2])),
            'mean_g': float(np.mean(proc[:, :, 1])),
            'mean_b': float(np.mean(proc[:, :, 0])),
            'mean_sat': float(np.mean(hsv[:, :, 1])),
            'mean_val': float(np.mean(hsv[:, :, 2])),
            'std_val': float(np.std(hsv[:, :, 2])),
            'glare_ratio': float(np.mean(gray >= 245)),
            'dark_ratio': float(np.mean(gray <= 35)),
            'blur_laplacian_var': float(cv2.Laplacian(gray, cv2.CV_64F).var()),
        },
    }


def save_json_artifact(artifact_dict, path):
    """Save a safe JSON model artifact and return its SHA-256 digest."""
    p = Path(path)
    if p.suffix.lower() in FORBIDDEN_EXTS:
        raise ValueError(f'Unsafe artifact extension rejected: {p.suffix}')
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(artifact_dict, sort_keys=True, indent=2).encode('utf-8')
    p.write_bytes(raw)
    return {'path': str(p), 'sha256': hashlib.sha256(raw).hexdigest()}


def load_verified_json_artifact(path, expected_sha256):
    """Load a JSON prototype artifact only after verifying SHA-256 integrity (no pickle!)."""
    p = Path(path)
    if p.suffix.lower() in FORBIDDEN_EXTS:
        raise ValueError(f'Unsafe artifact extension rejected: {p.suffix}')
    if not p.is_file():
        raise ValueError('Model artifact not found')
    raw = p.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if not isinstance(expected_sha256, str) or actual.lower() != expected_sha256.lower():
        raise ValueError('Model artifact SHA-256 mismatch')
    obj = json.loads(raw.decode('utf-8'))
    if not isinstance(obj, dict) or obj.get('format') != 'solarguard-json-prototype-v1':
        raise ValueError('Unsupported model artifact format')
    return obj


def train_centroid_baseline(feature_samples):
    """Train a simple per-class mean-prototype baseline on extracted real labeled features.

    `feature_samples`: list of `{label, features}` from the `train` split ONLY.
    """
    if not feature_samples:
        return {'ok': False, 'reason': 'NO_TRAINING_SAMPLES'}
    grouped = {}
    for row in feature_samples:
        lbl = row.get('label')
        feats = row.get('features')
        if lbl not in VISION_CLASSES or not isinstance(feats, dict):
            continue
        grouped.setdefault(lbl, []).append(feats)
    if not grouped:
        return {'ok': False, 'reason': 'NO_VALID_TRAINING_SAMPLES'}
    prototypes = {}
    for lbl, rows in sorted(grouped.items()):
        keys = sorted(rows[0].keys())
        prototypes[lbl] = {k: round(sum(float(r[k]) for r in rows) / len(rows), 6) for k in keys}
    return {
        'ok': True,
        'format': 'solarguard-json-prototype-v1',
        'model_version': BASELINE_VERSION,
        'preprocess_version': PREPROCESS_VERSION,
        'class_counts': {k: len(v) for k, v in sorted(grouped.items())},
        'prototypes': prototypes,
    }


def predict_with_centroid(artifact, features, abstention_distance=60.0):
    """Classify feature dict against verified JSON prototype model; abstains when uncertain."""
    if not artifact or artifact.get('format') != 'solarguard-json-prototype-v1':
        return {'class': 'unknown', 'quality': 'unknown', 'score': None, 'reason_codes': ['NO_TRAINED_VISION_MODEL_INSTALLED']}
    prototypes = artifact.get('prototypes', {})
    if not prototypes:
        return {'class': 'unknown', 'quality': 'unknown', 'score': None, 'reason_codes': ['EMPTY_MODEL_PROTOTYPES']}
    best_cls, best_dist = 'unknown', float('inf')
    for cls, proto in prototypes.items():
        dist = sum((float(features.get(k, 0.0)) - float(v)) ** 2 for k, v in proto.items()) ** 0.5
        if dist < best_dist:
            best_cls, best_dist = cls, dist
    if best_dist > abstention_distance:
        return {'class': 'unknown', 'quality': 'unknown', 'score': None, 'distance': round(best_dist, 4), 'reason_codes': ['HIGH_DISTANCE_ABSTENTION']}
    return {'class': best_cls, 'quality': 'valid', 'score': None, 'distance': round(best_dist, 4), 'model_version': artifact.get('model_version'), 'reason_codes': []}
