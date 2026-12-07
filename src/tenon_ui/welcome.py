"""The first-run welcome window, shown by the bundle when the `tenon` command is not installed yet.

One window carries the whole first run: the admin password, `bootstrap.sh --events`, the setup pages, the first
`tenon apply`. It decides nothing about installing or configuring: bootstrap and the CLI do, this drives them and
shows what they report.
"""

import os
import shutil
import tempfile
from collections import deque
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QStackedWidget, QTabWidget, QVBoxLayout,
                               QWidget)

from tenon_ui.pages import CapabilitiesPage, LayersPage, QuestionsPage, show_failure
from tenon_ui.process import READ_TIMEOUT_MS, WRITE_TIMEOUT_MS, CliResult, CliRunner, Events, Stream, StreamEnd
from tenon_ui.state import (EXIT_BAD_PASSWORD, View, build_view, failure_message, parse_presets, parse_report,
                            preset_args)

# Documented bootstrap step ids in run order (tenon/docs/architecture.md, "Bootstrap events"); an unknown id is listed as is.
STEPS = (("sudo", "Administrator access"), ("clt", "Command Line Tools"), ("homebrew", "Homebrew"),
         ("prereqs", "Prerequisites"), ("github", "GitHub sign-in"), ("engine", "tenon engine"),
         ("runtime", "Python runtime"), ("collections", "Ansible collections"), ("cli", "tenon command"))
STEP_LABELS = dict(STEPS)
STEP_MARKS = {"start": "\u2026", "ok": "\u2713", "skip": "\u2013", "fail": "\u2717"}
PENDING_MARK = "\u25cb"
SUDO_CHECK_ARGS = ["-S", "-k", "-p", "", "true"]  # the engine's own password check
WRONG_PASSWORD = "That password was not accepted. Try again."
NOT_ADMIN = "This account is not an administrator. Ask IT to make it one, or to install Homebrew via MDM."
GITHUB_HOST = "github.com"
GITHUB_DEVICE_PAGE = "https://github.com/login/device"
# What would redirect the clone or the code bootstrap runs while it holds the admin password; README says why the rest stays.
BOOTSTRAP_ENV_REMOVE = ("BOOTSTRAP_OWNER", "BOOTSTRAP_BRANCH", "TENON_BOOTSTRAP_LIB", "BASH_ENV", "ENV", "SHELLOPTS",
                        "BASHOPTS")
BOOTSTRAP_ENV_REMOVE_PREFIXES = ("HOMEBREW_", "GIT_", "DYLD_", "BASH_FUNC_")
LOG_TAIL_LINES = 20
APPLY_LOG_LINES = 2_000
APPLY_POLL_MS = 1_000
PASSWORD, INSTALL, SETUP, APPLY = range(4)


def is_github_url(url: str) -> bool:
    """Only the GitHub device page is opened for the user; anything else the code shows alone."""
    parsed = QUrl(url)
    return parsed.isValid() and parsed.scheme() == "https" and parsed.host() == GITHUB_HOST and not parsed.userInfo()


def not_in_sudoers(err: str) -> bool:
    lowered = err.lower()
    return "sudoers" in lowered or "may not run sudo" in lowered


def inherited_redirects() -> list[str]:
    return [key for key in os.environ if key in BOOTSTRAP_ENV_REMOVE or key.startswith(BOOTSTRAP_ENV_REMOVE_PREFIXES)]


class PasswordPage(QWidget):
    submitted = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        intro = QLabel(
            "Tenon sets this Mac up from your layers: it installs Homebrew and the tenon command, signs in to GitHub, "
            "then applies your configuration.\n\nIt needs your macOS administrator password to install the "
            "prerequisites. The password stays in memory, is never written to disk, and is dropped as soon as the "
            "installation is done.")
        intro.setWordWrap(True)
        self.field = QLineEdit(echoMode=QLineEdit.EchoMode.Password, placeholderText="Administrator password")
        self.field.returnPressed.connect(self.submit)
        self.button = QPushButton("Continue")
        self.button.clicked.connect(self.submit)
        self.error = QLabel()
        layout = QVBoxLayout(self)
        for part in (intro, self.field, self.error, self.button):
            layout.addWidget(part)
        layout.addStretch()

    def submit(self) -> None:
        if not self.field.text():
            self.error.setText("Enter your password.")
            return
        self.error.clear()
        self.set_busy(True)
        self.submitted.emit(self.field.text())

    def set_busy(self, busy: bool) -> None:
        self.field.setEnabled(not busy)
        self.button.setEnabled(not busy)

    def reject(self, message: str) -> None:
        self.field.clear()
        self.set_busy(False)
        self.error.setText(message)
        self.field.setFocus()


