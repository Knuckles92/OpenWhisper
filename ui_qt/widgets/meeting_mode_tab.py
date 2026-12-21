"""Meeting Mode tab for the main window.

Two panes, as on the Walkthrough tab (``studio.py``). The left column is what
you set: Start Meeting, who takes notes (no one, OpenWhisper with the model it
will use, or an agent of your own; anyone but "no one" is AI insights on), and
an optional brief saying what the host wants out of the meeting (carried into
the engine so the agent works to it from the first checkpoint, and shown only
while AI insights are on and the next meeting is being set up).

The right side is a stage with one slot. With no meeting it says what Meeting
Mode does and offers the newest few to open; during one it is the on-air card
with the elapsed clock, Pause and End, while the column's top slot holds the
dashboard and guest-link actions; after capture ends it is the finalization
card, which reports running/completed/disabled/unavailable/failed AI outcomes
without blocking other tabs. The stage changing never resizes the window.
All user intent leaves through signals; state flows back in via
``set_meeting_state`` payload dicts (partial updates — absent keys leave the
current state untouched).
"""
import itertools
import logging
import math
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, QPointF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QPainter
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from meeting.platform import meeting_mode_supported, meeting_setup_available, meeting_unsupported_os_name
from meeting.content import fallback_meeting_title, meeting_insights_pill
from meeting.state.action_items import action_due_date
from meeting.time_utils import (
    UNKNOWN_DATE,
    format_meeting_duration,
    format_meeting_identity_meta,
    format_meeting_started_at,
)
from services.settings.types import BoolSetting
from services.settings import SettingsKey, settings_manager
from ui_qt.utils.icons import design_icon
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import repolish, set_style_property
from ui_qt.widgets.buttons import Button, DangerButton, SuccessButton
from ui_qt.widgets.cards import Card
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.studio import COLUMN_WIDTH, GAP, Stage, StudioSplit, scaled
from ui_qt.widgets.wrapped_label import WrappedLabel
from ui_qt.utils.font_scale import apply_scaled_font, current_ui_font_scale, scaled_font
from ui_qt.utils.markdown_render import PREVIEW_STYLE, render_markdown

logger = logging.getLogger(__name__)

# Sizes at 100% type; each grows with the font scale.
#: The stage: the width it asks for beside the column, and its height, which
#: holds the empty state with three recent meetings and sets the page's.
STAGE_WIDTH = 560
STAGE_HEIGHT = 540
#: Under the column's top edge: Start, or the two dashboard actions.
TOP_SLOT_HEIGHT = 48
#: The on-air card's compact Pause and End buttons.
ON_AIR_PAUSE_WIDTH = 96
ON_AIR_END_WIDTH = 84
#: Maximum trailing live transcript segments kept rendered in the Qt live view.
_MAX_LIVE_SEGMENTS = 400
#: How many meetings the empty stage offers to open.
RECENT_SHOWN = 3
#: Meetings still being captured are not history yet.
_LIVE_STATUSES = frozenset({"active", "paused", "ending"})


def read_recent_meetings(repository=None) -> List[Dict[str, Any]]:
    """The newest finished meetings kept on this computer, newest first."""
    if repository is None:
        from meeting.persist.repository import SqlMeetingRepository

        repository = SqlMeetingRepository()
    # A few spare rows, in case the newest are still being captured.
    rows = repository.list_past_meeting_summaries(limit=RECENT_SHOWN + 3, query="")
    finished = [
        dict(row) for row in rows
        if str(dict(row).get("status") or "").lower() not in _LIVE_STATUSES
    ]
    return finished[:RECENT_SHOWN]


class NoteTaker:
    """The Meeting tab's "Who takes notes?" choices.

    ``NONE`` is AI insights off. The other two have them on and differ in who
    writes: ``BUILTIN`` is the note taker chosen in Settings, ``OWN`` leaves
    that off so an agent the user runs writes the notes over MCP.
    """

    NONE = "none"
    BUILTIN = "builtin"
    OWN = "own"


def live_pulses_tile_state(
    settings: Optional[Dict[str, Any]] = None,
    *,
    cloud_enabled: bool = True,
) -> Tuple[str, str, str, str]:
    """Return ``(subtitle, dot_tone, value_tone, tooltip)`` for the Live Pulses tile."""
    try:
        from services.settings import (
            resolve_typesafe_enabled,
            resolve_typesafe_feature_enabled,
        )
        from services.ai.typesafe import key_present, route_from_settings

        if settings is None:
            settings = settings_manager.load_all_settings()
        if not (
            resolve_typesafe_enabled(settings)
            and resolve_typesafe_feature_enabled("highlights", settings)
        ):
            return (
                "Off",
                "muted",
                "muted",
                "Live highlight pulses are off. Click to configure in Settings → Fast judgments.",
            )
        route = route_from_settings(settings)
        label = "Jev" if route.profile is None else route.name
        if route.is_local:
            return (
                f"{label} on",
                "blue",
                "accent",
                f"Live highlight pulses run locally via {label}. Click to configure.",
            )
        if not key_present(route=route):
            return (
                "Add API key",
                "amber",
                "muted",
                f"Live highlight pulses ({label}) need an API key in Settings → Fast judgments.",
            )
        if cloud_enabled:
            return (
                f"{label} on",
                "blue",
                "accent",
                f"Live highlight pulses are active via {label}. Click to configure.",
            )
        return (
            f"{label} paused",
            "muted",
            "muted",
            f"Live highlight pulses ({label}) are paused while no one takes notes.",
        )
    except Exception:
        logger.debug("Could not resolve live pulses tile state", exc_info=True)
        return ("Off", "muted", "muted", "Configure live highlight pulses in Fast judgments.")


