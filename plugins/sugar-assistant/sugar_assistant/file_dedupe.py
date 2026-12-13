"""入站附件落盘内容哈希去重工具。

规则：
  - 目标目录下若已存在同名文件（或同名顺延变体 `名称 (2).ext` 等）且体积与 SHA-256 完全一致，
    直接复用已有文件，不再生成 `(2)` / `(3)` 重复副本；
  - 仅当同名文件存在且内容不同时，按 `名称 (2).ext`、`名称 (3).ext` 顺延保存以防覆盖。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
import uuid

_CHUNK_BYTES = 65536


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _same_name_candidates(dest_dir: str, safe_name: str) -> list[str]:
    """返回目标目录中已存在的原名文件及 `stem (N).ext` 顺延文件，原名排最前、序号升序。"""
    if not dest_dir or not os.path.isdir(dest_dir):
        return []
    stem, ext = os.path.splitext(safe_name)
    pattern = re.compile(rf"^{re.escape(stem)} \((\d+)\){re.escape(ext)}$")
    matches: list[tuple[int, str]] = []
    try:
        entries = os.listdir(dest_dir)
    except OSError:
        return []
    for entry in entries:
        if entry == safe_name:
            matches.append((0, os.path.join(dest_dir, entry)))
            continue
        m = pattern.match(entry)
        if m:
            matches.append((int(m.group(1)), os.path.join(dest_dir, entry)))
    matches.sort(key=lambda item: item[0])
    return [p for _, p in matches if os.path.isfile(p)]


def find_matching_same_name(
    dest_dir: str,
    safe_name: str,
    *,
    size: int,
    digest: str,
    exclude_real: str = "",
) -> str:
    """在目标目录中查找与给定 `(size, sha256)` 完全一致的同名（含顺延号）文件。"""
    if size < 0 or not digest:
        return ""
    norm_exclude = os.path.normcase(os.path.realpath(exclude_real)) if exclude_real else ""
    for cand in _same_name_candidates(dest_dir, safe_name):
        try:
            if norm_exclude and os.path.normcase(os.path.realpath(cand)) == norm_exclude:
                continue
            if os.path.getsize(cand) != size:
                continue
            if sha256_file(cand) == digest:
                return cand
        except OSError:
            continue
    return ""


def next_available_path(dest_dir: str, safe_name: str) -> str:
    """选择目录中首个未占用的落盘路径（原名优先，冲突时按 `名称 (2).ext` 顺延）。"""
    base = os.path.join(dest_dir, safe_name)
    if not os.path.exists(base):
        return base
    stem, ext = os.path.splitext(safe_name)
    for idx in range(2, 1000):
        cand = os.path.join(dest_dir, f"{stem} ({idx}){ext}")
        if not os.path.exists(cand):
            return cand
    return os.path.join(dest_dir, f"{stem}_{int(time.time())}{ext}")


def commit_temp_file(
    tmp_path: str,
    dest_dir: str,
    safe_name: str,
    *,
    allow_reuse: bool = False,
) -> str:
    """将已下载的临时/源文件按内容去重规则归档到 `dest_dir/safe_name`。"""
    os.makedirs(dest_dir, exist_ok=True)
    real_tmp = os.path.realpath(tmp_path)
    if allow_reuse:
        base = os.path.join(dest_dir, safe_name)
        if os.path.isfile(base) and os.path.getsize(base) > 0:
            if os.path.normcase(os.path.realpath(base)) != os.path.normcase(real_tmp):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return base

    size = os.path.getsize(tmp_path)
    digest = sha256_file(tmp_path)
    existing = find_matching_same_name(
        dest_dir,
        safe_name,
        size=size,
        digest=digest,
        exclude_real=real_tmp,
    )
    if existing:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return existing

    target = next_available_path(dest_dir, safe_name)
    try:
        os.replace(tmp_path, target)
    except OSError:
        try:
            shutil.move(tmp_path, target)
        except OSError:
            shutil.copy2(tmp_path, target)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def write_bytes_dedup(
    data: bytes,
    dest_dir: str,
    safe_name: str,
    *,
    allow_reuse: bool = False,
) -> str:
    """将字节内容按内容去重规则原子写入 `dest_dir/safe_name`。"""
    os.makedirs(dest_dir, exist_ok=True)
    if allow_reuse:
        base = os.path.join(dest_dir, safe_name)
        if os.path.isfile(base) and os.path.getsize(base) > 0:
            return base

    existing = find_matching_same_name(
        dest_dir,
        safe_name,
        size=len(data),
        digest=sha256_bytes(data),
    )
    if existing:
        return existing

    target = next_available_path(dest_dir, safe_name)
    tmp_path = os.path.join(dest_dir, f".{uuid.uuid4().hex}.part")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, target)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target
