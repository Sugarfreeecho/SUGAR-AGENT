"""飞书 Bot OpenAPI 轻量直连客户端（纯标准库，~150ms 响应，免起 6 秒 lark-cli 子进程）。

覆盖已验证权限的 Bot 端能力：
  * 1.1  GET  /open-apis/bot/v3/info                              机器人真实显示名
  * 4.1  GET  /open-apis/im/v1/messages                           会话历史正序/倒序拉取
  * 4.2  GET  /open-apis/im/v1/messages?page_token=...            历史锚点续翻（最多 20 页）
  * 11.2 GET  /open-apis/im/v1/messages/:message_id               单条消息 / 引用原文 / 合并转发展开
  * 15.x GET  /open-apis/im/v1/messages/:id/resources/:file_key   按需下载图片/文件（1/3/9s 重试，200MB 上限）
  * 11.1 POST /open-apis/im/v1/images | files + im/v1/messages    Bot 上传并发送原生图片/文件
  * 5.1  GET  /open-apis/contact/v3/users/:open_id                发送者基础/组织字段（有则补，缺则留空不编造）
"""
from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from ...channels.feishu import FeishuSettings

BASE_URL = "https://open.feishu.cn/open-apis"
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024  # 15.6 单文件上限 200MB
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff"})
RETRY_BACKOFF = (1.0, 3.0, 9.0)  # 15.5 下载失败 1/3/9s 退避

_lock = threading.Lock()
_token_cache: dict[str, tuple[str, float]] = {}  # app_id -> (token, expires_at)
_bot_info_cache: dict[str, tuple[dict[str, Any], float]] = {}


def _credentials() -> tuple[str, str]:
    settings = FeishuSettings.from_env()
    return settings.app_id, settings.app_secret


def tenant_token(app_id: str = "", app_secret: str = "") -> str:
    if not app_id or not app_secret:
        app_id, app_secret = _credentials()
    if not app_id or not app_secret:
        return ""
    now = time.time()
    with _lock:
        cached = _token_cache.get(app_id)
        if cached and cached[1] - 300 > now:
            return cached[0]
    req = urllib.request.Request(
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tok = str(data.get("tenant_access_token") or "")
    expire = int(data.get("expire") or 7200)
    if tok:
        with _lock:
            _token_cache[app_id] = (tok, now + expire)
    return tok


def _api_json(method: str, path: str, *, query: dict[str, Any] | None = None,
              body: dict[str, Any] | None = None, timeout: float = 12.0) -> dict[str, Any]:
    tok = tenant_token()
    if not tok:
        return {"code": -1, "msg": "未配置飞书应用凭据"}
    url = f"{BASE_URL}{path}"
    if query:
        qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None and v != ""})
        if qs:
            url = f"{url}?{qs}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {tok}"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except ValueError:
            return {"code": exc.code, "msg": raw[:300]}
    except Exception as exc:
        return {"code": -1, "msg": str(exc)}


def get_bot_info(*, ttl: float = 600.0) -> dict[str, Any]:
    """1.1 拉取机器人真实界面显示名（带缓存）。"""
    app_id, _ = _credentials()
    if not app_id:
        return {}
    now = time.time()
    with _lock:
        cached = _bot_info_cache.get(app_id)
        if cached and now - cached[1] < ttl:
            return dict(cached[0])
    data = _api_json("GET", "/bot/v3/info", timeout=8.0)
    bot = data.get("bot") if isinstance(data.get("bot"), dict) else {}
    if data.get("code") == 0 and bot:
        with _lock:
            _bot_info_cache[app_id] = (dict(bot), now)
        return dict(bot)
    return {}


def list_messages(
    chat_id: str,
    *,
    page_size: int = 20,
    page_token: str = "",
    sort_type: str = "ByCreateTimeDesc",
) -> dict[str, Any]:
    """4.1 / 4.2 分页拉取飞书会话消息（Bot OpenAPI 直连）。"""
    if not chat_id:
        return {"ok": False, "items": [], "page_token": "", "has_more": False, "error": "缺少 chat_id"}
    size = max(1, min(50, int(page_size)))
    data = _api_json(
        "GET",
        "/im/v1/messages",
        query={
            "container_id_type": "chat",
            "container_id": chat_id,
            "page_size": size,
            "page_token": page_token or None,
            "sort_type": sort_type,
        },
        timeout=12.0,
    )
    if data.get("code") != 0:
        return {
            "ok": False,
            "items": [],
            "page_token": "",
            "has_more": False,
            "code": data.get("code"),
            "error": str(data.get("msg") or "拉取消息失败"),
        }
    inner = data.get("data") or {}
    return {
        "ok": True,
        "items": list(inner.get("items") or []),
        "page_token": str(inner.get("page_token") or ""),
        "has_more": bool(inner.get("has_more")),
    }


