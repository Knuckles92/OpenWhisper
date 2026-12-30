"""Narrow Protocol interfaces for runtime collaborators of ApplicationController."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional, Protocol

from services.audio.recorder import AudioRecorder
from transcriber.base import TranscriptionBackend


class SignalEmitter(Protocol):
    """Any Qt signal or test double exposing ``emit``."""

    def emit(self, *args: Any) -> None: ...


class StreamingHost(Protocol):
    """Collaborator interface required by StreamingRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    current_backend: Optional[TranscriptionBackend]
    models: Any

    def _publish_preview(self, text: str, is_final: bool) -> None: ...


class TranscriptionHost(Protocol):
    """Collaborator interface required by TranscriptionRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    executor: ThreadPoolExecutor
    persistence_executor: ThreadPoolExecutor
    walkthrough_executor: ThreadPoolExecutor
    transcription_backends: Dict[str, TranscriptionBackend]
    current_backend: Optional[TranscriptionBackend]
    _current_model_name: str
    _engine_released_for_lease: bool
    streaming_runtime: Any
    command_runtime: Any
    action_runtime: Any
    remote: Any
    remote_engine: Any
    _backup_in_progress: bool
    _shutting_down: bool

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def overlay_state_update(self) -> SignalEmitter: ...
    @property
    def recording_state_changed(self) -> SignalEmitter: ...
    @property
    def recording_destination_changed(self) -> SignalEmitter: ...
    @property
    def recording_target_changed(self) -> SignalEmitter: ...
    @property
    def transcription_completed(self) -> SignalEmitter: ...
    @property
    def transcription_failed(self) -> SignalEmitter: ...
    @property
    def transcription_retry_progress(self) -> SignalEmitter: ...
    @property
    def walkthrough_written_up(self) -> SignalEmitter: ...
    @property
    def history_persisted(self) -> SignalEmitter: ...
    @property
    def batch_progress(self) -> SignalEmitter: ...
    @property
    def batch_item_finished(self) -> SignalEmitter: ...
    @property
    def batch_completed(self) -> SignalEmitter: ...
    @property
    def large_file_detected(self) -> SignalEmitter: ...
    @property
    def transcription_position(self) -> SignalEmitter: ...

    def is_meeting_active(self) -> bool: ...
    def ensure_local_model_available(self) -> None: ...
    def reload_whisper_model(self, *args: Any, **kwargs: Any) -> None: ...
    def set_active_backend(self, model_value: str) -> TranscriptionBackend: ...


class MeetingHost(Protocol):
    """Collaborator interface required by MeetingRuntime."""

    ui_controller: Any
    recorder: AudioRecorder

    @property
    def status_update(self) -> SignalEmitter: ...

    def release_local_engine(self) -> bool: ...
    def restore_local_engine(self) -> None: ...


class HotkeyHost(Protocol):
    """Collaborator interface required by HotkeyRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    hotkey_manager: Any

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def overlay_state_update(self) -> SignalEmitter: ...

    def start_recording(self, *args: Any, **kwargs: Any) -> Any: ...
    def stop_recording(self, *args: Any, **kwargs: Any) -> Any: ...
    def cancel(self, *args: Any, **kwargs: Any) -> Any: ...
    def command_key_pressed(self, at: float) -> None: ...
    def command_key_released(self, at: float) -> None: ...


class CommandHost(Protocol):
    """Collaborator interface required by CommandRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    transcription_runtime: Any

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def overlay_state_update(self) -> SignalEmitter: ...

    def stop_recording(self, *args: Any, **kwargs: Any) -> Any: ...
    def cancel(self, *args: Any, **kwargs: Any) -> Any: ...


class WalkthroughHost(Protocol):
    """Collaborator interface required by WalkthroughRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    hotkey_manager: Any
    transcription_runtime: Any

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def recording_destination_changed(self) -> SignalEmitter: ...

    def _refuse_dictation_during_meeting(self) -> bool: ...
    def transcription_readiness_message(self) -> Optional[str]: ...
    def stop_recording(self, *args: Any, **kwargs: Any) -> Any: ...
    def cancel(self, *args: Any, **kwargs: Any) -> Any: ...


class ModelHost(Protocol):
    """Collaborator interface required by ModelRuntime."""

    ui_controller: Any
    executor: ThreadPoolExecutor
    transcription_backends: Dict[str, TranscriptionBackend]
    current_backend: Optional[TranscriptionBackend]
    components: Any
    _shutdown_cancel: threading.Event

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def engine_busy_changed(self) -> SignalEmitter: ...

    def reload_whisper_model(self, *args: Any, **kwargs: Any) -> None: ...


class RemoteHost(Protocol):
    """Collaborator interface required by RemoteRuntime."""

    ui_controller: Any
    transcription_backends: Dict[str, TranscriptionBackend]

    @property
    def device_info_update(self) -> SignalEmitter: ...

    def _selected_remote(self) -> Any: ...


class UpdaterHost(Protocol):
    """Collaborator interface required by UpdaterRuntime."""

    ui_controller: Any
    executor: ThreadPoolExecutor
    component_executor: ThreadPoolExecutor


class ComponentHost(Protocol):
    """Collaborator interface required by ComponentRuntime."""

    ui_controller: Any
    recorder: AudioRecorder
    component_executor: ThreadPoolExecutor
    transcription_backends: Dict[str, TranscriptionBackend]
    current_backend: Optional[TranscriptionBackend]
    _engine_lock: threading.RLock
    _reload_in_flight: bool

    @property
    def status_update(self) -> SignalEmitter: ...
    @property
    def device_info_update(self) -> SignalEmitter: ...

    def is_meeting_active(self) -> bool: ...
    def is_transcribing(self) -> bool: ...
    def _selected_remote(self) -> Any: ...
    def reload_whisper_model(self, *args: Any, **kwargs: Any) -> None: ...
