"""QQ 应用级适配器（基于腾讯官方 `@tencent-connect/qqbot-nodejs`）。

对标飞书 `FeishuApp` 与 `dsh-qq-plugin` 能力：
  - 支持私聊（c2c）与群聊 @ 机器人（group）双向收发
  - 入站图片/文件/语音/视频自动下载落盘，语音优先拿服务端 WAV 与 `asr_refer_text` 转写
  - 若服务端未给转写，自动兜底宿主本地「语音输入与朗读」插件识别
  - 引用消息解析（优先 `msgElements` 原文 + 500 条本地 refIdx 缓存）
  - 出站被动回复优先（5 分钟 4 次上限）→ 自动降级主动推送；原生图片/视频/文件发送
  - 凭据使用 DPAPI 加密存储在 `data/credentials.json`（兼容 `QQBOT_APP_ID` / `QQBOT_APP_SECRET` 环境变量）
"""
from __future__ import annotations

import os
from typing import Any

from ... import group_history, paths, secrets as secret_store, voice_asr
from ...channels.base import ChannelAppBase, InboundSink
from ...channels.sidecar import SidecarChannel, SidecarSpec
from ...models import Capabilities, Delivery, SendOutcome, SendResult
from ..text_format import sanitize_plain_im_text

PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

QQ_CAPABILITIES = Capabilities(
    text=True,
    markdown=False,
    media_in=frozenset({"image", "file", "voice", "video"}),
    media_out=frozenset({"image", "file", "video"}),
    threads=False,
    mentions=True,
    buttons=False,
    cards=False,
    reactions=False,
    typing=True,
    streaming=False,
    edit_message=False,
    proactive=True,
    group=True,
    max_reply_chars=2000,
    quota="rate",
)


def qq_credentials_state() -> dict[str, Any]:
    """返回 QQ 凭据摘要（绝不回显 AppSecret 明文）。"""
    fn = getattr(secret_store, "qq_credentials", None)
    if callable(fn):
        creds = fn()
    else:
        creds = {
            "app_id": os.getenv("QQBOT_APP_ID", "").strip(),
            "app_secret": os.getenv("QQBOT_APP_SECRET", "").strip(),
            "user_openid": "",
        }
    app_id = creds.get("app_id", "")
    has_secret = bool(creds.get("app_secret"))
    return {
        "has_credentials": bool(app_id and has_secret),
        "app_id": app_id,
        "has_secret": has_secret,
        "user_openid": creds.get("user_openid", ""),
    }


def _build_qq_sidecar(app_id: str, app_secret: str, *, data_dir: str = "") -> SidecarChannel:
    script = os.path.join(PLUGIN_ROOT, "sidecar", "qq.mjs")
    env = {
        "QQBOT_APP_ID": app_id,
        "QQBOT_APP_SECRET": app_secret,
        "SUGAR_DATA_DIR": data_dir or paths.data_dir(),
    }
    return SidecarChannel(
        SidecarSpec(
            name="qq",
            script=os.path.abspath(script),
            env=env,
            capabilities=QQ_CAPABILITIES,
            send_timeout=30.0,
        )
    )


