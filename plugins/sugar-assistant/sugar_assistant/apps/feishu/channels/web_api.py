"""飞书 Web 内部接口（通道 3：/im/gateway + internal-api-lark-file，纯 HTTP/Protobuf，零 lark-cli / Playwright 依赖）。

全栈 User 模式能力：
  * 鉴权与身份：frontier_ticket、/accounts/web/user、messenger appKey
  * 会话与人员：cmd=1000 PullFeedCards、cmd=64 PullChatsByIds、cmd=44 PullChatChatters、cmd=46 PullChattersByIds
  * 历史与消息：cmd=43 PullMessagesByPositions、cmd=8 PullMessagesByIds、cmd=12001 PullPacketsBySids
  * 发送与回执：cmd=5 PutMessage（text/post/image/file/sticker/quote/card_text）、cmd=25 PutReaction
  * 媒体上传下载：POST /api/image、分块 /upload/{create,part,complete}、GET /download/messages/...
"""
from __future__ import annotations

import json
import mimetypes
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import deque
from typing import Any

from .... import paths

GATEWAY = "https://internal-api-lark-api.feishu.cn/im/gateway/"
FILE_HOST = "https://internal-api-lark-file.feishu.cn"
TICKET_URL = "https://login.feishu.cn/suite/passport/frontier_ticket/"
USER_INFO_URL = "https://internal-api-lark-api.feishu.cn/accounts/web/user"
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

_SENT: deque[float] = deque()
_SENT_MSG_IDS: dict[str, float] = {}
_SENT_LOCK = threading.Lock()
_CHATTER_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CHAT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_APP_META_CACHE: dict[str, Any] = {"ts": 0.0, "app_key": "", "tea_app_id": "161471"}
_SELF_USER_CACHE: dict[str, Any] = {"ts": 0.0, "id": "", "name": ""}

RATE_LIMIT = 20  # 每分钟最多 20 条
UPLOAD_PART_SIZE = 4 * 1024 * 1024
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
_KEY_RE = re.compile(r"[\w\-.]{1,200}")

MSG_TYPE_NAMES = {
    0: "unknown", 2: "post", 3: "file", 4: "text", 5: "image", 6: "system",
    7: "audio", 10: "sticker", 14: "interactive", 15: "video",
}


def data_dir(path: str = "") -> str:
    root = paths.data_dir()
    return os.path.join(root, path) if path else root


# ------------------------------------------------------------------ Protobuf Wire 编解码
def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _str(field: int, value: str) -> bytes:
    raw = str(value).encode("utf-8")
    return _tag(field, 2) + _varint(len(raw)) + raw


def _bytes(field: int, raw: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(raw)) + raw


def _int(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(int(value))


def _msg(field: int, body: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(body)) + body


def parse_pb(buf: bytes) -> dict[int, list[Any]]:
    """零依赖轻量 Protobuf Wire 解析器，返回 {field_number: [values...]}。"""
    i, n = 0, len(buf)
    fields: dict[int, list[Any]] = {}
    while i < n:
        key, shift = 0, 0
        while i < n:
            b = buf[i]
            i += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        else:
            break
        fn, wt = key >> 3, key & 7
        if fn == 0:
            break
        if wt == 0:
            val, shift = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
        elif wt == 2:
            ln, shift = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            val = buf[i : i + ln]
            i += ln
        elif wt == 1:
            val = buf[i : i + 8]
            i += 8
        elif wt == 5:
            val = buf[i : i + 4]
            i += 4
        else:
            break
        fields.setdefault(fn, []).append(val)
    return fields


def pb_str(fields: dict[int, list[Any]], num: int, default: str = "") -> str:
    vals = fields.get(num)
    if not vals:
        return default
    raw = vals[0]
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "ignore")
    return str(raw)


def pb_int(fields: dict[int, list[Any]], num: int, default: int = 0) -> int:
    vals = fields.get(num)
    if not vals:
        return default
    v = vals[0]
    return int(v) if isinstance(v, int) else default


def pb_bytes(fields: dict[int, list[Any]], num: int, default: bytes = b"") -> bytes:
    vals = fields.get(num)
    if not vals:
        return default
    v = vals[0]
    return v if isinstance(v, bytes) else default


def _cid() -> str:
    return "".join(random.choice(ALPHABET) for _ in range(10))


def _rid() -> str:
    return "".join(random.choice(BASE36) for _ in range(10))


_MD_INLINE_RE = re.compile(
    r"(!?)\[([^\]]+)\]\(((?:[^()\n]|\([^()\n]*\))+)\)"  # 1,2,3: ![alt](target) 或 [label](target)
    r"|\*\*\*(.+?)\*\*\*"                            # 4: ***bold italic***
    r"|\*\*(.+?)\*\*"                                # 5: **bold**
    r"|__(.+?)__"                                    # 6: __bold__
    r"|~~(.+?)~~"                                    # 7: ~~strike~~
    r"|`([^`\n]+)`"                                  # 8: `inline code`
    r"|(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)"     # 9: *italic*
)


def _rt_element(tag: int, prop: bytes = b"", *, styles: dict[str, str] | None = None) -> bytes:
    body = _int(1, tag)
    if styles:
        for k, v in styles.items():
            body += _msg(2, _str(1, k) + _str(2, v))
    if prop:
        body += _msg(3, prop)
    return body


def _parse_md_inline(line: str) -> list[tuple[int, bytes, dict[str, str] | None, str]]:
    """将单行 Markdown 解析为飞书 RichText 元素列表：[(tag, prop_bytes, styles, plain_text), ...]。"""
    tokens: list[tuple[int, bytes, dict[str, str] | None, str]] = []
    pos = 0
    for m in _MD_INLINE_RE.finditer(line):
        if m.start() > pos:
            plain = line[pos:m.start()]
            tokens.append((1, _str(1, plain), None, plain))
        if m.group(2) is not None:
            bang, label, url = m.group(1) or "", m.group(2), m.group(3)
            clean_url = url.strip().strip("<>")
            if bang == "!" and not clean_url.lower().startswith(("http://", "https://")):
                # 本机图片已由附件抽取单独原生发送；正文不再残留「!图1」，若前文紧挨同名标签也不重复叠字
                prev_plain = tokens[-1][3] if tokens else ""
                if not prev_plain.endswith(label):
                    tokens.append((1, _str(1, label), None, label))
            elif clean_url.lower().startswith(("http://", "https://")):
                tokens.append((6, _str(1, clean_url) + _str(2, label), None, label))
            else:
                # 本机路径等非 HTTP 链接在飞书无法点击，仅保留可读文件名
                tokens.append((1, _str(1, label), None, label))
        elif m.group(4) is not None:
            txt = m.group(4)
            tokens.append((1, _str(1, txt), {"fontWeight": "bold", "fontStyle": "italic"}, txt))
        elif m.group(5) is not None or m.group(6) is not None:
            txt = m.group(5) if m.group(5) is not None else m.group(6)
            tokens.append((1, _str(1, txt), {"fontWeight": "bold"}, txt))
        elif m.group(7) is not None:
            txt = m.group(7)
            tokens.append((1, _str(1, txt), {"textDecoration": "lineThrough"}, txt))
        elif m.group(8) is not None:
            txt = m.group(8)
            tokens.append((1, _str(1, txt), None, txt))
        elif m.group(9) is not None:
            txt = m.group(9)
            tokens.append((1, _str(1, txt), {"fontStyle": "italic"}, txt))
        pos = m.end()
    if pos < len(line):
        tail = line[pos:]
        tokens.append((1, _str(1, tail), None, tail))
    return tokens


