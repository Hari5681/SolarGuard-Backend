"""SolarGuard localhost-only REST gateway. Never expose this prototype to LAN/WAN."""
import csv
import hmac
import io
import json
import os
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from backend.core import Store,InvalidEvent
ROOT=Path(__file__).resolve().parents[1]
store=Store(Path(os.environ.get('SOLARGUARD_DB',str(ROOT/'solarguard.sqlite3'))))
TOKEN=os.getenv('SOLARGUARD_TOKEN','')
DEVICE_TOKEN=os.getenv('SOLARGUARD_DEVICE_TOKEN','')
class Handler(BaseHTTPRequestHandler):
    def send(self,status,data,mime='application/json'):
        body=json.dumps(data,allow_nan=False).encode() if mime=='application/json' else data
        self.send_response(status)
        for k,v in {'Content-Type':mime+'; charset=utf-8','Content-Length':str(len(body)),'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'"}.items():self.send_header(k,v)
        self.end_headers();self.wfile.write(body)
    def identity(self,device=False):
        expected=DEVICE_TOKEN if device else TOKEN
        if not expected or not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+expected):
            self.send(401,{'error':'Authentication required'});return False
        return True
    def receive(self):
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 1<=n<=32768:raise InvalidEvent('Invalid payload size')
            return json.loads(self.rfile.read(n))
        except (ValueError,json.JSONDecodeError):raise InvalidEvent('Invalid JSON')
    def do_GET(self):
        path=urlparse(self.path).path
        if path in ('/','/index.html','/app.js','/styles.css','/manifest.webmanifest','/sw.js'):
            file=ROOT/'frontend'/('index.html' if path=='/' else path.lstrip('/'))
            mime={'.html':'text/html','.js':'application/javascript','.css':'text/css','.webmanifest':'application/manifest+json'}.get(file.suffix,'text/plain')
            return self.send(200,file.read_bytes(),mime) if file.is_file() else self.send(404,{'error':'Not found'})
        if path=='/api/v1/sim/jobs':
            if not self.identity(device=True):return
            return self.send(200,store.simulation())
        if not self.identity():return
        if path=='/api/v1/status':return self.send(200,store.overview())
        if path=='/api/v1/history':
            q=parse_qs(urlparse(self.path).query)
            try:limit=min(2000,max(1,int(q.get('limit',['200'])[0])))
            except ValueError:return self.send(400,{'error':'Invalid limit'})
            return self.send(200,{'events':store.recent(q.get('type',[None])[0],limit)})
        if path=='/api/v1/export.csv':
            s=io.StringIO();w=csv.writer(s);w.writerow(['received_at','node_id','message_type','panel_id','data_origin','payload_json'])
            for e in reversed(store.recent(limit=2000)):w.writerow([e[k] for k in ('received_at','node_id','message_type','panel_id','origin','payload')])
            return self.send(200,s.getvalue().encode('utf-8-sig'),'text/csv')
        return self.send(404,{'error':'Not found'})
    def do_POST(self):
        path=urlparse(self.path).path
        if not self.identity(device=path=='/api/v1/ingest'):return
        try:
            e=self.receive()
            if path=='/api/v1/ingest':return self.send(200,store.ingest(e))
            if path=='/api/v1/maintenance':return self.send(201,{'id':store.report_issue(e.get('panel_id'),e.get('description'),e.get('fault_id'))})
            if path=='/api/v1/fault/state':
                store.change_fault(e.get('fault_id'),e.get('state'));return self.send(200,{'updated':True})
            if path=='/api/v1/command':return self.send(403,{'accepted':False,'reason':'HARDWARE_ACTUATION_DISABLED'})
            return self.send(404,{'error':'Not found'})
        except (InvalidEvent,KeyError,TypeError) as exc:return self.send(422,{'error':str(exc)})
    def log_message(self,*args):pass
def main():
    host=os.getenv('SOLARGUARD_BIND','127.0.0.1')
    if host not in ('localhost','127.0.0.1','::1'):raise SystemExit('Nonlocal network bind prohibited')
    if not TOKEN or not DEVICE_TOKEN or TOKEN==DEVICE_TOKEN:raise SystemExit('Set distinct SOLARGUARD_TOKEN and SOLARGUARD_DEVICE_TOKEN')
    port=int(os.getenv('SOLARGUARD_PORT','8765'))
    print(f'Local SolarGuard dashboard: http://{host}:{port}',flush=True)
    ThreadingHTTPServer((host,port),Handler).serve_forever()
if __name__=='__main__':main()
