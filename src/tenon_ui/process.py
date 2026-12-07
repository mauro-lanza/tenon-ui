"""The only place tenon-ui starts child processes: `run` for short calls with a timeout, `stream` for long cancellable ones.

A runner is bound to one program: the tenon CLI for the tray and the settings pages, `bootstrap.sh` for a first run.
"""

import json
import os
import signal
from collections import deque
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer

NOT_INSTALLED = "tenon is not installed"
NOT_INSTALLED_CODE = -1
TIMEOUT = "tenon did not respond"
TIMEOUT_CODE = -2
READ_TIMEOUT_MS = 10_000  # a hung status or listing must not block the next refresh for long
WRITE_TIMEOUT_MS = 120_000  # writes may sync a layer over the network
EVENTS_POLL_MS = 200  # QFileSystemWatcher misses appends on macOS, so the events file is polled
CANCEL_GRACE_MS = 10_000
STDERR_KEPT_LINES = 50
END_EVENT_TYPES = ("done", "error")


@dataclass(frozen=True)
class CliResult:
    code: int
    out: str
    err: str


@dataclass(frozen=True)
class StreamEnd:
    """`code` is the process exit code, or what the done/error event that ended the stream stands for (0, or its `exit`);
    `err` is its last stderr lines."""

    code: int
    err: str
    event: dict | None
    cancelled: bool


@dataclass(frozen=True)
class Events:
    """A JSON-lines file a stream tails; `on_event` gets each complete line that parses to an object."""

    path: Path
    on_event: Callable[[dict], None]


class LineBuffer:
    """Splits a byte stream into complete lines; an unterminated tail waits for its newline."""

    def __init__(self) -> None:
        self.tail = b""

    def feed(self, data: bytes) -> list[str]:
        *lines, self.tail = (self.tail + data).split(b"\n")
        return [line.decode(errors="replace") for line in lines]


class EventsFile:
    """Follows an append-only file by offset and returns only newline-terminated lines.

    A file shorter than the offset, or replaced by another inode, was restarted by a new run: reading starts over.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.inode: int | None = None
        self.lines = LineBuffer()

    def read(self) -> list[str]:
        try:
            with self.path.open("rb") as f:
                stat = os.fstat(f.fileno())
                if stat.st_size < self.offset or stat.st_ino != self.inode:
                    self.offset, self.inode, self.lines = 0, stat.st_ino, LineBuffer()
                f.seek(self.offset)
                data = f.read()
        except FileNotFoundError:
            return []
        self.offset += len(data)
        return self.lines.feed(data)


def parse_event(line: str) -> dict | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def event_exit_code(event: dict) -> int:
    """The exit code an end event stands for: 0 for `done`, the `error` event's `exit` field, or 1."""
    exit_code = event.get("exit")
    if event.get("type") == "done":
        return 0
    return exit_code if isinstance(exit_code, int) and exit_code != 0 else 1


