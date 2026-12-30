"""Reproducible CLI for CPU training, validation, testing & SHA-256 model export.

v0.5.1 hardening:
- Uses the exact same `validate_and_crop_roi` + `extract_classical_features`
  (`PREPROCESS_VERSION`) as `ai.inference`.
- Rejects non-real (`synthetic_fixture`) or poor-quality samples unless
  `allow_nonreal_debug=True` is explicitly passed (which stamps `debug_nonreal: True`
  so the server refuses to register/activate it as an `evaluated` model).
"""
import argparse
import json
from pathlib import Path
import time

from ai.baseline_cv import (
    PREPROCESS_VERSION,
    extract_classical_features,
    predict_with_centroid,
    save_json_artifact,
    train_centroid_baseline,
)
from ai.capture import validate_and_crop_roi
from ai.datasets import group_split_items, validate_manifest
from ai.evaluation import evaluate_predictions
from ai.mobilenet_pipeline import evaluate_mobilenet_readiness
from ai.quality import assess_frame_quality


def train_and_evaluate(dataset_dir, out_dir, seed=42, abstention_distance=60.0,
                       allow_nonreal_debug=False):
    root = Path(dataset_dir)
    mp = root / 'manifest.json'
    if not mp.is_file():
        return {'ok': False, 'reason': 'MANIFEST_NOT_FOUND', 'path': str(mp)}

    manifest = json.loads(mp.read_text(encoding='utf-8'))
    items = manifest.get('items', [])
    if not items:
        return {'ok': False, 'reason': 'EMPTY_DATASET'}

    nonreal = [it for it in items if it.get('data_origin', 'real_image') != 'real_image']
    if nonreal and not allow_nonreal_debug:
        return {
            'ok': False,
            'reason': 'NONREAL_SAMPLES_FORBIDDEN',
            'nonreal_count': len(nonreal),
        }

    # Ensure grouped train/val/test splits exist without leakage
    if any(it.get('split') not in ('train', 'val', 'test') for it in items):
        items = group_split_items(items, seed=seed)
        manifest['items'] = items

    val_report = validate_manifest(manifest, base_dir=root)
    if not val_report['valid']:
        return {'ok': False, 'reason': 'DATASET_VALIDATION_FAILED', 'validation': val_report}

    import cv2

    def load_feats(split_name):
        rows = []
        skipped_quality = 0
        for it in items:
            if it.get('split') != split_name:
                continue
            img_p = root / it['path']
            frame = cv2.imread(str(img_p))
            if frame is None:
                continue
            target = validate_and_crop_roi(frame, it.get('roi')) if it.get('roi') is not None else frame
            qm = assess_frame_quality(target)
            if qm.get('quality') != 'valid' and not allow_nonreal_debug:
                skipped_quality += 1
                continue
            f = extract_classical_features(target)
            if f.get('ok'):
                rows.append({'id': it.get('id', it['path']), 'label': it['label'], 'features': f['features']})
        return rows, skipped_quality

    train_rows, skip_tr = load_feats('train')
    val_rows, skip_va = load_feats('val')
    test_rows, skip_te = load_feats('test')
    model = train_centroid_baseline(train_rows)
    if not model.get('ok'):
        return {'ok': False, 'reason': model.get('reason', 'TRAIN_FAILED')}

    model['preprocess_version'] = PREPROCESS_VERSION
    model['data_origin'] = 'synthetic_fixture' if (nonreal or allow_nonreal_debug) else 'real_image'
    model['debug_nonreal'] = bool(nonreal or allow_nonreal_debug)
    model['dataset_version'] = manifest.get('dataset_version', 'local-v1')

    out = Path(out_dir)
    saved = save_json_artifact(model, out / 'classical_centroid_v1.json')

    def eval_split(rows, split_name):
        if not rows:
            return None
        recs = []
        for r in rows:
            t0 = time.perf_counter()
            pred = predict_with_centroid(model, r['features'], abstention_distance=abstention_distance)
            recs.append({
                'item_id': r['id'],
                'y_true': r['label'],
                'y_pred': pred['class'],
                'latency_ms': (time.perf_counter() - t0) * 1000.0,
            })
        return evaluate_predictions(
            recs,
            dataset_version=manifest.get('dataset_version', 'local-v1'),
            model_version=model['model_version'],
            split=split_name,
            data_origin='synthetic_fixture' if model['debug_nonreal'] else 'real_image',
        )

    report = {
        'ok': True,
        'artifact': saved,
        'preprocess_version': PREPROCESS_VERSION,
        'debug_nonreal': model['debug_nonreal'],
        'skipped_poor_quality': {'train': skip_tr, 'val': skip_va, 'test': skip_te},
        'class_counts_train': model['class_counts'],
        'val_evaluation': eval_split(val_rows, 'val'),
        'test_evaluation': eval_split(test_rows, 'test'),
        'mobilenet_v3_small': evaluate_mobilenet_readiness(),
    }
    (out / 'evaluation_report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description='Train & evaluate SolarGuard classical CV baseline on CPU')
    parser.add_argument('--dataset', default='datasets', help='Local dataset directory outside Git')
    parser.add_argument('--out', default='models_local', help='Output directory for verified JSON artifact')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--threshold', type=float, default=60.0)
    parser.add_argument('--allow-nonreal-debug', action='store_true', help='Debug only; marks artifact non-deployable')
    args = parser.parse_args()
    print(json.dumps(train_and_evaluate(
        args.dataset, args.out, seed=args.seed,
        abstention_distance=args.threshold,
        allow_nonreal_debug=args.allow_nonreal_debug,
    ), indent=2))


if __name__ == '__main__':
    main()
