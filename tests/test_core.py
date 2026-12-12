from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import rawpy
from PIL import Image, ImageDraw

from photo_manager.cancellation import CancellationToken, OperationCancelled
from photo_manager.converter import convert_raw, export_to_jpeg, image_dimensions
from photo_manager.database import Catalog
from photo_manager.exposure import analyze_exposure
from photo_manager.export_workflow import ExportWorkflowMixin
from photo_manager.gallery import folder_stats_lines
from photo_manager.histogram import compute_histogram
from photo_manager.lightroom_bridge import LightroomBridge
from photo_manager.models import (
    ExportPreset,
    FolderStats,
    PhotoRecord,
    RatingExportLimit,
)
from photo_manager.scanner import (
    list_child_directories,
    read_capture_time,
    scan_directory,
    scan_folder_stats,
)
from photo_manager.similarity import (
    PairDecision,
    PairwiseReview,
    SimilarPhotoGroup,
    _raw_exposure_value,
    analyze_similar_photos,
)


def test_scan_only_current_folder_and_returns_child_folders(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    nested = root / "subfolder"
    nested.mkdir(parents=True)
    (root / "one.CR3").write_bytes(b"raw")
    (root / "clip.MP4").write_bytes(b"video")
    (nested / "two.psd").write_bytes(b"psd data")
    (nested / "notes.txt").write_text("ignore", encoding="utf-8")

    result = scan_directory(root)

    assert len(result.records) == 2
    assert result.total_bytes == len(b"raw") + len(b"video")
    assert result.records[0].extension == ".mp4"
    assert result.records[0].is_video is True
    assert result.records[1].extension == ".cr3"
    assert result.directories == (nested.resolve(),)
    assert result.root_stats.photo_count == 1
    assert result.root_stats.video_count == 1
    assert result.root_stats.total_bytes == len(b"raw") + len(b"video")
    assert result.direct_video_count == 1


def test_list_child_directories_does_not_scan_folder_contents(
    tmp_path: Path,
) -> None:
    child = tmp_path / "child"
    nested = child / "nested"
    nested.mkdir(parents=True)
    (tmp_path / "photo.jpg").write_bytes(b"image")

    assert list_child_directories(tmp_path) == (child.resolve(),)


def test_scan_reports_photo_count_and_size_for_child_folders(tmp_path: Path) -> None:
    root = tmp_path / "photos"
    child = root / "child"
    grandchild = child / "grandchild"
    grandchild.mkdir(parents=True)
    (child / "one.CR3").write_bytes(b"raw")
    (child / "two.psd").write_bytes(b"psd data")
    (child / "clip.MP4").write_bytes(b"video")
    (child / "clip.mov").write_bytes(b"clip")
    (child / "notes.txt").write_text("ignore", encoding="utf-8")
    (grandchild / "three.jpg").write_bytes(b"nested")

    result = scan_directory(root)

    assert scan_folder_stats(child) == result.folder_stats[child]
    assert scan_folder_stats(child, recursive=False).photo_count == 2
    assert result.folder_stats[child].photo_count == 3
    assert result.folder_stats[child].video_count == 2
    assert result.folder_stats[child].total_bytes == (
        len(b"raw")
        + len(b"psd data")
        + len(b"video")
        + len(b"clip")
        + len(b"nested")
    )
    assert result.computed_folder_stats[grandchild].photo_count == 1
    assert result.computed_folder_stats[child] == result.folder_stats[child]


def test_scan_reads_photo_capture_date_and_time(tmp_path: Path) -> None:
    image_path = tmp_path / "capture.jpg"
    image = Image.new("RGB", (8, 8), "white")
    exif = Image.Exif()
    exif[306] = "2024:05:14 17:29:00"
    image.save(image_path, exif=exif)

    result = scan_directory(tmp_path)
    captured_at = read_capture_time(image_path)
    expected = datetime(2024, 5, 14, 17, 29, 0)
    assert captured_at == expected
    assert result.records[0].captured_at is None
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(result.root, result.records)
    catalog.set_capture_time(image_path.resolve(), captured_at)
    assert catalog.photos(root=tmp_path)[0].captured_at == expected


def test_read_nef_capture_time_uses_rawpy_other_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = datetime.fromisoformat("2025-03-12T09:41:26")

    class FakeRaw:
        other = SimpleNamespace(timestamp=expected)

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "photo_manager.scanner.rawpy.imread", lambda _path: FakeRaw()
    )

    assert read_capture_time(tmp_path / "capture.NEF") == expected


