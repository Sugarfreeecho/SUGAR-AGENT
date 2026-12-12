"""出站正文自动抽取本地交付附件与逐级降级链（v2 10.5.6 / 11.3 / 11.4）。

四道安全护栏：
  1. 目录约束：文件必须真实存在且位于当前会话工作区/允许根目录内（越界路径一律不发）；
  2. 敏感与源码拦截：硬屏蔽凭据、配置、密钥与代码/日志文件，仅允许明确交付物类型；
  3. 本轮去重：已通过 MCP 或本轮发过的同路径/同名文件不重复发送；
  4. 降级链（11.3 / 11.4）：原生附件 → 超限/通道不支持/上传失败时保留本地路径并明说原因，绝不丢正文。
"""
from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Iterable

from .models import Attachment

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
FILE_EXTS = frozenset({
    ".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc",
    ".pptx", ".ppt", ".md", ".txt", ".html", ".htm",
    ".zip", ".tgz", ".gz", ".mp4", ".mp3",
})
DELIVERABLE_EXTS = IMAGE_EXTS | FILE_EXTS

SENSITIVE_MARKERS = (
    "cookie", "secret", "token", "password", "passwd", "credential",
    "config.json", ".env", ".key", ".pem", ".pfx", ".p12", "id_rsa", "id_ed25519",
    ".config/",
)

MAX_UPLOAD_BYTES = 30 * 1024 * 1024  # 飞书单文件上传上限 30MB
MAX_AUTO_ATTACHMENTS = 5

_EXT_PATTERN = r"(?:png|jpg|jpeg|gif|webp|bmp|pdf|xlsx|xls|csv|docx|doc|pptx|ppt|md|txt|html|htm|zip|tgz|gz|mp4|mp3)"
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(((?:[^()\r\n]|\([^()\r\n]*\))+)\)")
_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_WIN_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\r\n`\"'<>|)\]]+?\.{_EXT_PATTERN})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_POSIX_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(/[A-Za-z0-9_.\-/ ]+?\.{_EXT_PATTERN})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


@dataclass
class ExtractedAttachments:
    attachments: list[Attachment] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def _normalize_candidate(raw: str) -> str:
    s = (raw or "").strip().strip("`'\"<>")
    if s.lower().startswith("file:///"):
        s = urllib.parse.unquote(s[8:])
        if os.name == "nt" and len(s) >= 2 and s[1] == ":":
            s = s.replace("/", "\\")
        elif os.name != "nt" and not s.startswith("/"):
            s = "/" + s
    elif s.lower().startswith(("http://", "https://", "mailto:", "data:")):
        return ""
    if "#" in s:
        s = s.split("#", 1)[0]
    return s.strip()


def _is_history_media_image(path: str) -> bool:
    """宿主将终稿图片快照保存到 `<workspace>/.config/history-media/<hash>.<img_ext>`，仅放行该目录下的图片。"""
    low = path.replace("\\", "/").lower()
    ext = os.path.splitext(low)[1]
    if ext not in IMAGE_EXTS:
        return False
    parts = [p for p in low.split("/") if p and p != "."]
    if ".." in parts:
        return False
    return len(parts) >= 3 and parts[-3] == ".config" and parts[-2] == "history-media"


def _is_sensitive(path: str) -> bool:
    if _is_history_media_image(path):
        return False
    low = path.replace("\\", "/").lower()
    base = os.path.basename(low)
    return any(marker in base or f"/{marker}" in low for marker in SENSITIVE_MARKERS)


# 兼容外部模块（如 host.py /notify）显式导入
is_sensitive_path = _is_sensitive


def _inside_any_root(real_path: str, real_roots: list[str]) -> bool:
    if not real_roots:
        return False
    norm_path = os.path.normcase(real_path)
    for root in real_roots:
        norm_root = os.path.normcase(root)
        try:
            if os.path.commonpath([norm_path, norm_root]) == norm_root:
                return True
        except ValueError:
            continue
    return False


def extract_outbound_attachments(
    text: str,
    *,
    allowed_roots: Iterable[str],
    already_sent: Iterable[str] = (),
    media_out: frozenset[str] = frozenset({"image", "file"}),
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    max_count: int = MAX_AUTO_ATTACHMENTS,
) -> ExtractedAttachments:
    """从出站正文中按 4 道护栏抽取可发送的本地图片/文件附件，超限或不支持时产出降级说明。"""
    result = ExtractedAttachments()
    if not text:
        return result

    real_roots = [os.path.realpath(r) for r in allowed_roots if r and os.path.isdir(r)]
    if not real_roots:
        return result

    seen_norm: set[str] = set()
    for p in already_sent:
        if p:
            seen_norm.add(os.path.normcase(os.path.realpath(p)))
            seen_norm.add(os.path.basename(p).lower())

    candidates: list[str] = []
    for m in _MD_LINK_RE.finditer(text):
        cand = _normalize_candidate(m.group(1))
        if cand:
            candidates.append(cand)
    for m in _BACKTICK_RE.finditer(text):
        cand = _normalize_candidate(m.group(1))
        if cand:
            candidates.append(cand)
    for m in _WIN_PATH_RE.finditer(text):
        raw_p = m.group(1).strip()
        # 避免跨中文标点吞掉前缀说明文字（如「图A：D:\...\a.png，图B：D:\...\b.png」）
        if re.search(r"[：，。；（）]", raw_p):
            sub = re.findall(rf"[A-Za-z]:[\\/][^\r\n`\"'<>|)\]]+?\.{_EXT_PATTERN}", raw_p, re.I)
            candidates.extend(s.strip() for s in sub if s.strip())
        else:
            candidates.append(raw_p)
    for m in _POSIX_PATH_RE.finditer(text):
        candidates.append(m.group(1).strip())

    for cand in candidates:
        if len(result.attachments) >= max_count:
            break
        ext = os.path.splitext(cand)[1].lower()
        if ext not in DELIVERABLE_EXTS:
            continue
        resolved_cand = cand
        if not os.path.isabs(cand):
            for root in real_roots:
                joined = os.path.join(root, cand)
                if os.path.isfile(joined):
                    resolved_cand = joined
                    break
        if _is_sensitive(resolved_cand):
            continue
        if not os.path.isfile(resolved_cand):
            continue
        real_path = os.path.realpath(resolved_cand)
        if not _inside_any_root(real_path, real_roots):
            continue
        norm_key = os.path.normcase(real_path)
        base_low = os.path.basename(real_path).lower()
        if norm_key in seen_norm or base_low in seen_norm:
            continue
        seen_norm.add(norm_key)
        seen_norm.add(base_low)

        size = os.path.getsize(real_path)
        if size <= 0:
            continue
        kind = "image" if ext in IMAGE_EXTS else "file"
        label = "图片" if kind == "image" else "文件"
        name = os.path.basename(real_path)
        if size > max_upload_bytes:
            mb = round(size / (1024 * 1024), 1)
            cap_mb = max_upload_bytes // (1024 * 1024)
            result.notices.append(
                f"（{label} {name} 约 {mb}MB，超过单文件 {cap_mb}MB 发送上限，已保留本地路径：{real_path}）"
            )
            continue
        if kind not in media_out:
            result.notices.append(
                f"（当前通道不支持原生发送{label} {name}，已保留本地路径：{real_path}）"
            )
            continue
        result.attachments.append(
            Attachment(kind=kind, path=real_path, size=size, name=name, downloaded=True)  # type: ignore[arg-type]
        )
    return result
