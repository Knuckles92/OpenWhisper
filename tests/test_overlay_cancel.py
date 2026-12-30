"""The × on the dictation overlay: when it is up, and what a click does."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QWidget

from ui_qt.overlays import waveform_overlay
from ui_qt.overlays.waveform_overlay import WaveformOverlay
from ui_qt.ui_controller import UIController
from ui_qt.utils.omarchy_theme import palette_from_colors
from ui_qt.utils.palette import DARK_PALETTE, LIGHT_PALETTE, current_palette, set_current_palette

WORKING = ("processing", "transcribing", "cleaning", "rewriting", "large_file_splitting")


@pytest.fixture
def overlay():
    widget = WaveformOverlay()
    yield widget
    widget._finish_hide()
    widget.close()


@pytest.fixture
def embedded():
    host = QWidget()
    host.resize(600, 400)
    host.show()
    yield WaveformOverlay(host)
    host.close()


def _cancel_point(widget) -> QPoint:
    widget._strip_since -= 1  # the strip has slid in
    return widget._cancel_rect().center().toPoint()


def _click_cancel(widget) -> None:
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=_cancel_point(widget))


def _hover(widget, position) -> None:
    # Sent directly: offscreen Qt need not deliver a global pointer warp.
    QApplication.sendEvent(widget, QMouseEvent(
        QEvent.Type.MouseMove, QPointF(position), Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))


@pytest.mark.parametrize("state", WORKING)
def test_a_click_asks_to_cancel_in_every_working_stage(overlay, state):
    spy = QSignalSpy(overlay.cancel_requested)
    overlay.show_at_cursor(state)
    QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=QPoint(20, 60))
    assert len(spy) == 0
    _click_cancel(overlay)
    assert len(spy) == 1


@pytest.mark.parametrize("state", ["recording", "streaming", "command_listening", "canceling", "copied", "notice"])
def test_no_button_before_recording_stops_or_after_the_text_lands(overlay, state):
    spy = QSignalSpy(overlay.cancel_requested)
    overlay.show_at_cursor(state)
    assert not overlay._cancel_shown()
    _click_cancel(overlay)
    assert len(spy) == 0


def test_a_result_already_delivered_cannot_be_canceled(overlay):
    spy = QSignalSpy(overlay.cancel_requested)
    overlay.show_at_cursor(overlay.STATE_TRANSCRIBING)
    _hover(overlay, _cancel_point(overlay))
    overlay.hide()  # the text landed; the overlay fades out
    assert overlay.isVisible() and overlay._hover == ""
    _click_cancel(overlay)
    assert len(spy) == 0


def test_the_whole_strip_takes_the_click_and_the_content_keeps_clear(overlay):
    spy = QSignalSpy(overlay.cancel_requested)
    overlay.show_at_cursor(overlay.STATE_RECORDING)
    assert overlay.content_width() == overlay.width()
    overlay.set_state(overlay.STATE_TRANSCRIBING)
    overlay._strip_since -= 1
    left = overlay.width() - waveform_overlay._CANCEL_STRIP
    assert overlay.content_width() == left
    assert overlay._status_rect().right() < left
    for spot in (QPoint(left + 2, 2), QPoint(overlay.width() - 2, overlay.height() - 2)):
        QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=spot)
    assert len(spy) == 2
    QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=QPoint(left - 2, 40))
    assert len(spy) == 2


@pytest.mark.parametrize("state", ["processing", "transcribing"])
def test_the_progress_bar_stops_at_the_strip(overlay, state):
    overlay.show_at_cursor(state)
    overlay._strip_since -= 1
    overlay.timer.stop()

    def bar_row():
        image = overlay.grab().toImage()
        ratio = image.devicePixelRatio()
        y = int((overlay._base_height - 4.5) * ratio)
        return [image.pixel(int(x * ratio), y) for x in range(overlay.width())]

    before = bar_row()
    overlay.set_transcription_position(1.0)
    overlay._position_shown = 1.0
    changed = [x for x, (a, b) in enumerate(zip(before, bar_row(), strict=True)) if a != b]
    left = overlay.width() - waveform_overlay._CANCEL_STRIP
    assert changed and left - 20 < changed[-1] < left


def test_the_layout_holds_still_while_the_result_fades(overlay):
    overlay.show_at_cursor(overlay.STATE_TRANSCRIBING)
    overlay._strip_since -= 1
    width = overlay.content_width()
    overlay.hide()
    assert overlay.content_width() == width < overlay.width()
    overlay._finish_hide()
    assert overlay.content_width() == overlay.width()


def test_a_walkthrough_has_no_one_click_discard(overlay):
    overlay.set_walkthrough_controls(True)
    overlay.show_at_cursor(overlay.STATE_RECORDING)
    overlay.set_walkthrough_controls(False)
    overlay.set_state(overlay.STATE_PROCESSING)
    assert not overlay._cancel_shown()
    overlay._finish_hide()
    overlay.show_at_cursor(overlay.STATE_PROCESSING)
    assert overlay._cancel_shown()


def test_settings_preview_has_no_button():
    preview = WaveformOverlay(preview=True)
    preview.set_state(preview.STATE_TRANSCRIBING)
    assert not preview._cancel_shown()
    preview.timer.stop()


def test_hover_survives_the_next_stage_and_ends_with_the_job(overlay):
    overlay.show_at_cursor(overlay.STATE_PROCESSING)
    _hover(overlay, _cancel_point(overlay))
    assert overlay._hover == "cancel"
    assert overlay.cursor().shape() == Qt.CursorShape.PointingHandCursor
    overlay.set_state(overlay.STATE_TRANSCRIBING)
    assert overlay._hover == "cancel"
    overlay.set_state(overlay.STATE_CANCELING)
    assert overlay._hover == ""
    assert not overlay._hotkey_hint.isVisible()


@pytest.mark.parametrize("hotkey, text", [("Num -", "Cancel dictation · Num -"), ("", "Cancel dictation")])
def test_tooltip_names_the_button_and_its_shortcut(overlay, monkeypatch, hotkey, text):
    monkeypatch.setattr("ui_qt.widgets.buttons.compositor_managed", lambda: False)
    overlay.set_control_hotkeys("", "", hotkey)
    overlay.show_at_cursor(overlay.STATE_CLEANING)
    _hover(overlay, _cancel_point(overlay))
    assert overlay._hotkey_hint.isVisible()
    assert overlay._hotkey_hint._text_label.text() == text


def test_embedded_overlay_takes_the_mouse_only_while_the_button_is_up(embedded):
    transparent = Qt.WidgetAttribute.WA_TransparentForMouseEvents
    spy = QSignalSpy(embedded.cancel_requested)
    embedded.show_at_cursor(embedded.STATE_RECORDING)
    assert embedded.testAttribute(transparent)
    embedded.set_state(embedded.STATE_TRANSCRIBING)
    assert not embedded.testAttribute(transparent)
    _click_cancel(embedded)
    assert len(spy) == 1
    embedded.set_state(embedded.STATE_CANCELING)
    assert embedded.testAttribute(transparent)
    embedded.set_state(embedded.STATE_CLEANING)
    embedded.hide()
    assert embedded.testAttribute(transparent)


def test_button_runs_the_same_cancel_as_the_shortcut():
    calls = []
    UIController._on_overlay_cancel(SimpleNamespace(on_record_cancel=lambda: calls.append("cancel")))
    UIController._on_overlay_cancel(SimpleNamespace(on_record_cancel=None))
    assert calls == ["cancel"]


@pytest.mark.parametrize("palette", [
    DARK_PALETTE, LIGHT_PALETTE,
    palette_from_colors({"background": "#1a1b26", "foreground": "#a9b1d6", "red": "#f7768e"}, "dark"),
])
def test_button_paints_in_every_theme(overlay, palette):
    previous = current_palette()
    set_current_palette(palette)
    try:
        for state in WORKING:
            overlay.show_at_cursor(state)
            for hover in ("", "cancel"):
                overlay._hover = hover
                with patch.object(waveform_overlay.logger, "error") as error:
                    overlay.grab()
                error.assert_not_called()
    finally:
        set_current_palette(previous)
