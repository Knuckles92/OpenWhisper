"""Meeting Mode platform support policy.

Meeting Mode captures two channels: a microphone, which PortAudio provides
everywhere, and system audio, which has a first-class path on Windows
(WASAPI/soundcard) and macOS (Core Audio Process Taps on macOS 14.2+, falling
back to ScreenCaptureKit on macOS 13–14.1). Linux x86_64/aarch64 has a
complete PulseAudio / PipeWire-Pulse implementation in-tree, but public
``meeting_mode_supported`` promotion stays gated until the manual hardware
release matrix is attested.

macOS support carries a condition Windows does not: system audio is gated by a
macOS privacy grant. On macOS 14.2+ Core Audio Process Taps use the lighter
"System Audio Recording Only" grant (``NSAudioCaptureUsageDescription``) with
no Screen Recording prompt or app restart required. On macOS 13–14.1
ScreenCaptureKit uses the Screen Recording TCC grant, checked separately so the
UI can walk the user to System Settings rather than silently recording a
mic-only meeting.
"""
from __future__ import annotations

import logging
import platform as platform_module
import subprocess
import sys
from typing import Optional

logger = logging.getLogger(__name__)

#: ScreenCaptureKit gained system-audio capture in macOS 13 (Ventura).
MIN_MACOS_MAJOR = 13

#: Deep link to the pane holding both Screen Recording and System Audio
#: Recording Only grants ("Screen & System Audio Recording" since macOS 14).
SCREEN_RECORDING_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security"
    "?Privacy_ScreenCapture"
)

_TCCUTIL = "/usr/bin/tccutil"
_TCCUTIL_TIMEOUT_S = 10

_LINUX_X86_64_ALIASES = frozenset({"x86_64", "amd64", "x64"})
_LINUX_AARCH64_ALIASES = frozenset({"aarch64", "arm64"})


def normalize_linux_machine(machine: Optional[str] = None) -> Optional[str]:
    """Return ``linux_x86_64`` / ``linux_aarch64``, or None when unsupported."""
    raw = (machine if machine is not None else platform_module.machine()).strip().lower()
    if raw in _LINUX_X86_64_ALIASES:
        return "linux_x86_64"
    if raw in _LINUX_AARCH64_ALIASES:
        return "linux_aarch64"
    return None


def _macos_major(release: Optional[str] = None) -> int:
    """Major macOS version, or 0 when it cannot be determined."""
    release = release if release is not None else platform_module.mac_ver()[0]
    try:
        return int(release.split(".")[0]) if release else 0
    except ValueError:
        return 0


def linux_meeting_implementation_ready(machine: Optional[str] = None) -> bool:
    """True when the Linux Meeting Mode implementation covers this arch.

    Distinct from public ``meeting_mode_supported``: the code path is complete
    for x86_64/aarch64, but promotion remains gated on hardware attestation.
    """
    return normalize_linux_machine(machine) is not None


def meeting_mode_supported(
    platform: Optional[str] = None,
    machine: Optional[str] = None,
) -> bool:
    """True when this OS is publicly promoted as a Meeting Mode platform."""
    platform = platform or sys.platform
    if platform.startswith("win"):
        return True
    if platform == "darwin":
        major = _macos_major()
        # Unknown macOS versions fail closed: ScreenCaptureKit audio needs a
        # known Ventura+ baseline rather than an optimistic guess.
        return major >= MIN_MACOS_MAJOR
    # Linux implementation exists, but public support stays gated until the
    # manual x86_64/aarch64 hardware release matrix is attested.
    if platform.startswith("linux"):
        return False
    return False


def meeting_setup_available() -> bool:
    """Include Linux preview hosts with a system-audio implementation."""
    return meeting_mode_supported() or (
        sys.platform.startswith("linux") and linux_meeting_implementation_ready()
    )


def meeting_unsupported_os_name(platform: Optional[str] = None) -> str:
    """User-facing OS name for unsupported-platform copy."""
    platform = platform or sys.platform
    if platform == "darwin":
        return "macOS"
    if platform.startswith("linux"):
        return "Linux"
    return "this platform"


def system_audio_permission_required(platform: Optional[str] = None) -> bool:
    """True when this OS gates system-audio capture behind a user grant."""
    return (platform or sys.platform) == "darwin"


def uses_coreaudio_tap(platform: Optional[str] = None) -> bool:
    """True when macOS system audio can use Core Audio Process Taps (14.2+).

    Core Audio Process Taps need only "System Audio Recording Only" instead of
    full Screen Recording, and macOS prompts natively on first capture without
    requiring a quit/relaunch.
    """
    if (platform or sys.platform) != "darwin":
        return False
    try:
        from meeting.capture.coreaudio_tap import CoreAudioTapLoopbackSource

        return CoreAudioTapLoopbackSource.available()
    except Exception:
        logger.debug("Core Audio process tap probe failed", exc_info=True)
        return False


def screen_recording_required_for_meeting(platform: Optional[str] = None) -> bool:
    """True when meeting system audio requires the Screen Recording preflight.

    False on macOS 14.2+ where Core Audio Process Taps handle system audio
    directly without Screen Recording.
    """
    return system_audio_permission_required(platform) and not uses_coreaudio_tap(platform)


def reset_stale_system_audio_grant() -> bool:
    """Remove this frozen app's stale system-audio TCC entry so macOS re-prompts.

    Only operates on a frozen ``.app`` bundle; development launches run as
    Python.app whose shared entry must not be reset.
    """
    if sys.platform != "darwin":
        return False
    from services.input.accessibility_grant import _frozen_bundle_id

    bundle_id = _frozen_bundle_id()
    if not bundle_id:
        return False
    services = ("AudioCapture",) if uses_coreaudio_tap() else ("ScreenCapture",)
    reset_any = False
    for service in services:
        try:
            result = subprocess.run(
                [_TCCUTIL, "reset", service, bundle_id],
                capture_output=True,
                text=True,
                timeout=_TCCUTIL_TIMEOUT_S,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not reset the %s entry: %s", service, exc)
            continue
        if result.returncode == 0:
            logger.info("Removed the stale %s entry for %s", service, bundle_id)
            reset_any = True
        else:
            logger.warning(
                "tccutil could not reset %s: %s",
                service,
                (result.stderr or result.stdout).strip(),
            )
    return reset_any


def system_audio_permission_granted() -> bool:
    """Whether system audio can be captured without prompting the user.

    Uses the preflight API, which reports the current grant without raising
    a dialog, so the capture watchdog and start-time checks can call it
    freely. Returns True off macOS, where no grant applies.
    """
    if not system_audio_permission_required():
        return True
    try:
        from Quartz import CGPreflightScreenCaptureAccess
    except Exception as exc:
        logger.warning("Could not preflight the Screen Recording grant: %s", exc)
        return False
    try:
        return bool(CGPreflightScreenCaptureAccess())
    except Exception:
        logger.exception("Screen Recording preflight failed")
        return False


def request_system_audio_permission() -> bool:
    """Ask macOS for the Screen Recording grant, prompting once if needed.

    macOS shows its dialog only the first time a given binary asks; after a
    denial the request returns False immediately and the user has to change it
    in System Settings, which is why callers pair this with a link there.

    Returns:
        True when the grant is held afterwards.
    """
    if not system_audio_permission_required():
        return True
    try:
        from Quartz import CGRequestScreenCaptureAccess
    except Exception as exc:
        logger.warning("Could not request the Screen Recording grant: %s", exc)
        return False
    try:
        return bool(CGRequestScreenCaptureAccess())
    except Exception:
        logger.exception("Screen Recording request failed")
        return False
