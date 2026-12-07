"""The tray icon: shows tenon's state and starts check/apply runs."""

import ctypes
import ctypes.util
import hashlib
import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

from PySide6.QtCore import QFileSystemWatcher, QPointF, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QFontDatabase, QGuiApplication, QIcon,
                           QPainter, QPainterPath, QPen, QPixmap, QTextCursor)
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
                               QPlainTextEdit, QPushButton, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QTabWidget,
                               QVBoxLayout, QWidget)

from tenon_ui.pages import CapabilitiesPage, LayersPage, QuestionsPage, read_failure, show_failure
from tenon_ui.process import READ_TIMEOUT_MS, WRITE_TIMEOUT_MS, CliResult, CliRunner, Stream, StreamEnd
from tenon_ui.state import (CLI, LOG_DIR, STATE_DIR, Health, Orphan, View, forget_args, latest_log, load_view,
                            needs_force, needs_password, next_log_chunk, orphan_count, parse_orphans, parse_report,
                            parse_results, parse_version, password_outcome, remove_args, status_problem)
from tenon_ui.welcome import WelcomeWindow

AGENT_LABEL = "com.tenon.ui"  # the label of the layer's agent in vars/Darwin.yml; tests/test_layer.py keeps them equal
SUDO = Path("/usr/bin/sudo")
LOG_MAX_LINES = 20_000
DEBOUNCE_MS = 500
FALLBACK_MS = 60_000
# macOS QFileSystemWatcher misses appends, so a run is followed by polling the files; status (~80 ms spawn) only every few ticks.
POLL_MS = 1_000
STATUS_EVERY_TICKS = 3
SPIN_DEGREES = 30
PACKAGE_DIR = Path(__file__).parent
UPGRADE_WARNING = ("Upgrade packages with Homebrew. Casks may quit and replace running apps, "
                   "and some steps need your admin password.")
ICON_SIZE = 22
FAILED_COLOR = "#e5484d"
RUN_HEALTH = (Health.RUNNING, Health.STALLED)
GLYPHS = {Health.UNKNOWN: "?", Health.FAILED: "!", Health.DRIFT: "~", Health.STALE: "z", Health.STALLED: "\u2026"}


@dataclass(frozen=True)
class IconSpec:
    color: str
    mask: bool  # macOS template image: the menu bar tints it for light/dark


def icon_spec(health: Health, mac: bool, dark: bool) -> IconSpec:
    """Failed stays red and non-template on both platforms: a tinted-gray failure is too easy to miss."""
    if health is Health.FAILED:
        return IconSpec(FAILED_COLOR, False)
    if mac:
        return IconSpec("#000000", True)
    return IconSpec("#fcfcfc" if dark else "#232629", False)


