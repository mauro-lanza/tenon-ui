import gc
import os
import sys

import pytest
from PySide6.QtCore import QProcess

from tenon_ui import app as tray_app
from tenon_ui import pages

KEPT: list = []


def keeping(init):
    def wrapper(self, *args, **kwargs):
        KEPT.append(self)
        init(self, *args, **kwargs)
    return wrapper


def pytest_configure(config):
    """PySide crashes when connected Qt objects are destroyed in arbitrary order (refcount or GC), so none are."""
    gc.disable()
    for cls in (tray_app.TrayApp, tray_app.OrphansWindow, tray_app.SettingsWindow, tray_app.LogWindow,
                pages.CliRunner, pages.CapabilitiesPage, pages.LayersPage, pages.QuestionsPage, pages.AddLayerDialog):
        cls.__init__ = keeping(cls.__init__)


def pytest_sessionfinish(session, exitstatus):
    session.config.tenon_exit = int(exitstatus)


def pytest_unconfigure(config):
    """Interpreter teardown would destroy the kept objects in arbitrary order; skip it."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(getattr(config, "tenon_exit", 0))


@pytest.fixture
def cli():
    """Stands in for CliRunner: records each call; `finish(n, code, out, err)` answers the n-th."""

    class FakeCli:
        def __init__(self):
            self.calls = []

        def run(self, args, on_done, owner):
            self.calls.append((args, on_done))

        def finish(self, n, code, out="", err=""):
            self.calls[n][1](pages.CliResult(code, out, err))

    return FakeCli()


@pytest.fixture(autouse=True)
def no_real_processes(monkeypatch):
    monkeypatch.setattr(QProcess, "start", lambda *args, **kwargs: None)
