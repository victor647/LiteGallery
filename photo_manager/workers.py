from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from .cancellation import OperationCancelled


class WorkerSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()


class ProgressReporter(QObject):
    changed = Signal(object)

    def report(self, value: object) -> None:
        self.changed.emit(value)


class Worker(QRunnable):
    def __init__(self, callback: Callable[[], Any]) -> None:
        super().__init__()
        self.callback = callback
        self.signals = WorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            self.signals.finished.emit(self.callback())
        except OperationCancelled:
            self.signals.cancelled.emit()
        except Exception as error:
            self.signals.failed.emit(str(error))