class InstallPage(QWidget):
    cancel_clicked = Signal()
    retry_clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.checklist = QListWidget()
        self.items: dict[str, QListWidgetItem] = {}
        self.code = QLabel()
        big = QFont()
        big.setPointSize(32)
        big.setBold(True)
        self.code.setFont(big)
        self.copy_button = QPushButton("Copy code")
        self.copy_button.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.code.text()))
        self.waiting = QLabel()
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.log = QPlainTextEdit(readOnly=True)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel_clicked)
        self.retry_button = QPushButton("Retry")
        self.retry_button.clicked.connect(self.retry_clicked)
        self.code_widgets = (self.code, self.copy_button, self.waiting)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.cancel_button)
        row.addWidget(self.retry_button)
        layout = QVBoxLayout(self)
        for part in (self.checklist, *self.code_widgets, self.message, self.log):
            layout.addWidget(part)
        layout.addLayout(row)
        self.reset()

    def reset(self) -> None:
        self.checklist.clear()
        self.items = {}
        for step_id, _ in STEPS:
            self.mark(step_id, None)
        self.hide_code()
        self.message.clear()
        self.log.clear()
        self.log.hide()
        self.retry_button.hide()
        self.cancel_button.show()

    def mark(self, step_id: str, status: str | None) -> None:
        item = self.items.get(step_id)
        if item is None:
            item = self.items[step_id] = QListWidgetItem()
            self.checklist.addItem(item)
        item.setText(f"{STEP_MARKS.get(status, PENDING_MARK)}  {STEP_LABELS.get(step_id, step_id)}")

    def show_code(self, code: str, opened: bool) -> None:
        self.code.setText(code)
        self.waiting.setText("Approve the sign-in in your browser with this code. Waiting\u2026" if opened else
                             f"Open {GITHUB_DEVICE_PAGE} in your browser, enter this code and approve. Waiting\u2026")
        for widget in self.code_widgets:
            widget.show()

    def hide_code(self) -> None:
        for widget in self.code_widgets:
            widget.hide()

    def show_problem(self, message: str, tail: list[str]) -> None:
        self.hide_code()
        self.message.setText(message)
        self.log.setPlainText("\n".join(tail))
        self.log.setVisible(bool(tail))
        self.cancel_button.hide()
        self.retry_button.show()


