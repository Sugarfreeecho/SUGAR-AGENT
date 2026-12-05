import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sugar_assistant import web_api  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="sugar-test-")
web_api.data_dir = lambda path="": os.path.join(_TMP, path) if path else _TMP  # noqa: E731

# 与 cv-cat/OpenFeiShuApis 的 ProtoBuilder 输出逐字节一致（cid/request_id 固定）
EXPECTED = (
    "100118052a530804122a72280a0a434944303030303030311201581a170a150a0a43494430303030303031"
    "120708011a030a01581a1337373039303536363233373932303938343838320a4349443030303030303138"
    "0148013206726964313233"
)


class WebApiPacketTests(unittest.TestCase):
    def test_text_packet_matches_reference(self):
        body = web_api.build_text_packet("X", "7709056623792098488", "rid123", cid="CID0000001")
        self.assertEqual(body.hex(), EXPECTED)

    def test_missing_mapping_fails_fast(self):
        result = web_api.send_text("oc_unknown", "hi", "无名", {"tenant": "x.feishu.cn"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("映射", result["detail"])

    def test_rate_limit(self):
        import time as _time
        web_api._SENT.clear()
        for _ in range(web_api.RATE_LIMIT):
            web_api._SENT.append(_time.time())
        result = web_api.send_text("oc_unknown", "hi", "", {"tenant": "x.feishu.cn"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("限流", result["detail"])
        web_api._SENT.clear()

    def test_sticker_packet(self):
        body = web_api.build_sticker_packet("img_v3_x", "7709", "rid123", cid="CID0000001")
        self.assertIn(b"img_v3_x", body)
        self.assertIn(bytes([0x08, 0x0A]), body)  # type=10 STICKER

    def test_post_packet(self):
        body = web_api.build_post_packet("hello", "7709", "rid123", cid="CID0000001")
        self.assertIn(b"hello", body)
        self.assertIn(bytes([0x08, 0x02]), body)  # type=2 POST

    def test_image_and_file_packets_and_numeric_id(self):
        self.assertEqual(web_api.numeric_chat_id("7672443693084724515"), "7672443693084724515")
        img_pkt = web_api.build_image_packet("img_v3_demo", "7672443693084724515", "rid1", cid="CID0000001")
        self.assertIn(b"img_v3_demo", img_pkt)
        self.assertIn(bytes([0x08, 0x05]), img_pkt)  # type=5 IMAGE
        file_pkt = web_api.build_file_packet("file_v3_demo", "report.pdf", "7672443693084724515", "rid2", cid="CID0000001", file_size=123)
        self.assertIn(b"file_v3_demo", file_pkt)
        self.assertIn(b"report.pdf", file_pkt)
        self.assertIn(bytes([0x08, 0x03]), file_pkt)  # type=3 FILE

    def test_format_card_as_text_and_ws_decode(self):
        import gzip
        from sugar_assistant.apps.feishu.channels import web_api_ws

        txt = web_api.format_card_as_text({
            "title": "需要确认",
            "body": "是否执行部署？",
            "options": [{"label": "同意", "value": "1"}, {"label": "拒绝", "value": "2"}],
        })
        self.assertIn("【需要确认】", txt)
        self.assertIn("1. 同意", txt)
        self.assertIn("2. 拒绝", txt)

        # 构造一条压缩 WS 推送帧（cmd=6 PushMessagesRequest）
        text_content = web_api._str(1, "你好频道3")
        msg_entity = (
            web_api._str(1, "7715000001")
            + web_api._int(2, 4)
            + web_api._str(3, "7658122156831853522")
            + web_api._int(4, 1796400000)
            + web_api._bytes(5, text_content)
            + web_api._str(10, "7708810438795856910")
            + web_api._int(46, 1)
        )
        pmr = web_api._msg(1, web_api._str(1, "7715000001") + web_api._msg(2, msg_entity))
        pkt = web_api._str(1, "sid-99") + web_api._int(2, 1) + web_api._int(3, 6) + web_api._msg(5, pmr)
        frame = web_api._str(6, "gzip") + web_api._bytes(8, gzip.compress(pkt))
        sid, cmd, body, _ = web_api_ws.parse_ws_frame(frame)
        self.assertEqual(sid, "sid-99")
        self.assertEqual(cmd, 6)
        msgs = web_api_ws.decode_push_messages(body)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "你好频道3")
        self.assertEqual(msgs[0]["chat_id"], "7708810438795856910")

    def test_cross_channel_outbound_echo_suppression(self):
        from sugar_assistant.apps.feishu.channels import official_worker

        web_api.record_outbound_echo("oc_9ffa", "[测试回显] 防止通道3发给通道1自回环", "7715999")
        self.assertTrue(web_api.is_outbound_echo("oc_9ffa", "[测试回显] 防止通道3发给通道1自回环"))
        self.assertTrue(official_worker._is_echo("oc_9ffa", "[测试回显] 防止通道3发给通道1自回环"))
        self.assertFalse(official_worker._is_echo("oc_9ffa", "真正的用户新消息"))
