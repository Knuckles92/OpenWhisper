#!/usr/bin/env bash
# Build the Apple Silicon macOS 14+ DMG for OpenWhisper.
#
# Produces OpenWhisper.app packed as OpenWhisper-<version>-macos-arm64.dmg:
# ad-hoc signed and unnotarized by default, or Developer ID signed under the
# hardened runtime, notarized and stapled when the variables below are set.
# PyInstaller does not cross-compile; this script must run on Darwin arm64.
set -Eeuo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

CLEAN=0
SKIP_DMG=0
MODE=build
EDITION="full"
MOUNT_POINT=""
STAGE_DIR=""
WORKDIR=""

usage() {
    cat <<'EOF'
Usage: ./scripts/build_installer_macos.sh [--clean] [--skip-dmg] [--edition full|client]

  --clean                 Remove build/, dist/, and installer/Output first.
  --skip-dmg              Freeze and verify OpenWhisper.app without packing a DMG.
  --package-frozen        CI only. Package an existing app without executing it.
  --verify-dmg            CI only. Test an existing DMG on a separate runner.
  --edition full|client   Edition to build (default: full).

Environment:
  OPENWHISPER_PYTHON                 Override the venv interpreter.
  OPENWHISPER_MACOS_CODESIGN_IDENTITY
      Optional Developer ID Application identity. When unset, PyInstaller
      ad-hoc-signs the bundle (the default for the unnotarized preview).
  OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY
      Optional local Keychain code-signing certificate (e.g. a self-signed
      certificate for personal builds on your own Mac). Ignored when
      OPENWHISPER_MACOS_CODESIGN_IDENTITY is set. Preserves macOS TCC
      permissions (Accessibility, System Audio) across local rebuilds.
  OPENWHISPER_MACOS_NOTARY_PROFILE
      notarytool keychain profile (xcrun notarytool store-credentials), or:
  OPENWHISPER_MACOS_NOTARY_KEY, OPENWHISPER_MACOS_NOTARY_KEY_ID,
  OPENWHISPER_MACOS_NOTARY_ISSUER
      App Store Connect API key (.p8 path), its key ID and issuer ID.
      Either set notarizes and staples the app and the DMG. Requires the
      Developer ID identity above.
EOF
}

while (($#)); do
    case "$1" in
        --clean) CLEAN=1 ;;
        --skip-dmg) SKIP_DMG=1 ;;
        --package-frozen) MODE=package ;;
        --verify-dmg) MODE=verify ;;
        --edition)
            shift
            (($#)) || { echo "Missing value for --edition" >&2; usage >&2; exit 2; }
            EDITION="$1"
            ;;
        --edition=*)
            EDITION="${1#*=}"
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

case "$EDITION" in
    full|client) ;;
    *) echo "Unsupported --edition value: $EDITION (expected full or client)" >&2; exit 2 ;;
esac
export OPENWHISPER_EDITION="$EDITION"

step() {
    printf '\n\033[1;36m==> %s\033[0m\n' "$*"
}

fail() {
    echo "error: $*" >&2
    exit 1
}

format_size() {
    local bytes="$1"
    if command -v numfmt >/dev/null 2>&1; then
        numfmt --to=iec-i --suffix=B "$bytes" 2>/dev/null && return 0
    fi
    printf '%s bytes' "$bytes"
}

# The macOS release an arm64 slice needs before it will load: LC_BUILD_VERSION
# minos, or LC_VERSION_MIN_MACOSX for binaries linked before Xcode 10.
arm64_minos() {
    { otool -arch arm64 -l "$1" 2>/dev/null || true; } | awk '
        $1 == "cmd" { cmd = $2 }
        cmd == "LC_BUILD_VERSION" && $1 == "minos" { print $2; exit }
        cmd == "LC_VERSION_MIN_MACOSX" && $1 == "version" { print $2; exit }'
}

# Succeeds when dotted version $1 is newer than $2 (14.2 > 14.0, 15 > 14.6).
version_newer() {
    awk -v a="$1" -v b="$2" 'BEGIN {
        n = split(a, x, "."); m = split(b, y, ".")
        for (i = 1; i <= (n > m ? n : m); i++)
            if (x[i] + 0 != y[i] + 0) exit !(x[i] + 0 > y[i] + 0)
        exit 1
    }'
}

