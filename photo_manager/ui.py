from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QPoint,
    QSettings,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)
from send2trash import send2trash

from .cancellation import CancellationToken
from .converter import image_dimensions
from .database import Catalog
from .export_workflow import ExportWorkflowMixin
from .folder_tree import FolderTree
from .gallery import (
    CAPTURE_SORT_MODES,
    CARD_SIZE,
    DEFAULT_GALLERY_SORT,
    DIRECTORY_ROLE,
    DIRECTORY_STATS_ROLE,
    GALLERY_SORT_OPTIONS,
    MAX_CARD_SIZE,
    PATH_ROLE,
    RECORD_ROLE,
    RESOLUTION_ROLE,
    THUMBNAIL_ROLE,
    GalleryView,
    PhotoCardDelegate,
    PhotoPreviewPane,
    PhotoViewerDialog,
    ZoneFilterProxyModel,
    folder_stats_lines,
)
from .histogram import (
    HistogramData,
    compute_histogram,
    set_default_histogram_opacity,
    set_default_histogram_visible,
)
from .lightroom_bridge import LightroomBridge
from .models import (
    PHOTO_KIND,
    VIDEO_KIND,
    FolderStats,
    PhotoRecord,
    ScanResult,
)
from .photo_editor_dialog import PhotoEditorDialog
from .previews import create_preview
from .scanner import list_child_directories, read_capture_time, scan_directory
from .settings_dialog import AppliedSettings, AppSettingsDialog
from .similarity import (
    DEFAULT_MAX_CAPTURE_GAP_SECONDS,
    DEFAULT_SIMILARITY_THRESHOLD,
    SimilarityResult,
    analyze_similar_photos,
)
from .similarity_dialog import PairwiseSimilarityDialog
from .video import (
    VideoError,
    configure_ffmpeg,
    create_video_thumbnail,
    extract_frame,
    ffmpeg_available,
    format_clock,
    parse_timecode,
    probe_video,
)
from .video_dialog import VideoEditorDialog
from .video_player import VideoPlayerWidget
from .workers import ProgressReporter, Worker

THUMBNAIL_EDGE = 320
RETAINED_PREVIEW_EDGE = 1600
THUMBNAIL_SIZE_LEVELS = (
    ("小图标", QSize(170, 85)),
    ("中等图标", QSize(226, 128)),
    ("大图标", QSize(282, 172)),
    ("超大图标", QSize(340, 216)),
)
ZONES = (
    ("retained", "工作区"),
    ("pending_delete", "待删除区"),
    ("pending_processing", "待处理区"),
)


@dataclass
class ThumbnailCacheEntry:
    source: Path
    size_bytes: int
    modified_ns: int
    pixmap: QPixmap
    resolution: tuple[int, int] | None
    duration_ms: int | None = None
    edit_key: str = ""


@dataclass
class ThumbnailResult:
    path: Path
    preview_source: Path
    preview: Path
    captured_at: datetime | None
    resolution: tuple[int, int] | None
    duration_ms: int | None = None
    is_video: bool = False
    edit_key: str = ""


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def capture_time_text(record: PhotoRecord) -> str:
    if record.captured_at is None:
        return "拍摄时间未知"
    return record.captured_at.strftime("%Y-%m-%d %H:%M")


def media_duration_text(record: PhotoRecord) -> str:
    if not record.is_video:
        return ""
    return format_clock(record.duration_ms)


def photo_label(record: PhotoRecord, segment_count: int = 0) -> str:
    rating = f"{record.rating}★" if record.rating else "未评分"
    issue = f" · {record.exposure_issue}" if record.exposure_issue else ""
    if record.is_video:
        segments = f" · {segment_count} 段精选" if segment_count else ""
        return (
            f"{record.path.name}\n"
            f"视频 {media_duration_text(record)} · {rating}{segments}{issue}"
        )
    return f"{record.path.name}\n{capture_time_text(record)} · {rating}{issue}"


