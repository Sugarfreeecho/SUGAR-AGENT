"""飞书官方通道工作进程（通道 1 Bot 长连接 + 通道 2 User-CLI）。

纯官方通道职责（已彻底移除 web_sender 与 browser-use 桥调用）：
  * 入站：
      - Bot: lark-oapi WS (im.message.receive_v1 + card.action.trigger)
      - User: lark-cli 0.8s 分级轮询（热 3 会话全频 + 全量每 6 轮）+ 关键词发现
      - 文件策略（v2 15.1 + 视觉读图）：图片 ≤10MB 自动下载；普通文件/音视频仅登记元数据（按需下载）
      - 区分 @所有人 与 @本机器人，提取 mentions 与 quoted/replyTo
  * 出站：
      - 修复并行路由：按 chat_owner(to) 决定走 bot 还是 user-cli（不再只看全局模式）
      - 支持 text / post / media(image/file/sticker) / card(1.0)
      - 失败返回结构化 status(failed|retryable|unknown) + 精准错误码（230002/230027/230038），由上层 FeishuApp 统一降级
  * RPC：
      - type="react": 飞书原生消息表情回应（7.1 标签回执，随机候选池 + 判重）
      - type="download": 按需下载附件到指定目录（15.1/15.4，单文件上限 200MB）
      - type="rpc" method="chat_members": 查询本群成员列表（供 5.4 @ 补全缓存）
"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from sugar_assistant import identity as identity_mode  # noqa: E402
from sugar_assistant.apps.feishu.errors import is_retryable_error, parse_code  # noqa: E402
from sugar_assistant.channels.feishu import FeishuSettings, parse_event, split_reply  # noqa: E402
from sugar_assistant.paths import data_dir  # noqa: E402

MAX_REPLY_CHARS = int(os.getenv("FEISHU_MAX_REPLY_CHARS", "3000") or 3000)
INBOUND_DIR = os.path.join(data_dir(), "inbound")
AUTO_IMAGE_MAX_BYTES = 10 * 1024 * 1024     # 图片 ≤10MB 默认自动下载
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024      # 15.6 单文件上限 200MB

# 7.1 飞书官方支持的 Reaction emoji_type 候选池（随机挑选避免机械感）
REACTION_RECEIVED_POOL = ("OK", "THUMBSUP", "SMILE", "GET")
REACTION_DONE_POOL = ("DONE", "APPLAUSE", "JIAYI", "CHECKMARK")

_recent_sent: dict[tuple[str, str], float] = {}
_reacted_phases: set[tuple[str, str]] = set()
_owner_lock = threading.Lock()
_processed_mids: set[str] = set()
_card_clicks: dict[tuple[str, str, str], float] = {}


def _is_echo(chat_id: str, text: str) -> bool:
    now = time.time()
    for key, ts in list(_recent_sent.items()):
        if now - ts > 8:
            _recent_sent.pop(key, None)
    return _recent_sent.get((chat_id, (text or "").strip())) is not None


def _cli_path() -> str:
    cli = os.path.join(os.environ.get("APPDATA", ""), "npm", "lark-cli.cmd")
    return cli if os.path.exists(cli) else (shutil.which("lark-cli") or "")


def _cli_run(args: list[str], cwd: str | None = None, timeout: int = 60):
    cli = _cli_path()
    if not cli:
        raise RuntimeError("未找到 lark-cli")
    if cli.lower().endswith((".cmd", ".bat")):
        quoted = " ".join(f'"{a}"' if (" " in a or a.startswith("@")) else a for a in args)
        return subprocess.run(
            f'"{cli}" {quoted}', shell=True, capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace", cwd=cwd, stdin=subprocess.DEVNULL,
        )
    return subprocess.run(
        [cli, *args], capture_output=True, text=True, timeout=timeout,
        encoding="utf-8", errors="replace", cwd=cwd, stdin=subprocess.DEVNULL,
    )


def _cli_json(args: list[str], cwd: str | None = None, timeout: int = 60) -> dict:
    try:
        result = _cli_run(args, cwd=cwd, timeout=timeout)
    except Exception:
        return {}
    out = result.stdout or ""
    start = out.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(out[start:])
    except ValueError:
        return {}


def _self_open_id() -> str:
    data = _cli_json(["auth", "status", "--json"], timeout=15)
    return str(((data.get("identities") or {}).get("user") or {}).get("openId") or "")


def _discover_chats(keywords: list[str], limit: int = 40) -> list[str]:
    found: list[str] = []
    for word in keywords:
        data = _cli_json(["im", "+messages-search", "--as", "user", "--query", word], timeout=20)
        for item in ((data.get("data") or {}).get("messages") or []):
            chat = str(item.get("chat_id") or "")
            if chat and chat not in found:
                found.append(chat)
        if len(found) >= limit:
            break
    return found


def is_service_sender(sender: dict) -> bool:
    """服务号/应用（如账号安全中心）只读不触发。"""
    return str((sender or {}).get("sender_type") or "") == "app" or bool((sender or {}).get("is_agent"))


def _owner_path() -> str:
    return os.path.join(data_dir(), "chat-owner.json")


def chat_owner(chat_id: str) -> str:
    try:
        with open(_owner_path(), encoding="utf-8") as fh:
            return str((json.load(fh) or {}).get(chat_id) or "")
    except Exception:
        return ""


def claim_chat(chat_id: str, owner: str, force: bool = False) -> str:
    with _owner_lock:
        try:
            with open(_owner_path(), encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except Exception:
            data = {}
        current = str(data.get(chat_id) or "")
        if current and not force:
            return current
        data[chat_id] = owner
        try:
            os.makedirs(os.path.dirname(_owner_path()), exist_ok=True)
            with open(_owner_path(), "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass
        return owner


def effective_identity_for(chat_id: str) -> str:
    """并行模式修复：优先按会话归属（chat_owner）决定走 bot 还是 user，再退全局模式。"""
    owner = chat_owner(chat_id)
    if owner in {"bot", "user"}:
        return owner
    return identity_mode.current()


def mark_processed(message_id: str) -> bool:
    if not message_id:
        return False
    with _owner_lock:
        if message_id in _processed_mids:
            return False
        _processed_mids.add(message_id)
        if len(_processed_mids) > 2000:
            _processed_mids.clear()
        return True


def bot_chat_ids() -> list[str]:
    try:
        data = _cli_json(["im", "+chat-list", "--as", "bot", "--types", "p2p,group", "--page-size", "100"], timeout=15)
    except Exception:
        return []
    chats = (data.get("data") or {}).get("chats") or []
    return [str(c.get("chat_id")) for c in chats if c.get("chat_id")]


def prime_bot_chats() -> int:
    rows = bot_chat_ids()
    for chat in rows:
        claim_chat(chat, "bot", force=True)
    return len(rows)


def _poll_messages(chat_id: str, page_size: int = 10, as_identity: str = "user") -> list[dict]:
    params = {"container_id_type": "chat", "container_id": chat_id,
              "page_size": page_size, "sort_type": "ByCreateTimeDesc"}
    temp_dir = tempfile.gettempdir()
    name = f"sugar-poll-{chat_id[-8:]}.json"
    with open(os.path.join(temp_dir, name), "w", encoding="utf-8") as fh:
        fh.write(json.dumps(params, ensure_ascii=False))
    data = _cli_json(["api", "GET", "/open-apis/im/v1/messages", "--as", as_identity, "--params", f"@{name}"],
                     cwd=temp_dir, timeout=12)
    return list(((data.get("data") or {}).get("items") or []))


def _readback_text(chat_id: str, text: str, timeout: float = 8.0) -> bool:
    needle = (text or "").strip()
    if not needle:
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            for item in _poll_messages(chat_id, page_size=5):
                body = item.get("body") or {}
                try:
                    content = json.loads(body.get("content") or "{}")
                except ValueError:
                    continue
                if str(content.get("text") or "").strip() == needle:
                    return True
        except Exception:
            pass
        time.sleep(1.5)
    return False


def _send_as_user(chat_id: str, text: str) -> None:
    temp_dir = tempfile.gettempdir()
    with open(os.path.join(temp_dir, "sugar-user-send-params.json"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"receive_id_type": "chat_id"}, ensure_ascii=False))
    with open(os.path.join(temp_dir, "sugar-user-send-data.json"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"receive_id": chat_id, "msg_type": "text",
                             "content": json.dumps({"text": text}, ensure_ascii=False)}, ensure_ascii=False))
    result = _cli_run(["api", "POST", "/open-apis/im/v1/messages", "--as", "user",
                       "--params", "@sugar-user-send-params.json",
                       "--data", "@sugar-user-send-data.json"], cwd=temp_dir)
    _recent_sent[(chat_id, (text or "").strip())] = time.time()
    if result.returncode != 0 or '"ok": true' not in (result.stdout or ""):
        detail = (result.stdout or result.stderr or "")[:300]
        raise RuntimeError(f"账户主发送失败：{detail}")
    if not _readback_text(chat_id, text):
        raise RuntimeError("unknown: 发送接口返回成功，但回查未见该消息")


def _download_as_user(message_id: str, msg_type: str, file_key: str,
                      file_name: str = "", target_dir: str = "") -> str:
    if not file_key:
        return ""
    dest_dir = target_dir or INBOUND_DIR
    os.makedirs(dest_dir, exist_ok=True)
    stem = (file_name or "").strip() or f"{message_id}_{int(time.time())}"
    stem = "".join(ch for ch in stem if ch not in '\\/:*?"<>|')[:80]
    out = os.path.join(dest_dir, stem)
    result = _cli_run([
        "im", "+messages-resources-download", "--as", "user",
        "--message-id", message_id, "--file-key", file_key,
        "--type", "image" if msg_type == "image" else "file",
        "--output", out,
    ], timeout=120)
    if result.returncode != 0 or '"ok": true' not in (result.stdout or ""):
        detail = (result.stdout or result.stderr or "")[:200]
        raise RuntimeError(f"附件下载失败：{detail}")
    try:
        raw_out = (result.stdout or "").strip()
        data = json.loads(raw_out[raw_out.find("{"):])
        path = str(((data.get("data") or {}).get("path") or "")).strip()
    except Exception:
        path = ""
    if path and os.path.exists(path):
        return path
    candidates = [p for p in os.listdir(dest_dir) if p.startswith(stem)]
    return os.path.join(dest_dir, sorted(candidates)[-1]) if candidates else out


def sticker_payload(chat_id: str, file_key: str) -> dict:
    if not file_key:
        raise ValueError("缺少 sticker file_key")
    return {"receive_id": chat_id, "msg_type": "sticker", "content": json.dumps({"file_key": file_key})}


def remember_sticker(file_key: str) -> None:
    if not file_key:
        return
    path = os.path.join(data_dir(), "stickers.json")
    try:
        with open(path, encoding="utf-8") as fh:
            items = json.load(fh)
        if not isinstance(items, list):
            items = []
    except Exception:
        items = []
    if file_key in items:
        items.remove(file_key)
    items.insert(0, file_key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(items[:50], fh, ensure_ascii=False, indent=2)


def latest_sticker_key() -> str:
    path = os.path.join(data_dir(), "stickers.json")
    try:
        with open(path, encoding="utf-8") as fh:
            items = json.load(fh)
        return str(items[0]) if items else ""
    except Exception:
        return ""


def card_payload_10(card: dict) -> dict:
    """卡片 1.0 结构：header + elements（2.0 不支持 action 块）。"""
    sections = card.get("sections") or [{"body": card.get("body"), "options": card.get("options") or []}]
    elements: list[dict] = []
    for section in sections:
        elements.append({"tag": "markdown", "content": str(section.get("body") or "")})
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": str(opt.get("label") or opt.get("value"))},
                "type": "primary" if index == 0 else "default",
                "value": {"choice": str(opt.get("value"))},
            }
            for index, opt in enumerate(section.get("options") or [])
        ]
        if actions:
            elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": str(card.get("title") or "小Sugar助手")}},
        "elements": elements,
    }


def send_card_as_user(to: str, card: dict) -> None:
    payload = card_payload_10(card)
    temp_dir = tempfile.gettempdir()
    with open(os.path.join(temp_dir, "sugar-card-params.json"), "w", encoding="utf-8") as fh:
        json.dump({"receive_id_type": "chat_id"}, fh)
    with open(os.path.join(temp_dir, "sugar-card-data.json"), "w", encoding="utf-8") as fh:
        json.dump({"receive_id": to, "msg_type": "interactive",
                   "content": json.dumps(payload, ensure_ascii=False)}, fh, ensure_ascii=False)
    result = _cli_run(["api", "POST", "/open-apis/im/v1/messages", "--as", "user",
                       "--params", "@sugar-card-params.json",
                       "--data", "@sugar-card-data.json"], cwd=temp_dir)
    if result.returncode != 0 or '"ok": true' not in (result.stdout or ""):
        raise RuntimeError(f"卡片发送失败：{(result.stdout or result.stderr or '')[:200]}")


def send_sticker_as_user(chat_id: str, file_key: str = "") -> None:
    file_key = file_key or latest_sticker_key()
    body = sticker_payload(chat_id, file_key)
    temp_dir = tempfile.gettempdir()
    with open(os.path.join(temp_dir, "sugar-sticker-params.json"), "w", encoding="utf-8") as fh:
        json.dump({"receive_id_type": "chat_id"}, fh)
    with open(os.path.join(temp_dir, "sugar-sticker-data.json"), "w", encoding="utf-8") as fh:
        json.dump(body, fh, ensure_ascii=False)
    result = _cli_run(["api", "POST", "/open-apis/im/v1/messages", "--as", "user",
                       "--params", "@sugar-sticker-params.json",
                       "--data", "@sugar-sticker-data.json"], cwd=temp_dir)
    if result.returncode != 0 or '"ok": true' not in (result.stdout or ""):
        raise RuntimeError(f"贴纸发送失败：{(result.stdout or result.stderr or '')[:200]}")


def _send_media_as_user(chat_id: str, path: str, kind: str) -> None:
    flag = "--image" if kind == "image" else "--file"
    result = _cli_run(["im", "+messages-send", "--as", "user", "--chat-id", chat_id, flag, path], timeout=180)
    if result.returncode != 0 or '"ok": true' not in (result.stdout or ""):
        detail = (result.stdout or result.stderr or "")[:300]
        raise RuntimeError(f"账户主发送附件失败：{detail}")


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _message_content(data) -> dict:
    try:
        raw = data.event.message.content
        return json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}


def download_media_bot(api, message_id: str, message_type: str, file_key: str,
                       file_name: str = "", target_dir: str = "",
                       max_bytes: int = MAX_DOWNLOAD_BYTES) -> str:
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    if not file_key:
        return ""
    name = (file_name or "").strip()
    if not name:
        ext = {"image": ".jpg", "audio": ".opus", "video": ".mp4", "media": ".bin"}.get(message_type, ".bin")
        name = f"{message_id}{ext}"
    safe = "".join(ch for ch in name if ch not in '\\/:*?"<>|')[:80] or f"{message_id}.bin"
    dest_dir = target_dir or INBOUND_DIR
    os.makedirs(dest_dir, exist_ok=True)
    target = os.path.join(dest_dir, f"{message_id}-{safe}")
    if os.path.exists(target) and os.path.getsize(target) > 0:
        return target  # 15.3 命中已有本地文件去重
    request = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(file_key)
        .type("image" if message_type == "image" else "file")
        .build()
    )
    response = api.im.v1.message_resource.get(request)
    if response is None or not response.success() or response.file is None:
        raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'download failed')}")
    payload = response.file.read()
    if len(payload) > max_bytes:
        raise RuntimeError(f"附件超过 {max_bytes // (1024 * 1024)}MB 上限，未下载")
    with open(target, "wb") as fh:
        fh.write(payload)
    return target


def add_reaction_bot(api, message_id: str, phase: str) -> bool:
    """7.1 标签回执：随机挑一个飞书表情贴在用户消息下，自动判重避免重复打标。"""
    if not message_id or (message_id, phase) in _reacted_phases:
        return False
    pool = REACTION_DONE_POOL if phase == "done" else REACTION_RECEIVED_POOL
    emoji_type = random.choice(pool)
    try:
        from lark_oapi.api.im.v1 import CreateMessageReactionRequest, CreateMessageReactionRequestBody, Emoji

        body = CreateMessageReactionRequestBody.builder().reaction_type(
            Emoji.builder().emoji_type(emoji_type).build()
        ).build()
        req = CreateMessageReactionRequest.builder().message_id(message_id).request_body(body).build()
        resp = api.im.v1.message_reaction.create(req)
        if resp is not None and resp.success():
            _reacted_phases.add((message_id, phase))
            if len(_reacted_phases) > 2000:
                _reacted_phases.clear()
            return True
    except Exception:
        pass
    return False


def fetch_chat_members(api, chat_id: str) -> list[dict]:
    """5.4 拉取当前群成员列表，仅用于本群 @ 补全与缓存。"""
    members: list[dict] = []
    try:
        from lark_oapi.api.im.v1 import GetChatMembersRequest

        req = GetChatMembersRequest.builder().chat_id(chat_id).member_id_type("open_id").page_size(100).build()
        resp = api.im.v1.chat_members.get(req)
        if resp is not None and resp.success():
            for item in (getattr(resp.data, "items", None) or []):
                members.append({
                    "id": str(getattr(item, "member_id", "") or ""),
                    "name": str(getattr(item, "name", "") or ""),
                    "tenant_key": str(getattr(item, "tenant_key", "") or ""),
                })
            if members:
                return members
    except Exception:
        pass
    # 兜底走 user-cli
    data = _cli_json(["im", "+chat-members-list", "--as", "user", "--chat-id", chat_id, "--page-size", "100"], timeout=10)
    for item in ((data.get("data") or {}).get("users") or []):
        members.append({
            "id": str(item.get("member_id") or ""),
            "name": str(item.get("name") or ""),
        })
    return members


def _ensure_single_instance() -> None:
    pid_file = os.path.join(data_dir(), "feishu-worker.pid")
    try:
        if os.path.exists(pid_file):
            with open(pid_file, "r", encoding="utf-8") as fh:
                old = int(fh.read().strip() or 0)
            if old and old != os.getpid():
                subprocess.run(["taskkill", "/F", "/PID", str(old)], capture_output=True, text=True, timeout=10)
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(pid_file), exist_ok=True)
        with open(pid_file, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        pass


def main() -> int:
    import lark_oapi as lark

    settings = FeishuSettings.from_env()
    try:
        settings.validate()
    except ValueError as exc:
        emit({"type": "error", "error": str(exc)})
        return 2

    _ensure_single_instance()

    last_message: dict[str, str] = {}
    api = (
        lark.Client.builder()
        .app_id(settings.app_id)
        .app_secret(settings.app_secret)
        .log_level(lark.LogLevel.INFO)
        .build()
    )
    globals()["_api"] = api

    _chat_names: dict[str, str] = {}
    _self_cli_id = ""
    _bot_name = os.getenv("FEISHU_BOT_NAME", "").strip()

    def _cli_self_id() -> str:
        nonlocal _self_cli_id
        if not _self_cli_id:
            _self_cli_id = _self_open_id()
        return _self_cli_id

    def _cli_p2p_name(chat_id: str) -> str:
        data = _cli_json(["im", "+chat-members-list", "--as", "user", "--chat-id", chat_id, "--page-size", "20"], timeout=8)
        me = _cli_self_id()
        for item in ((data.get("data") or {}).get("users") or []):
            member_id = str(item.get("member_id") or "")
            if member_id and member_id != me:
                return str(item.get("name") or "")
        return ""

    def _cli_sender_name(chat_id: str) -> str:
        data = _cli_json(["im", "+chat-messages-list", "--as", "user", "--chat-id", chat_id,
                          "--page-size", "5", "--order", "desc"], timeout=8)
        me = _cli_self_id()
        for msg in ((data.get("data") or {}).get("messages") or []):
            sender = msg.get("sender") or {}
            open_id = str(sender.get("id") or "")
            name = str(sender.get("name") or "")
            if name and open_id != me and sender.get("sender_type") != "user":
                return name
        return ""

    def chat_name(chat_id: str, kind: str = "group") -> str:
        if chat_id in _chat_names:
            return _chat_names[chat_id]
        name = ""
        who = effective_identity_for(chat_id)
        if who == "user":
            try:
                with open(os.path.join(data_dir(), "sessions.json"), encoding="utf-8") as fh:
                    store = json.load(fh).get("sessions") or {}
                for key, item in store.items():
                    if key.endswith(chat_id):
                        name = str(item.get("chat_name") or "")
                        break
            except Exception:
                name = ""
        try:
            if not name and kind == "group" and who != "user":
                from lark_oapi.api.im.v1 import GetChatRequest

                response = api.im.v1.chat.get(GetChatRequest.builder().chat_id(chat_id).build())
                if response is not None and response.success():
                    name = str(getattr(response.data, "name", "") or "")
            elif not name and who != "user":
                from lark_oapi.api.im.v1 import GetChatMembersRequest

                request = GetChatMembersRequest.builder().chat_id(chat_id).member_id_type("open_id").page_size(20).build()
                response = api.im.v1.chat_members.get(request)
                if response is not None and response.success():
                    me = _cli_self_id()
                    for item in (getattr(response.data, "items", None) or []):
                        member_id = str(getattr(item, "member_id", "") or "")
                        if member_id and member_id != me:
                            name = str(getattr(item, "name", "") or "")
                            break
        except Exception:
            name = ""
        if not name and kind != "group":
            name = _cli_p2p_name(chat_id) or _cli_sender_name(chat_id)
        _chat_names[chat_id] = name
        return name

    def on_event(data) -> None:
        try:
            inbound = parse_event(data)
            if str((inbound.raw or {}).get("sender_type") or "") == "app":
                return
        except Exception as exc:
            emit({"type": "error", "error": f"parse: {exc}"})
            return

        claim_chat(inbound.conversation.chat_id, "bot", force=True)
        if not mark_processed(inbound.message_id):
            return
        if not inbound.message_id:
            return

        kind = str((inbound.raw or {}).get("message_type") or "")
        emit({"type": "recv", "messageId": inbound.message_id,
              "chars": len(inbound.text or ""), "chatId": inbound.conversation.chat_id,
              "ts": int(time.time() * 1000)})

        # 表情贴纸：仅记录 file_key，不当成图片附件（v2 11.1 #10）
        if kind == "sticker":
            content = _message_content(data)
            remember_sticker(str(content.get("file_key") or ""))
            return

        attachments: list[dict] = []
        text = inbound.text
        if not text and kind and kind not in {"text", "post"}:
            content = _message_content(data)
            file_key = str(content.get("image_key") or content.get("file_key") or "")
            file_name = str(content.get("file_name") or "").strip()
            akind = {"image": "image", "audio": "voice", "video": "video"}.get(kind, "file")
            if kind == "image" and file_key:
                # 确认策略：图片默认自动下载供视觉读图（≤10MB）
                try:
                    path = download_media_bot(api, inbound.message_id, kind, file_key, file_name,
                                              max_bytes=AUTO_IMAGE_MAX_BYTES)
                    attachments.append({"kind": "image", "path": path, "fileKey": file_key,
                                        "name": file_name or os.path.basename(path),
                                        "messageId": inbound.message_id, "downloaded": bool(path)})
                except Exception as exc:
                    text = f"[收到图片，下载失败：{exc}]"
            elif file_key:
                # 确认策略：普通文件/音视频按需下载，默认只登记元数据（15.1）
                attachments.append({"kind": akind, "path": "", "fileKey": file_key,
                                    "name": file_name or f"{inbound.message_id}.{akind}",
                                    "messageId": inbound.message_id, "downloaded": False})

        if not text and not attachments:
            return
        if text and _is_echo(inbound.conversation.chat_id, text):
            return

        last_message[inbound.conversation.chat_id] = inbound.message_id
        emit({
            "type": "inbound",
            "peerId": inbound.sender.user_id,
            "peerName": inbound.sender.display,
            "chatId": inbound.conversation.chat_id,
            "groupId": inbound.conversation.chat_id if inbound.conversation.kind == "group" else "",
            "threadId": inbound.conversation.thread_id or "",
            "messageId": inbound.message_id,
            "replyTo": inbound.reply_to or "",
            "text": text,
            "attachments": attachments,
            "mentions": inbound.mentions,
            "isMentionAll": inbound.is_mention_all,
            "botMentioned": bool((inbound.raw or {}).get("botMentioned")),
            "messageType": kind,
            "chatName": chat_name(inbound.conversation.chat_id,
                                  "group" if inbound.conversation.kind == "group" else "p2p"),
        })

    def send_text(to: str, text: str, message_id: str) -> str:
        from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody,
                                         ReplyMessageRequest, ReplyMessageRequestBody)

        who = effective_identity_for(to)
        if who == "user":
            _send_as_user(to, text)
            return "user_cli"

        if not message_id:
            body = (CreateMessageRequestBody.builder()
                    .receive_id(to).msg_type("text")
                    .content(json.dumps({"text": text}, ensure_ascii=False))
                    .uuid(uuid.uuid4().hex).build())
            response = api.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
            )
            if response is None or not response.success():
                raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'create failed')}")
            return "bot"

        body = (ReplyMessageRequestBody.builder()
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .msg_type("text").uuid(uuid.uuid4().hex).build())
        response = api.im.v1.message.reply(
            ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if response is None or not response.success():
            raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'reply failed')}")
        return "bot"

    def send_card(to: str, card: dict, message_id: str) -> str:
        from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody,
                                         ReplyMessageRequest, ReplyMessageRequestBody)

        who = effective_identity_for(to)
        if who == "user":
            send_card_as_user(to, card)
            return "user_cli"

        content = json.dumps(card_payload_10(card), ensure_ascii=False)
        if not message_id:
            create_body = (CreateMessageRequestBody.builder()
                           .receive_id(to).msg_type("interactive").content(content)
                           .uuid(uuid.uuid4().hex).build())
            response = api.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type("chat_id").request_body(create_body).build()
            )
            if response is None or not response.success():
                raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'card create failed')}")
            return "bot"
        body = (ReplyMessageRequestBody.builder()
                .content(content).msg_type("interactive").uuid(uuid.uuid4().hex).build())
        response = api.im.v1.message.reply(
            ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if response is None or not response.success():
            raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'card failed')}")
        return "bot"

    def send_media(to: str, path: str, kind: str = "file", file_key: str = "") -> str:
        from lark_oapi.api.im.v1 import (CreateFileRequest, CreateFileRequestBody,
                                         CreateImageRequest, CreateImageRequestBody,
                                         CreateMessageRequest, CreateMessageRequestBody)

        who = effective_identity_for(to)
        if kind == "sticker":
            if who == "user":
                send_sticker_as_user(to, file_key)
                return "user_cli"
            key = file_key
            if not key and path and os.path.exists(path):
                with open(path, "rb") as fh:
                    req = CreateImageRequest.builder().request_body(
                        CreateImageRequestBody.builder().image_type("message").image(fh).build()
                    ).build()
                resp = api.im.v1.image.create(req)
                if resp is None or not resp.success():
                    raise RuntimeError(f"[{getattr(resp, 'code', 'unknown')}] 上传表情失败")
                key = resp.data.image_key
            body = (CreateMessageRequestBody.builder()
                    .receive_id(to).msg_type("sticker")
                    .content(json.dumps({"file_key": key}))
                    .uuid(uuid.uuid4().hex).build())
            resp = api.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
            )
            if resp is None or not resp.success():
                raise RuntimeError(f"[{getattr(resp, 'code', 'unknown')}] 发送表情失败")
            return "bot"

        if not path or not os.path.exists(path):
            raise RuntimeError(f"附件不存在：{path}")
        if who == "user":
            _send_media_as_user(to, path, kind)
            return "user_cli"

        if kind == "image":
            with open(path, "rb") as fh:
                req = CreateImageRequest.builder().request_body(
                    CreateImageRequestBody.builder().image_type("message").image(fh).build()
                ).build()
            resp = api.im.v1.image.create(req)
            if resp is None or not resp.success():
                raise RuntimeError(f"[{getattr(resp, 'code', 'unknown')}] 上传图片失败")
            payload, msg_type = {"image_key": resp.data.image_key}, "image"
        else:
            with open(path, "rb") as fh:
                req = CreateFileRequest.builder().request_body(
                    CreateFileRequestBody.builder().file_type("stream")
                    .file_name(os.path.basename(path)).file(fh).build()
                ).build()
            resp = api.im.v1.file.create(req)
            if resp is None or not resp.success():
                raise RuntimeError(f"[{getattr(resp, 'code', 'unknown')}] 上传文件失败")
            payload, msg_type = {"file_key": resp.data.file_key}, "file"

        body = (CreateMessageRequestBody.builder()
                .receive_id(to).msg_type(msg_type)
                .content(json.dumps(payload, ensure_ascii=False))
                .uuid(uuid.uuid4().hex).build())
        resp = api.im.v1.message.create(
            CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        )
        if resp is None or not resp.success():
            raise RuntimeError(f"[{getattr(resp, 'code', 'unknown')}] 发送 {msg_type} 失败")
        return "bot"

    def _card_toast(toast_type: str, content: str):
        try:
            from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

            return P2CardActionTriggerResponse({"toast": {"type": toast_type, "content": content}})
        except Exception:
            return {"toast": {"type": toast_type, "content": content}}

    def on_card_action(data):
        try:
            event = data.event
            action = event.action
            value = action.value if isinstance(action.value, dict) else {}
            choice = str(value.get("choice") or "").strip()
            operator = str((event.operator.open_id if event.operator else "") or "")
            context = event.context or {}
            chat_id = str(getattr(context, "open_chat_id", "") or "") or operator
            message_id = str(getattr(context, "open_message_id", "") or f"card-{chat_id}")
            dedupe_key = (message_id, choice, operator)
            now = time.time()
            if now - _card_clicks.get(dedupe_key, 0.0) < 120:
                return _card_toast("info", "已处理过该选项")
            _card_clicks[dedupe_key] = now
            for k, ts in list(_card_clicks.items()):
                if now - ts > 600:
                    _card_clicks.pop(k, None)
            if not choice:
                return _card_toast("info", "没有可提交的选项")
            emit({
                "type": "inbound",
                "peerId": operator or chat_id,
                "chatId": chat_id,
                "groupId": "",
                "messageId": f"{message_id}:{choice}:{int(now * 1000)}",
                "text": choice,
                "cardAction": True,
                "chatName": chat_name(chat_id),
            })
            return _card_toast("success", f"已选择：{choice}")
        except Exception as exc:
            emit({"type": "error", "error": f"card action: {exc}"})
            return _card_toast("error", "提交失败，请重试")

    def _emit_send_error(req_id, exc: Exception) -> None:
        detail = str(exc)
        code = parse_code(detail)
        if "unknown:" in detail.lower() or "timeout" in detail.lower():
            status = "unknown"
        elif is_retryable_error(detail, code):
            status = "retryable"
        else:
            status = "failed"
        emit({"type": "sent", "id": req_id, "ok": False, "status": status, "code": code, "error": detail})

    def stdin_loop() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                continue
            cmd_type = command.get("type")
            req_id = command.get("id")
            if cmd_type == "stop":
                os._exit(0)
            if cmd_type == "react":
                ok = add_reaction_bot(api, str(command.get("messageId") or ""), str(command.get("phase") or "received"))
                emit({"type": "rpc", "id": req_id, "ok": ok})
                continue
            if cmd_type == "download":
                try:
                    mid = str(command.get("messageId") or "")
                    fkey = str(command.get("fileKey") or "")
                    kind = str(command.get("kind") or "file")
                    fname = str(command.get("fileName") or "")
                    tdir = str(command.get("targetDir") or "")
                    try:
                        path = download_media_bot(api, mid, kind, fkey, fname, tdir)
                    except Exception:
                        path = _download_as_user(mid, kind, fkey, fname, tdir)
                    emit({"type": "rpc", "id": req_id, "ok": bool(path), "data": {"path": path}})
                except Exception as exc:
                    emit({"type": "rpc", "id": req_id, "ok": False, "error": str(exc)})
                continue
            if cmd_type == "rpc" and command.get("method") == "chat_members":
                cid = str((command.get("params") or {}).get("chat_id") or "")
                emit({"type": "rpc", "id": req_id, "ok": True, "data": {"members": fetch_chat_members(api, cid)}})
                continue
            if cmd_type == "send":
                chat = str(command.get("to") or "")
                message_id = last_message.get(chat, "")
                try:
                    t0 = time.perf_counter()
                    via = "bot"
                    text = str(command.get("text") or "")
                    chunks = 0
                    if text:
                        for chunk in split_reply(text, MAX_REPLY_CHARS):
                            via = send_text(chat, chunk, message_id)
                            chunks += 1
                    media_list = command.get("media") or []
                    if isinstance(media_list, dict):
                        media_list = [media_list]
                    for item in media_list:
                        if not isinstance(item, dict):
                            continue
                        via = send_media(chat, str(item.get("path") or ""),
                                         str(item.get("kind") or "file"),
                                         str(item.get("fileKey") or ""))
                    if command.get("stickerKey"):
                        via = send_media(chat, "", "sticker", str(command["stickerKey"]))
                    emit({"type": "sent", "id": req_id, "ok": True, "status": "sent", "via": via,
                          "apiMs": round((time.perf_counter() - t0) * 1000), "chunks": chunks})
                except Exception as exc:
                    _emit_send_error(req_id, exc)
                continue
            if cmd_type == "card":
                chat = str(command.get("to") or "")
                message_id = last_message.get(chat, "")
                try:
                    via = send_card(chat, command.get("card") or {}, message_id)
                    emit({"type": "sent", "id": req_id, "ok": True, "status": "sent", "via": via})
                except Exception as exc:
                    _emit_send_error(req_id, exc)

    def guarded_stdin() -> None:
        stdin_loop()
        os._exit(0)

    threading.Thread(target=guarded_stdin, name="feishu-stdin", daemon=True).start()

    def poll_loop() -> None:
        seen: set[str] = set()
        primed: set[str] = set()
        self_id = ""
        started = time.time()
        probes = ["的", "我", "你", "在"]
        probe_at = started + 30
        bot_prime_at = 0.0
        tick = 0
        while True:
            try:
                if identity_mode.current() != "user":
                    time.sleep(3)
                    continue
                if not self_id:
                    self_id = _self_open_id()
                now = time.time()
                if now - bot_prime_at > 300:
                    bot_prime_at = now
                    prime_bot_chats()
                if now - probe_at > 60:
                    probe_at = now
                    for chat in _discover_chats(probes):
                        if chat not in identity_mode.chats():
                            identity_mode.add_chat(chat)
                all_chats = identity_mode.chats()
                batch = all_chats if tick % 6 == 0 else list(all_chats[:3])
                tick += 1
                from concurrent.futures import ThreadPoolExecutor

                def _safe_poll(c: str):
                    try:
                        who = "bot" if chat_owner(c) == "bot" else "user"
                        return c, _poll_messages(c, as_identity=who)
                    except Exception as exc:
                        emit({"type": "error", "error": f"poll {c[-8:]}: {exc}"})
                        return c, []

                with ThreadPoolExecutor(max_workers=min(8, max(1, len(batch)))) as pool:
                    fetched = list(pool.map(_safe_poll, batch))
                for chat, items in fetched:
                    emit({"type": "poll", "chat": chat[-8:], "items": len(items)})
                    if chat not in primed:
                        primed.add(chat)
                        for item in items:
                            if int(item.get("create_time") or 0) / 1000 < started - 600:
                                seen.add(str(item.get("message_id") or ""))
                    for item in items:
                        mid = str(item.get("message_id") or "")
                        if not mid or mid in seen:
                            continue
                        seen.add(mid)
                        claim_chat(chat, "user")
                        if not mark_processed(mid):
                            continue
                        sender = item.get("sender") or {}
                        if is_service_sender(sender):
                            continue
                        body = item.get("body") or {}
                        try:
                            content = json.loads(body.get("content") or "{}")
                        except ValueError:
                            content = {}
                        msg_type = str(item.get("msg_type") or "")
                        if msg_type == "sticker":
                            remember_sticker(str(content.get("file_key") or ""))
                            continue
                        raw_mentions = item.get("mentions") or []
                        mention_ids = [str(((m.get("id") or {}).get("open_id") or "")) for m in raw_mentions]
                        is_all = any(str(m.get("key") or "") == "@_all" or str(m.get("name") or "") == "所有人"
                                     for m in raw_mentions)
                        bot_mentioned = bool(self_id and self_id in mention_ids)
                        text = str(content.get("text") or "").strip()
                        is_self = str(sender.get("id") or "") == self_id
                        if is_self and not text.startswith("/"):
                            continue

                        attachments: list[dict] = []
                        if not text:
                            if msg_type == "interactive":
                                raw_s = str(body.get("content") or "")
                                title = ""
                                try:
                                    title = str((json.loads(raw_s) or {}).get("title") or "")
                                except Exception:
                                    pass
                                text = f"[卡片] {title}".strip() or "[卡片]"
                            elif msg_type in {"image", "audio", "video", "media", "file"}:
                                fkey = str(content.get("image_key") or content.get("file_key") or "")
                                fname = str(content.get("file_name") or "").strip()
                                akind = {"image": "image", "audio": "voice", "video": "video"}.get(msg_type, "file")
                                if msg_type == "image" and fkey:
                                    try:
                                        path = _download_as_user(mid, msg_type, fkey, fname)
                                        attachments.append({"kind": "image", "path": path, "fileKey": fkey,
                                                            "name": fname or os.path.basename(path),
                                                            "messageId": mid, "downloaded": bool(path)})
                                    except Exception as exc:
                                        text = f"[收到图片，下载失败：{exc}]"
                                elif fkey:
                                    attachments.append({"kind": akind, "path": "", "fileKey": fkey,
                                                        "name": fname or f"{mid}.{akind}",
                                                        "messageId": mid, "downloaded": False})
                            if not text and not attachments:
                                continue

                        emit({
                            "type": "inbound",
                            "peerId": str(sender.get("id") or chat),
                            "peerName": str(sender.get("name") or ""),
                            "chatId": chat,
                            "groupId": chat if item.get("chat_type") == "group" else "",
                            "messageId": mid,
                            "text": text,
                            "attachments": attachments,
                            "isMentionAll": is_all,
                            "botMentioned": True if item.get("chat_type") != "group" else bot_mentioned,
                            "messageType": msg_type,
                            "chatName": chat_name(chat, "group" if item.get("chat_type") == "group" else "p2p"),
                            "self": is_self,
                        })
            except Exception as exc:
                emit({"type": "error", "error": f"poll: {exc}"})
            time.sleep(0.8)

    threading.Thread(target=poll_loop, name="feishu-user-poll", daemon=True).start()

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_event)
        .register_p2_card_action_trigger(on_card_action)
        .build()
    )
    ws = lark.ws.Client(settings.app_id, settings.app_secret, event_handler=handler, log_level=lark.LogLevel.INFO)
    emit({"type": "ready", "displayName": _bot_name})
    try:
        ws.start()
    except Exception as exc:
        emit({"type": "error", "error": f"ws: {exc}"})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
