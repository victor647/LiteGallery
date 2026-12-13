from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from photo_manager.database import Catalog
from photo_manager.models import (
    PHOTO_KIND,
    VIDEO_KIND,
    FolderStats,
    PhotoRecord,
    RatingExportLimit,
    VideoExport,
    VideoSegment,
)
from photo_manager.scanner import scan_directory


def test_catalog_preserves_metadata_across_rescans_and_missing_files(
    tmp_path: Path,
) -> None:
    image = tmp_path / "image.nef"
    image.write_bytes(b"raw image")
    result = scan_directory(tmp_path)
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(result.root, result.records)
    catalog.set_importance(image.resolve(), "important")
    catalog.set_rating(image.resolve(), 4)
    catalog.set_collection_state(image.resolve(), "pending_processing")
    catalog.set_sync_state(image.resolve(), "synced")

    catalog.record_scan(
        result.root,
        scan_directory(result.root, known_records=catalog.photos()).records,
    )
    record = catalog.photos()[0]
    assert record.importance == "important"
    assert record.rating == 4
    assert record.collection_state == "pending_processing"
    assert record.lr_sync_state == "synced"

    # Removed files disappear from normal listings but keep their metadata.
    image.unlink()
    catalog.record_scan(result.root, scan_directory(result.root).records)
    assert catalog.photos() == []
    missing = catalog.photos(include_missing=True)[0]
    assert missing.lr_sync_state == "synced"
    assert missing.rating == 4


def test_catalog_stores_discovered_capture_times_once(tmp_path: Path) -> None:
    first_path = tmp_path / "first.jpg"
    second_path = tmp_path / "second.jpg"
    Image.new("RGB", (8, 8), "red").save(first_path)
    Image.new("RGB", (8, 8), "blue").save(second_path)
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)
    existing_time = datetime.fromisoformat("2024-01-01T10:00:00")
    discovered_time = datetime.fromisoformat("2024-01-02T10:00:00")
    catalog.set_capture_time(first_path.resolve(), existing_time)

    catalog.set_capture_times(
        {
            first_path.resolve(): discovered_time,
            second_path.resolve(): discovered_time,
        }
    )

    assert catalog.photo(first_path.resolve()).captured_at == existing_time
    assert catalog.photo(second_path.resolve()).captured_at == discovered_time


def test_rating_export_limits_defaults_and_legacy_migration(
    tmp_path: Path,
) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    assert catalog.rating_export_limits() == {
        1: RatingExportLimit(1280, None),
        2: RatingExportLimit(1920, None),
        3: RatingExportLimit(2560, None),
        4: RatingExportLimit(3840, None),
        5: RatingExportLimit(None, None),
    }

    catalog.set_rating_export_limit(4, 3000, 2 * 1024 * 1024)
    assert catalog.rating_export_limits()[4] == RatingExportLimit(3000, 2 * 1024 * 1024)
    catalog.set_rating_export_limit(3, None, 500_000)
    assert catalog.rating_export_limits()[3] == RatingExportLimit(None, 500_000)
    with pytest.raises(ValueError):
        catalog.set_rating_export_limit(1, None, None)
    catalog.set_rating_export_limit(5, None, None)

    legacy_path = tmp_path / "legacy-rating.sqlite3"
    connection = sqlite3.connect(legacy_path)
    connection.execute(
        "CREATE TABLE rating_exports (rating INTEGER PRIMARY KEY, max_edge INTEGER)"
    )
    connection.execute("INSERT INTO rating_exports(rating, max_edge) VALUES (1, 1600)")
    connection.commit()
    connection.close()

    limits = Catalog(legacy_path).rating_export_limits()
    assert limits[1] == RatingExportLimit(1600, None)
    assert limits[2] == RatingExportLimit(1920, None)


def test_folder_stats_cache_round_trip_and_invalidation(tmp_path: Path) -> None:
    folder = (tmp_path / "folder").resolve()
    folder.mkdir()
    photo = folder / "one.jpg"
    photo.write_bytes(b"image")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(folder, scan_directory(folder).records)
    stats = FolderStats(photo_count=1, total_bytes=len(b"image"))
    catalog.store_folder_stats({folder: stats, tmp_path.resolve(): stats})

    assert catalog.cached_folder_stats([folder]) == {folder: stats}
    with sqlite3.connect(catalog.database_path) as connection:
        connection.execute("UPDATE folder_stats_cache SET computed_at = 0")
    assert catalog.cached_folder_stats([folder]) == {}
    assert catalog.cached_folder_stats([folder], max_age_seconds=None) == {folder: stats}

    catalog.invalidate_folder_stats([folder])
    assert catalog.cached_folder_stats([folder]) == {}

    # Deleting a photo invalidates its folder and every ancestor.
    catalog.store_folder_stats({folder: stats, tmp_path.resolve(): stats})
    catalog.remove_photo(photo.resolve())
    assert catalog.cached_folder_stats([folder, tmp_path.resolve()]) == {}

    # SQLite can aggregate direct photo counts and sizes on demand.
    stats_root = tmp_path / "stats"
    stats_root.mkdir()
    (stats_root / "one.jpg").write_bytes(b"one")
    (stats_root / "two.psd").write_bytes(b"second")
    stats_catalog = Catalog(tmp_path / "stats.sqlite3")
    stats_catalog.record_scan(
        stats_root,
        scan_directory(stats_root).records,
    )
    assert stats_catalog.folder_stats(stats_root) == (2, len(b"one") + len(b"second"))


def test_scan_and_upsert_video_records(tmp_path: Path) -> None:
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
    assert video.extension == ".mp4"
    assert (video.duration_ms, video.width, video.height) == (None, None, None)
    assert records["photo.jpg"].media_kind == PHOTO_KIND
    assert result.direct_video_count == 1
    assert result.total_bytes == len(b"image") + len(b"video bytes")

    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(result.root, result.records)
    assert [record.path.name for record in catalog.photos(media_kind=VIDEO_KIND)] == ["clip.MP4"]
    assert [record.path.name for record in catalog.photos(media_kind=PHOTO_KIND)] == ["photo.jpg"]
    assert len(catalog.photos()) == 2

    video_path = records["clip.MP4"].path
    catalog.set_video_metadata(video_path, duration_ms=1000, width=640, height=480)
    stored = catalog.photo(video_path)
    assert stored is not None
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
    assert (
        rescan.records[0].duration_ms,
        rescan.records[0].width,
        rescan.records[0].height,
        rescan.records[0].captured_at,
    ) == (4321, 1920, 1080, captured_at)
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


def test_video_segments_round_trip_counts_and_removal(tmp_path: Path) -> None:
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
    assert catalog.video_segment_counts([video_path, second, third]) == {
        video_path: 2,
        second: 0,
        third: 0,
    }
    assert catalog.video_segment_counts([]) == {}

    catalog.replace_video_segments(second, [VideoSegment(0, 100)])
    assert catalog.video_segment_counts([second]) == {second: 1}
    catalog.remove_photo(video_path)
    assert catalog.video_segments(video_path) == []
    assert catalog.video_segment_counts([video_path]) == {video_path: 0}


def test_video_export_history_is_newest_first_and_survives_removal(
    tmp_path: Path,
) -> None:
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


def test_legacy_catalog_gains_rating_and_video_schema(tmp_path: Path) -> None:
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
