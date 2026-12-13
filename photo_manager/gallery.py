from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import (
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QPolygon,
    QShortcut,
    QStandardItem,
)
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QListView,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
)

from .histogram import HistogramData, compute_histogram
from .models import PHOTO_KIND, VIDEO_KIND, FolderStats, PhotoRecord
from .previews import create_preview, preview_cache_path
from .video_player import VideoPlayerWidget, format_duration
from .workers import Worker
from .zoomable import ZoomableImageWidget

PATH_ROLE = int(Qt.ItemDataRole.UserRole) + 1
DIRECTORY_ROLE = PATH_ROLE + 1
RECORD_ROLE = PATH_ROLE + 2
THUMBNAIL_ROLE = PATH_ROLE + 3
DIRECTORY_STATS_ROLE = PATH_ROLE + 4
RESOLUTION_ROLE = PATH_ROLE + 5
CARD_SIZE = QSize(170, 85)
MAX_CARD_SIZE = QSize(340, 216)
GALLERY_SORT_OPTIONS = (
    ("name", "名称"),
    ("size", "大小"),
    ("format", "格式"),
    ("captured_at_asc", "拍摄日期从早到晚"),
    ("captured_at", "拍摄日期从晚到早"),
)

DEFAULT_GALLERY_SORT = "captured_at_asc"

# Sort modes that need each record's capture date; unknown dates sort last.
CAPTURE_SORT_MODES = frozenset({"captured_at_asc", "captured_at"})


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _duration_text(value_ms: int | None, pad_minutes: bool = True) -> str:
    if value_ms is None:
        return ""
    return format_duration(value_ms, pad_minutes=pad_minutes)


def _video_resolution_text(
    record: PhotoRecord,
    resolution: object = None,
) -> str:
    if record.width and record.height:
        return f"{record.width}×{record.height}"
    if isinstance(resolution, (tuple, list)) and len(resolution) == 2:
        return f"{resolution[0]}×{resolution[1]}"
    return "分辨率未知"


def folder_stats_lines(stats: FolderStats) -> tuple[str, ...]:
    lines: list[str] = []
    if stats.photo_count:
        lines.append(f"照片 {stats.photo_count:,}")
    if stats.video_count:
        lines.append(f"视频 {stats.video_count:,}")
    if not lines:
        lines.append("空文件夹")
    lines.append(_format_bytes(stats.total_bytes))
    return tuple(lines)


