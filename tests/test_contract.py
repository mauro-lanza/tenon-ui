"""Runs the real tenon CLI from the sibling engine checkout against a scratch HOME and checks that the JSON and exit
codes the UI depends on are what its parsers read. Without the engine checkout (TENON_ENGINE, default ../tenon) or its
runtime (TENON_RUNTIME_BIN, default ~/.local/share/tenon/runtime/bin; read only, never written) it skips locally and
fails when CI is set."""

import json
import os
import platform
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from tenon_ui import state

pytestmark = pytest.mark.allow_real_processes

ENGINE = Path(os.environ.get("TENON_ENGINE", Path(__file__).resolve().parents[2] / "tenon"))
RUNTIME_BIN = Path(os.environ.get("TENON_RUNTIME_BIN", Path.home() / ".local/share/tenon/runtime/bin"))
GIT_IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str


class Engine:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = {**os.environ, **GIT_IDENTITY, "HOME": str(root / "home")}

    def tenon(self, *args: str, stdin: str = "", path_first: Path | None = None) -> Result:
        """`path_first` is a directory of stub programs that shadow the real ones for this call."""
        env = {**self.env, "PATH": f"{path_first}:{self.env['PATH']}"} if path_first else self.env
        done = subprocess.run([str(self.root / "bin/tenon"), *args], env=env, capture_output=True, text=True,
                              input=stdin, timeout=120)
        return Result(done.returncode, done.stdout, done.stderr)


def git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), *args], env={**os.environ, **GIT_IDENTITY}, check=True, capture_output=True)


def make_layer(root: Path) -> Path:
    layer = root / "src/alpha"
    layer.mkdir(parents=True)
    (layer / "layer.yml").write_text("name: alpha\nschema_version: 2\n")
    (layer / "capabilities.yml").write_text(
        "capabilities:\n  - {id: cap-a, desc: A tool, platforms: [Darwin, Linux]}\n"
        "  - {id: cap-b, desc: B tool, platforms: [Darwin, Linux]}\n")
    (layer / "questions.yml").write_text(
        "questions:\n  - id: editor\n    type: select\n    desc: Editor\n    default: vim\n"
        "    options: [{value: vim}, {value: zed}]\n"
        "  - {id: note, type: text, desc: Note, default: hi}\n"
        "  - {id: flag, type: bool, desc: Flag, default: false}\n"
        "  - {id: quoted, type: bool, desc: Quoted, default: \"true\"}\n")
    (layer / "presets.yml").write_text(
        "presets:\n  - {id: starter, desc: Starter, capabilities: [cap-b], answers: {editor: zed}}\n")
    git(layer.parent, "init", "-q", "-b", "main", str(layer))
    git(layer, "add", "-A")
    git(layer, "commit", "-qm", "one")
    return layer


def unavailable(reason: str) -> None:
    """CI must run this test, so a missing engine or runtime there is a failure, not a skip."""
    (pytest.fail if os.environ.get("CI") else pytest.skip)(reason)


@pytest.fixture(scope="module")
def engine(tmp_path_factory) -> Engine:
    if not (ENGINE / "scripts/tenon_machine.py").exists():
        unavailable(f"no engine checkout at {ENGINE} (set TENON_ENGINE)")
    if not (RUNTIME_BIN / "ansible").exists():
        unavailable(f"no tenon runtime at {RUNTIME_BIN} (set TENON_RUNTIME_BIN; `tenon apply --tags runtime` installs it)")
    runtime_python = (RUNTIME_BIN / "ansible").read_text().splitlines()[0].removeprefix("#!")

    root = tmp_path_factory.mktemp("tenon")
    for sub in ("bin", "state", "logs", "home", "tools/ansible-core/bin"):
        (root / sub).mkdir(parents=True)
    subprocess.run([runtime_python, str(ENGINE / "tests/render-runner.py"), platform.system(), str(root),
                    str(root / "bin/tenon"), str(root / "cache")], check=True)
    wrapper = root / "tools/ansible-core/bin/python"
    wrapper.write_text(f'#!/bin/bash\nexec "{runtime_python}" "$@"\n')
    wrapper.chmod(0o755)
    (root / "bin/tenon-layers").symlink_to(ENGINE / "scripts/tenon-layers")
    (root / "bin/tenon_machine.py").symlink_to(ENGINE / "scripts/tenon_machine.py")
    (root / "bin/tenon-orphans").symlink_to(ENGINE / "scripts/tenon-orphans")
    (root / "pull").symlink_to(ENGINE)
    (root / "alpha-path").write_text(str(make_layer(root)))
    return Engine(root)


