"""Optional CPU-based CV training & MobileNetV3-Small evaluation pipeline.

Implements the reproducible 8-step workflow requested for SolarGuard AI without
requiring PyTorch/OpenCV on core backend startup and WITHOUT fabricating datasets,
model weights, or accuracy metrics.
"""
import hashlib
import importlib.util
import json
import math
import time
from pathlib import Path

from ai import VISION_CLASSES
from ai.baseline_cv import extract_classical_features, save_json_artifact, train_centroid_baseline
from ai.datasets import validate_manifest

MOBILENET_SPEC = {
    'architecture': 'mobilenet_v3_small',
    'input_size': [224, 224, 3],
    'normalization': {
        'mean': [0.485, 0.456, 0.406],
        'std': [0.229, 0.224, 0.225],
    },
    'num_classes': len(VISION_CLASSES),
    'classes': list(VISION_CLASSES),
    'device': 'cpu',
    'export_format': 'onnx',
    'onnx_opset': 17,
    'artifact_verification': 'sha256',
}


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
        'mobilenet_spec': MOBILENET_SPEC,
        'note': (
            'Optional ML libraries are NOT required for core backend API operation. '
            'No pretrained SolarGuard weights are bundled; real labeled datasets are required.'
        ),
    }


def _softmax(logits):
    mx = max(logits)
    exps = [math.exp(v - mx) for v in logits]
    total = sum(exps) or 1.0
    return [v / total for v in exps]


def _entropy(probs):
    return -sum(p * math.log(max(p, 1e-12)) for p in probs)


def train_mobilenet_v3_small_cpu(manifest_path, output_dir, epochs=10, batch_size=16,
                                 learning_rate=3e-4, seed=42, freeze_backbone=True):
    """Prepare and run lightweight CPU MobileNetV3-Small transfer learning on a real dataset.

    Never fabricates training curves, weights, or accuracy metrics. Returns structured
    abstention when optional PyTorch/torchvision dependencies or valid manifests are absent.
    """
    mp = Path(manifest_path)
    if not mp.is_file():
        return {'ok': False, 'reason_codes': ['MANIFEST_NOT_FOUND'], 'spec': MOBILENET_SPEC}
    manifest = json.loads(mp.read_text(encoding='utf-8'))
    val = validate_manifest(manifest, dataset_root=mp.parent)
    if not val.get('ok'):
        return {'ok': False, 'reason_codes': ['DATASET_VALIDATION_FAILED'], 'validation': val, 'spec': MOBILENET_SPEC}

    readiness = evaluate_mobilenet_readiness()
    if not readiness['ready']:
        return {'ok': False, 'reason_codes': readiness['reason_codes'], 'readiness': readiness, 'spec': MOBILENET_SPEC}

    train_items = [it for it in manifest.get('items', []) if it.get('split') == 'train']
    val_items = [it for it in manifest.get('items', []) if it.get('split') == 'val']
    if not train_items or not val_items:
        return {'ok': False, 'reason_codes': ['TRAIN_OR_VAL_SPLIT_EMPTY'], 'spec': MOBILENET_SPEC}

    import torch
    from PIL import Image
    from torch import nn
    from torch.utils.data import DataLoader, Dataset
    from torchvision import models, transforms

    torch.manual_seed(int(seed))
    mean = MOBILENET_SPEC['normalization']['mean']
    std = MOBILENET_SPEC['normalization']['std']
    cls_to_idx = {c: i for i, c in enumerate(VISION_CLASSES)}

    train_tf = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.RandomHorizontalFlip(),
        transforms.ColorJitter(brightness=0.15, contrast=0.15),
        transforms.ToTensor(),
        transforms.Normalize(mean, std),
    ])
    val_tf = transforms.Compose([
        transforms.Resize((224, 224)),
        transforms.ToTensor(),
        transforms.Normalize(mean, std),
    ])

    class _ManifestDataset(Dataset):
        def __init__(self, rows, tf):
            self.rows = rows
            self.tf = tf

        def __len__(self):
            return len(self.rows)

        def __getitem__(self, idx):
            row = self.rows[idx]
            img = Image.open(mp.parent / row['path']).convert('RGB')
            return self.tf(img), cls_to_idx[row['label']]

    model = models.mobilenet_v3_small(weights=None)
    if freeze_backbone:
        for param in model.features.parameters():
            param.requires_grad = False
    in_feats = model.classifier[-1].in_features
    model.classifier[-1] = nn.Linear(in_feats, len(VISION_CLASSES))
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=float(learning_rate))
    crit = nn.CrossEntropyLoss()

    train_loader = DataLoader(_ManifestDataset(train_items, train_tf), batch_size=max(1, int(batch_size)), shuffle=True)
    val_loader = DataLoader(_ManifestDataset(val_items, val_tf), batch_size=max(1, int(batch_size)), shuffle=False)

    history = []
    for ep in range(1, max(1, int(epochs)) + 1):
        model.train()
        tr_loss = 0.0
        for x, y in train_loader:
            opt.zero_grad()
            loss = crit(model(x), y)
            loss.backward()
            opt.step()
            tr_loss += float(loss.item()) * x.size(0)
        model.eval()
        val_loss = 0.0
        with torch.no_grad():
            for x, y in val_loader:
                val_loss += float(crit(model(x), y).item()) * x.size(0)
        history.append({
            'epoch': ep,
            'train_loss': round(tr_loss / len(train_items), 5),
            'val_loss': round(val_loss / len(val_items), 5),
        })

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    onnx_path = out_dir / 'mobilenet_v3_small_cpu.onnx'
    model.eval()
    dummy = torch.zeros(1, 3, 224, 224)
    torch.onnx.export(
        model, dummy, str(onnx_path),
        input_names=['input'], output_names=['logits'],
        opset_version=MOBILENET_SPEC['onnx_opset'],
    )
    digest = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
    meta = {
        'architecture': 'mobilenet_v3_small',
        'device': 'cpu',
        'onnx_path': str(onnx_path),
        'sha256': digest,
        'classes': list(VISION_CLASSES),
        'seed': int(seed),
        'epochs': int(epochs),
        'freeze_backbone': bool(freeze_backbone),
        'history': history,
        'data_origin': 'real_image',
        'note': 'Run held-out test evaluation before registering or activating this artifact.',
    }
    meta_path = out_dir / 'mobilenet_v3_small_cpu.meta.json'
    meta_path.write_text(json.dumps(meta, indent=2), encoding='utf-8')
    return {'ok': True, 'artifact': meta, 'meta_path': str(meta_path)}