def make_icon(health: Health, percent: int | None, spec: IconSpec, ratio: float, spin: int = 0) -> QIcon:
    """State is encoded by shape (ring + check / progress arc / filled '!' / glyphs), not by colour.

    Without a percent the arc is a quarter that `spin` rotates."""
    pixmap = QPixmap(round(ICON_SIZE * ratio), round(ICON_SIZE * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    color = QColor(spec.color)
    pen = QPen(color, 2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    ring = QRectF(3, 3, ICON_SIZE - 6, ICON_SIZE - 6)
    if health is Health.FAILED:
        painter.setBrush(color)
        painter.drawEllipse(ring)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    elif health is Health.RUNNING:
        track = QColor(color)
        track.setAlphaF(0.35)
        painter.setPen(QPen(track, 2))
        painter.drawEllipse(ring)
        painter.setPen(pen)
        sweep = 360 * (percent if percent is not None else 25) // 100
        painter.drawArc(ring, (90 - spin) * 16, -sweep * 16)
    else:
        painter.drawEllipse(ring)
    if health is Health.OK:
        check = QPainterPath(QPointF(7, 11.5))
        check.lineTo(10, 14.5)
        check.lineTo(15, 8)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(check)
    elif health is not Health.RUNNING:
        font = QFont()
        font.setBold(True)
        font.setPixelSize(13)
        painter.setFont(font)
        painter.drawText(QRectF(0, 0, ICON_SIZE, ICON_SIZE), Qt.AlignmentFlag.AlignCenter, GLYPHS[health])
    painter.end()
    icon = QIcon(pixmap)
    icon.setIsMask(spec.mask)
    return icon


def _ns_app_send(selector: bytes, arg: int) -> None:
    """Calls a one-argument selector on NSApplication.sharedApplication through the Objective-C runtime; no pyobjc needed."""
    objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.restype = ctypes.c_void_p
    get = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    send = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
    ns_app = get(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
    send(ns_app, objc.sel_registerName(selector), arg)


def hide_dock_icon() -> None:
    _ns_app_send(b"setActivationPolicy:", 1)  # NSApplicationActivationPolicyAccessory


def activate_app() -> None:
    """An accessory app is never frontmost on its own; without this its windows open behind others."""
    _ns_app_send(b"activateIgnoringOtherApps:", 1)


class LogWindow(QPlainTextEdit):
    """Streams the newest run log: the current run while one is in progress, the last run otherwise."""

    def __init__(self) -> None:
        super().__init__()
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setMaximumBlockCount(LOG_MAX_LINES)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.resize(900, 600)
        self.log: Path | None = None
        self.current: Path | None = None
        self.offset = 0
        self.watcher = QFileSystemWatcher()
        self.watcher.directoryChanged.connect(self.refresh)
        self.watcher.fileChanged.connect(self.refresh)

    def present(self) -> None:
        self.refresh()
        activate_window(self)

    def refresh(self) -> None:
        # Watches drop when a file is replaced or a directory is created late, so re-add each time.
        wanted = [str(p) for p in (LOG_DIR, self.log) if p and p.exists()]
        missing = [p for p in wanted if p not in self.watcher.files() + self.watcher.directories()]
        if missing:
            self.watcher.addPaths(missing)
        self.log, self.offset, text, replaced = next_log_chunk(LOG_DIR, self.log, self.offset, self.current)
        self.setWindowTitle(f"tenon log: {self.log.name}" if self.log else "tenon log")
        if replaced:
            self.clear()
        if not text:
            return
        bar = self.verticalScrollBar()
        at_bottom = replaced or bar.value() >= bar.maximum()
        position = bar.value()
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        bar.setValue(bar.maximum() if at_bottom else position)


def open_file(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def discard(_line: str) -> None:
    """Run output reaches the user through the log file, not the stream."""


def sudo_is_passwordless() -> bool:
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


def ask_password() -> str | None:
    """None when cancelled; an empty string means skip the steps that need root."""
    text, ok = QInputDialog.getText(None, "tenon", "Admin password (leave empty to skip steps that need it):",
                                    QLineEdit.EchoMode.Password)
    return text if ok else None


def activate_window(window: QWidget) -> None:
    window.show()
    window.raise_()
    window.activateWindow()
    if sys.platform == "darwin":
        activate_app()


class SettingsWindow(QWidget):
    """Capabilities, layers and questions pages over one CLI runner, plus the engine version."""

    def __init__(self, apply_now, runner: CliRunner) -> None:
        super().__init__()
        self.runner = runner
        self.setWindowTitle("tenon settings")
        self.resize(760, 560)
        self.capabilities = CapabilitiesPage(runner, apply_now)
        self.layers = LayersPage(runner)
        self.questions = QuestionsPage(runner)
        self.pages = (self.capabilities, self.layers, self.questions)
        self.layers.changed.connect(self.capabilities.load)
        self.layers.changed.connect(self.questions.load)
        tabs = QTabWidget()
        for page, title in zip(self.pages, ("Capabilities", "Layers", "Questions")):
            tabs.addTab(page, title)
        self.version = QLabel()
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(self.version)

    def present(self) -> None:
        for page in self.pages:
            page.load()
        self.runner.run(["version", "--json"], self.on_version, self, READ_TIMEOUT_MS)
        activate_window(self)

    def on_version(self, result: CliResult) -> None:
        version = parse_version(result.out) if result.code == 0 else None
        self.version.setText(version.line if version else "")


class OrphansWindow(QWidget):
    """Lists what tenon no longer manages; the user removes (trash/uninstall) or forgets the ticked rows."""

    COLUMNS = ["", "Kind", "Item", "Layer / capability", "Reason"]

    def __init__(self, runner: CliRunner) -> None:
        super().__init__()
        self.runner = runner
        self.setWindowTitle("tenon clean up")
        self.resize(900, 480)
        self.orphans: list[Orphan] = []
        self.table = QTableWidget(columnCount=len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.status = QLabel("Loading\u2026")
        self.remove_button = QPushButton("Remove selected")
        self.remove_button.clicked.connect(self.remove)
        self.forget_button = QPushButton("Forget selected")
        self.forget_button.clicked.connect(self.forget)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.load)
        self.buttons = (self.refresh_button, self.forget_button, self.remove_button)
        note = QLabel("Remove moves files to ~/.local/share/tenon/backups/trash/ and uninstalls packages. "
                      "Forget only stops listing them.")
        row = QHBoxLayout()
        row.addWidget(note, 1)
        for button in self.buttons:
            row.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addWidget(self.status)
        layout.addLayout(row)

    def present(self) -> None:
        self.load()
        activate_window(self)

    def set_busy(self, busy: bool) -> None:
        for button in self.buttons:
            button.setEnabled(not busy)

    def load(self) -> None:
        self.set_busy(True)
        self.runner.run(["orphans", "--json"], self.on_loaded, self, READ_TIMEOUT_MS)

    def on_loaded(self, result: CliResult) -> None:
        self.set_busy(False)
        orphans = parse_orphans(result.out) if result.code == 0 else None
        problem = read_failure(result, orphans)
        if problem:
            self.status.setText(problem)
        else:
            self.show_orphans(orphans)

    def show_orphans(self, orphans: list[Orphan]) -> None:
        self.orphans = orphans
        self.table.setRowCount(len(orphans))
        for row, orphan in enumerate(orphans):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(Qt.CheckState.Checked if orphan.preselected else Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, check)
            cells = [orphan.kind, orphan.label, f"{orphan.layer} / {orphan.capability}", orphan.shown_reason]
            for column, text in enumerate(cells, start=1):
                self.table.setItem(row, column, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        self.status.setText(f"{len(orphans)} item(s)")

    def chosen(self) -> list[Orphan]:
        return [o for row, o in enumerate(self.orphans) if self.table.item(row, 0).checkState() is Qt.CheckState.Checked]

    def remove(self) -> None:
        chosen = self.chosen()
        if not chosen:
            return
        files = sum(not o.is_package for o in chosen)
        text = (f"Move {files} file(s) to ~/.local/share/tenon/backups/trash/ and uninstall "
                f"{len(chosen) - files} package(s)?")
        if needs_force(chosen):
            text += "\n\nThis includes files tenon cannot confirm are unchanged; they will be removed with --force."
        if QMessageBox.question(self, "tenon", text) == QMessageBox.StandardButton.Yes:
            self.start_remove(chosen)

    def start_remove(self, chosen: list[Orphan]) -> None:
        password = None
        if needs_password(chosen) and not sudo_is_passwordless():
            password = ask_password()
            if password is None:
                return
        lines: list[str] = []
        self.set_busy(True)
        self.runner.stream(
            remove_args(chosen, password is not None), self, lines.append,
            lambda end: self.on_removed(chosen, CliResult(end.code, "\n".join(lines), end.err)),
            stdin=None if password is None else password.encode() + b"\n")

    def forget(self) -> None:
        chosen = self.chosen()
        if chosen:
            self.set_busy(True)
            self.runner.run(forget_args(chosen), self.on_done, self, WRITE_TIMEOUT_MS)

    def on_removed(self, chosen: list[Orphan], result: CliResult) -> None:
        if password_outcome(result.code) == "retry":
            self.set_busy(False)
            box = QMessageBox(QMessageBox.Icon.Warning, "tenon", "Incorrect password. Nothing was removed.",
                              QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Cancel, self)
            if box.exec() == QMessageBox.StandardButton.Retry:
                self.start_remove(chosen)
            return
        self.on_done(result)

    def on_done(self, result: CliResult) -> None:
        self.set_busy(False)
        if password_outcome(result.code) == "busy":
            show_failure(self, result)
            return
        results = parse_results(result.out)
        if results is None:
            show_failure(self, result)
        else:
            labels = {o.id: o.label for o in self.orphans}
            lines = [f"{'OK' if ok else 'Failed'}: {labels.get(id_, id_)}{'' if ok or not message else f': {message}'}"
                     for id_, ok, message in results]
            box = QMessageBox.warning if any(not ok for _, ok, _ in results) else QMessageBox.information
            box(self, "tenon", "\n".join(lines))
        self.load()


def installed_version() -> str | None:
    """What a reinstall changes: the running bundle's CFBundleVersion when frozen, else a digest of the source files.

    None while a frozen bundle's Info.plist is unreadable, as when it is being replaced.
    """
    if getattr(sys, "frozen", False):
        plist = Path(sys.executable).parents[1] / "Info.plist"
        try:
            return str(plistlib.loads(plist.read_bytes())["CFBundleVersion"])
        except (OSError, KeyError, ValueError, ExpatError):
            return None
    signature = tuple((p.name, s.st_mtime_ns, s.st_size) for p in sorted(PACKAGE_DIR.glob("*.py")) for s in [p.stat()])
    return hashlib.sha256(repr(signature).encode()).hexdigest()


def restart() -> None:
    """Restart onto the new code. macOS: exit and let the KeepAlive agent relaunch, since an exec'd process loses its status item."""
    if sys.platform == "darwin":
        QApplication.quit()
        return
    os.execv(sys.executable, [sys.executable, *sys.argv])


def agent_loaded() -> bool:
    target = f"gui/{os.getuid()}/{AGENT_LABEL}"
    return subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0


def quit_app() -> None:
    """Quit; on macOS also unload the KeepAlive agent so launchd does not relaunch us."""
    if sys.platform == "darwin" and agent_loaded():
        # Detached: bootout terminates this process.
        subprocess.Popen(["launchctl", "bootout", f"gui/{os.getuid()}/{AGENT_LABEL}"], start_new_session=True)
        return
    QApplication.quit()


def hand_over_to_tray(window: QWidget, tray: TrayApp) -> None:
    """After the first apply: if it deployed the KeepAlive agent, launchd's instance is the tray and this one quits;
    otherwise this instance is the tray (it already runs one), so the window closes and the tray refreshes at once."""
    if sys.platform == "darwin" and agent_loaded():
        QApplication.quit()
    else:
        window.close()
        tray.refresh()


def first_run_window(frozen: bool, cli_path: Path, runner: CliRunner, tray: TrayApp) -> WelcomeWindow | None:
    """The welcome window, only for the bundle (frozen) while the tenon command is not installed."""
    if not frozen or cli_path.exists():
        return None
    resources = Path(sys.executable).parents[1] / "Resources"
    window = WelcomeWindow(resources, runner, CliRunner(SUDO), lambda: hand_over_to_tray(window, tray))
    return window


class TrayApp:
    def __init__(self, app: QApplication, cli: CliRunner) -> None:
        self.view: View | None = None
        self.health, self.percent = Health.UNKNOWN, None
        self.indeterminate = False
        self.spin = 0
        self.log_window: LogWindow | None = None
        self.settings_window: SettingsWindow | None = None
        self.orphans_window: OrphansWindow | None = None
        self.cli = cli
        self.active: Stream | None = None
        self.refreshing = False
        self.tray = QSystemTrayIcon()
        self.update_icon()
        QGuiApplication.styleHints().colorSchemeChanged.connect(self.update_icon)
        self.menu = QMenu()
        self.menu.aboutToShow.connect(self.on_menu_about_to_show)
        self.tray.setContextMenu(self.menu)

        self.debounce = QTimer(singleShot=True, interval=DEBOUNCE_MS)
        self.debounce.timeout.connect(self.refresh)
        self.fallback = QTimer(interval=FALLBACK_MS)
        self.fallback.timeout.connect(self.on_fallback)
        self.poll = QTimer(interval=POLL_MS)
        self.poll.timeout.connect(self.on_poll)
        self.report: dict | None = None
        self.ticks = 0
        self.watcher = QFileSystemWatcher()
        self.watcher.directoryChanged.connect(self.on_state_changed)
        self.watcher.fileChanged.connect(self.on_state_changed)
        self.watch_state()

        self.installed = installed_version()
        self.seen_report = False
        self.last_finished: str | None = None

        self.refresh()
        self.fallback.start()
        self.tray.show()
        app.aboutToQuit.connect(self.tray.hide)
        app.aboutToQuit.connect(self.cancel_active)

    def watch_state(self) -> None:
        # Files replaced atomically drop their watch, so re-add on every change.
        wanted = [STATE_DIR, *STATE_DIR.glob("*.json*")]
        missing = [str(p) for p in wanted if str(p) not in self.watcher.files() + self.watcher.directories()]
        if missing:
            self.watcher.addPaths(missing)

    def on_fallback(self) -> None:
        self.watch_state()  # the state dir may not have existed at start
        self.refresh()

    def update_icon(self, *_: object) -> None:
        dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        ratio = max(2.0, QGuiApplication.primaryScreen().devicePixelRatio())
        spec = icon_spec(self.health, sys.platform == "darwin", dark)
        self.tray.setIcon(make_icon(self.health, self.percent, spec, ratio, self.spin))

    def set_polling(self, running: bool) -> None:
        """The 1 s poll exists only while a run is in progress."""
        if running and not self.poll.isActive():
            self.ticks = 0
            self.poll.start()
        elif not running and self.poll.isActive():
            self.poll.stop()
            self.spin = 0

    def on_poll(self) -> None:
        self.ticks += 1
        if self.view is not None and self.view.indeterminate and self.view.health is Health.RUNNING:
            self.spin = (self.spin + SPIN_DEGREES) % 360
        self.show_view(load_view(self.report, STATE_DIR))
        if self.log_window is not None and self.log_window.isVisible():
            self.log_window.refresh()
        if self.ticks % STATUS_EVERY_TICKS == 0:
            self.refresh()

    def show_view(self, view: View) -> None:
        self.view = view
        self.health, self.percent, self.indeterminate = view.health, view.percent, view.indeterminate
        self.update_icon()
        self.tray.setToolTip(f"tenon: {view.headline}")
        if self.log_window is not None:
            self.log_window.current = view.current_log

    def show_settings(self) -> None:
        if self.settings_window is None:
            self.settings_window = SettingsWindow(self.start_apply, self.cli)
        self.settings_window.present()

    def show_orphans(self) -> None:
        if self.orphans_window is None:
            self.orphans_window = OrphansWindow(self.cli)
        self.orphans_window.present()

    def start_apply(self) -> None:
        """macOS applies need no password; Linux asks for one unless sudo is passwordless."""
        if sys.platform == "darwin" or sudo_is_passwordless():
            self.start_run(["apply"])
        else:
            self.run_with_password(["apply"])

    def start_upgrade(self) -> None:
        answer = QMessageBox.question(None, "Upgrade packages", UPGRADE_WARNING + "\n\nContinue?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        if sudo_is_passwordless():
            self.start_run(["upgrade", "--yes"])
        else:
            self.run_with_password(["upgrade", "--yes"])

    def start_run(self, args: list[str]) -> None:
        """Runs the CLI as our child so its exit code surfaces; Quit asks first and then cancels it."""
        self.active = self.cli.stream(args, self.tray, discard, self.on_run_finished)

    def on_run_finished(self, end: StreamEnd) -> None:
        self.refresh()
        if end.code != 0:
            show_failure(None, CliResult(end.code, "", end.err))

    def cancel_active(self) -> None:
        if self.active is not None:
            self.active.cancel()

    def request_quit(self) -> None:
        if self.active is not None and self.active.running:
            answer = QMessageBox.question(None, "tenon", "A run is in progress, quit anyway?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        quit_app()

    def run_with_password(self, args: list[str]) -> None:
        """Feeds the password to the CLI on stdin only; progress shows through the state files."""
        password = ask_password()
        if password is None:
            return
        self.active = self.cli.stream([*args, "--password-stdin"], self.tray, discard,
                                      lambda end: self.on_privileged_finished(args, end),
                                      stdin=password.encode() + b"\n")

    def on_privileged_finished(self, args: list[str], end: StreamEnd) -> None:
        if password_outcome(end.code) == "retry":
            box = QMessageBox(QMessageBox.Icon.Warning, "tenon", "Incorrect password. Nothing was run.",
                              QMessageBox.StandardButton.Retry | QMessageBox.StandardButton.Cancel)
            if box.exec() == QMessageBox.StandardButton.Retry:
                self.run_with_password(args)
        elif end.code != 0:
            show_failure(None, CliResult(end.code, "", end.err))

    def show_log(self) -> None:
        if self.log_window is None:
            self.log_window = LogWindow()
        self.log_window.present()

    def on_state_changed(self, _path: str) -> None:
        self.watch_state()
        if self.log_window is not None and self.log_window.isVisible():
            self.log_window.refresh()  # picks up a new run's log and re-adds lost watches
        self.debounce.start()

    def refresh(self) -> None:
        if self.refreshing:
            return
        self.refreshing = True
        self.cli.run(["status", "--json"], self.on_status, self.tray, READ_TIMEOUT_MS)

    def on_status(self, result: CliResult) -> None:
        self.refreshing = False
        ok = result.code == 0
        self.apply_report(parse_report(result.out) if ok else None, "" if ok else status_problem(result.code, result.err))

    def apply_report(self, report: dict | None, problem: str = "") -> None:
        previous = self.view
        self.report = report
        self.show_view(load_view(report, STATE_DIR, problem))
        view = self.view
        finished = ((report or {}).get("last_run") or {}).get("finished")
        run_completed = report is not None and self.seen_report and finished != self.last_finished
        if report is not None:
            self.seen_report, self.last_finished = True, finished
        self.set_polling(view.health in RUN_HEALTH)
        if previous and previous.health in RUN_HEALTH and view.health not in RUN_HEALTH:
            failed = view.health is Health.FAILED
            self.tray.showMessage("tenon", view.last_run or view.headline,
                                  QSystemTrayIcon.MessageIcon.Critical if failed
                                  else QSystemTrayIcon.MessageIcon.Information)
        if (run_completed or getattr(sys, "frozen", False)) and installed_version() not in (None, self.installed):
            self.tray.hide()
            restart()

    def on_menu_about_to_show(self) -> None:
        self.refresh()
        view = self.view
        menu = self.menu
        menu.clear()
        if view is None:
            menu.addAction("Loading\u2026").setEnabled(False)
            return

        def label(text: str) -> None:
            if text:
                menu.addAction(text).setEnabled(False)

        label(view.headline)
        label(view.detail)
        menu.addSeparator()
        label(view.last_run)
        if view.partial:
            label("Partial run: only part of the machine was evaluated")
        for item in view.failed:
            label(f"  failed: {item}")
        for item in view.changed:
            label(f"  {item}")
        if view.changed_more:
            label(f"  \u2026 and {view.changed_more} more")
        label(view.sync)
        label(view.managed)
        label(view.schedule)
        menu.addSeparator()
        idle = view.health not in RUN_HEALTH
        self.add_run(menu, "Check for drift", ["check"], idle)
        apply = QAction("Apply now", menu)
        apply.setEnabled(idle)
        apply.triggered.connect(self.start_apply)
        menu.addAction(apply)
        if sys.platform == "darwin":
            upgrade = QAction("Upgrade packages\u2026", menu)
            upgrade.setEnabled(idle)
            upgrade.triggered.connect(self.start_upgrade)
            menu.addAction(upgrade)
        settings = QAction("Open Settings\u2026", menu)
        settings.triggered.connect(self.show_settings)
        menu.addAction(settings)
        orphans = orphan_count(self.report)
        if orphans:
            cleanup = QAction(f"Clean up\u2026 ({orphans})", menu)
            cleanup.triggered.connect(self.show_orphans)
            menu.addAction(cleanup)
        if latest_log(LOG_DIR):
            show_log = QAction("Show log", menu)
            show_log.triggered.connect(self.show_log)
            menu.addAction(show_log)
        if view.runs:
            recent = menu.addMenu("Recent runs")
            for row in view.runs:
                item = QAction(row.text, recent)
                item.setEnabled(row.log is not None)
                if row.log:
                    item.triggered.connect(lambda _=False, path=row.log: open_file(path))
                recent.addAction(item)
        menu.addSeparator()
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self.request_quit)
        menu.addAction(quit_action)

    def add_run(self, menu: QMenu, text: str, args: list[str], enabled: bool) -> None:
        action = QAction(text, menu)
        action.setEnabled(enabled)
        action.triggered.connect(lambda: self.start_run(args))
        menu.addAction(action)


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print(installed_version())
        return 0
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    if sys.platform == "darwin":
        hide_dock_icon()
    runner = CliRunner(CLI)
    tray = TrayApp(app, runner)  # noqa: F841  (kept alive for the event loop)
    welcome = first_run_window(getattr(sys, "frozen", False), CLI, runner, tray)
    if welcome is not None:
        print("tenon-ui: first run, opening the welcome window", file=sys.stderr, flush=True)
        activate_window(welcome)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
