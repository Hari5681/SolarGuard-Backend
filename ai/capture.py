"""D2 — Optional OpenCV USB webcam probe, capture, ROI crop & image-file utility.

Hardware note: Existing USB webcam (e.g. Zebronics Zeb-Crystal Clear 0.3 MP) is
NOT verified for fine dust/fault classification across three panels until real
quality metrics and labeled panel captures are evaluated. Backend startup NEVER
requires a camera or OpenCV.
"""
import datetime as dt

from ai.quality import assess_frame_quality

DEFAULT_ROI_CONFIG = {
    'config_rev': 'SIM-LAYOUT-1',
    'camera_candidate': 'zebronics_0.3mp_usb_webcam',
    'calibration_status': 'uncalibrated',
    'rois': {
        'SG-P01': {'roi_id': 'SG-P01-ROI', 'x': 0, 'y': 0, 'w': 213, 'h': 480, 'verified': False},
        'SG-P02': {'roi_id': 'SG-P02-ROI', 'x': 213, 'y': 0, 'w': 213, 'h': 480, 'verified': False},
        'SG-P03': {'roi_id': 'SG-P03-ROI', 'x': 426, 'y': 0, 'w': 214, 'h': 480, 'verified': False},
    },
}


def get_roi_config():
    return DEFAULT_ROI_CONFIG


def validate_and_crop_roi(frame_bgr, roi):
    """Strictly validate ROI bounds {x,y,w,h} and crop; rejects invalid/out-of-bounds ROIs."""
    if frame_bgr is None:
        raise ValueError('No frame supplied for ROI validation')
    if roi is None:
        return frame_bgr
    if not isinstance(roi, dict):
        raise ValueError('ROI must be an object with integer x, y, w, h')
    h_img, w_img = frame_bgr.shape[:2]
    for key in ('x', 'y', 'w', 'h'):
        val = roi.get(key)
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f'ROI.{key} must be an integer')
    x, y, w, h = roi['x'], roi['y'], roi['w'], roi['h']
    if x < 0 or y < 0:
        raise ValueError(f'ROI origin cannot be negative ({x},{y})')
    if w < 16 or h < 16:
        raise ValueError(f'ROI dimensions too small ({w}x{h}; min 16x16)')
    if x + w > w_img or y + h > h_img:
        raise ValueError(f'ROI ({x},{y},{w},{h}) exceeds image bounds ({w_img}x{h_img})')
    return frame_bgr[y:y + h, x:x + w]


def crop_roi(frame_bgr, roi):
    """Backward-compatible wrapper enforcing strict ROI bounds validation."""
    return validate_and_crop_roi(frame_bgr, roi)


def _open_capture(cv2, idx):
    """Prefer DirectShow on Windows for faster, cleaner USB webcam enumeration."""
    import sys
    if sys.platform == 'win32' and hasattr(cv2, 'CAP_DSHOW'):
        cap = cv2.VideoCapture(int(idx), cv2.CAP_DSHOW)
        if cap.isOpened():
            return cap
        cap.release()
    return cv2.VideoCapture(int(idx))


def probe_cameras(max_index=2):
    """Probe available USB camera indices via optional OpenCV without crashing."""
    try:
        import cv2
    except ImportError:
        return {'ok': False, 'reason': 'OPENCV_NOT_INSTALLED', 'cameras': []}
    found = []
    for idx in range(max(1, int(max_index))):
        cap = _open_capture(cv2, idx)
        try:
            if cap.isOpened():
                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                found.append({'index': idx, 'width': w, 'height': h})
        finally:
            cap.release()
    return {'ok': True, 'cameras': found}


def capture_from_webcam(device_index=0, panel_id='SG-P01', session_id='SESSION-LOCAL', roi=None):
    """Capture one frame via optional OpenCV and measure actual quality."""
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    try:
        import cv2  # lazy optional import
    except ImportError:
        return {
            'ok': False,
            'reason': 'OPENCV_NOT_INSTALLED',
            'panel_id': panel_id,
            'session_id': session_id,
            'captured_at': stamp,
        }
    cap = _open_capture(cv2, device_index)
    try:
        if not cap.isOpened():
            return {'ok': False, 'reason': 'CAMERA_NOT_AVAILABLE', 'panel_id': panel_id, 'session_id': session_id, 'captured_at': stamp}
        # Warm up 2 frames so auto-exposure settles on inexpensive USB webcams
        for _ in range(2):
            cap.read()
        ok, frame = cap.read()
        if not ok or frame is None:
            return {'ok': False, 'reason': 'FRAME_CAPTURE_FAILED', 'panel_id': panel_id, 'session_id': session_id, 'captured_at': stamp}
        cropped = crop_roi(frame, roi) if roi else frame
        quality = assess_frame_quality(cropped)
        return {
            'ok': True,
            'panel_id': panel_id,
            'session_id': session_id,
            'shape': list(frame.shape),
            'roi_shape': list(cropped.shape),
            'quality': quality,
            'captured_at': stamp,
            'frame': frame,
            'roi_frame': cropped,
        }
    finally:
        cap.release()


def encode_frame_jpeg(frame_bgr, quality=88):
    """Encode a BGR OpenCV frame to JPEG bytes."""
    import cv2
    ok, buf = cv2.imencode('.jpg', frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise ValueError('Failed to encode captured frame as JPEG')
    return buf.tobytes()