def test_read_nef_capture_time_falls_back_to_embedded_jpeg_exif(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = "2025:03:12 09:41:26"
    buffer = BytesIO()
    image = Image.new("RGB", (8, 8), "white")
    exif = Image.Exif()
    exif[36867] = expected
    image.save(buffer, format="JPEG", exif=exif)

    class FakeRaw:
        other = SimpleNamespace(
            timestamp=datetime.fromisoformat("1970-01-01T00:00:00")
        )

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
        "photo_manager.scanner.rawpy.imread", lambda _path: FakeRaw()
    )

    assert read_capture_time(tmp_path / "capture.NEF") == datetime.fromisoformat(
        "2025-03-12T09:41:26"
    )


def test_raw_bracketed_exposures_are_not_grouped_as_similar(
    tmp_path: Path,
) -> None:
    captured_at = datetime.fromisoformat("2025-03-12T09:41:26")
    exposure_values = (-6.0, -5.666667, -5.333333)
    records = [
        PhotoRecord(
            path=(tmp_path / f"DSC_{index:04}.nef").resolve(),
            root=tmp_path.resolve(),
            extension=".nef",
            size_bytes=1,
            modified_ns=1,
            captured_at=captured_at,
        )
        for index in range(1, 4)
    ]
    fingerprints = {
        record.path: f"0000000000000000:100,100,100:{exposure_value}"
        for record, exposure_value in zip(records, exposure_values)
    }

    result = analyze_similar_photos(records, fingerprints)

    assert result.groups == ()
    assert len(
        analyze_similar_photos(
            records,
            {
                record.path: "0000000000000000:100,100,100:-6.000000"
                for record in records
            },
        ).groups
    ) == 1


def test_raw_exposure_value_uses_iso_shutter_and_aperture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRaw:
        other = SimpleNamespace(
            iso_speed=100,
            shutter_speed=0.01,
            aperture=10,
        )

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "photo_manager.similarity.rawpy.imread", lambda _path: FakeRaw()
    )

    assert _raw_exposure_value(tmp_path / "capture.NEF") == pytest.approx(-6.643856)


def test_catalog_preserves_labels_and_sync_state_after_rescan(
    tmp_path: Path,
) -> None:
    image = tmp_path / "image.nef"
    image.write_bytes(b"raw image")
    result = scan_directory(tmp_path)
    catalog = Catalog(tmp_path / "catalog.sqlite3")

    catalog.record_scan(result.root, result.records)
    catalog.set_importance(image.resolve(), "important")
    catalog.set_sync_state(image.resolve(), "synced")
    catalog.record_scan(result.root, result.records)

    record = catalog.photos()[0]
    assert record.importance == "important"
    assert record.lr_sync_state == "synced"


