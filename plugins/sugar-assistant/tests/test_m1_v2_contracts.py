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
        return [{"session_id": item["session_id"], "title": item["title"]} for item in self.created]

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
            # 非白名单用户可用 /help，但被拦截 /new (2档) 与 /list (3档)
            r_help = runtime.handle_inbound(inbound("/help", peer="u-normal", message_id="c1"))
            self.assertIn("/new", r_help.reply)
            r_new = runtime.handle_inbound(inbound("/new 标题", peer="u-normal", message_id="c2"))
            self.assertIn("需要白名单权限", r_new.reply)
            # 白名单用户可用 /new，但不可用 /list（最高档）
            r_wl_new = runtime.handle_inbound(inbound("/new 标题", peer="u-wl", message_id="c3"))
            self.assertIn("已开新对话", r_wl_new.reply)
            r_wl_list = runtime.handle_inbound(inbound("/list", peer="u-wl", message_id="c4"))
            self.assertIn("账户主", r_wl_list.reply)
            # 机主可用 /list
            r_owner_list = runtime.handle_inbound(inbound("/list", peer="u-owner", message_id="c5"))
            self.assertIn("最近的对话", r_owner_list.reply)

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

            # 2) 群聊中间说明上限为 1 条
            relay.handle_event(sid, {"type": "ui_event", "run_id": "run-1",
                                     "payload": {"type": "llm_response", "content": "进展1"}})
            relay.handle_event(sid, {"type": "ui_event", "run_id": "run-1",
                                     "payload": {"type": "llm_response", "content": "进展2"}})
            prog = [d for d in channel.outbox if d.kind == "progress"]
            self.assertEqual(len(prog), 1)

            # 3) 群聊审批严禁发卡片到群里：卡片发去 owner_chat_id，群里只发短提示
            relay.handle_event(sid, {"type": "tool_approval_required", "approval_id": "ap-1",
                                     "tool": "shell", "message": "rm -rf /tmp/x"})
            group_cards = [d for d in channel.outbox if d.conversation.chat_id == "g-big" and d.meta.get("card")]
            dm_cards = [d for d in channel.outbox if d.conversation.chat_id == "c-owner-dm" and d.meta.get("card")]
            self.assertEqual(len(group_cards), 0)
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
            self.assertEqual(host.created[0]["title"], "小诸葛私聊-老吴")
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


if __name__ == "__main__":
    unittest.main()
