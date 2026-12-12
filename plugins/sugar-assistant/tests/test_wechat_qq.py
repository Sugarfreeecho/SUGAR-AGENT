"""微信与 QQ 通道完整能力验证测试（对标飞书通道 + dsh-wechat / dsh-qq-plugin）。"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from sugar_assistant import paths, secrets as secret_store, voice_asr  # noqa: E402
from sugar_assistant.apps.qq import QQ_CAPABILITIES, QQApp  # noqa: E402
from sugar_assistant.apps.text_format import sanitize_plain_im_text  # noqa: E402
from sugar_assistant.apps.wechat import WECHAT_CAPABILITIES, WeChatApp  # noqa: E402
from sugar_assistant.channels.sidecar import SidecarChannel, SidecarSpec  # noqa: E402
from sugar_assistant.config import ChannelConfig, Config  # noqa: E402
from sugar_assistant.models import (  # noqa: E402
    Attachment,
    Capabilities,
    ChannelId,
    ConversationRef,
    Delivery,
    Inbound,
    Principal,
    SendOutcome,
    SendResult,
)
from sugar_assistant.plugin import build_adapters, create_runtime  # noqa: E402


class _FakeHost:
    def __init__(self, work_dir: str) -> None:
        self.work_dir = work_dir
        self.submitted: list[tuple[str, str]] = []
        self._seq = 0

    def create_session(self, title: str, **kwargs) -> str:
        self._seq += 1
        return f"sess-{self._seq}"

    def submit(self, session_id: str, text: str, *, op_id: str = "", actor=None) -> None:
        self.submitted.append((session_id, text))

    def session_state(self, session_id: str) -> dict:
        return {"busy": False, "work_dir": self.work_dir}


def test_sanitize_plain_im_text():
    raw = (
        "### 本周总结\n\n"
        "- **已完成**：`微信` 与 ~~旧版~~ [报告(14).md](D:\\work\\dir with space\\报告(14).md)\n"
        "- 参考文档：[官网](https://example.com/docs)\n"
        "> 结论先说\u200b\ufeff\n\n"
        "```python\nprint('hi')\n```"
    )
    out = sanitize_plain_im_text(raw)
    assert "【本周总结】" in out
    assert "• 已完成：微信 与 旧版 报告(14).md" in out
    assert "D:\\work" not in out
    assert "官网（https://example.com/docs）" in out
    assert "▎ 结论先说" in out
    assert "\u200b" not in out and "\ufeff" not in out
    assert "```" not in out and "print('hi')" in out


def test_qq_secrets_roundtrip_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "data_dir", lambda: str(tmp_path))
    monkeypatch.delenv("QQBOT_APP_ID", raising=False)
    monkeypatch.delenv("QQBOT_APP_SECRET", raising=False)

    assert secret_store.qq_credentials() == {"app_id": "", "app_secret": "", "user_openid": ""}

    # Env fallback
    monkeypatch.setenv("QQBOT_APP_ID", "1020001")
    monkeypatch.setenv("QQBOT_APP_SECRET", "env-sec")
    assert secret_store.qq_credentials()["app_id"] == "1020001"
    assert secret_store.qq_credentials()["app_secret"] == "env-sec"

    # Saved credentials take precedence & encrypt secret on Windows
    cred_path = secret_store.save_qq("1029999", "super-secret-xyz", user_openid="openid-abc")
    raw_text = Path(cred_path).read_text(encoding="utf-8")
    if os.name == "nt":
        assert "super-secret-xyz" not in raw_text
        assert "app_secret_dpapi" in raw_text

    loaded = secret_store.qq_credentials()
    assert loaded == {"app_id": "1029999", "app_secret": "super-secret-xyz", "user_openid": "openid-abc"}

    secret_store.clear_qq()
    assert secret_store.qq_credentials()["app_id"] == "1020001"


def test_wechat_app_capabilities_health_and_errors(tmp_path, monkeypatch):
    assert WECHAT_CAPABILITIES.typing is True
    assert {"image", "file", "voice", "video"} <= WECHAT_CAPABILITIES.media_in
    assert {"image", "file", "video"} <= WECHAT_CAPABILITIES.media_out
    assert WECHAT_CAPABILITIES.quota == "window10"

    app = WeChatApp(data_dir=str(tmp_path))
    # Without login file, start() degrades gracefully without crashing
    asyncio.run(app.start(lambda _inb: asyncio.sleep(0)))
    h = app.health()
    assert h["logged_in"] is False
    assert any("微信未登录" in w for w in h["warnings"])

    # Create login state
    (tmp_path / "wechat-account.json").write_text(
        json.dumps({"account": {"accountId": "wx_bot_1", "token": "tok_123", "baseUrl": "https://ilink.test"}}),
        encoding="utf-8",
    )
    fake_sidecar = SimpleNamespace(
        started=False,
        typing_calls=[],
        health=lambda: {"started": True, "ready": True, "alive": True, "stale_token": False, "sent": 2, "failed": 0, "last_error": ""},
        set_typing=lambda chat_id, typing, peer_id="": fake_sidecar.typing_calls.append((chat_id, typing, peer_id)) or True,
    )
    app2 = WeChatApp(sidecar=fake_sidecar, data_dir=str(tmp_path))
    assert app2.health()["logged_in"] is True
    assert app2.health()["account_id"] == "wx_bot_1"
    assert app2.set_typing("peer_1", True, peer_id="peer_1") is True
    assert fake_sidecar.typing_calls == [("peer_1", True, "peer_1")]

    status, hint = app2.classify_error("send failed errcode=-14 stale")
    assert status == "failed" and "-14" in hint

    monkeypatch.setattr(voice_asr, "transcribe_local_voice", lambda path, channel="im": {"ok": True, "text": "你好微信", "duration_sec": 1.2, "via": "voice_input_plugin"})
    res = app2.transcribe_voice("dummy.wav")
    assert res["ok"] is True and res["text"] == "你好微信"


def test_qq_app_capabilities_health_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "data_dir", lambda: str(tmp_path))
    monkeypatch.delenv("QQBOT_APP_ID", raising=False)
    monkeypatch.delenv("QQBOT_APP_SECRET", raising=False)

    assert QQ_CAPABILITIES.typing is True
    assert QQ_CAPABILITIES.group is True
    assert {"image", "file", "voice", "video"} <= QQ_CAPABILITIES.media_in
    assert {"image", "file", "video"} <= QQ_CAPABILITIES.media_out
    assert QQ_CAPABILITIES.quota == "rate"

    app = QQApp(data_dir=str(tmp_path))
    asyncio.run(app.start(lambda _inb: asyncio.sleep(0)))
    h = app.health()
    assert h["has_credentials"] is False
    assert any("QQ 未配置凭据" in w for w in h["warnings"])

    secret_store.save_qq("1028888", "sec-8888", user_openid="u-open-1")
    h2 = app.health()
    assert h2["has_credentials"] is True
    assert h2["app_id"] == "1028888"
    assert h2["user_openid"] == "u-open-1"

    assert app.classify_error("HTTP 401 11244 invalid appsecret")[0] == "failed"
    assert "被动回复" in app.classify_error("bizCode 304023 passive limit")[1]
    assert "20MB" in app.classify_error("file exceeds 20 MiB size limit")[1]


def test_build_adapters_wires_wechat_and_qq(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "data_dir", lambda: str(tmp_path))
    cfg = Config(
        channels={
            "wechat": ChannelConfig(name="wechat", enabled=True, quota="window10"),
            "qq": ChannelConfig(name="qq", enabled=True, quota="rate"),
        }
    )
    adapters = build_adapters(cfg)
    assert isinstance(adapters["wechat"], WeChatApp)
    assert isinstance(adapters["qq"], QQApp)


def test_runtime_voice_server_transcript_skips_local_and_missing_falls_back(tmp_path):
    class _MockAdapter:
        def __init__(self, cid: str) -> None:
            self.id = cid
            self.capabilities = WECHAT_CAPABILITIES if cid == "wechat" else QQ_CAPABILITIES
            self.asr_calls: list[str] = []
            self.typing_events: list[tuple[str, bool]] = []
            self.sent: list[Delivery] = []

        def send(self, delivery: Delivery) -> SendResult:
            self.sent.append(delivery)
            return SendResult(SendOutcome.ACKED, "ok", via=self.id)

        def verify(self, delivery: Delivery) -> SendResult:
            return SendResult(SendOutcome.ACKED, "ok")

        def set_typing(self, chat_id: str, typing: bool, *, peer_id: str = "") -> bool:
            self.typing_events.append((chat_id, typing))
            return True

        def transcribe_voice(self, audio_path: str) -> dict:
            self.asr_calls.append(audio_path)
            return {"ok": True, "text": "本地语音识别结果", "duration_sec": 2.3, "via": "voice_input_plugin"}

    qq_adapter = _MockAdapter("qq")
    host = _FakeHost(str(tmp_path))
    cfg = Config(channels={"qq": ChannelConfig(name="qq", enabled=True, quota="none", allow=["u1"])})
    rt = create_runtime(cfg, host, adapters={"qq": qq_adapter}, state_dir=str(tmp_path / "state"))

    wav1 = tmp_path / "v1.wav"
    wav1.write_bytes(b"RIFF0000WAVE")
    # 1) Voice WITH server-side transcript -> skips local ASR
    inb1 = Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id="u1", kind="p2p"),
        sender=Principal("qq", "u1", display="小明"),
        message_id="m1",
        text="",
        attachments=[
            Attachment(kind="voice", path=str(wav1), size=12, name="v1.wav", downloaded=True,
                       transcript="明天提醒我开会", duration_ms=2500),
        ],
        raw={},
    )
    res1 = rt.handle_inbound(inb1)
    assert res1.ok
    assert qq_adapter.asr_calls == []
    assert "[语音转写（2.5s）] 明天提醒我开会" in host.submitted[-1][1]
    assert qq_adapter.typing_events == [("u1", True)]

    # Delivering final turns off typing indicator
    rt.on_host_event(res1.session_id, "好的，已记住", kind="final", event_id="ev1")
    assert qq_adapter.typing_events == [("u1", True), ("u1", False)]

    # 2) Voice WITHOUT server-side transcript -> falls back to adapter.transcribe_voice
    wav2 = tmp_path / "v2.wav"
    wav2.write_bytes(b"RIFF0000WAVE")
    inb2 = Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id="u1", kind="p2p"),
        sender=Principal("qq", "u1", display="小明"),
        message_id="m2",
        text="",
        attachments=[
            Attachment(kind="voice", path=str(wav2), size=12, name="v2.wav", downloaded=True),
            Attachment(kind="file", path="", size=1024, name="missing.pdf", downloaded=False),
        ],
        raw={},
    )
    res2 = rt.handle_inbound(inb2)
    assert res2.ok
    assert len(qq_adapter.asr_calls) == 1
    submitted_text = host.submitted[-1][1]
    assert "[语音转写（2.3s）] 本地语音识别结果" in submitted_text
    # Non-Feishu undownloaded attachment must NOT suggest feishu_file_download
    assert "feishu_file_download" not in submitted_text
    assert "未能自动下载到本地" in submitted_text


def test_sidecar_channel_v2_protocol_roundtrip(tmp_path):
    script = tmp_path / "mock_sidecar.py"
    script.write_text(
        """
