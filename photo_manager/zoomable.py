from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from .histogram import (
    HistogramData,
    HistogramWidget,
    default_histogram_visible,
)


class ZoomableImageWidget(QWidget):
    MAX_ZOOM = 12.0
    zoomChanged = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmap = QPixmap()
        self._source: Path | None = None
        self._message = "预览不可用"
        self._zoom = 1.0
        self._pan = QPointF()
        self._drag_origin: QPointF | None = None
        self.setMinimumSize(QSize(300, 300))
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setToolTip("滚轮缩放，拖动平移，双击复位")
        self._histogram = HistogramWidget(self)
        self._histogram_enabled = default_histogram_visible()
        self._histogram_has_content = False
        self._histogram_user_position: QPoint | None = None
        self._histogram_drag_origin: QPointF | None = None
        self._histogram_drag_start: QPointF | None = None
        self._histogram.setFixedSize(QSize(200, 100))
        self._histogram.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents,
            True,
        )
        self._histogram.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._histogram.hide()

    @property
    def source(self) -> Path | None:
        return self._source

    @property
    def zoom_factor(self) -> float:
        return self._zoom

    def set_image(
        self,
        source: Path | None,
        pixmap: QPixmap,
        reset_view: bool,
    ) -> None:
        self._apply_state(source, pixmap, "预览不可用", reset_view)

    def set_message(
        self,
        message: str,
        source: Path | None = None,
        reset_view: bool = True,
    ) -> None:
        self._apply_state(source, QPixmap(), message, reset_view)

    def set_histogram_data(self, data: HistogramData) -> None:
        self._histogram.set_data(data)
        self._histogram_has_content = True
        self._position_histogram()
        self._update_histogram_visibility()

    def set_histogram_message(self, message: str) -> None:
        if not message:
            self._histogram_has_content = False
            self._histogram.hide()
            return
        self._histogram.set_message(message)
        self._histogram_has_content = True
        self._position_histogram()
        self._update_histogram_visibility()

    def clear_histogram(self) -> None:
        self._histogram_has_content = False
        self._histogram.hide()

    def set_histogram_opacity(self, opacity: float) -> None:
        self._histogram.set_opacity(opacity)

    def set_histogram_visible(self, visible: bool) -> None:
        self._histogram_enabled = visible
        self._update_histogram_visibility()

    def _update_histogram_visibility(self) -> None:
        if self._histogram_enabled and self._histogram_has_content:
            self._position_histogram()
            self._histogram.show()
            self._histogram.raise_()
        else:
            self._histogram.hide()

    def _position_histogram(self) -> None:
        margin = 12
        max_x = max(0, self.width() - self._histogram.width())
        max_y = max(0, self.height() - self._histogram.height())
        if self._histogram_user_position is None:
            x = max(0, self.width() - self._histogram.width() - margin)
            y = margin
        else:
            x = min(max(0, self._histogram_user_position.x()), max_x)
            y = min(max(0, self._histogram_user_position.y()), max_y)
        self._histogram.move(x, y)

    def _apply_state(
        self,
        source: Path | None,
        pixmap: QPixmap,
        message: str,
        reset_view: bool,
    ) -> None:
        if reset_view or source != self._source:
            self._reset_transform()
        self._source = source
        self._pixmap = pixmap
        self._message = message
        self._update_cursor()
        self.zoomChanged.emit(self._zoom_percent())
        self.update()

    def reset_view(self) -> None:
        self._reset_transform()
        self._update_cursor()
        self.zoomChanged.emit(self._zoom_percent())
        self.update()

    def _reset_transform(self) -> None:
        self._zoom = 1.0
        self._pan = QPointF()
        self._drag_origin = None

    def zoom_by(self, factor: float, anchor: QPointF | None = None) -> None:
        if self._pixmap.isNull() or factor <= 0:
            return
        self._set_zoom(self._zoom * factor, anchor)

    def _set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        zoom = max(1.0, min(self.MAX_ZOOM, zoom))
        if abs(zoom - self._zoom) < 1e-6:
            return
        fit_scale = self._fit_scale()
        if fit_scale <= 0:
            return
        widget_center = QPointF(self.width() / 2, self.height() / 2)
        if anchor is None:
            anchor = widget_center
        old_scale = fit_scale * self._zoom
        new_scale = fit_scale * zoom
        old_size = QPointF(
            self._pixmap.width() * old_scale,
            self._pixmap.height() * old_scale,
        )
        new_size = QPointF(
            self._pixmap.width() * new_scale,
            self._pixmap.height() * new_scale,
        )
        old_center = widget_center + self._pan
        old_top_left = old_center - old_size / 2
        image_point = (anchor - old_top_left) / old_scale
        new_center = anchor + new_size / 2 - image_point * new_scale
        self._zoom = zoom
        self._pan = new_center - widget_center
        self._clamp_pan()
        self._update_cursor()
        self.zoomChanged.emit(self._zoom_percent())
        self.update()

    def _fit_scale(self) -> float:
        if self._pixmap.isNull():
            return 1.0
        return min(
            self.width() / self._pixmap.width(),
            self.height() / self._pixmap.height(),
        )

    def _clamp_pan(self) -> None:
        if self._zoom <= 1.0001:
            self._pan = QPointF()
            return
        scale = self._fit_scale() * self._zoom
        display_width = self._pixmap.width() * scale
        display_height = self._pixmap.height() * scale
        max_x = max(0.0, (display_width - self.width()) / 2)
        max_y = max(0.0, (display_height - self.height()) / 2)
        self._pan.setX(max(-max_x, min(max_x, self._pan.x())))
        self._pan.setY(max(-max_y, min(max_y, self._pan.y())))

    def _zoom_percent(self) -> int:
        return round(self._zoom * 100)

    def _update_cursor(self) -> None:
        self.setCursor(
            Qt.CursorShape.OpenHandCursor
            if not self._pixmap.isNull() and self._zoom > 1.0001
            else Qt.CursorShape.ArrowCursor
        )

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#202226"))
        if self._pixmap.isNull():
            painter.setPen(QColor("#d9dde2"))
            painter.drawText(
                self.rect(),
                Qt.AlignmentFlag.AlignCenter,
                self._message,
            )
            return
        scale = self._fit_scale() * self._zoom
        width = self._pixmap.width() * scale
        height = self._pixmap.height() * scale
        center = QPointF(self.width() / 2, self.height() / 2) + self._pan
        target = QRectF(
            center.x() - width / 2,
            center.y() - height / 2,
            width,
            height,
        )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, self._pixmap, QRectF(self._pixmap.rect()))

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0 or self._pixmap.isNull():
            super().wheelEvent(event)
            return
        self._set_zoom(self._zoom * (1.25 ** (delta / 120)), event.position())
        event.accept()

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._histogram.isVisible()
            and self._histogram.geometry().contains(event.position().toPoint())
        ):
            self._histogram_drag_origin = event.position()
            self._histogram_drag_start = QPointF(self._histogram.pos())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._zoom > 1.0001:
            self._drag_origin = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (
            self._histogram_drag_origin is not None
            and self._histogram_drag_start is not None
        ):
            delta = event.position() - self._histogram_drag_origin
            position = self._histogram_drag_start + delta
            max_x = max(0, self.width() - self._histogram.width())
            max_y = max(0, self.height() - self._histogram.height())
            x = min(max(0, round(position.x())), max_x)
            y = min(max(0, round(position.y())), max_y)
            self._histogram.move(x, y)
            self._histogram_user_position = QPoint(x, y)
            event.accept()
            return
        if self._drag_origin is not None:
            self._pan += event.position() - self._drag_origin
            self._drag_origin = event.position()
            self._clamp_pan()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._histogram_drag_origin is not None
        ):
            self._histogram_drag_origin = None
            self._histogram_drag_start = None
            self._update_cursor()
            event.accept()
            return
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self._drag_origin is not None
        ):
            self._drag_origin = None
            self._update_cursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._zoom > 1.0001:
                self.reset_view()
            else:
                self._set_zoom(2.0, event.position())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.zoom_by(1.25)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Minus:
            self.zoom_by(0.8)
            event.accept()
            return
        if event.key() == Qt.Key.Key_0:
            self.reset_view()
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._clamp_pan()
        self._position_histogram()
