from __future__ import annotations

import functools
import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QSettings, Qt, QThreadPool, Signal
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
from .video import (
    CONTAINERS,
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
    format_timecode,
    full_video_output_name,
    probe_video,
    source_video_bitrate_kbps,
    unique_output_path,
    verify_clip,
)
from .video_player import VideoPlayerWidget
from .workers import ProgressReporter, Worker

MIN_SEGMENT_MS = 100
MAX_SEGMENTS = 99
JUMP_SECONDS_MS = 10_000
SEGMENT_FRAME_IDLE_STYLE = (
    "QFrame#playerFrame { border: 2px solid transparent; border-radius: 4px; }"
)
SEGMENT_FRAME_ACTIVE_STYLE = (
    "QFrame#playerFrame { border: 2px solid #f2c94c; border-radius: 4px; }"
)
SETTINGS_RESOLUTION = "video_export_resolution"
SETTINGS_QUALITY = "video_export_quality"
SETTINGS_CONTAINER = "video_export_container"
SETTINGS_INCLUDE_AUDIO = "video_export_include_audio"
SETTINGS_DELETE_MODE = "video_export_delete_mode"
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


class VideoEditorDialog(QDialog):
    """Mark highlight excerpts of one video, export them, then delete source."""

    clipsExported = Signal(object)
    sourceDeleted = Signal(object)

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
        self._export_total = 0
        self._export_exported = 0
        self._export_skipped = 0
        self._batch_failures: list[str] = []
        self._batch_new_clips: list[Path] = []
        self._export_full_video = False
        self._full_video_clip: Path | None = None
        self._probe_error = ""
        self._preview_error = ""
        self._video_panel_user_sized = False
        self._last_export_summary = ""
        self._active_segment_highlight = False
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

    # -- public API -------------------------------------------------------
    def is_exporting(self) -> bool:
        return self._exporting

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
            "设置起点和终点后添加片段；不添加片段则压缩整个视频。",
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
        if self.info is not None:
            return (
                f"时长 {duration} · 分辨率 {resolution}"
                f" · 码率 {bitrate_text}"
            )
        reason = self._probe_error or "未知原因"
        return (
            f"无法读取视频详情（{reason}） · 目录记录时长 {duration}"
            f" · 码率 {bitrate_text}"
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
        self.add_button = QPushButton("添加片段", self)
        self.add_button.setToolTip("用已标记的起点和终点添加精选片段")
        self.set_start_button.clicked.connect(self._use_position_as_start)
        self.set_end_button.clicked.connect(self._use_position_as_end)
        self.add_button.clicked.connect(self._on_add_segment)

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
        mark_row.addWidget(self.add_button)
        mark_row.addStretch(1)

        self.table = QTableWidget(0, len(self.COLUMNS), self)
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

        self.play_button = QPushButton("播放此段", self)
        self.up_button = QPushButton("上移", self)
        self.down_button = QPushButton("下移", self)
        self.delete_button = QPushButton("删除", self)
        self.play_button.clicked.connect(self._on_play_segment)
        self.up_button.clicked.connect(self._on_move_segment_up)
        self.down_button.clicked.connect(self._on_move_segment_down)
        self.delete_button.clicked.connect(self._on_delete_segment)
        self.legend_label = QLabel(
            "进度条：黄色 = 精选片段，蓝色 = 播放位置；"
            "S/E 标记起止，←/→ 跳 10 秒，↑/↓ 倍速；"
            "黄框 = 当前画面在片段内",
            self,
        )
        self.legend_label.setStyleSheet("color: #6b7480;")
        self.legend_label.setWordWrap(True)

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
        layout.addWidget(self.legend_label)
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
        grid.addWidget(QLabel("格式", self), 0, 4)
        grid.addWidget(self.container_combo, 0, 5)
        grid.addWidget(self.audio_check, 0, 6, 1, 2)
        grid.addWidget(QLabel("输出文件夹", self), 1, 0)
        grid.addWidget(self.output_edit, 1, 1, 1, 3)
        grid.addWidget(self.browse_button, 1, 4)
        grid.addWidget(QLabel("导出后删除原视频", self), 1, 5)
        grid.addWidget(self.delete_mode_combo, 1, 6, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(6, 1)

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

        self.start_button = QPushButton("开始导出", self)
        self.start_button.clicked.connect(self._start_export)
        self.cancel_button = QPushButton("取消", self)
        self.cancel_button.clicked.connect(self._cancel_export)
        self.save_button = QPushButton("保存片段", self)
        self.save_button.clicked.connect(self._save_and_close)
        self.close_button = QPushButton("关闭", self)
        self.close_button.clicked.connect(self.reject)
        return group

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
            self.settings.sync()
        except Exception as error:  # noqa: BLE001 - settings can fail silently
            self.status_label.setText(f"保存设置失败：{error}")

    # -- segment table ----------------------------------------------------
    def _refresh_table(self, select_row: int | None = None) -> None:
        if select_row is None:
            select_row = self._selected_row()
        self._refreshing = True
        try:
            self.table.blockSignals(True)
            self.table.setRowCount(len(self.segments))
            for row, segment in enumerate(self.segments):
                values = (
                    f"{row + 1:02d}",
                    segment.label,
                    format_timecode(segment.start_ms),
                    format_timecode(segment.end_ms),
                    format_timecode(segment.duration_ms),
                    self._segment_status(segment),
                )
                for column, text in enumerate(values):
                    item = self.table.item(row, column)
                    if item is None:
                        item = QTableWidgetItem()
                        if column != self.COLUMN_NAME:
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

        self.start_button.setEnabled(self._ffmpeg_ok and not exporting)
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
        self.add_button.setEnabled(
            not exporting and len(self.segments) < MAX_SEGMENTS
        )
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
    def _on_add_segment(self) -> None:
        if len(self.segments) >= MAX_SEGMENTS:
            self.status_label.setText(f"最多只能添加 {MAX_SEGMENTS} 个片段。")
            return
        start_ms = round(self.start_spin.value() * 1000)
        end_ms = round(self.end_spin.value() * 1000)
        error_text = self._validate_segment(start_ms, end_ms)
        if error_text:
            self.status_label.setText(error_text)
            return
        index = len(self.segments) + 1
        self.segments.append(
            VideoSegment(start_ms, end_ms, label=f"片段{index:02d}")
        )
        self.status_label.setText(f"已添加片段{index:02d}。")
        self._refresh_table(select_row=index - 1)
        next_start = end_ms / 1000.0
        self.start_spin.setValue(next_start)
        self.end_spin.setValue(
            min(next_start + 5.0, self._spin_max_seconds())
        )

    @slot_guard
    def _use_position_as_start(self) -> None:
        self.start_spin.setValue(self._player_position_seconds())

    @slot_guard
    def _use_position_as_end(self) -> None:
        self.end_spin.setValue(self._player_position_seconds())

    def _player_position_seconds(self) -> float:
        try:
            return max(0.0, self.player.position_ms() / 1000.0)
        except Exception:  # noqa: BLE001 - player may already be torn down
            return 0.0

    def position_in_segment(self) -> bool:
        position = self.player.position_ms()
        return any(
            segment.start_ms <= position < segment.end_ms
            for segment in self.segments
        )

    def _update_active_segment_indicator(self, *_args) -> None:
        """Yellow frame around the player while the playhead is inside a clip."""
        active = self.position_in_segment()
        if active == self._active_segment_highlight:
            return
        self._active_segment_highlight = active
        frame = getattr(self, "player_frame", None)
        if frame is not None:
            frame.setStyleSheet(
                SEGMENT_FRAME_ACTIVE_STYLE
                if active
                else SEGMENT_FRAME_IDLE_STYLE
            )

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
        if not self._mark_shortcuts_blocked():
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
            if key == Qt.Key.Key_Up:
                self.player.speed_up()
                return True
            if key == Qt.Key.Key_Down:
                self.player.speed_down()
                return True
        return super().eventFilter(watched, event)

    @slot_guard
    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._refreshing or item.column() != self.COLUMN_NAME:
            return
        row = item.row()
        if 0 <= row < len(self.segments):
            self.segments[row] = replace(
                self.segments[row], label=item.text().strip()
            )

    @slot_guard
    def _on_selection_changed(self) -> None:
        self._update_controls()

    @slot_guard
    def _on_play_segment(self) -> None:
        row = self._selected_row()
        if not 0 <= row < len(self.segments):
            return
        segment = self.segments[row]
        try:
            self.player.set_play_range(segment.start_ms, segment.end_ms)
        except Exception as error:  # noqa: BLE001 - preview is best effort
            self.status_label.setText(f"无法播放片段：{error}")
            return
        self.status_label.setText(
            f"正在播放：{self._segment_label(segment, row + 1)}"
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
        self._refresh_table(select_row=row - 1)

    @slot_guard
    def _on_move_segment_down(self) -> None:
        row = self._selected_row()
        if row < 0 or row >= len(self.segments) - 1:
            return
        segment = self.segments.pop(row)
        self.segments.insert(row + 1, segment)
        self._refresh_table(select_row=row + 1)

    @slot_guard
    def _on_delete_segment(self) -> None:
        row = self._selected_row()
        if not 0 <= row < len(self.segments):
            return
        self.segments.pop(row)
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
        for index, (key, label) in enumerate(QUALITY_LABELS):
            settings = ClipExportSettings.for_short_edge(
                short_edge,
                info,
                quality=key,
                source_size_bytes=source_size,
            )
            bitrate = settings.video_bitrate_kbps
            self.quality_combo.setItemText(
                index,
                f"{label} · {format_bitrate(bitrate)}" if bitrate else label,
            )
        position = self.quality_combo.findData(current)
        if position >= 0:
            self.quality_combo.setCurrentIndex(position)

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
        source_size = self._source_size_bytes()
        head = (
            f"原视频大小：{format_bytes(source_size)}"
            if source_size
            else "原视频大小：未知"
        )
        if self.segments:
            total_ms = sum(segment.duration_ms for segment in self.segments)
            estimate = self._estimate_export_bytes()
            estimate_text = (
                f"约 {format_bytes(estimate)}" if estimate else "无法估算"
            )
            text = (
                f"{head} · 精选片段：{len(self.segments)} 段"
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
                f"{head} · 未添加片段：导出时将压缩转码{duration_text}"
                f" · 预估导出大小：{estimate_text}"
            )
        self.size_label.setText(text)

    # -- export batch -----------------------------------------------------
    @slot_guard
    def _start_export(self) -> None:
        if self._exporting:
            self.status_label.setText("已有导出任务正在进行，请等待完成。")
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
        self.progress_bar.setValue(0)
        self._stop_preview()
        self._update_controls()
        self.status_label.setText(
            "正在压缩整个视频…"
            if full_video
            else f"正在导出 1/{self._export_total}…"
        )
        self._spawn_export_worker(
            export_segments,
            export_settings,
            output_dir,
            full_video=full_video,
        )

    def _spawn_export_worker(
        self,
        segments: list[VideoSegment],
        export_settings: ClipExportSettings,
        output_dir: Path,
        full_video: bool = False,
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
                    filename = (
                        full_video_output_name(source, suffix)
                        if full_video
                        else clip_output_name(
                            source,
                            index,
                            segment.start_ms,
                            segment.end_ms,
                            suffix,
                        )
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
        if self._export_full_video:
            self._full_video_clip = clip
        self._batch_new_clips.append(clip)
        self._refresh_table(select_row=row if row >= 0 else None)

    @slot_guard
    def _export_finished(self, _result: object) -> None:
        self._finalize_export()
        failed = len(self._batch_failures)
        summary = (
            f"导出完成：成功 {self._export_exported} 个，"
            f"跳过 {self._export_skipped} 个，失败 {failed} 个。"
        )
        self._last_export_summary = summary
        self.status_label.setText(summary)
        if self._batch_failures:
            self._show_failures("导出完成，但部分片段失败")
            return
        if self._source_ready_for_deletion():
            self._confirm_delete_source()

    @slot_guard
    def _export_cancelled(self) -> None:
        self._finalize_export(reset_progress=True)
        self.status_label.setText(
            "已取消导出；已完成的片段已保留，原视频未删除。"
        )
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
        mode = self._delete_mode()
        method = "彻底删除" if mode == "permanent" else "移入回收站"
        if self._export_full_video:
            lead = "已将整个视频压缩转码并验证。"
        else:
            lead = f"已导出并验证 {len(self.segments)} 个片段。"
        prompt = (
            f"{lead}\n\n导出完成后原视频将{method}，是否继续？\n"
            f"{self.record.path}"
        )
        if mode == "permanent":
            prompt += "\n\n注意：彻底删除后无法恢复。"
        answer = QMessageBox.question(self, "删除原视频", prompt)
        if answer != QMessageBox.StandardButton.Yes:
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
            self.status_label.setText("原视频未删除。")
            return
        try:
            self.catalog.remove_photo(self.record.path)
        except Exception as error:  # noqa: BLE001 - file is already deleted
            self._show_warning(
                "清理目录记录失败",
                f"原视频已{method}，但目录记录清理失败：{error}",
            )
        self._save_export_settings()
        self.sourceDeleted.emit(self.record.path)
        self.accept()

    def _delete_source(self) -> None:
        """Delete the source with the selected method, retrying for file locks."""
        permanent = self._delete_mode() == "permanent"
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
                if attempt == 2:
                    break
                application = QApplication.instance()
                if application is not None:
                    application.processEvents()
                time.sleep(0.25)
        raise last_error or OSError("删除原视频失败。")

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
            self._show_exporting_notice()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if self._exporting:
            event.ignore()
            self._show_exporting_notice()
            return
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._release_preview()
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
