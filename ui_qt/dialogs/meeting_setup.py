"""First-run Meeting Mode setup shared by supported capture platforms."""

from __future__ import annotations

import logging
import math
import sys
import threading
from concurrent.futures import Future
from queue import Empty, SimpleQueue

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QDialog, QLabel, QProgressBar, QVBoxLayout, QWidget

from meeting.interfaces import CHANNEL_MIC
from meeting.platform import (
    SCREEN_RECORDING_SETTINGS_URL,
    request_system_audio_permission,
    reset_stale_system_audio_grant,
    system_audio_permission_granted,
    system_audio_permission_required,
    uses_coreaudio_tap,
)
from services.input import accessibility_grant
from services.ai.meeting_setup import check_audio, inspect_models, prepare_models
from services.settings import SettingsKey, settings_manager
from ui_qt.widgets.buttons import Button, SuccessButton
from ui_qt.widgets.wrapped_label import WrappedLabel
from ui_qt.utils.error_messages import friendly_error_message

logger = logging.getLogger(__name__)


class MeetingSetupDialog(QDialog):
    def __init__(self, parent=None, *, starting: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Set up Meeting Mode")
        self.setMinimumWidth(420)
        self._starting = starting
        self._models = None
        self._models_ready = False
        self._audio_ready = False
        self._checked_audio = False
        self._permission_missing = False
        self._system_audio_verified = False
        self._microphone_verified = False
        self._stale_audio_entry_cleared = False
        self._future = None
        self._checking_audio = False
        self._pending_result = None
        self._cancel = threading.Event()
        self._progress = SimpleQueue()
        self._audio_progress = SimpleQueue()
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._poll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        title = self._label("Set up Meeting Mode")
        title.setObjectName("headerLabel")
        layout.addWidget(title)
        self.model_status = self._label("Checking speech and speaker identification…")
        layout.addWidget(self.model_status)
        self.prepare_button = Button("Download missing files")
        self.prepare_button.clicked.connect(self._prepare)
        layout.addWidget(self.prepare_button)
        self.recheck_button = Button("Recheck speech and speakers")
        self.recheck_button.clicked.connect(self._inspect)
        layout.addWidget(self.recheck_button)

        self.audio_status = self._label(
            "Microphone · Not checked\nSystem audio · Not checked\n"
            "Speak into your microphone when prompted. OpenWhisper then plays a short tone "
            "to check system audio. Test audio is discarded."
        )
        layout.addWidget(self.audio_status)
        self.audio_levels = QWidget()
        levels_layout = QVBoxLayout(self.audio_levels)
        levels_layout.setContentsMargins(0, 0, 0, 0)
        self.audio_meters = []
        for source in ("Microphone", "System audio"):
            meters_label = QLabel(source)
            levels_layout.addWidget(meters_label)
            meter = QProgressBar()
            meter.setAccessibleName(f"{source} input level")
            meter.setTextVisible(False)
            levels_layout.addWidget(meter)
            self.audio_meters.append(meter)
        self.audio_levels.hide()
        layout.addWidget(self.audio_levels)
        self.audio_button = Button("Check audio")
        self.audio_button.clicked.connect(self._check_audio)
        layout.addWidget(self.audio_button)
        self.audio_settings = Button("Open System Settings")
        self.audio_settings.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(SCREEN_RECORDING_SETTINGS_URL))
        )
        self.audio_settings.hide()
        layout.addWidget(self.audio_settings)
        self.repair_audio_button = Button("Repair old audio permission…")
        self.repair_audio_button.setToolTip(
            "Removes only OpenWhisper's stale system-audio entry so macOS can ask again."
        )
        self.repair_audio_button.clicked.connect(self._repair_audio_permission)
        self.repair_audio_button.hide()
        layout.addWidget(self.repair_audio_button)

        # Stack actions so enlarged fonts and the microphone-only action fit
        # without squeezing button labels in a narrow dialog.
        footer = QVBoxLayout()
        cancel = Button("Back" if starting else "Close")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.skip_button = Button("Start anyway")
        self.skip_button.hide()
        self.skip_button.clicked.connect(self.accept)
        footer.addWidget(self.skip_button)
        self.start_hint = self._label("")
        footer.addWidget(self.start_hint)
        self.finish_button = SuccessButton("Start Meeting" if starting else "Done")
        self.finish_button.clicked.connect(self._finish)
        footer.addWidget(self.finish_button)
        layout.addLayout(footer)
        self._inspect()

    @property
    def system_audio_policy(self) -> str:
        if self._permission_missing:
            return "disabled"
        if sys.platform.startswith("linux") and self._system_audio_verified:
            return "required"
        return "auto"

    @staticmethod
    def _label(message):
        label = WrappedLabel(message, break_long_words=True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        return label

    def _run(self, work, done, status_label):
        # The worker only holds plain Python objects, so it can safely finish
        # after the dialog has closed. Qt is touched only by the polling timer.
        future = Future()

        def run():
            try:
                future.set_result(work())
            except Exception as exc:
                future.set_exception(exc)

        self._future = future
        self._done = done
        self._status_label = status_label
        self._update_buttons()
        threading.Thread(target=run, name="meeting-setup", daemon=True).start()
        self._timer.start()

    def _poll(self):
        try:
            while True:
                self._status_label.setText(self._progress.get_nowait())
        except Empty:
            pass
        if self._checking_audio and self._pending_result is None:
            self._show_audio_progress()
        if not self._future.done():
            return
        self._timer.stop()
        future, self._future = self._future, None
        self._checking_audio = False
        self.audio_levels.hide()
        if self._pending_result is not None:
            self.done(self._pending_result)
            return
        try:
            self._done(future.result())
        except Exception as exc:
            logger.warning("Meeting setup step failed", exc_info=True)
            self._status_label.setText(
                f"Couldn't complete this step. {friendly_error_message(exc)}"
            )
        self._update_buttons()

    def _inspect(self):
        self._models = None
        self._models_ready = False
        self.model_status.setText("Checking speech and speaker identification…")
        self._run(inspect_models, self._show_models, self.model_status)

    def _prepare(self):
        cancel, report = self._cancel, self._progress.put
        self.model_status.setText("Preparing meeting models…")
        self._run(lambda: prepare_models(cancel, report), self._show_models, self.model_status)

    def _show_models(self, models):
        self._models = models
        self._models_ready = not (models.missing or models.speech_error or models.speaker_warning)
        if models.speech_error:
            speech = f"Unavailable. {models.speech_error}"
        elif models.remote_speech:
            speech = f"Ready · {models.label}"
        elif models.speech_download or models.runtime:
            needed = [name for name, missing in (("model", models.speech_download),
                                                 ("runtime", models.runtime)) if missing]
            speech = f"{models.label} · Download needed ({' and '.join(needed)})"
        else:
            speech = f"{models.label} · Local files installed"
        self.model_status.setText(
            f"Speech transcription · {speech}\nLive speaker labels · {models.speaker_status}"
        )

    def _check_audio(self):
        self._checked_audio = False
        self._audio_ready = False
        self._system_audio_verified = False
        self._microphone_verified = False
        allowed = True
        if (
            system_audio_permission_required()
            and not uses_coreaudio_tap()
            and not system_audio_permission_granted()
        ):
            allowed = request_system_audio_permission()
        self._permission_missing = not allowed
        self.audio_settings.setVisible(self._permission_missing)
        self.repair_audio_button.setVisible(
            self._permission_missing
            and not self._stale_audio_entry_cleared
            and bool(accessibility_grant._frozen_bundle_id())
        )
        self.audio_status.setText("Checking microphone… Say a few words.")
        for meter in self.audio_meters:
            meter.setValue(0)
        self.audio_levels.show()
        cancel = self._cancel
        self._audio_progress = SimpleQueue()
        report = self._audio_progress.put
        self._checking_audio = True
        self._run(
            lambda: check_audio(cancel, system_audio_allowed=allowed,
                                progress=lambda *sample: report(sample)),
            self._show_audio, self.audio_status,
        )

    def _show_audio_progress(self) -> None:
        sample = None
        try:
            while True:
                sample = self._audio_progress.get_nowait()
        except Empty:
            pass
        if sample is None:
            return
        channel, remaining, *levels = sample
        instruction = ("Say a few words into your microphone." if channel == CHANNEL_MIC
                       else "Checking system audio with a short test tone.")
        self.audio_status.setText(f"{instruction} {math.ceil(remaining)} s left.")
        for meter, rms in zip(self.audio_meters, levels, strict=True):
            dbfs = 20 * math.log10(max(1.0, rms) / 32768.0)
            meter.setValue(round(max(0, min(100, 100 * (1 + dbfs / 65)))))

    def _show_audio(self, audio):
        self._checked_audio = True
        self._audio_ready = audio.ready
        self._microphone_verified = audio.microphone == "Signal detected"
        self._system_audio_verified = audio.system_audio_verified
        mic = f"Microphone ({audio.microphone_name})" if audio.microphone_name else "Microphone"
        message = f"{mic} · {audio.microphone}\nSystem audio · {audio.system_audio}"
        self.audio_button.setText("Check audio again")
        macos_tap_missing = (
            not self._permission_missing
            and not self._system_audio_verified
            and uses_coreaudio_tap()
        )
        show_macos_settings = self._permission_missing or macos_tap_missing
        self.audio_settings.setVisible(show_macos_settings)
        self.repair_audio_button.setVisible(
            show_macos_settings
            and not self._stale_audio_entry_cleared
            and bool(accessibility_grant._frozen_bundle_id())
        )
        if self._permission_missing:
            message += "\nGrant access in System Settings. You may need to relaunch OpenWhisper before retrying."
        elif macos_tap_missing and audio.system_audio == "No signal detected":
            message += (
                "\nAllow OpenWhisper under Privacy & Security → Screen & System Audio Recording "
                "(System Audio Recording Only), check your speaker or headphone volume, then try again."
            )
        elif audio.system_audio in ("No signal detected", "Could not play the test sound"):
            message += "\nSelect the speakers or headphones you use for calls as the default output, check the volume, then try again."
        elif sys.platform.startswith("linux") and not self._system_audio_verified:
            message += "\nCheck the default output in Sound settings and make sure PulseAudio or PipeWire-Pulse is running."
        elif not self._system_audio_verified:
            message += "\nCheck your system audio capture settings, then try again."
        if audio.microphone == "No signal detected":
            message += "\nSpeak close to the microphone or turn up its input level, then retry."
        elif audio.microphone != "Signal detected":
            message += "\nCheck the selected microphone and microphone access, then retry."
        self.audio_status.setText(message)

    def _repair_audio_permission(self):
        if self._stale_audio_entry_cleared:
            return
        if reset_stale_system_audio_grant():
            self._stale_audio_entry_cleared = True
            self.repair_audio_button.hide()
            self.audio_status.setText(
                "Old system-audio entry removed. Click “Check audio again” to allow this copy, "
                "or enable OpenWhisper in System Settings."
            )
        else:
            self.audio_status.setText(
                "Couldn't remove the old entry automatically. Open System Settings, remove the old "
                "OpenWhisper entry with −, then run Check audio again."
            )
        QDesktopServices.openUrl(QUrl(SCREEN_RECORDING_SETTINGS_URL))

    def _update_buttons(self):
        idle = self._future is None
        models = self._models
        self.prepare_button.setVisible(bool(idle and models and models.missing))
        self.recheck_button.setVisible(bool(idle and (models is None or models.speech_error
                                                     or models.speaker_warning)))
        self.audio_button.setEnabled(idle)
        ready = self._models_ready and self._audio_ready
        can_override = bool(self._starting and self._checked_audio and models
                            and not models.speech_error and not ready)
        self.skip_button.setVisible(can_override)
        self.skip_button.setEnabled(idle and can_override)
        if self._permission_missing:
            override = ("Start with microphone only" if self._microphone_verified
                        else "Start with unverified microphone only")
        elif models and (models.speech_download or models.runtime):
            override = "Start without live transcription"
        elif not self._audio_ready:
            override = "Start with unverified audio"
        else:
            override = "Start with basic speaker labels"
        self.skip_button.setText(override)
        self.finish_button.setVisible(not can_override)
        self.finish_button.set_active(idle and ready)
        self.finish_button.setEnabled(idle and ready)
        hint = ""
        if idle and models and models.speech_error:
            hint = "Meeting Mode needs a working speech engine on the paired computer."
        elif idle and ready:
            hint = "Ready to start a meeting."
        self.start_hint.setText(hint)
        self.start_hint.setVisible(bool(hint))

    def _finish(self):
        try:
            settings_manager.save_setting(SettingsKey.MEETING_SETUP_COMPLETE, True)
        except Exception:
            logger.warning("Could not save Meeting Mode setup completion", exc_info=True)
        self.accept()

    def done(self, result):
        self._cancel.set()
        # Keep the modal guard until the worker has released capture devices;
        # otherwise Quick Record or a meeting could race the closing check.
        if self._checking_audio and self._future is not None:
            self._pending_result = result
            self.audio_status.setText("Closing the audio check…")
            self.setEnabled(False)
            return
        self._timer.stop()
        super().done(result)
