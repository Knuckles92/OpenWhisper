"""Settings → Profiles: the library of tiles, and the editor a tile opens into."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox, QScrollArea

from services.cleanup.cleanup_profiles import (
    PROFILE_IDEAS,
    STANDARD_CLEANUP,
    STARTER_PROFILES,
    CleanupProfile,
    find_cleanup_profile,
    load_cleanup_profiles,
    save_cleanup_profile,
)
from services.cleanup.restyle import RestyleError
from services.focus_context import AppIdentity
from services.settings import SettingsKey, settings_manager
from ui_qt.dialogs.settings_destinations import CLEANUP, STYLES
from ui_qt.dialogs.settings_dialog import CLEANUP_PROFILES, SettingsDialog
from ui_qt.ui_controller import UIController
from ui_qt.widgets import app_picker, profile_parts
from ui_qt.widgets.cleanup_profiles_panel import CleanupProfilesPanel, automatic_blocker
from ui_qt.widgets.profile_tile import ICONS, TINTS, profile_look
from ui_qt.widgets.quick_record_tab import QuickRecordTab

TICKET, EMAIL = STARTER_PROFILES


def _profiles(*profiles):
    settings_manager.save_setting(
        SettingsKey.TRANSCRIPT_CLEANUP_PROFILES, [profile.to_dict() for profile in profiles])


def _saved(profile_id):
    return find_cleanup_profile(settings_manager.load_all_settings(), profile_id)


def _default():
    return SettingsKey.QUICK_RECORD_PROFILE.read(settings_manager.load_all_settings())


@pytest.fixture
def panel():
    panel = CleanupProfilesPanel()
    panel.resize(980, 700)
    panel.show()
    QTest.qWait(20)
    yield panel
    panel.close()


# -- how a profile looks


def test_a_look_is_saved_only_once_it_is_picked():
    assert "color" not in TICKET.to_dict() and "icon" not in TICKET.to_dict()
    settings = {}
    save_cleanup_profile(settings, replace(EMAIL, color="green", icon="star"))
    email = find_cleanup_profile(settings, "email")
    assert (email.color, email.icon) == ("green", "star")


@pytest.mark.parametrize("color, icon", [(7, None), ("mauve", "unicorn"), ("", "")])
def test_a_look_this_version_does_not_know_falls_back(color, icon):
    _profiles(TICKET)
    raw = {**EMAIL.to_dict(), "color": color, "icon": icon}
    settings = {SettingsKey.TRANSCRIPT_CLEANUP_PROFILES: [raw]}
    [profile] = load_cleanup_profiles(settings)
    assert profile_look(profile, 1) == (TINTS[1], "mail-blue.svg")


def test_the_same_tile_shows_in_settings_and_on_quick_record(panel):
    _profiles(TICKET, replace(EMAIL, color="teal", icon="send"))
    panel.refresh()
    tab = QuickRecordTab()
    for profile_id, tile in panel.tiles.items():
        other = tab.idle_pane.tiles[profile_id]
        assert (tile.tint, tile.icon_file, tile.summary) == (other.tint, other.icon_file, other.summary)
    assert panel.tiles["email"].tint.name == "teal"
    assert panel.tiles["email"].icon_file == ICONS["send"]


def test_the_editor_follows_a_new_name_until_an_icon_is_picked(panel):
    panel.new_profile()
    panel.name_edit.setText("Bug report")
    assert panel.look().icon == ICONS["bug"]
    panel.badge.icon_picked.emit("star")
    panel.name_edit.setText("Email")
    assert panel.look().icon == ICONS["star"]
    panel.badge.icon_picked.emit("")
    assert panel.look().icon == ICONS["mail"]


def test_picking_a_colour_shows_at_once_and_saves(panel):
    panel.open_profile("email")
    assert not panel.save_button.isEnabled()
    panel.colors.dots["amber"].click()
    assert panel.hero.property("tint") == "amber"
    assert _saved("email").color == ""
    panel.save_button.click()
    assert _saved("email").color == "amber"
    assert not panel.save_button.isEnabled()


def test_the_icon_menu_offers_every_icon(panel):
    panel.open_profile("email")
    menu = panel.badge.icon_menu()
    grid = menu.actions()[0].defaultWidget()
    choices = grid.findChildren(profile_parts._IconChoice)
    assert len(choices) == len(ICONS)
    assert [c.accessibleName() for c in choices if c.isChecked()] == ["Mail icon"]
    # Nothing was picked, so there is nothing to undo.
    assert len(menu.actions()) == 1
    choices[-1].click()
    assert panel.look().icon == list(ICONS.values())[-1]
    assert len(panel.badge.icon_menu().actions()) == 2


# -- the library


def test_a_tile_opens_its_profile_and_all_profiles_goes_back(panel):
    assert not panel.editing
    QTest.mouseClick(panel.tiles["email"], Qt.MouseButton.LeftButton)
    assert panel.editing and panel.name_edit.text() == "Email"
    assert panel.library.isHidden()
    panel.back_button.click()
    assert not panel.editing
    assert panel.editor.isHidden()


def test_the_tile_grows_into_the_editor_and_leaves_no_effect_behind(panel):
    QTest.mouseClick(panel.tiles["email"], Qt.MouseButton.LeftButton)
    assert panel._growth.running
    QTest.qWait(600)
    assert not panel._growth.running and panel._growth.isHidden()
    assert panel.editor.graphicsEffect() is None


def test_every_action_shows_in_the_editor(panel):
    panel.open_profile("email")
    QTest.qWait(400)
    for button in (panel.back_button, panel.duplicate_button, panel.delete_button, panel.save_button):
        assert button.isVisible()
        assert button.width() >= button.sizeHint().width()
    assert panel.save_button.width() < 200
    panel.new_profile()
    assert panel.save_button.isVisible()
    assert not panel.delete_button.isVisible()


def test_tiles_say_where_a_profile_is_used_automatically(panel):
    short = panel.tiles["email"].sizeHint().height()
    _profiles(TICKET, replace(EMAIL, targets=("Gmail", "Outlook")))
    panel.refresh()
    assert panel.tiles["email"].targets == "Gmail, Outlook"
    heights = {tile.sizeHint().height() for tile in (*panel.tiles.values(), panel.new_tile)}
    assert len(heights) == 1 and heights.pop() > short


def test_ideas_leave_out_what_you_already_have(panel):
    offered = [tile.idea.name for tile in panel.idea_tiles]
    assert "Email" not in offered and "Chat message" in offered
    _profiles()
    panel.refresh()
    assert "Email" in [tile.idea.name for tile in panel.idea_tiles]
    assert list(panel.tiles) == [STANDARD_CLEANUP.id]


def test_an_idea_is_only_kept_once_saved(panel):
    idea = panel.idea_tiles[0].idea
    before = load_cleanup_profiles(settings_manager.load_all_settings())
    panel.idea_tiles[0].click()
    assert panel.name_edit.text() == idea.name
    assert panel.save_button.isEnabled()
    # Only looked at: nothing to ask about on the way out.
    assert panel.close_editor()
    assert load_cleanup_profiles(settings_manager.load_all_settings()) == before
    panel.new_profile(idea)
    assert panel.save_profile()
    saved = load_cleanup_profiles(settings_manager.load_all_settings())
    assert saved[-1].name == idea.name and len(saved) == len(before) + 1


def test_starters_fill_an_empty_new_profile_then_step_aside(panel):
    panel.new_profile()
    assert panel.starters.isVisible()
    panel.name_edit.setText("My ticket")
    panel.use_template(TICKET)
    assert panel.name_edit.text() == "My ticket"
    assert panel.instructions_edit.toPlainText() == TICKET.instructions
    assert not panel.starters.isVisible()


def test_the_tile_menu_sets_and_clears_what_start_uses(panel):
    changed = Mock()
    panel.profiles_changed.connect(changed)

    def pick(text):
        menu = panel._tile_menu(panel.tiles["email"])
        next(a for a in menu.actions() if a.text() == text).trigger()

    pick("Use for Start and the record shortcut")
    assert _default() == "email" and panel.tiles["email"].is_default
    pick("Stop using it for Start")
    assert _default() == "" and not panel.tiles["email"].is_default
    assert changed.call_count == 2


def test_deleting_from_a_tile_names_the_profile(panel):
    with patch.object(QMessageBox, "question",
                      return_value=QMessageBox.StandardButton.Yes) as ask:
        panel._delete(EMAIL)
    assert "Email" in ask.call_args.args[2]
    assert list(panel.tiles) == [STANDARD_CLEANUP.id, "support-ticket"]


def _menu(panel, profile_id):
    return {action.text(): action for action in panel._tile_menu(panel.tiles[profile_id]).actions()
            if action.text()}


def test_standard_cleanup_opens_its_settings_and_cannot_be_deleted(panel):
    asked = []
    panel.destination_requested.connect(asked.append)
    panel.tiles[STANDARD_CLEANUP.id].click()
    assert asked == [CLEANUP] and not panel.editing
    assert list(_menu(panel, STANDARD_CLEANUP.id)) == [
        "Cleanup settings", "Use for Start and the record shortcut"]


def test_start_goes_back_from_a_profile_to_standard_cleanup_and_then_to_none(panel):
    settings_manager.save_setting(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, True)
    panel.refresh()
    assert panel.tiles[STANDARD_CLEANUP.id].is_default
    _menu(panel, "email")["Use for Start and the record shortcut"].trigger()
    assert _default() == "email" and not panel.tiles[STANDARD_CLEANUP.id].is_default
    _menu(panel, "email")["Stop using it for Start"].trigger()
    assert _default() == "" and panel.tiles[STANDARD_CLEANUP.id].is_default
    _menu(panel, STANDARD_CLEANUP.id)["Stop using it for Start"].trigger()
    assert not any(tile.is_default for tile in panel.tiles.values())
    assert not settings_manager.get(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED)


def test_the_cleanup_switch_and_the_standard_cleanup_tile_agree():
    dialog = SettingsDialog()
    dialog.select_destination(CLEANUP)
    dialog.select_destination(CLEANUP_PROFILES)
    panel = dialog.cleanup_profiles_panel
    dialog.transcript_cleanup_check.setChecked(True)
    assert panel.tiles[STANDARD_CLEANUP.id].is_default
    _menu(panel, STANDARD_CLEANUP.id)["Stop using it for Start"].trigger()
    assert not dialog.transcript_cleanup_check.isChecked()
    _menu(panel, STANDARD_CLEANUP.id)["Use for Start and the record shortcut"].trigger()
    assert dialog.transcript_cleanup_check.isChecked()
    dialog.edit_cleanup_profile(STANDARD_CLEANUP.id)
    assert dialog.stack.currentWidget().widget() is dialog._pages[CLEANUP]


def test_a_profile_cannot_take_standard_cleanups_name():
    with pytest.raises(ValueError, match="already exists"):
        save_cleanup_profile({}, replace(EMAIL, name="standard Cleanup"))


def test_a_duplicate_keeps_the_look_but_not_the_shortcut_or_apps(panel):
    _profiles(replace(EMAIL, hotkey="ctrl+alt+e", targets=("Gmail",), color="green", icon="star"))
    panel.refresh()
    panel.open_profile("email")
    panel.duplicate_button.click()
    draft = panel._draft()
    assert (draft.color, draft.icon, draft.hotkey, draft.targets) == ("green", "star", "", ())
    assert panel.has_unsaved_changes()


# -- the editor's settings


def test_the_start_switch_is_saved_with_the_profile(panel):
    panel.open_profile("email")
    panel.default_check.click()
    assert panel.has_unsaved_changes() and _default() == ""
    assert panel.save_profile()
    assert _default() == "email"
    panel.default_check.click()
    assert panel.save_profile()
    assert _default() == ""


def test_saving_one_profile_leaves_another_as_starts_choice(panel):
    settings_manager.save_setting(SettingsKey.QUICK_RECORD_PROFILE, "support-ticket")
    panel.open_profile("email")
    panel.name_edit.setText("Letter")
    assert panel.save_profile()
    assert _default() == "support-ticket"


def test_picking_an_app_adds_a_chip_and_clicking_it_removes_it(panel):
    panel.open_profile("email")
    line = panel.targets.picker.lineEdit()
    line.setText("My Tool.exe")
    QTest.keyClick(line, Qt.Key.Key_Return)
    assert list(panel.targets.chips) == ["My Tool.exe"]
    assert line.text() == ""
    panel.targets.chips["My Tool.exe"].click()
    assert panel.targets.names() == ()


GMAIL = AppIdentity("chrome.exe", "Chrome", title_hint="Gmail")
SLACK = AppIdentity("slack.exe", "Slack")
TOOL = AppIdentity("foo_tool.exe", "Foo Tool")


@pytest.fixture
def seen(monkeypatch):
    apps = [GMAIL, TOOL]
    monkeypatch.setattr(app_picker, "recent_apps", lambda: tuple(apps))
    return apps


def _offered(picker):
    return [picker.itemText(index) for index in range(picker.count())]


def test_a_recent_app_is_added_with_one_click(seen, panel):
    panel.open_profile("email")
    panel.targets.set_names([])
    assert list(panel.targets.recent_chips) == ["Gmail", "Foo Tool"]
    assert _offered(panel.targets.picker)[:2] == ["Gmail", "Foo Tool"]
    assert _offered(panel.targets.picker).count("Gmail") == 1

    panel.targets.picker.setEditText("fo")
    panel.targets.recent_chips["Foo Tool"].click()
    assert panel.targets.names() == ("Foo Tool",)
    assert list(panel.targets.recent_chips) == ["Gmail"]
    assert panel.save_profile()
    assert _saved("email").targets == ("Foo Tool",)

    panel.targets.chips["Foo Tool"].click()
    assert list(panel.targets.recent_chips) == ["Gmail", "Foo Tool"]


def test_a_recent_app_the_profile_names_another_way_is_not_offered(seen, panel):
    seen.append(SLACK)
    panel.open_profile("email")
    panel.targets.set_names(["slack.exe"])
    panel.targets.picker.refresh()
    assert "Slack" not in panel.targets.recent_chips


def test_new_recent_apps_keep_what_is_typed(seen, panel):
    panel.open_profile("email")
    panel.targets.set_names([])
    panel.targets.picker.setEditText("note")
    seen.insert(0, SLACK)
    panel.targets.picker.refresh()
    assert next(iter(panel.targets.recent_chips)) == "Slack"
    assert panel.targets.picker.currentText() == "note"


def test_no_recent_apps_shows_no_row(seen, panel):
    seen.clear()
    panel.targets.picker.refresh()
    assert not panel.targets.recent_chips
    assert panel.targets._recent_host.isHidden()


def test_apps_say_why_nothing_is_automatic_yet(panel):
    save = settings_manager.save_setting
    read = settings_manager.load_all_settings
    save(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, False)
    assert automatic_blocker(read())[1] == CLEANUP
    save(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, True)
    save(SettingsKey.APP_CONTEXT_ENABLED, False)
    assert automatic_blocker(read())[1] == STYLES

    panel.open_profile("email")
    assert not panel.automatic_note.isVisible()
    panel.targets.set_names(["Gmail"])
    assert panel.automatic_note.isVisible()
    went = Mock()
    panel.destination_requested.connect(went)
    panel.automatic_link.click()
    went.assert_called_once_with(STYLES)

    save(SettingsKey.APP_CONTEXT_ENABLED, True)
    panel.refresh()
    assert not panel.automatic_note.isVisible()
    save(SettingsKey.QUICK_RECORD_PROFILE, "support-ticket")
    text, page = automatic_blocker(read())
    assert "Support ticket" in text and page == ""


def test_a_profile_deleted_elsewhere_closes_its_editor(panel):
    panel.open_profile("email")
    _profiles(TICKET)
    panel.refresh()
    assert not panel.editing
    assert list(panel.tiles) == [STANDARD_CLEANUP.id, "support-ticket"]


# -- try it


def _wait_for(card):
    for _ in range(100):
        if not card.running:
            return
        QTest.qWait(10)
    raise AssertionError("the try never finished")


def test_try_it_uses_the_profile_as_typed_and_saves_nothing(panel):
    panel.open_profile("email")
    panel.instructions_edit.setPlainText("As a haiku.")
    panel.try_card.words.setPlainText("um hello")
    with patch.object(profile_parts, "restyle", return_value="Hello, spring.") as rewrite:
        panel.try_card.button.click()
        _wait_for(panel.try_card)
    words, profile = rewrite.call_args.args
    assert words == "um hello" and profile.instructions == "As a haiku."
    assert panel.try_card.result.isVisible()
    assert panel.try_card.result_words.text() == "Hello, spring."
    assert _saved("email").instructions == EMAIL.instructions


def test_an_answer_below_the_fold_scrolls_into_view():
    panel = CleanupProfilesPanel()
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(panel)
    area.resize(980, 420)
    area.show()
    panel.open_profile("email")
    QTest.qWait(30)
    with patch.object(profile_parts, "restyle", return_value="Line\n" * 5):
        panel.try_card.run()
        _wait_for(panel.try_card)
    result = panel.try_card.result

    def bottom():
        return result.mapTo(area.viewport(), result.rect().bottomLeft()).y()

    # The scroll runs on a timer, which a busy machine can deliver late.
    for _ in range(100):
        if area.verticalScrollBar().value():
            break
        QTest.qWait(10)
    assert 0 < bottom() <= area.viewport().height()
    area.close()


def test_a_failed_try_says_why(panel):
    panel.open_profile("email")
    with patch.object(profile_parts, "restyle", side_effect=RestyleError("No provider.")):
        panel.try_card.run()
        _wait_for(panel.try_card)
    assert panel.try_card.note.text() == "No provider."
    assert not panel.try_card.result.isVisible()
    assert panel.try_card.button.isEnabled()


def test_an_answer_for_a_profile_you_left_is_dropped(panel):
    panel.open_profile("email")
    with patch.object(profile_parts, "restyle", return_value="Late"):
        panel.try_card.run()
        token = panel.try_card._token
        panel.open_profile("support-ticket")
        profile_parts._relay().done.emit(token, "Late", "")
        QTest.qWait(50)
    assert not panel.try_card.result.isVisible()
    assert panel.try_card.result_words.text() == ""


def test_try_it_waits_for_instructions(panel):
    panel.new_profile()
    assert not panel.try_card.button.isEnabled()
    panel.instructions_edit.setPlainText("Bullets.")
    assert panel.try_card.button.isEnabled()
    panel.try_card.words.clear()
    assert not panel.try_card.button.isEnabled()


# -- getting there


def test_quick_record_opens_the_profile_you_asked_for():
    tab = QuickRecordTab()
    asked = Mock()
    tab.profile_edit_requested.connect(asked)
    menu = tab.idle_pane._tile_menu(tab.idle_pane.tiles["email"])
    next(a for a in menu.actions() if a.text() == "Edit this profile…").trigger()
    tab.idle_pane.new_tile.click()
    assert [call.args for call in asked.call_args_list] == [("email",), ("",)]


def test_the_app_takes_that_request_to_settings():
    dialog, raised = Mock(), Mock()
    app = SimpleNamespace(_prepare_settings_dialog=lambda: dialog, _raise_dialog=raised)
    UIController.edit_cleanup_profile(app, "email")
    dialog.edit_cleanup_profile.assert_called_once_with("email")
    UIController.open_cleanup_profiles(app)
    dialog.show_cleanup_profiles.assert_called_once_with()
    assert raised.call_count == 2


def test_settings_opens_on_a_profile_a_new_one_or_all_of_them():
    dialog = SettingsDialog(get_loaded_model=lambda: None, background_cache_scan=False)
    dialog.edit_cleanup_profile("email")
    panel = dialog.cleanup_profiles_panel
    assert dialog.rail.current_key() == CLEANUP_PROFILES
    assert panel.name_edit.text() == "Email"
    dialog.edit_cleanup_profile("")
    assert panel.editing and panel.name_edit.text() == ""
    dialog.show_cleanup_profiles()
    assert not panel.editing
    # Unsaved work stays put.
    panel.open_profile("email")
    panel.name_edit.setText("Letter")
    dialog.show_cleanup_profiles()
    assert panel.editing and panel.name_edit.text() == "Letter"
    panel.show_library()
    dialog.close()


@pytest.mark.parametrize("width", [330, 640, 980])
def test_the_editor_fits_a_narrow_window(width, seen):
    seen.append(AppIdentity("long.exe", "Another tool with a long name"))
    panel = CleanupProfilesPanel()
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(panel)
    area.resize(width + 20, 700)
    area.show()
    panel.open_profile("email")
    panel.targets.set_names(["Gmail", "Outlook", "A tool with quite a long name.exe"])
    QTest.qWait(450)
    assert area.horizontalScrollBar().maximum() == 0
    width = panel.width()
    for widget in (panel.save_button, panel.colors, panel.name_edit, panel.targets.picker,
                   panel.default_check, panel.try_card.model_button, *panel.targets.chips.values(),
                   *panel.targets.recent_chips.values()):
        right = widget.mapTo(panel, widget.rect().topRight()).x()
        assert right <= width, widget.objectName() or widget
    area.close()


def test_every_idea_can_be_saved_as_is():
    settings = {}
    for idea in PROFILE_IDEAS:
        save_cleanup_profile(settings, idea)
    names = [profile.name for profile in load_cleanup_profiles(settings)]
    assert names == [idea.name for idea in PROFILE_IDEAS]
    assert isinstance(PROFILE_IDEAS[0], CleanupProfile)