cleanup() {
    local status=$?
    if [[ -n "$MOUNT_POINT" ]]; then
        hdiutil detach "$MOUNT_POINT" -force >/dev/null 2>&1 || true
        rm -rf -- "$MOUNT_POINT"
    fi
    if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
        rm -rf -- "$STAGE_DIR"
    fi
    if [[ -n "$WORKDIR" && -d "$WORKDIR" ]]; then
        rm -rf -- "$WORKDIR"
    fi
    return "$status"
}
trap cleanup EXIT

[[ "$(uname -s)" == "Darwin" ]] || fail "the macOS installer must be built on macOS"
[[ "$(uname -m)" == "arm64" ]] || fail "only Apple Silicon (arm64) is supported for the macOS DMG"

PYTHON="${OPENWHISPER_PYTHON:-}"
if [[ "$MODE" != build ]]; then
    (( ! CLEAN && ! SKIP_DMG )) || fail "CI packaging modes cannot clean or skip the DMG"
    PYTHON=/usr/bin/python3
fi
if [[ -z "$PYTHON" ]]; then
    if [[ -x "$REPO_ROOT/venv/bin/python" ]]; then
        PYTHON="$REPO_ROOT/venv/bin/python"
    elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
        PYTHON="$REPO_ROOT/.venv/bin/python"
    else
        fail "virtual environment not found; create one with: python3 -m venv venv"
    fi
fi
[[ -x "$PYTHON" ]] || fail "Python is not executable: $PYTHON"

for command in codesign file hdiutil iconutil lipo otool plutil shasum; do
    command -v "$command" >/dev/null || fail "required build command not found: $command"
done

NOTARIZE=0
if [[ -n "${OPENWHISPER_MACOS_NOTARY_PROFILE:-}" ]]; then
    NOTARY_ARGS=(--keychain-profile "$OPENWHISPER_MACOS_NOTARY_PROFILE")
    NOTARIZE=1
elif [[ -n "${OPENWHISPER_MACOS_NOTARY_KEY:-}" ]]; then
    [[ -f "$OPENWHISPER_MACOS_NOTARY_KEY" ]] || fail "OPENWHISPER_MACOS_NOTARY_KEY is not a file"
    [[ -n "${OPENWHISPER_MACOS_NOTARY_KEY_ID:-}" && -n "${OPENWHISPER_MACOS_NOTARY_ISSUER:-}" ]] || \
        fail "OPENWHISPER_MACOS_NOTARY_KEY needs OPENWHISPER_MACOS_NOTARY_KEY_ID and OPENWHISPER_MACOS_NOTARY_ISSUER"
    NOTARY_ARGS=(
        --key "$OPENWHISPER_MACOS_NOTARY_KEY"
        --key-id "$OPENWHISPER_MACOS_NOTARY_KEY_ID"
        --issuer "$OPENWHISPER_MACOS_NOTARY_ISSUER"
    )
    NOTARIZE=1
fi
if (( NOTARIZE )); then
    [[ -n "${OPENWHISPER_MACOS_CODESIGN_IDENTITY:-}" ]] || \
        fail "notarization needs OPENWHISPER_MACOS_CODESIGN_IDENTITY (a Developer ID Application identity)"
    command -v xcrun >/dev/null || fail "required build command not found: xcrun"
fi

# Submit one artifact and wait; print Apple's log when it is not accepted.
notarize() {
    local artifact="$1" label="$2"
    local result="$WORKDIR/notary-$label.json" status id
    if ! xcrun notarytool submit "$artifact" "${NOTARY_ARGS[@]}" \
        --wait --timeout 2h --output-format json >"$result"; then
        cat "$result" >&2 || true
        fail "notarization of the $label did not complete"
    fi
    status="$("$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("status", ""))' "$result")"
    id="$("$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1])).get("id", ""))' "$result")"
    if [[ "$status" != "Accepted" ]]; then
        [[ -n "$id" ]] && xcrun notarytool log "$id" "${NOTARY_ARGS[@]}" >&2 || true
        fail "Apple did not accept the $label for notarization (status: ${status:-unknown})"
    fi
    echo "    $label notarized (submission $id)"
}

if [[ "$MODE" == build ]]; then
    VERSION="$("$PYTHON" -c 'import _version; print(_version.__version__)')"
    "$PYTHON" -c 'import PyInstaller' >/dev/null 2>&1 || \
        fail "PyInstaller is missing; install the release requirements and constraints"
