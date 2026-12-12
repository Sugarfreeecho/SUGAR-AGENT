"""回归测试：覆盖 sugar-assistant-qq-relay-error.md 的全部 P0/P1/P2/P3 修复项。

覆盖点：
  1. P0 空通道启动（adapters={}）→ 热启动注入通道适配器 → DeliveryQueue 闭包共享同一 dict 引用；
  2. P1 投递失败/配额耗尽/去重跳过/relay 异常均落 delivery 事件并回写 op 终态，失败终态可自动补推；
  3. P1 reconcile_stale_ops(include_all_inactive=True) 全量对账所有非活跃未终结 op（不漏掉 <600s 的）；
  4. P1 IM 单轮预算（时间预算 & 工具调用次数预算）触发暂存断点并回一句，用户回「继续」续跑；
  5. P2 send_notify 统一走 DeliveryQueue，空通道启动在 panel.config_warnings / status_payload 可见告警；
  6. P3 _merge_items 不再把未归拢的 data/inbound/qq/... 本机绝对路径拼进用户正文。
"""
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

from sugar_assistant import panel
from sugar_assistant.channels.fake import FakeChannel, inbound
from sugar_assistant.config import ChannelConfig, Config
from sugar_assistant.console import ConsoleStore
from sugar_assistant.models import Attachment, ChannelId, ConversationRef, Inbound, Principal, SendOutcome, SendResult
from sugar_assistant.plugin import create_runtime
from sugar_assistant.quota import quota_for
from sugar_assistant.relay import EventRelay
from sugar_assistant.service import SugarAssistantService


class _FakeHost:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.submitted: list[dict] = []
        self.interrupted: list[str] = []
        self.history_by_session: dict[str, list[dict]] = {}
        self.stream_active: dict[str, bool] = {}
        self._seq = 0

    def create_session(
        self,
        *,
        title: str,
        subject: str = "",
        system_prompt: str = "",
        shared: bool = False,
        work_dir: str = "",
        model_profile_id: str = "",
    ) -> str:
        self._seq += 1
        sid = f"s-{self._seq}"
        self.created.append({"session_id": sid, "title": title})
        return sid

    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> str:
        self.submitted.append({"session_id": session_id, "text": text, "op_id": op_id})
        return f"run-{len(self.submitted)}"

    def interrupt(self, session_id: str) -> None:
        self.interrupted.append(session_id)

    def session_state(self, session_id: str) -> dict:
        return {"stream_active": bool(self.stream_active.get(session_id, False))}

    def call(self, method: str, params: dict, *, idempotency_key: str = "") -> dict:
        if method == "session.history":
            sid = str(params.get("session_id") or "")
            return {"events": list(self.history_by_session.get(sid, []))}
        return {"ok": True}


def _qq_inbound(text: str, *, message_id: str = "qq-m1", peer: str = "OPENID_1") -> Inbound:
    return Inbound(
        channel=ChannelId("qq", "default"),
        conversation=ConversationRef(chat_id=peer, kind="p2p"),
        sender=Principal("qq", peer, display="测试用户"),
        message_id=message_id,
        text=text,
    )


