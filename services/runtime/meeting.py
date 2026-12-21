"""Meeting Mode runtime for the application controller.

Thin Qt-side adapter that owns the ``MeetingEngine`` lifecycle and bridges
its listener events to ``ApplicationController`` signals (thread-safe via
``pyqtSignal.emit``). All ``meeting.*`` imports are lazy so the app starts
even when Meeting Mode dependencies are unavailable.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
import traceback
import webbrowser
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from PyQt6.QtCore import QObject, pyqtSignal

from services.update.components import (
    ensure_speaker_model,
    speaker_model_path,
)
from services.settings import (
    MeetingSpeakerIdBackend,
    SettingsKey,
    resolve_meeting_audio_upload_consent,
    resolve_meeting_end_polish,
    resolve_meeting_end_redecode,
    resolve_meeting_redecode_coverage_guard,
    resolve_meeting_end_report,
    resolve_meeting_insight_review,
    resolve_meeting_report_views,
    resolve_meeting_language,
    resolve_meeting_agent_model,
    resolve_meeting_backup_agent,
    resolve_meeting_server_bind,
    resolve_meeting_server_port,
    resolve_meeting_web_ui_enabled,
    resolve_meeting_call_auto_stop,
    resolve_meeting_call_detection_apps,
    resolve_meeting_call_detection_policy,
    resolve_meeting_speaker_id_backend,
    resolve_meeting_whisper_model,
    resolve_meeting_asr_source,
    settings_manager,
)

from services.runtime.protocols import MeetingHost
from services.runtime.state import MeetingStateLike, resolve_meeting_state

if TYPE_CHECKING:
    from meeting.engine import MeetingEngine

logger = logging.getLogger(__name__)

#: Seconds ``cleanup()`` waits for ``MeetingEngine.shutdown()`` before leaving
#: it to a daemon thread. The engine's own budget is minutes (ASR drain plus a
#: final consolidation round-trip) and cleanup runs after the window and tray
#: are gone, so a longer wait would only hang an invisible process.
SHUTDOWN_JOIN_TIMEOUT_S = 5.0
RETRY_BUSY_MESSAGE = "Post-meeting steps are already running for this meeting."
RETRY_FAILED_MESSAGE = "Post-meeting retry failed."

# Log a searchable explanation even when the user missed the warning.
# Engine messages can include private paths, URLs or exception inputs.
_MEETING_ERROR_SUMMARIES = {
    "asr_chunk_failed": "A saved audio segment could not be transcribed",
    "asr_unavailable": "The transcription engine is unavailable",
    "capture_incomplete": "The audio recording is incomplete",
    "processing_unavailable": "Meeting processing is unavailable",
    "end_failed": "The meeting could not be ended normally",
}


def _with_history_target(url: str, meeting_id: str, *, view: str = "") -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["history"] = meeting_id
    if view:
        query["view"] = view
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def redact_meeting_url(url: Optional[str]) -> str:
    """Return a dashboard URL with its capability token stripped.

    Dashboard URLs carry the host or guest token in the path, and both grant
    authority over the live meeting. Log files get attached to bug reports, so
    only the origin is ever written out.

    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted>"
    if not parts.scheme or not parts.netloc:
        return "<redacted>"
    return f"{parts.scheme}://{parts.netloc}/<redacted>"


def _require_dashboard_address(engine, result, options=None) -> None:
    """Abort a start whose result has no dashboard URL, and raise."""
    if options is not None and getattr(options, "web_ui_enabled", True) is False:
        return
    if not (result.get("host_url") or result.get("url")):
        abort = getattr(engine, "_abort_start", None)
        if callable(abort):
            abort()
        raise RuntimeError(
            "Meeting dashboard did not provide an address."
        )


def _engine_runs(engine, meeting_id: str) -> bool:
    """Whether ``engine`` is the live engine of ``meeting_id``."""
    return engine is not None and getattr(engine, "meeting_id", None) == meeting_id


def _clock_fields(engine) -> Dict[str, float]:
    """The meeting clock for the Meeting tab: pause-aware meeting seconds and
    the ``time.monotonic()`` instant they were read.

    The main window retains the latest state and replays it into a tab built
    later, so the tab needs the instant too, not just the count.
    """
    return {"elapsed_s": float(engine.clock.now_s()), "elapsed_at": time.monotonic()}


def _ended_message(payload: Dict[str, Any], status: str, *, finalizing: bool) -> str:
    """The status line when a meeting ends."""
    if finalizing:
        return "Meeting ended — preparing final insights…"
    if payload.get("capture_error"):
        return (
            "Meeting ended — audio capture was incomplete; "
            "partial audio was kept in Meeting History"
        )
    if status == "needs_recovery":
        return "Meeting ended — transcription recovery needed"
    return "Meeting ended"


class _FinalizationRetry:
    """One retry of a meeting's post-meeting steps, as its worker thread sees it."""

    def __init__(self, engine, meeting_id: str, step_key: str, generation: int) -> None:
        self.engine = engine
        self.meeting_id = meeting_id
        self.step_key = step_key
        self.generation = generation
        self.claim: Optional[Any] = None
        # Where the outcome is published; None once another run owns the meeting.
        self.publish_engine = engine


