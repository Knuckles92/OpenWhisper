"""Transcription history and retained recording management."""
import logging
import os
import shutil
import threading
import time
from datetime import datetime
from typing import List, Optional, Tuple
from dataclasses import dataclass

from config import config
from services.storage.database import db
from services.cleanup.format_utils import format_file_size, format_timestamp
from services.storage.models import FAILED_RECORDING_KIND, HISTORY_CONTEXT_COLUMNS, history_context
from services.storage.models import TranscriptionHistory as HistoryEntry
from services.settings import (
    resolve_max_saved_recordings,
    resolve_max_saved_recordings_bytes,
    settings_manager,
)

logger = logging.getLogger(__name__)

# Sentinel so callers can pass ``max_recordings=None`` for keep-all.
_UNSET = object()

# A settings change or another recording must not rotate a newly copied WAV
# before its failed History row has committed.
_RECORDINGS_LOCK = threading.RLock()


class RetryStorageFull(Exception):
    """The new recording would displace a protected retry copy."""


def _copy_new_wav(source_path: str, dest_path: str) -> None:
    dest_fd = os.open(dest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(dest_fd, "wb") as destination, open(source_path, "rb") as source:
            shutil.copyfileobj(source, destination, length=1024 * 1024)
            destination.flush()
            os.fsync(destination.fileno())
    except Exception:
        try:
            os.remove(dest_path)
        except FileNotFoundError:
            pass
        raise


#: The two versions of an entry AI cleanup changed (see entry_version).
ORIGINAL_VERSION = "original"
AI_VERSION = "ai"

#: Quick Record names every live dictation, with a profile after " · ".
_DICTATION_SOURCE = "Quick Record"


def kind_of(entry) -> str:
    """dictation, file, command or transform, also for entries saved before kinds."""
    kind = getattr(entry, "entry_kind", None)
    if kind:
        return kind
    source = getattr(entry, "source_name", None) or ""
    return "dictation" if source.startswith(_DICTATION_SOURCE) else "file"


def entry_version(entry) -> str:
    """Which version ``entry.text`` is: ORIGINAL_VERSION, AI_VERSION, or "".

    "" means AI cleanup didn't change the entry, so there is nothing to
    choose between. An entry saved before cleaned_text existed shows the AI
    version until the first choice fills it in.
    """
    raw = getattr(entry, "raw_text", None)
    if not raw:
        return ""
    text = getattr(entry, "text", None) or ""
    if text != raw:
        return AI_VERSION
    cleaned = getattr(entry, "cleaned_text", None)
    return ORIGINAL_VERSION if cleaned is not None and cleaned != raw else ""


def ai_text(entry) -> Optional[str]:
    """The AI's version of an entry AI cleanup changed, whichever is shown."""
    version = entry_version(entry)
    if version == AI_VERSION:
        return entry.text
    if version == ORIGINAL_VERSION:
        return entry.cleaned_text
    return None


def is_local_entry(entry) -> bool:
    """Whether the entry is this computer's own, kept here: only those can change."""
    return (
        getattr(entry, "origin_device_id", None) is None
        and not getattr(entry, "stored_on", None)
    )


def _describe_retention(
    max_recordings: Optional[int], max_bytes: Optional[int]
) -> str:
    limits = []
    if max_recordings is not None:
        limits.append(str(max_recordings))
    if max_bytes is not None:
        limits.append(format_file_size(max_bytes))
    return ", ".join(limits) or "all"


@dataclass
class RecordingInfo:
    """Represents a saved audio recording."""
    filename: str
    timestamp: str
    file_path: str
    size_bytes: int
    sequence: int = 1

    @property
    def formatted_timestamp(self) -> str:
        return format_timestamp(self.timestamp)


class HistoryManager:
    """Manages transcription history and saved recordings."""

    def __init__(
        self,
        recordings_folder: str = None,
        max_recordings: Optional[int] = _UNSET,
        max_bytes: Optional[int] = _UNSET,
    ):
        """Use saved retention when no limit is passed; None disables a limit.

        Passing either limit describes the whole policy, so an omitted one is
        off rather than read from settings.
        """
        self._explicit_recordings_folder: Optional[str] = recordings_folder
        self._usage_lock = threading.Lock()
        self._usage_cache = None
        self._usage_signature = None
        self._usage_checked_at = 0.0
        self._last_recording_name = ("", 0)
        # A copy of the newest dictation saved this session, so it stays the
        # last dictation after a move to the paired host deletes its row.
        self._newest_dictation: Optional[HistoryEntry] = None
        self._newest_lock = threading.Lock()
        if max_recordings is _UNSET and max_bytes is _UNSET:
            settings = settings_manager.load_all_settings()
            self.max_recordings = resolve_max_saved_recordings(settings)
            self.max_bytes = resolve_max_saved_recordings_bytes(settings)
        else:
            self.max_recordings = (
                None if max_recordings is _UNSET else max_recordings
            )
            self.max_bytes = None if max_bytes is _UNSET else max_bytes

        os.makedirs(self.recordings_folder, exist_ok=True)

        logger.info(
            "HistoryManager initialized (recordings: %s, max: %s)",
            self.recordings_folder,
            _describe_retention(self.max_recordings, self.max_bytes),
        )

    @property
    def recordings_folder(self) -> str:
        if self._explicit_recordings_folder is not None:
            return self._explicit_recordings_folder
        from services.storage.storage_paths import recordings_dir

        return recordings_dir()

    @recordings_folder.setter
    def recordings_folder(self, value: Optional[str]) -> None:
        self._explicit_recordings_folder = value
        self._invalidate_recordings_usage()

    def refresh_recordings_folder(self) -> None:
        """Ensure the active recordings folder exists and drop cached usage."""
        folder = self.recordings_folder
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            logger.warning("Could not create recordings folder %s", folder, exc_info=True)
        self._invalidate_recordings_usage()

    def set_retention(
        self,
        max_recordings: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ) -> None:
        """Apply retention limits immediately; None disables that limit."""
        with _RECORDINGS_LOCK:
            self.max_recordings = max_recordings
            self.max_bytes = max_bytes
            logger.info(
                "Recording retention updated (max: %s)",
                _describe_retention(max_recordings, max_bytes),
            )
            self._rotate_recordings()

    def add_entry(
        self,
        text: str,
        model: str,
        source_audio_path: Optional[str] = None,
        transcription_time: Optional[float] = None,
        audio_duration: Optional[float] = None,
        file_size: Optional[int] = None,
        raw_text: Optional[str] = None,
        cleanup_provider: Optional[str] = None,
        cleanup_model: Optional[str] = None,
        source_name: Optional[str] = None,
        ref_prefix: Optional[str] = None,
        record_number: Optional[int] = None,
        **columns,
    ) -> HistoryEntry:
        """Persist a transcription and optionally retain its source audio.

        ``columns`` may carry any of HISTORY_CONTEXT_COLUMNS; other keys are
        dropped, so callers can pass a job's fields without vetting them.
        """
        context = {
            key: value for key, value in columns.items()
            if key in HISTORY_CONTEXT_COLUMNS and value is not None
        }
        ignored = sorted(set(columns) - set(HISTORY_CONTEXT_COLUMNS))
        if ignored:
            logger.debug("Ignored unknown history fields: %s", ", ".join(ignored))
        if raw_text is not None and raw_text != text:
            # Kept beside raw_text so choosing the original never loses the AI's version.
            context.setdefault("cleaned_text", text)
        entry = HistoryEntry.create(
            text=text,
            model=model,
            transcription_time=transcription_time,
            audio_duration=audio_duration,
            file_size=file_size,
            raw_text=raw_text,
            cleanup_provider=cleanup_provider,
            cleanup_model=cleanup_model,
            source_name=source_name,
            ref_prefix=ref_prefix,
            record_number=record_number,
            **context,
        )

        with _RECORDINGS_LOCK:
            if source_audio_path and os.path.exists(source_audio_path):
                try:
                    entry.audio_file = self._save_recording(
                        source_audio_path, for_retry=entry.entry_kind == FAILED_RECORDING_KIND,
                    )
                except RetryStorageFull:
                    if entry.entry_kind == FAILED_RECORDING_KIND:
                        raise
                    # Let the recorder distinguish a policy decision from a
                    # failed write. Only the latter needs journal recovery.
                    entry.audio_retention_limited = True
            assigned = db.add_history_entry(
                entry_id=entry.id,
                text=entry.text,
                timestamp=entry.timestamp,
                model=entry.model,
                audio_file=entry.audio_file,
                transcription_time=entry.transcription_time,
                audio_duration=entry.audio_duration,
                file_size=entry.file_size,
                raw_text=entry.raw_text,
                cleanup_provider=entry.cleanup_provider,
                cleanup_model=entry.cleanup_model,
                source_name=entry.source_name,
                ref_prefix=ref_prefix,
                record_number=record_number,
                **context,
            )
            if isinstance(assigned, tuple) and len(assigned) == 2:
                entry.ref_prefix, entry.record_number = assigned

        logger.info(f"Added history entry: {entry.id[:8]}...")
        if entry.entry_kind == FAILED_RECORDING_KIND:
            return entry  # Keep recovery audio on the computer that recorded it.
        if kind_of(entry) == "dictation":
            # Before record_saved: the move to the host can start right away.
            snapshot = HistoryEntry(**{
                column.key: getattr(entry, column.key) for column in HistoryEntry.__table__.columns
            })
            with self._newest_lock:
                self._newest_dictation = snapshot
        _record_sync().record_saved("dictation", entry.id)
        return entry

    def retry_queue(self) -> List[HistoryEntry]:
        """Pending local failures, independent of History search and pagination."""
        return db.failed_recordings()

    def keep_failed_recording(self, entry_id: str) -> bool:
        """Exclude from bulk retries while keeping manual retry and protection."""
        return db.keep_failed_recording(entry_id)

    def discard_failed_recording(self, entry_id: str) -> bool:
        """Discard only a still-failed local entry after user confirmation."""
        with _RECORDINGS_LOCK:
            entry = db.get_history_entry_by_id(entry_id)
            if not entry or not is_local_entry(entry) or entry.entry_kind != FAILED_RECORDING_KIND:
                return False
            if entry.audio_file and not self._delete_recording_file(entry.audio_file):
                return False
            return db.delete_history_entry(entry.id)

    def failed_recording_for_path(self, audio_path: str) -> Optional[HistoryEntry]:
        filename = os.path.basename(audio_path)
        path = self.get_recording_path(filename)
        absolute = os.path.abspath(audio_path)
        if path and os.path.normcase(os.path.abspath(path)) == os.path.normcase(absolute):
            failed = db.get_failed_recording(filename)
            if failed:
                return failed
        # Switching folders without moving old recordings makes their paths absolute.
        return db.get_failed_recording(absolute)

    def complete_failed_recording(
        self, entry_id: str, *, text: str, model: str, transcription_time: Optional[float],
        raw_text: Optional[str], cleanup_provider: Optional[str], cleanup_model: Optional[str],
        **context,
    ) -> HistoryEntry:
        """Save a retry in place, preserving the recording and its original date."""
        fields = dict(
            history_context(context), text=text, model=model, transcription_time=transcription_time,
            raw_text=raw_text, cleanup_provider=cleanup_provider, cleanup_model=cleanup_model,
            cleaned_text=text if raw_text is not None and raw_text != text else None,
        )
        fields.setdefault("entry_kind", "dictation")
        with _RECORDINGS_LOCK:
            entry = db.complete_failed_recording(entry_id, fields)
        if entry is None:
            raise RuntimeError("The failed recording entry is no longer in History")
        _record_sync().record_saved("dictation", entry.id)
        return entry

    def save_retry_copy(self, source_path: str, dest_path: str) -> None:
        """Export a failed recording outside the managed folder without overwriting a file."""
        from services.storage.storage_paths import is_same_or_inside

        if is_same_or_inside(os.path.realpath(dest_path), os.path.realpath(self.recordings_folder)):
            raise ValueError("Choose a location outside the Recordings folder.")
        _copy_new_wav(source_path, dest_path)

    def _save_recording(self, source_path: str, *, for_retry: bool = False) -> Optional[str]:
        try:
            folder = self.recordings_folder
            os.makedirs(folder, exist_ok=True)
            reserved = self._retry_filenames()
            if self.max_recordings is not None or self.max_bytes is not None:
                protected = self._protected_recordings(reserved)
                # A single oversize successful recording can still use the
                # newest-file exception. A protected failure cannot rotate out,
                # so ask where to save it even when the queue is empty.
                if (for_retry or protected) and (
                    (self.max_recordings is not None and len(protected) >= self.max_recordings)
                    or (self.max_bytes is not None
                        and sum(protected.values()) + os.path.getsize(source_path) > self.max_bytes)
                ):
                    raise RetryStorageFull
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            stem = f"recording_{timestamp}"
            # Rotation can free a lower suffix while we're still in the same second.
            last_stem, last_suffix = self._last_recording_name
            suffix = last_suffix + 1 if stem == last_stem else 1
            while True:
                filename = f"{stem}.wav" if suffix == 1 else f"{stem}-{suffix}.wav"
                # A missing WAV may still be named by a failed row. Reusing
                # it would make Retry transcribe an unrelated recording.
                if os.path.normcase(filename) in reserved:
                    suffix += 1
                    continue
                dest_path = os.path.join(folder, filename)
                try:
                    _copy_new_wav(source_path, dest_path)
                except FileExistsError:
                    suffix += 1
                    continue
                self._last_recording_name = (stem, suffix)
                break

            self._invalidate_recordings_usage()
            logger.info(f"Saved recording: {filename}")

            self._rotate_recordings(newest=filename)

            return filename

        except RetryStorageFull:
            raise
        except Exception as e:
            logger.error(f"Failed to save recording: {e}", exc_info=True)
            return None

    def preserve_recording(self, source_path: str) -> Optional[str]:
        """Retain standalone audio, such as a failed quick transcription."""
        if not source_path or not os.path.isfile(source_path):
            return None
        with _RECORDINGS_LOCK:
            try:
                return self._save_recording(source_path)
            except RetryStorageFull:
                return None

    def _retry_filenames(self) -> set[str]:
        """Current folder only. A user may have left older WAVs in another folder."""
        folder = os.path.normcase(os.path.abspath(self.recordings_folder))
        reserved = set()
        for name in db.protected_recording_files():
            path = os.path.abspath(os.path.join(folder, name))
            if os.path.normcase(os.path.dirname(path)) == folder:
                reserved.add(os.path.normcase(os.path.basename(path)))
        return reserved

    def _protected_recordings(self, reserved: set[str]) -> dict[str, int]:
        protected = {}
        for name in reserved:
            try:
                protected[name] = os.path.getsize(os.path.join(self.recordings_folder, name))
            except FileNotFoundError:
                continue
        return protected

    def retry_storage_exceeds(
        self, max_recordings: Optional[int], max_bytes: Optional[int],
    ) -> bool:
        protected = self._protected_recordings(self._retry_filenames())
        return (
            (max_recordings is not None and len(protected) > max_recordings)
            or (max_bytes is not None and sum(protected.values()) > max_bytes)
        )

    def _rotate_recordings(self, *, newest: Optional[str] = None) -> None:
        """Remove unprotected recordings beyond the count or folder-size limit."""
        if self.max_recordings is None and self.max_bytes is None:
            return

        try:
            expired = self.recordings_over_limit(self.max_recordings, self.max_bytes, newest=newest)
            for rec in expired:
                try:
                    os.remove(rec.file_path)
                    self._invalidate_recordings_usage()
                    logger.info(f"Removed old recording: {rec.filename}")

                    db.clear_history_audio_file(rec.filename)

                except Exception as e:
                    logger.error(f"Failed to remove recording {rec.filename}: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"Failed to rotate recordings: {e}", exc_info=True)

    def recordings_over_limit(
        self,
        max_recordings: Optional[int] = None,
        max_bytes: Optional[int] = None,
        *,
        newest: Optional[str] = None,
        protect_local_retries: bool = True,
    ) -> List[RecordingInfo]:
        """Return the recordings these limits would delete, newest first.

        Rotation deletes exactly this list, so callers can preview a change
        before applying it. Failed dictations reserve space first. With no
        failures the newest recording alone may still exceed the size cap.
        """
        protected = self._protected_recordings(self._retry_filenames()) if protect_local_retries else {}
        recordings = [
            rec for rec in self.get_recordings()
            if os.path.normcase(rec.filename) not in protected
        ]
        if newest:
            # Same-second names and files restored from backups can sort
            # ahead of the WAV whose row is about to be written.
            recordings.sort(key=lambda rec: rec.filename != newest)
        keep = len(recordings)
        if max_recordings is not None:
            keep = min(keep, max(0, max_recordings - len(protected)))
        if max_bytes is not None:
            total = sum(protected.values())
            for index, rec in enumerate(recordings[:keep]):
                total += rec.size_bytes
                if (index > 0 or protected) and total > max_bytes:
                    keep = index
                    break
        return recordings[keep:]

    def get_recordings_usage(self) -> Tuple[int, int]:
        """Return ``(count, total_bytes)`` for saved recordings."""
        with self._usage_lock:
            try:
                stat = os.stat(self.recordings_folder)
                signature = (self.recordings_folder, stat.st_mtime_ns, stat.st_ctime_ns)
            except OSError:
                signature = None
            now = time.monotonic()
            if (self._usage_cache is not None and signature == self._usage_signature
                    and now - self._usage_checked_at < 2.0):
                return self._usage_cache
            count = total_bytes = 0
            try:
                with os.scandir(self.recordings_folder) as entries:
                    for entry in entries:
                        if not entry.name.endswith('.wav'):
                            continue
                        try:
                            if entry.is_file():
                                count += 1
                                total_bytes += entry.stat().st_size
                        except FileNotFoundError:
                            continue  # A concurrent retention pass removed it.
            except FileNotFoundError:
                pass
            self._usage_cache = (count, total_bytes)
            self._usage_signature = signature
            self._usage_checked_at = now
            return self._usage_cache

    def _invalidate_recordings_usage(self) -> None:
        with self._usage_lock:
            self._usage_cache = None

    def get_history(self, limit: Optional[int] = None) -> List[HistoryEntry]:
        """Return history entries newest first."""
        return db.get_history_entries(limit)

    def search_history(
        self,
        query: str,
        limit: Optional[int] = None,
    ) -> List[HistoryEntry]:
        """Return matching history entries newest first, optionally paged."""
        return db.search_history_entries(query, limit)

    def get_recordings(self) -> List[RecordingInfo]:
        """Return saved recordings newest first."""
        recordings = []

        try:
            if not os.path.exists(self.recordings_folder):
                return recordings

            with os.scandir(self.recordings_folder) as entries:
                for entry in entries:
                    if not entry.name.endswith('.wav'):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        stat = entry.stat()
                    except FileNotFoundError:
                        continue

                    filename = entry.name
                    file_path = entry.path

                    # The suffix records save order even when filesystem times tie.
                    stem = filename.removeprefix("recording_").removesuffix(".wav")
                    stamp, _, suffix = stem.partition("-")
                    if not suffix.isdecimal():
                        stamp, suffix = stem, "1"
                    try:
                        timestamp = datetime.strptime(stamp, "%Y%m%d_%H%M%S").isoformat()
                        sequence = int(suffix)
                    except ValueError:
                        timestamp = datetime.fromtimestamp(stat.st_mtime).isoformat()
                        sequence = 1

                    recordings.append(RecordingInfo(
                        filename=filename,
                        timestamp=timestamp,
                        file_path=file_path,
                        size_bytes=stat.st_size,
                        sequence=sequence,
                    ))

            recordings.sort(key=lambda r: (r.timestamp, r.sequence, r.filename), reverse=True)

        except Exception as e:
            logger.error(f"Failed to get recordings: {e}", exc_info=True)

        return recordings

    def get_entry_by_id(self, entry_id: str) -> Optional[HistoryEntry]:
        """Return a history entry by ID, or None."""
        return db.get_history_entry_by_id(entry_id)

    #: How far back last_dictation looks past uploads and rewrites.
    _LAST_DICTATION_SCAN = 50

    def last_dictation(self) -> Optional[HistoryEntry]:
        """This computer's newest live dictation, or None.

        One saved this session counts even after its move to the paired host
        deleted it here; it comes back marked as kept there (``stored_on``),
        so it can be pasted but not changed. Otherwise, while new dictations
        move to the host, what is left here predates the newest ones, so
        nothing is offered rather than an older dictation.
        """
        with self._newest_lock:
            newest = self._newest_dictation
        if newest is not None:
            stored = db.get_history_entry_by_id(newest.id)
            if stored is not None:
                return stored
            newest.stored_on = "the host"
            return newest
        if _dictations_move_to_host():
            return None
        for entry in db.get_history_entries(self._LAST_DICTATION_SCAN, origin=None):
            if kind_of(entry) == "dictation":
                return entry
        return None

    def forget_dictation(self, entry_id: str) -> None:
        """Stop offering a deleted dictation as the last one, wherever it was kept."""
        with self._newest_lock:
            if self._newest_dictation is not None and self._newest_dictation.id == entry_id:
                self._newest_dictation = None

    def use_version(self, entry_id: str, version: str) -> Optional[HistoryEntry]:
        """Make an entry show its original text or the AI's version of it.

        Never swaps fields: raw_text and cleaned_text keep both versions and
        ``text`` becomes the chosen one, so everything that reads ``text``
        (History, search, export, agents) follows the choice. A copy on the
        paired host is sent again.

        Args:
            version: ORIGINAL_VERSION or AI_VERSION.

        Returns:
            The entry as saved now, or None when it isn't this computer's
            own or AI cleanup didn't change it.

        Raises:
            ValueError: For an unknown version.
        """
        if version not in (ORIGINAL_VERSION, AI_VERSION):
            raise ValueError(f"Unknown history entry version: {version!r}")
        entry = db.get_history_entry_by_id(entry_id)
        if entry is None or not is_local_entry(entry):
            return None
        current = entry_version(entry)
        if not current:
            return None
        if current == version:
            return entry
        if version == ORIGINAL_VERSION:
            changes = {"text": entry.raw_text}
            if entry.cleaned_text is None:
                changes["cleaned_text"] = entry.text
        else:
            changes = {"text": entry.cleaned_text}
        updated = db.update_history_entry(entry_id, **changes)
        if updated is None:
            return None
        logger.info("History entry %s... now shows its %s text", entry_id[:8], version)
        _record_sync().record_edited("dictation", entry_id)
        return updated

    def delete_entry(
        self,
        entry_id: str,
        delete_audio_file: bool = False,
        *,
        kept_on_host: bool = False,
    ) -> bool:
        """Delete an entry and optionally its retained audio.

        Args:
            kept_on_host: The paired host keeps the entry now (a finished
                move), so it is still this computer's last dictation.
        """
        if not kept_on_host:
            self.forget_dictation(entry_id)
        entry = db.get_history_entry_by_id(entry_id) if delete_audio_file else None
        result = db.delete_history_entry(entry_id)
        if result:
            if not kept_on_host:
                _forget_replayable_events()
            logger.info(f"Deleted history entry: {entry_id[:8]}...")
            if entry and entry.audio_file:
                self._delete_recording_file(entry.audio_file)
            _record_sync().record_deleted("dictation", entry_id)
        return result

    def _delete_recording_file(self, filename: str) -> bool:
        """Delete a saved recording and clear any remaining database references."""
        audio_path = self.get_recording_path(filename)
        if not audio_path:
            db.clear_history_audio_file(filename)
            logger.info("Saved recording already absent: %s", filename)
            return True

        try:
            os.remove(audio_path)
            self._invalidate_recordings_usage()
        except OSError as exc:
            logger.error("Failed to delete saved recording %s: %s", filename, exc)
            return False

        db.clear_history_audio_file(filename)
        logger.info("Deleted saved recording: %s", filename)
        return True

    def _forget_all_dictations(self) -> None:
        with self._newest_lock:
            self._newest_dictation = None

    def clear_history(self) -> None:
        """Clear all history entries (keeps recordings), here and on the host."""
        self._forget_all_dictations()
        db.clear_history()
        _forget_replayable_events()
        _record_sync().cleared("dictation")
        logger.info("History cleared")

    def clear_history_and_recordings(self) -> None:
        """Clear all history entries and delete saved recordings from disk."""
        for rec in self.get_recordings():
            try:
                os.remove(rec.file_path)
            except OSError as e:
                logger.error(f"Failed to remove recording {rec.filename}: {e}")
        self._invalidate_recordings_usage()
        self._forget_all_dictations()
        db.clear_history()
        _forget_replayable_events()
        _record_sync().cleared("dictation")
        logger.info("History and recordings cleared")

    def get_recording_path(self, filename: str) -> Optional[str]:
        """Return the recording path if it exists."""
        if not filename:
            return None

        if os.path.isabs(filename):
            if not os.path.islink(filename) and os.path.isfile(filename):
                return filename
            return None

        parts = filename.replace("\\", "/").split("/")
        file_path = os.path.join(self.recordings_folder, *parts)
        if os.path.exists(file_path):
            return file_path
        if self._explicit_recordings_folder is None:
            fallback = os.path.join(config.RECORDINGS_FOLDER, *parts)
            if os.path.exists(fallback):
                return fallback
        return None


def remote_history_entry(item: dict) -> HistoryEntry:
    """A host-kept entry (from ``RecordSync.list_remote``) in the shape History renders.

    A transient row, never added to this computer's database. ``stored_on``
    names the host; ``remote_audio`` says whether it kept the recording.
    """
    from services.remote_records.kinds import ENTRY_EXT_FIELDS

    fields = {name: item.get(name) for name in (
        "id", "text", "raw_text", "timestamp", "model", "transcription_time",
        "audio_duration", "file_size", "cleanup_provider", "cleanup_model", "source_name", "title",
    )}
    for name in ENTRY_EXT_FIELDS:
        # From a newer or older host alike: only text is shown.
        value = item.get(name)
        fields[name] = value if isinstance(value, str) else None
    entry = HistoryEntry(**fields)
    entry.stored_on = str(item.get("stored_on") or "the host")
    entry.remote_audio = bool(item.get("has_audio"))
    return entry


def _forget_replayable_events() -> None:
    """Drop the live events' replay buffer, which holds dictated text.

    A deleted entry's words must not come back to a stream that reconnects.
    """
    from services.automation import events

    events.clear()


def _record_sync():
    """The outbox that copies records to a paired host (services/remote_records)."""
    from services.remote_records.sync import record_sync

    return record_sync


def _dictations_move_to_host() -> bool:
    """Whether a dictation saved here now moves to the paired host after saving."""
    from services.remote_asr import settings as remote_settings

    try:
        return (
            remote_settings.records_location() == "host"
            and remote_settings.load_client_pairing() is not None
        )
    except Exception:
        logger.warning("Could not read where records are kept", exc_info=True)
        return False


class _LazyHistoryManager:
    def __init__(self) -> None:
        self._instance: Optional[HistoryManager] = None
        self._lock = threading.Lock()

    def _get_instance(self) -> HistoryManager:
        if self._instance is None:
            with self._lock:
                if self._instance is None:
                    self._instance = HistoryManager()
        return self._instance

    def __getattr__(self, name: str):
        return getattr(self._get_instance(), name)

history_manager = _LazyHistoryManager()
