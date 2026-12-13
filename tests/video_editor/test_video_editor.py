from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QSettings, Qt, QThreadPool
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QGridLayout, QMessageBox

from photo_manager import video_dialog
from photo_manager.cancellation import OperationCancelled
from photo_manager.database import Catalog
from photo_manager.models import PhotoRecord, VideoSegment
from photo_manager.video import VideoInfo
from photo_manager.video_dialog import (
    PREVIEW_CLIP_MS,
    SETTINGS_FPS,
    VideoEditorDialog,
)
from photo_manager.video_player import VideoPlayerWidget

DURATION_MS = 600_000


@pytest.fixture
def engine(monkeypatch):
    info = VideoInfo(
        duration_ms=DURATION_MS,
        width=1920,
        height=1080,
        fps=30.0,
        video_bitrate_kbps=2758.0,
        bitrate_kbps=2838.0,
        audio_bitrate_kbps=69.0,
        has_audio=True,
    )
    monkeypatch.setattr(video_dialog, "probe_video", lambda path: info)
    monkeypatch.setattr(video_dialog, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(
        video_dialog,
        "generate_hover_frames",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(
        video_dialog,
        "play_export_complete_sound",
        lambda *args, **kwargs: True,
    )
    return info


def make_record(directory: Path) -> PhotoRecord:
    path = (directory / "clip.mp4").resolve()
    path.write_bytes(b"fake video bytes")
    stat = path.stat()
    return PhotoRecord(
        path=path,
        root=directory.resolve(),
        extension=".mp4",
        size_bytes=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        media_kind="video",
        duration_ms=DURATION_MS,
        width=1920,
        height=1080,
    )


def make_catalog(directory: Path, record: PhotoRecord) -> Catalog:
    catalog = Catalog(directory / "catalog.sqlite3")
    catalog.upsert_record(record)
    return catalog


def make_settings(directory: Path) -> QSettings:
    return QSettings(str(directory / "settings.ini"), QSettings.Format.IniFormat)


def make_dialog(app, record, catalog, settings) -> VideoEditorDialog:
    dialog = VideoEditorDialog(
        record,
        catalog,
        settings,
        QThreadPool.globalInstance(),
    )
    dialog.show()
    app.processEvents()
    return dialog


def add_segment(dialog: VideoEditorDialog, start_s: float, end_s: float) -> None:
    start_ms = round(start_s * 1000)
    end_ms = round(end_s * 1000)
    index = len(dialog.segments) + 1
    dialog.segments.append(VideoSegment(start_ms, end_ms, label=f"片段{index:02d}"))
    dialog._pending_row = None
    dialog._refresh_table(select_row=index - 1)


def wait_for(app, predicate, timeout_ms: int = 10_000) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        QTest.qWait(10)
    app.processEvents()
    return bool(predicate())


def make_fake_export(
    monkeypatch,
    *,
    fail_at: int | None = None,
    cancel_at: int | None = None,
    spans: list[tuple] | None = None,
):
    calls: list[Path] = []

    def fake_export(
        source,
        destination,
        start_ms,
        end_ms,
        settings,
        progress=None,
        token=None,
    ):
        position = len(calls) + 1
        if cancel_at is not None and position == cancel_at:
            raise OperationCancelled()
        if fail_at is not None and position == fail_at:
            raise RuntimeError("模拟编码失败")
        destination = Path(destination)
        destination.write_bytes(b"clip bytes")
        calls.append(destination)
        if spans is not None:
            spans.append((start_ms, end_ms, settings))
        if progress is not None:
            progress(0.5)
            progress(1.0)
        return destination

    monkeypatch.setattr(video_dialog, "export_clip", fake_export)
    monkeypatch.setattr(
        video_dialog,
        "verify_clip",
        lambda path, expected, settings=None: VideoInfo(
            duration_ms=expected,
            width=1920,
            height=1080,
        ),
    )
    return calls


def silence_message_boxes(monkeypatch, answers=None) -> list[tuple]:
    warnings: list[tuple] = []

    def fake_warning(*args, **kwargs):
        warnings.append((args, kwargs))
        return QMessageBox.StandardButton.Ok

    def fake_question(*args, **kwargs):
        if answers is None:
            return QMessageBox.StandardButton.No
        return answers

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(fake_warning))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(fake_question))
    return warnings


