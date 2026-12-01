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

class TransferError(ValueError):
    """An application/transport failure with a stable code and retry policy."""

    def __init__(self, message, code="PROTOCOL_ERROR", retryable=False, stage="request"):
        super().__init__(message)
        self.code = code
        self.retryable = bool(retryable)
        self.stage = stage
        self.metrics = {}


class TransferCancelled(InterruptedError):
    code = "CANCELLED"
    retryable = False
    stage = "receive"


def partial_info(dest, ident, sha, namespace="local-workspace"):
    """Return {bytes, path}; use the same stable key as pull's partial file."""
    key = hashlib.sha256(f"{namespace}:{ident}:{sha}".encode()).hexdigest()
    path = Path(dest) / (key + ".part")
    return {"bytes": path.stat().st_size if path.exists() else 0, "path": str(path)}


def _request(request, request_id=None):
    message = dict(request)
    message.setdefault("version", 1)
    message.setdefault("request_id", request_id or uuid.uuid4().hex)
    return message


def _response(sock, request_id, limit=16384):
    try:
        reply = json.loads(recv_frame(sock, limit))
        if not isinstance(reply, dict):
            raise ValueError("响应必须是 JSON 对象")
        if reply.get("version") != 1 or reply.get("request_id") != request_id:
            raise ValueError("响应协议版本或请求编号不匹配")
        if "error" in reply:
            raise TransferError(reply["error"], reply.get("code", "PROTOCOL_ERROR"),
                                reply.get("retryable", False), reply.get("stage", "request"))
        return reply
    except TransferError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise TransferError(str(exc), "PROTOCOL_ERROR", False, "request") from exc


def _network_error(exc, stage):
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return TransferError("Socket 等待超时，保留断点后可重试", "TIMEOUT", True, stage)
    return TransferError("无法连接文件服务" if stage == "connect" else "Socket 通信中断，已接收部分保留",
                         "CONNECT_FAILED" if stage == "connect" else "CONNECTION_CLOSED", True, stage)


