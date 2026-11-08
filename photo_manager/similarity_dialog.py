from __future__ import annotations

import weakref
from pathlib import Path

from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .histogram import HistogramData, compute_histogram
from .models import PhotoRecord
from .previews import create_preview, preview_cache_path
from .similarity import (
    FINGERPRINT_EDGE,
    PairDecision,
    PairwiseReview,
    SimilarPhotoGroup,
)
from .workers import Worker
from .zoomable import ZoomableImageWidget

COMPARISON_PREVIEW_EDGE = 1600
_ACTIVE_PREVIEW_WORKERS: set[Worker] = set()


def _complete_preview_job(
    worker: Worker,
    dialog_reference: weakref.ReferenceType,
    widget_reference: weakref.ReferenceType,
    result: tuple[Path, Path],
) -> None:
    _ACTIVE_PREVIEW_WORKERS.discard(worker)
    dialog = dialog_reference()
    image_widget = widget_reference()
    if dialog is not None and image_widget is not None:
        dialog._high_resolution_loaded(image_widget, result)


def _fail_preview_job(
    worker: Worker,
    dialog_reference: weakref.ReferenceType,
    preview_key: str,
    _message: str,
) -> None:
    _ACTIVE_PREVIEW_WORKERS.discard(worker)
    dialog = dialog_reference()
    if dialog is not None:
        dialog._preview_failed(preview_key)


def _complete_histogram_job(
    worker: Worker,
    dialog_reference: weakref.ReferenceType,
    widget_reference: weakref.ReferenceType,
    side: str,
    request_id: int,
    data: HistogramData,
) -> None:
    _ACTIVE_PREVIEW_WORKERS.discard(worker)
    dialog = dialog_reference()
    widget = widget_reference()
    if (
        dialog is not None
        and widget is not None
        and dialog._histogram_request_ids.get(side) == request_id
    ):
        widget.set_histogram_data(data)


def _fail_histogram_job(
    worker: Worker,
    dialog_reference: weakref.ReferenceType,
    widget_reference: weakref.ReferenceType,
    side: str,
    request_id: int,
    _message: str,
) -> None:
    _ACTIVE_PREVIEW_WORKERS.discard(worker)
    dialog = dialog_reference()
    widget = widget_reference()
    if (
        dialog is not None
        and widget is not None
        and dialog._histogram_request_ids.get(side) == request_id
    ):
        widget.set_histogram_message("直方图不可用")


