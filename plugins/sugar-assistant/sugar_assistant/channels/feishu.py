"""飞书通道纯函数解析 + 配置（兼容导出，实际四通道路由在 apps/feishu/app.py）。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from ..models import Capabilities, ChannelId, ConversationRef, Inbound, Principal

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@dataclass
class FeishuSettings:
    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""
    group_require_mention: bool = True
    session_scope: str = "chat"
    allowed_open_ids: frozenset[str] = frozenset()
    allowed_chat_ids: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls) -> "FeishuSettings":
        def flag(name: str, default: bool) -> bool:
            raw = os.getenv(name)
            return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}

        def csv(name: str) -> frozenset[str]:
            return frozenset(x.strip() for x in os.getenv(name, "").split(",") if x.strip())

        stored = {}
        try:
            from .. import secrets as secret_store
            stored = secret_store.feishu_credentials()
        except Exception:
            stored = {}
        return cls(
            enabled=flag("FEISHU_ENABLED", False),
            app_id=(stored.get("app_id") or os.getenv("FEISHU_APP_ID", "")).strip(),
            app_secret=(stored.get("app_secret") or os.getenv("FEISHU_APP_SECRET", "")).strip(),
            group_require_mention=flag("FEISHU_GROUP_REQUIRE_MENTION", True),
            session_scope=(os.getenv("FEISHU_SESSION_SCOPE", "chat").strip() or "chat"),
            allowed_open_ids=csv("FEISHU_ALLOWED_OPEN_IDS"),
            allowed_chat_ids=csv("FEISHU_ALLOWED_CHAT_IDS"),
        )

    def validate(self) -> None:
        missing = [name for name, value in (("FEISHU_APP_ID", self.app_id), ("FEISHU_APP_SECRET", self.app_secret)) if not value]
        if missing:
            raise ValueError("飞书通道缺少配置：" + ", ".join(missing))


def _attr(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(str(raw or "{}"))
        return val if isinstance(val, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _post_locale(payload: dict[str, Any]) -> dict[str, Any]:
    """兼容飞书入站顶层 {title, content} 与出站 {zh_cn: {title, content}} 两种 post 结构。"""
    if isinstance(payload.get("content"), list):
        return payload
    return payload.get("zh_cn") or payload.get("en_us") or next(
        (v for v in payload.values() if isinstance(v, dict)), {}
    )


def extract_post_image_keys(raw: Any) -> list[str]:
    """11.1 #3 提取飞书 post 图文混排中的所有 image_key（按出现顺序）。"""
    payload = _parse_json_dict(raw)
    locale = _post_locale(payload)
    keys: list[str] = []
    for row in (locale or {}).get("content") or []:
        for item in (row if isinstance(row, list) else []):
            if isinstance(item, dict) and item.get("tag") == "img":
                key = str(item.get("image_key") or "").strip()
                if key:
                    keys.append(key)
    return keys


def _extract_card_summary(payload: dict[str, Any]) -> str:
    """11.1 #6 提取飞书卡片的结构化摘要（标题 + 正文片段 + 跳转链接）。"""
    parts: list[str] = []
    title = str(payload.get("title") or "").strip()
    if title:
        parts.append(f"[卡片] {title}")
    links: list[str] = []
    texts: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            tag = str(node.get("tag") or "")
            if tag in {"text", "lark_md", "markdown"} and node.get("text"):
                t = str(node["text"]).strip()
                if t and t != title:
                    texts.append(t)
            if node.get("content") and isinstance(node.get("content"), str) and tag in {"markdown", "lark_md", "plain_text"}:
                t = str(node["content"]).strip()
                if t and t != title:
                    texts.append(t)
            href = node.get("href") or node.get("url")
            if isinstance(href, str) and href.startswith(("http://", "https://")):
                links.append(href)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for it in node:
                walk(it)

    walk(payload)
    if texts:
        snippet = " / ".join(dict.fromkeys(texts))[:300]
        parts.append(snippet)
    if links:
        parts.append("链接：" + " ".join(list(dict.fromkeys(links))[:3]))
    return "\n".join(parts).strip() if parts else "[卡片消息]"