class TransferServer(ExclusiveBind, socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self.active_lock = threading.Lock()
        self.active_sockets = set()
        self.closing = False
        super().__init__(*args, **kwargs)

    def close_connections(self):
        with self.active_lock:
            self.closing = True
            sockets = list(self.active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class TransferHandler(socketserver.BaseRequestHandler):
    def setup(self):
        self.request_id = ""
        self.body_started = False
        with self.server.active_lock:
            self.server.active_sockets.add(self.request)
            closing = self.server.closing
        if closing:
            try:
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def finish(self):
        with self.server.active_lock:
            self.server.active_sockets.discard(self.request)

    def handle(self):
        sock = self.request
        try:
            sock.settimeout(20)
            q = json.loads(recv_frame(sock, 16384))
            if not isinstance(q, dict):
                raise TransferError("请求必须是 JSON 对象", stage="request")
            if isinstance(q.get("request_id"), str):
                self.request_id = q["request_id"][:128]
            if type(q.get("version")) is not int or q["version"] != 1:
                raise TransferError("不支持的协议版本", "VERSION_UNSUPPORTED", stage="request")
            if not self.request_id or len(q["request_id"]) > 128:
                raise TransferError("request_id 必须为 1～128 字符的字符串", stage="request")
            if not hmac.compare_digest(str(q.get("token", "")), self.server.token):
                raise TransferError("访问口令错误", "AUTH_FAILED", stage="metadata")
            op = q.get("op")
            if op == "list":
                self.reply({"files": self.server.catalog.list()})
            elif op == "get":
                try:
                    meta, path = self.server.catalog.get(q.get("id"))
                except FileNotFoundError as exc:
                    raise TransferError("远端文件不存在", "FILE_NOT_FOUND", stage="metadata") from exc
                offset = q.get("offset", 0)
                if type(offset) is not int or not 0 <= offset <= meta["size"]:
                    raise TransferError("续传偏移无效", "INVALID_OFFSET", stage="request")
                fault = q.get("fault")
                if fault not in (None, "corrupt"):
                    raise TransferError("未知的传输测试方式", stage="request")
                if fault == "corrupt" and offset == meta["size"]:
                    raise TransferError("没有剩余字节，无法演示内容变化", "FAULT_NOT_APPLICABLE", stage="request")
                self.reply({"file": meta, "offset": offset})
                self.body_started = True
                changed = False
                with path.open("rb") as f:
                    f.seek(offset)
                    for block in iter(lambda: f.read(CHUNK), b""):
                        if fault == "corrupt" and not changed:
                            block = bytes([block[0] ^ 1]) + block[1:]
                            changed = True
                        sock.sendall(block)
            elif op == "put":
                size = int(q["size"])
                sha = str(q["sha256"])
                if not 0 <= size <= MAX_SIZE or not re.fullmatch(r"[a-f0-9]{64}", sha):
                    raise TransferError("文件大小或摘要无效", stage="metadata")
                temp = self.server.catalog.root / (uuid.uuid4().hex + ".part")
                self.reply({"ready": True})
                try:
                    left = size
                    h = hashlib.sha256()
                    with temp.open("wb") as f:
                        while left:
                            data = sock.recv(min(CHUNK, left))
                            if not data:
                                raise TransferError("上传连接提前关闭", "CONNECTION_CLOSED", True, "receive")
                            f.write(data)
                            h.update(data)
                            left -= len(data)
                    if h.hexdigest() != sha:
                        raise TransferError("上传摘要校验失败，文件未发布", "INTEGRITY_FAILED", stage="verify")
                    meta = self.server.catalog.publish(temp, q.get("name", "file"), sha)
                    self.reply({"file": meta, "verified": True})
                finally:
                    temp.unlink(missing_ok=True)
            else:
                raise TransferError("不支持的操作", "UNKNOWN_OPERATION", stage="request")
        except (OSError, ValueError, KeyError, TypeError, ConnectionError) as exc:
            # Once raw file bytes start, never append a JSON error to that body.
            if self.body_started:
                return
            error = exc if isinstance(exc, TransferError) else TransferError(str(exc), stage="request")
            try:
                self.reply({"error": str(error), "code": error.code,
                            "retryable": error.retryable, "stage": error.stage})
            except OSError:
                pass

    def reply(self, obj):
        send_frame(self.request, json.dumps(dict(obj, version=1, request_id=self.request_id), ensure_ascii=False).encode())


class FileService:
    def __init__(self, catalog, bind="127.0.0.1", port=19100, token=""):
        if len(token) < 8:
            raise ValueError("口令至少 8 个字符")
        self.server = TransferServer((bind, port), TransferHandler)
        self.server.catalog = catalog
        self.server.token = token
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .05}, daemon=True)
        self.closed = False
        self.thread.start()

    @property
    def address(self):
        return self.server.server_address

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.server.shutdown()
        self.server.close_connections()
        self.server.server_close()
        self.thread.join(timeout=2)


def rpc(host, port, token, request):
    message = _request(dict(request, token=token))
    stage = "connect"
    try:
        with socket.create_connection((host, port), timeout=8) as sock:
            sock.settimeout(20)
            stage = "metadata"
            send_frame(sock, json.dumps(message).encode())
            return _response(sock, message["request_id"], 1024 * 1024)
    except TransferError:
        raise
    except OSError as exc:
        raise _network_error(exc, stage) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise TransferError(str(exc), "PROTOCOL_ERROR", stage=stage) from exc


