"""The compact annotate toolbar that rides under the selection.

One painted widget rather than a row of QToolButtons: the app stylesheet
restyles every QToolButton, and here each control needs its own look (tool
icons tinted with the chosen colour, round swatches, a filled Keep). It
never takes keyboard focus, so typing and shortcuts stay with the overlay.
The widget is exactly the panel; the overlay paints its shadow, so no
margin around it swallows clicks meant for the screenshot.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QKeySequence, QPainter, QPen
from PyQt6.QtWidgets import QToolTip, QWidget

from ui_qt.snap import pointed
from ui_qt.snap.annotations import SWATCHES, RedactStyle, Tool
from ui_qt.snap.chrome import chrome_font, paint_panel
from ui_qt.snap.icons import paint_icon
from ui_qt.utils.palette import Palette
from ui_qt.widgets.walkthrough_icons import paint_icon as paint_walkthrough_icon

BUTTON = 34
SWATCH = 26
ICON = 20
PAD = 6
SEPARATOR = 13
RADIUS = 12.0
LABEL_PAD = 6
LABEL_GAP = 4

_TOOLS = (
    (Tool.ARROW, "Arrow (A) · Shift to align to 45° angles"),
    (Tool.BOX, "Box (B) · Shift for a square"),
    (Tool.ELLIPSE, "Ellipse (O) · Shift for a circle"),
    (Tool.PEN, "Pen (P)"),
    (Tool.HIGHLIGHTER, "Highlighter (H)"),
    (Tool.TEXT, "Text (T)"),
    (Tool.STEP, "Step number (N)"),
    (Tool.REDACT, "Redact (R) · Drag to cover private details (Blackout, Blur, or Pixelate)"),
)

_REDACT_STYLES = (
    (
        RedactStyle.BLACKOUT,
        "Blackout",
        "Blackout · Solid opaque cover over private details. Remembered for future screenshots.",
    ),
    (
        RedactStyle.BLUR,
        "Blur",
        "Blur · Soft blur over private details. Remembered for future screenshots.",
    ),
    (
        RedactStyle.PIXELATE,
        "Pixelate",
        "Pixelate · Mosaic blocks over private details. Remembered for future screenshots.",
    ),
)
_SEGMENT_PAD = 7


@dataclass(frozen=True)
class _Button:
    kind: str
    value: str
    rect: QRect
    tip: str
    label: str


def _layout(
    live: bool,
    label_metrics: QFontMetrics,
    mark_shortcuts: dict[str, str],
    *,
    auto_mode: bool = True,
    window_picker: bool = False,
    snap_shortcut: str = "",
) -> tuple[list[_Button], list[tuple[int, int]]]:
    """Buttons left to right, and the x of each group separator, inside the panel."""
    buttons: list[_Button] = []
    separators: list[tuple[int, int]] = []
    x = PAD
    top = PAD

    def add(kind: str, value: str, tip: str, width: int = BUTTON, *, label: str = "") -> None:
        nonlocal x
        if label:
            width = ICON + LABEL_GAP + label_metrics.horizontalAdvance(label) + 2 * LABEL_PAD + 4
        buttons.append(_Button(kind, value, QRect(x, top, width, BUTTON), tip, label))
        x += width

    def separate() -> None:
        nonlocal x
        separators.append((x + SEPARATOR // 2, top))
        x += SEPARATOR

    for tool, tip in _TOOLS:
        if live:
            tip += f" · Hold {'Cmd' if sys.platform == 'darwin' else 'Ctrl'} to pin"
        add("tool", tool.value, tip)
    separate()
    if not live or not auto_mode:
        undo_key = QKeySequence(QKeySequence.StandardKey.Undo).toString(
            QKeySequence.SequenceFormat.NativeText
        ) or ("⌘Z" if sys.platform == "darwin" else "Ctrl+Z")
        redo_key = QKeySequence("Ctrl+Shift+Z").toString(
            QKeySequence.SequenceFormat.NativeText
        )
        add("undo", "undo", f"Undo ({undo_key})")
        add("redo", "redo", f"Redo ({redo_key})")
        separate()
    for index, swatch in enumerate(SWATCHES):
        add("color", str(index), f"{swatch.name} ({index + 1})", SWATCH)
    separate()
    add("infill", "infill", "Fill new boxes and ellipses with a light tint; off leaves only the outline. Remembered for future screenshots.", label="Infill")
    x += 4
    for style, label, tip in _REDACT_STYLES:
        seg_width = label_metrics.horizontalAdvance(label) + 2 * _SEGMENT_PAD
        buttons.append(_Button("redact_style", style.value, QRect(x, top, seg_width, BUTTON), tip, label))
        x += seg_width
    x += 4
    add("snap", "snap", "Snap to corners and window edges (S)")
    if live:
        separate()
        region_tip = (
            "Select an area for automatic screenshots; close its × to capture the whole screen"
            if auto_mode
            else "Select an area to capture; close its × to capture the whole screen"
        )
        add("region", "region", region_tip, label="Region")
        if window_picker:
            window_tip = (
                "Pick a window for automatic screenshots; close its × to capture the whole screen"
                if auto_mode
                else "Pick a window to capture; close its × to capture the whole screen"
            )
            add("window", "window", window_tip, label="Window")
        if auto_mode:
            separate()
            add("delay", "delay", "Screenshot delay", max(148, label_metrics.horizontalAdvance("Delay · Instant") + 61))
        separate()
        keep_key = mark_shortcuts.get("keep_marks", "K while drawing")
        clear_key = mark_shortcuts.get("clear", "C while drawing")
        add("keep_marks", "keep_marks", f"Keep marks ({keep_key})", label="Keep marks")
        add("clear", "clear", f"Clear marks ({clear_key})", label="Clear marks")
        if auto_mode:
            add("drop", "drop", "Put the tool down and return to the desktop (Esc)")
        else:
            separate()
            add("drop", "drop", "Put the tool down and return to the desktop (Esc)")
            snap_tip = (
                f"Take screenshot ({snap_shortcut})"
                if snap_shortcut
                else "Take screenshot (Enter while drawing)"
            )
            add("keep", "keep", snap_tip)
    else:
        separate()
        add("drop", "drop", "Cancel (Esc)")
        add("keep", "keep", "Keep (Enter)")
    return buttons, separators


def _wrap(buttons: list[_Button], width: int) -> tuple[list[_Button], list[tuple[int, int]]]:
    """Move whole control groups to another row when the screen is narrow."""
    groups: list[list[_Button]] = [[]]
    for button in buttons:
        previous = groups[-1]
        if previous and button.rect.left() - previous[-1].rect.right() - 1 >= SEPARATOR:
            groups.append([])
        groups[-1].append(button)
    wrapped: list[_Button] = []
    separators: list[tuple[int, int]] = []
    x, top = PAD, PAD
    for group in groups:
        group_width = group[-1].rect.right() + 1 - group[0].rect.left()
        gap = SEPARATOR if x > PAD else 0
        if x > PAD and x + gap + group_width + PAD > width:
            x, top, gap = PAD, top + BUTTON + 4, 0
        if gap:
            separators.append((x + SEPARATOR // 2, top))
        x += gap
        offset = QPoint(x - group[0].rect.left(), top - PAD)
        wrapped.extend(replace(button, rect=button.rect.translated(offset)) for button in group)
        x += group_width
    return wrapped, separators


class SnapToolbar(QWidget):
    """Tools, undo and redo, colours, then Cancel and Keep."""

    tool_chosen = pyqtSignal(str)
    color_chosen = pyqtSignal(int)
    undo_clicked = pyqtSignal()
    redo_clicked = pyqtSignal()
    drop_clicked = pyqtSignal()
    keep_clicked = pyqtSignal()
    snap_clicked = pyqtSignal()
    infill_clicked = pyqtSignal()
    redact_style_chosen = pyqtSignal(str)
    keep_marks_clicked = pyqtSignal()
    clear_clicked = pyqtSignal()
    region_clicked = pyqtSignal()
    window_clicked = pyqtSignal()

    def __init__(self, parent: QWidget | None, palette: Palette, *, live: bool = False,
                 auto_mode: bool = True, window_picker: bool | None = None,
                 flags: Qt.WindowType = Qt.WindowType.Widget,
                 mark_shortcuts: dict[str, str] | None = None,
                 snap_shortcut: str = "") -> None:
        # The delay widget also uses Snap's painting helpers. Defer this
        # import so opening the Walkthrough tab first cannot form a cycle.
        from ui_qt.widgets.capture_delay import CaptureDelay

        super().__init__(parent, flags)
        if live:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setObjectName("snapToolbar")
        self._palette = palette
        self._label_font = chrome_font(self.font(), 12)
        self._live = live
        self._auto_mode = auto_mode if live else False
        self._window_picker = (
            (pointed.supported() if window_picker is None else window_picker)
            if live
            else False
        )
        self._mark_shortcuts = mark_shortcuts or {}
        self._snap_shortcut = snap_shortcut
        self._buttons, self._separators = _layout(
            live,
            QFontMetrics(self._label_font),
            self._mark_shortcuts,
            auto_mode=self._auto_mode,
            window_picker=self._window_picker,
            snap_shortcut=self._snap_shortcut,
        )
        self.setFixedSize(self._buttons[-1].rect.right() + 1 + PAD, BUTTON + 2 * PAD)
        self.capture_delay = CaptureDelay(self) if (live and self._auto_mode) else None
        if self.capture_delay is not None:
            self.capture_delay.move(self.button_rect("delay").topLeft())
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._tool = Tool.ARROW
        self._color = 0
        self._can_undo = False
        self._can_redo = False
        self._snap_enabled = False
        self._box_infill = False
        self._redact_style = RedactStyle.BLACKOUT
        self._keep_marks = False
        self._region_active = False
        self._window_active = False
        self._drop_enabled = True
        self._hover: _Button | None = None
        self._pressed: _Button | None = None
        self._signals = {
            "undo": self.undo_clicked,
            "redo": self.redo_clicked,
            "drop": self.drop_clicked,
            "keep": self.keep_clicked,
            "snap": self.snap_clicked,
            "infill": self.infill_clicked,
            "keep_marks": self.keep_marks_clicked,
            "clear": self.clear_clicked,
            "region": self.region_clicked,
            "window": self.window_clicked,
        }

    # ---- state ----

    def fit_to_width(self, width: int) -> None:
        buttons, separators = _layout(
            self._live,
            QFontMetrics(self._label_font),
            self._mark_shortcuts,
            auto_mode=self._auto_mode,
            window_picker=self._window_picker,
            snap_shortcut=self._snap_shortcut,
        )
        if buttons[-1].rect.right() + 1 + PAD > width:
            buttons, separators = _wrap(buttons, width)
        self._buttons, self._separators = buttons, separators
        self._hover = self._pressed = None
        self.setFixedSize(max(b.rect.right() for b in buttons) + 1 + PAD,
                          max(b.rect.bottom() for b in buttons) + 1 + PAD)
        if self.capture_delay is not None:
            self.capture_delay.move(self.button_rect("delay").topLeft())

    def set_state(self, tool: Tool | None, color: int, can_undo: bool, can_redo: bool) -> None:
        state = (tool, color, can_undo, can_redo)
        if state != (self._tool, self._color, self._can_undo, self._can_redo):
            self._tool, self._color, self._can_undo, self._can_redo = state
            self.update()

    def set_snap_enabled(self, enabled: bool) -> None:
        self._snap_enabled = enabled
        self.update()

    def set_box_infill(self, enabled: bool) -> None:
        self._box_infill = enabled
        self.update()

    def set_redact_style(self, style: RedactStyle | str) -> None:
        resolved = RedactStyle(style)
        if resolved != self._redact_style:
            self._redact_style = resolved
            self.update()

    def set_keep_marks(self, enabled: bool) -> None:
        self._keep_marks = enabled
        self.update()

    def set_region_active(self, active: bool) -> None:
        self._region_active = active
        self.update()

    def set_window_active(self, active: bool) -> None:
        self._window_active = active
        self.update()

    def set_drop_enabled(self, enabled: bool) -> None:
        """Whether × has anything to put down or cancel (the live toolbar only)."""
        if enabled != self._drop_enabled:
            self._drop_enabled = enabled
            if not enabled and self._hover is not None and self._hover.kind == "drop":
                self._hover = None
                self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()

    def button_rect(self, kind: str, value: str = "") -> QRect:
        """Where a control is, for tests and for anchoring popups; empty if unknown."""
        for button in self._buttons:
            if button.kind == kind and (not value or button.value == value):
                return QRect(button.rect)
        return QRect()

    def _enabled(self, button: _Button) -> bool:
        return {"undo": self._can_undo, "redo": self._can_redo,
                "infill": self._tool in (Tool.BOX, Tool.ELLIPSE),
                "redact_style": self._tool is Tool.REDACT,
                "color": self._tool is not Tool.REDACT,
                "drop": self._drop_enabled}.get(button.kind, True)

    def _button_at(self, pos: QPoint, *, enabled_only: bool = True) -> _Button | None:
        return next(
            (b for b in self._buttons if b.rect.contains(pos) and (not enabled_only or self._enabled(b))),
            None,
        )

    # ---- input ----

    def mouseMoveEvent(self, event) -> None:
        hover = self._button_at(event.position().toPoint())
        if hover is not self._hover:
            self._hover = hover
            shape = (
                Qt.CursorShape.PointingHandCursor
                if hover
                else Qt.CursorShape.ArrowCursor
            )
            self.setCursor(shape)
            self.update()
        event.accept()

    def leaveEvent(self, event) -> None:
        self._hover = None
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = self._button_at(event.position().toPoint())
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        pressed, self._pressed = self._pressed, None
        if pressed is not None and pressed is self._button_at(
            event.position().toPoint()
        ):
            self._activate(pressed)
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        # A quick second click (two undos) is still a click, not a double-click.
        self.mousePressEvent(event)

    def _activate(self, button: _Button) -> None:
        if button.kind == "tool":
            self.tool_chosen.emit(button.value)
        elif button.kind == "color":
            self.color_chosen.emit(int(button.value))
        elif button.kind == "redact_style":
            self.redact_style_chosen.emit(button.value)
        else:
            self._signals[button.kind].emit()

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            button = self._button_at(event.pos(), enabled_only=False)
            if button is None:
                QToolTip.hideText()
            else:
                if button.kind == "color" and self._tool is Tool.REDACT:
                    tip = "Redactions use Blackout, Blur, or Pixelate instead of a colour."
                elif button.kind == "redact_style" and self._tool is not Tool.REDACT:
                    tip = f"{button.label} · Select Redact (R) to switch redaction style."
                elif button.kind == "drop" and not self._drop_enabled:
                    tip = ("No tool is selected, so there is nothing to put down. "
                           "Cancel or Done on the walkthrough column ends the walkthrough.")
                else:
                    tip = button.tip
                QToolTip.showText(event.globalPos(), tip, self, button.rect)
            return True
        return super().event(event)

    # ---- painting ----

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_panel(painter, QRectF(self.rect()), RADIUS, self._palette, shadow=0)
        self._paint_separators(painter)
        self._paint_redact_track(painter)
        for button in self._buttons:
            self._paint_button(painter, button)
        painter.end()

    def _paint_redact_track(self, painter: QPainter) -> None:
        segments = [b for b in self._buttons if b.kind == "redact_style"]
        if not segments:
            return
        track = QRectF(
            segments[0].rect.left(),
            segments[0].rect.top(),
            segments[-1].rect.right() - segments[0].rect.left() + 1,
            segments[0].rect.height(),
        ).adjusted(0.5, 2.5, -0.5, -2.5)
        painter.save()
        if self._tool is not Tool.REDACT:
            painter.setOpacity(0.32)
        painter.setPen(QPen(self._palette.color("overlay-border"), 1.0))
        painter.setBrush(self._palette.color("overlay-rgb", 14))
        painter.drawRoundedRect(track, 8, 8)
        painter.restore()

    def _paint_separators(self, painter: QPainter) -> None:
        painter.setPen(QPen(self._palette.color("overlay-border"), 1))
        for x, top in self._separators:
            painter.drawLine(QPointF(x + 0.5, top + 8), QPointF(x + 0.5, top + BUTTON - 8))

    def _paint_button(self, painter: QPainter, button: _Button) -> None:
        if button.kind == "delay":
            return  # The delay chip paints itself and owns its preset picker.
        if button.kind == "color":
            painter.save()
            if not self._enabled(button):
                painter.setOpacity(0.32)
            self._paint_swatch(painter, button)
            painter.restore()
            return
        if button.kind == "redact_style":
            self._paint_redact_segment(painter, button)
            return
        rect = QRectF(button.rect).adjusted(2, 2, -2, -2)
        background, icon = self._button_colors(button)
        if background is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(background)
            painter.drawRoundedRect(rect, 8, 8)
        if button.label:
            self._paint_labeled_button(painter, button, rect, icon)
            return
        if self._live and button.kind == "keep":
            paint_walkthrough_icon(painter, "camera", rect.center(), ICON, icon)
            return
        inset = (rect.width() - ICON) / 2
        paint_icon(
            painter,
            button.value if button.kind == "tool" else button.kind,
            rect.adjusted(inset, inset, -inset, -inset),
            icon,
        )

    def _paint_redact_segment(self, painter: QPainter, button: _Button) -> None:
        enabled = self._enabled(button)
        selected = button.value == self._redact_style.value
        hovered = enabled and button is self._hover
        rect = QRectF(button.rect).adjusted(2.5, 4.5, -2.5, -4.5)
        painter.save()
        if not enabled:
            painter.setOpacity(0.32)
        if selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._palette.color("overlay-rgb", 36))
            painter.drawRoundedRect(rect, 6, 6)
        elif hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._palette.color("overlay-rgb", 20))
            painter.drawRoundedRect(rect, 6, 6)
        painter.setFont(self._label_font)
        if selected and enabled:
            ink = self._palette.color("accent")
        else:
            ink = QColor(self._palette.color("overlay-text"))
            if not selected and not hovered:
                ink.setAlphaF(0.78)
        painter.setPen(ink)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, button.label)
        painter.restore()

    def _paint_labeled_button(self, painter: QPainter, button: _Button, rect: QRectF,
                              icon: QColor) -> None:
        icon_rect = QRectF(rect.left() + LABEL_PAD, rect.center().y() - ICON / 2, ICON, ICON)
        if button.kind in ("keep_marks", "infill"):
            painter.setPen(QPen(icon, 1.3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(icon_rect.adjusted(3, 3, -3, -3), 3, 3)
            checked = self._keep_marks if button.kind == "keep_marks" else self._box_infill
            if checked:
                paint_icon(painter, "keep", icon_rect, icon)
        else:
            paint_icon(painter, button.kind, icon_rect, icon)
        painter.setFont(self._label_font)
        painter.setPen(icon if not self._enabled(button) else self._palette.color("overlay-text"))
        label_rect = QRectF(rect)
        label_rect.setLeft(icon_rect.right() + LABEL_GAP)
        painter.drawText(label_rect, Qt.AlignmentFlag.AlignVCenter, button.label)

    def _button_colors(self, button: _Button) -> tuple[QColor | None, QColor]:
        """The fill behind a button (None for none) and its icon colour."""
        text = self._palette.color("overlay-text")
        hovered = button is self._hover
        if button.kind == "keep":
            return self._palette.color("accent-hover" if hovered else "accent"), QColor(
                "#FFFFFF"
            )
        if not self._enabled(button):
            faded = QColor(text)
            faded.setAlphaF(0.32)
            return None, faded
        if ((button.kind == "snap" and self._snap_enabled)
                or (button.kind == "infill" and self._box_infill)
                or (button.kind == "keep_marks" and self._keep_marks)
                or (button.kind == "region" and self._region_active)
                or (button.kind == "window" and self._window_active)):
            return self._palette.color("overlay-rgb", 36), self._palette.color("accent")
        if button.kind == "tool" and button.value == self._tool:
            color = text if self._tool is Tool.REDACT else QColor(SWATCHES[self._color].color)
            tint = QColor(color)
            tint.setAlpha(46 if hovered else 34)
            return tint, color
        return (self._palette.color("overlay-rgb", 24) if hovered else None), text

    def _paint_swatch(self, painter: QPainter, button: _Button) -> None:
        center = QRectF(button.rect).center()
        color = QColor(SWATCHES[int(button.value)].color)
        selected = int(button.value) == self._color
        if selected or button is self._hover:
            ring = QColor(self._palette.color("overlay-text"))
            ring.setAlphaF(1.0 if selected else 0.35)
            painter.setPen(QPen(ring, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(center, 11.0, 11.0)
        painter.setPen(QPen(QColor(0, 0, 0, 60), 1.0))
        painter.setBrush(color)
        painter.drawEllipse(center, 8.0, 8.0)
