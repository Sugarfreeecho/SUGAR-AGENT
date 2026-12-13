"""回归测试：覆盖 QQ/IM 通道审批选择、高危选项约束、事件循环超时自动拒绝、单轮预算暂停与桌面端同步。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sugar_assistant.bridge.sugaragent import HostBridgeError, SugarAgentHost
from sugar_assistant.channels.fake import FakeChannel, inbound
from sugar_assistant.config import ChannelConfig, Config
from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal
from sugar_assistant.plugin import create_runtime
from sugar_assistant.prompts import Option, build_prompt
from sugar_assistant.relay import EventRelay
from sugar_assistant.service import SugarAssistantService


class _StrictIdempotentService:
    """模拟 SugarAgent remote_control/service.py：approval.resolve 强制要求 idempotency_key。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.queues: dict[str, asyncio.Queue] = {}

    async def execute(self, principal, method, params, *, idempotency_key=""):
        if method in {"session.create", "session.send", "session.interrupt", "approval.resolve"} and not idempotency_key:
            raise RuntimeError("this method requires idempotency_key")
        self.calls.append({"principal": principal, "method": method, "params": dict(params), "key": idempotency_key})
        if method == "session.create":
            return {"session_id": "s-qq-1"}, False
        if method == "session.send":
            return {"run_id": f"run-{len(self.calls)}"}, False
        if method == "approval.resolve":
            sid = params["session_id"]
            q = self.queues.get(sid)
            if q is not None:
                await q.put({"type": "approval_resolved", "approval_id": params["approval_id"], "approve": params["approve"]})
                if params["approve"]:
                    await q.put({"type": "final", "content": "已按审批执行完成。"})
                else:
                    await q.put({"type": "final", "content": "操作已拒绝，我换个安全方案继续。"})
            return {"ok": True, "session_id": sid, "approval_id": params["approval_id"]}, False
        return {"ok": True}, False

    async def subscribe(self, session_id: str, *, replay_recent: bool = False):
        q = self.queues.setdefault(session_id, asyncio.Queue())
        while True:
            item = await q.get()
            if item is None:
                return
            yield item


def _qq_inbound(text: str, *, peer: str = "AA11BB22CC33DD44EE55FF6677889900", chat: str | None = None,
                mid: str = "m1") -> Inbound:
    return Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id=chat or peer, kind="p2p"),
        sender=Principal("qq", peer, display="机主"),
        message_id=mid,
        text=text,
    )


def _make_qq_runtime(tmp: str, host, *, owner_peer: str = "AA11BB22CC33DD44EE55FF6677889900"):
    channel = FakeChannel()
    cfg = Config(
        enabled=True,
        session_scope="chat",
        assistant_name="小Sugar",
        channels={
            "qq": ChannelConfig(
                name="qq",
                enabled=True,
                allow=[owner_peer, "OTHER_USER"],
            )
        },
        principals={f"qq:{owner_peer}": "机主"},
    )
    runtime = create_runtime(cfg, host, adapters={"qq": channel}, state_dir=tmp)
    return runtime, channel


