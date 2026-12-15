import json
from pathlib import Path

from tenon_ui.state import (Health, add_layer_args, answer_args, build_view, failure_message, listed_capabilities,
                            parse_presets, preset_args,
                            next_log_chunk, parse_capabilities, parse_layers, parse_questions, parse_report,
                            parse_version, password_outcome, pin_args, read_jsonl, remove_layer_args, schedule_line,
                            selection_commands, status_problem)


def test_schedule_line_password_outcome_and_selection_diff():
    assert schedule_line({"schedule": {"upgrade": "11:00", "check": "12:00"}}) == "Next: upgrade 11:00 \u00b7 check 12:00"
    assert schedule_line({"schedule": None}) == schedule_line(None) == ""
    assert [password_outcome(c) for c in (0, 1, 64, 65, 75)] == ["done", "done", "error", "retry", "busy"]
    assert selection_commands({"a", "b"}, {"a", "b"}, {"a", "b"}) == []
    assert selection_commands({"a"}, {"c", "b"}, {"a", "b", "c"}) == [["capabilities", "select", "b", "c"],
                                                                      ["capabilities", "deselect", "a"]]
    assert parse_capabilities("nope") is None
    assert parse_capabilities('{"capabilities":[{"id":"x"}]}') is None


def test_offerable_parsing_listing_and_selection_guard():
    rows = ('{"capabilities":[{"id":"old","selected":true,"active":false},'
            '{"id":"mac","selected":true,"active":false,"offerable":false},'
            '{"id":"gone","selected":false,"active":false,"offerable":false}]}')
    caps = parse_capabilities(rows)
    assert {c.id: c.offerable for c in caps} == {"old": True, "mac": False, "gone": False}
    shown, hidden = listed_capabilities(caps)
    assert sorted(c.id for c in shown) == ["mac", "old"] and hidden == 1
    assert selection_commands({"mac"}, {"mac", "gone"}, {"old"}) == []
    assert selection_commands({"mac"}, set(), {"old"}) == [["capabilities", "deselect", "mac"]]


def test_layers_questions_and_version_parsing():
    layers = parse_layers('{"schema": 1, "layers": [{"name": "a", "repo": "r", "priority": 10, "ref": null, "synced": true},'
                          '{"name": "b", "repo": "s", "priority": 20, "ref": "v1", "synced": false}]}')
    assert [(l.name, l.priority, l.ref, l.synced) for l in layers] == [("a", 10, None, True), ("b", 20, "v1", False)]
    questions = parse_questions('{"schema": 1, "questions": [{"id": "e", "type": "select", "desc": "E", "default": "vim", '
                                '"options": ["vim", "zed"], "validate": null, "layer": "a", "answer": null},'
                                '{"id": "f", "type": "bool", "desc": "F", "default": false, "options": null, "layer": "a", "answer": "true"}]}')
    assert [q.shown_answer for q in questions] == ["vim (default)", "true"]
    assert questions[0].options == ("vim", "zed") and questions[1].options == ()
    version = parse_version('{"schema": 1, "engine": {"commit": "0123456789abcdef"}, "runtime": {"behind": true}}')
    assert "0123456789ab" in version.line and "tenon apply --tags runtime" in version.line
    assert "behind" not in parse_version('{"schema": 1, "engine": {"commit": "x"}, "runtime": {"behind": null}}').line
    for text in ("", "nope", '{"layers": [{"name": "a"}]}', '{"schema": 2, "layers": []}'):
        assert parse_layers(text) is None
    assert parse_questions('{"schema": 2, "questions": []}') is None and parse_version("[]") is None


def test_json_booleans_become_lowercase_text():
    rows = ('{"questions": [{"id": "t", "type": "bool", "default": true, "answer": false},'
            '{"id": "s", "type": "bool", "default": "false", "answer": null}]}')
    on, off = parse_questions(rows)
    assert (on.default, on.answer, off.default, off.answer) == ("true", "false", "false", None)


def test_write_commands_and_failure_messages():
    assert add_layer_args("a", "r", "", "") == ["layers", "add", "--json", "--", "a", "r"]
    assert add_layer_args("a", "r", "5", "v1") == ["layers", "add", "--json", "--priority", "5", "--ref", "v1", "--", "a", "r"]
    assert pin_args("a", "v1") == ["layers", "pin", "--json", "--", "a", "v1"]
    assert pin_args("a", "") == ["layers", "pin", "--json", "--unpin", "--", "a"]
    assert remove_layer_args("a") == ["layers", "remove", "--json", "--", "a"]
    assert answer_args("e", "-x") == ["answer", "--json", "--", "e", "-x"]
    assert preset_args("starter") == ["setup", "--json", "--preset", "starter"]
    presets = parse_presets('{"schema": 1, "dropped": [], "presets": [{"id": "a", "desc": "A", "layer": "l"}, {"id": "b"}]}')
    assert [(p.id, p.desc, p.layer) for p in presets] == [("a", "A", "l"), ("b", "", "")]
    assert parse_presets('{"schema": 2, "presets": []}') is None and parse_presets("nope") is None
    assert failure_message(75, "pid 1 holds the lock") == "tenon is busy, try again"
    assert failure_message(64, "a\nbad value\n") == "a\nbad value"
    assert failure_message(2, "") == "tenon exited with 2"


