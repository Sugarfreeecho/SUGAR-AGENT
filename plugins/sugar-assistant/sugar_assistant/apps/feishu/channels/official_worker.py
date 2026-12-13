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
import re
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
from sugar_assistant.apps.feishu import openapi as feishu_openapi  # noqa: E402
from sugar_assistant.apps.feishu.errors import is_retryable_error, parse_code  # noqa: E402
from sugar_assistant.channels.feishu import FeishuSettings, extract_post_image_keys, parse_event, split_reply  # noqa: E402
from sugar_assistant.paths import data_dir  # noqa: E402

MAX_REPLY_CHARS = int(os.getenv("FEISHU_MAX_REPLY_CHARS", "3000") or 3000)
INBOUND_DIR = os.path.join(data_dir(), "inbound")
AUTO_IMAGE_MAX_BYTES = 30 * 1024 * 1024     # 直接触发消息中的图片/文件 <30MB 自动下载
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024      # 15.6 单文件上限 200MB

# 7.1 飞书官方支持的 Reaction emoji_type 候选池（经真机验证全部为有效飞书表情码）
REACTION_RECEIVED_POOL = ("OK", "THUMBSUP", "SMILE", "GET")
REACTION_DONE_POOL = ("DONE", "APPLAUSE", "JIAYI", "THUMBSUP")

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
    if _recent_sent.get((chat_id, (text or "").strip())) is not None:
        return True
    try:
        from sugar_assistant.apps.feishu.channels import web_api as feishu_web_api
        return feishu_web_api.is_outbound_echo(chat_id, text)
    except Exception:
        return False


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
    # user token 丢了就别硬用 user 查，否则永远 items=0
    if not user_identity_ready():
        return "bot"
    if owner in {"bot", "user"}:
        return owner
    return identity_mode.current()


_user_ready_cache: dict[str, float] = {"ts": 0.0, "ok": False}


def user_identity_ready() -> bool:
    """lark-cli 用户身份是否可用；60 秒缓存，避免每轮都起一个 CLI。"""
    now = time.time()
    if now - _user_ready_cache["ts"] < 60:
        return bool(_user_ready_cache["ok"])
    try:
        data = _cli_json(["auth", "status", "--json"], timeout=10)
        ident = (data.get("identities") or {}).get("user") or {}
        ok = str(ident.get("status") or "") == "ready"
    except Exception:
        ok = False
    _user_ready_cache.update({"ts": now, "ok": ok})
    return ok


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