class PairwiseSimilarityDialog(QDialog):
    def __init__(
        self,
        groups: tuple[SimilarPhotoGroup, ...],
        thread_pool: QThreadPool | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.review = PairwiseReview(groups)
        self.selected_paths: tuple[Path, ...] = ()
        self.thread_pool = thread_pool or QThreadPool.globalInstance()
        self._pending_previews: set[str] = set()
        self._histogram_request_ids = {"left": 0, "right": 0}
        self.setWindowTitle("相似照片逐对复核")
        self.resize(1120, 760)
        self.setMinimumSize(760, 560)

        self.progress = QLabel()
        self.instruction = QLabel(
            "选择保留左图、保留右图、都保留或都删除；保留的照片会依次与本组下一张比较。"
        )
        self.instruction.setWordWrap(True)
        self.zoom_hint = QLabel(
            "滚轮缩放，拖动平移，双击复位；放大后会自动载入更高清预览。"
        )
        self.zoom_hint.setWordWrap(True)
        self.left_caption = QLabel("A · 适应窗口")
        self.right_caption = QLabel("B · 适应窗口")
        self.left_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.right_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.left_image = ZoomableImageWidget()
        self.right_image = ZoomableImageWidget()
        self.left_image.zoomChanged.connect(self._update_captions)
        self.right_image.zoomChanged.connect(self._update_captions)
        self.left_name = QLabel()
        self.right_name = QLabel()
        self.left_details = QLabel()
        self.right_details = QLabel()
        for label in (
            self.left_name,
            self.right_name,
            self.left_details,
            self.right_details,
        ):
            label.setWordWrap(True)
        self.left_name.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.right_name.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        self.keep_left_button = QPushButton("保留 A")
        self.keep_right_button = QPushButton("保留 B")
        self.keep_left_button.clicked.connect(
            lambda: self.choose(PairDecision.KEEP_LEFT)
        )
        self.keep_right_button.clicked.connect(
            lambda: self.choose(PairDecision.KEEP_RIGHT)
        )

        comparison = QHBoxLayout()
        comparison.addLayout(
            self._create_photo_panel(
                self.left_caption,
                self.left_image,
                self.left_name,
                self.left_details,
                self.keep_left_button,
            ),
            1,
        )
        comparison.addLayout(
            self._create_photo_panel(
                self.right_caption,
                self.right_image,
                self.right_name,
                self.right_details,
                self.keep_right_button,
            ),
            1,
        )

        self.keep_both_button = QPushButton("都保留")
        self.delete_both_button = QPushButton("都删除")
        self.keep_both_button.clicked.connect(
            lambda: self.choose(PairDecision.KEEP_BOTH)
        )
        self.delete_both_button.clicked.connect(
            lambda: self.choose(PairDecision.DELETE_BOTH)
        )
        decisions = QHBoxLayout()
        decisions.addStretch(1)
        for button in (self.keep_both_button, self.delete_both_button):
            button.setMinimumHeight(42)
            decisions.addWidget(button)
        decisions.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addWidget(self.progress)
        layout.addWidget(self.instruction)
        layout.addWidget(self.zoom_hint)
        layout.addLayout(comparison, 1)
        layout.addLayout(decisions)
        self.show_current_pair()

    @staticmethod
    def _create_photo_panel(
        caption: QLabel,
        image: ZoomableImageWidget,
        name: QLabel,
        details: QLabel,
        keep_button: QPushButton,
    ) -> QVBoxLayout:
        panel = QVBoxLayout()
        panel.addWidget(caption)
        panel.addWidget(image, 1)
        panel.addWidget(name)
        panel.addWidget(details)
        panel.addWidget(keep_button, 0, Qt.AlignmentFlag.AlignHCenter)
        return panel

    def _show_photo(
        self,
        record: PhotoRecord,
        image_widget: ZoomableImageWidget,
        side: str,
        name_label: QLabel,
        details_label: QLabel,
    ) -> None:
        name_label.setText(record.path.name)
        captured = (
            record.captured_at.strftime("%Y-%m-%d %H:%M:%S")
            if record.captured_at
            else "拍摄时间未知"
        )
        details_label.setText(f"{captured} · {record.size_bytes / 1024:.1f} KB")
        try:
            preview = preview_cache_path(record.path, FINGERPRINT_EDGE)
            pixmap = QPixmap(str(preview))
        except OSError:
            pixmap = QPixmap()
        image_widget.set_image(record.path, pixmap, reset_view=True)
        self._request_histogram(record, image_widget, side)
        self._queue_high_resolution_preview(record, image_widget)

    def _request_histogram(
        self,
        record: PhotoRecord,
        image_widget: ZoomableImageWidget,
        side: str,
    ) -> None:
        self._histogram_request_ids[side] += 1
        request_id = self._histogram_request_ids[side]
        image_widget.set_histogram_message("正在计算直方图…")

        def load() -> HistogramData:
            preview = create_preview(record.path, FINGERPRINT_EDGE)
            return compute_histogram(preview)

        worker = Worker(load)
        _ACTIVE_PREVIEW_WORKERS.add(worker)
        dialog_reference = weakref.ref(self)
        widget_reference = weakref.ref(image_widget)
        worker.signals.finished.connect(
            lambda data, active_worker=worker: _complete_histogram_job(
                active_worker,
                dialog_reference,
                widget_reference,
                side,
                request_id,
                data,
            )
        )
        worker.signals.failed.connect(
            lambda message, active_worker=worker: _fail_histogram_job(
                active_worker,
                dialog_reference,
                widget_reference,
                side,
                request_id,
                message,
            )
        )
        self.thread_pool.start(worker)

    def _queue_high_resolution_preview(
        self,
        record: PhotoRecord,
        image_widget: ZoomableImageWidget,
    ) -> None:
        if record.rendered_path and record.rendered_path.is_file():
            source = record.rendered_path
        else:
            source = record.path
        try:
            cached = preview_cache_path(source, COMPARISON_PREVIEW_EDGE)
        except OSError:
            return
        if cached.is_file():
            pixmap = QPixmap(str(cached))
            if not pixmap.isNull():
                image_widget.set_image(source, pixmap, reset_view=False)
            return
        key = str(source).casefold()
        if key in self._pending_previews:
            return
        self._pending_previews.add(key)

        def load() -> tuple[Path, Path]:
            return source, create_preview(source, COMPARISON_PREVIEW_EDGE)

        worker = Worker(load)
        _ACTIVE_PREVIEW_WORKERS.add(worker)
        dialog_reference = weakref.ref(self)
        widget_reference = weakref.ref(image_widget)
        worker.signals.finished.connect(
            lambda result, active_worker=worker: _complete_preview_job(
                active_worker,
                dialog_reference,
                widget_reference,
                result,
            )
        )
        worker.signals.failed.connect(
            lambda message, active_worker=worker: _fail_preview_job(
                active_worker,
                dialog_reference,
                key,
                message,
            )
        )
        self.thread_pool.start(worker)

    def _preview_failed(self, preview_key: str) -> None:
        self._pending_previews.discard(preview_key)

    def _high_resolution_loaded(
        self,
        image_widget: ZoomableImageWidget,
        result: tuple[Path, Path],
    ) -> None:
        source, preview_path = result
        self._pending_previews.discard(str(source).casefold())
        if image_widget.source != source or not preview_path.is_file():
            return
        pixmap = QPixmap(str(preview_path))
        if not pixmap.isNull():
            image_widget.set_image(source, pixmap, reset_view=False)

    def _update_captions(self, _percent: int) -> None:
        self.left_caption.setText(self._caption_text("A", self.left_image.zoom_factor))
        self.right_caption.setText(
            self._caption_text("B", self.right_image.zoom_factor)
        )

    @staticmethod
    def _caption_text(label: str, zoom: float) -> str:
        if zoom <= 1.0001:
            return f"{label} · 适应窗口"
        return f"{label} · {round(zoom * 100)}%"

    def show_current_pair(self) -> None:
        pair = self.review.current_pair()
        if pair is None:
            self.selected_paths = self.review.deleted_paths
            self.accept()
            return
        self.progress.setText(
            f"第 {pair.group_number}/{pair.group_count} 组 · 当前比较"
        )
        self._show_photo(
            pair.left,
            self.left_image,
            "left",
            self.left_name,
            self.left_details,
        )
        self._show_photo(
            pair.right,
            self.right_image,
            "right",
            self.right_name,
            self.right_details,
        )

    def choose(self, decision: PairDecision) -> None:
        self.review.decide(decision)
        self.show_current_pair()