import json, sys

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()

emit({"type": "ready", "account": "acc-42", "displayName": "测试助手"})
emit({
    "type": "inbound",
    "peerId": "p1",
    "peerName": "张三",
    "chatId": "g1",
    "groupId": "g1",
    "messageId": "mid-1",
    "contextToken": "ctx-1",
    "text": "帮我看下",
    "replyTo": "mid-0",
    "quotedText": "上一句原文",
    "attachments": [{
        "kind": "voice",
        "path": "/tmp/a.wav",
        "size": 123,
        "name": "a.wav",
        "downloaded": True,
        "transcript": "语音内容",
        "durationMs": 3200
    }]
})
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") == "stop":
        break
    if cmd.get("type") == "typing":
        emit({"type": "error", "code": "-14", "staleToken": True, "error": "token expired"})
    elif cmd.get("type") == "send":
        emit({
            "type": "sent",
            "id": cmd["id"],
            "ok": True,
            "status": "sent",
            "serverMessageId": f"srv-{cmd.get('conversationKind')}-{len(cmd.get('media') or [])}",
            "via": "mock",
        })
""",
        encoding="utf-8",
    )

    received: list[Inbound] = []

    async def run_flow():
        ch = SidecarChannel(
            SidecarSpec(
                name="wechat",
                command=[sys.executable, "-u", str(script)],
                capabilities=WECHAT_CAPABILITIES,
                send_timeout=5.0,
            )
        )
        evt = asyncio.Event()

        async def sink(inb: Inbound) -> None:
            received.append(inb)
            evt.set()

        await ch.start(sink)
        try:
            await asyncio.wait_for(evt.wait(), timeout=5.0)
            assert ch.health()["account"] == "acc-42"
            assert ch.assistant_display_name() == "测试助手"

            res = ch.send(
                Delivery(
                    id="d1",
                    channel=ChannelId("wechat", "default"),
                    conversation=ConversationRef(chat_id="g1", kind="group"),
                    kind="final",
                    text="收到",
                    attachments=[Attachment(kind="image", path="x.png", name="x.png", downloaded=True)],
                )
            )
            assert res.outcome == SendOutcome.ACKED
            assert res.message_id == "srv-group-1"

            assert ch.set_typing("g1", True, peer_id="p1") is True
            # Give reader thread a moment to observe the simulated staleToken error
            for _ in range(30):
                if ch.health()["stale_token"]:
                    break
                await asyncio.sleep(0.05)
            assert ch.health()["stale_token"] is True
        finally:
            await ch.stop()

    asyncio.run(run_flow())
    assert len(received) == 1
    inb = received[0]
    assert inb.conversation.kind == "group"
    assert inb.reply_to == "mid-0"
    assert inb.quoted_text == "上一句原文"
    assert len(inb.attachments) == 1
    assert inb.attachments[0].transcript == "语音内容"
    assert inb.attachments[0].duration_ms == 3200


def test_node_sidecars_syntax_and_silk_codec():
    import py_compile

    for py_file in (PLUGIN_ROOT / "host.py", PLUGIN_ROOT / "mcp" / "server.py"):
        py_compile.compile(str(py_file), doraise=True)

    files = [
        PLUGIN_ROOT / "sidecar" / "wechat.mjs",
        PLUGIN_ROOT / "sidecar" / "wechat-login.mjs",
        PLUGIN_ROOT / "sidecar" / "qq.mjs",
        PLUGIN_ROOT / "sidecar" / "qq-login.mjs",
        PLUGIN_ROOT / "web" / "console.js",
    ]
    for f in files:
        proc = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"node --check failed for {f}: {proc.stderr}"

    silk_url = (PLUGIN_ROOT / "vendor" / "wechat-core" / "src" / "silk.ts").resolve().as_uri()
    proc = subprocess.run(
        ["node", "-e", f"import('{silk_url}').then(m => {{ if (!m.silkAvailable()) process.exit(2); }})"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"silk-wasm not resolved: {proc.stderr}"


def test_three_layer_system_prompt_distinguishes_app_and_channel(tmp_path):
    from sugar_assistant.apps.feishu import FeishuApp

    host = _FakeHost(str(tmp_path))
    feishu_app = FeishuApp(
        official=SimpleNamespace(health=lambda: {"alive": True, "ready": True}),
        identity_getter=lambda: "bot",
    )
    wechat_app = WeChatApp(data_dir=str(tmp_path))
    qq_app = QQApp(data_dir=str(tmp_path))
    cfg = Config(channels={
        "feishu": ChannelConfig(name="feishu", enabled=True),
        "wechat": ChannelConfig(name="wechat", enabled=True),
        "qq": ChannelConfig(name="qq", enabled=True),
    })
    rt = create_runtime(
        cfg,
        host,
        adapters={"feishu": feishu_app, "wechat": wechat_app, "qq": qq_app},
        state_dir=str(tmp_path / "state"),
    )

    p_fs_bot = rt._persona_text("private", adapter=feishu_app, account="bot", kind="p2p")
    p_fs_user = rt._persona_text("private", adapter=feishu_app, account="user", kind="p2p")
    p_wx = rt._persona_text("private", adapter=wechat_app, account="default", kind="p2p")
    p_qq = rt._persona_text("group", adapter=qq_app, account="default", kind="group")

    # 跨应用共有层：手机端在场 + 去 AI 味黑名单
    for p in (p_fs_bot, p_fs_user, p_wx, p_qq):
        assert "看不到这台电脑的屏幕和文件系统" in p
        assert "去 AI 味" in p

    # 应用级 + 通道级严格区分
    assert "[应用：飞书]" in p_fs_bot and "[通道：飞书官方机器人]" in p_fs_bot
    assert "[应用：飞书]" in p_fs_user and "[通道：飞书个人号 Web API]" in p_fs_user
    assert "不要暴露机器人" in p_fs_user and "不要暴露机器人" not in p_fs_bot
    assert "[应用：微信]" in p_wx and "[通道：微信 iLink Bot]" in p_wx and "10 条回复窗口" in p_wx
    assert "[应用：QQ]" in p_qq and "[通道：QQ 官方机器人]" in p_qq and "4 条被动回复窗口" in p_qq and "群聊长度" in p_qq


def test_wechat_and_qq_session_naming_strips_domain_and_uses_platform_prefix(tmp_path):
    host = _FakeHost(str(tmp_path))
    wechat_app = WeChatApp(data_dir=str(tmp_path))
    qq_app = QQApp(data_dir=str(tmp_path))
    cfg = Config(
        channels={
            "wechat": ChannelConfig(name="wechat", enabled=True),
            "qq": ChannelConfig(name="qq", enabled=True),
        },
        principals={"qq:27BEFA88B70CDA8C206E2EC164EB081C": "机主"},
    )
    rt = create_runtime(cfg, host, adapters={"wechat": wechat_app, "qq": qq_app}, state_dir=str(tmp_path / "state"))

    # WeChat unknown peer -> strips @im.wechat suffix, never "...→wechat"
    wx_inb = Inbound(
        channel=ChannelId("wechat", "default"),
        conversation=ConversationRef(chat_id="o9cq802MOofQgxvYYcUgA8o4b_FQ@im.wechat", kind="p2p"),
        sender=Principal("wechat", "o9cq802MOofQgxvYYcUgA8o4b_FQ@im.wechat"),
        message_id="w1",
        text="你好",
        raw={},
    )
    wx_title = rt._title_for(wx_inb, adapter=wechat_app, fallback_name=rt._resolve_known_peer_name(wx_inb))
    assert wx_title == "微信私聊-小Sugar→8o4bFQ"
    assert "wechat" not in wx_title.lower()

    # QQ owner principal -> uses principal remark "机主" + "QQ" channel prefix + assistant name
    qq_inb = Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id="27BEFA88B70CDA8C206E2EC164EB081C", kind="p2p"),
        sender=Principal("qq", "27BEFA88B70CDA8C206E2EC164EB081C"),
        message_id="q1",
        text="你好",
        raw={},
    )
    qq_title = rt._title_for(qq_inb, adapter=qq_app, fallback_name=rt._resolve_known_peer_name(qq_inb))
    assert qq_title == "QQ私聊-小Sugar→机主"

    # QQ group -> uses 群聊 + channel + assistant + group name
    qq_grp = Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id="grp_001", kind="group"),
        sender=Principal("qq", "27BEFA88B70CDA8C206E2EC164EB081C"),
        message_id="q2",
        text="大家好",
        raw={"chatName": "研发交流群"},
    )
    qq_grp_title = rt._title_for(qq_grp, adapter=qq_app, fallback_name="")
    assert qq_grp_title == "QQ群聊-小Sugar→研发交流群"


def test_approval_requested_event_delivers_to_wechat_and_qq_and_resolves(tmp_path):
    from sugar_assistant.relay import EventRelay

    class _ApprovalHost(_FakeHost):
        def __init__(self, work_dir: str) -> None:
            super().__init__(work_dir)
            self.resolved: list[tuple[str, dict]] = []

        def resolve_prompt(self, prompt, payload) -> None:
            self.resolved.append((prompt.id, dict(payload)))

    class _CapAdapter:
        def __init__(self, cid: str, caps) -> None:
            self.id = cid
            self.capabilities = caps
            self.sent: list[Delivery] = []

        def send(self, delivery: Delivery) -> SendResult:
            self.sent.append(delivery)
            return SendResult(SendOutcome.ACKED, "ok", via=self.id)

        def verify(self, delivery: Delivery) -> SendResult:
            return SendResult(SendOutcome.ACKED, "ok")

    for ch_name, caps, uid in (
        ("wechat", WECHAT_CAPABILITIES, "o9cq802MOofQgxvYYcUgA8o4b_FQ@im.wechat"),
        ("qq", QQ_CAPABILITIES, "27BEFA88B70CDA8C206E2EC164EB081C"),
    ):
        host = _ApprovalHost(str(tmp_path / ch_name))
        adapter = _CapAdapter(ch_name, caps)
        cfg = Config(
            channels={ch_name: ChannelConfig(name=ch_name, enabled=True, quota="none", allow=[uid])},
            principals={f"{ch_name}:{uid}": "机主"},
        )
        rt = create_runtime(cfg, host, adapters={ch_name: adapter}, state_dir=str(tmp_path / f"st-{ch_name}"))
        relay = EventRelay(rt)

        inb = Inbound(
            channel=ChannelId(ch_name, "default"),
            conversation=ConversationRef(chat_id=uid, kind="p2p"),
            sender=Principal(ch_name, uid),
            message_id=f"m-{ch_name}-1",
            text="帮我下载个文件",
            raw={},
        )
        res = rt.handle_inbound(inb)
        assert res.ok and res.session_id

        # Simulate real SugarAgent host event: type="approval_requested"
        relay.handle_event(
            res.session_id,
            {
                "type": "approval_requested",
                "approval_id": f"appr-{ch_name}-1",
                "tool": "run_command",
                "title": "确认执行命令",
                "subtitle": "将修改工作区文件",
                "message": "rm -f tmp.txt",
            },
            set(),
        )
        assert len(adapter.sent) == 1
        sent_delivery = adapter.sent[0]
        assert sent_delivery.kind == "prompt"
        assert "card" not in sent_delivery.meta  # WeChat/QQ cards=False -> clean text prompt
        assert "确认执行命令" in sent_delivery.text
        assert "1 = 同意" in sent_delivery.text

        # User replies "1" on WeChat/QQ -> resolves approval!
        reply_inb = Inbound(
            channel=ChannelId(ch_name, "default"),
            conversation=ConversationRef(chat_id=uid, kind="p2p"),
            sender=Principal(ch_name, uid),
            message_id=f"m-{ch_name}-2",
            text="1",
            raw={},
        )
        ans = rt.handle_inbound(reply_inb)
        assert ans.ok and ans.status == "prompt"
        assert host.resolved == [(f"appr-{ch_name}-1", {"decision": "approve", "scope": "once"})]
