"""飞书会话最近历史拉取与锚点续翻（v2 4.1 正序 + 4.2 锚点最多 20 页 + 4.3 超长截断留痕落盘）。

优先走 Bot OpenAPI 直连（~150ms），仅当 Bot OpenAPI 不可用或跨租户无权时回退 `lark-cli`。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from ... import paths
from . import openapi

MAX_ITEM_CHARS = 400
MAX_PAGINATION_PAGES = 20  # 4.2 单轮最多翻 20 页


def _cli() -> str:
    exe = os.path.join(os.environ.get("APPDATA", ""), "npm", "lark-cli.cmd")
    if os.path.exists(exe):
        return exe
    return shutil.which("lark-cli") or ""


def _dump_long_text(chat_id: str, index: int, content: str) -> str:
    folder = os.path.join(paths.data_dir(), "history_overflow")
    os.makedirs(folder, exist_ok=True)
    safe = "".join(ch for ch in chat_id[-12:] if ch.isalnum() or ch in {"_", "-"}) or "chat"
    target = os.path.join(folder, f"{safe}_{int(time.time())}_{index}.txt")
    try:
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
        return target
    except OSError:
        return ""


def _own_app_id() -> str:
    try:
        app_id, _ = openapi._credentials()
        return str(app_id or "").strip()
    except Exception:
        return ""


def _format_entries(
    chat_id: str,
    items: list[dict[str, Any]],
    *,
    max_item_chars: int = MAX_ITEM_CHARS,
) -> list[dict[str, Any]]:
    """按时间正序格式化并按 message_id 去重；超长截断并落盘留路径（4.1 / 4.3）。"""
    ordered = sorted(items, key=lambda it: int(it.get("create_time") or 0))
    own_app = _own_app_id()
    seen_ids: set[str] = set()
    entries: list[dict[str, Any]] = []
    for idx, item in enumerate(ordered, start=1):
        if item.get("deleted"):
            continue
        msg_id = str(item.get("message_id") or item.get("id") or "").strip()
        if msg_id:
            if msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)
        sender_info = item.get("sender") or {}
        sender_type = str(sender_info.get("sender_type") or "").strip().lower()
        sender_id = str(sender_info.get("id") or "").strip()
        is_self = bool(sender_type == "app" and (not own_app or not sender_id or sender_id == own_app))
        if sender_info.get("name"):
            sender = str(sender_info["name"])
        elif sender_type == "app":
            sender = "助手"
        else:
            sender = sender_id[-8:] if sender_id else "未知"
        content = str(item.get("content") or "").strip()
        if not content:
            content = openapi.extract_message_text(item)
        if not content:
            continue
        if max_item_chars > 0 and len(content) > max_item_chars:
            omitted = len(content) - max_item_chars
            dump_path = _dump_long_text(chat_id, idx, content)
            suffix = f"…（已省略 {omitted} 字，原文见：{dump_path}）" if dump_path else f"…（已省略 {omitted} 字）"
            content = content[:max_item_chars] + suffix
        try:
            ts = int(item.get("create_time") or 0)
        except (TypeError, ValueError):
            ts = 0
        entries.append({
            "id": msg_id,
            "ts": ts,
            "sender": sender,
            "sender_id": sender_id,
            "is_self": is_self,
            "text": content,
            "line": f"{sender}: {content}",
        })
    return entries


def _format_items(chat_id: str, items: list[dict[str, Any]], *, max_item_chars: int = MAX_ITEM_CHARS) -> list[str]:
    """按时间正序格式化消息列表；超长截断并落盘留路径（4.1 / 4.3）。"""
    return [entry["line"] for entry in _format_entries(chat_id, items, max_item_chars=max_item_chars)]


def fetch_pages(
    chat_id: str,
    *,
    page_size: int = 20,
    page_token: str = "",
    max_pages: int = 1,
    max_item_chars: int = MAX_ITEM_CHARS,
) -> dict[str, Any]:
    """4.1 / 4.2 Bot OpenAPI 直连分页拉取历史（带锚点 page_token，单次上限 20 页）。"""
    if not chat_id:
        return {"ok": False, "text": "", "items": [], "count": 0, "next_page_token": "", "has_more": False, "error": "缺少 chat_id"}
    pages_cap = max(1, min(MAX_PAGINATION_PAGES, int(max_pages)))
    size = max(1, min(50, int(page_size)))
    collected: list[dict[str, Any]] = []
    token = page_token
    has_more = False
    pages_done = 0
    for _ in range(pages_cap):
        res = openapi.list_messages(chat_id, page_size=size, page_token=token, sort_type="ByCreateTimeDesc")
        if not res.get("ok"):
            if pages_done == 0:
                return {
                    "ok": False,
                    "text": "",
                    "items": [],
                    "count": 0,
                    "next_page_token": token,
                    "has_more": False,
                    "error": str(res.get("error") or "Bot OpenAPI 拉取失败"),
                }
            break
        pages_done += 1
        collected.extend(res.get("items") or [])
        token = str(res.get("page_token") or "")
        has_more = bool(res.get("has_more")) and bool(token)
        if not has_more:
            break
    entries = _format_entries(chat_id, collected, max_item_chars=max_item_chars)
    rows = [entry["line"] for entry in entries]
    return {
        "ok": True,
        "text": "\n".join(rows),
        "items": entries,
        "count": len(rows),
        "pages": pages_done,
        "next_page_token": token,
        "has_more": has_more,
        "via": "bot_openapi",
    }


def _recent_entries_via_cli(
    chat_id: str,
    limit: int = 20,
    *,
    max_item_chars: int = MAX_ITEM_CHARS,
    as_identity: str = "",
) -> list[dict[str, Any]]:
    exe = _cli()
    if not exe or not chat_id:
        return []
    if not as_identity:
        try:
            with open(os.path.join(paths.data_dir(), "chat-owner.json"), encoding="utf-8") as fh:
                owners = json.load(fh)
            as_identity = "bot" if str(owners.get(chat_id) or "") == "bot" else "user"
        except Exception:
            as_identity = "user"
    try:
        result = subprocess.run(
            [exe, "im", "+chat-messages-list", "--as", as_identity,
             "--chat-id", chat_id, "--page-size", str(limit), "--order", "desc"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except Exception:
        return []
    out = result.stdout or ""
    start = out.find("{")
    if start < 0:
        return []
    try:
        data = json.loads(out[start:])
    except ValueError:
        return []
    messages = list((data.get("data") or {}).get("messages") or [])
    return _format_entries(chat_id, messages, max_item_chars=max_item_chars)[-limit:]


def _recent_via_cli(chat_id: str, limit: int = 20, *, max_item_chars: int = MAX_ITEM_CHARS,
                    as_identity: str = "") -> str:
    entries = _recent_entries_via_cli(chat_id, limit=limit, max_item_chars=max_item_chars, as_identity=as_identity)
    return "\n".join(entry["line"] for entry in entries)


def recent_items(
    chat_id: str,
    limit: int = 20,
    *,
    max_item_chars: int = MAX_ITEM_CHARS,
    as_identity: str = "",
) -> list[dict[str, Any]]:
    """拉取最近 N 条结构化历史并按时间正序与 message_id 去重输出；优先 Bot OpenAPI，失败回退 lark-cli。"""
    if not chat_id:
        return []
    if str(chat_id).isdigit():
        from .channels import web_api as feishu_web_api
        return feishu_web_api.fetch_recent_messages(chat_id, limit=limit)
    if as_identity != "user":
        res = fetch_pages(chat_id, page_size=limit, max_pages=1, max_item_chars=max_item_chars)
        if res.get("ok"):
            return list(res.get("items") or [])[-limit:]
    try:
        from .channels import web_api as feishu_web_api
        web_items = feishu_web_api.fetch_recent_messages(chat_id, limit=limit)
        if web_items:
            return web_items
    except Exception:
        pass
    return _recent_entries_via_cli(chat_id, limit=limit, max_item_chars=max_item_chars, as_identity=as_identity)


def recent(chat_id: str, limit: int = 20, *, max_item_chars: int = MAX_ITEM_CHARS,
           as_identity: str = "") -> str:
    """拉取最近 N 条并按时间正序输出；优先 Bot OpenAPI（~150ms），失败回退 lark-cli。"""
    entries = recent_items(chat_id, limit=limit, max_item_chars=max_item_chars, as_identity=as_identity)
    return "\n".join(entry["line"] for entry in entries)


def has_recent_text(chat_id: str, text: str, *, limit: int = 10) -> bool:
    """12.7 快速 Bot OpenAPI 发后回读校验（~150ms）。"""
    needle = (text or "").strip()[:30]
    if not chat_id or not needle:
        return False
    res = openapi.list_messages(chat_id, page_size=limit, sort_type="ByCreateTimeDesc")
    if not res.get("ok"):
        return False
    for item in res.get("items") or []:
        if needle in openapi.extract_message_text(item):
            return True
    return False