class QqRelayErrorFixesTests(unittest.TestCase):
    # ------------------------------------------------------------------ P0
    def test_empty_adapters_boot_then_hot_start_shares_same_dict_with_delivery_queue(self) -> None:
        """P0：空通道启动（adapters={}）后热启动注入 qq，DeliveryQueue 闭包必须看到同一 dict 引用。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            empty_cfg = Config(enabled=True, channels={})
            adapters: dict = {}

            runtime = create_runtime(empty_cfg, host, adapters=adapters, console=console, state_dir=tmp)
            self.assertIs(runtime.adapters, adapters, "runtime.adapters 必须与传入的空 dict 为同一对象")

            # 模拟扫码绑定后的热启动（写入同一个 adapters 字典并开放准入与配额）
            qq_channel = FakeChannel(id="qq")
            runtime.adapters["qq"] = qq_channel
            runtime.admission.enabled_channels = {"qq"}
            runtime.admission.allowed_principals = {"qq:OPENID_1"}
            runtime.quota.register("qq", quota_for("rate"))

            res = runtime.handle_inbound(_qq_inbound("在吗", message_id="qq-hot-1"))
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "accepted")

            delivery = runtime.on_host_event(res.session_id, "我在，热启动后正常回复。", kind="final", event_id="ev-hot-1")
            self.assertIsNotNone(delivery)
            self.assertEqual(delivery.status, "acked")
            self.assertEqual(qq_channel.sent_texts, ["我在，热启动后正常回复。"])
            op = runtime.ops.get(res.op_id)
            self.assertIsNotNone(op)
            self.assertEqual(op.status, "done")

    # ------------------------------------------------------------------ P1 投递终态与补推
    def test_missing_adapter_and_quota_exhausted_record_delivery_and_finalize_op(self) -> None:
        """P1：通道缺失或配额耗尽时不得静默丢失或让 op 停在 running；通道恢复后自动补推。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            cfg = Config(
                enabled=True,
                channels={"qq": ChannelConfig(name="qq", enabled=True, allow=["qq:OPENID_1"], quota="window10")},
                principals={"qq:OPENID_1": "owner"},
            )
            adapters: dict = {}  # 故意未注册 qq 适配器
            runtime = create_runtime(cfg, host, adapters=adapters, console=console, state_dir=tmp)

            # 1) 缺失适配器：DeliveryQueue 不抛异常，记录 delivery(failed) + 回写 op=failed + 落盘 failed_deliveries
            r1 = runtime.handle_inbound(_qq_inbound("第一条", message_id="qq-miss-1"))
            self.assertTrue(r1.ok)
            d1 = runtime.on_host_event(r1.session_id, "延迟补发的回复", kind="final", event_id="ev-miss-1")
            self.assertIsNotNone(d1)
            self.assertEqual(d1.status, "failed")
            self.assertEqual(runtime.ops.get(r1.op_id).status, "failed")
            deliveries = [e for e in console.events(50) if e.get("kind") == "delivery" and e.get("session_id") == r1.session_id]
            self.assertTrue(any(e.get("status") == "failed" for e in deliveries))

            # 通道恢复后自动补推刚才失败的终态消息
            qq_ch = FakeChannel(id="qq")
            runtime.adapters["qq"] = qq_ch
            flushed = runtime.flush_failed_deliveries(channel="qq")
            self.assertEqual(flushed, 1)
            self.assertEqual(qq_ch.sent_texts, ["延迟补发的回复"])

            # 2) 配额耗尽：记录 delivery(skipped) + 回写 op=failed（不静默返回 None）
            r2 = runtime.handle_inbound(_qq_inbound("第二条", message_id="qq-quota-1"))
            self.assertTrue(r2.ok)
            # 把 window10 配额打满
            conv_key = runtime.sessions.current_conversation(r2.session_id)
            assert conv_key is not None
            for _ in range(10):
                runtime.quota.charge(conv_key)
            d2 = runtime.on_host_event(r2.session_id, "超配额回复", kind="final", event_id="ev-quota-1")
            self.assertIsNone(d2)
            self.assertEqual(runtime.ops.get(r2.op_id).status, "failed")
            skipped = [
                e for e in console.events(50)
                if e.get("kind") == "delivery" and e.get("session_id") == r2.session_id and e.get("status") == "skipped"
            ]
            self.assertTrue(skipped)

    def test_relay_dedupe_and_error_always_finalize_op(self) -> None:
        """P1：relay 去重跳过、run_finished 无终态、以及消费抛异常都必须把 op 收口到终态。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            ch = FakeChannel(id="fake")
            cfg = Config(
                enabled=True,
                channels={"fake": ChannelConfig(name="fake", enabled=True, allow=["fake:u1"])},
                principals={"fake:u1": "owner"},
            )
            runtime = create_runtime(cfg, host, adapters={"fake": ch}, console=console, state_dir=tmp)

            # 1) 终态与中间进度一致被去重跳过 → op 仍收口为 done
            r1 = runtime.handle_inbound(inbound("查一下", peer="u1", message_id="m-dedupe"))
            relay = EventRelay(runtime)
            relay.handle_event(r1.session_id, {"type": "llm_response", "run_id": "r1", "content": "结果是 42"})
            relay.handle_event(r1.session_id, {"type": "tool_start", "run_id": "r1", "tool_call_id": "tc-1"})
            ended = relay.handle_event(r1.session_id, {"type": "final", "run_id": "r1", "content": "结果是 42"})
            self.assertEqual(ended, "final")
            self.assertEqual(runtime.ops.get(r1.op_id).status, "done")

            # 2) service._relay 订阅抛异常 → 落 delivery(failed) 且 op 置为 failed
            r2 = runtime.handle_inbound(inbound("异常测试", peer="u1", message_id="m-exc"))

            def _boom_subscribe(_sid: str, *, replay_recent: bool = False):
                raise RuntimeError("boom subscribe")

            host.subscribe = _boom_subscribe  # type: ignore[attr-defined]
            service = SugarAssistantService(runtime)
            asyncio.run(service._relay(r2.session_id))
            self.assertEqual(runtime.ops.get(r2.op_id).status, "failed")
            evs = console.events(50)
            self.assertTrue(any(e.get("kind") == "relay_error" for e in evs))
            self.assertTrue(any(e.get("kind") == "delivery" and e.get("status") == "failed" for e in evs))

    # ------------------------------------------------------------------ P1 全量对账
    def test_reconcile_stale_ops_cleans_all_inactive_ops_including_recent_ones(self) -> None:
        """P1：启动/重载全量对账必须清理所有非活跃未终结 op（即使 <600s），仅保留真正 stream_active 的最新一条。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            ch = FakeChannel(id="qq")
            cfg = Config(
                enabled=True,
                channels={"qq": ChannelConfig(name="qq", enabled=True, allow=["qq:U1", "qq:U2"])},
                principals={"qq:U1": "owner", "qq:U2": "owner"},
            )
            runtime = create_runtime(cfg, host, adapters={"qq": ch}, console=console, state_dir=tmp)

            # 不活跃会话 s-1 上有 3 条 running op（1 条 >600s，2 条仅几秒前，模拟重载场景）
            r1 = runtime.handle_inbound(_qq_inbound("第一句", message_id="m1", peer="U1"))
            r2 = runtime.handle_inbound(_qq_inbound("第二句", message_id="m2", peer="U1"))
            r3 = runtime.handle_inbound(_qq_inbound("第三句", message_id="m3", peer="U1"))
            # 把 r1 改老到 15 分钟前，r2/r3 保持刚刚创建（<600s）
            def _age_r1(data: dict) -> None:
                data["ops"][r1.op_id]["updated_at"] = time.time() - 900

            runtime.ops._store.update(_age_r1)
            host.stream_active[r1.session_id] = False
            host.history_by_session[r1.session_id] = [{"content": "第三句"}]

            # 活跃会话 s-2 上有 1 条真正正在跑的 op（stream_active=True）
            r_active = runtime.handle_inbound(_qq_inbound("长任务中", message_id="m-live", peer="U2"))
            host.stream_active[r_active.session_id] = True

            report = runtime.reconcile_stale_ops(include_all_inactive=True)
            by_id = {row["op_id"]: row["status"] for row in report}

            self.assertEqual(by_id.get(r1.op_id), "expired")
            self.assertEqual(by_id.get(r2.op_id), "expired")
            self.assertEqual(by_id.get(r3.op_id), "done")
            self.assertNotIn(r_active.op_id, by_id)
            self.assertEqual(runtime.ops.get(r_active.op_id).status, "running")
            self.assertEqual(runtime.ops.active_all_by_session(r1.session_id), [])

    # ------------------------------------------------------------------ P1 单轮预算
    def test_turn_budget_stops_on_tool_limit_and_time_limit_with_continuation_checkpoint(self) -> None:
        """P1：IM 单轮预算达到工具次数或时间上限后，先中断并回一句提示，保留 budget 断点供「继续」续跑。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            ch = FakeChannel(id="qq")
            cfg = Config(
                enabled=True,
                channels={"qq": ChannelConfig(name="qq", enabled=True, allow=["qq:U1"])},
                principals={"qq:U1": "owner"},
            )
            runtime = create_runtime(cfg, host, adapters={"qq": ch}, console=console, state_dir=tmp)

            # 1) 工具调用次数预算（同一 tool_call_id 不重复计数，超 2 次触发）
            r1 = runtime.handle_inbound(_qq_inbound("排查问题", message_id="m-tool-budget", peer="U1"))
            relay = EventRelay(runtime, turn_budget_sec=0.0, turn_max_tool_calls=2)
            self.assertEqual(relay.handle_event(r1.session_id, {"type": "tool_call", "tool_call_id": "c1"}), "")
            self.assertEqual(relay.handle_event(r1.session_id, {"type": "tool_start", "tool_call_id": "c1"}), "")
            self.assertEqual(relay.handle_event(r1.session_id, {"type": "tool_start", "tool_call_id": "c2"}), "")
            ended = relay.handle_event(r1.session_id, {"type": "tool_start", "tool_call_id": "c3"})
            self.assertEqual(ended, "budget")
            self.assertIn(r1.session_id, host.interrupted)
            self.assertEqual(runtime.ops.get(r1.op_id).status, "done")
            self.assertTrue(any("继续" in t for t in ch.sent_texts))
            cp = runtime.checkpoints.pending_for(r1.session_id)
            self.assertIsNotNone(cp)
            self.assertEqual(cp["reason"], "budget")

            # 用户回「继续」→ 自动注入「达到单轮预算」续跑提示词
            r_cont = runtime.handle_inbound(_qq_inbound("继续", message_id="m-tool-cont", peer="U1"))
            self.assertTrue(r_cont.ok)
            self.assertIn("达到单轮预算", host.submitted[-1]["text"])

            # 2) 时间预算触发
            async def _hang_stream(_sid: str, *, replay_recent: bool = False):
                await asyncio.sleep(1.0)
                yield {"type": "final", "content": "太晚了"}

            host.subscribe = _hang_stream  # type: ignore[attr-defined]
            relay_time = EventRelay(runtime, turn_budget_sec=0.05, turn_max_tool_calls=0, poll_slice=0.01)
            reason = asyncio.run(relay_time.consume(r_cont.session_id))
            self.assertEqual(reason, "budget")
            self.assertEqual(runtime.ops.get(r_cont.op_id).status, "done")

    # ------------------------------------------------------------------ P2 统一出口 & 空通道告警
    def test_send_notify_uses_delivery_queue_and_empty_channels_emit_warning(self) -> None:
        """P2：send_notify 统一走 DeliveryQueue；空通道启动时 panel 必须给出可见告警。"""
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            console = ConsoleStore(tmp)
            cfg = Config(enabled=True, channels={})
            adapters: dict = {}
            runtime = create_runtime(cfg, host, adapters=adapters, console=console, state_dir=tmp)
            service = SugarAssistantService(runtime)

            # 空通道告警可见
            empty_warns = panel.config_warnings(runtime.adapters)
            self.assertTrue(any("没有已启用的 IM 通道" in w for w in empty_warns))
            st = panel.status_payload(service, console)
            self.assertTrue(any("没有已启用的 IM 通道" in w for w in st["warnings"]))

            # 未注册通道时 send_notify 走 DeliveryQueue 正常返回 failed（不崩溃、不旁路成功）
            d_fail = runtime.send_notify(channel_name="qq", chat_id="U1", text="测试")
            self.assertEqual(d_fail.status, "failed")

            # 热注入适配器后，send_notify 经由同一个 DeliveryQueue 成功投递并记 delivery_path
            qq_ch = FakeChannel(id="qq")
            runtime.adapters["qq"] = qq_ch
            d_ok = runtime.send_notify(channel_name="qq", chat_id="U1", text="统一队列通知", session_id="s-notify")
            self.assertEqual(d_ok.status, "acked")
            self.assertEqual(qq_ch.sent_texts, ["统一队列通知"])
            notify_evs = [
                e for e in console.events(50)
                if e.get("kind") == "delivery" and e.get("message_kind") == "notify" and e.get("session_id") == "s-notify"
            ]
            self.assertEqual(len(notify_evs), 1)
            self.assertEqual(notify_evs[0].get("delivery_path"), "delivery_queue")

    # ------------------------------------------------------------------ P3 合并消息不泄露本机绝对路径
    def test_merge_items_does_not_leak_inbound_absolute_path_into_user_text(self) -> None:
        """P3：合并消息只记录文件名，不把 data\\inbound\\qq\\... 本机绝对路径拼进用户正文。"""
        att = Attachment(
            kind="image",
            path=r"D:\AI\AI Agent\MyAgent Developer\workspace\.config\plugins\sugar-assistant\data\inbound\qq\pic.jpg",
            name="pic.jpg",
            size=1024,
            downloaded=True,
        )
        m1 = Inbound(
            channel=ChannelId("qq", "default"),
            conversation=ConversationRef(chat_id="U1", kind="p2p"),
            sender=Principal("qq", "U1"),
            message_id="qq-1",
            text="",
            attachments=[att],
        )
        m2 = _qq_inbound("帮我看下这张图", message_id="qq-2", peer="U1")
        merged = SugarAssistantService._merge_items([m1, m2])
        self.assertIn("（附件：pic.jpg）", merged.text)
        self.assertNotIn(r"data\inbound\qq", merged.text)
        self.assertNotIn("D:\\AI", merged.text)
        self.assertEqual(len(merged.attachments), 1)


if __name__ == "__main__":
    unittest.main()