def markdown_to_richtext(text: str, cid: str = "") -> tuple[bytes, str]:
    """将 Markdown 正文编译为飞书原生 RichText Protobuf（加粗/斜体/删除线/超链接/标题/列表/引用），
    返回 (richtext_bytes, plain_text)。
    """
    raw = str(text or "").replace("\r\n", "\n")
    tokens: list[tuple[int, bytes, dict[str, str] | None, str]] = []
    lines = raw.split("\n")
    in_code = False

    def _append_plain(s: str) -> None:
        if not s:
            return
        if tokens and tokens[-1][0] == 1 and not tokens[-1][2]:
            merged = tokens[-1][3] + s
            tokens[-1] = (1, _str(1, merged), None, merged)
        else:
            tokens.append((1, _str(1, s), None, s))

    def _append_token(tok: tuple[int, bytes, dict[str, str] | None, str]) -> None:
        if tok[0] == 1 and not tok[2]:
            _append_plain(tok[3])
        else:
            tokens.append(tok)

    first_line = True
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if not first_line:
            _append_plain("\n")
        first_line = False
        if in_code:
            _append_plain(line)
            continue
        if re.match(r"^\s*(?:---+|\*\*\*+|___+)\s*$", line):
            _append_plain("────────")
            continue
        hm = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if hm:
            heading = re.sub(r"^\*\*(.+)\*\*$", r"\1", hm.group(1).strip())
            heading = re.sub(r"!?\[([^\]]+)\]\((?:[^()\n]|\([^()\n]*\))+\)", r"\1", heading)
            heading = heading.replace("`", "")
            tokens.append((1, _str(1, heading), {"fontWeight": "bold"}, heading))
            continue
        qm = re.match(r"^\s*>\s?(.*)$", line)
        if qm:
            _append_plain("▎ ")
            for tok in _parse_md_inline(qm.group(1)):
                _append_token(tok)
            continue
        bm = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if bm:
            _append_plain(f"{bm.group(1)}• ")
            for tok in _parse_md_inline(bm.group(2)):
                _append_token(tok)
            continue
        for tok in _parse_md_inline(line):
            _append_token(tok)

    if not tokens:
        fallback_cid = cid or _cid()
        el = _rt_element(1, _str(1, raw))
        entry = _str(1, fallback_cid) + _msg(2, el)
        return _str(1, fallback_cid) + _str(2, raw) + _msg(3, _msg(1, entry)), raw

    prefix = cid or _cid()
    plain_text = "".join(t[3] for t in tokens)
    rt = b""
    dict_bytes = b""
    for idx, (tag, prop, styles, _pt) in enumerate(tokens):
        eid = prefix if (len(tokens) == 1 and idx == 0) else f"{prefix}_{idx}"
        rt += _str(1, eid)
        dict_bytes += _msg(1, _str(1, eid) + _msg(2, _rt_element(tag, prop, styles=styles)))
    rt += _str(2, plain_text) + _msg(3, dict_bytes)
    return rt, plain_text


