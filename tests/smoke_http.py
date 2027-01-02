"""Run real localhost REST smoke scenarios in an isolated temporary database.

Uses clean process-group signal shutdown (CTRL_BREAK_EVENT on Windows, SIGTERM on POSIX)
so SQLite connections close properly before TemporaryDirectory cleanup (zero WinError 32).
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    with tempfile.TemporaryDirectory() as temp:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        operator, device = 'operator-test-only', 'device-test-only'
        env = dict(os.environ, SOLARGUARD_PORT=str(port), SOLARGUARD_DB=temp + '/test.sqlite3',
                   SOLARGUARD_BIND='127.0.0.1', SOLARGUARD_TOKEN=operator, SOLARGUARD_DEVICE_TOKEN=device)
        popen_kwargs = {'env': env}
        if os.name == 'nt':
            popen_kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen([sys.executable, '-m', 'backend.server'], **popen_kwargs)

        def api(path, token=None, data=None):
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            if data is not None:
                headers['Content-Type'] = 'application/json'
            req = Request(f'http://127.0.0.1:{port}' + path, headers=headers,
                          data=json.dumps(data).encode() if data is not None else None)
            try:
                with urlopen(req, timeout=3) as response:
                    return response.status, response.read()
            except HTTPError as error:
                return error.code, error.read()

        try:
            for _ in range(50):
                try:
                    if api('/api/v1/health')[0] == 200:
                        break
                except OSError:
                    time.sleep(.1)
            assert api('/api/v1/status')[0] == 401
            assert api('/api/v1/sim/jobs', operator)[0] == 401
            assert api('/api/v1/status', device)[0] == 401
            for name, expected in [('recovery', 'verified'), ('glare', 'blocked'),
                                   ('low-battery', 'blocked'), ('obstacle', 'escalated'),
                                   ('no-recovery', 'escalated'), ('wrong-roi', 'blocked')]:
                result = subprocess.run([sys.executable, '-m', 'simulator.closed_loop',
                                         '--scenario', name, '--interval', '0'],
                                        env=env, capture_output=True, text=True, check=True)
                print(result.stdout.strip())
                assert f'-> {expected} ' in result.stdout
            # Default /api/v1/status is strictly real-device (never overwritten by simulation)
            def_code, def_body = api('/api/v1/status', operator)
            assert def_code == 200 and not any(json.loads(def_body)['panels'].values())
            code, body = api('/api/v1/status?origin=simulated', operator)
            status = json.loads(body)
            assert code == 200 and all(status['panels'].values()) and len(status['simulation']['jobs']) == 3
            assert status['robot']['received_at'] and status['dock']['received_at']
            assert api('/api/v1/command', operator, {})[0] == 403
            assert api('/api/v1/export.csv', operator)[0] == 200
            assert api('/api/v1/history', operator)[0] == 200
            print('HTTP smoke passed: six scenarios, status, history, CSV, role separation, command denial.')
        finally:
            if proc.poll() is None:
                if os.name == 'nt':
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == '__main__':
    main()
