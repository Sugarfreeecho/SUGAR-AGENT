from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from config_paths import config_path

from llm import (
    LLMProvider,
    canonical_llm_type,
    normalize_provider,
    normalize_responses_state_mode,
    resolve_profile_provider,
)


logger = logging.getLogger(__name__)


DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW = 128_000
DEFAULT_UNKNOWN_CONTEXT_WINDOW = 119_808
DEFAULT_UNKNOWN_OUTPUT_TOKENS = 8_192
# 华为域名（models.ascend.huawei.com 等）没有上报窗口时按 200K 处理：
# 窗口 200K、压缩阈值 180K、输出上限 20K、思考强度 high。
HUAWEI_DEFAULT_MODEL_CONTEXT_WINDOW = 200_000
HUAWEI_DEFAULT_CONTEXT_WINDOW = 180_000
HUAWEI_DEFAULT_MAX_OUTPUT_TOKENS = 20_000
HUAWEI_DEFAULT_REASONING_EFFORT = "high"
MODEL_LIMITS_TABLE_PATH = Path(__file__).resolve().parent / "data" / "models_table.md"
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONTEXT_PROBE_TOKEN_COUNT = 3_000_000
CONTEXT_PROBE_TIMEOUT = 8.0
LEGACY_ENV_IMPORT_MARKER = "imported_from_legacy_env"
MULTIMODAL_MODES = frozenset({"auto", "enabled", "disabled"})
SYSTEM_PROMPT_MODES = frozenset({"auto", "merge", "preserve"})
KNOWN_INPUT_MODALITIES = ("text", "image", "audio", "video", "file")
MEDIA_INPUT_MODALITIES = frozenset({"image", "audio", "video", "file"})
LOW_COST_MAX_INPUT_USD_PER_M = 1.0
LOW_COST_MAX_OUTPUT_USD_PER_M = 5.0
HIGH_INTELLIGENCE_MIN_SCORE = 35.0
CODING_MIN_SCORE = 20.0
AGENTIC_MIN_SCORE = 15.0
LONG_CONTEXT_MIN_TOKENS = 200_000

