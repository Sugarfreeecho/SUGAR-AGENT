"""引用消息发出人（quoted_sender）与发出时间（quoted_time）全链路测试（飞书 / 微信 / QQ）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from sugar_assistant.admission import Admission
from sugar_assistant.delivery import DeliveryQueue
from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal
from sugar_assistant.opstore import OpStore
from sugar_assistant.prompts import PromptRegistry
from sugar_assistant.quota import QuotaModel
from sugar_assistant.runtime import TransportRuntime, _format_quote_time, _looks_like_opaque_id
from sugar_assistant.sessionmap import SessionMap
from sugar_assistant.storage import JsonStore


class _FakeConsole:
    def __init__(self, persons: list[dict] | None = None) -> None:
        self._persons = persons or []

    def persons(self) -> list[dict]:
        return list(self._persons)


class _FakeAdapter:
    def __init__(self, mapping: dict[str, str] | None = None) -> None:
        self._mapping = mapping or {}

    def normalize_peer_name(self, name: str) -> str:
        return self._mapping.get(name, name)


def _make_runtime(
    tmp: str,
    *,
    principal_labels: dict[str, str] | None = None,
    owner_principals: set[str] | None = None,
    persons: list[dict] | None = None,
) -> TransportRuntime:
    host = object()
    return TransportRuntime(
        host=host,  # type: ignore[arg-type]
        admission=Admission(),
        sessions=SessionMap(JsonStore(f"{tmp}/sessions.json"), host),
        ops=OpStore(JsonStore(f"{tmp}/ops.json")),
        prompts=PromptRegistry(),
        quota=QuotaModel(),
        delivery=DeliveryQueue(JsonStore(f"{tmp}/queue.json")),
        console=_FakeConsole(persons),
        principal_labels=principal_labels,
        owner_principals=owner_principals,
    )


class TestQuotedMetadata(unittest.TestCase):
    def test_format_quote_time_variants(self) -> None:
        ts_sec = 1797170000
        expected = datetime.fromtimestamp(ts_sec).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(_format_quote_time(ts_sec), expected)
        self.assertEqual(_format_quote_time(ts_sec * 1000), expected)
        self.assertEqual(_format_quote_time(str(ts_sec * 1000)), expected)
        self.assertEqual(_format_quote_time("2026-12-13 21:30:05"), "2026-12-13 21:30:05")
        iso = datetime.fromtimestamp(ts_sec).astimezone().isoformat()
        self.assertEqual(_format_quote_time(iso), expected)
        self.assertEqual(_format_quote_time(""), "")
        self.assertEqual(_format_quote_time(0), "")

    def test_opaque_id_detection(self) -> None:
        self.assertTrue(_looks_like_opaque_id("wx_owner_demo_0001@im.wechat"))
        self.assertTrue(_looks_like_opaque_id("ou_0123456789abcdef"))
        self.assertTrue(_looks_like_opaque_id("AA11BB22CC33DD44EE55FF6677889900"))
        self.assertTrue(_looks_like_opaque_id("用户063000"))
        self.assertTrue(_looks_like_opaque_id("89abcdef", sender_id="ou_0123456789abcdef"))
        self.assertFalse(_looks_like_opaque_id("吴淑舸", sender_id="ou_0123456789abcdef"))
        self.assertFalse(_looks_like_opaque_id("助手"))

    def test_runtime_formats_feishu_wechat_qq_headers(self) -> None:
        ts_ms = 1797170113000
        expected_ts = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")

        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(
                tmp,
                principal_labels={
                    "wechat:wx_owner_demo_0001@im.wechat": "owner",
                },
                owner_principals={"qq:AA11BB22CC33DD44EE55FF6677889900"},
                persons=[
                    {"name": "吴淑舸", "ids": ["ou_feishu_owner_063000"]},
                ],
            )

            # 1) 飞书引用助手消息：去重正文前的「助手：」前缀
            in_feishu_bot = Inbound(
                channel=ChannelId("feishu", "default"),
                conversation=ConversationRef("oc_1", "p2p"),
                sender=Principal("feishu", "ou_feishu_owner_063000", display="吴淑舸"),
                message_id="om_new_1",
                text="完整重写一遍",
                reply_to="om_x100b7ede6ca6e8a4c3a1af460ce9d6c",
                quoted_text="助手：收到，这份也存下了。",
                quoted_sender="助手",
                quoted_time="2026-12-13 21:48:12",
            )
            out_fs = rt._format_inbound_text(in_feishu_bot, adapter=None)
            self.assertIn(
                "[引用消息 发出人=助手 时间=2026-12-13 21:48:12]\n"
                "收到，这份也存下了。",
                out_fs,
            )
            self.assertNotIn("message_id=", out_fs)

            # 2) 飞书引用用户消息（即使上游只给了截断尾号或占位名，也能反解真名）
            in_feishu_user = Inbound(
                channel=ChannelId("feishu", "default"),
                conversation=ConversationRef("oc_1", "p2p"),
                sender=Principal("feishu", "ou_feishu_owner_063000", display="吴淑舸"),
                message_id="om_new_2",
                text="对，就这条",
                reply_to="om_user_1",
                quoted_text="帮我同步下配置",
                quoted_sender="用户063000",
                quoted_time=str(ts_ms),
                raw={"quotedSenderId": "ou_feishu_owner_063000"},
            )
            out_fs_user = rt._format_inbound_text(
                in_feishu_user,
                adapter=_FakeAdapter({"用户063000": "吴淑舸"}),
            )
            self.assertIn(
                f"[引用消息 发出人=吴淑舸 时间={expected_ts}]\n帮我同步下配置",
                out_fs_user,
            )
            self.assertNotIn("message_id=", out_fs_user)

            # 3) 微信引用助手与引用机主消息
            in_wx_bot = Inbound(
                channel=ChannelId("wechat", "default"),
                conversation=ConversationRef("wx_owner_demo_0001@im.wechat", "p2p"),
                sender=Principal("wechat", "wx_owner_demo_0001@im.wechat"),
                message_id="7537882072766855304",
                text="完整重写一遍",
                reply_to="7537458363392028680",
                quoted_text="我先检查飞书 worker 进程的状态和最近的收发记录，再下结论。",
                quoted_sender="bot",
                quoted_time=str(ts_ms),
            )
            out_wx_bot = rt._format_inbound_text(in_wx_bot, adapter=None)
            self.assertIn(
                f"[引用消息 发出人=助手 时间={expected_ts}]\n"
                "我先检查飞书 worker 进程的状态和最近的收发记录，再下结论。",
                out_wx_bot,
            )
            self.assertNotIn("message_id=", out_wx_bot)

            in_wx_owner = Inbound(
                channel=ChannelId("wechat", "default"),
                conversation=ConversationRef("wx_owner_demo_0001@im.wechat", "p2p"),
                sender=Principal("wechat", "wx_owner_demo_0001@im.wechat"),
                message_id="7537882072766855305",
                text="看上面我问的",
                reply_to="7537458326683877768",
                quoted_text="分析下小sugar插件的飞书通道",
                quoted_sender="wx_owner_demo_0001@im.wechat",
                quoted_time=str(ts_ms),
                raw={"quotedSenderId": "wx_owner_demo_0001@im.wechat"},
            )
            out_wx_owner = rt._format_inbound_text(in_wx_owner, adapter=None)
            self.assertIn(
                f"[引用消息 发出人=机主 时间={expected_ts}]\n"
                "分析下小sugar插件的飞书通道",
                out_wx_owner,
            )
            self.assertNotIn("message_id=", out_wx_owner)

            # 4) QQ 引用助手与引用机主消息
            in_qq_bot = Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("AA11BB22CC33DD44EE55FF6677889900", "p2p"),
                sender=Principal("qq", "AA11BB22CC33DD44EE55FF6677889900"),
                message_id="ROBOT1.0_new",
                text="引用的消息是否能看到",
                reply_to="REFIDX_abc123",
                quoted_text="this method requires idempotency_key",
                quoted_sender="bot",
                quoted_time=str(ts_ms),
            )
            out_qq_bot = rt._format_inbound_text(in_qq_bot, adapter=None)
            self.assertIn(
                f"[引用消息 发出人=助手 时间={expected_ts}]\n"
                "this method requires idempotency_key",
                out_qq_bot,
            )
            self.assertNotIn("message_id=", out_qq_bot)

            in_qq_owner = Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("AA11BB22CC33DD44EE55FF6677889900", "p2p"),
                sender=Principal("qq", "AA11BB22CC33DD44EE55FF6677889900"),
                message_id="ROBOT1.0_new2",
                text="继续刚才那条",
                reply_to="REFIDX_owner1",
                quoted_text="帮我查下日志",
                quoted_sender="AA11BB22CC33DD44EE55FF6677889900",
                quoted_time=str(ts_ms),
                raw={"quotedSenderId": "AA11BB22CC33DD44EE55FF6677889900"},
            )
            out_qq_owner = rt._format_inbound_text(in_qq_owner, adapter=None)
            self.assertIn(
                f"[引用消息 发出人=机主 时间={expected_ts}]\n帮我查下日志",
                out_qq_owner,
            )
            self.assertNotIn("message_id=", out_qq_owner)

            # 5) 无 quoted_sender / quoted_time 时仅渲染 [引用消息]（不再暴露 message_id）
            in_legacy = Inbound(
                channel=ChannelId("feishu", "default"),
                conversation=ConversationRef("oc_1", "p2p"),
                sender=Principal("feishu", "u1", display="张三"),
                message_id="om_legacy",
                text="ok",
                reply_to="om_old_99",
                quoted_text="旧消息",
            )
            out_legacy = rt._format_inbound_text(in_legacy, adapter=None)
            self.assertIn("[引用消息]\n旧消息", out_legacy)
            self.assertNotIn("message_id=", out_legacy)

    def test_feishu_openapi_quoted_detail(self) -> None:
        from sugar_assistant.apps.feishu import openapi

        ts_ms = 1797170113000
        expected_ts = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")

        app_item = {
            "msg_type": "text",
            "create_time": str(ts_ms),
            "sender": {"id": "cli_bot", "sender_type": "app"},
            "body": {"content": json.dumps({"text": "收到，这份也存下了。"})},
        }
        with patch.object(openapi, "get_message_items", return_value=[app_item]):
            detail = openapi.get_quoted_message_detail("om_bot_1")
            self.assertEqual(detail["body"], "收到，这份也存下了。")
            self.assertEqual(detail["text"], "助手：收到，这份也存下了。")
            self.assertEqual(detail["sender"], "助手")
            self.assertEqual(detail["sender_type"], "app")
            self.assertEqual(detail["create_time"], expected_ts)
            self.assertEqual(detail["create_time_ms"], ts_ms)
            self.assertEqual(openapi.format_quoted_message("om_bot_1"), "助手：收到，这份也存下了。")

        user_item = {
            "msg_type": "text",
            "create_time": str(ts_ms),
            "sender": {"id": "ou_abc123456789", "sender_type": "user"},
            "body": {"content": json.dumps({"text": "请帮我看一下"})},
        }
        with (
            patch.object(openapi, "get_message_items", return_value=[user_item]),
            patch.object(openapi, "get_user_profile", return_value={"name": "吴淑舸"}),
        ):
            detail2 = openapi.get_quoted_message_detail("om_user_1")
            self.assertEqual(detail2["body"], "请帮我看一下")
            self.assertEqual(detail2["sender"], "吴淑舸")
            self.assertEqual(detail2["sender_id"], "ou_abc123456789")
            self.assertEqual(detail2["create_time"], expected_ts)

    def test_sidecar_and_service_preserve_quoted_metadata(self) -> None:
        from sugar_assistant.channels.sidecar import SidecarChannel, SidecarSpec
        from sugar_assistant.service import SugarAssistantService, _deserialize_inbound, _serialize_inbound

        ch = SidecarChannel(SidecarSpec(name="qq", command=["true"]))
        inb = ch._to_inbound(
            {
                "type": "inbound",
                "chatId": "peer_1",
                "peerId": "peer_1",
                "senderName": "",
                "messageId": "m_1",
                "text": "看看这条",
                "replyTo": "REFIDX_1",
                "quotedText": "this method requires idempotency_key",
                "quotedSender": "bot",
                "quotedSenderId": "",
                "quotedTime": "1797170113000",
            }
        )
        self.assertIsNotNone(inb)
        assert inb is not None
        self.assertEqual(inb.quoted_sender, "bot")
        self.assertEqual(inb.quoted_time, "1797170113000")
        self.assertEqual(inb.raw["quotedSender"], "bot")
        self.assertEqual(inb.raw["quotedTime"], "1797170113000")

        # 序列化 / 反序列化保留 quoted_sender 与 quoted_time
        roundtrip = _deserialize_inbound(_serialize_inbound(inb))
        self.assertEqual(roundtrip.quoted_sender, "bot")
        self.assertEqual(roundtrip.quoted_time, "1797170113000")

        # 合并消息保留第一条含引用的元数据
        inb2 = Inbound(
            channel=ChannelId("qq", "default"),
            conversation=ConversationRef("peer_1", "p2p"),
            sender=Principal("qq", "peer_1"),
            message_id="m_2",
            text="补充一句",
        )
        merged = SugarAssistantService._merge_items([inb, inb2])
        self.assertEqual(merged.quoted_sender, "bot")
        self.assertEqual(merged.quoted_time, "1797170113000")
        self.assertEqual(merged.reply_to, "REFIDX_1")


if __name__ == "__main__":
    unittest.main()
