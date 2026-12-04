# tenon-ui

Tray/menu-bar app for [tenon](../tenon). It shows run state (running with %, ok, failed, drift, stale), notifies when a run finishes, and starts `tenon check` / `tenon apply`. It only uses the `tenon` CLI and the state files in `~/.local/state/tenon`.

It also shows the next scheduled run, streams the run log, opens "Open Settings…" (pages for capabilities, layers and questions, each writing only through `tenon capabilities|layers|answer`; busy is exit 75, a refused value is exit 64 with the CLI's text), and runs "Upgrade packages" (macOS) and, on Linux, "Apply now" without a terminal: when `sudo -n` fails it asks for the admin password and pipes it to `tenon … --password-stdin`. The password is never stored or logged; a wrong one (exit 65) offers a retry.

When `tenon status` reports orphans, "Clean up… (N)" opens a window listing what tenon no longer manages (`tenon orphans`). Safe files are pre-ticked; unsafe files and packages never are. Remove moves files to the tenon trash and uninstalls packages (after a confirmation; `--force` only for ticked unsafe files, the password flow only for casks); Forget only drops the entry.

Targets macOS 13+ (Apple Silicon) and KDE Plasma 6 on Wayland. Python 3.13+.

## Install and run

```bash
uv tool install --force .
tenon-ui
```

## Develop

```bash
uv run --with pytest pytest
uv run tenon-ui
```

Tests need no display (`QT_QPA_PLATFORM=offscreen` is set by the tests). `tests/test_contract.py` runs the real CLI from `../tenon` (override with `TENON_ENGINE`) on a scratch HOME, using the runtime in `~/.local/share/tenon/runtime/bin` (`TENON_RUNTIME_BIN`) read-only; it skips when either is missing. CI checks out `mauro-lanza/tenon` beside the repo and installs the pinned runtime.

## Layout

- `src/tenon_ui/state.py`: reads the CLI and state files into a `View`, plus pure parsers and argument builders for capabilities, layers, questions and the engine version (no Qt). Thresholds (stale, stalled) come from `status --json`.
- `src/tenon_ui/process.py`: the only place child processes start. `CliRunner(program).run` is a short call with a timeout and optional stdin; `.stream` is a long, cancellable one in its own session (cancel signals the process group), delivering output lines and optionally tailing an events file (complete lines only, ends at a `done`/`error` event or at exit).
- `src/tenon_ui/pages.py`: the capabilities, layers and questions pages; each takes a runner, so another window can embed them.
- `src/tenon_ui/app.py`: tray icon, file watcher, menu, notifications, log, settings and clean-up windows, password flow.

## Limits

- The Dock icon is hidden at runtime through the Objective-C runtime; a later `.app` bundle should set `LSUIElement` instead.
- macOS notifications come from the Python interpreter's identity until the app is bundled.
