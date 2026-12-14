import gc
import os
import subprocess
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import pytest
from PySide6.QtCore import QObject, QProcess
from PySide6.QtWidgets import QApplication

from tenon_ui import app as tray_app
from tenon_ui import pages, process, welcome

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
                process.CliRunner, process.Stream, pages.CapabilitiesPage, pages.LayersPage, pages.QuestionsPage,
                pages.AddLayerDialog, pages.ExplainDialog, welcome.WelcomeWindow):
        cls.__init__ = keeping(cls.__init__)


def pytest_sessionfinish(session, exitstatus):
    session.config.tenon_exit = int(exitstatus)


def pytest_unconfigure(config):
    """Interpreter teardown would destroy the kept objects in arbitrary order; skip it."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(getattr(config, "tenon_exit", 0))


class FakeStream:
    def __init__(self, args, on_line, on_done, stdin, env, events):
        self.args, self.on_line, self.on_done = args, on_line, on_done
        self.stdin, self.env, self.events = stdin, env, events
        self.running, self.cancelled = True, False

    def cancel(self):
        self.cancelled = True

    def finish(self, code, err=""):
        self.running = False
        self.on_done(process.StreamEnd(code, err, None, self.cancelled))


class FakeCli:
    """Stands in for CliRunner: `run` calls are recorded as (args, on_done) and answered with `finish`; `stream`
    calls are FakeStreams."""

    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.stdins = []
        self.streams = []

    def run(self, args, on_done, owner, timeout_ms, stdin=None):
        self.calls.append((args, on_done))
        self.timeouts.append(timeout_ms)
        self.stdins.append(stdin)

    def finish(self, n, code, out="", err=""):
        self.calls[n][1](process.CliResult(code, out, err))

    def stream(self, args, owner, on_line, on_done, stdin=None, env=None, env_remove=(), events=None):
        self.streams.append(FakeStream(args, on_line, on_done, stdin, env, events))
        return self.streams[-1]


@pytest.fixture
def cli():
    return FakeCli()


@pytest.fixture(scope="session")
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def owner(qt):
    """Callbacks are tied to their owner's life, so a test holds it for as long as it expects them."""
    return QObject()


@pytest.fixture
def tray(qt, cli):
    return tray_app.TrayApp(qt, cli)


@pytest.fixture(autouse=True)
def hermetic(request, monkeypatch, tmp_path, tmp_path_factory):
    """A test may start only programs under pytest's temp dir (its own scripts) and reads no real tenon state.

    The contract tests run the real engine against a scratch HOME, so they opt out with `allow_real_processes`.
    """
    for name in ("STATE_DIR", "LOG_DIR"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setattr(tray_app, name, directory)
    if request.node.get_closest_marker("allow_real_processes"):
        return
    scratch = tmp_path_factory.getbasetemp().resolve()

    def check(program):
        if not Path(os.fsdecode(program)).resolve().is_relative_to(scratch):
            raise AssertionError(f"a test started a real process: {program!r}")

    real_start, real_popen_init = QProcess.start, subprocess.Popen.__init__

    def start(self, program, arguments=None, *rest):
        check(program)
        return real_start(self, program, arguments or [], *rest)

    def popen_init(self, args, *rest, **kwargs):
        check(args if isinstance(args, (str, bytes, os.PathLike)) else args[0])
        return real_popen_init(self, args, *rest, **kwargs)

    def guarded_static(real):
        def call(program, *rest):
            check(program)
            return real(program, *rest)
        return staticmethod(call)

    monkeypatch.setattr(QProcess, "start", start)
    monkeypatch.setattr(subprocess.Popen, "__init__", popen_init)
    monkeypatch.setattr(QProcess, "startDetached", guarded_static(QProcess.startDetached))
    monkeypatch.setattr(QProcess, "execute", guarded_static(QProcess.execute))
