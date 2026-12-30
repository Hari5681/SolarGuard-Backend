"""Local dataset collection & manifest manager (strictly outside Git).

Saves labeled PNG/JPEG solar panel captures under SOLARGUARD_DATASET_DIR (default
`<repo>/datasets`, ignored by Git), validates image decode, quality, SHA-256
deduplication, and session/scene leak-free group splitting.
"""
import datetime as dt
import json
from pathlib import Path
import uuid

from ai import VISION_CLASSES
from ai.datasets import group_split_items, sha256_bytes, validate_manifest
from ai.quality import assess_frame_quality, decode_image_safely

VALID_PANELS = ('SG-P01', 'SG-P02', 'SG-P03')


def _load_manifest(root):
    mp = Path(root) / 'manifest.json'
    if mp.is_file():
        return json.loads(mp.read_text(encoding='utf-8'))
    return {
        'dataset_version': 'local-v1',
        'created_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'items': [],
    }


def _save_manifest(root, manifest):
    root_p = Path(root)
    root_p.mkdir(parents=True, exist_ok=True)
    mp = root_p / 'manifest.json'
    mp.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return mp


def add_labeled_sample(root, raw_bytes, panel_id, label, session_id, scene_id=None,
                       notes='', filename_ext='.jpg'):
    """Validate, deduplicate, measure quality, and store one labeled panel sample."""
    if panel_id not in VALID_PANELS:
        raise ValueError(f'Invalid panel_id: {panel_id}')
    if label not in VISION_CLASSES:
        raise ValueError(f'Invalid label: {label}')
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('session_id is required for leak-free grouped splitting')

    decoded = decode_image_safely(raw_bytes)
    ext = '.png' if decoded['mime_type'] == 'image/png' else '.jpg'
    digest = sha256_bytes(raw_bytes)

    manifest = _load_manifest(root)
    for existing in manifest.get('items', []):
        if existing.get('sha256') == digest:
            raise ValueError('Duplicate image rejected (matching SHA-256 already in dataset)')

    # Optional OpenCV quality measurement
    q_metrics = {'quality': 'unknown', 'reason_codes': ['OPENCV_NOT_INSTALLED']}
    try:
        import cv2
        import numpy as np
        frame = cv2.imdecode(np.frombuffer(raw_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is not None:
            q_metrics = assess_frame_quality(frame)
    except ImportError:
        pass

    root_p = Path(root)
    rel_path = f'images/{label}/{panel_id}_{uuid.uuid4().hex[:10]}{ext}'
    dest = (root_p / rel_path).resolve()
    if not str(dest).startswith(str(root_p.resolve())):
        raise ValueError('Invalid destination path')
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw_bytes)

    entry = {
        'id': 'IMG-' + uuid.uuid4().hex[:10],
        'path': rel_path,
        'panel_id': panel_id,
        'label': label,
        'session_id': session_id.strip(),
        'scene_id': (scene_id or session_id).strip(),
        'sha256': digest,
        'width': decoded['width'],
        'height': decoded['height'],
        'quality': q_metrics,
        'notes': str(notes or '')[:240],
        'split': None,
        'captured_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
    }
    manifest.setdefault('items', []).append(entry)
    _save_manifest(root_p, manifest)
    return entry


def dataset_summary(root):
    """Return class balance, group count, split readiness & validation status."""
    root_p = Path(root)
    manifest = _load_manifest(root_p)
    items = manifest.get('items', [])
    val = validate_manifest(manifest, base_dir=root_p)
    groups = {(i.get('session_id'), i.get('scene_id', i.get('session_id'))) for i in items}
    return {
        'dataset_dir': str(root_p),
        'dataset_version': manifest.get('dataset_version'),
        'total_items': len(items),
        'distinct_session_scene_pairs': len(groups),
        'ready_for_grouped_split': len({i.get('session_id') for i in items if i.get('session_id')}) >= 3,
        'class_balance': val['class_balance'],
        'duplicates': len(val['duplicates']),
        'split_leakage': len(val['split_leakage']),
        'hash_mismatches': len(val['hash_mismatches']),
        'valid': val['valid'],
    }


def apply_grouped_split(root, seed=42):
    """Assign leak-free train/val/test partitions across distinct session/scene groups."""
    root_p = Path(root)
    manifest = _load_manifest(root_p)
    items = manifest.get('items', [])
    if not items:
        raise ValueError('Dataset is empty')
    split_items = group_split_items(items, seed=seed)
    manifest['items'] = split_items
    _save_manifest(root_p, manifest)
    val = validate_manifest(manifest, base_dir=root_p)
    counts = {'train': 0, 'val': 0, 'test': 0}
    for it in split_items:
        sp = it.get('split')
        if sp in counts:
            counts[sp] += 1
    return {'ok': val['valid'], 'splits': counts, 'validation': val}
