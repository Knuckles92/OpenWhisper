"""Keep paired computers' records on this computer.

A record arrives as files over the remote engine connection
(``records_begin``/``records_put``/``records_commit``, see
services/remote_asr/protocol.py). Each device stages its uploads in its own
folder, every file is checked against the size and SHA-256 the client
declared, and only a complete record is imported, by the handler for its
kind, into this computer's own history or meetings with the device as its
origin. From then on it shows up here like any other. That device, or a new
pairing explicitly assigned by the host owner, can access it again.

Nothing a client sends becomes a path without passing ``safe_name``, and
record ids are checked the same way, so a device can't write outside its
staging folder or reach another device's records.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from typing import Callable, Dict, Optional, Protocol
from weakref import WeakValueDictionary

from services.cleanup.format_utils import format_file_size
from services.remote_asr.protocol import RECORD_CHUNK_BYTES

logger = logging.getLogger(__name__)

RECORD_KINDS = ("dictation", "meeting", "walkthrough")
MANIFEST = "record.json"
_RECORD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DEVICE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_NAME_DEPTH = 4
MAX_RECORD_FILES = 50_000
#: One record at most; a long meeting's audio is a few GB.
MAX_RECORD_BYTES = 64 * 1024 ** 3
#: record.json is read into memory, so it gets a tighter bound.
MAX_MANIFEST_BYTES = 256 * 1024 * 1024
#: Free space an upload must leave on this computer's disk.
FREE_SPACE_MARGIN = 1024 ** 3
#: An export made for ``records_fetch`` is dropped after this long unused.
EXPORT_TTL_S = 15 * 60
#: An upload nobody has touched for this long was abandoned (the record was
#: deleted, or the computer was unpaired); its staged files are dropped.
STAGING_TTL_S = 7 * 24 * 3600
MAX_LIST = 500
#: Records listed when the request doesn't say how many.
DEFAULT_LIST = 100
#: Operations on one record that may find it under another owner this
#: device was granted.
_OWNED_RECORD_OPS = (
    "records_stat", "records_commit", "records_open", "records_fetch", "records_delete",
)


class RecordKind(Protocol):
    """How one kind of record is stored here (services/remote_records/kinds.py).

    Every method is per device. ``export`` writes record.json into
    ``dest_dir`` and returns the record's other files as ``{name: path}``,
    which are served from where they are rather than copied.
    """

    def import_record(self, record_id: str, files_dir: str, record: dict, device: dict) -> dict: ...

    def list(self, device_id: str, query: str, limit: int) -> list: ...

    def export(self, device_id: str, record_id: str, dest_dir: str) -> Dict[str, str]: ...

    def stored_files(self, device_id: str, record_id: str) -> Dict[str, int]: ...

    def delete(self, device_id: str, record_id: str) -> bool: ...

    def delete_all(self, device_id: str) -> int: ...

    def rename_owner(self, device_id: str, name: str) -> int: ...

    def summary(self, device_id: str) -> dict: ...

    def owners(self) -> list: ...

    def owns(self, device_id: str, record_id: str) -> bool: ...


def safe_name(name) -> str:
    """A client-supplied file name as a relative path, or ValueError.

    Forward slashes only, at most ``MAX_NAME_DEPTH`` levels, and each part
    starts with a letter or digit, so ``..``, dot files, drive letters and
    absolute paths can't be expressed.
    """
    if not isinstance(name, str) or not name or len(name) > 400:
        raise ValueError("Invalid file name in record.")
    parts = name.split("/")
    if len(parts) > MAX_NAME_DEPTH or not all(_SEGMENT.match(part) for part in parts):
        raise ValueError(f"Invalid file name in record: {name[:80]!r}")
    return "/".join(parts)


def safe_record_id(record_id) -> str:
    if not isinstance(record_id, str) or not _RECORD_ID.match(record_id):
        raise ValueError("Invalid record id.")
    return record_id


def safe_kind(kind) -> str:
    if kind not in RECORD_KINDS:
        raise ValueError("Unknown kind of record.")
    return kind


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _int(value, lo: int, hi: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"Invalid {what}.")
    return value


def _list_limit(value) -> int:
    """``records_list``'s limit: DEFAULT_LIST unless a whole number, then 1 to MAX_LIST."""
    if not isinstance(value, int) or isinstance(value, bool):
        value = DEFAULT_LIST
    return max(1, min(value, MAX_LIST))


def _newest_first_key(item: dict) -> str:
    return item.get("timestamp") or item.get("started_at") or ""


