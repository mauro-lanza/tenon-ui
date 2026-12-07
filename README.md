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

## Install modes on macOS

The layer owns the single `com.tenon.ui` KeepAlive agent. It runs a shim app at `~/Applications/Tenon.app` that execs `/Applications/Tenon.app/Contents/MacOS/tenon-ui` when that bundle exists (override the directory with `TENON_UI_APPLICATIONS_DIR`), else the uv install `~/.local/bin/tenon-ui`. A release bundle must therefore name its executable `tenon-ui`. The app restarts when `installed_version()` changes: after a completed run for the uv install (a digest of the source files), and on every status refresh for a frozen bundle (its `CFBundleVersion`), so a bundle replaced by MDM is noticed at once. A damaged bundle crash-loops under KeepAlive; that shows in the launchd logs and is cured by removing the bundle.

The shim's bundle id is the layer var `tenonui_bundle_id` (default `io.github.tenon-ui.shim`; the `tenon_` prefix is reserved for the engine). The release bundle uses a different id, `io.github.<owner>.tenon-ui`, so Launch Services never sees two apps with one id.

## Building Tenon.app

`scripts/build-app.sh` builds `dist/Tenon.app` (PyInstaller `--onedir`, arm64, macOS 13+, executable `Contents/MacOS/tenon-ui`) with the engine's `bootstrap.sh` and `scripts/askpass` in `Contents/Resources/`. Its arguments and environment are documented in the script's header. Nothing else of the engine is bundled: bootstrap clones it after GitHub login. `scripts/smoke-app.sh dist/Tenon.app` launches the result headless.

- **Version:** `CFBundleShortVersionString` is the `pyproject.toml` version and `CFBundleVersion` the commit count, so it rises with every build and restarts a running app after a replacement. `tenon-ui --version` prints it.
- **Locally:** `scripts/build-app.sh ../tenon main <owner> io.github.<owner>.tenon-ui && scripts/smoke-app.sh dist/Tenon.app`. The signature is ad-hoc, which Apple Silicon requires.
- **CI:** `.github/workflows/release.yml` runs on `macos-15` for a manual dispatch (input `engine_ref`) and for `v*` tags, smoke-tests the signed (and, when notarized, the notarized) app, uploads `Tenon.zip` and reports its size in the job summary. A dispatch may stay ad-hoc and only produces the artifact. A tag build fails unless the signing and notarization secrets are set, and then attaches the zip to a GitHub release.
- **A fork sets:** the repository variable `TENON_BUNDLE_ID` (default `io.github.<owner>.tenon-ui`), optionally `TENON_ENGINE_REF` (the engine ref for tag builds, default `main`) and the secret `ENGINE_CHECKOUT_TOKEN` when the engine repo is private.
- **Signing and notarization** need `APPLE_CERT_P12_BASE64` and `APPLE_CERT_PASSWORD` (a Developer ID Application certificate), `APPLE_TEAM_ID`, and for notarization an App Store Connect API key: `APPLE_API_KEY_P8_BASE64`, `APPLE_API_KEY_ID`, `APPLE_API_ISSUER`. Every Mach-O file is signed with the hardened runtime, deepest first, then the app; the zip is submitted with `notarytool --wait` and stapled.
- **Entitlements:** none, to start. If the smoke test fails on a signed build because the hardened runtime killed the app, add `scripts/entitlements.plist` (the build picks it up): `com.apple.security.cs.allow-unsigned-executable-memory` when the crash report names a memory-protection or code-signing kill (Python's ctypes/libffi map writable, executable memory), or `com.apple.security.cs.disable-library-validation` when dyld reports a library with a different Team ID (a bundled library signed by someone else).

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
