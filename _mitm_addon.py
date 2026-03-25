import base64
import atexit
import json
import queue
import threading
from datetime import datetime
from mitmproxy import http
import os
import requests # 引入 requests 库来管理长连接

TRAFFIC_LOG_FILE = os.path.join(os.path.dirname(__file__), "logs", "kards.live.1939api.com.jsonl")
TARGET_HOST = "kards.live.1939api.com"
FORWARD_ENDPOINT = "http://127.0.0.1:44556/ingest"
FORWARD_TIMEOUT_SEC = 1.0
FORWARD_QUEUE_MAXSIZE = 2000

_forward_queue: "queue.Queue[dict]" = queue.Queue(maxsize=FORWARD_QUEUE_MAXSIZE)
_worker_started = False
_worker_lock = threading.Lock()

# 【性能优化核心】使用 Session 维持 HTTP Keep-Alive 长连接，免去频繁的 TCP 握手
_session = requests.Session()
_session.trust_env = False  # 禁用环境变量中的代理，防止请求死循环

def _is_target_flow(flow: http.HTTPFlow) -> bool:
    return flow.request.host == TARGET_HOST

def _to_b64(data: bytes) -> str:
    if not data:
        return ""
    return base64.b64encode(data).decode("ascii")

def _do_forward_payload(payload: dict):
    # 直接使用 _session 提交 json，速度极快
    _session.post(
        url=FORWARD_ENDPOINT,
        json=payload,
        timeout=FORWARD_TIMEOUT_SEC
    )

def _forward_worker():
    while True:
        payload = _forward_queue.get()
        if payload is None:
            _forward_queue.task_done()
            break
        try:
            _do_forward_payload(payload)
        except Exception as e:
            print(f"[addon] forward failed: {e}")
        finally:
            _forward_queue.task_done()

def _ensure_worker_started():
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if _worker_started:
            return
        worker = threading.Thread(target=_forward_worker, daemon=True, name="mitm-forward-worker")
        worker.start()
        _worker_started = True

def _enqueue_payload(payload: dict):
    _ensure_worker_started()
    try:
        _forward_queue.put_nowait(payload)
    except queue.Full:
        try:
            _forward_queue.get_nowait()
            _forward_queue.task_done()
            _forward_queue.put_nowait(payload)
        except Exception:
            pass

def _shutdown_worker():
    if not _worker_started:
        return
    try:
        _forward_queue.put_nowait(None)
    except queue.Full:
        pass

atexit.register(_shutdown_worker)

def request(flow: http.HTTPFlow):
    if not _is_target_flow(flow):
        return
    request_content = flow.request.raw_content or b""
    _enqueue_payload({
        "ts": datetime.utcnow().isoformat() + "Z",
        "type": "request",
        "method": flow.request.method,
        "scheme": flow.request.scheme,
        "host": flow.request.host,
        "port": flow.request.port,
        "path": flow.request.path,
        "url": flow.request.pretty_url,
        "headers": dict(flow.request.headers),
        "body_b64": _to_b64(request_content),
    })

def response(flow: http.HTTPFlow):
    if not _is_target_flow(flow):
        return
    response_content = flow.response.raw_content or b""
    _enqueue_payload({
        "ts": datetime.utcnow().isoformat() + "Z",
        "type": "response",
        "method": flow.request.method,
        "scheme": flow.request.scheme,
        "host": flow.request.host,
        "port": flow.request.port,
        "path": flow.request.path,
        "url": flow.request.pretty_url,
        "status_code": flow.response.status_code,
        "reason": flow.response.reason,
        "headers": dict(flow.response.headers),
        "body_b64": _to_b64(response_content),
    })