CONTEXT_LIMIT_FIELDS = (
    "context_window",
    "context_length",
    "max_context_length",
    "max_model_len",
    "max_sequence_length",
    "input_token_limit",
)
OUTPUT_LIMIT_FIELDS = (
    "max_output_tokens",
    "output_token_limit",
    "max_completion_tokens",
)
# Some gateways (OpenCode Zen / Go) nest declared limits under a ``limit``
# object instead of exposing flat OpenAI-style fields:
#   {"id": "minimax-m4", "limit": {"context": 1000000, "output": 262144}}
# Without reading these blocks every such model silently degrades to the
# bundled table snapshot or the 128K default.
NESTED_LIMIT_BLOCKS = ("limit", "limits")
NESTED_CONTEXT_FIELDS = (
    "context",
    "context_window",
    "context_length",
    "max_context_length",
    "max_model_len",
    "input",
)
NESTED_OUTPUT_FIELDS = (
    "output",
    "max_output_tokens",
    "output_token_limit",
    "max_completion_tokens",
)
_TOKEN_COUNT_PATTERN = r"([0-9][0-9,._ ]*(?:\.[0-9]+)?\s*[kKmM]?)"
CONTEXT_LIMIT_ERROR_PATTERNS = (
    re.compile(r"maximum context length is\s*" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
    re.compile(r"max(?:imum)?(?: model)? context(?: length| window)?(?: is|:)?\s*" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
    re.compile(r"context(?: length| window)? limit(?: is|:)?\s*" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
    re.compile(r"context (?:window|length) exceeds? (?:the )?limit of\s*" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
    re.compile(r"maximum (?:input|prompt) (?:length|tokens?) (?:is|of)\s*" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
    re.compile(r"input (?:length|tokens?)[^0-9]{0,40}exceeds?[^0-9]{0,20}" + _TOKEN_COUNT_PATTERN + r"\s*tokens?", re.I),
)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        n = int(value)
        return n if n > 0 else default
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return bool(default)


def responses_store_disabled(profile: Optional[dict]) -> bool:
    """Read the privacy flag, migrating legacy stateless profiles in place."""
    item = profile if isinstance(profile, dict) else {}
    if "responses_store_disabled" in item:
        return _safe_bool(item.get("responses_store_disabled"))
    try:
        return normalize_responses_state_mode(
            item.get("responses_state_mode")
        ).value == "stateless"
    except ValueError:
        return False


def _parse_token_count(value: Any) -> int:
    text = str(value or "").strip().lower().replace(",", "").replace("_", "").replace(" ", "")
    if not text:
        return 0
    multiplier = 1
    if text.endswith("k"):
        multiplier = 1_000
        text = text[:-1]
    elif text.endswith("m"):
        multiplier = 1_000_000
        text = text[:-1]
    try:
        return int(float(text) * multiplier)
    except (TypeError, ValueError):
        return 0


def _clean_reasoning_effort(value: Any) -> str:
    # UI provides low/medium/high/xhigh/max; keep custom provider values possible.
    return str(value or "").strip().lower()


def _clean_thinking_mode(value: Any) -> str:
    # UI provides enabled/disabled, but keep custom provider values possible.
    return str(value or "enabled").strip().lower()


def _clean_extra_body_json(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError("extra_body_json must be valid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("extra_body_json must be a JSON object")
    return text if data else ""


def _clean_thinking_format(value: Any) -> str:
    # deepseek / reasoning / think_blocks / none；未配置留空交给运行时按模型名推断。
    return str(value or "").strip().lower()


def normalize_system_prompt_mode(value: Any, default: str = "auto", *, strict: bool = False) -> str:
    mode = str(value or "").strip().lower() or default
    if mode in SYSTEM_PROMPT_MODES:
        return mode
    if strict:
        raise ValueError('system_prompt_mode must be one of: auto, merge, preserve')
    return default if default in SYSTEM_PROMPT_MODES else "auto"


def profile_system_prompt_mode(profile: object) -> str:
    """Resolve the request-time system prompt policy for one model profile."""
    if not isinstance(profile, dict):
        return "preserve"
    if resolve_profile_provider(profile) is not LLMProvider.OPENAI_COMPATIBLE:
        return "preserve"
    configured = normalize_system_prompt_mode(profile.get("system_prompt_mode"))
    if configured != "auto":
        return configured
    model = str(profile.get("model") or "").strip().lower()
    return "merge" if "qwen" in model else "preserve"


def recommended_model_windows(model_context_window: Any) -> dict[str, int]:
    max_context = _safe_int(model_context_window, 0)
    if max_context <= 0:
        return {
            "model_context_window": DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW,
            "max_output_tokens": DEFAULT_UNKNOWN_OUTPUT_TOKENS,
            "context_window": DEFAULT_UNKNOWN_CONTEXT_WINDOW,
        }
    if max_context < 130_000:
        output = DEFAULT_UNKNOWN_OUTPUT_TOKENS
    else:
        output = min(
            max_context // 10,
            30_000 if max_context < 300_000 else 50_000,
        )
    output = max(1, min(output, max(1, max_context - 1)))
    theoretical = max(1, max_context - output)
    cap = 128_000 if max_context < 300_000 else 512_000
    return {
        "model_context_window": max_context,
        "max_output_tokens": output,
        "context_window": min(theoretical, cap),
    }


def huawei_default_windows() -> dict[str, int]:
    """华为域名的默认窗口（不走上游 128K/512K 的通用封顶逻辑）。"""
    return {
        "model_context_window": HUAWEI_DEFAULT_MODEL_CONTEXT_WINDOW,
        "max_output_tokens": HUAWEI_DEFAULT_MAX_OUTPUT_TOKENS,
        "context_window": HUAWEI_DEFAULT_CONTEXT_WINDOW,
    }


def _safe_score(value: Any) -> Optional[float]:
    try:
        score = float(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return score if score >= 0 else None


def _safe_price(value: Any) -> Optional[float]:
    text = str(value or "").strip().replace("$", "").replace(",", "")
    try:
        price = float(text)
    except (TypeError, ValueError):
        return None
    return price if price >= 0 else None


def _normalized_model_match_key(value: Any) -> str:
    return re.sub(r"[/\-_\s]+", "", str(value or "").strip().lower())


def _model_candidate_sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
    scores = [
        score
        for score in (
            record.get("intel_score"),
            record.get("coding_score"),
            record.get("agentic_score"),
        )
        if isinstance(score, (int, float))
    ]
    created = str(record.get("created") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", created):
        created = ""
    return (
        created,
        sum(scores),
        len(scores),
        float(record.get("intel_score") or -1),
        float(record.get("coding_score") or -1),
        float(record.get("agentic_score") or -1),
        _safe_int(record.get("context_window"), 0),
        str(record.get("model_id") or ""),
    )


def _select_latest_model_record(records: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    return max(records, key=_model_candidate_sort_key) if records else None


def _query_names_table_variant(model_id: Any, record: dict[str, Any]) -> bool:
    """Colon-qualified SKUs (e.g. ``...:batch``) only win when the query names the qualifier."""
    suffix = str(record.get("suffix") or "")
    if ":" not in suffix:
        return True
    qualifier = _normalized_model_match_key(suffix.rsplit(":", 1)[-1])
    if not qualifier:
        return True
    return qualifier in _normalized_model_match_key(model_id)


def _prefer_query_named_variants(
    model_id: Any, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    preferred = [
        record for record in records if _query_names_table_variant(model_id, record)
    ]
    return preferred or records


@lru_cache(maxsize=8)
def _read_model_table(
    path_text: str,
    modified_ns: int,
    file_size: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[dict[str, Any], ...]], tuple[dict[str, Any], ...]]:
    del modified_ns, file_size  # cache-key inputs; content is read only on file changes
    exact: dict[str, dict[str, Any]] = {}
    suffix_candidates: dict[str, list[dict[str, Any]]] = {}
    records: list[dict[str, Any]] = []
    try:
        lines = Path(path_text).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return exact, {}, ()
    for line in lines:
        if not line.lstrip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[1].lower() == "model id":
            continue
        model_id = cells[1].strip()
        context_window = _parse_token_count(cells[3])
        if not model_id or context_window <= 0:
            continue
        normalized_id = model_id.lower()
        suffix = normalized_id.rsplit("/", 1)[-1]
        record: dict[str, Any] = {
            "provider": cells[0],
            "model_id": model_id,
            "name": cells[2],
            "context_window": context_window,
            "modality": cells[4] if len(cells) > 4 else "",
            "input_modalities": tuple(
                part.strip().lower()
                for part in (cells[5] if len(cells) > 5 else "").split(",")
                if part.strip()
            ),
            "output_modalities": tuple(
                part.strip().lower()
                for part in (cells[6] if len(cells) > 6 else "").split(",")
                if part.strip()
            ),
            "input_price_per_m": _safe_price(cells[7] if len(cells) > 7 else None),
            "output_price_per_m": _safe_price(cells[8] if len(cells) > 8 else None),
            "intel_score": _safe_score(cells[9] if len(cells) > 9 else None),
            "coding_score": _safe_score(cells[10] if len(cells) > 10 else None),
            "agentic_score": _safe_score(cells[11] if len(cells) > 11 else None),
            "reasoning": cells[12].strip() if len(cells) > 12 else "",
            "created": cells[13].strip() if len(cells) > 13 else "",
            "normalized_id": normalized_id,
            "suffix": suffix,
            "match_key": _normalized_model_match_key(normalized_id),
            "suffix_match_key": _normalized_model_match_key(suffix),
        }
        exact[normalized_id] = record
        suffix_candidates.setdefault(suffix, []).append(record)
        records.append(record)
    suffixes = {
        suffix: tuple(candidates)
        for suffix, candidates in suffix_candidates.items()
    }
    return exact, suffixes, tuple(records)


def _model_table_record_for_model(model_id: str) -> Optional[dict[str, Any]]:
    path = Path(MODEL_LIMITS_TABLE_PATH)
    try:
        stat = path.stat()
    except OSError:
        return None
    exact, suffixes, records = _read_model_table(
        str(path.resolve()),
        int(stat.st_mtime_ns),
        int(stat.st_size),
    )
    normalized_id = str(model_id or "").strip().lower()
    if not normalized_id:
        return None
    matched = exact.get(normalized_id)
    if matched is not None:
        return matched
    suffix = normalized_id.rsplit("/", 1)[-1]
    suffix_matches = list(suffixes.get(suffix, ()))
    if suffix_matches:
        return _select_latest_model_record(suffix_matches)

    match_keys = {
        _normalized_model_match_key(normalized_id),
        _normalized_model_match_key(suffix),
    }
    match_keys.discard("")
    exact_normalized = [
        record
        for record in records
        if record.get("match_key") in match_keys or record.get("suffix_match_key") in match_keys
    ]
    if exact_normalized:
        return _select_latest_model_record(
            _prefer_query_named_variants(normalized_id, exact_normalized)
        )

    fuzzy_matches: list[dict[str, Any]] = []
    for match_key in match_keys:
        if len(match_key) < 6:
            continue
        for record in records:
            candidate = str(record.get("suffix_match_key") or "")
            if len(candidate) < 6:
                continue
            if candidate.startswith(match_key) or match_key.startswith(candidate):
                fuzzy_matches.append(record)
    return _select_latest_model_record(
        _prefer_query_named_variants(normalized_id, fuzzy_matches)
    )


def model_table_metadata_for_model(model_id: str) -> Optional[dict[str, Any]]:
    record = _model_table_record_for_model(model_id)
    if record is None:
        return None
    return {
        key: value
        for key, value in record.items()
        if key not in {"normalized_id", "suffix", "match_key", "suffix_match_key"}
    }


def _model_table_context_for_model(model_id: str) -> int:
    record = _model_table_record_for_model(model_id)
    return _safe_int((record or {}).get("context_window"), 0)


def is_huawei_api_domain(base_url: str) -> bool:
    normalized = _normalize_base_url(base_url)
    if not normalized:
        return False
    parsed = urlsplit(normalized if "://" in normalized else "//" + normalized)
    hostname = str(parsed.hostname or "").strip().lower()
    try:
        from trusted_domains import is_huawei_host

        return is_huawei_host(hostname)
    except Exception:
        return any("huawei" in label for label in hostname.split(".") if label)


def is_opencode_api_domain(base_url: str) -> bool:
    """True for OpenCode Zen / Zen Go, which require ``x-opencode-session``."""
    normalized = _normalize_base_url(base_url)
    if not normalized:
        return False
    parsed = urlsplit(normalized if "://" in normalized else "//" + normalized)
    hostname = str(parsed.hostname or "").strip().lower()
    return hostname == "opencode.ai" or hostname.endswith(".opencode.ai")


def _with_opencode_session_header(base_url: str, headers: Optional[dict]) -> dict[str, str]:
    """Ensure OpenCode requests carry a stable per-probe session id.

    Zen answers ``MissingSessionID`` (HTTP 400) when the header is absent, which
    used to make every context probe fail before it reached the model.
    """
    merged = {str(key): str(value) for key, value in (headers or {}).items() if str(key).strip()}
    if not is_opencode_api_domain(base_url):
        return merged
    if any(key.lower() == "x-opencode-session" for key in merged):
        return merged
    digest = hashlib.sha256(_normalize_base_url(base_url).encode("utf-8")).hexdigest()[:12]
    merged["x-opencode-session"] = "ses-myagent-" + digest
    return merged


def _nested_api_limits(raw: Any) -> tuple[int, int]:
    """Read ``limit.context`` / ``limit.output`` style blocks.

    Returns ``(context_window, max_output_tokens)``; ``0`` means the payload
    did not declare that limit.
    """
    if not isinstance(raw, dict):
        return 0, 0
    for block_name in NESTED_LIMIT_BLOCKS:
        block = raw.get(block_name)
        if not isinstance(block, dict):
            continue
        context_window = next(
            (_safe_int(block.get(key)) for key in NESTED_CONTEXT_FIELDS if _safe_int(block.get(key)) > 0),
            0,
        )
        max_output_tokens = next(
            (_safe_int(block.get(key)) for key in NESTED_OUTPUT_FIELDS if _safe_int(block.get(key)) > 0),
            0,
        )
        if context_window > 0 or max_output_tokens > 0:
            return context_window, max_output_tokens
    return 0, 0


def api_reported_limits(raw: Any) -> tuple[int, int]:
    """Return limits declared by the provider payload (flat fields first)."""
    if not isinstance(raw, dict):
        return 0, 0
    context_window = next(
        (_safe_int(raw.get(key)) for key in CONTEXT_LIMIT_FIELDS if _safe_int(raw.get(key)) > 0),
        0,
    )
    max_output_tokens = next(
        (_safe_int(raw.get(key)) for key in OUTPUT_LIMIT_FIELDS if _safe_int(raw.get(key)) > 0),
        0,
    )
    nested_context, nested_output = _nested_api_limits(raw)
    return context_window or nested_context, max_output_tokens or nested_output


def infer_model_limits(
    model_id: str,
    raw: Optional[dict] = None,
    base_url: str = "",
) -> dict[str, Any]:
    raw = raw or {}
    raw_ctx, raw_out = api_reported_limits(raw)
    ctx = raw_ctx
    ctx_source = "api" if raw_ctx > 0 else ""
    out = raw_out
    out_source = "api" if raw_out > 0 else ""
    if ctx <= 0 and is_huawei_api_domain(base_url):
        ctx = HUAWEI_DEFAULT_MODEL_CONTEXT_WINDOW
        ctx_source = "huawei"
    if ctx <= 0:
        table_context = _model_table_context_for_model(model_id)
        if table_context > 0:
            ctx = table_context
            ctx_source = "table"
    if raw_ctx <= 0 and ctx <= 0:
        ctx = DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW
        ctx_source = "default"
    if raw_out <= 0:
        out = recommended_model_windows(ctx)["max_output_tokens"]
        out_source = "recommended"
    return {
        "context_window": ctx,
        "max_output_tokens": out,
        "context_source": ctx_source or "default",
        "output_source": out_source or "default",
    }


_MODALITY_LABELS = {
    "text": "文本",
    "image": "图片",
    "audio": "音频",
    "video": "视频",
    "file": "文件",
}
_MODALITY_LABELS_EN = {
    "text": "text",
    "image": "image",
    "audio": "audio",
    "video": "video",
    "file": "file",
}


def _modality_from_api_token(token: Any) -> str:
    """Map a MIME type or plain modality name onto the app's modality set."""
    text = str(token or "").strip().lower()
    if not text:
        return ""
    if text in KNOWN_INPUT_MODALITIES:
        return text
    head = text.split("/", 1)[0]
    if head in ("text", "image", "audio", "video"):
        return head
    if head in ("application", "file"):
        return "file"
    return ""


def _api_modalities(raw: Any) -> tuple[list[str], list[str]]:
    """Read ``modalities.input`` / ``modalities.output`` from a gateway payload."""
    if not isinstance(raw, dict):
        return [], []
    block = raw.get("modalities")
    if not isinstance(block, dict):
        return [], []

    def _ordered(values: Any) -> list[str]:
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple, set, frozenset)):
            return []
        selected = {_modality_from_api_token(item) for item in values}
        return [name for name in KNOWN_INPUT_MODALITIES if name in selected]

    return _ordered(block.get("input")), _ordered(block.get("output"))


def _api_capability_flags(raw: Any) -> tuple[bool, bool]:
    """Return ``(supports_tools, supports_reasoning)`` from gateway capabilities."""
    if not isinstance(raw, dict):
        return False, False
    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, dict):
        return False, False

    def _supported(name: str) -> bool:
        block = capabilities.get(name)
        if isinstance(block, dict):
            return block.get("supported") is True
        return block is True

    return _supported("tools"), _supported("reasoning")


def _table_supports_multimodal_input(record: Optional[dict[str, Any]]) -> bool:
    if not record:
        return False
    return any(
        modality != "text"
        for modality in (record.get("input_modalities") or ())
    )


def _table_capability_description(
    record: dict[str, Any],
    tags: list[str],
    context_window: int = 0,
    language: str = "zh-CN",
) -> str:
    english = language == "en"
    task_labels: list[str] = []
    for tag, zh_label, en_label in (
        ("low_cost_concurrency", "低成本/多并发", "low-cost/high-concurrency"),
        ("hard_reasoning", "高难度", "complex tasks"),
        ("research", "调查调研", "research"),
        ("coding", "代码", "coding"),
        ("agent", "Agent", "agent workflows"),
    ):
        if tag in tags:
            task_labels.append(en_label if english else zh_label)
    if "long_context" in tags:
        configured = f"{_safe_int(context_window, 0):,} tokens"
        task_labels.append(
            f"long-context ({configured} configured)"
            if english
            else f"长上下文（实际配置 {configured}）"
        )

    parts: list[str] = []
    if task_labels:
        parts.append(
            ("Best for: " if english else "适合：")
            + ((", ".join(task_labels)) if english else "、".join(task_labels))
        )

    modality_order = {name: index for index, name in enumerate(_MODALITY_LABELS)}
    multimodal_inputs = sorted(
        (
            modality
            for modality in (record.get("input_modalities") or ())
            if modality != "text"
        ),
        key=lambda modality: (modality_order.get(str(modality), 999), str(modality)),
    )
    if multimodal_inputs:
        labels = [
            (_MODALITY_LABELS_EN if english else _MODALITY_LABELS).get(
                str(modality), str(modality)
            )
            for modality in multimodal_inputs
        ]
        parts.append(
            ("Multimodal input: " if english else "多模态输入：")
            + ((", ".join(labels)) if english else "、".join(labels))
        )
    else:
        parts.append(
            "Multimodal input: not supported (text only)"
            if english
            else "多模态输入：不支持（仅文本）"
        )
    return ("; " if english else "；").join(parts)


def infer_model_task_capabilities(
    model_id: str,
    profile_name: str = "",
    context_window: int = 0,
    api_record: Optional[dict] = None,
) -> dict[str, Any]:
    """Build capabilities from the bundled models table without name guessing.

    ``api_record`` (a ``/models`` entry) only fills modalities the table does
    not know about; quality tags and prices stay table-derived so a gateway
    cannot inflate its own scores.
    """
    table_record = (
        _model_table_record_for_model(model_id)
        or _model_table_record_for_model(profile_name)
    )
    api_inputs, api_outputs = _api_modalities(api_record)
    if table_record is None:
        if api_inputs or api_outputs:
            effective_context_window = _safe_int(context_window, 0)
            api_tags: list[str] = []
            if any(item in MEDIA_INPUT_MODALITIES for item in api_inputs):
                api_tags.append("multimodal_candidate")
            if effective_context_window >= LONG_CONTEXT_MIN_TOKENS:
                api_tags.append("long_context")
            api_metadata = {
                "input_modalities": tuple(api_inputs),
                "output_modalities": tuple(api_outputs),
            }
            return {
                "capability_tags": api_tags,
                "capability_description": _table_capability_description(
                    api_metadata, api_tags, effective_context_window
                ),
                "capability_description_en": _table_capability_description(
                    api_metadata, api_tags, effective_context_window, "en"
                ),
                "capability_source": "api",
                "matched_model_id": "",
                "model_scores": {"intel": None, "coding": None, "agentic": None},
                "model_prices": {"input_per_m": None, "output_per_m": None},
                "input_modalities": api_inputs,
                "output_modalities": api_outputs,
            }
        return {
            "capability_tags": [],
            "capability_description": "",
            "capability_description_en": "",
            "capability_source": "unavailable",
        }
    effective_context_window = _safe_int(context_window, 0)
    effective_inputs = api_inputs or list(table_record.get("input_modalities") or ())
    effective_outputs = api_outputs or list(table_record.get("output_modalities") or ())
    effective_record = dict(table_record)
    effective_record["input_modalities"] = tuple(effective_inputs)
    effective_record["output_modalities"] = tuple(effective_outputs)
    tags: list[str] = []
    input_price = table_record.get("input_price_per_m")
    output_price = table_record.get("output_price_per_m")
    if (
        isinstance(input_price, (int, float))
        and isinstance(output_price, (int, float))
        and input_price <= LOW_COST_MAX_INPUT_USD_PER_M
        and output_price <= LOW_COST_MAX_OUTPUT_USD_PER_M
    ):
        tags.append("low_cost_concurrency")
    if _table_supports_multimodal_input(effective_record):
        tags.append("multimodal_candidate")
    if float(table_record.get("intel_score") or 0) >= HIGH_INTELLIGENCE_MIN_SCORE:
        tags.append("hard_reasoning")
        tags.append("research")
    if float(table_record.get("coding_score") or 0) >= CODING_MIN_SCORE:
        tags.append("coding")
    if float(table_record.get("agentic_score") or 0) >= AGENTIC_MIN_SCORE:
        tags.append("agent")

    if effective_context_window >= LONG_CONTEXT_MIN_TOKENS:
        tags.append("long_context")
    return {
        "capability_tags": tags,
        "capability_description": _table_capability_description(
            effective_record, tags, effective_context_window
        ),
        "capability_description_en": _table_capability_description(
            effective_record, tags, effective_context_window, "en"
        ),
        "capability_source": "automatic:models-table",
        "matched_model_id": str(table_record.get("model_id") or ""),
        "model_scores": {
            "intel": table_record.get("intel_score"),
            "coding": table_record.get("coding_score"),
            "agentic": table_record.get("agentic_score"),
        },
        "model_prices": {
            "input_per_m": input_price,
            "output_per_m": output_price,
        },
        "input_modalities": effective_inputs,
        "output_modalities": effective_outputs,
    }


def normalize_multimodal_mode(value: Any, default: str = "auto") -> str:
    mode = str(value or "").strip().lower()
    if mode in MULTIMODAL_MODES:
        return mode
    return default if default in MULTIMODAL_MODES else "auto"


def normalize_input_modalities(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_values = re.split(r"[,\s]+", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_values = list(value)
    else:
        raw_values = []
    selected = {
        str(item or "").strip().lower()
        for item in raw_values
        if str(item or "").strip().lower() in KNOWN_INPUT_MODALITIES
    }
    return [modality for modality in KNOWN_INPUT_MODALITIES if modality in selected]


def normalize_failed_modalities(value: Any) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, dict[str, str]] = {}
    for raw_modality, raw_detail in value.items():
        modality = str(raw_modality or "").strip().lower()
        if modality not in MEDIA_INPUT_MODALITIES:
            continue
        detail = raw_detail if isinstance(raw_detail, dict) else {}
        normalized[modality] = {
            "reason": str(detail.get("reason") or "provider_rejected_media_input"),
            "failed_at": str(detail.get("failed_at") or ""),
        }
    return normalized


def infer_multimodal_input(model_id: str, profile_name: str = "") -> bool:
    inferred = infer_model_task_capabilities(model_id, profile_name)
    return "multimodal_candidate" in set(inferred.get("capability_tags") or ())


def profile_input_modalities(profile: object) -> list[str]:
    if not isinstance(profile, dict):
        return ["text"]
    mode = normalize_multimodal_mode(profile.get("multimodal_mode"))
    if mode == "disabled":
        return ["text"]
    configured = normalize_input_modalities(profile.get("input_modalities"))
    if mode == "enabled":
        modalities = configured or normalize_input_modalities(
            (_model_table_record_for_model(str(profile.get("model") or "")) or {}).get(
                "input_modalities"
            )
        )
        if not any(item in MEDIA_INPUT_MODALITIES for item in modalities):
            modalities = list(KNOWN_INPUT_MODALITIES)
    else:
        record = (
            _model_table_record_for_model(str(profile.get("model") or ""))
            or _model_table_record_for_model(str(profile.get("name") or ""))
        )
        modalities = normalize_input_modalities((record or {}).get("input_modalities"))
        if not modalities:
            modalities = ["text"]
    failed = set(normalize_failed_modalities(profile.get("failed_modalities")))
    effective = [item for item in modalities if item not in failed]
    if "text" not in effective:
        effective.insert(0, "text")
    return [item for item in KNOWN_INPUT_MODALITIES if item in set(effective)]



def profile_multimodal_input(profile: object) -> bool:
    return any(
        modality in MEDIA_INPUT_MODALITIES
        for modality in profile_input_modalities(profile)
    )


def _normalize_base_url(base_url: str) -> str:
    url = str(base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/models"):
        return url[: -len("/models")]
    return url


def models_url_for_base(base_url: str) -> str:
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    return base + "/models"


def chat_completions_url_for_base(base_url: str) -> str:
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    return base + "/chat/completions"


def responses_url_for_base(base_url: str) -> str:
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    return base if base.endswith("/responses") else base + "/responses"


def anthropic_messages_url_for_base(base_url: str) -> str:
    base = _normalize_base_url(base_url)
    if not base:
        return ""
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def extract_context_window_from_error(error_body: Any) -> int:
    if isinstance(error_body, (dict, list)):
        text = json.dumps(error_body, ensure_ascii=False)
    else:
        text = str(error_body or "")
    for pattern in CONTEXT_LIMIT_ERROR_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        tokens = _parse_token_count(match.group(1))
        if tokens > 0:
            return tokens
    return 0


def probe_context_window_from_error(
    client: httpx.Client,
    base_url: str,
    headers: dict[str, str],
    model_id: str,
    timeout: float = CONTEXT_PROBE_TIMEOUT,
    llm_type: str = "openai-compatible",
) -> int:
    """Compatibility wrapper that keeps only the probed token count."""
    return probe_context_window_from_error_detail(
        client, base_url, headers, model_id, timeout=timeout, llm_type=llm_type
    )[0]


def _probe_failure_snippet(value: Any, limit: int = 400) -> str:
    snippet = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(snippet) > limit:
        snippet = snippet[: limit - 1] + "…"
    return snippet


def _probe_status_line(response: httpx.Response) -> str:
    status = "HTTP %s" % response.status_code
    reason = str(getattr(response, "reason_phrase", "") or "").strip()
    return status + (" " + reason if reason else "")


def probe_context_window_from_error_detail(
    client: httpx.Client,
    base_url: str,
    headers: dict[str, str],
    model_id: str,
    timeout: float = CONTEXT_PROBE_TIMEOUT,
    llm_type: str = "openai-compatible",
) -> tuple[int, str]:
    """Probe the real context window and keep the raw failure detail.

    Returns ``(context_window, failure_detail)``.  The detail is empty on
    success; otherwise it carries the transport exception or the raw HTTP
    status and body so callers can surface the real reason to the UI/logs.
    """
    provider = normalize_provider(llm_type)
    if provider is LLMProvider.OPENAI:
        url = responses_url_for_base(base_url)
    elif provider is LLMProvider.ANTHROPIC:
        url = anthropic_messages_url_for_base(base_url)
    else:
        url = chat_completions_url_for_base(base_url)
    if not url or not str(model_id or "").strip():
        return 0, "missing base_url or model"
    probe_text = "x " * CONTEXT_PROBE_TOKEN_COUNT
    if provider is LLMProvider.OPENAI:
        payload = {
            "model": model_id,
            "input": [{"role": "user", "content": probe_text}],
            "max_output_tokens": 1,
            "stream": False,
        }
    else:
        payload = {
            "model": model_id,
            "messages": [{"role": "user", "content": probe_text}],
            "max_tokens": 1,
            "stream": False,
        }
    try:
        resp = client.post(url, headers=headers, json=payload, timeout=timeout)
    except httpx.HTTPError as exc:
        return 0, _probe_failure_snippet(f"{type(exc).__name__}: {exc}")
    status_line = _probe_status_line(resp)
    if resp.status_code != 400:
        detail = _probe_failure_snippet(resp.text)
        return 0, (status_line + ": " + detail) if detail else status_line
    bodies: list[Any] = [resp.text]
    try:
        bodies.append(resp.json())
    except ValueError:
        pass
    for body in bodies:
        context_window = extract_context_window_from_error(body)
        if context_window > 0:
            return context_window, ""
    detail = _probe_failure_snippet(resp.text)
    return 0, (status_line + ": " + detail) if detail else status_line


def model_catalog_limits(
    client: httpx.Client,
    base_url: str,
    headers: dict[str, str],
    model_id: str,
    timeout: float = CONTEXT_PROBE_TIMEOUT,
) -> tuple[int, int]:
    """Read declared limits from the provider's ``/models`` catalog.

    Several gateways (OpenCode Zen/Go among them) publish the authoritative
    window there and never echo it in an error body, so this is the cheapest
    and most reliable probe. Failures return ``(0, 0)`` and let the caller fall
    back to the oversized-request probe.
    """
    url = models_url_for_base(base_url)
    target = str(model_id or "").strip().lower()
    if not url or not target:
        return 0, 0
    try:
        resp = client.get(url, headers=headers, timeout=timeout)
    except httpx.HTTPError:
        return 0, 0
    if resp.status_code != 200:
        return 0, 0
    try:
        data = resp.json()
    except ValueError:
        return 0, 0
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return 0, 0
    exact: Optional[dict] = None
    canonical: Optional[dict] = None
    suffix: Optional[dict] = None
    target_suffix = target.rsplit("/", 1)[-1]
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip().lower()
        item_canonical = str(item.get("canonical_id") or "").strip().lower()
        if item_id == target:
            exact = item
            break
        if item_canonical and item_canonical == target:
            canonical = canonical or item
        if item_id and item_id.rsplit("/", 1)[-1] == target_suffix:
            suffix = suffix or item
    context_window, max_output_tokens = _nested_api_limits(exact or canonical or suffix or {})
    if context_window <= 0 and max_output_tokens <= 0:
        record = exact or canonical or suffix or {}
        context_window = next(
            (_safe_int(record.get(key)) for key in CONTEXT_LIMIT_FIELDS if _safe_int(record.get(key)) > 0),
            0,
        )
        max_output_tokens = next(
            (_safe_int(record.get(key)) for key in OUTPUT_LIMIT_FIELDS if _safe_int(record.get(key)) > 0),
            0,
        )
    return context_window, max_output_tokens


def probe_model_context(
    base_url: str,
    api_key: str,
    model_id: str,
    fallback: Optional[dict] = None,
    timeout: float = 20.0,
    llm_type: Optional[str] = None,
    headers: Optional[dict] = None,
) -> Dict[str, Any]:
    base = _normalize_base_url(base_url)
    if not base:
        raise ValueError("missing base_url")
    mid = str(model_id or "").strip()
    if not mid:
        raise ValueError("missing model")
    fallback = fallback if isinstance(fallback, dict) else {}
    requested_provider = str(
        llm_type or fallback.get("llm_type") or "openai-compatible"
    ).strip().lower()
    provider = resolve_profile_provider({"llm_type": requested_provider})
    limits = infer_model_limits(mid, fallback, base_url=base)
    request_headers = dict(headers or {})
    if not request_headers:
        request_headers = profile_request_headers(fallback) or {}
    request_headers = _with_opencode_session_header(base, request_headers)
    if str(api_key or "").strip():
        if provider is LLMProvider.ANTHROPIC:
            request_headers["x-api-key"] = str(api_key).strip()
            request_headers["anthropic-version"] = "2023-06-01"
        else:
            request_headers["Authorization"] = "Bearer " + str(api_key).strip()
    probed_context = 0
    probe_error = ""
    probe_method = ""
    if request_headers:
        with httpx.Client(timeout=timeout) as client:
            if is_opencode_api_domain(base):
                # Zen/Go publish the real window in /models; the oversized
                # request only ever answers with a constant error code.
                catalog_context, catalog_output = model_catalog_limits(
                    client, base, request_headers, mid
                )
                if catalog_context > 0:
                    probed_context = catalog_context
                    probe_method = "catalog"
                    if catalog_output > 0:
                        limits["max_output_tokens"] = catalog_output
                        limits["output_source"] = "api"
            if probed_context <= 0:
                probed_context, probe_error = probe_context_window_from_error_detail(
                    client,
                    base,
                    request_headers,
                    mid,
                    llm_type=provider.value,
                )
                probe_method = "probe" if probed_context > 0 else ""
    if probed_context > 0:
        limits["context_window"] = probed_context
        limits["context_source"] = probe_method or "probe"
        if int(limits["max_output_tokens"]) >= probed_context:
            limits["max_output_tokens"] = min(DEFAULT_UNKNOWN_OUTPUT_TOKENS, max(1, probed_context - 1))
            limits["output_source"] = "default"
    return {
        "id": mid,
        "context_window": limits["context_window"],
        "model_context_window": limits["context_window"],
        "max_output_tokens": limits["max_output_tokens"],
        "limit_source": limits["context_source"],
        "context_window_source": limits["context_source"],
        "output_limit_source": limits["output_source"],
        "probe_attempted": bool(request_headers),
        "probe_succeeded": probed_context > 0,
        "probe_method": probe_method,
        "probe_error": "" if probed_context > 0 else str(probe_error or ""),
    }


# ── 连通性探测 ────────────────────────────────────────────────────────────
#
# probe_model_context 问的是「这个模型能装多少 token」：故意发一个超大请求，让上游
# 在报错里把窗口吐出来。这里问的是另一个问题——「它此刻能不能答话」：发一次最小
# 流式请求，量首字延迟，再把失败归到几个可行动的类别上。前者决定压缩阈值，后者
# 决定这个档案还值不值得留着，以及该重试、该换 key 还是该换服务商。

CONNECTIVITY_TIMEOUT = 20.0
CONNECTIVITY_PROMPT = "ping"
CONNECTIVITY_MAX_TOKENS = 16
CONNECTIVITY_MAX_FRAMES = 80

CONNECTIVITY_STATES = {
    "available": "可用",
    "throttled": "暂时限流",
    "region": "地区受限",
    "auth": "认证失败",
    "unavailable": "不可用",
    "rejected": "请求被拒",
    "unknown": "未知",
}

_CONNECTIVITY_REGION_RE = re.compile(
    r"(?i)unsupported[ _-]?(?:country|region)|not available in your|"
    r"country.{0,24}(?:not supported|restricted)|地区|地域|国家"
)
_CONNECTIVITY_QUOTA_RE = re.compile(
    r"(?i)rate[ _-]?limit|too many requests|quota|"
    r"insufficient[ _-]?(?:quota|balance|credit|funds)|额度|限流|余额"
)
_CONNECTIVITY_AUTH_RE = re.compile(
    r"(?i)invalid[ _-]?api[ _-]?key|incorrect api key|unauthorized|"
    r"authentication|permission denied|鉴权|密钥|未授权"
)
_CONNECTIVITY_MODEL_RE = re.compile(
    r"(?i)no such model|unknown model|invalid model|"
    r"model.{0,30}(?:not[ _-]?(?:found|exist|supported)|does not exist)|"
    r"模型.{0,10}(?:不存在|不支持)"
)


def _connectivity_body(raw: bytes, limit: int = 8192) -> str:
    return _probe_failure_snippet(raw[:limit].decode("utf-8", errors="replace"), limit=2000)


def _connectivity_error_text(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("message", "msg", "detail", "type", "code"):
            text = str(value.get(key) or "").strip()
            if text:
                return text[:400]
        return json.dumps(value, ensure_ascii=False)[:400]
    return str(value or "").strip()[:400]


def classify_connectivity(status: int, text: str = "") -> str:
    """把一次探测归到 CONNECTIVITY_STATES 的某一类。

    ``status == 0`` 表示请求根本没走完（传输层失败），具体原因交给调用方写进
    detail。判定可以保守，但必须可行动：限流要能等、认证要能换 key、地区受限
    要能换服务商，三者混成一个「失败」就没法处置了。
    """
    if status == 0:
        return "unknown"
    if 200 <= status < 300:
        return "available"
    if status == 401:
        return "auth"
    if status in (402, 429):
        return "throttled"
    if status == 403:
        if _CONNECTIVITY_REGION_RE.search(text):
            return "region"
        if _CONNECTIVITY_AUTH_RE.search(text):
            return "auth"
        return "unavailable"
    if status == 404:
        # 模型不在清单里，和 base_url 写错指向了不存在的路径，是两回事。
        return "unavailable" if _CONNECTIVITY_MODEL_RE.search(text) else "rejected"
    if status == 400:
        if _CONNECTIVITY_QUOTA_RE.search(text):
            return "throttled"
        return "rejected"
    if status == 408 or status >= 500:
        return "unavailable"
    return "unknown"


def classify_connectivity_message(text: str) -> str:
    """只看措辞就下判定。

    有些上游用 200 回一个错误帧（或者干脆忽略 ``stream`` 回一段错误 JSON），
    这时候状态码没有信息量，只能读原话。读不懂一律算不可用——它确实没答话。
    """
    text = str(text or "")
    if _CONNECTIVITY_QUOTA_RE.search(text):
        return "throttled"
    if _CONNECTIVITY_REGION_RE.search(text):
        return "region"
    if _CONNECTIVITY_AUTH_RE.search(text):
        return "auth"
    if _CONNECTIVITY_MODEL_RE.search(text):
        return "unavailable"
    return "unavailable"


def probe_model_connectivity(
    base_url: str,
    api_key: str,
    model_id: str,
    llm_type: str = "openai-compatible",
    headers: Optional[dict] = None,
    extra_body: Optional[dict] = None,
    timeout: float = CONNECTIVITY_TIMEOUT,
) -> Dict[str, Any]:
    """发一次最小流式请求，回答「这个档案现在能不能答话」。

    ``state`` 是给程序看的判定，``label`` 是给人看的短语，``detail`` 保留上游
    原话——判定可能不准，原话不能丢。`ttft_ms` 取第一个数据帧到达的时刻，不是
    响应头到达的时刻：连接通了但排队十分钟，账要算在队列上，不能算成可用。
    """
    base = _normalize_base_url(base_url)
    mid = str(model_id or "").strip()
    if not base:
        raise ValueError("missing base_url")
    if not mid:
        raise ValueError("missing model")

    provider = resolve_profile_provider({"llm_type": str(llm_type or "openai-compatible")})
    if provider is LLMProvider.OPENAI:
        url = responses_url_for_base(base)
    elif provider is LLMProvider.ANTHROPIC:
        url = anthropic_messages_url_for_base(base)
    else:
        url = chat_completions_url_for_base(base)

    request_headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    key = str(api_key or "").strip()
    if key:
        if provider is LLMProvider.ANTHROPIC:
            request_headers["x-api-key"] = key
            request_headers["anthropic-version"] = "2023-06-01"
        else:
            request_headers["Authorization"] = "Bearer " + key
    if isinstance(headers, dict):
        for name, value in headers.items():
            name = str(name or "").strip()
            if name:
                request_headers[name] = str(value)

    payload: Dict[str, Any] = dict(extra_body) if isinstance(extra_body, dict) else {}
    if provider is LLMProvider.OPENAI:
        payload.pop("max_tokens", None)
        payload.update(
            {
                "model": mid,
                "input": [{"role": "user", "content": CONNECTIVITY_PROMPT}],
                "max_output_tokens": CONNECTIVITY_MAX_TOKENS,
                "stream": True,
            }
        )
    else:
        payload.update(
            {
                "model": mid,
                "messages": [{"role": "user", "content": CONNECTIVITY_PROMPT}],
                "max_tokens": CONNECTIVITY_MAX_TOKENS,
                "stream": True,
            }
        )

    result: Dict[str, Any] = {
        "state": "unknown",
        "label": CONNECTIVITY_STATES["unknown"],
        "model": mid,
        "endpoint": url,
        "ttft_ms": 0,
        "latency_ms": 0,
        "http_status": 0,
        "streamed": False,
        "frames": 0,
        "served_model": "",
        "detail": "",
        "retry_after": "",
        "at": int(time.time() * 1000),
    }

    started = time.monotonic()
    first_frame_at = 0.0
    frames = 0

    def finish(state: str, detail: str = "") -> Dict[str, Any]:
        result["state"] = state
        result["label"] = CONNECTIVITY_STATES.get(state, CONNECTIVITY_STATES["unknown"])
        result["detail"] = detail
        result["frames"] = frames
        result["latency_ms"] = max(1, int((time.monotonic() - started) * 1000))
        if first_frame_at:
            # 本机回环比 1ms 还快；0 会让人以为没测到首字。
            result["ttft_ms"] = max(1, int((first_frame_at - started) * 1000))
        return result

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            with client.stream("POST", url, headers=request_headers, json=payload) as resp:
                result["http_status"] = resp.status_code
                retry_after = str(resp.headers.get("retry-after") or "").strip()
                if retry_after:
                    result["retry_after"] = retry_after

                if resp.status_code >= 400:
                    text = _connectivity_body(resp.read())
                    detail = _probe_status_line(resp)
                    if text:
                        detail += ": " + text
                    return finish(classify_connectivity(resp.status_code, text), detail)

                content_type = str(resp.headers.get("content-type") or "").lower()
                result["streamed"] = "event-stream" in content_type
                if not result["streamed"]:
                    # 上游忽略了 stream=true，直接给了完整响应：照样算答话了。
                    text = _connectivity_body(resp.read())
                    if '"error"' in text or "'error'" in text:
                        return finish(classify_connectivity_message(text), text[:400])
                    return finish("available", "")

                inband_error = ""
                for line in resp.iter_lines():
                    stripped = str(line or "").strip()
                    if not stripped:
                        continue
                    if not stripped.startswith("data:"):
                        if stripped.startswith("event:") and "error" in stripped.lower():
                            inband_error = inband_error or "上游发出了 error 事件"
                        continue
                    data = stripped[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    if frames == 0:
                        # 网关类服务会替你换模型：请求 A、实际由 B 回答。记下 B，
                        # 否则「模型不存在」也会显示成可用，测了等于没测。
                        try:
                            first_frame = json.loads(data)
                        except ValueError:
                            first_frame = None
                        if isinstance(first_frame, dict):
                            served = str(first_frame.get("model") or "").strip()
                            if served:
                                result["served_model"] = served
                    if not first_frame_at:
                        first_frame_at = time.monotonic()
                    frames += 1
                    if "error" in data.lower():
                        try:
                            frame = json.loads(data)
                        except ValueError:
                            frame = None
                        if isinstance(frame, dict):
                            candidate = frame.get("error")
                            if candidate is None and str(frame.get("type") or "").lower() == "error":
                                candidate = frame
                            if candidate is not None and not inband_error:
                                inband_error = _connectivity_error_text(candidate)
                    if frames >= CONNECTIVITY_MAX_FRAMES:
                        break

                if inband_error:
                    # 200 + 流里夹着拒绝帧：连接是通的，模型不可用，别记成可用。
                    return finish(classify_connectivity_message(inband_error), inband_error)
                if frames == 0:
                    return finish(
                        "unknown",
                        _probe_status_line(resp) + ": 200 但流里没有收到任何数据帧",
                    )
                served = str(result.get("served_model") or "")
                if served and served != mid:
                    return finish(
                        "available", "上游实际由 %s 回答（请求的是 %s）" % (served, mid)
                    )
                return finish("available", "")
    except httpx.TimeoutException as exc:
        return finish("unknown", "超时：%gs 内没有拿到完整响应（%s）" % (timeout, type(exc).__name__))
    except httpx.HTTPError as exc:
        return finish("unknown", "%s: %s" % (type(exc).__name__, str(exc)[:400]))


def profile_store_path(project_root: Path) -> Path:
    return config_path(project_root, "model_profiles.json")


def legacy_profile_store_path(project_root: Path) -> Path:
    """更早的位置：`app/model_profiles.json`。"""
    return Path(project_root).resolve() / "app" / "model_profiles.json"


def root_legacy_profile_store_path(project_root: Path) -> Path:
    """2026-10 之前的位置：项目根目录 `model_profiles.json`。"""
    return Path(project_root).resolve() / "model_profiles.json"


_profile_store_migration_lock = threading.Lock()


def _migrate_legacy_profile_store(project_root: Path) -> None:
    """把历史位置的 model_profiles.json 一次性移入 `.config/`（幂等）。"""
    target = profile_store_path(project_root)
    if target.is_file():
        return
    for legacy in (
        root_legacy_profile_store_path(project_root),
        legacy_profile_store_path(project_root),
    ):
        if not legacy.is_file():
            continue
        with _profile_store_migration_lock:
            if target.is_file() or not legacy.is_file():
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(legacy), str(target))
                logger.info("Migrated %s -> %s", legacy, target)
            except OSError:
                logger.warning("Could not migrate %s to %s", legacy, target, exc_info=True)
        return


def _validate_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        raise ValueError("headers must be a JSON object")
    clean: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
            raise ValueError("headers contains an invalid HTTP header name")
        if not isinstance(value, str) or "\r" in value or "\n" in value:
            raise ValueError("header values must be strings without line breaks")
        clean[key] = value
    return clean


def infer_provider_name(base_url: str, llm_type: str = "") -> str:
    """Derive a readable default provider label from its endpoint URL."""
    base = _normalize_base_url(base_url)
    if not base:
        return "默认服务商"
    if is_huawei_api_domain(base):
        return "华为 Ascend"
    parsed = urlsplit(base if "://" in base else "//" + base)
    host = str(parsed.hostname or "").strip().lower()
    path = str(parsed.path or "")
    if host in {"127.0.0.1", "localhost", "::1"}:
        if re.fullmatch(r"/accounts/[a-f0-9]{24}/v1/?", path):
            return "ChatGPT 订阅"
        port = f":{parsed.port}" if parsed.port else ""
        return f"本地服务 ({host}{port})"
    known_hosts = (
        ("openai.com", "OpenAI"),
        ("anthropic.com", "Anthropic"),
        ("deepseek.com", "DeepSeek"),
        ("openrouter.ai", "OpenRouter"),
        ("generativelanguage.googleapis.com", "Google Gemini"),
        ("dashscope.aliyuncs.com", "阿里云百炼"),
        ("volces.com", "火山方舟"),
        ("volcengine.com", "火山方舟"),
        ("moonshot.cn", "Moonshot"),
        ("moonshot.ai", "Moonshot"),
        ("bigmodel.cn", "智谱 AI"),
        ("siliconflow.cn", "SiliconFlow"),
        ("x.ai", "xAI"),
        ("groq.com", "Groq"),
        ("mistral.ai", "Mistral"),
    )
    for domain, label in known_hosts:
        if host == domain or host.endswith("." + domain):
            return label
    return host or base


def _safe_canonical_llm_type(raw_llm_type: Any) -> str:
    try:
        return canonical_llm_type(resolve_profile_provider({"llm_type": raw_llm_type}))
    except Exception:
        return str(raw_llm_type or "openai-compatible").strip().lower() or "openai-compatible"


def _implicit_provider_key(profile: dict) -> tuple[str, str]:
    base_url = _normalize_base_url(str(profile.get("base_url") or ""))
    api_key = str(profile.get("api_key") or "").strip()
    return base_url, api_key


def _implicit_provider_id(profile: dict) -> str:
    base_url, api_key = _implicit_provider_key(profile)
    digest = hashlib.sha256(f"{base_url}\0{api_key}".encode("utf-8")).hexdigest()[:12]
    return f"implicit-{digest}"


def _parse_extra_body_dict(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def merge_extra_body_json(provider_raw: Any, profile_raw: Any) -> str:
    """Merge provider-level extra_body_json with optional legacy model-level overrides."""
    prov_text = str(provider_raw or "").strip()
    prof_text = str(profile_raw or "").strip()
    if not prov_text:
        return prof_text
    if not prof_text:
        return prov_text
    prov_obj = _parse_extra_body_dict(prov_text)
    prof_obj = _parse_extra_body_dict(prof_text)
    if not prov_obj:
        return prof_text
    if not prof_obj:
        return prov_text
    merged = dict(prov_obj)
    merged.update(prof_obj)
    return json.dumps(merged, ensure_ascii=False)


def _hydrate_profile(profile: dict, providers_by_id: dict[str, dict]) -> dict:
    """Attach shared connection fields from the bound provider onto a profile copy."""
    out = dict(profile)
    provider_id = str(out.get("provider_id") or "").strip()
    prov = providers_by_id.get(provider_id) if provider_id else None
    if prov is None:
        return out
    prov_base_url = _normalize_base_url(str(prov.get("base_url") or ""))
    out["provider_id"] = str(prov.get("id") or provider_id)
    out["provider_name"] = str(
        prov.get("name") or infer_provider_name(prov_base_url)
    ).strip()
    if not str(out.get("llm_type") or "").strip() and str(prov.get("llm_type") or "").strip():
        out["llm_type"] = _safe_canonical_llm_type(prov.get("llm_type"))
    out["base_url"] = prov_base_url
    out["api_key"] = str(prov.get("api_key") or "").strip()
    if isinstance(prov.get("headers"), dict) and prov["headers"]:
        out["provider_headers"] = dict(prov["headers"])
    else:
        out.pop("provider_headers", None)
    own_extra = str(out.get("extra_body_json") or "").strip()
    prov_extra = str(prov.get("extra_body_json") or "").strip()
    out["_own_extra_body_json"] = own_extra
    if prov_extra:
        out["provider_extra_body_json"] = prov_extra
    else:
        out.pop("provider_extra_body_json", None)
    out["extra_body_json"] = merge_extra_body_json(prov_extra, own_extra)
    return out


def _dehydrate_profile_for_store(profile: dict, providers_by_id: dict[str, dict]) -> dict:
    """Strip provider-inherited connection fields when persisting a bound profile."""
    out = dict(profile)
    out.pop("provider_name", None)
    out.pop("provider_headers", None)
    out.pop("provider_extra_body_json", None)
    has_own_extra = "_own_extra_body_json" in out
    own_extra = str(out.pop("_own_extra_body_json", "") or "").strip()
    provider_id = str(out.get("provider_id") or "").strip()
    if provider_id and provider_id in providers_by_id:
        out.pop("api_key", None)
        out.pop("base_url", None)
        if has_own_extra:
            out["extra_body_json"] = own_extra
    return out


def load_store(project_root: Path) -> dict:
    path = profile_store_path(project_root)
    if not path.is_file():
        _migrate_legacy_profile_store(project_root)
    if not path.is_file():
        return {"profiles": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"profiles": []}
    if not isinstance(data, dict):
        return {"profiles": []}
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, list):
        raw_profiles = []
    raw_providers = data.get("providers")
    providers = [dict(p) for p in raw_providers if isinstance(p, dict)] if isinstance(raw_providers, list) else []
    profiles = [dict(p) for p in raw_profiles if isinstance(p, dict)]
    migrated = False
    for provider in providers:
        if _migrate_legacy_auto_protocol(provider):
            migrated = True
    for profile in profiles:
        if _migrate_legacy_auto_protocol(profile):
            migrated = True
    if migrated:
        to_save: dict[str, Any] = {"profiles": profiles}
        if providers:
            to_save["providers"] = providers
        save_store(project_root, to_save)
    if not providers:
        return {"profiles": profiles}
    providers_by_id = {
        str(p.get("id") or "").strip(): p
        for p in providers
        if str(p.get("id") or "").strip()
    }
    hydrated = [_hydrate_profile(p, providers_by_id) for p in profiles]
    return {"providers": providers, "profiles": hydrated}


def save_store(project_root: Path, data: dict) -> None:
    path = profile_store_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    providers = [dict(p) for p in data.get("providers", []) if isinstance(p, dict)]
    providers_by_id = {
        str(p.get("id") or "").strip(): p
        for p in providers
        if str(p.get("id") or "").strip()
    }
    profiles = [
        _dehydrate_profile_for_store(p, providers_by_id)
        for p in data.get("profiles", [])
        if isinstance(p, dict)
    ]
    out: dict[str, Any] = {}
    if providers:
        out["providers"] = providers
    out["profiles"] = profiles
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def public_provider(provider: dict, model_count: int = 0) -> dict:
    base_url = _normalize_base_url(str(provider.get("base_url") or ""))
    headers = provider.get("headers") if isinstance(provider.get("headers"), dict) else {}
    return {
        "id": str(provider.get("id") or ""),
        "name": str(provider.get("name") or infer_provider_name(base_url)).strip(),
        "base_url": base_url,
        "api_key_set": bool(str(provider.get("api_key") or "").strip()),
        "headers": dict(headers),
        "extra_body_json": str(provider.get("extra_body_json") or "").strip(),
        "implicit": bool(provider.get("implicit")),
        "model_count": int(model_count),
        "created_at": str(provider.get("created_at") or ""),
        "updated_at": str(provider.get("updated_at") or ""),
    }


def list_providers(project_root: Path) -> list[dict]:
    """Return explicit providers plus implicit groups derived from legacy flat profiles."""
    store = load_store(project_root)
    explicit_list = [dict(p) for p in store.get("providers", []) if isinstance(p, dict) and str(p.get("id") or "").strip()]
    explicit_by_id = {str(p["id"]).strip(): p for p in explicit_list}
    profiles = sorted_profiles(project_root)

    counts: dict[str, int] = {pid: 0 for pid in explicit_by_id}
    first_rank: dict[str, int] = {}
    implicit_map: dict[str, dict] = {}

    for rank, profile in enumerate(profiles):
        pid = str(profile.get("provider_id") or "").strip()
        if pid and pid in explicit_by_id:
            counts[pid] = counts.get(pid, 0) + 1
            first_rank.setdefault(pid, rank)
            continue
        imp_id = _implicit_provider_id(profile)
        if imp_id not in implicit_map:
            base_url, api_key = _implicit_provider_key(profile)
            implicit_map[imp_id] = {
                "id": imp_id,
                "name": infer_provider_name(base_url),
                "base_url": base_url,
                "api_key": api_key,
                "implicit": True,
                "created_at": str(profile.get("created_at") or ""),
                "updated_at": str(profile.get("updated_at") or ""),
            }
            first_rank[imp_id] = rank
        counts[imp_id] = counts.get(imp_id, 0) + 1

    combined: list[dict] = []
    for idx, prov in enumerate(explicit_list):
        pid = str(prov["id"]).strip()
        item = dict(prov)
        item["implicit"] = False
        item["model_count"] = counts.get(pid, 0)
        item["_sort_key"] = (
            0 if pid in first_rank else 1,
            first_rank.get(pid, idx),
            idx,
        )
        combined.append(item)
    for idx, (imp_id, prov) in enumerate(implicit_map.items()):
        item = dict(prov)
        item["model_count"] = counts.get(imp_id, 0)
        item["_sort_key"] = (0, first_rank.get(imp_id, 999999), len(explicit_list) + idx)
        combined.append(item)

    combined.sort(key=lambda item: item["_sort_key"])
    for item in combined:
        item.pop("_sort_key", None)
    return combined


def get_provider(project_root: Path, provider_id: str) -> Optional[dict]:
    pid = str(provider_id or "").strip()
    if not pid:
        return None
    for provider in list_providers(project_root):
        if str(provider.get("id") or "").strip() == pid:
            return dict(provider)
    return None


def materialize_provider(project_root: Path, provider_id: str) -> Optional[dict]:
    """Promote an implicit provider group into a persisted provider entry."""
    pid = str(provider_id or "").strip()
    if not pid:
        return None
    data = load_store(project_root)
    providers = [dict(p) for p in data.get("providers", []) if isinstance(p, dict)]
    existing = next((p for p in providers if str(p.get("id") or "").strip() == pid), None)
    if existing is not None:
        return dict(existing)
    if not pid.startswith("implicit-"):
        return None
    explicit_ids = {str(p.get("id") or "").strip() for p in providers}
    profiles = [dict(p) for p in data.get("profiles", []) if isinstance(p, dict)]
    matched_indices = [
        idx
        for idx, prof in enumerate(profiles)
        if str(prof.get("provider_id") or "").strip() not in explicit_ids
        and _implicit_provider_id(prof) == pid
    ]
    if not matched_indices:
        return None
    sample = profiles[matched_indices[0]]
    base_url, api_key = _implicit_provider_key(sample)
    now = _now()
    base_new_id = "prov-" + pid[len("implicit-"):]
    new_id = base_new_id if base_new_id not in explicit_ids else f"prov-{uuid.uuid4().hex[:12]}"
    new_provider: dict[str, Any] = {
        "id": new_id,
        "name": infer_provider_name(base_url),
        "base_url": base_url,
        "api_key": api_key,
        "created_at": str(sample.get("created_at") or now),
        "updated_at": now,
    }
    providers.append(new_provider)
    for idx in matched_indices:
        profiles[idx]["provider_id"] = new_id
    data["providers"] = providers
    data["profiles"] = profiles
    save_store(project_root, data)
    return dict(new_provider)


def upsert_provider(project_root: Path, payload: dict) -> dict:
    requested_id = str(payload.get("id") or "").strip()
    if requested_id.startswith("implicit-"):
        materialized = materialize_provider(project_root, requested_id)
        if materialized is not None:
            requested_id = str(materialized["id"])
    data = load_store(project_root)
    providers = [dict(p) for p in data.get("providers", []) if isinstance(p, dict)]
    profiles = [dict(p) for p in data.get("profiles", []) if isinstance(p, dict)]
    pid = requested_id or f"prov-{uuid.uuid4().hex[:12]}"
    old_index = next((i for i, p in enumerate(providers) if str(p.get("id") or "").strip() == pid), -1)
    old = providers[old_index] if old_index >= 0 else None
    now = _now()
    base_url = _normalize_base_url(str(payload.get("base_url") if "base_url" in payload else (old or {}).get("base_url") or ""))
    if not base_url:
        raise ValueError("missing base_url")
    incoming_api_key = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
    existing_api_key = str((old or {}).get("api_key") or "").strip()
    name = str(payload.get("name") or "").strip() or infer_provider_name(base_url)
    entry = dict(old or {})
    entry.pop("llm_type", None)
    entry.update(
        {
            "id": pid,
            "name": name,
            "base_url": base_url,
            "updated_at": now,
        }
    )
    if incoming_api_key:
        entry["api_key"] = incoming_api_key
    elif "api_key" not in entry:
        entry["api_key"] = existing_api_key
    if "headers" in payload:
        clean_headers = _validate_headers(payload["headers"])
        if clean_headers:
            entry["headers"] = clean_headers
        else:
            entry.pop("headers", None)
    if "extra_body_json" in payload:
        clean_extra = _clean_extra_body_json(payload.get("extra_body_json"))
        if clean_extra:
            entry["extra_body_json"] = clean_extra
        else:
            entry.pop("extra_body_json", None)
    if not entry.get("created_at"):
        entry["created_at"] = now
    if old_index >= 0:
        providers[old_index] = entry
    else:
        providers.append(entry)
    data["providers"] = providers
    data["profiles"] = profiles
    save_store(project_root, data)
    return dict(entry)


def delete_provider(project_root: Path, provider_id: str, *, delete_models: bool = False) -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {"ok": False, "deleted": False, "deleted_models": 0}
    data = load_store(project_root)
    providers = [dict(p) for p in data.get("providers", []) if isinstance(p, dict)]
    profiles = [dict(p) for p in data.get("profiles", []) if isinstance(p, dict)]
    explicit_ids = {str(p.get("id") or "").strip() for p in providers}

    is_explicit = pid in explicit_ids
    if is_explicit:
        attached_ids = {
            str(p.get("id") or "")
            for p in profiles
            if str(p.get("provider_id") or "").strip() == pid
        }
    elif pid.startswith("implicit-"):
        attached_ids = {
            str(p.get("id") or "")
            for p in profiles
            if str(p.get("provider_id") or "").strip() not in explicit_ids
            and _implicit_provider_id(p) == pid
        }
        if not attached_ids:
            return {"ok": False, "deleted": False, "deleted_models": 0}
    else:
        return {"ok": False, "deleted": False, "deleted_models": 0}

    if attached_ids and not delete_models:
        raise ValueError("provider still has models")

    if is_explicit:
        providers = [p for p in providers if str(p.get("id") or "").strip() != pid]
    if attached_ids:
        profiles = [p for p in profiles if str(p.get("id") or "") not in attached_ids]

    data["providers"] = providers
    data["profiles"] = profiles
    save_store(project_root, data)
    return {"ok": True, "deleted": True, "deleted_models": len(attached_ids)}


def normalize_max_concurrent_sessions(value: Any, *, strict: bool = False) -> int:
    """Parse per-profile concurrent session limit; 0 means unlimited."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        if strict:
            raise ValueError("max_concurrent_sessions must be a non-negative integer")
        return 0
    if isinstance(value, int):
        if value < 0:
            if strict:
                raise ValueError("max_concurrent_sessions must be a non-negative integer")
            return 0
        return value
    text = str(value).strip()
    if not text:
        return 0
    if re.fullmatch(r"\d+", text):
        return int(text)
    if strict:
        raise ValueError("max_concurrent_sessions must be a non-negative integer")
    return 0


def public_profile(profile: dict) -> dict:
    out = dict(profile)
    out.pop("provider_headers", None)
    out.pop("provider_extra_body_json", None)
    out.pop("_own_extra_body_json", None)
    effective_provider = resolve_profile_provider(profile)
    out["llm_type"] = canonical_llm_type(effective_provider)
    base_url = _normalize_base_url(str(profile.get("base_url") or ""))
    if not str(out.get("provider_id") or "").strip() and base_url:
        out["provider_id"] = _implicit_provider_id(profile)
    if not str(out.get("provider_name") or "").strip() and base_url:
        out["provider_name"] = infer_provider_name(base_url, out["llm_type"])
    out["system_prompt_mode"] = normalize_system_prompt_mode(
        profile.get("system_prompt_mode")
    )
    out["effective_system_prompt_mode"] = profile_system_prompt_mode(profile)
    out["max_concurrent_sessions"] = normalize_max_concurrent_sessions(
        profile.get("max_concurrent_sessions")
    )
    storage_disabled = responses_store_disabled(profile)
    out["responses_store_disabled"] = storage_disabled
    # Kept for one compatibility cycle; callers must not use it to force a
    # stateful chain.  The only durable user choice is the privacy flag above.
    out["responses_state_mode"] = "stateless" if storage_disabled else "auto"
    out["enabled"] = profile.get("enabled") is not False
    out["api_key_set"] = bool(str(profile.get("api_key") or "").strip())
    out["usable"] = is_usable_profile(profile)
    inferred = infer_model_task_capabilities(
        str(profile.get("model") or ""),
        str(profile.get("name") or ""),
        _safe_int(profile.get("context_window"), 0),
    )
    out.update(inferred)
    custom_description = str(profile.get("capability_description") or "").strip()
    if custom_description:
        out["capability_description"] = custom_description
        out["capability_description_en"] = custom_description
        out["capability_source"] = "manual"
    multimodal_mode = normalize_multimodal_mode(profile.get("multimodal_mode"))
    effective_modalities = profile_input_modalities(profile)
    multimodal_input = profile_multimodal_input(profile)
    out["multimodal_mode"] = multimodal_mode
    out["multimodal_input"] = multimodal_input
    out["table_input_modalities"] = list(inferred.get("input_modalities") or [])
    out["configured_input_modalities"] = normalize_input_modalities(
        profile.get("input_modalities")
    )
    out["effective_input_modalities"] = effective_modalities
    out["failed_modalities"] = normalize_failed_modalities(
        profile.get("failed_modalities")
    )
    if out["failed_modalities"]:
        out["multimodal_source"] = (
            "partial_failure" if multimodal_input else "failure"
        )
    elif multimodal_mode == "auto":
        out["multimodal_source"] = (
            "automatic:models-table"
            if inferred.get("capability_source") == "automatic:models-table"
            else "unavailable"
        )
    else:
        out["multimodal_source"] = str(profile.get("multimodal_source") or "manual")
    if out["failed_modalities"] and out.get("capability_source") != "manual":
        failed_order = [
            modality
            for modality in KNOWN_INPUT_MODALITIES
            if modality in out["failed_modalities"]
        ]
        if failed_order:
            out["capability_description"] = (
                str(out.get("capability_description") or "")
                + "；已停用："
                + "、".join(_MODALITY_LABELS.get(item, item) for item in failed_order)
            ).strip("；")
            out["capability_description_en"] = (
                str(out.get("capability_description_en") or "")
                + "; Disabled: "
                + ", ".join(_MODALITY_LABELS_EN.get(item, item) for item in failed_order)
            ).strip("; ")
    tags = list(out.get("capability_tags") or [])
    if multimodal_input:
        if "multimodal" not in tags:
            tags.append("multimodal")
    else:
        tags = [tag for tag in tags if tag != "multimodal_candidate"]
    out["capability_tags"] = tags
    return out


def is_usable_profile(profile: object) -> bool:
    """Return whether a saved profile has everything needed for execution."""
    if not isinstance(profile, dict):
        return False
    if profile.get("enabled") is False:
        return False
    if not str(profile.get("id") or "").strip():
        return False
    if not str(profile.get("model") or "").strip():
        return False
    if not str(profile.get("base_url") or "").strip():
        return False
    try:
        provider = resolve_profile_provider(profile)
    except ValueError:
        return False
    api_key = str(profile.get("api_key") or "").strip()
    if provider is not LLMProvider.OPENAI_COMPATIBLE and (
        not api_key or "YOUR_API_KEY" in api_key.upper()
    ):
        return False
    if _safe_int(profile.get("context_window"), 0) <= 0:
        return False
    if _safe_int(profile.get("max_output_tokens"), 0) <= 0:
        return False
    return True


def _migrate_legacy_auto_protocol(profile: dict) -> bool:
    """Freeze a retired selector's previous URL mapping once, when importing it."""
    if str(profile.get("llm_type") or "").strip().lower() != "auto":
        return False
    host = (urlsplit(str(profile.get("base_url") or "")).hostname or "").lower()
    if host == "api.openai.com" or host.endswith(".openai.com"):
        profile["llm_type"] = "openai-responses"
    elif host == "api.anthropic.com" or host.endswith(".anthropic.com"):
        profile["llm_type"] = "anthropic"
    else:
        profile["llm_type"] = "openai-compatible"
    return True


def _legacy_env_profile_payload(env: dict[str, Any]) -> Optional[dict]:
    """Translate a complete legacy .env model configuration into a profile payload."""
    llm_type = str(env.get("EXECUTOR_LLM_TYPE") or "openai-compatible").strip().lower()
    # This importer only handles the legacy .env schema, where `openai`
    # historically meant "use the OpenAI SDK against any compatible endpoint".
    # Preserve that behavior using an explicit Chat Completions selector.
    if llm_type in {"openai", "@ai-sdk/openai"}:
        llm_type = "openai-compatible"
    if llm_type == "local":
        model = str(env.get("LOCAL_LLM") or env.get("EXECUTOR_LLM") or "").strip()
        local_host = str(env.get("LOCAL_LLM_HOST") or "").strip()
        base_url = local_host or str(env.get("OPENAI_BASE_URL") or "").strip()
        if local_host and base_url.rstrip("/").lower().endswith("/v1") is False:
            base_url = base_url.rstrip("/") + "/v1"
    else:
        model = str(env.get("EXECUTOR_LLM") or "").strip()
        base_url = str(env.get("OPENAI_BASE_URL") or "").strip()
    api_key = str(env.get("OPENAI_API_KEY") or "").strip()
    if not model or not base_url:
        return None
    legacy_profile = {"llm_type": llm_type, "base_url": base_url}
    _migrate_legacy_auto_protocol(legacy_profile)
    provider = resolve_profile_provider(legacy_profile)
    llm_type = canonical_llm_type(provider)
    if provider is not LLMProvider.OPENAI_COMPATIBLE and (
        not api_key or "YOUR_API_KEY" in api_key.upper()
    ):
        return None

    limits = infer_model_limits(model, base_url=base_url)
    recommended = recommended_model_windows(limits["context_window"])
    context_window = _safe_int(env.get("CONTEXT_WINDOW"), recommended["context_window"])
    max_output_tokens = _safe_int(env.get("MAX_OUTPUT_TOKENS"), recommended["max_output_tokens"])
    if context_window <= 0 or max_output_tokens <= 0:
        return None
    inferred_model_window = _safe_int(limits.get("context_window"), 0)
    model_context_window = max(inferred_model_window, context_window + max_output_tokens)
    return {
        "name": model,
        "model": model,
        "llm_type": llm_type,
        "base_url": base_url,
        "api_key": api_key,
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "model_context_window": model_context_window,
        "thinking_mode": str(env.get("LLM_THINKING_MODE") or "").strip(),
        "reasoning_effort": str(env.get("LLM_REASONING_EFFORT") or "").strip(),
        "temperature": str(env.get("EXECUTOR_TEMPERATURE") or "").strip(),
        "extra_body_json": str(env.get("LLM_EXTRA_BODY_JSON") or "").strip(),
        "enabled": True,
    }


def _legacy_env_profile_identity(profile: dict) -> tuple[str, ...]:
    return (
        str(profile.get("model") or "").strip(),
        str(profile.get("llm_type") or "openai-compatible").strip().lower(),
        _normalize_base_url(str(profile.get("base_url") or "")),
        str(profile.get("api_key") or "").strip(),
        str(_safe_int(profile.get("context_window"), 0)),
        str(_safe_int(profile.get("max_output_tokens"), 0)),
        _clean_thinking_mode(profile.get("thinking_mode")),
        str(profile.get("reasoning_effort") or "").strip().lower(),
        str(profile.get("temperature") or "").strip(),
        str(profile.get("extra_body_json") or "").strip(),
    )


def register_legacy_env_model_profile(project_root: Path, env: dict[str, Any]) -> dict:
    """Import legacy .env model settings exactly once without making .env a runtime fallback."""
    data = load_store(project_root)
    profiles = [p for p in data.get("profiles", []) if isinstance(p, dict)]
    already_imported = next(
        (p for p in profiles if p.get(LEGACY_ENV_IMPORT_MARKER) is True),
        None,
    )
    if already_imported is not None:
        model = str(already_imported.get("model") or "").strip()
        if str(already_imported.get("name") or "").strip() == f"{model}（从 .env 导入）":
            already_imported["name"] = model
            data["profiles"] = profiles
            save_store(project_root, data)
        return {"ok": True, "action": "already_imported", "profile": dict(already_imported)}

    payload = _legacy_env_profile_payload(env)
    if payload is None:
        return {"ok": True, "action": "skipped_incomplete", "profile": None}

    identity = _legacy_env_profile_identity(payload)
    existing = next(
        (p for p in profiles if _legacy_env_profile_identity(p) == identity),
        None,
    )
    if existing is not None:
        existing[LEGACY_ENV_IMPORT_MARKER] = True
        existing.setdefault("source", "legacy_env_import")
        existing.setdefault("legacy_env_imported_at", _now())
        data["profiles"] = profiles
        save_store(project_root, data)
        return {"ok": True, "action": "matched_existing", "profile": dict(existing)}

    digest = hashlib.sha256("\0".join(identity).encode("utf-8")).hexdigest()[:16]
    payload["id"] = f"legacy-env-{digest}"
    payload["priority"] = len(profiles) + 1
    imported = upsert_profile(project_root, payload)

    data = load_store(project_root)
    for profile in data.get("profiles", []):
        if not isinstance(profile, dict) or profile.get("id") != imported.get("id"):
            continue
        profile[LEGACY_ENV_IMPORT_MARKER] = True
        profile["source"] = "legacy_env_import"
        profile["legacy_env_imported_at"] = _now()
        imported = dict(profile)
        break
    save_store(project_root, data)
    return {"ok": True, "action": "created", "profile": imported}


def normalize_image_request_policy(value):
    if not isinstance(value, dict):
        raise ValueError("image_request_policy must be an object")
    supported = {"maxPixels", "maxBytes", "maxInlineRequestImageBytes", "maxImagesPerRequest", "byteQuantum", "countQuantum"}
    if set(value) - supported:
        raise ValueError("Unknown image request policy field")
    for name, number in value.items():
        minimum = 0 if name in {"maxInlineRequestImageBytes", "maxImagesPerRequest"} else 1
        if type(number) is not int or number < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    return dict(value)


def upsert_profile(project_root: Path, payload: dict) -> dict:
    requested_provider_id = str(payload.get("provider_id") or "").strip()
    if requested_provider_id.startswith("implicit-"):
        materialized = materialize_provider(project_root, requested_provider_id)
        if materialized is None:
            raise ValueError("unknown provider_id")
        requested_provider_id = str(materialized["id"])

    data = load_store(project_root)
    providers = [dict(p) for p in data.get("providers", []) if isinstance(p, dict)]
    providers_by_id = {
        str(p.get("id") or "").strip(): p
        for p in providers
        if str(p.get("id") or "").strip()
    }
    profiles = data.setdefault("profiles", [])
    pid = str(payload.get("id") or "").strip()
    if not pid:
        pid = uuid.uuid4().hex
    old_index = next((i for i, p in enumerate(profiles) if isinstance(p, dict) and p.get("id") == pid), -1)
    old = profiles[old_index] if old_index >= 0 else None
    now = _now()
    model = str(payload.get("model") or "").strip()
    name = str(payload.get("name") or model).strip()
    if not model:
        raise ValueError("missing model")

    bound_provider: Optional[dict] = None
    if requested_provider_id:
        bound_provider = providers_by_id.get(requested_provider_id)
        if bound_provider is None:
            raise ValueError("unknown provider_id")
    elif old and str(old.get("provider_id") or "").strip() in providers_by_id:
        candidate = providers_by_id[str(old.get("provider_id") or "").strip()]
        cand_base = _normalize_base_url(str(candidate.get("base_url") or ""))
        cand_key = str(candidate.get("api_key") or "").strip()
        inc_base = _normalize_base_url(str(payload.get("base_url") or "")) if "base_url" in payload else ""
        inc_key = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
        changed_connection = (
            (inc_base and inc_base != cand_base)
            or (inc_key and inc_key != cand_key)
        )
        if not changed_connection:
            bound_provider = candidate

    raw_llm_type = payload.get("llm_type", (old or {}).get("llm_type"))
    if bound_provider is not None:
        base_url = _normalize_base_url(str(bound_provider.get("base_url") or ""))
        if not str(raw_llm_type or "").strip() and str(bound_provider.get("llm_type") or "").strip():
            raw_llm_type = bound_provider.get("llm_type")
        provider = resolve_profile_provider({"llm_type": raw_llm_type})
        llm_type = canonical_llm_type(provider)
        incoming_api_key = ""
        existing_api_key = str(bound_provider.get("api_key") or "").strip()
        if not base_url:
            raise ValueError("missing base_url")
        if (
            provider is not LLMProvider.OPENAI_COMPATIBLE
            and not existing_api_key
        ):
            raise ValueError("missing api_key")
    else:
        base_url = _normalize_base_url(str(payload.get("base_url") or ""))
        incoming_api_key = str(payload.get("api_key") or "").strip() if "api_key" in payload else ""
        existing_api_key = str((old or {}).get("api_key") or "").strip()
        if not base_url:
            raise ValueError("missing base_url")
        provider = resolve_profile_provider({"llm_type": raw_llm_type})
        llm_type = canonical_llm_type(provider)
        if (
            provider is not LLMProvider.OPENAI_COMPATIBLE
            and not incoming_api_key
            and not existing_api_key
        ):
            raise ValueError("missing api_key")
    profile = dict(old or {})
    if bound_provider is not None:
        profile["provider_id"] = str(bound_provider["id"])
    else:
        profile.pop("provider_id", None)
    priority_default = _safe_int((old or {}).get("priority"), len(profiles) + 1)
    enabled = payload.get("enabled") if "enabled" in payload else (old or {}).get("enabled", True)
    inferred_limits = infer_model_limits(model, base_url=base_url)
    recommended = recommended_model_windows(inferred_limits["context_window"])
    if str(inferred_limits.get("context_source") or "") == "huawei":
        # 华为域名没有上报窗口时用 200K/180K/20K，而不是通用推断的 128K。
        recommended = huawei_default_windows()
    context_window = _safe_int(
        payload.get("context_window"),
        _safe_int((old or {}).get("context_window"), recommended["context_window"]),
    )
    max_output_tokens = _safe_int(
        payload.get("max_output_tokens"),
        _safe_int((old or {}).get("max_output_tokens"), recommended["max_output_tokens"]),
    )
    model_context_window = _safe_int(
        payload.get("model_context_window"),
        _safe_int(
            (old or {}).get("model_context_window"),
            max(
                _safe_int(inferred_limits.get("context_window"), 0),
                context_window + max_output_tokens,
            ),
        ),
    )
    if "responses_store_disabled" in payload:
        storage_disabled = _safe_bool(payload.get("responses_store_disabled"))
    elif "responses_state_mode" in payload:
        storage_disabled = (
            normalize_responses_state_mode(payload.get("responses_state_mode")).value
            == "stateless"
        )
    else:
        storage_disabled = responses_store_disabled(old)
    profile.update(
        {
            "id": pid,
            "name": name,
            "model": model,
            "llm_type": llm_type,
            "responses_store_disabled": storage_disabled,
            "responses_state_mode": "stateless" if storage_disabled else "auto",
            "base_url": base_url,
            "context_window": context_window,
            "max_output_tokens": max_output_tokens,
            "model_context_window": model_context_window,
            "thinking_mode": _clean_thinking_mode(payload.get("thinking_mode")),
            "thinking_format": _clean_thinking_format(payload.get("thinking_format")),
            "system_prompt_mode": normalize_system_prompt_mode(
                payload.get(
                    "system_prompt_mode",
                    (old or {}).get("system_prompt_mode", "auto"),
                ),
                strict=True,
            ),
            "reasoning_effort": _clean_reasoning_effort(payload.get("reasoning_effort"))
            or (HUAWEI_DEFAULT_REASONING_EFFORT if is_huawei_api_domain(base_url) else ""),
            "temperature": str(payload.get("temperature") or "").strip(),
            "extra_body_json": (
                _clean_extra_body_json(payload.get("extra_body_json"))
                if "extra_body_json" in payload
                else str((old or {}).get("_own_extra_body_json", (old or {}).get("extra_body_json")) or "").strip()
            ),
            "multimodal_mode": normalize_multimodal_mode(
                payload.get("multimodal_mode"),
                normalize_multimodal_mode((old or {}).get("multimodal_mode")),
            ),
            "priority": _safe_int(payload.get("priority"), priority_default),
            "enabled": enabled is not False,
            "updated_at": now,
        }
    )
    if "max_concurrent_sessions" in payload:
        max_concurrent = normalize_max_concurrent_sessions(
            payload.get("max_concurrent_sessions"), strict=True
        )
        if max_concurrent > 0:
            profile["max_concurrent_sessions"] = max_concurrent
        else:
            profile.pop("max_concurrent_sessions", None)
    if "image_request_policy" in payload:
        profile["image_request_policy"] = normalize_image_request_policy(payload["image_request_policy"])
    if "input_modalities" in payload:
        configured_modalities = normalize_input_modalities(payload.get("input_modalities"))
        if configured_modalities:
            profile["input_modalities"] = configured_modalities
        else:
            profile.pop("input_modalities", None)
    automatic_multimodal_source = (
        "automatic:models-table"
        if _model_table_record_for_model(model) is not None
        else "unavailable"
    )
    if "multimodal_mode" in payload:
        profile["multimodal_source"] = (
            automatic_multimodal_source
            if profile["multimodal_mode"] == "auto"
            else "manual"
        )
        profile.pop("multimodal_failure_at", None)
        profile.pop("multimodal_failure_reason", None)
        profile.pop("failed_modalities", None)
    elif "multimodal_source" not in profile:
        profile["multimodal_source"] = automatic_multimodal_source
    if "capability_description" in payload:
        capability_description = str(payload.get("capability_description") or "").strip()
        if capability_description:
            profile["capability_description"] = capability_description
        else:
            profile.pop("capability_description", None)
    if "extra_body_json" in payload:
        profile["_own_extra_body_json"] = profile["extra_body_json"]
    if "headers" in payload:
        clean_headers = _validate_headers(payload["headers"])
        if clean_headers:
            profile["headers"] = clean_headers
        else:
            profile.pop("headers", None)
    if bound_provider is None and incoming_api_key:
        profile["api_key"] = incoming_api_key
    if not profile.get("created_at"):
        profile["created_at"] = now
    if old_index >= 0:
        profiles[old_index] = profile
    else:
        profiles.append(profile)
    if providers:
        data["providers"] = providers
    save_store(project_root, data)
    return _hydrate_profile(profile, providers_by_id)


def sorted_profiles(project_root: Path) -> list[dict]:
    profiles = [p for p in load_store(project_root).get("profiles", []) if isinstance(p, dict)]
    return sorted(
        profiles,
        key=lambda p: (
            _safe_int(p.get("priority"), 999999),
            str(p.get("updated_at") or ""),
            str(p.get("id") or ""),
        ),
    )


def top_profile(project_root: Path) -> Optional[dict]:
    profiles = [p for p in sorted_profiles(project_root) if is_usable_profile(p)]
    return dict(profiles[0]) if profiles else None


def reorder_profiles(project_root: Path, ordered_ids: list[str]) -> list[dict]:
    data = load_store(project_root)
    profiles = [p for p in data.get("profiles", []) if isinstance(p, dict)]
    rank = {str(pid): idx + 1 for idx, pid in enumerate(ordered_ids) if str(pid).strip()}
    next_rank = len(rank) + 1
    for p in profiles:
        pid = str(p.get("id") or "")
        if pid in rank:
            p["priority"] = rank[pid]
        else:
            p["priority"] = next_rank
            next_rank += 1
    data["profiles"] = profiles
    save_store(project_root, data)
    return sorted_profiles(project_root)


def delete_profile(project_root: Path, profile_id: str) -> bool:
    data = load_store(project_root)
    before = len(data.get("profiles", []))
    data["profiles"] = [p for p in data.get("profiles", []) if p.get("id") != profile_id]
    save_store(project_root, data)
    return len(data["profiles"]) != before


def set_profile_enabled(project_root: Path, profile_id: str, enabled: bool) -> Optional[dict]:
    """Persist a profile's availability without deleting its configuration."""
    data = load_store(project_root)
    for profile in data.get("profiles", []):
        if not isinstance(profile, dict) or str(profile.get("id") or "") != str(profile_id or ""):
            continue
        profile["enabled"] = bool(enabled)
        profile["updated_at"] = _now()
        save_store(project_root, data)
        return dict(profile)
    return None


def get_profile(project_root: Path, profile_id: str) -> Optional[dict]:
    if not profile_id:
        return None
    for profile in load_store(project_root).get("profiles", []):
        if isinstance(profile, dict) and profile.get("id") == profile_id:
            return dict(profile)
    return None


def fallback_chain(project_root: Path, selected_profile_id: str = "") -> list[dict]:
    selected = get_profile(project_root, selected_profile_id)
    chain: list[dict] = []
    seen: set[str] = set()
    if is_usable_profile(selected):
        chain.append(selected)
        seen.add(str(selected.get("id") or ""))
    # Determine primary provider for fallback filtering: only switch to same llm_type (provider)
    primary_provider = None
    if chain:
        try:
            primary_provider = resolve_profile_provider(chain[0])
        except Exception:
            primary_provider = None
    else:
        # No selected profile; primary will be the top priority profile
        for profile in sorted_profiles(project_root):
            if is_usable_profile(profile):
                try:
                    primary_provider = resolve_profile_provider(profile)
                except Exception:
                    primary_provider = None
                break
    for profile in sorted_profiles(project_root):
        if not is_usable_profile(profile):
            continue
        pid = str(profile.get("id") or "")
        if pid and pid not in seen:
            # Only fallback to same provider type (llm_type)
            if primary_provider is not None:
                try:
                    if resolve_profile_provider(profile) != primary_provider:
                        continue
                except Exception:
                    continue
            chain.append(dict(profile))
            seen.add(pid)
    return chain


def profile_cache_key(profile: dict) -> str:
    body = json.dumps(
        {
            "id": profile.get("id"),
            "model": profile.get("model"),
            "llm_type": resolve_profile_provider(profile).value,
            "responses_store_disabled": responses_store_disabled(profile),
            "base_url": profile.get("base_url"),
            "api_key": profile.get("api_key"),
            "headers": profile_request_headers(profile),
            "thinking_mode": profile.get("thinking_mode"),
            "thinking_format": profile.get("thinking_format"),
            "system_prompt_mode": normalize_system_prompt_mode(
                profile.get("system_prompt_mode")
            ),
            "reasoning_effort": profile.get("reasoning_effort"),
            "temperature": profile.get("temperature"),
            "extra_body_json": profile.get("extra_body_json"),
            "multimodal_mode": normalize_multimodal_mode(profile.get("multimodal_mode")),
            "input_modalities": normalize_input_modalities(profile.get("input_modalities")),
            "failed_modalities": normalize_failed_modalities(profile.get("failed_modalities")),
            "image_request_policy": profile.get("image_request_policy") or {},
            "max_concurrent_sessions": normalize_max_concurrent_sessions(
                profile.get("max_concurrent_sessions")
            ),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def profile_request_headers(profile: dict) -> Optional[Dict[str, str]]:
    """Resolve optional custom HTTP headers declared on a provider and model profile.

    Provider-level headers (``provider_headers``) are applied first and may be
    overridden per model by the profile's own ``headers`` object.  Returns None
    when neither declares any headers.
    """
    out: Dict[str, str] = {}
    for source in (profile.get("provider_headers"), profile.get("headers")):
        if not isinstance(source, dict) or not source:
            continue
        for key, value in source.items():
            key = str(key or "").strip()
            if not key or value is None:
                continue
            out[key] = str(value)
    return out or None


def profile_with_session_request_headers(profile: dict, session_id: str) -> dict:
    """Return a profile whose ``x-opencode-session`` header is stable per session.

    Providers like OpenCode Zen recommend a stable per-conversation session id
    (``x-opencode-session``) so they can optimize routing and prompt caching.
    When the profile declares such a header and a non-empty ``session_id`` is
    given, this returns a shallow copy of the profile with that header replaced
    by a value derived from ``session_id``: the same session always maps to the
    same header value, different sessions map to different values.

    The original profile object is returned unchanged (no copy) when nothing
    needs to change, so callers never mutate the shared profile catalog.
    """
    merged = profile_request_headers(profile)
    if not isinstance(merged, dict) or "x-opencode-session" not in merged:
        return profile
    sid = str(session_id or "").strip()
    if not sid:
        return profile
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12]
    clone = dict(profile)
    headers = dict(merged)
    headers["x-opencode-session"] = "ses-myagent-" + digest
    clone["headers"] = headers
    clone.pop("provider_headers", None)
    return clone


def mark_profile_multimodal_failed(
    project_root: Path,
    profile_id: str,
) -> Optional[dict]:
    """Persist a provider capability rejection so later requests skip media."""
    pid = str(profile_id or "").strip()
    if not pid:
        return None
    data = load_store(project_root)
    for profile in data.get("profiles", []):
        if not isinstance(profile, dict) or str(profile.get("id") or "") != pid:
            continue
        profile["multimodal_mode"] = "disabled"
        profile["multimodal_source"] = "failure"
        profile["multimodal_failure_reason"] = "provider_rejected_multimodal_input"
        profile["multimodal_failure_at"] = _now()
        profile["updated_at"] = _now()
        save_store(project_root, data)
        return dict(profile)
    return None


def mark_profile_modalities_failed(
    project_root: Path,
    profile_id: str,
    modalities: Any,
    reason: str = "provider_rejected_media_input",
) -> Optional[dict]:
    """Persist provider rejection for only the concrete media modalities used."""
    pid = str(profile_id or "").strip()
    rejected = [
        modality
        for modality in normalize_input_modalities(modalities)
        if modality in MEDIA_INPUT_MODALITIES
    ]
    if not pid or not rejected:
        return None
    data = load_store(project_root)
    now = _now()
    for profile in data.get("profiles", []):
        if not isinstance(profile, dict) or str(profile.get("id") or "") != pid:
            continue
        failed = normalize_failed_modalities(profile.get("failed_modalities"))
        for modality in rejected:
            failed[modality] = {
                "reason": str(reason or "provider_rejected_media_input"),
                "failed_at": now,
            }
        profile["failed_modalities"] = failed
        profile["multimodal_source"] = "failure"
        profile["updated_at"] = now
        save_store(project_root, data)
        return dict(profile)
    return None


def discover_models(
    base_url: str,
    api_key: str,
    timeout: float = 20.0,
    llm_type: Optional[str] = None,
    headers: Optional[dict] = None,
) -> List[Dict[str, Any]]:
    url = models_url_for_base(base_url)
    if not url:
        raise ValueError("missing base_url")
    provider = resolve_profile_provider({"llm_type": llm_type or "openai-compatible"})
    request_headers: Dict[str, str] = {}
    key = str(api_key or "").strip()
    if key:
        if provider is LLMProvider.ANTHROPIC:
            request_headers["x-api-key"] = key
            request_headers["anthropic-version"] = "2023-06-01"
        else:
            request_headers["Authorization"] = "Bearer " + key
    if isinstance(headers, dict):
        for name, value in headers.items():
            name = str(name or "").strip()
            if name and value is not None:
                request_headers[name] = str(value)
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url, headers=request_headers)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ValueError("models response is not a list")
        out: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or item.get("name") or "").strip()
            if not mid:
                continue
            raw_context, raw_output = api_reported_limits(item)
            raw_has_context = raw_context > 0
            raw_has_limits = raw_has_context or raw_output > 0
            limits = infer_model_limits(mid, item, base_url=base_url)
            capabilities = infer_model_task_capabilities(
                mid,
                context_window=recommended_model_windows(
                    limits["context_window"]
                )["context_window"],
                api_record=item,
            )
            supports_tools, supports_reasoning = _api_capability_flags(item)
            out.append(
                {
                    "id": mid,
                    "owned_by": item.get("owned_by") or item.get("owner") or "",
                    "created": item.get("created") or None,
                    "context_window": limits["context_window"],
                    "model_context_window": limits["context_window"],
                    "max_output_tokens": limits["max_output_tokens"],
                    "raw_has_limits": raw_has_limits,
                    "limit_source": limits["context_source"],
                    "context_window_source": limits["context_source"],
                    "output_limit_source": limits["output_source"],
                    **capabilities,
                    "input_modalities": list(capabilities.get("input_modalities") or ()),
                    "output_modalities": list(capabilities.get("output_modalities") or ()),
                    "supports_tools": supports_tools,
                    "supports_reasoning": supports_reasoning,
                    "multimodal_input": any(
                        modality in MEDIA_INPUT_MODALITIES
                        for modality in (capabilities.get("input_modalities") or ())
                    ),
                }
            )
    out.sort(key=lambda row: row["id"].lower())
    return out