class MainWindow(ExportWorkflowMixin, QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("LiteGallery")
        self.resize(1400, 900)
        self.catalog = Catalog()
        self.bridge = LightroomBridge()
        self.settings = QSettings("LiteGallery", "LiteGallery")
        configure_ffmpeg(str(self.settings.value("ffmpeg_path", "")).strip() or None)
        set_default_histogram_opacity(
            max(
                0.1,
                min(
                    1.0,
                    int(self.settings.value("histogram_opacity", 75)) / 100,
                ),
            )
        )
        histogram_visible = self.settings.value("histogram_visible", True)
        if isinstance(histogram_visible, str):
            histogram_visible = histogram_visible.lower() not in {
                "",
                "0",
                "false",
                "no",
            }
        self.histogram_visible = bool(histogram_visible)
        set_default_histogram_visible(self.histogram_visible)
        saved_sort = str(
            self.settings.value("default_gallery_sort", DEFAULT_GALLERY_SORT)
        ).strip()
        known_sorts = {mode for mode, _label in GALLERY_SORT_OPTIONS}
        self.default_gallery_sort = (
            saved_sort if saved_sort in known_sorts else DEFAULT_GALLERY_SORT
        )
        self.histogram_checks: list[QCheckBox] = []
        self.sort_actions: dict[str, QAction] = {}
        self.preview_action_buttons: list[QPushButton] = []
        self.extract_clip_buttons = self.preview_action_buttons
        self.pool = QThreadPool.globalInstance()
        self.pool.setMaxThreadCount(4)
        self.current_root: Path | None = None
        self.current_directories: tuple[Path, ...] = ()
        self.current_folder_stats: dict[Path, FolderStats] = {}
        self.current_video_count = 0
        self.active_zone = "retained"
        self.media_filter: str | None = None
        self.gallery_items: dict[str, QStandardItem] = {}
        self.thumbnail_pending: set[str] = set()
        self.thumbnail_ready: set[str] = set()
        self.thumbnail_cache: dict[str, ThumbnailCacheEntry] = {}
        self.capture_sort_token: CancellationToken | None = None
        self.capture_sort_checked: set[tuple[Path, int, int]] = set()
        self.video_segment_counts: dict[str, int] = {}
        self.busy_paths: set[str] = set()
        self._export_batch = None
        self.active_workers: set[Worker] = set()
        self.background_token = CancellationToken()
        self.preview_token = CancellationToken()
        self.preview_mode = "hidden"
        self.video_editor = None
        self.photo_editor = None
        self.retained_preview: PhotoPreviewPane | None = None
        self.side_preview: PhotoPreviewPane | None = None
        self.retained_preview_container: QWidget | None = None
        self._current_preview_selection: Path | None = None
        self._video_overlay_record: Path | None = None
        self.preview_selection_timer = QTimer(self)
        self.preview_selection_timer.setSingleShot(True)
        self.preview_selection_timer.timeout.connect(
            self.retained_selection_changed
        )
        self.scan_id = 0
        self.scan_lock = threading.Lock()
        self.scan_reporter = ProgressReporter(self)
        self.scan_reporter.changed.connect(self.scan_progress_changed)
        self.similarity_request_id = 0
        self.similarity_reporter = ProgressReporter(self)
        self.similarity_reporter.changed.connect(self.similarity_progress_changed)

        self.folder = QLineEdit(str(self.settings.value("last_folder", "")))
        self.folder.setPlaceholderText("当前文件夹")
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索文件名或拍摄时间…")
        self.card_size = CARD_SIZE
        self.status = QLabel(
            "评分按 1–5；E 加入待处理区；Delete 暂存删除；Backspace 恢复；"
            "照片选中后在预览区点“编辑”，视频点“剪辑”。"
        )

        self.gallery_model = QStandardItemModel(self)
        self.views: dict[str, GalleryView] = {}
        self.proxies: dict[str, ZoneFilterProxyModel] = {}
        self.zone_counts: dict[str, QLabel] = {}
        for state, _ in ZONES:
            proxy = ZoneFilterProxyModel(state, self)
            proxy.setSourceModel(self.gallery_model)
            proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            proxy.setFilterKeyColumn(0)
            if state == "retained":
                proxy.set_sort_mode(self.default_gallery_sort)
            view = GalleryView()
            view.setModel(proxy)
            if state == "retained":
                view.selectionModel().selectionChanged.connect(
                    self.schedule_retained_selection_update
                )
            view.setViewMode(GalleryView.ViewMode.IconMode)
            view.setFlow(GalleryView.Flow.LeftToRight)
            view.setWrapping(True)
            view.setWordWrap(True)
            view.setResizeMode(GalleryView.ResizeMode.Adjust)
            view.setMovement(GalleryView.Movement.Static)
            view.setLayoutMode(GalleryView.LayoutMode.Batched)
            view.setBatchSize(96)
            view.setSelectionMode(GalleryView.SelectionMode.ExtendedSelection)
            view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            view.setItemDelegate(PhotoCardDelegate(view))
            view.setIconSize(QSize(132, 150))
            view.setGridSize(CARD_SIZE)
            view.setSpacing(8)
            view.setUniformItemSizes(True)
            view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            view.activated.connect(
                lambda index, zone=state: self.activate_entry(index, zone)
            )
            view.ratingRequested.connect(
                lambda rating, zone=state: self.rate_selected(rating, zone)
            )
            view.processingRequested.connect(
                lambda zone=state: self.mark_processing_selected(zone)
            )
            view.deleteRequested.connect(
                lambda zone=state: self.move_selected_to_delete(zone)
            )
            view.restoreRequested.connect(
                lambda zone=state: self.restore_selected(zone)
            )
            view.viewportChanged.connect(
                lambda zone=state: self.schedule_visible_thumbnails(zone)
            )
            view.focusEntered.connect(
                lambda zone=state: self.set_active_zone(zone)
            )
            view.blankClicked.connect(
                lambda zone=state: self.clear_gallery_selection(zone)
            )
            view.clicked.connect(
                lambda index, zone=state: self.handle_gallery_click(index, zone)
            )
            self.views[state] = view
            self.proxies[state] = proxy

        panels: dict[str, QFrame] = {}
        for state, title in ZONES:
            panel = QFrame()
            panel.setFrameShape(QFrame.Shape.StyledPanel)
            panel_layout = QVBoxLayout(panel)
            panel_layout.setContentsMargins(8, 6, 8, 8)
            heading = QHBoxLayout()
            heading.setSpacing(4)
            title_label = QLabel(title)
            title_label.setStyleSheet("font-size: 14px; font-weight: 600;")
            count_label = QLabel("照片 0，视频 0，文件夹 0")
            count_label.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            )
            count_label.setTextFormat(Qt.TextFormat.RichText)
            count_label.setStyleSheet("color: #68717d; padding-left: 8px;")
            count_label.setToolTip(
                "点击“照片”或“视频”只显示该类型，再次点击或点“全部”恢复"
            )
            count_label.linkActivated.connect(
                lambda href, zone=state: self.apply_count_link(href, zone)
            )
            heading.addWidget(title_label)
            heading.addWidget(count_label)
            heading.addStretch(1)
            select_all_button = self.compact_button("全选")
            select_all_button.clicked.connect(
                lambda _checked=False, zone=state: self.select_all_in_zone(zone)
            )
            heading.addWidget(select_all_button)
            if state == "retained":
                sort_button = self.compact_button("排序")
                sort_menu = QMenu(sort_button)
                sort_actions = QActionGroup(sort_menu)
                sort_actions.setExclusive(True)
                for mode, label in GALLERY_SORT_OPTIONS:
                    action = sort_menu.addAction(label)
                    action.setCheckable(True)
                    sort_actions.addAction(action)
                    action.setChecked(mode == self.default_gallery_sort)
                    self.sort_actions[mode] = action
                    action.triggered.connect(
                        lambda _checked=False, mode=mode: self.sort_work_area(mode)
                    )
                sort_button.setMenu(sort_menu)
                heading.addWidget(sort_button)
                self.similarity_button = self.compact_button("相似照片")
                self.similarity_button.setToolTip(
                    "按拍摄时间、文件序号和画面相似度查找连拍照片"
                )
                self.similarity_button.clicked.connect(self.find_similar_photos)
                heading.addWidget(self.similarity_button)
                process_button = self.compact_button("处理")
                process_button.setToolTip("将选中的照片移入待处理区")
                process_button.clicked.connect(
                    lambda: self.mark_processing_selected("retained")
                )
                delete_button = self.compact_button("删除")
                delete_button.setToolTip("将选中的照片移入待删除区")
                delete_button.clicked.connect(
                    lambda: self.move_selected_to_delete("retained")
                )
                heading.addWidget(process_button)
                heading.addWidget(delete_button)
            elif state == "pending_processing":
                export_button = self.compact_button("导出 JPG")
                export_button.clicked.connect(
                    lambda: self.export_selected("pending_processing")
                )
                heading.addWidget(export_button)
            elif state == "pending_delete":
                restore_button = self.compact_button("恢复")
                restore_button.setToolTip("将选中的待删除照片放回工作区")
                restore_button.clicked.connect(
                    lambda: self.restore_selected("pending_delete")
                )
                delete_button = self.compact_button("删除")
                delete_button.setToolTip("将选中的待删除照片移入回收站")
                delete_button.clicked.connect(self.delete_selected_pending_deletions)
                heading.addWidget(restore_button)
                heading.addWidget(delete_button)
            panel_layout.addLayout(heading)
            if state == "retained":
                self.folder_total_size_label = QLabel()
                self.folder_total_size_label.setStyleSheet("font-weight: 600;")
                self.folder_total_size_label.setWordWrap(True)
                self.folder_total_size_label.hide()
                panel_layout.addWidget(self.folder_total_size_label)
            content_row = QHBoxLayout()
            content_row.setContentsMargins(0, 0, 0, 0)
            if state == "retained":
                self.retained_preview = PhotoPreviewPane(panel)
                self.retained_preview_container = QWidget(panel)
                retained_preview_layout = QVBoxLayout(
                    self.retained_preview_container
                )
                retained_preview_layout.setContentsMargins(0, 0, 0, 0)
                self.add_preview_header(retained_preview_layout)
                retained_preview_layout.addWidget(self.retained_preview, 1)
                self.retained_preview_splitter = QSplitter(Qt.Orientation.Vertical)
                self.retained_preview_splitter.setChildrenCollapsible(False)
                self.retained_preview_splitter.addWidget(self.views[state])
                self.retained_preview_splitter.addWidget(
                    self.retained_preview_container
                )
                self.retained_preview_splitter.setStretchFactor(0, 1)
                self.retained_preview_splitter.setStretchFactor(1, 1)
                self.retained_preview_splitter.setSizes([500, 500])
                content_row.addWidget(self.retained_preview_splitter, 1)
            else:
                content_row.addWidget(self.views[state], 1)
            panel_layout.addLayout(content_row, 1)
            panels[state] = panel
            self.zone_counts[state] = count_label

        self.pending_processing_panel = panels["pending_processing"]
        self.video_preview_panel = self.build_video_overlay_panel()
        self.right_stack = QStackedWidget()
        self.right_stack.addWidget(self.pending_processing_panel)
        self.right_stack.addWidget(self.video_preview_panel)

        right_splitter = QSplitter(Qt.Orientation.Vertical)
        right_splitter.setChildrenCollapsible(False)
        right_splitter.addWidget(self.right_stack)
        right_splitter.addWidget(panels["pending_delete"])
        right_splitter.setStretchFactor(0, 1)
        right_splitter.setStretchFactor(1, 1)
        right_splitter.setSizes([420, 420])

        self.side_preview_panel = QFrame()
        side_preview_layout = QVBoxLayout(self.side_preview_panel)
        side_preview_layout.setContentsMargins(0, 0, 0, 0)
        self.side_preview = PhotoPreviewPane(self.side_preview_panel)
        self.add_preview_header(side_preview_layout)
        side_preview_layout.addWidget(self.side_preview, 1)
        self.side_preview_panel.setVisible(False)

        self.content_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.content_splitter.setChildrenCollapsible(False)
        self.content_splitter.addWidget(panels["retained"])
        self.content_splitter.addWidget(self.side_preview_panel)
        self.content_splitter.addWidget(right_splitter)
        self.content_splitter.setStretchFactor(0, 1)
        self.content_splitter.setStretchFactor(1, 0)
        self.content_splitter.setStretchFactor(2, 1)
        self.content_splitter.setSizes([700, 0, 700])
        self.set_preview_mode("hidden")

        self.folder_panel = QFrame()
        self.folder_panel.setFrameShape(QFrame.Shape.StyledPanel)
        self.folder_panel.setMinimumWidth(150)
        folder_layout = QVBoxLayout(self.folder_panel)
        folder_layout.setContentsMargins(8, 6, 8, 8)
        folder_title = QLabel("文件管理器")
        folder_title.setStyleSheet("font-size: 14px; font-weight: 600;")
        folder_layout.addWidget(folder_title)
        self.folder_stats_button = self.compact_button("统计数量与大小")
        self.folder_stats_button.setToolTip(
            "递归统计当前文件夹及子文件夹的照片、视频数量和所有文件大小"
        )
        self.folder_stats_button.setEnabled(False)
        self.folder_stats_button.clicked.connect(
            lambda: self.scan_folder(force_refresh=True, calculate_stats=True)
        )
        folder_layout.addWidget(self.folder_stats_button)
        self.folder_tree = FolderTree(self.folder_panel)
        self.folder_tree.folderRequested.connect(self.navigate_from_tree)
        folder_layout.addWidget(self.folder_tree, 1)

        workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        workspace_splitter.setChildrenCollapsible(False)
        workspace_splitter.addWidget(self.folder_panel)
        workspace_splitter.addWidget(self.content_splitter)
        workspace_splitter.setStretchFactor(0, 0)
        workspace_splitter.setStretchFactor(1, 1)
        workspace_splitter.setSizes([220, 1160])

        browse_button = QPushButton("选择目录")
        parent_button = QPushButton("上一级")
        rating_hint = QLabel(
            "Ctrl/Shift 多选　评分：1–5，0 清除　E：待处理　Delete：待删除　Backspace：恢复"
        )

        browse_button.clicked.connect(self.choose_folder)
        parent_button.clicked.connect(self.go_parent)
        self.folder.returnPressed.connect(self.navigate_from_address)
        self.search.textChanged.connect(self.filter_all_zones)

        view_menu = self.menuBar().addMenu("查看")
        folder_tree_action = view_menu.addAction("显示文件管理器")
        folder_tree_action.setCheckable(True)
        folder_tree_action.setChecked(True)
        folder_tree_action.toggled.connect(self.folder_panel.setVisible)
        view_menu.addSeparator()
        self.view_action_group = QActionGroup(self)
        self.view_action_group.setExclusive(True)
        self.view_actions: dict[int, QAction] = {}
        for label, level_size in THUMBNAIL_SIZE_LEVELS:
            action = view_menu.addAction(label)
            action.setCheckable(True)
            self.view_action_group.addAction(action)
            action.triggered.connect(
                lambda checked=False, level_size=level_size: self.set_card_size(
                    level_size
                )
            )
            self.view_actions[level_size.width()] = action

        external_edit_menu = self.menuBar().addMenu("外部编辑")
        photoshop_action = external_edit_menu.addAction("在 Photoshop 打开")
        photoshop_action.triggered.connect(self.open_in_photoshop)
        external_edit_menu.addSeparator()
        send_lightroom_action = external_edit_menu.addAction(
            "发送选中照片到 Lightroom"
        )
        send_lightroom_action.triggered.connect(self.send_to_lightroom)
        get_render_action = external_edit_menu.addAction("获取 Lightroom 编辑版")
        get_render_action.triggered.connect(self.get_lightroom_render)
        external_edit_menu.addSeparator()
        prepare_plugin_action = external_edit_menu.addAction("准备 Lightroom 插件")
        prepare_plugin_action.triggered.connect(self.prepare_plugin)

        settings_menu = self.menuBar().addMenu("设置")
        settings_action = settings_menu.addAction("打开设置…")
        settings_action.triggered.connect(self.configure_settings)

        video_menu = self.menuBar().addMenu("视频")
        edit_segments_action = video_menu.addAction("提取精彩片段…")
        edit_segments_action.setToolTip(
            "标记精彩片段并导出为独立视频文件，可导出后删除原视频"
        )
        edit_segments_action.triggered.connect(self.open_video_editor)
        export_frame_action = video_menu.addAction("导出当前画面…")
        export_frame_action.triggered.connect(self.export_video_frame)

        path_row = QHBoxLayout()
        path_row.addWidget(parent_button)
        path_row.addWidget(self.folder, 1)
        path_row.addWidget(browse_button)
        path_row.addWidget(self.search, 1)

        action_row = QHBoxLayout()
        action_row.addWidget(rating_hint)
        action_row.addStretch(1)

        self.scan_progress_panel = QWidget()
        scan_progress_row = QHBoxLayout(self.scan_progress_panel)
        scan_progress_row.setContentsMargins(0, 0, 0, 0)
        self.scan_progress = QProgressBar()
        self.scan_progress.setRange(0, 0)
        self.scan_progress.setTextVisible(False)
        self.scan_progress.setMaximumWidth(220)
        self.scan_progress_label = QLabel("")
        scan_progress_row.addWidget(QLabel("统计进度"))
        scan_progress_row.addWidget(self.scan_progress)
        scan_progress_row.addWidget(self.scan_progress_label, 1)
        self.scan_progress_panel.setVisible(False)

        self.video_task_bar = QFrame()
        self.video_task_bar.setFrameShape(QFrame.Shape.StyledPanel)
        task_row = QHBoxLayout(self.video_task_bar)
        task_row.setContentsMargins(8, 4, 8, 4)
        self.video_task_label = QLabel("")
        self.video_task_progress = QProgressBar()
        self.video_task_progress.setRange(0, 100)
        self.video_task_progress.setValue(0)
        self.video_task_progress.setTextVisible(True)
        self.video_task_progress.setMaximumWidth(320)
        cancel_task_button = QPushButton("取消")
        cancel_task_button.clicked.connect(self.cancel_video_task)
        task_row.addWidget(self.video_task_label, 1)
        task_row.addWidget(self.video_task_progress)
        task_row.addWidget(cancel_task_button)
        self.video_task_bar.setVisible(False)

        layout = QVBoxLayout()
        layout.addLayout(path_row)
        layout.addLayout(action_row)
        layout.addWidget(self.scan_progress_panel)
        layout.addWidget(self.video_task_bar)
        saved_card_width = int(
            self.settings.value("thumbnail_card_width", CARD_SIZE.width())
        )
        saved_card_size = min(
            THUMBNAIL_SIZE_LEVELS,
            key=lambda level: abs(level[1].width() - saved_card_width),
        )[1]
        self.set_card_size(saved_card_size)
        layout.addWidget(workspace_splitter, 1)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        self.ack_timer = QTimer(self)
        self.ack_timer.timeout.connect(self.process_acks)
        self.ack_timer.start(1000)

        initial_folder = (
            Path(self.folder.text().strip()) if self.folder.text().strip() else None
        )
        if initial_folder and initial_folder.is_dir():
            self.navigate_to(initial_folder)

    def current_view(self, zone: str | None = None) -> GalleryView:
        return self.views[zone or self.active_zone]

    def current_proxy(self, zone: str | None = None) -> ZoneFilterProxyModel:
        return self.proxies[zone or self.active_zone]

    def clear_gallery_selection(self, zone: str) -> None:
        view = self.current_view(zone)
        view.clearSelection()
        selection_model = view.selectionModel()
        if selection_model is not None:
            selection_model.clearCurrentIndex()
        if zone == "retained":
            self.retained_selection_changed()

    def handle_gallery_click(self, index, zone: str) -> None:
        item = self.item_for_proxy_index(zone, index)
        if item is not None and item.data(DIRECTORY_ROLE):
            self.clear_gallery_selection(zone)

    @staticmethod
    def compact_button(text: str) -> QPushButton:
        button = QPushButton(text)
        button.setSizePolicy(
            QSizePolicy.Policy.Maximum,
            QSizePolicy.Policy.Fixed,
        )
        button.setStyleSheet("padding: 2px 7px;")
        return button

    def add_preview_header(self, layout: QVBoxLayout) -> None:
        header = QHBoxLayout()
        title = QLabel("预览区")
        title.setStyleSheet("font-size: 14px; font-weight: 600;")
        action_button = self.compact_button("编辑")
        action_button.setProperty("preview_default_text", "编辑")
        action_button.setToolTip("裁剪、旋转并调整白平衡和色调")
        action_button.setEnabled(False)
        action_button.clicked.connect(self.activate_preview_action)
        self.preview_action_buttons.append(action_button)
        histogram_check = QCheckBox("显示直方图")
        histogram_check.setChecked(self.histogram_visible)
        histogram_check.toggled.connect(self.set_histogram_visible)
        header.addWidget(title)
        header.addWidget(action_button)
        header.addStretch(1)
        header.addWidget(histogram_check)
        layout.addLayout(header)
        self.histogram_checks.append(histogram_check)

    def update_preview_action_buttons(self) -> None:
        records = self.selected_records("retained")
        record = records[0] if len(records) == 1 else None
        for button in self.preview_action_buttons:
            default_text = str(
                button.property("preview_default_text") or "编辑"
            )
            if record is None:
                button.setText(default_text)
                button.setEnabled(False)
                continue
            if record.is_video:
                button.setText("剪辑")
                button.setToolTip(
                    "为当前视频标记多个精彩片段的起止时间，"
                    "按指定分辨率导出后删除原视频"
                )
            else:
                button.setText("编辑")
                button.setToolTip("裁剪、旋转并调整白平衡和色调")
            button.setEnabled(not self.is_busy(record.path))

    def update_extract_clip_buttons(self) -> None:
        self.update_preview_action_buttons()

    def activate_preview_action(self) -> None:
        records = self.selected_records("retained")
        record = records[0] if len(records) == 1 else None
        if record is None:
            self.status.setText("请先在工作区选中一张照片或一个视频。")
            return
        if self.is_busy(record.path):
            self.status.setText("该文件正在处理，请稍候。")
            return
        if record.is_video:
            self.open_video_editor(record)
        else:
            self.open_photo_editor(record)

    def extract_clip_from_preview(self) -> None:
        self.activate_preview_action()

    def build_video_overlay_panel(self) -> QWidget:
        """Preview panel that temporarily covers the pending-processing zone."""
        panel = QFrame()
        panel.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 6, 8, 8)
        header = QHBoxLayout()
        title = QLabel("视频预览")
        title.setStyleSheet("font-size: 14px; font-weight: 600;")
        clip_button = self.compact_button("剪辑")
        clip_button.setProperty("preview_default_text", "剪辑")
        clip_button.setToolTip(
            "为当前视频标记多个精彩片段的起止时间，"
            "按指定分辨率导出后删除原视频"
        )
        clip_button.setEnabled(False)
        clip_button.clicked.connect(self.activate_preview_action)
        self.preview_action_buttons.append(clip_button)
        header.addWidget(title)
        header.addWidget(clip_button)
        header.addStretch(1)
        self.video_preview_player = VideoPlayerWidget(panel)
        self.video_preview_player.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addLayout(header)
        layout.addWidget(self.video_preview_player, 1)
        return panel

    def show_video_overlay(self, record: PhotoRecord) -> None:
        self.set_preview_mode("hidden")
        self.preview_token.cancel()
        self.preview_token = CancellationToken()
        self._current_preview_selection = record.path
        self._video_overlay_record = record.path
        source = (
            record.rendered_path
            if record.rendered_path and record.rendered_path.is_file()
            else record.path
        )
        try:
            self.video_preview_player.set_source(source, 0, autoplay=False)
        except Exception as error:  # noqa: BLE001 - preview must never crash
            self.video_preview_player.set_status_text(f"无法预览视频：{error}")
        self.right_stack.setCurrentWidget(self.video_preview_panel)

    def hide_video_overlay(self) -> None:
        panel = getattr(self, "video_preview_panel", None)
        stack = getattr(self, "right_stack", None)
        if panel is None or stack is None:
            return
        if stack.currentWidget() is not panel:
            return
        stack.setCurrentWidget(self.pending_processing_panel)
        self._video_overlay_record = None
        try:
            self.video_preview_player.pause()
            self.video_preview_player.clear()
        except (RuntimeError, AttributeError):
            return

    def set_histogram_visible(self, visible: bool) -> None:
        self.histogram_visible = visible
        self.settings.setValue("histogram_visible", visible)
        set_default_histogram_visible(visible)
        for check in self.histogram_checks:
            if check.isChecked() != visible:
                check.blockSignals(True)
                check.setChecked(visible)
                check.blockSignals(False)
        for preview in (self.retained_preview, self.side_preview):
            if preview is not None:
                preview.set_histogram_visible(visible)

    def select_all_in_zone(self, zone: str) -> None:
        view = self.current_view(zone)
        proxy = self.current_proxy(zone)
        selection_model = view.selectionModel()
        if selection_model is None:
            return
        selection = QItemSelection()
        first_index = None
        for row in range(proxy.rowCount()):
            index = proxy.index(row, 0)
            item = self.item_for_proxy_index(zone, index)
            if item is None or item.data(DIRECTORY_ROLE):
                continue
            selection.select(index, index)
            if first_index is None:
                first_index = index
        self.set_active_zone(zone)
        view.setFocus()
        selection_model.select(
            selection,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        if first_index is not None:
            # Set the keyboard anchor without replacing the multi-selection.
            selection_model.setCurrentIndex(
                first_index, QItemSelectionModel.SelectionFlag.NoUpdate
            )

    def set_active_zone(self, zone: str) -> None:
        self.active_zone = zone
        self.schedule_visible_thumbnails(zone)

    def sort_work_area(self, mode: str) -> None:
        self.current_proxy("retained").set_sort_mode(mode)
        action = self.sort_actions.get(mode)
        if action is not None:
            action.setChecked(True)
        self.load_capture_times_for_sort()
        QTimer.singleShot(0, lambda: self.schedule_visible_thumbnails("retained"))

    def filter_all_zones(self, text: str) -> None:
        for proxy in self.proxies.values():
            proxy.setFilterFixedString(text)
        self.update_zone_counts()
        self.schedule_all_visible_thumbnails()

    def update_zone_counts(self) -> None:
        for zone, proxy in self.proxies.items():
            photo_count, video_count, folder_count = proxy.item_counts()
            self.zone_counts[zone].setText(
                self._zone_count_text(
                    photo_count,
                    video_count,
                    folder_count,
                )
            )

    def _zone_count_text(
        self,
        photo_count: int,
        video_count: int,
        folder_count: int,
    ) -> str:
        parts: list[str] = []
        for kind, label, count in (
            ("photo", "照片", photo_count),
            ("video", "视频", video_count),
        ):
            state = "active" if self.media_filter == kind else "idle"
            color = "#1a5fb4" if state == "active" else "#3f7fbf"
            text = f"{label} {count:,}"
            if state == "active":
                text = f"<b>{text}</b>"
            if count:
                parts.append(
                    f'<a href="{kind}" style="color:{color}; '
                    f'text-decoration:none;">{text}</a>'
                )
            else:
                parts.append(text)
        parts.append(f"文件夹 {folder_count:,}")
        if self.media_filter is not None:
            parts.append(
                '<a href="all" style="color:#1a5fb4; '
                'text-decoration:none;">全部</a>'
            )
        return "，".join(parts)

    def apply_count_link(self, href: str, zone: str) -> None:
        if href == "all":
            self.set_media_filter(None)
            return
        if href not in {"photo", "video"}:
            return
        self.set_active_zone(zone)
        self.set_media_filter(None if self.media_filter == href else href)

    def set_media_filter(self, kind: str | None) -> None:
        if kind not in {None, PHOTO_KIND, VIDEO_KIND}:
            kind = None
        self.media_filter = kind
        for proxy in self.proxies.values():
            proxy.set_media_kind_filter(kind)
        for view in self.views.values():
            view.clearSelection()
        self.update_zone_counts()
        self.schedule_all_visible_thumbnails()
        if kind is None:
            self.status.setText("已显示全部照片和视频。")
        else:
            label = "照片" if kind == PHOTO_KIND else "视频"
            self.status.setText(
                f"已筛选：只显示{label}。再次点击“{label}”或点“全部”恢复。"
            )

    def schedule_all_visible_thumbnails(self) -> None:
        for zone in self.views:
            self.schedule_visible_thumbnails(zone)

    def set_card_size(self, size: QSize) -> None:
        width = max(CARD_SIZE.width(), min(MAX_CARD_SIZE.width(), size.width()))
        height = max(CARD_SIZE.height(), min(MAX_CARD_SIZE.height(), size.height()))
        self.card_size = QSize(width, height)
        self.settings.setValue("thumbnail_card_width", width)
        for level_width, action in self.view_actions.items():
            action.setChecked(level_width == width)
        for view in self.views.values():
            view.setGridSize(self.card_size)
            view.itemDelegate().set_card_size(self.card_size)
            icon_edge = max(1, height - 14)
            view.setIconSize(QSize(icon_edge, icon_edge))
            view.viewport().update()

    def item_for_proxy_index(
        self,
        zone: str,
        index,
    ) -> QStandardItem | None:
        proxy = self.current_proxy(zone)
        if not index.isValid():
            return None
        source_index = proxy.mapToSource(index)
        if not source_index.isValid():
            return None
        return self.gallery_model.itemFromIndex(source_index)

    def selected_item(
        self,
        zone: str | None = None,
        index=None,
    ) -> QStandardItem | None:
        zone = zone or self.active_zone
        view = self.current_view(zone)
        if index is None:
            index = view.currentIndex()
        return self.item_for_proxy_index(zone, index)

    def selected_items(self, zone: str | None = None) -> list[QStandardItem]:
        zone = zone or self.active_zone
        view = self.current_view(zone)
        selection_model = view.selectionModel()
        if selection_model is None:
            return []
        items: list[QStandardItem] = []
        seen: set[str] = set()
        indexes = sorted(
            selection_model.selectedRows(0),
            key=lambda index: index.row(),
        )
        for index in indexes:
            item = self.item_for_proxy_index(zone, index)
            if item is None or item.data(DIRECTORY_ROLE):
                continue
            key = str(item.data(PATH_ROLE)).casefold()
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
        return items

    def selected_records(self, zone: str | None = None) -> list[PhotoRecord]:
        return [
            item.data(RECORD_ROLE)
            for item in self.selected_items(zone)
            if item.data(RECORD_ROLE) is not None
        ]

    def selected_record(self, zone: str | None = None) -> PhotoRecord | None:
        records = self.selected_records(zone)
        return records[0] if records else None

    @staticmethod
    def path_key(path: Path) -> str:
        return str(path.resolve()).casefold()

    def is_busy(self, path: Path) -> bool:
        return self.path_key(path) in self.busy_paths

    def start_background_worker(self, worker: Worker) -> None:
        self.active_workers.add(worker)
        worker.signals.finished.connect(
            lambda _value, worker=worker: self.active_workers.discard(worker)
        )
        worker.signals.failed.connect(
            lambda _message, worker=worker: self.active_workers.discard(worker)
        )
        worker.signals.cancelled.connect(
            lambda worker=worker: self.active_workers.discard(worker)
        )
        self.pool.start(worker)

    def cancel_background_operations(self) -> None:
        self.background_token.cancel()
        self.background_token = CancellationToken()
        self.cancel_capture_sort()
        self.capture_sort_checked.clear()
        self.scan_id += 1
        self.similarity_request_id += 1
        self.preview_token.cancel()
        self.preview_token = CancellationToken()
        self._export_batch = None
        self.finish_scan_progress()
        self.thumbnail_pending.clear()
        self.thumbnail_ready.clear()
        self.thumbnail_cache.clear()
        if self.retained_preview is not None:
            self.clear_retained_preview()
        if hasattr(self, "similarity_button"):
            self.similarity_button.setEnabled(True)
            self.similarity_button.setText("相似照片")

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择照片文件夹", self.folder.text()
        )
        if folder:
            self.navigate_to(Path(folder))

    def navigate_from_address(self) -> None:
        path = Path(self.folder.text().strip()).expanduser()
        if path.is_dir():
            self.navigate_to(path)
        else:
            QMessageBox.warning(self, "目录无效", "请输入一个存在的文件夹。")

    def navigate_from_tree(self, folder: Path) -> None:
        if folder != self.current_root:
            self.navigate_to(folder)

    def navigate_to(self, root: Path) -> None:
        root = root.expanduser().resolve()
        if not root.is_dir():
            QMessageBox.warning(self, "目录无效", "所选文件夹不存在或无法访问。")
            if self.current_root is not None:
                self.folder_tree.reveal(self.current_root)
            return
        if self.current_root is not None and root != self.current_root:
            self.cancel_background_operations()
            self.prompt_pending_delete_on_leave()
        if root != self.current_root:
            self.folder_total_size_label.hide()
        self.current_root = root
        self.current_video_count = 0
        self.folder.setText(str(root))
        self.folder_tree.reveal(root)
        self.settings.setValue("last_folder", str(root))
        self.current_directories = list_child_directories(root)
        self.current_folder_stats = self.catalog.cached_folder_stats(
            self.current_directories,
            max_age_seconds=None,
        )
        self.populate_gallery(
            self.current_directories,
            self.catalog.photos(root=root),
            self.current_folder_stats,
        )
        self.show_cached_stats()
        self.scan_folder()

    def prompt_pending_delete_on_leave(self) -> None:
        if self.current_root is None:
            return
        records = self.catalog.photos(
            root=self.current_root,
            collection_state="pending_delete",
        )
        if not records:
            return
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle("处理待删除照片")
        dialog.setText(
            f"当前文件夹的待删除区有 {len(records)} 个文件。"
            "离开当前文件夹前如何处理？"
        )
        restore_button = dialog.addButton(
            "全部恢复到工作区",
            QMessageBox.ButtonRole.AcceptRole,
        )
        delete_button = dialog.addButton(
            "全部删除",
            QMessageBox.ButtonRole.DestructiveRole,
        )
        keep_button = dialog.addButton(
            "保持待删除",
            QMessageBox.ButtonRole.RejectRole,
        )
        dialog.setDefaultButton(keep_button)
        dialog.exec()
        clicked = dialog.clickedButton()
        if clicked is restore_button:
            self.restore_pending_deletions()
        elif clicked is delete_button:
            self.clear_pending_deletions(confirm=False)

    def go_parent(self) -> None:
        if self.current_root is None:
            return
        parent = self.current_root.parent
        if parent != self.current_root:
            self.navigate_to(parent)

    def scan_folder(
        self,
        force_refresh: bool = False,
        calculate_stats: bool = False,
    ) -> None:
        root = self.current_root
        if root is None or not root.is_dir():
            QMessageBox.warning(self, "目录无效", "请选择一个存在的文件夹。")
            return
        self.status.setText(
            "正在统计数量与大小…" if calculate_stats else "正在读取当前文件夹…"
        )
        self.scan_id += 1
        scan_id = self.scan_id
        token = self.background_token
        if calculate_stats:
            self.start_scan_progress(root)
        else:
            self.finish_scan_progress()

        def task() -> tuple[ScanResult, list[PhotoRecord]]:
            with self.scan_lock:
                token.check()
                cached = self.catalog.photos(root=root, include_missing=True)
                cached_stats: dict[Path, FolderStats] = {}

                def load_folder_stats(
                    directories: tuple[Path, ...],
                ) -> dict[Path, FolderStats]:
                    if force_refresh:
                        return {}
                    cached_stats.update(
                        self.catalog.cached_folder_stats(
                            directories,
                            max_age_seconds=None,
                        )
                    )
                    return cached_stats

                result = scan_directory(
                    root,
                    cached,
                    load_folder_stats,
                    progress=(
                        lambda path: self.scan_reporter.report((scan_id, path))
                        if calculate_stats
                        else None
                    ),
                    calculate_stats=calculate_stats,
                    token=token,
                )
                token.check()
                if calculate_stats:
                    self.catalog.store_folder_stats(result.computed_folder_stats)
                self.catalog.record_scan(result.root, result.records)
                token.check()
                return result, self.catalog.photos(root=result.root)

        worker = Worker(task)
        worker.signals.finished.connect(
            lambda value, scan_id=scan_id, calculate_stats=calculate_stats: (
                self.scan_finished(scan_id, calculate_stats, value)
            )
        )
        worker.signals.failed.connect(
            lambda message, scan_id=scan_id: self.scan_failed(scan_id, message)
        )
        self.start_background_worker(worker)

    def start_scan_progress(self, root: Path) -> None:
        self.folder_stats_button.setEnabled(False)
        self.scan_progress.setRange(0, 0)
        self.scan_progress_label.setText(f"正在遍历：{root}")
        self.scan_progress_label.setToolTip(str(root))
        self.scan_progress_panel.setVisible(True)

    def scan_progress_changed(self, value: tuple[int, Path]) -> None:
        scan_id, path = value
        if scan_id != self.scan_id:
            return
        displayed = str(path)
        if len(displayed) > 110:
            displayed = f"…{displayed[-109:]}"
        self.scan_progress_label.setText(f"正在遍历：{displayed}")
        self.scan_progress_label.setToolTip(str(path))

    def finish_scan_progress(self) -> None:
        self.folder_stats_button.setEnabled(self.current_root is not None)
        self.scan_progress_panel.setVisible(False)
        self.scan_progress_label.clear()
        self.scan_progress_label.setToolTip("")
        self.scan_progress.setRange(0, 1)
        self.scan_progress.setValue(0)

    def scan_failed(self, scan_id: int, message: str) -> None:
        if scan_id != self.scan_id:
            return
        self.finish_scan_progress()
        self.show_error(message)

    def scan_finished(
        self,
        scan_id: int,
        calculate_stats: bool,
        value: tuple[ScanResult, list[PhotoRecord]],
    ) -> None:
        if scan_id != self.scan_id:
            return
        result, records = value
        if self.current_root is None or result.root != self.current_root:
            self.finish_scan_progress()
            return
        self.finish_scan_progress()
        self.current_directories = result.directories
        self.current_folder_stats = result.folder_stats
        self.current_video_count = sum(
            1 for record in records if record.is_video
        )
        photo_total = len(records) - self.current_video_count
        self.populate_gallery(result.directories, records, result.folder_stats)
        size = result.tree_total_bytes
        scope = ""
        if result.directories:
            scope = "（含子文件夹）" if size is not None else "（不包含子文件夹）"
        if size is None:
            size = result.direct_total_bytes
        partial = " · 部分项目无法读取" if result.errors else ""
        self.folder_total_size_label.setText(
            f"文件总大小{scope}：{format_bytes(size)}{partial}"
        )
        self.folder_total_size_label.setToolTip(
            f"文件总大小{scope}：{size:,} 字节。包含非媒体文件，不受搜索或类型筛选影响。"
        )
        self.folder_total_size_label.show()
        if calculate_stats:
            stats_text = " · ".join(folder_stats_lines(result.root_stats))
            message = (
                f"{stats_text} · {len(result.directories)} 个子文件夹"
                + " · 双击预览，←/→切换"
            )
        else:
            message = (
                f"已载入 {photo_total:,} 张照片、"
                f"{self.current_video_count:,} 个视频 · "
                f"{len(result.directories)} 个子文件夹"
                + " · 如需统计子文件夹，请使用文件管理器中的“统计数量与大小”"
            )
        if result.errors:
            message += f" · {len(result.errors)} 项无法读取"
        self.status.setText(message)
        self.update_zone_counts()
        QTimer.singleShot(0, self.schedule_all_visible_thumbnails)

    def show_cached_stats(self) -> None:
        if self.current_root is None:
            return
        records = self.catalog.photos(root=self.current_root)
        video_count = sum(1 for record in records if record.is_video)
        photo_count = len(records) - video_count
        size = sum(record.size_bytes for record in records)
        self.status.setText(
            f"缓存统计（上次扫描）：{photo_count:,} 张照片、"
            f"{video_count:,} 个视频 · {format_bytes(size)}；"
            "点击“统计数量与大小”更新统计。"
        )

    def populate_gallery(
        self,
        directories: tuple[Path, ...] | list[Path],
        records: list[PhotoRecord],
        folder_stats: dict[Path, FolderStats] | None = None,
    ) -> None:
        self.clear_retained_preview()
        if records:
            edits = self.catalog.photo_edits(
                record.path for record in records
            )
            records = [
                replace(record, edit=edits.get(record.path))
                for record in records
            ]
        self.gallery_model.clear()
        self.gallery_items = {}
        self.thumbnail_ready = set()
        folder_stats = folder_stats or {}
        folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        for directory in directories:
            stats = folder_stats.get(directory)
            item = QStandardItem()
            if stats is None:
                item.setText(f"{directory.name}\n未扫描")
                item.setToolTip(f"{directory.name}\n未扫描\n双击进入")
            else:
                lines = folder_stats_lines(stats)
                summary = " · ".join(lines)
                item.setText(f"{directory.name}\n{summary}")
                item.setToolTip(f"{directory.name}\n" + "\n".join(lines) + "\n双击进入")
                item.setData(stats, DIRECTORY_STATS_ROLE)
            item.setIcon(folder_icon)
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            item.setEditable(False)
            item.setData(str(directory), PATH_ROLE)
            item.setData(True, DIRECTORY_ROLE)
            self.gallery_model.appendRow(item)
            self.gallery_items[str(directory).casefold()] = item

        records.sort(key=lambda record: record.path.name.casefold())
        video_paths = [record.path for record in records if record.is_video]
        self.video_segment_counts = (
            {
                str(path).casefold(): count
                for path, count in self.catalog.video_segment_counts(
                    video_paths
                ).items()
            }
            if video_paths
            else {}
        )
        for record in records:
            key = str(record.path).casefold()
            segment_count = self.video_segment_counts.get(key, 0)
            item = QStandardItem()
            item.setText(photo_label(record, segment_count))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            item.setEditable(False)
            item.setData(str(record.path), PATH_ROLE)
            item.setData(False, DIRECTORY_ROLE)
            item.setData(record, RECORD_ROLE)
            preview_source = (
                record.rendered_path
                if record.rendered_path and record.rendered_path.is_file()
                else record.path
            )
            cached = self.thumbnail_cache.get(key)
            if (
                cached is not None
                and cached.source == preview_source
                and cached.size_bytes == record.size_bytes
                and cached.modified_ns == record.modified_ns
                and cached.edit_key == (
                    record.edit.fingerprint() if record.edit else ""
                )
            ):
                item.setData(cached.pixmap, THUMBNAIL_ROLE)
                if cached.resolution is not None:
                    item.setData(cached.resolution, RESOLUTION_ROLE)
                self.thumbnail_ready.add(key)
            self.update_photo_item_tooltip(item, record, segment_count)
            self.gallery_model.appendRow(item)
            self.gallery_items[key] = item

        self.update_zone_counts()
        self.update_extract_clip_buttons()
        self.load_capture_times_for_sort()

    @staticmethod
    def capture_sort_file_key(record: PhotoRecord) -> tuple[Path, int, int]:
        return (record.path, record.size_bytes, record.modified_ns)

    def load_capture_times_for_sort(self) -> None:
        if (
            self.capture_sort_token is not None
            or self.current_proxy("retained").sort_mode
            not in CAPTURE_SORT_MODES
        ):
            return
        candidates = []
        for item in self.gallery_items.values():
            record: PhotoRecord | None = item.data(RECORD_ROLE)
            if (
                record is not None
                and record.collection_state == "retained"
                and record.captured_at is None
                and self.capture_sort_file_key(record) not in self.capture_sort_checked
            ):
                candidates.append(record)
        if not candidates:
            return

        token = CancellationToken()
        self.capture_sort_token = token
        self.status.setText("正在读取拍摄时间以排序…")

        def task() -> dict[tuple[Path, int, int], datetime | None]:
            dates = {}
            for record in candidates:
                token.check()
                if record.is_video:
                    try:
                        captured = probe_video(record.path).captured_at
                    except (OSError, VideoError):
                        captured = None
                else:
                    captured = read_capture_time(record.path)
                dates[self.capture_sort_file_key(record)] = captured
            token.check()
            return dates

        worker = Worker(task)
        worker.signals.finished.connect(
            lambda dates: self.capture_sort_times_ready(token, dates)
        )
        worker.signals.failed.connect(
            lambda _message: self.capture_sort_times_ready(token, {})
        )
        self.start_background_worker(worker)

    def capture_sort_times_ready(
        self,
        token: CancellationToken,
        dates: dict[tuple[Path, int, int], datetime | None],
    ) -> None:
        if token is not self.capture_sort_token:
            return
        self.capture_sort_token = None
        self.capture_sort_checked.update(dates)
        capture_times = {}
        for file_key, captured in dates.items():
            if captured is None:
                continue
            path, _, _ = file_key
            key = str(path).casefold()
            item = self.gallery_items.get(key)
            if item is None:
                continue
            record: PhotoRecord = item.data(RECORD_ROLE)
            if (
                record.captured_at is not None
                or self.capture_sort_file_key(record) != file_key
            ):
                continue
            updated = replace(record, captured_at=captured)
            segment_count = self.video_segment_counts.get(key, 0)
            item.setData(updated, RECORD_ROLE)
            item.setText(photo_label(updated, segment_count))
            self.update_photo_item_tooltip(item, updated, segment_count)
            capture_times[path] = captured
        if capture_times:
            self.catalog.set_capture_times(capture_times)
            self.update_zone_counts()
            QTimer.singleShot(0, self.schedule_all_visible_thumbnails)
        if self.status.text() == "正在读取拍摄时间以排序…":
            self.status.setText(
                "拍摄时间读取完毕 · 无拍摄时间的文件排在最后"
                if dates
                else "无法读取拍摄时间"
            )
        if dates:
            self.load_capture_times_for_sort()

    def cancel_capture_sort(self) -> None:
        if self.capture_sort_token is not None:
            self.capture_sort_token.cancel()
            self.capture_sort_token = None

    def schedule_visible_thumbnails(self, zone: str) -> None:
        token = self.background_token
        view = self.current_view(zone)
        proxy = self.current_proxy(zone)
        if proxy.rowCount() == 0:
            return
        viewport = view.viewport().rect()
        sample_points = (
            QPoint(8, 8),
            QPoint(viewport.width() // 2, viewport.height() // 2),
            QPoint(max(8, viewport.width() - 8), max(8, viewport.height() - 8)),
            QPoint(8, max(8, viewport.height() - 8)),
        )
        visible_rows = [
            index.row()
            for point in sample_points
            if (index := view.indexAt(point)).isValid()
        ]
        if not visible_rows:
            start = 0
            end = min(proxy.rowCount(), 48)
        else:
            start = max(0, min(visible_rows) - 8)
            columns = max(1, viewport.width() // view.gridSize().width())
            visible_rows_count = (
                max(1, viewport.height() // view.gridSize().height()) + 3
            )
            end = min(
                proxy.rowCount(),
                start + columns * visible_rows_count + columns * 2,
            )

        for row in range(start, end):
            proxy_index = proxy.index(row, 0)
            item = self.selected_item(zone, proxy_index)
            if item is None or item.data(DIRECTORY_ROLE):
                continue
            record: PhotoRecord = item.data(RECORD_ROLE)
            key = str(record.path).casefold()
            if key in self.thumbnail_pending or key in self.thumbnail_ready:
                continue
            self.thumbnail_pending.add(key)
            preview_source = (
                record.rendered_path
                if record.rendered_path and record.rendered_path.is_file()
                else record.path
            )

            if record.is_video:

                def load_video(
                    original=record.path,
                    known_captured=record.captured_at,
                    known_duration=record.duration_ms,
                    known_width=record.width,
                    known_height=record.height,
                ) -> ThumbnailResult:
                    token.check()
                    preview = create_video_thumbnail(original, THUMBNAIL_EDGE)
                    duration = known_duration
                    width, height = known_width, known_height
                    captured = known_captured
                    try:
                        info = probe_video(original)
                    except (VideoError, OSError):
                        info = None
                    if info is not None:
                        duration = info.duration_ms or duration
                        width = width or info.display_width
                        height = height or info.display_height
                        captured = captured or info.captured_at
                    token.check()
                    resolution = (width, height) if width and height else None
                    return ThumbnailResult(
                        original,
                        original,
                        preview,
                        captured,
                        resolution,
                        duration,
                        True,
                    )

                worker = Worker(load_video)
            else:

                def load(
                    original=record.path,
                    source=preview_source,
                    known_date=record.captured_at,
                    edit=record.edit,
                ) -> ThumbnailResult:
                    token.check()
                    preview = create_preview(source, THUMBNAIL_EDGE, edit)
                    captured = known_date or read_capture_time(original)
                    try:
                        resolution = image_dimensions(original, edit)
                    except (OSError, ValueError, RuntimeError):
                        resolution = None
                    token.check()
                    return ThumbnailResult(
                        original,
                        source,
                        preview,
                        captured,
                        resolution,
                        edit_key=edit.fingerprint() if edit else "",
                    )

                worker = Worker(load)
            worker.signals.finished.connect(
                lambda result, token=token: self.thumbnail_finished(result, token)
            )
            worker.signals.failed.connect(
                lambda _message, source_path=record.path, token=token: (
                    self.thumbnail_failed(source_path, token)
                )
            )
            self.start_background_worker(worker)

    def thumbnail_finished(
        self,
        result: ThumbnailResult,
        token: CancellationToken | None = None,
    ) -> None:
        if token is not None and token is not self.background_token:
            return
        key = str(result.path).casefold()
        self.thumbnail_pending.discard(key)
        self.thumbnail_ready.add(key)
        item = self.gallery_items.get(key)
        if item is None:
            return
        record: PhotoRecord = item.data(RECORD_ROLE)
        changed = False
        segment_count = self.video_segment_counts.get(key, 0)
        if result.captured_at and record.captured_at is None:
            self.catalog.set_capture_time(result.path, result.captured_at)
            record = replace(record, captured_at=result.captured_at)
            changed = True
        if result.is_video:
            duration = record.duration_ms
            width, height = record.width, record.height
            if result.duration_ms is not None:
                duration = result.duration_ms
            if result.resolution is not None:
                width, height = result.resolution
            if (duration, width, height) != (
                record.duration_ms,
                record.width,
                record.height,
            ):
                self.catalog.set_video_metadata(
                    result.path,
                    duration_ms=duration,
                    width=width,
                    height=height,
                )
                record = replace(
                    record,
                    duration_ms=duration,
                    width=width,
                    height=height,
                )
                changed = True
        if result.resolution is not None:
            item.setData(result.resolution, RESOLUTION_ROLE)
        if changed:
            item.setData(record, RECORD_ROLE)
            item.setText(photo_label(record, segment_count))
            self.update_photo_item_tooltip(item, record, segment_count)
        pixmap = QPixmap(str(result.preview))
        item.setData(pixmap, THUMBNAIL_ROLE)
        self.thumbnail_cache[key] = ThumbnailCacheEntry(
            source=result.preview_source,
            size_bytes=record.size_bytes,
            modified_ns=record.modified_ns,
            pixmap=pixmap,
            resolution=result.resolution,
            duration_ms=record.duration_ms,
            edit_key=result.edit_key,
        )

    def update_photo_item_tooltip(
        self,
        item: QStandardItem,
        record: PhotoRecord,
        segment_count: int = 0,
    ) -> None:
        resolution = item.data(RESOLUTION_ROLE)
        if not (
            isinstance(resolution, (tuple, list)) and len(resolution) == 2
        ) and record.is_video:
            resolution = (
                (record.width, record.height)
                if record.width and record.height
                else None
            )
        resolution_text = (
            f"{resolution[0]} × {resolution[1]}"
            if isinstance(resolution, (tuple, list)) and len(resolution) == 2
            else "未知"
        )
        rating_text = f"{record.rating} 分" if record.rating else "未评分"
        lines = [record.path.name]
        if record.is_video:
            lines.append(f"时长：{format_clock(record.duration_ms)}")
            lines.append(
                f"精选片段：{segment_count} 段"
                if segment_count
                else "精选片段：未标记"
            )
        lines.append(f"拍摄时间：{capture_time_text(record)}")
        lines.append(f"分辨率：{resolution_text}")
        lines.append(f"评分：{rating_text}")
        item.setToolTip("\n".join(lines))

    def thumbnail_failed(
        self,
        source: Path,
        token: CancellationToken | None = None,
    ) -> None:
        if token is not None and token is not self.background_token:
            return
        key = str(source).casefold()
        self.thumbnail_pending.discard(key)
        self.thumbnail_ready.add(key)

    def clear_retained_preview(
        self, text: str = "选择照片或视频以预览"
    ) -> None:
        self.hide_video_overlay()
        self._current_preview_selection = None
        self.preview_token.cancel()
        self.preview_token = CancellationToken()
        if self.retained_preview is not None:
            self.retained_preview.clear_preview(text)
            self.retained_preview.clear_histogram()
        if self.side_preview is not None:
            self.side_preview.clear_preview(text)
            self.side_preview.clear_histogram()
        self.set_preview_mode("hidden")

    def active_preview_pane(self) -> PhotoPreviewPane | None:
        if self.preview_mode == "side":
            return self.side_preview
        return self.retained_preview

    def set_preview_mode(self, mode: str) -> None:
        if mode not in {"hidden", "bottom", "side"}:
            return
        self.preview_mode = mode
        if (
            self.retained_preview is None
            or self.side_preview is None
            or self.retained_preview_container is None
        ):
            return
        self.retained_preview_container.setVisible(mode == "bottom")
        self.side_preview_panel.setVisible(mode == "side")
        if mode == "bottom":
            self.retained_preview_splitter.setSizes([500, 500])
        elif mode == "hidden":
            self.retained_preview_splitter.setSizes([1000, 0])
        self.apply_preview_layout()
        QTimer.singleShot(0, self.apply_preview_layout)

    def apply_preview_layout(self) -> None:
        if self.retained_preview is None or self.side_preview is None:
            return
        total = max(1, self.content_splitter.width())
        if self.preview_mode == "side":
            preview = min(total, max(500, int(total * 0.30)))
            side = (total - preview) // 2
            self.content_splitter.setSizes([side, preview, total - side - preview])
        else:
            self.content_splitter.setSizes([total // 2, 0, total - total // 2])

    def schedule_retained_selection_update(self, *_args) -> None:
        self.preview_selection_timer.start(0)

    def retained_selection_changed(self, *_args) -> None:
        if self.retained_preview is None:
            return
        records = self.selected_records("retained")
        self.update_extract_clip_buttons()
        if len(records) != 1:
            self.hide_video_overlay()
            text = (
                f"已选择 {len(records)} 个文件"
                if records
                else "选择照片或视频以预览"
            )
            self.clear_retained_preview(text)
            return
        record = records[0]
        if record.is_video:
            if (
                self._current_preview_selection == record.path
                and self._video_overlay_record == record.path
            ):
                return
            self.show_video_overlay(record)
            return
        self.hide_video_overlay()
        if (
            self._current_preview_selection == record.path
            and self.preview_mode != "hidden"
        ):
            return
        self._current_preview_selection = record.path
        source = (
            record.rendered_path
            if record.rendered_path and record.rendered_path.is_file()
            else record.path
        )
        self.preview_token.cancel()
        self.preview_token = CancellationToken()
        token = self.preview_token
        edit = record.edit
        if self.preview_mode == "hidden":
            self.set_preview_mode("bottom")
        active_preview = self.active_preview_pane()
        if active_preview is not None:
            active_preview.clear_preview("照片加载中…")
            active_preview.set_histogram_message("正在计算直方图…")

        def load() -> tuple[Path, HistogramData]:
            token.check()
            preview = create_preview(source, RETAINED_PREVIEW_EDGE, edit)
            histogram = compute_histogram(preview)
            token.check()
            return preview, histogram

        worker = Worker(load)
        worker.signals.finished.connect(
            lambda result, token=token: self.retained_preview_loaded(
                result,
                token,
            )
        )
        worker.signals.failed.connect(
            lambda _message, token=token: self.retained_preview_failed(token)
        )
        self.start_background_worker(worker)

    def retained_preview_loaded(
        self,
        result: tuple[Path, HistogramData],
        token: CancellationToken,
    ) -> None:
        if token is not self.preview_token or self.retained_preview is None:
            return
        preview, histogram = result
        pixmap = QPixmap(str(preview))
        if pixmap.isNull():
            self._current_preview_selection = None
            active_preview = self.active_preview_pane()
            if active_preview is not None:
                active_preview.clear_preview("无法载入预览")
                active_preview.clear_histogram()
            return
        self.set_preview_mode(
            "bottom" if pixmap.width() >= pixmap.height() else "side"
        )
        active_preview = self.active_preview_pane()
        if active_preview is not None:
            active_preview.set_preview_pixmap(pixmap)
            active_preview.set_histogram_data(histogram)

    def retained_preview_failed(self, token: CancellationToken) -> None:
        if token is not self.preview_token or self.retained_preview is None:
            return
        self._current_preview_selection = None
        active_preview = self.active_preview_pane()
        if active_preview is not None:
            active_preview.clear_preview("无法载入预览")
            active_preview.clear_histogram()

    def activate_entry(self, index, zone: str) -> None:
        item = self.selected_item(zone, index)
        if item is None:
            return
        path = Path(item.data(PATH_ROLE))
        if item.data(DIRECTORY_ROLE):
            self.navigate_to(path)
            return
        self.open_viewer(index, zone)

    def open_viewer(self, selected_index, zone: str | None = None) -> None:
        zone = zone or self.active_zone
        proxy = self.current_proxy(zone)
        records: list[PhotoRecord] = []
        selected_item = self.selected_item(zone, selected_index)
        if selected_item is None or selected_item.data(DIRECTORY_ROLE):
            return
        selected_path = Path(selected_item.data(PATH_ROLE))
        selected_position = 0
        for row in range(proxy.rowCount()):
            item = self.selected_item(zone, proxy.index(row, 0))
            if item is None or item.data(DIRECTORY_ROLE):
                continue
            record = item.data(RECORD_ROLE)
            if record.path == selected_path:
                selected_position = len(records)
            records.append(record)
        if not records:
            return
        viewer = PhotoViewerDialog(records, selected_position, self.pool, self)
        viewer.ratingRequested.connect(
            lambda rating: self.rate_record(
                viewer.current_record(), rating, viewer
            )
        )
        viewer.processingRequested.connect(
            lambda: self._change_viewer_zone(viewer, self.mark_processing)
        )
        viewer.deleteRequested.connect(
            lambda: self._change_viewer_zone(viewer, self.mark_pending_delete)
        )
        viewer.restoreRequested.connect(
            lambda: self._change_viewer_zone(viewer, self.restore_photo)
        )
        viewer.exec()

    @staticmethod
    def _change_viewer_zone(viewer: PhotoViewerDialog, callback) -> None:
        callback(viewer.current_record().path)
        viewer.accept()

    def open_viewer_for_path(
        self,
        path: Path,
        zone: str = "pending_processing",
    ) -> None:
        proxy = self.current_proxy(zone)
        for row in range(proxy.rowCount()):
            index = proxy.index(row, 0)
            item = self.selected_item(zone, index)
            if item is not None and not item.data(DIRECTORY_ROLE):
                record: PhotoRecord = item.data(RECORD_ROLE)
                if record.path == path:
                    self.set_active_zone(zone)
                    self.views[zone].setFocus()
                    self.open_viewer(index, zone)
                    return

    def reload_gallery(self) -> None:
        if self.current_root is not None:
            self.populate_gallery(
                self.current_directories,
                self.catalog.photos(root=self.current_root),
                self.current_folder_stats,
            )
            QTimer.singleShot(0, self.schedule_all_visible_thumbnails)

    def find_similar_photos(self) -> None:
        if self.current_root is None:
            return
        root = self.current_root
        records = [
            record
            for record in self.catalog.photos(
                root=root, collection_state="retained"
            )
            if record.is_photo
        ]
        similarity_threshold = int(
            self.settings.value(
                "similarity_threshold",
                DEFAULT_SIMILARITY_THRESHOLD,
            )
        )
        max_capture_gap_seconds = int(
            self.settings.value(
                "max_capture_gap_seconds",
                DEFAULT_MAX_CAPTURE_GAP_SECONDS,
            )
        )
        if len(records) < 2:
            QMessageBox.information(
                self, "照片不足", "当前文件夹的工作区至少需要两张照片。"
            )
            return

        self.similarity_request_id += 1
        request_id = self.similarity_request_id
        token = self.background_token
        self.similarity_button.setEnabled(False)
        self.similarity_button.setText("正在分析…")
        self.status.setText(f"正在分析工作区的 {len(records):,} 张照片…")

        def task() -> SimilarityResult:
            token.check()
            records_with_times: list[PhotoRecord] = []
            capture_times = {}
            unknown_dates = [
                record for record in records if record.captured_at is None
            ]
            for completed, record in enumerate(unknown_dates, start=1):
                token.check()
                captured_at = read_capture_time(record.path)
                if captured_at is not None:
                    record = replace(record, captured_at=captured_at)
                    capture_times[record.path] = captured_at
                records_with_times.append(record)
                self.similarity_reporter.report(
                    (request_id, "time", completed, len(unknown_dates))
                )
            timed_paths = {str(record.path).casefold() for record in records_with_times}
            records_with_times.extend(
                record
                for record in records
                if str(record.path).casefold() not in timed_paths
            )
            token.check()
            self.catalog.set_capture_times(capture_times)
            cached = self.catalog.cached_similarity_fingerprints(records_with_times)
            result = analyze_similar_photos(
                records_with_times,
                cached,
                progress=lambda completed, total: self.similarity_reporter.report(
                    (request_id, "hash", completed, total)
                ),
                token=token,
                similarity_threshold=similarity_threshold,
                max_capture_gap_seconds=max_capture_gap_seconds,
            )
            token.check()
            self.catalog.store_similarity_fingerprints(
                records_with_times, result.fingerprints
            )
            return result

        worker = Worker(task)
        worker.signals.finished.connect(
            lambda result, root=root, request_id=request_id: (
                self.similarity_scan_finished(root, request_id, result)
            )
        )
        worker.signals.failed.connect(
            lambda message, root=root, request_id=request_id: (
                self.similarity_scan_failed(root, request_id, message)
            )
        )
        self.start_background_worker(worker)

    def similarity_progress_changed(
        self, value: tuple[int, str, int, int]
    ) -> None:
        request_id, phase, completed, total = value
        if (
            request_id == self.similarity_request_id
            and self.similarity_button.isEnabled() is False
        ):
            label = "读取拍摄时间" if phase == "time" else "分析画面"
            self.similarity_button.setText(f"{label} {completed}/{total}")

    def similarity_scan_failed(
        self, root: Path, request_id: int, message: str
    ) -> None:
        if request_id != self.similarity_request_id:
            return
        self.similarity_button.setEnabled(True)
        self.similarity_button.setText("相似照片")
        if self.current_root == root:
            self.show_error(message)

    def similarity_scan_finished(
        self, root: Path, request_id: int, result: SimilarityResult
    ) -> None:
        if request_id != self.similarity_request_id:
            return
        self.similarity_button.setEnabled(True)
        self.similarity_button.setText("相似照片")
        if self.current_root != root:
            return
        if not result.groups:
            message = "没有找到相似照片组。"
            if result.failed_count:
                message += f" {result.failed_count} 张候选照片无法读取。"
            QMessageBox.information(self, "分析完成", message)
            return

        dialog = PairwiseSimilarityDialog(result.groups, self.pool, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        staged = 0
        skipped = 0
        for path in dialog.selected_paths:
            record = self.catalog.photo(path)
            if (
                record is None
                or record.collection_state != "retained"
                or self.is_busy(path)
            ):
                skipped += 1
                continue
            self.catalog.set_collection_state(path, "pending_delete")
            staged += 1

        self.reload_gallery()
        message = f"已将 {staged} 张照片暂存到待删除区；文件尚未删除。"
        if skipped:
            message += f" {skipped} 张状态已变化或正在处理，已跳过。"
        if result.failed_count:
            message += f"另有 {result.failed_count} 张候选照片无法读取。"
        self.status.setText(message)

    def select_in_zone(self, path: Path, zone: str) -> None:
        self.select_paths_in_zone([path], zone)

    def select_paths_in_zone(self, paths: list[Path], zone: str) -> None:
        if not paths:
            return
        self.set_active_zone(zone)
        proxy = self.current_proxy(zone)
        view = self.current_view(zone)
        view.setFocus()
        targets = {str(path).casefold() for path in paths}
        matches = []
        for row in range(proxy.rowCount()):
            index = proxy.index(row, 0)
            item = self.item_for_proxy_index(zone, index)
            if (
                item is not None
                and not item.data(DIRECTORY_ROLE)
                and str(item.data(PATH_ROLE)).casefold() in targets
            ):
                matches.append(index)
        if not matches:
            return
        view.clearSelection()
        view.setCurrentIndex(matches[0])
        for index in matches[1:]:
            view.selectionModel().select(
                index,
                QItemSelectionModel.SelectionFlag.Select,
            )
        view.scrollTo(matches[0], GalleryView.ScrollHint.PositionAtCenter)

    def rate_selected(self, rating: int, zone: str) -> None:
        records = self.selected_records(zone)
        if not records:
            self.status.setText("请先选择照片。")
            return
        updated = 0
        skipped = 0
        for record in records:
            if self.is_busy(record.path):
                skipped += 1
                continue
            self.catalog.set_rating(record.path, rating)
            self._update_record_item(replace(record, rating=rating))
            updated += 1
        message = (
            f"已清除 {updated} 张照片的评分。"
            if rating == 0
            else f"已将 {updated} 张照片标为 {rating} 分。"
        )
        if skipped:
            message += f" {skipped} 张正在处理，已跳过。"
        self.status.setText(message)

    def _update_record_item(self, record: PhotoRecord) -> None:
        key = str(record.path).casefold()
        item = self.gallery_items.get(key)
        if item is not None:
            item.setData(record, RECORD_ROLE)
            segment_count = self.video_segment_counts.get(key, 0)
            item.setText(photo_label(record, segment_count))
            self.update_photo_item_tooltip(item, record, segment_count)

    def rate_record(
        self, record: PhotoRecord, rating: int, viewer: PhotoViewerDialog | None = None
    ) -> None:
        if self.is_busy(record.path):
            self.status.setText("该照片正在导出，暂不能修改评分。")
            return
        self.catalog.set_rating(record.path, rating)
        updated = replace(record, rating=rating)
        self._update_record_item(updated)
        if viewer is not None:
            viewer.set_current_record(updated)

    def mark_processing_selected(self, zone: str) -> None:
        records = self.selected_records(zone)
        if not records:
            self.status.setText("请先选择照片。")
            return
        self.mark_processing_paths([record.path for record in records])

    def mark_processing(self, path: Path) -> None:
        self.mark_processing_paths([path])

    def mark_processing_paths(self, paths: list[Path]) -> None:
        moved: list[Path] = []
        skipped = 0
        video_skipped = 0
        for path in paths:
            if self.is_busy(path):
                skipped += 1
                continue
            record = self.catalog.photo(path)
            if record is None:
                skipped += 1
                continue
            if record.is_video:
                video_skipped += 1
                continue
            if record.collection_state != "pending_processing":
                self._cleanup_rendered(record.rendered_path)
                self.catalog.set_rendered_path(path, None)
                self.catalog.set_collection_state(path, "pending_processing")
            moved.append(path)
        if not moved:
            if video_skipped:
                self.status.setText("视频不支持待处理区，请选择照片。")
            else:
                self.status.setText("没有可移入待处理区的照片。")
            return
        self.reload_gallery()
        self.select_paths_in_zone(moved, "pending_processing")
        message = f"已将 {len(moved)} 张照片加入待处理区；完成调整后获取编辑版。"
        if skipped:
            message += f" {skipped} 张正在处理或状态已变化，已跳过。"
        if video_skipped:
            message += f" {video_skipped} 个视频已跳过。"
        self.status.setText(message)

    def move_selected_to_delete(self, zone: str) -> None:
        records = self.selected_records(zone)
        if not records:
            self.status.setText("请先选择照片。")
            return
        self.mark_pending_delete_paths([record.path for record in records])

    def mark_pending_delete(self, path: Path) -> None:
        self.mark_pending_delete_paths([path])

    def mark_pending_delete_paths(self, paths: list[Path]) -> None:
        moved: list[Path] = []
        skipped = 0
        for path in paths:
            if self.is_busy(path):
                skipped += 1
                continue
            record = self.catalog.photo(path)
            if record is None or record.collection_state == "pending_delete":
                skipped += 1
                continue
            self.catalog.set_collection_state(path, "pending_delete")
            moved.append(path)
        if not moved:
            self.status.setText("没有可移入待删除区的照片。")
            return
        self.reload_gallery()
        self.select_paths_in_zone(moved, "pending_delete")
        message = f"已将 {len(moved)} 张照片暂存到待删除区，文件尚未删除。"
        if skipped:
            message += f" {skipped} 张正在处理或已在该区，已跳过。"
        self.status.setText(message)

    def restore_selected(self, zone: str) -> None:
        records = self.selected_records(zone)
        if not records:
            self.status.setText("请先选择照片。")
            return
        self.restore_paths([record.path for record in records])

    def restore_photo(self, path: Path) -> None:
        self.restore_paths([path])

    def restore_paths(self, paths: list[Path]) -> None:
        restored: list[Path] = []
        skipped = 0
        for path in paths:
            if self.is_busy(path):
                skipped += 1
                continue
            record = self.catalog.photo(path)
            if record is None or record.collection_state == "retained":
                skipped += 1
                continue
            if record.collection_state == "pending_processing":
                self._cleanup_rendered(record.rendered_path)
                self.catalog.set_rendered_path(path, None)
                self.catalog.set_exposure_issue(path, None)
            self.catalog.set_collection_state(path, "retained")
            restored.append(path)
        if not restored:
            self.status.setText("没有可恢复的照片。")
            return
        self.reload_gallery()
        self.select_paths_in_zone(restored, "retained")
        message = f"已将 {len(restored)} 张照片恢复到工作区。"
        if skipped:
            message += f" {skipped} 张正在处理或无需恢复，已跳过。"
        self.status.setText(message)

    def send_to_lightroom(self) -> None:
        selected = self.selected_records()
        records = [record for record in selected if record.is_photo]
        video_skipped = len(selected) - len(records)
        if not records:
            self.status.setText(
                "视频不能发送到 Lightroom，请选择照片。"
                if video_skipped
                else "请先选择照片。"
            )
            return
        queued = 0
        skipped = 0
        errors = 0
        queued_records: list[PhotoRecord] = []
        for record in records:
            if record.lr_sync_state in {
                "pending_import",
                "pending_remove",
                "synced",
            }:
                skipped += 1
                continue
            try:
                self.queue_operation("import", record.path)
                queued += 1
                queued_records.append(record)
            except Exception:
                errors += 1
        for record in queued_records:
            self._update_record_item(
                replace(record, lr_sync_state="pending_import")
            )
        message = f"已排队发送 {queued} 张照片到 Lightroom。"
        if skipped:
            message += f" {skipped} 张已在 Catalog 或等待处理，已跳过。"
        if errors:
            message += f" {errors} 张写入请求失败。"
        if video_skipped:
            message += f" {video_skipped} 个视频已跳过。"
        if queued:
            message += " 请启动 Lightroom Classic 并启用 LiteGallery 插件。"
        self.status.setText(message)

    def get_lightroom_render(self) -> None:
        selected = self.selected_records()
        records = [record for record in selected if record.is_photo]
        video_skipped = len(selected) - len(records)
        if not records:
            self.status.setText(
                "视频没有 Lightroom 编辑版，请选择照片。"
                if video_skipped
                else "请先选择照片。"
            )
            return
        queued_imports = 0
        queued_renders = 0
        skipped = 0
        errors = 0
        queued_import_records: list[PhotoRecord] = []
        pending_render_paths = {
            Path(operation["path"]).resolve()
            for operation in self.catalog.pending_operations()
            if operation["action"] == "render" and operation["state"] == "pending"
        }
        for record in records:
            if (
                self.is_busy(record.path)
                or record.collection_state == "pending_delete"
            ):
                skipped += 1
                continue
            if record.lr_sync_state != "synced":
                if record.lr_sync_state == "pending_import":
                    skipped += 1
                    continue
                try:
                    self.queue_operation("import", record.path)
                    queued_imports += 1
                    queued_import_records.append(record)
                except Exception:
                    errors += 1
                continue
            if record.path.resolve() in pending_render_paths:
                skipped += 1
                continue
            operation_id = uuid.uuid4().hex
            output_dir = self.bridge.root / "renders" / operation_id
            try:
                self.queue_operation(
                    "render",
                    record.path,
                    followup="render",
                    output_path=output_dir,
                    operation_id=operation_id,
                )
                queued_renders += 1
            except Exception:
                errors += 1
        for record in queued_import_records:
            self._update_record_item(
                replace(record, lr_sync_state="pending_import")
            )
        if queued_renders:
            self.status.setText(
                f"已请求 {queued_renders} 张照片的 Lightroom 编辑预览。"
                + (
                    f" 另有 {queued_imports} 张已排队发送到 Lightroom，"
                    "导入完成后再次获取编辑版。"
                    if queued_imports
                    else ""
                )
            )
        elif queued_imports:
            self.status.setText(
                f"已排队发送 {queued_imports} 张照片；"
                "导入完成后再次获取编辑版。"
            )
        else:
            message = "没有可请求 Lightroom 编辑版的照片。"
            if skipped:
                message += f" {skipped} 张正在处理、待删除或已有请求。"
            if errors:
                message += f" {errors} 张写入请求失败。"
            if video_skipped:
                message += f" {video_skipped} 个视频已跳过。"
            self.status.setText(message)

    def open_in_photoshop(self) -> None:
        selected = self.selected_records()
        records = [record for record in selected if record.is_photo]
        video_skipped = len(selected) - len(records)
        if not records:
            self.status.setText(
                "视频不能发送到 Photoshop，请选择照片。"
                if video_skipped
                else "请先选择照片。"
            )
            return
        executable = str(self.settings.value("photoshop_path", "")).strip()
        if not executable or not Path(executable).is_file():
            QMessageBox.warning(
                self, "未设置 Photoshop", "请在设置中选择 Photoshop.exe。"
            )
            return
        opened = 0
        failed = 0
        for record in records:
            try:
                subprocess.Popen([executable, str(record.path)], close_fds=True)
                opened += 1
            except OSError:
                failed += 1
        message = f"已在 Photoshop 中打开 {opened} 张照片。"
        if failed:
            message += f" {failed} 张打开失败。"
        if video_skipped:
            message += f" {video_skipped} 个视频已跳过。"
        self.status.setText(message)

    def selected_video_record(self) -> PhotoRecord | None:
        record = self.selected_record()
        if record is None or not record.is_video:
            QMessageBox.information(
                self,
                "请选择视频",
                "请先在“工作区”或其他分区中选中一个视频。",
            )
            return None
        if self.is_busy(record.path):
            self.status.setText("该视频正在处理，请稍候。")
            return None
        return record

    def open_video_editor(self, record: PhotoRecord | None = None) -> None:
        if record is None:
            record = self.selected_video_record()
            if record is None:
                return
        elif self.is_busy(record.path):
            self.status.setText("该视频正在处理，请稍候。")
            return
        if not ffmpeg_available():
            QMessageBox.warning(
                self,
                "未找到 ffmpeg",
                "剪辑视频需要 ffmpeg。请在“设置”中指定 ffmpeg.exe，"
                "或安装 imageio-ffmpeg 依赖后重试。",
            )
            return
        self.pause_main_video_preview()
        existing = getattr(self, "video_editor", None)
        if existing is not None:
            try:
                if existing.isVisible() or existing.is_exporting():
                    existing.show()
                    existing.raise_()
                    existing.activateWindow()
                    if existing.is_exporting():
                        self.status.setText(
                            "已有视频任务正在进行，可在任务栏查看进度。"
                        )
                    return
                existing.deleteLater()
            except RuntimeError:
                pass
            finally:
                self.video_editor = None
        dialog = VideoEditorDialog(
            record,
            self.catalog,
            self.settings,
            self.pool,
            self,
        )
        dialog.clipsExported.connect(self.video_clips_exported)
        dialog.sourceDeleted.connect(self.video_source_deleted)
        dialog.taskStarted.connect(self.video_task_started)
        dialog.taskProgress.connect(self.video_task_progressed)
        dialog.taskFinished.connect(self.video_task_finished)
        dialog.finished.connect(self.video_editor_closed)
        self.video_editor = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def open_photo_editor(self, record: PhotoRecord | None = None) -> None:
        if record is None:
            records = self.selected_records("retained")
            record = records[0] if len(records) == 1 else None
        if record is None or record.is_video:
            self.status.setText("请先在工作区选中一张照片。")
            return
        if self.is_busy(record.path):
            self.status.setText("该照片正在处理，请稍候。")
            return
        existing = getattr(self, "photo_editor", None)
        if existing is not None:
            try:
                if (
                    existing.isVisible()
                    and getattr(existing, "record", None) is not None
                    and existing.record.path == record.path
                ):
                    existing.raise_()
                    existing.activateWindow()
                    return
                try:
                    existing.finished.disconnect(self.photo_editor_closed)
                except (RuntimeError, TypeError):
                    pass
                if existing.isVisible():
                    existing.close()
                else:
                    existing.deleteLater()
            except RuntimeError:
                pass
            finally:
                self.photo_editor = None
        dialog = PhotoEditorDialog(
            record,
            self.catalog,
            self.settings,
            self.pool,
            self,
        )
        dialog.editSaved.connect(self.photo_edit_saved)
        dialog.finished.connect(self.photo_editor_closed)
        self.photo_editor = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def photo_editor_closed(self, *_args) -> None:
        self.photo_editor = None

    def photo_edit_saved(self, path: object, edit: object) -> None:
        photo_path = Path(path)
        key = str(photo_path).casefold()
        item = self.gallery_items.get(key)
        if item is not None:
            record = item.data(RECORD_ROLE)
            if record is not None:
                normalized = (
                    edit
                    if edit is not None and not edit.is_identity
                    else None
                )
                item.setData(
                    replace(record, edit=normalized),
                    RECORD_ROLE,
                )
            item.setData(QPixmap(), THUMBNAIL_ROLE)
        self.thumbnail_cache.pop(key, None)
        self.thumbnail_ready.discard(key)
        self.thumbnail_pending.discard(key)
        if self._current_preview_selection == photo_path:
            self._current_preview_selection = None
        self.status.setText(f"已保存照片调整：{photo_path.name}")
        self.retained_selection_changed()
        self.schedule_visible_thumbnails("retained")

    def video_editor_closed(self, *_args) -> None:
        self.video_editor = None
        if hasattr(self, "video_task_bar"):
            self.video_task_bar.setVisible(False)

    def pause_main_video_preview(self) -> None:
        """Stop preview playback while the segment editor is open."""
        player = getattr(self, "video_preview_player", None)
        if player is None:
            return
        try:
            player.pause()
        except RuntimeError:
            pass

    def video_task_started(self, title: str) -> None:
        self.video_task_label.setText(title)
        self.video_task_progress.setValue(0)
        self.video_task_bar.setVisible(True)

    def video_task_progressed(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        try:
            percent = int(payload.get("percent", 0))
        except (TypeError, ValueError):
            percent = 0
        self.video_task_progress.setValue(max(0, min(100, percent)))
        text = str(payload.get("text", ""))
        if text:
            self.video_task_label.setText(text)

    def video_task_finished(self, summary: str) -> None:
        self.video_task_bar.setVisible(False)
        if summary:
            self.status.setText(summary)

    def cancel_video_task(self) -> None:
        dialog = getattr(self, "video_editor", None)
        if dialog is None:
            return
        try:
            dialog.cancel_task()
        except RuntimeError:
            self.video_editor = None
        self.reload_gallery()

    def video_clips_exported(self, paths: object) -> None:
        exported = [Path(path) for path in paths] if paths else []
        if exported:
            self.status.setText(
                f"已导出 {len(exported)} 个视频片段；正在更新当前文件夹。"
            )
        self.refresh_after_video_export()

    def video_source_deleted(self, path: object) -> None:
        self.status.setText(
            f"已删除原视频：{Path(path).name}；精选片段已保留。"
        )
        self.refresh_after_video_export()

    def refresh_after_video_export(self) -> None:
        if self.current_root is not None:
            self.scan_folder()

    def export_video_frame(self) -> None:
        record = self.selected_video_record()
        if record is None:
            return
        text, accepted = QInputDialog.getText(
            self,
            "导出视频画面",
            "要导出的时间点（例如 00:12.5）：",
            text="00:00.0",
        )
        if not accepted:
            return
        try:
            at_ms = parse_timecode(text)
        except ValueError as error:
            QMessageBox.warning(self, "时间无效", str(error))
            return
        if not ffmpeg_available():
            QMessageBox.warning(
                self,
                "未找到 ffmpeg",
                "导出视频画面需要 ffmpeg。请在“设置”中指定 ffmpeg.exe。",
            )
            return
        suggested = record.path.with_name(f"{record.path.stem}_画面.jpg")
        selected, _ = QFileDialog.getSaveFileName(
            self,
            "保存视频画面",
            str(suggested),
            "JPEG 图片 (*.jpg)",
        )
        if not selected:
            return
        destination = Path(selected)
        if destination.suffix.lower() not in {".jpg", ".jpeg"}:
            destination = destination.with_suffix(".jpg")
        if destination.exists():
            QMessageBox.warning(
                self, "文件已存在", f"目标文件已存在：{destination.name}"
            )
            return
        self.status.setText(f"正在导出画面：{record.path.name}")

        def task() -> Path:
            return extract_frame(record.path, destination, at_ms=at_ms)

        worker = Worker(task)
        worker.signals.finished.connect(
            lambda result: self.video_frame_exported(Path(result))
        )
        worker.signals.failed.connect(self.show_error)
        self.start_background_worker(worker)

    def video_frame_exported(self, path: Path) -> None:
        self.status.setText(f"已导出视频画面：{path.name}")

    def configure_settings(self) -> None:
        dialog = AppSettingsDialog(
            self.catalog,
            self.settings,
            self,
            on_saved=self.apply_saved_settings,
        )
        dialog.exec()

    def apply_saved_settings(self, applied: AppliedSettings) -> None:
        """Push freshly saved settings into the running UI."""

        configure_ffmpeg(applied.ffmpeg_path or None)
        self.default_gallery_sort = applied.default_gallery_sort
        self.sort_work_area(applied.default_gallery_sort)
        self.set_histogram_visible(applied.histogram_visible)
        set_default_histogram_opacity(applied.histogram_opacity)
        for preview in (self.retained_preview, self.side_preview):
            if preview is not None:
                preview.set_histogram_opacity(applied.histogram_opacity)

    def prepare_plugin(self) -> None:
        source = (
            Path(__file__).resolve().parent.parent
            / "lightroom_plugin"
            / "PhotoManager.lrplugin"
        )
        if not source.is_dir():
            QMessageBox.warning(self, "找不到插件源码", f"插件目录不存在：{source}")
            return
        destination = (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
            / "LiteGallery"
            / "LightroomPlugin"
            / "PhotoManager.lrplugin"
        )
        try:
            shutil.copytree(source, destination, dirs_exist_ok=True)
            os.startfile(str(destination.parent))
        except OSError as error:
            self.show_error(str(error))
            return
        QMessageBox.information(
            self,
            "Lightroom 插件已准备",
            "在 Lightroom Classic 的 Plug-in Manager 中点击 Add，"
            "选择 LiteGallery\\LightroomPlugin\\PhotoManager.lrplugin。",
        )

    def restore_pending_deletions(self) -> None:
        if self.current_root is None:
            return
        records = self.catalog.photos(
            root=self.current_root, collection_state="pending_delete"
        )
        if not records:
            QMessageBox.information(self, "待删除区为空", "当前文件夹没有待删除照片。")
            return
        restored = 0
        skipped = 0
        for record in records:
            if self.is_busy(record.path):
                skipped += 1
                continue
            self.catalog.set_collection_state(record.path, "retained")
            restored += 1
        self.reload_gallery()
        message = f"已从待删除区恢复 {restored} 张照片到工作区。"
        if skipped:
            message += f" {skipped} 张正在处理，稍后重试。"
        self.status.setText(message)

    def delete_selected_pending_deletions(self) -> None:
        records = self.selected_records("pending_delete")
        if not records:
            self.status.setText("请先选择要删除的照片。")
            return
        self.clear_pending_deletions(confirm=True, records=records)

    def clear_pending_deletions(
        self,
        confirm: bool = True,
        records: list[PhotoRecord] | None = None,
    ) -> None:
        if self.current_root is None:
            return
        if records is None:
            records = self.catalog.photos(
                root=self.current_root,
                collection_state="pending_delete",
            )
        if not records:
            QMessageBox.information(self, "待删除区为空", "当前文件夹没有待删除照片。")
            return
        if confirm:
            answer = QMessageBox.question(
                self,
                "删除待删除照片",
                f"将把选中的 {len(records)} 个待删除文件移入回收站。"
                "已同步的文件会先从 Lightroom Catalog 移除。继续？",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        pending = 0
        for record in records:
            if self.is_busy(record.path):
                pending += 1
                continue
            if record.lr_sync_state in {"pending_import", "pending_remove"}:
                pending += 1
                continue
            try:
                self._cleanup_rendered(record.rendered_path)
                if record.lr_sync_state == "synced":
                    self.queue_operation("remove", record.path, followup="trash")
                    pending += 1
                    continue
                if record.path.exists():
                    send2trash(str(record.path))
                self.catalog.remove_photo(record.path)
            except Exception as error:
                pending += 1
                self.status.setText(
                    f"回收失败，文件仍保留：{record.path.name}：{error}"
                )
        self.reload_gallery()
        self.status.setText(
            f"删除处理完成；{pending} 个等待 Lightroom 确认或需要重试。"
        )

    def queue_operation(
        self,
        action: str,
        path: Path,
        followup: str = "none",
        output_path: Path | None = None,
        operation_id: str | None = None,
    ) -> str:
        operation_id = operation_id or uuid.uuid4().hex
        self.catalog.add_operation(
            operation_id, action, path, followup, output_path
        )
        if action == "import":
            self.catalog.set_sync_state(path, "pending_import")
        elif action == "remove":
            self.catalog.set_sync_state(path, "pending_remove")
        self.bridge.enqueue(action, path, operation_id, output_path)
        return operation_id

    @staticmethod
    def record_for(
        path: Path,
        root: Path,
        captured_at=None,
        rating: int = 0,
    ) -> PhotoRecord:
        stat = path.stat()
        return PhotoRecord(
            path=path.resolve(),
            root=root.resolve(),
            extension=path.suffix.lower(),
            size_bytes=stat.st_size,
            modified_ns=stat.st_mtime_ns,
            captured_at=captured_at or read_capture_time(path),
            rating=rating,
        )

    def _cleanup_rendered(self, path: Path | None) -> None:
        if path is None:
            return
        render_root = (self.bridge.root / "renders").resolve()
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(render_root) or not resolved.is_file():
                return
            resolved.unlink(missing_ok=True)
            parent = resolved.parent
            if parent != render_root and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass

    def process_acks(self) -> None:
        self.dispatch_pending_operations()
        for ack_path, ack in self.bridge.pending_acks():
            operation_id = str(ack.get("operation_id", ""))
            operation = self.catalog.operation(operation_id)
            if operation is None or operation["state"] != "pending":
                self.bridge.acknowledge(ack_path)
                continue
            source = Path(operation["path"])
            action = str(operation["action"])
            if ack.get("status") != "success":
                error = str(ack.get("error", "Lightroom 插件报告操作失败。"))
                try:
                    if action == "import":
                        self.catalog.set_sync_state(source, "error")
                    elif action == "remove":
                        self.catalog.set_sync_state(source, "synced")
                    self.catalog.finish_operation(operation_id, "error", error)
                except Exception:
                    self.status.setText(
                        "保存 Lightroom 失败回执时失败；回执保留稍后重试。"
                    )
                    continue
                self.status.setText(f"Lightroom 操作失败：{error}")
                self.bridge.acknowledge(ack_path)
                self.reload_gallery()
                continue
            try:
                if action == "import":
                    self.catalog.set_sync_state(source, "synced")
                    self.catalog.finish_operation(operation_id, "success")
                    self.status.setText(f"已同步到 Lightroom：{source.name}")
                elif action == "render":
                    rendered_text = ack.get("rendered_path")
                    rendered = Path(rendered_text) if rendered_text else None
                    if rendered is None or not rendered.is_file():
                        raise FileNotFoundError("Lightroom 没有生成可用的 TIFF。")
                    current = self.catalog.photo(source)
                    if current and current.rendered_path != rendered:
                        self._cleanup_rendered(current.rendered_path)
                    self.catalog.set_rendered_path(source, rendered)
                    self.catalog.set_collection_state(source, "pending_processing")
                    self.catalog.set_exposure_issue(source, None)
                    self.catalog.finish_operation(operation_id, "success")
                    self.status.setText(
                        f"已取得 Lightroom 编辑预览：{source.name}；双击预览后可导出。"
                    )
                    self.bridge.acknowledge(ack_path)
                    self.reload_gallery()
                    self.set_active_zone("pending_processing")
                    QTimer.singleShot(
                        100,
                        lambda source_path=source: self.open_viewer_for_path(
                            source_path, "pending_processing"
                        ),
                    )
                    continue
                elif operation["followup"] in {"trash", "trash_export"}:
                    current = self.catalog.photo(source)
                    if current:
                        self._cleanup_rendered(current.rendered_path)
                    if source.exists():
                        send2trash(str(source))
                    self.catalog.remove_photo(source)
                    self.catalog.finish_operation(operation_id, "success")
                    self.status.setText(f"Lightroom 已移除并回收：{source.name}")
                else:
                    self.catalog.set_sync_state(source, "not_sent")
                    self.catalog.finish_operation(operation_id, "success")
                    self.status.setText(f"已从 Lightroom 移除：{source.name}")
            except Exception as error:
                try:
                    self.catalog.set_sync_state(source, "error")
                    self.catalog.finish_operation(operation_id, "error", str(error))
                except Exception:
                    self.status.setText("保存回执失败；回执保留，稍后重试。")
                    continue
                self.status.setText(f"Lightroom 已处理，但后续文件处理失败：{error}")
            self.bridge.acknowledge(ack_path)
            self.reload_gallery()

    def dispatch_pending_operations(self) -> None:
        for operation in self.catalog.pending_operations():
            try:
                self.bridge.enqueue(
                    operation["action"],
                    Path(operation["path"]),
                    operation["operation_id"],
                    (
                        Path(operation["output_path"])
                        if operation["output_path"]
                        else None
                    ),
                )
            except OSError as error:
                self.status.setText(f"Lightroom 请求等待写入：{error}")

    def show_error(self, message: str) -> None:
        self.status.setText(f"操作失败：{message}")
        QMessageBox.critical(self, "操作失败", message)

    def closeEvent(self, event) -> None:
        self.cancel_capture_sort()
        dialog = getattr(self, "video_editor", None)
        self.video_editor = None
        if dialog is not None:
            try:
                if getattr(dialog, "is_exporting", lambda: False)():
                    dialog.cancel_task()
                dialog.close()
            except (AttributeError, RuntimeError):
                pass
        super().closeEvent(event)


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("LiteGallery")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
