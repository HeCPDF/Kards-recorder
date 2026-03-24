import atexit
import ctypes
import signal
import subprocess
import tempfile
import threading
import time
import urllib.request
import winreg
from datetime import datetime
from pathlib import Path


WORK_DIR = Path(__file__).resolve().parent
LOG_DIR = WORK_DIR / "logs"
ADDON_FILE = WORK_DIR / "_mitm_addon.py"
MITM_LOG_FILE = LOG_DIR / "mitmdump.log"
TRAFFIC_LOG_FILE = LOG_DIR / "traffic.jsonl"
TARGET_TRAFFIC_LOG_FILE = LOG_DIR / "kards.live.1939api.com.jsonl"

PROXY_HOST = "127.0.0.1"
PROXY_PORT = 8080
PROXY_SERVER = f"{PROXY_HOST}:{PROXY_PORT}"
TARGET_HOST = "kards.live.1939api.com"
FORWARD_ENDPOINT = "http://127.0.0.1:44556/ingest"

_proxy_restored = False
_original_proxy_enable = None
_original_proxy_server = None


def ensure_dirs():
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def _refresh_wininet_settings():
    internet_set_option = ctypes.windll.wininet.InternetSetOptionW
    INTERNET_OPTION_SETTINGS_CHANGED = 39
    INTERNET_OPTION_REFRESH = 37
    internet_set_option(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
    internet_set_option(0, INTERNET_OPTION_REFRESH, 0, 0)


def _get_internet_settings_key():
    return winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        0,
        winreg.KEY_ALL_ACCESS,
    )


def save_current_proxy():
    global _original_proxy_enable, _original_proxy_server
    with _get_internet_settings_key() as key:
        try:
            _original_proxy_enable = winreg.QueryValueEx(key, "ProxyEnable")[0]
        except FileNotFoundError:
            _original_proxy_enable = 0
        try:
            _original_proxy_server = winreg.QueryValueEx(key, "ProxyServer")[0]
        except FileNotFoundError:
            _original_proxy_server = ""


def set_system_proxy(proxy_server: str):
    with _get_internet_settings_key() as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, proxy_server)
    _refresh_wininet_settings()


def restore_system_proxy():
    global _proxy_restored
    if _proxy_restored:
        return
    _proxy_restored = True
    if _original_proxy_enable is None or _original_proxy_server is None:
        return
    with _get_internet_settings_key() as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(_original_proxy_enable))
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, str(_original_proxy_server))
    _refresh_wininet_settings()


def download_mitm_cert(timeout_sec: int = 10):
    """
    Download the mitmproxy root cert bytes from local mitm web endpoint through proxy.
    """
    proxy_handler = urllib.request.ProxyHandler(
        {"http": f"http://{PROXY_SERVER}", "https": f"http://{PROXY_SERVER}"}
    )
    opener = urllib.request.build_opener(proxy_handler)
    req = urllib.request.Request("http://mitm.it/cert/pem")
    with opener.open(req, timeout=timeout_sec) as resp:
        return resp.read()

def write_addon_script():
    addon_code = f"""
import base64
import json
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from mitmproxy import http

TRAFFIC_LOG_FILE = Path(r"{TARGET_TRAFFIC_LOG_FILE}")
TARGET_HOST = "{TARGET_HOST}"
FORWARD_ENDPOINT = "{FORWARD_ENDPOINT}"

def _append_log(item: dict):
    TRAFFIC_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with TRAFFIC_LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\\n")

def _is_target_flow(flow: http.HTTPFlow) -> bool:
    return flow.request.host == TARGET_HOST

def _to_b64(data: bytes) -> str:
    if not data:
        return ""
    return base64.b64encode(data).decode("ascii")

def _forward_payload(payload: dict):
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url=FORWARD_ENDPOINT,
            data=body,
            headers={{"Content-Type": "application/json"}},
            method="POST",
        )
        # Disable proxy for local forward to avoid recursive proxying.
        proxy_handler = urllib.request.ProxyHandler({{}})
        opener = urllib.request.build_opener(proxy_handler)
        
        with opener.open(req, timeout=2.0) as resp:
            pass
    except Exception as e:
        print(f"[addon] forward failed: {{e}}")
        return

def request(flow: http.HTTPFlow):
    if not _is_target_flow(flow):
        return
    request_content = flow.request.raw_content or b""
    _forward_payload({{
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
    }})

def response(flow: http.HTTPFlow):
    if not _is_target_flow(flow):
        return
    response_content = flow.response.raw_content or b""
    _forward_payload({{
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
    }})
"""
    ADDON_FILE.write_text(addon_code.strip() + "\n", encoding="utf-8")

