"""Bounded capture writer and recovery of interrupted Quick Record sessions.

The audio callback only enqueues owned PCM bytes. Filesystem work and periodic
durability checkpoints belong to the writer. A session stays recoverable until
its consumer explicitly acknowledges persistence, or the user cancels it.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import queue
import re
import threading
import time
import uuid
import wave
from datetime import datetime

logger = logging.getLogger(__name__)
QUEUE_BLOCKS = 512
CHECKPOINT_SECONDS = 1.0
# Final drain + fsync deadline; Windows FlushFileBuffers can stall for several
# seconds under busy disk I/O or antivirus scanning.
FINISH_TIMEOUT = 10.0
COPY_BYTES = 1024 * 1024
# How long the writer waits for a block before it looks for a discard.
POLL_SECONDS = 0.05
# Queued by finish(), so a writer waiting for the next block stops at once.
# Waiting out the poll instead held every dictation's save back 29 ms at the
# median and up to 56 ms (November 2026, 25 stops of a 10 s recording).
_WAKE = object()
# Sample formats a recovered session may claim; anything else is not ours.
_MIN_RECOVERY_RATE = 8000
_MAX_RECOVERY_RATE = 384000
_RECOVERY_CHANNELS = (1, 2)
_RECOVERY_SAMPLE_WIDTHS = (1, 2, 3, 4)


def recovery_directory(output_file: str) -> Path:
    output = Path(output_file).resolve()
    return output.parent / ('.' + output.stem + '-recovery')


class _Lease:
    """An OS lock, released even after a hard kill; no stale PID heuristics."""

    def __init__(self, path: Path):
        self.handle = open(path, 'a+b')
        try:
            self.handle.seek(0)
            if not self.handle.read(1):
                self.handle.write(b'0')
                self.handle.flush()
            self.handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            self.handle.close()
            raise

    def close(self):
        self.handle.close()


class RecordingJournal:
    def __init__(self, output_file, rate, channels, sample_width, on_error, *,
                 queue_blocks=QUEUE_BLOCKS, initial_wav=None):
        self.directory = recovery_directory(output_file) / uuid.uuid4().hex
        self.directory.mkdir(parents=True, mode=0o700)
        self._lease = _Lease(self.directory / 'active.lock')
        self.path = self.directory / 'audio.pcm'
        self.frame_bytes = channels * sample_width
        self._on_error = on_error
        self._queue = queue.Queue(maxsize=queue_blocks)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._discard = False
        self._release_lock = threading.Lock()
        self._released = False
        self.error = None
        self.written_bytes = 0
        self.dropped_frames = 0
        try:
            metadata = dict(version=1, rate=rate, channels=channels,
                            sample_width=sample_width, created=datetime.now().isoformat())
            with open(self.directory / 'session.json', 'x', encoding='utf-8') as handle:
                json.dump(metadata, handle)
                handle.flush()
                os.fsync(handle.fileno())
            self._file = open(self.path, 'x+b', buffering=0)
            if initial_wav is not None:
                try:
                    self._seed_from_wav(initial_wav, rate, channels, sample_width)
                except Exception:
                    self._file.close()
                    raise
        except Exception:
            self._lease.close()
            _remove_session(self.directory)
            raise
        self._thread = threading.Thread(target=self._run, name='dictation-writer', daemon=True)
        self._thread.start()

    def _seed_from_wav(self, path, rate, channels, sample_width):
        with wave.open(str(path), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (rate, channels, sample_width):
                raise ValueError(f"Resume requires a {rate} Hz, {channels}-channel, "
                                 f"{8 * sample_width}-bit PCM WAV")
            while block := wav.readframes(COPY_BYTES // self.frame_bytes):
                if self._file.write(block) != len(block):
                    raise OSError("Incomplete write while preparing the recording")
                self.written_bytes += len(block)
            if self.written_bytes != wav.getnframes() * self.frame_bytes:
                raise ValueError("The saved recording is incomplete")
        os.fsync(self._file.fileno())

    def set_error_callback(self, callback):
        """Bind a prepared journal to the recorder that is taking it over."""
        self._on_error = callback

    def append(self, payload: bytes) -> bool:
        if self._stop.is_set() or self.error:
            return False
        try:
            self._queue.put_nowait(payload)
            return True
        except queue.Full:
            self.dropped_frames += len(payload) // self.frame_bytes
            # Notification is handled by the writer, never by PortAudio.
            self.error = 'Recording storage cannot keep up; recording stopped.'
            self._stop.set()
            return False

    def _run(self):
        checkpoint = time.monotonic()
        try:
            while not self._discard:
                try:
                    payload = self._next_payload()
                except queue.Empty:
                    if self._stop.is_set():
                        break
                    continue
                try:
                    if payload is not _WAKE:
                        checkpoint = self._write_block(payload, checkpoint)
                finally:
                    self._queue.task_done()
            if not self._discard:
                os.fsync(self._file.fileno())
        except Exception as exc:
            if not self._discard:
                logger.warning('Recording journal writer failed', exc_info=True)
            self.error = f'Recording could not be saved: {exc}'
            self._stop.set()
        finally:
            self._report_error()
            self._done.set()
            if self._discard:
                self._release_resources(discard=True)

    def _next_payload(self):
        """The next queued item; ``queue.Empty`` when none arrives in time.

        After a stop nothing more is appended, so what is queued is drained
        without waiting for more.
        """
        if self._stop.is_set():
            return self._queue.get_nowait()
        return self._queue.get(timeout=POLL_SECONDS)

    def _write_block(self, payload: bytes, checkpoint: float) -> float:
        """Write one block; fsync at most every CHECKPOINT_SECONDS. Returns the last checkpoint."""
        written = self._file.write(payload)
        self.written_bytes += written or 0
        if written != len(payload):
            raise OSError('Incomplete recording write')
        if time.monotonic() - checkpoint >= CHECKPOINT_SECONDS:
            os.fsync(self._file.fileno())
            return time.monotonic()
        return checkpoint

    def _report_error(self):
        if not self.error or self._discard:
            return
        try:
            self._on_error(self.error)
        except Exception:
            logger.exception('Could not report recording failure')

    def finish(self, timeout: float | None = None) -> bool:
        self._stop.set()
        if not self._done.is_set():
            try:
                self._queue.put_nowait(_WAKE)
            except queue.Full:
                # A full queue has the writer writing, not waiting; it sees
                # the stop as soon as it has drained.
                pass
        return self._done.wait(FINISH_TIMEOUT if timeout is None else timeout)

    def read_from(self, offset: int):
        size = self.written_bytes
        if offset < 0 or offset > size:
            return None
        with open(self.path, 'rb') as handle:
            handle.seek(offset)
            return handle.read(size - offset)

    def copy_into(self, destination):
        # Stop always drains before save; never snapshot a writer still changing
        # the file, and never hold a lock the audio callback needs.
        if not self.finish():
            raise TimeoutError('Recording storage did not finish; audio kept for recovery')
        size = self.written_bytes // self.frame_bytes * self.frame_bytes
        with open(self.path, 'rb') as source:
            _copy_pcm(source, destination, size, 'Recording ended before the saved audio was read')

    def close(self, *, discard=False) -> bool:
        with self._release_lock:
            if discard and not self._released:
                self._discard = True
                # Recovery must honor Cancel even if a disk write outlives this
                # timeout or the app is killed before the writer can clean up.
                try:
                    with open(self.directory / 'discarded', 'ab') as marker:
                        marker.flush()
                        os.fsync(marker.fileno())
                except OSError:
                    # Full/broken storage must not prevent in-process cancel.
                    # Deferred writer cleanup still removes the captured PCM.
                    logger.warning('Could not checkpoint recording cancellation', exc_info=True)
        if not self.finish():
            return False  # retain the lease while the disk operation is in flight
        self._release_resources(discard=self._discard)
        return True

    def _release_resources(self, *, discard):
        with self._release_lock:
            if self._released:
                return
            self._file.close()
            self._lease.close()
            self._released = True
            # Stat the actual file: a failed/short write may still have saved
            # a recoverable prefix before Python reported the error.
            if discard or self.path.stat().st_size == 0:
                _remove_session(self.directory)


def _remove_session(directory):
    # Delete only our fixed filenames, never recursively follow user paths.
    for name in ('audio.pcm', 'session.json', 'active.lock', 'discarded'):
        (directory / name).unlink(missing_ok=True)
    directory.rmdir()


def _copy_pcm(source, wav, size: int, short_message: str) -> None:
    """Copy ``size`` bytes of PCM in bounded blocks; a short source raises OSError."""
    remaining = size
    while remaining:
        block = source.read(min(COPY_BYTES, remaining))
        if not block:
            raise OSError(short_message)
        wav.writeframesraw(block)
        remaining -= len(block)


def _session_format(directory: Path):
    """The session's metadata and its ``(rate, channels, sample_width)``, validated."""
    with open(directory / 'session.json', encoding='utf-8') as handle:
        meta = json.load(handle)
    rate, channels, width = (meta[k] for k in ('rate', 'channels', 'sample_width'))
    if not (isinstance(rate, int) and _MIN_RECOVERY_RATE <= rate <= _MAX_RECOVERY_RATE
            and channels in _RECOVERY_CHANNELS and width in _RECOVERY_SAMPLE_WIDTHS):
        raise ValueError('Invalid recovery audio format')
    return meta, (rate, channels, width)


