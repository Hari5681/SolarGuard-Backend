"""SolarGuard localhost-only REST gateway. Never expose this prototype to LAN/WAN.

Supports zero-dependency local execution (Python 3.10+ stdlib), strict RBAC/device
token separation, rate limiting, security headers, SSE real-time updates, OpenAPI
contract serving, and disabled-by-default hardware actuation.
"""
import base64
import hmac
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ai import VISION_CLASSES
from ai.capture import capture_from_webcam, encode_frame_jpeg, get_roi_config, probe_cameras
from ai.dataset_store import add_labeled_sample, apply_grouped_split, dataset_summary
from ai.datasets import validate_manifest
from ai.evaluation import evaluate_predictions
from ai.inference import benchmark_cv_runtime, predict_panel_image, recommend_candidates
from ai.mobilenet_pipeline import evaluate_mobilenet_readiness, get_pipeline_status
from ai.quality import DecoderUnavailableError
from backend.communication.mqtt_adapter import mqtt_adapter_status
from backend.core import InvalidEvent, Store
from backend.database import SCHEMA_VERSION
from backend.engines.alerts import AlertManager, validate_esp32_warehouse_ack
from backend.engines.lab_analytics import build_lab_summary
from backend.engines.ml_candidates import probe_ml_candidates
from backend.engines.quality import PANELS
from backend.engines.reporting import build_csv, build_summary_pdf
from backend.engines.solar_physics import (
    compare_actual_vs_expected,
    estimate_expected_power,
    physics_model_metadata,
)
from backend.security import RateLimiter, has_permission, validate_image_upload
from simulator.lab.auto_demo import AutoDemoController
from simulator.lab.benchmark import benchmark_to_csv, run_benchmark
from simulator.lab.interactive import InteractiveLabSession
from simulator.lab.runner import SimulationRunner
from simulator.lab.scenarios import list_scenarios

ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = ROOT / 'protocol' / 'openapi.json'
API_VERSION = '0.2.0'
MAX_JSON_BYTES = 32768
MAX_UPLOAD_JSON_BYTES = 7 * 1024 * 1024  # accommodates base64 of 5 MB image


