"""Recording and transcription helpers for the application controller."""

from __future__ import annotations

import dataclasses
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import CancelledError
from typing import Any, Dict, Optional

from config import config
from services.audio import audio_player
from services.speech import dictation_pipeline, recognition_context
from services.focus_context import window_target
from services.actions.model import AGENT_NAMES, ActionKind
from services.automation import catalog as event_catalog
from services.automation.events import publish as publish_event
from services.speech.dictation_pipeline import JobMode
from services.input.hotkey_manager import is_accessibility_trusted, send_paste
from services.runtime.command import CommandRefused
from services.storage.history_manager import RetryStorageFull, history_manager
from services.storage.models import FAILED_RECORDING_KIND
from services.cleanup.transcript_cleanup import (
    CANCELED_REASON,
    CleanupInfo,
    TranscriptCleanup,
)
from services.cleanup.cleanup_profiles import (
    STANDARD_CLEANUP,
    CleanupProfile,
    automatic_profile,
    find_cleanup_profile,
    is_standard_cleanup,
    load_cleanup_profiles,
    recording_profile,
)
from services.speech.incremental_dictation import IncrementalDictation
from services.speech.batch_upload import (
    BatchItemResult,
    BatchResult,
    BatchUploadRequest,
    batch_source_name,
    format_batch_transcript,
    join_raw_parts,
)
from services.settings import (
    SettingsKey,
    WalkthroughCopyFormat,
    resolve_walkthrough_copy_format,
    resolve_walkthrough_write_up,
    resolve_transcript_cleanup_model,
    resolve_transcript_cleanup_provider,
    resolve_transcript_cleanup_reasoning,
    resolve_transcript_cleanup_rules,
    settings_manager,
)

from services.runtime.overlay_state import OverlayState
from services.runtime.protocols import TranscriptionHost
from services.runtime.state import (
    PendingTranscriptionStateLike,
    StreamingStateLike,
    resolve_pending_state,
    resolve_streaming_state,
)

logger = logging.getLogger(__name__)

EMPTY_ASR_MESSAGE = "No speech detected (empty after VAD)"
TRANSCRIPTION_RETRY_DELAYS_S = (1.0, 2.0, 4.0)
REMOTE_RECOVERY_DELAYS_S = (0.0, 1.0, 2.0)
REMOTE_RECOVERY_WAIT_S = 12.0
#: How the overlay, the status line and History name a walkthrough.
WALKTHROUGH_LABEL = "Walkthrough"


class EngineNotReadyError(RuntimeError):
    """The engine can't take a job yet; the message says what to do instead."""


def _start_failure_message(exc: Exception) -> str:
    if isinstance(exc, EngineNotReadyError):
        return str(exc)
    return f"Failed to process audio: {exc}"


def _retryable_decode_error(exc: Exception) -> bool:
    """Skip permanent failures and waits the backend has already exhausted."""
    from services.remote_asr.client import RemoteRequestError

    if isinstance(exc, (CancelledError, CommandRefused, EngineNotReadyError, FileNotFoundError,
                        PermissionError, ValueError, TypeError)):
        return False
    if str(exc).casefold() in ("transcription canceled", "transcription cancelled"):
        return False
    if isinstance(exc, RemoteRequestError) and exc.code in ("bad_request", "forbidden", "unsupported"):
        return False
    # The remote backend already waited for room on a busy host.
    if isinstance(exc.__cause__, RemoteRequestError) and exc.__cause__.code == "busy":
        return False
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 400 <= status < 500:
        return status in (408, 409, 429)
    return True


def _reads_selection(action) -> bool:
    """Whether an action job asks for the selected text as context.

    begin_job reads it only for a job the user started: a program (the live
    API, MCP) must not learn what is selected in the user's app by running
    an action.
    """
    return action.param("include_selection") is True


def _recording_destination(action, mode: str = JobMode.DICTATION) -> str:
    """What the overlay says a recording is for: a walkthrough, an agent action's agent, or ""."""
    if mode == JobMode.WALKTHROUGH:
        return WALKTHROUGH_LABEL
    if action is None or action.kind != ActionKind.AGENT:
        return ""
    agent_name = AGENT_NAMES.get(action.param("agent"), "")
    return f"Agent · {agent_name}" if agent_name else "Agent"


def _batch_line(item, *, raw: bool = False) -> str:
    """A file's text in a batch transcript: its error, its words, or the empty notice."""
    if item.error:
        return f"Error: {item.error}"
    if raw:
        return item.raw_text or item.text.strip() or EMPTY_ASR_MESSAGE
    return item.text.strip() or EMPTY_ASR_MESSAGE


def _batch_display(result, is_empty: bool) -> tuple[str, Optional[str]]:
    """The transcript tab's text and raw text for a finished batch."""
    if result.request.combine:
        if is_empty:
            return EMPTY_ASR_MESSAGE, None
        return result.combined_text or "", result.combined_raw_text
    display = format_batch_transcript(
        [(r.item.source_name, _batch_line(r)) for r in result.items]
    )
    raw_display = None
    if any(r.raw_text for r in result.items):
        raw_display = format_batch_transcript(
            [(r.item.source_name, _batch_line(r, raw=True)) for r in result.items]
        )
    return display, raw_display


def _batch_status(result, saveable: list, *, canceled: bool) -> str:
    """The status line once a batch is saved."""
    request = result.request
    if canceled:
        kept = ("the transcript" if request.combine
                else f"{len(saveable)} of {len(request.items)} files")
        status = f"Canceled — kept {kept}"
    else:
        status = "Ready"
    if result.cleanup_error == CANCELED_REASON:
        # Only a Cancel cuts the cleanup short.
        status += " without AI cleanup"
    elif result.cleanup_error:
        status += (
            f" — AI cleanup failed ({result.cleanup_error}); showing raw text"
        )
    return status


#: A saved recording smaller than this many bytes is reported as empty or corrupted.
MIN_RECORDING_BYTES = 100
#: ``_maybe_cleanup_transcript``'s default: the profile the recording started with.
_RECORDING_PROFILE = object()
#: Status when a text filter answered that it handled the words itself.
FILTER_CANCELED_MESSAGE = "Not pasted — a text filter handled it"
#: Shown when the full pass found nothing but the streaming preview did. Names
#: the source, because the text on screen is the preview's and is not saved.
EMPTY_PREVIEW_FALLBACK_MESSAGE = (
    "No speech detected — showing the live preview (not saved)"
)


@dataclasses.dataclass
class _StopTiming:
    """Monotonic timestamps owned by one stopped recording's job slot."""

    requested_at: float
    processing_at: float
    result_at: float | None = None


@dataclasses.dataclass
class _RemoteRecording:
    """One capture's host reply. Only decoder workers wait for it."""

    backend: Any
    ready: threading.Event = dataclasses.field(default_factory=threading.Event)
    # None until accepted. Older hosts accept without issuing an ID ("").
    recording_id: str | None = None
    error: str = ""

    def wait_for_host(self) -> bool:
        self.ready.wait()
        return self.recording_id is not None


@dataclasses.dataclass
class _RetryBatch:
    entry_ids: tuple[str, ...]
    position: int = 0
    saved: int = 0

    @property
    def pending(self) -> bool:
        return self.position < len(self.entry_ids)


