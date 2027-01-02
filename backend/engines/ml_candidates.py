"""Optional ML runtime & anomaly-candidate probes for SolarGuard AI (v0.8.2).

Keeps core backend dependency-free while providing honest availability checks and
bounded, safe-loading wrappers for:
- `scikit-learn` (`IsolationForest` batch electrical anomaly detection)
- `river` (`HalfSpaceTrees` / `ADWIN` streaming drift & anomaly detection)
- `onnxruntime` (CPU-only neural inference runtime with path containment + SHA-256)

NO FABRICATED SCORES, WEIGHTS, OR ACCURACY:
Until genuine labeled hardware telemetry/images are supplied and evaluated on a held-out
split, every candidate explicitly reports `available_untrained` or `not_installed`.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
from pathlib import Path


def _pkg_info(import_name: str, dist_name: str | None = None) -> tuple[bool, str | None]:
    present = importlib.util.find_spec(import_name) is not None
    if not present:
        return False, None
    try:
        return True, importlib.metadata.version(dist_name or import_name)
    except Exception:
        return True, 'installed'


def probe_ml_candidates() -> dict:
    """Inspect optional AI/ML libraries honestly without triggering heavy imports."""
    specs = [
        ('opencv', 'cv2', 'opencv-python-headless', 'Apache-2.0', 'Classical CV preprocessing, ROI quality, baseline classifier'),
        ('numpy', 'numpy', 'numpy', 'BSD-3-Clause', 'Numerical feature extraction and matrix evaluation'),
        ('pillow', 'PIL', 'pillow', 'MIT-CMU', 'Strict image decoding and upload validation'),
        ('pvlib', 'pvlib', 'pvlib', 'BSD-3-Clause', 'PVWatts DC solar physics expected-power calculation'),
        ('scikit_learn', 'sklearn', 'scikit-learn', 'BSD-3-Clause', 'IsolationForest batch electrical anomaly candidate (untrained)'),
        ('river', 'river', 'river', 'BSD-3-Clause', 'HalfSpaceTrees / ADWIN streaming anomaly drift candidate (untrained)'),
        ('onnxruntime', 'onnxruntime', 'onnxruntime', 'MIT', 'CPU-only lightweight vision model runtime (requires real trained .onnx)'),
        ('paho_mqtt', 'paho.mqtt.client', 'paho-mqtt', 'EPL-2.0 / EDL-1.0', 'Optional MQTT telemetry adapter using validated v0.1 contract'),
    ]
    candidates = []
    for key, mod, dist, lic, role in specs:
        # Handle dotted module names safely
        try:
            present = importlib.util.find_spec(mod) is not None
        except ModuleNotFoundError:
            present = False
        ver = None
        if present:
            try:
                ver = importlib.metadata.version(dist)
            except Exception:
                ver = 'installed'
        if key in ('scikit_learn', 'river', 'onnxruntime'):
            readiness = 'available_untrained' if present else 'not_installed'
        else:
            readiness = 'ready' if present else 'not_installed'
        candidates.append({
            'id': key,
            'package': dist,
            'installed': present,
            'version': ver,
            'license': lic,
            'readiness': readiness,
            'role': role,
        })
    return {
        'candidates': candidates,
        'trained_neural_model_installed': False,
        'note': (
            'Optional ML libraries never auto-fabricate anomaly scores or model accuracy. '
            'Electrical anomaly detection currently runs the deterministic, auditable rules-v1.2 engine '
            'until sufficient real hardware telemetry is collected for held-out evaluation.'
        ),
    }


def verify_model_artifact(artifact_path: str | Path, models_dir: str | Path, expected_sha256: str) -> Path:
    """Enforce directory containment (`is_relative_to`) and exact SHA-256 integrity."""
    root = Path(models_dir).resolve()
    target = Path(artifact_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError('Model artifact path escapes authorized models directory')
    if not target.is_file():
        raise FileNotFoundError('Model artifact file not found')
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise ValueError('Valid 64-char SHA-256 digest required')
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    if digest.lower() != expected_sha256.lower():
        raise ValueError('Model artifact SHA-256 mismatch')
    return target


class IsolationForestCandidate:
    """Optional `scikit-learn` IsolationForest wrapper (requires real training data)."""

    def __init__(self, contamination: float = 0.05, random_state: int = 42):
        self.contamination = float(contamination)
        self.random_state = int(random_state)
        self._model = None

    @staticmethod
    def is_available() -> bool:
        return importlib.util.find_spec('sklearn') is not None

    def fit(self, feature_rows: list[list[float]]) -> dict:
        if not self.is_available():
            raise RuntimeError('scikit-learn is not installed')
        if not feature_rows or len(feature_rows) < 20:
            raise ValueError('At least 20 real baseline feature rows required to fit IsolationForest')
        from sklearn.ensemble import IsolationForest  # type: ignore
        self._model = IsolationForest(
            contamination=self.contamination,
            random_state=self.random_state,
            n_estimators=100,
        )
        self._model.fit(feature_rows)
        return {'samples_fitted': len(feature_rows), 'model': 'IsolationForest', 'status': 'fitted_unvalidated'}

    def score(self, feature_row: list[float]) -> dict:
        if self._model is None:
            return {'status': 'untrained', 'anomaly': None, 'score': None}
        pred = int(self._model.predict([feature_row])[0])
        score = float(self._model.decision_function([feature_row])[0])
        return {'status': 'scored', 'anomaly': pred == -1, 'score': round(score, 6)}


class RiverAnomalyCandidate:
    """Optional `river` HalfSpaceTrees streaming anomaly wrapper."""

    def __init__(self, seed: int = 42):
        self.seed = int(seed)
        self._model = None
        self.seen = 0

    @staticmethod
    def is_available() -> bool:
        return importlib.util.find_spec('river') is not None

    def update_and_score(self, features: dict[str, float]) -> dict:
        if not self.is_available():
            raise RuntimeError('river is not installed')
        if self._model is None:
            from river import anomaly  # type: ignore
            self._model = anomaly.HalfSpaceTrees(seed=self.seed)
        score = float(self._model.score_one(features))
        self._model.learn_one(features)
        self.seen += 1
        return {'status': 'scored' if self.seen >= 20 else 'warming_up', 'seen': self.seen, 'score': round(score, 6)}


class OnnxInferenceCandidate:
    """Optional CPU-only `onnxruntime` session loader with strict integrity checks."""

    def __init__(self, artifact_path: str | Path, models_dir: str | Path, expected_sha256: str):
        if importlib.util.find_spec('onnxruntime') is None:
            raise RuntimeError('onnxruntime is not installed')
        verified = verify_model_artifact(artifact_path, models_dir, expected_sha256)
        import onnxruntime as ort  # type: ignore
        self.artifact_path = verified
        self.session = ort.InferenceSession(str(verified), providers=['CPUExecutionProvider'])
