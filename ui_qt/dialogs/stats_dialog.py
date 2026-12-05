"""The non-modal Stats window: what you dictate locally, and what this computer serves as a host."""

from __future__ import annotations

import importlib
import itertools
import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QBoxLayout,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from services.cleanup.format_utils import format_file_size
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.icons import design_icon, tabler_icon
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import Button, compact_primary_button, neutral_button
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.engine_field import EngineStatus, StatusDot
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.settings_switch import SettingsSwitch
from ui_qt.widgets.stats_charts import (
    WEEKDAYS,
    ActivityMap,
    Bar,
    BarChart,
    HourGrid,
    ShareBar,
    SplitBar,
    hour_text,
    words_text,
)
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

#: Width of the window, at 100% font, from which the four numbers share a row
#: and sections sit side by side.
_WIDE_WIDTH = 720
#: Width from which the trend sits beside the words instead of under them.
_HERO_ROW_WIDTH = 520

#: Scope tabs in the header.
_SCOPES = (("local", "This computer"), ("host", "Host"))

#: Names for the breakdown keys the local stats rows carry; "" is a row without one.
_CATEGORY_TEXT = {"email": "Email", "work": "Work", "personal": "Personal",
                  "other": "Other apps", "": "Unrecognized apps"}
_CLEANUP_TEXT = {"light": "Light", "medium": "Medium", "high": "High", "": "Off"}

#: Names for host service keys in breakdowns and feature rows.
_HOST_SERVICE_NAMES = {
    "transcribe": "Speech transcriptions",
    "text_cleanup": "AI cleanup & rewrites",
    "fast_judge": "Fast judgments",
    "file_decode": "Uploaded audio files",
    "meeting_ai": "Meeting AI & speaker ID",
    "meeting": "Stored client meetings",
    "walkthrough": "Walkthrough write-ups",
    "agent_ask": "Agent questions",
    "record_stored": "Records stored",
}

#: Short names for host service share legends.
_HOST_SERVICE_SHORT = {
    "transcribe": "Speech",
    "text_cleanup": "AI cleanup",
    "fast_judge": "Judgments",
    "file_decode": "Files",
    "meeting_ai": "Meeting AI",
    "meeting": "Meetings",
    "walkthrough": "Walkthroughs",
    "agent_ask": "Agents",
    "record_stored": "Storage",
}

#: Period keys with their switch label, hero caption and "the span before".
_PERIOD_TEXT = {
    "week": ("Week", "Last 7 days", "the 7 days before"),
    "month": ("Month", "Last 30 days", "the 30 days before"),
    "all": ("All time", "All time", ""),
}


@dataclass(frozen=True)
class _StatsBundle:
    local: object
    host: object
    telemetry: object = None


def _stats():
    return importlib.import_module("services.storage.dictation_stats")


def _host_stats():
    return importlib.import_module("services.storage.host_stats")


def _is_client_only() -> bool:
    try:
        from services.system.edition import is_client_only

        return bool(is_client_only())
    except Exception:
        return False


def _is_host_mode_setting() -> bool:
    try:
        from services.settings import SettingsKey, settings_manager

        return bool(SettingsKey.HOST_MODE.read(settings_manager.load_all_settings()))
    except Exception:
        return False


def _load_all(remote_service=None) -> _StatsBundle:
    hs = _host_stats()
    return _StatsBundle(
        local=_stats().load_summary(),
        host=hs.load_summary(),
        telemetry=hs.load_live_telemetry(remote_service) if remote_service is not None else None,
    )


def _last_active_text(moment: Optional[datetime]) -> str:
    if moment is None:
        return ""
    now = datetime.now()
    delta = (now - moment).total_seconds()
    if delta < 0:
        return "Just now"
    if delta < 90:
        return "Just now"
    if delta < 3600:
        return f"{max(1, round(delta / 60))} min ago"
    if moment.date() == now.date():
        clock = moment.strftime("%I:%M %p").lstrip("0")
        return f"Today · {clock}"
    if (now.date() - moment.date()).days == 1:
        return "Yesterday"
    return f"{moment:%b} {moment.day}"


def _days(count: int) -> str:
    return f"{count} day" + ("" if count == 1 else "s")


def _short_day(day: date) -> str:
    return f"{day:%b} {day.day}"


def _long_day(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def _count(count: int, one: str, many: str = "") -> str:
    return f"{count:,} {one if count == 1 else many or one + 's'}"


def _requests_text(count: int) -> str:
    return _count(count, "request")


def _language_text(code: str) -> str:
    if not code:
        return "Not set"
    try:
        return importlib.import_module("services.speech.dictation_language").label(code)
    except Exception:
        logger.debug("Could not label dictation language %s; showing the code", code, exc_info=True)
        return code


def _duration(minutes: float) -> str:
    if 0 < minutes < 1:
        return "Under a minute"
    whole = round(minutes)
    if whole < 60:
        return f"{whole} min"
    hours, rest = divmod(whole, 60)
    if hours >= 100 or not rest:
        return f"{hours:,} h"
    return f"{hours} h {rest} min"


def _duration_seconds(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0.0))
    if seconds <= 0:
        return "0 s"
    if seconds < 60:
        return f"{seconds:.0f} s" if seconds >= 10 else f"{seconds:.1f} s"
    return _duration(seconds / 60.0)


def _quick_seconds(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0.0))
    if seconds <= 0:
        return "—"
    if seconds < 1.0:
        return f"{seconds * 1000:.0f} ms"
    return _duration_seconds(seconds)


def _speed_text(ratio: float) -> str:
    if ratio <= 0:
        return "—"
    return f"{ratio:.0f}×" if ratio >= 10 else f"{ratio:.1f}×"


def _feature_text(feature) -> tuple[str, str]:
    """A local feature row's name and its line of detail for a span with something in it."""
    key, count = feature.key, feature.count
    length = _duration(feature.seconds / 60) if feature.seconds >= 1 else ""
    if key == "meetings":
        parts = [_count(count, "meeting"), f"{length} captured" if length else ""]
        if count > 1 and length:
            parts.append(f"avg {_duration(feature.seconds / 60 / count)}")
        return "Meetings", " · ".join(part for part in parts if part)
    if key == "files":
        parts = [_count(count, "file"), f"{length} of audio" if length else "",
                 words_text(feature.words) if feature.words else ""]
        return "Audio files", " · ".join(part for part in parts if part)
    if key == "walkthroughs":
        parts = [_count(count, "walkthrough"),
                 _count(feature.shots, "screenshot") if feature.shots else ""]
        return "Walkthroughs", " · ".join(part for part in parts if part)
    if key == "actions":
        parts = [f"{count:,} sent"] + [f"{name} {times:,}" for name, times in feature.top]
        return "Actions", " · ".join(parts)
    if key == "commands":
        parts = [f"{count:,} run", f"{words_text(feature.words)} rewritten" if feature.words else ""]
        return "Commands", " · ".join(part for part in parts if part)
    if key == "snippets":
        parts = [f"{count:,} used",
                 f"wrote {words_text(feature.words)} for you" if feature.words else ""]
        return "Snippets", " · ".join(part for part in parts if part)
    return "Dictionary", f"{_count(count, 'correction')} applied"