def test_similarity_analysis_groups_matching_photos_and_filters_different_images(
    tmp_path: Path,
) -> None:
    first_path = tmp_path / "IMG_0100.jpg"
    duplicate_path = tmp_path / "IMG_0101.jpg"
    different_path = tmp_path / "IMG_0102.jpg"
    image = Image.new("RGB", (128, 96), "#274b68")
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((24, 18, 92, 86), fill="#e5d2b0")
    drawing.rectangle((52, 45, 70, 96), fill="#8c5138")
    image.save(first_path)
    shutil.copyfile(first_path, duplicate_path)

    unrelated = Image.new("RGB", (128, 96))
    unrelated.putdata(
        [
            (column * 2, row * 2, (column + row) % 256)
            for row in range(96)
            for column in range(128)
        ]
    )
    unrelated.save(different_path)

    captured_at = datetime.fromisoformat("2025-01-01T12:00:00")
    records = [
        PhotoRecord(
            path=path.resolve(),
            root=tmp_path.resolve(),
            extension=".jpg",
            size_bytes=path.stat().st_size,
            modified_ns=path.stat().st_mtime_ns,
            captured_at=captured_at,
        )
        for path in (first_path, duplicate_path, different_path)
    ]

    result = analyze_similar_photos(records)

    assert len(result.groups) == 1
    assert {record.path for record in result.groups[0].records} == {
        first_path.resolve(),
        duplicate_path.resolve(),
    }
    assert result.failed_count == 0
    assert result.compared_count == 3


def test_similarity_analysis_uses_nearby_filename_sequence_without_capture_time(
    tmp_path: Path,
) -> None:
    first_path = tmp_path / "DSC_5501.jpg"
    second_path = tmp_path / "DSC_5502.jpg"
    Image.new("RGB", (48, 48), "#335577").save(first_path)
    shutil.copyfile(first_path, second_path)
    records = [
        PhotoRecord(
            path=path.resolve(),
            root=tmp_path.resolve(),
            extension=".jpg",
            size_bytes=path.stat().st_size,
            modified_ns=path.stat().st_mtime_ns,
        )
        for path in (first_path, second_path)
    ]

    result = analyze_similar_photos(records)

    assert len(result.groups) == 1
    assert len(result.groups[0].records) == 2


def test_similarity_threshold_gets_stricter_as_value_increases(
    tmp_path: Path,
) -> None:
    records = [
        PhotoRecord(
            path=(tmp_path / f"IMG_100{index}.jpg").resolve(),
            root=tmp_path.resolve(),
            extension=".jpg",
            size_bytes=1,
            modified_ns=1,
        )
        for index in (1, 2)
    ]
    fingerprints = {
        records[0].path: "0000000000000000:100,100,100:-",
        records[1].path: "0000000000000001:100,100,100:-",
    }

    permissive = analyze_similar_photos(
        records,
        fingerprints,
        similarity_threshold=98,
    )
    strict = analyze_similar_photos(
        records,
        fingerprints,
        similarity_threshold=99,
    )

    assert len(permissive.groups) == 1
    assert strict.groups == ()


def test_similar_group_enforces_maximum_capture_time_span(
    tmp_path: Path,
) -> None:
    start = datetime.fromisoformat("2025-03-12T09:00:00")
    records = [
        PhotoRecord(
            path=(tmp_path / f"IMG_20{index}.jpg").resolve(),
            root=tmp_path.resolve(),
            extension=".jpg",
            size_bytes=1,
            modified_ns=1,
            captured_at=start + timedelta(seconds=offset),
        )
        for index, offset in enumerate((0, 90, 180), start=1)
    ]
    fingerprints = {
        record.path: "0000000000000000:100,100,100:-" for record in records
    }

    result = analyze_similar_photos(
        records,
        fingerprints,
        max_capture_gap_seconds=120,
    )

    assert len(result.groups) == 1
    assert {record.path for record in result.groups[0].records} == {
        records[0].path,
        records[1].path,
    }


