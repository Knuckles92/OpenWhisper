"""Application update checks and verified platform handoff.

Qt-free. GitHub Releases is the production network source of truth, with an
API-free fallback through its release redirect and checksum asset. Nothing
is fetched from the project website. ``_version.__version__`` is compared as
semver against the latest stable tag; git commit distance is ignored.

Copies on the opt-in beta release track (:class:`ReleaseTrack`) also consider
GitHub prereleases and are offered whichever published release has the
highest version. Betas use ordinary ``major.minor.patch`` tags; only GitHub's
prerelease flag marks them, so promoting one to stable needs no rebuild.

Validated HKCU Windows installs may hand a verified ``tar.xz`` to
``OpenWhisperUpdater.exe``; other Windows installs use the setup exe. Native
Linux package installs, source copies, and git checkouts are notify-only.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Final, List, Optional, Tuple

from _version import __version__
from config import bundle_root, config, is_frozen, local_app_dir
from services.update.app_update_apply import (
    InstallRegistration,
    UpdateApplyError,
    UpdateCanceled,
    UpdateRequiresSetup,
    discover_install_registration,
    prepare_candidate,
    resolve_apply_mode,
    running_app_dir,
)
from services.system.edition import current_edition
from services.settings import (
    SettingsKey,
    resolve_update_beta_track_enabled,
    resolve_update_check_enabled,
    resolve_update_notify_enabled,
    settings_manager,
)
from services.update.move_file import (
    MAX_MOVE_FILE_BYTES,
    MOVE_FILE_URL,
    MoveOffer,
    is_next_app,
    parse_move_file,
)
from services.update.update_contract import (
    ApplyMode,
    archive_asset_name,
    encode_native_result,
    macos_asset_name,
    normalize_version,
    setup_asset_name,
    updates_root,
)
from services.update.verified_download import (
    DownloadCanceled,
    DownloadError,
    describe_network_error,
    download_verified,
    open_url,
    response_header,
)
from services.update.verified_files import NotARegularFile, sha256_file

logger = logging.getLogger(__name__)

GITHUB_REPO: Final[str] = "Knuckles92/OpenWhisper"
LATEST_RELEASE_URL: Final[str] = (
    f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
)
# Newest releases first, prereleases included; drafts are only listed for
# authenticated maintainers and are skipped regardless. Releases older than
# the thirty newest carry lower versions than those on this page.
RELEASE_LIST_URL: Final[str] = (
    f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=30"
)
RELEASES_PAGE_URL: Final[str] = f"https://github.com/{GITHUB_REPO}/releases"
LATEST_RELEASE_PAGE_URL: Final[str] = f"{RELEASES_PAGE_URL}/latest"
UPDATE_FEED_ENV: Final[str] = "OPENWHISPER_UPDATE_FEED_URL"
_FAILED_CHECK_INTERVAL_S: Final[int] = 60 * 60
_MAX_CHECKSUM_BYTES: Final[int] = 64 * 1024
_RATE_LIMIT_STATUS: Final[str] = (
    "Could not check for updates (GitHub rate limit)."
)
_RATE_LIMIT_MESSAGE: Final[str] = (
    "GitHub rate-limited this update check. Try again later, or open "
    f"{RELEASES_PAGE_URL}."
)
_MAX_ASSET_BYTES: Final[int] = 2 * 1024 * 1024 * 1024
# Release tags the beta track may select: exactly what the apply path's
# strict parser accepts, so a suffixed tag (``v2.9.0-rc.1``) is never offered.
_RELEASE_TAG_RE: Final[re.Pattern[str]] = re.compile(r"[vV]?\d+\.\d+\.\d+")
_DOWNLOAD_KEEP_WINDOW_S: Final[int] = 30
_MAX_REDIRECTS: Final[int] = 5
_GITHUB_RELEASE_ASSET_HOSTS: Final[Tuple[str, ...]] = (
    "release-assets.githubusercontent.com",
)
# Every host an update reaches: the release check, the asset link, and the
# asset CDN that link redirects to.
_UPDATE_HOSTS: Final[Tuple[str, ...]] = (
    "api.github.com",
    "github.com",
    *_GITHUB_RELEASE_ASSET_HOSTS,
)


class InstallChannel:
    """How the running copy was installed."""

    INSTALLER: Final[str] = "installer"
    GIT: Final[str] = "git"
    SOURCE: Final[str] = "source"


class ReleaseTrack:
    """Which GitHub releases this copy is offered.

    Not to be confused with :class:`InstallChannel`, which says how the copy
    was installed.
    """

    STABLE: Final[str] = "stable"
    BETA: Final[str] = "beta"


class UpdateStatus:
    """Result of comparing the local version to the latest stable tag."""

    UPDATE_AVAILABLE: Final[str] = "update_available"
    UP_TO_DATE: Final[str] = "up_to_date"
    DEVELOPMENT: Final[str] = "development"


class DownloadPhase:
    """Phases reported by download / prepare, plus the two commit phases."""

    DOWNLOADING: Final[str] = "downloading"
    VERIFYING: Final[str] = "verifying"
    EXTRACTING: Final[str] = "extracting"
    OPENING: Final[str] = "opening"
    RESTARTING: Final[str] = "restarting"
    ROLLING_BACK: Final[str] = "rolling_back"


class AppUpdateError(Exception):
    """User-facing update failure."""


class NoUsableRelease(AppUpdateError):
    """The release list was readable but names nothing this app can be offered."""


class OnlyNextAppReleased(AppUpdateError):
    """GitHub answered, and the newest release it names is version 3."""


@dataclass(frozen=True)
class ReleaseAsset:
    """A recognized update asset attached to a GitHub release."""

    url: str
    name: str
    size_bytes: int
    sha256: Optional[str]
    github_asset_id: Optional[int] = None


@dataclass(frozen=True)
class ReleaseInfo:
    """Parsed ``/releases/latest`` payload."""

    version: str
    tag_name: str
    html_url: str
    notes: str
    setup_asset: Optional[ReleaseAsset] = None
    native_asset: Optional[ReleaseAsset] = None
    macos_asset: Optional[ReleaseAsset] = None
    prerelease: bool = False

    @property
    def asset(self) -> Optional[ReleaseAsset]:
        """Preferred download for size display: native archive, else setup."""
        return self.native_asset or self.setup_asset


@dataclass(frozen=True)
class UpdateCheckResult:
    """Outcome of a local-vs-latest comparison, with enough data to apply."""

    status: str
    current_version: str
    channel: str
    release: Optional[ReleaseInfo]
    can_apply: bool
    apply_mode: str = ApplyMode.NOTIFY_ONLY
    git_hint: Optional[str] = None
    git_summary: Optional[str] = None
    release_track: str = ReleaseTrack.STABLE
    #: Version 3, when it is published for this copy. Never installed as an update.
    move_offer: Optional[MoveOffer] = None


ProgressCallback = Callable[[str, int, int], None]


def detect_channel(repo_root: Optional[str] = None) -> str:
    """Return the install channel of the running copy.

    Args:
        repo_root: Directory to inspect for a ``.git`` folder when not frozen.
            Defaults to :func:`bundle_root` (the repository root from source).

    Returns:
        One of :class:`InstallChannel`.
    """
    if is_frozen():
        return InstallChannel.INSTALLER
    root = repo_root if repo_root is not None else bundle_root()
    if os.path.isdir(os.path.join(root, ".git")):
        return InstallChannel.GIT
    return InstallChannel.SOURCE


def channel_label(channel: str, platform_name: Optional[str] = None) -> str:
    """Return a short human label for ``channel`` on the current platform."""
    if channel == InstallChannel.INSTALLER:
        platform_id = platform_name if platform_name is not None else sys.platform
        if platform_id.startswith("linux"):
            return "Linux package"
        if platform_id == "darwin":
            return "macOS application"
        return "Windows installer"
    if channel == InstallChannel.GIT:
        return "Source checkout (git)"
    return "Source copy"


def parse_version(raw: str) -> Tuple[int, int, int]:
    """Parse a version string into a ``(major, minor, patch)`` tuple.

    A leading ``v`` and any pre-release / build suffix are ignored so
    ``v2.1.1`` and ``2.1.1-rc.1`` both become ``(2, 1, 1)``. Non-numeric
    segments become ``0``. Missing segments are padded with zeros.

    Args:
        raw: Version or git tag.

    Returns:
        Three-integer tuple suitable for ordering.
    """
    text = normalize_version(raw)
    for separator in ("-", "+", " "):
        if separator in text:
            text = text.split(separator, 1)[0]
    parts = [part for part in text.split(".") if part != ""]
    numbers = []
    for part in parts[:3]:
        try:
            numbers.append(int(part))
        except ValueError:
            numbers.append(0)
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def compare_versions(current: str, latest: str) -> str:
    """Compare two version strings as ``major.minor.patch``.

    Args:
        current: Local ``_version.__version__``.
        latest: GitHub ``tag_name`` (``v`` prefix optional).

    Returns:
        :attr:`UpdateStatus.UPDATE_AVAILABLE` when ``current < latest``,
        :attr:`UpdateStatus.DEVELOPMENT` when ``current > latest``,
        otherwise :attr:`UpdateStatus.UP_TO_DATE`.
    """
    current_tuple = parse_version(current)
    latest_tuple = parse_version(latest)
    if current_tuple < latest_tuple:
        return UpdateStatus.UPDATE_AVAILABLE
    if current_tuple > latest_tuple:
        return UpdateStatus.DEVELOPMENT
    return UpdateStatus.UP_TO_DATE


def release_track(settings: Optional[Dict] = None) -> str:
    """Return this copy's :class:`ReleaseTrack` from settings.

    Stable unless the user opted in to beta updates in Settings, and stable
    when settings cannot be read.
    """
    if settings is None:
        try:
            settings = settings_manager.load_all_settings()
        except Exception as exc:
            logger.debug("Could not load the release track: %s", exc)
            return ReleaseTrack.STABLE
    if resolve_update_beta_track_enabled(settings):
        return ReleaseTrack.BETA
    return ReleaseTrack.STABLE


def release_track_changed(manager=None) -> None:
    """Make the next automatic check due now after the user switches tracks.

    Clearing the last successful check time keeps a stale offer (a beta the
    user just opted out of, or no beta yet for one who opted in) from
    lingering until the regular interval. Failed-check and rate-limit
    backoffs are kept.

    Args:
        manager: The settings manager the caller saved the track with.
    """
    try:
        (manager or settings_manager).update_settings(
            {}, remove=(SettingsKey.UPDATE_LAST_CHECK_AT,)
        )
    except Exception as exc:
        logger.warning("Could not reset the update check time: %s", exc)


def parse_last_check_at(raw: object) -> Optional[datetime]:
    """Parse a stored ``update_last_check_at`` ISO timestamp, or ``None``."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def seconds_until_auto_check(
    settings: Optional[Dict] = None,
    now: Optional[datetime] = None,
    interval_s: Optional[int] = None,
    channel: Optional[str] = None,
) -> Optional[float]:
    """Return how long until the next background GitHub check is due.

    The times come from settings, so they survive a restart. A launch passes
    ``interval_s=0``: it always asks, unless a check failed within the hour.

    Args:
        settings: Loaded settings dict. Loaded from disk when omitted.
        now: Clock to compare against the stored check times.
        interval_s: Minimum seconds between successful automatic checks.
        channel: A :class:`InstallChannel`. Detected when omitted.

    Returns:
        ``None`` when automatic checks are off: the user disabled them, or
        this is a git checkout, which follows ``main`` rather than releases.
        Otherwise the seconds until ``interval_s`` has passed since the last
        successful check and an hour since the last failed one; ``0`` when
        that is now.
    """
    if channel is None:
        channel = detect_channel()
    if channel == InstallChannel.GIT:
        return None
    if settings is None:
        settings = settings_manager.load_all_settings()
    if not resolve_update_check_enabled(settings):
        return None
    if interval_s is None:
        interval_s = config.UPDATE_CHECK_INTERVAL_S
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    due = now
    # A stored time in the future means the clock moved back; it says
    # nothing about when this copy last asked.
    for key, wait_s in (
        (SettingsKey.UPDATE_LAST_CHECK_AT, interval_s),
        (SettingsKey.UPDATE_LAST_FAILED_CHECK_AT, _FAILED_CHECK_INTERVAL_S),
    ):
        at = parse_last_check_at(settings.get(key))
        if at is not None and at <= now:
            due = max(due, at + timedelta(seconds=wait_s))
    return (due - now).total_seconds()


