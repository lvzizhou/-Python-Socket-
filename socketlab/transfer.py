"""Authenticated, streamed Socket file transfer with resume and integrity checks."""
import hashlib
import hmac
import json
import os
import re
import socket
import socketserver
import threading
import time
import uuid
from pathlib import Path
from .core import ExclusiveBind, send_frame, recv_frame

CHUNK = 65536
MAX_SIZE = 512 * 1024 * 1024

def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""): h.update(block)
    return h.hexdigest()

def safe_name(name):
    name = str(name).replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:120]
    if not name or name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1,10)], *[f"LPT{i}" for i in range(1,10)]}:
        name = "file-" + uuid.uuid4().hex[:8]
    return name

class Catalog:
    def __init__(self, root):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
    def path(self, ident):
        if not re.fullmatch(r"[a-f0-9]{32}", str(ident)): raise ValueError("文件 ID 无效")
        return self.root / (ident + ".bin")
    def list(self):
        with self.lock:
            result=[]
            for p in self.root.glob("*.json"):
                try:
                    m=json.loads(p.read_text(encoding="utf-8"))
                    if self.path(m["id"]).is_file(): result.append(m)
                except (ValueError, KeyError, OSError): pass
            return sorted(result,key=lambda x:x["created"],reverse=True)
    def get(self, ident):
        path=self.path(ident)
        with self.lock: meta=json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        if not path.is_file(): raise FileNotFoundError("文件不存在")
        return meta,path
    def publish(self, temp, name, sha):
        size=Path(temp).stat().st_size
        if size>MAX_SIZE: raise ValueError("文件超过 512 MiB")
        ident=uuid.uuid4().hex; target=self.path(ident)
        meta={"id":ident,"name":safe_name(name),"size":size,"sha256":sha,"created":time.time()}
        with self.lock:
            os.replace(temp,target)
            target.with_suffix(".json").write_text(json.dumps(meta,ensure_ascii=False),encoding="utf-8")
        return meta
    def import_file(self, path):
        source=Path(path); temp=self.root/(uuid.uuid4().hex+".part")
        try:
            with source.open("rb") as src,temp.open("wb") as dst:
                for block in iter(lambda:src.read(CHUNK),b""): dst.write(block)
            return self.publish(temp,source.name,digest(temp))
        finally: temp.unlink(missing_ok=True)

class TransferServer(ExclusiveBind,socketserver.ThreadingTCPServer):
    daemon_threads=True

class TransferHandler(socketserver.BaseRequestHandler):
    def handle(self):
        sock=self.request; sock.settimeout(20)
        try:
            q=json.loads(recv_frame(sock,16384))
            if not hmac.compare_digest(str(q.get("token", "")), self.server.token):
                self.reply({"error":"访问口令错误"}); return
            op=q.get("op")
            if op=="list": self.reply({"files":self.server.catalog.list()})
            elif op=="get":
                meta,path=self.server.catalog.get(q.get("id")); offset=int(q.get("offset",0))
                if not 0<=offset<=meta["size"]: raise ValueError("续传偏移无效")
                self.reply({"file":meta,"offset":offset})
                with path.open("rb") as f:
                    f.seek(offset)
                    for block in iter(lambda:f.read(CHUNK),b""): sock.sendall(block)
            elif op=="put":
                size=int(q["size"]); sha=str(q["sha256"])
                if not 0<=size<=MAX_SIZE or not re.fullmatch(r"[a-f0-9]{64}",sha): raise ValueError("文件大小或摘要无效")
                temp=self.server.catalog.root/(uuid.uuid4().hex+".part")
                self.reply({"ready":True})
                try:
                    left=size; h=hashlib.sha256()
                    with temp.open("wb") as f:
                        while left:
                            data=sock.recv(min(CHUNK,left))
                            if not data: raise ConnectionError("上传连接提前关闭")
                            f.write(data);h.update(data);left-=len(data)
                    if h.hexdigest()!=sha: raise ValueError("上传摘要校验失败，文件未发布")
                    meta=self.server.catalog.publish(temp,q.get("name","file"),sha)
                    self.reply({"file":meta,"verified":True})
                finally: temp.unlink(missing_ok=True)
            else: raise ValueError("不支持的操作")
        except (OSError,ValueError,KeyError,ConnectionError) as exc:
            try: self.reply({"error":str(exc)})
            except OSError: pass
    def reply(self,obj): send_frame(self.request,json.dumps(obj,ensure_ascii=False).encode())

