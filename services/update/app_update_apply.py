"""Native update preparation and the crash-safe directory-swap commit.

Stdlib-only (plus ``winreg`` on Windows) so ``OpenWhisperUpdater.exe`` can
import this module. Qt, settings, and GitHub live in ``app_update.py``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import sys
import tarfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set, Tuple

from services.update.update_contract import (
    APP_EXE_NAME,
    APP_ID,
    JOURNAL_NAME,
    APP_MUTEX_NAMES,
    APP_NAME,
    ARCHITECTURE,
    CLEANUP_ARG,
    EDITION_FULL,
    EDITION_MANIFEST_NAME,
    HEALTH_ARG,
    INTERNAL_DIRNAME,
    MANAGED_TOP_LEVEL_DIRS,
    MANAGED_TOP_LEVEL_FILES,
    BUNDLED_MODELS_RELATIVE,
    MANIFEST_NAME,
    MANIFEST_SCHEMA_VERSION,
    MINIMUM_UPDATER_VERSION,
    NVIDIA_RELATIVE,
    PARENT_PID_ARG,
    RECOVER_ARG,
    RUNONCE_VALUE_NAME,
    SENTINEL_NAME,
    SETUP_MUTEX_NAME,
    TOPOLOGY_REVISION,
    TRANSACTION_ARG,
    UNINSTALL_KEY_PATH,
    UPDATE_MUTEX_NAMES,
    UPDATER_EXE_NAME,
    ApplyMode,
    TransactionState,
    apply_error_path,
    health_path,
    is_newer_version,
    journal_path,
    local_app_dir,
    normalize_edition,
    parse_strict_version,
    transaction_dir,
    updates_root,
    validate_transaction_id,
)
from services.update.verified_files import (
    free_space_shortfall,
    retry_while_locked,
    sha256_file,
)

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, int, int], None]

_CHUNK_BYTES = 1 << 20
_MAX_MEMBERS = 50_000
_MAX_DEPTH = 20
_MAX_NAME_LEN = 240
_DEFAULT_UNPACKED_CAP = 2 * 1024 * 1024 * 1024
_SPACE_MARGIN = 1.15
_PARENT_WAIT_S = 120
_HEALTH_WAIT_S = 180
_SETUP_LAUNCH_WAIT_S = 120
_ERROR_LIMIT = 2000
_LOCK_WAIT_S = 60.0
_CLEANUP_LOCK_WAIT_S = 300.0
_LEGACY_PREPARATION_KEEP_S = 24 * 60 * 60
_LOCK_POLL_S = 0.25
_RELAUNCHED_ENV = "OPENWHISPER_UPDATER_RELAUNCHED"
_PARENT_STILL_RUNNING = (
    "OpenWhisper did not close, so the update was not installed. Your current "
    "version is unchanged — close OpenWhisper completely and try the update "
    "again."
)
_APPLICATION_MUTEX_HANDLES: List[int] = []
_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_UNSAFE_TAR_TYPES = {
    getattr(tarfile, name)
    for name in (
        "LNKTYPE",
        "SYMTYPE",
        "FIFOTYPE",
        "CHRTYPE",
        "BLKTYPE",
        "CONTTYPE",
    )
    if hasattr(tarfile, name)
}


class UpdateApplyError(Exception):
    """User-facing native-update failure."""


class UpdateRequiresSetup(UpdateApplyError):
    """The payload requires a newer updater or installation layout."""


class UpdateCanceled(UpdateApplyError):
    """The user cancelled download or preparation."""


@dataclass(frozen=True)
class InstallRegistration:
    """Inno Setup Add/Remove Programs entry for this product."""

    hive: str
    key_path: str
    install_location: str
    uninstall_string: str
    display_version: str
    estimated_size_kb: Optional[int] = None
    install_date: str = ""
    view: int = 0


@dataclass
class UpdateJournal:
    """On-disk transaction. The helper receives only ``transaction_id``."""

    transaction_id: str
    state: str
    app_dir: str
    candidate_dir: str
    rollback_dir: str
    old_version: str
    new_version: str
    old_display_version: str
    old_estimated_size_kb: Optional[int]
    old_install_date: str
    old_exe_sha256: str
    new_exe_sha256: str
    parent_pid: int
    parent_exe: str
    parent_creation_time: int
    health_token: str
    uninstaller_files: List[str] = field(default_factory=list)
    compatibility_files: Dict[str, Dict[str, object]] = field(default_factory=dict)
    nvidia_preserved: bool = False
    appdata: str = ""
    archive_path: str = ""
    cleanup_rollback: bool = False

    def to_dict(self) -> Dict:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "transaction_id": self.transaction_id,
            "state": self.state,
            "app_dir": self.app_dir,
            "candidate_dir": self.candidate_dir,
            "rollback_dir": self.rollback_dir,
            "old_version": self.old_version,
            "new_version": self.new_version,
            "old_display_version": self.old_display_version,
            "old_estimated_size_kb": self.old_estimated_size_kb,
            "old_install_date": self.old_install_date,
            "old_exe_sha256": self.old_exe_sha256,
            "new_exe_sha256": self.new_exe_sha256,
            "parent_pid": self.parent_pid,
            "parent_exe": self.parent_exe,
            "parent_creation_time": self.parent_creation_time,
            "health_token": self.health_token,
            "uninstaller_files": list(self.uninstaller_files),
            "compatibility_files": dict(self.compatibility_files),
            "nvidia_preserved": self.nvidia_preserved,
            "appdata": self.appdata,
            "archive_path": self.archive_path,
            "cleanup_rollback": self.cleanup_rollback,
        }

    @classmethod
    def from_dict(cls, payload: Dict) -> "UpdateJournal":
        required = (
            "transaction_id",
            "state",
            "app_dir",
            "candidate_dir",
            "rollback_dir",
            "old_version",
            "new_version",
            "old_display_version",
            "old_estimated_size_kb",
            "old_install_date",
            "old_exe_sha256",
            "new_exe_sha256",
            "parent_pid",
            "parent_exe",
            "parent_creation_time",
            "health_token",
            "compatibility_files",
        )
        missing = [key for key in required if key not in payload]
        if missing:
            raise UpdateApplyError(
                "The update journal is incomplete: " + ", ".join(missing)
            )
        transaction_id = validate_transaction_id(str(payload["transaction_id"]))
        state = str(payload["state"])
        if state not in {
            TransactionState.PREPARING,
            TransactionState.PREPARED,
            TransactionState.OLD_MOVED,
            TransactionState.NEW_ACTIVE,
            TransactionState.HEALTHY,
            TransactionState.ROLLED_BACK,
            TransactionState.SUPERSEDED,
        }:
            raise UpdateApplyError("The update journal has an invalid state.")
        return cls(
            transaction_id=transaction_id,
            state=state,
            app_dir=str(payload["app_dir"]),
            candidate_dir=str(payload["candidate_dir"]),
            rollback_dir=str(payload["rollback_dir"]),
            old_version=str(payload["old_version"]),
            new_version=str(payload["new_version"]),
            old_display_version=str(payload["old_display_version"]),
            old_estimated_size_kb=(
                int(payload["old_estimated_size_kb"])
                if payload["old_estimated_size_kb"] is not None
                else None
            ),
            old_install_date=str(payload["old_install_date"]),
            old_exe_sha256=str(payload["old_exe_sha256"]),
            new_exe_sha256=str(payload["new_exe_sha256"]),
            parent_pid=int(payload["parent_pid"]),
            parent_exe=str(payload["parent_exe"]),
            parent_creation_time=int(payload["parent_creation_time"]),
            health_token=str(payload["health_token"]),
            uninstaller_files=[
                str(name) for name in (payload.get("uninstaller_files") or [])
            ],
            compatibility_files={
                str(name): dict(metadata)
                for name, metadata in dict(payload["compatibility_files"]).items()
            },
            nvidia_preserved=bool(payload.get("nvidia_preserved")),
            appdata=str(payload.get("appdata") or ""),
            archive_path=str(payload.get("archive_path") or ""),
            cleanup_rollback=bool(payload.get("cleanup_rollback", state == TransactionState.HEALTHY)),
        )


def file_sha256(path: str) -> str:
    return _retry_while_locked(path, lambda: sha256_file(path))


def write_json_atomic(path: str, payload: Dict) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    _replace_path_write_through(tmp, path, replace_existing=True)


def _fsync_directory(path: str) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _retry_while_locked(what: str, action, *, timeout_s: float = _LOCK_WAIT_S):
    """Retry a file operation Windows refuses only because of a lock.

    A process that has just exited keeps its image mapped for a moment, Error
    Reporting holds the image of one that crashed while it writes its dump, and
    the antimalware scanner opens files it has never seen — such as a freshly
    extracted candidate tree. All three surface as a sharing violation or an
    access denial on the install directory, and each one used to fail an entire
    update within a second of the app closing.
    """
    return retry_while_locked(what, action, timeout_s=timeout_s, poll_s=_LOCK_POLL_S)


def updater_log_path(appdata: Optional[str] = None) -> str:
    """Log file for the windowless helper, beside the application's own log."""
    root = updates_root(appdata).rstrip("\\/")
    return os.path.join(os.path.dirname(root), "updater.log")


def leave_launch_directory(
    argv: List[str], appdata: Optional[str] = None
) -> bool:
    """Get the helper out of the directory it was started in.

    A Windows process holds its current directory open without
    ``FILE_SHARE_DELETE``, and a directory rename needs ``DELETE`` access, so a
    helper started inside the install directory fails the move aside with
    ERROR_SHARING_VIOLATION for as long as it lives. The app starts it from the
    transaction directory, but the helper must not depend on its launcher.

    Changing directory is not enough for the shipped binary: a onefile
    PyInstaller build is two processes, and the bootloader parent keeps the
    launch directory whatever the child does. A frozen helper started anywhere
    but under the updates root therefore restarts itself from there and
    returns True, meaning this process has handed its work over and must exit.
    The parent releases the directory as soon as this child returns — provided
    the restarted copy is a new bootloader pair. A onefile exe that inherits
    the bootstrap's ``_PYI_*``/``_MEIPASS2`` variables instead runs inside the
    original's extraction, and the original parent then outlives it.
    """
    safe = updates_root(appdata)
    try:
        os.makedirs(safe, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create %s: %s", safe, exc)
        return False
    started_in = os.getcwd()
    if _is_within(started_in, safe):
        return False
    if getattr(sys, "frozen", False) and os.environ.get(_RELAUNCHED_ENV) != "1":
        try:
            _launch_exe(
                sys.executable,
                list(argv),
                cwd=safe,
                env={**_environment_without_bootstrap(), _RELAUNCHED_ENV: "1"},
            )
        except UpdateApplyError as exc:
            logger.warning("Could not restart from %s: %s", safe, exc)
        else:
            logger.info("Restarted from %s; this copy was started in %s", safe, started_in)
            return True
    try:
        os.chdir(safe)
    except OSError as exc:
        logger.warning("Could not change directory to %s: %s", safe, exc)
    return False


def _environment_without_bootstrap() -> Dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("_PYI_")
        and key.upper() not in {"_MEIPASS2", _RELAUNCHED_ENV}
    }
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    runtime = getattr(sys, "_MEIPASS", None)
    if runtime:
        for key in list(environment):
            if key.upper() == "PATH":
                environment[key] = os.pathsep.join(
                    item for item in environment[key].split(os.pathsep)
                    if item and not _is_within(item, runtime)
                )
    return environment


def _is_within(path: str, root: str) -> bool:
    inner, outer = canonical_path(path), canonical_path(root)
    return inner == outer or inner.startswith(outer + os.sep)


def setup_updater_logging(appdata: Optional[str] = None) -> None:
    """Give the helper a log. A single message box is not a diagnosis."""
    from logging.handlers import RotatingFileHandler

    path = updater_log_path(appdata)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=512 * 1024, backupCount=1, encoding="utf-8"
        )
    except OSError:
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)


def _replace_path_write_through(
    source: str, destination: str, *, replace_existing: bool
) -> None:
    _retry_while_locked(
        source,
        lambda: _move_path_write_through(
            source, destination, replace_existing=replace_existing
        ),
    )


def _move_path_write_through(
    source: str, destination: str, *, replace_existing: bool
) -> None:
    if sys.platform == "win32":
        import ctypes

        flags = 0x8  # MOVEFILE_WRITE_THROUGH
        if replace_existing:
            flags |= 0x1  # MOVEFILE_REPLACE_EXISTING
        if not _kernel32().MoveFileExW(source, destination, flags):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    if replace_existing:
        os.replace(source, destination)
    else:
        os.rename(source, destination)
    _fsync_directory(os.path.dirname(os.path.abspath(destination)))


