"""飞书会话最近历史拉取（v2 4.1 正序 + 4.3 超长截断留痕落盘）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

from ... import paths

MAX_ITEM_CHARS = 400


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


def recent(chat_id: str, limit: int = 20, *, max_item_chars: int = MAX_ITEM_CHARS) -> str:
    """拉取最近 N 条并按时间正序输出；单条超长截断并标注省略字数与完整路径。"""
    exe = _cli()
    if not exe or not chat_id:
        return ""
    try:
        result = subprocess.run(
            [exe, "im", "+chat-messages-list", "--as", "user",
             "--chat-id", chat_id, "--page-size", str(limit), "--order", "desc"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except Exception:
        return ""
    out = result.stdout or ""
    start = out.find("{")
    if start < 0:
        return ""
    try:
        data = json.loads(out[start:])
    except ValueError:
        return ""
    rows: list[str] = []
    # 4.1 强制按时间正序排列
    messages = list(reversed((data.get("data") or {}).get("messages") or []))
    for idx, item in enumerate(messages, start=1):
        sender = (item.get("sender") or {}).get("name") or "未知"
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if max_item_chars > 0 and len(content) > max_item_chars:
            omitted = len(content) - max_item_chars
            dump_path = _dump_long_text(chat_id, idx, content)
            suffix = f"…（已省略 {omitted} 字，原文见：{dump_path}）" if dump_path else f"…（已省略 {omitted} 字）"
            content = content[:max_item_chars] + suffix
        rows.append(f"{sender}: {content}")
    return "\n".join(rows[-limit:])
