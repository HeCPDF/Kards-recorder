import atexit
import base64
import ctypes
import difflib
import hashlib
import json
import lzma
import logging
import multiprocessing
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import winreg
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from flask import Flask, abort, jsonify, render_template, request, send_from_directory
from utils import KardsDecryptor


decryptor = KardsDecryptor()

if getattr(sys, "frozen", False):
    TEMPLATE_DIR = os.path.join(sys._MEIPASS, "templates")
    exe_dir = Path(sys.executable).resolve().parent
    exe_image_dir = exe_dir / "all_image"
    meipass_dir = Path(sys._MEIPASS)
    meipass_image_dir = meipass_dir / "all_image"
    IMAGE_DIR = str(exe_image_dir) if exe_image_dir.is_dir() else str(meipass_image_dir)
    addon_meipass = meipass_dir / "_mitm_addon.py"
    addon_exe = exe_dir / "_mitm_addon.py"
    BASE_DIR = exe_dir if (not addon_exe.is_file() and addon_meipass.is_file()) else meipass_dir
else:
    TEMPLATE_DIR = "templates"
    IMAGE_DIR = os.path.join(os.path.dirname(__file__), "all_image")
    BASE_DIR = Path(__file__).resolve().parent
    exe_dir = BASE_DIR

CONFIG_FILE = exe_dir / "config.json"
DEFAULT_CONFIG: Dict[str, Any] = {
    "receiver_host": "0.0.0.0",
    "receiver_port": 44556,
    "proxy_host": "127.0.0.1",
    "proxy_port": 8080,
    "target_host": "kards.live.1939api.com",
    "version_api_url": "https://k-api.pandabot.com.cn/api/a/version",
    "image_download_url": "https://k-api.pandabot.com.cn/file/all_image.zip",
    "recorder_download_url": "https://k-api.pandabot.com.cn/file/kards_recorder.exe",
    "ingest_queue_maxsize": 5000,
}


def _load_config():
    config = dict(DEFAULT_CONFIG)
    if not CONFIG_FILE.is_file():
        try:
            CONFIG_FILE.write_text(
                json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"[config] config.json not found, created default file: {CONFIG_FILE}")
        except Exception as e:
            print(f"[Warning] Failed to create config.json, using defaults: {e}")
        return config
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            config.update(loaded)
    except Exception as e:
        print(f"[Warning] Failed to read config.json, using defaults: {e}")
    return config


CONFIG = _load_config()
app = Flask(__name__, template_folder=TEMPLATE_DIR)
logging.getLogger("werkzeug").setLevel(logging.ERROR)

APP_VERSION = "1.0.4"
IMAGE_VERSION = "1.0.0"
RECEIVER_HOST = str(CONFIG.get("receiver_host", DEFAULT_CONFIG["receiver_host"]))
RECEIVER_PORT = int(CONFIG.get("receiver_port", DEFAULT_CONFIG["receiver_port"]))

captured_sessions = []
current_player_id = None
current_player_name_full = "N/A"
deck_list: Dict[Any, Any] = {}
now_hand_card_list = []
played_card_list = []
player_side: Optional[str] = None
processed_play_action_keys = set()


def _card_display_slug(name: Any) -> str:
    if not name:
        return ""
    title_key = f"{name}_title"
    display_name = CARD_TITLE_MAP.get(title_key, name)
    return str(display_name).replace(" ", "_").lower()


def _coerce_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _remove_card_from_hand(card_id: Any) -> Optional[dict]:
    card_id_int = _coerce_int(card_id)
    if card_id_int is None:
        return None
    for idx, card in enumerate(now_hand_card_list or []):
        if isinstance(card, dict) and _coerce_int(card.get("card_id")) == card_id_int:
            return now_hand_card_list.pop(idx)
    return None


def _remove_card_from_deck(card_id: Any) -> Optional[dict]:
    card_id_int = _coerce_int(card_id)
    if card_id_int is None:
        return None
    for key in (card_id_int, str(card_id_int)):
        if key in deck_list:
            return deck_list.pop(key)
    return None


def _combined_known_cards() -> Dict[int, str]:
    combined = {}
    for card in now_hand_card_list or []:
        if isinstance(card, dict):
            card_id = _coerce_int(card.get("card_id"))
            name = card.get("name")
            if card_id is not None and name:
                combined[card_id] = name
    for key, name in deck_list.items():
        card_id = _coerce_int(key)
        if card_id is not None and name:
            combined.setdefault(card_id, name)
    return combined


def _record_played_card(card_id: Any, removed_card: Optional[dict]) -> None:
    card_id_int = _coerce_int(card_id)
    if card_id_int is None:
        return
    if isinstance(removed_card, dict):
        name = removed_card.get("name")
    else:
        name = removed_card
    if not name:
        return
    played_card_list.append({"card_id": card_id_int, "name": name})


def _normalize_slug(s: Any) -> str:
    """Normalize card slugs for fuzzy matching."""
    if s is None:
        return ""
    s = str(s).lower().strip()
    s = s.replace(" ", "_").replace("-", "_")
    return re.sub(r"[^a-z0-9_]", "", s)


