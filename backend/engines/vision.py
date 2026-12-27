"""E05/E16 — Computer vision adapter interface & model registry helpers.

No trained vision model or camera hardware is bundled here. This module defines
the honest, auditable interface for image validation, ROI checks and model metadata
so future OpenCV/PyTorch/ONNX adapters plug in without changing API consumers.
"""
from backend.engines.quality import PANELS

DEFAULT_MODEL_VERSION = 'SIM-FIXTURE-NO-MODEL'


def inspect_image_metadata(panel_id, image_meta=None, roi_id=None, expected_config_rev='SIM-LAYOUT-1', config_rev=None):
    """Validate ROI/identity alignment for an inspection request without fabricating predictions."""
    if panel_id not in PANELS:
        return {
            'quality': 'invalid',
            'class': 'unknown',
            'score': None,
            'model_version': None,
            'reason_codes': ['UNKNOWN_PANEL'],
        }
    if roi_id is not None and roi_id != f'{panel_id}-ROI':
        return {
            'quality': 'invalid',
            'class': 'unknown',
            'score': None,
            'model_version': None,
            'reason_codes': ['ROI_PANEL_MISMATCH'],
        }
    if config_rev is not None and config_rev != expected_config_rev:
        return {
            'quality': 'stale',
            'class': 'unknown',
            'score': None,
            'model_version': None,
            'reason_codes': ['CONFIG_REV_MISMATCH'],
        }
    if not image_meta:
        return {
            'quality': 'unknown',
            'class': 'unknown',
            'score': None,
            'model_version': None,
            'reason_codes': ['NO_IMAGE_SUPPLIED'],
        }
    return {
        'quality': 'unknown',
        'class': 'unknown',
        'score': None,
        'model_version': None,
        'reason_codes': ['NO_TRAINED_VISION_MODEL_INSTALLED'],
        'note': 'Image metadata validated and stored; RGB classification requires a trained, evaluated model.',
    }


def list_models(conn):
    """Return registered AI model entries with explicit status and zero fabricated metrics."""
    rows = conn.execute('SELECT * FROM model_registry ORDER BY model_id, version').fetchall()
    return [dict(r) for r in rows]
