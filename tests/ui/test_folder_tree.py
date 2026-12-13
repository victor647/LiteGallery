from __future__ import annotations

import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QSplitter

from photo_manager import ui
from photo_manager.folder_tree import FolderTree


def test_folder_tree_loads_directories_and_navigates_only_on_activation(
    app: QApplication,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "photos"
    child = folder / "holiday"
    child.mkdir(parents=True)
    (folder / "notes.txt").touch()
    tree = FolderTree()
    model = tree.directory_model
    requested: list[Path] = []
    tree.folderRequested.connect(requested.append)
    tree.resize(480, 420)
    tree.show()
    try:
        tree.reveal(folder)
        root_index = tree.currentIndex()
        assert Path(model.filePath(root_index)) == folder
        assert tree.isExpanded(root_index.parent())
        assert tree.isExpanded(root_index)
        deadline = time.monotonic() + 5
        while model.canFetchMore(root_index) or model.rowCount(root_index) == 0:
            if time.monotonic() >= deadline:
                break
            QTest.qWait(10)
        assert model.rowCount(root_index) == 1
        child_index = model.index(0, 0, root_index)
        assert Path(model.filePath(child_index)) == child
        assert requested == []

        tree.scrollTo(child_index)
        QTest.mouseClick(
            tree.viewport(),
            Qt.MouseButton.LeftButton,
            pos=tree.visualRect(child_index).center(),
        )
        assert requested[-1] == child
        requested.clear()

        # The disclosure arrow collapses the branch without opening the folder.
        rect = tree.visualRect(root_index)
        arrow = QPoint(rect.left() - tree.indentation() // 2, rect.center().y())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=arrow)
        assert not tree.isExpanded(root_index)
        assert requested == []

        tree.setCurrentIndex(root_index)
        QTest.keyClick(tree, Qt.Key.Key_Return)
        assert requested == [folder]
    finally:
        tree.close()


def test_main_window_keeps_tree_and_gallery_in_sync(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "library"
    first, second = root / "first", root / "second"
    first.mkdir(parents=True)
    second.mkdir()
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue("last_folder", str(first))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui, "QSettings", lambda *_args: settings)
    scanned: list[Path] = []
    prompted: list[Path] = []
    monkeypatch.setattr(
        ui.MainWindow, "scan_folder", lambda self: scanned.append(self.current_root)
    )
    monkeypatch.setattr(
        ui.MainWindow,
        "prompt_pending_delete_on_leave",
        lambda self: prompted.append(self.current_root),
    )

    def assert_location(expected: Path) -> None:
        assert window.current_root == expected
        assert Path(window.folder.text()) == expected
        tree = window.folder_tree
        assert Path(tree.directory_model.filePath(tree.currentIndex())) == expected

    window = ui.MainWindow()
    window.show()
    try:
        assert_location(first)
        tree = window.folder_tree
        tree.folderRequested.emit(second)
        assert_location(second)
        tree.folderRequested.emit(second)  # Re-selecting doesn't restart the scan.
        window.go_parent()
        assert_location(root)

        # The gallery's folder card and the address bar use the same navigation.
        proxy = window.current_proxy("retained")
        window.activate_entry(proxy.index(0, 0), "retained")
        assert_location(first)
        window.folder.setText(str(second))
        window.navigate_from_address()
        assert_location(second)
        assert scanned == [first, second, root, first, second]
        assert prompted == [first, second, root, first]

        splitter = window.folder_panel.parentWidget()
        assert isinstance(splitter, QSplitter)
        assert splitter.widget(0) is window.folder_panel
        assert splitter.widget(1) is window.content_splitter
        app.processEvents()
        sidebar_width = splitter.sizes()[0]
        window.set_preview_mode("side")
        app.processEvents()
        assert splitter.sizes()[0] == sidebar_width

        view_menu = window.menuBar().actions()[0].menu()
        toggle = next(
            action
            for action in view_menu.actions()
            if action.text() == "显示文件管理器"
        )
        toggle.trigger()
        assert window.folder_panel.isHidden()
        toggle.trigger()
        assert window.folder_panel.isVisible()
        assert_location(second)
    finally:
        window.close()


def test_open_folder_displays_direct_total_until_sidebar_button_is_clicked(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "library"
    subfolder = root / "subfolder"
    subfolder.mkdir(parents=True)
    (root / "photo.jpg").write_bytes(b"123")
    (root / "notes.txt").write_bytes(b"ab")
    (subfolder / "notes.txt").write_bytes(b"45678")
    empty = tmp_path / "empty"
    empty.mkdir()
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(ui, "QSettings", lambda *_args: settings)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(ui.MainWindow, "schedule_visible_thumbnails", lambda *_: None)
    monkeypatch.setattr(
        ui.MainWindow, "start_background_worker", lambda _, worker: worker.run()
    )

    window = ui.MainWindow()
    window.show()
    try:
        label = window.folder_total_size_label
        panel = window.content_splitter.widget(0)
        assert label.parentWidget() is panel
        button = next(
            button
            for button in window.folder_panel.findChildren(QPushButton)
            if button.text() == "统计数量与大小"
        )
        assert all(b.text() != button.text() for b in panel.findChildren(QPushButton))
        assert not button.isEnabled()

        window.navigate_to(root)
        assert label.isVisible()
        assert label.text() == "文件总大小（不包含子文件夹）：5 B"
        assert not window.current_folder_stats
        assert button.isEnabled()
        button.click()
        assert label.isVisible()
        assert label.text() == "文件总大小（含子文件夹）：10 B"
        assert subfolder.resolve() in window.current_folder_stats
        window.search.setText("not found")
        assert label.text() == "文件总大小（含子文件夹）：10 B"

        window.navigate_to(empty)
        assert label.isVisible()
        assert label.text() == "文件总大小：0 B"
        button.click()
        assert label.text() == "文件总大小：0 B"
        window.navigate_to(root)
        assert label.text() == "文件总大小（不包含子文件夹）：5 B"
        assert subfolder.resolve() in window.current_folder_stats
        app.processEvents()
    finally:
        window.close()
