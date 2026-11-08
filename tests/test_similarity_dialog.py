from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt, QThreadPool
from PySide6.QtGui import QColor, QPixmap, QWheelEvent
from PySide6.QtWidgets import QApplication

from photo_manager.gallery import PhotoPreviewPane, PhotoViewerDialog
from photo_manager.models import PhotoRecord
from photo_manager.previews import create_preview
from photo_manager.similarity import SimilarPhotoGroup
from photo_manager.similarity_dialog import (
    COMPARISON_PREVIEW_EDGE,
    PairwiseSimilarityDialog,
)
from photo_manager.zoomable import ZoomableImageWidget


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_zoomable_image_widget_zooms_and_resets(app, tmp_path: Path) -> None:
    source = tmp_path / "photo.jpg"
    pixmap = QPixmap(200, 100)
    pixmap.fill(QColor("#335577"))
    widget = ZoomableImageWidget()
    widget.resize(400, 300)
    widget.set_image(source, pixmap, reset_view=True)

    wheel_event = QWheelEvent(
        QPointF(80, 80),
        QPointF(80, 80),
        QPoint(),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    widget.wheelEvent(wheel_event)
    assert widget.zoom_factor == pytest.approx(1.25)

    widget.reset_view()
    widget.zoom_by(2.0)
    assert widget.zoom_factor == 2.0

    high_resolution = QPixmap(1600, 800)
    high_resolution.fill(QColor("#335577"))
    widget.set_image(source, high_resolution, reset_view=False)
    assert widget.zoom_factor == 2.0

    widget.reset_view()
    assert widget.zoom_factor == 1.0


def test_pairwise_dialog_loads_comparison_preview(app, tmp_path: Path) -> None:
    records = []
    for index, color in enumerate(("#224466", "#446622"), start=1):
        path = tmp_path / f"IMG_{index:04}.jpg"
        Image.new("RGB", (2000, 1000), color).save(path)
        records.append(
            PhotoRecord(
                path=path.resolve(),
                root=tmp_path.resolve(),
                extension=".jpg",
                size_bytes=path.stat().st_size,
                modified_ns=path.stat().st_mtime_ns,
            )
        )
    dialog = PairwiseSimilarityDialog(
        (SimilarPhotoGroup(tuple(records)),),
        QThreadPool.globalInstance(),
    )
    dialog.show()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        app.processEvents()
        if (
            dialog.left_image._pixmap.width() == COMPARISON_PREVIEW_EDGE
            and dialog.right_image._pixmap.width() == COMPARISON_PREVIEW_EDGE
        ):
            break
        time.sleep(0.05)

    assert dialog.left_image._pixmap.width() == COMPARISON_PREVIEW_EDGE
    assert dialog.right_image._pixmap.width() == COMPARISON_PREVIEW_EDGE
    dialog.left_image.zoom_by(2.0)
    assert dialog.left_image.zoom_factor == 2.0
    dialog.close()


def test_main_preview_pane_supports_zoom(app) -> None:
    pane = PhotoPreviewPane()
    pane.resize(500, 400)
    pixmap = QPixmap(800, 600)
    pixmap.fill(QColor("#335577"))

    pane.set_preview_pixmap(pixmap)
    pane.zoom_by(2.0)

    assert pane.zoom_factor == 2.0
    pane.reset_view()
    assert pane.zoom_factor == 1.0


def test_photo_viewer_supports_zoom_and_resets_between_photos(
    app,
    tmp_path: Path,
) -> None:
    records = []
    for index, name in enumerate(("first", "second"), start=1):
        path = tmp_path / f"{name}.jpg"
        Image.new("RGB", (1600, 900), "#335577").save(path)
        create_preview(path, 320)
        create_preview(path, PhotoViewerDialog.PREVIEW_EDGE)
        records.append(
            PhotoRecord(
                path=path.resolve(),
                root=tmp_path.resolve(),
                extension=".jpg",
                size_bytes=path.stat().st_size,
                modified_ns=path.stat().st_mtime_ns,
            )
        )
    dialog = PhotoViewerDialog(records, 0, QThreadPool.globalInstance())
    dialog.show()
    app.processEvents()

    dialog.image.zoom_by(3.0)
    assert dialog.image.zoom_factor == 3.0

    dialog.show_next()
    app.processEvents()
    assert dialog.image.zoom_factor == 1.0
    dialog.close()
