"""Host Mode storage, quota, folder, and per-client telemetry inspector.

Pure Python and completely free of Qt imports so snapshots can be computed on
background worker threads or headless host processes without touching UI state.
All directory scans use ``os.scandir`` with ``follow_symlinks=False`` so
symlinks never escape data directories or inflate byte counts.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass, replace
from typing import Dict, Final, Iterable, List, Optional, Tuple

from config import config
from services.cleanup.format_utils import format_file_size
from services.remote_asr import settings as remote_settings
from services.remote_asr.invite import default_invite_cache_dir
from services.remote_records.host_store import FREE_SPACE_MARGIN, _dir_regular_bytes
from services.storage import storage_paths

logger = logging.getLogger(__name__)

BYTES_PER_GB: Final[int] = 1024 ** 3
LOW_SPACE_WARNING_BYTES: Final[int] = 5 * 1024 ** 3


@dataclass(frozen=True)
class DiskCapacityInfo:
    volume_path: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    reserve_bytes: int
    usable_free_bytes: int
    disk_fullness_ratio: float
    client_records_bytes: int
    staging_bytes: int
    exports_bytes: int
    invite_cache_bytes: int
    host_own_bytes: int
    database_bytes: int
    host_quota_bytes: int
    host_quota_ratio: Optional[float]
    client_quota_bytes: int
    effective_capacity_bytes: int
    effective_fullness_ratio: float
    low_space_warning: bool


@dataclass(frozen=True)
class KindFolderUsage:
    kind: str
    count: int
    bytes: int
    folder: str
    extra_folders: Tuple[str, ...] = ()
    exists: bool = False


@dataclass(frozen=True)
class ClientStorageDetail:
    device_id: str
    name: str
    paired_name: str
    paired_at: str
    via: str
    last_seen: str
    connected: bool
    busy: bool
    connections: int
    address: str
    orphaned: bool
    record_owner_ids: Tuple[str, ...]
    kinds: Dict[str, KindFolderUsage]
    staging_uploads: int
    staging_bytes: int
    staging_folder: str
    exports_bytes: int
    total_records: int
    total_bytes: int
    share_ratio: float
    quota_ratio: Optional[float]
    primary_folder: str
    custom_folder: str = ""
    uses_custom_folder: bool = False


@dataclass(frozen=True)
class StoredFolderSummary:
    key: str
    label: str
    description: str
    path: str
    exists: bool
    bytes: int
    item_count: int
    item_summary: str
    share_ratio: float
    cleanable: bool = False


@dataclass(frozen=True)
class HostStorageSnapshot:
    captured_at: float
    sharing_enabled: bool
    sharing_running: bool
    sharing_error: str
    host_name: str
    address: str
    address_kind: str
    port: int
    tailscale_address: str
    tailscale_name: str
    fingerprint: str
    engine_label: str
    engine_device: str
    engine_available: bool
    capabilities: Dict[str, bool]
    paired_count: int
    connected_count: int
    busy_count: int
    orphaned_count: int
    total_client_records: int
    disk: DiskCapacityInfo
    folders: Tuple[StoredFolderSummary, ...]
    clients: Tuple[ClientStorageDetail, ...]
    orphaned_clients: Tuple[ClientStorageDetail, ...]
    host_save_directory: str = ""


# ---- Low-level symlink-safe filesystem helpers ----


def _clamp_ratio(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def _is_real_dir(path: str) -> bool:
    return bool(path) and not os.path.islink(path) and os.path.isdir(path)


def _is_real_file(path: str) -> bool:
    return bool(path) and not os.path.islink(path) and os.path.isfile(path)


def _regular_file_size(path: str) -> int:
    if not _is_real_file(path):
        return 0
    try:
        return os.stat(path, follow_symlinks=False).st_size
    except OSError:
        return 0


def _top_level_regular_bytes(folder: str) -> int:
    """Sum regular non-symlink files directly inside ``folder`` (non-recursive)."""
    if not _is_real_dir(folder):
        return 0
    total = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _existing_anchor(path: str) -> str:
    """Walk upward from ``path`` until an existing filesystem path is found."""
    current = os.path.abspath(path)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _volume_root(anchor: str) -> str:
    """Mount point or drive root containing ``anchor``."""
    try:
        curr = os.path.realpath(anchor)
    except OSError:
        curr = os.path.abspath(anchor)
    while not os.path.ismount(curr):
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return curr


def _valid_meeting_spool(
    meeting_root: str,
    raw_spool: str,
    extra_roots: Iterable[str] = (),
) -> Optional[str]:
    if not raw_spool:
        return None
    spool_abs = os.path.abspath(raw_spool)
    if os.path.islink(spool_abs):
        return None
    parent_norm = os.path.normcase(os.path.dirname(spool_abs))
    allowed = {os.path.normcase(os.path.abspath(r)) for r in (meeting_root, *extra_roots) if r}
    if parent_norm not in allowed:
        return None
    return spool_abs


def _group_live_clients(raw_clients: Iterable[dict]) -> Dict[str, dict]:
    """Aggregate live connections per ``device_id``."""
    grouped: Dict[str, dict] = {}
    for item in raw_clients or ():
        if not isinstance(item, dict):
            continue
        dev_id = str(item.get("device_id") or "")
        if not dev_id:
            continue
        entry = grouped.get(dev_id)
        if entry is None:
            grouped[dev_id] = {
                "connections": 1,
                "busy": bool(item.get("busy")),
                "address": str(item.get("address") or ""),
            }
        else:
            entry["connections"] += 1
            entry["busy"] = entry["busy"] or bool(item.get("busy"))
            if not entry["address"] and item.get("address"):
                entry["address"] = str(item.get("address") or "")
    return grouped


def _plural(count: int, singular: str, plural: Optional[str] = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _scan_dictation_devices_folder(devices_dir: str) -> Tuple[int, int, int]:
    """Return ``(device_folder_count, wav_file_count, total_bytes)`` under ``recordings/devices``."""
    if not _is_real_dir(devices_dir):
        return 0, 0, 0
    folder_count = 0
    wav_count = 0
    total_bytes = 0
    try:
        with os.scandir(devices_dir) as dev_entries:
            for dev_entry in dev_entries:
                if dev_entry.is_symlink() or not dev_entry.is_dir(follow_symlinks=False):
                    continue
                folder_count += 1
                try:
                    with os.scandir(dev_entry.path) as files:
                        for f in files:
                            try:
                                if f.is_symlink() or not f.is_file(follow_symlinks=False):
                                    continue
                                size = f.stat(follow_symlinks=False).st_size
                                total_bytes += size
                                if f.name.lower().endswith(".wav"):
                                    wav_count += 1
                            except OSError:
                                continue
                except OSError:
                    continue
    except OSError:
        return 0, 0, 0
    return folder_count, wav_count, total_bytes


def _scan_walkthrough_devices_folder(
    devices_dir: str,
    walkthrough_handler,
) -> Tuple[int, int, int]:
    """Return ``(device_folder_count, walkthrough_count, total_bytes)`` under ``captures/devices``."""
    if not _is_real_dir(devices_dir):
        return 0, 0, 0
    dev_ids: List[str] = []
    try:
        with os.scandir(devices_dir) as entries:
            for entry in entries:
                if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                    dev_ids.append(entry.name)
    except OSError:
        return 0, 0, 0

    wt_count = 0
    total_bytes = 0
    if walkthrough_handler is not None:
        for dev_id in dev_ids:
            try:
                summary = walkthrough_handler.summary(dev_id)
                wt_count += int(summary.get("count") or 0)
                total_bytes += int(summary.get("bytes") or 0)
            except Exception:
                logger.debug("Could not summarize walkthroughs for %s", dev_id, exc_info=True)
    else:
        for dev_id in dev_ids:
            dev_path = os.path.join(devices_dir, dev_id)
            total_bytes += _dir_regular_bytes(dev_path)
    return len(dev_ids), wt_count, total_bytes


def _scan_local_walkthroughs_bytes(captures_dir: str) -> int:
    """Bytes of host-owned captures in ``captures/`` (excluding ``captures/devices``)."""
    if not _is_real_dir(captures_dir):
        return 0
    total = 0
    try:
        with os.scandir(captures_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or entry.name == "devices":
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += _dir_regular_bytes(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _scan_invite_cache(cache_path: str) -> Tuple[int, int]:
    """Return ``(installer_count, total_bytes)`` in ``cache_path``."""
    if not _is_real_dir(cache_path):
        return 0, 0
    installers = 0
    total_bytes = 0
    try:
        with os.scandir(cache_path) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    total_bytes += entry.stat(follow_symlinks=False).st_size
                    if entry.name != "SHA256SUMS.txt":
                        installers += 1
                except OSError:
                    continue
    except OSError:
        return 0, 0
    return installers, total_bytes


def _resolve_database_path(
    explicit_path: Optional[str],
    dictation_handler,
    meeting_handler,
) -> str:
    if explicit_path:
        return ":memory:" if explicit_path == ":memory:" else os.path.abspath(str(explicit_path))
    for owner_obj, attr_chain in (
        (dictation_handler, ("_db", "db_path")),
        (dictation_handler, ("db", "db_path")),
        (meeting_handler, ("_repository", "_db", "db_path")),
    ):
        curr = owner_obj
        for attr in attr_chain:
            curr = getattr(curr, attr, None) if curr is not None else None
        if isinstance(curr, str) and curr:
            return ":memory:" if curr == ":memory:" else os.path.abspath(curr)
    raw = str(getattr(config, "DATABASE_FILE", "openwhisper.db"))
    return ":memory:" if raw == ":memory:" else os.path.abspath(raw)


def _database_files_usage(db_path: str) -> Tuple[bool, int]:
    if not db_path or db_path == ":memory:":
        return False, 0
    exists = _is_real_file(db_path)
    total = (
        _regular_file_size(db_path)
        + _regular_file_size(f"{db_path}-wal")
        + _regular_file_size(f"{db_path}-shm")
    )
    return exists, total


def _kind_folder_usage_for_owners(
    kind: str,
    handler,
    owner_ids: Tuple[str, ...],
    *,
    dictation_root: str,
    meeting_root: str,
    walkthrough_root: str,
) -> KindFolderUsage:
    count = 0
    size_bytes = 0
    for oid in owner_ids:
        try:
            summary = handler.summary(oid)
            count += int(summary.get("count") or 0)
            size_bytes += int(summary.get("bytes") or 0)
        except Exception:
            logger.debug("Could not summarize %s for %s", kind, oid, exc_info=True)

    primary_id = owner_ids[0]
    if kind == "dictation":
        candidates: List[str] = []
        seen_cand = set()
        for oid in owner_ids:
            for path in storage_paths.client_known_dictation_dirs(
                oid, default_recordings_root=dictation_root
            ):
                norm = os.path.normcase(os.path.abspath(path))
                if norm not in seen_cand:
                    seen_cand.add(norm)
                    candidates.append(os.path.abspath(path))
        existing = [path for path in candidates if _is_real_dir(path)]
        if existing:
            return KindFolderUsage(
                kind=kind,
                count=count,
                bytes=size_bytes,
                folder=existing[0],
                extra_folders=tuple(existing[1:]),
                exists=True,
            )
        fallback = (
            candidates[0]
            if candidates
            else os.path.join(dictation_root, "devices", primary_id)
        )
        return KindFolderUsage(
            kind=kind,
            count=count,
            bytes=size_bytes,
            folder=fallback,
            extra_folders=(),
            exists=False,
        )

    if kind == "walkthrough":
        candidates = []
        seen_cand = set()
        for oid in owner_ids:
            for path in storage_paths.client_known_walkthrough_dirs(
                oid, default_captures_root=walkthrough_root
            ):
                norm = os.path.normcase(os.path.abspath(path))
                if norm not in seen_cand:
                    seen_cand.add(norm)
                    candidates.append(os.path.abspath(path))
        existing = [path for path in candidates if _is_real_dir(path)]
        if existing:
            return KindFolderUsage(
                kind=kind,
                count=count,
                bytes=size_bytes,
                folder=existing[0],
                extra_folders=tuple(existing[1:]),
                exists=True,
            )
        fallback = (
            candidates[0]
            if candidates
            else os.path.join(walkthrough_root, "devices", primary_id)
        )
        return KindFolderUsage(
            kind=kind,
            count=count,
            bytes=size_bytes,
            folder=fallback,
            extra_folders=(),
            exists=False,
        )

    if kind == "meeting":
        spools: List[str] = []
        seen_spools = set()
        repo = getattr(handler, "repository", None)
        primary_meeting_root = storage_paths.client_meetings_dir(
            primary_id, default_meetings_root=meeting_root
        )
        if repo is not None and hasattr(repo, "origin_spools"):
            for oid in owner_ids:
                allowed_roots = storage_paths.client_known_meetings_dirs(
                    oid, default_meetings_root=meeting_root
                )
                try:
                    for _mid, raw_spool in repo.origin_spools(oid):
                        valid = _valid_meeting_spool(
                            meeting_root, raw_spool, extra_roots=allowed_roots
                        )
                        if valid and valid not in seen_spools and _is_real_dir(valid):
                            seen_spools.add(valid)
                            spools.append(valid)
                except Exception:
                    logger.debug("Could not inspect meeting spools for %s", oid, exc_info=True)
        if spools:
            return KindFolderUsage(
                kind=kind,
                count=count,
                bytes=size_bytes,
                folder=spools[0],
                extra_folders=tuple(spools[1:]),
                exists=True,
            )
        return KindFolderUsage(
            kind=kind,
            count=count,
            bytes=size_bytes,
            folder=primary_meeting_root,
            extra_folders=(),
            exists=bool(count > 0 and _is_real_dir(primary_meeting_root)),
        )

    raw_root = getattr(handler, "root", "")
    fallback_folder = (
        os.path.abspath(str(raw_root))
        if raw_root
        else os.path.join(os.path.dirname(dictation_root), kind, primary_id)
    )
    return KindFolderUsage(
        kind=kind,
        count=count,
        bytes=size_bytes,
        folder=fallback_folder,
        extra_folders=(),
        exists=_is_real_dir(fallback_folder),
    )


def _choose_primary_folder(
    kinds: Dict[str, KindFolderUsage],
    staging_folder: str,
    dictation_root: str,
    device_id: str,
) -> str:
    preferred_order = ("dictation", "walkthrough", "meeting", *kinds.keys())
    seen = set()
    ordered_usages: List[KindFolderUsage] = []
    for key in preferred_order:
        if key in kinds and key not in seen:
            seen.add(key)
            ordered_usages.append(kinds[key])

    existing_with_data = [
        u for u in ordered_usages if u.exists and (u.bytes > 0 or u.count > 0)
    ]
    if existing_with_data:
        best = max(
            enumerate(existing_with_data),
            key=lambda pair: (pair[1].bytes, -pair[0]),
        )[1]
        return best.folder
    existing_any = [u for u in ordered_usages if u.exists]
    if existing_any:
        return existing_any[0].folder
    if _is_real_dir(staging_folder):
        return staging_folder
    if "dictation" in kinds:
        return kinds["dictation"].folder
    if ordered_usages:
        return ordered_usages[0].folder
    return os.path.join(dictation_root, "devices", device_id)


def _build_client_detail(
    *,
    device_id: str,
    name: str,
    paired_name: str,
    paired_at: str,
    via: str,
    last_seen: str,
    connected: bool,
    busy: bool,
    connections: int,
    address: str,
    orphaned: bool,
    owner_ids: Tuple[str, ...],
    store,
    dictation_root: str,
    meeting_root: str,
    walkthrough_root: str,
    client_quota_bytes: int,
) -> ClientStorageDetail:
    kinds_map: Dict[str, KindFolderUsage] = {}
    for kind, handler in store.kinds.items():
        kinds_map[kind] = _kind_folder_usage_for_owners(
            kind,
            handler,
            owner_ids,
            dictation_root=dictation_root,
            meeting_root=meeting_root,
            walkthrough_root=walkthrough_root,
        )

    staging_uploads = 0
    staging_bytes = 0
    exports_bytes = 0
    for oid in owner_ids:
        up_cnt, up_bytes = store.staged_usage(oid)
        staging_uploads += up_cnt
        staging_bytes += up_bytes
        exports_bytes += store.exports_usage(oid)[1]

    staging_folder = os.path.join(store.root, "staging", device_id)
    total_records = sum(u.count for u in kinds_map.values())
    stored_bytes = sum(u.bytes for u in kinds_map.values())
    total_bytes = stored_bytes + staging_bytes
    quota_ratio = (
        _clamp_ratio(total_bytes / client_quota_bytes)
        if client_quota_bytes > 0
        else None
    )
    custom_folder = storage_paths.client_custom_dir(device_id)
    unified_root = storage_paths.client_root_dir(device_id)
    primary_folder = (
        unified_root
        if unified_root
        else _choose_primary_folder(kinds_map, staging_folder, dictation_root, device_id)
    )

    return ClientStorageDetail(
        device_id=device_id,
        name=name,
        paired_name=paired_name,
        paired_at=paired_at,
        via=via,
        last_seen=last_seen,
        connected=connected,
        busy=busy,
        connections=connections,
        address=address,
        orphaned=orphaned,
        record_owner_ids=owner_ids,
        kinds=kinds_map,
        staging_uploads=staging_uploads,
        staging_bytes=staging_bytes,
        staging_folder=staging_folder,
        exports_bytes=exports_bytes,
        total_records=total_records,
        total_bytes=total_bytes,
        share_ratio=0.0,
        quota_ratio=quota_ratio,
        primary_folder=primary_folder,
        custom_folder=custom_folder,
        uses_custom_folder=bool(custom_folder),
    )


def _resolve_quota_bytes(
    callback,
    state_value,
    fallback_getter,
) -> int:
    if callable(callback):
        try:
            val = int(callback() or 0)
            return max(0, val)
        except Exception:
            logger.debug("Quota callback failed", exc_info=True)
    if state_value is not None:
        try:
            return max(0, int(state_value)) * BYTES_PER_GB
        except (TypeError, ValueError):
            pass
    return max(0, int(fallback_getter() or 0)) * BYTES_PER_GB


def inspect_host_storage(
    service,
    *,
    invite_cache_dir: Optional[str] = None,
    database_path: Optional[str] = None,
) -> HostStorageSnapshot:
    """Capture a complete Qt-free telemetry snapshot of Host Mode and client storage."""
    captured_at = time.time()
    state = service.host_state()
    store = service.record_store()

    dictation_handler = store.kinds.get("dictation")
    meeting_handler = store.kinds.get("meeting")
    walkthrough_handler = store.kinds.get("walkthrough")

    dictation_root = os.path.abspath(
        str(getattr(dictation_handler, "root", None) or storage_paths.recordings_dir())
    )
    meeting_root = os.path.abspath(
        str(getattr(meeting_handler, "root", None) or storage_paths.meetings_dir())
    )
    if walkthrough_handler is not None and getattr(walkthrough_handler, "root", None):
        walkthrough_root = os.path.abspath(str(walkthrough_handler.root))
    else:
        from services.walkthrough.storage import captures_root

        walkthrough_root = os.path.abspath(str(captures_root()))

    host_quota_bytes = _resolve_quota_bytes(
        getattr(store, "_max_total_bytes", None),
        state.get("max_storage_gb"),
        remote_settings.host_max_storage_gb,
    )
    client_quota_bytes = _resolve_quota_bytes(
        getattr(store, "_max_device_bytes", None),
        state.get("max_client_storage_gb"),
        remote_settings.host_max_client_storage_gb,
    )

    live_by_device = _group_live_clients(state.get("clients") or ())

    raw_paired: List[ClientStorageDetail] = []
    all_client_owner_ids: List[str] = []
    seen_owner_ids = set()

    for dev in state.get("devices") or ():
        if not isinstance(dev, dict) or not dev.get("id"):
            continue
        dev_id = str(dev["id"])
        attached = [
            str(oid)
            for oid in (dev.get("record_owner_ids") or ())
            if isinstance(oid, str) and oid
        ]
        owner_ids = tuple(dict.fromkeys([dev_id, *attached]))
        for oid in owner_ids:
            if oid not in seen_owner_ids:
                seen_owner_ids.add(oid)
                all_client_owner_ids.append(oid)

        live = live_by_device.get(dev_id)
        raw_paired.append(
            _build_client_detail(
                device_id=dev_id,
                name=str(dev.get("name") or "Unnamed computer"),
                paired_name=str(dev.get("paired_name") or ""),
                paired_at=str(dev.get("paired_at") or ""),
                via=str(dev.get("via") or "code"),
                last_seen=str(dev.get("last_seen") or ""),
                connected=live is not None,
                busy=bool(live["busy"]) if live is not None else False,
                connections=int(live["connections"]) if live is not None else 0,
                address=str(live["address"]) if live is not None else "",
                orphaned=False,
                owner_ids=owner_ids,
                store=store,
                dictation_root=dictation_root,
                meeting_root=meeting_root,
                walkthrough_root=walkthrough_root,
                client_quota_bytes=client_quota_bytes,
            )
        )

    raw_orphaned: List[ClientStorageDetail] = []
    recoverable = (
        service.recoverable_record_owners()
        if hasattr(service, "recoverable_record_owners")
        else []
    )
    for group in recoverable:
        if not isinstance(group, dict) or not group.get("id"):
            continue
        oid = str(group["id"])
        if oid not in seen_owner_ids:
            seen_owner_ids.add(oid)
            all_client_owner_ids.append(oid)
        raw_orphaned.append(
            _build_client_detail(
                device_id=oid,
                name=str(group.get("name") or "Unnamed computer"),
                paired_name="",
                paired_at="",
                via="",
                last_seen="",
                connected=False,
                busy=False,
                connections=0,
                address="",
                orphaned=True,
                owner_ids=(oid,),
                store=store,
                dictation_root=dictation_root,
                meeting_root=meeting_root,
                walkthrough_root=walkthrough_root,
                client_quota_bytes=client_quota_bytes,
            )
        )

    total_tracked_client_bytes = sum(
        c.total_bytes for c in (*raw_paired, *raw_orphaned)
    )
    clients = tuple(
        replace(
            c,
            share_ratio=(
                _clamp_ratio(c.total_bytes / total_tracked_client_bytes)
                if total_tracked_client_bytes > 0
                else 0.0
            ),
        )
        for c in raw_paired
    )
    orphaned_clients = tuple(
        replace(
            c,
            share_ratio=(
                _clamp_ratio(c.total_bytes / total_tracked_client_bytes)
                if total_tracked_client_bytes > 0
                else 0.0
            ),
        )
        for c in raw_orphaned
    )

    host_save_dir = storage_paths.host_save_directory()

    # ---- Folder accounting (separating client data from host-owned data) ----

    dictation_devices_dir = os.path.join(dictation_root, "devices")
    # Scan all client dictation directories (default recordings/devices + main/custom client folders).
    scanned_dict_dirs: set[str] = set()
    dict_folder_count = 0
    dict_wav_count = 0
    dict_disk_bytes = 0
    if _is_real_dir(dictation_devices_dir):
        try:
            with os.scandir(dictation_devices_dir) as dev_entries:
                for dev_entry in dev_entries:
                    if not dev_entry.is_symlink() and dev_entry.is_dir(follow_symlinks=False):
                        scanned_dict_dirs.add(os.path.normcase(os.path.abspath(dev_entry.path)))
        except OSError:
            pass
    for c in (*clients, *orphaned_clients):
        usage = c.kinds.get("dictation")
        if usage is None:
            continue
        for candidate in (usage.folder, *usage.extra_folders):
            if _is_real_dir(candidate):
                scanned_dict_dirs.add(os.path.normcase(os.path.abspath(candidate)))
    for dpath in scanned_dict_dirs:
        dict_folder_count += 1
        try:
            with os.scandir(dpath) as files:
                for f in files:
                    try:
                        if f.is_symlink() or not f.is_file(follow_symlinks=False):
                            continue
                        size = f.stat(follow_symlinks=False).st_size
                        dict_disk_bytes += size
                        if f.name.lower().endswith(".wav"):
                            dict_wav_count += 1
                    except OSError:
                        continue
        except OSError:
            continue

    remote_dictation_records = sum(
        c.kinds["dictation"].count
        for c in (*clients, *orphaned_clients)
        if "dictation" in c.kinds
    )
    dict_bytes = max(
        dict_disk_bytes,
        sum(
            c.kinds["dictation"].bytes
            for c in (*clients, *orphaned_clients)
            if "dictation" in c.kinds
        ),
    )

    # Client vs. local meeting spools (across shared meeting_root + client save folders).
    client_meeting_ids = set()
    client_spool_dirs = set()
    repo = getattr(meeting_handler, "repository", None) if meeting_handler is not None else None
    if repo is not None and hasattr(repo, "origin_spools"):
        # Also include any meeting owners that might exist beyond paired/recoverable lists.
        extra_meeting_owners = []
        if hasattr(meeting_handler, "owners"):
            try:
                extra_meeting_owners = [
                    str(o["id"]) for o in meeting_handler.owners() if isinstance(o, dict) and o.get("id")
                ]
            except Exception:
                pass
        for oid in dict.fromkeys([*all_client_owner_ids, *extra_meeting_owners]):
            allowed_roots = storage_paths.client_known_meetings_dirs(
                oid, default_meetings_root=meeting_root
            )
            try:
                for mid, raw_spool in repo.origin_spools(oid):
                    client_meeting_ids.add(str(mid))
                    valid_spool = _valid_meeting_spool(
                        meeting_root, raw_spool, extra_roots=allowed_roots
                    )
                    if valid_spool and _is_real_dir(valid_spool):
                        client_spool_dirs.add(valid_spool)
            except Exception:
                logger.debug("Failed reading origin_spools for %s", oid, exc_info=True)

    client_meeting_bytes = sum(_dir_regular_bytes(sp) for sp in client_spool_dirs)
    remote_meeting_records = max(
        len(client_meeting_ids),
        sum(
            c.kinds["meeting"].count
            for c in (*clients, *orphaned_clients)
            if "meeting" in c.kinds
        ),
    )

    local_meeting_spools = 0
    local_meeting_bytes = 0
    if _is_real_dir(meeting_root):
        try:
            with os.scandir(meeting_root) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink() or entry.name.startswith(".deleting-"):
                            continue
                        entry_abs = os.path.abspath(entry.path)
                        if entry_abs in client_spool_dirs:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            local_meeting_spools += 1
                            local_meeting_bytes += _dir_regular_bytes(entry_abs)
                        elif entry.is_file(follow_symlinks=False):
                            local_meeting_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            pass

    walkthrough_devices_dir = os.path.join(walkthrough_root, "devices")
    wt_dev_folders, wt_count, wt_bytes = _scan_walkthrough_devices_folder(
        walkthrough_devices_dir, walkthrough_handler
    )
    tracked_wt_count = sum(
        c.kinds["walkthrough"].count
        for c in (*clients, *orphaned_clients)
        if "walkthrough" in c.kinds
    )
    tracked_wt_bytes = sum(
        c.kinds["walkthrough"].bytes
        for c in (*clients, *orphaned_clients)
        if "walkthrough" in c.kinds
    )
    tracked_wt_folders = len(
        {
            os.path.normcase(os.path.abspath(p))
            for c in (*clients, *orphaned_clients)
            if "walkthrough" in c.kinds
            for p in (c.kinds["walkthrough"].folder, *c.kinds["walkthrough"].extra_folders)
            if _is_real_dir(p)
        }
    )
    wt_dev_folders = max(wt_dev_folders, tracked_wt_folders)
    wt_count = max(wt_count, tracked_wt_count)
    wt_bytes = max(wt_bytes, tracked_wt_bytes)

    staging_count, staging_bytes = store.staged_usage()
    export_count, exports_bytes = store.exports_usage()

    resolved_cache_dir = os.path.abspath(
        str(invite_cache_dir if invite_cache_dir is not None else default_invite_cache_dir())
    )
    installer_count, invite_cache_bytes = _scan_invite_cache(resolved_cache_dir)

    resolved_db_path = _resolve_database_path(
        database_path, dictation_handler, meeting_handler
    )
    db_exists, database_bytes = _database_files_usage(resolved_db_path)

    # Extra custom record kinds beyond dictation/meeting/walkthrough, if any.
    extra_kind_bytes = sum(
        usage.bytes
        for c in (*clients, *orphaned_clients)
        for k, usage in c.kinds.items()
        if k not in ("dictation", "meeting", "walkthrough")
    )
    client_records_bytes = dict_bytes + client_meeting_bytes + wt_bytes + extra_kind_bytes

    local_recordings_bytes = _top_level_regular_bytes(dictation_root)
    local_walkthroughs_bytes = _scan_local_walkthroughs_bytes(walkthrough_root)
    host_own_bytes = (
        local_recordings_bytes
        + local_meeting_bytes
        + local_walkthroughs_bytes
        + database_bytes
    )

    # ---- Disk capacity & fullness ratios ----

    anchor = _existing_anchor(host_save_dir or store.root)
    volume_path = _volume_root(anchor)
    try:
        usage = shutil.disk_usage(anchor)
        total_disk = int(usage.total)
        used_disk = int(usage.used)
        free_disk = int(usage.free)
    except OSError:
        total_disk = 0
        used_disk = 0
        free_disk = 0

    reserve_bytes = FREE_SPACE_MARGIN
    usable_free_bytes = max(0, free_disk - reserve_bytes)
    disk_fullness_ratio = _clamp_ratio(used_disk / total_disk) if total_disk > 0 else 0.0

    active_client_footprint = client_records_bytes + staging_bytes
    host_quota_ratio = (
        _clamp_ratio(active_client_footprint / host_quota_bytes)
        if host_quota_bytes > 0
        else None
    )
    effective_capacity_bytes = (
        host_quota_bytes
        if host_quota_bytes > 0
        else active_client_footprint + usable_free_bytes
    )
    if host_quota_ratio is not None:
        effective_fullness_ratio = host_quota_ratio
    elif effective_capacity_bytes > 0:
        effective_fullness_ratio = _clamp_ratio(
            active_client_footprint / effective_capacity_bytes
        )
    elif total_disk > 0 and usable_free_bytes == 0:
        effective_fullness_ratio = 1.0
    else:
        effective_fullness_ratio = 0.0

    low_space_warning = bool(
        total_disk > 0 and usable_free_bytes < LOW_SPACE_WARNING_BYTES
    )

    disk_info = DiskCapacityInfo(
        volume_path=volume_path,
        total_bytes=total_disk,
        used_bytes=used_disk,
        free_bytes=free_disk,
        reserve_bytes=reserve_bytes,
        usable_free_bytes=usable_free_bytes,
        disk_fullness_ratio=disk_fullness_ratio,
        client_records_bytes=client_records_bytes,
        staging_bytes=staging_bytes,
        exports_bytes=exports_bytes,
        invite_cache_bytes=invite_cache_bytes,
        host_own_bytes=host_own_bytes,
        database_bytes=database_bytes,
        host_quota_bytes=host_quota_bytes,
        host_quota_ratio=host_quota_ratio,
        client_quota_bytes=client_quota_bytes,
        effective_capacity_bytes=effective_capacity_bytes,
        effective_fullness_ratio=effective_fullness_ratio,
        low_space_warning=low_space_warning,
    )

    # ---- Build folder summaries ----

    if dict_folder_count > 0 or dict_wav_count > 0:
        dict_summary = (
            f"{_plural(dict_folder_count, 'client folder')} · "
            f"{_plural(dict_wav_count, 'recording')}"
        )
    else:
        dict_summary = "No client recordings stored"

    if remote_meeting_records > 0:
        meeting_summary = (
            f"{_plural(remote_meeting_records, 'client meeting')} "
            f"({_plural(len(client_spool_dirs), 'spool folder')})"
        )
    else:
        meeting_summary = "No client meetings stored"

    if local_meeting_spools > 0:
        meeting_desc = (
            "Audio spools for client-recorded meetings "
            f"({_plural(local_meeting_spools, 'local host meeting folder')}, "
            f"{format_file_size(local_meeting_bytes)}, excluded)."
        )
    else:
        meeting_desc = (
            "Audio spools for client-recorded meetings kept in the shared meetings directory."
        )

    if wt_dev_folders > 0 or wt_count > 0:
        wt_summary = (
            f"{_plural(wt_dev_folders, 'client folder')} · "
            f"{_plural(wt_count, 'walkthrough')}"
        )
    else:
        wt_summary = "No client walkthroughs stored"

    if staging_count == 0 and export_count == 0:
        staging_summary = "No active staged uploads or exports"
    else:
        parts = []
        if staging_count:
            parts.append(_plural(staging_count, "staged upload"))
        if export_count:
            parts.append(_plural(export_count, "export"))
        staging_summary = " · ".join(parts)

    if installer_count > 0:
        cache_summary = _plural(installer_count, "cached installer")
    elif invite_cache_bytes > 0:
        cache_summary = "Checksum metadata only"
    else:
        cache_summary = "Empty"

    remote_db_records = remote_dictation_records + remote_meeting_records
    if remote_db_records > 0:
        db_summary = (
            f"{_plural(remote_dictation_records, 'remote dictation')} · "
            f"{_plural(remote_meeting_records, 'remote meeting')}"
        )
    else:
        db_summary = "0 remote records in SQLite"

    raw_folders = (
        StoredFolderSummary(
            key="dictation_audio",
            label="Client dictation audio",
            description=(
                "Spoken dictation WAV files stored for paired computers, "
                "isolated from this host's own history retention."
            ),
            path=host_save_dir or dictation_devices_dir,
            exists=_is_real_dir(host_save_dir or dictation_devices_dir),
            bytes=dict_bytes,
            item_count=dict_wav_count,
            item_summary=dict_summary,
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="meeting_spools",
            label="Client meeting recordings",
            description=meeting_desc,
            path=host_save_dir or meeting_root,
            exists=_is_real_dir(host_save_dir or meeting_root),
            bytes=client_meeting_bytes,
            item_count=remote_meeting_records,
            item_summary=meeting_summary,
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="walkthrough_captures",
            label="Client walkthroughs",
            description=(
                "Walkthrough documents and screenshots stored per paired computer."
            ),
            path=host_save_dir or walkthrough_devices_dir,
            exists=_is_real_dir(host_save_dir or walkthrough_devices_dir),
            bytes=wt_bytes,
            item_count=wt_count,
            item_summary=wt_summary,
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="staging_exports",
            label="Upload staging & exports",
            description=(
                "Temporary chunked upload staging and download export snapshots."
            ),
            path=store.root,
            exists=_is_real_dir(store.root),
            bytes=staging_bytes + exports_bytes,
            item_count=staging_count + export_count,
            item_summary=staging_summary,
            share_ratio=0.0,
            cleanable=True,
        ),
        StoredFolderSummary(
            key="invite_cache",
            label="LAN client installer cache",
            description=(
                "SHA-256 verified Client-Only installers cached for LAN onboarding."
            ),
            path=resolved_cache_dir,
            exists=_is_real_dir(resolved_cache_dir),
            bytes=invite_cache_bytes,
            item_count=installer_count,
            item_summary=cache_summary,
            share_ratio=0.0,
            cleanable=True,
        ),
        StoredFolderSummary(
            key="database",
            label="History & meeting database",
            description=(
                "Shared SQLite database holding local and paired-computer history and meeting rows."
            ),
            path=resolved_db_path,
            exists=db_exists,
            bytes=database_bytes,
            item_count=remote_db_records,
            item_summary=db_summary,
            share_ratio=0.0,
            cleanable=False,
        ),
    )

    total_folder_bytes = sum(f.bytes for f in raw_folders)
    folders = tuple(
        replace(
            f,
            share_ratio=(
                _clamp_ratio(f.bytes / total_folder_bytes)
                if total_folder_bytes > 0
                else 0.0
            ),
        )
        for f in raw_folders
    )

    # ---- Host identity, engine, Tailscale & capability flags ----

    ts = state.get("tailscale")
    ts_running = bool(ts is not None and getattr(ts, "running", False))
    tailscale_address = str(getattr(ts, "address", "") or "") if ts_running else ""
    tailscale_name = (
        str(getattr(ts, "name", "") or getattr(ts, "dns_name", "") or "")
        if ts_running
        else ""
    )

    fingerprint = str(state.get("fingerprint") or "")
    if not fingerprint and hasattr(service, "_own_fingerprint"):
        try:
            fingerprint = str(service._own_fingerprint() or "")
        except Exception:
            fingerprint = ""

    engine = state.get("engine")
    if not isinstance(engine, dict) and hasattr(service, "engine_state"):
        try:
            engine = service.engine_state()
        except Exception:
            engine = None
    engine = engine if isinstance(engine, dict) else {}
    engine_label = str(engine.get("label") or engine.get("model") or "")
    engine_device = str(engine.get("device") or "")
    engine_available = bool(engine.get("available"))

    invite_active = False
    if hasattr(service, "invite_state"):
        try:
            inv = service.invite_state()
            invite_active = bool(inv.get("active"))
        except Exception:
            invite_active = False

    capabilities: Dict[str, bool] = {
        "keep_records": bool(state.get("keep_records")),
        "model_management": bool(state.get("model_management")),
        "manage_mcp": bool(state.get("manage_mcp")),
        "tailscale_trust": bool(state.get("tailscale_trust")),
        "text_cleanup": bool(state.get("text_cleanup")),
        "fast_judgments": bool(state.get("fast_judgments")),
        "walkthrough_writeup": bool(state.get("walkthrough_writeup")),
        "meeting_ai": bool(state.get("meeting_ai")),
        "agent_ask": bool(state.get("agent_ask")),
        "invite_active": invite_active,
        "invite_cache": bool(state.get("invite_cache")),
    }

    total_client_records = sum(
        c.total_records for c in (*clients, *orphaned_clients)
    )

    return HostStorageSnapshot(
        captured_at=captured_at,
        sharing_enabled=bool(state.get("enabled")),
        sharing_running=bool(state.get("running")),
        sharing_error=str(state.get("error") or ""),
        host_name=str(state.get("host_name") or ""),
        address=str(state.get("address") or ""),
        address_kind=str(state.get("address_kind") or ""),
        port=int(state.get("port") or 0),
        tailscale_address=tailscale_address,
        tailscale_name=tailscale_name,
        fingerprint=fingerprint,
        engine_label=engine_label,
        engine_device=engine_device,
        engine_available=engine_available,
        capabilities=capabilities,
        paired_count=len(clients),
        connected_count=sum(1 for c in clients if c.connected),
        busy_count=sum(1 for c in clients if c.busy),
        orphaned_count=len(orphaned_clients),
        total_client_records=total_client_records,
        disk=disk_info,
        folders=folders,
        clients=clients,
        orphaned_clients=orphaned_clients,
        host_save_directory=host_save_dir,
    )
