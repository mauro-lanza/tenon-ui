"""Reads tenon's CLI and state files and turns them into a display-ready `View`.

No Qt here, so it runs and tests without a display.
"""

import json
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

STATE_DIR = Path.home() / ".local/state/tenon"
CLI = Path.home() / ".local/bin/tenon"
LOG_DIR = Path.home() / ("Library/Logs/tenon" if sys.platform == "darwin" else ".local/state/tenon/logs")
LISTED_FAILED = 6
LISTED_CHANGED = 10
SCHEMA_VERSION = 1  # every CLI `--json` output carries this one `schema`
# The state files the UI reads itself are versioned apart from the CLI and from each other (`schema_version`).
LAST_RUN_SCHEMA_VERSION = 1
MANIFEST_SCHEMA_VERSION = 1
HISTORY_SCHEMA_VERSION = 1
UPDATE_MESSAGE = "Update tenon-ui: tenon reports a newer data format than this app reads"


class Health(Enum):
    UNKNOWN = "unknown"
    RUNNING = "running"
    STALLED = "stalled"
    OK = "ok"
    FAILED = "failed"
    DRIFT = "drift"
    STALE = "stale"


@dataclass(frozen=True)
class View:
    health: Health
    percent: int | None
    headline: str
    detail: str
    last_run: str
    failed: tuple[str, ...]
    changed: tuple[str, ...]
    sync: str
    managed: str
    log: Path | None
    partial: bool
    changed_more: int
    runs: tuple["RunRow", ...]
    schedule: str
    indeterminate: bool
    current_log: Path | None


@dataclass(frozen=True)
class Capability:
    id: str
    desc: str
    layer: str
    selected: bool
    active: bool
    offerable: bool = True


EXIT_USAGE = 64
EXIT_BAD_PASSWORD = 65
EXIT_BUSY = 75
BUSY_MESSAGE = "tenon is busy, try again"


def failure_message(code: int, err: str) -> str:
    """What to tell the user about a failed CLI call: busy has fixed wording, usage errors (64) carry the CLI's own text."""
    if code == EXIT_BUSY:
        return BUSY_MESSAGE
    return stderr_tail(err) or f"tenon exited with {code}"


def schedule_line(report: dict | None) -> str:
    schedule = (report or {}).get("schedule")
    if not schedule:
        return ""
    return "Next: " + " \u00b7 ".join(f"{name} {schedule[name]}" for name in ("upgrade", "check") if schedule.get(name))


def password_outcome(code: int) -> str:
    """What a privileged run's exit code asks of the UI: 'retry' (wrong password), 'error' (bad usage), 'busy' or 'done'."""
    return {EXIT_BAD_PASSWORD: "retry", EXIT_USAGE: "error", EXIT_BUSY: "busy"}.get(code, "done")


def schema_too_new(data: object) -> bool:
    """True when a CLI `--json` output carries a `schema` newer than this UI understands."""
    if not isinstance(data, dict):
        return False
    schema = data.get("schema")
    return isinstance(schema, int) and schema > SCHEMA_VERSION


def state_too_new(entry: object, supported: int) -> bool:
    """True when a state-file entry carries a `schema_version` newer than the UI's constant for that file."""
    version = entry.get("schema_version") if isinstance(entry, dict) else None
    return isinstance(version, int) and version > supported