def test_version_reports_the_commit_and_runtime_state(engine):
    result = engine.tenon("version", "--json")
    version = state.parse_version(result.out)
    assert result.code == 0 and version is not None and version.commit
    assert version.runtime_behind in (True, False, None)


def test_layers_add_list_and_pin(engine):
    empty = engine.tenon("layers", "list", "--json")
    assert empty.code == 0 and state.parse_layers(empty.out) == []
    source = (engine.root / "alpha-path").read_text()
    added = engine.tenon(*state.add_layer_args("alpha", source, "", ""))
    assert added.code == 0, added.err
    layers = state.parse_layers(engine.tenon("layers", "list", "--json").out)
    assert layers == [state.Layer("alpha", source, 10, None, True)]
    assert engine.tenon(*state.pin_args("alpha", "main")).code == 0
    assert state.parse_layers(engine.tenon("layers", "list", "--json").out)[0].ref == "main"
    assert engine.tenon(*state.pin_args("alpha", "")).code == 0
    assert state.parse_layers(engine.tenon("layers", "list", "--json").out)[0].ref is None


def test_capabilities_read_and_select(engine):
    caps = state.parse_capabilities(engine.tenon("capabilities", "--json").out)
    assert [(c.id, c.desc, c.layer, c.selected, c.offerable) for c in caps] == [
        ("cap-a", "A tool", "alpha", False, True), ("cap-b", "B tool", "alpha", False, True)]
    (command,) = state.selection_commands(set(), {"cap-a"}, {c.id for c in caps})
    assert engine.tenon(*command).code == 0
    assert {c.id for c in state.parse_capabilities(engine.tenon("capabilities", "--json").out) if c.selected} == {"cap-a"}


def test_questions_read_and_answer(engine):
    questions = {q.id: q for q in state.parse_questions(engine.tenon("questions", "--json").out)}
    assert (questions["editor"].type, questions["editor"].options, questions["editor"].default,
            questions["editor"].layer, questions["editor"].answer) == ("select", ("vim", "zed"), "vim", "alpha", None)
    assert engine.tenon(*state.answer_args("editor", "zed")).code == 0
    assert engine.tenon(*state.answer_args("note", "-dash")).code == 0
    answered = {q.id: q.answer for q in state.parse_questions(engine.tenon("questions", "--json").out)}
    assert answered == {"editor": "zed", "note": "-dash", "flag": None, "quoted": None}


def test_bool_defaults_arrive_as_lowercase_text(engine):
    raw = json.loads(engine.tenon("questions", "--json").out)["questions"]
    assert {q["id"]: q["default"] for q in raw if q["type"] == "bool"} == {"flag": "false", "quoted": "true"}
    parsed = {q.id: q.default for q in state.parse_questions(engine.tenon("questions", "--json").out)}
    assert (parsed["flag"], parsed["quoted"]) == ("false", "true")
    assert engine.tenon(*state.answer_args("flag", "true")).code == 0
    assert engine.tenon(*state.answer_args("flag", "True")).code == state.EXIT_USAGE
    assert {q.id: q.answer for q in state.parse_questions(engine.tenon("questions", "--json").out)}["flag"] == "true"


def test_usage_errors_exit_64_with_the_clis_text(engine):
    result = engine.tenon(*state.answer_args("editor", "emacs"))
    assert result.code == state.EXIT_USAGE == 64
    assert "is not one of the options" in state.failure_message(result.code, result.err)
    assert state.password_outcome(result.code) == "error"


@contextmanager
def held_lock(engine: Engine):
    """Holds run.lock's flock from a live process, as a running tenon would; yields its pid."""
    lock = engine.root / "state/run.lock"
    code = "import fcntl, os, sys, time; f = open(sys.argv[1], 'a'); fcntl.flock(f, fcntl.LOCK_EX); f.truncate(0); f.write(str(os.getpid())); f.flush(); print('held', flush=True); time.sleep(60)"
    holder = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    try:
        yield holder.pid
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()


