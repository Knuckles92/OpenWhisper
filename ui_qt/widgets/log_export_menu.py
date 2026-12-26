"""The small menu under the Logs window's Export button: what goes in the export."""
from __future__ import annotations

from dataclasses import dataclass

from PyQt6.QtCore import QEvent, QPoint, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QFrame,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)


@dataclass(frozen=True)
class ExportScope:
    """One choice of what to export."""

    key: str
    title: str
    records: int
    size: int


def size_text(size: int) -> str:
    kilobytes = size / 1024
    return f"{kilobytes / 1024:.1f} MB" if kilobytes >= 1024 else f"{kilobytes:.1f} KB"


def entries_text(records: int, size: int) -> str:
    noun = "entry" if records == 1 else "entries"
    return f"{records:,} {noun}, {size_text(size)}"


class LogExportMenu(QFrame):
    """A card inside the window rather than a popup, so any desktop can place it."""

    #: The scope's key, and whether the crash log goes along.
    accepted = pyqtSignal(str, bool)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("logsExportMenu")
        self._anchor: QWidget | None = None
        self._scopes: dict[str, ExportScope] = {}
        self._group = QButtonGroup(self)

        column = QVBoxLayout(self)
        column.setContentsMargins(16, 14, 16, 14)
        column.setSpacing(10)
        self._choices = QVBoxLayout()
        self._choices.setSpacing(10)
        column.addLayout(self._choices)

        self._rule = QFrame()
        self._rule.setObjectName("logsMenuRule")
        self._rule.setFixedHeight(1)
        column.addWidget(self._rule)

        self.crash_check = QCheckBox("Add the crash log")
        self.crash_check.setObjectName("logsCheckBox")
        self.crash_check.setChecked(True)
        column.addWidget(self.crash_check)

        self.go_btn = QPushButton("Check, then copy or save…")
        self.go_btn.setObjectName("logsExportBtn")
        self.go_btn.setMinimumHeight(34)
        self.go_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.go_btn.clicked.connect(self._accept)
        column.addWidget(self.go_btn)
        self.hide()

    @property
    def scopes(self) -> dict[str, ExportScope]:
        return self._scopes

    def set_scopes(self, scopes: list[ExportScope], crash_size: int) -> None:
        while (item := self._choices.takeAt(0)) is not None:
            row = item.widget()
            if row is not None:
                row.hide()
                row.deleteLater()
        self._scopes = {scope.key: scope for scope in scopes}
        for index, scope in enumerate(scopes):
            row = QFrame()
            row.setObjectName("logsScope")
            box = QVBoxLayout(row)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(1)
            caption = entries_text(scope.records, scope.size)
            radio = QRadioButton(scope.title.replace("&", "&&"))
            radio.setObjectName("logsScopeRadio")
            radio.setAccessibleDescription(caption)
            radio.setProperty("scope", scope.key)
            radio.setChecked(index == 0)
            self._group.addButton(radio)
            box.addWidget(radio)
            note = QLabel(caption)
            note.setObjectName("logsScopeNote")
            # Under the title rather than the button beside it.
            note.setContentsMargins(26, 0, 0, 0)
            box.addWidget(note)
            self._choices.addWidget(row)
        self.crash_check.setVisible(crash_size > 0)
        self.crash_check.setText(f"Add the crash log ({size_text(crash_size)})")
        self._rule.setVisible(crash_size > 0 and bool(scopes))

    def choose(self, key: str) -> None:
        for button in self._group.buttons():
            if button.property("scope") == key:
                button.setChecked(True)

    def chosen(self) -> str:
        button = self._group.checkedButton()
        return str(button.property("scope")) if button is not None else ""

    def open_under(self, anchor: QWidget) -> None:
        """Show the card below ``anchor``, right edges aligned."""
        self._anchor = anchor
        self.show()
        self.raise_()
        self.place()
        application = QApplication.instance()
        if application is not None:
            application.installEventFilter(self)
        focus = self._group.checkedButton() or self.go_btn
        focus.setFocus(Qt.FocusReason.PopupFocusReason)

    def place(self) -> None:
        host = self.parentWidget()
        if self._anchor is None or host is None:
            return
        self.adjustSize()
        width = min(max(300, self.sizeHint().width()), host.width() - 16)
        height = self.sizeHint().height()
        corner = self._anchor.mapTo(host, QPoint(self._anchor.width(), self._anchor.height()))
        left = max(8, min(corner.x() - width, host.width() - width - 8))
        top = max(8, min(corner.y() + 6, host.height() - height - 8))
        self.setGeometry(left, top, width, height)

    def hideEvent(self, event) -> None:
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget):
            inside = watched is self or self.isAncestorOf(watched)
            # The button closes the card itself; closing it here first would
            # make that click open it again.
            if not inside and watched is not self._anchor:
                self.hide()
        return super().eventFilter(watched, event)

    def _accept(self) -> None:
        self.hide()
        self.accepted.emit(
            self.chosen(), self.crash_check.isVisibleTo(self) and self.crash_check.isChecked()
        )
