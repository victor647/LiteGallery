"""Application-wide settings, grouped into task tabs.

The dialog only edits persisted state; pushing values into the running UI
(ffmpeg configuration, preview opacity) is left to the caller through the
``on_saved`` callback.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .database import Catalog
from .gallery import DEFAULT_GALLERY_SORT, GALLERY_SORT_OPTIONS
from .models import RatingExportLimit
from .similarity import (
    DEFAULT_MAX_CAPTURE_GAP_SECONDS,
    DEFAULT_SIMILARITY_THRESHOLD,
)
from .video import CONTAINERS, QUALITY_TIERS, RESOLUTION_PRESETS, find_ffmpeg
from .video_dialog import DELETE_MODES, SETTINGS_PLAY_SOUND

DEFAULT_RATING_EDGES = {1: 1280, 2: 1920, 3: 2560, 4: 3840, 5: 3840}
DEFAULT_RATING_SIZE_MB = {1: 1.0, 2: 2.0, 3: 4.0, 4: 8.0, 5: 10.0}

MUTED_LABEL_STYLE = "color: #68717d;"


@dataclass(frozen=True)
class AppliedSettings:
    """Values the running UI has to pick up right after a save."""

    ffmpeg_path: str
    histogram_opacity: float
    histogram_visible: bool
    default_gallery_sort: str


class AppSettingsDialog(QDialog):
    """Edit the settings shared by every folder and by the video editor."""

    def __init__(
        self,
        catalog: Catalog,
        settings,
        parent: QWidget | None = None,
        on_saved: Callable[[AppliedSettings], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.catalog = catalog
        self.settings = settings
        self._on_saved = on_saved
        self.setWindowTitle("应用设置")
        self._build_ui()

    # -- construction -----------------------------------------------------
    def _build_ui(self) -> None:
        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_general_tab(), "常规")
        self.tabs.addTab(self._build_preview_tab(), "照片预览")
        self.tabs.addTab(self._build_photo_export_tab(), "照片导出")
        self.tabs.addTab(self._build_video_tab(), "视频剪辑")

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(buttons)
        self.resize(640, 560)

    def _build_general_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)

        self.photoshop_edit = QLineEdit(
            str(self.settings.value("photoshop_path", ""))
        )
        photoshop_browse = QPushButton("浏览…")
        photoshop_browse.clicked.connect(
            lambda: self._browse_file(
                self.photoshop_edit, "选择 Photoshop.exe"
            )
        )
        form.addRow(
            "Photoshop.exe", self._row(self.photoshop_edit, photoshop_browse)
        )

        self.exiftool_edit = QLineEdit(
            str(self.settings.value("exiftool_path", ""))
        )
        exiftool_browse = QPushButton("浏览…")
        exiftool_browse.clicked.connect(
            lambda: self._browse_file(self.exiftool_edit, "选择 ExifTool")
        )
        form.addRow(
            "ExifTool（可选）", self._row(self.exiftool_edit, exiftool_browse)
        )

        self.default_sort_combo = QComboBox()
        for mode, label in GALLERY_SORT_OPTIONS:
            self.default_sort_combo.addItem(label, mode)
        saved_sort = str(
            self.settings.value("default_gallery_sort", DEFAULT_GALLERY_SORT)
        ).strip()
        self.default_sort_combo.setCurrentIndex(
            max(0, self.default_sort_combo.findData(saved_sort))
        )
        form.addRow("默认工作区排序方式", self.default_sort_combo)
        sort_hint = QLabel("启动和打开文件夹时使用；工作区上的“排序”菜单可临时切换。")
        sort_hint.setWordWrap(True)
        sort_hint.setStyleSheet(MUTED_LABEL_STYLE)
        form.addRow(sort_hint)

        self.similarity_spin = QSpinBox()
        self.similarity_spin.setRange(50, 100)
        self.similarity_spin.setSuffix("%")
        self.similarity_spin.setValue(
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
        form.addRow("相似照片相似度（越高越严格）", self.similarity_spin)

        self.capture_gap_spin = QSpinBox()
        self.capture_gap_spin.setRange(0, 86400)
        self.capture_gap_spin.setSuffix(" 秒")
        self.capture_gap_spin.setValue(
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
        form.addRow("组内最大拍摄时间间隔", self.capture_gap_spin)
        form.addRow(QLabel("拍摄时间无法识别的照片不受此限制。"))
        return tab

    def _build_preview_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)

        self.histogram_check = QCheckBox("显示直方图")
        self.histogram_check.setChecked(
            self._setting_bool("histogram_visible", True)
        )
        self.histogram_check.setToolTip("在预览区叠加灰度直方图")
        form.addRow(self.histogram_check)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setRange(20, 100)
        self.opacity_slider.setValue(
            max(
                20,
                min(
                    100,
                    int(self.settings.value("histogram_opacity", 75)),
                ),
            )
        )
        self.opacity_value = QLabel(f"{self.opacity_slider.value()}%")
        self.opacity_slider.valueChanged.connect(
            lambda value: self.opacity_value.setText(f"{value}%")
        )
        form.addRow(
            "直方图不透明度", self._row(self.opacity_slider, self.opacity_value)
        )

        exposure_hint = QLabel(
            "4 分曝光检查：灰度直方图 0/255 端点柱高达到相邻柱 2 倍时待处理。"
        )
        exposure_hint.setWordWrap(True)
        form.addRow(exposure_hint)
        return tab

    def _build_photo_export_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)
        form.addRow(QLabel("各评分档导出限制（保持宽高比）"))

        limits = self.catalog.rating_export_limits()
        self.rating_controls: dict[
            int,
            tuple[QCheckBox, QSpinBox, QCheckBox, QDoubleSpinBox],
        ] = {}
        for rating in range(1, 6):
            limit = limits.get(rating, RatingExportLimit())

            edge_check = QCheckBox("长边")
            edge_check.setToolTip("按最长边等比缩放 JPEG")
            edge_spin = QSpinBox()
            edge_spin.setRange(64, 50000)
            edge_spin.setSuffix(" px")
            edge_spin.setValue(
                limit.max_edge or DEFAULT_RATING_EDGES[rating]
            )
            edge_spin.setEnabled(limit.max_edge is not None)
            edge_check.setChecked(limit.max_edge is not None)
            edge_check.toggled.connect(edge_spin.setEnabled)

            size_check = QCheckBox("大小")
            size_check.setToolTip("超过上限时降低 JPEG 画质")
            size_spin = QDoubleSpinBox()
            size_spin.setRange(0.1, 1024.0)
            size_spin.setDecimals(1)
            size_spin.setSingleStep(0.5)
            size_spin.setSuffix(" MB")
            size_spin.setValue(
                limit.max_bytes / (1024 * 1024)
                if limit.max_bytes is not None
                else DEFAULT_RATING_SIZE_MB[rating]
            )
            size_spin.setEnabled(limit.max_bytes is not None)
            size_check.setChecked(limit.max_bytes is not None)
            size_check.toggled.connect(size_spin.setEnabled)

            rating_row = QHBoxLayout()
            rating_row.addWidget(edge_check)
            rating_row.addWidget(edge_spin, 1)
            rating_row.addSpacing(12)
            rating_row.addWidget(size_check)
            rating_row.addWidget(size_spin, 1)
            form.addRow(f"{rating} 分", rating_row)
            self.rating_controls[rating] = (
                edge_check,
                edge_spin,
                size_check,
                size_spin,
            )

        rating_hint = QLabel(
            "1–4 分至少启用一项；5 分两项都不启用表示保留原始尺寸和 RAW。"
        )
        rating_hint.setWordWrap(True)
        form.addRow(rating_hint)

        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(1, 100)
        self.quality_spin.setValue(int(self.settings.value("jpeg_quality", 85)))
        form.addRow("JPEG 质量", self.quality_spin)
        return tab

    def _build_video_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)

        self.ffmpeg_edit = QLineEdit(str(self.settings.value("ffmpeg_path", "")))
        ffmpeg_browse = QPushButton("浏览…")
        ffmpeg_browse.clicked.connect(
            lambda: self._browse_file(self.ffmpeg_edit, "选择 ffmpeg.exe")
        )
        form.addRow(
            "ffmpeg.exe（视频处理）", self._row(self.ffmpeg_edit, ffmpeg_browse)
        )
        detected = find_ffmpeg()
        self.detected_label = QLabel(
            f"自动检测：{detected}" if detected else "自动检测：未找到 ffmpeg"
        )
        self.detected_label.setStyleSheet(MUTED_LABEL_STYLE)
        self.detected_label.setWordWrap(True)
        form.addRow(self.detected_label)

        self.video_resolution_combo = QComboBox()
        for key, label, _short_edge in RESOLUTION_PRESETS:
            self.video_resolution_combo.addItem(label, key)
        saved_resolution = str(
            self.settings.value("video_export_resolution", "original")
        )
        self.video_resolution_combo.setCurrentIndex(
            max(0, self.video_resolution_combo.findData(saved_resolution))
        )
        form.addRow("视频片段默认分辨率", self.video_resolution_combo)

        self.video_quality_combo = QComboBox()
        for key, label, ratio in QUALITY_TIERS:
            self.video_quality_combo.addItem(
                f"{label}（原码率的 {int(ratio * 100)}%）", key
            )
        saved_quality = str(
            self.settings.value("video_export_quality", "original")
        )
        self.video_quality_combo.setCurrentIndex(
            max(0, self.video_quality_combo.findData(saved_quality))
        )
        form.addRow("视频片段默认质量", self.video_quality_combo)

        self.video_container_combo = QComboBox()
        for container in CONTAINERS:
            self.video_container_combo.addItem(container.upper(), container)
        saved_container = str(
            self.settings.value("video_export_container", "mp4")
        )
        self.video_container_combo.setCurrentIndex(
            max(0, self.video_container_combo.findData(saved_container))
        )
        form.addRow("视频片段格式", self.video_container_combo)

        self.video_delete_mode_combo = QComboBox()
        for key, label in DELETE_MODES:
            self.video_delete_mode_combo.addItem(label, key)
        saved_delete_mode = str(
            self.settings.value("video_export_delete_mode", "trash")
        )
        self.video_delete_mode_combo.setCurrentIndex(
            max(0, self.video_delete_mode_combo.findData(saved_delete_mode))
        )
        form.addRow("导出后删除原视频", self.video_delete_mode_combo)

        self.play_sound_check = QCheckBox("导出完成时播放提示音")
        self.play_sound_check.setToolTip(
            "片段导出或整片压缩成功后播放一段提示音"
        )
        self.play_sound_check.setChecked(
            self._setting_bool(SETTINGS_PLAY_SOUND, True)
        )
        form.addRow(self.play_sound_check)

        hint = QLabel("视频剪辑界面中做出的选择会成为新的默认值。")
        hint.setWordWrap(True)
        hint.setStyleSheet(MUTED_LABEL_STYLE)
        form.addRow(hint)
        return tab

    @staticmethod
    def _row(field: QWidget, button: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(field, 1)
        row.addWidget(button)
        return row

    def _browse_file(self, field: QLineEdit, caption: str) -> None:
        selected, _ = QFileDialog.getOpenFileName(self, caption)
        if selected:
            field.setText(selected)

    def _setting_bool(self, key: str, default: bool) -> bool:
        try:
            value = self.settings.value(key, default)
        except Exception:  # noqa: BLE001 - settings backends can fail
            return default
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    # -- saving -----------------------------------------------------------
    def _save(self) -> None:
        rating_limits: dict[int, tuple[int | None, int | None]] = {}
        for rating, (
            edge_check,
            edge_spin,
            size_check,
            size_spin,
        ) in self.rating_controls.items():
            max_edge = edge_spin.value() if edge_check.isChecked() else None
            max_bytes = (
                int(size_spin.value() * 1024 * 1024)
                if size_check.isChecked()
                else None
            )
            if rating < 5 and max_edge is None and max_bytes is None:
                QMessageBox.warning(
                    self,
                    "导出限制",
                    f"{rating} 分档至少需要启用长边或文件大小限制。",
                )
                return
            rating_limits[rating] = (max_edge, max_bytes)

        ffmpeg_path = self.ffmpeg_edit.text().strip()
        settings = self.settings
        settings.setValue("photoshop_path", self.photoshop_edit.text().strip())
        settings.setValue("exiftool_path", self.exiftool_edit.text().strip())
        settings.setValue("ffmpeg_path", ffmpeg_path)
        settings.setValue(
            "video_export_resolution", self.video_resolution_combo.currentData()
        )
        settings.setValue(
            "video_export_quality", self.video_quality_combo.currentData()
        )
        settings.setValue(
            "video_export_container", self.video_container_combo.currentData()
        )
        settings.setValue(
            "video_export_delete_mode",
            self.video_delete_mode_combo.currentData(),
        )
        settings.setValue(
            SETTINGS_PLAY_SOUND, self.play_sound_check.isChecked()
        )
        settings.setValue("jpeg_quality", self.quality_spin.value())
        settings.setValue(
            "default_gallery_sort", self.default_sort_combo.currentData()
        )
        settings.setValue(
            "histogram_visible", self.histogram_check.isChecked()
        )
        settings.setValue("histogram_opacity", self.opacity_slider.value())
        settings.setValue("similarity_threshold", self.similarity_spin.value())
        settings.setValue(
            "max_capture_gap_seconds", self.capture_gap_spin.value()
        )
        settings.sync()
        for rating, (max_edge, max_bytes) in rating_limits.items():
            self.catalog.set_rating_export_limit(rating, max_edge, max_bytes)

        if self._on_saved is not None:
            self._on_saved(
                AppliedSettings(
                    ffmpeg_path=ffmpeg_path,
                    histogram_opacity=self.opacity_slider.value() / 100,
                    histogram_visible=self.histogram_check.isChecked(),
                    default_gallery_sort=self.default_sort_combo.currentData(),
                )
            )
        self.accept()
