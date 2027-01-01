"""Minimal authenticated local-LAN device ingestion gateway for SolarGuard AI.

Keeps `backend.server` strictly bound to localhost (`127.0.0.1:8765`). This opt-in
gateway exposes ONLY device telemetry ingestion (`POST /api/v1/ingest`) and a minimal
readiness probe (`GET /api/v1/health`) to private RFC1918 LAN clients, reusing
`backend.security.RateLimiter` / `hash_token` and delegating credential verification,
origin/node anti-spoofing, schema validation, sequence checks, and SQLite storage to
the authoritative localhost backend.

Security rules:
- Refuses wildcard (`0.0.0.0`, `::`) and public bind addresses.
- Refuses non-loopback upstream URLs (prevents SSRF).
- Refuses plain HTTP on non-loopback LAN binds unless explicitly opted in.
- Rejects non-private/non-loopback client IPs.
- Rejects `simulated` / `replay` payloads and `sim_run_id` at the LAN edge.
- Never exposes operator/admin/login/simulation/command endpoints.
"""
import argparse
import http.client
import ipaddress
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from backend.engines.quality import NODES
from backend.security import RateLimiter, hash_token

MAX_DEVICE_JSON_BYTES = 16384
DEFAULT_ALLOWED_NODES = ('SG-PANEL', 'SG-ROBOT', 'SG-DOCK', 'SG-VISION')
DEFAULT_UPSTREAM_URL = 'http://127.0.0.1:8765'
RFC1918_NETWORKS = (
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
)


def _is_rfc1918_ipv4(ip):
    return ip.version == 4 and any(ip in net for net in RFC1918_NETWORKS)


def _parse_ip(raw_ip):
    ip = ipaddress.ip_address(raw_ip)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_loopback_host(host):
    if host == 'localhost':
        return True
    try:
        return _parse_ip(host).is_loopback
    except ValueError:
        return False


def is_allowed_bind_host(host):
    if not isinstance(host, str) or not host:
        return False
    if host == 'localhost':
        return True
    try:
        ip = _parse_ip(host)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        return False
    return ip.is_loopback or _is_rfc1918_ipv4(ip)


def is_allowed_client_ip(client_ip):
    try:
        ip = _parse_ip(client_ip)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        return False
    return ip.is_loopback or _is_rfc1918_ipv4(ip)


def parse_loopback_upstream(upstream_url):
    parsed = urlparse(upstream_url)
    if parsed.scheme != 'http':
        raise ValueError('Upstream URL must use http:// on loopback')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Upstream URL must not include credentials, query, or fragment')
    if parsed.path not in ('', '/'):
        raise ValueError('Upstream URL must not include a base path')
    host = parsed.hostname or ''
    if not is_loopback_host(host):
        raise ValueError('Upstream backend URL must point to loopback only')
    port = parsed.port or 80
    if not 1 <= port <= 65535:
        raise ValueError('Invalid upstream port')
    return host, port


