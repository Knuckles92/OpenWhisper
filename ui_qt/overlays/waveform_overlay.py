import logging
import math
import sys
import time
from typing import Callable, Optional, List
from PyQt6.QtWidgets import QApplication, QWidget
from PyQt6.QtCore import Qt, QTimer, QRect, QRectF, pyqtSignal, QPoint, QPointF
from PyQt6.QtGui import (
    QPainter, QPainterPath, QColor, QPen,
    QFont, QFontMetrics, QFontMetricsF, QCursor, QTextLayout, QLinearGradient
)
from config import config
from services.settings import (
    resolve_recording_overlay_clock,
    resolve_recording_overlay_dot,
    resolve_recording_overlay_look,
    resolve_recording_overlay_text,
    resolve_streaming_overlay_font_size,
    resolve_streaming_overlay_layout,
    settings_manager,
    StreamingOverlayLayout,
)
from ui_qt.utils.drag_move import DragToMove
from ui_qt.utils.overlay_position import (
    clamp_rect_to_available,
    max_height_for_anchor,
    preferred_overlay_position,
)
from ui_qt.overlays import live_recording, moments, recording_looks, tidy_lines
from ui_qt.snap import macos
from ui_qt.utils.palette import token_color
from ui_qt.waveform_styles import Particle, ParticleStyle, round_pen
from ui_qt.widgets.buttons import hide_hotkey_hint, show_hotkey_hint
from ui_qt.utils.font_scale import scaled_font

logger = logging.getLogger(__name__)

CAPTION_MS = 2500
#: Extra reading time per character of a notice, on top of CAPTION_MS.
_NOTICE_MS_PER_CHAR = 25
_LANGUAGE_FLASH_S = 0.6
_BADGE_HEIGHT = 18
_BADGE_MARGIN = 9
_ACTION_LABELS = {
    "stop": "Stop and transcribe", "cancel": "Cancel dictation",
    "copy": "Copy preview", "copy_final": "Copy final text",
    "snap": "Capture step", "pause": "Pause walkthrough",
    "resume": "Resume walkthrough", "finish": "Finish walkthrough",
}
#: Share one column across recording, transcription and delivery.
_CANCEL_STRIP = 44
_CANCEL_SLIDE_S = 0.25
#: Its distance from the screen's corner while a walkthrough records or a snap is open.
_PARK_MARGIN = 16
#: How fast a finish runs in each stage; the step to Transcribing eases up.
_WORK_RATES = {"processing": 1.0, "transcribing": 1.7}
_WORK_EASE_S = 0.3
#: How quickly the decode-position bar closes on a new report.
_POSITION_EASE_S = 0.15
#: What the last decoded second counts as. Whisper can work on well after it,
#: and a bar resting at 99% reads as stuck.
_DECODE_SHARE = 0.96
#: The stage label's crossfade, and the fade out when the text lands.
_LABEL_CROSSFADE_S = 0.28
_FADE_OUT_S = 0.25
_WORK_LABELS = {"processing": "Processing...", "transcribing": "Transcribing..."}
#: How long the look's finish takes to give way to Cleaning up's lines.
_HANDOFF_S = 0.45
#: How tall a look draws in the compact overlay, above its label row.
_LOOK_HEIGHT = 56.0
#: The live preview's header row, and the small copy of the look in it.
_HEADER_HEIGHT = 36
_HEADER_LOOK_HEIGHT = 24.0
#: The narrowest room the header gives its look; less shows only the clock.
_HEADER_LOOK_MIN_WIDTH = 40.0
#: The preview words' side margins.
_TEXT_MARGIN = 12
#: The badge row, which the compact look sits under whenever something is in it.
_TOP_ROW = _BADGE_MARGIN + _BADGE_HEIGHT
#: The header's line of its own for the live label and small look, under a
#: badge row with no room for them.
_LIVE_ROW = 28


def _platform_takes_overlay_clicks() -> bool:
    """Where a click on a non-activating window leaves the target app focused.

    Windows honours WS_EX_NOACTIVATE, X11 the input hint, and macOS a
    non-activating panel (macos.make_nonactivating, checked per overlay).
    """
    return QApplication.platformName() in ("windows", "xcb", "cocoa")


