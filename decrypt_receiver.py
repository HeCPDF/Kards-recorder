"""
kards 解密方法 https://github.com/Xuewu-awa/kards-packet-decryptor
"""


import base64
import hashlib
import json
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


WORK_DIR = Path(__file__).resolve().parent
LOG_DIR = WORK_DIR / "logs"
RAW_FORWARD_LOG = LOG_DIR / "forwarded_raw.jsonl"
DECRYPTED_LOG = LOG_DIR / "decrypted_data.jsonl"

RECEIVER_HOST = "127.0.0.1"
RECEIVER_PORT = 44556
DECRYPT_TYPE = "response"

# Only decrypt payloads from selected API routes.
DECRYPT_PATH_PATTERNS = (
    re.compile(r"^/matches/v2(?:/\d+)?/?$"),
)


class KardsDecryptor:
    SALT_LEN = [
        47, 53, 73, 55, 61, 103, 47, 103, 33, 45, 73, 37, 97, 71, 39, 71, 31, 61, 83, 101,
        53, 97, 79, 75, 37, 31, 33, 69, 43, 63, 39, 43, 79, 55, 49, 73, 83, 67, 59, 69,
        103, 39, 47, 37, 41, 71, 89, 55, 49, 45, 33, 45, 69, 49, 43, 53, 59, 31, 59, 101,
        61, 41, 79, 75, 83, 89, 75, 67, 41, 89, 63, 101, 67, 63, 97
    ]

    def decrypt_packet(self, packet_data: bytes) -> dict:
        packet_str = packet_data.decode("utf-8", errors="ignore")
        if len(packet_str) < 8:
            return {"ok": False, "error": "packet too short"}

        table_index = int(packet_str[:2])
        data_length = int(packet_str[2:8])
        if table_index >= len(self.SALT_LEN):
            return {"ok": False, "error": "invalid index"}

        key_length = self.SALT_LEN[table_index]
        body = packet_str[8:]
        action_id_encoded = body[0:4]
        key = body[4:4 + key_length]
        ciphertext_encoded = body[4 + key_length:]

        action_id_bytes = base64.b64decode(action_id_encoded + "==")
        key_bytes = key.encode("utf-8")
        try:
            ciphertext = base64.b64decode(ciphertext_encoded)
        except Exception:
            padding = 4 - (len(ciphertext_encoded) % 4)
            ciphertext = base64.b64decode(ciphertext_encoded + "=" * (padding % 4))

        ah = action_id_bytes[0] ^ key_bytes[0]
        am = action_id_bytes[1] ^ key_bytes[1 % key_length]
        al = action_id_bytes[2] ^ key_bytes[2 % key_length]
        action_id_int = (ah << 16) | (am << 8) | al

        out_len = min(len(ciphertext), data_length)
        decrypted_data = bytearray(out_len)
        for i in range(out_len):
            decrypted_data[i] = ciphertext[i] ^ key_bytes[i % key_length]

        decrypted_bytes = bytes(decrypted_data)
        decrypted_text = decrypted_bytes.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(decrypted_text)
            decrypted_text = json.dumps(parsed, ensure_ascii=False)
        except Exception:
            pass

        return {
            "ok": True,
            "action_id": action_id_int,
            "data_length": data_length,
            "decrypted_text": decrypted_text,
            "raw_packet_sha256": hashlib.sha256(packet_data).hexdigest()[:12],
        }


def _append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _normalize_path(path: str) -> str:
    path = (path or "/").strip()
    path = re.sub(r"/{2,}", "/", path)
    if not path.startswith("/"):
        path = "/" + path
    return path


def _extract_path(item: dict) -> str:
    raw_url = item.get("url")
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            return _normalize_path(urlparse(raw_url).path)
        except Exception:
            pass
            
    raw_path = item.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        clean_path = raw_path.split('?')[0]
        return _normalize_path(clean_path)
    return "/"

def _should_decrypt(item: dict) -> bool:
    if item.get("type") != DECRYPT_TYPE:
        return False
    path = _extract_path(item)
    return any(pattern.fullmatch(path) for pattern in DECRYPT_PATH_PATTERNS)


def _print_received(item: dict) -> None:
    path = _extract_path(item)
    body_len = len(item.get("body_b64") or "")
    print(
        f"[recv] type={item.get('type')} method={item.get('method')} "
        f"path={path} url={item.get('url')} body_b64_len={body_len}",
        flush=True,
    )


def _print_decrypted(item: dict, result: dict) -> None:
    print(
        f"[decrypted] path={_extract_path(item)} action_id={result.get('action_id')} "
        f"data_length={result.get('data_length')} sha={result.get('raw_packet_sha256')}",
        flush=True,
    )
    print(result.get("decrypted_text") or "", flush=True)


class ReceiverHandler(BaseHTTPRequestHandler):
    decryptor = KardsDecryptor()

    def do_POST(self):
        if self.path != "/ingest":
            self.send_response(404)
            self.end_headers()
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length)
            item = json.loads(raw.decode("utf-8"))
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        item["received_at"] = datetime.utcnow().isoformat() + "Z"
        _append_jsonl(RAW_FORWARD_LOG, item)
        _print_received(item)

        body_b64 = item.get("body_b64")
        if _should_decrypt(item) and isinstance(body_b64, str) and body_b64:
            try:
                packet_bytes = base64.b64decode(body_b64)
                result = self.decryptor.decrypt_packet(packet_bytes)
                if result.get("ok"):
                    _print_decrypted(item, result)
                    _append_jsonl(
                        DECRYPTED_LOG,
                        {
                            "received_at": item["received_at"],
                            "type": item.get("type"),
                            "url": item.get("url"),
                            "action_id": result.get("action_id"),
                            "data_length": result.get("data_length"),
                            "decrypted_text": result.get("decrypted_text"),
                            "raw_packet_sha256": result.get("raw_packet_sha256"),
                        },
                    )
            except Exception:
                # Keep receiver resilient; always ack ingest.
                pass

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, fmt, *args):
        return


def main():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((RECEIVER_HOST, RECEIVER_PORT), ReceiverHandler)
    print(f"[{datetime.now()}] decrypt receiver listening on http://{RECEIVER_HOST}:{RECEIVER_PORT}/ingest")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print(f"[{datetime.now()}] decrypt receiver stopped")


if __name__ == "__main__":
    main()
