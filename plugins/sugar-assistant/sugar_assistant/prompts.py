"""ask / 审批的统一通道（含 8.3/8.4 超时过期与群聊约束）。

宿主侧的真实形态（已核实）：
    question: 1–4 题，每题 2–4 选项，`question_id=q1` / `option_id=q1o1`，可多选；
              答案 = 每题恰好一条 `{question_id, selected_option_ids[], other_text?, skipped}`；
              单选最多 1 项；skipped 时不许带任何答案；"Other" 由 UI 提供，不能当选项。
    approval: 同意 / 始终允许（本会话内同类操作）/ 拒绝，必须带合法 approval_id。

超时规则（v2 8.3.6 / 8.4）：
    * 私聊审批：180 秒自动拒绝并告知；
    * 群聊审批：60 秒自动取消且不往群里发超时提示；
    * 提问待答标记：300 秒过期，过期后不再拦截后续消息。
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Literal

PromptKind = Literal["question", "approval"]

APPROVAL_TTL_SEC = 180.0
GROUP_APPROVAL_TTL_SEC = 60.0
QUESTION_TTL_SEC = 300.0

_CODE_RE = re.compile(r"^([0-9A-Fa-f]{4})(?:\s+|$)(.*)$", re.S)
_ALLOW_WORDS = ("同意", "允许", "可以", "好", "行", "yes", "y", "allow", "ok")
_ALWAYS_WORDS = ("始终允许", "本会话允许", "always")
_DENY_WORDS = ("拒绝", "不允许", "不行", "不要", "否", "no", "n", "deny", "reject", "取消", "cancel")
_SKIP_WORDS = ("跳过", "skip", "不答")


@dataclass
class Option:
    option_id: str
    label: str
    description: str = ""


@dataclass
class Question:
    question_id: str
    header: str
    text: str
    options: list[Option]
    multi_select: bool = False


@dataclass
class Prompt:
    id: str
    kind: PromptKind
    session_id: str
    short_code: str
    questions: list[Question] = field(default_factory=list)
    approval_options: list[Option] = field(default_factory=list)
    ambiguous: bool = False
    created_at: float = field(default_factory=time.time)
    ttl_seconds: float = QUESTION_TTL_SEC
    status: str = "pending"  # pending | answered | expired | cancelled
    message_ref: tuple[str, str] | None = None
    in_group: bool = False
    initiator: str = ""
    tool_key: str = ""
    target_chat: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        if self.ttl_seconds <= 0:
            return False
        current = time.time() if now is None else now
        return (current - self.created_at) >= self.ttl_seconds

    # ------------------------------------------------------------------ 渲染
    def render(self) -> str:
        head = f"[{self.short_code}] " if self.ambiguous else ""
        if self.kind == "approval":
            lines = [head + "需要你确认一个操作：", ""]
            for index, option in enumerate(self.approval_options, start=1):
                lines.append(f"{index}. {option.label}")
            lines.append("")
            has_session = any(
                "session" in o.option_id or "always" in o.option_id
                for o in (self.approval_options or ())
            )
            if has_session:
                lines.append("直接回数字即可：1 = 同意，2 = 拒绝，3 = 本会话始终允许（也可回「同意」或「拒绝」）。")
            else:
                lines.append("直接回数字即可：1 = 同意，2 = 拒绝（也可回「同意」或「拒绝」；高危操作仅支持单次确认）。")
            return "\n".join(lines)
        total = len(self.questions)
        lines: list[str] = []
        for index, question in enumerate(self.questions, start=1):
            prefix = head if index == 1 else " " * len(head)
            lines.append(f"{prefix}Q{index}/{total} {question.header or ''}".rstrip())
            lines.append(" " * len(head) + question.text)
            for opt_index, option in enumerate(question.options, start=1):
                suffix = f"　{option.description}" if option.description else ""
                lines.append(f"{' ' * len(head)}{opt_index}. {option.label}{suffix}")
            hint = "可多选，用逗号分隔" if question.multi_select else "单选"
            lines.append(f"{' ' * len(head)}（{hint}；可回「其他：你的答案」或「跳过」）")
            lines.append("")
        if total > 1:
            lines.append("按题序回数字，例如「1 2」；同时有多条待答时，前面加上面方括号里的编号。")
        else:
            lines.append("直接回数字即可，例如「1」。也可以回「其他：你的答案」或「跳过」。")
        return "\n".join(lines).strip()

    # ------------------------------------------------------------------ 结构
    def to_host_payload(self) -> dict[str, Any]:
        if self.kind == "approval":
            return {"approval_id": self.id, "options": [o.option_id for o in self.approval_options]}
        return {
            "interaction_id": self.id,
            "questions": [
                {
                    "question_id": q.question_id,
                    "header": q.header,
                    "question": q.text,
                    "multi_select": q.multi_select,
                    "options": [
                        {"option_id": o.option_id, "label": o.label, "description": o.description}
                        for o in q.options
                    ],
                }
                for q in self.questions
            ],
        }


@dataclass
class ParseResult:
    ok: bool
    prompt_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    ambiguous: tuple[str, ...] = ()
    submit_failed: bool = False


class PromptRegistry:
    """待答提示的登记处（线程安全 + 超时自动清理，防止过期标记永久拦截消息）。"""

    def __init__(self, *, clock=time.time) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._prompts: dict[str, Prompt] = {}
        self._by_code: dict[str, str] = {}
        self._by_message: dict[tuple[str, str], str] = {}

    # ------------------------------------------------------------------ 写
    def add(self, prompt: Prompt) -> Prompt:
        with self._lock:
            self.expire_due()
            if not prompt.short_code:
                prompt.short_code = self._new_code()
            prompt.ambiguous = bool(self.pending(prompt.session_id))
            self._prompts[prompt.id] = prompt
            self._by_code[prompt.short_code.upper()] = prompt.id
            return prompt

    def attach_message(self, prompt: Prompt, chat_id: str, message_id: str) -> None:
        with self._lock:
            prompt.message_ref = (chat_id, message_id)
            self._by_message[(chat_id, message_id)] = prompt.id

    def close(self, prompt_id: str, status: str = "answered") -> None:
        with self._lock:
            prompt = self._prompts.get(prompt_id)
            if prompt is not None:
                prompt.status = status
                self._by_code.pop(prompt.short_code.upper(), None)

    def expire_due(self, now: float | None = None) -> list[Prompt]:
        """清理所有已到期的 pending 提示并返回列表，供上层决定是否自动拒绝/通知。"""
        with self._lock:
            current = self._clock() if now is None else now
            expired: list[Prompt] = []
            for prompt in list(self._prompts.values()):
                if prompt.status == "pending" and prompt.is_expired(current):
                    prompt.status = "expired"
                    self._by_code.pop(prompt.short_code.upper(), None)
                    expired.append(prompt)
            return expired

    # ------------------------------------------------------------------ 读
    def pending(self, session_id: str, *, now: float | None = None) -> list[Prompt]:
        with self._lock:
            self.expire_due(now)
            return [p for p in self._prompts.values() if p.status == "pending" and p.session_id == session_id]

    def pending_for_chat(self, chat_id: str, *, now: float | None = None) -> list[Prompt]:
        with self._lock:
            self.expire_due(now)
            if not chat_id:
                return []
            return [p for p in self._prompts.values() if p.status == "pending" and p.target_chat == chat_id]

    def by_code(self, code: str) -> Prompt | None:
        with self._lock:
            self.expire_due()
            pid = self._by_code.get(code.upper())
            return self._prompts.get(pid) if pid else None

    def get(self, prompt_id: str) -> Prompt | None:
        with self._lock:
            return self._prompts.get(prompt_id)

    def by_message(self, chat_id: str, message_id: str) -> Prompt | None:
        with self._lock:
            self.expire_due()
            pid = self._by_message.get((chat_id, message_id))
            return self._prompts.get(pid) if pid else None

    # ------------------------------------------------------------------ 内部
    def _new_code(self) -> str:
        for _ in range(50):
            code = secrets.token_hex(2).upper()
            if code not in self._by_code:
                return code
        raise RuntimeError("分配 short_code 失败")


def parse_reply(
    text: str,
    pending: list[Prompt],
    *,
    quoted_message: tuple[str, str] | None = None,
    registry: PromptRegistry | None = None,
) -> ParseResult:
    """把一条 IM 回复解析成宿主可用的答案。

    优先级：引用回复 > 带编号 > 唯一待答。
    """
    raw = (text or "").strip()
    if not raw:
        return ParseResult(ok=False, error="空回复")

    target: Prompt | None = None
    body = raw

    if quoted_message is not None and registry is not None:
        target = registry.by_message(*quoted_message)
        if target is not None and target.status != "pending":
            return ParseResult(ok=False, error="这条提示已经处理过了")

    match = _CODE_RE.match(raw)
    if target is None and match:
        code, rest = match.group(1).upper(), match.group(2).strip()
        found = next((p for p in pending if p.short_code.upper() == code), None)
        if found is None:
            return ParseResult(ok=False, error=f"没有待答的编号 {code}")
        target, body = found, rest

    if target is None:
        if not pending:
            return ParseResult(ok=False, error="当前没有待答的提示")
        if len(pending) > 1:
            codes = " / ".join(p.short_code for p in pending)
            return ParseResult(ok=False, ambiguous=tuple(p.short_code for p in pending),
                               error=f"现在有 {len(pending)} 个待答（{codes}），请带上编号，例如「{pending[0].short_code} 1」")
        target = pending[0]

    if target.status != "pending":
        return ParseResult(ok=False, error="这条提示已经处理过了")

    if target.kind == "approval":
        return _parse_approval(target, body)
    return _parse_question(target, body)


def looks_like_approval_reply(text: str) -> bool:
    """判断一条回复是否在尝试作答审批（数字编号或同意/拒绝/始终允许等关键词）。"""
    raw = (text or "").strip()
    if not raw:
        return False
    match = _CODE_RE.match(raw)
    body = match.group(2).strip() if match else raw
    lower = body.lower()
    if not lower:
        return False
    if lower.isdigit():
        return True
    return any(
        lower == word or lower.startswith(word)
        for word in (*_ALWAYS_WORDS, *_DENY_WORDS, *_ALLOW_WORDS)
    )


def _parse_approval(prompt: Prompt, body: str) -> ParseResult:
    text = body.strip().lower()
    if not text:
        return ParseResult(ok=False, error="回复为空，未提交")
    options = list(prompt.approval_options or ())
    has_session = any("session" in o.option_id or "always" in o.option_id for o in options)
    if any(text == word or text.startswith(word) for word in _ALWAYS_WORDS):
        if has_session:
            return ParseResult(ok=True, prompt_id=prompt.id, payload={"decision": "approve", "scope": "session"})
        return ParseResult(ok=False, error="该高危操作不支持本会话始终允许，请回 1（同意）或 2（拒绝）。")
    if any(text == word or text.startswith(word) for word in _DENY_WORDS):
        return ParseResult(ok=True, prompt_id=prompt.id, payload={"decision": "deny"})
    if any(text == word or text.startswith(word) for word in _ALLOW_WORDS):
        return ParseResult(ok=True, prompt_id=prompt.id, payload={"decision": "approve", "scope": "once"})
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(options):
            option = options[index - 1]
            if "always" in option.option_id or "session" in option.option_id:
                return ParseResult(ok=True, prompt_id=prompt.id, payload={"decision": "approve", "scope": "session"})
            decision = "approve" if "allow" in option.option_id or option.option_id.endswith("yes") else "deny"
            return ParseResult(ok=True, prompt_id=prompt.id, payload={"decision": decision, "scope": "once"})
        if options:
            return ParseResult(
                ok=False,
                error=f"该审批仅支持 1~{len(options)} 选项，请回 1（同意）或 2（拒绝）。",
            )
    return ParseResult(ok=False, error="没看懂：回「同意」或「拒绝」")


def _parse_question(prompt: Prompt, body: str) -> ParseResult:
    text = body.strip()
    if not text:
        return ParseResult(ok=False, error="回复为空，未提交")

    if any(text == word for word in _SKIP_WORDS):
        return ParseResult(ok=True, prompt_id=prompt.id, payload=build_skipped_answer(prompt))

    other_match = re.match(r"^(?:其他|其它)\s*[:：]\s*(.+)$", text, re.S)
    other_text = other_match.group(1).strip() if other_match else None

    if other_text is not None:
        return ParseResult(ok=True, prompt_id=prompt.id, payload=build_other_answer(prompt, other_text))

    # 单题支持多选（逗号/顿号/空格分隔多个选项号）
    if len(prompt.questions) == 1 and prompt.questions[0].multi_select:
        tokens = [token for token in re.split(r"[\s,，、]+", text) if token]
        if not tokens or not all(token.isdigit() for token in tokens):
            return ParseResult(ok=False, error="没看懂：回编号（如 1,2），或「其他：你的答案」")
        q = prompt.questions[0]
        picked_ids: list[str] = []
        for token in tokens:
            val = int(token)
            if not 1 <= val <= len(q.options):
                return ParseResult(ok=False, error=f"第 1 题只有 {len(q.options)} 个选项")
            oid = q.options[val - 1].option_id
            if oid not in picked_ids:
                picked_ids.append(oid)
        return ParseResult(ok=True, prompt_id=prompt.id, payload={
            "answers": [{"question_id": q.question_id, "selected_option_ids": picked_ids, "skipped": False}]
        })

    tokens = [token for token in re.split(r"[\s,，、]+", text) if token]
    if not tokens or not all(token.isdigit() for token in tokens):
        return ParseResult(ok=False, error="没看懂：回编号（如 1），或「其他：你的答案」")
    if len(prompt.questions) > 1 and len(tokens) == 1:
        return ParseResult(ok=False, error=f"这有 {len(prompt.questions)} 题，请按题序回，例如「1 2」")

    picked = [int(token) for token in tokens]
    answers = []
    for index, question in enumerate(prompt.questions):
        if index >= len(picked):
            return ParseResult(ok=False, error=f"第 {index + 1} 题还没答")
        value = picked[index]
        if not 1 <= value <= len(question.options):
            return ParseResult(ok=False, error=f"第 {index + 1} 题只有 {len(question.options)} 个选项")
        answers.append({
            "question_id": question.question_id,
            "selected_option_ids": [question.options[value - 1].option_id],
            "skipped": False,
        })
    return ParseResult(ok=True, prompt_id=prompt.id, payload={"answers": answers})


def build_skipped_answer(prompt: Prompt) -> dict[str, Any]:
    """构造「全部跳过 / 视为不回答」的宿主问答载荷。"""
    return {
        "answers": [
            {"question_id": q.question_id, "selected_option_ids": [], "skipped": True}
            for q in prompt.questions
        ]
    }


def build_other_answer(
    prompt: Prompt,
    text: str,
    *,
    partial_choices: dict[int, int] | None = None,
) -> dict[str, Any]:
    """把自由文本（支持多题及已点部分卡片选项）构造成宿主合法的 other_text 问答载荷。"""
    cleaned = str(text or "").strip()[:2000]
    choices = partial_choices or {}
    answers: list[dict[str, Any]] = []
    placed_other = False
    for index, question in enumerate(prompt.questions, start=1):
        picked_idx = choices.get(index)
        if picked_idx is not None and 1 <= picked_idx <= len(question.options):
            answers.append({
                "question_id": question.question_id,
                "selected_option_ids": [question.options[picked_idx - 1].option_id],
                "skipped": False,
            })
        elif not placed_other and cleaned:
            answers.append({
                "question_id": question.question_id,
                "selected_option_ids": [],
                "other_text": cleaned,
                "skipped": False,
            })
            placed_other = True
        else:
            answers.append({
                "question_id": question.question_id,
                "selected_option_ids": [],
                "skipped": True,
            })
    if not placed_other and cleaned and answers:
        answers[0] = {
            "question_id": prompt.questions[0].question_id,
            "selected_option_ids": [],
            "other_text": cleaned,
            "skipped": False,
        }
    return {"answers": answers}


def build_prompt(
    *,
    kind: PromptKind,
    session_id: str,
    questions: list[Question] | None = None,
    approval_options: list[Option] | None = None,
    prompt_id: str | None = None,
    in_group: bool = False,
    initiator: str = "",
    tool_key: str = "",
    target_chat: str = "",
    ttl_seconds: float | None = None,
) -> Prompt:
    if ttl_seconds is None:
        if kind == "approval":
            ttl = GROUP_APPROVAL_TTL_SEC if in_group else APPROVAL_TTL_SEC
        else:
            ttl = QUESTION_TTL_SEC
    else:
        ttl = float(ttl_seconds)
    return Prompt(
        id=prompt_id or secrets.token_hex(8),
        kind=kind,
        session_id=session_id,
        short_code="",
        questions=list(questions or []),
        approval_options=list(approval_options or [
            Option("allow_once", "同意（只这一次）"),
            Option("deny", "拒绝"),
        ]),
        ttl_seconds=ttl,
        in_group=in_group,
        initiator=initiator,
        tool_key=tool_key,
        target_chat=target_chat,
    )
