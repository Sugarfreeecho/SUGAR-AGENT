"""飞书应用路由器（标杆 ChannelApp 实现）。

单一职责编排：
  1. 统一四条物理通道：Bot 长连接 / User-CLI（官方子进程）→ Web API（可选加速）→ Web DOM（browser-use 兜底）；
  2. 唯一有序降级链：仅当官方通道返回跨租户码（230002/230027/230038）或主通道超时且为文本/文件时触发降级，
     彻底消除旧版 runtime.py 与 feishu_worker.py 的双重重叠降级；
  3. 承接全部飞书应用级能力：账号归一化、首轮历史拉取、Reaction 标签回执、按需附件下载、
     本群成员 5 分钟缓存 @ 补全（含同名列出不猜）、飞书出站净化、四子通道健康度与告警。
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
from .channels.web_dom import FeishuWebDomChannel
from .config import load_web_config
from .errors import FEISHU_ERRORS, is_cross_tenant_error, parse_code
from .history import recent as fetch_history_recent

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


class FeishuApp(ChannelAppBase):
    """飞书应用级适配器（四通道唯一收口）。"""

    id = "feishu"
    capabilities = FEISHU_CAPABILITIES

    def __init__(
        self,
        *,
        official: Any | None = None,
        web_dom: FeishuWebDomChannel | None = None,
        web_api_module: Any = feishu_web_api,
        web_config_loader: Callable[[], dict[str, Any]] = load_web_config,
        readback_text_fn: Callable[[str, str, float], bool] | None = None,
        channel_config: Any = None,
    ) -> None:
        self._official = official or _build_official_sidecar()
        self._web_dom = web_dom or FeishuWebDomChannel(config_loader=web_config_loader)
        self._web_api = web_api_module
        self._load_web_config = web_config_loader
        self._readback_text = readback_text_fn or _default_readback_text
        self._channel_config = channel_config
        self._member_cache: dict[str, tuple[float, list[dict]]] = {}
        self.started = False

    @property
    def spec(self):
        return self._official.spec

    # ------------------------------------------------------------------ 生命周期
    async def start(self, sink: InboundSink) -> None:
        try:
            self._web_dom.bind_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        await self._official.start(sink)
        self.started = True

    async def stop(self) -> None:
        self.started = False
        await self._official.stop()

    # ------------------------------------------------------------------ 应用钩子
    def normalize_account(self, account: str) -> str:
        if account in {"bot", "user"}:
            return "default"
        return account or "default"

    def assistant_display_name(self) -> str:
        name = getattr(self._official, "display_name", "") or os.getenv("FEISHU_BOT_NAME", "")
        return str(name).strip()

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        return fetch_history_recent(chat_id, limit)

    def classify_error(self, detail: str) -> tuple[str, str]:
        code = parse_code(detail)
        if code and code in FEISHU_ERRORS:
            return FEISHU_ERRORS[code]
        return super().classify_error(detail)

    def sanitize_outbound(self, text: str, *, kind: str = "final") -> str:
        """12.5 / 12.6 飞书通道出站净化：剥离零宽字符、规范换行。"""
        cleaned = _ZERO_WIDTH_RE.sub("", str(text or ""))
        return cleaned.replace("\r\n", "\n")

    def react(self, chat_id: str, message_id: str, phase: str) -> bool:
        return bool(self._official.react(chat_id, message_id, phase))

    def download_attachment(self, message_id: str, file_key: str, *, kind: str = "file",
                            file_name: str = "", target_dir: str = "") -> str:
        return self._official.download_attachment(
            message_id, file_key, kind=kind, file_name=file_name, target_dir=target_dir
        )

    def _get_group_members(self, chat_id: str) -> list[dict]:
        now = time.time()
        cached = self._member_cache.get(chat_id)
        if cached and (now - cached[0]) < MEMBER_CACHE_TTL_SEC:
            return cached[1]
        req = getattr(self._official, "request", None)
        if not callable(req):
            return []
        resp = req({"type": "rpc", "method": "chat_members", "params": {"chat_id": chat_id}}, timeout=10.0)
        members = list(((resp.get("data") or {}).get("members") or [])) if resp.get("ok") else []
        self._member_cache[chat_id] = (now, members)
        return members

    def resolve_mentions(self, chat_id: str, text: str, mentions: list[dict[str, Any]] | None = None) -> str:
        """5.4 / 5.5 被 @ 人画像补全：只查本群成员（5 分钟缓存），同名列出、查不到写未匹配。"""
        if not text or "@" not in text:
            return text
        members = self._get_group_members(chat_id)
        if not members:
            return text

        def repl(match: re.Match) -> str:
            token = match.group(1)
            if token in {"所有人", "all", "_all"}:
                return match.group(0)
            hits = [m for m in members if str(m.get("name") or "").strip() == token]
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
        """唯一降级链：官方通道(bot/user-cli) → Web API(可选加速) → Web DOM(browser-use)。"""
        primary = self._official.send(delivery)
        if primary.outcome in {SendOutcome.ACKED, SendOutcome.READBACK}:
            return primary

        # 卡片不降级到 Web API / Web DOM（平台边界）
        if (delivery.meta or {}).get("card"):
            return primary

        detail = primary.detail or ""
        code = primary.code or parse_code(detail)
        should_fallback = is_cross_tenant_error(detail, code) or (
            primary.outcome is SendOutcome.UNKNOWN and "未回执" in detail
        )
        if not should_fallback:
            return primary

        chat_id = delivery.conversation.chat_id
        chat_name = str((delivery.meta or {}).get("chat_name") or "")

        # 第 2 跳：飞书 Web API（纯 HTTP，优先于开浏览器）
        web_api_res = self._try_web_api(delivery, chat_id, chat_name)
        if web_api_res is not None:
            return web_api_res

        # 第 3 跳：飞书 Web DOM（经 plugin_bus 调内置 browser-use，仅针对跨租户硬拒码）
        if is_cross_tenant_error(detail, code):
            dom_res = self._try_web_dom(delivery, chat_id, chat_name)
            if dom_res is not None:
                return dom_res

        return primary

    def _try_web_api(self, delivery: Delivery, chat_id: str, chat_name: str) -> SendResult | None:
        cfg = self._load_web_config()
        tenant = str(cfg.get("tenant") or "").strip()
        if not tenant:
            return None
        # Web API 不支持发送本地图片（key 命名空间不同）
        if delivery.attachments:
            att = delivery.attachments[0]
            if att.kind == "file" and att.file_key:
                res = self._web_api.send_file(chat_id, att.file_key, att.name or os.path.basename(att.path),
                                              chat_name, {"tenant": tenant})
                if res.get("status") == "sent":
                    return SendResult(SendOutcome.ACKED, str(res.get("detail") or ""), via="web_api")
            return None
        if not delivery.text:
            return None
        res = self._web_api.send_text(chat_id, delivery.text, chat_name, {"tenant": tenant})
        if res.get("status") == "sent":
            if self._readback_text(chat_id, delivery.text, 8.0):
                return SendResult(SendOutcome.READBACK, "web_api 回查送达", via="web_api")
            return SendResult(SendOutcome.UNKNOWN, "web_api 返回 200 但回查未见消息，不重发", via="web_api")
        return None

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
            return SendResult(SendOutcome.READBACK, "lark-cli 回查命中", via="readback")
        return SendResult(SendOutcome.UNREACHABLE, "回查未命中")

    # ------------------------------------------------------------------ 健康度与告警
    def health(self) -> dict[str, Any]:
        official_health = self._official.health() if hasattr(self._official, "health") else {}
        api_health = self._web_api.status()
        dom_health = self._web_dom.health()
        return {
            **official_health,
            "channel": "feishu",
            "identity": identity_mode.current(),
            "subchannels": {
                "bot": {"alive": bool(official_health.get("alive")), "sent": official_health.get("sent", 0)},
                "user_cli": {"enabled": identity_mode.current() == "user", "chats": len(identity_mode.chats())},
                "web_api": api_health,
                "web_dom": dom_health,
            },
        }

    def config_warnings(self) -> list[str]:
        warns: list[str] = []
        mode = identity_mode.current()
        api_info = self._web_api.status()
        dom_info = self._web_dom.health()
        if mode == "user" and not dom_info.get("enabled") and not api_info.get("ready"):
            warns.append("当前是账户主身份，飞书 Web 接口与内置浏览器兜底均不可用：跨租户单聊将无法发送")
        if dom_info.get("enabled") and not dom_info.get("available"):
            warns.append(f"飞书浏览器兜底已启用但不可用：{dom_info.get('reason') or '请先在浏览器连接设置中配对浏览器'}")
        if mode == "user" and not api_info.get("ready") and dom_info.get("available"):
            warns.append("飞书 Web 接口未就绪（缺 Cookie 或数字 chatId 映射），跨租户单聊将直落 browser-use DOM")
        return warns


def _default_readback_text(chat_id: str, text: str, timeout: float = 8.0) -> bool:
    from .channels.official_worker import _readback_text

    return _readback_text(chat_id, text, timeout=timeout)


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
    return FeishuApp(official=_build_official_sidecar(settings), channel_config=channel_config)
