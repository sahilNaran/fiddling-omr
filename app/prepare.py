# SPDX-License-Identifier: AGPL-3.0-or-later
"""Checks uploads cheaply in the web process and prepares pages in the worker."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

# The upload check rejects anything over its own limit first, with a clear message.
Image.MAX_IMAGE_PIXELS = 200_000_000

ACCEPTED_FORMATS = {"JPEG": "jpg", "PNG": "png"}


class UploadProblem(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_upload(data: bytes, page: int, max_pixels: int) -> str:
    """Reads only the header. Returns the file extension to store the page under."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            width, height = im.size
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise UploadProblem(
            "unsupported_image", f"Page {page} isn't a JPEG or PNG image that can be opened."
        ) from e
    if fmt not in ACCEPTED_FORMATS:
        raise UploadProblem(
            "unsupported_image", f"Page {page} is {fmt}, and only JPEG and PNG are accepted."
        )
    if width * height > max_pixels:
        raise UploadProblem(
            "image_too_large",
            f"Page {page} is {width}x{height} pixels, more than the {max_pixels} allowed.",
        )
    if min(width, height) < 300:
        raise UploadProblem(
            "image_too_small", f"Page {page} is {width}x{height} pixels, too small to read."
        )
    return ACCEPTED_FORMATS[fmt]


def prepare_page(source: Path, target: Path, max_side: int) -> None:
    """Applies the EXIF orientation, drops all metadata, and downscales very large photos.

    Writes a PNG, so there's no second round of JPEG loss. The caller deletes the source.
    max_side 0 keeps the full size.
    """
    with Image.open(source) as original:
        if max_side and original.format == "JPEG":
            # Decode a large JPEG at a reduced scale, never below max_side.
            original.draft("RGB", (max_side, max_side))
        im = ImageOps.exif_transpose(original).convert("RGB")
    if max_side and max(im.size) > max_side:
        scale = max_side / max(im.size)
        im = im.resize((round(im.width * scale), round(im.height * scale)), Image.Resampling.LANCZOS)
    im.save(target, format="PNG", compress_level=1)