else
    VERSION="${OPENWHISPER_RELEASE_VERSION:?Missing verified release version}"
fi
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "invalid _version.py value: $VERSION"

BUNDLE_ID="tech.fiorilabs.openwhisper"
MIN_OS="14.0"
APP_NAME="OpenWhisper"
DIST_APP="$REPO_ROOT/dist/${APP_NAME}.app"
APP_BIN="$DIST_APP/Contents/MacOS/${APP_NAME}"
INFO_PLIST="$DIST_APP/Contents/Info.plist"
OUTPUT_DIR="$REPO_ROOT/installer/Output"
if [[ "$EDITION" == "client" ]]; then
    DMG_ARTIFACT="$OUTPUT_DIR/${APP_NAME}-Client-${VERSION}-macos-arm64.dmg"
    HEALTH_OUTPUT="build/release-health-client.json"
    INSTALLED_HEALTH_OUTPUT="build/installed-release-health-client.json"
else
    DMG_ARTIFACT="$OUTPUT_DIR/${APP_NAME}-${VERSION}-macos-arm64.dmg"
    HEALTH_OUTPUT="build/release-health.json"
    INSTALLED_HEALTH_OUTPUT="build/installed-release-health.json"
fi
ICNS_PATH="$REPO_ROOT/build/macos/openwhisper.icns"

SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct 2>/dev/null || date +%s)}"
[[ "$SOURCE_DATE_EPOCH" =~ ^[0-9]+$ ]] || fail "SOURCE_DATE_EPOCH must be an integer"
export SOURCE_DATE_EPOCH

step "Building OpenWhisper $VERSION ($EDITION) for macOS arm64"
echo "    Python : $($PYTHON --version 2>&1)"
echo "    Host   : $(uname -s) $(uname -m)"
if [[ -n "${OPENWHISPER_MACOS_CODESIGN_IDENTITY:-}" ]]; then
    echo "    Sign   : $OPENWHISPER_MACOS_CODESIGN_IDENTITY"
    if (( NOTARIZE )); then
        echo "    Notary : yes (app and DMG, stapled)"
    else
        echo "    Notary : no (set OPENWHISPER_MACOS_NOTARY_* to notarize)"
    fi
elif [[ -n "${OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY:-}" ]]; then
    echo "    Sign   : $OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY (local Keychain cert)"
else
    echo "    Sign   : ad-hoc (unnotarized preview)"
fi

freeze_app() {
if (( CLEAN )); then
    step "Cleaning previous build output"
    rm -rf -- build dist installer/Output
fi

step "Generating application icons"
"$PYTHON" scripts/generate_icon.py
[[ -f "$ICNS_PATH" ]] || fail "expected ICNS not found: $ICNS_PATH"

step "Freezing with PyInstaller"
"$PYTHON" -m PyInstaller --noconfirm --clean --log-level WARN OpenWhisper.spec
}