# ------------------------------------------------------------------ 发包构造器（cmd=5）
def build_text_packet(text: str, chat_id: str, request_id: str, cid: str = "",
                      *, root_id: str = "", parent_id: str = "") -> bytes:
    """Packet(cmd=5) + PutMessageRequest(type=4, 原生 RichText 渲染 Markdown)。"""
    cid = cid or _cid()
    rich, _ = markdown_to_richtext(text, cid=cid)
    content = _msg(14, rich)
    put = _int(1, 4) + _msg(2, content) + _str(3, str(chat_id))
    if root_id:
        put += _str(4, str(root_id))
    if parent_id:
        put += _str(5, str(parent_id))
    put += _str(6, cid) + _int(7, 1) + _int(9, 1)
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_sticker_packet(file_key: str, chat_id: str, request_id: str, cid: str = "") -> bytes:
    cid = cid or _cid()
    content = _str(6, file_key)
    put = (_int(1, 10) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_post_packet(text: str, chat_id: str, request_id: str, cid: str = "") -> bytes:
    cid = cid or _cid()
    content = _str(1, text)
    put = (_int(1, 2) + _msg(2, content) + _str(3, str(chat_id)) + _str(6, cid)
           + _int(7, 1) + _int(9, 1))
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_image_packet(image_key: str, chat_id: str, request_id: str, cid: str = "",
                       *, root_id: str = "", parent_id: str = "") -> bytes:
    """Packet(cmd=5) + PutMessageRequest(type=5 IMAGE, imageKey(2) + cryptoToken(10))。"""
    cid = cid or _cid()
    content = _str(2, image_key) + _str(10, image_key)
    put = _int(1, 5) + _msg(2, content) + _str(3, str(chat_id))
    if root_id:
        put += _str(4, str(root_id))
    if parent_id:
        put += _str(5, str(parent_id))
    put += _str(6, cid) + _int(7, 1) + _int(9, 1)
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


def build_file_packet(file_key: str, file_name: str, chat_id: str,
                      request_id: str, cid: str = "",
                      *, file_size: int = 0, file_mime: str = "",
                      root_id: str = "", parent_id: str = "") -> bytes:
    """Packet(cmd=5) + PutMessageRequest(type=3 FILE, fileKey(6) + fileName(11) + mime(12) + size(13))。"""
    cid = cid or _cid()
    content = _str(6, file_key) + _str(11, file_name or "file")
    if file_mime:
        content += _str(12, file_mime)
    if file_size > 0:
        content += _int(13, file_size)
    put = _int(1, 3) + _msg(2, content) + _str(3, str(chat_id))
    if root_id:
        put += _str(4, str(root_id))
    if parent_id:
        put += _str(5, str(parent_id))
    put += _str(6, cid) + _int(7, 1) + _int(9, 1)
    return _int(2, 1) + _int(3, 5) + _msg(5, put) + _str(6, request_id)


# ------------------------------------------------------------------ Cookie / 配置 / 状态
def _resolve_tenant(config: dict | None = None) -> str:
    cfg = config or {}
    tenant = str(cfg.get("tenant") or "").strip()
    if tenant:
        return tenant
    try:
        from ..config import load_web_config
        return str(load_web_config().get("tenant") or "").strip()
    except Exception:
        return ""


def _origin_for(tenant: str) -> str:
    return f"https://{tenant}" if tenant else "https://open-dev.feishu.cn"


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _headers(tenant: str, request_id: str, *, cmd: int = 5, app_id: str = "161471") -> dict[str, str]:
    origin = _origin_for(tenant)
    return {
        "accept": "*/*",
        "content-type": "application/x-protobuf",
        "locale": "zh_CN",
        "origin": origin,
        "referer": f"{origin}/",
        "user-agent": DEFAULT_UA,
        "x-appid": app_id,
        "x-command": str(cmd),
        "x-command-version": "5.7.0",
        "x-lgw-os-type": "1",
        "x-lgw-terminal-type": "2",
        "x-request-id": request_id,
        "x-source": "web",
        "x-web-version": "3.9.32",
    }


def load_cookies(config: dict | None = None) -> dict[str, str]:
    config = config or {}
    path = config.get("cookies_path") or data_dir("web-cookies.json")
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
        return {str(c["name"]): str(c["value"]) for c in raw if isinstance(c, dict) and "name" in c}
    except Exception:
        return {}


def load_map() -> dict[str, Any]:
    try:
        with open(data_dir("webapi-chats.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_map(updates: dict[str, str]) -> None:
    if not updates:
        return
    current = load_map()
    changed = False
    for k, v in updates.items():
        if k and v and str(current.get(k) or "") != str(v):
            current[str(k)] = str(v)
            changed = True
    if not changed:
        return
    try:
        path = data_dir("webapi-chats.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(current, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _save_state(result: dict, chat_id: str = "") -> None:
    try:
        path = data_dir("webapi-state.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": time.time(),
                    "chat_id": chat_id,
                    "status": result.get("status"),
                    "detail": str(result.get("detail") or "")[:200],
                },
                fh,
                ensure_ascii=False,
            )
    except Exception:
        pass


def load_state() -> dict[str, Any]:
    try:
        with open(data_dir("webapi-state.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def numeric_chat_id(chat_id: str, name: str = "") -> str:
    """支持直接传入 19 位数字 chatId，或通过 webapi-chats.json 映射 oc_xxx / 会话名。"""
    cid = str(chat_id or "").strip()
    if cid.isdigit():
        return cid
    mapping = load_map()
    item = mapping.get(cid) or (mapping.get(name) if name else None)
    if isinstance(item, dict):
        return str(item.get("id") or "")
    return str(item or "")


def record_sent_msg_id(msg_id: str) -> None:
    mid = str(msg_id or "").strip()
    if not mid or mid.startswith("-"):
        return
    now = time.time()
    with _SENT_LOCK:
        _SENT_MSG_IDS[mid] = now
        if len(_SENT_MSG_IDS) > 500:
            cutoff = now - 600
            for k, ts in list(_SENT_MSG_IDS.items()):
                if ts < cutoff:
                    _SENT_MSG_IDS.pop(k, None)


def _echo_path() -> str:
    return data_dir("outbound_echo.json")


def record_outbound_echo(chat_id: str, text: str, msg_id: str = "") -> None:
    """跨进程/跨通道出站回显台账：防止通道 3（个人号）发出的消息被通道 1（Bot）当成新入站消息喂给 Agent。"""
    norm = (text or "").strip()
    if not norm and not msg_id:
        return
    now = time.time()
    cid = str(chat_id or "").strip()
    num = numeric_chat_id(cid)
    cids = sorted({c for c in (cid, num) if c})
    path = _echo_path()
    with _SENT_LOCK:
        try:
            with open(path, encoding="utf-8") as fh:
                items = json.load(fh)
            if not isinstance(items, list):
                items = []
        except Exception:
            items = []
        items = [it for it in items if isinstance(it, dict) and now - float(it.get("ts") or 0) <= 60.0]
        items.append({"ts": now, "cids": cids, "text": norm[:300], "mid": str(msg_id or "")})
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(items[-100:], fh, ensure_ascii=False)
        except OSError:
            pass


def is_outbound_echo(chat_id: str, text: str, msg_id: str = "", *, ttl: float = 60.0) -> bool:
    """检查该消息是否为本插件刚经任意通道（通道 1/3）发出的出站回显。"""
    norm = (text or "").strip()[:300]
    mid = str(msg_id or "").strip()
    if mid and is_recently_sent_id(mid):
        return True
    cid = str(chat_id or "").strip()
    num = numeric_chat_id(cid)
    wanted = {c for c in (cid, num) if c}
    try:
        with open(_echo_path(), encoding="utf-8") as fh:
            items = json.load(fh)
        if not isinstance(items, list):
            return False
    except Exception:
        return False
    now = time.time()
    for it in reversed(items):
        if not isinstance(it, dict):
            continue
        if now - float(it.get("ts") or 0) > ttl:
            continue
        if mid and it.get("mid") and str(it.get("mid")) == mid:
            return True
        if norm and str(it.get("text") or "") == norm:
            cids = set(it.get("cids") or [])
            if not wanted or not cids or (wanted & cids):
                return True
    return False


def is_recently_sent_id(msg_id: str) -> bool:
    mid = str(msg_id or "").strip()
    if not mid:
        return False
    now = time.time()
    with _SENT_LOCK:
        ts = _SENT_MSG_IDS.get(mid)
        if ts is None:
            return False
        if now - ts > 600:
            _SENT_MSG_IDS.pop(mid, None)
            return False
        return True


def status() -> dict[str, Any]:
    cookies = load_cookies({})
    mapping = load_map()
    now = time.time()
    while _SENT and now - _SENT[0] > 60:
        _SENT.popleft()
    has_session = bool(cookies.get("session"))
    return {
        "ready": has_session,
        "cookies": len(cookies),
        "chats": len(mapping),
        "user_id": _SELF_USER_CACHE.get("id") or "",
        "user_name": _SELF_USER_CACHE.get("name") or "",
        "rate_limit": RATE_LIMIT,
        "sent_last_min": len(_SENT),
        "last": load_state(),
    }


def _check_rate_limit(config: dict) -> str:
    limit = int(config.get("api_rate_limit") or RATE_LIMIT)
    now = time.time()
    while _SENT and now - _SENT[0] > 60:
        _SENT.popleft()
    if len(_SENT) >= limit:
        return f"webapi: 触发限流（{limit}/分钟）"
    return ""


# ------------------------------------------------------------------ 认证与网关基础调用
def get_ticket(config: dict | None = None) -> tuple[str, str]:
    """返回 (ticket, device_id)；失效时抛 RuntimeError。"""
    cookies = load_cookies(config)
    if not cookies.get("session"):
        raise RuntimeError("webapi: 缺少登录 Cookie（session）")
    did = cookies.get("passport_web_did") or ""
    url = f"{TICKET_URL}?{urllib.parse.urlencode({'local_device_id': did})}"
    req = urllib.request.Request(url, headers={"user-agent": DEFAULT_UA, "Cookie": _cookie_header(cookies)})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    ticket = str(data.get("ticket") or "").strip()
    if not ticket:
        raise RuntimeError(f"webapi: 获取 frontier_ticket 失败（Cookie 可能已过期）：{data}")
    return ticket, str(data.get("device_id") or did)


def get_web_user(config: dict | None = None, *, force: bool = False) -> dict[str, str]:
    """查询当前 Cookie 登录的个人账号 ID 与真实显示名（优先 i18n zh_cn，缓存 10 分钟）。"""
    now = time.time()
    if not force and _SELF_USER_CACHE.get("id") and (now - float(_SELF_USER_CACHE.get("ts") or 0)) < 600:
        return {
            "id": str(_SELF_USER_CACHE.get("id") or ""),
            "name": str(_SELF_USER_CACHE.get("name") or ""),
            "raw_name": str(_SELF_USER_CACHE.get("raw_name") or ""),
        }
    cookies = load_cookies(config)
    if not cookies.get("session"):
        return {"id": "", "name": "", "raw_name": ""}
    tenant = _resolve_tenant(config)
    origin = _origin_for(tenant)
    url = f"{USER_INFO_URL}?app_id=12&_t={int(now * 1000)}"
    hdr = {
        "user-agent": DEFAULT_UA,
        "x-app-id": "12",
        "x-api-version": "1.0.8",
        "x-csrf-token": cookies.get("swp_csrf_token", ""),
        "x-device-info": "platform=websdk",
        "x-lgw-os-type": "1",
        "x-lgw-terminal-type": "2",
        "origin": origin,
        "referer": f"{origin}/",
        "Cookie": _cookie_header(cookies),
    }
    try:
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        user = (data.get("data") or {}).get("user") or {}
        uid = str(user.get("id") or "").strip()
        raw_name = str(user.get("name") or "").strip()
        i18n = user.get("i18n_names") if isinstance(user.get("i18n_names"), dict) else {}
        name = str(i18n.get("zh_cn") or i18n.get("en_us") or raw_name).strip()
        if uid:
            _SELF_USER_CACHE.update({"ts": now, "id": uid, "name": name, "raw_name": raw_name})
        return {"id": uid, "name": name, "raw_name": raw_name}
    except Exception:
        return {
            "id": str(_SELF_USER_CACHE.get("id") or ""),
            "name": str(_SELF_USER_CACHE.get("name") or ""),
            "raw_name": str(_SELF_USER_CACHE.get("raw_name") or ""),
        }


def fetch_app_meta(config: dict | None = None, *, force: bool = False) -> tuple[str, str]:
    """从飞书网页抓取 WebSocket 握手所需的 (app_key, tea_app_id)，缓存 1 小时。"""
    now = time.time()
    if not force and _APP_META_CACHE.get("app_key") and (now - float(_APP_META_CACHE.get("ts") or 0)) < 3600:
        return str(_APP_META_CACHE["app_key"]), str(_APP_META_CACHE["tea_app_id"])
    cookies = load_cookies(config)
    if not cookies.get("session"):
        return "", "161471"
    tenant = _resolve_tenant(config)
    candidates = [f"https://{tenant}/next/messenger/"] if tenant else []
    candidates.append("https://open-dev.feishu.cn/messenger/")
    app_key = ""
    tea_app_id = "161471"
    for page_url in candidates:
        try:
            req = urllib.request.Request(page_url, headers={"user-agent": DEFAULT_UA, "Cookie": _cookie_header(cookies)})
            with urllib.request.urlopen(req, timeout=15) as resp:
                html = resp.read().decode("utf-8", "ignore")
            m = re.findall(r'appKey:\s*"([^"]+)"', html)
            if m:
                app_key = m[0]
            m2 = re.search(r'teaAppId["\']?\s*:\s*["\']?(\d+)', html)
            if m2:
                tea_app_id = m2.group(1)
            if app_key:
                break
        except Exception:
            continue
    if app_key:
        _APP_META_CACHE.update({"ts": now, "app_key": app_key, "tea_app_id": tea_app_id})
    return app_key, tea_app_id


def gateway_call(cmd: int, payload: bytes, config: dict | None = None, *, timeout: int = 15) -> tuple[int, bytes]:
    """向 /im/gateway/ 发送任意命令，返回 (packet_status, response_payload_bytes)。"""
    cookies = load_cookies(config)
    if not cookies.get("session"):
        raise RuntimeError("webapi: 没有登录 Cookie")
    tenant = _resolve_tenant(config)
    rid = _rid()
    body = _int(2, 1) + _int(3, cmd) + _msg(5, payload) + _str(6, rid)
    app_id = str(_APP_META_CACHE.get("tea_app_id") or "161471")
    req = urllib.request.Request(GATEWAY, data=body, headers=_headers(tenant, rid, cmd=cmd, app_id=app_id), method="POST")
    req.add_header("Cookie", _cookie_header(cookies))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    pf = parse_pb(raw)
    return pb_int(pf, 4, 0), pb_bytes(pf, 5, b"")


# ------------------------------------------------------------------ 消息实体解码（统一供 WS 推送 & 历史拉取）
def _decode_rich_text(rt_bytes: bytes) -> tuple[str, list[str]]:
    """展开 RichText 为纯文本，并提取内嵌图片 key（如有）。"""
    rt = parse_pb(rt_bytes)
    inner = pb_str(rt, 2, "").strip()
    image_keys: list[str] = []
    # 如果 innerText 为空，尝试遍历 elements.dictionary(3 -> 1) 拼接文本
    els_bytes = pb_bytes(rt, 3)
    texts: list[str] = []
    if els_bytes:
        els = parse_pb(els_bytes)
        for entry_b in els.get(1) or []:
            if not isinstance(entry_b, bytes):
                continue
            ef = parse_pb(entry_b)
            el_b = pb_bytes(ef, 2)
            if not el_b:
                continue
            el = parse_pb(el_b)
            el_tag = pb_int(el, 1)
            prop_b = pb_bytes(el, 3)
            if el_tag in {1, 3} and prop_b:
                t = pb_str(parse_pb(prop_b), 1)
                if t:
                    texts.append(t)
            elif el_tag == 6 and prop_b:
                ap = parse_pb(prop_b)
                t = pb_str(ap, 2) or pb_str(ap, 1)
                if t:
                    texts.append(t)
            elif el_tag == 5 and prop_b:
                t = pb_str(parse_pb(prop_b), 2)
                if t:
                    texts.append(t)
            elif el_tag == 2 and prop_b:
                # IMG element
                pf = parse_pb(prop_b)
                for fn in (1, 2, 3, 4):
                    s = pb_str(pf, fn)
                    if s.startswith("img_"):
                        image_keys.append(s)
                        break
    final_text = inner or "".join(texts).strip()
    return final_text, image_keys


def _extract_image_key(content_bytes: bytes) -> str:
    ic = parse_pb(content_bytes)
    for fn in (2, 1):
        sub_b = pb_bytes(ic, fn)
        if not sub_b:
            continue
        sub = parse_pb(sub_b)
        for sk in (1, 2, 3, 4, 5):
            raw = pb_bytes(sub, sk)
            if not raw:
                continue
            s = raw.decode("utf-8", "ignore")
            if s.startswith("img_"):
                return s
            sub2 = parse_pb(raw)
            for sk2 in (1, 2, 3):
                s2 = pb_str(sub2, sk2)
                if s2.startswith("img_"):
                    return s2
    return ""


def decode_message_entity(msg_bytes: bytes, *, at_me: bool = False) -> dict[str, Any]:
    """解码 entities.Message protobuf 为标准化字典。"""
    m = parse_pb(msg_bytes)
    msg_id = pb_str(m, 1)
    msg_type = pb_int(m, 2)
    from_id = pb_str(m, 3)
    create_time = pb_int(m, 4)
    cbytes = pb_bytes(m, 5)
    status_val = pb_int(m, 6)
    from_type = pb_int(m, 7)
    root_id = pb_str(m, 8)
    parent_id = pb_str(m, 9)
    chat_id = pb_str(m, 10) or pb_str(m, 24)
    cid = pb_str(m, 12)
    position = pb_int(m, 13)
    thread_id = pb_str(m, 20)
    is_removed = bool(pb_int(m, 23))
    chat_type = pb_int(m, 46)
    at_user_ids = [str(x) for x in (m.get(64) or []) if isinstance(x, int)]

    text = ""
    attachments: list[dict[str, Any]] = []
    if cbytes:
        cf = parse_pb(cbytes)
        if msg_type == 4:  # TEXT
            text = pb_str(cf, 1)
            rt_b = pb_bytes(cf, 3)
            if rt_b:
                rt_text, img_keys = _decode_rich_text(rt_b)
                if rt_text:
                    text = rt_text
                for ik in img_keys:
                    attachments.append({"kind": "image", "file_key": ik, "name": f"{msg_id}.jpg"})
        elif msg_type == 2:  # POST
            title = pb_str(cf, 1)
            body_text = pb_str(cf, 2)
            rt_b = pb_bytes(cf, 6) or pb_bytes(cf, 16)
            img_keys: list[str] = []
            if rt_b:
                rt_text, img_keys = _decode_rich_text(rt_b)
                if rt_text:
                    body_text = rt_text
            text = f"{title}\n{body_text}".strip() if title and body_text else (title or body_text)
            for idx, ik in enumerate(img_keys, 1):
                attachments.append({"kind": "image", "file_key": ik, "name": f"{msg_id}_{idx}.jpg"})
        elif msg_type == 5:  # IMAGE
            ik = _extract_image_key(cbytes)
            if ik:
                attachments.append({"kind": "image", "file_key": ik, "name": f"{msg_id}.jpg"})
        elif msg_type == 3:  # FILE
            fk = pb_str(cf, 1)
            fname = pb_str(cf, 2) or f"{msg_id}.bin"
            fsize = pb_int(cf, 3)
            if fk:
                attachments.append({"kind": "file", "file_key": fk, "name": fname, "size": fsize})
        elif msg_type == 7:  # AUDIO
            ak = pb_str(cf, 1)
            if ak:
                attachments.append({"kind": "voice", "file_key": ak, "name": f"{msg_id}.opus"})
        elif msg_type == 15:  # MEDIA / VIDEO
            mk = pb_str(cf, 1)
            mname = pb_str(cf, 2) or f"{msg_id}.mp4"
            if mk:
                attachments.append({"kind": "video", "file_key": mk, "name": mname})
        elif msg_type == 10:  # STICKER
            sk = pb_str(cf, 1)
            if sk:
                attachments.append({"kind": "sticker", "file_key": sk, "name": f"{msg_id}.png"})
        elif msg_type == 14:  # CARD
            desc = pb_str(cf, 6)
            jcard = pb_str(cf, 20)
            title = ""
            if jcard:
                try:
                    parsed = json.loads(jcard)
                    title = str(((parsed.get("header") or {}).get("title") or {}).get("content") or "")
                except Exception:
                    pass
            text = f"[卡片] {title or desc}".strip()

    return {
        "msg_id": msg_id,
        "msg_type": msg_type,
        "msg_type_name": MSG_TYPE_NAMES.get(msg_type, str(msg_type)),
        "from_id": from_id,
        "from_type": from_type,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "is_group": chat_type in {2, 3},
        "create_time": create_time,
        "position": position,
        "root_id": root_id,
        "parent_id": parent_id,
        "thread_id": thread_id,
        "cid": cid,
        "deleted": is_removed or status_val == 2,
        "at_me": at_me,
        "at_user_ids": at_user_ids,
        "text": text.strip(),
        "attachments": attachments,
    }


# ------------------------------------------------------------------ 会话发现、历史、群成员与联系人
def discover_chats(config: dict | None = None, *, count: int = 50) -> list[dict[str, Any]]:
    """cmd=1000 PullFeedCards：自动发现当前个人账号所有会话（含数字 chatId、类型、名称、最新位点）。"""
    _, pl = gateway_call(1000, _int(1, 1) + _int(2, 1) + _int(4, count), config)
    rf = parse_pb(pl)
    chats: list[dict[str, Any]] = []
    oc_updates: dict[str, str] = {}
    now = time.time()
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        cid = pb_str(ef, 1)
        cmsg = parse_pb(pb_bytes(ef, 2))
        if not cid:
            continue
        info = {
            "id": cid,
            "type": pb_int(cmsg, 2),
            "kind": "group" if pb_int(cmsg, 2) in {2, 3} else "p2p",
            "name": pb_str(cmsg, 4),
            "last_position": pb_int(cmsg, 15),
            "member_count": pb_int(cmsg, 12) or pb_int(cmsg, 16),
            "open_chat_id": pb_str(cmsg, 134),
            "is_cross_tenant": bool(pb_int(cmsg, 41)),
        }
        _CHAT_CACHE[cid] = (now, info)
        if info["open_chat_id"]:
            oc_updates[info["open_chat_id"]] = cid
        chats.append(info)
    if oc_updates:
        save_map(oc_updates)
    return chats


def pull_chat_info(chat_id: str, config: dict | None = None, *, use_cache: bool = True) -> dict[str, Any]:
    """cmd=64 PullChatsByIds：查单个会话信息（名称、类型、最新消息 position、人数）。"""
    num = numeric_chat_id(chat_id)
    if not num:
        return {}
    now = time.time()
    cached = _CHAT_CACHE.get(num)
    if use_cache and cached and (now - cached[0]) < 120:
        return cached[1]
    _, pl = gateway_call(64, _str(1, num), config)
    rf = parse_pb(pl)
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        cmsg = parse_pb(pb_bytes(ef, 2))
        info = {
            "id": num,
            "type": pb_int(cmsg, 2),
            "kind": "group" if pb_int(cmsg, 2) in {2, 3} else "p2p",
            "name": pb_str(cmsg, 4),
            "last_position": pb_int(cmsg, 15),
            "member_count": pb_int(cmsg, 12) or pb_int(cmsg, 16),
            "open_chat_id": pb_str(cmsg, 134),
            "is_cross_tenant": bool(pb_int(cmsg, 41)),
        }
        _CHAT_CACHE[num] = (now, info)
        if info["open_chat_id"]:
            save_map({info["open_chat_id"]: num})
        return info
    return {}


def _chatter_i18n_name(ch: dict[int, list[Any]], locale: str = "zh_cn") -> str:
    """从 entities.Chatter 字段 18（internationalName map）提取指定语种的真实姓名。"""
    target = locale.lower()
    for entry_b in ch.get(18) or []:
        if not isinstance(entry_b, bytes):
            continue
        kv = parse_pb(entry_b)
        if pb_str(kv, 1).lower() == target:
            val = pb_str(kv, 2)
            if val:
                return val
    return ""


def pull_chatters_by_ids(chatter_ids: list[str], config: dict | None = None) -> dict[str, dict[str, Any]]:
    """cmd=46 PullChattersByIds：批量解析用户/机器人昵称与类型（5 分钟缓存）。"""
    now = time.time()
    out: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for uid in dict.fromkeys(str(x).strip() for x in chatter_ids if str(x).strip()):
        cached = _CHATTER_CACHE.get(uid)
        if cached and (now - cached[0]) < 300:
            out[uid] = cached[1]
        else:
            missing.append(uid)
    if not missing:
        return out
    req = b"".join(_str(1, uid) for uid in missing[:50])
    try:
        _, pl = gateway_call(46, req, config)
    except Exception:
        return out
    rf = parse_pb(pl)
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        ch = parse_pb(pb_bytes(ef, 2))
        uid = pb_str(ch, 1) or pb_str(ef, 1)
        if not uid:
            continue
        ctype = pb_int(ch, 9)
        info = {
            "id": uid,
            "name": pb_str(ch, 19) or _chatter_i18n_name(ch, "zh_cn") or pb_str(ch, 2) or pb_str(ch, 14) or uid[-6:],
            "raw_name": pb_str(ch, 2),
            "type": ctype,
            "is_bot": ctype == 2,
        }
        _CHATTER_CACHE[uid] = (now, info)
        out[uid] = info
    return out


def pull_chat_members(chat_id: str, config: dict | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """cmd=44 PullChatChatters：拉取群成员列表（供 @ 补全使用）。"""
    num = numeric_chat_id(chat_id)
    if not num:
        return []
    req = _str(1, num) + _int(2, 1) + _int(5, min(200, max(1, int(limit))))
    try:
        _, pl = gateway_call(44, req, config)
    except Exception:
        return []
    rf = parse_pb(pl)
    members: list[dict[str, Any]] = []
    now = time.time()
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        ch = parse_pb(pb_bytes(ef, 2))
        uid = pb_str(ch, 1) or pb_str(ef, 1)
        name = pb_str(ch, 19) or _chatter_i18n_name(ch, "zh_cn") or pb_str(ch, 2) or pb_str(ch, 14)
        if not uid:
            continue
        ctype = pb_int(ch, 9)
        info = {"id": uid, "name": name or uid[-6:], "type": ctype, "is_bot": ctype == 2}
        _CHATTER_CACHE[uid] = (now, info)
        members.append(info)
    return members


def pull_messages_by_ids(message_ids: list[str], config: dict | None = None) -> list[dict[str, Any]]:
    """cmd=8 PullMessagesByIds：按消息 ID 批量拉取消息详情（用于引用回复/补拉）。"""
    ids = [str(m).strip() for m in message_ids if str(m).strip()]
    if not ids:
        return []
    req = b"".join(_str(1, mid) for mid in ids[:30])
    try:
        _, pl = gateway_call(8, req, config)
    except Exception:
        return []
    rf = parse_pb(pl)
    out: list[dict[str, Any]] = []
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        mb = pb_bytes(ef, 2)
        if mb:
            out.append(decode_message_entity(mb))
    return out


def pull_packets_by_sids(sids: list[str], config: dict | None = None) -> list[tuple[int, bytes]]:
    """cmd=12001 PullPacketsBySids：补拉 PUSH_SID(6000) 推送包，返回 [(cmd, payload_bytes), ...]。"""
    clean = [str(s).strip() for s in sids if str(s).strip()]
    if not clean:
        return []
    req = b"".join(_str(1, s) for s in clean[:30])
    try:
        _, pl = gateway_call(12001, req, config)
    except Exception:
        return []
    rf = parse_pb(pl)
    packets: list[tuple[int, bytes]] = []
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        pb = pb_bytes(ef, 2)
        if not pb:
            continue
        pf = parse_pb(pb)
        packets.append((pb_int(pf, 3), pb_bytes(pf, 5)))
    return packets


def fetch_recent_messages(chat_id: str, limit: int = 20, config: dict | None = None) -> list[dict[str, Any]]:
    """cmd=64 + cmd=43：拉取会话最近 N 条消息并按时间正序格式化（零 lark-cli）。"""
    num = numeric_chat_id(chat_id)
    if not num:
        return []
    info = pull_chat_info(num, config, use_cache=False)
    last_pos = int(info.get("last_position") or 0)
    if last_pos <= 0:
        return []
    size = max(1, min(50, int(limit)))
    start_pos = max(1, last_pos - size + 1)
    req = _str(1, num) + b"".join(_int(2, p) for p in range(start_pos, last_pos + 1))
    try:
        _, pl = gateway_call(43, req, config)
    except Exception:
        return []
    rf = parse_pb(pl)
    msgs: list[dict[str, Any]] = []
    for entry_b in rf.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        mb = pb_bytes(ef, 2)
        if mb:
            msgs.append(decode_message_entity(mb))
    msgs.sort(key=lambda it: (int(it.get("position") or 0), int(it.get("create_time") or 0)))
    self_uid = get_web_user(config).get("id") or ""
    chatter_map = pull_chatters_by_ids([m["from_id"] for m in msgs if m.get("from_id")], config)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in msgs:
        if m.get("deleted"):
            continue
        mid = m.get("msg_id") or ""
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        text = m.get("text") or ""
        if not text and m.get("attachments"):
            kinds = [a.get("kind") or "file" for a in m["attachments"]]
            text = " ".join(f"[{k}]" for k in kinds)
        if not text:
            continue
        fid = m.get("from_id") or ""
        sender_name = (chatter_map.get(fid) or {}).get("name") or (fid[-6:] if fid else "未知")
        entries.append({
            "id": mid,
            "ts": int(m.get("create_time") or 0),
            "sender": sender_name,
            "sender_id": fid,
            "is_self": bool(self_uid and fid == self_uid),
            "line": f"{sender_name}: {text}",
            "text": text,
            "msg_type": m.get("msg_type_name") or "text",
        })
    return entries[-size:]


def has_recent_text(chat_id: str, text: str, *, limit: int = 8, config: dict | None = None) -> bool:
    needle = (text or "").strip()[:30]
    if not needle:
        return False
    for entry in fetch_recent_messages(chat_id, limit=limit, config=config):
        if needle in str(entry.get("text") or ""):
            return True
    return False


# ------------------------------------------------------------------ 媒体上传与下载（internal-api-lark-file）
def _file_post(path: str, data: bytes, content_type: str, config: dict | None = None,
               *, params: dict[str, Any] | None = None, timeout: int = 120) -> bytes:
    cookies = load_cookies(config)
    if not cookies.get("session"):
        raise RuntimeError("webapi: 没有登录 Cookie")
    tenant = _resolve_tenant(config)
    origin = _origin_for(tenant)
    url = f"{FILE_HOST}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    hdr = {
        "origin": origin,
        "referer": f"{origin}/",
        "user-agent": DEFAULT_UA,
        "content-type": content_type,
        "Cookie": _cookie_header(cookies),
    }
    req = urllib.request.Request(url, data=data, headers=hdr, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"webapi upload {path}: HTTP {resp.status}")
        return resp.read()


def upload_image(path: str, config: dict | None = None) -> str:
    """上传本地图片到飞书文件主机，返回 Web 侧 image_key。"""
    if not path or not os.path.exists(path):
        raise RuntimeError(f"图片不存在：{path}")
    raw = open(path, "rb").read()
    if not raw or len(raw) > MAX_UPLOAD_BYTES:
        raise RuntimeError("图片为空或超过 100MB 上限")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    fname = os.path.basename(path)
    boundary = f"----SugarWebApi{_rid()}"
    part_head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{fname}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    body = part_head + raw + f"\r\n--{boundary}--\r\n".encode("utf-8")
    resp_bytes = _file_post("/api/image", body, f"multipart/form-data; boundary={boundary}", config)
    key = pb_str(parse_pb(resp_bytes), 1)
    if not _KEY_RE.fullmatch(key):
        raise RuntimeError("webapi: 上传图片响应中无有效 image_key")
    return key


def upload_file(path: str, config: dict | None = None) -> dict[str, Any]:
    """分块上传本地文件到飞书文件主机，返回 {'key', 'name', 'size', 'mime'}。"""
    if not path or not os.path.exists(path):
        raise RuntimeError(f"文件不存在：{path}")
    size = os.path.getsize(path)
    if size <= 0 or size > MAX_UPLOAD_BYTES:
        raise RuntimeError("文件为空或超过 100MB 上限")
    name = os.path.basename(path)
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    create_req = _int(3, 1) + _str(5, name) + _int(6, size)
    created = parse_pb(_file_post("/upload/create", create_req, "application/x-protobuf", config))
    upload_id = pb_str(created, 1)
    if not _KEY_RE.fullmatch(upload_id):
        raise RuntimeError("webapi: 创建文件上传失败，无 uploadId")
    part_entries: list[bytes] = []
    with open(path, "rb") as fh:
        part_id = 0
        while True:
            chunk = fh.read(UPLOAD_PART_SIZE)
            if not chunk:
                break
            part_id += 1
            part_resp = parse_pb(
                _file_post(
                    "/upload/part",
                    chunk,
                    "application/octet-stream",
                    config,
                    params={"upload_id": upload_id, "part_id": part_id},
                )
            )
            crc = zlib.crc32(chunk)
            if pb_int(part_resp, 1) != part_id or pb_int(part_resp, 2) != crc:
                raise RuntimeError(f"webapi: 第 {part_id} 块上传校验不一致")
            part_entries.append(_msg(3, _int(1, part_id) + _int(2, crc)))
    complete_req = (
        _str(1, upload_id)
        + _int(2, 1)
        + b"".join(part_entries)
        + _str(4, name)
        + _str(5, mime)
    )
    comp_resp = parse_pb(_file_post("/upload/complete", complete_req, "application/x-protobuf", config))
    code = pb_int(comp_resp, 1, 0)
    if code != 0:
        raise RuntimeError(f"webapi: 完成文件上传失败 code={code}")
    return {"key": upload_id, "name": name, "size": size, "mime": mime}


def _pick_download_target(dest_dir: str, safe_name: str, *, allow_reuse: bool = False) -> str:
    """保留原始文件名落盘；若同名文件已存在且不可直接复用，按「名称 (2).ext」顺延，不加数字消息 ID 前缀。"""
    base_target = os.path.join(dest_dir, safe_name)
    if allow_reuse or not os.path.exists(base_target):
        return base_target
    stem, ext = os.path.splitext(safe_name)
    for idx in range(2, 1000):
        cand = os.path.join(dest_dir, f"{stem} ({idx}){ext}")
        if not os.path.exists(cand):
            return cand
    return os.path.join(dest_dir, f"{stem}_{int(time.time())}{ext}")


def find_message_by_file_key(
    chat_id: str,
    file_key: str,
    *,
    limit: int = 60,
    config: dict | None = None,
) -> dict[str, Any]:
    """在通道 3 最近消息里按 file_key / image_key 反查所属 message_id 与附件元数据。"""
    num = numeric_chat_id(chat_id)
    if not num or not file_key:
        return {}
    info = pull_chat_info(num, config, use_cache=False)
    last_pos = int(info.get("last_position") or 0)
    if last_pos <= 0:
        return {}
    size = max(1, min(80, int(limit)))
    start_pos = max(1, last_pos - size + 1)
    req = _str(1, num) + b"".join(_int(2, p) for p in range(start_pos, last_pos + 1))
    try:
        _, pl = gateway_call(43, req, config)
    except Exception:
        return {}
    rf = parse_pb(pl)
    for entry_b in reversed(rf.get(1) or []):
        if not isinstance(entry_b, bytes):
            continue
        ef = parse_pb(entry_b)
        mb = pb_bytes(ef, 2)
        if not mb:
            continue
        m = decode_message_entity(mb)
        for att in m.get("attachments") or []:
            if str(att.get("file_key") or "") == file_key:
                return {
                    "message_id": str(m.get("msg_id") or ""),
                    "chat_id": num,
                    "file_key": file_key,
                    "file_name": str(att.get("name") or ""),
                    "kind": str(att.get("kind") or "file"),
                    "size": int(att.get("size") or 0),
                }
    return {}


def download_resource(
    message_id: str,
    file_key: str,
    chat_id: str,
    *,
    kind: str = "file",
    file_name: str = "",
    target_dir: str = "",
    config: dict | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> str:
    """用登录 Cookie 从飞书文件主机下载消息中的图片或文件到本地目录。"""
    if not message_id or not file_key:
        return ""
    cookies = load_cookies(config)
    if not cookies.get("session"):
        raise RuntimeError("webapi: 缺少 Cookie，无法下载附件")
    limit = int(max_bytes) if int(max_bytes or 0) > 0 else MAX_DOWNLOAD_BYTES
    num = numeric_chat_id(chat_id) or str(chat_id)
    url = f"{FILE_HOST}/download/messages/{message_id}/keys/{file_key}?chat_id={urllib.parse.quote(num)}"
    dest_dir = target_dir or data_dir("inbound")
    os.makedirs(dest_dir, exist_ok=True)
    raw_name = (file_name or "").strip()
    is_generated_name = not raw_name or raw_name.startswith(f"{message_id}.")
    if not raw_name:
        ext = {"image": ".jpg", "voice": ".opus", "video": ".mp4"}.get(kind, ".bin")
        raw_name = f"{message_id}{ext}"
    safe = "".join(ch for ch in raw_name if ch not in '\\/:*?"<>|').strip()[:120] or f"{message_id}.bin"
    base_target = os.path.join(dest_dir, safe)
    if is_generated_name and os.path.exists(base_target) and os.path.getsize(base_target) > 0:
        return base_target
    from ....file_dedupe import commit_temp_file

    req = urllib.request.Request(url, headers={"user-agent": DEFAULT_UA, "Cookie": _cookie_header(cookies)})
    total = 0
    tmp_target = os.path.join(dest_dir, f".{uuid.uuid4().hex}.part")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > limit:
                raise RuntimeError(
                    f"webapi: 附件体积 {round(int(cl) / (1024 * 1024), 1)}MB 超过 {limit // (1024 * 1024)}MB 限制"
                )
            with open(tmp_target, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise RuntimeError(f"webapi: 附件超过 {limit // (1024 * 1024)}MB 下载上限")
                    fh.write(chunk)
        if total <= 0:
            return ""
        return commit_temp_file(tmp_target, dest_dir, safe, allow_reuse=is_generated_name)
    finally:
        if os.path.exists(tmp_target):
            try:
                os.unlink(tmp_target)
            except OSError:
                pass


# ------------------------------------------------------------------ 出站发送与 Reaction
def _decode_put_message_id(packet_raw: bytes) -> str:
    pf = parse_pb(packet_raw)
    pl = pb_bytes(pf, 5)
    if not pl:
        return ""
    resp = parse_pb(pl)
    msg_b = pb_bytes(resp, 1)
    if not msg_b:
        return ""
    mid = pb_str(parse_pb(msg_b), 1)
    return "" if (not mid or mid.startswith("-")) else mid


def _post_packet(body: bytes, tenant: str, request_id: str, cookies: dict[str, str],
                 echo_probe: bytes, chat_id: str, *, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(GATEWAY, data=body, headers=_headers(tenant, request_id, cmd=5), method="POST")
    req.add_header("Cookie", _cookie_header(cookies))
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            msg_id = _decode_put_message_id(payload)
            echo_ok = resp.status == 200 and (bool(msg_id) or (bool(echo_probe) and echo_probe in payload))
            if msg_id:
                record_sent_msg_id(msg_id)
            result = {
                "status": "sent" if echo_ok else "unknown",
                "detail": f"webapi: http {resp.status}" + (f" msg_id={msg_id}" if msg_id else ""),
                "echo": echo_ok,
                "message_id": msg_id,
                "elapsed": round(time.time() - started, 2),
            }
            if echo_ok:
                _SENT.append(time.time())
            _save_state(result, chat_id)
            return result
    except Exception as exc:
        result = {"status": "failed", "detail": f"webapi: {exc}"}
        _save_state(result, chat_id)
        return result


def send_text(chat_id: str, text: str, name: str = "", config: dict | None = None,
              *, root_id: str = "", parent_id: str = "") -> dict[str, Any]:
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        result = {"status": "failed", "detail": limited}
        _save_state(result, chat_id)
        return result
    tenant = _resolve_tenant(config)
    if not tenant and not str(chat_id).isdigit():
        return {"status": "failed", "detail": "webapi: 未配置租户域名"}
    numeric = numeric_chat_id(chat_id, name)
    if not numeric:
        result = {"status": "failed", "detail": "webapi: 没有数字 chatId 映射"}
        _save_state(result, chat_id)
        return result
    cookies = load_cookies(config)
    if not cookies.get("session"):
        result = {"status": "failed", "detail": "webapi: 没有登录 Cookie"}
        _save_state(result, chat_id)
        return result
    request_id = _rid()
    _, plain_text = markdown_to_richtext(text)
    # 发送前先登记跨通道出站回显（同时登记原文与渲染后纯文本，确保毫秒级推送去重）
    record_outbound_echo(chat_id, plain_text or text)
    if plain_text and plain_text != text:
        record_outbound_echo(chat_id, text)
    body = build_text_packet(text, numeric, request_id, root_id=root_id, parent_id=parent_id)
    probe = (plain_text or text)[:40].encode("utf-8")
    res = _post_packet(body, tenant, request_id, cookies, probe, chat_id)
    if res.get("message_id"):
        record_outbound_echo(chat_id, plain_text or text, str(res["message_id"]))
    return res


def send_post(chat_id: str, text: str, name: str = "", config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        return {"status": "failed", "detail": limited}
    tenant = _resolve_tenant(config)
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not numeric or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少映射/Cookie"}
    request_id = _rid()
    record_outbound_echo(chat_id, text)
    body = build_post_packet(text, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, text.encode("utf-8"), chat_id)


def send_image(chat_id: str, path_or_key: str, name: str = "", config: dict | None = None,
               *, root_id: str = "", parent_id: str = "") -> dict[str, Any]:
    """发送图片（传入本地路径时自动先调 /api/image 上传换取 image_key，再走 cmd=5 type=5 发送）。"""
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        return {"status": "failed", "detail": limited}
    tenant = _resolve_tenant(config)
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not numeric or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少数字 chatId 或登录 Cookie"}
    key = str(path_or_key or "").strip()
    if not key:
        return {"status": "failed", "detail": "webapi: 缺少图片路径或 image_key"}
    if os.path.exists(key):
        try:
            key = upload_image(key, config)
        except Exception as exc:
            return {"status": "failed", "detail": f"webapi 上传图片失败: {exc}"}
    request_id = _rid()
    body = build_image_packet(key, numeric, request_id, root_id=root_id, parent_id=parent_id)
    return _post_packet(body, tenant, request_id, cookies, key.encode("utf-8"), chat_id, timeout=20)


def send_sticker(chat_id: str, file_key: str, name: str = "", config: dict | None = None) -> dict[str, Any]:
    config = config or {}
    tenant = _resolve_tenant(config)
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not numeric or not file_key or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少映射/file_key/Cookie"}
    request_id = _rid()
    body = build_sticker_packet(file_key, numeric, request_id)
    return _post_packet(body, tenant, request_id, cookies, file_key.encode("utf-8"), chat_id)


def send_file(chat_id: str, file_key: str, file_name: str, name: str = "",
              config: dict | None = None, *, path: str = "", file_size: int = 0,
              file_mime: str = "", root_id: str = "", parent_id: str = "") -> dict[str, Any]:
    """发送文件（若未提供 file_key 但给了本地 path，自动分块上传后通过 cmd=5 type=3 发送）。"""
    config = config or {}
    limited = _check_rate_limit(config)
    if limited:
        return {"status": "failed", "detail": limited}
    tenant = _resolve_tenant(config)
    numeric = numeric_chat_id(chat_id, name)
    cookies = load_cookies(config)
    if not numeric or not cookies.get("session"):
        return {"status": "failed", "detail": "webapi: 缺少数字 chatId 或登录 Cookie"}
    key = str(file_key or "").strip()
    fname = str(file_name or "").strip()
    fsize = int(file_size or 0)
    fmime = str(file_mime or "").strip()
    if not key and path and os.path.exists(path):
        try:
            uploaded = upload_file(path, config)
            key = uploaded["key"]
            fname = fname or uploaded["name"]
            fsize = fsize or int(uploaded["size"])
            fmime = fmime or uploaded["mime"]
        except Exception as exc:
            return {"status": "failed", "detail": f"webapi 上传文件失败: {exc}"}
    if not key:
        return {"status": "failed", "detail": "webapi: 缺少 file_key 或本地文件路径"}
    request_id = _rid()
    body = build_file_packet(
        key, fname or "file", numeric, request_id,
        file_size=fsize, file_mime=fmime, root_id=root_id, parent_id=parent_id,
    )
    return _post_packet(body, tenant, request_id, cookies, key.encode("utf-8"), chat_id, timeout=20)


def format_card_as_text(card: dict[str, Any]) -> str:
    """将交互卡片（Ask / 审批）优雅降级为编号纯文本，便于 User 模式直接回复序号选择。"""
    title = str(card.get("title") or "请确认").strip()
    sections = card.get("sections") or [{"body": card.get("body"), "options": card.get("options") or []}]
    lines = [f"【{title}】"]
    multi = len(sections) > 1
    for idx, sec in enumerate(sections, 1):
        body = str(sec.get("body") or "").strip()
        if body:
            lines.append(body)
        opts = sec.get("options") or []
        for o_idx, opt in enumerate(opts, 1):
            label = str(opt.get("label") or opt.get("value") or o_idx).strip()
            val = str(opt.get("value") or o_idx).strip()
            prefix = f"{val}" if multi else f"{o_idx}"
            lines.append(f"  {prefix}. {label}")
    if multi:
        lines.append("（请依次回复每题选项编号，例如 q1:1）")
    else:
        lines.append("（直接回复序号即可选择）")
    return "\n".join(lines)


def send_card_text(chat_id: str, card: dict[str, Any], name: str = "", config: dict | None = None) -> dict[str, Any]:
    return send_text(chat_id, format_card_as_text(card), name, config)


def add_reaction(message_id: str, reaction_type: str = "OK", config: dict | None = None) -> bool:
    """cmd=25 PutReactionRequest：个人号表情回应。"""
    mid = str(message_id or "").strip()
    if not mid:
        return False
    try:
        st, _ = gateway_call(25, _str(1, mid) + _str(2, reaction_type), config, timeout=8)
        return st == 0
    except Exception:
        return False
