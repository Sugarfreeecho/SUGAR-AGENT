"""飞书应用路由器（标杆 ChannelApp 实现：通道 1 Bot + 通道 3 User Web API 双主通道隔离架构）。

核心职责：
  1. 严格按模式隔离，且支持通道 1 优选加速：
     - `bot` 模式：仅启动/使用通道 1（Bot 长连接 WS + Bot OpenAPI），独立完整；
     - `user` 模式：由通道 3（Web API 实时 WS + /im/gateway Protobuf + 文件主机上传/下载）全栈独立负责，零 lark-cli 依赖；
       若开启 `prefer_bot_channel`（默认开启）且通道 1 可用，则在 Bot 可达会话（`oc_xxx`）上优先使用响应更快、
       支持原生交互卡片的通道 1，自动去重防双回，失败/跨租户时无缝退回通道 3；
     - 通道 4（browser-use Web DOM）仅作为可选最后兜底；
  2. 承接全部飞书应用级能力：账号归一化、首轮历史拉取、Reaction 标签回执、按需附件下载、
     本群成员 5 分钟缓存 @ 补全（含同名列出不猜）、飞书出站净化、子通道健康度与告警。
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from typing import Any, Callable

from ... import identity as identity_mode
from ...channels.base import ChannelAppBase, InboundSink
from ...channels.feishu import FeishuSettings
from ...channels.sidecar import SidecarChannel, SidecarSpec
from ...models import Capabilities, Delivery, SendOutcome, SendResult
from .channels import web_api as feishu_web_api
from .channels.web_api_ws import FeishuWebApiListener
from .channels.web_dom import FeishuWebDomChannel
from .config import load_web_config
from .errors import FEISHU_ERRORS, is_cross_tenant_error, parse_code
from .history import has_recent_text as bot_has_recent_text
from .history import recent as fetch_history_recent
from .history import recent_items as fetch_history_recent_items
from . import openapi as feishu_openapi

PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

FEISHU_CAPABILITIES = Capabilities(
    text=True,
    markdown=True,
    media_in=frozenset({"image", "file", "voice", "video"}),
    media_out=frozenset({"image", "file", "sticker"}),
    threads=True,
    mentions=True,
    buttons=True,
    cards=True,
    reactions=True,
    typing=False,
    streaming=False,
    edit_message=False,
    proactive=True,
    group=True,
    max_reply_chars=3000,
    quota="rate",
)

# 12.5 不可见零宽字符剥离（防用户复制出脏字符）
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\u2060]")
_AT_TOKEN_RE = re.compile(r"@([^\s@,，。！？!?:：()（）]{1,24})")
MEMBER_CACHE_TTL_SEC = 300.0  # 5.4 群成员表缓存 5 分钟
_REACTION_MAP = {"received": "OK", "done": "DONE"}

# 通道 3 明确属于前置条件缺失/限流的失败原因：绝不盲目降级到浏览器 DOM（防同名串台/误发）
_WEB_API_NO_DOM_FALLBACK_TOKENS = (
    "没有数字 chatId 映射",
    "缺少映射",
    "缺少数字 chatId",
    "没有登录 Cookie",
    "缺少登录 Cookie",
    "未配置租户域名",
    "限流",
    "频率",
    "rate_limit",
)


def _web_api_blocks_dom_fallback(detail: str) -> bool:
    text = str(detail or "").strip()
    if not text:
        return False
    return any(tok in text for tok in _WEB_API_NO_DOM_FALLBACK_TOKENS)


class FeishuApp(ChannelAppBase):
    """飞书应用级适配器（通道 1 Bot + 通道 3 User Web API 统一收口）。"""

    id = "feishu"
    capabilities = FEISHU_CAPABILITIES

    def __init__(
        self,
        *,
        official: Any | None = None,
        web_dom: FeishuWebDomChannel | None = None,
        web_api_module: Any = feishu_web_api,
        web_api_ws: FeishuWebApiListener | None = None,
        web_config_loader: Callable[[], dict[str, Any]] = load_web_config,
        readback_text_fn: Callable[[str, str, float], bool] | None = None,
        channel_config: Any = None,
        identity_getter: Callable[[], str] | None = None,
        prefer_bot_getter: Callable[[], bool] | None = None,
    ) -> None:
        self._official = official or _build_official_sidecar()
        self._bot_enabled = True
        self._web_dom = web_dom or FeishuWebDomChannel(config_loader=web_config_loader)
        self._web_api = web_api_module
        self._load_web_config = web_config_loader
        self._readback_text = readback_text_fn or _default_readback_text
        self._channel_config = channel_config
        self._identity_getter = identity_getter or identity_mode.current
        self._prefer_bot_getter = prefer_bot_getter or identity_mode.prefer_bot_channel
        self._web_api_ws = web_api_ws or FeishuWebApiListener(
            web_config_loader=web_config_loader,
            skip_chats_getter=self._bot_owned_numeric_chats,
        )
        self._member_cache: dict[str, tuple[float, list[dict]]] = {}
        self._bot_started = False
        self._user_ws_started = False
        self._sink: InboundSink | None = None
        self.started = False

    @property
    def spec(self):
        return self._official.spec

    def _mode(self) -> str:
        return str(self._identity_getter() or "bot")

    def _prefer_bot(self) -> bool:
        return bool(self._prefer_bot_getter())

    def _bot_alive(self) -> bool:
        fn = getattr(self._official, "health", None)
        if callable(fn):
            try:
                h = fn() or {}
                if not h.get("alive"):
                    return False
                # 如果通道暴露了 ready 字段，冷启动尚未就绪期间不阻塞等待 12s 超时
                if "ready" in h:
                    return bool(h.get("ready"))
                return True
            except Exception:
                return False
        return self._bot_started

    def _bot_owned_numeric_chats(self) -> set[str]:
        """当 user 模式开启通道 1 优选且通道 1 在线时，返回已由通道 1 接管的数字 chatId 集合（防双回）。"""
        if not (self._bot_started and self._prefer_bot()):
            return set()
        owned: set[str] = set()
        try:
            mapping = self._web_api.load_map() if hasattr(self._web_api, "load_map") else {}
        except Exception:
            mapping = {}
        if not isinstance(mapping, dict) or not mapping:
            return owned
        # 读取 chat-owner.json 中归属 bot 的 oc_xxx，并映射到数字 chatId
        try:
            from .channels.official_worker import chat_owner
            for oc_id, val in mapping.items():
                if not str(oc_id).startswith("oc_"):
                    continue
                if chat_owner(str(oc_id)) == "bot":
                    num = str(val.get("id") if isinstance(val, dict) else val).strip()
                    if num.isdigit():
                        owned.add(num)
        except Exception:
            pass
        return owned

    def _should_use_ch3_directly(self, chat_id: str) -> bool:
        """判断本次操作是否应直接走通道 3（Web API）而不先碰通道 1。"""
        cid = str(chat_id or "").strip()
        if cid.isdigit():
            return True
        if self._mode() != "user":
            return False
        if not self._prefer_bot():
            return True
        if not self._bot_alive():
            return True
        return False

    # ------------------------------------------------------------------ 生命周期
    async def start(self, sink: InboundSink) -> None:
        self._sink = sink
        try:
            self._web_dom.bind_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        await self.reconfigure_mode()
        self.started = True

    async def reconfigure_mode(self) -> dict[str, Any]:
        """按当前 identity.mode 与 prefer_bot_channel 热切换通道 1 / 通道 3，无需重载插件。"""
        sink = self._sink
        if sink is None:
            return {"mode": self._mode(), "bot_started": self._bot_started, "user_ws_started": self._user_ws_started}
        mode = self._mode()
        prefer_bot = self._prefer_bot()

        want_bot = self._bot_enabled and ((mode == "bot") or (mode == "user" and prefer_bot))
        want_user_ws = (mode == "user")

        # 1) 先停不需要的通道
        if not want_user_ws and self._user_ws_started:
            self._user_ws_started = False
            try:
                await self._web_api_ws.stop()
            except Exception:
                pass
        if not want_bot and self._bot_started:
            self._bot_started = False
            try:
                await self._official.stop()
            except Exception:
                pass

        # 2) 再启动需要的通道
        if want_user_ws and not self._user_ws_started:
            await self._web_api_ws.start(sink)
            self._user_ws_started = True
        if want_bot and not self._bot_started:
            settings = FeishuSettings.from_env()
            if settings.app_id and settings.app_secret:
                try:
                    await self._official.start(sink)
                    self._bot_started = True
                except Exception:
                    self._bot_started = False
        return {"mode": mode, "prefer_bot_channel": prefer_bot, "bot_started": self._bot_started, "user_ws_started": self._user_ws_started}

    async def set_bot_enabled(self, enabled: bool) -> dict:
        """控制台开关：立即启停通道 1（Bot），不需要重载插件。"""
        self._bot_enabled = bool(enabled)
        if not enabled:
            if self._bot_started:
                self._bot_started = False
                try:
                    await self._official.stop()
                except Exception:
                    pass
            return {"bot_enabled": False, "bot_started": False}
        if not self._bot_started and self._sink is not None:
            settings = FeishuSettings.from_env()
            if settings.app_id and settings.app_secret:
                await self._official.start(self._sink)
                self._bot_started = True
        return {"bot_enabled": True, "bot_started": self._bot_started}

    async def stop(self) -> None:
        self.started = False
        if self._user_ws_started:
            self._user_ws_started = False
            try:
                await self._web_api_ws.stop()
            except Exception:
                pass
        if self._bot_started:
            self._bot_started = False
            try:
                await self._official.stop()
            except Exception:
                pass

    # ------------------------------------------------------------------ 应用钩子
    def channel_display_name(self) -> str:
        return "飞书"

    def normalize_account(self, account: str) -> str:
        if account in {"bot", "user"}:
            return "default"
        return account or "default"

    def _user_account_name(self) -> str:
        """当前登录飞书个人账号的真实显示名（如 吴淑舸）。"""
        if hasattr(self._web_api, "get_web_user"):
            try:
                info = self._web_api.get_web_user(self._load_web_config()) or {}
                name = str(info.get("name") or "").strip()
                if name:
                    return name
            except Exception:
                pass
        return str(getattr(self._web_api_ws, "user_name", "") or "").strip()

    def _bot_display_name(self) -> str:
        """当前飞书机器人的真实界面显示名（如 小Sugar）。"""
        name = getattr(self._official, "display_name", "") or os.getenv("FEISHU_BOT_NAME", "")
        if not name:
            try:
                name = str((feishu_openapi.get_bot_info() or {}).get("app_name") or "")
            except Exception:
                name = ""
        return str(name).strip()

    def assistant_display_name(self, *, account: str = "") -> str:
        acc = str(account or "").strip().lower()
        if acc == "user":
            return self._user_account_name() or self._bot_display_name()
        if acc in {"bot", "default"}:
            return self._bot_display_name()
        if self._mode() == "user" and not self._bot_started:
            return self._user_account_name() or self._bot_display_name()
        return self._bot_display_name()

    def normalize_peer_name(self, name: str) -> str:
        """将当前操作账号的占位名（如 用户063000）归一为真实中文名（如 吴淑舸）。"""
        text = str(name or "").strip()
        if not text or not hasattr(self._web_api, "get_web_user"):
            return text
        try:
            info = self._web_api.get_web_user(self._load_web_config()) or {}
            raw_name = str(info.get("raw_name") or "").strip()
            real_name = str(info.get("name") or "").strip()
            if raw_name and real_name and real_name != raw_name:
                if text == raw_name or "".join(text.split()) == "".join(raw_name.split()):
                    return real_name
        except Exception:
            pass
        return text

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        items = self.fetch_recent_history_items(chat_id, limit)
        return "\n".join(str(it.get("line") or "") for it in items if it.get("line"))

    def fetch_recent_history_items(self, chat_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if self._should_use_ch3_directly(chat_id):
            if hasattr(self._web_api, "fetch_recent_messages"):
                return list(self._web_api.fetch_recent_messages(chat_id, limit=limit, config=self._load_web_config()) or [])
            return []
        items = fetch_history_recent_items(chat_id, limit)
        if items:
            return items
        if self._mode() == "user" and hasattr(self._web_api, "fetch_recent_messages"):
            return list(self._web_api.fetch_recent_messages(chat_id, limit=limit, config=self._load_web_config()) or [])
        return []

    def classify_error(self, detail: str) -> tuple[str, str]:
        code = parse_code(detail)
        if code and code in FEISHU_ERRORS:
            return FEISHU_ERRORS[code]
        return super().classify_error(detail)

    def sanitize_outbound(self, text: str, *, kind: str = "final") -> str:
        """12.5 / 12.6 飞书通道出站净化：剥离零宽字符、规范换行。"""
        cleaned = _ZERO_WIDTH_RE.sub("", str(text or ""))
        return cleaned.replace("\r\n", "\n")

    def app_system_prompt(self, *, account: str = "", kind: str = "p2p") -> str:
        """飞书应用级 + 通道级 System Prompt（区分官方 Bot 通道与个人号 Web API 通道）。"""
        app_line = (
            "[应用：飞书] 当前对话在飞书内进行。支持原生 Markdown 排版（加粗、列表、链接、代码块）"
            "与图片/文件双向收发；遇到 ≥30MB 未自动下载的文件时按需调用 feishu_file_download，"
            "主动向对方发送本机图片或文件时可调用 sugar_send_file。"
        )
        eff_account = (account or "").strip().lower()
        is_user = eff_account == "user" or (
            eff_account in {"", "default"} and self._mode() == "user" and not (self._prefer_bot() and self._bot_alive())
        )
        if is_user:
            ch_line = (
                "[通道：飞书个人号 Web API] 你正以机主本人账号直接发言，对方看到的就是机主本人回复。"
                "措辞要自然像本人亲自回消息，不要暴露机器人、插件或内部工具痕迹，"
                "严禁替机主擅自对外做重大承诺或拍板；该通道不支持交互卡片。"
            )
        else:
            ch_line = (
                "[通道：飞书官方机器人] 你正以机器人身份发言，支持原生审批/提问交互卡片与表情标签回执。"
            )
        return f"{app_line}\n{ch_line}"

    def react(self, chat_id: str, message_id: str, phase: str) -> bool:
        if self._should_use_ch3_directly(chat_id):
            if hasattr(self._web_api, "add_reaction"):
                emoji = _REACTION_MAP.get(phase, "OK")
                return bool(self._web_api.add_reaction(message_id, emoji, self._load_web_config()))
            return False
        if self._bot_alive():
            ok = bool(self._official.react(chat_id, message_id, phase))
            if ok:
                return True
        if self._mode() == "user" and hasattr(self._web_api, "add_reaction"):
            return bool(self._web_api.add_reaction(message_id, _REACTION_MAP.get(phase, "OK"), self._load_web_config()))
        return False

    def download_attachment(self, message_id: str, file_key: str, *, kind: str = "file",
                            file_name: str = "", target_dir: str = "", chat_id: str = "",
                            max_bytes: int = 0) -> str:
        def _call_web_api() -> str:
            kwargs = {
                "kind": kind,
                "file_name": file_name,
                "target_dir": target_dir,
                "config": self._load_web_config(),
            }
            if max_bytes > 0:
                kwargs["max_bytes"] = max_bytes
            try:
                return self._web_api.download_resource(message_id, file_key, chat_id, **kwargs)
            except TypeError:
                kwargs.pop("max_bytes", None)
                return self._web_api.download_resource(message_id, file_key, chat_id, **kwargs)

        if self._should_use_ch3_directly(chat_id) and hasattr(self._web_api, "download_resource"):
            return _call_web_api()

        # 优先走 Bot OpenAPI 直连（支持 Content-Length 与流式 max_bytes 精确限流，免经 sidecar 排队）
        if str(message_id).startswith("om_") and not str(chat_id).isdigit():
            dest_dir = target_dir or os.path.join(os.path.dirname(os.path.dirname(PLUGIN_ROOT)), "downloads")
            try:
                from ...paths import data_dir as _data_dir
                dest_dir = target_dir or _data_dir("inbound")
            except Exception:
                pass
            os.makedirs(dest_dir, exist_ok=True)
            raw_name = (file_name or "").strip()
            is_gen = not raw_name or raw_name.startswith(f"{message_id}.")
            if not raw_name:
                ext = {"image": ".jpg", "voice": ".opus", "video": ".mp4"}.get(kind, ".bin")
                raw_name = f"{message_id}{ext}"
            safe = "".join(ch for ch in raw_name if ch not in '\\/:*?"<>|').strip()[:120] or f"{message_id}.bin"
            base_dest = os.path.join(dest_dir, safe)
            if is_gen and os.path.isfile(base_dest) and os.path.getsize(base_dest) > 0:
                return base_dest
            import uuid as _uuid
            from ...file_dedupe import commit_temp_file

            tmp_dest = os.path.join(dest_dir, f".{_uuid.uuid4().hex}.part")
            limit = max_bytes if max_bytes > 0 else feishu_openapi.MAX_DOWNLOAD_BYTES
            try:
                res = feishu_openapi.download_resource(
                    message_id, file_key, kind=kind, dest_path=tmp_dest, max_bytes=limit,
                )
                if res.get("ok") and res.get("path") and os.path.isfile(str(res["path"])):
                    return commit_temp_file(str(res["path"]), dest_dir, safe, allow_reuse=is_gen)
            finally:
                if os.path.exists(tmp_dest):
                    try:
                        os.unlink(tmp_dest)
                    except OSError:
                        pass
            err = str(res.get("error") or "")
            # 明确的体积超限 / 业务错误（如 234003 File not in msg）直接抛出，不盲目降级掩盖原因
            if any(tok in err for tok in ("超过", "234003", "File not in msg")):
                raise RuntimeError(err)

        if self._bot_alive() and hasattr(self._official, "download_attachment"):
            try:
                path = self._official.download_attachment(
                    message_id, file_key, kind=kind, file_name=file_name, target_dir=target_dir
                )
                if path:
                    return path
            except Exception:
                if self._mode() != "user":
                    raise
        if hasattr(self._web_api, "download_resource"):
            return _call_web_api()
        return ""

    def transcribe_voice(self, audio_path: str) -> dict[str, Any]:
        """调用飞书官方 speech_to_text/v1/speech/file_recognize 将语音转为文字（Bot 与 User 通道共用）。"""
        return feishu_openapi.recognize_speech(audio_path)

    def _get_group_members(self, chat_id: str) -> list[dict]:
        now = time.time()
        cached = self._member_cache.get(chat_id)
        if cached and (now - cached[0]) < MEMBER_CACHE_TTL_SEC:
            return cached[1]
        members: list[dict] = []
        if not self._should_use_ch3_directly(chat_id):
            req = getattr(self._official, "request", None)
            if callable(req):
                resp = req({"type": "rpc", "method": "chat_members", "params": {"chat_id": chat_id}}, timeout=10.0)
                members = list(((resp.get("data") or {}).get("members") or [])) if resp.get("ok") else []
        if not members and hasattr(self._web_api, "pull_chat_members"):
            members = list(self._web_api.pull_chat_members(chat_id, self._load_web_config()) or [])
        self._member_cache[chat_id] = (now, members)
        return members

    def resolve_mentions(self, chat_id: str, text: str, mentions: list[dict[str, Any]] | None = None) -> str:
        """5.4 / 5.5 被 @ 人画像补全：优先用事件自带 mentions 的精确 ID，否则查本群成员（5 分钟缓存），同名列出、查不到写未匹配。"""
        if not text or "@" not in text:
            return text

        structured_by_name: dict[str, list[dict[str, Any]]] = {}
        for m in mentions or []:
            if not isinstance(m, dict):
                continue
            mname = str(m.get("name") or "").strip()
            if mname:
                structured_by_name.setdefault(mname, []).append(m)

        bot_names: set[str] = set()
        for bname in (self._bot_display_name(),):
            if bname:
                bot_names.add(bname)

        members_loaded = False
        members: list[dict] = []

        def _members() -> list[dict]:
            nonlocal members_loaded, members
            if not members_loaded:
                members_loaded = True
                members = self._get_group_members(chat_id)
            return members

        def repl(match: re.Match) -> str:
            token = match.group(1)
            if token in {"所有人", "all", "_all"}:
                return match.group(0)
            sm_list = structured_by_name.get(token) or []
            if sm_list:
                if any(bool(m.get("is_bot")) for m in sm_list):
                    return f"@{token}（助手）"
                oids = [str(m.get("open_id") or m.get("id") or "").strip() for m in sm_list]
                oids = [x for x in dict.fromkeys(oids) if x]
                if len(oids) == 1:
                    return f"@{token}（ID:{oids[0]}）"
                if len(oids) > 1:
                    return f"@{token}（ID:{' / '.join(oids[:5])}）"
            if token in bot_names:
                return f"@{token}（助手）"
            mem = _members()
            if not mem:
                return match.group(0)
            hits = [m for m in mem if str(m.get("name") or "").strip() == token]
            if not hits:
                return f"@{token}（本群未匹配）"
            if len(hits) == 1:
                uid = str(hits[0].get("id") or "未知ID")
                return f"@{token}（ID:{uid}）"
            ids = " / ".join(str(m.get("id") or "未知") for m in hits[:5])
            return f"@{token}（群内同名共 {len(hits)} 人：{ids}，请确认）"

        return _AT_TOKEN_RE.sub(repl, text)

    # ------------------------------------------------------------------ 唯一发送路由与降级链
    def send(self, delivery: Delivery) -> SendResult:
        """双主通道隔离路由：
        - Bot 模式：通道 1（Bot OpenAPI）；仅跨租户拒收码允许可选降级；
        - User 模式（数字 chatId / 关闭通道 1 优选 / 通道 1 离线）：直连通道 3（Web API 全栈）；
        - User 模式（开启通道 1 优选且 `oc_xxx` 通道 1 在线）：通道 1 优先加速 → 拒收/超时无缝落通道 3 → 可选通道 4 DOM 兜底。
        """
        chat_id = delivery.conversation.chat_id
        chat_name = str((delivery.meta or {}).get("chat_name") or "")

        # 路径 A：User 模式直走通道 3（不碰通道 1）
        if self._should_use_ch3_directly(chat_id):
            web_api_res, web_api_detail = self._try_web_api_with_detail(delivery, chat_id, chat_name)
            if web_api_res is not None:
                return web_api_res
            # 缺少数字 chatId 映射 / Cookie / 限流等前置失败禁止降级到浏览器 DOM，防按名字盲发错人
            no_mapping_oc = (
                str(chat_id).startswith("oc_")
                and hasattr(self._web_api, "numeric_chat_id")
                and not self._web_api.numeric_chat_id(chat_id, chat_name)
            )
            if _web_api_blocks_dom_fallback(web_api_detail) or no_mapping_oc:
                err = web_api_detail or f"webapi: 会话 {chat_id} 没有数字 chatId 映射（可能为机器人专属会话），已拒绝降级到浏览器 DOM"
                return SendResult(SendOutcome.FAILED, err, via="web_api")
            # 通道 3 非前置类失败且显式启用 Web DOM 时做最后兜底
            if not (delivery.meta or {}).get("card"):
                dom_res = self._try_web_dom(delivery, chat_id, chat_name)
                if dom_res is not None:
                    return dom_res
            return SendResult(
                SendOutcome.FAILED,
                web_api_detail or "webapi: 通道 3 发送失败（请检查 Cookie 与会话映射）",
                via="web_api",
            )

        # 路径 B：Bot 模式 / User 模式下通道 1 优选加速
        primary = self._official.send(delivery)
        if primary.outcome in {SendOutcome.ACKED, SendOutcome.READBACK}:
            return primary

        detail = primary.detail or ""
        code = primary.code or parse_code(detail)
        should_fallback = is_cross_tenant_error(detail, code) or (
            primary.outcome is SendOutcome.UNKNOWN and "未回执" in detail
        )
        # User 模式下开启通道 1 优选时，Bot 不在会话/无权限等错误也可无缝切到通道 3
        if self._mode() == "user" and str(code) in {"230013", "230006"}:
            should_fallback = True

        # Bot 模式下互动卡片不降级；User 模式下通道 1 发卡片失败可降级为通道 3 编号纯文本卡片
        if (delivery.meta or {}).get("card") and self._mode() != "user":
            return primary

        if not should_fallback:
            return primary

        # 第 2 跳：通道 3 飞书 Web API（纯 HTTP）
        web_api_res, web_api_detail = self._try_web_api_with_detail(delivery, chat_id, chat_name)
        if web_api_res is not None:
            return web_api_res

        # 第 3 跳：通道 4 飞书 Web DOM（经 plugin_bus 调内置 browser-use，仅针对跨租户硬拒码；缺映射/限流不盲降级）
        block_b_dom = any(tok in web_api_detail for tok in ("没有数字 chatId 映射", "缺少映射", "缺少数字 chatId", "限流", "频率", "rate_limit"))
        if is_cross_tenant_error(detail, code) and not (delivery.meta or {}).get("card") and not block_b_dom:
            dom_res = self._try_web_dom(delivery, chat_id, chat_name)
            if dom_res is not None:
                return dom_res

        return primary

    def _try_web_api(self, delivery: Delivery, chat_id: str, chat_name: str) -> SendResult | None:
        res, _ = self._try_web_api_with_detail(delivery, chat_id, chat_name)
        return res

    def _try_web_api_with_detail(self, delivery: Delivery, chat_id: str, chat_name: str) -> tuple[SendResult | None, str]:
        cfg = self._load_web_config()
        tenant = str(cfg.get("tenant") or "").strip()
        if not tenant and not str(chat_id).isdigit():
            return None, "webapi: 未配置租户域名"
        req_cfg = {"tenant": tenant} if tenant else {}
        meta = delivery.meta or {}
        last_err = ""

        def _extract_err(raw: Any) -> str:
            if isinstance(raw, dict):
                return str(raw.get("detail") or raw.get("error") or "").strip()
            return ""

        # 1) 交互卡片降级为编号纯文本卡片（Ask / 审批在 User 模式照常可用）
        if meta.get("card"):
            if not hasattr(self._web_api, "send_card_text"):
                return None, ""
            res = self._web_api.send_card_text(chat_id, meta["card"], chat_name, req_cfg)
            norm = self._normalize_web_api_result(res, chat_id, "")
            return norm, "" if norm is not None else _extract_err(res)

        # 2) 表情贴纸
        if meta.get("sticker_key") and hasattr(self._web_api, "send_sticker"):
            res = self._web_api.send_sticker(chat_id, str(meta["sticker_key"]), chat_name, req_cfg)
            norm = self._normalize_web_api_result(res, chat_id, "")
            return norm, "" if norm is not None else _extract_err(res)

        # 3) 文本（若同时带文本和附件，先发文本再发附件）
        last_ok: SendResult | None = None
        if delivery.text:
            res = self._web_api.send_text(chat_id, delivery.text, chat_name, req_cfg)
            last_ok = self._normalize_web_api_result(res, chat_id, delivery.text)
            if last_ok is None:
                last_err = _extract_err(res)
                if not delivery.attachments:
                    return None, last_err

        # 4) 附件：支持本地图片自动上传 + 本地文件分块上传 + 贴纸
        for att in delivery.attachments or []:
            if att.kind == "image" and hasattr(self._web_api, "send_image"):
                res = self._web_api.send_image(chat_id, att.path or att.file_key, chat_name, req_cfg)
                att_res = self._normalize_web_api_result(res, chat_id, "")
                if att_res is not None:
                    last_ok = att_res
                else:
                    last_err = _extract_err(res) or last_err
            elif att.kind == "sticker" and hasattr(self._web_api, "send_sticker") and att.file_key:
                res = self._web_api.send_sticker(chat_id, att.file_key, chat_name, req_cfg)
                att_res = self._normalize_web_api_result(res, chat_id, "")
                if att_res is not None:
                    last_ok = att_res
                else:
                    last_err = _extract_err(res) or last_err
            elif att.kind == "file" and hasattr(self._web_api, "send_file"):
                fname = att.name or (os.path.basename(att.path) if att.path else "file")
                if att.file_key:
                    res = self._web_api.send_file(chat_id, att.file_key, fname, chat_name, req_cfg)
                elif att.path:
                    res = self._web_api.send_file(chat_id, "", fname, chat_name, req_cfg, path=att.path)
                else:
                    res = {"status": "failed"}
                att_res = self._normalize_web_api_result(res, chat_id, "")
                if att_res is not None:
                    last_ok = att_res
                else:
                    last_err = _extract_err(res) or last_err
        return last_ok, "" if last_ok is not None else last_err

    def _normalize_web_api_result(self, res: dict[str, Any], chat_id: str, text: str) -> SendResult | None:
        if not isinstance(res, dict) or res.get("status") != "sent":
            return None
        mid = str(res.get("message_id") or "").strip()
        if mid:
            return SendResult(SendOutcome.ACKED, str(res.get("detail") or "web_api 确认送达"), via="web_api", message_id=mid)
        if text and self._readback_text(chat_id, text, 8.0):
            return SendResult(SendOutcome.READBACK, "web_api 回查送达", via="web_api")
        if res.get("echo") is True:
            return SendResult(SendOutcome.ACKED, "web_api 网关回显确认", via="web_api")
        if not text:
            return SendResult(SendOutcome.ACKED, str(res.get("detail") or ""), via="web_api")
        return SendResult(SendOutcome.UNKNOWN, "web_api 返回 200 但回查未见消息，不重发", via="web_api")

    def _try_web_dom(self, delivery: Delivery, chat_id: str, chat_name: str) -> SendResult | None:
        if not chat_name:
            return None
        if delivery.attachments:
            att = delivery.attachments[0]
            if att.path:
                res = self._web_dom.send_media(chat_id, chat_name, att.path, att.kind)
                if res.outcome in {SendOutcome.ACKED, SendOutcome.READBACK, SendOutcome.UNKNOWN}:
                    return res
            return None
        if not delivery.text:
            return None
        res = self._web_dom.send_text(chat_id, chat_name, delivery.text)
        if res.outcome in {SendOutcome.ACKED, SendOutcome.READBACK, SendOutcome.UNKNOWN}:
            return res
        return None

    def verify(self, delivery: Delivery) -> SendResult:
        if delivery.text and self._readback_text(delivery.conversation.chat_id, delivery.text, 4.0):
            return SendResult(SendOutcome.READBACK, "回查命中", via="readback")
        return SendResult(SendOutcome.UNREACHABLE, "回查未命中")

    # ------------------------------------------------------------------ 健康度与告警
    def health(self) -> dict[str, Any]:
        official_health = self._official.health() if hasattr(self._official, "health") else {}
        api_health = dict(self._web_api.status()) if hasattr(self._web_api, "status") else {}
        ws_health = self._web_api_ws.health() if self._web_api_ws is not None else {}
        api_health.update(ws_health)
        dom_health = self._web_dom.health()
        mode = self._mode()
        bot_alive = bool(official_health.get("alive"))
        bot_ready = bool(official_health.get("ready", bot_alive))
        user_alive = bool(ws_health.get("ws_alive"))
        overall_alive = bot_alive if mode == "bot" else (user_alive or bot_alive or bool(api_health.get("ready")))
        return {
            **official_health,
            "alive": overall_alive,
            "channel": "feishu",
            "identity": mode,
            "prefer_bot_channel": self._prefer_bot(),
            "subchannels": {
                "bot": {
                    "alive": bot_alive,
                    "ready": bot_ready,
                    "role": "bot_primary" if mode == "bot" else ("preferred_accelerator" if self._prefer_bot() else "standby"),
                    "sent": official_health.get("sent", 0),
                },
                "web_api": {
                    **api_health,
                    "role": "user_primary" if mode == "user" else "standby",
                },
                "web_dom": {
                    **dom_health,
                    "role": "fallback",
                },
            },
        }

    def config_warnings(self) -> list[str]:
        warns: list[str] = []
        mode = self._mode()
        api_info = self._web_api.status() if hasattr(self._web_api, "status") else {}
        ws_info = self._web_api_ws.health() if self._web_api_ws is not None else {}
        dom_info = self._web_dom.health()
        if mode == "user" and not api_info.get("ready"):
            warns.append("当前是我的账号（User）模式，通道 3 飞书 Web 接口缺少登录 Cookie（web-cookies.json），将无法收发消息")
        if mode == "user" and ws_info.get("last_error") and not ws_info.get("ws_alive"):
            warns.append(f"通道 3 实时连接异常：{ws_info.get('last_error')}")
        if dom_info.get("enabled") and not dom_info.get("available"):
            warns.append(f"飞书浏览器兜底已启用但不可用：{dom_info.get('reason') or '请先在浏览器连接设置中配对浏览器'}")
        return warns


def _default_readback_text(chat_id: str, text: str, timeout: float = 8.0) -> bool:
    if str(chat_id).startswith("oc_") and bot_has_recent_text(chat_id, text):
        return True
    try:
        if feishu_web_api.has_recent_text(chat_id, text):
            return True
    except Exception:
        pass
    return False


def _build_official_sidecar(settings: FeishuSettings | None = None) -> SidecarChannel:
    settings = settings or FeishuSettings.from_env()
    env = {
        "PYTHONPATH": PLUGIN_ROOT,
        "FEISHU_APP_ID": settings.app_id,
        "FEISHU_APP_SECRET": settings.app_secret,
        "FEISHU_GROUP_REQUIRE_MENTION": "1" if settings.group_require_mention else "0",
    }
    return SidecarChannel(
        SidecarSpec(
            name="feishu",
            command=[
                sys.executable, "-u",
                os.path.join(PLUGIN_ROOT, "sugar_assistant", "apps", "feishu", "channels", "official_worker.py"),
            ],
            env=env,
            capabilities=FEISHU_CAPABILITIES,
            send_timeout=12.0,
        )
    )


def build_app(channel_config: Any = None, settings: FeishuSettings | None = None) -> FeishuApp:
    bot_enabled = bool(getattr(channel_config, "bot_enabled", True))
    official = _build_official_sidecar(settings) if bot_enabled else _DisabledOfficial()
    return FeishuApp(official=official, channel_config=channel_config)


class _DisabledOfficial:
    """通道 1（Bot）被用户关掉时的空实现：不建子进程、不发不收。"""

    spec = SidecarSpec(name="feishu", command=[])
    display_name = ""

    async def start(self, sink) -> None:
        return None

    async def stop(self) -> None:
        return None

    def health(self) -> dict:
        return {"channel": "feishu", "alive": False, "ready": False, "disabled": True,
                "last_error": "通道 1 已在控制台停用"}

    def send(self, delivery):
        from ...models import SendOutcome, SendResult

        return SendResult(SendOutcome.UNREACHABLE, "通道 1（Bot）已停用")

    def react(self, *args, **kwargs) -> bool:
        return False