def make_gateway_handler(upstream_url=DEFAULT_UPSTREAM_URL, allowed_nodes=None,
                         ip_limiter=None, token_limiter=None, upstream_timeout=5.0,
                         allow_loopback_only_check=True):
    upstream_host, upstream_port = parse_loopback_upstream(upstream_url)
    node_allow = frozenset(allowed_nodes if allowed_nodes is not None else DEFAULT_ALLOWED_NODES)
    if not node_allow or not node_allow.issubset(NODES):
        raise ValueError('allowed_nodes must be a non-empty subset of canonical SolarGuard nodes')
    per_ip = ip_limiter or RateLimiter(max_requests=120, window_seconds=60)
    per_token = token_limiter or RateLimiter(max_requests=60, window_seconds=60)

    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        timeout = 10

        def _client_ip(self):
            return self.client_address[0] if self.client_address else ''

        def _send_json(self, status, body):
            raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, allow_nan=False).encode('utf-8')
            self.close_connection = True
            self.send_response(status)
            for k, v in (
                ('Content-Type', 'application/json; charset=utf-8'),
                ('Content-Length', str(len(raw))),
                ('Connection', 'close'),
                ('Cache-Control', 'no-store'),
                ('X-Content-Type-Options', 'nosniff'),
                ('X-Frame-Options', 'DENY'),
                ('Referrer-Policy', 'no-referrer'),
                ('Permissions-Policy', 'camera=(), microphone=(), geolocation=()'),
            ):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _guard_client(self):
            cip = self._client_ip()
            if allow_loopback_only_check and not is_allowed_client_ip(cip):
                self._send_json(403, {'error': 'Client IP outside allowed private LAN'})
                return None
            if not per_ip.allow(cip or 'unknown'):
                self._send_json(429, {'error': 'Rate limit exceeded'})
                return None
            return cip

        def _forward(self, method, path, body=None, auth_header=None):
            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=upstream_timeout)
            try:
                headers = {'Accept': 'application/json'}
                if auth_header:
                    headers['Authorization'] = auth_header
                if body is not None:
                    headers['Content-Type'] = 'application/json'
                    headers['Content-Length'] = str(len(body))
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                resp_bytes = resp.read(MAX_DEVICE_JSON_BYTES * 2)
                return resp.status, resp_bytes
            finally:
                conn.close()

        def do_GET(self):
            if self._guard_client() is None:
                return
            path = urlparse(self.path).path
            if path != '/api/v1/health':
                return self._send_json(404, {'error': 'Not exposed on device gateway'})
            try:
                status, data = self._forward('GET', '/api/v1/health')
                if status != 200:
                    return self._send_json(502, {'error': 'Upstream backend unhealthy'})
                parsed = json.loads(data)
                return self._send_json(200, {
                    'status': parsed.get('status', 'ok'),
                    'gateway': 'lan_device_v1',
                    'hardware_actuation_enabled': False,
                })
            except (OSError, http.client.HTTPException, ValueError):
                return self._send_json(502, {'error': 'Upstream backend unavailable'})

        def do_POST(self):
            if self._guard_client() is None:
                return
            path = urlparse(self.path).path
            if path != '/api/v1/ingest':
                return self._send_json(404, {'error': 'Not exposed on device gateway'})

            auth_header = self.headers.get('Authorization', '')
            if not auth_header.startswith('Bearer ') or not auth_header[7:].strip():
                return self._send_json(401, {'error': 'Authentication required'})
            token = auth_header[7:]
            if not per_token.allow(hash_token(token)):
                return self._send_json(429, {'error': 'Device rate limit exceeded'})

            try:
                content_len = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                return self._send_json(422, {'error': 'Invalid Content-Length'})
            if not 1 <= content_len <= MAX_DEVICE_JSON_BYTES:
                return self._send_json(422, {'error': 'Invalid payload size'})

            raw = self.rfile.read(content_len)
            try:
                payload = json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                return self._send_json(422, {'error': 'Invalid JSON'})
            if not isinstance(payload, dict):
                return self._send_json(422, {'error': 'JSON object required'})

            # Never allow simulated or replay traffic through the real-device LAN gateway.
            origin = payload.get('data_origin')
            if origin is not None and origin != 'device':
                return self._send_json(403, {'error': 'DEVICE_ORIGIN_REQUIRED'})
            if 'sim_run_id' in payload:
                return self._send_json(403, {'error': 'SIMULATED_RUN_FORBIDDEN'})

            node_id = payload.get('node_id')
            if node_id is not None and node_id not in node_allow:
                return self._send_json(403, {'error': 'NODE_NOT_ALLOWED_ON_GATEWAY'})

            if not _is_finite_json(payload):
                return self._send_json(422, {'error': 'NON_FINITE_NUMBER'})
            canonical = json.dumps(payload, allow_nan=False).encode('utf-8')
            try:
                status, data = self._forward('POST', '/api/v1/ingest', body=canonical, auth_header=auth_header)
                return self._send_json(status, data)
            except (OSError, http.client.HTTPException):
                return self._send_json(502, {'error': 'Upstream backend unavailable'})

        def do_PUT(self):
            self._send_json(404, {'error': 'Not exposed on device gateway'})

        def do_DELETE(self):
            self._send_json(404, {'error': 'Not exposed on device gateway'})

        def do_OPTIONS(self):
            self._send_json(403, {'error': 'CORS not enabled on device gateway'})

        def log_message(self, format, *args):
            # Intentionally silent so bearer tokens and client data are never written to logs.
            pass

    return GatewayHandler


