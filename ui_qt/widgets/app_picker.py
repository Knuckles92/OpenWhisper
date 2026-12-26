"""The box for choosing an app or website, wherever Settings asks for one.

It offers the apps OpenWhisper has seen this session, then every name in the
built-in catalogue. Any other name can be typed.
"""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QSignalBlocker, pyqtSignal
from PyQt6.QtWidgets import QComboBox, QSizePolicy

from services.focus_context import catalog, recent_apps
from ui_qt.widgets.searchable_combo import SearchableComboBox


def recent_names() -> list[str]:
    """What this session's apps and sites are called, newest first, without repeats."""
    names: dict[str, str] = {}
    for identity in recent_apps():
        kind = catalog.classify(identity)
        name = kind.name if kind is not None else identity.name
        if name:
            names.setdefault(name.casefold(), name)
    return list(names.values())


class AppPicker(SearchableComboBox):
    """An app or website by name, with this session's apps first."""

    #: The names in ``recent`` are different now.
    recent_changed = pyqtSignal()

    def __init__(self, placeholder: str, parent=None):
        super().__init__(parent)
        self.recent: list[str] = []
        self.setAccessibleName(placeholder)
        self.lineEdit().setPlaceholderText(placeholder)
        # Sized for a name, not for the longest catalogue entry.
        self.setMinimumContentsLength(10)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._fill()

    def refresh(self) -> None:
        """Offer the apps seen since the last time, keeping what is typed."""
        recent = recent_names()
        if recent != self.recent:
            self.recent = recent
            self._fill()
            self.recent_changed.emit()

    def set_text(self, text: str) -> None:
        """Show ``text`` as if typed, with no signals and no name picked."""
        with QSignalBlocker(self), QSignalBlocker(self.lineEdit()):
            self.setCurrentIndex(-1)
            self.setEditText(text)

    def _fill(self) -> None:
        text = self.currentText()
        seen = {name.casefold() for name in self.recent}
        with QSignalBlocker(self), QSignalBlocker(self.lineEdit()):
            self.clear()
            self.addItems(self.recent)
            self.addItems([name for name in catalog.known_names() if name.casefold() not in seen])
        self.set_text(text)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        # Back from dictating into another app with Settings still open.
        if (event.type() == QEvent.Type.ActivationChange and hasattr(self, "recent")
                and self.isActiveWindow() and not self.view().isVisible()):
            self.refresh()
