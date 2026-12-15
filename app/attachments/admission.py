"""Explicit message-level admission: gather first, commit once, preserve order."""
import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .encoding import decode_base64, encoded_base64_length
from .errors import AttachmentError
from .im import InlineImage, inline_image
from .remote import RemoteImagePolicy, download_image
from .store import AttachmentStore
from .types import ADMISSIBLE_IMAGE_SUFFIXES as IMAGE_SUFFIXES, SaveImageAttachment

logger = logging.getLogger(__name__)

REMOTE_IMAGE_RE = re.compile(
    r'!\[[^\]]*\]\((?P<markdown>https?://[^\s)]+)\)'
    r'|(?P<bare>https?://[^\s<>"\']+?\.(?:png|jpe?g|gif|webp|bmp)(?:\?[^\s<>"\']*)?(?:#[^\s<>"\']*)?)', re.I)


@dataclass(frozen=True)
class AdmissionContext:
    store: AttachmentStore
    remote_policy: RemoteImagePolicy | None = None
    verify_refs: bool = True
    inline_local: bool = False


def _holds_no_admissible_block(value) -> bool:
    """Whether a content value provably admits nothing, whatever the store's limits.

    Only block kinds that can never reference, stage, or inherit an attachment
    count as provably empty, so the fast path cannot hide a real admission.
    """
    if isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    for block in value:
        if not isinstance(block, dict):
            return False
        if block.get("type") in {"image", "image_url", "input_image", "local_file"}:
            return False
        if block.get("attachment") or block.get("data") or block.get("source"):
            return False
        nested = block.get("content")
        if nested is not None and not _holds_no_admissible_block(nested):
            return False
    return True


def text_requires_admission(content: str, *, scan_paths=False, scan_remote=False) -> bool:
    """Probe attachment syntax only; no file, network, policy or store lookup."""
    from .content import DATA_IMAGE_RE, IMAGE_PATH_RE, scan_enabled

    return bool(DATA_IMAGE_RE.search(content)
                or (scan_remote and REMOTE_IMAGE_RE.search(content))
                or (scan_paths and scan_enabled() and IMAGE_PATH_RE.search(content)))


def _content_text_requires_admission(value, *, scan_paths=False, scan_remote=False) -> bool:
    if isinstance(value, str):
        return text_requires_admission(value, scan_paths=scan_paths, scan_remote=scan_remote)
    if not isinstance(value, list):
        return True
    for block in value:
        if not isinstance(block, dict):
            return True
        text = block.get("text")
        if text and text_requires_admission(str(text), scan_paths=scan_paths, scan_remote=scan_remote):
            return True
        nested = block.get("content")
        if nested is not None and _content_text_requires_admission(
            nested, scan_paths=scan_paths, scan_remote=scan_remote
        ):
            return True
    return False