def test_dialog_loads_existing_segments_and_shows_source_info(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = replace(make_record(tmp_path), size_bytes=20_000_000)
    catalog = make_catalog(tmp_path, record)
    catalog.replace_video_segments(
        record.path,
        [VideoSegment(0, 1500, "开场"), VideoSegment(4000, 9000)],
    )
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert dialog.duration_ms == DURATION_MS
        assert [segment.label for segment in dialog.segments] == ["开场", ""]
        assert dialog.table.rowCount() == 2
        assert dialog.table.item(0, dialog.COLUMN_NAME).text() == "开场"
        assert dialog.table.item(0, dialog.COLUMN_START).text() == "0s"
        assert dialog.table.item(1, dialog.COLUMN_START).text() == "4s"
        assert dialog.table.item(1, dialog.COLUMN_STATUS).text() == "未导出"
        info_text = dialog.info_label.text()
        assert "10:00" in info_text
        assert "1920×1080" in info_text
        assert "2.8 Mbps" in info_text
        assert "19.1 MB" in info_text
        assert record.path.name not in info_text
        assert "clip.mp4" in dialog.windowTitle()
        assert dialog.start_button.isEnabled()
    finally:
        dialog.close()


def test_editor_estimate_and_button_follow_segments_and_settings(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = replace(make_record(tmp_path), size_bytes=20_000_000)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert "原视频大小" not in dialog.size_label.text()
        assert "未添加片段" in dialog.size_label.text()
        assert "整段视频" in dialog.size_label.text()
        assert dialog.start_button.text() == "压缩整个视频"
        assert dialog._estimate_export_bytes() is not None

        add_segment(dialog, 1.0, 3.0)
        add_segment(dialog, 5.0, 8.0)
        assert "2 段" in dialog.size_label.text()
        assert "共 0:05" in dialog.size_label.text()
        assert "约" in dialog.size_label.text()
        assert dialog.start_button.text() == "开始导出"

        original = dialog._estimate_export_bytes()
        dialog.resolution_combo.setCurrentIndex(
            dialog.resolution_combo.findData("480")
        )
        small = dialog._estimate_export_bytes()
        dialog.quality_combo.setCurrentIndex(
            dialog.quality_combo.findData("high")
        )
        high = dialog._estimate_export_bytes()
        dialog.audio_check.setChecked(False)
        muted = dialog._estimate_export_bytes()
        assert original is not None and original > 0
        assert small is not None and small < original
        assert high is not None and high < small
        assert muted is not None and muted <= high
    finally:
        dialog.close()


def test_editor_layout_places_segments_right_of_video_and_marks_on_one_row(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        splitter = dialog.content_splitter
        assert splitter.count() == 2
        assert splitter.widget(1) is dialog.segment_group
        assert splitter.widget(0).findChild(VideoPlayerWidget) is dialog.player

        dialog.resize(1240, 820)
        app.processEvents()
        dialog._fit_video_panel()
        left, right = splitter.sizes()
        assert right >= 300
        assert left > right
        assert left <= splitter.width() - 300
        dialog._on_content_splitter_moved(0, 1)
        assert dialog._video_panel_user_sized is True

        buttons = [dialog.set_start_button, dialog.set_end_button]
        assert [button.text() for button in buttons] == ["标记片段起始", "标记片段末尾"]
        positions = [button.mapTo(dialog, QPoint(0, 0)) for button in buttons]
        assert positions[0].y() == positions[1].y()
        assert positions[0].x() < positions[1].x()
        assert not hasattr(dialog, "add_button")
    finally:
        dialog.close()


def test_editor_has_jump_buttons_and_uses_source_frame_rate(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert [button.text() for button in dialog.player.jump_buttons] == [
            "«",
            "<",
            ">",
            "»",
        ]
        assert not any(button.isHidden() for button in dialog.player.jump_buttons)
        assert not dialog.player.speed_combo.isHidden()
        assert dialog.player.effective_frame_rate() == 30.0
        assert dialog.player.frame_duration_ms() == 33
    finally:
        dialog.close()


def test_export_settings_group_uses_two_rows_and_delete_modes(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        group = dialog.resolution_combo.parentWidget()
        assert isinstance(group.layout(), QGridLayout)
        assert group.layout().rowCount() == 2
        modes = [
            dialog.delete_mode_combo.itemData(index)
            for index in range(dialog.delete_mode_combo.count())
        ]
        assert modes == ["trash", "permanent"]
        assert dialog.delete_mode_combo.currentData() == "trash"
        assert dialog.size_label.parentWidget() is dialog
        assert dialog.ffmpeg_hint.parentWidget() is dialog
    finally:
        dialog.close()


def test_editor_marks_segment_ranges_on_progress_slider(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert dialog.player.highlight_ranges() == []
        add_segment(dialog, 1.0, 3.0)
        add_segment(dialog, 5.0, 8.0)
        assert dialog.player.highlight_ranges() == [(1_000, 3_000), (5_000, 8_000)]
        dialog.table.selectRow(1)
        dialog.delete_button.click()
        assert dialog.player.highlight_ranges() == [(1_000, 3_000)]
    finally:
        dialog.close()


def test_dialog_applies_saved_export_settings(app, engine, tmp_path: Path) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    settings = make_settings(tmp_path)
    settings.setValue("video_export_resolution", "720")
    settings.setValue("video_export_quality", "high")
    settings.setValue("video_export_container", "mkv")
    settings.setValue("video_export_include_audio", False)
    settings.setValue("video_export_delete_mode", "permanent")
    dialog = make_dialog(app, record, catalog, settings)
    try:
        assert dialog.resolution_combo.currentData() == "720"
        assert dialog.quality_combo.currentData() == "high"
        assert dialog.container_combo.currentData() == "mkv"
        assert not dialog.audio_check.isChecked()
        assert dialog.delete_mode_combo.currentData() == "permanent"
    finally:
        dialog.close()


def test_marking_validates_and_creates_rows(app, engine, tmp_path: Path) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert not hasattr(dialog, "add_button")
        assert "至少为 0.1 秒" in dialog._validate_segment(0, 50)
        assert "超出视频时长" in dialog._validate_segment(0, DURATION_MS + 1000)
        assert "不能为负数" in dialog._validate_segment(-1, 1000)

        dialog.player.seek_ms(1_000)
        dialog.set_start_button.click()
        dialog.player.seek_ms(3_000)
        dialog.set_end_button.click()
        assert len(dialog.segments) == 1
        segment = dialog.segments[0]
        assert (segment.start_ms, segment.end_ms) == (1000, 3000)
        assert segment.label == "片段01"
        assert dialog.table.rowCount() == 1
        assert dialog.table.item(0, dialog.COLUMN_DURATION).text() == "2s"
    finally:
        dialog.close()


def test_marking_start_immediately_adds_and_updates_a_pending_row(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.player.seek_ms(1_200)
        dialog.set_start_button.click()
        assert dialog.table.rowCount() == 1
        segment = dialog.segments[0]
        assert segment.start_ms == 1_200
        assert segment.end_ms == DURATION_MS
        assert dialog._pending_row == 0
        assert dialog.table.item(0, dialog.COLUMN_STATUS).text() == "待定终点"
        selected = dialog.table.selectionModel().selectedRows()
        assert selected and selected[0].row() == 0
        assert (
            dialog.table.item(0, dialog.COLUMN_START).background().color().name()
            == "#fff3c4"
        )
        assert "起点" in dialog.status_label.text()

        QTest.qWait(1_100)
        assert (
            dialog.table.item(0, dialog.COLUMN_START).background().style()
            == Qt.BrushStyle.NoBrush
        )

        dialog.player.seek_ms(3_400)
        dialog.set_end_button.click()
        assert dialog.table.rowCount() == 1
        assert dialog.segments[0].end_ms == 3_400
        assert dialog._pending_row is None
        assert dialog.table.item(0, dialog.COLUMN_STATUS).text() == "未导出"
        assert "完整" in dialog.status_label.text()

        # A second start replaces the pending start instead of adding a row.
        dialog.player.seek_ms(1_000)
        dialog.set_start_button.click()
        dialog.player.seek_ms(2_000)
        dialog.set_start_button.click()
        assert dialog.table.rowCount() == 2
        assert dialog.segments[1].start_ms == 2_000
        assert dialog.segments[1].end_ms == DURATION_MS
        assert dialog._pending_row == 1
    finally:
        dialog.close()


def test_marking_end_first_starts_at_video_start_or_previous_end(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.player.seek_ms(10_000)
        dialog.set_end_button.click()
        assert (dialog.segments[0].start_ms, dialog.segments[0].end_ms) == (0, 10_000)

        dialog.player.seek_ms(20_000)
        dialog.set_end_button.click()
        assert (dialog.segments[1].start_ms, dialog.segments[1].end_ms) == (
            10_000,
            20_000,
        )

        add_segment(dialog, 300.0, 350.0)
        dialog.player.seek_ms(100_000)
        dialog.set_start_button.click()
        assert (dialog.segments[-1].start_ms, dialog.segments[-1].end_ms) == (
            100_000,
            300_000,
        )
        dialog.player.seek_ms(200_000)
        dialog.set_end_button.click()
        assert dialog.segments[-1].end_ms == 200_000
        dialog.player.seek_ms(400_000)
        dialog.set_start_button.click()
        assert dialog.segments[-1].end_ms == DURATION_MS
    finally:
        dialog.close()


def test_rename_reorder_delete_and_save_segments(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    add_segment(dialog, 0.0, 2.0)
    add_segment(dialog, 3.0, 5.0)
    add_segment(dialog, 6.0, 8.0)

    dialog.table.selectRow(0)
    dialog.down_button.click()
    assert [segment.start_ms for segment in dialog.segments] == [3000, 0, 6000]
    dialog.table.selectRow(1)
    dialog.up_button.click()
    assert [segment.start_ms for segment in dialog.segments] == [0, 3000, 6000]

    dialog.table.item(0, dialog.COLUMN_NAME).setText("开场")
    app.processEvents()
    assert dialog.segments[0].label == "开场"

    dialog.table.selectRow(2)
    dialog.delete_button.click()
    assert len(dialog.segments) == 2

    dialog.save_button.click()
    app.processEvents()
    stored = catalog.video_segments(record.path)
    assert [segment.label for segment in stored] == ["开场", "片段02"]
    assert dialog.result() == QDialog.DialogCode.Accepted


def test_table_shows_compact_times_and_validates_edits(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.segments = [VideoSegment(94_000, 95_500, label="片段01")]
        dialog._refresh_table()
        assert dialog.table.item(0, dialog.COLUMN_START).text() == "1m34s"
        assert dialog.table.item(0, dialog.COLUMN_END).text() == "1m35.5s"

        dialog.segments = [VideoSegment(10_000, 300_000, label="片段01")]
        dialog._refresh_table()
        start_item = dialog.table.item(0, dialog.COLUMN_START)
        end_item = dialog.table.item(0, dialog.COLUMN_END)
        assert start_item.flags() & Qt.ItemFlag.ItemIsEditable
        assert end_item.flags() & Qt.ItemFlag.ItemIsEditable

        start_item.setText("1m34s")
        assert dialog.segments[0].start_ms == 94_000
        assert dialog.table.item(0, dialog.COLUMN_START).text() == "1m34s"
        end_item.setText("2m0.5s")
        assert dialog.segments[0].end_ms == 120_500
        assert dialog.table.item(0, dialog.COLUMN_END).text() == "2m0.5s"
        assert "已更新" in dialog.status_label.text()

        dialog.table.item(0, dialog.COLUMN_END).setText("abc")
        assert dialog.segments[0].end_ms == 120_500
        assert "无法识别" in dialog.status_label.text()
        assert dialog.table.item(0, dialog.COLUMN_END).text() == "2m0.5s"

        dialog.table.item(0, dialog.COLUMN_END).setText("1m0s")
        assert dialog.segments[0].end_ms == 120_500
        assert "终点必须晚于起点" in dialog.status_label.text()
    finally:
        dialog.close()


def test_dragging_time_cell_adjusts_time_and_preview(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        add_segment(dialog, 10.0, 300.0)
        pauses: list[int] = []
        seeks: list[int] = []
        monkeypatch.setattr(dialog.player, "pause", lambda: pauses.append(1))
        monkeypatch.setattr(dialog.player, "seek_ms", lambda ms: seeks.append(ms))

        table = dialog.table
        item = table.item(0, dialog.COLUMN_START)
        origin = table.visualItemRect(item).center()
        QTest.mousePress(
            table.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            origin,
        )
        QTest.mouseMove(table.viewport(), QPoint(origin.x(), origin.y() - 50))
        QTest.mouseRelease(
            table.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(origin.x(), origin.y() - 50),
        )
        assert dialog.segments[0].start_ms == 15_000
        assert dialog.table.item(0, dialog.COLUMN_START).text() == "15s"
        assert pauses == [1]
        assert 15_000 in seeks
        assert "片段时间已调整" in dialog.status_label.text()

        item = table.item(0, dialog.COLUMN_START)
        origin = table.visualItemRect(item).center()
        QTest.mousePress(
            table.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            origin,
        )
        QTest.mouseMove(table.viewport(), QPoint(origin.x(), origin.y() + 500))
        QTest.mouseRelease(
            table.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(origin.x(), origin.y() + 500),
        )
        assert dialog.segments[0].start_ms == 0
    finally:
        dialog.close()


def test_editor_keyboard_shortcuts_mark_jump_and_change_speed(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.player.seek_ms(1_000)
        QTest.keyClick(dialog, Qt.Key.Key_S)
        assert dialog.start_spin.value() == pytest.approx(1.0)
        assert dialog.segments[0].start_ms == 1_000
        assert "起点" in dialog.status_label.text()

        dialog.player.seek_ms(2_500)
        QTest.keyClick(dialog, Qt.Key.Key_E)
        assert dialog.end_spin.value() == pytest.approx(2.5)
        assert dialog.segments[0].end_ms == 2_500
        assert "完整" in dialog.status_label.text()

        dialog.player.setFocus()
        dialog.player.seek_ms(5_000)
        QTest.keyClick(dialog, Qt.Key.Key_Right)
        assert dialog.player.position_ms() == 15_000
        QTest.keyClick(dialog, Qt.Key.Key_Left)
        assert dialog.player.position_ms() == 5_000

        assert dialog.player.playback_rate() == 1.0
        QTest.keyClick(dialog, Qt.Key.Key_Up)
        assert dialog.player.playback_rate() == 2.0
        QTest.keyClick(dialog, Qt.Key.Key_Up)
        assert dialog.player.playback_rate() == 4.0
        QTest.keyClick(dialog, Qt.Key.Key_Down)
        assert dialog.player.playback_rate() == 2.0
    finally:
        dialog.close()


def test_space_pauses_and_up_down_keys_control_speed_everywhere(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        add_segment(dialog, 1.0, 3.0)
        dialog.play_button.click()
        assert dialog.player._range_start == 1_000
        assert dialog.player._range_end == 3_000

        playing = {"value": True}
        pauses: list[int] = []
        plays: list[int] = []
        monkeypatch.setattr(dialog.player, "is_playing", lambda: playing["value"])
        monkeypatch.setattr(dialog.player, "pause", lambda: pauses.append(1))
        monkeypatch.setattr(dialog.player, "play", lambda: plays.append(1))

        dialog.play_button.setFocus()
        QTest.keyClick(dialog, Qt.Key.Key_Space)
        assert pauses == [1]
        assert plays == []
        assert dialog.player._range_start == 1_000

        playing["value"] = False
        QTest.keyClick(dialog, Qt.Key.Key_Space)
        assert plays == [1]

        dialog.output_edit.setFocus()
        QTest.keyClick(dialog, Qt.Key.Key_Space)
        assert pauses == [1]
        assert plays == [1]

        # Up/Down adjust speed instead of moving the table or spin box value.
        add_segment(dialog, 400.0, 500.0)
        dialog.table.setFocus()
        dialog.table.selectRow(1)
        assert dialog.player.playback_rate() == 1.0
        QTest.keyClick(dialog.table, Qt.Key.Key_Up)
        assert dialog.player.playback_rate() == 2.0
        assert dialog.table.currentRow() == 1
        QTest.keyClick(dialog.table, Qt.Key.Key_Down)
        assert dialog.player.playback_rate() == 1.0
        assert dialog.table.currentRow() == 1

        dialog.start_spin.setValue(12.5)
        dialog.start_spin.setFocus()
        QTest.keyClick(dialog.start_spin, Qt.Key.Key_Up)
        assert dialog.start_spin.value() == pytest.approx(12.5)
        assert dialog.player.playback_rate() == 2.0
    finally:
        dialog.close()


def test_player_frame_highlights_playhead_inside_segment(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        add_segment(dialog, 2.0, 4.0)
        dialog.player.seek_ms(3_000)
        dialog.player.positionChanged.emit(3_000)
        assert dialog.position_in_segment() is True
        assert "#f2c94c" in dialog.player_frame.styleSheet()

        dialog.player.seek_ms(5_000)
        dialog.player.positionChanged.emit(5_000)
        assert dialog.position_in_segment() is False
        assert "#f2c94c" not in dialog.player_frame.styleSheet()

        dialog.player.seek_ms(4_000)
        dialog.player.positionChanged.emit(4_000)
        assert dialog.position_in_segment() is True
        assert "#f2c94c" in dialog.player_frame.styleSheet()

        dialog.table.selectRow(0)
        dialog.delete_button.click()
        dialog.player.seek_ms(1_000)
        dialog.player.positionChanged.emit(1_000)
        assert dialog.position_in_segment() is False
        assert "#f2c94c" not in dialog.player_frame.styleSheet()
    finally:
        dialog.close()


def test_player_frame_is_red_while_marking_pending(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.player.seek_ms(1_000)
        dialog.set_start_button.click()
        assert dialog._pending_row == 0
        assert "#e5484d" in dialog.player_frame.styleSheet()
        assert "#f2c94c" not in dialog.player_frame.styleSheet()

        dialog.player.seek_ms(8_000)
        dialog.player.positionChanged.emit(8_000)
        assert "#e5484d" in dialog.player_frame.styleSheet()

        dialog.set_end_button.click()
        assert dialog._pending_row is None
        assert "#e5484d" not in dialog.player_frame.styleSheet()
        assert "#f2c94c" in dialog.player_frame.styleSheet()
    finally:
        dialog.close()


def test_editor_generates_hover_previews_on_open(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    fake_frames = [tmp_path / "hover1.jpg", tmp_path / "hover2.jpg"]
    for frame in fake_frames:
        frame.write_bytes(b"x")
    calls: list[tuple[Path, int]] = []

    def fake_generate(source, width=240, progress=None, token=None):
        calls.append((Path(source), width))
        if progress is not None:
            progress(0.5)
            progress(1.0)
        return fake_frames

    monkeypatch.setattr(video_dialog, "generate_hover_frames", fake_generate)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert wait_for(app, lambda: "已就绪" in dialog.preview_status.text())
        assert calls == [(record.path, 240)]
        assert "2 帧" in dialog.preview_status.text()
        assert not hasattr(dialog, "preview_button")
    finally:
        dialog.close()


def test_editor_hover_generation_failure_shows_status_and_enables_player_hover(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert wait_for(app, lambda: not dialog._hover_generating)
        assert "未生成悬浮预览" in dialog.preview_status.text()
        assert not hasattr(dialog, "preview_button")
        assert dialog.player.hover_previews_enabled() is True
    finally:
        dialog.close()


def test_quality_tiers_show_concrete_bitrates(app, engine, tmp_path: Path) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        combo = dialog.quality_combo
        assert combo.currentData() == "original"
        texts = [combo.itemText(index) for index in range(combo.count())]
        assert "原视频码率" in texts[0]
        assert "2.8 Mbps" in texts[0]
        assert all(("Mbps" in text or "kbps" in text) for text in texts)

        dialog.resolution_combo.setCurrentIndex(
            dialog.resolution_combo.findData("480")
        )
        downscaled = [combo.itemText(index) for index in range(combo.count())]
        assert downscaled[0] != texts[0]
        assert "2.8 Mbps" not in downscaled[0]
    finally:
        dialog.close()


def test_export_batch_exports_persists_and_emits(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    settings = make_settings(tmp_path)
    calls = make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    dialog = make_dialog(app, record, catalog, settings)
    exported: list[list[Path]] = []
    dialog.clipsExported.connect(lambda paths: exported.append(list(paths)))
    add_segment(dialog, 0.0, 2.0)
    add_segment(dialog, 3.0, 5.0)

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())

    assert len(calls) == 2
    assert "片段01" in calls[0].name
    assert calls[0].suffix == ".mp4"
    assert len(exported) == 1 and len(exported[0]) == 2
    assert all(path.is_file() for path in exported[0])
    assert dialog.status_label.text().startswith("导出完成")
    assert dialog.progress_bar.value() == 100
    assert dialog.table.item(0, dialog.COLUMN_STATUS).text() == "已导出"

    stored = catalog.video_segments(record.path)
    assert len(stored) == 2
    assert all(
        segment.output_path is not None and segment.output_path.is_file()
        for segment in stored
    )
    assert len(catalog.video_exports(record.path)) == 2
    assert str(settings.value("video_export_quality")) == "original"
    dialog.close()


def test_export_skips_already_verified_clips(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    existing = tmp_path / "existing_clip.mp4"
    existing.write_bytes(b"old clip")
    catalog.replace_video_segments(
        record.path,
        [
            VideoSegment(0, 2000, "旧片段", output_path=existing),
            VideoSegment(3000, 5000, "新片段"),
        ],
    )
    calls = make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())
    assert len(calls) == 1
    stored = catalog.video_segments(record.path)
    assert stored[0].output_path == existing
    assert stored[1].output_path == calls[0]
    assert len(catalog.video_exports(record.path)) == 1
    dialog.close()


def test_all_already_exported_segments_are_re_exported(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    first = tmp_path / "old_one.mp4"
    second = tmp_path / "old_two.mp4"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    catalog.replace_video_segments(
        record.path,
        [
            VideoSegment(0, 2000, "一", output_path=first),
            VideoSegment(3000, 5000, "二", output_path=second),
        ],
    )
    calls = make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())
    assert len(calls) == 2
    assert first.read_bytes() == b"one"
    assert second.read_bytes() == b"two"
    assert len(catalog.video_exports(record.path)) == 2
    dialog.close()


def test_export_failure_blocks_source_deletion(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    calls = make_fake_export(monkeypatch, fail_at=2)
    notifications = silence_message_boxes(monkeypatch)
    trashed: list[str] = []
    monkeypatch.setattr(video_dialog, "send2trash", lambda path: trashed.append(path))
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    add_segment(dialog, 0.0, 2.0)
    add_segment(dialog, 3.0, 5.0)

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())
    assert len(calls) == 1
    assert trashed == []
    assert notifications
    assert "失败" in dialog.status_label.text()
    stored = catalog.video_segments(record.path)
    assert stored[0].output_path is not None
    assert stored[1].output_path is None
    assert catalog.photo(record.path) is not None
    assert dialog.result() != QDialog.DialogCode.Accepted
    dialog.close()


def test_cancel_export_keeps_finished_clips(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    calls = make_fake_export(monkeypatch, cancel_at=2)
    silence_message_boxes(monkeypatch)
    trashed: list[str] = []
    monkeypatch.setattr(video_dialog, "send2trash", lambda path: trashed.append(path))
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    add_segment(dialog, 0.0, 2.0)
    add_segment(dialog, 3.0, 5.0)

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())
    assert len(calls) == 1
    assert calls[0].is_file()
    assert trashed == []
    assert "取消" in dialog.status_label.text()
    assert dialog.result() != QDialog.DialogCode.Accepted
    assert len(catalog.video_segments(record.path)) == 2
    assert catalog.photo(record.path) is not None
    dialog.close()


def test_successful_export_with_confirmation_recycles_source(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    make_fake_export(monkeypatch)
    questions: list[tuple] = []
    silence_message_boxes(monkeypatch)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(
            lambda *args, **kwargs: (
                questions.append((args, kwargs)),
                QMessageBox.StandardButton.Yes,
            )[1]
        ),
    )
    trashed: list[str] = []
    monkeypatch.setattr(video_dialog, "send2trash", lambda path: trashed.append(path))
    deleted: list[Path] = []
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    dialog.sourceDeleted.connect(lambda path: deleted.append(path))
    add_segment(dialog, 0.0, 2.0)

    dialog.start_button.click()
    assert wait_for(app, lambda: not dialog.is_exporting())
    assert wait_for(app, lambda: bool(trashed))
    assert questions
    assert trashed == [str(record.path)]
    assert catalog.photo(record.path) is None
    assert deleted == [record.path]
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert catalog.video_exports(record.path)


def test_permanent_delete_mode_removes_source_file(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    settings = make_settings(tmp_path)
    settings.setValue("video_export_delete_mode", "permanent")
    make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )
    trashed: list[str] = []
    monkeypatch.setattr(video_dialog, "send2trash", lambda path: trashed.append(path))
    deleted: list[Path] = []
    dialog = make_dialog(app, record, catalog, settings)
    dialog.sourceDeleted.connect(lambda path: deleted.append(path))
    try:
        assert dialog.delete_mode_combo.currentData() == "permanent"
        add_segment(dialog, 0.0, 2.0)
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert wait_for(app, lambda: not record.path.exists())
        assert trashed == []
        assert not record.path.exists()
        assert deleted == [record.path]
        assert catalog.photo(record.path) is None
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()


def test_whole_video_export_without_segments_transcodes_entire_clip(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    spans: list[tuple] = []
    make_fake_export(monkeypatch, spans=spans)
    silence_message_boxes(monkeypatch)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    exported: list[list[Path]] = []
    dialog.clipsExported.connect(lambda paths: exported.append(list(paths)))
    try:
        assert dialog.segments == []
        assert dialog.start_button.text() == "压缩整个视频"
        assert "整段视频" in dialog.size_label.text()
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())

        assert len(spans) == 1
        assert spans[0][0] == 0
        assert spans[0][1] == DURATION_MS
        assert len(exported) == 1 and len(exported[0]) == 1
        clip = exported[0][0]
        assert "压缩" not in clip.name
        assert clip.name == "clip_2.mp4"
        assert clip.suffix == ".mp4"
        assert clip.is_file()
        assert record.path.exists()
        assert dialog.status_label.text().startswith("导出完成")
        assert dialog.progress_bar.value() == 100
        assert catalog.video_exports(record.path)
        assert catalog.photo(record.path) is not None
    finally:
        dialog.close()


def test_whole_video_export_can_recycle_source(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )
    trashed: list[str] = []
    monkeypatch.setattr(video_dialog, "send2trash", lambda path: trashed.append(path))
    deleted: list[Path] = []
    exported: list[list[Path]] = []
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    dialog.sourceDeleted.connect(lambda path: deleted.append(path))
    dialog.clipsExported.connect(lambda paths: exported.append(list(paths)))
    try:
        assert dialog.segments == []
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert wait_for(app, lambda: bool(trashed))
        assert trashed == [str(record.path)]
        assert deleted == [record.path]
        assert catalog.photo(record.path) is None
        assert exported and exported[0] == [record.path]
        assert "压缩" not in record.path.name
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.close()


def test_network_source_deletion_and_detection(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )

    def network_trash(path: str) -> None:
        raise AssertionError("send2trash must not be used for network paths")

    monkeypatch.setattr(video_dialog, "send2trash", network_trash)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    dialog.sourceDeleted.connect(lambda path: None)
    try:
        assert dialog._is_network_source() is False
        dialog.record = replace(dialog.record, path=Path(r"\\NAS-647\video\clip.mp4"))
        assert dialog._is_network_source() is True
        dialog.record = record
        monkeypatch.setattr(dialog, "_is_network_source", lambda: True)
        deleted: list[Path] = []
        exported: list[list[Path]] = []
        dialog.sourceDeleted.connect(lambda path: deleted.append(Path(path)))
        dialog.clipsExported.connect(lambda paths: exported.append(list(paths)))

        assert dialog.segments == []
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert wait_for(app, lambda: bool(deleted))
        assert record.path.is_file()
        assert catalog.photo(record.path) is None
        assert exported and exported[0] == [record.path]
        assert "彻底删除" in dialog.status_label.text()
    finally:
        dialog.close()


def test_missing_ffmpeg_disables_destructive_export(
    app,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    info = VideoInfo(duration_ms=DURATION_MS, width=1920, height=1080)
    monkeypatch.setattr(video_dialog, "probe_video", lambda path: info)
    monkeypatch.setattr(video_dialog, "ffmpeg_available", lambda: False)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        assert not dialog.start_button.isEnabled()
        assert not dialog.delete_mode_combo.isEnabled()
        assert not dialog.ffmpeg_hint.isHidden()
        assert "ffmpeg" in dialog.ffmpeg_hint.text()
        add_segment(dialog, 0.0, 2.0)
        assert len(dialog.segments) == 1
    finally:
        dialog.close()


def test_export_settings_offer_frame_rate_compression(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        labels = [
            dialog.fps_combo.itemText(index)
            for index in range(dialog.fps_combo.count())
        ]
        assert labels[0].startswith("保持原帧率")
        values = [
            dialog.fps_combo.itemData(index)
            for index in range(dialog.fps_combo.count())
        ]
        assert 25 in values
        assert 30 not in values
        assert 60 not in values

        dialog.fps_combo.setCurrentIndex(dialog.fps_combo.findData(25))
        settings = dialog._build_export_settings()
        assert settings is not None
        assert settings.fps == 25
        dialog._save_export_settings()
        assert dialog.settings.value(SETTINGS_FPS) == 25
    finally:
        dialog.close()


def test_export_completion_plays_the_chime(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    played: list[bool] = []

    def record_chime(*args, **kwargs) -> bool:
        played.append(True)
        return True

    monkeypatch.setattr(video_dialog, "play_export_complete_sound", record_chime)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        add_segment(dialog, 0.0, 2.0)
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert dialog.status_label.text().startswith("导出完成")
        assert played == [True]
    finally:
        dialog.close()


def test_chime_is_silent_when_disabled_cancelled_or_failed(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    played: list[bool] = []
    monkeypatch.setattr(
        video_dialog,
        "play_export_complete_sound",
        lambda *args, **kwargs: played.append(True),
    )

    # Disabled in settings.
    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    disabled_record = make_record(disabled_dir)
    disabled_catalog = make_catalog(disabled_dir, disabled_record)
    disabled_settings = make_settings(disabled_dir)
    disabled_settings.setValue("video_export_play_sound", False)
    make_fake_export(monkeypatch)
    silence_message_boxes(monkeypatch)
    dialog = make_dialog(
        app, disabled_record, disabled_catalog, disabled_settings
    )
    try:
        add_segment(dialog, 0.0, 2.0)
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert dialog.status_label.text().startswith("导出完成")
        assert played == []
    finally:
        dialog.close()

    # Cancelled before any clip is written.
    cancelled_dir = tmp_path / "cancelled"
    cancelled_dir.mkdir()
    cancelled_record = make_record(cancelled_dir)
    cancelled_catalog = make_catalog(cancelled_dir, cancelled_record)
    make_fake_export(monkeypatch, cancel_at=1)
    dialog = make_dialog(
        app, cancelled_record, cancelled_catalog, make_settings(cancelled_dir)
    )
    try:
        add_segment(dialog, 0.0, 2.0)
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert dialog.status_label.text().startswith("已取消")
        assert played == []
    finally:
        dialog.close()

    # Failure reported directly keeps the chime silent.
    failed_dir = tmp_path / "failed"
    failed_dir.mkdir()
    failed_record = make_record(failed_dir)
    failed_catalog = make_catalog(failed_dir, failed_record)
    dialog = make_dialog(
        app, failed_record, failed_catalog, make_settings(failed_dir)
    )
    try:
        dialog._export_failed("模拟解码中断")
        assert "失败" in dialog.status_label.text()
        assert played == []
    finally:
        dialog.close()


def test_export_preview_range_and_sample(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = make_record(tmp_path)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.player.seek_ms(5_000)
        assert dialog._preview_range() == (4_000, 6_000, "")
        dialog.player.seek_ms(0)
        assert dialog._preview_range()[:2] == (0, 2_000)
        dialog.player.seek_ms(DURATION_MS)
        assert dialog._preview_range()[:2] == (DURATION_MS - 2_000, DURATION_MS)

        spans: list[tuple] = []
        make_fake_export(monkeypatch, spans=spans)
        dialog.player.seek_ms(5_000)
        dialog.quality_combo.setCurrentIndex(
            dialog.quality_combo.findData("high")
        )
        expected_quality = dialog.quality_combo.currentData()
        assert dialog.preview_export_button.isEnabled()
        dialog.preview_export_button.click()
        assert wait_for(app, lambda: dialog._preview_dialog is not None)

        assert len(spans) == 1
        start_ms, end_ms, settings = spans[0]
        assert start_ms == 4_000
        assert end_ms - start_ms == PREVIEW_CLIP_MS
        assert settings.quality == expected_quality

        preview = dialog._preview_dialog
        clip = Path(preview._clip)
        assert clip.is_file()
        preview.close()
        assert not clip.exists()
    finally:
        dialog.close()


def test_frame_rate_change_reduces_bitrate_and_estimate(
    app,
    engine,
    tmp_path: Path,
) -> None:
    record = replace(make_record(tmp_path), size_bytes=20_000_000)
    catalog = make_catalog(tmp_path, record)
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        add_segment(dialog, 1.0, 3.0)
        base = dialog._current_export_settings()
        assert base is not None and base.video_bitrate_kbps
        estimate_before = dialog.size_label.text()

        dialog.fps_combo.setCurrentIndex(dialog.fps_combo.findData(15))
        reduced = dialog._current_export_settings()
        assert reduced is not None and reduced.video_bitrate_kbps
        # 15 fps is half of the 30 fps source, so the target bitrate halves.
        assert reduced.video_bitrate_kbps == pytest.approx(
            base.video_bitrate_kbps / 2, rel=0.05
        )
        assert dialog.size_label.text() != estimate_before
    finally:
        dialog.close()


def test_export_summary_shows_actual_size_and_saving(
    app,
    engine,
    monkeypatch,
    tmp_path: Path,
) -> None:
    record = replace(make_record(tmp_path), size_bytes=1_000_000)
    catalog = make_catalog(tmp_path, record)
    make_fake_export(monkeypatch)
    prompts: list[str] = []

    def fake_question(*args, **kwargs):
        prompts.append(str(args[2]))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", staticmethod(fake_question))
    dialog = make_dialog(app, record, catalog, make_settings(tmp_path))
    try:
        dialog.start_button.click()
        assert wait_for(app, lambda: not dialog.is_exporting())
        assert wait_for(app, lambda: bool(prompts))
        prompt = prompts[0]
        assert "导出大小" in prompt
        assert "原视频" in prompt
        assert "节省" in prompt
        assert "导出大小" in dialog.status_label.text()
        assert "节省" in dialog.status_label.text()
    finally:
        dialog.close()
