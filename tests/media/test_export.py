from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from photo_manager.converter import convert_raw, export_to_jpeg, image_dimensions
from photo_manager.database import Catalog
from photo_manager.export_workflow import ExportWorkflowMixin
from photo_manager.models import ExportPreset
from photo_manager.scanner import scan_directory


def write_noise_image(path: Path, size: tuple[int, int] = (320, 240)) -> None:
    Image.effect_noise(size, 100).convert("RGB").save(path)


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


def test_jpeg_export_resizes_and_honours_size_limits(tmp_path: Path) -> None:
    source = tmp_path / "large.png"
    Image.new("RGB", (1200, 600), "purple").save(source)

    resized = export_to_jpeg(source, tmp_path / "small.jpg", ExportPreset("Small", 400, 85))
    native = export_to_jpeg(source, tmp_path / "native.jpg", ExportPreset("Native", None, 90))
    with Image.open(resized) as image:
        assert image.size == (400, 200)
    with Image.open(native) as image:
        assert image.size == (1200, 600)

    noise = tmp_path / "noise.png"
    write_noise_image(noise)
    baseline = export_to_jpeg(
        noise,
        tmp_path / "baseline.jpg",
        ExportPreset("baseline", None, 90),
    )
    limited = export_to_jpeg(
        noise,
        tmp_path / "limited.jpg",
        ExportPreset("limited", None, 90, 20_000),
    )
    assert limited.stat().st_size <= 20_000
    assert limited.stat().st_size < baseline.stat().st_size
    assert image_dimensions(limited) == (320, 240)

    combined = export_to_jpeg(
        noise,
        tmp_path / "both.jpg",
        ExportPreset("both", 160, 90, 5_000),
    )
    assert max(image_dimensions(combined)) <= 160
    assert combined.stat().st_size <= 5_000


def test_jpeg_export_fails_on_impossible_limits_and_existing_target(
    tmp_path: Path,
) -> None:
    noise = tmp_path / "noise.png"
    write_noise_image(noise)
    destination = tmp_path / "impossible.jpg"
    with pytest.raises(RuntimeError, match="无法将 JPEG"):
        export_to_jpeg(
            noise,
            destination,
            ExportPreset("tiny", None, 90, 1024),
        )
    assert not destination.exists()

    raw = tmp_path / "photo.cr3"
    output = tmp_path / "photo_lowres.jpg"
    raw.write_bytes(b"raw source")
    output.write_bytes(b"existing jpeg")
    with pytest.raises(FileExistsError):
        convert_raw(raw, ExportPreset("Low", 2048, 85))
    assert raw.read_bytes() == b"raw source"
    assert output.read_bytes() == b"existing jpeg"


class ExportPlanHost(ExportWorkflowMixin):
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.settings = SimpleNamespace(value=lambda key, default=None: default)

    def is_busy(self, path: Path) -> bool:
        return False


def test_export_plan_recycles_only_when_reencoding_is_required(
    tmp_path: Path,
) -> None:
    source = tmp_path / "noise.jpg"
    write_noise_image(source)
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.record_scan(tmp_path, scan_directory(tmp_path).records)
    catalog.set_rating(source.resolve(), 1)
    host = ExportPlanHost(catalog)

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
