"""Non-destructive photo adjustment window.

Crop, rotation and white balance are stored in the catalog.  Every preview and
export path renders the same recipe, so the photo file itself is never changed.
"""

from __future__ import annotations

from PIL import Image
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .database import Catalog
from .models import PhotoEdit, PhotoRecord
from .photo_edit import (
    after_horizontal_flip,
    after_rotate,
    after_vertical_flip,
    apply_white_balance,
    flip_crop_rect,
    orient_image,
    rotate_crop_rect,
)
from .previews import create_preview
from .workers import Worker

PREVIEW_EDGE = 1500
REFRESH_DELAY_MS = 45
MIN_CROP = 0.02
HANDLE_SIZE = 9.0
HIT_SLOP = 12.0
MUTED_LABEL_STYLE = "color: #68717d;"


def pil_to_pixmap(image: Image.Image) -> QPixmap:
    if image.mode != "RGB":
        image = image.convert("RGB")
    data = image.tobytes("raw", "RGB")
    qimage = QImage(
        data,
        image.width,
        image.height,
        image.width * 3,
        QImage.Format.Format_RGB888,
    )
    return QPixmap.fromImage(qimage.copy())


class CropOverlayView(QWidget):
    """Fitted image preview with an interactive crop rectangle."""

    cropChanged = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap = QPixmap()
        self._message = "正在载入照片…"
        self._crop = (0.0, 0.0, 1.0, 1.0)
        self._aspect: float | None = None
        self._drag_mode: str | None = None
        self._drag_start = QPointF()
        self._drag_origin_crop = (0.0, 0.0, 1.0, 1.0)
        self.setMouseTracking(True)
        self.setMinimumSize(QSize(360, 300))
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # -- state ------------------------------------------------------------
    def set_pixmap(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self.update()

    def set_message(self, message: str) -> None:
        self._pixmap = QPixmap()
        self._message = message
        self.update()

    @property
    def crop_rect(self) -> tuple[float, float, float, float]:
        return self._crop

    def set_crop_rect(self, rect: tuple[float, float, float, float]) -> None:
        self._crop = (
            self._fit_aspect(rect)
            if self._aspect is not None
            else self._sanitize(rect)
        )
        self.update()

    def reset_crop(self) -> None:
        self._crop = (
            self._fit_aspect((0.0, 0.0, 1.0, 1.0))
            if self._aspect is not None
            else self._sanitize((0.0, 0.0, 1.0, 1.0))
        )
        self.update()
        self.cropChanged.emit()

    def set_aspect_ratio(self, ratio: float | None) -> None:
        self._aspect = ratio
        if ratio is not None:
            self._crop = self._fit_aspect(self._crop)
            self.cropChanged.emit()
        self.update()

    def aspect_ratio(self) -> float | None:
        if self._pixmap.isNull() or self._pixmap.height() <= 0:
            return self._aspect
        return self._pixmap.width() / self._pixmap.height()

    # -- geometry ---------------------------------------------------------
    def image_rect(self) -> QRectF:
        if self._pixmap.isNull():
            return QRectF()
        margin = 14.0
        available = QRectF(self.rect()).adjusted(
            margin,
            margin,
            -margin,
            -margin,
        )
        if available.width() <= 0 or available.height() <= 0:
            return QRectF()
        scale = min(
            available.width() / self._pixmap.width(),
            available.height() / self._pixmap.height(),
        )
        width = self._pixmap.width() * scale
        height = self._pixmap.height() * scale
        return QRectF(
            available.center().x() - width / 2,
            available.center().y() - height / 2,
            width,
            height,
        )

    def _crop_widget_rect(self) -> QRectF:
        image = self.image_rect()
        if image.isEmpty():
            return QRectF()
        left, top, right, bottom = self._crop
        return QRectF(
            image.left() + image.width() * left,
            image.top() + image.height() * top,
            image.width() * (right - left),
            image.height() * (bottom - top),
        )

    def _to_normalized(self, position: QPointF) -> QPointF:
        image = self.image_rect()
        if image.isEmpty():
            return QPointF(0.0, 0.0)
        x = (position.x() - image.left()) / max(1.0, image.width())
        y = (position.y() - image.top()) / max(1.0, image.height())
        return QPointF(
            max(0.0, min(1.0, x)),
            max(0.0, min(1.0, y)),
        )

    def _normalized_ratio(self) -> float | None:
        if self._aspect is None or self._pixmap.isNull():
            return None
        if self._pixmap.width() <= 0:
            return None
        return self._aspect * self._pixmap.height() / self._pixmap.width()

    def _sanitize(
        self,
        rect: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float]:
        left, top, right, bottom = rect
        left = max(0.0, min(1.0 - MIN_CROP, left))
        top = max(0.0, min(1.0 - MIN_CROP, top))
        right = max(left + MIN_CROP, min(1.0, right))
        bottom = max(top + MIN_CROP, min(1.0, bottom))
        return (left, top, right, bottom)

    def _fit_aspect(
        self,
        rect: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float]:
        ratio = self._normalized_ratio()
        if ratio is None or ratio <= 0:
            return self._sanitize(rect)
        left, top, right, bottom = self._sanitize(rect)
        center_x = (left + right) / 2
        center_y = (top + bottom) / 2
        width = right - left
        height = bottom - top
        if width / max(height, 1e-6) > ratio:
            width = height * ratio
        else:
            height = width / ratio
        max_width = 2 * min(center_x, 1.0 - center_x)
        max_height = 2 * min(center_y, 1.0 - center_y)
        if width > max_width:
            width = max_width
            height = width / ratio
        if height > max_height:
            height = max_height
            width = height * ratio
        width = max(MIN_CROP, width)
        height = max(MIN_CROP, height)
        return self._sanitize(
            (
                center_x - width / 2,
                center_y - height / 2,
                center_x + width / 2,
                center_y + height / 2,
            )
        )

    def _rect_from_anchor(
        self,
        anchor: QPointF,
        point: QPointF,
    ) -> tuple[float, float, float, float]:
        ratio = self._normalized_ratio()
        dx = point.x() - anchor.x()
        dy = point.y() - anchor.y()
        sign_x = 1.0 if dx >= 0 else -1.0
        sign_y = 1.0 if dy >= 0 else -1.0
        width = abs(dx)
        height = abs(dy)
        if ratio is not None:
            if width < 1e-6 and height < 1e-6:
                width = MIN_CROP
                height = width / ratio
            elif width / max(height, 1e-6) > ratio:
                width = height * ratio
            else:
                height = width / ratio
            max_width = 1.0 - anchor.x() if sign_x > 0 else anchor.x()
            max_height = 1.0 - anchor.y() if sign_y > 0 else anchor.y()
            scale = min(
                1.0,
                max_width / width if width > 0 else 1.0,
                max_height / height if height > 0 else 1.0,
            )
            width *= scale
            height *= scale
        left = anchor.x() if sign_x > 0 else anchor.x() - width
        top = anchor.y() if sign_y > 0 else anchor.y() - height
        return self._sanitize((left, top, left + width, top + height))

    def _hit_test(self, position: QPointF) -> str | None:
        image = self.image_rect()
        if image.isEmpty() or not image.contains(position):
            return None
        crop = self._crop_widget_rect()
        near_left = abs(position.x() - crop.left()) <= HIT_SLOP
        near_right = abs(position.x() - crop.right()) <= HIT_SLOP
        near_top = abs(position.y() - crop.top()) <= HIT_SLOP
        near_bottom = abs(position.y() - crop.bottom()) <= HIT_SLOP
        inside_x = crop.left() - HIT_SLOP <= position.x() <= crop.right() + HIT_SLOP
        inside_y = crop.top() - HIT_SLOP <= position.y() <= crop.bottom() + HIT_SLOP
        if near_left and near_top:
            return "nw"
        if near_right and near_top:
            return "ne"
        if near_left and near_bottom:
            return "sw"
        if near_right and near_bottom:
            return "se"
        if near_left and inside_y:
            return "w"
        if near_right and inside_y:
            return "e"
        if near_top and inside_x:
            return "n"
        if near_bottom and inside_x:
            return "s"
        if crop.contains(position):
            full_image = (
                crop.width() >= image.width() - 2
                and crop.height() >= image.height() - 2
            )
            return "new" if full_image else "move"
        return "new"

    @staticmethod
    def _cursor_for(mode: str | None) -> Qt.CursorShape:
        if mode in {"nw", "se"}:
            return Qt.CursorShape.SizeFDiagCursor
        if mode in {"ne", "sw"}:
            return Qt.CursorShape.SizeBDiagCursor
        if mode in {"n", "s"}:
            return Qt.CursorShape.SizeVerCursor
        if mode in {"e", "w"}:
            return Qt.CursorShape.SizeHorCursor
        if mode == "move":
            return Qt.CursorShape.SizeAllCursor
        if mode == "new":
            return Qt.CursorShape.CrossCursor
        return Qt.CursorShape.ArrowCursor

    # -- mouse ------------------------------------------------------------
    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        position = event.position()
        mode = self._hit_test(position)
        if mode is None:
            return
        self._drag_mode = mode
        self._drag_start = position
        self._drag_origin_crop = self._crop
        self.setCursor(self._cursor_for(mode))
        self.update()
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_mode is None:
            self.setCursor(self._cursor_for(self._hit_test(event.position())))
            super().mouseMoveEvent(event)
            return
        point = self._to_normalized(event.position())
        if self._drag_mode == "move":
            left, top, right, bottom = self._drag_origin_crop
            start = self._to_normalized(self._drag_start)
            dx = point.x() - start.x()
            dy = point.y() - start.y()
            width = right - left
            height = bottom - top
            left = max(0.0, min(1.0 - width, left + dx))
            top = max(0.0, min(1.0 - height, top + dy))
            rect = (left, top, left + width, top + height)
        elif self._drag_mode == "new":
            rect = self._rect_from_anchor(
                self._to_normalized(self._drag_start),
                point,
            )
        else:
            rect = self._resize_rect(self._drag_mode, point)
        self._crop = self._sanitize(rect)
        if self._aspect is not None:
            self._crop = self._fit_aspect(self._crop)
        self.update()
        self.cropChanged.emit()
        event.accept()

    def _resize_rect(
        self,
        mode: str,
        point: QPointF,
    ) -> tuple[float, float, float, float]:
        left, top, right, bottom = self._drag_origin_crop
        ratio = self._normalized_ratio()
        if ratio is None:
            if "w" in mode:
                left = min(point.x(), right - MIN_CROP)
            if "e" in mode:
                right = max(point.x(), left + MIN_CROP)
            if "n" in mode:
                top = min(point.y(), bottom - MIN_CROP)
            if "s" in mode:
                bottom = max(point.y(), top + MIN_CROP)
            return (left, top, right, bottom)

        if mode in {"nw", "ne", "sw", "se"}:
            anchor = QPointF(
                right if "w" in mode else left,
                bottom if "n" in mode else top,
            )
            return self._rect_from_anchor(anchor, point)

        center_x = (left + right) / 2
        center_y = (top + bottom) / 2
        if mode == "w":
            width = max(MIN_CROP, right - point.x())
            height = width / ratio
            left = right - width
            top = center_y - height / 2
            bottom = center_y + height / 2
        elif mode == "e":
            width = max(MIN_CROP, point.x() - left)
            height = width / ratio
            right = left + width
            top = center_y - height / 2
            bottom = center_y + height / 2
        elif mode == "n":
            height = max(MIN_CROP, bottom - point.y())
            width = height * ratio
            top = bottom - height
            left = center_x - width / 2
            right = center_x + width / 2
        else:
            height = max(MIN_CROP, point.y() - top)
            width = height * ratio
            bottom = top + height
            left = center_x - width / 2
            right = center_x + width / 2
        return self._sanitize((left, top, right, bottom))

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_mode is not None:
            self._drag_mode = None
            self.setCursor(self._cursor_for(self._hit_test(event.position())))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_crop()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    # -- painting ---------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#1b1d21"))
        if self._pixmap.isNull():
            painter.setPen(QColor("#d9dde2"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                self._message,
            )
            return
        image = self.image_rect()
        if image.isEmpty():
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(image, self._pixmap, QRectF(self._pixmap.rect()))
        crop = self._crop_widget_rect()

        overlay = QPainterPath()
        overlay.setFillRule(Qt.FillRule.OddEvenFill)
        overlay.addRect(image)
        overlay.addRect(crop)
        painter.fillPath(overlay, QColor(0, 0, 0, 135))

        painter.setPen(QPen(QColor(255, 255, 255, 235), 1.4))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(crop)

        grid_pen = QPen(QColor(255, 255, 255, 95), 1.0)
        painter.setPen(grid_pen)
        for step in (1, 2):
            x = crop.left() + crop.width() * step / 3
            y = crop.top() + crop.height() * step / 3
            painter.drawLine(
                QPointF(x, crop.top()),
                QPointF(x, crop.bottom()),
            )
            painter.drawLine(
                QPointF(crop.left(), y),
                QPointF(crop.right(), y),
            )

        painter.setPen(QPen(QColor(20, 22, 26, 220), 1.0))
        painter.setBrush(QColor(255, 255, 255, 235))
        half = HANDLE_SIZE / 2
        for point in self._handle_points(crop):
            painter.drawRect(
                QRectF(
                    point.x() - half,
                    point.y() - half,
                    HANDLE_SIZE,
                    HANDLE_SIZE,
                )
            )

    @staticmethod
    def _handle_points(crop: QRectF) -> list[QPointF]:
        center_x = crop.center().x()
        center_y = crop.center().y()
        return [
            QPointF(crop.left(), crop.top()),
            QPointF(center_x, crop.top()),
            QPointF(crop.right(), crop.top()),
            QPointF(crop.right(), center_y),
            QPointF(crop.right(), crop.bottom()),
            QPointF(center_x, crop.bottom()),
            QPointF(crop.left(), crop.bottom()),
            QPointF(crop.left(), center_y),
        ]


class PhotoEditorDialog(QDialog):
    """Crop, rotate and white-balance one photo without changing the file."""

    editSaved = Signal(object, object)

    def __init__(
        self,
        record: PhotoRecord,
        catalog: Catalog,
        settings=None,
        thread_pool=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.record = record
        self.catalog = catalog
        self.settings = settings
        self.thread_pool = thread_pool
        self.source = (
            record.rendered_path
            if record.rendered_path and record.rendered_path.is_file()
            else record.path
        )
        self.edit = catalog.photo_edit(record.path) or record.edit or PhotoEdit()
        self._rotation = self.edit.rotation
        self._mirrored = self.edit.mirrored
        self._base_image: Image.Image | None = None
        self._oriented_image: Image.Image | None = None
        self._orientation_key: tuple[int, bool] | None = None
        self._generation = 0
        self._workers: set[Worker] = set()
        self._closing = False

        self.setWindowTitle(f"编辑照片 - {record.path.name}")
        self.resize(1240, 820)
        self.setMinimumSize(920, 600)
        self._build_ui()
        self._apply_edit_to_controls()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._refresh_display)
        QTimer.singleShot(0, self._load_preview)

    # -- construction -----------------------------------------------------
    def _build_ui(self) -> None:
        header = QHBoxLayout()
        title = QLabel("编辑照片")
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        file_label = QLabel(self.record.path.name)
        file_label.setStyleSheet(MUTED_LABEL_STYLE)
        header.addWidget(title)
        header.addWidget(file_label, 1)
        hint = QLabel("调整保存在目录中，不会改写原图")
        hint.setStyleSheet(MUTED_LABEL_STYLE)
        header.addWidget(hint)

        self.preview = CropOverlayView(self)
        preview_frame = QFrame(self)
        preview_frame.setFrameShape(QFrame.Shape.StyledPanel)
        preview_layout = QVBoxLayout(preview_frame)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.addWidget(self.preview, 1)

        controls = QWidget(self)
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(4, 0, 4, 0)
        controls_layout.addWidget(self._build_crop_group())
        controls_layout.addWidget(self._build_white_balance_group())
        controls_layout.addWidget(self._build_export_hint())
        controls_layout.addStretch(1)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(330)
        scroll.setMaximumWidth(390)
        scroll.setWidget(controls)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(preview_frame)
        splitter.addWidget(scroll)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([860, 350])

        self.status_label = QLabel("正在载入照片…")
        self.status_label.setStyleSheet(MUTED_LABEL_STYLE)
        self.status_label.setWordWrap(True)

        self.reset_button = QPushButton("重置全部")
        self.reset_button.setToolTip("恢复旋转、裁剪、色温和色调")
        self.reset_button.clicked.connect(self._reset_all)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.clicked.connect(self.reject)
        self.save_button = QPushButton("保存")
        self.save_button.setDefault(True)
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self._save)

        buttons = QHBoxLayout()
        buttons.addWidget(self.reset_button)
        buttons.addWidget(self.status_label, 1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.save_button)

        layout = QVBoxLayout(self)
        layout.addLayout(header)
        layout.addWidget(splitter, 1)
        layout.addLayout(buttons)

    def _build_crop_group(self) -> QGroupBox:
        group = QGroupBox("裁剪和旋转", self)
        layout = QVBoxLayout(group)

        aspect_row = QHBoxLayout()
        aspect_row.addWidget(QLabel("比例"))
        self.aspect_combo = QComboBox()
        self.aspect_combo.addItem("自由", None)
        self.aspect_combo.addItem("原始比例", "source")
        self.aspect_combo.addItem("1:1 方形", 1.0)
        self.aspect_combo.addItem("4:3", 4.0 / 3.0)
        self.aspect_combo.addItem("3:2", 3.0 / 2.0)
        self.aspect_combo.addItem("16:9", 16.0 / 9.0)
        self.aspect_combo.currentIndexChanged.connect(self._aspect_changed)
        aspect_row.addWidget(self.aspect_combo, 1)
        layout.addLayout(aspect_row)

        self.rotate_left_button = QPushButton("↺ 左转 90°")
        self.rotate_left_button.setToolTip("逆时针旋转画面和裁剪框")
        self.rotate_left_button.clicked.connect(
            lambda: self._rotate(clockwise=False)
        )
        self.rotate_right_button = QPushButton("↻ 右转 90°")
        self.rotate_right_button.setToolTip("顺时针旋转画面和裁剪框")
        self.rotate_right_button.clicked.connect(
            lambda: self._rotate(clockwise=True)
        )
        rotate_row = QHBoxLayout()
        rotate_row.addWidget(self.rotate_left_button)
        rotate_row.addWidget(self.rotate_right_button)
        layout.addLayout(rotate_row)

        self.flip_horizontal_button = QPushButton("水平翻转")
        self.flip_horizontal_button.setToolTip("左右镜像当前画面")
        self.flip_horizontal_button.clicked.connect(self._flip_horizontal)
        self.flip_vertical_button = QPushButton("垂直翻转")
        self.flip_vertical_button.setToolTip("上下镜像当前画面")
        self.flip_vertical_button.clicked.connect(self._flip_vertical)
        flip_row = QHBoxLayout()
        flip_row.addWidget(self.flip_horizontal_button)
        flip_row.addWidget(self.flip_vertical_button)
        layout.addLayout(flip_row)

        self.crop_reset_button = QPushButton("重置裁剪")
        self.crop_reset_button.clicked.connect(self._reset_crop)
        layout.addWidget(self.crop_reset_button)

        hint = QLabel("在预览图上拖动裁剪框或角点；双击恢复整张照片。")
        hint.setWordWrap(True)
        hint.setStyleSheet(MUTED_LABEL_STYLE)
        layout.addWidget(hint)
        return group

    def _build_white_balance_group(self) -> QGroupBox:
        group = QGroupBox("白平衡", self)
        layout = QVBoxLayout(group)

        self.temperature_slider = QSlider(Qt.Orientation.Horizontal)
        self.temperature_slider.setRange(-100, 100)
        self.temperature_slider.setSingleStep(1)
        self.temperature_slider.setPageStep(10)
        self.temperature_slider.setToolTip("负值偏冷，正值偏暖")
        self.temperature_value = QLabel("0")
        self.temperature_value.setMinimumWidth(38)
        self.temperature_value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.temperature_slider.valueChanged.connect(
            lambda _value: self._temperature_changed()
        )
        layout.addLayout(
            self._slider_row("色温", self.temperature_slider, self.temperature_value)
        )

        self.tint_slider = QSlider(Qt.Orientation.Horizontal)
        self.tint_slider.setRange(-100, 100)
        self.tint_slider.setSingleStep(1)
        self.tint_slider.setPageStep(10)
        self.tint_slider.setToolTip("负值偏绿，正值偏品红")
        self.tint_value = QLabel("0")
        self.tint_value.setMinimumWidth(38)
        self.tint_value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.tint_slider.valueChanged.connect(
            lambda _value: self._tint_changed()
        )
        layout.addLayout(
            self._slider_row("色调", self.tint_slider, self.tint_value)
        )

        self.white_balance_reset_button = QPushButton("重置白平衡")
        self.white_balance_reset_button.clicked.connect(
            self._reset_white_balance
        )
        layout.addWidget(self.white_balance_reset_button)

        hint = QLabel("色温调整冷暖，色调在绿与品红之间校正。")
        hint.setWordWrap(True)
        hint.setStyleSheet(MUTED_LABEL_STYLE)
        layout.addWidget(hint)
        return group

    @staticmethod
    def _slider_row(
        label: str,
        slider: QSlider,
        value_label: QLabel,
    ) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(QLabel(label))
        row.addWidget(slider, 1)
        row.addWidget(value_label)
        return row

    def _build_export_hint(self) -> QLabel:
        hint = QLabel(
            "保存后，预览、缩略图和导出都会使用这些调整；"
            "需要恢复原图时打开本窗口并点“重置全部”。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(MUTED_LABEL_STYLE)
        return hint

    def _apply_edit_to_controls(self) -> None:
        self.preview.set_crop_rect(self.edit.crop_rect)
        for widget, value in (
            (self.temperature_slider, round(self.edit.temperature)),
            (self.tint_slider, round(self.edit.tint)),
        ):
            widget.blockSignals(True)
            widget.setValue(value)
            widget.blockSignals(False)
        self._update_value_labels()

    # -- preview loading --------------------------------------------------
    def _load_preview(self) -> None:
        generation = self._generation
        source = self.source

        def load() -> Image.Image:
            preview = create_preview(source, PREVIEW_EDGE)
            with Image.open(preview) as image:
                return image.convert("RGB").copy()

        worker = Worker(load)
        self._workers.add(worker)
        worker.signals.finished.connect(
            lambda image, generation=generation, active_worker=worker: (
                self._preview_loaded(image, generation, active_worker)
            )
        )
        worker.signals.failed.connect(
            lambda message, generation=generation, active_worker=worker: (
                self._preview_failed(message, generation, active_worker)
            )
        )
        self._run_worker(worker)

    def _run_worker(self, worker: Worker) -> None:
        if self.thread_pool is not None:
            self.thread_pool.start(worker)
        else:
            worker.run()

    def _preview_loaded(
        self,
        image: Image.Image,
        generation: int,
        worker: Worker,
    ) -> None:
        self._workers.discard(worker)
        if generation != self._generation or self._closing:
            return
        self._base_image = image
        self._orientation_key = None
        self._oriented_image = None
        self._refresh_display()
        self.preview.set_aspect_ratio(self._aspect_value())
        self.preview.set_crop_rect(self.edit.crop_rect)
        self.save_button.setEnabled(True)
        self.status_label.setText(
            f"原图预览 {image.width} × {image.height}；"
            "保存后按裁剪后的尺寸输出。"
        )

    def _preview_failed(
        self,
        message: str,
        generation: int,
        worker: Worker,
    ) -> None:
        self._workers.discard(worker)
        if generation != self._generation or self._closing:
            return
        self.preview.set_message(f"无法载入照片：{message}")
        self.status_label.setText(f"无法载入照片：{message}")
        self.save_button.setEnabled(False)

    # -- rendering --------------------------------------------------------
    def _refresh_display(self) -> None:
        if self._base_image is None:
            return
        key = (self._rotation, self._mirrored)
        if self._orientation_key != key or self._oriented_image is None:
            self._oriented_image = orient_image(
                self._base_image,
                PhotoEdit(rotation=self._rotation, mirrored=self._mirrored),
            )
            self._orientation_key = key
        colored = apply_white_balance(
            self._oriented_image,
            self.temperature_slider.value(),
            self.tint_slider.value(),
        )
        self.preview.set_pixmap(pil_to_pixmap(colored))
        self.status_label.setText(
            f"预览 {colored.width} × {colored.height}；"
            "保存后按裁剪后的尺寸输出。"
        )

    def _schedule_refresh(self) -> None:
        self._refresh_timer.start(REFRESH_DELAY_MS)

    # -- controls ---------------------------------------------------------
    def _update_value_labels(self) -> None:
        self.temperature_value.setText(
            self._signed_value(self.temperature_slider.value())
        )
        self.tint_value.setText(self._signed_value(self.tint_slider.value()))

    @staticmethod
    def _signed_value(value: int) -> str:
        return "0" if value == 0 else f"{value:+d}"

    def _temperature_changed(self) -> None:
        self._update_value_labels()
        self._schedule_refresh()

    def _tint_changed(self) -> None:
        self._update_value_labels()
        self._schedule_refresh()

    def _aspect_value(self) -> float | None:
        data = self.aspect_combo.currentData()
        if data == "source":
            return self.preview.aspect_ratio()
        return data

    def _aspect_changed(self, _index: int = -1) -> None:
        ratio = self._aspect_value()
        self.preview.set_aspect_ratio(ratio)
        self._schedule_refresh()

    def _apply_aspect_after_orientation(self, rect) -> None:
        ratio = self._aspect_value()
        self.preview.set_aspect_ratio(ratio)
        self.preview.set_crop_rect(rect)

    def _rotate(self, clockwise: bool) -> None:
        rect = rotate_crop_rect(self.preview.crop_rect, clockwise)
        self._rotation, self._mirrored = after_rotate(
            self._rotation,
            self._mirrored,
            clockwise,
        )
        self._refresh_display()
        self._apply_aspect_after_orientation(rect)

    def _flip_horizontal(self) -> None:
        rect = flip_crop_rect(self.preview.crop_rect, horizontal=True)
        self._rotation, self._mirrored = after_horizontal_flip(
            self._rotation,
            self._mirrored,
        )
        self._refresh_display()
        self._apply_aspect_after_orientation(rect)

    def _flip_vertical(self) -> None:
        rect = flip_crop_rect(self.preview.crop_rect, horizontal=False)
        self._rotation, self._mirrored = after_vertical_flip(
            self._rotation,
            self._mirrored,
        )
        self._refresh_display()
        self._apply_aspect_after_orientation(rect)

    def _reset_crop(self) -> None:
        self.preview.reset_crop()

    def _reset_white_balance(self) -> None:
        for slider in (self.temperature_slider, self.tint_slider):
            slider.blockSignals(True)
            slider.setValue(0)
            slider.blockSignals(False)
        self._update_value_labels()
        self._refresh_display()

    def _reset_all(self) -> None:
        self._rotation = 0
        self._mirrored = False
        for slider in (self.temperature_slider, self.tint_slider):
            slider.blockSignals(True)
            slider.setValue(0)
            slider.blockSignals(False)
        self.aspect_combo.blockSignals(True)
        self.aspect_combo.setCurrentIndex(0)
        self.aspect_combo.blockSignals(False)
        self.preview.set_aspect_ratio(None)
        self.preview.reset_crop()
        self._update_value_labels()
        self._refresh_display()
        self.status_label.setText("已恢复全部调整。")

    def current_edit(self) -> PhotoEdit:
        left, top, right, bottom = self.preview.crop_rect
        return PhotoEdit(
            rotation=self._rotation,
            mirrored=self._mirrored,
            crop_left=left,
            crop_top=top,
            crop_right=right,
            crop_bottom=bottom,
            temperature=float(self.temperature_slider.value()),
            tint=float(self.tint_slider.value()),
        )

    def _save(self) -> None:
        if self._base_image is None:
            return
        edit = self.current_edit()
        try:
            self.catalog.set_photo_edit(self.record.path, edit)
        except Exception as error:  # noqa: BLE001 - report catalog failures
            QMessageBox.warning(self, "保存失败", f"无法保存调整：{error}")
            return
        self.editSaved.emit(self.record.path, edit)
        self.accept()

    def closeEvent(self, event) -> None:
        self._closing = True
        self._generation += 1
        self._refresh_timer.stop()
        super().closeEvent(event)

    def reject(self) -> None:
        self._closing = True
        self._generation += 1
        self._refresh_timer.stop()
        super().reject()