def canonical_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path))).rstrip("\\/")


def paths_equal(left: str, right: str) -> bool:
    return canonical_path(left) == canonical_path(right)


def has_reparse_point(path: str) -> bool:
    if not os.path.lexists(path):
        return False
    if os.path.islink(path):
        return True
    if os.name != "nt":
        return False
    try:
        attrs = os.lstat(path).st_file_attributes  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def reject_reparse(path: str, label: str) -> None:
    if has_reparse_point(path):
        raise UpdateApplyError(f"{label} is a reparse point and cannot be used.")


def reject_reparse_chain(path: str, label: str) -> None:
    """Reject a reparse point anywhere from an existing path to its root."""
    current = os.path.abspath(path)
    while current and not os.path.lexists(current):
        parent = os.path.dirname(current)
        if parent == current:
            return
        current = parent
    while current:
        reject_reparse(current, label)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent


def _is_reserved_windows_name(segment: str) -> bool:
    stem = segment.split(".", 1)[0].upper()
    return stem in _RESERVED_WINDOWS_NAMES


def validate_archive_member_name(name: str) -> str:
    """Return a normalized relative member path, or raise."""
    if "\\" in name:
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")
    raw = name
    if not raw or raw.endswith("/"):
        directory = raw.rstrip("/")
        if not directory:
            raise UpdateApplyError("Archive contains an empty path.")
        raw = directory
    _reject_absolute_member(name, raw)
    if len(raw) > _MAX_NAME_LEN:
        raise UpdateApplyError(f"Archive path is too long: {name}")
    parts = raw.split("/")
    if len(parts) > _MAX_DEPTH:
        raise UpdateApplyError(f"Archive path is too deep: {name}")
    for part in parts:
        _check_member_segment(name, part)
    return "/".join(parts)


def _reject_absolute_member(name: str, raw: str) -> None:
    """Reject rooted, drive-qualified, UNC, and stream (``:``) member paths."""
    if raw.startswith("/") or raw.startswith("\\"):
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith("//"):
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")
    if ":" in raw:
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")


def _check_member_segment(name: str, part: str) -> None:
    if part in ("", ".", ".."):
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")
    if part.endswith(" ") or part.endswith("."):
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")
    if _is_reserved_windows_name(part):
        raise UpdateApplyError(f"Archive contains a reserved name: {name}")
    if any(ord(char) < 32 for char in part):
        raise UpdateApplyError(f"Archive contains an unsafe path: {name}")


def _safe_join(root: str, relative: str) -> str:
    target = os.path.abspath(os.path.join(root, *relative.split("/")))
    root_abs = os.path.abspath(root)
    if canonical_path(target) != canonical_path(root_abs) and not canonical_path(
        target
    ).startswith(canonical_path(root_abs) + os.sep):
        raise UpdateApplyError(f"Archive escaped the extract directory: {relative}")
    return target


def iter_managed_files(root: str) -> List[str]:
    """Relative POSIX paths of regular files under a prepared tree."""
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        reject_reparse(dirpath, dirpath)
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""
        dirnames[:] = sorted(dirnames)
        for name in dirnames:
            reject_reparse(os.path.join(dirpath, name), os.path.join(dirpath, name))
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            reject_reparse(full, full)
            if not os.path.isfile(full) or os.path.islink(full):
                raise UpdateApplyError(f"Refusing a non-regular file: {full}")
            relative = name if not rel_dir else os.path.join(rel_dir, name)
            files.append(relative.replace("\\", "/"))
    return files


def validate_managed_topology(paths: Set[str]) -> None:
    """Require the fixed onedir roots that native updates may replace."""
    allowed_files = set(MANAGED_TOP_LEVEL_FILES)
    allowed_dirs = set(MANAGED_TOP_LEVEL_DIRS)
    for relative in paths:
        normalized = validate_archive_member_name(relative)
        parts = normalized.split("/")
        if len(parts) == 1:
            if normalized not in allowed_files:
                raise UpdateApplyError(
                    f"Native update contains an unmanaged top-level file: {relative}"
                )
            continue
        if parts[0] not in allowed_dirs:
            raise UpdateApplyError(
                f"Native update contains an unmanaged top-level path: {relative}"
            )


def read_dist_edition(dist_dir: str) -> str:
    """Return ``"full"`` or ``"client"`` from ``<dist_dir>/_internal/edition.json``."""
    manifest_path = os.path.join(dist_dir, INTERNAL_DIRNAME, EDITION_MANIFEST_NAME)
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            payload = json.load(handle)
        if isinstance(payload, dict) and payload.get("edition") is not None:
            return normalize_edition(str(payload["edition"]))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return EDITION_FULL


def build_update_manifest(
    dist_dir: str,
    version: str,
    *,
    unpacked_bytes: Optional[int] = None,
    edition: Optional[str] = None,
) -> Dict:
    """Build the per-file manifest for a frozen onedir."""
    files: Dict[str, Dict[str, object]] = {}
    total = 0
    skip = {MANIFEST_NAME, SENTINEL_NAME}
    for relative in iter_managed_files(dist_dir):
        if relative in skip:
            continue
        full = os.path.join(dist_dir, *relative.split("/"))
        size = os.path.getsize(full)
        total += size
        files[relative] = {"size": size, "sha256": file_sha256(full)}
    validate_managed_topology(set(files) | {MANIFEST_NAME})
    for required in (APP_EXE_NAME, UPDATER_EXE_NAME):
        if required not in files:
            raise UpdateApplyError(f"Bundle is missing required file: {required}")
    if not os.path.isdir(os.path.join(dist_dir, INTERNAL_DIRNAME)):
        raise UpdateApplyError("Bundle is missing the _internal directory.")
    parse_strict_version(version)
    resolved_edition = (
        normalize_edition(edition)
        if edition is not None
        else read_dist_edition(dist_dir)
    )
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "product": APP_NAME,
        "app_id": APP_ID,
        "edition": resolved_edition,
        "version": version,
        "architecture": ARCHITECTURE,
        "topology_revision": TOPOLOGY_REVISION,
        "minimum_updater_version": MINIMUM_UPDATER_VERSION,
        "unpacked_bytes": unpacked_bytes if unpacked_bytes is not None else total,
        "member_count": len(files) + 1,
        "files": files,
    }


def load_manifest(path: str) -> Dict:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise UpdateApplyError("The update manifest is not an object.")
    return payload


def _check_manifest_target(manifest: Dict) -> None:
    """The package must be this product's, for this architecture and layout."""
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise UpdateRequiresSetup("This update uses an unsupported manifest schema.")
    if manifest.get("product") != APP_NAME or manifest.get("app_id") != APP_ID:
        raise UpdateApplyError("The update package is not for OpenWhisper.")
    if manifest.get("architecture") != ARCHITECTURE:
        raise UpdateApplyError("The update package is not for this architecture.")
    if manifest.get("topology_revision") != TOPOLOGY_REVISION:
        raise UpdateRequiresSetup(
            "This update changes the install layout and must use the installer."
        )


def _check_manifest_version(
    manifest: Dict,
    expected_version: Optional[str],
    current_updater_version: Optional[str],
) -> None:
    version = str(manifest.get("version") or "")
    parse_strict_version(version)
    if expected_version and version != expected_version:
        raise UpdateApplyError("The update package version does not match the release.")
    minimum = str(manifest.get("minimum_updater_version") or MINIMUM_UPDATER_VERSION)
    if current_updater_version and parse_strict_version(
        minimum
    ) > parse_strict_version(current_updater_version):
        raise UpdateRequiresSetup(
            "This update needs a newer updater and must use the installer."
        )


def _manifest_files_total(files: Dict) -> int:
    """Sum the declared file sizes, rejecting any malformed file entry."""
    calculated_total = 0
    for relative, metadata in files.items():
        if (
            not isinstance(relative, str)
            or not isinstance(metadata, dict)
            or not isinstance(metadata.get("size"), int)
            or metadata["size"] < 0
            or not re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("sha256") or ""))
        ):
            raise UpdateApplyError("The update manifest has an invalid file entry.")
        calculated_total += metadata["size"]
    return calculated_total


def validate_manifest(
    manifest: Dict,
    *,
    expected_version: Optional[str] = None,
    current_updater_version: Optional[str] = None,
    expected_edition: Optional[str] = None,
) -> None:
    _check_manifest_target(manifest)
    raw_edition = manifest.get("edition")
    if raw_edition is not None:
        try:
            manifest_edition = normalize_edition(raw_edition)
        except ValueError as exc:
            raise UpdateApplyError(
                "The update manifest specifies an unknown edition."
            ) from exc
    else:
        manifest_edition = EDITION_FULL
    if expected_edition is not None:
        if manifest_edition != normalize_edition(expected_edition):
            raise UpdateApplyError(
                "The update package is for a different edition of OpenWhisper."
            )
    _check_manifest_version(manifest, expected_version, current_updater_version)
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise UpdateApplyError("The update manifest lists no files.")
    declared_total = manifest.get("unpacked_bytes")
    member_count = manifest.get("member_count")
    if (
        not isinstance(declared_total, int)
        or declared_total < 0
        or declared_total > _DEFAULT_UNPACKED_CAP
        or not isinstance(member_count, int)
        or member_count != len(files) + 1
        or member_count > _MAX_MEMBERS
    ):
        raise UpdateApplyError("The update manifest has invalid size metadata.")
    if _manifest_files_total(files) != declared_total:
        raise UpdateApplyError("The update manifest size does not match its files.")
    for required in (APP_EXE_NAME, UPDATER_EXE_NAME):
        if required not in files:
            raise UpdateApplyError(f"The update package is missing {required}.")
    validate_managed_topology(set(str(path) for path in files) | {MANIFEST_NAME})


def verify_tree_against_manifest(
    root: str,
    manifest: Dict,
    *,
    allowed_extra_files: Optional[Set[str]] = None,
    allowed_extra_prefixes: Optional[Tuple[str, ...]] = None,
) -> None:
    validate_manifest(manifest)
    files = manifest["files"]
    ignorable = {MANIFEST_NAME, SENTINEL_NAME}
    present = set(iter_managed_files(root)) - ignorable
    expected = set(files)
    allowed = set(allowed_extra_files or ())
    prefixes = tuple(
        prefix.rstrip("/") + "/" for prefix in (allowed_extra_prefixes or ())
    )
    extra = sorted(
        path
        for path in present - expected
        if path not in allowed and not path.startswith(prefixes)
    )
    missing = sorted(expected - present)
    if extra or missing:
        raise UpdateApplyError(
            "The extracted update does not match its manifest."
        )
    for relative, meta in files.items():
        full = os.path.join(root, *str(relative).split("/"))
        size = int(meta.get("size") or 0)
        digest = str(meta.get("sha256") or "")
        if os.path.getsize(full) != size or file_sha256(full) != digest:
            raise UpdateApplyError(
                f"Extracted file failed verification: {relative}"
            )


