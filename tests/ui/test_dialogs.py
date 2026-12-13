from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QMessageBox,
)

from photo_manager.database import Catalog
from photo_manager.models import RatingExportLimit
from photo_manager.settings_dialog import (
    DEFAULT_RATING_EDGES,
    AppliedSettings,
    AppSettingsDialog,
)


@pytest.fixture
def catalog(tmp_path):
    return Catalog(tmp_path / "catalog.sqlite3")


@pytest.fixture
def settings(tmp_path):
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


def make_dialog(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
    on_saved=None,
) -> AppSettingsDialog:
    dialog = AppSettingsDialog(catalog, settings, on_saved=on_saved)
    dialog.show()
    app.processEvents()
    return dialog


def save_button(dialog: AppSettingsDialog):
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    return box.button(QDialogButtonBox.StandardButton.Save)


def setting_bool(settings: QSettings, key: str, default: bool = True) -> bool:
    value = settings.value(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def page_of(dialog: AppSettingsDialog, widget) -> int:
    for index in range(dialog.tabs.count()):
        if dialog.tabs.widget(index).isAncestorOf(widget):
            return index
    raise AssertionError(f"{widget} is not on any tab")


def test_settings_dialog_groups_settings_into_task_tabs(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
) -> None:
    dialog = make_dialog(app, catalog, settings)
    try:
        titles = [dialog.tabs.tabText(index) for index in range(dialog.tabs.count())]
        assert titles == ["常规", "照片预览", "照片导出", "视频剪辑"]

        video_index = page_of(dialog, dialog.ffmpeg_edit)
        assert dialog.tabs.tabText(video_index) == "视频剪辑"
        video_page = dialog.tabs.widget(video_index)
        for widget in (
            dialog.ffmpeg_edit,
            dialog.detected_label,
            dialog.video_resolution_combo,
            dialog.video_quality_combo,
            dialog.video_container_combo,
            dialog.video_delete_mode_combo,
            dialog.play_sound_check,
        ):
            assert video_page.isAncestorOf(widget)
        assert not video_page.isAncestorOf(dialog.quality_spin)
        assert not video_page.isAncestorOf(dialog.photoshop_edit)
        assert dialog.play_sound_check.text() == "导出完成时播放提示音"

        preview_index = page_of(dialog, dialog.histogram_check)
        assert dialog.tabs.tabText(preview_index) == "照片预览"
        preview_page = dialog.tabs.widget(preview_index)
        assert preview_page.isAncestorOf(dialog.opacity_slider)
        assert not preview_page.isAncestorOf(dialog.default_sort_combo)

        general_index = page_of(dialog, dialog.default_sort_combo)
        assert dialog.tabs.tabText(general_index) == "常规"
        assert dialog.default_sort_combo.currentData() == "captured_at_asc"
        assert [
            dialog.default_sort_combo.itemText(index)
            for index in range(dialog.default_sort_combo.count())
        ] == ["名称", "大小", "格式", "拍摄日期从早到晚", "拍摄日期从晚到早"]
    finally:
        dialog.close()


def test_settings_dialog_restores_saved_video_defaults(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
) -> None:
    settings.setValue("video_export_resolution", "720")
    settings.setValue("video_export_quality", "high")
    settings.setValue("video_export_container", "mkv")
    settings.setValue("video_export_delete_mode", "permanent")
    settings.setValue("video_export_play_sound", False)

    dialog = make_dialog(app, catalog, settings)
    try:
        assert dialog.video_resolution_combo.currentData() == "720"
        assert dialog.video_quality_combo.currentData() == "high"
        assert dialog.video_container_combo.currentData() == "mkv"
        assert dialog.video_delete_mode_combo.currentData() == "permanent"
        assert not dialog.play_sound_check.isChecked()
    finally:
        dialog.close()


def test_saving_persists_video_and_runtime_settings(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
) -> None:
    applied: list[AppliedSettings] = []
    dialog = make_dialog(app, catalog, settings, on_saved=applied.append)
    try:
        assert dialog.play_sound_check.isChecked()
        dialog.video_resolution_combo.setCurrentIndex(
            dialog.video_resolution_combo.findData("1080")
        )
        dialog.video_quality_combo.setCurrentIndex(
            dialog.video_quality_combo.findData("compact")
        )
        dialog.video_container_combo.setCurrentIndex(
            dialog.video_container_combo.findData("mkv")
        )
        dialog.video_delete_mode_combo.setCurrentIndex(
            dialog.video_delete_mode_combo.findData("permanent")
        )
        dialog.play_sound_check.setChecked(False)
        dialog.ffmpeg_edit.setText(r"C:\tools\ffmpeg.exe")
        dialog.opacity_slider.setValue(40)
        dialog.histogram_check.setChecked(False)
        dialog.default_sort_combo.setCurrentIndex(
            dialog.default_sort_combo.findData("size")
        )
        save_button(dialog).click()
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()

    assert str(settings.value("video_export_resolution")) == "1080"
    assert str(settings.value("video_export_quality")) == "compact"
    assert str(settings.value("video_export_container")) == "mkv"
    assert str(settings.value("video_export_delete_mode")) == "permanent"
    assert setting_bool(settings, "video_export_play_sound") is False
    assert str(settings.value("ffmpeg_path")) == r"C:\tools\ffmpeg.exe"
    assert int(settings.value("histogram_opacity")) == 40
    assert setting_bool(settings, "histogram_visible") is False
    assert str(settings.value("default_gallery_sort")) == "size"
    assert applied == [
        AppliedSettings(
            ffmpeg_path=r"C:\tools\ffmpeg.exe",
            histogram_opacity=0.4,
            histogram_visible=False,
            default_gallery_sort="size",
        )
    ]

    reopened = make_dialog(app, catalog, settings)
    try:
        assert not reopened.play_sound_check.isChecked()
        assert reopened.video_quality_combo.currentData() == "compact"
        assert not reopened.histogram_check.isChecked()
        assert reopened.default_sort_combo.currentData() == "size"
        assert reopened.opacity_slider.value() == 40
    finally:
        reopened.close()


def test_invalid_rating_limit_blocks_saving(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[tuple] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda *args, **kwargs: warnings.append((args, kwargs))),
    )
    dialog = make_dialog(app, catalog, settings)
    try:
        edge_check, _edge_spin, size_check, _size_spin = dialog.rating_controls[2]
        edge_check.setChecked(False)
        size_check.setChecked(False)
        dialog.play_sound_check.setChecked(False)
        save_button(dialog).click()
        assert dialog.result() != QDialog.DialogCode.Accepted
    finally:
        dialog.close()

    assert warnings
    assert not settings.contains("video_export_play_sound")
    assert catalog.rating_export_limits()[2] == RatingExportLimit(
        DEFAULT_RATING_EDGES[2], None
    )


def test_cancel_discards_changes(
    app: QApplication,
    catalog: Catalog,
    settings: QSettings,
) -> None:
    dialog = make_dialog(app, catalog, settings)
    try:
        dialog.play_sound_check.setChecked(False)
        dialog.ffmpeg_edit.setText("nonsense")
        dialog.reject()
    finally:
        dialog.close()

    assert not settings.contains("video_export_play_sound")
    assert not settings.contains("ffmpeg_path")
