import asyncio
import hashlib
import json
import os
import re
import stat
import threading
import uuid
from pathlib import Path
from config_paths import config_path

from .encoding import QUALITIES, WEBP_EFFORT
from .errors import AttachmentError
from .normalization import EXTENSIONS, decode_image, normalize_image
from .types import ImageAttachmentLimits, ImageRequestPolicy, SaveImageAttachment, StoredImageAttachment

from .locking import attachment_lock
from .metrics import count, measure
from .validation import verify_once

DEFAULT_STORE_MAX_BYTES = 10 * 1024 ** 3
SOURCE_INDEX_VERSION = 2


def store_max_bytes() -> int:
    return int(os.getenv("ATTACHMENT_STORE_MAX_BYTES", str(DEFAULT_STORE_MAX_BYTES)))


def unlink_readonly(path: Path) -> None:
    if path.exists():
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
        path.unlink()


def rollback_created(paths) -> None:
    for path in reversed(paths):
        unlink_readonly(path)


class AsyncFileWriter:
    """Serialize blocking open/write/close in worker threads, safe under cancellation."""

    def __init__(self, path):
        self._path = Path(path)
        self._handle = None
        self._lock = threading.Lock()

    def _open_sync(self):
        with self._lock:
            self._handle = self._path.open("wb")

    def _write_sync(self, chunk: bytes):
        with self._lock:
            if self._handle is None:
                raise OSError("File writer is closed")
            return self._handle.write(chunk)

    def _close_sync(self):
        with self._lock:
            handle = self._handle
            self._handle = None
            if handle is not None:
                handle.close()

    async def __aenter__(self):
        await asyncio.to_thread(self._open_sync)
        return self

    async def write(self, chunk: bytes):
        return await asyncio.to_thread(self._write_sync, chunk)

    async def __aexit__(self, *_exc):
        await asyncio.shield(asyncio.to_thread(self._close_sync))


def _hydrate_ref(ref, *, name="", source=None):
    """Copy canonical ref fields and attach caller-specific name/source metadata."""
    out = {k: v for k, v in ref.items() if k not in {"name", "source"}}
    if name:
        out["name"] = safe_name(name)
    if source:
        out["source"] = dict(source)
    return out


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise AttachmentError("Invalid attachment identity", "INVALID_ATTACHMENT_REF")
    return value[7:]


def atomic_write(path, data, readonly=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_bytes(data)
        if path.exists():
            path.chmod(stat.S_IWRITE | stat.S_IREAD)
        os.replace(temporary, path)
        if readonly:
            path.chmod(stat.S_IREAD)
    finally:
        temporary.unlink(missing_ok=True)


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "file").replace("\\", "/").rsplit("/", 1)[-1])
    return (name.strip(" .")[:120] or "file")


