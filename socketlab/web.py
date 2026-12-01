"""Local dashboard API. The control interface never binds to the LAN."""
import json
import threading
import uuid
from http.server import SimpleHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,unquote
from .transfer import MAX_SIZE,digest

ROOT=Path(__file__).resolve().parents[1]

from .manager import Manager


def _last_history(path):
    from collections import deque
    with path.open(encoding="utf-8") as f:
        return deque(f,maxlen=100)


def handler_for(manager):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self,*a,**kw):super().__init__(*a,directory=str(ROOT/"docs"),**kw)
        def log_message(self, fmt, *args):
            if self.path != "/api/status": super().log_message(fmt,*args)
        def json(self,status,obj):
            data=json.dumps(obj,ensure_ascii=False).encode()
            self.send_response(status);self.send_header("Content-Type","application/json; charset=utf-8")
            self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
        def guard(self):
            allowed={f"127.0.0.1:{self.server.server_port}",f"localhost:{self.server.server_port}"}
            if self.headers.get("Host") not in allowed: return False
            origin=self.headers.get("Origin")
            return origin is None or origin in {"http://"+v for v in allowed}
        def do_GET(self):
            if not self.guard():self.json(403,{"error":"仅允许本机控制台请求"});return
            path=urlsplit(self.path).path
            if path=="/api/status":self.json(200,manager.snapshot());return
            if path=="/api/history":
                rows=[]
                if manager.history.exists():
                    for line in _last_history(manager.history):
                        try:rows.append(json.loads(line))
                        except ValueError:pass
                self.json(200,{"history":rows});return
            if path.startswith("/api/download/"):
                name=unquote(path[len("/api/download/"):])
                if Path(name).name!=name or name in (".","..") or name.endswith(".part"):
                    self.json(400,{"error":"文件名无效"});return
                target=manager.downloads/name
                if not target.is_file(): self.json(404,{"error":"文件不存在"});return
                self.send_response(200);self.send_header("Content-Type","application/octet-stream")
                from urllib.parse import quote
                self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(name))
                self.send_header("Content-Length",str(target.stat().st_size));self.end_headers()
                with target.open("rb") as f:
                    for block in iter(lambda:f.read(65536),b""): self.wfile.write(block)
                return
            super().do_GET()
        def do_POST(self):
            if not self.guard():self.json(403,{"error":"仅允许本机控制台请求"});return
            try:
                size=int(self.headers.get("Content-Length","0"))
                if self.path.startswith("/api/import/"):
                    if not 0<=size<=MAX_SIZE:raise ValueError("文件不得超过 512 MiB")
                    name=unquote(self.path[len("/api/import/"):]);temp=manager.catalog.root/(uuid.uuid4().hex+".part")
                    try:
                        left=size
                        with temp.open("wb") as f:
                            while left:
                                block=self.rfile.read(min(65536,left))
                                if not block:raise ValueError("浏览器上传中断")
                                f.write(block);left-=len(block)
                        meta=manager.catalog.publish(temp,name,digest(temp));self.json(200,{"file":meta})
                    finally:temp.unlink(missing_ok=True)
                    return
                if not 1<=size<=16384:raise ValueError("请求长度无效")
                args=json.loads(self.rfile.read(size))
                if not isinstance(args,dict):raise ValueError("参数必须是对象")
                if self.path=="/api/demo":
                    existing=next((m for m in manager.catalog.list() if m["name"]=="SocketLab-8MiB-demo.bin"),None)
                    if existing: self.json(200,{"file":existing});return
                    temp=manager.catalog.root/(uuid.uuid4().hex+".part")
                    try:
                        with temp.open("wb") as f:
                            block=bytes(range(256))*256
                            for _ in range(128): f.write(block)
                        meta=manager.catalog.publish(temp,"SocketLab-8MiB-demo.bin",digest(temp))
                        self.json(200,{"file":meta})
                    finally:temp.unlink(missing_ok=True)
                elif self.path=="/api/jobs":
                    self.json(202,manager.launch(args.get("kind"),args))
                elif self.path=="/api/cancel":
                    self.json(200,manager.cancel(args.get("id")))
                elif self.path=="/api/service":
                    self.json(200,{"service":manager.service_action(args.get("action"))})
                elif self.path=="/api/diagnose":
                    self.json(200,{"diagnosis":manager.diagnose(args.get("id"))})
                else:self.json(404,{"error":"接口不存在"})
            except (ValueError,KeyError,TypeError,OSError) as exc:self.json(400,{"error":str(exc),"code":getattr(exc,"code","INVALID_REQUEST")})
    return Handler

def serve(port,data,open_browser=True):
    manager=Manager(data)
    try: server=ThreadingHTTPServer(("127.0.0.1",port),handler_for(manager))
    except Exception: manager.close();raise
    print(f"SocketLab V3 控制台：http://127.0.0.1:{port}")
    print("客户端与文件服务已自动启动。请在网页导入文件并开始传输，Ctrl+C 退出。")
    if open_browser:
        import webbrowser
        threading.Timer(.5,lambda:webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close();manager.close()