def _is_finite_json(obj):
    try:
        json.dumps(obj, allow_nan=False)
        return True
    except (ValueError, TypeError):
        return False


def create_gateway_server(host, port=8766, upstream_url=DEFAULT_UPSTREAM_URL,
                          allowed_nodes=None, tls_cert=None, tls_key=None,
                          allow_plain_http=False, ip_limiter=None, token_limiter=None):
    """Create the local LAN device ingestion gateway server without binding backend.server."""
    if not is_allowed_bind_host(host):
        raise ValueError('Gateway bind host must be loopback or a specific private RFC1918 IPv4 address')
    parse_loopback_upstream(upstream_url)

    use_tls = bool(tls_cert or tls_key)
    if use_tls:
        if not (tls_cert and tls_key):
            raise ValueError('Both tls_cert and tls_key are required to enable TLS')
        cert_path = Path(tls_cert)
        key_path = Path(tls_key)
        if not cert_path.is_file() or not key_path.is_file():
            raise ValueError('TLS certificate or key file not found')
    elif not is_loopback_host(host) and not allow_plain_http:
        raise ValueError(
            'Refusing plain HTTP on non-loopback LAN bind without TLS '
            '(configure tls_cert/tls_key or explicitly set allow_plain_http=True for an isolated lab Wi-Fi)'
        )

    handler = make_gateway_handler(
        upstream_url=upstream_url,
        allowed_nodes=allowed_nodes,
        ip_limiter=ip_limiter,
        token_limiter=token_limiter,
    )
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.tls_enabled = use_tls
    if use_tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description='SolarGuard minimal LAN device ingestion gateway')
    parser.add_argument('--host', default=os.getenv('SOLARGUARD_GATEWAY_BIND', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.getenv('SOLARGUARD_GATEWAY_PORT', '8766')))
    parser.add_argument('--upstream', default=os.getenv('SOLARGUARD_GATEWAY_UPSTREAM', DEFAULT_UPSTREAM_URL))
    parser.add_argument('--tls-cert', default=os.getenv('SOLARGUARD_GATEWAY_TLS_CERT') or None)
    parser.add_argument('--tls-key', default=os.getenv('SOLARGUARD_GATEWAY_TLS_KEY') or None)
    parser.add_argument(
        '--allow-plain-http',
        action='store_true',
        default=os.getenv('SOLARGUARD_GATEWAY_ALLOW_PLAIN_HTTP', '0') == '1',
    )
    parser.add_argument(
        '--allowed-nodes',
        default=os.getenv('SOLARGUARD_GATEWAY_ALLOWED_NODES', ','.join(DEFAULT_ALLOWED_NODES)),
    )
    args = parser.parse_args(argv)
    nodes = [n.strip() for n in args.allowed_nodes.split(',') if n.strip()]
    server = create_gateway_server(
        host=args.host,
        port=args.port,
        upstream_url=args.upstream,
        allowed_nodes=nodes,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
        allow_plain_http=args.allow_plain_http,
    )
    scheme = 'https' if server.tls_enabled else 'http'
    print(f'SolarGuard device gateway listening on {scheme}://{args.host}:{args.port} -> {args.upstream}', flush=True)
    print(f'Allowed nodes: {", ".join(nodes)} | Exposed endpoints: GET /api/v1/health, POST /api/v1/ingest', flush=True)
    if not server.tls_enabled and not is_loopback_host(args.host):
        print(
            'WARNING: Plain HTTP enabled on LAN interface. Bearer tokens cross local Wi-Fi in cleartext. '
            'Use only on a dedicated isolated lab network; enable TLS before shared/production use.',
            flush=True,
        )
    server.serve_forever()


if __name__ == '__main__':
    main()
