import logging
import sys
import threading
from typing import Any, Callable, Dict, List, Optional
from PyQt6.QtCore import QTimer, QUrl, pyqtSignal, QObject
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication, QCheckBox, QMessageBox, QProgressDialog

from config import config
from services.update.app_update import (
    RELEASES_PAGE_URL,
    ApplyMode,
    DownloadPhase,
    UpdateCheckResult,
    UpdateStatus,
    channel_label,
    detect_channel,
    shows_update_notice,
)
from services.input.hotkey_manager import format_hotkey_display
from services.lifecycle import (
    CODE_CHANGE_POLL_MS,
    RESTART_EXIT_CODE,
    CodeChangeAction,
    MacUpdateHelperPollResult,
    MacUpdateHelperWaiter,
    arm_handoff_watchdog,
    busy_work_label,
    can_offer_setup_fallback,
    code_changed_since_launch,
    consume_previous_apply_error,
    decode_macos_handoff,
    evaluate_code_change_poll,
    execute_windows_update_handoff,
)
from ui_qt.cleanup_agent_offer import CleanupAgentOffer
from ui_qt.clipboard import ClipboardStageResult, TemporaryClipboard
from ui_qt.overlay_state import OverlayState
from ui_qt.main_window import MainWindow
from ui_qt.overlays import WaveformOverlay
from ui_qt.system_tray import SystemTrayManager
from ui_qt.dialogs.app_update_dialog import AppUpdateDialog
from ui_qt.dialogs.settings_destinations import MEETING_VOICE
from ui_qt.dialogs.settings_dialog import (
    DICTIONARY,
    DOWNLOADS,
    HOTKEYS,
    MEETING_FAST,
    MEETING_INTELLIGENCE,
    OVERVIEW,
    SettingsDialog,
)
from ui_qt.utils.font_scale import apply_ui_font_scale, apply_ui_theme
from ui_qt.widgets import TabbedContentWidget
from ui_qt.widgets.transcription_progress import stage_for_overlay_state
from services.settings import (
    SettingsKey,
    resolve_meeting_web_ui_enabled,
    resolve_ui_theme,
    settings_manager,
)
from ui_qt.utils.error_messages import format_action_error

logger = logging.getLogger(__name__)


def _ignore_settings_change(_kind: str) -> None:
    pass


#: Stages that end any live preview and show on the waveform overlay, by the
#: overlay's state attribute for each.
_OVERLAY_WORK_STATES = {
    OverlayState.PROCESSING: "STATE_PROCESSING",
    OverlayState.TRANSCRIBING: "STATE_TRANSCRIBING",
    OverlayState.CLEANING: "STATE_CLEANING",
    OverlayState.REWRITING: "STATE_REWRITING",
}
#: Brief confirmations the overlay plays, by the overlay's state attribute.
_OVERLAY_MOMENT_STATES = {
    OverlayState.STT_ENABLED: "STATE_STT_ENABLE",
    OverlayState.STT_DISABLED: "STATE_STT_DISABLE",
}


# The update hand-off helpers below take the controller rather than being
# methods because the flow is also driven on stand-in controllers.

def _abandon_update(controller, path: str) -> None:
    """Let the update service discard what it staged at ``path``."""
    abandon = getattr(controller, "on_update_abandon", None)
    if abandon:
        abandon(path)


def _fail_update(controller, message: str, **options) -> None:
    """Show an update failure in the open update dialog, or in a warning box."""
    if controller._update_dialog is not None:
        controller._update_dialog.set_error(message, **options)
    else:
        QMessageBox.warning(controller.main_window, "Update failed", message)


def _report_download_error(controller, error: str) -> None:
    offer_setup = can_offer_setup_fallback(controller._last_update_result)
    if controller._update_dialog is not None:
        controller._update_dialog.set_error(error, offer_setup=offer_setup)
    elif controller._update_canceled:
        # The user asked to stop and closed the dialog; a modal
        # "Update failed" box for their own cancel is just noise.
        logger.info("Update stopped after cancel: %s", error)
        controller.set_status("Update canceled")
    else:
        QMessageBox.warning(
            controller.main_window, "Update failed", error
        )


def _drop_download(controller, path: str, message: str) -> None:
    """The download finished but must not be installed."""
    _abandon_update(controller, path)
    if controller._update_dialog is not None:
        controller._update_dialog.set_error(message)


def _apply_macos_download(controller, path: str) -> None:
    mac_transaction = decode_macos_handoff(path)
    if mac_transaction:
        controller._start_macos_update(mac_transaction, path)
        return
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
        if controller._update_dialog is not None:
            controller._update_dialog.set_error("The Mac update disk image could not be opened.")
        return
    controller.exit_for_update()


