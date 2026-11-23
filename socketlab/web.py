"""Local dashboard API. The control interface never binds to the LAN."""
import json
import mimetypes
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,unquote
from .core import Lab,SCENARIOS
from .transfer import Catalog,FileService,MAX_SIZE,digest,pull,push,rpc,safe_name

ROOT=Path(__file__).resolve().parents[1]

class Manager:
    def __init__(self,root):
        self.root=Path(root);self.catalog=Catalog(self.root/"shared")
        self.downloads=self.root/"downloads";self.downloads.mkdir(parents=True,exist_ok=True)
        self.service=None;self.jobs={};self.lock=threading.RLock();self.lab=Lab()
        self.history=self.root/"history.jsonl"
    def snapshot(self):
        with self.lock:
            return {"service":{"running":bool(self.service),"address":list(self.service.address) if self.service else None},"files":self.catalog.list(),"jobs":[dict(v) for v in self.jobs.values()],"scenarios":SCENARIOS}
    def launch(self,kind,args):
        ident=uuid.uuid4().hex[:12]
        job={"id":ident,"kind":kind,"state":"queued","created":time.time(),"done":0,"total":0,"percent":0,"mbps":0,"cancel":False}
        with self.lock:
            if sum(j["state"] in ("queued","running") for j in self.jobs.values())>=4: raise ValueError("最多同时运行 4 个任务")
            self.jobs[ident]=job
        def worker():
            start=time.perf_counter()
            def progress(done,total,offset):
                with self.lock: job.update(done=done,total=total,percent=round(done*100/total,1) if total else 100,resumed_bytes=offset,mbps=round((done-offset)*8/max(time.perf_counter()-start,.001)/1e6,2))
            try:
                with self.lock: job["state"]="running"
                if kind=="experiment":
                    if not self.lab.lock.acquire(blocking=False): raise ValueError("已有故障实验在运行")
                    try: result=self.lab.run(args.get("scenario","baseline"),int(args.get("clients",3)))
                    finally: self.lab.lock.release()
                else:
                    host=str(args.get("host","127.0.0.1")).strip();port=int(args.get("port",19100));token=str(args.get("token",""))
                    if not host or not 1<=port<=65535: raise ValueError("远端地址或端口无效")
                    if kind=="pull": result=pull(host,port,token,args["file_id"],self.downloads,progress,lambda:job["cancel"])
                    elif kind=="push":
                        meta,path=self.catalog.get(args["file_id"])
                        result=push(host,port,token,meta,path,progress,lambda:job["cancel"])
                    else: raise ValueError("任务类型无效")
                with self.lock: job.update(state="done",percent=100,result=result,elapsed=round(time.perf_counter()-start,3))
            except Exception as exc:
                with self.lock: job.update(state="cancelled" if isinstance(exc,InterruptedError) else "error",error=str(exc),elapsed=round(time.perf_counter()-start,3))
            finally:
                with self.lock:
                    try:
                        with self.history.open("a",encoding="utf-8") as f: f.write(json.dumps(job,ensure_ascii=False)+"\n")
                    except OSError: pass
        threading.Thread(target=worker,daemon=True).start()
        return {"job_id":ident}
    def close(self):
        if self.service: self.service.close()
        self.lab.stop()

def handler_for(manager):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self,*a,**kw):super().__init__(*a,directory=str(ROOT/"docs"),**kw)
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
                    for line in manager.history.read_text(encoding="utf-8").splitlines()[-100:]:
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
                if self.path=="/api/service":
                    with manager.lock:
                        if args.get("action")=="stop":
                            if manager.service:manager.service.close();manager.service=None
                        else:
                            if manager.service:raise ValueError("请先停止当前文件服务")
                            bind=args.get("bind","127.0.0.1")
                            if bind not in ("127.0.0.1","0.0.0.0"):raise ValueError("绑定地址无效")
                            manager.service=FileService(manager.catalog,bind,int(args.get("port",19100)),str(args.get("token","")))
                    self.json(200,{"ok":True})
                elif self.path=="/api/remote":
                    self.json(200,rpc(str(args.get("host","127.0.0.1")),int(args.get("port",19100)),str(args.get("token","")),{"op":"list"}))
                elif self.path=="/api/jobs":
                    kind=args.get("kind")
                    if kind not in ("pull","push","experiment"):raise ValueError("任务类型无效")
                    if kind=="experiment" and not 1<=int(args.get("clients",3))<=10:raise ValueError("并发数应为 1–10")
                    self.json(202,manager.launch(kind,args))
                elif self.path=="/api/cancel":
                    with manager.lock:
                        job=manager.jobs.get(args.get("id"))
                        if not job:raise ValueError("任务不存在")
                        if job["kind"]=="experiment":raise ValueError("实验任务会自行结束")
                        job["cancel"]=True
                    self.json(200,{"ok":True})
                else:self.json(404,{"error":"接口不存在"})
            except (ValueError,KeyError,TypeError,OSError) as exc:self.json(400,{"error":str(exc)})
    return Handler

def serve(port,data,open_browser=True):
    manager=Manager(data);server=ThreadingHTTPServer(("127.0.0.1",port),handler_for(manager))
    print(f"SocketLab V2 控制台：http://127.0.0.1:{port}")
    print("文件服务需在网页中启动；Ctrl+C 退出。")
    if open_browser:
        import webbrowser
        threading.Timer(.5,lambda:webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close();manager.close()
