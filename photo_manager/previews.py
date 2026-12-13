from __future__ import annotations

import hashlib
import os
import uuid
from io import BytesIO
from pathlib import Path

import rawpy
from PIL import Image, ImageOps
from psd_tools import PSDImage

from .converter import RAW_EXTENSIONS
from .models import PhotoEdit
from .paths import thumbnail_dir
from .photo_edit import apply_photo_edit


def preview_cache_path(
    source: Path,
    max_edge: int = 900,
    edit: PhotoEdit | None = None,
) -> Path:
    source = source.resolve()
    stat = source.stat()
    identity = f"{source}:{stat.st_size}:{stat.st_mtime_ns}:{max_edge}"
    edit_key = edit.fingerprint() if edit is not None else ""
    if edit_key:
        identity += f":{edit_key}"
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return thumbnail_dir() / f"{key}.jpg"


def create_preview(
    source: Path,
    max_edge: int = 900,
    edit: PhotoEdit | None = None,
) -> Path:
    source = source.resolve()
    target = preview_cache_path(source, max_edge, edit)
    if target.exists():
        return target

    suffix = source.suffix.lower()
    if suffix in RAW_EXTENSIONS:
        with rawpy.imread(str(source)) as raw:
            thumbnail = raw.extract_thumb()
        if thumbnail.format == rawpy.ThumbFormat.JPEG:
            image = Image.open(BytesIO(thumbnail.data))
            image.load()
        else:
            image = Image.fromarray(thumbnail.data)
    elif suffix == ".psd":
        image = PSDImage.open(source).composite()
        if image is None:
            raise RuntimeError("PSD 文件不含可用的合成预览。")
    else:
        image = Image.open(source)
        if suffix in {".jpg", ".jpeg"}:
            image.draft("RGB", (max_edge, max_edge))
        image = ImageOps.exif_transpose(image)
        image.load()

    image = apply_photo_edit(image, edit)
    image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    temporary = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.tmp.jpg")
    try:
        image.convert("RGB").save(
            temporary,
            "JPEG",
            quality=88,
            optimize=True,
        )
        os.replace(temporary, target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return target
