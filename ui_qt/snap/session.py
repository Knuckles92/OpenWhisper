"""One snap from hotkey to kept image: capture, overlay, outcome.

``start_snap`` grabs every screen before any of our UI appears, then opens
an overlay on each (on Hyprland, the focused screen alone), so the user can
select on whichever screen holds what they want. Asked for the whole screen
or the window under the pointer instead, it grabs the pointer's screen and
keeps that, or the window's part of it, with no overlay. The session it
returns reports exactly one outcome (``kept``, ``dropped`` or ``failed``),
never from inside ``start_snap``, so callers connect after it returns.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from functools import partial
from typing import Protocol

from PyQt6.QtCore import (
    QCoreApplication,
    QEventLoop,
    QObject,
    QRect,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt6 import sip
from PyQt6.QtGui import QCursor, QGuiApplication, QImage, QScreen
from PyQt6.QtWidgets import QWidget

from services.settings import SettingsKey, resolve_snap_to_edges, settings_manager
from ui_qt.snap import capture, export, macos, macos_capture, pointed
from ui_qt.snap.overlay import SnapOverlay
from ui_qt.snap.support import snap_support

logger = logging.getLogger(__name__)

CAPTURE_FAILED = "Couldn't capture the screen. Try again in a moment."
NO_SCREEN = "There's no screen to capture."

#: What a snap keeps: a region drawn on the overlay, or at once, the whole
#: screen under the pointer or the window under it.
REGION, SCREEN, WINDOW, DRAW = "region", "screen", "window", "draw"

#: Sessions still waiting on their outcome. Holding them here lets a caller
#: write ``start_snap().kept.connect(...)`` without keeping the session.
_live: set[SnapSession] = set()


class Parkable(Protocol):
    """A window that stays in sight above an open snap, out of the way."""

    def park(self, area: QRect) -> None:
        """Move into a corner of ``area`` (global coordinates), above the overlay."""

    def unpark(self) -> None:
        """Go back to where it was before ``park``."""


def _unpark(windows: list[Parkable]) -> None:
    for window in windows:
        if not (isinstance(window, QObject) and sip.isdeleted(window)):
            window.unpark()
    windows.clear()


class SnapSession(QObject):
    """A snap in progress. Emits exactly one of ``kept``, ``dropped`` or ``failed``.

    ``keep()`` and ``drop()`` act like Enter and Esc and emit before they
    return; ``keep()`` while the capture is still pending emits once the
    screen has been captured. After the outcome ``active`` is False and the
    overlays are closed and deleted; the session itself stays a valid object.

    One selection at a time: starting one on a screen clears any other.
    """

    #: The annotated crop in device pixels; its devicePixelRatio is the screen's.
    kept = pyqtSignal(QImage)
    #: The user cancelled: Esc, the Cancel button, or the overlay was closed.
    dropped = pyqtSignal()
    #: Capture failed or isn't supported here; a short user-facing reason.
    failed = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # One per covered screen, the pointer's first.
        self._overlays: list[SnapOverlay] = []
        self._screens: list[QScreen] = []
        self._window_targets: list[tuple[QRect, ...]] = []
        self._hint = ""
        self._draw = False
        self._hidden: list[QWidget] = []
        self._float_above: tuple[Parkable, ...] = ()
        self._parked: list[Parkable] = []
        self._decided = False
        self._keep_when_captured = False
        # The window to keep, in the pointer's screen's logical pixels.
        self._crop: QRect | None = None
        # Where the kept image came from, in global logical coordinates.
        self.capture_rect: QRect | None = None
        self._failure = ""
        self._native_capture: macos_capture.Capture | None = None
        # Owned timers: they die with the session, never firing at a dead one.
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.timeout.connect(self._capture)
        self._notice = QTimer(self)
        self._notice.setSingleShot(True)
        self._notice.setInterval(0)
        self._notice.timeout.connect(self._emit_failure)
        # Guard against the owner disappearing mid-snap. Disconnect these
        # before reporting an outcome: after deleteLater(), Python can collect
        # the callbacks before Qt emits destroyed during a burst of captures.
        self._restore_connection = None
        self._unpark_connection = None

    @property
    def active(self) -> bool:
        """True while the capture is pending or the overlays are open."""
        return not self._decided

    @property
    def _overlay(self) -> SnapOverlay | None:
        """Where a keep comes from: the selection's screen, else the pointer's."""
        if not self._overlays:
            return None
        for overlay in self._overlays:
            if overlay.selection is not None:
                return overlay
        pointed = QGuiApplication.screenAt(QCursor.pos())
        for overlay in self._overlays:
            if overlay._screen is pointed:
                return overlay
        return self._overlays[0]

    def keep(self) -> None:
        """As Enter: keep the selection, or the whole screen when there is none."""
        if self._decided:
            return
        if self._overlay is not None:
            self._overlay.keep()
        else:
            self._keep_when_captured = True

    def drop(self) -> None:
        """As Esc (always the whole snap, even while a label is being typed)."""
        if self._decided:
            return
        if self._overlay is not None:
            self._overlay.drop()
            return
        self._settle.stop()
        if self._native_capture is not None:
            self._native_capture.cancel()
        self._restore_windows()
        self._finish(self.dropped.emit)

    # ---- capture ----

    def _start(
        self, keep_out: Sequence[QWidget], hint: str, float_above: Sequence[Parkable],
        take: str = REGION, front: bool = False, click_at: tuple[int, int] | None = None,
        screen: QScreen | None = None,
    ) -> None:
        supported, reason = snap_support()
        if not supported:
            self._fail_soon(reason)
            return
        if screen is not None:
            screens = [screen] if screen in QGuiApplication.screens() else []
        elif click_at is None:
            screens = capture.screens_to_cover()
        else:
            screen = capture.screen_at_click(click_at)
            screens = [screen] if screen is not None else []
        if not screens:
            self._fail_soon(NO_SCREEN)
            return
        self._draw = take == DRAW
        if take in (SCREEN, WINDOW, DRAW):
            screens = screens[:1]
            self._keep_when_captured = not self._draw
            if take == WINDOW:
                self._crop = pointed.window_under_pointer(screens[0], keep_out, front=front)
        if not self._keep_when_captured:
            self._window_targets = [pointed.window_targets(item, keep_out) for item in screens]
        self._screens, self._hint = screens, hint
        self._float_above = tuple(float_above)
        # Opening the overlay makes OpenWhisper active on macOS; whoever
        # had the focus gets it back at the end (``_finish``).
        macos.remember_focus()
        if take == SCREEN and (click_at is not None or screen is not None):
            self._native_capture = macos_capture.start(screens[0], keep_out, self)
            if self._native_capture is not None:
                self._native_capture.finished.connect(self._on_native_capture)
                return
        self._hidden.extend(capture.hide_windows(keep_out))
        if self._hidden:
            self._restore_connection = self.destroyed.connect(
                partial(capture.restore_windows, self._hidden)
            )
        if not self._hidden and not self._keep_when_captured:
            self._capture()
            return
        # Let the hide reach the window system, then give the compositor a
        # couple of frames to stop drawing those windows before grabbing.
        if click_at is None and screen is None:
            QCoreApplication.processEvents(
                QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
            )
        if not self._decided:
            # A keep reports from the event loop, after start_snap returns.
            self._settle.start(capture.settle_ms(screens[0]) if self._hidden else 0)

    def _capture(self) -> None:
        if self._decided:
            return
        try:
            images = [capture.grab(screen) for screen in self._screens]
        finally:
            self._restore_windows()
        self._captured(images)

    def _on_native_capture(self, image: QImage | None) -> None:
        if not self._decided:
            self._captured([image])

    def _captured(self, images: list[QImage | None]) -> None:
        if images[0] is None:
            self._fail_soon(CAPTURE_FAILED)
        elif self._keep_when_captured:
            whole = export.render(images[0], self._crop) if self._crop else images[0]
            area = self._screens[0].geometry()
            self.capture_rect = (self._crop.translated(area.topLeft())
                                 if self._crop else QRect(area))
            self._finish(lambda: self.kept.emit(whole))
        else:
            # Another screen that couldn't be captured is left uncovered.
            self._open([(s, i, targets) for s, i, targets in
                        zip(self._screens, images, self._window_targets) if i is not None])

    def _restore_windows(self) -> None:
        if self._restore_connection is not None:
            self.destroyed.disconnect(self._restore_connection)
            self._restore_connection = None
        capture.restore_windows(self._hidden)
        self._hidden.clear()

    def _open(self, frozen: list[tuple[QScreen, QImage, tuple[QRect, ...]]]) -> None:
        snap_enabled = resolve_snap_to_edges()
        hint = " · ".join(filter(None, (self._hint, "S toggles snapping")))
        for screen, image, targets in frozen:
            overlay = SnapOverlay(image, screen, hint=hint, snap_enabled=snap_enabled,
                                  targets=targets)
            overlay.kept.connect(self._on_kept)
            overlay.dropped.connect(self._on_dropped)
            overlay.selecting.connect(partial(self._on_selecting, overlay))
            overlay.snap_toggled.connect(self._set_snap_enabled)
            overlay.box_infill_toggled.connect(self._set_box_infill)
            overlay.redact_style_changed.connect(self._set_redact_style)
            # An overlay outliving its session would cover the screen for good.
            self.destroyed.connect(overlay.deleteLater)
            self._overlays.append(overlay)
        # The pointer's screen opens last, so it has the focus for Enter and Esc.
        for overlay in reversed(self._overlays):
            overlay.present()
        if self._draw:
            self._overlays[0].start_drawing()
        area = self._screens[0].geometry()
        if self._float_above:
            self._unpark_connection = self.destroyed.connect(partial(_unpark, self._parked))
        for window in self._float_above:
            window.park(area)
            self._parked.append(window)

    def _set_snap_enabled(self, enabled: bool) -> None:
        settings_manager.save_setting(SettingsKey.SNAP_TO_EDGES, enabled)
        for overlay in self._overlays:
            overlay.set_snap_enabled(enabled)

    def _set_box_infill(self, enabled: bool) -> None:
        for overlay in self._overlays:
            overlay.set_box_infill(enabled)

    def _set_redact_style(self, style: str) -> None:
        for overlay in self._overlays:
            overlay.set_redact_style(style)

    def _on_selecting(self, chosen: SnapOverlay) -> None:
        """The selection moved to ``chosen``'s screen: clear the rest, focus it."""
        for overlay in self._overlays:
            if overlay is not chosen and overlay.selection is not None:
                overlay.clear_selection()
        if not chosen.isActiveWindow():
            chosen.activateWindow()
            chosen.setFocus()

    # ---- outcome ----

    def _on_kept(self, image: QImage) -> None:
        overlay = self.sender() or self._overlay
        if overlay is not None:
            selection = overlay.selection
            self.capture_rect = (selection if selection is not None else overlay.rect()).translated(
                overlay.pos())
        self._finish(lambda: self.kept.emit(image))

    def _on_dropped(self) -> None:
        self._finish(self.dropped.emit)

    def _fail_soon(self, reason: str) -> None:
        """Fail now, but report it from the event loop: never inside start_snap."""
        logger.info("Snap failed: %s", reason)
        self._decided = True
        self._failure = reason
        self._notice.start()

    def _emit_failure(self) -> None:
        try:
            self.failed.emit(self._failure)
        finally:
            _live.discard(self)

    def _finish(self, emit: Callable[[], None]) -> None:
        """Hide the overlay first: the live screen is back while callers handle it."""
        if self._decided:
            return
        self._decided = True
        overlays, self._overlays = self._overlays, []
        for overlay in overlays:
            overlay.hide()
        if self._unpark_connection is not None:
            self.destroyed.disconnect(self._unpark_connection)
            self._unpark_connection = None
        _unpark(self._parked)
        macos.return_focus()
        try:
            emit()
        finally:
            for overlay in overlays:
                overlay.deleteLater()
            _live.discard(self)


