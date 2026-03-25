import base64
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
import difflib
from flask import Flask, request, jsonify, render_template, send_from_directory, abort
from utils import KardsDecryptor
import threading

# ==========================================
# 解决 PyInstaller 打包后找不到 templates 文件夹的问题
# ==========================================
if getattr(sys, 'frozen', False):
    template_folder = os.path.join(sys._MEIPASS, 'templates')
    image_folder = os.path.join(sys._MEIPASS, 'all_image')
else:
    template_folder = 'templates'
    image_folder = os.path.join(os.path.dirname(__file__), 'all_image')

app = Flask(__name__, template_folder=template_folder)

log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

RECEIVER_HOST = "0.0.0.0"
RECEIVER_PORT = 44556
captured_sessions = []
current_player_id = None
current_player_name_full = "N/A"
starting_hand_card_list = {}
deck_list = {}
decryptor = KardsDecryptor()

def _normalize_slug(s: str) -> str:
    """Normalize card slugs for fuzzy matching."""
    if s is None:
        return ""
    s = str(s).lower().strip()
    s = s.replace(" ", "_").replace("-", "_")
    # Keep underscores and ASCII letters/digits only.
    s = re.sub(r"[^a-z0-9_]", "", s)
    return s


def _build_all_image_index():
    """Pre-scan available image filenames for fast fuzzy lookup."""
    index = []  # list of (normalized_stem, filename)
    try:
        if os.path.isdir(image_folder):
            for fn in os.listdir(image_folder):
                if fn.lower().endswith(".avif"):
                    stem = os.path.splitext(fn)[0]
                    index.append((_normalize_slug(stem), fn))
    except Exception as e:
        print(f"[Warning] Failed to build all_image index: {e}")
    # Deterministic ordering for tie-breaking.
    index.sort(key=lambda x: x[1].lower())
    return index


ALL_IMAGE_INDEX = _build_all_image_index()

def utc_now_iso_z() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")

def load_card_title_map():
    en_cards_path = os.path.join(os.path.dirname(__file__), 'en_cards.json')
    with open(en_cards_path, 'r', encoding='utf-8') as f:
        cards_by_country = json.load(f)

    title_map = {}
    for country_cards in cards_by_country.values():
        if isinstance(country_cards, dict):
            for key, value in country_cards.items():
                if key.endswith('_title'):
                    title_map[key] = value
    return title_map
CARD_TITLE_MAP = load_card_title_map()