def test_maximum_capture_gap_allows_records_with_unknown_time(
    tmp_path: Path,
) -> None:
    first = PhotoRecord(
        path=(tmp_path / "IMG_2001.jpg").resolve(),
        root=tmp_path.resolve(),
        extension=".jpg",
        size_bytes=1,
        modified_ns=1,
        captured_at=datetime.fromisoformat("2025-03-12T09:00:00"),
    )
    unknown = PhotoRecord(
        path=(tmp_path / "IMG_2002.jpg").resolve(),
        root=tmp_path.resolve(),
        extension=".jpg",
        size_bytes=1,
        modified_ns=1,
    )
    fingerprints = {
        first.path: "0000000000000000:100,100,100:-",
        unknown.path: "0000000000000000:100,100,100:-",
    }

    result = analyze_similar_photos(
        [first, unknown],
        fingerprints,
        max_capture_gap_seconds=1,
    )

    assert len(result.groups) == 1


@pytest.mark.parametrize(
    ("decision", "expected_pair"),
    [
        (PairDecision.KEEP_LEFT, ("A", "C")),
        (PairDecision.KEEP_RIGHT, ("B", "C")),
        (PairDecision.KEEP_BOTH, ("B", "C")),
        (PairDecision.DELETE_BOTH, ("C", "D")),
    ],
)
def test_pairwise_review_advances_to_the_expected_pair(
    tmp_path: Path,
    decision: PairDecision,
    expected_pair: tuple[str, str],
) -> None:
    records = tuple(
        PhotoRecord(
            path=tmp_path / f"{name}.jpg",
            root=tmp_path,
            extension=".jpg",
            size_bytes=1,
            modified_ns=1,
        )
        for name in "ABCD"
    )
    review = PairwiseReview((SimilarPhotoGroup(records),))

    first_pair = review.current_pair()
    assert first_pair is not None
    assert (first_pair.left.path.stem, first_pair.right.path.stem) == ("A", "B")
    review.decide(decision)

    next_pair = review.current_pair()
    assert next_pair is not None
    assert (next_pair.left.path.stem, next_pair.right.path.stem) == expected_pair


def test_pairwise_review_starts_next_group_after_deleting_both(
    tmp_path: Path,
) -> None:
    groups = tuple(
        SimilarPhotoGroup(
            tuple(
                PhotoRecord(
                    path=tmp_path / f"{group}{name}.jpg",
                    root=tmp_path,
                    extension=".jpg",
                    size_bytes=1,
                    modified_ns=1,
                )
                for name in "AB"
            )
        )
        for group in ("first", "second")
    )
    review = PairwiseReview(groups)

    review.decide(PairDecision.DELETE_BOTH)
    next_pair = review.current_pair()

    assert next_pair is not None
    assert next_pair.group_number == 2
    assert next_pair.left.path.stem == "secondA"
    assert next_pair.right.path.stem == "secondB"


def test_pairwise_review_keeps_comparing_champion_without_skipping_photos(
    tmp_path: Path,
) -> None:
    records = tuple(
        PhotoRecord(
            path=tmp_path / f"{name}.jpg",
            root=tmp_path,
            extension=".jpg",
            size_bytes=1,
            modified_ns=1,
        )
        for name in "ABCD"
    )
    review = PairwiseReview((SimilarPhotoGroup(records),))
    review.decide(PairDecision.KEEP_LEFT)
    review.decide(PairDecision.KEEP_RIGHT)

    next_pair = review.current_pair()

    assert next_pair is not None
    assert (next_pair.left.path.stem, next_pair.right.path.stem) == ("C", "D")


