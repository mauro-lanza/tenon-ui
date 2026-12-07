import os
import plistlib

from PySide6.QtWidgets import QApplication

from tenon_ui import app as tray_app
from tenon_ui import process
from tenon_ui.process import NOT_INSTALLED, NOT_INSTALLED_CODE, StreamEnd
from tenon_ui.state import Health

RUNTIME_MISSING = "tenon: the engine runtime is missing (/x). Run bootstrap.sh"


def ended(code, err=""):
    return StreamEnd(code, err, None, False)


def test_tray_builds_and_menu_renders(tray):
    tray.apply_report({"last_run": {"mode": "apply", "result": "ok"}})
    assert tray.view is not None
    tray.on_menu_about_to_show()
    texts = [a.text() for a in tray.menu.actions()]
    assert "Quit" in texts


class FakeRun:
    def __init__(self, returncode):
        self.returncode = returncode


def test_quit_boots_out_the_loaded_agent_on_macos(monkeypatch):
    popen, quit_calls = [], []
    monkeypatch.setattr(tray_app.sys, "platform", "darwin")
    monkeypatch.setattr(tray_app.subprocess, "run", lambda *a, **k: FakeRun(0))
    monkeypatch.setattr(tray_app.subprocess, "Popen", lambda argv, **k: popen.append((argv, k)))
    monkeypatch.setattr(tray_app.QApplication, "quit", lambda: quit_calls.append(1))
    tray_app.quit_app()
    assert popen == [(["launchctl", "bootout", f"gui/{os.getuid()}/com.tenon.ui"], {"start_new_session": True})]
    assert not quit_calls


def test_quit_is_plain_when_agent_not_loaded_or_not_macos(monkeypatch):
    popen, quit_calls = [], []
    monkeypatch.setattr(tray_app.subprocess, "Popen", lambda *a, **k: popen.append(a))
    monkeypatch.setattr(tray_app.QApplication, "quit", lambda: quit_calls.append(1))
    monkeypatch.setattr(tray_app.sys, "platform", "darwin")
    monkeypatch.setattr(tray_app.subprocess, "run", lambda *a, **k: FakeRun(113))
    tray_app.quit_app()
    monkeypatch.setattr(tray_app.sys, "platform", "linux")
    tray_app.quit_app()
    assert quit_calls == [1, 1] and not popen


def test_start_apply_asks_for_a_password_only_on_linux_without_passwordless_sudo(tray, monkeypatch):
    detached, asked = [], []
    monkeypatch.setattr(tray, "start_run", lambda args: detached.append(args))
    monkeypatch.setattr(tray, "run_with_password", lambda args: asked.append(args))
    monkeypatch.setattr(tray_app, "sudo_is_passwordless", lambda: False)
    monkeypatch.setattr(tray_app.sys, "platform", "darwin")
    tray.start_apply()
    assert len(detached) == 1 and not asked
    monkeypatch.setattr(tray_app.sys, "platform", "linux")
    tray.start_apply()
    assert asked == [["apply"]]
    monkeypatch.setattr(tray_app, "sudo_is_passwordless", lambda: True)
    tray.start_apply()
    assert len(detached) == 2


def test_upgrade_needs_confirmation_then_password(tray, monkeypatch):
    asked = []
    monkeypatch.setattr(tray, "run_with_password", lambda args: asked.append(args))
    monkeypatch.setattr(tray_app, "sudo_is_passwordless", lambda: False)
    yes, no = tray_app.QMessageBox.StandardButton.Yes, tray_app.QMessageBox.StandardButton.No
    monkeypatch.setattr(tray_app.QMessageBox, "question", staticmethod(lambda *a: no))
    tray.start_upgrade()
    assert not asked
    monkeypatch.setattr(tray_app.QMessageBox, "question", staticmethod(lambda *a: yes))
    tray.start_upgrade()
    assert asked == [["upgrade", "--yes"]]