def get_message_items(message_id: str) -> list[dict[str, Any]]:
    """11.2 / 11.1 #8 拉取单条消息（或合并转发的全部子消息）。"""
    if not message_id:
        return []
    data = _api_json("GET", f"/im/v1/messages/{urllib.parse.quote(message_id)}", timeout=10.0)
    if data.get("code") != 0:
        return []
    return list((data.get("data") or {}).get("items") or [])


def extract_message_text(item: dict[str, Any]) -> str:
    """把飞书 im/v1/messages 条目提取为可读纯文本（支持 text / post / interactive / image / file / audio）。"""
    msg_type = str(item.get("msg_type") or "text")
    raw = str(((item.get("body") or {}).get("content")) or "").strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    if msg_type == "text":
        return str(parsed.get("text") or "").strip()
    if msg_type == "post":
        parts: list[str] = []
        block = parsed.get("zh_cn") or parsed.get("en_us") or parsed
        if isinstance(block, dict):
            title = str(block.get("title") or "").strip()
            if title:
                parts.append(title)
            for row in block.get("content") or []:
                if not isinstance(row, list):
                    continue
                seg = []
                for cell in row:
                    if not isinstance(cell, dict):
                        continue
                    tag = cell.get("tag")
                    if tag in {"text", "a"} and cell.get("text"):
                        seg.append(str(cell["text"]))
                    elif tag == "at":
                        seg.append(f"@{cell.get('user_name') or cell.get('user_id') or ''}")
                    elif tag == "img":
                        seg.append(f"[图片:{cell.get('image_key') or ''}]")
                line = "".join(seg).strip()
                if line:
                    parts.append(line)
        return "\n".join(parts).strip()
    if msg_type == "interactive":
        title = str(parsed.get("title") or "").strip()
        return f"[卡片] {title}" if title else "[卡片消息]"
    if msg_type == "image":
        return f"[图片:{parsed.get('image_key') or ''}]"
    if msg_type == "file":
        fname = str(parsed.get("file_name") or "").strip()
        fkey = str(parsed.get("file_key") or "").strip()
        if fname and fkey:
            return f"[文件:{fname}，file_key={fkey}]"
        return f"[文件:{fname or fkey}]"
    if msg_type == "audio":
        return "[语音消息（暂不支持语音转文字）]"
    if msg_type == "media":
        fname = str(parsed.get("file_name") or "").strip()
        fkey = str(parsed.get("file_key") or "").strip()
        if fname and fkey:
            return f"[视频:{fname}，file_key={fkey}]"
        return f"[视频:{fname or fkey}]"
    if msg_type == "sticker":
        return "[表情包]"
    if msg_type == "merge_forward":
        return "[合并转发消息]"
    return str(parsed.get("text") or raw[:200] or f"[{msg_type}]").strip()


def extract_message_attachments(item: dict[str, Any]) -> list[dict[str, Any]]:
    """从单条 Bot OpenAPI 消息对象中提取结构化附件列表（image / file / media / post 内嵌图）。"""
    msg_type = str(item.get("msg_type") or "")
    mid = str(item.get("message_id") or "")
    raw = str((item.get("body") or {}).get("content") or "")
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        return []
    out: list[dict[str, Any]] = []
    if msg_type == "image" and parsed.get("image_key"):
        out.append({
            "kind": "image",
            "file_key": str(parsed["image_key"]),
            "name": f"{mid}.jpg" if mid else "image.jpg",
            "message_id": mid,
        })
    elif msg_type == "file" and parsed.get("file_key"):
        out.append({
            "kind": "file",
            "file_key": str(parsed["file_key"]),
            "name": str(parsed.get("file_name") or f"{mid}.bin"),
            "message_id": mid,
        })
    elif msg_type == "media" and parsed.get("file_key"):
        out.append({
            "kind": "video",
            "file_key": str(parsed["file_key"]),
            "name": str(parsed.get("file_name") or f"{mid}.mp4"),
            "message_id": mid,
        })
    elif msg_type == "audio" and parsed.get("file_key"):
        out.append({
            "kind": "voice",
            "file_key": str(parsed["file_key"]),
            "name": str(parsed.get("file_name") or f"{mid}.opus"),
            "message_id": mid,
        })
    elif msg_type == "post":
        block = parsed.get("zh_cn") or parsed.get("en_us") or parsed
        idx = 0
        if isinstance(block, dict):
            for row in block.get("content") or []:
                if not isinstance(row, list):
                    continue
                for cell in row:
                    if isinstance(cell, dict) and cell.get("tag") == "img" and cell.get("image_key"):
                        idx += 1
                        out.append({
                            "kind": "image",
                            "file_key": str(cell["image_key"]),
                            "name": f"post_{idx}.png",
                            "message_id": mid,
                        })
    return out


