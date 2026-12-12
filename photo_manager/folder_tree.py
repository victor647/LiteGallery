from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QDir, QModelIndex, Qt, Signal
from PySide6.QtWidgets import QFileSystemModel, QHeaderView, QTreeView, QWidget


class FolderTree(QTreeView):
    """Read-only directory browser; the gallery owns navigation and scanning."""

    folderRequested = Signal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("文件管理器")
        self.setToolTip(
            "单击文件夹进入，点击箭头展开或收起；也可用方向键和 Enter 导航。"
        )
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setExpandsOnDoubleClick(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)

        self.directory_model = QFileSystemModel(self)
        self.directory_model.setFilter(
            QDir.Filter.AllDirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.Drives
        )
        self.directory_model.setOption(
            QFileSystemModel.Option.DontUseCustomDirectoryIcons
        )
        self.setModel(self.directory_model)
        for column in range(1, self.directory_model.columnCount()):
            self.hideColumn(column)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        # An empty root shows the filesystem entry points (drives on Windows).
        self.directory_model.setRootPath("")
        self.clicked.connect(self._request_folder)
        self.activated.connect(self._request_folder)

    def _request_folder(self, index: QModelIndex) -> None:
        if index.isValid() and self.directory_model.isDir(index):
            self.folderRequested.emit(Path(self.directory_model.filePath(index)))

    def reveal(self, folder: Path) -> None:
        index = self.directory_model.index(folder.as_posix())
        if not index.isValid():
            self.selectionModel().clear()
            return

        branch = [index]
        while branch[-1].parent().isValid():
            branch.append(branch[-1].parent())
        for ancestor in reversed(branch):
            self.expand(ancestor)
        self.setCurrentIndex(index)
        self.scrollTo(index)
