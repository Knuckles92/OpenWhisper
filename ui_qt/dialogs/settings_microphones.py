"""Settings → Recording → Microphone: the preferred microphone and its backups.

``audio_input_priority`` is the single source of truth. Its first entry is the
preferred microphone in the combo (Home mirrors that combo); the
rest are the backups, listed in order above a fixed System default row.
Combo items carry an entry token rather than a device index, because indexes
shift whenever PortAudio re-reads its devices.
"""
from __future__ import annotations

import itertools
import logging
import threading
from typing import Callable, List, Optional

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services.audio import audio_devices
from services.audio.audio_devices import InputDevice, match_entry, short_name
from services.settings import SettingsKey
from ui_qt.dialogs.settings_fields import settings_caption
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.icons import design_icon
from ui_qt.utils.list_reconcile import HistoryDelivery
from ui_qt.utils.microphones import (
    SYSTEM_DEFAULT as SYSTEM_DEFAULT,
    choice_label,
    device_label,
    entry_token,
    fill_preferred,
    listed_devices,
    preference_update,
    preferred_token as preferred_token,
    saved_priority,
    token_entry,
)
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import Button, neutral_button
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.no_wheel import ElidingComboBox
from ui_qt.widgets.setting_tile import FieldTile, InfoTile
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

OUTCOME_REFRESHED = "refreshed"
OUTCOME_BUSY = "busy"
IN_USE = "Microphones are in use. Refresh when recording or the meeting ends."
_device_tokens = itertools.count(1)
_device_delivery: HistoryDelivery | None = None


def rail_value(settings: dict) -> str:
    names = [short_name(entry["name"]) for entry in saved_priority(settings)]
    if not names:
        return "System default"
    value = " → ".join(names[:2])
    return value + (f" +{len(names) - 2}" if len(names) > 2 else "")


def preferred_name(settings: dict) -> str:
    priority = saved_priority(settings)
    return short_name(priority[0]["name"]) if priority else "Default microphone"


class _PreferredRow(QWidget):
    """The microphone combo with Refresh beside it, or under it when narrow."""

    # Room for a typical "Microphone (USB Audio Device)" plus the button.
    NARROW_BELOW = 400

    def __init__(self, combo, button):
        super().__init__()
        self.setObjectName("micPreferredRow")
        self._button = button
        self._layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self._layout.addWidget(combo, 1)
        self._layout.addWidget(button)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = self.width() < round(self.NARROW_BELOW * current_ui_font_scale())
        direction = QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight
        if self._layout.direction() != direction:
            self._layout.setDirection(direction)
            self._layout.setAlignment(
                self._button, Qt.AlignmentFlag.AlignLeft if narrow else Qt.AlignmentFlag.AlignVCenter,
            )


def _row_button(row: QWidget, kind: str) -> Optional[QPushButton]:
    return next((button for button in row.findChildren(QPushButton) if button.property("kind") == kind), None)