def _check_cancel(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise UpdateCanceled("The update was cancelled.")


def read_manifest_from_tar_xz(archive_path: str) -> Dict:
    """Read the bounded root manifest without enumerating the whole archive."""
    found: Optional[Dict] = None
    with tarfile.open(archive_path, "r:xz") as archive:
        for count, member in enumerate(archive, start=1):
            if count > _MAX_MEMBERS:
                raise UpdateApplyError("The update archive has too many entries.")
            name = validate_archive_member_name(member.name)
            if name != MANIFEST_NAME:
                continue
            if found is not None or not member.isreg() or member.size > (4 << 20):
                raise UpdateApplyError("The update archive has an invalid manifest.")
            source = archive.extractfile(member)
            if source is None:
                raise UpdateApplyError("The update manifest could not be read.")
            try:
                payload = json.loads(source.read(member.size + 1).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise UpdateApplyError("The update manifest could not be read.") from exc
            if not isinstance(payload, dict):
                raise UpdateApplyError("The update manifest is not an object.")
            found = payload
    if found is None:
        raise UpdateApplyError("The update package is missing its manifest.")
    return found


def safe_extract_tar_xz(
    archive_path: str,
    destination: str,
    *,
    manifest: Optional[Dict] = None,
    progress: Optional[ProgressCallback] = None,
    cancel=None,
) -> None:
    """Extract only regular files/directories from a tar.xz into ``destination``."""
    if progress is None:
        progress = lambda _phase, _done, _total: None
    unpacked_cap = _DEFAULT_UNPACKED_CAP
    if manifest is not None:
        unpacked_cap = int(manifest.get("unpacked_bytes") or unpacked_cap)
        # The root manifest is not one of its own managed files.
        unpacked_cap += 4 << 20

    os.makedirs(destination, exist_ok=True)
    reject_reparse(destination, "Extract directory")
    total_members = int(manifest.get("member_count") or 0) if manifest else 0
    manifest_files = manifest.get("files") if manifest else None
    index = 0

    with tarfile.open(archive_path, "r:xz") as archive:
        extraction = _TarExtraction(
            archive, destination, manifest_files, unpacked_cap, cancel
        )
        for index, member in enumerate(archive, start=1):
            if index > _MAX_MEMBERS:
                raise UpdateApplyError("The update archive has too many entries.")
            _check_cancel(cancel)
            if member.isdir():
                extraction.directory(member)
            elif _is_regular_member(member):
                extraction.regular_file(member)
            else:
                continue
            progress("extracting", index, total_members)
    if total_members and index != total_members:
        raise UpdateApplyError("The update archive member count is incorrect.")


def _is_regular_member(member: tarfile.TarInfo) -> bool:
    """True for a regular file, False for a skippable pax header; else raise."""
    if member.issym() or member.islnk() or member.type in _UNSAFE_TAR_TYPES:
        raise UpdateApplyError(
            f"Archive contains an unsupported entry: {member.name}"
        )
    if member.isreg():
        return True
    # Pax/global headers are consumed by tarfile; anything else is unsafe.
    if member.type in (b"x", b"g", "x", "g"):
        return False
    raise UpdateApplyError(
        f"Archive contains an unsupported entry: {member.name}"
    )


class _TarExtraction:
    """Writes one archive's members under ``destination``, enforcing its limits."""

    def __init__(
        self,
        archive: tarfile.TarFile,
        destination: str,
        manifest_files: Optional[Dict],
        unpacked_cap: int,
        cancel,
    ) -> None:
        self.archive = archive
        self.destination = destination
        self.manifest_files = manifest_files
        self.unpacked_cap = unpacked_cap
        self.cancel = cancel
        self.seen_fold: Set[str] = set()
        self.written = 0

    def _claim(self, member: tarfile.TarInfo) -> str:
        """Validated member name, refusing case-insensitive duplicates."""
        name = validate_archive_member_name(member.name)
        fold = name.lower()
        if fold in self.seen_fold:
            raise UpdateApplyError(f"Archive contains a duplicate path: {name}")
        self.seen_fold.add(fold)
        return name

    def directory(self, member: tarfile.TarInfo) -> None:
        name = self._claim(member)
        target = _safe_join(self.destination, name)
        os.makedirs(target, exist_ok=True)

    def regular_file(self, member: tarfile.TarInfo) -> None:
        name = self._claim(member)
        if member.size < 0 or self.written + member.size > self.unpacked_cap:
            raise UpdateApplyError("The update archive is larger than allowed.")
        self._check_authorized(name, member)
        target = _safe_join(self.destination, name)
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        reject_reparse(parent, parent)
        if os.path.lexists(target):
            raise UpdateApplyError(f"Archive would overwrite {name}")
        source = self.archive.extractfile(member)
        if source is None:
            raise UpdateApplyError(f"Could not read archive member: {name}")
        with source, open(target, "wb") as out:
            self._copy(source, out, member.size, name)
            out.flush()
            os.fsync(out.fileno())
        self.written += member.size

    def _check_authorized(self, name: str, member: tarfile.TarInfo) -> None:
        if self.manifest_files is None or name == MANIFEST_NAME:
            return
        metadata = self.manifest_files.get(name)
        if (
            not isinstance(metadata, dict)
            or metadata.get("size") != member.size
        ):
            raise UpdateApplyError(
                f"Archive member is not authorized by the manifest: {name}"
            )

    def _copy(self, source, out, size: int, name: str) -> None:
        remaining = size
        while remaining:
            _check_cancel(self.cancel)
            block = source.read(min(_CHUNK_BYTES, remaining))
            if not block:
                raise UpdateApplyError(
                    f"Archive member ended early: {name}"
                )
            out.write(block)
            remaining -= len(block)


def tree_size_bytes(root: str) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                total += os.path.getsize(full)
            except OSError:
                continue
    return total


def check_free_space(path: str, required_bytes: int) -> None:
    shortfall = free_space_shortfall(path, required_bytes, _SPACE_MARGIN)
    if shortfall:
        needed, free = shortfall
        raise UpdateApplyError(
            f"Not enough disk space: {needed} bytes needed, {free} free."
        )


def _winreg():
    if sys.platform != "win32":
        raise UpdateApplyError("Native updates are only available on Windows.")
    import winreg

    return winreg


def _registry_views() -> List[int]:
    winreg = _winreg()
    views = [0]
    for name in ("KEY_WOW64_64KEY", "KEY_WOW64_32KEY"):
        value = getattr(winreg, name, 0)
        if value and value not in views:
            views.append(value)
    return views


def _read_uninstall_key(hive, view: int) -> Optional[InstallRegistration]:
    winreg = _winreg()
    access = winreg.KEY_READ | view
    try:
        handle = winreg.OpenKey(hive, UNINSTALL_KEY_PATH, 0, access)
    except OSError:
        return None
    try:
        def _value(name: str, default: str = "") -> str:
            try:
                value, _typ = winreg.QueryValueEx(handle, name)
            except OSError:
                return default
            return str(value)

        location = _value("InstallLocation")
        uninstall = _value("UninstallString")
        version = _value("DisplayVersion")
        size_raw = _value("EstimatedSize")
        install_date = _value("InstallDate")
        size_kb: Optional[int]
        try:
            size_kb = int(size_raw) if size_raw else None
        except ValueError:
            size_kb = None
        hive_name = "HKCU" if hive == winreg.HKEY_CURRENT_USER else "HKLM"
        if not location or not uninstall:
            return None
        return InstallRegistration(
            hive=hive_name,
            key_path=UNINSTALL_KEY_PATH,
            install_location=os.path.normpath(location),
            uninstall_string=uninstall,
            display_version=version,
            estimated_size_kb=size_kb,
            install_date=install_date,
            view=view,
        )
    finally:
        winreg.CloseKey(handle)


def discover_install_registration() -> Optional[InstallRegistration]:
    """Find the Inno ARP entry. HKCU is preferred; HKLM is setup-only."""
    if sys.platform != "win32":
        return None
    winreg = _winreg()
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in _registry_views():
            found = _read_uninstall_key(hive, view)
            if found is not None:
                return found
    return None


def running_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(sys.argv[0] or os.getcwd()))


def _registered_uninstaller_command_path(
    registration: InstallRegistration,
) -> str:
    command = registration.uninstall_string.strip()
    lowered = command.lower()
    marker = lowered.find(".exe")
    return (
        command[: marker + 4].strip().strip('"')
        if marker >= 0
        else command.strip('"')
    )


def uninstaller_basenames(registration: InstallRegistration) -> List[str]:
    """Companion Inno files next to the registered uninstall exe."""
    exe = _registered_uninstaller_command_path(registration)
    base = os.path.basename(exe)
    stem, ext = os.path.splitext(base)
    if not stem.lower().startswith("unins"):
        return []
    names = [base]
    for suffix in (".dat", ".msg"):
        names.append(stem + suffix)
    return names


def registered_uninstaller_path(
    registration: InstallRegistration, app_dir: str
) -> Optional[str]:
    names = uninstaller_basenames(registration)
    if not names:
        return None
    candidate = os.path.join(app_dir, names[0])
    registered = _registered_uninstaller_command_path(registration)
    if not os.path.isabs(registered) or not paths_equal(registered, candidate):
        return None
    return candidate if os.path.isfile(candidate) and not has_reparse_point(candidate) else None


def _is_under_program_files(path: str) -> bool:
    target = canonical_path(path)
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        root = os.environ.get(variable)
        if root:
            canonical = canonical_path(root)
            if target == canonical or target.startswith(canonical + os.sep):
                return True
    return False


def _is_user_registration(registration: Optional[InstallRegistration]) -> bool:
    """An HKCU registration whose DisplayVersion parses."""
    if registration is None or registration.hive != "HKCU":
        return False
    try:
        parse_strict_version(registration.display_version)
    except ValueError:
        return False
    return True


def _install_dir_eligible(registration: InstallRegistration, target: str) -> bool:
    """``target`` is the registered, per-user, reparse-free install with its uninstaller."""
    if _is_under_program_files(target):
        return False
    if not paths_equal(registration.install_location, target):
        return False
    try:
        reject_reparse_chain(target, "Install directory")
    except (OSError, UpdateApplyError):
        return False
    return registered_uninstaller_path(registration, target) is not None


def native_apply_eligible(
    *,
    registration: Optional[InstallRegistration] = None,
    app_dir: Optional[str] = None,
    helper_present: Optional[bool] = None,
) -> bool:
    """True only for a validated, non-elevated HKCU Inno install."""
    if sys.platform != "win32" and registration is None:
        return False
    if registration is None:
        registration = discover_install_registration()
    if not _is_user_registration(registration):
        return False
    if is_process_elevated():
        return False
    target = app_dir if app_dir is not None else running_app_dir()
    if not _install_dir_eligible(registration, target):
        return False
    if helper_present is None:
        helper_present = os.path.isfile(os.path.join(target, UPDATER_EXE_NAME))
    return bool(helper_present)


def resolve_apply_mode(
    *,
    frozen: bool,
    platform_name: str,
    native_ready: bool,
    setup_ready: bool,
    registration: Optional[InstallRegistration] = None,
    app_dir: Optional[str] = None,
    helper_present: Optional[bool] = None,
) -> str:
    if not frozen or platform_name != "win32":
        return ApplyMode.NOTIFY_ONLY
    if native_ready and native_apply_eligible(
        registration=registration,
        app_dir=app_dir,
        helper_present=helper_present,
    ):
        return ApplyMode.NATIVE
    if setup_ready:
        return ApplyMode.SETUP
    return ApplyMode.NOTIFY_ONLY


def save_journal(journal: UpdateJournal) -> None:
    validate_journal_binding(journal, journal.appdata or None)
    reject_reparse_chain(
        transaction_dir(journal.transaction_id, journal.appdata or None),
        "Update transaction",
    )
    write_json_atomic(
        journal_path(journal.transaction_id, journal.appdata or None),
        journal.to_dict(),
    )


def _check_journal_trees(journal: UpdateJournal, token: str) -> None:
    """Candidate and rollback trees must be the install's own siblings."""
    app_dir = canonical_path(journal.app_dir)
    expected_candidate = canonical_path(
        app_dir.rstrip("\\/") + f".new-{token[:8]}"
    )
    expected_rollback = canonical_path(
        app_dir.rstrip("\\/") + f".old-{token[:8]}"
    )
    if canonical_path(journal.candidate_dir) != expected_candidate:
        raise UpdateApplyError("The update journal has an invalid candidate path.")
    if canonical_path(journal.rollback_dir) != expected_rollback:
        raise UpdateApplyError("The update journal has an invalid rollback path.")


def _check_journal_versions(journal: UpdateJournal) -> None:
    parse_strict_version(journal.old_version)
    parse_strict_version(journal.new_version)
    parse_strict_version(journal.old_display_version)
    if not is_newer_version(journal.old_version, journal.new_version):
        raise UpdateApplyError("The update journal has an invalid version transition.")
    if (
        journal.old_estimated_size_kb is not None
        and journal.old_estimated_size_kb < 0
    ):
        raise UpdateApplyError("The update journal has an invalid installed size.")
    for digest in (journal.old_exe_sha256, journal.new_exe_sha256):
        if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise UpdateApplyError("The update journal has an invalid file digest.")


def _check_journal_compatibility_files(journal: UpdateJournal) -> None:
    """Only Inno uninstaller files and the legacy NVIDIA tree may be preserved."""
    for name in journal.uninstaller_files:
        if (
            os.path.basename(name) != name
            or not re.fullmatch(r"unins\d+\.(?:exe|dat|msg)", name, re.IGNORECASE)
        ):
            raise UpdateApplyError(
                "The update journal has an invalid compatibility file."
            )
    nvidia_prefix = NVIDIA_RELATIVE.replace("\\", "/").rstrip("/") + "/"
    for relative, metadata in journal.compatibility_files.items():
        normalized = validate_archive_member_name(relative)
        if normalized not in journal.uninstaller_files and not normalized.startswith(
            nvidia_prefix
        ):
            raise UpdateApplyError(
                "The update journal has an unauthorized compatibility file."
            )
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("size"), int)
            or metadata["size"] < 0
            or not re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("sha256") or ""))
        ):
            raise UpdateApplyError(
                "The update journal has invalid compatibility metadata."
            )


