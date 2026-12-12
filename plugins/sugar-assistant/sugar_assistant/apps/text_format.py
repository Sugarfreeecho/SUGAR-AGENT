"""纯文本 IM（微信 / QQ）出站净化工具。

微信 iLink Bot 与默认权限 QQ 机器人均不原生渲染 Markdown；
将常见 Markdown 语法轻度转为手机端易读纯文本，同时剥离零宽字符与本地文件路径链接。
"""
from __future__ import annotations

import re

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff\u2060]")
_MD_LINK_RE = re.compile(r"(!?)\[([^\]]+)\]\(((?:[^()\n]|\([^()\n]*\))+)\)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*\n?")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+", re.MULTILINE)
_QUOTE_RE = re.compile(r"^>\s?", re.MULTILINE)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _replace_link(match: re.Match[str]) -> str:
    bang = match.group(1) or ""
    label = match.group(2).strip()
    target = match.group(3).strip().strip("<>")
    if bang == "!" and not target.startswith(("http://", "https://")):
        return label
    if target.startswith(("http://", "https://")):
        return f"{label}（{target}）" if label and label != target else target
    return label or target


def sanitize_plain_im_text(text: str) -> str:
    """将 Markdown 与零宽字符整理为适合微信/QQ 手机端阅读的干净纯文本。"""
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = _MD_LINK_RE.sub(_replace_link, cleaned)
    cleaned = _FENCE_RE.sub("", cleaned)
    cleaned = _HEADING_RE.sub(r"【\1】", cleaned)
    cleaned = _BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", cleaned)
    cleaned = _STRIKE_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _BULLET_RE.sub(r"\1• ", cleaned)
    cleaned = _QUOTE_RE.sub("▎ ", cleaned)
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned)
    return cleaned.strip()
