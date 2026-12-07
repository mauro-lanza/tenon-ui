import json
import os
import signal
import subprocess
import sys
import time

import shiboken6
from PySide6.QtCore import QEvent, QObject, QProcess

from tenon_ui import process
from tenon_ui.process import (NOT_INSTALLED_CODE, TIMEOUT, TIMEOUT_CODE, CliRunner, Events, EventsFile, LineBuffer)


def script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def spin(qt, until, seconds=10):
    deadline = time.monotonic() + seconds
    while not until() and time.monotonic() < deadline:
        qt.processEvents()
        qt.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.01)
    assert until(), "timed out waiting"


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_guard_refuses_to_start_the_real_cli():
    try:
        QProcess().start(os.path.expanduser("~/.local/bin/tenon"), ["status", "--json"])
    except AssertionError as error:
        assert "real process" in str(error)
    else:
        raise AssertionError("the real tenon CLI was started")


def test_line_buffer_holds_back_an_unterminated_tail():
    buffer = LineBuffer()
    assert buffer.feed(b"a\nb") == ["a"] and buffer.tail == b"b"
    assert buffer.feed(b"c\n\nd") == ["bc", ""] and buffer.tail == b"d"
    assert buffer.feed(b"") == []


def test_events_file_returns_only_complete_lines_and_restarts_after_a_truncation(tmp_path):
    path = tmp_path / "events"
    follower = EventsFile(path)
    assert follower.read() == []
    path.write_bytes(b'{"a":1}\n{"b"')
    assert follower.read() == ['{"a":1}']
    with path.open("ab") as f:
        f.write(b':2}\n')
    assert follower.read() == ['{"b":2}']
    path.write_bytes(b'{"c":3}\n')
    assert follower.read() == ['{"c":3}']


def test_run_delivers_stdin_and_closes_it_when_there_is_none(qt, tmp_path):
    runner = CliRunner(script(tmp_path / "tenon", "cat"))
    owner, results = QObject(), []
    runner.run(["x"], results.append, owner, 5000, stdin=b"hello\n")
    runner.run(["x"], results.append, owner, 5000)
    spin(qt, lambda: len(results) == 2)
    assert sorted((r.code, r.out) for r in results) == [(0, ""), (0, "hello\n")]


def test_a_call_past_its_timeout_is_killed_and_reported(qt, owner, tmp_path):
    runner = CliRunner(script(tmp_path / "tenon", "exec sleep 30"))
    results = []
    started = time.monotonic()
    runner.run(["status", "--json"], results.append, owner, 200)
    spin(qt, lambda: results)
    assert (results[0].code, results[0].err) == (TIMEOUT_CODE, TIMEOUT) and time.monotonic() - started < 5
    spin(qt, lambda: not runner.findChildren(QProcess))


def test_reads_time_out_in_seconds_and_writes_in_minutes():
    assert process.READ_TIMEOUT_MS == 10_000 and process.WRITE_TIMEOUT_MS == 120_000


def test_destroying_the_owner_mid_call_kills_the_process_and_never_calls_back(qt, tmp_path, monkeypatch, capfd):
    problems = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: problems.append(args))
    runner = CliRunner(script(tmp_path / "tenon", "exec sleep 30"))
    owner, calls = QObject(), []
    runner.run(["x"], calls.append, owner, 5000)
    assert len(runner.findChildren(QProcess)) == 1
    shiboken6.delete(owner)
    spin(qt, lambda: not runner.findChildren(QProcess))
    assert calls == [] and problems == []
    assert "destroyed" not in capfd.readouterr().err.lower()


def test_a_missing_program_is_reported_by_run_and_by_stream(qt, tmp_path):
    runner = CliRunner(tmp_path / "missing")
    owner, results, ends = QObject(), [], []
    runner.run(["x"], results.append, owner, 5000)
    runner.stream(["x"], owner, lambda line: None, ends.append)
    spin(qt, lambda: results and ends)
    assert results[0].code == ends[0].code == NOT_INSTALLED_CODE
    assert "not installed" in results[0].err and "not installed" in ends[0].err


def test_stream_delivers_lines_stdin_env_and_the_unterminated_last_line(qt, owner, tmp_path):
    runner = CliRunner(script(tmp_path / "run", 'read first\necho "out $first $GREETING"\necho "err" >&2\nprintf last\nexit 3'))
    lines, ends = [], []
    runner.stream([], owner, lines.append, ends.append, stdin=b"pw\n", env={"GREETING": "hi"})
    spin(qt, lambda: ends)
    assert sorted(lines) == ["err", "last", "out pw hi"]
    assert (ends[0].code, ends[0].err, ends[0].event, ends[0].cancelled) == (3, "err", None, False)


