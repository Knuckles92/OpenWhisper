"""Explicit state objects shared between ApplicationController and its runtimes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol


class PendingTranscriptionStateLike(Protocol):
    """Mutable per-job transcription metadata shared across a single dictation pass."""

    audio_path: Optional[str]
    audio_duration: Optional[float]
    file_size: Optional[int]
    source_name: Optional[str]
    streaming_text: str
    start_time: Optional[float]
    elapsed: Optional[float]
    remote_timing: Any

    def clear_pending_audio(self) -> None: ...
    def clear_timing(self) -> None: ...


@dataclass
class PendingTranscriptionState:
    """Explicit job metadata owned outside ApplicationController."""

    audio_path: Optional[str] = None
    audio_duration: Optional[float] = None
    file_size: Optional[int] = None
    source_name: Optional[str] = None
    streaming_text: str = ""
    start_time: Optional[float] = None
    elapsed: Optional[float] = None
    remote_timing: Any = None

    def clear_pending_audio(self) -> None:
        self.audio_path = None
        self.audio_duration = None
        self.file_size = None
        self.source_name = None
        self.streaming_text = ""

    def clear_timing(self) -> None:
        self.start_time = None
        self.elapsed = None
        self.remote_timing = None


class _LegacyPendingStateProxy:
    """Adapter for test doubles exposing flat ``_pending_*`` attributes."""

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def audio_path(self) -> Optional[str]:
        return getattr(self._host, "_pending_audio_path", None)

    @audio_path.setter
    def audio_path(self, value: Optional[str]) -> None:
        self._host._pending_audio_path = value

    @property
    def audio_duration(self) -> Optional[float]:
        return getattr(self._host, "_pending_audio_duration", None)

    @audio_duration.setter
    def audio_duration(self, value: Optional[float]) -> None:
        self._host._pending_audio_duration = value

    @property
    def file_size(self) -> Optional[int]:
        return getattr(self._host, "_pending_file_size", None)

    @file_size.setter
    def file_size(self, value: Optional[int]) -> None:
        self._host._pending_file_size = value

    @property
    def source_name(self) -> Optional[str]:
        return getattr(self._host, "_pending_source_name", None)

    @source_name.setter
    def source_name(self, value: Optional[str]) -> None:
        self._host._pending_source_name = value

    @property
    def streaming_text(self) -> str:
        return getattr(self._host, "_pending_streaming_text", "")

    @streaming_text.setter
    def streaming_text(self, value: str) -> None:
        self._host._pending_streaming_text = value

    @property
    def start_time(self) -> Optional[float]:
        return getattr(self._host, "_transcription_start_time", None)

    @start_time.setter
    def start_time(self, value: Optional[float]) -> None:
        self._host._transcription_start_time = value

    @property
    def elapsed(self) -> Optional[float]:
        return getattr(self._host, "_transcription_elapsed", None)

    @elapsed.setter
    def elapsed(self, value: Optional[float]) -> None:
        self._host._transcription_elapsed = value

    @property
    def remote_timing(self) -> Any:
        return getattr(self._host, "_remote_timing", None)

    @remote_timing.setter
    def remote_timing(self, value: Any) -> None:
        self._host._remote_timing = value

    def clear_pending_audio(self) -> None:
        self.audio_path = None
        self.audio_duration = None
        self.file_size = None
        self.source_name = None
        self.streaming_text = ""

    def clear_timing(self) -> None:
        self.start_time = None
        self.elapsed = None
        self.remote_timing = None


def resolve_pending_state(
    host: Any, explicit: Optional[PendingTranscriptionStateLike] = None
) -> PendingTranscriptionStateLike:
    if explicit is not None:
        return explicit
    attached = getattr(host, "transcription_state", None)
    if isinstance(attached, PendingTranscriptionState):
        return attached
    return _LegacyPendingStateProxy(host)


class StreamingStateLike(Protocol):
    """Mutable live-preview streaming state."""

    enabled: bool
    transcriber: Any
    backend: Any
    pending_setup: bool


@dataclass
class StreamingState:
    """Explicit streaming preview state owned outside ApplicationController."""

    enabled: bool = False
    transcriber: Any = None
    backend: Any = None
    pending_setup: bool = False


class _LegacyStreamingStateProxy:
    """Adapter for test doubles exposing flat streaming attributes."""

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def enabled(self) -> bool:
        return bool(getattr(self._host, "_streaming_enabled", False))

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._host._streaming_enabled = value

    @property
    def transcriber(self) -> Any:
        return getattr(self._host, "streaming_transcriber", None)

    @transcriber.setter
    def transcriber(self, value: Any) -> None:
        self._host.streaming_transcriber = value

    @property
    def backend(self) -> Any:
        return getattr(self._host, "_streaming_backend", None)

    @backend.setter
    def backend(self, value: Any) -> None:
        self._host._streaming_backend = value

    @property
    def pending_setup(self) -> bool:
        return bool(getattr(self._host, "_pending_streaming_setup", False))

    @pending_setup.setter
    def pending_setup(self, value: bool) -> None:
        self._host._pending_streaming_setup = value


def resolve_streaming_state(
    host: Any, explicit: Optional[StreamingStateLike] = None
) -> StreamingStateLike:
    if explicit is not None:
        return explicit
    attached = getattr(host, "streaming_state", None)
    if isinstance(attached, StreamingState):
        return attached
    return _LegacyStreamingStateProxy(host)


class HotkeyWatchdogStateLike(Protocol):
    """Mutable state for hotkey hook health watchdog and periodic refresh."""

    interval_ms: int
    sleep_gap_threshold_sec: float
    expected_time: float
    last_rehook_time: float
    timer: Any
    periodic_refresh_interval_ms: int
    periodic_refresh_timer: Any


@dataclass
class HotkeyWatchdogState:
    """Explicit hotkey watchdog timer/timestamp state."""

    interval_ms: int = 0
    sleep_gap_threshold_sec: float = 0.0
    expected_time: float = 0.0
    last_rehook_time: float = 0.0
    timer: Any = None
    periodic_refresh_interval_ms: int = 0
    periodic_refresh_timer: Any = None


class _LegacyWatchdogStateProxy:
    """Adapter for test doubles exposing flat ``_watchdog_*`` attributes."""

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def interval_ms(self) -> int:
        return int(getattr(self._host, "_watchdog_interval_ms", 0))

    @interval_ms.setter
    def interval_ms(self, value: int) -> None:
        self._host._watchdog_interval_ms = value

    @property
    def sleep_gap_threshold_sec(self) -> float:
        return float(getattr(self._host, "_sleep_gap_threshold_sec", 0.0))

    @sleep_gap_threshold_sec.setter
    def sleep_gap_threshold_sec(self, value: float) -> None:
        self._host._sleep_gap_threshold_sec = value

    @property
    def expected_time(self) -> float:
        return float(getattr(self._host, "_expected_watchdog_time", 0.0))

    @expected_time.setter
    def expected_time(self, value: float) -> None:
        self._host._expected_watchdog_time = value

    @property
    def last_rehook_time(self) -> float:
        return float(getattr(self._host, "_last_rehook_time", 0.0))

    @last_rehook_time.setter
    def last_rehook_time(self, value: float) -> None:
        self._host._last_rehook_time = value

    @property
    def timer(self) -> Any:
        return getattr(self._host, "_watchdog_timer", None)

    @timer.setter
    def timer(self, value: Any) -> None:
        self._host._watchdog_timer = value

    @property
    def periodic_refresh_interval_ms(self) -> int:
        return int(getattr(self._host, "_periodic_refresh_interval_ms", 0))

    @periodic_refresh_interval_ms.setter
    def periodic_refresh_interval_ms(self, value: int) -> None:
        self._host._periodic_refresh_interval_ms = value

    @property
    def periodic_refresh_timer(self) -> Any:
        return getattr(self._host, "_periodic_refresh_timer", None)

    @periodic_refresh_timer.setter
    def periodic_refresh_timer(self, value: Any) -> None:
        self._host._periodic_refresh_timer = value


def resolve_watchdog_state(
    host: Any, explicit: Optional[HotkeyWatchdogStateLike] = None
) -> HotkeyWatchdogStateLike:
    if explicit is not None:
        return explicit
    attached = getattr(host, "hotkey_watchdog_state", None)
    if isinstance(attached, HotkeyWatchdogState):
        return attached
    return _LegacyWatchdogStateProxy(host)


class MeetingStateLike(Protocol):
    """Mutable exclusive-mode state for Meeting Mode."""

    active: bool


@dataclass
class MeetingState:
    """Explicit meeting active state shared with ApplicationController."""

    active: bool = False


class _LegacyMeetingStateProxy:
    """Adapter for test doubles exposing a flat ``meeting_active`` attribute."""

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def active(self) -> bool:
        return bool(getattr(self._host, "meeting_active", False))

    @active.setter
    def active(self, value: bool) -> None:
        self._host.meeting_active = value


def resolve_meeting_state(
    host: Any, explicit: Optional[MeetingStateLike] = None
) -> MeetingStateLike:
    if explicit is not None:
        return explicit
    attached = getattr(host, "meeting_state", None)
    if isinstance(attached, MeetingState):
        return attached
    return _LegacyMeetingStateProxy(host)