class WaveformOverlay(QWidget):
    state_changed = pyqtSignal(str)
    #: The language chip was clicked; only standalone Windows and X11 overlays
    #: take clicks, so the app being dictated into keeps focus.
    language_cycle_requested = pyqtSignal()
    #: Snap or Done was clicked while a walkthrough records; shown where the
    #: language chip takes clicks.
    walkthrough_snap_requested = pyqtSignal()
    walkthrough_finish_requested = pyqtSignal()
    walkthrough_pause_requested = pyqtSignal(bool)
    stop_requested = pyqtSignal()
    copy_requested = pyqtSignal(str)
    #: The × was clicked while a dictation is recorded, transcribed or cleaned up.
    cancel_requested = pyqtSignal()

    STATE_IDLE = "idle"
    STATE_RECORDING = "recording"
    STATE_STREAMING = "streaming"
    STATE_COMMAND_LISTENING = "command_listening"
    STATE_PROCESSING = "processing"
    STATE_TRANSCRIBING = "transcribing"
    STATE_CLEANING = "cleaning"
    STATE_REWRITING = "rewriting"
    STATE_CANCELING = "canceling"
    STATE_STT_ENABLE = "stt_enable"
    STATE_STT_DISABLE = "stt_disable"
    STATE_COPIED = "copied"
    STATE_DONE = "done"
    STATE_LANGUAGE = "language"
    STATE_NOTICE = "notice"
    STATE_LARGE_FILE_SPLITTING = "large_file_splitting"

    LISTENING_STATES = frozenset((STATE_RECORDING, STATE_STREAMING, STATE_COMMAND_LISTENING))
    _PREVIEW_STATES = frozenset((STATE_STREAMING, STATE_COMMAND_LISTENING))
    _TRANSIENT_STATES = frozenset((
        STATE_STT_ENABLE, STATE_STT_DISABLE, STATE_COPIED, STATE_LANGUAGE, STATE_NOTICE, STATE_DONE,
    ))
    # ParticleStyle simulates only its own states; the command and rewrite
    # looks borrow theirs.
    _STYLE_STATES = {STATE_COMMAND_LISTENING: STATE_RECORDING, STATE_REWRITING: STATE_CLEANING}
    #: Short-lived states that play a ``moments`` choreography; a finished
    #: command's notice plays "done".
    _MOMENT_STATES = {STATE_STT_ENABLE: "enabled", STATE_STT_DISABLE: "disabled", STATE_COPIED: "copied",
                      STATE_DONE: "done"}
    #: Each look draws its own Processing and Transcribing.
    _WORK_STATES = frozenset((STATE_PROCESSING, STATE_TRANSCRIBING))
    #: States that fade out rather than vanish when the overlay hides.
    _FADING_STATES = frozenset((STATE_PROCESSING, STATE_TRANSCRIBING, STATE_CLEANING, STATE_REWRITING))
    #: States that offer the ×: from the recording until the text lands.
    _CANCELABLE_STATES = LISTENING_STATES | _FADING_STATES | {STATE_LARGE_FILE_SPLITTING}
    #: What a stand-in (set_stand_in) shows in the overlay's place.
    _STOOD_IN_STATES = LISTENING_STATES | _FADING_STATES

    def __init__(self, parent=None, *, preview: bool = False):
        """Build the overlay.

        Args:
            parent: A window to draw inside (Wayland), or None for a
                floating window near the pointer.
            preview: Draw as an ordinary child widget for a settings
                preview: the floating pill's look, placed by the parent's
                layout, never moved or hidden by it.
        """
        super().__init__(parent)
        self._preview = preview
        self._embedded = parent is not None and not preview

        self.setWindowFlags(
            Qt.WindowType.Widget if self._embedded or preview else
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool |
            Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, not (self._embedded or preview))
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # The floating overlay can be dragged aside; it opens by the pointer again
        # each time it is shown afresh.
        self._drag: Optional[DragToMove] = None
        if preview:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        elif self._embedded:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            parent.installEventFilter(self)
        else:
            # The paste goes to whichever app has focus, so neither showing nor
            # clicking the overlay may take it (WS_EX_NOACTIVATE on Windows).
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setMouseTracking(True)
            self._drag = DragToMove(self)
        if sys.platform == "darwin":
            # On macOS, Qt Tool windows are hidden whenever the app is not the
            # frontmost application (or when its main window is minimized). During
            # dictation the user is typically working in another app, so without
            # this the overlay disappears. Force it to stay visible regardless.
            self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        # A Cocoa panel takes clicks on the controls and language chip
        # without activating OpenWhisper, so the app being dictated into keeps
        # the focus (WS_EX_NOACTIVATE's twin), only once made non-activating.
        self._takes_clicks_quietly = (
            QApplication.platformName() != "cocoa"
            or (not (self._embedded or preview) and macos.make_nonactivating(self))
        )
        if sys.platform == "darwin" and not (self._embedded or preview):
            # Stay visible over full-screen Spaces (browsers, editors, calls).
            macos.join_all_spaces(self)

        self.overlay_width = config.WAVEFORM_OVERLAY_WIDTH
        self.overlay_height = config.WAVEFORM_OVERLAY_HEIGHT
        self._base_height = self.overlay_height
        self._streaming_max_height = config.WAVEFORM_STREAMING_MAX_HEIGHT
        self.setFixedSize(self.overlay_width, self.overlay_height)

        self.current_state = self.STATE_IDLE
        self._processing_label = ""
        self.audio_levels: List[float] = [0.0] * 20
        self.animation_time = 0.0
        self.cancel_progress = 0.0
        self.stt_particles: List[Particle] = []
        self._streaming_preview_text: str = ""
        self._streaming_font_size = resolve_streaming_overlay_font_size()
        self._streaming_layout = resolve_streaming_overlay_layout()
        # The header's room between the live label and the chips, where its
        # small look goes and a caption takes over.
        self._header_room = QRectF()
        # Cursor anchor used to keep the overlay on-screen as it grows.
        self._anchor_pos: Optional[QPoint] = None
        # Where it was before a snap parked it in the corner (park/unpark).
        self._unparked_at: Optional[QPoint] = None
        self._unparked_level: Optional[int] = None
        # A walkthrough keeps it in its screen's top-left corner until dragged.
        self._cornered = False

        self.large_file_size_mb = 0.0

        style_config = config.WAVEFORM_STYLE_CONFIGS.get('particle', {})
        self.style = ParticleStyle(
            self.overlay_width, self.overlay_height, style_config
        )

        self._legacy_audio_response = self.style.audio_response
        self._ribbon = live_recording.VoiceRibbon()
        self._listen_started = time.monotonic()
        self._default_emission_rate = self.style.emission_rate
        self._recording_look = recording_looks.LEGACY
        self._visual: Optional[recording_looks.Visual] = None
        self._label_parts = (True, True, True)
        self.refresh_recording_look()
        self._work_started = 0.0
        self._work_rate = 1.0
        self._work_clock = 0.0
        self._label_from = ""
        self._label_changed = 0.0
        # How much of the recording is transcribed: None until the backend
        # says, and the bar eases from ``_position_shown`` toward it.
        self._position: Optional[float] = None
        self._position_shown = 0.0
        self._fading_since: Optional[float] = None
        # When the action strip began to slide in.
        self._strip_since = 0.0

        self.timer = QTimer()
        self.timer.timeout.connect(self._update_animation)
        self.frame_rate = config.WAVEFORM_FRAME_RATE
        self.last_frame_time = time.monotonic()

        self.hidden_timer = QTimer()
        self.hidden_timer.setSingleShot(True)
        self.hidden_timer.timeout.connect(self.hide)

        self._hands_free = False
        self._recording_destination = ""
        self._target_title = ""
        self._language = ""
        self._language_choices: tuple = ()
        self._language_changed_at: Optional[float] = None
        self._chip_rect = QRectF()
        self._badge_rect = QRectF()
        self._hover = ""
        self._result_text = ""
        self._copy_feedback = ""
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(self._clear_copy_feedback)
        self._walkthrough_paused = False
        self._walkthrough_controls = False
        # Says whether another window shows the recording in the overlay's
        # place (set_stand_in).
        self._stand_in: Optional[Callable[[], bool]] = None
        # Shortcuts accompany the button labels on hover.
        self._control_hotkeys: dict[str, str] = {}
        self._hotkey_hint = None
        self._caption = ""
        self._caption_started = 0.0
        self._notice = ""
        self._notice_done = False
        self._burst_fired = False
        self._collapse_from: list = []
        self._caption_timer = QTimer(self)
        self._caption_timer.setSingleShot(True)
        self._caption_timer.timeout.connect(self._clear_caption)
        if self._embedded:
            self.hide()

    def paintEvent(self, event):
        try:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self._fading_since is not None:
                faded = (time.monotonic() - self._fading_since) / _FADE_OUT_S
                painter.setOpacity(max(0.0, 1.0 - faded))

            self._draw_background(painter)

            rect = self.rect()

            painter.save()
            if self._actions():
                painter.setClipRect(QRectF(0, 0, self.content_width(), self.height()))
            self._draw_state(painter, rect)
            painter.restore()
            self._draw_listening_extras(painter)
        except Exception as e:
            # paintEvent runs every frame: log the first failure only.
            if not getattr(self, "_paint_error_logged", False):
                self._paint_error_logged = True
                logger.error(f"Error drawing waveform frame: {e}", exc_info=True)
            try:
                painter = QPainter(self)
                painter.fillRect(self.rect(), token_color("overlay-bg"))
                painter.setPen(QPen(token_color("overlay-text")))
                painter.setFont(scaled_font(10, QFont.Weight.Bold))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Error")
            except Exception:
                pass  # The error frame is cosmetic; the failure is logged above.

    def _draw_state(self, painter: QPainter, rect: QRect) -> None:
        """Paint what the current state shows over the background."""
        if self._walkthrough_controls and self.current_state == self.STATE_RECORDING:
            if self._walkthrough_paused:
                if not self._caption:
                    self._draw_status(painter, "Paused", token_color("overlay-text"))
            else:
                self._draw_listening_band(painter, "Walkthrough", "overlay-text", self._band_top())
            return
        if self.current_state in self._WORK_STATES:
            self._draw_work(painter)
            return
        draw = self._STATE_PAINTERS.get(self.current_state)
        if draw is not None:
            draw(self, painter, rect)

    #: How each state other than the work states paints; idle draws nothing.
    _STATE_PAINTERS = {
        STATE_RECORDING: lambda self, painter, rect: self._draw_listening_band(
            painter, "Recording...", "overlay-text", self._band_top()
        ),
        STATE_STREAMING: lambda self, painter, rect: self._draw_streaming_state(painter, rect),
        STATE_COMMAND_LISTENING: lambda self, painter, rect: self._draw_streaming_state(
            painter, rect, "Listening for an edit...", "accent-soft"
        ),
        STATE_CLEANING: lambda self, painter, rect: self._draw_cleaning_state(painter),
        STATE_REWRITING: lambda self, painter, rect: self._draw_cleaning_state(painter, "Rewriting..."),
        STATE_CANCELING: lambda self, painter, rect: self._draw_canceled(painter),
        STATE_STT_ENABLE: lambda self, painter, rect: self._draw_moment(painter, "Enabled"),
        STATE_STT_DISABLE: lambda self, painter, rect: self._draw_moment(painter, "Disabled"),
        STATE_DONE: lambda self, painter, rect: self._draw_moment(painter, "Done"),
        STATE_COPIED: lambda self, painter, rect: self._draw_moment(painter, "Copied!"),
        STATE_LANGUAGE: lambda self, painter, rect: self._draw_language_state(painter),
        STATE_NOTICE: lambda self, painter, rect: self._draw_notice_state(painter),
        STATE_LARGE_FILE_SPLITTING: lambda self, painter, rect: self._draw_large_file_splitting_state(painter),
    }

    def _draw_streaming_state(self, painter: QPainter, rect: QRect,
                              status: str = "Listening...", status_token: str = "overlay-text"):
        """Draw recording particles plus live preview text near the cursor.

        Once words arrive, the layout setting puts the look in a slim header
        over them or keeps it full size under them.

        Args:
            painter: Active painter for this frame.
            rect: Full overlay bounds.
            status: Shown in the band beside the look.
            status_token: Palette role for the status.
        """
        if not self._streaming_preview_text:
            self._draw_listening_band(painter, status, status_token, self._band_top())
            return
        above, below = self._preview_text_margins()
        if self._streaming_layout == StreamingOverlayLayout.FOOTER:
            band_top = rect.height() - self._base_height
            self._draw_divider(painter, band_top)
            self._draw_listening_band(painter, status, status_token, band_top)
        else:
            self._draw_preview_header(painter, status_token)
            self._draw_divider(painter, self._header_height())
        self._draw_streaming_preview_text(
            painter,
            QRect(_TEXT_MARGIN, above, round(self.content_width()) - 2 * _TEXT_MARGIN,
                  max(20, rect.height() - above - below)),
        )

    def _draw_listening_band(self, painter: QPainter, status: str, status_token: str,
                             top: float = 0.0) -> None:
        """The compact overlay's look and label, ``top`` pixels down."""
        if self._visual is not None:
            self._draw_live_listening(painter, status.rstrip("."), status_token, top=top)
            return
        painter.save()
        painter.translate(-self._strip_width() / 2, 0)  # Classic: centred left of the ×
        self._draw_particles(painter, top)
        painter.restore()
        if not self._caption:
            self._draw_status(painter, status, token_color(status_token))

    def _draw_particles(self, painter: QPainter, top: float = 0.0) -> None:
        """The recording particles, which stay in the compact band however tall the overlay grows."""
        painter.save()
        if top:
            # Under preview words: nothing rises out of the band into them.
            painter.setClipRect(QRectF(0, top, self.width(), self._base_height))
            painter.translate(0, top)
        previous_height = self.style.height
        self.style.height = self._base_height
        try:
            self.style.draw_recording_state(painter, QRect(0, 0, self.width(), self._base_height), "")
        finally:
            self.style.height = previous_height
            painter.restore()

    def _live_tone(self) -> str:
        """The live dot's colour: accent for a command or a destination, else recording red."""
        command = self.current_state == self.STATE_COMMAND_LISTENING
        if self._walkthrough_controls:
            return "success"
        return "accent" if command or self._recording_destination else "danger"

    def _draw_live_listening(self, painter: QPainter, label: str, text_tone: str = "overlay-text",
                             *, top: float = 0.0) -> None:
        """A live look: its voice drawing, the particles if it has them, the live label."""
        elapsed = time.monotonic() - self._listen_started
        tone = self._live_tone()
        if not self._embedded and self.current_state != self.STATE_COMMAND_LISTENING:
            moments.draw_edge_flash(painter, QRectF(self.rect()), elapsed, 0.0, tone)
        grow = moments.ease_out_cubic(moments.phase(elapsed, 0.05, 0.4))
        painter.save()
        if top:
            painter.setClipRect(QRectF(0, top, self.width(), self._base_height))
            painter.translate(0, top)
        self._visual.draw(painter, grow)
        painter.restore()
        if self._visual.particles:
            self._draw_particles(painter, top)
        dot, words, clock = self._label_parts
        if not self._caption and (dot or words or clock):
            live_recording.draw_live_label(
                painter, QRectF(self._status_rect().adjusted(12, 0, -12, 0)), label, elapsed, tone, text_tone,
                dot=dot, text=words, clock=clock,
            )

    def _draw_preview_header(self, painter: QPainter, text_tone: str) -> None:
        """``● 0:04`` and a small copy of the look, between the badge and the chips.

        When the badge row has no room, they take a line of their own under it.
        """
        center_y = self._title_room() + _BADGE_MARGIN + _BADGE_HEIGHT / 2
        if self._live_shares_top_row():
            left, right = self._top_row_span()
        else:
            center_y += _LIVE_ROW
            left, right = _TEXT_MARGIN, self.content_width() - _TEXT_MARGIN
        dot, _words, clock = self._label_parts
        elapsed = time.monotonic() - self._listen_started
        width = live_recording.wordless_label_width(elapsed, dot=dot, clock=clock)
        if clock and width > right - left:
            # In a tight row the dot alone still says it is live.
            clock = False
            width = live_recording.wordless_label_width(elapsed, dot=dot, clock=False)
        if self._visual is not None and (dot or clock) and width <= right - left:
            live_recording.draw_live_label(
                painter, QRectF(left, center_y - 10, width, 20), "", elapsed, self._live_tone(), text_tone,
                dot=dot, text=False, clock=clock,
            )
            left += width + 10
        self._header_room = QRectF(left, center_y - _HEADER_LOOK_HEIGHT / 2,
                                   max(0.0, right - left), _HEADER_LOOK_HEIGHT)
        if self._caption or self._header_room.width() < _HEADER_LOOK_MIN_WIDTH:
            return
        self._draw_small_look(painter, self._header_room)

    def _draw_small_look(self, painter: QPainter, area: QRectF) -> None:
        """The look drawn small into ``area`` the way it asks (Visual.small).

        A live look leaves its particles out at this size; Classic, which is
        only particles, shrinks the whole band to fit.
        """
        visual = self._visual
        small = visual.small if visual is not None else recording_looks.FIT
        scale = area.height() / _LOOK_HEIGHT
        painter.save()
        painter.setClipRect(area)
        painter.translate(area.left(), area.top())
        if small == recording_looks.FIT:
            # A live look draws left of the ×; Classic's particles across it all.
            drawn = self.width() if visual is None else self.content_width()
            scale = min(scale, area.width() / drawn)
            painter.translate((area.width() - drawn * scale) / 2, (area.height() - _LOOK_HEIGHT * scale) / 2)
            painter.scale(scale, scale)
        elif small == recording_looks.SQUASH:
            painter.scale(1.0, scale)
        else:
            painter.scale(scale, scale)
        if visual is None:
            self._draw_particles(painter)
            painter.restore()
            return
        if small != recording_looks.FIT:
            visual.band_width = area.width() / (1.0 if small == recording_looks.SQUASH else scale)
        grow = moments.ease_out_cubic(moments.phase(time.monotonic() - self._listen_started, 0.05, 0.4))
        try:
            visual.draw(painter, grow)
        finally:
            visual.band_width = None
            painter.restore()

    def _draw_divider(self, painter: QPainter, y: float) -> None:
        """A hairline between the preview words and the look."""
        painter.setPen(QPen(token_color("overlay-border"), 1))
        painter.drawLine(QPointF(_TEXT_MARGIN, y + 0.5), QPointF(self.content_width() - _TEXT_MARGIN, y + 0.5))

    def _badge_shown(self) -> bool:
        """Whether the destination, Hands-free or Command Mode badge is up."""
        latched = self._hands_free or self.current_state == self.STATE_COMMAND_LISTENING
        return bool(self._recording_destination) or (self.current_state in self.LISTENING_STATES and latched)

    def _top_row_in_use(self) -> bool:
        """Whether a badge or language chip sits along the top."""
        listening = self.current_state in self.LISTENING_STATES
        return self._badge_shown() or (listening and self._chip_visible())

    def _band_top(self) -> int:
        """Where the compact look's band starts: under the badge row whenever something is in it."""
        return self._title_room() + (_TOP_ROW if self._top_row_in_use() else 0)

    def _top_row_span(self) -> tuple[float, float]:
        """The badge row's free (left, right), between the badge and the language chip."""
        left = _BADGE_MARGIN + self._badge_width() + 8 if self._badge_shown() else _TEXT_MARGIN
        right = self.content_width() - 4
        if self.current_state in self.LISTENING_STATES and self._chip_visible():
            right = self.content_width() - _BADGE_MARGIN - self._chip_width()
        return left, right - 8

    def _live_shares_top_row(self) -> bool:
        """Whether the header's ``● 0:04`` and small look fit in the badge row."""
        left, right = self._top_row_span()
        dot, _words, clock = self._label_parts
        label = 0.0
        if self._visual is not None and (dot or clock):
            label = live_recording.wordless_label_width(0.0, dot=dot, clock=clock) + 10
        return right - left >= label + _HEADER_LOOK_MIN_WIDTH

    def _header_height(self) -> int:
        """The live preview's header: the badge row, and the live label's own line if it needs one."""
        height = _HEADER_HEIGHT if self._live_shares_top_row() else _HEADER_HEIGHT + _LIVE_ROW
        return self._title_room() + height

    def _preview_text_margins(self) -> tuple[int, int]:
        """The room (above, below) the preview words in the current layout."""
        if self._streaming_layout == StreamingOverlayLayout.FOOTER:
            above = _BADGE_MARGIN + _BADGE_HEIGHT + 8 if self._top_row_in_use() else 10
            return self._title_room() + above, self._base_height + 4
        return self._header_height() + 6, 12

    def _draw_work(self, painter: QPainter) -> None:
        """Processing or Transcribing: the look's own finish, or Classic's vortex."""
        band = QRect(0, 0, self.width(), self._base_height)
        painter.save()
        painter.translate(0, self._band_top())
        if self._visual is not None:
            morph = recording_looks.smooth((time.monotonic() - self._work_started) / recording_looks.MORPH_S)
            self._visual.draw_work(painter, morph, self._work_clock)
        elif self.current_state == self.STATE_PROCESSING:
            painter.translate(-self._strip_width() / 2, 0)
            self.style.draw_processing_state(painter, band, "")
        else:
            painter.translate(-self._strip_width() / 2, 0)
            self.style.draw_transcribing_state(painter, band, "")
        painter.restore()
        if not self._caption:
            self._draw_work_label(painter)
        if self._position is not None and self.current_state in self._WORK_STATES:
            self._draw_position_bar(painter)

    def set_transcription_position(self, fraction: float) -> None:
        """Show how much of the current stage is done (0.0-1.0).

        Processing reports its echo removal, Transcribing its decode. Ignored
        elsewhere, so a report still queued when a job is canceled or finishes
        draws nothing.
        """
        if self.current_state not in self._WORK_STATES:
            return
        share = _DECODE_SHARE if self.current_state == self.STATE_TRANSCRIBING else 1.0
        self._position = max(0.0, min(1.0, float(fraction))) * share
        self.update()

    def _reset_position(self) -> None:
        self._position = None
        self._position_shown = 0.0

    def _draw_position_bar(self, painter: QPainter) -> None:
        """A thin strip under the stage label, filled as far as the decode."""
        track = QRectF(16, self._band_top() + self._base_height - 6, self.content_width() - 32, 3)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("overlay-rgb", 34))
        painter.drawRoundedRect(track, 1.5, 1.5)
        if self._position_shown > 0.0:
            fill = QRectF(track)
            fill.setWidth(max(track.height(), track.width() * self._position_shown))
            gradient = QLinearGradient(track.left(), 0.0, track.right(), 0.0)
            gradient.setColorAt(0.0, token_color("accent"))
            gradient.setColorAt(1.0, token_color("accent-cyan"))
            painter.setBrush(gradient)
            painter.drawRoundedRect(fill, 1.5, 1.5)
        painter.restore()

    def _draw_work_label(self, painter: QPainter) -> None:
        """The stage's name; a new stage's rises in as the old one lifts away."""
        shown = 1.0
        if self._label_from:
            shown = recording_looks.smooth((time.monotonic() - self._label_changed) / _LABEL_CROSSFADE_S)
            if shown < 1.0:
                self._draw_label_at(painter, self._label_from, 1.0 - shown, -6.0 * shown)
        self._draw_label_at(painter, self._work_label(), shown, 6.0 * (1.0 - shown))

    def _work_label(self) -> str:
        if self.current_state == self.STATE_PROCESSING and self._processing_label:
            return self._processing_label
        label = _WORK_LABELS.get(self.current_state, "")
        if self._position is not None and self.current_state in self._WORK_STATES:
            return f"{label} ({int(self._position * 100)}%)"
        return label

    def set_processing_label(self, text: str) -> None:
        self._processing_label = text
        self.update()

    def _draw_label_at(self, painter: QPainter, text: str, alpha: float, dy: float) -> None:
        painter.setPen(QPen(token_color("overlay-text", int(255 * alpha))))
        painter.setFont(scaled_font(10, QFont.Weight.Bold))
        painter.drawText(QRectF(self._status_rect()).translated(0, dy), Qt.AlignmentFlag.AlignCenter, text)

    def _status_rect(self) -> QRect:
        """The label row: under the look, wherever the preview layout put it.

        With the header, a caption takes the room its small look had.
        """
        if self._streaming_preview_text:
            if self._streaming_layout == StreamingOverlayLayout.FOOTER:
                return QRect(0, self.height() - 25, round(self.content_width()), 20)
            return self._header_room.adjusted(-12, 0, 12, 0).toRect()
        return QRect(0, self._band_top() + self._base_height - 25, round(self.content_width()), 20)

    def _draw_status(self, painter: QPainter, text: str, color: QColor) -> None:
        painter.setPen(QPen(color))
        painter.setFont(scaled_font(10, QFont.Weight.Bold))
        rect = self._status_rect().adjusted(12, 0, -12, 0)
        text = QFontMetrics(painter.font()).elidedText(text, Qt.TextElideMode.ElideRight, rect.width())
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _streaming_preview_font(self) -> QFont:
        return scaled_font(self._streaming_font_size)

    def refresh_streaming_font_size(self):
        """Reload preview font size from settings and reflow if needed."""
        new_size = resolve_streaming_overlay_font_size()
        if new_size == self._streaming_font_size:
            return
        self._streaming_font_size = new_size
        if self._streaming_preview_text:
            self._apply_height()
            self.update()

    def refresh_streaming_layout(self):
        """Reload the preview layout from settings and reflow if needed."""
        layout = resolve_streaming_overlay_layout()
        if layout == self._streaming_layout:
            return
        self._streaming_layout = layout
        if self._streaming_preview_text:
            self._apply_height()
            self.update()

    def _draw_streaming_preview_text(self, painter: QPainter, text_rect: QRect):
        """Draw wrapped streaming preview text in ``text_rect``.

        Aligns to the bottom so the newest words stay visible when the text is
        taller than the overlay's height cap.
        """
        painter.setPen(QPen(token_color("overlay-text")))
        painter.setFont(self._streaming_preview_font())
        if self._embedded:
            key = (self._streaming_preview_text, text_rect.width(), self._streaming_font_size)
            if getattr(self, "_preview_layout_key", None) != key:
                self._preview_layout_key = key
                self._preview_layout = QTextLayout(key[0], self._streaming_preview_font())
                self._preview_lines = []
                self._preview_layout.beginLayout()
                while True:
                    line = self._preview_layout.createLine()
                    if not line.isValid():
                        break
                    line.setLineWidth(text_rect.width())
                    self._preview_lines.append(line)
                self._preview_layout.endLayout()
            visible, height = [], 0
            for line in reversed(self._preview_lines):
                if height + line.height() > text_rect.height():
                    break
                visible.append(line)
                height += line.height()
            y = text_rect.bottom() - height + 1
            for line in reversed(visible):
                line.draw(painter, QPointF(text_rect.left(), y))
                y += line.height()
            return
        painter.drawText(
            text_rect,
            int(
                Qt.AlignmentFlag.AlignLeft
                | Qt.AlignmentFlag.AlignBottom
                | Qt.TextFlag.TextWordWrap
            ),
            self._streaming_preview_text,
        )

    def clear_streaming_text(self):
        self._streaming_preview_text = ""
        self._sync_actions()
        self._apply_height()

    def update_streaming_text(self, text: str, is_final: bool = True):
        """Update live preview text shown during streaming recording.

        Args:
            text: Full preview transcript so far.
            is_final: Unused; kept for API compatibility with prior overlay.
        """
        if self._walkthrough_controls and self.current_state == self.STATE_RECORDING:
            return
        self._streaming_preview_text = (text or "").strip()
        self._sync_actions()
        self._apply_height()
        self.update()

    def _available_geometry_for_anchor(self) -> Optional[QRect]:
        point = self._anchor_pos if self._anchor_pos is not None else QCursor.pos()
        screen = QApplication.screenAt(point)
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            return None
        return screen.availableGeometry()

    def _reposition_near_anchor(self):
        """Move the overlay near its anchor while keeping it fully on-screen."""
        if self._preview:
            return
        if self._embedded:
            parent = self.parentWidget()
            x = max(0, parent.width() - self.width() - 16)
            y = max(0, parent.height() - self.height() - 64)
            self.move(x, y)
            return
        if self._placed():
            # Where the user put it stays put; growing only nudges it back on screen.
            screen = self.screen()
            if screen is not None:
                self.move(*clamp_rect_to_available(
                    self.x(), self.y(), self.overlay_width, self.overlay_height,
                    screen.availableGeometry(),
                ))
            return
        if self._cornered:
            available = self._available_geometry_for_anchor()
            if available is not None:
                self.move(available.left() + _PARK_MARGIN, available.top() + _PARK_MARGIN)
                return
        if self._anchor_pos is None:
            return
        available = self._available_geometry_for_anchor()
        if available is None:
            self.move(self._anchor_pos.x() + 10, self._anchor_pos.y() + 10)
            return
        x, y = preferred_overlay_position(
            self._anchor_pos,
            self.overlay_width,
            self.overlay_height,
            available,
        )
        self.move(x, y)

    def _effective_streaming_max_height(self) -> int:
        """Soft config max, further limited by free space near the anchor."""
        if self._embedded:
            return min(self._streaming_max_height, max(self._base_height, self.parentWidget().height() // 3))
        if self._placed() and self.screen() is not None:
            # Grow down from where the user put it, as far as the screen allows.
            available = self.screen().availableGeometry()
            room = available.y() + available.height() - 8 - self.y()
            return max(self._base_height, min(self._streaming_max_height, room))
        available = self._available_geometry_for_anchor()
        if available is None or self._anchor_pos is None:
            return self._streaming_max_height
        return max_height_for_anchor(
            self._anchor_pos,
            available,
            self._streaming_max_height,
        )

    def _apply_height(self):
        """Grow or shrink the overlay to fit its preview words, or its look under the badge row."""
        if not self._streaming_preview_text:
            target_height = self._base_height + self._band_top()
        else:
            effective_max = self._effective_streaming_max_height()
            font = self._streaming_preview_font()
            metrics_rect = QRect(0, 0, round(self.content_width()) - 2 * _TEXT_MARGIN, effective_max)
            fm = QFontMetrics(font)
            bounded = fm.boundingRect(
                metrics_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
                self._streaming_preview_text,
            )
            above, below = self._preview_text_margins()
            target_height = min(
                effective_max,
                max(self._base_height, above + bounded.height() + below),
            )

        if target_height != self.overlay_height:
            self.overlay_height = target_height
            self.setFixedSize(self.overlay_width, self.overlay_height)
            self._reposition_near_anchor()

    def _draw_background(self, painter: QPainter):
        command = self.current_state == self.STATE_COMMAND_LISTENING
        accented = command or bool(self._recording_destination)
        if self._embedded:
            painter.fillRect(self.rect(), token_color("bg"))
            painter.setPen(QPen(token_color("accent") if accented else token_color("border"), 1))
            painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
            return
        # Inset by half the pen width so the 1px border isn't clipped.
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 12, 12)

        painter.fillPath(path, token_color("overlay-bg"))
        painter.setPen(QPen(token_color("overlay-border"), 1))
        painter.drawPath(path)
        if accented:
            ring = QPainterPath()
            ring.addRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11.5, 11.5)
            painter.setPen(QPen(token_color("accent", 210), 1.6))
            painter.drawPath(ring)

    def _draw_cleaning_state(self, painter: QPainter, text: str = "Cleaning up..."):
        """Cleaning up or Rewriting: see ``tidy_lines``.

        Straight after Transcribing, the look's finish keeps turning as it
        fades under the lines, and the stage label lifts away as this one
        rises in.
        """
        t = self.animation_time
        painter.save()
        painter.translate(0, self._band_top())
        if self._label_from and self._visual is not None:
            gone = recording_looks.smooth(t / _HANDOFF_S)
            if gone < 1.0:
                painter.save()
                painter.setOpacity(painter.opacity() * (1.0 - gone))
                self._visual.draw_work(painter, 1.0, self._work_clock + t * self._work_rate)
                painter.restore()
        tidy_lines.draw(painter, self.content_width() / 2, recording_looks.CENTER_Y, t)
        painter.restore()
        if self._caption:
            return
        lifted = recording_looks.smooth(t / _LABEL_CROSSFADE_S)
        if self._label_from and lifted < 1.0:
            self._draw_label_at(painter, self._label_from, 1.0 - lifted, -6.0 * lifted)
        moments.draw_label(painter, QRectF(self._status_rect().adjusted(12, 0, -12, 0)), text, t, 0.05, "purple")

    def _moment(self) -> Optional[moments.Moment]:
        """How the current state plays, if it is a one-shot moment."""
        if self.current_state == self.STATE_NOTICE:
            return moments.MOMENTS["done"] if self._notice_done else None
        name = self._MOMENT_STATES.get(self.current_state)
        return moments.MOMENTS[name] if name else None

    def _moment_center(self) -> QPointF:
        return QPointF(self.content_width() / 2, self._base_height / 2 - 5)

    def _transient_ms(self) -> int:
        """How long the current short-lived state stays up."""
        if self.current_state == self.STATE_DONE:
            return 3000
        return self._notice_ms() if self.current_state == self.STATE_NOTICE else config.OVERLAY_HIDE_DELAY_MS

    @staticmethod
    def _cancel_seconds() -> float:
        return config.CANCELLATION_ANIMATION_DURATION_MS / 1000

    def _draw_canceled(self, painter: QPainter) -> None:
        """The moment with weight: see ``moments.CANCELED``."""
        moment = moments.CANCELED
        t = self.animation_time
        pop = moment.pop_at
        home = self._moment_center()
        center = QPointF(home.x() + moments.shake_offset(t, pop + 0.12, 0.4, 4.0, 3.5), home.y())
        bounds = QRectF(self.rect())
        painter.setOpacity(moments.exit_opacity(t, self._cancel_seconds()))
        if not self._embedded:
            moments.draw_pill_flash(painter, bounds, t, pop, moment.tone)
        moments.draw_collapsing(painter, home, t, pop, self._collapse_from)
        moments.draw_rings(painter, home, t, pop, (moment.partner, moment.tone, moment.tone), reach=34.0)
        moments.draw_bubbles(painter, self.stt_particles)
        moments.draw_core_flash(painter, home, t, pop)
        moments.draw_slam_disc(painter, center, t, pop, moment.tone)
        moments.draw_glyph(painter, center, t, pop + 0.06, moment.glyph)
        moments.draw_label(
            painter, QRectF(self._status_rect().adjusted(12, 0, -12, 0)), "Canceled",
            t, pop + 0.06, moment.glint,
        )
        painter.setOpacity(1.0)

    def _draw_moment(self, painter: QPainter, text: str) -> None:
        """A toggle, a copy or a finished command: see ``moments``.

        Laid out like Canceled: the glyph centred, the label underneath.
        """
        moment = self._moment()
        t = self.animation_time
        center = self._moment_center()
        bounds = QRectF(self.rect())
        painter.setOpacity(moments.exit_opacity(t, self._transient_ms() / 1000))
        if moment.lead_in == "sparkles":
            moments.draw_gathering_sparkles(painter, bounds, center, t, moment.pop_at)
        elif moment.lead_in == "converge":
            moments.draw_converging(painter, center, t, moment)
        moments.draw_rings(painter, center, t, moment.pop_at, (moment.partner, moment.tone))
        if not self._embedded:
            moments.draw_edge_flash(painter, bounds, t, moment.pop_at, moment.tone)
        moments.draw_confetti(painter, self.stt_particles)
        moments.draw_disc(painter, center, t, moment.pop_at, moment.tone)
        moments.draw_glyph(painter, center, t, moment.pop_at + moments.GLYPH_DELAY_S, moment.glyph)
        if moment.afterglow:
            moments.draw_afterglow(painter, center, t, moment.pop_at + moments.POP_S)
        moments.draw_label(
            painter, QRectF(self._status_rect().adjusted(12, 0, -12, 0)), text,
            t, moment.pop_at + moments.LABEL_DELAY_S, moment.glint,
        )
        painter.setOpacity(1.0)

    def _badge_radius(self) -> float:
        return 2.0 if self._embedded else _BADGE_HEIGHT / 2

    def _draw_listening_extras(self, painter: QPainter) -> None:
        self._badge_rect = QRectF()
        self._draw_target_title(painter)
        if self._badge_shown():
            self._draw_mode_badge(painter)
        listening = self.current_state in self.LISTENING_STATES
        self._chip_rect = self._draw_language_chip(painter) if listening and self._chip_visible() else QRectF()
        if self._caption:
            self._draw_caption(painter)
        for key, rect in self._control_rects.items():
            self._draw_action(painter, key, rect)

    def _badge_text(self) -> str:
        command = self.current_state == self.STATE_COMMAND_LISTENING
        if self._walkthrough_controls and self._walkthrough_paused:
            return "Walkthrough · Paused"
        return "Command Mode" if command else self._recording_destination or "Hands-free"

    def _badge_width(self) -> float:
        font = scaled_font(8, QFont.Weight.DemiBold)
        lock = 8 + 5 if self._hands_free else 0
        available = self.content_width() - 2 * _BADGE_MARGIN
        if self.current_state in self.LISTENING_STATES and self._chip_visible():
            available -= self._chip_width() + 6
        # Qt elides at fractional advances. Rounding down here can truncate
        # even a short agent name when the badge has room to grow.
        text_width = math.ceil(QFontMetricsF(font).horizontalAdvance(self._badge_text()))
        return min(available, text_width + 18 + lock)

    def _draw_mode_badge(self, painter: QPainter) -> None:
        text = self._badge_text()
        font = scaled_font(8, QFont.Weight.DemiBold)
        lock_width = 8 if self._hands_free else 0
        rect = QRectF(_BADGE_MARGIN, self._title_room() + _BADGE_MARGIN,
                      self._badge_width(), _BADGE_HEIGHT)
        self._badge_rect = rect
        radius = self._badge_radius()
        ink = token_color("success" if self._walkthrough_controls else "accent-soft")
        painter.setPen(Qt.PenStyle.NoPen)
        # Opaque first so particles drifting behind never show through the text.
        painter.setBrush(token_color("overlay-bg"))
        painter.drawRoundedRect(rect, radius, radius)
        painter.setBrush(token_color("success" if self._walkthrough_controls else "accent", 46))
        painter.drawRoundedRect(rect, radius, radius)
        x = rect.left() + 9
        if self._hands_free:
            self._draw_lock(painter, x, rect.center().y(), ink)
            x += lock_width + 5
        painter.setPen(QPen(ink))
        painter.setFont(font)
        text = QFontMetricsF(font).elidedText(text, Qt.TextElideMode.ElideRight, rect.right() - x - 9)
        painter.drawText(QRectF(x, rect.top(), rect.right() - x, rect.height()),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), text)

    @staticmethod
    def _draw_lock(painter: QPainter, x: float, cy: float, color: QColor) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(x, cy - 1.0, 8.0, 6.0), 1.5, 1.5)
        shackle = QPainterPath()
        shackle.moveTo(x + 1.9, cy - 1.0)
        shackle.lineTo(x + 1.9, cy - 3.0)
        shackle.arcTo(QRectF(x + 1.9, cy - 5.9, 4.2, 5.8), 180, -180)
        shackle.lineTo(x + 6.1, cy - 1.0)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(round_pen(color, 1.4))
        painter.drawPath(shackle)

    def _language_text(self) -> str:
        from services.speech.dictation_language import short_label

        return short_label(self._language)

    def _language_name(self) -> str:
        from services.speech.dictation_language import label

        return label(self._language)

    def _language_flash(self) -> float:
        if self._language_changed_at is None:
            return 0.0
        return max(0.0, 1.0 - (time.monotonic() - self._language_changed_at) / _LANGUAGE_FLASH_S)

    def _chip_width(self) -> float:
        return max(30, QFontMetrics(scaled_font(8, QFont.Weight.Bold)).horizontalAdvance(self._language_text()) + 18)

    def _draw_language_chip(self, painter: QPainter) -> QRectF:
        font = scaled_font(8, QFont.Weight.Bold)
        text = self._language_text()
        width = self._chip_width()
        rect = QRectF(self.content_width() - _BADGE_MARGIN - width, self._title_room() + _BADGE_MARGIN,
                      width, _BADGE_HEIGHT)
        radius = self._badge_radius()
        flash = self._language_flash()
        hover = self._chip_hover and self._chip_clickable()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("overlay-bg"))
        painter.drawRoundedRect(rect, radius, radius)
        painter.setBrush(token_color("overlay-rgb", 38 if hover else 22))
        painter.drawRoundedRect(rect, radius, radius)
        if flash:
            painter.setBrush(token_color("accent", int(170 * flash)))
            painter.drawRoundedRect(rect, radius, radius)
        edge = token_color("accent", 220) if hover or flash else token_color("overlay-border")
        painter.setPen(QPen(edge, 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        painter.setPen(QPen(token_color("on-accent") if flash > 0.5 else token_color("overlay-text")))
        painter.setFont(font)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        return rect

    def _draw_caption(self, painter: QPainter) -> None:
        elapsed = time.monotonic() - self._caption_started
        remaining = CAPTION_MS / 1000 - elapsed
        fade = max(0.0, min(1.0, elapsed / 0.15, remaining / 0.35))
        self._draw_status(painter, self._caption, token_color("warning-text", int(255 * fade)))

    def _draw_language_state(self, painter: QPainter) -> None:
        """The language shortcut's notice: the new language's chip pops in.

        It plays the moments' ring, edge flash, rising label and fade, with
        the chip in place of the disc.
        """
        t = self.animation_time
        painter.setOpacity(moments.exit_opacity(t, self._transient_ms() / 1000))
        grow = moments.phase(t, 0.0, moments.POP_S)
        scale = 0.6 + 0.4 * moments.ease_out_back(grow)
        font = scaled_font(13, QFont.Weight.Bold)
        text = self._language_text()
        full_width = max(54, QFontMetrics(font).horizontalAdvance(text) + 28)
        width, height = full_width * scale, 30 * scale
        rect = QRectF((self.width() - width) / 2, 30 - height / 2, width, height)
        radius = 3.0 if self._embedded else height / 2

        ring = moments.phase(t, 0.06, moments.RING_S)
        if 0.0 < ring < 1.0:
            # The ring follows the chip's own shape as it rolls out.
            spread = 12.0 * moments.ease_out_cubic(ring)
            fade = (1.0 - ring) ** 2
            outer = QRectF((self.width() - full_width) / 2, 15, full_width, 30).adjusted(
                -spread, -spread, spread, spread
            )
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("accent", int(210 * fade)), 0.6 + 2.4 * fade))
            corner = 3.0 if self._embedded else outer.height() / 2
            painter.drawRoundedRect(outer, corner, corner)
        if not self._embedded:
            moments.draw_edge_flash(painter, QRectF(self.rect()), t, 0.0, "accent")

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("accent", int(235 * min(1.0, grow * 3))))
        painter.drawRoundedRect(rect, radius, radius)
        font.setPointSizeF(13 * max(scale, 0.1))
        painter.setFont(font)
        painter.setPen(QPen(token_color("on-accent", int(255 * min(1.0, grow * 2)))))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        moments.draw_label(
            painter, QRectF(self._status_rect().adjusted(12, 0, -12, 0)), self._language_name(),
            t, moments.LABEL_DELAY_S, "accent-soft",
        )
        painter.setOpacity(1.0)

    def _chip_visible(self) -> bool:
        return bool(self._language) and len(self._language_choices) >= 2

    def _chip_clickable(self) -> bool:
        return (
            self._focus_safe()
            and self.current_state in self.LISTENING_STATES
            and self._chip_visible()
        )

    def _chip_hit(self, position: QPointF) -> bool:
        return self._chip_clickable() and self._chip_rect.adjusted(-4, -4, 4, 4).contains(position)

    @property
    def _chip_hover(self) -> bool:
        return self._hover == "language"

    # ---- Walkthrough recording ----

    def set_walkthrough_controls(self, on: bool) -> None:
        """Offer capture, pause/resume and finish while a walkthrough records.

        A walkthrough also sends the overlay to the top-left corner, out of
        what is being explained, until the user drags it elsewhere; it stays
        there until it hides, through the walkthrough's finish.
        """
        self._walkthrough_controls = bool(on)
        if on and not self._cornered:
            self._cornered = True
            self._reposition_near_anchor()
        self._walkthrough_paused = False
        self._sync_actions()
        self._apply_height()
        self.update()

    def set_walkthrough_paused(self, paused: bool) -> None:
        """Reflect the recorder's acknowledged state, including pauses from outside the overlay."""
        self._walkthrough_paused = paused
        self._sync_actions()
        self._apply_height()
        self.update()

    def set_stand_in(self, showing: Optional[Callable[[], bool]]) -> None:
        """Let another window show the recording and its processing instead.

        While ``showing()`` is true (the walkthrough's column is on screen),
        the overlay keeps to notices and short moments; None ends that.
        """
        self._stand_in = showing
        if self.isVisible() and self._stood_in(self.current_state):
            self._finish_hide()

    def _stood_in(self, state: str) -> bool:
        return state in self._STOOD_IN_STATES and self._stand_in is not None and self._stand_in()

    def set_control_hotkeys(self, snap: str, finish: str, cancel: str = "") -> None:
        """The Screenshot, Walkthrough and Cancel shortcuts, which Snap, Done and the × press."""
        self._control_hotkeys = {"snap": snap, "finish": finish, "cancel": cancel}

    @staticmethod
    def _draw_camera(painter: QPainter, center: QPointF, color: QColor) -> None:
        body = QRectF(center.x() - 6, center.y() - 3.2, 12, 8)
        bump = QPainterPath(QPointF(center.x() - 2.6, body.top()))
        bump.lineTo(center.x() - 1.6, body.top() - 1.8)
        bump.lineTo(center.x() + 1.6, body.top() - 1.8)
        bump.lineTo(center.x() + 2.6, body.top())
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(round_pen(color, 1.3))
        painter.drawRoundedRect(body, 2.0, 2.0)
        painter.drawPath(bump)
        painter.drawEllipse(QPointF(center.x(), body.center().y()), 2.2, 2.2)

    @staticmethod
    def _draw_check(painter: QPainter, center: QPointF, color: QColor) -> None:
        tick = QPainterPath(QPointF(center.x() - 4.0, center.y() + 0.2))
        tick.lineTo(center.x() - 1.2, center.y() + 3.0)
        tick.lineTo(center.x() + 4.2, center.y() - 2.8)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(round_pen(color, 1.6))
        painter.drawPath(tick)

    # ---- Right-side controls ----

    def show_result(self, text: str) -> None:
        """Replace a retiring dictation without reopening a hidden overlay or displacing a notice."""
        if (not text.strip() or not self.isVisible() or self._cornered
                or self.current_state not in self._FADING_STATES):
            return
        self._result_text = text
        self.set_state(self.STATE_DONE)

    def show_copy_feedback(self, copied: bool) -> None:
        self._copy_feedback = "copied" if copied else "failed"
        self._copy_timer.start(1300)
        if self.current_state == self.STATE_DONE and self.hidden_timer.remainingTime() < 1500:
            self.animation_time = min(self.animation_time, 1.5)
            self.hidden_timer.start(1500)
        self.update()

    def _clear_copy_feedback(self) -> None:
        self._copy_timer.stop()
        self._copy_feedback = ""
        self.update()

    def _actions(self) -> tuple[str, ...]:
        """One source of truth for painting, pointer targets and available commands."""
        if self._preview:
            return ()
        listening = self.current_state in self.LISTENING_STATES
        if self._walkthrough_controls or self._cornered:
            if self._walkthrough_controls and listening and (self._embedded or self._focus_safe()):
                return ("snap", "resume" if self._walkthrough_paused else "pause", "finish")
            return ()
        if self.current_state == self.STATE_DONE and self._result_text:
            return ("copy_final",)
        if listening and self._focus_safe():
            if self._streaming_preview_text:
                return ("stop", "copy", "cancel")
            return ("stop", "cancel")
        # Cancel cannot paste into the wrong app even where a click moves focus.
        return ("cancel",) if self.current_state in self._CANCELABLE_STATES else ()

    def _focus_safe(self) -> bool:
        return not self._embedded and self._takes_clicks_quietly and _platform_takes_overlay_clicks()

    def _cancel_shown(self) -> bool:
        return self._fading_since is None and "cancel" in self._actions()

    def _strip_width(self) -> float:
        if not self._actions():
            return 0.0
        return _CANCEL_STRIP * recording_looks.smooth((time.monotonic() - self._strip_since) / _CANCEL_SLIDE_S)

    def content_width(self) -> float:
        return self.width() - self._strip_width()

    @property
    def _control_rects(self) -> dict[str, QRectF]:
        actions = self._actions()
        if not actions:
            return {}
        width = self._strip_width()
        height = self.height() / len(actions)
        return {key: QRectF(self.width() - width, i * height, width, height)
                for i, key in enumerate(actions)}

    def _cancel_rect(self) -> QRectF:
        return self._control_rects.get("cancel", QRectF())

    def _sync_actions(self) -> None:
        actions = self._actions() if self._fading_since is None else ()
        if self._embedded:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not actions)
            self.setMouseTracking(bool(actions))
        if self._hover in _ACTION_LABELS and self._hover not in actions:
            self._set_hover("")
        if self._copy_feedback and not ("copy" in actions or "copy_final" in actions):
            self._clear_copy_feedback()

    def _draw_action(self, painter: QPainter, key: str, rect: QRectF) -> None:
        hover = self._hover == key
        painter.save()
        shape = QPainterPath()
        inner = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self._embedded:
            shape.addRect(inner)
        else:
            shape.addRoundedRect(inner, 11.5, 11.5)
        painter.setClipPath(shape)
        tint = {"stop": "danger", "cancel": "danger", "snap": "accent",
                "finish": "success", "copy_final": "success"}.get(key, "overlay-rgb")
        if hover or key in ("snap", "finish", "copy_final"):
            painter.fillRect(rect, token_color(tint, 60 if hover else 32))
        painter.setPen(QPen(token_color("overlay-border"), 1))
        x = rect.left() + 0.5
        painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        if rect.top():
            painter.drawLine(QPointF(x, rect.top() + 0.5), QPointF(rect.right(), rect.top() + 0.5))
        painter.translate(rect.left() + _CANCEL_STRIP / 2, rect.center().y())
        self._draw_action_icon(painter, key, hover)
        painter.restore()

    def _draw_action_icon(self, painter: QPainter, key: str, hover: bool) -> None:
        ink = token_color("overlay-text")
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(round_pen(ink, 1.5))
        if key == "stop":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("danger"))
            painter.drawRoundedRect(QRectF(-5, -5, 10, 10), 1.5, 1.5)
        elif key == "cancel":
            painter.setPen(round_pen(token_color("danger") if hover else ink, 1.8))
            painter.drawLine(QPointF(-5, -5), QPointF(5, 5))
            painter.drawLine(QPointF(-5, 5), QPointF(5, -5))
        elif key == "snap":
            self._draw_camera(painter, QPointF(), token_color("accent-soft"))
        elif key == "pause":
            painter.setPen(round_pen(ink, 2.5))
            for x in (-2.5, 2.5):
                painter.drawLine(QPointF(x, -4), QPointF(x, 4))
        elif key == "resume":
            triangle = QPainterPath(QPointF(-3, -5))
            triangle.lineTo(5, 0)
            triangle.lineTo(-3, 5)
            painter.fillPath(triangle, ink)
        elif key == "finish" or self._copy_feedback == "copied":
            self._draw_check(painter, QPointF(), token_color("success"))
        elif self._copy_feedback == "failed":
            painter.setPen(round_pen(token_color("danger"), 2))
            painter.drawLine(0, -5, 0, 1)
            painter.drawPoint(0, 5)
        else:
            if key == "copy_final":
                painter.setPen(round_pen(token_color("success"), 1.5))
            painter.drawRoundedRect(QRectF(-2, -2, 8, 8), 1.5, 1.5)
            back = QPainterPath(QPointF(-4, 2))
            back.quadTo(-6, 2, -6, 0)
            back.lineTo(-6, -4)
            back.quadTo(-6, -6, -4, -6)
            back.lineTo(0, -6)
            back.quadTo(2, -6, 2, -4)
            painter.drawPath(back)

    def _hit(self, position: QPointF) -> str:
        if self._fading_since is not None:
            return ""
        for key, rect in self._control_rects.items():
            if rect.contains(position):
                return key
        return "language" if self._chip_hit(position) else ""

    def mousePressEvent(self, event):
        target = self._hit(event.position()) if event.button() == Qt.MouseButton.LeftButton else ""
        if target in ("copy", "copy_final"):
            event.accept()
            self.copy_requested.emit(self._result_text if target == "copy_final" else self._streaming_preview_text)
            return
        if target in ("pause", "resume"):
            event.accept()
            self.walkthrough_pause_requested.emit(target == "pause")
            return
        signal = {
            "stop": self.stop_requested,
            "language": self.language_cycle_requested,
            "snap": self.walkthrough_snap_requested,
            "finish": self.walkthrough_finish_requested,
            "cancel": self.cancel_requested,
        }.get(target)
        if signal is not None:
            event.accept()
            signal.emit()
            return
        if self._drag is not None and self._drag.press(event):
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        # The first Stop press replaces the whole column with Cancel.
        # Do not let the second half of a double click discard that job.
        if event.button() == Qt.MouseButton.LeftButton and self._hit(event.position()) in _ACTION_LABELS:
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag is not None and self._drag.move(event):
            return
        self._set_hover(self._hit(event.position()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag is not None and self._drag.release(event):
            return
        super().mouseReleaseEvent(event)

    def _dragged(self) -> bool:
        return self._drag is not None and self._drag.moved

    def _placed(self) -> bool:
        """Where the overlay sits was chosen (dragged or parked), not taken from the pointer."""
        return self._dragged() or self._unparked_at is not None

    def park(self, area: QRect) -> None:
        """Sit in ``area``'s top-left corner above other windows until ``unpark``.

        A snap covers the screen while a walkthrough records; parked in its
        corner the recording stays in sight without sitting on what's drawn.
        """
        if self._embedded or self._preview or not self.isVisible():
            return
        if self._unparked_at is None:
            self._unparked_at = self.pos()
            # On macOS the snap covers the menu bar at a level of its own.
            self._unparked_level = macos.set_level(self, macos.PARKED_LEVEL)
        self.move(area.left() + _PARK_MARGIN, area.top() + _PARK_MARGIN)
        self.raise_()

    def unpark(self) -> None:
        """Go back to where the overlay was before ``park``."""
        if self._unparked_at is None:
            return
        spot, self._unparked_at = self._unparked_at, None
        self.move(spot)
        level, self._unparked_level = self._unparked_level, None
        if level is not None:
            macos.set_level(self, level)
        # It may have grown while parked.
        self._reposition_near_anchor()

    def hideEvent(self, event):
        self._set_hover("")
        super().hideEvent(event)

    def leaveEvent(self, event):
        self._set_hover("")
        super().leaveEvent(event)

    def _set_hover(self, target: str) -> None:
        if target == self._hover:
            return
        self._hover = target
        hotkey = self._control_hotkeys.get(target, "")
        rect = self._control_rects.get(target)
        if rect is not None:
            self._hotkey_hint = show_hotkey_hint(
                self._hotkey_hint, self, rect.toAlignedRect(), hotkey, label=_ACTION_LABELS[target]
            )
        else:
            hide_hotkey_hint(self._hotkey_hint)
        if target:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif self._drag is not None:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.unsetCursor()
        self.update()

    def set_large_file_info(self, file_size_mb: float):
        self.large_file_size_mb = file_size_mb

    def _draw_large_file_splitting_state(self, painter: QPainter):
        """A file bar that a blade sweeps along, snipping it into chunks.

        The sweep says work is under way, like the other working states; it
        does not track progress, which the splitter does not report.
        """
        rect = self.rect()
        w, h = self.content_width(), rect.height()
        cy = self._base_height / 2 - 6
        chunks, chunk_w, gap = 5, 22.0, 4.0
        track = chunks * chunk_w + (chunks - 1) * gap
        left = (w - track) / 2
        cycle = (self.animation_time % 1.4) / 1.4
        eased = cycle * cycle * (3.0 - 2.0 * cycle)
        blade = left - 12 + (track + 24) * eased

        # Each cut springs open as the blade passes it, then eases shut.
        cuts = [left + (i + 1) * chunk_w + (i + 0.5) * gap for i in range(chunks - 1)]
        opened = [max(0.0, 1.0 - (blade - x) / 50.0) if blade >= x else 0.0 for x in cuts]
        amber = token_color("warning")
        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(chunks):
            shift = 2.5 * (sum(opened[:i]) - sum(opened[i:]))
            x = left + i * (chunk_w + gap) + shift
            passed = blade >= x + chunk_w / 2
            painter.setBrush(token_color("warning", 235 if passed else 120))
            painter.drawRoundedRect(QRectF(x, cy - 4, chunk_w, 8), 4, 4)
        for x, amount in zip(cuts, opened, strict=True):
            if amount > 0.05:
                moments.draw_sparkle(painter, x, cy, 3.0 + 4.0 * amount, token_color("warning", int(255 * amount)))
        if left - 12 < blade < left + track + 12:
            reach = min(1.0, (blade - left + 12) / 14, (left + track + 12 - blade) / 14)
            painter.setPen(round_pen(token_color("warning-text-strong", int(230 * reach)), 2))
            painter.drawLine(QPointF(blade, cy - 11), QPointF(blade, cy + 11))

        painter.setPen(QPen(amber))
        painter.setFont(scaled_font(10, QFont.Weight.Bold))
        text = f"Splitting ({self.large_file_size_mb:.1f} MB)..."
        painter.drawText(QRectF(0, h - 25, w, 25), Qt.AlignmentFlag.AlignCenter, text)

    def _update_animation(self):
        current_time = time.monotonic()
        delta_time = max(0.0, min(0.1, current_time - self.last_frame_time))
        self.last_frame_time = current_time

        self.animation_time += delta_time

        if self._position is not None:
            ease = 1.0 - math.exp(-delta_time / _POSITION_EASE_S)
            self._position_shown += (self._position - self._position_shown) * ease

        self.style.advance(self._STYLE_STATES.get(self.current_state, self.current_state), delta_time)
        if self.current_state in self.LISTENING_STATES and self._visual is not None:
            self._ribbon.advance(delta_time)
            self._visual.advance(delta_time)
        elif self.current_state in self._WORK_STATES:
            target = _WORK_RATES[self.current_state]
            self._work_rate += (target - self._work_rate) * (1.0 - math.exp(-delta_time / _WORK_EASE_S))
            self._work_clock += delta_time * self._work_rate
            if self._visual is not None:
                self._visual.advance_work(delta_time, self._work_rate)
        if self._fading_since is not None and time.monotonic() - self._fading_since >= _FADE_OUT_S:
            self._finish_hide()
            return

        if self.current_state == self.STATE_CANCELING:
            if not self._burst_fired and self.animation_time >= moments.CANCELED.pop_at:
                self._burst_fired = True
                center = self._moment_center()
                self.stt_particles = moments.bubble_burst(moments.CANCELED, center.x(), center.y())
            self.stt_particles = moments.advance_bubbles(self.stt_particles, delta_time)
            self.cancel_progress = min(1.0, self.animation_time / self._cancel_seconds())
            if self.cancel_progress >= 1.0:
                self.set_state(self.STATE_IDLE)
                self.timer.stop()
        elif (moment := self._moment()) is not None:
            # The confetti leaves with the disc, after the lead-in.
            if not self._burst_fired and self.animation_time >= moment.pop_at:
                self._burst_fired = True
                center = self._moment_center()
                self.stt_particles = moments.burst(moment, center.x(), center.y())
            self.stt_particles = moments.advance_confetti(self.stt_particles, delta_time, moment.fall)

        self.update()

    def set_state(self, state: str):
        if self._stood_in(state):
            # A notice on screen keeps its time; the recording itself hides.
            if self.current_state in self._STOOD_IN_STATES:
                self._finish_hide()
            return
        if self._fading_since is not None:
            # Something new arrived while the last result faded: show it.
            self._fading_since = None
            self._sync_actions()
            self.update()
        if self.current_state == state:
            return
        was_listening = self.current_state in self.LISTENING_STATES
        if state in self._CANCELABLE_STATES and self.current_state not in self._CANCELABLE_STATES:
            # A recording opens with the × in place; otherwise it slides in.
            self._strip_since = 0.0 if state in self.LISTENING_STATES else time.monotonic()
        if state in self._WORK_STATES:
            self._begin_work_stage()
        elif state in self._FADING_STATES:
            # Cleaning up hands off from the work stage, if it follows one.
            self._label_from = self._work_label()
        if state != self.STATE_DONE:
            self._result_text = ""
        else:
            self._strip_since = 0.0
        self.current_state = state
        self._reset_position()
        keeps_destination = (state in self.LISTENING_STATES | self._FADING_STATES
                             and state != self.STATE_COMMAND_LISTENING)
        if not keeps_destination:
            self._recording_destination = ""
        if state not in self._STOOD_IN_STATES:
            self._target_title = ""
        self._restart_animation(state)

        if state not in self._PREVIEW_STATES:
            self._streaming_preview_text = ""

        self._follow_listening(state, was_listening)
        self._sync_actions()
        self._apply_height()

        self.state_changed.emit(state)
        logger.debug(f"Overlay state changed to: {state}")

        if state in self._TRANSIENT_STATES:
            self.hidden_timer.start(self._transient_ms())
        else:
            # A recording that starts during a short notice (a language
            # switch just before dictating) must not be hidden by it.
            self.hidden_timer.stop()

    def _begin_work_stage(self) -> None:
        """Entering Processing or Transcribing, before ``current_state`` changes."""
        if self.current_state in self._WORK_STATES:
            self._label_from = self._work_label()
            self._label_changed = time.monotonic()
        else:
            self._work_started = time.monotonic()
            self._work_rate, self._work_clock, self._label_from = 1.0, 0.0, ""
            if self._visual is not None:
                self._visual.begin_work()

    def _restart_animation(self, state: str) -> None:
        self.animation_time = 0.0
        self.cancel_progress = 0.0
        self.last_frame_time = time.monotonic()  # Reset to prevent huge delta on first frame

        if state == self.STATE_CANCELING:
            # What was on screen when the user canceled implodes.
            self._collapse_from = [
                (p.x, p.y, p.get_qcolor(), p.size * p.life)
                for p in self.style.particles if p.life > 0.05
            ]

        self.stt_particles = []
        self._burst_fired = False

        if state == self.STATE_IDLE:
            self.timer.stop()
        else:
            self.timer.start(1000 // self.frame_rate)

    def _follow_listening(self, state: str, was_listening: bool) -> None:
        if state not in self.LISTENING_STATES:
            self._end_listening_extras()
        elif not was_listening:
            # A new recording: no latch yet, and the language as saved now.
            self._hands_free = False
            self._refresh_language()
            self._ribbon.reset()
            if self._visual is not None:
                self._visual.reset()
            self._listen_started = time.monotonic()

    def update_audio_levels(self, levels: List[float]):
        self.audio_levels = levels[:20]
        if self._visual is not None:
            # Raw RMS barely moves for speech; feed loudness as it is heard.
            self._ribbon.hear(max(self.audio_levels, default=0.0))
            self.style.update_audio_levels([self._ribbon.loudness] * len(self.audio_levels))
        else:
            self.style.update_audio_levels(self.audio_levels)

    @property
    def recording_look(self) -> str:
        return self._recording_look

    def set_recording_look(self, look: str) -> None:
        """Draw recordings with ``look``; see recording_looks. Classic is "legacy"."""
        self._recording_look = recording_looks.normalize_look(look)
        self._visual = recording_looks.make_visual(self._recording_look, self)
        live = self._visual is not None
        self.style.emitter = self._visual.emitter() if live else None
        self.style.audio_response = live_recording.AUDIO_RESPONSE if live else self._legacy_audio_response
        rate = self._visual.emission_rate if live else None
        self.style.emission_rate = rate if rate is not None else self._default_emission_rate
        self.update()

    @property
    def label_parts(self) -> tuple:
        """Whether a live look shows its (dot, "Recording" text, clock)."""
        return self._label_parts

    def set_label_parts(self, dot: bool, text: bool, clock: bool) -> None:
        self._label_parts = (bool(dot), bool(text), bool(clock))
        self.update()

    def refresh_recording_look(self) -> None:
        """Re-read the look and its label from settings after Settings or an agent changed them."""
        settings = settings_manager.load_all_settings()
        self.set_recording_look(resolve_recording_overlay_look(settings))
        self.set_label_parts(
            resolve_recording_overlay_dot(settings),
            resolve_recording_overlay_text(settings),
            resolve_recording_overlay_clock(settings),
        )

    @property
    def hands_free(self) -> bool:
        """Whether the current recording is latched on (kept while hidden too)."""
        return self._hands_free

    def set_hands_free(self, on: bool) -> None:
        """Mark a push-and-hold recording latched on until the next press.

        Kept even while hidden, for the Omarchy bar; cleared when the
        recording ends, the next one starts, or the overlay hides.
        """
        if bool(on) != self._hands_free:
            self._hands_free = bool(on)
            self._apply_height()
            self.update()

    @property
    def target_title(self) -> str:
        return self._target_title

    def set_target_title(self, title: str) -> None:
        """Name the window this dictation will be pasted into; "" for none."""
        self._target_title = " ".join((title or "").split())
        self._apply_height()
        self.update()

    def _title_room(self) -> int:
        """The height of the target's title row, which everything else moves down by."""
        if not self._target_title or self.current_state not in self._STOOD_IN_STATES:
            return 0
        return QFontMetrics(scaled_font(8)).height()

    def _draw_target_title(self, painter: QPainter) -> None:
        room = self._title_room()
        if not room:
            return
        font = scaled_font(8)
        rect = QRectF(_BADGE_MARGIN + 3, 5, self.content_width() - 2 * (_BADGE_MARGIN + 3), room)
        painter.setFont(font)
        painter.setPen(QPen(token_color("overlay-text", 190)))
        painter.drawText(
            rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            QFontMetrics(font).elidedText(
                self._target_title, Qt.TextElideMode.ElideRight, int(rect.width())),
        )

    @property
    def recording_destination(self) -> str:
        return self._recording_destination

    def set_recording_destination(self, destination: str) -> None:
        """Keep the capture's destination visible through its transcription and cleanup."""
        self._recording_destination = destination
        self._apply_height()
        self.update()

    def set_language(self, code: str, choices) -> None:
        """Show the active dictation language when there is more than one."""
        code = code or ""
        if code != self._language and self._language and self.isVisible():
            self._language_changed_at = time.monotonic()
        self._language = code
        self._language_choices = tuple(choices or ())
        self._apply_height()
        self.update()

    def show_language_notice(self) -> None:
        """Briefly show the active language near the pointer; a repeat replays it."""
        if self.current_state == self.STATE_LANGUAGE and self.isVisible():
            self.animation_time = 0.0
            self.hidden_timer.start(config.OVERLAY_HIDE_DELAY_MS)
            self.update()
            return
        self.show_at_cursor(self.STATE_LANGUAGE)

    def _refresh_language(self) -> None:
        try:
            from services.speech import dictation_language

            settings = settings_manager.load_all_settings()
            choices = dictation_language.language_choices(settings)
            code = dictation_language.current_language(settings) if len(choices) > 1 else ""
        except Exception:
            logger.debug("Dictation language unavailable for the overlay", exc_info=True)
            choices, code = [], ""
        self._language_changed_at = None
        self.set_language(code, choices)

    def show_notice(self, text: str, *, done: bool = False) -> None:
        """Briefly show an action's outcome near the pointer, even while hidden.

        A recording, transcription or rewrite already on screen keeps its
        overlay and gets the text as a caption.

        Args:
            text: The outcome, such as "Select the text to change first".
            done: Whether it reports success (a check) rather than a problem.
        """
        if not text:
            return
        if (self.isVisible() and self._fading_since is None
                and self.current_state not in self._TRANSIENT_STATES | {self.STATE_IDLE}):
            self.show_caption(text)
            return
        self._notice, self._notice_done = text, done
        if self.current_state == self.STATE_NOTICE and self.isVisible():
            self.animation_time = 0.0
            self.stt_particles = []
            self._burst_fired = False
            self.hidden_timer.start(self._notice_ms())
            self.update()
            return
        self.show_at_cursor(self.STATE_NOTICE)

    def _notice_ms(self) -> int:
        return CAPTION_MS + _NOTICE_MS_PER_CHAR * len(self._notice)

    def _draw_notice_state(self, painter: QPainter) -> None:
        """A finished action's check, or a problem's mark beside its text."""
        if self._notice_done:
            self._draw_moment(painter, self._notice)
            return
        # A problem plays the moments' pop, ring and edge flash without the
        # celebration: the "!" gives a small head-shake instead of confetti.
        t = self.animation_time
        radius = 11.0
        left = 16.0
        center = QPointF(left + radius + moments.shake_offset(t, 0.2, 0.36, 2.6, 3), self.height() / 2)
        painter.setOpacity(moments.exit_opacity(t, self._transient_ms() / 1000))
        moments.draw_rings(painter, center, t, 0.0, ("warning",), reach=12.0, radius=radius)
        if not self._embedded:
            moments.draw_edge_flash(painter, QRectF(self.rect()), t, 0.0, "warning")
        moments.draw_disc(painter, center, t, 0.0, "warning", radius=radius)
        moments.draw_glyph(painter, center, t, 0.08, "bang")
        text_left = int(left + 2 * radius + 10)
        rect = QRect(text_left, 8, self.width() - text_left - 14, self.height() - 16)
        font = scaled_font(10, QFont.Weight.DemiBold)
        enter = moments.phase(t, 0.06, moments.LABEL_S)
        painter.setFont(font)
        painter.setPen(QPen(token_color("overlay-text", int(255 * enter))))
        painter.drawText(
            rect.translated(int(-8 * (1.0 - moments.ease_out_cubic(enter))), 0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
            self._fit_notice(font, rect),
        )
        painter.setOpacity(1.0)

    def _fit_notice(self, font: QFont, rect: QRect) -> str:
        """The notice, cut with an ellipsis if it would wrap past ``rect``."""
        metrics = QFontMetrics(font)
        flags = int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap)
        text = self._notice
        if metrics.boundingRect(rect, flags, text).height() <= rect.height():
            return text
        words = text.split()
        while len(words) > 1:
            words.pop()
            shorter = " ".join(words).rstrip(",;:—-") + "…"
            if metrics.boundingRect(rect, flags, shorter).height() <= rect.height():
                return shorter
        return metrics.elidedText(text, Qt.TextElideMode.ElideRight, rect.width())

    def show_caption(self, text: str) -> None:
        """Show a short notice, such as a microphone switch, with the waveform.

        Ignored while hidden: the status line carries the same news.
        """
        if not text or not self.isVisible():
            return
        self._caption = text
        self._caption_started = time.monotonic()
        self._caption_timer.start(CAPTION_MS)
        self.update()

    def _clear_caption(self) -> None:
        self._caption_timer.stop()
        if self._caption:
            self._caption = ""
            self.update()

    def _end_listening_extras(self) -> None:
        self._hands_free = False
        self._language_changed_at = None
        self._chip_rect = QRectF()
        if not (self._hover == "cancel" and self._cancel_shown()):
            # The × stays under a resting pointer from one stage to the next.
            self._set_hover("")
        self._clear_caption()

    def hide(self):
        """Hide the overlay; a result being worked on fades out first.

        The fade keeps nothing waiting: the text is already delivered, and a
        new recording or notice cancels it (see ``set_state``).
        """
        if self.isVisible() and self.current_state in self._FADING_STATES:
            if self._fading_since is None:
                self._fading_since = time.monotonic()
                self._sync_actions()
                self.hidden_timer.stop()
                if not self.timer.isActive():
                    self.timer.start(1000 // self.frame_rate)
            return
        self._finish_hide()

    def _finish_hide(self):
        """Hide now and stop animations."""
        self._fading_since = None
        # Hidden while parked over a snap: give back the raised window level,
        # or the next park would record it as the level to return to.
        level, self._unparked_level = self._unparked_level, None
        if level is not None:
            macos.set_level(self, level)
        self.timer.stop()
        self.hidden_timer.stop()

        self.current_state = self.STATE_IDLE
        self._result_text = ""
        self._reset_position()
        self.animation_time = 0.0
        self.cancel_progress = 0.0
        self._streaming_preview_text = ""
        self._anchor_pos = None
        self._unparked_at = None
        self._cornered = False
        if self._drag is not None:
            self._drag.reset()
        self._end_listening_extras()
        self._sync_actions()
        self._recording_destination = ""
        self._target_title = ""
        self._notice = ""
        self._collapse_from = []
        self._language = ""
        self._language_choices = ()
        if self.overlay_height != self._base_height:
            self.overlay_height = self._base_height
            self.setFixedSize(self.overlay_width, self.overlay_height)

        super().hide()

    def show_at_cursor(self, state: Optional[str] = None):
        """Show overlay near the cursor with optional state.

        Positions below-right of the cursor when possible, flipping and clamping
        so the overlay stays fully inside the monitor's available geometry.

        Args:
            state: Optional state to set. If None, uses current state or RECORDING as default.
        """
        if self._embedded and not self.parentWidget().isVisible():
            return
        shown = state or (self.STATE_RECORDING if self.current_state == self.STATE_IDLE
                          else self.current_state)
        if self._stood_in(shown):
            return
        self._anchor_pos = QCursor.pos()
        self._reposition_near_anchor()
        self.show()
        if self._embedded:
            self.raise_()

        if state is not None:
            self.set_state(state)
        elif self.current_state == self.STATE_IDLE:
            self.set_state(self.STATE_RECORDING)

        # Height may change when entering streaming; re-clamp after state apply.
        self._reposition_near_anchor()

    def closeEvent(self, event):
        self.timer.stop()
        self.hidden_timer.stop()
        self._caption_timer.stop()
        event.accept()

    def eventFilter(self, obj, event):
        from PyQt6.QtCore import QEvent

        if self._embedded and obj is self.parentWidget():
            if event.type() == QEvent.Type.Resize:
                self._apply_height()
                self._reposition_near_anchor()
            elif event.type() == QEvent.Type.Hide:
                self.hide()
        return super().eventFilter(obj, event)
