"""Security primitives: password hashing, RBAC, token hashing, rate limiting, upload/CSV safety.

Uses Python standard library (hashlib.scrypt, hmac, secrets) so there are zero
external crypto dependencies required for local development and CI.
"""
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque

ROLES = ('admin', 'operator', 'technician', 'viewer')

# Explicit permission matrix per role (least privilege)
ROLE_PERMISSIONS = {
    'admin': {
        'read', 'maintenance:create', 'fault:state', 'ai:fuse', 'evidence:upload',
        'notification:ack', 'report:export', 'user:manage', 'device:manage', 'audit:read',
        'simulation:manage', 'model:manage',
    },
    'operator': {
        'read', 'maintenance:create', 'fault:state', 'ai:fuse', 'evidence:upload',
        'notification:ack', 'report:export', 'simulation:manage',
    },
    'technician': {
        'read', 'maintenance:create', 'fault:state', 'evidence:upload', 'notification:ack', 'report:export',
    },
    'viewer': {'read', 'report:export'},
}

from pathlib import Path
from ai.quality import DecoderUnavailableError, decode_image_safely, parse_image_dimensions

SAFE_FILENAME_RE = re.compile(r'[^A-Za-z0-9._-]')
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB hard cap for uploaded images
FORBIDDEN_MODEL_EXTS = ('.pkl', '.pickle', '.joblib', '.dill', '.marshal')
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
JPEG_MAGIC = b'\xff\xd8\xff'


def hash_password(password):
    """Hash a password using salted scrypt (memory-hard KDF from stdlib hashlib)."""
    if not isinstance(password, str) or len(password) < 8:
        raise ValueError('Password must be at least 8 characters')
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=salt.encode('ascii'), n=2**14, r=8, p=1)
    return f'scrypt$16384$8$1${salt}${digest.hex()}'


def verify_password(password, stored):
    """Constant-time verification of a scrypt password hash."""
    try:
        scheme, n, r, p, salt, hex_digest = stored.split('$')
        if scheme != 'scrypt':
            return False
        candidate = hashlib.scrypt(
            password.encode('utf-8'),
            salt=salt.encode('ascii'),
            n=int(n),
            r=int(r),
            p=int(p),
        )
        return hmac.compare_digest(candidate.hex(), hex_digest)
    except (ValueError, TypeError, AttributeError):
        return False


def hash_token(token):
    """Store only SHA-256 digests of opaque bearer tokens in SQLite."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def generate_token(prefix='sg'):
    """Generate a high-entropy URL-safe opaque token."""
    return f'{prefix}_{secrets.token_urlsafe(32)}'


def has_permission(role, permission):
    return permission in ROLE_PERMISSIONS.get(role, set())


def csv_safe(value):
    """Neutralize spreadsheet formula injection (CWE-1236) on text cells."""
    if value is None:
        return ''
    text = str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def validate_image_upload(data, filename='upload.bin', max_bytes=MAX_IMAGE_BYTES, require_decoder=False):
    """Validate uploaded image bytes by magic header, dimensions, pixel cap, size cap & optional full decode."""
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ValueError('Empty image upload')
    if len(data) > max_bytes:
        raise ValueError(f'Image exceeds maximum allowed size ({max_bytes} bytes)')
    if require_decoder:
        decoded = decode_image_safely(data)
        width, height, mime = decoded['width'], decoded['height'], decoded['mime_type']
    else:
        width, height, mime = parse_image_dimensions(data)
    ext = '.png' if mime == 'image/png' else '.jpg'
    clean_stem = SAFE_FILENAME_RE.sub('_', (filename or 'image').rsplit('/', 1)[-1].rsplit('\\', 1)[-1])[:40]
    digest = hashlib.sha256(data).hexdigest()
    storage_key = f'{digest[:16]}_{clean_stem}'
    if not storage_key.lower().endswith(('.png', '.jpg', '.jpeg')):
        storage_key += ext
    return {
        'mime_type': mime,
        'size_bytes': len(data),
        'width': width,
        'height': height,
        'sha256': digest,
        'storage_key': storage_key,
    }


def verify_artifact_sha256(artifact_path, expected_sha256):
    """Verify model artifact integrity and forbid unsafe pickle-based deserialization."""
    p = Path(artifact_path)
    if p.suffix.lower() in FORBIDDEN_MODEL_EXTS:
        raise ValueError(f'Unsafe model artifact format rejected: {p.suffix}')
    if not p.is_file():
        raise ValueError('Model artifact not found')
    actual = hashlib.sha256(p.read_bytes()).hexdigest()
    if not isinstance(expected_sha256, str) or not hmac.compare_digest(actual.lower(), expected_sha256.lower()):
        raise ValueError('Model artifact SHA-256 verification failed')
    return {'verified': True, 'sha256': actual, 'filename': p.name}


class RateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by client/token bucket."""
    def __init__(self, max_requests=240, window_seconds=60):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                return False
            bucket.append(now)
            return True
