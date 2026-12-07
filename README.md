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

## First run in the bundle

The bundle (and only the bundle) opens a welcome window when `~/.local/bin/tenon` is missing, and does the whole first run in it, through `bootstrap.sh --events` and the tenon CLI:

1. **Password.** The macOS admin password is checked locally (`sudo -S -k -p '' true`, the engine's own check) before anything is installed. It is kept in memory, handed to bootstrap only through `TENON_SUDO_PASSWORD` with `SUDO_ASKPASS` set to the bundled `askpass`, and dropped once the install ends.
2. **Install.** `Contents/Resources/bootstrap.sh --events FILE` runs in its own session, with FILE in a private (0700) temp directory. The checklist follows the `step` events; the GitHub device code is shown large with a copy button and the URL opens in the browser. An error shows its message and the log tail with Retry (bootstrap is idempotent); Cancel signals the whole process group; exit 65 returns to the password page.
3. **Setup.** The Layers, Questions and Capabilities pages, plus a preset prefill (`tenon presets --json`, then `tenon setup --json --preset ID`). The pages write through `layers add`, `answer` and `capabilities select`, so the UI never builds a `machine.yml`-shaped file. Continue needs one layer.
4. **First apply.** `tenon apply` streams into the window with the same progress as the tray (`tenon status --json`). macOS `apply` takes no password (the engine refuses `--password-stdin` there), so the admin password is not used after step 2. On success, if the apply deployed the `com.tenon.ui` agent, that instance becomes the tray and this one quits; otherwise this instance stays as the tray.

Bootstrap holds the admin password, so its child environment is scrubbed of what could redirect the clone or the code it runs: `BOOTSTRAP_OWNER`/`BOOTSTRAP_BRANCH` (the stamped defaults must apply), `TENON_BOOTSTRAP_LIB` (turns the script into a library), `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, and every `HOMEBREW_*` (installer and brew remotes and mirrors), `GIT_*` (`GIT_CONFIG_*` can rewrite clone URLs, `GIT_EXEC_PATH` swaps git's code; bootstrap sets its own `GIT_SSH_COMMAND`), `DYLD_*` and `BASH_FUNC_*` (exported functions). Kept on purpose: `PATH` and `HOME` (the bundle inherits launchd's minimal `PATH`; `HOME` is where everything installs), `SSH_AUTH_SOCK` and proxy variables (needed to reach GitHub), and `TENON_GH_TIMEOUT` (only a timeout). Only the GitHub device page is opened for the user (`https`, host exactly `github.com`); any other URL shows the code alone.

### Manual end-to-end test (clean macOS user)

Only a person can run this; it is the U5 acceptance check. Use a macOS 13+ Apple Silicon Mac or VM and a fresh administrator account that has never run tenon, and keep the release bundle's source (CI artifact or local build) at hand.

1. Log in as the new user. Confirm `ls ~/.local/bin/tenon` fails and `launchctl print gui/$(id -u)/com.tenon.ui` reports no service.
2. Unzip `Tenon.zip` and move `Tenon.app` to `/Applications`. An ad-hoc build needs right-click Open (or `xattr -dr com.apple.quarantine /Applications/Tenon.app`).
3. Open Tenon. The welcome window shows the password page. Enter a wrong password: it must be refused without installing anything.
4. Enter the right password. The checklist advances; at "GitHub sign-in" the code appears, the browser opens the device page, and approving it continues. Check Activity Monitor: no process shows the password in its arguments.
5. Optional failure paths, each on a fresh attempt: switch Wi-Fi off during "Python runtime" for the error page and Retry; press Cancel mid-install and confirm no `brew`, `git` or `curl` child keeps running.
6. On the setup page add your layer (SSH URL), pick a preset if offered, review Questions and Capabilities, and Continue.
7. Watch the first apply progress to the end. The window must close, exactly one Tenon menu bar icon must remain, and `launchctl print gui/$(id -u)/com.tenon.ui` should list the agent if your layers deploy the tenon-ui capability.
8. `tenon status` works in a new terminal. `grep -r` for the password under `~/Library/Logs/tenon` and `/tmp` finds nothing.
9. Quit and reopen Tenon: no welcome window.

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