def _load_env_node_tokens():
    """Optional JSON map SOLARGUARD_NODE_TOKENS='{\"SG-PANEL\":{\"token\":\"...\",\"origin\":\"device\"}}'."""
    raw = os.getenv('SOLARGUARD_NODE_TOKENS', '').strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def make_handler(store, operator_token, device_token, node_tokens=None, rate_limiter=None,
                 login_limiter=None, evidence_dir=None, allowed_origins=None, alert_manager=None,
                 auto_demo=None):
    node_tokens = node_tokens or {}
    alerts = alert_manager or AlertManager(auto_start_worker=True)
    demo = auto_demo or AutoDemoController()
    limiter = rate_limiter or RateLimiter(max_requests=600, window_seconds=60)
    auth_limiter = login_limiter or RateLimiter(max_requests=10, window_seconds=60)
    ev_dir = Path(evidence_dir) if evidence_dir else None
    cors_allow = set(allowed_origins or ())
    sim_locks = {}
    sim_locks_guard = threading.Lock()
    live_lab = InteractiveLabSession()
    live_lab_lock = threading.Lock()

    def _run_lock(run_id):
        with sim_locks_guard:
            if run_id not in sim_locks:
                sim_locks[run_id] = threading.Lock()
            return sim_locks[run_id]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        timeout = 10

        def _client_key(self):
            return self.client_address[0] if self.client_address else 'local'

        def _check_rate(self):
            if not limiter.allow(self._client_key()):
                store.log_security('http.rate_limit', 'denied', actor=self._client_key(), resource=urlparse(self.path).path)
                self.send(429, {'error': 'Rate limit exceeded'})
                return False
            return True

        def send(self, status, data, mime='application/json', extra_headers=None):
            body = data if isinstance(data, (bytes, bytearray)) else (
                json.dumps(data, allow_nan=False).encode('utf-8') if mime == 'application/json' else data
            )
            self.send_response(status)
            headers = {
                'Content-Type': mime + ('; charset=utf-8' if mime not in ('application/pdf', 'application/octet-stream') else ''),
                'Content-Length': str(len(body)),
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
                'X-Frame-Options': 'DENY',
                'Referrer-Policy': 'no-referrer',
                'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
                'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'",
            }
            if extra_headers:
                headers.update(extra_headers)
            # Close socket on error responses so unread request bodies cannot desync HTTP/1.1 keep-alive.
            if status >= 400:
                self.close_connection = True
                headers['Connection'] = 'close'
            req_origin = self.headers.get('Origin')
            if req_origin and req_origin in cors_allow:
                headers['Access-Control-Allow-Origin'] = req_origin
                headers['Vary'] = 'Origin'
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            req_origin = self.headers.get('Origin')
            if req_origin and req_origin in cors_allow:
                self.send_response(204)
                self.send_header('Access-Control-Allow-Origin', req_origin)
                self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type')
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
                self.send_header('Vary', 'Origin')
                self.end_headers()
                return
            self.send(403, {'error': 'Origin not allowed'})

        def _bearer(self):
            header = self.headers.get('Authorization', '')
            if header.startswith('Bearer '):
                return header[7:]
            return ''

        def auth_user(self, required_permission='read'):
            token = self._bearer()
            if not token:
                self.send(401, {'error': 'Authentication required'})
                return None
            # 1) Legacy operator token (localhost admin)
            if operator_token and hmac.compare_digest(token, operator_token):
                return {'user_id': 'env-operator', 'username': 'operator', 'role': 'admin'}
            # 2) DB session token (RBAC)
            session = store.verify_session(token)
            if not session:
                store.log_security('auth.bearer', 'denied', actor=self._client_key(), resource=urlparse(self.path).path)
                self.send(401, {'error': 'Authentication required'})
                return None
            if not has_permission(session['role'], required_permission):
                store.log_security('auth.rbac', 'denied', actor=session['user_id'], resource=urlparse(self.path).path, detail=required_permission)
                self.send(403, {'error': 'Forbidden: insufficient role permission'})
                return None
            return session

        def auth_device(self):
            token = self._bearer()
            if not token:
                self.send(401, {'error': 'Authentication required'})
                return None
            # 1) Per-node DB credential (supports both real device & simulated)
            cred = store.verify_device_token(token)
            if cred:
                return cred
            # 2) Optional env-configured node tokens
            for nid, cfg in node_tokens.items():
                tok = cfg.get('token', '') if isinstance(cfg, dict) else ''
                orig = cfg.get('origin', 'device') if isinstance(cfg, dict) else 'device'
                if tok and hmac.compare_digest(token, tok):
                    return {'node_id': nid, 'data_origin': orig, 'cred_id': 'env:' + nid}
            # 3) Legacy shared simulation token — NEVER permitted for real data_origin='device'
            if device_token and hmac.compare_digest(token, device_token):
                return {'node_id': None, 'data_origin': 'simulated', 'cred_id': 'legacy-shared-sim'}
            store.log_security('auth.device', 'denied', actor=self._client_key(), resource=urlparse(self.path).path)
            self.send(401, {'error': 'Authentication required'})
            return None

        def receive(self, max_bytes=MAX_JSON_BYTES):
            try:
                n = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise InvalidEvent('Invalid Content-Length')
            if not 1 <= n <= max_bytes:
                raise InvalidEvent('Invalid payload size')
            try:
                obj = json.loads(self.rfile.read(n))
            except (ValueError, json.JSONDecodeError):
                raise InvalidEvent('Invalid JSON')
            if not isinstance(obj, dict):
                raise InvalidEvent('JSON object required')
            return obj

        def do_GET(self):
            if not self._check_rate():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            q = parse_qs(parsed.query)
            origin = q.get('origin', [None])[0]
            if origin not in (None, 'device', 'simulated', 'replay', 'all'):
                return self.send(400, {'error': 'Invalid origin filter'})

            if path == '/':
                return self.send(200, {
                    'service': 'SolarGuard AI Backend API',
                    'api_version': API_VERSION,
                    'contract_version': '0.1',
                    'schema_version': SCHEMA_VERSION,
                    'health': '/api/v1/health',
                    'openapi': '/api/v1/openapi.json',
                    'hardware_actuation_enabled': False,
                })

            if path == '/api/v1/health':
                return self.send(200, {
                    'status': 'ok',
                    'api_version': API_VERSION,
                    'schema_version': SCHEMA_VERSION,
                    'hardware_actuation_enabled': False,
                })

            if path == '/api/v1/meta':
                return self.send(200, {
                    'name': 'SolarGuard AI Backend',
                    'api_version': API_VERSION,
                    'contract_version': '0.1',
                    'schema_version': SCHEMA_VERSION,
                    'hardware_actuation_enabled': False,
                    'bind_policy': 'localhost_only',
                    'supported_origins': ['device', 'simulated', 'replay'],
                })

            if path == '/api/v1/openapi.json':
                if OPENAPI_PATH.is_file():
                    return self.send(200, OPENAPI_PATH.read_bytes(), 'application/json')
                return self.send(404, {'error': 'OpenAPI specification not found'})

            if path == '/api/v1/simulation/scenarios':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'scenarios': list_scenarios()})

            if path == '/api/v1/simulation/runs':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'runs': store.list_sim_lab_runs()})

            if path == '/api/v1/simulation/demo/status':
                if not self.auth_user('read'):
                    return
                return self.send(200, demo.status())

            if path == '/api/v1/simulation/benchmarks':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'benchmarks': store.list_benchmarks()})

            if path.startswith('/api/v1/simulation/benchmarks/') and path.endswith('/export.csv'):
                if not self.auth_user('report:export'):
                    return
                bid = path[len('/api/v1/simulation/benchmarks/'):-len('/export.csv')].strip('/')
                rec = store.get_benchmark(bid)
                if not rec:
                    return self.send(404, {'error': 'Benchmark not found'})
                return self.send(
                    200,
                    benchmark_to_csv(rec),
                    'text/csv',
                    extra_headers={'Content-Disposition': f'attachment; filename="{bid}.csv"'},
                )

            if path.startswith('/api/v1/simulation/benchmarks/'):
                if not self.auth_user('read'):
                    return
                bid = path[len('/api/v1/simulation/benchmarks/'):].strip('/')
                rec = store.get_benchmark(bid)
                if not rec:
                    return self.send(404, {'error': 'Benchmark not found'})
                return self.send(200, rec)

            if path.startswith('/api/v1/simulation/runs/'):
                if not self.auth_user('read'):
                    return
                run_id = path[len('/api/v1/simulation/runs/'):].strip('/')
                # Never expose hidden ground truth or private checkpoint state on live run API
                rec = store.get_sim_lab_run(run_id, include_ground_truth=False, include_checkpoint=False)
                if not rec:
                    return self.send(404, {'error': 'Simulation run not found'})
                return self.send(200, rec)

            if path == '/api/v1/sim/jobs':
                dev = self.auth_device()
                if not dev:
                    return
                if dev.get('data_origin') != 'simulated':
                    return self.send(403, {'error': 'Simulation endpoint requires simulation credential'})
                run_id = q.get('run_id', [None])[0]
                return self.send(200, store.simulation(run_id=run_id))

            if path == '/api/v1/events':
                user = self.auth_user('read')
                if not user:
                    return
                # Single-snapshot endpoint; for continuous SSE use /api/v1/events/stream
                payload = json.dumps(store.overview(origin=origin), allow_nan=False)
                sse = f'event: status\ndata: {payload}\n\n'.encode('utf-8')
                self.send_response(200)
                for k, v in {
                    'Content-Type': 'text/event-stream; charset=utf-8',
                    'Content-Length': str(len(sse)),
                    'Cache-Control': 'no-cache',
                    'X-Content-Type-Options': 'nosniff',
                }.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(sse)
                return

            if path == '/api/v1/events/stream':
                user = self.auth_user('read')
                if not user:
                    return
                try:
                    interval = max(0.2, min(10.0, float(q.get('interval', ['1'])[0])))
                    max_events = max(1, min(60, int(q.get('max_events', ['10'])[0])))
                except ValueError:
                    return self.send(400, {'error': 'Invalid stream parameters'})
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                for idx in range(max_events):
                    payload = json.dumps(store.overview(origin=origin), allow_nan=False)
                    chunk = f'id: {idx + 1}\nevent: status\ndata: {payload}\n\n'.encode('utf-8')
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        break
                    if idx + 1 < max_events:
                        time.sleep(interval)
                return

            if path == '/api/v1/status':
                if not self.auth_user('read'):
                    return
                return self.send(200, store.overview(origin=origin))

            if path == '/api/v1/panels':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'panels': store.list_panels()})

            if path == '/api/v1/devices':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'devices': store.list_devices(origin=origin)})

            if path == '/api/v1/energy/summary':
                if not self.auth_user('read'):
                    return
                bucket = q.get('bucket', ['daily'])[0]
                if bucket not in ('hourly', 'daily', 'weekly', 'monthly'):
                    return self.send(400, {'error': 'Invalid bucket'})
                run_id = q.get('run_id', [None])[0]
                return self.send(200, store.energy_summary(origin=origin or 'device', bucket=bucket, sim_run_id=run_id))

            if path == '/api/v1/ai/classes':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'classes': list(VISION_CLASSES)})

            if path == '/api/v1/ai/roi-config':
                if not self.auth_user('read'):
                    return
                return self.send(200, get_roi_config())

            if path == '/api/v1/ai/cameras':
                if not self.auth_user('read'):
                    return
                return self.send(200, probe_cameras())

            if path == '/api/v1/ai/dataset/summary':
                if not self.auth_user('read'):
                    return
                ds_dir = os.getenv('SOLARGUARD_DATASET_DIR') or str(ROOT / 'datasets')
                return self.send(200, dataset_summary(ds_dir))

            if path == '/api/v1/ai/candidates':
                if not self.auth_user('read'):
                    return
                return self.send(200, recommend_candidates())

            if path == '/api/v1/ai/benchmark-cpu':
                if not self.auth_user('read'):
                    return
                return self.send(200, benchmark_cv_runtime(iterations=10))

            if path == '/api/v1/ai/ml-candidates':
                if not self.auth_user('read'):
                    return
                return self.send(200, probe_ml_candidates())

            if path == '/api/v1/physics/model':
                if not self.auth_user('read'):
                    return
                return self.send(200, physics_model_metadata())

            if path == '/api/v1/communication/mqtt-status':
                if not self.auth_user('read'):
                    return
                return self.send(200, mqtt_adapter_status())

            if path == '/api/v1/ai/pipeline-status':
                if not self.auth_user('read'):
                    return
                return self.send(200, {
                    'pipeline': get_pipeline_status(),
                    'mobilenet_v3_small': evaluate_mobilenet_readiness(),
                })

            if path == '/api/v1/analytics/predictive':
                if not self.auth_user('read'):
                    return
                run_id = q.get('run_id', [None])[0]
                return self.send(200, store.predictive_summary(origin=origin or 'device', sim_run_id=run_id))

            if path == '/api/v1/analytics/thresholds':
                if not self.auth_user('read'):
                    return
                return self.send(200, store.get_thresholds())

            if path == '/api/v1/analytics/cleaning-comparison':
                if not self.auth_user('read'):
                    return
                run_id = q.get('run_id', [None])[0]
                return self.send(200, store.cleaning_comparisons(origin=origin or 'device', sim_run_id=run_id))

            if path == '/api/v1/analytics/lab-summary':
                if not self.auth_user('read'):
                    return
                run_id = q.get('run_id', [None])[0]
                with store.lock:
                    payload = build_lab_summary(store.connection, origin=origin or 'device', sim_run_id=run_id)
                return self.send(200, payload)

            if path == '/api/v1/ai/diagnostics':
                if not self.auth_user('read'):
                    return
                eff = origin or 'device'
                return self.send(200, {
                    'origin_filter': eff,
                    'pipeline': get_pipeline_status(),
                    'mobilenet_v3_small': evaluate_mobilenet_readiness(),
                    'models': store.models(),
                    'active_model': store.get_active_vision_model(),
                    'recent_decisions': store.ai_decisions(limit=12),
                    'thresholds': store.get_thresholds(),
                })

            if path == '/api/v1/auth/me':
                user = self.auth_user('read')
                if not user:
                    return
                return self.send(200, user)

            if path == '/api/v1/evidence':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'evidence': store.list_evidence(q.get('panel_id', [None])[0], origin=origin)})

            if path.startswith('/api/v1/evidence/') and path.endswith('/image'):
                if not self.auth_user('read'):
                    return
                ev_id = path[len('/api/v1/evidence/'):-len('/image')].strip('/')
                rec = store.get_evidence(ev_id)
                if not rec or not rec.get('storage_key') or not ev_dir:
                    return self.send(404, {'error': 'Evidence image not found'})
                fpath = (ev_dir / rec['storage_key']).resolve()
                if fpath.parent != ev_dir.resolve() or not fpath.is_file():
                    return self.send(404, {'error': 'Evidence image not found'})
                return self.send(200, fpath.read_bytes(), rec.get('mime_type') or 'application/octet-stream')

            if path == '/api/v1/ai/models':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'models': store.models(), 'active': store.get_active_vision_model(), 'audit': store.list_model_audit()})

            if path == '/api/v1/ai/inferences':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'inferences': store.list_inferences(q.get('panel_id', [None])[0], origin=origin)})

            if path == '/api/v1/ai/decisions':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'decisions': store.ai_decisions(q.get('panel_id', [None])[0])})

            if path == '/api/v1/notifications':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'notifications': store.notifications(origin=origin)})

            if path == '/api/v1/alerts':
                if not self.auth_user('read'):
                    return
                return self.send(200, {
                    'alerts': alerts.list_alerts(origin=origin),
                    'voice': alerts.voice_status(),
                })

            if path == '/api/v1/warehouse/alert-state':
                # Enrolled real-device ESP32 token strictly gets origin='device'; operators can inspect any origin
                caller_origin = origin or 'device'
                auth_header = self._bearer()
                dev_cred = store.verify_device_token(auth_header) if auth_header else None
                if dev_cred and dev_cred.get('data_origin') == 'device':
                    caller_origin = 'device'
                else:
                    if not self.auth_user('read'):
                        return
                ov = store.overview(origin=caller_origin)
                rb = (ov.get('robot') or {}).get('state')
                dk = (ov.get('dock') or {}).get('charger_status')
                hb = ((ov.get('connectivity') or {}).get('dock') or {}).get('status', 'unknown')
                return self.send(200, alerts.current_warehouse_state(origin=caller_origin, robot_state=rb, dock_state=dk, heartbeat_status=hb))

            if path == '/api/v1/audit/security':
                if not self.auth_user('audit:read'):
                    return
                return self.send(200, {'audit': store.security_audit()})

            if path == '/api/v1/audit/faults':
                if not self.auth_user('read'):
                    return
                return self.send(200, {'audit': store.fault_audit(q.get('fault_id', [None])[0])})

            if path == '/api/v1/history':
                if not self.auth_user('read'):
                    return
                try:
                    limit = min(2000, max(1, int(q.get('limit', ['200'])[0])))
                    offset = max(0, int(q.get('offset', ['0'])[0]))
                except ValueError:
                    return self.send(400, {'error': 'Invalid pagination parameter'})
                since = q.get('since', [None])[0]
                until = q.get('until', [None])[0]
                return self.send(200, {'events': store.recent(q.get('type', [None])[0], limit, origin=origin, offset=offset, since=since, until=until)})

            if path == '/api/v1/export.csv':
                if not self.auth_user('report:export'):
                    return
                return self.send(
                    200,
                    build_csv(store.recent(limit=2000, origin=origin)),
                    'text/csv',
                    extra_headers={'Content-Disposition': 'attachment; filename="solarguard-events.csv"'},
                )

            if path == '/api/v1/reports/summary.pdf':
                if not self.auth_user('report:export'):
                    return
                pdf = build_summary_pdf(store.overview(origin=origin), origin_filter=origin or 'all')
                return self.send(
                    200,
                    pdf,
                    'application/pdf',
                    extra_headers={'Content-Disposition': 'attachment; filename="solarguard-summary.pdf"'},
                )

            return self.send(404, {'error': 'Not found'})

        def do_POST(self):
            if not self._check_rate():
                return
            path = urlparse(self.path).path

            # Device ingestion endpoint
            if path == '/api/v1/ingest':
                dev = self.auth_device()
                if not dev:
                    return
                try:
                    e = self.receive()
                    return self.send(200, store.ingest(e, auth_context=dev))
                except (InvalidEvent, KeyError, TypeError) as exc:
                    return self.send(422, {'error': str(exc)})

            # User login (unauthenticated, dedicated login rate limit)
            if path == '/api/v1/auth/login':
                if not auth_limiter.allow(self._client_key()):
                    store.log_security('auth.login.rate_limit', 'denied', actor=self._client_key())
                    return self.send(429, {'error': 'Too many login attempts'})
                try:
                    body = self.receive()
                    res = store.authenticate_user(body.get('username', ''), body.get('password', ''))
                    if not res:
                        return self.send(401, {'error': 'Invalid credentials'})
                    return self.send(200, res)
                except InvalidEvent as exc:
                    return self.send(422, {'error': str(exc)})

            if path == '/api/v1/auth/logout':
                revoked = store.revoke_session(self._bearer())
                return self.send(200, {'revoked': revoked})

            # Hard-blocked actuation endpoint (always 403 for authenticated callers)
            if path == '/api/v1/command':
                user = self.auth_user('read')
                if not user:
                    return
                store.log_security('command.actuation', 'denied', actor=user['user_id'], resource='/api/v1/command', detail='HARDWARE_ACTUATION_DISABLED')
                return self.send(403, {'accepted': False, 'reason': 'HARDWARE_ACTUATION_DISABLED'})

            if path == '/api/v1/simulation/benchmarks':
                user = self.auth_user('simulation:manage')
                if not user:
                    return
                try:
                    body = self.receive()
                    scens = body.get('scenarios')
                    seeds = list(body.get('seeds', [11, 22, 33]))
                    if scens is not None and (not isinstance(scens, list) or len(scens) > 15):
                        raise InvalidEvent('scenarios must be a list of at most 15 items')
                    if len(seeds) == 0 or len(seeds) > 10:
                        raise InvalidEvent('seeds must contain 1 to 10 items')
                    scen_count = len(scens) if scens else 13
                    if scen_count * len(seeds) > 150:
                        raise InvalidEvent('Benchmark run budget exceeded (max 150 scenario-seed pairs)')
                    report = run_benchmark(
                        scenarios=scens,
                        seeds=tuple(int(s) for s in seeds),
                        policies=body.get('policies'),
                        step_seconds=float(body.get('step_seconds', 10.0)),
                    )
                    saved = store.save_benchmark(report)
                    store.log_security('sim.benchmark.create', 'allowed', actor=user['user_id'], resource=saved['bench_id'])
                    return self.send(201, saved)
                except (InvalidEvent, ValueError, KeyError, TypeError) as exc:
                    return self.send(422, {'error': str(exc)})

            # One-click continuous demo simulation (strictly simulated origin, zero hardware actuation)
            if path in ('/api/v1/simulation/demo/start', '/api/v1/simulation/demo/stop',
                        '/api/v1/simulation/demo/pause', '/api/v1/simulation/demo/resume'):
                user = self.auth_user('simulation:manage')
                if not user:
                    return
                try:
                    cl_hdr = self.headers.get('Content-Length')
                    body = self.receive() if (cl_hdr and int(cl_hdr) > 0) else {}
                    if path.endswith('/stop'):
                        res = demo.stop()
                        store.log_security('sim.demo.stop', 'allowed', actor=user['user_id'])
                    elif path.endswith('/pause'):
                        res = demo.pause()
                    elif path.endswith('/resume'):
                        res = demo.resume()
                    else:
                        res = demo.start(
                            store,
                            scenario=body.get('scenario', 'long_gradual_dust'),
                            policy=body.get('policy', 'evidence_gated'),
                            seed=int(body.get('seed', 42)),
                            interval_seconds=float(body.get('interval_seconds', 2.0)),
                            loop=bool(body.get('loop', True)),
                            prime_steps=int(body.get('prime_steps', 3)),
                        )
                        store.log_security('sim.demo.start', 'allowed', actor=user['user_id'], resource=res.get('run_id'))
                    return self.send(200, res)
                except (InvalidEvent, ValueError, KeyError, TypeError) as exc:
                    return self.send(422, {'error': str(exc)})

            # Interactive live Simulation Laboratory (streams via canonical v0.1 simulated envelope)
            if path in ('/api/v1/simulation/interactive/step', '/api/v1/simulation/interactive/reset'):
                user = self.auth_user('simulation:manage')
                if not user:
                    return
                try:
                    # Always drain any JSON request body (including on /reset) to keep HTTP/1.1 pooled connections clean.
                    cl_hdr = self.headers.get('Content-Length')
                    body = self.receive() if (path.endswith('/step') or (cl_hdr and int(cl_hdr) > 0)) else {}
                    with live_lab_lock:
                        if path.endswith('/reset'):
                            res = live_lab.reset()
                        else:
                            res = live_lab.step_and_emit(store, body)
                    return self.send(200, res)
                except (InvalidEvent, ValueError, KeyError, TypeError) as exc:
                    return self.send(422, {'error': str(exc)})

            # Simulation lab management endpoints (completely separate from physical device controls)
            if path == '/api/v1/simulation/runs' or (path.startswith('/api/v1/simulation/runs/') and path.endswith('/control')):
                user = self.auth_user('simulation:manage')
                if not user:
                    return
                try:
                    body = self.receive()
                    if path == '/api/v1/simulation/runs':
                        scenario_name = body.get('scenario', 'healthy')
                        seed = int(body.get('seed', 42))
                        speed = float(body.get('speed', 1.0))
                        auto_run = bool(body.get('auto_run', True))
                        policy_name = body.get('policy', 'no_clean')
                        ingest_events = bool(body.get('ingest_events', False))
                        runner = SimulationRunner(scenario=scenario_name, seed=seed, speed=speed, policy_name=policy_name)
                        sink = store.ingest_simulated_virtual if ingest_events else None
                        result = runner.run_all(sink=sink) if auto_run else runner.result_summary()
                        store.save_sim_lab_run(
                            run_id=runner.run_id,
                            scenario=runner.scenario_name,
                            seed=runner.seed,
                            state=runner.state,
                            virtual_time_utc=runner.clock.now_iso(),
                            step_index=runner.step_index,
                            total_steps=runner.total_steps,
                            config={'speed': speed, 'auto_run': auto_run, 'policy': policy_name, 'ingest_events': ingest_events, 'manifest': runner.manifest},
                            checkpoint=runner.checkpoint(),
                            result=result,
                            ground_truth=runner.ground_truth_log,
                        )
                        store.log_security('sim.run.create', 'allowed', actor=user['user_id'], resource=runner.run_id, detail=f'scenario={scenario_name} seed={seed} policy={policy_name}')
                        return self.send(201, result)
                    # Control endpoint: /api/v1/simulation/runs/<run_id>/control (per-run lock prevents corruption)
                    run_id = path[len('/api/v1/simulation/runs/'):-len('/control')].strip('/')
                    action = body.get('action')
                    with _run_lock(run_id):
                        rec = store.get_sim_lab_run(run_id, include_ground_truth=True, include_checkpoint=True)
                        if not rec or not rec.get('checkpoint'):
                            return self.send(404, {'error': 'Simulation run not found'})
                        runner = SimulationRunner.from_checkpoint(rec['checkpoint'])
                        if action == 'pause':
                            runner.pause()
                        elif action == 'resume':
                            runner.resume()
                        elif action == 'stop':
                            runner.pause()
                            runner.state = 'stopped'
                        elif action == 'reset':
                            runner.reset()
                        elif action == 'step':
                            runner.resume()
                            sink = store.ingest_simulated_virtual if rec['config'].get('ingest_events') else None
                            runner.step(sink=sink)
                        else:
                            raise InvalidEvent('Invalid action (use pause, resume, stop, reset, or step)')
                        result = runner.result_summary()
                        store.save_sim_lab_run(
                            run_id=runner.run_id,
                            scenario=runner.scenario_name,
                            seed=runner.seed,
                            state=runner.state if runner.state != 'stopped' else 'paused',
                            virtual_time_utc=runner.clock.now_iso(),
                            step_index=runner.step_index,
                            total_steps=runner.total_steps,
                            config=rec['config'],
                            checkpoint=runner.checkpoint(),
                            result=result,
                            ground_truth=runner.ground_truth_log,
                        )
                    return self.send(200, result)
                except (InvalidEvent, ValueError, KeyError, TypeError) as exc:
                    return self.send(422, {'error': str(exc)})

            # Permission-mapped operator endpoints
            perm_map = {
                '/api/v1/maintenance': 'maintenance:create',
                '/api/v1/physics/estimate': 'read',
                '/api/v1/fault/state': 'fault:state',
                '/api/v1/analytics/thresholds': 'fault:state',
                '/api/v1/notifications/ack': 'notification:ack',
                '/api/v1/alerts/emit': 'notification:ack',
                '/api/v1/alerts/ack': 'notification:ack',
                '/api/v1/alerts/voice': 'notification:ack',
                '/api/v1/warehouse/alert-ack': 'notification:ack',
                '/api/v1/ai/fuse': 'ai:fuse',
                '/api/v1/ai/dataset/validate': 'ai:fuse',
                '/api/v1/ai/dataset/label': 'evidence:upload',
                '/api/v1/ai/dataset/split': 'ai:fuse',
                '/api/v1/ai/camera/capture': 'evidence:upload',
                '/api/v1/ai/models/register': 'model:manage',
                '/api/v1/ai/models/activate': 'model:manage',
                '/api/v1/ai/models/rollback': 'model:manage',
                '/api/v1/ai/evaluate': 'ai:fuse',
                '/api/v1/ai/infer': 'ai:fuse',
                '/api/v1/evidence/upload': 'evidence:upload',
                '/api/v1/evidence/review': 'evidence:upload',
                '/api/v1/users': 'user:manage',
                '/api/v1/devices/enroll': 'device:manage',
                '/api/v1/devices/rotate': 'device:manage',
                '/api/v1/devices/revoke': 'device:manage',
            }
            if path not in perm_map:
                if not self.auth_user('read'):
                    return
                return self.send(404, {'error': 'Not found'})

            user = self.auth_user(perm_map[path])
            if not user:
                return
            try:
                max_b = MAX_UPLOAD_JSON_BYTES if path in ('/api/v1/evidence/upload', '/api/v1/ai/dataset/label', '/api/v1/ai/infer') else MAX_JSON_BYTES
                body = self.receive(max_bytes=max_b)
                if path == '/api/v1/maintenance':
                    mid = store.report_issue(body.get('panel_id'), body.get('description'), body.get('fault_id'), actor=user['user_id'])
                    return self.send(201, {'id': mid})
                if path == '/api/v1/physics/estimate':
                    est = estimate_expected_power(
                        body.get('panel_spec'),
                        panel_id=body.get('panel_id', 'SG-P01'),
                        irradiance_wm2=body.get('irradiance_wm2'),
                        relative_light=body.get('relative_light'),
                        ambient_temp_c=body.get('ambient_temp_c'),
                        panel_temp_c=body.get('panel_temp_c'),
                        soiling_loss=body.get('soiling_loss', 0.0),
                        shading_loss=body.get('shading_loss', 0.0),
                    )
                    if 'actual_power_w' in body:
                        est['comparison'] = compare_actual_vs_expected(
                            body.get('actual_power_w'),
                            est.get('expected_power_w'),
                            quality=body.get('quality', 'valid'),
                            interval_hours=body.get('interval_hours'),
                        )
                    return self.send(200, est)
                if path == '/api/v1/fault/state':
                    store.change_fault(body.get('fault_id'), body.get('state'), actor=user['user_id'], reason=body.get('reason', ''))
                    return self.send(200, {'updated': True})
                if path == '/api/v1/analytics/thresholds':
                    return self.send(200, store.update_thresholds(body, actor=user['user_id']))
                if path == '/api/v1/notifications/ack':
                    ok = store.ack_notification(body.get('id'), actor=user['user_id'])
                    return self.send(200, {'acknowledged': ok})
                if path == '/api/v1/alerts/emit':
                    res = alerts.emit(
                        body.get('condition'),
                        panel_id=body.get('panel_id'),
                        data_origin=body.get('data_origin', 'simulated'),
                        detail=body.get('detail', ''),
                        force=bool(body.get('force', False)),
                        sim_run_id=body.get('sim_run_id'),
                        speak=bool(body.get('speak', True)),
                    )
                    return self.send(200 if res.get('suppressed') else 201, res)
                if path == '/api/v1/alerts/ack':
                    acked = alerts.acknowledge(body.get('alert_id'), actor=user['user_id'])
                    if not acked:
                        return self.send(404, {'error': 'Alert not found'})
                    return self.send(200, {'acknowledged': True, 'alert': acked})
                if path == '/api/v1/alerts/voice':
                    return self.send(200, alerts.configure_voice(
                        enabled=body.get('enabled'),
                        volume=body.get('volume'),
                    ))
                if path == '/api/v1/warehouse/alert-ack':
                    ack_info = validate_esp32_warehouse_ack(body)
                    acked = alerts.acknowledge(ack_info['alert_id'], actor=ack_info['node_id'])
                    if not acked:
                        return self.send(404, {'error': 'Alert not found'})
                    return self.send(200, {'acknowledged': True, 'ack': ack_info, 'alert': acked})
                if path == '/api/v1/ai/dataset/validate':
                    return self.send(200, validate_manifest(body))
                if path == '/api/v1/ai/dataset/label':
                    ds_dir = os.getenv('SOLARGUARD_DATASET_DIR') or str(ROOT / 'datasets')
                    raw = None
                    if body.get('data_base64'):
                        raw = base64.b64decode(body['data_base64'], validate=True)
                    elif body.get('evidence_id') and ev_dir:
                        ev_rec = store.get_evidence(body['evidence_id'])
                        if not ev_rec or not ev_rec.get('storage_key'):
                            raise InvalidEvent('Stored evidence image not found')
                        fp = (ev_dir / ev_rec['storage_key']).resolve()
                        if fp.parent != ev_dir.resolve() or not fp.is_file():
                            raise InvalidEvent('Stored evidence file missing')
                        raw = fp.read_bytes()
                    else:
                        raise InvalidEvent('Supply data_base64 or stored evidence_id')
                    entry = add_labeled_sample(
                        ds_dir, raw,
                        panel_id=body.get('panel_id'),
                        label=body.get('label'),
                        session_id=body.get('session_id', ''),
                        scene_id=body.get('scene_id'),
                        notes=body.get('notes', ''),
                    )
                    return self.send(201, entry)
                if path == '/api/v1/ai/dataset/split':
                    ds_dir = os.getenv('SOLARGUARD_DATASET_DIR') or str(ROOT / 'datasets')
                    return self.send(200, apply_grouped_split(ds_dir, seed=int(body.get('seed', 42))))
                if path == '/api/v1/ai/camera/capture':
                    panel_id = body.get('panel_id', 'SG-P01')
                    if panel_id not in PANELS:
                        raise InvalidEvent('Invalid panel_id')
                    roi = body.get('roi')
                    cap = capture_from_webcam(
                        device_index=int(body.get('device_index', 0)),
                        panel_id=panel_id,
                        session_id=body.get('session_id', 'SESSION-LOCAL'),
                        roi=roi,
                    )
                    if not cap.get('ok'):
                        return self.send(503, cap)
                    jpg = encode_frame_jpeg(cap['roi_frame'] if roi else cap['frame'])
                    ev_rec = None
                    if body.get('save_evidence', True):
                        meta = validate_image_upload(jpg, filename='webcam_capture.jpg', require_decoder=True)
                        if ev_dir:
                            ev_dir.mkdir(parents=True, exist_ok=True)
                            dest = (ev_dir / meta['storage_key']).resolve()
                            if dest.parent != ev_dir.resolve():
                                raise InvalidEvent('Invalid storage path')
                            dest.write_bytes(jpg)
                        ev_rec = store.record_evidence(
                            panel_id=panel_id,
                            meta=meta,
                            event_id=body.get('event_id'),
                            roi_id=f'{panel_id}-ROI',
                            quality=cap['quality']['quality'],
                            vision_class='unknown',
                            data_origin=body.get('data_origin', 'device'),
                            config_rev=body.get('config_rev', get_roi_config()['config_rev']),
                            sim_run_id=body.get('sim_run_id'),
                        )
                    return self.send(200, {
                        'ok': True,
                        'panel_id': panel_id,
                        'shape': cap['shape'],
                        'roi_shape': cap['roi_shape'],
                        'quality': cap['quality'],
                        'captured_at': cap['captured_at'],
                        'evidence': ev_rec,
                        'preview_base64': base64.b64encode(jpg).decode('ascii'),
                        'mime_type': 'image/jpeg',
                    })
                if path == '/api/v1/ai/evaluate':
                    return self.send(200, evaluate_predictions(
                        body.get('records', []),
                        dataset_version=body.get('dataset_version', 'unknown'),
                        model_version=body.get('model_version', 'unknown'),
                        split=body.get('split', 'test'),
                        data_origin=body.get('data_origin', 'synthetic_fixture'),
                    ))
                if path == '/api/v1/ai/models/register':
                    models_dir = os.getenv('SOLARGUARD_MODELS_DIR') or str(ROOT / 'models_local')
                    return self.send(201, store.register_vision_model(
                        model_id=body.get('model_id'),
                        version=body.get('version'),
                        artifact_path=body.get('artifact_path', ''),
                        sha256=body.get('sha256', ''),
                        dataset_id=body.get('dataset_id'),
                        eval_metrics=body.get('eval_metrics'),
                        notes=body.get('notes', ''),
                        actor=user['user_id'],
                        models_dir=models_dir,
                    ))
                if path == '/api/v1/ai/models/activate':
                    return self.send(200, store.activate_vision_model(
                        model_id=body.get('model_id'),
                        version=body.get('version'),
                        actor=user['user_id'],
                    ))
                if path == '/api/v1/ai/models/rollback':
                    return self.send(200, store.rollback_vision_model(
                        model_id=body.get('model_id'),
                        actor=user['user_id'],
                    ))
                if path == '/api/v1/ai/infer':
                    # v0.5.1 Security: NEVER permit client-supplied artifact paths or hash overrides!
                    forbidden_keys = {'artifact_path', 'expected_sha256', 'artifact', 'sha256'}
                    if forbidden_keys.intersection(body.keys()):
                        store.log_security('ai.infer.override_blocked', 'denied', actor=user['user_id'], detail='CLIENT_ARTIFACT_OVERRIDE_FORBIDDEN')
                        return self.send(403, {'error': 'CLIENT_ARTIFACT_OVERRIDE_FORBIDDEN'})
                    panel_id = body.get('panel_id')
                    if panel_id not in PANELS:
                        raise InvalidEvent('Invalid or missing panel_id')
                    origin_val = body.get('data_origin', 'device')
                    if origin_val not in ('device', 'simulated', 'replay'):
                        raise InvalidEvent('Invalid data_origin')
                    ev_id = body.get('evidence_id')
                    sim_run = body.get('sim_run_id')
                    exp_cfg = body.get('expected_config_rev')
                    event_id = body.get('event_id')
                    raw_img = None
                    if ev_id:
                        ev_rec, raw_img, ver_err = store.verify_evidence_for_inference(
                            evidence_id=ev_id,
                            panel_id=panel_id,
                            data_origin=origin_val,
                            expected_config_rev=exp_cfg,
                            sim_run_id=sim_run,
                        )
                        if ver_err:
                            abstained = {
                                'panel_id': panel_id,
                                'evidence_id': ev_id,
                                'quality': 'unknown',
                                'class': 'unknown',
                                'uncertainty': 'high',
                                'model_version': None,
                                'inference_ms': 0.0,
                                'reason_codes': [ver_err],
                                'physical_actuation_authorized': False,
                            }
                            return self.send(200, store.record_inference(
                                abstained, evidence_id=ev_id, event_id=event_id,
                                config_rev=exp_cfg, data_origin=origin_val,
                                sim_run_id=sim_run, actor=user['user_id'],
                            ))
                        event_id = event_id or ev_rec.get('event_id')
                        exp_cfg = exp_cfg or ev_rec.get('config_rev')
                    elif body.get('data_base64'):
                        raw_img = base64.b64decode(body['data_base64'], validate=True)

                    reg_model = store.get_active_vision_model(body.get('model_id'))
                    # Enforce server-authorized MODELS_DIR boundary before loading artifact
                    if reg_model:
                        models_dir = Path(os.getenv('SOLARGUARD_MODELS_DIR') or str(ROOT / 'models_local')).resolve()
                        ap = Path(reg_model.get('artifact_path') or '').resolve()
                        if not ap.is_relative_to(models_dir):
                            reg_model = None
                    result = predict_panel_image(
                        image_bytes=raw_img,
                        panel_id=panel_id,
                        registered_model=reg_model,
                        evidence_id=ev_id,
                        roi=body.get('roi'),
                    )
                    persisted = store.record_inference(
                        result, evidence_id=ev_id, event_id=event_id,
                        config_rev=exp_cfg, data_origin=origin_val,
                        sim_run_id=sim_run,
                        model_id=reg_model['model_id'] if reg_model else None,
                        actor=user['user_id'],
                    )
                    return self.send(200, persisted)
                if path == '/api/v1/ai/fuse':
                    res = store.run_fusion(
                        body.get('panel_id'),
                        origin=body.get('origin', 'device'),
                        event_id=body.get('event_id'),
                        evidence_id=body.get('evidence_id'),
                        expected_config_rev=body.get('expected_config_rev'),
                        vision_event=body.get('vision_event'),
                    )
                    return self.send(200, res)
                if path == '/api/v1/evidence/review':
                    rec = store.review_evidence(
                        evidence_id=body.get('evidence_id'),
                        vision_class=body.get('vision_class'),
                        quality=body.get('quality', 'valid'),
                        reviewer=user['user_id'],
                    )
                    return self.send(200, rec)
                if path == '/api/v1/evidence/upload':
                    panel_id = body.get('panel_id')
                    if panel_id not in PANELS:
                        raise InvalidEvent('Invalid or missing panel_id')
                    origin_val = body.get('data_origin', 'device')
                    if origin_val not in ('device', 'simulated', 'replay'):
                        raise InvalidEvent('Invalid data_origin')
                    raw_b64 = body.get('data_base64', '')
                    raw = base64.b64decode(raw_b64, validate=True)
                    # E0.6: Require full decode via maintained decoder (Pillow or OpenCV); fail safely if unavailable
                    meta = validate_image_upload(raw, filename=body.get('filename', 'capture.png'), require_decoder=True)
                    if ev_dir:
                        ev_dir.mkdir(parents=True, exist_ok=True)
                        dest = (ev_dir / meta['storage_key']).resolve()
                        if dest.parent != ev_dir.resolve():
                            raise InvalidEvent('Invalid storage path')
                        dest.write_bytes(raw)
                    rec = store.record_evidence(
                        panel_id=panel_id,
                        meta=meta,
                        event_id=body.get('event_id'),
                        roi_id=body.get('roi_id'),
                        quality='unknown',
                        vision_class='unknown',
                        data_origin=origin_val,
                        config_rev=body.get('config_rev'),
                        sim_run_id=body.get('sim_run_id'),
                    )
                    return self.send(201, rec)
                if path == '/api/v1/users':
                    return self.send(201, store.create_user(body.get('username'), body.get('password'), body.get('role', 'viewer'), actor=user['user_id']))
                if path == '/api/v1/devices/enroll':
                    return self.send(201, store.enroll_device(
                        body.get('node_id'),
                        data_origin=body.get('data_origin', 'device'),
                        device_class=body.get('device_class', 'esp32'),
                        capabilities=body.get('capabilities'),
                        firmware_rev=body.get('firmware_rev'),
                        config_rev=body.get('config_rev'),
                        actor=user['user_id'],
                    ))
                if path == '/api/v1/devices/rotate':
                    return self.send(200, store.rotate_device_credential(body.get('node_id'), actor=user['user_id']))
                if path == '/api/v1/devices/revoke':
                    return self.send(200, {'revoked': store.revoke_device_credential(body.get('cred_id'), actor=user['user_id'])})
            except DecoderUnavailableError as exc:
                return self.send(503, {'error': str(exc)})
            except (InvalidEvent, ValueError, KeyError, TypeError) as exc:
                return self.send(422, {'error': str(exc)})
            except Exception:
                return self.send(500, {'error': 'Internal server error'})

        def log_message(self, format, *args):
            # Intentionally silent by default to avoid leaking tokens/query strings to stdout.
            pass

    return Handler


