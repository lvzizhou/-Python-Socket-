"""Task lifecycle, bounded reconnect and evidence-based file diagnostics."""
import copy
import json
import re
import secrets
import threading
import time
import uuid

from .core import Lab, SCENARIOS
from .transfer import Catalog, FileService, digest, pull, rpc, partial_info

ACTIVE_STATES = {"queued", "running", "retry_wait"}
RETRY_DELAYS = (1, 2, 4)


class Manager:
    def __init__(self, root, file_port=0):
        from pathlib import Path
        self.root = Path(root)
        self.catalog = Catalog(self.root / "shared")
        self.downloads = self.root / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        self.requests = {}
        self.lock = threading.RLock()
        self.service_lock = threading.RLock()
        self.lab = Lab()
        self.threads = []
        self.closing = False
        self.token = secrets.token_hex(24)
        self.service = FileService(self.catalog, port=file_port, token=self.token)
        self.address = self.service.address
        self.history = self.root / "history.jsonl"

    def service_snapshot(self):
        with self.service_lock:
            return {"running": self.service is not None, "address": list(self.address)}

    def snapshot(self):
        service = self.service_snapshot()
        with self.lock:
            received = []
            for p in self.downloads.iterdir():
                try:
                    if p.is_file() and not p.name.endswith(".part"):
                        received.append({"name": p.name, "size": p.stat().st_size})
                except FileNotFoundError:
                    pass  # A verified .part can be renamed during a snapshot.
            return {"version": "3", "service": service, "files": self.catalog.list(),
                    "jobs": copy.deepcopy(list(self.jobs.values())),
                    "scenarios": SCENARIOS, "received": received}

    def service_action(self, action):
        if action not in {"start", "stop"}:
            raise ValueError("服务操作必须是 start 或 stop")
        with self.service_lock:
            if self.closing:
                raise ValueError("平台正在退出")
            if action == "stop" and self.service is not None:
                self.service.close()
                self.service = None
            elif action == "start" and self.service is None:
                self.service = FileService(self.catalog, bind=self.address[0],
                                           port=self.address[1], token=self.token)
            return self.service_snapshot()

    def _event(self, job, start, event):
        event = dict(event)
        with self.lock:
            metrics = event.pop("metrics", None)
            if metrics:
                job["metrics"].update(metrics)
            if event.get("stage"):
                job["stage"] = event["stage"]
            if event.get("type") != "metrics":
                details = dict(event.get("details", {}))
                for key in list(event):
                    if key not in {"type", "stage", "message", "details", "request_id"}:
                        details[key] = event.pop(key)
                if details:
                    event["details"] = details
                job["events"].append({"time": time.time(),
                    "elapsed_ms": round((time.perf_counter() - start) * 1000, 2), **event})
                del job["events"][:-100]

    def launch(self, kind, args):
        if kind == "pull":
            options = {"file_id": args["file_id"], "rate_mib": float(args.get("rate_mib", 0)),
                       "profile": args.get("profile", "normal"),
                       "auto_retry": args.get("auto_retry", False)}
            if options["rate_mib"] not in (0, 1, 4, 16):
                raise ValueError("限速设置无效")
            if options["profile"] not in {"normal", "interrupt", "corrupt"}:
                raise ValueError("传输模式无效")
            if not isinstance(options["auto_retry"], bool):
                raise ValueError("auto_retry 必须是布尔值")
        elif kind == "experiment":
            clients = args.get("clients", 3)
            if isinstance(clients, bool) or not isinstance(clients, int) or not 1 <= clients <= 10:
                raise ValueError("并发数应为 1–10 的整数")
            options = {"scenario": args.get("scenario", "baseline"), "clients": clients}
            if options["scenario"] not in SCENARIOS:
                raise ValueError("未知场景")
        else:
            raise ValueError("任务类型无效")
        request_id = args.get("request_id", uuid.uuid4().hex)
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", request_id):
            raise ValueError("request_id 应为 1–96 位字母、数字或 _ . : -")
        signature = json.dumps([kind, options], sort_keys=True, ensure_ascii=False)
        with self.lock:
            if self.closing:
                raise ValueError("平台正在退出")
            existing = self.requests.get(request_id)
            if existing:
                if existing[0] != signature:
                    raise ValueError("REQUEST_CONFLICT：同一请求编号不能用于不同参数")
                return {"job_id": existing[1], "request_id": request_id, "reused": True}
            if kind == "pull":
                meta, _ = self.catalog.get(options["file_id"])
                if any(j.get("file_id") == meta["id"] and j["state"] in ACTIVE_STATES
                       for j in self.jobs.values()):
                    raise ValueError("这个文件正在传输，请等待完成或先取消")
                if options["profile"] == "corrupt" and meta["size"] == 0:
                    raise ValueError("空文件没有可改变的内容，请选择非空文件")
            if sum(j["state"] in ACTIVE_STATES for j in self.jobs.values()) >= 4:
                raise ValueError("最多同时运行 4 个任务")
            ident = uuid.uuid4().hex[:12]
            job = {"id": ident, "request_id": request_id, "kind": kind, "state": "queued",
                   "created": time.time(), "done": 0, "total": 0, "percent": 0,
                   "mbps": 0, "cancel": False, "events": [], "metrics": {}, "attempts": 0,
                   "retry_count": 0, "stage": "queued"}
            if kind == "pull":
                job.update(options, name=meta["name"], total=meta["size"], sha256=meta["sha256"])
            else:
                job.update(options)
            self.jobs[ident] = job
            self.requests[request_id] = (signature, ident)
            self.threads = [t for t in self.threads if t.is_alive()]
            thread = threading.Thread(target=self._worker, args=(job, options), daemon=True)
            self.threads.append(thread)
            thread.start()
            return {"job_id": ident, "request_id": request_id, "reused": False}

    def _worker(self, job, options):
        start = time.perf_counter()
        emit = lambda event: self._event(job, start, event)
        emit({"type": "queued", "stage": "queued", "message": "任务已登记，准备执行"})
        try:
            if job["kind"] == "experiment":
                with self.lock:
                    job.update(state="running", attempts=1, stage="experiment")
                emit({"type": "experiment", "stage": "experiment", "message": "收集独立 TCP / UDP / DNS 实验观测"})
                if not self.lab.lock.acquire(blocking=False):
                    raise ValueError("已有故障实验在运行")
                try:
                    result = self.lab.run(options["scenario"], options["clients"])
                finally:
                    self.lab.lock.release()
            else:
                result = self._receive(job, start, emit)
            outcome = dict(state="done", percent=100, result=result, stage="done")
            final_event = {"type": "done", "stage": "done", "message": "文件已通过完整性校验并发布" if job["kind"] == "pull" else "实验观测完成，请依据诊断结果判断健康状态"}
        except Exception as exc:
            cancelled = isinstance(exc, InterruptedError)
            outcome = dict(state="cancelled" if cancelled else "error", error=str(exc),
                           error_code="CANCELLED" if cancelled else getattr(exc, "code", "TASK_ERROR"),
                           stage=getattr(exc, "stage", job["stage"]))
            final_event = {"type": "cancelled" if cancelled else "error", "stage": outcome["stage"],
                           "message": str(exc), "details": {"code": outcome["error_code"]}}
        finally:
            with self.lock:
                job.update(outcome)
                emit(final_event)
                job["elapsed"] = round(time.perf_counter() - start, 3)
                job.pop("retry_at", None)
                try:
                    with self.history.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(job, ensure_ascii=False) + "\n")
                except OSError as exc:
                    job["history_warning"] = str(exc)

    def _receive(self, job, start, emit):
        attempt = 0
        total_received = 0
        first_failure = None
        while True:
            if job["cancel"]:
                raise InterruptedError("已取消，部分数据保留，可手动继续")
            attempt += 1
            attempt_start = time.perf_counter()
            current = {"received": 0}
            with self.lock:
                job.update(state="running", attempts=attempt, metrics={})
                job.pop("retry_at", None)
            emit({"type": "attempt", "stage": "connect", "message": f"第 {attempt} 次连接文件服务", "details": {"attempt": attempt}})

            def progress(done, total, offset):
                current["received"] = done - offset
                with self.lock:
                    job.update(done=done, total=total, percent=round(done * 100 / total, 1) if total else 100,
                               resumed_bytes=offset,
                               mbps=round((done - offset) * 8 / max(time.perf_counter() - attempt_start, .001) / 1e6, 2))
                    job["metrics"]["total_received_bytes"] = total_received + done - offset

            try:
                host, port = self.address
                result = pull(host, port, self.token, job["file_id"], self.downloads,
                              progress, lambda: job["cancel"], rate_mib=job["rate_mib"],
                              interrupt_after=-1 if job["profile"] == "interrupt" and attempt == 1 else 0,
                              namespace="local-workspace", on_event=emit,
                              request_id=job["request_id"] + f".a{attempt}",
                              fault="corrupt" if job["profile"] == "corrupt" else None)
                total_received += current["received"]
                with self.lock:
                    job["metrics"]["total_received_bytes"] = total_received
                    if first_failure is not None:
                        job["metrics"]["recovery_ms"] = round((time.perf_counter() - first_failure) * 1000, 2)
                    result["metrics"] = dict(job["metrics"])
                return result
            except Exception as exc:
                total_received += current["received"]
                if job["cancel"] or isinstance(exc, InterruptedError):
                    raise InterruptedError("已取消，部分数据保留，可手动继续") from exc
                code = getattr(exc, "code", "TASK_ERROR")
                retryable = getattr(exc, "retryable", False)
                with self.lock:
                    job["metrics"]["total_received_bytes"] = total_received
                emit({"type": "attempt_failed", "stage": getattr(exc, "stage", job["stage"]),
                      "message": f"第 {attempt} 次接收未完成：{exc}",
                      "details": {"code": code, "retryable": retryable, "attempt": attempt}})
                if not job["auto_retry"] or not retryable or attempt > len(RETRY_DELAYS):
                    raise
                if first_failure is None:
                    first_failure = time.perf_counter()
                delay = RETRY_DELAYS[attempt - 1]
                with self.lock:
                    job.update(state="retry_wait", retry_count=attempt, retry_at=time.time() + delay)
                emit({"type": "retry_wait", "stage": "retry_wait", "message": f"{delay:g} 秒后自动重新连接，最多重试 3 次",
                      "details": {"delay_s": delay, "retry": attempt, "code": code}})
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    if job["cancel"]:
                        raise InterruptedError("已取消自动重试，部分数据保留")
                    time.sleep(min(.05, max(0, deadline - time.monotonic())))

    def cancel(self, ident):
        with self.lock:
            job = self.jobs.get(ident)
            if not job:
                raise ValueError("任务不存在")
            if job["kind"] == "experiment":
                raise ValueError("实验任务会自行结束")
            if job["state"] in ACTIVE_STATES:
                job["cancel"] = True
        return {"ok": True}

    def diagnose(self, ident):
        with self.lock:
            if ident not in self.jobs or self.jobs[ident]["kind"] != "pull":
                raise ValueError("请选择真实文件传输任务")
            job = copy.deepcopy(self.jobs[ident])
            if job["state"] in ACTIVE_STATES:
                raise ValueError("请等待任务结束或先取消，再诊断此任务")
        checks, suggestions = [], []
        reachability = available = False
        try:
            reply = rpc(*self.address, self.token, {"op": "list"})
            reachability = True
            checks.append({"name": "当前服务与应用协议", "status": "pass", "detail": "当前 TCP 连接、版本校验与文件列表响应正常"})
            available = any(m["id"] == job["file_id"] and m["sha256"] == job["sha256"] for m in reply["files"])
            checks.append({"name": "源文件身份", "status": "pass" if available else "fail",
                           "detail": "文件 ID 与源摘要匹配" if available else "列表中未找到匹配的文件 ID 与摘要"})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checks.append({"name": "当前服务与应用协议", "status": "fail", "detail": str(exc)})
            checks.append({"name": "源文件身份", "status": "skip", "detail": "未取得有效列表，暂不能确认"})
            suggestions.append("点击“启动文件服务”，确认当前端口的协议响应后，再继续传输。")
        info = partial_info(self.downloads, job["file_id"], job["sha256"], namespace="local-workspace")
        partial_bytes = info["bytes"]
        checks.append({"name": "本地续传断点", "status": "pass" if partial_bytes else "skip",
                       "detail": f"部分文件现存 {partial_bytes} 字节；长度不代表内容已校验" if partial_bytes else "当前无部分文件，可能已完成、被清理或尚未接收"})
        valid = None
        if job["state"] == "done":
            target = self.downloads / job["result"]["saved_as"]
            try:
                valid = target.is_file() and digest(target) == job["sha256"]
            except OSError:
                valid = False
            checks.append({"name": "接收成果重新校验", "status": "pass" if valid else "fail",
                           "detail": "此刻重新计算整文件 SHA-256，与源摘要一致" if valid else "已完成成果缺失或内容发生变化"})
        else:
            checks.append({"name": "历史失败阶段", "status": "warn", "detail":
                           f"{job.get('error_code', 'UNKNOWN')} / {job['stage']}：{job.get('error', '')}"})
        code = job.get("error_code", "")
        if valid is False:
            conclusion, severity = "接收成果当前缺失或校验不一致", "bad"
            suggestions.append("重新接收文件并校验；保留原记录用于对照。")
        elif not reachability:
            conclusion, severity = "当前文件服务连接或协议响应异常", "bad"
        elif not available:
            conclusion, severity = "当前源文件身份不匹配", "bad"
            suggestions.append("检查源文件列表；文件身份变化后应重新创建传输任务。")
        elif code == "INTEGRITY_FAILED":
            conclusion, severity = "历史接收内容与源摘要不一致，未发布该次结果", "bad"
            suggestions.append("将传输方式改回正常模式，再点击“继续传输”；校验失败不会自动重试。")
        elif job["state"] == "done":
            conclusion, severity = "传输成果通过校验，当前服务响应正常", "good"
        elif job["state"] == "cancelled":
            conclusion, severity = "任务由用户取消，当前服务响应正常", "warn"
            suggestions.append("需要继续时点击“继续传输”；主动取消不会自动恢复。")
        else:
            conclusion, severity = "当前服务已可用，历史任务未完成", "warn"
            suggestions.append("点击“继续传输”，从当前断点接收；若仍失败，查看事件时间线中的阶段和错误码。")
        diagnosis = {"time": time.time(), "job_id": ident, "job_state": job["state"],
                     "conclusion": conclusion, "severity": severity, "checks": checks,
                     "suggestions": suggestions, "error_code": code, "partial_bytes": partial_bytes,
                     "note": "当前检查与历史失败分别呈现；连接失败本身不能确定物理网络根因。"}
        with self.lock:
            self.jobs[ident]["diagnosis"] = diagnosis
        return diagnosis

    def close(self):
        with self.lock:
            self.closing = True
            for job in self.jobs.values():
                if job["state"] in ACTIVE_STATES:
                    job["cancel"] = True
        with self.service_lock:
            if self.service:
                self.service.close()
                self.service = None
        for thread in self.threads:
            thread.join(timeout=25)
        self.lab.stop()
