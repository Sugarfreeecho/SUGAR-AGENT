"""微信应用级适配器（基于 vendored `@dsh-wechat/core` iLink Bot 协议）。

对标飞书 `FeishuApp` 与 `dsh-wechat` 能力：
  - 收发文本 + 原生图片/视频/文件（AES-128-ECB 加解密）
  - 入站语音 SILK→WAV 自动转码 + 优先使用服务端转写，缺失时兜底宿主本地语音识别插件
  - 引用消息解析与 500 条持久化缓存
  - 输入中状态指示器（setTyping）
  - token 失效（errcode -14）感知与控制台健康告警
"""
from __future__ import annotations

import json
import os
from typing import Any

from ... import group_history, paths, voice_asr
from ...channels.base import ChannelAppBase, InboundSink
from ...channels.sidecar import SidecarChannel, SidecarSpec
from ...models import Capabilities, Delivery, SendOutcome, SendResult
from ..text_format import sanitize_plain_im_text

PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

WECHAT_CAPABILITIES = Capabilities(
    text=True,
    markdown=False,
    media_in=frozenset({"image", "file", "voice", "video"}),
    media_out=frozenset({"image", "file", "video"}),
    threads=False,
    mentions=False,
    buttons=False,
    cards=False,
    reactions=False,
    typing=True,
    streaming=False,
    edit_message=False,
    proactive=True,
    group=True,
    max_reply_chars=2000,
    quota="window10",
)


def wechat_account_state(data_dir: str = "") -> dict[str, Any]:
    """读取 `<data_dir>/wechat-account.json` 的登录状态摘要（不暴露 token 明文）。"""
    base = data_dir or paths.data_dir()
    state_path = os.getenv("WECHAT_STATE", "").strip() or os.path.join(base, "wechat-account.json")
    if not os.path.isfile(state_path):
        return {"logged_in": False, "account_id": "", "base_url": "", "path": state_path}
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh) or {}
        account = raw.get("account") or (raw.get("accounts") or {}).get("default") or {}
        token = str(account.get("token") or "").strip()
        return {
            "logged_in": bool(token),
            "account_id": str(account.get("accountId") or ""),
            "base_url": str(account.get("baseUrl") or ""),
            "path": state_path,
        }
    except Exception as exc:
        return {"logged_in": False, "account_id": "", "base_url": "", "path": state_path, "error": str(exc)}


def _build_wechat_sidecar(data_dir: str = "") -> SidecarChannel:
    script = os.path.join(PLUGIN_ROOT, "sidecar", "wechat.mjs")
    env = {"SUGAR_DATA_DIR": data_dir or paths.data_dir()}
    return SidecarChannel(
        SidecarSpec(
            name="wechat",
            script=os.path.abspath(script),
            env=env,
            capabilities=WECHAT_CAPABILITIES,
            send_timeout=30.0,
        )
    )


