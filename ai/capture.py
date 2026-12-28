"""D2 — Optional OpenCV USB webcam / image-file capture utility & ROI configuration.

Hardware note: Existing USB webcam (candidate only) is NOT verified for reliable
dust/fault classification across three panels. Backend startup NEVER requires a
camera or OpenCV.
"""
import datetime as dt

DEFAULT_ROI_CONFIG = {
    'config_rev': 'SIM-LAYOUT-1',
    'camera_candidate': 'unverified_usb_webcam',
    'calibration_status': 'uncalibrated',
    'rois': {
        'SG-P01': {'roi_id': 'SG-P01-ROI', 'x': 0, 'y': 0, 'w': 213, 'h': 480, 'verified': False},
        'SG-P02': {'roi_id': 'SG-P02-ROI', 'x': 213, 'y': 0, 'w': 213, 'h': 480, 'verified': False},
        'SG-P03': {'roi_id': 'SG-P03-ROI', 'x': 426, 'y': 0, 'w': 214, 'h': 480, 'verified': False},
    },
}


def get_roi_config():
    return DEFAULT_ROI_CONFIG


def capture_from_webcam(device_index=0, panel_id='SG-P01', session_id='SESSION-LOCAL'):
    """Capture one frame via optional OpenCV; returns structured error if OpenCV/camera unavailable."""
    try:
        import cv2  # lazy optional import
    except ImportError:
        return {
            'ok': False,
            'reason': 'OPENCV_NOT_INSTALLED',
            'panel_id': panel_id,
            'session_id': session_id,
            'captured_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        }
    cap = cv2.VideoCapture(int(device_index))
    try:
        if not cap.isOpened():
            return {'ok': False, 'reason': 'CAMERA_NOT_AVAILABLE', 'panel_id': panel_id, 'session_id': session_id}
        ok, frame = cap.read()
        if not ok or frame is None:
            return {'ok': False, 'reason': 'FRAME_CAPTURE_FAILED', 'panel_id': panel_id, 'session_id': session_id}
        return {
            'ok': True,
            'panel_id': panel_id,
            'session_id': session_id,
            'shape': list(frame.shape),
            'captured_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
            'frame': frame,
        }
    finally:
        cap.release()
