"""断点续跑与失败补推落盘（v2 10.5.1 / 10.5.2 / 10.5.3 / 10.5.8）。

轻量单文件 JsonStore：
  * checkpoints: 记录每条会话当前/中断轮次（区分 crash / timeout / stop），供「继续」触发续跑轮；
  * failed_deliveries: 终态消息推送失败时留痕，待下次通道恢复自动补推，不假装成功也不静默丢失。
"""
from __future__ import annotations

import time
from typing import Any

from .storage import JsonStore

CHECKPOINT_TTL_SEC = 86400.0  # 断点保留 24 小时
FAILED_DELIVERY_TTL_SEC = 3600.0 * 6


class CheckpointStore:
    def __init__(self, store: JsonStore) -> None:
        self._store = store

    # ------------------------------------------------------------------ 断点管理
    def record_running(
        self,
        session_id: str,
        *,
        op_id: str,
        text: str,
        channel: str,
        chat_id: str,
        source: str = "im",
    ) -> dict[str, Any]:
        entry = {
            "session_id": session_id,
            "op_id": op_id,
            "text": (text or "")[:1000],
            "channel": channel,
            "chat_id": chat_id,
            "source": source or "im",
            "status": "running",
            "reason": "",
            "started_at": time.time(),
            "updated_at": time.time(),
        }

        def mutate(data: dict) -> dict:
            data.setdefault("checkpoints", {})[session_id] = entry
            return entry

        return self._store.update(mutate)

    def mark_interrupted(self, session_id: str, *, reason: str = "crash") -> dict[str, Any] | None:
        """10.5.1 区分中断原因：timeout | crash | stop。stop 不产生待续断点。"""
        def mutate(data: dict) -> dict[str, Any] | None:
            cps = data.setdefault("checkpoints", {})
            entry = cps.get(session_id)
            if not isinstance(entry, dict):
                return None
            if reason == "stop":
                entry["status"] = "stopped"
                entry["reason"] = "stop"
            else:
                entry["status"] = "interrupted"
                entry["reason"] = reason
            entry["updated_at"] = time.time()
            return dict(entry)

        return self._store.update(mutate)

    def mark_done(self, session_id: str) -> None:
        def mutate(data: dict) -> None:
            data.setdefault("checkpoints", {}).pop(session_id, None)

        self._store.update(mutate)

    def active_for(self, session_id: str) -> dict[str, Any] | None:
        """返回该会话当前仍在运行或等待续跑的未完结断点（不含已停止/已过期的）。"""
        data = self._store.read()
        entry = (data.get("checkpoints") or {}).get(session_id)
        if not isinstance(entry, dict):
            return None
        if entry.get("status") not in {"running", "interrupted"}:
            return None
        if time.time() - float(entry.get("updated_at") or 0) > CHECKPOINT_TTL_SEC:
            return None
        return dict(entry)

    def pending_for(self, session_id: str) -> dict[str, Any] | None:
        data = self._store.read()
        entry = (data.get("checkpoints") or {}).get(session_id)
        if not isinstance(entry, dict):
            return None
        if entry.get("status") != "interrupted":
            return None
        if time.time() - float(entry.get("updated_at") or 0) > CHECKPOINT_TTL_SEC:
            return None
        return dict(entry)

    def build_continuation_prompt(self, session_id: str, user_text: str = "继续") -> tuple[str, dict[str, Any] | None]:
        """10.5.2 / 10.5.3 若存在未完结断点，构造带续跑轮次标记的提示词。"""
        cp = self.pending_for(session_id)
        if cp is None:
            return user_text, None
        reason_label = {
            "timeout": "静默超时",
            "crash": "进程重启",
            "budget": "达到单轮预算",
        }.get(str(cp.get("reason") or ""), "意外中断")
        prev_task = str(cp.get("text") or "").strip()
        prompt = (
            f"[续跑轮次：接续上次因{reason_label}中断的未完成任务，无需重复开场白，直接汇报续跑结果]\n"
            f"上次任务：{prev_task}\n"
            f"用户指示：{user_text}"
        )
        return prompt, cp

    # ------------------------------------------------------------------ 失败补推留痕（10.5.8）
    def save_failed_delivery(self, session_id: str, *, text: str, kind: str = "final",
                             event_id: str = "", error: str = "") -> None:
        if not session_id or not (text or "").strip():
            return

        def mutate(data: dict) -> None:
            items = data.setdefault("failed_deliveries", {}).setdefault(session_id, [])
            if event_id and any(it.get("event_id") == event_id for it in items):
                return
            items.append({
                "text": text,
                "kind": kind,
                "event_id": event_id,
                "error": error[:200],
                "ts": time.time(),
            })
            if len(items) > 5:
                del items[:-5]

        self._store.update(mutate)

    def pop_failed_deliveries(self, session_id: str) -> list[dict[str, Any]]:
        now = time.time()

        def mutate(data: dict) -> list[dict[str, Any]]:
            bag = data.setdefault("failed_deliveries", {})
            items = bag.pop(session_id, None) or []
            return [it for it in items if now - float(it.get("ts") or 0) <= FAILED_DELIVERY_TTL_SEC]

        return self._store.update(mutate) or []

    def sessions_with_failed_deliveries(self) -> list[str]:
        now = time.time()
        bag = (self._store.read().get("failed_deliveries") or {})
        out: list[str] = []
        for sid, items in bag.items():
            if isinstance(items, list) and any(
                isinstance(it, dict) and now - float(it.get("ts") or 0) <= FAILED_DELIVERY_TTL_SEC
                for it in items
            ):
                out.append(str(sid))
        return out