def shows_update_notice(status: str, settings: Optional[Dict] = None) -> bool:
    """Return whether the window and tray should offer the found release.

    Only :attr:`UpdateStatus.UPDATE_AVAILABLE` qualifies, and only while both
    automatic checks and notices are on.

    Args:
        status: A :class:`UpdateStatus` value.
        settings: Loaded settings dict. Loaded from disk when omitted.
    """
    if status != UpdateStatus.UPDATE_AVAILABLE:
        return False
    if settings is None:
        settings = settings_manager.load_all_settings()
    return resolve_update_check_enabled(settings) and resolve_update_notify_enabled(
        settings
    )


def _asset_ready(asset: Optional[ReleaseAsset]) -> bool:
    return bool(asset and asset.url and asset.sha256 and asset.size_bytes > 0)


def resolve_release_apply_mode(
    channel: str,
    release: Optional[ReleaseInfo],
    *,
    registration: Optional[InstallRegistration] = None,
    app_dir: Optional[str] = None,
    helper_present: Optional[bool] = None,
    platform_name: Optional[str] = None,
) -> str:
    """Return :class:`ApplyMode` for this channel and release."""
    if channel != InstallChannel.INSTALLER:
        return ApplyMode.NOTIFY_ONLY
    platform_id = platform_name if platform_name is not None else sys.platform
    if platform_id == "darwin":
        import platform

        apple_silicon = platform.machine().lower() in {"arm64", "aarch64"}
        if apple_silicon and _asset_ready(release.macos_asset if release else None):
            return ApplyMode.MACOS_DMG
        return ApplyMode.NOTIFY_ONLY
    if platform_id.startswith("linux"):
        # The system package manager owns /usr/lib/openwhisper. The
        # application may notify users of a release, but it must never
        # bypass that ownership.
        return ApplyMode.NOTIFY_ONLY
    native_ready = _asset_ready(release.native_asset if release else None)
    setup_ready = _asset_ready(release.setup_asset if release else None)
    return resolve_apply_mode(
        frozen=True,
        platform_name=platform_id,
        native_ready=native_ready,
        setup_ready=setup_ready,
        registration=registration,
        app_dir=app_dir,
        helper_present=helper_present,
    )


