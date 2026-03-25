"""
Kards 解密方法：https://github.com/Xuewu-awa/kards-packet-decryptor
"""


import base64
import hashlib
import json
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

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

        header = packet_str[:8]
        if not re.fullmatch(r"\d{8}", header):
            return {"ok": False, "error": "invalid packet header"}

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

        result = {
            "ok": True,
            "action_id": action_id_int,
            "data_length": data_length,
            "decrypted_text": decrypted_text,
            "raw_packet_sha256": hashlib.sha256(packet_data).hexdigest()[:12],
        }
        return result

if __name__ == "__main__":
    KardsDecryptor()
