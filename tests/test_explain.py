import json
from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from tenon_ui import pages
from tenon_ui.process import CliResult
from tenon_ui.state import UPDATE_MESSAGE, explain_args, parse_explain

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / f"explain-{name}.json").read_text()


def synthetic(*actions: str) -> str:
    definitions = [{"layer": f"l{n}", "file": "vars.yml", "action": a, "value": {"n": n}} for n, a in enumerate(actions)]
    return json.dumps({"schema": 1, "key": "k", "matches": [{"kind": "entry", "value": {"n": 0}, "definitions": definitions}]})


def test_parses_a_question_a_var_and_a_snippet():
    question = parse_explain(fixture("editor"))
    assert question.key == "editor" and question.matches[0].kind == "question"
    assert [(d.layer, d.file, d.action) for d in question.matches[0].definitions] == [("public", "questions.yml", "set")]

    var = parse_explain(fixture("opencode_permissions"))
    assert [(d.layer, d.action) for d in var.matches[0].definitions] == [("work", "append"), ("public", "set")]
    assert var.matches[0].value.startswith('[{"action": "shell"')

    snippet = parse_explain(fixture("snippet_00-path_zsh"))
    assert snippet.matches[0].kind == "snippet" and snippet.matches[0].definitions[0].file == "files/shell/00-path.zsh.j2"


def test_long_values_are_shortened():
    repositories = parse_explain(fixture("repositories"))
    assert [d.layer for d in repositories.matches[0].definitions] == ["work", "personal"]
    assert all(len(d.value) <= 300 for d in repositories.matches[0].definitions)


def test_disable_and_lock_bypass_are_flagged():
    definitions = parse_explain(synthetic("lock-bypass", "disable", "override", "set")).matches[0].definitions
    assert [d.flagged for d in definitions] == [True, True, False, False]


def test_schema_too_new_and_garbage_do_not_parse():
    assert parse_explain('{"schema": 2, "key": "k", "matches": []}') is None
    assert parse_explain("not json") is None
    assert parse_explain('{"schema": 1, "key": "k"}') is None


def test_arguments_end_options_before_the_key():
    assert explain_args("-x") == ["explain", "--json", "--", "-x"]


NO_SUCH_KEY_ERR = ("ERROR: nothing named 'nosuchkey': no layer declares a capability, question or preset with that id, "
                   "sets that var or supplies that `file:<key>` or `snippet:<name>`")


def test_unknown_key_shows_the_cli_stderr_as_is(qt, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    pages.on_explained(None, CliResult(64, "", NO_SUCH_KEY_ERR + "\n"))
    assert shown == [NO_SUCH_KEY_ERR]


def test_schema_too_new_shows_the_update_hint(qt, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a: shown.append(a[2])))
    pages.on_explained(None, CliResult(0, '{"schema": 2, "key": "k", "matches": []}', ""))
    assert shown == [UPDATE_MESSAGE]


def test_dialog_lists_definitions_winner_first_with_flags(qt):
    dialog = pages.ExplainDialog(None, parse_explain(synthetic("lock-bypass", "set")))
    heading = dialog.tree.topLevelItem(0)
    assert [heading.child(i).text(2) for i in range(2)] == ["lock-bypass (winner)", "set"]
    assert heading.child(0).foreground(0) != heading.child(1).foreground(0)


def test_context_action_runs_the_cli_and_opens_the_dialog(qt, cli, monkeypatch):
    opened = []
    monkeypatch.setattr(pages.ExplainDialog, "exec", lambda self: opened.append(self.windowTitle()))
    class FakeMenu:
        def __init__(self, parent):
            self.actions = []

        def addAction(self, text, callback):
            self.actions.append(callback)

        def exec(self, position):
            self.actions[0]()

    monkeypatch.setattr(pages, "QMenu", FakeMenu)
    page = pages.QuestionsPage(cli)
    page.on_loaded(CliResult(0, '{"schema": 1, "questions": [{"id": "editor", "type": "text", "desc": "", '
                                '"default": null, "options": [], "layer": "a", "answer": null}]}', ""))
    page.tree.customContextMenuRequested.emit(page.tree.visualItemRect(page.tree.topLevelItem(0)).center())
    assert cli.calls[-1][0] == ["explain", "--json", "--", "editor"]
    cli.finish(len(cli.calls) - 1, 0, out=fixture("editor"))
    assert opened == ["Where does 'editor' come from?"]