def _recovered_wav_path(meta, recordings_folder: str, directory: Path) -> Path:
    stamp = datetime.fromisoformat(meta['created']).strftime('%Y%m%d_%H%M%S')
    folder = Path(recordings_folder)
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f'recording_{stamp}-recovered-{directory.name}.wav'


def _write_recovered_wav(temporary: Path, source_path: Path, size: int, audio_format) -> None:
    rate, channels, width = audio_format
    with open(temporary, 'wb') as destination:
        with wave.open(destination, 'wb') as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(width)
            wav.setframerate(rate)
            with open(source_path, 'rb') as source:
                _copy_pcm(source, wav, size, 'Incomplete recovery audio')
        destination.flush()
        os.fsync(destination.fileno())


def _recovered_wav_complete(path: Path, size: int, audio_format) -> bool:
    rate, channels, width = audio_format
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != audio_format:
                return False
            frames = size // (channels * width)
            if wav.getnframes() != frames:
                return False
            wav.setpos(frames - 1)
            return len(wav.readframes(1)) == channels * width
    except (EOFError, FileNotFoundError, wave.Error):
        return False


def _recover_session(directory: Path, recordings_folder: str, recovered: list[str]) -> None:
    """Recover one abandoned session into ``recovered``; a live or broken one is left alone."""
    lease = None
    temporary = None
    try:
        lease = _Lease(directory / 'active.lock')
        if (directory / 'discarded').exists():
            lease.close()
            lease = None
            _remove_session(directory)
            return
        meta, audio_format = _session_format(directory)
        _rate, channels, width = audio_format
        source_path = directory / 'audio.pcm'
        size = source_path.stat().st_size // (channels * width) * (channels * width)
        if size:
            target = _recovered_wav_path(meta, recordings_folder, directory)
            temporary = target.with_suffix('.wav.tmp')
            if not _recovered_wav_complete(target, size, audio_format):
                _write_recovered_wav(temporary, source_path, size, audio_format)
                os.replace(temporary, target)
            recovered.append(str(target))
        lease.close()
        lease = None
        _remove_session(directory)
    except (BlockingIOError, PermissionError):
        pass  # active session, including another app process
    except FileNotFoundError:
        # The app died after making the folder and before writing into it:
        # nothing was recorded, and leaving it would warn at every start.
        if lease is not None:
            lease.close()
            lease = None
            # Never discard surviving PCM because metadata or a destination
            # disappeared. Only an empty, abandoned journal can be cleaned up.
            if not (directory / 'audio.pcm').exists():
                try:
                    _remove_session(directory)
                except OSError:
                    logger.debug('Could not remove an empty dictation journal', exc_info=True)
    except Exception:
        logger.warning('Could not recover interrupted dictation', exc_info=True)
    finally:
        if lease is not None:
            lease.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def recover_recordings(output_file: str, recordings_folder: str, *, journal_id: str | None = None) -> list[str]:
    """Convert abandoned journals to ordinary retained WAVs; live ones are skipped.

    Idempotent destination names allow retry after a crash between WAV rename
    and journal deletion. Failures leave all source PCM for a later retry.
    """
    root = recovery_directory(output_file)
    if not root.is_dir() or root.is_symlink():
        return []
    if journal_id is not None and not re.fullmatch(r"[0-9a-f]{32}", journal_id):
        raise ValueError("Invalid recording journal ID")
    recovered = []
    directories = (root / journal_id,) if journal_id is not None else root.iterdir()
    for directory in directories:
        if directory.is_symlink() or not directory.is_dir():
            continue
        _recover_session(directory, recordings_folder, recovered)
    return recovered