verify_frozen_app() {

[[ -d "$DIST_APP" ]] || fail "expected app bundle not found: $DIST_APP"
[[ -x "$APP_BIN" ]] || fail "expected executable not found: $APP_BIN"
[[ -f "$INFO_PLIST" ]] || fail "expected Info.plist not found: $INFO_PLIST"

step "Verifying Info.plist identity and privacy keys"
plutil -lint "$INFO_PLIST" >/dev/null

plist_string() {
    local key="$1"
    /usr/libexec/PlistBuddy -c "Print :$key" "$INFO_PLIST" 2>/dev/null \
        || fail "Info.plist is missing required key: $key"
}

actual_id="$(plist_string CFBundleIdentifier)"
actual_short="$(plist_string CFBundleShortVersionString)"
actual_version="$(plist_string CFBundleVersion)"
actual_min="$(plist_string LSMinimumSystemVersion)"
mic_usage="$(plist_string NSMicrophoneUsageDescription)"
audio_usage="$(plist_string NSAudioCaptureUsageDescription)"

[[ "$actual_id" == "$BUNDLE_ID" ]] || \
    fail "CFBundleIdentifier is '$actual_id', expected '$BUNDLE_ID'"
[[ "$actual_short" == "$VERSION" ]] || \
    fail "CFBundleShortVersionString is '$actual_short', expected '$VERSION'"
[[ "$actual_version" == "$VERSION" ]] || \
    fail "CFBundleVersion is '$actual_version', expected '$VERSION'"
[[ "$actual_min" == "$MIN_OS" ]] || \
    fail "LSMinimumSystemVersion is '$actual_min', expected '$MIN_OS'"
[[ -n "$mic_usage" ]] || fail "NSMicrophoneUsageDescription is empty"
[[ -n "$audio_usage" ]] || fail "NSAudioCaptureUsageDescription is empty"
if /usr/libexec/PlistBuddy -c "Print :NSScreenCaptureUsageDescription" "$INFO_PLIST" >/dev/null 2>&1; then
    fail "NSScreenCaptureUsageDescription must not be invented for this release"
fi
url_scheme="$(/usr/libexec/PlistBuddy -c "Print :CFBundleURLTypes:0:CFBundleURLSchemes:0" "$INFO_PLIST" 2>/dev/null || true)"
[[ "$url_scheme" == "openwhisper" ]] || \
    fail "Info.plist is missing required openwhisper custom URL scheme in CFBundleURLTypes"
echo "    bundle id $actual_id, version $actual_short, min macOS $actual_min, scheme $url_scheme://"

step "Verifying required bundle assets ($EDITION)"
for relative in \
    "Contents/Resources/edition.json" \
    "Contents/Resources/services/whisper_models.json" \
    "Contents/Resources/services/local_asr/models.json" \
    "Contents/Resources/ui_qt/styles/theme.qss" \
    "Contents/Resources/ui_qt/assets/openwhisper.ico" \
    "Contents/Resources/ui_qt/assets/openwhisper.png" \
    "Contents/Resources/webui/dist/index.html" \
    "Contents/Resources/THIRD_PARTY_NOTICES.md" \
    "Contents/Resources/third_party_licenses/PyQt6/LICENSE" \
    "Contents/Resources/third_party_licenses/Qt/LICENSE"; do
    # PyInstaller may place data under Resources or Frameworks depending on
    # type; accept either sealed location.
    if [[ -f "$DIST_APP/$relative" ]]; then
        continue
    fi
    alt="${relative/Contents\/Resources/Contents/Frameworks}"
    if [[ -f "$DIST_APP/$alt" ]]; then
        continue
    fi
    # Some assets stay beside the executable via Frameworks cross-links.
    base="$(basename "$relative")"
    if find "$DIST_APP/Contents" -type f -name "$base" -print -quit | grep -q .; then
        continue
    fi
    fail "required bundle asset missing: $relative"
done

edition_json="$(find "$DIST_APP/Contents" -type f -name 'edition.json' -print -quit)"
[[ -n "$edition_json" ]] || fail "edition.json not found in $DIST_APP"
actual_edition="$("$PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("edition", ""))' "$edition_json")"
[[ "$actual_edition" == "$EDITION" ]] || \
    fail "edition.json reported '$actual_edition', expected '$EDITION'"

for forbidden in torch nvidia scipy sympy networkx; do
    if find "$DIST_APP" -type d -name "$forbidden" -print -quit | grep -q .; then
        fail "excluded package leaked into the bundle: $forbidden"
    fi
done

if [[ "$EDITION" == "client" ]]; then
    for client_forbidden in ctranslate2 faster_whisper onnxruntime tokenizers huggingface_hub hf_xet av av.libs; do
        if find "$DIST_APP" \( -type d -o -type f \) -name "$client_forbidden" -print -quit | grep -q .; then
            fail "client-excluded package leaked into the macOS bundle: $client_forbidden"
        fi
    done
    if find "$DIST_APP" -type f \( -name '*ctranslate2*' -o -name '*onnxruntime*' -o -name 'libavcodec*' -o -name 'libavformat*' -o -name 'libavutil*' -o -name 'libswresample*' -o -name 'libswscale*' \) -print -quit | grep -q .; then
        fail "client-excluded native ML/FFmpeg library leaked into the macOS bundle"
    fi
fi

if [[ "$MODE" == build ]]; then
step "Running frozen --version and --self-test"
actual_version_cli="$("$APP_BIN" --version)"
[[ "$actual_version_cli" == "OpenWhisper $VERSION" ]] || \
    fail "frozen executable reported '$actual_version_cli', expected 'OpenWhisper $VERSION'"
"$APP_BIN" --self-test
"$PYTHON" scripts/check_release_health.py --executable "$APP_BIN" --output "$HEALTH_OUTPUT" --timeout 45
fi

