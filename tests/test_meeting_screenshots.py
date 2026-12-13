"""Meeting Snap uses the original time and only the active recording's folder."""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from meeting.persist.screenshots import list_screenshots, timestamp
from services.runtime.meeting import MeetingRuntime
from ui_qt.dialogs.meeting_screenshots import MeetingScreenshots, save_screenshot
from ui_qt.dialogs.transcript_viewer_dialog import TranscriptViewerDialog
from ui_qt.ui_controller import UIController


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class Snap(QObject):
    kept = pyqtSignal(QImage)
    dropped = pyqtSignal()
    failed = pyqtSignal(str)


def _image():
    image = QImage(120, 80, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.blue)
    return image


def test_snap_to_reader_roundtrip(app, tmp_path):
    snap = Snap()
    ui = SimpleNamespace(
        _meeting_snap=None, snap_support=lambda: (True, ""), start_snap=Mock(return_value=snap),
        on_meeting_screenshot_folder=lambda mid: str(tmp_path), _update_screen=Mock(),
    )
    UIController._on_meeting_snap(ui, "m_1", 3723)
    UIController._on_meeting_snap(ui, "m_1", 3724)
    assert ui.start_snap.call_count == 1
    assert "01:02:03" in ui.start_snap.call_args.kwargs["hint"]
    snap.kept.emit(_image())
    assert ui._meeting_snap is None
    ui._update_screen.assert_called_once_with(
        "meeting", "show_meeting_screenshot", "m_1", str(tmp_path), 3723
    )
    save_screenshot(str(tmp_path), 12, _image())
    save_screenshot(str(tmp_path), 12, _image())
    (tmp_path / "snap-bad.png").write_bytes(b"bad")
    assert [s for s, _ in list_screenshots(str(tmp_path))] == [12, 12, 3723]
    gallery = MeetingScreenshots(str(tmp_path))
    assert gallery.times.currentItem().text() == timestamp(3723)
    assert gallery.image.pixelColor(0, 0).name() == "#0000ff"
    reader = TranscriptViewerDialog()
    reader.set_meeting_document({"meeting_id": "m_1", "spool_dir": str(tmp_path)})
    assert not reader.nav_bar.isHidden()  # even without sections, pages or raw text
    assert not reader.screenshots_btn.isHidden()
    assert "3" in reader.screenshots_btn.text()
    reader.set_meeting_document({"meeting_id": "m_2"})
    assert reader.screenshots_btn.isHidden()
    gallery.close()
    reader.close()


def test_no_capture_if_meeting_changed_paused_or_deleted(tmp_path):
    meeting = {"status": "active", "spool_dir": str(tmp_path)}
    runtime = SimpleNamespace(
        _engine=SimpleNamespace(meeting_id="m_1"), is_active=True,
        _repository=lambda: SimpleNamespace(get_meeting=lambda mid: meeting),
    )
    assert MeetingRuntime.live_screenshot_folder(runtime, "m_1") == str(tmp_path)
    assert not MeetingRuntime.live_screenshot_folder(runtime, "m_2")
    meeting["status"] = "paused"
    assert not MeetingRuntime.live_screenshot_folder(runtime, "m_1")
    with pytest.raises(OSError):
        save_screenshot(str(tmp_path / "missing"), 10, _image())
    assert not (tmp_path / "missing").exists()


def test_live_runtime_enables_capture_and_cancels_on_end(app):
    from meeting.clock import MeetingClock

    ui = UIController()
    try:
        runtime = MeetingRuntime(SimpleNamespace(meeting_active=False))
        runtime.meeting_state_changed.connect(ui.on_meeting_state_changed)
        tab = ui.main_window.meeting_mode_tab
        ui.on_meeting_state_changed({"active": False, "meeting_id": "old", "display_title": "Old"})
        ui.on_meeting_state_changed({"active": False, "status": "starting"})
        engine = SimpleNamespace(meeting_id="new", clock=MeetingClock())
        runtime._announce_started(engine, {}, cloud=False, demo=False)
        assert "display_title" not in tab._identity
        assert tab.live_snap_button.isEnabled()
        requested = []
        tab.live_snap_requested.connect(lambda mid, seconds: requested.append(mid))
        tab.live_snap_button.click()
        assert requested == ["new"]
        snap = ui._meeting_snap = Mock()
        ui.on_meeting_state_changed({"active": True, "status": "ending"})
        snap.drop.assert_called_once_with()
        assert not tab.live_snap_button.isEnabled()
    finally:
        ui._meeting_snap = None
        ui.cleanup()


def test_save_screenshot_adds_png_suffix_before_overwrite_check(app, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QFileDialog

    save_screenshot(str(tmp_path), 7, _image())
    gallery = MeetingScreenshots(str(tmp_path))

    def accept(dialog):
        dialog.selectFile(str(tmp_path / "review"))
        return True

    monkeypatch.setattr(QFileDialog, "exec", accept)
    gallery.save_button.click()
    assert QImage(str(tmp_path / "review.png")) == gallery.image
    gallery.close()
