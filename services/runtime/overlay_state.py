"""Explicit overlay state values used to route UI transitions."""

from enum import Enum


class OverlayState(Enum):
    """Logical overlay states independent of human-readable status text."""

    NONE = "none"
    RECORDING = "recording"
    WALKTHROUGH_RECORDING = "walkthrough_recording"
    PROCESSING = "processing"
    TRANSCRIBING = "transcribing"
    CLEANING = "cleaning"
    CANCELING = "canceling"
    WALKTHROUGH_CANCELED = "walkthrough_canceled"
    STT_ENABLED = "stt_enabled"
    STT_DISABLED = "stt_disabled"
    COMMAND_LISTENING = "command_listening"
    REWRITING = "rewriting"