class MicrophoneSection:
    """Builds the Microphone group and keeps it in step with the saved order."""

    def __init__(self, dialog, list_devices: Callable[[], list]):
        global _device_delivery
        if _device_delivery is None:
            _device_delivery = HistoryDelivery()
        _device_delivery.loaded.connect(dialog._apply_audio_devices)
        self.dialog = dialog
        self._list_devices = list_devices
        # None until the first enumeration arrives: until then nothing can be
        # called "Not connected".
        self.devices: Optional[List[InputDevice]] = None
        self.priority: List[dict] = []
        self.refresh_button: Optional[QPushButton] = None

    def build(self, layout) -> None:
        dialog = self.dialog
        combo = ElidingComboBox()
        combo.setObjectName("settingsAudioDeviceCombo")
        combo.setMinimumHeight(40)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        dialog.audio_device_combo = combo
        self.refresh_button = neutral_button(Button("Refresh"))
        self.refresh_button.setToolTip("Look for microphones plugged in since OpenWhisper started")
        self.refresh_button.clicked.connect(self.refresh_devices)
        row = _PreferredRow(combo, self.refresh_button)
        dialog.audio_device_tile = FieldTile(
            "Preferred microphone",
            "Used for dictation and meetings.",
            row,
            design_icon("microphone-blue.svg"),
        )
        self.status = settings_caption("")
        self.status.hide()
        dialog.audio_device_tile.add_body(self.status)

        dialog.microphone_backup_tile = InfoTile(
            "If it's unplugged, use",
            "OpenWhisper moves down this list, even in the middle of a dictation.",
            design_icon("stack-slate.svg"),
        )
        self.rows = QWidget()
        self.rows.setObjectName("micBackupList")
        self.rows_layout = QVBoxLayout(self.rows)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(6)
        dialog.microphone_backup_tile.add_body(self.rows)
        self.add_combo = ElidingComboBox()
        self.add_combo.setMinimumHeight(36)
        self.add_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.add_combo.setAccessibleName("Add a backup microphone")
        self.add_combo.activated.connect(self._on_add_chosen)
        dialog.microphone_backup_tile.add_body(self.add_combo)
        dialog._tile_group(
            layout, "Microphone", [dialog.audio_device_tile, dialog.microphone_backup_tile], columns=1,
        )
        self.load(dialog._settings_snapshot())
        self.enumerate(refresh=not self._is_busy(), report_busy=False)

    def load(self, settings: dict) -> None:
        self.priority = saved_priority(settings)
        self._render()

    def enumerate(self, *, refresh: bool = False, report_busy: bool = True) -> None:
        """List devices off the Qt thread; the driver can take seconds to answer."""
        dialog = self.dialog
        dialog._audio_device_generation = generation = next(_device_tokens)
        loaded = _device_delivery.loaded
        # Bound here: through the section the worker would hold the window.
        list_devices = self._list_devices

        def load():
            outcome = ""
            try:
                if refresh:
                    try:
                        refreshed = audio_devices.refresh_portaudio()
                    except Exception:
                        if report_busy:
                            raise
                        logger.debug("Couldn't refresh audio devices before listing", exc_info=True)
                        refreshed = False
                    if report_busy:
                        outcome = OUTCOME_REFRESHED if refreshed else OUTCOME_BUSY
                devices = list_devices()
            except Exception:
                logger.warning("Couldn't discover audio inputs", exc_info=True)
                devices = []
            loaded.emit(generation, outcome, devices, "")

        threading.Thread(target=load, name="settings-audio-devices", daemon=True).start()

    def apply_devices(self, devices: list, outcome: str) -> None:
        self.devices = [device for device in devices if isinstance(device, InputDevice)]
        if self.refresh_button is not None:
            self.refresh_button.setEnabled(True)
        self._say(IN_USE if outcome == OUTCOME_BUSY else "")
        self._render()

    def _is_busy(self) -> bool:
        meeting_active = getattr(self.dialog, "get_meeting_active", None)
        if audio_devices.open_stream_count(include_cached=False) > 0 or bool(meeting_active and meeting_active()):
            return True
        from services.audio import audio_player

        return bool(audio_player.player().is_playing)

    def refresh_devices(self, *, quiet: bool = False) -> None:
        if self._is_busy():
            if not quiet:
                self._say(IN_USE)
            return
        if quiet:
            self.enumerate(refresh=True, report_busy=False)
            return
        self._say("")
        self.refresh_button.setEnabled(False)
        self.enumerate(refresh=True)

    def choose_preferred(self, token) -> None:
        change = preference_update(token, self.priority, self.devices)
        if change is not None:
            updates, drops = change
            self._save(updates[SettingsKey.AUDIO_INPUT_PRIORITY], updates, drops)

    def _move(self, index: int, offset: int) -> None:
        target = index + offset
        if not (1 <= index < len(self.priority) and 1 <= target < len(self.priority)):
            return
        priority = list(self.priority)
        priority[index], priority[target] = priority[target], priority[index]
        self._save(priority)

    def _remove(self, index: int) -> None:
        if not 1 <= index < len(self.priority):
            return
        self._save(self.priority[:index] + self.priority[index + 1:])

    def _on_add_chosen(self, _index: int) -> None:
        entry = token_entry(self.add_combo.currentData())
        self.add_combo.setCurrentIndex(0)
        if entry is None or entry in self.priority or not self.priority:
            return
        self._save(self.priority + [entry])

    def _save(self, priority: List[dict], updates: Optional[dict] = None, drops: tuple = ()) -> None:
        dialog = self.dialog
        updates = updates or {SettingsKey.AUDIO_INPUT_PRIORITY: priority}
        if not dialog._persist_many(updates, drops=drops):
            self._render()
            return
        self.priority = priority
        self._render()
        if dialog.on_audio_device_changed:
            dialog.on_audio_device_changed(priority)

    def _match(self, entry: dict) -> Optional[InputDevice]:
        return match_entry(entry, self.devices) if self.devices else None

    def _say(self, text: str) -> None:
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _render(self) -> None:
        held = self._held_focus()
        self.dialog.audio_device_tile.set_description(
            "Used for dictation and meetings."
            if self.priority else
            "Used for dictation and meetings. Choose one to set backups for when it's unplugged."
        )
        fill_preferred(self.dialog.audio_device_combo, self.priority, self.devices)
        old_rows = self._fill_rows()
        self._fill_add_combo()
        # Focus moves to the new rows before the old ones hide: hiding the
        # focused row would hand focus down the chain to the window header.
        target = self._focus_target(held) if held is not None else None
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)
        for row in old_rows:
            row.hide()
            row.deleteLater()

    def _held_focus(self) -> Optional[tuple]:
        """``(kind, entry token, row)`` of the list control with focus, if any."""
        focused = QApplication.focusWidget()
        if focused is self.add_combo:
            return ("add", "", -1)
        if focused is None or not self.rows.isAncestorOf(focused) or not focused.property("kind"):
            return None
        return (
            focused.property("kind"),
            focused.property("entry"),
            self.rows_layout.indexOf(focused.parentWidget()),
        )

    def _focus_target(self, held: tuple) -> Optional[QWidget]:
        """Where focus goes after a rebuild: the same microphone, else its neighbour."""
        kind, token, index = held
        rows = [self.rows_layout.itemAt(i).widget() for i in range(self.rows_layout.count() - 1)]
        if kind == "add":
            # Adding the last free microphone disables the picker.
            return None if self.add_combo.isEnabled() or not rows else _row_button(rows[-1], "remove")
        same = next((row for row in rows if _row_button(row, "remove").property("entry") == token), None)
        if same is not None:
            # Up at the top and Down at the bottom are gone; the other arrow is next to it.
            for choice in (kind, "down" if kind == "up" else "up", "remove"):
                button = _row_button(same, choice)
                if button.isEnabled():
                    return button
        if rows:
            return _row_button(rows[min(index, len(rows) - 1)], "remove")
        return next(
            (widget for widget in (self.add_combo, self.refresh_button, self.dialog.audio_device_combo)
             if widget.isEnabled()),
            None,
        )

    def _fill_rows(self) -> List[QWidget]:
        """Lay out fresh rows; returns the old ones, still shown, for the caller to drop."""
        old_rows = []
        while self.rows_layout.count():
            item = self.rows_layout.takeAt(0)
            if item.widget() is not None:
                old_rows.append(item.widget())
        backups = self.priority[1:]
        self.dialog.microphone_backup_tile.setVisible(bool(self.priority))
        buttons = []
        for offset, entry in enumerate(backups):
            index = offset + 1
            label, connected = device_label(entry, self.devices)
            row = self._row(
                label,
                "" if connected else "Not connected",
                state="" if connected else "missing",
                entry=entry_token(entry),
                up=(lambda _=False, i=index: self._move(i, -1)) if offset > 0 else None,
                down=(lambda _=False, i=index: self._move(i, 1)) if offset < len(backups) - 1 else None,
                remove=lambda _=False, i=index: self._remove(i),
            )
            self.rows_layout.addWidget(row)
            # Shown now rather than when the layout gets to it: focus given to
            # a hidden button waits for it and is lost to the next focus change.
            row.show()
            buttons += [button for button in row.findChildren(QPushButton) if button.isEnabled()]
        self.rows_layout.addWidget(self._row("System default", "Always last", state="fixed"))
        # New rows join the end of the window's Tab order, after the sections below.
        previous = self.refresh_button
        for widget in (*buttons, self.add_combo):
            QWidget.setTabOrder(previous, widget)
            previous = widget
        return old_rows

    def _row(
        self,
        label: str,
        note: str,
        *,
        state: str,
        entry: str = "",
        up: Optional[Callable] = None,
        down: Optional[Callable] = None,
        remove: Optional[Callable] = None,
    ) -> QFrame:
        row = QFrame()
        row.setObjectName("micBackupRow")
        set_style_property(row, "state", state)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(12, 6, 6, 6)
        layout.setSpacing(4)
        text = QWidget()
        text.setObjectName("micBackupText")
        column = QVBoxLayout(text)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(1)
        # Wrapped, not elided: a narrow column would cut every name to
        # "Microphone (…" and hide the part that tells them apart.
        name = WrappedLabel(label)
        name.setObjectName("micBackupName")
        column.addWidget(name)
        if note:
            hint = ElidingLabel(note)
            hint.setObjectName("micBackupNote")
            column.addWidget(hint)
        layout.addWidget(text, 1)
        if state != "fixed":
            for kind, action, tip in (("up", up, "Move up"), ("down", down, "Move down"),
                                      ("remove", remove, "Remove")):
                button = QPushButton()
                button.setObjectName("micBackupButton")
                button.setProperty("kind", kind)
                button.setProperty("entry", entry)
                button.setFixedSize(28, 28)
                button.setIconSize(QSize(14, 14))
                button.setFlat(True)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.setToolTip(tip)
                button.setAccessibleName(f"{tip}: {label}")
                if action is not None:
                    button.clicked.connect(action)
                else:
                    # The top row has no Up and the bottom no Down; keeping
                    # the space lines every row's buttons up.
                    policy = button.sizePolicy()
                    policy.setRetainSizeWhenHidden(True)
                    button.setSizePolicy(policy)
                    button.setEnabled(False)
                    button.hide()
                layout.addWidget(button)
        return row

    def _fill_add_combo(self) -> None:
        combo = self.add_combo
        blocker = combo.blockSignals(True)
        combo.clear()
        if self.devices is None:
            combo.addItem("Looking for microphones…", None)
        else:
            taken = {self._match(entry) for entry in self.priority} - {None}
            choices = [device for device in listed_devices(self.devices) if device not in taken]
            combo.addItem("Add a microphone…" if choices else "No other microphones found", None)
            for device in choices:
                combo.addItem(choice_label(device), entry_token(device.key))
        combo.setEnabled(combo.count() > 1)
        combo.setCurrentIndex(0)
        combo.blockSignals(blocker)
