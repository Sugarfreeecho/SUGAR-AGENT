"""阶段二 v2 补齐项单测：10.5.6/11.3 出站自动抽附件与降级、15.4 入站图落会话目录、3.5 群提问限发起人与敏感脱敏、8.3.7 审批留痕。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_TESTS_DIR))
sys.path.insert(0, _TESTS_DIR)

from sugar_assistant.attachments_outbound import extract_outbound_attachments  # noqa: E402
from sugar_assistant.models import Attachment, Capabilities, ChannelId, ConversationRef, Inbound, Principal, SendOutcome, SendResult  # noqa: E402
from sugar_assistant.prompts import Option, Question, build_prompt  # noqa: E402
from sugar_assistant.runtime import _redact_group_sensitive  # noqa: E402
from test_m1_v2_contracts import _make_runtime, inbound  # noqa: E402


class Stage2V2Tests(unittest.TestCase):
    def test_extract_outbound_attachments_guardrails_and_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as outside:
            png = os.path.join(ws, "chart.png")
            pdf = os.path.join(ws, "report.pdf")
            secret = os.path.join(ws, "web-cookies.pdf")
            code_py = os.path.join(ws, "app.py")
            ext_png = os.path.join(outside, "leak.png")
            big_pdf = os.path.join(ws, "huge.pdf")
            for p, content in (
                (png, b"\x89PNG\r\n\x1a\n1234"),
                (pdf, b"%PDF-1.4 sample"),
                (secret, b"cookie-secret"),
                (code_py, b"print(1)"),
                (ext_png, b"\x89PNG\r\n\x1a\noutside"),
                (big_pdf, b"x" * 2048),
            ):
                with open(p, "wb") as fh:
                    fh.write(content)

            text = (
                f"图表已生成：![结果]({png})\n"
                f"报告：{pdf}\n"
                f"敏感文件：{secret}\n"
                f"代码：{code_py}\n"
                f"越界图片：{ext_png}\n"
                f"超大报告：{big_pdf}\n"
            )
            res = extract_outbound_attachments(
                text,
                allowed_roots=[ws],
                max_upload_bytes=1024,
            )
            names = [a.name for a in res.attachments]
            self.assertEqual(names, ["chart.png", "report.pdf"])
            self.assertEqual([a.kind for a in res.attachments], ["image", "file"])
            # 超限文件产出 11.3/11.4 降级说明，不静默丢弃
            self.assertEqual(len(res.notices), 1)
            self.assertIn("huge.pdf", res.notices[0])
            # 已发过的文件本轮自动去重
            res2 = extract_outbound_attachments(text, allowed_roots=[ws], already_sent=[png], max_upload_bytes=1024)
            self.assertEqual([a.name for a in res2.attachments], ["report.pdf"])
            # 弱通道不支持媒体时走降级文案
            res3 = extract_outbound_attachments(text, allowed_roots=[ws], media_out=frozenset(), max_upload_bytes=4096)
            self.assertEqual(res3.attachments, [])
            self.assertGreaterEqual(len(res3.notices), 2)

            # .md / .txt / .html 常见文档交付物也支持自动随消息发出
            md_f = os.path.join(ws, "纪要.md")
            txt_f = os.path.join(ws, "清单.txt")
            html_f = os.path.join(ws, "报告.html")
            for p, content in ((md_f, b"# ok"), (txt_f, b"hello"), (html_f, b"<h1>hi</h1>")):
                with open(p, "wb") as fh:
                    fh.write(content)
            doc_text = f"生成完毕：{md_f}、`{txt_f}`、[网页报告]({html_f})"
            res4 = extract_outbound_attachments(doc_text, allowed_roots=[ws])
            self.assertEqual([a.name for a in res4.attachments], ["报告.html", "清单.txt", "纪要.md"])
            self.assertEqual([a.kind for a in res4.attachments], ["file", "file", "file"])

    def test_trigger_attachments_under_30mb_auto_download_and_quoted_image_resolves(self) -> None:
        from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws, exist_ok=True)
            downloaded_calls: list[dict] = []

            rt, host, channel = _make_runtime(tmp)
            host.session_state = lambda sid: {"work_dir": ws}  # type: ignore[assignment]

            def fake_dl(message_id: str, file_key: str, *, kind: str = "file",
                        file_name: str = "", target_dir: str = "", chat_id: str = "",
                        max_bytes: int = 0) -> str:
                downloaded_calls.append({
                    "message_id": message_id, "file_key": file_key,
                    "kind": kind, "file_name": file_name, "max_bytes": max_bytes,
                })
                os.makedirs(target_dir or ws, exist_ok=True)
                out = os.path.join(target_dir or ws, file_name or f"{message_id}.bin")
                with open(out, "wb") as fh:
                    fh.write(b"fake-bytes")
                return out

            channel.download_attachment = fake_dl  # type: ignore[attr-defined]
            ch_id = channel.id

            # 1) 直接触发私聊：<30MB 普通文件自动下载，>=30MB 大文件保持未下载
            small_file = Attachment(kind="file", name="报告.xlsx", file_key="file_small", message_id="om_1", size=1024, downloaded=False)
            huge_file = Attachment(kind="file", name="大包.zip", file_key="file_huge", message_id="om_1", size=35 * 1024 * 1024, downloaded=False)
            in1 = Inbound(
                channel=ChannelId(ch_id, "default"),
                conversation=ConversationRef("oc_dm", "p2p"),
                sender=Principal(ch_id, "u-owner", display="张三"),
                message_id="om_1",
                text="帮我看下",
                attachments=[small_file, huge_file],
                raw={"chatName": "张三"},
            )
            r1 = rt.handle_inbound(in1)
            self.assertTrue(r1.ok)
            self.assertEqual(len(downloaded_calls), 1)
            self.assertEqual(downloaded_calls[0]["file_key"], "file_small")
            self.assertEqual(downloaded_calls[0]["max_bytes"], 30 * 1024 * 1024)
            self.assertIn("[文件] 已保存到本地：", host.submitted[0]["text"])
            self.assertIn("报告.xlsx", host.submitted[0]["text"])
            self.assertIn("[未下载文件] 大包.zip", host.submitted[0]["text"])

            # 2) 非触发群消息（未 @ 机器人）：即使有 <30MB 文件也绝不自动下载
            non_trig = Inbound(
                channel=ChannelId(ch_id, "default"),
                conversation=ConversationRef("oc_grp", "group"),
                sender=Principal(ch_id, "u-owner", display="张三"),
                message_id="om_2",
                text="大家看下这个",
                attachments=[Attachment(kind="file", name="群文件.pdf", file_key="file_grp", message_id="om_2", size=2048, downloaded=False)],
                raw={"chatName": "项目群", "botMentioned": False},
            )
            r2 = rt.handle_inbound(non_trig)
            self.assertFalse(r2.ok)
            self.assertEqual(len(downloaded_calls), 1)

            # 3) 引用图片 + 引用文件：带 message_id，引用图片自动下载，引用文件登记 pending 不自动下
            in3 = Inbound(
                channel=ChannelId(ch_id, "default"),
                conversation=ConversationRef("oc_dm", "p2p"),
                sender=Principal(ch_id, "u-owner", display="张三"),
                message_id="om_3",
                text="看这两样",
                reply_to="om_old_99",
                quoted_text="张三：[图片:img_q1] [文件:旧表.xlsx，file_key=file_q2]",
                raw={
                    "chatName": "张三",
                    "quotedAttachments": [
                        {"kind": "image", "file_key": "img_q1", "name": "q1.jpg", "message_id": "om_old_99"},
                        {"kind": "file", "file_key": "file_q2", "name": "旧表.xlsx", "message_id": "om_old_99"},
                    ],
                },
            )
            r3 = rt.handle_inbound(in3)
            self.assertTrue(r3.ok)
            self.assertEqual(len(downloaded_calls), 2)
            self.assertEqual(downloaded_calls[1]["file_key"], "img_q1")
            submitted3 = host.submitted[-1]["text"]
            self.assertIn("[引用消息]", submitted3)
            self.assertNotIn("[引用消息 message_id=", submitted3)
            self.assertIn("[引用图片] 已保存到本地：", submitted3)
            self.assertIn("[引用未下载文件] 旧表.xlsx，file_key=file_q2，message_id=om_old_99", submitted3)
            # pending_attachments.json 应已登记引用文件与图片，downloads_index.json 已登记 img_q1
            self.assertTrue(os.path.isfile(rt._lookup_downloaded_by_key("img_q1")))

    def test_attachment_merge_window_and_wait_for_text_mode(self) -> None:
        import asyncio
        from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal
        from sugar_assistant.service import SugarAssistantService

        with tempfile.TemporaryDirectory() as tmp:
            rt, host, channel = _make_runtime(tmp)
            ch_id = channel.id

            async def run_scenario() -> None:
                # 1) 默认模式：纯附件停靠 120ms，窗口内跟来文字立即合并成同一轮
                svc = SugarAssistantService(
                    rt,
                    relay_timeout=0.1,
                    merge_window_ms=0,
                    attachment_merge_window_ms=120,
                    auto_reply_attachments=True,
                )
                att1 = Attachment(kind="file", name="订单.xlsx", file_key="fk_1", message_id="m_att1", size=512, downloaded=False)
                r_park = await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm1", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_att1",
                    text="",
                    attachments=[att1],
                    raw={"chatName": "吴淑舸"},
                ))
                self.assertEqual(r_park.status, "parked")
                self.assertEqual(len(host.submitted), 0)

                # /help 命令不吞掉停靠附件
                r_help = await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm1", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_help1",
                    text="/help",
                    raw={"chatName": "吴淑舸"},
                ))
                self.assertEqual(r_help.status, "command")
                self.assertEqual(len(host.submitted), 0)

                # 30ms 后用户发来文字指令 → 认领停靠附件合成一轮
                await asyncio.sleep(0.03)
                r_txt = await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm1", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_txt1",
                    text="帮我分析这份订单",
                    raw={"chatName": "吴淑舸"},
                ))
                self.assertTrue(r_txt.ok)
                self.assertEqual(len(host.submitted), 1)
                self.assertIn("订单.xlsx", host.submitted[0]["text"])
                self.assertIn("帮我分析这份订单", host.submitted[0]["text"])

                # 2) 超时自动回复：只发附件不说话，120ms 后自动触发一轮
                att2 = Attachment(kind="image", name="图1.png", file_key="fk_2", message_id="m_att2", size=256, downloaded=False)
                await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm2", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_att2",
                    text="",
                    attachments=[att2],
                    raw={"chatName": "吴淑舸"},
                ))
                await asyncio.sleep(0.05)
                self.assertEqual(len(host.submitted), 1)  # 窗口内尚未触发
                for _ in range(40):
                    if len(host.submitted) >= 2:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(host.submitted), 2)
                self.assertIn("图1.png", host.submitted[1]["text"])

                # 3) 关闭 auto_reply_attachments：只发附件无限期等待，直到发文字才合并触发
                svc.auto_reply_attachments = False
                att3 = Attachment(kind="file", name="纪要.md", file_key="fk_3", message_id="m_att3", size=128, downloaded=False)
                await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm3", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_att3",
                    text="",
                    attachments=[att3],
                    raw={"chatName": "吴淑舸"},
                ))
                await asyncio.sleep(0.16)
                self.assertEqual(len(host.submitted), 2)  # 超时也不空跑

                await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_dm3", "p2p"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_txt3",
                    text="总结一下重点",
                    raw={"chatName": "吴淑舸"},
                ))
                self.assertEqual(len(host.submitted), 3)
                self.assertIn("纪要.md", host.submitted[2]["text"])
                self.assertIn("总结一下重点", host.submitted[2]["text"])

                # 4) 群聊先发纯文件（无 @）再发「@小Sugar 帮看下」→ 合并保留 botMentioned=True 正常触发
                svc.auto_reply_attachments = True
                att_g = Attachment(kind="file", name="群表.xlsx", file_key="fk_g", message_id="m_g1", size=512, downloaded=False)
                await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_grp_merge", "group"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_g1",
                    text="",
                    attachments=[att_g],
                    raw={"chatName": "项目群", "botMentioned": False},
                ))
                r_g = await svc.handle(Inbound(
                    channel=ChannelId(ch_id, "default"),
                    conversation=ConversationRef("oc_grp_merge", "group"),
                    sender=Principal(ch_id, "u-owner", display="吴淑舸"),
                    message_id="m_g2",
                    text="@小Sugar 帮看下这个表",
                    raw={"chatName": "项目群", "botMentioned": True},
                ))
                self.assertTrue(r_g.ok)
                self.assertEqual(len(host.submitted), 4)
                self.assertIn("群表.xlsx", host.submitted[3]["text"])
                self.assertIn("帮看下这个表", host.submitted[3]["text"])
                await svc.close()

            asyncio.run(run_scenario())

    def test_feishu_voice_asr_transcodes_opus_and_bypasses_attachment_wait(self) -> None:
        import asyncio
        import wave
        from unittest import mock
        from sugar_assistant.apps.feishu import openapi as feishu_openapi
        from sugar_assistant.models import ChannelId, ConversationRef, Inbound, Principal
        from sugar_assistant.service import SugarAssistantService

        with tempfile.TemporaryDirectory() as tmp:
            # 1) 生成真实 WAV 音频并用 audio_to_pcm16k 转码校验（走 PyAV 或 ffmpeg）
            wav_path = os.path.join(tmp, "sample.wav")
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x01\x00" * 8000)  # 0.5 秒
            pcm = feishu_openapi.audio_to_pcm16k(wav_path)
            self.assertGreaterEqual(len(pcm), 15000)

            # 2) recognize_speech：优先走飞书官方接口，遇到 99991400/99991672 时自动降级宿主「语音输入与朗读」插件
            wav_canonical = feishu_openapi.pcm16k_to_wav(pcm)
            self.assertEqual(wav_canonical[:4], b"RIFF")
            self.assertEqual(wav_canonical[8:16], b"WAVEfmt ")

            with mock.patch.object(
                feishu_openapi,
                "_api_json",
                return_value={"code": 0, "data": {"recognition_text": "帮我查一下今天的日程"}},
            ) as mocked_api, mock.patch.object(
                feishu_openapi,
                "_transcribe_via_voice_plugin",
            ) as mocked_vp:
                ok_res = feishu_openapi.recognize_speech(wav_path)
                self.assertTrue(ok_res["ok"])
                self.assertEqual(ok_res["text"], "帮我查一下今天的日程")
                self.assertEqual(ok_res["via"], "feishu_asr")
                mocked_vp.assert_not_called()
                call_body = mocked_api.call_args.kwargs["body"]
                self.assertEqual(call_body["config"]["format"], "pcm")
                self.assertEqual(call_body["config"]["engine_type"], "16k_auto")

            with mock.patch.object(
                feishu_openapi,
                "_api_json",
                return_value={"code": 99991400, "msg": "request trigger frequency limit"},
            ), mock.patch.object(
                feishu_openapi,
                "_transcribe_via_voice_plugin",
                return_value={"ok": True, "text": "本地语音插件兜底识别成功", "chunks": 1, "via": "voice_input_plugin"},
            ):
                fb_res = feishu_openapi.recognize_speech(wav_path)
                self.assertTrue(fb_res["ok"])
                self.assertEqual(fb_res["text"], "本地语音插件兜底识别成功")
                self.assertEqual(fb_res["via"], "voice_input_plugin")
                self.assertEqual(fb_res["fallback_from"], "99991400")

            with mock.patch.object(
                feishu_openapi,
                "_api_json",
                return_value={"code": 99991672, "msg": "Access denied"},
            ), mock.patch.object(
                feishu_openapi,
                "_transcribe_via_voice_plugin",
                return_value={"ok": False, "error": "插件已停用"},
            ):
                perm_res = feishu_openapi.recognize_speech(wav_path)
                self.assertFalse(perm_res["ok"])
                self.assertIn("speech_to_text:speech", perm_res["error"])

            # 3) 端到端：语音消息跳过 10 秒附件等待窗，自动下载并转写注入 [语音转写]
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws, exist_ok=True)
            rt, host, channel = _make_runtime(tmp)
            host.session_state = lambda sid: {"work_dir": ws}  # type: ignore[assignment]

            def fake_dl(message_id: str, file_key: str, *, kind: str = "file",
                        file_name: str = "", target_dir: str = "", chat_id: str = "",
                        max_bytes: int = 0) -> str:
                os.makedirs(target_dir or ws, exist_ok=True)
                out = os.path.join(target_dir or ws, file_name or f"{message_id}.opus")
                with open(out, "wb") as fh:
                    fh.write(b"OggS-fake-opus")
                return out

            channel.download_attachment = fake_dl  # type: ignore[attr-defined]
            channel.transcribe_voice = lambda path: {"ok": True, "text": "明早九点提醒我开会", "duration_sec": 2.4}  # type: ignore[attr-defined]

            async def run_voice() -> None:
                svc = SugarAssistantService(
                    rt,
                    relay_timeout=0.1,
                    merge_window_ms=0,
                    attachment_merge_window_ms=10_000,  # 即使开了 10 秒附件窗，语音也应立即执行
                    auto_reply_attachments=False,       # 即使关了附件自动回复，语音指令也应立即执行
                )
                voice_att = Attachment(
                    kind="voice", name="v1.opus", file_key="file_voice_1",
                    message_id="om_voice_1", size=4096, downloaded=False,
                )
                res = await svc.handle(Inbound(
                    channel=ChannelId(channel.id, "default"),
                    conversation=ConversationRef("oc_voice_dm", "p2p"),
                    sender=Principal(channel.id, "u-owner", display="吴淑舸"),
                    message_id="om_voice_1",
                    text="",
                    attachments=[voice_att],
                    raw={"chatName": "吴淑舸"},
                ))
                self.assertTrue(res.ok)
                self.assertEqual(res.status, "accepted")
                self.assertEqual(len(host.submitted), 1)
                self.assertIn("[语音转写（2.4s）] 明早九点提醒我开会", host.submitted[0]["text"])
                await svc.close()

            asyncio.run(run_voice())

    def test_runtime_outbound_attachment_failure_falls_back_to_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "session_ws")
            os.makedirs(ws, exist_ok=True)
            img = os.path.join(ws, "out.png")
            with open(img, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nfake")

            runtime, host, channel = _make_runtime(tmp)
            host.session_state = lambda sid: {"work_dir": ws, "stream_active": False}  # type: ignore[assignment]
            runtime.handle_inbound(inbound("生成图表", peer="u-owner", message_id="m-out-1"))
            sid = host.submitted[0]["session_id"]

            # 模拟带附件发送失败 → 11.3 必须自动降级发纯文本+本地路径说明
            orig_send = channel.send

            def flaky_send(delivery):
                if delivery.attachments:
                    return SendResult(SendOutcome.FAILED, "上传接口异常")
                return orig_send(delivery)

            channel.send = flaky_send  # type: ignore[method-assign]
            d = runtime.on_host_event(sid, f"分析完成，图在 {img}", kind="final", event_id="ev-fb-1")
            self.assertIsNotNone(d)
            self.assertEqual(d.status, "acked")
            self.assertEqual(d.attachments, [])
            self.assertIn("out.png", d.text)
            self.assertIn("发送失败", d.text)

    def test_inbound_image_relocated_to_session_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "session_ws")
            os.makedirs(ws, exist_ok=True)
            inbound_dir = os.path.join(tmp, "global_inbound")
            os.makedirs(inbound_dir, exist_ok=True)
            src = os.path.join(inbound_dir, "om123-photo.png")
            with open(src, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nabc")

            runtime, host, _ = _make_runtime(tmp)
            host.session_state = lambda sid: {"work_dir": ws, "stream_active": False}  # type: ignore[assignment]
            msg = inbound("看图", peer="u-owner", message_id="m-img-1")
            msg.attachments = [Attachment(kind="image", path=src, size=11, name="photo.png", downloaded=True)]
            runtime.handle_inbound(msg)
            expected = os.path.join(ws, "downloads", "om123-photo.png")
            self.assertTrue(os.path.isfile(expected))
            self.assertIn(expected, host.submitted[-1]["text"])

    def test_group_ask_initiator_guard_and_redaction_and_audit(self) -> None:
        # 3.5 群聊敏感路径与高危命令脱敏
        redacted = _redact_group_sensitive(
            "排查完 D:\\AI\\secret\\cfg.ini 和 /Users/alice/.ssh/id_rsa，别跑 rm -rf /tmp/x，Bearer abcdef1234567890"
        )
        self.assertNotIn("D:\\AI\\secret\\cfg.ini", redacted)
        self.assertNotIn("/Users/alice/.ssh/id_rsa", redacted)
        self.assertNotIn("rm -rf", redacted)
        self.assertNotIn("abcdef1234567890", redacted)
        self.assertIn("[本地路径已隐藏]", redacted)

        # 3.5 群提问仅限原发起人作答
        with tempfile.TemporaryDirectory() as tmp:
            runtime, host, channel = _make_runtime(tmp)
            host.resolve_prompt = lambda prompt, payload: None  # type: ignore[assignment]
            events: list[dict] = []
            runtime.console = type("C", (), {
                "log": lambda self, kind, **kw: events.append({"kind": kind, **kw}),
                "persons": lambda self: [],
                "persona": lambda self: {},
            })()
            runtime.handle_inbound(inbound("问个问题", peer="u-alice", chat="g-small", kind="group", message_id="g-ask-1"))
            sid = host.submitted[0]["session_id"]
            q = build_prompt(
                kind="question", session_id=sid, prompt_id="iq-1",
                questions=[Question("q1", "选择", "选一个", [Option("o1", "A"), Option("o2", "B")])],
                in_group=True, initiator=runtime._last_sender_key[sid],
            )
            runtime.prompts.add(q)
            # 非发起人（且非机主）试图回答被拦
            r_other = runtime.handle_inbound(inbound("1", peer="u-bob", chat="g-small", kind="group", message_id="g-ask-2"))
            self.assertFalse(r_other.ok)
            self.assertIn("仅限原发起人", r_other.reply)
            # 原发起人回答成功
            r_init = runtime.handle_inbound(inbound("1", peer="u-alice", chat="g-small", kind="group", message_id="g-ask-3"))
            self.assertTrue(r_init.ok)

            # 8.3.7 审批审计留痕包含 operation 与 elapsed_ms
            ap = build_prompt(
                kind="approval", session_id=sid, prompt_id="ap-audit",
                approval_options=[Option("allow_once", "同意"), Option("deny", "拒绝")],
                in_group=False, tool_key="shell:ls",
            )
            runtime.prompts.add(ap)
            r_ap = runtime.handle_inbound(inbound("1", peer="u-owner", chat="g-small", kind="group", message_id="g-ap-1"))
            self.assertTrue(r_ap.ok)
            ans_logs = [e for e in events if e.get("kind") == "prompt_answered" and e.get("prompt_id") == "ap-audit"]
            self.assertEqual(len(ans_logs), 1)
            self.assertEqual(ans_logs[0].get("operation"), "shell:ls")
            self.assertIsInstance(ans_logs[0].get("elapsed_ms"), int)


if __name__ == "__main__":
    unittest.main()
