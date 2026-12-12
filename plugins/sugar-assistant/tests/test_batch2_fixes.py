"""Batch 2 专项回归测试：同消息发两遍去重、看门狗不设上限、push_blocked 续跑继承、
/notify 导包与端口发现、收敛 sugar_send_file、share_failed 幂等键、投递日志可观测性、版本号同步。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sugar_assistant
from sugar_assistant import attachments_outbound
from sugar_assistant.channels.fake import FakeChannel, inbound
from sugar_assistant.config import ChannelConfig, Config
from sugar_assistant.console import ConsoleStore
from sugar_assistant.models import Delivery, SendOutcome, SendResult
from sugar_assistant.plugin import create_runtime
from sugar_assistant.relay import DEFAULT_WATCHDOG_SEC, EventRelay, _normalize_for_dedupe


class _FakeHost:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.submitted: list[dict] = []
        self.called: list[tuple[str, dict, str]] = []
        self.interrupted: list[str] = []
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

    def call(self, method: str, params: dict, *, idempotency_key: str = "") -> dict:
        self.called.append((method, dict(params), idempotency_key))
        return {"ok": True}


class _IdChannel(FakeChannel):
    def __init__(self) -> None:
        super().__init__()
        self._mid = 0

    def send(self, delivery: Delivery) -> SendResult:
        res = super().send(delivery)
        if res.outcome is SendOutcome.ACKED:
            self._mid += 1
            return SendResult(SendOutcome.ACKED, via="fake", message_id=f"om_msg_{self._mid}")
        return res


def _make_runtime(tmp: str):
    host = _FakeHost()
    channel = _IdChannel()
    console = ConsoleStore(tmp)
    cfg = Config(
        enabled=True,
        session_scope="chat",
        assistant_name="小Sugar",
        channels={
            "fake": ChannelConfig(
                name="fake",
                enabled=True,
                allow=["fake:u-owner"],
                allow_groups=["g-team"],
                group_trigger="all",
                group_members={"g-team": 3},
            ),
        },
        principals={"fake:u-owner": "owner"},
    )
    runtime = create_runtime(cfg, host, adapters={"fake": channel}, console=console, state_dir=tmp)
    return runtime, host, channel, console


class Batch2FixTests(unittest.TestCase):
    def test_duplicate_send_prevented_when_final_rewrites_image_paths(self) -> None:
        """加项：llm_response 带本地路径，final 改写为 history-media 路径时绝不发两遍。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel, _console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("算一下", peer="u-owner", chat="c-dm", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            relay = EventRelay(runtime)

            raw_llm = (
                "数字出来了，先给结论。\n"
                r"图1![图1](D:\AI\workspace\downloads\om_111.jpg)"
                r"图2![图2](D:\AI\workspace\downloads\om_222.jpg)。"
            )
            rewritten_final = (
                "数字出来了，先给结论。\n"
                "图1![图1](<.config/history-media/aaa111.jpg>)"
                "图2![图2](<.config/history-media/bbb222.jpg>)。"
            )
            self.assertEqual(_normalize_for_dedupe(raw_llm), _normalize_for_dedupe(rewritten_final))

            relay.handle_event(sid, {"type": "llm_response", "run_id": "r-1", "content": raw_llm})
            ended = relay.handle_event(sid, {"type": "final", "run_id": "r-1", "content": rewritten_final})
            self.assertEqual(ended, "final")
            # 仅投递 1 次且为 final，绝不出现 progress + final 发两遍
            self.assertEqual(len(channel.outbox), 1)
            self.assertEqual(channel.outbox[0].kind, "final")

    def test_watchdog_unlimited_by_default(self) -> None:
        """#2：默认看门狗不设上限（0），静默超过多次 poll_slice 不中断、等终态正常收尾。"""
        self.assertEqual(DEFAULT_WATCHDOG_SEC, 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel, _console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("长任务", peer="u-owner", chat="c-dm", message_id="m1"))
            sid = host.submitted[0]["session_id"]

            async def _slow_stream(_sid: str, *, replay_recent: bool = False):
                await asyncio.sleep(0.08)
                yield {"type": "final", "run_id": "r-slow", "content": "长任务完成了"}

            host.subscribe = _slow_stream  # type: ignore[attr-defined]
            relay = EventRelay(runtime, poll_slice=0.01)
            self.assertEqual(relay.watchdog_seconds, 0.0)
            reason = asyncio.run(relay.consume(sid))
            self.assertEqual(reason, "final")
            self.assertEqual(host.interrupted, [])
            self.assertEqual(channel.sent_texts[-1], "长任务完成了")

    def test_push_blocked_inherits_im_for_resumed_im_run_but_blocks_desktop(self) -> None:
        """#3（方案A）：IM 发起的未完结轮次解卡续跑无 source 时自动继承 im 放行；桌面端与完结后的无来源仍拦。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel, _console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("帮我算入仓", peer="u-owner", chat="c-dm", message_id="m1"))
            sid = host.submitted[0]["session_id"]

            # 1) 显式 desktop 来源即便在 IM 轮次期间也严禁推往 IM
            self.assertIsNone(runtime.handle_background_event(
                sid, {"type": "assistant_final_committed", "source": "desktop", "run_id": "desk-1", "payload": {"content": "桌面私密"}}
            ))

            # 2) IM 发起的同轮次（无 source，如手动取消卡片后续跑完成）自动继承 source="im" 放行
            d = runtime.handle_background_event(
                sid, {"type": "assistant_final_committed", "run_id": "run-1", "payload": {"content": "ERP 总入仓 1872668"}}
            )
            self.assertIsNotNone(d)
            self.assertEqual(channel.sent_texts[-1], "ERP 总入仓 1872668")

            # 3) 该 IM 轮次已完结后，后续在桌面端发起的无 source 轮次依然被拦截
            self.assertIsNone(runtime.handle_background_event(
                sid, {"type": "assistant_final_committed", "run_id": "desk-2", "payload": {"content": "桌面后续"}}
            ))

    def test_desktop_and_remote_turns_blocked_even_with_active_im_checkpoint_and_relay(self) -> None:
        """有 24h 未完结 IM 断点或活跃 relay 时，desktop/webui/remote 轮次仍严禁推往 IM；IM 提交显式标 _run_source=im。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel, _console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("帮我查报关单", peer="u-owner", chat="c-dm", message_id="m-cp-1"))
            sid = host.submitted[0]["session_id"]

            # 模拟 IM 轮次意外中断，留下 24 小时有效的 interrupted checkpoint
            runtime.checkpoints.mark_interrupted(sid, reason="timeout")
            self.assertIsNotNone(runtime.checkpoints.active_for(sid))
            before = len(channel.sent_texts)

            # 桌面端 / WebUI / 远程控制轮次在未完结 IM 断点期间依然绝对拦截，且不破坏 IM 断点
            for ui_source in ("desktop", "webui", "remote", "DESKTOP"):
                self.assertIsNone(runtime.handle_background_event(
                    sid,
                    {"type": "final", "source": ui_source, "run_id": f"r-{ui_source}", "content": f"私聊-{ui_source}"},
                ))
            self.assertEqual(len(channel.sent_texts), before)
            self.assertIsNotNone(runtime.checkpoints.active_for(sid))

            # 实时 relay 同样拦截 desktop / webui / remote 的中间与终态事件
            relay = EventRelay(runtime)
            for ui_source in ("desktop", "webui", "remote"):
                self.assertEqual(
                    relay.handle_event(sid, {"type": "llm_response", "source": ui_source, "content": "中间思考"}),
                    "",
                )
                self.assertEqual(
                    relay.handle_event(sid, {"type": "final", "source": ui_source, "content": "桌面回复"}),
                    "ignored",
                )
            self.assertEqual(len(channel.sent_texts), before)

            # 定时自动化轮次携带 source="automation" 正常放行
            d_auto = runtime.handle_background_event(
                sid,
                {"type": "final", "source": "automation", "run_id": "auto-run-1", "content": "定时巡检报告"},
            )
            self.assertIsNotNone(d_auto)
            self.assertEqual(channel.sent_texts[-1], "定时巡检报告")

    def test_sugaragent_host_submit_tags_run_source_im(self) -> None:
        from sugar_assistant.bridge.sugaragent import SugarAgentHost

        seen: list[tuple[str, dict]] = []

        class _FakeService:
            async def execute(self, principal, method, params, *, idempotency_key=""):
                seen.append((method, dict(params)))
                return {"run_id": "r-im-1"}, False

        bridge = SugarAgentHost(_FakeService())
        run_id = bridge.submit("s-1", "你好", op_id="op-1")
        self.assertEqual(run_id, "r-im-1")
        self.assertEqual(seen[0][0], "session.send")
        self.assertEqual(seen[0][1].get("_run_source"), "im")

    def test_group_ensure_shared_passes_non_empty_idempotency_key(self) -> None:
        """#8：群聊 session.update(shared=True) 必须携带非空 idempotency_key。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _channel, _console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("群里好", peer="u-owner", chat="g-team", kind="group", message_id="g1"))
            share_calls = [c for c in host.called if c[0] == "session.update" and c[1].get("shared") is True]
            self.assertEqual(len(share_calls), 1)
            self.assertTrue(1 <= len(share_calls[0][2]) <= 200)

    def test_delivery_events_include_session_id_for_observability(self) -> None:
        """#9：delivery 事件携带 session_id 与 message_id，便于 sugar_history(session_id) 精准查证。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, _channel, console = _make_runtime(tmp)
            runtime.handle_inbound(inbound("测试", peer="u-owner", chat="c-dm", message_id="m1"))
            sid = host.submitted[0]["session_id"]
            runtime.on_host_event(sid, "已送达内容", kind="final", event_id="ev-obs-1")

            evs = console.events(50)
            deliveries = [e for e in evs if e.get("kind") == "delivery" and e.get("session_id") == sid]
            self.assertEqual(len(deliveries), 1)
            self.assertEqual(deliveries[0].get("status"), "acked")
            self.assertTrue(str(deliveries[0].get("message_id") or "").startswith("om_msg_"))

    def test_notify_import_alias_mcp_port_discovery_and_tool_convergence(self) -> None:
        """#4/#5/#7：is_sensitive_path 别名可用、MCP 自动探测端口、下掉 feishu_send_attachment、版本号同步且无 26MB 残留。"""
        self.assertIs(attachments_outbound.is_sensitive_path, attachments_outbound._is_sensitive)
        self.assertTrue(attachments_outbound.is_sensitive_path("/tmp/.env"))

        # MCP servers.json 已加端口/存储环境变量并移除 feishu_send_attachment
        servers_cfg = json.loads(Path(ROOT, "mcp", "servers.json").read_text(encoding="utf-8"))
        sa_cfg = servers_cfg["mcpServers"]["sugar-assistant"]
        self.assertIn("MYAGENT_SERVER_PORT", sa_cfg["env_allowlist"])
        self.assertIn("WORK_DIR", sa_cfg["env_allowlist"])
        self.assertNotIn("feishu_send_attachment", sa_cfg["tool_contracts"])

        # mcp/server.py 下掉 feishu_send_attachment，_api_base 优先 MYAGENT_SERVER_PORT 和 runtime-api.json
        import importlib.util

        spec = importlib.util.spec_from_file_location("sugar_mcp_server_test", os.path.join(ROOT, "mcp", "server.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertFalse(hasattr(mod, "feishu_send_attachment"))
        self.assertTrue(hasattr(mod, "sugar_send_file"))

        with mock.patch.dict(os.environ, {"MYAGENT_SERVER_PORT": "19088"}, clear=False):
            os.environ.pop("SUGAR_API_BASE", None)
            self.assertEqual(mod._api_base(), "http://127.0.0.1:19088")

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "runtime-api.json").write_text(json.dumps({"port": 18234}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"SUGAR_DATA_DIR": tmp}, clear=False):
                os.environ.pop("SUGAR_API_BASE", None)
                os.environ.pop("MYAGENT_SERVER_PORT", None)
                os.environ.pop("SUGAR_PORT", None)
                self.assertEqual(mod._api_base(), "http://127.0.0.1:18234")

        # #7 版本号同步且 26MB exe 残留已删除
        plugin_meta = json.loads(Path(ROOT, ".myagent-plugin", "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta["version"], "0.2.3")
        self.assertEqual(sugar_assistant.__version__, "0.2.3")
        self.assertFalse(Path(ROOT, "data", "inbound", ".test-download.exe.2107378117.tmp").exists())

    def test_history_media_images_extracted_and_markdown_image_cleanly_rendered(self) -> None:
        """终稿被宿主改写为 <.config/history-media/xxx.jpg> 时能正确抽取发送，且正文不再残留 !图1。"""
        from sugar_assistant.apps.feishu.channels.web_api import markdown_to_richtext
        from sugar_assistant.apps.text_format import sanitize_plain_im_text

        with tempfile.TemporaryDirectory() as tmp:
            hm_dir = Path(tmp, ".config", "history-media")
            hm_dir.mkdir(parents=True)
            img1 = hm_dir / "aaa111.jpg"
            img2 = hm_dir / "bbb222.png"
            img1.write_bytes(b"\xff\xd8\xff\xe0jpgdata")
            img2.write_bytes(b"\x89PNGpngdata")
            # 敏感文件（仍在 .config/ 下）必须继续拦截
            secret = Path(tmp, ".config", "config.json")
            secret.write_text('{"token":"x"}', encoding="utf-8")
            bad_hm = hm_dir / "not-an-image.json"
            bad_hm.write_text("{}", encoding="utf-8")

            body = (
                "来源：整机订单明细 (13).xlsx、"
                "图1![图1](<.config/history-media/aaa111.jpg>)"
                "图2![图2](<.config/history-media/bbb222.png>)、"
                "[配置](<.config/config.json>)、[非图](<.config/history-media/not-an-image.json>)。"
            )
            extracted = attachments_outbound.extract_outbound_attachments(body, allowed_roots=[tmp])
            names = [a.name for a in extracted.attachments]
            self.assertEqual(names, ["aaa111.jpg", "bbb222.png"])
            self.assertTrue(all(a.kind == "image" for a in extracted.attachments))

            # 飞书 Web API 富文本不再残留「!图1」「!图2」
            _rich, plain = markdown_to_richtext(body)
            self.assertNotIn("!图1", plain)
            self.assertNotIn("!图2", plain)
            self.assertIn("图1", plain)
            self.assertIn("图2", plain)

            # 微信/QQ 纯文本净化同样不残留「!」
            clean_im = sanitize_plain_im_text("见![走势图](<.config/history-media/aaa111.jpg>)")
            self.assertEqual(clean_im, "见走势图")


if __name__ == "__main__":
    unittest.main()
