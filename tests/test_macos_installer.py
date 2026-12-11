"""Static contract tests for the Apple Silicon macOS DMG packaging path.

These run on every platform. They do not freeze a real ``.app``; that requires
Darwin arm64 and is exercised by ``scripts/build_installer_macos.sh`` in CI.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = ROOT / "scripts" / "build_installer_macos.sh"
SPEC = ROOT / "OpenWhisper.spec"
WORKFLOW = ROOT / ".github" / "workflows" / "build-installers.yml"
GENERATE_ICON = ROOT / "scripts" / "generate_icon.py"
CONSTRAINTS = ROOT / "requirements-release-constraints.txt"
ENTRYPOINT = ROOT / "main.py"


def _bash() -> str:
    bash = shutil.which("bash")
    if os.name == "nt":
        # Prefer Git Bash over an inaccessible WindowsApps/WSL launcher alias.
        git = shutil.which("git")
        candidates = ([Path(git).resolve().parent.parent / "bin" / "bash.exe"] if git else [])
        candidates += [Path(os.environ[key]) / "Git" / "bin" / "bash.exe"
                       for key in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(key)]
        bash = next((str(path) for path in candidates if path.is_file()), bash)
    if not bash:
        pytest.skip("Bash is unavailable; native macOS CI validates shell syntax")
    return bash


def test_macos_build_script_is_executable_and_valid_bash():
    assert BUILD_SCRIPT.is_file()
    assert os.access(BUILD_SCRIPT, os.X_OK)
    completed = subprocess.run(
        [_bash(), "-n"],
        input=BUILD_SCRIPT.read_bytes().replace(b"\r\n", b"\n"),
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    ("errors", "succeeds", "calls", "sleeps"),
    [
        (["Resource busy", "Resource busy"], True, 3, "10 20 "),
        (["Resource busy"] * 3, False, 3, "10 20 "),
        (["No space left on device"], False, 1, ""),
    ],
    ids=["busy-then-created", "busy-every-time", "other-error-not-retried"],
)
def test_create_dmg_retries_only_a_busy_volume(errors, succeeds, calls, sleeps):
    script = BUILD_SCRIPT.read_text(encoding="utf-8").replace("\r\n", "\n")
    function = re.search(r"^create_dmg\(\) \{\n.*?^\}\n", script, re.S | re.M).group(0)
    # Stub the commands it calls: hdiutil fails with each queued error in turn.
    # It runs in a $(...) subshell, so its call count lives in a file.
    harness = "\n".join([
        "set -Eeuo pipefail",
        "APP_NAME=OpenWhisper STAGE_DIR=stage DMG_ARTIFACT=out.dmg",
        "errors=(" + " ".join(f'"hdiutil: create failed - {e}"' for e in errors) + ")",
        'log="$(mktemp)" slept=""',
        'hdiutil() { local n; n=$(wc -l < "$log"); echo >> "$log";'
        ' local e="${errors[$n]:-}"; [[ -z "$e" ]] || { echo "$e" >&2; return 1; }; }',
        'sleep() { slept+="$1 "; }',
        'report() { echo "calls=$(wc -l < "$log" | tr -d " ") slept=$slept"; rm -f "$log"; }',
        'fail() { report; exit 1; }',
        function,
        "create_dmg",
        "report",
    ])
    completed = subprocess.run(
        [_bash(), "-c", harness], capture_output=True, text=True, check=False, timeout=10
    )
    assert (completed.returncode == 0) is succeeds, completed.stderr
    assert completed.stdout.rstrip("\n") == f"calls={calls} slept={sleeps}"


@pytest.mark.parametrize(
    ("load_commands", "verdict"),
    [
        ("      cmd LC_BUILD_VERSION\n platform 1\n    minos 14.0\n      sdk 15.2", "14.0 loads"),
        ("      cmd LC_BUILD_VERSION\n    minos 15.0", "15.0 too new"),
        ("      cmd LC_BUILD_VERSION\n    minos 14.2", "14.2 too new"),
        # LC_SOURCE_VERSION also prints a "version" line; only the minimum counts.
        ("      cmd LC_SOURCE_VERSION\n  version 15.0\n      cmd LC_VERSION_MIN_MACOSX\n"
         "  version 10.13\n      sdk 10.15", "10.13 loads"),
    ],
    ids=["build-version", "next-major", "point-release", "pre-xcode10"],
)
def test_deployment_target_audit_reads_the_arm64_minimum(load_commands, verdict):
    script = BUILD_SCRIPT.read_text(encoding="utf-8").replace("\r\n", "\n")
    functions = "".join(
        re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", script, re.S | re.M).group(0)
        for name in ("arm64_minos", "version_newer")
    )
    # otool answers only for the arm64 slice, as on a universal binary.
    harness = "\n".join([
        "set -Eeuo pipefail",
        'otool() { [[ "$1 $2 $3" == "-arch arm64 -l" ]] || return 1; printf "%s\\n" "$LOAD"; }',
        functions,
        'minos="$(arm64_minos binary)"',
        'if version_newer "$minos" 14.0; then echo "$minos too new"; else echo "$minos loads"; fi',
    ])
    completed = subprocess.run(
        [_bash(), "-c", harness], capture_output=True, text=True, check=False, timeout=10,
        env={**os.environ, "LOAD": load_commands},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.rstrip("\n") == verdict


def test_version_newer_compares_dotted_releases():
    script = BUILD_SCRIPT.read_text(encoding="utf-8").replace("\r\n", "\n")
    function = re.search(r"^version_newer\(\) \{\n.*?^\}\n", script, re.S | re.M).group(0)
    pairs = [("15", "14.6", 1), ("14.0.1", "14.0", 1), ("14", "14.0", 0), ("13.5", "14.0", 0), ("0", "11.0", 0)]
    harness = "\n".join([function] + [
        f'version_newer {a} {b} && echo {a}:1 || echo {a}:0' for a, b, _ in pairs
    ])
    completed = subprocess.run(
        [_bash(), "-c", harness], capture_output=True, text=True, check=False, timeout=10
    )
    assert completed.stdout.split() == [f"{a}:{newer}" for a, _, newer in pairs], completed.stderr


def test_spec_builds_macos_app_bundle_with_stable_identity():
    spec = SPEC.read_text(encoding="utf-8")
    assert 'MACOS_BUNDLE_IDENTIFIER = "tech.fiorilabs.openwhisper"' in spec
    assert 'MACOS_MINIMUM_SYSTEM_VERSION = "14.0"' in spec
    assert "app = BUNDLE(" in spec
    assert 'name=f"{APP_NAME}.app"' in spec
    assert 'bundle_identifier=MACOS_BUNDLE_IDENTIFIER' in spec
    assert '"LSMinimumSystemVersion": MACOS_MINIMUM_SYSTEM_VERSION' in spec
    assert '"NSMicrophoneUsageDescription"' in spec
    assert '"NSAudioCaptureUsageDescription"' in spec
    assert "NSScreenCaptureUsageDescription" not in spec
    assert 'target_arch = "arm64" if sys.platform == "darwin" else None' in spec
    assert "OPENWHISPER_MACOS_CODESIGN_IDENTITY" in spec
    # Entitlements only for a Developer ID (hardened runtime) build.
    assert "entitlements_file=str(MACOS_ENTITLEMENTS) if _codesign_identity else None" in spec
    assert "No App Sandbox" in spec


def test_hardened_runtime_entitlements_are_minimal_and_valid():
    import plistlib

    with open(ROOT / "installer" / "macos" / "OpenWhisper.entitlements", "rb") as handle:
        entitlements = plistlib.load(handle)
    assert entitlements == {
        "com.apple.security.device.audio-input": True,
        "com.apple.security.cs.disable-library-validation": True,
        "com.apple.security.cs.allow-jit": True,
        "com.apple.security.cs.allow-unsigned-executable-memory": True,
    }
    # No sandbox, Apple Events or other capabilities beyond the above.
    assert not any(key.startswith("com.apple.security.app-sandbox") for key in entitlements)


def test_spec_retains_lazy_macos_framework_imports():
    spec = SPEC.read_text(encoding="utf-8")
    for name in (
        "objc",
        "Foundation",
        "HIServices",
        "ScreenCaptureKit",
        "CoreMedia",
        "Quartz",
    ):
        assert f'"{name}"' in spec


def test_package_self_test_imports_macos_capture_stack():
    source = ENTRYPOINT.read_text(encoding="utf-8")
    # Keep the Darwin branch self-contained so a freeze cannot pass without SCK.
    darwin_block = source.split('elif sys.platform == "darwin":', 1)[1].split(
        "else:", 1
    )[0]
    for name in (
        "objc",
        "Foundation",
        "HIServices",
        "ScreenCaptureKit",
        "CoreMedia",
        "Quartz",
    ):
        assert f'"{name}"' in darwin_block


def test_release_constraints_pin_darwin_pyobjc():
    text = CONSTRAINTS.read_text(encoding="utf-8")
    required = (
        "pyobjc-core==12.2.2",
        "pyobjc-framework-ApplicationServices==12.2.2",
        "pyobjc-framework-Cocoa==12.2.2",
        "pyobjc-framework-CoreMedia==12.2.2",
        "pyobjc-framework-CoreText==12.2.2",
        "pyobjc-framework-Quartz==12.2.2",
        "pyobjc-framework-ScreenCaptureKit==12.2.2",
    )
    for pin in required:
        assert pin in text
        assert f'{pin} ; sys_platform == "darwin"' in text


def test_generate_icon_builds_icns_under_build_on_darwin():
    source = GENERATE_ICON.read_text(encoding="utf-8")
    assert 'ICNS_OUTPUT_PATH = REPO_ROOT / "build" / "macos" / "openwhisper.icns"' in source
    assert "def build_icns" in source
    assert "ICNS_BASE_SIZES = (16, 32, 128, 256, 512)" in source
    assert 'iconutil' in source
    assert 'if sys.platform == "darwin":' in source
    assert "build_icns()" in source


def test_macos_build_script_enforces_host_and_artifact_contract():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert '[[ "$(uname -s)" == "Darwin" ]]' in script
    assert '[[ "$(uname -m)" == "arm64" ]]' in script
    assert 'DMG_ARTIFACT="$OUTPUT_DIR/${APP_NAME}-${VERSION}-macos-arm64.dmg"' in script
    assert "tech.fiorilabs.openwhisper" in script
    assert "LSMinimumSystemVersion" in script
    assert "NSMicrophoneUsageDescription" in script
    assert "NSAudioCaptureUsageDescription" in script
    assert "NSScreenCaptureUsageDescription" in script  # explicitly rejected
    assert "must not be invented" in script
    assert "codesign --verify --deep --strict" in script
    assert 'codesign --verify --deep --strict --verbose=2 "$MOUNTED_APP"' in script
    assert 'rm -rf -- "$MOUNT_POINT"' in script
    # Gatekeeper gates only the notarized build; the ad-hoc preview cannot pass.
    notarized = [block.split("\nfi\n", 1)[0] for block in script.split("if (( NOTARIZE )); then")[1:]]
    outside = script
    for block in notarized:
        outside = outside.replace(block, "")
    # The fresh verification runner independently checks both stapled products.
    verify = outside.split('if [[ "${MACOS_REQUIRE_SIGNING:-}" == true ]]; then')[1].split("\nfi")[0]
    assert verify.count("spctl --assess") == 2
    assert not re.search(r"(^|\n)\s*spctl\b", outside.replace(verify, ""))
    assert sum("spctl --assess" in block for block in notarized) == 2
    assert "lipo -archs" in script
    assert 'version_newer "$minos" "$MIN_OS"' in script
    assert "otool -L" in script
    assert "hdiutil create" in script
    assert "-format UDZO" in script
    assert 'ln -s /Applications' in script
    assert '"$APP_BIN" --version' in script
    assert '"$APP_BIN" --self-test' in script
    assert "OPENWHISPER_MACOS_CODESIGN_IDENTITY" in script
    assert "Do not disable Gatekeeper" in script


def test_release_workflow_includes_macos_arm64_dmg():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "runs-on: macos-15" in workflow
    assert 'test "$(uname -m)" = "arm64"' in workflow
    assert "./scripts/build_installer_macos.sh --clean" in workflow
    assert "OpenWhisper-*-macos-arm64.dmg" in workflow
    assert "needs: [source, qualification, qualification-reuse, windows, linux, macos]" in workflow
    assert "expected_artifacts=13" in workflow
    qualification = (ROOT / ".github/workflows/qualify-release.yml").read_text(encoding="utf-8")
    assert 'gh release upload "$RELEASE_TAG" release/* --clobber' in qualification
    assert "check_release_qualification.py" in qualification
    macos = workflow.split("\n  macos-sign:")[1].split("\n  macos:")[0]
    before, signing = macos.split("      - name: Validate and import macOS signing credentials\n")
    signing, after = signing.split("      - name: Sign and package without executing the apps\n")
    for name in _SIGNING_SECRETS:
        reference = "${{ secrets." + name + " }}"
        assert reference in signing and workflow.count(reference) == 1
    assert "environment: macos-signing" in before
    assert "github.ref == 'refs/heads/main' && needs.source.outputs.commit == github.sha" in before
    assert "persist-credentials: false" in before
    assert "--package-frozen" in after
    assert "--verify-dmg" not in macos and "uv sync" not in macos
    assert "needs: [source, macos-sign]" in workflow
    assert "needs: [source, macos-freeze]" in macos
    assert 'echo "OPENWHISPER_MACOS_CODESIGN_IDENTITY=$identity"' in macos
    assert "security delete-keychain" in macos and "if: always()" in macos
    assert 'rm -f "$RUNNER_TEMP/developer-id.p12" "$RUNNER_TEMP/notary-key.p8"' in after
    assert "APPLE_ID" not in workflow


def test_macos_build_notarizes_only_with_credentials_and_identity():
    script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "NOTARIZE=0" in script
    assert "OPENWHISPER_MACOS_NOTARY_PROFILE" in script
    assert "OPENWHISPER_MACOS_NOTARY_KEY" in script
    assert "notarization needs OPENWHISPER_MACOS_CODESIGN_IDENTITY" in script
    assert 'xcrun notarytool submit "$artifact"' in script
    assert 'xcrun stapler staple "$DIST_APP"' in script
    assert 'xcrun stapler staple "$DMG_ARTIFACT"' in script
    assert 'codesign --sign "$OPENWHISPER_MACOS_CODESIGN_IDENTITY" --timestamp "$DMG_ARTIFACT"' in script
    assert "missing the hardened runtime" in script
    assert "^Authority=Developer ID Application:" in script
    assert "^TeamIdentifier=[A-Z0-9]+$" in script
    # The DMG is staged from the stapled app, and hashed after its own staple.
    assert script.index('xcrun stapler staple "$DIST_APP"') < script.index('ditto -- "$DIST_APP"')
    assert script.index('xcrun stapler staple "$DMG_ARTIFACT"') < script.index('dmg_hash="$(shasum')


_SIGNING_SECRETS = (
    "MACOS_CERTIFICATE_P12", "MACOS_CERTIFICATE_PASSWORD", "MACOS_NOTARY_KEY_P8",
    "MACOS_NOTARY_KEY_ID", "MACOS_NOTARY_ISSUER",
)


@pytest.mark.parametrize("missing,required,succeeds", [
    ("all", False, True),
    ("all", True, False),
    ("", False, True),
    ("", True, True),
    ("wrong-identity", True, False),
    ("bad-notary", True, False),
    *((name, False, False) for name in _SIGNING_SECRETS),
])
def test_signing_preflight_prevents_silent_adhoc_fallback(tmp_path, missing, required, succeeds):
    workflow = WORKFLOW.read_text(encoding="utf-8")
    macos = workflow.split("\n  macos-sign:")[1].split("\n  macos:")[0]
    assert "MACOS_REQUIRE_SIGNING: ${{ vars.MACOS_REQUIRE_SIGNING }}" in macos
    step = macos.split("      - name: Validate and import macOS signing credentials\n")[1]
    script = textwrap.dedent(step.split("        run: |\n")[1].split("      - name:")[0])
    # Exercise the entire step without touching a real keychain or Apple account.
    stubs = """
    security() {
        if [[ "$1" == find-identity && "$MISSING" != wrong-identity ]]; then
            echo '1) ABC "Developer ID Application: Example (TEAM)"'
        fi
    }
    openssl() { echo test-password; }
    xcrun() {
        [[ "$1 $2 $3" == "notarytool history --key" && -s "$4" && "$MISSING" != bad-notary ]]
    }
    """
    env = {**os.environ, **dict.fromkeys(_SIGNING_SECRETS, "test-secret-value")}
    env.update(RUNNER_TEMP=".", GITHUB_ENV="build-env", MISSING=missing)
    env["MACOS_CERTIFICATE_P12"] = env["MACOS_NOTARY_KEY_P8"] = "dGVzdA=="
    for name in _SIGNING_SECRETS:
        if missing in (name, "all"):
            env[name] = ""
    env["MACOS_REQUIRE_SIGNING"] = "true" if required else "false"
    result = subprocess.run(
        [_bash(), "-euo", "pipefail", "-c", stubs + script], env=env, cwd=tmp_path,
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
    assert "test-secret-value" not in result.stdout + result.stderr
    assert (tmp_path / "build-env").exists() is (succeeds and not missing)
    assert not (tmp_path / "developer-id.p12").exists()
    if missing == "all" and not required:
        assert "::warning::Ad-hoc preview" in result.stdout


def test_frozen_macos_install_channel_is_notify_only():
    from services.update.app_update import (
        ApplyMode,
        InstallChannel,
        ReleaseAsset,
        ReleaseInfo,
        can_apply,
        channel_label,
        resolve_release_apply_mode,
    )

    assert channel_label(InstallChannel.INSTALLER, "darwin") == "macOS application"

    windows_asset = ReleaseAsset(
        url="https://example.invalid/OpenWhisper-Setup.exe",
        name="OpenWhisper-Setup.exe",
        size_bytes=123,
        sha256="a" * 64,
    )
    release = ReleaseInfo(
        version="9.9.9",
        tag_name="v9.9.9",
        html_url="https://example.invalid/release",
        notes="",
        setup_asset=windows_asset,
        native_asset=windows_asset,
    )
    assert resolve_release_apply_mode(
        InstallChannel.INSTALLER,
        release,
        platform_name="darwin",
    ) == ApplyMode.NOTIFY_ONLY
    assert not can_apply(
        InstallChannel.INSTALLER,
        release,
        platform_name="darwin",
    )


@pytest.mark.parametrize("ref,tag,allowed", [
    ("refs/heads/main", "", True),
    ("refs/heads/main", "v2.9.10", True),
    ("refs/heads/main", "refs/pull/1/head", False),
    ("refs/heads/main", "feature", False),
    ("refs/tags/v2.9.10", "", False),
    ("refs/heads/other", "v2.9.10", False),
])
def test_dispatch_ref_filter(ref, tag, allowed):
    import yaml

    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["source"]["steps"]
    result = subprocess.run(
        [_bash(), "-e", "-c", steps[0]["run"]], capture_output=True, check=False, timeout=10,
        env={**os.environ, "GITHUB_REF": ref, "RELEASE_TAG": tag},
    )
    assert (result.returncode == 0) is allowed
    assert 'if [[ "$commit" != "$GITHUB_SHA" ]]' in steps[2]["run"]


def test_bundle_signing_is_inside_out_without_executing_binaries(tmp_path, monkeypatch):
    from scripts.sign_macos_bundle import signing_order

    app = tmp_path / "OpenWhisper.app"
    framework = app / "Contents" / "Frameworks" / "Python.framework"
    framework.mkdir(parents=True)
    binary = framework / "Python"
    binary.write_bytes(bytes.fromhex("cffaedfe"))
    (framework / "Info.plist").write_text("metadata", encoding="utf-8")
    calls = []

    def fake_file(args, **kwargs):
        calls.append(args)
        return "Mach-O 64-bit arm64"

    monkeypatch.setattr(subprocess, "check_output", fake_file)
    assert list(signing_order(app)) == [binary.resolve(), framework.resolve(), app.resolve()]
    assert calls == [["/usr/bin/file", "-b", str(binary.resolve())]]


def test_bundle_signing_refuses_external_symlink(tmp_path):
    from scripts.sign_macos_bundle import signing_order

    app = tmp_path / "Test.app"
    app.mkdir()
    try:
        (app / "external").symlink_to(tmp_path / "outside")
    except OSError:
        pytest.skip("This account cannot create symlinks")
    with pytest.raises(ValueError, match="escapes"):
        list(signing_order(app))


def test_release_workflow_supports_documented_setup_only_recovery():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "setup_only_windows:" in workflow
    assert "rm -f release/OpenWhisper-*-win64.tar.xz" in workflow
    assert "expected_artifacts=11" in workflow
    assert "expected_artifacts=13" in workflow
    qualification = (ROOT / ".github/workflows/qualify-release.yml").read_text(encoding="utf-8")
    assert 'gh release delete-asset "$RELEASE_TAG" "$archive_name" --yes' in qualification
    assert 'release/* --clobber' in qualification
