from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, replace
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
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QStyle,
    QVBoxLayout,
    QWidget,
)
from send2trash import send2trash

from .cancellation import CancellationToken
from .converter import image_dimensions
from .database import Catalog
from .export_workflow import ExportWorkflowMixin
from .gallery import (
    CARD_SIZE,
    DIRECTORY_ROLE,
    DIRECTORY_STATS_ROLE,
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
from .models import FolderStats, PhotoRecord, ScanResult
from .previews import create_preview
from .scanner import list_child_directories, read_capture_time, scan_directory
from .similarity import (
    DEFAULT_MAX_CAPTURE_GAP_SECONDS,
    DEFAULT_SIMILARITY_THRESHOLD,
    SimilarityResult,
    analyze_similar_photos,
)
from .similarity_dialog import PairwiseSimilarityDialog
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


def photo_label(record: PhotoRecord) -> str:
    rating = f"{record.rating}★" if record.rating else "未评分"
    issue = f" · {record.exposure_issue}" if record.exposure_issue else ""
    return f"{record.path.name}\n{capture_time_text(record)} · {rating}{issue}"


class MainWindow(ExportWorkflowMixin, QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("LiteGallery")
        self.resize(1400, 900)
        self.catalog = Catalog()
        self.bridge = LightroomBridge()
        self.settings = QSettings("LiteGallery", "LiteGallery")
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
        self.histogram_checks: list[QCheckBox] = []
        self.pool = QThreadPool.globalInstance()
        self.pool.setMaxThreadCount(4)
        self.current_root: Path | None = None
        self.current_directories: tuple[Path, ...] = ()
        self.current_folder_stats: dict[Path, FolderStats] = {}
        self.current_video_count = 0
        self.active_zone = "retained"
        self.gallery_items: dict[str, QStandardItem] = {}
        self.thumbnail_pending: set[str] = set()
        self.thumbnail_ready: set[str] = set()
        self.thumbnail_cache: dict[str, ThumbnailCacheEntry] = {}
        self.busy_paths: set[str] = set()
        self._export_batch = None
        self.active_workers: set[Worker] = set()
        self.background_token = CancellationToken()
        self.preview_token = CancellationToken()
        self.preview_mode = "hidden"
        self.retained_preview: PhotoPreviewPane | None = None
        self.side_preview: PhotoPreviewPane | None = None
        self.retained_preview_container: QWidget | None = None
        self._current_preview_selection: Path | None = None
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
            "评分按 1–5；E 加入待处理区；Delete 暂存删除；Backspace 恢复。"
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
            count_label.setStyleSheet("color: #68717d; padding-left: 8px;")
            heading.addWidget(title_label)
            heading.addWidget(count_label)
            heading.addStretch(1)
            select_all_button = self.compact_button("全选")
            select_all_button.clicked.connect(
                lambda _checked=False, zone=state: self.select_all_in_zone(zone)
            )
            heading.addWidget(select_all_button)
            if state == "retained":
                stats_button = self.compact_button("统计数量与大小")
                stats_button.setToolTip(
                    "递归统计当前文件夹及子文件夹的照片、视频数量和大小"
                )
                stats_button.clicked.connect(
                    lambda: self.scan_folder(
                        force_refresh=True,
                        calculate_stats=True,
                    )
                )
                heading.addWidget(stats_button)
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

        right_splitter = QSplitter(Qt.Orientation.Vertical)
        right_splitter.setChildrenCollapsible(False)
        right_splitter.addWidget(panels["pending_processing"])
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

        layout = QVBoxLayout()
        layout.addLayout(path_row)
        layout.addLayout(action_row)
        layout.addWidget(self.scan_progress_panel)
        saved_card_width = int(
            self.settings.value("thumbnail_card_width", CARD_SIZE.width())
        )
        saved_card_size = min(
            THUMBNAIL_SIZE_LEVELS,
            key=lambda level: abs(level[1].width() - saved_card_width),
        )[1]
        self.set_card_size(saved_card_size)
        layout.addWidget(self.content_splitter, 1)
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
        histogram_check = QCheckBox("显示直方图")
        histogram_check.setChecked(self.histogram_visible)
        histogram_check.toggled.connect(self.set_histogram_visible)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(histogram_check)
        layout.addLayout(header)
        self.histogram_checks.append(histogram_check)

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
            view.setCurrentIndex(first_index)

    def set_active_zone(self, zone: str) -> None:
        self.active_zone = zone
        self.schedule_visible_thumbnails(zone)

    def filter_all_zones(self, text: str) -> None:
        for proxy in self.proxies.values():
            proxy.setFilterFixedString(text)
        self.update_zone_counts()
        self.schedule_all_visible_thumbnails()

    def update_zone_counts(self) -> None:
        for zone, proxy in self.proxies.items():
            photo_count = 0
            folder_count = 0
            for row in range(proxy.rowCount()):
                item = self.item_for_proxy_index(zone, proxy.index(row, 0))
                if item is None:
                    continue
                if item.data(DIRECTORY_ROLE):
                    folder_count += 1
                elif item.data(RECORD_ROLE) is not None:
                    photo_count += 1
            video_count = self.current_video_count if zone == "retained" else 0
            self.zone_counts[zone].setText(
                f"照片 {photo_count:,}，视频 {video_count:,}，"
                f"文件夹 {folder_count:,}"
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

    def navigate_to(self, root: Path) -> None:
        root = root.expanduser().resolve()
        if not root.is_dir():
            QMessageBox.warning(self, "目录无效", "所选文件夹不存在或无法访问。")
            return
        if self.current_root is not None and root != self.current_root:
            self.cancel_background_operations()
            self.prompt_pending_delete_on_leave()
        self.current_root = root
        self.current_video_count = 0
        self.folder.setText(str(root))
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
            f"当前文件夹的待删除区有 {len(records)} 张照片。"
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
        folder_text = self.folder.text().strip()
        if not folder_text or not Path(folder_text).is_dir():
            QMessageBox.warning(self, "目录无效", "请选择一个存在的文件夹。")
            return
        root = Path(folder_text).expanduser().resolve()
        self.current_root = root
        self.settings.setValue("last_folder", str(root))
        self.status.setText(
            "正在统计照片数量和大小…"
            if calculate_stats
            else "正在读取当前文件夹…"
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
        self.current_video_count = result.direct_video_count
        self.populate_gallery(result.directories, records, result.folder_stats)
        if calculate_stats:
            stats_text = " · ".join(folder_stats_lines(result.root_stats))
            message = (
                f"{stats_text} · {len(result.directories)} 个子文件夹"
                + " · 双击照片预览，←/→切换"
            )
        else:
            message = (
                f"已载入 {len(records):,} 张照片 · "
                f"{len(result.directories)} 个子文件夹"
                + " · 点击“统计数量与大小”更新文件夹统计"
            )
        if result.errors:
            message += f" · {len(result.errors)} 项无法读取"
        self.status.setText(message)
        self.update_zone_counts()
        QTimer.singleShot(0, self.schedule_all_visible_thumbnails)

    def show_cached_stats(self) -> None:
        if self.current_root is None:
            return
        count, size = self.catalog.folder_stats(self.current_root)
        self.status.setText(
            f"缓存统计（上次扫描）：{count:,} 张照片 · {format_bytes(size)}；"
            "点击“统计数量与大小”更新统计。"
        )

    def populate_gallery(
        self,
        directories: tuple[Path, ...] | list[Path],
        records: list[PhotoRecord],
        folder_stats: dict[Path, FolderStats] | None = None,
    ) -> None:
        self.clear_retained_preview()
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
        for record in records:
            item = QStandardItem()
            item.setText(photo_label(record))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            item.setEditable(False)
            item.setToolTip(f"{record.path.name}\n拍摄时间：{capture_time_text(record)}")
            item.setData(str(record.path), PATH_ROLE)
            item.setData(False, DIRECTORY_ROLE)
            item.setData(record, RECORD_ROLE)
            key = str(record.path).casefold()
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
            ):
                item.setData(cached.pixmap, THUMBNAIL_ROLE)
                if cached.resolution is not None:
                    item.setData(cached.resolution, RESOLUTION_ROLE)
                    self.update_photo_item_tooltip(item, record)
                self.thumbnail_ready.add(key)
            self.gallery_model.appendRow(item)
            self.gallery_items[key] = item

        self.update_zone_counts()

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

            def load(
                original=record.path,
                source=preview_source,
                known_date=record.captured_at,
            ):
                token.check()
                preview = create_preview(source, THUMBNAIL_EDGE)
                captured = known_date or read_capture_time(original)
                try:
                    resolution = image_dimensions(original)
                except (OSError, ValueError, RuntimeError):
                    resolution = None
                token.check()
                return original, source, preview, captured, resolution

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
        result: tuple[
            Path,
            Path,
            Path,
            object,
            tuple[int, int] | None,
        ],
        token: CancellationToken | None = None,
    ) -> None:
        if token is not None and token is not self.background_token:
            return
        source, preview_source, preview, captured, resolution = result
        key = str(source).casefold()
        self.thumbnail_pending.discard(key)
        self.thumbnail_ready.add(key)
        item = self.gallery_items.get(key)
        if item is None:
            return
        record: PhotoRecord = item.data(RECORD_ROLE)
        if captured and record.captured_at is None:
            self.catalog.set_capture_time(source, captured)
            record = replace(record, captured_at=captured)
            item.setData(record, RECORD_ROLE)
            self.update_photo_item_tooltip(item, record)
        if resolution is not None:
            item.setData(resolution, RESOLUTION_ROLE)
            self.update_photo_item_tooltip(item, record)
        pixmap = QPixmap(str(preview))
        item.setData(pixmap, THUMBNAIL_ROLE)
        self.thumbnail_cache[key] = ThumbnailCacheEntry(
            source=preview_source,
            size_bytes=record.size_bytes,
            modified_ns=record.modified_ns,
            pixmap=pixmap,
            resolution=resolution,
        )

    def update_photo_item_tooltip(
        self,
        item: QStandardItem,
        record: PhotoRecord,
    ) -> None:
        resolution = item.data(RESOLUTION_ROLE)
        resolution_text = (
            f"{resolution[0]} × {resolution[1]}"
            if isinstance(resolution, (tuple, list)) and len(resolution) == 2
            else "未知"
        )
        rating_text = f"{record.rating} 分" if record.rating else "未评分"
        item.setToolTip(
            f"{record.path.name}\n"
            f"拍摄时间：{capture_time_text(record)}\n"
            f"分辨率：{resolution_text}\n"
            f"评分：{rating_text}"
        )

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
        self, text: str = "选择一张照片以预览"
    ) -> None:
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
        if len(records) != 1:
            text = (
                f"已选择 {len(records)} 张照片"
                if records
                else "选择一张照片以预览"
            )
            self.clear_retained_preview(text)
            return
        record = records[0]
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
        if self.preview_mode == "hidden":
            self.set_preview_mode("bottom")
        active_preview = self.active_preview_pane()
        if active_preview is not None:
            active_preview.clear_preview("照片加载中…")
            active_preview.set_histogram_message("正在计算直方图…")

        def load() -> tuple[Path, HistogramData]:
            token.check()
            preview = create_preview(source, RETAINED_PREVIEW_EDGE)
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
        records = self.catalog.photos(root=root, collection_state="retained")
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
        item = self.gallery_items.get(str(record.path).casefold())
        if item is not None:
            item.setData(record, RECORD_ROLE)
            item.setText(photo_label(record))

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
        for path in paths:
            if self.is_busy(path):
                skipped += 1
                continue
            record = self.catalog.photo(path)
            if record is None:
                skipped += 1
                continue
            if record.collection_state != "pending_processing":
                self._cleanup_rendered(record.rendered_path)
                self.catalog.set_rendered_path(path, None)
                self.catalog.set_collection_state(path, "pending_processing")
            moved.append(path)
        if not moved:
            self.status.setText("没有可移入待处理区的照片。")
            return
        self.reload_gallery()
        self.select_paths_in_zone(moved, "pending_processing")
        message = f"已将 {len(moved)} 张照片加入待处理区；完成调整后获取编辑版。"
        if skipped:
            message += f" {skipped} 张正在处理或状态已变化，已跳过。"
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
        records = self.selected_records()
        if not records:
            self.status.setText("请先选择照片。")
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
        if queued:
            message += " 请启动 Lightroom Classic 并启用 LiteGallery 插件。"
        self.status.setText(message)

    def get_lightroom_render(self) -> None:
        records = self.selected_records()
        if not records:
            self.status.setText("请先选择照片。")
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
            self.status.setText(message)

    def open_in_photoshop(self) -> None:
        records = self.selected_records()
        if not records:
            self.status.setText("请先选择照片。")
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
        self.status.setText(message)

    def configure_settings(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("应用设置")
        photoshop = QLineEdit(str(self.settings.value("photoshop_path", "")))
        exiftool = QLineEdit(str(self.settings.value("exiftool_path", "")))
        ps_browse = QPushButton("浏览…")
        exif_browse = QPushButton("浏览…")
        save = QPushButton("保存")

        def browse_to(field: QLineEdit, caption: str) -> None:
            selected, _ = QFileDialog.getOpenFileName(dialog, caption)
            if selected:
                field.setText(selected)

        ps_browse.clicked.connect(lambda: browse_to(photoshop, "选择 Photoshop.exe"))
        exif_browse.clicked.connect(lambda: browse_to(exiftool, "选择 ExifTool"))
        form = QFormLayout(dialog)
        ps_row = QHBoxLayout()
        ps_row.addWidget(photoshop, 1)
        ps_row.addWidget(ps_browse)
        exif_row = QHBoxLayout()
        exif_row.addWidget(exiftool, 1)
        exif_row.addWidget(exif_browse)
        form.addRow("Photoshop.exe", ps_row)
        form.addRow("ExifTool（可选）", exif_row)

        limits = self.catalog.rating_export_limits()
        rating_spins: dict[int, QSpinBox] = {}
        form.addRow(QLabel("各评分档最大边长（像素，保持宽高比）"))
        for rating, default in ((1, 1280), (2, 1920), (3, 2560), (4, 3840)):
            spin = QSpinBox()
            spin.setRange(64, 50000)
            spin.setValue(limits.get(rating) or default)
            rating_spins[rating] = spin
            form.addRow(f"{rating} 分", spin)
        native_5 = QCheckBox("5 分保留原始尺寸")
        native_5.setChecked(limits.get(5) is None)
        size_5 = QSpinBox()
        size_5.setRange(64, 50000)
        size_5.setValue(limits.get(5) or 12000)
        size_5.setEnabled(not native_5.isChecked())
        native_5.toggled.connect(lambda checked: size_5.setEnabled(not checked))
        row_5 = QHBoxLayout()
        row_5.addWidget(native_5)
        row_5.addWidget(size_5)
        form.addRow("5 分", row_5)

        quality = QSpinBox()
        quality.setRange(1, 100)
        quality.setValue(int(self.settings.value("jpeg_quality", 85)))
        form.addRow("JPEG 质量", quality)

        opacity_slider = QSlider(Qt.Orientation.Horizontal)
        opacity_slider.setRange(20, 100)
        opacity_slider.setValue(
            max(
                20,
                min(
                    100,
                    int(self.settings.value("histogram_opacity", 75)),
                ),
            )
        )
        opacity_value = QLabel(f"{opacity_slider.value()}%")
        opacity_slider.valueChanged.connect(
            lambda value: opacity_value.setText(f"{value}%")
        )
        opacity_row = QHBoxLayout()
        opacity_row.addWidget(opacity_slider, 1)
        opacity_row.addWidget(opacity_value)
        form.addRow("直方图不透明度", opacity_row)

        form.addRow(
            QLabel("4 分曝光检查：灰度直方图 0/255 端点柱高达到相邻柱 2 倍时待处理。")
        )
        similarity_threshold = QSpinBox()
        similarity_threshold.setRange(50, 100)
        similarity_threshold.setSuffix("%")
        similarity_threshold.setValue(
            max(
                50,
                min(
                    100,
                    int(
                        self.settings.value(
                            "similarity_threshold",
                            DEFAULT_SIMILARITY_THRESHOLD,
                        )
                    ),
                ),
            )
        )
        form.addRow("相似照片相似度（越高越严格）", similarity_threshold)
        max_capture_gap = QSpinBox()
        max_capture_gap.setRange(0, 86400)
        max_capture_gap.setSuffix(" 秒")
        max_capture_gap.setValue(
            max(
                0,
                min(
                    86400,
                    int(
                        self.settings.value(
                            "max_capture_gap_seconds",
                            DEFAULT_MAX_CAPTURE_GAP_SECONDS,
                        )
                    ),
                ),
            )
        )
        form.addRow("组内最大拍摄时间间隔", max_capture_gap)
        form.addRow(QLabel("拍摄时间无法识别的照片不受此限制。"))
        form.addRow(save)

        def save_settings() -> None:
            self.settings.setValue("photoshop_path", photoshop.text().strip())
            self.settings.setValue("exiftool_path", exiftool.text().strip())
            self.settings.setValue("jpeg_quality", quality.value())
            self.settings.setValue(
                "histogram_opacity",
                opacity_slider.value(),
            )
            opacity = opacity_slider.value() / 100
            set_default_histogram_opacity(opacity)
            for preview in (self.retained_preview, self.side_preview):
                if preview is not None:
                    preview.set_histogram_opacity(opacity)
            self.settings.setValue(
                "similarity_threshold", similarity_threshold.value()
            )
            self.settings.setValue("max_capture_gap_seconds", max_capture_gap.value())
            for rating, spin in rating_spins.items():
                self.catalog.set_rating_export_limit(rating, spin.value())
            self.catalog.set_rating_export_limit(
                5, None if native_5.isChecked() else size_5.value()
            )
            dialog.accept()

        save.clicked.connect(save_settings)
        dialog.exec()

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


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("LiteGallery")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
