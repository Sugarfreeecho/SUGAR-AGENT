import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sugar_assistant.channels.feishu_worker import card_payload_10  # noqa: E402


class CardPayloadTests(unittest.TestCase):
    def test_header_and_actions(self):
        payload = card_payload_10({"title": "确认", "body": "要执行吗",
                                   "options": [{"label": "是", "value": "q1:1"},
                                               {"label": "否", "value": "q1:2"}]})
        self.assertEqual(payload["header"]["title"]["content"], "确认")
        tags = [element["tag"] for element in payload["elements"]]
        self.assertIn("markdown", tags)
        self.assertIn("action", tags)
        actions = next(e for e in payload["elements"] if e["tag"] == "action")["actions"]
        self.assertEqual([a["value"]["choice"] for a in actions], ["q1:1", "q1:2"])
        # 提问卡未选前所有选项保持中性 default，不预设蓝框误导已选
        self.assertEqual([a["type"] for a in actions], ["default", "default"])

    def test_approval_card_colors(self):
        payload = card_payload_10({"title": "需要你确认一个操作", "body": "执行命令",
                                   "options": [{"label": "同意", "value": "1"},
                                               {"label": "拒绝", "value": "2"},
                                               {"label": "始终允许（本会话）", "value": "3"}]})
        actions = next(e for e in payload["elements"] if e["tag"] == "action")["actions"]
        self.assertEqual([a["type"] for a in actions], ["primary", "danger", "default"])

    def test_selected_and_locked_card(self):
        card = {"title": "自检 1", "sections": [
            {"body": "Q1", "options": [{"label": "1. 选项一", "value": "q1:1"}, {"label": "2. 选项二", "value": "q1:2"}]},
            {"body": "Q2", "options": [{"label": "1. 甲", "value": "q2:1"}, {"label": "2. 乙", "value": "q2:2"}]},
        ]}
        partial = card_payload_10(card, selected={0: "q1:2"}, locked=False)
        action_blocks = [e["actions"] for e in partial["elements"] if e["tag"] == "action"]
        self.assertEqual([a["type"] for a in action_blocks[0]], ["default", "primary"])
        self.assertTrue(action_blocks[0][1]["text"]["content"].startswith("✓ "))
        self.assertEqual([a["type"] for a in action_blocks[1]], ["default", "default"])

        final = card_payload_10(card, selected={0: "q1:2", 1: "q2:1"}, locked=True)
        self.assertEqual([e for e in final["elements"] if e["tag"] == "action"], [])
        self.assertEqual(final["header"]["template"], "green")
        self.assertIn("已提交", final["header"]["title"]["content"])
        mds = "\n".join(e["content"] for e in final["elements"] if e["tag"] == "markdown")
        self.assertIn("2. 选项二", mds)
        self.assertIn("1. 甲", mds)

    def test_sections_shape(self):
        payload = card_payload_10({"title": "t", "sections": [
            {"body": "a", "options": []}, {"body": "b", "options": [{"label": "x", "value": "y"}]}]})
        markdowns = [e for e in payload["elements"] if e["tag"] == "markdown"]
        self.assertEqual(len(markdowns), 2)
        self.assertEqual(len([e for e in payload["elements"] if e["tag"] == "action"]), 1)
