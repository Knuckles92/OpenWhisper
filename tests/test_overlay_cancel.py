"""The × on the dictation overlay: when it is up, and what a click does."""
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
LISTENING = ("recording", "streaming", "command_listening")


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


@pytest.mark.parametrize("state", LISTENING + WORKING)
def test_a_click_asks_to_cancel_while_recording_and_in_every_working_stage(overlay, state):
    spy = QSignalSpy(overlay.cancel_requested)
    overlay.show_at_cursor(state)
    QTest.mouseClick(overlay, Qt.MouseButton.LeftButton, pos=QPoint(20, 60))
    assert len(spy) == 0
    _click_cancel(overlay)
    assert len(spy) == 1


@pytest.mark.parametrize("state", ["canceling", "copied", "notice"])
def test_no_button_without_a_dictation_to_cancel(overlay, state):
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
    overlay.show_at_cursor(overlay.STATE_NOTICE)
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
    assert not overlay._cancel_shown()
    overlay.set_walkthrough_controls(False)
    overlay.set_state(overlay.STATE_PROCESSING)
    assert not overlay._cancel_shown()
    overlay._finish_hide()
    overlay.show_at_cursor(overlay.STATE_PROCESSING)
    assert overlay._cancel_shown()


def test_the_language_chip_keeps_clear_of_the_button_while_recording(overlay, monkeypatch):
    monkeypatch.setattr(overlay, "_chip_visible", lambda: True)
    monkeypatch.setattr(overlay, "_chip_clickable", lambda: True)
    overlay.show_at_cursor(overlay.STATE_RECORDING)
    overlay.grab()
    assert overlay._chip_rect.right() < overlay._cancel_rect().left()
    assert overlay._hit(overlay._chip_rect.center()) == "language"
    assert overlay._hit(overlay._cancel_rect().center()) == "cancel"


def test_the_button_stays_put_when_recording_stops(overlay):
    overlay.show_at_cursor(overlay.STATE_RECORDING)
    left = overlay.content_width()
    assert left == overlay.width() - waveform_overlay._CANCEL_STRIP  # no slide to wait for
    overlay.set_state(overlay.STATE_PROCESSING)
    assert overlay.content_width() == left


def test_settings_preview_has_no_button():
    preview = WaveformOverlay(preview=True)
    preview.set_state(preview.STATE_TRANSCRIBING)
    assert not preview._cancel_shown()
    preview.timer.stop()


def test_hover_survives_the_next_stage_and_ends_with_the_job(overlay, monkeypatch):
    monkeypatch.setattr("ui_qt.widgets.buttons.compositor_managed", lambda: False)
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
    assert not embedded.testAttribute(transparent)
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


@pytest.mark.parametrize("stream_closed", [False, True])
@pytest.mark.parametrize("held_s", [0.1, 3.0])
def test_releasing_push_and_hold_after_the_button_transcribes_nothing(stream_closed, held_s):
    from services.runtime.hotkeys import HotkeyRuntime
    from services.runtime.transcription import TranscriptionRuntime

    controller = Mock()
    recorder = controller.recorder
    recorder.is_recording, recorder.capture_canceled = False, False
    runtime = TranscriptionRuntime(controller)

    def start():
        recorder.is_recording = True
        return True

    def discard():
        recorder.capture_canceled = True
        recorder.is_recording = not stream_closed

    recorder.cancel_recording.side_effect = discard
    controller.start_recording.side_effect = start
    controller.cancel.side_effect = runtime.cancel
    controller.stop_recording.side_effect = runtime.stop_recording
    hotkeys = HotkeyRuntime(controller)

    pressed = time.monotonic()
    hotkeys.record_key_pressed(pressed)
    UIController._on_overlay_cancel(SimpleNamespace(on_record_cancel=controller.cancel))
    hotkeys.record_key_released(pressed + held_s)

    recorder.cancel_recording.assert_called_once()
    controller.stop_recording.assert_not_called()
    recorder.stop_recording.assert_not_called()
    assert not runtime.has_active_job


@pytest.fixture
def floating(overlay, monkeypatch):
    monkeypatch.setattr(waveform_overlay, "_platform_takes_overlay_clicks", lambda: True)
    overlay._takes_clicks_quietly = True
    return overlay


def _press(widget, key):
    pos = widget._control_rects[key].center().toPoint()
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=pos)


@pytest.mark.parametrize("state", LISTENING)
def test_stop_uses_the_same_path_as_the_window_and_never_cancels(floating, state):
    stop, cancel = Mock(), QSignalSpy(floating.cancel_requested)
    floating.stop_requested.connect(lambda: UIController.stop_recording(SimpleNamespace(on_record_stop=stop)))
    floating.show_at_cursor(state)
    assert tuple(floating._control_rects) == ("stop", "cancel")
    assert floating._control_rects["stop"].height() >= 40
    _press(floating, "stop")
    stop.assert_called_once_with()
    assert not cancel