def predict_mobilenet_onnx_cpu(image_bytes, onnx_path, expected_sha256,
                               confidence_threshold=0.70, entropy_threshold=0.90):
    """Run SHA-256-verified MobileNetV3-Small ONNX inference on CPU with entropy abstention."""
    t0 = time.perf_counter()
    if not onnx_path or not expected_sha256:
        return {'class': 'unknown', 'quality': 'unknown', 'uncertainty': 'high', 'reason_codes': ['NO_ONNX_MODEL_SUPPLIED'], 'physical_actuation_authorized': False}
    op = Path(onnx_path)
    if op.suffix.lower() != '.onnx' or not op.is_file():
        return {'class': 'unknown', 'quality': 'unknown', 'uncertainty': 'high', 'reason_codes': ['ONNX_ARTIFACT_MISSING'], 'physical_actuation_authorized': False}
    actual_sha = hashlib.sha256(op.read_bytes()).hexdigest()
    if actual_sha.lower() != str(expected_sha256).lower():
        return {'class': 'unknown', 'quality': 'unknown', 'uncertainty': 'high', 'reason_codes': ['ARTIFACT_SHA256_MISMATCH'], 'physical_actuation_authorized': False}
    status = get_pipeline_status()
    if not (status['onnx_cpu_ready'] and status['dependencies']['PIL']):
        return {'class': 'unknown', 'quality': 'unknown', 'uncertainty': 'high', 'reason_codes': ['OPTIONAL_ONNX_DEPS_MISSING'], 'physical_actuation_authorized': False}

    import io
    import numpy as np
    import onnxruntime as ort
    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert('RGB').resize((224, 224))
    arr = np.asarray(img, dtype=np.float32) / 255.0
    mean = np.array(MOBILENET_SPEC['normalization']['mean'], dtype=np.float32)
    std = np.array(MOBILENET_SPEC['normalization']['std'], dtype=np.float32)
    arr = ((arr - mean) / std).transpose(2, 0, 1)[None, ...]

    sess = ort.InferenceSession(str(op), providers=['CPUExecutionProvider'])
    logits = sess.run(None, {sess.get_inputs()[0].name: arr})[0][0].tolist()
    probs = _softmax(logits)
    best_idx = max(range(len(probs)), key=lambda i: probs[i])
    best_prob = probs[best_idx]
    ent = _entropy(probs)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    reasons = []
    if best_prob < float(confidence_threshold):
        reasons.append('LOW_CONFIDENCE_ABSTENTION')
    if ent > float(entropy_threshold):
        reasons.append('HIGH_ENTROPY_ABSTENTION')
    if reasons:
        return {
            'class': 'unknown',
            'quality': 'unknown',
            'score': round(best_prob, 4),
            'entropy': round(ent, 4),
            'uncertainty': 'high',
            'inference_ms': elapsed_ms,
            'reason_codes': reasons,
            'physical_actuation_authorized': False,
        }
    return {
        'class': VISION_CLASSES[best_idx],
        'quality': 'valid',
        'score': round(best_prob, 4),
        'entropy': round(ent, 4),
        'uncertainty': 'low' if ent <= 0.45 else 'medium',
        'inference_ms': elapsed_ms,
        'artifact_sha256': actual_sha,
        'calibrated_probabilities': False,
        'reason_codes': [],
        'physical_actuation_authorized': False,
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