def _staged_path(upload_dir: str, name: str) -> str:
    return os.path.join(upload_dir, "files", *name.split("/"))


def _size_or_zero(path: str) -> int:
    return os.path.getsize(path) if os.path.isfile(path) else 0


def _chunk_fields(header: dict, payload: bytes) -> tuple:
    """A ``records_put`` header's name, size, sha256 and offset, or ValueError."""
    name = safe_name(header.get("name"))
    size = _int(header.get("size"), 0, MAX_RECORD_BYTES, "file size")
    sha = header.get("sha256")
    if not isinstance(sha, str) or not _SHA256.match(sha):
        raise ValueError("Invalid file hash.")
    offset = _int(header.get("offset"), 0, MAX_RECORD_BYTES, "offset")
    if len(payload) > RECORD_CHUNK_BYTES:
        raise ValueError("Record chunk is too large.")
    if name == MANIFEST and size > MAX_MANIFEST_BYTES:
        raise ValueError("record.json is too large.")
    return name, size, sha, offset


def _append_chunk(path: str, payload: bytes, have: int, size: int) -> int:
    """Append ``payload`` to the ``have`` bytes at ``path``; how many it holds now."""
    with open(path, "ab") as handle:
        handle.write(payload)
        if have + len(payload) >= size:
            # Once per file: a chunk torn by a crash fails the hash
            # below and the file is sent again.
            handle.flush()
            os.fsync(handle.fileno())
    return have + len(payload)


def _dir_regular_bytes(path: str) -> int:
    """Total bytes of regular non-symlink files under ``path`` without following symlinks."""
    if os.path.islink(path) or not os.path.isdir(path):
        return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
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


