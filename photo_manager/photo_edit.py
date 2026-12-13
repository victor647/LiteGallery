"""Pure image operations for the non-destructive photo editor.

The dialog and the preview pipeline share these helpers so that the pixels the
user sees while editing match what previews and exports produce later.
"""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageOps

from .models import PhotoEdit

CropRect = tuple[float, float, float, float]


def orient_image(image: Image.Image, edit: PhotoEdit | None) -> Image.Image:
    """Apply only the mirror/rotation part of an edit."""

    if edit is None or (edit.rotation == 0 and not edit.mirrored):
        return image
    oriented = image
    if edit.mirrored:
        oriented = ImageOps.mirror(oriented)
    if edit.rotation:
        oriented = oriented.rotate(
            -90 * edit.rotation,
            expand=True,
        )
    return oriented


def crop_image(image: Image.Image, edit: PhotoEdit | None) -> Image.Image:
    """Crop with the normalized rectangle stored on the edit."""

    if edit is None:
        return image
    width, height = image.size
    left, top, right, bottom = crop_pixel_box(width, height, edit.crop_rect)
    if left == 0 and top == 0 and right == width and bottom == height:
        return image
    return image.crop((left, top, right, bottom))


def crop_pixel_box(
    width: int,
    height: int,
    rect: CropRect,
) -> tuple[int, int, int, int]:
    """Turn a normalized crop rectangle into clamped integer pixels."""

    left, top, right, bottom = rect
    x0 = max(0, min(width - 1, round(left * width)))
    y0 = max(0, min(height - 1, round(top * height)))
    x1 = max(x0 + 1, min(width, round(right * width)))
    y1 = max(y0 + 1, min(height, round(bottom * height)))
    return x0, y0, x1, y1


def apply_white_balance(
    image: Image.Image,
    temperature: float,
    tint: float,
) -> Image.Image:
    """Warm/cool the image and shift its green-magenta balance.

    ``temperature`` and ``tint`` are relative -100..100 controls.  The channel
    gains are normalized by their luminance so a neutral gray keeps roughly the
    same brightness while its color shifts.
    """

    if abs(temperature) < 0.01 and abs(tint) < 0.01:
        return image
    warmth = max(-1.0, min(1.0, temperature / 100.0))
    green_magenta = max(-1.0, min(1.0, tint / 100.0))
    red_gain = 1.0 + 0.45 * warmth + 0.15 * green_magenta
    green_gain = 1.0 - 0.35 * green_magenta
    blue_gain = 1.0 - 0.45 * warmth + 0.15 * green_magenta
    luminance = 0.2126 * red_gain + 0.7152 * green_gain + 0.0722 * blue_gain
    if luminance > 1e-4:
        red_gain /= luminance
        green_gain /= luminance
        blue_gain /= luminance
    pixels = np.asarray(image.convert("RGB"), dtype=np.float32) / 255.0
    pixels[..., 0] *= red_gain
    pixels[..., 1] *= green_gain
    pixels[..., 2] *= blue_gain
    np.clip(pixels, 0.0, 1.0, out=pixels)
    return Image.fromarray(
        (pixels * 255.0 + 0.5).astype(np.uint8),
        "RGB",
    )


def apply_photo_edit(
    image: Image.Image,
    edit: PhotoEdit | None,
) -> Image.Image:
    """Render an edit: orient, crop, then color balance."""

    if edit is None or edit.is_identity:
        return image
    rendered = orient_image(image, edit)
    rendered = crop_image(rendered, edit)
    return apply_white_balance(
        rendered,
        edit.temperature,
        edit.tint,
    )


def edited_dimensions(
    width: int,
    height: int,
    edit: PhotoEdit | None,
) -> tuple[int, int]:
    if edit is None:
        return width, height
    if edit.rotation % 2:
        width, height = height, width
    x0, y0, x1, y1 = crop_pixel_box(width, height, edit.crop_rect)
    return max(1, x1 - x0), max(1, y1 - y0)


def rotate_crop_rect(rect: CropRect, clockwise: bool = True) -> CropRect:
    """Move a normalized crop rectangle through a quarter turn."""

    left, top, right, bottom = rect
    if clockwise:
        return (1.0 - bottom, left, 1.0 - top, right)
    return (top, 1.0 - right, bottom, 1.0 - left)


def flip_crop_rect(rect: CropRect, horizontal: bool) -> CropRect:
    left, top, right, bottom = rect
    if horizontal:
        return (1.0 - right, top, 1.0 - left, bottom)
    return (left, 1.0 - bottom, right, 1.0 - top)


def after_rotate(
    rotation: int,
    mirrored: bool,
    clockwise: bool,
) -> tuple[int, bool]:
    """State after rotating the current output."""

    step = 1 if clockwise else -1
    return (rotation + step) % 4, mirrored


def after_horizontal_flip(
    rotation: int,
    mirrored: bool,
) -> tuple[int, bool]:
    """State after mirroring the current output horizontally."""

    return (-rotation) % 4, not mirrored


def after_vertical_flip(
    rotation: int,
    mirrored: bool,
) -> tuple[int, bool]:
    """State after mirroring the current output vertically."""

    return (2 - rotation) % 4, not mirrored