class Stream(QObject):
    """A long-running child in its own session, so `cancel` reaches its whole process group.

    There is no timeout. `on_line` gets each stdout/stderr line. `on_done` runs once: at the first done/error event of
    `events`, or when the process exits, whichever comes first. When `owner` is destroyed the group is cancelled and no
    callback runs again.
    """

    def __init__(self, runner: "CliRunner", args: list[str], owner: QObject, on_line: Callable[[str], None],
                 on_done: Callable[[StreamEnd], None], stdin: bytes | None, env: Mapping[str, str] | None,
                 env_remove: Collection[str], events: Events | None) -> None:
        super().__init__(runner)
        self.running = True
        self._on_line, self._on_done, self._events = on_line, on_done, events
        self._stdout, self._stderr = LineBuffer(), LineBuffer()
        self._stderr_kept: deque[str] = deque(maxlen=STDERR_KEPT_LINES)
        self._file = EventsFile(events.path) if events else None
        self._settled = self._cancelled = self._abandoned = False
        self._pgid = 0

        self._process = process = QProcess(self)
        process.setUnixProcessParameters(QProcess.UnixProcessFlag.CreateNewSession)
        if env or env_remove:
            environment = QProcessEnvironment.systemEnvironment()
            for key in env_remove:
                environment.remove(key)
            for key, value in (env or {}).items():
                environment.insert(key, value)
            process.setProcessEnvironment(environment)
        if stdin is None:
            process.setStandardInputFile(QProcess.nullDevice())
        process.readyReadStandardOutput.connect(self._read_stdout)
        process.readyReadStandardError.connect(self._read_stderr)
        process.finished.connect(self._finished)
        process.errorOccurred.connect(self._errored)

        self._grace = QTimer(self, singleShot=True, interval=CANCEL_GRACE_MS)
        self._grace.timeout.connect(self._expire_grace)
        self._poll = QTimer(self, interval=EVENTS_POLL_MS)
        self._poll.timeout.connect(self._read_events)
        owner.destroyed.connect(self._owner_destroyed)

        if events:
            events.path.unlink(missing_ok=True)  # stale lines from an earlier run would read as this run's events
            self._poll.start()
        process.start(str(runner.cli), args)
        self._pgid = process.processId()  # saved: it reads 0 once the leader has exited
        if stdin is not None:
            process.write(stdin)
            process.closeWriteChannel()

    def cancel(self) -> None:
        """SIGTERM to the process group; SIGKILL to it after CANCEL_GRACE_MS, even once the leader has exited."""
        if not self.running or self._cancelled:
            return
        self._cancelled = True
        self._grace.start()
        self._signal_group(signal.SIGTERM)

    def _signal_group(self, sig: signal.Signals) -> None:
        if not self._pgid:
            self._process.kill()
            return
        try:
            os.killpg(self._pgid, sig)  # the child leads its own session, so its pid is the group id
        except ProcessLookupError:
            pass  # no member left

    def _owner_destroyed(self) -> None:
        self._abandoned = True
        self.cancel()

    def _emit(self, lines: list[str]) -> None:
        if not self._abandoned:
            for line in lines:
                self._on_line(line)

    def _read_stdout(self) -> None:
        self._emit(self._stdout.feed(bytes(self._process.readAllStandardOutput())))

    def _read_stderr(self) -> None:
        lines = self._stderr.feed(bytes(self._process.readAllStandardError()))
        self._stderr_kept.extend(lines)
        self._emit(lines)

    def _read_events(self) -> None:
        if self._file is None or self._settled:
            return
        for event in filter(None, map(parse_event, self._file.read())):
            if not self._abandoned:
                self._events.on_event(event)
            if event.get("type") in END_EVENT_TYPES:
                self._settle(event_exit_code(event), event)
                return

    def _settle(self, code: int | None, event: dict | None) -> None:
        if self._settled or self._abandoned:
            return
        self._settled = True
        self._poll.stop()
        self._on_done(StreamEnd(code, "\n".join(self._stderr_kept), event, self._cancelled))

    def _finished(self, code: int, _status: QProcess.ExitStatus) -> None:
        self._read_stdout()
        self._read_stderr()
        for buffer in (self._stdout, self._stderr):
            if buffer.tail:
                self._emit([buffer.tail.decode(errors="replace")])
        if self._stderr.tail:
            self._stderr_kept.append(self._stderr.tail.decode(errors="replace"))
        self._read_events()
        self.running = False
        self._settle(code, None)
        if not self._cancelled:
            self._grace.stop()
            self.deleteLater()  # after a cancel, `_grace` still has group members to kill, then deletes

    def _expire_grace(self) -> None:
        self._signal_group(signal.SIGKILL)
        if not self.running:
            self.deleteLater()

    def _errored(self, error: QProcess.ProcessError) -> None:
        if error is QProcess.ProcessError.FailedToStart:
            self.running = False
            self._stderr_kept.append(NOT_INSTALLED)
            self._settle(NOT_INSTALLED_CODE, None)
            self.deleteLater()


class CliRunner(QObject):
    """Starts one program's processes: `run` for short calls, `stream` for long ones."""

    def __init__(self, cli: Path) -> None:
        super().__init__()
        self.cli = cli

    def run(self, args: list[str], on_done: Callable[[CliResult], None], owner: QObject, timeout_ms: int,
            stdin: bytes | None = None) -> None:
        """A call past `timeout_ms` is killed and reported as TIMEOUT. When `owner` is destroyed the process is
        killed and `on_done` never runs, so callbacks cannot touch deleted widgets."""
        process = QProcess(self)
        timer = QTimer(process, singleShot=True, interval=timeout_ms)
        settled = False

        def settle(result: CliResult | None) -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            timer.stop()
            if result is not None:
                on_done(result)
            elif process.state() == QProcess.ProcessState.NotRunning:
                process.deleteLater()
            else:
                process.kill()  # `finished` deletes it

        def finished(code: int, _status: QProcess.ExitStatus) -> None:
            out = bytes(process.readAllStandardOutput()).decode(errors="replace")
            err = bytes(process.readAllStandardError()).decode(errors="replace")
            process.deleteLater()
            settle(CliResult(code, out, err))

        def errored(error: QProcess.ProcessError) -> None:
            if error is QProcess.ProcessError.FailedToStart:
                process.deleteLater()
                settle(CliResult(NOT_INSTALLED_CODE, "", NOT_INSTALLED))

        def timed_out() -> None:
            process.kill()
            settle(CliResult(TIMEOUT_CODE, "", TIMEOUT))

        process.finished.connect(finished)
        process.errorOccurred.connect(errored)
        timer.timeout.connect(timed_out)
        owner.destroyed.connect(lambda: settle(None))
        if stdin is None:
            process.setStandardInputFile(QProcess.nullDevice())
        timer.start()
        process.start(str(self.cli), args)
        if stdin is not None:
            process.write(stdin)
            process.closeWriteChannel()

    def stream(self, args: list[str], owner: QObject, on_line: Callable[[str], None],
               on_done: Callable[[StreamEnd], None], stdin: bytes | None = None, env: Mapping[str, str] | None = None,
               env_remove: Collection[str] = (), events: Events | None = None) -> Stream:
        return Stream(self, args, owner, on_line, on_done, stdin, env, env_remove, events)
