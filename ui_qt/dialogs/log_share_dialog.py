"""The last step of a log export: see what the file gives away, and hide it."""
from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QSyntaxHighlighter, QTextCharFormat
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from services.system.log_export import write_log_text
from services.system.log_privacy import (
    ADDRESS,
    COMPUTER,
    CUSTOM,
    DEVICE,
    FILE,
    KINDS,
    SECRET,
    USER,
    KnownNames,
    LogPrivacy,
)
from ui_qt.utils.error_messages import friendly_error_message
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.flow_layout import FlowLayout
from ui_qt.widgets.log_export_menu import size_text
from ui_qt.widgets.settings_switch import SettingsSwitch

logger = logging.getLogger(__name__)

_TITLES = {
    SECRET: "Keys and passwords",
    USER: "Your user name",
    FILE: "File names",
    COMPUTER: "Computer names",
    DEVICE: "Microphones and speakers",
    ADDRESS: "Email and network addresses",
    CUSTOM: "Words you added",
}

#: Widths at 100% text size: the choices, and the least that fits both halves.
_SIDE_WIDTH = 330
_SIDE_BY_SIDE = 780

#: How long the Copy button says "Copied" before it reads as a button again.
_COPIED_MS = 1800

#: Characters of the file the preview shows, from its end. The saved file is whole.
_PREVIEW_CHARS = 400_000

# Characters that a text document would drop or break a line at. Each becomes
# one other character, so the marks keep their places.
_ONE_LINE = {ord(c): " " for c in "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"}
_ONE_LINE |= {code: "\ufffd" for code in range(0xDC80, 0xDD00)}


def _times(count: int) -> str:
    return {1: "Found once", 2: "Found twice"}.get(count, f"Found {count:,} times")


class _MarkHighlighter(QSyntaxHighlighter):
    """Colours what was found: solid where it is hidden, tinted where it shows."""

    def __init__(self, document):
        super().__init__(document)
        self.marks: dict[int, list[tuple[int, int, bool]]] = {}

    def highlightBlock(self, text: str | None) -> None:
        for start, length, hidden in self.marks.get(self.currentBlock().blockNumber(), ()):
            mark = QTextCharFormat()
            if hidden:
                mark.setBackground(token_color("text"))
                mark.setForeground(token_color("bg"))
            else:
                mark.setBackground(token_color("warning", 56))
                mark.setForeground(token_color("warning-text-strong"))
            self.setFormat(start, length, mark)