def test_similarity_fingerprint_cache_requires_matching_file_metadata(
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "cached.jpg"
    image_path.write_bytes(b"image bytes")
    record = PhotoRecord(
        path=image_path.resolve(),
        root=tmp_path.resolve(),
        extension=".jpg",
        size_bytes=image_path.stat().st_size,
        modified_ns=image_path.stat().st_mtime_ns,
    )
    catalog = Catalog(tmp_path / "catalog.sqlite3")

    catalog.store_similarity_fingerprints([record], {record.path: "fingerprint"})

    assert catalog.cached_similarity_fingerprints([record]) == {
        record.path: "fingerprint"
    }
    changed_record = PhotoRecord(
        path=record.path,
        root=record.root,
        extension=record.extension,
        size_bytes=record.size_bytes + 1,
        modified_ns=record.modified_ns,
    )
    assert catalog.cached_similarity_fingerprints([changed_record]) == {}
    catalog.remove_photo(record.path)
    assert catalog.cached_similarity_fingerprints([record]) == {}


def test_catalog_stores_discovered_capture_times_without_overwriting_existing(
    tmp_path: Path,
) -> None:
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


def test_catalog_persists_rating_and_collection_state(tmp_path: Path) -> None:
    image = tmp_path / "score.cr3"
    image.write_bytes(b"raw")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)
    catalog.set_rating(image.resolve(), 4)
    catalog.set_collection_state(image.resolve(), "pending_processing")

    record = catalog.photo(image.resolve())
    assert record is not None
    assert record.rating == 4
    assert record.collection_state == "pending_processing"

    catalog.set_rating(image.resolve(), 0)
    record = catalog.photo(image.resolve())
    assert record is not None
    assert record.rating == 0


def test_legacy_importance_migrates_to_five_point_rating(tmp_path: Path) -> None:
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
    source = tmp_path / "important.jpg"
    source.write_bytes(b"image")
    connection.execute(
        """
        INSERT INTO photos(path, root, extension, size_bytes, modified_ns, importance, indexed_at)
        VALUES (?, ?, '.jpg', 5, 1, 'important', 'legacy')
        """,
        (str(source.resolve()), str(tmp_path.resolve())),
    )
    connection.commit()
    connection.close()

    record = Catalog(database_path).photo(source.resolve())

    assert record is not None
    assert record.rating == 5


