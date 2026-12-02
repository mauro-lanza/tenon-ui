import os
import sys
import time

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import shiboken6
from PySide6.QtCore import QEvent, QProcess, Qt
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from tenon_ui import pages
from tenon_ui.state import UPDATE_MESSAGE

CAPS = ('{"capabilities":[{"id":"b","desc":"B tool","layer":"public","selected":false,"active":false},'
        '{"id":"a","desc":"A tool","layer":"public","selected":true,"active":true}]}')
LAYERS = ('{"schema": 1, "layers": [{"name": "a", "repo": "r", "priority": 10, "ref": null, "synced": true},'
          '{"name": "b", "repo": "s", "priority": 20, "ref": "v1", "synced": true}]}')
QUESTIONS = ('{"schema": 1, "questions": [{"id": "editor", "type": "select", "desc": "Editor", "default": "vim", '
             '"options": ["vim", "zed"], "layer": "a", "answer": null},'
             '{"id": "email", "type": "text", "desc": "Email", "default": "a@b.c", "options": null, "layer": "a", "answer": "x@y.z"}]}')


def capabilities_page(cli):
    QApplication.instance() or QApplication([])
    return pages.CapabilitiesPage(cli, lambda: None)


def test_capabilities_list_filter_and_diff_the_selection(cli):
    page = capabilities_page(cli)
    page.show_capabilities(pages.parse_capabilities(CAPS))
    assert [page.tree.topLevelItem(i).text(0) for i in range(2)] == ["a", "b"]
    assert page.tree.topLevelItem(0).text(3) == "active"
    page.tree.topLevelItem(1).setCheckState(0, Qt.CheckState.Checked)
    page.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
    assert pages.selection_commands(page.selected, page.wanted(), page.offerable) == [
        ["capabilities", "select", "b"], ["capabilities", "deselect", "a"]]
    page.filter.setText("A tool")
    assert not page.tree.topLevelItem(0).isHidden() and page.tree.topLevelItem(1).isHidden()


def test_capabilities_grey_selected_unavailable_and_block_reticking(cli):
    page = capabilities_page(cli)
    page.show_capabilities(pages.parse_capabilities(
        '{"capabilities":[{"id":"m","layer":"p","selected":true,"active":false,"offerable":false},'
        '{"id":"h","layer":"p","selected":false,"active":false,"offerable":false}]}'))
    assert page.tree.topLevelItemCount() == 1 and "1 for other systems hidden" in page.status.text()
    item = page.tree.topLevelItem(0)
    assert item.text(3) == "Not available on this system"
    item.setCheckState(0, Qt.CheckState.Unchecked)
    item.setCheckState(0, Qt.CheckState.Checked)
    assert item.checkState(0) is Qt.CheckState.Unchecked


def test_capabilities_save_runs_the_diff_then_offers_a_run(cli, monkeypatch):
    applied = []
    QApplication.instance() or QApplication([])
    page = pages.CapabilitiesPage(cli, lambda: applied.append(1))
    page.show_capabilities(pages.parse_capabilities(CAPS))
    page.tree.topLevelItem(1).setCheckState(0, Qt.CheckState.Checked)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page.save()
    assert cli.calls[-1][0] == ["capabilities", "select", "b"]
    cli.finish(0, 0)
    assert cli.calls[-1][0] == ["capabilities", "--json"] and applied == [1]


def test_failed_write_shows_the_cli_text_and_busy_shows_the_retry_hint(cli, monkeypatch):
    page = capabilities_page(cli)
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(("critical", a[2]))))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a: shown.append(("information", a[2]))))
    page.show_capabilities(pages.parse_capabilities(CAPS))
    page.tree.topLevelItem(1).setCheckState(0, Qt.CheckState.Checked)
    page.save()
    cli.finish(0, 64, err="unknown capability b\n")
    page.save()
    cli.finish(2, 75, err="pid 7 holds the lock")
    assert shown == [("critical", "unknown capability b"), ("information", "tenon is busy, try again")]
    assert page.apply_button.isEnabled()


def test_read_problems_are_reported_in_the_status(cli):
    page = capabilities_page(cli)
    page.on_loaded(pages.CliResult(-1, "", pages.NOT_INSTALLED))
    assert page.status.text() == "tenon is not installed"
    page.on_loaded(pages.CliResult(75, "", ""))
    assert page.status.text() == "tenon is busy, try again"
    page.on_loaded(pages.CliResult(0, '{"schema": 2, "capabilities": []}', ""))
    assert page.status.text() == UPDATE_MESSAGE
    page.on_loaded(pages.CliResult(0, "nope", ""))
    assert "Could not read" in page.status.text()