def card_payload_10(card: dict, *, selected: dict[int, str] | None = None, locked: bool = False) -> dict:
    """卡片 1.0 结构：header + elements（支持中性初始态、点按原地高亮选中态与提交后锁定摘要态）。"""
    sections = card.get("sections") or [{"body": card.get("body"), "options": card.get("options") or []}]
    raw_opts = card.get("options") or []
    is_approval = (not card.get("sections")) and any(
        str(o.get("label") or "").startswith(("同意", "拒绝", "允许", "始终允许")) for o in raw_opts
    )
    chosen_map = selected or {}
    elements: list[dict] = []
    for s_idx, section in enumerate(sections):
        elements.append({"tag": "markdown", "content": str(section.get("body") or "")})
        opts = section.get("options") or []
        chosen_val = str(chosen_map.get(s_idx) or "")
        if locked:
            chosen_label = next(
                (str(o.get("label") or o.get("value")) for o in opts if str(o.get("value")) == chosen_val),
                chosen_val or "已处理",
            )
            elements.append({"tag": "markdown", "content": f"✅ **已选择**：{chosen_label}"})
            continue
        actions = []
        for opt in opts:
            val = str(opt.get("value"))
            label = str(opt.get("label") or val)
            if chosen_val and chosen_val == val:
                btn_type = "primary"
                btn_label = f"✓ {label}"
            elif is_approval and not chosen_val:
                if label.startswith(("同意", "允许")):
                    btn_type = "primary"
                elif label.startswith("拒绝"):
                    btn_type = "danger"
                else:
                    btn_type = "default"
                btn_label = label
            else:
                btn_type = "default"
                btn_label = label
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": btn_label},
                "type": btn_type,
                "value": {"choice": val},
            })
        if actions:
            elements.append({"tag": "action", "actions": actions})
    if locked:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "已提交，无需重复点击"}]})
    elif chosen_map and len(sections) > 1:
        elements.append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": f"已选 {len(chosen_map)}/{len(sections)} 题，请继续选择其余题目"}],
        })
    base_title = str(card.get("title") or "小Sugar助手")
    if locked:
        is_rejected = is_approval and str(chosen_map.get(0) or "") == "2"
        header = {
            "title": {"tag": "plain_text", "content": f"{base_title}（已提交）"},
            "template": "red" if is_rejected else "green",
        }
    else:
        header = {"title": {"tag": "plain_text", "content": base_title}, "template": "blue"}
    return {
        "config": {"wide_screen_mode": True},
        "header": header,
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
    is_generated_name = not name or name.startswith(f"{message_id}.")
    if not name:
        ext = {"image": ".jpg", "audio": ".opus", "video": ".mp4", "media": ".bin"}.get(message_type, ".bin")
        name = f"{message_id}{ext}"
    safe = "".join(ch for ch in name if ch not in '\\/:*?"<>|').strip()[:120] or f"{message_id}.bin"
    dest_dir = target_dir or INBOUND_DIR
    os.makedirs(dest_dir, exist_ok=True)
    target = os.path.join(dest_dir, safe)
    if is_generated_name and os.path.exists(target) and os.path.getsize(target) > 0:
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
    from sugar_assistant.file_dedupe import write_bytes_dedup

    return write_bytes_dedup(payload, dest_dir, safe, allow_reuse=is_generated_name)


def add_reaction_bot(api, message_id: str, phase: str) -> bool:
    """7.1 标签回执：随机挑一个飞书表情贴在用户消息下，自动判重，首候选失败则退默认安全表情。"""
    if not message_id or (message_id, phase) in _reacted_phases:
        return False
    pool = REACTION_DONE_POOL if phase == "done" else REACTION_RECEIVED_POOL
    first = random.choice(pool)
    fallback = "DONE" if phase == "done" else "OK"
    candidates = [first] + ([fallback] if fallback != first else [])
    try:
        from lark_oapi.api.im.v1 import CreateMessageReactionRequest, CreateMessageReactionRequestBody, Emoji

        for emoji_type in candidates:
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
    _user_names: dict[str, str] = {}
    _card_states: dict[str, dict] = {}  # open_message_id -> {card, selected, locked, ts}
    _self_cli_id = ""
    _bot_name = os.getenv("FEISHU_BOT_NAME", "").strip()
    _bot_identity_cache: dict[str, Any] = {"ts": 0.0, "open_id": "", "name": _bot_name}

    def _bot_identity() -> tuple[str, str]:
        now = time.time()
        if _bot_identity_cache["open_id"] and now - float(_bot_identity_cache["ts"]) < 600:
            return str(_bot_identity_cache["open_id"]), str(_bot_identity_cache["name"])
        try:
            info = feishu_openapi.get_bot_info()
        except Exception:
            info = {}
        oid = str(info.get("open_id") or _bot_identity_cache.get("open_id") or "").strip()
        nm = str(info.get("app_name") or _bot_name or _bot_identity_cache.get("name") or "").strip()
        _bot_identity_cache.update({"ts": now, "open_id": oid, "name": nm})
        return oid, nm

    def _user_name(user_id: str) -> str:
        uid = str(user_id or "").strip()
        if not uid:
            return ""
        if uid in _user_names:
            return _user_names[uid]
        try:
            profile = feishu_openapi.get_user_profile(uid)
            name = str(profile.get("name") or profile.get("nickname") or "").strip()
        except Exception:
            name = ""
        if name:
            _user_names[uid] = name
        return name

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
                    # Bot 私聊中对端就是人类成员（含与 lark-cli 登录号相同的账户主本人），不能按 _cli_self_id 过滤
                    for item in (getattr(response.data, "items", None) or []):
                        cand = str(getattr(item, "name", "") or "").strip()
                        if cand:
                            name = cand
                            break
        except Exception:
            name = ""
        if not name and kind != "group":
            name = _cli_p2p_name(chat_id) or _cli_sender_name(chat_id)
        if name:
            _chat_names[chat_id] = name
        return name

    def on_event(data) -> None:
        try:
            bot_oid, bot_nm = _bot_identity()
            inbound = parse_event(data, bot_open_id=bot_oid, bot_name=bot_nm)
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
        if text and re.match(r"^\s*<p>.*</p>\s*$", text, re.DOTALL):
            text = re.sub(r"^\s*<p>|</p>\s*$", "", text).strip()
        if kind == "post":
            # 11.1 #3 图文混排：按顺序提取 post 里的图片元数据（由 Core 在准入后对触发消息自动下载 <30MB）
            raw_content = getattr(getattr(getattr(data, "event", None), "message", None), "content", "")
            for idx, img_key in enumerate(extract_post_image_keys(raw_content), start=1):
                attachments.append({"kind": "image", "path": "", "fileKey": img_key,
                                    "name": f"post_{idx}.png",
                                    "messageId": inbound.message_id, "downloaded": False})
        elif kind == "merge_forward":
            # 11.1 #8 合并转发：调 Bot OpenAPI 展开子消息
            expanded = feishu_openapi.format_merge_forward(inbound.message_id)
            text = expanded or "[合并转发消息（展开失败）]"
        elif not text and kind and kind not in {"text", "post", "interactive"}:
            content = _message_content(data)
            file_key = str(content.get("image_key") or content.get("file_key") or "")
            file_name = str(content.get("file_name") or "").strip()
            akind = {"image": "image", "audio": "voice", "video": "video"}.get(kind, "file")
            if file_key:
                # 附件统一交由 Core 在准入通过后执行策略：直接触发消息 <30MB 自动下载（语音下载后自动转文字），≥30MB 或非触发消息按需调工具
                default_ext = {"image": ".jpg", "voice": ".opus", "video": ".mp4"}.get(akind, ".bin")
                attachments.append({"kind": akind, "path": "", "fileKey": file_key,
                                    "name": file_name or f"{inbound.message_id}{default_ext}",
                                    "messageId": inbound.message_id, "downloaded": False})

        if not text and not attachments:
            return
        if text and _is_echo(inbound.conversation.chat_id, text):
            return

        # 11.1 #7 / 11.2 引用回复原文、发出人、发出时间与附件元数据反查
        quoted_text = ""
        quoted_sender = ""
        quoted_sender_id = ""
        quoted_time = ""
        quoted_attachments: list[dict] = []
        if inbound.reply_to:
            try:
                qdetail = feishu_openapi.get_quoted_message_detail(inbound.reply_to)
                quoted_text = str(qdetail.get("body") or qdetail.get("text") or "")
                quoted_sender = str(qdetail.get("sender") or "")
                quoted_sender_id = str(qdetail.get("sender_id") or "")
                quoted_time = str(qdetail.get("create_time") or "")
                if qdetail.get("sender_type") != "app" and quoted_sender_id:
                    cached_name = _user_name(quoted_sender_id)
                    if cached_name:
                        quoted_sender = cached_name
                quoted_attachments = list(qdetail.get("attachments") or [])
            except Exception:
                quoted_text = ""
                quoted_sender = ""
                quoted_sender_id = ""
                quoted_time = ""
                quoted_attachments = []

        last_message[inbound.conversation.chat_id] = inbound.message_id
        sender_lookup_id = str((inbound.raw or {}).get("senderOpenId") or inbound.sender.user_id or "").strip()
        peer_name = inbound.sender.display or _user_name(sender_lookup_id)
        resolved_chat_name = chat_name(
            inbound.conversation.chat_id,
            "group" if inbound.conversation.kind == "group" else "p2p",
        )
        if not resolved_chat_name and inbound.conversation.kind != "group":
            resolved_chat_name = peer_name
        emit({
            "type": "inbound",
            "peerId": inbound.sender.user_id,
            "peerName": peer_name,
            "chatId": inbound.conversation.chat_id,
            "groupId": inbound.conversation.chat_id if inbound.conversation.kind == "group" else "",
            "threadId": inbound.conversation.thread_id or "",
            "messageId": inbound.message_id,
            "replyTo": inbound.reply_to or "",
            "quotedText": quoted_text,
            "quotedSender": quoted_sender,
            "quotedSenderId": quoted_sender_id,
            "quotedTime": quoted_time,
            "quotedAttachments": quoted_attachments,
            "text": text,
            "attachments": attachments,
            "mentions": inbound.mentions,
            "isMentionAll": inbound.is_mention_all,
            "botMentioned": bool((inbound.raw or {}).get("botMentioned")),
            "messageType": kind,
            "chatName": resolved_chat_name,
        })

    def _send_bot_payload(to: str, msg_type: str, content_obj: dict, message_id: str) -> None:
        from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody,
                                         ReplyMessageRequest, ReplyMessageRequestBody)

        serialized = json.dumps(content_obj, ensure_ascii=False)
        if not message_id:
            body = (CreateMessageRequestBody.builder()
                    .receive_id(to).msg_type(msg_type)
                    .content(serialized)
                    .uuid(uuid.uuid4().hex).build())
            response = api.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
            )
            if response is None or not response.success():
                raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'create failed')}")
            return
        body = (ReplyMessageRequestBody.builder()
                .content(serialized)
                .msg_type(msg_type).uuid(uuid.uuid4().hex).build())
        response = api.im.v1.message.reply(
            ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if response is not None and response.success():
            return
        code = getattr(response, "code", None)
        # 230011: 被回复的原消息已撤回 → 清除失效引用并退回直接发会话消息，避免回复丢失
        if str(code) == "230011":
            if last_message.get(to) == message_id:
                last_message.pop(to, None)
            cbody = (CreateMessageRequestBody.builder()
                     .receive_id(to).msg_type(msg_type)
                     .content(serialized)
                     .uuid(uuid.uuid4().hex).build())
            cresp = api.im.v1.message.create(
                CreateMessageRequest.builder().receive_id_type("chat_id").request_body(cbody).build()
            )
            if cresp is not None and cresp.success():
                return
            raise RuntimeError(f"[{getattr(cresp, 'code', 'unknown')}] {getattr(cresp, 'msg', 'create fallback failed')}")
        raise RuntimeError(f"[{code or 'unknown'}] {getattr(response, 'msg', 'reply failed')}")

    def _normalize_feishu_md(md_text: str) -> str:
        """飞书 post 的 md 标签不支持 # 标题与本机文件路径链接，统一转成原生可渲染写法。"""
        out: list[str] = []
        in_code = False
        local_link_re = re.compile(r"!?\[([^\]]+)\]\((?!https?://)(?:[^()\n]|\([^()\n]*\))+\)")
        for line in (md_text or "").split("\n"):
            if line.strip().startswith("```"):
                in_code = not in_code
                out.append(line)
                continue
            if not in_code:
                line = local_link_re.sub(r"\1", line)
                m = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
                if m:
                    title_inner = m.group(1).strip()
                    out.append(title_inner if title_inner.startswith("**") else f"**{title_inner}**")
                    continue
            out.append(line)
        return "\n".join(out)

    def send_text(to: str, text: str, message_id: str, *, rich_post: bool = False,
                  post_content: dict | None = None) -> str:
        # 通道 1 专注 Bot OpenAPI（User 模式由通道 3 Web API 独立负责，不再走 lark-cli 写接口）
        # 12.4 富文本发送失败自动降级纯文本，绝不因格式错误丢消息
        if rich_post:
            try:
                post_payload = post_content or {
                    "zh_cn": {
                        "title": "",
                        "content": [[{"tag": "md", "text": _normalize_feishu_md(text)}]],
                    }
                }
                _send_bot_payload(to, "post", post_payload, message_id)
                return "bot:post"
            except Exception:
                _send_bot_payload(to, "text", {"text": text}, message_id)
                return "bot:text_fallback"
        _send_bot_payload(to, "text", {"text": text}, message_id)
        return "bot"

    def send_card(to: str, card: dict, message_id: str) -> str:
        from lark_oapi.api.im.v1 import (CreateMessageRequest, CreateMessageRequestBody,
                                         ReplyMessageRequest, ReplyMessageRequestBody)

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
        else:
            body = (ReplyMessageRequestBody.builder()
                    .content(content).msg_type("interactive").uuid(uuid.uuid4().hex).build())
            response = api.im.v1.message.reply(
                ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
            )
            if response is None or not response.success():
                raise RuntimeError(f"[{getattr(response, 'code', 'unknown')}] {getattr(response, 'msg', 'card failed')}")
        sent_mid = str(getattr(getattr(response, "data", None), "message_id", "") or "")
        if sent_mid:
            _card_states[sent_mid] = {"card": card, "selected": {}, "locked": False, "ts": time.time()}
            if len(_card_states) > 300:
                cutoff = time.time() - 3600
                for k, v in list(_card_states.items()):
                    if float(v.get("ts") or 0) < cutoff:
                        _card_states.pop(k, None)
        return ("bot", sent_mid)

    def send_media(to: str, path: str, kind: str = "file", file_key: str = "") -> str:
        from lark_oapi.api.im.v1 import (CreateFileRequest, CreateFileRequestBody,
                                         CreateImageRequest, CreateImageRequestBody,
                                         CreateMessageRequest, CreateMessageRequestBody)

        if kind == "sticker":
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

    def _card_toast(toast_type: str, content: str, card_data: dict | None = None):
        payload: dict = {"toast": {"type": toast_type, "content": content}}
        if card_data is not None:
            payload["card"] = {"type": "raw", "data": card_data}
        try:
            from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

            return P2CardActionTriggerResponse(payload)
        except Exception:
            return payload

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
            now = time.time()
            state = _card_states.get(message_id)
            if state and state.get("locked"):
                locked_card = card_payload_10(state["card"], selected=state["selected"], locked=True)
                return _card_toast("info", "该卡片已提交", card_data=locked_card)
            dedupe_key = (message_id, choice, operator)
            if now - _card_clicks.get(dedupe_key, 0.0) < 1.5:
                return _card_toast("info", "已处理该点击")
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
                "cardMessageId": message_id,
                "text": choice,
                "cardAction": True,
                "chatName": _chat_names.get(chat_id, ""),
            })
            m_q = re.match(r"^q(\d+):(\d+)$", choice)
            toast_msg = f"已选第 {m_q.group(1)} 题（选项 {m_q.group(2)}）" if m_q else f"已选择：{choice}"
            updated_card = None
            if state is not None:
                sections = state["card"].get("sections") or [state["card"]]
                if m_q:
                    s_idx = max(0, min(len(sections) - 1, int(m_q.group(1)) - 1))
                else:
                    s_idx = 0
                    for idx, sec in enumerate(sections):
                        if any(str(o.get("value")) == choice for o in (sec.get("options") or [])):
                            s_idx = idx
                            break
                state["selected"][s_idx] = choice
                all_done = len(state["selected"]) >= len(sections)
                if all_done:
                    state["locked"] = True
                    toast_msg = "已提交"
                updated_card = card_payload_10(state["card"], selected=state["selected"], locked=all_done)
            return _card_toast("success", toast_msg, card_data=updated_card)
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
                message_id = str(command.get("replyTo") or "") or last_message.get(chat, "")
                try:
                    t0 = time.perf_counter()
                    via = "bot"
                    text = str(command.get("text") or "")
                    chunks = 0
                    if text:
                        use_rich = bool(command.get("richPost"))
                        post_content = command.get("postContent") if isinstance(command.get("postContent"), dict) else None
                        for chunk in split_reply(text, MAX_REPLY_CHARS):
                            via = send_text(chat, chunk, message_id, rich_post=use_rich, post_content=post_content)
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
                message_id = str(command.get("replyTo") or "") or last_message.get(chat, "")
                try:
                    via, sent_mid = send_card(chat, command.get("card") or {}, message_id)
                    emit({"type": "sent", "id": req_id, "ok": True, "status": "sent", "via": via,
                          "messageId": sent_mid})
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
                all_chats = [c for c in identity_mode.chats() if chat_owner(c) != "bot"]
                if not all_chats:
                    time.sleep(2.0)
                    continue
                batch = all_chats if tick % 6 == 0 else list(all_chats[:3])
                tick += 1
                from concurrent.futures import ThreadPoolExecutor

                def _safe_poll(c: str):
                    try:
                        who = effective_identity_for(c)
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
                        parsed_poll_mentions: list[dict[str, Any]] = []
                        for rm in raw_mentions:
                            rkey = str(rm.get("key") or "")
                            rname = str(rm.get("name") or "")
                            roid = str(((rm.get("id") or {}).get("open_id") or ""))
                            if rkey == "@_all" or rname == "所有人":
                                if rkey and rkey in text:
                                    text = text.replace(rkey, "@所有人")
                            else:
                                if rkey and rkey in text and rname:
                                    text = text.replace(rkey, f"@{rname}")
                                parsed_poll_mentions.append({
                                    "key": rkey,
                                    "name": rname,
                                    "open_id": roid,
                                    "is_bot": bool(self_id and roid == self_id),
                                })
                        is_self = str(sender.get("id") or "") == self_id
                        if is_self and chat_owner(chat) != "bot" and not text.startswith("/"):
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
                                path = ""
                                if fkey:
                                    who = effective_identity_for(chat)
                                    try:
                                        if who == "bot":
                                            path = download_media_bot(api, mid, msg_type, fkey, fname)
                                        else:
                                            path = _download_as_user(mid, msg_type, fkey, fname)
                                    except Exception:
                                        # 身份下载失败时换另一个身份再试一次
                                        try:
                                            path = (download_media_bot(api, mid, msg_type, fkey, fname)
                                                    if who != "bot" else _download_as_user(mid, msg_type, fkey, fname))
                                        except Exception as exc:
                                            text = f"[收到{akind}，下载失败：{exc}]"
                                attachments.append({"kind": akind, "path": path or "", "fileKey": fkey,
                                                    "name": fname or (os.path.basename(path) if path else f"{mid}.{akind}"),
                                                    "messageId": mid, "downloaded": bool(path)})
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
                            "mentions": parsed_poll_mentions,
                            "isMentionAll": is_all,
                            "botMentioned": True if item.get("chat_type") != "group" else bot_mentioned,
                            "messageType": msg_type,
                            "chatName": chat_name(chat, "group" if item.get("chat_type") == "group" else "p2p"),
                            "self": is_self,
                        })
            except Exception as exc:
                emit({"type": "error", "error": f"poll: {exc}"})
            time.sleep(0.8)

    # 通道 2 (lark-cli poll_loop) 已退役：User 模式收发已全面切换至通道 3（Web API 实时 WS + HTTP）
    if os.getenv("SUGAR_LEGACY_USER_CLI_POLL", "0") == "1":
        threading.Thread(target=poll_loop, name="feishu-user-poll", daemon=True).start()

    def on_recalled(data) -> None:
        """11.1 #9 消息撤回事件：记录撤回日志，避免误触发新一轮对话。"""
        try:
            event = getattr(data, "event", None)
            mid = str(getattr(event, "message_id", "") or "")
            cid = str(getattr(event, "chat_id", "") or "")
            if cid and mid and last_message.get(cid) == mid:
                last_message.pop(cid, None)
            emit({"type": "recalled", "chatId": cid, "messageId": mid, "ts": int(time.time() * 1000)})
        except Exception:
            pass

    builder = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_event)
        .register_p2_card_action_trigger(on_card_action)
    )
    if hasattr(builder, "register_p2_im_message_recalled_v1"):
        builder = builder.register_p2_im_message_recalled_v1(on_recalled)
    handler = builder.build()
    ws = lark.ws.Client(settings.app_id, settings.app_secret, event_handler=handler, log_level=lark.LogLevel.INFO)
    display_name = _bot_name or str((feishu_openapi.get_bot_info() or {}).get("app_name") or "")
    emit({"type": "ready", "displayName": display_name})
    try:
        ws.start()
    except Exception as exc:
        emit({"type": "error", "error": f"ws: {exc}"})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