def _host_service_text(service) -> tuple[str, str]:
    """A host service row's name and detail line for a span with activity."""
    key, count = service.key, service.count
    name = _HOST_SERVICE_NAMES.get(key, key.replace("_", " ").title())
    audio = _duration_seconds(service.audio_seconds) if service.audio_seconds >= 0.5 else ""
    avg_host = _quick_seconds(service.average_host_seconds) if service.average_host_seconds > 0 else ""

    if key == "transcribe":
        parts = [_count(count, "transcription"), f"{audio} of audio" if audio else "",
                 words_text(service.words) if service.words else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "text_cleanup":
        parts = [_count(count, "rewrite"), words_text(service.words) if service.words else "",
                 f"avg {avg_host}" if avg_host else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "fast_judge":
        parts = [_count(count, "judgment"), f"avg {avg_host}" if avg_host else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "file_decode":
        parts = [_count(count, "file"), f"{audio} of audio" if audio else "",
                 words_text(service.words) if service.words else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "meeting_ai":
        parts = [_count(count, "request"), f"avg {avg_host}" if avg_host else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "meeting":
        parts = [_count(count, "meeting"), f"{audio} captured" if audio else "",
                 words_text(service.words) if service.words else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "walkthrough":
        parts = [_count(count, "write-up"), f"avg {avg_host}" if avg_host else ""]
        return name, " · ".join(part for part in parts if part)
    if key == "agent_ask":
        parts = [_count(count, "question"), f"avg {avg_host}" if avg_host else ""]
        return name, " · ".join(part for part in parts if part)
    return name, f"{_count(count, 'record')} saved for paired computers"


#: Where clicking a feature's row leads, for its tooltip and screen readers.
_OPENS_TEXT = {
    "meetings": "Open Past Meetings",
    "files": "Open History on the Upload File tab",
    "walkthroughs": "Open your walkthroughs",
    "actions": "Open Actions in Settings",
    "commands": "Open Commands in Settings",
    "snippets": "Open Snippets in Settings",
    "dictionary": "Open the dictionary in Settings",
    # Host service destinations
    "host:transcribe": "Open Host Mode dashboard",
    "host:text_cleanup": "Open Remote engine settings",
    "host:fast_judge": "Open Remote engine settings",
    "host:file_decode": "Open Host Mode dashboard",
    "host:meeting_ai": "Open Remote engine settings",
    "host:meeting": "Open Host storage & folders in Settings",
    "host:walkthrough": "Open Remote engine settings",
    "host:agent_ask": "Open Remote engine settings",
    "host:record_stored": "Open Host storage & folders in Settings",
}

#: What one column of a feature's trend counts, for hover and screen readers.
_TREND_TEXT = {
    "meetings": lambda n: _count(n, "meeting"),
    "files": lambda n: _count(n, "file"),
    "walkthroughs": lambda n: _count(n, "walkthrough"),
    "actions": lambda n: f"{n:,} sent",
    "commands": lambda n: f"{n:,} run",
    "snippets": lambda n: f"{n:,} used",
    "dictionary": lambda n: _count(n, "correction"),
    "transcribe": lambda n: _count(n, "transcription"),
    "text_cleanup": lambda n: _count(n, "rewrite"),
    "fast_judge": lambda n: _count(n, "judgment"),
    "file_decode": lambda n: _count(n, "file"),
    "meeting_ai": _requests_text,
    "meeting": lambda n: _count(n, "meeting"),
    "walkthrough": lambda n: _count(n, "write-up"),
    "agent_ask": lambda n: _count(n, "question"),
    "record_stored": lambda n: _count(n, "record"),
}


def _trend_values(current: int, previous: Optional[int], key: str, days: Optional[int],
                  first_day: Optional[date]) -> tuple[str, str]:
    """The hero chip's text and tone: this span against the one before it."""
    if days is None:
        return (f"Since {_long_day(first_day)}", "flat") if first_day else ("", "")
    if not previous:
        return "", ""
    change = round((current - previous) * 100 / previous)
    before = _PERIOD_TEXT[key][2]
    if change > 0:
        return f"↑ {change}% vs {before}", "up"
    if change < 0:
        return f"↓ {-change}% vs {before}", "down"
    return f"Same as {before}", "flat"


def _trend(period, first_day: Optional[date]) -> tuple[str, str]:
    return _trend_values(period.words, period.previous_words, period.key, period.days, first_day)


def _streak_detail(summary) -> str:
    if summary.dictated_today:
        detail = "You dictated today" if summary.day_streak == 1 else "Keep it going"
    elif summary.day_streak:
        detail = "Dictate today to keep it"
    else:
        detail = "Dictate today to start one"
    if summary.longest_streak > summary.day_streak:
        return f"{detail} · best {summary.longest_streak}"
    return detail


def _host_streak_detail(summary) -> str:
    if summary.served_today:
        detail = "Served today" if summary.day_streak == 1 else "Keep it going"
    elif summary.day_streak:
        detail = "Active yesterday"
    else:
        detail = "No requests today"
    if summary.longest_streak > summary.day_streak:
        return f"{detail} · best {summary.longest_streak}"
    return detail


def _day_bars(period) -> list[Bar]:
    """A column a day; every 7th from today labelled, so 30 days stay legible."""
    last = len(period.bars) - 1
    bars = []
    for index, (day, count) in enumerate(period.bars):
        name = "Today" if index == last else f"{day:%a}, {_short_day(day)}"
        if period.days <= 7:
            axis = "Today" if index == last else f"{day:%a}"
        else:
            axis = ("Today" if index == last else _short_day(day)) if (last - index) % 7 == 0 else ""
        bars.append(Bar(name, count, axis))
    return bars


def _month_bars(period) -> list[Bar]:
    return [Bar(f"{month:%B %Y}", count, f"{month:%b}") for month, count in period.bars]


class _Relay(QObject):
    """Carries worker results to the windows; module-lived, so never deleted under a worker."""

    loaded = pyqtSignal(int, object, str)
    #: A local dictation or host request was counted; emitted on a worker/server thread.
    recorded = pyqtSignal()


_relay_instance: Optional[_Relay] = None
_tokens = itertools.count(1)


def _relay() -> _Relay:
    global _relay_instance
    if _relay_instance is None:
        _relay_instance = _Relay()
        _stats().add_listener(_relay_instance.recorded.emit)
        _host_stats().add_listener(_relay_instance.recorded.emit)
    return _relay_instance


class StatCard(QWidget):
    """One number with a caption above and a detail below."""

    def __init__(self, caption: str, parent=None):
        super().__init__(parent)
        self.setObjectName("statsStat")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(110)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(1)
        self.caption_label = ElidingLabel(caption)
        self.caption_label.setObjectName("statsCardCaption")
        column.addWidget(self.caption_label)
        self.value_label = ElidingLabel("")
        self.value_label.setObjectName("statsCardValue")
        column.addWidget(self.value_label)
        self.detail_label = ElidingLabel("")
        self.detail_label.setObjectName("statsCardDetail")
        column.addWidget(self.detail_label)
        column.addStretch()

    def set_caption(self, caption: str) -> None:
        self.caption_label.setText(caption)

    def set_values(self, value: str, detail: str, tooltip: str = "") -> None:
        self.value_label.setText(value)
        self.detail_label.setText(detail)
        self.setToolTip(tooltip)


def _glyph(icon: str, tone: str, size: int, icon_size: int) -> QLabel:
    glyph = QLabel()
    glyph.setObjectName("statsCardIcon")
    glyph.setProperty("tone", tone)
    glyph.setFixedSize(size, size)
    glyph.setAlignment(Qt.AlignmentFlag.AlignCenter)
    glyph.setPixmap(tabler_icon(icon).pixmap(icon_size, icon_size))
    return glyph


def _label(text: str, name: str, *, eliding: bool = True) -> QLabel:
    label = ElidingLabel(text) if eliding else QLabel(text)
    label.setObjectName(name)
    return label


def _section(title: str) -> tuple[QFrame, QVBoxLayout, QHBoxLayout, QLabel]:
    """A rounded section with a heading row; returns it, its column, that row, and its title label."""
    frame = QFrame()
    frame.setObjectName("statsSection")
    frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    column = QVBoxLayout(frame)
    column.setContentsMargins(16, 14, 16, 14)
    column.setSpacing(10)
    heading = QHBoxLayout()
    heading.setSpacing(8)
    title_label = _label(title, "statsSectionTitle", eliding=False)
    heading.addWidget(title_label)
    column.addLayout(heading)
    return frame, column, heading, title_label


class FeatureRow(QFrame):
    """A feature's name and detail; a click, Space or Enter opens where it lives."""

    clicked = pyqtSignal()

    def __init__(self, key: str, name: str, detail: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.setObjectName("statsFeatureRow")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        opens_text = _OPENS_TEXT.get(key, "")
        self.setToolTip(opens_text)
        self.setAccessibleName(f"{name}: {detail}")
        self.setAccessibleDescription(opens_text)
        column = QVBoxLayout(self)
        column.setContentsMargins(8, 4, 8, 4)
        column.setSpacing(1)
        line = WrappedLabel(detail)
        line.setObjectName("statsMuted")
        for label in (_label(name, "statsAppName"), line):
            # A click on the text is a click on the row.
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            column.addWidget(label)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class ClientTelemetryRow(QFrame):
    """One paired computer's latency, speed, audio, and host storage usage."""

    clicked = pyqtSignal()

    def __init__(self, name: str, detail: str, *, connected: bool = False,
                 last_active: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("statsFeatureRow")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Open Host Mode client storage & folders in Settings")
        self.setAccessibleName(f"{name}: {detail}")
        column = QVBoxLayout(self)
        column.setContentsMargins(8, 6, 8, 6)
        column.setSpacing(2)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        name_lbl = _label(name, "statsAppName")
        name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        top.addWidget(name_lbl)
        if connected:
            badge = _label("Connected", "statsLiveBadge", eliding=False)
            badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            top.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)
        if last_active:
            when = _label(last_active, "statsMuted", eliding=False)
            when.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            top.addWidget(when, 0, Qt.AlignmentFlag.AlignVCenter)
        column.addLayout(top)

        line = WrappedLabel(detail)
        line.setObjectName("statsMuted")
        line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        column.addWidget(line)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit()
            return
        super().keyPressEvent(event)


class _Breakdown:
    """One line of the breakdown section: a caption, its shares, and a bar."""

    def __init__(self, caption: str, column: QVBoxLayout):
        self.caption = caption
        self.widget = QWidget()
        self.widget.setObjectName("statsContent")
        lines = QVBoxLayout(self.widget)
        lines.setContentsMargins(0, 0, 0, 0)
        lines.setSpacing(4)
        self.caption_label = _label(caption, "statsInsight")
        lines.addWidget(self.caption_label)
        self.legend = WrappedLabel("")
        self.legend.setObjectName("statsMuted")
        lines.addWidget(self.legend)
        self.bar = SplitBar()
        lines.addWidget(self.bar)
        column.addWidget(self.widget)

    def set_caption(self, caption: str) -> None:
        self.caption = caption
        self.caption_label.setText(caption)

    def show(self, shares, name_of, *, least: int = 1, value_text=words_text) -> bool:
        """Draw ``shares``; hidden, and False, with fewer than ``least`` of them."""
        total = sum(count for _key, count in shares)
        shown = bool(total) and len(shares) >= least
        self.widget.setVisible(shown)
        if not shown:
            self.bar.set_parts([], self.caption, value_text=value_text)
            self.legend.setText("")
            return False
        parts = [(name_of(key), count, bool(key)) for key, count in shares]
        self.bar.set_parts(parts, self.caption, value_text=value_text)
        self.legend.setText(" · ".join(
            f"{label} {round(count * 100 / total)}%" for label, count, _named in parts
        ))
        return True


class StatsDialog(QDialog):
    """Words dictated locally and work served as a host, over a chosen span."""

    #: A feature or host service row was activated.
    feature_requested = pyqtSignal(str)
    #: The user flipped the "Primarily use as a host" toggle inside Stats.
    host_mode_toggled = pyqtSignal(bool)

    def __init__(self, parent=None, *, initial_scope: Optional[str] = None,
                 remote_service=None):
        super().__init__(parent)
        self.setObjectName("statsDialog")
        self.setWindowTitle("Stats")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMinimumSize(360, 360)
        self.resize(round(640 * current_ui_font_scale()), round(720 * current_ui_font_scale()))
        self._token = 0
        self._wide: Optional[bool] = None
        self._remote_service = remote_service
        self._client_only = _is_client_only()
        self._user_picked_scope = initial_scope in ("local", "host")
        if initial_scope in ("local", "host") and not (self._client_only and initial_scope == "host"):
            self.scope_key = initial_scope
        elif not self._client_only and _is_host_mode_setting():
            self.scope_key = "host"
        else:
            self.scope_key = "local"
        self.period_key = "week"
        self.summary = None
        self.host_summary = None
        self.host_telemetry = None
        self.app_rows: list[tuple[str, int]] = []
        #: ``(key, name, detail)`` of the feature/service rows on show.
        self.feature_rows: list[tuple[str, str, str]] = []
        #: ``(name, detail)`` of the per-client performance/storage rows on show.
        self.client_telemetry_rows: list[tuple[str, str]] = []
        self._syncing_host_switch = False
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(400)
        self._refresh.timeout.connect(self.reload)
        relay = _relay()
        relay.loaded.connect(self._apply)
        relay.recorded.connect(self._on_recorded)
        self._build()
        self._sync_scope_chrome()

    # ---- layout ----

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("statsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("statsBody")
        column = QVBoxLayout(body)
        column.setContentsMargins(24, 22, 24, 16)
        column.setSpacing(14)

        title = QLabel("Stats")
        title.setObjectName("statsTitle")
        column.addWidget(title)
        self.intro_label = WrappedLabel("What you do with OpenWhisper, counted and kept on this computer.")
        self.intro_label.setObjectName("statsIntro")
        column.addWidget(self.intro_label)

        self.scope_bar = SegmentedBar(
            [(label, "") for _key, label in _SCOPES], compact=True
        )
        self.scope_bar.setAccessibleName("Stats source")
        self.scope_bar.setMaximumWidth(round(330 * current_ui_font_scale()))
        for button in self.scope_bar.buttons:
            button.setAutoDefault(False)
        self.scope_bar.activated.connect(self._choose_scope)
        self.scope_bar.setVisible(not self._client_only)
        column.addWidget(self.scope_bar)

        self.host_mode_bar = self._build_host_mode_bar()
        column.addWidget(self.host_mode_bar)

        self.pages = QStackedWidget()
        self.pages.setObjectName("statsPages")
        self.loading_label = QLabel("Counting your words…")
        self.loading_label.setObjectName("statsMuted")
        self.loading_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pages.addWidget(self.loading_label)
        self.pages.addWidget(self._build_empty())
        self.pages.addWidget(self._build_content())
        # A stack is as tall as its tallest page, so the short loading and
        # empty pages sat centred in the content page's height, below the fold.
        self.pages.currentChanged.connect(self._fit_pages_to_current)
        self._fit_pages_to_current(self.pages.currentIndex())
        column.addWidget(self.pages, 1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        footer = QWidget()
        footer.setObjectName("statsFooter")
        row = QHBoxLayout(footer)
        row.setContentsMargins(24, 10, 24, 16)
        row.setSpacing(8)
        self.reset_button = neutral_button(Button("Reset stats…"))
        self.reset_button.setToolTip("Start your counts over; History and meetings stay as they are")
        self.reset_button.clicked.connect(self.confirm_reset)
        self.reset_button.setEnabled(False)
        row.addWidget(self.reset_button)
        row.addStretch()
        close = compact_primary_button(Button("Close"))
        close.clicked.connect(self.close)
        row.addWidget(close)
        outer.addWidget(footer)
        # Without a default, QDialog makes the first button in the focus chain,
        # Reset, the one that Enter clicks. Set once the button is in the dialog.
        close.setDefault(True)

    def _build_host_mode_bar(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("statsHostBar")
        frame.setProperty("active", False)
        frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row = QHBoxLayout(frame)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(12)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self.host_bar_title = WrappedLabel("Primarily use this computer as a host")
        self.host_bar_title.setObjectName("statsHostBarTitle")
        self.host_bar_detail = WrappedLabel(
            "Open the Host dashboard by default and show Host stats first."
        )
        self.host_bar_detail.setObjectName("statsHostBarDetail")
        text_col.addWidget(self.host_bar_title)
        text_col.addWidget(self.host_bar_detail)
        row.addLayout(text_col, 1)
        self.primary_host_switch = SettingsSwitch()
        self.primary_host_switch.setObjectName("statsPrimaryHostSwitch")
        self.primary_host_switch.setAccessibleName("Primarily use this computer as a host")
        self.primary_host_switch.setToolTip(
            "Turn on Host Mode as the default view for this computer"
        )
        self.primary_host_switch.toggled.connect(self._on_primary_host_toggled)
        row.addWidget(self.primary_host_switch, 0, Qt.AlignmentFlag.AlignVCenter)
        frame.hide()
        return frame

    def _fit_pages_to_current(self, index: int) -> None:
        """Size the stack to the page on show; the hidden pages ask for no room."""
        for page_index in range(self.pages.count()):
            page = self.pages.widget(page_index)
            policy = (
                QSizePolicy.Policy.Preferred if page_index == index
                else QSizePolicy.Policy.Ignored
            )
            page.setSizePolicy(policy, policy)
            page.adjustSize()
        self.pages.adjustSize()

    def _build_empty(self) -> QWidget:
        page = QFrame()
        page.setObjectName("statsEmpty")
        column = QVBoxLayout(page)
        column.setContentsMargins(24, 36, 24, 36)
        column.setSpacing(8)
        column.addStretch()
        self.empty_icon = _glyph("microphone-blue.svg", "blue", 40, 22)
        column.addWidget(self.empty_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_title = QLabel("Nothing to count yet")
        self.empty_title.setObjectName("statsEmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        column.addWidget(self.empty_title)
        self.empty_text = WrappedLabel(
            "Dictate something, record a meeting or transcribe a file, and it shows up here."
        )
        self.empty_text.setObjectName("statsMuted")
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        column.addWidget(self.empty_text)
        self.empty_action_button = neutral_button(Button("Open Host Mode"))
        self.empty_action_button.setObjectName("statsEmptyAction")
        self.empty_action_button.setAutoDefault(False)
        self.empty_action_button.clicked.connect(
            lambda: self.feature_requested.emit("host:transcribe")
        )
        self.empty_action_button.hide()
        column.addWidget(self.empty_action_button, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch()
        return page

    def _build_content(self) -> QWidget:
        page = QWidget()
        page.setObjectName("statsContent")
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)

        self.period_bar = SegmentedBar(
            [(_PERIOD_TEXT[key][0], "") for key, _days in _stats().PERIODS], compact=True
        )
        self.period_bar.setAccessibleName("Stats period")
        self.period_bar.setMaximumWidth(round(330 * current_ui_font_scale()))
        for button in self.period_bar.buttons:
            # Enter still closes the window when a period has focus.
            button.setAutoDefault(False)
        self.period_bar.activated.connect(self._choose_period)
        column.addWidget(self.period_bar)

        self.host_live_section = self._build_host_live()
        column.addWidget(self.host_live_section)
        column.addWidget(self._build_headline())
        self.features_section = self._build_features()
        column.addWidget(self.features_section)
        self._pair_grid = QGridLayout()
        self._pair_grid.setContentsMargins(0, 0, 0, 0)
        self._pair_grid.setSpacing(14)
        self._pairs = [self._build_rhythm(), self._build_apps()]
        column.addLayout(self._pair_grid)
        self.client_telemetry_section = self._build_client_telemetry()
        column.addWidget(self.client_telemetry_section)
        self.breakdown_section = self._build_breakdown()
        column.addWidget(self.breakdown_section)
        column.addWidget(self._build_activity())
        column.addStretch()
        self._set_wide(False)
        return page

    def _build_host_live(self) -> QFrame:
        """Live host status, uptime, connected clients, and storage/quota overview."""
        frame = QFrame()
        frame.setObjectName("statsSection")
        frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        column = QVBoxLayout(frame)
        column.setContentsMargins(16, 14, 16, 14)
        column.setSpacing(10)

        self._live_head_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._live_head_row.setSpacing(8)
        status_left = QHBoxLayout()
        status_left.setContentsMargins(0, 0, 0, 0)
        status_left.setSpacing(8)
        self.host_live_dot = StatusDot(diameter=9)
        status_left.addWidget(self.host_live_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.host_live_title = _label("Host status", "statsSectionTitle")
        status_left.addWidget(self.host_live_title, 1)
        self._live_head_row.addLayout(status_left, 1)
        pill_row = QHBoxLayout()
        pill_row.setContentsMargins(0, 0, 0, 0)
        self.host_live_chip = _label("", "statsHostPill", eliding=False)
        pill_row.addWidget(self.host_live_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        pill_row.addStretch()
        self._live_head_row.addLayout(pill_row)
        column.addLayout(self._live_head_row)

        rule = QFrame()
        rule.setObjectName("statsRule")
        rule.setFixedHeight(1)
        column.addWidget(rule)

        self.live_session_card = StatCard("Live session")
        self.live_storage_card = StatCard("Client storage")
        self.live_disk_card = StatCard("Usable free disk")
        self._live_cards = [
            self.live_session_card,
            self.live_storage_card,
            self.live_disk_card,
        ]
        self._live_card_grid = QGridLayout()
        self._live_card_grid.setContentsMargins(0, 2, 0, 0)
        self._live_card_grid.setHorizontalSpacing(14)
        self._live_card_grid.setVerticalSpacing(10)
        column.addLayout(self._live_card_grid)

        self.live_quota_bar = ShareBar(0.0, tone="accent", height=5)
        self.live_quota_bar.hide()
        column.addWidget(self.live_quota_bar)

        self.manage_storage_link = QPushButton("Manage host storage && folders →")
        self.manage_storage_link.setObjectName("statsLink")
        self.manage_storage_link.setAutoDefault(False)
        self.manage_storage_link.setFlat(True)
        self.manage_storage_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.manage_storage_link.clicked.connect(
            lambda: self.feature_requested.emit("host:record_stored")
        )
        column.addWidget(self.manage_storage_link, 0, Qt.AlignmentFlag.AlignLeft)
        frame.hide()
        return frame

    def _build_client_telemetry(self) -> QFrame:
        frame, column, heading, self.client_telemetry_title = _section(
            "Client performance & storage"
        )
        margins = column.contentsMargins()
        column.setContentsMargins(margins.left() - 8, margins.top(), margins.right(), margins.bottom())
        heading.setContentsMargins(8, 0, 0, 0)
        self.client_telemetry_grid = QGridLayout()
        self.client_telemetry_grid.setContentsMargins(0, 0, 0, 0)
        self.client_telemetry_grid.setHorizontalSpacing(8)
        self.client_telemetry_grid.setVerticalSpacing(4)
        self.client_telemetry_grid.setColumnStretch(0, 1)
        column.addLayout(self.client_telemetry_grid)
        frame.hide()
        return frame

    def _build_headline(self) -> QFrame:
        """The span's headline total with trend, bar chart, and four numbers."""
        frame = QFrame()
        frame.setObjectName("statsSection")
        frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        column = QVBoxLayout(frame)
        column.setContentsMargins(16, 14, 16, 14)
        column.setSpacing(10)

        self._hero_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._hero_row.setSpacing(8)
        words = QVBoxLayout()
        words.setSpacing(2)
        self.hero_caption = _label("", "statsHeroCaption")
        words.addWidget(self.hero_caption)
        self.hero_value = _label("", "statsHeroValue")
        words.addWidget(self.hero_value)
        self._hero_row.addLayout(words, 1)
        chip_row = QHBoxLayout()
        chip_row.setContentsMargins(0, 0, 0, 4)
        self.trend_chip = _label("", "statsTrend", eliding=False)
        chip_row.addWidget(self.trend_chip, 0, Qt.AlignmentFlag.AlignBottom)
        chip_row.addStretch()
        self._hero_row.addLayout(chip_row)
        column.addLayout(self._hero_row)

        heading = QHBoxLayout()
        heading.setSpacing(8)
        self.chart_title = _label("Words per day", "statsInsight", eliding=False)
        heading.addWidget(self.chart_title)
        self.chart_average = _label("", "statsMuted", eliding=False)
        heading.addWidget(self.chart_average)
        self.best_label = _label("", "statsMuted")
        self.best_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        heading.addWidget(self.best_label, 1)
        column.addLayout(heading)
        self.bars = BarChart(96, tone="accent")
        column.addWidget(self.bars)

        rule = QFrame()
        rule.setObjectName("statsRule")
        rule.setFixedHeight(1)
        column.addWidget(rule)
        self.saved_card = StatCard("Time saved")
        self.saved_value = self.saved_card.value_label
        self.saved_detail = self.saved_card.detail_label
        self.pace_card = StatCard("Speaking pace")
        self.dictations_card = StatCard("Dictations")
        self.streak_card = StatCard("Day streak")
        self.cards = [self.saved_card, self.pace_card, self.dictations_card, self.streak_card]
        self._card_grid = QGridLayout()
        self._card_grid.setContentsMargins(0, 2, 0, 0)
        self._card_grid.setHorizontalSpacing(14)
        self._card_grid.setVerticalSpacing(12)
        column.addLayout(self._card_grid)
        return frame

    def _build_features(self) -> QFrame:
        frame, column, heading, self.features_title = _section("Across OpenWhisper")
        # The rows pad their text by 8 for the hover wash, so the section
        # gives up 8 on the left and the heading takes it back: text lines up.
        margins = column.contentsMargins()
        column.setContentsMargins(margins.left() - 8, margins.top(), margins.right(), margins.bottom())
        heading.setContentsMargins(8, 0, 0, 0)
        self.features_grid = QGridLayout()
        self.features_grid.setContentsMargins(0, 0, 0, 0)
        self.features_grid.setHorizontalSpacing(12)
        self.features_grid.setVerticalSpacing(2)
        self.features_grid.setColumnStretch(0, 1)
        column.addLayout(self.features_grid)
        return frame

    def _build_rhythm(self) -> QFrame:
        frame, column, _heading, self.rhythm_title = _section("When you dictate")
        self.hour_label = _label("", "statsInsight")
        column.addWidget(self.hour_label)
        self.rhythm = HourGrid()
        column.addWidget(self.rhythm)
        column.addStretch()
        return frame

    def _build_apps(self) -> QFrame:
        frame, column, _heading, self.apps_title = _section("Top apps")
        self.apps_grid = QGridLayout()
        self.apps_grid.setContentsMargins(0, 0, 0, 0)
        self.apps_grid.setHorizontalSpacing(10)
        self.apps_grid.setVerticalSpacing(10)
        self.apps_grid.setColumnStretch(1, 1)
        column.addLayout(self.apps_grid)
        self.no_apps_label = WrappedLabel("Apps show up here as you dictate into them.")
        self.no_apps_label.setObjectName("statsMuted")
        column.addWidget(self.no_apps_label)
        column.addStretch()
        return frame

    def _build_breakdown(self) -> QFrame:
        frame, column, heading, self.breakdown_title = _section("How your words break down")
        self.cleanup_label = _label("", "statsMuted")
        self.cleanup_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cleanup_label.setToolTip("Words AI cleanup replaced, added or removed")
        heading.addWidget(self.cleanup_label, 1)
        self.category_breakdown = _Breakdown("Kind of app", column)
        self.cleanup_breakdown = _Breakdown("AI cleanup", column)
        self.language_breakdown = _Breakdown("Language", column)
        return frame

    def _build_activity(self) -> QFrame:
        frame, column, heading, self.activity_title = _section("Activity")
        self.active_days_label = _label("", "statsMuted")
        self.active_days_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        heading.addWidget(self.active_days_label, 1)
        self.activity = ActivityMap()
        column.addWidget(self.activity)
        milestone = QHBoxLayout()
        milestone.setSpacing(8)
        self.milestone_label = _label("", "statsHeroDetail")
        milestone.addWidget(self.milestone_label, 1)
        self.milestone_left = _label("", "statsHeroDetail", eliding=False)
        self.milestone_left.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        milestone.addWidget(self.milestone_left)
        column.addLayout(milestone)
        self.milestone_bar = ShareBar(0.0, tone="accent", height=6)
        column.addWidget(self.milestone_bar)
        return frame

    def _set_wide(self, wide: bool) -> None:
        if wide == self._wide:
            return
        self._wide = wide
        columns = 4 if wide else 2
        for card in self.cards:
            self._card_grid.removeWidget(card)
        for index, card in enumerate(self.cards):
            self._card_grid.addWidget(card, *divmod(index, columns))
        for col in range(4):
            self._card_grid.setColumnStretch(col, 1 if col < columns else 0)
        live_columns = 3 if wide else 2
        for card in self._live_cards:
            self._live_card_grid.removeWidget(card)
        for index, card in enumerate(self._live_cards):
            self._live_card_grid.addWidget(card, *divmod(index, live_columns))
        for col in range(3):
            self._live_card_grid.setColumnStretch(col, 1 if col < live_columns else 0)
        for section in self._pairs:
            self._pair_grid.removeWidget(section)
        for index, section in enumerate(self._pairs):
            self._pair_grid.addWidget(section, *((0, index) if wide else (index, 0)))
        for col in range(2):
            self._pair_grid.setColumnStretch(col, 1 if wide or col == 0 else 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        scale = current_ui_font_scale()
        self._set_wide(self.width() >= _WIDE_WIDTH * scale)
        row_dir = (
            QBoxLayout.Direction.LeftToRight if self.width() >= _HERO_ROW_WIDTH * scale
            else QBoxLayout.Direction.TopToBottom
        )
        self._hero_row.setDirection(row_dir)
        self._live_head_row.setDirection(row_dir)

    def bind_remote_service(self, service) -> None:
        self._remote_service = service

    # ---- scope & host mode toggle ----

    def set_scope(self, scope: str, *, user_initiated: bool = True) -> None:
        if scope not in ("local", "host"):
            return
        if self._client_only and scope == "host":
            return
        if user_initiated:
            self._user_picked_scope = True
        self.scope_key = scope
        self._sync_scope_chrome()
        self._render_active_scope()

    def _choose_scope(self, index: int) -> None:
        if 0 <= index < len(_SCOPES):
            self.set_scope(_SCOPES[index][0], user_initiated=True)

    def _sync_primary_host_switch(self) -> None:
        enabled = _is_host_mode_setting()
        self._syncing_host_switch = True
        try:
            self.primary_host_switch.setChecked(enabled)
        finally:
            self._syncing_host_switch = False
        set_style_property(self.host_mode_bar, "active", enabled)

    def _sync_scope_chrome(self) -> None:
        index = 1 if self.scope_key == "host" else 0
        self.scope_bar.setCurrentIndex(index)
        is_host = self.scope_key == "host"
        if is_host:
            self.intro_label.setText(
                "What this computer has served to paired computers, kept across restarts."
            )
            self.reset_button.setText("Reset host stats…")
            self.reset_button.setToolTip(
                "Start host counts over; local stats, history, and client records stay as they are"
            )
        else:
            self.intro_label.setText(
                "What you do with OpenWhisper, counted and kept on this computer."
            )
            self.reset_button.setText("Reset stats…")
            self.reset_button.setToolTip(
                "Start your counts over; History and meetings stay as they are"
            )
        self._sync_primary_host_switch()
        self.host_mode_bar.setVisible(not self._client_only and is_host)
        self._sync_empty_page()

    def _sync_empty_page(self) -> None:
        if self.scope_key == "host":
            self.empty_icon.setPixmap(design_icon("server-blue.svg").pixmap(22, 22))
            self.empty_title.setText("No host activity counted yet")
            self.empty_text.setText(
                "Turn on sharing in Host Mode or Settings → Remote engine. "
                "Requests and stored records from paired computers show up here and stay saved across restarts."
            )
            self.empty_action_button.setVisible(not self._client_only)
        else:
            self.empty_icon.setPixmap(tabler_icon("microphone-blue.svg").pixmap(22, 22))
            self.empty_title.setText("Nothing to count yet")
            self.empty_text.setText(
                "Dictate something, record a meeting or transcribe a file, and it shows up here."
            )
            self.empty_action_button.hide()

    def _on_primary_host_toggled(self, checked: bool) -> None:
        if self._syncing_host_switch:
            return
        set_style_property(self.host_mode_bar, "active", checked)
        if self.receivers(self.host_mode_toggled) > 0:
            self.host_mode_toggled.emit(checked)
        else:
            try:
                from services.settings import SettingsKey, settings_manager

                settings_manager.save_setting(SettingsKey.HOST_MODE, bool(checked))
            except Exception:
                logger.warning("Could not save host mode preference", exc_info=True)

    # ---- data ----

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            self._sync_primary_host_switch()
            self.reload()

    def _on_recorded(self) -> None:
        if self.isVisible():
            self._refresh.start()

    def reload(self) -> None:
        """Count again on a worker; an older count that finishes later is dropped."""
        self._token = next(_tokens)
        if self.summary is None and self.host_summary is None:
            self.pages.setCurrentIndex(0)
        service = self._remote_service
        _run(lambda: _load_all(service), self._token)

    def _apply(self, token: int, payload, error: str) -> None:
        if token != self._token:
            return
        if error:
            self.loading_label.setText("Stats couldn't be counted right now.")
            self.pages.setCurrentIndex(0)
            active = self._active_summary()
            self.reset_button.setEnabled(bool(active and active.entries))
            return
        if isinstance(payload, _StatsBundle):
            self.summary = payload.local
            self.host_summary = payload.host
            self.host_telemetry = payload.telemetry
        else:
            # Backwards compatibility for tests emitting a plain StatsSummary directly.
            self.summary = payload
            if self.host_summary is None:
                self.host_summary = _host_stats().HostStatsSummary()

        if not self._user_picked_scope and not self._client_only:
            if _is_host_mode_setting():
                self.scope_key = "host"
            elif (
                self.summary is not None
                and self.summary.entries == 0
                and self.host_summary is not None
                and self.host_summary.entries > 0
            ):
                self.scope_key = "host"
            else:
                self.scope_key = "local"

        self._sync_scope_chrome()
        self._render_active_scope()

    def _active_summary(self):
        return self.host_summary if self.scope_key == "host" else self.summary

    def _render_active_scope(self) -> None:
        active = self._active_summary()
        if active is None:
            self.reset_button.setEnabled(False)
            self.pages.setCurrentIndex(0)
            return
        self.reset_button.setEnabled(bool(active.entries))
        if not active.entries:
            self._sync_empty_page()
            self.pages.setCurrentIndex(1)
            return
        if self.scope_key == "host":
            self._show_host(active)
        else:
            self._show(active)
        self.pages.setCurrentIndex(2)

    def _choose_period(self, index: int) -> None:
        self.period_key = _stats().PERIODS[index][0]
        active = self._active_summary()
        if active is not None and active.entries:
            if self.scope_key == "host":
                self._show_host(active)
            else:
                self._show(active)

    # ---- local view rendering ----

    def _show(self, summary) -> None:
        period = summary.period(self.period_key)
        self.host_live_section.hide()
        self.client_telemetry_section.hide()
        self.client_telemetry_rows = []
        self.saved_card.set_caption("Time saved")
        self.pace_card.set_caption("Speaking pace")
        self.dictations_card.set_caption("Dictations")
        self.streak_card.set_caption("Day streak")
        self.features_title.setText("Across OpenWhisper")
        self.rhythm_title.setText("When you dictate")
        self.apps_title.setText("Top apps")
        self.no_apps_label.setText("Apps show up here as you dictate into them.")
        self.breakdown_title.setText("How your words break down")
        self.cleanup_label.setToolTip("Words AI cleanup replaced, added or removed")
        self.category_breakdown.set_caption("Kind of app")
        self.cleanup_breakdown.set_caption("AI cleanup")
        self.language_breakdown.set_caption("Language")
        self.activity_title.setText("Activity")

        self._show_hero(summary, period)
        self._show_cards(summary, period)
        bars = self._show_chart(period)
        self._show_features(summary, period, bars)
        self._show_rhythm(period)
        self._show_apps(period)
        self._show_breakdown(period)
        self._show_activity(summary)

    def _show_hero(self, summary, period) -> None:
        self.hero_caption.setText(f"Dictated · {_PERIOD_TEXT[period.key][1].lower()}")
        self.hero_value.setText(words_text(period.words))
        chip, tone = _trend(period, summary.first_day)
        self.trend_chip.setText(chip)
        self.trend_chip.setVisible(bool(chip))
        set_style_property(self.trend_chip, "tone", tone or "flat")
        total = summary.words_all_time
        goal = _stats().next_milestone(total)
        self.milestone_label.setText(f"Next milestone: {goal:,} words")
        self.milestone_left.setText(f"{goal - total:,} to go")
        self.milestone_bar.set_fraction(total / goal)
        self.milestone_bar.setToolTip(f"{total:,} of {goal:,} words dictated, all time")

    def _show_cards(self, summary, period) -> None:
        typing = _stats().TYPING_WPM
        saved_tip = f"Typing these words at {typing} words a minute, less the time you spent saying them"
        if period.minutes_saved:
            self.saved_card.set_values(
                _duration(period.minutes_saved), f"vs typing at {typing} wpm", saved_tip
            )
        else:
            self.saved_card.set_values("—", "Shows after a longer dictation", saved_tip)
        if period.average_wpm:
            faster = period.average_wpm / typing
            self.pace_card.set_values(
                f"{round(period.average_wpm):,} wpm",
                f"{faster:.1f}× faster than typing" if faster >= 1.1 else "Your speaking pace",
                "Words per minute of recording, pauses included",
            )
        else:
            self.pace_card.set_values("—", "Shows after a longer dictation")
        self.dictations_card.set_values(
            f"{period.dictations:,}",
            f"{round(period.words / period.dictations):,} words each" if period.dictations
            else "None in this span",
        )
        self.streak_card.set_values(
            _days(summary.day_streak), _streak_detail(summary),
            f"Days in a row with a dictation; your longest is {_days(summary.longest_streak)}",
        )

    def _show_chart(self, period) -> list[Bar]:
        if period.days is None:
            unit, bars = "month", _month_bars(period)
            name = f"Words per month, last {len(bars)} months"
        else:
            unit, bars = "day", _day_bars(period)
            name = f"Words per day, last {_days(len(bars))}"
        self.chart_title.setText(f"Words per {unit}")
        average = sum(bar.words for bar in bars) / len(bars) if bars else 0.0
        self.chart_average.setText(f"· avg {round(average):,}" if average else "")
        self.bars.set_bars(bars, name, highlight=len(bars) - 1, average=average, value_text=words_text)
        best = max(bars, key=lambda bar: bar.words, default=None)
        self.best_label.setText(
            f"Best {unit}: {best.name} · {words_text(best.words)}" if best and best.words
            else "No words yet"
        )
        return bars

    def _show_features(self, summary, period, bars: list[Bar]) -> None:
        """A row per feature ever used: its count for the span, a detail and a trend."""
        _clear(self.features_grid)
        self.feature_rows = []
        ever = summary.period("all")
        for key in _stats().FEATURES:
            if not ever.feature(key).count:
                continue
            feature = period.feature(key)
            name, detail = _feature_text(feature)
            if not feature.count:
                detail = "None in this span"
            row = len(self.feature_rows)
            opener = FeatureRow(key, name, detail)
            opener.clicked.connect(lambda key=key: self.feature_requested.emit(key))
            self.features_grid.addWidget(opener, row, 0)
            trend = BarChart(22, tone="accent", value_text=_TREND_TEXT[key])
            trend.setFixedWidth(round(72 * current_ui_font_scale()))
            trend.set_bars(
                [Bar(bar.name, count) for bar, count in zip(bars, feature.trend)],
                f"{name} over this span",
            )
            self.features_grid.addWidget(trend, row, 1, Qt.AlignmentFlag.AlignVCenter)
            self.feature_rows.append((key, name, detail))
        self.features_section.setVisible(bool(self.feature_rows))

    def _show_rhythm(self, period) -> None:
        self.rhythm.set_grid(period.grid, value_text=words_text)
        peak = self.rhythm.peak()
        if peak is None:
            self.hour_label.setText("Nothing dictated in this span yet")
            return
        weekday, hour = peak
        self.hour_label.setText(f"Most on {WEEKDAYS[weekday]:%A}s around {hour_text(hour)}")

    def _show_apps(self, period) -> None:
        _clear(self.apps_grid)
        apps = period.top_apps
        self.app_rows = list(apps)
        peak = max((words for _name, words in apps), default=0)
        for row, (name, words) in enumerate(apps):
            label = _label(name, "statsAppName")
            label.setMinimumWidth(50)
            self.apps_grid.addWidget(label, row, 0)
            self.apps_grid.addWidget(ShareBar(words / peak if peak else 0.0, tone="accent"), row, 1,
                                     Qt.AlignmentFlag.AlignVCenter)
            count = _label(f"{words:,}", "statsAppWords", eliding=False)
            count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.apps_grid.addWidget(count, row, 2)
            share = round(words * 100 / period.words) if period.words else 0
            percent = _label(f"{share}%", "statsAppShare", eliding=False)
            percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            percent.setToolTip(f"{share}% of the words you dictated in this span")
            self.apps_grid.addWidget(percent, row, 3)
        self.apps_grid.setColumnMinimumWidth(0, round(70 * current_ui_font_scale()))
        self.apps_grid.setColumnMinimumWidth(3, self.fontMetrics().horizontalAdvance("100%"))
        self.no_apps_label.setVisible(not apps)

    def _show_breakdown(self, period) -> None:
        shown = [
            self.category_breakdown.show(
                period.categories, lambda key: _CATEGORY_TEXT.get(key, key.title())),
            self.cleanup_breakdown.show(
                period.cleanup_levels, lambda key: _CLEANUP_TEXT.get(key, key.title())),
            # One language says nothing a share bar could show.
            self.language_breakdown.show(period.languages, _language_text, least=2),
        ]
        changed = period.words_cleaned_up
        self.cleanup_label.setText(f"AI cleanup changed {words_text(changed)}" if changed else "")
        self.breakdown_section.setVisible(any(shown) or bool(changed))

    def _show_activity(self, summary) -> None:
        self.activity.set_days(summary.activity, value_text=words_text)
        active = sum(1 for _day, words in summary.activity if words)
        self.active_days_label.setText(
            f"{active} active {'day' if active == 1 else 'days'} this past year"
        )

    # ---- host view rendering ----

    def _show_host(self, summary) -> None:
        period = summary.period(self.period_key)
        self.saved_card.set_caption("Requests served")
        self.pace_card.set_caption("Audio processed")
        self.dictations_card.set_caption("Decode speed")
        self.streak_card.set_caption("Host streak")
        self.features_title.setText("Services provided")
        self.rhythm_title.setText("When clients use this host")
        self.apps_title.setText("Paired computers")
        self.no_apps_label.setText("Paired computers show up here as they use this host.")
        self.breakdown_title.setText("How host work breaks down")
        self.cleanup_label.setToolTip("Total compute time spent serving paired computers in this span")
        self.category_breakdown.set_caption("Services")
        self.cleanup_breakdown.set_caption("Speech engine")
        self.language_breakdown.set_caption("Language")
        self.activity_title.setText("Host activity")

        use_words = period.bars_unit == "words"
        formatter = words_text if use_words else _requests_text

        self._show_host_live()
        self._show_host_hero(summary, period, use_words, formatter)
        self._show_host_cards(summary, period)
        bars = self._show_host_chart(period, use_words, formatter)
        self._show_host_services(summary, period, bars)
        self._show_host_rhythm(period, formatter)
        self._show_host_clients(period)
        self._show_host_client_telemetry(period)
        self._show_host_breakdown(period)
        self._show_host_activity(summary)

    def _show_host_live(self) -> None:
        tel = self.host_telemetry
        if tel is None:
            self.host_live_section.hide()
            return
        self.host_live_section.show()
        if tel.sharing_error:
            self.host_live_dot.set_status(EngineStatus.ATTENTION)
            self.host_live_dot.set_busy(False)
            self.host_live_title.setText("Host sharing error")
            self.host_live_chip.setText("Needs attention")
            set_style_property(self.host_live_chip, "tone", "error")
        elif tel.sharing_running:
            self.host_live_dot.set_status(EngineStatus.READY)
            self.host_live_dot.set_busy(tel.busy_count > 0)
            engine = tel.engine_label or "speech engine"
            dev = f" · {tel.engine_device.upper()}" if tel.engine_device else ""
            self.host_live_title.setText(f"Sharing {engine}{dev}")
            pill_parts = []
            if tel.uptime_seconds >= 1:
                pill_parts.append(f"Up {_duration_seconds(tel.uptime_seconds)}")
            if tel.busy_count > 0:
                pill_parts.append("Transcribing…")
            elif tel.connected_count > 0:
                pill_parts.append(f"{tel.connected_count} connected")
            else:
                pill_parts.append("Online")
            self.host_live_chip.setText(" · ".join(pill_parts))
            set_style_property(self.host_live_chip, "tone", "on")
        else:
            self.host_live_dot.set_status(EngineStatus.UNKNOWN)
            self.host_live_dot.set_busy(False)
            self.host_live_title.setText("Host sharing is off")
            self.host_live_chip.setText("Offline")
            set_style_property(self.host_live_chip, "tone", "flat")

        # Card 1: Live session
        if tel.connected_names:
            conn_detail = ", ".join(tel.connected_names)
        elif tel.sharing_running:
            conn_detail = f"{tel.paired_count} paired · none connected" if tel.paired_count else "Waiting for clients"
        else:
            conn_detail = "Sharing is off"
        session_val = (
            _count(tel.session_transcriptions, "transcription")
            if tel.session_transcriptions
            else ("Online" if tel.sharing_running else "Offline")
        )
        if tel.session_errors:
            conn_detail = f"{conn_detail} · {tel.session_errors} failed"
        self.live_session_card.set_values(
            session_val,
            conn_detail,
            "Transcriptions served since sharing started in this session",
        )

        # Card 2: Client storage
        storage_val = format_file_size(tel.client_records_bytes) if tel.client_records_bytes else "0 B"
        rec_phrase = _count(tel.total_client_records, "record") if tel.total_client_records else "No records stored"
        if tel.host_quota_bytes > 0:
            pct = round((tel.host_quota_ratio or 0.0) * 100)
            storage_detail = f"{rec_phrase} · {pct}% of {format_file_size(tel.host_quota_bytes)}"
            self.live_quota_bar.tone = "warning" if (tel.host_quota_ratio or 0.0) >= 0.85 else "accent"
            self.live_quota_bar.set_fraction(tel.host_quota_ratio or 0.0)
            self.live_quota_bar.setToolTip(
                f"{storage_val} of {format_file_size(tel.host_quota_bytes)} host storage limit used"
            )
            self.live_quota_bar.show()
        else:
            storage_detail = rec_phrase
            self.live_quota_bar.hide()
        self.live_storage_card.set_values(
            storage_val,
            storage_detail,
            "Disk space used on this host by paired computers' stored records",
        )

        # Card 3: Free disk
        if tel.usable_free_bytes > 0:
            disk_detail = (
                "Low disk space" if tel.low_space_warning else "Usable on host drive"
            )
            self.live_disk_card.set_values(
                format_file_size(tel.usable_free_bytes),
                disk_detail,
                "Free disk space available for paired client records (after safety reserve)",
            )
        else:
            self.live_disk_card.set_values("—", "Host drive capacity")

    def _show_host_client_telemetry(self, period) -> None:
        _clear(self.client_telemetry_grid)
        self.client_telemetry_rows = []
        clients = period.top_clients
        if not clients:
            self.client_telemetry_section.hide()
            return
        tel = self.host_telemetry
        has_storage = tel is not None
        self.client_telemetry_title.setText(
            "Client performance & storage" if has_storage else "Client performance"
        )
        connected_lower = {n.casefold() for n in (tel.connected_names if tel else ())}
        for row_idx, client in enumerate(clients):
            parts = [_requests_text(client.requests)]
            if client.speed_ratio > 0:
                parts.append(
                    f"{_speed_text(client.speed_ratio)} decode "
                    f"({_quick_seconds(client.average_decode_seconds)} avg)"
                )
            elif client.average_request_seconds > 0:
                parts.append(f"avg {_quick_seconds(client.average_request_seconds)}")
            if client.audio_seconds >= 0.5:
                parts.append(f"{_duration_seconds(client.audio_seconds)} audio")
            if tel is not None:
                stored = tel.storage_for(client.device_id, client.name)
                if stored is not None and (stored[0] > 0 or stored[1] > 0):
                    rec_count, rec_bytes = stored
                    parts.append(
                        f"{format_file_size(rec_bytes)} stored ({_count(rec_count, 'record')})"
                    )
            if client.failed_requests:
                parts.append(f"{client.failed_requests:,} failed")
            detail = " · ".join(parts)
            is_connected = client.name.casefold() in connected_lower
            last_text = _last_active_text(client.last_active)
            item = ClientTelemetryRow(
                client.name,
                detail,
                connected=is_connected,
                last_active=last_text,
            )
            item.clicked.connect(lambda: self.feature_requested.emit("host:record_stored"))
            self.client_telemetry_grid.addWidget(item, row_idx, 0)
            self.client_telemetry_rows.append((client.name, detail))
        self.client_telemetry_section.setVisible(bool(self.client_telemetry_rows))

    def _show_host_hero(self, summary, period, use_words: bool, formatter) -> None:
        self.hero_caption.setText(f"Served as host · {_PERIOD_TEXT[period.key][1].lower()}")
        headline = period.words if use_words else period.requests
        prev = period.previous_words if use_words else period.previous_requests
        self.hero_value.setText(formatter(headline))
        chip, tone = _trend_values(headline, prev, period.key, period.days, summary.first_day)
        self.trend_chip.setText(chip)
        self.trend_chip.setVisible(bool(chip))
        set_style_property(self.trend_chip, "tone", tone or "flat")

        if summary.words_all_time > 0:
            total = summary.words_all_time
            goal = _host_stats().next_milestone(total)
            self.milestone_label.setText(f"Next host milestone: {goal:,} words")
            self.milestone_left.setText(f"{goal - total:,} to go")
            self.milestone_bar.set_fraction(total / goal)
            self.milestone_bar.setToolTip(f"{total:,} of {goal:,} words served to paired computers, all time")
        else:
            total = summary.requests_all_time
            goal = _host_stats().next_milestone(total)
            self.milestone_label.setText(f"Next host milestone: {goal:,} requests")
            self.milestone_left.setText(f"{goal - total:,} to go")
            self.milestone_bar.set_fraction(total / goal if goal else 0.0)
            self.milestone_bar.setToolTip(f"{total:,} of {goal:,} requests served to paired computers, all time")

    def _show_host_cards(self, summary, period) -> None:
        # Card 1: Requests served
        req_parts = []
        if period.transcriptions and period.ai_requests:
            req_parts.append(f"{period.transcriptions:,} speech · {period.ai_requests:,} AI")
        elif period.transcriptions and period.words:
            req_parts.append(f"avg {round(period.words / period.transcriptions):,} words each")
        elif period.requests:
            req_parts.append("served cleanly" if not period.failed_requests else "")
        else:
            req_parts.append("None in this span")
        if period.failed_requests:
            req_parts.append(f"{period.failed_requests:,} failed")
        req_detail = " · ".join(part for part in req_parts if part)
        self.saved_card.set_values(
            f"{period.requests:,}",
            req_detail,
            "Completed requests handled by this host for paired computers",
        )

        # Card 2: Audio processed
        if period.audio_seconds > 0:
            compute_detail = (
                f"{_duration_seconds(period.host_seconds)} of host compute"
                if period.host_seconds > 0
                else (
                    f"avg {_duration_seconds(period.audio_seconds / period.transcriptions)} each"
                    if period.transcriptions else "Transcribed for clients"
                )
            )
            self.pace_card.set_values(
                _duration_seconds(period.audio_seconds),
                compute_detail,
                "Total audio length transcribed or decoded by this host",
            )
        elif period.host_seconds > 0:
            self.pace_card.set_values(
                _duration_seconds(period.host_seconds),
                "Host compute time",
                "Time spent running AI and host tasks for paired computers",
            )
        else:
            self.pace_card.set_values("—", "Shows after audio is served")

        # Card 3: Decode speed
        ratio = period.speed_ratio
        if ratio > 0:
            speed_str = _speed_text(ratio)
            avg_decode = _quick_seconds(period.average_decode_seconds)
            self.dictations_card.set_values(
                speed_str,
                f"{avg_decode} per transcription",
                f"Each second of host decoding covered {speed_str.rstrip('×')} seconds of audio",
            )
        else:
            self.dictations_card.set_values("—", "Shows after a transcription")

        # Card 4: Host streak
        self.streak_card.set_values(
            _days(summary.day_streak),
            _host_streak_detail(summary),
            f"Days in a row serving paired computers; your longest is {_days(summary.longest_streak)}",
        )

    def _show_host_chart(self, period, use_words: bool, formatter) -> list[Bar]:
        metric = "Words served" if use_words else "Requests served"
        if period.days is None:
            unit, bars = "month", _month_bars(period)
            name = f"{metric} per month, last {len(bars)} months"
        else:
            unit, bars = "day", _day_bars(period)
            name = f"{metric} per day, last {_days(len(bars))}"
        self.chart_title.setText(f"{metric} per {unit}")
        average = sum(bar.words for bar in bars) / len(bars) if bars else 0.0
        self.chart_average.setText(f"· avg {round(average):,}" if average else "")
        self.bars.set_bars(bars, name, highlight=len(bars) - 1, average=average, value_text=formatter)
        best = max(bars, key=lambda bar: bar.words, default=None)
        empty_best = "No words served yet" if use_words else "No requests yet"
        self.best_label.setText(
            f"Best {unit}: {best.name} · {formatter(best.words)}" if best and best.words
            else empty_best
        )
        return bars

    def _show_host_services(self, summary, period, bars: list[Bar]) -> None:
        _clear(self.features_grid)
        self.feature_rows = []
        ever = summary.period("all")
        for key in _host_stats().SERVICE_KEYS:
            if not ever.service(key).count:
                continue
            service = period.service(key)
            name, detail = _host_service_text(service)
            if not service.count:
                detail = "None in this span"
            row = len(self.feature_rows)
            feature_key = f"host:{key}"
            opener = FeatureRow(feature_key, name, detail)
            opener.clicked.connect(lambda fk=feature_key: self.feature_requested.emit(fk))
            self.features_grid.addWidget(opener, row, 0)
            trend = BarChart(22, tone="accent", value_text=_TREND_TEXT.get(key, _requests_text))
            trend.setFixedWidth(round(72 * current_ui_font_scale()))
            trend.set_bars(
                [Bar(bar.name, count) for bar, count in zip(bars, service.trend)],
                f"{name} over this span",
            )
            self.features_grid.addWidget(trend, row, 1, Qt.AlignmentFlag.AlignVCenter)
            self.feature_rows.append((feature_key, name, detail))
        self.features_section.setVisible(bool(self.feature_rows))

    def _show_host_rhythm(self, period, formatter) -> None:
        self.rhythm.set_grid(period.grid, value_text=formatter)
        peak = self.rhythm.peak()
        if peak is None:
            self.hour_label.setText("Nothing served in this span yet")
            return
        weekday, hour = peak
        self.hour_label.setText(f"Busiest on {WEEKDAYS[weekday]:%A}s around {hour_text(hour)}")

    def _show_host_clients(self, period) -> None:
        _clear(self.apps_grid)
        clients = period.top_clients
        use_words = period.words > 0
        self.app_rows = [
            (client.name, client.words if use_words else client.requests) for client in clients
        ]
        total = period.words if use_words else period.requests
        peak = max((val for _name, val in self.app_rows), default=0)
        for row, client in enumerate(clients):
            value = client.words if use_words else client.requests
            label = _label(client.name, "statsAppName")
            label.setMinimumWidth(50)
            tip_parts = [_requests_text(client.requests)]
            if client.words:
                tip_parts.append(words_text(client.words))
            if client.audio_seconds >= 0.5:
                tip_parts.append(f"{_duration_seconds(client.audio_seconds)} of audio")
            tooltip = f"{client.name}: " + " · ".join(tip_parts)
            label.setToolTip(tooltip)
            self.apps_grid.addWidget(label, row, 0)
            bar = ShareBar(value / peak if peak else 0.0, tone="accent")
            bar.setToolTip(tooltip)
            self.apps_grid.addWidget(bar, row, 1, Qt.AlignmentFlag.AlignVCenter)
            count = _label(f"{value:,}", "statsAppWords", eliding=False)
            count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            count.setToolTip(tooltip)
            self.apps_grid.addWidget(count, row, 2)
            share = round(value * 100 / total) if total else 0
            percent = _label(f"{share}%", "statsAppShare", eliding=False)
            percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            percent.setToolTip(f"{share}% of host {'words' if use_words else 'requests'} in this span")
            self.apps_grid.addWidget(percent, row, 3)
        self.apps_grid.setColumnMinimumWidth(0, round(70 * current_ui_font_scale()))
        self.apps_grid.setColumnMinimumWidth(3, self.fontMetrics().horizontalAdvance("100%"))
        self.no_apps_label.setVisible(not clients)

    def _show_host_breakdown(self, period) -> None:
        shown = [
            self.category_breakdown.show(
                period.service_shares,
                lambda key: _HOST_SERVICE_SHORT.get(key, key.replace("_", " ").title()),
                least=2,
                value_text=_requests_text,
            ),
            self.cleanup_breakdown.show(
                period.engine_shares,
                lambda key: key or "Unknown engine",
                least=1,
                value_text=_requests_text,
            ),
            self.language_breakdown.show(
                period.language_shares,
                _language_text,
                least=2,
                value_text=_requests_text,
            ),
        ]
        compute = _duration_seconds(period.host_seconds) if period.host_seconds >= 0.5 else ""
        self.cleanup_label.setText(f"{compute} total host compute" if compute else "")
        self.breakdown_section.setVisible(any(shown) or bool(compute))

    def _show_host_activity(self, summary) -> None:
        formatter = words_text if summary.activity_unit == "words" else _requests_text
        self.activity.set_days(summary.activity, value_text=formatter)
        active = sum(1 for _day, value in summary.activity if value)
        self.active_days_label.setText(
            f"{active} active {'day' if active == 1 else 'days'} this past year"
        )

    # ---- reset ----

    def confirm_reset(self) -> None:
        is_host = self.scope_key == "host"
        if is_host:
            title = "Reset host stats"
            prompt = (
                "Reset your host stats?\n\n"
                "Every host count here starts over. Your local stats, history, "
                "and stored client records aren't changed."
            )
        else:
            title = "Reset stats"
            prompt = (
                "Reset your stats?\n\nEvery count here starts over. "
                "History and your meetings aren't changed."
            )
        reply = QMessageBox.question(
            self,
            title,
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._token = next(_tokens)
        self.reset_button.setEnabled(False)

        def work():
            if is_host:
                _host_stats().reset()
            else:
                _stats().reset()
            return _load_all(self._remote_service)

        _run(work, self._token)


def _clear(grid: QGridLayout) -> None:
    while grid.count():
        item = grid.takeAt(0)
        if item.widget() is not None:
            # Hidden now: switching periods draws the new rows before this is deleted.
            item.widget().hide()
            item.widget().deleteLater()


def _run(work, token: int) -> None:
    loaded = _relay().loaded

    def run() -> None:
        try:
            result, error = work(), ""
        except Exception as exc:
            logger.exception("Could not load stats")
            result, error = None, str(exc) or type(exc).__name__
        loaded.emit(token, result, error)

    threading.Thread(target=run, name="stats-load", daemon=True).start()


#: The one Stats window, kept while it is closed so reopening is instant.
_window: Optional[StatsDialog] = None


def show_stats(ui, *, scope: Optional[str] = None) -> None:
    """Open the Stats window, or raise it when it is already open."""
    global _window
    dialog = _window
    main_window = getattr(ui, "main_window", None)
    remote_service = getattr(ui, "remote_engine", None)
    effective_scope = scope
    if effective_scope is None and main_window is not None and getattr(main_window, "host_mode", False):
        effective_scope = "host"
    if dialog is None or sip.isdeleted(dialog):
        dialog = _window = StatsDialog(
            main_window, initial_scope=effective_scope, remote_service=remote_service
        )
        opener = getattr(ui, "open_stats_feature", None)
        if callable(opener):
            dialog.feature_requested.connect(opener)
        toggle_host = getattr(ui, "set_host_mode", None)
        if callable(toggle_host):
            dialog.host_mode_toggled.connect(toggle_host)
    else:
        if remote_service is not None:
            dialog.bind_remote_service(remote_service)
        if effective_scope in ("local", "host"):
            dialog.set_scope(effective_scope, user_initiated=bool(scope))
    if dialog.isVisible():
        dialog._sync_primary_host_switch()
        dialog.reload()
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