def test_a_run_is_a_cancellable_stream_and_its_failure_is_shown(tray, cli, monkeypatch):
    shown = []
    monkeypatch.setattr(tray_app.QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    tray.start_run(["apply"])
    (stream,) = cli.streams
    assert stream.args == ["apply"] and stream.stdin is None and tray.active is stream
    tray.cancel_active()
    assert stream.cancelled
    stream.finish(1, "a\nboom")
    assert shown == ["a\nboom"]


def test_a_run_that_cannot_start_says_tenon_is_not_installed(tray, cli, monkeypatch):
    shown = []
    monkeypatch.setattr(tray_app.QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    tray.start_run(["apply"])
    cli.streams[-1].finish(NOT_INSTALLED_CODE, NOT_INSTALLED)
    monkeypatch.setattr(tray_app, "ask_password", lambda: "pw")
    tray.run_with_password(["apply"])
    cli.streams[-1].finish(NOT_INSTALLED_CODE, NOT_INSTALLED)
    assert shown == [NOT_INSTALLED, NOT_INSTALLED]


def test_the_password_goes_to_stdin_only(tray, cli, monkeypatch):
    monkeypatch.setattr(tray_app, "ask_password", lambda: "pw")
    tray.run_with_password(["upgrade", "--yes"])
    stream = cli.streams[-1]
    assert stream.args == ["upgrade", "--yes", "--password-stdin"] and stream.stdin == b"pw\n"
    assert "pw" not in " ".join(stream.args)
    monkeypatch.setattr(tray_app, "ask_password", lambda: None)
    tray.run_with_password(["apply"])
    assert len(cli.streams) == 1


def test_wrong_password_offers_retry_once_per_user_choice(tray, monkeypatch):
    asked = []
    monkeypatch.setattr(tray, "run_with_password", lambda args: asked.append(args))
    retry, cancel = tray_app.QMessageBox.StandardButton.Retry, tray_app.QMessageBox.StandardButton.Cancel
    monkeypatch.setattr(tray_app.QMessageBox, "exec", lambda self: retry)
    tray.on_privileged_finished(["upgrade", "--yes"], ended(0))
    assert not asked
    tray.on_privileged_finished(["upgrade", "--yes"], ended(65))
    assert asked == [["upgrade", "--yes"]]
    monkeypatch.setattr(tray_app.QMessageBox, "exec", lambda self: cancel)
    tray.on_privileged_finished(["upgrade", "--yes"], ended(65))
    assert len(asked) == 1


def test_privileged_failure_shows_stderr_tail(tray, monkeypatch):
    shown = []
    monkeypatch.setattr(tray_app.QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    tray.on_privileged_finished(["apply"], ended(1, "a\nboom"))
    tray.on_privileged_finished(["apply"], ended(2))
    assert "boom" in shown[0] and shown[1] == "tenon exited with 2"


def test_settings_window_builds_and_loads_every_page_through_the_runner(cli):
    QApplication.instance() or QApplication([])
    window = tray_app.SettingsWindow(lambda: None, cli)
    window.present()
    assert [args for args, _ in cli.calls] == [["capabilities", "--json"], ["layers", "list", "--json"],
                                               ["questions", "--json"], ["version", "--json"]]
    cli.finish(3, 0, '{"schema": 1, "engine": {"commit": "abcdef0123456789"}, "runtime": {"behind": false}}')
    assert window.version.text() == "Engine abcdef012345"
    cli.calls.clear()
    window.layers.changed.emit()
    assert sorted(args[0] for args, _ in cli.calls) == ["capabilities", "questions"]


def test_menu_shows_schedule_and_settings(tray, monkeypatch, tmp_path):
    monkeypatch.setattr(tray, "refresh", lambda: None)
    tray.view = tray_app.load_view({"schedule": {"upgrade": "11:00", "check": "12:00"}}, tmp_path)
    tray.on_menu_about_to_show()
    texts = [a.text() for a in tray.menu.actions()]
    assert "Next: upgrade 11:00 \u00b7 check 12:00" in texts and "Open Settings\u2026" in texts
    assert "Capabilities\u2026" not in texts and "Apply now" in texts


def test_installed_version_follows_the_source_files_when_not_frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(tray_app, "PACKAGE_DIR", tmp_path)
    (tmp_path / "app.py").write_text("a")
    before = tray_app.installed_version()
    assert tray_app.installed_version() == before
    (tmp_path / "app.py").write_text("bb")
    assert tray_app.installed_version() != before


def frozen_bundle(tmp_path, monkeypatch, version):
    contents = tmp_path / "Tenon.app/Contents"
    (contents / "MacOS").mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": version}))
    monkeypatch.setattr(tray_app.sys, "frozen", True, raising=False)
    monkeypatch.setattr(tray_app.sys, "executable", str(contents / "MacOS/tenon-ui"))
    return contents / "Info.plist"


def test_installed_version_is_the_running_bundles_cfbundleversion_when_frozen(tmp_path, monkeypatch):
    plist = frozen_bundle(tmp_path, monkeypatch, "1.2.3")
    assert tray_app.installed_version() == "1.2.3"
    plist.write_bytes(plistlib.dumps({"CFBundleVersion": "1.2.4"}))
    assert tray_app.installed_version() == "1.2.4"
    plist.write_bytes(plistlib.dumps({}))
    assert tray_app.installed_version() is None
    plist.write_text("<plist")
    assert tray_app.installed_version() is None
    plist.unlink()
    assert tray_app.installed_version() is None


def test_a_replaced_bundle_restarts_after_a_run_and_a_half_replaced_one_does_not(tray, tmp_path, monkeypatch):
    plist = frozen_bundle(tmp_path, monkeypatch, "1")
    tray.installed = tray_app.installed_version()
    tray.seen_report, tray.last_finished = True, "t0"
    restarts = []
    monkeypatch.setattr(tray_app, "restart", lambda: restarts.append(1))
    plist.unlink()
    tray.apply_report(report_finished("t1"))
    assert not restarts
    plist.write_bytes(plistlib.dumps({"CFBundleVersion": "2"}))
    tray.apply_report(report_finished("t2"))
    assert restarts == [1]


def test_a_frozen_app_checks_its_bundle_on_every_refresh_without_a_completed_run(tray, tmp_path, monkeypatch):
    plist = frozen_bundle(tmp_path, monkeypatch, "1")
    tray.installed = tray_app.installed_version()
    tray.seen_report, tray.last_finished = True, "t0"
    restarts = []
    monkeypatch.setattr(tray_app, "restart", lambda: restarts.append(1))
    tray.apply_report(report_finished("t0"))  # same run, same bundle
    plist.unlink()
    tray.apply_report(report_finished("t0"))  # unreadable plist
    tray.apply_report(None)
    assert not restarts
    plist.write_bytes(plistlib.dumps({"CFBundleVersion": "2"}))
    tray.apply_report(report_finished("t0"))  # replaced outside any run
    assert restarts == [1]


def test_a_source_install_changed_outside_a_run_waits_for_one(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(tray_app, "PACKAGE_DIR", tmp_path)
    (tmp_path / "app.py").write_text("a")
    tray.installed = tray_app.installed_version()
    tray.seen_report, tray.last_finished = True, "t0"
    restarts = []
    monkeypatch.setattr(tray_app, "restart", lambda: restarts.append(1))
    (tmp_path / "app.py").write_text("bb")
    tray.apply_report(report_finished("t0"))
    assert not restarts


def test_the_welcome_window_opens_only_for_the_bundle_without_a_tenon_command(cli, tray, tmp_path, monkeypatch):
    missing = tmp_path / "bin/tenon"
    installed = tmp_path / "tenon"
    installed.write_text("")
    bundle = tmp_path / "Tenon.app/Contents"
    monkeypatch.setattr(tray_app.sys, "executable", str(bundle / "MacOS/tenon-ui"))
    assert tray_app.first_run_window(False, missing, cli, tray) is None
    assert tray_app.first_run_window(True, installed, cli, tray) is None
    cli.calls.clear()
    window = tray_app.first_run_window(True, missing, cli, tray)
    assert window.stack.currentIndex() == 0 and window.bootstrap.cli == bundle / "Resources/bootstrap.sh"
    assert window.askpass == bundle / "Resources/askpass" and cli.calls == [] and cli.streams == []


def test_after_the_first_apply_launchds_instance_takes_over_or_this_one_stays_as_the_tray(tray, cli, monkeypatch):
    class Window:
        closed = 0

        def close(self):
            self.closed += 1

    quits = []
    monkeypatch.setattr(tray_app.QApplication, "quit", staticmethod(lambda: quits.append(1)))
    monkeypatch.setattr(tray_app.sys, "platform", "darwin")
    window = Window()
    cli.calls.clear()
    monkeypatch.setattr(tray_app, "agent_loaded", lambda: True)
    tray.refreshing = False
    tray_app.hand_over_to_tray(window, tray)
    assert quits == [1] and window.closed == 0 and cli.calls == []
    monkeypatch.setattr(tray_app, "agent_loaded", lambda: False)
    tray_app.hand_over_to_tray(window, tray)
    assert quits == [1] and window.closed == 1 and [args for args, _ in cli.calls] == [["status", "--json"]]


def test_the_version_flag_prints_the_installed_version_without_starting_qt(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tray_app.sys, "argv", ["tenon-ui", "--version"])
    frozen_bundle(tmp_path, monkeypatch, "42")
    assert tray_app.main() == 0
    assert capsys.readouterr().out == "42\n"


def report_finished(finished):
    return {"last_run": {"finished": finished, "mode": "check", "result": "ok"}}


def test_each_completed_run_checks_the_install(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(tray_app, "PACKAGE_DIR", tmp_path)
    (tmp_path / "app.py").write_text("a")
    tray.installed = tray_app.installed_version()
    tray.seen_report, tray.last_finished = False, None
    restarts = []
    monkeypatch.setattr(tray_app, "restart", lambda: restarts.append(1))
    (tmp_path / "app.py").write_text("bb")
    tray.apply_report(report_finished("t1"))  # baseline only
    tray.apply_report(report_finished("t1"))  # same run
    tray.apply_report(None)  # failed status call
    assert not restarts
    tray.apply_report(report_finished("t2"))  # new run, install changed
    assert restarts == [1]
    restarts.clear()
    tray.installed = tray_app.installed_version()
    tray.apply_report(report_finished("t3"))  # new run, install unchanged
    assert not restarts


def test_restart_quits_on_macos_so_launchd_relaunches(monkeypatch):
    quits = []
    monkeypatch.setattr(tray_app.sys, "platform", "darwin")
    monkeypatch.setattr(tray_app.QApplication, "quit", staticmethod(lambda: quits.append(1)))
    monkeypatch.setattr(tray_app.os, "execv", lambda *a: 1 / 0)
    tray_app.restart()
    assert quits == [1]


def test_restart_re_execs_the_interpreter_with_the_same_argv(monkeypatch):
    monkeypatch.setattr(tray_app.sys, "platform", "linux")
    calls = []
    monkeypatch.setattr(tray_app.os, "execv", lambda *a: calls.append(a))
    monkeypatch.setattr(tray_app.sys, "argv", ["tenon-ui"])
    tray_app.restart()
    assert calls == [(tray_app.sys.executable, [tray_app.sys.executable, "tenon-ui"])]


def test_icons_render_for_every_health(qt):
    for health in Health:
        spec = tray_app.icon_spec(health, True, False)
        assert not tray_app.make_icon(health, 42, spec, 2.0).isNull()


def test_icon_spec_is_template_on_macos_and_follows_the_scheme_on_linux():
    for health in Health:
        mac = tray_app.icon_spec(health, True, False)
        assert mac.mask == (health is not Health.FAILED)
        assert not tray_app.icon_spec(health, False, True).mask
    assert tray_app.icon_spec(Health.FAILED, True, True).color == tray_app.FAILED_COLOR
    assert tray_app.icon_spec(Health.OK, False, True).color == "#fcfcfc"
    assert tray_app.icon_spec(Health.OK, False, False).color == "#232629"


def test_log_window_streams_appends_and_switches_to_a_new_run(qt, tmp_path, monkeypatch):
    monkeypatch.setattr(tray_app, "LOG_DIR", tmp_path)
    (tmp_path / "20260101-000000-apply.log").write_text("one\n")
    window = tray_app.LogWindow()
    window.refresh()
    assert window.toPlainText() == "one\n"
    with (tmp_path / "20260101-000000-apply.log").open("a") as f:
        f.write("two\n")
    window.refresh()
    assert window.toPlainText() == "one\ntwo\n"
    (tmp_path / "20260102-000000-check.log").write_text("new\n")
    window.refresh()
    assert window.toPlainText() == "new\n"
    qt.processEvents()


def running_report(**fields):
    return {"schema": 1, "current_run": {"mode": "apply", "phase": "running", "total": 10, "n": 2, **fields}}


def test_poll_timer_runs_only_while_a_run_is_in_progress(tray, monkeypatch):
    monkeypatch.setattr(tray, "refresh", lambda: None)
    tray.apply_report(running_report())
    assert tray.poll.isActive() and tray.health is Health.RUNNING
    tray.apply_report(running_report(phase="stalled"))
    assert tray.poll.isActive() and tray.health is Health.STALLED
    tray.apply_report({"schema": 1, "current_run": None})
    assert not tray.poll.isActive()


def test_run_finished_notifies_from_running_or_stalled(tray, monkeypatch):
    monkeypatch.setattr(tray, "refresh", lambda: None)
    messages = []
    monkeypatch.setattr(tray.tray, "showMessage", lambda *a: messages.append(a))
    for phase in ("running", "stalled"):
        tray.apply_report(running_report(phase=phase))
        tray.apply_report({"schema": 1, "current_run": None})
    assert len(messages) == 2


def test_poll_tick_spins_indeterminate_and_asks_status_every_few_ticks(tray, monkeypatch):
    calls = []
    monkeypatch.setattr(tray, "refresh", lambda: calls.append(1))
    tray.apply_report(running_report(phase="launching"))
    for _ in range(tray_app.STATUS_EVERY_TICKS):
        tray.on_poll()
    assert tray.spin == tray_app.SPIN_DEGREES * tray_app.STATUS_EVERY_TICKS and calls == [1]
    tray.apply_report({"current_run": None})


def test_exit_75_says_tenon_is_busy_and_other_codes_show_stderr(tray, monkeypatch):
    monkeypatch.setattr(tray, "refresh", lambda: None)
    shown = []
    monkeypatch.setattr(tray_app.QMessageBox, "information", staticmethod(lambda *a: shown.append(a[2])))
    monkeypatch.setattr(tray_app.QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    tray.on_run_finished(ended(0))
    tray.on_run_finished(ended(75, "pid 7 holds the lock"))
    tray.on_run_finished(ended(1, "a\nb\nboom"))
    assert shown == ["tenon is busy, try again", "a\nb\nboom"]


def test_quit_asks_only_while_our_run_is_active(tray, cli, monkeypatch):
    quits, answers = [], []
    monkeypatch.setattr(tray_app, "quit_app", lambda: quits.append(1))
    monkeypatch.setattr(tray_app.QMessageBox, "question", staticmethod(lambda *a: answers.pop(0)))
    tray.request_quit()
    assert quits == [1]
    tray.start_run(["apply"])
    answers[:] = [tray_app.QMessageBox.StandardButton.No, tray_app.QMessageBox.StandardButton.Yes]
    tray.request_quit()
    assert quits == [1]
    tray.request_quit()
    assert quits == [1, 1]
    cli.streams[-1].finish(0)
    tray.request_quit()
    assert quits == [1, 1, 1]


def test_startup_asks_status_once_and_refresh_waits_for_the_answer(tray, cli):
    assert [args for args, _ in cli.calls] == [["status", "--json"]]
    assert cli.timeouts == [process.READ_TIMEOUT_MS]
    tray.refresh()
    assert len(cli.calls) == 1
    cli.finish(0, 0, '{"schema": 1, "current_run": null, "last_run": null}')
    tray.refresh()
    assert len(cli.calls) == 2


def test_failed_status_shows_the_clis_last_stderr_line_and_busy_does_not(tray, cli):
    cli.finish(0, 1, err=f"noise\n{RUNTIME_MISSING}\n")
    assert tray.view.headline == RUNTIME_MISSING
    assert tray.tray.toolTip() == f"tenon: {RUNTIME_MISSING}"
    tray.refresh()
    cli.finish(1, 75, err="pid 7 holds the lock")
    assert tray.view.headline == "No run recorded yet"


def test_a_missing_cli_shows_in_the_headline(tray, cli):
    cli.finish(0, NOT_INSTALLED_CODE, err=NOT_INSTALLED)
    assert tray.view.headline == NOT_INSTALLED


def test_status_warnings_reach_the_tray_headline(tray, cli):
    cli.finish(0, 0, '{"schema": 1, "current_run": null, "last_run": null, "warnings": ["last-run.json is unreadable"]}')
    assert tray.view.headline == "last-run.json is unreadable" and tray.report is not None


def test_log_window_follows_the_current_run_log(qt, tmp_path, monkeypatch):
    monkeypatch.setattr(tray_app, "LOG_DIR", tmp_path)
    (tmp_path / "20260102-000000-check.log").write_text("newest\n")
    running = tmp_path / "20260101-000000-apply.log"
    running.write_text("mine\n")
    window = tray_app.LogWindow()
    window.current = running
    window.refresh()
    assert window.toPlainText() == "mine\n"