class LocalAttachmentStore:
    def __init__(self, work_dir, limits=None, normalization_policy=None, normalization_max_dimension=8192):
        self.root = config_path(work_dir, "attachments", "v1")
        self.cache_root = config_path(work_dir, "cache", "attachments", "request-images")
        self.limits = limits or ImageAttachmentLimits()
        self.normalization_policy = normalization_policy or ImageRequestPolicy()
        self.normalization_max_dimension = normalization_max_dimension

    def validate_image(self, data, media_type):
        decode_image(data, media_type, self.limits)

    def occupied_bytes(self):
        images = (p for p in self.root.glob("*/*/image.*") if p.suffix != ".json")
        files = self.root.glob("*/*/files/*")
        return sum(p.stat().st_size for group in (images, files) for p in group if p.is_file())

    def _object_dir(self, attachment_id):
        key = checked_id(attachment_id)
        return self.root / key[:2] / key

    def image_host_path(self, ref):
        try:
            directory = self._object_dir(ref["attachmentId"])
            ext = EXTENSIONS[ref["mediaType"]]
            if any(type(ref[k]) is not int or ref[k] <= 0 for k in ("bytes", "width", "height")):
                raise ValueError()
            return str(directory / ("image" + ext))
        except (KeyError, TypeError, ValueError):
            raise AttachmentError("Invalid image attachment reference", "INVALID_ATTACHMENT_REF") from None

    def file_host_path(self, ref):
        if ref.get("name") != safe_name(ref.get("name")):
            raise AttachmentError("Invalid file name", "INVALID_ATTACHMENT_REF")
        return str(self._object_dir(ref["attachmentId"]) / "files" / ref["name"])

    def managed_image_id(self, path):
        path = Path(path)
        if path.parent.parent.parent == self.root and path.name.startswith("image."):
            return "sha256:" + path.parent.name
        return None

    def _normalization_signature(self):
        raw = json.dumps(
            [
                SOURCE_INDEX_VERSION,
                self.normalization_policy.max_pixels,
                self.normalization_policy.max_bytes,
                self.normalization_max_dimension,
                list(QUALITIES),
                WEBP_EFFORT,
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def _source_index_path(self, source_id):
        """源字节哈希 + 归一化策略签名 -> 已归一化 ref 的小索引，避免重复读图二次编码。

        放在 ``_sources`` 命名空间，对象目录只接受 64 位十六进制 id，二者不会冲突，
        ``occupied_bytes`` 的 ``image.*`` 扫描也不会把索引计入配额。
        """
        key = checked_id(source_id)
        return self.root / "_sources" / key[:2] / f"{key[2:]}.{self._normalization_signature()}.json"

    def _source_hit(self, source_id, *, expected_media_type=None, source_bytes=None):
        """返回命中、校验通过且对象完好的规范 ref；任何不匹配或异常都视为未命中。"""
        path = self._source_index_path(source_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("version") != SOURCE_INDEX_VERSION or payload.get("sourceId") != source_id:
                return None
            recorded_media = payload.get("sourceMediaType")
            if not isinstance(recorded_media, str) or not recorded_media:
                return None
            if expected_media_type is not None and recorded_media != expected_media_type:
                return None
            recorded_bytes = payload.get("sourceBytes")
            if type(recorded_bytes) is not int or recorded_bytes <= 0 or recorded_bytes > self.limits.max_image_bytes:
                return None
            if source_bytes is not None and recorded_bytes != source_bytes:
                return None
            dims = payload.get("sourceDimensions")
            if not isinstance(dims, dict):
                return None
            src_w, src_h = dims.get("width"), dims.get("height")
            if (type(src_w) is not int or type(src_h) is not int or src_w <= 0 or src_h <= 0
                    or src_w * src_h > self.limits.max_image_pixels
                    or max(src_w, src_h) > self.limits.max_image_dimension):
                return None
            raw_ref = payload["ref"]
            if not isinstance(raw_ref, dict):
                return None
            ref = {k: v for k, v in raw_ref.items() if k not in {"name", "source"}}
            host = Path(self.image_host_path(ref))
            metadata = host.parent / "image.json"
            if not host.is_file() or not metadata.is_file() or host.stat().st_size != ref["bytes"]:
                return None
            if (ref["width"] * ref["height"] > self.normalization_policy.max_pixels
                    or max(ref["width"], ref["height"]) > self.normalization_max_dimension):
                return None
            return ref
        except (OSError, ValueError, KeyError, TypeError, AttachmentError):
            return None

    def _write_source_index(self, source_id, source_media_type, source_bytes, original_size, ref, created):
        if not source_media_type:
            return
        index_path = self._source_index_path(source_id)
        existed = index_path.exists()
        canonical_ref = {k: v for k, v in ref.items() if k not in {"name", "source"}}
        payload = {
            "version": SOURCE_INDEX_VERSION,
            "sourceId": source_id,
            "sourceMediaType": source_media_type,
            "sourceBytes": source_bytes,
            "sourceDimensions": {"width": original_size[0], "height": original_size[1]},
            "ref": canonical_ref,
        }
        if not existed:
            created.append(index_path)
        atomic_write(index_path, json.dumps(payload).encode("utf-8"), readonly=True)

    def save_images_sync(self, inputs):
        if len(inputs) > self.limits.max_images_per_message:
            raise AttachmentError("Too many images in message", "TOO_MANY_IMAGES")
        if sum(len(i.data) for i in inputs) > self.limits.max_message_image_bytes:
            raise AttachmentError("Message images exceed byte limit", "IMAGES_TOO_LARGE")
        refs = [None] * len(inputs)
        source_ids = [digest(source.data) for source in inputs]
        pending = []
        pending_by_key = {}
        aliases = {}
        for index, source in enumerate(inputs):
            hit = self._source_hit(
                source_ids[index],
                expected_media_type=source.media_type,
                source_bytes=len(source.data),
            )
            if hit is not None:
                refs[index] = _hydrate_ref(hit, name=source.name, source=source.source)
                continue
            dedup_key = (source_ids[index], source.media_type)
            if dedup_key in pending_by_key:
                aliases[index] = pending_by_key[dedup_key]
            else:
                pending_by_key[dedup_key] = index
                pending.append(index)
        if not pending:
            count("images.saved", len(refs))
            return refs
        # Validate and normalize the complete batch before committing any object.
        normalized = {}
        with measure("normalization"):
            for index in pending:
                source = inputs[index]
                normalized[index] = normalize_image(
                    source.data, source.media_type, self.limits,
                    self.normalization_policy, self.normalization_max_dimension,
                )
        created = []
        with attachment_lock(self.root.parent, "catalog"):
            quota = store_max_bytes()
            occupied = self.occupied_bytes()
            additions = {digest(item[0]): len(item[0]) for item in normalized.values() if not (self._object_dir(digest(item[0])) / "image.json").exists()}
            if occupied + sum(additions.values()) > quota:
                raise AttachmentError("Attachment storage quota exceeded", "ATTACHMENT_QUOTA_EXCEEDED")
            try:
                for index in pending:
                    source = inputs[index]
                    data, media_type, size, original = normalized[index]
                    ref = {"attachmentId": digest(data), "mediaType": media_type, "bytes": len(data), "width": size[0], "height": size[1]}
                    if original != size:
                        ref["originalDimensions"] = {"width": original[0], "height": original[1]}
                    ref = _hydrate_ref(ref, name=source.name, source=source.source)
                    path = Path(self.image_host_path(ref))
                    metadata = path.parent / "image.json"
                    if not path.exists():
                        created.append(path)
                        atomic_write(path, data, readonly=True)
                    elif digest(path.read_bytes()) != ref["attachmentId"]:
                        raise AttachmentError("Stored image digest mismatch", "ATTACHMENT_CORRUPT")
                    if not metadata.exists():
                        created.append(metadata)
                        atomic_write(metadata, json.dumps({k: v for k, v in ref.items() if k not in {"name", "originalDimensions", "source"}}).encode(), readonly=True)
                    refs[index] = ref
                for dup_index, primary_index in aliases.items():
                    source = inputs[dup_index]
                    refs[dup_index] = _hydrate_ref(refs[primary_index], name=source.name, source=source.source)
                # 索引最后落盘：覆盖旧/坏索引以允许自愈，新增索引纳入失败回滚，不留下悬挂映射。
                written_sources = set()
                for index in pending:
                    source_id = source_ids[index]
                    if source_id in written_sources:
                        continue
                    written_sources.add(source_id)
                    source = inputs[index]
                    _, _, _, original = normalized[index]
                    self._write_source_index(
                        source_id,
                        source.media_type,
                        len(source.data),
                        original,
                        refs[index],
                        created,
                    )
            except Exception as exc:
                rollback_created(created)
                if isinstance(exc, AttachmentError):
                    raise
                raise AttachmentError("Could not commit attachment batch", "ATTACHMENT_WRITE_FAILED") from None
        count("images.saved", len(refs))
        return refs

    async def save_images(self, inputs):
        return await asyncio.to_thread(self.save_images_sync, inputs)

    def save_file_sync(self, name, data):
        ref = {"attachmentId": digest(data), "name": safe_name(name), "bytes": len(data)}
        with attachment_lock(self.root.parent, "catalog"):
            path = Path(self.file_host_path(ref))
            try:
                if not path.exists():
                    occupied = self.occupied_bytes()
                    if occupied + len(data) > store_max_bytes():
                        raise AttachmentError("Attachment storage quota exceeded", "ATTACHMENT_QUOTA_EXCEEDED")
                    atomic_write(path, data, readonly=True)
                elif digest(path.read_bytes()) != ref["attachmentId"]:
                    raise AttachmentError("Stored file digest mismatch", "ATTACHMENT_CORRUPT")
            except OSError:
                raise AttachmentError("Could not save file", "ATTACHMENT_WRITE_FAILED") from None
        return ref

    async def save_file(self, name, data):
        return await asyncio.to_thread(self.save_file_sync, name, data)

    def ref_by_id(self, attachment_id):
        try:
            ref = json.loads((self._object_dir(attachment_id) / "image.json").read_text())
            if ref["attachmentId"] != attachment_id:
                raise ValueError()
            self.read_image_sync(ref)
            return ref
        except AttachmentError:
            raise
        except (OSError, ValueError, KeyError):
            raise AttachmentError("Attachment missing or corrupt", "ATTACHMENT_CORRUPT") from None

    def read_image_sync(self, ref):
        path = self.image_host_path(ref)
        try:
            data = Path(path).read_bytes()
            if len(data) != ref["bytes"] or digest(data) != ref["attachmentId"]:
                raise ValueError()
            def validate():
                image, _ = decode_image(data, ref["mediaType"], self.limits)
                if image.size != (ref["width"], ref["height"]) or image.mode not in {"RGB", "RGBA"} or getattr(image, "n_frames", 1) != 1:
                    raise ValueError()
            verify_once(("source", ref["attachmentId"], ref["mediaType"], ref["width"], ref["height"], self.limits), validate)
            return StoredImageAttachment(dict(ref), data)
        except Exception:
            raise AttachmentError("Attachment missing or corrupt", "ATTACHMENT_CORRUPT") from None

    async def read_image(self, ref):
        return await asyncio.to_thread(self.read_image_sync, ref)

    def read_request_image_sync(self, ref, policy):
        from .request_image import read_request_image
        with measure("request_image"):
            return read_request_image(self, ref, policy)

    async def read_request_image(self, ref, policy):
        return await asyncio.to_thread(self.read_request_image_sync, ref, policy)

    def _prepare_path_bytes(self, path: Path, data: bytes):
        # Local legacy tool output may be BMP; MCP and uploads stay strict.
        if path.suffix.lower() == ".bmp":
            from PIL import Image
            from io import BytesIO
            with Image.open(BytesIO(data)) as image:
                if image.width * image.height > self.limits.max_image_pixels or max(image.size) > self.limits.max_image_dimension:
                    raise AttachmentError("Image exceeds dimension limit", "IMAGES_TOO_LARGE")
                out = BytesIO()
                image.save(out, format="PNG")
                data = out.getvalue()
        _, media_type = decode_image(data, limits=self.limits)
        return SaveImageAttachment(data, media_type, path.name)

    def prepare_path(self, path):
        path = Path(path)
        if path.stat().st_size > self.limits.max_image_bytes:
            raise AttachmentError("Image exceeds byte limit", "IMAGES_TOO_LARGE")
        return self._prepare_path_bytes(path, path.read_bytes())

    def save_path(self, path):
        path = Path(path)
        managed_id = self.managed_image_id(path)
        if managed_id is not None:
            return self.ref_by_id(managed_id)
        if path.stat().st_size > self.limits.max_image_bytes:
            raise AttachmentError("Image exceeds byte limit", "IMAGES_TOO_LARGE")
        raw_bytes = path.read_bytes()
        raw_id = digest(raw_bytes)
        # 先按源字节判重：命中时连解码都省掉（重复读图从秒级降到几十毫秒）。
        hit = self._source_hit(raw_id, source_bytes=len(raw_bytes))
        if hit is not None:
            return _hydrate_ref(hit, name=path.name)
        prepared = self._prepare_path_bytes(path, raw_bytes)
        ref = self.save_images_sync([prepared])[0]
        if prepared.data != raw_bytes:
            # BMP 等转换后的原始源字节同步补建索引，避免下次 save_path 重复转 PNG。
            orig_dims = ref.get("originalDimensions") or {"width": ref["width"], "height": ref["height"]}
            with attachment_lock(self.root.parent, "catalog"):
                self._write_source_index(
                    raw_id,
                    "image/bmp" if path.suffix.lower() == ".bmp" else prepared.media_type,
                    len(raw_bytes),
                    (orig_dims["width"], orig_dims["height"]),
                    ref,
                    [],
                )
        return ref
