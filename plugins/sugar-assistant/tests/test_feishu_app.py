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

    def test_user_mode_missing_numeric_mapping_never_falls_back_to_dom(self) -> None:
        official = _FakeOfficial(SendResult(SendOutcome.ACKED, via="bot"))
        web_api = _FakeWebApi({"status": "failed", "detail": "webapi: 没有数字 chatId 映射"})
        dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom ok", via="web_dom"))
        app = FeishuApp(
            official=official,
            web_api_module=web_api,
            web_dom=dom,
            web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            identity_getter=lambda: "user",
            prefer_bot_getter=lambda: False,
        )
        res = app.send(_delivery(chat_id="oc_8f83371500cd7f249a5917bdbf6f49b8", chat_name="王影"))
        self.assertEqual(res.outcome, SendOutcome.FAILED)
        self.assertEqual(res.via, "web_api")
        self.assertIn("没有数字 chatId 映射", res.detail)
        self.assertEqual(len(dom.calls), 0)

    def test_user_mode_rate_limit_or_missing_cookie_blocks_dom_fallback(self) -> None:
        for detail in ("webapi: 没有登录 Cookie", "webapi: 触发限流，请稍后再试"):
            web_api = _FakeWebApi({"status": "failed", "detail": detail})
            dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom ok", via="web_dom"))
            app = FeishuApp(
                official=_FakeOfficial(SendResult(SendOutcome.ACKED, via="bot")),
                web_api_module=web_api,
                web_dom=dom,
                web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
                identity_getter=lambda: "user",
                prefer_bot_getter=lambda: False,
            )
            res = app.send(_delivery(chat_id="7708810438795856910", chat_name="王影"))
            self.assertEqual(res.outcome, SendOutcome.FAILED)
            self.assertEqual(res.via, "web_api")
            self.assertEqual(len(dom.calls), 0)

    def test_user_mode_transient_webapi_error_on_numeric_chat_can_fallback_to_dom(self) -> None:
        web_api = _FakeWebApi({"status": "failed", "detail": "webapi: HTTP 502 gateway timeout"})
        dom = _FakeDom(SendResult(SendOutcome.READBACK, "dom ok", via="web_dom"))
        app = FeishuApp(
            official=_FakeOfficial(SendResult(SendOutcome.ACKED, via="bot")),
            web_api_module=web_api,
            web_dom=dom,
            web_config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            identity_getter=lambda: "user",
            prefer_bot_getter=lambda: False,
        )
        res = app.send(_delivery(chat_id="7708810438795856910", chat_name="王影"))
        self.assertEqual(res.outcome, SendOutcome.READBACK)
        self.assertEqual(res.via, "web_dom")
        self.assertEqual(len(dom.calls), 1)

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
        web_dom.clear_unknown_cooldown()
        calls = []

        async def fake_bus_call(caller, service, method, params):
            calls.append((caller, service, method, params))
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox [ref=e1] {params.get('text')}"}
            if method == "snapshot":
                return {"ok": True, "text": "发送给 王影"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "om_verified_1",
            ambiguous_chat_fn=lambda cid, name: [],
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
        web_dom.clear_unknown_cooldown()

        async def fake_bus_call(caller, service, method, params):
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox [ref=e1] {params.get('text')}"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "",
            ambiguous_chat_fn=lambda cid, name: [],
        )
        res = await dom.send_text_async("oc_ext", "王影", "未回查文本")
        self.assertEqual(res.outcome, SendOutcome.UNKNOWN)
        # 紧接着改写文案重发同一会话，必须被冷却锁拦截，绝不再次操作浏览器
        res2 = await dom.send_text_async("oc_ext", "王影", "改写后的文本")
        self.assertEqual(res2.outcome, SendOutcome.FAILED)
        self.assertIn("冷却", res2.detail)
        web_dom.clear_unknown_cooldown()

    async def test_web_dom_aborts_on_placeholder_mismatch(self) -> None:
        web_dom._RECENT.clear()
        web_dom.clear_unknown_cooldown()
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
            ambiguous_chat_fn=lambda cid, name: [],
        )
        res = await dom.send_text_async("oc_ext", "王影", "防误发")
        self.assertEqual(res.outcome, SendOutcome.FAILED)
        self.assertIn("防误发", res.detail)
        self.assertNotIn("type", methods)

    async def test_web_dom_blocks_ambiguous_same_name_chats_with_real_sessions_file(self) -> None:
        import json

        web_dom._RECENT.clear()
        web_dom.clear_unknown_cooldown()
        bus_calls = []

        async def fake_bus_call(caller, service, method, params):
            bus_calls.append(method)
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox [ref=e1] {params.get('text')}"}
            if method == "snapshot":
                return {"ok": True, "text": "发送给 王影"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("SUGAR_DATA_DIR")
            os.environ["SUGAR_DATA_DIR"] = tmp
            try:
                with open(os.path.join(tmp, "sessions.json"), "w", encoding="utf-8") as fh:
                    json.dump({
                        "sessions": {
                            "feishu:default:7708810438795856910": {"chat_name": "王影", "kind": "p2p"},
                            "feishu:default:oc_13c158f142e7203e580b96e44b02a038": {"chat_name": "王影", "kind": "p2p"},
                            "feishu:default:oc_8f83371500cd7f249a5917bdbf6f49b8": {"chat_name": "王影", "kind": "p2p"},
                        }
                    }, fh, ensure_ascii=False)
                with open(os.path.join(tmp, "webapi-chats.json"), "w", encoding="utf-8") as fh:
                    json.dump({"oc_13c158f142e7203e580b96e44b02a038": "7708810438795856910"}, fh)

                dom = FeishuWebDomChannel(
                    config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
                    bus_getter=lambda: bus,
                    verify_text_fn=lambda cid, txt, ts: "mid_ok",
                )
                # 未映射的机器人私聊 oc_8f8337 与个人私聊同名 → 拒绝盲发且不触碰浏览器
                r_bot = await dom.send_text_async("oc_8f83371500cd7f249a5917bdbf6f49b8", "王影", "你好")
                self.assertEqual(r_bot.outcome, SendOutcome.FAILED)
                self.assertIn("同名", r_bot.detail)
                self.assertEqual(bus_calls, [])

                # 唯一的个人号数字私聊 7708810438795856910 → 允许发送
                r_user = await dom.send_text_async("7708810438795856910", "王影", "你好")
                self.assertEqual(r_user.outcome, SendOutcome.READBACK)
                self.assertGreater(len(bus_calls), 0)

                # 若出现第二个不同的数字私聊也叫「王影」→ 同样拒绝盲发
                with open(os.path.join(tmp, "sessions.json"), "w", encoding="utf-8") as fh:
                    json.dump({
                        "sessions": {
                            "feishu:default:7708810438795856910": {"chat_name": "王影", "kind": "p2p"},
                            "feishu:default:7709999999999999999": {"chat_name": "王影", "kind": "p2p"},
                        }
                    }, fh, ensure_ascii=False)
                bus_calls.clear()
                r_dup = await dom.send_text_async("7708810438795856910", "王影", "第二条")
                self.assertEqual(r_dup.outcome, SendOutcome.FAILED)
                self.assertIn("同名", r_dup.detail)
                self.assertEqual(bus_calls, [])
            finally:
                os.environ.pop("SUGAR_DATA_DIR", None)
                if old is not None:
                    os.environ["SUGAR_DATA_DIR"] = old

    async def test_web_dom_multiline_uses_slowly_and_shift_enter_and_verifies_order(self) -> None:
        web_dom._RECENT.clear()
        web_dom.clear_unknown_cooldown()
        actions = []

        async def fake_bus_call(caller, service, method, params):
            actions.append((method, dict(params)))
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox [ref=e1] {params.get('text')}"}
            if method == "snapshot":
                return {"ok": True, "text": "发送给 王影\n第一行标题\n第二行字段\n第三行结尾"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "mid_multi",
            ambiguous_chat_fn=lambda cid, name: [],
        )
        res = await dom.send_text_async("7708810438795856910", "王影", "第一行标题\n第二行字段\n第三行结尾")
        self.assertEqual(res.outcome, SendOutcome.READBACK)
        typed = [p for m, p in actions if m == "type"]
        self.assertEqual([p["text"] for p in typed], ["第一行标题", "第二行字段", "第三行结尾"])
        self.assertTrue(all(p.get("slowly") is True for p in typed))
        shift_enters = [p for m, p in actions if m == "press_key" and p.get("key") == "Shift+Enter"]
        self.assertEqual(len(shift_enters), 2)

    async def test_web_dom_multiline_aborts_and_clears_when_scrambled(self) -> None:
        web_dom._RECENT.clear()
        web_dom.clear_unknown_cooldown()
        actions = []

        async def fake_bus_call(caller, service, method, params):
            actions.append((method, dict(params)))
            if method == "tabs":
                return {"ok": True, "text": "0: https://t.feishu.cn/next/messenger/"}
            if method == "find":
                return {"ok": True, "text": f"textbox [ref=e1] {params.get('text')}"}
            if method == "snapshot":
                # 模拟乱序：尾行跑到了首行前面
                return {"ok": True, "text": "发送给 王影\n第三行结尾\n第一行标题"}
            return {"ok": True, "text": "ok"}

        bus = types.SimpleNamespace(available=lambda name: name == "browser", call=fake_bus_call)
        dom = FeishuWebDomChannel(
            config_loader=lambda: {"enabled": True, "tenant": "t.feishu.cn", "allow": []},
            bus_getter=lambda: bus,
            verify_text_fn=lambda cid, txt, ts: "should-not-send",
            ambiguous_chat_fn=lambda cid, name: [],
        )
        res = await dom.send_text_async("7708810438795856910", "王影", "第一行标题\n第二行字段\n第三行结尾")
        self.assertEqual(res.outcome, SendOutcome.FAILED)
        self.assertIn("乱序", res.detail)
        # 必须清空草稿，且绝不点发送按钮
        keys = [p.get("key") for m, p in actions if m == "press_key"]
        self.assertIn("Control+a", keys)
        self.assertIn("Backspace", keys)
        send_clicks = [p for m, p in actions if m == "click" and p.get("target") == web_dom.SEND_BUTTON_SELECTOR]
        self.assertEqual(send_clicks, [])

    def test_web_dom_verify_sent_uses_web_api_readback(self) -> None:
        from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api

        old_fetch = feishu_web_api.fetch_recent_messages
        feishu_web_api.fetch_recent_messages = lambda cid, limit=6, config=None: [
            {"id": "7719999999999999999", "ts": 1796800005, "is_self": True, "text": "【供应商基本信息表】\n一、基本信息"}
        ]
        try:
            mid = web_dom.verify_sent("7708810438795856910", "【供应商基本信息表】\n一、基本信息", 1796800000.0)
            self.assertEqual(mid, "7719999999999999999")
        finally:
            feishu_web_api.fetch_recent_messages = old_fetch

    def test_runtime_send_notify_unknown_locks_chat_and_blocks_rewritten_retry(self) -> None:
        from sugar_assistant.admission import Admission
        from sugar_assistant.delivery import DeliveryQueue
        from sugar_assistant.opstore import OpStore
        from sugar_assistant.prompts import PromptRegistry
        from sugar_assistant.quota import QuotaModel
        from sugar_assistant.runtime import TransportRuntime
        from sugar_assistant.sessionmap import SessionMap
        from sugar_assistant.storage import JsonStore

        now = [1000.0]
        send_calls: list[tuple[str, str]] = []

        class _UnknownAdapter:
            def send(self, delivery: Delivery) -> SendResult:
                send_calls.append((delivery.conversation.chat_id, delivery.text))
                return SendResult(SendOutcome.UNKNOWN, "web_dom 已点击发送但回查不到", via="web_dom")

            def verify(self, delivery: Delivery) -> SendResult:
                return SendResult(SendOutcome.UNREACHABLE, "未命中")

        class _FakeHost:
            def create_session(self, **kwargs):
                return "sid-1"

            def submit(self, *args, **kwargs):
                return None

            def rename_session(self, *args, **kwargs):
                return None

            def list_sessions(self):
                return []

            def interrupt(self, *args, **kwargs):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            sess_store = JsonStore(os.path.join(tmp, "sessions.json"))
            sess_store.write({
                "sessions": {
                    "feishu:default:oc_8f8337": {"session_id": "sid-bot", "title": "小Sugar私聊-王影", "principal": "feishu:on_1", "chat_name": "王影", "kind": "p2p", "created_at": 1.0, "last_used": 1.0},
                    "feishu:default:7708810": {"session_id": "sid-user", "title": "吴淑舸私聊-王影", "principal": "feishu:7658", "chat_name": "王影", "kind": "p2p", "created_at": 1.0, "last_used": 1.0},
                }
            })
            host = _FakeHost()
            sessions = SessionMap(sess_store, host)
            adapter = _UnknownAdapter()
            queue = DeliveryQueue(
                sender_for=lambda ch: adapter,
                max_attempts=1,
            )
            rt = TransportRuntime(
                host=host,
                admission=Admission(enabled_channels={"feishu"}, allowed_principals=set()),
                sessions=sessions,
                ops=OpStore(JsonStore(os.path.join(tmp, "ops.json"))),
                prompts=PromptRegistry(),
                quota=QuotaModel(),
                delivery=queue,
                adapters={"feishu": adapter},
                clock=lambda: now[0],
            )
            d1 = rt.send_notify(channel_name="feishu", chat_id="oc_8f8337", text="原版表格全文（带括号说明）")
            self.assertEqual(d1.status, "unknown")
            self.assertEqual(len(send_calls), 1)

            # 改写文案再发同一 chat_id → 直接被冷却锁拦下，不触碰底层适配器
            now[0] += 15.0
            d2 = rt.send_notify(channel_name="feishu", chat_id="oc_8f8337", text="删掉括号后的表格全文")
            self.assertEqual(d2.status, "blocked_unknown_cooldown")
            self.assertEqual(len(send_calls), 1)

            # 同名会话（chat_name 也是「王影」）在冷却期内同样被拦下，防止同名连发
            d3 = rt.send_notify(channel_name="feishu", chat_id="7708810", text="发给同名会话")
            self.assertEqual(d3.status, "blocked_unknown_cooldown")
            self.assertEqual(len(send_calls), 1)

            # 超过 180 秒冷却期后恢复可发
            now[0] += 200.0
            d4 = rt.send_notify(channel_name="feishu", chat_id="oc_8f8337", text="冷却后重试")
            self.assertEqual(d4.status, "unknown")
            self.assertEqual(len(send_calls), 2)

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

    def test_post_rich_text_preserves_image_order_and_card_summary(self) -> None:
        from sugar_assistant.channels.feishu import extract_post_image_keys, parse_event

        post_content = {
            "zh_cn": {
                "title": "巡检报告",
                "content": [
                    [{"tag": "text", "text": "先看第一张"}, {"tag": "img", "image_key": "img_a"}],
                    [{"tag": "text", "text": "再看第二张"}, {"tag": "img", "image_key": "img_b"}],
                ],
            }
        }
        self.assertEqual(extract_post_image_keys(post_content), ["img_a", "img_b"])
        inb = parse_event({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_post_1",
                    "chat_id": "oc_1",
                    "chat_type": "p2p",
                    "message_type": "post",
                    "content": post_content,
                },
            }
        })
        self.assertIn("巡检报告", inb.text)
        self.assertIn("先看第一张[图片#1]", inb.text)
        self.assertIn("再看第二张[图片#2]", inb.text)

        card_inb = parse_event({
            "event": {
                "sender": {"sender_id": {"open_id": "ou_1"}, "sender_type": "user"},
                "message": {
                    "message_id": "om_card_1",
                    "chat_id": "oc_1",
                    "chat_type": "p2p",
                    "message_type": "interactive",
                    "content": {"title": "审批单", "elements": [{"tag": "markdown", "content": "预算 500 元", "url": "https://example.com/a"}]},
                },
            }
        })
        self.assertIn("[卡片] 审批单", card_inb.text)
        self.assertIn("预算 500 元", card_inb.text)
        self.assertIn("https://example.com/a", card_inb.text)

    def test_feishu_history_fetch_pages_chronological_and_pagination(self) -> None:
        from sugar_assistant.apps.feishu import history as feishu_history
        from sugar_assistant.apps.feishu import openapi as feishu_openapi

        calls = []

        def fake_list(chat_id, *, page_size=20, page_token="", sort_type="ByCreateTimeDesc"):
            calls.append((chat_id, page_token))
            if not page_token:
                return {
                    "ok": True,
                    "items": [
                        {"create_time": "2000", "msg_type": "text", "sender": {"sender_type": "user", "id": "ou_u1"},
                         "body": {"content": '{"text":"第二条"}'}},
                    ],
                    "page_token": "tok_p2",
                    "has_more": True,
                }
            return {
                "ok": True,
                "items": [
                    {"create_time": "1000", "msg_type": "text", "sender": {"sender_type": "app", "id": "cli_bot"},
                     "body": {"content": '{"text":"第一条"}'}},
                ],
                "page_token": "",
                "has_more": False,
            }

        old = feishu_openapi.list_messages
        feishu_openapi.list_messages = fake_list
        try:
            res = feishu_history.fetch_pages("oc_hist", page_size=10, max_pages=5)
            self.assertTrue(res["ok"])
            self.assertEqual(res["pages"], 2)
            self.assertEqual(res["count"], 2)
            self.assertLess(res["text"].find("第一条"), res["text"].find("第二条"))
            # 源头 message_id 去重与结构化字段验证
            deduped = feishu_history._format_entries("oc_hist", [
                {"message_id": "om_dup", "create_time": "2000", "msg_type": "text",
                 "sender": {"sender_type": "user", "id": "ou_u1"}, "body": {"content": '{"text":"重复消息"}'}},
                {"message_id": "om_dup", "create_time": "2000", "msg_type": "text",
                 "sender": {"sender_type": "user", "id": "ou_u1"}, "body": {"content": '{"text":"重复消息"}'}},
                {"message_id": "om_bot", "create_time": "1000", "msg_type": "text",
                 "sender": {"sender_type": "app", "id": ""}, "body": {"content": '{"text":"助手旧话"}'}},
            ])
            self.assertEqual(len(deduped), 2)
            self.assertEqual(deduped[0]["id"], "om_bot")
            self.assertTrue(deduped[0]["is_self"])
            self.assertEqual(deduped[1]["id"], "om_dup")
            self.assertFalse(deduped[1]["is_self"])
        finally:
            feishu_openapi.list_messages = old

    def test_web_api_echo_confirmed_when_readback_unavailable(self) -> None:
        official = types.SimpleNamespace(
            send=lambda d: SendResult(SendOutcome.FAILED, "[230002] cross tenant", code="230002", via="user_cli"),
            health=lambda: {"alive": True},
        )
        fake_web_api = types.SimpleNamespace(
            send_text=lambda cid, txt, name, cfg: {"status": "sent", "detail": "webapi: http 200", "echo": True},
            status=lambda: {"ready": True},
        )
        app = FeishuApp(
            official=official,
            web_api_module=fake_web_api,
            web_config_loader=lambda: {"enabled": False, "tenant": "t.feishu.cn"},
            readback_text_fn=lambda cid, txt, t: False,
        )
        d = Delivery(
            id="d-echo",
            channel=ChannelId("feishu"),
            conversation=ConversationRef("oc_ext", kind="p2p"),
            kind="final",
            text="跨租户回显确认",
            meta={"chat_name": "对方"},
        )
        res = app.send(d)
        self.assertEqual(res.outcome, SendOutcome.ACKED)
        self.assertEqual(res.via, "web_api")

    def test_user_mode_strict_isolation_routes_directly_to_ch3_without_bot(self) -> None:
        from sugar_assistant.models import Attachment

        official = _FakeOfficial(SendResult(SendOutcome.ACKED, via="bot"))
        calls = []
        fake_web_api = types.SimpleNamespace(
            send_text=lambda cid, txt, name, cfg: (calls.append(("text", cid, txt)) or {"status": "sent", "message_id": "7715001"}),
            send_image=lambda cid, path, name, cfg: (calls.append(("image", cid, path)) or {"status": "sent", "message_id": "7715002"}),
            send_card_text=lambda cid, card, name, cfg: (calls.append(("card", cid, card.get("title"))) or {"status": "sent", "message_id": "7715003"}),
            status=lambda: {"ready": True, "cookies": 22, "chats": 3},
        )
        app = FeishuApp(
            official=official,
            web_api_module=fake_web_api,
            web_config_loader=lambda: {"enabled": False, "tenant": "t.feishu.cn"},
            identity_getter=lambda: "user",
            prefer_bot_getter=lambda: False,
        )
        r1 = app.send(_delivery(chat_id="oc_any", text="纯通道3文本"))
        self.assertEqual(r1.outcome, SendOutcome.ACKED)
        self.assertEqual(r1.via, "web_api")
        self.assertEqual(r1.message_id, "7715001")
        self.assertEqual(len(official.sent), 0)

        r2 = app.send(Delivery(
            id="d-img", channel=ChannelId("feishu"),
            conversation=ConversationRef("7672443693084724515", kind="p2p"),
            text="", attachments=[Attachment(kind="image", path="C:/tmp/a.png", name="a.png")],
        ))
        self.assertEqual(r2.outcome, SendOutcome.ACKED)
        self.assertEqual(r2.via, "web_api")

        r3 = app.send(Delivery(
            id="d-card", channel=ChannelId("feishu"),
            conversation=ConversationRef("7672443693084724515", kind="p2p"),
            text="", meta={"card": {"title": "审批", "body": "同意？", "options": [{"label": "同意", "value": "1"}]}},
        ))
        self.assertEqual(r3.outcome, SendOutcome.ACKED)
        self.assertEqual(r3.via, "web_api")
        self.assertEqual([c[0] for c in calls], ["text", "image", "card"])

    def test_user_mode_prefer_bot_uses_ch1_for_oc_and_ch3_for_numeric(self) -> None:
        official = _FakeOfficial(SendResult(SendOutcome.ACKED, via="bot"))
        calls = []
        fake_web_api = types.SimpleNamespace(
            send_text=lambda cid, txt, name, cfg: (calls.append(cid) or {"status": "sent", "message_id": "7715009"}),
            status=lambda: {"ready": True},
        )
        app = FeishuApp(
            official=official,
            web_api_module=fake_web_api,
            web_config_loader=lambda: {"enabled": False, "tenant": "t.feishu.cn"},
            identity_getter=lambda: "user",
            prefer_bot_getter=lambda: True,
        )
        # Bot 可达 oc_xxx 会话 → 优选通道 1
        r_bot = app.send(_delivery(chat_id="oc_bot_fast", text="走通道1"))
        self.assertEqual(r_bot.via, "bot")
        self.assertEqual(len(official.sent), 1)
        self.assertEqual(len(calls), 0)
        # 通道 3 原生数字 chatId → 直走通道 3
        r_num = app.send(_delivery(chat_id="7708810438795856910", text="走通道3"))
        self.assertEqual(r_num.via, "web_api")
        self.assertEqual(calls, ["7708810438795856910"])
        self.assertEqual(len(official.sent), 1)

    def test_bot_owner_and_user_self_account_both_have_owner_and_whitelist(self) -> None:
        from sugar_assistant.admission import Admission
        from sugar_assistant.config import ChannelConfig, Config
        from sugar_assistant.models import Inbound, Principal

        cfg = Config(
            channels={"feishu": ChannelConfig(name="feishu", enabled=True, allow=[])},
            principals={"feishu:ou_bot_owner": "owner"},
        )
        self.assertIn("ou_bot_owner", cfg.allowed_principals())
        adm = Admission(enabled_channels={"feishu"}, allowed_principals=cfg.allowed_principals())
        # Bot 主人即使未重复填进 allow，也天然命中最高白名单档
        d_owner = adm.check(Inbound(
            channel=ChannelId("feishu", "default"),
            conversation=ConversationRef("oc_g1", kind="group"),
            sender=Principal("feishu", "ou_bot_owner"),
            message_id="m1",
            text="hi",
        ))
        self.assertEqual(d_owner.identity.level, "whitelist")
        # User 模式当前登录账号本人（raw.self=True）天然命中最高档
        d_self = adm.check(Inbound(
            channel=ChannelId("feishu", "user"),
            conversation=ConversationRef("7672443693084724515", kind="p2p"),
            sender=Principal("feishu", "7672440554000518097"),
            message_id="m2",
            text="/whoami",
            raw={"self": True},
        ))
        self.assertEqual(d_self.identity.level, "whitelist")


if __name__ == "__main__":
    unittest.main()
