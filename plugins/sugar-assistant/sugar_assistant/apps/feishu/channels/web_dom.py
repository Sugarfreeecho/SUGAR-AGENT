"""飞书 Web DOM 兜底通道（经宿主 plugin_bus 调用内置 browser-use 通用原语）。

职责反转说明：
  * `browser-use` 只暴露通用原语（tabs / navigate / find / snapshot / click / type / press_key / file_upload）；
  * 飞书专属选择器、会话切换、`发送给 <目标名>` 强校验、60s 幂等、串行锁、lark-cli 只读回查全部内聚于此。
  * 严禁不回查就判成功：发送后回查不到一律返回 `SendOutcome.UNKNOWN`，绝不重发。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ....models import SendOutcome, SendResult
from ..config import load_web_config

CALLER_ID = "sugar-assistant"
BROWSER_SCOPE = "feishu"
MESSENGER_SUFFIX = "next/messenger/"
COMPOSER_SELECTOR = ".zone-container"
SEND_BUTTON_SELECTOR = ".submit__button > .ud__button"
IDEMPOTENT_WINDOW_SEC = 60.0
UNKNOWN_COOLDOWN_SEC = 180.0

_REF = re.compile(r"\[ref=([A-Za-z0-9]+)\]")
_TAB_LINE = re.compile(r"^\s*-?\s*(\d+):\s*.*next/messenger", re.MULTILINE)

_LOCK = threading.Lock()
_RECENT: dict[tuple[str, str], tuple[float, SendResult]] = {}
_UNKNOWN_COOLDOWN: dict[str, tuple[float, str]] = {}
_SELF_ID: dict[str, str] = {"value": ""}
_HOST_LOOP: asyncio.AbstractEventLoop | None = None


def clear_unknown_cooldown(chat_id: str = "", chat_name: str = "") -> None:
    """清除指定会话（或全部）的 UNKNOWN 发送冷却锁。"""
    if not chat_id and not chat_name:
        _UNKNOWN_COOLDOWN.clear()
        return
    if chat_id:
        _UNKNOWN_COOLDOWN.pop(f"id:{chat_id}", None)
    if chat_name:
        _UNKNOWN_COOLDOWN.pop(f"name:{chat_name}", None)


def _record_unknown_cooldown(chat_id: str, chat_name: str, detail: str) -> None:
    now = time.time()
    if chat_id:
        _UNKNOWN_COOLDOWN[f"id:{chat_id}"] = (now, detail)
    if chat_name:
        _UNKNOWN_COOLDOWN[f"name:{chat_name}"] = (now, detail)


def _check_unknown_cooldown(chat_id: str, chat_name: str) -> str:
    now = time.time()
    keys = []
    if chat_id:
        keys.append(f"id:{chat_id}")
    if chat_name:
        keys.append(f"name:{chat_name}")
    for key in keys:
        hit = _UNKNOWN_COOLDOWN.get(key)
        if not hit:
            continue
        ts, detail = hit
        remain = int(UNKNOWN_COOLDOWN_SEC - (now - ts))
        if remain > 0:
            return f"该会话刚发生未确认发送（{detail}），已锁定冷却 {remain} 秒，严禁自动重试，请向用户核实后再处理"
        _UNKNOWN_COOLDOWN.pop(key, None)
    return ""


def _default_ambiguous_chats(chat_id: str, chat_name: str) -> list[str]:
    """检测同名飞书会话冲突：防止按 chat_name 点进错误窗口（如机器人 oc_xxx 误发进个人私聊）。"""
    cid = str(chat_id or "").strip()
    cname = str(chat_name or "").strip()
    if not cid or not cname:
        return []
    try:
        from ....paths import data_dir as _data_dir
        from . import web_api as _web_api

        sess_path = os.path.join(_data_dir(create=False), "sessions.json")
        if not os.path.isfile(sess_path):
            return []
        with open(sess_path, encoding="utf-8") as fh:
            raw = json.load(fh) or {}
        sessions = raw.get("sessions") if isinstance(raw, dict) else {}
        if not isinstance(sessions, dict):
            return []
        id_map = _web_api.load_map() if hasattr(_web_api, "load_map") else {}
        if not isinstance(id_map, dict):
            id_map = {}
    except Exception:
        return []

    def _canonical(raw_cid: str) -> tuple[str, bool]:
        s = str(raw_cid or "").strip()
        if s.isdigit():
            return s, True
        mapped = id_map.get(s)
        num = str(mapped.get("id") if isinstance(mapped, dict) else mapped or "").strip()
        if num.isdigit():
            return num, True
        return s, False

    target_canon, target_has_numeric = _canonical(cid)
    conflicts: list[str] = []
    for skey, row in sessions.items():
        if not isinstance(row, dict) or not str(skey).startswith("feishu:"):
            continue
        if str(row.get("chat_name") or "").strip() != cname:
            continue
        other_cid = str(skey).rsplit(":", 1)[-1].split("#", 1)[0].strip()
        if not other_cid or other_cid == cid:
            continue
        other_canon, other_has_numeric = _canonical(other_cid)
        if other_canon == target_canon:
            continue
        # 情况 1：当前目标无数字映射（典型：机器人专属 oc_xxx），只要存在任何其他同名飞书会话就绝不按名盲发
        if not target_has_numeric:
            conflicts.append(other_canon)
        # 情况 2：当前目标有数字 ID，但存在另一个不同数字 ID 的同名个人会话，网页按名字点同样会串台
        elif other_has_numeric:
            conflicts.append(other_canon)
    return sorted(set(conflicts))


def _cli(args: list[str], timeout: int = 30) -> str:
    exe = os.path.join(os.environ.get("APPDATA", ""), "npm", "lark-cli.cmd")
    if not os.path.exists(exe):
        exe = shutil.which("lark-cli") or "lark-cli"
    result = subprocess.run([exe, *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout,
                            stdin=subprocess.DEVNULL)
    return (result.stdout or "") + (result.stderr or "")


def self_open_id() -> str:
    if _SELF_ID["value"]:
        return _SELF_ID["value"]
    out = _cli(["auth", "status", "--json"], timeout=15)
    start = out.find("{")
    if start < 0:
        return ""
    try:
        data = json.loads(out[start:])
        _SELF_ID["value"] = str(((data.get("identities") or {}).get("user") or {}).get("openId") or "")
    except ValueError:
        return ""
    return _SELF_ID["value"]


def verify_sent(chat_id: str, text: str, since_ts: float) -> str:
    """只读回查最近消息：Bot OpenAPI → Web API → lark-cli；未命中返回空串。"""
    needle = (text or "").strip().splitlines()[0][:30] if (text or "").strip() else ""
    try:
        from .. import openapi as feishu_openapi

        if str(chat_id).startswith("oc_"):
            res = feishu_openapi.list_messages(chat_id, page_size=6, sort_type="ByCreateTimeDesc")
            if res.get("ok"):
                for item in res.get("items") or []:
                    ct = int(item.get("create_time") or 0) / 1000.0
                    if ct and ct + 10 < since_ts:
                        continue
                    if needle and needle in feishu_openapi.extract_message_text(item):
                        return str(item.get("message_id") or "")
    except Exception:
        pass
    try:
        from . import web_api as feishu_web_api

        if needle:
            for entry in reversed(feishu_web_api.fetch_recent_messages(chat_id, limit=6) or []):
                if not entry.get("is_self"):
                    continue
                ts = float(entry.get("ts") or 0)
                if ts > 1e12:
                    ts /= 1000.0
                if ts and ts + 15 < since_ts:
                    continue
                if needle in str(entry.get("text") or ""):
                    return str(entry.get("id") or "")
    except Exception:
        pass
    me = self_open_id()
    out = _cli(["im", "+chat-messages-list", "--as", "user", "--chat-id", chat_id,
                "--page-size", "5", "--order", "desc"], timeout=20)
    start = out.find("{")
    if start < 0:
        return ""
    try:
        data = json.loads(out[start:])
    except ValueError:
        return ""
    for item in (data.get("data") or {}).get("messages") or []:
        if str(item.get("content") or "").strip() != text.strip():
            continue
        sender = item.get("sender") or {}
        if me and str(sender.get("id") or "") != me:
            continue
        if not me and sender.get("sender_type") != "user":
            continue
        raw = str(item.get("create_time") or "")
        try:
            ts = time.mktime(time.strptime(raw, "%Y-%m-%d %H:%M")) if raw else 0
        except ValueError:
            ts = 0
        if ts and ts + 60 < since_ts:
            continue
        return str(item.get("message_id") or "")
    return ""


def verify_media(chat_id: str, since_ts: float,
                 kinds: tuple[str, ...] = ("image", "file", "media")) -> str:
    try:
        from .. import openapi as feishu_openapi

        if str(chat_id).startswith("oc_"):
            res = feishu_openapi.list_messages(chat_id, page_size=6, sort_type="ByCreateTimeDesc")
            if res.get("ok"):
                for item in res.get("items") or []:
                    if str(item.get("msg_type") or "") not in kinds:
                        continue
                    ct = int(item.get("create_time") or 0) / 1000.0
                    if ct and ct + 10 < since_ts:
                        continue
                    return str(item.get("message_id") or "")
    except Exception:
        pass
    try:
        from . import web_api as feishu_web_api

        for entry in reversed(feishu_web_api.fetch_recent_messages(chat_id, limit=6) or []):
            if not entry.get("is_self"):
                continue
            if str(entry.get("msg_type") or "") not in kinds:
                continue
            ts = float(entry.get("ts") or 0)
            if ts > 1e12:
                ts /= 1000.0
            if ts and ts + 15 < since_ts:
                continue
            return str(entry.get("id") or "")
    except Exception:
        pass
    me = self_open_id()
    out = _cli(["im", "+chat-messages-list", "--as", "user", "--chat-id", chat_id,
                "--page-size", "5", "--order", "desc"], timeout=20)
    start = out.find("{")
    if start < 0:
        return ""
    try:
        data = json.loads(out[start:])
    except ValueError:
        return ""
    for item in (data.get("data") or {}).get("messages") or []:
        if str(item.get("msg_type") or "") not in kinds:
            continue
        sender = item.get("sender") or {}
        if me and str(sender.get("id") or "") != me:
            continue
        raw = str(item.get("create_time") or "")
        try:
            ts = time.mktime(time.strptime(raw, "%Y-%m-%d %H:%M")) if raw else 0
        except ValueError:
            ts = 0
        if ts and ts + 60 < since_ts:
            continue
        return str(item.get("message_id") or "")
    return ""


def _first_ref(text: str) -> str:
    match = _REF.search(text or "")
    return match.group(1) if match else ""


def _chat_row_ref(found: str, name: str) -> str:
    """优先取精确标题文本节点的 ref，退而取名字上方最近的 cursor=pointer 祖先 ref。"""
    lines = (found or "").splitlines()
    exact_pat = re.compile(rf"\[ref=([A-Za-z0-9]+)\]:\s*{re.escape(name)}\s*$")
    for line in lines:
        m = exact_pat.search(line)
        if m:
            return m.group(1)
    for index, line in enumerate(lines):
        if name not in line:
            continue
        for back in range(index, max(-1, index - 10), -1):
            current = lines[back]
            if "cursor=pointer" in current:
                match = _REF.search(current)
                if match:
                    return match.group(1)
    return _first_ref(found)


def _msg_subtab_ref(snap: str) -> str:
    """定位聊天右侧顶部「消息 / 文件 / 群公告」中的「消息」子标签，避免误点左侧导航「消息」。"""
    m = re.search(
        r"generic \[ref=([A-Za-z0-9]+)\]:\s*消息\s*\n\s*-\s*generic \[ref=[A-Za-z0-9]+\]:\s*文件",
        snap or "",
    )
    return m.group(1) if m else ""


def _header_matches(snap: str, chat_name: str, subtab_ref: str) -> bool:
    """判断右侧面板当前标题是否已经是 chat_name（仅停留在群公告/文件子标签页）。"""
    if not subtab_ref or not chat_name:
        return False
    lines = (snap or "").splitlines()
    for idx, line in enumerate(lines):
        if f"[ref={subtab_ref}]" in line:
            window = "\n".join(lines[max(0, idx - 25):idx])
            return bool(re.search(rf":\s*{re.escape(chat_name)}\s*$", window, re.MULTILINE))
    return False


def _get_bus():
    try:
        import plugin_bus
        return plugin_bus
    except Exception:
        return None


class FeishuWebDomChannel:
    """飞书 Web DOM 发送通道（仅负责发送 + 回查，不承担常驻接收）。"""

    def __init__(
        self,
        *,
        config_loader: Callable[[], dict[str, Any]] = load_web_config,
        loop: asyncio.AbstractEventLoop | None = None,
        bus_getter: Callable[[], Any] = _get_bus,
        verify_text_fn: Callable[[str, str, float], str] = verify_sent,
        verify_media_fn: Callable[[str, float], str] = verify_media,
        ambiguous_chat_fn: Callable[[str, str], list[str]] | None = None,
    ) -> None:
        self._load_config = config_loader
        self._loop = loop
        self._bus_getter = bus_getter
        self._verify_text = verify_text_fn
        self._verify_media = verify_media_fn
        self._ambiguous_chats = ambiguous_chat_fn or _default_ambiguous_chats

    def _guard_target(self, chat_id: str, chat_name: str) -> SendResult | None:
        cooldown_msg = _check_unknown_cooldown(chat_id, chat_name)
        if cooldown_msg:
            return SendResult(SendOutcome.FAILED, cooldown_msg, via="web_dom")
        conflicts = self._ambiguous_chats(chat_id, chat_name)
        if conflicts:
            return SendResult(
                SendOutcome.FAILED,
                f"会话名「{chat_name}」存在多个同名飞书会话（冲突目标：{', '.join(conflicts[:3])}），已拒绝通过浏览器 DOM 按名字盲发以防误发",
                via="web_dom",
            )
        return None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        global _HOST_LOOP
        self._loop = loop
        _HOST_LOOP = loop

    def _run_async(self, coro, timeout: float = 90.0):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        target_loop = self._loop or _HOST_LOOP
        if target_loop is not None and target_loop.is_running() and running is not target_loop:
            return asyncio.run_coroutine_threadsafe(coro, target_loop).result(timeout)
        if running is None:
            return asyncio.run(coro)
        coro.close()
        raise RuntimeError("不能在宿主事件循环线程内同步调用 Web DOM，请使用 async 方法")

    async def _bus_call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        bus = self._bus_getter()
        if bus is None or not bus.available("browser"):
            raise RuntimeError("内置 browser-use 服务未就绪")
        payload = {"scope": BROWSER_SCOPE, **(params or {})}
        res = await bus.call(CALLER_ID, "browser", method, payload)
        return res if isinstance(res, dict) else {"ok": True, "text": str(res or "")}

    def available(self) -> tuple[bool, str]:
        cfg = self._load_config()
        if not cfg.get("enabled"):
            return False, "浏览器兜底未启用"
        if not cfg.get("tenant"):
            return False, "未配置飞书租户域名"
        bus = self._bus_getter()
        if bus is None or not bus.available("browser"):
            return False, "内置 browser-use 服务未注册"
        try:
            info = self._run_async(self._bus_call("status", {}), timeout=5.0)
            if not info.get("ok"):
                return False, str(info.get("reason") or "浏览器未配对或未连接")
        except Exception as exc:
            return False, f"查询浏览器状态失败：{exc}"
        return True, ""

    def health(self) -> dict[str, Any]:
        cfg = self._load_config()
        ok, reason = self.available()
        return {
            "enabled": bool(cfg.get("enabled")),
            "tenant": str(cfg.get("tenant") or ""),
            "allow": list(cfg.get("allow") or []),
            "available": ok,
            "reason": reason,
            "backend": "browser-use",
            "last": [
                {"chat": key[0], "status": val[1].outcome.value, "detail": val[1].detail, "at": round(val[0])}
                for key, val in list(_RECENT.items())[-5:]
            ],
        }

    # ------------------------------------------------------------------ 飞书页面编排
    async def _ensure_tab(self, url: str) -> bool:
        listing = (await self._bus_call("tabs", {"action": "list"})).get("text", "")
        match = _TAB_LINE.search(listing)
        if not match:
            await self._bus_call("tabs", {"action": "new", "url": url})
            await asyncio.sleep(2.0)
            listing = (await self._bus_call("tabs", {"action": "list"})).get("text", "")
            match = _TAB_LINE.search(listing)
            if not match:
                raise RuntimeError("飞书专用标签页创建失败")
            await self._bus_call("tabs", {"action": "select", "index": int(match.group(1))})
            return False
        await self._bus_call("tabs", {"action": "select", "index": int(match.group(1))})
        return True

    async def open_chat_async(self, tenant: str, chat_name: str) -> dict[str, Any]:
        url = f"https://{tenant}/{MESSENGER_SUFFIX}"
        reused = await self._ensure_tab(url)
        if not reused:
            await self._bus_call("navigate", {"url": url})
        marker = f"发送给 {chat_name}"

        # 快路径：当前页已经停留在目标会话（必须命中真实 [ref=...]，避免被 "No matches for ..." 误判）
        pre = (await self._bus_call("find", {"text": marker})).get("text", "")
        if marker in pre and _REF.search(pre):
            return {"ok": True, "marker": marker, "reused": True}

        # 检查右侧面板是否已经打开目标会话，只是停在「群公告 / 文件」子标签页
        snap = (await self._bus_call("snapshot", {})).get("text", "")
        if marker in snap:
            return {"ok": True, "marker": marker, "reused": True}
        subtab = _msg_subtab_ref(snap)
        if subtab and _header_matches(snap, chat_name, subtab):
            await self._bus_call("click", {"element": "消息子标签", "target": subtab})
            await asyncio.sleep(1.2)
            snap = (await self._bus_call("snapshot", {})).get("text", "")
            if marker in snap:
                return {"ok": True, "marker": marker, "reused": True}

        found = (await self._bus_call("find", {"text": chat_name})).get("text", "")
        ref = _chat_row_ref(found, chat_name)
        if not ref:
            raise RuntimeError(f"会话列表里找不到：{chat_name}")
        await self._bus_call("click", {"element": chat_name, "target": ref})
        await asyncio.sleep(1.5)
        snap = (await self._bus_call("snapshot", {})).get("text", "")
        if marker not in snap:
            # 群聊可能停留在「群公告/文件」子标签页，自动切回「消息」子标签页
            msg_tab = _msg_subtab_ref(snap)
            if msg_tab:
                try:
                    await self._bus_call("click", {"element": "消息子标签", "target": msg_tab})
                    await asyncio.sleep(1.2)
                    snap = (await self._bus_call("snapshot", {})).get("text", "")
                except Exception:
                    pass
        if marker not in snap:
            await asyncio.sleep(1.5)
            snap = (await self._bus_call("snapshot", {})).get("text", "")
        if marker not in snap:
            raise RuntimeError(f"会话切换校验失败：缺少「{marker}」，已中止以防误发")
        return {"ok": True, "marker": marker}

    async def _click_send(self) -> None:
        try:
            await self._bus_call("click", {"element": "发送按钮", "target": SEND_BUTTON_SELECTOR})
        except Exception:
            await self._bus_call("press_key", {"key": "Enter"})

    async def _clear_composer(self) -> None:
        """校验失败时尽力清空输入框，避免残余乱序草稿留存。"""
        try:
            await self._bus_call("click", {"element": "消息输入框", "target": COMPOSER_SELECTOR})
            await self._bus_call("press_key", {"key": "Control+a"})
            await self._bus_call("press_key", {"key": "Backspace"})
        except Exception:
            pass

    async def _type_text_safe(self, text: str) -> None:
        """单行直输；多行逐行慢慢输入 + Shift+Enter 换行，防止飞书富文本编辑器光标乱序。"""
        normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in normalized:
            await self._bus_call("type", {"element": "消息输入框", "target": COMPOSER_SELECTOR, "text": normalized})
            return
        await self._bus_call("click", {"element": "消息输入框", "target": COMPOSER_SELECTOR})
        lines = normalized.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await self._bus_call(
                    "type",
                    {"element": "消息输入框", "target": COMPOSER_SELECTOR, "text": line, "slowly": True},
                )
            if idx < len(lines) - 1:
                await self._bus_call("press_key", {"key": "Shift+Enter"})

    async def _verify_composer_text(self, text: str) -> tuple[bool, str]:
        """发送前校验输入框正文：单行查前缀；多行校验首行 + 尾行且确认首行在尾行之前。"""
        normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        nonempty = [ln.strip() for ln in normalized.split("\n") if ln.strip()]
        if not nonempty:
            return True, ""
        head = nonempty[0][:20]
        head_hit = (await self._bus_call("find", {"text": head})).get("text", "")
        if head not in head_hit:
            return False, "输入框内容与待发文本不一致"
        if len(nonempty) == 1:
            return True, ""
        tail = nonempty[-1][:20]
        if tail and tail != head:
            tail_hit = (await self._bus_call("find", {"text": tail})).get("text", "")
            if tail not in tail_hit:
                return False, "输入框多行内容尾行缺失，已中止发送"
            snap = (await self._bus_call("snapshot", {})).get("text", "")
            if head in snap and tail in snap and snap.find(head) > snap.rfind(tail):
                return False, "输入框多行内容疑似乱序，已中止发送"
        return True, ""

    async def send_text_async(self, chat_id: str, chat_name: str, text: str) -> SendResult:
        cfg = self._load_config()
        if not cfg.get("enabled"):
            return SendResult(SendOutcome.FAILED, "浏览器兜底未启用", via="web_dom")
        tenant = str(cfg.get("tenant") or "").strip()
        if not tenant:
            return SendResult(SendOutcome.FAILED, "未配置飞书租户域名", via="web_dom")
        if not chat_name:
            return SendResult(SendOutcome.FAILED, "缺少会话名称，拒绝盲发", via="web_dom")
        allow = cfg.get("allow") or []
        if allow and chat_name not in allow and chat_id not in allow:
            return SendResult(SendOutcome.FAILED, f"{chat_name} 不在浏览器兜底白名单", via="web_dom")
        guarded = self._guard_target(chat_id, chat_name)
        if guarded is not None:
            return guarded

        key = (chat_id, text.strip())
        cached = _RECENT.get(key)
        if cached and time.time() - cached[0] < IDEMPOTENT_WINDOW_SEC:
            return cached[1]

        started = time.time()
        try:
            await self.open_chat_async(tenant, chat_name)
            await self._type_text_safe(text)
            ok_text, err_text = await self._verify_composer_text(text)
            if not ok_text:
                await self._clear_composer()
                return SendResult(SendOutcome.FAILED, err_text, via="web_dom")
            await self._click_send()
            await asyncio.sleep(1.2)
        except Exception as exc:
            res = SendResult(SendOutcome.FAILED, f"web_dom 操作失败：{exc}", via="web_dom")
            _RECENT[key] = (time.time(), res)
            return res

        mid = await asyncio.to_thread(self._verify_text, chat_id, text, started)
        if mid:
            res = SendResult(SendOutcome.READBACK, "web_dom 回查送达", via="web_dom", message_id=mid)
        else:
            # 绝不重发，并给会话上冷却锁，防止调用方改写文案重试
            detail = "web_dom 已点击发送但回查不到，按未知处理不重发"
            _record_unknown_cooldown(chat_id, chat_name, detail)
            res = SendResult(SendOutcome.UNKNOWN, detail, via="web_dom")
        _RECENT[key] = (time.time(), res)
        return res

    async def send_media_async(self, chat_id: str, chat_name: str, path: str, kind: str = "file") -> SendResult:
        cfg = self._load_config()
        if not cfg.get("enabled"):
            return SendResult(SendOutcome.FAILED, "浏览器兜底未启用", via="web_dom")
        tenant = str(cfg.get("tenant") or "").strip()
        if not tenant or not chat_name:
            return SendResult(SendOutcome.FAILED, "缺少租户或会话名", via="web_dom")
        if not path or not os.path.exists(path):
            return SendResult(SendOutcome.FAILED, f"附件不存在：{path}", via="web_dom")
        allow = cfg.get("allow") or []
        if allow and chat_name not in allow and chat_id not in allow:
            return SendResult(SendOutcome.FAILED, f"{chat_name} 不在浏览器兜底白名单", via="web_dom")
        guarded = self._guard_target(chat_id, chat_name)
        if guarded is not None:
            return guarded

        key = (chat_id, f"media:{os.path.basename(path)}")
        cached = _RECENT.get(key)
        if cached and time.time() - cached[0] < IDEMPOTENT_WINDOW_SEC:
            return cached[1]

        started = time.time()
        try:
            await self.open_chat_async(tenant, chat_name)
            ext = os.path.splitext(path)[1].lower()
            is_image = kind == "image" or ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
            if is_image:
                try:
                    await self._bus_call("click", {"element": "展开工具栏", "target": "svg[data-icon=ExpandOutlined]"})
                    await asyncio.sleep(0.8)
                except Exception:
                    pass
                await self._bus_call("click", {"element": "图片", "target": "svg[data-icon=ImageOutlined]"})
                await asyncio.sleep(1.0)
            else:
                try:
                    await self._bus_call("click", {"element": "文件", "target": "svg[data-icon=FileOutlined]"})
                    await asyncio.sleep(1.0)
                except Exception:
                    pass
            await self._bus_call("file_upload", {"paths": [path]})
            await asyncio.sleep(2.5)
            await self._click_send()
            await asyncio.sleep(1.5)
        except Exception as exc:
            res = SendResult(SendOutcome.FAILED, f"web_dom 附件发送失败：{exc}", via="web_dom")
            _RECENT[key] = (time.time(), res)
            return res

        mid = await asyncio.to_thread(self._verify_media, chat_id, started)
        if mid:
            res = SendResult(SendOutcome.READBACK, "web_dom 附件回查送达", via="web_dom", message_id=mid)
        else:
            detail = "web_dom 附件已上传但回查不到，按未知处理不重发"
            _record_unknown_cooldown(chat_id, chat_name, detail)
            res = SendResult(SendOutcome.UNKNOWN, detail, via="web_dom")
        _RECENT[key] = (time.time(), res)
        return res

    async def send_mention_text_async(self, chat_id: str, chat_name: str, mention: str, text: str) -> SendResult:
        """在群聊输入框中通过真实 @ 补全菜单发送结构化 @mention + 文本。"""
        cfg = self._load_config()
        if not cfg.get("enabled"):
            return SendResult(SendOutcome.FAILED, "浏览器兜底未启用", via="web_dom")
        tenant = str(cfg.get("tenant") or "").strip()
        if not tenant or not chat_name:
            return SendResult(SendOutcome.FAILED, "缺少租户或会话名", via="web_dom")
        guarded = self._guard_target(chat_id, chat_name)
        if guarded is not None:
            return guarded
        started = time.time()
        try:
            await self.open_chat_async(tenant, chat_name)
            await self._bus_call("type", {"element": "消息输入框", "target": COMPOSER_SELECTOR, "text": f"@{mention}"})
            await asyncio.sleep(1.0)
            await self._bus_call("press_key", {"key": "Enter"})
            await asyncio.sleep(0.5)
            if text:
                await self._type_text_safe(f" {text}")
                await asyncio.sleep(0.4)
            await self._click_send()
            await asyncio.sleep(1.5)
        except Exception as exc:
            return SendResult(SendOutcome.FAILED, f"web_dom @发送失败：{exc}", via="web_dom")
        mid = await asyncio.to_thread(self._verify_text, chat_id, text or mention, started)
        if mid:
            return SendResult(SendOutcome.READBACK, "web_dom @回查送达", via="web_dom", message_id=mid)
        detail = "web_dom @已发送但回查未命中"
        _record_unknown_cooldown(chat_id, chat_name, detail)
        return SendResult(SendOutcome.UNKNOWN, detail, via="web_dom")

    # ------------------------------------------------------------------ 同步入口（供 FeishuApp 路由器调用）
    def send_text(self, chat_id: str, chat_name: str, text: str) -> SendResult:
        with _LOCK:
            return self._run_async(self.send_text_async(chat_id, chat_name, text), timeout=90.0)

    def send_media(self, chat_id: str, chat_name: str, path: str, kind: str = "file") -> SendResult:
        with _LOCK:
            return self._run_async(self.send_media_async(chat_id, chat_name, path, kind), timeout=120.0)
