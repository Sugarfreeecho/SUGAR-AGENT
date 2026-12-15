"""IM image inputs. Only the model request may contain the encoded bytes."""
import base64
import hashlib
import os
import re
from collections import OrderedDict
from threading import Lock

from .normalization import normalize_image


_LABEL = re.compile(r"本地文件路径|(?:\[(?:引用)?图片\]|\[表情\])[ \t]*已保存到本地")
_PATH = re.compile(
    rf"(?:{_LABEL.pattern})[ \t]*[:：][ \t]*"
    r"""(?P<quote>["']?)(?P<path>(?:[A-Z]:[\\/]|/(?!/))[^\r\n]*?\.(?:png|jpe?g|gif|webp|bmp))"""
    r"(?P=quote)(?P<break>\\r\\n|\\n|\r?\n|(?=[^./\\]|$))", re.I)


def inline_enabled():
    return os.getenv("IM_INLINE_IMAGES", "on").strip().lower() not in {"off", "0", "false", "no"}


def prepare_im_input(text, content=None):
    """Extract once, before removing the bridge's path hints from model text."""
    from .content import scan_enabled
    if not scan_enabled():
        return text, content
    paths = {}

    def replace(match):
        path = match["path"]
        paths.setdefault(os.path.normcase(path), path)
        return "[图片附件]" + ("\n" if match["break"] else "")

    def clean(value):
        if not isinstance(value, str) or not _LABEL.search(value):
            return value
        # Never unescape a Windows directory such as \new or \notes.
        value = re.sub(rf"(?:\\(?:r\\)?n|\r\n)(?={_LABEL.pattern})", "\n", value)
        return _PATH.sub(replace, value)

    text = clean(text)
    blocks = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text":
            block = {**block, "text": clean(block.get("text"))}
        blocks.append(block)
    if not paths:
        return text, content
    if not any(isinstance(b, dict) and b.get("type") == "text" for b in blocks):
        blocks.insert(0, {"type": "text", "text": text})
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "local_file":
            local = block.get("local_file")
            path = local.get("path") if isinstance(local, dict) else local or block.get("path")
            paths.pop(os.path.normcase(str(path)), None)
    blocks.extend({"type": "local_file", "local_file": {"path": path}} for path in paths.values())
    return text, blocks


class InlineImage(dict):
    """JSON serialization sees only the placeholder, even before log redaction."""

    def __init__(self):
        super().__init__(type="text", text="[image payload omitted from log]")


_cache = OrderedDict()
_lock = Lock()


def inline_image(source, limits):
    from . import request_policy
    policy = request_policy()
    key = (hashlib.sha256(source.data).digest(), source.media_type, limits, policy)
    try:
        capacity = max(0, int(os.getenv("IM_IMAGE_CACHE_SIZE", "64")))
    except ValueError:
        capacity = 64
    with _lock:
        while len(_cache) > capacity:
            _cache.popitem(last=False)
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    data, media, _, _ = normalize_image(
        source.data, source.media_type or None, limits, policy, max_dimension=1568, inline=True)
    url = f"data:{media};base64," + base64.b64encode(data).decode("ascii")
    if capacity:
        with _lock:
            _cache[key] = (url, len(data))
            while len(_cache) > capacity:
                _cache.popitem(last=False)
    return url, len(data)
