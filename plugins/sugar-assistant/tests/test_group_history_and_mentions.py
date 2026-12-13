"""群聊历史（QQ / 微信本地持久化缓存 + 增量去重）与群聊 @别人 保留/补全（飞书 / QQ / 微信 / Core）测试。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from sugar_assistant.admission import Admission
from sugar_assistant.apps.feishu import openapi as feishu_openapi
from sugar_assistant.apps.feishu.app import FeishuApp
from sugar_assistant.apps.qq.app import QQApp
from sugar_assistant.apps.wechat.app import WeChatApp
from sugar_assistant.channels.feishu import parse_event
from sugar_assistant.delivery import DeliveryQueue
from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal, SendOutcome, SendResult
from sugar_assistant.opstore import OpStore
from sugar_assistant.prompts import PromptRegistry
from sugar_assistant.quota import QuotaModel
from sugar_assistant.runtime import TransportRuntime
from sugar_assistant.sessionmap import SessionMap
from sugar_assistant.storage import JsonStore


class _FakeConsole:
    def __init__(self, persons: list[dict] | None = None) -> None:
        self._persons = persons or []

    def persons(self) -> list[dict]:
        return list(self._persons)


class _FakeHost:
    def __init__(self) -> None:
        self.submitted: list[dict] = []
        self._seq = 0

    def create_session(self, title: str = "", *, system_prompt: str = "", **kwargs) -> str:
        self._seq += 1
        return f"sess-{self._seq}"

    def submit(self, session_id: str, text: str, *, op_id: str = "", actor=None) -> str:
        self.submitted.append({"session_id": session_id, "text": text, "op_id": op_id})
        return f"run-{len(self.submitted)}"

    def update_system_prompt(self, session_id: str, prompt: str) -> bool:
        return True

    def ensure_shared(self, session_id: str) -> bool:
        return True


class _FakeOfficial:
    def __init__(self, members: list[dict] | None = None) -> None:
        self._members = members or []

    def request(self, payload: dict, *, timeout: float = 10.0) -> dict:
        if payload.get("method") == "chat_members":
            return {"ok": True, "data": {"members": list(self._members)}}
        return {"ok": False}

    def send(self, delivery) -> SendResult:
        return SendResult(SendOutcome.ACKED)


def _feishu_group_payload(text: str, mentions: list[dict], *, msg_type: str = "text", content_obj: dict | None = None) -> dict:
    body = content_obj if content_obj is not None else {"text": text}
    return {
        "event": {
            "sender": {"sender_id": {"open_id": "ou_sender", "union_id": "on_sender"}, "sender_type": "user"},
            "message": {
                "message_id": "om_grp_1",
                "chat_id": "oc_grp_1",
                "chat_type": "group",
                "message_type": msg_type,
                "content": json.dumps(body, ensure_ascii=False),
                "mentions": mentions,
            },
        }
    }


class TestGroupMentionsPreservation(unittest.TestCase):
    def test_feishu_parse_event_strips_only_leading_bot_and_preserves_others(self) -> None:
        # 1) 开头 @本机器人 + 句中 @别人：只剥离开头 @本机器人，@别人 完整还原保留
        payload = _feishu_group_payload(
            "@_user_1 帮我问下 @_user_2 明天开会吗",
            [
                {"key": "@_user_1", "name": "小Sugar", "id": {"open_id": "ou_bot"}},
                {"key": "@_user_2", "name": "王影", "id": {"open_id": "ou_wangying"}},
            ],
        )
        inb = parse_event(payload, bot_open_id="ou_bot", bot_name="小Sugar")
        self.assertEqual(inb.text, "帮我问下 @王影 明天开会吗")
        self.assertTrue(inb.raw["botMentioned"])
        self.assertEqual(len(inb.mentions), 2)
        self.assertTrue(inb.mentions[0]["is_bot"])
        self.assertFalse(inb.mentions[1]["is_bot"])
        self.assertEqual(inb.mentions[1]["open_id"], "ou_wangying")

        # 2) 开头先 @别人 再 @本机器人：两个 @ 都保留，绝不误扣 @别人
        payload2 = _feishu_group_payload(
            "@_user_1 @_user_2 你们俩对齐一下",
            [
                {"key": "@_user_1", "name": "王影", "id": {"open_id": "ou_wangying"}},
                {"key": "@_user_2", "name": "小Sugar", "id": {"open_id": "ou_bot"}},
            ],
        )
        inb2 = parse_event(payload2, bot_open_id="ou_bot", bot_name="小Sugar")
        self.assertEqual(inb2.text, "@王影 @小Sugar 你们俩对齐一下")
        self.assertTrue(inb2.raw["botMentioned"])

        # 3) 只 @别人 没有 @本机器人：保留 @别人，且 botMentioned 为 False（不误抢答）
        payload3 = _feishu_group_payload(
            "@_user_1 麻烦发下周报",
            [{"key": "@_user_1", "name": "王影", "id": {"open_id": "ou_wangying"}}],
        )
        inb3 = parse_event(payload3, bot_open_id="ou_bot", bot_name="小Sugar")
        self.assertEqual(inb3.text, "@王影 麻烦发下周报")
        self.assertFalse(inb3.raw["botMentioned"])

        # 4) @所有人 + @本机器人：保留 @所有人 与 is_mention_all=True
        payload4 = _feishu_group_payload(
            "@_all 明天放假 @_user_1 记一下",
            [
                {"key": "@_all", "name": "所有人", "id": {}},
                {"key": "@_user_1", "name": "小Sugar", "id": {"open_id": "ou_bot"}},
            ],
        )
        inb4 = parse_event(payload4, bot_open_id="ou_bot", bot_name="小Sugar")
        self.assertEqual(inb4.text, "@所有人 明天放假 @小Sugar 记一下")
        self.assertTrue(inb4.is_mention_all)
        self.assertTrue(inb4.raw["botMentioned"])

        # 5) post 富文本中的 tag=at 保留 @ 前缀
        post_payload = _feishu_group_payload(
            "",
            [],
            msg_type="post",
            content_obj={
                "zh_cn": {
                    "title": "",
                    "content": [
                        [
                            {"tag": "text", "text": "请 "},
                            {"tag": "at", "user_id": "ou_wangying", "user_name": "王影"},
                            {"tag": "text", "text": " 核对"},
                        ]
                    ],
                }
            },
        )
        inb5 = parse_event(post_payload, bot_open_id="ou_bot", bot_name="小Sugar")
        self.assertEqual(inb5.text, "请 @王影 核对")

    def test_feishu_resolve_mentions_uses_structured_open_id_and_bot_label(self) -> None:
        # 即使群成员接口返回空，也能直接利用事件自带的 mentions 精确补全 ID 与（助手）标注
        app = FeishuApp(official=_FakeOfficial(members=[]))
        mentions = [
            {"key": "@_user_1", "name": "王影", "open_id": "ou_wangying", "is_bot": False},
            {"key": "@_user_2", "name": "小Sugar", "open_id": "ou_bot", "is_bot": True},
        ]
        out = app.resolve_mentions("oc_grp_1", "@王影 @小Sugar 一起看一下", mentions)
        self.assertEqual(out, "@王影（ID:ou_wangying） @小Sugar（助手） 一起看一下")

    def test_feishu_openapi_extract_message_text_restores_mentions(self) -> None:
        item = {
            "msg_type": "text",
            "body": {"content": json.dumps({"text": "@_user_1 麻烦 @_user_2 看下 @_all"})},
            "mentions": [
                {"key": "@_user_1", "name": "小Sugar", "id": "ou_bot"},
                {"key": "@_user_2", "name": "王影", "id": "ou_wangying"},
                {"key": "@_all", "name": "所有人", "id": ""},
            ],
        }
        self.assertEqual(feishu_openapi.extract_message_text(item), "@小Sugar 麻烦 @王影 看下 @所有人")

    def test_qq_resolve_mentions_preserves_inline_and_gateway_stripped_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qq = QQApp(data_dir=tmp)
            host = _FakeHost()
            rt = TransportRuntime(
                host=host,  # type: ignore[arg-type]
                admission=Admission(),
                sessions=SessionMap(JsonStore(f"{tmp}/sessions.json"), host),
                ops=OpStore(JsonStore(f"{tmp}/ops.json")),
                prompts=PromptRegistry(),
                quota=QuotaModel(),
                delivery=DeliveryQueue(JsonStore(f"{tmp}/queue.json")),
                adapters={"qq": qq},
                console=_FakeConsole([{"name": "王影", "ids": ["qq:OPENID_WANGYING_00112233445566"]}]),
                principal_labels={"qq:AA11BB22CC33DD44EE55FF6677889900": "owner"},
            )

            # 情况 A：正文保留了 @openid，应解析为真名并附 ID
            inb1 = Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("GRP_1", "group"),
                sender=Principal("qq", "AA11BB22CC33DD44EE55FF6677889900"),
                message_id="m_qq_1",
                text="请 @OPENID_WANGYING_00112233445566 查收",
                mentions=[
                    {"id": "1000000001", "open_id": "1000000001", "name": "", "is_bot": True, "is_self": True},
                    {"id": "OPENID_WANGYING_00112233445566", "open_id": "OPENID_WANGYING_00112233445566", "name": "", "is_bot": False, "is_self": False},
                ],
            )
            out1 = rt._format_inbound_text(inb1, qq)
            self.assertIn("@王影（ID:OPENID_WANGYING_00112233445566）", out1)

            # 情况 B：QQ 网关把正文里的 @ 剥掉了，但 mentions 数组里有被 @ 人 -> 自动补注 [同时@了：...]
            inb2 = Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("GRP_1", "group"),
                sender=Principal("qq", "OPENID_OTHER_998877665544332211"),
                message_id="m_qq_2",
                text="明天几点开会？",
                mentions=[
                    {"id": "AA11BB22CC33DD44EE55FF6677889900", "open_id": "AA11BB22CC33DD44EE55FF6677889900", "name": "", "is_bot": False, "is_self": False},
                ],
            )
            out2 = rt._format_inbound_text(inb2, qq)
            self.assertIn("[同时@了：@机主（ID:AA11BB22CC33DD44EE55FF6677889900）]", out2)
            self.assertIn("明天几点开会？", out2)


class TestQQAndWeChatGroupHistory(unittest.TestCase):
    def _write_history(self, path: str, payload: dict) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def test_qq_group_history_loads_dedups_resolves_names_and_increments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_path = os.path.join(tmp, "qq-group-history.json")
            self._write_history(hist_path, {
                "GRP_QQ_1": [
                    {"id": "q1", "ts": 1000, "sender": "AA11BB22CC33DD44EE55FF6677889900", "senderId": "AA11BB22CC33DD44EE55FF6677889900", "text": "大家今天晚点开会", "is_self": False},
                    {"id": "q2", "ts": 2000, "sender": "李四", "senderId": "OPENID_LISI_11223344556677889900", "text": "收到，我准备一下PPT", "is_self": False},
                    {"id": "q3", "ts": 3000, "sender": "AA11BB22CC33DD44EE55FF6677889900", "senderId": "AA11BB22CC33DD44EE55FF6677889900", "text": "帮我总结一下刚才聊的", "is_self": False},
                ]
            })
            qq = QQApp(data_dir=tmp)
            host = _FakeHost()
            rt = TransportRuntime(
                host=host,  # type: ignore[arg-type]
                admission=Admission(),
                sessions=SessionMap(JsonStore(f"{tmp}/sessions.json"), host),
                ops=OpStore(JsonStore(f"{tmp}/ops.json")),
                prompts=PromptRegistry(),
                quota=QuotaModel(),
                delivery=DeliveryQueue(JsonStore(f"{tmp}/queue.json")),
                adapters={"qq": qq},
                principal_labels={"qq:AA11BB22CC33DD44EE55FF6677889900": "owner"},
            )

            # 首轮触发：注入 q1/q2（不透明 openid 映射为「机主」），排除当轮触发消息 q3
            res1 = rt.handle_inbound(Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("GRP_QQ_1", "group"),
                sender=Principal("qq", "AA11BB22CC33DD44EE55FF6677889900"),
                message_id="q3",
                text="帮我总结一下刚才聊的",
                raw={"botMentioned": True},
            ))
            self.assertTrue(res1.ok)
            submitted1 = host.submitted[-1]["text"]
            self.assertIn("[群历史消息，供参考（按时间正序）]", submitted1)
            self.assertIn("机主: 大家今天晚点开会", submitted1)
            self.assertIn("李四: 收到，我准备一下PPT", submitted1)
            self.assertNotIn("帮我总结一下刚才聊的", submitted1.split("[当前消息]")[0])

            # 期间助手回了一条 + 群友新发一条未 @ 的消息 q4 -> 第二轮仅增量注入 q4
            self._write_history(hist_path, {
                "GRP_QQ_1": [
                    {"id": "q1", "ts": 1000, "sender": "AA11BB22CC33DD44EE55FF6677889900", "senderId": "AA11BB22CC33DD44EE55FF6677889900", "text": "大家今天晚点开会", "is_self": False},
                    {"id": "q2", "ts": 2000, "sender": "李四", "senderId": "OPENID_LISI_11223344556677889900", "text": "收到，我准备一下PPT", "is_self": False},
                    {"id": "q3", "ts": 3000, "sender": "AA11BB22CC33DD44EE55FF6677889900", "senderId": "AA11BB22CC33DD44EE55FF6677889900", "text": "帮我总结一下刚才聊的", "is_self": False},
                    {"id": "q-bot-1", "ts": 3500, "sender": "助手", "senderId": "bot", "text": "好的，会议改晚点，李四准备PPT", "is_self": True},
                    {"id": "q4", "ts": 4000, "sender": "王五", "senderId": "OPENID_WANGWU_112233445566778899", "text": "我也把数据表带过去", "is_self": False},
                    {"id": "q5", "ts": 5000, "sender": "AA11BB22CC33DD44EE55FF6677889900", "senderId": "AA11BB22CC33DD44EE55FF6677889900", "text": "再更新一下清单", "is_self": False},
                ]
            })
            res2 = rt.handle_inbound(Inbound(
                channel=ChannelId("qq", "default"),
                conversation=ConversationRef("GRP_QQ_1", "group"),
                sender=Principal("qq", "AA11BB22CC33DD44EE55FF6677889900"),
                message_id="q5",
                text="再更新一下清单",
                raw={"botMentioned": True},
            ))
            self.assertTrue(res2.ok)
            submitted2 = host.submitted[-1]["text"]
            self.assertIn("[上次对话以来的群新消息，供参考（按时间正序）]", submitted2)
            self.assertIn("王五: 我也把数据表带过去", submitted2)
            self.assertNotIn("大家今天晚点开会", submitted2)
            self.assertNotIn("好的，会议改晚点", submitted2)

    def test_wechat_group_history_loads_and_truncates_long_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_path = os.path.join(tmp, "wechat-group-history.json")
            long_msg = "微信群长文" * 120
            self._write_history(hist_path, {
                "wx_grp_1@chatroom": [
                    {"id": "w1", "ts": 1000, "sender": "wx_owner_demo_0001@im.wechat", "senderId": "wx_owner_demo_0001@im.wechat", "text": long_msg, "is_self": False},
                    {"id": "w2", "ts": 2000, "sender": "wx_owner_demo_0001@im.wechat", "senderId": "wx_owner_demo_0001@im.wechat", "text": "看下上面我发的", "is_self": False},
                ]
            })
            wx = WeChatApp(data_dir=tmp)
            host = _FakeHost()
            rt = TransportRuntime(
                host=host,  # type: ignore[arg-type]
                admission=Admission(),
                sessions=SessionMap(JsonStore(f"{tmp}/sessions.json"), host),
                ops=OpStore(JsonStore(f"{tmp}/ops.json")),
                prompts=PromptRegistry(),
                quota=QuotaModel(),
                delivery=DeliveryQueue(JsonStore(f"{tmp}/queue.json")),
                adapters={"wechat": wx},
                principal_labels={"wechat:wx_owner_demo_0001@im.wechat": "owner"},
            )
            res = rt.handle_inbound(Inbound(
                channel=ChannelId("wechat", "default"),
                conversation=ConversationRef("wx_grp_1@chatroom", "group"),
                sender=Principal("wechat", "wx_owner_demo_0001@im.wechat"),
                message_id="w2",
                text="看下上面我发的",
                raw={"botMentioned": True},
            ))
            self.assertTrue(res.ok)
            submitted = host.submitted[-1]["text"]
            self.assertIn("[群历史消息，供参考（按时间正序）]", submitted)
            self.assertIn("机主: ", submitted)
            self.assertIn("已省略", submitted)
            self.assertIn("history_overflow", submitted)


if __name__ == "__main__":
    unittest.main()
