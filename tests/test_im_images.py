import base64
import json
import sys
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from attachments import LocalAttachmentStore
from attachments.admission import AdmissionContext, admit_content
from attachments.content import project_request_images
from attachments.im import prepare_im_input


@pytest.mark.parametrize("sep", ["\n", r"\n", r"\r\n", "\r\n"])
def test_im_request_and_history(tmp_path, sep, monkeypatch):
    from agent_messages import UserMessage
    from agent_openai import messages_to_openai_params, _api_messages_required_modalities
    from runtime_v2.attachment_migration import migrate_payload

    path = tmp_path / "new folder" / "notes.png"
    path.parent.mkdir()
    Image.new("RGB", (60, 40), "blue").save(path)
    text, blocks = prepare_im_input(f"引用{sep}本地文件路径：{path}{sep}@助手 看图")
    assert text == "引用\n[图片附件]\n@助手 看图"
    store = LocalAttachmentStore(tmp_path)
    context = AdmissionContext(store, inline_local=True)
    parts = admit_content(blocks, context, strict=True)
    monkeypatch.setattr("attachments.im.normalize_image", lambda *a, **kw: pytest.fail("cache miss"))
    admit_content(blocks, context, strict=True)
    message = UserMessage(content=parts)
    deferred = messages_to_openai_params([message], defer_images=True)
    assert _api_messages_required_modalities(deferred) == {"image"}
    assert "base64" in str(project_request_images(deferred))
    for _ in range(2):
        request = messages_to_openai_params([message])
        url = request[0]["content"][1]["image_url"]["url"]
        assert base64.b64decode(url.split(",")[1]) == path.read_bytes()
        assert str(path) not in str(request)
    history = migrate_payload("model_user", {"content": message.content})
    assert "base64" not in json.dumps(history)
    assert "omitted" in json.dumps(history)
    assert not list(store.root.rglob("image.*"))


def test_multiple_formats_limits_and_fallback(tmp_path):
    path = tmp_path / "one.png"
    Image.new("RGB", (2000, 100)).save(path)
    second = tmp_path / "two.jpg"
    Image.new("RGB", (100, 100)).save(second)
    text, blocks = prepare_im_input(
        f"[引用图片] 已保存到本地：{path}\\n本地文件路径:{second}@助手\n[图片] 已保存到本地：{path}")
    assert len(blocks) == 3 and "@助手" in text
    store = LocalAttachmentStore(tmp_path)
    ctx = AdmissionContext(store, inline_local=True)
    parts = admit_content(blocks, ctx, strict=True)
    request = project_request_images([{"content": parts}], store=store)[0]["content"]
    data = base64.b64decode(request[1]["image_url"]["url"].split(",")[1])
    assert Image.open(BytesIO(data)).width == 1568
    assert request[2]["type"] == "image_url"
    assert "base64" not in str(project_request_images([{"content": parts}], image_enabled=False))
    second.write_bytes(b"bad")
    assert "base64" not in str(project_request_images([{"content": admit_content(blocks, ctx)}]))
    with second.open("wb") as stream:
        stream.truncate(20 * 1024 * 1024 + 1)
    from attachments.errors import AttachmentError
    with pytest.raises(AttachmentError, match="byte limit"):
        admit_content(blocks, ctx, strict=True)
    assert "attachment" in admit_content(blocks[:2], AdmissionContext(store), strict=True)[1]
    assert prepare_im_input(r"foo\nbar") == (r"foo\nbar", None)


def test_windows_path_and_switches(monkeypatch):
    from attachments.im import inline_enabled
    raw = r"说明\n本地文件路径:C:\new folder\notes\pic.PNG请解释\n原样"
    text, blocks = prepare_im_input(raw)
    assert blocks[1]["local_file"]["path"] == r"C:\new folder\notes\pic.PNG"
    assert text.endswith(r"请解释\n原样")
    monkeypatch.setenv("IM_INLINE_IMAGES", "off")
    assert not inline_enabled()
    monkeypatch.setenv("MULTIMODAL_TEXT_PATH_SCAN", "off")
    assert prepare_im_input(raw) == (raw, None)


def test_cache_disabled_and_request_limits(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from attachments import im
    from unittest.mock import Mock
    monkeypatch.setenv("IM_IMAGE_CACHE_SIZE", "0")
    normalize = Mock(wraps=im.normalize_image)
    monkeypatch.setattr(im, "normalize_image", normalize)
    path = tmp_path / "image.png"
    Image.new("RGB", (20, 20)).save(path)
    blocks = [{"type": "local_file", "path": str(path)}]
    ctx = AdmissionContext(LocalAttachmentStore(tmp_path), inline_local=True)
    for _ in range(2):
        parts = admit_content(blocks, ctx, strict=True)
    assert normalize.call_count == 2
    client = SimpleNamespace(_myagent_image_request_policy={"maxImagesPerRequest": 0})
    assert "base64" not in str(project_request_images([{"content": parts}], client=client))


def test_structured_im_image_and_duplicate_path(tmp_path):
    path = tmp_path / "capture.png"
    Image.new("RGB", (20, 20)).save(path)
    source = [{"type": "local_file", "path": str(path)}]
    text, blocks = prepare_im_input(f"本地文件路径：{path}\n看图", source)
    assert len(blocks) == 2 and blocks[0]["text"] == text
    store = LocalAttachmentStore(tmp_path)
    ctx = AdmissionContext(store, inline_local=True)
    url = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
    parts = admit_content([{"type": "image_url", "image_url": {"url": url}}], ctx, strict=True)
    assert url in str(project_request_images([{"content": parts}]))
    assert "base64" not in json.dumps(parts)
    assert not list(store.root.rglob("image.*"))