def validate_journal_binding(
    journal: UpdateJournal, appdata: Optional[str] = None
) -> None:
    token = validate_transaction_id(journal.transaction_id)
    expected_appdata = canonical_path(appdata if appdata is not None else local_app_dir())
    if canonical_path(journal.appdata) != expected_appdata:
        raise UpdateApplyError("The update journal has an invalid data root.")
    _check_journal_trees(journal, token)
    if not re.fullmatch(r"[0-9a-f]{32}", journal.health_token):
        raise UpdateApplyError("The update journal has an invalid health token.")
    _check_journal_versions(journal)
    _check_journal_compatibility_files(journal)
    if journal.archive_path:
        archive = canonical_path(journal.archive_path)
        if canonical_path(os.path.dirname(archive)) != canonical_path(
            updates_root(expected_appdata)
        ):
            raise UpdateApplyError("The update journal has an invalid archive path.")


def load_journal(
    transaction_id: str, appdata: Optional[str] = None
) -> UpdateJournal:
    token = validate_transaction_id(transaction_id)
    tx_dir = transaction_dir(token, appdata)
    reject_reparse_chain(tx_dir, "Update transaction")
    path = journal_path(token, appdata)
    if not os.path.isfile(path):
        raise UpdateApplyError("The update transaction was not found.")
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise UpdateApplyError("The update journal is not an object.")
    try:
        journal = UpdateJournal.from_dict(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise UpdateApplyError("The update journal is invalid.") from exc
    if journal.transaction_id != token:
        raise UpdateApplyError("The update journal id does not match its directory.")
    validate_journal_binding(journal, appdata)
    return journal


def write_apply_error(message: str, appdata: Optional[str] = None) -> None:
    text = (message or "The update failed.").strip()[:_ERROR_LIMIT]
    path = apply_error_path(appdata)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text + "\n")


def consume_apply_error(appdata: Optional[str] = None) -> Optional[str]:
    path = apply_error_path(appdata)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read(_ERROR_LIMIT + 1)
    except OSError:
        return None
    try:
        os.unlink(path)
    except OSError:
        pass
    text = text.strip()
    if not text:
        return None
    return text[:_ERROR_LIMIT]


def preserve_compat_files(
    app_dir: str,
    candidate_dir: str,
    registration: InstallRegistration,
) -> Tuple[List[str], bool]:
    """Copy Inno uninstall files, leftover NVIDIA libs, and bundled models into the candidate."""
    preserved: List[str] = []
    for name in uninstaller_basenames(registration):
        source = os.path.join(app_dir, name)
        if os.path.isfile(source) and not has_reparse_point(source):
            shutil.copy2(source, os.path.join(candidate_dir, name))
            preserved.append(name)
    nvidia_src = os.path.join(app_dir, NVIDIA_RELATIVE)
    nvidia_dst = os.path.join(candidate_dir, NVIDIA_RELATIVE)
    copied_nvidia = False
    if os.path.isdir(nvidia_src) and not os.path.exists(nvidia_dst):
        reject_reparse(nvidia_src, "Legacy NVIDIA directory")
        shutil.copytree(nvidia_src, nvidia_dst, symlinks=False)
        copied_nvidia = True
    bundled_models_src = os.path.join(app_dir, BUNDLED_MODELS_RELATIVE)
    bundled_models_dst = os.path.join(candidate_dir, BUNDLED_MODELS_RELATIVE)
    if os.path.isdir(bundled_models_src) and not os.path.exists(bundled_models_dst):
        reject_reparse(bundled_models_src, "Bundled models directory")
        shutil.copytree(bundled_models_src, bundled_models_dst, symlinks=False)
    return preserved, copied_nvidia


def build_compatibility_file_manifest(
    candidate_dir: str, manifest: Dict
) -> Dict[str, Dict[str, object]]:
    """Hash every preserved file not covered by the release manifest."""
    release_files = set(manifest["files"])
    skip = release_files | {MANIFEST_NAME, SENTINEL_NAME}
    result: Dict[str, Dict[str, object]] = {}
    for relative in iter_managed_files(candidate_dir):
        if relative in skip:
            continue
        full = os.path.join(candidate_dir, *relative.split("/"))
        result[relative] = {
            "size": os.path.getsize(full),
            "sha256": file_sha256(full),
        }
    return result


def write_completion_sentinel(candidate_dir: str, version: str) -> None:
    path = os.path.join(candidate_dir, SENTINEL_NAME)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(version)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_tree(root: str) -> None:
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            with open(os.path.join(dirpath, name), "rb+") as handle:
                os.fsync(handle.fileno())


def _exclusive_preparation(function):
    from functools import wraps

    @wraps(function)
    def run(*args, **kwargs):
        setup_gate = create_named_mutex(SETUP_MUTEX_NAME)
        if setup_gate is None:
            raise UpdateApplyError("Setup is already running.")
        gates = None
        try:
            gates = acquire_named_mutexes(UPDATE_MUTEX_NAMES, 0.0)
            if gates is None:
                raise UpdateApplyError("Another update is already in progress.")
            return function(*args, **kwargs)
        finally:
            release_mutexes(gates)
            release_mutex(setup_gate)
    return run


@_exclusive_preparation
def prepare_candidate(
    archive_path: str,
    *,
    release_version: str,
    current_version: str,
    app_dir: str,
    registration: InstallRegistration,
    progress: Optional[ProgressCallback] = None,
    cancel=None,
    appdata: Optional[str] = None,
    parent_pid: Optional[int] = None,
    expected_edition: Optional[str] = None,
) -> UpdateJournal:
    """Extract and verify a sibling candidate, then write the journal."""
    if progress is None:
        progress = lambda _phase, _done, _total: None
    _check_preparation_request(release_version, current_version, app_dir, registration)

    appdata_root = canonical_path(appdata if appdata is not None else local_app_dir())
    transaction_id = uuid.uuid4().hex
    candidate_dir = app_dir.rstrip("\\/") + f".new-{transaction_id[:8]}"
    rollback_dir = app_dir.rstrip("\\/") + f".old-{transaction_id[:8]}"
    if os.path.lexists(candidate_dir) or os.path.lexists(rollback_dir):
        raise UpdateApplyError("A previous update tree is still on disk.")
    tx_dir = transaction_dir(transaction_id, appdata_root)
    os.makedirs(os.path.dirname(tx_dir), exist_ok=True)
    reject_reparse_chain(os.path.dirname(tx_dir), "Update transaction root")
    os.makedirs(tx_dir, exist_ok=False)

    try:
        app_size = tree_size_bytes(app_dir)
        archive_size = os.path.getsize(archive_path)
        if canonical_path(os.path.dirname(archive_path)) != canonical_path(
            updates_root(appdata_root)
        ):
            raise UpdateApplyError("The update archive is outside the update cache.")
        manifest = read_manifest_from_tar_xz(archive_path)
        validate_manifest(
            manifest,
            expected_version=release_version,
            current_updater_version=current_version,
            expected_edition=expected_edition,
        )
        unpacked_size = int(manifest.get("unpacked_bytes") or 0)
        check_free_space(os.path.dirname(app_dir), app_size + unpacked_size)
        check_free_space(tx_dir, archive_size)
        reject_reparse_chain(app_dir, "Install directory")
        reject_reparse_chain(os.path.dirname(app_dir), "Install parent")
    except Exception:
        shutil.rmtree(tx_dir, ignore_errors=True)
        raise

    journal = None
    try:
        selected_parent_pid, parent_exe, parent_creation_time = _parent_identity(parent_pid)
        journal = UpdateJournal(
            transaction_id=transaction_id,
            state=TransactionState.PREPARING,
            app_dir=canonical_path(app_dir),
            candidate_dir=canonical_path(candidate_dir),
            rollback_dir=canonical_path(rollback_dir),
            old_version=current_version,
            new_version=release_version,
            old_display_version=registration.display_version,
            old_estimated_size_kb=registration.estimated_size_kb,
            old_install_date=registration.install_date,
            old_exe_sha256=file_sha256(os.path.join(app_dir, APP_EXE_NAME)),
            new_exe_sha256=manifest["files"][APP_EXE_NAME]["sha256"],
            parent_pid=selected_parent_pid,
            parent_exe=parent_exe,
            parent_creation_time=parent_creation_time,
            health_token=uuid.uuid4().hex,
            uninstaller_files=[],
            compatibility_files={},
            nvidia_preserved=False,
            appdata=appdata_root,
            archive_path=archive_path,
        )
        save_journal(journal)
        os.makedirs(candidate_dir, exist_ok=False)
        _extract_verified_candidate(archive_path, candidate_dir, manifest, progress, cancel)
        # Hashing and fsyncing the whole tree takes far longer than the
        # extraction that precedes it, so a cancel arriving here has to be
        # honored: otherwise the app hands off to the updater and restarts
        # into a new version the user just declined.
        _check_cancel(cancel)
        preserved, nvidia = preserve_compat_files(
            app_dir, candidate_dir, registration
        )
        compatibility_files = build_compatibility_file_manifest(
            candidate_dir, manifest
        )
        _check_cancel(cancel)
        _fsync_tree(candidate_dir)
        write_completion_sentinel(candidate_dir, release_version)
        _stage_updater_helper(app_dir, tx_dir)
        old_exe = os.path.join(app_dir, APP_EXE_NAME)
        if not os.path.isfile(old_exe):
            raise UpdateApplyError("The installed executable is missing.")
        journal.uninstaller_files = preserved
        journal.compatibility_files = compatibility_files
        journal.nvidia_preserved = nvidia
        journal.state = TransactionState.PREPARED
        _check_cancel(cancel)
        save_journal(journal)
        return journal
    except Exception:
        _discard_preparation(journal, tx_dir)
        raise


def _check_preparation_request(
    release_version: str,
    current_version: str,
    app_dir: str,
    registration: InstallRegistration,
) -> None:
    parse_strict_version(release_version)
    parse_strict_version(current_version)
    if not is_newer_version(current_version, release_version):
        raise UpdateApplyError("Refusing to apply a version that is not newer.")
    if not native_apply_eligible(registration=registration, app_dir=app_dir):
        raise UpdateApplyError("This installation cannot apply a native update.")
    if parse_strict_version(registration.display_version) != parse_strict_version(
        current_version
    ):
        # DisplayVersion is descriptive state, not the installation identity.
        # The HKCU key, install path, registered uninstaller, and updater helper
        # were already bound by native_apply_eligible().  A prior native update
        # can leave only this value stale; the successful commit below rewrites
        # it, while rollback restores the value recorded in the journal.
        logger.warning(
            "The registered version (%s) differs from the running application "
            "(%s); the native update will repair it",
            registration.display_version,
            current_version,
        )


def _parent_identity(parent_pid: Optional[int]) -> Tuple[int, str, int]:
    """``(pid, exe, creation time)`` of the app the commit must wait for."""
    selected_parent_pid = int(
        parent_pid if parent_pid is not None else os.getpid()
    )
    parent_exe, parent_creation_time = process_identity(selected_parent_pid)
    if sys.platform == "win32" and (
        not parent_exe or not parent_creation_time
    ):
        raise UpdateApplyError("Could not identify the running OpenWhisper process.")
    return selected_parent_pid, parent_exe, parent_creation_time


def _extract_verified_candidate(
    archive_path: str,
    candidate_dir: str,
    manifest: Dict,
    progress: ProgressCallback,
    cancel,
) -> None:
    safe_extract_tar_xz(
        archive_path,
        candidate_dir,
        manifest=manifest,
        progress=progress,
        cancel=cancel,
    )
    manifest_path = os.path.join(candidate_dir, MANIFEST_NAME)
    if not os.path.isfile(manifest_path):
        raise UpdateApplyError("The update package is missing its manifest.")
    extracted_manifest = load_manifest(manifest_path)
    if extracted_manifest != manifest:
        raise UpdateApplyError("The extracted update manifest changed.")
    verify_tree_against_manifest(candidate_dir, manifest)


def _stage_updater_helper(app_dir: str, tx_dir: str) -> None:
    """Copy the installed updater into the transaction; it runs from there."""
    helper_src = os.path.join(app_dir, UPDATER_EXE_NAME)
    if not os.path.isfile(helper_src):
        raise UpdateApplyError("The updater helper is missing from this install.")
    helper_copy = os.path.join(tx_dir, UPDATER_EXE_NAME)
    shutil.copy2(helper_src, helper_copy)
    with open(helper_copy, "rb+") as handle:
        os.fsync(handle.fileno())


