"""QQ / 微信等无服务端群历史接口通道的本地持久化群聊历史读取与格式化（对齐 4.1 / 4.3）。"""
from __future__ import annotations

import json
import os
import time
from typing import Any

MAX_ITEM_CHARS = 400


def _dump_long_text(overflow_dir: str, chat_id: str, index: int, content: str) -> str:
    if not overflow_dir:
        return ""
    try:
        os.makedirs(overflow_dir, exist_ok=True)
        safe = "".join(ch for ch in str(chat_id or "")[-12:] if ch.isalnum() or ch in {"_", "-"}) or "chat"
        target = os.path.join(overflow_dir, f"{safe}_{int(time.time())}_{index}.txt")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
        return target
    except OSError:
        return ""


def load_local_group_history_items(
    history_path: str,
    chat_id: str,
    *,
    limit: int = 20,
    overflow_dir: str = "",
    max_item_chars: int = MAX_ITEM_CHARS,
) -> list[dict[str, Any]]:
    """从本地 JSON 环形缓存加载某群最近 N 条消息（按时间正序、按 id 去重、超长截断落盘）。"""
    cid = str(chat_id or "").strip()
    if not cid or not history_path or not os.path.isfile(history_path):
        return []
    try:
        with open(history_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    bucket = raw.get(cid)
    if not isinstance(bucket, list) or not bucket:
        return []

    cap = max(1, min(100, int(limit or 20)))
    ordered = sorted(
        (item for item in bucket if isinstance(item, dict)),
        key=lambda it: int(it.get("ts") or 0),
    )

    seen_ids: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for item in ordered:
        mid = str(item.get("id") or "").strip()
        if mid:
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        deduped.append(item)

    selected = deduped[-cap:]
    entries: list[dict[str, Any]] = []
    for idx, item in enumerate(selected, start=1):
        mid = str(item.get("id") or "").strip()
        try:
            ts = int(item.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        is_self = bool(item.get("is_self"))
        sender_id = str(item.get("senderId") or item.get("sender_id") or "").strip()
        sender = "助手" if is_self else (str(item.get("sender") or "").strip() or sender_id or "群成员")
        content = str(item.get("text") or "").strip()
        if max_item_chars > 0 and len(content) > max_item_chars:
            omitted = len(content) - max_item_chars
            dump_path = _dump_long_text(overflow_dir, cid, idx, content)
            suffix = f"…（已省略 {omitted} 字，原文见：{dump_path}）" if dump_path else f"…（已省略 {omitted} 字）"
            content = content[:max_item_chars] + suffix
        entries.append({
            "id": mid,
            "ts": ts,
            "sender": sender,
            "sender_id": sender_id,
            "is_self": is_self,
            "text": content,
            "line": f"{sender}: {content}",
        })
    return entries