def get_quoted_message_detail(message_id: str) -> dict[str, Any]:
    """11.2 反查引用消息原文与结构化附件，供引用图片自动下载及引用文件元数据补全。"""
    items = get_message_items(message_id)
    if not items:
        return {"text": "", "attachments": []}
    item = items[0]
    sender = item.get("sender") or {}
    who = str(sender.get("sender_type") or "user")
    sid = str(sender.get("id") or "")
    label = "助手" if who == "app" else (sid[-8:] if sid else "对方")
    text = extract_message_text(item)
    if len(text) > 600:
        text = text[:600] + f"…（已省略 {len(text) - 600} 字）"
    atts = extract_message_attachments(item)
    return {
        "text": f"{label}：{text}" if text else "",
        "attachments": atts,
    }


def format_quoted_message(message_id: str) -> str:
    """11.2 反查引用消息原文，格式化为可读摘要。"""
    return str(get_quoted_message_detail(message_id).get("text") or "")


def find_message_by_file_key(chat_id: str, file_key: str, *, max_pages: int = 2) -> dict[str, Any]:
    """按 file_key / image_key 扫描会话最近消息，自动反查所属 message_id。"""
    if not chat_id or not file_key:
        return {}
    token = ""
    for _ in range(max(1, min(5, int(max_pages)))):
        page = list_messages(chat_id, page_size=50, page_token=token, sort_type="ByCreateTimeDesc")
        if not page.get("ok"):
            break
        for it in page.get("items") or []:
            raw = str((it.get("body") or {}).get("content") or "")
            if file_key not in raw:
                continue
            mid = str(it.get("message_id") or "")
            for att in extract_message_attachments(it):
                if att.get("file_key") == file_key:
                    return {
                        "message_id": mid,
                        "chat_id": chat_id,
                        "file_key": file_key,
                        "file_name": str(att.get("name") or ""),
                        "kind": str(att.get("kind") or "file"),
                    }
            return {
                "message_id": mid,
                "chat_id": chat_id,
                "file_key": file_key,
                "file_name": "",
                "kind": "image" if file_key.startswith("img_") else "file",
            }
        token = str(page.get("page_token") or "")
        if not token or not page.get("has_more"):
            break
    return {}


def format_merge_forward(message_id: str, *, max_items: int = 30) -> str:
    """11.1 #8 展开合并转发消息，按时间正序保留发送者与正文。"""
    items = get_message_items(message_id)
    if not items:
        return ""
    # 第 0 条通常是容器本身（msg_type=merge_forward），后面是子消息
    children = [it for it in items if str(it.get("msg_type") or "") != "merge_forward"]
    if not children:
        return ""
    children.sort(key=lambda it: int(it.get("create_time") or 0))
    lines: list[str] = ["[合并转发内容]"]
    for it in children[:max_items]:
        sender = it.get("sender") or {}
        who = "助手" if sender.get("sender_type") == "app" else str(sender.get("id") or "未知")[-8:]
        body = extract_message_text(it)
        if body:
            lines.append(f"- {who}: {body[:400]}")
    if len(children) > max_items:
        lines.append(f"（共 {len(children)} 条，已展示前 {max_items} 条）")
    return "\n".join(lines)


def get_user_profile(user_id: str) -> dict[str, Any]:
    """5.1 / 5.3 尽力拉取飞书通讯录用户画像（兼容 open_id 与 union_id）；无权限字段留空绝不编造。"""
    if not user_id:
        return {}
    if user_id.startswith("ou_"):
        id_type = "open_id"
    elif user_id.startswith("on_"):
        id_type = "union_id"
    else:
        return {}
    data = _api_json(
        "GET",
        f"/contact/v3/users/{urllib.parse.quote(user_id)}",
        query={"user_id_type": id_type},
        timeout=8.0,
    )
    if data.get("code") != 0:
        return {}
    user = (data.get("data") or {}).get("user") or {}
    profile: dict[str, Any] = {}
    for src, dst in (
        ("name", "name"),
        ("en_name", "en_name"),
        ("nickname", "nickname"),
        ("employee_no", "employee_no"),
        ("job_title", "job_title"),
        ("email", "email"),
        ("enterprise_email", "enterprise_email"),
        ("department_ids", "department_ids"),
    ):
        val = user.get(src)
        if val:
            profile[dst] = val
    return profile