class WeChatApp(ChannelAppBase):
    """微信应用级适配器。"""

    id = "wechat"
    capabilities = WECHAT_CAPABILITIES

    def __init__(
        self,
        *,
        sidecar: Any | None = None,
        channel_config: Any = None,
        data_dir: str = "",
    ) -> None:
        self._data_dir = data_dir
        self._channel_config = channel_config
        self._sidecar = sidecar
        self._started = False
        self._last_error = ""

    def _ensure_sidecar(self) -> Any:
        if self._sidecar is None:
            self._sidecar = _build_wechat_sidecar(self._data_dir)
        return self._sidecar

    async def start(self, sink: InboundSink) -> None:
        state = wechat_account_state(self._data_dir)
        if not state.get("logged_in"):
            self._last_error = "尚未扫码登录微信（请先在控制台点「微信扫码登录」）"
            self._started = False
            return
        self._last_error = ""
        sidecar = self._ensure_sidecar()
        await sidecar.start(sink)
        self._started = True

    async def stop(self) -> None:
        self._started = False
        if self._sidecar is not None:
            await self._sidecar.stop()

    def send(self, delivery: Delivery) -> SendResult:
        if self._sidecar is None:
            return SendResult(SendOutcome.UNREACHABLE, self._last_error or "微信通道未启动")
        return self._sidecar.send(delivery)

    def verify(self, delivery: Delivery) -> SendResult:
        if self._sidecar is not None and hasattr(self._sidecar, "verify"):
            return self._sidecar.verify(delivery)
        return SendResult(SendOutcome.UNREACHABLE, "微信通道不做回读确认")

    def set_typing(self, chat_id: str, typing: bool, *, peer_id: str = "") -> bool:
        if self._sidecar is None or not hasattr(self._sidecar, "set_typing"):
            return False
        return bool(self._sidecar.set_typing(chat_id, typing, peer_id=peer_id))

    def normalize_account(self, account: str) -> str:
        return "default"

    def channel_display_name(self) -> str:
        return "微信"

    def sanitize_outbound(self, text: str, *, kind: str = "final") -> str:
        return sanitize_plain_im_text(text)

    def fetch_recent_history_items(self, chat_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """读取微信本地持久化群历史缓存（wechat-group-history.json），供 4.1 增量去重注入。"""
        base = self._data_dir or paths.data_dir()
        return group_history.load_local_group_history_items(
            os.path.join(base, "wechat-group-history.json"),
            chat_id,
            limit=limit,
            overflow_dir=os.path.join(base, "history_overflow"),
        )

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        items = self.fetch_recent_history_items(chat_id, limit)
        return "\n".join(str(it.get("line") or "") for it in items if it.get("line"))

    def app_system_prompt(self, *, account: str = "", kind: str = "p2p") -> str:
        """微信应用级 + iLink Bot 通道级 System Prompt。"""
        app_line = (
            "[应用：微信] 当前对话在微信内进行。微信是纯文本气泡，不要输出 Markdown 标题、加粗、代码块等语法，"
            "直接用自然短段和口语表达；发送图片或视频会直接显示成照片/视频，其他文件会作为附件发出"
            "（主动发本机文件可调用 sugar_send_file）。"
        )
        ch_line = (
            "[通道：微信 iLink Bot] 受单次对话 10 条回复窗口额度约束，单轮回复尽量精炼合并，"
            "不要拆成多条碎消息空耗额度。"
        )
        return f"{app_line}\n{ch_line}"

    def transcribe_voice(self, audio_path: str) -> dict[str, Any]:
        return voice_asr.transcribe_local_voice(audio_path, channel="wechat")

    def classify_error(self, detail: str) -> tuple[str, str]:
        lower = str(detail or "").lower()
        if "-14" in lower or "stale" in lower or "失效" in lower:
            return "failed", "微信登录态已过期（-14），请在控制台重新扫码登录"
        if "context_token" in lower or "contexttoken" in lower:
            return "failed", "缺少回复凭证 context_token，请让对方先发一条消息续期"
        if "还没有微信登录态" in detail or "未登录" in detail:
            return "failed", "尚未扫码登录微信，请在控制台点「微信扫码登录」"
        if "超过" in detail and "mb" in lower:
            return "failed", "文件超出微信单文件体积上限，请压缩后再发送"
        return super().classify_error(detail)

    def config_warnings(self) -> list[str]:
        warnings: list[str] = []
        state = wechat_account_state(self._data_dir)
        if not state.get("logged_in"):
            warnings.append("微信未登录：请点「扫码登录」绑定账号")
            return warnings
        if self._sidecar is not None:
            sh = self._sidecar.health()
            if sh.get("stale_token"):
                warnings.append("微信登录态已失效（-14），请重新扫码登录")
            elif self._started and not sh.get("alive"):
                err = sh.get("last_error") or "sidecar 已退出"
                warnings.append(f"微信通道未在线：{err}")
        return warnings

    def health(self) -> dict[str, Any]:
        state = wechat_account_state(self._data_dir)
        base: dict[str, Any] = {
            "channel": "wechat",
            "started": self._started,
            "ready": False,
            "alive": False,
            "logged_in": bool(state.get("logged_in")),
            "account_id": state.get("account_id") or "",
            "stale_token": False,
            "sent": 0,
            "failed": 0,
            "last_error": self._last_error,
        }
        if self._sidecar is not None:
            sh = self._sidecar.health()
            base.update({
                "started": bool(sh.get("started") or self._started),
                "ready": bool(sh.get("ready")),
                "alive": bool(sh.get("alive")),
                "stale_token": bool(sh.get("stale_token")),
                "sent": int(sh.get("sent") or 0),
                "failed": int(sh.get("failed") or 0),
                "last_error": str(sh.get("last_error") or self._last_error),
            })
            if sh.get("account") and not base["account_id"]:
                base["account_id"] = str(sh["account"])
        base["warnings"] = self.config_warnings()
        return base


def build_app(channel_config: Any = None, *, data_dir: str = "") -> WeChatApp:
    return WeChatApp(channel_config=channel_config, data_dir=data_dir)
