from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from photo_manager.database import Catalog
from photo_manager.models import (
    PHOTO_KIND,
    VIDEO_KIND,
    PhotoRecord,
    VideoExport,
    VideoSegment,
)
from photo_manager.scanner import scan_directory


def test_scan_classifies_videos_and_photos(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "photo.jpg").write_bytes(b"image")
    (root / "clip.MP4").write_bytes(b"video bytes")
    (root / "notes.txt").write_text("ignore", encoding="utf-8")

    result = scan_directory(root)
    records = {record.path.name: record for record in result.records}
    assert [record.path.name for record in result.records] == ["clip.MP4", "photo.jpg"]
    video = records["clip.MP4"]
    assert video.media_kind == VIDEO_KIND
    assert video.is_video and not video.is_photo
    assert (video.duration_ms, video.width, video.height) == (None, None, None)
    assert records["photo.jpg"].media_kind == PHOTO_KIND
    assert result.direct_video_count == 1
    assert result.total_bytes == len(b"image") + len(b"video bytes")

    photo_root = tmp_path / "photos"
    photo_root.mkdir()
    (photo_root / "one.CR3").write_bytes(b"raw")
    (photo_root / "two.png").write_bytes(b"png")
    photo_result = scan_directory(photo_root)
    assert all(record.media_kind == PHOTO_KIND for record in photo_result.records)
    assert photo_result.direct_video_count == 0


def test_video_records_round_trip_and_media_kind_filter(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "one.jpg").write_bytes(b"image")
    (root / "two.mp4").write_bytes(b"video")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(root, scan_directory(root).records)

    videos = catalog.photos(media_kind="video")
    photos = catalog.photos(media_kind="photo")
    assert [record.path.name for record in videos] == ["two.mp4"]
    assert [record.path.name for record in photos] == ["one.jpg"]
    assert len(catalog.photos()) == 2

    video_path = (root / "two.mp4").resolve()
    catalog.set_video_metadata(video_path, duration_ms=1000, width=640, height=480)
    stored = catalog.photo(video_path)
    assert stored is not None
    assert stored.media_kind == VIDEO_KIND
    assert (stored.duration_ms, stored.width, stored.height) == (1000, 640, 480)

    catalog.upsert_record(
        PhotoRecord(
            path=video_path,
            root=root.resolve(),
            extension=".mp4",
            size_bytes=11,
            modified_ns=2,
            media_kind=VIDEO_KIND,
            width=1280,
            height=720,
        )
    )
    stored = catalog.photo(video_path)
    assert stored is not None
    assert stored.duration_ms is None
    assert (stored.width, stored.height) == (1280, 720)


def test_rescan_reuses_probed_video_metadata_only_for_unchanged_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "media"
    root.mkdir()
    video_path = root / "clip.mp4"
    video_path.write_bytes(b"video")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    first = scan_directory(root)
    catalog.record_scan(first.root, first.records)
    captured_at = datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC)
    catalog.set_video_metadata(
        video_path.resolve(),
        duration_ms=4321,
        width=1920,
        height=1080,
        captured_at=captured_at,
    )

    rescan = scan_directory(root, known_records=catalog.photos())
    assert rescan.records[0].duration_ms == 4321
    assert rescan.records[0].width == 1920
    assert rescan.records[0].height == 1080
    assert rescan.records[0].captured_at == captured_at
    catalog.record_scan(rescan.root, rescan.records)
    stored = catalog.photo(video_path.resolve())
    assert stored is not None
    assert (stored.duration_ms, stored.width, stored.height) == (4321, 1920, 1080)

    video_path.write_bytes(b"changed video")
    changed = scan_directory(root, known_records=catalog.photos())
    assert changed.records[0].duration_ms is None
    assert changed.records[0].width is None
    assert changed.records[0].height is None
    assert changed.records[0].captured_at is None
    catalog.record_scan(changed.root, changed.records)
    stored = catalog.photo(video_path.resolve())
    assert stored is not None
    assert (stored.duration_ms, stored.width, stored.height) == (None, None, None)