def pull(host, port, token, ident, dest, progress=lambda *a: None, cancel=lambda: False,
         rate_mib=0, interrupt_after=0, namespace=None, on_event=lambda event: None,
         request_id=None, fault=None):
    """Receive a file; retry policy belongs to the task manager, not this call.

    on_event receives stage events and metrics snapshots; metrics use a monotonic
    clock and describe application operations (not TCP packet RTT). No tokens are
    included. first_byte_ms starts immediately before get is sent and ends when
    the first body byte is received. receive_ms includes application rate waits.
    """
    request_id = request_id or uuid.uuid4().hex
    metrics = {"connect_ms": None, "metadata_ms": None, "first_byte_ms": None,
               "receive_ms": None, "verify_ms": None, "bytes_received": 0, "resumed_bytes": 0}
    stage = "connect"
    receive_started = None

    def emit(kind, message, **extra):
        on_event(dict(type=kind, stage=stage, message=message, request_id=request_id, **extra))

    def metric_update():
        emit("metrics", "更新实测指标", metrics=dict(metrics))

    def cancelled():
        if cancel():
            raise TransferCancelled("已取消，部分文件保留，可重新下载续传")

    try:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise TransferError("request_id 必须为 1～128 字符的字符串", stage="request")
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        cancelled()
        emit("stage", "正在建立文件服务连接")
        start = time.perf_counter()
        try:
            sock = socket.create_connection((host, port), timeout=8)
        except OSError as exc:
            raise _network_error(exc, "connect") from exc
        with sock:
            sock.settimeout(20)
            metrics["connect_ms"] = round((time.perf_counter() - start) * 1000, 3)
            emit("connected", "TCP 连接已建立", metrics=dict(metrics))
            stage = "metadata"
            start = time.perf_counter()
            emit("stage", "请求源文件元数据")
            entries = rpc(host, port, token, {"op": "list", "request_id": request_id[:123] + "-meta"})["files"]
            meta = next((m for m in entries if m["id"] == ident), None)
            if meta is None:
                raise TransferError("远端文件不存在", "FILE_NOT_FOUND", stage=stage)
            metrics["metadata_ms"] = round((time.perf_counter() - start) * 1000, 3)
            info = partial_info(dest, ident, meta["sha256"], namespace or (str(host) + ":" + str(port)))
            part = Path(info["path"])
            offset = info["bytes"]
            if offset > meta["size"]:
                part.unlink()
                offset = 0
                emit("partial_reset", "部分文件长度超出源文件，已清除无效断点", code="PARTIAL_INVALID")
            metrics["resumed_bytes"] = offset
            emit("metadata", "已确认文件大小、摘要与已有断点", offset=offset,
                 total=meta["size"], metrics=dict(metrics))
            stage = "request"
            q = _request({"op": "get", "id": ident, "offset": offset, "token": token}, request_id)
            if fault:
                q["fault"] = fault
                emit("fault", "受控测试：服务端发送前改动副本首字节，源文件保持完整", fault=fault)
            get_started = time.perf_counter()
            send_frame(sock, json.dumps(q).encode())
            reply = _response(sock, request_id)
            if reply["file"]["sha256"] != meta["sha256"] or reply.get("offset") != offset:
                raise TransferError("远端文件或续传偏移在传输前已变化", "SOURCE_CHANGED", stage=stage)
            if interrupt_after == -1:
                interrupt_after = max(1, (meta["size"] - offset) // 2)
            done = offset
            receive_started = time.perf_counter()
            stage = "receive"
            progress(done, meta["size"], offset)
            emit("receive_start", "开始从断点接收剩余字节", offset=offset, total=meta["size"])
            metric_update()
            with part.open("ab") as f:
                while done < meta["size"]:
                    cancelled()
                    block = sock.recv(min(CHUNK, meta["size"] - done))
                    if not block:
                        raise TransferError("下载中断，可重新下载续传", "CONNECTION_CLOSED", True, stage)
                    if metrics["first_byte_ms"] is None:
                        metrics["first_byte_ms"] = round((time.perf_counter() - get_started) * 1000, 3)
                    f.write(block)
                    done += len(block)
                    metrics["bytes_received"] = done - offset
                    metrics["receive_ms"] = round((time.perf_counter() - receive_started) * 1000, 3)
                    progress(done, meta["size"], offset)
                    metric_update()
                    if interrupt_after and done - offset >= interrupt_after and done < meta["size"]:
                        raise TransferError("已按演示设置中断真实 Socket 接收；部分文件保留，可从断点恢复",
                                            "DEMO_INTERRUPTED", True, stage)
                    if rate_mib:
                        wait = (done - offset) / (rate_mib * 1024 * 1024) - (time.perf_counter() - receive_started)
                        while wait > 0:
                            cancelled()
                            time.sleep(min(.03, wait))
                            wait = (done - offset) / (rate_mib * 1024 * 1024) - (time.perf_counter() - receive_started)
            metrics["receive_ms"] = round((time.perf_counter() - receive_started) * 1000, 3)
            emit("receive_complete", "文件字节已接收，开始校验整个文件", metrics=dict(metrics))
        stage = "verify"
        cancelled()
        start = time.perf_counter()
        actual = digest(part)
        metrics["verify_ms"] = round((time.perf_counter() - start) * 1000, 3)
        cancelled()
        metric_update()
        if actual != meta["sha256"]:
            part.unlink(missing_ok=True)
            raise TransferError("文件校验失败，已删除不可信的部分文件，请重试", "INTEGRITY_FAILED", stage=stage)
        emit("verified", "整文件 SHA-256 校验通过", sha256=actual)
        stage = "publish"
        target = dest / (ident[:8] + "-" + safe_name(meta["name"]))
        os.replace(part, target)
        emit("published", "校验后的接收文件已发布", saved_as=target.name)
        return {"file": meta, "saved_as": target.name, "resumed_bytes": offset,
                "verified": True, "metrics": dict(metrics), "request_id": request_id}
    except (TransferError, TransferCancelled) as exc:
        if stage == "receive" and receive_started is not None:
            metrics["receive_ms"] = round((time.perf_counter() - receive_started) * 1000, 3)
        if isinstance(exc, TransferCancelled):
            exc.stage = stage
        exc.metrics = dict(metrics)
        emit("error", str(exc), code=exc.code, retryable=exc.retryable, metrics=dict(metrics))
        raise
    except OSError as exc:
        if stage == "receive" and receive_started is not None:
            metrics["receive_ms"] = round((time.perf_counter() - receive_started) * 1000, 3)
        # Filesystem errors must not be blindly retried as network failures.
        if stage in ("connect", "metadata", "request", "receive") and isinstance(exc, (ConnectionError, TimeoutError)):
            error = _network_error(exc, stage)
        elif stage in ("request", "receive") and getattr(exc, "winerror", None) in (10053, 10054, 10058):
            error = _network_error(exc, stage)
        else:
            error = TransferError("文件读写失败：" + str(exc), "IO_ERROR", False, stage)
        error.metrics = dict(metrics)
        emit("error", str(error), code=error.code, retryable=error.retryable, metrics=dict(metrics))
        raise error from exc
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        error = TransferError("协议数据无效：" + str(exc), "PROTOCOL_ERROR", False, stage)
        error.metrics = dict(metrics)
        emit("error", str(error), code=error.code, retryable=False, metrics=dict(metrics))
        raise error from exc


def push(host, port, token, meta, path, progress=lambda *a: None, cancel=lambda: False):
    message = _request({"op": "put", "token": token, "name": meta["name"],
                        "size": meta["size"], "sha256": meta["sha256"]})
    stage = "connect"
    try:
        with socket.create_connection((host, port), timeout=8) as sock:
            sock.settimeout(20)
            stage = "request"
            send_frame(sock, json.dumps(message).encode())
            _response(sock, message["request_id"])
            stage = "receive"
            done = 0
            with Path(path).open("rb") as f:
                for block in iter(lambda: f.read(CHUNK), b""):
                    if cancel():
                        raise TransferCancelled("上传已取消，远端不发布不完整文件")
                    sock.sendall(block)
                    done += len(block)
                    progress(done, meta["size"], 0)
            return _response(sock, message["request_id"])
    except (TransferError, TransferCancelled):
        raise
    except OSError as exc:
        raise _network_error(exc, stage) from exc
