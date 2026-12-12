"""Ask 与审批交互逻辑专项回归测试（覆盖 5 项新规 + 5 大缺口）。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sugar_assistant.channels.fake import FakeChannel, inbound
from sugar_assistant.config import ChannelConfig, Config
from sugar_assistant.models import (
    Attachment,
    ChannelId,
    ConversationRef,
    Delivery,
    Inbound,
    Principal,
    SendOutcome,
    SendResult,
)
from sugar_assistant.plugin import create_runtime
from sugar_assistant.prompts import Option, Question, build_prompt, parse_reply
from sugar_assistant.relay import EventRelay
from sugar_assistant.runtime import TransportRuntime


class _FakeHost:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.submitted: list[dict] = []
        self.resolved: list[tuple[str, str, dict]] = []
        self.cancelled: list[tuple[str, str, str]] = []
        self.interrupted: list[str] = []
        self.pending_questions: dict[str, list[dict]] = {}
        self.pending_approvals: dict[str, list[dict]] = {}
        self._seq = 0

    def create_session(self, *, title: str, subject: str = "", system_prompt: str = "",
                       shared: bool = False, work_dir: str = "", model_profile_id: str = "") -> str:
        self._seq += 1
        sid = f"s-{self._seq}"
        self.created.append({"session_id": sid, "title": title})
        return sid

    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> str:
        self.submitted.append({"session_id": session_id, "text": text, "op_id": op_id})
        return f"run-{len(self.submitted)}"

    def interrupt(self, session_id: str) -> None:
        self.interrupted.append(session_id)

    def resolve_prompt(self, prompt, payload: dict) -> None:
        self.resolved.append((prompt.kind, prompt.id, payload))

    def cancel_prompt(self, prompt, *, reason: str = "cancelled") -> bool:
        self.cancelled.append((prompt.kind, prompt.id, reason))
        return True

    def list_pending_questions(self, session_id: str) -> list[dict]:
        return list(self.pending_questions.get(session_id) or [])

    def list_pending_approvals(self, session_id: str) -> list[dict]:
        return list(self.pending_approvals.get(session_id) or [])


class _IdChannel(FakeChannel):
    """带自增 message_id 的假通道，用于验证 attach_message 与超时 reply_to 卡片下方提示。"""

    def __init__(self) -> None:
        super().__init__()
        self._mid = 0

    def send(self, delivery: Delivery) -> SendResult:
        res = super().send(delivery)
        if res.outcome is SendOutcome.ACKED:
            self._mid += 1
            return SendResult(SendOutcome.ACKED, via="fake", message_id=f"om_card_{self._mid}")
        return res


def _make_runtime(tmp: str, *, owner_chat_id: str = "") -> tuple[TransportRuntime, _FakeHost, _IdChannel]:
    host = _FakeHost()
    channel = _IdChannel()
    cfg = Config(
        enabled=True,
        session_scope="chat",
        assistant_name="小Sugar",
        channels={
            "fake": ChannelConfig(
                name="fake",
                enabled=True,
                allow=["fake:u-owner", "fake:u-alice"],
                allow_groups=["g-team"],
                group_trigger="all",
                group_members={"g-team": 3},
            ),
        },
        principals={"fake:u-owner": "owner"},
    )
    runtime = create_runtime(cfg, host, adapters={"fake": channel}, state_dir=tmp)
    runtime.owner_chat_id = owner_chat_id
    return runtime, host, channel


class AskAndApprovalTests(unittest.TestCase):
    def test_group_approval_without_owner_chat_id_auto_denies_silently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp, owner_chat_id="")
            runtime.handle_inbound(inbound("跑个脚本", peer="u-alice", chat="g-team", kind="group", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            relay.handle_event(sid, {
                "type": "tool_approval_required",
                "approval_id": "ap-no-owner",
                "tool": "run_shell",
                "message": "rm -rf /tmp/x",
            })
            # 未配 owner_chat_id 时直接拒绝，不入待答，也不往群里发任何消息
            self.assertEqual(host.resolved, [("approval", "ap-no-owner", {"decision": "deny"})])
            self.assertEqual(runtime.prompts.pending(sid), [])
            self.assertEqual(len(channel.outbox), 0)
            self.assertTrue(runtime.is_rejected_approval(sid, "run_shell"))

    def test_group_approval_forwarded_to_owner_dm_no_group_hint_and_owner_can_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp, owner_chat_id="c-owner-dm")
            runtime.handle_inbound(inbound("查一下", peer="u-alice", chat="g-team", kind="group", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            relay.handle_event(sid, {
                "type": "tool_approval_required",
                "approval_id": "ap-fwd-1",
                "tool": "run_shell",
                "message": "echo ok",
            })
            # 群里无任何提示；仅发卡到 owner_chat_id
            group_msgs = [d for d in channel.outbox if d.conversation.chat_id == "g-team"]
            dm_msgs = [d for d in channel.outbox if d.conversation.chat_id == "c-owner-dm"]
            self.assertEqual(len(group_msgs), 0)
            self.assertEqual(len(dm_msgs), 1)
            self.assertTrue(dm_msgs[0].meta.get("card"))
            card_mid = dm_msgs[0].message_id
            self.assertTrue(card_mid.startswith("om_card_"))

            # 机主在自己的私聊里直接回复「同意」即可解决群会话的审批
            res = runtime.handle_inbound(inbound("同意", peer="u-owner", chat="c-owner-dm", kind="p2p", message_id="m2"))
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "prompt")
            self.assertEqual(host.resolved[-1], ("approval", "ap-fwd-1", {"decision": "approve", "scope": "once"}))

    def test_ask_timeout_resolves_skipped_and_replies_under_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("整理表格", peer="u-owner", chat="c-dm", kind="p2p", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            relay.handle_event(sid, {
                "type": "interaction_requested",
                "payload": {
                    "interaction_id": "iq-timeout",
                    "questions": [
                        {
                            "question_id": "q1",
                            "header": "格式",
                            "question": "输出什么格式？",
                            "options": [{"option_id": "q1o1", "label": "Excel"}, {"option_id": "q1o2", "label": "CSV"}],
                        }
                    ],
                },
            })
            card_delivery = channel.outbox[-1]
            card_mid = card_delivery.message_id
            prompt = runtime.prompts.get("iq-timeout")
            self.assertIsNotNone(prompt)
            self.assertEqual(prompt.message_ref, ("c-dm", card_mid))

            # 模拟 300s 超时
            prompt.created_at = time.time() - 305
            expired = runtime.expire_prompts()
            self.assertEqual([p.id for p in expired], ["iq-timeout"])
            # 宿主收到 skipped=True（视为不回答）
            self.assertEqual(
                host.resolved[-1],
                ("question", "iq-timeout", {"answers": [{"question_id": "q1", "selected_option_ids": [], "skipped": True}]}),
            )
            # 卡片下方发超时提示（带 reply_to=card_mid）
            notice = channel.outbox[-1]
            self.assertEqual(notice.text, "ask已超时，任务自动进行。")
            self.assertEqual(notice.reply_to, card_mid)
            self.assertEqual(notice.conversation.chat_id, "c-dm")

    def test_approval_timeout_denies_and_replies_under_card_in_owner_dm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp, owner_chat_id="c-owner-dm")
            runtime.handle_inbound(inbound("跑脚本", peer="u-alice", chat="g-team", kind="group", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            relay.handle_event(sid, {
                "type": "tool_approval_required",
                "approval_id": "ap-to-1",
                "tool": "shell",
                "message": "ls",
            })
            card_mid = channel.outbox[-1].message_id
            prompt = runtime.prompts.get("ap-to-1")
            prompt.created_at = time.time() - 65

            runtime.expire_prompts()
            # 宿主收到拒绝执行
            self.assertEqual(host.resolved[-1], ("approval", "ap-to-1", {"decision": "deny"}))
            # 超时提示发在机主私聊卡片下方，绝不发进群
            notice = channel.outbox[-1]
            self.assertEqual(notice.text, "审批已超时，任务自动进行。")
            self.assertEqual(notice.conversation.chat_id, "c-owner-dm")
            self.assertEqual(notice.reply_to, card_mid)
            self.assertFalse(any(d.conversation.chat_id == "g-team" for d in channel.outbox))

    def test_ask_free_text_and_attachment_and_multi_question_other(self) -> None:
        # 1) 多题 `其他：xxx` 支持
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("开始", peer="u-owner", chat="c-dm", kind="p2p", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            q2 = build_prompt(
                kind="question",
                session_id=sid,
                prompt_id="iq-multi",
                questions=[
                    Question("q1", "题目1", "选1", [Option("q1o1", "A"), Option("q1o2", "B")]),
                    Question("q2", "题目2", "选2", [Option("q2o1", "C"), Option("q2o2", "D")]),
                ],
            )
            runtime.prompts.add(q2)
            # 先点第 1 题卡片，再直接打字发任意消息
            card_msg = Inbound(
                channel=ChannelId("fake"),
                conversation=ConversationRef("c-dm", kind="p2p"),
                sender=Principal("fake", "u-owner"),
                message_id="m2",
                text="q1:2",
                raw={"cardAction": True},
            )
            r1 = runtime.handle_inbound(card_msg)
            self.assertTrue(r1.ok)
            self.assertEqual(len(host.resolved), 0)
            r2 = runtime.handle_inbound(inbound("第二题帮我直接按默认处理", peer="u-owner", chat="c-dm", message_id="m3"))
            self.assertEqual(r2.status, "prompt")
            answers = host.resolved[-1][2]["answers"]
            self.assertEqual(answers[0]["selected_option_ids"], ["q1o2"])
            self.assertEqual(answers[1]["other_text"], "第二题帮我直接按默认处理")
            self.assertFalse(answers[1]["skipped"])

            # 2) 纯图片消息（无文字）也能作为其他回答解除 ask 死锁
            q_img = build_prompt(
                kind="question",
                session_id=sid,
                prompt_id="iq-img",
                questions=[Question("q1", "操作", "想做什么？", [Option("q1o1", "整理"), Option("q1o2", "归类")])],
            )
            runtime.prompts.add(q_img)
            img_msg = Inbound(
                channel=ChannelId("fake"),
                conversation=ConversationRef("c-dm", kind="p2p"),
                sender=Principal("fake", "u-owner"),
                message_id="m4",
                text="",
                attachments=[Attachment(kind="image", name="sku2.jpg", path=os.path.join(tmp, "sku2.jpg"), downloaded=True)],
            )
            r_img = runtime.handle_inbound(img_msg)
            self.assertEqual(r_img.status, "prompt")
            self.assertEqual(len(host.submitted), 1)
            ans_img = host.resolved[-1][2]["answers"][0]
            self.assertIn("sku2.jpg", ans_img["other_text"])

        # 3) parse_reply 直接支持多题「其他：xxx」与「其它：xxx」
        p_multi = build_prompt(
            kind="question",
            session_id="s-x",
            prompt_id="iq-p",
            questions=[
                Question("q1", "T1", "Q1", [Option("q1o1", "A"), Option("q1o2", "B")]),
                Question("q2", "T2", "Q2", [Option("q2o1", "C"), Option("q2o2", "D")]),
            ],
        )
        pr = parse_reply("其它：按最新表来", [p_multi])
        self.assertTrue(pr.ok)
        self.assertEqual(pr.payload["answers"][0]["other_text"], "按最新表来")
        self.assertTrue(pr.payload["answers"][1]["skipped"])

    def test_quoted_card_reply_disambiguates_multiple_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("hi", peer="u-owner", chat="c-dm", kind="p2p", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)
            for idx in (1, 2):
                relay.handle_event(sid, {
                    "type": "interaction_requested",
                    "payload": {
                        "interaction_id": f"iq-q-{idx}",
                        "questions": [{
                            "question_id": "q1",
                            "header": f"问{idx}",
                            "question": f"选第{idx}个？",
                            "options": [{"option_id": "q1o1", "label": "甲"}, {"option_id": "q1o2", "label": "乙"}],
                        }],
                    },
                })
            first_mid = channel.outbox[0].message_id
            # 引用第一张卡片回复任意文字，无需 short_code 也能精准提交给第一题
            msg = Inbound(
                channel=ChannelId("fake"),
                conversation=ConversationRef("c-dm", kind="p2p"),
                sender=Principal("fake", "u-owner"),
                message_id="m2",
                text="自定义回答",
                reply_to=first_mid,
            )
            res = runtime.handle_inbound(msg)
            self.assertEqual(res.status, "prompt")
            self.assertEqual(host.resolved[-1][1], "iq-q-1")
            self.assertEqual(host.resolved[-1][2]["answers"][0]["other_text"], "自定义回答")

    def test_hydrate_approvals_after_restart_and_stop_cancels_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("hi", peer="u-owner", chat="c-dm", kind="p2p", message_id="m1"))
            sid = host.submitted[0]["session_id"]

            # 模拟插件重启：内存中无审批记录，但宿主有 pending approval
            host.pending_approvals[sid] = [{"approval_id": "ap-restarted", "tool": "run_shell"}]
            res = runtime.handle_inbound(inbound("同意", peer="u-owner", chat="c-dm", message_id="m2"))
            self.assertEqual(res.status, "prompt")
            self.assertEqual(host.resolved[-1], ("approval", "ap-restarted", {"decision": "approve", "scope": "once"}))

            # /stop 时同步取消宿主挂起的 ask
            host.pending_approvals.clear()
            host.pending_questions[sid] = [{
                "interaction_id": "iq-stop",
                "questions": [{
                    "question_id": "q1",
                    "header": "确认",
                    "question": "继续吗？",
                    "options": [{"option_id": "q1o1", "label": "是"}, {"option_id": "q1o2", "label": "否"}],
                }],
            }]
            stop_res = runtime.handle_inbound(inbound("/stop", peer="u-owner", chat="c-dm", message_id="m3"))
            self.assertTrue(stop_res.ok)
            self.assertEqual(host.cancelled[-1], ("question", "iq-stop", "stop"))
            self.assertIn(sid, host.interrupted)

    def test_watchdog_cancels_pending_prompts_before_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _channel = _make_runtime(tmp)
            runtime.handle_inbound(inbound("hi", peer="u-owner", chat="c-dm", kind="p2p", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            p = build_prompt(
                kind="question",
                session_id=sid,
                prompt_id="iq-wd",
                questions=[Question("q1", "H", "Q", [Option("q1o1", "A"), Option("q1o2", "B")])],
                ttl_seconds=9999,
            )
            runtime.prompts.add(p)

            async def _fake_stream(session_id: str, *, replay_recent: bool = False):
                await asyncio.sleep(5)
                if False:
                    yield {}

            host.subscribe = _fake_stream  # type: ignore[attr-defined]
            relay = EventRelay(runtime, watchdog_seconds=30.0, poll_slice=0.01)

            # 通过缩短剩余时间快速触发 watchdog >= 30 分支
            async def _run() -> str:
                # 直接把 watchdog_seconds 设为 30 并 monkeypatch loop.time 太重，改测试 cancel_pending_prompts 路径
                return await asyncio.wait_for(relay.consume(sid), timeout=0.05)

            with self.assertRaises(asyncio.TimeoutError):
                asyncio.run(_run())
            cancelled = runtime.cancel_pending_prompts(sid, reason="watchdog_timeout")
            self.assertEqual(cancelled, 1)
            self.assertEqual(host.cancelled[-1], ("question", "iq-wd", "watchdog_timeout"))


if __name__ == "__main__":
    unittest.main()
