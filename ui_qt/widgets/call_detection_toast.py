"""Non-intrusive, focus-free desktop prompt for automatic call detection & auto-stop.

Sits in the corner of the screen without stealing keyboard focus (using
``WA_ShowWithoutActivating`` and ``WindowDoesNotAcceptFocus``), matching the
design language of ``WalkthroughReadyCard``. Given a parent, it sits in that
window's corner instead: a compositor-managed desktop (Wayland, Omarchy) places
top-level windows itself, so a toast there cannot choose the screen corner.
Supports four modes:

1. **Offer**: "<App> call detected" with Start Meeting Mode, Not now, and
   per-app Always record / Don't offer choices (auto-times out after 20 s).
2. **Auto-started notice**: "Recording <App> call" brief confirmation with a
   Stop recording escape hatch.
3. **Call-ended grace countdown**: "<App> call ended — Recording stops in 30 seconds" with
   Keep recording and Stop now actions.
4. **Meeting check-in**: a reminder that stays up until answered or withdrawn.

For timed modes a thin bar along the bottom drains over the time the
card has left; hovering an offer or notice holds it full until the pointer
leaves.
"""

from __future__ import annotations

import sys
from typing import Optional

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QCursor, QPainter
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from services.cleanup.format_utils import format_audio_duration
from services.system.desktop_session import use_omarchy_ui
from ui_qt.utils.icons import design_icon
from ui_qt.utils.palette import current_palette, token_color
from ui_qt.widgets.context_menu import context_menu

#: Gap between the visible card and the screen's work-area edge.
SCREEN_MARGIN = 18
#: Gap between the visible card and its window's edge when it sits inside one.
WINDOW_MARGIN = 12
#: Room left for the main window's footer buttons below an in-window card.
WINDOW_FOOTER = 52
OFFER_TIMEOUT_MS = 20_000
#: Time left after the pointer leaves an offer or notice it was holding open.
LINGER_MS = 5_000
AUTO_STARTED_NOTICE_MS = 6_000

#: Transparent room around the surface for its painted shadow.
SHADOW = 12
#: How far the shadow sits below the surface; the bottom margin grows by it.
SHADOW_DROP = 4
#: Matches ``QFrame#callDetectionSurface`` border-radius in theme.qss.
SURFACE_RADIUS = 14
#: Omarchy's stylesheet squares every surface (omarchy_theme.desktop_stylesheet).
OMARCHY_SURFACE_RADIUS = 2
SUBTITLE_MAX_WIDTH = 310
#: Narrowest the subtitle wraps to inside a small tiled window.
SUBTITLE_MIN_WIDTH = 140

ENTER_MS = 200
ENTER_RISE_PX = 10
EXIT_MS = 140