def test_layers_page_lists_and_writes_through_the_cli(cli, monkeypatch):
    QApplication.instance() or QApplication([])
    page = pages.LayersPage(cli)
    changed = []
    page.changed.connect(lambda: changed.append(1))
    page.on_loaded(pages.CliResult(0, LAYERS, ""))
    assert [page.tree.topLevelItem(i).text(0) for i in range(2)] == ["a", "b"]
    assert page.tree.topLevelItem(1).text(3) == "v1"

    page.tree.setCurrentItem(page.tree.topLevelItem(1))
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("", True)))
    page.pin()
    assert cli.calls[-1][0] == ["layers", "pin", "--json", "--unpin", "--", "b"]
    cli.finish(0, 0)
    assert changed == [1] and cli.calls[-1][0] == ["layers", "list", "--json"]

    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    page.remove()
    assert cli.calls[-1][0] == ["layers", "remove", "--json", "--", "b"]
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    cli.finish(len(cli.calls) - 1, 64, err="Layer 'b' is not in the manifest")
    assert shown == ["Layer 'b' is not in the manifest"] and changed == [1]


def test_add_layer_dialog_builds_the_cli_arguments(cli):
    QApplication.instance() or QApplication([])
    dialog = pages.AddLayerDialog(None)
    dialog.name.setText(" x ")
    dialog.repo.setText("git@h:o/x.git")
    dialog.ref.setText("v2")
    assert dialog.args() == ["layers", "add", "--json", "--ref", "v2", "--", "x", "git@h:o/x.git"]


def test_questions_page_shows_defaults_and_edits_through_answer(cli, monkeypatch):
    QApplication.instance() or QApplication([])
    page = pages.QuestionsPage(cli)
    page.on_loaded(pages.CliResult(0, QUESTIONS, ""))
    assert [page.tree.topLevelItem(i).text(3) for i in range(2)] == ["vim (default)", "x@y.z"]

    page.tree.setCurrentItem(page.tree.topLevelItem(0))
    monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *a, **k: ("zed", True)))
    page.edit()
    assert cli.calls[-1][0] == ["answer", "--json", "--", "editor", "zed"]
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    cli.finish(0, 64, err="'zed' is not one of the options")
    assert shown == ["'zed' is not one of the options"] and page.edit_button.isEnabled()
    assert cli.calls[-1][0] == ["questions", "--json"]

    page.tree.setCurrentItem(page.tree.topLevelItem(1))
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("n@m.o", False)))
    before = len(cli.calls)
    page.edit()
    assert len(cli.calls) == before


def executable(path, body):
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


def test_a_call_past_the_timeout_is_killed_and_the_buttons_come_back(tmp_path, monkeypatch):
    monkeypatch.undo()
    qt = QApplication.instance() or QApplication([])
    monkeypatch.setattr(pages, "CLI_TIMEOUT_MS", 200)
    runner = pages.CliRunner(executable(tmp_path / "tenon", "exec sleep 30"))
    page = pages.LayersPage(runner)
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    page.write(["layers", "remove", "x"])
    assert not any(button.isEnabled() for button in page.buttons.values())
    spin(qt, lambda: shown)
    assert shown == ["tenon did not respond"] and all(button.isEnabled() for button in page.buttons.values())
    spin(qt, lambda: not runner.findChildren(QProcess))


def test_closing_a_page_mid_call_kills_the_process_and_never_calls_back(tmp_path, monkeypatch, capfd):
    monkeypatch.undo()
    qt = QApplication.instance() or QApplication([])
    problems = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: problems.append(args))
    runner = pages.CliRunner(executable(tmp_path / "tenon", "exec sleep 30"))
    page = pages.QuestionsPage(runner)
    calls = []
    page.on_loaded = calls.append
    page.load()
    assert len(runner.findChildren(QProcess)) == 1
    shiboken6.delete(page)
    spin(qt, lambda: not runner.findChildren(QProcess))
    assert calls == [] and problems == []
    assert "destroyed" not in capfd.readouterr().err.lower()


def test_bool_questions_preselect_the_lowercase_current_value(cli, monkeypatch):
    QApplication.instance() or QApplication([])
    page = pages.QuestionsPage(cli)
    page.on_loaded(pages.CliResult(0, '{"schema": 1, "questions": [{"id": "f", "type": "bool", "desc": "F", '
                                      '"default": "false", "options": [], "layer": "a", "answer": null}]}', ""))
    asked = []
    monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *a, **k: asked.append(a[3:5]) or ("true", True)))
    page.tree.setCurrentItem(page.tree.topLevelItem(0))
    page.edit()
    assert asked == [(["true", "false"], 1)]
    assert cli.calls[-1][0] == ["answer", "--json", "--", "f", "true"]
