"""Optional CPU-based CV training & MobileNetV3-Small evaluation pipeline.

Implements the reproducible 8-step workflow requested for SolarGuard AI without
requiring PyTorch/OpenCV on core backend startup and WITHOUT fabricating datasets,
model weights, or accuracy metrics.
"""
import importlib.util
import json
from pathlib import Path

from ai.baseline_cv import extract_classical_features, save_json_artifact, train_centroid_baseline
from ai.datasets import validate_manifest


def _has_module(name):
    return importlib.util.find_spec(name) is not None


def get_pipeline_status():
    """Report which optional CPU vision/ML libraries are actually installed locally."""
    deps = {
        'PIL': _has_module('PIL'),
        'cv2': _has_module('cv2'),
        'numpy': _has_module('numpy'),
        'torch': _has_module('torch'),
        'torchvision': _has_module('torchvision'),
        'onnxruntime': _has_module('onnxruntime'),
    }
    return {
        'classical_opencv_ready': deps['cv2'] and deps['numpy'],
        'mobilenet_v3_small_ready': deps['torch'] and deps['torchvision'] and deps['PIL'],
        'onnx_cpu_ready': deps['onnxruntime'] and deps['numpy'],
        'dependencies': deps,
        'note': (
            'Optional ML libraries are NOT required for core backend API operation. '
            'No pretrained SolarGuard weights are bundled; real labeled datasets are required.'
        ),
    }


def evaluate_mobilenet_readiness():
    """Evaluate readiness for optional MobileNetV3-Small transfer learning on CPU."""
    status = get_pipeline_status()
    if not status['mobilenet_v3_small_ready']:
        return {
            'ready': False,
            'architecture': 'mobilenet_v3_small',
            'reason_codes': ['OPTIONAL_TORCH_DEPS_MISSING'],
            'required_packages': ['torch', 'torchvision', 'Pillow'],
            'note': 'Install CPU-only PyTorch & torchvision only when training on a real labeled dataset.',
        }
    return {
        'ready': True,
        'architecture': 'mobilenet_v3_small',
        'device': 'cpu',
        'reason_codes': [],
        'export_format': 'onnx_or_torchscript_with_sha256',
        'note': 'Transfer learning runtime detected; supply a validated leak-free real-image manifest to train.',
    }


def run_training_pipeline(manifest_path, output_dir, model_choice='classical_opencv'):
    """Execute the 8-step CPU training pipeline safely; abstains honestly if data/deps missing."""
    steps = []
    mp = Path(manifest_path)
    if not mp.is_file():
        return {
            'ok': False,
            'model_choice': model_choice,
            'reason_codes': ['MANIFEST_NOT_FOUND'],
            'steps': [{'step': '1_manifest_load', 'ok': False, 'detail': str(mp)}],
        }

    manifest = json.loads(mp.read_text(encoding='utf-8'))
    val = validate_manifest(manifest, dataset_root=mp.parent)
    steps.append({'step': '2_quality_and_leakage_validation', 'ok': val['ok'], 'errors': val.get('errors', [])})
    if not val['ok']:
        return {
            'ok': False,
            'model_choice': model_choice,
            'reason_codes': ['DATASET_VALIDATION_FAILED'],
            'validation': val,
            'steps': steps,
        }

    if model_choice == 'mobilenet_v3_small':
        mb = evaluate_mobilenet_readiness()
        steps.append({'step': '6_mobilenet_v3_small_check', 'ok': mb['ready'], 'detail': mb['reason_codes']})
        return {
            'ok': False,
            'model_choice': model_choice,
            'reason_codes': mb['reason_codes'] or ['REAL_TRAINING_SESSION_REQUIRED'],
            'readiness': mb,
            'steps': steps,
        }

    status = get_pipeline_status()
    if not status['classical_opencv_ready']:
        steps.append({'step': '5_classical_baseline', 'ok': False, 'detail': 'OPTIONAL_AI_DEPS_MISSING'})
        return {
            'ok': False,
            'model_choice': model_choice,
            'reason_codes': ['OPTIONAL_AI_DEPS_MISSING'],
            'status': status,
            'steps': steps,
        }

    import cv2

    items = manifest.get('items', [])
    train_feats = []
    for item in items:
        if item.get('split') != 'train':
            continue
        img_path = mp.parent / item['path']
        if not img_path.is_file():
            continue
        frame = cv2.imread(str(img_path))
        if frame is None:
            continue
        res = extract_classical_features(frame)
        if res.get('ok'):
            train_feats.append({'label': item['label'], 'features': res['features']})

    model = train_centroid_baseline(train_feats)
    if not model.get('ok'):
        steps.append({'step': '5_classical_baseline', 'ok': False, 'detail': model.get('reason')})
        return {'ok': False, 'model_choice': model_choice, 'reason_codes': [model.get('reason', 'TRAIN_FAILED')], 'steps': steps}

    out_path = Path(output_dir) / 'classical_centroid_v1.json'
    saved = save_json_artifact(model, out_path)
    steps.append({'step': '7_export_verified_artifact', 'ok': True, 'sha256': saved['sha256']})
    return {
        'ok': True,
        'model_choice': model_choice,
        'artifact': saved,
        'class_counts': model['class_counts'],
        'steps': steps,
        'note': 'Run ai.evaluation.evaluate_predictions on held-out val/test splits before registering as evaluated.',
    }
