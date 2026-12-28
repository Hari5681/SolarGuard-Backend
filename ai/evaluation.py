"""D5 — AI evaluation engine: confusion matrix, precision/recall/F1, false-clean rate, abstention."""
from collections import Counter
from ai import VISION_CLASSES


def evaluate_predictions(records, dataset_version='unknown', model_version='unknown',
                         split='test', data_origin='synthetic_fixture'):
    """Evaluate classification predictions against independent ground-truth labels.

    `records`: list of dicts `{y_true, y_pred, latency_ms (optional), item_id (optional)}`.
    Distinguishes `synthetic_fixture` from `real_image` provenance explicitly.
    """
    if split not in ('val', 'test'):
        raise ValueError("Evaluation split must be 'val' or 'test' (never evaluate on 'train')")
    if data_origin not in ('synthetic_fixture', 'real_image'):
        raise ValueError("data_origin must be 'synthetic_fixture' or 'real_image'")
    if not isinstance(records, list) or not records:
        raise ValueError('records must be a non-empty list')

    classes = list(VISION_CLASSES)
    matrix = {t: {p: 0 for p in classes} for t in classes}
    latencies = []
    failures = []
    abstained = 0
    clean_recs = 0
    false_clean_recs = 0

    for idx, rec in enumerate(records):
        yt = rec.get('y_true')
        yp = rec.get('y_pred', 'unknown')
        if yt not in matrix:
            raise ValueError(f'record[{idx}] unknown y_true class: {yt}')
        if yp not in matrix:
            yp = 'unknown'
        matrix[yt][yp] += 1
        if yp == 'unknown':
            abstained += 1
        if yp == 'visible_soiling':
            clean_recs += 1
            if yt != 'visible_soiling':
                false_clean_recs += 1
        if yt != yp:
            failures.append({
                'item_id': rec.get('item_id', f'item-{idx}'),
                'y_true': yt,
                'y_pred': yp,
            })
        lat = rec.get('latency_ms')
        if type(lat) in (int, float) and lat >= 0:
            latencies.append(float(lat))

    per_class = {}
    f1_scores = []
    for cls in classes:
        tp = matrix[cls][cls]
        fp = sum(matrix[t][cls] for t in classes if t != cls)
        fn = sum(matrix[cls][p] for p in classes if p != cls)
        prec = (tp / (tp + fp)) if (tp + fp) > 0 else 0.0
        rec_val = (tp / (tp + fn)) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec_val / (prec + rec_val)) if (prec + rec_val) > 0 else 0.0
        support = tp + fn
        per_class[cls] = {
            'support': support,
            'precision': round(prec, 4),
            'recall': round(rec_val, 4),
            'f1': round(f1, 4),
        }
        if support > 0:
            f1_scores.append(f1)

    total = len(records)
    coverage = (total - abstained) / total
    abstention_rate = abstained / total
    false_clean_rate = (false_clean_recs / clean_recs) if clean_recs > 0 else 0.0
    macro_f1 = (sum(f1_scores) / len(f1_scores)) if f1_scores else 0.0

    return {
        'dataset_version': dataset_version,
        'model_version': model_version,
        'split': split,
        'data_origin': data_origin,
        'sample_count': total,
        'macro_f1': round(macro_f1, 4),
        'coverage': round(coverage, 4),
        'abstention_rate': round(abstention_rate, 4),
        'false_cleaning_recommendation_rate': round(false_clean_rate, 4),
        'avg_latency_ms': round(sum(latencies) / len(latencies), 3) if latencies else None,
        'per_class': per_class,
        'confusion_matrix': matrix,
        'failure_cases': failures[:50],
        'note': (
            'Synthetic fixture evaluation ONLY — not real camera accuracy.'
            if data_origin == 'synthetic_fixture'
            else 'Evaluated on recorded real-image split.'
        ),
    }
