from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QMouseEvent,
    QPainter,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QStyleOptionViewItem

from photo_manager.gallery import (
    DIRECTORY_ROLE,
    RECORD_ROLE,
    PhotoCardDelegate,
    PhotoPreviewPane,
)
from photo_manager.models import PhotoRecord
from photo_manager.video import generate_hover_frames
from photo_manager.video_player import (
    DEFAULT_STATUS,
    SegmentSlider,
    VideoPlayerWidget,
    format_duration,
)


@pytest.fixture(scope="module")
def video_clip(app, tmp_path_factory) -> Path:
    imageio_ffmpeg = pytest.importorskip("imageio_ffmpeg")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    clip = tmp_path_factory.mktemp("video") / "clip.mp4"
    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=10:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(clip),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("ffmpeg 不可用，跳过视频测试。")
    if result.returncode != 0 or not clip.is_file():
        pytest.skip("无法生成测试视频，跳过视频测试。")
    return clip.resolve()


def wait_until(predicate, timeout_ms: int = 5000) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if predicate():
            return True
        QTest.qWait(20)
    return bool(predicate())


def wait_for_duration(player: VideoPlayerWidget) -> None:
    if not wait_until(lambda: player.duration_ms() > 0):
        pytest.skip("当前机器的 offscreen 后端无法解码视频。")


def video_record(path: Path, **overrides) -> PhotoRecord:
    stat = path.stat()
    values = {
        "path": path,
        "root": path.parent,
        "extension": ".mp4",
        "size_bytes": stat.st_size,
        "modified_ns": stat.st_mtime_ns,
        "media_kind": "video",
        "duration_ms": 1000,
        "width": 320,
        "height": 240,
    }
    values.update(overrides)
    return PhotoRecord(**values)


def test_format_duration() -> None:
    assert format_duration(0) == "00:00"
    assert format_duration(1000) == "00:01"
    assert format_duration(83000) == "01:23"
    assert format_duration(83000, pad_minutes=False) == "1:23"
    assert format_duration(3723000) == "1:02:03"
    assert format_duration(-1000) == "00:00"


def test_player_loads_source_and_clamps_seeks(app, video_clip: Path) -> None:
    player = VideoPlayerWidget()
    player.resize(480, 360)
    duration_spy = QSignalSpy(player.durationChanged)
    player.seek_ms(5000)
    assert player.position_ms() == 0

    player.set_source(video_clip)
    assert player.has_source()
    assert player._loading is True
    assert "加载" in player._status_label.text()
    wait_for_duration(player)
    duration = player.duration_ms()
    assert 900 <= duration <= 1100
    assert duration_spy.count() >= 1
    assert player.position_ms() == 0
    assert not player.is_playing()

    player.seek_ms(-500)
    assert player.position_ms() == 0
    player.seek_ms(duration + 60000)
    assert player.position_ms() == duration
    player.clear()


def test_player_set_source_applies_start_position_and_autoplay(
    app,
    video_clip: Path,
) -> None:
    player = VideoPlayerWidget()
    player.set_source(video_clip, start_ms=300, autoplay=True)
    wait_for_duration(player)
    if not wait_until(lambda: player.is_playing(), 2000):
        pytest.skip("当前机器的 offscreen 后端无法播放视频。")
    if not wait_until(lambda: player.position_ms() >= 300, 2000):
        pytest.skip("当前机器的 offscreen 后端无法跳转到起始位置。")
    assert player.position_ms() >= 300
    player.clear()


def test_player_play_range_stops_at_end(app, video_clip: Path) -> None:
    player = VideoPlayerWidget()
    player.resize(320, 240)
    player.set_source(video_clip)
    wait_for_duration(player)
    range_spy = QSignalSpy(player.stoppedAtRangeEnd)

    player.set_play_range(100, 400)
    if not wait_until(lambda: range_spy.count() > 0):
        pytest.skip("当前机器的 offscreen 后端无法播放视频。")
    wait_until(lambda: not player.is_playing(), 1000)
    assert not player.is_playing()
    assert player.position_ms() == 400
    QTest.qWait(300)
    assert range_spy.count() == 1
    player.clear_play_range()
    player.clear()


def test_player_clear_resets_state(app, video_clip: Path) -> None:
    player = VideoPlayerWidget()
    player.set_source(video_clip)
    wait_for_duration(player)
    player.play()
    player.clear()

    assert not player.has_source()
    assert player.duration_ms() == 0
    assert player.position_ms() == 0
    assert not player.is_playing()
    assert player._status_label.text() == DEFAULT_STATUS
    assert player._stack.currentWidget() is player._status_label


