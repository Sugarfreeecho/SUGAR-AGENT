"""飞书 Web 内部接口（/im/gateway）可选加速通道（纯 HTTP，无 Playwright 依赖）。

协议来自实测：
  POST https://internal-api-lark-api.feishu.cn/im/gateway/
  x-command: 5，body 为 protobuf Packet{cmd=5, payload=PutMessageRequest}
  chatId 必须是数字 id（data/webapi-chats.json），Cookie 来自 data/web-cookies.json。
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.request
from collections import deque
from typing import Any

from .... import paths

GATEWAY = "https://internal-api-lark-api.feishu.cn/im/gateway/"
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_SENT: deque[float] = deque()
RATE_LIMIT = 20  # 每分钟最多 20 条


def data_dir(path: str = "") -> str:
    root = paths.data_dir()
    return os.path.join(root, path) if path else root


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _str(field: int, value: str) -> bytes:
    raw = value.encode("utf-8")
    return _tag(field, 2) + _varint(len(raw)) + raw


def _int(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _msg(field: int, body: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(body)) + body


def build_text_packet(text: str, chat_id: str, request_id: str, cid: str = "") -> bytes:
    """Packet(cmd=5) + PutMessageRequest(type=4, richText 单元素)。"""
    cid = cid or "".join(random.choice(ALPHABET) for _ in range(10))
    element = _int(1, 1) + _msg(3, _str(1, text))
    entry = _str(1, cid) + _msg(2, element)
    rich = _str(1, cid) + _str(2, text) + _msg(3, _msg(1, entry))
    content = _msg(14, rich)
    put = (_int(1, 4) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_sticker_packet(file_key: str, chat_id: str, request_id: str, cid: str = "") -> bytes:
    cid = cid or "".join(random.choice(ALPHABET) for _ in range(10))
    content = _str(6, file_key)
    put = (_int(1, 10) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_post_packet(text: str, chat_id: str, request_id: str, cid: str = "") -> bytes:
    cid = cid or "".join(random.choice(ALPHABET) for _ in range(10))
    content = _str(1, text)
    put = (_int(1, 2) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_file_packet(file_key: str, file_name: str, chat_id: str,
                      request_id: str, cid: str = "") -> bytes:
    cid = cid or "".join(random.choice(ALPHABET) for _ in range(10))
    content = _str(1, file_name) + _str(6, file_key)
    put = (_int(1, 3) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def _headers(tenant: str, request_id: str) -> dict[str, str]:
    return {
        "accept": "*/*",
        "content-type": "application/x-protobuf",
        "locale": "zh_CN",
        "origin": f"https://{tenant}",
        "referer": f"https://{tenant}/",
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0"),
        "x-appid": "161471",
        "x-command": "5",
        "x-command-version": "5.7.0",
        "x-lgw-os-type": "1",
        "x-lgw-terminal-type": "2",
        "x-request-id": request_id,
        "x-source": "web",
        "x-web-version": "3.9.32",
    }


def load_cookies(config: dict | None = None) -> dict[str, str]:
    config = config or {}
    path = config.get("cookies_path") or data_dir("web-cookies.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
        return {str(c["name"]): str(c["value"]) for c in raw if isinstance(c, dict) and "name" in c}
    except Exception:
        return {}


def load_map() -> dict[str, Any]:
    try:
        with open(data_dir("webapi-chats.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_state(result: dict, chat_id: str = "") -> None:
    try:
        path = data_dir("webapi-state.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"ts": time.time(), "chat_id": chat_id,
                       "status": result.get("status"), "detail": str(result.get("detail") or "")[:200]},
                      fh, ensure_ascii=False)
    except Exception:
        pass


def load_state() -> dict[str, Any]:
    try:
        with open(data_dir("webapi-state.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def numeric_chat_id(chat_id: str, name: str = "") -> str:
    mapping = load_map()
    item = mapping.get(chat_id) or (mapping.get(name) if name else None)
    if isinstance(item, dict):
        return str(item.get("id") or "")
    return str(item or "")


def status() -> dict[str, Any]:
    cookies = load_cookies({})
    mapping = load_map()
    now = time.time()
    while _SENT and now - _SENT[0] > 60:
        _SENT.popleft()
    ready = bool(cookies.get("session")) and bool(mapping)
    return {
        "ready": ready,
        "cookies": len(cookies),
        "chats": len(mapping),
        "rate_limit": RATE_LIMIT,
        "sent_last_min": len(_SENT),
        "last": load_state(),
    }


def _check_rate_limit(config: dict) -> str:
    limit = int(config.get("api_rate_limit") or RATE_LIMIT)
    now = time.time()
    while _SENT and now - _SENT[0] > 60:
        _SENT.popleft()
    if len(_SENT) >= limit:
        return f"webapi: 触发限流（{limit}/分钟）"
    return ""


def _post_packet(body: bytes, tenant: str, request_id: str, cookies: dict[str, str],
                 echo_probe: bytes, chat_id: str, *, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(GATEWAY, data=body, headers=_headers(tenant, request_id), method="POST")
    req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            ok = resp.status == 200 and echo_probe in payload
            result = {
                "status": "sent" if ok else "unknown",
                "detail": f"webapi: http {resp.status}",
                "echo": ok,
                "elapsed": round(time.time() - started, 2),
            }
            if ok:
                _SENT.append(time.time())
            _save_state(result, chat_id)
            return result
    except Exception as exc:
        result = {"status": "failed", "detail": f"webapi: {exc}"}
        _save_state(result, chat_id)
        return result


def send_text(chat_id: str, text: str, name: str = "", config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        result = {"status": "failed", "detail": limited}
        _save_state(result, chat_id)
        return result
    tenant = str(config.get("tenant") or "").strip()
    if not tenant:
        return {"status": "failed", "detail": "webapi: 未配置租户域名"}
    numeric = numeric_chat_id(chat_id, name)
    if not numeric:
        result = {"status": "failed", "detail": "webapi: 没有数字 chatId 映射"}
        _save_state(result, chat_id)
        return result
    cookies = load_cookies(config)
    if not cookies.get("session"):
        result = {"status": "failed", "detail": "webapi: 没有登录 Cookie"}
        _save_state(result, chat_id)
        return result
    request_id = "".join(random.choice(BASE36) for _ in range(10))
    body = build_text_packet(text, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, text.encode("utf-8"), chat_id)


def send_post(chat_id: str, text: str, name: str = "", config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        return {"status": "failed", "detail": limited}
    tenant = str(config.get("tenant") or "").strip()
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not tenant or not numeric or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少租户/映射/Cookie"}
    request_id = "".join(random.choice(BASE36) for _ in range(10))
    body = build_post_packet(text, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, text.encode("utf-8"), chat_id)


def send_sticker(chat_id: str, file_key: str, name: str = "", config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    tenant = str(config.get("tenant") or "").strip()
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not tenant or not numeric or not file_key or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少租户/映射/file_key/Cookie"}
    request_id = "".join(random.choice(BASE36) for _ in range(10))
    body = build_sticker_packet(file_key, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, file_key.encode("utf-8"), chat_id)


def send_file(chat_id: str, file_key: str, file_name: str, name: str = "",
              config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        return {"status": "failed", "detail": limited}
    tenant = str(config.get("tenant") or "").strip()
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not tenant or not numeric or not file_key or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少租户/映射/file_key/Cookie"}
    request_id = "".join(random.choice(BASE36) for _ in range(10))
    body = build_file_packet(file_key, file_name, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, file_key.encode("utf-8"), chat_id, timeout=20)