class MeetingRuntime(QObject):
    """Owns Meeting Mode lifecycle and engine-to-Qt signal bridging."""

    # Meeting Mode signals may originate from engine worker threads; this
    # object is created on the Qt thread, so their slots run there.
    meeting_engine_event = pyqtSignal(object, str, object)
    meeting_state_changed = pyqtSignal(object)
    meeting_status_update = pyqtSignal(str)
    meeting_error = pyqtSignal(str)
    meeting_server_started = pyqtSignal(object)
    meeting_live_segments = pyqtSignal(object)
    meeting_speech_preview = pyqtSignal(object)
    meeting_live_digest = pyqtSignal(object)
    meeting_recovery_found = pyqtSignal(object)
    meeting_recovery_scan_failed = pyqtSignal(str)
    # One-time cloud-intelligence consent; the connected slot shows the
    # consent dialog on the Qt main thread and routes the result back into
    # on_consent_result (mirrors ModelRuntime.hf_consent_requested).
    meeting_consent_requested = pyqtSignal()
    # Unsupported-platform acknowledgement before a hotkey start; hops to
    # the Qt main thread the same way meeting_consent_requested does.
    meeting_platform_ack_requested = pyqtSignal()
    # Guest URL ready for clipboard copy (clipboard access is main-thread only).
    meeting_guest_link_ready = pyqtSignal(str)
    # Past Meetings sidebar rebuild; always hop to the Qt GUI thread.
    past_meetings_refresh_requested = pyqtSignal()
    # Automatic call detection & auto-stop signals (hop to Qt main thread).
    meeting_call_detected = pyqtSignal(object, int)
    meeting_call_offer_withdrawn = pyqtSignal(int)
    meeting_call_auto_started = pyqtSignal(object)
    meeting_call_end_grace_started = pyqtSignal(str, int)
    meeting_call_end_grace_cancelled = pyqtSignal(str)
    _call_auto_start_requested = pyqtSignal(object)
    _call_end_stop_requested = pyqtSignal(object)

    def __init__(
        self,
        controller: MeetingHost,
        state: Optional[MeetingStateLike] = None,
    ):
        super().__init__()
        self.controller = controller
        self._meeting_state: Optional[MeetingStateLike] = resolve_meeting_state(
            controller, state
        )
        self._lock = threading.RLock()
        self._engine: Optional["MeetingEngine"] = None
        self._repo: Optional[Any] = None
        self._host_url: Optional[str] = None
        self._guest_url: Optional[str] = None
        self._archive_dashboard: Optional[Any] = None
        self._archive_starting = False
        self._open_meeting_editors: set[str] = set()
        # Claimed by start_meeting for the whole start attempt (including the
        # consent round-trip), before the engine exists to report itself.
        self._starting = False
        # Foreground finalization blocks another meeting until the user sends
        # it to the background; it does not claim Quick Record / dictation.
        self._finalizing = False
        self._retry_generation = 0
        self._retry_meeting_id: Optional[str] = None
        self._retry_claim: Optional[Any] = None
        self._background_ready = False
        self._background_engines: Dict[str, "MeetingEngine"] = {}
        self._background_workers: Dict[str, threading.Thread] = {}
        self._background_host_urls: Dict[str, str] = {}
        self._finalization: Optional[Dict[str, Any]] = None
        # Meeting whose checklist is currently shown on the Meeting Mode tab.
        self._card_meeting_id: Optional[str] = None
        # Non-fatal subsystem warnings (for example a missing ASR model) are
        # held until required startup checks succeed. If capture/server startup
        # fails, the user sees only the authoritative start failure.
        self._deferred_start_errors: list[str] = []
        # Consent round-trip state: what to do when the consent dialog
        # resolves ("start" continues start_meeting, "toggle" applies the
        # cloud toggle). Mirrors the hf_consent_requested request/continuation
        # pattern in ModelRuntime.
        self._consent_pending_kind: Optional[str] = None
        self._pending_system_audio_policy: str = "auto"
        #: The optional title supplied before the meeting starts (via MCP, API,
        #: or call detection). Every start rewrites it so an abandoned start
        #: cannot leak into the next.
        self._pending_title: str = ""
        #: The brief typed on the Meeting Mode tab for the start now in
        #: flight. Held here because a cloud-consent dialog can suspend the
        #: start between the click and ``_build_options``. Every start
        #: rewrites it, so an abandoned one cannot leak into the next.
        self._pending_intent: str = ""
        #: Optional per-start override for the browser dashboard server.
        self._pending_web_ui_enabled: Optional[bool] = None
        # Call detection & auto-stop state.
        self._call_watcher: Optional[Any] = None
        self._pending_call_app_id: Optional[str] = None
        self._pending_call_app_label: Optional[str] = None
        self._pending_call_title: str = ""
        self._pending_call_auto_started: bool = False

    @property
    def _state(self) -> MeetingStateLike:
        state = self.__dict__.get("_meeting_state")
        if state is None:
            state = resolve_meeting_state(self.controller)
            self._meeting_state = state
        return state

    def connect_signals(self) -> None:
        ui = self.controller.ui_controller
        self.meeting_engine_event.connect(self._route_engine_event)
        self.meeting_state_changed.connect(ui.on_meeting_state_changed)
        self.meeting_status_update.connect(ui.set_meeting_status)
        self.meeting_error.connect(ui.on_meeting_error)
        self.meeting_server_started.connect(ui.on_meeting_server_started)
        if hasattr(ui, "on_meeting_live_segments"):
            self.meeting_live_segments.connect(ui.on_meeting_live_segments)
        if hasattr(ui, "on_meeting_speech_preview"):
            self.meeting_speech_preview.connect(ui.on_meeting_speech_preview)
        if hasattr(ui, "on_meeting_live_digest"):
            self.meeting_live_digest.connect(ui.on_meeting_live_digest)
        self.meeting_recovery_found.connect(self._on_recovery_found)
        self.meeting_recovery_scan_failed.connect(self._on_recovery_scan_failed)
        self.meeting_consent_requested.connect(self._on_consent_requested)
        self.meeting_platform_ack_requested.connect(self._on_platform_ack_requested)
        self.meeting_guest_link_ready.connect(ui.copy_meeting_guest_link)
        self.past_meetings_refresh_requested.connect(ui.main_window.refresh_past_meetings)
        self.meeting_call_detected.connect(ui.on_meeting_call_detected)
        self.meeting_call_offer_withdrawn.connect(ui.on_meeting_call_offer_withdrawn)
        self.meeting_call_auto_started.connect(ui.on_meeting_call_auto_started)
        self.meeting_call_end_grace_started.connect(ui.on_meeting_call_end_grace_started)
        self.meeting_call_end_grace_cancelled.connect(ui.on_meeting_call_end_grace_cancelled)
        self._call_auto_start_requested.connect(self._on_call_auto_start_requested)
        self._call_end_stop_requested.connect(self._on_call_end_stop_requested)

    def toggle_from_hotkey(self) -> None:
        """Start or end Meeting Mode from its optional global hotkey; any thread."""
        if self.is_active:
            self.end_meeting()
        elif not self.is_claimed:
            self.meeting_platform_ack_requested.emit()

    def _on_platform_ack_requested(self) -> None:
        """Run Meeting Mode readiness gates, then start if allowed."""
        policy = None
        try:
            policy = self.controller.ui_controller.ensure_meeting_start_readiness()
        except Exception as exc:
            logger.error(f"Meeting start readiness failed: {exc}")
        if policy is not None:
            self.start_meeting(system_audio_policy=policy)

    def _on_consent_requested(self) -> None:
        """Show the meeting cloud-consent dialog and act on it (Qt main thread).

        Mirrors the HF consent round-trip: the runtime emitted the request
        (possibly holding a pending start or toggle), this slot shows the
        dialog, persists a granted consent, and hands the outcome back to the
        runtime's continuation.
        """
        granted = False
        try:
            granted = self.controller.ui_controller.show_meeting_consent_dialog()
        except Exception as exc:
            logger.error(f"Meeting consent dialog failed: {exc}")

        if granted:
            try:
                settings_manager.save_setting(
                    SettingsKey.MEETING_CLOUD_CONSENT_GIVEN, True
                )
            except Exception as exc:
                logger.warning(f"Could not persist meeting cloud consent: {exc}")

        self.on_consent_result(granted)

    def _on_recovery_found(self, meetings) -> None:
        try:
            self.controller.ui_controller.show_meeting_recovery_dialog(
                list(meetings),
                on_finalize=self.finalize_recovered,
                on_discard=self.discard_recovered,
            )
        except Exception as exc:
            logger.error(f"Meeting recovery dialog failed: {exc}")

    def _on_recovery_scan_failed(self, message: str) -> None:
        try:
            self.controller.ui_controller.show_meeting_recovery_scan_error(
                message, on_retry=self.retry_recovery_scan,
            )
        except Exception:
            logger.exception("Could not show meeting recovery scan failure")

    def setup(self) -> None:
        """Kick off the startup crash-recovery scan for interrupted meetings.

        Called once the main UI is ready. The scan itself hits SQLite and the
        audio spool, so it runs on a worker thread; when interrupted meetings
        are found, ``meeting_recovery_found`` is emitted with the meeting
        dicts and the connected slot shows the recovery dialog on the Qt main
        thread.
        """
        threading.Thread(
            target=self._startup_recovery_worker,
            name="meeting-recovery-scan", daemon=True,
        ).start()
        threading.Thread(
            target=self._restore_last_finalization_worker,
            name="meeting-restore-finalization", daemon=True,
        ).start()
        self._start_call_watcher()

    def _start_call_watcher(self) -> None:
        """Lazily start the background call-detection and auto-stop watcher."""
        with self._lock:
            if self._call_watcher is not None:
                return
        try:
            from meeting.call_detection.watcher import CallDetectionWatcher

            watcher = CallDetectionWatcher(
                get_default_policy=resolve_meeting_call_detection_policy,
                get_app_policies=resolve_meeting_call_detection_apps,
                get_auto_stop_enabled=resolve_meeting_call_auto_stop,
                is_meeting_busy=lambda: self.is_claimed or self._state.active,
                on_offer=lambda cand, oid: self.meeting_call_detected.emit(cand, oid),
                on_offer_withdrawn=lambda oid: self.meeting_call_offer_withdrawn.emit(oid),
                on_auto_record=lambda cand: self._call_auto_start_requested.emit(cand),
                on_provider_seen=self._record_seen_call_provider,
                on_call_end_grace_started=lambda label, grace_s: (
                    self.meeting_call_end_grace_started.emit(label, grace_s)
                ),
                on_call_end_grace_cancelled=lambda reason: (
                    self.meeting_call_end_grace_cancelled.emit(reason)
                ),
                on_call_end_stop_due=lambda _label: (
                    self._call_end_stop_requested.emit(watcher.end_tracker)
                ),
            )
            with self._lock:
                self._call_watcher = watcher
            watcher.start()
        except Exception:
            logger.debug("Call detection watcher could not be started", exc_info=True)

    def _record_seen_call_provider(self, provider_key: str, provider_label: str) -> None:
        """Remember a detected call app/site in settings without overriding its policy."""
        try:
            apps = dict(resolve_meeting_call_detection_apps())
            if provider_key in apps:
                return
            apps[provider_key] = {"label": provider_label, "policy": "default"}
            settings_manager.save_setting(SettingsKey.MEETING_CALL_DETECTION_APPS, apps)
        except Exception:
            logger.debug("Could not persist seen call provider %s", provider_key, exc_info=True)

    def _start_meeting_from_call(self) -> None:
        """Start a detected-call meeting after running UI readiness checks when available."""
        ui = getattr(getattr(self, "controller", None), "ui_controller", None)
        checker = getattr(ui, "ensure_meeting_start_readiness", None)
        if callable(checker):
            try:
                policy = checker()
            except Exception as exc:
                logger.error(f"Meeting start readiness failed: {exc}")
                policy = None
            if policy is None:
                with self._lock:
                    self._pending_call_app_id = None
                    self._pending_call_app_label = None
                    self._pending_call_title = ""
                    self._pending_call_auto_started = False
                return
            self.start_meeting(system_audio_policy=policy)
            return
        self.start_meeting()

    def _on_call_auto_start_requested(self, candidate: Any) -> None:
        """Start Meeting Mode automatically for a detected call (Qt main thread)."""
        if self.is_claimed or self._state.active:
            return
        with self._lock:
            self._pending_call_app_id = getattr(candidate, "application", None)
            self._pending_call_app_label = (
                candidate.app_label() if hasattr(candidate, "app_label") else None
            )
            self._pending_call_title = (
                candidate.suggested_title() if hasattr(candidate, "suggested_title") else ""
            )
            self._pending_call_auto_started = True
        self.meeting_call_auto_started.emit(candidate)
        self._start_meeting_from_call()

    def _on_call_end_stop_requested(self, tracker: Any) -> None:
        """Stop Meeting Mode when the auto-stop grace countdown expires (Qt main thread)."""
        watcher = self._call_watcher
        # A different meeting (even in the same app) or a Keep recording
        # click can reach Qt before the queued stop request.
        if watcher is None or tracker is None or tracker is not watcher.end_tracker:
            return
        if tracker.user_kept or not resolve_meeting_call_auto_stop():
            return
        self.end_meeting()

    def accept_call_offer(self, candidate: Any, offer_id: int) -> None:
        """User clicked 'Start Meeting Mode' on a detected-call offer."""
        watcher = self._call_watcher
        if watcher is not None:
            watcher.mark_offer_answered(offer_id)
        with self._lock:
            self._pending_call_app_id = getattr(candidate, "application", None)
            self._pending_call_app_label = (
                candidate.app_label() if hasattr(candidate, "app_label") else None
            )
            self._pending_call_title = (
                candidate.suggested_title() if hasattr(candidate, "suggested_title") else ""
            )
            self._pending_call_auto_started = False
        self._start_meeting_from_call()

    def dismiss_call_offer(self, offer_id: int) -> None:
        """User clicked 'Not now' on a detected-call offer."""
        watcher = self._call_watcher
        if watcher is not None:
            watcher.mark_offer_answered(offer_id)

    def timeout_call_offer(self, offer_id: int) -> None:
        """Offer toast auto-dismissed unanswered after its timeout."""
        watcher = self._call_watcher
        if watcher is not None:
            watcher.mark_offer_timed_out(offer_id)

    def set_call_provider_policy(
        self, candidate: Any, policy: str, offer_id: Optional[int] = None
    ) -> None:
        """Persist a per-app/site policy from the offer toast, and start if always_record."""
        watcher = self._call_watcher
        if watcher is not None and offer_id is not None:
            watcher.mark_offer_answered(offer_id)
        provider = candidate.provider() if hasattr(candidate, "provider") else None
        if provider is not None:
            try:
                apps = dict(resolve_meeting_call_detection_apps())
                apps[provider.key] = {"label": provider.label, "policy": policy}
                settings_manager.save_setting(SettingsKey.MEETING_CALL_DETECTION_APPS, apps)
            except Exception:
                logger.exception("Could not save call provider policy")
        if policy == "always_record":
            with self._lock:
                self._pending_call_app_id = getattr(candidate, "application", None)
                self._pending_call_app_label = (
                    candidate.app_label() if hasattr(candidate, "app_label") else None
                )
                self._pending_call_title = (
                    candidate.suggested_title() if hasattr(candidate, "suggested_title") else ""
                )
                self._pending_call_auto_started = True
            self._start_meeting_from_call()

    def keep_recording_after_call_end(self) -> None:
        """User clicked 'Keep recording' during the call-ended grace countdown."""
        watcher = self._call_watcher
        if watcher is not None:
            watcher.keep_recording()

    def stop_now_after_call_end(self) -> None:
        """User clicked 'Stop now' on the call-ended countdown or 'Stop recording'
        on the auto-started notice; the detector keeps that call snoozed, so it
        does not auto-start again while the call continues."""
        self.end_meeting()

    def _startup_recovery_worker(self) -> None:
        try:
            from meeting.recovery import settle_interrupted_meetings

            if settle_interrupted_meetings(self._repository(), self.meeting_busy):
                self._refresh_past_meetings()
                self._wake_record_sync()
        except Exception:
            logger.exception("Could not settle interrupted post-meeting work")
        self._recovery_scan_worker()

    def _recovery_scan_worker(self) -> None:
        try:
            from meeting.recovery import find_recoverable_meetings
        except Exception:
            logger.exception("Meeting recovery module unavailable")
            self.meeting_recovery_scan_failed.emit(
                "Recovery could not check saved meetings. Retry the scan; "
                "your meeting files have not been removed."
            )
            return

        try:
            meetings = find_recoverable_meetings(self._repository())
        except Exception as exc:
            logger.exception("Meeting recovery scan failed")
            self.meeting_recovery_scan_failed.emit(
                "Recovery could not check saved meetings. Retry the scan; "
                "your meeting files have not been removed. "
                f"Details: {exc}"
            )
            return

        if meetings:
            logger.info(f"Found {len(meetings)} interrupted meeting(s)")
            self.meeting_recovery_found.emit(list(meetings))

    def retry_recovery_scan(self) -> None:
        """Retry the inventory off Qt after a visible startup scan failure."""
        threading.Thread(
            target=self._recovery_scan_worker,
            name="meeting-recovery-retry", daemon=True,
        ).start()

    def _restore_last_finalization_worker(self) -> None:
        if self.is_active or self._state.active:
            return
        try:
            repo = self._repository()
            meetings = repo.list_meetings()
        except Exception:
            logger.exception("Could not restore the last meeting checklist")
            return
        if not meetings:
            return
        latest = meetings[0]
        status = str(latest.get("status") or "")
        if status in {"active", "paused", "ending"}:
            return
        self._hydrate_finalization_card(latest)

    def _hydrate_finalization_card(
        self,
        meeting: Dict[str, Any],
        *,
        reveal: bool = False,
    ) -> bool:
        """Emit a persisted finalization card, optionally revealing a deferred one.

        ``reveal=True`` shows a saved-for-later card in this session only. The
        stored ``card_deferred`` flag is left alone so the next startup stays idle.
        """
        meeting_id = str(meeting.get("id") or "")
        try:
            from meeting.stored import finalization_from_meeting_row

            fin = finalization_from_meeting_row(meeting)
        except Exception:
            logger.exception(
                "Could not coerce finalization for meeting %s", meeting_id
            )
            return False
        if fin.card_deferred and not reveal:
            return False
        if reveal and fin.card_deferred:
            fin.card_deferred = False
        if not reveal and fin.status == "pending" and not fin.steps:
            return False
        payload = fin.to_dict()
        payload["content_summary"] = self._meeting_content_summary(
            meeting_id, meeting=meeting
        )
        with self._lock:
            if (
                self._starting or self.is_active or self._state.active
                or self._finalizing or meeting_id in self._background_engines
            ):
                return False
            self._background_ready = False
            self._card_meeting_id = meeting_id
            self._finalization = payload
            self._finalizing = False
        emit = {
            "active": False,
            "meeting_id": meeting_id,
            "status": str(meeting.get("status") or "ended"),
            "finalization": payload,
        }
        emit.update(self._meeting_identity_fields(meeting, payload))
        self.meeting_state_changed.emit(emit)
        return True

    def _meeting_identity_fields(
        self,
        meeting: Dict[str, Any],
        finalization: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Title, time, and insights pill for the leftover identity header."""
        from meeting.content import fallback_meeting_title, meeting_insights_pill

        row = dict(meeting)
        if finalization is not None and "content_summary" in finalization:
            row["content_summary"] = finalization.get("content_summary")
        pill = meeting_insights_pill(row)
        fields = {
            "title": str(meeting.get("title") or "").strip(),
            "display_title": fallback_meeting_title(meeting),
            "started_at": meeting.get("started_at"),
            "ended_at": meeting.get("ended_at"),
            "paused_total_s": meeting.get("paused_total_s"),
        }
        if pill:
            fields["insights_pill"], fields["insights_tone"] = pill
        else:
            fields["insights_pill"] = ""
            fields["insights_tone"] = ""
        return fields

    def _persist_card_deferred(self, meeting_id: str, deferred: bool) -> bool:
        from meeting.state.schema import FinalizationState
        from meeting.stored import load_state

        engine = self._engine
        if getattr(engine, "meeting_id", None) != meeting_id:
            engine = self._background_engines.get(meeting_id)
        store = getattr(engine, "store", None) if engine is not None else None
        if store is not None and getattr(engine, "meeting_id", None) == meeting_id:
            try:
                current = store.with_state(lambda state: state.finalization)
                cloud, status = store.with_state(
                    lambda state: (state.cloud_enabled, state.status)
                )
                payload = (
                    current.to_dict()
                    if hasattr(current, "to_dict")
                    else dict(current or {})
                )
                payload["card_deferred"] = bool(deferred)
                updated = FinalizationState.coerce(
                    payload,
                    cloud_enabled=bool(cloud),
                    meeting_status=str(status or "ended"),
                )
                return bool(store.update_runtime_fields(finalization=updated))
            except Exception:
                logger.exception(
                    "Could not persist card deferral on the live store"
                )
                return False

        try:
            repo = self._repository()
            meeting = repo.get_meeting(meeting_id)
            if meeting is None:
                return False
            # No live store owns this meeting, so anything the snapshot
            # still marks as running was interrupted.
            state = load_state(meeting, meeting_id, historical=True)
            state.finalization.card_deferred = bool(deferred)
            repo.persist_state(meeting_id, state.to_dict())
            return True
        except Exception:
            logger.exception(
                "Could not persist card deferral for meeting %s", meeting_id
            )
            return False

    def _hide_finalization_card(self) -> None:
        with self._lock:
            self._finalization = None
            self._card_meeting_id = None
        self.meeting_state_changed.emit({
            "active": False,
            "finalization": None,
            "meeting_id": None,
        })
        self._refresh_past_meetings()

    def _refresh_past_meetings(self) -> None:
        try:
            self.past_meetings_refresh_requested.emit()
        except Exception:
            logger.exception("Could not request a Past Meetings refresh")

    def meeting_busy(self, meeting_id: str) -> bool:
        """Whether this computer may still write to a meeting.

        True while it is live or finishing, in the background, or having its
        post-meeting steps re-run; the record sync waits for it.
        """
        from meeting.refinalize import is_running

        with self._lock:
            if (meeting_id in self._background_engines
                    or meeting_id == self._retry_meeting_id):
                return True
            engine = self._engine
        if (engine is not None and getattr(engine, "meeting_id", None) == meeting_id
                and (self.is_active or self._finalizing or self._state.active)):
            return True
        return is_running(meeting_id)

    def meeting_in_use(self, meeting_id: str) -> bool:
        """Whether a dashboard here may be showing the meeting right now.

        The ended meeting's dashboard stays open until the next meeting, so
        a meeting moved to the host keeps its copy here until then.
        """
        with self._lock:
            if meeting_id in self._open_meeting_editors:
                return True
            engine = self._engine
            archive = self._archive_dashboard
        if engine is not None and getattr(engine, "meeting_id", None) == meeting_id:
            return True
        if archive is not None and getattr(archive, "is_running", lambda: False)():
            return True
        return self.meeting_busy(meeting_id)

    def retitle_saved_meeting(self, meeting_id: str, title: str) -> None:
        """Keep MCP title edits consistent with live and historical dashboards."""
        from services.agent_mcp.controls import ControlError

        with self._lock:
            if self._archive_starting or self.meeting_busy(meeting_id):
                raise ControlError("record_busy: Wait for the meeting's current work to finish.")
            owners = [self._engine, self._archive_dashboard, *self._background_engines.values()]
            # A matching owner holds the authoritative in-memory state. Other
            # dashboards may hold a historical review store for this meeting.
            owners.sort(key=lambda owner: getattr(owner, "meeting_id", None) != meeting_id)
            raw_servers = [getattr(owner, "_server", None) for owner in owners if owner is not None]
            servers: list[Any] = list(dict.fromkeys(server for server in raw_servers
                                                    if server is not None and server.is_running()))
        if servers:
            server = servers[0]
            if not server.retitle_saved_meeting(meeting_id, title):
                raise ControlError("update_rejected: The meeting title could not be changed.")
        else:
            self._repository().rename_meeting(meeting_id, title)
        for other in servers[1:]:
            try:
                other.refresh_saved_meeting_title(meeting_id)
            except Exception:
                # The committed rename remains successful even if a dashboard
                # closed; repository writes also preserve the canonical title.
                logger.exception("Could not refresh a dashboard's meeting title")

    def skip_finalization(self, meeting_id: Optional[str] = None) -> bool:
        """Skip waiting for an external MCP agent to finalize insights."""
        with self._lock:
            if meeting_id:
                engine = (
                    self._engine
                    if getattr(self._engine, "meeting_id", None) == meeting_id
                    else self._background_engines.get(meeting_id)
                )
            else:
                engine = self._engine
        skip_fn = getattr(engine, "skip_external_finalization", None)
        if not callable(skip_fn):
            return False
        return bool(skip_fn())

    def continue_in_background(self) -> bool:
        """Detach the ended meeting once its local transcription model is free."""
        with self._lock:
            engine = self._engine
            meeting_id = getattr(engine, "meeting_id", None)
            if (
                engine is None or not meeting_id or not self._finalizing
                or not self._background_ready or self._starting
                or self.is_active or self._state.active
            ):
                return False
            if not self._persist_card_deferred(meeting_id, True):
                self.meeting_error.emit(
                    "Could not move this meeting to the background"
                )
                return False
            self._background_engines[meeting_id] = engine
            if self._host_url:
                self._background_host_urls[meeting_id] = self._host_url
            self._engine = None
            self._host_url = None
            self._guest_url = None
            self._finalizing = False
            self._background_ready = False
            self._hide_finalization_card()
            self.meeting_state_changed.emit({
                "background_available": False,
                "dashboard_available": False,
                "background_message": self._background_message(),
            })
            worker = threading.Thread(
                target=self._finish_background_meeting,
                args=(meeting_id, engine),
                name=f"meeting-background-{meeting_id}", daemon=True,
            )
            self._background_workers[meeting_id] = worker
            worker.start()
        return True

    def _background_message(self, outcome: str = "") -> str:
        count = len(self._background_engines)
        pending = (
            f"{count} meeting{'s' if count != 1 else ''} finishing in the "
            "background. Results appear in Past Meetings."
        ) if count else ""
        return " ".join(part for part in (outcome, pending) if part)

    def _finish_background_meeting(self, meeting_id: str, engine: Any) -> None:
        outcome = "Background meeting finished. Open it from Past Meetings."
        try:
            engine.wait_for_end()
            # Reassert after the last engine write, including a progress update
            # that raced with the initial card deferral.
            deferred = self._persist_card_deferred(meeting_id, True)
            fin = engine.store.with_state(lambda state: state.finalization.to_dict())
            if not deferred or fin.get("status") not in {"completed", "disabled"} or any(
                step.get("status") == "failed" for step in fin.get("steps", [])
            ):
                outcome = "Background meeting needs attention. Open it from Past Meetings."
        except Exception:
            logger.exception("Background meeting %s failed", meeting_id)
            outcome = "Background meeting needs attention. Open it from Past Meetings."
        finally:
            try:
                engine.shutdown()
            except Exception:
                logger.exception("Could not close background meeting %s", meeting_id)
            with self._lock:
                self._background_engines.pop(meeting_id, None)
                self._background_workers.pop(meeting_id, None)
                self._background_host_urls.pop(meeting_id, None)
                self.meeting_state_changed.emit({
                    "background_message": self._background_message(outcome),
                })
            self._refresh_past_meetings()
            self._wake_record_sync()

    def defer_finalization_card(self) -> bool:
        """Persist Keep for later and hide the desktop Final Insights card.

        The meeting, transcript, and audio stay in Past Meetings. The card
        stays hidden across restarts until that meeting is selected again.

        Returns:
            True when the card was hidden. False while finalization is still
            running or no meeting is attached to the card.
        """
        with self._lock:
            finalizing = self._finalizing
            status = str((self._finalization or {}).get("status") or "")
            meeting_id = self._card_meeting_id
            busy = (
                self._starting
                or self._state.active
                or self.is_active
            )
        if finalizing or status == "running":
            self.meeting_status_update.emit(
                "Final insights are still being prepared."
            )
            return False
        if busy:
            self.meeting_status_update.emit(
                "A meeting is already in progress"
            )
            return False
        if not meeting_id:
            logger.warning("Cannot defer finalization card: no meeting selected")
            return False
        if not self._persist_card_deferred(meeting_id, True):
            self.meeting_error.emit(
                "Could not save this meeting for later"
            )
            return False
        self._hide_finalization_card()
        if status in {"completed", "disabled"}:
            self.meeting_status_update.emit(
                "Meeting saved. Open it from Past Meetings."
            )
        else:
            self.meeting_status_update.emit(
                "Meeting saved for later. Open it from Past Meetings when you "
                "want to continue."
            )
        return True

    def _file_leftover_card(self) -> None:
        """Persist leftover-card deferral without blocking a new start."""
        with self._lock:
            meeting_id = self._card_meeting_id
            status = str((self._finalization or {}).get("status") or "")
        if not meeting_id or status in {"", "running"}:
            return
        if not self._persist_card_deferred(meeting_id, True):
            logger.warning(
                "Could not persist leftover meeting card deferral for %s",
                meeting_id,
            )
        self._hide_finalization_card()

    @property
    def is_active(self) -> bool:
        """True while a meeting session is running (including paused)."""
        engine = self._engine
        try:
            return engine is not None and engine.is_active()
        except Exception:
            logger.debug("Meeting engine activity check failed", exc_info=True)
            return False

    def quick_record_inputs(self):
        """Only an established live meeting can lend its microphone."""
        with self._lock:
            engine = self._engine
            if self._starting or engine is None:
                return None
        return engine.quick_record_inputs()

    @property
    def is_claimed(self) -> bool:
        """True during consent/startup as well as an active meeting.

        Post-meeting finalization is intentionally excluded so Quick Record
        and rule dictation unlock once capture ends.
        """
        with self._lock:
            return self._starting or self._state.active or self.is_active

    @property
    def is_finalizing(self) -> bool:
        """True while optional post-meeting cloud finalization is running."""
        with self._lock:
            return self._finalizing

    def start_meeting(
        self,
        cloud_enabled: Optional[bool] = None,
        system_audio_policy: str = "auto",
        intent: str = "",
        title: str = "",
        web_ui_enabled: Optional[bool] = None,
    ) -> None:
        """Start a meeting using the explicit or remembered cloud setting."""
        self._begin_start(
            cloud_enabled,
            demo=False,
            system_audio_policy=system_audio_policy,
            intent=intent,
            title=title,
            web_ui_enabled=web_ui_enabled,
        )

    def start_demo_meeting(
        self,
        cloud_enabled: Optional[bool] = None,
        system_audio_policy: str = "auto",
        web_ui_enabled: Optional[bool] = None,
    ) -> None:
        """Start a developer-mode meeting with canned transcript data.

        Skips microphone, system audio, and Whisper so End can be tested
        against polish and the final report without a live recording.

        Args:
            cloud_enabled: Explicit AI insights choice, or None to use
                the remembered per-meeting toggle.
            system_audio_policy: Session-only capture policy from readiness.
            web_ui_enabled: Explicit Web UI dashboard choice, or None to use
                the saved preference.
        """
        self._begin_start(
            cloud_enabled,
            demo=True,
            system_audio_policy=system_audio_policy,
            web_ui_enabled=web_ui_enabled,
        )

    def _begin_start(
        self,
        cloud_enabled: Optional[bool],
        *,
        demo: bool,
        system_audio_policy: str = "auto",
        intent: str = "",
        title: str = "",
        web_ui_enabled: Optional[bool] = None,
    ) -> None:
        # ``is_active`` is engine-derived and stays False for the seconds
        # ``_start_worker`` takes, so the authoritative guard is the
        # controller's exclusive-mode flag plus a claim held across the consent
        # round-trip. Without it a second launch would build a second engine —
        # second Whisper model, second web server — and leak the first.
        with self._lock:
            finalizing = self._finalizing
            busy = self._starting or self._state.active or self.is_active
            update_active = getattr(self.controller, "host_update_active", None)
            if callable(update_active) and update_active() is True:
                self.meeting_status_update.emit("OpenWhisper is preparing an update. Try again shortly.")
                return
            if getattr(self.controller, "_backup_in_progress", False) is True:
                self.meeting_status_update.emit("Wait for backup or restore preparation to finish")
                return
        if finalizing:
            self.meeting_status_update.emit(
                "Final insights are still being prepared."
            )
            return
        if busy:
            self.meeting_status_update.emit(
                "A meeting is already in progress"
            )
            return
        loading = getattr(self.controller, "local_whisper_loading_message", None)
        message = (loading() if callable(loading)
                   and resolve_meeting_asr_source() != "remote" else None)
        if message:
            self.meeting_status_update.emit(message)
            return
        # File the leftover card before claiming start — defer refuses while
        # ``_starting`` is True.
        self._file_leftover_card()
        with self._lock:
            if getattr(self.controller, "_backup_in_progress", False) is True:
                self.meeting_status_update.emit("Wait for backup or restore preparation to finish")
                return
            if (
                self._starting
                or self._state.active
                or self.is_active
                or self._finalizing
            ):
                self.meeting_status_update.emit(
                    "A meeting is already in progress"
                )
                return
            self._starting = True
        backend = getattr(self.controller, "current_backend", None)
        # Check after publishing the claim and releasing _lock. A hotkey
        # already opening its own input must finish before we check ownership.
        transcription = getattr(self.controller, "transcription_runtime", None)
        if (self.controller.recorder.is_recording
                or (transcription is not None and transcription.busy_for_meeting)
                or bool(getattr(backend, "is_transcribing", False))):
            with self._lock:
                self._starting = False
            self.controller.status_update.emit(
                "Finish recording or transcription before starting a meeting"
            )
            return

        if cloud_enabled is None:
            cloud = SettingsKey.MEETING_CLOUD_LAST_ENABLED.read(
                settings_manager.load_all_settings())
        else:
            cloud = bool(cloud_enabled)

        self._pending_system_audio_policy = str(system_audio_policy or "auto")
        self._pending_intent = str(intent or "")
        self._pending_web_ui_enabled = (
            None if web_ui_enabled is None else bool(web_ui_enabled)
        )
        from services.storage.titles import MAX_TITLE_LENGTH

        clean_title = "".join(
            ch for ch in str(title or "").strip() if ord(ch) >= 32 and ord(ch) != 127
        ).strip()[:MAX_TITLE_LENGTH]
        self._pending_title = clean_title
        if cloud and not self._cloud_consent_given():
            # One-time informed consent before any transcript leaves the
            # machine; the controller shows the dialog on the Qt main thread
            # and calls back into on_consent_result.
            self._consent_pending_kind = "start_demo" if demo else "start"
            self.meeting_consent_requested.emit()
            return

        self._launch(
            cloud,
            demo=demo,
            system_audio_policy=self._pending_system_audio_policy,
        )

    def on_consent_result(self, granted: bool) -> None:
        """Continue the pending meeting action after consent resolves."""
        kind, self._consent_pending_kind = self._consent_pending_kind, None
        if kind in ("start", "start_demo"):
            # A declined consent still starts the meeting — transcript-only.
            # _launch releases the start claim taken by start_meeting.
            policy = getattr(self, "_pending_system_audio_policy", "auto")
            self._launch(
                cloud=granted,
                demo=(kind == "start_demo"),
                system_audio_policy=policy,
            )
            return

        # Nothing is waiting to start on this result; drop any stale claim so
        # a later Start Meeting is not blocked forever.
        with self._lock:
            self._starting = False
        if kind == "toggle":
            if granted:
                self._apply_cloud(True)
            else:
                # The panel checkbox is already ticked; put it back so it
                # cannot claim cloud is on while it is off (and re-prompt on
                # the next start). set_meeting_state blocks the checkbox's
                # signals, so this cannot loop back into toggle_cloud.
                self.meeting_state_changed.emit(
                    {"cloud_enabled": False}
                )
                self.meeting_status_update.emit(
                    "AI insights stay off"
                )
        else:
            logger.debug("Consent result received with no pending meeting action")

    def _launch(
        self,
        cloud: bool,
        *,
        demo: bool = False,
        system_audio_policy: str = "auto",
        web_ui_enabled: Optional[bool] = None,
    ) -> None:
        """Kick off the meeting start on a dedicated thread.

        ``MeetingEngine.start()`` loads a Whisper model and boots the web
        server, so it must not run on the Qt main thread. The runtime's
        ``_starting`` claim excludes dictation without telling the UI that a
        meeting is active before required startup checks have passed.

        """
        try:
            from services.audio.audio_player import stop_playback

            # Before capture opens: the meeting would record History playback.
            stop_playback()
        except Exception:
            logger.warning("Could not stop playback before a meeting", exc_info=True)
        try:
            settings_manager.save_setting(
                SettingsKey.MEETING_CLOUD_LAST_ENABLED, cloud
            )
        except Exception as exc:
            logger.warning(f"Could not persist meeting cloud toggle: {exc}", exc_info=True)

        pending_web_ui = getattr(self, "_pending_web_ui_enabled", None)
        web_ui_override = (
            pending_web_ui
            if web_ui_enabled is None
            else bool(web_ui_enabled)
        )
        if web_ui_override is not None:
            try:
                settings_manager.save_setting(
                    SettingsKey.MEETING_WEB_UI_ENABLED, bool(web_ui_override)
                )
            except Exception as exc:
                logger.warning(
                    f"Could not persist meeting web UI toggle: {exc}", exc_info=True
                )
        web_ui = (
            bool(web_ui_override)
            if web_ui_override is not None
            else resolve_meeting_web_ui_enabled()
        )

        self._state.active = False
        with self._lock:
            # A new meeting replaces any retained post-meeting finalization.
            self._finalizing = False
            self._finalization = None
            self._card_meeting_id = None
            self._deferred_start_errors = []
        self.meeting_status_update.emit(
            "Starting demo meeting..." if demo else "Starting meeting..."
        )
        self.meeting_state_changed.emit(
            {"active": False, "paused": False, "status": "starting",
             "cloud_enabled": cloud, "web_ui_enabled": web_ui,
             "finalization": None}
        )
        threading.Thread(
            target=self._start_worker,
            args=(cloud, demo, str(system_audio_policy or "auto")),
            kwargs={"web_ui_enabled": web_ui_override},
            name="meeting-start", daemon=True,
        ).start()

    def _start_worker(
        self,
        cloud: bool,
        demo: bool = False,
        system_audio_policy: str = "auto",
        web_ui_enabled: Optional[bool] = None,
    ) -> None:
        engine = None
        options = None
        try:
            from meeting.engine import MeetingEngine

            self._shutdown_archive_dashboard()
            self._shutdown_engine()  # drop a previous (ended) session's server
            options = self._build_options(
                cloud,
                demo=demo,
                system_audio_policy=system_audio_policy,
                web_ui_enabled=web_ui_enabled,
            )
            # Retained background dashboards may still own the configured port.
            with self._lock:
                if self._background_engines:
                    options.server_port = 0
            engine = MeetingEngine(options, repository=self._repository())
            engine.model_lease = self._model_lease()
            engine.add_listener(
                lambda kind, payload: self._queue_engine_event(
                    engine, kind, payload
                )
            )
            # Publish before starting: start() takes seconds to bring up
            # capture, ASR, the web server and the agent, and a cleanup()
            # landing in that window would otherwise find no engine and
            # orphan all of them. MeetingEngine.shutdown() waits out an
            # in-flight start, so an early handle is safe.
            with self._lock:
                self._engine = engine
            # Free the dictation model before start() loads the meeting's own.
            # Both resolve "auto" through the same whisper_model setting, so
            # without this the identical weights sit in memory twice. Safe on
            # this thread: Quick Record waits for the live meeting engine,
            # and cleanup()'s ~1s of CUDA teardown is hidden behind the
            # "Starting meeting..." status.
            if getattr(options, "asr_remote", None) is None:
                self.controller.release_local_engine()
            result = engine.start()
            _require_dashboard_address(engine, result, options)
        except Exception as exc:
            self._start_failed(engine, exc)
            return

        deferred_errors = self._adopt_started_engine(engine, result)
        if deferred_errors is None:
            return
        effective_web_ui = bool(
            getattr(options, "web_ui_enabled", bool(self._host_url))
        )
        self._announce_started(
            engine, result, cloud=cloud, demo=demo, web_ui=effective_web_ui
        )
        for message in deferred_errors:
            self.meeting_error.emit(message)

    def _start_failed(self, engine, exc: Exception) -> None:
        """Undo a start that raised; called from its ``except`` block."""
        logger.error("Failed to start meeting", exc_info=True)
        with self._lock:
            self._starting = False
            if engine is not None and self._engine is engine:
                self._engine = None
            self._host_url = None
            self._guest_url = None
            self._finalizing = False
            self._finalization = None
            self._card_meeting_id = None
            self._deferred_start_errors = []
        self._state.active = False
        with self._lock:
            self._pending_call_app_id = None
            self._pending_call_app_label = None
            self._pending_call_title = ""
            self._pending_call_auto_started = False
            watcher = self._call_watcher
        if watcher is not None:
            watcher.notify_meeting_stopped()
        # A start that failed before _start_asr ran emits no
        # "asr_released", so the lease has to be released here.
        # restore_local_engine is flag-guarded, so a duplicate call from
        # the event is a no-op.
        self.controller.restore_local_engine()
        message = str(exc)
        if message.startswith("LINUX_SYSTEM_AUDIO_REQUIRED:"):
            message = (
                "System audio became unavailable while starting. "
                "Retry detection or continue microphone-only."
            )
        self.meeting_error.emit(
            f"Could not start the meeting: {message}"
        )
        self.meeting_state_changed.emit(
            {
                "active": False,
                "paused": False,
                "status": "failed",
                "dashboard_available": False,
                "finalization": None,
                "meeting_id": None,
            }
        )
        self._refresh_past_meetings()

    def _adopt_started_engine(self, engine, result) -> Optional[list]:
        """Record a finished start; the errors it deferred, or None if it already ended."""
        with self._lock:
            self._starting = False
            stop = getattr(engine, "_processing_stop", None)
            if isinstance(stop, threading.Event) and stop.is_set():
                # A host may End/Quit as soon as the dashboard opens. Its
                # terminal events own the UI; this delayed start completion
                # must not announce an already-ended meeting as active.
                self._deferred_start_errors = []
                return None
            self._engine = engine
            # The engine's server_started event usually landed first (and
            # already announced the URLs); keep those values when the start
            # result omits them.
            self._host_url = (
                result.get("host_url") or result.get("url") or self._host_url
            )
            self._guest_url = result.get("guest_url") or self._guest_url
            deferred_errors = list(self._deferred_start_errors)
            self._deferred_start_errors = []
        return deferred_errors

    def _announce_started(
        self,
        engine,
        result,
        *,
        cloud: bool,
        demo: bool,
        web_ui: Optional[bool] = None,
    ) -> None:
        # No meeting_server_started emit here: the engine's own server_started
        # event already carried the URLs to the UI, and a second emit opens a
        # second dashboard tab.
        self.meeting_status_update.emit(
            "Demo meeting loaded — End to test cleanup and the report"
            if demo else "Meeting in progress"
        )
        self._state.active = True
        with self._lock:
            app_id = self._pending_call_app_id
            app_label = self._pending_call_app_label
            auto_started = self._pending_call_auto_started
            self._pending_call_app_id = None
            self._pending_call_app_label = None
            self._pending_call_title = ""
            self._pending_call_auto_started = False
            watcher = self._call_watcher
            has_dashboard = bool(self._host_url)
        if watcher is not None and not demo:
            watcher.notify_meeting_started(
                app_id=app_id,
                app_label=app_label,
                started_automatically=auto_started,
            )
        effective_web_ui = has_dashboard if web_ui is None else bool(web_ui)
        self.meeting_state_changed.emit(
            {"active": True, "paused": False, "status": "active",
             "meeting_id": getattr(engine, "meeting_id", None),
             "cloud_enabled": cloud, "web_ui_enabled": effective_web_ui,
             "dashboard_available": has_dashboard, **_clock_fields(engine)}
        )
        store = getattr(engine, "store", None)
        if store is not None:
            digest_fn = getattr(engine, "live_state_digest", None)
            if callable(digest_fn):
                try:
                    digest = digest_fn()
                    if isinstance(digest, dict):
                        self.meeting_live_digest.emit(digest)
                except Exception:
                    logger.debug("Could not emit initial live digest", exc_info=True)
            get_transcript = getattr(engine, "get_transcript", None)
            if callable(get_transcript):
                try:
                    initial_rows = list(get_transcript() or [])
                    if initial_rows:
                        self._emit_formatted_segments(
                            initial_rows, replace=True, engine=engine
                        )
                except Exception:
                    logger.debug("Could not emit initial live segments", exc_info=True)
        logger.info(
            "Demo meeting started: %s" if demo else "Meeting started: %s",
            result.get("meeting_id"),
        )
        if not demo and result.get("meeting_id"):
            # Queued now and sent once it has finished (see RecordSync),
            # when this computer keeps its records on its paired host.
            from services.remote_records.sync import record_sync

            record_sync.record_saved("meeting", str(result["meeting_id"]))

    def _build_options(
        self,
        cloud: bool,
        *,
        demo: bool = False,
        system_audio_policy: str = "auto",
        web_ui_enabled: Optional[bool] = None,
    ):
        from meeting.engine import MeetingEngineOptions
        from services.audio.audio_devices import load_priority

        settings = settings_manager.load_all_settings()
        remote = None
        if not demo and resolve_meeting_asr_source(settings) == "remote":
            from meeting.asr.remote import remote_route
            remote = remote_route(settings)
        from services.ai.meeting_agent_route import resolve_meeting_agent_route

        route = resolve_meeting_agent_route(settings)
        backup_agent = resolve_meeting_backup_agent(settings)

        speaker_backend = (
            MeetingSpeakerIdBackend.LOCAL
            if demo
            else resolve_meeting_speaker_id_backend(settings)
        )
        want_speaker_model = (
            not demo and speaker_backend != MeetingSpeakerIdBackend.OFF
        )

        effective_title = (
            "Demo Planning Sync"
            if demo
            else (self._pending_title or self._pending_call_title or "")
        )
        pending_web_ui = getattr(self, "_pending_web_ui_enabled", None)
        effective_web_ui = (
            bool(web_ui_enabled)
            if web_ui_enabled is not None
            else (
                bool(pending_web_ui)
                if pending_web_ui is not None
                else resolve_meeting_web_ui_enabled(settings)
            )
        )
        return MeetingEngineOptions(
            title=effective_title,
            intent=self._pending_intent,
            cloud_enabled=cloud,
            mic_priority=tuple(load_priority(settings, manager=settings_manager)),
            asr_model=resolve_meeting_whisper_model(settings),
            asr_remote=remote,
            asr_language=resolve_meeting_language(settings),
            llm_provider=route.provider,
            llm_model=route.model,
            llm_endpoint=route.endpoint,
            agent_core_kind=route.kind,
            sidecar_payload_dir=route.payload_dir,
            backup_agent_kind=backup_agent,
            backup_agent_model=resolve_meeting_agent_model(backup_agent, settings),
            diarization_model_path=(
                speaker_model_path() if want_speaker_model else None
            ),
            diarization_model_resolver=(
                ensure_speaker_model if want_speaker_model else None
            ),
            speaker_id_backend=speaker_backend,
            speaker_id_audio_consent=(
                False if demo
                else resolve_meeting_audio_upload_consent(settings)
            ),
            server_bind=resolve_meeting_server_bind(settings),
            server_port=resolve_meeting_server_port(settings),
            spool_root=self._meetings_root(settings),
            end_redecode=(
                False if demo else resolve_meeting_end_redecode(settings)
            ),
            redecode_coverage_guard=resolve_meeting_redecode_coverage_guard(settings),
            end_polish=resolve_meeting_end_polish(settings),
            end_report=resolve_meeting_end_report(settings),
            insight_review=resolve_meeting_insight_review(settings),
            report_views=resolve_meeting_report_views(settings),
            demo_mode=demo,
            system_audio_policy=str(system_audio_policy or "auto"),
            echo_cancellation=not demo,
            web_ui_enabled=effective_web_ui,
        )

    def pause_meeting(self) -> None:
        engine = self._engine
        if engine is None or not self.is_active:
            return
        try:
            engine.pause()
        except Exception as exc:
            logger.error(f"Failed to pause meeting: {exc}", exc_info=True)
            self.meeting_error.emit(f"Could not pause the meeting: {exc}")
            return
        self.meeting_status_update.emit("Meeting paused")
        self.meeting_state_changed.emit(
            {"active": True, "paused": True, "status": "paused", **_clock_fields(engine)}
        )
        from services.automation import catalog, events

        events.publish(
            catalog.MEETING_PAUSED,
            catalog.meeting_paused(str(getattr(engine, "meeting_id", "") or "")),
        )

    def resume_meeting(self) -> None:
        engine = self._engine
        if engine is None or not self.is_active:
            return
        try:
            engine.resume()
        except Exception as exc:
            logger.error(f"Failed to resume meeting: {exc}", exc_info=True)
            self.meeting_error.emit(f"Could not resume the meeting: {exc}")
            return
        self.meeting_status_update.emit("Meeting in progress")
        self.meeting_state_changed.emit(
            {"active": True, "paused": False, "status": "active", **_clock_fields(engine)}
        )
        from services.automation import catalog, events

        events.publish(
            catalog.MEETING_RESUMED,
            catalog.meeting_resumed(str(getattr(engine, "meeting_id", "") or "")),
        )

    def end_meeting(self) -> None:
        """End the meeting and finalize it (UI/tray callback target).

        ``MeetingEngine.end()`` is asynchronous internally (stops capture,
        drains ASR, runs consolidation); the ``ended`` listener event marks
        completion and releases exclusive mode.
        """
        engine = self._engine
        if engine is None or not self.is_active:
            return
        try:
            engine.end()
        except Exception as exc:
            logger.error(f"Failed to end meeting: {exc}", exc_info=True)
            self.meeting_error.emit(f"Could not end the meeting: {exc}")
            return
        if self._call_watcher is not None:
            self._call_watcher.notify_meeting_ending()
        self.meeting_status_update.emit(
            "Ending meeting — finishing transcription..."
        )
        self.meeting_state_changed.emit(
            {"active": True, "paused": False, "status": "ending"}
        )

    def retry_insights(self) -> None:
        self.retry_finalization("failed")

    def retry_speakers(self) -> None:
        self.retry_finalization("speaker_id")

    def retry_finalization(
        self, from_step: str = "failed", meeting_id: Optional[str] = None,
    ) -> None:
        """Retry finalization from a step, or from the earliest failed step.

        Args:
            from_step: Step id to start from, or ``failed``.
            meeting_id: Meeting to retry; defaults to the current engine's
                meeting, then the Past Meetings card, then the newest meeting.
        """
        step_key = str(from_step or "failed").strip() or "failed"
        if self._retry_refused(step_key):
            return
        retry = self._claim_retry(meeting_id, step_key)
        if retry is None:
            return

        if step_key in {"failed", "redecode"}:
            ensure = getattr(self.controller, "ensure_local_model_available", None)
            if callable(ensure):
                try:
                    ensure()
                except Exception:
                    logger.exception("Could not ensure the local Whisper model")

        self.meeting_status_update.emit("Retrying post-meeting steps…")
        threading.Thread(
            target=self._retry_worker, args=(retry,),
            name="meeting-retry-finalization", daemon=True,
        ).start()

    def _retry_refused(self, step_key: str) -> bool:
        """Whether a retry can't start now; the status line says why."""
        if getattr(self.controller, "_backup_in_progress", False) is True:
            self.meeting_status_update.emit("Wait for backup or restore preparation to finish")
            return True
        if step_key == "speaker_id":
            # The retry skips a refused speaker pass anyway; refusing here
            # also spares re-running the steps after it for nothing.
            reason = self._speaker_rerun_fields()["speaker_rerun_reason"]
            if reason:
                logger.info("Speaker re-run refused: %s", reason)
                self.meeting_status_update.emit(reason)
                return True
        return False

    def _claim_retry(
        self, meeting_id: Optional[str], step_key: str,
    ) -> Optional[_FinalizationRetry]:
        """Mark the meeting as finalizing for a retry, or None when it can't be."""
        from meeting.refinalize import is_running

        with self._lock:
            if (
                self._starting
                or self._state.active
                or self.is_active
                or self._finalizing
                or getattr(self.controller, "_backup_in_progress", False) is True
            ):
                logger.warning(
                    "Cannot retry finalization: meeting is active, starting, "
                    "or already finalizing"
                )
                return None
            engine = self._engine
            meeting_id = (
                meeting_id
                or getattr(engine, "meeting_id", None)
                or self._card_meeting_id
                or self._newest_meeting_id()
            )
            if not meeting_id:
                logger.warning("Cannot retry finalization: no meeting found")
                return None
            if meeting_id in self._background_engines:
                self.meeting_status_update.emit(
                    "This meeting is still finishing in the background."
                )
                return None
            if is_running(meeting_id):
                # The dashboard (or recovery) holds the one-run claim; a
                # second run would only fail and overwrite its progress.
                self.meeting_status_update.emit(RETRY_BUSY_MESSAGE)
                return None
            self._card_meeting_id = meeting_id
            self._retry_generation += 1
            self._retry_meeting_id = meeting_id
            self._background_ready = False
            self.meeting_state_changed.emit({"background_available": False})
            self._finalizing = True
            self._finalization = {
                "status": "running",
                "message": "Retrying post-meeting steps…",
            }
            return _FinalizationRetry(engine, meeting_id, step_key, self._retry_generation)

    def _newest_meeting_id(self) -> Optional[str]:
        recent = self._repository().list_meetings()
        return recent[0].get("id") if recent else None

    def _retry_worker(self, retry: _FinalizationRetry) -> None:
        from meeting.refinalize import FinalizationBusyError, FinalizationClaim

        meeting_id = retry.meeting_id
        message = RETRY_FAILED_MESSAGE
        finalization: Dict[str, Any] = {"status": "failed", "message": message}
        try:
            retry.claim = FinalizationClaim(meeting_id)
            with self._lock:
                self._retry_claim = retry.claim
            self._publish_finalization(
                meeting_id,
                {"status": "running", "message": "Retrying post-meeting steps…"},
                engine=retry.engine,
                retry_generation=retry.generation,
            )
            finalization = self._rerun_finalization(retry)
            message = finalization["message"]
        except FinalizationBusyError:
            # Another run won admission. Do not publish an unowned
            # snapshot over its progress.
            message = RETRY_BUSY_MESSAGE
            finalization = self._stored_finalization(meeting_id)
            retry.publish_engine = None
        except Exception as exc:
            logger.exception(
                "Retry finalization worker raised for meeting %s", meeting_id
            )
            message = f"Post-meeting retry failed: {exc}"
            finalization = {"status": "failed", "message": message}
        finally:
            if retry.claim is not None and _engine_runs(retry.engine, meeting_id):
                try:
                    retry.engine.revoke_agent_writes()
                except Exception:
                    logger.exception(
                        "Could not revoke agent writes after finalization retry"
                    )
        self._finish_retry(retry, finalization, message)

    def _rerun_finalization(self, retry: _FinalizationRetry) -> Dict[str, Any]:
        """Run the post-meeting steps; their final snapshot, with status and message set."""
        from meeting.refinalize import rerun_finalization
        from services.ai.meeting_rerun import rerun_options

        engine, meeting_id, claim = retry.engine, retry.meeting_id, retry.claim
        repo = self._repository()
        meeting = repo.get_meeting(meeting_id) or {}
        store = None
        if _engine_runs(engine, meeting_id):
            store = getattr(engine, "store", None)
            try:
                engine.allow_agent_writes()
            except Exception:
                logger.exception(
                    "Could not allow agent writes for finalization retry"
                )

        def _progress(snapshot: Dict[str, Any]) -> None:
            if claim is not None and not claim.is_active:
                return
            self._publish_finalization(
                meeting_id, snapshot, engine=engine,
                retry_generation=retry.generation,
            )

        result = rerun_finalization(
            repo,
            meeting_id,
            from_step=retry.step_key,
            store=store,
            _claim=claim,
            progress_cb=_progress,
            # Only the redecode step loads a model, and only it takes
            # the lease — a polish-only retry never touches the
            # dictation engine.
            model_lease=self._model_lease(),
            **rerun_options(meeting),
        )
        finalization = dict(result.get("finalization") or {})
        status = str(finalization.get("status") or (
            "completed" if result.get("ok") else "failed"
        ))
        message = str(
            finalization.get("message")
            or result.get("error")
            or RETRY_FAILED_MESSAGE
        )
        finalization["status"] = status
        finalization["message"] = message
        return finalization

    def _finish_retry(
        self, retry: _FinalizationRetry, finalization: Dict[str, Any], message: str,
    ) -> None:
        """Publish a retry's outcome and give up its ownership of the meeting."""
        engine, meeting_id, claim = retry.engine, retry.meeting_id, retry.claim
        try:
            if claim is not None:
                self._publish_finalization(
                    meeting_id, finalization, engine=retry.publish_engine,
                    retry_generation=retry.generation,
                )
            self._queue_engine_event(
                engine, "retry_status",
                {"message": message, "meeting_id": meeting_id},
                retry_generation=retry.generation,
            )
            self._refresh_past_meetings()
        except Exception:
            logger.exception("Could not publish retry outcome for %s", meeting_id)
            if claim is not None:
                self._queue_engine_event(
                    engine, "retry_finalization",
                    {"active": False, "meeting_id": meeting_id,
                     "finalization": {**finalization, "content_summary": {}}},
                    retry_generation=retry.generation,
                )
        finally:
            # A terminal progress callback is not the worker's completion:
            # retain ownership until cleanup and publication have finished.
            with self._lock:
                if retry.generation == self._retry_generation:
                    self._finalization = finalization
                    self._card_meeting_id = meeting_id
                    self._retry_meeting_id = None
                    self._retry_claim = None
                    self._finalizing = False
            if claim is not None:
                claim.release()
            self._wake_record_sync(meeting_id)

    def _stored_finalization(self, meeting_id: str) -> Dict[str, Any]:
        """The finalization persisted for ``meeting_id`` right now."""
        from meeting.state.schema import FinalizationState
        from meeting.stored import stored_state_dict

        try:
            meeting = self._repository().get_meeting(meeting_id) or {}
            data = stored_state_dict(meeting)
            return FinalizationState.coerce(
                data.get("finalization"),
                cloud_enabled=bool(data.get("cloud_enabled")),
                meeting_status=str(meeting.get("status") or "ended"),
            ).to_dict()
        except Exception:
            logger.exception("Could not read stored finalization for %s", meeting_id)
            return {"status": "running", "message": RETRY_BUSY_MESSAGE}

    def _publish_finalization(
        self,
        meeting_id: str,
        finalization: Dict[str, Any],
        *,
        engine: Any = None,
        retry_generation: Optional[int] = None,
    ) -> None:
        with self._lock:
            if (retry_generation is not None
                    and retry_generation != self._retry_generation):
                return
        payload = dict(finalization or {})
        payload["content_summary"] = self._meeting_content_summary(meeting_id)
        if (
            engine is not None
            and getattr(engine, "meeting_id", None) == meeting_id
        ):
            try:
                engine.publish_finalization(payload)
                return
            except Exception:
                logger.exception(
                    "Could not publish finalization on the live engine"
                )
        emit = {
            "active": False,
            "meeting_id": meeting_id,
            "finalization": payload,
        }
        try:
            meeting = self._repository().get_meeting(meeting_id)
        except Exception:
            logger.exception("Could not read meeting %s to publish finalization", meeting_id)
            meeting = None
        if meeting:
            emit["status"] = str(meeting.get("status") or "ended")
            emit.update(self._meeting_identity_fields(meeting, payload))
        self._queue_engine_event(
            engine, "retry_finalization", emit,
            retry_generation=retry_generation,
        )

    def toggle_web_ui(self, enabled: bool) -> None:
        """Enable or disable the optional browser dashboard (pre-meeting or live)."""
        enabled = bool(enabled)
        try:
            settings_manager.save_setting(
                SettingsKey.MEETING_WEB_UI_ENABLED, enabled
            )
        except Exception as exc:
            logger.warning(
                f"Could not persist meeting web UI toggle: {exc}", exc_info=True
            )
        self.meeting_state_changed.emit({"web_ui_enabled": enabled})
        with self._lock:
            engine = self._engine if self.is_active else None
        if engine is None:
            self.meeting_status_update.emit(
                "Web UI on for next meeting"
                if enabled
                else "Web UI off — meetings open in OpenWhisper"
            )
            return
        threading.Thread(
            target=self._toggle_web_ui_worker,
            args=(engine, enabled),
            name="meeting-web-ui-toggle",
            daemon=True,
        ).start()

    def _toggle_web_ui_worker(self, engine: Any, enabled: bool) -> None:
        try:
            engine.set_web_ui_enabled(enabled)
        except Exception as exc:
            logger.error(f"Failed to toggle meeting Web UI: {exc}", exc_info=True)
            self.meeting_error.emit(f"Could not change Web UI: {exc}")
            with self._lock:
                has_server = bool(self._host_url)
            self.meeting_state_changed.emit({"web_ui_enabled": has_server})
            return
        if not enabled:
            self.meeting_status_update.emit(
                "Web UI stopped — continuing in OpenWhisper"
            )

    def set_live_title(self, title: str) -> bool:
        """Update the active meeting title from the desktop UI."""
        engine = self._engine
        if engine is None or not self.is_active:
            return False
        setter = getattr(engine, "set_live_title", None)
        if not callable(setter):
            return False
        try:
            return bool(setter(title))
        except Exception as exc:
            logger.error(f"Failed to set live meeting title: {exc}", exc_info=True)
            return False

    def live_screenshot_folder(self, meeting_id: str) -> str:
        """Resolve the actual recording directory again after the annotation overlay closes."""
        if not meeting_id or not self.is_active or not _engine_runs(self._engine, meeting_id):
            return ""
        meeting = self._repository().get_meeting(meeting_id) or {}
        if meeting.get("origin_device_id") or meeting.get("status") != "active":
            return ""
        return str(meeting.get("spool_dir") or "")

    def add_live_note(self, text: str) -> bool:
        """Add a timestamped user note to the active meeting."""
        engine = self._engine
        if engine is None or not self.is_active:
            return False
        adder = getattr(engine, "add_live_user_note", None)
        if not callable(adder):
            return False
        try:
            return bool(adder(text))
        except Exception as exc:
            logger.error(f"Failed to add live meeting note: {exc}", exc_info=True)
            return False

    def open_dashboard(self) -> None:
        url = self._host_url
        card_id = self._card_meeting_id
        live_id = getattr(self._engine, "meeting_id", None) if self._engine else None
        # A leftover from a different past meeting must not reuse the live URL
        # without a history target — that would open the wrong session.
        if not self.is_active and card_id and card_id != live_id:
            self.open_past_meeting(card_id)
            return
        if not url:
            if (
                self.is_active
                and self._engine is not None
                and callable(getattr(self._engine, "set_web_ui_enabled", None))
            ):
                self.toggle_web_ui(True)
                return
            # A retained finalization card may outlive its original server.
            if card_id:
                self.open_past_meeting(card_id)
                return
            self._report_dashboard_error(
                "No meeting dashboard is available. Start a meeting or open "
                "one from Past Meetings."
            )
            return
        # Never log the path: it carries the host token, which grants full
        # host authority over the meeting.
        logger.info(f"Opening meeting dashboard: {redact_meeting_url(url)}")
        webbrowser.open(url)

    @contextmanager
    def meeting_editor(self, meeting_id: str):
        # Keep a host-only viewing copy here while the user is editing it.
        with self._lock:
            self._open_meeting_editors.add(meeting_id)
        try:
            yield (
                partial(self.load_meeting_editor, meeting_id),
                partial(self.save_meeting_editor, meeting_id),
            )
        finally:
            with self._lock:
                self._open_meeting_editors.discard(meeting_id)
            self._wake_record_sync()

    def _editable_meeting(self, meeting_id: str) -> dict:
        from meeting.editor import SavedMeetingEditError

        if self._archive_starting or self.meeting_busy(meeting_id):
            raise SavedMeetingEditError("busy", "Wait for the meeting's current work to finish.")
        meeting = self._repository().get_meeting(meeting_id)
        if meeting is None:
            raise SavedMeetingEditError(
                "not_found", "This meeting is no longer available on this computer."
            )
        if meeting.get("origin_device_id") is not None:
            # A paired computer's copy is replaced by its next upload.
            raise SavedMeetingEditError(
                "not_found", "This meeting belongs to a paired computer. Edit it there."
            )
        if meeting["status"] not in {"ended", "failed", "canceled"}:
            raise SavedMeetingEditError(
                "busy", "Finish or recover this meeting before editing it."
            )
        return meeting

    def load_meeting_editor(self, meeting_id: str, cursor: tuple | None = None):
        from meeting.editor import load_editor_page

        return load_editor_page(
            self._repository(), self._editable_meeting(meeting_id), cursor,
        )

    def save_meeting_editor(self, meeting_id: str, revision, ops: list[dict]) -> None:
        from meeting.editor import raise_for_rejected

        raise_for_rejected(self.apply_saved_meeting_ops(meeting_id, ops, revision))

    def apply_saved_meeting_ops(self, meeting_id: str, ops: list[dict], revision=None) -> list:
        """Apply one all-or-nothing host batch to a finished local meeting.

        ``revision`` is the saved state the caller based its edits on; None
        applies to the current state. Raises ``SavedMeetingEditError`` when
        the meeting cannot take edits; returns one ``OpResult`` per op.
        """
        from meeting.editor import SavedMeetingEditError, apply_saved_ops
        from meeting.interfaces import SavedMeetingRevision
        from meeting.refinalize import FinalizationBusyError, guard_saved_meeting_edit

        repository = self._repository()
        try:
            with self._lock:
                meeting = self._editable_meeting(meeting_id)
                owner = next(
                    (owner for owner in (self._engine, self._archive_dashboard)
                     if getattr(owner, "meeting_id", None) == meeting_id),
                    None,
                )
                with guard_saved_meeting_edit(meeting_id):
                    results = apply_saved_ops(
                        repository, meeting, revision or SavedMeetingRevision.from_row(meeting),
                        ops, getattr(owner, "store", None),
                    )
        except FinalizationBusyError as exc:
            raise SavedMeetingEditError(
                "busy", "Wait for the meeting's current work to finish."
            ) from exc
        if not any(result.ok for result in results):
            return results

        from services.remote_records.sync import record_sync

        record_sync.record_edited("meeting", meeting_id)
        self._refresh_past_meetings()
        try:
            with self._lock:
                if self._card_meeting_id == meeting_id:
                    row = repository.get_meeting(meeting_id)
                    if row is not None:
                        self.meeting_state_changed.emit(self._meeting_identity_fields(row))
        except Exception:
            logger.exception("Could not refresh the saved meeting card")
        return results

    def show_past_meeting(self, meeting_id: str) -> None:
        """Load one persisted meeting onto the Meeting Mode leftover card.

        Does not start the archive server or open a browser. Refuse while a
        live meeting is running so hydrate cannot emit ``active: False``.
        """
        target_id = str(meeting_id or "").strip()
        if not target_id:
            return
        if self.is_active or self._state.active:
            self.meeting_status_update.emit(
                "Finish the current meeting first."
            )
            return
        try:
            meeting = self._repository().get_meeting(target_id)
            if meeting is None:
                self._report_dashboard_error("That meeting no longer exists")
                return
            if target_id in self._background_engines:
                self.open_past_meeting(target_id)
                return
            self._hydrate_finalization_card(meeting, reveal=True)
        except Exception as exc:
            logger.error("Failed to show past meeting", exc_info=True)
            self._report_dashboard_error(
                f"Could not load the past meeting: {exc}"
            )

    def open_report(self) -> None:
        """Open the leftover meeting's final report in the web dashboard."""
        meeting_id = self._card_meeting_id
        if not meeting_id:
            self._report_dashboard_error(
                "No meeting report is available. Select a meeting from "
                "Past Meetings."
            )
            return
        self.open_past_meeting(meeting_id, view="report")

    def open_past_meeting(self, meeting_id: str, *, view: str = "") -> None:
        """Open one persisted meeting in the host web dashboard.

        Reuses the live/most-recent meeting server when available. After an
        application restart, a lightweight archive dashboard server is started
        without initializing capture, ASR, diarization, or meeting intelligence.

        Args:
            meeting_id: Persisted meeting session id selected in the sidebar.
            view: Optional dashboard view query (``report`` focuses report tabs).
        """
        target_id = str(meeting_id or "").strip()
        if not target_id:
            return
        with self._lock:
            if self._archive_starting:
                self.meeting_status_update.emit(
                    "Opening a past meeting..."
                )
                return
            self._archive_starting = True
        threading.Thread(
            target=self._open_past_meeting_worker,
            args=(target_id, view),
            name="meeting-history-dashboard",
            daemon=True,
        ).start()

    def _open_past_meeting_worker(self, meeting_id: str, view: str = "") -> None:
        try:
            repository = self._repository()
            meeting = repository.get_meeting(meeting_id)
            if meeting is None:
                self._report_dashboard_error("That meeting no longer exists")
                return
            with self._lock:
                background_url = self._background_host_urls.get(meeting_id)
                in_background = meeting_id in self._background_engines
            if in_background:
                if background_url:
                    webbrowser.open(background_url)
                else:
                    self.meeting_status_update.emit(
                        "This meeting is still finishing in the background."
                    )
                return
            self._hydrate_finalization_card(meeting, reveal=True)

            url = self._host_url
            archive = self._archive_dashboard
            if not url and archive is not None and archive.is_running():
                url = archive.host_url

            if not url:
                if self.is_active:
                    self._report_dashboard_error(
                        "The live meeting dashboard is unavailable"
                    )
                    return
                self._shutdown_engine()
                self._shutdown_archive_dashboard()

                from meeting.web.archive import ArchivedMeetingDashboard
                from meeting.web.server import MeetingWebServer

                from services.ai.meeting_agent_route import resolve_meeting_agent_route

                settings = settings_manager.load_all_settings()
                route = resolve_meeting_agent_route(settings, meeting)
                archive = ArchivedMeetingDashboard(
                    repository,
                    meeting,
                    spool_root=self._meetings_root(settings),
                    llm_provider=route.provider,
                    llm_model=route.model,
                    llm_endpoint=route.endpoint,
                    agent_core_kind=route.kind,
                    sidecar_payload_dir=route.payload_dir,
                    model_lease=self._model_lease(),
                )
                server = MeetingWebServer(
                    archive,
                    repository,
                    bind=resolve_meeting_server_bind(settings),
                    port=(
                        0 if self._background_engines
                        else resolve_meeting_server_port(settings)
                    ),
                )
                server.start()
                archive.attach_server(server)
                self._archive_dashboard = archive
                url = server.host_url

            if not url:
                self._report_dashboard_error(
                    "Could not create a meeting dashboard link"
                )
                return

            history_url = _with_history_target(url, meeting_id, view=view)
            logger.info(
                "Opening past meeting dashboard: %s",
                redact_meeting_url(history_url),
            )
            self.meeting_status_update.emit(
                "Opening meeting report" if view == "report"
                else "Opening past meeting"
            )
            webbrowser.open(history_url)
        except Exception as exc:
            logger.error("Failed to open past meeting", exc_info=True)
            self._report_dashboard_error(
                f"Could not open the past meeting: {exc}"
            )
        finally:
            with self._lock:
                self._archive_starting = False

    def _report_dashboard_error(self, message: str) -> None:
        self.meeting_error.emit(str(message))

    def copy_guest_link(self) -> None:
        """Emit the guest URL so the Qt thread can copy it."""
        url = self._guest_url
        if not url:
            self.meeting_status_update.emit("No guest link available yet")
            return
        self.meeting_guest_link_ready.emit(url)

    def toggle_own_agent(self, own: bool) -> None:
        """Hand the next meeting's notes to the user's own agent, or back.

        A running meeting keeps the note taker it started with.
        """
        if self.is_active:
            return
        from services.ai.meeting_agent_route import hand_notes_to_own_agent

        try:
            hand_notes_to_own_agent(bool(own))
        except Exception as exc:
            logger.warning(f"Could not change who takes meeting notes: {exc}", exc_info=True)

    def toggle_cloud(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled and not self._cloud_consent_given():
            self._consent_pending_kind = "toggle"
            self.meeting_consent_requested.emit()
            return
        self._apply_cloud(enabled)

    def _apply_cloud(self, enabled: bool) -> None:
        try:
            settings_manager.save_setting(
                SettingsKey.MEETING_CLOUD_LAST_ENABLED, enabled
            )
        except Exception as exc:
            logger.warning(f"Could not persist meeting cloud toggle: {exc}", exc_info=True)

        engine = self._engine
        if engine is not None and self.is_active:
            try:
                engine.set_cloud_enabled(enabled)
            except Exception as exc:
                logger.error(f"Failed to apply cloud toggle: {exc}", exc_info=True)
                self.meeting_error.emit(
                    f"Could not change AI insights: {exc}"
                )
                return

        self.meeting_state_changed.emit({"cloud_enabled": enabled})
        self.meeting_status_update.emit(
            "AI insights on" if enabled
            else "AI insights off"
        )

    def _cloud_consent_given(self) -> bool:
        return SettingsKey.MEETING_CLOUD_CONSENT_GIVEN.read(
            settings_manager.load_all_settings())

    def finalize_recovered(self, meeting_id: str) -> None:
        """Finalize an interrupted meeting from the recovery dialog."""
        threading.Thread(
            target=self._finalize_recovered_worker, args=(meeting_id,),
            name="meeting-recover", daemon=True,
        ).start()

    def _finalize_recovered_worker(self, meeting_id: str) -> None:
        try:
            from meeting.recovery import finalize_meeting

            repository = self._repository()
            meeting = repository.get_meeting(meeting_id)
            if meeting is None:
                raise ValueError(f"Unknown meeting '{meeting_id}'")
            settings = settings_manager.load_all_settings()
            if not finalize_meeting(
                repository,
                meeting,
                asr_language=resolve_meeting_language(settings),
                model_lease=self._model_lease(),
            ):
                self.meeting_error.emit(
                    "Could not finalize the meeting — "
                    "transcription may still be pending"
                )
                return
            recovered = repository.get_meeting(meeting_id) or meeting
            if str(recovered.get("status") or "") == "failed":
                self.meeting_status_update.emit(
                    "Meeting transcription finished; captured audio remains "
                    "incomplete. Review the partial meeting in History."
                )
                follow_up = None
            else:
                self.meeting_status_update.emit(
                    "Interrupted meeting finalized"
                )
                follow_up = self._recovered_follow_up_step(meeting, settings)
        except Exception as exc:
            logger.error(f"Failed to finalize meeting '{meeting_id}': {exc}", exc_info=True)
            self.meeting_error.emit(
                f"Could not finalize the meeting: {exc}"
            )
            return
        if follow_up:
            # Recovery only transcribes leftover audio; the same retry the
            # Past Meetings card uses runs the steps a live End would have.
            self.retry_finalization(follow_up, meeting_id=meeting_id)

    @staticmethod
    def _recovered_follow_up_step(
        meeting: Dict[str, Any], settings: Dict[str, Any],
    ) -> Optional[str]:
        """Return the first post-meeting step a recovered meeting still needs."""
        if meeting.get("spool_dir") and resolve_meeting_end_redecode(settings):
            return "redecode"
        if not meeting.get("cloud_enabled"):
            return None
        if resolve_meeting_end_polish(settings):
            return "polish"
        if resolve_meeting_end_report(settings):
            return "consolidation"
        return None

    def _model_lease(self):
        """``(acquire, release)`` pair that frees the dictation Whisper model."""
        return (
            self.controller.release_local_engine,
            self.controller.restore_local_engine,
        )

    def copy_live_or_past_transcript(
        self, meeting_id: Optional[str] = None
    ) -> Optional[str]:
        """Export the active meeting's transcript, or a saved meeting's transcript."""
        if not meeting_id and self.is_active and self._engine is not None:
            try:
                from meeting.export.transcript_txt import export_transcript_txt

                engine = self._engine
                segments = list(engine.get_transcript() or [])
                if not any(str(seg.get("text") or "").strip() for seg in segments):
                    self.meeting_status_update.emit("No transcript to copy yet")
                    return None
                store = getattr(engine, "store", None)
                state = (
                    store.snapshot()
                    if store is not None and callable(getattr(store, "snapshot", None))
                    else {}
                )
                live_id = getattr(engine, "meeting_id", None)
                meeting = (
                    self._repository().get_meeting(live_id)
                    if live_id
                    else None
                ) or {"title": str((state or {}).get("title") or "")}
                return export_transcript_txt(meeting, state or {}, segments)
            except Exception as exc:
                logger.exception("Could not copy live meeting transcript")
                self.meeting_error.emit(f"Could not copy the transcript: {exc}")
                return None
        return self.copy_past_meeting_transcript(
            meeting_id or self._card_meeting_id or ""
        )

    def read_meeting_document(
        self, meeting_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Build multi-page Markdown/raw document payload for the native Qt reader."""
        target_id = str(
            meeting_id
            or self._card_meeting_id
            or getattr(self._engine, "meeting_id", "")
            or ""
        ).strip()
        if not target_id:
            self.meeting_status_update.emit("No meeting selected")
            return None
        try:
            import os
            from meeting.content import fallback_meeting_title
            from meeting.export.markdown import export_markdown
            from meeting.export.transcript_txt import (
                export_transcript_txt,
                participant_names,
            )
            from meeting.stored import stored_state_dict
            from meeting.time_utils import (
                format_meeting_duration,
                format_meeting_started_at,
            )

            repo = self._repository()
            meeting = repo.get_meeting(target_id)
            if meeting is None:
                self.meeting_status_update.emit("That meeting no longer exists")
                return None
            engine = self._engine
            store = (
                getattr(engine, "store", None)
                if engine is not None and getattr(engine, "meeting_id", None) == target_id
                else None
            )
            if store is not None and callable(getattr(store, "snapshot", None)):
                state = store.snapshot()
            else:
                state = stored_state_dict(meeting)
            segments = list(repo.get_segments(target_id) or [])
            notes_md = export_markdown(
                meeting, state, segments,
                include_transcript=False, include_intelligence=True,
            ).strip()
            full_md = export_markdown(
                meeting, state, segments,
                include_transcript=True, include_intelligence=True,
            ).strip()
            transcript_md = export_markdown(
                meeting, state, segments,
                include_transcript=True, include_intelligence=False,
            ).strip()
            has_notes = "\n## " in notes_md
            raw_transcript = (
                export_transcript_txt(meeting, state, segments) if segments else None
            )
            if has_notes and segments:
                pages = [
                    {
                        "label": "Summary & Notes",
                        "text": notes_md,
                        "raw": None,
                        "tooltip": "Meeting notes, summary, decisions, and action items",
                    },
                    {
                        "label": "Transcript",
                        "text": transcript_md,
                        "raw": raw_transcript,
                        "tooltip": "Timestamped speaker transcript",
                    },
                    {
                        "label": "Full Document",
                        "text": full_md,
                        "raw": None,
                        "tooltip": "Complete meeting record",
                    },
                ]
            elif has_notes:
                pages = [
                    {
                        "label": "Summary & Notes",
                        "text": notes_md,
                        "raw": None,
                        "tooltip": "Meeting notes and summary",
                    },
                ]
            else:
                pages = [
                    {
                        "label": "Transcript",
                        "text": transcript_md or "*No transcript captured for this meeting.*",
                        "raw": raw_transcript,
                        "tooltip": "Timestamped speaker transcript",
                    },
                ]
            spool_raw = str(meeting.get("spool_dir") or "").strip()
            spool_dir = (
                os.path.abspath(spool_raw)
                if spool_raw and os.path.isdir(os.path.abspath(spool_raw))
                else ""
            )
            status = str(meeting.get("status") or "").lower()
            is_local = not meeting.get("origin_device_id")
            can_edit = status in {"ended", "failed", "canceled"} and is_local
            web_available = status not in {"active", "paused", "ending"}
            has_annotation = False
            if is_local:
                try:
                    from services.storage import annotations as record_annotations

                    ann = record_annotations.get_annotation("meeting", target_id)
                    has_annotation = bool(ann.get("exists"))
                except Exception:
                    logger.debug(
                        "Could not read meeting annotation for %s",
                        target_id,
                        exc_info=True,
                    )
            return {
                "meeting_id": target_id,
                "title": fallback_meeting_title(meeting),
                "ref": str(meeting.get("ref") or "").strip(),
                "started_at": format_meeting_started_at(meeting.get("started_at")),
                "duration": format_meeting_duration(meeting),
                "participants": participant_names(state),
                "segment_count": len(segments),
                "spool_dir": spool_dir,
                "can_edit": can_edit,
                "can_annotate": is_local,
                "has_annotation": has_annotation,
                "web_available": web_available,
                "pages": pages,
            }
        except Exception as exc:
            logger.exception("Could not read meeting document %s", target_id)
            self.meeting_error.emit(f"Could not open the meeting notes: {exc}")
            return None

    def copy_past_meeting_transcript(self, meeting_id: str) -> Optional[str]:
        """Return the exported transcript for a past meeting, or None."""
        target_id = str(meeting_id or "").strip()
        if not target_id:
            return None
        try:
            from meeting.export.transcript_txt import export_transcript_txt

            repo = self._repository()
            meeting = repo.get_meeting(target_id)
            if meeting is None:
                self.meeting_status_update.emit(
                    "That meeting no longer exists"
                )
                return None
            from meeting.stored import stored_state_dict

            state = stored_state_dict(meeting)
            segments = list(repo.get_segments(target_id) or [])
            if not any(str(segment.get("text") or "").strip() for segment in segments):
                self.meeting_status_update.emit("No transcript to copy")
                return None
            return export_transcript_txt(meeting, state, segments)
        except Exception as exc:
            logger.exception("Could not copy transcript for meeting %s", target_id)
            self.meeting_error.emit(
                f"Could not copy the transcript: {exc}"
            )
            return None

    def delete_past_meeting(
        self, meeting_id: str, delete_recordings: bool = True
    ) -> None:
        """Delete a past meeting after UI confirmation.

        Args:
            meeting_id: Persisted meeting to remove from Past Meetings.
            delete_recordings: When True, also purge the meeting audio spool.
                When False, database rows go away and the spool stays on disk.
        """
        target_id = str(meeting_id or "").strip()
        if not target_id:
            return
        live_id = getattr(self._engine, "meeting_id", None)
        if target_id in self._background_engines:
            self.meeting_status_update.emit(
                "This meeting is still finishing in the background."
            )
            return
        if (
            (self.is_active or self._state.active)
            and live_id == target_id
        ):
            self.meeting_status_update.emit(
                "Finish the current meeting first."
            )
            return
        if self.meeting_busy(target_id):
            # Finishing in the foreground, or its post-meeting steps re-running.
            self.meeting_status_update.emit(
                "Wait for this meeting's post-meeting steps to finish."
            )
            return
        threading.Thread(
            target=self._delete_past_meeting_worker,
            args=(target_id, bool(delete_recordings)),
            name="meeting-delete",
            daemon=True,
        ).start()

    def _delete_past_meeting_worker(
        self, meeting_id: str, delete_recordings: bool = True
    ) -> None:
        try:
            from meeting.persist.data_lifecycle import delete_meeting_data

            with self._lock:
                if meeting_id in self._background_engines:
                    return
            repository = self._repository()
            meetings_root = self._meetings_root()
            extra_roots = self._extra_meetings_roots(meetings_root)
            if extra_roots:
                delete_meeting_data(
                    repository,
                    meeting_id,
                    meetings_root,
                    delete_spool=delete_recordings,
                    allowed_roots=extra_roots,
                )
            else:
                delete_meeting_data(
                    repository,
                    meeting_id,
                    meetings_root,
                    delete_spool=delete_recordings,
                )
            with self._lock:
                shown = self._card_meeting_id == meeting_id
            if shown:
                self._hide_finalization_card()
            else:
                self._refresh_past_meetings()
            self.meeting_status_update.emit("Meeting deleted")
        except Exception as exc:
            logger.error(f"Failed to delete meeting '{meeting_id}': {exc}", exc_info=True)
            self.meeting_error.emit(
                f"Could not delete the meeting: {exc}"
            )

    def clear_past_meetings(self, delete_recordings: bool = False) -> None:
        """Clear Past Meetings, optionally purging audio spools.

        The in-progress meeting is never removed. One background worker
        walks the repository rather than spawning a thread per row.
        """
        threading.Thread(
            target=self._clear_past_meetings_worker,
            args=(bool(delete_recordings),),
            name="meeting-clear",
            daemon=True,
        ).start()

    def _clear_past_meetings_worker(self, delete_recordings: bool) -> None:
        try:
            from meeting.persist.data_lifecycle import clear_meetings

            with self._lock:
                skip_ids = set(self._background_engines)
            live_id = getattr(self._engine, "meeting_id", None)
            if (
                (self.is_active or self._state.active)
                and live_id
            ):
                skip_ids.add(str(live_id))
            elif live_id and self.meeting_busy(str(live_id)):
                # Capture ended but the end passes are still writing.
                skip_ids.add(str(live_id))
            with self._lock:
                retry_id = self._retry_meeting_id
            if retry_id:
                skip_ids.add(str(retry_id))
            repository = self._repository()
            meetings_root = self._meetings_root()
            extra_roots = self._extra_meetings_roots(meetings_root)
            if extra_roots:
                clear_meetings(
                    repository,
                    meetings_root,
                    delete_spools=delete_recordings,
                    skip_ids=skip_ids,
                    allowed_roots=extra_roots,
                )
            else:
                clear_meetings(
                    repository,
                    meetings_root,
                    delete_spools=delete_recordings,
                    skip_ids=skip_ids,
                )
            from services.remote_records.sync import record_sync

            record_sync.cleared("meeting", keep=skip_ids)
            with self._lock:
                card_id = self._card_meeting_id
            if card_id and card_id not in skip_ids:
                self._hide_finalization_card()
            else:
                self._refresh_past_meetings()
            if delete_recordings:
                self.meeting_status_update.emit(
                    "Meetings and recordings cleared"
                )
            else:
                self.meeting_status_update.emit("Meetings cleared")
        except Exception as exc:
            logger.error("Failed to clear past meetings: %s", exc, exc_info=True)
            self.meeting_error.emit(
                f"Could not clear past meetings: {exc}"
            )

    def discard_recovered(self, meeting_id: str) -> None:
        """Delete an interrupted meeting and its audio spool."""
        threading.Thread(
            target=self._discard_recovered_worker, args=(meeting_id,),
            name="meeting-discard", daemon=True,
        ).start()

    def _discard_recovered_worker(self, meeting_id: str) -> None:
        try:
            from meeting.persist.data_lifecycle import delete_meeting_data

            repository = self._repository()
            meetings_root = self._meetings_root()
            extra_roots = self._extra_meetings_roots(meetings_root)
            if extra_roots:
                delete_meeting_data(
                    repository,
                    meeting_id,
                    meetings_root,
                    allowed_roots=extra_roots,
                )
            else:
                delete_meeting_data(
                    repository,
                    meeting_id,
                    meetings_root,
                )
            with self._lock:
                shown = self._card_meeting_id == meeting_id
            if shown:
                self._hide_finalization_card()
            else:
                self._refresh_past_meetings()
            self.meeting_status_update.emit(
                "Interrupted meeting discarded"
            )
        except Exception as exc:
            logger.error(f"Failed to discard meeting '{meeting_id}': {exc}", exc_info=True)
            self.meeting_error.emit(
                f"Could not discard the meeting: {exc}"
            )

    def _queue_engine_event(
        self, engine: Any, kind: str, payload: Dict[str, Any],
        *, retry_generation: Optional[int] = None,
    ) -> None:
        with self._lock:
            generation = (self._retry_generation if retry_generation is None
                          else retry_generation)
            claim = self._retry_claim
        queued = dict(payload or {})
        queued["_retry_generation"] = generation
        if claim is not None:
            queued["_finalization_claim"] = claim
        self.meeting_engine_event.emit(engine, kind, queued)

    def _route_engine_event(
        self, engine: Any, kind: str, payload: Dict[str, Any]
    ) -> None:
        # Dispatched on the Qt thread, so even events queued before detachment
        # cannot change a new meeting's card, URLs, active flag, or model lease.
        payload = payload or {}
        with self._lock:
            # A retained engine can serve several retries. Source identity
            # alone cannot reject a previous retry's queued terminal event.
            if (kind in {"status", "retry_finalization", "retry_status"}
                    and payload.get("_retry_generation", self._retry_generation)
                    != self._retry_generation):
                return
            claim = payload.get("_finalization_claim")
            if (kind in {"status", "retry_finalization", "retry_status"}
                    and claim is not None and not claim.is_current):
                return
            if kind in {"retry_finalization", "retry_status"}:
                if payload.get("meeting_id") != self._card_meeting_id:
                    return
            if kind == "retry_finalization":
                emit = dict(payload)
                emit.pop("_retry_generation", None)
                emit.pop("_finalization_claim", None)
                self._apply_finalization(
                    emit["finalization"], emit, meeting_id=emit["meeting_id"],
                )
                self.meeting_state_changed.emit(emit)
            elif kind == "retry_status":
                self.meeting_status_update.emit(str(payload["message"]))
            elif engine is self._engine:
                self._on_engine_event(kind, payload)
                self._forward_public_event(engine, kind, payload)
            elif engine in self._background_engines.values():
                self._forward_public_event(engine, kind, payload)

    @staticmethod
    def _forward_public_event(engine: Any, kind: str, payload: Dict[str, Any]) -> None:
        """Publish the live API's meeting.* event for one engine event; never raises."""
        try:
            from services.automation import meeting_events

            meeting_events.forward(
                kind, payload, meeting_id=str(getattr(engine, "meeting_id", "") or "")
            )
        except Exception:
            logger.debug("Could not publish a meeting event", exc_info=True)

    #: Engine events and the method that bridges each one to controller signals.
    _ENGINE_EVENT_HANDLERS = {
        "status": "_on_status_event",
        "server_started": "_on_server_started_event",
        "server_stopped": "_on_server_stopped_event",
        "segments": "_on_segments_event",
        "speech_preview": "_on_speech_preview_event",
        "state_changed": "_on_state_changed_event",
        "error": "_on_error_event",
        "background_ready": "_on_background_ready_event",
        "asr_released": "_on_asr_released_event",
        "ended": "_on_ended_event",
        "intelligence": "_on_intelligence_event",
    }
    #: Engine events only the browser dashboard shows. Command acknowledgements
    #: (voice_feedback) reach it over its own socket, so the desktop app shows
    #: no second bubble of its own.
    _DASHBOARD_ONLY_EVENTS = (
        "voice_feedback",
        "voice_command",
        "human_guidance",
        "note_adjustment_requested",
        "redecoded",
        "external_finalization_ready",
        "custom_report_requested",
    )

    def _on_engine_event(self, kind: str, payload: Dict[str, Any]) -> None:
        """Bridge one engine listener event to controller signals.

        The source-checked Qt dispatch keeps detached engines out of this path.
        Finalization outcomes are non-modal status updates — never meeting_error.
        """
        try:
            payload = payload or {}
            if kind in self._DASHBOARD_ONLY_EVENTS:
                return
            handler = self._ENGINE_EVENT_HANDLERS.get(kind)
            if handler is None:
                logger.debug(f"Unhandled meeting engine event: {kind}")
                return
            getattr(self, handler)(payload)
        except Exception as exc:  # never propagate into engine threads
            logger.error(f"Error bridging meeting event '{kind}': {exc}", exc_info=True)

    def _on_status_event(self, payload: Dict[str, Any]) -> None:
        status = payload.get("status", "")
        finalization = payload.get("finalization")
        state_payload: Dict[str, Any] = {}
        if isinstance(payload.get("speech"), dict):
            state_payload["speech"] = dict(payload["speech"])
        if isinstance(payload.get("capture"), dict):
            state_payload["capture"] = dict(payload["capture"])
        if status:
            state_payload["status"] = str(status)
            if status == "ending" and self._call_watcher is not None:
                # The dashboard can also stop capture directly.
                self._call_watcher.notify_meeting_ending()
            # Pause/resume can come from the dashboard, which only
            # changes the engine status; mirror it onto the tab.
            if status in ("active", "paused"):
                state_payload["paused"] = status == "paused"
                state_payload.update(_clock_fields(self._engine))
            # Prefer human notes when present; otherwise keep the short
            # lifecycle status for the status line.
            note = payload.get("note")
            self.meeting_status_update.emit(
                str(note or status)
            )
        if isinstance(finalization, dict):
            self._apply_finalization(finalization, state_payload)
        elif finalization is None and "finalization" in payload:
            with self._lock:
                self._finalizing = self._retry_meeting_id is not None
                self._finalization = None
            state_payload["finalization"] = None
        if state_payload:
            # Capture ownership is engine-derived; status alone must not
            # flip active. Finalization rides along for the Meeting tab.
            if "active" not in state_payload and not self.is_active:
                # After end, keep active=False while finalization updates.
                if self._state.active is False:
                    state_payload.setdefault("active", False)
            self.meeting_state_changed.emit(state_payload)

    def _on_server_started_event(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._host_url = payload.get("host_url") or self._host_url
            self._guest_url = payload.get("guest_url") or self._guest_url
        self.meeting_server_started.emit(dict(payload))

    def _on_server_stopped_event(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._host_url = None
            self._guest_url = None
        self.meeting_state_changed.emit({
            "dashboard_available": False,
            "web_ui_enabled": False,
        })

    def _emit_formatted_segments(
        self,
        rows: list,
        *,
        replace: bool = False,
        engine: Any = None,
    ) -> None:
        from meeting.export.transcript_txt import speaker_name

        target_engine = engine if engine is not None else self._engine
        participants: Dict[str, Dict[str, Any]] = {}
        store = (
            getattr(target_engine, "store", None)
            if target_engine is not None
            else None
        )
        if store is not None:
            try:
                with_state = getattr(store, "with_state", None)
                if callable(with_state):
                    participants = with_state(
                        lambda s: {
                            pid: p.to_dict() if hasattr(p, "to_dict") else dict(p)
                            for pid, p in (getattr(s, "participants", None) or {}).items()
                        }
                    )
                elif callable(getattr(store, "snapshot", None)):
                    participants = dict(
                        (store.snapshot() or {}).get("participants") or {}
                    )
            except Exception:
                logger.debug(
                    "Could not read participants for live segments", exc_info=True
                )
        formatted = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            speaker_label = speaker_name(r, participants)
            formatted.append({
                "id": str(r.get("id") or ""),
                "start_s": float(r.get("start_s") or 0.0),
                "end_s": float(r.get("end_s") or 0.0),
                "speaker": speaker_label,
                "channel": str(r.get("channel") or ""),
                "text": str(r.get("text") or ""),
            })
        self.meeting_live_segments.emit({
            "items": formatted,
            "replace": bool(replace),
        })

    def _on_segments_event(self, payload: Dict[str, Any]) -> None:
        items = list(payload.get("items") or [])
        self._emit_formatted_segments(
            items, replace=bool(payload.get("removed_ids"))
        )

    def _on_speech_preview_event(self, payload: Dict[str, Any]) -> None:
        self.meeting_speech_preview.emit(dict(payload))

    def _on_state_changed_event(self, payload: Dict[str, Any]) -> None:
        digest = dict(payload)
        self.meeting_live_digest.emit(digest)
        if "title" in digest:
            self.meeting_state_changed.emit({
                "title": str(digest.get("title") or ""),
            })

    def _on_error_event(self, payload: Dict[str, Any]) -> None:
        code = str(payload.get("code") or "")
        summary = _MEETING_ERROR_SUMMARIES.get(code, "Unknown engine error")
        logger.error("Meeting error: %s", summary)
        message = payload.get("message") or str(payload)
        with self._lock:
            if self._starting:
                self._deferred_start_errors.append(str(message))
                return
        # A failed decoder can report an error for every saved segment.
        # Keep the latest recovery instructions visible without blocking End.
        meeting_id = getattr(self._engine, "meeting_id", None)
        if code == "asr_chunk_failed" and meeting_id and self.is_active:
            self.meeting_state_changed.emit({
                "transcription_warning": {
                    "meeting_id": meeting_id,
                    "message": str(message),
                },
            })
            return
        self.meeting_error.emit(str(message))

    def _on_background_ready_event(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._background_ready = True
        self.controller.restore_local_engine()
        self.meeting_state_changed.emit({
            "background_available": True,
        })

    def _on_asr_released_event(self, payload: Dict[str, Any]) -> None:
        # Not on "ended": that fires before the offline final pass,
        # which still decodes on the meeting's model.
        self.controller.restore_local_engine()

    def _on_ended_event(self, payload: Dict[str, Any]) -> None:
        self._state.active = False
        status = str(payload.get("status") or "ended")
        with self._lock:
            finalization = dict(self._finalization or {})
            finalizing = self._finalizing
        self.meeting_status_update.emit(
            _ended_message(payload, status, finalizing=finalizing)
        )
        state_payload = {"active": False, "status": status}
        if finalization:
            state_payload["finalization"] = finalization
        watcher = self._call_watcher
        if watcher is not None:
            watcher.notify_meeting_stopped()
        self.meeting_state_changed.emit(state_payload)

    def _on_intelligence_event(self, payload: Dict[str, Any]) -> None:
        online = bool(
            payload.get("online", payload.get("intelligence_online", False))
        )
        self.meeting_status_update.emit(
            "Meeting intelligence online" if online
            else "Meeting intelligence offline — transcript-only"
        )

    def _apply_finalization(
        self,
        finalization: Dict[str, Any],
        state_payload: Dict[str, Any],
        *, meeting_id: Optional[str] = None,
    ) -> None:
        from meeting.state.schema import FinalizationState

        meeting_id = meeting_id or getattr(self._engine, "meeting_id", None)
        normalized = FinalizationState.coerce(finalization).to_dict()
        summary = finalization.get("content_summary")
        normalized["content_summary"] = dict(
            summary if isinstance(summary, dict)
            else self._meeting_content_summary(meeting_id)
        )
        status = normalized["status"]
        message = normalized["message"]
        terminal = status in {
            "completed", "disabled", "unavailable", "failed",
        }
        with self._lock:
            retry_running = self._retry_meeting_id is not None
            finished_now = terminal and self._finalizing and not retry_running
            self._finalization = normalized
            self._finalizing = status == "running" or retry_running
            if meeting_id:
                self._card_meeting_id = meeting_id
        state_payload["finalization"] = normalized
        if status == "running":
            self.meeting_status_update.emit(
                message or "Preparing final insights…"
            )
        elif terminal and message:
            # Persistent non-modal feedback; never a meeting_error dialog.
            self.meeting_status_update.emit(message)
        if finished_now and meeting_id:
            # Queued again in case the storage location changed during the
            # meeting; a no-op while it stays on this computer.
            self._wake_record_sync(str(meeting_id))

    @staticmethod
    def _wake_record_sync(meeting_id: str = "") -> None:
        """A meeting may be ready to go to the paired host now."""
        try:
            from services.remote_records.sync import record_sync

            if meeting_id:
                record_sync.record_saved("meeting", meeting_id)
            else:
                record_sync.wake()
        except Exception:
            logger.debug("Could not wake the record sync", exc_info=True)

    def _shutdown_archive_dashboard(self) -> None:
        archive, self._archive_dashboard = self._archive_dashboard, None
        if archive is None:
            return
        try:
            archive.shutdown()
        except Exception as exc:
            logger.debug("Error shutting down archive dashboard: %s", exc)

    def _shutdown_engine(self, timeout: Optional[float] = None) -> None:
        """Shut down and drop the current engine, if any.

        Args:
            timeout: Seconds to wait for the shutdown. When given, the
                shutdown runs on a daemon thread and is abandoned once the
                budget expires; None blocks until the engine is down.
        """
        with self._lock:
            engine, self._engine = self._engine, None
            # Drop retained dashboard URLs only when the engine itself is torn
            # down (new meeting or app exit) — not merely when capture ends.
            self._host_url = None
            self._guest_url = None
            self._finalizing = False
            self._background_ready = False
        if engine is None:
            return

        def shutdown_engine():
            try:
                engine.shutdown()
            except Exception as exc:
                logger.warning(f"Error shutting down meeting engine: {exc}", exc_info=True)

        if timeout is None:
            shutdown_engine()
            return

        worker = threading.Thread(
            target=shutdown_engine, name="meeting-shutdown", daemon=True
        )
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            # Name the wait that held it up; the budget alone cannot say which
            # of the engine's teardown steps stalled.
            frame = sys._current_frames().get(worker.ident) if worker.ident is not None else None
            stack = "".join(traceback.format_stack(frame)) if frame else ""
            logger.warning(
                f"Meeting engine shutdown still running after {timeout:.1f}s; "
                f"abandoning it so the application can exit. Stuck at:\n{stack}"
            )

    def _repository(self):
        if self._repo is None:
            from meeting.persist.repository import SqlMeetingRepository

            self._repo = SqlMeetingRepository()
        return self._repo

    @staticmethod
    def _meetings_root(settings=None) -> str:
        from services.storage.storage_paths import meetings_dir

        return meetings_dir(settings)

    @staticmethod
    def _allowed_meetings_roots() -> tuple[str, ...]:
        import os

        from services.storage.storage_paths import (
            default_meetings_dir,
            host_client_directories,
            meetings_dir,
        )

        roots = [meetings_dir(), default_meetings_dir()]
        for custom in host_client_directories().values():
            roots.append(os.path.join(custom, "meetings"))
        return tuple(dict.fromkeys(roots))

    @classmethod
    def _extra_meetings_roots(cls, meetings_root: str) -> tuple[str, ...]:
        from services.storage.storage_paths import same_path

        return tuple(
            root
            for root in cls._allowed_meetings_roots()
            if not same_path(root, meetings_root)
        )

    def _meeting_content_summary(
        self,
        meeting_id: Optional[str],
        *,
        meeting: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not meeting_id:
            return {}
        from meeting.content import meeting_preview_text, summarize_meeting_content
        from meeting.export.transcript_txt import speaker_name
        from meeting.stored import stored_state_dict

        repo = self._repository()
        summary = summarize_meeting_content(repo, meeting_id)
        row = meeting
        if row is None:
            try:
                row = repo.get_meeting(meeting_id)
            except Exception:
                logger.exception(
                    "Could not read meeting status for content summary"
                )
        summary["meeting_status"] = str((row or {}).get("status") or "")
        summary.update(self._speaker_rerun_fields())

        summary_is_dict = isinstance(summary, dict)
        try:
            state = stored_state_dict(row or {}) if isinstance(row, dict) else {}
        except Exception:
            state = {}
        raw_participants = state.get("participants")
        participants: Dict[str, Dict[str, Any]] = (
            raw_participants if isinstance(raw_participants, dict) else {}
        )
        raw_cards = state.get("cards")
        cards: Dict[str, Any] = raw_cards if isinstance(raw_cards, dict) else {}

        def _card_count(card_key: str) -> int:
            items = cards.get(card_key)
            if not isinstance(items, list):
                return 0
            return sum(
                1
                for item in items
                if isinstance(item, dict)
                and item.get("status") != "removed"
                and str(item.get("text") or "").strip()
            )

        raw_rs = state.get("rolling_summary")
        if isinstance(raw_rs, dict):
            rolling_summary = str(raw_rs.get("text") or "").strip()
        else:
            rolling_summary = str(raw_rs or "").strip()

        summary_preview = rolling_summary
        if not summary_preview and isinstance(row, dict):
            preview_row = dict(row)
            if summary_is_dict:
                preview_row["content_summary"] = summary
            summary_preview = meeting_preview_text(preview_row)

        segments = []
        get_segments = getattr(repo, "get_segments", None)
        if callable(get_segments):
            try:
                raw_segments = get_segments(meeting_id)
                if isinstance(raw_segments, (list, tuple)):
                    segments = list(raw_segments)
            except Exception:
                logger.debug(
                    "Could not inspect transcript preview for meeting %s",
                    meeting_id,
                    exc_info=True,
                )

        non_empty_segments = [
            seg for seg in segments
            if isinstance(seg, dict) and str(seg.get("text") or "").strip()
        ]
        if summary_is_dict and isinstance(summary.get("transcript_segments"), int):
            segment_count = int(summary["transcript_segments"])
        else:
            segment_count = len(non_empty_segments)

        preview_lines: list[str] = []
        used = 0
        for seg in non_empty_segments:
            text = str(seg.get("text") or "").strip()
            line = f"{speaker_name(seg, participants)}: {text}"
            preview_lines.append(line)
            used += len(line) + 1
            if used >= 240:
                break
        transcript_preview = "\n".join(preview_lines).strip()
        if len(transcript_preview) > 240:
            transcript_preview = transcript_preview[:240].rstrip() + "…"
        if not transcript_preview and summary_is_dict:
            transcript_preview = str(summary.get("preview_text") or "").strip()

        summary["segment_count"] = segment_count
        summary["summary_preview"] = summary_preview
        summary["transcript_preview"] = transcript_preview
        summary["note_count"] = _card_count("live_notes") + _card_count("user_notes")
        summary["action_count"] = _card_count("action_items")
        summary["decision_count"] = _card_count("decisions")
        return summary

    @staticmethod
    def _speaker_rerun_fields() -> Dict[str, Any]:
        """Whether Re-run speakers may upload system audio right now.

        Only the button's look depends on this; the retry applies the same
        gate before anything is uploaded.
        """
        try:
            from services.ai.meeting_rerun import resolve_speaker_pass

            gate = resolve_speaker_pass()
        except Exception:
            logger.exception("Could not check whether speakers can be re-run")
            return {
                "speaker_rerun_offered": False,
                "speaker_rerun_reason": "Speaker identification is unavailable.",
            }
        return {
            "speaker_rerun_offered": gate.offered,
            "speaker_rerun_reason": "" if gate.ok else gate.reason,
        }

    def cleanup(self) -> None:
        """Release the meeting engine on application shutdown.

        Cleanup runs after ``app.exec()`` returns, so the window and tray are
        already gone: a full ``MeetingEngine.shutdown()`` (ASR drain plus a
        final consolidation pass) would leave an invisible process lingering
        for minutes. The wait is bounded instead — the meeting is already
        persisted, so only the tail of a consolidation pass is at risk.
        """
        with self._lock:
            watcher = self._call_watcher
            self._call_watcher = None
        if watcher is not None:
            watcher.stop()
        self._shutdown_archive_dashboard()
        self._shutdown_engine(timeout=SHUTDOWN_JOIN_TIMEOUT_S)
        deadline = time.monotonic() + SHUTDOWN_JOIN_TIMEOUT_S
        with self._lock:
            workers = list(self._background_workers.values())
        for worker in workers:
            worker.join(max(0.0, deadline - time.monotonic()))
        self._state.active = False