def _discard_preparation(journal: Optional[UpdateJournal], tx_dir: str) -> None:
    if journal is not None:
        journal.state = TransactionState.ROLLED_BACK
        try:
            save_journal(journal)
            _cleanup_transaction(journal)
        except (OSError, UpdateApplyError):
            logger.info("Interrupted preparation will be cleaned on next start", exc_info=True)
    else:
        shutil.rmtree(tx_dir, ignore_errors=True)


def helper_exe_for(journal: UpdateJournal) -> str:
    return os.path.join(
        transaction_dir(journal.transaction_id, journal.appdata or None),
        UPDATER_EXE_NAME,
    )


def helper_argv(journal: UpdateJournal, *, recover: bool = False) -> List[str]:
    args = [TRANSACTION_ARG, journal.transaction_id]
    if recover:
        args.append(RECOVER_ARG)
    return args


def parse_parent_pid(argv: Optional[List[str]] = None) -> Optional[int]:
    args = list(sys.argv[1:] if argv is None else argv)
    if PARENT_PID_ARG not in args:
        return None
    index = args.index(PARENT_PID_ARG)
    if index + 1 >= len(args):
        return None
    try:
        pid = int(args[index + 1])
    except ValueError:
        return None
    return pid if pid > 0 else None


def _prune_transaction(name: str, appdata: Optional[str]) -> bool:
    """Remove one finished or stale transaction; True when its directory is gone."""
    try:
        path = transaction_dir(name, appdata)
        reject_reparse_chain(path, "Update transaction")
        if not os.path.isdir(path):
            return False
        if not os.path.isfile(os.path.join(path, JOURNAL_NAME)):
            # Legacy preparations had no journal until extraction ended.
            # Keep recent entries in case an older app is still preparing.
            if time.time() - os.path.getmtime(path) > _LEGACY_PREPARATION_KEEP_S:
                shutil.rmtree(path)
                return True
            return False
        journal = load_journal(name, appdata)
        if journal.state not in {
            TransactionState.HEALTHY, TransactionState.ROLLED_BACK,
            TransactionState.SUPERSEDED,
        }:
            return False
        _cleanup_transaction(journal)
        return not os.path.exists(path)
    except (OSError, UpdateApplyError, ValueError):
        return False


def prune_abandoned_transactions(appdata: Optional[str] = None) -> List[str]:
    gates = acquire_named_mutexes(UPDATE_MUTEX_NAMES, 0.0)
    if gates is None:
        return []
    removed: List[str] = []
    try:
        tx_root = os.path.join(updates_root(appdata), "tx")
        reject_reparse_chain(tx_root, "Update transaction root")
        if not os.path.isdir(tx_root):
            return removed
        for name in sorted(os.listdir(tx_root)):
            if _prune_transaction(name, appdata):
                removed.append(name)
    except (OSError, UpdateApplyError):
        logger.info("Update cleanup will retry on next start", exc_info=True)
    finally:
        release_mutexes(gates)
    return removed


def cleanup_transaction_after_parent(
    transaction_id: str,
    parent_pid: int,
    appdata: Optional[str] = None,
) -> None:
    journal = load_journal(transaction_id, appdata)
    if journal.state not in {
        TransactionState.HEALTHY, TransactionState.ROLLED_BACK,
        TransactionState.SUPERSEDED,
    }:
        raise UpdateApplyError("Refusing to clean a non-terminal transaction.")
    _wait_for_pid(parent_pid, _PARENT_WAIT_S)
    if not _remove_transaction_payloads(journal):
        return
    tx = transaction_dir(journal.transaction_id, journal.appdata or None)
    reject_reparse_chain(tx, "Update transaction")
    _retry_while_locked(tx, lambda: shutil.rmtree(tx), timeout_s=_CLEANUP_LOCK_WAIT_S)


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenMutexW.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.MoveFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    kernel32.MoveFileExW.restype = wintypes.BOOL
    return kernel32


def _handle_value(handle) -> Optional[int]:
    if not handle:
        return None
    value = getattr(handle, "value", handle)
    return int(value) if value else None


def create_named_mutex(name: str) -> Optional[int]:
    """Create ``name`` and return a handle if this process owns a new mutex."""
    if sys.platform != "win32":
        return 1
    kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, True, name)
    if not handle:
        return None
    import ctypes

    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return _handle_value(handle)


def acquire_named_mutex(name: str, timeout_s: float) -> Optional[int]:
    """Acquire a newly-created named mutex, waiting for its owner to exit."""
    deadline = time.time() + timeout_s
    while True:
        handle = create_named_mutex(name)
        if handle is not None:
            return handle
        if time.time() >= deadline:
            return None
        time.sleep(0.1)


def acquire_named_mutexes(
    names: Tuple[str, ...], timeout_s: float
) -> Optional[List[int]]:
    deadline = time.time() + timeout_s
    handles: List[int] = []
    for name in names:
        remaining = max(0.0, deadline - time.time())
        handle = acquire_named_mutex(name, remaining)
        if handle is None:
            for acquired in reversed(handles):
                release_mutex(acquired)
            return None
        handles.append(handle)
    return handles


def release_mutexes(handles: Optional[List[int]]) -> None:
    for handle in reversed(handles or []):
        release_mutex(handle)


def mutex_exists(name: str) -> bool:
    if sys.platform != "win32":
        return False
    kernel32 = _kernel32()
    SYNCHRONIZE = 0x00100000
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, name)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def release_mutex(handle: Optional[int]) -> None:
    if not handle or sys.platform != "win32":
        return
    kernel32 = _kernel32()
    kernel32.ReleaseMutex(handle)
    kernel32.CloseHandle(handle)


def acquire_application_mutex_or_exit() -> Optional[List[int]]:
    """Hold the Inno-visible app mutex for this frozen process lifetime."""
    global _APPLICATION_MUTEX_HANDLES
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return None
    if _APPLICATION_MUTEX_HANDLES:
        return _APPLICATION_MUTEX_HANDLES
    health_token = parse_health_token()
    health_launch = bool(
        health_token
        and any(mutex_exists(name) for name in UPDATE_MUTEX_NAMES)
        and is_valid_health_launch_token(health_token)
    )
    setup_gate = create_named_mutex(SETUP_MUTEX_NAME)
    if setup_gate is None and not health_launch:
        raise SystemExit(0)
    try:
        if not health_launch and any(
            mutex_exists(name) for name in UPDATE_MUTEX_NAMES
        ):
            raise SystemExit(0)
        handles = acquire_named_mutexes(APP_MUTEX_NAMES, 0.0)
        if handles is None:
            raise SystemExit(0)
        _APPLICATION_MUTEX_HANDLES = handles
        return handles
    finally:
        release_mutex(setup_gate)


def release_application_mutex_for_setup() -> None:
    """Release the app gate immediately before launching trusted Inno setup."""
    global _APPLICATION_MUTEX_HANDLES
    release_mutexes(_APPLICATION_MUTEX_HANDLES)
    _APPLICATION_MUTEX_HANDLES = []


def _filetime_value(filetime) -> int:
    return (int(filetime.dwHighDateTime) << 32) | int(filetime.dwLowDateTime)


def process_identity(pid: int) -> Tuple[str, int]:
    """Return canonical image path and creation time for ``pid``."""
    if pid <= 0:
        return "", 0
    if sys.platform != "win32":
        return "", 0
    import ctypes
    from ctypes import wintypes

    kernel32 = _kernel32()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if not handle:
        return "", 0
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return "", 0
        created = wintypes.FILETIME()
        exited = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return "", 0
        return canonical_path(buffer.value), _filetime_value(created)
    finally:
        kernel32.CloseHandle(handle)


def is_process_elevated() -> bool:
    """Return whether the current Windows process has an elevated token."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    TOKEN_QUERY = 0x0008
    TOKEN_ELEVATION_CLASS = 20

    class TokenElevation(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wintypes.DWORD)]

    token = wintypes.HANDLE()
    kernel32 = _kernel32()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        return True
    try:
        elevation = TokenElevation()
        returned = wintypes.DWORD()
        if not advapi32.GetTokenInformation(
            token,
            TOKEN_ELEVATION_CLASS,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(returned),
        ):
            return True
        return bool(elevation.TokenIsElevated)
    finally:
        kernel32.CloseHandle(token)


def parse_health_token(argv: Optional[List[str]] = None) -> Optional[str]:
    args = list(sys.argv[1:] if argv is None else argv)
    if HEALTH_ARG in args:
        index = args.index(HEALTH_ARG)
        if index + 1 < len(args):
            token = args[index + 1].strip()
            return token or None
    return None


def parse_transaction_id(argv: Optional[List[str]] = None) -> Optional[str]:
    args = list(sys.argv[1:] if argv is None else argv)
    if TRANSACTION_ARG in args:
        index = args.index(TRANSACTION_ARG)
        if index + 1 < len(args):
            token = args[index + 1].strip()
            try:
                return validate_transaction_id(token)
            except ValueError:
                return None
    return None


def is_valid_health_launch_token(
    token: str, appdata: Optional[str] = None
) -> bool:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return False
    tx_root = os.path.join(updates_root(appdata), "tx")
    if not os.path.isdir(tx_root):
        return False
    for transaction_id in os.listdir(tx_root):
        try:
            journal = load_journal(transaction_id, appdata)
        except (UpdateApplyError, OSError, ValueError, json.JSONDecodeError):
            continue
        if (
            journal.health_token == token
            and journal.state == TransactionState.NEW_ACTIVE
            and paths_equal(running_app_dir(), journal.app_dir)
            and os.path.isfile(os.path.join(journal.app_dir, APP_EXE_NAME))
            and file_sha256(os.path.join(journal.app_dir, APP_EXE_NAME))
            == journal.new_exe_sha256
        ):
            return True
    return False


def maybe_exit_if_update_in_progress(argv: Optional[List[str]] = None) -> None:
    """Hold back, or refuse, a frozen Windows launch that races an install.

    Inno holds its setup mutex until its own process exits, and the postinstall
    "Launch OpenWhisper" runs before that, so a held setup mutex is the normal
    state for the launch that follows an install. Waiting starts the app a
    moment later; refusing means the user clicks Finish and nothing happens.

    A native commit is not something to wait out: the install directory is
    being swapped, and only the helper's own health launch may proceed.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    if any(mutex_exists(name) for name in UPDATE_MUTEX_NAMES):
        token = parse_health_token(argv)
        if token and is_valid_health_launch_token(token):
            return
        _refuse_launch("OpenWhisper is finishing an update. Try again in a moment.")
    deadline = time.time() + _SETUP_LAUNCH_WAIT_S
    while mutex_exists(SETUP_MUTEX_NAME):
        if time.time() >= deadline:
            _refuse_launch(
                "OpenWhisper Setup is still running, so OpenWhisper did not "
                "start. Finish the installer, then start OpenWhisper again."
            )
        time.sleep(0.25)


def recover_before_start(appdata: Optional[str] = None) -> bool:
    """Dispatch pending recovery before this launch acquires the app mutex."""
    if parse_health_token() or any(mutex_exists(name) for name in APP_MUTEX_NAMES):
        return False
    target = running_app_dir()
    tx_root = os.path.join(updates_root(appdata), "tx")
    if not os.path.isdir(tx_root):
        return False
    for token in sorted(os.listdir(tx_root)):
        try:
            journal = load_journal(token, appdata)
        except (OSError, UpdateApplyError, ValueError):
            continue
        if not paths_equal(journal.app_dir, target):
            continue
        if journal.state in {TransactionState.PREPARING, TransactionState.PREPARED}:
            identity = process_identity(journal.parent_pid)
            if identity != (journal.parent_exe, journal.parent_creation_time) or not identity[1]:
                abandon_prepared_update(token, appdata)
        elif journal.state in {TransactionState.OLD_MOVED, TransactionState.NEW_ACTIVE}:
            _launch_exe(
                helper_exe_for(journal),
                [*helper_argv(journal, recover=True), PARENT_PID_ARG, str(os.getpid())],
            )
            return True
    return False


def _refuse_launch(message: str) -> None:
    """Explain a dropped launch. A windowed frozen build has no ``sys.stderr``."""
    native_message_box(message)
    raise SystemExit(0)