def test_player_volume_status_and_unreadable_media(
    app,
    tmp_path: Path,
) -> None:
    player = VideoPlayerWidget()
    player.set_volume(2.0)
    assert player._volume == 1.0
    player.set_volume(-1.0)
    assert player._volume == 0.0
    if player._audio is not None:
        assert player._audio.volume() == pytest.approx(0.0)
    player.set_status_text("无法播放该视频：测试")
    assert player._status_label.text() == "无法播放该视频：测试"
    assert player._stack.currentWidget() is player._status_label

    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"this is not a video")
    player.set_source(broken)
    if not wait_until(lambda: "无法播放" in player._status_label.text()):
        pytest.skip("当前后端未在 offscreen 下报告媒体错误。")
    assert "无法播放该视频" in player._status_label.text()
    assert player._stack.currentWidget() is player._status_label
    player.clear()


def test_play_while_loading_is_queued_and_pause_cancels(app) -> None:
    player = VideoPlayerWidget()
    player._source = Path("fake.mp4")
    player._media_ready = False
    player._loading = True
    player._error_text = ""
    player.play()
    assert player._pending_play is True
    assert "加载" in player._status_label.text()
    assert player._stack.currentWidget() is player._status_label

    player.pause()
    assert player._pending_play is False

    player.play()
    player._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)
    assert player._media_ready is True
    assert player._loading is False
    assert player._pending_play is False
    assert player._stack.currentWidget() is player._video_widget
    player.clear()


def test_preview_pane_switches_between_photo_and_video(
    app,
    video_clip: Path,
) -> None:
    pane = PhotoPreviewPane()
    pane.resize(500, 400)
    assert pane.video_player.isHidden()

    pane.show_video(video_record(video_clip))
    assert pane.video_player.has_source()
    assert not pane.video_player.isHidden()
    assert not pane.video_player.is_playing()
    assert pane.video_player.parent() is pane

    pixmap = QPixmap(800, 600)
    pixmap.fill(QColor("#335577"))
    pane.set_preview_pixmap(pixmap)
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()

    pane.show_video(video_record(video_clip))
    pane.clear_video()
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()
    pane.clear_preview()
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()


def test_photo_card_delegate_paints_video_badge(app, tmp_path: Path) -> None:
    model = QStandardItemModel()
    video_item = QStandardItem()
    video_item.setData(
        PhotoRecord(
            path=tmp_path / "clip.mp4",
            root=tmp_path,
            extension=".mp4",
            size_bytes=1024,
            modified_ns=1,
            media_kind="video",
            duration_ms=83000,
            width=1280,
            height=720,
        ),
        RECORD_ROLE,
    )
    video_item.setData(False, DIRECTORY_ROLE)
    model.appendRow(video_item)
    delegate = PhotoCardDelegate()
    delegate.set_card_size(QSize(340, 200))
    canvas = QPixmap(340, 200)
    canvas.fill(QColor("#ffffff"))
    painter = QPainter(canvas)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 340, 200)
    delegate.paint(painter, option, model.index(0, 0))
    painter.end()
    assert not canvas.isNull()


