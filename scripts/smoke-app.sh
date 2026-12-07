#!/bin/bash
# Launches a built Tenon.app headless: scripts/smoke-app.sh APP
# `--version` must print the build number, then the app must stay up for a few seconds. A kill by the hardened
# runtime or a library-validation failure ends the process early and fails this script.
set -euo pipefail

die() { echo "smoke-app.sh: $*" >&2; exit 1; }
[[ $# -eq 1 ]] || die "usage: smoke-app.sh APP"
exe="$1/Contents/MacOS/tenon-ui"
[[ -x "$exe" ]] || die "no executable at $exe"

version="$("$exe" --version)"
[[ "$version" =~ ^[0-9]+$ ]] || die "--version printed '$version'"

home="$(mktemp -d)"
trap 'rm -rf "$home"' EXIT
HOME="$home" QT_QPA_PLATFORM=offscreen "$exe" &
pid=$!
sleep 5
kill -0 "$pid" 2> /dev/null || { status=0; wait "$pid" || status=$?; die "the app exited with status $status within 5s"; }
kill "$pid"
wait "$pid" || true
echo "Smoke test passed: $1 (build $version)"