def test_stream_has_no_timeout_and_its_end_is_process_exit(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(process, "READ_TIMEOUT_MS", 50)
    runner = CliRunner(script(tmp_path / "run", "sleep 0.4"))
    ends = []
    runner.stream([], owner, lambda line: None, ends.append)
    spin(qt, lambda: ends)
    assert ends[0].code == 0


def test_cancel_signals_the_whole_process_group(qt, owner, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    runner = CliRunner(script(tmp_path / "run", f'sleep 300 &\necho $! > "{pidfile}"\nwait'))
    ends = []
    stream = runner.stream([], owner, lambda line: None, ends.append)
    spin(qt, lambda: pidfile.exists() and pidfile.read_text().strip())
    grandchild = int(pidfile.read_text())
    try:
        assert not gone(grandchild) and stream.running
        stream.cancel()
        spin(qt, lambda: ends)
        spin(qt, lambda: gone(grandchild), seconds=5)
        assert ends[0].cancelled and not stream.running
    finally:
        if not gone(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_a_child_that_ignores_sigterm_is_killed_after_the_grace_period(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(process, "CANCEL_GRACE_MS", 300)
    runner = CliRunner(script(tmp_path / "run", "trap '' TERM\nwhile :; do sleep 0.1; done"))
    ends = []
    stream = runner.stream([], owner, lambda line: None, ends.append)
    spin(qt, lambda: stream.running)
    time.sleep(0.3)
    stream.cancel()
    spin(qt, lambda: ends)
    assert ends[0].cancelled


def test_destroying_the_owner_cancels_the_stream_and_stops_every_callback(qt, tmp_path, capfd, monkeypatch):
    problems = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: problems.append(args))
    pidfile = tmp_path / "child.pid"
    runner = CliRunner(script(tmp_path / "run", f'echo $$ > "{pidfile}"\necho started\nexec sleep 300'))
    owner, lines, ends = QObject(), [], []
    runner.stream([], owner, lines.append, ends.append)
    spin(qt, lambda: lines)
    child = int(pidfile.read_text())
    try:
        shiboken6.delete(owner)
        spin(qt, lambda: gone(child), seconds=5)
    finally:
        if not gone(child):
            os.kill(child, signal.SIGKILL)
    qt.processEvents()
    assert lines == ["started"] and ends == [] and problems == []
    assert "destroyed" not in capfd.readouterr().err.lower()


def test_a_finished_stream_survives_its_owner_being_destroyed(qt, tmp_path, monkeypatch):
    problems = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: problems.append(args))
    runner = CliRunner(script(tmp_path / "run", "exit 0"))
    owner, ends = QObject(), []
    runner.stream([], owner, lambda line: None, ends.append)
    spin(qt, lambda: ends)
    spin(qt, lambda: not runner.findChildren(process.Stream))
    shiboken6.delete(owner)
    qt.processEvents()
    assert problems == []


def test_the_stream_removes_the_named_variables_from_the_childs_environment(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setenv("REDIRECT_ME", "evil")
    monkeypatch.setenv("KEEP_ME", "1")
    names = tmp_path / "names"
    runner = CliRunner(script(tmp_path / "run", f'env | cut -d= -f1 > "{names}"'))
    ends = []
    runner.stream([], owner, lambda line: None, ends.append, env={"ADDED": "1", "REDIRECT_ME": "back"},
                  env_remove=["REDIRECT_ME", "NOT_SET_AT_ALL"])
    spin(qt, lambda: ends)
    child = set(names.read_text().split())
    assert {"KEEP_ME", "ADDED", "REDIRECT_ME"} <= child  # an explicit env entry wins over a removal
    runner.stream([], owner, lambda line: None, ends.append, env_remove=["REDIRECT_ME"])
    spin(qt, lambda: len(ends) == 2)
    assert "REDIRECT_ME" not in set(names.read_text().split()) and "KEEP_ME" in set(names.read_text().split())


def test_events_wait_for_their_newline_and_the_stream_ends_on_a_done_event(qt, owner, tmp_path):
    events_path, marker = tmp_path / "events.jsonl", tmp_path / "partial"
    body = (f'printf \'{{"schema":1,"type":"step"\' >> "{events_path}"\n: > "{marker}"\n'
            f'while [ ! -e "{tmp_path}/go" ]; do sleep 0.05; done\n'
            f'printf \',"id":"a"}}\\n{{"schema":1,"type":"done"}}\\n\' >> "{events_path}"\nexec sleep 300')
    runner = CliRunner(script(tmp_path / "run", body))
    seen, ends = [], []
    stream = runner.stream([], owner, lambda line: None, ends.append, events=Events(events_path, seen.append))
    spin(qt, marker.exists)
    deadline = time.monotonic() + 0.7
    while time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(0.01)
    assert seen == [] and not ends
    (tmp_path / "go").touch()
    spin(qt, lambda: ends)
    assert [e["type"] for e in seen] == ["step", "done"] and seen[0]["id"] == "a"
    assert ends[0].event == seen[1] and ends[0].code == 0 and stream.running
    stream.cancel()
    spin(qt, lambda: not stream.running)


def test_an_exit_without_a_done_event_still_ends_the_stream_and_drains_the_events(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(process, "EVENTS_POLL_MS", 60_000)
    events_path = tmp_path / "events.jsonl"
    runner = CliRunner(script(tmp_path / "run", f'echo \'{{"type":"step","id":"x"}}\' >> "{events_path}"\nexit 5'))
    seen, ends = [], []
    runner.stream([], owner, lambda line: None, ends.append, events=Events(events_path, seen.append))
    spin(qt, lambda: ends)
    assert seen == [{"type": "step", "id": "x"}] and ends[0].code == 5 and ends[0].event is None


def test_an_error_event_seen_at_exit_carries_the_exit_code(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(process, "EVENTS_POLL_MS", 60_000)
    events_path = tmp_path / "events.jsonl"
    line = json.dumps({"type": "error", "message": "x", "exit": 64})
    runner = CliRunner(script(tmp_path / "run", f"echo '{line}' >> \"{events_path}\"\nexit 64"))
    ends = []
    runner.stream([], owner, lambda line: None, ends.append, events=Events(events_path, lambda event: None))
    spin(qt, lambda: ends)
    assert ends[0].code == 64 and ends[0].event["type"] == "error"


def test_events_from_an_earlier_run_are_not_replayed(qt, owner, tmp_path):
    events_path = tmp_path / "events.jsonl"
    events_path.write_text('{"type":"done"}\n')
    runner = CliRunner(script(tmp_path / "run", "sleep 0.5"))
    seen, ends = [], []
    runner.stream([], owner, lambda line: None, ends.append, events=Events(events_path, seen.append))
    spin(qt, lambda: ends)
    assert seen == [] and ends[0].code == 0


def test_a_group_member_that_ignores_sigterm_is_killed_after_the_leader_exits(qt, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(process, "CANCEL_GRACE_MS", 400)
    pidfile = tmp_path / "stubborn.pid"
    body = (f'sh -c \'trap "" TERM; exec sleep 300\' &\necho $! > "{pidfile}"\n'
            "trap 'exit 0' TERM\nwhile :; do sleep 0.1; done")
    runner = CliRunner(script(tmp_path / "run", body))
    ends = []
    stream = runner.stream([], owner, lambda line: None, ends.append)
    spin(qt, lambda: pidfile.exists() and pidfile.read_text().strip())
    time.sleep(0.3)
    stubborn = int(pidfile.read_text())
    try:
        stream.cancel()
        spin(qt, lambda: ends)
        assert ends[0].cancelled and not stream.running and not gone(stubborn)
        spin(qt, lambda: gone(stubborn), seconds=5)
        spin(qt, lambda: not runner.findChildren(process.Stream))
    finally:
        if not gone(stubborn):
            os.kill(stubborn, signal.SIGKILL)


def test_an_end_event_stands_for_an_exit_code():
    assert process.event_exit_code({"type": "done"}) == 0
    assert process.event_exit_code({"type": "error", "exit": 64}) == 64
    assert process.event_exit_code({"type": "error", "message": "x"}) == 1
    assert process.event_exit_code({"type": "error", "exit": 0}) == 1
    assert process.event_exit_code({"type": "error", "exit": "64"}) == 1


def test_events_file_replaced_by_a_longer_one_starts_over(tmp_path):
    path = tmp_path / "events"
    follower = EventsFile(path)
    path.write_text('{"a":1}\n')
    assert follower.read() == ['{"a":1}']
    replacement = tmp_path / "next"
    replacement.write_text('{"b":2}\n{"c":3}\n')
    replacement.replace(path)
    assert follower.read() == ['{"b":2}', '{"c":3}']


def test_the_guard_refuses_subprocess_and_detached_starts():
    for call in (lambda: subprocess.run(["sudo", "-n", "true"]),
                 lambda: subprocess.Popen(["launchctl", "print", "x"]),
                 lambda: QProcess.startDetached("/usr/bin/true", []),
                 lambda: QProcess.execute("/usr/bin/true", [])):
        try:
            call()
        except AssertionError as error:
            assert "real process" in str(error)
        else:
            raise AssertionError("a real process was started")
