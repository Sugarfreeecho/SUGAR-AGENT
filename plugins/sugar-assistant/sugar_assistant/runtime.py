"""Core 编排：纯插件级业务大脑（零特定 IM 硬编码）。

顺序固定：
    群触发/回声门控 → 准入与定档 → 命令(带三档权限) → 幂等占位 → 提示卡回答
    → 会话映射(按 ID 目录 + 动态命名 + 人设热同步 + 首轮历史钩子) → 起一轮 → 投递

所有平台差异（飞书四通道降级、历史拉取、Reaction、出站净化、@成员补全）
均下沉到各自 apps/<channel>/ 适配器，Core 只通过统一契约与 Capabilities 调用。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from .admission import Admission
from .attachments_outbound import extract_outbound_attachments
from .checkpoints import CheckpointStore
from .commands import (
    HELP,
    TIER_LABELS,
    actor_command_tier,
    command_tier,
    parse_command,
    strip_leading_mentions,
)
from .delivery import DeliveryQueue
from .levels import axes_for, new_actor
from .models import Attachment, ChannelId, ConversationRef, Delivery, Inbound, Principal
from .opstore import OpStore
from .prompts import (
    Option,
    ParseResult,
    Prompt,
    PromptRegistry,
    Question,
    build_prompt,
    parse_reply,
)
from .quota import QuotaModel
from .sessionmap import HostPort, SessionMap
from .storage import JsonStore

RUNTIME_REV = "2026-12-03.v2"
_CARD_CHOICE = re.compile(r"^q(\d+):(\d+)$")
_GROUP_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s`\"'<>|)\]]{3,}")
_GROUP_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])(?:/(?:Users|home|etc|var|root|opt)/[^\s`\"'<>|)\]]+)")
_GROUP_SECRET_RE = re.compile(r"(?:Bearer\s+[A-Za-z0-9._\-]{12,}|(?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[A-Za-z0-9._\-]{8,}['\"]?)", re.I)
_GROUP_DANGEROUS_CMD_RE = re.compile(r"\b(?:rm\s+-rf\s+\S+|del\s+/[fqs]\s+\S+|Remove-Item\s+[^\n]*-Recurse[^\n]*-Force)", re.I)


def _redact_group_sensitive(text: str) -> str:
    """3.5 群聊正文脱敏：过滤本机绝对路径、密钥片段与高危删除命令，避免群聊外泄。"""
    if not text:
        return text
    out = _GROUP_SECRET_RE.sub("[敏感凭据已隐藏]", text)
    out = _GROUP_DANGEROUS_CMD_RE.sub("[高危命令已隐藏]", out)
    out = _GROUP_WIN_PATH_RE.sub("[本地路径已隐藏]", out)
    out = _GROUP_POSIX_PATH_RE.sub("[本地路径已隐藏]", out)
    return out
_ANSWER_HINT = ("其他", "其它", "跳过", "skip")
LOG = logging.getLogger("sugar_assistant.runtime")


def _looks_like_answer(text: str) -> bool:
    value = strip_leading_mentions(text).strip()
    if not value:
        return False
    if value.replace(" ", "").replace(",", "").replace("、", "").isdigit():
        return True
    return value.startswith(_ANSWER_HINT)


def split_chunks(text: str, limit: int = 3000) -> list[str]:
    """12.1-12.3 长消息分段：段落优先，不切断代码块，多段加（1/N）续接标记。"""
    body = str(text or "")
    if limit <= 0:
        limit = 3000
    if len(body) <= limit:
        return [body]

    raw_chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    in_fence = False
    fence_lang = ""

    def flush(closing: bool = False) -> None:
        nonlocal buf, buf_len
        if not buf:
            return
        chunk = "\n".join(buf)
        if closing:
            chunk += "\n```"
        raw_chunks.append(chunk)
        buf = []
        buf_len = 0

    budget = max(200, limit - 24)
    for line in body.split("\n"):
        stripped = line.strip()
        is_fence_line = stripped.startswith("```")
        addition = len(line) + (1 if buf else 0)
        if buf and buf_len + addition > budget:
            flush(closing=in_fence)
            if in_fence:
                opener = f"```{fence_lang}"
                buf.append(opener)
                buf_len = len(opener)
        if len(line) > budget and not buf:
            piece = line
            while len(piece) > budget:
                raw_chunks.append(piece[:budget])
                piece = piece[budget:]
            if piece:
                buf.append(piece)
                buf_len = len(piece)
        else:
            buf.append(line)
            buf_len += addition
        if is_fence_line:
            if not in_fence:
                in_fence = True
                fence_lang = stripped[3:].strip()
            else:
                in_fence = False
                fence_lang = ""

    flush(closing=in_fence)
    if len(raw_chunks) <= 1:
        return raw_chunks or [body[:limit]]
    total = len(raw_chunks)
    return [f"{chunk}\n\n（{idx}/{total}）" for idx, chunk in enumerate(raw_chunks, start=1)]


@dataclass
class HandleResult:
    ok: bool
    status: str  # accepted | duplicate | denied | command | prompt | prompt_invalid | busy | ignored | failed
    reason: str = ""
    op_id: str = ""
    session_id: str = ""
    reply: str = ""
    level: str = ""


class TransportRuntime:
    def __init__(
        self,
        *,
        host: HostPort,
        admission: Admission,
        sessions: SessionMap,
        ops: OpStore,
        prompts: PromptRegistry,
        quota: QuotaModel,
        delivery: DeliveryQueue,
        adapters: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.time,
        console: Any = None,
        owner_principals: set[str] | None = None,
        approval_principals: set[str] | None = None,
        channel_configs: dict[str, Any] | None = None,
        assistant_name: str = "",
    ) -> None:
        self.host = host
        self.admission = admission
        self.sessions = sessions
        self.ops = ops
        self.prompts = prompts
        self.quota = quota
        self.delivery = delivery
        self.adapters = adapters or {}
        self._clock = clock
        self.console = console
        self.defaults: dict = {}
        self.push_intermediate: bool = True
        self.max_private_progress: int = 0
        self.max_group_progress: int = 2
        self.owner_chat_id = ""
        self.owner_principals: set[str] = set(owner_principals or ())
        self.approval_principals: set[str] = set(approval_principals or ()) | set(self.owner_principals)
        self.channel_configs: dict[str, Any] = dict(channel_configs or {})
        self.assistant_name = assistant_name
        # 7.2 默认关闭无脑文本「收到」；仅当首步无正文直接调工具时由 relay 补开局回执
        self.ack_enabled = False
        self._last_ack: dict[str, float] = {}
        self._context_tokens: dict[tuple[str, str], str] = {}
        self._card_answers: dict[str, dict[int, int]] = {}
        self._completed_cards: dict[str, float] = {}                  # 已提交卡片 message_id -> ts，防止重复点按误触旧题
        self._shared_sessions: set[str] = set()
        self._persona_hashes: dict[str, str] = {}
        self._last_inbound_ref: dict[str, tuple[str, str, str]] = {}  # session_id -> (channel, chat_id, message_id)
        self._last_sender_name: dict[str, str] = {}                   # session_id -> display name
        self._last_sender_key: dict[str, str] = {}                    # session_id -> sender principal key（3.5 群提问限发起人）
        self._session_sources: dict[str, str] = {}                    # session_id -> last turn source
        self._rejected_approvals: dict[str, set[str]] = {}            # session_id -> {tool_key}
        self._expanded_replies: dict[str, str] = {}                   # 3.5 群聊精简摘要对应的完整正文缓存
        self._pending_deletes: dict[str, float] = {}                  # 10.4 /delete 二次确认窗口（60s）
        self._history_state: dict[str, dict[str, Any]] = {}           # 4.1 群历史消息按会话增量去重状态
        ops_path = getattr(getattr(ops, "_store", None), "path", "")
        cp_path = os.path.join(os.path.dirname(ops_path), "checkpoints.json") if ops_path else ""
        self.checkpoints: CheckpointStore | None = CheckpointStore(JsonStore(cp_path)) if cp_path else None

    # ------------------------------------------------------------------ 辅助判定
    def _is_owner(self, inbound: Inbound, level: str) -> bool:
        if level == "owner":
            return True
        if isinstance(inbound.raw, dict) and inbound.raw.get("self"):
            return True
        return (inbound.sender.key() in self.owner_principals
                or inbound.sender.user_id in self.owner_principals)

    def can_approve(self, sender_key: str, *, user_id: str = "", level: str = "") -> bool:
        """8.3.2 审批权限判定：账户主 -> 审批白名单 -> 其余一律拒绝。"""
        if level == "owner":
            return True
        if not self.approval_principals:
            return level in {"owner", "whitelist"}
        return (sender_key in self.approval_principals
                or (user_id and user_id in self.approval_principals))

    def is_rejected_approval(self, session_id: str, tool_key: str) -> bool:
        return bool(tool_key) and tool_key in self._rejected_approvals.get(session_id, set())

    def _chat_name_for(self, chat_id: str, channel: str = "") -> str:
        try:
            binding = self.sessions.find_by_chat(chat_id, channel=channel)
        except Exception:
            return ""
        return str(getattr(binding, "chat_name", "") or "")

    def _check_group_trigger(self, inbound: Inbound) -> str | None:
        """3.1 / 3.1.1 群触发三选一（at / all / off）与 @所有人 独立开关。"""
        if inbound.conversation.kind != "group":
            return None
        cfg = self.channel_configs.get(inbound.channel.channel)
        if cfg is None:
            return None
        trigger = str(getattr(cfg, "group_trigger", "at") or "at").lower()
        if trigger == "off":
            return "群聊自动回复已关闭"
        if trigger == "all":
            return None
        # trigger == "at"
        raw = inbound.raw if isinstance(inbound.raw, dict) else {}
        bot_mentioned = raw.get("botMentioned")
        if inbound.is_mention_all and not getattr(cfg, "allow_mention_all", False) and not bot_mentioned:
            return "@所有人 默认不触发回复"
        if bot_mentioned is False:
            return "群聊未 @ 助手"
        return None

    def _format_inbound_text(self, inbound: Inbound, adapter: Any) -> str:
        """组合引用原文、附件元数据（15.1 按需下载）、@ 成员补全与发送者画像。"""
        text = inbound.text or ""
        if adapter is not None and hasattr(adapter, "resolve_mentions") and inbound.conversation.kind == "group":
            try:
                text = adapter.resolve_mentions(inbound.conversation.chat_id, text, inbound.mentions)
            except Exception:
                pass
        blocks: list[str] = []
        # 5.2 自动匹配 persons.json 注入已知称呼与关系（不编造）
        if self.console is not None and hasattr(self.console, "persons"):
            probes = {
                s for s in (
                    (inbound.sender.display or "").strip(),
                    str((inbound.raw or {}).get("peerName") or "").strip() if isinstance(inbound.raw, dict) else "",
                    (inbound.sender.user_id or "").strip(),
                    (inbound.sender.key() or "").strip(),
                )
                if s
            }
            if probes:
                try:
                    for person in self.console.persons() or []:
                        keys = {str(person.get("name") or "").strip()}
                        single_alias = str(person.get("alias") or "").strip()
                        if single_alias:
                            for part in single_alias.replace("，", ",").split(","):
                                if part.strip():
                                    keys.add(part.strip())
                        for lst_key in ("aliases", "ids"):
                            for a in (person.get(lst_key) or []):
                                if str(a).strip():
                                    keys.add(str(a).strip())
                        keys.discard("")
                        if probes & keys:
                            rel = str(person.get("relation") or "").strip()
                            note = str(person.get("note") or "").strip()
                            hint = f"[发送者备注] {person.get('name')}"
                            if rel:
                                hint += f"（关系：{rel}）"
                            if note:
                                hint += f"：{note[:120]}"
                            blocks.append(hint)
                            break
                except Exception:
                    pass
        if inbound.quoted_text:
            qheader = f"[引用消息 message_id={inbound.reply_to}]" if inbound.reply_to else "[引用消息]"
            qblock = f"{qheader}\n{inbound.quoted_text}"
            resolved_q = inbound.raw.get("_resolvedQuotedAttachments") if isinstance(inbound.raw, dict) else None
            if isinstance(resolved_q, list) and resolved_q:
                qlines: list[str] = []
                for qa in resolved_q:
                    qkind = str(qa.get("kind") or "file")
                    qlabel = "引用图片" if qkind == "image" else "引用文件"
                    qpath = str(qa.get("path") or "")
                    if qa.get("downloaded") and qpath:
                        qlines.append(f"[{qlabel}] 已保存到本地：{qpath}")
                    else:
                        qname = str(qa.get("name") or qkind)
                        qfk = str(qa.get("file_key") or "")
                        qmid = str(qa.get("message_id") or inbound.reply_to or "")
                        qcid = inbound.conversation.chat_id or ""
                        fk_hint = f"，file_key={qfk}" if qfk else ""
                        mid_hint = f"，message_id={qmid}" if qmid else ""
                        cid_hint = f"，chat_id={qcid}" if qcid else ""
                        qlines.append(
                            f"[引用未下载文件] {qname}{fk_hint}{mid_hint}{cid_hint}（按需调用 feishu_file_download 下载）"
                        )
                if qlines:
                    qblock = qblock + "\n" + "\n".join(qlines)
            blocks.append(qblock)
        if text:
            blocks.append(text)
        if inbound.attachments:
            att_lines: list[str] = []
            for att in inbound.attachments:
                if att.downloaded and att.path:
                    label = {"image": "图片", "voice": "语音", "video": "视频", "sticker": "表情"}.get(att.kind, "文件")
                    att_lines.append(f"[{label}] 已保存到本地：{att.path}")
                else:
                    size_hint = f"，{round(att.size / (1024 * 1024), 2)}MB" if att.size >= 1024 * 1024 else (
                        f"，{att.size}B" if att.size else ""
                    )
                    key_hint = f"，file_key={att.file_key}" if att.file_key else ""
                    mid = att.message_id or inbound.message_id or ""
                    mid_hint = f"，message_id={mid}" if mid else ""
                    cid_hint = f"，chat_id={inbound.conversation.chat_id}" if inbound.conversation.chat_id else ""
                    if att.file_key and mid:
                        self._record_pending_attachment(
                            att.file_key,
                            message_id=mid,
                            chat_id=inbound.conversation.chat_id,
                            file_name=att.name or "",
                            kind=att.kind or "file",
                        )
                    att_lines.append(
                        f"[未下载文件] {att.name or att.kind}{size_hint}{key_hint}{mid_hint}{cid_hint}（按需调用 feishu_file_download 下载）"
                    )
            blocks.append("\n".join(att_lines))
        return "\n\n".join(blocks).strip()

    def _build_group_history(
        self,
        binding: Any,
        inbound: Inbound,
        adapter: Any,
        *,
        limit: int = 20,
    ) -> tuple[str, bool]:
        """4.1 群聊历史增量去重：仅返回尚未注入该会话的新消息，排除当轮触发消息与已注入/自身回复。"""
        sid = str(getattr(binding, "session_id", "") or "")
        state = self._history_state.get(sid)
        if state is None:
            state = {
                "seen_ids": list(getattr(binding, "history_seen_ids", []) or []),
                "seen_lines": [],
                "last_ts": int(getattr(binding, "history_last_ts", 0) or 0),
                "initialized": bool(getattr(binding, "history_initialized", False)),
            }
            if sid:
                self._history_state[sid] = state

        was_initialized = bool(state["initialized"])
        seen_id_list: list[str] = list(state["seen_ids"])
        seen_id_set = set(seen_id_list)
        seen_line_list: list[str] = list(state["seen_lines"])
        seen_line_set = set(seen_line_list)
        last_ts = int(state["last_ts"] or 0)

        current_ids = {
            str(mid).strip()
            for mid in [inbound.message_id, *(inbound.merged_message_ids or [])]
            if str(mid or "").strip()
        }

        def _remember_id(mid: str) -> None:
            if mid and mid not in seen_id_set:
                seen_id_set.add(mid)
                seen_id_list.append(mid)

        def _remember_line(line: str) -> None:
            if line and line not in seen_line_set:
                seen_line_set.add(line)
                seen_line_list.append(line)

        def _persist() -> None:
            state["seen_ids"] = seen_id_list[-200:]
            state["seen_lines"] = seen_line_list[-200:]
            state["last_ts"] = last_ts
            state["initialized"] = True
            updater = getattr(self.sessions, "update_history_cursor", None)
            key = str(getattr(binding, "key", "") or "")
            if callable(updater) and key:
                try:
                    updater(key, seen_ids=state["seen_ids"], last_ts=last_ts, initialized=True)
                except Exception:
                    pass

        # 优先使用结构化历史钩子（带 message_id / create_time / is_self），去重最精准
        from .channels.base import ChannelAppBase

        entries: list[dict[str, Any]] | None = None
        items_fn = getattr(adapter, "fetch_recent_history_items", None)
        base_items_fn = getattr(ChannelAppBase, "fetch_recent_history_items", None)
        adapter_overrides_items = (
            callable(items_fn)
            and getattr(type(adapter), "fetch_recent_history_items", None) is not base_items_fn
        )
        if adapter_overrides_items:
            try:
                raw_items = items_fn(inbound.conversation.chat_id, limit)
                if isinstance(raw_items, list):
                    entries = raw_items
            except Exception:
                entries = None

        if entries is not None:
            kept: list[str] = []
            batch_ids: set[str] = set()
            batch_lines: set[str] = set()
            max_ts = last_ts
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or "").strip()
                line = str(entry.get("line") or "").strip()
                try:
                    ets = int(entry.get("ts") or 0)
                except (TypeError, ValueError):
                    ets = 0
                if ets > max_ts:
                    max_ts = ets
                if not line:
                    if eid:
                        _remember_id(eid)
                    continue
                # 排除当轮触发消息本身
                if eid and eid in current_ids:
                    _remember_id(eid)
                    continue
                # 排除本会话已注入过或本批重复的 message_id
                if eid:
                    if eid in seen_id_set or eid in batch_ids:
                        continue
                    batch_ids.add(eid)
                else:
                    if line in seen_line_set or line in batch_lines:
                        continue
                # 非首轮时：排除本会话助手自身回复及早于高水位线的历史，避免干扰
                if was_initialized:
                    if entry.get("is_self"):
                        if eid:
                            _remember_id(eid)
                        continue
                    if last_ts > 0 and ets > 0 and ets < last_ts:
                        if eid:
                            _remember_id(eid)
                        continue
                kept.append(line)
                batch_lines.add(line)
                if eid:
                    _remember_id(eid)
                else:
                    _remember_line(line)
            for mid in current_ids:
                _remember_id(mid)
            last_ts = max_ts
            _persist()
            return "\n".join(kept), was_initialized

        # 兼容仅实现纯文本 fetch_recent_history 的通道适配器：按行去重并过滤当轮正文
        text_fn = getattr(adapter, "fetch_recent_history", None)
        if not callable(text_fn):
            return "", was_initialized
        try:
            raw_text = str(text_fn(inbound.conversation.chat_id, limit) or "").strip()
        except Exception:
            return "", was_initialized
        if not raw_text:
            for mid in current_ids:
                _remember_id(mid)
            _persist()
            return "", was_initialized

        cur_text = strip_leading_mentions(inbound.text or "").strip()
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        kept_lines: list[str] = []
        batch_seen: set[str] = set()
        for idx, line in enumerate(lines):
            if idx == len(lines) - 1 and cur_text and (line == cur_text or line.endswith(f": {cur_text}")):
                _remember_line(line)
                continue
            if line in seen_line_set or line in batch_seen:
                continue
            kept_lines.append(line)
            batch_seen.add(line)
            _remember_line(line)
        for mid in current_ids:
            _remember_id(mid)
        _persist()
        return "\n".join(kept_lines), was_initialized

    def _maybe_react(self, channel_name: str, chat_id: str, message_id: str, phase: str) -> None:
        """7.1 标签回执：仅对声明 reactions=True 的通道静默打标，绝不阻断主流程。"""
        adapter = self.adapters.get(channel_name)
        if adapter is None or not message_id:
            return
        caps = getattr(adapter, "capabilities", None)
        if not getattr(caps, "reactions", False):
            return
        react_fn = getattr(adapter, "react", None)
        if callable(react_fn):
            try:
                react_fn(chat_id, message_id, phase)
            except Exception:
                pass

    # ------------------------------------------------------------------ 入站
    def handle_inbound(self, inbound: Inbound) -> HandleResult:
        _t0 = self._clock()
        _lag = _t0 - float(getattr(inbound, "received_at", _t0) or _t0)
        if not getattr(self, "_rev_logged", False):
            self._rev_logged = True
            self._log("runtime_rev", rev=RUNTIME_REV)

        # 3.1 / 3.1.1 群触发策略（命令、卡片回调不受影响）
        if not (isinstance(inbound.raw, dict) and inbound.raw.get("cardAction")):
            skip_reason = self._check_group_trigger(inbound)
            if skip_reason:
                self._log("ignored", channel=inbound.channel.channel, reason=skip_reason)
                return HandleResult(ok=False, status="ignored", reason=skip_reason)

        decision = self.admission.check(inbound)
        if not decision.ok:
            self._log("denied", channel=inbound.channel.channel, reason=decision.reason)
            return HandleResult(ok=False, status="denied", reason=decision.reason)

        identity = decision.identity
        level = identity.level if identity else "stranger"
        is_owner = self._is_owner(inbound, level)

        op = self.ops.claim(inbound)
        if op is None:
            self._log("duplicate", channel=inbound.channel.channel, message_id=inbound.message_id)
            return HandleResult(ok=False, status="duplicate", reason="这条消息已经处理过", level=level)
        # 13 合并消息附带的其余 message_id 一并记入幂等索引，防止重投
        for extra_id in inbound.merged_message_ids:
            if extra_id and extra_id != inbound.message_id:
                extra = replace(inbound, message_id=extra_id, merged_message_ids=[])
                self.ops.claim(extra)
        self.ops.transition(op, "admitted")

        token = (inbound.raw or {}).get("contextToken") if isinstance(inbound.raw, dict) else None
        if token:
            self._context_tokens[(inbound.channel.channel, inbound.conversation.chat_id)] = str(token)

        # 9.1 / 9.4 / 9.5 斜杠命令（先剥群 @，再按三档权限校验）
        command = parse_command(inbound.text)
        if command is not None:
            reply = self._run_command(inbound, command, level, identity, is_owner=is_owner)
            self.ops.transition(op, "done")
            self._log("command", name=command.kind, queue_lag=round(_lag, 3),
                      cost=round(self._clock() - _t0, 3))
            return HandleResult(ok=True, status="command", op_id=op.id, reply=reply, level=level)

        # 有待答的提问/审批时，先做到期清理与卡片回答回填（9.5 先剥群 @）
        binding = self.sessions.get(self.sessions.key_for(inbound))
        self.expire_prompts()
        if binding is not None and not self.prompts.pending(binding.session_id):
            self.hydrate_prompts(binding.session_id)
        stripped_text = strip_leading_mentions(inbound.text)
        # 3.5 群聊精简摘要后，用户回「展开」直接补发完整原文（不另起模型轮次）
        if binding is not None and stripped_text in {"展开", "展开全文"}:
            cached_full = self._expanded_replies.pop(binding.session_id, "")
            if cached_full:
                self.on_host_event(binding.session_id, cached_full, kind="final",
                                   event_id=f"expand:{inbound.message_id}")
                self.ops.transition(op, "done")
                return HandleResult(ok=True, status="command", op_id=op.id,
                                    session_id=binding.session_id, level=level)
        is_card_action = bool(isinstance(inbound.raw, dict) and inbound.raw.get("cardAction"))
        card_msg_id = str((inbound.raw or {}).get("cardMessageId") or "").strip() if isinstance(inbound.raw, dict) else ""
        if is_card_action and card_msg_id and card_msg_id in self._completed_cards:
            self.ops.transition(op, "done")
            return HandleResult(ok=False, status="prompt_expired", op_id=op.id,
                                session_id=binding.session_id if binding else "",
                                reply="", level=level)
        card_choice = _CARD_CHOICE.match(stripped_text)
        if binding is not None and card_choice and self.prompts.pending(binding.session_id):
            first_prompt = self.prompts.pending(binding.session_id)[0]
            if (
                first_prompt.kind == "question"
                and first_prompt.in_group
                and first_prompt.initiator
                and inbound.sender.key() != first_prompt.initiator
                and not is_owner
            ):
                self.ops.transition(op, "done")
                return HandleResult(ok=False, status="denied", op_id=op.id,
                                    session_id=binding.session_id,
                                    reply="群聊提问仅限原发起人作答。", level=level)
            return self._apply_card_choice(inbound, binding.session_id, op,
                                           int(card_choice.group(1)), int(card_choice.group(2)), level)
        if is_card_action and (binding is None or not self.prompts.pending(binding.session_id)):
            self.ops.transition(op, "done")
            self._log("card_action_expired", session_id=binding.session_id if binding else "",
                      choice=stripped_text, by=inbound.sender.key())
            return HandleResult(ok=False, status="prompt_expired", op_id=op.id,
                                session_id=binding.session_id if binding else "",
                                reply="该交互卡片已提交或已过期，无需重复点击。", level=level)
        if binding is not None and self.prompts.pending(binding.session_id):
            pending_list = self.prompts.pending(binding.session_id)
            # 8.3.2 审批仅允许授权人员作答
            if len(pending_list) == 1 and pending_list[0].kind == "approval":
                if not self.can_approve(inbound.sender.key(), user_id=inbound.sender.user_id,
                                        level="owner" if is_owner else level):
                    if _looks_like_answer(stripped_text):
                        self.ops.transition(op, "done")
                        return HandleResult(ok=False, status="denied", op_id=op.id,
                                            session_id=binding.session_id,
                                            reply="你不在审批白名单内，无法操作该审批。", level=level)
            # 3.5 群聊提问仅限原发起人作答
            if len(pending_list) == 1 and pending_list[0].kind == "question":
                q_prompt = pending_list[0]
                if (
                    q_prompt.in_group
                    and q_prompt.initiator
                    and inbound.sender.key() != q_prompt.initiator
                    and not is_owner
                    and _looks_like_answer(stripped_text)
                ):
                    self.ops.transition(op, "done")
                    return HandleResult(ok=False, status="denied", op_id=op.id,
                                        session_id=binding.session_id,
                                        reply="群聊提问仅限原发起人作答。", level=level)
            prompt_before = pending_list[0] if pending_list else None
            parsed = self.answer(binding.session_id, stripped_text,
                                 quoted=(inbound.conversation.chat_id, inbound.reply_to) if inbound.reply_to else None)
            if parsed.ok:
                self.ops.transition(op, "done")
                matched_prompt = next((p for p in pending_list if p.id == parsed.prompt_id), prompt_before)
                elapsed_ms = round(max(0.0, self._clock() - matched_prompt.created_at) * 1000) if matched_prompt else 0
                self._log("prompt_answered", session_id=binding.session_id, prompt_id=parsed.prompt_id,
                          by=inbound.sender.key(), decision=(parsed.payload or {}).get("decision", ""),
                          operation=(matched_prompt.tool_key if matched_prompt else ""), elapsed_ms=elapsed_ms)
                return HandleResult(ok=True, status="prompt", op_id=op.id,
                                    session_id=binding.session_id, reply="已提交。", level=level)
            if _looks_like_answer(stripped_text):
                self.ops.transition(op, "done")
                return HandleResult(ok=False, status="prompt_invalid", op_id=op.id,
                                    session_id=binding.session_id, reason=parsed.error,
                                    reply=parsed.error, level=level)

        adapter = self.adapters.get(inbound.channel.channel)
        # 统一将发送者/私聊对端的占位名（如 用户063000）归一为真实姓名（如 吴淑舸），覆盖开局回执、会话名与人物卡
        if adapter is not None and hasattr(adapter, "normalize_peer_name"):
            try:
                if inbound.sender.display:
                    norm_disp = str(adapter.normalize_peer_name(inbound.sender.display) or "").strip()
                    if norm_disp and norm_disp != inbound.sender.display:
                        inbound.sender = Principal(inbound.sender.channel, inbound.sender.user_id, display=norm_disp)
                if isinstance(inbound.raw, dict):
                    for rk in ("peerName", "chatName"):
                        rv = str(inbound.raw.get(rk) or "").strip()
                        if rv and (rk != "chatName" or inbound.conversation.kind != "group"):
                            nrv = str(adapter.normalize_peer_name(rv) or "").strip()
                            if nrv and nrv != rv:
                                inbound.raw[rk] = nrv
            except Exception:
                pass
        mode = "group" if inbound.conversation.kind == "group" else "private"
        persona_text = self._persona_text(mode)
        title = self._title_for(inbound, assistant_name=self.assistant_name, adapter=adapter)
        binding, created = self.sessions.resolve(inbound, title=title, system_prompt=persona_text)

        # 6.2 人设热更新：已存在会话检测到人设变更时同步到下一轮
        persona_sig = hashlib.sha1(persona_text.encode("utf-8")).hexdigest()[:12]
        if created:
            self._persona_hashes[binding.session_id] = persona_sig
        elif self._persona_hashes.get(binding.session_id) != persona_sig:
            updater = getattr(self.host, "update_system_prompt", None)
            if callable(updater):
                updater(binding.session_id, persona_text)
            self._persona_hashes[binding.session_id] = persona_sig

        # 15.1 / 15.4 准入通过后的直接触发消息：自动下载 <30MB 的图片与文件（以及引用图片），并归拢到 work_dir/downloads/
        self._auto_download_trigger_attachments(binding.session_id, inbound, adapter)
        self._relocate_inbound_attachments(binding.session_id, inbound)
        self._index_downloaded_attachments(inbound)
        # 格式化消息（引用 + 附件元数据 + @ 补全）
        body_text = self._format_inbound_text(inbound, adapter)

        # 10.5.2 / 10.5.3 断点续跑：存在未完结中断断点且用户说「继续」时自动打续跑轮次标记
        if self.checkpoints is not None and stripped_text in {"继续", "继续吧", "继续执行", "resume", "continue"}:
            cont_text, cp = self.checkpoints.build_continuation_prompt(binding.session_id, body_text)
            if cp is not None:
                body_text = cont_text
                self._log("checkpoint_resume", session_id=binding.session_id, prev_op=cp.get("op_id", ""),
                          reason=cp.get("reason", ""))

        # 4.1 仅群聊按需拉取并去重增量注入历史消息；私聊上下文已在会话自身完整保存，不拉取 IM 历史
        if inbound.conversation.kind == "group" and adapter is not None:
            past, is_incremental = self._build_group_history(binding, inbound, adapter, limit=20)
            if past:
                header = (
                    "[上次对话以来的群新消息，供参考（按时间正序）]"
                    if is_incremental
                    else "[群历史消息，供参考（按时间正序）]"
                )
                body_text = f"{header}\n{past}\n\n[当前消息]\n{body_text}"
                self._log("history_loaded", channel=inbound.channel.channel,
                          chat=inbound.conversation.chat_id[-10:], lines=past.count("\n") + 1,
                          incremental=is_incremental)

        # 14.1 群聊忙时：必须在把当前 op 写入 session_id 之前查上一条活跃 op，避免误判为同一人
        if inbound.conversation.kind == "group":
            previous = self.ops.by_session(binding.session_id)
            same_sender = bool(previous and previous.principal == inbound.sender.key())
            can_interrupt = same_sender or is_owner or level == "whitelist"
            state = getattr(self.host, "session_state", None)
            if state is not None and not can_interrupt and state(binding.session_id).get("stream_active"):
                self.ops.force(op.id, "failed")
                self._log("busy", channel=inbound.channel.channel, session_id=binding.session_id)
                return HandleResult(ok=False, status="busy", session_id=binding.session_id,
                                    reply="上一条还在跑，已为你排队等待或发 /stop", level=level)

        self.ops.transition(op, "queued", session_id=binding.session_id)
        if inbound.conversation.kind == "group":
            self._ensure_shared(binding.session_id)

        actor = new_actor(level, subject="sugar-assistant:owner", channel=inbound.channel.channel)
        try:
            self.host.submit(binding.session_id, body_text, op_id=op.id, actor=actor)
        except Exception as exc:
            reason = str(exc)
            self._log("submit_error", channel=inbound.channel.channel, reason=reason[:200],
                      session_id=binding.session_id)
            stale = any(key in reason.lower() for key in ("session not found", "another identity"))
            if not stale:
                self.ops.transition(op, "failed")
                return HandleResult(ok=False, status="failed",
                                    reason=f"起一轮失败：{reason}", op_id=op.id, level=level)
            self.sessions.drop(self.sessions.key_for(inbound))
            binding, _created = self.sessions.resolve(inbound, title=title, system_prompt=persona_text)
            self._log("rebind", channel=inbound.channel.channel, session_id=binding.session_id)
            try:
                self.host.submit(binding.session_id, body_text, op_id=op.id, actor=actor)
            except Exception as retry_exc:
                self.ops.transition(op, "failed")
                self._log("failed", channel=inbound.channel.channel, reason=str(retry_exc)[:300],
                          session_id=binding.session_id)
                return HandleResult(ok=False, status="failed",
                                    reason=f"起一轮失败：{retry_exc}", op_id=op.id, level=level)

        self.ops.transition(op, "running")
        if self.checkpoints is not None:
            self.checkpoints.record_running(
                binding.session_id,
                op_id=op.id,
                text=inbound.text or body_text[:300],
                channel=inbound.channel.channel,
                chat_id=inbound.conversation.chat_id,
                source=inbound.source or "im",
            )
        self._last_inbound_ref[binding.session_id] = (
            inbound.channel.channel, inbound.conversation.chat_id, inbound.message_id
        )
        sender_name = inbound.sender.display or (
            str((inbound.raw or {}).get("peerName") or "") if isinstance(inbound.raw, dict) else ""
        )
        if sender_name and adapter is not None and hasattr(adapter, "normalize_peer_name"):
            try:
                sender_name = str(adapter.normalize_peer_name(sender_name) or "").strip() or sender_name
            except Exception:
                pass
        if sender_name:
            self._last_sender_name[binding.session_id] = sender_name
        self._last_sender_key[binding.session_id] = inbound.sender.key()
        self._session_sources[binding.session_id] = inbound.source or "im"
        self._rejected_approvals.pop(binding.session_id, None)
        # 7.1 标签回执：收到即加轻量表情标记
        self._maybe_react(inbound.channel.channel, inbound.conversation.chat_id, inbound.message_id, "received")
        self._maybe_ack(inbound, binding.session_id)
        self._log("accepted", channel=inbound.channel.channel, level=level,
                  session_id=binding.session_id, message_id=inbound.message_id)
        return HandleResult(ok=True, status="accepted", op_id=op.id, session_id=binding.session_id, level=level)

    # ------------------------------------------------------------------ 出站
    def reply_now(self, inbound: Inbound, text: str) -> None:
        """命令/立即提示类回复：修复传入 ChannelId 而非 str。"""
        adapter = self.adapters.get(inbound.channel.channel)
        if adapter is None:
            self._log("delivery", status="failed", channel=inbound.channel.channel,
                      message_kind="command", detail="通道未装配")
            return
        body = text
        sanitizer = getattr(adapter, "sanitize_outbound", None)
        if callable(sanitizer):
            body = sanitizer(body, kind="command")
        delivery = Delivery(
            id=f"cmd-{int(self._clock() * 1000)}",
            channel=inbound.channel,
            conversation=ConversationRef(chat_id=inbound.conversation.chat_id, kind=inbound.conversation.kind),
            kind="final",
            text=body,
            idempotency_key=f"cmd:{inbound.message_id}:{abs(hash(text)) % 10**6}",
            meta={
                "context_token": self._context_tokens.get((inbound.channel.channel, inbound.conversation.chat_id), ""),
                "chat_name": self._chat_name_for(inbound.conversation.chat_id, inbound.channel.channel),
            },
        )
        _t0 = self._clock()
        result = adapter.send(delivery)
        elapsed = round(self._clock() - _t0, 3)
        self._log("delivery", status=getattr(result.outcome, "value", "sent") if hasattr(result, "outcome") else "sent",
                  channel=inbound.channel.channel, message_kind="command",
                  detail=f"{getattr(result, 'outcome', '')} {elapsed}s {(getattr(result, 'detail', '') or '')}"[:200])

    AUTO_DOWNLOAD_MAX_BYTES = 30 * 1024 * 1024  # 直接触发消息中的图片/文件 <30MB 自动下载

    def _state_data_dir(self) -> str:
        ops_path = getattr(getattr(self.ops, "_store", None), "path", "")
        return os.path.dirname(str(ops_path)) if ops_path else ""

    def _lookup_downloaded_by_key(self, file_key: str, *, message_id: str = "") -> str:
        """在 downloads_index.json 中按 message_id:file_key 或纯 file_key 查找已存在的本地文件。"""
        base_dir = self._state_data_dir()
        if not base_dir or not file_key:
            return ""
        idx_path = os.path.join(base_dir, "downloads_index.json")
        try:
            with open(idx_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return ""
        except Exception:
            return ""
        candidates: list[dict] = []
        if message_id and isinstance(data.get(f"{message_id}:{file_key}"), dict):
            candidates.append(data[f"{message_id}:{file_key}"])
        if isinstance(data.get(file_key), dict):
            candidates.append(data[file_key])
        for k, v in data.items():
            if isinstance(v, dict) and (k == file_key or str(k).endswith(f":{file_key}")):
                candidates.append(v)
        for item in candidates:
            p = str(item.get("path") or "").strip()
            if p and os.path.isfile(p) and os.path.getsize(p) > 0:
                return os.path.abspath(p)
        return ""

    def _record_downloaded_index(self, file_key: str, abs_path: str, *, message_id: str = "") -> None:
        base_dir = self._state_data_dir()
        if not base_dir or not file_key or not abs_path or not os.path.isfile(abs_path):
            return
        idx_path = os.path.join(base_dir, "downloads_index.json")
        try:
            with open(idx_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        key = f"{message_id}:{file_key}" if message_id else file_key
        data[key] = {
            "path": os.path.abspath(abs_path),
            "ts": time.time(),
            "bytes": os.path.getsize(abs_path),
        }
        try:
            with open(idx_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _index_downloaded_attachments(self, inbound: Inbound) -> None:
        """把本轮已落盘的入站附件与引用附件统一写入去重索引，方便后续只凭 file_key 秒复用。"""
        for att in inbound.attachments:
            if att.downloaded and att.path and att.file_key and os.path.isfile(att.path):
                mid = att.message_id or inbound.message_id or ""
                self._record_downloaded_index(att.file_key, att.path, message_id=mid)
                if mid:
                    self._record_pending_attachment(
                        att.file_key,
                        message_id=mid,
                        chat_id=inbound.conversation.chat_id,
                        file_name=att.name or os.path.basename(att.path),
                        kind=att.kind or "file",
                    )
        resolved_q = inbound.raw.get("_resolvedQuotedAttachments") if isinstance(inbound.raw, dict) else None
        if isinstance(resolved_q, list):
            for qa in resolved_q:
                if qa.get("downloaded") and qa.get("path") and qa.get("file_key") and os.path.isfile(str(qa["path"])):
                    self._record_downloaded_index(
                        str(qa["file_key"]),
                        str(qa["path"]),
                        message_id=str(qa.get("message_id") or inbound.reply_to or ""),
                    )

    def _download_via_adapter(
        self,
        adapter: Any,
        *,
        message_id: str,
        file_key: str,
        kind: str,
        file_name: str,
        target_dir: str,
        chat_id: str,
        max_bytes: int,
    ) -> str:
        if adapter is None or not hasattr(adapter, "download_attachment"):
            return ""
        try:
            return str(
                adapter.download_attachment(
                    message_id,
                    file_key,
                    kind=kind,
                    file_name=file_name,
                    target_dir=target_dir,
                    chat_id=chat_id,
                    max_bytes=max_bytes,
                )
                or ""
            )
        except TypeError:
            try:
                return str(
                    adapter.download_attachment(
                        message_id,
                        file_key,
                        kind=kind,
                        file_name=file_name,
                        target_dir=target_dir,
                    )
                    or ""
                )
            except Exception:
                return ""
        except Exception:
            return ""

    def _auto_download_trigger_attachments(self, session_id: str, inbound: Inbound, adapter: Any) -> None:
        """准入通过后的直接触发消息：
        1. 消息自身携带的图片与任意文件，只要 <30MB 自动下载到本地 downloads/（≥30MB 留给 feishu_file_download 按需下载）；
        2. 引用消息中的附件全部登记到 pending_attachments.json；若引用的是图片（<30MB）自动下载或复用缓存。
        """
        roots = self._allowed_outbound_roots(session_id)
        dl_dir = os.path.join(roots[0], "downloads") if roots else ""
        chat_id = inbound.conversation.chat_id or ""

        # 1) 直接触发消息里的附件（图片 + 任意文件 < 30MB 自动下载）
        for att in inbound.attachments:
            if att.downloaded and att.path and os.path.isfile(att.path):
                continue
            if not att.file_key:
                continue
            mid = att.message_id or inbound.message_id or ""
            if mid:
                self._record_pending_attachment(
                    att.file_key,
                    message_id=mid,
                    chat_id=chat_id,
                    file_name=att.name or "",
                    kind=att.kind or "file",
                )
            cached = self._lookup_downloaded_by_key(att.file_key, message_id=mid)
            if cached:
                att.path = cached
                att.downloaded = True
                att.size = os.path.getsize(cached)
                continue
            if att.size >= self.AUTO_DOWNLOAD_MAX_BYTES:
                continue
            if not mid:
                continue
            path = self._download_via_adapter(
                adapter,
                message_id=mid,
                file_key=att.file_key,
                kind=att.kind or "file",
                file_name=att.name or "",
                target_dir=dl_dir,
                chat_id=chat_id,
                max_bytes=self.AUTO_DOWNLOAD_MAX_BYTES,
            )
            if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                att.path = os.path.abspath(path)
                att.downloaded = True
                att.size = os.path.getsize(att.path)

        # 2) 引用消息里的附件：全部登记元数据，引用图片（<30MB）自动下载或复用缓存
        quoted_raw: list[dict] = []
        if isinstance(inbound.raw, dict) and isinstance(inbound.raw.get("quotedAttachments"), list):
            for item in inbound.raw["quotedAttachments"]:
                if isinstance(item, dict) and item.get("file_key"):
                    quoted_raw.append(dict(item))
        if not quoted_raw and inbound.quoted_text:
            for m in re.finditer(r"\[图片:(img_[^\]\s，,]+)\]", inbound.quoted_text):
                quoted_raw.append({
                    "kind": "image",
                    "file_key": m.group(1),
                    "name": f"{inbound.reply_to or 'quoted'}.jpg",
                    "message_id": inbound.reply_to or "",
                })
        if not quoted_raw:
            return

        resolved_quoted: list[dict] = []
        seen_qkeys: set[str] = set()
        for qa in quoted_raw:
            qfk = str(qa.get("file_key") or "").strip()
            if not qfk or qfk in seen_qkeys:
                continue
            seen_qkeys.add(qfk)
            qkind = str(qa.get("kind") or ("image" if qfk.startswith("img_") else "file"))
            qmid = str(qa.get("message_id") or inbound.reply_to or "").strip()
            qname = str(qa.get("name") or "").strip()
            qsize = int(qa.get("size") or 0)
            if qmid:
                self._record_pending_attachment(
                    qfk,
                    message_id=qmid,
                    chat_id=chat_id,
                    file_name=qname,
                    kind=qkind,
                )
            cached = self._lookup_downloaded_by_key(qfk, message_id=qmid)
            if cached:
                resolved_quoted.append({
                    "kind": qkind, "file_key": qfk, "message_id": qmid,
                    "name": qname or os.path.basename(cached), "path": cached, "downloaded": True,
                })
                continue
            if qkind == "image" and qmid and qsize < self.AUTO_DOWNLOAD_MAX_BYTES:
                path = self._download_via_adapter(
                    adapter,
                    message_id=qmid,
                    file_key=qfk,
                    kind="image",
                    file_name=qname or f"{qmid}.jpg",
                    target_dir=dl_dir,
                    chat_id=chat_id,
                    max_bytes=self.AUTO_DOWNLOAD_MAX_BYTES,
                )
                if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                    abs_p = os.path.abspath(path)
                    resolved_quoted.append({
                        "kind": qkind, "file_key": qfk, "message_id": qmid,
                        "name": qname or os.path.basename(abs_p), "path": abs_p, "downloaded": True,
                    })
                    continue
            resolved_quoted.append({
                "kind": qkind, "file_key": qfk, "message_id": qmid,
                "name": qname or qfk, "path": "", "downloaded": False,
            })
        if isinstance(inbound.raw, dict) and resolved_quoted:
            inbound.raw["_resolvedQuotedAttachments"] = resolved_quoted

    def _record_pending_attachment(
        self,
        file_key: str,
        *,
        message_id: str,
        chat_id: str,
        file_name: str = "",
        kind: str = "file",
    ) -> None:
        """15.1 登记待按需下载的附件索引，供 MCP 下载工具免翻日志秒查 message_id/chat_id。"""
        ops_path = getattr(getattr(self.ops, "_store", None), "path", "")
        if not ops_path:
            return
        idx_path = os.path.join(os.path.dirname(ops_path), "pending_attachments.json")
        try:
            with open(idx_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[file_key] = {
            "message_id": message_id,
            "chat_id": chat_id,
            "file_name": file_name,
            "kind": kind,
            "ts": time.time(),
        }
        # 保留最近 200 条
        if len(data) > 200:
            items = sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))[-200:]
            data = dict(items)
        try:
            with open(idx_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def _relocate_inbound_attachments(self, session_id: str, inbound: Inbound) -> None:
        """15.4 将入站已下载的本地图片/附件统一归拢到当前会话 work_dir/downloads/。"""
        if not inbound.attachments:
            return
        roots = self._allowed_outbound_roots(session_id)
        if not roots:
            return
        dl_dir = os.path.join(roots[0], "downloads")
        norm_dl = os.path.normcase(os.path.realpath(dl_dir))
        for att in inbound.attachments:
            if not (att.downloaded and att.path and os.path.isfile(att.path)):
                continue
            real_src = os.path.realpath(att.path)
            try:
                if os.path.commonpath([os.path.normcase(real_src), norm_dl]) == norm_dl:
                    continue
            except ValueError:
                pass
            try:
                os.makedirs(dl_dir, exist_ok=True)
                dest = os.path.join(dl_dir, os.path.basename(real_src))
                if not os.path.exists(dest):
                    try:
                        shutil.move(real_src, dest)
                    except OSError:
                        shutil.copy2(real_src, dest)
                att.path = dest
            except OSError:
                continue

    def _allowed_outbound_roots(self, session_id: str) -> list[str]:
        roots: list[str] = []

        def _add(candidate: Any) -> None:
            p = str(candidate or "").strip()
            if p and os.path.isdir(p) and p not in roots:
                roots.append(p)

        try:
            state = self.host.session_state(session_id) if hasattr(self.host, "session_state") else {}
            if isinstance(state, dict):
                _add(state.get("work_dir"))
                _add(state.get("cwd"))
                _add(state.get("workspace"))
                cfg_obj = state.get("config") if isinstance(state.get("config"), dict) else {}
                _add(cfg_obj.get("work_dir"))
                _add(cfg_obj.get("cwd"))
        except Exception:
            pass
        ws_cfg = (self.defaults or {}).get("workspace") if isinstance(self.defaults, dict) else {}
        if isinstance(ws_cfg, dict):
            _add(ws_cfg.get("path"))
            if not roots and str(ws_cfg.get("mode") or "host") == "host":
                try:
                    from . import panel as _panel

                    _add(_panel.host_workspace())
                except Exception:
                    pass
        return roots

    def _recent_sent_paths(self, chat_id: str, existing: list[Attachment]) -> list[str]:
        sent = [a.path for a in existing if a.path]
        try:
            from . import paths as _paths

            idx_path = os.path.join(_paths.data_dir(), "sent_attachments.json")
            if os.path.exists(idx_path):
                with open(idx_path, encoding="utf-8") as fh:
                    rows = json.load(fh) or []
                now = self._clock()
                for row in rows:
                    if isinstance(row, dict) and row.get("chat_id") == chat_id and now - float(row.get("ts") or 0) < 120:
                        if row.get("path"):
                            sent.append(str(row["path"]))
        except Exception:
            pass
        return sent

    def on_host_event(self, session_id: str, text: str, *, kind: str = "final", event_id: str = "",
                      card: dict | None = None, to_chat: str = "",
                      attachments: list[Attachment] | None = None,
                      source: str = "") -> Delivery | None:
        # 10.5.4 来源闸门：桌面端/WebUI 主动发起的轮次严禁推往 IM
        effective_source = source or self._session_sources.get(session_id, "im")
        if effective_source in {"desktop", "webui"}:
            self._log("push_blocked", session_id=session_id, source=effective_source, reason="桌面端轮次不推IM")
            return None

        if event_id:
            marker = (session_id, event_id, kind)
            seen = getattr(self, "_delivered_events", None)
            if seen is None:
                seen = set()
                self._delivered_events = seen
            if marker in seen:
                return None
            seen.add(marker)

        conversation_key = self.sessions.current_conversation(session_id)
        if conversation_key is None:
            return None
        op = self.ops.by_session(session_id)

        channel, chat_id = self._split_key(conversation_key)
        target_chat = to_chat or chat_id
        # 16.4 出站目标白名单：只能发往已绑定会话或配置的机主私聊（防文件/消息泄露）
        if to_chat and to_chat != chat_id and to_chat != self.owner_chat_id:
            if not self.sessions.is_bound_target(channel.channel, to_chat):
                self._log("outbound_blocked", channel=channel.channel, chat=to_chat[-10:], reason="目标未绑定")
                return None

        ctx_token = self._context_tokens.get((channel.channel, target_chat))
        charge = self.quota.charge(conversation_key, token=ctx_token)
        if charge.exhausted:
            return None

        adapter = self.adapters.get(channel.channel)
        caps = getattr(adapter, "capabilities", None)
        body = text if not charge.warn else f"{text}\n\n（{charge.hint or '通道快用完了，回我一句就能续期。'}）"
        sanitizer = getattr(adapter, "sanitize_outbound", None)
        if callable(sanitizer):
            body = sanitizer(body, kind=kind)
        conv_kind = self.sessions.kind_of(conversation_key) or "p2p"
        if conv_kind == "group" and not to_chat and kind in {"final", "progress", "error"}:
            body = _redact_group_sensitive(body)

        # 按 Capabilities 决定是否附带卡片（根治微信/QQ 收到 card 超时 20s）
        effective_card = card if (card and (getattr(caps, "buttons", False) or getattr(caps, "cards", False))) else None

        # 10.5.6 / 11.3 / 11.4 出站正文自动抽安全交付附件（仅限当前会话/工作区目录，防敏感文件与本轮重复）
        merged_attachments: list[Attachment] = list(attachments or [])
        if kind == "final" and not effective_card and body:
            allowed_roots = self._allowed_outbound_roots(session_id)
            already_sent = self._recent_sent_paths(target_chat, merged_attachments)
            media_out = getattr(caps, "media_out", frozenset({"image", "file"})) if caps is not None else frozenset({"image", "file"})
            extracted = extract_outbound_attachments(
                body,
                allowed_roots=allowed_roots,
                already_sent=already_sent,
                media_out=media_out,
            )
            if extracted.attachments:
                merged_attachments.extend(extracted.attachments)
            if extracted.notices:
                body = body.rstrip() + "\n\n" + "\n".join(extracted.notices)

        # 12.1-12.3 长文本分段（非卡片且超限时切段，不切断代码块）
        max_chars = int(getattr(caps, "max_reply_chars", 3000) or 3000)
        chunks = [body] if (effective_card or not body) else split_chunks(body, max_chars)

        last_delivery: Delivery | None = None
        for idx, chunk in enumerate(chunks):
            chunk_attachments = list(merged_attachments) if idx == len(chunks) - 1 else []
            idem = (f"{event_id}:{idx}" if event_id and len(chunks) > 1
                    else (event_id or (f"{op.id}:{kind}:{idx}" if op else "")))
            delivery = Delivery(
                id=f"d-{int(self._clock() * 1000)}-{len(self.delivery.pending)}-{idx}",
                channel=channel,
                conversation=ConversationRef(chat_id=target_chat, kind=self.sessions.kind_of(conversation_key) or "p2p"),  # type: ignore[arg-type]
                kind=kind,  # type: ignore[arg-type]
                text=chunk,
                attachments=chunk_attachments,
                idempotency_key=idem,
                meta={
                    "context_token": ctx_token or "",
                    "chat_name": self._chat_name_for(target_chat, channel.channel),
                },
            )
            if effective_card and idx == 0:
                delivery.meta["card"] = effective_card
            elif getattr(caps, "markdown", False) and chunk:
                delivery.meta["rich_post"] = True
            self.delivery.enqueue(delivery)
            self.delivery.pump()
            # 11.3 附件发送失败降级链：原生附件失败时自动改发纯文本+本地路径说明，绝不因附件错误丢失正文
            if chunk_attachments and delivery.status in {"failed", "unreachable"}:
                names = ", ".join(a.name or os.path.basename(a.path) for a in chunk_attachments)
                paths_str = "; ".join(a.path for a in chunk_attachments if a.path)
                fb_text = (chunk.rstrip() + f"\n\n（原生附件 {names} 发送失败：{delivery.last_error or '上传受限'}，已保留本地路径：{paths_str}）").strip()
                fb = Delivery(
                    id=f"d-fb-{int(self._clock() * 1000)}-{idx}",
                    channel=channel,
                    conversation=delivery.conversation,
                    kind=kind,  # type: ignore[arg-type]
                    text=fb_text,
                    attachments=[],
                    idempotency_key=f"{idem}:txtfb" if idem else "",
                    meta=dict(delivery.meta),
                )
                self.delivery.enqueue(fb)
                self.delivery.pump()
                delivery = fb
            self._log("delivery", status=delivery.status, channel=delivery.channel.channel,
                      via=delivery.via or delivery.channel.channel, message_kind=kind,
                      chat=target_chat[-10:], detail=(delivery.last_error or "")[:200])
            last_delivery = delivery

        if kind == "final" and last_delivery is not None and last_delivery.status in {"acked", "readback"}:
            # 7.1 标签回执：轮末完成打标
            ref = self._last_inbound_ref.get(session_id)
            if ref:
                self._maybe_react(ref[0], ref[1], ref[2], "done")
            if self.checkpoints is not None:
                self.checkpoints.mark_done(session_id)
            if op is not None:
                try:
                    self.ops.transition(op, "done")
                except ValueError:
                    pass
        elif kind == "final" and last_delivery is not None and last_delivery.status in {"failed", "unreachable"}:
            # 10.5.8 推不出去不假装成功，落盘待恢复后补推
            if self.checkpoints is not None:
                self.checkpoints.save_failed_delivery(
                    session_id,
                    text=text,
                    kind=kind,
                    event_id=event_id,
                    error=last_delivery.last_error or last_delivery.status,
                )
        return last_delivery

    def handle_background_event(self, session_id: str, event: dict[str, Any], *,
                                realtime_active: bool = False) -> Delivery | None:
        """10.5.4 / 10.5.5 / 10.5.9 / 16.7 后台/续跑轮次四道闸补推（只推终态正文或失败说明，绝不暴露内部过程）。"""
        if realtime_active or not session_id or not isinstance(event, dict):
            return None
        kind = str(event.get("type") or "")
        if kind not in {"final", "assistant_final_committed", "run_failed", "error"}:
            return None
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if kind == "assistant_final_committed":
            meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            if not meta.get("is_final", True):
                return None
        # 闸门 ②：默认拦截、白名单放行（严禁把桌面端/WebUI 或未标注来源的普通会话轮次推往 IM）
        source = str(event.get("source") or payload.get("source") or "").strip().lower()
        allowed_bg_sources = {"schedule", "scheduler", "cron", "automation", "subagent", "continuation", "resume", "im"}
        if source not in allowed_bg_sources:
            self._log("push_blocked", session_id=session_id, source=source or "unknown",
                      reason="后台补推仅白名单放行明确后台/IM来源，已拦截桌面端或未标注来源")
            return None
        # 闸门 ④：仅对已绑定 IM 会话补推
        if self.sessions.current_conversation(session_id) is None:
            return None
        run_id = str(event.get("run_id") or payload.get("run_id") or "")
        if kind in {"run_failed", "error"}:
            reason = str(event.get("content") or event.get("error") or payload.get("message") or "后台任务执行失败").strip()
            return self.on_host_event(
                session_id,
                f"后台任务未能完成：{reason[:300]}",
                kind="error",
                event_id=f"bg-err:{run_id or int(self._clock())}",
                source=source or "schedule",
            )
        text = str(event.get("content") or payload.get("ui_content") or payload.get("content") or "").strip()
        if not text:
            return None
        return self.on_host_event(
            session_id,
            text,
            kind="final",
            event_id=run_id or f"bg-final:{int(self._clock())}",
            source=source or "schedule",
        )

    def expire_prompts(self) -> list[Prompt]:
        """8.3.6 / 8.4 处理过期审批与提问：私聊审批自动拒绝并告知，群聊静默取消。"""
        expired = self.prompts.expire_due()
        for prompt in expired:
            if prompt.kind == "approval":
                submit = getattr(self.host, "resolve_prompt", None)
                if callable(submit):
                    try:
                        submit(prompt, {"decision": "deny"})
                    except Exception:
                        pass
                if prompt.tool_key:
                    self._rejected_approvals.setdefault(prompt.session_id, set()).add(prompt.tool_key)
                elapsed_ms = round(max(0.0, self._clock() - prompt.created_at) * 1000)
                self._log("approval_timeout", session_id=prompt.session_id, prompt_id=prompt.id,
                          in_group=prompt.in_group, operation=prompt.tool_key, elapsed_ms=elapsed_ms)
                # 8.3.6 群聊审批超时不往群里刷「审批超时」；私聊才告知
                if not prompt.in_group:
                    self.on_host_event(prompt.session_id, "审批已超时（180 秒无人响应），操作已自动拒绝。",
                                       kind="status", event_id=f"approval-timeout:{prompt.id}")
        return expired

    def answer(self, session_id: str, text: str, *, quoted: tuple[str, str] | None = None) -> ParseResult:
        pending = self.prompts.pending(session_id)
        result = parse_reply(text, pending, quoted_message=quoted, registry=self.prompts)
        if not result.ok:
            return result
        prompt = next((p for p in pending if p.id == result.prompt_id), None)
        if prompt is None:
            return ParseResult(ok=False, error="提示已失效")
        submit = getattr(self.host, "resolve_prompt", None)
        if submit is None:
            return ParseResult(ok=False, error="宿主缺少 resolve_prompt")
        try:
            submit(prompt, result.payload)
        except Exception as exc:
            return ParseResult(ok=False, error=str(exc))
        if prompt.kind == "approval" and (result.payload or {}).get("decision") == "deny" and prompt.tool_key:
            # 8.3.5 被拒后本轮不再重复弹同一操作
            self._rejected_approvals.setdefault(session_id, set()).add(prompt.tool_key)
        self.prompts.close(prompt.id)
        return result

    def hydrate_prompts(self, session_id: str) -> int:
        lister = getattr(self.host, "list_pending_questions", None)
        if lister is None:
            return 0
        added = 0
        for row in lister(session_id) or []:
            interaction_id = str(row.get("interaction_id") or "")
            if not interaction_id or self.prompts.get(interaction_id) is not None:
                continue
            questions = [
                Question(
                    question_id=str(item.get("question_id") or f"q{i + 1}"),
                    header=str(item.get("header") or ""),
                    text=str(item.get("question") or item.get("text") or ""),
                    options=[Option(str(opt.get("option_id")), str(opt.get("label") or opt.get("option_id")))
                             for opt in (item.get("options") or [])],
                    multi_select=bool(item.get("multi_select")),
                )
                for i, item in enumerate(row.get("questions") or [])
            ]
            if questions:
                self.prompts.add(build_prompt(kind="question", session_id=session_id,
                                              prompt_id=interaction_id, questions=questions))
                added += 1
        return added

    def _apply_card_choice(self, inbound: Inbound, session_id: str, op, q_index: int, o_index: int,
                           level: str) -> HandleResult:
        prompt = self.prompts.pending(session_id)[0]
        if not 1 <= q_index <= len(prompt.questions):
            return HandleResult(ok=False, status="prompt_invalid", reply="题号不对", level=level)
        question = prompt.questions[q_index - 1]
        if not 1 <= o_index <= len(question.options):
            return HandleResult(ok=False, status="prompt_invalid",
                                reply=f"第 {q_index} 题只有 {len(question.options)} 个选项", level=level)
        choices = self._card_answers.setdefault(prompt.id, {})
        choices[q_index] = o_index
        remaining = len(prompt.questions) - len(choices)
        if remaining > 0:
            self.ops.transition(op, "done")
            # 卡片按钮点击飞书已即时弹 Toast，不再同步发中间文字消息阻塞下一题连点
            is_card = bool(isinstance(inbound.raw, dict) and inbound.raw.get("cardAction"))
            return HandleResult(ok=True, status="prompt", session_id=session_id,
                                reply="" if is_card else f"已记录第 {q_index} 题，还剩 {remaining} 题", level=level)
        text = " ".join(str(choices[i]) for i in range(1, len(prompt.questions) + 1))
        parsed = self.answer(session_id, text)
        self._card_answers.pop(prompt.id, None)
        card_msg_id = str((inbound.raw or {}).get("cardMessageId") or "").strip() if isinstance(inbound.raw, dict) else ""
        if card_msg_id:
            self._completed_cards[card_msg_id] = self._clock()
            if len(self._completed_cards) > 500:
                cutoff = self._clock() - 3600
                self._completed_cards = {k: v for k, v in self._completed_cards.items() if v >= cutoff}
        self.ops.transition(op, "done")
        if parsed.ok:
            self._log("prompt_answered", session_id=session_id, prompt_id=parsed.prompt_id,
                      by=inbound.sender.key(), via="card_button")
            return HandleResult(ok=True, status="prompt", session_id=session_id, reply="已提交。", level=level)
        return HandleResult(ok=False, status="prompt_invalid", session_id=session_id,
                            reason=parsed.error, reply=parsed.error, level=level)

    # ------------------------------------------------------------------ 命令
    def _run_command(self, inbound: Inbound, command, level: str, identity, *, is_owner: bool = False) -> str:
        need = command_tier(command.kind)
        have = actor_command_tier(level, is_owner=is_owner)
        if have < need:
            self._log("command_denied", command=command.kind, need=need, have=have,
                      by=inbound.sender.key(), level=level)
            return (f"命令 /{command.kind} 需要会话控制 {need} 档（{TIER_LABELS.get(need, str(need))}），"
                    f"你当前身份为 {level}（会话控制 {have} 档）。")

        if command.kind == "help":
            return HELP
        if command.kind == "whoami":
            tag = "owner" if is_owner else level
            axes = axes_for(tag).as_dict()
            return f"你是 {inbound.sender.key()}，身份：{tag}；四轴 {axes}"
        if command.kind == "new":
            key = self.sessions.key_for(inbound)
            existing = self.sessions.get(key)
            chat_name = (
                (str(inbound.raw.get("chatName") or "").strip() if isinstance(inbound.raw, dict) else "")
                or (existing.chat_name if existing else "")
            )
            self.sessions.drop(key)
            base_title = self._title_for(
                inbound,
                assistant_name=self.assistant_name,
                adapter=self.adapters.get(inbound.channel.channel),
                fallback_name=chat_name,
            )
            custom = (command.arg or "").strip()
            title = f"{base_title} · {custom}" if custom else base_title
            work_dir = self.sessions.resolve_work_dir(inbound)
            session_id = self.host.create_session(
                title=title, subject="sugar-assistant:owner",
                system_prompt=self._persona_text("group" if inbound.conversation.kind == "group" else "private"),
                shared=inbound.conversation.kind == "group",
                work_dir=work_dir,
            )
            self.sessions.bind(key, session_id, title=title, principal=inbound.sender.key(),
                               kind=inbound.conversation.kind, chat_name=chat_name, work_dir=work_dir)
            return f"已开新对话：{title}"
        if command.kind == "list":
            sessions = self.host.list_sessions()
            if not sessions:
                return "还没有对话。"
            lines = ["最近的对话："]
            for index, item in enumerate(sessions[:10], start=1):
                title = str(item.get("title") or item.get("name") or "(无标题)")
                lines.append(f"{index}. {title}")
            lines.append("回 /use N 切过去")
            return "\n".join(lines)
        if command.kind == "use":
            sessions = self.host.list_sessions()
            try:
                index = int(command.arg)
            except (TypeError, ValueError):
                return "用法：/use 2（数字来自 /list）"
            if not 1 <= index <= len(sessions):
                return f"只有 {len(sessions)} 个对话"
            item = sessions[index - 1]
            session_id = str(item.get("session_id") or item.get("id") or "")
            if not session_id:
                return "这个对话没有 id，切不过去"
            title = str(item.get("title") or item.get("name") or "(无标题)")
            self.sessions.bind(self.sessions.key_for(inbound), session_id, title=title,
                               principal=inbound.sender.key(), kind=inbound.conversation.kind)
            if inbound.conversation.kind == "group":
                self._ensure_shared(session_id)
            return f"已切到：{title}"
        if command.kind == "stop":
            session_id = self.sessions.session_for_conversation(self.sessions.key_for(inbound))
            if not session_id:
                return "当前没有正在跑的对话"
            self.host.interrupt(session_id)
            if self.checkpoints is not None:
                self.checkpoints.mark_interrupted(session_id, reason="stop")
            return "已中止这一轮"
        if command.kind == "delete":
            # 10.4 删档必须经二次确认（60s 内 /delete confirm），避免与 /new 混淆
            key = self.sessions.key_for(inbound)
            existing = self.sessions.get(key)
            if existing is None:
                return "当前会话尚未绑定任何档案。"
            now = self._clock()
            arg = (command.arg or "").strip().lower()
            pending_ts = self._pending_deletes.get(key, 0.0)
            if arg in {"confirm", "yes", "确认"} and pending_ts and (now - pending_ts) <= 60.0:
                self._pending_deletes.pop(key, None)
                self.sessions.drop(key)
                if self.checkpoints is not None:
                    self.checkpoints.mark_done(existing.session_id)
                self._log("session_deleted", key=key, session_id=existing.session_id, by=inbound.sender.key())
                return f"已删除当前会话绑定档案（原会话「{existing.title}」已解绑）。下次发消息将重新建档。"
            self._pending_deletes[key] = now
            return (f"危险操作：将解绑并清理当前会话档案「{existing.title}」。"
                    "若只想新开上下文请用 /new；确认删除请在 60 秒内发送 /delete confirm。")
        if command.kind == "history":
            return self._history(inbound, command.arg)
        if command.kind in {"models", "model"}:
            return self._model(inbound, command.arg)
        if command.kind == "dir":
            return self._dir(inbound, command.arg)
        if command.kind == "rename":
            sid = self._session_id(inbound)
            if not sid:
                return "当前还没有对话"
            name = (command.arg or "").strip()[:160]
            if not name:
                return "用法：/rename 新名称"
            try:
                self.host.rename_session(sid, name)
            except Exception as exc:
                return f"改名失败：{exc}"
            return f"会话已改名为「{name}」"
        if command.kind == "identity":
            from . import identity as identity_mode

            arg = (command.arg or "").strip().lower()
            if not arg:
                return f"当前发送身份：{identity_mode.current()}（可选 bot / user）"
            try:
                result = identity_mode.set_mode(arg)
            except ValueError as exc:
                return str(exc)
            self._log("identity", mode=result["mode"], chats=result.get("chats"), by=inbound.sender.key())
            if result.get("changed"):
                identity_mode.request_reload(delay=1.5)
            hint = "" if result["mode"] == "bot" else "；user 模式需要配置要轮询的会话（CLI：identity set user --chat oc_xxx）"
            return f"身份已切到 {result['mode']}{hint}"
        return HELP

    # ------------------------------------------------------------------ 命令实现
    def _session_id(self, inbound: Inbound) -> str:
        return self.sessions.session_for_conversation(self.sessions.key_for(inbound)) or ""

    def _history(self, inbound: Inbound, arg: str) -> str:
        sid = self._session_id(inbound)
        if not sid:
            return "当前还没有对话"
        try:
            limit = max(1, min(int(arg or 10), 50))
        except ValueError:
            limit = 10
        try:
            data = self.host.call("session.history", {"session_id": sid, "limit": limit})
        except Exception as exc:
            return f"读历史失败：{exc}"
        rows = data.get("events") or data.get("messages") or data.get("items") or []
        lines: list[str] = []
        for row in rows[-limit:]:
            role = str(row.get("role") or row.get("type") or "")
            content = str(row.get("content") or row.get("text") or "").strip().replace("\n", " ")
            if content:
                lines.append(f"{role}：{content[:120]}")
        return "\n".join(lines[-limit:]) or "最近没有消息"

    def _model(self, inbound: Inbound, arg: str) -> str:
        profiles = self._profiles()
        if not profiles:
            return "宿主没有可用的模型档案"
        if not arg:
            return "\n".join(f"{i}. {p['name']}（{p['id']}）" for i, p in enumerate(profiles, 1))
        target = arg.strip()
        if target.isdigit() and 1 <= int(target) <= len(profiles):
            target = profiles[int(target) - 1]["id"]
        sid = self._session_id(inbound)
        if not sid:
            return "当前还没有对话"
        try:
            self.host.call("session.update", {"session_id": sid, "model_profile_id": target})
        except Exception as exc:
            return f"切模型失败：{exc}"
        return f"已切到模型 {target}（下一轮生效）"

    def _dir(self, inbound: Inbound, arg: str) -> str:
        sid = self._session_id(inbound)
        if not sid:
            return "当前还没有对话"
        if not arg:
            try:
                data = self.host.call("session.get", {"session_id": sid})
                summary = data.get("session") or {}
                return f"工作目录：{summary.get('work_dir') or summary.get('cwd') or '跟随宿主默认'}"
            except Exception as exc:
                return f"读目录失败：{exc}"
        try:
            self.host.call("session.update", {"session_id": sid, "work_dir": arg.strip()})
        except Exception as exc:
            return f"切目录失败：{exc}"
        return f"工作目录已切到 {arg.strip()}（下一轮生效）"

    @staticmethod
    def _profiles() -> list[dict]:
        import json
        from pathlib import Path

        from . import paths

        path = Path(paths.PROJECT_ROOT) / ".config" / "model_profiles.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        items = raw if isinstance(raw, list) else (raw.get("profiles") or list(raw.values()))
        rows = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("enabled") is False:
                continue
            rows.append({"id": str(item["id"]), "name": str(item.get("name") or item.get("model") or item["id"])})
        return rows

    # ------------------------------------------------------------------ 工具
    def _persona_text(self, mode: str = "private") -> str:
        persona = self.console.persona() if self.console is not None else {}
        blocks: list[str] = []
        prompt = str(persona.get("prompt") or "").strip()
        if prompt:
            blocks.append(prompt)
        override = (persona.get("modes") or {}).get(mode) or {}
        lines: list[str] = []
        if override.get("identity"):
            lines.append(f"你的身份：{override['identity']}")
        if override.get("tone"):
            lines.append(f"说话风格：{override['tone']}")
        rules = [line.strip("- ").strip() for line in str(override.get("rules") or "").splitlines() if line.strip()]
        if rules:
            lines.append("硬规则：")
            lines.extend(f"- {rule}" for rule in rules)
        if lines:
            blocks.append("\n".join(lines))
        if mode == "group":
            blocks.append(
                "即时通讯回复规范：\n"
                "- 群聊回复必须极简克制：先给结论再列要点，默认 3-5 句、300 字以内（超 500 字会被截断），不刷屏。\n"
                "- 除非明确要求，不要在聊天正文里贴本机绝对路径、内部日志文件名或工具名。"
            )
        else:
            blocks.append(
                "即时通讯回复规范：\n"
                "- 当前是聊天窗口，不是长篇报告：先用 1-2 句给核心结论，再列 3-5 条以内关键要点，默认控制在 300-500 字以内。\n"
                "- 细节较多时点到为止，末尾补一句「需要展开哪部分告诉我」，不要一口气输出上千字长文。\n"
                "- 除非用户明确要求，不要在聊天正文末尾贴本机绝对路径、内部日志文件名或工具名。"
            )
        return "\n\n".join(blocks)

    def reconcile_stale_ops(self, *, stale_seconds: float = 600.0) -> list[dict]:
        report: list[dict] = []
        for op in self.ops.stale(stale_seconds):
            matched = False
            if op.session_id and op.text:
                try:
                    page = self.host.call("session.history", {"session_id": op.session_id, "limit": 100})
                    probe = op.text[:30]
                    matched = any(probe in str(item.get("content") or item.get("text") or "")
                                  for item in (page.get("messages") or []))
                except Exception as exc:
                    self._log("reconcile_error", op_id=op.id, reason=str(exc)[:200])
            status = "done" if matched else "expired"
            self.ops.force(op.id, status)
            if self.checkpoints is not None and op.session_id:
                if matched:
                    self.checkpoints.mark_done(op.session_id)
                else:
                    self.checkpoints.mark_interrupted(op.session_id, reason="crash")
            report.append({"op_id": op.id, "session_id": op.session_id, "status": status})
            self._log("reconcile", op_id=op.id, status=status, session_id=op.session_id)
        return report

    def _ensure_shared(self, session_id: str) -> None:
        if not session_id or session_id in self._shared_sessions:
            return
        try:
            self.host.call("session.update", {"session_id": session_id, "shared": True})
            self._shared_sessions.add(session_id)
        except Exception as exc:
            self._log("share_failed", session_id=session_id, reason=str(exc)[:200])

    def _log(self, kind: str, **fields: Any) -> None:
        if self.console is not None:
            try:
                self.console.log(kind, **fields)
            except Exception:
                pass

    def _maybe_ack(self, inbound: Inbound, session_id: str) -> None:
        if not self.ack_enabled:
            return
        key = self.sessions.key_for(inbound)
        now = self._clock()
        if now - self._last_ack.get(key, 0) < 10:
            return
        self._last_ack[key] = now
        self.on_host_event(session_id, "收到，正在处理…", kind="ack")

    @staticmethod
    def _is_user_identity(inbound: Inbound) -> bool:
        """判断本次会话对应的身份是否为用户操作账号（User 通道），否则为机器人（Bot）。"""
        if str(inbound.channel.account or "").strip().lower() == "user":
            return True
        if isinstance(inbound.raw, dict) and str(inbound.raw.get("via") or "").strip().lower() in {"web_api_ws", "web_api"}:
            return True
        if str(inbound.conversation.chat_id or "").strip().isdigit():
            return True
        return False

    @staticmethod
    def _resolve_identity_name(adapter: Any, *, account: str) -> str:
        if adapter is None or not hasattr(adapter, "assistant_display_name"):
            return ""
        try:
            return str(adapter.assistant_display_name(account=account) or "").strip()
        except TypeError:
            try:
                return str(adapter.assistant_display_name() or "").strip()
            except Exception:
                return ""
        except Exception:
            return ""

    @staticmethod
    def _title_for(inbound: Inbound, *, assistant_name: str = "", adapter: Any = None, fallback_name: str = "") -> str:
        """1.1 / 1.4 会话名 = <身份名>群聊/私聊-<群名/对方名>。
        - Bot 身份：用机器人显示名（如 小Sugar，可被 assistant_name 覆盖）；
        - User 身份：用操作账号真实姓名（如 吴淑舸）。
        """
        is_user = TransportRuntime._is_user_identity(inbound)
        if is_user:
            identity_name = TransportRuntime._resolve_identity_name(adapter, account="user") or assistant_name
        else:
            identity_name = assistant_name or TransportRuntime._resolve_identity_name(adapter, account="bot")
        identity_name = identity_name or "小Sugar"

        name = ""
        if isinstance(inbound.raw, dict):
            name = str(inbound.raw.get("chatName") or "").strip()
            if not name and inbound.conversation.kind != "group":
                name = str(inbound.raw.get("peerName") or "").strip()
        if not name and inbound.conversation.kind != "group":
            name = (inbound.sender.display or "").strip()
        if not name and fallback_name:
            name = str(fallback_name).strip()
        if name and adapter is not None and hasattr(adapter, "normalize_peer_name"):
            try:
                name = str(adapter.normalize_peer_name(name) or "").strip() or name
            except Exception:
                pass
        if not name:
            # 1.4 取不到显示名时退用 ID 后 6 位，既不为空也不露纯长 ID
            raw_id = str(inbound.conversation.chat_id or inbound.sender.user_id or "").strip()
            tail = re.sub(r"[^A-Za-z0-9]", "", raw_id)[-6:]
            name = tail
        if inbound.conversation.kind == "group":
            return f"{identity_name}群聊-{name}" if name else f"{identity_name}群聊"
        return f"{identity_name}私聊-{name}" if name else f"{identity_name}私聊"

    @staticmethod
    def _split_key(conversation_key: str) -> tuple[ChannelId, str]:
        parts = conversation_key.split(":")
        channel = parts[0] if parts else "unknown"
        account = parts[1] if len(parts) > 1 else "default"
        rest = ":".join(parts[2:]) if len(parts) > 2 else ""
        chat_id = rest.split("#")[0] if rest else ""
        return ChannelId(channel, account), chat_id