def ensure_mitmdump():
    try:
        subprocess.run(
            ["mitmdump", "--version"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        raise RuntimeError(
            "未检测到 mitmdump，请先安装 mitmproxy：pip install mitmproxy"
        ) from exc


def start_mitmdump():
    mitm_log_fp = MITM_LOG_FILE.open("a", encoding="utf-8")
    cmd = [
        "mitmdump",
        "-p",
        str(PROXY_PORT),
        "-s",
        str(ADDON_FILE),
        "--set",
        "block_global=false",
        "--allow-hosts",
        r"^kards\.live\.1939api\.com(:\d+)?$",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=mitm_log_fp,
        stderr=mitm_log_fp,
        cwd=str(WORK_DIR),
    )
    return proc, mitm_log_fp


def install_cert_to_windows_root(cert_bytes: bytes):
    """
    Optional: import cert into current user root store.
    This may fail if permissions/policy do not allow certificate import.
    """
    with tempfile.NamedTemporaryFile(prefix="mitmproxy-ca-", suffix=".pem", delete=False) as tmp:
        tmp.write(cert_bytes)
        tmp_path = Path(tmp.name)
    try:
        cmd = [
            "certutil",
            "-user",
            "-addstore",
            "Root",
            str(tmp_path),
        ]
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
        )
        return result.returncode, result.stdout
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def wait_for_shutdown(proc: subprocess.Popen):
    stop_event = threading.Event()

    def _signal_handler(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    try:
        while not stop_event.is_set():
            if proc.poll() is not None:
                break
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    ensure_dirs()
    ensure_mitmdump()
    write_addon_script()

    save_current_proxy()
    atexit.register(restore_system_proxy)

    print(f"[{datetime.now()}] 启动 mitmdump 代理 {PROXY_SERVER}")
    proc, mitm_log_fp = start_mitmdump()

    # Give mitmdump some time to start listening.
    time.sleep(2)
    set_system_proxy(PROXY_SERVER)
    print(f"[{datetime.now()}] 已设置系统代理 -> {PROXY_SERVER}")

    try:
        cert_bytes = download_mitm_cert()
        print(f"[{datetime.now()}] 已下载证书（未保存到项目目录）")
        code, output = install_cert_to_windows_root(cert_bytes)
        if code == 0:
            print(f"[{datetime.now()}] 证书已导入当前用户 Root 证书存储")
        else:
            print(f"[{datetime.now()}] 证书导入失败，请手动安装。输出如下：\n{output}")
    except Exception as exc:
        print(f"[{datetime.now()}] 自动下载/安装证书失败，请手动访问 http://mitm.it 安装证书: {exc}")

    print(
        f"[{datetime.now()}] 开始监听并透明转发 HTTPS 流量，"
        f"目标主机日志文件: {TARGET_TRAFFIC_LOG_FILE}"
    )
    print(f"[{datetime.now()}] 已启用原始数据转发 -> {FORWARD_ENDPOINT}")
    print(f"[{datetime.now()}] 按 Ctrl+C 停止并恢复系统代理")

    try:
        wait_for_shutdown(proc)
    finally:
        restore_system_proxy()
        mitm_log_fp.close()
        print(f"[{datetime.now()}] 已退出，系统代理已恢复")


if __name__ == "__main__":
    main()
