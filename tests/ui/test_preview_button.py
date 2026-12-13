from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from photo_manager import ui as ui_module
from photo_manager.database import Catalog
from photo_manager.gallery import RECORD_ROLE
from photo_manager.models import PhotoEdit, PhotoRecord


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


def build_window(app: QApplication, tmp_path: Path, monkeypatch) -> ui_module.MainWindow:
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
    monkeypatch.setattr(ui_module, "ffmpeg_available", lambda: True)
    window = ui_module.MainWindow()
    window.resize(1200, 800)
    window.show()
    window.schedule_visible_thumbnails = lambda *_args, **_kwargs: None
    return window


def populate(window, tmp_path: Path) -> dict[str, PhotoRecord]:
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


def test_preview_action_buttons_live_in_headers_and_track_selection(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        # Bottom preview + side preview + the video overlay panel.
        assert len(window.extract_clip_buttons) == 3
        assert all(button.isEnabled() is False for button in window.extract_clip_buttons)
        assert sorted(button.text() for button in window.extract_clip_buttons) == [
            "剪辑",
            "编辑",
            "编辑",
        ]
        heading_buttons = [
            button.text()
            for panel in window.findChildren(ui_module.QFrame)
            for button in panel.findChildren(ui_module.QPushButton)
        ]
        assert "视频剪辑" not in heading_buttons
        assert "剪辑" in heading_buttons

        records = populate(window, tmp_path)
        select(window, records["video"].path)
        assert all(button.isEnabled() for button in window.extract_clip_buttons)
        assert all(button.text() == "剪辑" for button in window.extract_clip_buttons)

        select(window, records["photo"].path)
        assert all(button.isEnabled() for button in window.extract_clip_buttons)
        assert all(button.text() == "编辑" for button in window.extract_clip_buttons)

        window.select_paths_in_zone(
            [records["photo"].path, records["video"].path],
            "retained",
        )
        window.retained_selection_changed()
        assert not any(button.isEnabled() for button in window.extract_clip_buttons)
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_extract_button_opens_editor_for_preview_video(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    created: dict[str, object] = {}

    class FakeDialog:
        def __init__(self, record, catalog, settings, pool, parent=None) -> None:
            created["record"] = record
            self.clipsExported = FakeSignal()
            self.sourceDeleted = FakeSignal()
            self.taskStarted = FakeSignal()
            self.taskProgress = FakeSignal()
            self.taskFinished = FakeSignal()
            self.finished = FakeSignal()

        def show(self) -> None:
            created["shown"] = True

        def raise_(self) -> None:
            return None

        def activateWindow(self) -> None:
            return None

        def isVisible(self) -> bool:
            return True

        def is_exporting(self) -> bool:
            return False

        def cancel_task(self) -> None:
            created["cancelled"] = True

        def deleteLater(self) -> None:
            return None

        def close(self) -> None:
            created["closed"] = True

    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path)
        monkeypatch.setattr(ui_module, "VideoEditorDialog", FakeDialog)
        select(window, records["video"].path)
        assert window.video_preview_player.hover_previews_enabled() is False
        pauses: list[int] = []
        window.video_preview_player.pause = lambda: pauses.append(1)
        window.extract_clip_buttons[0].click()
        assert created.get("shown") is True
        assert created["record"].path == records["video"].path
        assert window.video_editor is not None
        assert pauses == [1]
    finally:
        window.video_editor = None
        window.close()
        window.deleteLater()
        app.processEvents()


def test_video_selection_covers_pending_processing_zone(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path)
        assert window.right_stack.currentWidget() is window.pending_processing_panel
        assert window.preview_mode == "hidden"

        select(window, records["video"].path)
        assert window.right_stack.currentWidget() is window.video_preview_panel
        assert window.video_preview_player.has_source()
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


def test_main_window_video_task_bar_progress_and_cancel(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        assert window.video_task_bar.isHidden()

        window.video_task_started("导出视频片段")
        assert not window.video_task_bar.isHidden()

        window.video_task_progressed({"percent": 42, "text": "正在导出 1/2：片段01 42%"})
        assert window.video_task_progress.value() == 42
        assert "1/2" in window.video_task_label.text()

        window.video_task_finished("导出完成：成功 2 个")
        assert window.video_task_bar.isHidden()
        assert "导出完成" in window.status.text()

        cancelled: list[int] = []
        window.video_editor = SimpleNamespace(cancel_task=lambda: cancelled.append(1))
        window.cancel_video_task()
        assert cancelled == [1]
    finally:
        window.video_editor = None
        window.close()
        window.deleteLater()
        app.processEvents()


def test_preview_action_button_opens_photo_editor_for_photo(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    created: dict[str, object] = {}

    class FakePhotoDialog:
        def __init__(self, record, catalog, settings, pool, parent=None) -> None:
            self.record = record
            self.editSaved = FakeSignal()
            self.finished = FakeSignal()
            created["record"] = record

        def show(self) -> None:
            created["shown"] = True

        def raise_(self) -> None:
            return None

        def activateWindow(self) -> None:
            return None

        def isVisible(self) -> bool:
            return True

        def close(self) -> None:
            created["closed"] = True

        def deleteLater(self) -> None:
            return None

    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path)
        monkeypatch.setattr(ui_module, "PhotoEditorDialog", FakePhotoDialog)
        select(window, records["photo"].path)
        window.preview_action_buttons[0].click()
        assert created.get("shown") is True
        assert created["record"].path == records["photo"].path
        assert window.photo_editor is not None
    finally:
        window.photo_editor = None
        window.close()
        window.deleteLater()
        app.processEvents()


def test_saving_photo_edit_refreshes_item_and_thumbnail_cache(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    window = build_window(app, tmp_path, monkeypatch)
    try:
        records = populate(window, tmp_path)
        select(window, records["photo"].path)
        key = str(records["photo"].path).casefold()
        window.thumbnail_ready.add(key)
        window.thumbnail_cache[key] = object()
        window.photo_edit_saved(records["photo"].path, PhotoEdit(rotation=1))
        assert key not in window.thumbnail_cache
        assert key not in window.thumbnail_ready
        item = window.gallery_items[key]
        edited = item.data(RECORD_ROLE)
        assert edited.edit == PhotoEdit(rotation=1)
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