def _text_of(raw: Any, message_type: str) -> str:
    payload = _parse_json_dict(raw)
    if message_type == "text":
        return str(payload.get("text") or "").strip()
    if message_type == "post":
        locale = _post_locale(payload)
        lines: list[str] = []
        title = str((locale or {}).get("title") or "").strip()
        if title:
            lines.append(title)
        img_idx = 0
        for row in (locale or {}).get("content") or []:
            parts: list[str] = []
            for item in (row if isinstance(row, list) else []):
                if not isinstance(item, dict):
                    continue
                tag = item.get("tag")
                if tag in {"text", "a"}:
                    val = str(item.get("text") or "")
                    if val:
                        parts.append(val)
                elif tag == "at":
                    uid = str(item.get("user_id") or "").strip()
                    val = str(item.get("user_name") or item.get("text") or uid).strip()
                    if uid == "all" or val == "所有人":
                        parts.append("@所有人 ")
                    elif val:
                        token = val if val.startswith("@") else f"@{val}"
                        parts.append(f"{token} ")
                elif tag == "img" and item.get("image_key"):
                    img_idx += 1
                    parts.append(f"[图片#{img_idx}]")
            joined = "".join(parts)
            if joined:
                lines.append(joined)
        return "\n".join(lines).strip()
    if message_type == "interactive":
        return _extract_card_summary(payload)
    return ""


def _strip_leading_bot_token(text: str, tokens: list[str]) -> str:
    """仅剥离消息最开头触发用的 @机器人 占位符/名字，正文中间或末尾的 @ 保持原样。"""
    out = text
    changed = True
    while changed:
        changed = False
        stripped = out.lstrip()
        for tok in tokens:
            if not tok:
                continue
            if stripped.startswith(tok):
                after = stripped[len(tok):]
                if not after or after[0].isspace() or after[0] in {"/", "／", "，", ",", "。", ":", "：", "!", "！", "?", "？"}:
                    out = after.lstrip()
                    changed = True
                    break
    return out


