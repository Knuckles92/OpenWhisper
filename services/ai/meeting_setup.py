"""Model preparation and temporary audio checks for Meeting Mode."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from services.settings import (
    HuggingFaceAccessPolicy,
    MeetingSpeakerIdBackend,
    SettingsKey,
    is_hf_hub_offline_env_set,
    resolve_meeting_asr_source,
    resolve_meeting_speaker_id_backend,
    resolve_meeting_whisper_model,
    settings_manager,
)

logger = logging.getLogger(__name__)
_audio_check_lock = threading.Lock()

# Setup checks whether the mic can hear the room. The dashboard uses a higher
# threshold to flag sustained speech-level signal during a meeting.
_SETUP_MIC_SIGNAL_RMS = 64.0  # About -54 dBFS for int16 PCM.


def setup_complete() -> bool:
    settings = settings_manager.load_all_settings()
    return SettingsKey.MEETING_SETUP_COMPLETE.read(settings)


@dataclass(frozen=True)
class ModelSetup:
    label: str
    speech_download: str = ""
    runtime: str = ""
    speaker_download: bool = False
    speech_error: str = ""
    remote_speech: bool = False
    speaker_status: str = "Off (Me / Others)"
    speaker_warning: bool = False

    @property
    def missing(self) -> list[str]:
        return [
            name for name, needed in (
                (self.label, self.speech_download),
                ("speech runtime", self.runtime),
                ("speaker identification model", self.speaker_download),
            ) if needed
        ]


def inspect_models() -> ModelSetup:
    from services.update.components import is_installed, speaker_model_path
    from services.speech.hf_access import is_model_cached
    from services.local_asr.catalog import MODELS, resolve_runtime, selected_device

    settings = settings_manager.load_all_settings()
    remote_speech = resolve_meeting_asr_source(settings) == "remote"
    speaker = resolve_meeting_speaker_id_backend(settings)
    remote_speaker = speaker == MeetingSpeakerIdBackend.REMOTE_HOST
    if speaker in (MeetingSpeakerIdBackend.LOCAL, MeetingSpeakerIdBackend.OPENAI):
        # MeetingEngine falls back to host embeddings when ONNX cannot load.
        from meeting.diarize.embedder import has_local_speaker_runtime
        remote_speaker = not has_local_speaker_runtime()

    ready = {}
    host_error = ""
    if remote_speech or remote_speaker:
        from services.remote_asr.meeting_client import inspect_paired_host

        try:
            ready = inspect_paired_host()
        except Exception as exc:
            logger.info("Meeting setup could not check the paired host: %s", exc)
            host_error = str(exc) or "Could not reach the paired host."
    host = (ready.get("host") or {}).get("name") or "paired host"

    speaker_download = False
    speaker_warning = False
    if speaker == MeetingSpeakerIdBackend.OFF:
        speaker_status = "Off (Me / Others)"
    elif remote_speaker:
        available = (ready.get("capabilities") or {}).get("speaker_diarization") is True
        speaker_warning = not available
        if available:
            speaker_status = f"Available on {host}"
        elif host_error:
            speaker_status = "Host unavailable. Meeting will use Me / Others."
            if not remote_speech:
                speaker_status += f" {host_error}"
        else:
            speaker_status = f"Unavailable on {host}. Check speaker identification on the host or use Me / Others."
    else:
        speaker_download = not speaker_model_path()
        speaker_status = "Download needed" if speaker_download else "Local model installed"

    if remote_speech:
        from meeting.asr.remote import RemoteMeetingUnavailable, meeting_host_model

        label = host
        if not host_error:
            try:
                _family, model = meeting_host_model(ready, host)
                label = f"{model} on {host}"
            except RemoteMeetingUnavailable as exc:
                host_error = str(exc)
        return ModelSetup(label, speaker_download=speaker_download, remote_speech=True,
                          speech_error=host_error, speaker_status=speaker_status,
                          speaker_warning=speaker_warning)

    model = resolve_meeting_whisper_model(settings)
    if model == "auto":
        from transcriber.local_backend import LocalWhisperBackend
        model = LocalWhisperBackend(model_name="auto", load=False).resolve_auto_model()
    entry = MODELS.get(model)
    runtime = ""
    if entry is not None:
        runtime, _device = resolve_runtime(entry.backend, selected_device(entry.backend, settings))
        if is_installed(runtime):
            runtime = ""
    return ModelSetup(
        label=entry.label if entry else model,
        speech_download="" if is_model_cached(model) else model,
        runtime=runtime,
        speaker_download=speaker_download,
        speaker_status=speaker_status,
        speaker_warning=speaker_warning,
    )


def prepare_models(cancel: threading.Event, status) -> ModelSetup:
    """Use the existing caches and download coordinators after a user click."""
    from services.update.components import (
        check_compatibility, component_coordinator, ensure_speaker_model,
        install_component, is_installed, speaker_model_download_blocked,
    )
    from services.speech.hf_access import (
        describe_model_download_error, download_model_files,
        hf_access_coordinator, is_model_cached,
    )

    plan = inspect_models()
    if cancel.is_set():
        return plan
    if plan.runtime:
        entry = component_coordinator.catalog_entry(plan.runtime)
        if entry is None:
            raise RuntimeError("The selected speech runtime is unavailable on this computer.")
        reason = check_compatibility(entry)
        if reason:
            raise RuntimeError(reason)
    if plan.speech_download:
        model = plan.speech_download
        if (is_hf_hub_offline_env_set()
                or settings_manager.load_hf_access_policy() == HuggingFaceAccessPolicy.NEVER):
            raise RuntimeError("Speech model downloads are disabled in Downloads settings.")
        if not hf_access_coordinator.begin_request(model):
            raise RuntimeError("The speech model is already downloading. Try again when it finishes.")
        try:
            if not is_model_cached(model):
                status(f"Downloading {plan.label}…")
                try:
                    download_model_files(model, cancel=cancel)
                except Exception as exc:
                    raise RuntimeError(describe_model_download_error(model, exc)) from exc
        finally:
            hf_access_coordinator.end_request(model)
    if plan.runtime and not cancel.is_set():
        if component_coordinator.begin_install(plan.runtime, cancel=cancel) is None:
            raise RuntimeError("The speech runtime is already installing. Try again when it finishes.")
        try:
            if not is_installed(plan.runtime):
                status("Installing the speech runtime…")
                install_component(plan.runtime, entry, lambda *_: None, cancel)
        finally:
            component_coordinator.end_install(plan.runtime)
    if plan.speaker_download and not cancel.is_set():
        reason = speaker_model_download_blocked()
        if reason:
            raise RuntimeError(reason)
        status("Downloading the speaker identification model…")
        ensure_speaker_model()
    return inspect_models()


@dataclass(frozen=True)
class AudioCheck:
    microphone: str
    system_audio: str
    microphone_name: str = ""

    @property
    def ready(self) -> bool:
        return self.microphone == "Signal detected" and self.system_audio_verified

    @property
    def system_audio_verified(self) -> bool:
        return self.system_audio == "Signal detected"


def _open_test_tone(streams):
    """Keep the default output clock running through loopback startup, then play once on cue."""
    import numpy as np
    import sounddevice as sd

    output = sd.query_devices(kind="output")
    rate = int(output["default_samplerate"])
    channels = min(2, int(output["max_output_channels"]))
    # More than two 250 ms signal windows, with soft edges to avoid clicks.
    t = np.arange(rate, dtype=np.float64) / rate
    envelope = np.clip(np.minimum(t, 1.0 - t) / 0.04, 0.0, 1.0)
    tone = (0.15 * envelope * np.sin(2 * np.pi * 523.25 * t)).astype(np.float32)
    cue = threading.Event()
    finished = threading.Event()
    position = 0

    def fill(outdata, frames, _time, _status):
        nonlocal position
        outdata.fill(0)
        if cue.is_set():
            chunk = tone[position:position + frames]
            outdata[:len(chunk)] = chunk[:, None]
            position += len(chunk)
            if position == len(tone):
                raise sd.CallbackStop

    stream = sd.OutputStream(samplerate=rate, channels=channels, dtype="float32",
                             callback=fill, finished_callback=finished.set)
    streams.callback(stream.close)
    stream.start()
    return cue, finished


def check_audio(
    cancel: threading.Event, *, system_audio_allowed: bool = True, seconds: float = 6.0,
    progress: Callable[[str, float, float, float], None] | None = None,
) -> AudioCheck:
    """Check for real signal without saving any samples or starting a meeting."""
    from contextlib import ExitStack

    from meeting.capture.coreaudio_tap import CoreAudioTapLoopbackSource
    from meeting.capture.devices import find_loopback_device, find_mic_device
    from meeting.capture.health import SIGNAL_RMS_INT16, CaptureSignalMonitor
    from meeting.capture.sck_stream import ScreenCaptureKitLoopbackSource
    from meeting.capture.sd_stream import SdCaptureSource
    from meeting.capture.soundcard_stream import SoundcardLoopbackSource
    from meeting.interfaces import CHANNEL_LOOPBACK, CHANNEL_MIC
    from services.audio.audio_devices import load_priority

    if not _audio_check_lock.acquire(blocking=False):
        raise RuntimeError("An audio check is still closing. Try again in a moment.")
    try:
        with ExitStack() as streams:
            def open_source(channel, make_source, *, signal_rms=SIGNAL_RMS_INT16):
                if cancel.is_set():
                    return None
                monitor = CaptureSignalMonitor(signal_rms=signal_rms)
                try:
                    source = make_source()
                    if source is None:
                        return None
                    streams.callback(source.stop)
                    source.start(monitor.observe)
                    if source.is_active():
                        return monitor
                except Exception:
                    logger.warning("Could not open %s for the meeting audio check", channel, exc_info=True)
                return None

            def portaudio_source(channel, device):
                if device is None:
                    return None
                return SdCaptureSource(
                    channel, device["index"], device["samplerate"], device["channels"],
                )

            def mac_coreaudio_tap():
                if CoreAudioTapLoopbackSource.available():
                    return CoreAudioTapLoopbackSource(include_app_audio=True)
                return None

            def mac_sck_loopback():
                if ScreenCaptureKitLoopbackSource.available():
                    return ScreenCaptureKitLoopbackSource(include_app_audio=True)
                return None

            mic_name = ""

            def microphone_source():
                nonlocal mic_name
                device = find_mic_device(load_priority())
                if device:
                    mic_name = device.get("name") or ""
                return portaudio_source(CHANNEL_MIC, device)

            def listen(monitor, channel, finished=None):
                if monitor is None:
                    return "Could not open"
                deadline = time.monotonic() + seconds
                while True:
                    snapshot = monitor.snapshot(include_level=progress is not None)
                    remaining = max(0.0, deadline - time.monotonic())
                    if progress is not None:
                        level = snapshot["rms"]
                        progress(channel, remaining, level if channel == CHANNEL_MIC else 0.0,
                                 level if channel == CHANNEL_LOOPBACK else 0.0)
                    heard = bool(snapshot["signal_windows"])
                    if (heard and (finished is None or finished.is_set())) or not remaining or cancel.is_set():
                        if heard:
                            return "Signal detected"
                        return "No signal detected" if snapshot["receiving"] else "No audio received"
                    cancel.wait(min(remaining, 0.1))

            # Freeze the mic result before the tone. Keeping its stream open preserves
            # the duplex output route a Bluetooth headset will use during the meeting.
            mic = open_source(CHANNEL_MIC, microphone_source, signal_rms=_SETUP_MIC_SIGNAL_RMS)
            mic_result = listen(mic, CHANNEL_MIC)
            if not system_audio_allowed:
                return AudioCheck(mic_result, "Screen & System Audio Recording permission needed", mic_name)
            if cancel.is_set():
                return AudioCheck(mic_result, "Not checked", mic_name)

            if progress is not None:
                progress(CHANNEL_LOOPBACK, seconds, 0.0, 0.0)
            try:
                cue, finished = _open_test_tone(streams)
            except Exception:
                logger.warning("Could not open the output for the meeting test sound", exc_info=True)
                cue = finished = None

            loopback = None
            if sys.platform == "darwin":
                loopback = open_source(CHANNEL_LOOPBACK, mac_coreaudio_tap)
                if loopback is None:
                    loopback = open_source(CHANNEL_LOOPBACK, mac_sck_loopback)
            elif sys.platform.startswith("linux"):
                loopback = open_source(CHANNEL_LOOPBACK, SoundcardLoopbackSource)
            elif sys.platform == "win32":
                loopback = open_source(
                    CHANNEL_LOOPBACK,
                    lambda: portaudio_source(CHANNEL_LOOPBACK, find_loopback_device()),
                )
                if loopback is None:
                    loopback = open_source(CHANNEL_LOOPBACK, SoundcardLoopbackSource)
            if loopback is not None and cue is not None and not cancel.is_set():
                cue.set()
            system_result = listen(loopback, CHANNEL_LOOPBACK, finished)
            if cue is None and loopback is not None and system_result != "Signal detected":
                system_result = "Could not play the test sound"
            return AudioCheck(mic_result, system_result, mic_name)
    finally:
        _audio_check_lock.release()
