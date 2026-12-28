"""D3 — Dataset manifest validation, duplicate detection, class balance & leak-free grouped splits."""
from collections import Counter, defaultdict
import hashlib
from pathlib import Path
import random

from ai import VISION_CLASSES


def validate_manifest(manifest, base_dir=None):
    """Validate a dataset manifest; rejects duplicates, cross-split leakage, and bad file hashes (E0.4)."""
    if not isinstance(manifest, dict):
        raise ValueError('Manifest must be a JSON object')
    version = manifest.get('dataset_version')
    items = manifest.get('items')
    if not isinstance(version, str) or not version.strip():
        raise ValueError('Missing dataset_version')
    if not isinstance(items, list):
        raise ValueError('items must be a list')

    errors = []
    seen_hashes = {}
    duplicates = []
    hash_mismatches = []
    class_counts = Counter()
    sessions_to_splits = defaultdict(set)
    scenes_to_splits = defaultdict(set)
    base = Path(base_dir).resolve() if base_dir else None

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f'item[{idx}] is not an object')
            continue
        label = item.get('label')
        session = item.get('session_id')
        scene = item.get('scene_id', session)
        sha = item.get('sha256')
        split = item.get('split')

        if label not in VISION_CLASSES:
            errors.append(f'item[{idx}] invalid label: {label}')
        else:
            class_counts[label] += 1
        if not isinstance(session, str) or not session.strip():
            errors.append(f'item[{idx}] missing session_id')
        if not isinstance(sha, str) or len(sha) != 64:
            errors.append(f'item[{idx}] invalid sha256')
        elif sha in seen_hashes:
            duplicates.append({'sha256': sha, 'first_index': seen_hashes[sha], 'dup_index': idx})
        else:
            seen_hashes[sha] = idx
        if base is not None and isinstance(item.get('path'), str):
            candidate = (base / item['path']).resolve()
            if not str(candidate).startswith(str(base)):
                errors.append(f'item[{idx}] path escapes base_dir')
            elif candidate.is_file() and isinstance(sha, str) and len(sha) == 64:
                actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
                if actual.lower() != sha.lower():
                    hash_mismatches.append({'index': idx, 'expected': sha, 'actual': actual})
        if split in ('train', 'val', 'test') and session:
            sessions_to_splits[session].add(split)
            if scene:
                scenes_to_splits[scene].add(split)

    leakage = [
        {'kind': 'session_id', 'group': grp, 'splits': sorted(sp)}
        for grp, sp in sorted(sessions_to_splits.items())
        if len(sp) > 1
    ] + [
        {'kind': 'scene_id', 'group': grp, 'splits': sorted(sp)}
        for grp, sp in sorted(scenes_to_splits.items())
        if len(sp) > 1
    ]
    return {
        'dataset_version': version,
        'valid': not errors and not leakage and not duplicates and not hash_mismatches,
        'item_count': len(items),
        'unique_hashes': len(seen_hashes),
        'duplicates': duplicates,
        'hash_mismatches': hash_mismatches,
        'class_balance': {cls: class_counts.get(cls, 0) for cls in VISION_CLASSES},
        'split_leakage': leakage,
        'errors': errors,
        'note': (
            'RGB imagery cannot reliably detect internal electrical faults or thermal hotspots. '
            'Keep private images and raw datasets outside Git.'
        ),
    }


def group_split_items(items, seed=42, train_ratio=0.7, val_ratio=0.15):
    """Assign train/val/test by connected components of (session_id, scene_id) to stop all leakage."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    tagged = []
    for item in items:
        sess = f"sess:{item.get('session_id', 'unknown')}"
        scene = f"scene:{item.get('scene_id', item.get('session_id', 'unknown'))}"
        union(sess, scene)
        tagged.append((sess, dict(item)))

    groups = defaultdict(list)
    for sess, copy in tagged:
        groups[find(sess)].append(copy)
    keys = sorted(groups.keys())
    n = len(keys)
    if n < 3:
        raise ValueError(f'Insufficient distinct session/scene groups for train/val/test split (got {n}, minimum 3)')
    rng = random.Random(int(seed))
    rng.shuffle(keys)

    n_train = max(1, min(n - 2, int(round(n * train_ratio))))
    n_val = max(1, min(n - n_train - 1, int(round(n * val_ratio))))

    result = []
    for i, k in enumerate(keys):
        if i < n_train:
            split = 'train'
        elif i < n_train + n_val:
            split = 'val'
        else:
            split = 'test'
        for it in groups[k]:
            it['split'] = split
            result.append(it)
    return result


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()
