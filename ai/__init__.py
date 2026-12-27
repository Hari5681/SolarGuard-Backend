"""Modular SolarGuard AI pipeline (D1-D5).

All modules operate safely with Python 3.10+ stdlib only; optional libraries
such as OpenCV (`cv2`) are imported lazily so backend startup never requires
camera hardware, GPU drivers, or external ML dependencies.
"""
VISION_CLASSES = (
    'apparently_clean',
    'visible_soiling',
    'visible_debris',
    'shading',
    'visible_damage',
    'unknown',
)