def parse_event(payload: Any, *, bot_open_id: str = "", bot_name: str = "") -> Inbound:
    """把飞书事件 JSON 变成统一 Inbound，精确区分 @所有人、@本机器人 与 @其他成员（绝不误扣 @别人）。"""
    event = _attr(payload, "event", payload)
    message = _attr(event, "message")
    sender = _attr(event, "sender")
    if message is None or sender is None:
        raise ValueError("事件里缺少 sender/message")
    sender_id = _attr(sender, "sender_id", {}) or {}
    message_type = str(_attr(message, "message_type", "") or "")
    text = _text_of(_attr(message, "content", ""), message_type)
    raw_mentions = _attr(message, "mentions", []) or []
    mentions_list: list[dict[str, Any]] = []
    is_mention_all = False
    bot_mentioned = False

    bot_oid = str(bot_open_id or "").strip()
    bot_nm = str(bot_name or "").strip()
    has_bot_identity = bool(bot_oid or bot_nm)

    parsed_mentions: list[dict[str, Any]] = []
    for mention in raw_mentions:
        key = str(_attr(mention, "key", "") or "")
        name = str(_attr(mention, "name", "") or "")
        mid_obj = _attr(mention, "id", {}) or {}
        open_id = str(_attr(mid_obj, "open_id", "") or "")
        is_all = (key == "@_all" or name == "所有人")
        parsed_mentions.append({
            "key": key,
            "name": name,
            "open_id": open_id,
            "is_all": is_all,
        })

    non_all_mentions = [m for m in parsed_mentions if not m["is_all"]]
    leading_text = text.lstrip()

    bot_strip_tokens: list[str] = []
    for m in parsed_mentions:
        key = m["key"]
        name = m["name"]
        open_id = m["open_id"]
        if m["is_all"]:
            is_mention_all = True
            if key and key in text:
                text = text.replace(key, "@所有人")
            continue

        if has_bot_identity:
            is_self_bot = bool(
                (bot_oid and open_id and open_id == bot_oid)
                or (bot_nm and name and name == bot_nm)
            )
        else:
            # 未传入机器人身份时（兼容旧单测/离线解析）：仅把消息最开头首个 @ 视为触发机器人的 @，其余一律按 @别人 保留
            is_self_bot = bool(
                (key and leading_text.startswith(key))
                or (name and leading_text.startswith(f"@{name}"))
            ) and (len(non_all_mentions) == 1 or m is non_all_mentions[0])

        if is_self_bot:
            bot_mentioned = True
            if key:
                bot_strip_tokens.append(key)
            if name:
                bot_strip_tokens.append(f"@{name}")

        mentions_list.append({
            "key": key,
            "name": name,
            "open_id": open_id,
            "is_bot": is_self_bot,
        })

    # 先剥离消息最开头的 @本机器人 触发词；其余位置（含句中 @机器人 和全部 @别人）把 @_user_N 还原成 @名字
    if bot_strip_tokens:
        text = _strip_leading_bot_token(text, bot_strip_tokens)
    for m in mentions_list:
        key = m["key"]
        name = m["name"]
        if key and key in text:
            text = text.replace(key, f"@{name}" if name else key)

    text = "\n".join(" ".join(line.split()) for line in text.splitlines()).strip()

    chat_id = str(_attr(message, "chat_id", "") or "")
    chat_type = str(_attr(message, "chat_type", "p2p") or "p2p")
    thread_id = str(_attr(message, "thread_id", "") or "") or None
    open_id = str(_attr(sender_id, "open_id", "") or "")
    union_id = str(_attr(sender_id, "union_id", "") or "")
    return Inbound(
        channel=ChannelId("feishu", "default"),
        conversation=ConversationRef(chat_id=chat_id, kind="group" if chat_type != "p2p" else "p2p", thread_id=thread_id),
        sender=Principal("feishu", union_id or open_id or str(_attr(sender, "sender_id", "") or "")),
        message_id=str(_attr(message, "message_id", "") or ""),
        text=text,
        reply_to=str(_attr(message, "parent_id", "") or "") or None,
        mentions=mentions_list,
        is_mention_all=is_mention_all,
        raw={
            "message_type": message_type,
            "mentions": bool(raw_mentions),
            "botMentioned": True if chat_type == "p2p" else bot_mentioned,
            "sender_type": str(_attr(sender, "sender_type", "") or ""),
            "senderOpenId": open_id,
        },
    )


CAPABILITIES = Capabilities(
    text=True,
    markdown=True,
    media_in=frozenset({"image", "file", "voice", "video"}),
    media_out=frozenset({"image", "file", "sticker"}),
    threads=True,
    mentions=True,
    buttons=True,
    cards=True,
    reactions=True,
    proactive=True,
    group=True,
    max_reply_chars=3000,
    quota="rate",
)


def build_channel(settings: FeishuSettings | None = None):
    """装配飞书四通道聚合应用（兼容旧调用名 build_channel）。"""
    from ..apps.feishu import build_app

    return build_app(settings=settings)


def split_reply(text: str, limit: int = 3000) -> list[str]:
    """把长回复切成飞书能接受的多条：段落优先，超长段落硬切。"""
    body = str(text or "")
    if limit <= 0:
        limit = 3000
    if len(body) <= limit:
        return [body]
    chunks: list[str] = []
    buffer = ""
    for line in body.split("\n"):
        piece = line + "\n"
        if len(buffer) + len(piece) > limit and buffer:
            chunks.append(buffer.rstrip("\n"))
            buffer = ""
        while len(piece) > limit:
            chunks.append(piece[:limit])
            piece = piece[limit:]
        buffer += piece
    if buffer.strip():
        chunks.append(buffer.rstrip("\n"))
    return chunks or [body[:limit]]
