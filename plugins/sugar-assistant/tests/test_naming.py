import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal  # noqa: E402
from sugar_assistant.runtime import TransportRuntime  # noqa: E402


def _inbound(kind, chat_id, name="", *, account="default", via="", sender_display=""):
    raw = {}
    if name:
        raw["chatName"] = name
    if via:
        raw["via"] = via
    return Inbound(
        channel=ChannelId("feishu", account),
        conversation=ConversationRef(chat_id=chat_id, kind=kind),
        sender=Principal("feishu", "ou_x", display=sender_display),
        message_id="m",
        text="hi",
        raw=raw,
    )


class _DualIdentityAdapter:
    def channel_display_name(self) -> str:
        return "飞书"

    def assistant_display_name(self, *, account: str = "") -> str:
        if account == "user":
            return "吴淑舸"
        return "小Sugar"

    def normalize_peer_name(self, name: str) -> str:
        return "吴淑舸" if name == "用户063000" else name


class NamingRuleTests(unittest.TestCase):
    def test_private_title_uses_contact_name(self):
        self.assertEqual(TransportRuntime._title_for(_inbound("p2p", "oc_abc", "王影")),
                         "飞书私聊-小Sugar→王影")

    def test_private_title_without_name_falls_back_to_id_tail(self):
        self.assertEqual(TransportRuntime._title_for(_inbound("p2p", "oc_123456789abcdef")),
                         "飞书私聊-小Sugar→abcdef")

    def test_group_title_uses_group_name(self):
        self.assertEqual(TransportRuntime._title_for(_inbound("group", "oc_123", "吴淑舸, 王影")),
                         "飞书群聊-小Sugar→吴淑舸, 王影")

    def test_group_title_without_name_falls_back_to_id_tail(self):
        self.assertEqual(TransportRuntime._title_for(_inbound("group", "oc_123")), "飞书群聊-小Sugar→oc123")

    def test_bot_identity_uses_bot_name_and_normalizes_placeholder_peer(self):
        adapter = _DualIdentityAdapter()
        self.assertEqual(
            TransportRuntime._title_for(_inbound("p2p", "oc_9ffa", "用户063000"), adapter=adapter),
            "飞书私聊-小Sugar→吴淑舸",
        )
        self.assertEqual(
            TransportRuntime._title_for(_inbound("group", "oc_ae80", "吴淑舸, 王影"), adapter=adapter),
            "飞书群聊-小Sugar→吴淑舸, 王影",
        )

    def test_user_identity_uses_account_name_for_private_and_group(self):
        adapter = _DualIdentityAdapter()
        self.assertEqual(
            TransportRuntime._title_for(
                _inbound("p2p", "7708810438795856910", "王影", account="user", via="web_api_ws"),
                assistant_name="小Sugar",
                adapter=adapter,
            ),
            "飞书私聊-吴淑舸→王影",
        )
        self.assertEqual(
            TransportRuntime._title_for(
                _inbound("group", "7709056623792098488", "研发项目组", account="user", via="web_api_ws"),
                assistant_name="小Sugar",
                adapter=adapter,
            ),
            "飞书群聊-吴淑舸→研发项目组",
        )

    def test_numeric_chat_id_detected_as_user_identity(self):
        adapter = _DualIdentityAdapter()
        self.assertEqual(
            TransportRuntime._title_for(_inbound("p2p", "7708810438795856910", "王影"), adapter=adapter),
            "飞书私聊-吴淑舸→王影",
        )

    def test_chatter_i18n_name_prefers_zh_cn(self):
        from sugar_assistant.apps.feishu.channels import web_api as w

        entry_en = w._str(1, "en_us") + w._str(2, "用户063000")
        entry_zh = w._str(1, "zh_cn") + w._str(2, "吴淑舸")
        raw = w._str(2, "用户063000") + w._msg(18, entry_en) + w._msg(18, entry_zh)
        ch = w.parse_pb(raw)
        self.assertEqual(w._chatter_i18n_name(ch, "zh_cn"), "吴淑舸")

    def test_download_target_preserves_original_filename_and_only_suffixes_on_conflict(self):
        import tempfile
        from sugar_assistant.apps.feishu.channels import web_api as w

        with tempfile.TemporaryDirectory() as tmp:
            p1 = w._pick_download_target(tmp, "会话消息记录还原.md")
            self.assertEqual(os.path.basename(p1), "会话消息记录还原.md")
            with open(p1, "w", encoding="utf-8") as fh:
                fh.write("v1")
            p2 = w._pick_download_target(tmp, "会话消息记录还原.md")
            self.assertEqual(os.path.basename(p2), "会话消息记录还原 (2).md")
            # 自动生成的消息ID图片名允许原名复用去重
            img = w._pick_download_target(tmp, "7715711727807007761.jpg", allow_reuse=True)
            self.assertEqual(os.path.basename(img), "7715711727807007761.jpg")

    def test_web_api_markdown_to_richtext_renders_styles_and_strips_raw_md(self):
        from sugar_assistant.apps.feishu.channels import web_api as w

        md = (
            "## 一、核心结论\n"
            "- **加粗重点** 与 *斜体说明*、~~旧结论~~、`index.html`\n"
            "- 外链：[飞书官网](https://open.feishu.cn) / 本地：[整机订单明细 (14).xlsx](D:\\AI\\AI Agent\\整机订单明细 (14).xlsx)\n"
            "> 引用说明\n"
            "```python\n"
            "x = 1\n"
            "```"
        )
        rt_bytes, plain = w.markdown_to_richtext(md, cid="t")
        self.assertNotIn("##", plain)
        self.assertNotIn("**", plain)
        self.assertNotIn("`", plain)
        self.assertNotIn("D:\\AI", plain)
        self.assertIn("一、核心结论", plain)
        self.assertIn("• 加粗重点 与 斜体说明、旧结论、index.html", plain)
        self.assertIn("整机订单明细 (14).xlsx", plain)
        self.assertIn("▎ 引用说明", plain)
        self.assertIn("x = 1", plain)

        rt = w.parse_pb(rt_bytes)
        els = w.parse_pb(w.pb_bytes(rt, 3)).get(1) or []
        tags = []
        bolds = []
        links = []
        for eb in els:
            el = w.parse_pb(w.pb_bytes(w.parse_pb(eb), 2))
            tag = w.pb_int(el, 1)
            tags.append(tag)
            prop = w.parse_pb(w.pb_bytes(el, 3))
            if tag == 6:
                links.append((w.pb_str(prop, 1), w.pb_str(prop, 2)))
            for sb in el.get(2) or []:
                sp = w.parse_pb(sb)
                if w.pb_str(sp, 1) == "fontWeight" and w.pb_str(sp, 2) == "bold":
                    bolds.append(w.pb_str(prop, 1))
        self.assertIn("一、核心结论", bolds)
        self.assertIn("加粗重点", bolds)
        self.assertIn(("https://open.feishu.cn", "飞书官网"), links)

    def test_opening_ack_sender_name_normalizes_placeholder_to_real_name(self):
        import tempfile
        from test_m1_v2_contracts import _make_runtime

        with tempfile.TemporaryDirectory() as tmp:
            rt, _host, channel = _make_runtime(tmp)
            channel.normalize_peer_name = lambda name: "吴淑舸" if "".join(str(name).split()) == "用户063000" else name
            msg = Inbound(
                channel=ChannelId(channel.id, "default"),
                conversation=ConversationRef(chat_id="oc_self", kind="p2p"),
                sender=Principal(channel.id, "u-owner", display="用户063000"),
                message_id="m_ack_1",
                text="这是啥",
                raw={"chatName": "用户063000", "peerName": "用户063000"},
            )
            res = rt.handle_inbound(msg)
            self.assertTrue(res.ok)
            self.assertEqual(rt._last_sender_name.get(res.session_id), "吴淑舸")
            self.assertEqual(msg.sender.display, "吴淑舸")