def start_snap(
    *,
    keep_out: Sequence[QWidget] = (),
    hint: str = "",
    float_above: Sequence[Parkable] = (),
    parent: QObject | None = None,
    take: str = REGION,
    front: bool = False,
    click_at: tuple[int, int] | None = None,
    screen: QScreen | None = None,
) -> SnapSession:
    """Freeze the screens and open an overlay on each (Qt thread only).

    Args:
        keep_out: Our windows that must not appear in the shot. Those kept
            out with ``keep_out_of_screenshots`` stay on screen. Automatic
            captures on macOS 14+ filter them out natively; other captures
            hide them around the grab, then show them again.
        hint: Shown in the pill at the top, before "Enter to keep · Esc to cancel".
        float_above: Windows that stay in sight while the overlay is open,
            parked in a corner above it and put back once the snap ends.
        parent: Optional owner of the returned session.
        take: ``REGION`` opens the overlay; ``SCREEN`` and ``WINDOW`` keep
            the screen under the pointer, or the window under it, at once.
            A pointer on one of ``keep_out`` means the window in front.
            ``DRAW`` opens the overlay ready to draw on the whole screen.
        front: For ``WINDOW``, keep the window in front whatever the
            pointer is on: the snap was asked for from our own windows.
        click_at: For an automatic ``SCREEN`` capture on Windows, the native
            coordinates of the click that triggered the capture.
        screen: For a live annotation, the screen the mark was drawn on.

    Returns:
        The session; connect to its signals right away. One outcome follows,
        always after this function has returned.
    """
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        raise RuntimeError("start_snap must be called on the Qt thread")
    session = SnapSession(parent)
    _live.add(session)
    session._start(tuple(keep_out), hint, tuple(float_above), take, front, click_at, screen)
    return session