class SetupPage(QWidget):
    """The S5 pages, plus a preset prefill; Continue needs at least one layer."""

    continue_clicked = Signal()

    def __init__(self, cli: CliRunner, apply_now: Callable[[], None]) -> None:
        super().__init__()
        self.cli = cli
        self.layers = LayersPage(cli)
        self.questions = QuestionsPage(cli)
        self.capabilities = CapabilitiesPage(cli, apply_now)
        self.presets = QComboBox()
        self.preset_button = QPushButton("Use preset")
        self.preset_button.clicked.connect(self.use_preset)
        self.continue_button = QPushButton("Continue")
        self.continue_button.clicked.connect(self.continue_clicked)
        self.layers.loaded.connect(lambda: self.continue_button.setEnabled(bool(self.layers.layers)))
        self.layers.changed.connect(self.load_dependents)
        tabs = QTabWidget()
        for page, title in ((self.layers, "Layers"), (self.questions, "Questions"), (self.capabilities, "Capabilities")):
            tabs.addTab(page, title)
        intro = QLabel("Add your layers, then review the answers and capabilities. A preset fills them in for you.")
        intro.setWordWrap(True)
        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Preset"))
        preset_row.addWidget(self.presets, 1)
        preset_row.addWidget(self.preset_button)
        bottom = QHBoxLayout()
        bottom.addStretch()
        bottom.addWidget(self.continue_button)
        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addLayout(preset_row)
        layout.addWidget(tabs)
        layout.addLayout(bottom)
        self.continue_button.setEnabled(False)
        self.preset_button.setEnabled(False)

    def load(self) -> None:
        self.layers.load()
        self.load_dependents()

    def load_dependents(self) -> None:
        self.questions.load()
        self.capabilities.load()
        self.cli.run(["presets", "--json"], self.on_presets, self, READ_TIMEOUT_MS)

    def on_presets(self, result: CliResult) -> None:
        presets = parse_presets(result.out) if result.code == 0 else None
        self.presets.clear()
        for preset in presets or []:
            self.presets.addItem(preset.desc or preset.id, preset.id)
        self.preset_button.setEnabled(bool(presets))

    def use_preset(self) -> None:
        self.preset_button.setEnabled(False)
        self.cli.run(preset_args(self.presets.currentData()), self.on_preset_used, self, WRITE_TIMEOUT_MS)

    def on_preset_used(self, result: CliResult) -> None:
        self.preset_button.setEnabled(True)
        if result.code != 0:
            show_failure(self, result)
            return
        self.questions.load()
        self.capabilities.load()


class ApplyPage(QWidget):
    retry_clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.headline = QLabel("Starting\u2026")
        self.detail = QLabel()
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(APPLY_LOG_LINES)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.retry_button = QPushButton("Retry")
        self.retry_button.clicked.connect(self.retry_clicked)
        layout = QVBoxLayout(self)
        for part in (self.headline, self.detail, self.bar, self.log, self.message, self.retry_button):
            layout.addWidget(part)
        self.reset()

    def reset(self) -> None:
        self.message.clear()
        self.retry_button.hide()
        self.log.clear()
        self.show_view(None)

    def show_view(self, view: View | None) -> None:
        self.headline.setText(view.headline if view else "Starting\u2026")
        self.detail.setText(view.detail if view else "")
        if view is not None and view.percent is not None:
            self.bar.setRange(0, 100)
            self.bar.setValue(view.percent)
        else:
            self.bar.setRange(0, 0)

    def show_problem(self, text: str) -> None:
        self.message.setText(text)
        self.bar.setRange(0, 1)
        self.retry_button.show()