def write_health_acknowledgement(token: str, appdata: Optional[str] = None) -> bool:
    if sys.platform == "darwin":
        from services.update.app_update_macos import write_health_acknowledgement as acknowledge

        return acknowledge(token, appdata)
    root = updates_root(appdata)
    tx_root = os.path.join(root, "tx")
    if not os.path.isdir(tx_root):
        return False
    for name in os.listdir(tx_root):
        try:
            path = journal_path(name, appdata)
        except ValueError:
            continue
        if not os.path.isfile(path):
            continue
        try:
            journal = load_journal(name, appdata)
        except (UpdateApplyError, OSError, ValueError, json.JSONDecodeError):
            continue
        active_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
        if (
            journal.health_token == token
            and journal.state == TransactionState.NEW_ACTIVE
            and paths_equal(running_app_dir(), journal.app_dir)
            and os.path.isfile(active_exe)
            and file_sha256(active_exe) == journal.new_exe_sha256
        ):
            target = health_path(journal.transaction_id, journal.appdata or appdata)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(token)
                handle.flush()
                os.fsync(handle.fileno())
            return True
    return False


def _set_runonce(command: str) -> None:
    if sys.platform != "win32":
        return
    winreg = _winreg()
    path = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
    handle = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE)
    try:
        winreg.SetValueEx(handle, RUNONCE_VALUE_NAME, 0, winreg.REG_SZ, command)
        winreg.FlushKey(handle)
    finally:
        winreg.CloseKey(handle)


def clear_transaction_runonce(journal: UpdateJournal) -> None:
    if sys.platform != "win32":
        return
    winreg = _winreg()
    try:
        handle = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\RunOnce",
            0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
        )
    except OSError:
        return
    try:
        try:
            command, _kind = winreg.QueryValueEx(handle, RUNONCE_VALUE_NAME)
        except FileNotFoundError:
            return
        expected = f'"{helper_exe_for(journal)}" {TRANSACTION_ARG} {journal.transaction_id} {RECOVER_ARG}'
        if str(command).casefold() == expected.casefold():
            winreg.DeleteValue(handle, RUNONCE_VALUE_NAME)
            winreg.FlushKey(handle)
    finally:
        winreg.CloseKey(handle)


def _clear_runonce() -> None:
    if sys.platform != "win32":
        return
    winreg = _winreg()
    path = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
    try:
        handle = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE
        )
    except OSError:
        return
    try:
        winreg.DeleteValue(handle, RUNONCE_VALUE_NAME)
        winreg.FlushKey(handle)
    except FileNotFoundError:
        return
    finally:
        winreg.CloseKey(handle)


def _wait_for_pid(
    pid: int,
    timeout_s: float,
    *,
    expected_exe: str = "",
    expected_creation_time: int = 0,
) -> None:
    if pid <= 0:
        return
    if sys.platform != "win32":
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.2)
        raise UpdateApplyError("Timed out waiting for OpenWhisper to exit.")
    kernel32 = _kernel32()
    SYNCHRONIZE = 0x00100000
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(
        SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if not handle:
        return
    try:
        actual_exe, actual_creation = process_identity(pid)
        if expected_exe and not paths_equal(actual_exe, expected_exe):
            raise UpdateApplyError("The process waiting target changed.")
        if expected_creation_time and actual_creation != expected_creation_time:
            raise UpdateApplyError("The process waiting target changed.")
        waited = kernel32.WaitForSingleObject(handle, int(timeout_s * 1000))
        if waited != 0:
            raise UpdateApplyError("Timed out waiting for OpenWhisper to exit.")
    finally:
        kernel32.CloseHandle(handle)


def _force_close_pid(
    pid: int,
    *,
    expected_exe: str = "",
    expected_creation_time: int = 0,
    timeout_s: float = 15.0,
) -> bool:
    """Terminate a parent that never exited. True when the pid is gone.

    The old app holds its own files open, so a parent that hands off and then
    fails to leave blocks the swap entirely. Closing it is friendlier than
    abandoning an update the user already approved: it has finished staging and
    has nothing left to save that is not already committed atomically.

    Identity is re-checked immediately before terminating, so a pid recycled
    into an unrelated process is never the victim; a mismatch means the parent
    is already gone and is reported as success. An unidentified target is never
    terminated: ``prepare_candidate`` refuses to write a journal without the
    parent's image path and creation time, so their absence here means this is
    not the process that handed off.
    """
    if pid <= 0 or pid == os.getpid():
        return True
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        return False
    if not expected_exe or not expected_creation_time:
        return False
    actual_exe, actual_creation = process_identity(pid)
    if not actual_exe:
        return True
    if not paths_equal(actual_exe, expected_exe):
        return True
    if actual_creation != expected_creation_time:
        return True
    kernel32 = _kernel32()
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000
    handle = kernel32.OpenProcess(
        PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid)
    )
    if not handle:
        return process_identity(pid)[0] == ""
    try:
        if not kernel32.TerminateProcess(handle, 0):
            return False
        return kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) == 0
    finally:
        kernel32.CloseHandle(handle)


def _independent_dll_search():
    from contextlib import contextmanager

    @contextmanager
    def clean():
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            yield
            return
        import ctypes
        kernel = ctypes.windll.kernel32
        size = kernel.GetDllDirectoryW(0, None)
        previous = ctypes.create_unicode_buffer(size + 1)
        kernel.GetDllDirectoryW(len(previous), previous)
        if not kernel.SetDllDirectoryW(None):
            raise UpdateApplyError("Could not prepare an independent update process.")
        try:
            yield
        finally:
            kernel.SetDllDirectoryW(previous.value or None)
    return clean()


def _launch_exe(
    path: str,
    args: List[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
):
    import subprocess

    creation = 0
    if sys.platform == "win32":
        creation = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            creation |= subprocess.CREATE_NO_WINDOW
    try:
        with _independent_dll_search():
            proc = subprocess.Popen(
                [path, *args],
                cwd=cwd or os.path.dirname(path),
                env=env if env is not None else _environment_without_bootstrap(),
                close_fds=True,
                creationflags=creation,
            )
    except OSError as exc:
        raise UpdateApplyError(f"Could not start {os.path.basename(path)}.") from exc
    return proc


def launch_update_executable(
    path: str,
    args: List[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
):
    """Start an update helper or installer executable detached from this process."""
    if cwd is None and env is None:
        return _launch_exe(path, args)
    return _launch_exe(path, args, cwd=cwd, env=env)


def _terminate_process(process, timeout_s: float = 30.0) -> None:
    if process is None:
        return
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=timeout_s)
    except Exception:
        try:
            process.kill()
            process.wait(timeout=timeout_s)
        except Exception as exc:
            raise UpdateApplyError(
                "The new version could not be stopped for rollback."
            ) from exc


def _wait_for_health(journal: UpdateJournal, timeout_s: float, process=None) -> bool:
    path = health_path(journal.transaction_id, journal.appdata or None)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            return False
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    token = handle.read().strip()
            except OSError:
                token = ""
            if token == journal.health_token:
                return True
        time.sleep(0.25)
    return False


def _health_file_matches(journal: UpdateJournal) -> bool:
    path = health_path(journal.transaction_id, journal.appdata or None)
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() == journal.health_token
    except OSError:
        return False


def _verify_update_tree(root: str, journal: UpdateJournal) -> None:
    reject_reparse_chain(root, "Update tree")
    sentinel = os.path.join(root, SENTINEL_NAME)
    try:
        with open(sentinel, encoding="utf-8") as handle:
            sentinel_version = handle.read().strip()
    except OSError as exc:
        raise UpdateApplyError("The prepared update is incomplete.") from exc
    if sentinel_version != journal.new_version:
        raise UpdateApplyError("The prepared update has the wrong version.")
    manifest_path = os.path.join(root, MANIFEST_NAME)
    manifest = load_manifest(manifest_path)
    validate_manifest(
        manifest,
        expected_version=journal.new_version,
        current_updater_version=journal.old_version,
    )
    verify_tree_against_manifest(
        root,
        manifest,
        allowed_extra_files=set(journal.compatibility_files),
    )
    if build_compatibility_file_manifest(
        root, manifest
    ) != journal.compatibility_files:
        raise UpdateApplyError("A preserved compatibility file changed before commit.")
    new_exe = os.path.join(root, APP_EXE_NAME)
    if file_sha256(new_exe) != journal.new_exe_sha256:
        raise UpdateApplyError("The prepared executable changed before commit.")


def _verify_candidate_for_commit(journal: UpdateJournal) -> None:
    _verify_update_tree(journal.candidate_dir, journal)


def _verify_old_tree(root: str, journal: UpdateJournal) -> None:
    reject_reparse_chain(root, "Rollback tree")
    exe = os.path.join(root, APP_EXE_NAME)
    if not os.path.isfile(exe) or file_sha256(exe) != journal.old_exe_sha256:
        raise UpdateApplyError("The previous installation tree is not valid.")
    for name in journal.uninstaller_files:
        path = os.path.join(root, name)
        metadata = journal.compatibility_files.get(name)
        if (
            not os.path.isfile(path)
            or has_reparse_point(path)
            or not isinstance(metadata, dict)
            or os.path.getsize(path) != metadata["size"]
            or file_sha256(path) != metadata["sha256"]
        ):
            raise UpdateApplyError("A rollback uninstaller file is invalid.")


def _rename_dir(source: str, destination: str) -> None:
    reject_reparse(os.path.dirname(source), "Rename parent")
    if os.path.lexists(destination):
        raise UpdateApplyError(f"Cannot rename onto an existing path: {destination}")
    _replace_path_write_through(source, destination, replace_existing=False)


def update_arp_after_success(
    journal: UpdateJournal,
    registration: Optional[InstallRegistration] = None,
) -> None:
    if sys.platform != "win32":
        return
    registration = registration or discover_install_registration()
    if registration is None or registration.hive != "HKCU":
        raise UpdateApplyError("The per-user installation registration is missing.")
    if not paths_equal(registration.install_location, journal.app_dir):
        raise UpdateApplyError("The registered install location changed.")
    winreg = _winreg()
    access = winreg.KEY_SET_VALUE | registration.view
    handle = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, registration.key_path, 0, access
    )
    try:
        winreg.SetValueEx(
            handle, "DisplayVersion", 0, winreg.REG_SZ, journal.new_version
        )
        size_kb = max(1, tree_size_bytes(journal.app_dir) // 1024)
        winreg.SetValueEx(handle, "EstimatedSize", 0, winreg.REG_DWORD, size_kb)
        winreg.SetValueEx(
            handle,
            "InstallDate",
            0,
            winreg.REG_SZ,
            datetime.now(timezone.utc).strftime("%Y%m%d"),
        )
        winreg.FlushKey(handle)
    finally:
        winreg.CloseKey(handle)


def restore_arp_after_rollback(
    journal: UpdateJournal,
    registration: Optional[InstallRegistration] = None,
) -> None:
    if sys.platform != "win32":
        return
    registration = registration or discover_install_registration()
    if registration is None or registration.hive != "HKCU":
        raise UpdateApplyError("The per-user installation registration is missing.")
    if not paths_equal(registration.install_location, journal.app_dir):
        raise UpdateApplyError("The registered install location changed.")
    winreg = _winreg()
    access = winreg.KEY_SET_VALUE | registration.view
    handle = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, registration.key_path, 0, access
    )
    try:
        winreg.SetValueEx(
            handle,
            "DisplayVersion",
            0,
            winreg.REG_SZ,
            journal.old_display_version,
        )
        if journal.old_estimated_size_kb is None:
            try:
                winreg.DeleteValue(handle, "EstimatedSize")
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(
                handle,
                "EstimatedSize",
                0,
                winreg.REG_DWORD,
                journal.old_estimated_size_kb,
            )
        if journal.old_install_date:
            winreg.SetValueEx(
                handle,
                "InstallDate",
                0,
                winreg.REG_SZ,
                journal.old_install_date,
            )
        else:
            try:
                winreg.DeleteValue(handle, "InstallDate")
            except FileNotFoundError:
                pass
        winreg.FlushKey(handle)
    finally:
        winreg.CloseKey(handle)