def test_video_segments_round_trip_in_position_order(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    video_path = (tmp_path / "clip.mp4").resolve()
    output_path = (tmp_path / "clip_segment.jpg").resolve()

    stored = catalog.replace_video_segments(
        video_path,
        (
            VideoSegment(0, 1500, "开场"),
            VideoSegment(4000, 9000, "高潮", output_path=output_path),
        ),
    )
    assert [segment.label for segment in stored] == ["开场", "高潮"]
    assert [segment.segment_id for segment in stored] == sorted(
        segment.segment_id for segment in stored
    )
    segments = catalog.video_segments(video_path)
    assert [(segment.start_ms, segment.end_ms, segment.label) for segment in segments] == [
        (0, 1500, "开场"),
        (4000, 9000, "高潮"),
    ]
    assert segments[0].duration_ms == 1500
    assert segments[1].output_path == output_path

    replaced = catalog.replace_video_segments(
        video_path,
        [VideoSegment(9000, 9500, "结尾"), VideoSegment(100, 200)],
    )
    assert [segment.label for segment in replaced] == ["结尾", ""]
    assert [segment.start_ms for segment in catalog.video_segments(video_path)] == [9000, 100]
    assert replaced[0].segment_id > stored[1].segment_id

    second = (tmp_path / "second.mp4").resolve()
    third = (tmp_path / "third.mp4").resolve()
    catalog.replace_video_segments(second, [VideoSegment(0, 100)])
    assert catalog.video_segment_counts([video_path, second, third]) == {
        video_path: 2,
        second: 1,
        third: 0,
    }
    assert catalog.video_segment_counts([]) == {}
    catalog.replace_video_segments(video_path, [])
    assert catalog.video_segments(video_path) == []


def test_video_exports_round_trip_newest_first(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    video_path = (tmp_path / "clip.mp4").resolve()
    earlier = datetime(2025, 1, 1, 8, 0, tzinfo=UTC)
    later = datetime(2025, 1, 2, 9, 30, tzinfo=UTC)

    first_id = catalog.add_video_export(
        VideoExport(
            source=video_path,
            output_path=tmp_path / "old.mp4",
            start_ms=0,
            end_ms=1500,
            width=1280,
            height=720,
            created_at=earlier,
        )
    )
    second_id = catalog.add_video_export(
        VideoExport(
            source=video_path,
            output_path=tmp_path / "new.mp4",
            start_ms=1000,
            end_ms=4000,
            created_at=later,
        )
    )
    assert second_id > first_id
    exports = catalog.video_exports(video_path)
    assert [export.export_id for export in exports] == [second_id, first_id]
    assert exports[0].output_path == tmp_path / "new.mp4"
    assert exports[0].created_at == later
    assert exports[0].duration_ms == 3000
    assert (exports[1].width, exports[1].height) == (1280, 720)
    assert catalog.video_exports(tmp_path / "other.mp4") == []

    catalog.remove_photo(video_path)
    assert len(catalog.video_exports(video_path)) == 2


def test_legacy_catalog_gains_video_schema(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.executescript(
        """
        CREATE TABLE photos (
            path TEXT PRIMARY KEY COLLATE NOCASE,
            root TEXT NOT NULL,
            extension TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            modified_ns INTEGER NOT NULL,
            captured_at TEXT,
            importance TEXT NOT NULL DEFAULT 'unrated',
            lr_sync_state TEXT NOT NULL DEFAULT 'not_sent',
            exists_on_disk INTEGER NOT NULL DEFAULT 1,
            indexed_at TEXT NOT NULL
        );
        """
    )
    legacy_photo = tmp_path / "legacy.jpg"
    legacy_photo.write_bytes(b"image")
    connection.execute(
        """
        INSERT INTO photos(
            path, root, extension, size_bytes, modified_ns, importance, indexed_at
        ) VALUES (?, ?, '.jpg', 5, 1, 'important', 'legacy')
        """,
        (str(legacy_photo.resolve()), str(tmp_path.resolve())),
    )
    connection.commit()
    connection.close()

    catalog = Catalog(database_path)
    record = catalog.photo(legacy_photo.resolve())
    assert record is not None
    assert record.media_kind == PHOTO_KIND
    assert record.rating == 5
    assert (record.duration_ms, record.width, record.height) == (None, None, None)
    catalog.set_video_metadata(legacy_photo.resolve(), width=800, height=600)
    record = catalog.photo(legacy_photo.resolve())
    assert record is not None
    assert (record.width, record.height) == (800, 600)

    video_path = (tmp_path / "new.mp4").resolve()
    catalog.upsert_record(
        PhotoRecord(
            path=video_path,
            root=tmp_path.resolve(),
            extension=".mp4",
            size_bytes=10,
            modified_ns=1,
            media_kind=VIDEO_KIND,
        )
    )
    catalog.replace_video_segments(video_path, [VideoSegment(0, 500)])
    catalog.add_video_export(
        VideoExport(
            source=video_path,
            output_path=tmp_path / "clip.mp4",
            start_ms=0,
            end_ms=500,
        )
    )
    assert catalog.photos(media_kind=VIDEO_KIND)[0].media_kind == VIDEO_KIND
    assert catalog.video_segment_counts([video_path]) == {video_path: 1}
    assert len(catalog.video_exports(video_path)) == 1