def test_log_chunk_growth_partial_line_replacement_and_empty(tmp_path):
    assert next_log_chunk(tmp_path, None, 0) == (None, 0, "", False)
    first = tmp_path / "20260101-000000-apply.log"
    first.write_text("a\nb")
    log, offset, text, replaced = next_log_chunk(tmp_path, None, 0)
    assert (log, offset, text, replaced) == (first, 2, "a\n", True)
    first.write_text("a\nb\nc\n")
    assert next_log_chunk(tmp_path, first, offset) == (first, 6, "b\nc\n", False)
    assert next_log_chunk(tmp_path, first, 6) == (first, 6, "", False)
    second = tmp_path / "20260102-000000-check.log"
    second.write_text("x\n")
    assert next_log_chunk(tmp_path, first, 6) == (second, 2, "x\n", True)
    second.write_text("")
    assert next_log_chunk(tmp_path, second, 2) == (second, 0, "", True)


def run(mode="apply", result="ok", changed=(), failed=(), **extra):
    return {"last_run": {"mode": mode, "result": result, "finished": "2026-11-25T13:28:19+0100",
                         "duration_seconds": 30.5, "changed": list(changed),
                         "failed": list(failed)}, **extra}


def test_ok():
    view = build_view(run(), [], None)
    assert view.health is Health.OK
    assert "30.5s" in view.last_run


def test_apply_changes_are_not_drift():
    assert build_view(run(changed=[{"item": "x"}]), [], None).health is Health.OK


def test_check_changes_are_drift():
    view = build_view(run("check", changed=[{"dest": "/a"}, {"item": "b"}]), [], None)
    assert view.health is Health.DRIFT
    assert view.changed == ("/a", "b")


def test_failed_beats_stale():
    view = build_view(run(result="failed", failed=[{"task": "t"}], stale=True), [], None)
    assert view.health is Health.FAILED
    assert view.failed == ("t",)


def test_stale_comes_from_the_engine_flag():
    view = build_view(run(stale=True, days_since_success=5), [], None)
    assert view.health is Health.STALE
    assert "5 days" in view.headline
    assert build_view(run(days_since_success=99), [], None).health is Health.OK


def test_parse_report():
    assert parse_report('{"stale": false}') == {"stale": False}
    for bad in ("", "not json", "[1]", "null"):
        assert parse_report(bad) is None


def test_no_report():
    assert build_view(None, [], None).health is Health.UNKNOWN


def test_manifest_and_log(tmp_path: Path):
    log = tmp_path / "run.log"
    log.write_text("")
    history = [{"log": str(log)}, {"log": str(tmp_path / "pruned.log")}]
    view = build_view(run(), history, {"files": [1, 2]})
    assert view.log == log
    assert view.managed == "Manages 2 files"


def test_recent_runs_newest_first_with_log_only_when_it_exists(tmp_path: Path):
    log = tmp_path / "run.log"
    log.write_text("")
    history = [{"finished": "2026-11-24T09:00:01", "result": "ok", "duration_seconds": 5,
                "changed": 0, "log": str(tmp_path / "pruned.log"), "merge": {"vars": {"packages": ["a"]}, "files": 2}},
               {"finished": "2026-11-25T09:00:01", "result": "failed", "duration_seconds": 7,
                "changed": 2, "partial": True, "log": str(log)}]
    rows = build_view(run(), history, None).runs
    assert rows[0].text == "2026-11-25 09:00*  failed  7s  (2 changed)"
    assert rows[0].log == log
    assert rows[1].text == "2026-11-24 09:00  ok  5s  (0 changed)"
    assert rows[1].log is None


def test_partial_is_reported():
    report = run()
    report["last_run"]["partial"] = True
    assert build_view(report, [], {"files": []}).partial


def test_changed_list_is_capped_with_remainder():
    view = build_view(run("check", changed=[{"item": str(i)} for i in range(13)]), [], None)
    assert len(view.changed) == 10 and view.changed_more == 3


def test_read_jsonl_skips_partial_line(tmp_path: Path):
    path = tmp_path / "p.jsonl"
    path.write_text(json.dumps({"a": 1}) + "\n{\"b\":")
    assert read_jsonl(path) == [{"a": 1}]
    assert read_jsonl(tmp_path / "missing") == []


def current(**fields):
    return {"schema": 1, "current_run": {"mode": "apply", "phase": "running", "total": 10, "n": 4,
                                                 "task": "t", "log": "/l.log", **fields}}


def test_current_run_drives_running_and_percent():
    view = build_view(current(), [], None)
    assert (view.health, view.percent, view.indeterminate, view.current_log) == (Health.RUNNING, 40, False, Path("/l.log"))
    assert build_view({"schema": 1, "current_run": None}, [], None).health is Health.UNKNOWN


