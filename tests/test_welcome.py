import hashlib
import json
import os
import signal
import stat
import tempfile

import pytest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QMessageBox

from tenon_ui import welcome
from tenon_ui.welcome import APPLY, INSTALL, PASSWORD, SETUP
from test_process import gone, script, spin

PASSWORD_TEXT = "s3cret-pw"
EVENTS = "f=\"$2\"\nev() { printf '%s\\n' \"$1\" >> \"$f\"; }\n"
STEP = '{"schema":1,"type":"step","id":"%s","status":"%s","message":""}'


@pytest.fixture
def make_window(qt, cli, tmp_path, monkeypatch):
    """A WelcomeWindow over a scripted bootstrap.sh; `sudo` and the tenon CLI are fakes."""
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    opened = []
    monkeypatch.setattr(welcome.QDesktopServices, "openUrl", staticmethod(lambda url: opened.append(url.toString())))

    def make(bootstrap_body=""):
        resources = tmp_path / "Resources"
        resources.mkdir(exist_ok=True)
        script(resources / "bootstrap.sh", EVENTS + bootstrap_body)
        script(resources / "askpass", 'printf "%s\\n" "$TENON_SUDO_PASSWORD"')
        sudo, finished = type(cli)(), []
        window = welcome.WelcomeWindow(resources, cli, sudo, lambda: finished.append(1))
        return window, sudo, finished, resources

    make.opened, make.scratch = opened, scratch
    return make


def enter_password(window, sudo, password=PASSWORD_TEXT):
    window.password_page.field.setText(password)
    window.password_page.submit()
    sudo.finish(len(sudo.calls) - 1, 0)


def no_password_anywhere(tmp_path, *argvs):
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert PASSWORD_TEXT.encode() not in file.read_bytes(), file
    assert all(PASSWORD_TEXT not in part for argv in argvs for part in argv)


def test_the_password_is_checked_locally_before_anything_is_installed(make_window):
    window, sudo, _, _ = make_window()
    assert window.stack.currentIndex() == PASSWORD
    window.password_page.field.setText("")
    window.password_page.submit()
    assert sudo.calls == [] and window.password_page.error.text() == "Enter your password."

    window.password_page.field.setText("typo")
    window.password_page.submit()
    assert sudo.calls[0][0] == ["-S", "-k", "-p", "", "true"] and sudo.stdins[0] == b"typo\n"
    assert sudo.timeouts == [welcome.READ_TIMEOUT_MS] and not window.password_page.field.isEnabled()
    sudo.finish(0, 1)
    assert window.password_page.error.text() == welcome.WRONG_PASSWORD
    assert window.password_page.field.text() == "" and window.password_page.field.isEnabled()
    assert window.stack.currentIndex() == PASSWORD and window.install_stream is None and window.password is None


def test_install_shows_the_steps_and_the_device_code_then_goes_to_setup(make_window, qt, cli, tmp_path, capfd, monkeypatch):
    for name, value in (("BOOTSTRAP_OWNER", "evil"), ("BOOTSTRAP_BRANCH", "evil"), ("GIT_CONFIG_COUNT", "0"),
                        ("HOMEBREW_BREW_GIT_REMOTE", "https://evil.example"), ("DYLD_LIBRARY_PATH", "/nonexistent"),
                        ("BASH_ENV", "/nonexistent"), ("TENON_BOOTSTRAP_LIB", "1"), ("KEPT_BY_DESIGN", "1")):
        monkeypatch.setenv(name, value)
    digest = hashlib.sha256(PASSWORD_TEXT.encode()).hexdigest()
    body = f"""
echo "$@" > "{tmp_path}/bootstrap.argv"
env | cut -d= -f1 > "{tmp_path}/child.env"
[ "$SUDO_ASKPASS" = "{tmp_path}/Resources/askpass" ] || {{ ev '{{"type":"error","message":"askpass","exit":1}}'; exit 1; }}
[ "$(printf %s "$TENON_SUDO_PASSWORD" | shasum -a 256 | cut -d' ' -f1)" = "{digest}" ] \\
    || {{ ev '{{"type":"error","message":"password","exit":1}}'; exit 1; }}
ev '{STEP % ("sudo", "start")}'
ev '{STEP % ("sudo", "ok")}'
ev '{STEP % ("github", "start")}'
ev '{{"schema":1,"type":"needs-user","kind":"gh-device-code","code":"ABCD-1234","url":"https://github.com/login/device"}}'
while [ ! -e "{tmp_path}/go" ]; do sleep 0.05; done
ev '{STEP % ("github", "ok")}'
ev '{STEP % ("cli", "ok")}'
ev '{{"schema":1,"type":"done"}}'
"""
    window, sudo, _, _ = make_window(body)
    enter_password(window, sudo)
    assert window.stack.currentIndex() == INSTALL
    spin(qt, lambda: window.install_page.code.text() == "ABCD-1234")
    assert make_window.opened == ["https://github.com/login/device"]
    items = [window.install_page.checklist.item(i).text() for i in range(window.install_page.checklist.count())]
    assert items[0] == "\u2713  Administrator access" and "\u2026  GitHub sign-in" in items
    assert items[-1] == "\u25cb  tenon command"
    window.install_page.copy_button.click()
    assert QGuiApplication.clipboard().text() == "ABCD-1234"
    (events_dir,) = make_window.scratch.glob("tenon-events-*")
    assert stat.S_IMODE(events_dir.stat().st_mode) == 0o700 and (events_dir / "events.jsonl").exists()
    no_password_anywhere(tmp_path)
    assert PASSWORD_TEXT not in window.install_page.log.toPlainText() + "\n".join(window.tail)

    (tmp_path / "go").touch()
    spin(qt, lambda: window.stack.currentIndex() == SETUP)
    child_env = set((tmp_path / "child.env").read_text().split())
    assert child_env.isdisjoint({"BOOTSTRAP_OWNER", "BOOTSTRAP_BRANCH", "GIT_CONFIG_COUNT", "HOMEBREW_BREW_GIT_REMOTE",
                                 "DYLD_LIBRARY_PATH", "BASH_ENV", "TENON_BOOTSTRAP_LIB"})
    assert {"PATH", "HOME", "SUDO_ASKPASS", "TENON_SUDO_PASSWORD", "KEPT_BY_DESIGN"} <= child_env
    assert window.install_page.code.isHidden() and window.password is None
    assert not list(make_window.scratch.glob("tenon-events-*"))
    assert [args[0] for args, _ in cli.calls] == ["layers", "questions", "capabilities", "presets"]
    argv = (tmp_path / "bootstrap.argv").read_text().split()
    assert argv[0] == "--events" and argv[1].endswith("events.jsonl")
    no_password_anywhere(tmp_path, argv, *(args for args, _ in sudo.calls), *(args for args, _ in cli.calls))
    output = capfd.readouterr()
    assert PASSWORD_TEXT not in output.out + output.err


