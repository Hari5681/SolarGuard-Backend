"""E1 — Reproducible classical image-feature baseline & safe JSON artifact loader.

No fake weights, fabricated datasets, or invented accuracy metrics are included.
Requires optional OpenCV + NumPy to extract features from real labeled images;
otherwise returns structured abstention codes cleanly without affecting core API.
"""
import hashlib
import json
import threading
from pathlib import Path

from ai import VISION_CLASSES

BASELINE_VERSION = 'classical-rgb-v1.2'
PREPROCESS_VERSION = 'rgb-roi-resize-256-v1'
EXTENDED_FEATURE_VERSION = 'opencv-extended-14-v1'
PREPROCESS_SIZE = (256, 256)
FORBIDDEN_EXTS = ('.pkl', '.pickle', '.joblib', '.dill', '.marshal')

_ARTIFACT_CACHE = {}
_ARTIFACT_CACHE_LOCK = threading.Lock()


def clear_artifact_cache():
    """Clear in-process verified JSON artifact cache."""
    with _ARTIFACT_CACHE_LOCK:
        _ARTIFACT_CACHE.clear()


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


def extract_extended_features(frame_bgr):
    """Extract 14 interpretable OpenCV features tailored for solar-panel diagnostics.

    Includes all 9 baseline RGB/HSV/glare/blur features plus edge density, Shannon
    entropy, dust-hue ratio, shadow contrast, and 4x4 spatial uniformity.
    """
    base = extract_classical_features(frame_bgr)
    if not base.get('ok'):
        return base
    import cv2
    import numpy as np

    proc = preprocess_frame(frame_bgr)
    hsv = cv2.cvtColor(proc, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(proc, cv2.COLOR_BGR2GRAY)

    edges = cv2.Canny(gray, 60, 150)
    edge_density = float(np.mean(edges > 0))

    hist = cv2.calcHist([gray], [0], None, [64], [0, 256]).ravel().astype(np.float64)
    probs = hist / max(1.0, float(hist.sum()))
    probs = probs[probs > 0]
    color_entropy = float(-np.sum(probs * np.log2(probs)))

    # Typical brown/ochre/yellow dust hue band (OpenCV H range 0..179)
    dust_mask = (hsv[:, :, 0] >= 8) & (hsv[:, :, 0] <= 35) & (hsv[:, :, 1] >= 45) & (hsv[:, :, 2] >= 50)
    brown_yellow_ratio = float(np.mean(dust_mask))

    q25, q75 = np.percentile(gray, [25, 75])
    shadow_contrast = float((q75 - q25) / 255.0)

    # 4x4 patch brightness std captures localized debris/shading vs uniform soiling
    grid = gray.reshape(4, 64, 4, 64).mean(axis=(1, 3))
    spatial_uniformity = float(np.std(grid) / 255.0)

    features = dict(base['features'])
    features.update({
        'edge_density': round(edge_density, 6),
        'color_entropy': round(color_entropy, 6),
        'brown_yellow_ratio': round(brown_yellow_ratio, 6),
        'shadow_contrast': round(shadow_contrast, 6),
        'spatial_uniformity': round(spatial_uniformity, 6),
    })
    return {
        'ok': True,
        'preprocess_version': PREPROCESS_VERSION,
        'feature_set_version': EXTENDED_FEATURE_VERSION,
        'features': features,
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
    """Load a JSON prototype artifact only after verifying SHA-256 integrity (no pickle!).

    Uses a bounded in-process cache keyed by (resolved_path, sha256, mtime_ns, size)
    so repeated CPU inferences skip redundant disk reads and JSON parsing while
    immediately invalidating if the underlying file changes.
    """
    p = Path(path)
    if p.suffix.lower() in FORBIDDEN_EXTS:
        raise ValueError(f'Unsafe artifact extension rejected: {p.suffix}')
    if not p.is_file():
        raise ValueError('Model artifact not found')
    stat = p.stat()
    resolved = str(p.resolve())
    exp = str(expected_sha256 or '').lower()
    cache_key = (resolved, exp, stat.st_mtime_ns, stat.st_size)
    with _ARTIFACT_CACHE_LOCK:
        cached = _ARTIFACT_CACHE.get(cache_key)
        if cached is not None:
            return cached
    raw = p.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if not isinstance(expected_sha256, str) or actual.lower() != exp:
        raise ValueError('Model artifact SHA-256 mismatch')
    obj = json.loads(raw.decode('utf-8'))
    if not isinstance(obj, dict) or obj.get('format') != 'solarguard-json-prototype-v1':
        raise ValueError('Unsupported model artifact format')
    with _ARTIFACT_CACHE_LOCK:
        if len(_ARTIFACT_CACHE) > 16:
            _ARTIFACT_CACHE.clear()
        _ARTIFACT_CACHE[cache_key] = obj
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


def predict_with_centroid(artifact, features, abstention_distance=60.0, min_margin=2.0):
    """Classify feature dict against verified JSON prototype model with top-2 margin abstention."""
    if not artifact or artifact.get('format') != 'solarguard-json-prototype-v1':
        return {'class': 'unknown', 'quality': 'unknown', 'score': None, 'uncertainty': 'high', 'reason_codes': ['NO_TRAINED_VISION_MODEL_INSTALLED']}
    prototypes = artifact.get('prototypes', {})
    if not prototypes:
        return {'class': 'unknown', 'quality': 'unknown', 'score': None, 'uncertainty': 'high', 'reason_codes': ['EMPTY_MODEL_PROTOTYPES']}
    ranked = []
    for cls, proto in prototypes.items():
        dist = sum((float(features.get(k, 0.0)) - float(v)) ** 2 for k, v in proto.items()) ** 0.5
        ranked.append((dist, cls))
    ranked.sort(key=lambda item: item[0])
    best_dist, best_cls = ranked[0]
    second_dist = ranked[1][0] if len(ranked) > 1 else None
    margin = (second_dist - best_dist) if second_dist is not None else None
    if best_dist > abstention_distance:
        return {
            'class': 'unknown',
            'quality': 'unknown',
            'score': None,
            'distance': round(best_dist, 4),
            'second_distance': round(second_dist, 4) if second_dist is not None else None,
            'margin': round(margin, 4) if margin is not None else None,
            'uncertainty': 'high',
            'reason_codes': ['HIGH_DISTANCE_ABSTENTION'],
        }
    if margin is not None and margin < float(min_margin):
        return {
            'class': 'unknown',
            'quality': 'unknown',
            'score': None,
            'distance': round(best_dist, 4),
            'second_distance': round(second_dist, 4),
            'margin': round(margin, 4),
            'uncertainty': 'high',
            'reason_codes': ['AMBIGUOUS_CLASS_MARGIN'],
        }
    ratio = best_dist / max(1e-6, float(abstention_distance))
    uncertainty = 'low' if ratio <= 0.45 and (margin is None or margin >= min_margin * 3) else ('medium' if ratio <= 0.80 else 'high')
    return {
        'class': best_cls,
        'quality': 'valid',
        'score': None,
        'distance': round(best_dist, 4),
        'second_distance': round(second_dist, 4) if second_dist is not None else None,
        'margin': round(margin, 4) if margin is not None else None,
        'uncertainty': uncertainty,
        'model_version': artifact.get('model_version'),
        'reason_codes': [],
    }