step "Verifying code signature"
if [[ -z "${OPENWHISPER_MACOS_CODESIGN_IDENTITY:-}" && -n "${OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY:-}" ]]; then
    codesign --force --deep --sign "$OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY" "$DIST_APP"
fi
# Ad-hoc signatures are expected for the unnotarized preview. Do not gate on
# Gatekeeper/spctl success: Apple rejects unnotarized downloads by design.
codesign --verify --deep --strict --verbose=2 "$DIST_APP"
CODESIGN_DV="$WORKDIR/codesign-dv.txt"
# codesign -dv writes details to stderr.
codesign -dv --verbose=2 "$DIST_APP" >"$CODESIGN_DV" 2>&1 || true
if [[ -n "${OPENWHISPER_MACOS_CODESIGN_IDENTITY:-}" ]]; then
    grep -q '^Authority=Developer ID Application:' "$CODESIGN_DV" \
        || fail "expected Developer ID Application signing when OPENWHISPER_MACOS_CODESIGN_IDENTITY is set"
    grep -Eq '^TeamIdentifier=[A-Z0-9]+$' "$CODESIGN_DV" \
        || fail "the Developer ID build is missing its TeamIdentifier (needed for permission continuity)"
    # Notarization requires the hardened runtime on every signed binary.
    grep -Eq 'flags=0x[0-9a-f]*\(runtime\)' "$CODESIGN_DV" \
        || fail "the Developer ID build is missing the hardened runtime"
elif [[ -n "${OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY:-}" ]]; then
    grep -q "Identifier=$BUNDLE_ID" "$CODESIGN_DV" \
        || fail "codesign details missing expected bundle identifier"
    echo "    local Keychain signature verified ($OPENWHISPER_MACOS_LOCAL_CODESIGN_IDENTITY)"
else
    if grep -Eqi 'Signature=adhoc|flags=0x[0-9a-f]*adhoc|Authority=\(ad hoc\)|signed by|adhoc' \
        "$CODESIGN_DV"; then
        echo "    ad-hoc signature confirmed"
    else
        # codesign -dv wording varies; accept Identifier presence after verify.
        grep -q "Identifier=$BUNDLE_ID" "$CODESIGN_DV" \
            || fail "codesign details missing expected bundle identifier"
        echo "    signature verified (ad-hoc default; no Developer ID identity configured)"
    fi
fi

step "Auditing Mach-O architecture, deployment target and linkage"
ARCH_FAILURES="$WORKDIR/arch-failures.txt"
MINOS_FAILURES="$WORKDIR/minos-failures.txt"
LINK_FAILURES="$WORKDIR/link-failures.txt"
: >"$ARCH_FAILURES"
: >"$MINOS_FAILURES"
: >"$LINK_FAILURES"
NEWEST_MINOS="0"