def test_rating_export_limits_have_expected_defaults(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")

    assert catalog.rating_export_limits() == {
        1: RatingExportLimit(1280, None),
        2: RatingExportLimit(1920, None),
        3: RatingExportLimit(2560, None),
        4: RatingExportLimit(3840, None),
        5: RatingExportLimit(None, None),
    }
    catalog.set_rating_export_limit(4, 3000, 2 * 1024 * 1024)
    assert catalog.rating_export_limits()[4] == RatingExportLimit(
        3000,
        2 * 1024 * 1024,
    )
    catalog.set_rating_export_limit(3, None, 500_000)
    assert catalog.rating_export_limits()[3] == RatingExportLimit(
        None,
        500_000,
    )
    with pytest.raises(ValueError):
        catalog.set_rating_export_limit(1, None, None)
    catalog.set_rating_export_limit(5, None, None)


def test_legacy_rating_export_limits_gain_size_column(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy-rating.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        CREATE TABLE rating_exports (
            rating INTEGER PRIMARY KEY,
            max_edge INTEGER
        )
        """
    )
    connection.execute(
        "INSERT INTO rating_exports(rating, max_edge) VALUES (1, 1600)"
    )
    connection.commit()
    connection.close()

    limits = Catalog(database_path).rating_export_limits()

    assert limits[1] == RatingExportLimit(1600, None)
    assert limits[2] == RatingExportLimit(1920, None)


def test_rescan_marks_removed_files_missing_without_erasing_sync_metadata(
    tmp_path: Path,
) -> None:
    image = tmp_path / "image.cr2"
    image.write_bytes(b"raw image")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)
    catalog.set_sync_state(image.resolve(), "synced")

    image.unlink()
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)

    assert catalog.photos() == []
    assert catalog.photos(include_missing=True)[0].lr_sync_state == "synced"


def test_cached_folder_statistics_are_aggregated_in_sqlite(tmp_path: Path) -> None:
    (tmp_path / "one.jpg").write_bytes(b"one")
    (tmp_path / "two.psd").write_bytes(b"second")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)

    assert catalog.folder_stats(tmp_path) == (2, len(b"one") + len(b"second"))


def test_folder_stats_cache_round_trip_and_invalidation(tmp_path: Path) -> None:
    folder = (tmp_path / "folder").resolve()
    folder.mkdir()
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    stats = FolderStats(photo_count=4, video_count=2, total_bytes=12345)

    catalog.store_folder_stats({folder: stats})

    assert catalog.cached_folder_stats([folder]) == {folder: stats}
    with sqlite3.connect(catalog.database_path) as connection:
        connection.execute("UPDATE folder_stats_cache SET computed_at = 0")
    assert catalog.cached_folder_stats([folder]) == {}
    assert catalog.cached_folder_stats([folder], max_age_seconds=None) == {
        folder: stats
    }
    catalog.invalidate_folder_stats([folder])
    assert catalog.cached_folder_stats([folder]) == {}


def test_removing_photo_invalidates_folder_stats_for_ancestors(
    tmp_path: Path,
) -> None:
    folder = (tmp_path / "folder").resolve()
    folder.mkdir()
    photo = folder / "one.jpg"
    photo.write_bytes(b"image")
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(folder, scan_directory(folder).records)
    stats = FolderStats(photo_count=1, total_bytes=len(b"image"))
    catalog.store_folder_stats({folder: stats, tmp_path.resolve(): stats})

    catalog.remove_photo(photo.resolve())

    assert catalog.cached_folder_stats([folder, tmp_path.resolve()]) == {}


def test_scan_directory_uses_cached_folder_stats(tmp_path: Path) -> None:
    root = (tmp_path / "photos").resolve()
    child = (root / "child").resolve()
    child.mkdir(parents=True)
    (child / "one.jpg").write_bytes(b"image")
    cached = FolderStats(photo_count=99, video_count=3, total_bytes=999999)

    result = scan_directory(
        root,
        folder_stats_cache=lambda _directories: {child: cached},
        calculate_stats=False,
    )

    assert result.folder_stats[child] == cached


def test_scan_directory_can_skip_statistics_calculation(tmp_path: Path) -> None:
    root = (tmp_path / "photos").resolve()
    child = (root / "child").resolve()
    child.mkdir(parents=True)
    (root / "one.jpg").write_bytes(b"image")
    (root / "clip.mp4").write_bytes(b"video")
    (child / "two.jpg").write_bytes(b"child")

    result = scan_directory(root, calculate_stats=False)

    assert len(result.records) == 2
    assert [record.extension for record in result.records] == [".mp4", ".jpg"]
    assert result.records[0].is_video is True
    assert result.folder_stats == {}
    assert result.root_stats == FolderStats()
    assert result.computed_folder_stats == {}
    assert result.direct_video_count == 1


def test_scan_directory_reports_progress_for_traversed_folders(
    tmp_path: Path,
) -> None:
    root = (tmp_path / "photos").resolve()
    child = (root / "child").resolve()
    grandchild = (child / "grandchild").resolve()
    grandchild.mkdir(parents=True)
    visited: list[Path] = []

    scan_directory(root, progress=visited.append)

    assert root in visited
    assert child in visited
    assert grandchild in visited


def test_scan_directory_stops_when_cancelled(tmp_path: Path) -> None:
    root = (tmp_path / "photos").resolve()
    child = root / "child"
    child.mkdir(parents=True)
    (child / "one.jpg").write_bytes(b"image")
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


def test_folder_stats_lines_only_include_existing_media_types() -> None:
    assert folder_stats_lines(
        FolderStats(photo_count=12, video_count=3, total_bytes=2048)
    ) == ("照片 12", "视频 3", "2.0 KB")
    assert folder_stats_lines(
        FolderStats(photo_count=5, video_count=0, total_bytes=512)
    ) == ("照片 5", "512 B")
    assert folder_stats_lines(
        FolderStats(photo_count=0, video_count=2, total_bytes=1024)
    ) == ("视频 2", "1.0 KB")
    assert folder_stats_lines(FolderStats()) == ("空文件夹", "0 B")


def test_compute_histogram_returns_rgb_channels(tmp_path: Path) -> None:
    image_path = tmp_path / "histogram.png"
    image = Image.new("RGB", (4, 2))
    image.putdata(
        [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (255, 255, 255),
            (0, 0, 0),
            (128, 64, 32),
            (64, 128, 192),
            (10, 20, 30),
        ]
    )
    image.save(image_path)

    histogram = compute_histogram(image_path)

    assert len(histogram.red) == 256
    assert len(histogram.green) == 256
    assert len(histogram.blue) == 256
    assert sum(histogram.red) == 8
    assert sum(histogram.green) == 8
    assert sum(histogram.blue) == 8


def test_image_dimensions_reads_source_resolution(tmp_path: Path) -> None:
    image_path = tmp_path / "dimensions.jpg"
    Image.new("RGB", (40, 24), "white").save(image_path)

    assert image_dimensions(image_path) == (40, 24)


def test_lightroom_bridge_writes_request_and_reads_ack(
    tmp_path: Path,
) -> None:
    bridge = LightroomBridge(tmp_path / "bridge")
    photo = tmp_path / "photo.cr3"
    operation_id = bridge.enqueue("import", photo)
    request = json.loads(
        (tmp_path / "bridge" / "requests" / f"{operation_id}.json").read_text(
            encoding="utf-8"
        )
    )
    assert request["action"] == "import"
    assert request["path"] == str(photo.resolve())

    ack_path = tmp_path / "bridge" / "acks" / f"{operation_id}.json"
    ack_path.write_text(
        json.dumps({"operation_id": operation_id, "status": "success"}),
        encoding="utf-8",
    )
    acknowledgements = bridge.pending_acks()
    assert acknowledgements[0][1]["operation_id"] == operation_id
    bridge.acknowledge(acknowledgements[0][0])
    assert not ack_path.exists()


def test_lightroom_bridge_reuses_persisted_operation_id(tmp_path: Path) -> None:
    bridge = LightroomBridge(tmp_path / "bridge")
    photo = tmp_path / "photo.nef"

    first = bridge.enqueue("remove", photo, "stable-operation")
    second = bridge.enqueue("remove", photo, "stable-operation")

    assert first == second == "stable-operation"
    requests = list((tmp_path / "bridge" / "requests").glob("*.json"))
    assert len(requests) == 1


def test_lightroom_bridge_render_request_carries_staging_directory(
    tmp_path: Path,
) -> None:
    bridge = LightroomBridge(tmp_path / "bridge")
    photo = tmp_path / "photo.raw"
    render_directory = tmp_path / "bridge" / "renders" / "render-operation"
    operation_id = bridge.enqueue(
        "render", photo, "render-operation", render_directory
    )

    request = json.loads(
        (bridge.requests_dir / f"{operation_id}.json").read_text(encoding="utf-8")
    )
    assert request["action"] == "render"
    assert request["output_path"] == str(render_directory.resolve())


def test_export_preset_validation() -> None:
    ExportPreset("Web", 1600, 90).validate()
    with pytest.raises(ValueError):
        ExportPreset("Bad", 32, 90).validate()
    with pytest.raises(ValueError):
        ExportPreset("Bad", 1600, 101).validate()
    with pytest.raises(ValueError):
        ExportPreset("Bad", 1600, 90, 10).validate()
    ExportPreset("Native", None, 90).validate()
    ExportPreset("Size", None, 90, 1024).validate()


def _write_noise_image(path: Path, size: tuple[int, int] = (320, 240)) -> None:
    Image.effect_noise(size, 100).convert("RGB").save(path)


def test_export_size_limit_lowers_quality_without_resizing(
    tmp_path: Path,
) -> None:
    source = tmp_path / "noise.png"
    _write_noise_image(source)
    baseline = export_to_jpeg(
        source,
        tmp_path / "baseline.jpg",
        ExportPreset("baseline", None, 90),
    )

    limited = export_to_jpeg(
        source,
        tmp_path / "limited.jpg",
        ExportPreset("limited", None, 90, 20_000),
    )

    assert limited.stat().st_size <= 20_000
    assert limited.stat().st_size < baseline.stat().st_size
    assert image_dimensions(limited) == (320, 240)


def test_export_applies_edge_and_size_limits_together(tmp_path: Path) -> None:
    source = tmp_path / "noise.png"
    _write_noise_image(source)

    result = export_to_jpeg(
        source,
        tmp_path / "both.jpg",
        ExportPreset("both", 160, 90, 5_000),
    )

    assert max(image_dimensions(result)) <= 160
    assert result.stat().st_size <= 5_000


def test_export_fails_when_size_limit_cannot_be_met(tmp_path: Path) -> None:
    source = tmp_path / "noise.png"
    _write_noise_image(source)
    destination = tmp_path / "impossible.jpg"

    with pytest.raises(RuntimeError, match="无法将 JPEG"):
        export_to_jpeg(
            source,
            destination,
            ExportPreset("tiny", None, 90, 1024),
        )

    assert not destination.exists()


class _ExportPlanHost(ExportWorkflowMixin):
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.settings = SimpleNamespace(
            value=lambda key, default=None: default,
        )

    def is_busy(self, path: Path) -> bool:
        return False


def test_export_plan_recycles_jpg_only_after_resizing_or_recompressing(
    tmp_path: Path,
) -> None:
    source = tmp_path / "noise.jpg"
    _write_noise_image(source)
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)
    catalog.set_rating(source.resolve(), 1)
    host = _ExportPlanHost(catalog)

    catalog.set_rating_export_limit(1, 1280, 20_000)
    record = catalog.photo(source.resolve())
    assert record is not None
    plan, reason = host._build_export_plan(record)
    assert reason is None
    assert plan is not None
    assert plan.max_bytes == 20_000
    assert plan.recycle_source is True

    catalog.set_rating_export_limit(1, 1280, 100_000)
    record = catalog.photo(source.resolve())
    assert record is not None
    plan, reason = host._build_export_plan(record)
    assert plan is None
    assert reason is not None and "已符合" in reason


def test_histogram_endpoint_spikes_flag_exposure(tmp_path: Path) -> None:
    path = tmp_path / "clipped.png"
    image = Image.new("L", (100, 100), 128)
    values = [0] * 8 + [1] * 3 + [254] * 2 + [255] * 6
    image.putdata(values + [128] * (10000 - len(values)))
    image.save(path)

    result = analyze_exposure(path)

    assert result.underexposed
    assert result.overexposed


def test_export_jpeg_resizes_and_native_preset_preserves_dimensions(
    tmp_path: Path,
) -> None:
    from photo_manager.converter import export_to_jpeg

    source = tmp_path / "large.png"
    Image.new("RGB", (1200, 600), "purple").save(source)
    resized = export_to_jpeg(
        source,
        tmp_path / "small.jpg",
        ExportPreset("Small", 400, 85),
    )
    native = export_to_jpeg(
        source,
        tmp_path / "native.jpg",
        ExportPreset("Native", None, 90),
    )

    with Image.open(resized) as image:
        assert image.size == (400, 200)
    with Image.open(native) as image:
        assert image.size == (1200, 600)


def test_existing_jpg_is_never_overwritten(tmp_path: Path) -> None:
    raw = tmp_path / "photo.cr3"
    output = tmp_path / "photo_lowres.jpg"
    raw.write_bytes(b"raw source")
    output.write_bytes(b"existing jpeg")

    with pytest.raises(FileExistsError):
        convert_raw(raw, ExportPreset("Low", 2048, 85))

    assert raw.read_bytes() == b"raw source"
    assert output.read_bytes() == b"existing jpeg"
