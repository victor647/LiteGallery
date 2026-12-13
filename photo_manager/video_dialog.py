from __future__ import annotations

import functools
import os
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QPoint,
    QSettings,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from send2trash import send2trash

from .cancellation import CancellationToken, OperationCancelled
from .database import Catalog
from .models import PhotoRecord, VideoExport, VideoSegment
from .sound import play_export_complete_sound
from .video import (
    CONTAINERS,
    HOVER_FRAME_WIDTH,
    QUALITY_LABELS,
    RESOLUTION_PRESETS,
    ClipExportSettings,
    VideoError,
    VideoInfo,
    clip_output_name,
    estimate_export_bytes,
    export_clip,
    ffmpeg_available,
    format_bitrate,
    format_bytes,
    format_clock,
    format_short_duration,
    format_timecode,
    generate_hover_frames,
    parse_short_duration,
    probe_video,
    source_video_bitrate_kbps,
    strip_frames,
    unique_output_path,
    verify_clip,
)
from .video_player import VideoPlayerWidget
from .workers import ProgressReporter, Worker

MIN_SEGMENT_MS = 100
MAX_SEGMENTS = 99
JUMP_SECONDS_MS = 10_000
DEFAULT_MARK_LENGTH_MS = 5_000
PREVIEW_CLIP_MS = 2_000
SEGMENT_FRAME_IDLE_STYLE = (
    "QFrame#playerFrame { border: 2px solid transparent; border-radius: 4px; }"
)
SEGMENT_FRAME_ACTIVE_STYLE = (
    "QFrame#playerFrame { border: 2px solid #f2c94c; border-radius: 4px; }"
)
SEGMENT_FRAME_PENDING_STYLE = (
    "QFrame#playerFrame { border: 2px solid #e5484d; border-radius: 4px; }"
)
SETTINGS_RESOLUTION = "video_export_resolution"
SETTINGS_QUALITY = "video_export_quality"
SETTINGS_CONTAINER = "video_export_container"
SETTINGS_INCLUDE_AUDIO = "video_export_include_audio"
SETTINGS_DELETE_MODE = "video_export_delete_mode"
SETTINGS_FPS = "video_export_fps"
SETTINGS_PLAY_SOUND = "video_export_play_sound"
FPS_CHOICES = (60, 50, 30, 25, 24, 15)
DELETE_MODES = (
    ("trash", "移入回收站"),
    ("permanent", "彻底删除（不可恢复）"),
)

# "original" maps to no resizing, every other preset to its short edge in px.
RESOLUTION_SHORT_EDGES = {
    key: short_edge for key, _label, short_edge in RESOLUTION_PRESETS
}


