"""Core 编排：纯插件级业务大脑（零特定 IM 硬编码）。

顺序固定：
    群触发/回声门控 → 准入与定档 → 命令(带三档权限) → 幂等占位 → 提示卡回答
    → 会话映射(按 ID 目录 + 动态命名 + 人设热同步 + 首轮历史钩子) → 起一轮 → 投递

所有平台差异（飞书四通道降级、历史拉取、Reaction、出站净化、@成员补全）
均下沉到各自 apps/<channel>/ 适配器，Core 只通过统一契约与 Capabilities 调用。
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from .admission import Admission
from .commands import (
    HELP,
    TIER_LABELS,
    actor_command_tier,
    command_tier,
    parse_command,
    strip_leading_mentions,
)
from .delivery import DeliveryQueue
from .levels import new_actor
from .models import Attachment, ChannelId, ConversationRef, Delivery, Inbound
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

RUNTIME_REV = "2026-12-03.v2"
_CARD_CHOICE = re.compile(r"^q(\d+):(\d+)$")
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
        self._shared_sessions: set[str] = set()
        self._persona_hashes: dict[str, str] = {}
        self._last_inbound_ref: dict[str, tuple[str, str, str]] = {}  # session_id -> (channel, chat_id, message_id)
        self._last_sender_name: dict[str, str] = {}                   # session_id -> display name
        self._session_sources: dict[str, str] = {}                    # session_id -> last turn source
        self._rejected_approvals: dict[str, set[str]] = {}            # session_id -> {tool_key}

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
        if inbound.quoted_text:
            blocks.append(f"[引用消息]\n{inbound.quoted_text}")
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
                    att_lines.append(f"[未下载文件] {att.name or att.kind}{size_hint}{key_hint}（按需调用下载工具）")
            blocks.append("\n".join(att_lines))
        return "\n\n".join(blocks).strip()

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
        card_choice = _CARD_CHOICE.match(stripped_text)
        if binding is not None and card_choice and self.prompts.pending(binding.session_id):
            return self._apply_card_choice(inbound, binding.session_id, op,
                                           int(card_choice.group(1)), int(card_choice.group(2)), level)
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
            parsed = self.answer(binding.session_id, stripped_text,
                                 quoted=(inbound.conversation.chat_id, inbound.reply_to) if inbound.reply_to else None)
            if parsed.ok:
                self.ops.transition(op, "done")
                self._log("prompt_answered", session_id=binding.session_id, prompt_id=parsed.prompt_id,
                          by=inbound.sender.key(), decision=(parsed.payload or {}).get("decision", ""))
                return HandleResult(ok=True, status="prompt", op_id=op.id,
                                    session_id=binding.session_id, reply="已提交。", level=level)
            if _looks_like_answer(stripped_text):
                self.ops.transition(op, "done")
                return HandleResult(ok=False, status="prompt_invalid", op_id=op.id,
                                    session_id=binding.session_id, reason=parsed.error,
                                    reply=parsed.error, level=level)

        adapter = self.adapters.get(inbound.channel.channel)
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

        # 格式化消息（引用 + 附件元数据 + @ 补全）
        body_text = self._format_inbound_text(inbound, adapter)

        # 4.1 新会话首轮通过 App 钩子拉取最近历史（Core 不硬编码飞书）
        if created and adapter is not None and hasattr(adapter, "fetch_recent_history"):
            try:
                past = adapter.fetch_recent_history(inbound.conversation.chat_id, 20)
            except Exception:
                past = ""
            if past:
                body_text = f"[历史消息，供参考（按时间正序）]\n{past}\n\n[当前消息]\n{body_text}"
                self._log("history_loaded", channel=inbound.channel.channel,
                          chat=inbound.conversation.chat_id[-10:], lines=past.count("\n") + 1)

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
        self._last_inbound_ref[binding.session_id] = (
            inbound.channel.channel, inbound.conversation.chat_id, inbound.message_id
        )
        sender_name = inbound.sender.display or (
            str((inbound.raw or {}).get("peerName") or "") if isinstance(inbound.raw, dict) else ""
        )
        if sender_name:
            self._last_sender_name[binding.session_id] = sender_name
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

        # 按 Capabilities 决定是否附带卡片（根治微信/QQ 收到 card 超时 20s）
        effective_card = card if (card and (getattr(caps, "buttons", False) or getattr(caps, "cards", False))) else None

        # 12.1-12.3 长文本分段（非卡片且超限时切段，不切断代码块）
        max_chars = int(getattr(caps, "max_reply_chars", 3000) or 3000)
        chunks = [body] if (effective_card or not body) else split_chunks(body, max_chars)

        last_delivery: Delivery | None = None
        for idx, chunk in enumerate(chunks):
            chunk_attachments = list(attachments or []) if idx == len(chunks) - 1 else []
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
            self.delivery.enqueue(delivery)
            self.delivery.pump()
            self._log("delivery", status=delivery.status, channel=delivery.channel.channel,
                      via=delivery.via or delivery.channel.channel, message_kind=kind,
                      chat=target_chat[-10:], detail=(delivery.last_error or "")[:200])
            last_delivery = delivery

        if kind == "final" and last_delivery is not None and last_delivery.status in {"acked", "readback"}:
            # 7.1 标签回执：轮末完成打标
            ref = self._last_inbound_ref.get(session_id)
            if ref:
                self._maybe_react(ref[0], ref[1], ref[2], "done")
            if op is not None:
                try:
                    self.ops.transition(op, "done")
                except ValueError:
                    pass
        return last_delivery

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
                self._log("approval_timeout", session_id=prompt.session_id, prompt_id=prompt.id, in_group=prompt.in_group)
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
            return HandleResult(ok=True, status="prompt", session_id=session_id,
                                reply=f"已记录第 {q_index} 题，还剩 {remaining} 题", level=level)
        text = " ".join(str(choices[i]) for i in range(1, len(prompt.questions) + 1))
        parsed = self.answer(session_id, text)
        self._card_answers.pop(prompt.id, None)
        self.ops.transition(op, "done")
        if parsed.ok:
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
            return (f"命令 /{command.kind} 需要{TIER_LABELS.get(need, str(need))}权限（{need} 档），"
                    f"你当前身份为 {level}（命令 {have} 档）。")

        if command.kind == "help":
            return HELP
        if command.kind == "whoami":
            axes = identity.axes.as_dict() if identity else {}
            tag = "owner" if is_owner else level
            return f"你是 {inbound.sender.key()}，身份：{tag}（命令 {have} 档）；四轴 {axes}"
        if command.kind == "new":
            key = self.sessions.key_for(inbound)
            self.sessions.drop(key)
            title = command.arg or "新对话"
            work_dir = self.sessions.resolve_work_dir(inbound)
            session_id = self.host.create_session(
                title=title, subject="sugar-assistant:owner",
                system_prompt=self._persona_text("group" if inbound.conversation.kind == "group" else "private"),
                shared=inbound.conversation.kind == "group",
                work_dir=work_dir,
            )
            self.sessions.bind(key, session_id, title=title, principal=inbound.sender.key(),
                               kind=inbound.conversation.kind, work_dir=work_dir)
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
            title = str(item.get("title") or "(无标题)")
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
            return "已中止这一轮"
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
    def _title_for(inbound: Inbound, *, assistant_name: str = "", adapter: Any = None) -> str:
        """1.1 / 1.4 会话名 = 助手界面名 + 会话类型 + 对象显示名（兜底推送发送者名）。"""
        assistant = assistant_name
        if not assistant and adapter is not None and hasattr(adapter, "assistant_display_name"):
            try:
                assistant = str(adapter.assistant_display_name() or "").strip()
            except Exception:
                assistant = ""
        assistant = assistant or "小Sugar"

        name = ""
        if isinstance(inbound.raw, dict):
            name = str(inbound.raw.get("chatName") or "").strip()
            if not name and inbound.conversation.kind != "group":
                name = str(inbound.raw.get("peerName") or "").strip()
        if not name and inbound.conversation.kind != "group":
            name = (inbound.sender.display or "").strip()
        if inbound.conversation.kind == "group":
            return f"{assistant}群聊-{name}" if name else f"{assistant}群聊"
        return f"{assistant}私聊-{name}" if name else f"{assistant}私聊"

    @staticmethod
    def _split_key(conversation_key: str) -> tuple[ChannelId, str]:
        parts = conversation_key.split(":")
        channel = parts[0] if parts else "unknown"
        account = parts[1] if len(parts) > 1 else "default"
        rest = ":".join(parts[2:]) if len(parts) > 2 else ""
        chat_id = rest.split("#")[0] if rest else ""
        return ChannelId(channel, account), chat_id