class PhotoCardDelegate(QStyledItemDelegate):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.card_size = CARD_SIZE
        self.title_point_size = 8
        self.body_point_size = 6

    def set_card_size(self, size: QSize) -> None:
        self.card_size = QSize(size)
        self.title_point_size = max(8, min(13, size.height() // 14))
        self.body_point_size = max(6, self.title_point_size - 2)

    def sizeHint(self, option, index) -> QSize:
        return self.card_size

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = option.rect.adjusted(2, 2, -2, -2)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.setBrush(QColor("#dcecff") if selected else QColor("#f4f5f7"))
        painter.setPen(QPen(QColor("#3f7fc4") if selected else QColor("#d4d7dc"), 1))
        painter.drawRoundedRect(rect, 7, 7)

        is_directory = bool(index.data(DIRECTORY_ROLE))
        record: PhotoRecord | None = None if is_directory else index.data(RECORD_ROLE)
        is_video = record is not None and record.is_video
        thumbnail_side = max(1, rect.height() - (20 if is_video else 10))
        thumbnail_rect = QRect(
            rect.x() + 5,
            rect.y() + (rect.height() - thumbnail_side) // 2,
            thumbnail_side,
            thumbnail_side,
        )
        pixmap = index.data(THUMBNAIL_ROLE)
        if not isinstance(pixmap, QPixmap):
            icon = index.data(Qt.ItemDataRole.DecorationRole)
            pixmap = (
                icon.pixmap(thumbnail_rect.size())
                if isinstance(icon, QIcon)
                else QPixmap()
            )
        painter.save()
        painter.setClipRect(thumbnail_rect)
        if not pixmap.isNull():
            scaled = pixmap.scaled(
                thumbnail_rect.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            target_rect = QRect(
                thumbnail_rect.x() + (thumbnail_rect.width() - scaled.width()) // 2,
                thumbnail_rect.y() + (thumbnail_rect.height() - scaled.height()) // 2,
                scaled.width(),
                scaled.height(),
            )
            painter.fillRect(thumbnail_rect, QColor("#d6d9de"))
            painter.drawPixmap(target_rect, scaled)
        else:
            painter.fillRect(thumbnail_rect, QColor("#d6d9de"))
            painter.setPen(QColor("#707781"))
            painter.drawText(
                thumbnail_rect,
                Qt.AlignmentFlag.AlignCenter,
                "文件夹" if is_directory else "载入缩略图…",
            )
        painter.restore()

        rating_value = 0
        if is_directory:
            path_text = index.data(PATH_ROLE)
            folder_name = str(path_text).replace("/", "\\").rsplit("\\", 1)[-1]
            stats = index.data(DIRECTORY_STATS_ROLE)
            if isinstance(stats, FolderStats):
                rows = (folder_name, *folder_stats_lines(stats))
            else:
                rows = (folder_name, "未扫描")
        else:
            captured = (
                record.captured_at.strftime("%Y-%m-%d %H:%M")
                if record and record.captured_at
                else "拍摄时间未知"
            )
            resolution = index.data(RESOLUTION_ROLE)
            if is_video and record is not None:
                resolution_text = _video_resolution_text(record, resolution)
            elif (
                isinstance(resolution, (tuple, list))
                and len(resolution) == 2
            ):
                resolution_text = f"{resolution[0]} × {resolution[1]}"
            else:
                resolution_text = "分辨率未知"
            if record and record.exposure_issue:
                resolution_text += f" · {record.exposure_issue}"
            details = (resolution_text,)
            if is_video and record is not None:
                details += (_duration_text(record.duration_ms) or "时长未知",)
            rows = (
                captured,
                *details,
                _format_bytes(record.size_bytes) if record else "",
            )
            rating_value = (
                int(record.rating)
                if record and 1 <= record.rating <= 5
                else 0
            )

        right_left = thumbnail_rect.right() + (7 if is_video else 10)
        badge_size = max(16, min(26, rect.height() // 4))
        text_rect = QRect(
            right_left,
            rect.y() + 10,
            rect.right() - right_left - (5 if is_video else 8),
            rect.height() - 20,
        )
        title_font = QFont(painter.font())
        title_font.setPointSize(self.title_point_size)
        body_font = QFont(title_font)
        body_font.setPointSize(self.body_point_size)
        if is_video and record is not None:
            self._paint_video_badge(
                painter,
                thumbnail_rect,
                record,
                body_font,
            )
            title_font.setPointSize(self.title_point_size + 1)
            max_line_height = max(1, (rect.height() - 6) // len(rows))
            metrics = QFontMetrics(title_font, painter.device())
            while metrics.height() > max_line_height and title_font.pointSize() > 1:
                title_font.setPointSize(title_font.pointSize() - 1)
                metrics = QFontMetrics(title_font, painter.device())
            body_font.setPointSize(max(1, title_font.pointSize() - 1))
            line_height = min(max_line_height, metrics.height() + 1)
            text_rect.moveTop(rect.y() + (rect.height() - line_height * len(rows)) // 2)
        else:
            line_height = max(12, text_rect.height() // max(1, len(rows)))
        for row, text in enumerate(rows):
            painter.setFont(title_font if row == 0 else body_font)
            line_rect = QRect(
                text_rect.x(),
                text_rect.y() + row * line_height,
                text_rect.width(),
                line_height,
            )
            is_metadata = row == 1 or (is_video and row == 2)
            painter.setPen(QColor("#3f5f88") if is_metadata else QColor("#252a31"))
            painter.drawText(
                line_rect,
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                painter.fontMetrics().elidedText(
                    text, Qt.TextElideMode.ElideRight, line_rect.width()
                ),
            )
        if rating_value:
            badge_rect = QRect(
                rect.right() - badge_size - 5,
                rect.bottom() - badge_size - 5,
                badge_size,
                badge_size,
            )
            badge_font = QFont(body_font)
            badge_font.setPointSize(max(7, self.body_point_size + 1))
            badge_font.setBold(True)
            painter.setFont(badge_font)
            painter.setPen(QColor("#111111"))
            painter.drawText(
                badge_rect,
                Qt.AlignmentFlag.AlignCenter,
                str(rating_value),
            )
        painter.restore()

    def _paint_video_badge(
        self,
        painter: QPainter,
        thumbnail_rect: QRect,
        record: PhotoRecord,
        body_font: QFont,
    ) -> None:
        badge_font = QFont(body_font)
        badge_font.setPointSize(max(7, self.body_point_size + 1))
        badge_font.setBold(True)
        metrics = QFontMetrics(badge_font)
        text = _duration_text(record.duration_ms, pad_minutes=False)
        triangle_width = 6
        padding = 5
        gap = 4
        height = max(14, metrics.height() + 4)
        width = padding * 2 + triangle_width
        if text:
            width += gap + metrics.horizontalAdvance(text)
        width = min(width, max(1, thumbnail_rect.width() - 8))
        pill = QRect(
            thumbnail_rect.right() - width - 4,
            thumbnail_rect.bottom() - height - 4,
            width,
            height,
        )
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 150))
        painter.drawRoundedRect(pill, height / 2, height / 2)
        center_y = pill.center().y()
        left = pill.x() + padding
        triangle = QPolygon(
            [
                QPoint(left, center_y - 4),
                QPoint(left, center_y + 4),
                QPoint(left + triangle_width, center_y),
            ]
        )
        painter.setBrush(QColor("#ffffff"))
        painter.drawPolygon(triangle)
        if text:
            painter.setFont(badge_font)
            painter.setPen(QColor("#ffffff"))
            text_rect = QRect(
                left + triangle_width + gap,
                pill.y(),
                pill.width() - padding * 2 - triangle_width - gap,
                pill.height(),
            )
            painter.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                text,
            )
        painter.restore()


class PhotoPreviewPane(ZoomableImageWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(QSize(240, 180))
        self.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Ignored,
        )
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._video_player = VideoPlayerWidget(self)
        self._video_player.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._video_player.hide()
        self._video_active = False
        self.clear_preview()

    @property
    def video_player(self) -> VideoPlayerWidget:
        return self._video_player

    def clear_preview(self, text: str = "选择照片或视频以预览") -> None:
        self._stop_video()
        self.set_message(text)

    def set_preview_pixmap(self, pixmap: QPixmap) -> None:
        self._stop_video()
        self.set_image(None, pixmap, reset_view=True)

    def show_video(self, record: PhotoRecord) -> None:
        if record is None or not record.is_video:
            self.clear_preview()
            return
        self.clear_histogram()
        self._video_active = True
        self._video_player.setGeometry(self.rect())
        self._video_player.show()
        self._video_player.raise_()
        source = record.rendered_path
        if source is None or not source.is_file():
            source = record.path
        self._video_player.set_status_text("正在载入视频…")
        self._video_player.set_source(source)

    def clear_video(self) -> None:
        was_active = self._video_active
        self._stop_video()
        if was_active:
            self.set_message("选择照片或视频以预览")

    def _stop_video(self) -> None:
        self._video_player.clear()
        self._video_player.hide()
        self._video_active = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._video_player.setGeometry(self.rect())


class ZoneFilterProxyModel(QSortFilterProxyModel):
    def __init__(self, collection_state: str, parent=None) -> None:
        super().__init__(parent)
        self.collection_state = collection_state
        self.media_kind_filter: str | None = None
        self.sort_mode: str | None = None

    def set_sort_mode(self, mode: str) -> None:
        if mode == self.sort_mode:
            return
        self.sort_mode = mode
        if self.sortColumn() == 0:
            self.invalidate()
        else:
            self.sort(0)

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        return self._sort_key(left) < self._sort_key(right)

    def _sort_key(self, index: QModelIndex) -> tuple:
        record: PhotoRecord | None = index.data(RECORD_ROLE)
        if index.data(DIRECTORY_ROLE) or record is None:
            name = Path(index.data(PATH_ROLE) or index.data() or "").name
            return (0, name.casefold())

        name = record.path.name.casefold()
        if self.sort_mode == "size":
            return (1, record.size_bytes, name)
        if self.sort_mode == "format":
            return (1, record.extension.casefold(), name)
        if self.sort_mode == "captured_at_asc":
            captured = record.captured_at
            if captured is None:
                return (1, 1, name)
            return (
                1,
                0,
                captured.toordinal(),
                captured.hour,
                captured.minute,
                captured.second,
                captured.microsecond,
                name,
            )
        if self.sort_mode == "captured_at":
            captured = record.captured_at
            # Match the gallery's displayed wall-clock time; unknown dates go last.
            if captured is None:
                return (1, 1, name)
            return (
                1,
                0,
                -captured.toordinal(),
                -captured.hour,
                -captured.minute,
                -captured.second,
                -captured.microsecond,
                name,
            )
        return (1, name)

    def set_media_kind_filter(self, kind: str | None) -> None:
        """Show only photos or only videos; None shows every media file."""
        if kind not in {None, PHOTO_KIND, VIDEO_KIND}:
            kind = None
        if kind == self.media_kind_filter:
            return
        self.media_kind_filter = kind
        self.invalidateRowsFilter()

    def _item_in_zone(self, item: QStandardItem) -> bool:
        if item.data(DIRECTORY_ROLE):
            return self.collection_state == "retained"
        record = item.data(RECORD_ROLE)
        return (
            record is not None
            and record.collection_state == self.collection_state
        )

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        source_index = self.sourceModel().index(source_row, 0, source_parent)
        item = self.sourceModel().itemFromIndex(source_index)
        if item is None:
            return False
        if not self._item_in_zone(item):
            return False
        if self.media_kind_filter is not None:
            if item.data(DIRECTORY_ROLE):
                return False
            record = item.data(RECORD_ROLE)
            if (
                record is None
                or record.media_kind != self.media_kind_filter
            ):
                return False
        return super().filterAcceptsRow(source_row, source_parent)

    def item_counts(self) -> tuple[int, int, int]:
        """Count photos, videos and folders in this zone.

        The media-kind filter is ignored so the zone header keeps showing totals,
        while the search text filter is still honored.
        """
        source_model = self.sourceModel()
        if source_model is None:
            return (0, 0, 0)
        photos = videos = folders = 0
        parent = QModelIndex()
        for row in range(source_model.rowCount()):
            item = source_model.itemFromIndex(source_model.index(row, 0, parent))
            if item is None or not self._item_in_zone(item):
                continue
            if not QSortFilterProxyModel.filterAcceptsRow(self, row, parent):
                continue
            if item.data(DIRECTORY_ROLE):
                folders += 1
                continue
            record = item.data(RECORD_ROLE)
            if record is None:
                continue
            if record.is_video:
                videos += 1
            else:
                photos += 1
        return (photos, videos, folders)


class GalleryView(QListView):
    viewportChanged = Signal()
    focusEntered = Signal()
    blankClicked = Signal()
    ratingRequested = Signal(int)
    processingRequested = Signal()
    deleteRequested = Signal()
    restoreRequested = Signal()

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        self.focusEntered.emit()

    def keyPressEvent(self, event) -> None:
        key = int(event.key())
        if key == int(Qt.Key.Key_0):
            self.ratingRequested.emit(0)
            event.accept()
            return
        if int(Qt.Key.Key_1) <= key <= int(Qt.Key.Key_5):
            self.ratingRequested.emit(key - int(Qt.Key.Key_0))
            event.accept()
            return
        if event.key() == Qt.Key.Key_E:
            self.processingRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Delete:
            self.deleteRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Backspace:
            self.restoreRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        index = self.indexAt(event.position().toPoint())
        super().mousePressEvent(event)
        if not index.isValid():
            self.clearSelection()
            selection_model = self.selectionModel()
            if selection_model is not None:
                selection_model.clearCurrentIndex()
            self.blankClicked.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.viewportChanged.emit()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self.viewportChanged.emit()


class PhotoViewerDialog(QDialog):
    PREVIEW_EDGE = 2200
    QUICK_PREVIEW_EDGE = 320
    ratingRequested = Signal(int)
    processingRequested = Signal()
    deleteRequested = Signal()
    restoreRequested = Signal()

    def __init__(
        self,
        records: list[PhotoRecord],
        start_index: int,
        thread_pool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.records = records
        self.index = start_index
        self.thread_pool = thread_pool
        self._pending: set[str] = set()
        self._preview_workers: set[Worker] = set()
        self._histogram_request_id = 0

        self.setWindowTitle("LiteGallery 照片查看器")
        self.resize(1280, 850)
        self.setMinimumSize(640, 480)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.image = ZoomableImageWidget()
        self.image.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.video = VideoPlayerWidget()
        self.video.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.video.hide()
        self.title = QLabel()
        self.zoom_hint = QLabel("滚轮缩放 · 拖动平移 · 双击复位")
        self.zoom_hint.setStyleSheet("color: #68717d;")
        self.position = QLabel()
        self.position.setAlignment(Qt.AlignmentFlag.AlignRight)

        previous = QPushButton("←")
        next_button = QPushButton("→")
        close_button = QPushButton("关闭")
        for button in (previous, next_button, close_button):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        previous.setToolTip("上一张（←）")
        next_button.setToolTip("下一张（→）")
        previous.clicked.connect(self.show_previous)
        next_button.clicked.connect(self.show_next)
        close_button.clicked.connect(self.accept)

        controls = QHBoxLayout()
        controls.addWidget(previous)
        controls.addWidget(next_button)
        controls.addWidget(self.title, 1)
        controls.addWidget(self.zoom_hint)
        controls.addWidget(self.position)
        controls.addWidget(close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.image, 1)
        layout.addWidget(self.video, 1)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self, activated=self.show_previous)
        QShortcut(QKeySequence(Qt.Key.Key_Right), self, activated=self.show_next)
        self.setFocus()
        self.show_current()

    def keyPressEvent(self, event) -> None:
        key = int(event.key())
        if key == int(Qt.Key.Key_0):
            self.ratingRequested.emit(0)
            event.accept()
            return
        if int(Qt.Key.Key_1) <= key <= int(Qt.Key.Key_5):
            self.ratingRequested.emit(key - int(Qt.Key.Key_0))
            event.accept()
            return
        if event.key() == Qt.Key.Key_E:
            self.processingRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Delete:
            self.deleteRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Backspace:
            self.restoreRequested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            if self.current_record().is_video:
                self.video.toggle_play()
                event.accept()
                return
            super().keyPressEvent(event)
            return
        if event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            if not self.current_record().is_video:
                self.image.zoom_by(1.25)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Minus:
            if not self.current_record().is_video:
                self.image.zoom_by(0.8)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Home:
            if self.current_record().is_video:
                self.video.seek_ms(0)
            else:
                self.image.reset_view()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Left:
            self.show_previous()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Right:
            self.show_next()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.accept()
            event.accept()
            return
        super().keyPressEvent(event)

    def done(self, result: int) -> None:
        self.video.clear()
        super().done(result)

    def closeEvent(self, event) -> None:
        self.video.clear()
        super().closeEvent(event)

    def current_record(self) -> PhotoRecord:
        return self.records[self.index]

    def set_current_record(self, record: PhotoRecord) -> None:
        self.records[self.index] = record
        self._update_title()

    def show_previous(self) -> None:
        if self.records:
            self.index = (self.index - 1) % len(self.records)
            self.show_current()

    def show_next(self) -> None:
        if self.records:
            self.index = (self.index + 1) % len(self.records)
            self.show_current()

    def show_current(self) -> None:
        record = self.records[self.index]
        self._update_title()
        self.position.setText(f"{self.index + 1} / {len(self.records)}")
        self._histogram_request_id += 1
        if record.is_video:
            self._show_video(record)
            return
        self._show_photo(record)

    def _show_video(self, record: PhotoRecord) -> None:
        self.video.clear()
        self.image.clear_histogram()
        self.image.hide()
        self.zoom_hint.setText("空格：播放/暂停")
        self.video.show()
        # Opening a video (double-click) should start playing right away.
        self.video.set_source(
            record.rendered_path or record.path,
            autoplay=True,
        )

    @staticmethod
    def _edit_key(edit) -> str:
        return edit.fingerprint() if edit is not None else ""

    @classmethod
    def _preview_key(cls, source: Path, edit) -> str:
        return f"{source}::{cls._edit_key(edit)}"

    def _show_photo(self, record: PhotoRecord) -> None:
        source = record.rendered_path or record.path
        edit = record.edit
        self.video.clear()
        self.video.hide()
        self.image.show()
        self.zoom_hint.setText("滚轮缩放 · 拖动平移 · 双击复位")
        self.image.set_histogram_message("正在计算直方图…")
        self.image.set_message(
            "正在载入预览…",
            source=source,
            reset_view=True,
        )

        try:
            quick_preview = preview_cache_path(
                source,
                self.QUICK_PREVIEW_EDGE,
                edit,
            )
            if quick_preview.is_file():
                self.set_preview(quick_preview, reset_view=False)
            cached = preview_cache_path(source, self.PREVIEW_EDGE, edit)
            if cached.is_file():
                self.set_preview(cached, reset_view=False)
                self.request_histogram(cached)
                self.preload_neighbours()
                return
        except OSError:
            self.image.set_message(
                "正在载入预览…",
                source=source,
                reset_view=False,
            )
        self.queue_preview(source, edit)
        self.preload_neighbours()

    def _update_title(self) -> None:
        record = self.records[self.index]
        captured = (
            record.captured_at.strftime("%Y-%m-%d %H:%M")
            if record.captured_at
            else "拍摄时间未知"
        )
        rating = f"{record.rating}★" if record.rating else "未评分"
        parts = [record.path.name, captured, rating]
        if record.is_video:
            duration = _duration_text(record.duration_ms)
            parts.append(f"时长 {duration}" if duration else "时长未知")
        issue = f"　待处理：{record.exposure_issue}" if record.exposure_issue else ""
        self.title.setText("　".join(parts) + issue)

    def queue_preview(self, source: Path, edit=None) -> None:
        key = self._preview_key(source, edit)
        if key in self._pending:
            return
        self._pending.add(key)

        def load() -> tuple[str, Path, Path | None, str | None]:
            try:
                return (
                    key,
                    source,
                    create_preview(source, self.PREVIEW_EDGE, edit),
                    None,
                )
            except Exception as error:  # noqa: BLE001 - surface load failure
                return key, source, None, str(error)

        worker = Worker(load)
        self._preview_workers.add(worker)
        worker.signals.finished.connect(
            lambda result, active_worker=worker: self.preview_loaded(
                result,
                active_worker,
            )
        )
        worker.signals.failed.connect(
            lambda _message, active_worker=worker: (
                self._preview_workers.discard(active_worker)
            )
        )
        self.thread_pool.start(worker)

    def request_histogram(self, preview_path: Path) -> None:
        self._histogram_request_id += 1
        request_id = self._histogram_request_id
        self.image.set_histogram_message("正在计算直方图…")

        def load() -> tuple[int, HistogramData]:
            return request_id, compute_histogram(preview_path)

        worker = Worker(load)
        self._preview_workers.add(worker)
        worker.signals.finished.connect(
            lambda result, active_worker=worker: self.histogram_loaded(
                result,
                active_worker,
            )
        )
        worker.signals.failed.connect(
            lambda _message, request_id=request_id, active_worker=worker: (
                self.histogram_failed(request_id, active_worker)
            )
        )
        self.thread_pool.start(worker)

    def histogram_loaded(
        self,
        result: tuple[int, HistogramData],
        worker: Worker,
    ) -> None:
        self._preview_workers.discard(worker)
        request_id, data = result
        if request_id != self._histogram_request_id:
            return
        self.image.set_histogram_data(data)

    def histogram_failed(self, request_id: int, worker: Worker) -> None:
        self._preview_workers.discard(worker)
        if request_id == self._histogram_request_id:
            self.image.set_histogram_message("直方图不可用")

    def preview_loaded(
        self,
        result: tuple[str, Path, Path | None, str | None],
        worker: Worker,
    ) -> None:
        self._preview_workers.discard(worker)
        key, source, image_path, error = result
        self._pending.discard(key)
        if not self.records:
            return
        current = self.records[self.index]
        if self._preview_key(
            current.rendered_path or current.path,
            current.edit,
        ) != key:
            return
        if image_path is None:
            if self._histogram_request_id:
                self.image.set_histogram_message("直方图不可用")
            self.image.set_message(
                f"无法载入预览：{error}",
                source=source,
                reset_view=False,
            )
            return
        self.set_preview(image_path, reset_view=False)
        self.request_histogram(image_path)

    def preload_neighbours(self) -> None:
        if len(self.records) < 2:
            return
        for offset in (-1, 1):
            record = self.records[(self.index + offset) % len(self.records)]
            if record.is_video:
                continue
            source = record.rendered_path or record.path
            edit = record.edit
            if self._preview_key(source, edit) in self._pending:
                continue
            try:
                cached = preview_cache_path(source, self.PREVIEW_EDGE, edit)
                if cached.is_file():
                    continue
            except OSError:
                continue
            self.queue_preview(source, edit)

    def set_preview(self, path: Path, reset_view: bool) -> None:
        pixmap = QPixmap(str(path))
        current = self.records[self.index]
        source = current.rendered_path or current.path
        if pixmap.isNull():
            self.image.set_message(
                "无法载入预览",
                source=source,
                reset_view=False,
            )
            return
        self.image.set_image(source, pixmap, reset_view=reset_view)
