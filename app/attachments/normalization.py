import math
from io import BytesIO

from PIL import Image, ImageCms, ImageOps

from .encoding import encode_image
from .errors import AttachmentError
from .types import ImageAttachmentLimits, ImageRequestPolicy

MEDIA_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
_PASSTHROUGH_BLOCKED_INFO_KEYS = frozenset({
    "icc_profile", "exif", "raw_exif", "xmp", "comment", "photoshop", "iptc", "XML:com.adobe.xmp",
})


def has_effective_alpha(image) -> bool:
    return image.mode == "RGBA" and image.getchannel("A").getextrema()[0] < 255


def strip_ineffective_alpha(image):
    """Drop an all-opaque alpha channel so opaque images normalize to RGB/JPEG."""
    if image.mode == "RGBA" and image.getchannel("A").getextrema()[0] == 255:
        return image.convert("RGB"), False
    return image, image.mode == "RGBA"


def decode_image(data, media_type=None, limits=None):
    limits = limits or ImageAttachmentLimits()
    if len(data) > limits.max_image_bytes:
        raise AttachmentError("Image exceeds encoded byte limit", "IMAGES_TOO_LARGE")
    try:
        image = Image.open(BytesIO(data))
        actual = MEDIA_TYPES.get(image.format)
        if actual is None or (media_type is not None and actual != media_type):
            raise AttachmentError("Unsupported or mismatched image type", "UNSUPPORTED_IMAGE_TYPE")
        if image.width * image.height > limits.max_image_pixels or max(image.size) > limits.max_image_dimension:
            raise AttachmentError("Image exceeds pixel or dimension limit", "IMAGES_TOO_LARGE")
        image.load()
        return image, actual
    except AttachmentError:
        raise
    except Exception:
        raise AttachmentError("Image cannot be decoded", "UNSUPPORTED_IMAGE_TYPE") from None


def dimensions(width, height, max_pixels, max_dimension=8192):
    ratio = min(1.0, math.sqrt(max_pixels / (width * height)), max_dimension / max(width, height))
    return max(1, math.floor(width * ratio)), max(1, math.floor(height * ratio))


def normalize_image(data, media_type, limits=None, policy=None, max_dimension=8192, *, inline=False):
    image, actual = decode_image(data, media_type, limits)
    policy = policy or ImageRequestPolicy()
    if inline:
        if (len(data) <= min(128 * 1024, policy.max_bytes)
                and max(image.size) <= max_dimension and image.width * image.height <= policy.max_pixels
                and image.mode in {"RGB", "RGBA", "L"} and getattr(image, "n_frames", 1) == 1
                and not _has_extra_metadata(image)):
            return data, actual, image.size, image.size
    elif _can_pass_through(image, actual, data, policy, max_dimension):
        # 已在预算内且无需转码：直接复用原始字节（对齐 Claude Code 的 early-return）。
        return data, actual, image.size, image.size
    image = ImageOps.exif_transpose(image)
    original = image.size
    alpha = "A" in image.getbands() or "transparency" in image.info
    mode = "RGBA" if alpha else "RGB"
    icc = image.info.get("icc_profile")
    try:
        if icc:
            image = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(BytesIO(icc)), ImageCms.createProfile("sRGB"), outputMode=mode)
        elif image.mode.startswith("I;16") or image.mode == "I":
            image = image.point(lambda value: value * (255 / 65535)).convert("L").convert(mode)
        else:
            image = image.convert(mode)
        size = dimensions(*image.size, policy.max_pixels, max_dimension)
        if image.size != size:
            image = image.resize(size, Image.Resampling.LANCZOS)
        if alpha:
            image, alpha = strip_ineffective_alpha(image)
        image.info.clear()
        encoded, actual = encode_image(image, policy.max_bytes)
        verify_normalized(encoded, actual, size, alpha)
        return encoded, actual, size, original
    except AttachmentError:
        raise
    except Exception:
        raise AttachmentError("Could not normalize image to 8-bit sRGB", "ATTACHMENT_WRITE_FAILED") from None


def _has_extra_metadata(image) -> bool:
    if image.getexif():
        return True
    for key in image.info:
        if key in _PASSTHROUGH_BLOCKED_INFO_KEYS:
            return True
        lowered = str(key).lower()
        if "exif" in lowered or "xmp" in lowered:
            return True
    return False


def _can_pass_through(image, media_type, data, policy, max_dimension):
    """判断原图能否原样入库。

    严格保持与 ``verify_normalized`` / ``import_bundle`` 一致的契约：
    - 仅放行单帧、无 ICC/EXIF/XMP/comment 等附加元数据的预算内 JPEG(RGB) 与真透明 WebP(RGBA)。
    - 不放行无透明通道或全不透明的 WebP（归一化契约要求不透明图统一存为 JPEG，
      否则 ``import_bundle`` 按 ``mediaType == "image/webp"`` 校验 RGBA 会失败）。
    - 不放行 PNG（导出/导入按 .jpg/.webp 归档）。
    """
    if getattr(image, "n_frames", 1) != 1:
        return False
    if media_type == "image/jpeg":
        if image.mode != "RGB":
            return False
    elif media_type == "image/webp":
        if not has_effective_alpha(image):
            return False
    else:
        return False
    if _has_extra_metadata(image):
        return False
    width, height = image.size
    if width * height > policy.max_pixels or max(width, height) > max_dimension:
        return False
    return len(data) <= policy.max_bytes


def verify_normalized(data, media_type, size, alpha):
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            if (image.size != size or MEDIA_TYPES.get(image.format) != media_type
                    or getattr(image, "n_frames", 1) != 1 or image.mode not in {"RGB", "RGBA"}
                    or (alpha and image.mode != "RGBA") or image.getexif() or image.info.get("icc_profile")):
                raise ValueError()
    except Exception:
        raise AttachmentError("Encoded image failed normalization verification", "ATTACHMENT_CORRUPT") from None
