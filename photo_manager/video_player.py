from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .video import HOVER_FRAME_BUCKET_MS, create_hover_frame, prune_hover_cache

try:  # pragma: no cover - only missing on platforms without Qt Multimedia
    from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget
except ImportError:  # pragma: no cover
    QAudioOutput = QMediaMetaData = QMediaPlayer = QVideoWidget = None  # type: ignore[assignment]

DEFAULT_STATUS = "选择视频以预览"
MULTIMEDIA_MISSING_STATUS = "无法播放该视频：缺少 Qt Multimedia 组件"
JUMP_STEP_MS = 10_000
DEFAULT_FRAME_RATE = 30.0
JUMP_BUTTON_SIZE = QSize(28, 28)
PLAYBACK_RATES = (0.5, 1.0, 2.0, 4.0)
DEFAULT_PLAYBACK_RATE = 1.0


def format_duration(value_ms: int | None, pad_minutes: bool = True) -> str:
    """Format milliseconds as ``[h:]m:ss`` or ``[h:]mm:ss``."""

    total_seconds = max(0, int(value_ms or 0)) // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    if pad_minutes:
        return f"{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


class SegmentSlider(QSlider):
    """Seek slider that paints highlight-segment ranges in yellow."""

    hoverFrameReady = Signal(int, str, int)
    hoverFrameFailed = Signal(int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._ranges: list[tuple[int, int]] = []
        self._hover_source: Path | None = None
        self._hover_cache: dict[int, QPixmap] = {}
        self._hover_pending: set[int] = set()
        self._hover_generation = 0
        self._hover_loads = 0
        self._hover_bucket: int | None = None
        self._hover_popup: QWidget | None = None
        self._hover_image: QLabel | None = None
        self._hover_time: QLabel | None = None
        self.setMouseTracking(True)
        self.hoverFrameReady.connect(self._hover_frame_loaded)
        self.hoverFrameFailed.connect(self._hover_frame_failed)
        self.setMinimumHeight(20)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )

    def set_ranges(self, ranges: object) -> None:
        normalized: list[tuple[int, int]] = []
        for item in ranges or ():  # type: ignore[union-attr]
            try:
                start, end = int(item[0]), int(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            if end > start >= 0:
                normalized.append((start, end))
        if normalized == self._ranges:
            return
        self._ranges = normalized
        self.update()

    def ranges(self) -> list[tuple[int, int]]:
        return list(self._ranges)

    # -- hover frame preview ----------------------------------------------
    def set_hover_source(self, source: Path | None) -> None:
        self._hover_source = Path(source) if source is not None else None
        self._hover_generation += 1
        self._hover_cache.clear()
        self._hover_pending.clear()
        self.hide_hover_preview()

    def hover_pixmap_at(self, at_ms: int) -> QPixmap | None:
        bucket = max(0, int(at_ms)) // HOVER_FRAME_BUCKET_MS
        return self._hover_cache.get(bucket)

    def hover_cache_size(self) -> int:
        return len(self._hover_cache)

    def hover_preview_visible(self) -> bool:
        return self._hover_popup is not None and self._hover_popup.isVisible()

    def hide_hover_preview(self) -> None:
        self._hover_bucket = None
        if self._hover_popup is not None:
            self._hover_popup.hide()

    def _ensure_hover_popup(self) -> None:
        if self._hover_popup is not None:
            return
        popup = QWidget(self, Qt.WindowType.ToolTip)
        popup.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        popup.setStyleSheet(
            "background-color:#202226; color:#e6e9ed;"
            "border:1px solid #3a3f46;"
        )
        layout = QVBoxLayout(popup)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        self._hover_image = QLabel(popup)
        self._hover_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hover_image.setMinimumSize(160, 90)
        self._hover_image.setStyleSheet("border:none;")
        self._hover_time = QLabel("--:--", popup)
        self._hover_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hover_time.setStyleSheet("border:none; color:#aeb6c2;")
        layout.addWidget(self._hover_image)
        layout.addWidget(self._hover_time)
        self._hover_popup = popup

    def _clock_text(self, milliseconds: int) -> str:
        total = max(0, int(milliseconds)) // 1000
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    def _show_hover_at(self, milliseconds: int) -> None:
        if self._hover_source is None or self.maximum() <= 0:
            return
        self._ensure_hover_popup()
        popup = self._hover_popup
        if popup is None:
            return
        bucket = max(0, int(milliseconds)) // HOVER_FRAME_BUCKET_MS
        pixel = self._hover_cache.get(bucket)
        if pixel is None and bucket not in self._hover_pending:
            self._request_hover_frame(bucket)
        if self._hover_image is not None:
            if pixel is not None:
                self._hover_image.setText("")
                self._hover_image.setPixmap(pixel)
            elif self._hover_image.pixmap().isNull():
                self._hover_image.setText("载入预览…")
        if self._hover_time is not None:
            self._hover_time.setText(self._clock_text(bucket * HOVER_FRAME_BUCKET_MS))
        self._hover_bucket = bucket
        track = self._track_rect()
        x = self._position_x(min(max(self.minimum(), milliseconds), self.maximum()), track)
        global_x = self.mapToGlobal(QPoint(x, self.height())).x()
        global_y = self.mapToGlobal(QPoint(0, 0)).y()
        popup.adjustSize()
        popup_x = global_x - popup.width() // 2
        popup_y = global_y - popup.height() - 8
        screen = QGuiApplication.screenAt(QPoint(global_x, global_y))
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            popup_x = max(area.left(), min(popup_x, area.right() - popup.width()))
            popup_y = max(area.top(), popup_y)
        popup.move(popup_x, popup_y)
        popup.show()

    def _request_hover_frame(self, bucket: int) -> None:
        source = self._hover_source
        if source is None:
            return
        at_ms = bucket * HOVER_FRAME_BUCKET_MS
        self._hover_pending.add(bucket)
        generation = self._hover_generation

        def load() -> None:
            try:
                path = create_hover_frame(source, at_ms)
            except Exception:  # noqa: BLE001 - hover preview is best effort
                self.hoverFrameFailed.emit(bucket, generation)
                return
            self.hoverFrameReady.emit(bucket, str(path), generation)

        threading.Thread(
            target=load,
            name="hover-frame",
            daemon=True,
        ).start()

    def _hover_frame_failed(self, bucket: int, generation: int) -> None:
        if generation != self._hover_generation:
            return
        self._hover_pending.discard(bucket)

    def _hover_frame_loaded(
        self,
        bucket: int,
        path: str,
        generation: int,
    ) -> None:
        if generation != self._hover_generation:
            return
        self._hover_pending.discard(bucket)
        pixel = QPixmap(path)
        if pixel.isNull():
            return
        self._hover_cache[bucket] = pixel
        while len(self._hover_cache) > 240:
            self._hover_cache.pop(next(iter(self._hover_cache)))
        self._hover_loads += 1
        if self._hover_loads % 40 == 0:
            prune_hover_cache()
        if self._hover_bucket == bucket and self._hover_image is not None:
            self._hover_image.setText("")
            self._hover_image.setPixmap(pixel)
            if self._hover_popup is not None:
                self._hover_popup.adjustSize()

    def leaveEvent(self, event) -> None:
        self.hide_hover_preview()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self.hide_hover_preview()
        super().hideEvent(event)

    # -- painting ---------------------------------------------------------
    def _track_rect(self) -> QRect:
        return QRect(1, self.height() // 2 - 3, max(1, self.width() - 2), 6)

    def _position_x(self, value: int, track: QRect) -> int:
        minimum, maximum = self.minimum(), self.maximum()
        if maximum <= minimum:
            return track.x()
        ratio = (value - minimum) / (maximum - minimum)
        if self.invertedAppearance():
            ratio = 1.0 - ratio
        ratio = max(0.0, min(1.0, ratio))
        return track.x() + round(ratio * track.width())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = self._track_rect()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#4b515a"))
        painter.drawRoundedRect(track, 3, 3)

        has_range = self.maximum() > self.minimum()
        if has_range:
            progress_x = self._position_x(self.sliderPosition(), track)
            if progress_x > track.x():
                painter.setBrush(QColor("#3f7fc4"))
                painter.drawRoundedRect(
                    QRect(
                        track.x(),
                        track.y(),
                        progress_x - track.x(),
                        track.height(),
                    ),
                    3,
                    3,
                )
            painter.setBrush(QColor("#f2c94c"))
            for start, end in self._ranges:
                left = self._position_x(max(self.minimum(), start), track)
                right = self._position_x(min(self.maximum(), end), track)
                if right - left < 2:
                    right = left + 2
                painter.drawRoundedRect(
                    QRect(
                        left,
                        track.y() - 1,
                        right - left,
                        track.height() + 2,
                    ),
                    2,
                    2,
                )
            handle_x = progress_x
        else:
            handle_x = track.x()
        painter.setPen(QPen(QColor("#9aa4b0"), 1))
        painter.setBrush(QColor("#eef1f5"))
        painter.drawEllipse(QPoint(handle_x, track.center().y()), 5, 5)
        painter.end()

    # -- interaction ------------------------------------------------------
    def _value_at(self, x: float) -> int:
        track = self._track_rect()
        ratio = (x - track.x()) / max(1, track.width())
        ratio = max(0.0, min(1.0, ratio))
        if self.invertedAppearance():
            ratio = 1.0 - ratio
        minimum, maximum = self.minimum(), self.maximum()
        return minimum + round(ratio * (maximum - minimum))

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.maximum() > self.minimum()
        ):
            self.setSliderDown(True)
            self.setSliderPosition(self._value_at(event.position().x()))
            self.sliderPressed.emit()
            self.sliderMoved.emit(self.sliderPosition())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self.isSliderDown() and self.maximum() > self.minimum():
            self.setSliderPosition(self._value_at(event.position().x()))
            self.sliderMoved.emit(self.sliderPosition())
            event.accept()
            return
        if self.maximum() > self.minimum():
            self._show_hover_at(self._value_at(event.position().x()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self.isSliderDown() and event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class VideoPlayerWidget(QWidget):
    """Small reusable video player with a placeholder, controls and seek bar."""

    stoppedAtRangeEnd = Signal()
    positionChanged = Signal(int)
    durationChanged = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source: Path | None = None
        self._player: QMediaPlayer | None = None
        self._audio: QAudioOutput | None = None
        self._video_widget: QVideoWidget | None = None
        self._duration = 0
        self._position = 0
        self._volume = 1.0
        self._range_start: int | None = None
        self._range_end: int | None = None
        self._range_armed = False
        self._pending_start_ms = 0
        self._media_ready = False
        self._user_seeking = False
        self._error_text = ""
        self._frame_rate: float | None = None
        self._jump_controls_visible = False
        self._jump_buttons: list[QPushButton] = []
        self._playback_rate = DEFAULT_PLAYBACK_RATE
        self._build_ui()
        self._build_media()
        self.clear()
        if self._player is None:
            self.set_status_text(MULTIMEDIA_MISSING_STATUS)

    # -- construction -----------------------------------------------------
    def _build_ui(self) -> None:
        self.setMinimumSize(QSize(200, 120))
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet("VideoPlayerWidget { background-color: #202226; }")

        self._status_label = QLabel(DEFAULT_STATUS, self)
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet(
            "color: #d9dde2; background-color: #202226;"
        )

        self._stack = QStackedWidget(self)
        self._stack.addWidget(self._status_label)

        self._play_button = QPushButton("▶", self)
        self._play_button.setToolTip("播放/暂停")
        self._play_button.setFixedSize(JUMP_BUTTON_SIZE)
        self._play_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._play_button.clicked.connect(self.toggle_play)

        self._back_10s_button = self._make_jump_button(
            "«",
            "后退 10 秒（←）",
            lambda: self.jump_ms(-JUMP_STEP_MS),
        )
        self._back_frame_button = self._make_jump_button(
            "<",
            "后退一帧（,）",
            lambda: self.step_frames(-1),
        )
        self._forward_frame_button = self._make_jump_button(
            ">",
            "前进一帧（.）",
            lambda: self.step_frames(1),
        )
        self._forward_10s_button = self._make_jump_button(
            "»",
            "前进 10 秒（→）",
            lambda: self.jump_ms(JUMP_STEP_MS),
        )

        self._speed_combo = QComboBox(self)
        for rate in PLAYBACK_RATES:
            self._speed_combo.addItem(f"{rate:g}x", rate)
        self._speed_combo.setCurrentIndex(
            PLAYBACK_RATES.index(DEFAULT_PLAYBACK_RATE)
        )
        self._speed_combo.setToolTip("播放速度（↑/↓）")
        self._speed_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._speed_combo.setFixedWidth(64)
        self._speed_combo.currentIndexChanged.connect(self._on_speed_changed)
        self._speed_combo.setVisible(self._jump_controls_visible)

        self._seek_slider = SegmentSlider(self)
        self._seek_slider.setRange(0, 0)
        self._seek_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._seek_slider.setMinimumWidth(24)
        self._seek_slider.sliderPressed.connect(self._on_seek_pressed)
        self._seek_slider.sliderMoved.connect(self._on_seek_moved)
        self._seek_slider.sliderReleased.connect(self._on_seek_released)

        self._time_label = QLabel("00:00 / 00:00", self)
        self._time_label.setStyleSheet("color: #d9dde2;")

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self._volume_slider.setRange(0, 100)
        self._volume_slider.setValue(100)
        self._volume_slider.setFixedWidth(64)
        self._volume_slider.setToolTip("音量")
        self._volume_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._volume_slider.valueChanged.connect(self._on_volume_changed)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)
        jump_row = QHBoxLayout()
        jump_row.setContentsMargins(0, 0, 0, 0)
        jump_row.setSpacing(0)
        jump_row.addWidget(self._back_10s_button)
        jump_row.addWidget(self._back_frame_button)
        jump_row.addWidget(self._play_button)
        jump_row.addWidget(self._forward_frame_button)
        jump_row.addWidget(self._forward_10s_button)
        controls.addLayout(jump_row)
        controls.addWidget(self._speed_combo)
        controls.addWidget(self._seek_slider, 1)
        controls.addWidget(self._time_label)
        controls.addWidget(self._volume_slider)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self._stack, 1)
        layout.addLayout(controls)

    def _make_jump_button(
        self,
        text: str,
        tooltip: str,
        callback,
    ) -> QPushButton:
        button = QPushButton(text, self)
        button.setToolTip(tooltip)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setFixedSize(JUMP_BUTTON_SIZE)
        button.clicked.connect(callback)
        button.setVisible(self._jump_controls_visible)
        self._jump_buttons.append(button)
        return button

    def _build_media(self) -> None:
        if QMediaPlayer is None:  # pragma: no cover - no multimedia available
            self._update_controls()
            return
        try:
            self._audio = QAudioOutput(self)
            self._audio.setVolume(self._volume)
        except (RuntimeError, OSError):  # pragma: no cover - no audio device
            self._audio = None
        try:
            self._player = QMediaPlayer(self)
            if self._audio is not None:
                self._player.setAudioOutput(self._audio)
        except (RuntimeError, OSError):  # pragma: no cover - no backend
            self._player = None
            self._update_controls()
            return
        try:
            self._video_widget = QVideoWidget(self)
            self._video_widget.setAspectRatioMode(
                Qt.AspectRatioMode.KeepAspectRatio
            )
            self._video_widget.setMinimumSize(QSize(64, 48))
            self._video_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._stack.addWidget(self._video_widget)
            self._player.setVideoOutput(self._video_widget)
        except (RuntimeError, OSError):  # pragma: no cover - no video output
            self._video_widget = None
        self._player.durationChanged.connect(self._on_duration_changed)
        self._player.positionChanged.connect(self._on_position_changed)
        self._player.playbackStateChanged.connect(
            self._on_playback_state_changed
        )
        self._player.mediaStatusChanged.connect(self._on_media_status_changed)
        self._player.errorOccurred.connect(self._on_error)
        self._update_controls()

    # -- public API -------------------------------------------------------
    def set_source(
        self,
        path: Path | None,
        start_ms: int = 0,
        autoplay: bool = False,
    ) -> None:
        if path is None:
            self.clear()
            return
        source = Path(path)
        self._release_media()
        self._source = source
        self._seek_slider.set_hover_source(source)
        self._error_text = ""
        self._duration = 0
        self._position = max(0, int(start_ms))
        self._pending_start_ms = max(0, int(start_ms))
        self._range_start = None
        self._range_end = None
        self._range_armed = False
        self._media_ready = False
        self._seek_slider.setRange(0, 0)
        self._refresh_time_label()
        if self._player is None:
            self.set_status_text(MULTIMEDIA_MISSING_STATUS)
            return
        if not source.is_file():
            self._show_error("无法播放该视频：文件不存在")
            return
        self._status_label.setText("正在载入视频…")
        self._show_page(self._video_widget or self._status_label)
        self._player.setSource(QUrl.fromLocalFile(str(source)))
        if autoplay:
            self.play()
        self._update_controls()

    def clear(self) -> None:
        self._release_media()
        self._source = None
        self._seek_slider.set_hover_source(None)
        self._duration = 0
        self._position = 0
        self._pending_start_ms = 0
        self._range_start = None
        self._range_end = None
        self._range_armed = False
        self._media_ready = False
        self._user_seeking = False
        self._error_text = ""
        self._seek_slider.setRange(0, 0)
        self._refresh_time_label()
        self._play_button.setText("▶")
        self._play_button.setToolTip("播放/暂停")
        self._status_label.setText(DEFAULT_STATUS)
        self._show_page(self._status_label)
        self._update_controls()

    def play(self) -> None:
        if self._player is None or self._source is None:
            return
        if (
            self._range_armed
            and self._range_end is not None
            and self._position >= self._range_end
        ):
            self.seek_ms(self._range_start or 0)
        self._player.play()

    def pause(self) -> None:
        if self._player is not None:
            self._player.pause()

    def toggle_play(self) -> None:
        if self.is_playing():
            self.pause()
            return
        self.play()

    def is_playing(self) -> bool:
        return (
            self._player is not None
            and self._player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        )

    def seek_ms(self, value: int) -> None:
        clamped = self._clamp_position(value)
        self._position = clamped
        if self._player is not None:
            if self._media_ready:
                self._player.setPosition(clamped)
            else:
                self._pending_start_ms = clamped
        self._refresh_slider()
        self._refresh_time_label()

    def position_ms(self) -> int:
        return self._position

    def duration_ms(self) -> int:
        return self._duration

    def has_source(self) -> bool:
        return self._source is not None

    def set_volume(self, value: float) -> None:
        self._volume = max(0.0, min(1.0, float(value)))
        if self._audio is not None:
            self._audio.setVolume(self._volume)
        self._volume_slider.blockSignals(True)
        self._volume_slider.setValue(round(self._volume * 100))
        self._volume_slider.blockSignals(False)

    def set_highlight_ranges(
        self,
        ranges: object,
    ) -> None:
        """Mark highlight excerpts so they show up as yellow slider ranges."""
        self._seek_slider.set_ranges(ranges)

    def highlight_ranges(self) -> list[tuple[int, int]]:
        return self._seek_slider.ranges()

    @property
    def jump_buttons(self) -> list[QPushButton]:
        return list(self._jump_buttons)

    @property
    def seek_slider(self) -> SegmentSlider:
        return self._seek_slider

    def set_jump_controls_visible(self, visible: bool) -> None:
        """Show the -10s / ±1 frame / +10s buttons (segment editor only)."""
        self._jump_controls_visible = bool(visible)
        for button in self._jump_buttons:
            button.setVisible(self._jump_controls_visible)
        self._speed_combo.setVisible(self._jump_controls_visible)

    @property
    def speed_combo(self) -> QComboBox:
        return self._speed_combo

    def set_playback_rate(self, rate: float) -> None:
        index = PLAYBACK_RATES.index(rate) if rate in PLAYBACK_RATES else -1
        if index >= 0:
            self._speed_combo.setCurrentIndex(index)
        else:
            self._playback_rate = max(0.25, float(rate))
            self._apply_playback_rate()

    def playback_rate(self) -> float:
        return self._playback_rate

    def speed_up(self) -> None:
        index = PLAYBACK_RATES.index(self._playback_rate)
        self._speed_combo.setCurrentIndex(
            min(len(PLAYBACK_RATES) - 1, index + 1)
        )

    def speed_down(self) -> None:
        index = PLAYBACK_RATES.index(self._playback_rate)
        self._speed_combo.setCurrentIndex(max(0, index - 1))

    def _on_speed_changed(self, index: int) -> None:
        rate = PLAYBACK_RATES[max(0, min(len(PLAYBACK_RATES) - 1, index))]
        self._playback_rate = rate
        self._apply_playback_rate()

    def _apply_playback_rate(self) -> None:
        if self._player is not None:
            try:
                self._player.setPlaybackRate(self._playback_rate)
            except (RuntimeError, AttributeError):
                pass

    def set_frame_rate(self, fps: float | None) -> None:
        """Override the frame rate used by single-frame stepping."""
        try:
            value = float(fps) if fps else None
        except (TypeError, ValueError):
            value = None
        self._frame_rate = value if value and value > 0 else None

    def effective_frame_rate(self) -> float:
        if self._frame_rate is not None:
            return self._frame_rate
        if self._player is not None and QMediaMetaData is not None:
            try:
                value = self._player.metaData().value(
                    QMediaMetaData.Key.VideoFrameRate
                )
            except (RuntimeError, TypeError, AttributeError):
                value = None
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
        return DEFAULT_FRAME_RATE

    def frame_duration_ms(self) -> int:
        return max(1, round(1000.0 / self.effective_frame_rate()))

    def step_frames(self, frames: int) -> None:
        if self._source is None or not frames:
            return
        self.seek_ms(
            self._position + int(frames) * self.frame_duration_ms()
        )

    def jump_ms(self, delta_ms: int) -> None:
        if self._source is None or not delta_ms:
            return
        self.seek_ms(self._position + int(delta_ms))

    def set_play_range(self, start_ms: int, end_ms: int) -> None:
        start = max(0, int(start_ms))
        end = int(end_ms)
        if end <= start:
            self.clear_play_range()
            return
        self._range_start = start
        self._range_end = end
        self._range_armed = True
        self.seek_ms(start)
        self.play()

    def clear_play_range(self) -> None:
        self._range_start = None
        self._range_end = None
        self._range_armed = False

    def set_status_text(self, text: str) -> None:
        self._status_label.setText(text)
        if text:
            self._show_page(self._status_label)

    # -- internals --------------------------------------------------------
    def _release_media(self) -> None:
        self._source = None
        if hasattr(self, "_seek_slider"):
            self._seek_slider.set_hover_source(None)
        if self._player is not None:
            self._player.stop()
            self._player.setSource(QUrl())
        self._pending_start_ms = 0
        self._media_ready = False

    def _clamp_position(self, value: int) -> int:
        value = max(0, int(value))
        if self._duration > 0:
            return min(value, self._duration)
        if self._source is None:
            return 0
        return value

    def _show_page(self, widget: QWidget | None) -> None:
        self._stack.setCurrentWidget(widget or self._status_label)

    def _show_error(self, message: str) -> None:
        self._error_text = message
        self._status_label.setText(message)
        self._show_page(self._status_label)
        if self._player is not None:
            self._player.stop()
        self._play_button.setText("▶")

    def _update_controls(self) -> None:
        has_media = self._player is not None and self._source is not None
        self._play_button.setEnabled(has_media)
        for button in self._jump_buttons:
            button.setEnabled(has_media)
        self._seek_slider.setEnabled(has_media and self._duration > 0)
        self._volume_slider.setEnabled(self._audio is not None)

    def _refresh_slider(self) -> None:
        if self._user_seeking:
            return
        self._seek_slider.blockSignals(True)
        self._seek_slider.setRange(0, max(0, self._duration))
        self._seek_slider.setValue(max(0, min(self._position, self._duration)))
        self._seek_slider.blockSignals(False)
        self._seek_slider.update()

    def _refresh_time_label(self, position: int | None = None) -> None:
        current = self._position if position is None else position
        self._time_label.setText(
            f"{format_duration(current)} / {format_duration(self._duration)}"
        )

    def _finish_range(self) -> None:
        if not self._range_armed:
            return
        self._range_armed = False
        if self._player is not None:
            self._player.pause()
        if self._range_end is not None:
            self._position = self._range_end
            if self._player is not None:
                self._player.setPosition(self._range_end)
        self._refresh_slider()
        self._refresh_time_label()
        self.stoppedAtRangeEnd.emit()

    # -- media player slots -----------------------------------------------
    def _on_duration_changed(self, value: int) -> None:
        duration = max(0, int(value))
        self._duration = duration
        self._refresh_slider()
        self._refresh_time_label()
        self._update_controls()
        self.durationChanged.emit(duration)

    def _on_position_changed(self, value: int) -> None:
        if self._user_seeking:
            return
        self._position = max(0, int(value))
        self._refresh_slider()
        self._refresh_time_label()
        if (
            self._range_armed
            and self._range_end is not None
            and self._position >= self._range_end
        ):
            self._finish_range()
        self.positionChanged.emit(self._position)

    def _on_playback_state_changed(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._play_button.setText("⏸" if playing else "▶")
        self._play_button.setToolTip("暂停" if playing else "播放/暂停")

    def _on_media_status_changed(self, status) -> None:
        if self._player is None or self._source is None:
            return
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._show_error(self._error_message())
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._media_ready = True
            self._apply_playback_rate()
            self._update_controls()
            if not self._error_text:
                self._show_page(self._video_widget or self._status_label)
            if self._pending_start_ms:
                pending = self._pending_start_ms
                self._pending_start_ms = 0
                clamped = (
                    min(pending, self._duration)
                    if self._duration > 0
                    else pending
                )
                self._position = clamped
                self._player.setPosition(clamped)
                self._refresh_slider()
                self._refresh_time_label()
            return
        if (
            status == QMediaPlayer.MediaStatus.EndOfMedia
            and self._range_armed
        ):
            self._finish_range()

    def _error_message(self) -> str:
        detail = ""
        if self._player is not None:
            detail = str(self._player.errorString() or "").strip()
        return f"无法播放该视频：{detail or '不支持的视频格式'}"

    def _on_error(self, _error, error_string: str) -> None:
        if self._source is None:
            return
        detail = str(error_string or "").strip() or "不支持的视频格式"
        self._show_error(f"无法播放该视频：{detail}")

    # -- user interaction -------------------------------------------------
    def _on_volume_changed(self, value: int) -> None:
        self.set_volume(value / 100.0)

    def _on_seek_pressed(self) -> None:
        self._user_seeking = True

    def _on_seek_moved(self, value: int) -> None:
        self._refresh_time_label(value)

    def _on_seek_released(self) -> None:
        self._user_seeking = False
        self.seek_ms(self._seek_slider.value())

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Space:
            self.toggle_play()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Comma:
            self.step_frames(-1)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Period:
            self.step_frames(1)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Left:
            self.jump_ms(-JUMP_STEP_MS)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            self.jump_ms(JUMP_STEP_MS)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Up:
            self.speed_up()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Down:
            self.speed_down()
            event.accept()
            return
        super().keyPressEvent(event)
