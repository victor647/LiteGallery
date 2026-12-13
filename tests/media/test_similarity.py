from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from photo_manager.database import Catalog
from photo_manager.models import PhotoRecord
from photo_manager.similarity import (
    PairDecision,
    PairwiseReview,
    SimilarPhotoGroup,
    _raw_exposure_value,
    analyze_similar_photos,
)


def make_record(path: Path, captured_at: datetime | None = None) -> PhotoRecord:
    return PhotoRecord(
        path=path.resolve(),
        root=path.parent.resolve(),
        extension=path.suffix.lower(),
        size_bytes=path.stat().st_size if path.exists() else 1,
        modified_ns=path.stat().st_mtime_ns if path.exists() else 1,
        captured_at=captured_at,
    )


def fingerprint_records(tmp_path: Path, count: int) -> list[PhotoRecord]:
    return [
        PhotoRecord(
            path=(tmp_path / f"IMG_100{index}.jpg").resolve(),
            root=tmp_path.resolve(),
            extension=".jpg",
            size_bytes=1,
            modified_ns=1,
        )
        for index in range(count)
    ]


def test_analysis_groups_duplicates_and_ignores_different_photos(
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
        make_record(path, captured_at)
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

    # Without capture times a nearby filename sequence still groups duplicates.
    sequence = tmp_path / "DSC_5501.jpg"
    shutil.copyfile(first_path, sequence)
    shutil.copyfile(first_path, tmp_path / "DSC_5502.jpg")
    sequence_result = analyze_similar_photos(
        [
            make_record(tmp_path / "DSC_5501.jpg"),
            make_record(tmp_path / "DSC_5502.jpg"),
        ]
    )
    assert len(sequence_result.groups) == 1
    assert len(sequence_result.groups[0].records) == 2


def test_similarity_threshold_and_capture_gap_limit_groups(tmp_path: Path) -> None:
    records = fingerprint_records(tmp_path, 2)
    fingerprints = {
        records[0].path: "0000000000000000:100,100,100:-",
        records[1].path: "0000000000000001:100,100,100:-",
    }

    permissive = analyze_similar_photos(records, fingerprints, similarity_threshold=98)
    strict = analyze_similar_photos(records, fingerprints, similarity_threshold=99)
    assert len(permissive.groups) == 1
    assert strict.groups == ()

    start = datetime.fromisoformat("2025-03-12T09:00:00")
    timed = [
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
    timed_fingerprints = {
        record.path: "0000000000000000:100,100,100:-" for record in timed
    }
    gap_limited = analyze_similar_photos(
        timed,
        timed_fingerprints,
        max_capture_gap_seconds=120,
    )
    assert len(gap_limited.groups) == 1
    assert {record.path for record in gap_limited.groups[0].records} == {
        timed[0].path,
        timed[1].path,
    }

    known = PhotoRecord(
        path=(tmp_path / "IMG_2001.jpg").resolve(),
        root=tmp_path.resolve(),
        extension=".jpg",
        size_bytes=1,
        modified_ns=1,
        captured_at=start,
    )
    unknown = PhotoRecord(
        path=(tmp_path / "IMG_2002.jpg").resolve(),
        root=tmp_path.resolve(),
        extension=".jpg",
        size_bytes=1,
        modified_ns=1,
    )
    assert len(
        analyze_similar_photos(
            [known, unknown],
            {
                known.path: "0000000000000000:100,100,100:-",
                unknown.path: "0000000000000000:100,100,100:-",
            },
            max_capture_gap_seconds=1,
        ).groups
    ) == 1


def test_raw_exposure_brackets_are_not_grouped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_at = datetime.fromisoformat("2025-03-12T09:41:26")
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
    exposures = (-6.0, -5.666667, -5.333333)
    fingerprints = {
        record.path: f"0000000000000000:100,100,100:{exposure}"
        for record, exposure in zip(records, exposures, strict=True)
    }

    assert analyze_similar_photos(records, fingerprints).groups == ()
    assert len(
        analyze_similar_photos(
            records,
            {
                record.path: "0000000000000000:100,100,100:-6.000000"
                for record in records
            },
        ).groups
    ) == 1

    class FakeRaw:
        other = SimpleNamespace(iso_speed=100, shutter_speed=0.01, aperture=10)

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "photo_manager.similarity.rawpy.imread",
        lambda _path: FakeRaw(),
    )
    assert _raw_exposure_value(tmp_path / "capture.NEF") == pytest.approx(-6.643856)


def test_pairwise_review_walks_pairs_without_skipping_photos(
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

    decisions = (
        (PairDecision.KEEP_LEFT, ("A", "C")),
        (PairDecision.KEEP_RIGHT, ("B", "C")),
        (PairDecision.KEEP_BOTH, ("B", "C")),
        (PairDecision.DELETE_BOTH, ("C", "D")),
    )
    for decision, expected_pair in decisions:
        review = PairwiseReview((SimilarPhotoGroup(records),))
        first_pair = review.current_pair()
        assert first_pair is not None
        assert (first_pair.left.path.stem, first_pair.right.path.stem) == ("A", "B")
        review.decide(decision)
        next_pair = review.current_pair()
        assert next_pair is not None
        assert (next_pair.left.path.stem, next_pair.right.path.stem) == expected_pair

    # Repeated keep-left/keep-right decisions keep comparing the champion.
    review = PairwiseReview((SimilarPhotoGroup(records),))
    review.decide(PairDecision.KEEP_LEFT)
    review.decide(PairDecision.KEEP_RIGHT)
    next_pair = review.current_pair()
    assert next_pair is not None
    assert (next_pair.left.path.stem, next_pair.right.path.stem) == ("C", "D")

    # Deleting both photos moves on to the next group.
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


def test_fingerprint_cache_requires_matching_file_metadata(tmp_path: Path) -> None:
    image_path = tmp_path / "cached.jpg"
    image_path.write_bytes(b"image bytes")
    record = make_record(image_path)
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
