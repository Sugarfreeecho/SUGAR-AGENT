"""回归测试：入站附件落盘与归拢的内容哈希去重（同名同内容复用，同名异内容顺延 (2)）。"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sugar_assistant.apps.feishu.app import FeishuApp
from sugar_assistant.apps.feishu.channels import official_worker, web_api
from sugar_assistant.channels.fake import FakeChannel
from sugar_assistant.config import ChannelConfig, Config
from sugar_assistant.file_dedupe import commit_temp_file, write_bytes_dedup
from sugar_assistant.models import Attachment, ChannelId, ConversationRef, Inbound, Principal
from sugar_assistant.plugin import create_runtime


class FileDedupeTests(unittest.TestCase):
    def test_write_bytes_dedup_reuses_identical_and_suffixes_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            v1 = b"# checklist v1\nhello\n"
            v2 = b"# checklist v2\nchanged\n"

            p1 = write_bytes_dedup(v1, tmp, "v2_design_implementation_checklist.md")
            self.assertEqual(os.path.basename(p1), "v2_design_implementation_checklist.md")

            # 重复发送同名同内容 -> 复用原文件，不产生 (2)
            p2 = write_bytes_dedup(v1, tmp, "v2_design_implementation_checklist.md")
            self.assertEqual(p2, p1)
            self.assertEqual(os.listdir(tmp), ["v2_design_implementation_checklist.md"])

            # 同名但内容改动 -> 顺延 (2) 防止覆盖
            p3 = write_bytes_dedup(v2, tmp, "v2_design_implementation_checklist.md")
            self.assertEqual(os.path.basename(p3), "v2_design_implementation_checklist (2).md")

            # 再次发送与 (2) 相同的内容 -> 直接复用 (2)，不产生 (3)
            p4 = write_bytes_dedup(v2, tmp, "v2_design_implementation_checklist.md")
            self.assertEqual(p4, p3)

            # 再次发送与原文件相同的内容 -> 复用原文件
            p5 = write_bytes_dedup(v1, tmp, "v2_design_implementation_checklist.md")
            self.assertEqual(p5, p1)
            self.assertEqual(
                sorted(os.listdir(tmp)),
                [
                    "v2_design_implementation_checklist (2).md",
                    "v2_design_implementation_checklist.md",
                ],
            )

    def test_commit_temp_file_cleans_temp_on_duplicate_and_preserves_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t1 = os.path.join(tmp, ".tmp1.part")
            with open(t1, "wb") as fh:
                fh.write(b"same-body")
            p1 = commit_temp_file(t1, tmp, "report.md")
            self.assertEqual(os.path.basename(p1), "report.md")
            self.assertFalse(os.path.exists(t1))

            t2 = os.path.join(tmp, ".tmp2.part")
            with open(t2, "wb") as fh:
                fh.write(b"same-body")
            p2 = commit_temp_file(t2, tmp, "report.md")
            self.assertEqual(p2, p1)
            self.assertFalse(os.path.exists(t2))

            t3 = os.path.join(tmp, ".tmp3.part")
            with open(t3, "wb") as fh:
                fh.write(b"new-body-v2")
            p3 = commit_temp_file(t3, tmp, "report.md")
            self.assertEqual(os.path.basename(p3), "report (2).md")
            self.assertFalse(os.path.exists(t3))

    def test_feishu_app_openapi_download_deduplicates_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = FeishuApp(official=mock.MagicMock(), web_api_module=mock.MagicMock())
            payloads = iter([b"content-A", b"content-A", b"content-B"])

            def fake_download(message_id, file_key, *, kind="file", dest_path, max_bytes=0):
                data = next(payloads)
                with open(dest_path, "wb") as fh:
                    fh.write(data)
                return {"ok": True, "path": dest_path, "bytes": len(data)}

            with mock.patch("sugar_assistant.apps.feishu.app.feishu_openapi.download_resource", side_effect=fake_download):
                r1 = app.download_attachment("om_1", "file_k1", file_name="checklist.md", target_dir=tmp)
                r2 = app.download_attachment("om_2", "file_k2", file_name="checklist.md", target_dir=tmp)
                r3 = app.download_attachment("om_3", "file_k3", file_name="checklist.md", target_dir=tmp)

            self.assertEqual(os.path.basename(r1), "checklist.md")
            self.assertEqual(r2, r1)
            self.assertEqual(os.path.basename(r3), "checklist (2).md")

    def test_feishu_web_api_download_resource_deduplicates_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payloads = iter([b"web-v1", b"web-v1", b"web-v2"])

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self._buf = io.BytesIO(data)
                    self.headers = {"Content-Length": str(len(data))}

                def read(self, n: int = -1) -> bytes:
                    return self._buf.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            with mock.patch.object(web_api, "load_cookies", return_value={"session": "fake-sess"}), \
                 mock.patch("urllib.request.urlopen", side_effect=lambda *_a, **_kw: _FakeResp(next(payloads))):
                r1 = web_api.download_resource("m1", "k1", "12345", file_name="doc.md", target_dir=tmp)
                r2 = web_api.download_resource("m2", "k2", "12345", file_name="doc.md", target_dir=tmp)
                r3 = web_api.download_resource("m3", "k3", "12345", file_name="doc.md", target_dir=tmp)

            self.assertEqual(os.path.basename(r1), "doc.md")
            self.assertEqual(r2, r1)
            self.assertEqual(os.path.basename(r3), "doc (2).md")

    def test_official_worker_download_media_bot_deduplicates_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payloads = iter([b"bot-v1", b"bot-v1", b"bot-v2"])

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self.file = io.BytesIO(data)

                def success(self) -> bool:
                    return True

            api = mock.MagicMock()
            api.im.v1.message_resource.get.side_effect = lambda _req: _FakeResp(next(payloads))

            r1 = official_worker.download_media_bot(api, "om_1", "file", "k1", file_name="spec.md", target_dir=tmp)
            r2 = official_worker.download_media_bot(api, "om_2", "file", "k2", file_name="spec.md", target_dir=tmp)
            r3 = official_worker.download_media_bot(api, "om_3", "file", "k3", file_name="spec.md", target_dir=tmp)

            self.assertEqual(os.path.basename(r1), "spec.md")
            self.assertEqual(r2, r1)
            self.assertEqual(os.path.basename(r3), "spec (2).md")

    def test_relocate_inbound_attachments_reuses_identical_and_preserves_modified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = os.path.join(tmp, "ws")
            inbound_dir = os.path.join(tmp, "inbound")
            state_dir = os.path.join(tmp, "state")
            os.makedirs(ws_dir, exist_ok=True)
            os.makedirs(inbound_dir, exist_ok=True)

            class _Host:
                def create_session(self, **_kw):
                    return "s-1"

                def submit(self, *_a, **_kw):
                    return "run-1"

                def session_state(self, _sid):
                    return {"work_dir": ws_dir}

            cfg = Config(
                enabled=True,
                channels={"qq": ChannelConfig(name="qq", enabled=True, allow=["u1"])},
                principals={"qq:u1": "owner"},
            )
            rt = create_runtime(cfg, _Host(), adapters={"qq": FakeChannel()}, state_dir=state_dir)

            def _make_inbound(src_name: str, data: bytes, mid: str) -> Inbound:
                src = os.path.join(inbound_dir, src_name)
                with open(src, "wb") as fh:
                    fh.write(data)
                return Inbound(
                    channel=ChannelId("qq", "default"),
                    conversation=ConversationRef(chat_id="u1", kind="p2p"),
                    sender=Principal("qq", "u1"),
                    message_id=mid,
                    text="",
                    attachments=[Attachment(kind="file", path=src, name=src_name, downloaded=True, size=len(data))],
                )

            in1 = _make_inbound("notes.md", b"version-1", "m1")
            rt._relocate_inbound_attachments("s-1", in1)
            self.assertEqual(os.path.basename(in1.attachments[0].path), "notes.md")

            # 同名同内容再次归拢 -> 复用 downloads/notes.md 并清理 inbound 临时文件
            in2 = _make_inbound("notes.md", b"version-1", "m2")
            rt._relocate_inbound_attachments("s-1", in2)
            self.assertEqual(in2.attachments[0].path, in1.attachments[0].path)
            self.assertEqual(os.listdir(inbound_dir), [])

            # 同名但新内容 -> 顺延保存为 downloads/notes (2).md（不会丢弃新版！）
            in3 = _make_inbound("notes.md", b"version-2-updated", "m3")
            rt._relocate_inbound_attachments("s-1", in3)
            self.assertEqual(os.path.basename(in3.attachments[0].path), "notes (2).md")
            with open(in3.attachments[0].path, "rb") as fh:
                self.assertEqual(fh.read(), b"version-2-updated")


if __name__ == "__main__":
    unittest.main()
