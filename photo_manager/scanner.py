from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import datetime
from io import BytesIO
from pathlib import Path

import rawpy
from PIL import ExifTags, Image

from .cancellation import CancellationToken
from .models import PHOTO_KIND, VIDEO_KIND, FolderStats, PhotoRecord, ScanResult

PHOTO_EXTENSIONS = {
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
VIDEO_EXTENSIONS = {
    ".3gp",
    ".avi",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".mts",
    ".webm",
    ".wmv",
}
SUPPORTED_EXTENSIONS = PHOTO_EXTENSIONS
RAW_EXTENSIONS = {".cr2", ".cr3", ".dng", ".nef"}


def list_child_directories(root: Path) -> tuple[Path, ...]:
    root = root.expanduser().resolve()
    directories: list[Path] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path).resolve())
                except OSError:
                    continue
    except OSError:
        return ()
    directories.sort(key=lambda path: path.name.casefold())
    return tuple(directories)


def read_capture_time(path: Path) -> datetime | None:
    if path.suffix.lower() in RAW_EXTENSIONS:
        try:
            with rawpy.imread(str(path)) as raw:
                for attribute in ("other", "metadata"):
                    metadata = getattr(raw, attribute, None)
                    timestamp = getattr(metadata, "timestamp", None)
                    if isinstance(timestamp, datetime):
                        if timestamp.year > 1970:
                            return timestamp
                    elif isinstance(timestamp, (int, float)) and timestamp > 0:
                        return datetime.fromtimestamp(timestamp)

                thumbnail = raw.extract_thumb()
            if thumbnail.format == rawpy.ThumbFormat.JPEG:
                with Image.open(BytesIO(thumbnail.data)) as image:
                    return _read_exif_capture_time(image)
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            rawpy.LibRawError,
            Image.DecompressionBombError,
        ):
            return None
        return None

    try:
        with Image.open(path) as image:
            return _read_exif_capture_time(image)
    except (OSError, ValueError, TypeError):
        return None
    return None


def _read_exif_capture_time(image: Image.Image) -> datetime | None:
    exif = image.getexif()
    try:
        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
    except (KeyError, TypeError, ValueError):
        exif_ifd = {}
    for value in (
        exif_ifd.get(36867),
        exif_ifd.get(36868),
        exif.get(36867),
        exif.get(36868),
        exif.get(306),
    ):
        if not value:
            continue
        try:
            return datetime.strptime(str(value), "%Y:%m:%d %H:%M:%S")
        except ValueError:
            continue
    return None


def scan_folder_stats(
    folder: Path,
    recursive: bool = True,
    progress: Callable[[Path], None] | None = None,
    token: CancellationToken | None = None,
) -> FolderStats:
    photo_count = 0
    video_count = 0
    total_bytes = 0
    pending = [folder]
    while pending:
        current = pending.pop()
        if token is not None:
            token.check()
        if progress is not None:
            progress(current)
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if token is not None:
                        token.check()
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if recursive:
                                pending.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        suffix = Path(entry.name).suffix.lower()
                        if suffix in PHOTO_EXTENSIONS:
                            photo_count += 1
                        elif suffix in VIDEO_EXTENSIONS:
                            video_count += 1
                        else:
                            continue
                        total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return FolderStats(
        photo_count=photo_count,
        total_bytes=total_bytes,
        video_count=video_count,
    )


def scan_folder_tree_stats(
    folder: Path,
    progress: Callable[[Path], None] | None = None,
    token: CancellationToken | None = None,
    *,
    errors: list[str],
) -> tuple[dict[Path, FolderStats], FolderStats, int]:
    """Collect media stats and sum all regular files in the same traversal."""
    direct_stats: dict[Path, FolderStats] = {}
    children: dict[Path, list[Path]] = {}
    totals: dict[Path, FolderStats] = {}
    tree_total_bytes = 0
    stack: list[tuple[Path, bool]] = [(folder, False)]

    while stack:
        if token is not None:
            token.check()
        current, expanded = stack.pop()
        if not expanded:
            if progress is not None:
                progress(current)
            photo_count = 0
            video_count = 0
            total_bytes = 0
            subdirectories: list[Path] = []
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        if token is not None:
                            token.check()
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                subdirectories.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            size = entry.stat(follow_symlinks=False).st_size
                            tree_total_bytes += size
                            suffix = Path(entry.name).suffix.lower()
                            if suffix in PHOTO_EXTENSIONS:
                                photo_count += 1
                            elif suffix in VIDEO_EXTENSIONS:
                                video_count += 1
                            else:
                                continue
                            total_bytes += size
                        except OSError as error:
                            errors.append(f"{entry.path}: {error}")
            except OSError as error:
                errors.append(f"{current}: {error}")
            direct_stats[current] = FolderStats(
                photo_count=photo_count,
                total_bytes=total_bytes,
                video_count=video_count,
            )
            children[current] = subdirectories
            stack.append((current, True))
            for child in reversed(subdirectories):
                stack.append((child, False))
            continue

        total = direct_stats[current]
        for child in children[current]:
            child_total = totals.get(child)
            if child_total is None:
                continue
            total = FolderStats(
                photo_count=total.photo_count + child_total.photo_count,
                total_bytes=total.total_bytes + child_total.total_bytes,
                video_count=total.video_count + child_total.video_count,
            )
        totals[current] = total

    return totals, direct_stats.get(folder, FolderStats()), tree_total_bytes


