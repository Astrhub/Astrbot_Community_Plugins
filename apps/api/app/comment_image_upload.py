"""Server-side comment image normalization: strict decode checks, EXIF handling, WebP output."""

from __future__ import annotations

import hashlib
import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

from .avatar_upload import MAX_AVATAR_SOURCE_BYTES, detect_avatar_source_format

MAX_COMMENT_IMAGE_BYTES = MAX_AVATAR_SOURCE_BYTES
# Bound worst-case pixel allocation to ~16 MP before decoding to prevent decompression bombs.
MAX_COMMENT_IMAGE_PIXELS = 16_000_000
MAX_COMMENT_IMAGE_EDGE = 2048
COMMENT_IMAGE_WEBP_QUALITY = 84
COMMENT_IMAGE_CONTENT_TYPE = "image/webp"


class CommentImageValidationError(Exception):
    """Raised when an uploaded comment image fails size, format, or decode checks."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class NormalizedCommentImage:
    content: bytes
    content_type: str
    size_bytes: int
    sha256: str
    width: int
    height: int


def normalize_comment_image(data: bytes) -> NormalizedCommentImage:
    """Validate, orient, resize to <= 2048px edge without cropping, strip EXIF, and encode WebP."""
    if not data:
        raise CommentImageValidationError("comment_image_empty", "图片文件为空", 400)
    if len(data) > MAX_COMMENT_IMAGE_BYTES:
        raise CommentImageValidationError("comment_image_too_large", "图片不能超过 5 MB", 413)
    source_format = detect_avatar_source_format(data)
    if source_format is None:
        raise CommentImageValidationError(
            "comment_image_format_unsupported",
            "仅支持 PNG、JPEG 或 WebP 图片",
            415,
        )

    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_COMMENT_IMAGE_PIXELS
    try:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                image = Image.open(io.BytesIO(data))
            if image.format is None:
                raise CommentImageValidationError(
                    "comment_image_decode_failed", "无法识别图片格式", 415
                )
            if image.format.lower() != source_format:
                raise CommentImageValidationError(
                    "comment_image_format_mismatch",
                    "图片内容与文件头不符",
                    415,
                )
            if image.width * image.height > MAX_COMMENT_IMAGE_PIXELS:
                raise CommentImageValidationError(
                    "comment_image_too_many_pixels",
                    "图片像素总量超过限制",
                    413,
                )
            image.load()
        except Image.DecompressionBombError as exc:
            raise CommentImageValidationError(
                "comment_image_too_many_pixels",
                "图片像素总量超过限制",
                413,
            ) from exc
        except CommentImageValidationError:
            raise
        except Exception as exc:
            raise CommentImageValidationError(
                "comment_image_decode_failed", "图片解码失败", 415
            ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit

    oriented = ImageOps.exif_transpose(image)
    if oriented.mode != "RGB":
        transparent = "A" in oriented.getbands() or "transparency" in oriented.info
        oriented = oriented.convert("RGBA" if transparent else "RGB")

    if max(oriented.size) > MAX_COMMENT_IMAGE_EDGE:
        oriented.thumbnail(
            (MAX_COMMENT_IMAGE_EDGE, MAX_COMMENT_IMAGE_EDGE),
            Image.Resampling.LANCZOS,
        )

    output = io.BytesIO()
    oriented.save(
        output,
        format="WEBP",
        quality=COMMENT_IMAGE_WEBP_QUALITY,
        method=4,
        lossless=False,
        exact=False,
    )
    content = output.getvalue()
    if not content.startswith(b"RIFF") or content[8:12] != b"WEBP":
        raise CommentImageValidationError("comment_image_encode_failed", "图片编码失败", 500)
    return NormalizedCommentImage(
        content=content,
        content_type=COMMENT_IMAGE_CONTENT_TYPE,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        width=oriented.width,
        height=oriented.height,
    )
