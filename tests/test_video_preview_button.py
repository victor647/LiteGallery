from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from photo_manager import ui as ui_module
from photo_manager.database import Catalog
from photo_manager.models import PhotoRecord


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeSignal:
    def connect(self, *_args, **_kwargs) -> None:
        return None

    def emit(self, *_args, **_kwargs) -> None:
        return None


class FakeBridge:
    def __init__(self, root: Path) -> None:
        self.root = root / "bridge"
        self.root.mkdir(parents=True, exist_ok=True)

    def pending_acks(self):
        return []

    def acknowledge(self, _path) -> None:
        return None

    def enqueue(self, *_args, **_kwargs) -> None:
        return None


def make_record(path: Path, media_kind: str) -> PhotoRecord:
    path.write_bytes(b"x")
    stat = path.stat()
    return PhotoRecord(
        path=path.resolve(),
        root=path.parent.resolve(),
        extension=path.suffix.lower(),
        size_bytes=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        media_kind=media_kind,
        duration_ms=8_000 if media_kind == "video" else None,
        width=960 if media_kind == "video" else 800,
        height=540 if media_kind == "video" else 600,
    )


def build_window(app, tmp_path: Path, monkeypatch) -> ui_module.MainWindow:
    monkeypatch.setattr(
        ui_module,
        "Catalog",
        lambda: Catalog(tmp_path / "catalog.sqlite3"),
    )
    monkeypatch.setattr(
        ui_module,
        "LightroomBridge",
        lambda: FakeBridge(tmp_path),
    )
    monkeypatch.setattr(
        ui_module,
        "QSettings",
        lambda *_args, **_kwargs: QSettings(
            str(tmp_path / "settings.ini"),
            QSettings.Format.IniFormat,
        ),
    )
    window = ui_module.MainWindow()
    window.resize(1200, 800)
    window.show()
    # Keep the test free of background thumbnail workers for fake media files.
    window.schedule_visible_thumbnails = lambda *_args, **_kwargs: None
    return window


def populate(window, tmp_path: Path, monkeypatch) -> dict[str, PhotoRecord]:
    media = tmp_path / "media"
    media.mkdir(exist_ok=True)
    photo_path = media / "photo.jpg"
    Image.new("RGB", (400, 300), (40, 90, 160)).save(photo_path, "JPEG")
    photo = PhotoRecord(
        path=photo_path.resolve(),
        root=media.resolve(),
        extension=".jpg",
        size_bytes=photo_path.stat().st_size,
        modified_ns=photo_path.stat().st_mtime_ns,
    )
    video = make_record(media / "clip.mp4", "video")
    window.catalog.upsert_record(photo)
    window.catalog.upsert_record(video)
    window.populate_gallery((), [photo, video], {})
    return {"photo": photo, "video": video}


def select(window, path: Path) -> None:
    window.select_in_zone(path, "retained")
    window.retained_selection_changed()
    QTest.qWait(30)


def test_extract_button_lives_in_preview_header_and_renamed(
    app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        # Bottom preview + side preview + the video overlay panel.
        assert len(window.extract_clip_buttons) == 3
        for button in window.extract_clip_buttons:
            assert button.text() == "提取精彩片段"
            assert button.isEnabled() is False
        # The old work-area heading button is gone.
        heading_buttons = [
            button.text()
            for panel in window.findChildren(ui_module.QFrame)
            for button in panel.findChildren(ui_module.QPushButton)
        ]
        assert "视频剪辑" not in heading_buttons
        assert "提取精彩片段" in heading_buttons
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_extract_button_enables_only_for_single_video(
    app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path, monkeypatch)
        select(window, records["video"].path)
        assert all(button.isEnabled() for button in window.extract_clip_buttons)

        select(window, records["photo"].path)
        assert not any(
            button.isEnabled() for button in window.extract_clip_buttons
        )

        window.select_paths_in_zone(
            [records["photo"].path, records["video"].path],
            "retained",
        )
        window.retained_selection_changed()
        assert not any(
            button.isEnabled() for button in window.extract_clip_buttons
        )
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_extract_button_opens_editor_for_preview_video(
    app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    created: dict[str, object] = {}

    class FakeDialog:
        def __init__(self, record, catalog, settings, pool, parent=None) -> None:
            created["record"] = record
            self.clipsExported = FakeSignal()
            self.sourceDeleted = FakeSignal()

        def exec(self) -> int:
            created["exec"] = True
            return 0

    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path, monkeypatch)
        monkeypatch.setattr(ui_module, "VideoEditorDialog", FakeDialog)
        select(window, records["video"].path)
        window.extract_clip_buttons[0].click()
        assert created.get("exec") is True
        assert created["record"].path == records["video"].path
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()

def test_video_selection_covers_pending_processing_zone(
    app,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path, monkeypatch)
        assert window.right_stack.currentWidget() is window.pending_processing_panel
        assert window.preview_mode == "hidden"

        select(window, records["video"].path)
        assert window.right_stack.currentWidget() is window.video_preview_panel
        assert window.video_preview_player.has_source()
        # No extra preview area is added to the main layout for videos.
        assert window.preview_mode == "hidden"
        assert window.side_preview_panel.isVisible() is False

        select(window, records["photo"].path)
        assert window.right_stack.currentWidget() is window.pending_processing_panel
        assert not window.video_preview_player.has_source()

        select(window, records["video"].path)
        assert window.right_stack.currentWidget() is window.video_preview_panel
        assert window.video_preview_player.has_source()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
