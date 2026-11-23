"""Local dashboard API. The control interface never binds to the LAN."""
import json
import secrets
import threading
import time
import uuid
from http.server import SimpleHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,unquote
from .core import Lab,SCENARIOS
from .transfer import Catalog,FileService,MAX_SIZE,digest,pull

ROOT=Path(__file__).resolve().parents[1]

class Manager:
    def __init__(self,root,file_port=0):
        self.root=Path(root);self.catalog=Catalog(self.root/"shared")
        self.downloads=self.root/"downloads";self.downloads.mkdir(parents=True,exist_ok=True)
        self.jobs={};self.lock=threading.RLock();self.lab=Lab();self.threads=[];self.closing=False
        self.token=secrets.token_hex(24)
        self.service=FileService(self.catalog,port=file_port,token=self.token)
        self.history=self.root/"history.jsonl"
    def snapshot(self):
        with self.lock:
            return {"service":{"running":bool(self.service),"address":list(self.service.address) if self.service else None},"files":self.catalog.list(),"jobs":[dict(v) for v in self.jobs.values()],"scenarios":SCENARIOS,
                    "received":[{"name":p.name,"size":p.stat().st_size} for p in self.downloads.iterdir() if p.is_file() and not p.name.endswith(".part")]}
    def launch(self,kind,args):
        ident=uuid.uuid4().hex[:12]
        job={"id":ident,"kind":kind,"state":"queued","created":time.time(),"done":0,"total":0,"percent":0,"mbps":0,"cancel":False}
        with self.lock:
            if self.closing: raise ValueError("平台正在退出")
            if kind=="pull":
                meta,_=self.catalog.get(args["file_id"])
                job.update(file_id=meta["id"],name=meta["name"],total=meta["size"],rate_mib=float(args.get("rate_mib",0)),profile=args.get("profile","normal"))
                if job["rate_mib"] not in (0,1,4,16): raise ValueError("限速设置无效")
                if job["profile"] not in ("normal","interrupt"): raise ValueError("传输模式无效")
                if any(j.get("file_id")==meta["id"] and j["state"] in ("queued","running") for j in self.jobs.values()): raise ValueError("这个文件正在传输，请等待完成或先取消")
            elif kind!="experiment": raise ValueError("任务类型无效")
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
                    host,port=self.service.address
                    cutoff=-1 if job["profile"]=="interrupt" else 0
                    result=pull(host,port,self.token,args["file_id"],self.downloads,progress,
                                lambda:job["cancel"],rate_mib=job["rate_mib"],interrupt_after=cutoff,namespace="local-workspace")
                with self.lock: job.update(state="done",percent=100,result=result,elapsed=round(time.perf_counter()-start,3))
            except Exception as exc:
                with self.lock: job.update(state="cancelled" if isinstance(exc,InterruptedError) else "error",error=str(exc),elapsed=round(time.perf_counter()-start,3))
            finally:
                with self.lock:
                    try:
                        with self.history.open("a",encoding="utf-8") as f: f.write(json.dumps(job,ensure_ascii=False)+"\n")
                    except OSError: pass
        thread=threading.Thread(target=worker,daemon=True)
        self.threads.append(thread);thread.start()
        return {"job_id":ident}
    def close(self):
        with self.lock:
            self.closing=True
            for job in self.jobs.values(): job["cancel"]=True
        for thread in self.threads: thread.join(timeout=25)
        if self.service: self.service.close()
        self.lab.stop()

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
                    kind=args.get("kind")
                    if kind not in ("pull","experiment"):raise ValueError("任务类型无效")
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
    manager=Manager(data)
    try: server=ThreadingHTTPServer(("127.0.0.1",port),handler_for(manager))
    except Exception: manager.close();raise
    print(f"SocketLab V2 控制台：http://127.0.0.1:{port}")
    print("本机客户端与文件服务已自动启动；无需 IP、口令或第二台电脑。Ctrl+C 退出。")
    if open_browser:
        import webbrowser
        threading.Timer(.5,lambda:webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close();manager.close()
