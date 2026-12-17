"""Basic explains that Command Mode requires an AI model even when cleanup is off."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from services.cleanup import text_rewrite
from tests.test_personalize_s1_settings_page import (  # noqa: F401  (fixtures)
    _restore_metadata, _windows_text, make_dialog,
)


@pytest.fixture
def ready(monkeypatch):
    state = {"ready": True}
    monkeypatch.setattr(text_rewrite, "provider_readiness", lambda _settings: state["ready"])
    return state


def _basic_detail(dialog):
    page = dialog.home
    for row, control in page._rows:
        if control is dialog.commands_home_shortcut:
            return page, row.itemAt(0).layout().itemAt(1).widget().text()
    raise AssertionError("Command Mode row not found")


def test_basic_says_command_mode_needs_an_ai_model(make_dialog, ready):  # noqa: F811
    ready["ready"] = False
    dialog, _store = make_dialog({})
    page, text = _basic_detail(dialog)
    assert text == "Needs an AI cleanup model, even while cleanup is off."

    ready["ready"] = True
    page.refresh()
    _page, text = _basic_detail(dialog)
    assert "AI cleanup" not in text
    assert text.startswith("Select text, then say how to change it.")
