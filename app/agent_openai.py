"""
Agent LLM 调用层（历史文件名保留为 agent_openai）。

负责消息序列化、统一重试/首 token 竞速、流式事件聚合，以及把 provider-neutral
TransportEvent 解析为 AssistantTurn。具体 OpenAI Responses、OpenAI-compatible Chat
Completions 与 Anthropic Messages 线协议集中在 llm/ 包。

主模型在思考开时由 harness 传 extra_body.thinking、reasoning_effort，并继续传 temperature；
messages_to_openai_params 按目标模型的 thinking_format 输出思考字段：
deepseek=reasoning_content、reasoning=reasoning、think_blocks=内容保留 <think>、none=剥离全部思考。
canonical 为 fallback 前端的规范序列化（保留 <think> + reasoning_content），具体格式由候选在重试时转换。
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from openai import OpenAI
from openai.types.chat import ChatCompletion

from agent_messages import AssistantMessage, SystemMessage, ToolMessage, UserMessage
from agent_think import strip_think_blocks
from attachments.content import durable_content, project_request_images, chat_tool_images, scan_enabled
from attachments.im import InlineImage
from llm import TransportEvent, merge_streamed_tool_name
from llm.types import HttpStreamTransportError, response_status_code, safe_response_text
from json_encoding import encode_plain_json, _orjson as _wire_orjson
import log_safety

logger = logging.getLogger(__name__)


def compact_responses_history(
    client: Any,
    model: str,
    messages: List[Any],
    *,
    request_context: Any,
    source_estimated_tokens: int,
) -> Any:
    """Serialize model history once and invoke the active native compact adapter."""
    compact = getattr(client, "compact_history", None)
    if not callable(compact):
        raise NotImplementedError("LLM client has no native compaction")
    return compact(
        model=model,
        messages=_messages_to_params_for_client(client, messages),
        request_context=request_context,
        source_estimated_tokens=max(0, int(source_estimated_tokens or 0)),
    )

def _env_value(primary: str, legacy: str, default: str) -> str:
    primary_value = os.getenv(primary)
    if primary_value is not None and str(primary_value).strip() != "":
        return str(primary_value)
    legacy_value = os.getenv(legacy)
    if legacy_value is not None and str(legacy_value).strip() != "":
        return str(legacy_value)
    return default


OPENAI_MAX_RETRIES = 4
OPENAI_RETRY_BASE_SEC = 1.0
OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC = 30.0
OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES = 2
OPENAI_TOTAL_REQUEST_BUDGET = 10
OPENAI_TOTAL_DEADLINE_SEC = 600.0
OPENAI_MAX_INFLIGHT_REQUESTS = 3


def refresh_request_recovery_config_from_env() -> None:
    """Reload the shared hedge/retry/fallback limits after dotenv changes."""
    global OPENAI_MAX_RETRIES, OPENAI_RETRY_BASE_SEC
    global OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC
    global OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES
    global OPENAI_TOTAL_REQUEST_BUDGET, OPENAI_TOTAL_DEADLINE_SEC
    global OPENAI_MAX_INFLIGHT_REQUESTS

    OPENAI_MAX_RETRIES = max(
        1, int(_env_value("OPENAI_ERROR_MAX_RETRIES", "OPENAI_MAX_RETRIES", "4"))
    )
    OPENAI_RETRY_BASE_SEC = max(
        0.0, float(os.getenv("OPENAI_RETRY_BASE_SEC", "1.0"))
    )
    OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC = max(
        0.0,
        float(
            _env_value(
                "OPENAI_HEDGE_TIMEOUT_SEC",
                "OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC",
                "30",
            )
        ),
    )
    OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES = max(
        0,
        int(
            _env_value(
                "OPENAI_HEDGE_MAX_ATTEMPTS",
                "OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES",
                "2",
            )
        ),
    )
    OPENAI_TOTAL_REQUEST_BUDGET = max(
        1, int(os.getenv("OPENAI_TOTAL_REQUEST_BUDGET", "10"))
    )
    OPENAI_TOTAL_DEADLINE_SEC = max(
        1.0, float(os.getenv("OPENAI_TOTAL_DEADLINE_SEC", "600"))
    )
    OPENAI_MAX_INFLIGHT_REQUESTS = max(
        1, int(os.getenv("OPENAI_MAX_INFLIGHT_REQUESTS", "3"))
    )


refresh_request_recovery_config_from_env()


def _redact_runtime_log_text(value: Any) -> str:
    from attachments.content import redact_image_payloads
    value = redact_image_payloads(value)
    text = value if isinstance(value, str) else str(value)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "LOCAL_LLM_HOST"):
        val = os.getenv(key)
        if val:
            text = text.replace(val, "***")
    text = re.sub(r"https?://[^\s,;]+", "***", text)
    text = re.sub(r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]\s*[^\s,;]+", r"\1=***", text)
    return text


def _masked_model_label(model: str) -> str:
    s = str(model or "").strip()
    return _redact_runtime_log_text(s) if s else "(empty)"


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


_MISSING = object()


def _get_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)

    val = getattr(obj, key, _MISSING)
    if val is not _MISSING:
        return val

    for extra_name in ("model_extra", "__dict__"):
        extra = getattr(obj, extra_name, None)
        if isinstance(extra, dict) and key in extra:
            return extra.get(key, default)
    return default


def _get_nested_attr_or_key(obj: Any, *path: str) -> Any:
    cur = obj
    for k in path:
        cur = _get_attr_or_key(cur, k, _MISSING)
        if cur is _MISSING:
            return None
    return cur


def extract_usage_dict(usage_obj: Any) -> Dict[str, int]:
    """
    统一提取 usage 字段，兼容：
    - OpenAI 平铺字段：prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - MiMo 嵌套字段：prompt_tokens_details.cached_tokens、completion_tokens_details.reasoning_tokens
    """
    prompt_tokens = _safe_int(_get_nested_attr_or_key(usage_obj, "prompt_tokens"))
    completion_tokens = _safe_int(_get_nested_attr_or_key(usage_obj, "completion_tokens"))
    total_tokens = _safe_int(_get_nested_attr_or_key(usage_obj, "total_tokens"))

    cache_hit_flat = _safe_int(_get_nested_attr_or_key(usage_obj, "prompt_cache_hit_tokens"))
    cache_miss_flat = _safe_int(_get_nested_attr_or_key(usage_obj, "prompt_cache_miss_tokens"))
    cached_tokens_nested = _safe_int(
        _get_nested_attr_or_key(usage_obj, "prompt_tokens_details", "cached_tokens")
    )
    prompt_cache_hit_tokens = cache_hit_flat if cache_hit_flat > 0 else cached_tokens_nested

    prompt_cache_miss_tokens = cache_miss_flat
    if prompt_cache_miss_tokens <= 0 and prompt_tokens > 0 and prompt_cache_hit_tokens >= 0:
        prompt_cache_miss_tokens = max(prompt_tokens - prompt_cache_hit_tokens, 0)

    reasoning_tokens = _safe_int(
        _get_nested_attr_or_key(usage_obj, "completion_tokens_details", "reasoning_tokens")
    )
    if reasoning_tokens <= 0:
        reasoning_tokens = _safe_int(
            _get_nested_attr_or_key(usage_obj, "reasoning_tokens")
        )
    accepted_prediction_tokens = _safe_int(
        _get_nested_attr_or_key(
            usage_obj, "completion_tokens_details", "accepted_prediction_tokens"
        )
    )
    rejected_prediction_tokens = _safe_int(
        _get_nested_attr_or_key(
            usage_obj, "completion_tokens_details", "rejected_prediction_tokens"
        )
    )

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "prompt_cache_hit_tokens": prompt_cache_hit_tokens,
        "prompt_cache_miss_tokens": prompt_cache_miss_tokens,
        "reasoning_tokens": reasoning_tokens,
        "accepted_prediction_tokens": accepted_prediction_tokens,
        "rejected_prediction_tokens": rejected_prediction_tokens,
    }


# 传输层"断连"错误的消息标记：httpx / OpenSSL / Windows 套接字在不同本地化
# 环境下的报错文本不一定含 "connection"/"connect"（如 SSL EOF、
# "Server disconnected"、中文 WinError 10054），这里统一识别，避免这类瞬时
# 链路抖动被当成"未知错误"直接切换模型。
_TRANSIENT_TRANSPORT_MARKERS = (
    "disconnected",
    "remote protocol",
    "incomplete chunked",
    "peer closed",
    "forcibly closed",
    "connection aborted",
    "eof occurred",
    "violation of protocol",
    "winerror 10054",
)


def _is_retriable_openai_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    if "timeout" in msg or "timed out" in msg:
        return True
    if any(marker in msg for marker in _TRANSIENT_TRANSPORT_MARKERS):
        return True
    if "connection" in msg or "connect" in msg:
        return True
    if "rate" in msg and "limit" in msg:
        return True
    if "503" in msg or "502" in msg or "529" in msg:
        return True
    try:
        from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError

        return isinstance(exc, (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError))
    except ImportError:
        return False


# 模型兜底前的错误分诊：
#   "switch"   —— 确定性失败（4xx 参数/鉴权/内容类），同模型重试无意义，立即换模型；
#   "retry"    —— 瞬时故障（429 限流、超时、连接抖动、5xx），同模型重试吸收抖动；
#   "fallback" —— 其余未知错误，保守起见直接换模型。
# 本机断网由调用方先行检查（暂停回退），不到达本分类器；重试次数与间隔可经
# LLM_CANDIDATE_RETRY_ATTEMPTS / LLM_CANDIDATE_RETRY_BACKOFF_SEC 调整。
def _classify_candidate_failure(exc: BaseException) -> str:
    status_code = response_status_code(exc)
    if status_code is not None:
        if status_code == 429:
            return "retry"
        if 400 <= status_code < 500:
            # 408/425 是超时类传输语义，与请求搁浅同性质。
            if status_code in (408, 425):
                return "retry"
            return "switch"
        if status_code >= 500:
            return "retry"
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return "switch"
    if type(exc).__name__ == "LocalNetworkUnavailableError":
        return "switch"
    if isinstance(exc, HttpStreamTransportError) and status_code is None:
        # 无状态码的流式传输失败（对端断开、TLS EOF、连接被重置等）属瞬时
        # 链路抖动，与 SDK 的 APIConnectionError 同性质，交给同模型重试吸收。
        return "retry"
    if isinstance(exc, ConnectionError):
        # 连接抖动（含 SDK APIConnectionError 的底层原因链）优先同模型重试；
        # 断网已由调用方先行检查，到达此处说明机器在线、只是端点链路抖动。
        return "retry"
    msg = str(exc).lower()
    if "timeout" in msg or "timed out" in msg:
        return "retry"
    if "connection error" in msg or "connection reset" in msg or "connect failed" in msg:
        return "retry"
    if any(marker in msg for marker in _TRANSIENT_TRANSPORT_MARKERS):
        return "retry"
    if any(code in msg for code in ("429", "502", "503", "504", "529")):
        return "retry"
    try:
        from openai import (
            APIConnectionError,
            APITimeoutError,
            InternalServerError,
            RateLimitError,
        )

        if isinstance(exc, (APIConnectionError, APITimeoutError, RateLimitError, InternalServerError)):
            return "retry"
    except ImportError:
        pass
    return "fallback"


def _candidate_retry_policy() -> tuple[int, float]:
    """(同模型最大重试次数, 固定间隔秒)；环境变量可调，重试关闭时返回 (0, 0)。"""
    attempts = max(0, int(os.getenv("LLM_CANDIDATE_RETRY_ATTEMPTS", "10")))
    backoff = max(0.0, float(os.getenv("LLM_CANDIDATE_RETRY_BACKOFF_SEC", "1.0")))
    return attempts, backoff


@dataclass
class AssistantTurn:
    """单次 provider 调用中 assistant 消息的统一结果。"""

    content: str
    tool_calls: Optional[List[Dict[str, Any]]]
    reasoning_content: Optional[str]
    reasoning_field: Optional[str] = None
    provider_data: Optional[Dict[str, Any]] = None


_DSML_SEP = r"[|｜]"
_DSML_MARKER_RE = re.compile(
    rf"<\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*(?:tool_calls|invoke|parameter)\b",
    re.IGNORECASE,
)
_DSML_TOOL_CALLS_RE = re.compile(
    rf"<\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*tool_calls\b[^>]*>"
    rf"(?P<body>[\s\S]*?)"
    rf"</\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*tool_calls\s*>",
    re.IGNORECASE,
)
_DSML_INVOKE_RE = re.compile(
    rf"<\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*invoke\b(?P<attrs>[^>]*)>"
    rf"(?P<body>[\s\S]*?)"
    rf"</\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*invoke\s*>",
    re.IGNORECASE,
)
_DSML_PARAMETER_RE = re.compile(
    rf"<\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*parameter\b(?P<attrs>[^>]*)>"
    rf"(?P<body>[\s\S]*?)"
    rf"</\s*{_DSML_SEP}\s*DSML\s*{_DSML_SEP}\s*parameter\s*>",
    re.IGNORECASE,
)
_DSML_ATTR_RE = re.compile(
    r"""(?P<name>[A-Za-z_][\w.-]*)\s*=\s*(?:"(?P<double>[^"]*)"|'(?P<single>[^']*)')""",
    re.IGNORECASE,
)
_DSML_STREAM_PREFIXES = ("<｜DSML｜", "<|DSML|")
_NATIVE_BOUNDARY_TOKEN_RE = re.compile(
    r"<\s*[|｜]\s*(?:begin[▁_]of[▁_]sentence|end[▁_]of[▁_]sentence)\s*[|｜]\s*>",
    re.IGNORECASE,
)
_NATIVE_BOUNDARY_TOKENS = (
    "<｜begin▁of▁sentence｜>",
    "<｜end▁of▁sentence｜>",
    "<｜begin_of_sentence｜>",
    "<｜end_of_sentence｜>",
    "<|begin_of_sentence|>",
    "<|end_of_sentence|>",
)


