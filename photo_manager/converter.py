from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import rawpy
from PIL import Image, ImageOps
from psd_tools import PSDImage

from .models import ExportPreset, PhotoEdit
from .photo_edit import apply_photo_edit, edited_dimensions

RAW_EXTENSIONS = {".cr2", ".cr3", ".dng", ".nef"}
MIN_JPEG_QUALITY = 1
IMAGE_EXTENSIONS = {
    ".cr2",
    ".cr3",
    ".dng",
    ".jpg",
    ".jpeg",
    ".nef",
    ".png",
    ".psd",
    ".tif",
    ".tiff",
}


def _read_rgb(source: Path, preview_edge: int | None) -> Image.Image:
    suffix = source.suffix.lower()
    if suffix in RAW_EXTENSIONS:
        with rawpy.imread(str(source)) as raw:
            pixels = raw.postprocess(
                use_camera_wb=True,
                output_color=rawpy.ColorSpace.sRGB,
                output_bps=8,
            )
        return Image.fromarray(pixels)
    if suffix == ".psd":
        image = PSDImage.open(source).composite()
        if image is None:
            raise RuntimeError("PSD 没有可用于导出的合成图像。")
        return image

    with Image.open(source) as opened:
        if suffix in {".jpg", ".jpeg"} and preview_edge:
            opened.draft("RGB", (preview_edge, preview_edge))
        image = ImageOps.exif_transpose(opened)
        image.load()
        return image.copy()


def image_dimensions(
    source: Path,
    edit: PhotoEdit | None = None,
) -> tuple[int, int]:
    source = source.resolve()
    if source.suffix.lower() in RAW_EXTENSIONS:
        with rawpy.imread(str(source)) as raw:
            width, height = raw.sizes.width, raw.sizes.height
    elif source.suffix.lower() == ".psd":
        width, height = PSDImage.open(source).size
    else:
        with Image.open(source) as image:
            width, height = ImageOps.exif_transpose(image).size
    return edited_dimensions(width, height, edit)


def _save_jpeg(image: Image.Image, destination: Path, quality: int) -> None:
    image.save(destination, "JPEG", quality=quality, optimize=True)


def _copy_metadata(
    temporary: Path,
    exiftool_path: str,
    metadata_source: Path,
    reset_orientation: bool = False,
) -> None:
    executable = Path(exiftool_path)
    if not executable.is_file():
        raise FileNotFoundError(f"找不到 ExifTool：{executable}")
    command = [
        str(executable),
        "-TagsFromFile",
        str(metadata_source),
        "-all:all",
    ]
    if reset_orientation:
        # Pixels were already rotated, so keeping the source orientation tag
        # would rotate the exported file a second time in some viewers.
        command.append("-Orientation=1")
    command.extend(["-overwrite_original", str(temporary)])
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "ExifTool 执行失败。")


def _format_size_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024:
        return f"{max_bytes / (1024 * 1024):.1f} MB"
    return f"{max_bytes / 1024:.0f} KB"


def _size_limit_error(max_bytes: int) -> str:
    limit = _format_size_limit(max_bytes)
    return f"无法将 JPEG 压缩到 {limit} 以内；请放宽文件大小限制。"


def _fit_jpeg_to_size(
    image: Image.Image,
    temporary: Path,
    preset: ExportPreset,
    exiftool_path: str | None,
    metadata_source: Path,
    reset_orientation: bool = False,
) -> None:
    """Encode at the highest JPEG quality that fits the byte limit."""

    max_bytes = preset.max_bytes
    assert max_bytes is not None

    _save_jpeg(image, temporary, preset.quality)
    if exiftool_path:
        _copy_metadata(
            temporary,
            exiftool_path,
            metadata_source,
            reset_orientation,
        )
    if temporary.stat().st_size <= max_bytes:
        return

    low = MIN_JPEG_QUALITY
    high = preset.quality - 1
    best: int | None = None
    while low <= high:
        quality = (low + high) // 2
        _save_jpeg(image, temporary, quality)
        if temporary.stat().st_size <= max_bytes:
            best = quality
            low = quality + 1
        else:
            high = quality - 1
    if best is None:
        raise RuntimeError(_size_limit_error(max_bytes))

    # Metadata can add bytes, so re-check the final file and step the quality
    # down until the copied metadata still fits inside the limit.
    quality = best
    while quality >= MIN_JPEG_QUALITY:
        _save_jpeg(image, temporary, quality)
        if exiftool_path:
            _copy_metadata(
                temporary,
                exiftool_path,
                metadata_source,
                reset_orientation,
            )
        if temporary.stat().st_size <= max_bytes:
            return
        quality -= 1
    raise RuntimeError(_size_limit_error(max_bytes))


def export_to_jpeg(
    source: Path,
    destination: Path,
    preset: ExportPreset,
    exiftool_path: str | None = None,
    metadata_source: Path | None = None,
    edit: PhotoEdit | None = None,
) -> Path:
    source = source.resolve()
    destination = destination.resolve()
    preset.validate()
    if source.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ValueError(f"不支持的图片格式：{source.suffix}")
    if destination.exists():
        raise FileExistsError(f"目标文件已存在，不会覆盖：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.stem}.{uuid.uuid4().hex}.tmp.jpg"
    )

    try:
        edited = edit is not None and not edit.is_identity
        image = _read_rgb(source, None if edited else preset.max_edge)
        if edited:
            image = apply_photo_edit(image, edit)
        if preset.max_edge is not None:
            image.thumbnail(
                (preset.max_edge, preset.max_edge), Image.Resampling.LANCZOS
            )
        rendered_image = image.convert("RGB")
        if preset.max_bytes is None:
            _save_jpeg(rendered_image, temporary, preset.quality)
            if exiftool_path:
                _copy_metadata(
                    temporary,
                    exiftool_path,
                    (metadata_source or source).resolve(),
                    reset_orientation=edited,
                )
        else:
            _fit_jpeg_to_size(
                rendered_image,
                temporary,
                preset,
                exiftool_path,
                (metadata_source or source).resolve(),
                reset_orientation=edited,
            )

        with Image.open(temporary) as rendered:
            rendered.verify()
        with Image.open(temporary) as rendered:
            rendered.load()
            if preset.max_edge is not None and max(rendered.size) > preset.max_edge:
                raise RuntimeError("生成的 JPG 尺寸超过选定档位。")
        if (
            preset.max_bytes is not None
            and temporary.stat().st_size > preset.max_bytes
        ):
            raise RuntimeError("生成的 JPG 超过文件大小上限。")

        if destination.exists():
            raise FileExistsError(f"目标文件已存在，不会覆盖：{destination}")
        os.rename(temporary, destination)
        return destination
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def convert_raw(
    source: Path, preset: ExportPreset, exiftool_path: str | None = None
) -> Path:
    if source.suffix.lower() not in RAW_EXTENSIONS:
        raise ValueError(f"仅支持 RAW 文件：{source.suffix}")
    destination = source.with_name(f"{source.stem}_lowres.jpg")
    return export_to_jpeg(source, destination, preset, exiftool_path)