class _TimeoutBar(QWidget):
    """A thin track whose fill drains as the card's time runs out."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("callDetectionTimeoutBar")
        self.setFixedHeight(3)
        self._remaining = 1.0
        self._held = False
        self._anim = QVariantAnimation(self)
        self._anim.setEasingCurve(QEasingCurve.Type.Linear)
        self._anim.valueChanged.connect(self._on_value)

    @property
    def remaining(self) -> float:
        return self._remaining

    @property
    def held(self) -> bool:
        return self._held

    def run(self, duration_ms: int) -> None:
        """Drain from full to empty over ``duration_ms``."""
        self._anim.stop()
        self._held = False
        self._remaining = 1.0
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.setDuration(max(1, int(duration_ms)))
        self._anim.start()
        self.update()

    def hold(self) -> None:
        """Refill and freeze while the pointer keeps the card open."""
        self._anim.stop()
        self._held = True
        self._remaining = 1.0
        self.update()

    def stop(self) -> None:
        self._anim.stop()

    def _on_value(self, value) -> None:
        self._remaining = float(value)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        rect = QRectF(self.rect())
        radius = rect.height() / 2.0
        painter.setBrush(token_color("border"))
        painter.drawRoundedRect(rect, radius, radius)
        if self._remaining > 0.0:
            fill = QRectF(rect.left(), rect.top(), rect.width() * self._remaining, rect.height())
            # Held reads as "paused": the same fill, quieter.
            painter.setBrush(token_color("accent", 110 if self._held else 200))
            painter.drawRoundedRect(fill, radius, radius)
        painter.end()


class CallDetectionCard(QWidget):
    """Focus-free corner card for call detection offers and auto-stop countdowns.

    Args:
        parent: The window to sit inside. None makes it a screen-corner toast.
    """

    start_requested = pyqtSignal(object, int)          # (CallCandidate, offer_id)
    not_now_requested = pyqtSignal(int)                # (offer_id)
    always_record_requested = pyqtSignal(object, int)  # (CallCandidate, offer_id)
    dont_offer_requested = pyqtSignal(object, int)     # (CallCandidate, offer_id)
    offer_timed_out = pyqtSignal(int)                  # (offer_id)
    keep_recording_requested = pyqtSignal()
    stop_now_requested = pyqtSignal()
    check_in_answered = pyqtSignal(bool)  # True requests the normal End confirmation.

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("callDetectionCard")
        self._embedded = parent is not None
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        if self._embedded:
            parent.installEventFilter(self)
        else:
            self.setWindowTitle("Meeting Mode")
            self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setWindowFlags(
                Qt.WindowType.Tool
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            if sys.platform == "darwin":
                from ui_qt.snap import macos

                self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow, True)
                macos.make_nonactivating(self)
                macos.join_all_spaces(self)

        self._mode: str = "idle"
        self._candidate = None
        self._offer_id: Optional[int] = None
        self._grace_remaining_s: int = 0

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self._on_dismiss_timeout)

        self._countdown_timer = QTimer(self)
        self._countdown_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._countdown_timer.setInterval(1000)
        self._countdown_timer.timeout.connect(self._on_countdown_tick)

        self._build()

        # Fade at paint time instead of animating QWidget.windowOpacity:
        # on Windows, setting windowOpacity to 0 / animating it on a
        # WA_TranslucentBackground (WS_EX_LAYERED) window leaves Win32
        # hit-testing click-through so hovers and clicks pass straight through.
        self._fade: float = 1.0

        self._enter_pos = QPropertyAnimation(self, b"pos", self)
        self._enter_pos.setDuration(ENTER_MS)
        self._enter_pos.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._enter_fade = QVariantAnimation(self)
        self._enter_fade.setDuration(ENTER_MS)
        self._enter_fade.setStartValue(0.0)
        self._enter_fade.setEndValue(1.0)
        self._enter_fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._enter_fade.valueChanged.connect(self._set_fade)
        self._enter = QParallelAnimationGroup(self)
        self._enter.addAnimation(self._enter_pos)
        self._enter.addAnimation(self._enter_fade)
        self._enter.finished.connect(self._finish_enter)

        self._exit = QVariantAnimation(self)
        self._exit.setDuration(EXIT_MS)
        self._exit.setEndValue(0.0)
        self._exit.setEasingCurve(QEasingCurve.Type.InCubic)
        self._exit.valueChanged.connect(self._set_fade)
        self._exit.finished.connect(self._finish_exit)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def current_offer_id(self) -> Optional[int]:
        return self._offer_id

    @property
    def embedded(self) -> bool:
        """Whether the card sits inside a window rather than on the screen."""
        return self._embedded

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(
            SHADOW, SHADOW - SHADOW_DROP, SHADOW, SHADOW + SHADOW_DROP
        )

        surface = QFrame()
        surface.setObjectName("callDetectionSurface")
        self._surface = surface
        outer.addWidget(surface)

        root = QHBoxLayout(surface)
        self._surface_layout = root
        root.setContentsMargins(14, 12, 10, 12)
        root.setSpacing(10)

        icon_label = QLabel()
        icon_label.setObjectName("callDetectionIcon")
        icon_label.setPixmap(design_icon("microphone-blue.svg").pixmap(20, 20))
        self._icon_label = icon_label
        root.addWidget(icon_label, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(3)

        self.title_label = QLabel("")
        self.title_label.setObjectName("callDetectionTitle")
        col.addWidget(self.title_label)

        self.subtitle_label = QLabel("")
        self.subtitle_label.setObjectName("callDetectionSubtitle")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setMaximumWidth(SUBTITLE_MAX_WIDTH)
        col.addWidget(self.subtitle_label)

        # Action row for Offer mode
        self._offer_row_widget = QWidget()
        self._offer_row_widget.setObjectName("callDetectionActions")
        offer_row = QHBoxLayout(self._offer_row_widget)
        offer_row.setContentsMargins(0, 8, 0, 0)
        offer_row.setSpacing(6)

        self.start_btn = QToolButton()
        self.start_btn.setObjectName("callDetectionPrimaryBtn")
        self.start_btn.setText("Start Meeting Mode")
        self.start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.start_btn.clicked.connect(self._on_start_clicked)
        offer_row.addWidget(self.start_btn)

        self.not_now_btn = QToolButton()
        self.not_now_btn.setObjectName("callDetectionSecondaryBtn")
        self.not_now_btn.setText("Not now")
        self.not_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.not_now_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.not_now_btn.clicked.connect(self._on_not_now_clicked)
        offer_row.addWidget(self.not_now_btn)

        offer_row.addStretch(1)

        self.more_menu = context_menu(self)
        self.always_record_action = self.more_menu.addAction("Always record")
        self.always_record_action.triggered.connect(self._on_always_record_clicked)
        self.dont_offer_action = self.more_menu.addAction("Don't offer")
        self.dont_offer_action.triggered.connect(self._on_dont_offer_clicked)
        self.more_menu.aboutToShow.connect(self._hold_dismiss)
        self.more_menu.aboutToHide.connect(self._resume_linger)

        self.more_btn = QToolButton()
        self.more_btn.setObjectName("callDetectionMoreBtn")
        self.more_btn.setIcon(design_icon("dots-gray.svg"))
        self.more_btn.setIconSize(QSize(15, 15))
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.more_btn.setAccessibleName("More options")
        self.more_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_btn.setMenu(self.more_menu)
        offer_row.addWidget(self.more_btn)
        col.addWidget(self._offer_row_widget)

        # Shared by the call-ended countdown and the recording check-in.
        self._ended_row_widget = QWidget()
        self._ended_row_widget.setObjectName("callDetectionActions")
        ended_row = QHBoxLayout(self._ended_row_widget)
        ended_row.setContentsMargins(0, 8, 0, 0)
        ended_row.setSpacing(6)

        self.keep_recording_btn = QToolButton()
        self.keep_recording_btn.setObjectName("callDetectionPrimaryBtn")
        self.keep_recording_btn.setText("Keep recording")
        self.keep_recording_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.keep_recording_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.keep_recording_btn.clicked.connect(self._on_keep_recording_clicked)
        ended_row.addWidget(self.keep_recording_btn)

        self.stop_now_btn = QToolButton()
        self.stop_now_btn.setObjectName("callDetectionSecondaryBtn")
        self.stop_now_btn.setText("Stop now")
        self.stop_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_now_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_now_btn.clicked.connect(self._on_stop_now_clicked)
        ended_row.addWidget(self.stop_now_btn)

        ended_row.addStretch(1)
        col.addWidget(self._ended_row_widget)

        # Action row for the auto-started notice: a way out if this call
        # should not have been recorded.
        self._auto_row_widget = QWidget()
        self._auto_row_widget.setObjectName("callDetectionActions")
        auto_row = QHBoxLayout(self._auto_row_widget)
        auto_row.setContentsMargins(0, 8, 0, 0)
        auto_row.setSpacing(6)

        self.stop_recording_btn = QToolButton()
        self.stop_recording_btn.setObjectName("callDetectionSecondaryBtn")
        self.stop_recording_btn.setText("Stop recording")
        self.stop_recording_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_recording_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_recording_btn.clicked.connect(self._on_stop_now_clicked)
        auto_row.addWidget(self.stop_recording_btn)
        auto_row.addStretch(1)
        col.addWidget(self._auto_row_widget)

        col.addSpacing(9)
        self.timeout_bar = _TimeoutBar()
        col.addWidget(self.timeout_bar)

        root.addLayout(col, 1)

        close_btn = QToolButton()
        close_btn.setObjectName("callDetectionCloseBtn")
        close_btn.setIcon(design_icon("x-gray.svg"))
        close_btn.setIconSize(QSize(13, 13))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.setAccessibleName("Close")
        close_btn.clicked.connect(self._on_close_clicked)
        self._close_btn = close_btn
        root.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignTop)

    # ------------------------------------------------------------------
    # Presentation modes
    # ------------------------------------------------------------------

    def present_offer(
        self, candidate, offer_id: int, *, timeout_ms: int = OFFER_TIMEOUT_MS
    ) -> None:
        """Show the 'Ask each time' offer prompt for ``candidate``."""
        self._stop_timers()
        self._mode = "offer"
        self._candidate = candidate
        self._offer_id = offer_id

        self.title_label.setText(candidate.offer_title())
        self._set_subtitle(candidate.offer_subtitle())

        provider = candidate.provider()
        provider_label = provider.label if provider is not None else candidate.app_label()
        self.always_record_action.setText(f"Always record {provider_label}")
        self.always_record_action.setVisible(candidate.can_always_record())
        self.dont_offer_action.setText(f"Don't offer for {provider_label}")
        self.dont_offer_action.setVisible(provider is not None)
        self.more_btn.setVisible(provider is not None)

        self._show_row(self._offer_row_widget)
        self._show_in_corner()
        self._start_dismiss(max(1000, int(timeout_ms)))

    def withdraw_offer(self, offer_id: int) -> None:
        """Close the card if it is currently showing ``offer_id``."""
        if self._mode == "offer" and self._offer_id == offer_id:
            self._reset_and_hide()

    def present_auto_started(
        self, candidate, *, duration_ms: int = AUTO_STARTED_NOTICE_MS
    ) -> None:
        """Show a brief confirmation that Meeting Mode started automatically."""
        self._stop_timers()
        self._mode = "auto_started"
        self._candidate = candidate
        self._offer_id = None

        self.title_label.setText(f"Recording {candidate.app_label()} call")
        self._set_subtitle("Meeting Mode started automatically")
        self._show_row(self._auto_row_widget)
        self._show_in_corner()
        self._start_dismiss(max(1000, int(duration_ms)))

    def present_call_ended(self, app_label: str, grace_s: int = 30) -> None:
        """Show the auto-stop grace countdown for ``app_label``."""
        self._stop_timers()
        self._mode = "call_ended"
        self._candidate = None
        self._offer_id = None
        self._grace_remaining_s = max(1, int(grace_s))

        self.title_label.setText(f"{app_label} call ended")
        self._set_subtitle(self._countdown_text())
        self._show_row(self._ended_row_widget)
        self._show_in_corner()
        self._countdown_timer.start()
        # The runtime owns the grace period, so hovering never pauses it.
        self.timeout_bar.run(self._grace_remaining_s * 1000)

    def cancel_call_ended(self, reason: str = "") -> None:
        """Dismiss the countdown and retire any recording notice on stop."""
        if self._mode == "call_ended" or (reason == "stopped" and self._mode == "auto_started"):
            self._reset_and_hide()

    def present_check_in(self, seconds: int) -> None:
        """Leave the reminder visible without starting a countdown."""
        self._stop_timers()
        self._mode = "check_in"
        self.title_label.setText("Still in a meeting?")
        self.update_check_in_time(seconds)
        self._show_row(self._ended_row_widget)
        self._show_in_corner()

    def update_check_in_time(self, seconds: int) -> None:
        text = f"Recording for {format_audio_duration(seconds)}"
        if self.subtitle_label.text() != text:
            self._set_subtitle(text)

    def cancel_check_in(self) -> None:
        if self._mode == "check_in":
            self._reset_and_hide()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _stop_timers(self) -> None:
        self._dismiss_timer.stop()
        self._countdown_timer.stop()
        self.timeout_bar.stop()

    def _start_dismiss(self, ms: int) -> None:
        self._dismiss_timer.start(ms)
        self.timeout_bar.run(ms)

    def _hold_dismiss(self) -> None:
        self._dismiss_timer.stop()
        self.timeout_bar.hold()

    def _show_row(self, row: Optional[QWidget]) -> None:
        close_action = "Close and keep recording" if row is self._ended_row_widget else "Close"
        self._close_btn.setAccessibleName(close_action)
        self._close_btn.setToolTip(close_action)
        self.timeout_bar.setVisible(self._mode != "check_in")
        self.stop_now_btn.setText("End meeting" if self._mode == "check_in" else "Stop now")
        for widget in (self._offer_row_widget, self._ended_row_widget, self._auto_row_widget):
            widget.setVisible(widget is row)

    def _set_subtitle(self, text: str) -> None:
        """Set the subtitle and let it run to its natural width before wrapping.

        A word-wrapped QLabel's size hint guesses a narrow width, so short
        lines like "Meeting Mode started automatically" wrapped in a card
        with room to spare. Reserving the text's own width (up to the cap)
        keeps single lines whole and still wraps long ones at the cap.
        """
        self.subtitle_label.setText(text)
        self.subtitle_label.ensurePolished()
        natural = self.subtitle_label.fontMetrics().horizontalAdvance(text) + 2
        cap = self._subtitle_cap()
        self.subtitle_label.setMaximumWidth(cap)
        self.subtitle_label.setMinimumWidth(min(natural, cap))

    def _subtitle_cap(self) -> int:
        """Widest the subtitle runs: the design width, or what its window leaves."""
        if not self._embedded:
            return SUBTITLE_MAX_WIDTH
        margins = self._surface_layout.contentsMargins()
        around = (
            2 * SHADOW
            + margins.left()
            + margins.right()
            + 2 * self._surface_layout.spacing()
            + self._icon_label.sizeHint().width()
            + self._close_btn.sizeHint().width()
        )
        room = self.parentWidget().width() - around
        return max(SUBTITLE_MIN_WIDTH, min(SUBTITLE_MAX_WIDTH, room))

    def _reset_and_hide(self) -> None:
        self._stop_timers()
        self._mode = "idle"
        self._candidate = None
        self._offer_id = None
        self._animate_out()

    def _set_fade(self, value: float) -> None:
        fade = max(0.0, min(1.0, float(value)))
        self._fade = fade
        if fade >= 1.0:
            if self._surface.graphicsEffect() is not None:
                self._surface.setGraphicsEffect(None)
        else:
            effect = self._surface.graphicsEffect()
            if not isinstance(effect, QGraphicsOpacityEffect):
                effect = QGraphicsOpacityEffect(self._surface)
                self._surface.setGraphicsEffect(effect)
            effect.setOpacity(fade)
        self.update()

    def _finish_enter(self) -> None:
        self._set_fade(1.0)

    def _show_in_corner(self) -> None:
        # Hidden cards can still have the previous mode's surface size hint.
        self._surface_layout.activate()
        self.adjustSize()
        target = self._corner_pos()
        exiting = self._exit.state() == QVariantAnimation.State.Running
        self._exit.stop()
        if self.isVisible() and not exiting:
            # Switching modes on a card already on screen: just re-seat it.
            self._enter.stop()
            self._set_fade(1.0)
            if target is not None:
                self.move(target)
            self.raise_()
            return
        if target is None:
            self._enter.stop()
            self._set_fade(1.0)
            self.show()
            self.raise_()
            return
        self._enter.stop()
        start = target + QPoint(0, ENTER_RISE_PX)
        self._set_fade(0.0)
        self.move(start)
        self.show()
        self.raise_()
        self._enter_pos.setStartValue(start)
        self._enter_pos.setEndValue(target)
        self._enter.start()

    def _animate_out(self) -> None:
        self._enter.stop()
        if not self.isVisible():
            self._set_fade(1.0)
            return
        if self._exit.state() == QVariantAnimation.State.Running:
            return
        self._exit.setStartValue(self._fade)
        self._exit.setEndValue(0.0)
        self._exit.start()

    def _finish_exit(self) -> None:
        # A new presentation during the fade stops it before this runs.
        if self._mode == "idle":
            self.hide()
        self._set_fade(1.0)

    def _corner_pos(self) -> Optional[QPoint]:
        size = self.sizeHint()
        if self._embedded:
            area = self.parentWidget().rect()
            # Never past the top-left corner: a window smaller than the card
            # still shows its title and first button.
            return QPoint(
                max(0, area.right() - size.width() - WINDOW_MARGIN + SHADOW + 1),
                max(
                    0,
                    area.bottom()
                    - size.height()
                    - WINDOW_FOOTER
                    + SHADOW
                    + SHADOW_DROP
                    + 1,
                ),
            )
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        if screen is None:
            return None
        area = screen.availableGeometry()
        # The window carries transparent shadow room; the surface itself sits
        # SCREEN_MARGIN from the work-area edge.
        return QPoint(
            area.right() - size.width() - SCREEN_MARGIN + SHADOW + 1,
            area.bottom() - size.height() - SCREEN_MARGIN + SHADOW + SHADOW_DROP + 1,
        )

    def eventFilter(self, obj, event) -> bool:
        if (
            self._embedded
            and obj is self.parentWidget()
            and event.type() == QEvent.Type.Resize
            and self._mode != "idle"
            and self._enter.state() != QParallelAnimationGroup.State.Running
        ):
            self.move(self._corner_pos())
        return super().eventFilter(obj, event)

    def paintEvent(self, event) -> None:
        if self._fade <= 0.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        card = QRectF(self._surface.geometry())
        # Stepped soft shadow, lifted off dark call apps by a stronger base in
        # the dark theme. Same recipe as the walkthrough panel.
        strength = 12 if current_palette().is_dark else 7
        radius = OMARCHY_SURFACE_RADIUS if use_omarchy_ui() else SURFACE_RADIUS
        for i in range(SHADOW, 0, -2):
            alpha = int((strength * (1 - i / SHADOW) + 2) * self._fade)
            if alpha <= 0:
                continue
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(
                card.adjusted(-i, -i + SHADOW_DROP, i, i + SHADOW_DROP),
                radius + i,
                radius + i,
            )
        painter.end()

    def enterEvent(self, event) -> None:
        if self._mode in ("offer", "auto_started"):
            self._hold_dismiss()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if self._mode in ("offer", "auto_started") and not self.more_menu.isVisible():
            self._resume_linger()
        super().leaveEvent(event)

    def _resume_linger(self) -> None:
        if (
            self._mode in ("offer", "auto_started")
            and self.isVisible()
            and not self.underMouse()
        ):
            self._start_dismiss(LINGER_MS)

    def _on_dismiss_timeout(self) -> None:
        if self._mode == "offer" and self._offer_id is not None:
            oid = self._offer_id
            self._reset_and_hide()
            self.offer_timed_out.emit(oid)
            return
        self._reset_and_hide()

    def _countdown_text(self) -> str:
        unit = "second" if self._grace_remaining_s == 1 else "seconds"
        return f"Recording stops in {self._grace_remaining_s} {unit}"

    def _on_countdown_tick(self) -> None:
        if self._mode != "call_ended":
            self._countdown_timer.stop()
            return
        self._grace_remaining_s = max(0, self._grace_remaining_s - 1)
        if self._grace_remaining_s <= 0:
            # The watcher alone decides whether to stop. Never leave stale
            # actions on screen while waiting for its next audio poll.
            self._reset_and_hide()
            return
        self.subtitle_label.setText(self._countdown_text())

    def _on_start_clicked(self) -> None:
        candidate, oid = self._candidate, self._offer_id
        self._reset_and_hide()
        if candidate is not None and oid is not None:
            self.start_requested.emit(candidate, oid)

    def _on_not_now_clicked(self) -> None:
        oid = self._offer_id
        self._reset_and_hide()
        if oid is not None:
            self.not_now_requested.emit(oid)

    def _on_always_record_clicked(self) -> None:
        candidate, oid = self._candidate, self._offer_id
        self._reset_and_hide()
        if candidate is not None and oid is not None:
            self.always_record_requested.emit(candidate, oid)

    def _on_dont_offer_clicked(self) -> None:
        candidate, oid = self._candidate, self._offer_id
        self._reset_and_hide()
        if candidate is not None and oid is not None:
            self.dont_offer_requested.emit(candidate, oid)

    def _on_keep_recording_clicked(self) -> None:
        mode = self._mode
        if mode not in ("call_ended", "check_in"):
            return
        self._reset_and_hide()
        if mode == "check_in":
            self.check_in_answered.emit(False)
        else:
            self.keep_recording_requested.emit()

    def _on_stop_now_clicked(self) -> None:
        mode = self._mode
        if mode not in ("call_ended", "auto_started", "check_in"):
            return
        self._reset_and_hide()
        if mode == "check_in":
            self.check_in_answered.emit(True)
        else:
            self.stop_now_requested.emit()

    def _on_close_clicked(self) -> None:
        if self._mode == "offer":
            self._on_not_now_clicked()
        elif self._mode in ("call_ended", "check_in"):
            self._on_keep_recording_clicked()
        else:
            self._reset_and_hide()
