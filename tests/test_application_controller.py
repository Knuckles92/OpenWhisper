"""Controller-level tests for the extracted application controller."""

import pytest
import importlib
import logging
import sys
import tempfile
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from config import config
from services.storage.history_manager import RetryStorageFull
from services.storage.models import FAILED_RECORDING_KIND


class _BoundSignal:
    def __init__(self):
        self._handlers = []

    def connect(self, handler):
        self._handlers.append(handler)

    def emit(self, *args, **kwargs):
        for handler in list(self._handlers):
            handler(*args, **kwargs)


class _SignalDescriptor:
    def __set_name__(self, owner, name):
        self.storage_name = f"__signal_{name}"

    def __get__(self, instance, owner):
        if instance is None:
            return self
        if not hasattr(instance, self.storage_name):
            setattr(instance, self.storage_name, _BoundSignal())
        return getattr(instance, self.storage_name)


def _pyqt_signal(*_args, **_kwargs):
    return _SignalDescriptor()


class _QObject:
    def __init__(self, *_args, **_kwargs):
        pass


class _QTimer:
    def __init__(self):
        self.timeout = _BoundSignal()
        self.single_shot = False
        #: The interval of the last start(interval) call.
        self.started_ms = None

    def setTimerType(self, _timer_type):
        pass

    def setSingleShot(self, single_shot):
        self.single_shot = single_shot

    def setInterval(self, _interval):
        pass

    def isActive(self):
        return False

    def start(self, interval=None):
        if interval is not None:
            self.started_ms = interval

    def stop(self):
        pass

    @staticmethod
    def singleShot(_interval, callback):
        callback()


class _Qt:
    class TimerType:
        CoarseTimer = 1
        VeryCoarseTimer = 2


class FakeSettingsManager:
    def __init__(self):
        self.all_settings = {
            "streaming_enabled": True,
            "streaming_chunk_duration": 4.0,
            "copy_clipboard": True,
            "auto_paste": False,
            "transcript_cleanup_enabled": False,
        }
        self.saved_model_selection = None
        self.saved_hotkeys = None
        self.audio_input_device = None

    def load_model_selection(self):
        return "local_whisper"

    def save_model_selection(self, model_value):
        self.saved_model_selection = model_value

    def load_hotkey_settings(self):
        return {"record_toggle": "f1", "cancel": "f2", "enable_disable": "f3"}

    def save_hotkey_settings(self, hotkeys):
        self.saved_hotkeys = hotkeys

    def get(self, key, default=None):
        return self.all_settings.get(key, default)

    def save_setting(self, key, value):
        self.all_settings[key] = value

    def load_all_settings(self):
        return dict(self.all_settings)

    def load_settings(self, keys):
        return {key: self.all_settings[key] for key in keys if key in self.all_settings}


class FakeRecorder:
    def __init__(self, device_id=None):
        self.device_id = device_id
        self.is_recording = False
        self.audio_level_callback = None
        self.streaming_callback = None
        self.device_switch_callback = None
        self.cleaned_up = False
        self.last_start_error = None
        self.start_should_fail = False
        self.capture_canceled = False

    @classmethod
    def from_settings(cls):
        # The controller's settings module is the stub holding the fake store.
        settings_manager = sys.modules["services.settings"].settings_manager
        return cls(device_id=settings_manager.audio_input_device)

    def set_audio_level_callback(self, callback):
        self.audio_level_callback = callback

    def set_streaming_callback(self, callback):
        self.streaming_callback = callback

    def start_recording(self):
        if self.start_should_fail:
            self.is_recording = False
            self.last_start_error = self.last_start_error or "No audio device available"
            return False
        self.is_recording = True
        self.capture_canceled = False
        return True

    def stop_recording(self):
        self.is_recording = False
        return True

    def wait_for_stop_completion(self):
        return True

    def has_recording_data(self):
        return True

    def save_recording(self, *, allow_incomplete=False):
        Path(config.RECORDED_AUDIO_FILE).write_bytes(b"x" * 256)
        return True

    def get_recording_duration(self):
        return 12.5

    def clear_recording_data(self):
        pass

    def cancel_recording(self):
        self.capture_canceled = True
        self.stop_recording()
        self.clear_recording_data()

    def cleanup(self):
        self.cleaned_up = True


class FakeHotkeyManager:
    def __init__(self, hotkeys):
        self.hotkeys = hotkeys
        self.callbacks = {}
        self.rehook_called = False
        self.cleaned_up = False
        self.record_mode = None
        self.dynamic_hotkeys = {}
        self.dynamic_callbacks = {}

    def set_callbacks(self, **callbacks):
        self.callbacks = callbacks

    def set_record_mode(self, mode):
        self.record_mode = mode

    def set_dynamic_hotkeys(self, namespace, hotkeys, callback):
        self.dynamic_hotkeys[namespace] = hotkeys
        self.dynamic_callbacks[namespace] = callback
        if namespace == "profile":
            self.set_profile_hotkeys(hotkeys, callback)

    def set_profile_hotkeys(self, hotkeys, callback):
        self.profile_hotkeys = hotkeys
        self.profile_callback = callback

    def set_capture_suspended(self, suspended):
        self.capture_suspended = suspended

    def update_hotkeys(self, hotkeys):
        self.hotkeys = hotkeys

    def rehook(self):
        self.rehook_called = True

    def cleanup(self):
        self.cleaned_up = True


class FakeLocalBackend:
    def __init__(self, model_name=None, load=True, **_kwargs):
        self.model_name = model_name or "base"
        self.device_info = "cpu"
        self.device = "cpu"
        self.is_transcribing = False
        self.cleaned_up = False
        self.is_model_missing = False
        self.last_loaded_model = self.model_name
        self.gpu_fallback_note = None
        self.gpu_fallback_cause = None
        self.load_deferred = not load
        self.model = None if not load else object()

    def is_available(self):
        if self.load_deferred:
            return False
        return not self.is_model_missing

    def transcribe(self, audio_path):
        return f"local:{audio_path}"

    def cancel_transcription(self):
        self.is_transcribing = False

    def reload_model(self, model_name=None):
        if model_name:
            self.model_name = model_name
        self.device_info = "cpu-reloaded"
        # Mirrors a successful cache-only load, which resets fallback state
        self.is_model_missing = False
        self.load_deferred = False
        self.model = object()
        self.last_loaded_model = self.model_name
        self.gpu_fallback_note = None
        self.gpu_fallback_cause = None

    def cleanup(self):
        self.cleaned_up = True


class FakeOpenAIBackend:
    #: A test sets this to make every file one this backend splits.
    split_size_mb = None
    on_progress = None

    def __init__(self, model_type):
        self.model_type = model_type
        self.is_transcribing = False
        self.cleaned_up = False

    def is_available(self):
        return True

    def large_file_size_mb(self, _audio_path):
        return self.split_size_mb

    def transcribe(self, audio_path):
        if self.split_size_mb is None:
            return f"api:{audio_path}"
        self.on_progress("Transcribing 2 chunks...", True)
        return "api chunks"

    def cancel_transcription(self):
        self.is_transcribing = False

    def cleanup(self):
        self.cleaned_up = True


class FakeStreamingTranscriber:
    def __init__(self, backend, chunk_duration_sec, overlap_sec=0.75):
        self.backend = backend
        self.chunk_duration_sec = chunk_duration_sec
        self.overlap_sec = overlap_sec
        self.cleaned_up = False
        self.started = False

    def feed_audio(self, _audio):
        pass

    def start_streaming(self, sample_rate, callback, *, wait_for_host=None):
        self.started = True
        self.sample_rate = sample_rate
        self.callback = callback

    def stop_streaming(self):
        return "partial text"

    def cleanup(self):
        self.cleaned_up = True


class FakeNativeStreamingTranscriber:
    def __init__(self, backend, update_interval_sec=None):
        self.backend = backend
        self.update_interval_sec = update_interval_sec
        self.cleaned_up = False
        self.started = False

    def feed_audio(self, _audio):
        pass

    def start_streaming(self, sample_rate, callback, *, wait_for_host=None):
        self.started = True
        self.sample_rate = sample_rate
        self.callback = callback

    def stop_streaming(self):
        return "native partial text"

    def cleanup(self):
        self.cleaned_up = True


class FakeExecutor:
    def __init__(self):
        self.submissions = []
        self.shutdown_called = False

    def submit(self, fn, *args):
        if fn.__name__ in ("_persist_history", "_preserve_failed_audio", "_save_failed_recording", "recover_recordings"):
            fn(*args)
            return types.SimpleNamespace()
        self.submissions.append((fn, args))
        return types.SimpleNamespace()

    def shutdown(self, wait=True, cancel_futures=False):
        self.shutdown_called = True


class FakeHistoryManager:
    def __init__(self):
        self.entries = []
        self.preserved = []

    def add_entry(self, **kwargs):
        self.entries.append(kwargs)
        return types.SimpleNamespace(audio_file="retained.wav")

    def preserve_recording(self, source_path):
        self.preserved.append(source_path)
        return "recording_recovered.wav"

    def failed_recording_for_path(self, audio_path):
        return None


class FakeKeyboard:
    def __init__(self):
        self.sent = []
        self.written = []

    def send(self, keys):
        self.sent.append(keys)

    def write(self, text):
        self.written.append(text)


class FakePyperclip:
    def __init__(self):
        self.copied = []

    def copy(self, text):
        self.copied.append(text)


class DummyOverlay:
    STATE_STT_ENABLE = "stt_on"
    STATE_STT_DISABLE = "stt_off"
    STATE_LARGE_FILE_SPLITTING = "splitting"

    def __init__(self):
        self.large_file_info = None
        self.shown_states = []
        self.hands_free = False
        self.language = ""
        self.captions = []

    def set_large_file_info(self, file_size_mb):
        self.large_file_info = file_size_mb

    def show_at_cursor(self, state):
        self.shown_states.append(state)

    def set_hands_free(self, on):
        self.hands_free = on

    def set_recording_destination(self, destination):
        self.recording_destination = destination

    def set_target_title(self, title):
        self.target_title = title

    def set_language(self, code):
        self.language = code

    def show_caption(self, text):
        self.captions.append(text)


class DummyTabbedContent:
    def set_recording_state(self, _is_recording, _tab_index):
        pass


class DummyMainWindow:
    def __init__(self):
        self.is_recording = False
        self.partial_updates = []
        self.tabbed_content = DummyTabbedContent()
        self.tray_visibility_toggles = 0
        self.recording_state_updates = []

    def _update_recording_state(self):
        self.recording_state_updates.append(self.is_recording)

    def set_partial_transcription(self, text, is_final):
        self.partial_updates.append((text, is_final))

    def clear_partial_transcription(self):
        pass

    def minimize_to_tray(self):
        self.minimized_to_tray = True

    def toggle_tray_visibility(self):
        self.tray_visibility_toggles += 1

    def refresh_past_meetings(self):
        pass


class DummyUIController:
    def __init__(self):
        self.main_window = DummyMainWindow()
        self.overlay = DummyOverlay()
        self.is_recording = False
        self.positions = []
        self.statuses = []
        self.notices = []
        self.ambient_statuses = []
        self.device_infos = []
        self.device_ready_states = []
        self.engine_busy_states = []
        self.hotkeys = None
        self.refreshed_history = False
        self.transcription_text = None
        self.overlay_result = None
        self.transcription_error = None
        self.transcription_raw = None
        self.stats = None
        self.cleaned_up = False
        self.copied = []
        self.copy_succeeds = True
        self.clipboard_stage_needs_restore = True
        self.clipboard_restore_unavailable = False
        self.clipboard_stages = []
        self.clipboard_restores = []
        self.clipboard_commits = []
        self.clipboard_prefetches = 0
        self.clipboard_prefetch_discards = 0
        self.streaming_overlay_shown = 0
        self.streaming_overlay_hidden = 0
        self.consent_requests = []
        self.consent_result = "cancel"
        self.settings_dialog_opened_with = None
        self.model_manager_refreshes = 0
        self.download_started = []
        self.download_progress = []
        self.download_finished = []
        self.batch_planned = []
        self.batch_finished = []
        self.deleted_models = []
        self.component_progress_events = []
        self.component_state_changes = 0
        self.component_install_results = []
        self.meeting_states = []
        self.meeting_statuses = []
        self.meeting_errors = []
        self.meeting_servers = []
        self.meeting_guest_links = []
        self.meeting_consent_requests = 0
        self.meeting_consent_result = False
        self.platform_ack_requests = 0
        self.platform_ack_result = True
        self.meeting_recovery_requests = []
        self.meeting_recovery_scan_errors = []
        self.meeting_call_offers = []
        self.meeting_call_offers_withdrawn = []
        self.meeting_call_auto_starts = []
        self.meeting_call_end_graces = []
        self.meeting_call_end_grace_cancellations = []
        self.update_checks = []
        self.update_download_progress_events = []
        self.update_download_results = []
        self.on_record_start = None
        self.large_file_states = []
        self.batch_progress_events = []
        self.batch_item_events = []
        self.batch_item_transcripts = []
        self.flow_calls = []

    def paste_latest_walkthrough(self, target):
        pass

    def set_batch_progress(self, position, total, source_name):
        self.batch_progress_events.append((position, total, source_name))

    def set_retry_progress(self, position, total):
        self.retry_progress = (position, total)

    def set_batch_item_finished(self, position, success, transcript=""):
        self.batch_item_events.append((position, success))
        self.batch_item_transcripts.append(transcript)

    def set_transcription_position(self, fraction):
        self.positions.append(fraction)

    def show_large_file_state(self, file_size_mb):
        self.large_file_states.append(file_size_mb)
        self.overlay.set_large_file_info(file_size_mb)
        self.overlay.show_at_cursor(self.overlay.STATE_LARGE_FILE_SPLITTING)

    def start_recording(self):
        """Mirror UIController.start_recording, including refusal rollback."""
        self.is_recording = True
        if not self.main_window.is_recording:
            self.main_window.is_recording = True
            self.main_window._update_recording_state()
        if self.on_record_start and self.on_record_start() is False:
            self.is_recording = False
            self.main_window.is_recording = False
            self.main_window._update_recording_state()
            return False
        return True

    def show_hf_consent_dialog(self, model_name, policy, env_blocked=False):
        self.consent_requests.append((model_name, policy, env_blocked))
        return self.consent_result

    def show_required_runtime_dialog(self, model_name, component_id):
        return False

    def show_gpu_runtime_dialog(self, model_name, gpu_component, cpu_component):
        return None

    def on_meeting_state_changed(self, payload):
        self.meeting_states.append(payload)

    def set_meeting_status(self, status):
        self.meeting_statuses.append(status)

    def on_meeting_error(self, message):
        self.meeting_errors.append(message)

    def on_meeting_server_started(self, payload):
        self.meeting_servers.append(payload)

    def copy_meeting_guest_link(self, url):
        self.meeting_guest_links.append(url)

    def show_meeting_consent_dialog(self):
        self.meeting_consent_requests += 1
        return self.meeting_consent_result

    def ensure_meeting_start_readiness(self):
        self.platform_ack_requests += 1
        return "auto" if self.platform_ack_result else None

    def ensure_meeting_platform_ack(self):
        self.platform_ack_requests += 1
        return self.platform_ack_result

    def show_meeting_recovery_dialog(self, meetings, on_finalize, on_discard):
        self.meeting_recovery_requests.append(meetings)

    def show_meeting_recovery_scan_error(self, message, on_retry):
        self.meeting_recovery_scan_errors.append((message, on_retry))

    def on_meeting_call_detected(self, candidate, offer_id):
        self.meeting_call_offers.append((candidate, offer_id))

    def on_meeting_call_offer_withdrawn(self, offer_id):
        self.meeting_call_offers_withdrawn.append(offer_id)

    def on_meeting_call_auto_started(self, candidate):
        self.meeting_call_auto_starts.append(candidate)

    def on_meeting_call_end_grace_started(self, app_label, grace_s):
        self.meeting_call_end_graces.append((app_label, grace_s))

    def on_meeting_call_end_grace_cancelled(self, reason):
        self.meeting_call_end_grace_cancellations.append(reason)

    def on_update_check_finished(self, result, error, manual):
        self.update_checks.append((result, error, manual))

    def on_update_download_progress(self, phase, done, total):
        self.update_download_progress_events.append((phase, done, total))

    def on_update_download_finished(self, path, error):
        self.update_download_results.append((path, error))

    def refresh_model_views(self):
        self.model_manager_refreshes += 1

    def on_component_progress(self, component_id, phase, done, total):
        self.component_progress_events.append((component_id, phase, done, total))

    def on_component_state_changed(self):
        self.component_state_changes += 1

    def on_component_install_finished(self, component_id, success, message):
        self.component_install_results.append((component_id, success, message))

    def on_model_download_started(self, model_name):
        self.download_started.append(model_name)

    def on_model_download_progress(self, model_name, done, total):
        self.download_progress.append((model_name, done, total))

    def on_model_download_finished(self, model_name, success):
        self.download_finished.append((model_name, success))

    def on_model_batch_planned(self, model_names):
        self.batch_planned = list(model_names)

    def on_model_batch_finished(self, completed, planned):
        self.batch_finished.append((completed, planned))

    def on_model_deleted(self, model_name, success, error):
        self.deleted_models.append((model_name, success, error))

    def open_settings_dialog(self, focus_hf_policy=False):
        self.settings_dialog_opened_with = focus_hf_policy

    def update_hotkey_display(self, hotkeys):
        self.hotkeys = hotkeys

    def on_dictation_started(self, profile):
        self.recording_profile = profile

    def set_status(self, status):
        self.statuses.append(status)

    def show_notice(self, text, done=False):
        self.notices.append((text, done))

    def show_transcription_retry_failure(self, text):
        self.show_notice(text)

    def set_ambient_status(self, status):
        self.ambient_statuses.append(status)

    def set_device_info(self, device_info, ready=None):
        self.device_infos.append(device_info)
        self.device_ready_states.append(ready)

    def set_remote_link(self, link):
        self.remote_link = link

    def set_remote_clients(self, clients):
        self.remote_clients = clients

    def set_engine_busy(self, busy):
        self.engine_busy_states.append(busy)
        if not busy:
            self.refresh_model_views()

    def update_audio_levels(self, _levels):
        pass

    def update_streaming_text(self, _text, _is_final):
        pass

    def show_streaming_overlay(self):
        self.streaming_overlay_shown += 1

    def hide_streaming_overlay(self):
        self.streaming_overlay_hidden += 1

    def clear_transcription_stats(self):
        self.stats = None

    def show_dictation_result(self, text):
        self.overlay_result = text

    def set_transcript(self, text, raw=None):
        self.transcription_text = text
        self.transcription_raw = raw

    def show_transcription_error(self, message):
        self.transcription_error = message

    def copy_to_clipboard(self, text):
        if not self.copy_succeeds:
            return False
        self.copied.append(text)
        return True

    def prefetch_clipboard_snapshot(self):
        self.clipboard_prefetches += 1

    def discard_clipboard_prefetch(self):
        self.clipboard_prefetch_discards += 1

    def stage_transcript_for_paste(self, text, restore=True):
        if not self.copy_succeeds:
            return types.SimpleNamespace(
                written=False,
                lease=None,
                restore_unavailable=False,
            )
        self.copied.append(text)
        stage = types.SimpleNamespace(
            written=True,
            lease=object() if restore and self.clipboard_stage_needs_restore else None,
            restore_unavailable=restore and self.clipboard_restore_unavailable,
        )
        self.clipboard_stages.append((text, stage))
        return stage

    def schedule_clipboard_restore(self, stage):
        self.clipboard_restores.append(stage)
        return True

    def commit_transcript_clipboard(self, stage, text):
        self.clipboard_commits.append((stage, text))
        if not self.copy_succeeds:
            return False
        self.copied.append(text)
        return True

    def set_transcription_stats(self, transcription_time, audio_duration, file_size, cleanup_time=None,
                                remote=None):
        self.stats = (transcription_time, audio_duration, file_size)
        self.cleanup_time = cleanup_time
        self.remote_timing = remote

    def refresh_history(self):
        self.refreshed_history = True

    def hide_overlay(self):
        pass

    # Personalization hooks; each records what it was asked so a test can check
    # the controller's wiring without the real widgets.
    def toggle_scratchpad(self):
        self.flow_calls.append(("toggle_scratchpad",))

    def insert_into_scratchpad(self, text):
        self.flow_calls.append(("insert_into_scratchpad", text))
        return False

    def cycle_dictation_language(self):
        self.flow_calls.append(("cycle_dictation_language",))

    def paste_last_original(self):
        self.flow_calls.append(("paste_last_original",))

    def set_hands_free(self, on):
        self.flow_calls.append(("set_hands_free", on))
        self.overlay.set_hands_free(on)

    def on_recording_device_switched(self, old, new):
        self.flow_calls.append(("on_recording_device_switched", old, new))

    def on_dictionary_term_learned(self, term):
        self.flow_calls.append(("on_dictionary_term_learned", term))

    def show_stats(self):
        self.flow_calls.append(("show_stats",))

    def populate_language_menu(self, menu):
        self.flow_calls.append(("populate_language_menu", menu))

    def capture_selection(self, callback, *, timeout_ms=None):
        self.flow_calls.append(("capture_selection", timeout_ms))
        callback("")

    def on_settings_changed(self, kind):
        # Replaced by the controller's handler in _setup_ui_callbacks.
        pass

    def cleanup(self):
        self.cleaned_up = True


