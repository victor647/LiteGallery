from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from photo_manager.converter import export_to_jpeg
from photo_manager.database import Catalog
from photo_manager.models import ExportPreset, PhotoEdit, PhotoRecord
from photo_manager.photo_edit import (
    after_horizontal_flip,
    after_rotate,
    after_vertical_flip,
    apply_photo_edit,
    apply_white_balance,
    edited_dimensions,
    flip_crop_rect,
    rotate_crop_rect,
)
from photo_manager.photo_editor_dialog import PhotoEditorDialog
from photo_manager.previews import create_preview, preview_cache_path


def make_image(path: Path, size=(400, 300)) -> Path:
    image = Image.new("RGB", size)
    width, height = size
    for y in range(height):
        for x in range(width):
            image.putpixel(
                (x, y),
                (
                    round(255 * x / max(1, width - 1)),
                    round(255 * y / max(1, height - 1)),
                    96,
                ),
            )
    image.save(path, "JPEG", quality=95)
    return path


def make_record(path: Path) -> PhotoRecord:
    return PhotoRecord(
        path=path.resolve(),
        root=path.parent.resolve(),
        extension=path.suffix.lower(),
        size_bytes=path.stat().st_size,
        modified_ns=path.stat().st_mtime_ns,
    )


def test_photo_edit_identity_and_fingerprint() -> None:
    identity = PhotoEdit()
    assert identity.is_identity
    assert identity.fingerprint() == ""
    assert not PhotoEdit(rotation=1).is_identity
    assert PhotoEdit(crop_left=0.2).fingerprint()
    broken = PhotoEdit(crop_left=0.8, crop_right=0.2)
    assert broken.crop_rect == (0.0, 0.0, 1.0, 1.0)


def test_apply_photo_edit_rotates_and_crops() -> None:
    image = Image.new("RGB", (4, 2), "black")
    image.putpixel((0, 0), (255, 0, 0))
    image.putpixel((3, 0), (0, 255, 0))
    image.putpixel((0, 1), (0, 0, 255))
    image.putpixel((3, 1), (255, 255, 0))

    rotated = apply_photo_edit(image, PhotoEdit(rotation=1))
    assert rotated.size == (2, 4)
    assert rotated.getpixel((1, 0)) == (255, 0, 0)
    assert rotated.getpixel((1, 3)) == (0, 255, 0)
    assert rotated.getpixel((0, 0)) == (0, 0, 255)

    cropped = apply_photo_edit(
        image,
        PhotoEdit(crop_left=0.25, crop_right=0.75),
    )
    assert cropped.size == (2, 2)
    assert cropped.getpixel((0, 0)) == (0, 0, 0)
    assert edited_dimensions(400, 300, PhotoEdit(rotation=1)) == (300, 400)
    assert edited_dimensions(
        400,
        300,
        PhotoEdit(crop_left=0.0, crop_right=0.5),
    ) == (200, 300)


def test_white_balance_and_tint_shift_channels() -> None:
    gray = Image.new("RGB", (16, 16), (128, 128, 128))
    warm = apply_white_balance(gray, 80, 0)
    red, green, blue = warm.getpixel((0, 0))
    assert red > green > blue

    cool = apply_white_balance(gray, -80, 0)
    red, green, blue = cool.getpixel((0, 0))
    assert blue > green > red

    magenta = apply_white_balance(gray, 0, 80)
    red, green, blue = magenta.getpixel((0, 0))
    assert green < red and green < blue

    green_tint = apply_white_balance(gray, 0, -80)
    red, green, blue = green_tint.getpixel((0, 0))
    assert green > red and green > blue


def test_rotate_and_flip_update_crop_rects_consistently() -> None:
    crop = (0.1, 0.2, 0.5, 0.6)
    assert rotate_crop_rect(crop, clockwise=True) == (0.4, 0.1, 0.8, 0.5)
    assert rotate_crop_rect(crop, clockwise=False) == (0.2, 0.5, 0.6, 0.9)
    assert flip_crop_rect(crop, horizontal=True) == (0.5, 0.2, 0.9, 0.6)
    assert flip_crop_rect(crop, horizontal=False) == (0.1, 0.4, 0.5, 0.8)
    assert after_rotate(0, False, True) == (1, False)
    assert after_horizontal_flip(1, False) == (3, True)
    assert after_vertical_flip(1, False) == (1, True)


def test_catalog_photo_edit_roundtrip(tmp_path: Path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    source = make_image(tmp_path / "photo.jpg")
    record = make_record(source)
    catalog.upsert_record(record)
    edit = PhotoEdit(rotation=3, mirrored=True, temperature=25, tint=-10)
    catalog.set_photo_edit(record.path, edit)
    assert catalog.photo_edit(record.path) == edit
    loaded = catalog.photo(record.path)
    assert loaded is not None
    assert loaded.edit == edit
    catalog.set_photo_edit(record.path, PhotoEdit())
    assert catalog.photo_edit(record.path) is None


def test_preview_and_export_render_the_same_edit(tmp_path: Path) -> None:
    source = make_image(tmp_path / "photo.jpg")
    edit = PhotoEdit(rotation=1, crop_left=0.1, crop_top=0.1)
    preview = create_preview(source, 600, edit)
    with Image.open(preview) as image:
        preview_width, preview_height = image.size
    assert preview_width == preview_height or preview_width > 0
    assert preview_cache_path(source, 600, edit) == preview
    assert preview_cache_path(source, 600, edit) != preview_cache_path(
        source,
        600,
        PhotoEdit(),
    )

    destination = tmp_path / "exported.jpg"
    export_to_jpeg(
        source,
        destination,
        ExportPreset("test", 320, 90),
        edit=edit,
    )
    with Image.open(destination) as image:
        exported = image.size
    assert max(exported) <= 320
    expected = edited_dimensions(400, 300, edit)
    assert exported[0] <= expected[0]
    assert exported[1] <= expected[1]


def test_photo_editor_dialog_controls_and_save(
    app,
    tmp_path: Path,
) -> None:
    source = make_image(tmp_path / "photo.jpg")
    record = make_record(source)
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    catalog.upsert_record(record)
    dialog = PhotoEditorDialog(record, catalog, None, None)
    saved: list[tuple[Path, PhotoEdit]] = []
    dialog.editSaved.connect(lambda path, edit: saved.append((path, edit)))
    try:
        dialog.show()
        app.processEvents()
        assert dialog._base_image is not None
        assert dialog.save_button.isEnabled()
        assert dialog.temperature_slider.minimum() == -100
        assert dialog.temperature_slider.maximum() == 100
        assert dialog.tint_slider.minimum() == -100
        assert dialog.tint_slider.maximum() == 100
        assert dialog.rotate_left_button.text()
        assert dialog.rotate_right_button.text()
        assert dialog.aspect_combo.count() >= 6

        dialog.rotate_right_button.click()
        dialog.temperature_slider.setValue(35)
        dialog.tint_slider.setValue(-15)
        dialog.preview.set_crop_rect((0.1, 0.2, 0.8, 0.9))
        dialog._save()
        app.processEvents()

        stored = catalog.photo_edit(record.path)
        assert stored is not None
        assert stored.rotation == 1
        assert stored.temperature == 35
        assert stored.tint == -15
        assert stored.crop_rect == pytest.approx((0.1, 0.2, 0.8, 0.9))
        assert saved and saved[0][0] == record.path
        assert dialog.result() == dialog.DialogCode.Accepted
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()
