from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QApplication, QPushButton

from photo_manager import ui
from photo_manager.gallery import (
    DIRECTORY_ROLE,
    PATH_ROLE,
    RECORD_ROLE,
    ZoneFilterProxyModel,
)
from photo_manager.models import PhotoRecord


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def make_record(path: Path, kind: str, state: str = "retained") -> PhotoRecord:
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
    folder = tmp_path / "subfolder"
    folder_item = QStandardItem(folder.name)
    folder_item.setData(str(folder), PATH_ROLE)
    folder_item.setData(True, DIRECTORY_ROLE)
    model.appendRow(folder_item)
    add_record_item(model, make_record(tmp_path / "photo.jpg", "photo"))
    add_record_item(model, make_record(tmp_path / "clip.mp4", "video"))
    add_record_item(
        model,
        make_record(tmp_path / "staged.jpg", "photo", "pending_delete"),
    )
    add_record_item(
        model,
        make_record(tmp_path / "staged.mp4", "video", "pending_delete"),
    )
    return model


def make_proxy(
    app,
    model: QStandardItemModel,
    zone: str = "retained",
) -> ZoneFilterProxyModel:
    proxy = ZoneFilterProxyModel(zone)
    proxy.setSourceModel(model)
    proxy.setFilterKeyColumn(0)
    proxy.setFilterCaseSensitivity(proxy.filterCaseSensitivity())
    return proxy


def rows(proxy: ZoneFilterProxyModel) -> list[QStandardItem]:
    items = []
    for row in range(proxy.rowCount()):
        items.append(proxy.sourceModel().itemFromIndex(proxy.mapToSource(proxy.index(row, 0))))
    return items


def test_zone_proxy_media_filter_shows_only_videos_or_photos(
    app,
    tmp_path: Path,
) -> None:
    proxy = make_proxy(app, build_model(tmp_path))

    assert proxy.rowCount() == 3
    assert proxy.item_counts() == (1, 1, 1)

    proxy.set_media_kind_filter("video")
    assert proxy.rowCount() == 1
    video = proxy.sourceModel().itemFromIndex(
        proxy.mapToSource(proxy.index(0, 0))
    ).data(RECORD_ROLE)
    assert video.is_video is True
    # Folder cards stay hidden while a media type is selected.
    assert proxy.item_counts() == (1, 1, 1)

    proxy.set_media_kind_filter("photo")
    assert proxy.rowCount() == 1
    photo = proxy.sourceModel().itemFromIndex(
        proxy.mapToSource(proxy.index(0, 0))
    ).data(RECORD_ROLE)
    assert photo.is_photo is True

    proxy.set_media_kind_filter(None)
    assert proxy.rowCount() == 3


def test_zone_proxy_filter_respects_zone_membership(
    app,
    tmp_path: Path,
) -> None:
    model = build_model(tmp_path)
    staged = make_proxy(app, model, "pending_delete")
    assert staged.item_counts() == (1, 1, 0)
    staged.set_media_kind_filter("video")
    assert staged.rowCount() == 1
    record = staged.sourceModel().itemFromIndex(
        staged.mapToSource(staged.index(0, 0))
    ).data(RECORD_ROLE)
    assert record.path.name == "staged.mp4"


def test_zone_counts_ignore_media_filter_but_honor_search(
    app,
    tmp_path: Path,
) -> None:
    proxy = make_proxy(app, build_model(tmp_path))
    proxy.set_media_kind_filter("video")
    assert proxy.item_counts() == (1, 1, 1)

    proxy.setFilterFixedString("photo")
    # The media filter still hides the photo, but the header counts follow the
    # search text only.
    assert proxy.rowCount() == 0
    assert proxy.item_counts() == (1, 0, 0)

    proxy.setFilterFixedString("")
    proxy.set_media_kind_filter(None)
    assert proxy.item_counts() == (1, 1, 1)


def test_invalid_media_filter_is_ignored(
    app,
    tmp_path: Path,
) -> None:
    proxy = make_proxy(app, build_model(tmp_path))
    proxy.set_media_kind_filter("audio")
    assert proxy.media_kind_filter is None
    assert proxy.rowCount() == 3


def test_work_area_select_all_button_keeps_every_matching_media_selected(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
        button = next(
            b for b in work_panel.findChildren(QPushButton) if b.text() == "全选"
        )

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
    idle = ui.MainWindow._zone_count_text(
        SimpleNamespace(media_filter=None), 110, 1, 0
    )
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

    empty = ui.MainWindow._zone_count_text(
        SimpleNamespace(media_filter=None), 0, 0, 0
    )
    # Zero counts are plain text, not dead links.
    assert '<a href="photo"' not in empty
    assert '<a href="video"' not in empty
