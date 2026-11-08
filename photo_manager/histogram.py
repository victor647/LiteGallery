from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QGraphicsOpacityEffect, QSizePolicy, QWidget

_DEFAULT_OPACITY = 0.75
_DEFAULT_VISIBLE = True


def set_default_histogram_opacity(opacity: float) -> None:
    global _DEFAULT_OPACITY
    _DEFAULT_OPACITY = max(0.1, min(1.0, opacity))


def set_default_histogram_visible(visible: bool) -> None:
    global _DEFAULT_VISIBLE
    _DEFAULT_VISIBLE = visible


def default_histogram_visible() -> bool:
    return _DEFAULT_VISIBLE


@dataclass(frozen=True)
class HistogramData:
    red: tuple[int, ...]
    green: tuple[int, ...]
    blue: tuple[int, ...]


def compute_histogram(path: Path) -> HistogramData:
    with Image.open(path) as source:
        image = source.convert("RGB")
        image.thumbnail((1024, 1024), Image.Resampling.BILINEAR)
        values = image.histogram()
    return HistogramData(
        red=tuple(values[0:256]),
        green=tuple(values[256:512]),
        blue=tuple(values[512:768]),
    )


class HistogramWidget(QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._data: HistogramData | None = None
        self._message = "直方图不可用"
        self._opacity = _DEFAULT_OPACITY
        self.setMinimumHeight(110)
        self.setMaximumHeight(170)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        self._opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity_effect)
        self.set_opacity(_DEFAULT_OPACITY)

    def set_opacity(self, opacity: float) -> None:
        self._opacity = max(0.1, min(1.0, opacity))
        self._opacity_effect.setOpacity(self._opacity)
        self.update()

    def set_message(self, message: str) -> None:
        self._data = None
        self._message = message
        self.update()

    def set_data(self, data: HistogramData) -> None:
        self._data = data
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(21, 25, 31))
        painter.drawRoundedRect(
            QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
            6,
            6,
        )
        area = QRectF(self.rect()).adjusted(8, 8, -8, -8)
        if area.width() <= 0 or area.height() <= 0:
            return
        painter.setPen(QPen(QColor("#2b3139"), 1))
        for step in range(1, 4):
            x = area.left() + area.width() * step / 4
            y = area.top() + area.height() * step / 4
            painter.drawLine(QLineF(x, area.top(), x, area.bottom()))
            painter.drawLine(QLineF(area.left(), y, area.right(), y))

        if self._data is None:
            painter.setPen(QColor("#8f98a3"))
            painter.drawText(
                area,
                Qt.AlignmentFlag.AlignCenter,
                self._message,
            )
            return

        maximum = max(
            max(self._data.red, default=0),
            max(self._data.green, default=0),
            max(self._data.blue, default=0),
            1,
        )
        scale = math.sqrt(maximum)
        for values, color in (
            (self._data.red, QColor(255, 86, 86, 175)),
            (self._data.green, QColor(80, 220, 120, 175)),
            (self._data.blue, QColor(80, 150, 255, 175)),
        ):
            path = QPainterPath()
            path.moveTo(area.left(), area.bottom())
            for level, count in enumerate(values):
                x = area.left() + area.width() * level / 255
                normalized = math.sqrt(max(0, count)) / scale
                y = area.bottom() - area.height() * normalized
                path.lineTo(x, y)
            path.lineTo(area.right(), area.bottom())
            path.closeSubpath()
            painter.fillPath(path, color)
