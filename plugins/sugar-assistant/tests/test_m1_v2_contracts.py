"""M1 + v2 核心行为契约测试（权限/合并/排队/回执/看门狗/卡片/配额/分段/目标白名单）。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from sugar_assistant.channels.fake import FakeChannel, inbound  # noqa: E402
from sugar_assistant.commands import parse_command, strip_leading_mentions  # noqa: E402
from sugar_assistant.config import ChannelConfig, Config  # noqa: E402
from sugar_assistant.delivery import DeliveryQueue  # noqa: E402
from sugar_assistant.levels import classify  # noqa: E402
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
from sugar_assistant.plugin import create_runtime  # noqa: E402
from sugar_assistant.prompts import PromptRegistry, build_prompt  # noqa: E402
from sugar_assistant.quota import QuotaManager, quota_for  # noqa: E402
from sugar_assistant.relay import EventRelay  # noqa: E402
from sugar_assistant.runtime import split_chunks  # noqa: E402
from sugar_assistant.service import SugarAssistantService  # noqa: E402
from sugar_assistant.sessionmap import workspace_dir_for  # noqa: E402


class FakeHost:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.submitted: list[dict] = []
        self.interrupted: list[str] = []
        self.resolved: list[tuple[str, dict]] = []
        self.called: list[tuple[str, dict]] = []
        self._seq = 0

    def create_session(self, *, title: str, subject: str = "", system_prompt: str = "",
                       shared: bool = False, work_dir: str = "", model_profile_id: str = "") -> str:
        self._seq += 1
        session_id = f"s-{self._seq}"
        self.created.append({"session_id": session_id, "title": title, "subject": subject,
                             "system_prompt": system_prompt, "shared": shared,
                             "work_dir": work_dir, "model_profile_id": model_profile_id})
        return session_id

    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> None:
        self.submitted.append({"session_id": session_id, "text": text, "op_id": op_id, "actor": actor or {}})

    def rename_session(self, session_id: str, title: str) -> None:
        pass

    def list_sessions(self) -> list[dict]:
        return [{"session_id": item["session_id"], "title": item["title"], "work_dir": item.get("work_dir", "")}
                for item in self.created]

    def interrupt(self, session_id: str) -> None:
        self.interrupted.append(session_id)

    def resolve_prompt(self, prompt, payload) -> None:
        self.resolved.append((prompt.id, payload))

    async def subscribe(self, session_id, replay_recent=False):
        if False:
            yield {}

    def call(self, method, params, *, idempotency_key=""):
        self.called.append((method, dict(params)))
        return {"ok": True}


def _make_runtime(tmp: str, *, channel_caps: Capabilities | None = None,
                  allow_mention_all: bool = False, group_trigger: str = "at",
                  per_chat_ws: bool = False):
    host = FakeHost()
    host.updated_prompts = []
    host.update_system_prompt = lambda sid, text: host.updated_prompts.append((sid, text)) or True
    channel = FakeChannel()
    if channel_caps is not None:
        channel.capabilities = channel_caps
    cfg = Config(
        enabled=True,
        session_scope="chat",
        assistant_name="小诸葛",
        channels={
            "fake": ChannelConfig(
                name="fake",
                enabled=True,
                quota="rate",
                allow=["fake:u-owner", "fake:u-wl"],
                allow_groups=["g-vip"],
                group_members={"g-small": 3, "g-big": 20},
                group_trigger=group_trigger,
                allow_mention_all=allow_mention_all,
            ),
            "wechat": ChannelConfig(name="wechat", enabled=True, quota="window10"),
        },
        principals={"fake:u-owner": "机主"},
        defaults={
            "workspace": {"mode": "manual" if per_chat_ws else "host",
                          "path": os.path.join(tmp, "ws") if per_chat_ws else "",
                          "per_chat": per_chat_ws},
            "model": {"mode": "host", "profile_id": ""},
        },
    )
    runtime = create_runtime(cfg, host, adapters={"fake": channel}, state_dir=tmp)
    return runtime, host, channel


class M1V2ContractTests(unittest.TestCase):
    def test_quota_manager_isolates_channels_and_resets_token(self) -> None:
        qm = QuotaManager({"wechat": quota_for("window10"), "feishu": quota_for("rate", per_minute=30)})
        for _ in range(10):
            qm.charge("wechat:default:u1", token="tok-1")
        # 微信达到 10 条上限，但不影响飞书
        self.assertTrue(qm.charge("wechat:default:u1", token="tok-1").exhausted)
        self.assertFalse(qm.charge("feishu:default:oc1").exhausted)
        # 微信换新 context_token 后窗口重置
        self.assertFalse(qm.charge("wechat:default:u1", token="tok-2").exhausted)

    def test_delivery_unknown_and_failed_never_retry(self) -> None:
        class _Stub:
            def __init__(self, outcome):
                self.outcome = outcome
                self.calls = 0

            def send(self, d):
                self.calls += 1
                return SendResult(self.outcome, "err")

            def verify(self, d):
                return SendResult(SendOutcome.UNREACHABLE, "miss")

        base = inbound("x")
        for outcome, expected_status in [(SendOutcome.UNKNOWN, "unknown"), (SendOutcome.FAILED, "failed")]:
            stub = _Stub(outcome)
            q = DeliveryQueue(lambda _: stub, max_attempts=3, sleeper=lambda _: None)
            d = Delivery(id=f"d-{expected_status}", channel=base.channel, conversation=base.conversation, text="hi")
            q.enqueue(d)
            q.pump()
            self.assertEqual(stub.calls, 1)
            self.assertEqual(d.status, expected_status)

    def test_card_stripped_for_non_card_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            caps = Capabilities(text=True, buttons=False, cards=False)
            runtime, host, channel = _make_runtime(tmp, channel_caps=caps)
            runtime.handle_inbound(inbound("你好", peer="u-owner", message_id="m-1"))
            sid = host.submitted[0]["session_id"]
            runtime.on_host_event(sid, "请选择 1 或 2", kind="prompt",
                                  card={"title": "选", "options": [{"label": "1", "value": "1"}]})
            self.assertEqual(len(channel.outbox), 1)
            self.assertNotIn("card", channel.outbox[0].meta)

    def test_whitelisted_group_precedence_higher_wins(self) -> None:
        # 白名单群普通人 → private (3档)；白名单个人在白名单群 → whitelist (更高档)
        self.assertEqual(classify(whitelisted=False, is_private=False, members=30, whitelisted_group=True), "private")
        self.assertEqual(classify(whitelisted=True, is_private=False, members=30, whitelisted_group=True), "whitelist")

    def test_command_three_tiers_and_at_prefix_strip(self) -> None:
        self.assertEqual(strip_leading_mentions("@小诸葛 /stop"), "/stop")
        self.assertEqual(parse_command("@小诸葛/help").kind, "help")
        self.assertEqual(parse_command("@甲 @乙 /list").kind, "list")

        with tempfile.TemporaryDirectory() as tmp:
            runtime, _, _ = _make_runtime(tmp)
            # 非白名单用户（private，会话控制 2 档）可用 /help 与 2 档命令（/new /stop /history），
            # 但被拦截 3 档（/model /rename）与 4 档（/list）
            r_help = runtime.handle_inbound(inbound("/help", peer="u-normal", message_id="c1"))
            self.assertIn("/new", r_help.reply)
            r_new = runtime.handle_inbound(inbound("/new 标题", peer="u-normal", message_id="c2"))
            self.assertIn("已开新对话：fake私聊-小诸葛→", r_new.reply)
            r_stop = runtime.handle_inbound(inbound("/stop", peer="u-normal", message_id="c2b"))
            self.assertTrue(r_stop.ok)
            r_rename = runtime.handle_inbound(inbound("/rename 新名字", peer="u-normal", message_id="c2c"))
            self.assertIn("会话控制 3 档", r_rename.reply)
            self.assertIn("会话控制 2 档", r_rename.reply)
            # 白名单用户（会话控制 3 档）可用 /new、/rename，且遵循 1.1 命名规则（不出现裸「新对话」）
            r_wl_new0 = runtime.handle_inbound(inbound("/new", peer="u-wl", message_id="c3a"))
            self.assertIn("已开新对话：fake私聊-小诸葛→", r_wl_new0.reply)
            r_wl_new = runtime.handle_inbound(inbound("/new 标题", peer="u-wl", message_id="c3"))
            self.assertIn("已开新对话：fake私聊-小诸葛→", r_wl_new.reply)
            self.assertIn("· 标题", r_wl_new.reply)
            r_wl_rename = runtime.handle_inbound(inbound("/rename 改名通过", peer="u-wl", message_id="c3c"))
            self.assertIn("改名通过", r_wl_rename.reply)
            # /list 与 /use 已下放到 2 档（受目录轴约束）；4 档命令（/dir /identity /delete）仍拦截白名单
            r_wl_list = runtime.handle_inbound(inbound("/list", peer="u-wl", message_id="c4"))
            self.assertIn("插件工作区范围内可访问的对话", r_wl_list.reply)
            r_wl_dir = runtime.handle_inbound(inbound("/dir", peer="u-wl", message_id="c4b"))
            self.assertIn("会话控制 4 档", r_wl_dir.reply)
            self.assertIn("账户主", r_wl_dir.reply)
            # 机主可用 /list（4 档目录轴，无目录过滤）
            r_owner_list = runtime.handle_inbound(inbound("/list", peer="u-owner", message_id="c5"))
            self.assertIn("最近的对话", r_owner_list.reply)

    def test_list_and_use_tier2_constrained_by_directory_axis(self) -> None:
        """/list 与 /use 下放 2 档并受目录轴约束：
        - 目录 4 档（owner）：全部宿主会话；
        - 目录 3 档（whitelist）：小Sugar插件工作区范围内的会话（含各子目录/其他对话目录，不含区外）；
        - 目录 2 档（private/group）：仅同在当前会话工作区的会话（严格同目录，不含子目录/其他对话目录/区外）。
        """
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _ = _make_runtime(tmp, per_chat_ws=True)
            ws_root = os.path.join(tmp, "ws")
            outside_dir = os.path.join(tmp, "outside_secret")
            os.makedirs(outside_dir, exist_ok=True)
            chat_a_dir = os.path.join(ws_root, "fake_c-a")
            chat_b_dir = os.path.join(ws_root, "fake_c-b")
            chat_a_sub = os.path.join(chat_a_dir, "sub")
            os.makedirs(chat_a_sub, exist_ok=True)
            os.makedirs(chat_b_dir, exist_ok=True)

            # 构造 5 个位于不同目录的宿主会话
            host.created = [
                {"session_id": "s-a1", "title": "A同工作区1", "work_dir": chat_a_dir},
                {"session_id": "s-a2", "title": "A同工作区2", "work_dir": chat_a_dir},
                {"session_id": "s-a-sub", "title": "A子目录对话", "work_dir": chat_a_sub},
                {"session_id": "s-b1", "title": "B对话", "work_dir": chat_b_dir},
                {"session_id": "s-out", "title": "机主区外机密", "work_dir": outside_dir},
            ]

            # 1) private 用户（目录 2 档）在 c-a 里：只能看到同在 chat_a_dir 的 2 个会话（不含子目录、不含 B、不含区外）
            r_priv_list = runtime.handle_inbound(inbound("/list", peer="u-normal", chat="c-a", message_id="l1"))
            self.assertIn("当前会话工作区内的对话（目录 2 档）", r_priv_list.reply)
            self.assertIn("A同工作区1", r_priv_list.reply)
            self.assertIn("A同工作区2", r_priv_list.reply)
            self.assertNotIn("A子目录对话", r_priv_list.reply)
            self.assertNotIn("B对话", r_priv_list.reply)
            self.assertNotIn("机主区外机密", r_priv_list.reply)
            # 试图用 /use 3 越界切到过滤外的会话 → 被拒
            r_priv_use_oob = runtime.handle_inbound(inbound("/use 3", peer="u-normal", chat="c-a", message_id="u1"))
            self.assertIn("只有 2 个可切换", r_priv_use_oob.reply)
            # 正常切到同工作区第 2 个
            r_priv_use_ok = runtime.handle_inbound(inbound("/use 2", peer="u-normal", chat="c-a", message_id="u2"))
            self.assertEqual(r_priv_use_ok.reply, "已切到：A同工作区2")
            self.assertEqual(runtime.sessions.session_for_conversation("fake:default:c-a"), "s-a2")

            # 2) whitelist 用户（目录 3 档）：能看到整个小Sugar插件工作区（ws_root 下全部 4 个），看不到 outside_secret
            r_wl_list = runtime.handle_inbound(inbound("/list", peer="u-wl", chat="c-a", message_id="l2"))
            self.assertIn("插件工作区范围内可访问的对话（目录 3 档）", r_wl_list.reply)
            self.assertIn("A同工作区1", r_wl_list.reply)
            self.assertIn("A子目录对话", r_wl_list.reply)
            self.assertIn("B对话", r_wl_list.reply)
            self.assertNotIn("机主区外机密", r_wl_list.reply)
            r_wl_use_oob = runtime.handle_inbound(inbound("/use 5", peer="u-wl", chat="c-a", message_id="u3"))
            self.assertIn("只有 4 个可切换", r_wl_use_oob.reply)
            r_wl_use_b = runtime.handle_inbound(inbound("/use 4", peer="u-wl", chat="c-a", message_id="u4"))
            self.assertEqual(r_wl_use_b.reply, "已切到：B对话")

            # 3) owner 机主（目录 4 档）：全部 5 个会话可见且可切换
            r_owner_list = runtime.handle_inbound(inbound("/list", peer="u-owner", chat="c-a", message_id="l3"))
            self.assertIn("机主区外机密", r_owner_list.reply)
            r_owner_use = runtime.handle_inbound(inbound("/use 5", peer="u-owner", chat="c-a", message_id="u5"))
            self.assertEqual(r_owner_use.reply, "已切到：机主区外机密")

    def test_help_filtered_by_tier_and_channel(self) -> None:
        """/help 按会话控制档位与通道动态过滤，不向低档位暴露高档命令，不在非飞书通道暴露 /identity。"""
        from sugar_assistant.commands import render_help

        # 1 档（陌生人）：仅见 /whoami /help
        h1 = render_help(tier=1, channel="feishu")
        self.assertIn("/whoami", h1)
        self.assertIn("/help", h1)
        for hidden in ("/new", "/list", "/use", "/model", "/rename", "/dir", "/identity", "/delete"):
            self.assertNotIn(hidden, h1)

        # 2 档（private/group）：见 1~2 档，不见 3~4 档
        h2 = render_help(tier=2, channel="feishu")
        for shown in ("/new", "/list", "/use", "/stop", "/history", "/whoami", "/help"):
            self.assertIn(shown, h2)
        for hidden in ("/model", "/rename", "/dir", "/identity", "/delete"):
            self.assertNotIn(hidden, h2)

        # 3 档（whitelist）：见 1~3 档，不见 4 档
        h3 = render_help(tier=3, channel="feishu")
        self.assertIn("/model", h3)
        self.assertIn("/rename", h3)
        for hidden in ("/dir", "/identity", "/delete"):
            self.assertNotIn(hidden, h3)

        # 4 档（owner）：飞书见 /identity；微信/QQ 不见 /identity 但见 /dir 与 /delete
        h4_fs = render_help(tier=4, channel="feishu")
        self.assertIn("/identity", h4_fs)
        self.assertIn("/dir", h4_fs)
        self.assertIn("/delete", h4_fs)
        for ch in ("wechat", "qq"):
            h4_other = render_help(tier=4, channel=ch)
            self.assertNotIn("/identity", h4_other)
            self.assertIn("/dir", h4_other)
            self.assertIn("/delete", h4_other)

        # 端到端通过 runtime.handle_inbound 验证不同身份与通道行为
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _, _ = _make_runtime(tmp)
            r_priv = runtime.handle_inbound(inbound("/help", peer="u-normal", message_id="hp1"))
            self.assertIn("/list", r_priv.reply)
            self.assertNotIn("/model", r_priv.reply)
            self.assertNotIn("/dir", r_priv.reply)

            r_wl = runtime.handle_inbound(inbound("/help", peer="u-wl", message_id="hp2"))
            self.assertIn("/model", r_wl.reply)
            self.assertNotIn("/dir", r_wl.reply)

            r_owner = runtime.handle_inbound(inbound("/help", peer="u-owner", message_id="hp3"))
            self.assertIn("/dir", r_owner.reply)
            self.assertNotIn("/identity", r_owner.reply)  # fake 通道不是 feishu

            # 在非 feishu 通道直接发 /identity 被明确拦截
            r_id_denied = runtime.handle_inbound(inbound("/identity", peer="u-owner", message_id="hp4"))
            self.assertIn("当前通道不支持命令 /identity", r_id_denied.reply)

    def test_group_trigger_and_mention_all_default_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _ = _make_runtime(tmp, allow_mention_all=False, group_trigger="at")
            msg_all = Inbound(
                channel=ChannelId("fake"),
                conversation=ConversationRef("g-big", kind="group"),
                sender=Principal("fake", "u-owner"),
                message_id="m-all",
                text="大家看一下",
                is_mention_all=True,
                raw={"botMentioned": False},
            )
            res = runtime.handle_inbound(msg_all)
            self.assertEqual(res.status, "ignored")
            self.assertEqual(len(host.submitted), 0)

    def test_per_sender_merge_preserves_attachments_and_isolates_senders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _ = _make_runtime(tmp)
            service = SugarAssistantService(runtime, relay_timeout=0.1, merge_window_ms=80)

            async def run():
                m1 = Inbound(channel=ChannelId("fake"), conversation=ConversationRef("g-small", kind="group"),
                             sender=Principal("fake", "u-owner"), message_id="m1", text="看这张图",
                             attachments=[Attachment(kind="image", path="a.png", name="a.png", downloaded=True)])
                m2 = Inbound(channel=ChannelId("fake"), conversation=ConversationRef("g-small", kind="group"),
                             sender=Principal("fake", "u-owner"), message_id="m2", text="还有这份文档",
                             attachments=[Attachment(kind="file", name="doc.pdf", file_key="fk1", downloaded=False)])
                m_other = Inbound(channel=ChannelId("fake"), conversation=ConversationRef("g-small", kind="group"),
                                  sender=Principal("fake", "u-wl"), message_id="m3", text="我问另一个问题")
                await service.handle(m1)
                await service.handle(m2)
                await service.handle(m_other)
                await asyncio.sleep(0.25)
                await service.close()

            asyncio.run(run())
            self.assertEqual(len(host.submitted), 2)
            texts = [row["text"] for row in host.submitted]
            merged = next(t for t in texts if "【1】看这张图" in t)
            self.assertIn("【2】还有这份文档", merged)
            self.assertIn("a.png", merged)
            self.assertIn("doc.pdf", merged)
            self.assertTrue(any("我问另一个问题" in t for t in texts))

    def test_busy_queue_persists_and_replies_position(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            host.session_state = lambda sid: {"stream_active": True}
            runtime.handle_inbound(inbound("第一条", peer="u-owner", chat="g-big", kind="group", message_id="b1"))
            service = SugarAssistantService(runtime, relay_timeout=0.1, merge_window_ms=0)
            res = asyncio.run(service.handle(
                inbound("我来排队", peer="u-other", chat="g-big", kind="group", message_id="b2")
            ))
            self.assertEqual(res.status, "queued")
            self.assertIn("第 1 位", res.reply)
            self.assertTrue(any("第 1 位" in t for t in channel.sent_texts))

    def test_relay_opening_ack_progress_budget_and_group_approval_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.owner_chat_id = "c-owner-dm"
            runtime.handle_inbound(inbound("查一下", peer="u-owner", chat="g-big", kind="group", message_id="r1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime, group_summary_limit=50)

            # 1) 首步直接调工具 → 发开局回执（≤20字）
            relay.handle_event(sid, {"type": "tool_start", "run_id": "run-1"})
            self.assertEqual(len(channel.outbox), 1)
            self.assertLessEqual(len(channel.outbox[0].text), 20)

            # 2) 群聊中间说明默认上限为 2 条（第 3 条被拦截）
            for idx in range(1, 4):
                relay.handle_event(sid, {"type": "llm_response", "run_id": "run-1", "content": f"进展{idx}"})
                relay.handle_event(sid, {"type": "tool_call", "run_id": "run-1", "tool": "read_file"})
            prog = [d for d in channel.outbox if d.kind == "progress"]
            self.assertEqual(len(prog), 2)

            # 3) 群聊审批严禁发卡片或冗余短提示到群里：只把卡片发去 owner_chat_id
            before_group_msgs = len([d for d in channel.outbox if d.conversation.chat_id == "g-big"])
            relay.handle_event(sid, {"type": "tool_approval_required", "approval_id": "ap-1",
                                     "tool": "shell", "message": "rm -rf /tmp/x"})
            after_group_msgs = [d for d in channel.outbox if d.conversation.chat_id == "g-big"][before_group_msgs:]
            dm_cards = [d for d in channel.outbox if d.conversation.chat_id == "c-owner-dm" and d.meta.get("card")]
            self.assertEqual(len(after_group_msgs), 0)
            self.assertEqual(len(dm_cards), 1)

            # 4) 桌面端来源不推往 IM（10.5.4）
            before = len(channel.outbox)
            relay.handle_event(sid, {"type": "final", "source": "desktop", "content": "桌面端私密内容"})
            self.assertEqual(len(channel.outbox), before)

            # 5) 群聊最终结论超限自动精简
            relay.handle_event(sid, {"type": "final", "run_id": "run-1", "content": "结论" * 60})
            self.assertIn("已精简展示", channel.outbox[-1].text)

    def test_prompt_ttl_and_silent_group_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("hi", peer="u-owner", chat="g-big", kind="group", message_id="p1"))
            sid = host.submitted[0]["session_id"]
            p = build_prompt(kind="approval", session_id=sid, prompt_id="ap-exp", in_group=True, ttl_seconds=0.01)
            p.created_at = time.time() - 5
            runtime.prompts.add(p)
            expired = runtime.expire_prompts()
            self.assertEqual(len(expired), 1)
            # 群聊超时静默取消，不发「审批超时」消息
            self.assertFalse(any("超时" in t for t in channel.sent_texts))

    def test_workspace_by_id_and_outbound_target_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp, per_chat_ws=True)
            msg = Inbound(channel=ChannelId("fake"), conversation=ConversationRef("oc_12345", kind="p2p"),
                          sender=Principal("fake", "u-owner", display="老吴"), message_id="w1", text="你好",
                          raw={"chatName": "老吴"})
            runtime.handle_inbound(msg)
            sid = host.submitted[0]["session_id"]
            self.assertEqual(host.created[0]["title"], "fake私聊-小诸葛→老吴")
            self.assertTrue(host.created[0]["work_dir"].endswith("fake_oc_12345"))
            # 16.4 试图发往未绑定目标被阻止
            blocked = runtime.on_host_event(sid, "机密文件", to_chat="oc_stranger_999")
            self.assertIsNone(blocked)
            self.assertEqual(len(channel.outbox), 0)

    def test_split_chunks_preserves_code_fence_and_markers(self) -> None:
        code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(80)) + "\n```"
        chunks = split_chunks(code, limit=300)
        self.assertGreater(len(chunks), 1)
        self.assertIn("（1/", chunks[0])
        for chunk in chunks:
            self.assertEqual(chunk.count("```") % 2, 0, f"代码块未闭合：{chunk}")

    def test_relay_survives_silence_longer_than_poll_slice(self) -> None:
        """回归：首个事件或工具静默超过 poll_slice（原 5s wait_for Bug）时不得误关异步生成器。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("测试慢启动", peer="u-owner", message_id="slow-1"))
            sid = host.submitted[0]["session_id"]

            queue: asyncio.Queue = asyncio.Queue()
            stream_state = {"closed_before_final": False, "closed": False}

            async def subscribe(session_id: str, *, replay_recent: bool = False):
                try:
                    while True:
                        yield await queue.get()
                finally:
                    stream_state["closed"] = True

            host.subscribe = subscribe
            relay = EventRelay(runtime, watchdog_seconds=1.5, poll_slice=0.04)

            async def run():
                async def producer():
                    # 模拟 8.34s > 5s：先静默 > 3 个 poll_slice 再发 run_started
                    await asyncio.sleep(0.15)
                    stream_state["closed_before_final"] = stream_state["closed"]
                    await queue.put({"type": "run_started", "run_id": "run-slow"})
                    # 再静默 > 3 个 poll_slice（模拟长思考/慢工具）后发 final
                    await asyncio.sleep(0.14)
                    await queue.put({"type": "final", "run_id": "run-slow", "content": "延迟回复成功送达"})

                prod = asyncio.create_task(producer())
                reason = await relay.consume(sid)
                await prod
                return reason

            reason = asyncio.run(run())
            self.assertEqual(reason, "final")
            self.assertFalse(stream_state["closed_before_final"])
            self.assertTrue(stream_state["closed"])
            self.assertIn("延迟回复成功送达", channel.sent_texts)
            op = runtime.ops.by_session(sid)
            self.assertIsNotNone(op)
            self.assertEqual(op.status, "done")

    def test_relay_watchdog_times_out_and_closes_stream(self) -> None:
        """真正静默超过 watchdog_seconds 时仍能正常超时退出并关闭订阅流。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _ = _make_runtime(tmp)
            runtime.handle_inbound(inbound("测试超时", peer="u-owner", message_id="wd-1"))
            sid = host.submitted[0]["session_id"]
            closed = {"flag": False}

            async def subscribe(session_id: str, *, replay_recent: bool = False):
                q: asyncio.Queue = asyncio.Queue()
                try:
                    while True:
                        yield await q.get()
                finally:
                    closed["flag"] = True

            host.subscribe = subscribe
            relay = EventRelay(runtime, watchdog_seconds=0.12, poll_slice=0.03)
            reason = asyncio.run(relay.consume(sid))
            self.assertEqual(reason, "timeout")
            self.assertTrue(closed["flag"])

    def test_group_expand_reply_and_pre_card_approval_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            # 1) 群聊超 500 字摘要后，用户回复「展开」直接补发全文且不另起模型轮次
            runtime.handle_inbound(inbound("请分析一下", peer="u-owner", chat="g-big", kind="group", message_id="ex1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime, group_summary_limit=30)
            full_text = "详细分析结论：" + ("内容" * 40)
            relay.handle_event(sid, {"type": "final", "run_id": "run-ex", "content": full_text})
            self.assertIn("如需展开请直接说「展开」", channel.sent_texts[-1])
            submitted_before = len(host.submitted)
            res = runtime.handle_inbound(inbound("展开", peer="u-owner", chat="g-big", kind="group", message_id="ex2"))
            self.assertTrue(res.ok)
            self.assertEqual(len(host.submitted), submitted_before)
            self.assertEqual(channel.sent_texts[-1], full_text)

            # 2) 8.3.2 私聊非审批白名单成员触发审批时，发卡前直接拒绝不发审批卡
            runtime.handle_inbound(inbound("帮我改文件", peer="u-normal", chat="c-normal", kind="p2p", message_id="ap1"))
            sid2 = host.submitted[-1]["session_id"]
            resolved = []
            host.resolve_prompt = lambda prompt, payload: resolved.append((prompt.id, payload))
            before_out = len(channel.outbox)
            relay.handle_event(sid2, {"type": "tool_approval_required", "approval_id": "ap-deny-1",
                                      "tool": "shell", "message": "rm file"})
            new_deliveries = channel.outbox[before_out:]
            self.assertFalse(any(d.meta.get("card") for d in new_deliveries))
            self.assertTrue(any("不在审批白名单" in d.text for d in new_deliveries))
            self.assertEqual(resolved, [("ap-deny-1", {"decision": "deny"})])

    def test_new_vs_delete_confirmation_separation(self) -> None:
        """10.4 /new 开新上下文（保留旧档）与 /delete 二次确认删档彻底分离。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _ = _make_runtime(tmp)
            runtime.handle_inbound(inbound("你好", peer="u-owner", chat="c-104", message_id="m0"))
            sid1 = host.submitted[0]["session_id"]

            # /new 开新上下文并保留旧会话，无需二次确认
            r_new = runtime.handle_inbound(inbound("/new", peer="u-normal", chat="c-104", message_id="m1n"))
            self.assertTrue(r_new.ok)
            sid2 = runtime.sessions.get("fake:default:c-104").session_id
            self.assertNotEqual(sid1, sid2)

            # /delete 必须经二次确认，单发 /delete 不删绑定
            r_del1 = runtime.handle_inbound(inbound("/delete", peer="u-owner", chat="c-104", message_id="m2"))
            self.assertIn("/delete confirm", r_del1.reply)
            self.assertIsNotNone(runtime.sessions.get("fake:default:c-104"))

            # /delete confirm 真正解绑
            r_del2 = runtime.handle_inbound(inbound("/delete confirm", peer="u-owner", chat="c-104", message_id="m3"))
            self.assertIn("已删除当前会话绑定档案", r_del2.reply)
            self.assertIsNone(runtime.sessions.get("fake:default:c-104"))

    def test_checkpoint_continuation_and_background_push_gates(self) -> None:
        """10.5.1-10.5.9 / 16.7 断点续跑标记 + 四道闸后台补推（仅推终态/失败，严禁推桌面端与内部过程）。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("分析季度财报", peer="u-owner", chat="c-cp", message_id="cp1"))
            sid = host.submitted[0]["session_id"]

            # 模拟崩溃/超时打断 → 落盘 interrupted 断点
            runtime.checkpoints.mark_interrupted(sid, reason="crash")
            runtime.handle_inbound(inbound("继续", peer="u-owner", chat="c-cp", message_id="cp2"))
            self.assertIn("[续跑轮次：接续上次因进程重启中断的未完成任务", host.submitted[-1]["text"])
            self.assertIn("分析季度财报", host.submitted[-1]["text"])

            # /stop 标记 stop 不再触发续跑
            runtime.handle_inbound(inbound("/stop", peer="u-owner", chat="c-cp", message_id="cp3"))
            self.assertIsNone(runtime.checkpoints.pending_for(sid))

            # 10.5.4 / 10.5.9 后台补推四道闸：
            before = len(channel.outbox)
            # (a) 内部工具事件绝不推
            self.assertIsNone(runtime.handle_background_event(sid, {"type": "tool_call", "content": "ls"}))
            # (b) 桌面端来源及无 source 标记的普通网页端事件均绝不推
            self.assertIsNone(runtime.handle_background_event(sid, {"type": "final", "source": "desktop", "content": "私密"}))
            self.assertIsNone(runtime.handle_background_event(sid, {"type": "final", "content": "无来源标记也不推"}))
            # (c) 实时流活跃时不重复推
            self.assertIsNone(runtime.handle_background_event(sid, {"type": "final", "source": "schedule", "content": "重复"}, realtime_active=True))
            self.assertEqual(len(channel.outbox), before)
            # (d) 定时任务/子代理终态正常补推（且同 run_id 幂等去重）
            d = runtime.handle_background_event(sid, {"type": "final", "source": "schedule", "run_id": "cron-1", "content": "日报已生成"})
            self.assertIsNotNone(d)
            self.assertEqual(channel.sent_texts[-1], "日报已生成")
            self.assertIsNone(runtime.handle_background_event(sid, {"type": "final", "source": "schedule", "run_id": "cron-1", "content": "日报已生成"}))
            # (e) 后台失败补推清晰说明
            d_err = runtime.handle_background_event(sid, {"type": "run_failed", "source": "subagent", "run_id": "sub-1", "error": "上游超时"})
            self.assertIsNotNone(d_err)
            self.assertIn("后台任务未能完成：上游超时", channel.sent_texts[-1])

    def test_realtime_push_intermediate_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("帮我查一下", message_id="m-prog-1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            # 默认开启（True），且私聊默认不限制条数（0），同内容自动去重
            self.assertTrue(runtime.push_intermediate)
            self.assertEqual(runtime.max_private_progress, 0)
            self.assertEqual(runtime.max_group_progress, 2)
            for idx in range(1, 5):
                relay.handle_event(sid, {"type": "llm_response", "run_id": "r1", "content": f"正在查第{idx}步"})
                relay.handle_event(sid, {"type": "tool_call", "run_id": "r1", "tool": "read_file"})
            # 同一条文本经 is_final=False 再来一次时自动去重，不重复发
            relay.handle_event(sid, {"type": "assistant_final_committed", "run_id": "r1", "payload": {"content": "正在查第4步", "metadata": {"is_final": False}}})
            self.assertEqual(channel.sent_texts.count("正在查第4步"), 1)
            for idx in range(1, 5):
                self.assertIn(f"正在查第{idx}步", channel.sent_texts)
            relay.handle_event(sid, {"type": "final", "run_id": "r1", "content": "最终结果1"})
            self.assertEqual(channel.sent_texts[-1], "最终结果1")

            # 关闭（False）：仅发最终结论，不推中途回复
            runtime.push_intermediate = False
            before = len(channel.sent_texts)
            relay.handle_event(sid, {"type": "llm_response", "run_id": "r2", "content": "不应推送的中途1"})
            relay.handle_event(sid, {"type": "tool_call", "run_id": "r2", "tool": "read_file"})
            relay.handle_event(sid, {"type": "assistant_final_committed", "run_id": "r2", "payload": {"content": "不应推送的中途2", "metadata": {"is_final": False}}})
            # 关闭中途推送时仅保留开局回执（若首步未说话），不推「不应推送的中途1/2」
            self.assertNotIn("不应推送的中途1", channel.sent_texts[before:])
            self.assertNotIn("不应推送的中途2", channel.sent_texts[before:])
            relay.handle_event(sid, {"type": "final", "run_id": "r2", "content": "最终结果2"})
            self.assertEqual(channel.sent_texts[-1], "最终结果2")

            # 顶层 llm_response（真实宿主 session_event_bus 格式）：
            # 紧随 tool_call 时立即作为过程回复推送，且不再补发多余开局回执；紧随 final 时不重复发
            runtime.push_intermediate = True
            channel.outbox.clear()
            relay.handle_event(sid, {"type": "llm_response", "run_id": "r3", "content": "我先翻一下自己的功能手册。"})
            relay.handle_event(sid, {"type": "tool_call", "run_id": "r3", "tool": "read_file"})
            relay.handle_event(sid, {"type": "llm_response", "run_id": "r3", "content": "我确认下能力边界。"})
            relay.handle_event(sid, {"type": "tool_call", "run_id": "r3", "tool": "read_file"})
            relay.handle_event(sid, {"type": "llm_response", "run_id": "r3", "content": "这是最终完整回答。"})
            relay.handle_event(sid, {"type": "final", "run_id": "r3", "content": "这是最终完整回答。"})
            self.assertEqual(
                [(d.kind, d.text) for d in channel.outbox],
                [
                    ("progress", "我先翻一下自己的功能手册。"),
                    ("progress", "我确认下能力边界。"),
                    ("final", "这是最终完整回答。"),
                ],
            )

    def test_private_no_history_and_group_incremental_dedupe(self) -> None:
        """4.1 私聊不拉历史消息；群聊历史按会话增量去重（排除当轮触发消息、已注入消息及助手自身回复）。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            history_calls: list[str] = []
            feed: list[dict] = []

            def fake_items(chat_id: str, limit: int = 20):
                history_calls.append(chat_id)
                return list(feed)

            channel.fetch_recent_history_items = fake_items

            # 1) 私聊：绝不拉取历史，也不拼历史前缀
            feed.extend([
                {"id": "dm-0", "ts": 1000, "sender": "张三", "is_self": False, "line": "张三: 旧私聊消息"},
            ])
            r_dm = runtime.handle_inbound(inbound("你好私聊", peer="u-owner", chat="c-dm", kind="p2p", message_id="dm-1"))
            self.assertTrue(r_dm.ok)
            self.assertEqual(history_calls, [])
            self.assertEqual(host.submitted[-1]["text"], "你好私聊")

            # 2) 群聊首轮：去重同 id 并排除当轮触发消息本身
            feed[:] = [
                {"id": "g-1", "ts": 1000, "sender": "张三", "is_self": False, "line": "张三: 我们讨论下方案A"},
                {"id": "g-1", "ts": 1000, "sender": "张三", "is_self": False, "line": "张三: 我们讨论下方案A"},
                {"id": "g-2", "ts": 2000, "sender": "李四", "is_self": False, "line": "李四: 我倾向方案B"},
                {"id": "g-3", "ts": 3000, "sender": "u-owner", "is_self": False, "line": "u-owner: 总结一下"},
            ]
            r_g1 = runtime.handle_inbound(inbound("总结一下", peer="u-owner", chat="g-hist", kind="group", message_id="g-3"))
            self.assertTrue(r_g1.ok)
            self.assertEqual(history_calls, ["g-hist"])
            text1 = host.submitted[-1]["text"]
            self.assertIn("[群历史消息，供参考（按时间正序）]", text1)
            self.assertEqual(text1.count("张三: 我们讨论下方案A"), 1)
            self.assertIn("李四: 我倾向方案B", text1)
            # 当轮触发消息 g-3 不能在历史段重复出现
            self.assertNotIn("u-owner: 总结一下", text1.split("[当前消息]")[0])

            # 3) 群聊第 2 轮：期间只有助手自身回复 + 当轮新消息，无其他群成员新发言 -> 不再拼历史块
            feed.extend([
                {"id": "g-bot-1", "ts": 3500, "sender": "助手", "is_self": True, "line": "助手: 方案A和B各有优势"},
                {"id": "g-4", "ts": 4000, "sender": "u-owner", "is_self": False, "line": "u-owner: 再补充一点"},
            ])
            r_g2 = runtime.handle_inbound(inbound("再补充一点", peer="u-owner", chat="g-hist", kind="group", message_id="g-4"))
            self.assertTrue(r_g2.ok)
            text2 = host.submitted[-1]["text"]
            self.assertEqual(text2, "再补充一点")

            # 4) 群聊第 3 轮：期间王五发了一条未 @ 的新消息 -> 仅增量注入王五这一条，不重发旧历史与助手自身回复
            feed.extend([
                {"id": "g-bot-2", "ts": 4500, "sender": "助手", "is_self": True, "line": "助手: 好的补充如下"},
                {"id": "g-5", "ts": 5000, "sender": "王五", "is_self": False, "line": "王五: 预算上限是5万"},
                {"id": "g-6", "ts": 6000, "sender": "u-owner", "is_self": False, "line": "u-owner: 结合王五的意见评估"},
            ])
            r_g3 = runtime.handle_inbound(inbound("结合王五的意见评估", peer="u-owner", chat="g-hist", kind="group", message_id="g-6"))
            self.assertTrue(r_g3.ok)
            text3 = host.submitted[-1]["text"]
            self.assertIn("[上次对话以来的群新消息，供参考（按时间正序）]", text3)
            self.assertIn("王五: 预算上限是5万", text3)
            self.assertNotIn("张三: 我们讨论下方案A", text3)
            self.assertNotIn("李四: 我倾向方案B", text3)
            self.assertNotIn("助手: 好的补充如下", text3)
            self.assertNotIn("u-owner: 结合王五的意见评估", text3.split("[当前消息]")[0])

            # 5) /new 开新会话后游标重置，新会话首轮会重新拉取背景
            r_clr = runtime.handle_inbound(inbound("/new", peer="u-owner", chat="g-hist", kind="group", message_id="g-clr"))
            self.assertTrue(r_clr.ok)
            feed.append({"id": "g-7", "ts": 7000, "sender": "u-owner", "is_self": False, "line": "u-owner: 新会话问个问题"})
            r_g4 = runtime.handle_inbound(inbound("新会话问个问题", peer="u-owner", chat="g-hist", kind="group", message_id="g-7"))
            self.assertTrue(r_g4.ok)
            text4 = host.submitted[-1]["text"]
            self.assertIn("[群历史消息，供参考（按时间正序）]", text4)
            self.assertIn("王五: 预算上限是5万", text4)


if __name__ == "__main__":
    unittest.main()