def list_chats(*, page_size: int = 50) -> dict[str, Any]:
    """列出机器人当前加入的会话（GET /im/v1/chats）。"""
    size = max(1, min(100, int(page_size)))
    data = _api_json("GET", "/im/v1/chats", query={"page_size": size}, timeout=10.0)
    if data.get("code") != 0:
        return {"ok": False, "items": [], "error": f"[{data.get('code')}] {data.get('msg') or '拉取会话失败'}"}
    raw_items = (data.get("data") or {}).get("items") or []
    items = [
        {
            "chat_id": str(it.get("chat_id") or ""),
            "name": str(it.get("name") or ""),
            "description": str(it.get("description") or ""),
            "owner_id": str(it.get("owner_id") or ""),
            "external": bool(it.get("external")),
            "chat_status": str(it.get("chat_status") or ""),
        }
        for it in raw_items
        if isinstance(it, dict) and it.get("chat_id")
    ]
    return {"ok": True, "items": items, "has_more": bool((data.get("data") or {}).get("has_more"))}


def get_chat_info(chat_id: str) -> dict[str, Any]:
    """查询单个飞书会话/群详情（GET /im/v1/chats/:chat_id）。"""
    if not chat_id:
        return {"ok": False, "error": "缺少 chat_id"}
    data = _api_json("GET", f"/im/v1/chats/{urllib.parse.quote(chat_id)}", timeout=8.0)
    if data.get("code") != 0:
        return {"ok": False, "error": f"[{data.get('code')}] {data.get('msg') or '查询群信息失败'}"}
    d = data.get("data") or {}
    user_cnt = int(d.get("user_count") or 0)
    bot_cnt = int(d.get("bot_count") or 0)
    return {
        "ok": True,
        "chat_id": chat_id,
        "name": str(d.get("name") or ""),
        "description": str(d.get("description") or ""),
        "chat_mode": str(d.get("chat_mode") or ""),
        "chat_type": str(d.get("chat_type") or ""),
        "owner_id": str(d.get("owner_id") or ""),
        "user_count": user_cnt,
        "bot_count": bot_cnt,
        "member_count": user_cnt + bot_cnt,
        "external": bool(d.get("external")),
    }


def list_chat_members(chat_id: str, *, page_size: int = 100) -> dict[str, Any]:
    """查询指定飞书会话成员清单（GET /im/v1/chats/:chat_id/members）。"""
    if not chat_id:
        return {"ok": False, "members": [], "error": "缺少 chat_id"}
    size = max(1, min(100, int(page_size)))
    data = _api_json(
        "GET",
        f"/im/v1/chats/{urllib.parse.quote(chat_id)}/members",
        query={"member_id_type": "open_id", "page_size": size},
        timeout=10.0,
    )
    if data.get("code") != 0:
        return {"ok": False, "members": [], "error": f"[{data.get('code')}] {data.get('msg') or '查询成员失败'}"}
    raw_items = (data.get("data") or {}).get("items") or []
    members = [
        {
            "id": str(it.get("member_id") or ""),
            "name": str(it.get("name") or ""),
            "tenant_key": str(it.get("tenant_key") or ""),
        }
        for it in raw_items
        if isinstance(it, dict) and it.get("member_id")
    ]
    return {"ok": True, "members": members, "count": len(members)}