while IFS= read -r -d '' candidate; do
    file_desc="$(file -b "$candidate" 2>/dev/null || true)"
    case "$file_desc" in
        *Mach-O*) ;;
        *) continue ;;
    esac

    if ! lipo -archs "$candidate" 2>/dev/null | tr ' ' '\n' | grep -qx 'arm64'; then
        printf '%s\n  arches: %s\n' \
            "${candidate#"$DIST_APP/"}" \
            "$(lipo -archs "$candidate" 2>/dev/null || echo unknown)" \
            >>"$ARCH_FAILURES"
    fi

    # Every arm64 slice must load on LSMinimumSystemVersion. Wheels resolved on
    # a newer runner image can need a newer macOS without any pin changing.
    minos="$(arm64_minos "$candidate")"
    if [[ -n "$minos" ]]; then
        if version_newer "$minos" "$NEWEST_MINOS"; then NEWEST_MINOS="$minos"; fi
        if version_newer "$minos" "$MIN_OS"; then
            printf '%s\n  minos: %s\n' "${candidate#"$DIST_APP/"}" "$minos" >>"$MINOS_FAILURES"
        fi
    fi

    # Reject absolute build-host library paths that would not exist on users'
    # machines. System frameworks and @rpath/@loader_path/@executable_path are fine.
    while IFS= read -r line; do
        [[ "$line" == *"is not an object file"* ]] && continue
        path="$(sed -E 's/^[[:space:]]+//; s/ \(compatibility.*//; s/ \(offset.*//' <<<"$line")"
        [[ -z "$path" ]] && continue
        case "$path" in
            "$candidate":) continue ;;
            @rpath/*|@loader_path/*|@executable_path/*|/System/*|/usr/lib/*) continue ;;
            /*)
                printf '%s\n  %s\n' "${candidate#"$DIST_APP/"}" "$path" >>"$LINK_FAILURES"
                ;;
        esac
    done < <(otool -L "$candidate" 2>/dev/null || true)
done < <(find "$DIST_APP" -type f -print0)

if [[ -s "$ARCH_FAILURES" ]]; then
    cat "$ARCH_FAILURES" >&2
    fail "one or more bundled Mach-O files lack an arm64 slice"
fi
if [[ -s "$MINOS_FAILURES" ]]; then
    cat "$MINOS_FAILURES" >&2
    fail "one or more bundled Mach-O files need a newer macOS than LSMinimumSystemVersion $MIN_OS"
fi
if [[ -s "$LINK_FAILURES" ]]; then
    cat "$LINK_FAILURES" >&2
    fail "one or more bundled Mach-O files link absolute build-host paths"
fi
echo "    all Mach-O files include arm64 and load on macOS $MIN_OS (newest minimum $NEWEST_MINOS)"
echo "    no absolute host library paths"
}

package_app() {

app_bytes="$(du -sk "$DIST_APP" | awk '{print $1 * 1024}')"
echo "    app size: $(format_size "$app_bytes")"

if (( NOTARIZE )); then
    step "Notarizing and stapling OpenWhisper.app"
    APP_ZIP="$WORKDIR/${APP_NAME}.zip"
    ditto -c -k --keepParent "$DIST_APP" "$APP_ZIP"
    notarize "$APP_ZIP" app
    xcrun stapler staple "$DIST_APP"
    xcrun stapler validate "$DIST_APP"
    # A notarized build must pass Gatekeeper; the ad-hoc preview cannot.
    spctl --assess --type execute --verbose=2 "$DIST_APP"
fi

if (( SKIP_DMG )); then
    step "Done (DMG packing skipped)"
    echo "    App bundle: $DIST_APP"
    exit 0
fi

step "Staging drag-to-Applications DMG contents"
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/openwhisper-macos-stage.XXXXXX")"
ditto -- "$DIST_APP" "$STAGE_DIR/${APP_NAME}.app"
ln -s /Applications "$STAGE_DIR/Applications"
[[ -d "$STAGE_DIR/${APP_NAME}.app" ]] || fail "failed to stage OpenWhisper.app"
[[ -L "$STAGE_DIR/Applications" ]] || fail "failed to create Applications symlink"

mkdir -p -- "$OUTPUT_DIR"
rm -f -- "$DMG_ARTIFACT"

step "Creating compressed DMG"
# UDZO is the standard downloadable disk image format. No internet-enable /
# Gatekeeper bypass tricks: users approve via Privacy & Security → Open Anyway.
# hdiutil copies -srcfolder through a scratch volume it mounts and detaches;
# on CI runners a background daemon sometimes still holds that volume
# ("Resource busy", v2.8.01). Only that error is retried.
create_dmg() {
    local attempt output
    for attempt in 1 2 3; do
        if output="$(hdiutil create \
            -volname "$APP_NAME" \
            -srcfolder "$STAGE_DIR" \
            -ov \
            -format UDZO \
            -imagekey zlib-level=9 \
            "$DMG_ARTIFACT" 2>&1 >/dev/null)"; then
            return 0
        fi
        echo "$output" >&2
        [[ "$output" == *"Resource busy"* ]] || fail "hdiutil create failed"
        (( attempt < 3 )) || break
        echo "    volume busy; retrying in $(( attempt * 10 )) s" >&2
        sleep $(( attempt * 10 ))
    done
    fail "hdiutil create stayed busy after 3 attempts"
}
create_dmg

[[ -f "$DMG_ARTIFACT" ]] || fail "DMG was not created: $DMG_ARTIFACT"
}

verify_dmg() {
step "Verifying DMG mount and nested app"
MOUNT_POINT="$(mktemp -d "${TMPDIR:-/tmp}/openwhisper-macos-mount.XXXXXX")"
hdiutil attach "$DMG_ARTIFACT" -readonly -nobrowse -mountpoint "$MOUNT_POINT" >/dev/null
[[ -d "$MOUNT_POINT/${APP_NAME}.app" ]] || fail "mounted DMG is missing OpenWhisper.app"
[[ -L "$MOUNT_POINT/Applications" ]] || fail "mounted DMG is missing Applications symlink"
MOUNTED_APP="$MOUNT_POINT/${APP_NAME}.app"
codesign --verify --deep --strict --verbose=2 "$MOUNTED_APP"
if [[ "${MACOS_REQUIRE_SIGNING:-}" == true ]]; then
    xcrun stapler validate "$DMG_ARTIFACT"
    spctl --assess --type open --context context:primary-signature --verbose=2 "$DMG_ARTIFACT"
    xcrun stapler validate "$MOUNTED_APP"
    spctl --assess --type execute --verbose=2 "$MOUNTED_APP"
fi
mounted_version="$("$MOUNTED_APP/Contents/MacOS/${APP_NAME}" --version)"
[[ "$mounted_version" == "OpenWhisper $VERSION" ]] || \
    fail "mounted app reported '$mounted_version', expected 'OpenWhisper $VERSION'"
step "Checking an app installed from the DMG"
INSTALLED_APP="$WORKDIR/Installed Applications/${APP_NAME}.app"
mkdir -p -- "$(dirname -- "$INSTALLED_APP")"
ditto -- "$MOUNTED_APP" "$INSTALLED_APP"
codesign --verify --deep --strict --verbose=2 "$INSTALLED_APP"
"$PYTHON" -c 'import subprocess, sys; subprocess.run([sys.argv[1], "--self-test"], check=True, timeout=120)' \
    "$INSTALLED_APP/Contents/MacOS/${APP_NAME}"
"$PYTHON" scripts/check_release_health.py --executable "$INSTALLED_APP/Contents/MacOS/${APP_NAME}" \
    --output "$INSTALLED_HEALTH_OUTPUT" --timeout 45
hdiutil detach "$MOUNT_POINT" >/dev/null
rm -rf -- "$MOUNT_POINT"
MOUNT_POINT=""
}

WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/openwhisper-macos-build.XXXXXX")"
if [[ "$MODE" == verify ]]; then
    mkdir -p build
    verify_dmg
    exit 0
fi
if [[ "$MODE" == build ]]; then
    freeze_app
elif (( NOTARIZE )); then
    /usr/bin/python3 -I scripts/sign_macos_bundle.py "$DIST_APP" \
        "$REPO_ROOT/installer/macos/OpenWhisper.entitlements"
elif [[ "${MACOS_REQUIRE_SIGNING:-}" == true ]]; then
    fail "protected packaging requires signing and notarization"
fi
verify_frozen_app
package_app
if [[ "$MODE" == build ]]; then
    verify_dmg
fi

if (( NOTARIZE )); then
    step "Signing, notarizing and stapling the DMG"
    codesign --sign "$OPENWHISPER_MACOS_CODESIGN_IDENTITY" --timestamp "$DMG_ARTIFACT"
    notarize "$DMG_ARTIFACT" dmg
    xcrun stapler staple "$DMG_ARTIFACT"
    xcrun stapler validate "$DMG_ARTIFACT"
    spctl --assess --type open --context context:primary-signature --verbose=2 "$DMG_ARTIFACT"
fi

dmg_bytes="$(stat -f%z "$DMG_ARTIFACT" 2>/dev/null || wc -c <"$DMG_ARTIFACT")"
dmg_hash="$(shasum -a 256 "$DMG_ARTIFACT" | awk '{print $1}')"

step "Build complete"
echo ""
echo "  DMG     : $DMG_ARTIFACT"
echo "  App     : $DIST_APP"
echo "  Version : $VERSION"
echo "  Arch    : arm64"
echo "  Size    : $(format_size "$dmg_bytes")  (app $(format_size "$app_bytes"))"
echo "  SHA-256 : $dmg_hash"
echo ""
if (( NOTARIZE )); then
    echo "  Developer ID signed, notarized and stapled: Gatekeeper opens it normally."
else
    echo "  The app inside this DMG is not notarized ($([[ -n "${OPENWHISPER_MACOS_CODESIGN_IDENTITY:-}" ]] \
        && echo "Developer ID signed" || echo "ad-hoc signed"))."
    echo "  Gatekeeper will warn on first open; users approve via System Settings →"
    echo "  Privacy & Security → Open Anyway."
fi
echo "  Do not disable Gatekeeper or strip quarantine attributes as install advice."
echo ""
