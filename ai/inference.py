"""D4 — Lightweight CV architecture comparison & honest inference entry point.

NO fake weights, datasets, or accuracy numbers are bundled. Until a real dataset is
collected, labeled, evaluated, and registered with SHA-256 integrity verification,
inference always returns `NO_TRAINED_VISION_MODEL_INSTALLED`.
"""
import datetime as dt

MODEL_CANDIDATE_COMPARISON = [
    {
        'approach': 'classical_opencv_baseline',
        'cpu_feasibility': 'high',
        'data_requirement': 'low',
        'strengths': 'Interpretable color/texture/edge features, tiny footprint, fast CPU.',
        'limitations': 'Sensitive to lighting shifts, shadows, and glare; limited generalization.',
        'status': 'recommended_first_baseline',
    },
    {
        'approach': 'mobilenet_v3_small',
        'cpu_feasibility': 'medium_high',
        'data_requirement': 'medium (hundreds+ labeled session-diverse images per class)',
        'strengths': 'Strong accuracy/size balance via transfer learning; ONNX/TFLite CPU export.',
        'limitations': 'Requires real diverse dataset and calibration before deployment.',
        'status': 'recommended_ml_candidate',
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


def predict_panel_image(image_bytes=None, panel_id=None, registered_model=None):
    """Run panel RGB inference — honestly abstains when no evaluated verified model is installed."""
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    if not registered_model or registered_model.get('status') != 'evaluated':
        return {
            'panel_id': panel_id,
            'quality': 'unknown',
            'class': 'unknown',
            'score': None,
            'model_version': None,
            'reason_codes': ['NO_TRAINED_VISION_MODEL_INSTALLED'],
            'inferred_at': stamp,
            'physical_actuation_authorized': False,
        }
    return {
        'panel_id': panel_id,
        'quality': 'unknown',
        'class': 'unknown',
        'score': None,
        'model_version': registered_model.get('version'),
        'reason_codes': ['INFERENCE_RUNTIME_NOT_ATTACHED'],
        'inferred_at': stamp,
        'physical_actuation_authorized': False,
    }
