from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect, QSettings, QSize, Qt
from PySide6.QtGui import (
    QFontMetrics,
    QPainter,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import QApplication, QPushButton, QStyleOptionViewItem

from photo_manager import ui
from photo_manager.gallery import (
    DEFAULT_GALLERY_SORT,
    DIRECTORY_ROLE,
    PATH_ROLE,
    RECORD_ROLE,
    PhotoCardDelegate,
    ZoneFilterProxyModel,
    folder_stats_lines,
)
from photo_manager.models import FolderStats, PhotoRecord


class TextRecorder(QPainter):
    def __init__(self, canvas: QPixmap) -> None:
        super().__init__(canvas)
        self.rows: list[tuple[QRect, str, int, QFontMetrics]] = []

    def drawText(self, rect: QRect, flags: Qt.AlignmentFlag, text: str) -> None:
        self.rows.append((QRect(rect), text, self.font().pointSize(), self.fontMetrics()))
        super().drawText(rect, flags, text)


def make_record(path: Path, kind: str = "photo", state: str = "retained") -> PhotoRecord:
    return PhotoRecord(
        path=path,
        root=path.parent,
        extension=path.suffix.lower(),
        size_bytes=len(kind),
        modified_ns=1,
        collection_state=state,
        media_kind=kind,
    )


def add_record_item(
    model: QStandardItemModel,
    record: PhotoRecord,
) -> QStandardItem:
    item = QStandardItem(record.path.name)
    item.setData(str(record.path), PATH_ROLE)
    item.setData(False, DIRECTORY_ROLE)
    item.setData(record, RECORD_ROLE)
    model.appendRow(item)
    return item


def build_model(tmp_path: Path) -> QStandardItemModel:
    model = QStandardItemModel()
    folder_item = QStandardItem("subfolder")
    folder_item.setData(str(tmp_path / "subfolder"), PATH_ROLE)
    folder_item.setData(True, DIRECTORY_ROLE)
    model.appendRow(folder_item)
    add_record_item(model, make_record(tmp_path / "photo.jpg"))
    add_record_item(model, make_record(tmp_path / "clip.mp4", "video"))
    add_record_item(model, make_record(tmp_path / "staged.jpg", "photo", "pending_delete"))
    add_record_item(model, make_record(tmp_path / "staged.mp4", "video", "pending_delete"))
    return model


def make_proxy(model: QStandardItemModel, zone: str = "retained") -> ZoneFilterProxyModel:
    proxy = ZoneFilterProxyModel(zone)
    proxy.setSourceModel(model)
    proxy.setFilterKeyColumn(0)
    proxy.setFilterCaseSensitivity(proxy.filterCaseSensitivity())
    return proxy


def rows(proxy: ZoneFilterProxyModel) -> list[QStandardItem]:
    return [
        proxy.sourceModel().itemFromIndex(proxy.mapToSource(proxy.index(row, 0)))
        for row in range(proxy.rowCount())
    ]


def make_window_with_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: QSettings,
) -> ui.MainWindow:
    monkeypatch.setattr(ui, "QSettings", lambda *_args: settings)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui.MainWindow, "schedule_visible_thumbnails", lambda *_: None)
    window = ui.MainWindow()
    window.show()
    return window


def test_video_details_paint_four_compact_rows_with_larger_text(
    app: QApplication,
    tmp_path: Path,
) -> None:
    for size in (QSize(170, 85), QSize(226, 128), QSize(282, 172), QSize(340, 216)):
        model = QStandardItemModel()
        item = QStandardItem()
        item.setData(
            PhotoRecord(
                path=tmp_path / "clip.mp4",
                root=tmp_path,
                extension=".mp4",
                size_bytes=1024 * 1024,
                modified_ns=1,
                captured_at=datetime.fromisoformat("2026-11-16T15:30:00"),
                media_kind="video",
                duration_ms=18_000,
                width=3840,
                height=2160,
            ),
            RECORD_ROLE,
        )
        model.appendRow(item)

        delegate = PhotoCardDelegate()
        delegate.set_card_size(size)
        canvas = QPixmap(size)
        canvas.fill(Qt.GlobalColor.white)
        painter = TextRecorder(canvas)
        option = QStyleOptionViewItem()
        option.rect = QRect(0, 0, size.width(), size.height())
        try:
            delegate.paint(painter, option, model.index(0, 0))
        finally:
            painter.end()

        expected_rows = ("2026-11-16 15:30", "3840×2160", "00:18", "1.0 MB")
        detail_rows = painter.rows[-4:]
        assert [row[2] for row in detail_rows] == [delegate.title_point_size + 1] + [
            delegate.title_point_size
        ] * 3
        title_height = detail_rows[0][3].height()
        last_bottom = -1
        for (rect, text, _, metrics), expected in zip(
            detail_rows, expected_rows, strict=True
        ):
            assert text == metrics.elidedText(
                expected, Qt.TextElideMode.ElideRight, rect.width()
            )
            assert metrics.height() <= rect.height() <= title_height + 1
            assert rect.top() > last_bottom
            assert option.rect.contains(rect)
            last_bottom = rect.bottom()


