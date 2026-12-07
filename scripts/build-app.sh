#!/bin/bash
# Builds dist/Tenon.app (arm64): scripts/build-app.sh ENGINE_DIR ENGINE_REF ENGINE_OWNER BUNDLE_ID
#   ENGINE_DIR    a checkout of the engine (CI checks out ENGINE_REF; locally use any checkout)
#   ENGINE_REF    branch or tag stamped into the bundled bootstrap.sh as its default BOOTSTRAP_BRANCH
#   ENGINE_OWNER  GitHub owner stamped in as its default BOOTSTRAP_OWNER
#   BUNDLE_ID     CFBundleIdentifier, io.github.<owner>.tenon-ui
# Environment: CODESIGN_IDENTITY signs with that identity and the hardened runtime (default: ad-hoc signature).
# CFBundleVersion is the commit count, so it only rises; run from a full clone.
set -euo pipefail

die() { echo "build-app.sh: $*" >&2; exit 1; }
[[ $# -eq 4 ]] || die "usage: build-app.sh ENGINE_DIR ENGINE_REF ENGINE_OWNER BUNDLE_ID"
engine_dir="$1" engine_ref="$2" engine_owner="$3" bundle_id="$4"
[[ "$(uname -s)-$(uname -m)" == Darwin-arm64 ]] || die "builds on Apple Silicon only (bootstrap rejects Intel)"
[[ -f "$engine_dir/bootstrap.sh" && -f "$engine_dir/scripts/askpass" ]] || die "no bootstrap.sh and scripts/askpass in $engine_dir"

repo="$(cd "$(dirname "$0")/.." && pwd)"
version="$(sed -n 's/^version = "\(.*\)"$/\1/p' "$repo/pyproject.toml" | head -n 1)"
[[ -n "$version" ]] || die "no version in pyproject.toml"
build="$(git -C "$repo" rev-list --count HEAD)"

dist="$repo/dist"
app="$dist/Tenon.app"
rm -rf "$dist" "$repo/build"
TENON_UI_BUNDLE_ID="$bundle_id" TENON_UI_VERSION="$version" TENON_UI_BUILD="$build" \
    uv run --group release pyinstaller --noconfirm --clean --distpath "$dist" --workpath "$repo/build" "$repo/scripts/Tenon.spec"
rm -rf "$dist/tenon-ui"

resources="$app/Contents/Resources"
mkdir -p "$resources"
install -m 755 "$engine_dir/bootstrap.sh" "$resources/bootstrap.sh"
install -m 755 "$engine_dir/scripts/askpass" "$resources/askpass"
uv run python "$repo/scripts/stamp_bootstrap.py" "$resources/bootstrap.sh" "$engine_owner" "$engine_ref"
grep -qxF "ORCH_OWNER=\"\${BOOTSTRAP_OWNER:-$engine_owner}\"" "$resources/bootstrap.sh" || die "owner stamp missing"
grep -qxF "REPO_BRANCH=\"\${BOOTSTRAP_BRANCH:-$engine_ref}\"" "$resources/bootstrap.sh" || die "branch stamp missing"

# Deepest first: a signature seals what is nested inside it. `--deep` alone does not sign
# nested code with the hardened runtime, which notarization requires. Only Mach-O files are
# signed; bootstrap.sh and askpass are scripts, sealed by the bundle's resource signature.
deepest_first() { awk -F/ '{ print NF, $0 }' | sort -rn | cut -d' ' -f2-; }
if [[ -n "${CODESIGN_IDENTITY:-}" ]]; then
    entitlements=()
    [[ ! -f "$repo/scripts/entitlements.plist" ]] || entitlements=(--entitlements "$repo/scripts/entitlements.plist")
    sign() { codesign --force --options runtime --timestamp ${entitlements[@]+"${entitlements[@]}"} -s "$CODESIGN_IDENTITY" "$1"; }
    while IFS= read -r file; do
        [[ "$(file -b "$file")" == *Mach-O* ]] && sign "$file"
    done < <(find "$app" -type f | deepest_first)
    while IFS= read -r framework; do sign "$framework"; done \
        < <(find "$app" -type d -name '*.framework' | deepest_first)
    sign "$app"
else
    codesign --force --deep -s - "$app"
fi
codesign --verify --deep --strict "$app"
echo "Built $app (version $version, build $build)"
