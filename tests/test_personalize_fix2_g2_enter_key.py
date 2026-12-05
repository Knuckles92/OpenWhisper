"""Enter in Settings does the focused field's own job and never switches the view.

Settings saves as you go and has no default action, yet Qt makes the first
auto-default button of a shown QDialog its default (it was the header's Basic
view button), which Enter in any field that ignores Return used to click. These
tests need a shown, active window: an unshown dialog has no default button and
hides the bug.
"""
import os
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QAbstractButton, QApplication, QPushButton

from services.cleanup import app_styles, dictionary
from services.settings import SettingsKey
from ui_qt.dialogs import settings_metadata
from ui_qt.dialogs import settings_styles
from ui_qt.dialogs.settings_destinations import (
    CLEANUP_RULES,
    COMMANDS,
    DICTIONARY,
    RECORDING,
    SNIPPETS,
    STYLES,
)
from tests.fakes.personalize import settings_dialogs

KEYPAD_ENTER = (Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
RETURN = (Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
CLEANUP_ON = {
    SettingsKey.TRANSCRIPT_CLEANUP_ENABLED: True,
    SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "openrouter",
    SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "openrouter/free",
}
WORD = {"id": "a", "term": "Ksenia", "starred": False, "heard": [], "learned": False, "new": False}


@pytest.fixture(autouse=True)
def _restore_metadata():
    controls = dict(settings_metadata.CONTROL_DESTINATIONS)
    fields = dict(settings_metadata.PAGE_SEARCH_FIELDS)
    yield
    settings_metadata.CONTROL_DESTINATIONS.clear()
    settings_metadata.CONTROL_DESTINATIONS.update(controls)
    settings_metadata.PAGE_SEARCH_FIELDS.clear()
    settings_metadata.PAGE_SEARCH_FIELDS.update(fields)


@pytest.fixture(autouse=True)
def _windows_text(monkeypatch):
    monkeypatch.setattr(settings_styles, "text_reading_supported", lambda: True)


@pytest.fixture(params=["classic", "omarchy"])
def make_dialog(request, monkeypatch):
    monkeypatch.setenv("OPENWHISPER_UI", request.param)
    with settings_dialogs(defaults={SettingsKey.SELECTED_MODEL: "parakeet"},
                          mocks=("on_settings_changed",), get_loaded_model=lambda: None) as new:
        def build(values=None):
            dialog, store = new(values)
            dialog.resize(1100, 820)
            dialog.show()
            dialog.activateWindow()
            assert QTest.qWaitForWindowActive(dialog)
            return dialog, store

        yield build
        for dialog in new.dialogs:
            dialog.hide()


def _go(dialog, key):
    dialog.select_destination(key)
    for _ in range(3):
        QApplication.processEvents()


def _press(widget, key=RETURN):
    widget.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.processEvents()
    QTest.keyClick(widget, key[0], key[1])
    QApplication.processEvents()


def _type_and_press(widget, text, key=RETURN):
    widget.setFocus(Qt.FocusReason.TabFocusReason)
    QApplication.processEvents()
    QTest.keyClicks(widget, text)
    _press(widget, key)


def _stayed(dialog, store, page_title):
    assert dialog.page_title.text() == page_title
    # Enter never reached a header button: the page menu stayed shut.
    assert dialog._page_menu is None


def _words(store):
    return [term.term for term in dictionary.load_dictionary(store.load_all_settings())]


@pytest.mark.parametrize("key", [RETURN, KEYPAD_ENTER], ids=["return", "keypad-enter"])
def test_enter_adds_words_one_after_another(make_dialog, key):
    dialog, store = make_dialog()
    _go(dialog, DICTIONARY)

    _type_and_press(dialog.dictionary_term_edit, "Ksenia", key)
    _type_and_press(dialog.dictionary_term_edit, "Oluwaseun", key)

    assert sorted(_words(store)) == ["Ksenia", "Oluwaseun"]
    _stayed(dialog, store, "Dictionary")
    assert dialog.dictionary_term_edit.isVisible()
    assert QApplication.focusWidget() is dialog.dictionary_term_edit


def test_enter_in_sounds_like_adds_the_word(make_dialog):
    dialog, store = make_dialog()
    _go(dialog, DICTIONARY)
    dialog.dictionary_term_edit.setText("Siobhan")

    _type_and_press(dialog.dictionary_heard_edit, "shivon")

    terms = dictionary.load_dictionary(store.load_all_settings())
    assert [(term.term, term.heard) for term in terms] == [("Siobhan", ("shivon",))]
    _stayed(dialog, store, "Dictionary")


def _pick_and_add(picker, text):
    # Typing opens the picker's filtered list; the first Enter takes the
    # match from it and the second is the field's own.
    _type_and_press(picker, text)
    assert not picker.view().isVisible()
    _press(picker)


def test_enter_adds_an_app_to_never_read_from(make_dialog):
    dialog, store = make_dialog()
    _go(dialog, STYLES)

    _pick_and_add(dialog.apps_styles_page.excluded_picker, "Signal")

    assert store.get(SettingsKey.APP_CONTEXT_EXCLUDED_APPS) == ["Signal"]
    _stayed(dialog, store, "Apps & styles")


def test_enter_moves_an_app_to_a_style(make_dialog):
    dialog, store = make_dialog(CLEANUP_ON)
    _go(dialog, STYLES)

    _pick_and_add(dialog.apps_styles_page.override_picker, "Notion")

    assert app_styles.resolve_overrides(store.load_all_settings()) == (("Notion", "email"),)
    _stayed(dialog, store, "Apps & styles")


def test_enter_adds_a_learned_rule(make_dialog, monkeypatch):
    dialog, store = make_dialog(CLEANUP_ON)
    _go(dialog, CLEANUP_RULES)
    title = dialog.page_title.text()
    # Adding a rule polishes it with the cleanup provider, which needs a network.
    polish = MagicMock()
    monkeypatch.setattr(dialog.cleanup_rules, "polish_rule", polish)

    _type_and_press(dialog.cleanup_rule_input, "Use British spelling")

    polish.assert_called_once_with("Use British spelling")
    _stayed(dialog, store, title)


def _search_box(dialog):
    return dialog._dictionary_page.library.search


def _snippet_trigger(dialog):
    dialog.snippets_panel.new_button.click()
    return dialog.snippets_panel.trigger_edit


def _transform_name(dialog):
    dialog.transforms_panel.new_button.click()
    return dialog.transforms_panel.name_edit


@pytest.mark.parametrize("destination,title,field", [
    (DICTIONARY, "Dictionary", _search_box),
    (SNIPPETS, "Snippets", _snippet_trigger),
    (COMMANDS, "Commands", _transform_name),
    (RECORDING, None, lambda dialog: dialog.max_recordings_spinbox),
])
def test_enter_in_a_field_without_an_action_changes_nothing(make_dialog, destination, title, field):
    dialog, store = make_dialog({SettingsKey.DICTATION_DICTIONARY: [WORD]})
    _go(dialog, destination)
    title = title or dialog.page_title.text()
    widget = field(dialog)
    widget.show()

    _type_and_press(widget, "4")

    _stayed(dialog, store, title)
    assert QApplication.focusWidget() is widget


def test_enter_on_a_focused_button_still_presses_it(make_dialog):
    dialog, store = make_dialog()
    _go(dialog, DICTIONARY)
    dialog.dictionary_term_edit.setText("Kubernetes")

    _press(dialog.dictionary_add_button)

    assert _words(store) == ["Kubernetes"]
    _stayed(dialog, store, "Dictionary")


def test_escape_still_closes_settings(make_dialog):
    dialog, _store = make_dialog()
    _go(dialog, DICTIONARY)

    _press(dialog.dictionary_term_edit, (Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))

    assert not dialog.isVisible()


# Settings Home: a button's accessible name says what its label says.
#
# Home rows name their control after the row title, which for a button with
# text replaced "Add word" with "Dictionary": a screen reader announced the
# wrong action and voice control could not find the button by its label.


def _label(button) -> str:
    return " ".join(button.text().replace("&&", "\0").replace("&", "").replace("\0", "&").split())


def test_add_word_is_named_after_its_label(make_dialog):
    dialog, _store = make_dialog({})
    page = dialog.home

    button = page.findChild(QPushButton, "homeDictionaryAddButton")

    assert button.text() == "Add word"
    assert button.accessibleName().startswith("Add word")


def test_every_home_button_with_a_label_keeps_it_in_its_name(make_dialog):
    dialog, _store = make_dialog({})
    dialog.show_home()
    QApplication.processEvents()
    page = dialog.home

    labelled = [button for button in page.findChildren(QAbstractButton) if _label(button)]

    assert labelled
    for button in labelled:
        name = button.accessibleName()
        assert not name or _label(button).casefold() in name.casefold(), (_label(button), name)