class _KindRow(QFrame):
    """One kind of find, with a switch for hiding it."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("logsKind")
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 9, 12, 9)
        row.setSpacing(10)
        words = QVBoxLayout()
        words.setSpacing(1)
        name = QLabel(title)
        name.setObjectName("logsKindTitle")
        name.setWordWrap(True)
        self.found = QLabel("")
        self.found.setObjectName("logsKindNote")
        words.addWidget(name)
        words.addWidget(self.found)
        row.addLayout(words, stretch=1)
        self.state = QLabel("Hidden")
        self.state.setObjectName("logsKindState")
        row.addWidget(self.state)
        self.switch = SettingsSwitch()
        self.switch.setChecked(True)
        self.switch.setAccessibleName(f"Hide {title[0].lower()}{title[1:]}")
        row.addWidget(self.switch)


class LogShareDialog(QDialog):
    """Review ``texts`` and save or copy them with the private parts replaced.

    The dialog holds the text it was given. What is saved is what was
    reviewed, even though the app keeps writing to its log meanwhile.
    """

    #: The file was saved here.
    saved = pyqtSignal(object)
    #: The text went to the clipboard.
    copied = pyqtSignal()

    def __init__(
        self,
        texts: Sequence[str],
        *,
        log_file: Path,
        suggested: Path,
        known: KnownNames,
        parent=None,
    ):
        super().__init__(parent)
        self._log_file = log_file
        self._suggested = suggested
        self.privacy = LogPrivacy(texts, known)

        self.setObjectName("logShareDialog")
        self.setWindowTitle("Export Logs")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(620, 420)
        self.resize(1040, 680)

        self._outer = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._outer.setContentsMargins(0, 0, 0, 0)
        self._outer.setSpacing(0)
        self._side = self._build_side()
        self._outer.addWidget(self._side)
        self._outer.addWidget(self._build_main(), stretch=1)
        self._opened = False
        self._fit()

        self._refresh_kinds()
        # A file with nothing to point at would open on an empty preview.
        (self.marked_btn if self.privacy.counts() else self.whole_btn).setChecked(True)
        self._refresh_preview(to_end=True)

    def _build_side(self) -> QWidget:
        side = QFrame()
        side.setObjectName("logsShareSide")
        column = QVBoxLayout(side)
        column.setContentsMargins(0, 0, 0, 0)

        area = QScrollArea()
        area.setObjectName("logsShareScroll")
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("logsShareBody")
        inner = QVBoxLayout(body)
        inner.setContentsMargins(20, 20, 20, 16)
        inner.setSpacing(8)

        title = QLabel("Check before you share")
        title.setObjectName("logsShareTitle")
        title.setWordWrap(True)
        inner.addWidget(title)
        self.intro = QLabel("")
        self.intro.setObjectName("logsShareText")
        self.intro.setWordWrap(True)
        inner.addWidget(self.intro)
        inner.addSpacing(6)

        self.rows: dict[str, _KindRow] = {}
        for kind in KINDS:
            row = self.rows[kind] = _KindRow(_TITLES[kind])
            row.switch.toggled.connect(self._on_switched)
            inner.addWidget(row)

        inner.addSpacing(6)
        label = QLabel("Hide something else")
        label.setObjectName("logsKindTitle")
        inner.addWidget(label)
        add_row = QHBoxLayout()
        add_row.setSpacing(6)
        self.word_input = QLineEdit()
        self.word_input.setObjectName("logsSearchInput")
        self.word_input.setPlaceholderText("A name, a project, an address")
        self.word_input.setAccessibleName("Hide something else")
        self.word_input.setMinimumHeight(32)
        label.setBuddy(self.word_input)
        add_row.addWidget(self.word_input, stretch=1)
        self.add_btn = self._button("Hide", "logsSecondaryBtn")
        self.add_btn.setEnabled(False)
        self.word_input.textChanged.connect(
            lambda text: self.add_btn.setEnabled(bool(text.strip()))
        )
        self.add_btn.clicked.connect(self.add_word)
        self.word_input.returnPressed.connect(self.add_word)
        add_row.addWidget(self.add_btn)
        inner.addLayout(add_row)
        self.word_note = QLabel("")
        self.word_note.setObjectName("logsKindNote")
        self.word_note.setWordWrap(True)
        self.word_note.hide()
        inner.addWidget(self.word_note)
        self._chips = QWidget()
        self._chips.setObjectName("logsShareBody")
        self._chip_flow = FlowLayout(self._chips)
        self._chips.hide()
        inner.addWidget(self._chips)

        inner.addStretch(1)
        warning = QLabel(
            "This looks for what OpenWhisper is known to log, and can miss things. "
            "Error messages can sometimes quote text. Read through the file before "
            "you send it."
        )
        warning.setObjectName("logsShareWarning")
        warning.setWordWrap(True)
        inner.addWidget(warning)
        area.setWidget(body)
        column.addWidget(area)
        return side

    def _build_main(self) -> QWidget:
        main = QWidget()
        main.setObjectName("logsShareMain")
        column = QVBoxLayout(main)
        column.setContentsMargins(20, 16, 20, 16)
        column.setSpacing(12)

        self.summary = QLabel("")
        self.summary.setObjectName("logsShareSummary")
        self.summary.setWordWrap(True)
        column.addWidget(self.summary)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        switcher = QFrame()
        switcher.setObjectName("logsSegmented")
        segments = QHBoxLayout(switcher)
        segments.setContentsMargins(2, 2, 2, 2)
        segments.setSpacing(2)
        self._view_group = QButtonGroup(self)
        self.marked_btn = self._button("Marked entries", "logsSegmentBtn")
        self.whole_btn = self._button("Whole file", "logsSegmentBtn")
        for button in (self.marked_btn, self.whole_btn):
            button.setCheckable(True)
            self._view_group.addButton(button)
            segments.addWidget(button)
        self._view_group.buttonClicked.connect(lambda _b: self._refresh_preview(to_end=True))
        tools.addWidget(switcher)
        tools.addStretch(1)
        self.all_btn = self._button("Show all", "logsToolBtn")
        self.all_btn.clicked.connect(self._on_all_clicked)
        tools.addWidget(self.all_btn)
        column.addLayout(tools)

        self.preview = QPlainTextEdit()
        self.preview.setObjectName("logsPreview")
        self.preview.setAccessibleName("What the file will say")
        self.preview.setReadOnly(True)
        self._highlighter = _MarkHighlighter(self.preview.document())
        column.addWidget(self.preview, stretch=1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.size_label = QLabel("")
        self.size_label.setObjectName("logsStatusLabel")
        self.size_label.setWordWrap(True)
        foot.addWidget(self.size_label, stretch=1)
        self.copy_btn = self._button("Copy to clipboard", "logsSecondaryBtn")
        self.copy_btn.setToolTip("Copy the text as it will be shared, with what you hide replaced")
        self.copy_btn.clicked.connect(self.copy_text)
        self._copied_timer = QTimer(self)
        self._copied_timer.setSingleShot(True)
        self._copied_timer.setInterval(_COPIED_MS)
        self._copied_timer.timeout.connect(self._refresh_copy_label)
        foot.addWidget(self.copy_btn)
        self.save_btn = self._button("Save clean copy…", "logsExportBtn")
        self.save_btn.clicked.connect(lambda: self.save_to_file())
        foot.addWidget(self.save_btn)
        column.addLayout(foot)
        return main

    @staticmethod
    def _button(text: str, name: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Enter in the word field adds the word. The dialog has no default
        # button, or that same key would go on to press it.
        button.setAutoDefault(False)
        if name != "logsSegmentBtn":
            button.setMinimumHeight(34)
        return button

    def _fit(self) -> None:
        """Put the choices above the preview when both don't fit side by side."""
        scale = current_ui_font_scale()
        stacked = self.width() < _SIDE_BY_SIDE * scale
        self._side.setMinimumWidth(0 if stacked else round(_SIDE_WIDTH * scale))
        self._side.setMaximumWidth(16_777_215 if stacked else round(_SIDE_WIDTH * scale))
        self._side.setMaximumHeight(round(self.height() * 0.45) if stacked else 16_777_215)
        self._outer.setDirection(
            QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._opened:
            self._opened = True
            # The preview was filled before it had its real width.
            QTimer.singleShot(0, self._show_newest)

    def _show_newest(self) -> None:
        bar = self.preview.verticalScrollBar()
        bar.setValue(bar.maximum())

    def hidden_kinds(self) -> set[str]:
        return {kind for kind, row in self.rows.items() if row.switch.isChecked()}

    def output_text(self) -> str:
        """The file as it would be saved now."""
        return self.privacy.redacted_text(self.hidden_kinds())

    def add_word(self) -> None:
        word = self.word_input.text().strip()
        if not word:
            return
        before = self.privacy.counts()[CUSTOM]
        self.privacy.set_words([*self.privacy.words, word])
        if self.privacy.counts()[CUSTOM] == before and word.lower() not in {
            w.lower() for w in self.privacy.words[:-1]
        }:
            self.privacy.set_words(self.privacy.words[:-1])
            self.word_note.setText(f"“{word}” isn't in this file.")
            self.word_note.show()
            return
        self.word_note.hide()
        self.word_input.clear()
        self.rows[CUSTOM].switch.setChecked(True)
        self._words_changed()

    def remove_word(self, word: str) -> None:
        self.privacy.set_words(w for w in self.privacy.words if w != word)
        self._words_changed()

    def _words_changed(self) -> None:
        while (item := self._chip_flow.takeAt(0)) is not None:
            chip = item.widget()
            if chip is not None:
                chip.hide()
                chip.deleteLater()
        for word in self.privacy.words:
            short = word if len(word) <= 28 else word[:27] + "…"
            chip = self._button(f"{short}  ×".replace("&", "&&"), "logsWordChip")
            chip.setMinimumHeight(0)
            chip.setAccessibleName(f"Stop hiding {word}")
            chip.setToolTip("Stop hiding this")
            chip.clicked.connect(lambda _checked=False, w=word: self.remove_word(w))
            self._chip_flow.addWidget(chip)
        self._chips.setVisible(bool(self.privacy.words))
        self._chips.updateGeometry()
        self._refresh_kinds()
        self._refresh_preview()

    def _on_switched(self) -> None:
        self._refresh_kinds()
        self._refresh_preview()

    def _on_all_clicked(self) -> None:
        hide = not self._all_hidden()
        for row in self.rows.values():
            row.switch.blockSignals(True)
            row.switch.setChecked(hide)
            row.switch.blockSignals(False)
            row.switch.update()
        self._on_switched()

    def _all_hidden(self) -> bool:
        hidden = self.hidden_kinds()
        return all(kind in hidden for kind in self.privacy.counts())

    def _refresh_kinds(self) -> None:
        counts = self.privacy.counts()
        for kind, row in self.rows.items():
            row.setVisible(counts[kind] > 0)
            row.found.setText(_times(counts[kind]))
            hidden = row.switch.isChecked()
            row.state.setText("Hidden" if hidden else "Shown")
            set_style_property(row.state, "shown", not hidden)
        total = sum(counts.values())
        hidden_kinds = self.hidden_kinds()
        gone = sum(n for kind, n in counts.items() if kind in hidden_kinds)
        noun = "place" if total == 1 else "places"
        if not total:
            summary = "Nothing private was recognized"
        elif gone == total:
            summary = f"{total:,} {noun} hidden"
        else:
            summary = f"{gone:,} of {total:,} {noun} hidden"
        self.summary.setText(summary)
        self.intro.setText(
            "OpenWhisper found these in what you're exporting. What you hide is "
            "replaced in the copy. The log on this computer stays as it is."
            if total
            else "OpenWhisper didn't recognize anything private in what you're exporting."
        )
        self.all_btn.setVisible(total > 0)
        self.all_btn.setText("Show all" if gone == total else "Hide all")
        self.marked_btn.setEnabled(total > 0)
        if not total:
            self.whole_btn.setChecked(True)
        self.save_btn.setText("Save clean copy…" if total and gone == total else "Save…")
        # What was copied no longer matches what would be copied now.
        self._copied_timer.stop()
        self._refresh_copy_label()

    def _refresh_copy_label(self) -> None:
        counts = self.privacy.counts()
        hidden = self.hidden_kinds()
        total = sum(counts.values())
        clean = bool(total) and all(kind in hidden for kind, n in counts.items() if n)
        self.copy_btn.setText("Copy clean text" if clean else "Copy to clipboard")

    def _refresh_preview(self, *, to_end: bool = False) -> None:
        hidden = self.hidden_kinds()
        only_marked = self.marked_btn.isChecked()
        wanted = [
            i for i, spans in enumerate(self.privacy.spans) if spans or not only_marked
        ]
        # Newest first until the preview is full, then back in order.
        pieces = []
        length = 0
        for index in reversed(wanted):
            piece = self.privacy.redacted(index, hidden)
            pieces.append(piece)
            length += len(piece[0])
            if length >= _PREVIEW_CHARS:
                break
        pieces.reverse()

        lines: list[str] = []
        marks: dict[int, list[tuple[int, int, bool]]] = {}
        for text, spans in pieces:
            text = text.removesuffix("\n")
            at = 0
            for line in text.split("\n"):
                end = at + len(line)
                wide = not line.isascii()
                for span in spans:
                    if span.start < end and span.end > at:
                        start = max(span.start, at) - at
                        stop = min(span.end, end) - at
                        if wide:
                            # The document counts in UTF-16 units.
                            start, stop = (
                                len(line[:n].encode("utf-16-le", "surrogatepass")) // 2
                                for n in (start, stop)
                            )
                        marks.setdefault(len(lines), []).append(
                            (start, stop - start, span.kind in hidden)
                        )
                lines.append(line.translate(_ONE_LINE))
                at = end + 1

        bar = self.preview.verticalScrollBar()
        offset = bar.value()
        self._highlighter.marks = marks
        self.preview.setPlainText("\n".join(lines))
        bar.setValue(bar.maximum() if to_end else min(offset, bar.maximum()))

        size = len(self.output_text().encode("utf-8", "surrogateescape"))
        note = size_text(size)
        if len(pieces) < len(wanted):
            note += f" · Preview shows the last {len(pieces):,} of {len(wanted):,} entries"
        self.size_label.setText(note)

    def copy_text(self) -> bool:
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(self.output_text().translate({
            code: "\ufffd" for code in range(0xDC80, 0xDD00)
        }))
        self.copy_btn.setText("Copied")
        self._copied_timer.start()
        self.copied.emit()
        return True

    def save_to_file(self, destination: Path | None = None) -> Path | None:
        """Ask where to save, unless told, and write the file as reviewed."""
        if destination is None:
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "Export OpenWhisper Logs",
                str(self._suggested),
                "Text files (*.txt);;Log files (*.log);;All files (*)",
            )
            if not chosen:
                return None
            destination = Path(chosen)
        try:
            outcome = write_log_text(destination, self.output_text(), log_file=self._log_file)
        except ValueError as exc:
            QMessageBox.information(self, "Export Logs", str(exc))
            return None
        except OSError as exc:
            logger.warning("Failed to export logs: %s", type(exc).__name__, exc_info=True)
            QMessageBox.warning(
                self, "Export Logs", f"Could not save logs:\n{friendly_error_message(exc)}"
            )
            return None
        self.saved.emit(outcome.path)
        self.accept()
        return outcome.path
