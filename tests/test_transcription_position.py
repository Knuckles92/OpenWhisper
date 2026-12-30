"""The progress bar shown while local Whisper decodes a recording."""
import io
import json
from types import SimpleNamespace

import pytest

from services.audio import isolated_worker
from services.audio.isolated import _fraction_reporter
from ui_qt.overlays.waveform_overlay import WaveformOverlay
from ui_qt.widgets.transcription_progress import (
    ProgressStage,
    TranscriptionProgressPanel,
)


class _Model:
    def transcribe(self, audio, **options):
        segments = [SimpleNamespace(text=" a", start=0.0, end=20.0),
                    SimpleNamespace(text=" b", start=20.0, end=50.0)]
        info = SimpleNamespace(duration=80.0, language="en", language_probability=1.0)
        return iter(segments), info


def _decode(**request):
    protocol = io.StringIO()
    result = isolated_worker._transcribe_whisper(
        _Model(), {"id": 7, "audio_path": "a.wav", "options": {}, **request}, protocol)
    return result, [json.loads(line) for line in protocol.getvalue().splitlines()]


def test_worker_reports_each_segment_end_when_asked():
    result, sent = _decode(report_position=True)
    assert sent == [{"id": 7, "progress": [20.0, 80.0]}, {"id": 7, "progress": [50.0, 80.0]}]
    assert [s["text"] for s in result["segments"]] == [" a", " b"]


def test_worker_stays_quiet_when_not_asked():
    assert _decode()[1] == []


def test_fraction_is_clamped_and_needs_a_duration():
    seen = []
    report = _fraction_reporter(seen.append)
    for done, total in ((2.0, 8.0), (9.0, 8.0), (1.0, 0.0)):
        report(done, total)
    assert seen == [0.25, 1.0]


@pytest.fixture
def overlay(qapp):
    widget = WaveformOverlay()
    yield widget
    widget.timer.stop()
    widget.deleteLater()


def test_overlay_shows_each_work_stage_its_own_position(overlay):
    overlay.set_state(overlay.STATE_RECORDING)
    overlay.set_transcription_position(0.5)
    assert overlay._position is None

    overlay.set_state(overlay.STATE_PROCESSING)
    overlay.set_transcription_position(0.25)
    assert overlay._work_label() == "Processing... (25%)"

    overlay.set_state(overlay.STATE_TRANSCRIBING)
    assert overlay._position is None
    overlay.set_transcription_position(0.5)
    assert overlay._position == pytest.approx(0.48)
    assert overlay._work_label() == "Transcribing... (48%)"
    assert not overlay.grab().isNull()


@pytest.mark.parametrize("next_state", ["STATE_CLEANING", "STATE_CANCELING", "STATE_NOTICE"])
def test_overlay_forgets_the_position_when_the_stage_ends(overlay, next_state):
    overlay.set_state(overlay.STATE_TRANSCRIBING)
    overlay.set_transcription_position(0.5)
    overlay.set_state(getattr(overlay, next_state))
    overlay.set_transcription_position(0.9)  # a report still in the queue
    assert overlay._position is None

    overlay.set_state(overlay.STATE_TRANSCRIBING)
    assert overlay._position is None


@pytest.fixture
def panel(qapp):
    widget = TranscriptionProgressPanel()
    yield widget
    widget.deleteLater()


def test_panel_bar_follows_the_position(panel):
    panel.start(with_cleanup=False)
    panel.set_position(0.5)  # still preparing
    assert panel.bar.is_indeterminate

    panel.set_stage(ProgressStage.TRANSCRIBING)
    panel.set_position(0.4)
    assert panel.bar.fraction == pytest.approx(0.384)
    assert panel.title_label.text() == "Transcribing (38%)"

    panel.set_stopping()
    panel.set_position(0.8)
    assert panel.bar.fraction == pytest.approx(0.384)


def test_panel_batch_position_stays_within_the_current_file(panel):
    panel.start(with_cleanup=False, total_files=4)
    panel.set_batch_position(2, 4, "b.wav")
    panel.set_stage(ProgressStage.TRANSCRIBING)
    panel.set_position(1.0)
    within = 0.2 + (0.85 - 0.2) * 0.96
    assert panel.bar.fraction == pytest.approx((1 + within) / 4)


def _use_settings(monkeypatch, tmp_path, **values):
    from services.settings import SettingsManager

    store = SettingsManager(str(tmp_path / "settings.json"))
    store.save_all_settings(values)
    monkeypatch.setattr("ui_qt.ui_controller.settings_manager", store)
    return store


def test_the_progress_display_can_be_turned_off(qapp, monkeypatch, tmp_path):
    from services.settings import SettingsKey
    from ui_qt.ui_controller import UIController

    ui = UIController()
    try:
        store = _use_settings(monkeypatch, tmp_path,
                              **{SettingsKey.SHOW_TRANSCRIPTION_PROGRESS: False})
        ui.overlay.set_state(ui.overlay.STATE_TRANSCRIBING)
        ui.set_transcription_position(0.5)
        assert ui.overlay._position is None
        assert ui.overlay._work_label() == "Transcribing..."

        tab = ui.main_window.quick_record_tab
        tab.file_info_card.set_transcribing(True)
        ui._on_upload_file_transcribe("talk.wav", 60.0)
        card = tab.file_info_card.progress
        card.set_stage(ProgressStage.TRANSCRIBING)
        ui.set_transcription_position(0.5)
        assert card.bar.is_indeterminate
        assert card.title_label.text() == "Transcribing"

        store.save_setting(SettingsKey.SHOW_TRANSCRIPTION_PROGRESS, True)
        ui.set_transcription_position(0.5)
        assert card.title_label.text() == "Transcribing (48%)"
    finally:
        ui.cleanup()


def test_an_upload_in_the_real_window_fills_its_card_and_not_the_overlay(qapp, monkeypatch, tmp_path):
    from ui_qt.ui_controller import UIController

    ui = UIController()
    try:
        _use_settings(monkeypatch, tmp_path)  # on by default
        ui.on_upload_audio = lambda *_args: None
        tab = ui.main_window.quick_record_tab
        tab.file_info_card.set_transcribing(True)
        ui._on_upload_file_transcribe("talk.wav", 60.0)
        card = tab.file_info_card.progress
        card.set_stage(ProgressStage.TRANSCRIBING)

        ui.set_transcription_position(0.5)

        assert card.bar.fraction == pytest.approx(0.48)
        assert card.title_label.text() == "Transcribing (48%)"
        assert ui.overlay._position is None
    finally:
        ui.cleanup()


class _Canceller:
    """Negates its input, and keeps the size of each block it was given."""

    blocks: list = []

    def __init__(self, **options):
        pass

    def process(self, near, far):
        self.blocks.append(near.size)
        return -near


def test_echo_removal_reports_progress_without_changing_the_audio():
    np = pytest.importorskip("numpy")
    from services.audio import echo_cancellation

    rng = np.random.default_rng(0)
    near = (rng.standard_normal(16000 * 3 + 800) * 4000).astype(np.int16)
    options = dict(min_correlation_z=-1.0, canceller_factory=_Canceller)
    whole = echo_cancellation.cancel_echo(near, near, **options)
    seen: list = []
    _Canceller.blocks = []
    watched = echo_cancellation.cancel_echo(near, near, on_progress=seen.append, **options)

    assert np.array_equal(watched.audio, whole.audio)
    assert seen == sorted(seen) and len(seen) == 4 and seen[-1] == 1.0
    # Every block of the real pass but the last is a whole number of 10 ms frames.
    assert [size % 160 for size in _Canceller.blocks[-4:-1]] == [0, 0, 0]
