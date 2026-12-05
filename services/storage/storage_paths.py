"""User-configurable save locations for local files and Host Mode client storage.

Pure Python (no Qt imports) so background workers, headless hosts, services, and
the Settings UI all resolve the exact same folders.

Local storage hierarchy:
    1. Individual folder override (``recordings_directory``,
       ``meetings_directory``, ``captures_directory``) when set.
    2. Main save folder (``save_directory``) -> ``<save_directory>/recordings``,
       ``<save_directory>/meetings``, ``<save_directory>/captures``.
    3. Default application data root (``config.RECORDINGS_FOLDER``,
       ``config.MEETINGS_FOLDER``, ``<data_root>/captures``).

Host Mode client storage hierarchy (per ``device_id`` / record owner):
    1. Per-client custom save folder (``remote_host_client_directories[id]``):
       ``<client_dir>/recordings``, ``<client_dir>/meetings``,
       ``<client_dir>/captures``.
    2. Main host client save folder (``remote_host_save_directory``):
       ``<host_save_dir>/<device_id>/recordings``,
       ``<host_save_dir>/<device_id>/meetings``,
       ``<host_save_dir>/<device_id>/captures``.
    3. Legacy/default host layout:
       ``<recordings_root>/devices/<device_id>``,
       ``<meetings_root>/<meeting_id[:12]>``,
       ``<captures_root>/devices/<device_id>``.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import config as config_module
from config import config
from services.settings import SettingsKey, settings_manager

logger = logging.getLogger(__name__)

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LIVE_MEETING_STATUSES = frozenset({"active", "paused", "ending"})

_LOCAL_KEYS = (
    SettingsKey.SAVE_DIRECTORY,
    SettingsKey.RECORDINGS_DIRECTORY,
    SettingsKey.MEETINGS_DIRECTORY,
    SettingsKey.CAPTURES_DIRECTORY,
)
_HOST_KEYS = (
    SettingsKey.REMOTE_HOST_SAVE_DIRECTORY,
    SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES,
)


@dataclass(frozen=True)
class FolderUsage:
    """Quick item count and byte total for a storage folder."""

    path: str
    item_count: int
    total_bytes: int
    exists: bool


@dataclass(frozen=True)
class LocalFolderSpec:
    """Resolved path and source metadata for one local storage category."""

    key: str  # "recordings" | "meetings" | "captures"
    label: str
    path: str
    default_path: str
    source: str  # "default" | "main" | "custom"
    custom_override: str
    usage: FolderUsage


# ---- Path safety & validation ----


def _is_link(path: str) -> bool:
    if not path:
        return False
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            return bool(isjunction(path))
        except OSError:
            return False
    return False


def same_path(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` name the same normalized filesystem path."""
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def is_same_or_inside(child: str, parent: str) -> bool:
    """True when ``child`` is equal to or nested beneath ``parent``."""
    if not child or not parent:
        return False
    try:
        c = os.path.normcase(os.path.abspath(child))
        p = os.path.normcase(os.path.abspath(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def validate_directory_path(raw: Any, *, allow_empty: bool = True) -> str:
    """Normalize and validate a user-chosen directory path, or raise ValueError."""
    if raw is None:
        if allow_empty:
            return ""
        raise ValueError("Choose a folder path.")
    if not isinstance(raw, str):
        raise ValueError("Folder path must be text.")
    cleaned = raw.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("Choose a folder path.")
    if "\x00" in cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Folder path contains invalid control characters.")
    expanded = os.path.expanduser(cleaned)
    if not os.path.isabs(expanded):
        raise ValueError("Choose an absolute folder path.")
    normalized = os.path.abspath(expanded)
    if _is_link(normalized):
        raise ValueError("Symbolic links and junctions cannot be used as a save folder.")
    if os.path.exists(normalized) and not os.path.isdir(normalized):
        raise ValueError("The selected path is a file, not a folder.")
    return normalized


def ensure_writable_directory(path: str) -> str:
    """Validate ``path``, create it if needed, and verify write permissions."""
    normalized = validate_directory_path(path, allow_empty=False)
    try:
        os.makedirs(normalized, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"Could not create folder '{normalized}': {exc}") from exc
    if _is_link(normalized) or not os.path.isdir(normalized):
        raise ValueError(f"'{normalized}' is not a usable folder.")
    try:
        fd, probe = tempfile.mkstemp(prefix=".ow-write-check-", dir=normalized)
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        raise ValueError(f"Folder '{normalized}' is not writable: {exc}") from exc
    return normalized


def _safe_stored_dir(raw: Any) -> str:
    """Return a validated absolute path from settings, or ``""`` when unset/invalid."""
    try:
        return validate_directory_path(raw, allow_empty=True)
    except ValueError:
        return ""


def _read_settings(
    settings: Optional[Mapping[str, Any]],
    keys: Tuple[Any, ...],
) -> Mapping[str, Any]:
    if settings is not None:
        return settings
    return settings_manager.load_settings(keys)


# ---- Local storage path resolution ----


def default_recordings_dir() -> str:
    return os.path.abspath(config.RECORDINGS_FOLDER)


def default_meetings_dir() -> str:
    return os.path.abspath(config.MEETINGS_FOLDER)


def default_captures_dir() -> str:
    return os.path.abspath(os.path.join(config_module.data_root(), "captures"))


def save_directory(settings: Optional[Mapping[str, Any]] = None) -> str:
    """Configured main local save folder, or ``""`` when using default ``data_root``."""
    snap = _read_settings(settings, (SettingsKey.SAVE_DIRECTORY,))
    return _safe_stored_dir(SettingsKey.SAVE_DIRECTORY.read(snap))


def custom_recordings_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    snap = _read_settings(settings, (SettingsKey.RECORDINGS_DIRECTORY,))
    return _safe_stored_dir(SettingsKey.RECORDINGS_DIRECTORY.read(snap))


def custom_meetings_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    snap = _read_settings(settings, (SettingsKey.MEETINGS_DIRECTORY,))
    return _safe_stored_dir(SettingsKey.MEETINGS_DIRECTORY.read(snap))


def custom_captures_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    snap = _read_settings(settings, (SettingsKey.CAPTURES_DIRECTORY,))
    return _safe_stored_dir(SettingsKey.CAPTURES_DIRECTORY.read(snap))


def recordings_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    """Active local recordings folder (always absolute)."""
    snap = _read_settings(settings, (SettingsKey.RECORDINGS_DIRECTORY, SettingsKey.SAVE_DIRECTORY))
    override = _safe_stored_dir(SettingsKey.RECORDINGS_DIRECTORY.read(snap))
    if override:
        return override
    main = _safe_stored_dir(SettingsKey.SAVE_DIRECTORY.read(snap))
    if main:
        return os.path.abspath(os.path.join(main, "recordings"))
    return default_recordings_dir()


def meetings_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    """Active local meetings folder (always absolute)."""
    snap = _read_settings(settings, (SettingsKey.MEETINGS_DIRECTORY, SettingsKey.SAVE_DIRECTORY))
    override = _safe_stored_dir(SettingsKey.MEETINGS_DIRECTORY.read(snap))
    if override:
        return override
    main = _safe_stored_dir(SettingsKey.SAVE_DIRECTORY.read(snap))
    if main:
        return os.path.abspath(os.path.join(main, "meetings"))
    return default_meetings_dir()


def captures_dir(settings: Optional[Mapping[str, Any]] = None) -> str:
    """Active local walkthroughs & screenshots folder (always absolute)."""
    snap = _read_settings(settings, (SettingsKey.CAPTURES_DIRECTORY, SettingsKey.SAVE_DIRECTORY))
    override = _safe_stored_dir(SettingsKey.CAPTURES_DIRECTORY.read(snap))
    if override:
        return override
    main = _safe_stored_dir(SettingsKey.SAVE_DIRECTORY.read(snap))
    if main:
        return os.path.abspath(os.path.join(main, "captures"))
    return default_captures_dir()


def all_protected_storage_folders(settings: Optional[Mapping[str, Any]] = None) -> Tuple[Path, ...]:
    """Every active local and host save folder that backups must never write inside."""
    snap = _read_settings(settings, _LOCAL_KEYS + _HOST_KEYS)
    folders = [
        recordings_dir(snap),
        meetings_dir(snap),
        captures_dir(snap),
        default_recordings_dir(),
        default_meetings_dir(),
        default_captures_dir(),
    ]
    main_local = save_directory(snap)
    if main_local:
        folders.append(main_local)
    host_main = host_save_directory(snap)
    if host_main:
        folders.append(host_main)
    folders.extend(host_client_directories(snap).values())
    seen = set()
    result: List[Path] = []
    for folder in folders:
        norm = os.path.normcase(os.path.abspath(folder))
        if norm not in seen:
            seen.add(norm)
            result.append(Path(folder).resolve())
    return tuple(result)


# ---- Host Mode client storage path resolution ----


def _valid_device_id(device_id: Any) -> str:
    if not isinstance(device_id, str) or not _DEVICE_ID_RE.match(device_id):
        raise ValueError("Invalid device id.")
    return device_id


def host_save_directory(settings: Optional[Mapping[str, Any]] = None) -> str:
    """Main save folder housing all paired clients' files on this host, or ``""``."""
    snap = _read_settings(settings, (SettingsKey.REMOTE_HOST_SAVE_DIRECTORY,))
    return _safe_stored_dir(SettingsKey.REMOTE_HOST_SAVE_DIRECTORY.read(snap))


def host_client_directories(settings: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
    """Sanitized ``{device_id: abs_dir}`` mapping for per-client custom folders."""
    snap = _read_settings(settings, (SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES,))
    raw = SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES.read(snap)
    result: Dict[str, str] = {}
    if not isinstance(raw, dict):
        return result
    for dev_id, raw_path in raw.items():
        if not isinstance(dev_id, str) or not _DEVICE_ID_RE.match(dev_id):
            continue
        cleaned = _safe_stored_dir(raw_path)
        if cleaned:
            result[dev_id] = cleaned
    return result


def client_custom_dir(
    device_id: str,
    settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """Individual custom save folder for ``device_id``, or ``""`` if inheriting."""
    if not isinstance(device_id, str) or not _DEVICE_ID_RE.match(device_id):
        return ""
    return host_client_directories(settings).get(device_id, "")


def client_root_dir(
    device_id: str,
    settings: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Unified root folder for ``device_id`` when custom or host main folder is set.

    Returns ``None`` when neither a per-client custom folder nor the main host
    save folder is configured (legacy/default split layout).
    """
    dev_id = _valid_device_id(device_id)
    snap = _read_settings(settings, _HOST_KEYS)
    custom = client_custom_dir(dev_id, snap)
    if custom:
        return custom
    host_main = host_save_directory(snap)
    if host_main:
        return os.path.abspath(os.path.join(host_main, dev_id))
    return None


def client_dictation_dir(
    device_id: str,
    *,
    default_recordings_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """Active folder where ``device_id``'s dictation WAV files are saved on the host."""
    dev_id = _valid_device_id(device_id)
    root = client_root_dir(dev_id, settings)
    if root:
        return os.path.abspath(os.path.join(root, "recordings"))
    base = os.path.abspath(default_recordings_root) if default_recordings_root else recordings_dir(settings)
    return os.path.abspath(os.path.join(base, "devices", dev_id))


def client_meetings_dir(
    device_id: str,
    *,
    default_meetings_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """Active parent folder where ``device_id``'s meeting spool dirs are saved on the host."""
    dev_id = _valid_device_id(device_id)
    root = client_root_dir(dev_id, settings)
    if root:
        return os.path.abspath(os.path.join(root, "meetings"))
    return os.path.abspath(default_meetings_root) if default_meetings_root else meetings_dir(settings)


def client_walkthroughs_dir(
    device_id: str,
    *,
    default_captures_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """Active folder where ``device_id``'s walkthroughs are saved on the host."""
    dev_id = _valid_device_id(device_id)
    root = client_root_dir(dev_id, settings)
    if root:
        return os.path.abspath(os.path.join(root, "captures"))
    base = os.path.abspath(default_captures_root) if default_captures_root else captures_dir(settings)
    return os.path.abspath(os.path.join(base, "devices", dev_id))


def _unique_paths(paths: Iterable[str]) -> List[str]:
    seen = set()
    ordered: List[str] = []
    for path in paths:
        if not path:
            continue
        abs_path = os.path.abspath(path)
        key = os.path.normcase(abs_path)
        if key not in seen:
            seen.add(key)
            ordered.append(abs_path)
    return ordered


def client_known_dictation_dirs(
    device_id: str,
    *,
    default_recordings_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """Active + legacy dictation directories for ``device_id``."""
    dev_id = _valid_device_id(device_id)
    snap = _read_settings(settings, _LOCAL_KEYS + _HOST_KEYS)
    base = os.path.abspath(default_recordings_root) if default_recordings_root else recordings_dir(snap)
    candidates = [
        client_dictation_dir(dev_id, default_recordings_root=base, settings=snap),
        os.path.join(base, "devices", dev_id),
        os.path.join(default_recordings_dir(), "devices", dev_id),
    ]
    host_main = host_save_directory(snap)
    if host_main:
        candidates.append(os.path.join(host_main, dev_id, "recordings"))
    return _unique_paths(candidates)


def client_known_meetings_dirs(
    device_id: str,
    *,
    default_meetings_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """Active + legacy meetings parent directories for ``device_id``."""
    dev_id = _valid_device_id(device_id)
    snap = _read_settings(settings, _LOCAL_KEYS + _HOST_KEYS)
    base = os.path.abspath(default_meetings_root) if default_meetings_root else meetings_dir(snap)
    candidates = [
        client_meetings_dir(dev_id, default_meetings_root=base, settings=snap),
        base,
        default_meetings_dir(),
    ]
    host_main = host_save_directory(snap)
    if host_main:
        candidates.append(os.path.join(host_main, dev_id, "meetings"))
    return _unique_paths(candidates)


def client_known_walkthrough_dirs(
    device_id: str,
    *,
    default_captures_root: Optional[str] = None,
    settings: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """Active + legacy walkthrough directories for ``device_id``."""
    dev_id = _valid_device_id(device_id)
    snap = _read_settings(settings, _LOCAL_KEYS + _HOST_KEYS)
    base = os.path.abspath(default_captures_root) if default_captures_root else captures_dir(snap)
    candidates = [
        client_walkthroughs_dir(dev_id, default_captures_root=base, settings=snap),
        os.path.join(base, "devices", dev_id),
        os.path.join(default_captures_dir(), "devices", dev_id),
    ]
    host_main = host_save_directory(snap)
    if host_main:
        candidates.append(os.path.join(host_main, dev_id, "captures"))
    return _unique_paths(candidates)


# ---- Folder inspection helpers ----


def _dir_bytes(path: str) -> int:
    if _is_link(path) or not os.path.isdir(path):
        return 0
    total = 0
    stack = [path]
    while stack:
        curr = stack.pop()
        try:
            with os.scandir(curr) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def count_local_recordings(folder: str) -> FolderUsage:
    """Count top-level local WAV recordings in ``folder`` (excluding ``devices/``)."""
    abs_folder = os.path.abspath(folder)
    if _is_link(abs_folder) or not os.path.isdir(abs_folder):
        return FolderUsage(abs_folder, 0, 0, False)
    count = 0
    total_bytes = 0
    try:
        with os.scandir(abs_folder) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if entry.name.lower().endswith(".wav"):
                        count += 1
                        total_bytes += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return FolderUsage(abs_folder, 0, 0, False)
    return FolderUsage(abs_folder, count, total_bytes, True)


def count_local_meetings(folder: str, repository=None) -> FolderUsage:
    """Count local meeting spool directories inside ``folder``."""
    abs_folder = os.path.abspath(folder)
    exists = not _is_link(abs_folder) and os.path.isdir(abs_folder)
    if not exists:
        return FolderUsage(abs_folder, 0, 0, False)

    client_spools = set()
    if repository is not None:
        try:
            for meeting in repository.list_meetings() or ():
                if meeting.get("origin_device_id"):
                    spool = str(meeting.get("spool_dir") or "")
                    if spool:
                        client_spools.add(os.path.normcase(os.path.abspath(spool)))
        except Exception:
            logger.debug("Could not filter client meeting spools", exc_info=True)

    count = 0
    total_bytes = 0
    try:
        with os.scandir(abs_folder) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or entry.name.startswith(".deleting-"):
                        continue
                    entry_abs = os.path.abspath(entry.path)
                    if os.path.normcase(entry_abs) in client_spools:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        count += 1
                        total_bytes += _dir_bytes(entry_abs)
                except OSError:
                    continue
    except OSError:
        pass
    return FolderUsage(abs_folder, count, total_bytes, True)


def count_local_captures(folder: str) -> FolderUsage:
    """Count local walkthroughs and standalone screenshots inside ``folder`` (excluding ``devices/``)."""
    abs_folder = os.path.abspath(folder)
    if _is_link(abs_folder) or not os.path.isdir(abs_folder):
        return FolderUsage(abs_folder, 0, 0, False)
    count = 0
    total_bytes = 0
    try:
        with os.scandir(abs_folder) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or entry.name == "devices":
                        continue
                    if entry.name == "screenshots" and entry.is_dir(follow_symlinks=False):
                        try:
                            with os.scandir(entry.path) as shots:
                                for shot in shots:
                                    if not shot.is_symlink() and shot.is_file(follow_symlinks=False):
                                        count += 1
                                        total_bytes += shot.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
                    elif entry.is_dir(follow_symlinks=False):
                        if (
                            os.path.isfile(os.path.join(entry.path, "walkthrough.json"))
                            or os.path.isfile(os.path.join(entry.path, "draft.json"))
                        ):
                            count += 1
                            total_bytes += _dir_bytes(entry.path)
                except OSError:
                    continue
    except OSError:
        return FolderUsage(abs_folder, 0, 0, False)
    return FolderUsage(abs_folder, count, total_bytes, True)


def describe_local_storage(
    settings: Optional[Mapping[str, Any]] = None,
    *,
    repository=None,
) -> Dict[str, Any]:
    """Return resolved paths, sources, and usage for all local save folders."""
    snap = _read_settings(settings, _LOCAL_KEYS)
    main = save_directory(snap)

    specs: List[LocalFolderSpec] = []
    for key, label, custom_fn, active_fn, default_fn, count_fn in (
        (
            "recordings",
            "Dictation recordings",
            custom_recordings_dir,
            recordings_dir,
            default_recordings_dir,
            lambda p: count_local_recordings(p),
        ),
        (
            "meetings",
            "Meeting recordings",
            custom_meetings_dir,
            meetings_dir,
            default_meetings_dir,
            lambda p: count_local_meetings(p, repository=repository),
        ),
        (
            "captures",
            "Walkthroughs & screenshots",
            custom_captures_dir,
            captures_dir,
            default_captures_dir,
            lambda p: count_local_captures(p),
        ),
    ):
        custom = custom_fn(snap)
        active = active_fn(snap)
        default_p = default_fn()
        if custom:
            source = "custom"
        elif main:
            source = "main"
        else:
            source = "default"
        specs.append(
            LocalFolderSpec(
                key=key,
                label=label,
                path=active,
                default_path=default_p,
                source=source,
                custom_override=custom,
                usage=count_fn(active),
            )
        )
    return {
        "main_directory": main,
        "default_root": os.path.abspath(config_module.data_root()),
        "folders": tuple(specs),
    }


# ---- Safe file migration helpers ----


def _free_file_path(folder: str, filename: str) -> str:
    dest = os.path.join(folder, filename)
    stem, ext = os.path.splitext(filename)
    idx = 2
    while os.path.exists(dest):
        dest = os.path.join(folder, f"{stem}-{idx}{ext}")
        idx += 1
    return dest


def _free_dir_path(folder: str, dirname: str) -> str:
    dest = os.path.join(folder, dirname)
    idx = 2
    while os.path.exists(dest):
        dest = os.path.join(folder, f"{dirname}-{idx}")
        idx += 1
    return dest


def _move_file(src: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        os.replace(src, dest)
    except OSError:
        # Cross-volume move: copy into a temporary sibling file then replace.
        tmp = dest + ".ow-moving.tmp"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
        except BaseException:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise
        os.unlink(src)


def _move_tree(src: str, dest: str) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        os.replace(src, dest)
    except OSError:
        # Cross-volume move: copy completely before removing the source.
        shutil.copytree(src, dest, symlinks=False)
        shutil.rmtree(src)


def _rmdir_if_empty(path: str) -> None:
    try:
        if os.path.isdir(path) and not _is_link(path):
            with os.scandir(path) as it:
                if next(it, None) is None:
                    os.rmdir(path)
    except OSError:
        pass


def preserve_local_recording_paths(old_dir: str, database=None) -> int:
    """Rewrite local DB ``audio_file`` basenames to absolute paths under ``old_dir``.

    Called when the user switches recordings folder without moving existing
    files, so older entries remain playable from their original folder.
    """
    if database is None:
        from services.storage.database import db as default_db

        database = default_db
    old_abs = os.path.abspath(old_dir)
    if not os.path.isdir(old_abs):
        return 0
    updated = 0
    for entry in database.get_history_entries(origin=None):
        audio = getattr(entry, "audio_file", None)
        if not audio or os.path.isabs(audio):
            continue
        candidate = os.path.abspath(os.path.join(old_abs, *audio.replace("\\", "/").split("/")))
        if os.path.isfile(candidate) and not _is_link(candidate):
            if database.update_history_audio_file(entry.id, candidate):
                updated += 1
    return updated


def move_local_recordings(old_dir: str, new_dir: str, database=None) -> int:
    """Move top-level local WAV recordings from ``old_dir`` to ``new_dir``.

    Never touches ``devices/`` (host client recordings).
    """
    old_abs = os.path.abspath(old_dir)
    new_abs = ensure_writable_directory(new_dir)
    if same_path(old_abs, new_abs) or not os.path.isdir(old_abs):
        return 0
    if database is None:
        from services.storage.database import db as default_db

        database = default_db

    # Map existing local entries by normalized current file path and basename.
    entries_by_abs: Dict[str, List[str]] = {}
    entries_by_name: Dict[str, List[str]] = {}
    for entry in database.get_history_entries(origin=None):
        audio = getattr(entry, "audio_file", None)
        if not audio:
            continue
        if os.path.isabs(audio):
            entries_by_abs.setdefault(os.path.normcase(os.path.abspath(audio)), []).append(entry.id)
        else:
            entries_by_name.setdefault(audio, []).append(entry.id)

    moved = 0
    with os.scandir(old_abs) as entries:
        wavs = [
            e for e in entries
            if not e.is_symlink() and e.is_file(follow_symlinks=False) and e.name.lower().endswith(".wav")
        ]
    for item in wavs:
        src = os.path.abspath(item.path)
        dest = _free_file_path(new_abs, item.name)
        _move_file(src, dest)
        new_name = os.path.basename(dest)
        for entry_id in entries_by_abs.get(os.path.normcase(src), ()):
            database.update_history_audio_file(entry_id, new_name)
        if new_name != item.name:
            for entry_id in entries_by_name.get(item.name, ()):
                database.update_history_audio_file(entry_id, new_name)
        moved += 1
    return moved


def move_local_meetings(old_dir: str, new_dir: str, repository=None) -> int:
    """Move local meeting spool directories from ``old_dir`` into ``new_dir``."""
    old_abs = os.path.abspath(old_dir)
    new_abs = ensure_writable_directory(new_dir)
    if same_path(old_abs, new_abs):
        return 0
    if is_same_or_inside(new_abs, old_abs) or is_same_or_inside(old_abs, new_abs):
        raise ValueError("Choose a meetings folder that is not nested inside the current folder.")
    if repository is None:
        from meeting.persist.repository import SqlMeetingRepository

        repository = SqlMeetingRepository()

    meetings = list(repository.list_meetings() or ())
    local_meetings = [m for m in meetings if not m.get("origin_device_id")]
    for m in local_meetings:
        if str(m.get("status") or "").lower() in _LIVE_MEETING_STATUSES:
            raise RuntimeError("Stop the active meeting before moving meeting recordings.")

    moved = 0
    for m in local_meetings:
        raw_spool = str(m.get("spool_dir") or "")
        if not raw_spool:
            continue
        spool_abs = os.path.abspath(raw_spool)
        if not same_path(os.path.dirname(spool_abs), old_abs):
            continue
        if _is_link(spool_abs) or not os.path.isdir(spool_abs):
            continue
        dest = _free_dir_path(new_abs, os.path.basename(spool_abs))
        _move_tree(spool_abs, dest)
        try:
            repository.update_meeting_spool_dir(str(m["id"]), dest)
        except BaseException:
            try:
                _move_tree(dest, spool_abs)
            except Exception:
                logger.exception("Could not roll back moved meeting spool %s", m["id"])
            raise
        moved += 1
    return moved


def move_local_captures(old_dir: str, new_dir: str) -> int:
    """Move local walkthrough folders and screenshots from ``old_dir`` into ``new_dir``.

    Never touches ``devices/`` (host client walkthroughs).
    """
    old_abs = os.path.abspath(old_dir)
    new_abs = ensure_writable_directory(new_dir)
    if same_path(old_abs, new_abs) or not os.path.isdir(old_abs):
        return 0
    if is_same_or_inside(new_abs, old_abs) or is_same_or_inside(old_abs, new_abs):
        raise ValueError("Choose a captures folder that is not nested inside the current folder.")

    moved = 0
    with os.scandir(old_abs) as entries:
        items = list(entries)
    for item in items:
        if item.is_symlink() or item.name == "devices":
            continue
        if item.name == "screenshots" and item.is_dir(follow_symlinks=False):
            dest_shots = os.path.join(new_abs, "screenshots")
            os.makedirs(dest_shots, exist_ok=True)
            with os.scandir(item.path) as shots:
                for shot in shots:
                    if shot.is_symlink() or not shot.is_file(follow_symlinks=False):
                        continue
                    dest = _free_file_path(dest_shots, shot.name)
                    _move_file(shot.path, dest)
                    moved += 1
            _rmdir_if_empty(item.path)
            continue
        if item.is_dir(follow_symlinks=False):
            if (
                os.path.isfile(os.path.join(item.path, "walkthrough.json"))
                or os.path.isfile(os.path.join(item.path, "draft.json"))
            ):
                dest = _free_dir_path(new_abs, item.name)
                _move_tree(item.path, dest)
                moved += 1
    return moved


def _refresh_history_manager() -> None:
    try:
        from services.storage.history_manager import history_manager

        history_manager.refresh_recordings_folder()
    except Exception:
        logger.debug("Could not refresh HistoryManager recordings folder", exc_info=True)


def apply_local_save_directory(
    new_path: str,
    *,
    move_existing: bool = False,
    database=None,
    repository=None,
) -> Dict[str, Any]:
    """Set or reset the main local save folder (``SettingsKey.SAVE_DIRECTORY``)."""
    normalized = ensure_writable_directory(new_path) if new_path.strip() else ""
    before = settings_manager.load_settings(_LOCAL_KEYS)
    old_rec = recordings_dir(before)
    old_meet = meetings_dir(before)
    old_cap = captures_dir(before)

    simulated = dict(before)
    simulated[SettingsKey.SAVE_DIRECTORY] = normalized
    new_rec = recordings_dir(simulated)
    new_meet = meetings_dir(simulated)
    new_cap = captures_dir(simulated)

    moved_recordings = 0
    moved_meetings = 0
    moved_captures = 0

    if move_existing:
        if not same_path(old_rec, new_rec):
            moved_recordings = move_local_recordings(old_rec, new_rec, database=database)
        if not same_path(old_meet, new_meet):
            moved_meetings = move_local_meetings(old_meet, new_meet, repository=repository)
        if not same_path(old_cap, new_cap):
            moved_captures = move_local_captures(old_cap, new_cap)
    else:
        if not same_path(old_rec, new_rec):
            preserve_local_recording_paths(old_rec, database=database)

    settings_manager.save_setting(SettingsKey.SAVE_DIRECTORY, normalized)
    _refresh_history_manager()
    return {
        "path": normalized,
        "moved_recordings": moved_recordings,
        "moved_meetings": moved_meetings,
        "moved_captures": moved_captures,
    }


def apply_local_category_directory(
    category: str,
    new_path: str,
    *,
    move_existing: bool = False,
    database=None,
    repository=None,
) -> Dict[str, Any]:
    """Set or reset one local category folder (``recordings``, ``meetings``, ``captures``)."""
    key_map = {
        "recordings": SettingsKey.RECORDINGS_DIRECTORY,
        "meetings": SettingsKey.MEETINGS_DIRECTORY,
        "captures": SettingsKey.CAPTURES_DIRECTORY,
    }
    if category not in key_map:
        raise ValueError(f"Unknown storage category: {category!r}")
    setting_key = key_map[category]
    normalized = ensure_writable_directory(new_path) if new_path.strip() else ""

    before = settings_manager.load_settings(_LOCAL_KEYS)
    resolver = {"recordings": recordings_dir, "meetings": meetings_dir, "captures": captures_dir}[category]
    old_dir = resolver(before)
    simulated = dict(before)
    simulated[setting_key] = normalized
    new_dir = resolver(simulated)

    moved = 0
    if not same_path(old_dir, new_dir):
        if move_existing:
            if category == "recordings":
                moved = move_local_recordings(old_dir, new_dir, database=database)
            elif category == "meetings":
                moved = move_local_meetings(old_dir, new_dir, repository=repository)
            else:
                moved = move_local_captures(old_dir, new_dir)
        elif category == "recordings":
            preserve_local_recording_paths(old_dir, database=database)

    settings_manager.save_setting(setting_key, normalized)
    if category == "recordings":
        _refresh_history_manager()
    return {"category": category, "path": new_dir, "override": normalized, "moved": moved}


# ---- Host Mode client file migration ----


def move_client_owner_files(
    owner_id: str,
    *,
    old_dictation_dirs: Iterable[str],
    new_dictation_dir: str,
    new_meetings_dir: str,
    old_walkthrough_dirs: Iterable[str],
    new_walkthrough_dir: str,
    recordings_root: str,
    database=None,
    repository=None,
) -> Dict[str, int]:
    """Move all stored records belonging to ``owner_id`` to new target folders.

    Must be invoked while ``RemoteEngineService._record_gate`` is paused.
    """
    oid = _valid_device_id(owner_id)
    if database is None:
        from services.storage.database import db as default_db

        database = default_db
    if repository is None:
        from meeting.persist.repository import SqlMeetingRepository

        repository = SqlMeetingRepository()

    new_dict_abs = os.path.abspath(new_dictation_dir)
    new_meet_abs = os.path.abspath(new_meetings_dir)
    new_wt_abs = os.path.abspath(new_walkthrough_dir)
    rec_root_abs = os.path.abspath(recordings_root)

    moved_dictations = 0
    moved_meetings = 0
    moved_walkthroughs = 0

    # 1. Dictations
    entries = list(database.get_history_entries(origin=oid))
    old_dict_list = _unique_paths(old_dictation_dirs)
    entries_by_abs: Dict[str, List[str]] = {}
    for entry in entries:
        audio = getattr(entry, "audio_file", None)
        if not audio:
            continue
        if os.path.isabs(audio):
            entries_by_abs.setdefault(os.path.normcase(os.path.abspath(audio)), []).append(entry.id)
        else:
            cand = os.path.abspath(os.path.join(rec_root_abs, *audio.replace("\\", "/").split("/")))
            entries_by_abs.setdefault(os.path.normcase(cand), []).append(entry.id)

    for src_dir in old_dict_list:
        if same_path(src_dir, new_dict_abs) or _is_link(src_dir) or not os.path.isdir(src_dir):
            continue
        with os.scandir(src_dir) as it:
            wavs = [
                e for e in it
                if not e.is_symlink() and e.is_file(follow_symlinks=False) and e.name.lower().endswith(".wav")
            ]
        if wavs:
            ensure_writable_directory(new_dict_abs)
        for item in wavs:
            src = os.path.abspath(item.path)
            dest = _free_file_path(new_dict_abs, item.name)
            _move_file(src, dest)
            if is_same_or_inside(dest, rec_root_abs):
                stored_val = os.path.relpath(dest, rec_root_abs).replace(os.sep, "/")
            else:
                stored_val = os.path.abspath(dest)
            for entry_id in entries_by_abs.get(os.path.normcase(src), ()):
                database.update_history_audio_file(entry_id, stored_val)
            moved_dictations += 1
        _rmdir_if_empty(src_dir)

    # 2. Meetings
    spools = list(repository.origin_spools(oid))
    for meeting_id, raw_spool in spools:
        if not raw_spool:
            continue
        spool_abs = os.path.abspath(str(raw_spool))
        if same_path(os.path.dirname(spool_abs), new_meet_abs):
            continue
        if _is_link(spool_abs) or not os.path.isdir(spool_abs):
            continue
        ensure_writable_directory(new_meet_abs)
        old_parent = os.path.dirname(spool_abs)
        dest = _free_dir_path(new_meet_abs, os.path.basename(spool_abs))
        _move_tree(spool_abs, dest)
        try:
            repository.update_meeting_spool_dir(str(meeting_id), dest)
        except BaseException:
            try:
                _move_tree(dest, spool_abs)
            except Exception:
                logger.exception("Could not roll back moved client meeting spool %s", meeting_id)
            raise
        moved_meetings += 1
        if not same_path(old_parent, default_meetings_dir()) and not same_path(old_parent, meetings_dir()):
            _rmdir_if_empty(old_parent)

    # 3. Walkthroughs
    old_wt_list = _unique_paths(old_walkthrough_dirs)
    for src_dir in old_wt_list:
        if same_path(src_dir, new_wt_abs) or _is_link(src_dir) or not os.path.isdir(src_dir):
            continue
        if is_same_or_inside(new_wt_abs, src_dir) or is_same_or_inside(src_dir, new_wt_abs):
            raise ValueError("Choose a folder that is not nested inside the client's current walkthrough folder.")
        with os.scandir(src_dir) as it:
            items = list(it)
        wt_dirs = [
            e for e in items
            if not e.is_symlink()
            and e.is_dir(follow_symlinks=False)
            and os.path.isfile(os.path.join(e.path, "walkthrough.json"))
        ]
        owner_meta = os.path.join(src_dir, "owner.json")
        if wt_dirs:
            ensure_writable_directory(new_wt_abs)
        for item in wt_dirs:
            dest = _free_dir_path(new_wt_abs, item.name)
            _move_tree(item.path, dest)
            moved_walkthroughs += 1
        if os.path.isfile(owner_meta) and not _is_link(owner_meta) and os.path.isdir(new_wt_abs):
            dest_meta = os.path.join(new_wt_abs, "owner.json")
            if not os.path.exists(dest_meta):
                _move_file(owner_meta, dest_meta)
            else:
                try:
                    os.unlink(owner_meta)
                except OSError:
                    pass
        _rmdir_if_empty(src_dir)

    return {
        "dictations": moved_dictations,
        "meetings": moved_meetings,
        "walkthroughs": moved_walkthroughs,
    }