def _attrs_dict(raw: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    for match in _DSML_ATTR_RE.finditer(str(raw or "")):
        value = match.group("double")
        if value is None:
            value = match.group("single") or ""
        attrs[str(match.group("name") or "").strip().lower()] = html.unescape(value)
    return attrs


def _strip_native_boundary_tokens(text: Optional[str]) -> str:
    return _NATIVE_BOUNDARY_TOKEN_RE.sub("", str(text or ""))


def _tool_schema_map(tools: Optional[List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str((fn or {}).get("name") or "").strip()
        if name:
            out[name] = fn or {}
    return out


def _matches_schema_type(value: Any, schema: Dict[str, Any]) -> bool:
    expected = schema.get("type")
    if isinstance(expected, list):
        return any(_matches_schema_type(value, {**schema, "type": item}) for item in expected)
    if not expected:
        return True
    expected = str(expected).lower()
    if expected == "null":
        ok = value is None
    elif expected == "boolean":
        ok = isinstance(value, bool)
    elif expected == "integer":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif expected == "number":
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif expected == "string":
        ok = isinstance(value, str)
    elif expected == "array":
        ok = isinstance(value, list)
    elif expected == "object":
        ok = isinstance(value, dict)
    else:
        ok = True
    if not ok:
        return False
    enum = schema.get("enum")
    return not isinstance(enum, list) or value in enum


def _is_in_fenced_code(text: str, position: int) -> bool:
    prefix = text[: max(0, int(position))]
    return (prefix.count("```") % 2 == 1) or (prefix.count("~~~") % 2 == 1)


def _parse_dsml_invokes(
    raw: str,
    tools: Optional[List[Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    schema_map = _tool_schema_map(tools)
    if not schema_map:
        return [], "no tools were supplied for DSML validation"
    invoke_matches = list(_DSML_INVOKE_RE.finditer(raw))
    if not invoke_matches:
        return [], "DSML contains no complete invoke block"
    residue = _DSML_INVOKE_RE.sub("", raw)
    if residue.strip():
        return [], "unexpected text or an incomplete invoke exists inside DSML tool_calls"

    calls: List[Dict[str, Any]] = []
    for invoke in invoke_matches:
        invoke_attrs = _attrs_dict(invoke.group("attrs"))
        tool_name = str(invoke_attrs.get("name") or "").strip()
        fn_schema = schema_map.get(tool_name)
        if not tool_name or fn_schema is None:
            return [], f"unknown or missing DSML tool name: {tool_name or '(empty)'}"

        param_matches = list(_DSML_PARAMETER_RE.finditer(invoke.group("body")))
        param_residue = _DSML_PARAMETER_RE.sub("", invoke.group("body"))
        if param_residue.strip():
            return [], f"malformed parameter block for DSML tool {tool_name}"

        args: Dict[str, Any] = {}
        for param in param_matches:
            attrs = _attrs_dict(param.group("attrs"))
            param_name = str(attrs.get("name") or "").strip()
            if not param_name or param_name in args:
                return [], f"missing or duplicate DSML parameter for tool {tool_name}"
            raw_value = html.unescape(param.group("body"))
            is_string = str(attrs.get("string") or "").strip().lower() == "true"
            if is_string:
                value: Any = raw_value
            else:
                try:
                    value = json.loads(raw_value.strip())
                except (TypeError, ValueError, json.JSONDecodeError):
                    return [], f"invalid JSON value for DSML parameter {tool_name}.{param_name}"
            args[param_name] = value

        parameters = fn_schema.get("parameters")
        parameters = parameters if isinstance(parameters, dict) else {}
        properties = parameters.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        unknown = [name for name in args if properties and name not in properties]
        if unknown:
            return [], f"unknown DSML parameter for tool {tool_name}: {unknown[0]}"
        required = parameters.get("required")
        required = required if isinstance(required, list) else []
        missing = [str(name) for name in required if str(name) not in args]
        if missing:
            return [], f"missing required DSML parameter for tool {tool_name}: {missing[0]}"
        for param_name, value in args.items():
            prop_schema = properties.get(param_name)
            if isinstance(prop_schema, dict) and not _matches_schema_type(value, prop_schema):
                return [], f"wrong DSML value type for {tool_name}.{param_name}"

        digest = hashlib.sha256(invoke.group(0).encode("utf-8")).hexdigest()[:20]
        calls.append(
            {
                "name": tool_name,
                "args": args,
                "id": f"call_dsml_{digest}",
            }
        )
    return calls, None


def _recover_dsml_from_text(
    text: Optional[str],
    tools: Optional[List[Dict[str, Any]]],
) -> Tuple[str, List[Dict[str, Any]], bool]:
    raw = str(text or "")
    markers = [
        match for match in _DSML_MARKER_RE.finditer(raw)
        if not _is_in_fenced_code(raw, match.start())
    ]
    if not markers:
        return raw, [], False

    outer = [
        match for match in _DSML_TOOL_CALLS_RE.finditer(raw)
        if not _is_in_fenced_code(raw, match.start())
    ]
    candidates: List[Tuple[re.Match[str], str]] = []
    if outer:
        candidates = [(match, match.group("body")) for match in outer]
    else:
        invokes = [
            match for match in _DSML_INVOKE_RE.finditer(raw)
            if not _is_in_fenced_code(raw, match.start())
        ]
        candidates = [(match, match.group(0)) for match in invokes]

    recovered: List[Dict[str, Any]] = []
    remove_ranges: List[Tuple[int, int]] = []
    parse_failed = False
    for match, body in candidates:
        calls, error = _parse_dsml_invokes(body, tools)
        if error:
            logger.warning("丢弃无法安全恢复的 DSML 工具调用: %s", error)
            parse_failed = True
            continue
        recovered.extend(calls)
        remove_ranges.append((match.start(), match.end()))

    uncovered_marker = any(
        not any(start <= marker.start() < end for start, end in remove_ranges)
        for marker in markers
    )
    tail_start = markers[0].start()
    tail_residue_parts: List[str] = []
    tail_cursor = tail_start
    for start, end in sorted(remove_ranges):
        if end <= tail_start:
            continue
        tail_residue_parts.append(raw[tail_cursor:start])
        tail_cursor = end
    tail_residue_parts.append(raw[tail_cursor:])
    non_protocol_tail = bool("".join(tail_residue_parts).strip())
    if not recovered or parse_failed or uncovered_marker or non_protocol_tail:
        # Never expose an executable-looking, malformed protocol fragment or
        # accept its conversational prefix as a final answer. Returning an empty
        # channel lets the normal empty-result path retry the model cleanly.
        return "", [], True

    cleaned_parts: List[str] = []
    cursor = 0
    for start, end in sorted(remove_ranges):
        cleaned_parts.append(raw[cursor:start])
        cursor = end
    cleaned_parts.append(raw[cursor:])
    cleaned = "".join(cleaned_parts).strip()
    return cleaned, recovered, True


def _repair_dsml_turn(
    content: str,
    reasoning: Optional[str],
    tools: Optional[List[Dict[str, Any]]],
    existing_calls: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, Optional[str], Optional[List[Dict[str, Any]]], List[Dict[str, Any]]]:
    clean_content, content_calls, _ = _recover_dsml_from_text(content, tools)
    clean_reasoning, reasoning_calls, _ = _recover_dsml_from_text(reasoning, tools)
    merged: List[Dict[str, Any]] = list(existing_calls or [])
    if merged:
        # A standard OpenAI tool_calls array is authoritative. Raw protocol text
        # may be a duplicate provider artifact; strip it, but never combine two
        # conflicting interpretations into one executable batch.
        return clean_content, clean_reasoning.strip() or None, merged, []
    added: List[Dict[str, Any]] = []
    signatures = {
        (
            str(call.get("name") or ""),
            json.dumps(call.get("args") or {}, ensure_ascii=False, sort_keys=True, default=str),
        )
        for call in merged
    }
    for call in content_calls + reasoning_calls:
        signature = (
            str(call.get("name") or ""),
            json.dumps(call.get("args") or {}, ensure_ascii=False, sort_keys=True, default=str),
        )
        if signature in signatures:
            continue
        signatures.add(signature)
        merged.append(call)
        added.append(call)
    return clean_content, clean_reasoning.strip() or None, merged or None, added


class _DsmlStreamFilter:
    """Hold native DSML protocol text until it can be validated at turn end."""

    def __init__(self, enabled: bool):
        self.enabled = bool(enabled)
        self.pending = ""
        self.blocked = False

    def feed(self, piece: str) -> str:
        if not self.enabled:
            return piece
        if self.blocked:
            return ""
        combined = self.pending + piece
        marker_positions = [
            combined.find(prefix)
            for prefix in _DSML_STREAM_PREFIXES
            if combined.find(prefix) >= 0
        ]
        marker = _DSML_MARKER_RE.search(combined)
        if marker:
            marker_positions.append(marker.start())
        if marker_positions:
            marker_start = min(marker_positions)
            self.blocked = True
            self.pending = combined[marker_start:]
            return combined[:marker_start]
        keep = 0
        for prefix in _DSML_STREAM_PREFIXES:
            limit = min(len(prefix) - 1, len(combined))
            for size in range(limit, 0, -1):
                if combined.endswith(prefix[:size]):
                    keep = max(keep, size)
                    break
        if keep:
            self.pending = combined[-keep:]
            return combined[:-keep]
        self.pending = ""
        return combined

    def finish(self) -> str:
        if not self.enabled or not self.blocked:
            tail = self.pending
            self.pending = ""
            return tail
        return ""


class _NativeBoundaryStreamFilter:
    """Remove leaked BOS/EOS tokens, including tokens split across chunks."""

    def __init__(self):
        self.pending = ""

    def feed(self, piece: str) -> str:
        combined = self.pending + str(piece or "")
        cleaned = _NATIVE_BOUNDARY_TOKEN_RE.sub("", combined)
        keep = 0
        for token in _NATIVE_BOUNDARY_TOKENS:
            limit = min(len(token) - 1, len(cleaned))
            for size in range(limit, 0, -1):
                if cleaned.endswith(token[:size]):
                    keep = max(keep, size)
                    break
        if keep:
            self.pending = cleaned[-keep:]
            return cleaned[:-keep]
        self.pending = ""
        return cleaned

    def finish(self) -> str:
        tail = _strip_native_boundary_tokens(self.pending)
        self.pending = ""
        return tail


def normalize_content_text(content: Any) -> str:
    """将 API 返回的 content（str / dict / 多模态 list）统一成纯文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        if str(content.get("type") or "").strip().lower() in {"reasoning", "reasoning_content"}:
            return ""
        for key in ("text", "content", "message", "value", "output"):
            v = content.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, (list, dict)):
                inner = normalize_content_text(v)
                if inner:
                    return inner
        return ""
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                if str(item.get("type") or "").strip().lower() in {"reasoning", "reasoning_content"}:
                    continue
                chunk = ""
                for key in (
                    "text",
                    "content",
                    "value",
                ):
                    v = item.get(key)
                    if isinstance(v, str) and v.strip():
                        chunk = v.strip()
                        break
                    if isinstance(v, (list, dict)):
                        inner = normalize_content_text(v)
                        if inner:
                            chunk = inner
                            break
                if chunk:
                    parts.append(chunk)
        return "\n".join(parts).strip()
    return str(content).strip()


def _normalize_content_text(content: Any) -> str:
    return normalize_content_text(content)


def _coerce_text_or_none(raw: Any, *, keep_ws: bool = False) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, str):
        if keep_ws:
            # 流式分片：原样保留（含纯空白分片），仅真正空串返回 None
            return raw if raw != "" else None
        text = raw.strip()
        return text or None
    text = str(raw).strip()
    return text or None


def _extract_reasoning_from_content(value: Any) -> Tuple[Optional[str], Optional[str]]:
    if value is None or isinstance(value, str):
        return (None, None)
    if isinstance(value, dict):
        direct = _coerce_text_or_none(value.get("reasoning"))
        if direct:
            return (direct, "reasoning")
        nested = value.get("reasoning_content")
        if isinstance(nested, (dict, list)):
            return _extract_reasoning_from_content(nested)
        text = _coerce_text_or_none(nested)
        return (text, "reasoning_content") if text else (None, None)
    if isinstance(value, list):
        parts: List[str] = []
        field: Optional[str] = None
        for item in value:
            if not isinstance(item, dict):
                continue
            part_type = str(item.get("type") or "").strip().lower()
            if part_type in {"reasoning", "reasoning_content"}:
                text = (
                    _coerce_text_or_none(item.get("reasoning"))
                    or _coerce_text_or_none(item.get("reasoning_content"))
                    or _coerce_text_or_none(item.get("text"))
                    or _coerce_text_or_none(item.get("content"))
                )
                if text:
                    parts.append(text)
                    if field is None:
                        field = "reasoning_content" if part_type == "reasoning_content" else "reasoning"
                continue
            text = _coerce_text_or_none(item.get("reasoning"))
            if text:
                parts.append(text)
                if field is None:
                    field = "reasoning"
                continue
            text = _coerce_text_or_none(item.get("reasoning_content"))
            if text:
                parts.append(text)
                if field is None:
                    field = "reasoning_content"
        joined = "\n".join(parts).strip()
        return (joined or None, field if joined else None)
    return (None, None)


def _extract_reasoning_text_and_field(obj: Any, *, keep_ws: bool = False) -> Tuple[Optional[str], Optional[str]]:
    text = _coerce_text_or_none(_get_nested_attr_or_key(obj, "reasoning_content"), keep_ws=keep_ws)
    if text:
        return (text, "reasoning_content")
    text = _coerce_text_or_none(_get_nested_attr_or_key(obj, "reasoning"), keep_ws=keep_ws)
    if text:
        return (text, "reasoning")
    return _extract_reasoning_from_content(_get_nested_attr_or_key(obj, "content"))



def format_tool_calls_for_openai_api(tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    将内部 tool_calls（name/args/id）转为 OpenAI Chat Completions 要求的
    tool_calls 项（含 function.name 与 JSON 字符串 arguments）。
    """
    out: List[Dict[str, Any]] = []
    for tc in tool_calls:
        name = tc.get("name", "")
        args = tc.get("args", {}) or {}
        tid = tc.get("id", "") or ""
        if not str(name or "").strip() or not str(tid or "").strip():
            raise ValueError("Cannot send a tool call without a name and ID")
        try:
            arg_str = json.dumps(args, ensure_ascii=False) if args else "{}"
        except TypeError:
            arg_str = "{}"
        out.append(
            {
                "id": tid,
                "type": "function",
                "function": {"name": name, "arguments": arg_str},
            }
        )
    return out


_MEDIA_TOKEN_RE = re.compile(
    r'(?P<q>["\'])(?P<qp>.+?\.(?:png|jpe?g|gif|webp|bmp|mp3|wav|ogg|flac|m4a|aac|mp4|webm|mov|avi))(?P=q)|'
    r'(?P<up>(?:[A-Za-z]:[\\/]|/|\.{1,2}[\\/])[^\s<>"\']+?\.(?:png|jpe?g|gif|webp|bmp|mp3|wav|ogg|flac|m4a|aac|mp4|webm|mov|avi))',
    re.IGNORECASE,
)
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac"}
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".avi"}
_AUDIO_MIME = {
    ".mp3": "mp3",
    ".wav": "wav",
    ".ogg": "ogg",
    ".flac": "flac",
    ".m4a": "m4a",
    ".aac": "aac",
}
_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
}
_MAX_INLINE_MEDIA_BYTES = max(1, int(os.getenv("MULTIMODAL_NON_IMAGE_MAX_BYTES", str(10 * 1024 * 1024))))


def _expand_local_media_paths_in_text(text: str) -> Any:
    """Legacy audio/video path expansion; images use durable attachment admission."""
    src = str(text or "")
    matches = list(_MEDIA_TOKEN_RE.finditer(src))
    if not matches:
        return src
    parts: List[Dict[str, Any]] = []
    last = 0
    media_found = 0
    for m in matches:
        raw = m.group("qp") or m.group("up") or ""
        if m.start() > last:
            prefix = src[last:m.start()]
            if prefix:
                parts.append({"type": "text", "text": prefix})
        last = m.end()
        p = Path(raw).expanduser()
        if not p.exists() or not p.is_file():
            parts.append({"type": "text", "text": m.group(0)})
            continue
        ext = p.suffix.lower()
        if ext in _IMAGE_EXTS:
            parts.append({"type": "text", "text": m.group(0)})
            continue
        try:
            size = p.stat().st_size
            if size > _MAX_INLINE_MEDIA_BYTES:
                parts.append({"type": "text", "text": f"{m.group(0)} [skipped: too large]"})
                continue
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            if ext in _AUDIO_EXTS:
                fmt = _AUDIO_MIME.get(ext, ext.lstrip("."))
                parts.append({"type": "text", "text": m.group(0)})
                parts.append({"type": "input_audio", "input_audio": {"data": b64, "format": fmt}})
                media_found += 1
            elif ext in _VIDEO_EXTS:
                # 兼容端差异较大：统一以 image_url/video data URL 透传，失败时模型仍可读文本提示。
                mime = _VIDEO_MIME.get(ext, "video/mp4")
                parts.append({"type": "text", "text": m.group(0)})
                parts.append({"type": "video_url", "video_url": {"url": f"data:{mime};base64,{b64}"}})
                media_found += 1
            else:
                parts.append({"type": "text", "text": m.group(0)})
        except Exception:
            parts.append({"type": "text", "text": m.group(0)})
    if last < len(src):
        parts.append({"type": "text", "text": src[last:]})
    if media_found <= 0:
        return src
    merged: List[Dict[str, Any]] = []
    for part in parts:
        if part.get("type") == "text" and merged and merged[-1].get("type") == "text":
            merged[-1]["text"] = str(merged[-1].get("text", "")) + str(part.get("text", ""))
        else:
            merged.append(part)
    return merged


def _expand_media_paths_in_text(text: str) -> Any:
    """Only legacy audio/video remains here; image sources use admission."""
    return _expand_local_media_paths_in_text(text)


def _exception_search_text(exc: BaseException) -> str:
    """Collect provider error text without depending on one SDK exception shape."""
    values: List[Any] = [
        getattr(exc, "message", None),
        getattr(exc, "body", None),
        getattr(exc, "code", None),
        exc,
    ]
    response = getattr(exc, "response", None)
    if response is not None:
        values.extend(
            [
                safe_response_text(response) or None,
                getattr(response, "reason_phrase", None),
            ]
        )
    parts: List[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            try:
                text = json.dumps(value, ensure_ascii=False)
            except Exception:
                text = str(value)
        else:
            text = str(value)
        if text and text not in parts:
            parts.append(text)
    return " ".join(parts).lower()


def _is_media_input_error(exc: BaseException) -> bool:
    """Return True when a provider rejects media capability or media content parts."""
    msg = _exception_search_text(exc)
    media_kw = (
        "image input",
        "image inputs",
        "images",
        "image_url",
        "input_image",
        "vision",
        "audio input",
        "audio inputs",
        "input_audio",
        "video input",
        "video inputs",
        "video_url",
        "multimodal",
        "multi-modal",
        "图片",
        "图像",
        "音频",
        "视频",
        "多模态",
    )
    reason_kw = (
        "not supported",
        "does not support",
        "doesn't support",
        "do not support",
        "don't support",
        "unsupported",
        "not_support",
        "not available",
        "cannot process",
        "can't process",
        "cannot handle",
        "can't handle",
        "only supports text",
        "text-only",
        "text only",
        "not found",
        "no endpoint",
        "invalid content type",
        "unsupported content type",
        "unsupported_value",
        "不支持",
        "无法处理",
        "仅支持文本",
    )
    return any(keyword in msg for keyword in media_kw) and any(
        keyword in msg for keyword in reason_kw
    )


def _detect_media_modalities(text: str) -> set[str]:
    """Modalities named explicitly by a provider error; never guesses."""
    detected: set[str] = set()
    if any(value in text for value in ("image", "vision", "图片", "图像")):
        detected.add("image")
    if any(value in text for value in ("audio", "input_audio", "音频")):
        detected.add("audio")
    if any(value in text for value in ("video", "video_url", "视频")):
        detected.add("video")
    if any(value in text for value in ("input_file", "file input", "file_data", "文件")):
        detected.add("file")
    return detected


def _media_error_is_specific(exc: BaseException) -> bool:
    """Whether the error names a modality instead of only saying "multimodal"."""
    return bool(_detect_media_modalities(_exception_search_text(exc)))


def _media_error_modalities(
    exc: BaseException,
    requested: set[str],
) -> set[str]:
    detected = _detect_media_modalities(_exception_search_text(exc))
    matched = detected & set(requested)
    return matched or set(requested)


def _is_stream_options_error(exc: BaseException) -> bool:
    """Return True only when retrying without stream_options can help."""
    msg = _exception_search_text(exc)
    stream_kw = ("stream_options", "include_usage")
    reason_kw = (
        "not supported",
        "does not support",
        "doesn't support",
        "unsupported",
        "unknown",
        "unexpected",
        "unrecognized",
        "extra fields",
        "extra inputs",
        "extra_forbidden",
        "not allowed",
        "not permitted",
        "invalid",
    )
    return any(keyword in msg for keyword in stream_kw) and any(
        keyword in msg for keyword in reason_kw
    )


# ---------------------------------------------------------------------------
# Raw-httpx streaming transport.
#
# The OpenAI Python SDK drops the pooled connection on every streamed request,
# so each agent step re-runs TCP + TLS (measured ~240 ms + ~250 ms per step,
# 4/4 requests over 1 s / 3 s / 6 s gaps). The same request sent through the
# shared ``executor_http_client`` reuses the connection instead (verified with
# the transport trace). This path therefore talks to the endpoint directly and
# hands the consumer the exact chunk shape it already accepts: the loop below
# reads ``chunk.choices[0].delta`` / ``chunk.model`` / ``chunk.usage`` through
# ``getattr``, so a SimpleNamespace tree is a drop-in replacement.
#
# Selected by ``LLM_STREAM_TRANSPORT=httpx``; the default stays on the SDK.
# ---------------------------------------------------------------------------

STREAM_TRANSPORT_ENV = "LLM_STREAM_TRANSPORT"


def _stream_transport_mode() -> str:
    """Which transport serves streamed chat completions.

    Defaults to ``httpx``: the SDK's ``Stream`` stops at the ``[DONE]`` sentinel
    without draining the response body, so httpx never records
    ``receive_response_body.complete`` and discards the connection. Every step
    then paid a fresh TCP + TLS handshake. Measured on the real worker with 6 s
    step gaps: median first chunk 2167 ms (sdk) vs 1929 ms (httpx), with 5/5
    connection reuse on the httpx path.

    Set ``LLM_STREAM_TRANSPORT=sdk`` to fall back to the SDK path (kept for
    comparison and as an escape hatch if an endpoint rejects the direct call).
    """
    raw = str(os.getenv(STREAM_TRANSPORT_ENV) or "").strip().lower()
    if raw in {"sdk", "openai", "legacy"}:
        return "sdk"
    return "httpx"


def _direct_stream_target(client: Any) -> Any:
    """The object the raw-httpx transport should drive for this client.

    A bare OpenAI client exposes ``_client``/``base_url`` itself. The executor
    facade (``ExecutorLLMClient``) exposes neither; each of its ``candidates``
    carries the OpenAI client instead, and all candidates share one httpx client.
    Resolve through the facade so the direct path can be selected and measured on
    the production client shape.
    """
    inner = getattr(client, "_client", None)
    if callable(getattr(inner, "stream", None)) and str(getattr(client, "base_url", "") or "").strip():
        return client
    candidates = getattr(client, "candidates", None)
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            target = candidate.get("client")
            target_inner = getattr(target, "_client", None)
            if callable(getattr(target_inner, "stream", None)) and str(
                getattr(target, "base_url", "") or ""
            ).strip():
                return target
    return None


def _supports_raw_http_stream(client: Any) -> bool:
    """Whether the raw-httpx transport can serve this client."""
    return _direct_stream_target(client) is not None


PREFER_DIRECT_ENV = "LLM_STREAM_PREFER_DIRECT"


def _prefer_direct_stream() -> bool:
    """Whether the preferred candidate streams over the shared httpx client.

    The executor facade advertises ``stream_completion`` and
    ``_myagent_transport_enabled`` whenever every candidate carries a transport,
    and that branch is checked first. Its transports read the response through
    the shared httpx client from pool threads, so this module's per-request trace
    never sees them and the transport metrics stay zero. Enabling this routes the
    stream through the direct path instead -- inside the facade's candidate loop,
    so candidate fallback and modality routing are preserved. Disable with
    ``LLM_STREAM_PREFER_DIRECT=0``.
    """
    raw = str(os.getenv(PREFER_DIRECT_ENV) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _fast_wire_json(payload: Any) -> Optional[bytes]:
    """Encode ordinary JSON without accepting types that httpx would reject."""
    if _wire_orjson is None:
        return None
    return encode_plain_json(payload, encoder=_wire_orjson)


def _http_stream_chat_completion(
    client: Any,
    *,
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    timeout: Optional[float],
    should_abort: Optional[Callable[[], bool]] = None,
) -> Iterator[Any]:
    """Yield OpenAI-shaped chunk objects parsed from an SSE response.

    Reads to the terminal ``[DONE]`` (or a clean EOF) so the connection returns
    to the pool; only an abort closes early, and that is the one case where the
    connection is intentionally not reused.
    """
    http_client = getattr(client, "_client", None)
    if not hasattr(http_client, "stream"):
        raise HttpStreamTransportError("raw httpx transport requested but the client exposes no httpx.Client")
    # The SDK path starts the transport trace inside its own request handling;
    # this path bypasses that, so start it here. Without it the trace extension
    # is never installed and every transport metric reads back as zero.
    start_trace = getattr(http_client, "start_transport_trace", None)
    if callable(start_trace):
        try:
            start_trace()
        except Exception:
            logger.debug("无法启动传输 trace", exc_info=True)
    request_timeout = float(timeout) if timeout else None
    done = False
    finish_trace = getattr(http_client, "finish_transport_trace", None)

    def _publish_trace() -> None:
        """Settle the trace so its snapshot is published for later readers."""
        if not callable(finish_trace):
            return
        try:
            finish_trace()
        except Exception:
            logger.debug("无法结算传输 trace", exc_info=True)

    try:
        from agent_request_timing import current_request_trace, send_path_stage

        encode_started = time.perf_counter()
        with send_path_stage("wire_json_fastpath"):
            encoded = _fast_wire_json(payload)
        body_kwargs = {"json": payload}
        if encoded is not None:
            trace = current_request_trace()
            if trace is not None:
                trace.mark("wire_json_encode_started", encode_started)
                trace.mark("wire_json_encode_completed")
            body_kwargs = {"content": encoded}
            if not any(str(key).lower() == "content-type" for key in headers):
                headers = {**headers, "Content-Type": "application/json"}
        with http_client.stream(
            "POST", url, **body_kwargs, headers=headers,
            **({"timeout": request_timeout} if request_timeout else {}),
        ) as response:
            if response.status_code >= 400:
                try:
                    error_body = response.read().decode("utf-8", "replace")
                except Exception:
                    error_body = ""
                message = "HTTP %s" % response.status_code
                provider_code = ""
                try:
                    parsed = json.loads(error_body)
                    err = parsed.get("error") if isinstance(parsed, dict) else None
                    if isinstance(err, dict):
                        message = str(err.get("message") or message)
                        provider_code = str(err.get("code") or err.get("type") or "")
                    elif isinstance(err, str) and err:
                        message = err
                except Exception:
                    if error_body:
                        message = "%s: %s" % (message, error_body[:500])
                raise HttpStreamTransportError(
                    message, status_code=int(response.status_code),
                    body=error_body, provider_code=provider_code,
                )
            for line in response.iter_lines():
                if should_abort is not None and should_abort():
                    return
                if not line:
                    continue
                if line.startswith("data:"):
                    data = line[5:].strip()
                elif line.startswith(":"):
                    continue
                else:
                    continue
                if not data:
                    continue
                if data == "[DONE]":
                    # The sentinel ends the protocol, not the HTTP body. Stopping
                    # here leaves the response unconsumed, and httpx then discards
                    # the connection instead of pooling it -- the transport trace
                    # shows ``receive_response_body.started`` followed by
                    # ``response_closed`` + ``receive_response_body.failed``, i.e.
                    # every step paid a fresh TCP + TLS handshake. Keep draining
                    # until the iterator ends so the connection returns to the pool.
                    done = True
                    continue
                try:
                    body = json.loads(data)
                except Exception:
                    logger.debug("跳过无法解析的流式分片: %s", log_safety.digest(data))
                    continue
                yield _chunk_namespace(body)
            # The `with` block just closed the response; publish the metrics now
            # so the consumer's transport_breakdown is populated even though it
            # reads from a different thread than the one that ran the request.
            _publish_trace()
    except HttpStreamTransportError:
        _publish_trace()
        raise
    except Exception as exc:
        _publish_trace()
        if should_abort is not None and should_abort():
            return
        raise HttpStreamTransportError(
            "raw httpx stream failed: %s" % exc,
            status_code=response_status_code(exc),
        ) from exc



def _chunk_namespace(body: Dict[str, Any]) -> Any:
    """Mirror the SDK chunk shape the consumer reads through ``getattr``."""
    choices: List[Any] = []
    for raw_choice in body.get("choices") or []:
        if not isinstance(raw_choice, dict):
            continue
        raw_delta = raw_choice.get("delta")
        delta = None
        if isinstance(raw_delta, dict):
            delta = SimpleNamespace(
                content=raw_delta.get("content"),
                tool_calls=_tool_call_deltas_namespace(raw_delta.get("tool_calls")),
            )
            for field in ("reasoning_content", "reasoning"):
                if raw_delta.get(field) is not None:
                    setattr(delta, field, raw_delta.get(field))
        choices.append(SimpleNamespace(
            delta=delta,
            finish_reason=raw_choice.get("finish_reason"),
            stop_reason=raw_choice.get("stop_reason"),
        ))
    return SimpleNamespace(
        model=body.get("model"),
        usage=body.get("usage"),
        choices=choices,
    )


def _tool_call_deltas_namespace(raw_calls: Any) -> Optional[List[Any]]:
    if not isinstance(raw_calls, list):
        return None
    out: List[Any] = []
    for index, call in enumerate(raw_calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        out.append(SimpleNamespace(
            index=call.get("index", index),
            id=call.get("id"),
            function=SimpleNamespace(
                name=fn.get("name"),
                arguments=fn.get("arguments"),
            ),
        ))
    return out or None


# Keys owned by the SDK call signature; everything else (model, messages,
# tools, temperature, ...) is the wire payload.
_SDK_ONLY_KWARGS = frozenset({"timeout", "extra_headers", "extra_query", "extra_body", "request_context", "stream"})


def _openai_base_url(client: Any) -> str:
    base = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    if not base:
        raise HttpStreamTransportError("raw httpx transport requested but the client exposes no base_url")
    return base


def _openai_request_headers(client: Any) -> Dict[str, str]:
    """Auth + default headers the SDK would have attached, as a plain dict.

    ``Omit`` sentinels are dropped: the SDK substitutes those with absence, so
    stringifying them would put a bogus header value on the wire.
    """
    from openai._types import NotGiven as _NotGiven
    from openai._types import Omit as _Omit

    def usable(value: Any) -> bool:
        return value is not None and not isinstance(value, _Omit) and not isinstance(value, _NotGiven)

    headers: Dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    try:
        auth_headers = client.auth_headers()
        if isinstance(auth_headers, dict):
            headers.update({str(k): str(v) for k, v in auth_headers.items() if usable(v)})
    except Exception:
        api_key = str(getattr(client, "api_key", "") or "").strip()
        if api_key:
            headers["Authorization"] = "Bearer %s" % api_key
    for attr in ("default_headers", "_custom_headers"):
        extra = getattr(client, attr, None)
        if not extra:
            continue
        try:
            headers.update({str(k): str(v) for k, v in dict(extra).items() if usable(v)})
        except Exception:
            pass
    try:
        user_agent = client.user_agent
        if usable(user_agent) and "User-Agent" not in headers:
            headers["User-Agent"] = str(user_agent)
    except Exception:
        pass
    return headers


def _open_raw_http_stream(
    client: Any,
    request_kwargs: Dict[str, Any],
    *,
    include_usage: bool,
    request_context: Optional[Any] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> Iterator[Any]:
    """Send one streamed chat completion over the shared httpx client.

    Reuses the caller's request kwargs verbatim so the two transports are
    comparable field for field; ``tools`` / ``messages`` are passed by
    reference, exactly as the SDK path passes them.
    """
    from agent_request_timing import mark_send_path
    mark_send_path("raw_request_prepare_started")
    payload: Dict[str, Any] = {}
    for key, value in request_kwargs.items():
        if key in _SDK_ONLY_KWARGS or value is None:
            continue
        payload[key] = value
    extra_body = request_kwargs.get("extra_body")
    if isinstance(extra_body, dict):
        for key, value in extra_body.items():
            payload.setdefault(key, value)
    payload["stream"] = True
    if include_usage:
        payload["stream_options"] = {"include_usage": True}
    url = _openai_base_url(client).rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    headers = _openai_request_headers(client)
    mark_send_path("raw_request_prepare_completed")
    return _http_stream_chat_completion(
        client,
        url=url,
        payload=payload,
        headers=headers,
        timeout=request_kwargs.get("timeout"),
        should_abort=should_abort,
    )


_MEDIA_PART_KINDS = {
    "image": "image",
    "image_url": "image",
    "input_image": "image",
    "input_audio": "audio",
    "video_url": "video",
    "file": "file",
    "input_file": "file",
}
_MEDIA_DATA_KINDS = {"image": "image", "audio": "audio", "video": "video"}


def _part_media_kind(part: Any) -> str:
    """Classify one content part by modality; '' means it carries no media."""
    if isinstance(part, InlineImage):
        return "image"
    if not isinstance(part, dict):
        return ""
    return _MEDIA_PART_KINDS.get(str(part.get("type") or "").strip().lower(), "")


def _file_part_media_kind(part: Dict[str, Any]) -> str:
    """A generic file part still declares what it carries through its data URL."""
    value = part.get("file") if isinstance(part.get("file"), dict) else part
    data = str(value.get("file_data") or "")
    match = re.match(r"data:([a-z0-9.+-]+)/", data, re.IGNORECASE)
    return _MEDIA_DATA_KINDS.get((match.group(1) if match else "").lower(), "file")


def _file_part_hint(part: Dict[str, Any]) -> str:
    """Name, size and MIME of an inlined file, so a placeholder stays actionable."""
    value = part.get("file") if isinstance(part.get("file"), dict) else part
    name = str(value.get("filename") or "")
    data = str(value.get("file_data") or "")
    match = re.match(r"data:([^;]+);base64,([A-Za-z0-9+/=]*)", data)
    mime = match.group(1) if match else ""
    size = (len(match.group(2)) * 3 // 4) if match else 0
    details = ", ".join(item for item in (name, f"{size} bytes" if size else "", mime) if item)
    return f" ({details})" if details else ""


_HANDLE_ID_RE = re.compile(r"sha256:[a-f0-9]{64}")
_HANDLE_PATH_RE = re.compile(r'"((?:[A-Za-z]:[\\/]|\\\\|/|\.{1,2}[\\/])[^"]*)"')
_HANDLE_MARKERS = ("归一化副本", "Normalized copy", "请求预览", "request preview")


def _recover_handle(text: str) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """Recover the attachment ref and normalized path from a projected image handle."""
    text = str(text or "")
    identities = _HANDLE_ID_RE.findall(text)
    if not identities or not any(marker in text for marker in _HANDLE_MARKERS):
        # Never claim an unrelated sha256 (tool output, user prose) as a handle.
        return None, None
    path = None
    for match in _HANDLE_PATH_RE.finditer(text):
        candidate = match.group(1)
        if _media_kind_for_path(candidate) != "image":
            continue
        try:
            path = json.loads('"%s"' % candidate)
        except ValueError:
            path = candidate.replace("\\\\", "\\")
    return {"attachmentId": identities[-1]}, path


def _api_messages_have_media(api_messages: List[Dict[str, Any]]) -> bool:
    for message in api_messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        if any(_part_media_kind(part) for part in content):
            return True
    return False


def _api_messages_required_modalities(
    api_messages: List[Dict[str, Any]],
) -> set[str]:
    required: set[str] = set()
    for message in api_messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            kind = _part_media_kind(part)
            if not kind:
                continue
            required.add(_file_part_media_kind(part) if kind == "file" else kind)
    return required


def _strip_media_from_api_messages(
    api_messages: List[Dict[str, Any]],
    modalities: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """Project rejected media to text and leave accepted media untouched.

    ``modalities=None`` strips every media kind.  A placeholder always keeps a
    resolvable reference (normalized path, URL, file name and MIME), so the
    omitted content can still be read with file tools or delegated.
    """
    from attachments.messages_text import request_omitted_image_text
    from attachments import prompt_language

    language = prompt_language()
    target = set(modalities) if modalities else None
    cleaned: List[Dict[str, Any]] = []
    for message in api_messages:
        content = message.get("content")
        if not isinstance(content, list):
            cleaned.append(message)
            continue
        text_parts: List[str] = []
        kept_parts: List[Dict[str, Any]] = []
        stripped = False
        for part in content:
            if not isinstance(part, dict):
                continue
            kind = _part_media_kind(part)
            if kind == "file":
                kind = _file_part_media_kind(part)
            if not kind:
                if str(part.get("type") or "").strip().lower() == "text":
                    text_parts.append(str(part.get("text") or ""))
                else:
                    kept_parts.append(part)
                continue
            if target is not None and kind not in target:
                kept_parts.append(part)
                continue
            stripped = True
            if kind == "image":
                ref = part.get("attachment")
                path = None
                if not isinstance(ref, dict) and text_parts:
                    # project_request_images emits a handle immediately before the
                    # payload; reuse it instead of guessing across the whole message.
                    ref, path = _recover_handle(text_parts[-1])
                    if isinstance(ref, dict):
                        text_parts.pop()
                if isinstance(ref, dict):
                    text_parts.append(request_omitted_image_text(ref, path, language))
                    continue
                value = part.get("image_url") or {}
                url = str(value.get("url") if isinstance(value, dict) else value)
                original = f"; original URL: {url}" if url.startswith(("http://", "https://")) else ""
                text_parts.append("[image omitted because this model does not declare image input" + original + "]")
            elif kind == "video":
                text_parts.append("[该消息包含视频，但当前模型不支持，已用此文本占位]")
                value = part.get("video_url") or {}
                url = str(value.get("url") if isinstance(value, dict) else value)
                if url.startswith(("http://", "https://")):
                    text_parts.append(url)
            elif kind == "audio":
                text_parts.append("[该消息包含音频，但当前模型不支持，已用此文本占位]")
            else:
                text_parts.append(
                    "[该消息包含文件，但当前模型不支持，已用此文本占位]" + _file_part_hint(part)
                )
        if not stripped and kept_parts:
            cleaned.append(message)
            continue
        joined = " ".join(item for item in text_parts if item).strip()
        if kept_parts:
            merged: List[Dict[str, Any]] = [{"type": "text", "text": joined}] if joined else []
            cleaned.append({**message, "content": merged + kept_parts})
        else:
            cleaned.append({**message, "content": joined})
    return cleaned

def _inject_non_image_fallback_instruction(
    api_messages: List[Dict[str, Any]],
    required_modalities: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """Inject fallback guidance without creating a trailing system turn."""
    if required_modalities is not None and not (required_modalities - {"image"}):
        return api_messages
    modality_labels = {
        "audio": "音频",
        "video": "视频",
        "file": "文件",
    }
    labels = "、".join(
        modality_labels[item]
        for item in ("audio", "video", "file")
        if item in set(required_modalities or ())
    ) or "多媒体"
    instruction = (
        f"[多模态委派提示] 当前主模型不支持直接读取本次请求中的{labels}。"
        "如果回答需要理解这些内容，请调用 task 工具（action=start，run_in_background=false），"
        "从 model_profile_id 候选中选择明确支持所需输入模态的模型；"
        "将相邻用户消息中的媒体 URL 或本地附件路径、用户问题完整写入 prompt；"
        "prompt 中的本地附件路径必须用英文双引号完整包裹，"
        "取得 subagent 的识别结果后再继续回答。不要猜测媒体内容；"
        "若没有可用的兼容模型，请明确告知用户。"
    )
    out = [dict(message) for message in api_messages]
    for index, message in enumerate(out):
        if str(message.get("role") or "").strip().lower() != "system":
            continue
        current = str(message.get("content") or "").rstrip()
        if instruction not in current:
            out[index] = {
                **message,
                "content": f"{current}\n\n{instruction}".strip(),
            }
        return out
    out.insert(0, {"role": "system", "content": instruction})
    return out


def _serialized_messages_to_text_only(
    api_messages: List[Dict[str, Any]],
    rejected: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """Strip the rejected modalities and keep every accepted one on the wire.

    ``rejected`` narrows the projection to the modalities the target model
    cannot read; ``None`` keeps the legacy "strip all media" behaviour.
    """
    required_modalities = _api_messages_required_modalities(api_messages)
    target = (required_modalities & set(rejected)) if rejected else required_modalities
    if not target:
        return api_messages
    return _inject_non_image_fallback_instruction(
        _strip_media_from_api_messages(api_messages, target),
        target - {"image"},
    )


def _is_glm_model(model: str) -> bool:
    s = str(model or "").strip().lower()
    return s.startswith("glm-")



def _media_kind_for_path(p: str) -> str:
    ext = "." + str(p or "").rsplit(".", 1)[-1].lower() if "." in str(p) else ""
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _AUDIO_EXTS:
        return "audio"
    if ext in _VIDEO_EXTS:
        return "video"
    return ""


def _text_only_media_part(local_path: str) -> Dict[str, str]:
    """Build the delegated text part for a stripped local media attachment."""
    kind = _media_kind_for_path(local_path)
    label = {
        "image": "[图片已省略：此模型不接受图片输入]",
        "audio": "[音频附件（如需要播放请委派给多模态子代理）]",
        "video": "[视频附件（如需要播放请委派给多模态子代理）]",
    }.get(kind, "[附件（如需要处理请委派给多模态子代理）]")
    return {"type": "text", "text": '%s"%s"' % (label, local_path)}


def _local_file_reference_text(local_path: str, kind: str = "") -> Dict[str, str]:
    """Text stand-in for a local file that is not sent as a media part.

    Keeps an absolute, quoted path so the model can read the file with file
    tools or hand it to a capable sub-agent; never fabricates a media part the
    target model cannot decode.
    """
    # Plain quoting keeps Windows separators copy-pasteable into a tool call or
    # a sub-agent prompt; JSON escaping would double every backslash.
    quoted = f'"{local_path}"'
    if kind == "image":
        text = f"[图片未接入本次请求：{quoted}（只读；需要识别时用文件工具或委派支持图片输入的模型）]"
    else:
        text = f"[本地文件：{quoted}（只读；需要内容时用文件工具读取）]"
    return {"type": "text", "text": text}


def messages_to_openai_params(
    messages: List[Any],
    *,
    expand_media_paths: bool = True,
    thinking_format: Optional[str] = None,
    native_tool_images: bool = False,
    defer_images: bool = False,
    image_enabled: Optional[bool] = None,
    file_enabled: bool = False,
    client: Any = None,
    language: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """将 UserMessage / AssistantMessage / ToolMessage / SystemMessage 转为 API messages 列表。"""
    api_msgs: List[Dict[str, Any]] = []
    tf = str(thinking_format or "deepseek").strip().lower()
    if tf not in {"deepseek", "reasoning", "think_blocks", "none", "canonical"}:
        tf = "deepseek"
    strip_think = tf not in {"think_blocks", "canonical"}
    reasoning_field: Optional[str] = (
        "reasoning_content"
        if tf in {"deepseek", "canonical"}
        else ("reasoning" if tf == "reasoning" else None)
    )
    for m in messages:
        if isinstance(m, SystemMessage):
            api_msgs.append({"role": "system", "content": m.content or ""})
        elif isinstance(m, UserMessage):
            from attachments.admission import text_requires_admission
            from attachments.content import scan_enabled

            cached_scan = m._attachment_text_scan_cache
            scan_paths = scan_enabled()
            plain_text = isinstance(m.content, str)
            scan_is_cached = (plain_text and cached_scan is not None
                              and cached_scan[0] is m.content and cached_scan[1] == scan_paths)
            if not scan_is_cached:
                if plain_text and not text_requires_admission(m.content, scan_paths=scan_paths, scan_remote=True):
                    # Cache only a negative syntax probe. Files, URLs, image refs
                    # and request-specific image policy still take their live paths.
                    m._attachment_text_scan_cache = (m.content, scan_paths)
                else:
                    m._attachment_text_scan_cache = None
                    m.content = durable_content(m.content, scan=plain_text, remote=True)
            if isinstance(m.content, list):
                content_parts: List[Dict[str, Any]] = []
                for raw_part in m.content:
                    if isinstance(raw_part, InlineImage):
                        content_parts.append(raw_part)
                        continue
                    if not isinstance(raw_part, dict):
                        content_parts.append({"type": "text", "text": str(raw_part)})
                        continue
                    part_type = str(raw_part.get("type") or "").strip().lower()
                    if part_type == "text":
                        raw_text = str(raw_part.get("text") or "")
                        # Images have already been admitted; do not scan handles again.
                        content_parts.append({"type": "text", "text": raw_text})
                        continue
                    if part_type != "local_file":
                        content_parts.append(raw_part)
                        continue
                    local_file = raw_part.get("local_file")
                    local_path = str(
                        (local_file.get("path") if isinstance(local_file, dict) else local_file)
                        or raw_part.get("path")
                        or ""
                    ).strip()
                    if not local_path:
                        continue
                    if not expand_media_paths:
                        seen_text = "".join(
                            str(p.get("text") or "")
                            for p in content_parts
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                        if local_path not in seen_text:
                            content_parts.append(_text_only_media_part(local_path))
                        continue
                    # Pass the raw path: json.dumps used to double Windows
                    # separators, so every local path failed the exists() probe
                    # and fell through to the generic file branch.
                    expanded_local = _expand_local_media_paths_in_text(local_path)
                    if isinstance(expanded_local, list):
                        content_parts.extend(
                            part
                            for part in expanded_local
                            if isinstance(part, dict) and part.get("type") != "text"
                        )
                        continue
                    kind = _media_kind_for_path(local_path)
                    path = Path(local_path).expanduser()
                    if kind == "image" or not file_enabled:
                        # A png that reached this point was not admitted as an
                        # image; sending it as a generic file part made the
                        # request require "file" input and got the whole message
                        # degraded. Reference it as text instead.
                        content_parts.append(_local_file_reference_text(local_path, kind))
                        continue
                    try:
                        if path.is_file() and path.stat().st_size <= _MAX_INLINE_MEDIA_BYTES:
                            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                            content_parts.append({
                                "type": "file",
                                "file": {
                                    "filename": path.name,
                                    "file_data": f"data:{mime};base64,{encoded}",
                                },
                            })
                        else:
                            content_parts.append(_local_file_reference_text(local_path, kind))
                    except OSError:
                        content_parts.append(_local_file_reference_text(local_path, kind))
                api_msgs.append({"role": "user", "content": content_parts})
            elif isinstance(m.content, str):
                content = (
                    _expand_media_paths_in_text(m.content)
                    if expand_media_paths
                    else m.content
                )
                api_msgs.append({"role": "user", "content": content})
            else:
                api_msgs.append({"role": "user", "content": str(m.content)})
        elif isinstance(m, AssistantMessage):
            raw_content = m.content or ""
            content = strip_think_blocks(raw_content) if strip_think else raw_content
            item: Dict[str, Any] = {"role": "assistant", "content": content}
            if m.tool_calls:
                item["tool_calls"] = format_tool_calls_for_openai_api(m.tool_calls)
            ak = getattr(m, "additional_kwargs", None) or {}
            rc = None
            if isinstance(ak, dict):
                rc = ak.get("reasoning_content", None)
                if rc is None:
                    rc = ak.get("reasoning", None)
                responses_state = ak.get("_myagent_responses")
                if isinstance(responses_state, dict):
                    item["_myagent_responses"] = dict(responses_state)
            if rc is not None and reasoning_field is not None:
                item[reasoning_field] = str(rc)
            api_msgs.append(item)
        elif isinstance(m, ToolMessage):
            api_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": m.tool_call_id or "",
                    "content": durable_content(m.content),
                }
            )
        else:
            c = getattr(m, "content", str(m))
            api_msgs.append({"role": "user", "content": str(c)})
    if defer_images:
        return api_msgs
    api_msgs = project_request_images(
        api_msgs, image_enabled=expand_media_paths if image_enabled is None else image_enabled,
        client=client, language=language)
    return api_msgs if native_tool_images else chat_tool_images(api_msgs)


def _messages_to_text_only_params(
    messages: List[Any],
    *,
    required_modalities: Optional[set[str]] = None,
    thinking_format: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Rebuild a failed multimodal request from the original messages.

    String user messages keep their original local paths. Already-structured
    multimodal messages have no recoverable local path, so their media parts
    use the explicit placeholder instead.
    """
    fallback_messages = _strip_media_from_api_messages(
        messages_to_openai_params(
            messages,
            expand_media_paths=False,
            thinking_format=thinking_format,
        )
    )
    return _inject_non_image_fallback_instruction(
        fallback_messages,
        required_modalities or _messages_required_modalities(messages) or {"image"},
    )


def _messages_required_modalities(messages: List[Any]) -> set[str]:
    serialized = messages_to_openai_params(messages, expand_media_paths=True)
    return _api_messages_required_modalities(serialized)


def _client_input_modalities(client: Any) -> set[str]:
    raw = getattr(client, "_myagent_input_modalities", None)
    if isinstance(raw, (list, tuple, set, frozenset)):
        values = {str(item or "").strip().lower() for item in raw}
        return {item for item in values if item in {"text", "image", "audio", "video", "file"}}
    if bool(getattr(client, "_myagent_multimodal_input", False)):
        return {"text", "image", "audio", "video", "file"}
    return {"text"}



def _system_message_text(message: Dict[str, Any]) -> str:
    """Return system text without rewriting ordinary string content."""
    content = message.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, dict) and str(part.get("type") or "") == "text":
                parts.append(str(part.get("text") or ""))
            elif not isinstance(part, dict):
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def _merge_system_prompt_for_single_system_model(
    api_messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Project chat history onto a leading, single-system-message protocol.

    Leading system messages are joined in order. Later system messages become
    user messages in place, matching DSH's single-slot degradation strategy.
    A system message inside an unfinished assistant/tool transaction cannot be
    converted to user without invalidating the transaction, so it is folded
    into the leading system prompt instead.
    """
    messages = list(api_messages or [])
    if not any(str(item.get("role") or "") == "system" for item in messages):
        return messages

    leading_texts: List[str] = []
    leading_template: Optional[Dict[str, Any]] = None
    index = 0
    while index < len(messages) and str(messages[index].get("role") or "") == "system":
        message = messages[index]
        text = _system_message_text(message)
        if text.strip():
            if leading_template is None:
                leading_template = dict(message)
            leading_texts.append(text)
        index += 1

    projected: List[Dict[str, Any]] = []
    pending_tool_call_ids: set[str] = set()
    pending_anonymous_tool_calls = 0

    for message in messages[index:]:
        role = str(message.get("role") or "")
        if role == "system":
            text = _system_message_text(message)
            if not text.strip():
                continue
            if pending_tool_call_ids or pending_anonymous_tool_calls:
                if leading_template is None:
                    leading_template = dict(message)
                leading_texts.append(text)
            else:
                converted = dict(message)
                converted["role"] = "user"
                projected.append(converted)
            continue

        projected.append(message)
        if role == "assistant":
            calls = message.get("tool_calls")
            if isinstance(calls, list) and calls:
                pending_tool_call_ids = {
                    str(call.get("id") or "")
                    for call in calls
                    if isinstance(call, dict) and str(call.get("id") or "")
                }
                pending_anonymous_tool_calls = max(0, len(calls) - len(pending_tool_call_ids))
            else:
                pending_tool_call_ids.clear()
                pending_anonymous_tool_calls = 0
        elif role == "tool" and (pending_tool_call_ids or pending_anonymous_tool_calls):
            tool_call_id = str(message.get("tool_call_id") or "")
            if tool_call_id in pending_tool_call_ids:
                pending_tool_call_ids.discard(tool_call_id)
            elif pending_anonymous_tool_calls:
                pending_anonymous_tool_calls -= 1
        elif role != "tool":
            pending_tool_call_ids.clear()
            pending_anonymous_tool_calls = 0

    if leading_texts:
        head = dict(leading_template or {"role": "system"})
        head["role"] = "system"
        head["content"] = "\n\n".join(leading_texts)
        projected.insert(0, head)
    return projected


def _mark_client_multimodal_failed(client: Any, exc: BaseException) -> None:
    try:
        setattr(client, "_myagent_multimodal_input", False)
    except Exception:
        pass
    callback = getattr(client, "_myagent_mark_multimodal_failed", None)
    if callable(callback):
        try:
            callback(exc)
        except Exception:
            logger.warning("记录模型多模态能力失败", exc_info=True)


def _mark_client_modalities_failed(
    client: Any,
    modalities: set[str],
    exc: BaseException,
) -> None:
    rejected = {
        modality
        for modality in modalities
        if modality in {"image", "audio", "video", "file"}
    }
    if not rejected:
        _mark_client_multimodal_failed(client, exc)
        return
    remaining = _client_input_modalities(client) - rejected
    try:
        setattr(client, "_myagent_input_modalities", sorted(remaining | {"text"}))
        setattr(
            client,
            "_myagent_multimodal_input",
            bool(remaining & {"image", "audio", "video", "file"}),
        )
    except Exception:
        pass
    callback = getattr(client, "_myagent_mark_modalities_failed", None)
    if callable(callback):
        try:
            callback(sorted(rejected), exc)
            return
        except Exception:
            logger.warning("记录模型具体模态能力失败", exc_info=True)
    legacy_callback = getattr(client, "_myagent_mark_multimodal_failed", None)
    if callable(legacy_callback):
        try:
            legacy_callback(exc)
        except Exception:
            logger.warning("记录模型多模态能力失败", exc_info=True)


def _messages_to_params_for_client(
    client: Any,
    messages: List[Any],
    *,
    thinking_format: Optional[str] = None,
) -> List[Dict[str, Any]]:
    fmt = str(thinking_format or "").strip().lower()
    if not fmt:
        fmt = str(getattr(client, "_myagent_thinking_format", "") or "").strip().lower()
    if not fmt:
        fmt = "deepseek"
    modalities = _client_input_modalities(client)
    serialized = messages_to_openai_params(
        messages, expand_media_paths=bool(modalities - {"text"}), thinking_format=fmt,
        native_tool_images=bool(getattr(client, "_myagent_transport_enabled", False)),
        defer_images=bool(getattr(client, "_myagent_transport_enabled", False)),
        image_enabled="image" in modalities, file_enabled="file" in modalities, client=client,
        language=getattr(client, "_myagent_prompt_language", None),
    )
    if str(getattr(client, "_myagent_system_prompt_mode", "preserve") or "").lower() == "merge":
        serialized = _merge_system_prompt_for_single_system_model(serialized)
    if bool(getattr(client, "_myagent_transport_enabled", False)):
        return serialized
    missing = _api_messages_required_modalities(serialized) - modalities
    if missing:
        return _serialized_messages_to_text_only(serialized, rejected=missing)
    if modalities <= {"text"}:
        return _strip_media_from_api_messages(serialized)
    return serialized



def parse_assistant_message(
    msg: Any,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> AssistantTurn:
    """解析 chat.completions 返回的 assistant message（content、tool_calls、reasoning_content）。"""
    content = _normalize_content_text(_get_nested_attr_or_key(msg, "content"))
    reasoning, reasoning_field = _extract_reasoning_text_and_field(msg)
    content = _strip_native_boundary_tokens(content).strip()
    reasoning = _strip_native_boundary_tokens(reasoning).strip() or None

    raw_calls = _get_nested_attr_or_key(msg, "tool_calls")
    tool_calls: Optional[List[Dict[str, Any]]] = None
    if raw_calls:
        tool_calls = []
        for tc in raw_calls:
            fn = _get_nested_attr_or_key(tc, "function")
            name = _get_nested_attr_or_key(fn, "name") if fn else ""
            raw_args = _get_nested_attr_or_key(fn, "arguments") if fn else "{}"
            tid = _get_nested_attr_or_key(tc, "id") or ""
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except json.JSONDecodeError:
                logger.warning("工具参数 JSON 解析失败，使用空对象: %s", log_safety.digest(raw_args))
                args = {}
            tool_calls.append({"name": name, "args": args, "id": tid})
    if tools is not None:
        content, reasoning, tool_calls, _ = _repair_dsml_turn(
            content,
            reasoning,
            tools,
            tool_calls,
        )
    return AssistantTurn(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=reasoning,
        reasoning_field=reasoning_field,
    )


class _InvalidLLMResponseError(RuntimeError):
    pass


class _LogicalRequestBudget:
    """Thread-safe budget shared by hedge, error retry, and model fallback."""

    def __init__(self) -> None:
        self.started_at = time.monotonic()
        self.deadline_at = self.started_at + OPENAI_TOTAL_DEADLINE_SEC
        self._physical_started = 0
        self._lock = threading.Lock()

    def claim(self) -> bool:
        with self._lock:
            if time.monotonic() >= self.deadline_at:
                return False
            if self._physical_started >= OPENAI_TOTAL_REQUEST_BUDGET:
                return False
            self._physical_started += 1
            return True

    @property
    def physical_started(self) -> int:
        with self._lock:
            return self._physical_started

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self._physical_started >= OPENAI_TOTAL_REQUEST_BUDGET


_RECOVERY_BUDGET_LOCAL = threading.local()


def _bind_recovery_budget(budget: Optional[_LogicalRequestBudget]) -> None:
    if budget is None:
        try:
            del _RECOVERY_BUDGET_LOCAL.current
        except AttributeError:
            pass
        return
    _RECOVERY_BUDGET_LOCAL.current = budget


def _claim_additional_recovery_request() -> bool:
    """Claim a nested physical request, such as a fallback model candidate."""
    budget = getattr(_RECOVERY_BUDGET_LOCAL, "current", None)
    return True if budget is None else bool(budget.claim())


def run_nonstream_request_with_recovery(
    call: Callable[[], Any],
    *,
    validator: Optional[Callable[[Any], bool]] = None,
    retriable_error: Optional[Callable[[BaseException], bool]] = None,
    request_name: str = "chat.completions",
    recovery_budget: Optional[_LogicalRequestBudget] = None,
) -> Any:
    """Run one non-stream request through the shared hedge/retry budget.

    A hedge is another concurrent physical request started while earlier calls
    are still unresolved. Explicit retriable failures schedule a bounded
    backoff retry. Both consume the same total request budget and deadline.
    Synchronous SDK calls cannot be force-cancelled portably, so losing worker
    threads are daemonized and their late results are discarded.
    """

    budget = recovery_budget or _LogicalRequestBudget()
    started_at = budget.started_at
    deadline_at = budget.deadline_at
    results: "Queue[Tuple[str, str, Any]]" = Queue()
    stopped = threading.Event()
    state_lock = threading.Lock()
    in_flight: set[str] = set()
    hedge_started = 0
    error_retries_started = 0
    role_counter = 0
    last_error: Optional[BaseException] = None
    retry_due_at: Optional[float] = None

    def launch(kind: str) -> bool:
        nonlocal hedge_started, error_retries_started, role_counter
        with state_lock:
            if len(in_flight) >= OPENAI_MAX_INFLIGHT_REQUESTS:
                return False
            if not budget.claim():
                return False
            role_counter += 1
            role = "primary" if role_counter == 1 else f"{kind}_{role_counter - 1}"
            if kind == "hedge":
                hedge_started += 1
            elif kind == "retry":
                error_retries_started += 1
            in_flight.add(role)

        def worker() -> None:
            _bind_recovery_budget(budget)
            try:
                response = call()
                if validator is not None and not validator(response):
                    raise _InvalidLLMResponseError(
                        f"{request_name} returned an invalid response"
                    )
                if not stopped.is_set():
                    results.put((role, "success", response))
            except BaseException as exc:
                if not stopped.is_set():
                    results.put((role, "error", exc))
            finally:
                _bind_recovery_budget(None)

        threading.Thread(
            target=contextvars.copy_context().run,
            args=(worker,),
            name=f"llm-nonstream-{role}",
            daemon=True,
        ).start()
        return True

    if not launch("primary"):
        raise RuntimeError("LLM request budget prevented the primary request")

    next_hedge_at = (
        started_at + OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC
        if OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC > 0
        and OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES > 0
        else None
    )

    try:
        while True:
            now = time.monotonic()
            if now >= deadline_at:
                raise TimeoutError(
                    f"{request_name} exceeded total deadline "
                    f"{OPENAI_TOTAL_DEADLINE_SEC:.1f}s"
                )

            if (
                next_hedge_at is not None
                and now >= next_hedge_at
                and hedge_started < OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES
            ):
                if launch("hedge"):
                    logger.warning(
                        "%s 完整响应持续等待，已发起并行 API 重试 %s/%s",
                        request_name,
                        hedge_started,
                        OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES,
                    )
                next_hedge_at = started_at + OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC * (
                    hedge_started + 1
                )
                if hedge_started >= OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES:
                    next_hedge_at = None

            if retry_due_at is not None and now >= retry_due_at:
                if error_retries_started < max(0, OPENAI_MAX_RETRIES - 1):
                    if launch("retry"):
                        retry_due_at = None
                    else:
                        with state_lock:
                            if budget.exhausted:
                                retry_due_at = None
                else:
                    retry_due_at = None

            with state_lock:
                active_count = len(in_flight)
                budget_exhausted = budget.exhausted
            if active_count == 0 and retry_due_at is None:
                if last_error is not None:
                    raise last_error
                if budget_exhausted:
                    raise RuntimeError(f"{request_name} exhausted its request budget")

            wake_at = deadline_at
            if next_hedge_at is not None:
                wake_at = min(wake_at, next_hedge_at)
            if retry_due_at is not None:
                wake_at = min(wake_at, retry_due_at)
            wait_for = max(0.001, min(0.05, wake_at - time.monotonic()))
            try:
                role, outcome, payload = results.get(timeout=wait_for)
            except Empty:
                continue
            with state_lock:
                in_flight.discard(role)
            if outcome == "success":
                stopped.set()
                return payload

            error = payload
            last_error = error
            retriable = (
                bool(retriable_error(error))
                if retriable_error is not None
                else (
                    isinstance(error, _InvalidLLMResponseError)
                    or _is_retriable_openai_error(error)
                )
            )
            if retriable and error_retries_started < max(0, OPENAI_MAX_RETRIES - 1):
                delay = OPENAI_RETRY_BASE_SEC * (2**error_retries_started)
                due = time.monotonic() + delay
                retry_due_at = due if retry_due_at is None else min(retry_due_at, due)
                logger.warning(
                    "%s 可重试错误，计划在 %.1fs 后重试: %s",
                    request_name,
                    delay,
                    _redact_runtime_log_text(error),
                )
            elif not in_flight:
                raise error
    finally:
        stopped.set()


def chat_completion(
    client: OpenAI,
    model: str,
    messages: List[Any],
    *,
    tools: Optional[List[Dict[str, Any]]] = None,
    temperature: float,
    max_tokens: int,
    extra_body: Optional[Dict[str, Any]] = None,
    parallel_tool_calls: bool = True,
    reasoning_effort: Optional[str] = None,
    omit_temperature: bool = False,
    response_validator: Optional[Callable[[Any], bool]] = None,
    recovery_budget: Optional[_LogicalRequestBudget] = None,
    request_timeout: Optional[float] = None,
    request_context: Optional[Any] = None,
) -> ChatCompletion:
    """Return one buffered completion using first-token streaming underneath."""
    budget = recovery_budget or _LogicalRequestBudget()
    t0 = time.monotonic()
    validation_attempt = 0
    while True:
        r = _buffered_chat_completion_via_stream(
            client,
            model,
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
            parallel_tool_calls=parallel_tool_calls,
            reasoning_effort=reasoning_effort,
            omit_temperature=omit_temperature,
            recovery_budget=budget,
            request_timeout=request_timeout,
            request_context=request_context,
        )
        if response_validator is None or response_validator(r):
            break
        validation_attempt += 1
        if validation_attempt >= OPENAI_MAX_RETRIES or budget.exhausted:
            raise _InvalidLLMResponseError(
                f"chat.completions[{_masked_model_label(model)}] returned an invalid response"
            )
        logger.warning(
            "chat.completions[%s] 返回无效结果，使用统一预算重试 %s/%s",
            _masked_model_label(model),
            validation_attempt,
            OPENAI_MAX_RETRIES - 1,
        )
    dt = time.monotonic() - t0
    u = getattr(r, "usage", None)
    if u:
        ud = extract_usage_dict(u)
        pt = ud.get("prompt_tokens", 0)
        ct = ud.get("completion_tokens", 0)
        prompt_cache_hit_tokens = ud.get("prompt_cache_hit_tokens", 0)
        prompt_cache_miss_tokens = ud.get("prompt_cache_miss_tokens", 0)
        cache_total = prompt_cache_hit_tokens + prompt_cache_miss_tokens
        hit_pct = prompt_cache_hit_tokens / cache_total * 100 if cache_total > 0 else None
        extra = f" hit_rate={hit_pct:.1f}%" if hit_pct is not None else ""
        logger.info(
            "chat.completions 成功 model=%s 耗时=%.2fs prompt_tokens=%s "
            "completion_tokens=%s prompt_cache_hit_tokens=%s "
            "prompt_cache_miss_tokens=%s%s",
            _masked_model_label(model),
            dt,
            pt,
            ct,
            prompt_cache_hit_tokens,
            prompt_cache_miss_tokens,
            extra,
        )
    else:
        logger.info(
            "chat.completions 成功 model=%s 耗时=%.2fs",
            _masked_model_label(model),
            dt,
        )
    return r


def _accumulate_tool_call_delta(
    tool_acc: Dict[int, Dict[str, str]],
    delta_tool_calls: Any,
) -> None:
    """合并流式 chunk 中的 tool_calls 片段（按 index）。"""
    if not delta_tool_calls:
        return
    for tc in delta_tool_calls:
        idx = getattr(tc, "index", None)
        if idx is None:
            idx = 0
        if idx not in tool_acc:
            tool_acc[idx] = {"id": "", "name": "", "arguments": ""}
        tid = getattr(tc, "id", None)
        if tid:
            tool_acc[idx]["id"] = str(tid)
        fn = getattr(tc, "function", None)
        if fn:
            name = getattr(fn, "name", None)
            if name:
                tool_acc[idx]["name"] = merge_streamed_tool_name(
                    tool_acc[idx].get("name"),
                    name,
                )
            args = getattr(fn, "arguments", None)
            if args:
                tool_acc[idx]["arguments"] += (json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args))


def _longest_subsequence_prefix(text: str, unit: str) -> int:
    """Length of the longest prefix of ``text`` that is a subsequence of ``unit``."""
    cursor = 0
    limit = len(unit)
    for offset, char in enumerate(text):
        while cursor < limit and unit[cursor] != char:
            cursor += 1
        if cursor >= limit:
            return offset
        cursor += 1
    return len(text)


def _recover_repeated_stream_arguments(raw_args: str) -> Optional[Dict[str, Any]]:
    """Recover arguments when the stream delivered the same JSON payload twice or more.

    Relays between the provider and this client occasionally re-send a whole
    ``function.arguments`` payload, and a fragment can be dropped at a frame
    boundary, so the concatenated buffer looks like
    ``<damaged copy><copy><copy>...``. That is invalid JSON, yet the intended
    arguments are fully present; reporting a transport failure makes the model
    retry a call that will be duplicated again.

    The repair only fires on that exact signature: one JSON object that repeats
    at least twice and whose leftover text is still (nearly) a copy of it. Any
    other malformed payload is left alone so genuine model mistakes stay visible.
    """
    if not isinstance(raw_args, str) or len(raw_args) < 24:
        return None
    decoder = json.JSONDecoder()
    best: Optional[Tuple[int, int, Dict[str, Any]]] = None
    attempts = 0
    for pos, char in enumerate(raw_args):
        if char != "{":
            continue
        if attempts >= 512:
            break
        attempts += 1
        try:
            obj, end = decoder.raw_decode(raw_args, pos)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict) or not obj:
            continue
        length = end - pos
        if best is None or length > best[1]:
            best = (pos, length, obj)
            if length * 2 >= len(raw_args):
                # A candidate that covers half the buffer is the repeated unit;
                # nothing longer can repeat twice, so stop scanning early.
                break
    if best is None:
        return None
    body = raw_args[best[0]:best[0] + best[1]]
    min_fragment = max(8, len(body) // 2)
    copies = 0
    cursor = 0
    total = len(raw_args)
    while cursor < total:
        if raw_args.startswith(body, cursor):
            cursor += len(body)
            copies += 1
            continue
        take = _longest_subsequence_prefix(raw_args[cursor:cursor + len(body)], body)
        if take < min_fragment:
            return None
        cursor += take
    if copies < 2:
        return None
    return best[2]


def _tool_call_delta_payloads(delta_tool_calls: Any) -> List[Dict[str, str]]:
    if not delta_tool_calls:
        return []
    out: List[Dict[str, str]] = []
    for tc in delta_tool_calls:
        idx = getattr(tc, "index", None)
        if idx is None:
            idx = 0
        payload: Dict[str, str] = {"index": int(idx)}
        tid = getattr(tc, "id", None)
        if tid:
            payload["id"] = str(tid)
        fn = getattr(tc, "function", None)
        if fn:
            name = getattr(fn, "name", None)
            if name:
                payload["name_delta"] = str(name)
            args = getattr(fn, "arguments", None)
            if args:
                payload["arguments_delta"] = (json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args))
        if len(payload) > 1:
            out.append(payload)
    return out


def _tool_acc_to_parsed_list(tool_acc: Dict[int, Dict[str, str]]) -> Optional[List[Dict[str, Any]]]:
    if not tool_acc:
        return None
    tool_calls: List[Dict[str, Any]] = []
    for i in sorted(tool_acc.keys()):
        row = tool_acc[i]
        name = (row.get("name") or "").strip()
        tid = row.get("id") or ""
        raw_args = row.get("arguments") or ""
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                recovered = _recover_repeated_stream_arguments(raw_args)
                if recovered is not None:
                    # Duplicate re-delivery is a transport artefact, not a model
                    # mistake: the payload is intact once de-duplicated, so run
                    # the call instead of bouncing a retryable error back.
                    logger.warning(
                        "流式工具参数被重复投递，已去重还原: tool=%s len=%s args=%s",
                        name or f"index{i}",
                        len(raw_args),
                        log_safety.digest(raw_args),
                    )
                    tool_calls.append({"name": name, "args": recovered, "id": tid, "index": i})
                    continue
                # Unreadable streamed arguments are a transport-layer fault,
                # not a model request to validate. Keep the raw text so the
                # tool layer can answer with an identifiable transport error
                # instead of pretending the model sent an empty argument
                # object (that misdirects the model into blind retries).
                logger.warning(
                    "流式工具参数 JSON 损坏（transport 层丢参或截断）: tool=%s error=%s args=%s",
                    name or f"index{i}",
                    exc,
                    log_safety.digest(raw_args),
                )
                tool_calls.append(
                    {"name": name, "args": {"_stream_corrupted_arguments": raw_args}, "id": tid, "index": i}
                )
                continue
        else:
            args = raw_args if isinstance(raw_args, dict) else {}
        # Preserve even an entirely empty tool-call delta.  The agent loop
        # must reject the malformed turn instead of mistaking its text for a
        # final answer.
        tool_calls.append({"name": name, "args": args, "id": tid, "index": i})
    return tool_calls or None


def _stream_chunk_has_first_token(chunk: Any) -> bool:
    """Whether a chunk contains the first useful model delta."""
    if isinstance(chunk, TransportEvent):
        return chunk.is_first_token
    choices = getattr(chunk, "choices", None) or []
    for choice in choices:
        delta = getattr(choice, "delta", None)
        if not delta:
            continue
        reasoning, _ = _extract_reasoning_text_and_field(delta)
        if reasoning:
            return True
        if getattr(delta, "content", None):
            return True
        if _tool_call_delta_payloads(getattr(delta, "tool_calls", None)):
            return True
    return False


def run_chat_completion_stream_worker(
    sync_q: "Queue[Optional[Tuple[str, Any]]]",
    client: OpenAI,
    model: str,
    messages: List[Any],
    *,
    tools: Optional[List[Dict[str, Any]]] = None,
    temperature: float,
    max_tokens: int,
    extra_body: Optional[Dict[str, Any]] = None,
    parallel_tool_calls: bool = True,
    reasoning_effort: Optional[str] = None,
    omit_temperature: bool = False,
    should_abort: Optional[Callable[[], bool]] = None,
    transport_observer: Optional[Any] = None,
    emit_deltas: bool = True,
    recovery_budget: Optional[_LogicalRequestBudget] = None,
    request_timeout: Optional[float] = None,
    request_context: Optional[Any] = None,
    on_stream_activity: Optional[Callable[[], None]] = None,
) -> None:
    """
    在后台线程中跑 chat.completions(stream=True)。
    经 sync_q 投递：("reasoning", str)、("content", str)、("turn", AssistantTurn)；
    失败时 ("err", Exception)；最后一定放入 None。
    """
    api_t0 = time.perf_counter()

    def put_stream_timing(step: str, **extra: Any) -> None:
        try:
            payload: Dict[str, Any] = {
                "step": step,
                "ms_since_api_start": int(max(0.0, (time.perf_counter() - api_t0) * 1000.0)),
                "model": model,
            }
            payload.update(extra)
            sync_q.put(("stream_timing", payload))
        except Exception:
            pass

    try:
        from agent_request_timing import (
            current_request_trace, mark_send_path, new_send_path, send_path_scope,
        )

        local_trace = current_request_trace()
        mark_send_path("request_conversion_started")
        if local_trace is not None:
            local_trace.mark("request_conversion_started")
        api_messages = _messages_to_params_for_client(client, messages)
        if local_trace is not None:
            local_trace.mark("request_conversion_completed")
        mark_send_path("request_conversion_completed")
        kwargs: Dict[str, Any] = dict(
            model=model,
            messages=api_messages,
            max_tokens=max_tokens,
            parallel_tool_calls=parallel_tool_calls,
            stream=True,
        )
        if request_timeout is not None:
            kwargs["timeout"] = float(request_timeout)
        if request_context is not None and bool(
            getattr(client, "_myagent_transport_enabled", False)
        ):
            kwargs["request_context"] = request_context
        if not omit_temperature:
            kwargs["temperature"] = temperature
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if extra_body and not _is_glm_model(model):
            kwargs["extra_body"] = extra_body
        if reasoning_effort and not _is_glm_model(model):
            kwargs["reasoning_effort"] = reasoning_effort
        # include_usage 使末包返回 usage；部分兼容端会忽略或报错
        stream = None
        stream_iter = None
        prefetched_stream_chunks: List[Any] = []

        def abort_requested() -> bool:
            if should_abort is None:
                return False
            try:
                return bool(should_abort())
            except Exception:
                return False

        def close_stream_quietly(target: Any = _MISSING) -> None:
            target_stream = stream if target is _MISSING else target
            close_fn = getattr(target_stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        media_fallback_done = False
        if transport_observer is not None:
            try:
                transport_observer.start_transport_trace()
            except Exception:
                pass
        put_stream_timing("request_serialized", messages=len(api_messages), tools=len(tools or []))
        put_stream_timing(
            "request_start",
            messages=len(api_messages),
            tools=len(tools or []),
            max_tokens=max_tokens,
        )
        attempt = 0
        hedges_used = 0
        # The executor facade owns provider/model fallback inside each logical
        # request, but the outer first-token hedge still protects the *whole*
        # logical request against a stall (no first token, no error) that
        # candidate fallback can never observe because nothing raised.  Both
        # mechanisms share the same logical budget (_LogicalRequestBudget), so
        # hedging the entire candidate loop cannot multiply physical requests
        # beyond OPENAI_TOTAL_REQUEST_BUDGET / OPENAI_MAX_INFLIGHT_REQUESTS.
        # Set OPENAI_HEDGE_MAX_ATTEMPTS=0 to disable hedge for a logical owner.
        first_token_hedge_limit = (
            0
            if OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES <= 0
            else OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES
        )
        request_budget = recovery_budget or _LogicalRequestBudget()
        logical_deadline_at = request_budget.deadline_at
        while attempt < OPENAI_MAX_RETRIES:
            if abort_requested():
                put_stream_timing("aborted_before_create", attempt=attempt + 1)
                return
            active_streams: Dict[str, Any] = {}
            active_streams_lock = threading.Lock()
            in_flight_roles: set[str] = set()
            race_cancelled = threading.Event()
            race_results: "Queue[Tuple[str, str, Any]]" = Queue()

            def open_until_first_token(
                request_role: str,
                results: "Queue[Tuple[str, str, Any]]" = race_results,
                cancelled: threading.Event = race_cancelled,
                active: Dict[str, Any] = active_streams,
                active_lock: threading.Lock = active_streams_lock,
                request_kwargs: Dict[str, Any] = kwargs.copy(),
                attempt_number: int = attempt + 1,
            ) -> None:
                _bind_recovery_budget(request_budget)
                local_stream = None
                local_iter = None
                chunks: List[Any] = []
                try:
                    mark_send_path("stream_route_started")
                    stream_completion = getattr(client, "stream_completion", None)
                    transport_enabled = bool(getattr(client, "_myagent_transport_enabled", False))
                    raw_ok = _supports_raw_http_stream(client)
                    mode = _stream_transport_mode()
                    observer = transport_observer
                    inner = getattr(client, "_client", None)
                    facade_available = callable(stream_completion) and transport_enabled
                    direct_available = mode == "httpx" and raw_ok
                    prefer_direct = _prefer_direct_stream()
                    # With a facade, the direct preference is applied *inside* it
                    # (its candidate loop swaps only the stream source), so this
                    # level must not short-circuit the facade -- doing so would
                    # drop candidate fallback, circuits and modality routing.
                    use_direct = direct_available and not facade_available
                    mark_send_path("stream_route_completed")
                    # Which streamed transport actually served this request. Only
                    # the direct path populates the transport metrics, so a
                    # breakdown full of zeros is explained by this line.
                    logger.info(
                        "stream_transport_select model=%s mode=%s "
                        "has_stream_completion=%s transport_enabled=%s raw_ok=%s "
                        "prefer_direct=%s chosen=%s "
                        "observer_is_client_http=%s inner=%s",
                        _masked_model_label(model),
                        mode, callable(stream_completion), transport_enabled, raw_ok,
                        prefer_direct,
                        "http-direct" if use_direct else ("facade" if facade_available else "sdk"),
                        (observer is inner) if observer is not None else "no-observer",
                        type(inner).__name__ if inner is not None else "none",
                    )
                    if use_direct:
                        local_stream = _open_raw_http_stream(
                            _direct_stream_target(client) or client,
                            request_kwargs,
                            include_usage=True,
                            request_context=request_context,
                            should_abort=should_abort,
                        )
                    elif facade_available:
                        request_kwargs.pop("stream", None)
                        local_stream = stream_completion(**request_kwargs)
                    else:
                        try:
                            local_stream = client.chat.completions.create(
                                **request_kwargs, stream_options={"include_usage": True}
                            )
                        except Exception as stream_options_exc:
                            if _is_media_input_error(stream_options_exc) or not _is_stream_options_error(
                                stream_options_exc
                            ):
                                raise
                            logger.debug(
                                "流式 create 无 stream_options 或端点不支持: %s",
                                _redact_runtime_log_text(stream_options_exc),
                            )
                            if not _claim_additional_recovery_request():
                                raise RuntimeError(
                                    "LLM request budget exhausted before stream-options fallback"
                                )
                            local_stream = client.chat.completions.create(**request_kwargs)
                    with active_lock:
                        active[request_role] = local_stream
                    mark_send_path("stream_object_created")
                    put_stream_timing(
                        "stream_created",
                        attempt=attempt_number,
                        request_role=request_role,
                    )
                    if cancelled.is_set() or abort_requested():
                        close_stream_quietly(local_stream)
                        results.put((request_role, "aborted", None))
                        return
                    try:
                        local_iter = iter(local_stream)
                    except TypeError:
                        # Compatibility endpoints and lightweight test clients
                        # may ignore stream=True and return a complete response.
                        results.put((request_role, "complete", local_stream))
                        return
                    mark_send_path("stream_iteration_entered")
                    for chunk in local_iter:
                        chunks.append(chunk)
                        if _stream_chunk_has_first_token(chunk):
                            results.put(
                                (
                                    request_role,
                                    "token",
                                    (local_stream, local_iter, chunks),
                                )
                            )
                            return
                        if cancelled.is_set() or abort_requested():
                            close_stream_quietly(local_stream)
                            results.put((request_role, "aborted", None))
                            return
                    results.put(
                        (
                            request_role,
                            "exhausted",
                            (local_stream, local_iter, chunks),
                        )
                    )
                except Exception as exc:
                    close_stream_quietly(local_stream)
                    results.put((request_role, "error", exc))

            def start_first_token_request(request_role: str) -> bool:
                with active_streams_lock:
                    if len(in_flight_roles) >= OPENAI_MAX_INFLIGHT_REQUESTS:
                        return False
                    if not request_budget.claim():
                        return False
                    in_flight_roles.add(request_role)
                path = new_send_path(request_role)
                if path is not None:
                    path.mark("thread_scheduled")

                def run_first_token_request():
                    with send_path_scope(request_role, path=path):
                        open_until_first_token(request_role)

                threading.Thread(
                    target=contextvars.copy_context().run,
                    args=(run_first_token_request,),
                    name=f"llm-first-token-{request_role}",
                    daemon=True,
                ).start()
                return True

            try:
                put_stream_timing("create_attempt_start", attempt=attempt + 1)
                if not start_first_token_request("primary"):
                    raise RuntimeError("LLM request budget exhausted before retry")
                race_started_at = time.monotonic()
                attempt_hedges_started = 0
                outcomes: Dict[str, Tuple[str, Any]] = {}
                winner: Optional[Tuple[str, str, Any]] = None
                while winner is None:
                    if time.monotonic() >= logical_deadline_at:
                        raise TimeoutError(
                            "streaming chat.completions exceeded total deadline "
                            f"{OPENAI_TOTAL_DEADLINE_SEC:.1f}s"
                        )
                    if abort_requested():
                        race_cancelled.set()
                        with active_streams_lock:
                            streams_to_close = list(active_streams.values())
                        for pending_stream in streams_to_close:
                            close_stream_quietly(pending_stream)
                        put_stream_timing("aborted_waiting_first_token", attempt=attempt + 1)
                        return
                    elapsed = time.monotonic() - race_started_at
                    try:
                        result = race_results.get_nowait()
                    except Empty:
                        if (
                            hedges_used < first_token_hedge_limit
                            and OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC > 0
                            and elapsed
                            >= OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC
                            * (attempt_hedges_started + 1)
                        ):
                            next_hedge_index = hedges_used + 1
                            hedge_role = f"hedge_{next_hedge_index}"
                            if start_first_token_request(hedge_role):
                                attempt_hedges_started += 1
                                hedges_used += 1
                                put_stream_timing(
                                    "first_token_hedge_started",
                                    attempt=attempt + 1,
                                    timeout_ms=int(OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC * 1000),
                                    hedge_index=hedges_used,
                                    hedge_max=first_token_hedge_limit,
                                    request_role=hedge_role,
                                )
                                logger.warning(
                                    "模型 %s 首 token 持续等待，已发起并行 API 重试 %s/%s",
                                    _masked_model_label(model),
                                    hedges_used,
                                    first_token_hedge_limit,
                                )
                        wait_timeout = 0.05
                        if (
                            hedges_used < first_token_hedge_limit
                            and OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC > 0
                        ):
                            next_hedge_at = (
                                OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC
                                * (attempt_hedges_started + 1)
                            )
                            wait_timeout = min(
                                wait_timeout,
                                max(0.001, next_hedge_at - elapsed),
                            )
                        try:
                            result = race_results.get(timeout=wait_timeout)
                        except Empty:
                            continue
                    role, outcome, payload = result
                    with active_streams_lock:
                        in_flight_roles.discard(role)
                    outcomes[role] = (outcome, payload)
                    if outcome in {"token", "complete"}:
                        winner = result
                        break
                    if attempt_hedges_started == 0:
                        if outcome == "error":
                            raise payload
                        if outcome == "exhausted":
                            winner = result
                            break
                        continue
                    if len(outcomes) < 1 + attempt_hedges_started:
                        continue
                    exhausted = next(
                        (
                            (known_role, known_outcome, known_payload)
                            for known_role, (known_outcome, known_payload) in outcomes.items()
                            if known_outcome == "exhausted"
                        ),
                        None,
                    )
                    if exhausted is not None:
                        winner = exhausted
                        break
                    error = next(
                        (
                            known_payload
                            for known_outcome, known_payload in outcomes.values()
                            if known_outcome == "error"
                        ),
                        RuntimeError("并行流式请求均未返回首 token"),
                    )
                    raise error

                assert winner is not None
                winner_role, winner_outcome, winner_payload = winner
                if winner_outcome not in {"token", "exhausted", "complete"}:
                    raise RuntimeError("流式请求未产生可用结果")
                complete_response = winner_payload if winner_outcome == "complete" else None
                if winner_outcome != "complete":
                    stream, stream_iter, prefetched_stream_chunks = winner_payload
                race_cancelled.set()
                with active_streams_lock:
                    losing_streams = [
                        candidate_stream
                        for role, candidate_stream in active_streams.items()
                        if role != winner_role
                    ]
                for losing_stream in losing_streams:
                    close_stream_quietly(losing_stream)
                if attempt_hedges_started:
                    put_stream_timing(
                        "first_token_hedge_winner",
                        attempt=attempt + 1,
                        winner=winner_role,
                        hedges_started=attempt_hedges_started,
                    )
                break
            except Exception as e:
                race_cancelled.set()
                with active_streams_lock:
                    streams_to_close = list(active_streams.values())
                for pending_stream in streams_to_close:
                    close_stream_quietly(pending_stream)
                close_stream_quietly()
                if _is_media_input_error(e) and not media_fallback_done:
                    media_fallback_done = True
                    requested_modalities = _api_messages_required_modalities(
                        list(kwargs.get("messages") or [])
                    )
                    _mark_client_modalities_failed(
                        client,
                        _media_error_modalities(e, requested_modalities),
                        e,
                    )
                    logger.warning(
                        "流式: 模型 %s 不支持多媒体输入，去掉图片/音频/视频后重试: %s",
                        _masked_model_label(model),
                        _redact_runtime_log_text(e),
                    )
                    fallback_messages = _messages_to_text_only_params(messages)
                    if str(
                        getattr(client, "_myagent_system_prompt_mode", "preserve") or ""
                    ).lower() == "merge":
                        fallback_messages = _merge_system_prompt_for_single_system_model(
                            fallback_messages
                        )
                    kwargs["messages"] = fallback_messages
                    sync_q.put(("status", "[提示] 当前模型不支持多媒体输入，已保留文件路径并切换为纯文本模式"))
                    put_stream_timing("media_fallback_retry", attempt=attempt + 1)
                    continue
                if not _is_retriable_openai_error(e) or attempt >= OPENAI_MAX_RETRIES - 1:
                    put_stream_timing("create_failed", attempt=attempt + 1, error=type(e).__name__)
                    raise
                delay = OPENAI_RETRY_BASE_SEC * (2**attempt)
                logger.warning(
                    "流式 chat.completions 重试 %s/%s 等待 %.1fs: %s",
                    attempt + 1,
                    OPENAI_MAX_RETRIES,
                    delay,
                    _redact_runtime_log_text(e),
                )
                put_stream_timing("retry_sleep", attempt=attempt + 1, delay_ms=int(delay * 1000), error=type(e).__name__)
                time.sleep(delay)
                attempt += 1
        if complete_response is not None:
            sync_q.put(("complete_response", complete_response))
            return
        if stream is None:
            raise RuntimeError("stream 创建失败")
        reasoning_parts: List[str] = []
        reasoning_field: Optional[str] = None
        content_parts: List[str] = []
        tool_acc: Dict[int, Dict[str, str]] = {}
        content_boundary_filter = _NativeBoundaryStreamFilter()
        reasoning_boundary_filter = _NativeBoundaryStreamFilter()
        content_dsml_filter = _DsmlStreamFilter(enabled=bool(tools))
        reasoning_dsml_filter = _DsmlStreamFilter(enabled=bool(tools))
        last_usage: Optional[Dict[str, int]] = None
        provider_data: Optional[Dict[str, Any]] = None
        actual_model = ""
        finish_meta: Dict[str, Any] = {"finish_reason": None, "stop_reason": None}
        first_chunk_seen = False
        first_delta_seen = False
        first_reasoning_seen = False
        first_content_seen = False
        first_tool_delta_seen = False
        transport_breakdown_emitted = False
        first_delta_at_ms: Optional[int] = None
        last_delta_at_ms: Optional[int] = None
        _max_delta_gap_ms = 0
        _slow_delta_gaps = 0
        usage_chunk_at_ms: Optional[int] = None
        response_payload_bytes_estimated = 0
        chunk_count = 0

        def api_elapsed_ms() -> int:
            return int(max(0.0, (time.perf_counter() - api_t0) * 1000.0))

        def emit_transport_breakdown_once() -> None:
            nonlocal transport_breakdown_emitted
            if transport_breakdown_emitted or transport_observer is None:
                return
            transport_breakdown_emitted = True
            try:
                snapshot = transport_observer.snapshot_transport_trace()
                events = list(snapshot.get("events") or [])
                metrics = dict(snapshot.get("metrics") or {})
                starts: Dict[str, int] = {}
                phases: Dict[str, int] = {}
                for row in events:
                    event_name = str(row.get("event") or "")
                    at_ms = int(row.get("at_ms") or 0)
                    if event_name.endswith(".started"):
                        starts[event_name[:-8]] = at_ms
                    elif event_name.endswith(".complete"):
                        base = event_name[:-9]
                        if base in starts:
                            key = re.sub(r"[^a-zA-Z0-9]+", "_", base).strip("_") + "_ms"
                            phases[key] = max(0, at_ms - starts[base])
                put_stream_timing(
                    "transport_breakdown",
                    trace_elapsed_ms=int(snapshot.get("elapsed_ms") or 0),
                    request_bytes=int(metrics.get("request_bytes") or 0),
                    response_content_length=int(metrics.get("response_content_length") or 0),
                    # Request-phase metrics, in the order they happen:
                    #   connect_done_ms / tls_done_ms  connection setup (0 when pooled)
                    #   body_handed_off_ms             request write finished; DOES
                    #                                  scale with body size, so
                    #                                  this is the real upload end
                    #   server_wait_ms                 write end -> response headers
                    #   send_delegate_ms               total write + server + headers
                    body_handed_off_ms=int(metrics.get("body_handed_off_ms") or 0),
                    server_wait_ms=int(metrics.get("server_wait_ms") or 0),
                    send_delegate_ms=int(metrics.get("send_delegate_ms") or 0),
                    response_headers_ms=int(metrics.get("response_headers_ms") or 0),
                    connect_done_ms=int(metrics.get("connect_done_ms") or 0),
                    tls_done_ms=int(metrics.get("tls_done_ms") or 0),
                    **phases,
                )
            except Exception:
                pass
        def iter_stream_chunks():
            yield from prefetched_stream_chunks
            if stream_iter is not None:
                yield from stream_iter

        for chunk in iter_stream_chunks():
            if abort_requested():
                close_stream_quietly()
                put_stream_timing("aborted_during_stream")
                return
            if on_stream_activity is not None:
                on_stream_activity()
            chunk_count += 1
            if isinstance(chunk, TransportEvent):
                if chunk.kind == "reasoning_reset":
                    # A background candidate failed before producing an answer.
                    # Its live preview stays in the UI, but not in the next turn.
                    reasoning_parts.clear()
                    reasoning_field = None
                    actual_model = ""
                    reasoning_boundary_filter = _NativeBoundaryStreamFilter()
                    reasoning_dsml_filter = _DsmlStreamFilter(enabled=bool(tools))
                    if emit_deltas:
                        sync_q.put(("reasoning_end", None))
                    continue
                if chunk.kind == "provider_state":
                    if isinstance(chunk.provider_data, dict):
                        provider_data = dict(chunk.provider_data)
                    continue
                delta = SimpleNamespace(content=None, tool_calls=None)
                choices: List[Any] = []
                if chunk.kind == "reasoning_delta":
                    setattr(delta, "reasoning_content", chunk.text)
                    choices = [SimpleNamespace(delta=delta, finish_reason=None, stop_reason=None)]
                elif chunk.kind == "content_delta":
                    delta.content = chunk.text
                    choices = [SimpleNamespace(delta=delta, finish_reason=None, stop_reason=None)]
                elif chunk.kind == "tool_call_delta":
                    delta.tool_calls = [
                        SimpleNamespace(
                            index=chunk.index,
                            id=chunk.tool_call_id or None,
                            function=SimpleNamespace(
                                name=chunk.tool_name or None,
                                arguments=chunk.arguments_delta or None,
                            ),
                        )
                    ]
                    choices = [SimpleNamespace(delta=delta, finish_reason=None, stop_reason=None)]
                elif chunk.kind == "finish":
                    choices = [
                        SimpleNamespace(
                            delta=None,
                            finish_reason=chunk.finish_reason,
                            stop_reason=chunk.stop_reason,
                        )
                    ]
                chunk = SimpleNamespace(
                    model=chunk.model or None,
                    usage=chunk.usage if chunk.kind == "usage" else None,
                    choices=choices,
                )
            # This is intentionally an estimate: serializing the complete SDK
            # object for every token chunk is far more expensive than the
            # dashboard metric is worth.  Account for lightweight SSE/JSON
            # framing here and add the actual delta payload bytes below.
            response_payload_bytes_estimated += 48
            if not first_chunk_seen:
                first_chunk_seen = True
                put_stream_timing("first_chunk", chunk_count=chunk_count)
            chunk_model = str(getattr(chunk, "model", None) or "").strip()
            if chunk_model:
                actual_model = chunk_model
                response_payload_bytes_estimated += len(chunk_model.encode("utf-8"))
            uo = getattr(chunk, "usage", None)
            if uo is not None:
                last_usage = extract_usage_dict(uo)
                response_payload_bytes_estimated += 16 + sum(
                    len(str(key)) + len(str(value))
                    for key, value in (last_usage or {}).items()
                )
                usage_chunk_at_ms = api_elapsed_ms()
                put_stream_timing("usage_chunk", chunk_count=chunk_count)
            if not chunk.choices:
                continue
            choice0 = chunk.choices[0]
            fr = getattr(choice0, "finish_reason", None)
            sr = getattr(choice0, "stop_reason", None)
            if fr is not None:
                finish_meta["finish_reason"] = fr
            if sr is not None:
                finish_meta["stop_reason"] = sr
            delta = choice0.delta
            if not delta:
                continue
            rc, rc_field = _extract_reasoning_text_and_field(delta, keep_ws=True)
            if rc:
                piece = rc if isinstance(rc, str) else str(rc)
                last_delta_at_ms = api_elapsed_ms()
                reasoning_parts.append(piece)
                response_payload_bytes_estimated += len(piece.encode("utf-8"))
                visible_piece = reasoning_dsml_filter.feed(
                    reasoning_boundary_filter.feed(piece)
                )
                if reasoning_field is None and rc_field:
                    reasoning_field = rc_field
                # 纯空白分片照常入队（用于重组换行），但不计作「首个 token」
                visible_for_flags = visible_piece.strip()
                if visible_for_flags and not first_delta_seen:
                    first_delta_seen = True
                    first_delta_at_ms = last_delta_at_ms
                    put_stream_timing("first_delta", delta_type="reasoning", chars=len(visible_piece), chunk_count=chunk_count)
                    emit_transport_breakdown_once()
                if visible_for_flags and not first_reasoning_seen:
                    first_reasoning_seen = True
                    put_stream_timing("first_reasoning_delta", chars=len(visible_piece), chunk_count=chunk_count)
                if visible_piece and emit_deltas:
                    sync_q.put(("reasoning", visible_piece))
            ct = getattr(delta, "content", None)
            if ct:
                piece = ct if isinstance(ct, str) else str(ct)
                last_delta_at_ms = api_elapsed_ms()
                content_parts.append(piece)
                response_payload_bytes_estimated += len(piece.encode("utf-8"))
                visible_piece = content_dsml_filter.feed(
                    content_boundary_filter.feed(piece)
                )
                if visible_piece and not first_delta_seen:
                    first_delta_seen = True
                    first_delta_at_ms = last_delta_at_ms
                    put_stream_timing("first_delta", delta_type="content", chars=len(visible_piece), chunk_count=chunk_count)
                    emit_transport_breakdown_once()
                if visible_piece and not first_content_seen:
                    first_content_seen = True
                    put_stream_timing("first_content_delta", chars=len(visible_piece), chunk_count=chunk_count)
                if visible_piece and emit_deltas:
                    sync_q.put(("content", visible_piece))
            delta_tool_calls = getattr(delta, "tool_calls", None)
            tool_delta_payloads = _tool_call_delta_payloads(delta_tool_calls)
            for payload in tool_delta_payloads:
                last_delta_at_ms = api_elapsed_ms()
                response_payload_bytes_estimated += 24 + sum(
                    len(str(value).encode("utf-8"))
                    for value in payload.values()
                    if value is not None
                )
                if not first_delta_seen:
                    first_delta_seen = True
                    first_delta_at_ms = last_delta_at_ms
                    put_stream_timing("first_delta", delta_type="tool_call", chunk_count=chunk_count)
                    emit_transport_breakdown_once()
                if not first_tool_delta_seen:
                    first_tool_delta_seen = True
                    put_stream_timing("first_tool_call_delta", chunk_count=chunk_count)
                if emit_deltas:
                    sync_q.put(("tool_call_delta", payload))
            _accumulate_tool_call_delta(tool_acc, delta_tool_calls)
            # Inter-delta gap tracking: a stall between chunks is invisible in the
            # totals (the first-token and total timings both look plausible while
            # output trickles out one phrase per 20 s). Reported per request so a
            # stalled stream names itself instead of looking like a slow model.
            _gap_now = api_elapsed_ms()
            if last_delta_at_ms is not None:
                _gap = _gap_now - last_delta_at_ms
                if _gap > _max_delta_gap_ms:
                    _max_delta_gap_ms = _gap
                if _gap >= 1000:
                    _slow_delta_gaps += 1
            last_delta_at_ms = _gap_now
        put_stream_timing("stream_exhausted", chunk_count=chunk_count)
        # Gap summary. ``max_delta_gap_ms`` is the single most useful number for
        # "the output arrives in bursts": at ~5 ms/token a healthy stream never
        # goes more than a few hundred ms between deltas.
        put_stream_timing(
            "stream_gap_probe",
            max_delta_gap_ms=int(_max_delta_gap_ms),
            gaps_ge_1s=int(_slow_delta_gaps),
            chunk_count=chunk_count,
        )
        if _max_delta_gap_ms >= 10_000:
            logger.warning(
                "stream stalled between deltas: max_gap_ms=%s gaps_ge_1s=%s chunks=%s",
                int(_max_delta_gap_ms), _slow_delta_gaps, chunk_count,
            )
        if transport_observer is not None:
            try:
                final_transport = transport_observer.snapshot_transport_trace()
                transport_metrics = dict(final_transport.get("metrics") or {})
                put_stream_timing(
                    "transport_final",
                    trace_elapsed_ms=int(final_transport.get("elapsed_ms") or 0),
                    request_bytes=int(transport_metrics.get("request_bytes") or 0),
                    response_content_length=int(transport_metrics.get("response_content_length") or 0),
                    body_handed_off_ms=int(transport_metrics.get("body_handed_off_ms") or 0),
                    server_wait_ms=int(transport_metrics.get("server_wait_ms") or 0),
                    send_delegate_ms=int(transport_metrics.get("send_delegate_ms") or 0),
                    response_headers_ms=int(transport_metrics.get("response_headers_ms") or 0),
                    connect_done_ms=int(transport_metrics.get("connect_done_ms") or 0),
                    tls_done_ms=int(transport_metrics.get("tls_done_ms") or 0),
                    response_payload_bytes_estimated=int(response_payload_bytes_estimated),
                )
            except Exception:
                pass
        if abort_requested():
            close_stream_quietly()
            put_stream_timing("aborted_after_stream")
            return
        reasoning_tail = reasoning_dsml_filter.feed(reasoning_boundary_filter.finish())
        reasoning_tail += reasoning_dsml_filter.finish()
        if reasoning_tail and emit_deltas:
            sync_q.put(("reasoning", reasoning_tail))
        content_tail = content_dsml_filter.feed(content_boundary_filter.finish())
        content_tail += content_dsml_filter.finish()
        if content_tail and emit_deltas:
            sync_q.put(("content", content_tail))
        tool_calls_list = _tool_acc_to_parsed_list(tool_acc)
        content_final, reasoning_final, tool_calls_list, recovered_dsml_calls = _repair_dsml_turn(
            _strip_native_boundary_tokens("".join(content_parts)),
            _strip_native_boundary_tokens("".join(reasoning_parts)).strip() or None,
            tools,
            tool_calls_list,
        )
        if recovered_dsml_calls:
            start_index = len(tool_acc)
            for offset, call in enumerate(recovered_dsml_calls):
                if emit_deltas:
                    sync_q.put(
                        (
                            "tool_call_delta",
                            {
                                "index": start_index + offset,
                                "id": str(call.get("id") or ""),
                                "name_delta": str(call.get("name") or ""),
                                "arguments_delta": json.dumps(
                                    call.get("args") or {},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                ),
                            },
                        )
                    )
            finish_meta["finish_reason"] = "tool_calls"
            logger.warning(
                "已从模型原始 DSML 文本安全恢复 %s 个工具调用 model=%s",
                len(recovered_dsml_calls),
                _masked_model_label(actual_model or model),
            )
        turn = AssistantTurn(
            content=content_final or "",
            tool_calls=tool_calls_list,
            reasoning_content=reasoning_final,
            reasoning_field=reasoning_field,
            provider_data=provider_data,
        )
        if last_usage:
            usage_payload: Dict[str, Any] = dict(last_usage)
            usage_end_ms = int(usage_chunk_at_ms if usage_chunk_at_ms is not None else api_elapsed_ms())
            first_ms = int(first_delta_at_ms or 0)
            last_ms = int(last_delta_at_ms if last_delta_at_ms is not None else first_ms)
            usage_payload["_timing"] = {
                "first_token_wait_ms": max(0, first_ms),
                "token_generation_ms": max(0, last_ms - first_ms),
                "usage_return_ms": max(0, usage_end_ms - last_ms),
                "measured_total_ms": max(0, usage_end_ms),
            }
            if actual_model:
                usage_payload["model"] = actual_model
            sync_q.put(("usage", usage_payload))
            logger.info(
                "chat.completions stream usage model=%s prompt_tokens=%s completion_tokens=%s "
                "prompt_cache_hit_tokens=%s prompt_cache_miss_tokens=%s",
                _masked_model_label(actual_model or model),
                last_usage.get("prompt_tokens", 0),
                last_usage.get("completion_tokens", 0),
                last_usage.get("prompt_cache_hit_tokens", 0),
                last_usage.get("prompt_cache_miss_tokens", 0),
            )
        if actual_model:
            finish_meta["model"] = actual_model
        sync_q.put(("finish", finish_meta))
        sync_q.put(("turn", turn))
        put_stream_timing(
            "turn_ready",
            chunk_count=chunk_count,
            reasoning_chars=len(reasoning_final or ""),
            content_chars=len(content_final or ""),
            tool_calls=len(tool_calls_list or []),
        )
    except Exception as e:
        put_stream_timing("stream_error", error=type(e).__name__)
        logger.warning("chat.completions 流式调用异常: %s", _redact_runtime_log_text(e))
        sync_q.put(("err", e))
    finally:
        if transport_observer is not None:
            try:
                transport_observer.finish_transport_trace()
            except Exception:
                pass
        sync_q.put(None)


def _buffered_chat_completion_via_stream(
    client: OpenAI,
    model: str,
    messages: List[Any],
    *,
    tools: Optional[List[Dict[str, Any]]],
    temperature: float,
    max_tokens: int,
    extra_body: Optional[Dict[str, Any]],
    parallel_tool_calls: bool,
    reasoning_effort: Optional[str],
    omit_temperature: bool,
    recovery_budget: _LogicalRequestBudget,
    request_timeout: Optional[float],
    request_context: Optional[Any],
) -> ChatCompletion:
    """Use a streaming transport but expose one buffered completion upstream.

    The transport-level race is decided by the first useful reasoning/content/
    tool-call delta. Only the winning stream is then consumed to completion.
    """
    sync_q: "Queue[Optional[Tuple[str, Any]]]" = Queue()
    run_chat_completion_stream_worker(
        sync_q,
        client,
        model,
        messages,
        tools=tools,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_body=extra_body,
        parallel_tool_calls=parallel_tool_calls,
        reasoning_effort=reasoning_effort,
        omit_temperature=omit_temperature,
        emit_deltas=False,
        recovery_budget=recovery_budget,
        request_timeout=request_timeout,
        request_context=request_context,
    )

    turn: Optional[AssistantTurn] = None
    finish_meta: Dict[str, Any] = {}
    usage: Optional[Dict[str, Any]] = None
    error: Optional[BaseException] = None
    complete_response: Optional[Any] = None
    while not sync_q.empty():
        item = sync_q.get()
        if item is None:
            continue
        kind, payload = item
        if kind == "turn":
            turn = payload
        elif kind == "finish" and isinstance(payload, dict):
            finish_meta = dict(payload)
        elif kind == "usage" and isinstance(payload, dict):
            usage = dict(payload)
        elif kind == "complete_response":
            complete_response = payload
        elif kind == "err" and isinstance(payload, BaseException):
            error = payload
    if error is not None:
        raise error
    if complete_response is not None:
        return complete_response
    if turn is None:
        raise _InvalidLLMResponseError("stream ended without an assistant response")

    message: Dict[str, Any] = {
        "role": "assistant",
        "content": turn.content or "",
    }
    if turn.reasoning_content:
        message[turn.reasoning_field or "reasoning_content"] = turn.reasoning_content
    if turn.tool_calls:
        message["tool_calls"] = [
            {
                "id": str(call.get("id") or ""),
                "type": "function",
                "function": {
                    "name": str(call.get("name") or ""),
                    "arguments": json.dumps(
                        call.get("args") or {},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                },
            }
            for call in turn.tool_calls
        ]

    finish_reason = str(finish_meta.get("finish_reason") or "").strip()
    if finish_reason not in {"stop", "length", "tool_calls", "content_filter", "function_call"}:
        finish_reason = "tool_calls" if turn.tool_calls else "stop"
    choice: Dict[str, Any] = {
        "index": 0,
        "finish_reason": finish_reason,
        "message": message,
    }
    stop_reason = finish_meta.get("stop_reason")
    if stop_reason is not None:
        choice["stop_reason"] = stop_reason

    usage_payload: Optional[Dict[str, Any]] = None
    if usage is not None:
        usage_payload = {
            key: value
            for key, value in usage.items()
            if key not in {"_timing", "model"}
        }
    return ChatCompletion(
        id="buffered-stream",
        choices=[choice],
        created=int(time.time()),
        model=str(finish_meta.get("model") or model),
        object="chat.completion",
        usage=usage_payload,
    )

