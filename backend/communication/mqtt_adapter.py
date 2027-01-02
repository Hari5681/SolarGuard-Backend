"""Optional MQTT telemetry adapter for SolarGuard AI (v0.8.2).

Uses `paho-mqtt>=2.2.0` ONLY when explicitly installed and enabled; the core REST
backend never requires an MQTT broker or Mosquitto service.

Every inbound MQTT message passes through the EXACT same v0.1 canonical validator
(`validate_envelope_and_payload`) and `store.ingest()` pipeline as HTTP `/api/v1/ingest`:
- Strict topic format: `<prefix>/<origin>/<node_id>/<message_type>`
  where `<origin>` is strictly `device`, `simulated`, or `replay`.
- Payload size limit (`MAX_MQTT_BYTES = 32768`), strict UTF-8 JSON rejecting `NaN`/`Infinity`.
- Origin and `node_id` binding from the topic prevents simulated messages from contaminating
  real `device` records.
- Physical actuation command topics are NEVER subscribed or executed.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import ssl
from typing import Callable

from backend.engines.quality import NODES, TYPES, InvalidEvent, validate_envelope_and_payload

MAX_MQTT_BYTES = 32768
DEFAULT_TOPIC_PREFIX = 'solarguard/v1'
ALLOWED_ORIGINS = ('device', 'simulated', 'replay')


def paho_mqtt_available() -> bool:
    """Return True if optional `paho-mqtt` is installed."""
    try:
        return importlib.util.find_spec('paho.mqtt.client') is not None
    except ModuleNotFoundError:
        return False


def mqtt_adapter_status() -> dict:
    """Return honest availability status and supported topic contract."""
    installed = paho_mqtt_available()
    version = None
    if installed:
        try:
            version = importlib.metadata.version('paho-mqtt')
        except Exception:
            version = 'installed'
    return {
        'enabled': False,
        'paho_mqtt_installed': installed,
        'paho_mqtt_version': version,
        'topic_pattern': f'{DEFAULT_TOPIC_PREFIX}/<origin>/<node_id>/<message_type>',
        'allowed_origins': list(ALLOWED_ORIGINS),
        'max_payload_bytes': MAX_MQTT_BYTES,
        'physical_actuation_topics_subscribed': False,
        'note': (
            'Optional adapter only. Default SolarGuard operation uses localhost HTTP REST. '
            'For LAN Mosquitto brokers, require TLS, allow_anonymous=false, and per-node ACLs.'
        ),
    }


def _reject_non_finite(token: str):
    raise InvalidEvent(f'NON_FINITE_NUMBER:{token}')


def parse_mqtt_topic(topic: str, prefix: str = DEFAULT_TOPIC_PREFIX) -> tuple[str, str, str]:
    """Parse `<prefix>/<origin>/<node_id>/<message_type>` strictly."""
    if not isinstance(topic, str) or not topic.startswith(prefix + '/'):
        raise InvalidEvent('MQTT topic outside configured prefix')
    rest = topic[len(prefix) + 1:]
    parts = rest.split('/')
    if len(parts) != 3:
        raise InvalidEvent('MQTT topic must match <prefix>/<origin>/<node_id>/<message_type>')
    origin, node_id, msg_type = parts
    if origin not in ALLOWED_ORIGINS:
        raise InvalidEvent('MQTT topic origin must be device, simulated, or replay')
    if node_id not in NODES:
        raise InvalidEvent('MQTT topic node_id is not recognized')
    if msg_type not in TYPES:
        raise InvalidEvent('MQTT topic message_type is not recognized')
    return origin, node_id, msg_type


def process_mqtt_message(
    topic: str,
    raw_payload: bytes | bytearray | str,
    store,
    *,
    prefix: str = DEFAULT_TOPIC_PREFIX,
    allow_origins: tuple[str, ...] = ('device', 'simulated', 'replay'),
) -> dict:
    """Validate and ingest one MQTT message using the shared canonical v0.1 contract."""
    origin, node_id, msg_type = parse_mqtt_topic(topic, prefix=prefix)
    if origin not in allow_origins:
        raise InvalidEvent(f'Origin {origin!r} not permitted on this MQTT listener')
    raw_bytes = raw_payload.encode('utf-8') if isinstance(raw_payload, str) else bytes(raw_payload)
    if not 1 <= len(raw_bytes) <= MAX_MQTT_BYTES:
        raise InvalidEvent('MQTT payload size out of bounds')
    try:
        payload = json.loads(raw_bytes.decode('utf-8'), parse_constant=_reject_non_finite)
    except InvalidEvent:
        raise
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        raise InvalidEvent('Invalid UTF-8 JSON payload')
    if not isinstance(payload, dict):
        raise InvalidEvent('MQTT JSON object required')

    # Enforce topic-to-envelope binding strictly before touching Store
    if payload.get('data_origin') != origin:
        raise InvalidEvent('MQTT topic origin mismatch with envelope data_origin')
    if payload.get('node_id') != node_id:
        raise InvalidEvent('MQTT topic node_id mismatch with envelope node_id')
    if payload.get('message_type') != msg_type:
        raise InvalidEvent('MQTT topic message_type mismatch with envelope message_type')

    validate_envelope_and_payload(payload)
    auth_context = {
        'node_id': node_id,
        'data_origin': origin,
        'cred_id': f'mqtt:{origin}:{node_id}',
    }
    return store.ingest(payload, auth_context=auth_context)


class MqttTelemetryBridge:
    """Optional TLS-capable `paho-mqtt` client forwarding validated envelopes to Store."""

    def __init__(
        self,
        store,
        *,
        host: str = '127.0.0.1',
        port: int = 8883,
        topic_prefix: str = DEFAULT_TOPIC_PREFIX,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = True,
        ca_certs: str | None = None,
        allow_origins: tuple[str, ...] = ('device',),
        on_error: Callable[[str, Exception], None] | None = None,
    ):
        if not paho_mqtt_available():
            raise RuntimeError('paho-mqtt is not installed; install paho-mqtt>=2.2.0 to enable MQTT')
        if not use_tls and host not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError('Plaintext MQTT prohibited for non-localhost brokers; enable TLS')
        self.store = store
        self.host = host
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip('/')
        self.allow_origins = allow_origins
        self.on_error = on_error
        self.stats = {'received': 0, 'accepted': 0, 'rejected': 0}

        import paho.mqtt.client as mqtt  # type: ignore
        self.client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        if username:
            self.client.username_pw_set(username, password)
        if use_tls:
            self.client.tls_set(ca_certs=ca_certs, tls_version=ssl.PROTOCOL_TLS_CLIENT)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, 'is_failure', False):
            return
        for orig in self.allow_origins:
            client.subscribe(f'{self.topic_prefix}/{orig}/+/+', qos=1)

    def _on_message(self, client, userdata, msg):
        self.stats['received'] += 1
        try:
            process_mqtt_message(
                msg.topic,
                msg.payload,
                self.store,
                prefix=self.topic_prefix,
                allow_origins=self.allow_origins,
            )
            self.stats['accepted'] += 1
        except Exception as exc:
            self.stats['rejected'] += 1
            if self.on_error:
                self.on_error(msg.topic, exc)

    def start(self):
        self.client.connect(self.host, self.port, keepalive=30)
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()