class FileService:
    def __init__(self,catalog,bind="127.0.0.1",port=19100,token=""):
        if len(token)<8: raise ValueError("口令至少 8 个字符")
        self.server=TransferServer((bind,port),TransferHandler)
        self.server.catalog=catalog;self.server.token=token
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={"poll_interval":.05},daemon=True)
        self.thread.start()
    @property
    def address(self): return self.server.server_address
    def close(self): self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)

def rpc(host,port,token,request):
    with socket.create_connection((host,port),timeout=8) as sock:
        sock.settimeout(20);send_frame(sock,json.dumps(dict(request,token=token)).encode())
        response=json.loads(recv_frame(sock,1024*1024))
        if "error" in response: raise ValueError(response["error"])
        return response

def pull(host,port,token,ident,dest,progress=lambda *a:None,cancel=lambda:False,
         rate_mib=0, interrupt_after=0, namespace=None):
    """Resume a partial file only if its server identity and content digest match."""
    dest=Path(dest);dest.mkdir(parents=True,exist_ok=True)
    with socket.create_connection((host,port),timeout=8) as sock:
        sock.settimeout(20)
        # Resolve metadata first; never trust an unrelated partial file.
        meta=rpc(host,port,token,{"op":"list"})["files"]
        meta=next((m for m in meta if m["id"]==ident),None)
        if meta is None: raise ValueError("远端文件不存在")
        identity=f'{namespace or (str(host)+":"+str(port))}:{ident}:{meta["sha256"]}'
        key=hashlib.sha256(identity.encode()).hexdigest()
        part=dest/(key+".part");offset=part.stat().st_size if part.exists() else 0
        if offset>meta["size"]: part.unlink();offset=0
        send_frame(sock,json.dumps({"op":"get","id":ident,"offset":offset,"token":token}).encode())
        reply=json.loads(recv_frame(sock,16384))
        if "error" in reply: raise ValueError(reply["error"])
        if reply["file"]["sha256"]!=meta["sha256"]: raise ValueError("远端文件在传输前已变化")
        if interrupt_after == -1: interrupt_after=max(1,(meta["size"]-offset)//2)
        done=offset;started=time.perf_counter();progress(done,meta["size"],offset)
        with part.open("ab") as f:
            while done<meta["size"]:
                if cancel(): raise InterruptedError("已取消，部分文件保留，可重新下载续传")
                block=sock.recv(min(CHUNK,meta["size"]-done))
                if not block: raise ConnectionError("下载中断，可重新下载续传")
                f.write(block);done+=len(block);progress(done,meta["size"],offset)
                if interrupt_after and done-offset>=interrupt_after and done<meta["size"]:
                    raise ConnectionError("已按演示设置中断真实 Socket 接收；部分文件保留，点击续传可继续")
                if rate_mib:
                    wait=(done-offset)/(rate_mib*1024*1024)-(time.perf_counter()-started)
                    while wait>0:
                        if cancel(): raise InterruptedError("已取消，部分文件保留，可重新下载续传")
                        time.sleep(min(.03,wait));wait=(done-offset)/(rate_mib*1024*1024)-(time.perf_counter()-started)
        if digest(part)!=meta["sha256"]:
            part.unlink(missing_ok=True);raise ValueError("文件校验失败，已删除不可信的部分文件，请重试")
        target=dest/(ident[:8]+"-"+safe_name(meta["name"]))
        os.replace(part,target)
        return {"file":meta,"saved_as":target.name,"resumed_bytes":offset,"verified":True}

def push(host,port,token,meta,path,progress=lambda *a:None,cancel=lambda:False):
    with socket.create_connection((host,port),timeout=8) as sock:
        sock.settimeout(20);send_frame(sock,json.dumps({"op":"put","token":token,"name":meta["name"],"size":meta["size"],"sha256":meta["sha256"]}).encode())
        reply=json.loads(recv_frame(sock,16384))
        if "error" in reply: raise ValueError(reply["error"])
        done=0
        with Path(path).open("rb") as f:
            for block in iter(lambda:f.read(CHUNK),b""):
                if cancel(): raise InterruptedError("上传已取消，远端不发布不完整文件")
                sock.sendall(block);done+=len(block);progress(done,meta["size"],0)
        reply=json.loads(recv_frame(sock,16384))
        if "error" in reply: raise ValueError(reply["error"])
        return reply