def stderr_tail(text: str, lines: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def parse_capabilities(text: str) -> list[Capability] | None:
    """Parses `tenon capabilities --json`, sorted by layer then id; None when it is not that."""
    try:
        data = json.loads(text)
        if schema_too_new(data):
            return None
        rows = data["capabilities"]
        caps = [Capability(r["id"], r.get("desc") or "", r.get("layer") or "", bool(r["selected"]), bool(r["active"]),
                        bool(r.get("offerable", True)))
                for r in rows]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    return sorted(caps, key=lambda c: (c.layer, c.id))


def listed_capabilities(caps: list[Capability]) -> tuple[list[Capability], int]:
    """Capabilities to show (offerable or already selected) and how many others are hidden."""
    shown = [c for c in caps if c.offerable or c.selected]
    return shown, len(caps) - len(shown)


def selection_commands(selected: set[str], wanted: set[str], offerable: set[str]) -> list[list[str]]:
    """`tenon capabilities` argument lists that turn the `selected` set into `wanted`; never selects a non-offerable id."""
    commands = []
    to_select = (wanted - selected) & offerable
    if to_select:
        commands.append(["capabilities", "select", *sorted(to_select)])
    if selected - wanted:
        commands.append(["capabilities", "deselect", *sorted(selected - wanted)])
    return commands


@dataclass(frozen=True)
class Layer:
    name: str
    repo: str
    priority: int
    ref: str | None
    synced: bool


@dataclass(frozen=True)
class Question:
    id: str
    type: str
    desc: str
    default: str | None
    options: tuple[str, ...]
    layer: str
    answer: str | None

    @property
    def shown_answer(self) -> str:
        if self.answer is not None:
            return self.answer
        return f"{self.default} (default)" if self.default is not None else ""


@dataclass(frozen=True)
class Preset:
    id: str
    desc: str
    layer: str


@dataclass(frozen=True)
class EngineVersion:
    commit: str
    runtime_behind: bool | None

    @property
    def line(self) -> str:
        behind = " \u00b7 runtime behind its pins, run: tenon apply --tags runtime" if self.runtime_behind else ""
        return f"Engine {self.commit[:12]}{behind}" if self.commit else f"Engine version unknown{behind}"


def _optional_text(value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    return None if value is None else str(value)


def _parse_rows(text: str, key: str, build) -> list | None:
    """Rows of one `--json` list output through `build`; None when it is not that or the schema is too new."""
    try:
        data = json.loads(text)
        if schema_too_new(data):
            return None
        return [build(row) for row in data[key]]
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def parse_layers(text: str) -> list[Layer] | None:
    """Parses `tenon layers list --json`, in the engine's order (lowest priority first)."""
    return _parse_rows(text, "layers", lambda r: Layer(r["name"], r["repo"], int(r["priority"]),
                                                      _optional_text(r.get("ref")), bool(r.get("synced"))))


def parse_questions(text: str) -> list[Question] | None:
    """Parses `tenon questions --json`."""
    return _parse_rows(text, "questions", lambda r: Question(
        r["id"], r.get("type") or "text", r.get("desc") or "", _optional_text(r.get("default")),
        tuple(str(o) for o in r.get("options") or ()), r.get("layer") or "", _optional_text(r.get("answer"))))


def parse_presets(text: str) -> list[Preset] | None:
    """Parses `tenon presets --json`."""
    return _parse_rows(text, "presets", lambda r: Preset(r["id"], r.get("desc") or "", r.get("layer") or ""))


def parse_version(text: str) -> EngineVersion | None:
    """Parses `tenon version --json`."""
    try:
        data = json.loads(text)
        if schema_too_new(data):
            return None
        return EngineVersion(data["engine"].get("commit") or "", data["runtime"]["behind"])
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return None


@dataclass(frozen=True)
class Definition:
    layer: str
    file: str
    action: str
    value: str

    @property
    def flagged(self) -> bool:
        return self.action in ("disable", "lock-bypass")


@dataclass(frozen=True)
class ExplainMatch:
    kind: str
    value: str
    definitions: tuple[Definition, ...]


@dataclass(frozen=True)
class Explanation:
    key: str
    matches: tuple[ExplainMatch, ...]


def _shown_value(value: object, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def parse_explain(text: str) -> Explanation | None:
    """Parses `tenon explain KEY --json`, each match's definitions winner first; None when it is not that or the schema is too new."""
    try:
        data = json.loads(text)
        if schema_too_new(data):
            return None
        return Explanation(str(data["key"]), tuple(
            ExplainMatch(m["kind"], _shown_value(m["value"]), tuple(
                Definition(d["layer"], d["file"], d["action"], _shown_value(d["value"])) for d in m["definitions"]))
            for m in data["matches"]))
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def explain_args(key: str) -> list[str]:
    return ["explain", "--json", "--", key]


def add_layer_args(name: str, repo: str, priority: str, ref: str) -> list[str]:
    """`tenon layers add` arguments; a blank priority or ref is left to the engine's default."""
    return ["layers", "add", "--json", *(["--priority", priority] if priority else []),
            *(["--ref", ref] if ref else []), "--", name, repo]


def pin_args(name: str, ref: str) -> list[str]:
    """`tenon layers pin` arguments; a blank ref unpins."""
    return ["layers", "pin", "--json", "--", name, ref] if ref else ["layers", "pin", "--json", "--unpin", "--", name]


def remove_layer_args(name: str) -> list[str]:
    return ["layers", "remove", "--json", "--", name]


def answer_args(question_id: str, value: str) -> list[str]:
    return ["answer", "--json", "--", question_id, value]


def preset_args(preset_id: str) -> list[str]:
    """`tenon setup` arguments that prefill the answers and selections from a preset, without prompts."""
    return ["setup", "--json", "--preset", preset_id]


@dataclass(frozen=True)
class Orphan:
    id: str
    kind: str
    manager: str | None
    path: str | None
    name: str | None
    layer: str
    capability: str
    safe: bool
    reason: str

    @property
    def is_package(self) -> bool:
        return self.kind == "package"

    @property
    def label(self) -> str:
        if self.is_package:
            return f"{self.name} ({self.manager})"
        return self.path or self.id

    @property
    def shown_reason(self) -> str:
        return PACKAGE_REASON if self.is_package else self.reason

    @property
    def preselected(self) -> bool:
        return not self.is_package and self.safe


PACKAGE_REASON = "may have been installed before tenon"


def orphan_count(report: dict | None) -> int:
    count = (report or {}).get("orphans")
    return count if isinstance(count, int) else 0


def parse_orphans(text: str) -> list[Orphan] | None:
    """Parses `tenon orphans --json`; None when it is not that or the schema is too new."""
    try:
        data = json.loads(text)
        if schema_too_new(data):
            return None
        return [Orphan(r["id"], r["kind"], r.get("manager"), r.get("path"), r.get("name"), r.get("layer") or "",
                       r.get("capability") or "", bool(r.get("safe")), r.get("reason") or "")
                for r in data["orphans"]]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def needs_force(chosen: list[Orphan]) -> bool:
    return any(not o.is_package and not o.safe for o in chosen)


def needs_password(chosen: list[Orphan]) -> bool:
    return any(o.manager == "cask" for o in chosen)


def remove_args(chosen: list[Orphan], password: bool) -> list[str]:
    """`tenon orphans remove` arguments: --force only for an unsafe file, --password-stdin only when a password is piped."""
    return ["orphans", "remove", "--json", *(["--force"] if needs_force(chosen) else []),
            *(["--password-stdin"] if password else []), *(o.id for o in chosen)]


def forget_args(chosen: list[Orphan]) -> list[str]:
    return ["orphans", "forget", "--json", *(o.id for o in chosen)]


def parse_results(text: str) -> list[tuple[str, bool, str]] | None:
    """(id, ok, message) rows of a remove/forget `--json` reply; None when unreadable."""
    try:
        return [(r["id"], bool(r["ok"]), r.get("message") or "") for r in json.loads(text)["results"]]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


@dataclass(frozen=True)
class RunRow:
    text: str
    log: Path | None


def parse_report(text: str) -> dict | None:
    """Parses `tenon status --json` output (the engine owns the staleness and stalled thresholds)."""
    try:
        report = json.loads(text)
    except json.JSONDecodeError:
        return None
    return report if isinstance(report, dict) else None


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def read_jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a line being appended mid-read
    return entries


def _label(entry: dict) -> str:
    return str(entry.get("dest") or entry.get("item") or entry.get("task") or "?")


def _existing_log(history: list[dict]) -> Path | None:
    for entry in reversed(history):
        log = entry.get("log")
        if log and Path(log).exists():
            return Path(log)
    return None


def _run_row(entry: dict) -> RunRow:
    """One history line; the log is linked only while it still exists (old successful ones are pruned)."""
    when = (entry.get("finished") or "")[:16].replace("T", " ")
    text = (f"{when}{'*' if entry.get('partial') else ''}  {entry.get('result', '?')}  "
            f"{entry.get('duration_seconds', '?')}s  ({entry.get('changed', '?')} changed)")
    log = entry.get("log")
    return RunRow(text, Path(log) if log and Path(log).exists() else None)


def _running(report: dict | None) -> dict | None:
    """The run in progress, exactly as the engine reports it in `current_run` (run.lock is the truth); null fields stay empty."""
    current = (report or {}).get("current_run")
    if not current:
        return None
    total = current.get("total") or 0
    launching = current.get("phase") == "launching"
    return {"mode": current.get("mode") or "?", "launching": launching, "stalled": current.get("phase") == "stalled",
            "indeterminate": bool(current.get("indeterminate")) or launching or not total,
            "n": current.get("n") or 0, "total": total,
            "task": current.get("task") or "", "log": current.get("log")}


def status_problem(code: int, err: str) -> str:
    """Tray headline for a failed `status --json`: the CLI's last stderr line; busy (75) is not a problem."""
    if code == EXIT_BUSY:
        return ""
    return stderr_tail(err, 1) or failure_message(code, "")


def build_view(report: dict | None, history: list[dict], manifest: dict | None, problem: str = "") -> View:
    if schema_too_new(report) or state_too_new((report or {}).get("last_run"), LAST_RUN_SCHEMA_VERSION):
        return View(Health.UNKNOWN, None, UPDATE_MESSAGE, "", "", (), (), "", "", None, False, 0, (), "", False, None)
    history = [entry for entry in history if not state_too_new(entry, HISTORY_SCHEMA_VERSION)]
    if state_too_new(manifest, MANIFEST_SCHEMA_VERSION):
        manifest = None
    status = (report or {}).get("last_run")
    warnings = (report or {}).get("warnings") or []
    run = _running(report)
    failed = tuple(_label(e) for e in (status or {}).get("failed") or [])
    changed = tuple(_label(e) for e in (status or {}).get("changed") or [])
    # `changed` under check means drift; under apply it means drift repaired.
    drift = len(changed) if (status or {}).get("mode") == "check" else 0
    stale = bool((report or {}).get("stale"))
    days = (report or {}).get("days_since_success")

    percent = None
    if run:
        health = Health.STALLED if run["stalled"] else Health.RUNNING
        if run["stalled"]:
            headline, detail = f"{run['mode']}: stalled at task {run['n']}", run["task"]
        elif run["launching"]:
            headline, detail = f"Starting {run['mode']}: syncing layers", ""
        else:
            of = f" of {run['total']}" if run["total"] else ""
            headline = f"{run['mode']}: task {run['n']}{of}"
            detail = run["task"]
            if not run["indeterminate"]:
                percent = min(100, 100 * run["n"] // run["total"])
    elif problem:
        health, headline, detail = Health.UNKNOWN, problem, ""
    elif status is None:
        health, headline, detail = Health.UNKNOWN, str(warnings[0]) if warnings else "No run recorded yet", ""
    elif failed or status.get("result") == "failed":
        health, headline, detail = Health.FAILED, f"{len(failed)} task(s) failed", ""
    elif stale:
        health, headline, detail = Health.STALE, f"Not syncing: last clean run {days} days ago", ""
    elif drift:
        health, headline, detail = Health.DRIFT, f"{drift} item(s) would change", ""
    else:
        health, headline, detail = Health.OK, "In sync, no drift", ""
    if warnings and not (run or problem or status is None):
        detail = str(warnings[0])

    last_run = ""
    if status:
        when = (status.get("finished") or "")[:16].replace("T", " ")
        last_run = (f"Last {status.get('mode', '?')}: {status.get('result', '?')}, "
                    f"{when}, {status.get('duration_seconds', '?')}s")

    sync = ""
    if days is not None and not stale:
        sync = "Last clean run today" if days == 0 else f"Last clean run {days} day(s) ago"

    managed = ""
    if manifest:
        managed = f"Manages {len(manifest.get('files') or [])} files"

    runs = tuple(_run_row(entry) for entry in reversed(history))
    return View(health, percent, headline, detail, last_run, failed[:LISTED_FAILED],
                changed[:LISTED_CHANGED], sync, managed, _existing_log(history),
                bool((status or {}).get("partial")), max(0, len(changed) - LISTED_CHANGED),
                runs, schedule_line(report),
                bool(run and (run["indeterminate"] or run["stalled"])),
                Path(run["log"]) if run and run["log"] else None)


def latest_log(log_dir: Path) -> Path | None:
    """The newest run log: names start with a timestamp, so the last name is the current or most recent run."""
    return max(log_dir.glob("*.log"), default=None, key=lambda p: p.name)


def next_log_chunk(log_dir: Path, shown: Path | None, offset: int,
                   current: Path | None = None) -> tuple[Path | None, int, str, bool]:
    """Returns (log, new offset, new text, replaced) for the window showing `shown` up to `offset`.

    `current` is the running run's log; it wins over the newest file.

    `replaced` means a newer run's log took over (or the file shrank): the caller clears first.
    Only whole lines are returned; a partial last line waits for its newline.
    """
    log = current if current and current.exists() else latest_log(log_dir)
    if log is None:
        return None, 0, "", shown is not None
    try:
        size = log.stat().st_size
        replaced = log != shown or size < offset
        start = 0 if replaced else offset
        with log.open("rb") as f:
            f.seek(start)
            data = f.read()
    except OSError:
        return shown, offset, "", False
    complete = data[: data.rfind(b"\n") + 1]
    return log, start + len(complete), complete.decode(errors="replace"), replaced


def load_view(report: dict | None, state_dir: Path, problem: str = "") -> View:
    return build_view(report, read_jsonl(state_dir / "history.jsonl")[-10:],
                      read_json(state_dir / "managed-paths.json"), problem)