def create_server(host='127.0.0.1', port=8765, db_path=None, operator_token=None, device_token=None,
                  node_tokens=None, evidence_dir=None):
    """Factory that avoids import-time DB creation side effects."""
    if host not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Nonlocal network bind prohibited')
    db = Path(db_path or os.environ.get('SOLARGUARD_DB', str(ROOT / 'solarguard.sqlite3')))
    ev = evidence_dir or os.getenv('SOLARGUARD_EVIDENCE_DIR')
    store = Store(db, evidence_dir=ev)
    op_tok = operator_token if operator_token is not None else os.getenv('SOLARGUARD_TOKEN', '')
    dev_tok = device_token if device_token is not None else os.getenv('SOLARGUARD_DEVICE_TOKEN', '')
    nt = node_tokens if node_tokens is not None else _load_env_node_tokens()
    cors_raw = os.getenv('SOLARGUARD_ALLOWED_ORIGINS', '').strip()
    allowed = [o.strip() for o in cors_raw.split(',') if o.strip()] if cors_raw else []
    auto_demo = AutoDemoController()
    handler = make_handler(store, op_tok, dev_tok, node_tokens=nt, evidence_dir=ev, allowed_origins=allowed, auto_demo=auto_demo)
    server = ThreadingHTTPServer((host, port), handler)
    server.store = store
    server.auto_demo = auto_demo
    return server


def main():
    host = os.getenv('SOLARGUARD_BIND', '127.0.0.1')
    if host not in ('localhost', '127.0.0.1', '::1'):
        raise SystemExit('Nonlocal network bind prohibited')
    op_tok = os.getenv('SOLARGUARD_TOKEN', '')
    dev_tok = os.getenv('SOLARGUARD_DEVICE_TOKEN', '')
    if not op_tok or not dev_tok or op_tok == dev_tok:
        raise SystemExit('Set distinct SOLARGUARD_TOKEN and SOLARGUARD_DEVICE_TOKEN')
    port = int(os.getenv('SOLARGUARD_PORT', '8765'))
    server = create_server(host=host, port=port, operator_token=op_tok, device_token=dev_tok)

    def _graceful_shutdown(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _graceful_shutdown)
            except (OSError, ValueError):
                pass

    print(f'Local SolarGuard dashboard: http://{host}:{port}', flush=True)
    try:
        server.serve_forever()
    finally:
        server.auto_demo.stop()
        server.server_close()
        server.store.connection.close()


if __name__ == '__main__':
    main()
