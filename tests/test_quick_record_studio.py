"""Quick Record's column and stage: tiles, the live recording, its result, and files."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
from PyQt6.QtGui import QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from services.cleanup.cleanup_profiles import STANDARD_CLEANUP, STARTER_PROFILES, CleanupProfile
from services.cleanup.restyle import RestyleError
from services.settings import SettingsKey, settings_manager
from ui_qt.overlay_state import OverlayState
from ui_qt.widgets import quick_record_stage, quick_record_tab
from ui_qt.widgets.profile_tile import TINTS, profile_icon, profile_summary
from ui_qt.widgets.quick_record_stage import when_text
from ui_qt.widgets.quick_record_tab import EMPTY_ASR_MESSAGE, QuickRecordTab


def _entry(text, source="Quick Record", when=None):
    return SimpleNamespace(
        id=text, text=text, raw_text=None, source_name=source,
        timestamp=(when or datetime.now()).isoformat(), audio_duration=3.0)


@pytest.fixture
def tab(monkeypatch):
    monkeypatch.setattr(quick_record_stage, "read_recent", lambda: [])
    tab = QuickRecordTab()
    tab.resize(1080, 620)
    tab.show()
    QApplication.processEvents()
    yield tab
    tab.close()


def _use_profiles(tab, *profiles):
    settings_manager.save_setting(SettingsKey.TRANSCRIPT_CLEANUP_PROFILES, [p.to_dict() for p in profiles])
    tab.refresh_cleanup_profiles()


def _record(tab, profile=None):
    tab.set_recording_profile(profile)
    tab.is_recording = True
    tab._update_recording_state()


def _stop(tab):
    tab.is_recording = False
    tab._update_recording_state()
    tab.set_activity_state(OverlayState.PROCESSING)


def _wait(done, timeout_ms=3000):
    for _ in range(timeout_ms // 10):
        if done():
            return
        QTest.qWait(10)
    assert done()


def _shown(tab):
    return next(pane for pane in (tab.idle_pane, tab.live_pane, tab.result_pane, tab.engine_pane)
                if pane.isVisible())


# ---- tiles ----

def test_every_profile_has_a_tile_that_records_with_it(tab):
    asked, started = [], []
    tab.profile_record_requested.connect(asked.append)
    tab.record_toggled.connect(started.append)
    assert list(tab.idle_pane.tiles) == [p.id for p in (STANDARD_CLEANUP, *STARTER_PROFILES)]
    QTest.mouseClick(tab.idle_pane.tiles["email"], Qt.MouseButton.LeftButton)
    assert asked == ["email"] and started == []
    # Nothing changes on screen until the microphone is really open.
    assert tab.stage_state == "idle"


def test_standard_cleanups_tile_leaves_the_other_colours_alone(tab):
    pane = tab.idle_pane
    assert [pane.tiles[p.id].tint for p in STARTER_PROFILES] == list(TINTS[:2])
    assert pane.tiles[STANDARD_CLEANUP.id].summary == "Fixes punctuation and removes filler words"


def test_words_can_be_rewritten_as_standard_cleanup_unless_they_were(tab):
    def offered():
        return [action.text() for action in tab._restyle_menu().actions()]

    tab.set_transcript("Plain words")
    assert offered() == ["Standard cleanup", "Support ticket", "Email"]
    tab.set_transcript("Clean words.", raw="um clean words")
    assert offered() == ["Support ticket", "Email"]
    tab.set_recording_profile(STANDARD_CLEANUP)
    tab.set_transcript("Same words.")
    assert tab.result_pane.title.text() == "Standard cleanup"
    assert offered() == ["Support ticket", "Email"]


def test_a_meeting_leaves_no_empty_card_of_options(tab):
    tab.set_meeting_active(True)
    assert not tab.options_card.isVisible()
    tab.set_meeting_active(False)
    assert tab.options_card.isVisible()


def test_a_tile_does_nothing_while_the_last_recording_is_being_written(tab):
    asked = []
    tab.profile_record_requested.connect(asked.append)
    tab.set_activity_state(OverlayState.CLEANING)
    tab.idle_pane.tiles["email"].click()
    assert asked == []


def test_tiles_say_what_a_profile_makes_and_which_key_records_it(tab):
    _use_profiles(tab, CleanupProfile("n", "Standup notes", "Turn the dictation into short bullets. Keep names.", "ctrl+alt+n"))
    tile = tab.idle_pane.tiles["n"]
    assert tile.summary == "Short bullets"
    assert tile.shortcut
    assert tile.icon_file == "list-blue.svg"
    settings_manager.save_setting(SettingsKey.HOTKEYS_ENABLED, False)
    tab.refresh_cleanup_profiles()
    assert tab.idle_pane.tiles["n"].shortcut == ""


def test_many_profiles_scroll_inside_the_stage(tab):
    _use_profiles(tab, *(
        CleanupProfile(f"p{i}", f"Profile {i}", "Do it.") for i in range(14)))
    QTest.qWait(30)
    pane = tab.idle_pane
    assert pane.tile_scroll.verticalScrollBar().maximum() > 0
    assert tab.scroll_area.verticalScrollBar().maximum() == 0
    # Colours go around again.
    assert pane.tiles["p0"].tint == pane.tiles[f"p{len(TINTS)}"].tint


def test_a_tile_whose_row_is_scrolled_away_has_nowhere_to_grow_from(tab):
    _use_profiles(tab, *(
        CleanupProfile(f"p{i}", f"Profile {i}", "Do it.") for i in range(14)))
    QTest.qWait(30)
    assert tab.idle_pane.tile_rect("p0") is not None
    assert tab.idle_pane.tile_rect("p13") is None


@pytest.mark.parametrize("name, icon", [
    ("Email", "mail-blue.svg"), ("Support ticket", "bug-amber.svg"), ("Team chat", "message-purple.svg"),
    ("Emailer", "wand-purple.svg"), ("Haiku", "wand-purple.svg"), ("PR description", "terminal-green.svg"),
])
def test_a_tiles_icon_follows_the_words_in_its_name(name, icon):
    assert profile_icon(name) == icon


def test_a_summary_is_the_first_sentence_without_its_lead_in():
    assert profile_summary("Format the dictation as a\nclear note. Then more.") == "A clear note"
    assert profile_summary("") == ""


def test_the_tiles_menu_chooses_what_start_uses(tab):
    tile = tab.idle_pane.tiles["email"]
    menu = tab.idle_pane._tile_menu(tile)
    menu.actions()[0].trigger()
    assert tab.selected_cleanup_profile_id() == "email"
    assert settings_manager.get(SettingsKey.QUICK_RECORD_PROFILE) == "email"
    menu = tab.idle_pane._tile_menu(tab.idle_pane.tiles["email"])
    menu.actions()[0].trigger()
    assert tab.selected_cleanup_profile_id() == ""


def test_a_very_long_profile_name_stays_inside_its_places(tab):
    long = CleanupProfile("long", "A profile with a remarkably long name " * 3, "Do it.")
    _use_profiles(tab, long)
    tab.set_default_profile("long")
    QTest.qWait(30)
    assert tab.start_hint.parentWidget().width() <= tab.split.column.width()
    assert tab.start_hint.geometry().right() < tab.split.column.width()
    _record(tab, tab._cleanup_profiles[0])
    _wait(lambda: not tab._growth.running)
    pane = tab.live_pane
    assert pane.clock.geometry().right() < pane.card.width()
    assert pane.strip.width() >= pane.strip.minimumSizeHint().width()


def test_a_tile_click_reaches_the_recorder_and_its_level_reaches_the_meter():
    from ui_qt.ui_controller import UIController

    controller = UIController()
    try:
        tab = controller.main_window.quick_record_tab
        asked = []
        controller.on_profile_record_start = lambda pid, source: asked.append((pid, source))
        tab.idle_pane.tiles["email"].click()
        assert asked == [("email", "ui")]
        tab.is_recording = True
        with patch.object(tab.live_pane.strip, "hear") as hear:
            controller._apply_audio_levels_to_overlay([0.1, 0.4])
        hear.assert_called_once_with(0.4)
        tab.is_recording = False
        controller._display_transcription_error("Out of memory")
        assert tab.idle_pane.notice.text() == "Out of memory"
    finally:
        controller.cleanup()


# ---- the recording ----

def test_a_profile_recording_fills_the_stage_in_its_colour(tab):
    _record(tab, STARTER_PROFILES[1])
    assert tab._growth.running
    _wait(lambda: not tab._growth.running)
    assert _shown(tab) is tab.live_pane
    assert tab.live_pane.property("tint") == tab.idle_pane.look_for(STARTER_PROFILES[1]).tint.name
    assert tab.stop_button.isVisible() and not tab.record_button.isVisible()


def test_standard_dictation_has_no_tint_and_no_growing_tile(tab):
    _record(tab)
    assert not tab._growth.running
    assert _shown(tab) is tab.live_pane
    assert not tab.live_pane.property("tint")
    assert tab.live_pane.card.property("tone") == "live"


def test_stopping_mid_growth_still_ends_on_the_live_pane(tab):
    _record(tab, STARTER_PROFILES[0])
    _stop(tab)
    assert not tab._growth.running and not tab._growth.isVisible()
    assert _shown(tab) is tab.live_pane


def test_the_meter_moves_only_with_the_microphone(tab):
    tab.hear(0.2)
    _record(tab)
    strip = tab.live_pane.strip
    QTest.qWait(200)
    assert set(strip.heights) == {0.0}
    tab.hear(0.2)
    _wait(lambda: max(strip.heights) > 0.4)
    _stop(tab)
    count = len(strip.heights)
    QTest.qWait(150)
    assert len(strip.heights) == count


def test_live_words_settle_and_the_draft_follows_them(tab):
    _record(tab)
    tab.set_partial_transcription("Hello there.", True)
    tab.set_partial_transcription("How are", False)
    assert tab.live_pane.words.words == "Hello there. How are"
    tab.set_partial_transcription("Hello there. How are you?", True)
    assert tab.live_pane.words.words == "Hello there. How are you?"
    tab.clear_partial_transcription()
    assert tab.live_pane.words.words == ""


def test_start_says_what_it_is_waiting_for(tab):
    _record(tab)
    _stop(tab)
    assert tab.record_button.isVisible() and tab.record_button.property("inactive")
    assert tab.record_button.text() == "Transcribing…"
    tab.set_activity_state(OverlayState.CLEANING)
    assert tab.record_button.text() == tab.live_pane.phase.text() == "Cleaning up…"
    tab.set_transcript("Done.")
    tab.set_activity_state(OverlayState.NONE)
    assert not tab.record_button.property("inactive") and tab.record_button.text() == "Start Recording"


# ---- the result ----

@pytest.mark.parametrize("words_first", [True, False])
def test_the_result_shows_whichever_signal_comes_first(tab, words_first):
    _record(tab, STARTER_PROFILES[1])
    _stop(tab)
    steps = [lambda: tab.set_transcript("Dear Sam", raw="dear sam"),
             lambda: tab.set_activity_state(OverlayState.NONE)]
    for step in steps if words_first else reversed(steps):
        step()
    assert _shown(tab) is tab.result_pane
    assert tab.result_pane.title.text() == "Email"
    assert "cleaned up" in tab.result_pane.meta.text()


def test_closing_a_result_brings_the_tiles_back(tab):
    _record(tab)
    _stop(tab)
    tab.set_transcript("Some words")
    tab.set_activity_state(OverlayState.NONE)
    tab.result_pane.close_button.click()
    assert _shown(tab) is tab.idle_pane


def test_the_original_words_can_be_read_and_copied(tab):
    copied = []
    tab.copy_requested.connect(copied.append)
    tab.set_transcript("Clean", raw="um clean")
    assert tab.version_toggle.isVisible()
    tab.raw_btn.click()
    tab.copy_button.click()
    assert copied == ["um clean"]
    tab.show_copy_result(True)
    assert tab.copy_button.text() == "Copied"


def test_a_stopped_recording_keeps_the_stage_until_its_words_come(tab):
    _record(tab, STARTER_PROFILES[1])
    tab.is_recording = False
    tab._update_recording_state()
    assert _shown(tab) is tab.live_pane
    assert tab.live_pane.title.text() == "Email"
    assert tab.live_pane.phase.text() == "Transcribing…"
    assert not tab.engine_button.isEnabled()
    tab.set_activity_state(OverlayState.CLEANING)
    assert tab.live_pane.title.text() == "Email" and tab.live_pane.tint.name


@pytest.mark.parametrize("ending", ["canceled", "nothing to do"])
def test_a_recording_without_words_gives_the_tiles_back(tab, ending):
    _record(tab)
    tab.is_recording = False
    tab._update_recording_state()
    if ending == "canceled":
        tab.clear_transcription()
    else:
        tab.set_activity_state(OverlayState.NONE)
    assert _shown(tab) is tab.idle_pane
    assert not tab.record_button.property("inactive")


def test_silence_is_explained_but_not_offered_for_copying(tab):
    tab.set_transcript(EMPTY_ASR_MESSAGE)
    assert _shown(tab) is tab.result_pane
    assert not tab.copy_button.isEnabled()
    assert not tab.result_pane.restyle_button.isEnabled()


def test_a_failed_recording_says_why_above_the_tiles(tab):
    _record(tab)
    _stop(tab)
    tab.clear_transcription()
    tab.set_activity_state(OverlayState.NONE)
    tab.show_recording_error("Error: The model could not be loaded.")
    assert _shown(tab) is tab.idle_pane
    assert tab.idle_pane.notice.isVisible()
    assert tab.idle_pane.notice.text() == "The model could not be loaded."
    tab.record_button.click()
    assert not tab.idle_pane.notice.isVisible()


# ---- another style ----

def test_another_style_rewrites_the_words_as_heard(tab):
    tab.set_transcript("Clean", raw="um clean")
    with patch.object(quick_record_tab, "restyle", return_value="Dear Sam, clean.") as rewrite:
        tab.restyle_as(STARTER_PROFILES[1])
        assert "Email" in tab.result_pane.meta.text()
        assert not tab.copy_button.isEnabled()
        _wait(lambda: tab.transcript_text.toPlainText() == "Dear Sam, clean.")
    rewrite.assert_called_once_with("um clean", STARTER_PROFILES[1])
    assert tab.result_pane.title.text() == "Email"
    assert tab._raw_text == "um clean"
    assert tab.copy_button.isEnabled()


def test_a_failed_rewrite_keeps_the_words_and_says_why(tab):
    tab.set_transcript("Clean", raw="um clean")
    with patch.object(quick_record_tab, "restyle", side_effect=RestyleError("No provider.")):
        tab.restyle_as(STARTER_PROFILES[1])
        _wait(lambda: tab.result_pane.meta.text() == "No provider.")
    assert tab.transcript_text.toPlainText() == "Clean"
    assert tab.copy_button.isEnabled()


def test_a_rewrite_nobody_waits_for_is_dropped(tab):
    tab.set_transcript("Clean", raw="um clean")
    with patch.object(quick_record_tab, "restyle", return_value="Late"):
        tab.restyle_as(STARTER_PROFILES[1])
        tab.set_transcript("The next dictation")
        QTest.qWait(100)
    assert tab.transcript_text.toPlainText() == "The next dictation"


# ---- the engine ----

def test_the_engine_opens_on_the_stage_and_a_recording_closes_it(tab):
    tab.engine_button.click()
    assert _shown(tab) is tab.engine_pane
    assert tab.local_engine.model_combo.isVisible()
    _record(tab)
    assert _shown(tab) is tab.live_pane
    assert not tab.engine_button.isEnabled()
    tab.is_recording = False
    tab._update_recording_state()
    tab.set_activity_state(OverlayState.NONE)
    assert _shown(tab) is tab.idle_pane


# ---- recent recordings ----

def test_recent_recordings_load_and_can_be_opened_and_copied(tab, monkeypatch):
    entries = [_entry("Hi Sam", "Quick Record · Email"), _entry("Milk")]
    monkeypatch.setattr(quick_record_stage, "read_recent", lambda: entries)
    opened, copied = [], []
    tab.history_entry_requested.connect(opened.append)
    tab.copy_requested.connect(copied.append)
    tab.refresh_recent()
    _wait(lambda: len(tab.idle_pane.recent_rows) == 2)
    first, second = tab.idle_pane.recent_rows
    QTest.mouseClick(first, Qt.MouseButton.LeftButton)
    assert opened == [entries[0]]
    second.copy_button.click()
    assert copied == ["Milk"] and opened == [entries[0]]
    tab.show_copy_result(True)
    assert second.copy_button.toolTip() == "Copied to clipboard"
    assert not tab.idle_pane.recent_empty.isVisible()


def test_recents_wait_until_the_tiles_are_on_screen(tab, monkeypatch):
    reads = []
    monkeypatch.setattr(quick_record_stage, "read_recent", lambda: reads.append(1) or [])
    _record(tab)
    tab.refresh_recent()
    QTest.qWait(50)
    assert reads == []
    tab.is_recording = False
    tab._update_recording_state()
    tab.set_activity_state(OverlayState.NONE)
    _wait(lambda: reads == [1])


def test_recent_skips_recordings_without_words():
    from services.storage.history_manager import history_manager

    rows = [_entry(""), _entry("One"), _entry("  "), _entry("Two")]
    with patch.object(history_manager, "get_history", return_value=rows):
        assert [row.text for row in quick_record_stage.read_recent()] == ["One", "Two"]


def test_recent_times_are_short():
    now = datetime(2026, 12, 21, 15, 0)
    assert when_text(datetime(2026, 12, 21, 9, 5).isoformat(), now) == "9:05 AM"
    assert when_text((now - timedelta(days=1)).isoformat(), now) == "Yesterday"
    assert when_text(datetime(2026, 12, 3, 9, 5).isoformat(), now) == "Dec 3"
    assert when_text("nonsense", now) == ""


# ---- audio files ----

def _wav(tmp_path):
    from tests.test_audio_processor import write_wav

    return str(write_wav(tmp_path / "clip.wav", seconds=0.5))


def _drop(tile, path):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path)])
    tile.dropEvent(QDropEvent(
        QPointF(5, 5), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))


def test_audio_dropped_on_a_tile_is_transcribed_with_its_profile(tab, tmp_path):
    asked = []
    tab.upload_requested.connect(lambda path, _seconds: asked.append((Path(path), tab.upload_profile_id)))
    clip = _wav(tmp_path)
    _drop(tab.idle_pane.tiles["email"], clip)
    assert _shown(tab) is tab.result_pane
    assert tab.result_pane.meta.text() == "Formatted as Email"
    _wait(lambda: tab._items and tab._items[0].preview is not None)
    tab._on_transcribe()
    assert asked == [(Path(clip), "email")]
    tab.set_upload_transcript("Dear Sam")
    tab.clear_file()
    assert tab.upload_profile_id == ""
    assert _shown(tab) is tab.idle_pane


def test_a_batch_dropped_on_a_tile_carries_its_profile(tab, tmp_path):
    from tests.test_audio_processor import write_wav

    clips = [str(write_wav(tmp_path / f"{n}.wav", seconds=0.5)) for n in "ab"]
    asked = []
    tab.upload_files_requested.connect(asked.append)
    tab.idle_pane.tiles["email"].files_dropped.emit(clips, 0)
    _wait(lambda: all(item.preview is not None for item in tab._items))
    tab._on_transcribe()
    assert asked[0].profile_id == "email"


def test_a_dictation_over_waiting_files_gives_them_back(tab, tmp_path):
    tab._on_files_selected([_wav(tmp_path)], 0)
    assert tab.stage_state == "files"
    _record(tab)
    _stop(tab)
    tab.set_transcript("Words")
    tab.set_activity_state(OverlayState.NONE)
    assert tab.stage_state == "result"
    tab.result_pane.close_button.click()
    assert tab.stage_state == "files" and len(tab.queued_paths) == 1