def test_zone_proxy_filters_by_media_kind_and_zone(
    app: QApplication,
    tmp_path: Path,
) -> None:
    model = build_model(tmp_path)
    proxy = make_proxy(model)
    assert proxy.rowCount() == 3
    assert proxy.item_counts() == (1, 1, 1)

    proxy.set_media_kind_filter("video")
    assert proxy.rowCount() == 1
    video = rows(proxy)[0].data(RECORD_ROLE)
    assert video.is_video is True
    # Folder cards stay hidden while a media type is selected.
    assert proxy.item_counts() == (1, 1, 1)

    proxy.set_media_kind_filter("photo")
    assert rows(proxy)[0].data(RECORD_ROLE).is_photo is True
    proxy.set_media_kind_filter(None)
    assert proxy.rowCount() == 3

    staged = make_proxy(model, "pending_delete")
    assert staged.item_counts() == (1, 1, 0)
    staged.set_media_kind_filter("video")
    assert staged.rowCount() == 1
    assert rows(staged)[0].data(RECORD_ROLE).path.name == "staged.mp4"

    invalid = make_proxy(build_model(tmp_path))
    invalid.set_media_kind_filter("audio")
    assert invalid.media_kind_filter is None
    assert invalid.rowCount() == 3


def test_zone_counts_follow_search_but_ignore_media_filter(
    app: QApplication,
    tmp_path: Path,
) -> None:
    proxy = make_proxy(build_model(tmp_path))
    proxy.set_media_kind_filter("video")
    assert proxy.item_counts() == (1, 1, 1)

    proxy.setFilterFixedString("photo")
    assert proxy.rowCount() == 0
    assert proxy.item_counts() == (1, 0, 0)

    proxy.setFilterFixedString("")
    proxy.set_media_kind_filter(None)
    assert proxy.item_counts() == (1, 1, 1)


def test_capture_date_sort_orders_unknown_dates_last(
    app: QApplication,
    tmp_path: Path,
) -> None:
    model = QStandardItemModel()
    records = (
        replace(
            make_record(tmp_path / "later.jpg"),
            captured_at=datetime.fromisoformat("2025-06-01T08:00:00"),
        ),
        make_record(tmp_path / "unknown.jpg"),
        replace(
            make_record(tmp_path / "earlier.jpg"),
            captured_at=datetime.fromisoformat("2024-01-01T08:00:00"),
        ),
    )
    for record in records:
        add_record_item(model, record)
    proxy = make_proxy(model)

    def names() -> list[str]:
        return [Path(item.data(PATH_ROLE)).name for item in rows(proxy)]

    proxy.set_sort_mode("captured_at_asc")
    assert names() == ["earlier.jpg", "later.jpg", "unknown.jpg"]
    proxy.set_sort_mode("captured_at")
    assert names() == ["later.jpg", "earlier.jpg", "unknown.jpg"]


