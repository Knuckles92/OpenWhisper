"""Quick Record's microphone and dictation language, shared with Settings."""
from __future__ import annotations

import logging
import threading
from functools import lru_cache

from PyQt6.QtCore import QObject, QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QPainter
from PyQt6.QtWidgets import QStyle, QStyleOptionComboBox

from services.audio import audio_devices
from services.settings import SettingsKey, settings_manager
from services.speech import dictation_language
from ui_qt.utils.engine_selection import engine_selection_relay
from ui_qt.utils.microphones import fill_preferred, preference_update, saved_priority
from ui_qt.utils.palette import token_color
from ui_qt.widgets.no_wheel import ElidingComboBox

logger = logging.getLogger(__name__)


class _InputCombo(ElidingComboBox):
    """Right-aligned value, with the full name available in the popup."""

    failed = pyqtSignal(str)
    MINIMUM_WIDTH = 64

    def __init__(self, label: str):
        super().__init__()
        self.setObjectName("quickInput")
        self.setAccessibleName(label)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter = QPainter(self)
        control = QStyle.ComplexControl.CC_ComboBox
        self.style().drawComplexControl(control, option, painter, self)
        field = self.style().subControlRect(control, option, QStyle.SubControl.SC_ComboBoxEditField, self)
        painter.setPen(token_color("text-body" if self.isEnabled() else "text-muted"))
        text = self.fontMetrics().elidedText(self.currentText(), Qt.TextElideMode.ElideRight, field.width())
        painter.drawText(field, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)


class _Microphones(QObject):
    changed = pyqtSignal()
    loaded = pyqtSignal(object)


@lru_cache(maxsize=1)
def _microphones() -> _Microphones:
    """Only the relay outlives the tab if it closes during device enumeration."""
    relay = _Microphones()
    settings_manager.watch([SettingsKey.AUDIO_INPUT_PRIORITY], lambda _: relay.changed.emit())
    return relay


class MicrophonePicker(_InputCombo):
    selected = pyqtSignal(list)

    def __init__(self):
        super().__init__("Microphone")
        self._devices: list[audio_devices.InputDevice] | None = None
        self._waiting = False
        _microphones().changed.connect(self.refresh)
        _microphones().loaded.connect(self._loaded)
        self.activated.connect(self._choose)
        self.refresh()

    def refresh(self) -> None:
        priority = saved_priority(settings_manager.load_settings((SettingsKey.AUDIO_INPUT_PRIORITY,)))
        fill_preferred(self, priority, self._devices)
        self.setToolTip(f"{self.currentText()}\nUsed for dictation and meetings. Manage backups in Settings.")

    def showPopup(self) -> None:
        # PortAudio can block. Don't query it at startup or on the Qt thread.
        if self._waiting or not self.isEnabled():
            return
        self.setFocus(Qt.FocusReason.PopupFocusReason)
        self._waiting = True
        loaded = _microphones().loaded
        with QSignalBlocker(self):
            self.clear()
            self.addItem("Finding microphones…")

        def discover():
            # PortAudio snapshots devices at init; re-read before listing so
            # microphones plugged in since launch appear without opening Settings.
            try:
                audio_devices.refresh_portaudio()
            except Exception:
                logger.debug("Could not refresh audio devices before listing", exc_info=True)
            try:
                devices = audio_devices.list_input_devices()
            except Exception:
                logger.exception("Could not list microphones")
                devices = None
            loaded.emit(devices)

        threading.Thread(target=discover, name="quick-record-microphones", daemon=True).start()

    def _loaded(self, devices) -> None:
        if not self._waiting:
            return
        self._waiting = False
        self._devices = devices
        self.refresh()
        if devices is None:
            self.failed.emit("Couldn’t list microphones. Try again in Settings → Recording.")
        elif self.isVisible() and self.hasFocus() and self.isEnabled():
            super().showPopup()

    def _choose(self, index: int) -> None:
        if not self.isEnabled() or self._waiting:
            return
        priority = saved_priority(settings_manager.load_settings((SettingsKey.AUDIO_INPUT_PRIORITY,)))
        change = preference_update(self.itemData(index), priority, self._devices)
        if change is None:
            return
        updates, drops = change
        chosen = updates[SettingsKey.AUDIO_INPUT_PRIORITY]
        if priority == chosen:
            return
        try:
            settings_manager.update_settings(updates, remove=drops)
        except Exception:
            logger.exception("Could not save microphone")
            self.refresh()
            self.failed.emit("Couldn’t save the microphone selection.")
            return
        self.selected.emit(chosen)


class LanguagePicker(_InputCombo):
    """Switch dictation language without reconfiguring the shared host or file uploads."""

    def __init__(self):
        super().__init__("Language")
        self.activated.connect(self._choose)
        engine_selection_relay().changed.connect(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        settings = settings_manager.load_all_settings()
        active = dictation_language.job_language(settings)
        default = dictation_language.engine_language(settings)
        choices = dictation_language.accepted_languages(settings)
        with QSignalBlocker(self):
            self.clear()
            self.addItem(dictation_language.label(default), "")
            for code in choices:
                if code != default:
                    self.addItem(dictation_language.label(code), code)
            self.setCurrentIndex(max(0, self.findData(active)))
        self.setEnabled(self.count() > 1)
        self.setToolTip(dictation_language.single_language_reason(settings) or
                        "Language for dictation. The first choice follows the engine.")

    def _choose(self, index: int) -> None:
        if not self.isEnabled():
            return
        code = self.itemData(index)

        def select(settings):
            if not code:
                settings[SettingsKey.DICTATION_ACTIVE_LANGUAGE] = ""
            elif code in dictation_language.accepted_languages(settings):
                if code not in dictation_language.language_choices(settings):
                    dictation_language.add_chosen(settings, code)
                dictation_language.set_active(settings, code)

        try:
            settings_manager.mutate_settings(select)
        except Exception:
            logger.exception("Could not save dictation language")
            self.refresh()
            self.failed.emit("Couldn’t save the dictation language.")