def test_indeterminate_for_launching_flag_or_unknown_total_and_stalled_is_distinct():
    for report in (current(phase="launching"), current(indeterminate=True), current(total=0)):
        view = build_view(report, [], None)
        assert view.indeterminate and view.percent is None
    stalled = build_view(current(phase="stalled"), [], None)
    assert stalled.health is Health.STALLED and "stalled" in stalled.headline


def test_the_view_shows_what_the_engine_reports_even_when_fields_are_null():
    report = {"schema": 1, "current_run": {"mode": "apply", "phase": "launching", "n": 0, "task": None, "total": None}}
    view = build_view(report, [], None)
    assert (view.health, view.percent, view.detail, view.indeterminate) == (Health.RUNNING, None, "", True)


def test_lock_just_taken_reports_all_nulls_as_running_indeterminate(tmp_path):
    report = {"schema": 1, "current_run": {"run_id": None, "mode": None, "started": None, "log": None,
                                                   "task": None, "n": 0, "total": None}}
    view = build_view(report, [], None)
    assert (view.health, view.percent, view.indeterminate, view.current_log) == (Health.RUNNING, None, True, None)
    newest = tmp_path / "20260101-000000-apply.log"
    newest.write_text("x\n")
    assert next_log_chunk(tmp_path, None, 0, view.current_log) == (newest, 2, "x\n", True)


def test_unknown_schema_asks_for_an_update():
    report = {"schema": 2}
    view = build_view(report, [], None)
    assert view.health is Health.UNKNOWN and "Update tenon-ui" in view.headline
    assert parse_capabilities('{"schema_version": 2, "capabilities": []}') is not None
    assert parse_capabilities('{"schema": 2, "capabilities": []}') is None


def test_status_warnings_and_problems_reach_the_headline():
    unread = {"schema": 1, "current_run": None, "last_run": None, "warnings": ["last-run.json is unreadable", "b"]}
    assert build_view(unread, [], None).headline == "last-run.json is unreadable"
    ok = build_view({**run(), "warnings": ["w1"]}, [], None)
    assert (ok.health, ok.headline, ok.detail) == (Health.OK, "In sync, no drift", "w1")
    broken = build_view(None, [], None, "tenon: the runtime is missing")
    assert (broken.health, broken.headline) == (Health.UNKNOWN, "tenon: the runtime is missing")
    assert status_problem(1, "a\ntenon: the runtime is missing\n") == "tenon: the runtime is missing"
    assert status_problem(2, "") == "tenon exited with 2" and status_problem(75, "busy") == ""


def test_a_newer_cli_schema_is_refused_with_the_update_message_by_every_reader():
    from tenon_ui.pages import read_failure
    from tenon_ui.process import CliResult
    from tenon_ui.state import UPDATE_MESSAGE, parse_orphans

    newer = {"capabilities": parse_capabilities, "layers": parse_layers, "questions": parse_questions,
             "orphans": parse_orphans}
    for key, parse in newer.items():
        text = json.dumps({"schema": 2, key: []})
        assert parse(text) is None
        assert read_failure(CliResult(0, text, ""), parse(text)) == UPDATE_MESSAGE
        assert parse(json.dumps({"schema": 1, key: []})) == []
    assert parse_version('{"schema": 2, "engine": {"commit": "x"}, "runtime": {"behind": false}}') is None
    view = build_view({"schema": 2, "current_run": None, "last_run": None}, [], None)
    assert (view.health, view.headline) == (Health.UNKNOWN, UPDATE_MESSAGE)


def test_state_files_newer_than_the_ui_reads_are_refused_or_skipped():
    from tenon_ui.state import (HISTORY_SCHEMA_VERSION, LAST_RUN_SCHEMA_VERSION, MANIFEST_SCHEMA_VERSION,
                                UPDATE_MESSAGE)

    newer_run = run()
    newer_run["last_run"]["schema_version"] = LAST_RUN_SCHEMA_VERSION + 1
    assert build_view(newer_run, [], None).headline == UPDATE_MESSAGE
    current_run = run()
    current_run["last_run"]["schema_version"] = LAST_RUN_SCHEMA_VERSION
    assert build_view(current_run, [], None).health is Health.OK

    manifest = {"files": [1, 2], "schema_version": MANIFEST_SCHEMA_VERSION}
    assert build_view(run(), [], manifest).managed == "Manages 2 files"
    assert build_view(run(), [], {**manifest, "schema_version": MANIFEST_SCHEMA_VERSION + 1}).managed == ""

    line = {"finished": "2026-11-25T09:00:01", "result": "ok", "duration_seconds": 5, "changed": 0}
    history = [{**line, "schema_version": HISTORY_SCHEMA_VERSION}, {**line, "schema_version": HISTORY_SCHEMA_VERSION + 1}]
    assert len(build_view(run(), history, None).runs) == 1


def test_log_chunk_prefers_current_log(tmp_path):
    (tmp_path / "2-new.log").write_text("n\n")
    mine = tmp_path / "1-mine.log"
    mine.write_text("m\n")
    assert next_log_chunk(tmp_path, None, 0, mine)[:3] == (mine, 2, "m\n")