class TranscriptionRuntime:
    """Owns recording flow and transcription job orchestration."""

    def __init__(
        self,
        controller: TranscriptionHost,
        state: Optional[PendingTranscriptionStateLike] = None,
        streaming_state: Optional[StreamingStateLike] = None,
        *,
        play_cue: Callable[[str], None] | None = None,
    ):
        self.controller = controller
        self._play_cue = play_cue
        self._state = resolve_pending_state(controller, state)
        self._streaming_state = resolve_streaming_state(controller, streaming_state)
        self._job_lock = threading.Lock()
        self._capture_lock = threading.RLock()
        self._job_active = False
        # Backends reset their own cancel flag on every transcribe() call, so
        # a cancel that lands between files of a batch would be lost; this
        # event outlives the individual calls. Each job gets its own
        # (_claim_job), so the next job never un-cancels one whose filters
        # or routing are still being stopped.
        self._cancel_requested = threading.Event()
        # The job's event also ends a cleanup request's wait, so a Cancel
        # during "Cleaning up..." frees the job instead of waiting on the provider.
        self._transcript_cleanup = TranscriptCleanup(
            cancel_event=self._cancel_requested, defer_client=True
        )
        # Why the most recent cleanup pass fell back to raw text, or None.
        self._last_cleanup_failure: Optional[str] = None
        # The cleanup profile that pass formatted with, or None.
        self._formatting_profile = None
        # Why an action got different words than it asked for (its transform
        # couldn't run); set by the worker, shown with the outcome.
        self._shaping_notice = ""
        # Dictation lands in whatever application the hotkey was pressed in, so
        # its result is copied and pasted. An upload is started from inside the
        # window and its result stays there; the Upload File tab has its own
        # Copy buttons. Set per job after the slot is claimed.
        self._deliver_to_clipboard = True
        self._retry_entry_id: Optional[str] = None
        self._retry_batch: Optional[_RetryBatch] = None
        self._remote_recording: _RemoteRecording | None = None
        self._reservation_lock = threading.Lock()
        self._meeting_asr = None
        self._meeting_mode = ""
        self._remote_retry_exhausted = False
        self._recording_profile: CleanupProfile | None = None
        self._profile_settings: Optional[Dict[str, Any]] = None
        self._auto_profiles: tuple[CleanupProfile, ...] = ()
        #: The recording started with standard cleanup on and nothing else asked for.
        self._standard_cleanup = False
        # The recording's DictationJob from its start until its stop claims
        # the slot; uploads never inherit one.
        self._job: Optional[dictation_pipeline.DictationJob] = None
        # The job whose live preview is published: from just after
        # recording.started until just before recording.stopped or
        # recording.canceled. Read and changed under _job_lock.
        self._previewing: Optional[dictation_pipeline.DictationJob] = None
        # The job the claimed slot is working on. The worker, delivery and
        # history read only this, copied to a local first.
        self._active_job: Optional[dictation_pipeline.DictationJob] = None
        # The slot's result was delivered (or its failure reported): the
        # slot is held only while history or the audio is saved, and a
        # Cancel has nothing left to stop. Read and changed under _job_lock.
        self._saving = False
        # Rich-text alternative for the transcript being delivered, set by
        # the worker before it emits transcription_completed.
        self._delivery_html = ""
        # The same transcript before snippets expanded, set alongside: what
        # Stats count as words said.
        self._spoken_text = ""
        # Stats-only counts for the transcript being delivered: snippets,
        # dictionary corrections, a walkthrough's screenshots.
        self._stats_counts: dict = {}
        self._retranscription = False
        # The last status _apply_clipboard_and_paste showed; a rewrite that
        # was not pasted repeats it near the pointer.
        self._delivery_status = ""
        # A rewrite claimed the slot and has not been submitted yet.
        self._rewrite_pending = False
        # The failure being reported is a CommandRefused; set by the worker
        # just before transcription_failed, read by on_transcription_error.
        self._refused = False
        # A text filter answered that it handled the words: save them, but
        # deliver nothing. Set by the worker, read by on_transcription_complete.
        self._filter_canceled = False
        # Route by voice's judge couldn't answer, so the words are pasted;
        # with Route by voice a notice says why. Set by the worker, read by
        # _deliver.
        self._route_failed = False
        # Decodes a long dictation's completed windows while it is recorded.
        self._incremental = IncrementalDictation()
        # The walkthrough job's WalkthroughSession, from its start until the
        # job ends; read and changed under _job_lock.
        self._walkthrough: Any = None
        # Stops the AI write-up of a finished walkthrough while one runs,
        # after its job; Qt thread only.
        self._write_up_cancel: Optional[threading.Event] = None
        self._stop_timing: _StopTiming | None = None
        self._cancel_started_at = 0.0
        # True only while _cancel_recording announces that the recording stopped.
        self.canceling_recording = False
        # Parallel system-audio loopback capture for post-stop AEC.
        self._echo_capture: Any = None

    @property
    def has_active_job(self) -> bool:
        """Whether the slot is held: a result is queued, transcribing,
        cleaning, or being saved. Nothing else may start meanwhile."""
        with self._job_lock:
            return self._job_active

    @property
    def busy_for_meeting(self) -> bool:
        """Wait out a hotkey start that passed the meeting check before its claim."""
        with self._capture_lock:
            return self.controller.recorder.is_recording or self.has_active_job

    @property
    def cancelable(self) -> bool:
        """Whether a Cancel has something to stop: a recording, or a job
        still working on its result (not one only being saved), that no
        Cancel has reached yet."""
        with self._job_lock:
            working = (self._job_active and (not self._saving or self._has_pending_retries())
                       and not self._cancel_requested.is_set())
        recorder = self.controller.recorder
        return working or (bool(recorder.is_recording) and recorder.capture_canceled is not True)

    @property
    def current_job(self) -> Optional[dictation_pipeline.DictationJob]:
        """The job in progress as it is now, or None.

        The slot's job once a stop, rewrite or run claimed it (an ACTION job
        once routing chose an action; None for an upload), else the
        recording's.
        """
        with self._job_lock:
            return self._active_job if self._job_active else self._job

    def _settle(self) -> bool:
        """Mark the slot's outcome decided: from here a Cancel stops nothing.

        Returns:
            Whether a Cancel got there first. Read under the lock ``_cancel``
            sets the job's cancel with, so a Cancel lands either before
            (and is honored) or after (and reaches running actions instead).
        """
        with self._job_lock:
            self._saving = True
            return self._cancel_requested.is_set()

    def begin_shutdown(self) -> None:
        self._cancel_requested.set()
        self._release_remote_recording()
        if self._write_up_cancel is not None:
            self._write_up_cancel.set()
        self._discard_echo_capture()
        self._incremental.discard()

    def close(self) -> None:
        """Release long-lived HTTP clients after worker threads have stopped."""
        self._transcript_cleanup.close()

    def _claim_job(self, job: Optional[dictation_pipeline.DictationJob] = None, *, require_idle_recorder: bool = False) -> bool:
        """Atomically reserve the single transcription workflow slot for ``job``."""
        with self._capture_lock, self._job_lock:
            if (self._job_active or getattr(self.controller, '_shutting_down', False) is True
                    or getattr(self.controller, '_backup_in_progress', False) is True
                    or self._host_update_active()
                    or (require_idle_recorder and self.controller.recorder.is_recording)):
                return False
            self._job_active = True
            self._active_job = job
            # A new event rather than a cleared one: a program filter the
            # last job abandoned on its cancel looks again only every 50 ms,
            # and must still see that cancel to be stopped.
            self._cancel_requested = threading.Event()
            self._transcript_cleanup.cancel_event = self._cancel_requested
        self._rearm_remote_engine()
        return True

    def _host_update_active(self) -> bool:
        active = getattr(self.controller, "host_update_active", None)
        return callable(active) and active() is True

    def prepare_host_update(self) -> dict:
        """Check local work and reserve the remote host before admitting new jobs."""
        c = self.controller
        with self._capture_lock, self._job_lock:
            if (self._job_active or c.recorder.is_recording or c.is_meeting_active()
                    or getattr(c.current_backend, "is_transcribing", False)
                    or c._backup_in_progress or c._shutting_down):
                return {"reason": "OpenWhisper is in use on this computer"}
            return c.remote_engine.prepare_update()

    def _forget_recording(self) -> None:
        """Drop the recording's job and profile so no later job inherits them."""
        self._release_remote_recording()
        self._discard_echo_capture()
        self._meeting_asr = None
        self._meeting_mode = ""
        with self._job_lock:
            self._job = None
            self._previewing = None
            self._recording_profile = None
            self._profile_settings = None
            self._auto_profiles = ()
        # A stop that failed leaves no transcript, but the screenshots stay.
        self._end_walkthrough(keep=True)

    def _start_echo_capture(self, settings: Optional[Dict[str, Any]]) -> bool:
        """Start parallel loopback capture when echo cancellation is enabled."""
        self._discard_echo_capture()
        try:
            loaded = settings if settings is not None else settings_manager.load_all_settings()
            if not SettingsKey.AUDIO_ECHO_CANCELLATION.read(loaded):
                return False
            from services.audio.echo_cancellation import LoopbackReferenceCapture, is_available

            if not is_available():
                logger.warning(
                    "Echo cancellation is enabled but pywebrtc-audio is not installed; "
                    "keeping raw microphone audio"
                )
                return False
            capture = LoopbackReferenceCapture()
            capture.start()
            with self._job_lock:
                self._echo_capture = capture
            return True
        except Exception:
            logger.warning("Echo cancellation could not start", exc_info=True)
            return False

    def _stop_echo_capture(self, *, discard: bool = False) -> Any:
        """Stop and take the active loopback reference capture, if any."""
        with self._job_lock:
            capture, self._echo_capture = self._echo_capture, None
        if capture is None:
            return None
        try:
            return capture.stop(discard=discard)
        except Exception:
            logger.warning("Echo cancellation loopback stop failed", exc_info=True)
            return None

    def _discard_echo_capture(self) -> None:
        self._stop_echo_capture(discard=True)

    def _apply_echo_cancellation(self, audio_path: str, reference: Any) -> None:
        """Run offline WebRTC AEC3 on the saved dictation WAV; fail open on error."""
        if reference is None or self._cancel_requested.is_set():
            return
        try:
            from services.audio.echo_cancellation import cancel_echo_in_wav

            recorder = self.controller.recorder
            mic_start = getattr(recorder, "first_block_mono", None)
            pause_spans = tuple(getattr(recorder, "pause_spans", ()) or ())
            result = cancel_echo_in_wav(
                audio_path,
                reference,
                mic_start_mono=mic_start if isinstance(mic_start, (int, float)) else None,
                pause_spans=pause_spans,
                # The one step of Processing that grows with the recording.
                on_progress=self.report_decode_position,
            )
            if result.applied:
                logger.info(
                    "Echo cancellation applied (%s): lag=%.1f ms, z=%.1f, "
                    "rms %.1f -> %.1f dBFS (far %.1f dBFS) in %.0f ms",
                    reference.backend or "loopback",
                    result.delay_ms,
                    result.correlation_z,
                    result.input_rms_db,
                    result.output_rms_db,
                    result.far_rms_db,
                    result.elapsed_ms,
                )
            else:
                logger.info(
                    "Echo cancellation skipped (%s; lag=%.1f ms, z=%.1f, far=%.1f dBFS)",
                    result.reason,
                    result.delay_ms,
                    result.correlation_z,
                    result.far_rms_db,
                )
        except Exception:
            logger.warning(
                "Echo cancellation failed; continuing with raw microphone audio",
                exc_info=True,
            )

    @property
    def recording_walkthrough(self):
        """The WalkthroughSession taking screenshots now, or None.

        None once its recording stopped: from then on it is transcribed.
        """
        with self._job_lock:
            session = self._walkthrough
        return session if session is not None and session.open else None

    def _end_walkthrough(self, *, keep: bool) -> None:
        """Let go of the walkthrough; its files stay unless the user canceled it."""
        with self._job_lock:
            session, self._walkthrough = self._walkthrough, None
        if session is None:
            return
        if keep or session.recovering:
            session.end()
        else:
            session.discard()

    def _end_preview(self) -> None:
        """Publish no more of the recording's preview; before it is said to end.

        Under the lock ``publish_preview`` publishes with, so a preview
        being published finishes first and none comes after.
        """
        with self._job_lock:
            self._previewing = None

    def publish_preview(self, job, text: str, final: bool) -> None:
        """``transcription.preview`` for ``job`` while it records; any thread.

        Dropped once its recording stopped or was canceled. Previews are
        delivered live only; they never fill the replay buffer.
        """
        with self._job_lock:
            if job is None or getattr(self._previewing, "id", None) != job.id:
                return
            publish_event(
                event_catalog.TRANSCRIPTION_PREVIEW,
                event_catalog.transcription_preview(job, text, final),
                replay=False,
            )

    def _rearm_remote_engine(self) -> None:
        """Clear a remote engine's cancel once no job it was meant for is left.

        A local engine is reloaded after a cancel, which clears the flag. A
        remote one keeps its connection instead
        (RemoteSpeechBackend.cancel_transcription), so the next recording or
        job clears it; by then the canceled job has given up the slot.
        """
        backend = getattr(self.controller, "current_backend", None)
        if backend is not None and getattr(backend, "is_remote", False) and backend.should_cancel:
            backend.reset_cancel_flag()

    def _finish_job(self) -> None:
        job = self._active_job
        if job is not None and job.mode == JobMode.WALKTHROUGH:
            self._end_walkthrough(keep=True)
        self._stop_timing = None
        if self._cancel_started_at:
            from services.system.diagnostics import record_metrics
            record_metrics(cancel_s=time.monotonic() - self._cancel_started_at)
            self._cancel_started_at = 0.0
        self._release_remote_recording()
        self._meeting_asr = None
        self._meeting_mode = ""
        with self._job_lock:
            self._recording_profile = None
            self._profile_settings = None
            self._auto_profiles = ()
            self._job = None
            self._active_job = None
            self._delivery_html = ""
            self._spoken_text = ""
            self._stats_counts = {}
            self._rewrite_pending = False
            self._refused = False
            self._filter_canceled = False
            self._route_failed = False
            self._formatting_profile = None
            self._shaping_notice = ""
            self._saving = False
            # Retry all owns the slot through each save. Never launch the next
            # decode until this recording's result is durable or has failed.
            batch = self._retry_batch
            canceled = self._cancel_requested.is_set()
            self._job_active = self._has_pending_retries() and not canceled
            if not self._job_active:
                self._retry_batch = None
            self._deliver_to_clipboard = True
            self._retry_entry_id = None
            self._retranscription = False
            self._remote_retry_exhausted = False
        if batch is not None:
            if batch.pending and not canceled:
                self._submit_next_retry(batch)
            else:
                label = "Retry canceled" if canceled else "Retry complete"
                self.controller.ui_controller.set_retry_progress(0, 0)
                self.controller.status_update.emit(
                    f"{label} — recovered {batch.saved} of {len(batch.entry_ids)} in History"
                )

    def _report_busy(self, action: str) -> str:
        message = ("OpenWhisper is preparing an update. Try again shortly."
                   if self._host_update_active() else
                   f"A transcription is already in progress — wait before {action}")
        self.controller.status_update.emit(message)
        logger.info(message)
        return message

    def recover_recordings(self) -> None:
        """Startup worker: make interrupted dictation audio available in Recordings."""
        from services.audio.isolated import cleanup_orphaned_preview_audio
        from services.audio.recording_journal import recover_recordings
        cleanup_orphaned_preview_audio()
        from services.storage.storage_paths import recordings_dir
        rec_dir = recordings_dir()
        recovered = recover_recordings(config.RECORDED_AUDIO_FILE, rec_dir)
        from pathlib import Path
        from services.walkthrough.library import attach_recovered_audio, prune
        from services.walkthrough.storage import captures_root

        root = captures_root()
        walkthroughs = attach_recovered_audio(root, Path(rec_dir))
        prune(root)
        if walkthroughs:
            self.controller.status_update.emit(
                f"Recovered audio for {walkthroughs} walkthrough(s). Open Saved Walkthroughs to resume or finish.")
        elif recovered:
            self.controller.status_update.emit(
                f'Recovered {len(recovered)} interrupted recording(s) in Recordings'
            )

    def on_capture_error(self, message: str) -> None:
        """Qt slot: stop previews and preserve partial audio, never auto-paste it."""
        recorder = self.controller.recorder
        if (getattr(recorder, 'last_capture_error', None) != message
                or getattr(recorder, 'capture_canceled', False) is True):
            return  # queued notification from a canceled/replaced capture
        self._end_preview()
        session = self.recording_walkthrough
        if session is not None:
            session.close()
        self.controller.recording_state_changed.emit(False)
        self.controller.status_update.emit(message + ' — preserving captured audio')
        self.controller.streaming_runtime.cancel_streaming_session()
        self._discard_echo_capture()
        self._incremental.discard()
        if self.has_active_job:
            return  # finish_recording_job observes last_capture_error after the save
        if self._claim_job(self._job):
            self.controller.executor.submit(self.finish_recording_job)

    def start_recording(
        self,
        profile_id: str = "",
        mode: str = JobMode.DICTATION,
        *,
        selection=None,
        action_id: str = "",
        source: str = "hotkey",
        route: str = "",
    ) -> bool:
        """Start a recording; False when it was refused or could not start.

        Args:
            profile_id: Cleanup profile to format this dictation with. An
                ACTION job takes its profile from the action instead.
            mode: A JobMode; Command Mode records an instruction, an ACTION
                recording's words go to ``action_id``.
            selection: For Command Mode, the selected text to rewrite, as a
                str or a Future[str].
            action_id: The saved action an ACTION recording runs.
            source: Who asked (see DictationJob.source).
            route: "hotkey" to route the words by voice; a DICTATION gets
                "auto" itself when routing applies to every dictation.
        """
        with self._capture_lock:
            return self._start_recording(
                profile_id, mode, selection,
                action_id=action_id, source=source, route=route,
            )

    def start_walkthrough(self, session, *, source: str = "hotkey", prepared_journal=None) -> bool:
        """Record a walkthrough whose screenshots ``session`` keeps; False when refused.

        The session belongs to the job from here: a Cancel deletes its
        screenshots, and any other end keeps them.
        """
        with self._capture_lock:
            if getattr(self.controller, "_walkthrough_library_busy", False) is True:
                self.controller.status_update.emit("Wait for the walkthrough library operation to finish")
                return False
            if not self._start_recording("", JobMode.WALKTHROUGH, source=source,
                                         prepared_journal=prepared_journal):
                return False
            with self._job_lock:
                self._walkthrough = session
            journal = getattr(self.controller.recorder, "_audio_spool", None)
            if journal is not None:
                try:
                    session.checkpoint_recording(journal.directory.name)
                except OSError:
                    logger.exception("Could not create walkthrough recovery folder")
                    if prepared_journal is not None:
                        self.cancel()
                        self.controller.status_update.emit("Could not save the resumed draft. Recording stopped.")
                        return False
            return True

    def _capture_window(self, mode: str, source: str):
        """The window to paste back into, or None to paste wherever the focus is."""
        if not (window_target.AVAILABLE and mode == JobMode.DICTATION
                and event_catalog.user_started(source)):
            return None
        try:
            settings = settings_manager.load_settings((
                SettingsKey.AUTO_PASTE, SettingsKey.PASTE_INTO_ORIGINAL_WINDOW,
            ))
        except Exception:
            logger.warning("Paste settings unavailable", exc_info=True)
            return window_target.WindowTarget()
        if (SettingsKey.PASTE_INTO_ORIGINAL_WINDOW.read(settings)
                and SettingsKey.AUTO_PASTE.read(settings)):
            return window_target.capture()
        return None

    def _show_window_target(self, target) -> None:
        signal = getattr(self.controller, "recording_target_changed", None)
        if signal is None:
            return
        title = "" if target is None else target.title or "No target window"
        signal.emit(title)

    def _begin_job(self, mode: str, settings, selection, **context) -> dictation_pipeline.DictationJob:
        """The job for a recording that just started; never raises."""
        try:
            if settings is None:
                settings = settings_manager.load_all_settings()
            return dictation_pipeline.begin_job(mode, settings, selection=selection, **context)
        except Exception:
            logger.warning("Dictation job context unavailable; using a bare job", exc_info=True)
            return dictation_pipeline.DictationJob(
                mode=mode,
                **{k: v for k, v in context.items() if k != "include_selection"},
            )

    def _action_for_recording(self, action_id: str):
        """``(action, settings)`` for an ACTION recording, or ``(None, settings)``."""
        from services.actions.model import find_action

        settings = settings_manager.load_all_settings()
        action = find_action(settings, action_id) if action_id else None
        return (action if action is not None and action.enabled else None), settings

    @staticmethod
    def _dictation_settings() -> tuple[str, dict | None]:
        """Use one settings snapshot for routing, focus capture and profile selection."""
        settings = None
        try:
            from services.settings import (
                resolve_voice_routing_enabled,
                resolve_voice_routing_on_dictation,
            )

            settings = settings_manager.load_all_settings()
            if (resolve_voice_routing_enabled(settings)
                    and resolve_voice_routing_on_dictation(settings)):
                return "auto", settings
        except Exception:
            logger.warning("Routing setting unavailable; spoken routing off for this dictation",
                           exc_info=True)
        return "", settings

    def _start_recording(self, profile_id: str, mode: str = JobMode.DICTATION,
                         selection=None, *, action_id: str = "", source: str = "hotkey",
                         route: str = "", prepared_journal=None) -> bool:
        if getattr(getattr(self.controller, "ui_controller", None), "_meeting_setup_open", False) is True:
            self.controller.status_update.emit("Close Meeting Mode setup before using Quick Record.")
            return False
        # Read first: opening the microphone can take long enough to switch apps.
        original = self._capture_window(mode, source)
        capture = meeting_asr = None
        if self.controller.is_meeting_active():
            runtime = getattr(self.controller, "meeting_runtime", None)
            inputs = (runtime.quick_record_inputs()
                      if runtime and mode == JobMode.DICTATION and not route
                      and prepared_journal is None else None)
            if inputs is None:
                self.controller.status_update.emit(
                    "Meeting Mode is active — end the meeting to use dictation"
                )
                return False
            capture, local_asr = inputs
            backend = self.controller.current_backend
            # Never redirect API/paired dictation through a meeting connection
            # or upload private audio to a meeting's remote speech server.
            if (not getattr(backend, "is_remote", False)
                    and self.controller._current_model_name != "api"):
                meeting_asr = local_asr
                if meeting_asr is None and self.controller._engine_released_for_lease:
                    message = "Quick Record needs the meeting speech engine to be ready."
                    self.controller.status_update.emit(message)
                    self._notify(message)
                    return False
        if not self._can_start_recording(borrowing=meeting_asr is not None):
            return False
        # Before the preview and early decoding look at the engine.
        self._rearm_remote_engine()
        plan = self._recording_format(profile_id, mode, action_id, route, source)
        if plan is None:
            return False
        action, settings, profile, route = plan
        try:
            # The output device and a recording would fight over audio.
            audio_player.stop_playback()
        except Exception:
            logger.warning("Could not stop playback before recording", exc_info=True)
        backend = self.controller.current_backend
        recording = None
        try:
            if (getattr(backend, "is_remote", False) is True
                    and callable(getattr(backend, "reserve_recording", None))):
                recording = _RemoteRecording(backend)
                with self._job_lock:
                    self._remote_recording = recording
                threading.Thread(
                    target=self._reserve_remote_recording, args=(recording,),
                    name="remote-recording-begin", daemon=True,
                ).start()
            meeting_mode = ""
            if capture is not None:
                meeting_mode = SettingsKey.MEETING_QUICK_RECORD.read(settings or {})
                started = self.controller.recorder.start_recording(
                    meeting_capture=capture, private=meeting_mode != "shared",
                )
            else:
                started = (self.controller.recorder.start_recording(prepared_journal=prepared_journal)
                           if prepared_journal is not None else self.controller.recorder.start_recording())
        except Exception:
            self._release_remote_recording()
            raise
        if not started:
            self._release_remote_recording()
            self._report_start_failure()
            if capture is not None:
                self._notify(self.controller.recorder.last_start_error or "Meeting mic unavailable")
            return False
        # Snapshot before publishing Recording: edits and other shortcuts
        # cannot replace the format of a recording already in progress.
        self._meeting_asr = meeting_asr
        self._meeting_mode = meeting_mode
        # Start the asynchronous echo reference at the live microphone,
        # after any saved prefix and before playing our own audio.
        echo_capture_active = (
            not meeting_mode and prepared_journal is None and self._start_echo_capture(settings)
        )
        # Signal a successful mic open before job setup or the preview can show.
        self._recording_cue("start", settings)
        self._recording_profile = profile
        self._profile_settings = settings if profile else None
        # Before the preview and early decoding, which read its
        # recognition context, and so the focus capture runs while the
        # user speaks.
        self._job = self._begin_job(
            mode, settings, selection,
            action_id=action.id if action is not None else "",
            source=source,
            route=route,
            include_selection=action is not None and _reads_selection(action),
        )
        self._show_window_target(original)
        if original is not None:
            self._job = dataclasses.replace(self._job, window_target=original)
        self._auto_profiles = ()
        self._standard_cleanup = (
            mode == JobMode.DICTATION and not profile and settings is not None
            and SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings))
        if (mode == JobMode.DICTATION and not profile and route != "hotkey"
                and event_catalog.user_started(source) and self._job.focus is not None):
            # Keep the start-of-recording rules even if Settings changes mid-sentence.
            if settings and SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings):
                self._auto_profiles = tuple(p for p in load_cleanup_profiles(settings) if p.targets)
                if self._auto_profiles:
                    self._profile_settings = settings
                    self._resolve_auto_profile(self._job)
                    profile = self._recording_profile
        self._prepare_backend(backend)
        # Publish before streaming can show the overlay, using the action
        # resolved for this capture rather than re-reading mutable settings.
        destination = _recording_destination(action, mode)
        if profile and self._auto_profiles:
            destination = profile.name
        if meeting_mode:
            destination = f"Quick Record · {meeting_mode.title()}"
        self.controller.recording_destination_changed.emit(destination)
        logger.info("Recording started")
        self.controller.ui_controller.clear_transcription_stats()
        # Only the meeting owns a live decoder while sharing its microphone.
        if not meeting_mode:
            # Keep buffering the opening words for preview while the host replies.
            gate = {"wait_for_host": recording.wait_for_host} if recording else {}
            self.controller.streaming_runtime.start_streaming_session(
                show_overlay=mode != JobMode.WALKTHROUGH, **gate,
            )
            if mode != JobMode.WALKTHROUGH and not echo_capture_active:
                # A walkthrough is decoded section by section once it stops,
                # never as one recording, so early windows would be wasted.
                # When echo cancellation is active, the saved WAV is cleaned
                # after stop, so early raw-mic windows would not match it.
                self._incremental.start(self.controller, recognition=self._job.recognition, **gate)
        self.controller.recording_state_changed.emit(True)
        publish_event(
            event_catalog.RECORDING_STARTED, event_catalog.recording_started(self._job)
        )
        with self._job_lock:
            self._previewing = self._job
        self._show_listening(mode, action, profile)
        # Auto-paste copies the user's clipboard so it can put it back.
        # Take that copy while the user speaks instead of in front of the
        # paste; it is queued to the Qt thread and never delays this start.
        # Command Mode reads the selection through the clipboard first,
        # so its snapshot would no longer be the user's.
        if mode == JobMode.DICTATION:
            paste_settings = settings_manager.load_settings((
                SettingsKey.AUTO_PASTE,
                SettingsKey.RESTORE_CLIPBOARD,
            ))
            if (
                SettingsKey.AUTO_PASTE.read(paste_settings)
                and SettingsKey.RESTORE_CLIPBOARD.read(paste_settings)
            ):
                self.controller.ui_controller.prefetch_clipboard_snapshot()
        return True

    @staticmethod
    def _prepare_backend(backend) -> None:
        """Let an engine that asks for it get ready while its recording is made.

        On a thread of its own, so the recording never waits for it: the API
        engine starts its upload's worker here, which takes over a second.
        """
        if getattr(backend, "prepares_for_transcription", False) is not True:
            return
        threading.Thread(
            target=backend.prepare_for_transcription, name="engine-prepare", daemon=True,
        ).start()

    def _reserve_remote_recording(self, recording: _RemoteRecording) -> None:
        # A delayed worker must never replace a newer capture's reservation.
        # Only these workers take this lock, never a shortcut or the Qt thread.
        with self._reservation_lock:
            if recording.ready.is_set():
                return  # canceled before this worker ran
            try:
                recording_id = recording.backend.reserve_recording()
            except Exception as exc:
                recording.error = str(exc) or "The remote speech host did not respond"
                recording.ready.set()
                with self._capture_lock:
                    if self._remote_recording is recording and not self.has_active_job:
                        message = f"{recording.error} — recording locally"
                        self.controller.status_update.emit(message)
                        self._notify(message)
                return
            with self._job_lock:
                if self._remote_recording is recording:
                    recording.recording_id = recording_id
                    recording.ready.set()
                    return
            # Cancel or microphone failure won the race with the reply.
            if recording_id:
                recording.backend.release_recording(recording_id)

    def _release_remote_recording(self, *, pending_only: bool = False) -> None:
        with self._job_lock:
            recording = self._remote_recording
            if recording is None or (pending_only and recording.ready.is_set()):
                return
            self._remote_recording = None
            recording.ready.set()  # wake any worker waiting on a canceled start
        if recording.recording_id:
            recording.backend.release_recording(recording.recording_id)

    def _can_start_recording(self, *, borrowing: bool = False) -> bool:
        """Whether a recording may start now; the status line says why not."""
        if getattr(self.controller, "_shutting_down", False) is True:
            return False
        if getattr(self.controller, "_backup_in_progress", False) is True:
            self.controller.status_update.emit("Wait for backup or restore preparation to finish")
            return False
        if self._host_update_active():
            self._notify("OpenWhisper is preparing an update. Try again shortly.")
            return False
        readiness = getattr(self.controller, "transcription_readiness_message", None)
        message = readiness() if not borrowing and callable(readiness) else None
        if message:
            self.controller.status_update.emit(message)
            return False
        if self.has_active_job:
            # The status line is out of sight when the window is in the tray
            # or a walkthrough overlay is already up, so the pointer notice
            # is what the user sees.
            self._notify(self._report_busy("starting another recording"))
            return False
        if self.controller.recorder.is_recording:
            return False
        return True

    @property
    def shown_profile(self) -> CleanupProfile | None:
        """The profile the running recording is shown as, or None.

        Standard cleanup counts once it is certain: not while an app's own
        profile or a spoken action may still take the words.
        """
        if self._recording_profile is not None:
            return self._recording_profile
        job = self._job
        if (self._standard_cleanup and not self._auto_profiles
                and job is not None and not job.route):
            return STANDARD_CLEANUP
        return None

    def _resolve_auto_profile(self, job) -> None:
        if job is None or not self._auto_profiles or self._recording_profile:
            return
        snapshot = job.snapshot()
        if snapshot is not None:
            self._recording_profile = automatic_profile(self._auto_profiles, snapshot.identity)
            if self._recording_profile is None:
                self._profile_settings = None
                self._auto_profiles = ()

    def _recording_format(self, profile_id: str, mode: str, action_id: str, route: str, source: str):
        """``(action, settings, profile, route)`` for a new recording, or None after saying why not."""
        action = None
        settings = None
        if mode == JobMode.ACTION:
            action, settings = self._action_for_recording(action_id)
            if action is None:
                self.controller.status_update.emit("That action no longer exists")
                return None
            # The action's own shaping decides the format.
            profile_id = action.profile_id()
        elif mode == JobMode.DICTATION and not profile_id and not route:
            route, settings = self._dictation_settings()
            # The normal shortcut has no widget to pass the explicit Quick
            # Record selection. Read it from the same snapshot as app rules.
            if source == "hotkey" and settings:
                selected = SettingsKey.QUICK_RECORD_PROFILE.read(settings)
                if selected:
                    manual = find_cleanup_profile(settings, selected)
                    if manual is not None:
                        return action, settings, manual, ""
        if profile_id and settings is None:
            settings = settings_manager.load_all_settings()
        # Loaded above whenever there is a profile to find.
        profile = (recording_profile(settings, profile_id)
                   if profile_id and settings is not None else None)
        if profile_id and profile is None:
            self.controller.status_update.emit("Cleanup profile no longer exists")
            return None
        return action, settings, profile, route

    def _recording_cue(self, cue: str, settings: dict | None = None) -> None:
        """Optional feedback must never interrupt capture, cancellation or delivery."""
        # Meeting Mode captures system audio, including our own sounds.
        if self._play_cue is None or self._meeting_mode or getattr(self.controller, "_shutting_down", False) is True:
            return
        try:
            key = SettingsKey.RECORDING_SOUNDS
            if settings is None:
                settings = settings_manager.load_settings((key,))
            if key.read(settings):
                self._play_cue(cue)
        except Exception:
            logger.warning("Could not play recording cue %s", cue, exc_info=True)

    def _show_listening(self, mode: str, action, profile) -> None:
        if mode == JobMode.COMMAND:
            self.controller.overlay_state_update.emit(OverlayState.COMMAND_LISTENING)
            self.controller.status_update.emit("Command Mode · Listening...")
        elif action is not None:
            self.controller.overlay_state_update.emit(OverlayState.RECORDING)
            self.controller.status_update.emit(f"{action.name} · Listening...")
        elif self._meeting_mode:
            self.controller.overlay_state_update.emit(OverlayState.RECORDING)
            self.controller.status_update.emit(f"Quick Record · {self._meeting_mode.title()}…")
        elif mode == JobMode.WALKTHROUGH:
            self.controller.overlay_state_update.emit(OverlayState.WALKTHROUGH_RECORDING)
            self.controller.status_update.emit(f"{WALKTHROUGH_LABEL} · Recording...")
        else:
            self.controller.overlay_state_update.emit(OverlayState.RECORDING)
            self.controller.status_update.emit(
                f"Recording · {profile.name}..." if profile else "Recording..."
            )

    def _report_start_failure(self) -> None:
        self._job = None
        reason = getattr(
            self.controller.recorder, "last_start_error", None
        ) or "Could not open the audio stream"
        logger.error("Failed to start recording: %s", reason)
        self.controller.ui_controller.discard_clipboard_prefetch()
        self.controller.recording_state_changed.emit(False)
        self.controller.overlay_state_update.emit(OverlayState.NONE)
        self.controller.status_update.emit(f"Failed to start recording: {reason}")

    def stop_recording(self) -> None:
        """Stop audio recording and start transcription."""
        requested_at = time.monotonic()
        with self._capture_lock:
            self._stop_recording(requested_at)

    def _stop_recording(self, requested_at: float | None = None) -> None:
        if requested_at is None:
            requested_at = time.monotonic()
        # A second toggle or late key release can arrive during post-roll,
        # while the recorder is still marked active. Only the first Stop
        # owns the preview, meeting decoder and remote reservation.
        if self.has_active_job:
            return
        if self.controller.recorder.capture_canceled is True:
            # A cancel already discarded this capture and the stream is only
            # closing; a stop now (the record hotkey, or a push-and-hold
            # release) must not claim a job and transcribe what is left.
            logger.info("Stop ignored: this recording was canceled")
            return
        with self._job_lock:
            walkthrough = self._walkthrough
        if walkthrough is not None:
            # No screenshot may land after the audio it belongs in has ended.
            walkthrough.close()
        if self._streaming_state.enabled:
            # Dismiss preview overlay immediately so the classic waveform
            # processing/transcribing states are the only post-stop UI.
            self.controller.streaming_runtime.streaming_overlay_hide.emit()

        self._state.streaming_text = ""
        self.controller.streaming_runtime.begin_stop_streaming_session()

        if not self.controller.recorder.stop_recording():
            self._forget_recording()
            if walkthrough is not None:
                self.controller.recording_state_changed.emit(False)
            self.controller.overlay_state_update.emit(OverlayState.NONE)
            self.controller.status_update.emit("Failed to stop recording")
            return

        # Acknowledge Stop before post-roll, saving and transcription.
        self._recording_cue("finish")
        self.controller.recording_state_changed.emit(False)
        self.controller.overlay_state_update.emit(
            OverlayState.NONE if walkthrough is not None else OverlayState.PROCESSING
        )
        self.controller.status_update.emit("Processing...")
        # Where the paste will land: read now, while the recording is
        # transcribed, not when the user began speaking.
        # Text read from another window must not shape a paste into the original.
        job = self._job
        if (job is not None and job.window_target is not None and job.reads_caret
                and not window_target.is_foreground(job.window_target)):
            self._job = dataclasses.replace(job, reads_caret=False)
        self._job = dictation_pipeline.read_caret(self._job)
        # Keep stop_to_result_s comparable with previous reports. The new
        # stop_to_paste_s includes the stop handler and caret lookup, too.
        processing_at = time.monotonic()
        try:
            duration = self.controller.recorder.get_recording_duration()
        except Exception:
            logger.warning("Recording duration unavailable", exc_info=True)
            duration = None
        self._end_preview()
        publish_event(
            event_catalog.RECORDING_STOPPED,
            event_catalog.recording_stopped(self._job, duration),
        )

        # Reserve the workflow before post-roll/save work.  Once the recorder
        # flips to inactive, an upload can arrive from another UI thread; a
        # late claim would let it take the slot and could make this path clear
        # or overwrite that upload's metadata on an error.
        if not self._claim_job(self._job):
            # Nothing will transcribe it, so for listeners it ends here.
            publish_event(
                event_catalog.RECORDING_CANCELED, event_catalog.recording_canceled(self._job)
            )
            self._forget_recording()
            self._report_busy("processing this recording")
            self.controller.overlay_state_update.emit(OverlayState.NONE)
            return

        # Only a successful claim may install timings for the worker's result.
        self._stop_timing = _StopTiming(requested_at, processing_at)
        # Everything left is blocking: capture keeps running for
        # POST_ROLL_MS after the stop request, so waiting it out here would
        # freeze the Qt thread for over a second — exactly while the
        # "Processing" overlay is meant to be animating — and the WAV write
        # follows it. Both go to a worker; the job slot claimed above is what
        # keeps a second recording or upload out in the meantime.
        self.controller.executor.submit(self.finish_recording_job)

    def finish_recording_job(self) -> None:
        """Post-roll wait, WAV write, and transcription, off the Qt thread.

        Runs on an executor worker, so every UI report here goes through a
        signal. Owns the job slot claimed by ``stop_recording`` and must
        release it on every exit — ``on_transcription_error`` does that for
        the failure paths.
        """
        try:
            stop_completed = False
            echo_reference = None
            try:
                stop_completed = bool(
                    self.controller.recorder.wait_for_stop_completion()
                )
            finally:
                echo_reference = self._stop_echo_capture(
                    discard=self._cancel_requested.is_set()
                )
                # The window preview stops without decoding its unfinished
                # window, so the final decode starts at once; that window is
                # decoded only if the transcript comes back empty (see
                # _complete_preview_fallback). A native stream still flushes
                # here, which can block, so this stays off Qt.
                if not self._meeting_mode:
                    self._state.streaming_text = (
                        self.controller.streaming_runtime.stop_streaming_session()
                    )
                if not self._meeting_mode and echo_reference is None:
                    self._incremental.keep_stream_final(
                        self.controller.streaming_runtime.finished_stream(),
                        self.controller.recorder.get_recording_duration(),
                    )

            if self._cancel_requested.is_set():
                # Cancel landed during post-roll: _cancel_recording discarded
                # the capture, and transcribing what is left would paste audio
                # the user had just thrown away.
                self._abandon_canceled_job("during post-roll")
                return

            file_size = self._saved_recording_size(stop_completed)
            if file_size is None:
                return

            if echo_reference is not None:
                self._apply_echo_cancellation(config.RECORDED_AUDIO_FILE, echo_reference)
                if os.path.exists(config.RECORDED_AUDIO_FILE):
                    file_size = os.path.getsize(config.RECORDED_AUDIO_FILE)

            self._state.audio_path = config.RECORDED_AUDIO_FILE
            # A partial capture or an unavailable engine can end this job before
            # decoding starts. Keep the WAV with the screenshots first.
            with self._job_lock:
                walkthrough = self._walkthrough
            if walkthrough is not None:
                try:
                    walkthrough.preserve_audio(config.RECORDED_AUDIO_FILE)
                except OSError:
                    logger.exception("Could not keep the walkthrough's recovery audio")
            self._state.audio_duration = (
                self.controller.recorder.get_recording_duration()
            )
            self._state.file_size = file_size
            # Linux resolves the foreground window asynchronously.
            self._resolve_auto_profile(self._active_job)
            self._state.source_name = self._recording_source_name(self._active_job)

            capture_error = getattr(self.controller.recorder, 'last_capture_error', None)
            if isinstance(capture_error, str) and capture_error:
                self.controller.transcription_failed.emit(capture_error)
                return

            # A short capture can finish before its host replies. Keep the
            # saved WAV for the usual History retry if the host refused it.
            recording = self._remote_recording
            if recording is not None:
                recording.ready.wait()
            if self._cancel_requested.is_set():
                # Cancel landed while the preview stopped or the WAV saved,
                # when no engine was running for _cancel to interrupt.
                self._abandon_canceled_job("before transcription")
                return

            if recording is not None and recording.error:
                self.controller.transcription_failed.emit(recording.error)
                return

            logger.info(
                "Transcription started. Duration: "
                f"{self.controller.recorder.get_recording_duration():.2f}s"
            )
            self._run_transcription_job(config.RECORDED_AUDIO_FILE)
        except Exception as exc:
            logger.error(f"Failed to start transcription: {exc}", exc_info=True)
            self.controller.transcription_failed.emit(_start_failure_message(exc))

    def _saved_recording_size(self, stop_completed: bool) -> Optional[int]:
        """Save the stopped capture; its file size, or None after reporting why not."""
        if not stop_completed:
            message = (
                "Recording did not finish stopping; captured audio was "
                "kept for recovery."
            )
            fail_capture = getattr(self.controller.recorder, '_fail_capture', None)
            if callable(fail_capture):
                fail_capture(message)
            self.controller.transcription_failed.emit(message)
            return None

        if not self.controller.recorder.has_recording_data():
            logger.error("No recording data available")
            self.controller.transcription_failed.emit(
                getattr(self.controller.recorder, 'last_capture_error', None)
                or "No audio data recorded"
            )
            return None

        if not self.controller.recorder.save_recording(allow_incomplete=True):
            logger.error("Failed to save recording")
            self.controller.transcription_failed.emit(
                getattr(self.controller.recorder, 'last_capture_error', None)
                or "Failed to save audio file; recovery copy kept"
            )
            return None

        if not os.path.exists(config.RECORDED_AUDIO_FILE):
            logger.error(f"Audio file not found: {config.RECORDED_AUDIO_FILE}")
            self.controller.transcription_failed.emit("Audio file not created")
            return None

        file_size = os.path.getsize(config.RECORDED_AUDIO_FILE)
        logger.info(f"Audio file size: {file_size} bytes")
        if file_size < MIN_RECORDING_BYTES:
            logger.error(f"Audio file too small: {file_size} bytes")
            self.controller.transcription_failed.emit("Audio file is empty or corrupted")
            return None
        return file_size

    def _recording_source_name(self, job) -> str:
        """The history source name for a recorded job."""
        if job is not None and job.mode == JobMode.COMMAND:
            return "Command Mode"
        if job is not None and job.mode == JobMode.ACTION:
            return self._action_source_name(job)
        if job is not None and job.mode == JobMode.WALKTHROUGH:
            return WALKTHROUGH_LABEL
        # Standard cleanup reads the same however it was started.
        if self._recording_profile and not is_standard_cleanup(self._recording_profile):
            return f"Quick Record · {self._recording_profile.name}"
        return "Quick Record"

    def _run_transcription_job(self, audio_path: str) -> None:
        """Start a recording's final pass or a History retry on a worker."""
        try:
            self._raise_if_canceled()
            job = self._active_job
            backend = self.controller.current_backend
            if (backend is not None and getattr(backend, "is_remote", False) is True
                    and not backend.is_available()
                    and (job is None or job.mode == JobMode.DICTATION)):
                self._retry_remote_for_recording(backend)
            elif self._meeting_asr is None:
                self._require_backend_ready()
            self._raise_if_canceled()
            self.transcribe_audio_file(audio_path)
        except Exception as exc:
            logger.error("Failed to start transcription: %s", exc, exc_info=True)
            self.controller.transcription_failed.emit(_start_failure_message(exc))

    def _prepare_recording_retry(self) -> None:
        # Focus may move while we wait. Leave recovered text ready to copy.
        if self._deliver_to_clipboard:
            self._deliver_to_clipboard = False
            self.controller.ui_controller.discard_clipboard_prefetch()

    def _retry_remote_for_recording(self, backend) -> None:
        """Join the controller's reconnects for a bounded time before decoding."""
        if backend.link().state == "unpaired":
            raise EngineNotReadyError(backend.device_info)
        self._prepare_recording_retry()
        deadline = time.monotonic() + REMOTE_RECOVERY_WAIT_S
        attempts = 0
        for delay in REMOTE_RECOVERY_DELAYS_S:
            self._cancel_requested.wait(min(delay, max(0.0, deadline - time.monotonic())))
            self._raise_if_canceled()
            if backend.is_available():
                return
            if time.monotonic() >= deadline:
                break

            attempts += 1
            progress = f"Retrying connection ({attempts}/{len(REMOTE_RECOVERY_DELAYS_S)})..."
            self.controller.transcription_retry_progress.emit(progress)
            self.controller.status_update.emit(progress)
            settled = threading.Event()
            self.controller.remote.retry_for_transcription(settled)
            while not settled.is_set() and not backend.is_available():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                settled.wait(min(0.1, remaining))
                self._raise_if_canceled()
            if backend.is_available():
                return
        if not backend.is_available():
            self._remote_retry_exhausted = True
            count = f"{attempts} reconnect attempt{'s' if attempts != 1 else ''}"
            raise EngineNotReadyError(
                f"Remote engine unavailable after {count}. {backend.device_info}"
            )

    def toggle_recording(self) -> None:
        logger.info(
            f"Toggle recording. Current state: {self.controller.recorder.is_recording}"
        )
        if not self.controller.recorder.is_recording:
            self.start_recording()
        else:
            self.stop_recording()

    def cancel(self) -> bool:
        """Cancel an active recording or transcription, depending on state.

        A job whose result was already delivered (or whose failure was
        reported) only holds the slot while it is saved; it is not canceled.
        Only a job's first Cancel publishes ``recording.canceled`` and shows
        the canceled state; a repeat while it winds down changes nothing.

        Returns:
            True when this or an earlier Cancel is stopping a recording or a
            job; False when there was neither a recording, a job still
            working nor a transcription to cancel.
        """
        with self._capture_lock:
            return self._cancel()

    def _cancel(self) -> bool:
        recorder = self.controller.recorder
        capturing = bool(recorder.is_recording)
        # A capture a Cancel already threw away is only closing its stream.
        discarded = capturing and recorder.capture_canceled is True
        recording = capturing and not discarded
        logger.info(f"Cancel called. Recording: {recording}")
        with self._job_lock:
            # Under the lock _settle reads it with: a job either sees this
            # cancel before it delivers, or was already settled.
            working = self._job_active and (not self._saving or self._has_pending_retries())
            repeat = working and self._cancel_requested.is_set()
            if working:
                # A stop's post-roll, the worker, filters, routing and
                # cleanup each look at it.
                self._cancel_requested.set()
            job = self._active_job if self._job_active else self._job
            live_recording = self._job is not None
        if repeat or (discarded and not working):
            return True  # the first Cancel is already stopping it
        self._cancel_started_at = time.monotonic() if recording or working else 0.0
        if self._cancel_started_at:
            if live_recording:
                self._recording_cue("cancel")
            self._end_preview()
            publish_event(
                event_catalog.RECORDING_CANCELED, event_catalog.recording_canceled(job)
            )

        cancel_state = (OverlayState.WALKTHROUGH_CANCELED
                        if job is not None and job.mode == JobMode.WALKTHROUGH
                        else OverlayState.CANCELING)
        if recording:
            self._cancel_recording(cancel_state)
            return True
        if self.controller.current_backend and self.controller.current_backend.is_transcribing:
            self._cancel_transcription(cancel_state)
            return True
        if working:
            # The mic can already be closed while the preview and final
            # pass are waiting for permission to send their first audio.
            self._release_remote_recording(pending_only=True)
            self.controller.overlay_state_update.emit(cancel_state)
            self.controller.status_update.emit("Canceled")
        return working

    def _cancel_recording(self, cancel_state: OverlayState) -> None:
        self.controller.streaming_runtime.cancel_streaming_session()
        self._discard_echo_capture()
        self._incremental.discard()
        # Listeners can't yet read the cancel from the recorder: a walkthrough
        # must drop, not keep, a screenshot still being drawn.
        self.canceling_recording = True
        try:
            self.controller.recording_state_changed.emit(False)
        finally:
            self.canceling_recording = False
        self.controller.recorder.cancel_recording()
        self.controller.ui_controller.discard_clipboard_prefetch()
        self._end_walkthrough(keep=False)
        self._forget_recording()
        self.controller.overlay_state_update.emit(cancel_state)
        self.controller.status_update.emit("Recording canceled")
        logger.info("Recording canceled")
        if not self.has_active_job and self._cancel_started_at:
            from services.system.diagnostics import record_metrics
            record_metrics(cancel_s=time.monotonic() - self._cancel_started_at)
            self._cancel_started_at = 0.0

    def _cancel_transcription(self, cancel_state: OverlayState) -> None:
        backend = self.controller.current_backend
        if backend is not None:
            backend.cancel_transcription()
        self.controller.overlay_state_update.emit(cancel_state)
        self.controller.status_update.emit("Transcription canceled")
        logger.info("Transcription canceled")

    def _has_pending_retries(self) -> bool:
        return self._retry_batch is not None and self._retry_batch.pending

    def retry_recordings(self, entry_ids: tuple[str, ...]) -> None:
        """Retry the selected History rows serially, without clipboard delivery."""
        if not entry_ids:
            return
        if self.controller.is_meeting_active():
            self.controller.status_update.emit("End Meeting Mode before retrying recordings")
            return
        if not self._claim_job(require_idle_recorder=True):
            self._report_busy("retrying recordings")
            return
        self._forget_recording()
        self._clear_pending_audio_metadata()
        self._retry_batch = _RetryBatch(tuple(dict.fromkeys(entry_ids)))
        self._submit_next_retry(self._retry_batch)

    def _submit_next_retry(self, batch: _RetryBatch) -> None:
        entry_id = batch.entry_ids[batch.position]
        batch.position += 1
        self._deliver_to_clipboard = False
        self._retranscription = True
        self.controller.ui_controller.set_retry_progress(batch.position, len(batch.entry_ids))
        self.controller.overlay_state_update.emit(OverlayState.PROCESSING)
        self.controller.status_update.emit(
            f"Retrying recording {batch.position} of {len(batch.entry_ids)}…"
        )
        try:
            self.controller.executor.submit(self._run_retry, entry_id)
        except Exception as exc:
            self._retry_batch = None
            self.controller.ui_controller.set_retry_progress(0, 0)
            self.on_transcription_error(_start_failure_message(exc))

    def _run_retry(self, entry_id: str) -> None:
        # A queued row may have been kept, discarded, or already resolved.
        # A stale path must never fall through to ordinary re-transcription.
        try:
            self._raise_if_canceled()
            failed = history_manager.get_entry_by_id(entry_id)
            if (failed is None or failed.entry_kind != FAILED_RECORDING_KIND
                    or failed.origin_device_id is not None or failed.retry_kept):
                raise ValueError("Recording is no longer in Needs retry")
            path = history_manager.get_recording_path(failed.audio_file or "")
            if not path or not os.path.isfile(path):
                raise FileNotFoundError("Saved recording is unavailable")
            self._state.file_size = os.path.getsize(path)
            self._state.audio_duration = failed.audio_duration
            self._state.source_name = failed.source_name
            self._retry_entry_id = failed.id
        except Exception as exc:
            self.controller.transcription_failed.emit(str(exc))
            return
        self._run_transcription_job(path)

    def retranscribe_audio(self, audio_path: str) -> None:
        """Re-transcribe a saved recording."""
        if self.controller.is_meeting_active():
            self.controller.status_update.emit(
                "Meeting Mode is active — end it before retranscribing"
            )
            return
        if not os.path.exists(audio_path):
            logger.error(
                f"Audio file not found for re-transcription: {audio_path}"
            )
            self.controller.overlay_state_update.emit(OverlayState.NONE)
            self.controller.status_update.emit("Error: Audio file not found")
            return
        if self.controller.recorder.is_recording:
            self._report_busy("re-transcribing audio")
            return
        if not self._claim_job(require_idle_recorder=True):
            self._report_busy("re-transcribing audio")
            return
        self._forget_recording()

        logger.info("Re-transcribing audio file: %s", audio_path)
        self._retranscription = True
        self._state.audio_path = None
        self._state.source_name = os.path.basename(audio_path)
        self.controller.overlay_state_update.emit(OverlayState.PROCESSING)
        self.controller.status_update.emit("Processing...")

        try:
            failed = history_manager.failed_recording_for_path(audio_path)
            self._state.file_size = os.path.getsize(audio_path)
            self._state.audio_duration = failed.audio_duration if failed else None
            if failed:
                self._retry_entry_id = failed.id
                self._state.source_name = failed.source_name
                self._deliver_to_clipboard = False
                self.controller.executor.submit(self._run_transcription_job, audio_path)
            else:
                self._submit_transcription_job(audio_path)
        except Exception as exc:
            logger.error(f"Failed to start re-transcription: {exc}", exc_info=True)
            self.on_transcription_error(_start_failure_message(exc))

    def recover_walkthrough(self, folder) -> str | None:
        """Finish an interrupted walkthrough through the usual job and cancellation path."""
        import wave
        from pathlib import Path
        from services.walkthrough.library import recovery_session

        if self.has_active_job or self.controller.is_meeting_active() or self.controller.recorder.is_recording:
            return self._report_busy("recovering a walkthrough")
        if self.writing_up or getattr(self.controller, "_walkthrough_library_busy", False) is True:
            message = "Wait for the walkthrough being saved to finish before recovering one"
            self.controller.status_update.emit(message)
            return message
        try:
            folder = Path(folder)
            session = recovery_session(folder)
            audio = folder / session.audio_name
            with wave.open(str(audio), "rb") as wav:
                duration = wav.getnframes() / wav.getframerate()
            file_size = audio.stat().st_size
        except (EOFError, OSError, ValueError, KeyError, TypeError, wave.Error) as exc:
            message = f"Couldn't recover the walkthrough: {exc}"
            self.controller.status_update.emit(message)
            return message
        job = self._begin_job(JobMode.WALKTHROUGH, None, "")
        if not self._claim_job(job, require_idle_recorder=True):
            return self._report_busy("recovering a walkthrough")
        self._forget_recording()
        with self._job_lock:
            self._walkthrough = session
        self._deliver_to_clipboard = True
        self._state.audio_path = None
        self._state.audio_duration = duration
        self._state.file_size = file_size
        self._state.streaming_text = ""
        self._state.source_name = WALKTHROUGH_LABEL
        self.controller.status_update.emit("Recovering walkthrough...")
        try:
            self._submit_transcription_job(str(audio))
        except Exception as exc:
            logger.error("Failed to start walkthrough recovery: %s", exc, exc_info=True)
            message = _start_failure_message(exc)
            self.on_transcription_error(message)
            return message
        return None

    def upload_audio_file(
        self, audio_path: str, duration_seconds: Optional[float] = None, profile_id: str = ""
    ) -> None:
        """Transcribe an uploaded audio file, formatted with a cleanup profile when given."""
        if self.controller.is_meeting_active():
            self.controller.status_update.emit(
                "Meeting Mode is active — end it before uploading audio"
            )
            return
        if not os.path.exists(audio_path):
            logger.error(f"Uploaded audio file not found: {audio_path}")
            self.controller.overlay_state_update.emit(OverlayState.NONE)
            self.controller.status_update.emit("Error: Audio file not found")
            return
        if self.controller.recorder.is_recording:
            self._report_busy("uploading audio")
            return
        if not self._claim_job(require_idle_recorder=True):
            self._report_busy("uploading audio")
            return
        self._forget_recording()
        self._use_upload_profile(profile_id)

        logger.info(f"Processing uploaded audio file: {audio_path}")
        self._deliver_to_clipboard = False
        self._state.audio_path = None
        self._state.source_name = os.path.basename(audio_path)
        self.controller.overlay_state_update.emit(OverlayState.PROCESSING)
        self.controller.status_update.emit("Processing uploaded file...")

        try:
            self._state.file_size = os.path.getsize(audio_path)
            self._state.audio_duration = duration_seconds
            self._submit_transcription_job(audio_path)
        except Exception as exc:
            logger.error(f"Failed to process uploaded audio: {exc}", exc_info=True)
            self.on_transcription_error(_start_failure_message(exc))

    def _use_upload_profile(self, profile_id: str) -> None:
        """Format the upload that just claimed the job with a profile, if one was picked."""
        if profile_id:
            self._recording_profile = recording_profile(
                settings_manager.load_all_settings(), profile_id
            )

    def upload_audio_files(self, request: BatchUploadRequest) -> None:
        """Transcribe several uploaded files as one job.

        The job slot is held for the whole batch and the files run one after
        another, because the audio processor's temp files are global and the
        executor is shared with model loads. A single file takes the ordinary
        upload path so its behavior is unchanged.
        """
        if not request.items:
            self.controller.status_update.emit("No audio files to transcribe")
            return
        if len(request.items) == 1:
            item = request.items[0]
            self.upload_audio_file(
                item.audio_path, item.duration_seconds, profile_id=request.profile_id
            )
            return
        if self.controller.is_meeting_active():
            self.controller.status_update.emit(
                "Meeting Mode is active — end it before uploading audio"
            )
            return
        for item in request.items:
            if not os.path.exists(item.audio_path):
                logger.error(f"Uploaded audio file not found: {item.audio_path}")
                self.controller.overlay_state_update.emit(OverlayState.NONE)
                self.controller.status_update.emit(
                    f"Error: Audio file not found: {item.source_name}"
                )
                return
        if self.controller.recorder.is_recording:
            self._report_busy("uploading audio")
            return
        if not self._claim_job(require_idle_recorder=True):
            self._report_busy("uploading audio")
            return
        self._forget_recording()
        self._use_upload_profile(request.profile_id)

        logger.info("Processing %d uploaded audio files", len(request.items))
        self._deliver_to_clipboard = False
        # Batches carry their metadata in the request and result objects; the
        # one-shot _pending_* slots stay empty so nothing stale leaks into a
        # later single-file job.
        self._clear_pending_audio_metadata()
        self.controller.overlay_state_update.emit(OverlayState.PROCESSING)
        self.controller.status_update.emit(
            f"Processing {len(request.items)} uploaded files..."
        )
        try:
            self._require_backend_ready()
            self.controller.executor.submit(self.transcribe_batch, request)
        except Exception as exc:
            logger.error(f"Failed to process uploaded audio files: {exc}", exc_info=True)
            self.on_transcription_error(_start_failure_message(exc))

    def transcribe_batch(self, request: BatchUploadRequest) -> None:
        """Worker for a multi-file upload; strictly serial."""
        started = time.time()
        total = len(request.items)
        results: list[BatchItemResult] = []
        raw_parts: list[str] = []
        canceled = False
        try:
            for position, item in enumerate(request.items, start=1):
                if self._cancel_requested.is_set():
                    canceled = True
                    break
                self.controller.batch_progress.emit(
                    position, total, item.source_name
                )
                item_started = time.time()
                file_size = self._file_size_or_none(item.audio_path)
                try:
                    raw = self._transcribe_path(item.audio_path)
                except Exception as exc:
                    if self._cancel_requested.is_set():
                        canceled = True
                        break
                    if request.combine:
                        # One missing part invalidates a stitched transcript.
                        raise
                    logger.error(
                        "Batch file %s failed: %s", item.source_name, exc, exc_info=True
                    )
                    results.append(
                        BatchItemResult(
                            item,
                            error=str(exc),
                            elapsed_s=time.time() - item_started,
                            file_size=file_size,
                        )
                    )
                    self.controller.batch_item_finished.emit(position, False, "")
                    continue

                item_asr_elapsed = time.time() - item_started
                # A combined job has one transcript, so its rows get no text
                # of their own: the per-file ASR is an unfinished part of it.
                own_transcript = ""
                if request.combine:
                    raw_parts.append(raw)
                    results.append(
                        BatchItemResult(
                            item,
                            text=raw,
                            elapsed_s=item_asr_elapsed,
                            file_size=file_size,
                        )
                    )
                else:
                    fixed, raw_text, info = self._maybe_cleanup_transcript(
                        raw, batch_context=request.batch_context(item)
                    )
                    item_cleanup_elapsed = (
                        info.elapsed_s if info is not None else 0.0
                    )
                    results.append(
                        BatchItemResult(
                            item,
                            text=fixed,
                            raw_text=raw_text,
                            cleanup_provider=info.provider if info else None,
                            cleanup_model=info.model if info else None,
                            elapsed_s=item_asr_elapsed,
                            cleanup_elapsed_s=item_cleanup_elapsed,
                            file_size=file_size,
                        )
                    )
                    own_transcript = fixed.strip()
                self.controller.batch_item_finished.emit(
                    position, True, own_transcript
                )

            total_elapsed = time.time() - started
            total_transcription_time = sum(r.elapsed_s for r in results)
            if request.combine:
                if canceled:
                    self.controller.transcription_failed.emit(
                        "Transcription canceled"
                    )
                    return
                joined = join_raw_parts(raw_parts)
                fixed, raw_text, info = self._maybe_cleanup_transcript(
                    joined,
                    batch_context=request.batch_context(),
                    timeout_s=config.TRANSCRIPT_BATCH_CLEANUP_TIMEOUT_S,
                )
                combined_cleanup_elapsed = (
                    info.elapsed_s if info is not None else 0.0
                )
                result = BatchResult(
                    request=request,
                    items=tuple(results),
                    combined_text=fixed,
                    combined_raw_text=raw_text,
                    combined_cleanup_provider=info.provider if info else None,
                    combined_cleanup_model=info.model if info else None,
                    cleanup_error=self._last_cleanup_failure,
                    total_elapsed_s=total_elapsed,
                    transcription_time_s=total_transcription_time,
                    cleanup_time_s=combined_cleanup_elapsed,
                )
            else:
                total_cleanup_time = sum(r.cleanup_elapsed_s for r in results)
                result = BatchResult(
                    request=request,
                    items=tuple(results),
                    total_elapsed_s=total_elapsed,
                    transcription_time_s=total_transcription_time,
                    cleanup_time_s=total_cleanup_time,
                )
            self.controller.batch_completed.emit(result)
        except Exception as exc:
            logger.error(f"Batch transcription failed: {exc}", exc_info=True)
            self.controller.transcription_failed.emit(str(exc))

    @staticmethod
    def _file_size_or_none(audio_path: str) -> Optional[int]:
        try:
            return os.path.getsize(audio_path)
        except OSError:
            return None

    def _transcribe_path(self, audio_path: str) -> str:
        """ASR for one file of a batch, on the worker thread."""
        backend = self.controller.current_backend
        if backend is None:
            raise RuntimeError("No transcription backend is configured")
        self.controller.overlay_state_update.emit(OverlayState.PROCESSING)
        self._announce_transcription(backend, audio_path)
        return str(backend.transcribe(audio_path))

    def _announce_transcription(self, backend, audio_path: str) -> None:
        """Show the stage a file starts in, from the worker thread.

        A backend that splits this file (the OpenAI API, over its upload
        limit) starts with the large-file notice, and reports the steps after
        it through ``report_backend_progress``; every other file goes straight
        to transcribing, whatever its size.
        """
        probe = getattr(backend, "large_file_size_mb", None)
        file_size_mb = probe(audio_path) if probe is not None else None
        if file_size_mb is None:
            self.controller.overlay_state_update.emit(OverlayState.TRANSCRIBING)
            self.controller.status_update.emit("Transcribing...")
            return
        logger.info(f"Large file ({file_size_mb:.2f} MB), backend splits it")
        self.controller.large_file_detected.emit(file_size_mb)
        self.controller.status_update.emit(
            f"Splitting large file ({file_size_mb:.1f} MB)..."
        )

    def report_decode_position(self, fraction: float) -> None:
        """How far the current work stage is: echo removal while Processing,
        then the backend's ``on_position`` while it transcribes."""
        job = self._active_job
        # A walkthrough decodes one section at a time, so a section's own
        # position would run the bar back and forth. Uploads and
        # retranscriptions hold the slot without a job.
        if job is not None and job.mode == JobMode.WALKTHROUGH:
            return
        self.controller.transcription_position.emit(fraction)

    def report_backend_progress(
        self, message: str, transcribing: bool = False
    ) -> None:
        """A backend's step inside ``transcribe`` (its ``on_progress``)."""
        job = self._active_job
        if transcribing and (job is None or job.mode != JobMode.WALKTHROUGH):
            self.controller.overlay_state_update.emit(OverlayState.TRANSCRIBING)
        self.controller.status_update.emit(message)

    def on_batch_complete(self, result: BatchResult) -> None:
        # The files are transcribed; only saving them holds the slot. A
        # Cancel that got here first, while the files ran or after, stopped
        # whatever was left: what was done is kept, and the status says so.
        canceled = self._settle()
        request = result.request
        ui = self.controller.ui_controller
        succeeded = [r for r in result.items if r.succeeded]
        saveable = [r for r in succeeded if r.text.strip()]
        if request.combine:
            is_empty = not (result.combined_text or "").strip()
        else:
            is_empty = not saveable
        if canceled and is_empty:
            self.on_transcription_error("Transcription canceled")
            return
        if not request.combine and not succeeded:
            first_error = result.items[0].error if result.items else "no files"
            self.on_transcription_error(
                f"All {len(result.items)} files failed: {first_error}"
            )
            return
        display, raw_display = _batch_display(result, is_empty)

        # The tab treats NONE while it is still running as a failure, so the
        # transcript must land first.
        ui.set_transcript(display, raw=raw_display)
        self.controller.overlay_state_update.emit(OverlayState.NONE)
        ui.set_transcription_stats(
            result.effective_transcription_time_s,
            result.total_duration_seconds,
            result.total_file_size,
            cleanup_time=(
                result.effective_cleanup_time_s
                if result.effective_cleanup_time_s > 0
                else None
            ),
        )

        if is_empty:
            logger.info("Empty batch result; skipping history")
            publish_event(
                event_catalog.TRANSCRIPTION_FAILED,
                event_catalog.transcription_failed(None, event_catalog.FAILURE_NO_SPEECH),
            )
            ui.set_status(EMPTY_ASR_MESSAGE)
            self._finish_job()
            return

        entries = self._batch_history_entries(result, saveable)
        self._publish_batch_completions(entries)
        ui.set_status(_batch_status(result, saveable, canceled=canceled))
        self._queue_history(entries)

    def _batch_history_entries(self, result: BatchResult, saveable: list) -> list[dict]:
        """One history entry for a combined batch, else one per file with words."""
        model_info = self._model_info_for_history()
        if result.request.combine:
            return [dict(
                text=result.combined_text,
                model=model_info,
                source_audio_path=None,
                transcription_time=result.effective_transcription_time_s,
                audio_duration=result.total_duration_seconds,
                file_size=result.total_file_size,
                raw_text=result.combined_raw_text,
                cleanup_provider=result.combined_cleanup_provider,
                cleanup_model=result.combined_cleanup_model,
                source_name=batch_source_name(
                    [r.item.source_name for r in result.items]
                ),
            )]
        return [
            dict(
                text=r.text,
                model=model_info,
                source_audio_path=None,
                transcription_time=r.elapsed_s,
                audio_duration=r.item.duration_seconds,
                file_size=r.file_size,
                raw_text=r.raw_text,
                cleanup_provider=r.cleanup_provider,
                cleanup_model=r.cleanup_model,
                source_name=r.item.source_name,
            )
            for r in saveable
        ]

    def _publish_batch_completions(self, entries: list[dict]) -> None:
        """Add the history context to each entry and publish its completion."""
        context = self._history_context(None, None, live=False)
        for entry in entries:
            entry.update(context)
            # One completion per saved file, as a single upload publishes.
            cleanup = (
                CleanupInfo(entry["cleanup_provider"], entry["cleanup_model"] or "")
                if entry.get("cleanup_provider") else None
            )
            publish_event(
                event_catalog.TRANSCRIPTION_COMPLETED,
                event_catalog.transcription_completed(
                    None, text=entry["text"], raw_text=entry.get("raw_text"), fields=context,
                    cleanup_info=cleanup, audio_s=entry.get("audio_duration"),
                ),
            )

    def _maybe_cleanup_transcript(
        self,
        raw: str,
        batch_context: Optional[str] = None,
        timeout_s: Optional[float] = None,
        *,
        profile=_RECORDING_PROFILE,
    ) -> tuple[str, Optional[str], Optional[CleanupInfo]]:
        """Return fixed text, distinct raw text, and successful cleanup metadata.

        Args:
            raw: ASR text to clean.
            batch_context: The user's description of how a multi-file upload
                fits together, appended to the prompt after the learned rules.
            timeout_s: Per-request timeout override for text far longer than
                a dictation.
            profile: The cleanup profile to format with, or None for none;
                by default the one the recording started with. Routed and
                API-run actions choose theirs after the recording.
        """
        self._last_cleanup_failure = None
        self._delivery_html = ""
        self._spoken_text = ""
        self._stats_counts = {}
        job = self._active_job
        if profile is _RECORDING_PROFILE:
            profile = self._recording_profile
            # A recording's profile keeps the settings it started with.
            settings = self._profile_settings if profile else None
            if settings is None:
                settings = settings_manager.load_all_settings()
        else:
            settings = settings_manager.load_all_settings()
        self._formatting_profile = profile
        # Standard cleanup asked for by name runs even with the switch off, but
        # everything after that treats it as what it is: no profile.
        asked = profile is not None
        if is_standard_cleanup(profile):
            profile = None
        if not raw or not raw.strip():
            return raw, None, None
        # Before the switch below: the dictionary applies with cleanup off,
        # and to uploads and batches too.
        prepared = dictation_pipeline.prepare_text(
            raw, job, settings,
            read_clipboard=lambda: self.controller.ui_controller.snippet_clipboard_text(),
        )
        self._spoken_text = prepared.text
        self._stats_counts = dictation_pipeline.stats_counts(prepared)
        enabled = asked or SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings)
        if not enabled or prepared.skip_cleanup:
            return self._finish_without_cleanup(prepared)

        # Re-apply provider/model each run so Settings model changes take effect
        # without restarting (a provider switch rebuilds the client).
        self._transcript_cleanup.configure(
            resolve_transcript_cleanup_provider(settings),
            resolve_transcript_cleanup_model(settings),
            resolve_transcript_cleanup_reasoning(settings),
        )
        if not self._transcript_cleanup.is_available():
            logger.warning(
                "Transcript cleanup enabled but unavailable; using raw text"
            )
            self._last_cleanup_failure = "cleanup unavailable"
            return self._finish_without_cleanup(prepared)

        if job is None or job.mode != JobMode.WALKTHROUGH:
            self.controller.overlay_state_update.emit(OverlayState.CLEANING)
        self.controller.status_update.emit(
            f"Formatting · {profile.name}..." if profile else "Cleaning up..."
        )
        rules = resolve_transcript_cleanup_rules(settings)
        prompt = dictation_pipeline.compose_cleanup_prompt(
            job=job,
            settings=settings,
            profile=profile,
            rules=rules,
            prepared=prepared,
            batch_context=batch_context,
        )
        cleanup_input = prepared.cleanup_input
        # The dictation path passes no timeout so the call stays identical to
        # the one existing stubs of cleanup() accept.
        extra = {} if timeout_s is None else {"timeout_s": timeout_s}
        cleanup_start = time.time()
        fixed = self._transcript_cleanup.cleanup(
            cleanup_input, system_prompt=prompt, **extra
        )
        cleanup_elapsed = time.time() - cleanup_start
        # A changed transcript also proves cleanup ran, covering stubs that
        # bypass the real cleanup() and never touch last_error.
        cleaned = self._transcript_cleanup.last_error is None or fixed != cleanup_input
        if not cleaned:
            self._last_cleanup_failure = (
                self._transcript_cleanup.last_error or "cleanup failed"
            )
        finished = dictation_pipeline.finish_text(fixed, prepared)
        self._delivery_html = finished.html
        if not finished.ok:
            # The cleanup dropped a snippet, so its output is not used.
            self._last_cleanup_failure = "snippet placeholder lost"
            return finished.text, None, None
        info = (
            CleanupInfo(
                provider=self._transcript_cleanup.provider,
                model=self._transcript_cleanup.model,
                elapsed_s=cleanup_elapsed,
                level=dictation_pipeline.cleanup_level(settings, profile),
            )
            if cleaned
            else None
        )
        if finished.text != finished.raw_text:
            return finished.text, finished.raw_text, info
        return finished.text, None, info

    def _finish_without_cleanup(
        self, prepared: dictation_pipeline.PreparedText,
    ) -> tuple[str, None, None]:
        """The prepared text with its snippets expanded, as no AI ran."""
        finished = dictation_pipeline.finish_text(prepared.cleanup_input, prepared)
        self._delivery_html = finished.html
        return finished.text, None, None

    def transcribe_audio_file(self, audio_path: str) -> None:
        job = self._active_job
        try:
            self._raise_if_canceled()
            if self._state.file_size is None:
                self._state.file_size = os.path.getsize(audio_path)
            backend = self.controller.current_backend
            walkthrough = job is not None and job.mode == JobMode.WALKTHROUGH
            if walkthrough:
                self.controller.status_update.emit("Transcribing walkthrough...")
            else:
                self._announce_transcription(backend, audio_path)
            job, recognition = self._with_final_recognition(job)
            if walkthrough:
                result = self._complete_walkthrough(backend, audio_path, recognition)
            else:
                result = self._decode_and_complete(backend, audio_path, recognition, job)
            self._raise_if_canceled()
            self.controller.transcription_completed.emit(*result)
        except CommandRefused as exc:
            self._refuse(str(exc))
        except Exception as exc:
            logger.error(f"Transcription failed: {exc}", exc_info=True)
            self.controller.transcription_failed.emit(str(exc))

    def _with_final_recognition(self, job: Optional[dictation_pipeline.DictationJob]):
        """``(job, recognition)`` for the final pass, the job updated to match."""
        recognition = self._final_pass_recognition(job)
        if job is not None and recognition is not None and recognition != (
            job.recognition or recognition_context.RecognitionContext()
        ):
            # The language may have been switched since the recording
            # started; history and stats record the one decoded with.
            with self._job_lock:
                if self._active_job is job:
                    job = dataclasses.replace(job, recognition=recognition)
                    self._active_job = job
        return job, recognition

    def _timed_decode(self, backend, decode):
        """``decode()``'s result, with its time kept for the stats line."""
        self._state.start_time = time.time()
        # Windows decoded while recording aren't this pass's time, so
        # only the requests from here on count toward the stats line.
        mark = backend.timing_mark() if getattr(backend, "is_remote", False) else None
        result = decode()
        self._state.elapsed = (
            time.time() - self._state.start_time
        )
        self._state.start_time = None
        if mark is not None:
            self._state.remote_timing = backend.timing_since(mark)
        return result

    def _decode_audio(self, backend, audio_path: str, recognition, job) -> str:
        """Only retry speech recognition, before cleanup or delivery can run."""
        def decode():
            if self._meeting_asr is not None:
                return self._meeting_asr.transcribe_dictation(
                    audio_path, recognition, self._cancel_requested,
                )
            options = {}
            if getattr(backend, "supports_word_timestamps", False) is True:
                from services.automation import filters

                if filters.wants_word_timestamps(job, settings_manager.load_all_settings()):
                    options["word_timestamps"] = True
            return recognition_context.transcribe(
                self._incremental, backend, audio_path, recognition, **options)

        has_saved_audio = self._state.audio_path or self._retry_entry_id
        if not has_saved_audio or (job is not None and job.mode != JobMode.DICTATION):
            return self._timed_decode(backend, decode)

        delays = TRANSCRIPTION_RETRY_DELAYS_S
        for attempt, delay in enumerate(delays, 1):
            try:
                return self._timed_decode(backend, decode)
            except Exception as exc:
                self._raise_if_canceled()
                if not _retryable_decode_error(exc):
                    raise
                logger.warning("Recording decode failed (%s), retrying in %s s", type(exc).__name__, delay)

            self._prepare_recording_retry()
            progress = f"Retrying transcription ({attempt}/{len(delays)})..."
            self.controller.transcription_retry_progress.emit(progress)
            self.controller.status_update.emit(progress)
            self._cancel_requested.wait(delay)
            self._raise_if_canceled()
            if getattr(backend, "is_remote", False) is True and not backend.is_available():
                self._retry_remote_for_recording(backend)
                self._raise_if_canceled()
            self._announce_transcription(backend, audio_path)
            self._raise_if_canceled()
        return self._timed_decode(backend, decode)

    def _decode_and_complete(self, backend, audio_path: str, recognition, job):
        """Decode one recording or file and finish its text; ``(text, raw_text, info)``."""
        raw = self._decode_audio(backend, audio_path, recognition, job)
        if not self._meeting_mode:
            self._complete_preview_fallback(audio_path, raw)
        self._raise_if_canceled()
        if job is not None and job.mode in (JobMode.COMMAND, JobMode.TRANSFORM):
            return self._complete_command(str(raw), job)
        if job is not None:
            return self._complete_live(raw, job)
        return self._maybe_cleanup_transcript(str(raw))

    def _complete_walkthrough(self, backend, audio_path: str, recognition):
        """Decode, clean up and write a walkthrough section by section; worker.

        Returns ``(text, raw_text, info)`` like ``_maybe_cleanup_transcript``:
        the words with a marker where each screenshot sits, for the
        transcript view and History. The document waits on the session for
        ``_deliver``. Each section is cleaned up on its own, so no sentence
        can move across a screenshot.
        """
        from services.walkthrough import finish

        with self._job_lock:
            session = self._walkthrough
        if session is None:
            raise RuntimeError("The walkthrough's screenshots are missing")
        board = session.storyboard()
        shots = list(board.shots)
        texts, notes = self._timed_decode(backend, lambda: finish.transcribe_sections(
            audio_path, board,
            lambda path: str(recognition_context.transcribe(self._incremental, backend, path, recognition)),
            before_each=self._report_section,
        ))
        self._raise_if_canceled()
        cleaned, raws, info = self._clean_sections(texts)
        self._stats_counts = {"shots": len(shots)}
        self._raise_if_canceled()
        if not shots and not any((text or "").strip() for text in cleaned):
            # Nothing was said and nothing was kept: no document to write.
            # It ends like an empty dictation.
            return "", None, info
        self.controller.status_update.emit("Writing the walkthrough...")
        try:
            result = finish.build_documents(
                session, shots, cleaned, raws,
                duration_s=self._state.audio_duration or 0.0,
                notes=notes,
            )
        except OSError as exc:
            # A full disk or a read-only folder loses the document, never the
            # words: they still reach History and the clipboard.
            logger.exception("Could not write the walkthrough document")
            session.document_error = exc.strerror or str(exc)
            text = finish.marked_text(cleaned, len(shots))
            raw = finish.marked_text(raws, len(shots))
            return text, raw if raw != text else None, info
        lost = session.lost_shots
        if lost:
            result = dataclasses.replace(result, lost_shots=lost)
        session.result = result
        session.write_up_input = ([shot.path for shot in shots], list(notes))
        return result.history_text, result.history_raw, info

    @property
    def writing_up(self) -> bool:
        """Whether an AI write-up of a finished walkthrough is running; Qt thread."""
        return self._write_up_cancel is not None

    def _start_write_up(self, session, settings) -> None:
        """Write ``session``'s walkthrough up off the job slot, then copy it; Qt thread.

        The job ended with the as-spoken document, so dictation keeps
        working for the minutes the agent takes. ``notes`` are what the
        user held Hold for note to say; without a write-up nothing reads
        them. A failure or a Cancel keeps the words as spoken and says why.
        """
        from services.settings import (
            resolve_walkthrough_write_up_agent,
            resolve_walkthrough_write_up_instructions,
            resolve_walkthrough_write_up_notes,
        )
        from services.walkthrough import write_up

        result = session.result
        shots, notes = session.write_up_input
        agent = resolve_walkthrough_write_up_agent(settings)
        instructions = resolve_walkthrough_write_up_instructions(settings)
        follow_notes = resolve_walkthrough_write_up_notes(settings)
        cancel = self._write_up_cancel = threading.Event()

        def work():
            try:
                written = write_up.write_up(
                    result, shots, agent=agent, instructions=instructions,
                    follow_notes=follow_notes, notes=notes, cancel_event=cancel,
                )
            except Exception as exc:
                # Whatever stopped it, the walkthrough as spoken is still copied.
                logger.warning("Walkthrough write-up failed: %s", exc, exc_info=True)
                written = dataclasses.replace(result, write_up_error=str(exc) or "failed")
            self.controller.walkthrough_written_up.emit(written)

        self.controller.status_update.emit(
            f"Writing it up with {write_up.agent_name(agent)}...")
        try:
            self.controller.walkthrough_executor.submit(work)
        except RuntimeError as exc:
            # Shutting down: nothing will write it up.
            self.on_walkthrough_written_up(
                dataclasses.replace(result, write_up_error=str(exc)))

    def on_walkthrough_written_up(self, result) -> None:
        """The write-up came back, failed or was canceled: copy what there is; Qt thread."""
        self._write_up_cancel = None
        if getattr(self.controller, "_shutting_down", False) is True:
            return
        from services.automation import catalog, events

        error = getattr(result, "write_up_error", "") or ""
        events.publish(
            catalog.WALKTHROUGH_WRITEUP_COMPLETED,
            catalog.walkthrough_writeup_completed(
                folder_name=result.folder.name,
                number=getattr(result, "number", None),
                ref=getattr(result, "ref", ""),
                ok=not error,
                error=error,
            ),
        )
        self._copy_walkthrough(self.controller.ui_controller, result)

    def cancel_write_up(self) -> bool:
        """Stop the AI write-up in progress; its walkthrough is copied as spoken."""
        cancel = self._write_up_cancel
        if cancel is None:
            return False
        if not cancel.is_set():
            cancel.set()
            self.controller.status_update.emit("Stopping the write-up...")
        return True

    def _report_section(self, index: int, total: int) -> None:
        """Stop a canceled walkthrough between sections, or say which one is next."""
        self._raise_if_canceled()
        if total > 1:
            self.controller.status_update.emit(f"Transcribing section {index} of {total}...")

    def _clean_sections(self, texts):
        """Each section's words after the dictionary, snippets and AI cleanup.

        Returns ``(cleaned, raw, info)``: the finished words, the words
        before AI cleanup, and the first cleanup's CleanupInfo or None.
        """
        cleaned, raws, first_info = [], [], None
        for text in texts:
            self._raise_if_canceled()
            fixed, raw_text, info = self._maybe_cleanup_transcript(text)
            cleaned.append(fixed or "")
            raws.append(raw_text if raw_text is not None else (fixed or ""))
            first_info = first_info or info
        return cleaned, raws, first_info

    def _final_pass_recognition(self, job):
        """The language and vocabulary for ``job``'s final pass, read now.

        None for uploads and other jobs without one, which keep the engine's
        own settings.
        """
        if job is None:
            return None
        try:
            return dictation_pipeline.recognition_for(
                job, settings_manager.load_all_settings()
            )
        except Exception:
            logger.warning("Recognition context unavailable; using the engine's own settings",
                           exc_info=True)
            return None

    def _complete_command(self, raw: str, job):
        """Hand a Command Mode recording's transcript to the command runtime."""
        command_runtime = getattr(self.controller, "command_runtime", None)
        complete = getattr(command_runtime, "complete_recording", None)
        if complete is None:
            raise RuntimeError("Command Mode isn't available")
        return complete(raw, job)

    def _complete_live(self, raw: str, job):
        """Text filters, spoken routing and shaping for a dictation or action; worker.

        Returns ``(text, raw_text, info)`` like ``_maybe_cleanup_transcript``.
        With no filters, no routing and no action this is exactly a
        dictation's cleanup.
        """
        from services.automation.models import AFTER_CLEANUP, BEFORE_CLEANUP

        settings = settings_manager.load_all_settings()
        if job.mode == JobMode.DICTATION and job.route:
            job, text = self._filter_and_route(raw, job, settings)
        else:
            job, text = self._run_filters(BEFORE_CLEANUP, raw, job, settings)
        if text is None:
            return str(raw), None, None
        # Only before-cleanup filters use the decoder's segment timings.
        text = str(text)
        # A Cancel during any stage ends the job here: canceled words never
        # reach the next filter, the judge or cleanup.
        self._raise_if_canceled()
        if job.mode == JobMode.ACTION:
            fixed, raw_text, info = self._shape_action(text, job, settings)
        else:
            fixed, raw_text, info = self._maybe_cleanup_transcript(text)
        if not (fixed or "").strip():
            return fixed, raw_text, info
        self._raise_if_canceled()
        job, final = self._run_filters(AFTER_CLEANUP, fixed, job, settings)
        if final is None or final == fixed:
            return fixed, raw_text, info
        # The rich-text version no longer matches the words.
        self._delivery_html = ""
        return final, (raw_text if raw_text is not None else fixed), info

    def _filter_and_route(self, raw: str, job, settings):
        """``(job, text)`` for a dictation that may be routed; worker.

        The user's saved before-cleanup filters, then routing, then the
        plugins and leased filters on the job as routed. Neither sees
        words routed to an action that wouldn't take a program's words, and
        can't steer where they go. Text None when a filter took over delivery.
        """
        from services.automation.filters import StageRun
        from services.automation.models import BEFORE_CLEANUP

        before = StageRun(BEFORE_CLEANUP, settings, cancel=self._cancel_requested)
        job, text = self._filtered(before.saved, raw, job)
        if text is None:
            return job, None
        self._raise_if_canceled()
        job, text = self._route(text, job, settings)
        self._raise_if_canceled()
        return self._filtered(before.leased, text, job)

    def _run_filters(self, stage: str, text: str, job, settings):
        """``(job, text)`` after ``stage``'s text filters; text None when one
        took over delivery (see ``_filtered``)."""
        from services.automation import filters

        cancel = self._cancel_requested
        return self._filtered(
            lambda text, job: filters.apply(stage, text, job, settings, cancel=cancel),
            text, job,
        )

    def _filtered(self, run, text: str, job):
        """``(job, text)`` after ``run(text, job) -> FilterOutcome``; text None
        when a filter took over delivery.

        A filter takes over by canceling, or by turning words into nothing;
        a transcript that was empty to begin with is no speech, not that.
        The job notes when a plugin or leased filter changed the words
        (DictationJob.program_words). Never raises: a failing filter keeps
        the text (services.automation.filters).
        """
        try:
            outcome = run(text, job)
        except Exception as exc:
            # Type only: a filter's error may quote the dictated text.
            logger.warning("Text filters failed (%s); keeping the text", type(exc).__name__)
            return job, text
        filtered = outcome.text if isinstance(outcome.text, str) else text
        emptied = bool((text or "").strip()) and not filtered.strip()
        if outcome.canceled or emptied:
            with self._job_lock:
                self._filter_canceled = True
            return job, None
        if outcome.program_changed:
            changed = dataclasses.replace(job, changed_by_program=True)
            with self._job_lock:
                if self._active_job is job:
                    self._active_job = changed
            job = changed
        return job, filtered

    def _route(self, text: str, job, settings):
        """``(job, text)``: an ACTION job when the words name an action; worker.

        Anything short of a confident answer leaves the dictation as it is;
        when the judge couldn't answer, the paste says so.
        """
        from services.actions import routing
        from services.actions.model import find_action

        try:
            decision = routing.decide(text, job, settings, cancel=self._cancel_requested)
        except Exception as exc:
            # Type only: the judge's error may quote the dictated text.
            logger.warning("Spoken routing failed (%s); pasting the dictation",
                           type(exc).__name__)
            decision = None
        if decision is not None and decision.failure:
            with self._job_lock:
                self._route_failed = True
            return job, text
        if decision is None:
            return job, text
        action = find_action(settings, decision.action_id)
        if action is None or not action.enabled:
            return job, text
        routed = dataclasses.replace(
            job, mode=JobMode.ACTION, action_id=action.id, routed=True
        )
        with self._job_lock:
            if self._active_job is job:
                self._active_job = routed
        self._state.source_name = f"Action · {action.name}"
        payload = decision.payload if (decision.payload or "").strip() else text
        return routed, payload

    def _shape_action(self, text: str, job, settings):
        """Prepare an action's words the way it asks; worker.

        Never refuses: the words were dictated, so a shaping problem falls
        back to the cleaned words, as a failed cleanup falls back to raw
        text. An action deleted meanwhile still gets them; the action
        runtime says it is gone and copies them.
        """
        from services.actions.model import SHAPING_RAW, find_action

        action = find_action(settings, job.action_id)
        if action is None:
            return self._maybe_cleanup_transcript(text, profile=None)
        if action.shaping == SHAPING_RAW:
            prepared = dictation_pipeline.prepare_text(text, job, settings)
            self._spoken_text = prepared.text
            self._stats_counts = dictation_pipeline.stats_counts(prepared)
            return self._finish_without_cleanup(prepared)
        profile_id = action.profile_id()
        if profile_id:
            recorded = self._recording_profile
            if recorded is not None and recorded.id == profile_id:
                return self._maybe_cleanup_transcript(text)
            return self._maybe_cleanup_transcript(
                text, profile=find_cleanup_profile(settings, profile_id)
            )
        fixed, raw_text, info = self._maybe_cleanup_transcript(text, profile=None)
        transform_id = action.transform_id()
        if not transform_id or not (fixed or "").strip():
            return fixed, raw_text, info
        from services.cleanup.text_transforms import find_transform

        transform = find_transform(settings, transform_id)
        if transform is None:
            self._shaping_notice = (
                "This action's transform no longer exists — sent your cleaned words"
            )
            return fixed, raw_text, info
        self.controller.overlay_state_update.emit(OverlayState.REWRITING)
        try:
            result, _source, rewrite_info = self.controller.command_runtime.rewrite_text(
                fixed, transform.instruction
            )
        except Exception as exc:
            # The cancel ends the rewrite's wait; that is a cancel, not a failure.
            self._raise_if_canceled()
            logger.warning(
                "An action's transform couldn't run (%s); sending the cleaned words",
                type(exc).__name__,
            )
            self._shaping_notice = f"{transform.name} couldn't run — sent your cleaned words"
            return fixed, raw_text, info
        self._delivery_html = ""
        return result, (raw_text if raw_text is not None else fixed), rewrite_info or info

    @staticmethod
    def _action_source_name(job) -> str:
        """History's source name for an action job: ``Action · <name>``."""
        from services.actions.model import find_action

        try:
            action = find_action(settings_manager.load_all_settings(), job.action_id)
        except Exception:
            logger.warning("Action name unavailable for History", exc_info=True)
            action = None
        return f"Action · {action.name}" if action is not None else "Action"

    def run_action_text(self, action_id: str, text: str, *, source: str) -> str:
        """Run a saved action on ``text`` without recording; Qt thread.

        The words take a dictation's path from there: text filters, the
        action's shaping, delivery to the action, and history.

        Returns:
            The job's id, which its events carry.

        Raises:
            ControlError: ``refused``, ``not_found`` or ``busy``, with a
                message to show.
            PermissionDenied: A program (any ``source`` but the user's) asked
                for an action that doesn't take its words without the
                AGENT_PROMPTS permission (``program_words_allowed``).
        """
        from services.actions.model import find_action
        from services.actions.runtime import program_words_allowed
        from services.automation import permissions
        from services.automation.control import BUSY, NOT_FOUND, REFUSED, ControlError

        text = (text or "").strip()
        if not text:
            raise ControlError(REFUSED, "There are no words to send.")
        if self.controller.is_meeting_active():
            raise ControlError(BUSY, "Meeting Mode is active; end the meeting first.")
        settings = settings_manager.load_all_settings()
        action = find_action(settings, action_id)
        if action is None or not action.enabled:
            raise ControlError(NOT_FOUND, "No enabled action has that id.")
        if not event_catalog.user_started(source) and not program_words_allowed(action, settings):
            # A program's words would reach the user's coding agent as a prompt;
            # delivery would refuse them, so say so now.
            raise permissions.PermissionDenied(permissions.AGENT_PROMPTS)
        if not self.controller.action_runtime.accepting():
            raise ControlError(BUSY, "OpenWhisper isn't taking actions right now.")
        job = dictation_pipeline.begin_job(
            JobMode.ACTION, settings, action_id=action.id, source=source,
            include_selection=_reads_selection(action),
        )
        if not self.begin_rewrite_job(job, source_name=f"Action · {action.name}"):
            raise ControlError(BUSY, "OpenWhisper is busy with another recording.")
        self.controller.status_update.emit(f"{action.name}...")
        self.submit_rewrite(lambda: self._complete_live(text, job))
        return job.id

    def _refuse(self, message: str) -> None:
        """Report a command or transform with nothing to paste; worker thread.

        A refusal is not a failed transcription, so a Command Mode
        instruction's audio is not kept: copying it into Recordings would
        push out older dictation audio, and its journal is dropped so the
        next start does not recover it either. Dictated words are never
        dropped this way: any other job keeps its audio like a failure.
        """
        logger.info("Nothing to paste for this command or transform")
        job = self._active_job
        if job is not None and job.mode == JobMode.COMMAND:
            self._drop_instruction_audio()
        with self._job_lock:
            self._refused = True
        self.controller.transcription_failed.emit(message)

    def _drop_instruction_audio(self) -> None:
        pending = self._state.audio_path
        if pending and os.path.abspath(pending) == os.path.abspath(config.RECORDED_AUDIO_FILE):
            acknowledge = getattr(self.controller.recorder, "acknowledge_recording", None)
            if acknowledge:
                try:
                    acknowledge()
                except Exception:
                    logger.exception("Could not drop the Command Mode recording")
        # The held slot keeps other jobs off both until on_transcription_error.
        self._state.audio_path = None

    def _abandon_canceled_job(self, stage: str) -> None:
        """Release a dictation job canceled before any transcript existed.

        ``_cancel`` already showed the canceled state, so this only ends the
        job for listeners, as a cancel ends every job that took the slot,
        and drops what it still holds: its early-decode session, the
        clipboard snapshot taken for the paste, and the pending metadata.
        """
        logger.info("Dictation canceled %s; nothing transcribed", stage)
        publish_event(
            event_catalog.TRANSCRIPTION_FAILED,
            event_catalog.transcription_failed(self._active_job, event_catalog.FAILURE_CANCELED),
        )
        self._incremental.discard()
        self.controller.ui_controller.discard_clipboard_prefetch()
        self._end_walkthrough(keep=False)
        self._clear_pending_audio_metadata()
        self._finish_job()

    def _raise_if_canceled(self) -> None:
        """Stop a job whose cancel arrived while no engine was decoding.

        When the engine is idle (queued behind a preview window, already
        finished, or the cleanup HTTP call is running), ``_cancel`` can only
        set the flag and show "Canceled". Checked before cleanup, so canceled
        text never reaches a cleanup provider, and after it: the flag ends
        cleanup's wait early with the raw text, which must not be pasted into
        whatever has focus. The message matches the one an engine raises
        when canceled mid-decode, so both end the same way.
        """
        if self._cancel_requested.is_set():
            raise RuntimeError("Transcription canceled")

    def _complete_preview_fallback(self, audio_path: str, raw: str) -> None:
        """Finish the live preview's text when this dictation came back empty.

        on_transcription_complete reads the preview only for an empty final
        transcript, so the recording job stopped the preview without decoding
        its last partial window and that window is decoded here, on this
        worker, for just that case. Uploads and retranscriptions never stopped
        a preview of their own; their _pending_audio_path is None.
        """
        if (raw or "").strip() or self._cancel_requested.is_set():
            return
        if self._state.audio_path != audio_path:
            return
        text = self.controller.streaming_runtime.finalize_streaming_text()
        if text:
            self._state.streaming_text = text

    def on_transcription_complete(
        self,
        transcript: str,
        raw_text: Optional[str] = None,
        cleanup_info: Optional[CleanupInfo] = None,
    ) -> None:
        job = self._active_job
        timing = self._stop_timing
        if timing is not None:
            from services.system.diagnostics import record_metrics
            timing.result_at = time.monotonic()
            record_metrics(stop_to_result_s=timing.result_at - timing.processing_at)
        # From here the result is delivered and only saving holds the slot:
        # a later Cancel reaches the actions it ran instead.
        if self._settle():
            # The cancel arrived between the worker's emit and this slot.
            self.on_transcription_error("Transcription canceled")
            return
        is_empty = not (transcript or "").strip()
        preview = ""
        if is_empty:
            preview = (
                getattr(self.controller, "_pending_streaming_text", "") or ""
            ).strip()

        if is_empty and preview:
            # The full pass dropped everything (Whisper's VAD, or an optional
            # engine's quiet-window gate), but the preview heard speech in its
            # short windows. Show that rather than leave the user with nothing
            # — but it is a beam-1 preview with a repeated word at each chunk
            # seam, so it is never written to history and never reaches the
            # clipboard. Recovering the words is worth a rough transcript;
            # pasting one into whatever has focus is not.
            display_text = preview
        else:
            display_text = transcript if not is_empty else EMPTY_ASR_MESSAGE
        self.controller.ui_controller.set_transcript(
            display_text, raw=raw_text
        )
        self.controller.overlay_state_update.emit(OverlayState.NONE)

        transcription_time = getattr(self.controller, "_transcription_elapsed", None)
        self._state.elapsed = None
        if transcription_time is None and self._state.start_time is not None:
            transcription_time = time.time() - self._state.start_time
            self._state.start_time = None
        remote_timing = getattr(self.controller, "_remote_timing", None)
        self._state.remote_timing = None

        cleanup_time = (
            cleanup_info.elapsed_s
            if cleanup_info and cleanup_info.elapsed_s > 0
            else None
        )

        if transcription_time is not None:
            self.controller.ui_controller.set_transcription_stats(
                transcription_time,
                self._state.audio_duration or 0.0,
                self._state.file_size or 0,
                cleanup_time=cleanup_time,
                remote=remote_timing,
            )

        source_name = getattr(self.controller, "_pending_source_name", None)

        if is_empty:
            logger.info(
                "Empty ASR result; skipping history, clipboard, and paste"
            )
            # Listeners saw the recording start; this is how it ended.
            publish_event(
                event_catalog.TRANSCRIPTION_FAILED,
                event_catalog.transcription_failed(job, event_catalog.FAILURE_NO_SPEECH),
            )
            status = EMPTY_PREVIEW_FALLBACK_MESSAGE if preview else EMPTY_ASR_MESSAGE
            if self._retry_entry_id:
                status += " — recording kept in History"
            self.controller.ui_controller.set_status(status)
            self._notify(status)
            if job is not None and job.mode == JobMode.WALKTHROUGH:
                # The column said "Writing it up…"; nothing is coming.
                dismiss = getattr(self.controller.ui_controller, "dismiss_walkthrough_panel", None)
                if callable(dismiss):
                    dismiss()
            self.controller.ui_controller.discard_clipboard_prefetch()
            self._clear_pending_audio_metadata()
            self._finish_job()
            return

        entry: Dict[str, Any] = dict(
                    text=transcript,
                    model=self._model_info_for_history(),
                    source_audio_path=self._state.audio_path,
                    transcription_time=transcription_time,
                    audio_duration=self._state.audio_duration,
                    file_size=self._state.file_size,
                    raw_text=raw_text,
                    cleanup_provider=cleanup_info.provider if cleanup_info else None,
                    cleanup_model=cleanup_info.model if cleanup_info else None,
                    source_name=source_name,
                    # Read by Stats only; history drops them.
                    spoken_text=self._spoken_text or None,
                    stats_counts=self._entry_stats_counts(job),
        )
        # Only a recording's own WAV is dictated live; a re-transcription is
        # delivered like one but read from a file.
        live = bool(self._state.audio_path)
        context = self._history_context(job, cleanup_info, live=live)
        # Lets history.saved name the job; dropped before the entry is saved.
        entry["job_id"] = job.id if job is not None else ""
        publish_event(
            event_catalog.TRANSCRIPTION_COMPLETED,
            event_catalog.transcription_completed(
                job, text=transcript, raw_text=raw_text, fields=context,
                cleanup_info=cleanup_info, audio_s=entry.get("audio_duration"),
            ),
        )

        notice = self._delivery_notice()
        status_suffix = f" — {notice}" if notice else ""
        if not self._deliver_to_clipboard:
            status = "Transcript ready to copy" if live or self._retry_entry_id else "Ready"
            self.controller.ui_controller.set_status(status + status_suffix)
            if live:
                self._notify("Transcript recovered. Ready to copy.", done=True)
            entry.update(context)
            if self._retry_entry_id:
                entry.update(retry_entry_id=self._retry_entry_id, entry_kind=dictation_pipeline.FILE_ENTRY_KIND)
            self._queue_history([entry])
            return
        with self._job_lock:
            filtered_out, self._filter_canceled = self._filter_canceled, False
        if filtered_out:
            self.controller.ui_controller.discard_clipboard_prefetch()
            self.controller.ui_controller.set_status(FILTER_CANCELED_MESSAGE)
            entry.update(context)
            self._queue_history([entry])
            return

        # Deliver immediately; copying retained audio, fsync, and SQLite writes
        # run on a worker while Qt and the target application remain responsive.
        try:
            self._deliver(transcript, job, notice=notice, before_cleanup=raw_text)
            # Only a completed live dictation gets the brief Copy affordance.
            # Uploads, actions, empty preview fallbacks and filtered jobs must
            # never leave their text on the overlay.
            if live and job is not None and job.mode == JobMode.DICTATION:
                show_result = getattr(self.controller.ui_controller, "show_dictation_result", None)
                if show_result is not None:
                    show_result(transcript)
        finally:
            entry.update(context)
            if job is not None and job.mode == JobMode.WALKTHROUGH:
                with self._job_lock:
                    session = self._walkthrough
                wt_result = session.result if session is not None else None
                wt_num = getattr(wt_result, "number", None)
                if type(wt_num) is int and wt_num >= 1:
                    entry["ref_prefix"] = "W"
                    entry["record_number"] = wt_num
            self._queue_history([entry])

    def _delivery_notice(self) -> str:
        """Why the words delivered aren't the ones asked for, or ""; Qt thread."""
        if self._shaping_notice:
            return self._shaping_notice
        profile = self._formatting_profile
        if profile is not None and self._last_cleanup_failure:
            what = profile.name if is_standard_cleanup(profile) else f"{profile.name} formatting"
            return (
                f"{what} failed "
                f"({self._last_cleanup_failure}); using raw transcript"
            )
        return ""

    def _deliver(
        self, transcript: str, job, notice: str = "", before_cleanup: Optional[str] = None
    ) -> None:
        """Put a finished transcript where the user is working.

        ``notice`` says why the words aren't what the user asked for (a
        cleanup or transform that couldn't run), shown with the outcome.
        ``before_cleanup`` is the transcript before AI cleanup changed it, if it
        did; dictionary learning compares the user's corrections with it.
        """
        ui = self.controller.ui_controller
        if job is not None and job.mode == JobMode.ACTION:
            # The words belong to the action, not to the focused app, which
            # shows its own outcome with the notice.
            self.controller.action_runtime.deliver(
                job, transcript, raw_text=before_cleanup, html=self._delivery_html,
                notice=notice,
            )
            return
        if job is not None and job.mode == JobMode.WALKTHROUGH:
            self._deliver_walkthrough(ui, transcript)
            return
        status_suffix = f" — {notice}" if notice else ""
        original = job.window_target if job is not None and job.mode == JobMode.DICTATION else None
        # Only a still-focused Scratchpad may receive internal delivery.
        # Keep the target even if the user has changed their paste settings.
        if original is None or (original.is_self and window_target.is_foreground(original)):
            if self._insert_into_scratchpad(ui, transcript, status_suffix):
                return

        # A command or transform exists to replace text, so it pastes even
        # with auto-paste off, but only into the app it provably started in.
        forced = job is not None and job.mode != JobMode.DICTATION
        target = dictation_pipeline.paste_target(job) if forced else None
        if forced and target != dictation_pipeline.PasteTarget.SAME:
            self._copy_rewrite(ui, transcript, target)
            return

        text = dictation_pipeline.text_for_paste(transcript, job)
        pasted = self._apply_clipboard_and_paste(
            text,
            status_suffix=status_suffix,
            html=dictation_pipeline.html_for_paste(self._delivery_html, transcript, job),
            force_paste=forced,
            original=original,
        )
        if pasted:
            dictation_pipeline.after_paste(job, text, before_cleanup)
        with self._job_lock:
            route_failed = self._route_failed
        if job is not None and job.route == "hotkey":
            # Route by voice pasted instead of routing; say why, since the
            # user asked for a route, not a paste. A dictation that only
            # could have been routed ("auto") stays as quiet as any paste.
            reason = (
                # The judge couldn't answer, which is not the same as no
                # action being named: the words may have been meant for one.
                "Couldn't reach Fast judgments" if route_failed else "No action matched"
            )
            self._notify(f"{reason} — pasted instead" if pasted else reason)
        if forced:
            self._notify_forced_outcome(job, pasted)
        elif not pasted and self._delivery_status != "Ready" + status_suffix:
            self._notify(self._delivery_status)

    def _deliver_walkthrough(self, ui, transcript: str = "") -> None:
        """Copy a finished walkthrough, or write it up first; Qt thread.

        When the document couldn't be written, the words are copied as
        text and History keeps them.
        """
        with self._job_lock:
            session = self._walkthrough
        result = session.result if session is not None else None
        if result is None:
            error = session.document_error if session is not None else ""
            copied = bool(transcript) and ui.copy_files_to_clipboard([], text=transcript)
            if error:
                status = f"Couldn't save the walkthrough document ({error})"
            else:
                status = "Walkthrough finished, but its document is missing"
            if copied:
                status += " — its words are copied and kept in History"
            elif transcript:
                status += " — its words are kept in History"
            ui.set_status(status)
            self._notify(status)
            dismiss = getattr(ui, "dismiss_walkthrough_panel", None)
            if callable(dismiss):
                dismiss()
            return
        settings = settings_manager.load_all_settings()
        if resolve_walkthrough_write_up(settings):
            self._start_write_up(session, settings)
            return
        self._copy_walkthrough(ui, result)

    def _copy_walkthrough(self, ui, result) -> None:
        """Copy a walkthrough's document and show where it is; Qt thread.

        Agent mode with auto-paste uses the shared PDF-then-instructions paste.
        Other formats, and Agent mode with auto-paste off, stay on the clipboard.
        """
        settings = settings_manager.load_all_settings()
        copy_format = resolve_walkthrough_copy_format(settings)
        auto_paste = (copy_format == WalkthroughCopyFormat.AGENT_TASK
                      and SettingsKey.AUTO_PASTE.read(settings))
        target = None
        if auto_paste:
            from services.focus_context import get_service

            # Capture the destination before showing the Ready card. The paste
            # coordinator checks it again before each clipboard paste.
            target = get_service().current_identity()
        files, text = result.clipboard(copy_format)
        copied = ui.copy_files_to_clipboard(files, text=text)
        count = f"{result.shots} screenshot{'' if result.shots == 1 else 's'}"
        if result.write_up_error:
            # Ahead of the rest, so a status line cut short still says it;
            # the Ready card shows the whole reason.
            if auto_paste:
                done = "as spoken; preparing to paste PDF, then instructions"
            elif copied and copy_format == WalkthroughCopyFormat.AGENT_TASK:
                done = "as spoken; paste instructions and drag the PDF"
            else:
                done = "copied as spoken" if copied else "saved as spoken; copying it failed"
            status = f"Write-up failed — {result.name} {done} ({count}): {result.write_up_error}"
        elif copied:
            if auto_paste:
                destination = "preparing to paste PDF, then instructions"
            elif copy_format == WalkthroughCopyFormat.AGENT_TASK:
                destination = "paste the instructions, then drag the PDF into your chat"
            else:
                destination = "paste it into your agent" if text else "paste it where you need it"
            status = f"{result.name} copied ({count}) — {destination}"
        else:
            status = f"{result.name} saved ({count}); copying it failed — drag it from the card"
        if result.lost_shots:
            lost = result.lost_shots
            shots = f"{lost} screenshot" if lost == 1 else f"{lost} screenshots"
            status += f". {shots} couldn't be saved and {'is' if lost == 1 else 'are'} left out"
        ui.set_status(status)
        ui.show_walkthrough_ready(result, copied=copied)
        from services.automation import catalog, events

        events.publish(
            catalog.WALKTHROUGH_FINISHED,
            catalog.walkthrough_finished(
                folder_name=result.folder.name,
                number=getattr(result, "number", None),
                ref=getattr(result, "ref", ""),
                shots=result.shots,
                duration_s=result.duration_s,
                written_up=bool(getattr(result, "written_up", False)),
            ),
        )
        if auto_paste:
            ui.paste_walkthrough(result, target)

    def _insert_into_scratchpad(self, ui, transcript: str, status_suffix: str) -> bool:
        """Add the transcript to the focused Scratchpad, if one takes it."""
        insert = getattr(ui, "insert_into_scratchpad", None)
        if not callable(insert):
            return False
        try:
            inserted = insert(transcript) is True
        except Exception:
            logger.exception("Could not add the transcript to the Scratchpad")
            inserted = False
        if inserted:
            ui.discard_clipboard_prefetch()
            ui.set_status("Ready (Added to Scratchpad)" + status_suffix)
        return inserted

    def _copy_rewrite(self, ui, transcript: str, target) -> None:
        """Copy a command's or transform's words when its app can't be confirmed."""
        ui.discard_clipboard_prefetch()
        if ui.copy_to_clipboard(transcript):
            status = (
                "Rewrite copied — the app changed; paste it where you want"
                if target == dictation_pipeline.PasteTarget.CHANGED else
                "Rewrite copied — couldn't confirm the app; paste it where you want"
            )
        else:
            status = "Transcription complete (copy failed)"
        ui.set_status(status)
        self._notify(status)

    def _notify_forced_outcome(self, job, pasted: bool) -> None:
        if not pasted:
            self._notify(self._delivery_status)
        elif job.selection_text().strip():
            self._notify("Rewritten", done=True)
        else:
            self._notify("Inserted", done=True)

    def _notify(self, text: str, *, done: bool = False) -> None:
        """Show a shortcut's outcome near the pointer; any thread.

        They are run from other apps, where the status line is out of sight.
        A Qt signal hops here from the hotkey thread.
        """
        if not text:
            return
        hop = getattr(self.controller, "notice_requested", None)
        if hop is not None:
            hop.emit(text, done)
            return
        show = getattr(self.controller.ui_controller, "show_notice", None)
        if callable(show):
            show(text, done=done)

    def _entry_stats_counts(self, job) -> dict:
        counts = dict(self._stats_counts)
        if self._retranscription:
            counts["retranscription"] = True
        if job is not None and job.mode == JobMode.ACTION:
            try:
                from services.actions.model import find_action

                action = find_action(settings_manager.load_all_settings(), job.action_id)
                if action is not None:
                    counts["target"] = action.name
            except Exception:
                logger.debug("Action name unavailable for Stats", exc_info=True)
        return counts

    def _history_context(self, job, cleanup_info, *, live: bool) -> dict:
        """The context columns for this job's history entry; never raises."""
        try:
            settings = self._profile_settings or settings_manager.load_all_settings()
            return dictation_pipeline.history_fields(
                job, cleanup_info, live=live, settings=settings
            )
        except Exception:
            logger.warning("History context unavailable; saving without it", exc_info=True)
            return {}

    def _queue_history(self, entries: list[dict]) -> None:
        """Snapshot metadata before queuing; keep the slot until persistence ends.

        Keeping the slot also prevents Quick Record from replacing its WAV while
        the writer copies it. Clipboard delivery and Qt repaint do not wait on IO.
        """
        try:
            self.controller.persistence_executor.submit(self._persist_history, entries)
        except Exception as exc:
            logger.error("Could not queue the history save", exc_info=True)
            self.on_history_persisted(dict(error=f'History could not be saved: {exc}'))

    def _persist_history(self, entries: list[dict]) -> None:
        error = ''
        try:
            for fields in entries:
                # spoken_text and stats_counts feed Stats and job_id names the
                # job in events; none is a history column.
                saved = {key: value for key, value in fields.items()
                         if key not in ('spoken_text', 'stats_counts', 'job_id', 'retry_entry_id')}
                retry_entry_id = fields.get('retry_entry_id')
                if retry_entry_id:
                    for key in ('source_audio_path', 'audio_duration', 'file_size', 'source_name'):
                        saved.pop(key, None)
                    entry = history_manager.complete_failed_recording(retry_entry_id, **saved)
                    if self._retry_batch is not None:
                        self._retry_batch.saved += 1
                else:
                    entry = history_manager.add_entry(**saved)
                record_id = getattr(entry, 'id', None)
                if record_id is not None:
                    publish_event(
                        event_catalog.HISTORY_SAVED,
                        event_catalog.history_saved(
                            fields.get('job_id', ''), record_id, fields.get('entry_kind', ''),
                        ),
                    )
                try:
                    # Stats are a side table: their failure never touches the
                    # saved entry or the status.
                    dictation_pipeline.record_stats(fields, entry)
                except Exception:
                    logger.warning("Could not record dictation stats", exc_info=True)
                source = fields.get('source_audio_path')
                if source and os.path.isfile(source):
                    limited = getattr(entry, 'audio_retention_limited', False) is True
                    if limited:
                        error = ("Transcript saved without audio. Retry or discard failed recordings "
                                 "in History to free space.")
                    if not limited and not getattr(entry, 'audio_file', None):
                        error = 'Transcript saved, but audio could not be retained; recovery copy kept'
                    elif os.path.abspath(source) == os.path.abspath(config.RECORDED_AUDIO_FILE):
                        acknowledge = getattr(self.controller.recorder, 'acknowledge_recording', None)
                        if acknowledge:
                            acknowledge()
        except Exception as exc:
            logger.exception('Failed to save transcription to history')
            error = f'History could not be saved: {exc}. Copy the transcript before closing.'
        self.controller.history_persisted.emit(dict(error=error, refresh=True))

    def on_history_persisted(self, outcome: dict) -> None:
        """Qt slot for persistence completion; failures must not look like success."""
        if path := outcome.get("retry_storage_full"):
            try:
                destination = self.controller.ui_controller.choose_retry_destination()
                if destination is not None:
                    # Keep the recording slot until the worker has finished
                    # reading the one shared Quick Record WAV.
                    self.controller.persistence_executor.submit(
                        self._resolve_retry_storage, path, destination,
                    )
                    return
            except Exception:
                logger.exception("Could not handle full retry storage")
        try:
            if outcome.get("error") and self._retry_batch is not None:
                # Leave the unsaved transcript on screen for manual copying.
                self._retry_batch = None
                self.controller.ui_controller.set_retry_progress(0, 0)
            if outcome.get('refresh'):
                self.controller.ui_controller.refresh_history()
            if outcome.get('error'):
                self.controller.ui_controller.set_status(outcome['error'])
            if outcome.get('notice'):
                if self._remote_retry_exhausted:
                    self.controller.ui_controller.show_transcription_retry_failure(outcome['notice'])
                else:
                    self._notify(outcome['notice'])
        except Exception:
            logger.exception('Could not refresh saved transcription history')
        finally:
            self._clear_pending_audio_metadata()
            self._finish_job()

    def _clear_pending_audio_metadata(self) -> None:
        """Drop one-shot metadata attached to the current transcription job."""
        self._state.audio_path = None
        self._state.audio_duration = None
        self._state.file_size = None
        self._state.source_name = None
        self._state.streaming_text = ""

    def _model_info_for_history(self) -> str:
        if self._meeting_asr is not None:
            return self._meeting_asr.dictation_model_name
        model_info = self.controller._current_model_name
        if self.controller._current_model_name == "local_whisper":
            local_backend = self.controller.transcription_backends.get("local_whisper")
            if local_backend and hasattr(local_backend, "device_info"):
                model_info = f"local_whisper ({local_backend.device_info})"
        from transcriber.optional_backend import LocalSpeechBackend
        if isinstance(self.controller.current_backend, LocalSpeechBackend):
            model_info = f"{model_info} ({self.controller.current_backend.device_info})"
        return model_info

    def _apply_clipboard_and_paste(
        self,
        transcript: str,
        status_suffix: str = "",
        *,
        html: str = "",
        force_paste: bool = False,
        original: Optional[window_target.WindowTarget] = None,
    ) -> bool:
        """Copy and optionally paste only after a successful clipboard write.

        Args:
            transcript: Text to place in the clipboard.
            status_suffix: Appended to whichever outcome status is shown, so a
                batch can report a cleanup fallback without hiding whether the
                paste itself succeeded.
            html: Rich-text alternative pasted with ``transcript``, or "".
            force_paste: Paste even with auto-paste turned off.
            original: Activate and verify this window before pasting; when
                that fails nothing is pasted.

        Returns:
            True when the paste keystroke was sent.
        """
        def _status(text: str) -> None:
            self._delivery_status = text + status_suffix
            self.controller.ui_controller.set_status(self._delivery_status)

        try:
            settings = settings_manager.load_all_settings()
        except Exception:
            if original is None:
                raise
            logger.warning("Could not confirm paste preferences", exc_info=True)
            settings = {}
        # An unreadable file yields {}. Never turn a targeted paste into an
        # ordinary one or assume permission to copy from default settings.
        if original is not None and not SettingsKey.PASTE_INTO_ORIGINAL_WINDOW.read(settings):
            self.controller.ui_controller.discard_clipboard_prefetch()
            _status("Not pasted. Check output settings or copy from History.")
            return False
        copy_clipboard = SettingsKey.COPY_CLIPBOARD.read(settings)
        auto_paste = force_paste or SettingsKey.AUTO_PASTE.read(settings)

        # Synthetic paste posts a key event, which needs macOS Accessibility
        # permission. Without it, degrade to clipboard so the text isn't lost and
        # the user can paste manually with Cmd+V.
        paste_blocked = auto_paste and not is_accessibility_trusted()

        if auto_paste and not paste_blocked:
            # Explicit pastes and rewrites can run independently of dictation.
            timing = None if force_paste else self._stop_timing
            return self._paste_transcript(transcript, settings, html, _status, timing, original)

        # Only a paste consumes the clipboard snapshot prefetched when the
        # recording started (auto-paste may have been turned off since).
        self.controller.ui_controller.discard_clipboard_prefetch()
        should_copy = copy_clipboard or paste_blocked
        copy_ok = False
        if should_copy:
            copy_ok = self._copy_transcript(transcript, html)

        if paste_blocked:
            if copy_ok:
                logger.warning(
                    "Auto-paste skipped: macOS Accessibility permission not granted."
                )
                _status(
                    "Copied to clipboard (⌘V). Set up Accessibility in Settings → Home."
                )
            else:
                _status("Transcription complete (copy failed)")
            return False

        if copy_clipboard and not copy_ok:
            _status("Transcription complete (copy failed)")
            return False

        _status("Ready")
        return False

    def _paste_transcript(
        self, transcript: str, settings, html: str, report, timing: _StopTiming | None,
        original: Optional[window_target.WindowTarget] = None,
    ) -> bool:
        """Stage ``transcript`` on the clipboard and send the paste keystroke.

        ``report`` shows the outcome status. Returns True when the paste was sent.
        """
        ui = self.controller.ui_controller
        held = "Not pasted: original window unavailable. Saved in History"
        if original is not None and not window_target.activate(original):
            logger.info("Paste held: the dictation's window could not be activated")
            ui.discard_clipboard_prefetch()
            if (SettingsKey.COPY_CLIPBOARD.read(settings)
                    and self._copy_transcript(transcript, html)):
                held += " and copied"
            report(held)
            return False
        # Only options that differ from the defaults are passed, so a plain
        # paste stays the one-argument call every UI stand-in takes.
        options: Dict[str, Any] = {}
        if html:
            options["html"] = html
        restore = SettingsKey.RESTORE_CLIPBOARD.read(settings)
        if original is not None:
            options["require_snapshot"] = True
        elif not restore:
            options["restore"] = False
        stage_start = time.monotonic()
        stage = ui.stage_transcript_for_paste(transcript, **options)
        staged_at = time.monotonic()
        if not stage.written:
            logger.error("Failed to copy transcription for auto-paste")
            if original is not None:
                report("Not pasted: clipboard unavailable. Copy from History.")
            else:
                report("Transcription complete (copy failed)")
            return False

        logger.info("Transcription copied to clipboard for auto-paste")

        def _cancel_staged_paste(reason: str) -> None:
            if (SettingsKey.COPY_CLIPBOARD.read(settings)
                    and ui.commit_transcript_clipboard(stage, transcript)):
                reason += " and copied"
            else:
                ui.cancel_transcript_clipboard(stage)
            report(reason)

        # Staging can wait on another process, long enough to switch apps.
        if original is not None:
            if not ui.transcript_still_staged(stage):
                _cancel_staged_paste("Not pasted: clipboard changed. Saved in History")
                return False
            if not window_target.is_foreground(original):
                _cancel_staged_paste(held)
                return False
        try:
            send_paste()
        except Exception as exc:
            logger.error(f"Failed to auto-paste: {exc}", exc_info=True)
            if original is not None:
                _cancel_staged_paste("Auto-paste failed. Saved in History")
                return False
            if ui.commit_transcript_clipboard(stage, transcript):
                shortcut = "Cmd+V" if sys.platform == "darwin" else "Ctrl+V"
                report(f"Auto-paste failed. Copied. Press {shortcut}.")
            else:
                logger.warning(
                    "Could not leave transcription in clipboard after paste failure"
                )
                report("Auto-paste failed. Open OpenWhisper to copy the transcript.")
            return False

        # Dispatch is the last observable step. Never count clipboard-only
        # delivery, failure, restoration or history persistence as a paste.
        if timing is not None and timing.result_at is not None:
            sent_at = time.monotonic()
            from services.system.diagnostics import record_metrics
            record_metrics(
                stop_to_paste_s=sent_at - timing.requested_at,
                result_to_paste_s=sent_at - timing.result_at,
                clipboard_stage_s=staged_at - stage_start,
            )
        logger.info("Transcription auto-pasted")

        if stage.restore_unavailable:
            logger.warning(
                "Transcription pasted, but the previous clipboard could not be captured"
            )
            report("Ready (Pasted; clipboard restore unavailable)")
            return True

        report("Ready (Pasted)")
        if stage.lease is not None:
            if original is not None and (not restore or stage.lease.snapshot.is_blank):
                ui.keep_staged_transcript(stage)
            else:
                ui.schedule_clipboard_restore(stage)
        return True

    def _copy_transcript(self, transcript: str, html: str) -> bool:
        """Copy without pasting; a formatted snippet keeps its formatting."""
        ui = self.controller.ui_controller
        if html:
            copied = ui.copy_to_clipboard(transcript, html=html)
        else:
            copied = ui.copy_to_clipboard(transcript)
        copy_ok = bool(copied)
        if copy_ok:
            logger.info("Transcription copied to clipboard")
        else:
            logger.error("Failed to copy to clipboard")
        return copy_ok

    def begin_rewrite_job(self, job: dictation_pipeline.DictationJob, *, source_name: str) -> bool:
        """Claim the slot for a rewrite of selected text; Qt thread.

        Refused while recording, while a recording starts, stops or is
        canceled, or while another job runs. The caller then either submits
        the rewrite or abandons it, which frees the slot.

        Args:
            job: A command or transform DictationJob carrying the selection.
            source_name: How the history entry names where the text came from.
        """
        # Under the capture lock, like a start, stop or cancel: a recording
        # being stopped has stopped its stream before it claims the slot,
        # and a rewrite (an action run over the API) must not take it then.
        # Never waited for: a start holds it while the audio device opens,
        # seconds for Bluetooth, and the Qt thread must not stall on that.
        if not self._capture_lock.acquire(blocking=False):
            self._refuse_rewrite(job)
            return False
        try:
            return self._begin_rewrite_job(job, source_name=source_name)
        finally:
            self._capture_lock.release()

    def _begin_rewrite_job(self, job, *, source_name: str) -> bool:
        if self.controller.recorder.is_recording or not self._claim_job(job, require_idle_recorder=True):
            self._refuse_rewrite(job)
            return False
        self._forget_recording()
        with self._job_lock:
            self._rewrite_pending = True
            self._deliver_to_clipboard = True
        self._clear_pending_audio_metadata()
        self._state.source_name = source_name
        self.controller.overlay_state_update.emit(OverlayState.REWRITING)
        self.controller.status_update.emit("Rewriting...")
        return True

    def _refuse_rewrite(self, job) -> None:
        """Say a rewrite can't start now; Qt thread.

        The user's rewrites run from other apps, so theirs also shows by the
        pointer. A program's says nothing: its API answer is the report, and
        the user's own status (Recording...) stays.
        """
        if event_catalog.user_started(job.source):
            self._notify(self._report_busy("rewriting text"))
        else:
            logger.info("A program's action run was refused: OpenWhisper is busy")

    def submit_rewrite(self, work) -> None:
        """Run ``work() -> (text, raw_text, info)`` on the executor; Qt thread.

        The result takes the path a dictation's does: transcription_completed
        pastes and saves it, transcription_failed reports a RuntimeError's
        message and frees the slot.
        """
        with self._job_lock:
            self._rewrite_pending = False
        try:
            self.controller.executor.submit(self._run_rewrite, work)
        except Exception as exc:
            logger.error("Could not start the rewrite: %s", exc, exc_info=True)
            self.on_transcription_error(f"Could not start the rewrite: {exc}")

    def _run_rewrite(self, work) -> None:
        try:
            self._raise_if_canceled()
            text, raw_text, info = work()
            self._raise_if_canceled()
            self.controller.transcription_completed.emit(text, raw_text, info)
        except CommandRefused as exc:
            self._refuse(str(exc))
        except Exception as exc:
            logger.error("Rewrite failed: %s", exc, exc_info=True)
            self.controller.transcription_failed.emit(str(exc))

    def abandon_rewrite_job(self, status: str) -> None:
        """Free a slot claimed by begin_rewrite_job that was never submitted."""
        with self._job_lock:
            if not self._rewrite_pending:
                return
            self._rewrite_pending = False
        self.controller.overlay_state_update.emit(OverlayState.NONE)
        if self._cancel_requested.is_set():
            # A cancel during the selection read already said "Canceled";
            # it ends the job for listeners as it would a running rewrite.
            publish_event(
                event_catalog.TRANSCRIPTION_FAILED,
                event_catalog.transcription_failed(
                    self._active_job, event_catalog.FAILURE_CANCELED),
            )
        elif status:
            self.controller.status_update.emit(status)
            self._notify(status)
        self._clear_pending_audio_metadata()
        self._finish_job()

    def paste_text_now(self, text: str, *, job=None) -> bool:
        """Paste ``text`` at the caret without saving it anywhere; Qt thread.

        Pastes even with auto-paste off, as the user asked for exactly this.
        Refused while recording or while another job is delivering its own
        text. ``job`` is the action job ``text`` answers, which may still
        hold the slot while its history is saved.
        """
        with self._job_lock:
            busy = self._job_active and (
                job is None or getattr(self._active_job, "id", None) != job.id
            )
        if self.controller.recorder.is_recording or busy:
            self._notify(self._report_busy("pasting"))
            return False
        if not text:
            return False
        pasted = self._apply_clipboard_and_paste(text, force_paste=True)
        if not pasted:
            self._notify(self._delivery_status)
        return pasted

    def on_transcription_error(self, error_message: str) -> None:
        self._stop_timing = None
        job = self._active_job
        # Reported now; keeping its audio is all that holds the slot.
        self._settle()
        with self._job_lock:
            refused, self._refused = self._refused, False
        if refused:
            category = event_catalog.FAILURE_REFUSED
        elif self._cancel_requested.is_set():
            category = event_catalog.FAILURE_CANCELED
        else:
            category = event_catalog.FAILURE_FAILED
        publish_event(
            event_catalog.TRANSCRIPTION_FAILED,
            event_catalog.transcription_failed(job, category, message=error_message),
        )
        if category == event_catalog.FAILURE_CANCELED:
            # A Cancel throws a walkthrough's screenshots away whenever it
            # comes, as it does while recording.
            self._end_walkthrough(keep=False)
        pending_audio = self._state.audio_path
        status = self._error_status(error_message, job, refused=refused)
        if self._retry_entry_id:
            status += " — recording kept in History"
        self.controller.ui_controller.set_status(status)
        self.controller.ui_controller.show_transcription_error(status)
        self.controller.overlay_state_update.emit(OverlayState.NONE)
        self._state.start_time = None
        self._state.elapsed = None
        self._state.remote_timing = None
        self.controller.ui_controller.discard_clipboard_prefetch()
        if pending_audio:
            try:
                save_to_history = (
                    category == event_catalog.FAILURE_FAILED
                    and (job is None or job.mode == JobMode.DICTATION)
                )
                save = self._save_failed_recording if save_to_history else self._preserve_failed_audio
                self.controller.persistence_executor.submit(save, pending_audio, status)
                if not save_to_history and category != event_catalog.FAILURE_CANCELED:
                    self._notify(status)
                return
            except Exception:
                logger.exception('Could not queue failed recording preservation')
        if category != event_catalog.FAILURE_CANCELED:
            self._notify(status)
        self._clear_pending_audio_metadata()
        self._finish_job()

    def _error_status(self, error_message: str, job, *, refused: bool) -> str:
        """The status a failed job shows; a walkthrough's says where its screenshots are."""
        status = error_message if refused else f"Error: {error_message}"
        if job is None or job.mode != JobMode.WALKTHROUGH:
            return status
        from services.walkthrough.finish import kept_note

        with self._job_lock:
            session = self._walkthrough
        return status + kept_note(session)

    def _save_failed_recording(self, path: str, status: str) -> None:
        try:
            entry = history_manager.add_entry(
                text="", model=self._model_info_for_history(), source_audio_path=path,
                audio_duration=self._state.audio_duration,
                file_size=self._state.file_size,
                source_name=self._state.source_name,
                entry_kind=FAILED_RECORDING_KIND,
            )
            if entry.audio_file:
                if os.path.abspath(path) == os.path.abspath(config.RECORDED_AUDIO_FILE):
                    acknowledge = getattr(self.controller.recorder, 'acknowledge_recording', None)
                    if acknowledge:
                        acknowledge()
                status += " — recording saved in History. Select Retry transcription."
                notice = ("Reconnect failed. Audio saved in History."
                          if self._remote_retry_exhausted else
                          "Transcription failed. Retry the recording from History.")
            else:
                status += " — audio could not be retained in History; recovery copy kept"
                notice = status
        except RetryStorageFull:
            self.controller.history_persisted.emit(dict(
                retry_storage_full=path,
                error="Recovery copy kept. Restart OpenWhisper and move the recovered WAV out of Recordings.",
            ))
            return
        except Exception:
            logger.exception("Failed to save failed recording in History")
            status += " — History could not be saved; recovery copy kept"
            notice = status
        self.controller.history_persisted.emit(dict(error=status, refresh=True, notice=notice))

    def _resolve_retry_storage(self, path: str, destination: str) -> None:
        try:
            if destination:
                history_manager.save_retry_copy(path, destination)
                status = "Recording saved outside History. Drop the file into Quick Record to transcribe it."
            else:
                if os.path.abspath(path) != os.path.abspath(config.RECORDED_AUDIO_FILE):
                    raise ValueError("This file isn't the temporary dictation recording.")
                os.remove(path)
                status = "New recording discarded. Earlier retries are still in History."
            if os.path.abspath(path) == os.path.abspath(config.RECORDED_AUDIO_FILE):
                self.controller.recorder.acknowledge_recording()
        except Exception as exc:
            logger.exception("Could not resolve full retry storage")
            status = (f"Recording kept for recovery. {exc} Restart OpenWhisper and move "
                      "the recovered WAV out of Recordings.")
        self.controller.history_persisted.emit(dict(error=status))

    def _preserve_failed_audio(self, path: str, status: str) -> None:
        try:
            name = history_manager.preserve_recording(path)
            if name:
                status += f' — audio saved in Recordings as {name}'
                with self._job_lock:
                    session = self._walkthrough
                if (os.path.abspath(path) == os.path.abspath(config.RECORDED_AUDIO_FILE)
                        and (session is None or session.has_recovery_audio())):
                    acknowledge = getattr(self.controller.recorder, 'acknowledge_recording', None)
                    if acknowledge:
                        acknowledge()
            elif os.path.isfile(path):
                status += ' — audio retention failed; original and recovery copy kept'
        except Exception:
            logger.exception('Failed to preserve audio after transcription error')
            status += ' — could not retain audio; recovery copy kept'
        self.controller.history_persisted.emit(dict(error=status))

    def on_model_changed(self, model_name: str) -> None:
        if self.controller.is_meeting_active():
            self.controller.status_update.emit(
                "End the meeting before changing transcription models"
            )
            return
        model_value = config.MODEL_VALUE_MAP.get(model_name)
        if model_value and model_value in self.controller.transcription_backends:
            previous = self.controller.current_backend
            if callable(getattr(type(self.controller), "set_active_backend", None)):
                active_backend = self.controller.set_active_backend(model_value)
            else:
                active_backend = self.controller.transcription_backends[model_value]
                self.controller.current_backend = active_backend
                self.controller._current_model_name = model_value
            settings_manager.save_model_selection(model_value)
            logger.info(f"Switched to model: {model_value}")

            if model_value == "local_whisper":
                local_backend = self.controller.transcription_backends.get("local_whisper")
                if local_backend and hasattr(local_backend, "device_info"):
                    self.controller.ui_controller.set_device_info(
                        local_backend.device_info,
                        local_backend.is_available(),
                    )
                # A missing local model needs the download-consent flow the
                # moment the user selects this backend.
                self.controller.ensure_local_model_available()
            else:
                self.controller.ui_controller.set_device_info("", None)

            # Reconfigure preview before handing memory to the selected engine.
            self.controller.streaming_runtime.reconfigure_streaming()
            from transcriber.optional_backend import LocalSpeechBackend
            # Whisper may have been released before an intervening API selection.
            needs_whisper_load = (
                model_value == "local_whisper"
                and not active_backend.is_available()
            )
            if (
                needs_whisper_load
                or isinstance(active_backend, LocalSpeechBackend)
                or isinstance(previous, LocalSpeechBackend)
            ):
                self.controller.reload_whisper_model()

    def _require_backend_ready(self) -> None:
        backend = self.controller.current_backend
        if backend is None:
            raise EngineNotReadyError("No transcription backend is configured")
        if backend.is_available():
            return
        from transcriber.optional_backend import LocalSpeechBackend
        if isinstance(backend, LocalSpeechBackend):
            if getattr(backend, "is_remote", False) is True:
                self.controller.remote.retry_now()
            elif backend.is_model_missing:
                self.controller.ensure_local_model_available()
            else:
                self.controller.reload_whisper_model()
            raise EngineNotReadyError(backend.device_info)
        if getattr(backend, "is_model_missing", False):
            # Trigger the consent/download flow, but never transcribe with a
            # model the user has not approved downloading.
            self.controller.ensure_local_model_available()
            raise EngineNotReadyError(
                "The speech model isn't downloaded yet. Approve the download, "
                "then try again."
            )

    def _submit_transcription_job(self, audio_path: str) -> None:
        self._raise_if_canceled()
        self._require_backend_ready()
        self.controller.executor.submit(self.transcribe_audio_file, audio_path)
