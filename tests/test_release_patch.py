"""v0.3 Release Patch tests: decoder 422/503/201, persisted real-device bytes, session+scene leakage."""
import base64
import hashlib
import io
import json
import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ai.datasets import group_split_items, validate_manifest
from ai.quality import DecoderUnavailableError, decode_image_safely
from backend.core import Store
from backend.server import create_server
from simulator.run import envelope

try:
    from PIL import Image as PILImage
    HAS_PILLOW = True
except ImportError:
    PILImage = None
    HAS_PILLOW = False


def _truncated_png(w=64, h=64):
    return b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + struct.pack('>II', w, h) + b'\x08\x02\x00\x00\x00'


class ReleasePatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    def test_real_device_evidence_requires_persisted_bytes_even_without_evidence_dir(self):
        store = Store(Path(self.temp.name) / 'noev.sqlite3', evidence_dir=None)
        try:
            for i in range(1, 4):
                e = envelope('panel.telemetry', i, 'SG-P02', 'SG-PANEL')
                e.update(data_origin='device', voltage_v=5.0, current_a=1.0, power_w=5.0, expected_power_w=10.0, reference_light_value=0.8)
                store.ingest(e)
            ev = store.record_evidence(
                'SG-P02', {'storage_key': 'ghost.png', 'sha256': 'a' * 64, 'mime_type': 'image/png', 'size_bytes': 10},
                event_id='EV-G', roi_id='SG-P02-ROI', quality='valid', vision_class='visible_soiling',
                data_origin='device', config_rev='CFG-1',
            )
            store.review_evidence(ev['evidence_id'], 'visible_soiling', 'valid', reviewer='tech')
            res = store.run_fusion('SG-P02', origin='device', event_id='EV-G', evidence_id=ev['evidence_id'], expected_config_rev='CFG-1')
            self.assertFalse(res['decision']['vision_trusted'])
            self.assertEqual(res['decision']['reason_codes'], ['EVIDENCE_FILE_MISSING'])
        finally:
            store.connection.close()

    def test_dataset_leakage_across_sessions_and_scenes_separately(self):
        # Different session IDs sharing the SAME physical scene across train/test MUST fail!
        items = [
            {'session_id': 'S1', 'scene_id': 'ROOF-A', 'label': 'visible_soiling', 'sha256': '1' * 64, 'split': 'train'},
            {'session_id': 'S2', 'scene_id': 'ROOF-A', 'label': 'visible_soiling', 'sha256': '2' * 64, 'split': 'test'},
        ]
        res = validate_manifest({'dataset_version': 'v1', 'items': items})
        self.assertFalse(res['valid'])
        self.assertTrue(any(l['kind'] == 'scene_id' and l['group'] == 'ROOF-A' for l in res['split_leakage']))

        # Same session ID across two different scenes split apart MUST fail!
        items2 = [
            {'session_id': 'S9', 'scene_id': 'A', 'label': 'apparently_clean', 'sha256': '3' * 64, 'split': 'train'},
            {'session_id': 'S9', 'scene_id': 'B', 'label': 'apparently_clean', 'sha256': '4' * 64, 'split': 'val'},
        ]
        res2 = validate_manifest({'dataset_version': 'v1', 'items': items2})
        self.assertFalse(res2['valid'])
        self.assertTrue(any(l['kind'] == 'session_id' and l['group'] == 'S9' for l in res2['split_leakage']))

        # Connected-component splitter keeps (S1, ROOF-A) and (S2, ROOF-A) in the SAME split
        grouped = group_split_items([
            {'session_id': 'S1', 'scene_id': 'ROOF-A', 'label': 'visible_soiling', 'sha256': 'a' * 64},
            {'session_id': 'S2', 'scene_id': 'ROOF-A', 'label': 'visible_soiling', 'sha256': 'b' * 64},
            {'session_id': 'S3', 'scene_id': 'ROOF-B', 'label': 'apparently_clean', 'sha256': 'c' * 64},
            {'session_id': 'S4', 'scene_id': 'ROOF-C', 'label': 'shading', 'sha256': 'd' * 64},
        ], seed=42)
        s1_split = next(x['split'] for x in grouped if x['session_id'] == 'S1')
        s2_split = next(x['split'] for x in grouped if x['session_id'] == 'S2')
        self.assertEqual(s1_split, s2_split)
        self.assertEqual(set(x['split'] for x in grouped), {'train', 'val', 'test'})

    def test_missing_decoder_always_raises_503_semantics(self):
        with mock.patch.dict('sys.modules', {'PIL': None, 'cv2': None, 'numpy': None}):
            with self.assertRaises(DecoderUnavailableError):
                decode_image_safely(_truncated_png(64, 64))

    @unittest.skipUnless(HAS_PILLOW, 'Pillow not installed in pure-stdlib environment')
    def test_with_pillow_valid_upload_retrieve_and_corrupt_422(self):
        buf = io.BytesIO()
        PILImage.new('RGB', (48, 32), color=(40, 100, 180)).save(buf, format='PNG')
        valid_png = buf.getvalue()
        valid_sha = hashlib.sha256(valid_png).hexdigest()

        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        ev_dir = Path(self.temp.name) / 'ev_pil'
        op_tok, sim_tok = 'patch-op-tok', 'patch-sim-tok'
        srv = create_server(host='127.0.0.1', port=port, db_path=Path(self.temp.name) / 'pil.sqlite3',
                            operator_token=op_tok, device_token=sim_tok, evidence_dir=ev_dir)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(path, data=None):
                headers = {'Authorization': 'Bearer ' + op_tok}
                body = json.dumps(data).encode('utf-8') if data is not None else None
                if body is not None:
                    headers['Content-Type'] = 'application/json'
                r = Request(f'http://127.0.0.1:{port}{path}', data=body, headers=headers)
                try:
                    with urlopen(r, timeout=5) as resp:
                        return resp.status, resp.read()
                except HTTPError as err:
                    return err.code, err.read()

            # Valid PNG uploads (201) and retrieves identically (200)
            code, raw = req('/api/v1/evidence/upload', {
                'panel_id': 'SG-P01', 'filename': 'ok.png', 'data_base64': base64.b64encode(valid_png).decode('ascii'),
            })
            self.assertEqual(code, 201)
            meta = json.loads(raw)
            self.assertEqual((meta['width'], meta['height']), (48, 32))
            self.assertEqual(meta['sha256'], valid_sha)

            code, retrieved = req(f"/api/v1/evidence/{meta['evidence_id']}/image")
            self.assertEqual(code, 200)
            self.assertEqual(retrieved, valid_png)

            # Corrupt/truncated PNG returns 422 (NOT 500 or 503!)
            code, _ = req('/api/v1/evidence/upload', {
                'panel_id': 'SG-P01', 'filename': 'bad.png', 'data_base64': base64.b64encode(_truncated_png(64, 64)).decode('ascii'),
            })
            self.assertEqual(code, 422)
        finally:
            srv.shutdown()
            srv.server_close()
            srv.store.connection.close()


if __name__ == '__main__':
    unittest.main()