class WelcomeWindow(QWidget):
    """`resources` holds the bundled bootstrap.sh and askpass; `sudo` runs the password check, `cli` the tenon CLI;
    `on_finished` runs once the first apply has succeeded."""

    def __init__(self, resources: Path, cli: CliRunner, sudo: CliRunner, on_finished: Callable[[], None]) -> None:
        super().__init__()
        self.setWindowTitle("Welcome to Tenon")
        self.resize(780, 600)
        self.bootstrap = CliRunner(resources / "bootstrap.sh")
        self.askpass = resources / "askpass"
        self.cli, self.sudo, self.on_finished = cli, sudo, on_finished
        self.password: str | None = None
        self.install_stream: Stream | None = None
        self.apply_stream: Stream | None = None
        self.events_dir: Path | None = None
        self.tail: deque[str] = deque(maxlen=LOG_TAIL_LINES)

        self.password_page = PasswordPage()
        self.install_page = InstallPage()
        self.setup_page = SetupPage(cli, self.start_apply)
        self.apply_page = ApplyPage()
        self.stack = QStackedWidget()
        for page in (self.password_page, self.install_page, self.setup_page, self.apply_page):
            self.stack.addWidget(page)
        layout = QVBoxLayout(self)
        layout.addWidget(self.stack)

        self.password_page.submitted.connect(self.check_password)
        self.install_page.cancel_clicked.connect(self.cancel_install)
        self.install_page.retry_clicked.connect(self.start_install)
        self.setup_page.continue_clicked.connect(self.start_apply)
        self.apply_page.retry_clicked.connect(self.start_apply)
        self.poll = QTimer(self, interval=APPLY_POLL_MS)
        self.poll.timeout.connect(self.poll_status)
        self.polling = False

    def check_password(self, password: str) -> None:
        self.password = password
        self.sudo.run(SUDO_CHECK_ARGS, self.on_password_checked, self, READ_TIMEOUT_MS,
                      stdin=password.encode() + b"\n")

    def on_password_checked(self, result: CliResult) -> None:
        if result.code == 0:
            self.start_install()
            return
        self.password = None
        if not_in_sudoers(result.err):
            self.password_page.reject(NOT_ADMIN)
            return
        self.password_page.reject(WRONG_PASSWORD if result.code > 0 else failure_message(result.code, result.err))

    def start_install(self) -> None:
        self.cleanup_events()
        self.events_dir = Path(tempfile.mkdtemp(prefix="tenon-events-"))  # mode 0700
        self.tail.clear()
        self.install_page.reset()
        self.stack.setCurrentIndex(INSTALL)
        events = Events(self.events_dir / "events.jsonl", self.on_event)
        self.install_stream = self.bootstrap.stream(
            ["--events", str(events.path)], self, self.tail.append, self.on_install_ended,
            env={"SUDO_ASKPASS": str(self.askpass), "TENON_SUDO_PASSWORD": self.password or ""},
            env_remove=inherited_redirects(), events=events)

    def cancel_install(self) -> None:
        if self.install_stream is not None:
            self.install_stream.cancel()

    def on_event(self, event: dict) -> None:
        kind, step_id, status = event.get("type"), event.get("id"), event.get("status")
        if kind == "step" and isinstance(step_id, str):
            self.install_page.mark(step_id, status)
            if step_id == "github" and status != "start":
                self.install_page.hide_code()
        elif kind == "needs-user" and event.get("kind") == "gh-device-code":
            url = str(event.get("url", ""))
            opened = is_github_url(url)
            if opened:
                QDesktopServices.openUrl(QUrl(url))
            self.install_page.show_code(str(event.get("code", "")), opened)

    def on_install_ended(self, end: StreamEnd) -> None:
        self.cleanup_events()
        if end.cancelled:
            self.install_page.show_problem("The installation was cancelled.", list(self.tail))
        elif end.code == EXIT_BAD_PASSWORD:
            self.password = None
            self.password_page.reject(WRONG_PASSWORD)
            self.stack.setCurrentIndex(PASSWORD)
        elif end.code == 0:
            self.password = None
            self.show_setup()
        else:
            message = end.event.get("message") if end.event else None
            self.install_page.show_problem(str(message or failure_message(end.code, end.err)), list(self.tail))

    def show_setup(self) -> None:
        self.stack.setCurrentIndex(SETUP)
        self.setup_page.load()

    def start_apply(self) -> None:
        self.apply_page.reset()
        self.stack.setCurrentIndex(APPLY)
        self.poll.start()
        self.apply_stream = self.cli.stream(["apply"], self, self.apply_page.log.appendPlainText, self.on_apply_ended)

    def poll_status(self) -> None:
        if not self.polling:
            self.polling = True
            self.cli.run(["status", "--json"], self.on_status, self, READ_TIMEOUT_MS)

    def on_status(self, result: CliResult) -> None:
        self.polling = False
        report = parse_report(result.out) if result.code == 0 else None
        if report is not None and self.apply_stream is not None and self.apply_stream.running:
            self.apply_page.show_view(build_view(report, [], None))

    def on_apply_ended(self, end: StreamEnd) -> None:
        self.poll.stop()
        if end.code == 0:
            self.on_finished()
        else:
            self.apply_page.show_problem(failure_message(end.code, end.err))

    def cleanup_events(self) -> None:
        if self.events_dir is not None:
            shutil.rmtree(self.events_dir, ignore_errors=True)
            self.events_dir = None

    def closeEvent(self, event) -> None:
        running = [s for s in (self.install_stream, self.apply_stream) if s is not None and s.running]
        if running:
            question = QMessageBox.question(self, "Tenon", "A run is in progress. Cancel it and close the window?")
            if question != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            for stream in running:
                stream.cancel()
        self.password = None
        self.cleanup_events()
        event.accept()
