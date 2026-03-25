# KARDS Recorder WebUI（流量监控记牌器）

该项目通过 `mitmproxy/mitmdump` 透明代理抓取 `kards.live.1939api.com` 的 HTTPS 流量，并将关键接口响应转发到本地 Flask WebUI，从而展示：

- 当前玩家信息（玩家名/ID）
- 初始手牌（从匹配数据中解析并映射卡名）
- 卡堆/牌库（从后续接口的 `deck` 数据生成）
- 相关会话记录（用于调试）

WebUI 会从 `all_image/<cardName>.avif` 加载卡牌图片（cardName 由 `en_cards.json` 映射并做了规范化）。

## 环境要求

- Windows（项目里包含 WinINET/注册表代理设置逻辑）
- Python 3.x
- 需要管理员权限的可能性：
  - 安装/导入 mitmproxy 证书（这里会尝试导入“当前用户 Root 证书存储”，失败则需要手动安装）

## 安装依赖

在项目目录下执行：

```bash
pip install flask requests mitmproxy
```

## 启动步骤

### 1）启动 WebUI（Flask）

```bash
python main.py
```

启动后监听：

- `http://127.0.0.1:44556/`

前端页面会每 2 秒轮询一次：

- `GET /api/current_state`

### 2）启动抓包转发（mitmdump）

```bash
python decryptor.py
```

该脚本会：

- 启动本机代理：`127.0.0.1:8080`
- 设置系统代理并开始运行 `mitmdump`
- 下载并尝试导入 mitmproxy 证书（失败则提示手动安装）
- 透明转发 `kards.live.1939api.com` 流量，并把解析后的内容转发到：
  - `http://127.0.0.1:44556/ingest`

按 `Ctrl+C` 结束后会自动恢复系统代理。

### 3）打开页面查看

用浏览器打开：

- `http://127.0.0.1:44556/`

当你开始游戏并产生匹配/对局相关请求后，页面会更新“玩家信息 / 初始手牌 / 卡堆”。

## 关键接口说明

### `POST /ingest`

接收抓包上报的数据（由 `_mitm_addon.py` 转发）。请求体是 JSON，结构类似：

```json
{
  "ts": "2026-03-25T12:34:56.789Z",
  "type": "request|response",
  "method": "GET/POST/...",
  "scheme": "https",
  "host": "kards.live.1939api.com",
  "port": 443,
  "path": "/session",
  "url": "https://kards.live.1939api.com/...",
  "headers": { "..." : "..." },
  "body_b64": "base64..."
}
```

`main.py` 的处理要点：

- 只放行以下路径（其余忽略）：
  - `path == "/session"`：仅处理 `type == "response"`
  - `path == "/matches/v2/"`：仅处理 `type == "response"`
  - `path` 满足正则：`/matches/v2/\d+/mulligan`（区分 `type`）
- `body_b64` 会被 base64 解码为 UTF-8 JSON（解析失败会记录为错误信息，但不阻断服务）

### Web 数据接口（给前端）

- `GET /api/current_state`

返回当前状态：

```json
{
  "current_player_id": "...",
  "player_name_full": "name#tag",
  "starting_hand_card_list": { "cardId": "cardNameSlug", "..." : "..." },
  "deck_list": { "0": "cardNameSlug", "1": "cardNameSlug" }
}
```

- `GET /api/sessions`

返回最多最近 50 条抓到的 `/session` 响应会话记录。

- `POST /api/clear`

清空 `captured_sessions`。

### 图片接口

- `GET /all_image/<filename>`

前端会把 `cardNameSlug` 拼成 `<cardNameSlug>.avif` 并加载。

## 卡名映射逻辑（`en_cards.json`）

`main.py` 会读取 `en_cards.json` 中所有键名以 `"_title"` 结尾的条目，构建映射表 `CARD_TITLE_MAP`。

当解析到手牌/牌库卡片时，会优先用 `*_title` 的映射名作为展示名，并进行以下规范化：

- 把空格替换为 `_`
- 统一转小写
- 例如：生成 `some_card_title.avif` 形式的文件名（前提是 `all_image/` 里确实有对应 `.avif` 文件）
- 图片按照模糊搜索 匹配度：70%
- 图片请前往q群 652675387 群文件夹kards记牌器中获取

## 常见问题

1. `mitmdump` 未安装
   - 按提示先安装：`pip install mitmproxy`

2. 页面更新不出来
   - 确认 WebUI 已启动（`main.py` 正在监听 44556）
   - 确认 `decryptor.py` 正在运行（mitmdump 转发中）
   - 浏览器可打开开发者工具查看是否能请求 `/api/current_state`

3. 证书自动导入失败
   - 脚本会提示手动访问 `http://mitm.it` 安装证书

4. 端口被占用
   - 需要同步修改：
     - `main.py` 中的 `RECEIVER_PORT`
     - `decryptor.py` 中的 `FORWARD_ENDPOINT`
     - （可选）`templates/index.html` 中展示的端口文案

## 免责声明

1. 本项目仅用于交流学习使用，请勿用于非法用途

2. 本项目暂不清楚是否会触发封号，请使用小号测试使用

3. 本项目仅开源测试版