def test_a_held_lock_exits_75(engine):
    with held_lock(engine):
        result = engine.tenon(*state.answer_args("editor", "vim"))
    assert result.code == state.EXIT_BUSY == 75
    assert state.failure_message(result.code, result.err) == state.BUSY_MESSAGE
    assert state.password_outcome(result.code) == "busy"


def test_status_carries_the_fields_the_view_reads(engine):
    report = state.parse_report(engine.tenon("status", "--json").out)
    assert report["schema"] == state.SCHEMA_VERSION and "schema_version" not in report
    for field in ("current_run", "stale", "days_since_success", "schedule", "orphans", "last_run"):
        assert field in report
    assert report["current_run"] is None and report["last_run"] is None and state.orphan_count(report) == 0
    assert state.load_view(report, engine.root / "state").health is state.Health.UNKNOWN


def test_last_run_fields_drive_the_view(engine):
    last_run = engine.root / "state/last-run.json"
    last_run.write_text(json.dumps({"schema_version": 1, "mode": "check", "result": "ok", "partial": False,
                                    "finished": "2026-01-02T03:04:05+0000", "duration_seconds": 3.5,
                                    "changed": [{"task": "t", "dest": "/a"}], "failed": []}))
    try:
        report = state.parse_report(engine.tenon("status", "--json").out)
    finally:
        last_run.unlink()
    view = state.load_view(report, engine.root / "state")
    assert (view.health, view.changed, "3.5s" in view.last_run) == (state.Health.DRIFT, ("/a",), True)


def test_an_unreadable_last_run_is_a_warning_the_view_shows(engine):
    last_run = engine.root / "state/last-run.json"
    last_run.write_text("{not json")
    try:
        result = engine.tenon("status", "--json")
    finally:
        last_run.unlink()
    report = state.parse_report(result.out)
    assert result.code == 0 and report["last_run"] is None and report["warnings"]
    view = state.load_view(report, engine.root / "state")
    assert view.headline == report["warnings"][0] != "No run recorded yet"


def test_a_missing_runtime_exits_1_with_a_one_line_message(engine):
    python = engine.root / "tools/ansible-core/bin/python"
    hidden = python.with_name("python.off")
    python.rename(hidden)
    try:
        result = engine.tenon("status", "--json")
    finally:
        hidden.rename(python)
    assert result.code == 1 and result.out == ""
    assert len(result.err.strip().splitlines()) == 1 and "runtime is missing" in result.err
    assert state.status_problem(result.code, result.err) == result.err.strip()


def test_running_current_run_fields_drive_the_view(engine):
    progress = engine.root / "state/progress.jsonl"
    log = str(engine.root / "logs/x.log")
    with held_lock(engine) as pid:
        def current() -> dict:
            return state.parse_report(engine.tenon("status", "--json").out)["current_run"]

        progress.write_text("\n".join(json.dumps(line) for line in (
            {"schema_version": 1, "event": "start", "mode": "check", "run_id": f"{pid}-9", "started": "s", "log": log,
             "total_estimate": 40},
            {"schema_version": 1, "event": "task", "n": 10, "task": "Install foo"})) + "\n")
        running = current()
        assert (running["phase"], running["n"], running["total"], running["task"], running["mode"], running["log"]) == (
            "running", 10, 40, "Install foo", "check", log)
        view = state.build_view({"current_run": running}, [], None)
        assert (view.health, view.percent, view.detail, view.current_log) == (
            state.Health.RUNNING, 25, "Install foo", Path(log))

        os.utime(progress, (0, 0))
        stalled = current()
        assert stalled["phase"] == "stalled"
        assert state.build_view({"current_run": stalled}, [], None).health is state.Health.STALLED

        progress.write_text(json.dumps({"event": "start", "mode": "apply", "run_id": "1-1", "total_estimate": 40}) + "\n"
                            + json.dumps({"event": "task", "n": 5, "task": "previous run"}) + "\n")
        launching = current()
        assert (launching["phase"], launching["n"], launching["task"], launching["total"]) == ("launching", 0, None, None)
        view = state.build_view({"current_run": launching}, [], None)
        assert (view.health, view.percent, view.detail, view.indeterminate) == (state.Health.RUNNING, None, "", True)
    progress.unlink()


def test_orphans_list_parses(engine):
    result = engine.tenon("orphans", "--json")
    assert result.code == 0 and state.parse_orphans(result.out) == []


