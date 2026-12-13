"""Shared test setup.

Qt must be put in offscreen mode before PySide6 is imported, so this module
sets the environment variable at import time and exposes one session-wide
``app`` fixture instead of repeating it in every test module.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


@pytest.fixture(scope="session")
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])