def slot_guard(method):
    """Make sure no exception ever escapes a Qt slot."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as error:  # noqa: BLE001 - a Qt slot must never raise
            self._report_unexpected_error(error)
            return None

    return wrapper


def _setting_bool(settings: QSettings | None, key: str, default: bool) -> bool:
    if settings is None:
        return default
    try:
        value = settings.value(key, default)
    except Exception:  # noqa: BLE001 - settings backends can fail
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class SegmentTimeTable(QTableWidget):
    """Table whose start/end cells can be dragged vertically to scrub time."""

    timeDragStarted = Signal(int, int)
    timeDragPreviewed = Signal(int, int, int)
    timeDragFinished = Signal()

    DRAG_THRESHOLD_PX = 3
    MS_PER_PIXEL = 100

    def __init__(self, rows: int, columns: int, parent=None) -> None:
        super().__init__(rows, columns, parent)
        self.time_columns: set[int] = set()
        self._drag_pending = False
        self._drag_active = False
        self._drag_row = -1
        self._drag_column = -1
        self._drag_origin = QPoint()
        self._drag_start_ms = 0

    def _time_value(self, row: int, column: int) -> int:
        item = self.item(row, column)
        if item is None:
            return 0
        try:
            return parse_short_duration(item.text())
        except ValueError:
            return 0

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.state() != QAbstractItemView.State.EditingState
        ):
            index = self.indexAt(event.position().toPoint())
            if index.isValid() and index.column() in self.time_columns:
                item = self.item(index.row(), index.column())
                if item is not None:
                    self._drag_pending = True
                    self._drag_row = index.row()
                    self._drag_column = index.column()
                    self._drag_origin = event.position().toPoint()
                    self._drag_start_ms = self._time_value(
                        index.row(), index.column()
                    )
                    self.selectRow(index.row())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pending or self._drag_active:
            point = event.position().toPoint()
            delta = self._drag_origin.y() - point.y()
            if not self._drag_active:
                if abs(delta) < self.DRAG_THRESHOLD_PX:
                    return
                self._drag_active = True
                self.setCursor(Qt.CursorShape.SizeVerCursor)
                self.timeDragStarted.emit(
                    self._drag_row, self._drag_column
                )
            value = self._drag_start_ms + delta * self.MS_PER_PIXEL
            self.timeDragPreviewed.emit(
                self._drag_row, self._drag_column, value
            )
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_pending or self._drag_active:
            was_active = self._drag_active
            self._drag_pending = False
            self._drag_active = False
            self._drag_row = -1
            self._drag_column = -1
            self.unsetCursor()
            super().mouseReleaseEvent(event)
            if was_active:
                self.timeDragFinished.emit()
            return
        super().mouseReleaseEvent(event)


class ExportPreviewDialog(QDialog):
    """Play a short sample rendered with the current export settings."""

    def __init__(self, clip: Path, caption: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("导出效果预览")
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(
                max(900, min(1280, int(available.width() * 0.72))),
                max(560, min(860, int(available.height() * 0.78))),
            )
        else:
            self.resize(1080, 720)
        self._clip: Path | None = Path(clip)
        layout = QVBoxLayout(self)
        caption_label = QLabel(caption, self)
        caption_label.setWordWrap(True)
        caption_label.setStyleSheet("color: #4a5560;")
        layout.addWidget(caption_label)
        self.player = VideoPlayerWidget(self)
        self.player.set_jump_controls_visible(True)
        layout.addWidget(self.player, 1)
        close_button = QPushButton("关闭", self)
        close_button.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_button)
        layout.addLayout(row)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._clip is not None:
            self.player.set_source(self._clip, autoplay=True)

    def closeEvent(self, event) -> None:
        self._release()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._release()
        super().done(result)

    def _release(self) -> None:
        clip = self._clip
        if clip is None:
            return
        self._clip = None
        try:
            self.player.clear()
        except RuntimeError:
            pass
        try:
            clip.unlink(missing_ok=True)
        except OSError:
            pass


class VideoEditorDialog(QDialog):
    """Mark highlight excerpts of one video, export them, then delete source."""

    clipsExported = Signal(object)
    sourceDeleted = Signal(object)
    taskStarted = Signal(str)
    taskProgress = Signal(object)
    taskFinished = Signal(str)

    COLUMN_INDEX = 0
    COLUMN_NAME = 1
    COLUMN_START = 2
    COLUMN_END = 3
    COLUMN_DURATION = 4
    COLUMN_STATUS = 5
    COLUMNS = ("序号", "名称", "起点", "终点", "时长", "状态")

    DEFAULT_RESOLUTION = "original"
    DEFAULT_QUALITY = "original"
    DEFAULT_CONTAINER = "mp4"

    def __init__(
        self,
        record: PhotoRecord,
        catalog: Catalog,
        settings: QSettings,
        thread_pool: QThreadPool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.record = record
        self.catalog = catalog
        self.settings = settings
        self.thread_pool = thread_pool or QThreadPool.globalInstance()
        self.segments: list[VideoSegment] = []
        self._refreshing = False
        self._exporting = False
        self._export_token: CancellationToken | None = None
        self._export_worker: Worker | None = None
        self._export_reporter: ProgressReporter | None = None
        self._preview_exporting = False
        self._preview_token: CancellationToken | None = None
        self._preview_worker: Worker | None = None
        self._preview_reporter: ProgressReporter | None = None
        self._preview_dialog: ExportPreviewDialog | None = None
        self._export_total = 0
        self._export_exported = 0
        self._export_skipped = 0
        self._batch_failures: list[str] = []
        self._batch_new_clips: list[Path] = []
        self._export_full_video = False
        self._full_video_clip: Path | None = None
        self._full_video_output_dir: Path | None = None
        self._full_video_suffix = ".mp4"
        self._full_video_staging: Path | None = None
        self._full_video_dimensions: tuple[int | None, int | None] = (None, None)
        self._probe_error = ""
        self._preview_error = ""
        self._video_panel_user_sized = False
        self._last_export_summary = ""
        self._frame_style = SEGMENT_FRAME_IDLE_STYLE
        self._hover_generating = False
        self._hover_token: CancellationToken | None = None
        self._hover_reporter: ProgressReporter | None = None
        self._pending_row: int | None = None
        self._ffmpeg_ok = bool(ffmpeg_available())
        self.info = self._probe_source()
        self._store_probed_metadata()
        self.duration_ms = self._resolved_duration_ms()
        self.segments = self._load_segments()

        self.setWindowTitle(f"视频剪辑 — {record.path.name}")
        self.resize(1240, 820)
        self.setMinimumSize(960, 620)
        self.setSizeGripEnabled(True)
        self._build_ui()
        self._load_export_settings()
        self._refresh_quality_labels()
        self._refresh_table()
        application = QApplication.instance()
        if application is not None:
            application.installEventFilter(self)
        QTimer.singleShot(0, self._ensure_hover_previews)

    # -- public API -------------------------------------------------------
    def is_exporting(self) -> bool:
        return self._exporting

    def cancel_task(self) -> None:
        """Cancel the running background export from the main window."""
        self._cancel_export()

    # -- loading ----------------------------------------------------------
    def _probe_source(self) -> VideoInfo | None:
        try:
            return probe_video(self.record.path)
        except Exception as error:  # noqa: BLE001 - probing must never crash
            self._probe_error = str(error) or error.__class__.__name__
            return None

    def _store_probed_metadata(self) -> None:
        info = self.info
        if info is None:
            return
        try:
            self.catalog.set_video_metadata(
                self.record.path,
                duration_ms=info.duration_ms,
                width=info.width,
                height=info.height,
            )
        except Exception as error:  # noqa: BLE001 - metadata cache is best effort
            self._probe_error = (
                self._probe_error or f"写入视频信息失败：{error}"
            )

    def _resolved_duration_ms(self) -> int:
        candidates = [
            self.info.duration_ms if self.info is not None else None,
            self.record.duration_ms,
        ]
        for candidate in candidates:
            if candidate and int(candidate) > 0:
                return int(candidate)
        return 0

    def _load_segments(self) -> list[VideoSegment]:
        try:
            return list(self.catalog.video_segments(self.record.path))
        except Exception as error:  # noqa: BLE001 - an unreadable catalog is shown
            self._probe_error = f"读取已有片段失败：{error}"
            return []

    # -- UI construction --------------------------------------------------
    def _build_ui(self) -> None:
        self.player = VideoPlayerWidget(self)
        self.player.setMinimumHeight(240)
        try:
            self.player.set_source(self.record.path, 0, autoplay=False)
        except Exception as error:  # noqa: BLE001 - preview failure is not fatal
            self.player.set_status_text(f"无法预览视频：{error}")
        self.player.set_jump_controls_visible(True)
        self.player.set_hover_previews_enabled(True)
        self.player.set_frame_rate(
            self.info.fps if self.info is not None else None
        )
        self.player.stoppedAtRangeEnd.connect(self._on_play_range_finished)
        self.player.durationChanged.connect(self._on_player_duration_changed)
        self.player.positionChanged.connect(
            self._update_active_segment_indicator
        )

        self.info_label = QLabel(self._source_info_text())
        self.info_label.setWordWrap(True)
        self.info_label.setStyleSheet("color: #55606b;")
        self.info_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        segment_group = self._build_segment_group()
        export_group = self._build_export_group()

        self.player_frame = QFrame(self)
        self.player_frame.setObjectName("playerFrame")
        self.player_frame.setStyleSheet(SEGMENT_FRAME_IDLE_STYLE)
        frame_layout = QVBoxLayout(self.player_frame)
        frame_layout.setContentsMargins(2, 2, 2, 2)
        frame_layout.addWidget(self.player, 1)

        player_panel = QWidget(self)
        player_layout = QVBoxLayout(player_panel)
        player_layout.setContentsMargins(0, 0, 0, 0)
        player_layout.addWidget(self.player_frame, 1)
        player_layout.addWidget(self.info_label)

        self.preview_status = QLabel("", self)
        self.preview_status.setStyleSheet("color: #6b7480;")
        self.preview_status.setWordWrap(True)
        player_layout.addWidget(self.preview_status)

        self.content_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.content_splitter.setChildrenCollapsible(False)
        self.content_splitter.addWidget(player_panel)
        self.content_splitter.addWidget(segment_group)
        self.content_splitter.setStretchFactor(0, 2)
        self.content_splitter.setStretchFactor(1, 1)
        self.content_splitter.setSizes([820, 420])
        self.content_splitter.splitterMoved.connect(
            self._on_content_splitter_moved
        )

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.status_label = QLabel(
            "用标记按钮创建片段；没有片段时将压缩整个视频。",
            self,
        )
        self.status_label.setWordWrap(True)

        bottom = QHBoxLayout()
        bottom.addWidget(self.start_button)
        bottom.addWidget(self.cancel_button)
        bottom.addStretch(1)
        bottom.addWidget(self.save_button)
        bottom.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.content_splitter, 1)
        layout.addWidget(export_group)
        layout.addWidget(self.size_label)
        layout.addWidget(self.ffmpeg_hint)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.status_label)
        layout.addLayout(bottom)
        self._update_controls()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_video_panel()

    def _on_content_splitter_moved(self, *_args) -> None:
        self._video_panel_user_sized = True

    def _video_aspect(self) -> float | None:
        if self.info is not None:
            width = self.info.display_width
            height = self.info.display_height
        else:
            width = self.record.width
            height = self.record.height
        if not width or not height:
            return None
        return width / height

    def _fit_video_panel(self) -> None:
        """Keep the player close to the video aspect ratio to avoid black bars."""
        splitter = getattr(self, "content_splitter", None)
        if (
            splitter is None
            or splitter.count() != 2
            or self._video_panel_user_sized
        ):
            return
        aspect = self._video_aspect()
        if aspect is None:
            return
        total = splitter.width()
        height = splitter.height()
        if total <= 0 or height <= 0:
            return
        minimum_right = 340
        desired = round(height * aspect)
        desired = max(320, min(total - minimum_right, desired))
        current = splitter.sizes()
        if current and abs(current[0] - desired) < 8:
            return
        splitter.setSizes([desired, max(0, total - desired)])

    def _source_info_text(self) -> str:
        duration = format_clock(self.duration_ms if self.duration_ms > 0 else None)
        resolution = "未知"
        if self.info is not None and self.info.resolution is not None:
            width, height = self.info.resolution
            resolution = f"{width}×{height}"
        bitrate = (
            source_video_bitrate_kbps(self.info, self._source_size_bytes())
            if self.info is not None
            else None
        )
        bitrate_text = format_bitrate(bitrate)
        size_text = format_bytes(self._source_size_bytes())
        if self.info is not None:
            return (
                f"时长 {duration} · 分辨率 {resolution}"
                f" · 码率 {bitrate_text} · 大小 {size_text}"
            )
        reason = self._probe_error or "未知原因"
        return (
            f"无法读取视频详情（{reason}） · 目录记录时长 {duration}"
            f" · 码率 {bitrate_text} · 大小 {size_text}"
        )

    def _source_size_bytes(self) -> int:
        candidates = (
            self.record.size_bytes,
            self.info.size_bytes if self.info is not None else None,
        )
        for candidate in candidates:
            if candidate and int(candidate) > 0:
                return int(candidate)
        return 0

    def _make_time_spin(self) -> QDoubleSpinBox:
        spin = QDoubleSpinBox(self)
        spin.setDecimals(1)
        spin.setSingleStep(0.5)
        spin.setKeyboardTracking(False)
        spin.setRange(0.0, self._spin_max_seconds())
        spin.setSuffix(" 秒")
        return spin

    def _spin_max_seconds(self) -> float:
        if self.duration_ms > 0:
            return self.duration_ms / 1000.0
        return 36000.0

    def _build_segment_group(self) -> QGroupBox:
        group = QGroupBox("精选片段", self)
        self.segment_group = group

        self.start_spin = self._make_time_spin()
        self.end_spin = self._make_time_spin()
        self.end_spin.setValue(min(5.0, self._spin_max_seconds()))
        self.set_start_button = QPushButton("标记片段起始", self)
        self.set_start_button.setToolTip("把当前播放位置标记为片段起点（S）")
        self.set_end_button = QPushButton("标记片段末尾", self)
        self.set_end_button.setToolTip("把当前播放位置标记为片段终点（E）")
        self.set_start_button.clicked.connect(self._use_position_as_start)
        self.set_end_button.clicked.connect(self._use_position_as_end)

        edit_grid = QGridLayout()
        edit_grid.addWidget(QLabel("起点", self), 0, 0)
        edit_grid.addWidget(self.start_spin, 0, 1)
        edit_grid.addWidget(QLabel("终点", self), 0, 2)
        edit_grid.addWidget(self.end_spin, 0, 3)
        edit_grid.setColumnStretch(1, 1)
        edit_grid.setColumnStretch(3, 1)

        mark_row = QHBoxLayout()
        mark_row.setSpacing(4)
        mark_row.addWidget(self.set_start_button)
        mark_row.addWidget(self.set_end_button)
        mark_row.addStretch(1)

        self.table = SegmentTimeTable(0, len(self.COLUMNS), self)
        self.table.time_columns = {self.COLUMN_START, self.COLUMN_END}
        self.table.setStyleSheet(
            "QTableWidget::item:selected {"
            " background-color: #ffe38a; color: #202226; }"
        )
        self.table.setHorizontalHeaderLabels(list(self.COLUMNS))
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(150)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(
            self.COLUMN_INDEX, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(
            self.COLUMN_NAME, QHeaderView.ResizeMode.Stretch
        )
        for column in (
            self.COLUMN_START,
            self.COLUMN_END,
            self.COLUMN_DURATION,
            self.COLUMN_STATUS,
        ):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        self.table.itemChanged.connect(self._on_table_item_changed)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.timeDragStarted.connect(self._begin_time_drag)
        self.table.timeDragPreviewed.connect(self._preview_time_drag)
        self.table.timeDragFinished.connect(self._finish_time_drag)

        self.play_button = QPushButton("播放此段", self)
        self.up_button = QPushButton("上移", self)
        self.down_button = QPushButton("下移", self)
        self.delete_button = QPushButton("删除", self)
        self.play_button.clicked.connect(self._on_play_segment)
        self.up_button.clicked.connect(self._on_move_segment_up)
        self.down_button.clicked.connect(self._on_move_segment_down)
        self.delete_button.clicked.connect(self._on_delete_segment)
        actions = QHBoxLayout()
        actions.addWidget(self.play_button)
        actions.addWidget(self.up_button)
        actions.addWidget(self.down_button)
        actions.addWidget(self.delete_button)
        actions.addStretch(1)

        layout = QVBoxLayout(group)
        layout.addLayout(edit_grid)
        layout.addLayout(mark_row)
        layout.addWidget(self.table, 1)
        layout.addLayout(actions)
        return group

    def _build_export_group(self) -> QGroupBox:
        group = QGroupBox("导出设置", self)

        self.resolution_combo = QComboBox(self)
        for key, label, _short_edge in RESOLUTION_PRESETS:
            self.resolution_combo.addItem(label, key)

        self.quality_combo = QComboBox(self)
        for key, label in QUALITY_LABELS:
            self.quality_combo.addItem(label, key)

        self.container_combo = QComboBox(self)
        for container in CONTAINERS:
            self.container_combo.addItem(container.upper(), container)

        self.audio_check = QCheckBox("包含音频", self)
        self.audio_check.setChecked(True)

        self.fps_combo = QComboBox(self)
        self._populate_fps_combo()

        self.preview_export_button = QPushButton("预览画质", self)
        self.preview_export_button.setToolTip(
            "用当前导出设置渲染约 2 秒样例并播放，检查画质"
        )
        self.preview_export_button.clicked.connect(
            self._preview_export_quality
        )

        self.output_edit = QLineEdit(str(self.record.path.parent), self)
        self.browse_button = QPushButton("浏览…", self)
        self.browse_button.clicked.connect(self._browse_output_directory)

        self.delete_mode_combo = QComboBox(self)
        for key, label in DELETE_MODES:
            self.delete_mode_combo.addItem(label, key)

        self.ffmpeg_hint = QLabel(
            "未找到 ffmpeg，无法导出视频片段。请先在“设置”中指定 "
            "ffmpeg.exe，或安装 imageio-ffmpeg 依赖。",
            self,
        )
        self.ffmpeg_hint.setWordWrap(True)
        self.ffmpeg_hint.setStyleSheet("color: #b06000;")
        self.ffmpeg_hint.setVisible(not self._ffmpeg_ok)

        self.size_label = QLabel(self)
        self.size_label.setWordWrap(True)
        self.size_label.setStyleSheet("color: #4a5560;")
        self.size_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        grid = QGridLayout(group)
        grid.addWidget(QLabel("分辨率", self), 0, 0)
        grid.addWidget(self.resolution_combo, 0, 1)
        grid.addWidget(QLabel("质量", self), 0, 2)
        grid.addWidget(self.quality_combo, 0, 3)
        grid.addWidget(QLabel("帧率", self), 0, 4)
        grid.addWidget(self.fps_combo, 0, 5)
        grid.addWidget(QLabel("格式", self), 0, 6)
        grid.addWidget(self.container_combo, 0, 7)
        grid.addWidget(self.audio_check, 0, 8, 1, 2)
        grid.addWidget(self.preview_export_button, 0, 10)
        grid.addWidget(QLabel("输出文件夹", self), 1, 0)
        grid.addWidget(self.output_edit, 1, 1, 1, 3)
        grid.addWidget(self.browse_button, 1, 4)
        grid.addWidget(QLabel("导出后删除原视频", self), 1, 5)
        grid.addWidget(self.delete_mode_combo, 1, 6, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(5, 1)

        for changed in (
            self.resolution_combo.currentIndexChanged,
            self.quality_combo.currentIndexChanged,
            self.container_combo.currentIndexChanged,
            self.audio_check.toggled,
        ):
            changed.connect(self._update_size_labels)
        self.resolution_combo.currentIndexChanged.connect(
            self._refresh_quality_labels
        )
        self.fps_combo.currentIndexChanged.connect(
            self._refresh_quality_labels
        )
        self.fps_combo.currentIndexChanged.connect(
            self._update_size_labels
        )

        self.start_button = QPushButton("开始导出", self)
        self.start_button.clicked.connect(self._start_export)
        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.clicked.connect(self._cancel_export)
        self.save_button = QPushButton("保存片段", self)
        self.save_button.clicked.connect(self._save_and_close)
        self.close_button = QPushButton("关闭", self)
        self.close_button.clicked.connect(self.reject)
        return group

    def _populate_fps_combo(self) -> None:
        source_fps = self.info.fps if self.info is not None else None
        label = "保持原帧率"
        if source_fps:
            label += f"（{source_fps:.0f} fps）"
        self.fps_combo.addItem(label, None)
        for value in FPS_CHOICES:
            if source_fps and value >= source_fps - 0.5:
                continue
            self.fps_combo.addItem(f"{value} fps", value)

    def _load_export_settings(self) -> None:
        resolution = self._setting_text(
            SETTINGS_RESOLUTION,
            self.DEFAULT_RESOLUTION,
        )
        index = self.resolution_combo.findData(resolution)
        if index < 0:
            index = self.resolution_combo.findData(self.DEFAULT_RESOLUTION)
        self.resolution_combo.setCurrentIndex(max(0, index))

        quality = self._setting_text(SETTINGS_QUALITY, self.DEFAULT_QUALITY)
        index = self.quality_combo.findData(quality)
        if index < 0:
            index = self.quality_combo.findData(self.DEFAULT_QUALITY)
        self.quality_combo.setCurrentIndex(max(0, index))

        container = self._setting_text(
            SETTINGS_CONTAINER,
            self.DEFAULT_CONTAINER,
        )
        index = self.container_combo.findData(container)
        if index < 0:
            index = self.container_combo.findData(self.DEFAULT_CONTAINER)
        self.container_combo.setCurrentIndex(max(0, index))

        fps_text = self._setting_text(SETTINGS_FPS, "")
        if fps_text.isdigit():
            index = self.fps_combo.findData(int(fps_text))
            self.fps_combo.setCurrentIndex(max(0, index))
        else:
            self.fps_combo.setCurrentIndex(0)

        self.audio_check.setChecked(
            _setting_bool(self.settings, SETTINGS_INCLUDE_AUDIO, True)
        )
        mode = self._setting_text(SETTINGS_DELETE_MODE, "trash")
        index = self.delete_mode_combo.findData(mode)
        self.delete_mode_combo.setCurrentIndex(max(0, index))

    def _setting_text(self, key: str, default: str) -> str:
        if self.settings is None:
            return default
        try:
            value = self.settings.value(key, default)
        except Exception:  # noqa: BLE001 - settings backends can fail
            return default
        if value is None:
            return default
        return str(value)

    def _save_export_settings(self) -> None:
        if self.settings is None:
            return
        try:
            self.settings.setValue(
                SETTINGS_RESOLUTION, self.resolution_combo.currentData()
            )
            self.settings.setValue(
                SETTINGS_QUALITY, self.quality_combo.currentData()
            )
            self.settings.setValue(
                SETTINGS_CONTAINER, self.container_combo.currentData()
            )
            self.settings.setValue(
                SETTINGS_INCLUDE_AUDIO, self.audio_check.isChecked()
            )
            self.settings.setValue(
                SETTINGS_DELETE_MODE, self.delete_mode_combo.currentData()
            )
            fps_value = self.fps_combo.currentData()
            self.settings.setValue(
                SETTINGS_FPS, "" if fps_value is None else fps_value
            )
            self.settings.sync()
        except Exception as error:  # noqa: BLE001 - settings can fail silently
            self.status_label.setText(f"保存设置失败：{error}")

    # -- segment table ----------------------------------------------------
    def _refresh_table(self, select_row: int | None = None) -> None:
        if self._pending_row is not None and self._pending_row >= len(
            self.segments
        ):
            self._pending_row = None
        if select_row is None:
            select_row = self._selected_row()
        self._refreshing = True
        try:
            self.table.blockSignals(True)
            self.table.setRowCount(len(self.segments))
            for row, segment in enumerate(self.segments):
                status_text = (
                    "待定终点"
                    if self._pending_row == row
                    else self._segment_status(segment)
                )
                values = (
                    f"{row + 1:02d}",
                    segment.label,
                    format_short_duration(segment.start_ms),
                    format_short_duration(segment.end_ms),
                    format_short_duration(segment.duration_ms),
                    status_text,
                )
                for column, text in enumerate(values):
                    item = self.table.item(row, column)
                    if item is None:
                        item = QTableWidgetItem()
                        if column not in {
                            self.COLUMN_NAME,
                            self.COLUMN_START,
                            self.COLUMN_END,
                        }:
                            item.setFlags(
                                item.flags() & ~Qt.ItemFlag.ItemIsEditable
                            )
                        self.table.setItem(row, column, item)
                    item.setText(text)
        finally:
            self.table.blockSignals(False)
            self._refreshing = False
        if 0 <= select_row < len(self.segments):
            self.table.selectRow(select_row)
            item = self.table.item(select_row, 0)
            if item is not None:
                self.table.scrollToItem(item)
        self._update_controls()
        self._update_highlight_ranges()
        self._update_size_labels()
        self._update_active_segment_indicator()

    def _segment_status(self, segment: VideoSegment) -> str:
        clip = segment.output_path
        if clip is None:
            return "未导出"
        if clip.is_file():
            return "已导出"
        return "文件缺失"

    def _selected_row(self) -> int:
        model = self.table.selectionModel()
        if model is not None:
            rows = model.selectedRows()
            if rows:
                return rows[0].row()
        return self.table.currentRow()

    def _segment_row(self, segment: VideoSegment) -> int:
        for row, current in enumerate(self.segments):
            if current is segment:
                return row
        for row, current in enumerate(self.segments):
            if (current.start_ms, current.end_ms) == (
                segment.start_ms,
                segment.end_ms,
            ):
                return row
        return -1

    def _segment_label(self, segment: VideoSegment, index: int) -> str:
        label = segment.label.strip()
        return label or f"片段{index:02d}"

    # -- control state ----------------------------------------------------
    def _update_controls(self) -> None:
        if not hasattr(self, "start_button"):
            return
        exporting = self._exporting
        row = self._selected_row()
        has_selection = 0 <= row < len(self.segments)

        busy = exporting or self._preview_exporting
        self.start_button.setEnabled(self._ffmpeg_ok and not busy)
        self.preview_export_button.setEnabled(self._ffmpeg_ok and not busy)
        self.start_button.setText(
            "开始导出" if self.segments else "压缩整个视频"
        )
        self.start_button.setToolTip(
            "导出选中的精彩片段"
            if self.segments
            else "未添加片段：按当前导出设置压缩转码整个视频"
        )
        self.cancel_button.setEnabled(exporting)
        self.save_button.setEnabled(not exporting)
        self.close_button.setEnabled(True)
        self.start_spin.setEnabled(not exporting)
        self.end_spin.setEnabled(not exporting)
        self.set_start_button.setEnabled(not exporting)
        self.set_end_button.setEnabled(not exporting)
        self.play_button.setEnabled(has_selection)
        self.up_button.setEnabled(not exporting and has_selection and row > 0)
        self.down_button.setEnabled(
            not exporting
            and has_selection
            and row < len(self.segments) - 1
        )
        self.delete_button.setEnabled(not exporting and has_selection)
        self.table.setEnabled(not exporting)
        for widget in (
            self.resolution_combo,
            self.quality_combo,
            self.container_combo,
            self.audio_check,
            self.output_edit,
            self.browse_button,
            self.delete_mode_combo,
        ):
            widget.setEnabled(not exporting)
        self.delete_mode_combo.setEnabled(self._ffmpeg_ok and not exporting)
        self.segment_group.setTitle(
            f"精选片段（共 {len(self.segments)} 段，最多 {MAX_SEGMENTS} 段）"
        )

    # -- segment editing --------------------------------------------------
    def _validate_segment(self, start_ms: int, end_ms: int) -> str:
        if start_ms < 0:
            return "片段起点不能为负数。"
        if end_ms <= start_ms:
            return "片段终点必须晚于起点。"
        if self.duration_ms > 0 and end_ms > self.duration_ms:
            return (
                "片段终点超出视频时长"
                f"（{format_timecode(self.duration_ms)}）。"
            )
        if end_ms - start_ms < MIN_SEGMENT_MS:
            return "片段时长至少为 0.1 秒。"
        return ""

    @slot_guard
    def _use_position_as_start(self) -> None:
        position_ms = round(self._player_position_seconds() * 1000)
        self.start_spin.setValue(position_ms / 1000.0)
        if (
            self._pending_row is not None
            and 0 <= self._pending_row < len(self.segments)
        ):
            segment = self.segments[self._pending_row]
            end_ms = segment.end_ms
            if end_ms <= position_ms:
                end_ms = (
                    self.duration_ms
                    if self.duration_ms > 0
                    else position_ms + DEFAULT_MARK_LENGTH_MS
                )
            if self.duration_ms > 0:
                end_ms = min(end_ms, self.duration_ms)
            if end_ms <= position_ms:
                self.status_label.setText("当前位置已接近视频结尾，无法标记起点。")
                return
            self.segments[self._pending_row] = replace(
                segment,
                start_ms=position_ms,
                end_ms=end_ms,
            )
            self.end_spin.setValue(end_ms / 1000.0)
            self._refresh_table(select_row=self._pending_row)
            self._flash_segment_row(self._pending_row)
            self.status_label.setText(
                f"已更新片段{self._pending_row + 1:02d}起点："
                f"{format_short_duration(position_ms)}"
            )
            return
        segment, error_text = self._marked_segment(
            start_ms=position_ms,
            end_ms=None,
        )
        if segment is None:
            self.status_label.setText(error_text or "无法标记片段起点。")
            return
        self.segments.append(segment)
        index = len(self.segments) - 1
        self._pending_row = index
        self.end_spin.setValue(segment.end_ms / 1000.0)
        self._refresh_table(select_row=index)
        self._flash_segment_row(index)
        self.status_label.setText(
            f"已标记片段{index + 1:02d}起点："
            f"{format_short_duration(segment.start_ms)}；"
            "等待标记终点…"
        )

    @slot_guard
    def _use_position_as_end(self) -> None:
        position_ms = round(self._player_position_seconds() * 1000)
        self.end_spin.setValue(position_ms / 1000.0)
        if (
            self._pending_row is not None
            and 0 <= self._pending_row < len(self.segments)
        ):
            segment = self.segments[self._pending_row]
            error_text = self._validate_segment(segment.start_ms, position_ms)
            if error_text:
                self.status_label.setText(error_text)
                return
            self.segments[self._pending_row] = replace(
                segment,
                end_ms=position_ms,
            )
            row = self._pending_row
            self._pending_row = None
            self._refresh_table(select_row=row)
            self._flash_segment_row(row)
            self.status_label.setText(
                f"片段{row + 1:02d}已完整："
                f"{format_short_duration(segment.start_ms)} – "
                f"{format_short_duration(position_ms)}"
            )
            return
        segment, error_text = self._marked_segment(
            start_ms=None,
            end_ms=position_ms,
        )
        if segment is None:
            self.status_label.setText(error_text or "无法标记片段终点。")
            return
        self.segments.append(segment)
        index = len(self.segments) - 1
        self.start_spin.setValue(segment.start_ms / 1000.0)
        self._refresh_table(select_row=index)
        self._flash_segment_row(index)
        self.status_label.setText(
            f"已标记片段{index + 1:02d}终点："
            f"{format_short_duration(segment.end_ms)}"
        )

    def _marked_segment(
        self,
        start_ms: int | None,
        end_ms: int | None,
    ) -> tuple[VideoSegment | None, str]:
        """Build a segment from one marked endpoint and a default length."""
        duration = max(0, self.duration_ms)
        if start_ms is not None:
            start = max(0, int(start_ms))
            if duration:
                start = min(start, max(0, duration - MIN_SEGMENT_MS))
            # A marked start runs to the next existing clip (or the video end)
            # until the end is set.
            fallback = duration if duration else start + DEFAULT_MARK_LENGTH_MS
            end = self._next_segment_start(start, fallback)
        elif end_ms is not None:
            end = max(0, int(end_ms))
            if duration:
                end = min(end, duration)
            # A marked end starts after the previous clip (or at the video start).
            start = self._previous_segment_end(end)
        else:
            return None, "没有可用的标记时间。"
        error_text = self._validate_segment(start, end)
        if error_text:
            return None, error_text
        index = len(self.segments) + 1
        label = f"片段{index:02d}"
        return VideoSegment(start, end, label=label), ""

    def _previous_segment_end(self, position_ms: int) -> int:
        """End of the last existing clip at or before the position (else 0)."""
        candidates = [
            segment.end_ms
            for segment in self.segments
            if segment.end_ms <= position_ms
        ]
        return max(candidates, default=0)

    def _next_segment_start(self, position_ms: int, fallback: int) -> int:
        """Start of the first existing clip at or after the position."""
        candidates = [
            segment.start_ms
            for segment in self.segments
            if segment.start_ms >= position_ms
        ]
        return min(candidates, default=fallback)

    def _flash_segment_row(self, row: int) -> None:
        """Briefly highlight a freshly marked row so the change is obvious."""
        if row < 0 or row >= self.table.rowCount():
            return
        self.table.blockSignals(True)
        try:
            for column in range(len(self.COLUMNS)):
                item = self.table.item(row, column)
                if item is not None:
                    item.setBackground(QColor("#fff3c4"))
        finally:
            self.table.blockSignals(False)
        QTimer.singleShot(900, lambda row=row: self._clear_row_flash(row))

    def _clear_row_flash(self, row: int) -> None:
        if row < 0 or row >= self.table.rowCount():
            return
        self.table.blockSignals(True)
        try:
            for column in range(len(self.COLUMNS)):
                item = self.table.item(row, column)
                if item is not None:
                    item.setBackground(QBrush())
        finally:
            self.table.blockSignals(False)

    def _player_position_seconds(self) -> float:
        try:
            return max(0.0, self.player.position_ms() / 1000.0)
        except Exception:  # noqa: BLE001 - player may already be torn down
            return 0.0

    def position_in_segment(self) -> bool:
        position = self.player.position_ms()
        return any(
            segment.start_ms <= position <= segment.end_ms
            for segment in self.segments
        )

    def _update_active_segment_indicator(self, *_args) -> None:
        """Red frame while marking is pending, yellow inside a finished clip."""
        if self._pending_row is not None:
            style = SEGMENT_FRAME_PENDING_STYLE
        elif self.position_in_segment():
            style = SEGMENT_FRAME_ACTIVE_STYLE
        else:
            style = SEGMENT_FRAME_IDLE_STYLE
        if style == self._frame_style:
            return
        self._frame_style = style
        frame = getattr(self, "player_frame", None)
        if frame is not None:
            frame.setStyleSheet(style)

    # -- keyboard shortcuts -------------------------------------------------
    @staticmethod
    def _is_inside_spinbox(widget) -> bool:
        if isinstance(widget, QAbstractSpinBox):
            return True
        parent = widget.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractSpinBox):
                return True
            parent = parent.parentWidget()
        return False

    def _mark_shortcuts_blocked(self) -> bool:
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if isinstance(focus, QPlainTextEdit):
            return True
        if isinstance(focus, QComboBox):
            return True
        if isinstance(focus, QLineEdit):
            return not self._is_inside_spinbox(focus)
        if isinstance(focus, QAbstractItemView):
            return focus.state() == QAbstractItemView.State.EditingState
        return False

    def _arrow_shortcuts_blocked(self) -> bool:
        if self._mark_shortcuts_blocked():
            return True
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if isinstance(focus, QAbstractItemView):
            return True
        return self._is_inside_spinbox(focus)

    def eventFilter(self, watched, event) -> bool:
        if event.type() != QEvent.Type.KeyPress or not self.isVisible():
            return super().eventFilter(watched, event)
        application = QApplication.instance()
        if application is not None:
            modal = application.activeModalWidget()
            if modal is not None and modal is not self:
                return super().eventFilter(watched, event)
        key = event.key()
        # Up/Down always control playback speed, even with the table or a
        # spin box focused.
        if key == Qt.Key.Key_Up:
            self.player.speed_up()
            return True
        if key == Qt.Key.Key_Down:
            self.player.speed_down()
            return True
        if not self._mark_shortcuts_blocked():
            if key == Qt.Key.Key_Space:
                self._toggle_playback()
                return True
            if key == Qt.Key.Key_S:
                self._use_position_as_start()
                return True
            if key == Qt.Key.Key_E:
                self._use_position_as_end()
                return True
        if not self._arrow_shortcuts_blocked():
            if key == Qt.Key.Key_Left:
                self.player.jump_ms(-JUMP_SECONDS_MS)
                return True
            if key == Qt.Key.Key_Right:
                self.player.jump_ms(JUMP_SECONDS_MS)
                return True
        return super().eventFilter(watched, event)

    def _toggle_playback(self) -> None:
        """Space pauses a running preview and resumes from where it stopped."""
        if self.player.is_playing():
            self.player.pause()
            self.status_label.setText("已暂停。")
            return
        self.player.play()
        if self.player.is_playing():
            self.status_label.setText("正在播放。")

    @slot_guard
    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._refreshing:
            return
        row = item.row()
        if not 0 <= row < len(self.segments):
            return
        column = item.column()
        if column == self.COLUMN_NAME:
            self.segments[row] = replace(
                self.segments[row], label=item.text().strip()
            )
            return
        if column in (self.COLUMN_START, self.COLUMN_END):
            self._apply_time_edit(row, column, item.text())

    def _apply_time_edit(self, row: int, column: int, text: str) -> None:
        """Apply a manually typed start/end time from the segment table."""
        try:
            value_ms = parse_short_duration(text)
        except ValueError:
            self.status_label.setText(
                "无法识别的时间格式，请使用如 1m34s、94.5s 或 1:34。"
            )
            self._refresh_table(select_row=row)
            return
        segment = self.segments[row]
        start_ms = (
            value_ms if column == self.COLUMN_START else segment.start_ms
        )
        end_ms = value_ms if column == self.COLUMN_END else segment.end_ms
        error_text = self._validate_segment(start_ms, end_ms)
        if error_text:
            self.status_label.setText(error_text)
            self._refresh_table(select_row=row)
            return
        candidate = replace(segment, start_ms=start_ms, end_ms=end_ms)
        self.segments[row] = candidate
        if column == self.COLUMN_END and self._pending_row == row:
            self._pending_row = None
        self.status_label.setText(
            f"片段{row + 1:02d}时间已更新："
            f"{format_short_duration(candidate.start_ms)} – "
            f"{format_short_duration(candidate.end_ms)}"
        )
        self._refresh_table(select_row=row)
        self._flash_segment_row(row)

    # -- drag time cells ---------------------------------------------------
    def _begin_time_drag(self, row: int, column: int) -> None:
        if not 0 <= row < len(self.segments):
            return
        try:
            self.player.pause()
        except RuntimeError:
            pass
        segment = self.segments[row]
        position = (
            segment.start_ms
            if column == self.COLUMN_START
            else segment.end_ms
        )
        self.player.seek_ms(position)
        target = "起点" if column == self.COLUMN_START else "终点"
        self.status_label.setText(f"拖动中：调整片段{row + 1:02d}{target}…")

    def _preview_time_drag(
        self,
        row: int,
        column: int,
        value_ms: int,
    ) -> None:
        if not 0 <= row < len(self.segments):
            return
        segment = self.segments[row]
        duration = self.duration_ms if self.duration_ms > 0 else None
        if column == self.COLUMN_START:
            upper = max(0, segment.end_ms - MIN_SEGMENT_MS)
            value = max(0, min(int(value_ms), upper))
            candidate = replace(segment, start_ms=value)
        else:
            lower = segment.start_ms + MIN_SEGMENT_MS
            upper = (
                duration
                if duration is not None
                else max(lower, int(value_ms))
            )
            value = max(lower, min(int(value_ms), upper))
            candidate = replace(segment, end_ms=value)
        self.player.seek_ms(value)
        if candidate == segment:
            return
        self.segments[row] = candidate
        if column == self.COLUMN_END and self._pending_row == row:
            self._pending_row = None
        self._refresh_table(select_row=row)
        self.status_label.setText(
            f"片段{row + 1:02d}："
            f"{format_short_duration(candidate.start_ms)} – "
            f"{format_short_duration(candidate.end_ms)}"
        )

    def _finish_time_drag(self) -> None:
        self.status_label.setText("片段时间已调整。")
        self._persist_segments()

    @slot_guard
    def _on_selection_changed(self) -> None:
        self._update_controls()

    @slot_guard
    def _on_play_segment(self) -> None:
        row = self._selected_row()
        self._play_segment_row(row)

    def _play_segment_row(self, row: int) -> None:
        if not 0 <= row < len(self.segments):
            return
        self.table.selectRow(row)
        segment = self.segments[row]
        try:
            self.player.set_play_range(segment.start_ms, segment.end_ms)
        except Exception as error:  # noqa: BLE001 - preview is best effort
            self.status_label.setText(f"无法播放片段：{error}")
            return
        self.status_label.setText(
            f"正在播放{self._segment_label(segment, row + 1)}："
            f"{format_short_duration(segment.start_ms)} – "
            f"{format_short_duration(segment.end_ms)}"
        )

    @slot_guard
    def _on_play_range_finished(self) -> None:
        self.player.clear_play_range()
        self.status_label.setText("片段播放结束。")

    @slot_guard
    def _on_player_duration_changed(self, duration: int) -> None:
        if duration <= 0 or self.duration_ms > 0:
            return
        self.duration_ms = int(duration)
        maximum = self._spin_max_seconds()
        for spin in (self.start_spin, self.end_spin):
            spin.setMaximum(maximum)
        self._update_highlight_ranges()
        self._update_size_labels()

    @slot_guard
    def _on_move_segment_up(self) -> None:
        row = self._selected_row()
        if row <= 0 or row >= len(self.segments):
            return
        segment = self.segments.pop(row)
        self.segments.insert(row - 1, segment)
        if self._pending_row is not None:
            if self._pending_row == row:
                self._pending_row = row - 1
            elif self._pending_row == row - 1:
                self._pending_row = row
        self._refresh_table(select_row=row - 1)

    @slot_guard
    def _on_move_segment_down(self) -> None:
        row = self._selected_row()
        if row < 0 or row >= len(self.segments) - 1:
            return
        segment = self.segments.pop(row)
        self.segments.insert(row + 1, segment)
        if self._pending_row is not None:
            if self._pending_row == row:
                self._pending_row = row + 1
            elif self._pending_row == row + 1:
                self._pending_row = row
        self._refresh_table(select_row=row + 1)

    @slot_guard
    def _on_delete_segment(self) -> None:
        row = self._selected_row()
        if not 0 <= row < len(self.segments):
            return
        self.segments.pop(row)
        if self._pending_row is not None:
            if self._pending_row == row:
                self._pending_row = None
            elif self._pending_row > row:
                self._pending_row -= 1
        self.status_label.setText("已删除片段。")
        self._refresh_table(
            select_row=min(row, len(self.segments) - 1)
            if self.segments
            else None
        )

    # -- export settings --------------------------------------------------
    @slot_guard
    def _browse_output_directory(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self,
            "选择片段输出文件夹",
            self.output_edit.text().strip() or str(self.record.path.parent),
        )
        if directory:
            self.output_edit.setText(directory)

    def _output_directory(self) -> Path | None:
        text = self.output_edit.text().strip()
        if not text:
            self.status_label.setText("请先选择输出文件夹。")
            return None
        directory = Path(text).expanduser()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.status_label.setText(f"无法创建输出文件夹：{error}")
            return None
        if not directory.is_dir():
            self.status_label.setText("输出文件夹无效。")
            return None
        return directory

    def _export_info(self) -> VideoInfo:
        if self.info is not None:
            return self.info
        return VideoInfo(
            duration_ms=self.duration_ms or None,
            width=self.record.width,
            height=self.record.height,
        )

    def _current_export_settings(self) -> ClipExportSettings | None:
        resolution_key = self.resolution_combo.currentData() or "original"
        short_edge = RESOLUTION_SHORT_EDGES.get(resolution_key)
        quality = self.quality_combo.currentData() or self.DEFAULT_QUALITY
        container = self.container_combo.currentData() or self.DEFAULT_CONTAINER
        try:
            settings = ClipExportSettings.for_short_edge(
                short_edge,
                self._export_info(),
                quality=str(quality),
                include_audio=self.audio_check.isChecked(),
                container=str(container),
                source_size_bytes=self._source_size_bytes(),
                fps=self.fps_combo.currentData(),
            )
            settings.validate()
        except (ValueError, VideoError):
            return None
        return settings

    def _build_export_settings(self) -> ClipExportSettings | None:
        settings = self._current_export_settings()
        if settings is None:
            self.status_label.setText(
                "导出设置无效，请检查分辨率、质量和格式。"
            )
        return settings

    def _refresh_quality_labels(self, *_args) -> None:
        if not hasattr(self, "quality_combo"):
            return
        info = self._export_info()
        short_edge = RESOLUTION_SHORT_EDGES.get(
            self.resolution_combo.currentData() or self.DEFAULT_RESOLUTION
        )
        source_size = self._source_size_bytes()
        current = self.quality_combo.currentData() or self.DEFAULT_QUALITY
        fps = (
            self.fps_combo.currentData()
            if hasattr(self, "fps_combo")
            else None
        )
        for index, (key, label) in enumerate(QUALITY_LABELS):
            settings = ClipExportSettings.for_short_edge(
                short_edge,
                info,
                quality=key,
                source_size_bytes=source_size,
                fps=fps,
            )
            bitrate = settings.video_bitrate_kbps
            self.quality_combo.setItemText(
                index,
                f"{label} · {format_bitrate(bitrate)}" if bitrate else label,
            )
        position = self.quality_combo.findData(current)
        if position >= 0:
            self.quality_combo.setCurrentIndex(position)

    # -- hover thumbnail pre-generation ------------------------------------
    def _ensure_hover_previews(self) -> None:
        frames = strip_frames(self.record.path, HOVER_FRAME_WIDTH)
        if frames:
            self._set_hover_ready(len(frames))
            return
        if not self._ffmpeg_ok:
            self.preview_status.setText("未找到 ffmpeg，无法生成悬浮预览")
            return
        self._start_hover_preview_generation()

    def _set_hover_ready(self, count: int) -> None:
        self.preview_status.setText(f"悬浮预览已就绪（{count} 帧）")

    def _start_hover_preview_generation(self) -> None:
        if self._hover_generating or not self._ffmpeg_ok:
            return
        self._hover_generating = True
        token = CancellationToken()
        self._hover_token = token
        self.preview_status.setText("正在生成悬浮预览…")
        reporter = ProgressReporter(self)
        reporter.changed.connect(self._on_hover_progress)
        self._hover_reporter = reporter
        source = self.record.path

        def task() -> list[Path]:
            return generate_hover_frames(
                source,
                HOVER_FRAME_WIDTH,
                progress=reporter.report,
                token=token,
            )

        worker = Worker(task)
        worker.signals.finished.connect(self._hover_generation_finished)
        worker.signals.failed.connect(self._hover_generation_failed)
        worker.signals.cancelled.connect(self._hover_generation_cancelled)
        self.thread_pool.start(worker)

    def _on_hover_progress(self, value: object) -> None:
        try:
            fraction = float(value)
        except (TypeError, ValueError):
            return
        percent = int(max(0.0, min(1.0, fraction)) * 100)
        self.preview_status.setText(f"正在生成悬浮预览 {percent}%…")

    def _hover_generation_finished(self, frames: object) -> None:
        self._hover_generating = False
        self._hover_token = None
        self._cleanup_hover_reporter()
        count = len(frames) if isinstance(frames, list) else 0
        if count:
            self._set_hover_ready(count)
        else:
            self.preview_status.setText("未生成悬浮预览")

    def _hover_generation_failed(self, message: str) -> None:
        self._hover_generating = False
        self._hover_token = None
        self._cleanup_hover_reporter()
        self.preview_status.setText(f"悬浮预览生成失败：{message}")

    def _hover_generation_cancelled(self) -> None:
        self._hover_generating = False
        self._hover_token = None
        self._cleanup_hover_reporter()
        self.preview_status.setText("已取消生成悬浮预览")

    def _cleanup_hover_reporter(self) -> None:
        reporter = self._hover_reporter
        self._hover_reporter = None
        if reporter is None:
            return
        try:
            reporter.changed.disconnect(self._on_hover_progress)
        except (RuntimeError, TypeError):
            pass
        reporter.deleteLater()

    # -- size estimate and slider markers ---------------------------------
    def _update_highlight_ranges(self) -> None:
        self.player.set_highlight_ranges(
            [(segment.start_ms, segment.end_ms) for segment in self.segments]
        )

    def _estimate_export_bytes(self) -> int | None:
        if not self._ffmpeg_ok:
            return None
        settings = self._current_export_settings()
        if settings is None:
            return None
        if self.segments:
            total_ms = sum(segment.duration_ms for segment in self.segments)
        else:
            # No excerpts: the estimate covers compressing the whole video.
            total_ms = self.duration_ms
        if total_ms <= 0:
            return None
        try:
            return estimate_export_bytes(
                self._export_info(),
                self._source_size_bytes(),
                total_ms,
                settings,
            )
        except (ValueError, VideoError):
            return None

    def _update_size_labels(self, *_args) -> None:
        if not hasattr(self, "size_label"):
            return
        if self.segments:
            total_ms = sum(segment.duration_ms for segment in self.segments)
            estimate = self._estimate_export_bytes()
            estimate_text = (
                f"约 {format_bytes(estimate)}" if estimate else "无法估算"
            )
            text = (
                f"精选片段：{len(self.segments)} 段"
                f"，共 {format_clock(total_ms)}"
                f" · 预估导出大小：{estimate_text}"
            )
        else:
            duration = max(0, self.duration_ms)
            estimate = self._estimate_export_bytes()
            estimate_text = (
                f"约 {format_bytes(estimate)}" if estimate else "无法估算"
            )
            duration_text = (
                f"整段视频（{format_clock(duration)}）"
                if duration
                else "整段视频"
            )
            text = (
                f"未添加片段：导出时将压缩转码{duration_text}"
                f" · 预估导出大小：{estimate_text}"
            )
        self.size_label.setText(text)

    # -- export batch -----------------------------------------------------
    @slot_guard
    def _start_export(self) -> None:
        if self._exporting:
            self.status_label.setText("已有导出任务正在进行，请等待完成。")
            return
        if self._preview_exporting:
            self.status_label.setText("正在渲染导出预览，请稍候。")
            return
        if not self._ffmpeg_ok:
            self.status_label.setText(
                "未找到 ffmpeg，无法导出视频片段。请先在“设置”中指定 "
                "ffmpeg.exe，或安装 imageio-ffmpeg 依赖。"
            )
            return
        full_video = not self.segments
        if full_video and self.duration_ms <= 0:
            self.status_label.setText("无法读取视频时长，无法压缩整个视频。")
            return
        for index, segment in enumerate(self.segments, start=1):
            if self.duration_ms > 0 and segment.end_ms > self.duration_ms:
                self.status_label.setText(
                    f"片段{index:02d} 超出视频时长，请修正后再导出。"
                )
                return
        export_segments = (
            [VideoSegment(0, self.duration_ms, label="整个视频")]
            if full_video
            else list(self.segments)
        )
        output_dir = self._output_directory()
        if output_dir is None:
            return
        export_settings = self._build_export_settings()
        if export_settings is None:
            return
        self._save_export_settings()

        self._exporting = True
        self._export_token = CancellationToken()
        self._export_total = len(export_segments)
        self._export_exported = 0
        self._export_skipped = 0
        self._batch_failures = []
        self._batch_new_clips = []
        self._export_full_video = full_video
        self._full_video_clip = None
        self._full_video_staging = None
        self._full_video_output_dir = output_dir
        self._full_video_suffix = export_settings.suffix
        self._full_video_dimensions = (None, None)
        staging_path: Path | None = None
        if full_video:
            staging_path = output_dir / (
                f".{self.record.path.stem}."
                f"{uuid.uuid4().hex[:8]}.tmp{export_settings.suffix}"
            )
            self._full_video_staging = staging_path
        self.progress_bar.setValue(0)
        self._stop_preview()
        self._update_controls()
        self.status_label.setText(
            "正在压缩整个视频…"
            if full_video
            else f"正在导出 1/{self._export_total}…"
        )
        self.taskStarted.emit(
            "压缩整个视频" if full_video else "导出视频片段"
        )
        self._spawn_export_worker(
            export_segments,
            export_settings,
            output_dir,
            full_video=full_video,
            staging_path=staging_path,
        )

    def _spawn_export_worker(
        self,
        segments: list[VideoSegment],
        export_settings: ClipExportSettings,
        output_dir: Path,
        full_video: bool = False,
        staging_path: Path | None = None,
    ) -> None:
        token = self._export_token
        if token is None:
            return
        total = len(segments)
        source = self.record.path
        suffix = export_settings.suffix
        labels = [
            self._segment_label(segment, index)
            for index, segment in enumerate(segments, start=1)
        ]
        reporter = ProgressReporter(self)
        reporter.changed.connect(self._on_export_progress)
        self._export_reporter = reporter

        def should_skip(segment: VideoSegment) -> bool:
            clip = segment.output_path
            if clip is None or not clip.is_file():
                return False
            try:
                verify_clip(clip, segment.duration_ms)
            except Exception:  # noqa: BLE001 - unverifiable clips are re-rendered
                return False
            return True

        def run() -> dict[str, int]:
            flags = [should_skip(segment) for segment in segments]
            if flags and all(flags):
                flags = [False] * len(flags)
            exported = 0
            skipped = 0
            failed = 0
            for index, segment in enumerate(segments, start=1):
                token.check()
                label = labels[index - 1]
                if flags[index - 1]:
                    skipped += 1
                    reporter.report(
                        (
                            "clip",
                            index,
                            segment,
                            segment.output_path,
                            True,
                            None,
                            None,
                        )
                    )
                    continue
                reporter.report(("progress", index, total, label, 0.0))
                try:
                    if full_video and staging_path is not None:
                        destination = staging_path
                    else:
                        filename = clip_output_name(
                            source,
                            index,
                            segment.start_ms,
                            segment.end_ms,
                            suffix,
                        )
                        destination = unique_output_path(output_dir, filename)
                    exported_path = Path(
                        export_clip(
                            source,
                            destination,
                            segment.start_ms,
                            segment.end_ms,
                            export_settings,
                            progress=lambda fraction, index=index, label=label: (
                                reporter.report(
                                    (
                                        "progress",
                                        index,
                                        total,
                                        label,
                                        fraction,
                                    )
                                )
                            ),
                            token=token,
                        )
                    )
                    info = verify_clip(
                        exported_path,
                        segment.duration_ms,
                        export_settings,
                    )
                    width = info.display_width or info.width
                    height = info.display_height or info.height
                except OperationCancelled:
                    raise
                except Exception as error:  # noqa: BLE001 - isolate one bad clip
                    failed += 1
                    reporter.report(
                        (
                            "failed",
                            index,
                            label,
                            str(error) or error.__class__.__name__,
                        )
                    )
                    continue
                exported += 1
                reporter.report(
                    (
                        "clip",
                        index,
                        segment,
                        exported_path,
                        False,
                        width,
                        height,
                    )
                )
                reporter.report(("progress", index, total, label, 1.0))
            return {
                "total": total,
                "exported": exported,
                "skipped": skipped,
                "failed": failed,
            }

        worker = Worker(run)
        worker.signals.finished.connect(self._export_finished)
        worker.signals.failed.connect(self._export_failed)
        worker.signals.cancelled.connect(self._export_cancelled)
        self._export_worker = worker
        try:
            self.thread_pool.start(worker)
        except RuntimeError as error:
            self._export_worker = None
            self._export_token = None
            self._exporting = False
            self._cleanup_reporter()
            self._update_controls()
            self.status_label.setText(f"无法启动导出任务：{error}")

    @slot_guard
    def _cancel_export(self) -> None:
        if self._export_token is None or not self._exporting:
            return
        self._export_token.cancel()
        self.cancel_button.setEnabled(False)
        self.status_label.setText("正在取消导出…")

    # -- export quality preview -------------------------------------------
    @slot_guard
    def _preview_export_quality(self) -> None:
        if self._exporting or self._preview_exporting:
            self.status_label.setText("已有导出任务正在进行，请稍候。")
            return
        if not self._ffmpeg_ok:
            self.status_label.setText("未找到 ffmpeg，无法渲染导出预览。")
            return
        settings = self._build_export_settings()
        if settings is None:
            return
        start_ms, end_ms, error_text = self._preview_range()
        if error_text:
            self.status_label.setText(error_text)
            return
        destination = Path(tempfile.gettempdir()) / (
            f"litegallery-export-preview-{uuid.uuid4().hex[:8]}"
            f"{settings.suffix}"
        )
        token = CancellationToken()
        self._preview_token = token
        self._preview_exporting = True
        self._update_controls()
        self.progress_bar.setValue(0)
        self.status_label.setText("正在渲染导出预览… 0%")
        reporter = ProgressReporter(self)
        reporter.changed.connect(self._on_preview_progress)
        self._preview_reporter = reporter
        source = self.record.path

        def task() -> Path:
            return export_clip(
                source,
                destination,
                start_ms,
                end_ms,
                settings,
                progress=reporter.report,
                token=token,
            )

        worker = Worker(task)
        worker.signals.finished.connect(
            lambda path, active_settings=settings: self._preview_rendered(
                Path(path), active_settings
            )
        )
        worker.signals.failed.connect(self._preview_failed)
        worker.signals.cancelled.connect(self._preview_cancelled)
        self._preview_worker = worker
        try:
            self.thread_pool.start(worker)
        except RuntimeError as error:
            self._finish_preview_state()
            self.status_label.setText(f"无法启动预览任务：{error}")

    def _preview_range(self) -> tuple[int, int, str]:
        duration = self.duration_ms
        center = self.player.position_ms()
        half = PREVIEW_CLIP_MS // 2
        if duration > 0:
            start_ms = max(0, center - half)
            end_ms = start_ms + PREVIEW_CLIP_MS
            if end_ms > duration:
                end_ms = duration
                start_ms = max(0, end_ms - PREVIEW_CLIP_MS)
            if end_ms - start_ms < MIN_SEGMENT_MS:
                start_ms = max(0, duration - PREVIEW_CLIP_MS)
                end_ms = duration
        else:
            start_ms = max(0, center - half)
            end_ms = start_ms + PREVIEW_CLIP_MS
        if end_ms - start_ms < MIN_SEGMENT_MS:
            return 0, 0, "视频太短，无法生成导出预览。"
        return start_ms, end_ms, ""

    def _on_preview_progress(self, value: object) -> None:
        try:
            fraction = float(value)
        except (TypeError, ValueError):
            return
        percent = int(max(0.0, min(1.0, fraction)) * 100)
        self.progress_bar.setValue(percent)
        self.status_label.setText(f"正在渲染导出预览… {percent}%")

    def _preview_rendered(
        self,
        clip: Path,
        settings: ClipExportSettings,
    ) -> None:
        self._finish_preview_state()
        self.progress_bar.setValue(0)
        if not clip.is_file():
            self.status_label.setText("导出预览文件不存在。")
            return
        try:
            info = probe_video(clip)
        except VideoError:
            info = None
        caption = self._preview_caption(clip, info, settings)
        self._preview_dialog = ExportPreviewDialog(clip, caption, self)
        self._preview_dialog.finished.connect(self._preview_dialog_closed)
        self._preview_dialog.show()
        self._preview_dialog.raise_()
        self._preview_dialog.activateWindow()
        self.status_label.setText("导出预览已生成。")

    def _preview_caption(
        self,
        clip: Path,
        info: VideoInfo | None,
        settings: ClipExportSettings,
    ) -> str:
        parts = ["当前导出设置样例"]
        if info is not None:
            parts.append(format_short_duration(info.duration_ms))
            if info.display_width and info.display_height:
                parts.append(f"{info.display_width}×{info.display_height}")
        if settings.video_bitrate_kbps:
            parts.append(
                f"目标码率 {format_bitrate(settings.video_bitrate_kbps)}"
            )
        try:
            parts.append(format_bytes(clip.stat().st_size))
        except OSError:
            pass
        return " · ".join(parts)

    def _preview_failed(self, message: str) -> None:
        self._finish_preview_state()
        self.progress_bar.setValue(0)
        self.status_label.setText(f"导出预览失败：{message}")

    def _preview_cancelled(self) -> None:
        self._finish_preview_state()
        self.progress_bar.setValue(0)
        self.status_label.setText("已取消导出预览。")

    def _finish_preview_state(self) -> None:
        self._preview_exporting = False
        self._preview_token = None
        self._preview_worker = None
        reporter = self._preview_reporter
        self._preview_reporter = None
        if reporter is not None:
            try:
                reporter.changed.disconnect(self._on_preview_progress)
            except (RuntimeError, TypeError):
                pass
            reporter.deleteLater()
        self._update_controls()

    def _preview_dialog_closed(self, *_args) -> None:
        self._preview_dialog = None
        self.status_label.setText("已关闭导出预览。")

    def _cancel_export_preview(self) -> None:
        if self._preview_token is not None:
            self._preview_token.cancel()
        if self._preview_dialog is not None:
            try:
                self._preview_dialog.close()
            except RuntimeError:
                pass
            self._preview_dialog = None

    @slot_guard
    def _on_export_progress(self, payload: object) -> None:
        if not isinstance(payload, tuple) or not payload:
            return
        kind = payload[0]
        if kind == "progress":
            _, index, total, label, fraction = payload
            value = max(0.0, min(1.0, float(fraction)))
            percent = round(value * 100)
            overall = int(100 * ((index - 1) + value) / max(1, total))
            self.progress_bar.setValue(overall)
            self.status_label.setText(
                f"正在导出 {index}/{total}：{label} {percent}%"
            )
            self.taskProgress.emit(
                {
                    "percent": overall,
                    "text": f"正在导出 {index}/{total}：{label} {percent}%",
                }
            )
            return
        if kind == "failed":
            _, index, label, message = payload
            self._batch_failures.append(
                f"片段{index:02d}（{label}）：{message}"
            )
            return
        if kind != "clip":
            return
        _, index, segment, clip, skipped, width, height = payload
        if skipped:
            self._export_skipped += 1
            self._refresh_table()
            return
        if clip is None:
            return
        self._record_exported_clip(
            index,
            segment,
            Path(clip),
            width,
            height,
        )

    def _record_exported_clip(
        self,
        index: int,
        segment: VideoSegment,
        clip: Path,
        width: int | None,
        height: int | None,
    ) -> None:
        if self._export_full_video:
            # The whole-video output is renamed after the source is deleted,
            # so its catalog record and signal are deferred until then.
            self._full_video_clip = clip
            self._full_video_dimensions = (width, height)
            self._export_exported += 1
            return
        row = self._segment_row(segment)
        if row >= 0:
            self.segments[row] = replace(
                self.segments[row], output_path=clip
            )
        try:
            self.catalog.add_video_export(
                VideoExport(
                    source=self.record.path,
                    output_path=clip,
                    start_ms=segment.start_ms,
                    end_ms=segment.end_ms,
                    width=width,
                    height=height,
                )
            )
        except Exception as error:  # noqa: BLE001 - blocks the delete guard
            self._batch_failures.append(
                f"片段{index:02d}：写入导出记录失败（{error}）"
            )
        self._export_exported += 1
        self._batch_new_clips.append(clip)
        self._refresh_table(select_row=row if row >= 0 else None)

    @slot_guard
    def _exported_output_paths(self) -> list[Path]:
        if self._export_full_video:
            clip = self._full_video_clip
            return [clip] if clip is not None and clip.is_file() else []
        return [
            path for path in self._batch_new_clips if path.is_file()
        ]

    def _export_size_line(self) -> str:
        """Actual output size of this run and the saving vs the source."""
        total = 0
        for path in self._exported_output_paths():
            try:
                total += path.stat().st_size
            except OSError:
                continue
        source = self._source_size_bytes()
        if total <= 0 or not source:
            return ""
        saved = round((1 - total / source) * 100)
        return (
            f"导出大小：{format_bytes(total)}"
            f"（原视频 {format_bytes(source)}，节省 {saved}%）"
        )

    def _export_finished(self, _result: object) -> None:
        self._finalize_export()
        failed = len(self._batch_failures)
        summary = (
            f"导出完成：成功 {self._export_exported} 个，"
            f"跳过 {self._export_skipped} 个，失败 {failed} 个。"
        )
        size_line = self._export_size_line()
        if size_line:
            summary = f"{summary}\n{size_line}"
        self._last_export_summary = summary
        self.status_label.setText(summary)
        self._notify_export_complete()
        self.taskFinished.emit(summary)
        if self._batch_failures:
            self._show_failures("导出完成，但部分片段失败")
            return
        if self._source_ready_for_deletion():
            self._confirm_delete_source()

    def _notify_export_complete(self) -> None:
        """Play the completion chime when the app settings allow it."""

        if not _setting_bool(self.settings, SETTINGS_PLAY_SOUND, True):
            return
        play_export_complete_sound()

    @slot_guard
    def _export_cancelled(self) -> None:
        self._finalize_export(reset_progress=True)
        self.status_label.setText(
            "已取消导出；已完成的片段已保留，原视频未删除。"
        )
        self.taskFinished.emit("已取消导出")
        if self._batch_failures:
            self._show_failures("导出已取消")

    @slot_guard
    def _export_failed(self, message: str) -> None:
        self._export_worker = None
        self._export_token = None
        self._exporting = False
        self._cleanup_reporter()
        self._batch_failures.append(f"导出任务中断：{message}")
        self.progress_bar.setValue(0)
        self._persist_segments()
        self._emit_new_clips()
        self._update_controls()
        self.status_label.setText("导出任务失败，原视频未删除。")
        self.taskFinished.emit("导出任务失败，原视频未删除。")
        self._show_failures("导出任务失败")

    def _finalize_export(self, reset_progress: bool = False) -> None:
        self._export_worker = None
        self._export_token = None
        self._exporting = False
        self._cleanup_reporter()
        self.progress_bar.setValue(0 if reset_progress else 100)
        self._persist_segments()
        self._emit_new_clips()
        self._update_controls()

    def _cleanup_reporter(self) -> None:
        reporter = self._export_reporter
        self._export_reporter = None
        if reporter is None:
            return
        try:
            reporter.changed.disconnect(self._on_export_progress)
        except (RuntimeError, TypeError):
            pass
        reporter.deleteLater()

    def _persist_segments(self) -> bool:
        try:
            self.segments = list(
                self.catalog.replace_video_segments(
                    self.record.path, self.segments
                )
            )
        except Exception as error:  # noqa: BLE001 - reported, never raised
            self._batch_failures.append(f"保存片段失败：{error}")
            self.status_label.setText(f"保存片段失败：{error}")
            return False
        self._refresh_table()
        return True

    def _emit_new_clips(self) -> None:
        clips = list(self._batch_new_clips)
        self._batch_new_clips.clear()
        if clips:
            self.clipsExported.emit(clips)

    def _source_ready_for_deletion(self) -> bool:
        if self._batch_failures:
            return False
        if self._export_full_video:
            clip = self._full_video_clip
            return (
                self._export_total == 1
                and self._export_exported == 1
                and clip is not None
                and clip.is_file()
            )
        if not self.segments:
            return False
        if (
            self._export_exported + self._export_skipped
            != self._export_total
        ):
            return False
        for segment in self.segments:
            clip = segment.output_path
            if clip is None or not clip.is_file():
                return False
        return True

    # -- deletion ---------------------------------------------------------
    def _show_failures(self, title: str) -> None:
        details = "\n".join(
            f"• {failure}" for failure in self._batch_failures[:8]
        )
        if len(self._batch_failures) > 8:
            details += f"\n……另有 {len(self._batch_failures) - 8} 个问题"
        message = (
            f"成功 {self._export_exported} 个，"
            f"跳过 {self._export_skipped} 个，"
            f"失败 {len(self._batch_failures)} 个。\n\n"
            f"{details}\n\n原视频未删除。"
        )
        self._show_warning(title, message)

    def _delete_mode(self) -> str:
        value = self.delete_mode_combo.currentData()
        return "permanent" if str(value) == "permanent" else "trash"

    @slot_guard
    def _confirm_delete_source(self) -> None:
        if not self.isVisible():
            # The window may have been hidden while exporting in the background.
            self.show()
            self.raise_()
            self.activateWindow()
        mode = self._delete_mode()
        network = self._is_network_source()
        if network and mode != "permanent":
            method = "彻底删除（网络位置不支持回收站）"
        else:
            method = "彻底删除" if mode == "permanent" else "移入回收站"
        if self._export_full_video:
            lead = "已将整个视频压缩转码并验证。"
        else:
            lead = f"已导出并验证 {len(self.segments)} 个片段。"
        size_line = self._export_size_line()
        size_block = f"\n\n{size_line}" if size_line else ""
        prompt = (
            f"{lead}{size_block}\n\n"
            f"导出完成后原视频将{method}，是否继续？\n"
            f"{self.record.path}"
        )
        if mode == "permanent" or network:
            prompt += "\n\n注意：彻底删除后无法恢复。"
        staging = self._full_video_staging if self._export_full_video else None
        answer = QMessageBox.question(self, "删除原视频", prompt)
        if answer != QMessageBox.StandardButton.Yes:
            if staging is not None and staging.is_file():
                self._keep_full_video_output(
                    staging,
                    f"{self._last_export_summary} 原视频已保留。",
                )
            else:
                self.status_label.setText(
                    f"{self._last_export_summary} 原视频已保留。".strip()
                )
            return
        # Windows keeps the source locked while QMediaPlayer has it loaded, and a
        # locked file cannot be deleted. Release the preview handle first, then
        # restore the preview if deletion still fails.
        self._release_preview()
        try:
            self._delete_source()
        except Exception as error:  # noqa: BLE001 - file locks and I/O failures
            self._restore_preview_source()
            self._show_warning(
                "无法删除原视频", f"{method}失败：{error}"
            )
            if staging is not None and staging.is_file():
                self._keep_full_video_output(
                    staging,
                    f"原视频未删除（{method}失败）。",
                )
            else:
                self.status_label.setText("原视频未删除。")
            return
        try:
            self.catalog.remove_photo(self.record.path)
        except Exception as error:  # noqa: BLE001 - file is already deleted
            self._show_warning(
                "清理目录记录失败",
                f"原视频已{method}，但目录记录清理失败：{error}",
            )
        if staging is not None and staging.is_file():
            final = self._finalize_full_video_output(staging)
            self.status_label.setText(
                f"已导出：{final.name}；原视频已{method}。"
            )
        else:
            self.status_label.setText(self._last_export_summary)
        self._save_export_settings()
        self.sourceDeleted.emit(self.record.path)
        self.accept()

    def _finalize_full_video_output(self, staging: Path) -> Path:
        """Rename the transcoded file to the source name after deleting it."""
        output_dir = self._full_video_output_dir or staging.parent
        target = output_dir / (
            f"{self.record.path.stem}{self._full_video_suffix}"
        )
        if target.exists() and target != self.record.path:
            target = unique_output_path(output_dir, target.name)
        os.replace(staging, target)
        self._full_video_clip = target
        self._register_full_video_export(target)
        return target

    def _keep_full_video_output(self, staging: Path, message: str) -> Path:
        output_dir = self._full_video_output_dir or staging.parent
        target = unique_output_path(
            output_dir,
            f"{self.record.path.stem}{self._full_video_suffix}",
        )
        os.replace(staging, target)
        self._full_video_clip = target
        self._register_full_video_export(target)
        self.status_label.setText(f"{message} 导出文件：{target.name}")
        return target

    def _register_full_video_export(self, output: Path) -> None:
        width, height = self._full_video_dimensions
        try:
            self.catalog.add_video_export(
                VideoExport(
                    source=self.record.path,
                    output_path=output,
                    start_ms=0,
                    end_ms=self.duration_ms,
                    width=width,
                    height=height,
                )
            )
        except Exception as error:  # noqa: BLE001 - cache write is best effort
            self._batch_failures.append(f"写入导出记录失败（{error}）")
        self.clipsExported.emit([output])

    def _delete_source(self) -> None:
        """Delete the source with the selected method, retrying for file locks."""
        permanent = self._permanent_delete_required()
        last_error: BaseException | None = None
        for attempt in range(3):
            try:
                if not self.record.path.exists():
                    return
                if permanent:
                    self.record.path.unlink()
                else:
                    send2trash(str(self.record.path))
                return
            except Exception as error:  # noqa: BLE001 - lock may clear shortly
                last_error = error
                # The shell recycle bin rejects UNC paths and some mapped
                # network drives; fall back to a permanent delete instead of
                # failing the whole export workflow.
                if not permanent and self._is_network_source():
                    permanent = True
                    continue
                if attempt == 2:
                    break
                application = QApplication.instance()
                if application is not None:
                    application.processEvents()
                time.sleep(0.25)
        raise last_error or OSError("删除原视频失败。")

    def _is_network_source(self) -> bool:
        """True for UNC paths and mapped network drives (no recycle bin)."""
        text = str(self.record.path)
        if text.startswith("\\\\"):
            return True
        if os.name != "nt":
            return False
        drive = self.record.path.drive
        if not drive:
            return False
        try:
            import ctypes

            DRIVE_REMOTE = 4
            return (
                ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\")
                == DRIVE_REMOTE
            )
        except Exception:  # noqa: BLE001 - best-effort detection
            return False

    def _permanent_delete_required(self) -> bool:
        return (
            self._delete_mode() == "permanent"
            or self._is_network_source()
        )

    def _restore_preview_source(self) -> None:
        """Reload the preview after a failed or declined deletion."""
        try:
            self.player.set_source(self.record.path)
        except Exception as error:  # noqa: BLE001 - preview is best effort
            self._preview_error = str(error)

    def _show_warning(self, title: str, message: str) -> None:
        try:
            QMessageBox.warning(self, title, message)
        except Exception:  # noqa: BLE001 - a message box must never crash
            self.status_label.setText(message)

    def _report_unexpected_error(self, error: BaseException) -> None:
        message = f"操作失败：{error}"
        try:
            self.status_label.setText(message)
        except Exception:  # noqa: BLE001 - widget may already be gone
            return
        self._show_warning("操作失败", message)

    # -- window lifecycle -------------------------------------------------
    @slot_guard
    def _save_and_close(self) -> None:
        if self._exporting:
            self.status_label.setText("正在导出，请先取消或等待完成。")
            return
        if not self._persist_segments():
            return
        self._save_export_settings()
        self.accept()

    def reject(self) -> None:
        if self._exporting:
            self.hide()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        self._cancel_export_preview()
        if self._exporting:
            # Keep the job running in the background and just hide the window.
            event.ignore()
            self.hide()
            return
        if self._hover_token is not None:
            self._hover_token.cancel()
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._cancel_export_preview()
        self._release_preview()
        if self._hover_token is not None:
            self._hover_token.cancel()
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        super().done(result)

    def _stop_preview(self) -> None:
        """Pause playback; preview failures must never block exporting."""
        try:
            self.player.pause()
            self.player.clear_play_range()
        except Exception as error:  # noqa: BLE001 - preview is best effort
            self._preview_error = str(error)

    def _release_preview(self) -> None:
        """Release the media source before the dialog is destroyed."""
        try:
            self.player.pause()
            self.player.clear_play_range()
            self.player.clear()
        except Exception as error:  # noqa: BLE001 - never let teardown raise
            self._preview_error = str(error)

    def _show_exporting_notice(self) -> None:
        try:
            self.status_label.setText("正在导出，请先取消或等待完成。")
        except Exception as error:  # noqa: BLE001 - never raise while closing
            self._preview_error = str(error)