def download_resource(
    message_id: str,
    file_key: str,
    *,
    kind: str = "file",
    dest_path: str,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    retries: tuple[float, ...] = RETRY_BACKOFF,
    sleeper=time.sleep,
) -> dict[str, Any]:
    """15.1 / 15.5 / 15.6 Bot OpenAPI 直连下载附件（含 1/3/9s 退避与 200MB 上限）。"""
    if not message_id or not file_key:
        return {"ok": False, "error": "缺少 message_id 或 file_key"}
    res_type = "image" if str(kind).lower() == "image" else "file"
    url = (
        f"{BASE_URL}/im/v1/messages/{urllib.parse.quote(message_id)}"
        f"/resources/{urllib.parse.quote(file_key)}?type={res_type}"
    )
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    last_error = ""
    attempts = len(retries) + 1
    for idx in range(attempts):
        tok = tenant_token()
        if not tok:
            return {"ok": False, "error": "未配置飞书 Bot 凭据"}
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    return {
                        "ok": False,
                        "error": f"文件体积 {round(int(cl) / (1024 * 1024), 1)}MB 超过单文件上限 {max_bytes // (1024 * 1024)}MB",
                    }
                total = 0
                tmp_path = f"{dest_path}.part-{uuid.uuid4().hex[:6]}"
                try:
                    with open(tmp_path, "wb") as out:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > max_bytes:
                                out.close()
                                os.unlink(tmp_path)
                                return {
                                    "ok": False,
                                    "error": f"文件下载超过单文件上限 {max_bytes // (1024 * 1024)}MB，已中止",
                                }
                            out.write(chunk)
                    os.replace(tmp_path, dest_path)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                return {"ok": True, "path": dest_path, "bytes": total, "via": "bot_openapi"}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:240]
            last_error = f"HTTP {exc.code}: {body}"
            # 4xx 业务/权限错误不重试
            if 400 <= exc.code < 500 and exc.code != 429:
                return {"ok": False, "error": last_error}
        except Exception as exc:
            last_error = str(exc)
        if idx < len(retries):
            sleeper(retries[idx])
    return {"ok": False, "error": last_error or "下载失败"}


def _multipart_encode(fields: dict[str, str], file_field: str, filename: str, content: bytes) -> tuple[bytes, str]:
    boundary = f"----SugarBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
    )
    chunks.append(content)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def upload_and_send_attachment(chat_id: str, file_path: str, *, kind: str = "auto") -> dict[str, Any]:
    """11.1 #2/#4 / 10.5.6 通过 Bot OpenAPI 上传并发送原生图片或文件卡。"""
    if not chat_id or not file_path:
        return {"ok": False, "error": "chat_id 与 file_path 必填"}
    if not os.path.isfile(file_path):
        return {"ok": False, "error": f"文件不存在：{file_path}"}
    size = os.path.getsize(file_path)
    if size <= 0:
        return {"ok": False, "error": "不能发送空文件（0 字节）"}
    if size > 30 * 1024 * 1024:
        return {"ok": False, "error": f"文件 {round(size / (1024 * 1024), 1)}MB 超过飞书 Bot 上传上限（30MB）"}
    tok = tenant_token()
    if not tok:
        return {"ok": False, "error": "未配置飞书 Bot 凭据"}

    ext = os.path.splitext(file_path)[1].lower()
    effective = kind.lower() if kind and kind != "auto" else ("image" if ext in IMAGE_EXTS else "file")
    filename = os.path.basename(file_path)
    with open(file_path, "rb") as fh:
        raw = fh.read()

    if effective == "image":
        body, ctype = _multipart_encode({"image_type": "message"}, "image", filename, raw)
        upload_url = f"{BASE_URL}/im/v1/images"
    else:
        file_type_map = {".opus": "opus", ".mp4": "mp4", ".pdf": "pdf", ".doc": "doc",
                         ".docx": "doc", ".xls": "xls", ".xlsx": "xls", ".ppt": "ppt", ".pptx": "ppt"}
        ftype = file_type_map.get(ext, "stream")
        body, ctype = _multipart_encode({"file_type": ftype, "file_name": filename}, "file", filename, raw)
        upload_url = f"{BASE_URL}/im/v1/files"

    req = urllib.request.Request(
        upload_url,
        data=body,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": ctype},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            up = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"上传失败 HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:240]}"}
    except Exception as exc:
        return {"ok": False, "error": f"上传失败：{exc}"}

    if up.get("code") != 0:
        return {"ok": False, "error": f"上传失败 code={up.get('code')}: {up.get('msg')}"}

    up_data = up.get("data") or {}
    if effective == "image":
        key = str(up_data.get("image_key") or "")
        msg_type = "image"
        content = json.dumps({"image_key": key})
    else:
        key = str(up_data.get("file_key") or "")
        msg_type = "file"
        content = json.dumps({"file_key": key})
    if not key:
        return {"ok": False, "error": "上传成功但未返回 key"}

    sent = _api_json(
        "POST",
        "/im/v1/messages",
        query={"receive_id_type": "chat_id"},
        body={
            "receive_id": chat_id,
            "msg_type": msg_type,
            "content": content,
            "uuid": uuid.uuid4().hex,
        },
        timeout=20.0,
    )
    if sent.get("code") != 0:
        return {"ok": False, "error": f"发送失败 code={sent.get('code')}: {sent.get('msg')}"}
    msg_id = str((sent.get("data") or {}).get("message_id") or "")
    return {"ok": True, "kind": msg_type, "key": key, "message_id": msg_id, "bytes": size, "via": "bot_openapi"}