def _cleanup_transaction(
    journal: UpdateJournal, *, include_rollback: Optional[bool] = None
) -> bool:
    """Keep the terminal journal until all owned payloads have been removed."""
    if include_rollback is not None:
        journal.cleanup_rollback = include_rollback
        save_journal(journal)
    if not _remove_transaction_payloads(journal):
        return False
    tx = transaction_dir(journal.transaction_id, journal.appdata or None)
    try:
        if (
            getattr(sys, "frozen", False)
            and os.path.basename(sys.executable).lower() == UPDATER_EXE_NAME.lower()
        ):
            cleanup_exe = os.path.join(
                updates_root(journal.appdata or None),
                f"OpenWhisperUpdaterCleanup-{journal.transaction_id}.exe",
            )
            reject_reparse_chain(cleanup_exe, "Update cleanup helper")
            shutil.copy2(sys.executable, cleanup_exe)
            with open(cleanup_exe, "rb+") as handle:
                os.fsync(handle.fileno())
            _launch_exe(
                cleanup_exe,
                [CLEANUP_ARG, TRANSACTION_ARG, journal.transaction_id,
                 PARENT_PID_ARG, str(os.getpid())],
            )
            return False
        reject_reparse_chain(tx, "Update transaction")
        shutil.rmtree(tx)
        return True
    except (OSError, UpdateApplyError):
        logger.info("Update completed; cleanup will retry on next start", exc_info=True)
        return False


def _remove_transaction_payloads(journal: UpdateJournal) -> bool:
    validate_journal_binding(journal, journal.appdata or None)
    trees = [journal.candidate_dir]
    if journal.cleanup_rollback:
        trees.extend((journal.rollback_dir, journal.app_dir + f".failed-{journal.transaction_id[:8]}"))
    complete = True
    for path in trees:
        try:
            reject_reparse_chain(path, "Update cleanup tree")
            if os.path.isdir(path):
                shutil.rmtree(path)
        except (OSError, UpdateApplyError):
            complete = False
            logger.info("Retaining cleanup record for %s", path, exc_info=True)
    if journal.archive_path:
        try:
            reject_reparse_chain(journal.archive_path, "Update archive")
            if os.path.isfile(journal.archive_path):
                os.unlink(journal.archive_path)
        except (OSError, UpdateApplyError):
            complete = False
    return complete


def abandon_prepared_update(transaction_id: str, appdata: Optional[str] = None) -> None:
    """Release an unlaunched preparation without touching the installed tree."""
    gates = acquire_named_mutexes(UPDATE_MUTEX_NAMES, 0.0)
    if gates is None:
        return
    try:
        journal = load_journal(transaction_id, appdata)
        if journal.state not in {TransactionState.PREPARING, TransactionState.PREPARED}:
            return
        journal.state = TransactionState.ROLLED_BACK
        journal.cleanup_rollback = False
        save_journal(journal)
        _cleanup_transaction(journal)
    except (OSError, UpdateApplyError, ValueError):
        logger.warning("Could not abandon prepared update %s", transaction_id, exc_info=True)
    finally:
        release_mutexes(gates)


def _restore_rollback(journal: UpdateJournal) -> None:
    failed = journal.app_dir + f".failed-{journal.transaction_id[:8]}"
    reject_reparse_chain(failed, "Failed update tree")
    if os.path.isdir(journal.rollback_dir):
        _verify_old_tree(journal.rollback_dir, journal)
        if os.path.isdir(journal.app_dir):
            # Never consume an existing recovery copy to make room for another.
            _rename_dir(journal.app_dir, failed)
        try:
            _rename_dir(journal.rollback_dir, journal.app_dir)
        except OSError:
            if os.path.isdir(failed) and not os.path.isdir(journal.app_dir):
                _rename_dir(failed, journal.app_dir)
            raise
        return
    if os.path.isdir(journal.app_dir):
        _verify_old_tree(journal.app_dir, journal)
        return
    raise UpdateApplyError("Neither a usable install nor rollback tree remains.")


def commit_prepared_update(
    journal: UpdateJournal,
    *,
    wait_parent: bool = True,
    launch: bool = True,
    health_timeout_s: float = _HEALTH_WAIT_S,
    parent_timeout_s: float = _PARENT_WAIT_S,
    hooks: Optional[Dict[str, Callable]] = None,
    registration: Optional[InstallRegistration] = None,
) -> str:
    """Apply a prepared journal. Returns the final :class:`TransactionState`."""
    hooks = hooks or {}
    setup_mutex = create_named_mutex(SETUP_MUTEX_NAME)
    if setup_mutex is None:
        raise UpdateApplyError("The setup program is already running.")
    update_mutexes = acquire_named_mutexes(UPDATE_MUTEX_NAMES, 0.0)
    if update_mutexes is None:
        release_mutex(setup_mutex)
        raise UpdateApplyError("Another update is already in progress.")
    attempt = _CommitAttempt(journal, hooks, registration, setup_mutex, update_mutexes)
    try:
        return attempt.apply(
            wait_parent=wait_parent,
            launch=launch,
            health_timeout_s=health_timeout_s,
            parent_timeout_s=parent_timeout_s,
        )
    except Exception as exc:
        attempt.roll_back(exc, launch=launch)
        raise
    finally:
        release_mutexes(attempt.app_mutexes)
        release_mutexes(attempt.update_mutexes)
        release_mutex(attempt.setup_mutex)


class _CommitAttempt:
    """One commit of a prepared journal: the swap, its health check, and rollback.

    Holds the gates and the progress flags that decide how far a failed
    attempt must be undone.
    """

    def __init__(
        self,
        journal: UpdateJournal,
        hooks: Dict[str, Callable],
        registration: Optional[InstallRegistration],
        setup_mutex,
        update_mutexes: Optional[List[int]],
    ) -> None:
        self.journal = journal
        self.hooks = hooks
        self.registration = registration
        self.setup_mutex = setup_mutex
        self.update_mutexes = update_mutexes
        self.app_mutexes: Optional[List[int]] = None
        self.launched_process = None
        self.relaunch_old = False
        self.destructive_started = False
        self.health_confirmed = False
        self.runonce_installed = False

    def _hook(self, name: str) -> None:
        if name in self.hooks:
            self.hooks[name](self.journal)

    def apply(
        self,
        *,
        wait_parent: bool,
        launch: bool,
        health_timeout_s: float,
        parent_timeout_s: float,
    ) -> str:
        journal = self.journal
        logger.info(
            "Committing transaction %s: %s -> %s in %s (parent pid %s)",
            journal.transaction_id,
            journal.old_version,
            journal.new_version,
            journal.app_dir,
            journal.parent_pid,
        )
        validate_journal_binding(journal, journal.appdata or None)
        if journal.state != TransactionState.PREPARED:
            raise UpdateApplyError("The update transaction is not prepared.")
        if wait_parent:
            _wait_for_parent_exit(journal, parent_timeout_s)
        self.app_mutexes = acquire_named_mutexes(APP_MUTEX_NAMES, parent_timeout_s)
        if self.app_mutexes is None:
            raise UpdateApplyError(_PARENT_STILL_RUNNING)
        logger.info("The application has exited; checking the install")
        self._hook("after_parent_exit")

        self.registration = _commit_registration(journal, self.registration)
        _check_install_unchanged(journal, self.registration)
        logger.info("Verifying the prepared tree")
        _verify_candidate_for_commit(journal)

        from services.update.update_data import snapshot_data

        snapshot_data(journal)
        recover_cmd = (
            f'"{helper_exe_for(journal)}" {TRANSACTION_ARG} '
            f"{journal.transaction_id} {RECOVER_ARG}"
        )
        _set_runonce(recover_cmd)
        self.runonce_installed = True

        # Persist intent before each rename. Recovery reconciles the journal
        # with all three directory trees, so power loss in either gap is safe.
        journal.cleanup_rollback = True
        journal.state = TransactionState.OLD_MOVED
        save_journal(journal)
        self.destructive_started = True
        self._swap_trees()

        new_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
        # The health-check app acquires the app mutexes itself. Update/setup
        # mutexes remain held, blocking every ordinary launch and Inno.
        release_mutexes(self.app_mutexes)
        self.app_mutexes = None
        if launch:
            logger.info("Starting the new version for its health check")
            self.launched_process = _launch_exe(
                new_exe, [HEALTH_ARG, journal.health_token]
            )
            if not _wait_for_health(journal, health_timeout_s, process=self.launched_process):
                raise UpdateApplyError(
                    "The new version started but did not become ready."
                )
        else:
            _write_health_token(journal)

        self.health_confirmed = True
        self._hook("before_finalize")
        update_arp_after_success(journal, self.registration)
        journal.state = TransactionState.HEALTHY
        save_journal(journal)
        _clear_runonce()
        self.runonce_installed = False
        _cleanup_transaction(journal)
        logger.info("Update to %s is healthy", journal.new_version)
        return TransactionState.HEALTHY

    def _swap_trees(self) -> None:
        """Move the installed tree aside, then the candidate into its place."""
        journal = self.journal
        logger.info("Moving the installed version aside")
        _rename_dir(journal.app_dir, journal.rollback_dir)
        self._hook("after_old_moved")

        journal.state = TransactionState.NEW_ACTIVE
        save_journal(journal)
        logger.info("Moving the new version into place")
        _rename_dir(journal.candidate_dir, journal.app_dir)
        self._hook("after_new_active")

    def roll_back(self, exc: Exception, *, launch: bool) -> None:
        """Undo a failed commit; the caller re-raises ``exc`` afterwards.

        Raises :class:`UpdateApplyError` instead when the rollback fails too.
        """
        journal = self.journal
        logger.exception("The commit failed in state %s", journal.state)
        if self.health_confirmed:
            write_apply_error(
                f"The new version is running, but update finalization failed: {exc}",
                journal.appdata or None,
            )
            return
        rollback_error: Optional[Exception] = None
        try:
            self._restore_previous_install(exc, launch=launch)
        except Exception as rollback_exc:
            rollback_error = rollback_exc
            logger.exception("The rollback failed")
            write_apply_error(
                f"{exc}\nRollback also failed: {rollback_exc}",
                journal.appdata or None,
            )
        self._hook("after_rollback")
        # Release both gates before relaunching the ordinary old application.
        release_mutexes(self.app_mutexes)
        self.app_mutexes = None
        release_mutexes(self.update_mutexes)
        self.update_mutexes = None
        release_mutex(self.setup_mutex)
        self.setup_mutex = None
        # An update that failed because the app never exited does not need a
        # second copy started behind the one the user is still looking at.
        app_still_running = any(mutex_exists(name) for name in APP_MUTEX_NAMES)
        if self.relaunch_old and not app_still_running:
            old_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
            if os.path.isfile(old_exe):
                _launch_exe(old_exe, [])
        if rollback_error is not None:
            raise UpdateApplyError(
                f"{exc}; rollback failed: {rollback_error}"
            ) from rollback_error

    def _restore_previous_install(self, exc: Exception, *, launch: bool) -> None:
        journal = self.journal
        _terminate_process(self.launched_process)
        # Only a restore needs the application lock. Failing before the
        # first rename leaves the install untouched, and demanding the lock
        # there turned "OpenWhisper is still running" into a second,
        # alarming "rollback failed" for a transaction that never moved a
        # single file.
        if self.app_mutexes is None and self.destructive_started:
            self.app_mutexes = acquire_named_mutexes(APP_MUTEX_NAMES, 30.0)
            if self.app_mutexes is None:
                raise UpdateApplyError(
                    "OpenWhisper stayed locked during rollback."
                )
        if self.destructive_started:
            _restore_rollback(journal)
            from services.update.update_data import restore_data
            restore_data(journal)
            restore_arp_after_rollback(journal, self.registration)
        else:
            _verify_old_tree(journal.app_dir, journal)
        if os.path.isdir(journal.candidate_dir):
            shutil.rmtree(journal.candidate_dir, ignore_errors=True)
        journal.state = TransactionState.ROLLED_BACK
        save_journal(journal)
        write_apply_error(str(exc), journal.appdata or None)
        if self.runonce_installed:
            _clear_runonce()
            self.runonce_installed = False
        # The journal is terminal either way: leaving the archive and the
        # candidate tree behind costs the user a gigabyte per attempt.
        _cleanup_transaction(journal, include_rollback=self.destructive_started)
        self.relaunch_old = launch
        logger.info(
            "The install was left on %s", journal.old_version or "the old version"
        )


def _wait_for_parent_exit(journal: UpdateJournal, parent_timeout_s: float) -> None:
    """Wait for the app that prepared the update, closing it if it hangs."""
    try:
        _wait_for_pid(
            journal.parent_pid,
            parent_timeout_s,
            expected_exe=journal.parent_exe,
            expected_creation_time=journal.parent_creation_time,
        )
    except UpdateApplyError as exc:
        if not _force_close_pid(
            journal.parent_pid,
            expected_exe=journal.parent_exe,
            expected_creation_time=journal.parent_creation_time,
        ):
            raise UpdateApplyError(_PARENT_STILL_RUNNING) from exc