class _CapabilityTile(QPushButton):
    """Compact Control-Center tile used in the Meeting Mode 2x2 capability grid."""

    def __init__(
        self,
        title: str,
        value: str,
        icon_name: str,
        *,
        accent: str = "neutral",
        indicator: str = "dot",
        dot_tone: str = "muted",
        badge_text: str = "",
        object_name: str = "meetingCapabilityTile",
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setProperty("capabilityTile", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._title_text = title

        layout = QVBoxLayout(self)
        layout.setContentsMargins(11, 10, 11, 10)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        self.icon_badge = QLabel(self)
        self.icon_badge.setObjectName("meetingTileIconBadge")
        self.icon_badge.setProperty("accent", accent)
        self.icon_badge.setFixedSize(26, 26)
        self.icon_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_badge.setPixmap(design_icon(icon_name).pixmap(15, 15))
        self.icon_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top.addWidget(self.icon_badge)
        top.addStretch(1)

        self.status_dot: Optional[QFrame] = None
        self.badge_label: Optional[QLabel] = None
        if indicator == "dot":
            dot = QFrame(self)
            dot.setObjectName("meetingTileDot")
            dot.setProperty("tone", dot_tone)
            dot.setFixedSize(7, 7)
            dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.status_dot = dot
            top.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            badge = QLabel(badge_text, self)
            badge.setObjectName("meetingTileBadge")
            if badge_text == "›":
                badge.setProperty("chevron", True)
            badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.badge_label = badge
            top.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(1)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("meetingTileTitle")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_box.addWidget(self.title_label)

        self.value_label = ElidingLabel(value, parent=self)
        self.value_label.setObjectName("meetingTileValue")
        self.value_label.setProperty("tone", "default")
        self.value_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_box.addWidget(self.value_label)
        layout.addLayout(text_box)

        self._sync_accessible_name()

    def sizeHint(self) -> QSize:
        layout = self.layout()
        return layout.sizeHint() if layout is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        layout = self.layout()
        return layout.minimumSize() if layout is not None else super().minimumSizeHint()

    def set_value(self, text: str, *, tone: str = "default") -> None:
        self.value_label.setText(text)
        set_style_property(self.value_label, "tone", tone)
        self._sync_accessible_name()

    def set_dot_tone(self, tone: str) -> None:
        if self.status_dot is not None:
            set_style_property(self.status_dot, "tone", tone)

    def set_accent(self, accent: str) -> None:
        set_style_property(self.icon_badge, "accent", accent)

    def value_text(self) -> str:
        return self.value_label.text()

    def _sync_accessible_name(self) -> None:
        val = self.value_label.text().strip()
        self.setAccessibleName(f"{self._title_text}: {val}" if val else self._title_text)


class _LayoutButton(QPushButton):
    """QPushButton whose size hint comes from its child layout instead of text()."""

    def sizeHint(self) -> QSize:
        layout = self.layout()
        return layout.sizeHint() if layout is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        layout = self.layout()
        return layout.minimumSize() if layout is not None else super().minimumSizeHint()


class _ResultAction(_LayoutButton):
    """One full-width, keyboard-focusable action on a saved meeting."""

    def __init__(
        self, name: str, title: str, detail: str, icon: str, accent: str = "muted",
        *, external: bool = False,
    ):
        super().__init__()
        self.setObjectName(name)
        self.setProperty("meetingResultRow", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(5, 12, 5, 12)
        row.setSpacing(12)

        badge = QLabel(self)
        badge.setObjectName("meetingTileIconBadge")
        badge.setProperty("accent", accent)
        badge.setFixedSize(36, 36)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setPixmap(design_icon(icon).pixmap(19, 19))
        row.addWidget(badge)

        labels = QVBoxLayout()
        labels.setSpacing(2)
        self.title = QLabel(self)
        self.title.setObjectName("meetingResultRowTitle")
        self.detail = WrappedLabel("", self)
        self.detail.setObjectName("meetingResultRowDetail")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.set_title(title)
        self.set_detail(detail)
        labels.addWidget(self.title)
        labels.addWidget(self.detail)
        row.addLayout(labels, 1)

        mark = QLabel("›", self)
        mark.setObjectName("meetingResultRowMark")
        mark.setFixedWidth(16)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if external:
            mark.setPixmap(design_icon("external-link-gray.svg").pixmap(16, 16))
        row.addWidget(mark)
        for label in self.findChildren(QLabel):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_title(self, title: str) -> None:
        self.title.setText(title)
        self.setAccessibleName(title)

    def set_detail(self, detail: str) -> None:
        self.detail.setText(detail)
        self.setAccessibleDescription(detail)
        self.setToolTip(detail)


class _CardLink(_LayoutButton):
    """The action beside a note-taker card's name: a short text link.

    It is its own button, so clicking it acts without choosing the card.
    """

    def __init__(self, text: str, *, icon_name: str = "", chevron: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("meetingNoteTakerLink")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        if icon_name:
            icon = QLabel(self)
            icon.setPixmap(design_icon(icon_name).pixmap(13, 13))
            icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.value_label = ElidingLabel(text, parent=self)
        self.value_label.setObjectName("meetingNoteTakerLinkText")
        self.value_label.setProperty("tone", "default")
        self.value_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self.value_label, 1)
        if chevron:
            mark = QLabel("›", self)
            mark.setObjectName("meetingNoteTakerLinkText")
            mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row.addWidget(mark, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_value(self, text: str, *, tone: str = "default") -> None:
        self.value_label.setText(text)
        set_style_property(self.value_label, "tone", tone)

    def value_text(self) -> str:
        return self.value_label.text()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            # The words are child labels; their colour follows this button.
            for label in self.findChildren(QLabel):
                set_style_property(label, "off", not self.isEnabled())


class _NoteTakerCard(_LayoutButton):
    """One "Who takes notes?" choice: a radio mark, a name and what it does."""

    def __init__(self, title: str, description: str, parent=None):
        super().__init__(parent)
        self.setObjectName("meetingNoteTakerCard")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(title)
        self.setAccessibleDescription(description)
        row = QHBoxLayout(self)
        row.setContentsMargins(11, 7, 11, 7)
        row.setSpacing(10)

        self.mark = QFrame(self)
        self.mark.setObjectName("meetingNoteTakerMark")
        self.mark.setFixedSize(16, 16)
        self.mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignTop)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(1)
        self.title_row = QHBoxLayout()
        self.title_row.setContentsMargins(0, 0, 0, 0)
        self.title_row.setSpacing(10)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("meetingTileTitle")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.title_row.addWidget(self.title_label)
        self.title_row.addStretch(1)
        text_box.addLayout(self.title_row)
        self.description_row = QHBoxLayout()
        self.description_row.setContentsMargins(0, 0, 0, 0)
        self.description_row.setSpacing(10)
        self.description_label = ElidingLabel(description, parent=self)
        self.description_label.setObjectName("meetingTileValue")
        self.description_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        self.description_row.addWidget(self.description_label, 1)
        text_box.addLayout(self.description_row)
        row.addLayout(text_box, 1)

    def add_link(self, link: _CardLink) -> None:
        """Put an action at the right of the name; it gives way to the name."""
        link.setParent(self)
        self.title_row.takeAt(self.title_row.count() - 1)
        self.title_row.addWidget(link, 1, Qt.AlignmentFlag.AlignRight)

    def add_secondary_link(self, link: _CardLink) -> None:
        """Put a secondary status/toggle link at the right of the description row."""
        link.setParent(self)
        self.description_row.addWidget(link, 0, Qt.AlignmentFlag.AlignRight)

    def set_locked(self, locked: bool) -> None:
        """Show the card as one a running meeting cannot switch to."""
        if self.property("locked") == bool(locked):
            return
        set_style_property(self, "locked", bool(locked))
        # The labels' colours follow the card's property.
        repolish(self.title_label)
        repolish(self.description_label)

    def set_chosen(self, chosen: bool) -> None:
        """Show this card as the pick, without reporting a click."""
        self.blockSignals(True)
        self.setChecked(chosen)
        self.blockSignals(False)
        set_style_property(self.mark, "chosen", bool(chosen))


class _RecentRelay(QObject):
    """Carries a worker's recent meetings back to the UI thread: (token, meetings)."""

    loaded = pyqtSignal(int, object)


_relay_instance: Optional[_RecentRelay] = None
_tokens = itertools.count(1)


def _relay() -> _RecentRelay:
    # Made on first use, on the UI thread: a module-level QObject would live
    # on whichever thread imported this module.
    global _relay_instance
    if _relay_instance is None:
        _relay_instance = _RecentRelay()
    return _relay_instance


class LiveDot(QWidget):
    """The recording light. It breathes only while audio is being captured."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(22, 22)
        self._live = False
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    def set_live(self, live: bool) -> None:
        self._live = bool(live)
        self._sync()

    def _sync(self) -> None:
        if self._live and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync()

    def _tick(self) -> None:
        # One breath every two seconds.
        self._phase = (self._phase + 0.025) % 1.0
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        centre = QPointF(self.width() / 2, self.height() / 2)
        if self._live:
            swell = 0.5 - 0.5 * math.cos(self._phase * 2 * math.pi)
            painter.setBrush(token_color("danger", round(40 + 50 * (1 - swell))))
            radius = 7.0 + 4.0 * swell
            painter.drawEllipse(centre, radius, radius)
            painter.setBrush(token_color("danger"))
        else:
            painter.setBrush(token_color("text-muted"))
        painter.drawEllipse(centre, 5.0, 5.0)


class RecentMeetingRow(QFrame):
    """One meeting on the empty stage: click, Enter or Space opens it."""

    clicked = pyqtSignal(str)

    def __init__(self, meeting: Dict[str, Any]):
        super().__init__()
        self.meeting_id = str(meeting.get("id") or "")
        self.setObjectName("meetingRecent")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 8, 12, 8)
        row.setSpacing(12)
        words = QVBoxLayout()
        words.setSpacing(2)
        title = fallback_meeting_title(meeting)
        self.title_label = ElidingLabel(title)
        self.title_label.setObjectName("meetingTitle")
        words.addWidget(self.title_label)
        meta = " · ".join(part for part in (
            str(meeting.get("ref") or "").strip(),
            format_meeting_started_at(meeting.get("started_at")),
            format_meeting_duration(meeting),
        ) if part)
        meta_label = QLabel(meta)
        meta_label.setObjectName("meetingHint")
        words.addWidget(meta_label)
        row.addLayout(words, 1)
        pill = meeting_insights_pill(meeting)
        if pill:
            label, tone = pill
            self.pill = QLabel(label)
            self.pill.setObjectName("meetingRecentPill")
            self.pill.setProperty("tone", tone)
            row.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setAccessibleName(f"Open {title}. {meta}")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
                event.position().toPoint()):
            self.clicked.emit(self.meeting_id)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit(self.meeting_id)
            return
        super().keyPressEvent(event)


def _format_clock_mmss(seconds: Any) -> str:
    """Format a meeting-relative timestamp in seconds as MM:SS (or H:MM:SS)."""
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _plural(count: int, singular: str, plural: Optional[str] = None) -> str:
    """Return ``"1 segment"`` or ``"3 segments"``."""
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def meeting_audio_support_copy(platform: Optional[str] = None) -> tuple[str, str]:
    """Return accurate Meeting Mode capture copy for the current platform."""
    platform = platform or sys.platform
    subtitle = (
        "Capture microphone audio and, when supported, system audio. Follow "
        "the live transcript and notes right here, or switch to Share in browser "
        "so others can join with a link."
    )
    if platform.startswith("win"):
        hint = "System audio uses Windows WASAPI loopback when available."
    elif platform == "darwin" and meeting_mode_supported(platform):
        from meeting.platform import uses_coreaudio_tap

        if uses_coreaudio_tap(platform):
            hint = (
                "System audio uses macOS Core Audio Process Taps, which need "
                "System Audio Recording Only permission (no Screen Recording "
                "permission required). Without it, meetings capture microphone "
                "audio only."
            )
        else:
            hint = (
                "System audio uses macOS ScreenCaptureKit, which needs Screen "
                "Recording permission. Without it, meetings capture microphone "
                "audio only."
            )
    elif platform.startswith("linux"):
        from meeting.platform import linux_meeting_implementation_ready
        if linux_meeting_implementation_ready():
            hint = (
                "Meeting Mode on Linux is a preview. System audio comes "
                "through PulseAudio or PipeWire, or you can continue with "
                "the microphone only."
            )
        else:
            os_name = meeting_unsupported_os_name(platform)
            hint = (
                f"{os_name} on this architecture is not a supported Meeting Mode "
                "platform. Meetings here capture microphone audio only and are "
                "unsupported."
            )
    else:
        os_name = meeting_unsupported_os_name(platform)
        hint = (
            f"{os_name} is not a supported Meeting Mode platform. "
            "System-audio capture needs Windows or macOS 13+. Meetings here "
            "capture microphone audio only and are unsupported."
        )
    return subtitle, hint


def ai_insights_destination(
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Say which model AI insights would use and what leaves this computer.

    The switch is named for what it produces, so this line carries what the
    old "cloud" name implied, and stays true for a model on this PC.

    Args:
        settings: Settings mapping; loaded when omitted.

    Returns:
        ``(where, privacy)``, e.g. ``("OpenRouter · deepseek-v4.1-flash",
        "sends transcript text, never audio")`` or, for an installed agent,
        ``("Claude Code · Haiku", "your agent receives transcript text, never
        audio")``.
    """
    try:
        from services.settings import (
            MeetingAgentCore,
            resolve_meeting_agent_core,
            resolve_meeting_llm_model,
            resolve_meeting_llm_profile,
            resolve_typesafe_enabled,
        )

        if settings is None:
            settings = settings_manager.load_all_settings()
        core = resolve_meeting_agent_core(settings)
        if core == MeetingAgentCore.NONE:
            return (
                "Built-in notes off",
                "pulses and MCP agents only",
            )
        if core == MeetingAgentCore.EXTERNAL_MCP:
            return (
                "External MCP agent",
                "connected MCP agent receives transcript text, never audio",
            )
        if core in MeetingAgentCore.INSTALLED:
            return installed_agent_destination(core, settings)
        profile = resolve_meeting_llm_profile(settings)
        model = resolve_meeting_llm_model(settings)
        from services.ai.typesafe import route_is_local

        # Fast judgments elsewhere still receive excerpts under the same switch.
        judged_elsewhere = resolve_typesafe_enabled(settings) and not route_is_local(settings)
    except Exception:
        logger.warning("Could not resolve the meeting AI model", exc_info=True)
        profile = None
    if profile is None:
        return (
            "No AI model chosen",
            "pick one in Settings → Meeting Mode → Intelligence",
        )
    if profile.is_local:
        where = f"{profile.name} on this PC"
        # Fast judgments on Jev or a hosted model still receive excerpts, so
        # only claim the text stays here when they are off or local too.
        privacy = (
            "the model runs on this computer"
            if judged_elsewhere
            else "transcript text stays on this computer"
        )
    else:
        where = profile.name
        privacy = "sends transcript text, never audio"
    # OpenRouter ids carry the vendor ("deepseek/deepseek-v4.1-flash"); the
    # provider already names the route, so the short name reads better.
    short_model = (model or "").rsplit("/", 1)[-1]
    if short_model:
        where = f"{where} · {short_model}"
    return where, privacy


def installed_agent_destination(
    agent_id: str, settings: Dict[str, Any],
) -> Tuple[str, str]:
    """The AI insights line for a coding agent the user installed.

    Reads only the cached scan, so the idle tab never waits on the agent's
    command line. Before any scan it names the choice without a verdict.
    """
    from services.ai.installed_agents import AGENT_SPECS, cached_scan, describe_choice
    from services.settings import resolve_meeting_agent_model

    spec = AGENT_SPECS[agent_id]
    elsewhere = "choose another agent in Settings → Meeting Mode → Intelligence"
    scan = cached_scan()
    if scan is not None:
        agent = scan.get(agent_id)
        if agent is None:
            return f"{spec.name} not found", elsewhere
        if agent.problem:
            return f"{spec.name} needs an update", f"update it, or {elsewhere}"
        if agent.signed_in is False:
            return f"{spec.name} isn't signed in", f"sign in, or {elsewhere}"
    where = describe_choice(agent_id, resolve_meeting_agent_model(agent_id, settings))
    return where, "your agent receives transcript text, never audio"


def live_pulses_status_text(
    settings: Optional[Dict[str, Any]] = None,
    *,
    cloud_enabled: bool = True,
) -> str:
    """Short status line for Fast judgments live highlight pulses, or "" when off."""
    try:
        from services.settings import (
            resolve_typesafe_enabled,
            resolve_typesafe_feature_enabled,
        )
        from services.ai.typesafe import key_present, route_from_settings

        if settings is None:
            settings = settings_manager.load_all_settings()
        if not (
            resolve_typesafe_enabled(settings)
            and resolve_typesafe_feature_enabled("highlights", settings)
        ):
            return ""
        route = route_from_settings(settings)
        label = "Jev" if route.profile is None else route.name
        if route.is_local:
            return f"Live pulses · {label} on"
        if not key_present(route=route):
            return f"Live pulses · {label} (add API key in Fast judgments)"
        if cloud_enabled:
            return f"Live pulses · {label} on"
        return f"Live pulses · {label} ready (turn on AI insights)"
    except Exception:
        logger.debug("Could not resolve live pulses status", exc_info=True)
        return ""


def meeting_audio_platform_tone(platform: Optional[str] = None) -> str:
    """``"note"`` for Linux's preview line, ``"warning"`` for unsupported ones."""
    platform = platform or sys.platform
    if platform.startswith("linux"):
        from meeting.platform import linux_meeting_implementation_ready
        if linux_meeting_implementation_ready():
            return "note"
    return "warning"


def meeting_audio_shows_platform_warning(platform: Optional[str] = None) -> bool:
    """True when the idle platform sentence should stay visible as a warning."""
    platform = platform or sys.platform
    if platform.startswith("win"):
        return False
    if platform == "darwin" and meeting_mode_supported(platform):
        return False
    # Linux remains publicly unsupported until hardware attestation, so the
    # idle warning stays visible even when the implementation is ready.
    return True


def _saved_switch(setting: BoolSetting) -> bool:
    return setting.read(settings_manager.load_all_settings())


#: Identity fields a meeting-state payload may update, kept for the header.
_IDENTITY_KEYS = ("title", "display_title", "started_at", "ended_at", "paused_total_s")

_FINALIZATION_TITLES = {
    "running": "Finalizing Meeting",
    "completed": "Final Insights Ready",
    "disabled": "AI Insights Off",
    "unavailable": "Final Insights Unavailable",
    "failed": "Final Insights Incomplete",
}
_FINALIZATION_DEFAULTS = {
    "running": "Preparing final insights…",
    "completed": "Final insights are ready.",
    "disabled": "AI insights are off for this meeting.",
    "unavailable": "Final insights could not run.",
    "failed": "Final insights failed.",
}

#: Steps that may run again after they completed.
_OPTIONAL_RERUN_STEPS = frozenset({"redecode", "speaker_id", "polish", "consolidation"})


@dataclass
class _FinalizationView:
    """A finalization payload, read once for the card."""

    status: str
    message: str
    current_step: int
    total_steps: int
    step_details: str
    steps: List[Dict[str, Any]]
    content: Dict[str, Any]
    stats: Dict[str, Any]
    meeting_failed: bool
    empty_meeting: bool
    can_skip: bool = False

    def count(self, *keys: str) -> int:
        for source in (self.content, self.stats):
            for key in keys:
                value = source.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    return int(value)
        return 0

    @classmethod
    def read(cls, finalization: Dict[str, Any]) -> "_FinalizationView":
        status = str(finalization.get("status") or "")
        message = str(finalization.get("message") or "").strip()
        current_step = int(finalization.get("current_step") or 0)
        total_steps = int(finalization.get("total_steps") or 0)
        step_details = str(finalization.get("step_details") or "").strip()
        steps = list(finalization.get("steps") or [])
        content = dict(finalization.get("content_summary") or {})
        return cls(
            status=status,
            message=message,
            current_step=current_step,
            total_steps=total_steps,
            step_details=step_details,
            steps=steps,
            content=content,
            stats=finalization.get("summary_stats") or {},
            meeting_failed=str(content.get("meeting_status") or "") == "failed",
            empty_meeting=bool(content.get("is_empty", False)),
            can_skip=bool(finalization.get("can_skip", False)) and status == "running",
        )


def _finalization_heading(
    status: str, message: str, has_failed_steps: bool, empty_meeting: bool, meeting_failed: bool
) -> Tuple[str, str]:
    """The card's title and message."""
    if has_failed_steps and status == "completed":
        title = "Meeting Finished With Issues"
        default = "Some post-meeting steps failed. The recording was kept."
    else:
        title = _FINALIZATION_TITLES.get(status, "Final insights")
        default = _FINALIZATION_DEFAULTS.get(status, "")
    if meeting_failed and empty_meeting:
        title = "Meeting Failed"
    elif empty_meeting:
        title = "Empty Meeting"
    return title, message or default


def _step_icon(step_status) -> Tuple[str, str]:
    """A step's status glyph and its colour token."""
    if step_status == "completed":
        return "✓", "@success-text"
    if step_status == "running":
        return "●", "@accent"
    if step_status == "failed":
        return "✗", "@danger-text"
    if step_status == "skipped":
        return "–", "@text-muted"
    return "○", "@text-muted"


def _step_detail_text(step_status) -> str:
    if step_status == "running":
        return "In progress"
    if step_status == "completed":
        return "Done"
    if step_status == "failed":
        return "Failed"
    if step_status == "skipped":
        return "Skipped"
    return "Queued"


def _step_action_label(step_id: str, step_status, allow_actions: bool) -> str:
    """The label for the row's action button; empty when it offers none."""
    if not (allow_actions and step_id):
        return ""
    if step_status in {"failed", "skipped"}:
        return "Retry"
    if step_status == "completed" and step_id in _OPTIONAL_RERUN_STEPS:
        return "Run again"
    return ""


class _BriefEdit(QPlainTextEdit):
    """Brief field whose height is a count of text lines at the live font.

    The stylesheet supplies the font size, border, and padding only once the
    field is polished, and again whenever the UI type size changes, so a pixel
    height fixed in the constructor clips at a larger scale. Qt re-reads the
    size hint after each font or style change.
    """

    VISIBLE_LINES = 3

    def sizeHint(self) -> QSize:
        margins = self.contentsMargins()
        height = (
            self.VISIBLE_LINES * self.fontMetrics().lineSpacing()
            + 2 * round(self.document().documentMargin())
            + margins.top()
            + margins.bottom()
        )
        return QSize(super().sizeHint().width(), height)

    def minimumSizeHint(self) -> QSize:
        return QSize(super().minimumSizeHint().width(), self.sizeHint().height())


class MeetingModeTab(QWidget):
    """Full-page tab with Meeting Mode session controls."""

    start_requested = pyqtSignal(bool, str)  # cloud_enabled, meeting brief
    setup_requested = pyqtSignal()
    demo_requested = pyqtSignal(bool)  # cloud_enabled
    pause_requested = pyqtSignal()
    resume_requested = pyqtSignal()
    end_requested = pyqtSignal()
    recording_elapsed = pyqtSignal(int)  # Active recording seconds, excluding pauses.
    open_dashboard_requested = pyqtSignal()
    open_report_requested = pyqtSignal()
    edit_meeting_requested = pyqtSignal(str)
    copy_guest_link_requested = pyqtSignal()
    copy_transcript_requested = pyqtSignal(str)
    cloud_toggled = pyqtSignal(bool)
    #: Notes handed to the user's own agent (True) or back to the built-in
    #: note taker (False). Sent before ``cloud_toggled`` when both change.
    own_agent_toggled = pyqtSignal(bool)
    #: Open Settings → Meeting Mode → Intelligence (the built-in note taker).
    ai_settings_requested = pyqtSignal()
    #: Open Settings → Meeting Mode → Fast judgments (Live Pulses tile).
    fast_judgments_requested = pyqtSignal()
    retry_insights_requested = pyqtSignal()
    retry_speakers_requested = pyqtSignal()
    retry_step_requested = pyqtSignal(str)
    background_requested = pyqtSignal()
    skip_finalization_requested = pyqtSignal()
    defer_insights_requested = pyqtSignal()
    #: A recent meeting on the empty stage was opened: its id.
    past_meeting_requested = pyqtSignal(str)
    #: Toggle the optional local Web UI server / browser dashboard.
    web_ui_toggled = pyqtSignal(bool)
    #: Inline meeting title edited during a live meeting.
    live_title_changed = pyqtSignal(str)
    #: Timestamped personal note submitted from the Qt live workspace.
    live_note_submitted = pyqtSignal(str)
    live_snap_requested = pyqtSignal(str, int)
    #: Copy the running live meeting transcript to the clipboard.
    copy_live_transcript_requested = pyqtSignal()
    #: Open the native Qt reader for a saved meeting id.
    read_meeting_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("meetingModeTab")
        self.setAccessibleName("Meeting Mode")
        self.setAccessibleDescription(
            "Start, monitor, and finish a meeting, then open its browser dashboard."
        )

        self._active = False
        #: AI insights for the next (or running) meeting; off is "No one".
        self._ai_on = _saved_switch(SettingsKey.MEETING_CLOUD_LAST_ENABLED)
        #: The built-in note taker is off, so the user's own agent writes.
        self._own_agent = False
        self._background_available = False
        self._starting = False
        # Quick Record or a walkthrough holds the microphone.
        self._recording_active = False
        self._paused = False
        self._elapsed_base_s = 0.0
        self._running_since: Optional[float] = None
        self._finalization: Optional[Dict[str, Any]] = None
        self._identity: Dict[str, Any] = {}
        self._meeting_id: Optional[str] = None
        self._live_meeting_id: Optional[str] = None
        self._live_segments: List[Dict[str, Any]] = []
        self._speech_previews: Dict[str, Dict[str, Any]] = {}
        self._live_digest: Dict[str, Any] = {}
        self._live_title_text: str = ""
        self._has_dashboard = False
        self._can_rerun_speakers = False
        # Whether settings allow the OpenAI speaker pass: not offered hides
        # Re-run speakers, a reason disables it with that reason as the tip.
        self._speaker_rerun_offered = True
        self._speaker_rerun_reason = ""
        self._developer_mode = False
        self._built = False
        self._stage_state: Optional[str] = None
        #: What the finalization step rows were last built from.
        self._steps_shown: Optional[tuple] = None
        self._recent_token = 0
        _relay().loaded.connect(self._on_recent_loaded)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_elapsed)

        self._setup_ui()
        self.set_developer_mode(
            _saved_switch(SettingsKey.DEVELOPER_MODE)
        )
        self._apply_layout_state()

    @staticmethod
    def _keep_natural_height(widget: QWidget) -> None:
        """Stop a container from being compressed below its content height.

        The finalization boxes hold fixed-height rows, so the default shrinkable
        policy lets a short window squeeze them into overlapping text instead of
        reporting how much room they need.

        Args:
            widget: Container whose height should never drop below its hint.
        """
        widget.setSizePolicy(
            widget.sizePolicy().horizontalPolicy(),
            QSizePolicy.Policy.Minimum,
        )

    @staticmethod
    def _link_button(text: str, object_name: str, tooltip: str = "") -> QPushButton:
        """Build a flat text action.

        Args:
            text: Button label.
            object_name: QSS object name.
            tooltip: Optional hover text.

        Returns:
            A borderless button that reads as a link, not a filled control.
        """
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setProperty("meetingLink", True)
        button.setFlat(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if tooltip:
            button.setToolTip(tooltip)
        return button

    @staticmethod
    def _decision_button(
        text: str, object_name: str, tooltip: str = ""
    ) -> QPushButton:
        """Build a filled, initially hidden result action."""
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setProperty("meetingResultAction", True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if tooltip:
            button.setToolTip(tooltip)
        button.hide()
        return button

    def _setup_ui(self):
        """Build the control column and the stage beside it."""
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("meetingModeScrollArea")
        self.scroll_area.setAccessibleName("Meeting Mode controls")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll_area.setStyleSheet(
            "QScrollArea#meetingModeScrollArea { border: none; "
            "background: transparent; }"
        )
        content = QWidget()
        content.setObjectName("meetingModeContent")
        self.content_widget = content
        self.scroll_area.setWidget(content)
        main_layout.addWidget(self.scroll_area)
        page = QVBoxLayout(content)
        page.setContentsMargins(24, 6, 24, 16)
        page.setSpacing(8)

        self.transcription_warning = WrappedLabel("", break_long_words=True)
        self.transcription_warning.setObjectName("meetingTranscriptionWarning")
        self.transcription_warning.setTextFormat(Qt.TextFormat.PlainText)
        self.transcription_warning.setAccessibleName("Meeting transcription warning")
        self.transcription_warning.hide()
        page.addWidget(self.transcription_warning)

        self.stage = Stage("meetingStage", STAGE_WIDTH, STAGE_HEIGHT)
        self.split = StudioSplit(
            self._build_column(), self.stage, object_name="meetingStudio"
        )
        page.addWidget(self.split, 1)
        self.empty_pane = self.stage.add(self._build_empty_pane())
        self.live_pane = self.stage.add(self._build_live_pane())
        self.result_pane = self.stage.add(self._build_result_pane())
        self._built = True
        self._apply_sizes()

    @staticmethod
    def _plain(name: str = "meetingPlain") -> QWidget:
        widget = QWidget()
        widget.setObjectName(name)
        return widget

    @staticmethod
    def _pane() -> QFrame:
        pane = QFrame()
        pane.setObjectName("meetingStagePane")
        return pane

    @staticmethod
    def _text(text: str, name: str, *, wrap: bool = False) -> QLabel:
        label = WrappedLabel(text) if wrap else QLabel(text)
        label.setObjectName(name)
        if name == "meetingOverline":
            font = label.font()
            font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 108)
            label.setFont(font)
        return label

    def _section(self, body: QVBoxLayout, title: str) -> None:
        rule = QFrame()
        rule.setObjectName("meetingRule")
        rule.setFixedHeight(1)
        body.addSpacing(12)
        body.addWidget(rule)
        body.addSpacing(10)
        body.addWidget(self._text(title, "meetingOverline"))
        body.addSpacing(4)

    # ---- the control column ----

    def _build_column(self) -> QFrame:
        """The next meeting: Start, then what it will do, read top to bottom.

        The column is the same in every state but a live meeting, so Start
        is always found in one place. The stage beside it holds the meeting
        that is running or just ended.
        """
        column = self.column = QFrame()
        column.setObjectName("meetingColumn")
        body = QVBoxLayout(column)
        body.setContentsMargins(16, 16, 16, 12)
        body.setSpacing(0)

        # Header: Meeting Mode + Beta.
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 12)
        heading.setSpacing(8)
        heading.addWidget(self._text("Meeting Mode", "meetingColumnTitle"))
        self.beta_tag = QLabel("Beta")
        self.beta_tag.setObjectName("meetingColumnBetaTag")
        self.beta_tag.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.beta_tag.setAccessibleName("Meeting Mode is in beta")
        beta_notice = "Transcripts and insights may be inaccurate."
        self.beta_tag.setAccessibleDescription(beta_notice)
        self.beta_tag.setToolTip(beta_notice)
        heading.addWidget(self.beta_tag, 0, Qt.AlignmentFlag.AlignVCenter)
        heading.addStretch(1)
        body.addLayout(heading)

        # One slot holds Start, or the dashboard actions while a meeting
        # runs (Pause and End are on the stage), so the grid below stays put.
        self.top_slot = self._plain()
        slot = QVBoxLayout(self.top_slot)
        slot.setContentsMargins(0, 0, 0, 0)
        slot.setSpacing(8)

        self.idle_card = self._plain("meetingIdleCard")
        idle_layout = QVBoxLayout(self.idle_card)
        idle_layout.setContentsMargins(0, 0, 0, 0)
        idle_layout.setSpacing(8)
        self.start_button = SuccessButton("Start Meeting")
        self.start_button.setProperty("buttonId", "meetingStart")
        self.start_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.start_button.setAccessibleDescription(
            "Begin microphone and supported system-audio capture."
        )
        self.start_button.clicked.connect(self._on_start_clicked)
        idle_layout.addWidget(self.start_button)
        slot.addWidget(self.idle_card)

        self.live_actions = self._plain()
        live_layout = QHBoxLayout(self.live_actions)
        live_layout.setContentsMargins(0, 4, 0, 4)
        live_layout.setSpacing(8)
        self.live_copy_button = QPushButton("Copy transcript")
        self.live_copy_button.setObjectName("meetingLiveCopyButton")
        self.live_copy_button.setIcon(design_icon("copy-gray.svg"))
        self.live_copy_button.setIconSize(QSize(14, 14))
        self.live_copy_button.setAccessibleDescription(
            "Copy the running meeting transcript to the clipboard."
        )
        self.live_copy_button.clicked.connect(self.copy_live_transcript_requested)
        self._live_copy_timer = QTimer(self)
        self._live_copy_timer.setSingleShot(True)
        self._live_copy_timer.timeout.connect(
            lambda: self.live_copy_button.setText("Copy transcript")
        )
        self.dashboard_button = QPushButton("Open dashboard")
        self.dashboard_button.setObjectName("meetingDashboardButton")
        self.dashboard_button.setIcon(design_icon("external-link-gray.svg"))
        self.dashboard_button.setIconSize(QSize(14, 14))
        self.dashboard_button.setAccessibleDescription(
            "Open the live transcript and meeting insights in your web browser."
        )
        self.dashboard_button.clicked.connect(self.open_dashboard_requested)
        self.guest_link_button = QPushButton("Copy guest link")
        self.guest_link_button.setObjectName("meetingGuestLinkButton")
        self.guest_link_button.setIcon(design_icon("copy-gray.svg"))
        self.guest_link_button.setIconSize(QSize(14, 14))
        self.guest_link_button.setAccessibleDescription(
            "Copy the guest dashboard link to the clipboard."
        )
        self.guest_link_button.clicked.connect(self.copy_guest_link_requested)
        self._guest_copy_timer = QTimer(self)
        self._guest_copy_timer.setSingleShot(True)
        self._guest_copy_timer.timeout.connect(lambda: self.guest_link_button.setText("Copy guest link"))
        for button in (self.live_copy_button, self.dashboard_button, self.guest_link_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            button.setMinimumWidth(0)
            live_layout.addWidget(button, 1)
        slot.addWidget(self.live_actions)

        # Under Start while the last meeting is still on the stage: what
        # starting the next one does to it.
        self.slot_note = WrappedLabel("")
        self.slot_note.setObjectName("meetingColumnNote")
        slot.addWidget(self.slot_note)
        slot.addStretch(1)
        body.addWidget(self.top_slot)

        body.addSpacing(8)
        body.addWidget(self._build_web_ui_row())
        body.addWidget(self._build_ai_panel())
        body.addWidget(self._build_brief_panel())

        body.addStretch(1)
        self.background_notice = WrappedLabel("")
        self.background_notice.setObjectName("meetingColumnNote")
        self.background_notice.setAccessibleName("Background meeting processing")
        self.background_notice.hide()
        body.addWidget(self.background_notice)
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 10, 0, 0)
        foot.setSpacing(12)
        if meeting_setup_available():
            self.setup_link = self._link_button(
                "Meeting setup  →",
                "meetingSetupLink",
                "Check the microphone, system audio and speech model",
            )
            self.setup_link.setProperty("mutedLink", True)
            self.setup_link.clicked.connect(self.setup_requested.emit)
            foot.addWidget(self.setup_link)
        foot.addStretch(1)
        self.demo_button = self._link_button(
            "Demo",
            "meetingDemoButton",
            "Open the dashboard with a sample transcript to test cleanup and "
            "the final report without recording.",
        )
        self.demo_button.setProperty("mutedLink", True)
        self.demo_button.setAccessibleDescription(
            "Load a fake meeting and open its dashboard without recording audio."
        )
        self.demo_button.clicked.connect(self._on_demo_clicked)
        self.demo_button.hide()
        foot.addWidget(self.demo_button)
        body.addLayout(foot)
        return column

    def _build_web_ui_row(self) -> QFrame:
        """Build the segmented audience chooser ('Just me' vs 'Share in browser')."""
        row = self.web_ui_row = QFrame()
        row.setObjectName("meetingWebUiRow")
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QVBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        tray = self.web_ui_tray = QFrame(row)
        tray.setObjectName("meetingAudienceTray")
        tray.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        tray_layout = QHBoxLayout(tray)
        tray_layout.setContentsMargins(3, 3, 3, 3)
        tray_layout.setSpacing(3)

        solo_tip = (
            "Just me: keep this meeting private inside OpenWhisper with no "
            "browser tab or local server."
        )
        share_tip = (
            "Share in browser: launch the browser dashboard and guest link so "
            "others can follow without installing anything."
        )
        combined_tip = f"{solo_tip}\n{share_tip}"

        self.web_ui_solo_button = QPushButton("Just me", tray)
        self.web_ui_solo_button.setObjectName("meetingAudienceOption")
        self.web_ui_solo_button.setProperty("audience", "solo")
        self.web_ui_solo_button.setCheckable(True)
        self.web_ui_solo_button.setIcon(design_icon("user-gray.svg"))
        self.web_ui_solo_button.setIconSize(QSize(14, 14))
        self.web_ui_solo_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.web_ui_solo_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.web_ui_solo_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.web_ui_solo_button.setMinimumWidth(0)
        self.web_ui_solo_button.setAccessibleName("Just me")
        self.web_ui_solo_button.setAccessibleDescription(solo_tip)
        self.web_ui_solo_button.setToolTip(solo_tip)

        self.web_ui_share_button = QPushButton("Share in browser", tray)
        self.web_ui_share_button.setObjectName("meetingAudienceOption")
        self.web_ui_share_button.setProperty("audience", "share")
        self.web_ui_share_button.setCheckable(True)
        self.web_ui_share_button.setIcon(design_icon("users-blue.svg"))
        self.web_ui_share_button.setIconSize(QSize(14, 14))
        self.web_ui_share_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.web_ui_share_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.web_ui_share_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.web_ui_share_button.setMinimumWidth(0)
        self.web_ui_share_button.setAccessibleName("Share in browser")
        self.web_ui_share_button.setAccessibleDescription(share_tip)
        self.web_ui_share_button.setToolTip(share_tip)

        self._web_ui_group = QButtonGroup(self)
        self._web_ui_group.setExclusive(True)
        self._web_ui_group.addButton(self.web_ui_solo_button, 0)
        self._web_ui_group.addButton(self.web_ui_share_button, 1)

        tray_layout.addWidget(self.web_ui_solo_button, 1)
        tray_layout.addWidget(self.web_ui_share_button, 1)
        layout.addWidget(tray)

        self.web_ui_subtitle = WrappedLabel(
            "Private in this app — no browser tab or server.",
            row,
        )
        self.web_ui_subtitle.setObjectName("meetingWebUiSubtitle")
        layout.addWidget(self.web_ui_subtitle)

        row.setToolTip(combined_tip)
        self._set_web_ui_checked(
            _saved_switch(SettingsKey.MEETING_WEB_UI_ENABLED),
            emit=False,
        )
        self._web_ui_group.idToggled.connect(self._on_web_ui_group_toggled)
        return row

    def _set_web_ui_checked(self, enabled: bool, *, emit: bool = False) -> None:
        enabled = bool(enabled)
        target = self.web_ui_share_button if enabled else self.web_ui_solo_button
        if not emit:
            self._web_ui_group.blockSignals(True)
            self.web_ui_solo_button.blockSignals(True)
            self.web_ui_share_button.blockSignals(True)
        try:
            target.setChecked(True)
        finally:
            if not emit:
                self.web_ui_solo_button.blockSignals(False)
                self.web_ui_share_button.blockSignals(False)
                self._web_ui_group.blockSignals(False)
        self._sync_web_ui_subtitle()

    def _sync_web_ui_subtitle(self) -> None:
        if self.web_ui_share_button.isChecked():
            self.web_ui_subtitle.setText(
                "Opens a browser link — guests join with no install."
            )
        else:
            self.web_ui_subtitle.setText(
                "Private in this app — no browser tab or server."
            )
        self.web_ui_subtitle.updateGeometry()
        self.web_ui_row.updateGeometry()

    def _on_web_ui_group_toggled(self, button_id: int, checked: bool) -> None:
        if not checked:
            return
        self._on_web_ui_toggled(button_id == 1)

    def _on_web_ui_toggled(self, checked: bool) -> None:
        self._sync_web_ui_subtitle()
        if self._built:
            self._apply_layout_state()
        self.web_ui_toggled.emit(bool(checked))

    def _build_ai_panel(self) -> QWidget:
        """Build the Speech and Live Pulses tiles, then "Who takes notes?"."""
        panel = self.ai_panel = self._plain("meetingAiPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(0)

        grid_host = self.capability_grid_widget = self._plain("meetingCapabilityGrid")
        grid = QGridLayout(grid_host)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self.speech_tile = _CapabilityTile(
            "Speech",
            "On this PC",
            "microphone-blue.svg",
            accent="green",
            indicator="dot",
            dot_tone="green",
            object_name="meetingSpeechTile",
        )
        self.speech_tile.clicked.connect(self.setup_requested.emit)
        grid.addWidget(self.speech_tile, 0, 0)

        self.pulses_tile = _CapabilityTile(
            "Live Pulses",
            "Off",
            "bolt-green.svg",
            accent="muted",
            indicator="dot",
            dot_tone="muted",
            object_name="meetingPulsesTile",
        )
        self.pulses_tile.clicked.connect(self.fast_judgments_requested.emit)
        grid.addWidget(self.pulses_tile, 0, 1)

        layout.addWidget(grid_host)
        layout.addSpacing(12)
        layout.addWidget(self._build_note_taker_group())
        self._speech_detail_text = ""
        self._ai_destination_line = ""

        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self.refresh_ai_destination()
        return panel

    def _build_note_taker_group(self) -> QWidget:
        """Build "Who takes notes?": no one, OpenWhisper, or the user's own agent.

        One choice stands for what used to be three controls: the AI insights
        switch (anyone at all), the built-in note taker, and the prompt for an
        agent the user runs. Each card's action line is its own button, so the
        model can be changed or the prompt copied without changing the pick.
        """
        group = self.note_taker_group = self._plain("meetingNoteTakerGroup")
        group.setAccessibleName("Who takes notes?")
        group.setAccessibleDescription(
            "Chooses whether AI insights run for the meeting, and whether "
            "OpenWhisper or your own agent writes them. Transcript text is "
            "shared with the note taker; audio never is."
        )
        box = QVBoxLayout(group)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(5)
        self.note_taker_heading = self._text("Who takes notes?", "meetingNoteTakerHeading")
        box.addWidget(self.note_taker_heading)

        none_card = _NoteTakerCard("No one", "Recording and transcript only.")
        none_card.setToolTip(
            "AI insights off: the recording and transcript are kept,\n"
            "with no live notes and no final report."
        )
        builtin_card = _NoteTakerCard("OpenWhisper", "Live notes and a final report.")
        own_card = _NoteTakerCard("My own agent", "Claude Code, Codex or any MCP agent.")
        own_hint = (
            "An agent you run follows the meeting over MCP and posts the notes.\n"
            "OpenWhisper's own note taker stays off. Copy the prompt and paste\n"
            "it into your agent."
        )
        own_card.setToolTip(own_hint)
        own_card.setAccessibleDescription(own_hint.replace("\n", " "))

        self.ai_settings_button = _CardLink("", chevron=True)
        self.ai_settings_button.clicked.connect(self.ai_settings_requested.emit)
        builtin_card.add_link(self.ai_settings_button)

        self.agent_prompt_button = _CardLink("Copy prompt", icon_name="copy-gray.svg")
        agent_hint = (
            "Copy a prompt so your own MCP agent can monitor this meeting "
            "and push relevant notes to the dashboard."
        )
        self.agent_prompt_button.setAccessibleName("Copy prompt for your own agent")
        self.agent_prompt_button.setToolTip(agent_hint)
        self.agent_prompt_button.setAccessibleDescription(agent_hint)
        self.agent_prompt_button.clicked.connect(self._copy_or_setup_agent_prompt)
        self._agent_prompt_timer = QTimer(self)
        self._agent_prompt_timer.setSingleShot(True)
        self._agent_prompt_timer.timeout.connect(self._reset_agent_prompt_label)
        own_card.add_link(self.agent_prompt_button)

        self.agent_access_button = _CardLink("Allow writes")
        self.agent_access_button.setAccessibleName("Enable Act as Meeting Intelligence")
        self.agent_access_button.clicked.connect(self._toggle_agent_meeting_intelligence)
        own_card.add_secondary_link(self.agent_access_button)

        self.note_taker_cards: Dict[str, _NoteTakerCard] = {
            NoteTaker.NONE: none_card,
            NoteTaker.BUILTIN: builtin_card,
            NoteTaker.OWN: own_card,
        }
        none_card.clicked.connect(self._on_none_card_clicked)
        builtin_card.clicked.connect(self._on_builtin_card_clicked)
        own_card.clicked.connect(self._on_own_card_clicked)
        for card in self.note_taker_cards.values():
            box.addWidget(card)
        self._sync_note_taker()
        return group

    def _on_none_card_clicked(self) -> None:
        self.choose_note_taker(NoteTaker.NONE)

    def _on_builtin_card_clicked(self) -> None:
        self.choose_note_taker(NoteTaker.BUILTIN)

    def _on_own_card_clicked(self) -> None:
        self.choose_note_taker(NoteTaker.OWN)

    def _reset_agent_prompt_label(self) -> None:
        self.agent_prompt_button.set_value("Copy prompt", tone="default")

    @property
    def ai_insights_enabled(self) -> bool:
        """True when someone takes notes: AI insights are on for the meeting."""
        return self._ai_on

    @property
    def note_taker(self) -> str:
        """The ``NoteTaker`` choice the column shows."""
        if not self._ai_on:
            return NoteTaker.NONE
        return NoteTaker.OWN if self._own_agent else NoteTaker.BUILTIN

    def choose_note_taker(self, kind: str) -> None:
        """Act on a "Who takes notes?" pick.

        Who writes (OpenWhisper or the user's own agent) is fixed once a
        meeting starts, as its model is; whether anyone does can still change.
        Going back to OpenWhisper with no built-in note taker to go back to
        opens Settings to choose one instead.
        """
        if kind != NoteTaker.NONE:
            own = kind == NoteTaker.OWN
            if own != self._own_agent:
                from services.ai.meeting_agent_route import builtin_core_to_restore

                if not self._setting_up():
                    self._sync_note_taker()
                    return
                saved = settings_manager.load_all_settings()
                if not own and not builtin_core_to_restore(saved):
                    self._sync_note_taker()
                    self.ai_settings_requested.emit()
                    return
                self._own_agent = own
                self.own_agent_toggled.emit(own)
                # Whoever listens has saved the choice by now; show what holds.
                self.refresh_ai_destination()
                if self._own_agent != own:
                    self._sync_note_taker()
                    return
        self._set_ai_on(kind != NoteTaker.NONE)
        self._sync_note_taker()

    def _set_ai_on(self, enabled: bool) -> None:
        if enabled == self._ai_on:
            return
        self._ai_on = enabled
        if self._built:
            # Show or hide the brief first, so it has already changed by the
            # time turning AI insights on opens the consent dialog.
            self._apply_layout_state()
        self._refresh_pulses_status()
        self.cloud_toggled.emit(enabled)

    def _sync_note_taker(self) -> None:
        """Mark the chosen card, and the one a running meeting cannot switch to."""
        chosen = self.note_taker
        locked = None
        if not self._setting_up():
            locked = NoteTaker.BUILTIN if self._own_agent else NoteTaker.OWN
        for kind, card in self.note_taker_cards.items():
            card.set_chosen(kind == chosen)
            card.set_locked(kind == locked)

    def _copy_or_setup_agent_prompt(self) -> None:
        """Copy the short MCP meeting prompt directly, or enable MCP once first."""
        import socket

        from PyQt6.QtWidgets import QApplication

        from services.agent_mcp.runtime import runtime
        from services.agent_mcp.setup import meeting_notes_prompt
        from services.remote_asr.settings import load_client_pairing
        from ui_qt.dialogs.meeting_agent_setup import (
            MeetingAgentSetupDialog,
            mcp_meeting_ready,
        )

        saved = settings_manager.load_all_settings()
        machine_name = socket.gethostname()
        current_mid = self._live_meeting_id or self._meeting_id
        mi_enabled = SettingsKey.API_MEETING_INTELLIGENCE.read(saved) is True
        try:
            pairing = load_client_pairing()
        except Exception:
            pairing = None

        if mcp_meeting_ready(saved, runtime.status()) or (pairing is not None and mi_enabled):
            QApplication.clipboard().setText(
                meeting_notes_prompt(
                    machine_name=machine_name,
                    meeting_id=current_mid,
                )
            )
            self._flash_agent_prompt_copied()
            return

        dialog = MeetingAgentSetupDialog(
            self,
            machine_name=machine_name,
            meeting_id=current_mid,
        )
        try:
            if dialog.exec():
                self._flash_agent_prompt_copied()
        finally:
            dialog.deleteLater()
        self._refresh_own_agent_access()

    def _toggle_agent_meeting_intelligence(self) -> None:
        """Toggle Act as Meeting Intelligence directly from the Meeting Mode page."""
        import socket

        from services.agent_mcp.runtime import runtime
        from services.remote_asr.settings import load_client_pairing
        from ui_qt.dialogs.meeting_agent_setup import MeetingAgentSetupDialog

        saved = settings_manager.load_all_settings()
        mi_enabled = SettingsKey.API_MEETING_INTELLIGENCE.read(saved) is True
        mcp_running = getattr(runtime.status(), "state", "") == "running"
        try:
            pairing = load_client_pairing()
        except Exception:
            pairing = None

        if mi_enabled:
            settings_manager.save_setting(SettingsKey.API_MEETING_INTELLIGENCE, False)
            self._refresh_own_agent_access()
            return

        if mcp_running or pairing is not None:
            settings_manager.update_settings({
                SettingsKey.API_MEETING_INTELLIGENCE: True,
                SettingsKey.API_LIVE_EVENTS: True,
            })
            self._refresh_own_agent_access()
            return

        dialog = MeetingAgentSetupDialog(
            self,
            machine_name=socket.gethostname(),
            meeting_id=self._live_meeting_id or self._meeting_id,
        )
        try:
            if dialog.exec():
                self._flash_agent_prompt_copied()
        finally:
            dialog.deleteLater()
        self._refresh_own_agent_access()

    def _refresh_own_agent_access(self) -> None:
        """Reflect live MCP / Act as Meeting Intelligence readiness on the My own agent card."""
        if not hasattr(self, "agent_access_button"):
            return
        from services.agent_mcp.runtime import runtime
        from services.remote_asr.settings import load_client_pairing

        saved = settings_manager.load_all_settings()
        mi_enabled = SettingsKey.API_MEETING_INTELLIGENCE.read(saved) is True
        mcp_running = getattr(runtime.status(), "state", "") == "running"
        try:
            pairing = load_client_pairing()
        except Exception:
            pairing = None
        host_name = (getattr(pairing, "host_name", "") or "paired host") if pairing is not None else ""

        own_card = self.note_taker_cards[NoteTaker.OWN]
        if mi_enabled:
            self.agent_access_button.set_value("Writes on", tone="success")
            self.agent_access_button.setAccessibleName("Disable Act as Meeting Intelligence")
            if pairing is not None and mcp_running:
                desc = f"Ready · local MCP & {host_name}"
                tip = (
                    f"Act as Meeting Intelligence is ON for this computer's MCP and paired host "
                    f"{host_name}. Click to turn off."
                )
            elif pairing is not None:
                desc = f"Ready via {host_name} · local MCP off"
                tip = (
                    f"Act as Meeting Intelligence is ON for agents connected through {host_name}'s "
                    "MCP (make sure Act as Meeting Intelligence is also on there). Click to turn off."
                )
            elif mcp_running:
                desc = "MCP ready · agents can post notes"
                tip = (
                    "Act as Meeting Intelligence is ON. Connected MCP agents can follow this "
                    "meeting and post notes. Click to turn off."
                )
            else:
                desc = "Writes allowed · start MCP via Copy prompt"
                tip = (
                    "Act as Meeting Intelligence is ON, but MCP is stopped. Click Copy prompt to "
                    "start MCP, or click here to turn writes off."
                )
        else:
            self.agent_access_button.set_value("Allow writes", tone="default")
            self.agent_access_button.setAccessibleName("Enable Act as Meeting Intelligence")
            if pairing is not None:
                desc = f"Agent writes off · enable for {host_name} or local MCP"
                tip = (
                    f"Act as Meeting Intelligence is OFF on this computer. Click to allow agents "
                    f"(including via {host_name}'s MCP) to post notes to meetings here."
                )
            elif mcp_running:
                desc = "MCP running · agent writes off"
                tip = (
                    "MCP is running, but Act as Meeting Intelligence is OFF. Click to allow "
                    "connected agents to post notes to meetings."
                )
            else:
                desc = "Claude Code, Codex or any MCP agent."
                tip = (
                    "MCP is off. Click to enable MCP and Act as Meeting Intelligence so your own "
                    "agent can follow meetings and post notes."
                )
        own_card.description_label.setText(desc)
        self.agent_access_button.setToolTip(tip)
        self.agent_access_button.setAccessibleDescription(tip)

    def _flash_agent_prompt_copied(self) -> None:
        self.agent_prompt_button.set_value("Copied ✓", tone="success")
        self._agent_prompt_timer.start(2000)

    def _build_brief_panel(self) -> QWidget:
        """Build the collapsible meeting brief drawer.

        Shows while setting up with AI insights on; starts collapsed to keep
        the control column calm, and auto-expands whenever text is entered.
        """
        panel = self.brief_panel = self._plain("meetingBriefPanel")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 10, 0, 0)
        outer.setSpacing(0)

        drawer = QFrame(panel)
        drawer.setObjectName("meetingBriefDrawer")
        drawer_layout = QVBoxLayout(drawer)
        drawer_layout.setContentsMargins(0, 0, 0, 0)
        drawer_layout.setSpacing(0)

        self._brief_expanded = False
        self.brief_toggle = _LayoutButton(drawer)
        self.brief_toggle.setObjectName("meetingBriefToggle")
        self.brief_toggle.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.brief_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.brief_toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.brief_toggle.setAccessibleName("Toggle meeting brief")
        toggle_row = QHBoxLayout(self.brief_toggle)
        toggle_row.setContentsMargins(11, 8, 11, 8)
        toggle_row.setSpacing(8)
        self.brief_label = QLabel("+ Add meeting brief", self.brief_toggle)
        self.brief_label.setObjectName("meetingBriefToggleLabel")
        self.brief_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        toggle_row.addWidget(self.brief_label)
        toggle_row.addStretch(1)
        self.brief_optional = QLabel("Optional", self.brief_toggle)
        self.brief_optional.setObjectName("meetingBriefOptional")
        self.brief_optional.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        toggle_row.addWidget(self.brief_optional)
        self.brief_count = QLabel("", self.brief_toggle)
        self.brief_count.setObjectName("meetingBriefOptional")
        self.brief_count.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.brief_count.hide()
        toggle_row.addWidget(self.brief_count)
        self.brief_toggle.clicked.connect(self._toggle_brief_drawer)
        drawer_layout.addWidget(self.brief_toggle)

        self.brief_body = self._plain("meetingBriefBody")
        body_layout = QVBoxLayout(self.brief_body)
        body_layout.setContentsMargins(10, 0, 10, 10)
        body_layout.setSpacing(6)

        self.brief_input = _BriefEdit()
        self.brief_input.setObjectName("meetingBriefInput")
        self.brief_input.setPlaceholderText(
            "What do you want out of this meeting? e.g. “We decide the vendor "
            "today — capture who objected and why.”"
        )
        self.brief_input.setAccessibleName("Meeting brief")
        self.brief_input.setAccessibleDescription(
            "Optional. What you want out of this meeting's notes, including "
            "anything the AI note taker should watch for. It is read on every "
            "pass and can be edited from the browser dashboard when sharing."
        )
        self.brief_input.setTabChangesFocus(True)
        self.brief_input.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.brief_input.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.brief_label.setBuddy(self.brief_input)
        body_layout.addWidget(self.brief_input)

        self.brief_hint = WrappedLabel(
            "AI insights read this on every pass. You can also update it from the "
            "browser dashboard when sharing."
        )
        self.brief_hint.setObjectName("meetingBriefHint")
        body_layout.addWidget(self.brief_hint)
        self.brief_body.hide()
        drawer_layout.addWidget(self.brief_body)
        outer.addWidget(drawer)

        self.brief_input.textChanged.connect(self._update_brief_count)
        self._update_brief_count()
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        return panel

    def _toggle_brief_drawer(self) -> None:
        self._set_brief_expanded(not self._brief_expanded)
        if self._brief_expanded:
            self.brief_input.setFocus()

    def _set_brief_expanded(self, expanded: bool) -> None:
        self._brief_expanded = bool(expanded)
        self.brief_body.setVisible(self._brief_expanded)
        has_text = bool(self.brief_input.toPlainText().strip())
        self.brief_label.setText(
            "Meeting brief" if (self._brief_expanded or has_text) else "+ Add meeting brief"
        )
        self.brief_optional.setVisible(not self._brief_expanded and not has_text)
        self.brief_count.setVisible(self._brief_expanded or has_text)

    # ---- the stage ----

    def _build_empty_pane(self) -> QFrame:
        """No meeting on the stage: what Meeting Mode does, and the newest few."""
        pane = self._pane()
        outer = QHBoxLayout(pane)
        outer.setContentsMargins(28, 24, 28, 24)
        outer.addStretch(1)
        column = self._plain()
        column.setMaximumWidth(460)
        column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        body = QVBoxLayout(column)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addStretch(2)

        self.intro = self._plain("meetingIntro")
        intro_layout = QVBoxLayout(self.intro)
        intro_layout.setContentsMargins(0, 0, 0, 0)
        intro_layout.setSpacing(4)
        intro_layout.addWidget(self._text("No meeting running", "meetingHeading"))
        subtitle_copy, platform_copy = meeting_audio_support_copy()
        self.subtitle = WrappedLabel(subtitle_copy)
        self.subtitle.setObjectName("meetingHint")
        self.subtitle.setToolTip(platform_copy)
        intro_layout.addWidget(self.subtitle)
        self.platform_hint = WrappedLabel(platform_copy, self.intro)
        self.platform_hint.setObjectName("meetingModePlatformHint")
        self.platform_hint.setProperty("tone", meeting_audio_platform_tone())
        self.platform_hint.setAccessibleName("Meeting platform notice")
        self.platform_hint.setVisible(meeting_audio_shows_platform_warning())
        intro_layout.addSpacing(6)
        intro_layout.addWidget(self.platform_hint)
        body.addWidget(self.intro)
        body.addSpacing(22)

        for number, (title, text) in enumerate((
            ("Start and talk", "Press Start Meeting when the call begins."),
            ("Follow along", "Watch the live transcript and notes right here, or share them in your browser."),
            ("Find it later", "The transcript and audio stay in Past Meetings, "
                              "with a final report when AI insights are on."),
        ), 1):
            step = QHBoxLayout()
            step.setSpacing(12)
            badge = self._text(str(number), "meetingStep")
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            step.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
            words = QVBoxLayout()
            words.setSpacing(1)
            words.addWidget(self._text(title, "meetingTitle"))
            words.addWidget(self._text(text, "meetingHint", wrap=True))
            step.addLayout(words, 1)
            body.addLayout(step)
            body.addSpacing(14)

        self.recent_box = self._plain()
        recent = QVBoxLayout(self.recent_box)
        recent.setContentsMargins(0, 10, 0, 0)
        recent.setSpacing(4)
        rule = QFrame()
        rule.setObjectName("meetingRule")
        rule.setFixedHeight(1)
        recent.addWidget(rule)
        recent.addSpacing(12)
        recent.addWidget(self._text("RECENT", "meetingOverline"))
        recent.addSpacing(2)
        self._recent_layout = QVBoxLayout()
        self._recent_layout.setSpacing(2)
        recent.addLayout(self._recent_layout)
        self.recent_box.hide()
        body.addWidget(self.recent_box)
        body.addStretch(3)
        outer.addWidget(column, 4)
        outer.addStretch(1)
        self.recent_rows: List[RecentMeetingRow] = []
        return pane

    def _build_live_pane(self) -> QFrame:
        """A meeting on the stage: compact on-air header + standalone Qt live workspace."""
        pane = self._pane()
        outer = QVBoxLayout(pane)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        self.session_card = QFrame()
        self.session_card.setObjectName("meetingOnAir")
        self.session_card.setProperty("tone", "starting")
        self.session_card.setMaximumWidth(16777215)
        card = QVBoxLayout(self.session_card)
        card.setContentsMargins(16, 14, 16, 14)
        card.setSpacing(10)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)
        self.live_dot = LiveDot()
        header_row.addWidget(self.live_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_pill = QLabel("Meeting")
        self.status_pill.setObjectName("meetingStatusPill")
        self.status_pill.setProperty("tone", "starting")
        font = self.status_pill.font()
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 114)
        self.status_pill.setFont(font)
        self.status_pill.setAccessibleName("Meeting status: Meeting")
        header_row.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        self.capture_badge = QLabel("")
        self.capture_badge.setObjectName("meetingCaptureBadge")
        self.capture_badge.hide()
        header_row.addWidget(self.capture_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        header_row.addStretch(1)

        self.elapsed_label = QLabel("00:00")
        self.elapsed_label.setObjectName("meetingElapsedLabel")
        self.elapsed_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.elapsed_label.setAccessibleName("Meeting elapsed time: 00:00")
        header_row.addWidget(self.elapsed_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pause_button = Button("Pause")
        self.pause_button.setObjectName("meetingPauseButton")
        self.pause_button.setAccessibleDescription("Pause meeting capture.")
        self.pause_button.clicked.connect(self._on_pause_clicked)
        header_row.addWidget(self.pause_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.end_button = DangerButton("End")
        self.end_button.setObjectName("meetingEndButton")
        self.end_button.setAccessibleDescription(
            "Stop capture and begin post-meeting finalization."
        )
        self.end_button.clicked.connect(self.end_requested)
        header_row.addWidget(self.end_button, 0, Qt.AlignmentFlag.AlignVCenter)
        card.addLayout(header_row)

        self.live_title_input = QLineEdit()
        self.live_title_input.setObjectName("meetingLiveTitleInput")
        self.live_title_input.setPlaceholderText("Meeting title (optional)…")
        self.live_title_input.setAccessibleName("Meeting title")
        self.live_title_input.editingFinished.connect(self._on_live_title_finished)
        card.addWidget(self.live_title_input)

        outer.addWidget(self.session_card, 0)

        self.live_workspace = QFrame()
        self.live_workspace.setObjectName("meetingLiveWorkspace")
        self.live_workspace.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        ws_layout = QVBoxLayout(self.live_workspace)
        ws_layout.setContentsMargins(12, 10, 12, 10)
        ws_layout.setSpacing(8)

        ws_header = QHBoxLayout()
        ws_header.setContentsMargins(0, 0, 0, 0)
        ws_header.setSpacing(6)
        self.live_transcript_tab_button = QPushButton("Transcript")
        self.live_transcript_tab_button.setObjectName("meetingLiveTabButton")
        self.live_transcript_tab_button.setCheckable(True)
        self.live_transcript_tab_button.setChecked(True)
        self.live_transcript_tab_button.setCursor(Qt.CursorShape.PointingHandCursor)

        self.live_notes_tab_button = QPushButton("Notes && Insights")
        self.live_notes_tab_button.setObjectName("meetingLiveTabButton")
        self.live_notes_tab_button.setCheckable(True)
        self.live_notes_tab_button.setChecked(False)
        self.live_notes_tab_button.setCursor(Qt.CursorShape.PointingHandCursor)

        self._live_tab_group = QButtonGroup(self)
        self._live_tab_group.setExclusive(True)
        self._live_tab_group.addButton(self.live_transcript_tab_button, 0)
        self._live_tab_group.addButton(self.live_notes_tab_button, 1)
        self._live_tab_group.idClicked.connect(self._set_live_tab)

        ws_header.addWidget(self.live_transcript_tab_button)
        ws_header.addWidget(self.live_notes_tab_button)
        ws_header.addStretch(1)

        self.live_mode_badge = QLabel("Just me · In app")
        self.live_mode_badge.setObjectName("meetingLiveModeBadge")
        self.live_mode_badge.setProperty("tone", "light")
        ws_header.addWidget(self.live_mode_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        ws_layout.addLayout(ws_header)

        self.live_stack = QStackedWidget()
        self.live_stack.setObjectName("meetingLiveStack")

        # Page 0: Live Transcript
        self.live_transcript_page = self._plain("meetingLiveTranscriptPage")
        tx_layout = QVBoxLayout(self.live_transcript_page)
        tx_layout.setContentsMargins(0, 0, 0, 0)
        tx_layout.setSpacing(0)
        self.live_transcript_view = QTextBrowser()
        self.live_transcript_view.setObjectName("meetingLiveTranscriptView")
        self.live_transcript_view.setReadOnly(True)
        self.live_transcript_view.setOpenExternalLinks(False)
        self.live_transcript_view.setFrameShape(QFrame.Shape.NoFrame)
        self.live_transcript_view.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.live_transcript_view.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.live_transcript_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        tx_layout.addWidget(self.live_transcript_view, 1)
        self.live_stack.addWidget(self.live_transcript_page)

        # Page 1: Notes & Live Insights
        self.live_notes_page = self._plain("meetingLiveNotesPage")
        notes_layout = QVBoxLayout(self.live_notes_page)
        notes_layout.setContentsMargins(0, 0, 0, 0)
        notes_layout.setSpacing(8)
        self.live_insights_view = QTextBrowser()
        self.live_insights_view.setObjectName("meetingLiveInsightsView")
        self.live_insights_view.setReadOnly(True)
        self.live_insights_view.setOpenExternalLinks(False)
        self.live_insights_view.setFrameShape(QFrame.Shape.NoFrame)
        self.live_insights_view.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.live_insights_view.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.live_insights_view.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored
        )
        notes_layout.addWidget(self.live_insights_view, 1)

        note_bar = QHBoxLayout()
        note_bar.setContentsMargins(0, 0, 0, 0)
        note_bar.setSpacing(8)
        self.live_note_input = QLineEdit()
        self.live_note_input.setObjectName("meetingQuickNoteInput")
        self.live_note_input.setPlaceholderText(
            "Jot a timestamped note and press Enter…"
        )
        self.live_note_input.setAccessibleName("Add meeting note")
        self.live_note_input.returnPressed.connect(self._submit_live_note)
        note_bar.addWidget(self.live_note_input, 1)

        self.live_note_add_button = Button("Add")
        self.live_note_add_button.setObjectName("meetingQuickNoteButton")
        self.live_note_add_button.setAccessibleName("Add note")
        self.live_note_add_button.clicked.connect(self._submit_live_note)
        note_bar.addWidget(self.live_note_add_button, 0)
        notes_layout.addLayout(note_bar)
        self.live_stack.addWidget(self.live_notes_page)
        ws_layout.addWidget(self.live_stack, 1)

        # Both live pages can capture a slide without shrinking the quick note field.
        shots_bar = QHBoxLayout()
        self.live_snap_button = Button("Snap screenshot")
        self.live_snap_button.set_base_minimum_size(0, 32)
        self.live_snap_button.setAccessibleName("Take a meeting screenshot")
        self.live_snap_button.setToolTip(
            "Select and mark up a region. Screenshots stay with the recording, "
            "including its backups and any paired record storage. Hidden from guests."
        )
        self.live_snap_button.clicked.connect(self._request_snap)
        self.live_snap_button.setEnabled(False)
        shots_bar.addWidget(self.live_snap_button)
        self.live_shot_time = self._text("Saved with recording", "meetingHint", wrap=True)
        shots_bar.addWidget(self.live_shot_time, 1)
        self.live_shots_button = Button("View")
        self.live_shots_button.set_base_minimum_size(0, 32)
        self.live_shots_button.setAccessibleName("View meeting screenshots")
        self.live_shots_button.clicked.connect(self._view_shots)
        self.live_shots_button.hide()
        self._shots_folder = ""
        shots_bar.addWidget(self.live_shots_button)
        ws_layout.addLayout(shots_bar)
        outer.addWidget(self.live_workspace, 1)

        self.live_hint = self._text(
            "The wrap-up opens here when you end the meeting.", "meetingHint", wrap=True
        )
        self.live_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.live_hint.hide()
        outer.addWidget(self.live_hint)

        self._render_live_transcript()
        self._render_live_insights()
        return pane

    def _build_result_pane(self) -> QFrame:
        """The meeting that just ended: its wrap-up steps and what to do next."""
        pane = self._pane()
        outer = QVBoxLayout(pane)
        outer.setContentsMargins(0, 0, 0, 0)
        # Its own scrolling: a long checklist never grows the window.
        self.result_scroll = QScrollArea()
        self.result_scroll.setObjectName("meetingResultScroll")
        self.result_scroll.setWidgetResizable(True)
        self.result_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.result_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        host = self._plain("meetingResultHost")
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(20, 20, 20, 20)
        self._build_finalization_card()
        host_layout.addWidget(self.finalization_card)
        host_layout.addStretch(1)
        self.result_scroll.setWidget(host)
        outer.addWidget(self.result_scroll)
        return pane

    def _build_finalization_card(self) -> None:
        # Post-meeting finalization / result card
        self.finalization_card = Card()
        self.finalization_card.setObjectName("meetingFinalizationCard")
        self.finalization_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.finalization_card.setMinimumHeight(0)
        self._keep_natural_height(self.finalization_card)
        self.finalization_card.setProperty("finalizationTone", "neutral")

        self.identity_box = QWidget()
        self.identity_box.setObjectName("meetingFinalizationIdentity")
        identity_layout = QVBoxLayout(self.identity_box)
        identity_layout.setContentsMargins(0, 0, 0, 0)
        identity_layout.setSpacing(4)

        self.identity_title = WrappedLabel("", break_long_words=True)
        self.identity_title.setObjectName("meetingFinalizationIdentityTitle")
        apply_scaled_font(self.identity_title, 15, QFont.Weight.Bold)
        self.identity_title.setTextFormat(Qt.TextFormat.PlainText)
        identity_layout.addWidget(self.identity_title)

        self.identity_meta = WrappedLabel("")
        self.identity_meta.setObjectName("meetingFinalizationIdentityMeta")
        apply_scaled_font(self.identity_meta, 11)
        identity_layout.addWidget(self.identity_meta)
        self.finalization_card.layout.addWidget(self.identity_box)

        record_actions = QVBoxLayout()
        record_actions.setSpacing(0)
        self.finalization_report_button = _ResultAction(
            "meetingFinalizationReportButton", "Open report",
            "Read the report and transcript", "file-text-blue.svg", "blue",
            external=True,
        )
        self.finalization_report_button.clicked.connect(self.open_report_requested)
        record_actions.addWidget(self.finalization_report_button)
        self.finalization_copy_button = _ResultAction(
            "meetingFinalizationCopyButton", "Copy transcript",
            "Copy the full transcript to the clipboard", "copy-green.svg", "green",
        )
        self.finalization_copy_button.clicked.connect(self._copy_finalization_transcript)
        self.finalization_copy_button.hide()
        record_actions.addWidget(self.finalization_copy_button)
        self._transcript_copy_timer = QTimer(self)
        self._transcript_copy_timer.setSingleShot(True)
        self._transcript_copy_timer.timeout.connect(
            lambda: self.finalization_copy_button.set_title("Copy transcript")
        )
        self.finalization_edit_button = _ResultAction(
            "meetingFinalizationEditButton", "Edit meeting",
            "Change the title, notes or speakers", "pencil-gray.svg",
        )
        self.finalization_edit_button.clicked.connect(
            lambda: self.edit_meeting_requested.emit(self._meeting_id)
        )
        record_actions.addWidget(self.finalization_edit_button)
        self.finalization_retry_speakers_button = _ResultAction(
            "meetingFinalizationRetrySpeakersButton", "Re-run speakers",
            "Re-run speaker identification", "users-blue.svg", "blue",
        )
        self.finalization_retry_speakers_button.clicked.connect(
            self.retry_speakers_requested.emit
        )
        self.finalization_retry_speakers_button.hide()
        record_actions.addWidget(self.finalization_retry_speakers_button)
        self.finalization_card.layout.addLayout(record_actions)

        identity_divider = QFrame()
        identity_divider.setObjectName("meetingFinalizationDivider")
        identity_divider.setFrameShape(QFrame.Shape.HLine)
        identity_divider.setFixedHeight(1)
        record_actions.addWidget(identity_divider)

        # Header row with title and step badge
        fin_header_layout = QHBoxLayout()
        fin_header_layout.setContentsMargins(0, 0, 0, 0)
        fin_header_layout.setSpacing(8)

        self.finalization_title = WrappedLabel("Final insights")
        self.finalization_title.setObjectName("meetingFinalizationTitle")
        apply_scaled_font(self.finalization_title, 13, QFont.Weight.DemiBold)
        fin_header_layout.addWidget(self.finalization_title, 1)

        self.finalization_step_badge = QLabel("")
        self.finalization_step_badge.setObjectName("meetingFinalizationStepBadge")
        apply_scaled_font(self.finalization_step_badge, 10, QFont.Weight.DemiBold)
        self.finalization_step_badge.setMinimumHeight(20)
        self.finalization_step_badge.hide()
        fin_header_layout.addWidget(self.finalization_step_badge)

        self.finalization_retry_button = self._decision_button(
            "Retry failed steps",
            "meetingFinalizationRetryButton",
            "Run every failed post-meeting step again.",
        )
        self.finalization_retry_button.clicked.connect(self.retry_insights_requested)
        fin_header_layout.addWidget(self.finalization_retry_button)

        self.finalization_skip_button = self._decision_button(
            "Skip && finish now",
            "meetingFinalizationSkipButton",
            "Stop waiting for the external MCP agent and keep the current transcript and insights.",
        )
        self.finalization_skip_button.clicked.connect(self._on_skip_finalization_clicked)
        self.finalization_skip_button.hide()
        fin_header_layout.addWidget(self.finalization_skip_button)
        self.finalization_card.layout.addLayout(fin_header_layout)

        # Progress bar
        self.finalization_progress = QProgressBar()
        self.finalization_progress.setObjectName("meetingFinalizationProgress")
        self.finalization_progress.setTextVisible(False)
        self.finalization_progress.setAccessibleName("Meeting finalization progress")
        self.finalization_progress.setMaximumHeight(6)
        self.finalization_progress.hide()
        self.finalization_card.layout.addWidget(self.finalization_progress)

        # Active status / details highlight container
        self.finalization_active_box = QWidget()
        self.finalization_active_box.setObjectName("meetingFinalizationActiveBox")
        active_box_layout = QVBoxLayout(self.finalization_active_box)
        active_box_layout.setContentsMargins(10, 8, 10, 8)
        active_box_layout.setSpacing(4)

        self.finalization_message = WrappedLabel("", break_long_words=True)
        self.finalization_message.setObjectName("meetingFinalizationMessage")
        self.finalization_message.setAccessibleName("Meeting finalization status")
        self.finalization_message.setTextFormat(Qt.TextFormat.PlainText)
        active_box_layout.addWidget(self.finalization_message)

        self.finalization_detail = WrappedLabel("")
        self.finalization_detail.setObjectName("meetingFinalizationDetail")
        active_box_layout.addWidget(self.finalization_detail)
        self.finalization_card.layout.addWidget(self.finalization_active_box)

        # Multi-step pipeline / checklist container
        self.finalization_steps_widget = QWidget()
        self.finalization_steps_widget.setObjectName("meetingFinalizationStepsWidget")
        self.finalization_steps_layout = QVBoxLayout(self.finalization_steps_widget)
        # Matches the active box's inner padding so both inset the same amount
        # from the card. QSS padding does not inset a plain widget's layout.
        self.finalization_steps_layout.setContentsMargins(10, 8, 10, 8)
        self.finalization_steps_layout.setSpacing(6)
        self.finalization_steps_widget.hide()
        self._keep_natural_height(self.finalization_steps_widget)
        self.finalization_card.layout.addWidget(self.finalization_steps_widget)

        # Compact inline recap preview for completed / AI-off meetings.
        self.finalization_recap_box = QFrame()
        self.finalization_recap_box.setObjectName("meetingFinalizationRecap")
        recap_layout = QVBoxLayout(self.finalization_recap_box)
        recap_layout.setContentsMargins(10, 8, 10, 8)
        recap_layout.setSpacing(4)
        self.finalization_recap_text = WrappedLabel("", break_long_words=True)
        self.finalization_recap_text.setObjectName("meetingFinalizationRecapText")
        self.finalization_recap_text.setTextFormat(Qt.TextFormat.PlainText)
        recap_layout.addWidget(self.finalization_recap_text)
        self.finalization_recap_meta = WrappedLabel("")
        self.finalization_recap_meta.setObjectName("meetingFinalizationRecapMeta")
        self.finalization_recap_meta.setTextFormat(Qt.TextFormat.PlainText)
        self.finalization_recap_meta.hide()
        recap_layout.addWidget(self.finalization_recap_meta)
        self._keep_natural_height(self.finalization_recap_box)
        self.finalization_recap_box.hide()
        self.finalization_card.layout.addWidget(self.finalization_recap_box)

        # Secondary actions stay with the meeting record.
        self.finalization_footer = QWidget()
        self.finalization_footer.setObjectName("meetingFinalizationFooter")
        footer_layout = QVBoxLayout(self.finalization_footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(6)

        actions_layout = QHBoxLayout()
        actions_layout.setSpacing(7)
        self.insights_off_icon = QLabel()
        self.insights_off_icon.setObjectName("meetingResultOffIcon")
        self.insights_off_icon.setPixmap(design_icon("cloud-off-gray.svg").pixmap(15, 15))
        self.insights_off_label = QLabel("AI insights off")
        self.insights_off_label.setObjectName("meetingResultOffLabel")
        actions_layout.addWidget(self.insights_off_icon)
        actions_layout.addWidget(self.insights_off_label)
        actions_layout.addStretch()

        self.finalization_background_button = self._decision_button(
            "Continue in the background",
            "meetingFinalizationBackgroundButton",
            "Keep preparing this meeting in the background and return to "
            "Start Meeting. Results will be available in Past Meetings.",
        )
        self.finalization_background_button.clicked.connect(
            self.background_requested.emit
        )
        actions_layout.addWidget(self.finalization_background_button)

        self.finalization_keep_later_button = self._decision_button(
            "Keep for later",
            "meetingFinalizationKeepLaterButton",
            "Hide this card and return to idle. The meeting stays in Past "
            "Meetings until you open it again.",
        )
        self.finalization_keep_later_button.clicked.connect(
            self.defer_insights_requested.emit
        )
        actions_layout.addWidget(self.finalization_keep_later_button)

        self.finalization_done_button = self._decision_button(
            "Done",
            "meetingFinalizationDoneButton",
            "This meeting is already in Past Meetings. Hide this card and "
            "return to idle.",
        )
        self.finalization_done_button.clicked.connect(
            self.defer_insights_requested.emit
        )
        actions_layout.addWidget(self.finalization_done_button)
        footer_layout.addLayout(actions_layout)

        self.finalization_keep_hint = WrappedLabel("")
        self.finalization_keep_hint.setObjectName("meetingFinalizationKeepHint")
        self.finalization_keep_hint.hide()
        footer_layout.addWidget(self.finalization_keep_hint)
        self.finalization_card.layout.addWidget(self.finalization_footer)

    def _sync_brief_availability(self, *_args) -> None:
        """Show the brief only while AI insights are on.

        The brief exists to steer AI insights. Without them it would only
        label the meeting on the dashboard and in the export, so with the
        "No one" taking notes the panel is hidden and nothing typed there is
        sent. The text stays for when someone does again. It is a pre-meeting
        control: once a meeting starts, the dashboard owns the brief.
        """
        self.brief_panel.setVisible(self._ai_on and self._setting_up())

    def _setting_up(self) -> bool:
        """True while the column is setting up the next meeting.

        That is every state but a starting or live meeting: a result on the
        stage never takes the next meeting's controls away.
        """
        return not (self._active or self._starting)

    def _wrapping_up(self) -> bool:
        """True while the last meeting's post-meeting steps are running."""
        return (self._finalization or {}).get("status") == "running"

    def _refresh_pulses_status(self, *_args) -> None:
        """Keep the Live Pulses tile current with Fast judgments."""
        saved = settings_manager.load_all_settings()
        subtitle, dot_tone, value_tone, tip = live_pulses_tile_state(
            saved, cloud_enabled=self._ai_on,
        )
        self.pulses_tile.set_value(subtitle, tone=value_tone)
        self.pulses_tile.set_dot_tone(dot_tone)
        self.pulses_tile.set_accent("blue" if dot_tone == "blue" else "muted")
        self.pulses_tile.setToolTip(tip)
        self.pulses_tile.setAccessibleDescription(tip)

    def refresh_ai_destination(self) -> None:
        """Re-read Speech, Live Pulses, and Built-in Notes tiles from settings.

        A running meeting keeps the endpoint it started with, so the speech
        and notes tiles stay put until it ends rather than showing a later
        Settings change.
        """
        self._refresh_pulses_status()
        self._refresh_own_agent_access()
        if self._active:
            return
        from services.settings import resolve_meeting_speech
        from services.remote_asr.settings import load_client_pairing
        engine = resolve_meeting_speech()
        if engine.source == "remote":
            pairing = load_client_pairing()
            host = pairing.host_name if pairing else "Not paired"
            speech_short = f"Remote · {host}" if pairing else "Remote · unpaired"
            speech_detail = (
                f"Remote speech · microphone and system audio sent to "
                f"{pairing.host_name if pairing else 'a host (not paired yet)'}. "
                "Recordings saved here."
            )
            dot_tone = "green" if pairing else "amber"
        else:
            speech_short = "On this PC"
            speech_detail = f"{engine.note} Speech recognition runs on this computer.".strip()
            dot_tone = "green"
        self._speech_detail_text = speech_detail
        self.speech_tile.set_value(speech_short, tone="default")
        self.speech_tile.set_dot_tone(dot_tone)
        self.speech_tile.setToolTip(speech_detail)
        self.speech_tile.setAccessibleDescription(speech_detail)

        saved = settings_manager.load_all_settings()
        if not self._starting:
            web_ui_saved = SettingsKey.MEETING_WEB_UI_ENABLED.read(saved)
            if web_ui_saved != self.web_ui_enabled:
                self._set_web_ui_checked(web_ui_saved, emit=False)
                if self._built:
                    self._apply_layout_state()
        from services.ai.meeting_agent_route import builtin_core_to_restore, builtin_notes_off

        own = builtin_notes_off(SettingsKey.MEETING_AGENT_CORE.read(saved))
        if own != self._own_agent:
            self._own_agent = own
            self._sync_note_taker()
        if own:
            # The OpenWhisper card names what choosing it would bring back.
            restored = builtin_core_to_restore(saved)
            where, privacy = (
                ai_insights_destination({**saved, SettingsKey.MEETING_AGENT_CORE: restored})
                if restored else
                ("Choose a note taker", "none is set up yet")
            )
        else:
            where, privacy = ai_insights_destination(saved)
        line = f"{where} — {privacy}."
        if line == self._ai_destination_line and not self._starting:
            return
        self._ai_destination_line = line
        self.ai_settings_button.set_value(where)
        self.ai_settings_button.setAccessibleName(f"Built-in note taker: {where}")
        self.ai_settings_button.setToolTip(
            f"{line}\nClick to configure in Settings → Meeting Mode → Intelligence."
        )
        self.ai_settings_button.setAccessibleDescription(line)
        builtin_card = self.note_taker_cards[NoteTaker.BUILTIN]
        builtin_card.setToolTip(
            f"OpenWhisper writes live notes and a final report.\n{line}"
        )
        builtin_card.setAccessibleDescription(f"Live notes and a final report. {line}")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh_ai_destination()
        if self.stage_state == "empty":
            self._load_recent()

    def event(self, event) -> bool:
        # Coming back from Settings is how the model usually changes, and
        # Past Meetings can delete what the empty stage lists.
        if event.type() == QEvent.Type.WindowActivate:
            self.refresh_ai_destination()
            if self.stage_state == "empty" and self.isVisible():
                self._load_recent()
        return super().event(event)

    def _update_brief_count(self) -> None:
        from meeting.state.patches import MAX_INTENT_LEN

        count = len(self.brief_input.toPlainText().strip())
        self._brief_overflow = max(0, count - MAX_INTENT_LEN)
        self.brief_count.setText(f"{count:,} / {MAX_INTENT_LEN:,}")
        if count and not self._brief_expanded:
            self._set_brief_expanded(True)
        else:
            self.brief_label.setText(
                "Meeting brief" if (self._brief_expanded or count) else "+ Add meeting brief"
            )
            self.brief_optional.setVisible(not self._brief_expanded and not count)
            self.brief_count.setVisible(self._brief_expanded or bool(count))
        if hasattr(self, "brief_hint"):
            self.brief_hint.setText(
                f"Remove {self._brief_overflow:,} characters to start."
                if self._brief_overflow else
                "AI insights read this on every pass. You can change it from the dashboard."
            )
            if self._built:
                self._apply_layout_state()

    def meeting_brief(self) -> str:
        """The host's pre-meeting brief, trimmed and capped for the engine.

        Empty while AI insights are off: the field is hidden then, so text
        left in it must not reach the meeting.
        """
        if not self._ai_on:
            return ""
        # Imported here rather than at module scope so the validation layer
        # stays the single source of the cap without widening what the main
        # window loads at startup.
        from meeting.state.patches import MAX_INTENT_LEN

        return self.brief_input.toPlainText().strip()[:MAX_INTENT_LEN]

    def _on_start_clicked(self):
        """Emit the start request with the current cloud choice and brief.

        A last meeting that is still wrapping up is sent to the background
        first. A finished or incomplete one needs nothing here: the runtime
        files it in Past Meetings as part of starting.
        """
        if self._ai_on and self._brief_overflow:
            return
        if self._wrapping_up() and self._background_available:
            self.background_requested.emit()
        self.start_requested.emit(self._ai_on, self.meeting_brief())

    def _on_demo_clicked(self):
        """Emit the developer-mode demo meeting request."""
        self.demo_requested.emit(self._ai_on)

    def _on_pause_clicked(self):
        """Route the pause/resume button to the matching signal."""
        if self._paused:
            self.resume_requested.emit()
        else:
            self.pause_requested.emit()

    def set_developer_mode(self, enabled: bool) -> None:
        """Show or hide demo-meeting controls.

        Args:
            enabled: True when Settings → Advanced → Developer mode is on.
        """
        self._developer_mode = bool(enabled)
        self._apply_layout_state()

    def set_meeting_state(self, payload: Dict[str, Any]) -> None:
        """Apply a (possibly partial) meeting-state payload.

        Args:
            payload: Dict with any of ``active`` (bool), ``paused`` (bool),
                ``status`` (str), ``cloud_enabled`` (bool), ``elapsed_s``
                (float; resets the elapsed timer base) with ``elapsed_at``
                (monotonic time it was read), ``finalization``
                (``{status, message}`` or ``None`` to clear), and
                ``dashboard_available`` (bool).
        """
        if not isinstance(payload, dict):
            return

        self._apply_background(payload)
        self._apply_cloud_choice(payload)
        self._apply_web_ui_choice(payload)
        self._apply_speech_destination(payload.get("speech"))

        incoming_status = str(payload.get("status") or "")
        incoming_mid = (
            str(payload.get("meeting_id")) if payload.get("meeting_id") else None
        )
        starting_fresh = (
            incoming_status == "starting"
            or (
                payload.get("active") is True
                and not self._active
                and not self._starting
            )
            or (
                incoming_mid is not None
                and self._live_meeting_id is not None
                and incoming_mid != self._live_meeting_id
                and bool(payload.get("active", self._active))
            )
        )
        if starting_fresh:
            self._reset_live_views()
            self._live_meeting_id = None if incoming_status == "starting" else incoming_mid
        elif incoming_mid is not None and bool(payload.get("active", self._active)):
            self._live_meeting_id = incoming_mid

        if incoming_status == "ending" or payload.get("active") is False:
            self._live_meeting_id = None

        if "capture" in payload:
            self._apply_capture_status(payload.get("capture"))

        if "title" in payload and not self.live_title_input.hasFocus():
            title_text = str(payload.get("title") or "").strip()
            self._live_title_text = title_text
            self.live_title_input.blockSignals(True)
            self.live_title_input.setText(title_text)
            self.live_title_input.blockSignals(False)

        # Paused first: the elapsed value then anchors on the state it
        # describes, not the one being left.
        if "paused" in payload:
            self._set_paused(bool(payload["paused"]))

        if "elapsed_s" in payload:
            self._restart_elapsed(payload["elapsed_s"], payload.get("elapsed_at"))

        if "status" in payload:
            self._apply_status(str(payload["status"]), payload)

        if "dashboard_available" in payload:
            self._has_dashboard = bool(payload["dashboard_available"])

        meeting_changed = "meeting_id" in payload and incoming_mid != self._meeting_id
        if "meeting_id" in payload:
            if meeting_changed and self._transcript_copy_timer.isActive():
                self._transcript_copy_timer.stop()
                self.finalization_copy_button.set_title("Copy transcript")
            self._meeting_id = incoming_mid

        # The main window replays merged partial updates, including when
        # switching to another saved meeting after recording ends.
        if starting_fresh or meeting_changed or "transcription_warning" in payload:
            warning = payload.get("transcription_warning") or {}
            text = ""
            if self._meeting_id and warning.get("meeting_id") == self._meeting_id:
                text = str(warning.get("message") or "")
            if text != self.transcription_warning.text():
                self.transcription_warning.setText(text)
                self.transcription_warning.setVisible(bool(text))

        self._apply_identity(payload)

        if "finalization" in payload:
            self._set_finalization(payload.get("finalization"))

        if "active" in payload:
            self._set_active(bool(payload["active"]))
        else:
            self._apply_layout_state()

    def _apply_web_ui_choice(self, payload: Dict[str, Any]) -> None:
        if "web_ui_enabled" not in payload:
            return
        self._set_web_ui_checked(bool(payload["web_ui_enabled"]), emit=False)

    def _apply_capture_status(self, capture: Any) -> None:
        if not isinstance(capture, dict):
            self.capture_badge.setText("")
            self.capture_badge.hide()
            return
        mic = bool(capture.get("mic_available"))
        loopback = bool(capture.get("loopback_available"))
        if mic and loopback:
            text = "Mic + System audio"
        elif mic:
            text = "Mic only"
        elif loopback:
            text = "System audio"
        else:
            text = ""
        self.capture_badge.setText(text)
        self.capture_badge.setVisible(bool(text))

    # ---- standalone Qt live workspace ----

    def _set_live_tab(self, index: int) -> None:
        index = 1 if index == 1 else 0
        self.live_stack.setCurrentIndex(index)
        self.live_transcript_tab_button.setChecked(index == 0)
        self.live_notes_tab_button.setChecked(index == 1)

    def _on_live_title_finished(self) -> None:
        text = self.live_title_input.text().strip()
        if text != self._live_title_text:
            self._live_title_text = text
            self.live_title_changed.emit(text)

    def _request_snap(self) -> None:
        if self._active and not self._paused and self._live_meeting_id:
            self.live_snap_requested.emit(self._live_meeting_id, self.elapsed_seconds())

    def show_meeting_screenshot(self, meeting_id: str, folder: str, seconds: int) -> None:
        if self._live_meeting_id != meeting_id:
            return
        from meeting.persist.screenshots import list_screenshots, timestamp

        self._shots_folder = folder
        count = len(list_screenshots(folder))
        self.live_shot_time.setText(f"Saved at {timestamp(seconds)}")
        self.live_shots_button.setText(f"View ({count})")
        self.live_shots_button.setToolTip(f"View screenshots · Last captured at {timestamp(seconds)}")
        self.live_shots_button.show()

    def _view_shots(self) -> None:
        from ui_qt.dialogs.meeting_screenshots import MeetingScreenshots

        MeetingScreenshots(self._shots_folder, self).exec()

    def _submit_live_note(self) -> None:
        text = self.live_note_input.text().strip()
        if not text:
            return
        self.live_note_input.clear()
        self.live_note_submitted.emit(text)

    def _reset_live_views(self) -> None:
        self.live_shots_button.hide()
        self.live_shot_time.setText("Saved with recording")
        self._shots_folder = ""
        self._live_segments = []
        self._speech_previews = {}
        self._live_digest = {}
        self._live_title_text = ""
        self.live_title_input.blockSignals(True)
        self.live_title_input.clear()
        self.live_title_input.blockSignals(False)
        self.capture_badge.setText("")
        self.capture_badge.hide()
        self.live_notes_tab_button.setText("Notes && Insights")
        self._set_live_tab(0)
        self._render_live_transcript()
        self._render_live_insights()

    def append_live_segments(self, payload: Dict[str, Any]) -> None:
        """Append, update, or replace live transcript segments in the Qt view."""
        if not isinstance(payload, dict):
            return
        items = [
            dict(item)
            for item in (payload.get("items") or [])
            if isinstance(item, dict)
        ]
        if payload.get("replace"):
            self._live_segments = items
        else:
            index_by_id: Dict[str, int] = {}
            for idx, existing in enumerate(self._live_segments):
                seg_id = str(existing.get("id") or "")
                if seg_id:
                    index_by_id[seg_id] = idx
            for item in items:
                seg_id = str(item.get("id") or "")
                if seg_id and seg_id in index_by_id:
                    self._live_segments[index_by_id[seg_id]] = item
                else:
                    if seg_id:
                        index_by_id[seg_id] = len(self._live_segments)
                    self._live_segments.append(item)
        if len(self._live_segments) > _MAX_LIVE_SEGMENTS:
            self._live_segments = self._live_segments[-_MAX_LIVE_SEGMENTS:]
        self._render_live_transcript()

    def set_speech_preview(self, payload: Dict[str, Any]) -> None:
        """Show or clear an active non-final live speech preview line."""
        if not isinstance(payload, dict):
            return
        channel = str(payload.get("channel") or "mic")
        text = str(payload.get("text") or "").strip()
        if bool(payload.get("final")) or not text:
            self._speech_previews.pop(channel, None)
        else:
            self._speech_previews[channel] = {
                "channel": channel,
                "text": text,
                "start_s": payload.get("start_s"),
                "end_s": payload.get("end_s"),
            }
        self._render_live_transcript()

    def set_live_digest(self, payload: Dict[str, Any]) -> None:
        """Update the live notes & AI insights digest rendered on page 1."""
        if not isinstance(payload, dict):
            return
        self._live_digest = dict(payload)
        if "title" in payload and not self.live_title_input.hasFocus():
            title_text = str(payload.get("title") or "").strip()
            self._live_title_text = title_text
            self.live_title_input.blockSignals(True)
            self.live_title_input.setText(title_text)
            self.live_title_input.blockSignals(False)

        cards = payload.get("cards") if isinstance(payload.get("cards"), dict) else {}
        item_count = 0
        for key in ("user_notes", "action_items", "decisions", "key_points", "live_notes"):
            entries = cards.get(key)
            if isinstance(entries, list):
                item_count += sum(
                    1
                    for entry in entries
                    if isinstance(entry, dict)
                    and str(entry.get("text") or "").strip()
                    and not (key == "user_notes" and self._is_correction_note(entry))
                )
        self.live_notes_tab_button.setText(
            f"Notes && Insights ({item_count})" if item_count > 0 else "Notes && Insights"
        )
        if self._live_segments and "participants" in payload:
            self._render_live_transcript()
        self._render_live_insights()

    @staticmethod
    def _is_correction_note(item: Dict[str, Any]) -> bool:
        data = item.get("data")
        return isinstance(data, dict) and data.get("kind") in (
            "term_correction",
            "occurrence_correction",
        )

    def _participant_name_map(self) -> Dict[str, str]:
        raw = self._live_digest.get("participants")
        names: Dict[str, str] = {}
        if isinstance(raw, dict):
            for pid, info in raw.items():
                if isinstance(info, dict):
                    label = str(info.get("display_name") or info.get("name") or "").strip()
                else:
                    label = str(info or "").strip()
                if label:
                    names[str(pid)] = label
        elif isinstance(raw, list):
            for info in raw:
                if isinstance(info, dict):
                    pid = str(info.get("id") or "")
                    label = str(info.get("display_name") or info.get("name") or "").strip()
                    if pid and label:
                        names[pid] = label
        return names

    def _resolve_segment_speaker(
        self, segment: Dict[str, Any], participants: Dict[str, str]
    ) -> str:
        for key in ("speaker_name", "speaker_label", "speaker"):
            val = str(segment.get(key) or "").strip()
            if val:
                return val
        pid = str(segment.get("speaker_participant_id") or "")
        if pid and pid in participants:
            return participants[pid]
        channel = str(segment.get("channel") or "").lower()
        return "Me" if channel == "mic" else "Others"

    def _render_live_transcript(self) -> None:
        participants = self._participant_name_map()
        lines: List[str] = []
        for segment in self._live_segments:
            text = " ".join(str(segment.get("text") or "").split())
            if not text:
                continue
            clock = _format_clock_mmss(segment.get("start_s"))
            speaker = self._resolve_segment_speaker(segment, participants)
            lines.append(f"**{clock} · {speaker}** — {text}")

        for preview in sorted(
            self._speech_previews.values(),
            key=lambda item: float(item.get("start_s") or 0.0),
        ):
            text = " ".join(str(preview.get("text") or "").split())
            if not text:
                continue
            clock = _format_clock_mmss(preview.get("start_s"))
            lines.append(f"*{clock} · Speaking: {text}*")

        if lines:
            markdown = "\n\n".join(lines)
        else:
            markdown = "*Listening… live transcript lines will appear here as people speak.*"

        sb = self.live_transcript_view.verticalScrollBar()
        prev_val = sb.value()
        at_bottom = prev_val >= max(0, sb.maximum() - 24)
        render_markdown(
            self.live_transcript_view.document(),
            markdown,
            PREVIEW_STYLE.scaled(current_ui_font_scale()),
        )
        if at_bottom:
            sb.setValue(sb.maximum())
        else:
            sb.setValue(min(prev_val, sb.maximum()))

    def _render_live_insights(self) -> None:
        digest = self._live_digest if isinstance(self._live_digest, dict) else {}
        participants = self._participant_name_map()
        sections: List[str] = []

        raw_topic = digest.get("topic")
        if isinstance(raw_topic, dict):
            topic = str(raw_topic.get("current") or "").strip()
        else:
            topic = str(raw_topic or "").strip()
        if topic:
            sections.append(f"### Current Topic\n\n{topic}")

        summary = str(digest.get("rolling_summary") or "").strip()
        if summary:
            sections.append(f"### Summary\n\n{summary}")

        cards = digest.get("cards") if isinstance(digest.get("cards"), dict) else {}

        user_notes = [
            item for item in (cards.get("user_notes") or [])
            if isinstance(item, dict)
            and str(item.get("text") or "").strip()
            and not self._is_correction_note(item)
        ]
        if user_notes:
            note_lines: List[str] = []
            for item in user_notes:
                text = " ".join(str(item.get("text") or "").split())
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                start_s = data.get("start_s")
                if isinstance(start_s, (int, float)):
                    note_lines.append(f"- [{_format_clock_mmss(start_s)}] {text}")
                else:
                    note_lines.append(f"- {text}")
            sections.append("### Your Notes\n\n" + "\n".join(note_lines))

        action_items = [
            item for item in (cards.get("action_items") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if action_items:
            ai_lines: List[str] = []
            for item in action_items:
                text = " ".join(str(item.get("text") or "").split())
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                owner = str(data.get("owner") or "").strip()
                if not owner:
                    owner_id = str(data.get("owner_participant_id") or "")
                    owner = participants.get(owner_id, "")
                if due := action_due_date(data):
                    text += f" — Due: {due}"
                ai_lines.append(f"- **{owner}**: {text}" if owner else f"- {text}")
            sections.append("### Action Items\n\n" + "\n".join(ai_lines))

        decisions = [
            item for item in (cards.get("decisions") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if decisions:
            dec_lines = [
                f"- {' '.join(str(item.get('text') or '').split())}"
                for item in decisions
            ]
            sections.append("### Decisions\n\n" + "\n".join(dec_lines))

        key_points = [
            item for item in (cards.get("key_points") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if key_points:
            kp_lines = [
                f"- {' '.join(str(item.get('text') or '').split())}"
                for item in key_points
            ]
            sections.append("### Key Points\n\n" + "\n".join(kp_lines))

        live_notes = [
            item for item in (cards.get("live_notes") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if live_notes:
            ln_lines: List[str] = []
            for item in live_notes:
                text = " ".join(str(item.get("text") or "").split())
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                heading = str(data.get("heading") or "").strip()
                start_s = data.get("start_s")
                prefix = f"[{_format_clock_mmss(start_s)}] " if isinstance(start_s, (int, float)) else ""
                if heading:
                    ln_lines.append(f"- {prefix}**{heading}**: {text}")
                else:
                    ln_lines.append(f"- {prefix}{text}")
            sections.append("### Meeting Notes\n\n" + "\n".join(ln_lines))

        if sections:
            markdown = "\n\n".join(sections)
        else:
            markdown = (
                "*Your timestamped notes typed below — and live AI takeaways when "
                "AI insights are on — will appear here.*"
            )

        sb = self.live_insights_view.verticalScrollBar()
        prev_val = sb.value()
        render_markdown(
            self.live_insights_view.document(),
            markdown,
            PREVIEW_STYLE.scaled(current_ui_font_scale()),
        )
        sb.setValue(min(prev_val, sb.maximum()))

    def _apply_background(self, payload: Dict[str, Any]) -> None:
        if "background_available" in payload:
            self._background_available = bool(payload["background_available"])
        if "background_message" in payload:
            message = str(payload["background_message"] or "")
            self.background_notice.setText(message)
            self.background_notice.setVisible(bool(message))

    def _apply_cloud_choice(self, payload: Dict[str, Any]) -> None:
        if "cloud_enabled" not in payload:
            return
        # The runtime's word on AI insights (for instance after a declined
        # consent dialog): shown without reporting a new choice back.
        self._ai_on = bool(payload["cloud_enabled"])
        self._sync_note_taker()
        self._sync_brief_availability()
        self._refresh_pulses_status()

    def _apply_speech_destination(self, speech) -> None:
        """Say where remote meeting speech goes; local speech keeps the default copy."""
        if not (isinstance(speech, dict) and speech.get("source") == "remote"):
            return
        host = str(speech.get("host") or "")
        if speech.get("connected"):
            state = "Audio sent to this host; recordings saved here."
            short = f"Remote · {host}" if host else "Remote host"
            dot_tone = "green"
        else:
            state = str(speech.get("message") or "Reconnecting…")
            short = "Reconnecting…"
            dot_tone = "amber"
        detail = f"Remote speech · {host} · {speech.get('model', '')}. " + state
        self._speech_detail_text = detail
        self.speech_tile.set_value(short, tone="default" if dot_tone == "green" else "muted")
        self.speech_tile.set_dot_tone(dot_tone)
        self.speech_tile.setToolTip(detail)
        self.speech_tile.setAccessibleDescription(detail)

    def _restart_elapsed(self, elapsed_s, elapsed_at=None) -> None:
        """Set the clock to the runtime's meeting time.

        Args:
            elapsed_s: Meeting seconds, pauses excluded.
            elapsed_at: ``time.monotonic()`` when ``elapsed_s`` was read; None
                means now. Anchoring there lets the main window replay a
                retained payload later without rewinding the clock.
        """
        try:
            self._elapsed_base_s = float(elapsed_s)
        except (TypeError, ValueError):
            self._elapsed_base_s = 0.0
        if self._paused:
            # A paused meeting's clock stays where the runtime put it.
            self._running_since = None
        elif isinstance(elapsed_at, (int, float)):
            self._running_since = float(elapsed_at)
        else:
            self._running_since = time.monotonic()
        self._refresh_elapsed()

    def _apply_status(self, status: str, payload: Dict[str, Any]) -> None:
        # Engine status may arrive before the runtime confirms startup.
        # Keep the session card visible and controls disabled until then.
        self._starting = status == "starting" or (
            self._starting
            and status in {"active", "paused"}
            and not payload.get("active", self._active)
        )
        self.set_status_text("Starting" if self._starting else status.capitalize())
        # A new meeting start clears any previous finalization result.
        if status == "starting":
            self._background_available = False
            self._finalization = None
            self._identity = {}
            # The engine snapshots its endpoint now; show that one.
            self.refresh_ai_destination()

    def _apply_identity(self, payload: Dict[str, Any]) -> None:
        for key in _IDENTITY_KEYS:
            if key in payload:
                self._identity[key] = payload.get(key)

    def set_recording_active(self, active: bool) -> None:
        """Keep past meetings available while another mode is recording."""
        self._recording_active = bool(active)
        self._apply_layout_state()

    def set_status_text(self, text: str) -> None:
        """Update the status pill label.

        Args:
            text: Short status string (e.g. "Active", "Paused", "Ending").
        """
        if text:
            self.status_pill.setText(text)
            self.status_pill.setAccessibleName(f"Meeting status: {text}")

    def show_guest_link_copied(self) -> None:
        self.guest_link_button.setText("Copied!")
        self._guest_copy_timer.start(1800)

    def show_live_transcript_copied(self, copied: bool = True) -> None:
        self.live_copy_button.setText("Copied!" if copied else "No speech yet")
        self._live_copy_timer.start(1800)

    def _copy_finalization_transcript(self) -> None:
        if self._meeting_id:
            self.copy_transcript_requested.emit(self._meeting_id)

    def show_transcript_copy_status(self, copied: bool) -> None:
        self.finalization_copy_button.set_title("Copied!" if copied else "Couldn't copy")
        self._transcript_copy_timer.start(1800)

    def set_dashboard_available(self, available: bool) -> None:
        """Enable Open Dashboard when a retained URL exists.

        Args:
            available: True when the runtime still holds a dashboard URL.
        """
        self._has_dashboard = bool(available)
        self._apply_layout_state()

    @staticmethod
    def _is_incomplete_finalization(finalization: Optional[Dict[str, Any]]) -> bool:
        """True when the card is a failed / unavailable / partial-failure result.

        Args:
            finalization: Current finalization payload, or None.

        Returns:
            True when the card offers Retry and Keep for later, not Done.
        """
        if not finalization:
            return False
        status = str(finalization.get("status") or "")
        failed_steps = any(
            str(step.get("status") or "") == "failed"
            for step in list(finalization.get("steps") or [])
        )
        return bool(failed_steps) or status in {"failed", "unavailable"}

    def _set_incomplete_actions_visible(self, visible: bool) -> None:
        """Show or hide Keep for later and its hint.

        Args:
            visible: True on incomplete insight cards only.
        """
        self.finalization_keep_hint.setVisible(visible)
        self.finalization_keep_later_button.setVisible(visible)

    def _set_done_visible(self, visible: bool) -> None:
        """Show or hide Done on a completed or disabled leftover card.

        Args:
            visible: True on clean completed / disabled leftovers only.
        """
        self.finalization_done_button.setVisible(visible)

    def _set_finalization(self, value: Any) -> None:
        """Store a finalization payload or clear it.

        Args:
            value: ``None`` clears the card; a mapping keeps ``status`` /
                ``message`` and multi-step progression fields for the persistent
                result view.
        """
        if value is None:
            self._finalization = None
            self._identity = {}
            return
        if not isinstance(value, dict):
            return
        status = str(value.get("status") or "").strip()
        if not status:
            self._finalization = None
            return
        self._finalization = {
            "status": status,
            "message": str(value.get("message") or ""),
            "stage": str(value.get("stage") or ""),
            "current_step": int(value.get("current_step") or 0),
            "total_steps": int(value.get("total_steps") or 0),
            "step_details": str(value.get("step_details") or ""),
            "steps": list(value.get("steps") or []),
            "summary_stats": dict(value.get("summary_stats") or {}),
            "content_summary": dict(value.get("content_summary") or {}),
            "can_skip": bool(value.get("can_skip", False)) and status == "running",
        }

    def _set_active(self, active: bool) -> None:
        """Switch between the idle and in-meeting layouts."""
        if active == self._active:
            self._apply_layout_state()
            return
        self._active = active
        if active:
            self._starting = False
            # Starting a live session replaces any prior finalization result.
            self._finalization = None
            self._identity = {}
            if self._running_since is None:
                self._elapsed_base_s = 0.0
                self._running_since = time.monotonic()
            self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()
            self._paused = False
            self._elapsed_base_s = 0.0
            self._running_since = None
            self.pause_button.setText("Pause")
            self.pause_button.setAccessibleDescription("Pause meeting capture.")
            self.elapsed_label.setText("00:00")
            self.elapsed_label.setAccessibleName("Meeting elapsed time: 00:00")
        self._apply_layout_state()

    def _set_paused(self, paused: bool) -> None:
        """Freeze or resume the elapsed timer to mirror the meeting clock."""
        if paused == self._paused:
            return
        self._paused = paused
        now = time.monotonic()
        if paused:
            if self._running_since is not None:
                self._elapsed_base_s += now - self._running_since
                self._running_since = None
            self.pause_button.setText("Resume")
            self.pause_button.setAccessibleDescription("Resume meeting capture.")
        else:
            self._running_since = now
            self.pause_button.setText("Pause")
            self.pause_button.setAccessibleDescription("Pause meeting capture.")

    def _apply_layout_state(self) -> None:
        """Show idle, in-meeting, and/or finalization controls."""
        self.live_snap_button.setEnabled(
            bool(self._active and not self._paused and self._live_meeting_id)
        )
        finalization = self._finalization
        final_status = (finalization or {}).get("status") or ""
        running_finalization = final_status == "running"
        show_finalization = bool(finalization) and not self._active
        showing_session = self._active or self._starting

        self.intro.setVisible(not show_finalization)
        self.session_card.setVisible(showing_session)
        setting_up = self._setting_up()
        self.idle_card.setVisible(setting_up)
        self.live_actions.setVisible(showing_session)
        # Start never leaves the column. It only waits while the last
        # meeting still holds the speech model; after that the wrap-up can
        # finish in the background.
        start_blocked = running_finalization and not self._background_available
        brief_blocked = self._ai_on and bool(self._brief_overflow)
        self.start_button.setEnabled(
            not self._recording_active and not start_blocked and not brief_blocked
        )
        self.demo_button.setEnabled(not self._recording_active)
        if start_blocked:
            note = (
                "Your last meeting is still wrapping up. Start unlocks in "
                "a moment."
            )
        elif running_finalization:
            note = "Your last meeting finishes wrapping up in the background."
        elif self._is_incomplete_finalization(finalization):
            note = (
                "Your last meeting stays in Past Meetings, where you can "
                "pick it up later."
            )
        else:
            note = ""
        self.slot_note.setText(note)
        self.slot_note.setVisible(setting_up and bool(note))
        tip = note if start_blocked else ""
        self.start_button.setToolTip(self.brief_hint.text() if brief_blocked else tip)
        self._sync_brief_availability()
        self._show_stage(
            "live" if showing_session else "result" if show_finalization else "empty"
        )
        self._sync_live_tone()
        # Speech and the built-in note taker's model lock in while a meeting
        # runs; Live Pulses and the own-agent prompt stay reachable.
        self.speech_tile.setEnabled(setting_up)
        self.ai_settings_button.setEnabled(setting_up)
        heading = (
            "Who takes notes next time?" if show_finalization else "Who takes notes?"
        )
        self.note_taker_heading.setText(heading)
        self.note_taker_group.setAccessibleName(heading)
        self._sync_note_taker()
        show_demo = (
            self._developer_mode
            and not self._active
            and not running_finalization
        )
        self.demo_button.setVisible(show_demo)
        self.finalization_card.setVisible(show_finalization)
        self.finalization_background_button.setVisible(
            show_finalization and running_finalization and self._background_available
        )
        self.pause_button.setEnabled(self._active)
        self.end_button.setEnabled(self._active)
        self.web_ui_solo_button.setEnabled(not self._starting)
        self.web_ui_share_button.setEnabled(not self._starting)
        self._sync_web_ui_subtitle()

        web_ui_active = self._has_dashboard or self.web_ui_enabled
        if web_ui_active:
            self.dashboard_button.setVisible(True)
            self.dashboard_button.setText("Open dashboard")
            self.dashboard_button.setToolTip(
                "Open the live transcript and meeting insights in your web browser."
            )
            self.dashboard_button.setEnabled(self._has_dashboard)
            self.guest_link_button.setVisible(True)
            self.guest_link_button.setEnabled(self._active and self._has_dashboard)
            self.live_copy_button.setVisible(False)
            self.live_mode_badge.setText("Shared in browser")
            set_style_property(self.live_mode_badge, "tone", "web")
        else:
            self.live_copy_button.setVisible(True)
            self.live_copy_button.setEnabled(self._active)
            self.dashboard_button.setVisible(False)
            self.guest_link_button.setVisible(False)
            self.live_mode_badge.setText("Just me · In app")
            set_style_property(self.live_mode_badge, "tone", "light")

        if show_finalization and finalization is not None:
            self._render_identity()
            self._render_finalization(finalization)

        self.finalization_report_button.setVisible(show_finalization and not running_finalization)
        self.finalization_footer.setVisible(
            show_finalization and any(
                not button.isHidden()
                for button in self.finalization_footer.findChildren(QPushButton)
            )
        )

    # ---- the stage ----

    @property
    def stage_state(self) -> str:
        """What the stage shows: "empty", "live" or "result"."""
        return self._stage_state or "empty"

    def _show_stage(self, state: str) -> None:
        changed = state != self._stage_state
        self._stage_state = state
        self.stage.show_only({
            "live": self.live_pane, "result": self.result_pane, "empty": self.empty_pane,
        }[state])
        if changed and state == "empty" and self.isVisible():
            self._load_recent()

    def _sync_live_tone(self) -> None:
        """Colour the on-air card for what capture is doing right now."""
        tone = "starting" if not self._active else "paused" if self._paused else "live"
        for widget in (self.session_card, self.status_pill):
            set_style_property(widget, "tone", tone)
        self.live_dot.set_live(tone == "live")
        # Pause becomes Resume, and a button sizes itself to its new label.
        self.pause_button.setFixedWidth(scaled(ON_AIR_PAUSE_WIDTH))
        self.end_button.setFixedWidth(scaled(ON_AIR_END_WIDTH))

    def _apply_sizes(self) -> None:
        """Size the column and the on-air card for the type size in use."""
        if not getattr(self, "_built", False):
            return
        self.split.set_column_width(scaled(COLUMN_WIDTH))
        self.top_slot.setMinimumHeight(scaled(TOP_SLOT_HEIGHT))
        self.start_button.setMinimumHeight(scaled(TOP_SLOT_HEIGHT))
        live_btn_h = scaled(TOP_SLOT_HEIGHT - 8)
        for button in (
            self.live_copy_button,
            self.dashboard_button,
            self.guest_link_button,
        ):
            button.setMinimumHeight(live_btn_h)
        self.session_card.setMaximumWidth(16777215)
        self._sync_live_tone()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            # A new type size restyles every widget; the column follows it.
            self._apply_sizes()
            if getattr(self, "_built", False):
                self._render_live_transcript()
                self._render_live_insights()

    def preferred_width(self) -> int:
        """Room for the column beside the stage, at any type size."""
        return self.split.column_width + GAP + scaled(STAGE_WIDTH)

    # ---- recent meetings (the empty stage) ----

    def _load_recent(self) -> None:
        """Read the newest few meetings for the empty stage, off the UI thread."""
        self._recent_token = token = next(_tokens)
        loaded = _relay().loaded

        def load() -> None:
            try:
                meetings = read_recent_meetings()
            except Exception:
                logger.warning("Could not read recent meetings", exc_info=True)
                meetings = []
            loaded.emit(token, meetings)

        threading.Thread(target=load, name="meeting-recent-load", daemon=True).start()

    def _on_recent_loaded(self, token: int, meetings) -> None:
        if token != self._recent_token:
            return
        self._recent_token = 0
        self.set_recent_meetings(meetings)

    def set_recent_meetings(self, meetings) -> None:
        """Show ``meetings`` (newest first) as the rows the empty stage opens."""
        for row in self.recent_rows:
            row.hide()
            row.setParent(None)
            row.deleteLater()
        self.recent_rows = []
        for meeting in list(meetings)[:RECENT_SHOWN]:
            row = RecentMeetingRow(meeting)
            row.clicked.connect(self.past_meeting_requested)
            self._recent_layout.addWidget(row)
            self.recent_rows.append(row)
        self.recent_box.setVisible(bool(self.recent_rows))

    def _render_identity(self) -> None:
        """Show the meeting name, date, and duration above its result."""
        identity = self._identity
        title = str(
            identity.get("display_title") or identity.get("title") or ""
        ).strip()
        meta = format_meeting_identity_meta(identity) if identity else ""
        if meta == UNKNOWN_DATE and not identity.get("started_at"):
            meta = ""
        self.identity_title.setText(title or "Meeting result")
        self.identity_meta.setText(meta)
        self.identity_meta.setVisible(bool(meta))

    def _render_finalization(self, finalization: Dict[str, Any]) -> None:
        """Update finalization card copy, tone, and step visibility.

        Args:
            finalization: Mapping with status, message, and steps.
        """
        view = _FinalizationView.read(finalization)
        content = view.content
        self._can_rerun_speakers = bool(
            content.get("can_rerun_speakers", False)
        )
        self._speaker_rerun_offered = bool(
            content.get("speaker_rerun_offered", True)
        )
        self._speaker_rerun_reason = str(
            content.get("speaker_rerun_reason") or ""
        )
        self._update_report_button(view)
        self.finalization_edit_button.setVisible(bool(self._meeting_id) and view.status != "running")
        self.finalization_edit_button.setEnabled(view.status != "running")
        self.finalization_copy_button.setVisible(
            bool(self._meeting_id) and not view.empty_meeting
            and content.get("has_transcript", True) and view.status != "running"
        )
        segments = view.count("transcript_segments", "segments")
        self.finalization_copy_button.set_detail(
            f"Copy {_plural(segments, 'segment')} to the clipboard"
            if segments else "Copy the full transcript to the clipboard"
        )
        if view.empty_meeting:
            view.message = (
                "No audio or transcript was captured. The meeting failed "
                "before it could start, so no dashboard was created."
                if view.meeting_failed
                else "No audio or transcript was captured for this meeting."
            )

        failed_steps = [
            step for step in view.steps
            if str(step.get("status") or "") == "failed"
        ]
        needs_retry = bool(failed_steps) or view.status in {"failed", "unavailable"}
        compact_off = (
            view.status == "disabled" and not needs_retry
            and not view.empty_meeting and not view.meeting_failed
        )
        self.insights_off_icon.setVisible(compact_off)
        self.insights_off_label.setVisible(compact_off)
        self.finalization_title.setVisible(not compact_off)
        title, shown_message = _finalization_heading(
            view.status, view.message, bool(failed_steps), view.empty_meeting, view.meeting_failed
        )
        self.finalization_title.setText(title)
        self.finalization_message.setText(shown_message)
        self.finalization_card.setAccessibleName(self.finalization_title.text())
        self.finalization_card.setAccessibleDescription(
            self.finalization_message.text()
        )
        self.finalization_keep_hint.setText(
            "This failed start has no audio or transcript."
            if view.empty_meeting
            else "This meeting, transcript, and audio stay in Past Meetings."
        )
        self.finalization_retry_speakers_button.set_detail(
            self._speaker_rerun_tip()
        )

        if view.status == "running":
            tone = "neutral"
            self._show_running_finalization(view)
        else:
            self.finalization_skip_button.hide()
            self.finalization_step_badge.hide()
            self.finalization_progress.hide()
            self.finalization_progress.setRange(0, 1)
            self.finalization_progress.setValue(0)
            has_speaker_step = any(
                str(step.get("id") or "") == "speaker_id" for step in view.steps
            )

            if view.status == "completed" and not failed_steps:
                tone = "success"
                self._show_completed_finalization(view, has_speaker_step)
            elif needs_retry:
                tone = "warning"
                self._show_retry_finalization(view, has_speaker_step)
            else:
                tone = "info"
                self._show_off_finalization(view, compact_off)

        self._render_finalization_recap(view)
        self._apply_finalization_tone(tone)

    def _render_finalization_recap(self, view: _FinalizationView) -> None:
        """Show a compact inline summary/transcript preview on finished result cards."""
        if view.status not in {"completed", "disabled"} or view.empty_meeting:
            self.finalization_recap_box.hide()
            return
        content = view.content
        preview = str(content.get("summary_preview") or "").strip()
        if not preview:
            preview = str(content.get("transcript_preview") or "").strip()
        preview = " ".join(preview.split())
        if not preview or preview == " ".join(self.identity_title.text().split()):
            self.finalization_recap_box.hide()
            return
        if len(preview) > 280:
            preview = preview[:277].rstrip() + "…"
        self.finalization_recap_text.setText(preview)

        meta_parts: List[str] = []
        segments = view.count("transcript_segments", "segments", "segment_count")
        if segments:
            meta_parts.append(_plural(segments, "segment"))
        action_items = view.count("action_items", "action_count")
        if action_items:
            meta_parts.append(_plural(action_items, "action item"))
        decisions = view.count("decisions", "decision_count")
        if decisions:
            meta_parts.append(_plural(decisions, "decision"))
        key_points = view.count("key_points", "key_point_count")
        if key_points:
            meta_parts.append(_plural(key_points, "key point"))
        notes = view.count("user_notes", "notes", "note_count")
        if notes:
            meta_parts.append(_plural(notes, "note"))

        meta = " · ".join(meta_parts)
        self.finalization_recap_meta.setText(meta)
        self.finalization_recap_meta.setVisible(bool(meta))
        self.finalization_recap_box.show()

    def _update_report_button(self, view: _FinalizationView) -> None:
        no_report = view.empty_meeting or view.meeting_failed or view.status == "running"
        self.finalization_report_button.setEnabled(not no_report)
        has_transcript = view.content.get("has_transcript", True)
        if view.empty_meeting or view.meeting_failed:
            report_tip = "No report for this meeting"
        elif view.status == "running":
            report_tip = "The final report is still being prepared"
        elif not self._has_dashboard and not self.web_ui_enabled:
            report_tip = "Read the meeting report" + (" and transcript" if has_transcript else "")
        else:
            report_tip = "Open the final report in the web dashboard"
        detail = "Read the report and transcript" if has_transcript else "Read the meeting report"
        self.finalization_report_button.set_detail(report_tip if no_report else detail)
        self.finalization_report_button.setToolTip(report_tip)

    def _on_skip_finalization_clicked(self) -> None:
        self.finalization_skip_button.setEnabled(False)
        self.skip_finalization_requested.emit()

    def _show_running_finalization(self, view: _FinalizationView) -> None:
        self.finalization_progress.show()
        self.finalization_retry_button.hide()
        self.finalization_skip_button.setVisible(view.can_skip)
        self.finalization_skip_button.setEnabled(view.can_skip)
        self.finalization_retry_speakers_button.hide()
        self._set_incomplete_actions_visible(False)
        self._set_done_visible(False)
        self.finalization_active_box.show()

        if view.total_steps > 0:
            self.finalization_step_badge.setText(
                f"Step {view.current_step} of {view.total_steps}"
            )
            # Progress calculation
            pct = int(max(5, min(95, ((view.current_step - 0.5) / view.total_steps) * 100)))
            self.finalization_progress.setRange(0, 100)
            self.finalization_progress.setValue(pct)
        else:
            self.finalization_step_badge.setText("In progress")
            # Indeterminate only when steps not configured
            self.finalization_progress.setRange(0, 0)

        self.finalization_step_badge.show()
        self._show_step_details(view)
        self._show_steps(view.steps, view.current_step, allow_actions=False)

    def _show_completed_finalization(self, view: _FinalizationView, has_speaker_step: bool) -> None:
        self.finalization_retry_button.hide()
        self._offer_speaker_rerun(not has_speaker_step and self._speaker_rerun_offered)
        self._set_incomplete_actions_visible(False)
        self._set_done_visible(True)
        # Header + checklist already cover a successful finish; the
        # stats recap lives on the dashboard instead.
        self.finalization_active_box.setVisible(view.empty_meeting)
        self.finalization_detail.hide()
        self._show_steps(view.steps, len(view.steps))

    def _show_retry_finalization(
        self, view: _FinalizationView, has_speaker_step: bool
    ) -> None:
        self.finalization_retry_button.show()
        self.finalization_retry_button.setEnabled(True)
        self._offer_speaker_rerun(not has_speaker_step and self._speaker_rerun_offered)
        self._set_incomplete_actions_visible(True)
        self._set_done_visible(False)
        self.finalization_active_box.show()

        self._show_step_details(view)
        self._show_steps(view.steps, view.current_step)

    def _show_off_finalization(self, view: _FinalizationView, compact_off: bool) -> None:
        # Keep specific notices, but don't repeat the footer's AI status.
        self.finalization_active_box.setVisible(not compact_off or view.message not in {
            "", _FINALIZATION_DEFAULTS["disabled"], "Cloud intelligence is off for this meeting.",
        })
        self.finalization_detail.hide()
        self.finalization_steps_widget.hide()
        self.finalization_retry_button.hide()
        self._offer_speaker_rerun(self._speaker_rerun_offered)
        self._set_incomplete_actions_visible(False)
        self._set_done_visible(True)

    def _offer_speaker_rerun(self, visible: bool) -> None:
        self.finalization_retry_speakers_button.setVisible(visible)
        self.finalization_retry_speakers_button.setEnabled(
            self._speaker_rerun_allowed()
        )

    def _show_step_details(self, view: _FinalizationView) -> None:
        """The current step's detail line, unless it repeats the message."""
        if view.step_details and view.step_details != view.message:
            self.finalization_detail.setText(view.step_details)
            self.finalization_detail.show()
        else:
            self.finalization_detail.hide()

    def _show_steps(
        self, steps: List[Dict[str, Any]], current_step: int, allow_actions: bool = True
    ) -> None:
        if steps:
            self._populate_steps(steps, current_step, allow_actions=allow_actions)
            self.finalization_steps_widget.show()
        else:
            self.finalization_steps_widget.hide()

    def _apply_finalization_tone(self, tone: str) -> None:
        self.finalization_card.setProperty("finalizationTone", tone)
        # The title's colour follows its card's tone.
        for widget in (self.finalization_card, self.finalization_title):
            repolish(widget)

    def _speaker_rerun_allowed(self) -> bool:
        """Whether a speaker re-run could label anything right now."""
        return self._can_rerun_speakers and not self._speaker_rerun_reason

    def _speaker_rerun_tip(self) -> str:
        """Tooltip for the speaker re-run controls, naming what blocks them."""
        if not self._can_rerun_speakers:
            return (
                "No system-audio recording is available for speaker "
                "identification"
            )
        return self._speaker_rerun_reason or "Re-run speaker identification"

    def _populate_steps(
        self,
        steps: List[Dict[str, Any]],
        current_step: int,
        allow_actions: bool = True,
    ) -> None:
        """Render the step pipeline rows.

        Args:
            steps: List of step dicts with id, name, status, detail.
            current_step: 1-based index of current step.
            allow_actions: When False, hide per-row Retry / Run again.
        """
        # Every state update lands here. Rebuilding rows that would come out
        # the same takes keyboard focus off a Retry button for nothing.
        shown = (
            tuple(
                (str(s.get("id") or ""), str(s.get("status", "pending")),
                 str(s.get("name") or ""), str(s.get("detail") or ""))
                for s in steps
            ),
            allow_actions,
            self._speaker_rerun_allowed(),
            self._speaker_rerun_tip(),
        )
        if shown == self._steps_shown:
            return
        self._steps_shown = shown
        while self.finalization_steps_layout.count():
            item = self.finalization_steps_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        for idx, s in enumerate(steps, 1):
            self._add_step_row(idx, s, allow_actions)

    def _add_step_row(self, idx: int, s: Dict[str, Any], allow_actions: bool) -> None:
        row = QWidget()
        row.setObjectName("meetingFinalizationStepRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 3, 0, 3)
        row_layout.setSpacing(8)

        step_id = str(s.get("id") or "")
        step_status = s.get("status", "pending")
        step_name = str(s.get("name") or f"Step {idx}")
        detail_text = str(s.get("detail") or "")
        row.setAccessibleName(f"{step_name}: {step_status}")
        row.setAccessibleDescription(detail_text)
        icon_text, icon_color = _step_icon(step_status)

        icon_label = QLabel(icon_text)
        icon_label.setObjectName("meetingFinalizationStepIcon")
        apply_scaled_font(icon_label, 11, QFont.Weight.Bold)
        icon_label.setStyleSheet(f"color: {icon_color};")
        icon_label.setFixedWidth(16)
        row_layout.addWidget(icon_label)

        name_label = WrappedLabel(step_name, break_long_words=True)
        name_label.setObjectName("meetingFinalizationStepName")
        name_label.setTextFormat(Qt.TextFormat.PlainText)
        name_font = scaled_font(11)
        if step_status == "running":
            name_font.setWeight(QFont.Weight.DemiBold)
        name_label.setFont(name_font)
        names = QVBoxLayout()
        names.setSpacing(2)
        names.addWidget(name_label)
        if detail_text and step_status in {"failed", "skipped", "deferred", "unavailable"}:
            reason = WrappedLabel(detail_text, break_long_words=True)
            reason.setObjectName("meetingFinalizationStepDetail")
            reason.setTextFormat(Qt.TextFormat.PlainText)
            names.addWidget(reason)
            row.setToolTip(detail_text)
        row_layout.addLayout(names, 1)

        detail_label = QLabel(_step_detail_text(step_status))
        detail_label.setObjectName("meetingFinalizationStepDetail")
        apply_scaled_font(detail_label, 10)
        row_layout.addWidget(detail_label)

        action_label = _step_action_label(step_id, step_status, allow_actions)
        if action_label:
            self._add_step_action(row_layout, action_label, step_id, step_name)

        self.finalization_steps_layout.addWidget(row)

    def _add_step_action(
        self, row_layout: QHBoxLayout, action_label: str, step_id: str, step_name: str
    ) -> None:
        action = QPushButton(action_label)
        action.setObjectName("meetingFinalizationStepAction")
        action.setCursor(Qt.CursorShape.PointingHandCursor)
        action.setFlat(True)
        action.setAccessibleName(f"{action_label} {step_name}")
        action.clicked.connect(
            lambda _checked=False, sid=step_id: (
                self.retry_step_requested.emit(sid)
            )
        )
        if step_id == "speaker_id" and not self._speaker_rerun_allowed():
            action.setEnabled(False)
            action.setToolTip(self._speaker_rerun_tip())
        row_layout.addWidget(action)

    def elapsed_seconds(self) -> int:
        """Return the same pause-aware recording time shown on the session card."""
        elapsed = self._elapsed_base_s
        if self._running_since is not None:
            elapsed += time.monotonic() - self._running_since
        return int(max(0, elapsed))

    def _refresh_elapsed(self) -> None:
        """Update the elapsed label from the local pause-aware timer."""
        total = self.elapsed_seconds()
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            elapsed_text = f"{hours}:{minutes:02d}:{seconds:02d}"
        else:
            elapsed_text = f"{minutes:02d}:{seconds:02d}"
        self.elapsed_label.setText(elapsed_text)
        self.elapsed_label.setAccessibleName(
            f"Meeting elapsed time: {elapsed_text}"
        )
        if self._active and not self._paused:
            self.recording_elapsed.emit(total)

    @property
    def web_ui_enabled(self) -> bool:
        """True when 'Share in browser' is selected."""
        return bool(self.web_ui_share_button.isChecked())

    @property
    def is_meeting_active(self) -> bool:
        """True while the tab shows the in-meeting layout."""
        return self._active

    @property
    def finalization_status(self) -> Optional[str]:
        """Current finalization status, or None when no result is shown."""
        if not self._finalization:
            return None
        return self._finalization.get("status")