class QQApp(ChannelAppBase):
    """QQ 机器人应用级适配器。"""

    id = "qq"
    capabilities = QQ_CAPABILITIES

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

    async def start(self, sink: InboundSink) -> None:
        if self._sidecar is None:
            creds = secret_store.qq_credentials()
            app_id = creds.get("app_id", "")
            app_secret = creds.get("app_secret", "")
            if not app_id or not app_secret:
                self._last_error = "未配置 QQ 机器人凭据（请在控制台点「QQ 扫码绑定」或填写 AppID/AppSecret）"
                self._started = False
                return
            self._sidecar = _build_qq_sidecar(app_id, app_secret, data_dir=self._data_dir)
        self._last_error = ""
        await self._sidecar.start(sink)
        self._started = True

    async def stop(self) -> None:
        self._started = False
        if self._sidecar is not None:
            await self._sidecar.stop()

    def send(self, delivery: Delivery) -> SendResult:
        if self._sidecar is None:
            return SendResult(SendOutcome.UNREACHABLE, self._last_error or "QQ 通道未启动")
        return self._sidecar.send(delivery)

    def verify(self, delivery: Delivery) -> SendResult:
        if self._sidecar is not None and hasattr(self._sidecar, "verify"):
            return self._sidecar.verify(delivery)
        return SendResult(SendOutcome.UNREACHABLE, "QQ 通道不做回读确认")

    def set_typing(self, chat_id: str, typing: bool, *, peer_id: str = "") -> bool:
        if self._sidecar is None or not hasattr(self._sidecar, "set_typing"):
            return False
        return bool(self._sidecar.set_typing(chat_id, typing, peer_id=peer_id))

    def normalize_account(self, account: str) -> str:
        return "default"

    def channel_display_name(self) -> str:
        return "QQ"

    def sanitize_outbound(self, text: str, *, kind: str = "final") -> str:
        return sanitize_plain_im_text(text)

    def fetch_recent_history_items(self, chat_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """读取 QQ 本地持久化群历史缓存（qq-group-history.json），供 4.1 增量去重注入。"""
        base = self._data_dir or paths.data_dir()
        return group_history.load_local_group_history_items(
            os.path.join(base, "qq-group-history.json"),
            chat_id,
            limit=limit,
            overflow_dir=os.path.join(base, "history_overflow"),
        )

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        items = self.fetch_recent_history_items(chat_id, limit)
        return "\n".join(str(it.get("line") or "") for it in items if it.get("line"))

    def resolve_mentions(self, chat_id: str, text: str, mentions: list[dict[str, Any]] | None = None) -> str:
        """QQ 群聊 @ 成员补全：保留正文中的 @别人，若 QQ 网关剥掉了正文里的 @ 标记但 mentions 里有记录，则补注被 @ 成员。"""
        if not mentions:
            return text
        extra_tags: list[str] = []
        out = text or ""
        for m in mentions:
            if not isinstance(m, dict):
                continue
            if m.get("is_self") or m.get("is_bot"):
                continue
            name = str(m.get("name") or "").strip()
            uid = str(m.get("open_id") or m.get("id") or "").strip()
            if not name and not uid:
                continue
            label = name or uid
            tag = f"@{label}（ID:{uid}）" if (uid and label != uid) else f"@{label}"
            if name and f"@{name}" in out:
                if f"@{name}（ID:" not in out and uid and name != uid:
                    out = out.replace(f"@{name}", tag)
            elif uid and f"@{uid}" in out:
                if label != uid:
                    out = out.replace(f"@{uid}", tag)
            else:
                extra_tags.append(tag)
        if extra_tags:
            prefix = f"[同时@了：{' '.join(dict.fromkeys(extra_tags))}]"
            out = f"{prefix}\n{out}" if out else prefix
        return out

    def app_system_prompt(self, *, account: str = "", kind: str = "p2p") -> str:
        """QQ 应用级 + QQ 官方机器人通道级 System Prompt。"""
        app_line = (
            "[应用：QQ] 当前对话在 QQ 内进行。默认是纯文本气泡，不要输出 Markdown 标题、加粗、代码块等语法，"
            "直接用自然短段和口语表达；发送图片或视频会显示成照片/视频，其他文件作为附件发送"
            "（单文件上限 20MB，主动发本机文件可调用 sugar_send_file）。"
        )
        ch_line = (
            "[通道：QQ 官方机器人] 受 QQ 5 分钟 / 4 条被动回复窗口限制，单轮回复尽量简洁聚焦、一次说清；"
            "群聊中仅在被 @ 时触发回复。"
        )
        return f"{app_line}\n{ch_line}"

    def transcribe_voice(self, audio_path: str) -> dict[str, Any]:
        return voice_asr.transcribe_local_voice(audio_path, channel="qq")

    def classify_error(self, detail: str) -> tuple[str, str]:
        lower = str(detail or "").lower()
        if any(tok in lower for tok in ("11244", "invalid appsecret", "unauthorized", "401", "token")):
            return "failed", "QQ AppID / AppSecret 无效或已失效，请在控制台重新扫码绑定或核对凭据"
        if any(tok in lower for tok in ("304023", "22009", "passive", "被动")):
            return "failed", "QQ 被动回复次数或 5 分钟窗口已用尽，请让对方再发一条消息或改用主动推送"
        if any(tok in lower for tok in ("304045", "304046", "proactive", "主动")):
            return "failed", "QQ 主动推送额度已达上限（每月/每日配额）"
        if "20" in lower and ("mib" in lower or "mb" in lower or "size" in lower or "大" in detail):
            return "failed", "文件超出 QQ 单文件体积限制（20MB），请压缩后再发送"
        return super().classify_error(detail)

    def config_warnings(self) -> list[str]:
        warnings: list[str] = []
        cstate = qq_credentials_state()
        if not cstate.get("has_credentials"):
            warnings.append("QQ 未配置凭据：请点「扫码绑定」或填写 AppID/AppSecret")
            return warnings
        if self._sidecar is not None:
            sh = self._sidecar.health()
            if self._started and not sh.get("alive"):
                err = sh.get("last_error") or "sidecar 已退出"
                warnings.append(f"QQ 通道未在线：{err}")
        return warnings

    def health(self) -> dict[str, Any]:
        cstate = qq_credentials_state()
        base: dict[str, Any] = {
            "channel": "qq",
            "started": self._started,
            "ready": False,
            "alive": False,
            "has_credentials": bool(cstate.get("has_credentials")),
            "app_id": cstate.get("app_id") or "",
            "user_openid": cstate.get("user_openid") or "",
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
                "sent": int(sh.get("sent") or 0),
                "failed": int(sh.get("failed") or 0),
                "last_error": str(sh.get("last_error") or self._last_error),
            })
        base["warnings"] = self.config_warnings()
        return base


def build_app(channel_config: Any = None, *, data_dir: str = "") -> QQApp:
    return QQApp(channel_config=channel_config, data_dir=data_dir)