def _commit_registration(
    journal: UpdateJournal, registration: Optional[InstallRegistration]
) -> InstallRegistration:
    """The HKCU registration that still describes this per-user install."""
    if registration is None:
        registration = discover_install_registration()
    if registration is None or registration.hive != "HKCU":
        raise UpdateApplyError("The install registration is no longer valid.")
    if not paths_equal(registration.install_location, journal.app_dir):
        raise UpdateApplyError("The install location changed during the update.")
    if is_process_elevated() or _is_under_program_files(journal.app_dir):
        raise UpdateApplyError("Elevated installations must use the setup program.")
    return registration


def _check_install_unchanged(
    journal: UpdateJournal, registration: InstallRegistration
) -> None:
    """The install, its uninstaller, and the prepared trees are as prepared."""
    reject_reparse_chain(journal.app_dir, "Install directory")
    old_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
    if (
        not os.path.isfile(old_exe)
        or file_sha256(old_exe) != journal.old_exe_sha256
    ):
        raise UpdateApplyError("The installed executable changed during the update.")
    if os.path.lexists(journal.rollback_dir):
        raise UpdateApplyError("A previous rollback tree is still on disk.")
    if not os.path.isdir(journal.candidate_dir):
        raise UpdateApplyError("The prepared update is missing.")
    if registered_uninstaller_path(registration, journal.app_dir) is None:
        raise UpdateApplyError("The registered uninstaller is missing.")
    _check_uninstaller_preserved(journal, registration)


def _check_uninstaller_preserved(
    journal: UpdateJournal, registration: InstallRegistration
) -> None:
    if not set(journal.uninstaller_files).issubset(
        set(uninstaller_basenames(registration))
    ):
        raise UpdateApplyError("The compatibility-file list changed.")
    if uninstaller_basenames(registration)[0] not in journal.uninstaller_files:
        raise UpdateApplyError("The uninstaller was not preserved.")
    if not set(journal.uninstaller_files).issubset(
        set(journal.compatibility_files)
    ):
        raise UpdateApplyError("A preserved uninstaller file is unverified.")


def _write_health_token(journal: UpdateJournal) -> None:
    """Acknowledge health without launching (``launch=False`` commits)."""
    target = health_path(journal.transaction_id, journal.appdata or None)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(journal.health_token)
        handle.flush()
        os.fsync(handle.fileno())


def recover_transaction(
    transaction_id: str,
    appdata: Optional[str] = None,
    registration: Optional[InstallRegistration] = None,
) -> str:
    """Resume or roll back a journal left behind by a crash or power loss."""
    token = validate_transaction_id(transaction_id)
    setup_mutex = create_named_mutex(SETUP_MUTEX_NAME)
    if setup_mutex is None:
        raise UpdateApplyError("The setup program is already running.")
    update_mutexes = acquire_named_mutexes(UPDATE_MUTEX_NAMES, 0.0)
    if update_mutexes is None:
        release_mutex(setup_mutex)
        raise UpdateApplyError("Another update is already in progress.")
    app_mutexes: Optional[List[int]] = None
    relaunch = False
    journal: Optional[UpdateJournal] = None
    try:
        app_mutexes = acquire_named_mutexes(APP_MUTEX_NAMES, 30.0)
        if app_mutexes is None:
            raise UpdateApplyError("OpenWhisper is still running.")
        journal = load_journal(token, appdata)
        if journal.state in {
            TransactionState.SUPERSEDED, TransactionState.PREPARING,
            TransactionState.ROLLED_BACK,
        }:
            return _retire_unstarted_transaction(journal)
        registration = _recovery_registration(journal, registration)
        state, relaunch = _reconcile_interrupted_commit(journal, registration)
        return state
    finally:
        release_mutexes(app_mutexes)
        release_mutexes(update_mutexes)
        release_mutex(setup_mutex)
        if relaunch and journal is not None:
            app_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
            if os.path.isfile(app_exe):
                _launch_exe(app_exe, [])


def _retire_unstarted_transaction(journal: UpdateJournal) -> str:
    """Close a journal that never moved a tree (or was already closed)."""
    if journal.state == TransactionState.PREPARING:
        journal.state = TransactionState.SUPERSEDED
    save_journal(journal)
    clear_transaction_runonce(journal)
    _cleanup_transaction(journal)
    return journal.state


def _recovery_registration(
    journal: UpdateJournal, registration: Optional[InstallRegistration]
) -> InstallRegistration:
    """The per-user registration bound to this journal, with reparse-free trees."""
    registration = registration or discover_install_registration()
    if (
        registration is None
        or registration.hive != "HKCU"
        or not paths_equal(registration.install_location, journal.app_dir)
        or is_process_elevated()
        or _is_under_program_files(journal.app_dir)
    ):
        raise UpdateApplyError("The install registration is no longer valid.")
    expected_uninstaller = uninstaller_basenames(registration)
    if (
        not expected_uninstaller
        or expected_uninstaller[0] not in journal.uninstaller_files
    ):
        raise UpdateApplyError("The rollback uninstaller is not bound.")
    reject_reparse_chain(os.path.dirname(journal.app_dir), "Install parent")
    for path in (
        journal.app_dir,
        journal.candidate_dir,
        journal.rollback_dir,
    ):
        if os.path.lexists(path):
            reject_reparse_chain(path, "Update tree")
    return registration


def _classify_active_tree(journal: UpdateJournal) -> Tuple[bool, bool]:
    """``(active_is_new, active_is_old)`` for the tree at the install path."""
    try:
        _verify_update_tree(journal.app_dir, journal)
        return True, False
    except (OSError, UpdateApplyError, ValueError, json.JSONDecodeError):
        try:
            _verify_old_tree(journal.app_dir, journal)
            return False, True
        except (OSError, UpdateApplyError):
            return False, False


def _reconcile_interrupted_commit(
    journal: UpdateJournal, registration: InstallRegistration
) -> Tuple[str, bool]:
    """Finish or roll back a commit; returns ``(final state, relaunch the app)``."""
    if journal.state in {TransactionState.OLD_MOVED, TransactionState.NEW_ACTIVE}:
        journal.cleanup_rollback = True
        save_journal(journal)
    app_exists = os.path.isdir(journal.app_dir)
    candidate_exists = os.path.isdir(journal.candidate_dir)
    rollback_exists = os.path.isdir(journal.rollback_dir)

    rollback_valid = False
    if rollback_exists:
        _verify_old_tree(journal.rollback_dir, journal)
        rollback_valid = True

    active_is_new, active_is_old = (
        _classify_active_tree(journal) if app_exists else (False, False)
    )

    health_confirmed = (
        journal.state == TransactionState.HEALTHY
        or _health_file_matches(journal)
    )
    if active_is_new and health_confirmed:
        update_arp_after_success(journal, registration)
        journal.state = TransactionState.HEALTHY
        save_journal(journal)
        _clear_runonce()
        _cleanup_transaction(journal)
        return journal.state, True

    if active_is_old:
        journal.cleanup_rollback = journal.cleanup_rollback or rollback_valid
    elif rollback_valid:
        if _foreign_executable_installed(journal):
            # Setup or another repair now owns this installation. An old
            # recovery must not replace an executable it did not install.
            journal.state = TransactionState.SUPERSEDED
            journal.cleanup_rollback = True
            save_journal(journal)
            _clear_runonce()
            _cleanup_transaction(journal)
            return journal.state, False
        _restore_rollback(journal)
    else:
        raise UpdateApplyError(
            "The interrupted update has no validated rollback tree."
        )

    _finish_recovered_rollback(journal, registration, candidate_exists, health_confirmed)
    return journal.state, True


def _foreign_executable_installed(journal: UpdateJournal) -> bool:
    """True when the active executable is neither the old nor the new release's."""
    active_exe = os.path.join(journal.app_dir, APP_EXE_NAME)
    return os.path.isfile(active_exe) and file_sha256(active_exe) not in {
        journal.old_exe_sha256, journal.new_exe_sha256,
    }


def _finish_recovered_rollback(
    journal: UpdateJournal,
    registration: InstallRegistration,
    candidate_exists: bool,
    health_confirmed: bool,
) -> None:
    if candidate_exists and os.path.isdir(journal.candidate_dir):
        shutil.rmtree(journal.candidate_dir, ignore_errors=True)
    _verify_old_tree(journal.app_dir, journal)
    if not health_confirmed:
        from services.update.update_data import restore_data
        restore_data(journal)
    restore_arp_after_rollback(journal, registration)
    journal.state = TransactionState.ROLLED_BACK
    save_journal(journal)
    write_apply_error(
        "The previous update was interrupted and was rolled back.",
        journal.appdata or None,
    )
    _clear_runonce()
    _cleanup_transaction(journal)


def native_message_box(message: str) -> None:
    """Last-resort error UI when Qt is not available."""
    if sys.platform != "win32":
        # A windowed frozen build has no streams at all.
        if sys.stderr is not None:
            sys.stderr.write(message + "\n")
        return
    import ctypes

    ctypes.windll.user32.MessageBoxW(None, message[:_ERROR_LIMIT], APP_NAME, 0x10)


_XZ_CHUNK_BYTES = 16 * 1024 * 1024
_XZ_DEFAULT_PRESET = 6
_XZ_MAX_WORKERS = 4


class _ParallelXZWriter:
    """Streaming writer that compresses fixed-size chunks into concatenated XZ streams.

    The XZ file format supports concatenated streams natively, and Python's
    stdlib ``lzma`` releases the GIL during compression. This keeps peak memory
    bounded to ``workers`` chunks while saturating multiple CPU cores without
    requiring an external ``xz`` binary.
    """

    def __init__(self, out_file, *, preset: int, workers: int, chunk_bytes: int) -> None:
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor

        self._out = out_file
        self._preset = preset
        self._workers = max(1, workers)
        self._chunk_bytes = chunk_bytes
        self._buf = bytearray()
        self._pending = deque()
        self._executor = (
            ThreadPoolExecutor(max_workers=self._workers) if self._workers > 1 else None
        )
        self._wrote_any = False

    @staticmethod
    def _compress_chunk(chunk: bytes, preset: int) -> bytes:
        import lzma

        return lzma.compress(chunk, format=lzma.FORMAT_XZ, preset=preset)

    def _submit(self, chunk: bytes) -> None:
        self._wrote_any = True
        if self._executor is None:
            self._out.write(self._compress_chunk(chunk, self._preset))
            return
        self._pending.append(
            self._executor.submit(self._compress_chunk, chunk, self._preset)
        )
        while len(self._pending) >= self._workers:
            self._out.write(self._pending.popleft().result())

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        self._buf.extend(data)
        while len(self._buf) >= self._chunk_bytes:
            chunk = bytes(self._buf[: self._chunk_bytes])
            del self._buf[: self._chunk_bytes]
            self._submit(chunk)
        return len(data)

    def close(self) -> None:
        try:
            if self._buf or not self._wrote_any:
                chunk = bytes(self._buf)
                self._buf.clear()
                if not self._pending:
                    # Single-chunk archive (e.g. small test fixtures): compress inline.
                    self._out.write(self._compress_chunk(chunk, self._preset))
                else:
                    self._submit(chunk)
            while self._pending:
                self._out.write(self._pending.popleft().result())
        finally:
            if self._executor is not None:
                self._executor.shutdown(wait=True)
                self._executor = None


def pack_tar_xz(
    source_dir: str,
    destination: str,
    *,
    preset: int = _XZ_DEFAULT_PRESET,
    workers: Optional[int] = None,
) -> None:
    """Create a tar.xz whose members are the contents of ``source_dir``."""
    files = iter_managed_files(source_dir)
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    worker_count = (
        max(1, min(os.cpu_count() or 1, _XZ_MAX_WORKERS))
        if workers is None
        else max(1, workers)
    )
    try:
        with open(destination, "wb") as out_file:
            writer = _ParallelXZWriter(
                out_file,
                preset=preset,
                workers=worker_count,
                chunk_bytes=_XZ_CHUNK_BYTES,
            )
            try:
                with tarfile.open(fileobj=writer, mode="w|") as archive:
                    for relative in files:
                        full = os.path.join(source_dir, *relative.split("/"))
                        archive.add(full, arcname=relative, recursive=False)
            finally:
                writer.close()
    except BaseException:
        try:
            if os.path.exists(destination):
                os.unlink(destination)
        except OSError:
            pass
        raise


def write_manifest_file(
    dist_dir: str, version: str, *, edition: Optional[str] = None
) -> str:
    manifest = build_update_manifest(dist_dir, version, edition=edition)
    path = os.path.join(dist_dir, MANIFEST_NAME)
    write_json_atomic(path, manifest)
    return path