def test_the_engines_bootstrap_takes_the_bundle_stamp_and_still_parses(engine, tmp_path):
    from test_build import stamp_bootstrap

    stamped = tmp_path / "bootstrap.sh"
    stamped.write_text(stamp_bootstrap.stamp((ENGINE / "bootstrap.sh").read_text(), "acme", "v9.9.9"))
    text = stamped.read_text()
    assert 'ORCH_OWNER="${BOOTSTRAP_OWNER:-acme}"' in text and 'REPO_BRANCH="${BOOTSTRAP_BRANCH:-v9.9.9}"' in text
    assert subprocess.run(["bash", "-n", str(stamped)]).returncode == 0
    assert (ENGINE / "scripts/askpass").exists()


def sudo_stub(engine: Engine, name: str, body: str) -> Path:
    directory = engine.root / "stubs" / name
    directory.mkdir(parents=True)
    (directory / "sudo").write_text(f"#!/bin/sh\ncat > /dev/null\n{body}\n")
    (directory / "sudo").chmod(0o755)
    return directory


def password_command() -> tuple[str, ...]:
    """A command that checks a piped sudo password before doing anything else, on this platform."""
    if platform.system() == "Darwin":
        return ("orphans", "remove", "--password-stdin", "no-such-orphan")
    return ("apply", "--password-stdin")


def test_a_wrong_sudo_password_exits_65_and_a_right_one_does_not(engine):
    wrong = engine.tenon(*password_command(), stdin="wrong\n", path_first=sudo_stub(engine, "refuses", "exit 1"))
    assert wrong.code == state.EXIT_BAD_PASSWORD == 65
    assert "incorrect sudo password" in wrong.err
    assert state.password_outcome(wrong.code) == "retry"
    right = engine.tenon(*password_command(), stdin="right\n", path_first=sudo_stub(engine, "accepts", "exit 0"))
    assert right.code != state.EXIT_BAD_PASSWORD


CLI_READS = (("version", "--json"), ("status", "--json"), ("capabilities", "--json"), ("layers", "list", "--json"),
             ("questions", "--json"), ("orphans", "--json"))


@pytest.mark.parametrize("command", CLI_READS, ids=" ".join)
def test_every_cli_output_the_ui_reads_carries_the_uis_schema(engine, command):
    result = engine.tenon(*command)
    assert result.code == 0, result.err
    assert json.loads(result.out)["schema"] == state.SCHEMA_VERSION


STATE_FILE_CONSTANTS = {"last_run": ("STATE_SCHEMA_VERSION", state.LAST_RUN_SCHEMA_VERSION),
                        "manifest": ("MANIFEST_SCHEMA_VERSION", state.MANIFEST_SCHEMA_VERSION),
                        "history": ("HISTORY_SCHEMA_VERSION", state.HISTORY_SCHEMA_VERSION)}


def test_the_state_file_versions_the_ui_reads_match_the_engines(engine):
    reported = json.loads(engine.tenon("version", "--json").out)["state_schemas"]
    source = (ENGINE / "callback_plugins/tenon_state.py").read_text()
    for artifact, (constant, supported) in STATE_FILE_CONSTANTS.items():
        in_source = int(re.search(rf"^{constant} = (\d+)$", source, re.MULTILINE).group(1))
        assert reported[artifact] == in_source == supported, artifact


def test_presets_list_and_prefill_the_setup(engine):
    result = engine.tenon("presets", "--json")
    presets = state.parse_presets(result.out)
    assert result.code == 0 and [(p.id, p.desc, p.layer) for p in presets] == [("starter", "Starter", "alpha")]
    applied = engine.tenon(*state.preset_args("starter"))
    report = json.loads(applied.out)
    assert applied.code == 0 and report["schema"] == state.SCHEMA_VERSION and report["written"] is True
    assert report["answers"]["editor"] == "zed" and report["selected_capabilities"] == ["cap-b"]
    assert engine.tenon(*state.preset_args("no-such-preset")).code == state.EXIT_USAGE


@pytest.mark.skipif(platform.system() != "Darwin", reason="the first run is macOS-only")
def test_macos_apply_takes_no_password_so_the_welcome_window_runs_it_plain(engine):
    refused = engine.tenon("apply", "--password-stdin", stdin="pw\n")
    assert refused.code == state.EXIT_USAGE and "not used on this platform" in refused.err