def admit_content(content, context, *, scan_paths=False, scan_remote=False, strict=False):
    from .content import DATA_IMAGE_RE, IMAGE_PATH_RE, scan_enabled

    # Fast path: a message with no image-capable block and no scanned token in
    # its text is already its own admitted form. This runs once per message
    # while projecting a request, so the full pipeline below (store limits,
    # remote policy, recursive block rewrite) must not be paid for plain text.
    if _holds_no_admissible_block(content) and not _content_text_requires_admission(
        content, scan_paths=scan_paths, scan_remote=scan_remote
    ):
        return content

    store = context.store
    policy = context.remote_policy or RemoteImagePolicy.from_env()
    pending, placeholders, references = [], [], []
    error = None
    known_paths, remote_sources = set(), {}

    def existing(blocks):
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image" and block.get("attachment"):
                try:
                    known_paths.add(store.image_host_path(block["attachment"]))
                except AttachmentError:
                    pass  # visit() reports it with the rest of the batch.
            if block.get("type") == "local_file":
                local = block.get("local_file")
                known_paths.add(str(local.get("path") if isinstance(local, dict) else local or block.get("path") or ""))
            existing(block.get("content"))
    existing(content)

    def unavailable(exc):
        nonlocal error
        error = exc if isinstance(exc, AttachmentError) else AttachmentError("Image cannot be admitted", "ATTACHMENT_CORRUPT")
        return {"type": "text", "text": f"[image unavailable: {error.code}]"}

    def stage(source, *, local=False):
        if len(pending) + len(references) >= store.limits.max_images_per_message:
            raise AttachmentError("Too many images in message", "TOO_MANY_IMAGES")
        if local and context.inline_local and len(source.data) > 20 * 1024 * 1024:
            raise AttachmentError("Image exceeds byte limit", "IMAGES_TOO_LARGE")
        part = InlineImage() if local and context.inline_local else {"type": "image"}
        pending.append(source)
        placeholders.append(part)
        return part

    def reference(ref):
        from .locking import attachment_lock
        from .registry import AttachmentRegistry
        store.image_host_path(ref)
        if context.verify_refs:
            with attachment_lock(store.root.parent, "catalog"):
                store.read_image_sync(ref)
                AttachmentRegistry(store).grant("local", [ref["attachmentId"]])
        references.append(ref)
        return {"type": "image", "attachment": dict(ref)}

    def path_part(path):
        path = Path(path)
        managed_lookup = getattr(store, "managed_image_id", None)
        managed_id = managed_lookup(path) if callable(managed_lookup) else (
            "sha256:" + path.parent.name
            if path.parent.parent.parent == store.root and path.name.startswith("image.")
            else None
        )
        if managed_id is not None:
            return reference(store.ref_by_id(managed_id))
        if context.inline_local:
            # Decode on a cache miss only. Bound the read even if the file grows.
            limit = min(store.limits.max_image_bytes, 20 * 1024 * 1024)
            size = path.stat().st_size
            if size > limit:
                raise AttachmentError("Image exceeds byte limit", "IMAGES_TOO_LARGE")
            if path.suffix.lower() == ".bmp":
                return stage(store.prepare_path(path), local=True)
            with path.open("rb") as stream:
                data = stream.read(size + 1)
            if len(data) != size:
                raise AttachmentError("Image changed during read", "ATTACHMENT_CORRUPT")
            return stage(SaveImageAttachment(data, "", path.name), local=True)
        return stage(store.prepare_path(path), local=True)

    def data_part(media, data):
        if not isinstance(data, str) or len(data) > encoded_base64_length(store.limits.max_image_bytes):
            raise AttachmentError("Invalid or oversized image encoding", "IMAGES_TOO_LARGE")
        return stage(SaveImageAttachment(decode_base64(data), media), local=True)

    def remote_part(url):
        if policy.mode == "disabled":
            return {"type": "text", "text": url, "imagesAdmitted": True}
        if policy.mode == "passthrough":
            return {"type": "image_url", "image_url": {"url": url}}
        if url not in remote_sources:
            remote_sources[url] = download_image(url, store.limits, policy)
        return stage(remote_sources[url])

    def visit(value):
        source = [{"type": "text", "text": value}] if isinstance(value, str) else value
        if not isinstance(source, list):
            return value
        out = []
        for block in source:
            if not isinstance(block, dict):
                out.append({"type": "text", "text": str(block)})
                continue
            kind = block.get("type")
            try:
                if isinstance(block, InlineImage):
                    out.append(block)
                elif kind == "text":
                    text = str(block.get("text") or "")
                    matches = [(m.start(), m.end(), "data", m) for m in DATA_IMAGE_RE.finditer(text)]
                    if scan_remote and not block.get("imagesAdmitted"):
                        matches.extend((m.start(), m.end(), "remote", m) for m in REMOTE_IMAGE_RE.finditer(text))
                    position = 0
                    for start, end, source_kind, match in sorted(matches):
                        if start < position:
                            continue
                        if start > position:
                            out.append({"type": "text", "text": text[position:start], "imagesAdmitted": True})
                        try:
                            out.append(data_part(*match.groups()) if source_kind == "data" else remote_part(match.group("markdown") or match.group("bare")))
                        except (AttachmentError, OSError, ValueError) as exc:
                            out.append(unavailable(exc))
                        position = end
                    tail = text[position:]
                    if tail or not position:
                        out.append({**block, "text": tail, **({"imagesAdmitted": True} if matches else {})})
                    if scan_paths and scan_enabled():
                        for match in IMAGE_PATH_RE.finditer(text):
                            path = match.group("qp") or match.group("up")
                            if path not in known_paths and Path(path).is_file():
                                known_paths.add(path)
                                out.append(path_part(path))
                elif kind == "local_file":
                    local = block.get("local_file")
                    raw_path = local.get("path") if isinstance(local, dict) else local
                    path = str(raw_path or block.get("path") or "").strip().strip('"').strip("'")
                    image_like = path.lower().endswith(tuple(IMAGE_SUFFIXES))
                    if image_like:
                        try:
                            usable = Path(path).expanduser().is_file()
                        except OSError:
                            usable = False
                        if usable:
                            out.append(path_part(Path(path).expanduser()))
                            continue
                        if context.inline_local:
                            out.append({"type": "text", "text": "[图片文件不可用]"})
                            continue
                        # Silent downgrade here used to surface as a generic
                        # "file" part downstream, which made the whole request
                        # require file input and dropped every real image.
                        logger.warning(
                            "local_file 图片未能接入请求（路径不存在或不是普通文件）: %s", path
                        )
                    normalized = {**block}
                    if isinstance(local, dict):
                        normalized["local_file"] = {**local, "path": path}
                    else:
                        normalized["local_file"] = {"path": path}
                    out.append(normalized)
                elif kind in {"image_url", "input_image"}:
                    value = block.get("image_url") or ""
                    url = value.get("url", "") if isinstance(value, dict) else value
                    match = DATA_IMAGE_RE.fullmatch(url)
                    if match:
                        out.append(data_part(*match.groups()))
                    elif url.startswith(("https://", "http://")):
                        out.append(remote_part(url))
                    else:
                        raise AttachmentError("Invalid image URL", "UNSUPPORTED_IMAGE_TYPE")
                elif kind == "image":
                    if block.get("attachment"):
                        out.append(reference(block["attachment"]))
                    elif isinstance(block.get("source"), dict):
                        image_source = block["source"]
                        out.append(remote_part(image_source["url"]) if image_source.get("type") == "url" else data_part(image_source.get("media_type"), image_source.get("data", "")))
                    else:
                        out.append(data_part(block.get("mediaType") or block.get("mimeType"), block.get("data", "")))
                elif isinstance(block.get("content"), list):
                    out.append({**block, "content": visit(block["content"])})
                else:
                    out.append(block)
            except (AttachmentError, OSError, ValueError, KeyError, TypeError) as exc:
                out.append(unavailable(exc))
        return out

    result = visit(content)
    try:
        if error:
            raise error
        if len(pending) + len(references) > store.limits.max_images_per_message:
            raise AttachmentError("Too many images in message", "TOO_MANY_IMAGES")
        if sum(len(s.data) for s in pending) + sum(r["bytes"] for r in references) > store.limits.max_message_image_bytes:
            raise AttachmentError("Message image bytes exceeded", "IMAGES_TOO_LARGE")
        durable, targets = [], []
        for block, source in zip(placeholders, pending):
            if isinstance(block, InlineImage):
                block.url, block.size = inline_image(source, store.limits)
            else:
                durable.append(source)
                targets.append(block)
        refs = store.save_images_sync(durable) if durable else []
        for block, ref in zip(targets, refs):
            block["attachment"] = ref
    except AttachmentError as exc:
        from .metrics import count
        count("admission.rejected")
        if strict:
            raise
        for block in placeholders:
            block.clear()
            block.update(type="text", text=f"[image unavailable: {exc.code}; entire image batch rejected]")
        # Existing references remain valid, but the failing input cannot silently
        # bypass limits by supplying only references.
        if not placeholders and references:
            return [{"type": "text", "text": f"[image unavailable: {exc.code}]"}]
        def reject_images(value):
            if not isinstance(value, list):
                return value
            return [{"type": "text", "text": f"[image unavailable: {exc.code}; entire image batch rejected]"}
                    if block.get("type") == "image" or isinstance(block, InlineImage) else {**block, "content": reject_images(block["content"])}
                    if isinstance(block.get("content"), list) else block for block in value]
        result = reject_images(result)
    if isinstance(content, str) and result == [{"type": "text", "text": content}]:
        return content
    return result


async def admit_content_async(content, context, **kwargs):
    return await asyncio.to_thread(admit_content, content, context, **kwargs)