def test_segment_slider_paints_click_seeks_and_filters_ranges(app) -> None:
    slider = SegmentSlider()
    slider.resize(400, 20)
    slider.setRange(0, 10_000)
    slider.setValue(4_000)
    slider.set_ranges([(1_000, 3_000), (7_000, 9_000)])
    assert slider.ranges() == [(1_000, 3_000), (7_000, 9_000)]

    image = slider.grab().toImage()
    yellow = 0
    for x in range(0, image.width(), 2):
        for y in range(image.height() // 2 - 4, image.height() // 2 + 4):
            color = image.pixelColor(x, y)
            if color.red() > 200 and 140 < color.green() < 240 and color.blue() < 150:
                yellow += 1
    assert yellow > 20

    slider.set_ranges([(5_000, 5_000), (-1, 2_000), ("x", "y"), (10, 20)])
    assert slider.ranges() == [(10, 20)]
    slider.set_ranges(None)
    assert slider.ranges() == []

    QTest.mouseClick(
        slider,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QPoint(200, 10),
    )
    assert 4_500 <= slider.value() <= 5_500


def test_player_forwards_highlight_ranges(app) -> None:
    player = VideoPlayerWidget()
    player.set_highlight_ranges([(500, 1_500)])
    assert player.highlight_ranges() == [(500, 1_500)]
    player.clear()
    assert player.highlight_ranges() == [(500, 1_500)]


def test_jump_buttons_are_hidden_until_enabled_and_form_a_row(
    app,
    video_clip,
) -> None:
    player = VideoPlayerWidget()
    assert all(button.isHidden() for button in player.jump_buttons)
    player.set_jump_controls_visible(True)
    assert not any(button.isHidden() for button in player.jump_buttons)
    assert [button.text() for button in player.jump_buttons] == ["«", "<", ">", "»"]
    assert all(button.toolTip() for button in player.jump_buttons)
    assert all(button.width() == button.height() for button in player.jump_buttons)
    assert not any(button.isEnabled() for button in player.jump_buttons)

    player.resize(640, 220)
    player.show()
    QTest.qWait(50)
    back_10s, back_frame, forward_frame, forward_10s = player.jump_buttons

    def left(button) -> int:
        return button.mapTo(player, QPoint(0, 0)).x()

    assert left(back_10s) + back_10s.width() == left(back_frame)
    assert left(forward_frame) + forward_frame.width() == left(forward_10s)
    assert left(back_frame) + back_frame.width() <= left(forward_frame)

    player.set_source(video_clip)
    wait_for_duration(player)
    assert all(button.isEnabled() for button in player.jump_buttons)
    player.clear()
    assert not any(button.isEnabled() for button in player.jump_buttons)
    player.set_jump_controls_visible(False)
    assert all(button.isHidden() for button in player.jump_buttons)


def test_playback_speed_combo_offers_rates_and_clamps(app) -> None:
    player = VideoPlayerWidget()
    combo = player.speed_combo
    assert combo.isHidden()
    assert [combo.itemText(index) for index in range(combo.count())] == [
        "0.5x",
        "1x",
        "2x",
        "4x",
    ]
    assert player.playback_rate() == 1.0
    player.speed_up()
    assert player.playback_rate() == 2.0
    player.speed_up()
    assert player.playback_rate() == 4.0
    player.speed_up()
    assert player.playback_rate() == 4.0
    player.speed_down()
    assert player.playback_rate() == 2.0
    player.speed_down()
    player.speed_down()
    assert player.playback_rate() == 0.5
    player.speed_down()
    assert player.playback_rate() == 0.5
    player.set_playback_rate(2.0)
    assert combo.currentIndex() == 2
    player.clear()


def test_player_jumps_steps_frames_and_uses_frame_rate_fallback(
    app,
    video_clip,
) -> None:
    player = VideoPlayerWidget()
    player.set_source(video_clip)
    duration = player.duration_ms() if wait_until(lambda: player.duration_ms() > 0) else 0
    if duration <= 0:
        pytest.skip("当前环境无法解码测试视频")
    player.set_frame_rate(10)
    assert player.effective_frame_rate() == 10
    assert player.frame_duration_ms() == 100

    player.seek_ms(500)
    player.step_frames(1)
    assert player.position_ms() == 600
    player.step_frames(-1)
    assert player.position_ms() == 500
    player.seek_ms(0)
    player.step_frames(-1)
    assert player.position_ms() == 0

    player.jump_ms(10_000)
    assert player.position_ms() == duration
    player.jump_ms(-10_000)
    assert player.position_ms() == 0

    player.set_frame_rate(None)
    assert player.effective_frame_rate() > 0
    player.clear()


def test_hover_previews_are_opt_in_and_use_generated_frames(
    app,
    video_clip,
) -> None:
    player = VideoPlayerWidget()
    player.resize(640, 260)
    player.show()
    player.set_source(video_clip)
    duration = player.duration_ms() if wait_until(lambda: player.duration_ms() > 0) else 0
    if duration <= 0:
        pytest.skip("当前环境无法解码测试视频")

    slider = player.seek_slider
    assert player.hover_previews_enabled() is False
    _hover_move(slider, duration // 2)
    assert not slider.hover_preview_visible()
    assert slider.hover_cache_size() == 0

    player.set_hover_previews_enabled(True)
    _hover_move(slider, duration // 2)
    assert slider.hover_preview_visible()
    assert slider.hover_pixmap_at(duration // 2) is None
    assert slider.hover_cache_size() == 0

    generate_hover_frames(video_clip)
    _hover_move(slider, duration // 2)
    pixmap = slider.hover_pixmap_at(duration // 2)
    assert pixmap is not None and not pixmap.isNull()
    assert slider.hover_preview_visible()
    slider.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not slider.hover_preview_visible()
    player.clear()


def _hover_move(slider, hover_ms: int) -> None:
    x = int(slider.width() * hover_ms / max(1, slider.maximum()))
    local = QPointF(max(2.0, float(x)), slider.height() / 2)
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        local,
        QPointF(slider.mapToGlobal(local.toPoint())),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    slider.mouseMoveEvent(move)
