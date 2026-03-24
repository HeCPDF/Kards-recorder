# Kards Recorder

适用于游戏 KARDS 的流量抓取与解密工具，主要用于本地记录对局相关接口数据。

## 功能说明

- 启动本地 `mitmdump` 代理，监听 KARDS 目标域名流量（`kards.live.1939api.com`）。
- 自动设置并在退出时恢复 Windows 系统代理。
- 尝试自动下载并导入 mitm 证书到当前用户 Root 证书存储。
- 将目标请求/响应内容转发到本地接收器（`http://127.0.0.1:44556/ingest`）。
- 对指定接口（当前为 `/matches/v2`）的响应包进行解密并落盘。

## 运行环境

- Windows（脚本使用了系统代理注册表与 `certutil`）。
- Python 3.9+（推荐）。
- 依赖：`mitmproxy`。

安装依赖：

```bash
pip install mitmproxy
```

## 快速开始

建议使用两个终端：

1. 启动解密接收器：

```bash
python decrypt_receiver.py
```

2. 启动代理与转发：

```bash
python decryptor.py
```

3. 启动/进入游戏，产生对局流量。

4. 停止时在代理终端按 `Ctrl+C`，脚本会尝试恢复系统代理。

## 日志文件

日志默认输出到项目目录下的 `logs/`：

- `logs/mitmdump.log`：mitmdump 运行日志。
- `logs/forwarded_raw.jsonl`：接收器收到的原始转发数据。
- `logs/decrypted_data.jsonl`：解密后的业务数据。
- `logs/kards.live.1939api.com.jsonl`：目标域名流量记录（由 addon 输出）。

## 注意事项

- 本项目会修改系统代理；异常退出可能导致代理未自动恢复，必要时请手动关闭系统代理。
- 证书自动导入可能因权限或系统策略失败，可手动访问 [http://mitm.it](http://mitm.it) 安装证书。
- 仅建议在个人测试环境使用，遵守游戏及相关服务条款。
