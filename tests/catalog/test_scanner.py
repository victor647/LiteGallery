from __future__ import annotations

import os
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import rawpy
from PIL import Image

from photo_manager.cancellation import CancellationToken, OperationCancelled
from photo_manager.database import Catalog
from photo_manager.models import FolderStats
from photo_manager.scanner import (
    list_child_directories,
    read_capture_time,
    scan_directory,
    scan_folder_stats,
)


def test_scan_lists_only_current_media_and_child_folders(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    nested = root / "subfolder"
    nested.mkdir(parents=True)
    (root / "one.CR3").write_bytes(b"raw")
    (root / "clip.MP4").write_bytes(b"video")
    (root / "notes.txt").write_bytes(b"root notes")
    (nested / "two.psd").write_bytes(b"psd data")

    result = scan_directory(root)

    assert [record.path.name for record in result.records] == ["clip.MP4", "one.CR3"]
    assert result.records[0].is_video is True
    assert result.total_bytes == len(b"raw") + len(b"video")
    assert result.directories == (nested.resolve(),)
    assert list_child_directories(root) == (nested.resolve(),)
    assert result.root_stats == FolderStats(photo_count=1, video_count=1, total_bytes=len(b"raw") + len(b"video"))
    assert result.direct_video_count == 1
    assert result.direct_total_bytes == len(b"raw") + len(b"video") + len(b"root notes")

    # Stats can be skipped; the direct byte total is still known.
    direct = scan_directory(root, calculate_stats=False)
    assert direct.direct_total_bytes == result.direct_total_bytes
    assert direct.tree_total_bytes is None


def test_scan_computes_child_folder_stats_and_cached_values(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    child = root / "child"
    grandchild = child / "grandchild"
    grandchild.mkdir(parents=True)
    (child / "one.CR3").write_bytes(b"raw")
    (child / "two.psd").write_bytes(b"psd data")
    (child / "clip.MP4").write_bytes(b"video")
    (child / "clip.mov").write_bytes(b"clip")
    (grandchild / "three.jpg").write_bytes(b"nested")

    result = scan_directory(root)

    assert scan_folder_stats(child) == result.folder_stats[child]
    assert scan_folder_stats(child, recursive=False).photo_count == 2
    assert result.folder_stats[child].photo_count == 3
    assert result.folder_stats[child].video_count == 2
    assert result.computed_folder_stats[grandchild].photo_count == 1
    assert result.tree_total_bytes == result.folder_stats[child].total_bytes

    # Cached stats are used as-is when a cache callback is supplied.
    cached = FolderStats(photo_count=99, video_count=3, total_bytes=999999)
    cached_result = scan_directory(
        root,
        folder_stats_cache=lambda _directories: {child: cached},
        calculate_stats=False,
    )
    assert cached_result.folder_stats[child] == cached

    # Without calculation every derived stat stays empty.
    skipped = scan_directory(root, calculate_stats=False)
    assert skipped.records == ()
    assert skipped.folder_stats == {}
    assert skipped.computed_folder_stats == {}
    assert skipped.root_stats == FolderStats()
    assert skipped.direct_video_count == 0


def test_scan_reports_partial_total_when_a_subfolder_is_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    blocked = root / "blocked"
    blocked.mkdir()
    (root / "notes.txt").write_bytes(b"notes")
    original_scandir = os.scandir

    def scandir(path):
        if path == blocked:
            raise PermissionError("folder is not readable")
        return original_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)

    direct = scan_directory(root, calculate_stats=False)
    assert direct.direct_total_bytes == len(b"notes")
    assert not direct.errors

    result = scan_directory(root)
    assert result.tree_total_bytes == len(b"notes")
    assert len(result.errors) == 1
    assert str(blocked) in result.errors[0]


def test_scan_reads_capture_time_from_jpeg_and_raw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_path = tmp_path / "capture.jpg"
    image = Image.new("RGB", (8, 8), "white")
    exif = Image.Exif()
    exif[306] = "2024:05:14 17:29:00"
    image.save(image_path, exif=exif)
    expected = datetime(2024, 5, 14, 17, 29, 0)  # noqa: DTZ001 - EXIF has no timezone

    assert read_capture_time(image_path) == expected
    result = scan_directory(tmp_path)
    assert result.records[0].captured_at is None
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(result.root, result.records)
    catalog.set_capture_time(image_path.resolve(), expected)
    assert catalog.photos(root=tmp_path)[0].captured_at == expected

    class TimestampRaw:
        other = SimpleNamespace(
            timestamp=datetime(2025, 3, 12, 9, 41, 26)  # noqa: DTZ001
        )

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "photo_manager.scanner.rawpy.imread",
        lambda _path: TimestampRaw(),
    )
    assert read_capture_time(tmp_path / "capture.NEF") == datetime(  # noqa: DTZ001
        2025, 3, 12, 9, 41, 26
    )

    buffer = BytesIO()
    fallback = Image.new("RGB", (8, 8), "white")
    fallback_exif = Image.Exif()
    fallback_exif[36867] = "2025:03:12 09:41:26"
    fallback.save(buffer, format="JPEG", exif=fallback_exif)

    class ThumbnailRaw:
        other = SimpleNamespace(timestamp=datetime.fromisoformat("1970-01-01T00:00:00"))

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def extract_thumb(self):
            return SimpleNamespace(
                format=rawpy.ThumbFormat.JPEG,
                data=buffer.getvalue(),
            )

    monkeypatch.setattr(
        "photo_manager.scanner.rawpy.imread",
        lambda _path: ThumbnailRaw(),
    )
    assert read_capture_time(tmp_path / "capture.NEF") == datetime(  # noqa: DTZ001
        2025, 3, 12, 9, 41, 26
    )


def test_scan_reports_progress_and_honours_cancellation(tmp_path: Path) -> None:
    root = (tmp_path / "photos").resolve()
    child = (root / "child").resolve()
    grandchild = (child / "grandchild").resolve()
    grandchild.mkdir(parents=True)
    visited: list[Path] = []

    scan_directory(root, progress=visited.append)
    assert visited[0] == root
    assert set(visited) == {root, child, grandchild}

    token = CancellationToken()

    def cancel_on_root(path: Path) -> None:
        if path == root:
            token.cancel()

    with pytest.raises(OperationCancelled):
        scan_directory(
            root,
            calculate_stats=True,
            progress=cancel_on_root,
            token=token,
        )