class QQApprovalFixesTests(unittest.TestCase):
    def test_bridge_approval_resolve_always_passes_idempotency_key(self) -> None:
        service = _StrictIdempotentService()
        host = SugarAgentHost(service)
        prompt = build_prompt(kind="approval", session_id="s-1", prompt_id="ap-1")

        host.resolve_prompt(prompt, {"decision": "approve", "scope": "once"})
        host.resolve_prompt(prompt, {"decision": "approve", "scope": "session"})
        host.resolve_prompt(prompt, {"decision": "deny"})

        self.assertEqual(len(service.calls), 3)
        for call in service.calls:
            self.assertEqual(call["method"], "approval.resolve")
            self.assertTrue(call["key"], "approval.resolve 必须携带非空 idempotency_key")
            self.assertNotIn("decision", call["params"])
        self.assertIs(service.calls[0]["params"]["approve"], True)
        self.assertNotIn("always", service.calls[0]["params"])
        self.assertIs(service.calls[1]["params"]["approve"], True)
        self.assertIs(service.calls[1]["params"]["always"], True)
        self.assertIs(service.calls[2]["params"]["approve"], False)

    def test_bridge_persists_human_interaction_and_security_grant_before_waking_waiter(self) -> None:
        """真实宿主路径：批准时必须先写 human_interaction + security.add_approval_grant，再唤醒 approval.resolve。"""
        order: list[tuple] = []

        class _FakeHIService:
            def get(self, sid, aid, *, kind="approval"):
                return {
                    "approval_id": aid,
                    "session_id": sid,
                    "status": "pending",
                    "security_request_digest": "req-digest-1",
                    "security_grant_digest": "sess-digest-1",
                }

            def resolve_approval(self, sid, aid, decision, *, resolver=None, rejection_reason=""):
                order.append(("hi.resolve_approval", sid, aid, decision, resolver))
                return {
                    "approval_id": aid,
                    "session_id": sid,
                    "status": "resolved",
                    "decision": decision,
                    "security_request_digest": "req-digest-1",
                    "security_grant_digest": "sess-digest-1",
                }

        class _OrderTrackingService(_StrictIdempotentService):
            async def execute(self, principal, method, params, *, idempotency_key=""):
                order.append(("service.execute", method, params.get("approve"), bool(idempotency_key)))
                return await super().execute(principal, method, params, idempotency_key=idempotency_key)

        fake_hi_mod = mock.MagicMock()
        fake_hi_mod.get_human_interaction_service.return_value = _FakeHIService()
        fake_gate_mod = mock.MagicMock()
        fake_gate_mod.has_live_approval_waiter.return_value = True
        fake_sec_mod = mock.MagicMock()
        fake_sec_mod.add_approval_grant.side_effect = lambda sid, digest, dec: order.append(
            ("security.add_approval_grant", sid, digest, dec)
        )
        fake_bus_mod = mock.MagicMock()

        async def _pub(sid, ev):
            order.append(("bus.publish", sid, ev.get("type"), ev.get("decision")))

        fake_bus_mod.publish_session_event = _pub

        service = _OrderTrackingService()
        host = SugarAgentHost(service)
        prompt = build_prompt(kind="approval", session_id="s-1", prompt_id="ap-grant-1")

        with mock.patch.dict(sys.modules, {
            "human_interaction": fake_hi_mod,
            "tool_approval_gate": fake_gate_mod,
            "security": fake_sec_mod,
            "session_event_bus": fake_bus_mod,
        }):
            host.resolve_prompt(prompt, {"decision": "approve", "scope": "session"})

        self.assertEqual([item[0] for item in order], [
            "hi.resolve_approval",
            "security.add_approval_grant",
            "service.execute",
            "bus.publish",
        ])
        self.assertEqual(order[0][3], "allow_session")
        self.assertEqual(order[1], ("security.add_approval_grant", "s-1", "sess-digest-1", "allow_session"))
        self.assertEqual(order[2], ("service.execute", "approval.resolve", True, True))
        self.assertEqual(order[3], ("bus.publish", "s-1", "approval_resolved", "allow_session"))

    def test_qq_force_approval_hides_session_option_and_rejects_3_without_queuing(self) -> None:
        """高危审批（force_approval=True / allow_session_available=False）仅展示 1/2，回复 3 或 始终允许 给出清晰提示。"""
        with tempfile.TemporaryDirectory() as tmp:
            service = _StrictIdempotentService()
            host = SugarAgentHost(service)
            runtime, channel = _make_qq_runtime(tmp, host)

            r0 = runtime.handle_inbound(_qq_inbound("帮我清理测试文件", mid="m0"))
            self.assertTrue(r0.ok)
            sid = r0.session_id

            relay = EventRelay(runtime)
            relay.handle_event(sid, {
                "type": "approval_requested",
                "payload": {
                    "approval_id": "ap-danger-1",
                    "tool": "run_shell",
                    "title": "危险命令，需要确认",
                    "message": "rm test.py",
                    "force_approval": True,
                    "allow_session_available": False,
                },
            })

            card_msg = channel.outbox[-1].text
            self.assertIn("1. 同意（只这一次）", card_msg)
            self.assertIn("2. 拒绝", card_msg)
            self.assertNotIn("3. 始终允许", card_msg)

            # 回复 3 和 始终允许 都不应排队到宿主，而是明确告知仅支持 1/2
            r_three = runtime.handle_inbound(_qq_inbound("3", mid="m1"))
            self.assertFalse(r_three.ok)
            self.assertEqual(r_three.status, "prompt_invalid")
            self.assertIn("1", r_three.reply)

            r_always = runtime.handle_inbound(_qq_inbound("始终允许", mid="m2"))
            self.assertFalse(r_always.ok)
            self.assertEqual(r_always.status, "prompt_invalid")
            self.assertIn("不支持本会话始终允许", r_always.reply)

            # 回复 1 正常通过
            r_ok = runtime.handle_inbound(_qq_inbound("1", mid="m3"))
            self.assertTrue(r_ok.ok)
            self.assertEqual(r_ok.status, "prompt")
            self.assertEqual(r_ok.reply, "已提交。")
            resolve_calls = [c for c in service.calls if c["method"] == "approval.resolve"]
            self.assertEqual(len(resolve_calls), 1)
            self.assertIs(resolve_calls[0]["params"]["approve"], True)
            self.assertTrue(resolve_calls[0]["key"])

    def test_qq_approval_timeout_in_async_relay_auto_denies_without_loop_deadlock_or_budget_kill(self) -> None:
        """核心回归：在真实事件循环中跑 EventRelay.consume()，审批超时必须 off-loop 调宿主自动拒绝，且不得被单轮预算误杀。"""
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                service = _StrictIdempotentService()
                host = SugarAgentHost(service)
                host.bind_loop(asyncio.get_running_loop())
                runtime, channel = _make_qq_runtime(tmp, host)

                # 通过 Service 走完整入站 + relay 生命周期；刻意把 turn_budget_sec 设短于审批等待时间，验证等审批不消耗预算
                svc = SugarAssistantService(runtime, turn_budget_sec=0.18, relay_timeout=0.0)
                svc.relay.poll_slice = 0.03

                res = await svc.handle(_qq_inbound("执行需要审批的命令", mid="m-start"))
                self.assertTrue(res.ok)
                sid = res.session_id
                await asyncio.sleep(0.02)

                # 宿主发出审批请求
                q = service.queues[sid]
                await q.put({
                    "type": "approval_requested",
                    "approval_id": "ap-timeout-qq",
                    "tool": "run_shell",
                    "title": "危险命令，需要确认",
                    "message": "rm foo",
                    "force_approval": True,
                    "allow_session_available": False,
                })
                await asyncio.sleep(0.05)

                prompt = runtime.prompts.get("ap-timeout-qq")
                self.assertIsNotNone(prompt)
                # 缩短本地 TTL 为 0.25s（大于 turn_budget_sec=0.18s），模拟真实 180s > 120s 场景
                prompt.ttl_seconds = 0.25

                # 等待超时触发、自动拒绝并让宿主推送后续 final 回复
                relay_task = svc._relay_tasks.get(sid)
                self.assertIsNotNone(relay_task)
                await asyncio.wait_for(relay_task, timeout=3.0)
                await svc.close()

                resolve_calls = [c for c in service.calls if c["method"] == "approval.resolve"]
                self.assertEqual(len(resolve_calls), 1, "超时必须实际向宿主发送 approval.resolve(deny)")
                self.assertEqual(resolve_calls[0]["params"]["approval_id"], "ap-timeout-qq")
                self.assertIs(resolve_calls[0]["params"]["approve"], False)
                self.assertTrue(resolve_calls[0]["key"])

                texts = [d.text for d in channel.outbox]
                self.assertTrue(any("审批已超时，任务自动进行。" in t for t in texts), texts)
                self.assertTrue(any("操作已拒绝，我换个安全方案继续。" in t for t in texts), texts)
                self.assertFalse(any("我先暂停并保存当前进度" in t for t in texts), "等审批时间不得消耗单轮预算")

        asyncio.run(scenario())

    def test_qq_approval_reply_keeps_live_relay_and_receives_final(self) -> None:
        """用户在 QQ 回复 1 批准时，不得取消当前运行中的 relay 任务，审批后的终态回复必须稳定送达 QQ。"""
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                service = _StrictIdempotentService()
                host = SugarAgentHost(service)
                host.bind_loop(asyncio.get_running_loop())
                runtime, channel = _make_qq_runtime(tmp, host)

                svc = SugarAssistantService(runtime, turn_budget_sec=0.20, relay_timeout=0.0)
                svc.relay.poll_slice = 0.03

                r0 = await svc.handle(_qq_inbound("跑一下命令", mid="m-start"))
                sid = r0.session_id
                await asyncio.sleep(0.02)
                relay_before = svc._relay_tasks.get(sid)
                self.assertIsNotNone(relay_before)

                await service.queues[sid].put({
                    "type": "approval_requested",
                    "approval_id": "ap-live-1",
                    "tool": "run_shell",
                    "title": "确认执行",
                    "message": "echo hi",
                })
                await asyncio.sleep(0.25)  # 故意超过 turn_budget_sec=0.20，模拟用户思考 130 秒后再点 1

                r_ans = await svc.handle(_qq_inbound("1", mid="m-ans"))
                self.assertTrue(r_ans.ok)
                self.assertEqual(r_ans.status, "prompt")
                # 不应取消原 relay
                self.assertFalse(relay_before.cancelled())

                await asyncio.wait_for(relay_before, timeout=3.0)
                await svc.close()

                texts = [d.text for d in channel.outbox]
                self.assertTrue(any("已提交。" in t for t in texts), texts)
                self.assertTrue(any("已按审批执行完成。" in t for t in texts), texts)
                self.assertFalse(any("我先暂停并保存当前进度" in t for t in texts), texts)

        asyncio.run(scenario())

    def test_desktop_approval_resolved_event_closes_pending_prompt(self) -> None:
        """桌面端手动点选审批后，relay 收到 approval_resolved 立即关闭本地 pending，不再误触发超时。"""
        with tempfile.TemporaryDirectory() as tmp:
            service = _StrictIdempotentService()
            host = SugarAgentHost(service)
            runtime, channel = _make_qq_runtime(tmp, host)

            r0 = runtime.handle_inbound(_qq_inbound("跑命令", mid="m0"))
            sid = r0.session_id
            relay = EventRelay(runtime)
            relay.handle_event(sid, {
                "type": "approval_requested",
                "approval_id": "ap-desk-1",
                "tool": "run_shell",
                "title": "确认",
            })
            self.assertEqual(len(runtime.prompts.pending(sid)), 1)

            # 桌面端审批完成后广播 approval_resolved（即使带 source=webui 也要关闭本地 pending）
            relay.handle_event(sid, {
                "type": "approval_resolved",
                "source": "webui",
                "approval_id": "ap-desk-1",
                "decision": "allow_once",
            })
            self.assertEqual(runtime.prompts.pending(sid), [])
            prompt = runtime.prompts.get("ap-desk-1")
            prompt.created_at = time.time() - 999
            self.assertEqual(runtime.expire_prompts(), [])

    def test_unauthorized_user_cannot_bypass_approval_with_chinese_keyword(self) -> None:
        """非审批白名单用户回复「同意」也必须被拦截，不能绕过 can_approve。"""
        with tempfile.TemporaryDirectory() as tmp:
            service = _StrictIdempotentService()
            host = SugarAgentHost(service)
            runtime, _channel = _make_qq_runtime(tmp, host)

            r0 = runtime.handle_inbound(_qq_inbound("任务", mid="m0"))
            sid = r0.session_id
            runtime.prompts.add(build_prompt(kind="approval", session_id=sid, prompt_id="ap-sec-1"))

            r_unauth = runtime.handle_inbound(_qq_inbound("同意", peer="OTHER_USER", chat="AA11BB22CC33DD44EE55FF6677889900", mid="m1"))
            self.assertFalse(r_unauth.ok)
            self.assertEqual(r_unauth.status, "denied")
            self.assertIn("不在审批白名单", r_unauth.reply)
            self.assertEqual([c for c in service.calls if c["method"] == "approval.resolve"], [])

    def test_expire_prompts_reports_honest_error_when_host_deny_fails(self) -> None:
        """若宿主拒绝和取消都失败，不得谎称「任务自动进行」，必须记录失败事件并告知用户在桌面端处理。"""
        class _BrokenHost:
            def create_session(self, **_kw):
                return "s-broken"

            def submit(self, *_a, **_kw):
                return "run-1"

            def resolve_prompt(self, _prompt, _payload):
                raise RuntimeError("host unavailable")

            def cancel_prompt(self, _prompt, *, reason="cancelled"):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            runtime, channel = _make_qq_runtime(tmp, _BrokenHost())
            r0 = runtime.handle_inbound(_qq_inbound("任务", mid="m0"))
            sid = r0.session_id
            p = build_prompt(kind="approval", session_id=sid, prompt_id="ap-fail-1", ttl_seconds=0.01)
            p.created_at = time.time() - 5
            runtime.prompts.add(p)

            runtime.expire_prompts()
            notice = channel.outbox[-1].text
            self.assertIn("自动拒绝未成功", notice)
            self.assertNotIn("任务自动进行", notice)


if __name__ == "__main__":
    unittest.main()
