from __future__ import annotations

import time
from pathlib import Path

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


def photo_record(path: Path) -> PhotoRecord:
    stat = path.stat()
    return PhotoRecord(
        path=path.resolve(),
        root=path.parent.resolve(),
        extension=path.suffix.lower(),
        size_bytes=stat.st_size,
        modified_ns=stat.st_mtime_ns,
    )


def video_record(path: Path) -> PhotoRecord:
    stat = path.stat()
    return PhotoRecord(
        path=path.resolve(),
        root=path.parent.resolve(),
        extension=path.suffix.lower(),
        size_bytes=stat.st_size,
        modified_ns=stat.st_mtime_ns,
        media_kind="video",
        duration_ms=1000,
        width=320,
        height=240,
    )


def test_zoomable_widgets_scale_and_reset(app: QApplication, tmp_path: Path) -> None:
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

    pane = PhotoPreviewPane()
    pane.resize(500, 400)
    pane.set_preview_pixmap(QPixmap(800, 600))
    pane.zoom_by(2.0)
    assert pane.zoom_factor == 2.0
    pane.reset_view()
    assert pane.zoom_factor == 1.0


def test_preview_pane_switches_between_photo_and_video(
    app: QApplication,
    tmp_path: Path,
) -> None:
    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"x")
    pane = PhotoPreviewPane()
    pane.resize(500, 400)
    assert pane.video_player.isHidden()

    pane.show_video(video_record(video_path))
    assert pane.video_player.has_source()
    assert not pane.video_player.isHidden()
    assert not pane.video_player.is_playing()
    assert pane.video_player.parent() is pane

    pixmap = QPixmap(800, 600)
    pixmap.fill(QColor("#335577"))
    pane.set_preview_pixmap(pixmap)
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()

    pane.show_video(video_record(video_path))
    assert pane.video_player.has_source()
    pane.clear_video()
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()

    pane.clear_preview()
    assert pane.video_player.isHidden()
    assert not pane.video_player.has_source()


def test_photo_viewer_shows_video_and_resets_zoom_between_photos(
    app: QApplication,
    tmp_path: Path,
) -> None:
    photo_path = tmp_path / "photo.jpg"
    Image.new("RGB", (640, 480), "#335577").save(photo_path)
    create_preview(photo_path, 320)
    create_preview(photo_path, PhotoViewerDialog.PREVIEW_EDGE)
    second_path = tmp_path / "second.jpg"
    Image.new("RGB", (1600, 900), "#335577").save(second_path)
    create_preview(second_path, PhotoViewerDialog.PREVIEW_EDGE)
    dialog = PhotoViewerDialog(
        [photo_record(photo_path), photo_record(second_path)],
        0,
        QThreadPool.globalInstance(),
    )
    dialog.show()
    app.processEvents()

    assert dialog.current_record().path == photo_path.resolve()
    dialog.image.zoom_by(3.0)
    assert dialog.image.zoom_factor == 3.0
    dialog.show_next()
    app.processEvents()
    assert dialog.current_record().path == second_path.resolve()
    assert dialog.image.zoom_factor == 1.0
    dialog.close()


def test_photo_viewer_plays_video_and_stops_on_close(
    app: QApplication,
    tmp_path: Path,
) -> None:
    from PySide6.QtTest import QTest

    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"x")
    photo_path = tmp_path / "photo.jpg"
    Image.new("RGB", (640, 480), "#335577").save(photo_path)
    records = [video_record(video_path), photo_record(photo_path)]
    dialog = PhotoViewerDialog(records, 0, QThreadPool.globalInstance())
    dialog.show()
    app.processEvents()

    assert dialog.current_record() is records[0]
    assert dialog.video.has_source()
    assert not dialog.video.isHidden()
    assert dialog.image.isHidden()
    assert "clip.mp4" in dialog.title.text()
    assert "00:01" in dialog.title.text()

    def wait_until(predicate, timeout_ms: int = 5000) -> bool:
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            if predicate():
                return True
            QTest.qWait(20)
        return bool(predicate())

    if not wait_until(lambda: dialog.video.is_playing()):
        pytest.skip("当前机器的 offscreen 后端无法播放视频。")

    QTest.keyClick(dialog, Qt.Key.Key_Space)
    assert wait_until(lambda: not dialog.video.is_playing())
    QTest.keyClick(dialog, Qt.Key.Key_Space)
    assert wait_until(lambda: dialog.video.is_playing())

    dialog.show_next()
    app.processEvents()
    assert dialog.current_record() is records[1]
    assert not dialog.image.isHidden()
    assert dialog.video.isHidden()
    assert not dialog.video.has_source()

    dialog.show_previous()
    app.processEvents()
    assert dialog.video.has_source()
    assert not dialog.video.isHidden()

    dialog.close()
    app.processEvents()
    assert not dialog.video.has_source()


def test_pairwise_dialog_loads_comparison_previews(
    app: QApplication,
    tmp_path: Path,
) -> None:
    records = []
    for index, color in enumerate(("#224466", "#446622"), start=1):
        path = tmp_path / f"IMG_{index:04}.jpg"
        Image.new("RGB", (2000, 1000), color).save(path)
        records.append(photo_record(path))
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
