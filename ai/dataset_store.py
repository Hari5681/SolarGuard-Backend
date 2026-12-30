"""Local dataset collection & manifest manager (strictly outside Git).

v0.5.1 hardening:
- Cross-thread + cross-process lock file (`manifest.lock`) around every read-modify-write.
- Atomic manifest writes via temp file + `os.replace()`.
- Enforces `data_origin='real_image'` (blocks synthetic/test fixtures from real training).
- Rejects poor-quality images by default (`reject_poor_quality=True`) so blurry/dark/glary
  captures cannot contaminate the verified dataset.
- Validates strict non-empty train/val/test partitions with zero session/scene leakage.
"""
from collections import Counter
from contextlib import contextmanager
import datetime as dt
import json
import os
from pathlib import Path
import threading
import time
import uuid

from ai import VISION_CLASSES
from ai.capture import validate_and_crop_roi
from ai.datasets import group_split_items, sha256_bytes, validate_manifest
from ai.quality import assess_frame_quality, decode_image_safely

VALID_PANELS = ('SG-P01', 'SG-P02', 'SG-P03')
ALLOWED_ORIGINS = ('real_image', 'synthetic_fixture')
_THREAD_LOCKS = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _get_thread_lock(root):
    key = str(Path(root).resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _manifest_lock(root, timeout=10.0):
    root_p = Path(root)
    root_p.mkdir(parents=True, exist_ok=True)
    lock_file = root_p / 'manifest.lock'
    tlock = _get_thread_lock(root_p)
    if not tlock.acquire(timeout=timeout):
        raise TimeoutError('Dataset manifest thread lock timed out')
    fd = None
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(fd, str(os.getpid()).encode('ascii'))
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Dataset manifest file lock timed out')
                time.sleep(0.05)
        yield
    finally:
        if fd is not None:
            os.close(fd)
            try:
                lock_file.unlink()
            except OSError:
                pass
        tlock.release()


def _load_manifest(root):
    mp = Path(root) / 'manifest.json'
    if mp.is_file():
        return json.loads(mp.read_text(encoding='utf-8'))
    return {
        'dataset_version': 'local-v1',
        'created_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'items': [],
    }


def _save_manifest_atomic(root, manifest):
    root_p = Path(root)
    root_p.mkdir(parents=True, exist_ok=True)
    mp = root_p / 'manifest.json'
    tmp_p = root_p / f'.manifest.{uuid.uuid4().hex[:8]}.tmp'
    data = (json.dumps(manifest, indent=2) + '\n').encode('utf-8')
    try:
        with open(tmp_p, 'wb') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_p, mp)
    finally:
        if tmp_p.exists():
            try:
                tmp_p.unlink()
            except OSError:
                pass
    return mp


def add_labeled_sample(root, raw_bytes, panel_id, label, session_id, scene_id=None,
                       notes='', data_origin='real_image', roi=None, reject_poor_quality=True):
    """Validate, deduplicate, measure quality, and atomically store one labeled panel sample."""
    if panel_id not in VALID_PANELS:
        raise ValueError(f'Invalid panel_id: {panel_id}')
    if label not in VISION_CLASSES:
        raise ValueError(f'Invalid label: {label}')
    if data_origin not in ALLOWED_ORIGINS:
        raise ValueError(f'Invalid data_origin: {data_origin}')
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('session_id is required for leak-free grouped splitting')

    decoded = decode_image_safely(raw_bytes)
    ext = '.png' if decoded['mime_type'] == 'image/png' else '.jpg'
    digest = sha256_bytes(raw_bytes)

    # Optional OpenCV quality + strict ROI validation
    q_metrics = {'quality': 'unknown', 'reason_codes': ['OPENCV_NOT_INSTALLED']}
    try:
        import cv2
        import numpy as np
        frame = cv2.imdecode(np.frombuffer(raw_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is not None:
            target = validate_and_crop_roi(frame, roi) if roi is not None else frame
            q_metrics = assess_frame_quality(target)
    except ImportError:
        if roi is not None:
            raise ValueError('OpenCV required to validate ROI crop')

    if reject_poor_quality and q_metrics.get('quality') != 'valid':
        reasons = ','.join(q_metrics.get('reason_codes') or ['UNKNOWN_QUALITY'])
        raise ValueError(f'IMAGE_QUALITY_REJECTED:{reasons}')

    root_p = Path(root)
    with _manifest_lock(root_p):
        manifest = _load_manifest(root_p)
        for existing in manifest.get('items', []):
            if existing.get('sha256') == digest:
                raise ValueError('Duplicate image rejected (matching SHA-256 already in dataset)')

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
            'data_origin': data_origin,
            'roi': roi,
            'sha256': digest,
            'width': decoded['width'],
            'height': decoded['height'],
            'quality': q_metrics,
            'notes': str(notes or '')[:240],
            'split': None,
            'captured_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        }
        manifest.setdefault('items', []).append(entry)
        _save_manifest_atomic(root_p, manifest)
        return entry


def dataset_summary(root):
    """Return class balance, provenance breakdown, group count, and validation status."""
    root_p = Path(root)
    manifest = _load_manifest(root_p)
    items = manifest.get('items', [])
    val = validate_manifest(manifest, base_dir=root_p)
    groups = {(i.get('session_id'), i.get('scene_id', i.get('session_id'))) for i in items}
    split_counts = Counter(i.get('split') for i in items if i.get('split') in ('train', 'val', 'test'))
    origin_counts = Counter(i.get('data_origin', 'real_image') for i in items)
    return {
        'dataset_dir': str(root_p),
        'dataset_version': manifest.get('dataset_version'),
        'total_items': len(items),
        'distinct_session_scene_pairs': len(groups),
        'ready_for_grouped_split': len({i.get('session_id') for i in items if i.get('session_id')}) >= 3,
        'class_balance': val['class_balance'],
        'split_counts': {s: split_counts.get(s, 0) for s in ('train', 'val', 'test')},
        'origin_counts': dict(origin_counts),
        'duplicates': len(val['duplicates']),
        'split_leakage': len(val['split_leakage']),
        'hash_mismatches': len(val['hash_mismatches']),
        'valid': val['valid'],
    }


def apply_grouped_split(root, seed=42):
    """Atomically assign leak-free train/val/test splits across distinct session/scene groups."""
    root_p = Path(root)
    with _manifest_lock(root_p):
        manifest = _load_manifest(root_p)
        items = manifest.get('items', [])
        if not items:
            raise ValueError('Dataset is empty')
        split_items = group_split_items(items, seed=seed)
        manifest['items'] = split_items
        val = validate_manifest(manifest, base_dir=root_p)
        if not val['valid']:
            raise ValueError('Manifest validation failed after grouped split')

        counts = {'train': 0, 'val': 0, 'test': 0}
        class_by_split = {'train': Counter(), 'val': Counter(), 'test': Counter()}
        for it in split_items:
            sp = it.get('split')
            if sp in counts:
                counts[sp] += 1
                class_by_split[sp][it.get('label')] += 1
        if any(v == 0 for v in counts.values()):
            raise ValueError(f'All train/val/test splits must be non-empty (got {counts})')

        _save_manifest_atomic(root_p, manifest)
        return {
            'ok': True,
            'splits': counts,
            'class_by_split': {k: dict(v) for k, v in class_by_split.items()},
            'validation': val,
        }