@pytest.mark.parametrize("success", [True, False])
def test_copy_preview_keeps_listening_and_uses_current_words(floating, success):
    ui = SimpleNamespace(overlay=floating, copy_to_clipboard=Mock(return_value=success), set_status=Mock())
    floating.copy_requested.connect(lambda text: UIController._on_overlay_copy(ui, text))
    floating.show_at_cursor("streaming")
    floating.update_streaming_text("  ")
    assert "copy" not in floating._control_rects
    floating.update_streaming_text("first")
    floating.update_streaming_text("first and second")
    assert tuple(floating._control_rects) == ("stop", "copy", "cancel")
    _press(floating, "copy")
    ui.copy_to_clipboard.assert_called_once_with("first and second")
    assert floating._copy_feedback == ("copied" if success else "failed")
    assert floating.current_state == "streaming"
    assert not floating.hidden_timer.isActive()
    floating.clear_streaming_text()
    assert not floating._copy_feedback
    assert tuple(floating._control_rects) == ("stop", "cancel")


def test_only_a_retiring_job_can_offer_its_final_text(floating):
    copied = QSignalSpy(floating.copy_requested)
    floating.show_result("hidden")
    assert not floating.isVisible()
    floating.show_at_cursor("transcribing")
    floating.hide()
    floating.show_result("   ")
    assert not floating._result_text
    floating.show_result("Final text.")
    assert floating.hidden_timer.isActive()
    assert tuple(floating._control_rects) == ("copy_final",)
    _press(floating, "copy_final")
    assert list(copied) == [["Final text."]]
    floating.set_state("recording")
    assert not floating._result_text and not floating.hidden_timer.isActive()
    floating.show_result("stale")
    assert tuple(floating._control_rects) == ("stop", "cancel")
    floating.set_state("cleaning")
    floating.show_result("another")
    floating.hidden_timer.timeout.emit()
    assert not floating.isVisible() and not floating._result_text


def test_unsafe_clicks_can_discard_but_cannot_trigger_paste(overlay, monkeypatch):
    monkeypatch.setattr(waveform_overlay, "_platform_takes_overlay_clicks", lambda: False)
    overlay.show_at_cursor("streaming")
    overlay.update_streaming_text("preview")
    assert tuple(overlay._control_rects) == ("cancel",)


def test_walkthrough_uses_recorder_acknowledgement_for_pause_and_resume(floating):
    requests = QSignalSpy(floating.walkthrough_pause_requested)
    floating.set_walkthrough_controls(True)
    floating.show_at_cursor("recording")
    _press(floating, "pause")
    assert "pause" in floating._control_rects  # recorder has not accepted it yet
    floating.set_walkthrough_paused(True)
    _press(floating, "resume")
    assert list(requests) == [[True], [False]]
    floating.set_walkthrough_paused(False)
    assert tuple(floating._control_rects) == ("snap", "pause", "finish")


def test_all_rail_icons_paint_without_errors(floating):
    def paint():
        for key in floating._control_rects:
            floating._hover = key
            with patch.object(waveform_overlay.logger, "error") as error:
                floating.grab()
            error.assert_not_called()

    floating.show_at_cursor("streaming")
    floating.update_streaming_text("Listening now")
    paint()
    for copied in (True, False):
        floating.show_copy_feedback(copied)
        paint()
    floating.set_state("cleaning")
    floating.show_result("Finished.")
    paint()
    floating.set_walkthrough_controls(True)
    floating.set_state("recording")
    paint()
    floating.set_walkthrough_paused(True)
    paint()


@pytest.mark.parametrize("held", [0.1, 1.0])
def test_releasing_a_hold_after_overlay_stop_does_not_cancel_or_stop_again(held):
    from services.runtime.hotkeys import HotkeyRuntime

    controller = Mock()
    controller.recorder.is_recording = False
    hotkeys = HotkeyRuntime(controller)
    hotkeys.record_key_pressed(10.0)
    controller.recorder.is_recording = True
    hotkeys._on_recording_state_changed(False)  # Stop acknowledged, still in post-roll
    hotkeys.record_key_released(10.0 + held)
    controller.stop_recording.assert_not_called()
    controller.cancel.assert_not_called()


def test_double_clicking_stop_does_not_cancel_the_new_job(floating):
    canceled = QSignalSpy(floating.cancel_requested)
    floating.stop_requested.connect(lambda: floating.set_state("processing"))
    floating.show_at_cursor("recording")
    position = floating._control_rects["stop"].center().toPoint()
    _press(floating, "stop")
    assert floating._hit(QPointF(position)) == "cancel"
    QTest.mouseDClick(floating, Qt.MouseButton.LeftButton, pos=position)
    assert not canceled


def test_long_badge_is_elided_before_the_chip_and_actions(floating):
    floating.show_at_cursor("recording")
    floating.set_recording_destination("Very long destination " * 4)
    floating.set_language("en", ["en", "es"])
    floating.grab()
    assert floating._badge_rect.right() < floating._chip_rect.left()
    assert floating._chip_rect.right() < floating.content_width()
