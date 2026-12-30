"""Reproducible CLI for CPU training, validation, testing & SHA-256 model export.

Usage:
    .venv-ai\\Scripts\\python.exe -m ai.train_cli --dataset datasets --out models_local
"""
import argparse
import json
from pathlib import Path
import time

from ai.baseline_cv import extract_classical_features, predict_with_centroid, save_json_artifact, train_centroid_baseline
from ai.datasets import group_split_items, validate_manifest
from ai.evaluation import evaluate_predictions
from ai.mobilenet_pipeline import evaluate_mobilenet_readiness


def train_and_evaluate(dataset_dir, out_dir, seed=42, abstention_distance=60.0):
    root = Path(dataset_dir)
    mp = root / 'manifest.json'
    if not mp.is_file():
        return {'ok': False, 'reason': 'MANIFEST_NOT_FOUND', 'path': str(mp)}

    manifest = json.loads(mp.read_text(encoding='utf-8'))
    items = manifest.get('items', [])
    if not items:
        return {'ok': False, 'reason': 'EMPTY_DATASET'}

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
        for it in items:
            if it.get('split') != split_name:
                continue
            img_p = root / it['path']
            frame = cv2.imread(str(img_p))
            if frame is None:
                continue
            f = extract_classical_features(frame)
            if f.get('ok'):
                rows.append({'id': it.get('id', it['path']), 'label': it['label'], 'features': f['features']})
        return rows

    train_rows = load_feats('train')
    val_rows = load_feats('val')
    test_rows = load_feats('test')
    model = train_centroid_baseline(train_rows)
    if not model.get('ok'):
        return {'ok': False, 'reason': model.get('reason', 'TRAIN_FAILED')}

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
            data_origin='real_image',
        )

    report = {
        'ok': True,
        'artifact': saved,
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
    args = parser.parse_args()
    print(json.dumps(train_and_evaluate(args.dataset, args.out, seed=args.seed, abstention_distance=args.threshold), indent=2))


if __name__ == '__main__':
    main()