def _build_all_image_index():
    """Pre-scan available image filenames for fast fuzzy lookup."""
    index = []
    try:
        if os.path.isdir(IMAGE_DIR):
            for fn in os.listdir(IMAGE_DIR):
                if fn.lower().endswith(".avif"):
                    stem = os.path.splitext(fn)[0]
                    index.append((_normalize_slug(stem), fn))
    except Exception as e:
        print(f"[Warning] Failed to build all_image index: {e}")
    index.sort(key=lambda x: x[1].lower())
    return index


ALL_IMAGE_INDEX = _build_all_image_index()
REMOTE_IMAGE_URL_PREFIX = "https://k-api.pandabot.com.cn/file/image"
_image_download_lock = threading.Lock()
_image_download_inflight: set[str] = set()


def utc_now_iso_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _resource_path(filename: str) -> str:
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, filename)
    return os.path.join(os.path.dirname(__file__), filename)


def _localized_text(value: Any, *locales: str) -> str:
    if isinstance(value, dict):
        for locale in locales:
            text = value.get(locale)
            if text:
                return str(text)
    if value:
        return str(value)
    return ""


def load_card_title_map():
    with open(_resource_path("en_cards.json"), "r", encoding="utf-8") as f:
        cards_by_country = json.load(f)
    title_map = {}
    for country_cards in cards_by_country.values():
        if isinstance(country_cards, dict):
            for key, value in country_cards.items():
                if key.endswith("_title"):
                    title_map[key] = value
    return title_map


def load_card_metadata() -> Tuple[Dict[str, dict], Dict[Any, dict]]:
    with open(_resource_path("cards_data.json"), "r", encoding="utf-8") as f:
        payload = json.load(f)
    edges = payload.get("data", {}).get("cards", {}).get("edges", [])
    metadata_by_alias: Dict[str, dict] = {}
    metadata_by_id: Dict[Any, dict] = {}

    def add_alias(alias: Any, meta: dict):
        if alias:
            alias_text = str(alias).strip()
            keys = (alias_text.lower(), _normalize_slug(alias_text))
            for key in keys:
                if not key:
                    continue
                metadata_by_alias[key] = meta

    for edge in edges:
        node = edge.get("node", edge) if isinstance(edge, dict) else {}
        if not isinstance(node, dict):
            continue
        data = node.get("json") or {}
        if not isinstance(data, dict):
            continue
        card_id = data.get("id") or node.get("cardId")
        image = data.get("image") or os.path.basename(str(node.get("imageUrl") or ""))
        title = data.get("title") or {}
        meta = {
            "card_data_id": card_id or "",
            "image": image or "",
            "title_en": _localized_text(title, "en-EN", "en-US", "en"),
            "title_zh": _localized_text(title, "zh-Hans", "zh-CN", "zh"),
            "type": data.get("type") or "",
            "faction": data.get("faction") or "",
            "rarity": data.get("rarity") or "",
            "set": data.get("set") or "",
            "kredits": data.get("kredits"),
            "operation_cost": data.get("operationCost"),
            "attack": data.get("attack"),
            "defense": data.get("defense"),
            "reserved": bool(data.get("reserved", node.get("reserved", False))),
        }
        if card_id:
            metadata_by_id[card_id] = meta
            add_alias(card_id, meta)
        if image:
            add_alias(os.path.splitext(os.path.basename(image))[0], meta)
        add_alias(meta["title_en"], meta)
        add_alias(meta["title_zh"], meta)
    return metadata_by_alias, metadata_by_id


def _build_card_filter_options(metadata_by_id: Dict[Any, dict]) -> dict:
    def sorted_values(field: str):
        values = {meta.get(field) for meta in metadata_by_id.values() if meta.get(field) not in (None, "")}
        return sorted(values, key=lambda value: str(value).lower())

    kredits = {meta.get("kredits") for meta in metadata_by_id.values() if meta.get("kredits") not in (None, "")}
    return {
        "factions": sorted_values("faction"),
        "types": sorted_values("type"),
        "rarities": sorted_values("rarity"),
        "sets": sorted_values("set"),
        "kredits": sorted(kredits),
    }


try:
    CARD_TITLE_MAP = load_card_title_map()
except Exception as e:
    print(f"[Warning] Failed to load `en_cards.json`: {e}")
    CARD_TITLE_MAP = {}

try:
    CARD_METADATA_BY_ALIAS, CARD_METADATA_BY_ID = load_card_metadata()
    CARD_FILTER_OPTIONS = _build_card_filter_options(CARD_METADATA_BY_ID)
except Exception as e:
    print(f"[Warning] Failed to load `cards_data.json`: {e}")
    CARD_METADATA_BY_ALIAS, CARD_METADATA_BY_ID = {}, {}
    CARD_FILTER_OPTIONS = {"factions": [], "types": [], "rarities": [], "sets": [], "kredits": []}


def _lookup_card_metadata(name: Any) -> dict:
    if not name:
        return {}
    name_text = str(name).strip()
    if not name_text:
        return {}
    return (
        CARD_METADATA_BY_ALIAS.get(name_text.lower())
        or CARD_METADATA_BY_ALIAS.get(_normalize_slug(name_text))
        or {}
    )


def _card_state_entry(card_id: Any, name: Any) -> dict:
    name_text = str(name or "")
    metadata = _lookup_card_metadata(name_text)
    entry = dict(metadata) if metadata else {
        "card_data_id": "",
        "image": f"{name_text}.avif",
        "title_en": name_text,
        "title_zh": name_text,
        "type": "",
        "faction": "",
        "rarity": "",
        "set": "",
        "kredits": None,
        "operation_cost": None,
        "attack": None,
        "defense": None,
        "reserved": False,
    }
    entry["card_id"] = card_id
    entry["name"] = name_text
    return entry