def _install_module_stubs(settings_manager, history_manager, keyboard, db_state):
    qtcore_module = types.ModuleType("PyQt6.QtCore")
    qtcore_module.QObject = _QObject
    qtcore_module.QTimer = _QTimer
    qtcore_module.Qt = _Qt
    qtcore_module.pyqtSignal = _pyqt_signal

    pyqt_module = types.ModuleType("PyQt6")

    # Constants holder with no behavior, safe to expose for real (imported
    # before patch.dict swaps the transcriber package for the stub).
    from transcriber import GpuFallbackCause as _RealGpuFallbackCause

    transcriber_module = types.ModuleType("transcriber")
    from pathlib import Path
    transcriber_module.__path__ = [str(Path(__file__).resolve().parents[1] / "transcriber")]
    transcriber_module.TranscriptionBackend = object
    transcriber_module.GpuFallbackCause = _RealGpuFallbackCause
    transcriber_module.LocalWhisperBackend = FakeLocalBackend
    transcriber_module.OpenAIBackend = FakeOpenAIBackend

    recorder_module = types.ModuleType("services.audio.recorder")
    recorder_module.AudioRecorder = FakeRecorder

    hotkey_module = types.ModuleType("services.input.hotkey_manager")
    hotkey_module.HotkeyManager = FakeHotkeyManager
    hotkey_module.send_paste = lambda: keyboard.send("ctrl+v")
    hotkey_module.is_accessibility_trusted = lambda: True
    # Keep the Qt focus-window hotkey fallback out of the headless test path.
    hotkey_module.USE_PYNPUT_BACKEND = False
    from services.input.hotkey_manager import parse_hotkey, format_hotkey
    hotkey_module.parse_hotkey = parse_hotkey
    hotkey_module.format_hotkey = format_hotkey

    from services import settings as real_settings
    import inspect

    settings_module = types.ModuleType("services.settings")
    settings_module.__dict__.update(vars(real_settings))
    settings_module.settings_manager = settings_manager
    _RealHFPolicy = real_settings.HuggingFaceAccessPolicy

    def _with_fake_settings(resolver):
        return lambda settings=None: resolver(
            settings if settings is not None else settings_manager.load_all_settings()
        )

    # Keep the real settings contract, but resolve omitted snapshots through
    # this controller's fake store rather than the process-wide singleton.
    for name, resolver in vars(real_settings).items():
        if name.startswith("resolve_") and callable(resolver):
            if tuple(inspect.signature(resolver).parameters) == ("settings",):
                setattr(settings_module, name, _with_fake_settings(resolver))

    from services.speech.hf_access import (
        AccessDecision as _RealAccessDecision,
        ConsentAction as _RealConsentAction,
        describe_model_download_error as _real_describe_download_error,
    )

    hf_access_module = types.ModuleType("services.speech.hf_access")
    hf_access_module.AccessDecision = _RealAccessDecision
    hf_access_module.ConsentAction = _RealConsentAction
    hf_access_module.describe_model_download_error = _real_describe_download_error
    hf_access_module.resolve_model_repo = lambda name: name
    hf_access_module.download_model_files = (
        lambda name, progress_callback=None, **kwargs: f"/cache/{name}"
    )
    hf_access_module.delete_model_from_cache = lambda name: None
    hf_access_module.is_hf_hub_offline_env_set = lambda: False
    hf_access_module.is_model_cached = lambda name: True
    # Inert coordinator: never grants downloads, never touches disk/network.
    hf_access_module.hf_access_coordinator = types.SimpleNamespace(
        begin_request=lambda model: True,
        end_request=lambda model: None,
        evaluate_access=lambda model, consume_grant=True: (
            _RealAccessDecision.NEEDS_CONSENT
        ),
        grant_once=lambda model: None,
        get_policy=lambda: _RealHFPolicy.ASK,
        set_policy=lambda policy: None,
        claim_batch=lambda models: [],
    )

    history_module = types.ModuleType("services.storage.history_manager")
    history_module.history_manager = history_manager
    history_module.RetryStorageFull = RetryStorageFull

    streaming_module = types.ModuleType("services.speech.streaming_transcriber")
    streaming_module.StreamingTranscriber = FakeStreamingTranscriber
    streaming_module.NativeStreamingTranscriber = FakeNativeStreamingTranscriber
    from services.speech.streaming_transcriber import (
        append_preview_text as _append_preview_text,
    )
    streaming_module.append_preview_text = _append_preview_text

    database_module = types.ModuleType("services.storage.database")
    database_module.db = types.SimpleNamespace(
        close=lambda: db_state.__setitem__("closed", True),
        ensure_initialized=lambda: None,
    )

    keyboard_module = types.ModuleType("keyboard")
    keyboard_module.send = keyboard.send
    keyboard_module.write = keyboard.write

    return {
        "PyQt6": pyqt_module,
        "PyQt6.QtCore": qtcore_module,
        "transcriber": transcriber_module,
        "services.audio.recorder": recorder_module,
        "services.input.hotkey_manager": hotkey_module,
        "services.settings": settings_module,
        "services.speech.hf_access": hf_access_module,
        "services.storage.history_manager": history_module,
        "services.speech.streaming_transcriber": streaming_module,
        "services.storage.database": database_module,
        "keyboard": keyboard_module,
    }


class _LoadedModules:
    """A meta path entry that finds nothing; it notes what gets loaded."""

    def __init__(self):
        self.names = []

    def find_spec(self, name, path=None, target=None):
        self.names.append(name)
        return None


@contextmanager
def _stubbed_modules(module_stubs, reimport):
    """Run the block with the stubs in sys.modules and ``reimport`` unloaded.

    Importing ``reimport`` inside the block binds the stubs. Leaving it puts
    back sys.modules and also what the block's imports bound on packages:
    loading ``pkg.mod`` sets the attribute ``pkg.mod``, which patch.dict leaves
    behind. ``from pkg import mod`` reads that attribute, so later tests would
    get this block's copy from it and another from ``from pkg.mod import
    name``, and a patch on one would never reach the other.
    """
    # Import them for real first, so only they bind the stubs. Otherwise every
    # module that nothing has imported yet binds them too, and that set
    # depends on which other test files were collected.
    for name in reimport:
        importlib.import_module(name)
    loaded = _LoadedModules()
    sys.meta_path.insert(0, loaded)
    try:
        with patch.dict(sys.modules, module_stubs):
            for name in reimport:
                sys.modules.pop(name, None)
            yield
    finally:
        sys.meta_path.remove(loaded)
        # Noted as they load, not read from sys.modules at the end: a
        # patch.dict nested in a test has already dropped what it imported.
        for name in loaded.names:
            package_name, _, child = name.rpartition(".")
            package = sys.modules.get(package_name)
            bound = getattr(package, "__dict__", {}).get(child)
            current = sys.modules.get(name)
            if getattr(bound, "__name__", None) == name and bound is not current:
                if current is None:
                    delattr(package, child)
                else:
                    setattr(package, child, current)