def test_default_sort_setting_applies_and_falls_back(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue("default_gallery_sort", "size")
    window = make_window_with_settings(tmp_path, monkeypatch, settings)
    try:
        assert window.current_proxy("retained").sort_mode == "size"
        assert window.sort_actions["size"].isChecked()
        assert not window.sort_actions["name"].isChecked()
    finally:
        window.close()

    settings.setValue("default_gallery_sort", "unsupported-mode")
    window = make_window_with_settings(tmp_path, monkeypatch, settings)
    try:
        assert DEFAULT_GALLERY_SORT == "captured_at_asc"
        assert window.current_proxy("retained").sort_mode == DEFAULT_GALLERY_SORT
        assert window.sort_actions[DEFAULT_GALLERY_SORT].isChecked()
    finally:
        window.close()


def test_work_area_sort_menu_reorders_media_without_affecting_other_zones(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(ui, "QSettings", lambda *_args: settings)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui.MainWindow, "schedule_visible_thumbnails", lambda *_: None)
    monkeypatch.setattr(
        ui.MainWindow, "start_background_worker", lambda _, worker: worker.run()
    )
    old_date = datetime.fromisoformat("2024-01-01T12:00:00")
    new_date = datetime.fromisoformat("2025-01-01T12:00:00")
    probes: list[str] = []

    def probe_video(path: Path) -> SimpleNamespace:
        probes.append(path.name)
        return SimpleNamespace(captured_at=new_date)

    monkeypatch.setattr(ui, "probe_video", probe_video)
    monkeypatch.setattr(ui, "read_capture_time", lambda _: None)
    records = [
        replace(make_record(tmp_path / "B.jpg"), size_bytes=20),
        replace(make_record(tmp_path / "c.mp4", "video"), size_bytes=3),
        replace(
            make_record(tmp_path / "a.png"),
            size_bytes=100,
            captured_at=old_date,
        ),
        make_record(tmp_path / "pending.jpg", "photo", "pending_delete"),
        make_record(tmp_path / "pending.mp4", "video", "pending_delete"),
    ]
    folder = tmp_path / "Folder"

    def filenames(proxy: ZoneFilterProxyModel) -> list[str]:
        return [Path(item.data(PATH_ROLE)).name for item in rows(proxy)]

    window = ui.MainWindow()
    window.show()
    try:
        window.populate_gallery((folder,), records)
        proxy = window.current_proxy("retained")
        pending_proxy = window.current_proxy("pending_delete")
        pending_order = filenames(pending_proxy)
        panel = window.content_splitter.widget(0)
        button = next(b for b in panel.findChildren(QPushButton) if b.text() == "排序")
        actions = {action.text(): action for action in button.menu().actions()}
        assert set(actions) == {
            "名称",
            "大小",
            "格式",
            "拍摄日期从早到晚",
            "拍摄日期从晚到早",
        }
        assert actions["拍摄日期从早到晚"].isChecked()
        assert filenames(proxy) == ["Folder", "a.png", "c.mp4", "B.jpg"]
        window.select_in_zone(tmp_path / "B.jpg", "retained")

        for mode, expected in (
            ("大小", ["c.mp4", "B.jpg", "a.png"]),
            ("格式", ["B.jpg", "c.mp4", "a.png"]),
            ("拍摄日期从晚到早", ["c.mp4", "a.png", "B.jpg"]),
            ("拍摄日期从早到晚", ["a.png", "c.mp4", "B.jpg"]),
            ("名称", ["a.png", "B.jpg", "c.mp4"]),
        ):
            actions[mode].trigger()
            assert actions[mode].isChecked()
            assert filenames(proxy) == ["Folder", *expected]
            assert [r.path.name for r in window.selected_records("retained")] == ["B.jpg"]
            assert filenames(pending_proxy) == pending_order
        assert probes == ["c.mp4"]

        actions["拍摄日期从晚到早"].trigger()
        window.set_media_filter("photo")
        assert filenames(proxy) == ["a.png", "B.jpg"]
        window.search.setText("a.png")
        assert filenames(proxy) == ["a.png"]
        assert probes == ["c.mp4"]
        app.processEvents()
    finally:
        window.close()


def test_select_all_keeps_matching_media_selected(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(ui, "QSettings", lambda *_args: settings)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui.MainWindow, "schedule_visible_thumbnails", lambda *_: None)
    window = ui.MainWindow()
    window.show()
    try:
        model = window.gallery_model
        folder = QStandardItem("subfolder")
        folder.setData(True, DIRECTORY_ROLE)
        model.appendRow(folder)
        for name, kind in (
            ("photo-a.jpg", "photo"),
            ("photo-b.jpg", "photo"),
            ("clip.mp4", "video"),
        ):
            add_record_item(model, make_record(tmp_path / name, kind))
        add_record_item(
            model, make_record(tmp_path / "photo-staged.jpg", "photo", "pending_delete")
        )
        work_panel = window.content_splitter.widget(0)
        button = next(b for b in work_panel.findChildren(QPushButton) if b.text() == "全选")

        button.click()
        app.processEvents()
        assert {r.path.name for r in window.selected_records("retained")} == {
            "clip.mp4",
            "photo-a.jpg",
            "photo-b.jpg",
        }
        assert len(window.current_view("retained").selectedIndexes()) == 3

        window.search.setText("photo")
        button.click()
        app.processEvents()
        assert {r.path.name for r in window.selected_records("retained")} == {
            "photo-a.jpg",
            "photo-b.jpg",
        }
    finally:
        window.close()


def test_zone_count_text_highlights_active_filter() -> None:
    idle = ui.MainWindow._zone_count_text(SimpleNamespace(media_filter=None), 110, 1, 0)
    assert '<a href="photo"' in idle
    assert '<a href="video"' in idle
    assert "全部" not in idle
    assert "文件夹 0" in idle

    filtered = ui.MainWindow._zone_count_text(
        SimpleNamespace(media_filter="video"), 110, 1, 0
    )
    assert "<b>视频 1</b>" in filtered
    assert '<a href="all"' in filtered
    assert ">全部</a>" in filtered

    empty = ui.MainWindow._zone_count_text(SimpleNamespace(media_filter=None), 0, 0, 0)
    assert '<a href="photo"' not in empty
    assert '<a href="video"' not in empty


def test_folder_stats_lines_show_existing_media_types() -> None:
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