class UIController(QObject):
    record_started = pyqtSignal()
    record_stopped = pyqtSignal()
    transcription_received = pyqtSignal(str, object)  # fixed text, optional raw
    transcription_error_received = pyqtSignal(str)
    status_changed = pyqtSignal(str)
    _last_recording_cleared = pyqtSignal()
    _retry_progress_changed = pyqtSignal(int, int)
    audio_levels_updated = pyqtSignal(list)
    agent_data_changed = pyqtSignal(str, dict)
    _check_in_setting_changed = pyqtSignal()

    def __init__(self):
        super().__init__()

        self._temporary_clipboard = TemporaryClipboard(
            QApplication.clipboard(), self
        )
        self._temporary_clipboard.restore_failed.connect(
            self._on_clipboard_restore_failed
        )

        self.main_window = MainWindow()
        self._meeting_recovery_scan_dialog: Optional[QMessageBox] = None
        self._meeting_setup_open = False
        from ui_qt.utils.desktop import is_wayland

        self.overlay = WaveformOverlay(self.main_window if is_wayland() else None)
        self.tray_manager = SystemTrayManager(self.main_window)
        self.main_window.set_tray_available(self.tray_manager.available)
        self._dock_icon_sync = None
        if sys.platform == "darwin" and self.tray_manager.available:
            from ui_qt.utils.macos_dock import install_dock_icon_sync

            self._dock_icon_sync = install_dock_icon_sync(QApplication.instance())

        self.is_recording = False
        self.streaming_flow_active = False
        self._transcription_source_tab: int = TabbedContentWidget.TAB_QUICK_RECORD

        self.on_record_start: Optional[Callable] = None
        self.on_record_stop: Optional[Callable] = None
        self.on_record_cancel: Optional[Callable] = None
        self.on_model_changed: Optional[Callable] = None
        self.on_hotkeys_changed: Optional[Callable] = None
        self.on_hotkeys_enabled_changed: Optional[Callable[[bool], None]] = None
        self.on_profile_record_start: Optional[Callable] = None
        self.on_cleanup_profiles_changed: Optional[Callable] = None
        self.on_profile_hotkey_capture: Optional[Callable] = None
        self.on_recording_trigger_mode_changed: Optional[Callable] = None
        self.on_retranscribe: Optional[Callable] = None
        self.on_retry_recordings: Optional[Callable] = None
        self.on_cancel_retries: Optional[Callable] = None
        self.on_upload_audio: Optional[Callable] = None
        self.on_upload_audio_files: Optional[Callable] = None
        self.on_upload_cancel: Optional[Callable] = None
        self.on_whisper_settings_changed: Optional[Callable] = None
        self.on_audio_device_changed: Optional[Callable] = None
        self.on_streaming_settings_changed: Optional[Callable] = None
        self.on_hf_policy_changed: Optional[Callable] = None
        # A Settings page module changed something the app caches, by kind
        # ("transforms", "hotkeys", "dictionary", ...). Always callable.
        self.on_settings_changed: Callable[[str], None] = _ignore_settings_change
        # (action, sample_text, done): ActionRuntime.test, set by the controller.
        self.on_try_action: Optional[Callable] = None
        # (): cancels Settings' "Try it" runs (ActionRuntime.cancel), set by the controller.
        self.on_cancel_try_runs: Optional[Callable[[], None]] = None
        # RemoteEngineService, set by the application controller.
        self._remote_engine = None
        # The last RemoteLink, for a Settings window built after it arrived.
        self._remote_link = None
        self.on_model_download_requested: Optional[Callable] = None
        self.on_model_delete_requested: Optional[Callable] = None
        self.on_model_batch_download: Optional[Callable] = None
        self.on_model_batch_stop: Optional[Callable] = None
        self.on_dictation_transcribe: Optional[Callable] = None
        self.get_loaded_local_model: Optional[Callable] = None
        # The Remote engine's Model field: what it shows (a RemoteModels) and
        # where a choice goes, as (family, model).
        self.get_remote_models: Optional[Callable] = None
        self.on_remote_model_selected: Optional[Callable[[str, str], None]] = None
        # Host Mode's engine picker: (family, model) -> why not, or None.
        self.on_host_model_selected: Optional[Callable[[str, str], Optional[str]]] = None
        self.on_remote_runtime_selected: Optional[Callable] = None
        # Reconnect to the paired computer now (the link was clicked).
        self.on_remote_retry: Optional[Callable[[], None]] = None
        # (source): WalkthroughRuntime.toggle and .snap, set by the controller.
        self.on_walkthrough_pause: Optional[Callable[[bool], None]] = None
        self.on_walkthrough: Optional[Callable[[str], None]] = None
        self.on_screenshot: Optional[Callable[[str], None]] = None
        self.on_recover_walkthrough = None
        self.prepare_walkthrough_resume = None
        self.on_resume_walkthrough = None
        # Whether a finished walkthrough's AI write-up is running; set by the app.
        self.walkthrough_writing_up = None
        self.acquire_walkthrough_library = None
        self.release_walkthrough_library = None
        self.submit_walkthrough_library = None
        self._walkthrough_library = None
        self._walkthrough_ready = None
        self._walkthrough_paste = None
        # The column that writes a walkthrough as it records; made on first use.
        self._walkthrough_panel = None
        self._walkthrough_drawing = None
        self.get_missing_local_runtime: Optional[Callable[[], Optional[str]]] = None

        self.on_component_install: Optional[Callable] = None
        self.on_component_cancel: Optional[Callable] = None
        self.on_component_remove: Optional[Callable] = None
        self.on_check_for_updates: Optional[Callable] = None
        self.on_update_download: Optional[Callable] = None
        self.on_update_cancel: Optional[Callable] = None
        self.on_update_abandon: Optional[Callable] = None
        self.get_transcribing: Optional[Callable[[], bool]] = None
        self.get_current_backend: Optional[Callable[[], object]] = None
        self.get_component_installing: Optional[Callable[[], bool]] = None
        self._last_update_result: Optional[UpdateCheckResult] = None
        self._update_dialog: Optional[AppUpdateDialog] = None
        self._update_canceled = False
        self._code_change_timer = QTimer(self)
        self._code_change_timer.setInterval(CODE_CHANGE_POLL_MS)
        self._code_change_timer.timeout.connect(self._on_code_change_poll)
        self._code_change_timer.start()

        self.on_meeting_start: Optional[Callable] = None  # (cloud: Optional[bool])
        self.on_meeting_start_demo: Optional[Callable] = None  # (cloud: Optional[bool])
        self.on_meeting_end: Optional[Callable] = None
        self.on_meeting_pause: Optional[Callable] = None
        self.on_meeting_resume: Optional[Callable] = None
        self.on_meeting_open_dashboard: Optional[Callable] = None
        self.on_meeting_open_past: Optional[Callable] = None  # (meeting_id: str)
        self.on_meeting_editor: Optional[Callable] = None
        self.on_meeting_copy_transcript: Optional[Callable] = None  # (id) -> str|None
        self.on_meeting_delete_past: Optional[Callable] = None  # (id, delete_recordings)
        self.on_meeting_clear_past: Optional[Callable] = None  # (delete_recordings: bool)
        self.on_meeting_open_report: Optional[Callable] = None
        self.on_meeting_copy_guest_link: Optional[Callable] = None
        self.on_meeting_toggle_cloud: Optional[Callable] = None  # (enabled: bool)
        self.on_meeting_toggle_own_agent: Optional[Callable] = None  # (own: bool)
        self.on_meeting_toggle_web_ui: Optional[Callable] = None
        self.on_meeting_live_title: Optional[Callable] = None
        self.on_meeting_live_note: Optional[Callable] = None
        self.on_meeting_screenshot_folder: Callable[[str], str] | None = None
        self._meeting_snap = None
        self.on_meeting_copy_live_transcript: Optional[Callable] = None
        self.on_meeting_read_document: Optional[Callable] = None
        self.on_meeting_open_past_web: Optional[Callable] = None
        self._meeting_viewer_dialog: Optional[Any] = None
        self.on_meeting_retry_insights: Optional[Callable] = None
        self.on_meeting_retry_speakers: Optional[Callable] = None
        self.on_meeting_retry_step: Optional[Callable] = None  # (step_id: str)
        self.on_meeting_background: Optional[Callable] = None
        self.on_meeting_skip_finalization: Optional[Callable] = None
        self.on_meeting_defer_insights: Optional[Callable] = None
        self.on_meeting_call_offer_accept: Optional[Callable] = None
        self.on_meeting_call_offer_dismiss: Optional[Callable] = None
        self.on_meeting_call_offer_timeout: Optional[Callable] = None
        self.on_meeting_call_provider_policy: Optional[Callable] = None
        self.on_meeting_call_keep_recording: Optional[Callable] = None
        self.on_meeting_call_stop_now: Optional[Callable] = None
        self._call_detection_card = None
        self._check_in_interval_s = 0
        self._last_check_in_s = 0
        self._stop_check_in_watch: Callable[[], None] | None = None
        self._check_in_setting_changed.connect(self._load_check_in_interval)
        self.get_meeting_active: Optional[Callable] = None  # Provider: meeting running?
        self._meeting_active = False
        self._meeting_cloud_enabled = False
        self._meeting_urls: dict = {}

        self._settings_dialog = None
        # A Settings window under construction ahead of its first opening.
        self._settings_build: Optional[SettingsDialog] = None
        self._settings_build_timer = QTimer(self)
        self._settings_build_timer.setSingleShot(True)
        self._settings_build_timer.timeout.connect(self._settings_build_step)
        self._guided_setup_dialog = None
        self._cleanup_agent_offer = CleanupAgentOffer(self.main_window, self)
        self._cleanup_agent_offer.on_accepted = self._on_cleanup_agent_accepted
        self._guided_setup_offer_timer = QTimer(self)
        self._guided_setup_offer_timer.setSingleShot(True)
        self._guided_setup_offer_timer.timeout.connect(self._offer_guided_setup_now)
        self.backup_coordinator = None
        self._download_progress_dialog = None

        self.cancel_animation_timer = QTimer()
        self.cancel_animation_timer.setSingleShot(True)
        self.cancel_animation_timer.timeout.connect(self._on_cancel_animation_finished)

        self._setup_connections()

    @property
    def remote_engine(self):
        """The controller's ``RemoteEngineService``; it's created after this window."""
        return self._remote_engine

    @remote_engine.setter
    def remote_engine(self, service) -> None:
        self._remote_engine = service
        # A computer on the network asking to pair is answered here, with
        # Settings open or not.
        from ui_qt.dialogs.pair_request_dialog import PairRequestPrompter

        prompter = getattr(self, "_pair_prompter", None)
        if prompter is not None:
            prompter.detach()
        self._pair_prompter = PairRequestPrompter(service, self.main_window) if service is not None else None
        # Host Mode's dashboard and Quick Record's inline discovery read the same service.
        if isinstance(getattr(self.main_window, "_screen_widgets", None), dict):
            self.main_window.bind_host_service(service)
        else:
            self.main_window.host_dashboard.bind(service)
            quick_tab = getattr(self.main_window, "quick_record_tab", None)
            if quick_tab is not None and hasattr(quick_tab, "bind_remote_service"):
                quick_tab.bind_remote_service(service)

    def _setup_connections(self):
        self.main_window.record_toggled.connect(self._on_record_toggled)
        self.main_window.quick_record_tab.profiles_requested.connect(self.open_cleanup_profiles)
        self.main_window.quick_record_tab.profile_edit_requested.connect(self.edit_cleanup_profile)
        self.main_window.quick_record_tab.profile_record_requested.connect(
            lambda profile_id: self.start_recording(profile_id)
        )
        self.main_window.quick_record_tab.microphone_combo.selected.connect(self._on_quick_microphone_changed)
        self.main_window.quick_record_tab.meeting_settings_requested.connect(
            lambda: self.open_settings_destination(MEETING_VOICE)
        )
        self.main_window.record_canceled.connect(self.cancel_recording)
        self.main_window.model_changed.connect(self._on_model_changed)
        self.main_window.whisper_engine_changed.connect(self._on_whisper_engine_changed)
        self.main_window.remote_model_selected.connect(self._on_remote_model_selected)
        self.main_window.host_model_selected.connect(self._on_host_model_selected)
        self.main_window.remote_runtime_selected.connect(self._on_remote_runtime_selected)
        self.main_window.remote_retry_requested.connect(self._on_remote_retry)
        self.main_window.live_preview_changed.connect(self._on_live_preview_changed)
        self.main_window.echo_cancel_changed.connect(self._on_echo_cancel_changed)
        self.main_window.cleanup_toggled.connect(self._cleanup_agent_offer.maybe_offer)
        self.main_window.settings_requested.connect(self.open_settings_dialog)
        self.main_window.guided_setup_requested.connect(self.open_guided_setup)
        self.main_window.engine_help_requested.connect(self.open_engine_help_destination)
        self.main_window.settings_destination_requested.connect(
            self.open_settings_destination
        )
        self.main_window.hotkeys_requested.connect(self.open_hotkey_settings)
        self.main_window.view_logs_requested.connect(self.show_logs_dialog)
        self.main_window.export_logs_requested.connect(self.show_export_logs_dialog)
        self.main_window.open_logs_folder_requested.connect(self.open_logs_folder)
        self.main_window.about_requested.connect(self.show_about_dialog)
        self.main_window.check_for_updates_requested.connect(
            self._on_check_for_updates_requested
        )
        self.main_window.update_notice_requested.connect(self.show_found_update)
        self.main_window.retranscribe_requested.connect(self._on_retranscribe_requested)
        self.main_window.history_sidebar.retry_all_requested.connect(self._on_retry_all)
        self.main_window.history_sidebar.cancel_retries_requested.connect(self._on_cancel_retries)
        self.main_window.upload_file_requested.connect(self._on_upload_file_transcribe)
        self.main_window.upload_files_requested.connect(self._on_upload_files_transcribe)
        self.main_window.upload_cancel_requested.connect(self._on_upload_cancel)
        self.main_window.upload_copy_requested.connect(self._on_upload_copy)
        self.main_window.quick_record_copy_requested.connect(self._on_quick_record_copy)
        self.main_window.meeting_dashboard_requested.connect(
            self._on_meeting_open_dashboard
        )
        self.main_window.past_meeting_requested.connect(
            self._on_past_meeting_requested
        )
        self.main_window.past_meeting_read_requested.connect(
            self.open_meeting_reader
        )
        self.main_window.past_meeting_web_requested.connect(
            self._on_past_meeting_web_requested
        )
        self.main_window.past_meeting_edit_requested.connect(self._on_meeting_edit_requested)
        self.main_window.past_meeting_copy_requested.connect(
            self._on_past_meeting_copy_requested
        )
        self.main_window.past_meeting_delete_requested.connect(
            self._on_past_meeting_delete_requested
        )
        self.main_window.past_meetings_clear_requested.connect(
            self._on_past_meetings_clear_requested
        )
        self.main_window.scratchpad_requested.connect(self.toggle_scratchpad)
        self.main_window.stats_requested.connect(self.show_stats)
        self.main_window.host_stats_requested.connect(lambda: self.show_stats(scope="host"))
        self.main_window.host_mode_changed.connect(self._on_host_mode_changed)

        self.main_window.screen_created.connect(self._on_screen_created)
        meeting_tab = self.main_window._screen_widgets.get("meeting")
        if meeting_tab is not None:
            self._connect_meeting_tab(meeting_tab)
        walkthrough_tab = self.main_window._screen_widgets.get("walkthrough")
        if walkthrough_tab is not None:
            self._connect_walkthrough_tab(walkthrough_tab)

        self.main_window.on_show_copied_animation = self.show_copied_animation
        self.main_window.confirm_quit = self._confirm_quit_while_busy

        self.tray_manager.exit_requested.connect(self._on_tray_exit)
        self.tray_manager.toggle_recording.connect(self._on_tray_toggle_recording)
        self.tray_manager.meeting_toggle_requested.connect(
            self._on_tray_meeting_toggle
        )
        self.tray_manager.meeting_pause_requested.connect(
            lambda: self.on_meeting_pause and self.on_meeting_pause()
        )
        self.tray_manager.meeting_resume_requested.connect(
            lambda: self.on_meeting_resume and self.on_meeting_resume()
        )
        self.tray_manager.meeting_dashboard_requested.connect(
            self._on_meeting_open_dashboard
        )
        self.tray_manager.copy_last_original_requested.connect(self.copy_last_original)
        self.tray_manager.walkthrough_requested.connect(self._on_tray_walkthrough)
        self.tray_manager.screenshot_requested.connect(self._on_tray_screenshot)
        self.tray_manager.scratchpad_requested.connect(self.toggle_scratchpad)
        self.tray_manager.host_mode_toggled.connect(self.set_host_mode)
        self.tray_manager.stats_requested.connect(self.show_stats)
        self.tray_manager.set_host_mode(self.main_window.host_mode)
        self.tray_manager.update_requested.connect(self._on_tray_update)
        self.tray_manager.language_menu_requested.connect(self.populate_language_menu)
        # Filled once now as well: some platforms won't open an empty submenu.
        self.populate_language_menu(self.tray_manager.language_menu)

        self.overlay.language_cycle_requested.connect(self.cycle_dictation_language)
        self.overlay.walkthrough_snap_requested.connect(self._on_overlay_snap)
        self.overlay.walkthrough_finish_requested.connect(self._on_overlay_finish)
        self.overlay.walkthrough_pause_requested.connect(self._on_overlay_pause)
        self.overlay.stop_requested.connect(self.stop_recording)
        self.overlay.copy_requested.connect(self._on_overlay_copy)
        self.overlay.cancel_requested.connect(self._on_overlay_cancel)
        self.main_window.walkthrough_requested.connect(self._on_window_walkthrough)
        self.main_window.walkthrough_library_requested.connect(self.show_walkthrough_library)
        self.main_window.walkthroughs_changed.connect(self._refresh_walkthrough_library)

        self.record_started.connect(self._show_recording_overlay)
        self.record_stopped.connect(self._show_processing_overlay)
        self.transcription_received.connect(self._display_transcript)
        self.transcription_error_received.connect(self._display_transcription_error)
        self.status_changed.connect(self._apply_status_to_main_window)
        self._last_recording_cleared.connect(self._clear_last_recording)
        self._retry_progress_changed.connect(self._show_retry_progress)
        self.audio_levels_updated.connect(self._apply_audio_levels_to_overlay)
        self.agent_data_changed.connect(self._apply_agent_changes)

    def _on_screen_created(self, key, widget):
        if key == "meeting":
            self._connect_meeting_tab(widget)
        elif key == "walkthrough":
            self._connect_walkthrough_tab(widget)

    def _connect_walkthrough_tab(self, walkthrough_tab) -> None:
        # Read at each use: the application controller sets these after the window exists.
        walkthrough_tab.review.bind(
            copy_files=self.copy_files_to_clipboard,
            recover=lambda folder: self.on_recover_walkthrough and self.on_recover_walkthrough(folder),
            prepare_resume=lambda folder, cancel: self.prepare_walkthrough_resume(folder, cancel),
            resume=lambda prepared: self.on_resume_walkthrough(prepared),
            acquire=lambda: self.acquire_walkthrough_library and self.acquire_walkthrough_library(),
            release=lambda: self.release_walkthrough_library and self.release_walkthrough_library(),
            submit=self._submit_walkthrough_work)

    def _submit_walkthrough_work(self, work) -> None:
        submit = self.submit_walkthrough_library
        if submit is not None:
            submit(work)
        else:
            threading.Thread(target=work, name="walkthrough-review", daemon=True).start()

    def _connect_meeting_tab(self, meeting_tab):
        meeting_tab.start_requested.connect(self._on_meeting_start_requested)
        meeting_tab.setup_requested.connect(self._open_meeting_setup)
        meeting_tab.demo_requested.connect(self._on_meeting_demo_requested)
        meeting_tab.pause_requested.connect(
            lambda: self.on_meeting_pause and self.on_meeting_pause()
        )
        meeting_tab.resume_requested.connect(
            lambda: self.on_meeting_resume and self.on_meeting_resume()
        )
        meeting_tab.end_requested.connect(self._on_meeting_end_requested)
        meeting_tab.recording_elapsed.connect(self._on_meeting_elapsed)
        meeting_tab.open_dashboard_requested.connect(self._on_meeting_open_dashboard)
        meeting_tab.open_report_requested.connect(self._on_meeting_open_report)
        meeting_tab.edit_meeting_requested.connect(self._on_meeting_edit_requested)
        meeting_tab.copy_transcript_requested.connect(self._on_finalization_copy_requested)
        meeting_tab.copy_guest_link_requested.connect(
            lambda: self.on_meeting_copy_guest_link and self.on_meeting_copy_guest_link()
        )
        meeting_tab.own_agent_toggled.connect(self._on_meeting_own_agent_toggled)
        meeting_tab.cloud_toggled.connect(self._on_meeting_cloud_toggled)
        meeting_tab.ai_settings_requested.connect(
            lambda: self.open_settings_destination(MEETING_INTELLIGENCE)
        )
        meeting_tab.fast_judgments_requested.connect(
            lambda: self.open_settings_destination(MEETING_FAST)
        )
        meeting_tab.retry_insights_requested.connect(
            self._on_meeting_retry_insights
        )
        meeting_tab.retry_speakers_requested.connect(
            self._on_meeting_retry_speakers
        )
        meeting_tab.retry_step_requested.connect(self._on_meeting_retry_step)
        meeting_tab.background_requested.connect(
            lambda: self.on_meeting_background and self.on_meeting_background()
        )
        meeting_tab.skip_finalization_requested.connect(
            lambda: self.on_meeting_skip_finalization and self.on_meeting_skip_finalization()
        )
        meeting_tab.defer_insights_requested.connect(
            self._on_meeting_defer_insights
        )
        if hasattr(meeting_tab, "web_ui_toggled"):
            meeting_tab.web_ui_toggled.connect(self._on_meeting_web_ui_toggled)
        if hasattr(meeting_tab, "live_title_changed"):
            meeting_tab.live_title_changed.connect(self._on_meeting_live_title_changed)
        if hasattr(meeting_tab, "live_note_submitted"):
            meeting_tab.live_note_submitted.connect(self._on_meeting_live_note_submitted)
        if hasattr(meeting_tab, "live_snap_requested"):
            meeting_tab.live_snap_requested.connect(self._on_meeting_snap)
        if hasattr(meeting_tab, "copy_live_transcript_requested"):
            meeting_tab.copy_live_transcript_requested.connect(
                self._on_meeting_copy_live_transcript
            )
        if hasattr(meeting_tab, "read_meeting_requested"):
            meeting_tab.read_meeting_requested.connect(self.open_meeting_reader)

    def _update_screen(self, key, method, *args, **kwargs):
        if isinstance(getattr(self.main_window, "_screen_widgets", None), dict):
            self.main_window.update_screen(key, method, *args, **kwargs)
        else:
            name = {"upload": "upload_file_tab", "meeting": "meeting_mode_tab", "host": "host_dashboard"}[key]
            getattr(getattr(self.main_window, name), method)(*args, **kwargs)

    def _apply_agent_changes(self, kind: str, changes: dict) -> None:
        """Apply MCP notifications on the GUI thread through the usual UI hooks."""
        if kind == "annotation":
            self.main_window.refresh_history()
            return
        if kind != "settings":
            self.main_window.refresh_history()
            from services.remote_records.sync import record_sync

            record_kind = "dictation" if kind == "transcription" else "meeting"
            record_sync.record_saved(record_kind, changes["id"])
            # A copy the host keeps follows the edit even while new records stay here.
            record_sync.record_edited(record_kind, changes["id"])
            return
        # A user may have changed a preference while this signal was queued.
        # Refresh from the latest values instead of replaying a stale write.
        saved = settings_manager.load_all_settings()
        changes = {key: saved.get(key, value) for key, value in changes.items()}
        if SettingsKey.UI_THEME in changes:
            self._apply_ui_theme(resolve_ui_theme(saved))
        if SettingsKey.UI_FONT_SCALE in changes:
            self._apply_ui_font_scale(changes[SettingsKey.UI_FONT_SCALE])
        if SettingsKey.STREAMING_ENABLED in changes:
            self._on_settings_streaming_changed()
        if SettingsKey.MEETING_QUICK_RECORD in changes:
            self.main_window.quick_record_tab.refresh_meeting_hint()
        if SettingsKey.AUDIO_ECHO_CANCELLATION in changes:
            self.refresh_echo_cancel_controls()
        if SettingsKey.STREAMING_OVERLAY_FONT_SIZE in changes:
            self.overlay.refresh_streaming_font_size()
        if SettingsKey.STREAMING_OVERLAY_LAYOUT in changes:
            self.overlay.refresh_streaming_layout()
        if changes.keys() & {
            SettingsKey.RECORDING_OVERLAY_LOOK,
            SettingsKey.RECORDING_OVERLAY_DOT,
            SettingsKey.RECORDING_OVERLAY_TEXT,
            SettingsKey.RECORDING_OVERLAY_CLOCK,
        }:
            self.overlay.refresh_recording_look()
        if (
            SettingsKey.TRANSCRIPT_CLEANUP_ENABLED in changes
            or SettingsKey.TRANSCRIPT_CLEANUP_LEVEL in changes
        ):
            self.refresh_cleanup_controls()
        if SettingsKey.RECORDING_TRIGGER_MODE in changes:
            self._on_settings_recording_trigger_mode_changed(changes[SettingsKey.RECORDING_TRIGGER_MODE])
        if SettingsKey.COMPACT_MODE in changes:
            setter = getattr(self.main_window, "set_compact_mode", None)
            if callable(setter):
                setter(bool(changes[SettingsKey.COMPACT_MODE]))
        if self._settings_dialog is not None:
            self._settings_dialog.refresh()

    def _on_record_toggled(self, is_recording: bool):
        if is_recording:
            self.start_recording(self.main_window.quick_record_tab.selected_cleanup_profile_id())
        else:
            self.stop_recording()

    def _on_model_changed(self, model_name: str):
        logger.info(f"Model changed to: {model_name}")
        if self.on_model_changed:
            self.on_model_changed(model_name)

    def _on_whisper_engine_changed(self):
        """Handle a local-engine (model/device/quant) change from the main GUI.

        Reuses the same reload hook the Settings dialog fires; the controller's
        handler runs the reload on a background thread.
        """
        logger.info("Local engine settings changed via main GUI")
        if self.on_whisper_settings_changed:
            self.on_whisper_settings_changed()

    def _on_quick_microphone_changed(self, priority):
        if self.on_audio_device_changed:
            self.on_audio_device_changed(priority)
        if self._settings_dialog is not None and self._settings_dialog.isVisible():
            self._settings_dialog.refresh()

    def _on_live_preview_changed(self):
        """A tab footer toggled Live preview; reuse the Settings dialog hook."""
        logger.info("Live preview toggled via main GUI")
        if self.on_streaming_settings_changed:
            self.on_streaming_settings_changed()

    def _on_settings_streaming_changed(self):
        """Settings dialog toggled Live preview: mirror it in the tabs first."""
        self.refresh_live_preview_controls()
        if self.on_streaming_settings_changed:
            self.on_streaming_settings_changed()

    def _on_echo_cancel_changed(self):
        """A tab footer toggled Echo cancel; sync an open Settings window."""
        logger.info("Echo cancel toggled via main GUI")
        if self._settings_dialog is not None:
            self._settings_dialog.refresh()

    def _on_settings_echo_cancel_changed(self):
        """Settings dialog toggled Cancel system audio: mirror it in the tabs."""
        self.refresh_echo_cancel_controls()

    def _on_tray_update(self):
        self.main_window.restore_from_tray()
        self.show_found_update()

    def _on_tray_exit(self):
        logger.info("Exit requested from tray")
        # Must go through the window: a bare QApplication.quit() is vetoed by
        # the minimize-to-tray closeEvent, which only hid the window again.
        self.main_window.request_quit()

    def _on_tray_toggle_recording(self, source: str = "ui"):
        """The tray's record item; its recording's events say ``source``."""
        if self.is_recording:
            self.stop_recording()
        else:
            self.start_recording(source=source)

    def _on_shell_toggle_recording(self):
        """The desktop shell's record button (Omarchy, over D-Bus)."""
        self._on_tray_toggle_recording(source="dbus")

    def _show_recording_overlay(self):
        self.tray_manager.set_recording(True)
        if not self.overlay.isVisible():
            self.overlay.show_at_cursor(self.overlay.STATE_RECORDING)
        else:
            self.overlay.set_state(self.overlay.STATE_RECORDING)

    def _show_processing_overlay(self):
        self.tray_manager.set_recording(False)
        if not self.overlay.isVisible():
            self.overlay.show_at_cursor(self.overlay.STATE_PROCESSING)
        else:
            self.overlay.set_state(self.overlay.STATE_PROCESSING)

    def _display_transcript(self, text: str, raw=None):
        tab = self.main_window.quick_record_tab
        if self._transcription_source_tab == "upload":
            tab.set_upload_transcript(text, raw=raw)
        else:
            self.main_window.set_transcript(text, raw=raw)
        self.hide_overlay()

    def _display_transcription_error(self, message: str) -> None:
        # The status line says why. The transcript box stays empty, because
        # Copy would copy an error there as if it were a transcript.
        if self._transcription_source_tab == "upload":
            self.main_window.quick_record_tab.show_job_error(message)
        else:
            self.main_window.clear_transcription()
            self.main_window.quick_record_tab.show_recording_error(message)
        self.hide_overlay()
        self._dismiss_walkthrough_panel_for_job()

    def _apply_status_to_main_window(self, status: str):
        if self.main_window.quick_record_tab.engine_loading:
            self.main_window.set_status(status)
        elif self._transcription_source_tab == "upload":
            self.main_window.quick_record_tab.set_status(status)
        else:
            self.main_window.set_status(status)

    def _apply_audio_levels_to_overlay(self, levels: List[float]):
        self.overlay.update_audio_levels(levels)
        self.main_window.quick_record_tab.hear(max(levels, default=0.0))
        if self._walkthrough_panel is not None and levels:
            self._walkthrough_panel.hear(max(levels))

    def start_recording(self, profile_id: str = "", *, source: str = "ui"):
        """Request a recording start; UI flips only after the stream opens.

        ``source`` is who asked, for the recording's events: the window and
        tray ("ui") or the desktop shell ("dbus").
        """
        self._transcription_source_tab = TabbedContentWidget.TAB_QUICK_RECORD
        if profile_id and self.on_profile_record_start:
            if self.on_profile_record_start(profile_id, source=source) is False:
                self._revert_refused_record_start()
                return False
        elif self.on_record_start:
            if self.on_record_start(source=source) is False:
                self._revert_refused_record_start()
                return False
        else:
            self.record_started.emit()
        return True

    def _revert_refused_record_start(self):
        """Undo optimistic Recording chrome after a refused start."""
        logger.info("Recording start refused; reverting recording state")
        self.is_recording = False
        self.main_window.is_recording = False
        self.main_window._update_recording_state()

    def on_dictation_started(self, profile) -> None:
        self._transcription_source_tab = TabbedContentWidget.TAB_QUICK_RECORD
        self.main_window.quick_record_tab.set_recording_profile(profile)

    def stop_recording(self):
        """Request a recording stop; UI flips via recording_state_changed."""
        if self.on_record_stop:
            self.on_record_stop()
        else:
            self.record_stopped.emit()

    def cancel_recording(self):
        self.is_recording = False
        logger.info("Recording canceled")

        if self.main_window.is_recording:
            self.main_window.is_recording = False
            self.main_window._update_recording_state()
            logger.info("Main window recording state updated")

        if self.on_record_cancel:
            self.on_record_cancel()
            logger.info("Record cancel callback called")

        self.main_window.clear_transcription()

    def set_transcript(self, text: str, raw=None):
        self.transcription_received.emit(text, raw)

    def show_transcription_error(self, message: str) -> None:
        """End a failed or canceled job without a transcript. Any thread."""
        self.transcription_error_received.emit(message)

    def choose_retry_destination(self) -> Optional[str]:
        """Return a new export path, an empty string for Discard, or None for recovery."""
        from PyQt6.QtWidgets import QFileDialog

        button = QMessageBox.warning(
            self.main_window,
            "No room for another failed recording",
            "This recording won't fit within your recording limits. Save it "
            "outside the Recordings folder, or discard this recording permanently.\n\n"
            "Cancel keeps a recovery copy. After restarting OpenWhisper, move it out "
            "of Recordings before recording again.",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if button == QMessageBox.StandardButton.Discard:
            return ""
        if button == QMessageBox.StandardButton.Save:
            filename, _ = QFileDialog.getSaveFileName(
                self.main_window, "Save to a new file outside Recordings", "dictation.wav",
                "WAV recording (*.wav)",
            )
            return filename or None
        return None

    def set_device_info(self, device_info: str, ready: Optional[bool] = None):
        self.main_window.set_device_info(device_info, ready)
        # Every engine switch and reload reports here, so the Remote backend's
        # Model field follows what the host said it runs when it connected.
        self.refresh_remote_models()

    def refresh_remote_models(self) -> None:
        """Show the paired computer's models, and which one it runs now."""
        if self.get_remote_models is not None:
            models = self.get_remote_models()
            from services.speech import dictation_language

            # Dictation language choices follow what the host's engine takes.
            dictation_language.note_remote_runtime(
                getattr(models, "runtime", None), getattr(models, "engine", None)
            )
            self.main_window.set_remote_models(models)

    def _on_remote_model_selected(self, family: str, model: str) -> None:
        logger.info("Remote model chosen: %s/%s", family, model)
        if self.on_remote_model_selected:
            self.on_remote_model_selected(family, model)

    def _on_host_model_selected(self, family: str, model: str) -> None:
        logger.info("Host model chosen: %s/%s", family, model)
        if self.on_host_model_selected is None:
            error = "Switching models isn't available in this window."
        else:
            error = self.on_host_model_selected(family, model)
        if error:
            self.main_window.host_dashboard.show_engine_error(error)

    def _on_remote_runtime_selected(self, family: str, model: str, changes: dict) -> None:
        if self.on_remote_runtime_selected:
            self.on_remote_runtime_selected(family, model, changes)

    def set_remote_link(self, link) -> None:
        """The Remote engine's connection (a RemoteLink), for the engine card."""
        self.main_window.set_remote_link(link)
        self._remote_link = link
        if self._settings_dialog is not None:
            self._settings_dialog.remote_section.set_link(link)

    def set_remote_clients(self, clients) -> None:
        """Host: the paired computers connected to this one's engine now."""
        self.main_window.set_remote_clients(clients)

    def _on_remote_retry(self) -> None:
        if self.on_remote_retry:
            self.on_remote_retry()

    def set_engine_busy(self, busy: bool):
        """Disable/enable the inline local-engine combos during a reload.

        When the engine becomes idle again, refresh the model pages so the
        Downloads Delete lock tracks the newly loaded model — not the previous
        one left from the pre-reload refresh after Set Active.

        Args:
            busy: True to disable combos while the engine reloads, else False.
        """
        self.main_window.quick_record_tab.set_engine_busy(busy)
        self._update_screen("host", "set_engine_busy", busy)
        if not busy:
            self.refresh_model_views()

    def set_transcription_stats(
        self,
        transcription_time: float,
        audio_duration: float,
        file_size: int,
        cleanup_time: Optional[float] = None,
        remote=None,
    ):
        """``remote`` is where a remote engine spent the time (a RemoteTiming)."""
        if self._transcription_source_tab == "upload":
            self.main_window.quick_record_tab.set_upload_transcription_stats(
                transcription_time, audio_duration, file_size, cleanup_time, remote=remote
            )
        else:
            self.main_window.set_transcription_stats(
                transcription_time, audio_duration, file_size, cleanup_time, remote=remote
            )

    def clear_transcription_stats(self):
        """Drop the last recording's stats and live words. Any thread."""
        self._last_recording_cleared.emit()

    def _clear_last_recording(self) -> None:
        self.main_window.clear_transcription_stats()
        self.main_window.clear_partial_transcription()
        self.main_window.quick_record_tab.file_info_card.clear_result()

    def set_status(self, status: str):
        self.status_changed.emit(status)

    def set_ambient_status(self, status: str) -> None:
        """Show background news (a failed update check) unless a message is up."""
        self.main_window.quick_record_tab.set_ambient_message(status)

    def set_overlay_state(self, state: OverlayState) -> None:
        """Route an explicit overlay-state change to the correct overlay component.

        Centralizes all "show waveform vs streaming overlay vs hide everything"
        logic in one place. A job the user started from the Upload File tab
        reports inside that tab instead: the overlay is feedback for a hotkey
        pressed while another application is in front.
        """
        if state is OverlayState.WALKTHROUGH_RECORDING:
            self.tray_manager.set_recording(True)
            return

        if state is OverlayState.WALKTHROUGH_CANCELED:
            self._dismiss_walkthrough_panel_for_job()
            state = OverlayState.NONE

        if self._upload_job_active() and self._route_upload_progress(state):
            return

        self.main_window.quick_record_tab.set_activity_state(state)

        if state is OverlayState.CANCELING:
            self.tray_manager.set_recording(False)
            self._dismiss_walkthrough_panel_for_job()
            self._start_cancel_animation()
            return

        if state is OverlayState.NONE:
            self.tray_manager.set_recording(False)
            self.hide_overlay()
            self.hide_streaming_overlay()
            self.streaming_flow_active = False
            return

        # Listening for a Command Mode instruction is a recording to the tray,
        # and a rewrite is a cleanup pass; the overlay draws each its own way
        # and shows the instruction's live preview itself.
        if state in (OverlayState.RECORDING, OverlayState.COMMAND_LISTENING):
            self.tray_manager.set_recording(True)
            self._show_listening_overlay(state)
        elif state in _OVERLAY_WORK_STATES:
            self.tray_manager.set_recording(False)
            waveform_state = getattr(self.overlay, _OVERLAY_WORK_STATES[state])
            if state is OverlayState.PROCESSING:
                self.overlay.set_processing_label("")
            self._dismiss_streaming_preview_for_waveform(waveform_state)
        elif state in _OVERLAY_MOMENT_STATES:
            self._show_or_set_overlay(getattr(self.overlay, _OVERLAY_MOMENT_STATES[state]))

    def set_transcription_position(self, fraction: float) -> None:
        """Move the progress bar of whichever surface shows this job.

        With the display turned off in Settings, both keep the untimed
        animation, as for an engine that reports nothing.
        """
        if not SettingsKey.SHOW_TRANSCRIPTION_PROGRESS.read(
            settings_manager.load_settings((SettingsKey.SHOW_TRANSCRIPTION_PROGRESS,))
        ):
            return
        if self._upload_job_active():
            self.main_window.quick_record_tab.set_transcription_position(fraction)
            return
        self.overlay.set_transcription_position(fraction)

    def show_transcription_retry(self, label: str) -> None:
        self._dismiss_streaming_preview_for_waveform(self.overlay.STATE_PROCESSING)
        self.overlay.set_processing_label(label)

    def show_transcription_retry_failure(self, label: str) -> None:
        self.overlay.show_notice(label)

    def _show_listening_overlay(self, state: OverlayState) -> None:
        if state is OverlayState.COMMAND_LISTENING:
            self._show_or_set_overlay(self.overlay.STATE_COMMAND_LISTENING)
        elif self.streaming_flow_active:
            if not self.overlay.isVisible():
                self.overlay.show_at_cursor(self.overlay.STATE_STREAMING)
            elif self.overlay.current_state != self.overlay.STATE_STREAMING:
                self.overlay.set_state(self.overlay.STATE_STREAMING)
        else:
            self._show_or_set_overlay(self.overlay.STATE_RECORDING)

    def _upload_job_active(self) -> bool:
        return (
            self._transcription_source_tab == "upload"
            and self.main_window.quick_record_tab.is_transcribing
        )

    def _route_upload_progress(self, state: OverlayState) -> bool:
        """Send an upload job's stage to the Quick Record file card.

        Returns:
            True when the state was handled inline and the overlay must stay
            out of it. ``NONE`` is passed to the card as well but returns
            False so the shared teardown still runs.
        """
        tab = self.main_window.quick_record_tab
        if state is OverlayState.NONE:
            tab.set_progress_state(state)
            return False
        if stage_for_overlay_state(state) is None:
            return False
        self.tray_manager.set_recording(False)
        self.hide_overlay()
        tab.set_progress_state(state)
        return True

    def show_large_file_state(self, file_size_mb: float) -> None:
        """Announce a file being split: inline for an upload job, on the overlay otherwise.

        ``large_file_detected`` only fires for files the backend splits.
        """
        if self._upload_job_active():
            self.main_window.quick_record_tab.set_large_file_stage(file_size_mb)
            return
        self.overlay.set_large_file_info(file_size_mb)
        self.overlay.show_at_cursor(self.overlay.STATE_LARGE_FILE_SPLITTING)

    def _dismiss_streaming_preview_for_waveform(self, waveform_state: str) -> None:
        self.streaming_flow_active = False
        self.overlay.clear_streaming_text()
        self._show_or_set_overlay(waveform_state)

    def _show_or_set_overlay(self, overlay_state: str) -> None:
        if not self.overlay.isVisible():
            self.overlay.show_at_cursor(overlay_state)
        else:
            self.overlay.set_state(overlay_state)

    def update_audio_levels(self, levels: List[float]):
        self.audio_levels_updated.emit(levels)

    def hide_overlay(self):
        self.overlay.hide()

    def show_dictation_result(self, text: str) -> None:
        self.overlay.show_result(text)

    def _on_overlay_copy(self, text: str) -> None:
        # Keep the listening overlay and recording alive while confirming the copy.
        copied = self.copy_to_clipboard(text)
        self.overlay.show_copy_feedback(copied)
        if not copied:
            self.set_status("Could not copy the transcript")

    def show_copied_animation(self):
        self.overlay.show_at_cursor(self.overlay.STATE_COPIED)

    def show_notice(self, text: str, *, done: bool = False) -> None:
        """Show a shortcut or tray action's outcome near the pointer.

        Skipped while the main window is in front, where the status line
        already says it.
        """
        if not self.main_window.isActiveWindow():
            self.overlay.show_notice(text, done=done)

    def copy_to_clipboard(self, text: str, html: str = "") -> bool:
        """Copy text, and rich text when given, to the Qt clipboard.

        Returns True if the write succeeded.
        """
        return self._temporary_clipboard.write_text(text, html=html)

    def snippet_clipboard_text(self) -> str:
        return self._temporary_clipboard.snippet_text()

    def prefetch_clipboard_snapshot(self) -> None:
        """Snapshot the user's clipboard now, off the paste path. Any thread."""
        self._temporary_clipboard.request_prefetch()

    def discard_clipboard_prefetch(self) -> None:
        """Drop the snapshot a recording prefetched without pasting. Any thread."""
        self._temporary_clipboard.discard_prefetch()

    def stage_transcript_for_paste(
        self, text: str, html: Optional[str] = None, *, restore: bool = True,
        require_snapshot: bool = False,
    ) -> ClipboardStageResult:
        """Put ``text`` on the clipboard for a paste; ``restore`` keeps the
        user's clipboard to put back afterward."""
        options = {}
        if html:
            options["html"] = html
        if not restore:
            options["restore"] = False
        if require_snapshot:
            options["require_snapshot"] = True
        return self._temporary_clipboard.stage_text(text, **options)

    def transcript_still_staged(self, stage: ClipboardStageResult) -> bool:
        return stage.lease is not None and self._temporary_clipboard.still_staged(stage.lease)

    def keep_staged_transcript(self, stage: ClipboardStageResult) -> None:
        if stage.lease is not None:
            self._temporary_clipboard.keep_staged(stage.lease)

    def cancel_transcript_clipboard(self, stage: ClipboardStageResult) -> None:
        """Undo staging immediately if the clipboard still holds our text."""
        if stage.lease is not None:
            self._temporary_clipboard.restore_now(stage.lease)

    def capture_selection(
        self, callback: Callable[[Optional[str]], None], *, timeout_ms: Optional[int] = None
    ) -> None:
        """Read the selected text through a copy that leaves the clipboard as it was.

        ``callback`` receives the text, "" when nothing was selected, or None
        when this desktop hides other apps' copies from OpenWhisper and
        nothing was copied.
        """
        from services.input import synthetic_keys

        self._temporary_clipboard.capture_selection(
            send_copy=synthetic_keys.send_copy,
            callback=callback,
            timeout_ms=timeout_ms or config.COMMAND_SELECTION_TIMEOUT_MS,
        )

    def schedule_clipboard_restore(self, stage: ClipboardStageResult) -> bool:
        if stage.lease is None:
            return False
        return self._temporary_clipboard.schedule_restore(
            stage.lease, config.AUTO_PASTE_CLIPBOARD_RESTORE_DELAY_MS
        )

    def commit_transcript_clipboard(
        self, stage: ClipboardStageResult, text: str
    ) -> bool:
        if stage.lease is None:
            return stage.written
        return self._temporary_clipboard.commit_text(stage.lease, text)

    def _on_clipboard_restore_failed(self, _message: str) -> None:
        self.set_status("Ready (Pasted; clipboard restore failed)")

    def copy_files_to_clipboard(self, paths, text: str = "", *, image=None) -> bool:
        """Put files on the clipboard, with ``text`` (and ``image``) for apps
        that take no files; True if the write succeeded."""
        return self._temporary_clipboard.write_files(paths, text, image=image)

    # ---- walkthroughs and screenshots (services/runtime/walkthrough.py) ----

    def _on_tray_walkthrough(self) -> None:
        if self.on_walkthrough is not None:
            self.on_walkthrough("tray")

    def _on_tray_screenshot(self) -> None:
        if self.on_screenshot is not None:
            self.on_screenshot("tray")

    def snap_support(self) -> tuple[bool, str]:
        """``(supported, why not)`` for screenshots on this desktop."""
        from ui_qt.snap import snap_support

        return snap_support()

    def request_snap_access(self) -> None:
        """Ask for what snap_support found missing (macOS: Screen Recording)."""
        from ui_qt.snap.support import request_access

        request_access()

    def start_walkthrough_drawing(
        self,
        *,
        mark_shortcuts: dict[str, str],
        auto_mode: bool = True,
        snap_shortcut: str = "",
    ):
        from ui_qt.snap.live import LiveAnnotations
        from ui_qt.utils.desktop import compositor_managed

        if compositor_managed():
            return None
        self._walkthrough_drawing = LiveAnnotations(
            self,
            self._walkthrough_panel,
            mark_shortcuts=mark_shortcuts,
            auto_mode=auto_mode,
            snap_shortcut=snap_shortcut,
        )
        return self._walkthrough_drawing

    def stop_walkthrough_drawing(self) -> None:
        drawing, self._walkthrough_drawing = self._walkthrough_drawing, None
        if drawing is not None:
            drawing.close()

    def start_snap(self, *, hint: str = "", take: str = "region", front: bool = False,
                   hide_main: bool = False,
                   click_at: tuple[int, int] | None = None, screen=None):
        """Freeze the screen under the pointer for a screenshot; a SnapSession.

        The recording overlay never appears in it, yet stays in sight in a
        corner above the snap while it is drawn. On Wayland the overlay is
        a part of the main window, which must not be hidden for it.
        See ``ui_qt.snap.start_snap`` for capture options.
        """
        from ui_qt.snap import start_snap

        floating = (self.overlay,) if self.overlay.isWindow() else ()
        keep_out = floating
        if hide_main:
            keep_out += (self.main_window,)
        if self._walkthrough_panel is not None and self._walkthrough_panel.isVisible():
            self._walkthrough_panel.end_capture_animation()
            keep_out += (self._walkthrough_panel,)
        if self._walkthrough_drawing is not None:
            keep_out += self._walkthrough_drawing.windows()
        return start_snap(keep_out=keep_out, hint=hint, float_above=floating, parent=self,
                          take=take, front=front, click_at=click_at, screen=screen)

    def render_walkthrough_snap(self, image, *, crop=None, marks=()):
        """Render optional crop and live marks onto a captured walkthrough image."""
        from ui_qt.snap import export

        selection = crop if crop is not None else export.logical_rect(image)
        return export.render(image, selection, marks)

    def show_accessibility_setup(self, *, lost: bool = False) -> None:
        """Show the macOS Accessibility setup dialog attached to the main window."""
        from ui_qt.dialogs.accessibility_dialog import show_accessibility_setup

        show_accessibility_setup(self.main_window, lost=lost)

    def keep_overlay_out_of_screenshots(self, enabled: bool) -> bool:
        """Leave the recording overlay out of every screen capture, or stop.

        Only while a walkthrough records: otherwise people's own screen
        recordings and shares would lose it too. True where the desktop
        supports it; elsewhere a screenshot hides the overlay for a moment.
        """
        from ui_qt.snap import keep_out_of_screenshots

        return keep_out_of_screenshots(self.overlay, enabled)

    def set_walkthrough_active(self, active: bool) -> None:
        """Whether a walkthrough records: the window's button and the tray then
        finish it, and the recording overlay offers Snap and Done."""
        self.tray_manager.set_walkthrough_active(active)
        self.main_window.set_walkthrough_active(active)
        self.overlay.set_walkthrough_controls(active)
        self._show_walkthrough_panel(active)

    def _show_walkthrough_panel(self, recording: bool) -> None:
        """Open the column that writes the walkthrough, or let it finish writing."""
        from ui_qt.snap import keep_out_of_screenshots
        from ui_qt.widgets.walkthrough_panel import make_panel

        panel = self._walkthrough_panel
        if not recording:
            if panel is not None:
                panel.finish()
            return
        if panel is None:
            panel = self._walkthrough_panel = make_panel()
            if panel is None:
                self._show_or_set_overlay(self.overlay.STATE_RECORDING)
                return
        panel.begin()
        # After show(): the exclusion is set on the native window. Where it
        # can't be, a screenshot hides the column for a moment (start_snap).
        keep_out_of_screenshots(panel, True)
        # The column shows the recording, so the recording overlay steps aside.
        self.overlay.set_stand_in(self._walkthrough_panel_stands_in)

    def _writing_walkthrough_up(self) -> bool:
        writing = self.walkthrough_writing_up
        return writing is not None and writing() is True

    def _walkthrough_panel_stands_in(self) -> bool:
        """Whether the column shows what the overlay would: the walkthrough's own job.

        During the AI write-up that job is over, so a recording or
        transcription then is a dictation, which the overlay shows.
        """
        panel = self._walkthrough_panel
        return (panel is not None and panel.shows_recording()
                and not self._writing_walkthrough_up())

    def _dismiss_walkthrough_panel_for_job(self) -> None:
        """A job was cancelled or failed: close the column, unless it belongs to a write-up.

        A dictation made during the write-up is not the walkthrough's; the
        column stays, with its Cancel, until the write-up ends.
        """
        if self._walkthrough_panel is not None and not self._writing_walkthrough_up():
            self._walkthrough_panel.dismiss()

    @property
    def walkthrough_panel(self):
        """The column that writes the walkthrough, once made; None on Wayland."""
        return self._walkthrough_panel

    def _on_window_walkthrough(self) -> None:
        if self.on_walkthrough is not None:
            self.on_walkthrough("ui")

    def _on_overlay_snap(self) -> None:
        # "ui" is the window and tray's source (catalog.SOURCES); the overlay
        # is the same user at the same desk.
        if self.on_screenshot is not None:
            self.on_screenshot("ui")

    def _on_overlay_pause(self, paused: bool) -> None:
        if self.on_walkthrough_pause is not None:
            self.on_walkthrough_pause(paused)

    def set_walkthrough_paused(self, paused: bool) -> None:
        self.overlay.set_walkthrough_paused(paused)

    def _on_overlay_finish(self) -> None:
        if self.on_walkthrough is not None:
            self.on_walkthrough("ui")

    def _on_overlay_cancel(self) -> None:
        # What the Cancel shortcut does, not cancel_recording: that is the
        # window's button, which also clears the transcript shown there.
        if self.on_record_cancel is not None:
            self.on_record_cancel()

    def show_overlay_caption(self, text: str) -> None:
        self.overlay.show_caption(text)

    def dismiss_walkthrough_panel(self) -> None:
        """Close the walkthrough's column: nothing more is coming to it."""
        if self._walkthrough_panel is not None:
            self._walkthrough_panel.dismiss()

    def show_walkthrough_ready(self, result, *, copied: bool) -> None:
        """Say a walkthrough is ready, with ways to open, find or drag it."""
        from ui_qt.widgets.walkthrough_ready import show_ready

        previous = self._walkthrough_ready
        self._walkthrough_ready = show_ready(previous, result, copied=copied)
        if previous is None and self._walkthrough_ready is not None:
            self._walkthrough_ready.review_requested.connect(self.main_window.show_walkthrough)
            self._walkthrough_ready.copy_requested.connect(self._copy_walkthrough_again)
        if self._walkthrough_panel is not None:
            self._walkthrough_panel.complete(result)
        self.main_window.walkthrough_finished(result.folder)
        # A write-up lands long after History was written: its card's title
        # and "AI write-up" label are only on disk until the panel reloads.
        self.main_window.refresh_history()
        dialog = getattr(self, "_walkthrough_library", None)
        if (dialog is not None and dialog.isVisible()
                and not dialog.review._busy and not dialog.review._dirty):
            dialog.refresh(result.folder)

    def paste_latest_walkthrough(self, target) -> None:
        from ui_qt.walkthrough_paste import latest_result

        if self._walkthrough_paste is not None and self._walkthrough_paste.busy:
            return
        try:
            result = latest_result()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.set_status(
                format_action_error("Couldn't open the latest walkthrough", exc)
            )
            return
        if result is None:
            self.set_status("No completed walkthrough to paste yet")
            return
        self.paste_walkthrough(result, target)

    def paste_walkthrough(self, result, target) -> None:
        """Shared delivery for the shortcut and Agent mode's finish auto-paste."""
        from services.focus_context import get_service
        from services.input.hotkey_manager import send_paste
        from ui_qt.walkthrough_paste import WalkthroughPaste

        if self._walkthrough_paste is not None and self._walkthrough_paste.busy:
            self.set_status("Walkthrough saved; another walkthrough paste is in progress")
            return

        def report(status):
            warnings = []
            if result.write_up_error:
                warnings.append(f"Write-up failed: {result.write_up_error}")
            if result.lost_shots:
                warnings.append(f"{result.lost_shots} screenshot(s) couldn't be saved")
            self.set_status(". ".join([status, *warnings]))
            if self._walkthrough_ready is not None:
                self._walkthrough_ready.show_paste_status(result, status)

        if self._walkthrough_paste is None:
            self._walkthrough_paste = WalkthroughPaste(
                QApplication.clipboard(), self._temporary_clipboard,
                identity=lambda: get_service().current_identity(), send_paste=send_paste,
                report=report, parent=self,
            )
        else:
            self._walkthrough_paste.report = report
        self._walkthrough_paste.start(result, target)
        if self._walkthrough_paste.busy:
            report("Pasting PDF, then instructions…")

    def _copy_walkthrough_again(self, result, copy_format: str) -> None:
        from services.walkthrough.library import load_result

        try:
            result = load_result(result.folder)
            files, text = result.clipboard(copy_format)
            copied = self.copy_files_to_clipboard(files, text=text)
            self.set_status("Walkthrough copied" if copied else "Couldn't copy the walkthrough")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            copied = False
            self.set_status(format_action_error("Couldn't open the walkthrough", exc))
        if self._walkthrough_ready is not None:
            self._walkthrough_ready.show_copy_status(result, copy_format, copied=copied)

    def cancel_walkthrough_library(self) -> None:
        """Stop review work in Saved Walkthroughs and the Walkthrough tab (quitting)."""
        dialog = self._walkthrough_library
        if dialog is not None:
            dialog.review.cancel()
        walkthrough_tab = self.main_window._screen_widgets.get("walkthrough")
        if walkthrough_tab is not None:
            walkthrough_tab.review.cancel()

    def _refresh_walkthrough_library(self) -> None:
        """The tab saved or deleted a walkthrough: an open library shows it as it is now."""
        dialog = self._walkthrough_library
        if (dialog is not None and dialog.isVisible()
                and not dialog.review._busy and not dialog.review._dirty):
            dialog.refresh(dialog.review.folder)

    def show_walkthrough_library(self, folder=None) -> None:
        from ui_qt.dialogs.walkthrough_library import WalkthroughLibraryDialog

        if self._walkthrough_library is None:
            self._walkthrough_library = WalkthroughLibraryDialog(
                self.main_window, copy_files=self.copy_files_to_clipboard,
                recover=self.on_recover_walkthrough,
                prepare_resume=self.prepare_walkthrough_resume, resume=self.on_resume_walkthrough,
                acquire=self.acquire_walkthrough_library,
                release=self.release_walkthrough_library,
                submit=self.submit_walkthrough_library)
            # The side panel lists walkthroughs while their tab is open.
            self._walkthrough_library.changed.connect(self.main_window.refresh_history)
            # The tab's storyboard may show what the library just saved or deleted.
            self._walkthrough_library.changed.connect(self.main_window.reload_walkthrough)
        dialog = self._walkthrough_library
        if not dialog.review._busy and not dialog.review._dirty:
            dialog.refresh(folder)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def toggle_scratchpad(self) -> None:
        from ui_qt.widgets import scratchpad

        scratchpad.toggle(self)

    def insert_into_scratchpad(self, text: str) -> bool:
        """Whether the focused Scratchpad took a finished dictation instead of a paste."""
        from ui_qt.widgets import scratchpad

        return scratchpad.insert(self, text) is True

    def show_in_scratchpad(self, text: str) -> None:
        """Open the Scratchpad with ``text`` added at the end (an action's answer)."""
        from ui_qt.widgets import scratchpad

        scratchpad.show_text(self, text)

    def cycle_dictation_language(self) -> None:
        from ui_qt.widgets import language_menu

        language_menu.cycle(self)

    def paste_last_original(self) -> None:
        from ui_qt.history_actions import paste_last_original

        paste_last_original(self)

    def copy_last_original(self) -> None:
        from ui_qt.history_actions import copy_last_original

        copy_last_original(self)

    def set_hands_free(self, on: bool) -> None:
        self.overlay.set_hands_free(bool(on))

    def on_recording_device_switched(self, old: str, new: str) -> None:
        name = new or "the system default microphone"
        self.set_status(f"Microphone disconnected — continuing on {name}")
        self.overlay.show_caption(f"Switched to {name}")

    def on_dictionary_term_learned(self, term: str) -> None:
        from services.cleanup.dictionary import find_term

        entry = find_term(settings_manager.load_all_settings(), term)
        if entry is not None and entry.protected:
            self.set_status(f'AI cleanup will keep "{term}" as you said it')
        else:
            self.set_status(f'Added "{term}" to your dictionary')
        if self._settings_dialog is not None:
            self._settings_dialog.refresh_page(DICTIONARY)

    def show_stats(self, *, scope: Optional[str] = None) -> None:
        from ui_qt.dialogs.stats_dialog import show_stats

        if scope is None:
            show_stats(self)
        else:
            show_stats(self, scope=scope)

    def set_host_mode(self, enabled: bool) -> None:
        if self.main_window is None:
            return
        self.main_window.set_host_mode(bool(enabled))

    def _on_host_mode_changed(self, enabled: bool) -> None:
        if self.tray_manager is not None:
            self.tray_manager.set_host_mode(enabled)
        if self._settings_dialog is not None:
            host_page = self._settings_dialog.__dict__.get("host_mode_page")
            if host_page is not None:
                host_page.sync_host_mode(enabled)
        try:
            from PyQt6 import sip
            from ui_qt.dialogs import stats_dialog

            win = stats_dialog._window
            if win is not None and not sip.isdeleted(win):
                win._sync_primary_host_switch()
        except Exception:
            pass

    def open_stats_feature(self, key: str) -> None:
        """Open where a Stats row's feature lives: its past items, Host Mode, or Settings."""
        from ui_qt.dialogs import settings_destinations as destinations

        if key.startswith("host:"):
            service = key.partition(":")[2]
            if service in ("transcribe", "file_decode"):
                self._open_host_dashboard_from_settings()
            elif service in ("meeting", "record_stored"):
                self.open_settings_destination(destinations.HOST_MODE)
            else:
                self.open_settings_destination(destinations.REMOTE_ENGINE)
            return

        tabs = {
            "meetings": TabbedContentWidget.TAB_MEETING_MODE,
            "files": TabbedContentWidget.TAB_QUICK_RECORD,
            "walkthroughs": TabbedContentWidget.TAB_WALKTHROUGH,
        }
        pages = {
            "actions": destinations.ACTIONS,
            "commands": destinations.COMMANDS,
            "snippets": destinations.SNIPPETS,
            "dictionary": destinations.DICTIONARY,
        }
        if key in tabs:
            self.main_window.show_past_items(tabs[key])
        elif key in pages:
            self.open_settings_destination(pages[key])

    def populate_language_menu(self, menu) -> None:
        from ui_qt.widgets import language_menu

        language_menu.populate(menu, self)

    def _on_settings_page_changed(self, kind: str) -> None:
        if kind == "updates":
            self._refresh_update_notice()
        # Read at call time: the application controller assigns its handler
        # after Settings may already exist.
        self.on_settings_changed(kind)

    def _try_action(self, action, sample_text: str, done) -> None:
        # Read at call time, like on_settings_changed.
        if self.on_try_action is None:
            from services.actions.runtime import ActionResult

            done(ActionResult(False, "Actions aren't ready yet."))
            return
        self.on_try_action(action, sample_text, done)

    def _cancel_try_runs(self) -> None:
        # Read at call time, like on_try_action.
        if self.on_cancel_try_runs is not None:
            self.on_cancel_try_runs()

    def show_streaming_overlay(self):
        self.streaming_flow_active = True
        self.overlay.clear_streaming_text()
        self.overlay.show_at_cursor(self.overlay.STATE_STREAMING)
        logger.debug("Streaming preview shown on waveform overlay")

    def update_streaming_text(self, text: str, is_final: bool):
        self.overlay.update_streaming_text(text, is_final)

    def hide_streaming_overlay(self):
        self.streaming_flow_active = False
        self.overlay.clear_streaming_text()
        logger.debug("Streaming preview cleared")

    def _start_cancel_animation(self):
        self.cancel_animation_timer.stop()
        self.streaming_flow_active = False
        self.overlay.clear_streaming_text()

        if not self.overlay.isVisible():
            self.overlay.show_at_cursor(self.overlay.STATE_CANCELING)
        else:
            self.overlay.set_state(self.overlay.STATE_CANCELING)

        self.cancel_animation_timer.start(
            config.CANCELLATION_ANIMATION_DURATION_MS + config.CANCELLATION_GRACE_MS
        )

    def _on_cancel_animation_finished(self):
        if self.overlay.current_state not in {
            self.overlay.STATE_CANCELING,
            self.overlay.STATE_IDLE
        }:
            return
        self.hide_overlay()
        self.main_window.quick_record_tab.set_activity_state(OverlayState.NONE)

    def show_main_window(self):
        self.main_window.restore_from_tray()

    def offer_guided_setup(self) -> None:
        """Offer setup to a new install after first paint, yielding to startup dialogs."""
        from services.system.guided_setup import should_invite

        if should_invite():
            self._guided_setup_offer_timer.start(750)

    def _offer_guided_setup_now(self) -> None:
        from services.system.guided_setup import should_invite

        dialog = self._guided_setup_dialog
        if not should_invite() or (dialog is not None and dialog.isVisible()):
            return
        if (
            QApplication.activeModalWidget() is not None
            or not self.main_window.isVisible()
            or self.main_window.isMinimized()
        ):
            # A model-download consent, a recovery prompt, or a start in the tray.
            self._guided_setup_offer_timer.start(1000)
            return
        self._show_guided_setup(welcome=True)

    def open_guided_setup(self) -> None:
        """File → Guided setup…: straight to the first step."""
        self._show_guided_setup(welcome=False)

    def _show_guided_setup(self, *, welcome: bool) -> None:
        from ui_qt.dialogs.guided_setup import GuidedSetupDialog

        self._guided_setup_offer_timer.stop()
        if self._guided_setup_dialog is None:
            self._guided_setup_dialog = GuidedSetupDialog(
                self._settings_for_guided_setup,
                self.main_window,
                open_destination=self.open_settings_destination,
                open_all_settings=self.open_settings_dialog,
                download_model=self._download_model_for_setup,
            )
            # The last page answers the user's first dictation.
            self.transcription_received.connect(
                lambda text, _raw=None: self._guided_setup_dialog.dictation_received(text)
            )
            self.transcription_error_received.connect(
                self._guided_setup_dialog.dictation_failed
            )
        dialog = self._guided_setup_dialog
        if not dialog.isVisible():
            dialog.begin(welcome=welcome)
        self._raise_dialog(dialog)

    def _download_model_for_setup(self, model_name: str) -> None:
        if self.on_model_download_requested:
            self.on_model_download_requested(model_name)

    def _settings_for_guided_setup(self) -> SettingsDialog:
        settings = self._prepare_settings_dialog()
        settings.refresh()
        return settings

    def open_settings_dialog(self, focus_hf_policy: bool = False):
        """Show the non-modal Settings window on Home (re-raised).

        Args:
            focus_hf_policy: When True, open Downloads with the Hugging Face
                download-policy control focused (used by the consent dialog's
                "Open Settings" action).
        """
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        if focus_hf_policy:
            dialog.focus_hf_policy()
        else:
            dialog.show_home()
        self._raise_dialog(dialog)

    def open_engine_help_destination(self, destination: str) -> None:
        if destination == "api_keys":
            from services.speech import speech_endpoints

            dialog = self._prepare_settings_dialog()
            dialog.refresh()
            # The selected server's key; one that needs none opens the page.
            dialog.focus_api_keys(
                speech_endpoints.selected_endpoint().connection.api_key_env or None
            )
            self._raise_dialog(dialog)
        elif destination == "remote_models":
            if self.remote_engine is None:
                return
            pairing = self.remote_engine.client_pairing()
            if pairing is None:
                self.open_settings_destination("remote_engine")
                return
            dialog = self._prepare_settings_dialog()
            dialog.refresh()
            dialog.show_host_models()
            self._raise_dialog(dialog)
        elif destination in ("ondemand", "downloads", "remote_engine"):
            self.open_settings_destination(destination)

    def open_hotkey_settings(self) -> None:
        """Show the singleton Settings window on its Hotkeys destination."""
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        dialog.select_destination(HOTKEYS)
        self._raise_dialog(dialog)

    def open_cleanup_profiles(self) -> None:
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        dialog.show_cleanup_profiles()
        self._raise_dialog(dialog)

    def edit_cleanup_profile(self, profile_id: str) -> None:
        """Show Settings on one profile, or on a new one for ""."""
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        self._raise_dialog(dialog)
        dialog.edit_cleanup_profile(profile_id)

    def _on_cleanup_profiles_changed(self) -> None:
        self.main_window.quick_record_tab.refresh_cleanup_profiles()
        if self.on_cleanup_profiles_changed:
            self.on_cleanup_profiles_changed()

    def _on_profile_hotkey_capture(self, suspended: bool) -> None:
        if self.on_profile_hotkey_capture:
            self.on_profile_hotkey_capture(suspended)

    def _open_host_dashboard_from_settings(self) -> None:
        if self.main_window is None:
            return
        self.main_window.set_host_mode(True)
        self.main_window.show()
        self.main_window.raise_()
        self.main_window.activateWindow()

    def _prepare_settings_dialog(self) -> SettingsDialog:
        dialog = self._ensure_settings_dialog()
        if self.get_current_backend is not None:
            from ui_qt.dialogs import settings_dictionary

            # The Dictionary page says whether the live engine (a remote host
            # included) takes the words into the speech model itself.
            settings_dictionary.set_backend_provider(self.get_current_backend)
        dialog.on_dictation_transcribe = self.on_dictation_transcribe
        dialog.get_meeting_active = self.get_meeting_active
        dialog.on_audio_device_changed = self.on_audio_device_changed
        dialog.on_echo_cancel_changed = self._on_settings_echo_cancel_changed
        dialog.on_streaming_settings_changed = self._on_settings_streaming_changed
        dialog.on_streaming_font_changed = self.overlay.refresh_streaming_font_size
        dialog.on_streaming_layout_changed = self.overlay.refresh_streaming_layout
        dialog.on_recording_look_changed = self.overlay.refresh_recording_look
        dialog.on_ui_font_scale_changed = self._apply_ui_font_scale
        dialog.on_ui_theme_changed = self._apply_ui_theme
        dialog.on_hf_policy_changed = self.on_hf_policy_changed
        dialog.on_api_keys_changed = self._on_api_keys_changed
        dialog.on_developer_mode_changed = (
            lambda enabled: self._update_screen("meeting", "set_developer_mode", enabled)
        )
        dialog.on_meeting_web_ui_changed = self._on_settings_meeting_web_ui_changed
        dialog.on_cleanup_changed = self._on_settings_cleanup_changed
        dialog.on_hotkeys_changed = self._on_settings_hotkeys_changed
        dialog.on_hotkeys_enabled_changed = self._on_settings_hotkeys_enabled_changed
        dialog.on_cleanup_profiles_changed = self._on_cleanup_profiles_changed
        dialog.on_profile_hotkey_capture = self._on_profile_hotkey_capture
        dialog.on_recording_trigger_mode_changed = (
            self._on_settings_recording_trigger_mode_changed
        )
        dialog.on_settings_changed = self._on_settings_page_changed
        dialog.on_try_action = self._try_action
        dialog.on_cancel_try_runs = self._cancel_try_runs
        dialog.on_open_host_dashboard = self._open_host_dashboard_from_settings
        dialog.on_open_host_stats = lambda: self.show_stats(scope="host")
        dialog.on_host_mode_toggled = self.set_host_mode
        dialog.remote_section.bind(self.remote_engine, self.select_transcription_backend)
        dialog.remote_section.set_link(self._remote_link)
        dialog.bind_remote_service(self.remote_engine)
        models = dialog.models
        models.on_meeting_quick_record_changed = self.main_window.quick_record_tab.refresh_meeting_hint
        models.on_set_active_requested = self._on_manager_set_active
        models.on_backend_changed = self.select_transcription_backend
        models.on_runtime_settings_changed = self._on_manager_runtime_changed
        downloads = dialog.downloads
        downloads.on_download_requested = self.on_model_download_requested
        downloads.on_delete_requested = self.on_model_delete_requested
        downloads.on_batch_download_requested = self.on_model_batch_download
        downloads.on_batch_cancel_requested = self.request_model_batch_stop
        return dialog

    #: How long after launch Settings starts building, and the pause between
    #: its pieces; a busy moment puts the next piece off by the retry time.
    SETTINGS_BUILD_DELAY_MS = 2500
    SETTINGS_BUILD_GAP_MS = 60
    SETTINGS_BUILD_RETRY_MS = 1000

    def build_settings_when_idle(self) -> None:
        """Build the Settings window ahead of its first opening.

        A first opening otherwise builds the window while the user waits,
        about ten times as long as showing a built one. The work runs a
        piece per event-loop turn, between recordings, and an opening that
        arrives first finishes it on the spot.
        """
        if self._settings_dialog is None:
            self._settings_build_timer.start(self.SETTINGS_BUILD_DELAY_MS)

    def _settings_build_step(self) -> None:
        if self._settings_dialog is not None:
            return
        if (
            self.is_recording
            or self._meeting_active
            or QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
        ):
            self._settings_build_timer.start(self.SETTINGS_BUILD_RETRY_MS)
            return
        try:
            if self._settings_build is None:
                self._settings_build = self._new_settings_dialog(staged=True)
            built = self._settings_build.build_step()
        except Exception:
            # Opening Settings builds it again, where the failure is reported.
            logger.exception("Could not build Settings ahead of its first opening")
            self._discard_settings_build()
            return
        if built:
            self._adopt_settings_dialog(self._settings_build)
        else:
            self._settings_build_timer.start(self.SETTINGS_BUILD_GAP_MS)

    def _discard_settings_build(self) -> None:
        self._settings_build_timer.stop()
        dialog, self._settings_build = self._settings_build, None
        if dialog is not None:
            dialog.deleteLater()

    def _new_settings_dialog(self, staged: bool = False) -> SettingsDialog:
        return SettingsDialog(
            self.main_window, get_loaded_model=self._loaded_local_model,
            backup_coordinator=self.backup_coordinator, staged=staged,
        )

    def _adopt_settings_dialog(self, dialog: SettingsDialog) -> None:
        self._settings_build_timer.stop()
        self._settings_build = None
        downloads = dialog.downloads
        downloads.component_install_requested.connect(
            self.on_component_install_requested
        )
        downloads.component_cancel_requested.connect(
            self.on_component_cancel_requested
        )
        downloads.component_remove_requested.connect(
            self.on_component_remove_requested
        )
        self._settings_dialog = dialog

    def _ensure_settings_dialog(self):
        if self._settings_dialog is None:
            dialog = self._settings_build
            if dialog is None:
                dialog = self._new_settings_dialog()
            else:
                try:
                    dialog.finish_build()
                except Exception:
                    self._discard_settings_build()
                    raise
            self._adopt_settings_dialog(dialog)
        return self._settings_dialog

    def _loaded_local_model(self) -> Optional[str]:
        """The model the engine has loaded, read when Settings asks."""
        return self.get_loaded_local_model() if self.get_loaded_local_model else None

    def _on_settings_cleanup_changed(self) -> None:
        self.refresh_cleanup_controls()
        self._cleanup_agent_offer.maybe_offer()

    def _on_cleanup_agent_accepted(self) -> None:
        """Show the new cleanup runner wherever it is named."""
        if self._settings_dialog is not None:
            self._settings_dialog.refresh()
        if self._guided_setup_dialog is not None:
            self._guided_setup_dialog.refresh()

    def refresh_cleanup_controls(self):
        self.main_window.quick_record_tab.load_cleanup_setting()

    def refresh_live_preview_controls(self):
        self.main_window.refresh_live_preview_controls()

    def refresh_echo_cancel_controls(self):
        self.main_window.refresh_echo_cancel_controls()

    def _apply_ui_font_scale(self, percent: int) -> None:
        priority = (
            self._settings_dialog
            if self._settings_dialog is not None and self._settings_dialog.isVisible()
            else None
        )
        apply_ui_font_scale(
            percent,
            defer_background=True,
            priority_window=priority,
            on_complete=self._redraw_rendered_text,
        )

    def _apply_ui_theme(self, preference: str) -> None:
        if apply_ui_theme(preference):
            self._redraw_rendered_text()

    def _redraw_rendered_text(self) -> None:
        """Re-render Markdown documents, whose colours are baked in at render time."""
        self.main_window.quick_record_tab.redraw_transcript()
        viewer = getattr(self.main_window.quick_record_tab, "_viewer", None)
        if viewer is not None:
            viewer.refresh_typography()
        if self._meeting_viewer_dialog is not None:
            self._meeting_viewer_dialog.refresh_typography()

    def _on_api_keys_changed(self):
        """A key was saved or removed: redraw key status.

        Every client resolves its key when it next connects.
        """
        self.refresh_model_views()

    def show_hf_consent_dialog(
        self, model_name: str, policy: str, env_blocked: bool = False
    ) -> str:
        """Show the Hugging Face download consent dialog (main thread only).

        Args:
            model_name: Resolved model name that needs downloading.
            policy: Current HuggingFaceAccessPolicy value.
            env_blocked: True when HF_HUB_OFFLINE disables downloads entirely.

        Returns:
            One of the ``ConsentAction`` values chosen by the user.
        """
        from ui_qt.dialogs.hf_consent_dialog import HuggingFaceConsentDialog

        dialog = HuggingFaceConsentDialog(
            model_name, policy, env_blocked=env_blocked, parent=self.main_window
        )
        try:
            dialog.exec()
            return dialog.result_action
        finally:
            dialog.deleteLater()

    def show_required_runtime_dialog(self, model_name: str, component_id: str) -> bool:
        from ui_qt.dialogs.required_runtime_dialog import RequiredRuntimeDialog

        dialog = RequiredRuntimeDialog(model_name, component_id, parent=self.main_window)
        try:
            return dialog.exec() == dialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def show_gpu_runtime_dialog(self, model_name: str, gpu_component: str, cpu_component: str):
        """The GPU runtime offer; the runtime chosen, or None for Later."""
        from ui_qt.dialogs.required_runtime_dialog import GpuRuntimeDialog

        dialog = GpuRuntimeDialog(model_name, gpu_component, cpu_component, parent=self.main_window)
        try:
            dialog.exec()
            return dialog.choice
        finally:
            dialog.deleteLater()

    def show_use_gpu_dialog(self, plan) -> bool:
        """The "Use this GPU" offer; True when accepted."""
        from ui_qt.dialogs.use_gpu_dialog import UseGpuDialog

        dialog = UseGpuDialog(plan, parent=self.main_window)
        try:
            return dialog.exec() == dialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def open_settings_destination(self, name: str = OVERVIEW):
        """Show Settings on one destination (single instance, re-raised).

        Args:
            name: A destination key, or a name the retired Model Manager and
                Downloads windows used: ``"ondemand"``, ``"text"``,
                ``"meeting"``, ``"runtime"``, ``"downloads"``, or
                ``"engine_downloads"``, which also focuses the selected
                engine's missing runtime when one has been reported.
        """
        if name == "engine_downloads":
            component_id = (
                self.get_missing_local_runtime()
                if self.get_missing_local_runtime else None
            )
            self.open_downloads(component_id=component_id)
            return
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        if name == "text":
            dialog.focus_cleanup_model()
        else:
            dialog.select_destination(name)
        self._raise_dialog(dialog)

    def open_downloads(self, component_id: Optional[str] = None):
        """Show Settings on Downloads, optionally focused on one component."""
        setup = getattr(self, "_guided_setup_dialog", None)
        if component_id and setup is not None and setup.shows_runtime_install(component_id):
            # Started from guided setup, which shows this install itself.
            return
        dialog = self._prepare_settings_dialog()
        dialog.refresh()
        dialog.select_destination(DOWNLOADS)
        dialog.downloads.show_local()
        self._raise_dialog(dialog)
        if component_id:
            dialog.downloads.focus_component(component_id)

    @staticmethod
    def _raise_dialog(dialog) -> None:
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def select_transcription_backend(self, display_name: str) -> None:
        """Select a dictation backend through the main-window engine-bar path.

        Args:
            display_name: A ``config.MODEL_CHOICES`` label such as
                ``\"Local Whisper\"``.
        """
        tabs = (self.main_window.existing_transcription_tabs()
                if isinstance(getattr(self.main_window, "_screen_widgets", None), dict)
                else getattr(self.main_window, "transcription_tabs", None))
        if not display_name or not tabs:
            return
        tabs[0].choose_backend(display_name)

    def _on_manager_runtime_changed(self) -> None:
        if self.on_whisper_settings_changed:
            self.on_whisper_settings_changed()

    def _on_manager_set_active(self, model_name: str):
        """Persist a dictation Whisper assignment and reload the engine.

        Identical contract to ``LocalEngineControls._on_changed``: write the
        setting, then fire the same debounced background reload the combos
        use. The save is what the engine fields hear.
        """
        from services.settings import settings_manager

        settings_manager.save_setting(SettingsKey.WHISPER_MODEL, model_name)
        if self.on_whisper_settings_changed:
            self.on_whisper_settings_changed()

    def refresh_model_views(self):
        """Re-read model assignments and downloads while Settings is open."""
        dialog = self._settings_dialog
        if dialog is not None and dialog.isVisible():
            dialog.refresh_models()

    def _settings_parts(self):
        """Settings' model pages and Downloads page, once Settings exists."""
        dialog = self._settings_dialog
        if dialog is None:
            return None, None
        return dialog.models, dialog.downloads

    def on_model_download_started(self, model_name: str):
        self.main_window.quick_record_tab.set_model_downloading(model_name, True)
        models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.set_downloading(model_name)
            models.set_downloading(model_name)
        setup = self._guided_setup_dialog
        if setup is not None:
            setup.model_download_started(model_name)
        # Settings shows its own progress (the Downloads row and rail value),
        # and so does guided setup for a download started there.
        if setup is not None and setup.isVisible() and setup.shows_model_download(model_name):
            return
        if self._settings_dialog is None or not self._settings_dialog.isVisible():
            self._show_download_progress(model_name)

    def on_model_download_progress(self, model_name: str, done: int, total: int):
        models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.set_download_progress(model_name, done, total)
            models.set_download_progress(model_name, done, total)
        if self._guided_setup_dialog is not None:
            self._guided_setup_dialog.model_download_progress(model_name, done, total)
        self._update_download_progress(model_name, done, total)

    def on_model_download_finished(self, model_name: str, success: bool):
        self.main_window.quick_record_tab.set_model_downloading(model_name, False)
        models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.finish_download(model_name, success)
            models.finish_download(model_name, success)
        if self._guided_setup_dialog is not None:
            self._guided_setup_dialog.model_download_finished(model_name, success)
        self._hide_download_progress()
        self.refresh_model_views()

    def on_model_batch_planned(self, model_names):
        _models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.begin_batch(list(model_names))

    def on_model_batch_finished(self, completed: int, planned: int):
        _models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.finish_batch(completed, planned)

    def request_model_batch_stop(self):
        if self.on_model_batch_stop:
            self.on_model_batch_stop()

    def _show_download_progress(self, model_name: str) -> None:
        from services.local_asr.cache import needs_qwen_redownload

        self._hide_download_progress()
        dialog = QProgressDialog(
            f'Downloading "{model_name}"…',
            None,
            0,
            0,
            self.main_window,
        )
        dialog.setObjectName("modelDownloadProgressDialog")
        dialog.setWindowTitle(
            "Updating speech model" if needs_qwen_redownload(model_name) else "Downloading speech model"
        )
        dialog.setMinimumDuration(0)
        dialog.setCancelButton(None)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setMinimumWidth(360)
        dialog.show()
        self._download_progress_dialog = dialog

    def _update_download_progress(
        self, model_name: str, done: int, total: int
    ) -> None:
        dialog = self._download_progress_dialog
        if dialog is None:
            return
        if total <= 0:
            dialog.setRange(0, 0)
            dialog.setLabelText(f'Downloading "{model_name}"…')
            return
        dialog.setRange(0, 100)
        dialog.setValue(int(done * 100 / total))
        from services.cleanup.format_utils import format_size_bytes

        dialog.setLabelText(
            f'Downloading "{model_name}"… '
            f"{format_size_bytes(done)} of {format_size_bytes(total)}"
        )

    def _hide_download_progress(self) -> None:
        dialog = self._download_progress_dialog
        self._download_progress_dialog = None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()

    def on_model_deleted(self, model_name: str, success: bool, error: str):
        _models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.show_delete_result(model_name, success, error)
        self.refresh_model_views()

    def on_component_install_requested(self, component_id: str):
        if self.on_component_install:
            self.on_component_install(component_id)

    def on_component_cancel_requested(self, component_id: str):
        if self.on_component_cancel:
            self.on_component_cancel(component_id)

    def on_component_remove_requested(self, component_id: str):
        if self.on_component_remove:
            self.on_component_remove(component_id)

    def on_component_progress(
        self, component_id: str, phase: str, done: int, total: int
    ):
        _models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.set_component_progress(component_id, phase, done, total)
        if self._guided_setup_dialog is not None:
            self._guided_setup_dialog.runtime_install_progress(component_id, done, total)

    def on_component_state_changed(self):
        models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.refresh_components()
            models.refresh_component_state()

    def on_component_install_finished(
        self, component_id: str, success: bool, message: str
    ):
        models, downloads = self._settings_parts()
        if downloads is not None:
            downloads.finish_component_install(component_id, success, message)
            models.refresh_component_state()
        if self._guided_setup_dialog is not None:
            self._guided_setup_dialog.runtime_install_finished(component_id, success, message)

    def ensure_meeting_platform_ack(self) -> bool:
        """Clear platform access gates before Meeting Mode opens or starts.

        Unsupported OSes still use the acknowledgement dialog. Supported
        platforms unlock the tab. Linux system-audio readiness is handled
        separately by :meth:`ensure_meeting_start_readiness` so a missing
        monitor never greys out the whole tab.

        Returns:
            True when Meeting Mode may open on this platform.
        """
        from ui_qt.dialogs.meeting_unsupported_dialog import (
            acknowledge_unsupported_meeting_mode,
        )

        if not acknowledge_unsupported_meeting_mode(self.main_window):
            return False
        self.main_window.tabbed_content.unlock_meeting_tab()
        return True

    def ensure_meeting_start_readiness(self) -> Optional[str]:
        """Return the session system-audio policy for a meeting start.

        Returns:
            ``auto``, ``required``, or ``disabled`` when the start may
            proceed; ``None`` when the user cancelled.
        """
        import sys

        from meeting.platform import linux_meeting_implementation_ready, meeting_setup_available
        from ui_qt.dialogs.meeting_linux_audio_dialog import (
            MeetingLinuxAudioDialog,
            ensure_meeting_linux_system_audio,
        )
        from ui_qt.dialogs.meeting_system_audio_dialog import (
            ensure_meeting_system_audio_permission,
        )
        from ui_qt.dialogs.meeting_unsupported_dialog import (
            acknowledge_unsupported_meeting_mode,
        )

        if not acknowledge_unsupported_meeting_mode(self.main_window):
            return None
        self.main_window.tabbed_content.unlock_meeting_tab()

        if meeting_setup_available():
            from services.ai.meeting_setup import setup_complete

            if self._meeting_setup_open:
                return None
            if not setup_complete():
                policy = self._open_meeting_setup(starting=True)
                # MeetingSetupDialog already handles audio verification, permission,
                # or an explicit "Start anyway" choice — don't chain a second modal.
                return policy

        if not ensure_meeting_system_audio_permission(self.main_window):
            return None

        # Linux implementation is complete for x86_64/aarch64 even while public
        # promotion remains gated; still run remediation after the ack.
        if sys.platform.startswith("linux") and linux_meeting_implementation_ready():
            decision = ensure_meeting_linux_system_audio(self.main_window)
            if decision == MeetingLinuxAudioDialog.RESULT_CANCEL:
                return None
            if decision == MeetingLinuxAudioDialog.RESULT_MICROPHONE_ONLY:
                return "disabled"
            return "required"
        return "auto"

    def _open_meeting_setup(self, *, starting: bool = False) -> Optional[str]:
        from ui_qt.dialogs.meeting_setup import MeetingSetupDialog

        if self._meeting_setup_open or self._meeting_active:
            return None
        if self.is_recording:
            self.set_status("Finish Quick Record before checking meeting audio.")
            return None
        self._meeting_setup_open = True
        try:
            dialog = MeetingSetupDialog(self.main_window, starting=starting)
            try:
                return dialog.system_audio_policy if dialog.exec() else None
            finally:
                dialog.deleteLater()
        finally:
            self._meeting_setup_open = False

    def _on_meeting_start_requested(self, cloud_enabled: bool, intent: str = ""):
        policy = self.ensure_meeting_start_readiness()
        if policy is None:
            return
        if self.on_meeting_start:
            self.on_meeting_start(cloud_enabled, system_audio_policy=policy,
                                  intent=intent)

    def _on_meeting_demo_requested(self, cloud_enabled: bool):
        # Demo mode seeds canned transcript data and never opens capture. Keep
        # the platform-preview disclosure, but do not probe or remediate audio.
        if not self.ensure_meeting_platform_ack():
            return
        if self.on_meeting_start_demo:
            self.on_meeting_start_demo(
                cloud_enabled,
                system_audio_policy="disabled",
            )

    def _on_meeting_cloud_toggled(self, enabled: bool):
        if self.on_meeting_toggle_cloud:
            self.on_meeting_toggle_cloud(enabled)

    def _on_meeting_own_agent_toggled(self, own: bool) -> None:
        if self.on_meeting_toggle_own_agent:
            self.on_meeting_toggle_own_agent(bool(own))
        if self._settings_dialog is not None:
            self._settings_dialog.refresh()

    def _on_settings_meeting_web_ui_changed(self, enabled: bool) -> None:
        if not self._meeting_active:
            self._update_screen(
                "meeting", "set_meeting_state", {"web_ui_enabled": bool(enabled)}
            )

    def _on_meeting_web_ui_toggled(self, enabled: bool) -> None:
        if self.on_meeting_toggle_web_ui:
            self.on_meeting_toggle_web_ui(bool(enabled))
        if self._settings_dialog is not None:
            self._settings_dialog.refresh()

    def _on_meeting_live_title_changed(self, title: str) -> None:
        if self.on_meeting_live_title:
            self.on_meeting_live_title(title)

    def _on_meeting_snap(self, meeting_id: str, seconds: int) -> None:
        from meeting.persist.screenshots import timestamp
        from ui_qt.dialogs.meeting_screenshots import save_screenshot

        if self._meeting_snap is not None or not self.on_meeting_screenshot_folder:
            return
        supported, reason = self.snap_support()
        if not supported:
            QMessageBox.information(self.main_window, "Meeting screenshot", reason)
            self.request_snap_access()
            return

        def finish():
            self._meeting_snap = None

        def failed(message):
            finish()
            QMessageBox.warning(self.main_window, "Meeting screenshot", message)

        def keep(image):
            finish()
            try:
                folder = self.on_meeting_screenshot_folder(meeting_id)
                if not folder:
                    failed("The meeting is no longer recording. The screenshot was discarded.")
                    return
                save_screenshot(folder, seconds, image)
            except Exception:
                logger.exception("Could not save a meeting screenshot")
                failed("Could not save the screenshot. Check the meeting recording folder.")
                return
            self._update_screen("meeting", "show_meeting_screenshot", meeting_id, folder, seconds)

        snap = self._meeting_snap = self.start_snap(
            hint=f"Meeting · {timestamp(seconds)} · Save with recording", hide_main=True,
        )
        snap.kept.connect(keep)
        snap.dropped.connect(finish)
        snap.failed.connect(failed)

    def _on_meeting_live_note_submitted(self, text: str) -> None:
        if self.on_meeting_live_note:
            self.on_meeting_live_note(text)

    def _on_meeting_copy_live_transcript(self) -> None:
        text = (
            self.on_meeting_copy_live_transcript()
            if self.on_meeting_copy_live_transcript
            else ""
        )
        copied = bool(text and self.copy_to_clipboard(text))
        self._update_screen("meeting", "show_live_transcript_copied", copied)
        self.set_meeting_status(
            "Transcript copied" if copied else "No transcript to copy yet"
        )
        if copied:
            self.show_copied_animation()

    def on_meeting_live_segments(self, payload: Any) -> None:
        self._update_screen("meeting", "append_live_segments", payload)

    def on_meeting_speech_preview(self, payload: Any) -> None:
        self._update_screen("meeting", "set_speech_preview", payload)

    def on_meeting_live_digest(self, payload: Any) -> None:
        self._update_screen("meeting", "set_live_digest", payload)

    def open_meeting_reader(self, meeting_id: str = "") -> None:
        if not self.on_meeting_read_document:
            return
        doc = self.on_meeting_read_document(meeting_id or None)
        if not doc:
            return
        if self._meeting_viewer_dialog is None:
            from ui_qt.dialogs.transcript_viewer_dialog import TranscriptViewerDialog

            dialog = TranscriptViewerDialog(self.main_window)
            dialog.copy_requested.connect(
                lambda text: self.copy_to_clipboard(text)
                and self.set_meeting_status("Copied to clipboard")
            )
            dialog.edit_meeting_requested.connect(self._on_meeting_edit_requested)
            dialog.open_web_requested.connect(self._on_past_meeting_web_requested)
            dialog.notes_requested.connect(self._on_meeting_reader_notes_requested)
            dialog.reload_requested.connect(self._on_meeting_reader_reload_requested)
            self._meeting_viewer_dialog = dialog
        self._meeting_viewer_dialog.set_meeting_document(doc)
        self._meeting_viewer_dialog.show()
        self._meeting_viewer_dialog.raise_()
        self._meeting_viewer_dialog.activateWindow()

    def _on_meeting_reader_reload_requested(self, meeting_id: str) -> None:
        if not (meeting_id and self.on_meeting_read_document and self._meeting_viewer_dialog is not None):
            return
        doc = self.on_meeting_read_document(meeting_id)
        if doc:
            self._meeting_viewer_dialog.set_meeting_document(doc, keep_page=True)

    def _on_meeting_reader_notes_requested(self, meeting_id: str) -> None:
        if not meeting_id:
            return
        from ui_qt.dialogs.record_notes_dialog import RecordNotesDialog

        viewer = self._meeting_viewer_dialog
        record_title = (
            viewer.title_label.text()
            if viewer is not None and hasattr(viewer, "title_label")
            else ""
        )
        dialog = RecordNotesDialog(
            "meeting",
            meeting_id,
            record_title=record_title,
            parent=viewer or self.main_window,
        )
        try:
            dialog.exec()
            if dialog.changed:
                if hasattr(self.main_window, "refresh_history"):
                    self.main_window.refresh_history()
                self._on_meeting_reader_reload_requested(meeting_id)
        finally:
            dialog.deleteLater()

    def _on_meeting_open_dashboard(self):
        if self.on_meeting_open_dashboard:
            self.on_meeting_open_dashboard()

    def _on_meeting_open_report(self):
        web_enabled = resolve_meeting_web_ui_enabled(
            settings_manager.load_all_settings()
        )
        has_live_url = bool(
            self._meeting_urls.get("host_url") or self._meeting_urls.get("url")
        )
        if not web_enabled and not has_live_url and self.on_meeting_read_document is not None:
            self.open_meeting_reader()
            return
        if self.on_meeting_open_report:
            self.on_meeting_open_report()

    def _on_meeting_retry_insights(self):
        if self.on_meeting_retry_insights:
            self.on_meeting_retry_insights()

    def _on_meeting_retry_speakers(self):
        if self.on_meeting_retry_speakers:
            self.on_meeting_retry_speakers()

    def _on_meeting_retry_step(self, step_id: str):
        if self.on_meeting_retry_step:
            self.on_meeting_retry_step(step_id)

    def _on_meeting_defer_insights(self):
        if self.on_meeting_defer_insights:
            self.on_meeting_defer_insights()

    def _on_past_meeting_requested(self, meeting_id: str) -> None:
        if self.on_meeting_open_past:
            self.on_meeting_open_past(meeting_id)

    def _on_past_meeting_web_requested(self, meeting_id: str) -> None:
        if meeting_id and self.on_meeting_open_past_web:
            self.on_meeting_open_past_web(meeting_id)

    def _on_meeting_edit_requested(self, meeting_id: str) -> None:
        if not (meeting_id and self.on_meeting_editor):
            return
        from ui_qt.dialogs.meeting_editor import MeetingEditorDialog

        with self.on_meeting_editor(meeting_id) as (load, save):
            dialog = MeetingEditorDialog(self.main_window, load, save)
            dialog.exec()
            dialog.deleteLater()
        viewer = self._meeting_viewer_dialog
        if (
            viewer is not None
            and viewer.isVisible()
            and getattr(viewer, "_meeting_id", "") == meeting_id
        ):
            self._on_meeting_reader_reload_requested(meeting_id)

    def _on_past_meeting_copy_requested(self, meeting_id: str) -> None:
        if not self.on_meeting_copy_transcript:
            return
        text = self.on_meeting_copy_transcript(meeting_id)
        if text and self.copy_to_clipboard(text):
            self.set_meeting_status("Transcript copied")
            self.show_copied_animation()

    def _on_finalization_copy_requested(self, meeting_id: str) -> None:
        text = self.on_meeting_copy_transcript(meeting_id) if self.on_meeting_copy_transcript else ""
        copied = bool(text and self.copy_to_clipboard(text))
        self._update_screen("meeting", "show_transcript_copy_status", copied)
        self.set_status("Transcript copied" if copied else "Couldn't copy the meeting transcript")

    def _on_past_meeting_delete_requested(
        self, meeting_id: str, delete_recordings: bool = True
    ) -> None:
        if self.on_meeting_delete_past:
            self.on_meeting_delete_past(meeting_id, delete_recordings)

    def _on_past_meetings_clear_requested(self, delete_recordings: bool) -> None:
        if self.on_meeting_clear_past:
            self.on_meeting_clear_past(delete_recordings)

    def _on_tray_meeting_toggle(self):
        if self._meeting_active:
            self._on_meeting_end_requested()
            return
        policy = self.ensure_meeting_start_readiness()
        if policy is None:
            return
        if self.on_meeting_start:
            self.on_meeting_start(None, system_audio_policy=policy)

    def _on_meeting_end_requested(self) -> None:
        """Confirm the irreversible capture stop before ending a meeting."""
        if not self._meeting_active or not self.on_meeting_end:
            return
        settings = settings_manager.load_all_settings()
        report = getattr(self, "_meeting_cloud_enabled", False) and SettingsKey.MEETING_END_REPORT.read(settings)
        deliverables = "transcript and report" if report else "transcript"
        answer = QMessageBox.question(
            self.main_window,
            "End meeting?",
            "End this meeting now? Audio capture will stop immediately. "
            f"OpenWhisper will finish the {deliverables} in the background.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.on_meeting_end()

    def on_meeting_state_changed(self, payload: Any) -> None:
        """Apply a meeting-state payload to the Meeting Mode tab and tray.

        Args:
            payload: Partial meeting-state dict from MeetingRuntime
                (``active``, ``paused``, ``status``, ``cloud_enabled``,
                ``elapsed_s``, ``finalization``). Dashboard URLs are retained
                after capture ends so Open Dashboard stays available during
                and after finalization.
        """
        if not isinstance(payload, dict):
            return
        stopping = payload.get("active") is False or payload.get("status") in {"starting", "ending"}
        if (stopping or payload.get("paused")) and self._meeting_snap is not None:
            self._meeting_snap.drop()
        if stopping:
            self._stop_meeting_check_ins()
        elif payload.get("active") and not self._meeting_active:
            self._stop_check_in_watch = settings_manager.watch(
                (SettingsKey.MEETING_CHECK_IN_MINUTES,),
                lambda _keys: self._check_in_setting_changed.emit(),
            )
            self._load_check_in_interval()
        if payload.get("paused") and self._call_detection_card is not None:
            self._call_detection_card.cancel_check_in()
        if "cloud_enabled" in payload:
            self._meeting_cloud_enabled = bool(payload["cloud_enabled"])
        if payload.get("dashboard_available") is False:
            self._meeting_urls = {}
        has_dashboard = bool(
            self._meeting_urls.get("host_url") or self._meeting_urls.get("url")
        )
        # Always tell the tab whether Open Dashboard can work, including during
        # post-meeting finalization when capture is already inactive.
        tab_payload = dict(payload)
        tab_payload.setdefault("dashboard_available", has_dashboard)
        self._update_screen("meeting", "set_meeting_state", tab_payload)
        if payload.get("active"):
            self.main_window.history_sidebar.set_selected_past_meeting(None)
        elif "meeting_id" in payload:
            meeting_id = payload.get("meeting_id")
            self.main_window.history_sidebar.set_selected_past_meeting(
                str(meeting_id) if meeting_id else None
            )
        if (
            payload.get("active") is False
            and str(payload.get("status") or "")
            in {"ended", "failed", "needs_recovery", "canceled"}
        ):
            self.main_window.refresh_past_meetings()
        if "active" in payload:
            was_active = self._meeting_active
            self._meeting_active = bool(payload["active"])
            if self._meeting_active != was_active:
                self.main_window.quick_record_tab.set_meeting_active(self._meeting_active)
            if self._meeting_active and not was_active:
                self.switch_to_meeting_mode()
                self.main_window.tabbed_content.set_meeting_active(True)
            elif not self._meeting_active:
                # Finalization stays on the Meeting Mode page without
                # blocking the other modes.
                self.main_window.tabbed_content.set_meeting_active(False)
        # Dashboard pause/resume events can omit "active". The tray still
        # needs the new phase without changing ownership of the microphone.
        if payload.keys() & {"active", "status", "paused", "finalization", "dashboard_available"}:
            status = str(payload.get("status") or "")
            if not status and "paused" in payload and self._meeting_active:
                status = "paused" if payload["paused"] else "active"
            finalizing = None
            if "finalization" in payload:
                finalization = payload["finalization"]
                finalizing = isinstance(finalization, dict) and finalization.get("status") == "running"
            self.tray_manager.set_meeting_active(
                self._meeting_active, dashboard_available=has_dashboard,
                status=status, finalizing=finalizing,
            )

    def set_meeting_status(self, status: str) -> None:
        if not status:
            return
        self.set_status(status)

    def _load_check_in_interval(self) -> None:
        if self._stop_check_in_watch is None:
            return
        self._check_in_interval_s = SettingsKey.MEETING_CHECK_IN_MINUTES.read() * 60
        if self._call_detection_card is not None:
            self._call_detection_card.cancel_check_in()

    def _stop_meeting_check_ins(self) -> None:
        if self._stop_check_in_watch is not None:
            self._stop_check_in_watch()
            self._stop_check_in_watch = None
        self._check_in_interval_s = self._last_check_in_s = 0
        if self._call_detection_card is not None:
            self._call_detection_card.cancel_check_in()

    def _on_meeting_elapsed(self, seconds: int) -> None:
        interval = self._check_in_interval_s
        if not interval or seconds - self._last_check_in_s < interval:
            return
        card = self._ensure_call_detection_card()
        # Never cover a call-ended countdown or repeat a pending notification.
        if card.mode == "check_in":
            card.update_check_in_time(seconds)
        elif card.mode == "idle":
            card.present_check_in(seconds)
            self._announce_call_card(card.title_label.text(), card.subtitle_label.text())

    def _on_check_in_answered(self, end: bool) -> None:
        if not self._check_in_interval_s:
            return
        self._last_check_in_s = self.main_window.meeting_mode_tab.elapsed_seconds()
        if end:
            self._on_meeting_end_requested()

    def _ensure_call_detection_card(self):
        if self._call_detection_card is None:
            from ui_qt.utils.desktop import compositor_managed
            from ui_qt.widgets.call_detection_toast import CallDetectionCard

            # A compositor-managed desktop gives a toast no say over where it
            # opens, so there the card sits inside the main window.
            card = CallDetectionCard(
                self.main_window if compositor_managed() else None
            )
            card.start_requested.connect(
                lambda cand, oid: self.on_meeting_call_offer_accept
                and self.on_meeting_call_offer_accept(cand, oid)
            )
            card.not_now_requested.connect(
                lambda oid: self.on_meeting_call_offer_dismiss
                and self.on_meeting_call_offer_dismiss(oid)
            )
            card.always_record_requested.connect(
                lambda cand, oid: self.on_meeting_call_provider_policy
                and self.on_meeting_call_provider_policy(cand, "always_record", oid)
            )
            card.dont_offer_requested.connect(
                lambda cand, oid: self.on_meeting_call_provider_policy
                and self.on_meeting_call_provider_policy(cand, "dont_offer", oid)
            )
            card.offer_timed_out.connect(
                lambda oid: self.on_meeting_call_offer_timeout
                and self.on_meeting_call_offer_timeout(oid)
            )
            card.keep_recording_requested.connect(
                lambda: self.on_meeting_call_keep_recording
                and self.on_meeting_call_keep_recording()
            )
            card.stop_now_requested.connect(
                lambda: self.on_meeting_call_stop_now
                and self.on_meeting_call_stop_now()
            )
            card.check_in_answered.connect(self._on_check_in_answered)
            self._call_detection_card = card
        return self._call_detection_card

    def _announce_call_card(self, title: str, body: str) -> None:
        """Post a notification for a card shown inside an unfocused main window.

        A screen-corner toast is seen wherever the user is working. The
        in-window card is not, so a notification points to it; clicking it
        brings the window up.
        """
        card = self._call_detection_card
        if card is not None and card.embedded and not self.main_window.isActiveWindow():
            self.tray_manager.show_message(title, body)

    def on_meeting_call_detected(self, candidate: Any, offer_id: int) -> None:
        """Show the non-intrusive offer card for a detected call."""
        self._ensure_call_detection_card().present_offer(candidate, offer_id)
        self._announce_call_card(candidate.offer_title(), candidate.offer_subtitle())

    def on_meeting_call_offer_withdrawn(self, offer_id: int) -> None:
        if self._call_detection_card is not None:
            self._call_detection_card.withdraw_offer(offer_id)

    def on_meeting_call_auto_started(self, candidate: Any) -> None:
        """Notify the user that Meeting Mode started automatically."""
        title = f"Recording {candidate.app_label()} call"
        self.set_meeting_status(f"{title} — Meeting Mode started automatically")
        self._ensure_call_detection_card().present_auto_started(candidate)
        self._announce_call_card(title, "Meeting Mode started automatically")

    def on_meeting_call_end_grace_started(self, app_label: str, grace_s: int) -> None:
        """Show the call-ended auto-stop grace countdown card."""
        self.set_meeting_status(f"{app_label} call ended — auto-stop countdown started")
        self._ensure_call_detection_card().present_call_ended(app_label, grace_s)
        self._announce_call_card(
            f"{app_label} call ended",
            f"Recording stops in {grace_s} seconds. Choose Keep recording in OpenWhisper to continue.",
        )

    def on_meeting_call_end_grace_cancelled(self, reason: str) -> None:
        if self._call_detection_card is not None:
            self._call_detection_card.cancel_call_ended(reason)
        if reason in {"user_kept", "resumed", "disabled"}:
            self.set_meeting_status("Auto-stop canceled — meeting continues")

    def on_meeting_error(self, message: str) -> None:
        """Surface a meeting error in status and a modal warning.

        After the code on disk changed, the warning offers a restart instead:
        the meeting engine loads on first use, from the newer code.

        Args:
            message: Error description from MeetingRuntime.
        """
        text = message or "Meeting error"
        self.set_meeting_status(text)
        if code_changed_since_launch():
            self.offer_restart_for_code_change(failure=text)
            return
        QMessageBox.warning(self.main_window, "Meeting Error", text)

    def on_meeting_server_started(self, result: Any) -> None:
        """Store session URLs after the meeting web server starts.

        Args:
            result: Dict with ``meeting_id``, ``url``, ``host_url``,
                ``guest_url`` from MeetingEngine.start().
        """
        if not isinstance(result, dict):
            return
        self._meeting_urls = dict(result)
        has_dashboard = bool(
            self._meeting_urls.get("host_url") or self._meeting_urls.get("url")
        )
        self.tray_manager.set_meeting_active(
            self._meeting_active, dashboard_available=has_dashboard
        )
        if has_dashboard:
            self._update_screen(
                "meeting",
                "set_meeting_state",
                {"dashboard_available": True, "web_ui_enabled": True},
            )
        self._update_screen("meeting", "set_dashboard_available", has_dashboard)
        if self.on_meeting_open_dashboard:
            self.on_meeting_open_dashboard()

    def show_meeting_consent_dialog(self) -> bool:
        """Show the one-time AI insights consent dialog.

        Returns:
            True when the user turns AI insights on.
        """
        from ui_qt.dialogs.meeting_consent_dialog import MeetingConsentDialog

        destination = None
        remote = None
        try:
            from services.settings import (
                resolve_meeting_llm_profile,
                settings_manager,
            )
            from services.ai.text_llm import (
                consent_destination,
                destination_is_remote,
            )

            profile = resolve_meeting_llm_profile(
                settings_manager.load_all_settings()
            )
            destination = consent_destination(profile)
            remote = destination_is_remote(profile)
        except Exception:
            logger.warning(
                "Could not resolve meeting endpoint for consent copy",
                exc_info=True,
            )

        dialog = MeetingConsentDialog(
            parent=self.main_window,
            destination=destination,
            remote=remote,
        )
        try:
            dialog.exec()
            return dialog.result_action == MeetingConsentDialog.RESULT_ENABLE
        finally:
            dialog.deleteLater()

    def show_meeting_recovery_dialog(
        self,
        meetings: List[Dict[str, Any]],
        on_finalize: Optional[Callable[[str], None]] = None,
        on_discard: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Show the interrupted-meeting recovery dialog.

        Args:
            meetings: Interrupted meeting dicts from the recovery scan.
            on_finalize: Callback receiving a meeting id to finalize.
            on_discard: Callback receiving a meeting id to discard.
        """
        from ui_qt.dialogs.meeting_recovery_dialog import MeetingRecoveryDialog

        dialog = MeetingRecoveryDialog(list(meetings or []), parent=self.main_window)
        dialog.on_finalize = on_finalize
        dialog.on_discard = on_discard
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def show_meeting_recovery_scan_error(
        self, message: str, on_retry: Callable[[], None]
    ) -> None:
        """Keep a failed startup scan visible and offer an in-app retry."""
        self.set_meeting_status("Meeting recovery scan failed")
        existing = self._meeting_recovery_scan_dialog
        if existing is not None and existing.isVisible():
            existing.setText(message)
            existing.raise_()
            return
        dialog = QMessageBox(self.main_window)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setModal(False)
        dialog.setWindowTitle("Meeting Recovery")
        dialog.setText(message)
        dialog.setInformativeText(
            "Saved meeting audio remains on this computer. Retry the scan "
            "to find interrupted meetings."
        )
        retry = dialog.addButton(
            "Retry scan", QMessageBox.ButtonRole.ActionRole
        )
        dialog.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        self._meeting_recovery_scan_dialog = dialog

        def _finished(_result: int) -> None:
            if self._meeting_recovery_scan_dialog is dialog:
                self._meeting_recovery_scan_dialog = None
            if dialog.clickedButton() is retry:
                on_retry()
            dialog.deleteLater()

        dialog.finished.connect(_finished)
        dialog.show()

    def copy_meeting_guest_link(self, url: str) -> None:
        """Copy the guest dashboard URL to the clipboard.

        Args:
            url: Guest join URL for the active meeting.
        """
        if not url:
            return
        QApplication.clipboard().setText(url)
        self._meeting_urls["guest_url"] = url
        self.set_meeting_status("Guest link copied")
        self._update_screen("meeting", "show_guest_link_copied")
        self.show_copied_animation()

    def _on_settings_hotkeys_changed(self, hotkeys: dict) -> None:
        if self.on_hotkeys_changed:
            self.on_hotkeys_changed(hotkeys)
        else:
            settings_manager.save_hotkey_settings(hotkeys)
        self.update_hotkey_display(hotkeys)

    def _on_settings_hotkeys_enabled_changed(self, enabled: bool) -> None:
        if self.on_hotkeys_enabled_changed:
            self.on_hotkeys_enabled_changed(enabled)
        else:
            hotkeys = {**config.DEFAULT_HOTKEYS, **settings_manager.load_hotkey_settings()}
            self.update_hotkey_display(hotkeys)

    def _on_settings_recording_trigger_mode_changed(self, mode: str) -> None:
        if self.on_recording_trigger_mode_changed:
            self.on_recording_trigger_mode_changed(mode)
        else:
            settings_manager.save_setting(
                SettingsKey.RECORDING_TRIGGER_MODE, mode
            )

    def _on_upload_file_transcribe(
        self, audio_path: str, duration_seconds: float = 0.0
    ):
        self._transcription_source_tab = "upload"
        logger.info(f"File upload transcription started: {audio_path}")
        if self.on_upload_audio:
            self.on_upload_audio(
                audio_path, duration_seconds, self.main_window.quick_record_tab.upload_profile_id
            )

    def _on_upload_files_transcribe(self, request) -> None:
        self._transcription_source_tab = "upload"
        logger.info(
            "File upload batch transcription started: %d files", len(request.items)
        )
        if self.on_upload_audio_files:
            self.on_upload_audio_files(request)

    def _on_upload_cancel(self) -> None:
        """Stop an upload job without touching the recording state.

        ``cancel_recording`` is for mic recordings: it flips the recording
        flag and clears that transcript, neither of which an upload owns.
        """
        if not self._upload_job_active():
            return
        callback = self.on_upload_cancel or self.on_record_cancel
        if callback:
            callback()

    def set_batch_progress(self, position: int, total: int, source_name: str) -> None:
        if self._upload_job_active():
            self.main_window.quick_record_tab.set_batch_progress(
                position, total, source_name
            )

    def set_batch_item_finished(
        self, position: int, success: bool, transcript: str = ""
    ) -> None:
        if self._upload_job_active():
            self.main_window.quick_record_tab.set_batch_item_finished(
                position, success, transcript
            )

    def set_batch_result(self, result) -> None:
        """Pass completed batch structure to the reading window."""
        if self._transcription_source_tab == "upload":
            self.main_window.quick_record_tab.set_batch_result(result)

    def _on_quick_record_copy(self, text: str):
        succeeded = self.copy_to_clipboard(text)
        self.main_window.quick_record_tab.show_copy_result(succeeded)

    def _on_upload_copy(self, text: str):
        """Copy uploaded file transcript text through the shared clipboard path."""
        if self.copy_to_clipboard(text):
            self.main_window.quick_record_tab.set_status("Copied to clipboard")
            self.show_copied_animation()
        else:
            self.main_window.quick_record_tab.set_status("Copy failed")

    def switch_to_tab(self, index: int):
        # A meeting starting here needs its tab, even on a host.
        if self.main_window.host_mode:
            self.main_window.set_host_mode(False)
        self.main_window.tabbed_content.set_current_index(index)

    def switch_to_named_tab(self, tab_key: str) -> None:
        """Switch to a main-window tab by canonical automation key."""
        tab_map = {
            "quick_record": TabbedContentWidget.TAB_QUICK_RECORD,
            "upload": TabbedContentWidget.TAB_QUICK_RECORD,
            "walkthrough": TabbedContentWidget.TAB_WALKTHROUGH,
            "meeting": TabbedContentWidget.TAB_MEETING_MODE,
        }
        self.switch_to_tab(tab_map[tab_key])

    def switch_to_meeting_mode(self):
        self.switch_to_tab(TabbedContentWidget.TAB_MEETING_MODE)

    def update_hotkey_display(self, hotkeys: dict):
        enabled = SettingsKey.HOTKEYS_ENABLED.read(settings_manager.load_all_settings())
        if not enabled:
            record_key = cancel_key = enable_disable_key = ""
            minimize_key = walkthrough_key = screenshot_key = ""
        else:
            record_key = format_hotkey_display(
                hotkeys.get('record_toggle', config.DEFAULT_HOTKEYS['record_toggle'])
            )
            cancel_key = format_hotkey_display(
                hotkeys.get('cancel', config.DEFAULT_HOTKEYS['cancel'])
            )
            enable_disable_key = format_hotkey_display(
                hotkeys.get('enable_disable', config.DEFAULT_HOTKEYS['enable_disable'])
            )
            minimize_key = format_hotkey_display(
                hotkeys.get('minimize_tray', config.DEFAULT_HOTKEYS['minimize_tray'])
            )
            walkthrough_key = format_hotkey_display(hotkeys.get('walkthrough') or "")
            screenshot_key = format_hotkey_display(hotkeys.get('screenshot') or "")
        self.main_window.update_hotkeys(
            record_key, cancel_key, enable_disable_key, minimize_key, walkthrough_key,
            screenshot_key,
        )
        self.overlay.set_control_hotkeys(screenshot_key, walkthrough_key, cancel_key)

    def _on_check_for_updates_requested(self) -> None:
        """Manual update checks always hit GitHub."""
        if self.on_check_for_updates:
            self.on_check_for_updates()

    def on_update_check_finished(
        self,
        result: Optional[UpdateCheckResult],
        error: str = "",
        manual: bool = False,
    ) -> None:
        """Keep the update notice current; a manual check also shows the dialog.

        A failed check keeps the last result: being offline for a moment does
        not make a release found earlier go away.
        """
        if self._update_dialog is not None:
            # The open dialog's download reports against the result it shows.
            if manual:
                self._update_dialog.raise_()
                self._update_dialog.activateWindow()
            return
        if result is not None:
            self._last_update_result = result
        self._refresh_update_notice()
        if manual:
            self.show_app_update_dialog(result, error=error)

    def _refresh_update_notice(self) -> None:
        """Offer the found release in the title bar and tray, or withdraw it."""
        result = self._last_update_result
        version = ""
        if (
            result is not None
            and result.release is not None
            and shows_update_notice(result.status, settings_manager.load_all_settings())
        ):
            version = result.release.version
        self.main_window.set_update_notice(version)
        self.tray_manager.set_update_available(version)

    def show_found_update(self) -> None:
        """Open the update dialog on the release the notice offers."""
        if self._update_dialog is not None:
            self._update_dialog.raise_()
            self._update_dialog.activateWindow()
            return
        self.show_app_update_dialog(self._last_update_result)

    def show_app_update_dialog(
        self,
        result: Optional[UpdateCheckResult],
        error: str = "",
    ) -> None:
        """Open the update dialog and handle Download / Open release notes."""
        dialog = AppUpdateDialog(result, error=error, parent=self.main_window)
        self._update_dialog = dialog
        dialog.on_download_requested = self._on_update_download_requested
        dialog.on_cancel_requested = self._on_update_cancel_requested
        dialog.on_setup_requested = self._on_update_setup_requested
        try:
            dialog.exec()
            if dialog.result_action == AppUpdateDialog.RESULT_PRIMARY:
                if (
                    result is not None
                    and result.release is not None
                    and not result.can_apply
                ):
                    QDesktopServices.openUrl(QUrl(result.release.html_url))
                elif result is None:
                    QDesktopServices.openUrl(QUrl(RELEASES_PAGE_URL))
        finally:
            dialog.deleteLater()
        # exec() has returned, so the dialog is closed: a download the user
        # walked away from must not report into a dead widget.
        if self._update_dialog is dialog:
            self._update_dialog = None
        # Its opt-out boxes save the same settings as Settings → Updates.
        self._on_settings_page_changed("updates")

    def _update_work_is_busy(self) -> Optional[str]:
        return busy_work_label(
            is_recording=bool(self.is_recording),
            meeting_active=bool(self.get_meeting_active and self.get_meeting_active()),
            transcribing=bool(self.get_transcribing and self.get_transcribing()),
            component_installing=bool(
                self.get_component_installing and self.get_component_installing()
            ),
        )

    def _confirm_quit_while_busy(self) -> bool:
        busy = self._update_work_is_busy()
        if not busy:
            return True
        answer = QMessageBox.question(
            self.main_window,
            "Quit OpenWhisper?",
            f"OpenWhisper is busy with {busy}. Quitting now stops it before "
            "it finishes.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _confirm_update_while_busy(self) -> bool:
        busy = self._update_work_is_busy()
        if not busy:
            return True
        answer = QMessageBox.question(
            self.main_window,
            "Install update?",
            f"OpenWhisper is busy with {busy}. Install the update anyway? "
            "Unsaved work in that task may be lost.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_update_download_requested(self, result: UpdateCheckResult) -> None:
        if not self._confirm_update_while_busy():
            if self._update_dialog is not None:
                self._update_dialog.set_error("The update was not started.")
            return
        self._update_canceled = False
        if self.on_update_download:
            self.on_update_download(result)

    def _on_update_setup_requested(self, result: UpdateCheckResult) -> None:
        if not self._confirm_update_while_busy():
            if self._update_dialog is not None:
                self._update_dialog.set_error("The update was not started.")
            return
        self._update_canceled = False
        if self.on_update_download:
            self.on_update_download(result, True)

    def _on_update_cancel_requested(self) -> None:
        self._update_canceled = True
        if self.on_update_cancel:
            self.on_update_cancel()

    def on_update_download_progress(self, phase: str, done: int, total: int) -> None:
        """Forward installer-download progress to the open dialog."""
        if self._update_dialog is not None:
            self._update_dialog.set_progress(phase, done, total)

    def on_update_download_finished(self, path: str, error: str) -> None:
        """Start the native helper or setup exe and quit, or show the error."""
        if error:
            _report_download_error(self, error)
            return
        if self._update_canceled:
            _drop_download(self, path, "The update was canceled.")
            return

        if not self._confirm_update_while_busy():
            _drop_download(self, path, "The update was not installed. Your work is still open.")
            return

        result = self._last_update_result
        if result is not None and result.apply_mode == ApplyMode.MACOS_DMG:
            _apply_macos_download(self, path)
            return

        def _mark_restarting() -> None:
            if self._update_dialog is not None:
                self._update_dialog.set_progress(DownloadPhase.RESTARTING, 1, 1)

        outcome = execute_windows_update_handoff(path, on_restarting=_mark_restarting)
        if not outcome.launched:
            if outcome.should_abandon:
                _abandon_update(self, path)
            _fail_update(self, outcome.error_message, offer_setup=outcome.offer_setup)
            return
        self.exit_for_update()

    def _start_macos_update(self, transaction_id: str, handoff: str) -> None:
        """Start the staged app's helper, then quit once it is waiting for us."""
        def fail(message: str) -> None:
            _abandon_update(self, handoff)
            _fail_update(self, message)

        try:
            waiter = MacUpdateHelperWaiter(transaction_id)
        except Exception:
            logger.exception("Could not start the Mac update helper")
            fail("The updater could not be started.")
            return
        if self._update_dialog is not None:
            self._update_dialog.set_progress(DownloadPhase.RESTARTING, 1, 1)
        timer = QTimer(self)
        timer.setInterval(100)

        def poll() -> None:
            state = waiter.poll()
            if state is MacUpdateHelperPollResult.READY:
                timer.stop()
                self.exit_for_update()
            elif state is MacUpdateHelperPollResult.FAILED:
                timer.stop()
                fail("The updater could not be started.")

        timer.timeout.connect(poll)
        timer.start()
        self._macos_update_timer = timer

    def exit_for_update(self) -> None:
        """Leave immediately so the launched updater can replace this install.

        ``QApplication.quit()`` is only a request: Qt asks every window to
        close first and abandons the quit if one refuses. Both the open update
        dialog (busy, so it declines) and the main window (minimize-to-tray
        ignores the close) veto it, which left the app running while the
        updater waited for a process that would never exit. ``exit()`` cannot
        be vetoed.
        """
        if self._update_dialog is not None:
            self._update_dialog.mark_handed_off()
        try:
            self.main_window._force_quit = True
        except Exception as exc:
            logger.debug("Could not mark the main window for force quit: %s", exc)
        arm_handoff_watchdog()
        QApplication.instance().exit(0)

    def _on_code_change_poll(self) -> None:
        action = evaluate_code_change_poll(is_busy=bool(self._update_work_is_busy()))
        if action is CodeChangeAction.STOP_POLLING:
            self._code_change_timer.stop()
        elif action is CodeChangeAction.OFFER_RESTART:
            self.offer_restart_for_code_change()

    def offer_restart_for_code_change(self, failure: str = "") -> None:
        """Say the code changed under the running app, and offer to restart.

        Asked unprompted once per run; after Later, only a failure asks again.

        Args:
            failure: An error the change likely caused, kept under Show Details.
        """
        self._code_change_timer.stop()
        box = QMessageBox(self.main_window)
        box.setWindowTitle("Restart OpenWhisper")
        if failure:
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(
                "OpenWhisper was updated while it was running, which likely "
                "caused this error."
            )
            box.setInformativeText("Restart to finish the update, then try again.")
            box.setDetailedText(failure)
        else:
            box.setIcon(QMessageBox.Icon.Information)
            box.setText("OpenWhisper was updated while it was running.")
            box.setInformativeText(
                "Restart to finish the update. Until you do, parts of the app "
                "that haven't loaded yet may not work."
            )
        mute = None
        if not failure:
            # Only the unprompted offer can be muted; an error still explains itself.
            mute = QCheckBox("Don't show this again")
            box.setCheckBox(mute)
        restart = box.addButton("Restart now", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(restart)
        box.exec()
        if mute is not None and mute.isChecked():
            settings_manager.save_setting(
                SettingsKey.UPDATE_RESTART_PROMPT_ENABLED, False
            )
        if box.clickedButton() is restart and self._confirm_quit_while_busy():
            self.restart_app()

    def restart_app(self) -> None:
        """Close OpenWhisper and start a fresh copy of it.

        main.py relaunches on ``RESTART_EXIT_CODE`` once every data writer has
        closed. ``exit()`` because windows can veto ``quit()``; see
        :meth:`exit_for_update`.
        """
        logger.info("Restarting OpenWhisper")
        self.main_window._save_geometry()
        self.main_window._force_quit = True
        QApplication.instance().exit(RESTART_EXIT_CODE)

    def show_apply_error_if_any(self) -> None:
        """Show a leftover native-update error from the previous launch."""
        message = consume_previous_apply_error()
        if not message:
            return
        QMessageBox.warning(self.main_window, "Update failed", message)

    def show_logs_dialog(self):
        from ui_qt.dialogs.logs_dialog import show_logs_dialog

        show_logs_dialog(self.main_window, focus_export=False)

    def show_export_logs_dialog(self):
        from ui_qt.dialogs.logs_dialog import show_logs_dialog

        show_logs_dialog(self.main_window, focus_export=True)

    def open_logs_folder(self):
        from ui_qt.dialogs.logs_dialog import open_logs_directory

        open_logs_directory()

    def show_about_dialog(self):
        from services.settings import settings_manager

        channel = channel_label(detect_channel())
        status_line = ""
        result = self._last_update_result
        if result is not None:
            if (
                result.status == UpdateStatus.UPDATE_AVAILABLE
                and result.release is not None
            ):
                status_line = f"Update available: {result.release.version}"
            elif result.status == UpdateStatus.DEVELOPMENT:
                latest = result.release.version if result.release else ""
                status_line = (
                    f"Development build, newer than {latest}"
                    if latest
                    else "Development build"
                )
            else:
                status_line = "Up to date"
        status_html = (
            f"<p>Update status: {status_line}</p>" if status_line else ""
        )
        try:
            hotkeys = {
                **config.DEFAULT_HOTKEYS,
                **settings_manager.load_hotkey_settings(),
            }
            record_key = format_hotkey_display(
                hotkeys.get("record_toggle", config.DEFAULT_HOTKEYS["record_toggle"])
            )
        except Exception:
            record_key = format_hotkey_display(config.DEFAULT_HOTKEYS["record_toggle"])
        QMessageBox.about(
            self.main_window,
            "About OpenWhisper",
            "<p><b>OpenWhisper — Voice Dictation, Meetings &amp; Walkthroughs</b></p>"
            f"<p>Version {config.VERSION}<br>"
            f"Install: {channel}</p>"
            f"{status_html}"
            "<p>Fast speech-to-text running locally (Parakeet, Cohere, Whisper, "
            "Qwen3-ASR, Nemotron, Moonshine), over cloud APIs, or via a paired "
            "Remote engine.</p>"
            "<p>Highlights:<br>"
            f"&bull; Global push-to-talk or toggle dictation (record hotkey: {record_key})<br>"
            "&bull; Meeting Mode with system audio, speaker labels, live notes &amp; reports<br>"
            "&bull; Screenshot Walkthroughs with AI write-ups and PDF/Markdown export<br>"
            "&bull; AI Cleanup, Personalize (Dictionary, Snippets, Styles, Commands) &amp; Automation (Actions, Hooks, MCP)<br>"
            "&bull; Remote engine pairing &amp; Host Mode for sharing GPU transcription across computers</p>"
            '<p><a href="https://openwhisper.app/">openwhisper.app</a> · '
            '<a href="https://openwhisper.app/docs/">Documentation</a> · '
            '<a href="https://openwhisper.dev/">GitHub</a><br>'
            "Open source and free to use.</p>"
        )

    def refresh_history(self):
        self.main_window.refresh_history()

    def _on_retranscribe_requested(self, audio_path: str):
        self._request_retranscription(audio_path)

    def _on_retry_all(self, entry_ids: tuple[str, ...]) -> None:
        if self.on_retry_recordings:
            self.on_retry_recordings(entry_ids)

    def _on_cancel_retries(self) -> None:
        if self.on_cancel_retries:
            self.on_cancel_retries()

    def set_retry_progress(self, position: int, total: int) -> None:
        """Show which recording a History retry is on. Any thread."""
        self._retry_progress_changed.emit(position, total)

    def _show_retry_progress(self, position: int, total: int) -> None:
        self.main_window.history_sidebar.set_retry_progress(position, total)

    def _request_retranscription(self, audio_path: str):
        logger.info("Re-transcribe requested: %s", audio_path)
        if self.on_retranscribe:
            self.on_retranscribe(audio_path)

    def cleanup(self):
        logger.info("Starting UI Controller cleanup...")
        self._stop_meeting_check_ins()

        if self._walkthrough_paste is not None:
            self._walkthrough_paste.cancel()

        try:
            self._temporary_clipboard.cleanup()
        except Exception as e:
            logger.warning(f"Error restoring clipboard during cleanup: {e}", exc_info=True)

        try:
            self._settings_build_timer.stop()
            self._code_change_timer.stop()
            if self.cancel_animation_timer.isActive():
                self.cancel_animation_timer.stop()
        except Exception as e:
            logger.debug(f"Error stopping cancel animation timer: {e}")

        try:
            if self.overlay.timer.isActive():
                self.overlay.timer.stop()
            self.overlay.close()
        except Exception as e:
            logger.debug(f"Error closing overlay: {e}")

        try:
            self.tray_manager.hide()
            self.tray_manager.setParent(None)
        except Exception as e:
            logger.debug(f"Error hiding system tray: {e}")

        try:
            self.main_window._force_quit = True
            self.main_window.close()
        except Exception as e:
            logger.debug(f"Error closing main window: {e}")

        logger.info("UI Controller cleaned up")