class HostRecordStore:
    """Staging, verification and the ``records_*`` operations for this host.

    ``root`` holds ``staging/<device>/<kind>-<id>/`` for uploads under way
    and ``exports/<device>/<kind>-<id>/`` for records being fetched back.
    The records themselves live wherever each kind keeps its own.
    """

    def __init__(
        self,
        root: str,
        kinds: Dict[str, RecordKind],
        *,
        max_total_bytes: Optional[Callable[[], int]] = None,
        max_device_bytes: Optional[Callable[[], int]] = None,
        device_owners: Optional[Callable[[str], list]] = None,
    ):
        self.root = os.path.abspath(root)
        self.kinds = dict(kinds)
        self._max_total_bytes = max_total_bytes
        self._max_device_bytes = max_device_bytes
        self._device_owners = device_owners
        # One lock per upload keeps a resumed upload on a second connection
        # from interleaving with the first. Callers holding or waiting on a
        # lock keep it alive; a finished record's lock goes away with them.
        self._locks: WeakValueDictionary = WeakValueDictionary()
        self._locks_guard = threading.Lock()

    # ---- paths ----

    def _device_dir(self, area: str, device_id: str) -> str:
        if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
            raise ValueError("Unknown device.")
        return os.path.join(self.root, area, device_id)

    def _upload_dir(self, area: str, device_id: str, kind: str, record_id: str) -> str:
        return os.path.join(self._device_dir(area, device_id), f"{kind}-{record_id}")

    def _lock(self, *key) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    # ---- dispatch ----

    def _kind(self, raw_kind) -> tuple[str, RecordKind]:
        kind = safe_kind(raw_kind)
        handler = self.kinds.get(kind)
        if handler is None:
            raise ValueError("Unknown kind of record.")
        return kind, handler

    def handle(self, op: str, header: dict, payload: bytes, device: dict) -> dict:
        device_id = device.get("id")
        # Only the host service supplies these grants, after the host owner
        # assigns an unpaired computer's records to a fresh pairing.
        owners = list(dict.fromkeys([device_id, *device.get("record_owner_ids", [])]))
        for owner in owners:
            self._device_dir("staging", owner)
        if op == "records_list":
            return self._list_records(header, owners)
        if op == "records_clear":
            _kind, handler = self._kind(header.get("kind"))
            return {"deleted": sum(handler.delete_all(owner) for owner in owners)}
        kind, _handler = self._kind(header.get("kind"))
        record_id = safe_record_id(header.get("record_id"))
        owner_id = device_id
        if len(owners) > 1 and op in _OWNED_RECORD_OPS:
            owner_id = self._owner_of(kind, record_id, owners, default=device_id)
        return self._record_op(op, kind, record_id, header, payload, device, owner_id)

    def _list_records(self, header: dict, owners: list) -> dict:
        _kind, handler = self._kind(header.get("kind"))
        query = header.get("query") if isinstance(header.get("query"), str) else ""
        limit = _list_limit(header.get("limit", DEFAULT_LIST))
        records = [item for owner in owners
                   for item in handler.list(owner, query[:200], limit)]
        records.sort(key=_newest_first_key, reverse=True)
        return {"records": records[:limit]}

    def _owner_of(self, kind: str, record_id: str, owners: list, *, default: str) -> str:
        """The first of ``owners`` holding the record, else ``default``."""
        return next((owner for owner in owners if self.kinds[kind].owns(owner, record_id)), default)

    def _record_op(self, op: str, kind: str, record_id: str, header: dict, payload: bytes,
                   device: dict, owner_id: str) -> dict:
        device_id = device.get("id")
        if op == "records_stat":
            # What an earlier copy of this record left here, so a sender can
            # skip files that haven't changed (a meeting's audio, after an edit).
            return {"stored": self.kinds[kind].stored_files(owner_id, record_id)}
        if op == "records_begin":
            return self.begin(device_id, kind, record_id, header)
        if op == "records_put":
            return self.put(device_id, kind, record_id, header, payload)
        if op == "records_commit":
            return self.commit(device, kind, record_id, owner_id=owner_id)
        if op == "records_abort":
            self.abort(device_id, kind, record_id)
            return {}
        if op == "records_open":
            return self.open(owner_id, kind, record_id)
        if op == "records_fetch":
            return self.fetch(owner_id, kind, record_id, header)
        if op == "records_delete":
            deleted = self.kinds[kind].delete(owner_id, record_id)
            shutil.rmtree(self._upload_dir("exports", owner_id, kind, record_id), ignore_errors=True)
            return {"deleted": bool(deleted)}
        raise ValueError(f"Unknown operation: {op!r}")

    def delete_device(self, device_id: str) -> int:
        """Delete everything a device stored here, for when it's removed."""
        removed = 0
        for kind, handler in self.kinds.items():
            removed += handler.delete_all(device_id)
        for area in ("staging", "exports"):
            shutil.rmtree(self._device_dir(area, device_id), ignore_errors=True)
        return removed

    def rename_device(self, device_id: str, name: str) -> int:
        """Badge what a device stored here with its new name; how many records changed."""
        renamed = 0
        for kind, handler in self.kinds.items():
            try:
                renamed += handler.rename_owner(device_id, name)
            except Exception:
                logger.warning("Could not rename a device's %s records", kind, exc_info=True)
        return renamed

    def summary(self, device_id: str) -> dict:
        """What ``device_id`` has stored here, per kind: count and bytes."""
        result = {}
        for kind, handler in self.kinds.items():
            try:
                result[kind] = handler.summary(device_id)
            except Exception:
                logger.warning("Could not summarize %s records for a device", kind, exc_info=True)
        return result

    def _area_usage(
        self,
        area: str,
        device_id: Optional[str] = None,
        *,
        exclude_dir: Optional[str] = None,
    ) -> tuple[int, int]:
        base = os.path.join(self.root, area)
        if os.path.islink(base) or not os.path.isdir(base):
            return 0, 0
        excluded = os.path.abspath(exclude_dir) if exclude_dir else None
        if device_id is not None:
            if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
                return 0, 0
            device_dirs = [os.path.join(base, device_id)]
        else:
            try:
                with os.scandir(base) as entries:
                    device_dirs = [
                        entry.path
                        for entry in entries
                        if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
                    ]
            except OSError:
                return 0, 0

        item_count = 0
        total_bytes = 0
        for dev_dir in device_dirs:
            if os.path.islink(dev_dir) or not os.path.isdir(dev_dir):
                continue
            try:
                with os.scandir(dev_dir) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            entry_abs = os.path.abspath(entry.path)
                            if excluded is not None and entry_abs == excluded:
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                item_count += 1
                                total_bytes += _dir_regular_bytes(entry_abs)
                            elif entry.is_file(follow_symlinks=False):
                                total_bytes += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        return item_count, total_bytes

    def staged_usage(
        self,
        device_id: Optional[str] = None,
        *,
        exclude_dir: Optional[str] = None,
    ) -> tuple[int, int]:
        """Return ``(upload_count, total_bytes)`` under ``staging/``."""
        return self._area_usage("staging", device_id, exclude_dir=exclude_dir)

    def exports_usage(self, device_id: Optional[str] = None) -> tuple[int, int]:
        """Return ``(export_count, total_bytes)`` under ``exports/``."""
        return self._area_usage("exports", device_id)

    def device_stored_bytes(self, device_id: str) -> int:
        """Total stored bytes across all kinds and attached record owners for ``device_id``."""
        raw_owners = (
            self._device_owners(device_id)
            if self._device_owners is not None
            else [device_id]
        )
        owners = list(dict.fromkeys(raw_owners or [device_id]))
        total = 0
        for owner in owners:
            for item in self.summary(owner).values():
                total += int(item.get("bytes") or 0)
        return total

    def all_stored_bytes(self) -> int:
        """Total stored bytes across all distinct owners and record kinds."""
        owner_ids = set()
        for kind, handler in self.kinds.items():
            try:
                for owner in handler.owners():
                    oid = owner.get("id") if isinstance(owner, dict) else None
                    if isinstance(oid, str) and oid:
                        owner_ids.add(oid)
            except Exception:
                logger.warning("Could not list %s record owners", kind, exc_info=True)
        total = 0
        for owner_id in owner_ids:
            for item in self.summary(owner_id).values():
                total += int(item.get("bytes") or 0)
        return total

    def clean_temporary(
        self,
        *,
        max_staging_age_s: float = 0.0,
        max_export_age_s: float = 0.0,
    ) -> dict:
        """Remove staged upload and export directories older than the given age."""
        removed_dirs = 0
        freed_bytes = 0
        now = time.time()
        for area, max_age_s in (
            ("staging", float(max_staging_age_s)),
            ("exports", float(max_export_age_s)),
        ):
            base = os.path.join(self.root, area)
            if os.path.islink(base) or not os.path.isdir(base):
                continue
            cutoff = now - max_age_s
            try:
                with os.scandir(base) as dev_entries:
                    device_dirs = [
                        entry.path
                        for entry in dev_entries
                        if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
                    ]
            except OSError:
                continue
            for dev_dir in device_dirs:
                if os.path.islink(dev_dir) or not os.path.isdir(dev_dir):
                    continue
                try:
                    with os.scandir(dev_dir) as sub_entries:
                        subdirs = [
                            entry
                            for entry in sub_entries
                            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
                        ]
                except OSError:
                    continue
                for sub in subdirs:
                    try:
                        if max_age_s > 0.0 and sub.stat(follow_symlinks=False).st_mtime >= cutoff:
                            continue
                        dir_bytes = _dir_regular_bytes(sub.path)
                        shutil.rmtree(sub.path, ignore_errors=True)
                        if not os.path.exists(sub.path):
                            removed_dirs += 1
                            freed_bytes += dir_bytes
                    except OSError:
                        continue
                try:
                    with os.scandir(dev_dir) as remaining:
                        is_empty = next(remaining, None) is None
                    if is_empty:
                        os.rmdir(dev_dir)
                except OSError:
                    pass
        return {"removed_dirs": removed_dirs, "freed_bytes": freed_bytes}

    # ---- uploads ----

    def _manifest_path(self, upload_dir: str) -> str:
        return os.path.join(upload_dir, "upload.json")

    def _read_manifest(self, upload_dir: str) -> Optional[dict]:
        try:
            with open(self._manifest_path(upload_dir), "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            return manifest if isinstance(manifest, dict) else None
        except (OSError, ValueError):
            return None

    def _write_manifest(self, upload_dir: str, manifest: dict) -> None:
        path = self._manifest_path(upload_dir)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        os.replace(tmp, path)

    def begin(self, device_id: str, kind: str, record_id: str, header: dict) -> dict:
        files = _int(header.get("files"), 1, MAX_RECORD_FILES, "file count")
        total = _int(header.get("bytes"), 0, MAX_RECORD_BYTES, "record size")
        upload_dir = self._upload_dir("staging", device_id, kind, record_id)
        self._prune("staging", STAGING_TTL_S, keep=upload_dir)
        with self._lock(device_id, kind, record_id):
            manifest = self._read_manifest(upload_dir)
            reusable = (
                manifest is not None
                and manifest.get("files") == files
                and manifest.get("bytes") == total
            )
            received = {}
            if reusable:
                for name in manifest["declared"]:
                    received[name] = _size_or_zero(_staged_path(upload_dir, name))
            still_needed = total - sum(received.values())
            os.makedirs(self.root, exist_ok=True)
            free = shutil.disk_usage(self.root).free
            if still_needed + FREE_SPACE_MARGIN > free:
                raise RuntimeError(
                    "Not enough free space on the host to keep this record "
                    f"({still_needed // (1024 ** 2)} MB needed)."
                )
            try:
                from services.storage.storage_paths import client_root_dir

                dest_root = client_root_dir(device_id)
                if dest_root:
                    os.makedirs(dest_root, exist_ok=True)
                    dest_free = shutil.disk_usage(dest_root).free
                    if still_needed + FREE_SPACE_MARGIN > dest_free:
                        raise RuntimeError(
                            "Not enough free space in the client's save folder to keep this record "
                            f"({still_needed // (1024 ** 2)} MB needed)."
                        )
            except RuntimeError:
                raise
            except Exception:
                logger.debug("Could not check client save folder free space", exc_info=True)
            if still_needed > 0:
                device_limit = (
                    int(self._max_device_bytes() or 0)
                    if self._max_device_bytes is not None
                    else 0
                )
                if device_limit > 0:
                    current_device = (
                        self.device_stored_bytes(device_id)
                        + self.staged_usage(device_id, exclude_dir=upload_dir)[1]
                        + sum(received.values())
                    )
                    if current_device + still_needed > device_limit:
                        raise RuntimeError(
                            "This computer has reached its storage limit on the host "
                            f"({format_file_size(current_device)} of "
                            f"{format_file_size(device_limit)} used)."
                        )
                total_limit = (
                    int(self._max_total_bytes() or 0)
                    if self._max_total_bytes is not None
                    else 0
                )
                if total_limit > 0:
                    current_total = (
                        self.all_stored_bytes()
                        + self.staged_usage(exclude_dir=upload_dir)[1]
                        + sum(received.values())
                    )
                    if current_total + still_needed > total_limit:
                        raise RuntimeError(
                            "The host's client storage limit is full "
                            f"({format_file_size(current_total)} of "
                            f"{format_file_size(total_limit)} used)."
                        )
            if not reusable:
                # A different record under the same id (it was edited since):
                # what was staged for the old one is useless.
                shutil.rmtree(upload_dir, ignore_errors=True)
                os.makedirs(os.path.join(upload_dir, "files"), exist_ok=True)
                manifest = {"kind": kind, "record_id": record_id, "files": files,
                            "bytes": total, "declared": {}, "done": [],
                            "started": time.time()}
                self._write_manifest(upload_dir, manifest)
            return {"received": received, "done": list(manifest["done"])}

    def put(self, device_id: str, kind: str, record_id: str, header: dict, payload: bytes) -> dict:
        name, size, sha, offset = _chunk_fields(header, payload)
        upload_dir = self._upload_dir("staging", device_id, kind, record_id)
        with self._lock(device_id, kind, record_id):
            manifest = self._read_manifest(upload_dir)
            if manifest is None:
                raise LookupError("Start the upload again.")
            self._declare_file(upload_dir, manifest, name, size, sha)
            path = _staged_path(upload_dir, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            have = _size_or_zero(path)
            if name in manifest["done"]:
                return {"received": size, "done": True}
            if offset != have:
                # The client resumes from what's here; tell it where that is.
                return {"received": have, "done": False, "resume": True}
            if have + len(payload) > size:
                raise ValueError(f"{name} is longer than declared.")
            have = _append_chunk(path, payload, have, size)
            os.utime(upload_dir)
            if have < size:
                return {"received": have, "done": False}
            if file_sha256(path) != sha:
                os.remove(path)
                raise ValueError(f"{name} arrived damaged; it will be sent again.")
            manifest["done"].append(name)
            self._write_manifest(upload_dir, manifest)
            return {"received": have, "done": True}

    def _declare_file(self, upload_dir: str, manifest: dict, name: str, size: int, sha: str) -> None:
        """Add ``name`` to the upload's files, or check it matches what was declared."""
        declared = manifest["declared"]
        if name in declared:
            if declared[name] != {"size": size, "sha256": sha}:
                raise ValueError(f"{name} changed during the upload; start again.")
            return
        if len(declared) >= manifest["files"]:
            raise ValueError("More files than the record declared.")
        if sum(item["size"] for item in declared.values()) + size > manifest["bytes"]:
            raise ValueError("Files larger than the record declared.")
        declared[name] = {"size": size, "sha256": sha}
        self._write_manifest(upload_dir, manifest)

    def commit(self, device: dict, kind: str, record_id: str, *, owner_id=None) -> dict:
        device_id = device.get("id")
        upload_dir = self._upload_dir("staging", device_id, kind, record_id)
        with self._lock(device_id, kind, record_id):
            manifest = self._read_manifest(upload_dir)
            if manifest is None:
                raise LookupError("Nothing was uploaded for this record.")
            done = set(manifest["done"])
            if len(done) != manifest["files"] or set(manifest["declared"]) != done:
                raise ValueError("The record's upload isn't complete.")
            if sum(item["size"] for item in manifest["declared"].values()) != manifest["bytes"]:
                raise ValueError("The record's size doesn't match what was declared.")
            if MANIFEST not in done:
                raise ValueError("The record has no record.json.")
            files_dir = os.path.join(upload_dir, "files")
            try:
                with open(os.path.join(files_dir, MANIFEST), "r", encoding="utf-8") as handle:
                    record = json.load(handle)
            except (OSError, ValueError) as exc:
                raise ValueError("The record's record.json can't be read.") from exc
            if not isinstance(record, dict) or record.get("kind") != kind:
                raise ValueError("The record's record.json is for another kind of record.")
            owner = dict(device, id=owner_id or device_id)
            result = self.kinds[kind].import_record(record_id, files_dir, record, owner)
            shutil.rmtree(upload_dir, ignore_errors=True)
            logger.info("Stored %s record %s for paired computer %s",
                        kind, record_id, device.get("name"))
            return {"stored": True, **(result or {})}

    def abort(self, device_id: str, kind: str, record_id: str) -> None:
        with self._lock(device_id, kind, record_id):
            shutil.rmtree(self._upload_dir("staging", device_id, kind, record_id), ignore_errors=True)

    # ---- reading back ----

    def _prune(self, area: str, ttl_s: float, keep: str = "") -> None:
        """Drop ``area``'s per-record folders untouched for ``ttl_s``."""
        base = os.path.join(self.root, area)
        cutoff = time.time() - ttl_s
        try:
            devices = os.listdir(base)
        except OSError:
            return
        for device in devices:
            device_dir = os.path.join(base, device)
            try:
                entries = os.listdir(device_dir)
            except OSError:
                continue
            for entry in entries:
                path = os.path.join(device_dir, entry)
                try:
                    if path != keep and os.path.getmtime(path) < cutoff:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass

    def open(self, device_id: str, kind: str, record_id: str) -> dict:
        """Snapshot a record's record.json for fetching and list its files.

        The audio is served from where it is kept, through the index
        written here, so bringing back a long meeting copies nothing first.
        """
        self._prune("exports", EXPORT_TTL_S)
        export_dir = self._upload_dir("exports", device_id, kind, record_id)
        with self._lock("export", device_id, kind, record_id):
            shutil.rmtree(export_dir, ignore_errors=True)
            os.makedirs(export_dir, exist_ok=True)
            try:
                paths = dict(self.kinds[kind].export(device_id, record_id, export_dir))
                paths[MANIFEST] = os.path.join(export_dir, MANIFEST)
                with open(os.path.join(export_dir, "index.json"), "w", encoding="utf-8") as handle:
                    json.dump(paths, handle)
            except BaseException:
                shutil.rmtree(export_dir, ignore_errors=True)
                raise
            files = [{"name": name, "size": os.path.getsize(path)} for name, path in paths.items()]
            files.sort(key=lambda item: (item["name"] != MANIFEST, item["name"]))
            return {"files": files, "bytes": sum(item["size"] for item in files)}

    def fetch(self, device_id: str, kind: str, record_id: str, header: dict) -> dict:
        name = safe_name(header.get("name"))
        offset = _int(header.get("offset"), 0, MAX_RECORD_BYTES, "offset")
        export_dir = self._upload_dir("exports", device_id, kind, record_id)
        try:
            with open(os.path.join(export_dir, "index.json"), "r", encoding="utf-8") as handle:
                paths = json.load(handle)
        except (OSError, ValueError):
            raise LookupError("Open the record again; its export has expired.") from None
        path = paths.get(name) if isinstance(paths, dict) else None
        if not isinstance(path, str) or not os.path.isfile(path):
            raise LookupError(f"{name} isn't part of this record anymore.")
        os.utime(export_dir)
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(RECORD_CHUNK_BYTES)
        return {
            "data": base64.b64encode(data).decode("ascii"),
            "offset": offset,
            "size": size,
            "eof": offset + len(data) >= size,
        }
