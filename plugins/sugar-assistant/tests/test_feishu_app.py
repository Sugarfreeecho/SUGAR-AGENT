"""M2 飞书应用（FeishuApp）与四通道收口测试（含 browser-use 职责反转）。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
import unittest

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from sugar_assistant import panel  # noqa: E402
from sugar_assistant.apps.feishu import FeishuApp  # noqa: E402
from sugar_assistant.apps.feishu.channels import official_worker, web_dom  # noqa: E402
from sugar_assistant.apps.feishu.channels.web_dom import FeishuWebDomChannel  # noqa: E402
from sugar_assistant.models import ChannelId, ConversationRef, Delivery, SendOutcome, SendResult  # noqa: E402


class _FakeOfficial:
    def __init__(self, result: SendResult, members: list[dict] | None = None) -> None:
        self.result = result
        self.members = members or []
        self.sent: list[Delivery] = []
        self.display_name = "小Sugar"

    def send(self, delivery: Delivery) -> SendResult:
        self.sent.append(delivery)
        return self.result

    def react(self, chat_id: str, message_id: str, phase: str) -> bool:
        return True

    def request(self, payload: dict, *, timeout: float = 10.0) -> dict:
        if payload.get("method") == "chat_members":
            return {"ok": True, "data": {"members": self.members}}
        return {"ok": False}

    def health(self) -> dict:
        return {"alive": True, "sent": len(self.sent)}


class _FakeWebApi:
    def __init__(self, response: dict) -> None:
        self.response = response
        self.calls: list[tuple] = []

    def send_text(self, chat_id, text, name="", config=None):
        self.calls.append((chat_id, text, name))
        return self.response

    def status(self) -> dict:
        return {"ready": self.response.get("status") == "sent", "cookies": 1, "chats": 1}


class _FakeDom:
    def __init__(self, result: SendResult) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def send_text(self, chat_id, chat_name, text) -> SendResult:
        self.calls.append((chat_id, chat_name, text))
        return self.result

    def send_media(self, chat_id, chat_name, path, kind="file") -> SendResult:
        self.calls.append((chat_id, chat_name, path, kind))
        return self.result

    def health(self) -> dict:
        return {"enabled": True, "available": True, "backend": "browser-use", "reason": ""}


def _delivery(chat_id="oc_ext", text="你好", chat_name="王影") -> Delivery:
    return Delivery(
        id="d-feishu",
        channel=ChannelId("feishu"),
        conversation=ConversationRef(chat_id=chat_id, kind="p2p"),
        text=text,
        meta={"chat_name": chat_name},
    )


class FeishuAppTests(unittest.TestCase):
    def test_single_fallback_chain_official_to_webapi_skips_dom(self) -> None:
        official = _FakeOfficial(SendResult(SendOutcome.FAILED, "[230038] cross tenant", code="230038"))
        web_api = _FakeWebApi({"status": "sent", "detail": "webapi: http 200"})
        dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom", via="web_dom"))
        app = FeishuApp(
            official=official,
            web_api_module=web_api,
            web_dom=dom,
            web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            readback_text_fn=lambda cid, txt, t: True,
        )
        res = app.send(_delivery())
        self.assertEqual(res.outcome, SendOutcome.READBACK)
        self.assertEqual(res.via, "web_api")
        self.assertEqual(len(web_api.calls), 1)
        self.assertEqual(len(dom.calls), 0)

    def test_single_fallback_chain_webapi_fails_falls_to_dom(self) -> None:
        official = _FakeOfficial(SendResult(SendOutcome.FAILED, "[230038] cross tenant", code="230038"))
        web_api = _FakeWebApi({"status": "failed", "detail": "no cookies"})
        dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom ok", via="web_dom"))
        app = FeishuApp(
            official=official,
            web_api_module=web_api,
            web_dom=dom,
            web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
        )
        res = app.send(_delivery())
        self.assertEqual(res.outcome, SendOutcome.READBACK)
        self.assertEqual(res.via, "web_dom")
        self.assertEqual(len(dom.calls), 1)

    def test_non_cross_tenant_error_never_falls_back(self) -> None:
        official = _FakeOfficial(SendResult(SendOutcome.FAILED, "[230001] bad param", code="230001"))
        web_api = _FakeWebApi({"status": "sent"})
        dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom ok", via="web_dom"))
        app = FeishuApp(
            official=official,
            web_api_module=web_api,
            web_dom=dom,
            web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
        )
        res = app.send(_delivery())
        self.assertEqual(res.outcome, SendOutcome.FAILED)
        self.assertEqual(len(web_api.calls), 0)
        self.assertEqual(len(dom.calls), 0)

    def test_resolve_mentions_single_duplicate_and_unmatched(self) -> None:
        members = [
            {"id": "ou_1", "name": "张三"},
            {"id": "ou_2", "name": "李四"},
            {"id": "ou_3", "name": "李四"},
        ]
        app = FeishuApp(official=_FakeOfficial(SendResult(SendOutcome.ACKED), members=members))
        out = app.resolve_mentions("oc_g1", "请 @张三 和 @李四 以及 @王五 看一下")
        self.assertIn("@张三（ID:ou_1）", out)
        self.assertIn("群内同名共 2 人", out)
        self.assertIn("@王五（本群未匹配）", out)

    def test_sanitize_outbound_strips_zero_width(self) -> None:
        app = FeishuApp(official=_FakeOfficial(SendResult(SendOutcome.ACKED)))
        self.assertEqual(app.sanitize_outbound("hello\u200b\u2060world\r\nok"), "helloworld\nok")

    def test_chat_owner_routes_outbound_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SUGAR_DATA_DIR")
            os.environ["SUGAR_DATA_DIR"] = tmp
            try:
                official_worker.claim_chat("oc_bot_chat", "bot", force=True)
                official_worker.claim_chat("oc_user_chat", "user", force=True)
                self.assertEqual(official_worker.effective_identity_for("oc_bot_chat"), "bot")
                self.assertEqual(official_worker.effective_identity_for("oc_user_chat"), "user")
            finally:
                os.environ.pop("SUGAR_DATA_DIR", None)
                if old is not None:
                    os.environ["SUGAR_DATA_DIR"] = old


class FeishuWebDomTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_dom_verifies_placeholder_and_readback(self) -> None:
        web_dom._RECENT.clear()
        calls = []

        async def fake_bus_call(caller, service, method, params):
            calls.append((caller, service, method, params))
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox {params.get('text')}"}
            if method == "snapshot":
                return {"ok": True, "text": "发送给 王影"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "om_verified_1",
        )
        res = await dom.send_text_async("oc_ext", "王影", "测试文本")
        self.assertEqual(res.outcome, SendOutcome.READBACK)
        self.assertEqual(res.message_id, "om_verified_1")
        # 验证所有调用均走通用原语，不含旧 open_chat/send_text
        methods = [c[2] for c in calls]
        self.assertNotIn("open_chat", methods)
        self.assertIn("type", methods)

    async def test_web_dom_missing_readback_returns_unknown_and_never_retries(self) -> None:
        web_dom._RECENT.clear()

        async def fake_bus_call(caller, service, method, params):
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox {params.get('text')}"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "",
        )
        res = await dom.send_text_async("oc_ext", "王影", "未回查文本")
        self.assertEqual(res.outcome, SendOutcome.UNKNOWN)

    async def test_web_dom_aborts_on_placeholder_mismatch(self) -> None:
        web_dom._RECENT.clear()
        methods = []

        async def fake_bus_call(caller, service, method, params):
            methods.append(method)
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                if "发送给" in str(params.get("text") or ""):
                    return {"ok": True, "text": ""}
                return {"ok": True, "text": "group cursor=pointer [ref=e12]\n  王影"}
            if method == "snapshot":
                return {"ok": True, "text": "发送给 错误的群"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "should-not-happen",
        )
        res = await dom.send_text_async("oc_ext", "王影", "防误发")
        self.assertEqual(res.outcome, SendOutcome.FAILED)
        self.assertIn("防误发", res.detail)
        self.assertNotIn("type", methods)

    def test_panel_warnings_reflect_browser_use_backend(self) -> None:
        old_web = panel.web_status
        old_api = panel.web_api_status
        panel.web_status = lambda: {"enabled": True, "available": False, "reason": "未配对"}
        panel.web_api_status = lambda: {"ready": False}
        try:
            warns = panel.config_warnings()
            self.assertTrue(any("未配对" in w for w in warns))
        finally:
            panel.web_status = old_web
            panel.web_api_status = old_api


if __name__ == "__main__":
    unittest.main()
