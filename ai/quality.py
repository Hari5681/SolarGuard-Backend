"""D1/D2/D7 — Pure-Python image header decoding, pixel-limit enforcement & optional OpenCV quality metrics."""
import struct

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
JPEG_MAGIC = b'\xff\xd8\xff'
MIN_IMAGE_DIM = 16
MAX_IMAGE_DIM = 8192
MAX_IMAGE_PIXELS = 4096 * 4096  # ~16.7 MP hard cap to prevent decompression bombs


class DecoderUnavailableError(RuntimeError):
    """Raised when no maintained image decoder (Pillow or OpenCV) is installed."""


def decode_image_safely(data):
    """Fully decode image bytes with a maintained decoder & resource limits (E0.6).

    - Invalid/corrupted/bomb images raise ValueError (HTTP 422).
    - Missing decoder (neither Pillow nor OpenCV installed) raises DecoderUnavailableError (HTTP 503).
    """
    # Validate container dimensions first to reject obvious bombs early
    width, height, mime = parse_image_dimensions(data)
    pillow_available = False
    try:
        from PIL import Image
        import io
        pillow_available = True
    except ImportError:
        Image = None
        io = None

    if pillow_available:
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.load()
                actual_w, actual_h = img.size
        except Exception as exc:
            raise ValueError(f'Invalid or corrupted image bytes: {type(exc).__name__}') from exc
        if actual_w != width or actual_h != height:
            raise ValueError('Image header and decoded dimensions mismatch')
        return {'width': actual_w, 'height': actual_h, 'mime_type': mime, 'decoder': 'pillow'}

    cv_available = False
    try:
        import cv2
        import numpy as np
        cv_available = True
    except ImportError:
        cv2 = None
        np = None

    if cv_available:
        try:
            arr = np.frombuffer(data, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception as exc:
            raise ValueError(f'Invalid or corrupted image bytes: {type(exc).__name__}') from exc
        if frame is None:
            raise ValueError('OpenCV failed to decode image bytes')
        actual_h, actual_w = frame.shape[:2]
        if actual_w != width or actual_h != height:
            raise ValueError('Image header and decoded dimensions mismatch')
        return {'width': actual_w, 'height': actual_h, 'mime_type': mime, 'decoder': 'opencv'}

    raise DecoderUnavailableError('IMAGE_DECODER_UNAVAILABLE')


def parse_image_dimensions(data):
    """Extract actual (width, height, mime_type) from PNG or JPEG binary headers without Pillow/OpenCV."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 24:
        raise ValueError('Image payload too small or corrupted')
    if data[:8] == PNG_MAGIC:
        if data[12:16] != b'IHDR':
            raise ValueError('Malformed PNG header (missing IHDR)')
        width, height = struct.unpack('>II', data[16:24])
        mime = 'image/png'
    elif data[:3] == JPEG_MAGIC:
        width, height = _parse_jpeg_size(data)
        mime = 'image/jpeg'
    else:
        raise ValueError('Unsupported image format (only PNG and JPEG allowed)')

    if width < MIN_IMAGE_DIM or height < MIN_IMAGE_DIM:
        raise ValueError(f'Image dimensions too small ({width}x{height}; min {MIN_IMAGE_DIM}px)')
    if width > MAX_IMAGE_DIM or height > MAX_IMAGE_DIM or (width * height) > MAX_IMAGE_PIXELS:
        raise ValueError(f'Image dimensions exceed security limit ({width}x{height})')
    return width, height, mime


def _parse_jpeg_size(data):
    i = 2
    n = len(data)
    while i < n - 9:
        if data[i] != 0xFF:
            raise ValueError('Malformed JPEG marker stream')
        marker = data[i + 1]
        i += 2
        if marker in (0xD8, 0xD9):
            continue
        if marker == 0xDA:  # Start of scan
            break
        if i + 2 > n:
            break
        seg_len = struct.unpack('>H', data[i:i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            raise ValueError('Malformed JPEG segment length')
        if marker in (0xC0, 0xC1, 0xC2):  # SOF0 / SOF1 / SOF2
            height, width = struct.unpack('>HH', data[i + 3:i + 7])
            return width, height
        i += seg_len
    raise ValueError('JPEG SOF dimensions marker not found')


def assess_frame_quality(frame_bgr=None, brightness_min=35.0, glare_ratio_max=0.20, blur_var_min=40.0):
    """Assess blur, glare, and darkness on a frame when OpenCV is installed; otherwise abstain."""
    if frame_bgr is None:
        return {
            'quality': 'unknown',
            'reason_codes': ['NO_FRAME_SUPPLIED'],
            'brightness': None,
            'glare_ratio': None,
            'blur_variance': None,
        }
    try:
        import cv2  # optional dependency
    except ImportError:
        return {
            'quality': 'unknown',
            'reason_codes': ['OPENCV_NOT_INSTALLED'],
            'brightness': None,
            'glare_ratio': None,
            'blur_variance': None,
        }
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    brightness = float(gray.mean())
    glare_ratio = float((gray >= 245).mean())
    blur_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    reasons = []
    if brightness < brightness_min:
        reasons.append('IMAGE_TOO_DARK')
    if glare_ratio > glare_ratio_max:
        reasons.append('IMAGE_GLARE')
    if blur_var < blur_var_min:
        reasons.append('IMAGE_BLUR')
    return {
        'quality': 'unknown' if reasons else 'valid',
        'reason_codes': reasons,
        'brightness': round(brightness, 2),
        'glare_ratio': round(glare_ratio, 4),
        'blur_variance': round(blur_var, 2),
    }