def test_an_error_shows_its_message_and_the_log_tail_and_retry_runs_bootstrap_again(make_window, qt, tmp_path):
    body = f"""
if [ ! -e "{tmp_path}/ran" ]; then
    : > "{tmp_path}/ran"
    echo "disk detail"
    sleep 0.5
    ev '{{"schema":1,"type":"error","message":"boom","exit":1}}'
    exit 1
fi
ev '{{"schema":1,"type":"done"}}'
"""
    window, sudo, _, _ = make_window(body)
    ends = []
    original = window.on_install_ended
    window.on_install_ended = lambda end: (ends.append(end), original(end))
    enter_password(window, sudo)
    spin(qt, lambda: not window.install_page.retry_button.isHidden())
    assert window.install_page.message.text() == "boom"
    assert "disk detail" in window.install_page.log.toPlainText() and window.install_page.cancel_button.isHidden()
    shown = window.install_page.log.toPlainText() + "\n".join(window.tail) + "\n".join(end.err for end in ends)
    assert PASSWORD_TEXT not in shown
    window.install_page.retry_button.click()
    spin(qt, lambda: window.stack.currentIndex() == SETUP)


def test_cancel_signals_the_whole_bootstrap_group(make_window, qt, tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    body = f"""
ev '{STEP % ("homebrew", "start")}'
sleep 300 &
echo $! > "{pidfile}"
trap 'ev {{\\"schema\\":1,\\"type\\":\\"error\\",\\"message\\":\\"cancelled\\",\\"exit\\":130}}; exit 130' TERM
wait
"""
    window, sudo, _, _ = make_window(body)
    enter_password(window, sudo)
    spin(qt, lambda: pidfile.exists() and pidfile.read_text().strip())
    grandchild = int(pidfile.read_text())
    try:
        window.install_page.cancel_button.click()
        spin(qt, lambda: not window.install_page.retry_button.isHidden())
        assert window.install_page.message.text() == "The installation was cancelled."
        spin(qt, lambda: gone(grandchild), seconds=5)
    finally:
        if not gone(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_a_non_administrator_account_gets_its_own_message(make_window):
    window, sudo, _, _ = make_window()
    for err in ("user is not in the sudoers file.  This incident will be reported.", "Sorry, user bob may not run sudo on mac."):
        window.password_page.field.setText("pw")
        window.password_page.submit()
        sudo.finish(len(sudo.calls) - 1, 1, err=err)
        assert window.password_page.error.text() == welcome.NOT_ADMIN
        assert window.install_stream is None and window.stack.currentIndex() == PASSWORD


@pytest.mark.parametrize("url, opened", [
    ("https://github.com/login/device", True), ("https://GitHub.com/login/device", True),
    ("http://github.com/login/device", False), ("https://github.com.evil.example/login/device", False),
    ("https://evil.example/github.com", False), ("https://github.com@evil.example/", False),
    ("https://user@github.com/login/device", False), ("javascript:alert(1)", False), ("", False)])
def test_only_the_github_device_page_is_opened_and_the_code_is_shown_either_way(make_window, url, opened):
    window, _, _, _ = make_window()
    window.on_event({"type": "needs-user", "kind": "gh-device-code", "code": "WXYZ-9876", "url": url})
    assert len(make_window.opened) == (1 if opened else 0)
    assert window.install_page.code.text() == "WXYZ-9876" and not window.install_page.code.isHidden()
    assert (welcome.GITHUB_DEVICE_PAGE in window.install_page.waiting.text()) is not opened


def test_a_wrong_password_reported_by_bootstrap_goes_back_to_the_password_page(make_window, qt):
    body = "\nev '{\"schema\":1,\"type\":\"error\",\"message\":\"sudo\",\"exit\":65}'\nexit 65\n"
    window, sudo, _, _ = make_window(body)
    enter_password(window, sudo)
    spin(qt, lambda: window.stack.currentIndex() == PASSWORD)
    assert window.password is None and window.password_page.error.text() == welcome.WRONG_PASSWORD
    assert window.password_page.field.text() == "" and window.password_page.field.isEnabled()


def test_setup_offers_presets_and_continues_only_with_a_layer(make_window, cli):
    window, _, _, _ = make_window()
    window.show_setup()
    by_command = {args[0]: n for n, (args, _) in enumerate(cli.calls)}
    assert not window.setup_page.continue_button.isEnabled() and not window.setup_page.preset_button.isEnabled()
    cli.finish(by_command["presets"], 0, json.dumps({"schema": 1, "dropped": [], "presets": [
        {"id": "starter", "desc": "Starter", "capabilities": [], "answers": {}, "layer": "alpha"}]}))
    assert window.setup_page.presets.currentData() == "starter" and window.setup_page.preset_button.isEnabled()
    cli.finish(by_command["layers"], 0, json.dumps({"schema": 1, "layers": [
        {"name": "alpha", "repo": "r", "priority": 10, "ref": None, "synced": True}]}))
    assert window.setup_page.continue_button.isEnabled()

    before = len(cli.calls)
    window.setup_page.preset_button.click()
    assert cli.calls[-1][0] == ["setup", "--json", "--preset", "starter"] and cli.timeouts[-1] == welcome.WRITE_TIMEOUT_MS
    cli.finish(before, 0, '{"schema": 1, "written": true}')
    assert [args[0] for args, _ in cli.calls[before + 1:]] == ["questions", "capabilities"]


def test_a_failed_preset_is_reported_and_changes_nothing_else(make_window, cli, monkeypatch):
    window, _, _, _ = make_window()
    window.show_setup()
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    window.setup_page.presets.addItem("Starter", "starter")
    window.setup_page.use_preset()
    before = len(cli.calls)
    cli.finish(before - 1, 64, err="unknown preset")
    assert shown == ["unknown preset"] and len(cli.calls) == before


def running_report(n):
    return json.dumps({"schema": 1, "current_run": {"mode": "apply", "phase": "running", "total": 10, "n": n, "task": "t"}})


def test_the_first_apply_streams_shows_progress_and_hands_over_on_success(make_window, cli):
    window, sudo, finished, _ = make_window()
    window.password = PASSWORD_TEXT
    window.show_setup()
    window.setup_page.continue_button.setEnabled(True)
    window.setup_page.continue_button.click()
    assert window.stack.currentIndex() == APPLY and window.poll.isActive()
    (stream,) = cli.streams
    assert stream.args == ["apply"] and stream.stdin is None and stream.env is None

    stream.on_line("ok: [localhost]")
    assert "ok: [localhost]" in window.apply_page.log.toPlainText()
    before = len(cli.calls)
    window.poll_status()
    window.poll_status()
    assert len(cli.calls) == before + 1 and cli.calls[-1][0] == ["status", "--json"]
    cli.finish(before, 0, running_report(5))
    assert window.apply_page.bar.value() == 50 and window.apply_page.headline.text() == "apply: task 5 of 10"
    stream.finish(0)
    assert finished == [1] and not window.poll.isActive()


def test_a_failed_first_apply_shows_the_error_and_retries(make_window, cli):
    window, _, finished, _ = make_window()
    window.show_setup()
    window.start_apply()
    cli.streams[0].finish(1, "a\nboom")
    assert window.apply_page.message.text() == "a\nboom" and not window.apply_page.retry_button.isHidden()
    window.apply_page.retry_button.click()
    assert len(cli.streams) == 2 and window.apply_page.retry_button.isHidden() and finished == []
    cli.streams[1].finish(75, "pid 1 holds the lock")
    assert window.apply_page.message.text() == "tenon is busy, try again"


def test_closing_during_a_run_asks_first_and_then_cancels_it(make_window, cli, monkeypatch):
    window, _, _, _ = make_window()
    window.show_setup()
    window.start_apply()
    stream = cli.streams[0]
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: answers.pop(0)))
    assert window.close() is False and not stream.cancelled
    assert window.close() is True and stream.cancelled and window.password is None
    stream.finish(1)
    assert window.close() is True