def scan_directory(
    root: Path,
    known_records: tuple[PhotoRecord, ...] | list[PhotoRecord] = (),
    folder_stats_cache: (
        Callable[[tuple[Path, ...]], Mapping[Path, FolderStats]] | None
    ) = None,
    progress: Callable[[Path], None] | None = None,
    calculate_stats: bool = True,
    token: CancellationToken | None = None,
) -> ScanResult:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"目录不存在：{root}")
    if token is not None:
        token.check()

    records: list[PhotoRecord] = []
    directories: list[Path] = []
    errors: list[str] = []
    video_count = 0
    direct_total_bytes = 0
    known = {str(record.path).casefold(): record for record in known_records}

    if progress is not None:
        progress(root)
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if token is not None:
                    token.check()
                try:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path).resolve())
                    elif entry.is_file(follow_symlinks=False):
                        stat = entry.stat(follow_symlinks=False)
                        direct_total_bytes += stat.st_size
                        suffix = Path(entry.name).suffix.lower()
                        if suffix in VIDEO_EXTENSIONS:
                            media_kind = VIDEO_KIND
                        elif suffix in PHOTO_EXTENSIONS:
                            media_kind = PHOTO_KIND
                        else:
                            continue
                        path = Path(entry.path).resolve()
                        old_record = known.get(str(path).casefold())
                        unchanged = (
                            old_record is not None
                            and old_record.size_bytes == stat.st_size
                            and old_record.modified_ns == stat.st_mtime_ns
                        )
                        if media_kind == VIDEO_KIND:
                            video_count += 1
                        records.append(
                            PhotoRecord(
                                path=path,
                                root=root,
                                extension=path.suffix.lower(),
                                size_bytes=stat.st_size,
                                modified_ns=stat.st_mtime_ns,
                                captured_at=(
                                    old_record.captured_at
                                    if unchanged and old_record
                                    else None
                                ),
                                importance=old_record.importance if old_record else "unrated",
                                lr_sync_state=(
                                    old_record.lr_sync_state if old_record else "not_sent"
                                ),
                                rating=old_record.rating if old_record else 0,
                                collection_state=(
                                    old_record.collection_state if old_record else "retained"
                                ),
                                rendered_path=(
                                    old_record.rendered_path if unchanged and old_record else None
                                ),
                                exposure_issue=(
                                    old_record.exposure_issue if unchanged and old_record else None
                                ),
                                media_kind=media_kind,
                                duration_ms=(
                                    old_record.duration_ms
                                    if unchanged and old_record
                                    else None
                                ),
                                width=(
                                    old_record.width
                                    if unchanged and old_record
                                    else None
                                ),
                                height=(
                                    old_record.height
                                    if unchanged and old_record
                                    else None
                                ),
                            )
                        )
                except OSError as error:
                    errors.append(f"{entry.path}: {error}")
    except OSError as error:
        errors.append(f"{root}: {error}")

    records.sort(key=lambda record: record.path.name.casefold())
    directories.sort(key=lambda path: path.name.casefold())
    tree_total_bytes = None
    if calculate_stats:
        computed_folder_stats, root_stats, tree_total_bytes = scan_folder_tree_stats(
            root,
            progress=progress,
            token=token,
            errors=errors,
        )
        folder_stats = {
            directory: computed_folder_stats.get(directory, FolderStats())
            for directory in directories
        }
    else:
        cached_stats = (
            folder_stats_cache(tuple(directories)) if folder_stats_cache else {}
        )
        folder_stats = {
            directory: cached_stats[directory]
            for directory in directories
            if directory in cached_stats
        }
        computed_folder_stats = {}
        root_stats = FolderStats()
    return ScanResult(
        root=root,
        records=tuple(records),
        errors=tuple(dict.fromkeys(errors)),
        directories=tuple(directories),
        folder_stats=folder_stats,
        root_stats=root_stats,
        computed_folder_stats=computed_folder_stats,
        direct_video_count=video_count,
        tree_total_bytes=tree_total_bytes,
        direct_total_bytes=direct_total_bytes,
    )