LOG_DIR = BASE_DIR / "logs"
ADDON_FILE = BASE_DIR / "_mitm_addon.py"
TEMP_MATCH_LOG_DIR = Path.home() / "Documents" / "kards_recorder"
MITM_LOG_FILE = LOG_DIR / "mitmdump.log"
TRAFFIC_LOG_FILE = LOG_DIR / "traffic.jsonl"
TARGET_HOST = str(CONFIG.get("target_host", DEFAULT_CONFIG["target_host"]))
TARGET_TRAFFIC_LOG_FILE = LOG_DIR / f"{TARGET_HOST}.jsonl"
PROXY_HOST = str(CONFIG.get("proxy_host", DEFAULT_CONFIG["proxy_host"]))
PROXY_PORT = int(CONFIG.get("proxy_port", DEFAULT_CONFIG["proxy_port"]))
PROXY_SERVER = f"{PROXY_HOST}:{PROXY_PORT}"
VERSION_API_URL = str(CONFIG.get("version_api_url", DEFAULT_CONFIG["version_api_url"]))
IMAGE_DOWNLOAD_URL = str(CONFIG.get("image_download_url", DEFAULT_CONFIG["image_download_url"]))
RECORDER_DOWNLOAD_URL = str(CONFIG.get("recorder_download_url", DEFAULT_CONFIG["recorder_download_url"]))
FORWARD_ENDPOINT = f"http://127.0.0.1:{RECEIVER_PORT}/ingest"
INGEST_QUEUE_MAXSIZE = int(CONFIG.get("ingest_queue_maxsize", 5000))
_ingest_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=INGEST_QUEUE_MAXSIZE)
_ingest_worker_started = False
_ingest_worker_lock = threading.Lock()
_ingest_dropped_count = 0
_proxy_restored = False
_original_proxy_enable = None
_original_proxy_server = None
_proxy_saved = False
_proxy_warning_acknowledged = False
_mitmdump_proc: Optional[subprocess.Popen] = None
_mitm_lock = threading.Lock()


def ensure_dirs():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_MATCH_LOG_DIR.mkdir(parents=True, exist_ok=True)


def _refresh_wininet_settings():
    internet_set_option = ctypes.windll.wininet.InternetSetOptionW
    internet_set_option(0, 39, 0, 0)
    internet_set_option(0, 37, 0, 0)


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