# ==========================================
# 处理逻辑
# ==========================================
def process_data_async(item):
    global current_player_id
    global current_player_name_full
    global starting_hand_card_list
    global deck_list
    try:
        path = item.get('path', '').split('?')[0]
        type_ = item.get('type', '')
        # 仅放行 /session 接口
        if path == '/session':
            if type_ != 'response':
                return "ok", 200
            body_b64 = item.get('body_b64')
            # print('body_b64',body_b64)
            body_decoded_json = {}
            if body_b64:
                try:
                    decoded_bytes = base64.b64decode(body_b64)
                    body_decoded_str = decoded_bytes.decode('utf-8', errors='replace')
                    body_decoded_json = json.loads(body_decoded_str)
                except Exception as e:
                    body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
            session_entry = {
                "ts": item.get('ts', utc_now_iso_z()),
                "method": item.get('method'),
                "url": item.get('url'),
                "body_decoded": body_decoded_json
            }
            
            captured_sessions.insert(0, session_entry)
            session_raw_data = body_decoded_json
            
            player_name = session_raw_data['player_name']
            # tag
            player_tag = session_raw_data['player_tag']
            # 全名
            player_name_full = player_name + '#' + str(player_tag)

            current_player_id = session_raw_data['player_id']
            current_player_name_full = player_name_full
            print('current_player_id',current_player_id)
            print('player_name_full',player_name_full)

            if len(captured_sessions) > 50:
                captured_sessions.pop()

        elif path == '/matches/v2/':
            if type_ == 'response':
                body_b64 = item.get('body_b64')
                body_decoded_json = {}
                starting_hand_card_list = {}
                deck_list = {}
                
                if body_b64:
                    try:
                        decoded_bytes = base64.b64decode(body_b64)
                        body_decoded_str = decoded_bytes.decode('utf-8', errors='replace')
                        body_decoded_json = json.loads(body_decoded_str)
                    except Exception as e:
                        body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
                match_and_starting_data = body_decoded_json.get('match_and_starting_data', None)
                if not match_and_starting_data:
                    pass


                match = match_and_starting_data.get('match', None) or {}
                print('match',match)
                action_player_id = match.get('action_player_id', None)
                action_side = match.get('action_side', None)
                player_side = action_side if action_player_id == current_player_id else ('right' if action_side == 'left' else 'left' if action_side == 'right' else None)
                starting_data = match_and_starting_data.get('starting_data', None)
                is_ai_match = starting_data.get('is_ai_match', False) if starting_data else False


                starting_hand_card_list = {}
                if player_side == 'left':
                    starting_hand_left = starting_data.get('starting_hand_left', None)
                    for card in starting_hand_left:
                        new_card_name = card.get('name', None) + '_title'
                        starting_hand_card_list[card.get('card_id', None)] = CARD_TITLE_MAP.get(new_card_name, card.get('name', None)).replace(' ', '_').lower()
                else:
                    starting_hand_right = starting_data.get('starting_hand_right', None)
                    for card in starting_hand_right:
                        new_card_name = card.get('name', None) + '_title'
                        starting_hand_card_list[card.get('card_id', None)] = CARD_TITLE_MAP.get(new_card_name, card.get('name', None)).replace(' ', '_').lower()

                print('starting_hand_card_list',starting_hand_card_list)
        
        elif re.fullmatch(r'/matches/v2/\d+/mulligan', path):
            body_b64 = item.get('body_b64')
            body_decoded_json = {}
        
            if body_b64:
                try:
                    decoded_bytes = base64.b64decode(body_b64)
                    body_decoded_str = decoded_bytes.decode('utf-8', errors='replace')
                    body_decoded_json = json.loads(body_decoded_str)
                except Exception as e:
                    body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}


            if type_ == 'response':
                body_b64 = item.get('body_b64')
                body_decoded_json = {}
                if body_b64:
                    try:
                        decoded_bytes = base64.b64decode(body_b64)
                        body_decoded_str = decoded_bytes.decode('utf-8', errors='replace')
                        body_decoded_json = json.loads(body_decoded_str)
                    except Exception as e:
                        body_decoded_json = {"error": "JSON解析失败", "raw": str(e)}
                replacement_cards = body_decoded_json.get('replacement_cards') or []
                for card in replacement_cards:
                    starting_hand_card_list[card.get('card_id', None)] = CARD_TITLE_MAP.get(card.get('name', None) + '_title', card.get('name', None)).replace(' ', '_').lower()
                print('starting_hand_card_list',starting_hand_card_list)

                deck_list = {}
                # {"deck": [{"card_id": 16, "is_gold": false, "location": "deck_left", "location_number": 0, "name": "card_unit_84th_infantry"}, {"card_id": 36, "is_gold": false, "location": "deck_left", "location_number": 1, "name": "card_event_reserves"}, {"card_id": 17, "is_gold": false, "location": "deck_left", "location_number": 2, "name": "card_unit_i_16_ishak"}]}
                deck_l = body_decoded_json.get('deck', None) or []
                # 让 deck_list 的插入顺序与 location_number 一致，便于直接 print 时按序显示
                for card in sorted(
                    deck_l,
                    key=lambda c: (c.get('location_number', None) is None, c.get('location_number', 0))
                ):
                    deck_list[card.get('location_number', None)] = CARD_TITLE_MAP.get(card.get('name', None) + '_title', card.get('name', None)).replace(' ', '_').lower()
                print('deck_list',deck_list)
            else:
                discarded_card_ids = body_decoded_json.get('discarded_card_ids') or []
                for card_id in discarded_card_ids:
                    starting_hand_card_list.pop(card_id, None)
                print('starting_hand_card_list',starting_hand_card_list)
    except Exception as e:
        print(f"[Error] {e}")


# ==========================================
# 路由逻辑
# ==========================================
@app.route('/ingest', methods=['POST'])
def ingest():
    item = request.json
    if not item:
        return "ok", 200

    # 核心改进：开启一个“守护线程”处理数据，主线程立即给游戏回 200
    threading.Thread(target=process_data_async, args=(item,), daemon=True).start()
    
    return "ok", 200

@app.route('/api/sessions', methods=['GET'])
def api_sessions():
    return jsonify(captured_sessions)

@app.route('/api/clear', methods=['POST'])
def api_clear():
    captured_sessions.clear()
    return "ok", 200

@app.route('/api/current_state', methods=['GET'])
def api_current_state():
    return jsonify({
        "current_player_id": current_player_id,
        "player_name_full": current_player_name_full,
        "starting_hand_card_list": starting_hand_card_list,
        "deck_list": deck_list
    })

@app.route('/all_image/<path:filename>', methods=['GET'])
def all_image(filename):
    # 1) Fast path: exact match.
    image_dir = image_folder
    requested_basename = os.path.basename(filename)
    requested_path = os.path.join(image_dir, requested_basename)
    if os.path.isfile(requested_path):
        return send_from_directory(image_dir, requested_basename)

    # 2) Fuzzy match by similarity (>= 70%), return the first best candidate.
    requested_stem = os.path.splitext(requested_basename)[0]
    requested_norm = _normalize_slug(requested_stem)
    if not requested_norm or not ALL_IMAGE_INDEX:
        abort(404)

    # Compute similarity ratio using Python's standard library.
    # Note: we only compare stems (without extension).
    scored = []
    for cand_norm_stem, cand_filename in ALL_IMAGE_INDEX:
        ratio = difflib.SequenceMatcher(None, requested_norm, cand_norm_stem).ratio()
        scored.append((ratio, cand_filename))
    scored.sort(key=lambda x: x[0], reverse=True)

    best_ratio, best_filename = scored[0]
    if best_ratio < 0.7:
        abort(404)

    return send_from_directory(image_dir, best_filename)

@app.route('/')
def index():
    return render_template('index.html')

def start_flask_server():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] WebUI 启动，访问: http://{RECEIVER_HOST}:{RECEIVER_PORT}")
    app.run(host=RECEIVER_HOST, port=RECEIVER_PORT, debug=False, use_reloader=False)

if __name__ == "__main__":
    start_flask_server()