def test_stubbed_modules_leave_no_copies_on_their_packages(tmp_path, monkeypatch):
    package_dir = tmp_path / "stub_swap_probe"
    package_dir.mkdir()
    for name in ("__init__", "reimported", "first_loaded", "nested"):
        (package_dir / f"{name}.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    package = importlib.import_module("stub_swap_probe")
    original = importlib.import_module("stub_swap_probe.reimported")
    try:
        with _stubbed_modules({}, ["stub_swap_probe.reimported"]):
            assert importlib.import_module("stub_swap_probe.reimported") is not original
            importlib.import_module("stub_swap_probe.first_loaded")
            with patch.dict(sys.modules):
                importlib.import_module("stub_swap_probe.nested")

        assert package.reimported is original is sys.modules["stub_swap_probe.reimported"]
        assert "stub_swap_probe.first_loaded" not in sys.modules
        assert not hasattr(package, "first_loaded")
        assert not hasattr(package, "nested")
    finally:
        del sys.modules["stub_swap_probe"], sys.modules["stub_swap_probe.reimported"]


class TestApplicationController:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        self.settings = FakeSettingsManager()
        self.history_manager = FakeHistoryManager()
        self.keyboard = FakeKeyboard()
        self.db_state = {"closed": False}

        self.temp_dir = tempfile.TemporaryDirectory()
        monkeypatch.setattr(
            config, "RECORDED_AUDIO_FILE",
            str(Path(self.temp_dir.name) / "recorded_audio.wav"),
        )

        # Load the adapter and its cache for real before the stubs go in, so
        # the controller uses these copies, with model_dir patched, rather
        # than ones it would import under the stubs when no other test file
        # has loaded them.
        importlib.import_module("transcriber.optional_backend")
        importlib.import_module("services.local_asr.process")
        importlib.import_module("services.audio.isolated")
        speech_cache = importlib.import_module("services.local_asr.cache")
        monkeypatch.setattr(
            speech_cache, "model_dir",
            lambda key: Path(self.temp_dir.name) / "speech-models" / key,
        )

        module_stubs = _install_module_stubs(
            self.settings,
            self.history_manager,
            self.keyboard,
            self.db_state,
        )
        reimport = [
            "services.runtime",
            "services.runtime.hotkeys",
            "services.runtime.streaming",
            "services.runtime.transcription",
            # Without this, the real import leaves MeetingRuntime bound to
            # the REAL settings_manager, so consent-dependent tests read the
            # process-wide store instead of the fake.
            "services.runtime.meeting",
            "services.runtime.updater",
            "services.runtime.models",
            "services.runtime.components",
            "services.runtime.remote",
            "services.application_controller",
        ]
        # One block owns the stubs, so a failed setup still removes them; a
        # stub services.settings left behind fails every later test.
        with self.temp_dir, _stubbed_modules(module_stubs, reimport):
            self.app_controller_module = importlib.import_module("services.application_controller")
            self.updater_module = importlib.import_module("services.runtime.updater")
            self.models_module = importlib.import_module("services.runtime.models")
            self.components_module = importlib.import_module("services.runtime.components")
            self.hotkeys_runtime_module = importlib.import_module("services.runtime.hotkeys")
            monkeypatch.setattr(
                self.hotkeys_runtime_module.HotkeyRuntime,
                "setup_hook_watchdog",
                lambda _self: None,
            )
            yield

    def _create_controller(self):
        controller = self.app_controller_module.ApplicationController(DummyUIController())
        controller.executor.shutdown(wait=False)
        controller.executor = FakeExecutor()
        controller._startup_executor.shutdown(wait=True)
        controller._startup_executor = FakeExecutor()
        controller.persistence_executor = FakeExecutor()
        # notify_main_ui_ready queues work here. On the real pool it can
        # outlive the test and still be importing once the stubs are gone.
        controller.component_executor.shutdown(wait=True)
        controller.component_executor = FakeExecutor()
        return controller

    def test_backup_reservation_blocks_capture_jobs_and_meetings(self):
        controller = self._create_controller()
        controller._startup_database_ready = True
        enabled = [True]
        central = types.SimpleNamespace(
            isEnabled=lambda: enabled[0],
            setEnabled=lambda value: enabled.__setitem__(0, value),
        )
        controller.ui_controller.main_window.centralWidget = lambda: central
        assert controller._acquire_backup() is None
        assert enabled == [False]
        assert controller.transcription_runtime.start_recording() is False
        assert controller.transcription_runtime._claim_job() is False
        controller.meeting_runtime.start_meeting(cloud_enabled=False)
        assert not controller.meeting_runtime.is_claimed
        with pytest.raises(RuntimeError, match="backup"):
            controller.transcribe_clip("unused.wav")
        controller._release_backup()
        assert enabled == [True]
        assert controller._backup_in_progress is False
        assert controller.transcription_runtime._claim_job() is True
        controller.transcription_runtime._finish_job()

    def test_backup_waits_for_startup_recovery_and_active_work(self):
        from concurrent.futures import Future

        controller = self._create_controller()
        assert "starting" in controller._acquire_backup()
        controller._startup_database_ready = True
        controller._startup_recovery_future = Future()
        assert "recovery" in controller._acquire_backup()
        controller._startup_recovery_future.set_result(None)
        controller.recorder.is_recording = True
        assert "recording" in controller._acquire_backup()
        controller.recorder.is_recording = False
        controller.transcription_runtime._job_active = True
        assert "transcription" in controller._acquire_backup()
        controller.transcription_runtime._job_active = False
        controller.meeting_runtime._starting = True
        assert "meeting" in controller._acquire_backup()
        assert not controller._backup_in_progress

    def test_backup_waits_for_a_rule_dictation_in_settings(self):
        controller = self._create_controller()
        controller._startup_database_ready = True
        central = types.SimpleNamespace(isEnabled=lambda: True, setEnabled=Mock())
        controller.ui_controller.main_window.centralWidget = lambda: central
        rules = types.SimpleNamespace(dictation_state="recording")
        controller.ui_controller._settings_dialog = types.SimpleNamespace(cleanup_rules=rules)
        assert "cleanup rule" in controller._acquire_backup()
        rules.dictation_state = "transcribing"
        assert "cleanup rule" in controller._acquire_backup()
        assert controller._backup_in_progress is False
        rules.dictation_state = "idle"
        assert controller._acquire_backup() is None
        controller._release_backup()

    def test_walkthrough_library_edit_leaves_dictation_free(self):
        """A redone write-up runs an agent for minutes; the hotkey must still dictate."""
        controller = self._create_controller()
        controller.walkthrough_executor.shutdown(wait=False)
        controller._startup_database_ready = True
        central = types.SimpleNamespace(isEnabled=lambda: True, setEnabled=Mock())
        controller.ui_controller.main_window.centralWidget = lambda: central
        ui = controller.ui_controller
        assert ui.submit_walkthrough_library.__self__ is controller.walkthrough_executor

        assert ui.acquire_walkthrough_library() is None
        central.setEnabled.assert_not_called()
        assert controller._backup_in_progress is False
        assert controller.transcription_runtime._claim_job() is True
        controller.transcription_runtime._finish_job()
        # It still shuts out a backup and a second edit until released.
        assert "walkthrough" in controller._acquire_backup()
        assert "other walkthrough" in ui.acquire_walkthrough_library()
        ui.release_walkthrough_library()
        assert controller._acquire_backup() is None
        assert "backup" in ui.acquire_walkthrough_library()
        controller._release_backup()

    def test_walkthrough_library_waits_for_a_walkthrough_job(self):
        from services.speech.dictation_pipeline import DictationJob, JobMode

        controller = self._create_controller()
        controller.walkthrough_executor.shutdown(wait=False)
        controller._startup_database_ready = True
        runtime = controller.transcription_runtime
        assert runtime._claim_job(DictationJob(mode=JobMode.WALKTHROUGH)) is True
        assert "transcribed" in controller._acquire_walkthrough_library()
        runtime._finish_job()
        assert runtime._claim_job(DictationJob(mode=JobMode.DICTATION)) is True
        assert controller._acquire_walkthrough_library() is None
        runtime._finish_job()

    def test_a_walkthrough_write_up_holds_the_library_but_not_dictation(self):
        import threading

        controller = self._create_controller()
        controller.walkthrough_executor.shutdown(wait=False)
        controller._startup_database_ready = True
        runtime = controller.transcription_runtime
        runtime._write_up_cancel = threading.Event()

        assert "walkthrough" in controller._acquire_backup()
        assert "write-up" in controller._acquire_walkthrough_library()
        assert runtime._claim_job() is True
        runtime._finish_job()
        # The user's Cancel with nothing recorded or transcribed stops it.
        controller.cancel()
        assert runtime._write_up_cancel.is_set()

    def test_backup_restore_only_requests_restart_after_success(self):
        exits = []
        controller = self._create_controller()
        qt_widgets = types.ModuleType("PyQt6.QtWidgets")
        qt_widgets.QApplication = types.SimpleNamespace(exit=exits.append)
        with patch.dict(sys.modules, {"PyQt6.QtWidgets": qt_widgets}):
            controller._on_restore_staged("", "Failed validation")
            assert not exits
            controller._on_restore_staged("test.owbackup", "")
        assert exits == [73]

    def test_backup_pauses_client_sync_and_host_requests_and_releases_both(self):
        from contextlib import contextmanager

        controller = self._create_controller()
        events = []

        @contextmanager
        def pause(name):
            events.append(f"enter {name}")
            try:
                yield
            finally:
                events.append(f"leave {name}")

        controller.record_sync = types.SimpleNamespace(paused_for_backup=lambda: pause("client"))
        controller.remote_engine = types.SimpleNamespace(paused_records_for_backup=lambda: pause("host"))
        with pytest.raises(ValueError, match="disk full"):
            with controller._backup_record_context():
                events.append("backup")
                raise ValueError("disk full")
        assert events == ["enter client", "enter host", "backup", "leave host", "leave client"]

    def test_model_switch_updates_backend_and_device_info(self):
        controller = self._create_controller()

        controller.on_model_changed("API")
        assert controller._current_model_name == "api"
        assert self.settings.saved_model_selection == "api"
        assert controller.ui_controller.device_infos[-1] == ""

        controller.on_model_changed("Local Whisper")
        assert controller._current_model_name == "local_whisper"
        assert controller.ui_controller.device_infos[-1] == "cpu"

    def test_a_paired_computer_switches_this_one_to_another_model(self):
        controller = self._create_controller()
        # The main window selects a backend through its tabs, which report
        # the change back as a model change.
        controller.ui_controller.select_transcription_backend = controller.on_model_changed
        controller.meeting_active = True
        with pytest.raises(RuntimeError, match="running a meeting"):
            controller.remote.switch_engine_for_client("nemotron", "nemotron-3.5", "laptop")
        assert controller._current_model_name == "local_whisper"
        controller.meeting_active = False

        controller.remote.switch_engine_for_client("nemotron", "nemotron-3.5", "laptop")
        assert controller._current_model_name == "nemotron"
        assert self.settings.saved_model_selection == "nemotron"
        assert self.settings.all_settings["local_asr_models"] == {"nemotron": "nemotron-3.5"}
        # The reload is queued, so the host keeps its client waiting.
        assert not controller._engine_settled()
        controller._reload_timer.timeout.emit()
        assert controller.ui_controller.statuses[-1] == "Switching to Nemotron 3.5 ASR 0.6B for laptop..."
        assert controller._reload_in_flight and not controller._engine_settled()
        controller._reload_in_flight = False
        assert controller._engine_settled()

    def test_reload_whisper_model_runs_in_background_and_reports(self):
        controller = self._create_controller()

        # Scheduling only arms the debounce timer; nothing runs yet.
        controller.reload_whisper_model()
        assert len(controller.executor.submissions) == 0

        # Debounce fires -> work is submitted to the executor, combos go busy.
        controller._reload_timer.timeout.emit()
        assert controller._reload_in_flight
        assert controller.ui_controller.engine_busy_states[-1] == True
        assert len(controller.executor.submissions) == 1

        # Run the worker exactly as the real executor would.
        fn, args = controller.executor.submissions[0]
        fn(*args)

        assert not controller._reload_in_flight
        assert controller.ui_controller.device_infos[-1] == "cpu-reloaded"
        assert "Whisper engine ready" in controller.ui_controller.statuses
        assert controller.ui_controller.engine_busy_states[-1] == False
        # Idle after reload refreshes the manager so Delete tracks the new model.
        assert controller.ui_controller.model_manager_refreshes >= 1

    def test_declined_download_reverts_model_selection(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model_name = "small"
        backend.is_model_missing = True
        backend.last_loaded_model = "turbo"
        self.settings.all_settings["whisper_model"] = "small"
        controller.ui_controller.consent_result = "cancel"

        controller.models._on_hf_consent_requested("small", False, True)

        # Selection and inline combos roll back to the model that is cached
        assert self.settings.all_settings["whisper_model"] == "turbo"
        assert "Model 'small' is unavailable — download declined" in controller.ui_controller.statuses

        # The scheduled background reload brings the reverted model back
        controller._reload_timer.timeout.emit()
        fn, args = controller.executor.submissions[-1]
        fn(*args)
        assert backend.is_available()
        assert "Whisper engine ready" in controller.ui_controller.statuses

    def test_declined_download_without_prior_model_keeps_selection(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model_name = "small"
        backend.is_model_missing = True
        backend.last_loaded_model = None  # fresh install: nothing ever loaded
        self.settings.all_settings["whisper_model"] = "small"
        controller.ui_controller.consent_result = "cancel"

        controller.models._on_hf_consent_requested("small", False, True)

        assert self.settings.all_settings["whisper_model"] == "small"

    def test_reload_whisper_model_refused_while_recording(self):
        controller = self._create_controller()
        controller.recorder.is_recording = True

        controller.reload_whisper_model()

        assert len(controller.executor.submissions) == 0
        assert "Finish recording before changing the engine" in controller.ui_controller.statuses

    def test_hotkeys_backfill_minimize_tray_and_refresh_display_on_update(self):
        controller = self._create_controller()

        assert controller.hotkey_manager.hotkeys["minimize_tray"] == config.DEFAULT_HOTKEYS["minimize_tray"]
        assert controller.ui_controller.hotkeys["minimize_tray"] == config.DEFAULT_HOTKEYS["minimize_tray"]

        updated_hotkeys = {
            "record_toggle": "f4",
            "cancel": "f5",
            "enable_disable": "f6",
            "minimize_tray": "ctrl+alt+h",
        }
        controller.update_hotkeys(updated_hotkeys)

        assert controller.hotkey_manager.hotkeys == updated_hotkeys
        assert self.settings.saved_hotkeys == updated_hotkeys
        assert controller.ui_controller.hotkeys == updated_hotkeys
        assert "Hotkeys updated" in controller.ui_controller.statuses

    def test_minimize_hotkey_toggles_tray_visibility_on_main_thread(self):
        controller = self._create_controller()

        controller.minimize_to_tray()

        assert controller.ui_controller.main_window.tray_visibility_toggles == 1

    def test_streaming_reconfigure_can_disable_runtime(self):
        controller = self._create_controller()
        controller.notify_main_ui_ready()
        assert controller.streaming_transcriber is not None
        assert controller._streaming_enabled
        assert controller._streaming_backend is not None
        assert controller._streaming_backend.model_name == "tiny.en"

        self.settings.all_settings["streaming_enabled"] = False
        controller.reconfigure_streaming()

        assert controller.streaming_transcriber is None
        assert not controller._streaming_enabled
        assert "Streaming mode disabled" not in controller.ui_controller.statuses

    def test_streaming_defers_when_tiny_en_is_missing(self):
        sys.modules["services.speech.hf_access"].is_model_cached = lambda name: False
        controller = self._create_controller()
        controller.notify_main_ui_ready()

        assert controller.streaming_transcriber is None
        assert not controller._streaming_enabled
        assert controller.ui_controller.consent_requests[-1][0] == "tiny.en"

    def _select_optional_engine(self, controller, key, *, loaded):
        speech = controller.transcription_backends[key]
        controller.current_backend = speech
        controller._current_model_name = key
        speech.is_available = lambda: bool(loaded)
        speech.reload_model = lambda: loaded.append(True)
        return speech

    def test_streaming_preview_shares_the_loaded_parakeet_engine(self):
        controller = self._create_controller()
        speech = self._select_optional_engine(controller, "parakeet", loaded=[True])
        released = []
        speech.cleanup = lambda: released.append(True)

        controller.reconfigure_streaming()

        assert controller._streaming_enabled
        assert controller.streaming_transcriber.backend is speech
        assert controller.streaming_transcriber.chunk_duration_sec == 4.0
        # Parakeet has no native stream, so it keeps the window preview.
        assert isinstance(controller.streaming_transcriber, FakeStreamingTranscriber)
        # No second model was loaded, so the preview owns nothing to release.
        assert controller._streaming_backend is None
        controller.reconfigure_streaming()
        controller.streaming_runtime.cleanup()
        assert released == []

    def test_streaming_preview_follows_the_nemotron_native_stream(self):
        from config import config

        controller = self._create_controller()
        speech = self._select_optional_engine(controller, "nemotron", loaded=[True])
        released = []
        speech.cleanup = lambda: released.append(True)
        warmups = []
        speech.stream_audio = lambda session, audio, language=None, *, finish=False: (
            warmups.append((session, len(audio), language, finish)) or []
        )

        controller.reconfigure_streaming()

        assert controller._streaming_enabled
        # One throwaway session is opened and finished so the first real push is warm.
        assert warmups == [("dictation-preview-warmup", 8000, "auto", True)]
        preview = controller.streaming_transcriber
        assert isinstance(preview, FakeNativeStreamingTranscriber)
        assert preview.backend is speech
        # The window size setting (4.0 s here) does not apply to a native stream.
        assert preview.update_interval_sec == config.STREAMING_NATIVE_UPDATE_SEC
        assert controller._streaming_backend is None

        controller.start_recording()
        assert preview.started
        assert controller.recorder.streaming_callback == preview.feed_audio
        controller.transcription_runtime._run_transcription_job = lambda _: None
        controller.stop_recording()
        finish, args = controller.executor.submissions[0]
        finish(*args)
        assert controller._pending_streaming_text == "native partial text"
        assert controller.recorder.streaming_callback is None

        controller.streaming_runtime.cleanup()
        assert preview.cleaned_up
        assert released == []

    def test_native_stream_needs_a_streaming_model_not_just_the_backend(self, monkeypatch):
        from services.runtime import streaming as streaming_runtime

        controller = self._create_controller()
        speech = self._select_optional_engine(controller, "nemotron", loaded=[True])
        # A Nemotron model without the catalog streaming flag falls back to windows.
        monkeypatch.setattr(speech, "model_name", "parakeet-v3")

        controller.reconfigure_streaming()

        assert not streaming_runtime.StreamingRuntime._streams_natively(speech)
        assert isinstance(controller.streaming_transcriber, FakeStreamingTranscriber)

    def test_streaming_preview_waits_for_the_optional_engine_to_load(self):
        controller = self._create_controller()
        loaded = []
        speech = self._select_optional_engine(controller, "parakeet", loaded=loaded)

        controller.reconfigure_streaming()

        assert controller.streaming_transcriber is None
        assert not controller._streaming_enabled
        assert controller._pending_streaming_setup

        controller._reload_worker()

        assert loaded
        assert not controller._pending_streaming_setup
        assert controller._streaming_enabled
        assert controller.streaming_transcriber.backend is speech

    def test_startup_sets_up_the_preview_after_the_optional_engine_loads(self):
        controller = self._create_controller()
        loaded = []
        speech = self._select_optional_engine(controller, "nemotron", loaded=loaded)

        controller.notify_main_ui_ready()
        assert controller.streaming_transcriber is None
        worker, args = next(
            (fn, args) for fn, args in controller.executor.submissions
            if fn == controller._reload_worker
        )
        worker(*args)

        assert controller.streaming_transcriber.backend is speech
        assert controller._streaming_enabled

    def test_streaming_preview_is_unavailable_for_other_optional_engines(self):
        controller = self._create_controller()
        self._select_optional_engine(controller, "moonshine", loaded=[True])

        controller.reconfigure_streaming()

        assert controller.streaming_transcriber is None
        assert not controller._streaming_enabled
        assert not controller._pending_streaming_setup
        assert "Live preview" in controller.ui_controller.statuses[-1]

    def test_stop_recording_announces_a_split_only_for_a_backend_that_splits(self):
        """The whole teardown is one worker, so drive it and watch the effect.

        Either way the runtime makes one ``transcribe`` call; splitting is the
        backend's own business, and the runtime only shows it.
        """
        controller = self._create_controller()
        transcripts = []
        controller.transcription_completed.connect(
            lambda text, *_rest: transcripts.append(text)
        )

        controller.recorder.is_recording = True
        controller.stop_recording()
        assert len(controller.executor.submissions) == 1
        finish, args = controller.executor.submissions[0]
        assert finish.__name__ == "finish_recording_job"
        finish(*args)

        # A local backend never splits, so this is one straight transcribe.
        assert transcripts == [f"local:{config.RECORDED_AUDIO_FILE}"]
        assert controller.ui_controller.large_file_states == []

        # The second half models a later job, after the first result completed.
        controller.transcription_runtime._finish_job()

        controller.executor = FakeExecutor()
        api = controller.transcription_backends["api"]
        api.split_size_mb = 30.0
        controller.current_backend = api
        controller.recorder.is_recording = True
        controller.stop_recording()
        assert len(controller.executor.submissions) == 1
        finish, args = controller.executor.submissions[0]
        finish(*args)

        # The API backend splits, the notice reaches the overlay over
        # large_file_detected, and the backend's own steps reach the status.
        assert transcripts[-1] == "api chunks"
        assert controller.ui_controller.overlay.large_file_info == 30.0
        assert controller.ui_controller.overlay.STATE_LARGE_FILE_SPLITTING in controller.ui_controller.overlay.shown_states
        statuses = controller.ui_controller.statuses
        assert "Splitting large file (30.0 MB)..." in statuses
        assert "Transcribing 2 chunks..." in statuses

    def test_upload_reports_large_file_through_the_ui_controller(self):
        """The Upload tab decides whether the notice goes inline or on the overlay."""
        controller = self._create_controller()
        audio_path = Path(self.temp_dir.name) / "upload.wav"
        audio_path.write_bytes(b"0" * 256)
        api = controller.transcription_backends["api"]
        api.split_size_mb = 30.0
        controller.current_backend = api

        controller.upload_audio_file(str(audio_path), 12.0)
        worker, args = controller.executor.submissions[0]
        assert worker.__name__ == "transcribe_audio_file"
        worker(*args)

        assert controller.ui_controller.large_file_states == [30.0]
        assert self.history_manager.entries[0]["text"] == "api chunks"

    def test_local_engine_takes_a_large_upload_in_one_pass_with_no_notice(self):
        """OpenAI's upload limit is no reason to split, or warn, for a local engine."""
        controller = self._create_controller()
        audio_path = Path(self.temp_dir.name) / "long.wav"
        with open(audio_path, "wb") as handle:
            handle.truncate(int((config.MAX_FILE_SIZE_MB + 1) * 1024 * 1024))

        controller.upload_audio_file(str(audio_path), 1800.0)
        worker, args = controller.executor.submissions[0]
        worker(*args)

        assert controller.ui_controller.large_file_states == []
        assert controller.ui_controller.overlay.shown_states == []
        assert not any("large file" in status for status in controller.ui_controller.statuses)
        assert self.history_manager.entries[0]["text"] == f"local:{audio_path}"

    def _local_engine_reporting(self, controller, *fractions):
        """The local engine, reporting ``fractions`` while it decodes."""
        local = controller.transcription_backends["local_whisper"]
        controller.current_backend = local

        def transcribe(audio_path, *args, **kwargs):
            for fraction in fractions:
                local.on_position(fraction)
            return f"local:{audio_path}"

        local.transcribe = transcribe

    def test_local_decode_position_reaches_the_ui_for_every_kind_of_file_job(self):
        """These hold the slot without a job, unlike a dictation."""
        from services.speech.batch_upload import BatchItem, BatchRelation, BatchUploadRequest

        audio = str(Path(self.temp_dir.name) / "upload.wav")
        Path(audio).write_bytes(b"0" * 256)
        batch = BatchUploadRequest(
            items=(BatchItem(audio_path=audio, duration_seconds=1.0),) * 2,
            relation=BatchRelation.SEPARATE)
        for start, expected in (
            (lambda c: c.upload_audio_file(audio, 12.0), [0.25, 1.0]),
            (lambda c: c.upload_audio_files(batch), [0.25, 1.0] * 2),
            (lambda c: c.retranscribe_audio(audio), [0.25, 1.0]),
        ):
            controller = self._create_controller()
            self._local_engine_reporting(controller, 0.25, 1.0)
            start(controller)
            worker, args = controller.executor.submissions[0]
            worker(*args)
            assert controller.ui_controller.positions == expected

    def test_a_walkthrough_section_does_not_move_the_progress_bar(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        from services.speech.dictation_pipeline import JobMode

        for mode, expected in ((JobMode.WALKTHROUGH, []),
                               (JobMode.DICTATION, [0.5])):
            assert runtime._claim_job(types.SimpleNamespace(mode=mode))
            runtime.report_decode_position(0.5)
            assert controller.ui_controller.positions == expected
            runtime._active_job = None
            runtime._job_active = False

    def test_transcription_complete_saves_history_and_resets_pending_state(self):
        controller = self._create_controller()
        controller._pending_audio_path = "source.wav"
        controller._pending_audio_duration = 9.5
        controller._pending_file_size = 2048
        controller._transcription_start_time = time.time() - 1.0

        controller._on_transcription_complete("hello world", None)

        assert len(self.history_manager.entries) == 1
        entry = self.history_manager.entries[0]
        assert entry["text"] == "hello world"
        assert entry.get("raw_text") is None
        assert entry["source_audio_path"] == "source.wav"
        assert entry["audio_duration"] == 9.5
        assert entry["file_size"] == 2048
        assert controller.ui_controller.refreshed_history
        assert controller.ui_controller.copied[-1] == "hello world"
        assert controller._pending_audio_path is None
        assert controller._pending_audio_duration is None
        assert controller._pending_file_size is None
        assert controller._pending_source_name is None

    def test_transcription_complete_passes_cleanup_time_to_ui(self):
        from services.cleanup.transcript_cleanup import CleanupInfo

        controller = self._create_controller()
        controller._pending_audio_path = "source.wav"
        controller._pending_audio_duration = 10.0
        controller._pending_file_size = 2048
        controller._transcription_start_time = time.time() - 2.5
        cleanup_info = CleanupInfo(provider="openai", model="gpt-4o", elapsed_s=1.2)

        controller._on_transcription_complete("Cleaned text", "raw text", cleanup_info)

        assert controller.ui_controller.stats is not None
        assert controller.ui_controller.cleanup_time == 1.2

    def test_transcription_complete_stores_raw_and_fixed_text(self):
        controller = self._create_controller()
        controller._pending_audio_path = "source.wav"

        controller._on_transcription_complete("Fixed sentence.", "um fixed sentence")

        entry = self.history_manager.entries[0]
        assert entry["text"] == "Fixed sentence."
        assert entry["raw_text"] == "um fixed sentence"
        assert controller.ui_controller.transcription_text == "Fixed sentence."
        assert controller.ui_controller.transcription_raw == "um fixed sentence"
        assert controller.ui_controller.copied[-1] == "Fixed sentence."

    def test_start_recording_failure_stays_idle(self):
        controller = self._create_controller()
        controller.recorder.start_should_fail = True
        controller.recorder.last_start_error = "No audio device available"

        controller.start_recording()

        assert not controller.recorder.is_recording
        assert not controller.ui_controller.is_recording
        assert not controller.ui_controller.main_window.is_recording
        assert any(
            "Failed to start recording" in status
            for status in controller.ui_controller.statuses
        )
        assert any(
            "No audio device available" in status
            for status in controller.ui_controller.statuses
        )

    @pytest.fixture
    def delayed_remote(self):
        controller = self._create_controller()
        controller._streaming_enabled = False
        backend = controller.current_backend
        backend.is_remote = True
        backend.should_cancel = False
        backend.timing_mark = lambda: None
        backend.transcribe = Mock(return_value="saved text")
        entered, reply, released = threading.Event(), threading.Event(), threading.Event()

        def reserve():
            entered.set()
            assert reply.wait(5)
            return backend.host_reply()

        backend.host_reply = Mock(return_value="capture-1")
        backend.reserve_recording = reserve
        backend.release_recording = Mock(side_effect=lambda _id: released.set())
        start = controller.recorder.start_recording

        def start_capture():
            # Exercise an in-flight request even when the microphone fails.
            assert entered.wait(3)
            return start()

        controller.recorder.start_recording = start_capture
        try:
            yield controller, reply, released
        finally:
            reply.set()

    @pytest.mark.parametrize("refused", [False, True])
    def test_remote_capture_starts_before_reply_and_waits_to_decode(self, delayed_remote, refused):
        controller, reply, _ = delayed_remote
        backend = controller.current_backend
        if refused:
            backend.host_reply.side_effect = RuntimeError("Host is preparing an update")
        assert controller.start_recording()
        assert controller.recorder.is_recording and controller.ui_controller.is_recording
        controller.stop_recording()
        assert not controller.ui_controller.is_recording
        assert controller.transcription_runtime.has_active_job
        pending = []
        controller.persistence_executor.submit = lambda fn, *args: pending.append((fn, args))
        finish, args = controller.executor.submissions.pop()
        waiting = threading.Event()
        ready = controller.transcription_runtime._remote_recording.ready
        wait = ready.wait

        def wait_for_reply():
            waiting.set()
            return wait(5)

        with patch.object(ready, "wait", wait_for_reply):
            worker = threading.Thread(target=finish, args=args)
            worker.start()
            try:
                assert waiting.wait(3)
                backend.transcribe.assert_not_called()
            finally:
                reply.set()
                worker.join(5)
        assert not worker.is_alive()
        backend.release_recording.assert_not_called()
        save, args = pending.pop()
        save(*args)
        assert not controller.transcription_runtime.has_active_job
        entry = self.history_manager.entries[0]
        if refused:
            backend.transcribe.assert_not_called()
            assert entry["entry_kind"] == FAILED_RECORDING_KIND
            assert controller.ui_controller.overlay_result is None
            assert any("Host is preparing an update" in s for s in controller.ui_controller.statuses)
            backend.release_recording.assert_not_called()
        else:
            backend.transcribe.assert_called_once()
            assert entry["text"] == "saved text"
            assert controller.ui_controller.overlay_result == "saved text"
            backend.release_recording.assert_called_once_with("capture-1")

    def test_remote_stop_to_paste_reaches_support_report(self, delayed_remote, tmp_path, monkeypatch):
        from services.system import diagnostics

        controller, reply, _ = delayed_remote
        self.settings.all_settings["auto_paste"] = True
        capture = diagnostics.MetricsCapture(tmp_path / diagnostics.METRICS_NAME)
        monkeypatch.setattr(diagnostics, "_metrics", capture)
        monkeypatch.setattr("services.system.gpu_info.nvidia_gpu", lambda: None)
        try:
            assert controller.start_recording()
            controller.stop_recording()
            assert "stop_to_paste_s" not in capture.samples
            reply.set()
            finish, args = controller.executor.submissions.pop()
            finish(*args)
            assert self.keyboard.sent == ["ctrl+v"]
        finally:
            assert capture.close(timeout=2)

        metrics = diagnostics.collect_report(root=tmp_path)["recent_metrics"]
        assert metrics["stop_to_paste_s"]["count"] == 1
        assert metrics["stop_to_paste_s"]["p95"] >= metrics["stop_to_result_s"]["p95"]
        assert metrics["result_to_paste_s"]["p50"] >= metrics["clipboard_stage_s"]["p50"]
        assert "saved text" not in capture.path.read_text()

    def test_remote_timeout_notifies_while_recording_locally(self, delayed_remote):
        controller, reply, _ = delayed_remote
        backend = controller.current_backend
        backend.host_reply.side_effect = RuntimeError("Remote host timed out")
        notified = threading.Event()
        controller.notice_requested.connect(lambda *_: notified.set())
        assert controller.start_recording()
        reply.set()
        assert notified.wait(3)
        assert controller.recorder.is_recording and controller.ui_controller.is_recording
        assert "recording locally" in controller.ui_controller.notices[-1][0]
        controller.cancel()
        backend.transcribe.assert_not_called()
        backend.release_recording.assert_not_called()
        assert not self.history_manager.entries

    def test_older_remote_host_without_reservations_allows_audio(self, delayed_remote):
        controller, reply, _ = delayed_remote
        backend = controller.current_backend
        backend.host_reply.return_value = ""
        reply.set()
        assert controller.start_recording()
        recording = controller.transcription_runtime._remote_recording
        assert recording.ready.wait(3) and recording.wait_for_host()
        controller.stop_recording()
        finish, args = controller.executor.submissions.pop()
        finish(*args)
        backend.transcribe.assert_called_once()
        backend.release_recording.assert_not_called()

    @pytest.mark.parametrize("outcome", ["canceled", "start_failed", "shutdown", "canceled_after_stop"])
    def test_late_remote_reply_releases_abandoned_capture(self, delayed_remote, outcome):
        controller, reply, released = delayed_remote
        runtime = controller.transcription_runtime
        backend = controller.current_backend
        controller.recorder.start_should_fail = outcome == "start_failed"
        assert controller.start_recording() is (outcome != "start_failed")
        if outcome == "canceled":
            runtime.cancel()
        elif outcome == "shutdown":
            runtime.begin_shutdown()
        elif outcome == "canceled_after_stop":
            controller.stop_recording()
            runtime.cancel()
            finish, args = controller.executor.submissions.pop()
            finish(*args)
        assert not runtime.has_active_job
        backend.release_recording.assert_not_called()
        reply.set()
        assert released.wait(3)
        backend.release_recording.assert_called_once_with("capture-1")
        backend.transcribe.assert_not_called()
        assert not self.history_manager.entries

    def test_canceled_remote_start_cannot_replace_next_reservation(self, delayed_remote):
        controller, reply, _ = delayed_remote
        backend = controller.current_backend
        backend.host_reply.side_effect = ["first", "second"]
        controller.toggle_recording()
        controller.cancel()
        controller.toggle_recording()
        assert controller.recorder.is_recording
        current = controller.transcription_runtime._remote_recording
        reply.set()
        assert current.ready.wait(3)
        assert current.recording_id == "second"
        backend.release_recording.assert_called_once_with("first")
        controller.cancel()
        assert [c.args[0] for c in backend.release_recording.call_args_list] == ["first", "second"]

    def test_host_update_reservation_protects_local_recording_and_processing(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        active = False

        def reserve_update():
            nonlocal active
            active = True
            return {"token": "update"}

        reserve = Mock(side_effect=reserve_update)
        controller.remote_engine = types.SimpleNamespace(
            update_active=lambda: active, prepare_update=reserve,
        )
        assert controller.start_recording()
        assert "reason" in runtime.prepare_host_update()
        controller.stop_recording()
        assert "reason" in runtime.prepare_host_update()
        reserve.assert_not_called()
        controller._on_transcription_complete("finished text")

        assert runtime.prepare_host_update() == {"token": "update"}
        assert not controller.start_recording()
        assert not runtime._claim_job()

    def test_empty_asr_skips_history_clipboard_and_paste(self):
        controller = self._create_controller()
        controller._pending_audio_path = "source.wav"
        controller._pending_audio_duration = 3.7
        controller._pending_file_size = 2048
        controller._pending_source_name = "sample.wav"
        controller._transcription_start_time = time.time() - 1.0
        self.settings.all_settings["auto_paste"] = True

        controller._on_transcription_complete("   ", None)

        assert self.history_manager.entries == []
        assert controller.ui_controller.copied == []
        assert self.keyboard.sent == []
        assert (
            controller.ui_controller.transcription_text
            == "No speech detected (empty after VAD)"
        )
        assert (
            controller.ui_controller.statuses[-1]
            == "No speech detected (empty after VAD)"
        )
        assert controller.ui_controller.stats is not None
        assert controller.ui_controller.stats[1] == 3.7
        assert controller._pending_audio_path is None
        assert controller._pending_source_name is None

    def test_empty_asr_falls_back_to_the_streaming_preview(self):
        """A total loss becomes a recoverable one.

        Whisper's VAD can discard quiet speech that the streaming model heard
        (it decodes with VAD off). Showing that beats leaving the user with
        nothing — but it stays out of history and off the clipboard, because
        it is tiny.en at beam 1 with a repeated word at every chunk seam.
        """
        controller = self._create_controller()
        controller._pending_audio_path = "source.wav"
        controller._pending_audio_duration = 3.7
        controller._pending_file_size = 2048
        controller._pending_streaming_text = "  the quick brown fox  "
        controller._transcription_start_time = time.time() - 1.0
        self.settings.all_settings["auto_paste"] = True

        controller._on_transcription_complete("   ", None)

        assert (
            controller.ui_controller.transcription_text == "the quick brown fox"
        )
        assert (
            controller.ui_controller.statuses[-1]
            == "No speech detected — showing the live preview (not saved)"
        )
        # Never persisted, never pasted.
        assert self.history_manager.entries == []
        assert controller.ui_controller.copied == []
        assert self.keyboard.sent == []
        assert controller._pending_streaming_text == ""

    def test_streaming_preview_does_not_leak_into_a_later_job(self):
        controller = self._create_controller()
        controller._pending_streaming_text = "stale preview"

        controller._on_transcription_complete("   ", None)
        assert controller._pending_streaming_text == ""

        controller._on_transcription_complete("   ", None)
        assert (
            controller.ui_controller.transcription_text
            == "No speech detected (empty after VAD)"
        )

    def test_a_real_transcript_ignores_the_streaming_preview(self):
        controller = self._create_controller()
        controller._pending_streaming_text = "rough preview"

        controller._on_transcription_complete("The real transcript.", None)

        assert (
            controller.ui_controller.transcription_text == "The real transcript."
        )
        assert self.history_manager.entries

    def test_stop_recording_keeps_the_streaming_preview_text(self):
        """The return value used to be dropped on the floor at the call site."""
        controller = self._create_controller()
        controller.streaming_transcriber = FakeStreamingTranscriber(
            backend=controller.transcription_backends["local_whisper"],
            chunk_duration_sec=3.0,
        )
        controller.recorder.is_recording = True

        from unittest.mock import Mock
        controller.transcription_runtime._run_transcription_job = Mock()
        controller.stop_recording()
        assert controller._pending_streaming_text == ""
        finish, args = controller.executor.submissions[0]
        finish(*args)
        assert controller._pending_streaming_text == "partial text"

    def test_stop_recording_without_streaming_keeps_no_preview(self):
        controller = self._create_controller()
        controller.recorder.is_recording = True

        controller.stop_recording()

        assert controller._pending_streaming_text == ""

    def test_transcription_failure_keeps_recording_in_history(self):
        controller = self._create_controller()
        source = Path(self.temp_dir.name) / "failed-quick-record.wav"
        source.write_bytes(b"RIFF-failed-audio")
        controller._pending_audio_path = str(source)
        controller._pending_source_name = "Quick Record"
        controller.transcription_runtime._claim_job()

        controller._on_transcription_error("backend unavailable")

        entry, = self.history_manager.entries
        assert entry["source_audio_path"] == str(source)
        assert entry["entry_kind"] == FAILED_RECORDING_KIND
        assert entry["text"] == ""
        assert controller.ui_controller.refreshed_history
        assert "Retry transcription" in controller.ui_controller.statuses[-1]
        assert not controller.ui_controller.copied
        assert controller._pending_audio_path is None
        assert not controller.transcription_runtime.has_active_job

    @pytest.mark.parametrize("choice", ["save", "discard", "cancel", "write_error"])
    def test_full_retry_storage_waits_for_a_choice_before_releasing_audio(self, choice):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        source = Path(config.RECORDED_AUDIO_FILE)
        source.write_bytes(b"RIFF")
        controller._pending_audio_path = str(source)
        controller._pending_source_name = "Quick Record"
        controller.recorder.acknowledge_recording = acknowledge = Mock()
        self.history_manager.add_entry = Mock(side_effect=RetryStorageFull)
        self.history_manager.save_retry_copy = export = Mock()
        if choice == "write_error":
            export.side_effect = OSError("No space left")
        target = {"cancel": None, "discard": ""}.get(choice, str(source.with_name("export.wav")))
        controller.ui_controller.choose_retry_destination = Mock(return_value=target)
        assert runtime._claim_job()
        controller._on_transcription_error("backend unavailable")

        controller.ui_controller.choose_retry_destination.assert_called_once()
        acknowledge.assert_not_called()
        if choice != "cancel":
            assert runtime.has_active_job
            worker, args = controller.persistence_executor.submissions.pop()
            worker(*args)
        assert not runtime.has_active_job
        if choice in ("save", "write_error"):
            export.assert_called_once_with(str(source), target)
        else:
            export.assert_not_called()
        if choice in ("cancel", "write_error"):
            acknowledge.assert_not_called()
            assert "Restart OpenWhisper" in controller.ui_controller.statuses[-1]
        else:
            acknowledge.assert_called_once_with()
        assert source.exists() == (choice != "discard")

    def test_success_at_retry_limit_acknowledges_journal_and_explains_text_only_save(self):
        controller = self._create_controller()
        source = Path(config.RECORDED_AUDIO_FILE)
        source.write_bytes(b"RIFF")
        controller._pending_audio_path = str(source)
        controller.recorder.acknowledge_recording = acknowledge = Mock()
        self.history_manager.add_entry = Mock(return_value=types.SimpleNamespace(
            audio_file=None, audio_retention_limited=True,
        ))
        assert controller.transcription_runtime._claim_job()
        controller._on_transcription_complete("saved text", None)
        assert "Transcript saved without audio" in controller.ui_controller.statuses[-1]
        acknowledge.assert_called_once_with()

    @pytest.mark.parametrize("recover", [True, False])
    def test_quick_record_retries_before_reporting_a_single_outcome(self, recover):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        self.settings.all_settings["auto_paste"] = True
        attempts = [RuntimeError("interrupted")] * 3
        attempts.append("recovered words" if recover else RuntimeError("still offline"))
        decode = controller.current_backend.transcribe = Mock(side_effect=attempts)
        failures, progress = [], []
        controller.transcription_failed.connect(failures.append)
        controller.transcription_retry_progress.connect(progress.append)

        assert controller.start_recording()
        controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        with patch.object(runtime._cancel_requested, "wait", return_value=False) as wait:
            worker(*args)

        assert [call.args for call in wait.call_args_list] == [(1,), (2,), (4,)]
        assert progress == [f"Retrying transcription ({n}/3)..." for n in (1, 2, 3)]
        assert [call.args for call in decode.call_args_list] == [(config.RECORDED_AUDIO_FILE,)] * 4
        assert not controller.ui_controller.copied
        assert not self.keyboard.sent
        assert not runtime.has_active_job
        entry, = self.history_manager.entries
        assert entry["source_audio_path"] == config.RECORDED_AUDIO_FILE
        if recover:
            assert not failures
            assert entry["text"] == "recovered words"
            assert controller.ui_controller.statuses[-1] == "Transcript ready to copy"
        else:
            assert failures == ["still offline"]
            assert entry["entry_kind"] == FAILED_RECORDING_KIND
            assert "Retry transcription" in controller.ui_controller.statuses[-1]

    def test_cancel_during_retry_wait_stops_the_recording_job(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        decode = controller.current_backend.transcribe = Mock(side_effect=RuntimeError("offline"))
        assert controller.start_recording()
        controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        with patch.object(runtime._cancel_requested, "wait", side_effect=lambda delay: runtime.cancel()):
            worker(*args)

        decode.assert_called_once()
        assert not runtime.has_active_job
        assert not self.history_manager.entries
        assert not controller.ui_controller.copied

    @pytest.mark.parametrize("outcome", ["unauthorized", "missing", "busy", "cleanup", "upload"])
    def test_only_retry_recoverable_recording_decode_errors(self, outcome, monkeypatch):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        monkeypatch.setattr(sys.modules[type(runtime).__module__], "TRANSCRIPTION_RETRY_DELAYS_S", (0,) * 3)
        progress = []
        controller.transcription_retry_progress.connect(progress.append)
        error = RuntimeError("unavailable")
        if outcome == "unauthorized":
            error.status_code = 401
        if outcome == "missing":
            error = FileNotFoundError("missing audio")
        if outcome == "busy":
            from services.remote_asr.client import RemoteRequestError
            error.__cause__ = RemoteRequestError("still busy", code="busy")
        decode = controller.current_backend.transcribe = Mock(side_effect=error)
        if outcome == "cleanup":
            decode.side_effect = None
            decode.return_value = "decoded"
            runtime._complete_live = Mock(side_effect=error)
        if outcome == "upload":
            audio = Path(self.temp_dir.name) / "upload.wav"
            audio.write_bytes(b"RIFF")
            controller.upload_audio_file(str(audio))
        else:
            assert controller.start_recording()
            controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        worker(*args)

        decode.assert_called_once()
        assert not progress
        assert not runtime.has_active_job

    @pytest.mark.parametrize("outcome", ["reconnected", "offline", "canceled", "timeout"])
    def test_recording_waits_briefly_for_the_remote_engine(self, outcome, monkeypatch):
        from transcriber.remote_backend import RemoteSpeechBackend

        controller = self._create_controller()
        runtime = controller.transcription_runtime
        backend = RemoteSpeechBackend()
        controller.current_backend = backend
        monkeypatch.setattr(backend, "link", lambda: types.SimpleNamespace(state="offline"))
        available = False
        monkeypatch.setattr(backend, "is_available", lambda: available)
        runtime_module = sys.modules[type(runtime).__module__]
        monkeypatch.setattr(runtime_module, "REMOTE_RECOVERY_DELAYS_S", (0, 0, 0))
        if outcome == "timeout":
            monkeypatch.setattr(runtime_module, "REMOTE_RECOVERY_WAIT_S", 0.05)
        source = Path(config.RECORDED_AUDIO_FILE)
        source.write_bytes(b"RIFF")
        assert runtime._claim_job()
        controller._pending_audio_path = str(source)

        progress = []
        controller.transcription_retry_progress.connect(progress.append)

        def reconnect(settled):
            nonlocal available
            available = outcome == "reconnected" and len(progress) == 2
            if outcome == "canceled":
                runtime._cancel_requested.set()
            elif outcome != "timeout":
                settled.set()

        controller.remote.retry_for_transcription = Mock(side_effect=reconnect)
        runtime.transcribe_audio_file = Mock(
            side_effect=lambda path: controller._on_transcription_complete("recovered words")
        )

        runtime._run_transcription_job(str(source))

        attempts = {"reconnected": 2, "offline": 3, "canceled": 1, "timeout": 1}[outcome]
        assert controller.remote.retry_for_transcription.call_count == attempts
        assert progress == [f"Retrying connection ({n}/3)..." for n in range(1, attempts + 1)]
        assert not controller.ui_controller.copied
        if outcome == "reconnected":
            runtime.transcribe_audio_file.assert_called_once_with(str(source))
            assert self.history_manager.entries[0]["text"] == "recovered words"
        else:
            runtime.transcribe_audio_file.assert_not_called()
            if outcome != "canceled":
                assert self.history_manager.entries[0]["entry_kind"] == FAILED_RECORDING_KIND
                assert f"after {attempts} reconnect attempt" in controller.ui_controller.statuses[-1]
                assert ("Reconnect failed. Audio saved in History.", False) in controller.ui_controller.notices
            else:
                assert not self.history_manager.entries

    @pytest.mark.parametrize(("result", "attempts"), [("recovered words", 2), (None, 4), ("", 1)])
    def test_retry_from_history_reuses_the_failed_entry(self, result, attempts, monkeypatch):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        monkeypatch.setattr(sys.modules[type(runtime).__module__], "TRANSCRIPTION_RETRY_DELAYS_S", (0,) * 3)
        audio = Path(self.temp_dir.name) / "saved.wav"
        audio.write_bytes(b"RIFF")
        self.history_manager.failed_recording_for_path = Mock(return_value=types.SimpleNamespace(
            id="failed-entry", source_name="Quick Record", audio_duration=2.0,
        ))
        self.history_manager.complete_failed_recording = Mock(return_value=types.SimpleNamespace(
            id="failed-entry", audio_file=audio.name,
        ))
        if result is None:
            controller.current_backend.transcribe = Mock(side_effect=RuntimeError("still offline"))
        elif result:
            controller.current_backend.transcribe = Mock(side_effect=[TimeoutError(), result])
        else:
            controller.current_backend.transcribe = Mock(return_value=result)

        controller.retranscribe_audio(str(audio))
        worker, args = controller.executor.submissions[-1]
        worker(*args)

        assert not self.history_manager.entries
        assert not controller.ui_controller.copied
        assert not runtime.has_active_job
        complete = self.history_manager.complete_failed_recording
        assert controller.current_backend.transcribe.call_count == attempts
        if result:
            complete.assert_called_once()
            assert complete.call_args.args == ("failed-entry",)
            assert complete.call_args.kwargs["text"] == result
        else:
            complete.assert_not_called()
            assert "recording kept in History" in controller.ui_controller.statuses[-1]

    def _queued_recordings(self, *names):
        entries = {}
        for name in names:
            wav = Path(self.temp_dir.name) / f"{name}.wav"
            wav.write_bytes(b"RIFF")
            entries[name] = types.SimpleNamespace(
                id=name, entry_kind=FAILED_RECORDING_KIND, audio_file=str(wav), retry_kept=None,
                source_name="Quick Record", audio_duration=2.0, origin_device_id=None,
            )
        self.history_manager.get_entry_by_id = entries.get
        self.history_manager.get_recording_path = lambda path: path
        self.history_manager.complete_failed_recording = Mock(
            side_effect=lambda entry_id, **fields: entries[entry_id],
        )
        return entries

    def test_retry_all_runs_serially_and_keeps_failures_without_pasting(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        ui = controller.ui_controller
        entries = self._queued_recordings("bad", "good", "silent", "kept", "last")
        controller.current_backend.transcribe = Mock(
            side_effect=[ValueError("bad clip"), "first recovery", "", "last recovery"],
        )
        ui.on_retry_recordings((*entries, "deleted", "last"))
        assert runtime.has_active_job
        assert ui.retry_progress == (1, 6)
        entries["kept"].retry_kept = 1
        for position in range(1, 7):
            assert runtime.has_active_job
            assert len(controller.executor.submissions) == position
            worker, args = controller.executor.submissions[-1]
            worker(*args)
        assert not runtime.has_active_job
        assert ui.retry_progress == (0, 0)
        calls = self.history_manager.complete_failed_recording.call_args_list
        assert [(call.args[0], call.kwargs["text"]) for call in calls] == [
            ("good", "first recovery"), ("last", "last recovery"),
        ]
        assert not self.history_manager.entries
        assert not ui.copied
        assert "recovered 2 of 6" in ui.statuses[-1]

    def test_cancel_retry_all_during_save_leaves_remaining_clips_untouched(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        entries = self._queued_recordings("first", "second")
        controller.persistence_executor.submit = Mock()
        controller.ui_controller.on_retry_recordings(tuple(entries))
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        assert runtime.has_active_job and runtime.cancelable
        controller.ui_controller.on_cancel_retries()
        persist, fields = controller.persistence_executor.submit.call_args.args
        persist(fields)
        assert not runtime.has_active_job
        assert len(controller.executor.submissions) == 1
        assert self.history_manager.complete_failed_recording.call_args.args == ("first",)
        assert "Retry canceled" in controller.ui_controller.statuses[-1]

    def test_retry_all_stops_on_storage_error_to_leave_unsaved_words_visible(self):
        controller = self._create_controller()
        entries = self._queued_recordings("first", "second")
        self.history_manager.complete_failed_recording.side_effect = OSError("disk full")
        controller.current_backend.transcribe = Mock(return_value="recovered words")
        ui = controller.ui_controller
        ui.on_retry_recordings(tuple(entries))
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        assert len(controller.executor.submissions) == 1
        assert not controller.transcription_runtime.has_active_job
        assert ui.retry_progress == (0, 0)
        assert "disk full" in ui.statuses[-1]
        assert "Copy the transcript" in ui.statuses[-1]

    @pytest.mark.parametrize("started", [False, True])
    def test_recording_reconnects_after_a_remote_decode_failure(self, started, monkeypatch):
        from services.remote_asr.client import RemoteDecodeNotStarted
        from transcriber.remote_backend import RemoteSpeechBackend

        controller = self._create_controller()
        runtime = controller.transcription_runtime
        monkeypatch.setattr(sys.modules[type(runtime).__module__], "TRANSCRIPTION_RETRY_DELAYS_S", (0,) * 3)
        backend = RemoteSpeechBackend()
        controller.current_backend = backend
        backend.link = Mock(return_value=types.SimpleNamespace(state="offline"))
        available = True
        backend.is_available = lambda: available

        def decode(_path):
            nonlocal available
            if backend.transcribe.call_count == 1:
                available = False
                if started:
                    raise RuntimeError("Lost the connection during transcription")
                raise RemoteDecodeNotStarted("loading")
            return "recovered words"

        def reconnect(settled):
            nonlocal available
            available = True
            settled.set()

        backend.transcribe = Mock(side_effect=decode)
        source = Path(config.RECORDED_AUDIO_FILE)
        source.write_bytes(b"RIFF")
        assert runtime._claim_job()
        controller._pending_audio_path = str(source)
        controller.remote.retry_for_transcription = Mock(side_effect=reconnect)

        runtime._run_transcription_job(str(source))

        controller.remote.retry_for_transcription.assert_called_once()
        assert backend.transcribe.call_count == 2
        assert self.history_manager.entries[0]["text"] == "recovered words"
        assert not controller.ui_controller.copied

    def test_copy_failure_does_not_claim_pasted(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        controller.ui_controller.copy_succeeds = False

        controller._on_transcription_complete("hello world", None)

        assert controller.ui_controller.copied == []
        assert self.keyboard.sent == []
        assert (
            controller.ui_controller.statuses[-1]
            == "Transcription complete (copy failed)"
        )
        assert len(self.history_manager.entries) == 1

    def test_auto_paste_schedules_clipboard_restore_even_when_copy_is_enabled(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["copy_clipboard"] = True
        self.settings.all_settings["restore_clipboard"] = True

        controller._on_transcription_complete("hello world", None)

        ui = controller.ui_controller
        assert self.keyboard.sent == ["ctrl+v"]
        assert [text for text, _stage in ui.clipboard_stages] == ["hello world"]
        assert len(ui.clipboard_restores) == 1
        assert ui.clipboard_commits == []
        assert ui.statuses[-1] == "Ready (Pasted)"

    def test_auto_paste_with_restore_off_leaves_transcript_on_clipboard(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["restore_clipboard"] = False

        controller._on_transcription_complete("hello world", None)

        ui = controller.ui_controller
        assert self.keyboard.sent == ["ctrl+v"]
        assert ui.copied[-1] == "hello world"
        assert ui.clipboard_restores == []
        assert ui.statuses[-1] == "Ready (Pasted)"

    def test_auto_paste_leaves_transcript_when_clipboard_started_blank(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        controller.ui_controller.clipboard_stage_needs_restore = False

        controller._on_transcription_complete("hello world", None)

        ui = controller.ui_controller
        assert self.keyboard.sent == ["ctrl+v"]
        assert ui.copied[-1] == "hello world"
        assert ui.clipboard_restores == []
        assert ui.statuses[-1] == "Ready (Pasted)"

    def test_auto_paste_reports_when_clipboard_snapshot_is_unavailable(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["restore_clipboard"] = True
        ui = controller.ui_controller
        ui.clipboard_stage_needs_restore = False
        ui.clipboard_restore_unavailable = True

        controller._on_transcription_complete("hello world", None)

        assert self.keyboard.sent == ["ctrl+v"]
        assert ui.clipboard_restores == []
        assert (
            ui.statuses[-1]
            == "Ready (Pasted; clipboard restore unavailable)"
        )

    def test_auto_paste_failure_keeps_transcript_and_cancels_restore(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        runtime_module = sys.modules[
            type(controller.transcription_runtime).__module__
        ]

        with patch.object(
            runtime_module, "send_paste", side_effect=RuntimeError("blocked")
        ):
            controller._on_transcription_complete("hello world", None)

        ui = controller.ui_controller
        assert len(ui.clipboard_commits) == 1
        assert ui.clipboard_commits[0][1] == "hello world"
        assert ui.clipboard_restores == []
        shortcut = "Cmd+V" if sys.platform == "darwin" else "Ctrl+V"
        assert ui.statuses[-1] == f"Auto-paste failed. Copied. Press {shortcut}."

    def test_blocked_auto_paste_leaves_transcript_for_manual_paste(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["copy_clipboard"] = False
        runtime_module = sys.modules[
            type(controller.transcription_runtime).__module__
        ]

        with patch.object(
            runtime_module, "is_accessibility_trusted", return_value=False
        ):
            controller._on_transcription_complete("hello world", None)

        ui = controller.ui_controller
        assert self.keyboard.sent == []
        assert ui.clipboard_stages == []
        assert ui.copied[-1] == "hello world"
        assert "Copied to clipboard" in ui.statuses[-1]
        assert "Accessibility" in ui.statuses[-1]
        assert "Settings → Home" in ui.statuses[-1]

    def test_upload_audio_file_uses_preview_duration(self):
        controller = self._create_controller()
        clip_path = str(Path(self.temp_dir.name) / "upload.wav")
        Path(clip_path).write_bytes(b"x" * 256)

        controller.upload_audio_file(clip_path, duration_seconds=3.72)

        assert controller._pending_audio_duration == 3.72
        assert controller._pending_source_name == "upload.wav"
        assert len(controller.executor.submissions) == 1

    def test_an_upload_can_use_a_cleanup_profile_and_the_next_one_does_not(self):
        controller = self._create_controller()
        clip_path = str(Path(self.temp_dir.name) / "upload.wav")
        Path(clip_path).write_bytes(b"x" * 256)

        controller.upload_audio_file(clip_path, 3.0, "support-ticket")
        assert controller.transcription_runtime._recording_profile.id == "support-ticket"
        assert controller._pending_source_name == "upload.wav"

        controller.transcription_runtime._finish_job()
        controller.upload_audio_file(clip_path, 3.0)
        assert controller.transcription_runtime._recording_profile is None

    def test_a_batch_can_use_a_cleanup_profile(self):
        controller = self._create_controller()
        request = self._batch_request(["a.wav", "b.wav"], profile_id="support-ticket")
        controller.upload_audio_files(request)
        assert controller.transcription_runtime._recording_profile.id == "support-ticket"

    def test_second_upload_is_refused_without_overwriting_active_job_metadata(self):
        controller = self._create_controller()
        first = str(Path(self.temp_dir.name) / "first.wav")
        second = str(Path(self.temp_dir.name) / "second.wav")
        Path(first).write_bytes(b"x" * 256)
        Path(second).write_bytes(b"y" * 512)

        controller.upload_audio_file(first, duration_seconds=3.0)
        controller.upload_audio_file(second, duration_seconds=9.0)

        assert len(controller.executor.submissions) == 1
        assert controller._pending_source_name == "first.wav"
        assert controller._pending_audio_duration == 3.0
        assert controller._pending_file_size == 256
        assert "already in progress" in controller.ui_controller.statuses[-1]

    def test_recording_start_is_refused_while_a_job_is_queued(self):
        controller = self._create_controller()
        clip_path = str(Path(self.temp_dir.name) / "upload.wav")
        Path(clip_path).write_bytes(b"x" * 256)

        controller.upload_audio_file(clip_path, duration_seconds=3.0)
        assert controller.transcription_runtime.has_active_job

        controller.start_recording()

        assert not controller.recorder.is_recording
        assert "already in progress" in controller.ui_controller.statuses[-1]
        assert controller.ui_controller.notices[-1][0].startswith(
            "A transcription is already in progress"
        )

    def test_stop_recording_does_not_block_the_qt_thread(self):
        """Post-roll keeps capturing for POST_ROLL_MS after the stop request.

        Waiting it out on the Qt thread froze the UI for over a second on
        every dictation — with the "Processing" overlay on screen and unable
        to animate. Nothing blocking may run before ``stop_recording`` returns.
        """
        controller = self._create_controller()
        touched = []
        controller.recorder.is_recording = True
        controller.recorder.wait_for_stop_completion = (
            lambda *_a, **_k: touched.append("waited") or True
        )
        controller.streaming_transcriber = FakeStreamingTranscriber(
            backend=controller.transcription_backends["local_whisper"], chunk_duration_sec=3.0)
        controller.streaming_transcriber.stop_streaming = lambda: touched.append("preview") or "tail"
        original_save = controller.recorder.save_recording
        controller.recorder.save_recording = (
            lambda *a, **k: touched.append("saved") or original_save(*a, **k)
        )

        controller.stop_recording()

        assert touched == [], "post-roll wait or WAV write ran on the Qt thread"
        assert len(controller.executor.submissions) == 1

        finish, args = controller.executor.submissions[0]
        finish(*args)

        assert touched == ["waited", "preview", "saved"]

    def test_stopped_recording_claims_job_before_post_roll_finishes(self):
        controller = self._create_controller()
        upload = str(Path(self.temp_dir.name) / "racing-upload.wav")
        Path(upload).write_bytes(b"u" * 512)
        controller.recorder.is_recording = True

        def race_upload_during_post_roll():
            controller.upload_audio_file(upload, duration_seconds=9.0)
            return True

        controller.recorder.wait_for_stop_completion = race_upload_during_post_roll
        # Captured at hand-off: running the transcription to completion would
        # clear the pending metadata this test is about.
        pending = {}
        controller.transcription_runtime._run_transcription_job = (
            lambda _path: pending.update(
                source=controller._pending_source_name,
                duration=controller._pending_audio_duration,
                size=controller._pending_file_size,
            )
        )

        controller.stop_recording()

        # The slot is claimed on the Qt thread before the worker is queued, so
        # the upload racing inside the post-roll wait cannot take it.
        assert len(controller.executor.submissions) == 1
        finish, args = controller.executor.submissions[0]
        assert finish.__name__ == "finish_recording_job"
        finish(*args)

        assert pending == {
            "source": "Quick Record",
            "duration": 12.5,
            "size": 256,
        }

    def test_transcribe_audio_file_applies_cleanup_when_enabled(self):
        controller = self._create_controller()
        self.settings.all_settings["transcript_cleanup_enabled"] = True
        cleanup = controller.transcription_runtime._transcript_cleanup
        cleanup.is_available = lambda: True
        cleanup.cleanup = lambda text, system_prompt=None: "Cleaned text."
        clip_path = str(Path(self.temp_dir.name) / "clip.wav")
        Path(clip_path).write_bytes(b"RIFF")

        class _Backend:
            def transcribe(self, _path):
                return "um cleaned text"

        controller.current_backend = _Backend()
        controller.transcription_runtime.transcribe_audio_file(clip_path)

        entry = self.history_manager.entries[0]
        assert entry["text"] == "Cleaned text."
        assert entry["raw_text"] == "um cleaned text"
        assert entry["cleanup_provider"] == "openrouter"
        assert entry["cleanup_model"]

    def test_transcribe_audio_file_skips_cleanup_when_disabled(self):
        controller = self._create_controller()
        self.settings.all_settings["transcript_cleanup_enabled"] = False
        cleanup = controller.transcription_runtime._transcript_cleanup
        cleanup.is_available = lambda: True
        cleanup.cleanup = lambda text, system_prompt=None: "should not run"
        clip_path = str(Path(self.temp_dir.name) / "clip.wav")
        Path(clip_path).write_bytes(b"RIFF")

        class _Backend:
            def transcribe(self, _path):
                return "raw only"

        controller.current_backend = _Backend()
        controller.transcription_runtime.transcribe_audio_file(clip_path)

        entry = self.history_manager.entries[0]
        assert entry["text"] == "raw only"
        assert entry.get("raw_text") is None
        assert entry.get("cleanup_provider") is None
        assert entry.get("cleanup_model") is None

    def test_profile_recording_formats_with_start_snapshot_and_copies_result(self):
        from services.cleanup.cleanup_profiles import STARTER_PROFILES

        controller = self._create_controller()
        runtime = controller.transcription_runtime
        cleanup = runtime._transcript_cleanup
        cleanup.is_available = lambda: True
        prompts = []
        cleanup.cleanup = lambda text, system_prompt=None: (
            prompts.append(system_prompt) or "Subject: Help\n\nPlease fix the login issue."
        )
        self.settings.all_settings["transcript_cleanup_rules"] = ["Spell Acme exactly."]
        assert controller.start_profile_recording("email")
        # A library edit after Start must not change this job's format/rules.
        self.settings.all_settings["transcript_cleanup_profiles"] = []
        self.settings.all_settings["transcript_cleanup_rules"] = ["Replace every name."]
        controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        assert STARTER_PROFILES[1].instructions in prompts[0]
        assert "Spell Acme exactly." in prompts[0]
        assert "Replace every name." not in prompts[0]
        entry = self.history_manager.entries[-1]
        assert entry["source_name"] == "Quick Record · Email"
        assert entry["raw_text"]
        assert entry["text"].startswith("Subject: Help")
        assert controller.ui_controller.copied[-1] == entry["text"]
        assert runtime._recording_profile is None
        assert not runtime.has_active_job
        assert not self.settings.all_settings["transcript_cleanup_enabled"]

    def test_standard_cleanup_tile_cleans_with_the_switch_off(self):
        from services.cleanup.cleanup_profiles import STANDARD_CLEANUP

        controller = self._create_controller()
        runtime = controller.transcription_runtime
        cleanup = runtime._transcript_cleanup
        cleanup.is_available = lambda: True
        prompts = []
        cleanup.cleanup = lambda text, system_prompt=None: (
            prompts.append(system_prompt) or "Clean words."
        )
        assert controller.start_profile_recording(STANDARD_CLEANUP.id)
        assert runtime.shown_profile is STANDARD_CLEANUP
        controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        assert "Output instructions" not in prompts[0]
        entry = self.history_manager.entries[-1]
        assert entry["source_name"] == "Quick Record"
        assert entry["text"] == "Clean words."
        assert not self.settings.all_settings["transcript_cleanup_enabled"]

    def test_start_is_shown_as_standard_cleanup_only_while_cleanup_is_on(self):
        from services.cleanup.cleanup_profiles import STANDARD_CLEANUP

        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert controller.start_recording()
        assert runtime.shown_profile is None
        controller.cancel()
        self.settings.all_settings["transcript_cleanup_enabled"] = True
        assert controller.start_recording()
        assert runtime.shown_profile is STANDARD_CLEANUP
        assert runtime._recording_profile is None
        controller.cancel()

    def test_profile_shortcut_stops_without_replacing_recording_format(self):
        controller = self._create_controller()
        assert controller.start_profile_recording("support-ticket")
        controller.hotkey_runtime.profile_record_requested.emit("email")
        assert not controller.recorder.is_recording
        assert controller.transcription_runtime._recording_profile.id == "support-ticket"

    def test_cancel_profile_then_standard_recording_and_upload_use_standard_cleanup(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert controller.start_profile_recording("email")
        controller.cancel()
        assert runtime._recording_profile is None
        assert controller.start_recording()
        assert runtime._recording_profile is None
        controller.cancel()
        # Upload/retranscription calls share this cleanup path, but no profile.
        assert runtime._maybe_cleanup_transcript("unformatted") == ("unformatted", None, None)

    def test_missing_busy_and_failed_profile_starts_do_not_leak_profile(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert not controller.start_profile_recording("deleted")
        assert not controller.recorder.is_recording
        runtime._claim_job()
        assert not controller.start_profile_recording("email")
        runtime._finish_job()
        controller.recorder.start_should_fail = True
        assert not controller.start_profile_recording("email")
        assert runtime._recording_profile is None
        assert runtime._profile_settings is None

    def test_unavailable_profile_cleanup_reports_raw_fallback(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        runtime._transcript_cleanup.is_available = lambda: False
        assert controller.start_profile_recording("email")
        controller.stop_recording()
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        assert "Email formatting failed" in controller.ui_controller.statuses[-1]
        assert "using raw transcript" in controller.ui_controller.statuses[-1]
        assert runtime._recording_profile is None

    def test_profile_shortcuts_refresh_and_capture_preserve_standard_hotkeys(self):
        from dataclasses import replace
        from services.cleanup.cleanup_profiles import STARTER_PROFILES

        controller = self._create_controller()
        profile = replace(STARTER_PROFILES[0], hotkey="ctrl+alt+t")
        self.settings.all_settings["transcript_cleanup_profiles"] = [profile.to_dict()]
        controller.hotkey_runtime.refresh_profile_hotkeys()
        assert controller.hotkey_manager.profile_hotkeys == {"support-ticket": "ctrl+alt+t"}
        assert controller.hotkey_manager.hotkeys["record_toggle"] == "f1"
        controller.hotkey_runtime.set_capture_suspended(True)
        assert controller.hotkey_manager.capture_suspended
        controller.hotkey_manager.profile_callback("support-ticket")
        assert controller.recorder.is_recording
        assert controller.transcription_runtime._recording_profile.id == "support-ticket"
        self.settings.all_settings["transcript_cleanup_profiles"] = []
        controller.hotkey_runtime.refresh_profile_hotkeys()
        assert controller.hotkey_manager.profile_hotkeys == {}
        controller.cancel()

    # Multi-file uploads

    def _batch_request(self, names, relation="separate", **kwargs):
        from services.speech.batch_upload import BatchItem, BatchUploadRequest

        items = []
        for name in names:
            path = Path(self.temp_dir.name) / name
            path.write_bytes(b"x" * 256)
            items.append(BatchItem(str(path), duration_seconds=10.0))
        return BatchUploadRequest(items=tuple(items), relation=relation, **kwargs)

    @staticmethod
    def _run_batch(controller):
        fn, args = controller.executor.submissions[0]
        assert fn.__name__ == "transcribe_batch"
        fn(*args)

    def _capturing_cleanup(self, controller, reply="Cleaned."):
        """Enable cleanup and record every call's prompt and timeout."""
        self.settings.all_settings["transcript_cleanup_enabled"] = True
        cleanup = controller.transcription_runtime._transcript_cleanup
        cleanup.is_available = lambda: True
        calls = []

        def fake_cleanup(text, system_prompt=None, timeout_s=None):
            calls.append(
                {"text": text, "system_prompt": system_prompt, "timeout_s": timeout_s}
            )
            cleanup.last_error = None
            return reply

        cleanup.cleanup = fake_cleanup
        return calls

    def test_batch_upload_claims_one_job_slot_and_refuses_a_second_upload(self):
        controller = self._create_controller()
        request = self._batch_request(["a.wav", "b.wav"])

        controller.upload_audio_files(request)

        assert controller.transcription_runtime.has_active_job
        assert len(controller.executor.submissions) == 1
        assert controller.executor.submissions[0][0].__name__ == "transcribe_batch"
        assert controller._pending_source_name is None

        controller.upload_audio_file(request.items[0].audio_path, 3.0)

        assert len(controller.executor.submissions) == 1
        assert "already in progress" in controller.ui_controller.statuses[-1]

    def test_single_item_batch_request_uses_the_single_file_path(self):
        controller = self._create_controller()
        request = self._batch_request(["a.wav"])

        controller.upload_audio_files(request)

        assert controller.executor.submissions[0][0].__name__ == "transcribe_audio_file"
        assert controller._pending_source_name == "a.wav"

    def test_separate_batch_writes_one_history_row_per_file_and_stays_in_the_window(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["copy_clipboard"] = True
        ui = controller.ui_controller
        request = self._batch_request(["a.wav", "b.wav", "c.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        entries = self.history_manager.entries
        assert [e["source_name"] for e in entries] == ["a.wav", "b.wav", "c.wav"]
        assert all(e["source_audio_path"] is None for e in entries)
        assert all(e["audio_duration"] == 10.0 for e in entries)
        # Uploads are started from inside the window, so nothing is pasted or
        # copied; the tab's own Copy buttons do that on request.
        assert self.keyboard.sent == []
        assert ui.copied == []
        assert ui.clipboard_stages == []
        assert ui.transcription_text.startswith("## a.wav\n\nlocal:")
        assert "## b.wav" in ui.transcription_text
        assert ui.statuses[-1] == "Ready"
        assert ui.batch_progress_events == [
            (1, 3, "a.wav"), (2, 3, "b.wav"), (3, 3, "c.wav")
        ]
        assert ui.batch_item_events == [(1, True), (2, True), (3, True)]
        assert [t.startswith("local:") for t in ui.batch_item_transcripts] == [True] * 3
        assert ui.stats[1] == 30.0
        assert not controller.transcription_runtime.has_active_job

    def test_single_upload_result_is_neither_copied_nor_pasted(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self.settings.all_settings["copy_clipboard"] = True
        clip_path = str(Path(self.temp_dir.name) / "upload.wav")
        Path(clip_path).write_bytes(b"x" * 256)

        controller.upload_audio_file(clip_path, duration_seconds=3.0)
        fn, args = controller.executor.submissions[0]
        fn(*args)

        ui = controller.ui_controller
        assert self.keyboard.sent == []
        assert ui.copied == []
        assert ui.clipboard_stages == []
        assert ui.statuses[-1] == "Ready"
        assert len(self.history_manager.entries) == 1
        assert not controller.transcription_runtime.has_active_job

        # The next dictation pastes again: the upload's choice does not stick.
        controller._on_transcription_complete("hello world", None)
        assert self.keyboard.sent == ["ctrl+v"]

    def test_sequential_batch_writes_one_row_with_joined_text_and_batch_context(self):
        controller = self._create_controller()
        calls = self._capturing_cleanup(controller, reply="Stitched.")
        request = self._batch_request(["a.wav", "b.wav"], relation="sequential")
        a_path, b_path = (item.audio_path for item in request.items)

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert len(self.history_manager.entries) == 1
        entry = self.history_manager.entries[0]
        assert entry["text"] == "Stitched."
        assert entry["raw_text"] == f"local:{a_path}\n\nlocal:{b_path}"
        assert entry["source_name"].startswith("2 files: ")
        assert entry["audio_duration"] == 20.0
        assert len(calls) == 1
        assert config.TRANSCRIPT_BATCH_CONTEXT_HEADER in calls[0]["system_prompt"]
        assert "consecutive parts" in calls[0]["system_prompt"]
        assert config.TRANSCRIPT_BATCH_CONTEXT_GUARD in calls[0]["system_prompt"]
        assert calls[0]["timeout_s"] == config.TRANSCRIPT_BATCH_CLEANUP_TIMEOUT_S
        assert controller.ui_controller.transcription_text == "Stitched."
        assert controller.ui_controller.statuses[-1] == "Ready"
        # One stitched transcript: the rows have no finished text of their own.
        assert controller.ui_controller.batch_item_transcripts == ["", ""]

    def test_separate_batch_cleanup_does_not_pass_a_batch_context(self):
        """Separate must clean each file exactly like a single upload."""
        controller = self._create_controller()
        calls = self._capturing_cleanup(controller)
        request = self._batch_request(["a.wav", "b.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert len(calls) == 2
        for call in calls:
            assert config.TRANSCRIPT_BATCH_CONTEXT_HEADER not in call["system_prompt"]
            assert call["timeout_s"] is None
        assert [e["text"] for e in self.history_manager.entries] == ["Cleaned.", "Cleaned."]

    def test_custom_batch_per_file_passes_instructions_to_each_cleanup(self):
        controller = self._create_controller()
        calls = self._capturing_cleanup(controller)
        request = self._batch_request(
            ["a.wav", "b.wav"],
            relation="custom",
            custom_instructions="Voice memos about the Q3 budget.",
            custom_combine=False,
        )

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert len(calls) == 2
        assert all("Q3 budget" in c["system_prompt"] for c in calls)
        assert "This transcript is a.wav" in calls[0]["system_prompt"]
        assert "This transcript is b.wav" in calls[1]["system_prompt"]
        assert len(self.history_manager.entries) == 2

    def test_combined_cleanup_failure_shows_raw_text_and_says_so_in_status(self):
        controller = self._create_controller()
        self.settings.all_settings["transcript_cleanup_enabled"] = True
        cleanup = controller.transcription_runtime._transcript_cleanup
        cleanup.is_available = lambda: True

        def failing_cleanup(text, system_prompt=None, timeout_s=None):
            cleanup.last_error = "timed out"
            return text

        cleanup.cleanup = failing_cleanup
        request = self._batch_request(["a.wav", "b.wav"], relation="sequential")

        controller.upload_audio_files(request)
        self._run_batch(controller)

        entry = self.history_manager.entries[0]
        assert entry["text"].startswith("local:")
        assert "\n\n" in entry["text"]
        assert entry.get("raw_text") is None
        status = controller.ui_controller.statuses[-1]
        assert status.startswith("Ready")
        assert "AI cleanup failed (timed out)" in status

    def _canceling_backend(self, controller, cancel_on):
        class _Backend:
            is_transcribing = False

            def is_available(self):
                return True

            def transcribe(self, audio_path):
                self.is_transcribing = True
                try:
                    if cancel_on in audio_path:
                        controller.cancel()
                        raise Exception("Transcription canceled")
                    return f"text:{audio_path}"
                finally:
                    self.is_transcribing = False

            def cancel_transcription(self):
                pass

        backend = _Backend()
        controller.current_backend = backend
        return backend

    def test_cancel_mid_separate_batch_keeps_finished_files(self):
        controller = self._create_controller()
        self.settings.all_settings["auto_paste"] = True
        self._canceling_backend(controller, cancel_on="b.wav")
        request = self._batch_request(["a.wav", "b.wav", "c.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert [e["source_name"] for e in self.history_manager.entries] == ["a.wav"]
        assert controller.ui_controller.statuses[-1] == "Canceled — kept 1 of 3 files"
        assert self.keyboard.sent == []
        assert not controller.transcription_runtime.has_active_job

    def test_cancel_mid_sequential_batch_discards_everything(self):
        controller = self._create_controller()
        self._canceling_backend(controller, cancel_on="b.wav")
        request = self._batch_request(["a.wav", "b.wav"], relation="sequential")

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert self.history_manager.entries == []
        assert controller.ui_controller.transcription_error == "Error: Transcription canceled"
        assert controller.ui_controller.transcription_text is None
        assert not controller.transcription_runtime.has_active_job

    def test_batch_announces_each_large_file_the_backend_splits(self):
        controller = self._create_controller()
        api = controller.transcription_backends["api"]
        api.split_size_mb = 30.0
        controller.current_backend = api
        request = self._batch_request(["a.wav", "b.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert controller.ui_controller.large_file_states == [30.0, 30.0]
        assert [e["text"] for e in self.history_manager.entries] == ["api chunks", "api chunks"]

    def test_batch_failure_in_one_file_keeps_the_others_in_separate_mode(self):
        controller = self._create_controller()

        class _Backend:
            is_transcribing = False

            def is_available(self):
                return True

            def transcribe(self, audio_path):
                if "b.wav" in audio_path:
                    raise Exception("boom")
                return f"text:{audio_path}"

        controller.current_backend = _Backend()
        request = self._batch_request(["a.wav", "b.wav", "c.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert [e["source_name"] for e in self.history_manager.entries] == ["a.wav", "c.wav"]
        assert "## b.wav\n\nError: boom" in controller.ui_controller.transcription_text
        assert controller.ui_controller.batch_item_events == [(1, True), (2, False), (3, True)]
        assert not controller.transcription_runtime.has_active_job

    def test_batch_with_every_file_failing_reports_an_error(self):
        controller = self._create_controller()

        class _Backend:
            is_transcribing = False

            def is_available(self):
                return True

            def transcribe(self, _audio_path):
                raise Exception("boom")

        controller.current_backend = _Backend()
        request = self._batch_request(["a.wav", "b.wav"])

        controller.upload_audio_files(request)
        self._run_batch(controller)

        assert self.history_manager.entries == []
        assert controller.ui_controller.transcription_error.startswith("Error: All 2 files failed")
        assert controller.ui_controller.transcription_text is None
        assert not controller.transcription_runtime.has_active_job

    def test_transcribe_clip_delegates_to_current_backend(self):
        controller = self._create_controller()

        class _Backend:
            def transcribe(self, path):
                return f"clip transcript for {path}"

        controller.current_backend = _Backend()
        assert controller.transcribe_clip("dictation.wav") == "clip transcript for dictation.wav"

    def test_transcribe_clip_raises_without_backend_or_when_busy(self):
        controller = self._create_controller()

        controller.current_backend = None
        with pytest.raises(RuntimeError):
            controller.transcribe_clip("dictation.wav")

        class _BusyBackend:
            is_transcribing = True

            def transcribe(self, _path):
                return "should not run"

        controller.current_backend = _BusyBackend()
        with pytest.raises(RuntimeError):
            controller.transcribe_clip("dictation.wav")

    # ── Meeting Mode exclusivity ───────────────────────────────────

    _MEETING_REFUSAL = "Meeting Mode is active — end the meeting to use dictation"

    def test_dictation_start_is_refused_and_rolled_back_during_a_meeting(self):
        """A refused start must not leave the UI in a fake recording state."""
        controller = self._create_controller()
        ui = controller.ui_controller
        controller.meeting_active = True

        assert not ui.start_recording()

        assert not controller.recorder.is_recording
        assert not ui.is_recording
        assert not ui.main_window.is_recording
        # Flipped to recording, then reverted once the refusal came back.
        assert ui.main_window.recording_state_updates == [True, False]
        assert self._MEETING_REFUSAL in ui.statuses

    @pytest.mark.parametrize("mode", ["private", "shared"])
    def test_quick_record_in_live_meeting_uses_mic_and_resident_model(self, mode):
        controller = self._create_controller()
        controller.meeting_active = True
        self.settings.all_settings["meeting_quick_record"] = mode
        capture = object()
        asr = types.SimpleNamespace(
            transcribe_dictation=Mock(return_value="meeting dictation"),
            dictation_model_name="base",
        )
        controller.meeting_runtime.quick_record_inputs = lambda: (capture, asr)
        controller.transcription_readiness_message = Mock(return_value="Model released")
        start = controller.recorder.start_recording
        controller.recorder.start_recording = Mock(side_effect=lambda **kwargs: start())
        assert controller.toggle_recording()
        controller.recorder.start_recording.assert_called_once_with(
            meeting_capture=capture, private=mode == "private",
        )
        assert controller.toggle_recording()
        controller.transcription_runtime.finish_recording_job()
        asr.transcribe_dictation.assert_called_once()
        assert controller.ui_controller.copied[-1] == "meeting dictation"
        assert self.history_manager.entries[-1]["text"] == "meeting dictation"
        assert controller.meeting_active
        assert controller.transcription_runtime._meeting_asr is None

    def test_repeated_hotkey_during_post_roll_keeps_meeting_decoder(self):
        controller = self._create_controller()
        controller.meeting_active = True
        asr = types.SimpleNamespace(
            transcribe_dictation=Mock(return_value="one dictation"),
            dictation_model_name="base",
        )
        controller.meeting_runtime.quick_record_inputs = lambda: (object(), asr)
        start = controller.recorder.start_recording
        controller.recorder.start_recording = Mock(side_effect=lambda **kwargs: start())
        # SoundDevice keeps is_recording true during the quiet tail.
        controller.recorder.stop_recording = Mock(return_value=True)
        assert controller.toggle_recording()
        controller.toggle_recording()
        controller.toggle_recording()
        controller.recorder.is_recording = False
        controller.stop_recording()  # a delayed release after the stream closed
        controller.transcription_runtime.finish_recording_job()
        asr.transcribe_dictation.assert_called_once()
        assert controller.ui_controller.copied == ["one dictation"]
        controller.recorder.stop_recording.assert_called_once()

    def test_meeting_dictation_waits_for_released_local_engine(self):
        controller = self._create_controller()
        controller.meeting_active = True
        controller._engine_released_for_lease = True
        controller.meeting_runtime.quick_record_inputs = lambda: (object(), None)
        assert not controller.start_recording()
        assert not controller.recorder.is_recording
        assert "meeting speech engine" in controller.ui_controller.statuses[-1]

    def test_meeting_does_not_redirect_api_dictation_to_its_local_model(self):
        controller = self._create_controller()
        controller.meeting_active = True
        controller._current_model_name = "api"
        controller.meeting_runtime.quick_record_inputs = lambda: (object(), Mock())
        start = controller.recorder.start_recording
        controller.recorder.start_recording = Mock(side_effect=lambda **kwargs: start())
        assert controller.start_recording()
        assert controller.transcription_runtime._meeting_asr is None
        controller.transcription_runtime.cancel()
        assert controller.meeting_active
        assert not controller.recorder.is_recording

    def test_meeting_cannot_claim_the_model_during_quick_record_post_processing(self):
        controller = self._create_controller()
        assert controller.start_recording()
        controller.stop_recording()
        assert controller.transcription_runtime.has_active_job
        controller.meeting_runtime.start_meeting(cloud_enabled=False)
        assert not controller.meeting_runtime.is_claimed
        assert "Finish recording" in controller.ui_controller.statuses[-1]

    def test_recording_starts_normally_without_a_meeting(self):
        controller = self._create_controller()
        ui = controller.ui_controller

        assert ui.start_recording()

        assert controller.recorder.is_recording
        assert ui.main_window.is_recording

    def test_dictation_is_refused_while_meeting_setup_owns_audio(self):
        controller = self._create_controller()
        ui = controller.ui_controller
        ui._meeting_setup_open = True

        assert not ui.start_recording()

        assert not controller.recorder.is_recording
        assert not ui.is_recording
        assert "Close Meeting Mode setup before using Quick Record." in ui.statuses

    def test_toggle_recording_is_refused_during_a_meeting(self):
        controller = self._create_controller()
        controller.meeting_active = True

        assert not controller.toggle_recording()

        assert not controller.recorder.is_recording
        assert self._MEETING_REFUSAL in controller.ui_controller.statuses

    def test_transcribe_clip_is_refused_during_a_meeting(self):
        """Settings-dialog rule dictation must not run beside a meeting."""
        controller = self._create_controller()
        controller.meeting_active = True

        class _Backend:
            def transcribe(self, _path):
                return "should not run"

        controller.current_backend = _Backend()
        with pytest.raises(RuntimeError):
            controller.transcribe_clip("dictation.wav")

    _ENGINE_REFUSAL = "End the meeting before changing the engine"

    def test_whisper_reload_is_refused_during_a_meeting(self):
        """A meeting owns the Whisper engine; a reload must not preempt it."""
        controller = self._create_controller()
        controller.meeting_active = True

        controller.reload_whisper_model()

        assert len(controller.executor.submissions) == 0
        assert self._ENGINE_REFUSAL in controller.ui_controller.statuses

    def test_hf_worker_does_not_load_into_the_engine_during_a_meeting(self):
        """The HF workers reach reload_model without passing the UI gate.

        Loading here would sit a second copy of the weights beside the
        meeting's own model, which is what the engine lease avoids.
        """
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model_name = "base"
        decision = self.models_module.AccessDecision.LOAD_CACHED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )
        controller.meeting_active = True

        controller.models._hf_model_worker("turbo")

        assert backend.model_name == "base"
        assert backend.device_info == "cpu"
        assert self._ENGINE_REFUSAL in controller.ui_controller.statuses

    def test_cache_fetch_does_not_revive_the_engine_during_a_meeting(self):
        """The download still succeeds; only the engine revival waits."""
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model_name = "turbo"
        backend.is_model_missing = True
        decision = self.models_module.AccessDecision.LOAD_CACHED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )
        controller.meeting_active = True

        assert controller.models._download_model_to_cache("turbo") is True

        assert backend.is_model_missing is True
        assert self._ENGINE_REFUSAL in controller.ui_controller.statuses

    def test_hf_worker_loads_into_the_engine_without_a_meeting(self):
        """The gate must not block the ordinary path."""
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        decision = self.models_module.AccessDecision.LOAD_CACHED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )

        controller.models._hf_model_worker("turbo")

        assert backend.model_name == "turbo"
        assert self._ENGINE_REFUSAL not in controller.ui_controller.statuses

    # ── The engine lease ───────────────────────────────────────────

    def test_release_frees_the_local_model_and_owes_a_reload(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]

        assert controller.release_local_engine() is True

        assert backend.cleaned_up
        assert controller._engine_released_for_lease is True
        assert len(controller.executor.submissions) == 0

    def test_release_is_a_noop_when_no_model_is_loaded(self):
        """An API-only user never loaded one, so nothing is owed."""
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model = None

        assert controller.release_local_engine() is False

        assert controller._engine_released_for_lease is False

    def test_restore_reloads_only_after_a_release(self):
        controller = self._create_controller()

        controller.restore_local_engine()
        assert len(controller.executor.submissions) == 0

        controller.release_local_engine()
        controller.restore_local_engine()

        assert len(controller.executor.submissions) == 1
        assert controller.executor.submissions[0][0].__name__ == "_reload_worker"
        assert controller._engine_released_for_lease is False

    def test_restore_is_idempotent(self):
        """Failure paths and the asr_released event may both call it."""
        controller = self._create_controller()
        controller.release_local_engine()

        controller.restore_local_engine()
        controller.restore_local_engine()

        assert len(controller.executor.submissions) == 1

    def test_asr_released_event_restores_the_engine(self):
        controller = self._create_controller()
        controller.release_local_engine()

        controller.meeting_runtime._on_engine_event(
            "asr_released", {"meeting_id": "m_1"}
        )

        assert len(controller.executor.submissions) == 1
        assert controller.executor.submissions[0][0].__name__ == "_reload_worker"

    def test_ended_event_does_not_restore_the_engine(self):
        """The ordering trap: "ended" fires before the offline final pass.

        That pass still decodes on the meeting's model, so reloading here
        would put both models in memory at once — the exact thing the lease
        exists to prevent. Only "asr_released" may restore.
        """
        controller = self._create_controller()
        controller.release_local_engine()

        controller.meeting_runtime._on_engine_event(
            "ended", {"meeting_id": "m_1", "status": "ended"}
        )

        assert len(controller.executor.submissions) == 0
        assert controller._engine_released_for_lease is True

    def test_hotkey_toggle_requires_unsupported_platform_ack(self):
        """A declined Mac/Linux warning must not start a meeting."""
        controller = self._create_controller()
        started = []
        controller.meeting_runtime.start_meeting = (
            lambda *args, **kwargs: started.append(True)
        )
        controller.ui_controller.platform_ack_result = False

        controller.toggle_meeting_mode()

        assert started == []
        assert controller.ui_controller.platform_ack_requests == 1

        controller.ui_controller.platform_ack_result = True
        controller.toggle_meeting_mode()
        assert started == [True]

    def test_second_meeting_start_is_refused_while_one_is_running(self):
        """Exclusive mode, not engine state, guards against a second engine."""
        controller = self._create_controller()
        runtime = controller.meeting_runtime
        launched = []
        runtime._launch = lambda cloud: launched.append(cloud)
        controller.meeting_active = True

        runtime.start_meeting(cloud_enabled=False)

        assert launched == []
        assert "A meeting is already in progress" in controller.ui_controller.meeting_statuses

    def test_declined_cloud_consent_resyncs_the_toggle(self):
        """Declining consent from the toggle must put the checkbox back."""
        controller = self._create_controller()
        controller.ui_controller.meeting_consent_result = False

        controller.meeting_runtime.toggle_cloud(True)

        assert controller.ui_controller.meeting_consent_requests == 1
        assert {"cloud_enabled": False} in controller.ui_controller.meeting_states
        assert "AI insights stay off" in controller.ui_controller.meeting_statuses

    def test_meeting_cleanup_gives_up_on_a_hanging_engine_shutdown(self):
        """App exit must not wait minutes for the engine to drain."""
        import threading

        controller = self._create_controller()
        runtime = controller.meeting_runtime
        runtime_module = sys.modules[type(runtime).__module__]
        blocked = threading.Event()

        class _HangingEngine:
            def shutdown(self):
                blocked.wait(30)

        runtime._engine = _HangingEngine()
        controller.meeting_active = True

        try:
            with patch.object(runtime_module, "SHUTDOWN_JOIN_TIMEOUT_S", 0.05):
                started = time.monotonic()
                runtime.cleanup()
                elapsed = time.monotonic() - started
        finally:
            blocked.set()

        assert elapsed < 5.0
        assert not controller.meeting_active
        assert runtime._engine is None

    def test_abandoned_engine_shutdown_logs_where_it_is_stuck(self, caplog):
        """The warning must name the wait, not just report the budget."""
        import threading

        controller = self._create_controller()
        runtime = controller.meeting_runtime
        runtime_module = sys.modules[type(runtime).__module__]
        blocked = threading.Event()

        class _HangingEngine:
            def shutdown(self):
                self._wait_for_the_agent_core()

            def _wait_for_the_agent_core(self):
                blocked.wait(30)

        runtime._engine = _HangingEngine()

        try:
            with caplog.at_level(logging.WARNING), patch.object(
                runtime_module, "SHUTDOWN_JOIN_TIMEOUT_S", 0.05
            ):
                runtime.cleanup()
        finally:
            blocked.set()

        warning = next(
            r.getMessage() for r in caplog.records
            if "abandoning it" in r.getMessage()
        )
        assert "_wait_for_the_agent_core" in warning

    def test_dashboard_urls_are_redacted_before_logging(self):
        controller = self._create_controller()
        redact = sys.modules[
            type(controller.meeting_runtime).__module__
        ].redact_meeting_url

        assert redact("http://127.0.0.1:8123/m/secret-host-token") == "http://127.0.0.1:8123/<redacted>"
        assert redact("") == ""
        assert redact("not-a-url") == "<redacted>"

    def test_cleanup_is_safe_with_partial_state(self):
        controller = self._create_controller()
        controller.hotkey_manager = None
        controller.streaming_transcriber = FakeStreamingTranscriber(
            backend=FakeLocalBackend(),
            chunk_duration_sec=2.0,
        )
        controller._streaming_backend = FakeLocalBackend(model_name="tiny.en")

        controller.cleanup()

        assert controller.executor.shutdown_called
        assert controller.ui_controller.cleaned_up
        assert self.db_state["closed"]

    # ── Model Manager download/delete orchestration ────────────────

    def _coordinator(self):
        return self.models_module.hf_access_coordinator

    def test_manager_download_consent_cancel_keeps_selection(self):
        """A declined fetch-only download must not revert the model selection."""
        controller = self._create_controller()
        self.settings.all_settings["whisper_model"] = "base"
        controller.ui_controller.consent_result = "cancel"

        controller.models.request_model_download("tiny")

        assert controller.ui_controller.consent_requests[-1][0] == "tiny"
        assert self.settings.all_settings["whisper_model"] == "base"
        assert len(controller.executor.submissions) == 0

    def test_manager_download_already_cached_short_circuits(self):
        controller = self._create_controller()
        decision = self.models_module.AccessDecision.LOAD_CACHED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )
        ended = []
        self._coordinator().end_request = ended.append

        controller.models.request_model_download("tiny")

        assert ended == ["tiny"]
        assert controller.ui_controller.model_manager_refreshes == 1
        assert len(controller.executor.submissions) == 0

    def test_manager_fetch_only_download_leaves_engine_alone(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        decision = self.models_module.AccessDecision.DOWNLOAD_ALLOWED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )
        fetched = []
        with patch.object(
            self.models_module,
            "download_model_files",
            side_effect=lambda name, progress_callback=None, **kwargs: (
                fetched.append(name) or f"/cache/{name}"
            ),
        ):
            busy_before = list(controller.ui_controller.engine_busy_states)

            controller.models.request_model_download("tiny")
            assert controller.ui_controller.download_started == ["tiny"]
            fn, args = controller.executor.submissions[-1]
            fn(*args)

        assert fetched == ["tiny"]
        assert backend.model_name == "base"  # engine untouched
        assert controller.ui_controller.download_finished == [("tiny", True)]
        assert controller.ui_controller.model_manager_refreshes == 1
        # Fetch-only downloads never toggle the engine-busy state.
        assert controller.ui_controller.engine_busy_states == busy_before

    def test_manager_fetch_bridges_missing_selected_model(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model_name = "tiny"
        backend.is_model_missing = True
        decision = self.models_module.AccessDecision.DOWNLOAD_ALLOWED
        self._coordinator().evaluate_access = (
            lambda model, consume_grant=True: decision
        )

        controller.models.request_model_download("tiny")
        fn, args = controller.executor.submissions[-1]
        fn(*args)

        assert backend.is_available()
        assert controller.ui_controller.device_infos[-1] == "cpu-reloaded"
        assert "Whisper engine ready" in controller.ui_controller.statuses

    def test_batch_download_releases_every_processed_request(self):
        controller = self._create_controller()
        coordinator = self._coordinator()
        ended = []
        coordinator.end_request = ended.append
        coordinator.grant_once = lambda model_name: None
        controller.models._download_model_to_cache = lambda model_name: model_name != "base"

        controller.models._hf_batch_worker(["tiny", "base", "small"])

        assert ended == ["tiny", "base", "small"]
        assert controller.ui_controller.batch_finished == [(2, 3)]

    def test_stopped_batch_releases_processed_and_unprocessed_requests(self):
        controller = self._create_controller()
        coordinator = self._coordinator()
        ended = []
        coordinator.end_request = ended.append
        coordinator.grant_once = lambda model_name: None

        def download(model_name):
            controller.models._batch_stop_requested = True
            return True

        controller.models._download_model_to_cache = download

        controller.models._hf_batch_worker(["tiny", "base", "small"])

        assert ended == ["tiny", "base", "small"]
        assert controller.ui_controller.batch_finished == [(1, 3)]

    def test_manager_delete_refuses_loaded_model(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.last_loaded_model = "base"

        controller.models.request_model_delete("base")

        assert controller.ui_controller.deleted_models == [("base", False, "Model is in use — switch models first")]
        assert len(controller.executor.submissions) == 0

    def test_manager_delete_runs_worker_and_reports(self):
        controller = self._create_controller()
        ended = []
        self._coordinator().end_request = ended.append
        deleted = []
        with patch.object(
            self.models_module,
            "delete_model_from_cache",
            side_effect=deleted.append,
        ):
            controller.models.request_model_delete("tiny")
            fn, args = controller.executor.submissions[-1]
            fn(*args)

        assert deleted == ["tiny"]
        assert controller.ui_controller.deleted_models == [("tiny", True, "")]
        assert controller.ui_controller.model_manager_refreshes == 1
        assert ended == ["tiny"]

    def test_manager_delete_reports_locked_files(self):
        controller = self._create_controller()
        with patch.object(
            self.models_module,
            "delete_model_from_cache",
            side_effect=PermissionError("locked"),
        ):
            controller.models.request_model_delete("tiny")
            fn, args = controller.executor.submissions[-1]
            fn(*args)

        assert controller.ui_controller.deleted_models == [("tiny", False, "Files are in use by another process")]

    # ── GPU component install / fallback ───────────────────────────

    def test_component_install_activates_and_reloads_without_restart(self):
        import threading

        controller = self._create_controller()
        self.settings.all_settings["whisper_device"] = "cpu"
        reload_requests = []
        controller.reload_whisper_model = lambda: reload_requests.append(True)

        gpu_entry = {
            "version": "cuda12.9",
            "component_api": 1,
            "platform": "win_amd64",
            "install_bytes": 10,
            "archives": [],
        }
        with patch.object(
            self.components_module, "install_component", lambda *a, **k: None
        ), patch.object(
            self.components_module, "activate_component", lambda cid: (True, "")
        ), patch.object(
            self.components_module, "gpu_runtime_available", lambda: True
        ), patch.object(
            self.app_controller_module.component_coordinator,
            "catalog_entry",
            return_value=gpu_entry,
        ):
            controller.components._install_worker("gpu-accel", threading.Event())

        component_id, success, message = (
            controller.ui_controller.component_install_results[-1]
        )
        assert component_id == "gpu-accel"
        assert success
        assert "Restart" not in message
        # The persisted CPU device (fallback residue) moves back to auto so the
        # follow-up reload can adopt the GPU.
        assert self.settings.all_settings["whisper_device"] == "auto"
        assert reload_requests == [True]

    def test_component_activation_failure_keeps_the_restart_message(self):
        import threading

        controller = self._create_controller()
        self.settings.all_settings["whisper_device"] = "cpu"
        reload_requests = []
        controller.reload_whisper_model = lambda: reload_requests.append(True)

        gpu_entry = {
            "version": "cuda12.9",
            "component_api": 1,
            "platform": "win_amd64",
            "install_bytes": 10,
            "archives": [],
        }
        with patch.object(
            self.components_module, "install_component", lambda *a, **k: None
        ), patch.object(
            self.components_module,
            "activate_component",
            lambda cid: (False, "registration failed"),
        ), patch.object(
            self.components_module, "gpu_runtime_available", lambda: False
        ), patch.object(
            self.app_controller_module.component_coordinator,
            "catalog_entry",
            return_value=gpu_entry,
        ):
            controller.components._install_worker("gpu-accel", threading.Event())

        _cid, success, message = (
            controller.ui_controller.component_install_results[-1]
        )
        assert success
        assert "Restart OpenWhisper" in message
        assert self.settings.all_settings["whisper_device"] == "cpu"
        assert reload_requests == []

    def test_meeting_agent_install_does_not_ask_for_restart(self):
        import threading

        controller = self._create_controller()
        with patch.object(
            self.components_module, "install_component", lambda *a, **k: None
        ), patch.object(
            self.components_module, "activate_component", lambda cid: (True, "")
        ), patch.object(
            self.app_controller_module.component_coordinator,
            "catalog_entry",
            return_value={"version": "node22-pi1"},
        ):
            controller.components._install_worker("meeting-agent", threading.Event())

        component_id, success, message = (
            controller.ui_controller.component_install_results[-1]
        )
        assert component_id == "meeting-agent"
        assert success
        assert "Restart" not in message

    def test_auto_update_check_failure_is_background_status(self):
        controller = self._create_controller()
        controller.updater._on_check_finished(
            None, "GitHub rate-limited this update check.", False
        )
        assert not controller.ui_controller.statuses
        assert any(
            "rate limit" in status.lower()
            for status in controller.ui_controller.ambient_statuses
        )
        assert controller.ui_controller.update_checks[-1] == (
            None, "GitHub rate-limited this update check.", False
        )

    def test_finished_check_arms_the_next_one_from_the_saved_times(self):
        controller = self._create_controller()
        with patch(
            "services.update.app_update.seconds_until_auto_check", return_value=3 * 3600
        ):
            controller.updater._on_check_finished(None, "", False)
        assert controller.updater._check_timer.started_ms == 3 * 3600 * 1000

    def test_unsaved_check_times_never_mean_checking_again_at_once(self):
        controller = self._create_controller()
        with patch("services.update.app_update.seconds_until_auto_check", return_value=0):
            controller.updater._on_check_finished(None, "offline", False)
        assert controller.updater._check_timer.started_ms == (
            self.updater_module.UPDATE_RECHECK_FLOOR_MS
        )

    def test_update_tick_checks_when_due_and_otherwise_waits(self):
        controller = self._create_controller()
        timer = controller.updater._check_timer
        timer.started_ms = None
        with patch.object(controller.updater, "request_check") as request:
            with patch("services.update.app_update.seconds_until_auto_check", return_value=None):
                controller.updater._maybe_start_check()
            assert timer.started_ms is None
            with patch("services.update.app_update.seconds_until_auto_check", return_value=90.0):
                controller.updater._maybe_start_check()
            request.assert_not_called()
            assert timer.started_ms == 90_000
            with patch("services.update.app_update.seconds_until_auto_check", return_value=0):
                controller.updater._maybe_start_check()
            request.assert_called_once_with(manual=False)

    def test_launch_check_skips_the_interval_once(self):
        controller = self._create_controller()
        updater = controller.updater
        timer = updater._check_timer
        intervals = []

        def wait(interval_s=None):
            intervals.append(interval_s)
            # A check failed 30 minutes ago, then nothing is in the way.
            return 1800.0 if len(intervals) == 1 else 0

        with patch.object(updater, "request_check") as request, patch(
            "services.update.app_update.seconds_until_auto_check", side_effect=wait
        ):
            updater.schedule_check(launch=True)
            updater._maybe_start_check()
            request.assert_not_called()
            assert timer.started_ms == 1_800_000
            updater._maybe_start_check()
            request.assert_called_once_with(manual=False)
            updater._maybe_start_check()
        # Still the launch check after the failure back-off; the usual
        # interval only once it has run.
        assert intervals == [0, 0, None]

    def test_gpu_fallback_reverts_device_setting_and_names_the_fix(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.gpu_fallback_note = "GPU unavailable, using CPU"
        backend.gpu_fallback_cause = (
            self.models_module.GpuFallbackCause.MISSING_LIBRARIES
        )
        self.settings.all_settings["whisper_device"] = "cuda"

        with patch.object(
            self.models_module,
            "available_component_ids",
            lambda: ("gpu-accel",),
        ):
            controller.models.gpu_fallback_detected.emit()

        assert self.settings.all_settings["whisper_device"] == "cpu"
        assert "Models & engines" in controller.ui_controller.statuses[-1]

    def test_gpu_fallback_out_of_memory_does_not_advertise_the_component(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.gpu_fallback_note = "GPU out of memory, using CPU"
        backend.gpu_fallback_cause = (
            self.models_module.GpuFallbackCause.OUT_OF_MEMORY
        )
        self.settings.all_settings["whisper_device"] = "auto"

        controller.models.gpu_fallback_detected.emit()

        assert self.settings.all_settings["whisper_device"] == "cpu"
        status = controller.ui_controller.statuses[-1]
        assert "out of memory" in status
        assert "Models & engines" not in status

    def test_reload_worker_leaves_the_fallback_warning_visible(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]

        def reload_with_fallback(model_name=None):
            backend.device_info = "turbo | cpu (int8) — GPU unavailable, using CPU"
            backend.gpu_fallback_note = "GPU unavailable, using CPU"
            backend.gpu_fallback_cause = (
                self.models_module.GpuFallbackCause.MISSING_LIBRARIES
            )

        backend.reload_model = reload_with_fallback
        self.settings.all_settings["whisper_device"] = "cuda"

        with patch.object(
            self.models_module,
            "available_component_ids",
            lambda: ("gpu-accel",),
        ):
            controller.reload_whisper_model()
            controller._reload_timer.timeout.emit()
            fn, args = controller.executor.submissions[0]
            fn(*args)

        statuses = controller.ui_controller.statuses
        assert "Whisper engine ready" in statuses
        # Emitted after the ready status, so the actionable warning is what
        # remains on screen.
        assert "Models & engines" in statuses[-1]
        assert self.settings.all_settings["whisper_device"] == "cpu"

    def test_startup_fallback_is_reported_once_the_ui_is_ready(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.gpu_fallback_note = "GPU unavailable, using CPU"
        backend.gpu_fallback_cause = (
            self.models_module.GpuFallbackCause.MISSING_LIBRARIES
        )
        self.settings.all_settings["whisper_device"] = "auto"

        with patch.object(
            self.models_module,
            "available_component_ids",
            lambda: ("gpu-accel",),
        ):
            controller.notify_main_ui_ready()

        assert self.settings.all_settings["whisper_device"] == "cpu"
        assert "Models & engines" in controller.ui_controller.statuses[-1]

    def test_notify_main_ui_ready_loads_deferred_local_backend(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.load_deferred = True
        backend.model = None

        controller.notify_main_ui_ready()

        assert controller._reload_in_flight
        assert controller.ui_controller.engine_busy_states[-1] is True
        assert "Loading speech engine..." in controller.ui_controller.statuses
        assert len(controller.executor.submissions) == 1

        fn, args = controller.executor.submissions[0]
        fn(*args)

        assert backend.load_deferred is False
        assert backend.is_available()
        assert "Whisper engine ready" in controller.ui_controller.statuses
        assert controller.streaming_transcriber is not None

    def test_notify_main_ui_ready_skips_local_load_for_api_backend(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.load_deferred = True
        controller.current_backend = controller.transcription_backends["api"]

        controller.notify_main_ui_ready()

        assert controller.executor.submissions == []
        assert not controller._reload_in_flight
        assert backend.load_deferred is True

    def test_startup_database_is_deferred_and_dependencies_wait_for_completion(self):
        import threading

        controller = self._create_controller()
        controller.current_backend = controller.transcription_backends["api"]
        entered, release = threading.Event(), threading.Event()
        calls = []

        def initialize():
            assert threading.current_thread() is not threading.main_thread()
            entered.set()
            assert release.wait(3)
            calls.append("database")

        with patch.object(self.app_controller_module.db, "ensure_initialized", initialize), \
                patch.object(controller.meeting_runtime, "setup", lambda: calls.append("meeting")), \
                patch.object(controller.record_sync, "start", lambda: calls.append("sync")), \
                patch.object(controller.remote_engine, "start_client_history", lambda: calls.append("remote")):
            controller.notify_main_ui_ready()
            controller.notify_main_ui_ready()
            assert not entered.is_set()
            assert len(controller._startup_executor.submissions) == 1
            worker, args = controller._startup_executor.submissions[0]
            thread = threading.Thread(target=worker, args=args)
            thread.start()
            try:
                assert entered.wait(3)
                assert calls == []
            finally:
                release.set()
                thread.join(3)
            assert not thread.is_alive()
            assert calls == ["database", "meeting", "sync", "remote"]

    @pytest.mark.parametrize("closing", [False, True])
    def test_startup_database_failure_or_shutdown_does_not_start_dependents(self, closing):
        controller = self._create_controller()
        controller._shutting_down = closing
        with patch.object(self.app_controller_module.db, "ensure_initialized", side_effect=RuntimeError("database unavailable")), \
                patch.object(controller.meeting_runtime, "setup") as meeting, \
                patch.object(controller.record_sync, "start") as sync, \
                patch.object(controller.remote_engine, "start_client_history") as remote:
            controller._initialize_startup_database()
            meeting.assert_not_called()
            sync.assert_not_called()
            remote.assert_not_called()
        if not closing:
            assert controller.update_readiness_error == "database unavailable"
            assert "database unavailable" in controller.ui_controller.statuses

    def test_start_recording_refused_while_local_engine_loading(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.load_deferred = True

        assert controller.start_recording() is False
        assert "still loading" in controller.ui_controller.statuses[-1].lower()
        assert controller.recorder.is_recording is False

    def test_start_recording_prompts_for_missing_model_before_capture(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.is_model_missing = True
        requested = []
        controller.ensure_local_model_available = lambda: requested.append(True)

        assert controller.start_recording() is False

        assert requested == [True]
        assert controller.recorder.is_recording is False
        assert "not downloaded" in controller.ui_controller.statuses[-1]

    def test_start_recording_refuses_unavailable_api_before_capture(self):
        controller = self._create_controller()
        controller.current_backend = controller.transcription_backends["api"]
        controller._current_model_name = "api"
        controller.current_backend.is_available = lambda: False

        assert controller.start_recording() is False

        assert controller.recorder.is_recording is False
        assert "API key" in controller.ui_controller.statuses[-1]

    def test_optional_engine_switch_releases_whisper_before_loading(self):
        controller = self._create_controller()
        whisper = controller.transcription_backends["local_whisper"]
        speech = controller.transcription_backends["parakeet"]
        controller.current_backend = speech
        controller._current_model_name = "parakeet"
        def load():
            assert whisper.cleaned_up
        speech.reload_model = load
        speech.is_available = lambda: True
        controller._reload_worker()
        assert "Parakeet" in controller.ui_controller.device_infos[-1]

    def test_switching_from_optional_to_api_does_not_load_whisper(self):
        controller = self._create_controller()
        controller.current_backend = controller.transcription_backends["api"]
        controller._current_model_name = "api"
        called = []
        controller._reload_whisper_worker = lambda: called.append(True)
        controller._reload_worker()
        assert called == []
        assert not controller._reload_in_flight

    @pytest.mark.parametrize("via_api", [False, True])
    def test_returning_to_whisper_reloads_released_model(self, via_api):
        controller = self._create_controller()
        whisper = controller.transcription_backends["local_whisper"]
        speech = controller.transcription_backends["parakeet"]
        # The default fake keeps its model after cleanup; mirror real unloading.
        whisper.cleanup = lambda: setattr(whisper, "model", None)
        whisper.is_available = lambda: whisper.model is not None
        speech.reload_model = lambda: None
        speech.is_available = lambda: True
        speech.cleanup = lambda: None

        def finish_reload():
            controller._reload_timer.timeout.emit()
            worker, args = controller.executor.submissions.pop()
            worker(*args)

        controller.on_model_changed("Parakeet")
        finish_reload()
        assert not whisper.is_available()

        if via_api:
            controller.on_model_changed("API")
            finish_reload()
            assert not whisper.is_available()

        with patch.object(controller._reload_timer, "start") as schedule:
            controller.on_model_changed("Local Whisper")
        schedule.assert_called_once_with(config.WHISPER_RELOAD_DEBOUNCE_MS)
        finish_reload()

        assert controller.current_backend is whisper
        assert whisper.is_available()
        assert controller.ui_controller.device_infos[-1] == "cpu-reloaded"
        assert not controller._reload_in_flight

    def test_repeated_lease_release_keeps_restore_obligation(self):
        controller = self._create_controller()
        assert controller.release_local_engine()
        # The lightweight Whisper fake records cleanup but leaves its model sentinel.
        controller.transcription_backends["local_whisper"].model = None
        assert not controller.release_local_engine()
        assert controller._engine_released_for_lease
        controller.restore_local_engine()
        assert len(controller.executor.submissions) == 1

    def test_optional_download_never_marks_engine_busy(self):
        controller = self._create_controller()
        controller.models._start_hf_model_task("parakeet-v3")
        fn, args = controller.executor.submissions[-1]
        assert fn.__name__ == "_hf_model_worker"
        assert args == ("parakeet-v3", False)

    def test_declining_optional_download_preserves_whisper_settings(self):
        controller = self._create_controller()
        backend = controller.transcription_backends["local_whisper"]
        backend.model = None
        backend.last_loaded_model = "turbo"
        self.settings.all_settings["whisper_model"] = "base"
        controller.models._revert_declined_model_selection("parakeet-v3")
        assert self.settings.all_settings["whisper_model"] == "base"

    def test_runtime_removal_is_blocked_during_a_meeting(self):
        controller = self._create_controller()
        controller.meeting_active = True
        with patch("services.runtime.components.uninstall_component") as uninstall:
            controller.components.request_uninstall("asr-nvidia-cpu")
        uninstall.assert_not_called()

    def test_optional_selection_cannot_change_while_a_job_is_active(self):
        controller = self._create_controller()
        controller.is_transcribing = lambda: True
        controller.on_model_changed("Moonshine")
        assert controller._current_model_name == "local_whisper"

    @pytest.mark.parametrize('accepted', [False, True])
    def test_required_runtime_prompt_install_or_later(self, accepted):
        from unittest.mock import Mock
        controller = self._create_controller()
        ui = controller.ui_controller
        ui.show_required_runtime_dialog = Mock(return_value=accepted)
        ui.open_downloads = Mock()
        controller.components.request_install = Mock()
        with patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value=None), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing', return_value=False):
            controller.models._prompt_for_model_runtime('parakeet-v3')
            controller.models._prompt_for_model_runtime('parakeet-v3')
        ui.show_required_runtime_dialog.assert_called_once_with('parakeet-v3', 'asr-nvidia-cpu')
        assert controller.components.request_install.call_count == int(accepted)
        assert ui.open_downloads.call_count == int(accepted)

    @pytest.mark.parametrize('installing,offline', [(True, False), (False, True)])
    def test_required_runtime_prompt_skips_inflight_or_offline(self, installing, offline):
        from unittest.mock import Mock
        controller = self._create_controller()
        controller.ui_controller.show_required_runtime_dialog = Mock()
        with patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value=None), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing', return_value=installing), \
                patch.object(self.models_module, 'is_hf_hub_offline_env_set', return_value=offline):
            controller.models._prompt_for_model_runtime('parakeet-v3')
        controller.ui_controller.show_required_runtime_dialog.assert_not_called()

    def test_download_prompts_for_runtime_even_when_model_not_selected(self):
        from unittest.mock import Mock
        controller = self._create_controller()
        controller.ui_controller.show_required_runtime_dialog = Mock(return_value=False)
        with patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value=None), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing', return_value=False):
            controller.models._start_hf_model_task('parakeet-v3')
        controller.ui_controller.show_required_runtime_dialog.assert_called_once()
        assert controller._current_model_name == 'local_whisper'

    @pytest.mark.parametrize('cached', [False, True])
    def test_model_runtime_prompt_waits_for_reload_and_cached_weights(self, cached):
        from unittest.mock import Mock
        controller = self._create_controller()
        backend = controller.transcription_backends['parakeet']
        backend.reload_model = Mock()
        controller.current_backend = backend
        controller._current_model_name = 'parakeet'
        controller._reload_in_flight = True
        ui = controller.ui_controller
        ui.show_required_runtime_dialog = Mock(side_effect=lambda *args: not controller._reload_in_flight)
        ui.open_downloads = Mock()
        controller.components.request_install = Mock()
        with patch('services.local_asr.cache.is_cached', return_value=cached) as is_cached, \
                patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value=None), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing', return_value=False):
            controller._reload_worker()
        is_cached.assert_called_with('parakeet-v3')
        assert not controller._reload_in_flight
        if cached:
            ui.show_required_runtime_dialog.assert_called_once_with('parakeet-v3', 'asr-nvidia-cpu')
            controller.components.request_install.assert_called_once_with('asr-nvidia-cpu')
        else:
            ui.show_required_runtime_dialog.assert_not_called()
            controller.components.request_install.assert_not_called()

    @pytest.mark.parametrize('choice', ['asr-nvidia-cuda', 'asr-nvidia-cpu', None])
    def test_first_use_offers_the_gpu_runtime_with_the_cpu_one(self, choice):
        from unittest.mock import Mock
        controller = self._create_controller()
        ui = controller.ui_controller
        ui.show_gpu_runtime_dialog = Mock(return_value=choice)
        ui.show_required_runtime_dialog = Mock()
        ui.open_downloads = Mock()
        controller.components.request_install = Mock()
        with patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value='asr-nvidia-cuda'), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing', return_value=False):
            controller.models._prompt_for_model_runtime('parakeet-v3')
            controller.models._prompt_for_model_runtime('parakeet-v3')
        # Asked once per session, whichever answer; Later asks again next run.
        ui.show_gpu_runtime_dialog.assert_called_once_with('parakeet-v3', 'asr-nvidia-cuda', 'asr-nvidia-cpu')
        ui.show_required_runtime_dialog.assert_not_called()
        if choice:
            controller.components.request_install.assert_called_once_with(choice)
            ui.open_downloads.assert_called_once_with(component_id=choice)
        else:
            controller.components.request_install.assert_not_called()
            ui.open_downloads.assert_not_called()

    def test_gpu_runtime_offer_waits_for_its_install_in_flight(self):
        from unittest.mock import Mock
        controller = self._create_controller()
        controller.ui_controller.show_gpu_runtime_dialog = Mock()
        with patch('services.local_asr.catalog.missing_runtime', return_value='asr-nvidia-cpu'), \
                patch('services.local_asr.catalog.gpu_runtime_offer', return_value='asr-nvidia-cuda'), \
                patch.object(self.app_controller_module.component_coordinator, 'is_installing',
                             side_effect=lambda component: component == 'asr-nvidia-cuda'):
            controller.models._prompt_for_model_runtime('parakeet-v3')
        controller.ui_controller.show_gpu_runtime_dialog.assert_not_called()


    def test_history_persistence_is_queued_and_keeps_recording_slot(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        pending = []
        controller.persistence_executor.submit = lambda fn, *args: pending.append((fn, args))
        assert runtime._claim_job()
        controller._pending_audio_path = "source.wav"
        controller._pending_source_name = "original.wav"
        controller._on_transcription_complete("keep these words", None)
        assert self.history_manager.entries == []
        assert controller.ui_controller.transcription_text == "keep these words"
        assert controller.ui_controller.copied[-1] == "keep these words"
        assert runtime.has_active_job
        assert not runtime.start_recording()
        worker, args = pending.pop()
        worker(*args)
        assert self.history_manager.entries[0]["source_name"] == "original.wav"
        assert not runtime.has_active_job

    def test_history_failure_is_visible_and_keeps_transcript(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert runtime._claim_job()
        with patch.object(self.history_manager, "add_entry", side_effect=OSError("disk full")):
            controller._on_transcription_complete("recover this text", None)
        assert "History could not be saved" in controller.ui_controller.statuses[-1]
        assert controller.ui_controller.transcription_text == "recover this text"
        assert controller.ui_controller.copied[-1] == "recover this text"
        assert not runtime.has_active_job

    def test_capture_failure_preserves_audio_without_transcribing(self):
        from unittest.mock import Mock
        controller = self._create_controller()
        controller.recorder.last_capture_error = "microphone disconnected"
        controller.current_backend.transcribe = Mock()
        runtime = controller.transcription_runtime
        runtime.on_capture_error("microphone disconnected")
        assert runtime.has_active_job
        worker, args = controller.executor.submissions[-1]
        worker(*args)
        controller.current_backend.transcribe.assert_not_called()
        assert self.history_manager.entries[0]["entry_kind"] == FAILED_RECORDING_KIND
        assert "microphone disconnected" in controller.ui_controller.statuses[-1]
        assert not runtime.has_active_job

    def test_stop_timeout_preserves_journal_and_does_not_transcribe(self):
        from unittest.mock import Mock

        controller = self._create_controller()
        controller.recorder.wait_for_stop_completion = lambda: False
        controller.current_backend.transcribe = Mock()
        runtime = controller.transcription_runtime
        assert runtime._claim_job()
        runtime.finish_recording_job()
        controller.current_backend.transcribe.assert_not_called()
        assert "did not finish stopping" in controller.ui_controller.statuses[-1]
        assert not runtime.has_active_job

    def test_recovery_scan_failure_routes_retry_to_runtime(self):
        controller = self._create_controller()
        retried = []
        controller.meeting_runtime.retry_recovery_scan = lambda: retried.append(True)
        controller.meeting_runtime.meeting_recovery_scan_failed.emit("database unavailable")
        message, retry = controller.ui_controller.meeting_recovery_scan_errors[-1]
        assert "database unavailable" in message
        retry()
        assert retried == [True]

    def test_queued_capture_error_after_cancel_does_not_stop_new_recording(self):
        controller = self._create_controller()
        controller.recorder.is_recording = True
        controller.recorder.last_capture_error = None
        before = list(controller.executor.submissions)
        controller.transcription_runtime.on_capture_error("old microphone error")
        assert controller.recorder.is_recording
        assert controller.executor.submissions == before
        assert not controller.transcription_runtime.has_active_job

    def test_history_refresh_failure_releases_recording_slot(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert runtime._claim_job()
        with patch.object(controller.ui_controller, "refresh_history", side_effect=RuntimeError("view closed")):
            controller._on_transcription_complete("saved despite view failure", None)
        assert self.history_manager.entries[0]["text"] == "saved despite view failure"
        assert not runtime.has_active_job
        assert controller._pending_audio_path is None

    def test_shutdown_refuses_new_jobs_but_releases_finished_job(self):
        controller = self._create_controller()
        runtime = controller.transcription_runtime
        assert runtime._claim_job()
        controller._shutting_down = True
        runtime._finish_job()
        assert not runtime.has_active_job
        assert not runtime._claim_job()

    def test_quit_drains_queued_history_before_closing_database(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        controller = self._create_controller()
        controller.persistence_executor.shutdown(wait=True)
        controller.persistence_executor = ThreadPoolExecutor(max_workers=1)
        entered, release = threading.Event(), threading.Event()

        def busy_writer():
            entered.set()
            assert release.wait(5)

        controller.persistence_executor.submit(busy_writer)
        assert entered.wait(2)
        assert controller.transcription_runtime._claim_job()
        controller._on_transcription_complete("accepted words survive Quit", None)
        assert self.history_manager.entries == []

        saved_at_database_close = []
        close = self.app_controller_module.db.close

        def close_database():
            saved_at_database_close.extend(self.history_manager.entries)
            close()

        # Release only once shutdown has begun, proving the save was still
        # queued when Quit reached its executor-drain path.
        def unblock_when_shutting_down():
            import time
            deadline = time.monotonic() + 3
            while not controller._shutting_down and time.monotonic() < deadline:
                time.sleep(.01)
            release.set()

        releaser = threading.Thread(target=unblock_when_shutting_down)
        releaser.start()
        try:
            with patch.object(self.app_controller_module.db, "close", close_database):
                controller.cleanup()
            assert len(saved_at_database_close) == 1
            assert saved_at_database_close[0]["text"] == "accepted words survive Quit"
        finally:
            release.set()
            releaser.join(3)
            controller.persistence_executor.shutdown(wait=True)