def can_apply(
    channel: str,
    release: Optional[ReleaseInfo],
    *,
    registration: Optional[InstallRegistration] = None,
    app_dir: Optional[str] = None,
    helper_present: Optional[bool] = None,
    platform_name: Optional[str] = None,
) -> bool:
    """Return whether this process may download a verified apply payload."""
    mode = resolve_release_apply_mode(
        channel,
        release,
        registration=registration,
        app_dir=app_dir,
        helper_present=helper_present,
        platform_name=platform_name,
    )
    return mode in (ApplyMode.NATIVE, ApplyMode.SETUP, ApplyMode.MACOS_DMG)


def source_update_hint(channel: str) -> Optional[str]:
    """Copy-paste commands for a source/git checkout, or ``None``."""
    if channel == InstallChannel.GIT:
        return "git pull --ff-only\npip install -r requirements.txt"
    return None


def local_git_summary(repo_root: Optional[str] = None) -> Optional[str]:
    """Return ``git describe`` for a checkout, or ``None`` if unavailable."""
    if detect_channel(repo_root) != InstallChannel.GIT:
        return None
    root = repo_root if repo_root is not None else bundle_root()
    try:
        completed = subprocess.run(
            ["git", "-C", root, "describe", "--tags", "--always", "--dirty"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    summary = (completed.stdout or "").strip()
    return summary or None


def parse_release_payload(
    payload: Dict,
    *,
    allow_prerelease: bool = False,
    edition: Optional[str] = None,
) -> ReleaseInfo:
    """Parse a GitHub release JSON object.

    Args:
        payload: Decoded API body (``/releases/latest`` or one list entry).
        allow_prerelease: The beta track: a published prerelease's assets are
            installable. Drafts never are, on any track.
        edition: ``"full"`` or ``"client"``. Defaults to :func:`current_edition`.

    Returns:
        Structured release metadata. ``asset.sha256`` is ``None`` when the
        setup exe is missing a ``digest`` — notify is still allowed, apply
        is not.

    Raises:
        AppUpdateError: The payload has no usable ``tag_name``.
    """
    tag_name = payload.get("tag_name")
    if not isinstance(tag_name, str) or not normalize_version(tag_name):
        raise AppUpdateError("The update server did not report a release version.")
    version = normalize_version(tag_name)
    html_url = payload.get("html_url")
    if not isinstance(html_url, str) or not html_url:
        html_url = f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
    notes = payload.get("body") if isinstance(payload.get("body"), str) else ""
    assets = payload.get("assets") or []
    prerelease = bool(payload.get("prerelease"))
    # Version 3 is a different app: its setup must not run over this install,
    # whatever its files are called. The release is still reported, with a link.
    installable = (
        not bool(payload.get("draft"))
        and (allow_prerelease or not prerelease)
        and not is_next_app(parse_version(version))
    )
    resolved_edition = edition if edition is not None else current_edition()
    setup_asset = None
    native_asset = None
    macos_asset = None
    if installable:
        setup_asset = _parse_named_asset(
            assets,
            expected_name=setup_asset_name(version, edition=resolved_edition),
            tag_name=tag_name,
        )
        native_asset = _parse_named_asset(
            assets,
            expected_name=archive_asset_name(version, edition=resolved_edition),
            tag_name=tag_name,
        )
        macos_asset = _parse_named_asset(
            assets,
            expected_name=macos_asset_name(version, edition=resolved_edition),
            tag_name=tag_name,
        )
    return ReleaseInfo(
        version=version,
        tag_name=tag_name,
        html_url=html_url,
        notes=notes.strip(),
        setup_asset=setup_asset,
        native_asset=native_asset,
        macos_asset=macos_asset,
        prerelease=prerelease,
    )


def select_newest_release(
    payload: object, *, edition: Optional[str] = None
) -> ReleaseInfo:
    """Pick the beta track's offer from a GitHub ``/releases`` list.

    Drafts, tags that are not plain ``major.minor.patch`` and version 3, which
    is not an update of this app, are skipped. The highest version wins; on a tie (``v2.6.01`` and ``v2.6.1``) a stable
    release beats a prerelease. Assets of the chosen release then pass every
    check :func:`parse_release_payload` applies to a stable release.

    Raises:
        NoUsableRelease: The list holds no usable release.
        AppUpdateError: The list is unreadable.
    """
    if not isinstance(payload, list):
        raise AppUpdateError(
            "The update server returned a response that could not be read."
        )
    best: Optional[Tuple[Tuple[int, int, int], bool, Dict]] = None
    for item in payload:
        if not isinstance(item, dict) or bool(item.get("draft")):
            continue
        tag_name = item.get("tag_name")
        if not isinstance(tag_name, str) or not _RELEASE_TAG_RE.fullmatch(
            tag_name.strip()
        ):
            continue
        if is_next_app(parse_version(tag_name)):
            continue
        key = (parse_version(tag_name), not bool(item.get("prerelease")))
        if best is None or key > best[:2]:
            best = (*key, item)
    if best is None:
        raise NoUsableRelease("The update server did not report a release version.")
    return parse_release_payload(
        best[2], allow_prerelease=True, edition=edition
    )


def _expected_asset_url(tag_name: str, filename: str) -> str:
    return (
        f"https://github.com/{GITHUB_REPO}/releases/download/"
        f"{tag_name}/{filename}"
    )


def _parse_named_asset(
    assets: object,
    *,
    expected_name: str,
    tag_name: str,
) -> Optional[ReleaseAsset]:
    if not isinstance(assets, list):
        return None
    matches: list = []
    expected_url = _expected_asset_url(tag_name, expected_name)
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        if not isinstance(name, str) or name != expected_name:
            continue
        state = item.get("state")
        if state not in (None, "uploaded"):
            continue
        url = item.get("browser_download_url") or ""
        if not isinstance(url, str) or not _asset_url_allowed(url, expected_url):
            continue
        try:
            size_bytes = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        if size_bytes <= 0 or size_bytes > _MAX_ASSET_BYTES:
            continue
        matches.append(
            ReleaseAsset(
                url=url,
                name=name,
                size_bytes=size_bytes,
                sha256=_digest_to_sha256(item.get("digest")),
                github_asset_id=(
                    item["id"]
                    if url == expected_url
                    and type(item.get("id")) is int
                    and item["id"] > 0
                    else None
                ),
            )
        )
    if len(matches) != 1:
        return None
    return matches[0]


def _asset_url_allowed(url: str, expected_url: str) -> bool:
    """Accept GitHub's exact download URL, or the same file on the feed's origin."""
    if url == expected_url:
        return True
    feed = update_feed_override()
    if not feed:
        return False
    same_file = url.rsplit("/", 1)[-1] == expected_url.rsplit("/", 1)[-1]
    return same_file and _url_origin(url) == _url_origin(feed)


def _url_origin(url: str) -> Tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme.lower(), parts.netloc.lower())


def _digest_to_sha256(raw: object) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    digest = raw.strip()
    prefix = "sha256:"
    if not digest.lower().startswith(prefix):
        return None
    hex_digest = digest[len(prefix):].strip().lower()
    if len(hex_digest) != 64:
        return None
    try:
        int(hex_digest, 16)
    except ValueError:
        return None
    return hex_digest


def _is_loopback_feed_url(url: str) -> bool:
    """Return whether ``url`` is the exact local soak-feed endpoint."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        address = ipaddress.ip_address(host)
        port = parts.port
    except (ValueError, TypeError):
        return False
    return bool(
        parts.scheme.lower() in ("http", "https")
        and address.is_loopback
        and port is not None
        and parts.username is None
        and parts.password is None
        and parts.path == "/releases/latest"
        and not parts.query
        and not parts.fragment
    )


def update_feed_override() -> Optional[str]:
    """Return a loopback-only stand-in named by ``OPENWHISPER_UPDATE_FEED_URL``.

    Production metadata stays pinned to GitHub. The override exists only for
    local pre-release soaking via :mod:`scripts.serve_update_feed`; accepting
    an arbitrary remote feed would let that feed supply both a package and its
    supposedly trusted digest.
    """
    value = os.environ.get(UPDATE_FEED_ENV, "").strip()
    if not value:
        return None
    if _is_loopback_feed_url(value):
        return value
    logger.warning("Ignoring unsafe %s value", UPDATE_FEED_ENV)
    return None


def latest_release_url(track: str = ReleaseTrack.STABLE) -> str:
    override = update_feed_override()
    if override:
        logger.warning("Update feed overridden by %s: %s", UPDATE_FEED_ENV, override)
        return override
    if track == ReleaseTrack.BETA:
        return RELEASE_LIST_URL
    return LATEST_RELEASE_URL


def fetch_latest_release(
    track: Optional[str] = None,
    *,
    edition: Optional[str] = None,
) -> ReleaseInfo:
    """Fetch GitHub metadata, using the public release when the API is limited.

    The fallback gets the stable tag from GitHub's latest-release redirect,
    and trusts only that release's SHA256SUMS.txt and exact asset URLs. It
    never scrapes HTML or infers a package digest. The loopback test feed
    stays independent of production fallback and API cooldown state.

    The beta track reads the release list instead of ``/releases/latest``.
    GitHub has no API-free way to name the newest prerelease, so while the
    API is rate-limited a beta copy falls back to the newest stable release,
    exactly like a stable copy; it sees the prerelease again once the API
    answers. It also asks for the newest stable release when nothing on the
    list is usable, as when version 3 releases fill it.

    Args:
        track: A :class:`ReleaseTrack`. Read from settings when omitted.
        edition: ``"full"`` or ``"client"``. Defaults to :func:`current_edition`.

    Raises:
        OnlyNextAppReleased: On the beta track, which passes over version 3,
            no version 2 release could be found.
        AppUpdateError: Network, HTTP, or payload failure.
    """
    if track is None:
        track = release_track()
    release = _fetch_track_release(track, edition=edition)
    if track == ReleaseTrack.BETA and is_next_app(parse_version(release.version)):
        raise OnlyNextAppReleased("Only version 3 is available.")
    return release


def _fetch_track_release(track: str, *, edition: Optional[str]) -> ReleaseInfo:
    url = latest_release_url(track)
    github_api = url in (LATEST_RELEASE_URL, RELEASE_LIST_URL)
    if github_api and _api_retry_pending():
        return _fetch_latest_release_from_web(edition=edition)
    try:
        with _open(
            url,
            extra_headers={"Accept": "application/vnd.github+json"},
        ) as response:
            raw = response.read()
    except Exception as exc:
        if github_api and _is_rate_limited(exc):
            _remember_api_rate_limit(exc)
            logger.info("GitHub API rate-limited; checking the public release instead")
            return _fetch_latest_release_from_web(edition=edition)
        raise AppUpdateError(_describe_update_error(exc)) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppUpdateError(
            "The update server returned a response that could not be read."
        ) from exc
    if url == RELEASE_LIST_URL:
        try:
            return select_newest_release(payload, edition=edition)
        except NoUsableRelease:
            logger.info("No usable release on the list; checking the latest one")
            return _fetch_track_release(ReleaseTrack.STABLE, edition=edition)
    if not isinstance(payload, dict):
        raise AppUpdateError("The update server returned a response that could not be read.")
    # The loopback soak feed serves one release; on the beta track its
    # prerelease assets are installable, as they would be from GitHub.
    return parse_release_payload(
        payload, allow_prerelease=track == ReleaseTrack.BETA, edition=edition
    )


def _api_retry_pending() -> bool:
    try:
        settings = settings_manager.load_all_settings()
        retry_at = parse_last_check_at(SettingsKey.UPDATE_API_RETRY_AT.read(settings))
        return retry_at is not None and retry_at > datetime.now(timezone.utc)
    except Exception as exc:
        logger.debug("Could not load GitHub API cooldown: %s", exc)
        return False


def _is_rate_limited(exc: BaseException) -> bool:
    if not isinstance(exc, urllib.error.HTTPError):
        return False
    return exc.code == 429 or (
        exc.code == 403 and (
            response_header(exc, "X-RateLimit-Remaining") == "0"
            or response_header(exc, "Retry-After") is not None
        )
    )


def _remember_api_rate_limit(exc: urllib.error.HTTPError) -> None:
    now = datetime.now(timezone.utc)
    retry_at = now + timedelta(seconds=60)
    # Honor both GitHub's primary reset and secondary Retry-After. A bad
    # header must not prevent the public-release fallback from running.
    for name, relative in (("X-RateLimit-Reset", False), ("Retry-After", True)):
        try:
            seconds = int(response_header(exc, name) or "")
            candidate = (
                now + timedelta(seconds=seconds)
                if relative
                else datetime.fromtimestamp(seconds, timezone.utc)
            )
            retry_at = max(retry_at, candidate)
        except (ValueError, OverflowError, OSError):
            continue
    _save_check_timestamp(SettingsKey.UPDATE_API_RETRY_AT, retry_at)


def _fetch_latest_release_from_web(
    *, edition: Optional[str] = None
) -> ReleaseInfo:
    """Use GitHub's API-free endpoints; missing hashes permit notification only."""
    tag, release_url = _latest_public_release_tag()
    version = normalize_version(tag)
    resolved_edition = edition if edition is not None else current_edition()
    assets = _public_release_assets(tag, version, edition=resolved_edition)
    return parse_release_payload(
        {
            "tag_name": tag,
            "html_url": release_url,
            "body": f"[Read the release notes on GitHub]({release_url}).",
            "assets": assets,
        },
        edition=resolved_edition,
    )


def _latest_public_release_tag() -> Tuple[str, str]:
    """Return the stable tag and release page URL GitHub's latest redirect names."""
    try:
        with _open(LATEST_RELEASE_PAGE_URL, method="HEAD") as response:
            release_url = response.geturl()
        match = re.fullmatch(
            re.escape(f"{RELEASES_PAGE_URL}/tag/") + r"(v?\d+\.\d+\.\d+)",
            release_url,
        )
        if match is None:
            raise AppUpdateError("GitHub did not report a stable release version.")
    except AppUpdateError:
        raise
    except Exception as exc:
        raise AppUpdateError(_describe_update_error(exc)) from exc
    return match.group(1), release_url


def _fetch_release_checksums(tag: str) -> Dict[str, str]:
    """Return ``{asset name: lowercase sha256}`` from the release's SHA256SUMS.txt."""
    with _open(_expected_asset_url(tag, "SHA256SUMS.txt")) as response:
        raw = response.read(_MAX_CHECKSUM_BYTES + 1)
    if len(raw) > _MAX_CHECKSUM_BYTES:
        raise ValueError("Release checksums exceed the size limit")
    hashes = {}
    for line in raw.decode("utf-8").splitlines():
        entry = re.fullmatch(
            r"([a-fA-F0-9]{64}) [ *]([A-Za-z0-9_.-]+)", line
        )
        if entry is None or entry[2] in hashes:
            raise ValueError("Release checksums are invalid or duplicated")
        hashes[entry[2]] = entry[1].lower()
    return hashes


def _public_release_assets(
    tag: str, version: str, *, edition: Optional[str] = None
) -> List[dict]:
    """Return API-style asset entries for checksummed assets this app can install."""
    assets = []
    resolved_edition = edition if edition is not None else current_edition()
    try:
        hashes = _fetch_release_checksums(tag)
        names = (
            setup_asset_name(version, edition=resolved_edition),
            archive_asset_name(version, edition=resolved_edition),
            macos_asset_name(version, edition=resolved_edition),
        )
        for name in names:
            if name not in hashes:
                continue
            asset = _release_asset_from_checksum(tag, name, hashes[name])
            if asset is not None:
                assets.append(asset)
    except Exception as exc:
        # The tag still supports an accurate version comparison. No checksum
        # or unreadable checksum means no automatic installation offer.
        logger.info(
            "Public release checksums unavailable: %s", _describe_update_error(exc)
        )
    return assets


def _release_asset_from_checksum(tag: str, name: str, digest: str) -> dict | None:
    url = _expected_asset_url(tag, name)
    try:
        with _open(url, method="HEAD") as response:
            size = int(response_header(response, "Content-Length") or "0")
            if (
                getattr(response, "status", None) != 200
                or not 0 < size <= _MAX_ASSET_BYTES
            ):
                return None
    except Exception as exc:
        logger.info(
            "Public release asset metadata unavailable: %s",
            _describe_update_error(exc),
        )
        return None
    return {
        "name": name,
        "size": size,
        "digest": f"sha256:{digest}",
        "browser_download_url": url,
    }


def _fetch_move_offer(channel: str, track: str) -> Optional[MoveOffer]:
    """Look for version 3. A missing or unusable file never fails the check."""
    if channel != InstallChannel.INSTALLER or update_feed_override():
        return None
    try:
        with _open(MOVE_FILE_URL) as response:
            raw = response.read(MAX_MOVE_FILE_BYTES + 1)
        return parse_move_file(
            raw,
            edition=current_edition(),
            beta_track=track == ReleaseTrack.BETA,
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            logger.info("The move file is unavailable: HTTP %s", exc.code)
    except Exception as exc:
        logger.info("The move file could not be used: %s", exc)
    return None


def check_for_update(*, persist: bool = True) -> UpdateCheckResult:
    """Compare the running version to the newest release on this copy's track.

    Leaving the beta track never downgrades: a copy running a prerelease
    newer than the latest stable release reports
    :attr:`UpdateStatus.DEVELOPMENT` until a stable release with a higher
    (or, once the beta is promoted, equal) version is published.

    Args:
        persist: Store the last successful or failed check for auto-check
            throttling. Failed checks never advance the success timestamp.

    Returns:
        Structured comparison. ``release`` is ``None`` when only version 3 was
        found and this track passes over it. ``can_apply`` is True only for a frozen
        Windows or Apple Silicon Mac install with a verified release asset.

    Raises:
        AppUpdateError: The GitHub request failed.
    """
    channel = detect_channel()
    track = release_track()
    release: Optional[ReleaseInfo]
    try:
        release = fetch_latest_release(track)
        status = compare_versions(__version__, release.version)
    except OnlyNextAppReleased:
        release = None
        status = UpdateStatus.UP_TO_DATE
    except AppUpdateError:
        if persist:
            _save_check_timestamp(SettingsKey.UPDATE_LAST_FAILED_CHECK_AT)
        raise
    if persist:
        mark_check_completed()
    apply_mode = resolve_release_apply_mode(channel, release)
    return UpdateCheckResult(
        status=status,
        current_version=__version__,
        channel=channel,
        release=release,
        can_apply=apply_mode in (ApplyMode.NATIVE, ApplyMode.SETUP, ApplyMode.MACOS_DMG),
        apply_mode=apply_mode,
        git_hint=source_update_hint(channel),
        git_summary=local_git_summary() if channel == InstallChannel.GIT else None,
        release_track=track,
        move_offer=_fetch_move_offer(channel, track),
    )


def mark_check_completed(now: Optional[datetime] = None) -> None:
    """Persist ``update_last_check_at`` as an ISO-8601 UTC timestamp."""
    _save_check_timestamp(SettingsKey.UPDATE_LAST_CHECK_AT, now)


def _save_check_timestamp(key: str, now: Optional[datetime] = None) -> None:
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        settings_manager.save_setting(
            key, now.isoformat()
        )
    except Exception as exc:
        logger.warning("Could not persist update check timestamp: %s", exc, exc_info=True)


def persist_prompt_choices(*, notify_enabled: bool, check_enabled: bool) -> None:
    """Save the update dialog's Settings-equivalent preferences.

    Args:
        notify_enabled: When False, no update-available notice.
        check_enabled: When False, no background GitHub fetch.
    """
    settings_manager.update_settings({
        SettingsKey.UPDATE_NOTIFY_ENABLED: bool(notify_enabled),
        SettingsKey.UPDATE_CHECK_ENABLED: bool(check_enabled),
    })


def updates_dir() -> str:
    """Directory for verified update downloads (under the user-data root)."""
    path = updates_root(local_app_dir())
    os.makedirs(path, exist_ok=True)
    return path


def prune_stale_downloads() -> List[str]:
    """Delete finished update downloads, returning the names removed.

    Native-update transaction directories are owned by the updater recovery
    path. Regular setup/archive files are collected after a short startup
    grace period so this cannot race an active download.
    """
    cutoff = time.time() - _DOWNLOAD_KEEP_WINDOW_S
    removed: List[str] = []
    try:
        entries = list(os.scandir(updates_dir()))
    except OSError as exc:
        logger.debug("Could not read the updates directory: %s", exc)
        return removed
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                continue
            os.unlink(entry.path)
        except OSError as exc:
            # A Windows installer that is running stays locked; the next
            # startup collects it.
            logger.debug("Could not delete %s: %s", entry.path, exc)
            continue
        removed.append(entry.name)
    return removed


def _regular_file_stat(path: str) -> Optional[os.stat_result]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AppUpdateError("The downloaded update could not be inspected.") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AppUpdateError("The update download path is not a regular file.")
    return info


def _validated_asset_digest(asset: ReleaseAsset) -> str:
    """Return the asset's lowercase SHA-256 after checking its name and size."""
    digest = (asset.sha256 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise AppUpdateError("The update package is missing an integrity digest.")
    if asset.name != os.path.basename(asset.name) or not asset.name:
        raise AppUpdateError("The update package has an invalid filename.")
    if asset.size_bytes <= 0 or asset.size_bytes > _MAX_ASSET_BYTES:
        raise AppUpdateError("The update package has an invalid size.")
    return digest


def _reuse_verified_download(
    destination: str,
    asset: ReleaseAsset,
    digest: str,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> bool:
    """True when ``destination`` already holds the asset; otherwise clear it."""
    info = _regular_file_stat(destination)
    if info is None:
        return False
    existing = (
        _file_sha256(destination)
        if info.st_size == asset.size_bytes
        else ""
    )
    if cancel.is_set():
        raise AppUpdateError("The download was canceled.")
    if existing == digest:
        progress(DownloadPhase.VERIFYING, asset.size_bytes, asset.size_bytes)
        return True
    try:
        os.unlink(destination)
    except OSError as exc:
        raise AppUpdateError("The old update download could not be replaced.") from exc
    return False


def download_release_asset(
    asset: ReleaseAsset,
    progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
    *,
    destination_dir: Optional[str] = None,
) -> str:
    """Download and SHA-256-verify one authorized release asset."""
    digest = _validated_asset_digest(asset)
    if not progress:
        progress = lambda _phase, _done, _total: None
    if cancel is None:
        cancel = threading.Event()
    if cancel.is_set():
        raise AppUpdateError("The download was canceled.")

    directory = destination_dir if destination_dir is not None else updates_dir()
    destination = os.path.join(directory, asset.name)
    if _reuse_verified_download(destination, asset, digest, progress, cancel):
        return destination

    _download_verified(
        url=asset.url,
        sha256_hex=digest,
        size_bytes=asset.size_bytes,
        destination=destination,
        progress=progress,
        cancel=cancel,
        github_asset_id=asset.github_asset_id,
    )
    return destination


def download_installer(
    release: ReleaseInfo,
    progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
) -> str:
    """Download and SHA-256-verify the Windows setup exe.

    Refuses to run unless this process may apply a verified setup asset.
    Never writes a setup exe into a source checkout.
    """
    if not _asset_ready(release.setup_asset) or detect_channel() != InstallChannel.INSTALLER:
        raise AppUpdateError(
            "This copy of OpenWhisper cannot install the Windows setup package."
        )
    if sys.platform != "win32":
        raise AppUpdateError(
            "This copy of OpenWhisper cannot install the Windows setup package."
        )
    assert release.setup_asset is not None
    return download_release_asset(release.setup_asset, progress=progress, cancel=cancel)


def _apply_macos_update(
    result: UpdateCheckResult,
    release: ReleaseInfo,
    progress: Optional[ProgressCallback],
    cancel: Optional[threading.Event],
) -> str:
    if resolve_release_apply_mode(detect_channel(), release) != ApplyMode.MACOS_DMG:
        raise AppUpdateError("This copy of OpenWhisper cannot install the Mac update.")
    image = download_release_asset(release.macos_asset, progress=progress, cancel=cancel)
    from services.update.app_update_macos import prepare_in_place_update

    # The staged app installs itself on restart; a copy that cannot
    # replace itself gets the disk image back to install by hand.
    return prepare_in_place_update(
        image, release.version, result.current_version, cancel=cancel
    )


def _apply_native_update(
    result: UpdateCheckResult,
    release: ReleaseInfo,
    progress: Optional[ProgressCallback],
    cancel: Optional[threading.Event],
) -> str:
    try:
        archive_path = download_release_asset(
            release.native_asset, progress=progress, cancel=cancel
        )
        registration = discover_install_registration()
        if registration is None:
            raise UpdateApplyError(
                "This installation is not registered for native updates."
            )
        journal = prepare_candidate(
            archive_path,
            release_version=release.version,
            current_version=result.current_version,
            app_dir=running_app_dir(),
            registration=registration,
            progress=progress,
            cancel=cancel,
            parent_pid=os.getpid(),
            expected_edition=current_edition(),
        )
        return encode_native_result(journal.transaction_id)
    except UpdateRequiresSetup:
        if _asset_ready(release.setup_asset):
            logger.info("Using setup for an incompatible native payload")
            return download_installer(release, progress=progress, cancel=cancel)
        raise
    except UpdateCanceled:
        raise AppUpdateError("The update was canceled.") from None
    except UpdateApplyError as exc:
        raise AppUpdateError(str(exc)) from exc


def apply_update(
    result: UpdateCheckResult,
    progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
    *,
    force_setup: bool = False,
) -> str:
    """Download a verified platform installer or prepare a native payload.

    Returns:
        An installer path (exe/DMG) or ``native:<transaction_id>``.
    """
    release = result.release
    if release is None:
        raise AppUpdateError("No installer is available.")
    mode = ApplyMode.SETUP if force_setup else result.apply_mode
    if mode == ApplyMode.MACOS_DMG:
        return _apply_macos_update(result, release, progress, cancel)
    if mode == ApplyMode.NATIVE and release.native_asset is not None:
        return _apply_native_update(result, release, progress, cancel)
    if mode in (ApplyMode.SETUP, ApplyMode.NATIVE) and _asset_ready(release.setup_asset):
        return download_installer(release, progress=progress, cancel=cancel)
    raise AppUpdateError(
        "This copy of OpenWhisper cannot install the Windows setup package."
    )


def discard_prepared_result(handoff: str) -> None:
    from services.update.app_update_apply import abandon_prepared_update
    from services.update.app_update_macos import decode_result, discard
    from services.update.update_contract import decode_native_result

    transaction_id = decode_native_result(handoff)
    if transaction_id:
        abandon_prepared_update(transaction_id)
    transaction_id = decode_result(handoff)
    if transaction_id:
        discard(transaction_id)


def _parsed_url_is_well_formed(parts: urllib.parse.SplitResult) -> bool:
    try:
        port = parts.port
    except ValueError:
        return False
    common = bool(
        parts.scheme
        and parts.hostname
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )
    loopback = _is_loopback_feed_url(
        urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, "/releases/latest", "", "")
        )
    )
    return common and (port in (None, 80, 443) or loopback)


def _redirect_url_allowed(initial_url: str, candidate_url: str) -> bool:
    """Validate a redirect/final URL against the initial trusted endpoint."""
    initial = urllib.parse.urlsplit(initial_url)
    candidate = urllib.parse.urlsplit(candidate_url)
    if not _parsed_url_is_well_formed(candidate):
        return False
    initial_host = (initial.hostname or "").lower()
    host = (candidate.hostname or "").lower()
    if _is_loopback_feed_url(
        urllib.parse.urlunsplit(
            (initial.scheme, initial.netloc, "/releases/latest", "", "")
        )
    ):
        return _url_origin(initial_url) == _url_origin(candidate_url)
    if initial.scheme.lower() != "https" or candidate.scheme.lower() != "https":
        return False
    if candidate.port not in (None, 443):
        return False
    if initial_host == "api.github.com":
        return host == "api.github.com" or (
            _is_github_asset_api_url(initial_url)
            and host in _GITHUB_RELEASE_ASSET_HOSTS
            and candidate.path.startswith("/github-production-release-asset/")
        )
    if initial_host == "github.com":
        if host == "github.com":
            return True
        return (
            host in _GITHUB_RELEASE_ASSET_HOSTS
            and candidate.path.startswith("/github-production-release-asset/")
        )
    return False


def _is_github_asset_api_url(url: str) -> bool:
    return re.fullmatch(
        re.escape(f"https://api.github.com/repos/{GITHUB_REPO}/releases/assets/")
        + r"[1-9][0-9]*",
        url,
    ) is not None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, initial_url: str):
        super().__init__()
        self._initial_url = initial_url
        self._redirects = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirects += 1
        if (
            self._redirects > _MAX_REDIRECTS
            or not _redirect_url_allowed(self._initial_url, newurl)
        ):
            raise urllib.error.URLError("The update server redirected to an unsafe URL.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and req.get_method() == "HEAD":
            redirected.method = "HEAD"
        return redirected


def _open(
    url: str, extra_headers: Optional[Dict[str, str]] = None, *, method: str = "GET"
):
    from services.system.http_tls import verified_context

    if not _redirect_url_allowed(url, url):
        raise urllib.error.URLError("The update URL is not trusted.")
    response = open_url(
        url,
        extra_headers,
        context=verified_context(),
        handlers=(_SafeRedirectHandler(url),),
        method=method,
    )
    final_url = response.geturl()
    if not _redirect_url_allowed(url, final_url):
        response.close()
        raise urllib.error.URLError("The update server returned an unsafe URL.")
    return response


def update_check_failure_status(error: str) -> str:
    """Short status-bar copy for a failed automatic update check."""
    text = (error or "").lower()
    if "rate-limited" in text or "rate limit" in text:
        return _RATE_LIMIT_STATUS
    return "Could not check for updates."


def _describe_update_error(exc: BaseException) -> str:
    if _is_rate_limited(exc):
        return _RATE_LIMIT_MESSAGE
    return describe_network_error(exc, server="update server", hosts=_UPDATE_HOSTS)


def _file_sha256(path: str) -> str:
    try:
        return sha256_file(path, regular_only=True)
    except NotARegularFile:
        raise AppUpdateError("The update download path is not a regular file.") from None


# The shared downloader's wording, kept as the updater has always shown it.
_DOWNLOAD_MESSAGES: Final[Dict[str, str]] = {
    "invalid_size": "The update package has an invalid size.",
    "unsafe_partial": "The update download could not be created safely.",
    "partial_not_regular": "The update partial is not a regular file.",
    "partial_unreadable": "The partial update could not be read.",
    "bad_resume": "The update server returned an invalid resume response.",
    "bad_length": "The update server returned an invalid download size.",
    "unexpected_length": "The update server returned an unexpected download size.",
    "too_much_data": "The update server returned more data than expected.",
    "finalize": "The verified update could not be finalized. Please retry.",
}


def _download_verified(
    url: str,
    sha256_hex: str,
    size_bytes: int,
    destination: str,
    progress: ProgressCallback,
    cancel: threading.Event,
    *,
    github_asset_id: Optional[int] = None,
) -> None:
    """Fetch ``url`` with bounded resume, exact-size, and SHA-256 checks."""
    use_api = False
    api_url = (
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/assets/{github_asset_id}"
        if type(github_asset_id) is int and github_asset_id > 0
        else None
    )

    def open_asset(download_url, headers=None):
        # Switch once per transfer. A Range/416 restart must stay on the API
        # instead of returning to the failed browser-download route.
        nonlocal use_api
        if not use_api:
            try:
                return _open(download_url, headers)
            except urllib.error.HTTPError as exc:
                if api_url is None or exc.code not in (500, 502, 503, 504):
                    raise
                exc.close()
                use_api = True
                logger.info(
                    "GitHub release download returned HTTP %s; trying asset API",
                    exc.code,
                )
        if cancel.is_set():
            raise DownloadCanceled("The download was canceled.")
        return _open(api_url, {**(headers or {}), "Accept": "application/octet-stream"})

    try:
        download_verified(
            url,
            sha256_hex,
            size_bytes,
            destination,
            progress,
            cancel,
            opener=open_asset,
            describe_error=_describe_update_error,
            max_bytes=_MAX_ASSET_BYTES,
            messages=_DOWNLOAD_MESSAGES,
        )
    except DownloadError as exc:
        raise AppUpdateError(str(exc)) from exc.__cause__