def _append_json_array(path: str, obj: dict):
    path = os.path.join(os.path.dirname(__file__), path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = []
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if content:
                loaded = json.loads(content)
                if isinstance(loaded, list):
                    data = loaded
        except Exception:
            data = []
    data.append(obj)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _get_temp_match_log_path(match_id: Any) -> str:
    return str(TEMP_MATCH_LOG_DIR / f"{match_id}.json")


def _compress_and_save_match_log(
    src_match_file: str,
    dst_output_file: str,
    player_id: Any,
    player_name: Any,
    player_side_value: Any,
    win: bool,
) -> None:
    try:
        if not os.path.isfile(src_match_file):
            return
        with open(src_match_file, "rb") as f:
            raw = f.read()
        compressed = base64.b64encode(lzma.compress(raw)).decode("ascii")
        payload = {
            "player_id": player_id,
            "player_name": player_name,
            "player_side": player_side_value,
            "win": win,
            "created_at": utc_now_iso_z(),
            "data_lzma_b64": compressed,
        }
        os.makedirs(os.path.dirname(dst_output_file), exist_ok=True)
        with open(dst_output_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            os.remove(src_match_file)
        except Exception as e:
            print(f"[cleanup_temp_match_log_error] {e}")
    except Exception as e:
        print(f"[compress_match_log_error] {e}")


def _decrypt_matches_payload(packet_bytes: bytes):
    """
    Match decrypt strategy:
    1) If payload is JSON and has actions: decrypt each action string.
    2) If payload is {"a": "..."}: decrypt one action string.
    3) Otherwise, try decrypting the whole payload as a single packet.
    """
    results = []
    text = packet_bytes.decode("utf-8", errors="ignore").strip()
    if not text:
        return results
    if text.startswith("{") or text.startswith("["):
        try:
            data_obj = json.loads(text)
            if isinstance(data_obj, dict) and "actions" in data_obj:
                actions = data_obj.get("actions")
                if isinstance(actions, list):
                    for act in actions:
                        if isinstance(act, str) and act:
                            one = decryptor.decrypt_packet(act.encode("utf-8"))
                            if one.get("ok"):
                                results.append(one)
                    return results
            if isinstance(data_obj, dict):
                one_action = data_obj.get("a")
                if isinstance(one_action, str) and one_action:
                    one = decryptor.decrypt_packet(one_action.encode("utf-8"))
                    if one.get("ok"):
                        results.append(one)
                    return results
        except Exception:
            pass
    if len(text) > 8:
        one = decryptor.decrypt_packet(packet_bytes)
        if one.get("ok"):
            results.append(one)
    return results


def disable_system_proxy():
    with _get_internet_settings_key() as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, "")
    _refresh_wininet_settings()


def download_mitm_cert(timeout_sec: int = 10):
    proxy_handler = urllib.request.ProxyHandler(
        {"http": f"http://{PROXY_SERVER}", "https": f"http://{PROXY_SERVER}"}
    )
    opener = urllib.request.build_opener(proxy_handler)
    req = urllib.request.Request("http://mitm.it/cert/pem")
    with opener.open(req, timeout=timeout_sec) as resp:
        return resp.read()


def _run_mitmdump_child(args):
    from mitmproxy.tools.main import mitmdump

    return mitmdump(args)


def _mitmdump_cmd(*args):
    if getattr(sys, "frozen", False):
        return [sys.executable, "--mitmdump-child", *args]
    return ["mitmdump", *args]


def ensure_mitmdump():
    try:
        subprocess.run(_mitmdump_cmd("--version"), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        raise RuntimeError(
            "未检测到随程序打包的 mitmdump，请确认构建环境已安装 mitmproxy 后重新打包：pip install mitmproxy"
        ) from exc


def start_mitmdump():
    cmd = _mitmdump_cmd(
        "-p", str(PROXY_PORT),
        "-s", str(ADDON_FILE),
        "--set", "block_global=false",
        "--allow-hosts", r"^kards\.live\.1939api\.com(:\d+)?$",
    )
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(BASE_DIR))


def install_cert_to_windows_root(cert_bytes: bytes):
    with tempfile.NamedTemporaryFile(prefix="mitmproxy-ca-", suffix=".pem", delete=False) as tmp:
        tmp.write(cert_bytes)
        tmp_path = Path(tmp.name)
    try:
        result = subprocess.run(
            ["certutil", "-user", "-addstore", "Root", str(tmp_path)],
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


def _mitm_ca_cert_path():
    return Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"


def _cert_bytes_to_der(cert_bytes: bytes):
    text = cert_bytes.decode("ascii", errors="ignore")
    match = re.search(r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----", text, re.S)
    if not match:
        return cert_bytes
    b64 = re.sub(r"\s+", "", match.group(1))
    return base64.b64decode(b64)


def remove_mitm_cert_from_windows_root():
    cert_path = _mitm_ca_cert_path()
    if not cert_path.is_file():
        return 1, f"未找到 mitmproxy 证书文件：{cert_path}"
    cert_bytes = cert_path.read_bytes()
    thumbprint = hashlib.sha1(_cert_bytes_to_der(cert_bytes)).hexdigest()
    result = subprocess.run(
        ["certutil", "-user", "-delstore", "Root", thumbprint],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        shell=False,
    )
    return result.returncode, result.stdout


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


def _version_key(v: Any):
    if not v:
        return ()
    return tuple(int(x) for x in re.findall(r"\d+", str(v)))


def _is_version_newer(remote_v: Any, local_v: Any):
    return _version_key(remote_v) > _version_key(local_v)


def _extract_version_info(payload: Any):
    if not isinstance(payload, dict):
        raise ValueError("invalid version response: expected object")
    data = payload.get("data")
    version_source = data if isinstance(data, dict) else payload
    remote_recorder_version = str(version_source.get("recorder_version") or "").strip()
    if not remote_recorder_version:
        raise ValueError("invalid version response: empty recorder_version")
    return {"recorder_version": remote_recorder_version}


def _make_http_request(url: str, accept: str):
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            "Accept": accept,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": "https://k-api.pandabot.com.cn/",
            "Connection": "keep-alive",
        },
    )


def _download_file(url: str, dst_path: Path, timeout_sec: int = 60):
    chunk_size = 65536

    def _progress_text(downloaded, total, bar_width=30):
        if total and total > 0:
            ratio = min(downloaded / total, 1)
            filled = int(bar_width * ratio)
            bar = "#" * filled + "-" * (bar_width - filled)
            return f"\r[{bar}] {ratio * 100:6.2f}% ({downloaded}/{total} bytes)"
        return f"\r{downloaded} bytes..."

    req = _make_http_request(url, accept="*/*")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        total_raw = resp.headers.get("Content-Length")
        total = int(total_raw) if total_raw and total_raw.isdigit() else None
        downloaded = 0
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        with open(dst_path, "wb") as f:
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                print(_progress_text(downloaded, total), end="", flush=True)
    print()


def _safe_image_filename(filename: Any) -> str:
    if not filename:
        return ""
    filename = os.path.basename(str(filename).replace("\\", "/"))
    if not filename.lower().endswith(".avif"):
        return ""
    if filename in frozenset({"..avif", ".avif"}):
        return ""
    return filename


def _download_missing_image_worker(filename: str):
    local_path = Path(IMAGE_DIR) / filename
    tmp_path = local_path.with_name(f"{local_path.name}.tmp")
    try:
        if local_path.is_file():
            return
        remote_url = f"{REMOTE_IMAGE_URL_PREFIX}/{urllib.parse.quote(filename)}"
        req = _make_http_request(remote_url, accept="image/avif,image/*,*/*")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(req, timeout=20) as resp:
            if getattr(resp, "status", 200) != 200:
                return
            data = resp.read(20 * 1024 * 1024 + 1)
        if not data or len(data) > 20 * 1024 * 1024:
            return
        tmp_path.write_bytes(data)
        tmp_path.replace(local_path)
        global ALL_IMAGE_INDEX
        ALL_IMAGE_INDEX = _build_all_image_index()
        print(f"[assets] downloaded missing image: {filename}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"[assets] failed to download image {filename}: {e}")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        with _image_download_lock:
            _image_download_inflight.discard(filename)


def _queue_missing_image_download(filename: Any):
    filename = _safe_image_filename(filename)
    if not filename:
        return "invalid"
    if (Path(IMAGE_DIR) / filename).is_file():
        return "exists"
    with _image_download_lock:
        if filename in _image_download_inflight:
            return "queued"
        _image_download_inflight.add(filename)
    threading.Thread(target=_download_missing_image_worker, args=(filename,), daemon=True).start()
    return "queued"


def _abort_startup_with_error(message: str):
    print(f"[startup_error] {message}")
    try:
        input("Press Enter to continue...")
    except Exception:
        pass
    return False


def _ensure_all_image_folder():
    global ALL_IMAGE_INDEX
    if os.path.isdir(IMAGE_DIR):
        return True
    zip_path = exe_dir / "all_image.zip"
    try:
        print(f"[assets] `all_image` not found, downloading from: {IMAGE_DOWNLOAD_URL}")
        _download_file(IMAGE_DOWNLOAD_URL, zip_path)
    except Exception as e:
        return _abort_startup_with_error(f"failed to download all_image.zip: {e}")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(path=exe_dir)
        zip_path.unlink(missing_ok=True)
    except Exception as e:
        try:
            zip_path.unlink(missing_ok=True)
        except Exception:
            pass
        return _abort_startup_with_error(f"failed to extract all_image.zip: {e}")
    if not os.path.isdir(IMAGE_DIR):
        return _abort_startup_with_error(f"all_image folder still missing after extraction: {IMAGE_DIR}")
    ALL_IMAGE_INDEX = _build_all_image_index()
    return True


def _check_and_update_before_start():
    try:
        req = _make_http_request(VERSION_API_URL, accept="application/json,*/*;q=0.8")
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception as e:
        print(f"[update_warning] version check failed, continuing current version: {e}")
        return True

    try:
        version_info = _extract_version_info(payload)
    except ValueError as e:
        print(f"[update_warning] {e}, continuing current version")
        return True

    remote_recorder_version = version_info["recorder_version"]
    need_recorder_update = _is_version_newer(remote_recorder_version, APP_VERSION)
    print(f"[update] recorder version: local {APP_VERSION}, remote {remote_recorder_version}")
    if not need_recorder_update:
        return True

    if not getattr(sys, "frozen", False):
        return _abort_startup_with_error(
            "newer recorder version is required, but self-update only works in packaged exe mode"
        )

    current_exe = Path(sys.executable).resolve()
    download_path = current_exe.with_name(f"{current_exe.stem}.new{current_exe.suffix}")
    try:
        if download_path.exists():
            download_path.unlink()
        print(f"[update] downloading new recorder from: {RECORDER_DOWNLOAD_URL}")
        _download_file(RECORDER_DOWNLOAD_URL, download_path, timeout_sec=60)
        _launch_self_replace(download_path, current_exe)
        print("[update] update downloaded, restarting recorder...")
        return False
    except Exception as e:
        try:
            download_path.unlink(missing_ok=True)
        except Exception:
            pass
        return _abort_startup_with_error(f"recorder self-update failed: {e}")


def _ps_single_quote(value: Any):
    return "'" + str(value).replace("'", "''") + "'"


def _launch_self_replace(new_exe_path: Path, current_exe_path: Path):
    backup_path = current_exe_path.with_suffix(current_exe_path.suffix + ".bak")
    script = f"""
$ErrorActionPreference = 'Stop'
$pidToWait = {os.getpid()}
$src = {_ps_single_quote(new_exe_path)}
$dst = {_ps_single_quote(current_exe_path)}
$backup = {_ps_single_quote(backup_path)}
for ($i = 0; $i -lt 120; $i++) {{
    $p = Get-Process -Id $pidToWait -ErrorAction SilentlyContinue
    if ($null -eq $p) {{ break }}
    Start-Sleep -Milliseconds 500
}}
for ($i = 0; $i -lt 30; $i++) {{
    try {{
        if (Test-Path -LiteralPath $backup) {{
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
        }}
        if (Test-Path -LiteralPath $dst) {{
            Move-Item -LiteralPath $dst -Destination $backup -Force
        }}
        Move-Item -LiteralPath $src -Destination $dst -Force
        Start-Process -FilePath $dst -WorkingDirectory (Split-Path -Parent $dst)
        if (Test-Path -LiteralPath $backup) {{
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
        }}
        exit 0
    }} catch {{
        Start-Sleep -Milliseconds 500
    }}
}}
if ((Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $dst)) {{
    Move-Item -LiteralPath $backup -Destination $dst -Force
}}
if (Test-Path -LiteralPath $dst) {{
    Start-Process -FilePath $dst -WorkingDirectory (Split-Path -Parent $dst)
}}
exit 1
""".strip()
    creationflags = 0
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags |= subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        cwd=str(exe_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def _mitmdump_is_running():
    return _mitmdump_proc is not None and _mitmdump_proc.poll() is None


def _start_listen():
    global _proxy_saved, _mitmdump_proc
    if _mitmdump_is_running():
        return True, "already running"
    ensure_dirs()
    ensure_mitmdump()
    if not _proxy_saved:
        save_current_proxy()
        _proxy_saved = True
    creationflags = 0
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    cmd = _mitmdump_cmd(
        "-p", str(PROXY_PORT),
        "-s", str(ADDON_FILE),
        "--set", "block_global=false",
        "--allow-hosts", r"^kards\.live\.1939api\.com(:\d+)?$",
    )
    _mitmdump_proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    time.sleep(2)
    set_system_proxy(PROXY_SERVER)
    try:
        cert_bytes = download_mitm_cert()
        code, output = install_cert_to_windows_root(cert_bytes)
        if code != 0:
            print(f"[cert] import failed:\n{output}")
    except Exception as exc:
        print(f"[cert] auto import failed, please visit http://mitm.it manually: {exc}")
    return True, f"started pid={_mitmdump_proc.pid}"


def _stop_listen(timeout_sec: float = 5.0):
    global _mitmdump_proc
    proc = _mitmdump_proc
    if proc is None or proc.poll() is not None:
        _mitmdump_proc = None
        try:
            disable_system_proxy()
        except Exception:
            pass
        return True, "not running"
    proc.terminate()
    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    _mitmdump_proc = None
    disable_system_proxy()
    return True, "stopped"


def process_data_async(item: Dict[str, Any]):
    global current_player_id, current_player_name_full, deck_list, now_hand_card_list
    global played_card_list, player_side, processed_play_action_keys, match_id
    global player_name_full

    def _cards_to_hand_entries(cards: Any) -> list:
        entries = []
        for card in cards or []:
            if isinstance(card, dict):
                cid = card.get("card_id")
                name = card.get("name")
                if cid is not None and name:
                    entries.append({"card_id": cid, "name": _card_display_slug(name)})
        return entries

    try:
        path = item.get("path", "").split("?")[0]
        type_ = item.get("type", "")
        if path == "/session":
            if type_ != "response":
                return "ok", 200
            body_b64 = item.get("body_b64")
            body_decoded_json = {}
            if body_b64:
                try:
                    decoded_bytes = base64.b64decode(body_b64)
                    body_decoded_str = decoded_bytes.decode("utf-8", errors="replace")
                    body_decoded_json = json.loads(body_decoded_str)
                except Exception as e:
                    body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
            session_entry = {
                "ts": item.get("ts", utc_now_iso_z()),
                "method": item.get("method"),
                "url": item.get("url"),
                "body_decoded": body_decoded_json,
            }
            captured_sessions.insert(0, session_entry)
            session_raw_data = body_decoded_json
            player_name = session_raw_data.get("player_name")
            player_tag = session_raw_data.get("player_tag")
            if player_name is None or player_tag is None:
                return None
            player_name_full = f"{player_name}#{player_tag}"
            current_player_id = session_raw_data.get("player_id")
            current_player_name_full = player_name_full
            if len(captured_sessions) > 50:
                captured_sessions.pop()
            return None

        if path == "/matches/v2/" and type_ == "response":
            body_decoded_json = {}
            deck_list = {}
            played_card_list = []
            processed_play_action_keys = set()
            body_b64 = item.get("body_b64")
            if body_b64:
                try:
                    decoded_bytes = base64.b64decode(body_b64)
                    body_decoded_str = decoded_bytes.decode("utf-8", errors="replace")
                    body_decoded_json = json.loads(body_decoded_str)
                except Exception as e:
                    body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
            match_and_starting_data = body_decoded_json.get("match_and_starting_data")
            if not match_and_starting_data:
                return None
            match = match_and_starting_data.get("match") or {}
            match_id = match.get("match_id")
            _append_json_array(_get_temp_match_log_path(match_id), {
                "received_at": item.get("ts", utc_now_iso_z()),
                "type": type_,
                "method": item.get("method"),
                "url": item.get("url"),
                "path": path,
                "player_id": current_player_id,
                "player_name": current_player_name_full,
                "player_side": player_side,
                "body_decoded_json": body_decoded_json,
            })
            action_player_id = match.get("action_player_id")
            action_side = match.get("action_side")
            player_side = action_side if action_player_id == current_player_id else (
                "right" if action_side == "left" else "left" if action_side == "right" else None
            )
            starting_data = match_and_starting_data.get("starting_data")
            is_ai_match = starting_data.get("is_ai_match", False) if starting_data else False
            _ = is_ai_match
            if player_side == "left":
                starting_hand_left = starting_data.get("starting_hand_left") if starting_data else None
                now_hand_card_list = _cards_to_hand_entries(starting_hand_left)
            elif player_side == "right":
                starting_hand_right = starting_data.get("starting_hand_right") if starting_data else None
                now_hand_card_list = _cards_to_hand_entries(starting_hand_right)
            return None

        if re.fullmatch(r"/matches/v2/\d+/mulligan", path):
            body_decoded_json = {}
            match_id = path.split("/")[-2]
            body_b64 = item.get("body_b64")
            if body_b64:
                try:
                    decoded_bytes = base64.b64decode(body_b64)
                    body_decoded_str = decoded_bytes.decode("utf-8", errors="replace")
                    body_decoded_json = json.loads(body_decoded_str)
                except Exception as e:
                    body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
            _append_json_array(_get_temp_match_log_path(match_id), {
                "received_at": item.get("ts", utc_now_iso_z()),
                "type": type_,
                "method": item.get("method"),
                "url": item.get("url"),
                "path": path,
                "player_id": current_player_id,
                "player_name": current_player_name_full,
                "player_side": player_side,
                "body_decoded_json": body_decoded_json,
            })
            if type_ == "request":
                discarded_card_ids = body_decoded_json.get("discarded_card_ids") or []
                discarded_set = set(discarded_card_ids)
                now_hand_card_list = [
                    card for card in now_hand_card_list
                    if isinstance(card, dict) and card.get("card_id") not in discarded_set
                ]
                return None
            if type_ == "response":
                replacement_cards = body_decoded_json.get("replacement_cards") or []
                replacement_entries = _cards_to_hand_entries(replacement_cards)
                now_hand_card_list.extend(replacement_entries)
                deck_list = {}
                deck_l = body_decoded_json.get("deck") or []
                for card in deck_l:
                    if not isinstance(card, dict):
                        continue
                    card_id = card.get("card_id")
                    name = card.get("name", "")
                    card_id_int = _coerce_int(card_id)
                    if card_id_int is None or not name:
                        continue
                    deck_list[card_id_int] = _card_display_slug(name)
                return None

        if re.fullmatch(r"/matches/v2/\d+/actions", path):
            body_b64 = item.get("body_b64")
            match_id = path.split("/")[-2]
            if not body_b64:
                return None
            packet_bytes = base64.b64decode(body_b64)
            results = _decrypt_matches_payload(packet_bytes)
            for result in results:
                decrypted_payload = result.get("decrypted_text")
                try:
                    decrypted_payload = json.loads(decrypted_payload) if isinstance(decrypted_payload, str) else decrypted_payload
                except Exception:
                    pass
                if not isinstance(decrypted_payload, dict):
                    continue
                action_type = decrypted_payload.get("action_type", None)
                _append_json_array(_get_temp_match_log_path(match_id), {
                    "received_at": item.get("ts", utc_now_iso_z()),
                    "type": type_,
                    "url": item.get("url"),
                    "player_id": current_player_id,
                    "player_name": current_player_name_full,
                    "player_side": player_side,
                    "action_id": result.get("action_id"),
                    "data_length": result.get("data_length"),
                    "decrypted_data": decrypted_payload,
                    "raw_packet_sha256": result.get("raw_packet_sha256"),
                })
                if action_type == "PC":
                    action_data = decrypted_payload.get("action_data") or {}
                    action_player_id = decrypted_payload.get("player_id")
                    if action_player_id == current_player_id:
                        played_card_id = _coerce_int(action_data.get("0"))
                        action_key = (match_id, action_player_id, played_card_id)
                        if played_card_id is not None and action_key not in processed_play_action_keys:
                            processed_play_action_keys.add(action_key)
                            removed_card = _remove_card_from_hand(played_card_id)
                            if removed_card is None:
                                removed_card = _remove_card_from_deck(played_card_id)
                            _record_played_card(played_card_id, removed_card)
                if type_ == "response" and action_type == "ActionEndMatch":
                    action_data = decrypted_payload.get("action_data") or {}
                    winner_side = action_data.get("winner_side") or None
                    if winner_side and winner_side == player_side:
                        win = True
                    else:
                        win = False
                    end_player_id = current_player_id
                    end_player_name = current_player_name_full
                    end_player_side = player_side
                    temp_match_file = _get_temp_match_log_path(match_id)
                    compressed_output_file = os.path.join("logs", f"{match_id}.json")
                    deck_list = {}
                    now_hand_card_list = []
                    played_card_list = []
                    processed_play_action_keys = set()
                    _append_json_array(temp_match_file, {
                        "received_at": item.get("ts", utc_now_iso_z()),
                        "type": type_,
                        "player_id": end_player_id,
                        "player_name": end_player_name,
                        "player_side": end_player_side,
                        "win": win,
                    })
                    multiprocessing.Process(
                        target=_compress_and_save_match_log,
                        args=(temp_match_file, compressed_output_file, end_player_id, end_player_name, end_player_side, win),
                    ).start()
            return None
    except Exception as e:
        print(f"[Error] {e}")


def _ingest_worker_loop():
    while True:
        item = _ingest_queue.get()
        if item is None:
            _ingest_queue.task_done()
            break
        try:
            process_data_async(item)
        except Exception as e:
            print(f"[ingest_worker_error] {e}")
        finally:
            _ingest_queue.task_done()


def _ensure_ingest_worker_started():
    global _ingest_worker_started
    if _ingest_worker_started:
        return
    with _ingest_worker_lock:
        if _ingest_worker_started:
            return
        threading.Thread(target=_ingest_worker_loop, daemon=True, name="kards-ingest-worker").start()
        _ingest_worker_started = True


def _enqueue_ingest_item(item: dict):
    global _ingest_dropped_count
    _ensure_ingest_worker_started()
    try:
        _ingest_queue.put_nowait(item)
        return True
    except queue.Full:
        try:
            _ingest_queue.get_nowait()
            _ingest_queue.task_done()
            _ingest_dropped_count += 1
            _ingest_queue.put_nowait(item)
            return True
        except Exception as e:
            _ingest_dropped_count += 1
            print(f"[ingest_queue_full] dropped payload: {e}")
            return False


def _stop_ingest_worker():
    if not _ingest_worker_started:
        return
    try:
        _ingest_queue.put_nowait(None)
    except queue.Full:
        try:
            _ingest_queue.get_nowait()
            _ingest_queue.task_done()
            _ingest_queue.put_nowait(None)
        except Exception:
            pass


@app.route("/ingest", methods=["POST"])
def ingest():
    item = request.get_json(silent=True)
    if not item:
        return "ok", 200
    _enqueue_ingest_item(item)
    return "ok", 200


@app.route("/api/sessions", methods=["GET"])
def api_sessions():
    return jsonify(captured_sessions)


@app.route("/api/clear", methods=["POST"])
def api_clear():
    captured_sessions.clear()
    return "ok", 200


@app.route("/api/current_state", methods=["GET"])
def api_current_state():
    safe_deck = {str(k): v for k, v in _combined_known_cards().items() if k is not None}
    deck_cards = [_card_state_entry(card_id, name) for card_id, name in safe_deck.items()]
    played_cards = [
        _card_state_entry(card.get("card_id"), card.get("name"))
        for card in played_card_list
        if isinstance(card, dict)
    ]
    return jsonify({
        "current_player_id": current_player_id,
        "player_name_full": current_player_name_full,
        "deck_list": safe_deck,
        "deck_cards": deck_cards,
        "now_hand_card_list": [],
        "played_card_list": played_cards,
    })


@app.route("/api/download_image", methods=["POST"])
def api_download_image():
    data = request.get_json(silent=True) or {}
    filename = _safe_image_filename(data.get("filename"))
    if not filename:
        return jsonify({"ok": False, "status": "invalid"}), 400
    status = _queue_missing_image_download(filename)
    return jsonify({"ok": status != "invalid", "status": status, "filename": filename})


@app.route("/all_image/<path:filename>", methods=["GET"])
def all_image(filename):
    image_dir = IMAGE_DIR
    requested_basename = os.path.basename(filename)
    requested_path = os.path.join(image_dir, requested_basename)
    if os.path.isfile(requested_path):
        return send_from_directory(image_dir, requested_basename)
    requested_stem = os.path.splitext(requested_basename)[0]
    requested_norm = _normalize_slug(requested_stem)
    if not requested_norm or not ALL_IMAGE_INDEX:
        abort(404)
    scored = []
    for cand_norm_stem, cand_filename in ALL_IMAGE_INDEX:
        ratio = difflib.SequenceMatcher(None, requested_norm, cand_norm_stem).ratio()
        scored.append((ratio, cand_filename))
    scored.sort(key=lambda x: x[0], reverse=True)
    best_ratio, best_filename = scored[0]
    if best_ratio < 0.7:
        abort(404)
    return send_from_directory(image_dir, best_filename)


@app.route("/")
def index():
    return render_template("index.html", app_version=APP_VERSION, card_filter_options=CARD_FILTER_OPTIONS)


@app.route("/api/listen_status", methods=["GET"])
def api_listen_status():
    with _mitm_lock:
        return jsonify({
            "listening": _mitmdump_is_running(),
            "pid": _mitmdump_proc.pid if _mitmdump_proc else None,
            "proxy_warning_acknowledged": _proxy_warning_acknowledged,
            "ingest_queue_size": _ingest_queue.qsize(),
            "ingest_dropped_count": _ingest_dropped_count,
        })


@app.route("/api/toggle_listen", methods=["POST"])
def api_toggle_listen():
    global _proxy_warning_acknowledged
    data = request.json or {}
    enabled = bool(data.get("enabled", False))
    with _mitm_lock:
        try:
            if enabled:
                if not _proxy_warning_acknowledged:
                    if not bool(data.get("proxy_warning_acknowledged", False)):
                        return jsonify({"ok": False, "message": "开启代理前需要先确认风险提示。"}), 400
                    _proxy_warning_acknowledged = True
                ok, msg = _start_listen()
            else:
                ok, msg = _stop_listen()
            return jsonify({"ok": ok, "message": msg, "listening": _mitmdump_is_running()})
        except Exception as e:
            return jsonify({"ok": False, "message": str(e), "listening": _mitmdump_is_running()}), 500


@app.route("/api/remove_proxy_cert", methods=["POST"])
def api_remove_proxy_cert():
    with _mitm_lock:
        ok, msg = _stop_listen()
        if not ok:
            return jsonify({"ok": False, "message": msg}), 500
        code, output = remove_mitm_cert_from_windows_root()
        return jsonify({"ok": code == 0, "code": code, "output": output})


def _open_browser_on_start():
    time.sleep(1)
    try:
        time.sleep(15)
        webbrowser.open(f"http://127.0.0.1:{RECEIVER_PORT}/")
    except Exception:
        pass


def _shutdown_everything():
    _stop_ingest_worker()
    with _mitm_lock:
        try:
            if _mitmdump_is_running():
                _stop_listen()
            else:
                disable_system_proxy()
        except Exception:
            pass


def combined_main():
    if not _check_and_update_before_start():
        return
    if not _ensure_all_image_folder():
        return
    ensure_dirs()
    atexit.register(_shutdown_everything)
    _ensure_ingest_worker_started()
    threading.Thread(target=_open_browser_on_start, daemon=True).start()
    with _mitm_lock:
        try:
            disable_system_proxy()
        except Exception:
            pass
    url = f"http://127.0.0.1:{RECEIVER_PORT}/"
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]请等待 WebUI 启动: {url}")
    app.run(host=RECEIVER_HOST, port=RECEIVER_PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if len(sys.argv) > 1 and sys.argv[1] == "--mitmdump-child":
        raise SystemExit(_run_mitmdump_child(sys.argv[2:]))
    combined_main()
