"""Qt tests for the model assignments Settings hosts on its feature pages.

``ModelAssignments`` builds Voice model, Voice & speakers, Runtime, and the
language-model sections of AI cleanup and Intelligence. These tests host it in a
minimal rail harness; ``test_settings_unified`` covers the real window.
Catalog, download, and component behavior lives in ``test_settings_downloads``.
"""
import gc
import pytest
import os
import tempfile
import threading
import time
import weakref
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QVBoxLayout, QWidget

from services.ai import installed_agents
from services.speech.hf_access import CachedModelInfo
from services.ai.installed_agents import AgentModel, InstalledAgent
from services.settings import (
    MeetingAgentCore,
    MeetingSpeakerIdBackend,
    SettingsKey,
    SettingsManager,
    TranscriptCleanupModelSort,
    TranscriptCleanupProvider,
    default_transcript_cleanup_model,
)
from services.ai.text_llm import get_profile
from tests.fakes.settings import InMemorySettings
from ui_qt.dialogs import settings_dialog as settings_dialog_module
from ui_qt.dialogs import settings_downloads as downloads_module
from ui_qt.dialogs import settings_models as dialog_module
from ui_qt.dialogs.settings_destinations import (
    CLEANUP,
    MEETING_INTELLIGENCE,
    MEETING_VOICE,
    RUNTIME,
    VOICE_MODEL,
)
from ui_qt.dialogs.settings_models import WHISPER_FILTER, ModelAssignments
from ui_qt.widgets import agent_picker
from ui_qt.widgets.nav_rail import NavRail

# The rail keys these tests used when Model Manager was its own window.
ONDEMAND_VOICE = VOICE_MODEL
ONDEMAND_TEXT = CLEANUP
MEETING_TEXT = MEETING_INTELLIGENCE
SHARED_RUNTIME = RUNTIME

CLAUDE = InstalledAgent("claude_code", "C:/bin/claude.exe", "2.1.281",
                        "Claude Team", True)
CODEX = InstalledAgent("codex", "C:/bin/codex.exe", "0.158.0", "ChatGPT", True)


class _Host(QWidget):
    """The smallest stand-in for Settings: a rail, a message line, pages."""

    def __init__(self, get_loaded_model):
        super().__init__()
        self.rail = NavRail(self)
        for key in (VOICE_MODEL, CLEANUP, MEETING_VOICE, MEETING_INTELLIGENCE):
            self.rail.add_destination(key, key)
        self.message_label = QLabel(self)
        self.models = ModelAssignments(
            self,
            self.rail,
            self.message_label,
            get_loaded_model=get_loaded_model,
            background_cache_scan=False,
        )
        self.pages = {}
        for key, builder in (
            (VOICE_MODEL, self.models.build_voice_page),
            (CLEANUP, self.models.build_cleanup_model_section),
            (MEETING_VOICE, self.models.build_meeting_voice_page),
            (MEETING_INTELLIGENCE, self.models.build_meeting_model_section),
        ):
            page = QWidget(self)
            builder(QVBoxLayout(page))
            self.pages[key] = page
        self.rail.destination_changed.connect(self.models.on_destination_shown)


def _cached(repo_id, size_bytes):
    return CachedModelInfo(
        repo_id=repo_id,
        size_bytes=size_bytes,
        path=f"/hub/models--{repo_id.replace('/', '--')}",
        revision_hashes=("abc",),
    )


BASE_REPO = "Systran/faster-whisper-base"
TINY_REPO = "Systran/faster-whisper-tiny"


def _isolated_settings(isolated):
    """Point every Settings module at one throwaway store."""
    from contextlib import ExitStack

    stack = ExitStack()
    for module in (settings_dialog_module, dialog_module, downloads_module):
        stack.enter_context(patch.object(module, "settings_manager", isolated))
    stack.enter_context(
        patch.object(settings_dialog_module.history_manager, "set_retention")
    )
    stack.enter_context(
        patch.object(dialog_module, "peek_cached_models", return_value={})
    )
    stack.enter_context(
        patch.object(downloads_module, "scan_cached_models", return_value={})
    )
    stack.enter_context(
        patch.object(dialog_module, "scan_cached_models", return_value={})
    )
    return stack


class _DialogTestCase:
    @pytest.fixture(autouse=True)
    def _patch_stack(self):
        """Hold the fake settings store for the whole test, not just __init__.

        Every assignment in this dialog writes on change, so releasing the
        patch after construction would send those writes to the real settings
        file and make the persistence assertions read a store nobody wrote to.
        """
        self._started = []
        yield
        for patcher in reversed(self._started):
            patcher.stop()

    def _settings_values(self, active_model="base", extra=None):
        values = {
            SettingsKey.WHISPER_MODEL: active_model,
            SettingsKey.WHISPER_DEVICE: "auto",
            SettingsKey.WHISPER_COMPUTE_TYPE: "auto",
            SettingsKey.SELECTED_MODEL: "local_whisper",
            SettingsKey.MEETING_WHISPER_MODEL: "auto",
            SettingsKey.MEETING_LANGUAGE: "auto",
            SettingsKey.MEETING_LLM_PROVIDER: "openrouter",
            SettingsKey.MEETING_LLM_MODEL: "deepseek/test-model",
            SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI,
            SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.LOCAL,
            SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "openai",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "gpt-test",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT: (
                TranscriptCleanupModelSort.ALPHABETICAL
            ),
        }
        if extra:
            values.update(extra)
        return values

    def _make_dialog(
        self,
        cached=None,
        active_model="base",
        loaded_model=None,
        extra_settings=None,
        api_keys=None,
    ):
        values = self._settings_values(active_model, extra_settings)
        fake_settings = InMemorySettings(values)
        patchers = [
            patch.object(
                dialog_module, "scan_cached_models", return_value=cached or {}
            ),
            patch.object(dialog_module, "settings_manager", fake_settings),
            # The API server fields keep their choice in the same store.
            patch("services.speech.speech_endpoints.settings_manager", fake_settings),
            patch("ui_qt.widgets.speech_server_controls.settings_manager", fake_settings),
            # Keys by the provider that needs them, resolved by variable name.
            patch(
                "services.ai.text_llm.resolve_credential",
                side_effect=lambda env_name: {
                    get_profile(provider).api_key_env: key
                    for provider, key in (api_keys or {}).items()
                }.get(env_name),
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self._started.append(patcher)
        host = _Host(lambda: loaded_model)
        host.models.refresh()
        # Tests talk to the assignments directly; the host stays alive with them.
        return host.models, values


def _assert_agent_card(dialog, agent_id):
    """One Cleanup model card: the agent's model row and the thinking level."""
    tile = dialog.cleanup_model_tile
    assert not tile.isHidden()
    assert tile.isAncestorOf(dialog.cleanup_agent_picker.model_card)
    assert not dialog.text_model_picker.isVisibleTo(tile)
    assert dialog.cleanup_reasoning_combo.isEnabled()
    name = agent_picker.AGENT_SPECS[agent_id].name
    assert name in tile.description_label.text()
    assert f"Sent to {name}" in dialog.cleanup_reasoning_note.text()


class TestCleanupAgents(_DialogTestCase):
    @pytest.mark.parametrize("appearance", ["classic", "omarchy"])
    @pytest.mark.parametrize("agent_id", TranscriptCleanupProvider.INSTALLED)
    def test_cleanup_agent_persists_default_and_model_and_restores_api(self, agent_id, appearance, monkeypatch):
        monkeypatch.setenv("OPENWHISPER_UI", appearance)
        dialog, values = self._make_dialog()
        monkeypatch.setattr(dialog, "_detect_local_servers", lambda: None)
        monkeypatch.setattr(dialog, "_fetch_text_models", lambda provider: None)
        dialog._on_cleanup_agent_choice(agent_id)
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == agent_id
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == ""
        _assert_agent_card(dialog, agent_id)
        assert dialog.cleanup_agent_picker.choice() == agent_id
        dialog._on_cleanup_agent_model_chosen(agent_id, "chosen-model")
        dialog._load_text_settings()
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "chosen-model"
        assert dialog.cleanup_agent_picker.choice() == agent_id
        assert "chosen-model" in dialog.text_summary()
        dialog._on_cleanup_agent_choice(agent_picker.BUILTIN)
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "openai"
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "gpt-test"
        assert dialog.text_model_picker.isVisibleTo(dialog.cleanup_model_tile)
        assert "API keys" in dialog.cleanup_model_tile.description_label.text()
        assert dialog.cleanup_agent_picker.tiles[agent_picker.BUILTIN].name == "API / local model"
        dialog._on_cleanup_agent_choice(agent_id)
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "chosen-model"

    def test_cleanup_agent_card_shows_the_saved_model_and_thinking_level(self):
        dialog, values = self._make_dialog(extra_settings={
            SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "claude_code",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "haiku",
            SettingsKey.TRANSCRIPT_CLEANUP_REASONING: "high",
            "cleanup_model_memory": {"claude_code": "opus"},
        })
        _assert_agent_card(dialog, "claude_code")
        assert dialog.cleanup_agent_picker._saved_models["claude_code"] == "haiku"
        combo = dialog.cleanup_reasoning_combo
        assert combo.currentData() == "high"
        # Claude Code's own levels: no Off, up to Max.
        assert [combo.itemData(i) for i in range(combo.count())] == [
            "low", "medium", "high", "xhigh", "max"]
        combo.setCurrentIndex(combo.findData("max"))
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == "max"

    def test_cleanup_thinking_follows_the_runner_and_says_what_runs(self, monkeypatch):
        monkeypatch.setattr("services.ai.installed_agents.codex_model_efforts",
                            lambda: {"gpt-a": ("low", "medium", "high", "xhigh", "max", "ultra")})
        dialog, values = self._make_dialog(extra_settings={
            SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "codex",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "gpt-a",
            SettingsKey.TRANSCRIPT_CLEANUP_REASONING: "off",
        })
        combo = dialog.cleanup_reasoning_combo
        assert combo.itemText(combo.count() - 1) == "Ultra"
        assert combo.currentData() == "low"
        assert "Your Off setting runs at Low here." in dialog.cleanup_reasoning_note.text()
        # Showing the nearest level never saves it.
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == "off"
        combo.setCurrentIndex(combo.findData("ultra"))
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == "ultra"
        assert "runs at" not in dialog.cleanup_reasoning_note.text()

    def test_cleanup_agent_loads_saved_selection_without_api_key_warning(self):
        dialog, _ = self._make_dialog(extra_settings={
            SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "codex",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "",
        })
        assert dialog.cleanup_agent_picker.choice() == "codex"
        _assert_agent_card(dialog, "codex")
        assert dialog.text_summary() == "Codex · default model"
        from ui_qt.dialogs.settings_home import HomePage
        assert "API key needed" not in HomePage._cleanup_status({
            SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "codex",
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "",
        })


class TestRail(_DialogTestCase):
    """The rail lists every assignable thing and reports its current value."""

    def test_registered_local_model_survives_assignment_refresh(self, tmp_path):
        for name, contents in (("model.bin", b"weights"), ("config.json", b"{}"),
                               ("tokenizer.json", b"{}")):
            (tmp_path / name).write_bytes(contents)
        model = str(tmp_path.resolve())
        dialog, _values = self._make_dialog(active_model=model, extra_settings={
            SettingsKey.CUSTOM_WHISPER_MODELS: [model],
            SettingsKey.MEETING_WHISPER_MODEL: model,
        })
        dialog.refresh()
        assert dialog.ondemand_whisper_picker.current_model() == model
        assert dialog.meeting_whisper_picker.current_model() == model
        assert dialog.engine_inventory_label.text().startswith("1 of ")

    def test_rail_items_show_the_value_each_destination_owns(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            active_model="base",
        )
        assert dialog.rail.value(ONDEMAND_VOICE) == "Local Whisper · base"
        # AI cleanup's rail value also says whether cleanup is on, so Settings
        # composes it; the assignment reports the model half.
        assert dialog.text_summary() == "OpenAI · gpt-test"
        # Meetings follow the dictation engine until given their own.
        assert dialog.rail.value(MEETING_VOICE) == "base · Detect automatically"
        assert dialog.rail.value(MEETING_TEXT) == (
            "OpenRouter · deepseek/test-model"
        )
        assert dialog.runtime_summary() == "Auto · auto"

    def test_rail_value_follows_a_new_assignment(self):
        dialog, values = self._make_dialog(
            cached={TINY_REPO: _cached(TINY_REPO, 76_000_000)},
            active_model="base",
        )
        # Persisting the choice is the controller's job; the dialog re-reads it.
        dialog.on_set_active_requested = lambda name: values.__setitem__(
            SettingsKey.WHISPER_MODEL, name
        )
        index = dialog.ondemand_whisper_picker.model_combo.findData("tiny")
        dialog.ondemand_whisper_picker.model_combo.setCurrentIndex(index)

        assert dialog.rail.value(ONDEMAND_VOICE) == "Local Whisper · tiny"

    def test_cloud_engine_reports_itself_instead_of_a_whisper_size(self):
        dialog, _values = self._make_dialog()
        dialog.engine_combo.setCurrentIndex(
            dialog.engine_combo.findData("api")
        )
        assert dialog.rail.value(ONDEMAND_VOICE) == "OpenAI · gpt-transcribe"

    def test_manage_downloads_links_open_downloads_filtered(self):
        dialog, _values = self._make_dialog()
        opened = []
        dialog.downloads_requested.connect(opened.append)

        dialog.ondemand_whisper_picker.manage_button.click()
        dialog.meeting_whisper_picker.manage_button.click()

        assert opened == [WHISPER_FILTER, ""]

    def test_meeting_custom_models_menu_imports_existing_models(self):
        dialog, _values = self._make_dialog()
        shown = []

        def choose_import(menu, _position=None):
            shown.extend(action.text() for action in menu.actions() if action.text())
            menu.actions()[0].trigger()

        with patch("PyQt6.QtWidgets.QMenu.exec", choose_import), \
                patch.object(dialog.meeting_whisper_picker.custom_button, "isVisible",
                             return_value=True), \
                patch("ui_qt.dialogs.import_models_dialog.import_existing_models",
                      return_value=["one", "two"]) as import_models:
            dialog.meeting_whisper_picker.custom_button.click()

        import_models.assert_called_once()
        assert shown[0] == "Import existing models…"
        assert dialog.message_label.text().startswith("Added 2 custom models.")

    def test_get_models_filters_downloads_to_the_selected_engine(self):
        dialog, _values = self._make_dialog(
            extra_settings={SettingsKey.SELECTED_MODEL: "parakeet"}
        )
        opened = []
        dialog.downloads_requested.connect(opened.append)

        dialog.speech_download_button.click()

        assert opened == ["parakeet"]

    def test_voice_page_says_what_the_engine_has_on_this_computer(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        text = dialog.engine_inventory_label.text()
        assert text.startswith("1 of ")
        assert "Whisper models on this computer" in text
        assert dialog.engine_inventory_row.isVisibleTo(dialog._host)

    def test_cloud_engine_hides_the_on_this_computer_row(self):
        dialog, _values = self._make_dialog(
            extra_settings={SettingsKey.SELECTED_MODEL: "api"}
        )
        assert not dialog.engine_inventory_row.isVisibleTo(dialog._host)


class TestTextModelPicker(_DialogTestCase):
    """One stacked endpoint-then-model control per text destination."""

    def _make_text_dialog(
        self, provider="openai", model="gpt-test", api_keys=None
    ):
        return self._make_dialog(
            extra_settings={
                SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: provider,
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL: model,
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT: (
                    TranscriptCleanupModelSort.MOST_POPULAR
                ),
            },
            api_keys=api_keys,
        )

    def test_provider_credential_status_shows_when_key_is_found(self):
        dialog, _values = self._make_text_dialog(
            provider=TranscriptCleanupProvider.OPENROUTER,
            api_keys={TranscriptCleanupProvider.OPENROUTER: "test-key"},
        )

        status = dialog.text_model_picker.provider_requirement
        assert status.text() == "OpenRouter API key found"
        assert status.property("available")

    def test_provider_credential_status_keeps_requirement_when_key_is_missing(self):
        dialog, _values = self._make_text_dialog(
            provider=TranscriptCleanupProvider.OPENROUTER
        )

        status = dialog.text_model_picker.provider_requirement
        assert status.text() == (
            "Requires OpenRouter API key — add it in Settings → App → API keys"
        )
        assert not status.property("available")

    def test_picker_is_one_column_of_labeled_fields(self):
        dialog, _values = self._make_text_dialog()
        picker = dialog.text_model_picker

        assert not hasattr(picker, "activate_button")
        assert not picker.refresh_button.icon().isNull()
        assert picker.provider_combo.minimumSizeHint().width() <= 170

    def test_text_models_use_one_labeled_provider_selector(self):
        dialog, _values = self._make_text_dialog()
        picker = dialog.text_model_picker
        labels = [
            picker.provider_combo.itemText(i)
            for i in range(picker.provider_combo.count())
        ]
        assert labels == [
            "OpenAI", "OpenRouter", "Ollama", "LM Studio", "vLLM",
            "llama.cpp", "LocalAI", "Groq", "OpenCode Go", "OpenCode Zen",
            "Custom…",
        ]
        assert not hasattr(picker, "add_endpoint_button")
        assert picker.provider == TranscriptCleanupProvider.OPENAI
        assert picker.model_combo.currentText() == "gpt-test"
        assert picker.model_combo.badge_text() == "Active"

    def test_selecting_custom_asks_to_add_and_restores_the_current_endpoint(self):
        """Custom… is an action, never a selectable provider.

        Asking for a dialog must not switch the provider, fetch a catalog for
        a pseudo-endpoint, or leave the combo showing "Custom…" when the
        user backs out.
        """
        dialog, _values = self._make_text_dialog()
        picker = dialog.text_model_picker
        picker.add_endpoint_requested.disconnect()
        add_requests = []
        provider_changes = []
        picker.add_endpoint_requested.connect(lambda: add_requests.append(1))
        picker.provider_changed.connect(provider_changes.append)

        picker.provider_combo.setCurrentIndex(
            picker.provider_combo.findText("Custom…")
        )

        assert add_requests == [1]
        assert provider_changes == []
        assert picker.provider == TranscriptCleanupProvider.OPENAI
        assert picker.provider_combo.currentText() == "OpenAI"

    def test_adding_from_custom_selects_the_new_endpoint(self):
        dialog, values = self._make_text_dialog()
        picker = dialog.text_model_picker
        fetches = []
        dialog._fetch_catalog_models = lambda provider, picker, force=False: (
            fetches.append(provider)
        )

        class _AcceptedDialog:
            def __init__(self, profile=None, parent=None):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def result_payload(self):
                return {
                    "name": "LM Studio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "api_key_env": "",
                    "protocol": "chat",
                }

        with patch(
            "ui_qt.dialogs.text_endpoint_dialog.TextEndpointDialog",
            _AcceptedDialog,
        ):
            picker.provider_combo.setCurrentIndex(
                picker.provider_combo.findText("Custom…")
            )

        profiles = values[SettingsKey.TEXT_LLM_PROFILES]
        assert len(profiles) == 1
        assert picker.provider == profiles[0]["id"]
        assert picker.provider_combo.currentText() == "LM Studio"
        labels = [
            picker.provider_combo.itemText(i)
            for i in range(picker.provider_combo.count())
        ]
        assert labels[-2:] == ["LM Studio", "Custom…"]

    def test_switching_provider_updates_the_same_model_picker(self):
        dialog, _values = self._make_text_dialog()
        picker = dialog.text_model_picker

        index = picker.provider_combo.findData(
            TranscriptCleanupProvider.OPENROUTER
        )
        picker.provider_combo.setCurrentIndex(index)

        assert picker.provider == TranscriptCleanupProvider.OPENROUTER
        assert picker.provider_combo.currentText() == "OpenRouter"
        assert picker.model_combo.currentText() == default_transcript_cleanup_model(
            "openrouter"
        )
        assert not picker.sort_combo.isHidden()

    def test_badge_marks_only_the_endpoint_actually_in_use(self):
        """Browsing another endpoint shows no badge, and its tooltip says why."""
        dialog, _values = self._make_text_dialog(
            provider=TranscriptCleanupProvider.OPENROUTER,
            model="openrouter/free",
        )
        picker = dialog.text_model_picker

        assert picker.model_combo.badge_text() == "Active"

        picker.provider_combo.setCurrentIndex(
            picker.provider_combo.findData(TranscriptCleanupProvider.OPENAI)
        )

        assert picker.model_combo.badge_text() == ""
        assert "OpenRouter · openrouter/free" in picker.model_combo.toolTip()

        picker.provider_combo.setCurrentIndex(
            picker.provider_combo.findData(TranscriptCleanupProvider.OPENROUTER)
        )
        assert picker.model_combo.badge_text() == "Active"

    def test_picking_a_model_persists_it_without_a_confirm_step(self):
        dialog, values = self._make_text_dialog()
        picker = dialog.text_model_picker
        index = picker.provider_combo.findData(
            TranscriptCleanupProvider.OPENROUTER
        )
        picker.provider_combo.setCurrentIndex(index)
        picker.model_combo.setCurrentText("anthropic/claude-test")
        picker.model_combo.textActivated.emit("anthropic/claude-test")

        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "openrouter"
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "anthropic/claude-test"
        assert picker.model_combo.badge_text() == "Active"
        assert dialog.text_summary() == "OpenRouter · anthropic/claude-test"

    def test_typed_model_id_persists_on_enter(self):
        dialog, values = self._make_text_dialog()
        picker = dialog.text_model_picker
        line_edit = picker.model_combo.lineEdit()

        line_edit.setText("gpt-typed")
        line_edit.textEdited.emit("gpt-typed")
        line_edit.returnPressed.emit()
        line_edit.editingFinished.emit()

        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "gpt-typed"
        assert picker.model_combo.badge_text() == "Active"

    def test_search_fragment_is_not_saved_when_focus_leaves(self):
        """Typing filters the dropdown, so a fragment is not a model choice."""
        dialog, values = self._make_text_dialog(model="gpt-test")
        picker = dialog.text_model_picker
        line_edit = picker.model_combo.lineEdit()

        line_edit.setText("clau")
        line_edit.textEdited.emit("clau")
        line_edit.editingFinished.emit()

        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "gpt-test"
        assert picker.model_combo.currentText() == "gpt-test"
        assert picker.model_combo.badge_text() == "Active"

    def test_set_active_persists_provider_and_model(self):
        dialog, values = self._make_text_dialog()
        picker = dialog.text_model_picker
        index = picker.provider_combo.findData(
            TranscriptCleanupProvider.OPENROUTER
        )
        picker.provider_combo.setCurrentIndex(index)
        picker.model_combo.setCurrentText("anthropic/claude-test")

        dialog._activate_text_model(TranscriptCleanupProvider.OPENROUTER)

        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "openrouter"
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "anthropic/claude-test"
        assert picker.model_combo.badge_text() == "Active"
        assert dialog.text_summary() == "OpenRouter · anthropic/claude-test"

    def test_local_preset_shows_its_default_url_and_offers_edit_not_delete(self):
        dialog, _values = self._make_text_dialog()
        picker = dialog.text_model_picker

        picker.provider_combo.setCurrentIndex(
            picker.provider_combo.findData("vllm")
        )

        assert picker.provider == "vllm"
        assert picker.provider_url.toolTip() == "http://127.0.0.1:8000/v1"
        assert picker.provider_requirement.text() == "No API key required"
        assert picker.edit_endpoint_button.isEnabled()
        assert not picker.delete_endpoint_button.isEnabled()

    def test_editing_a_local_preset_updates_its_server_and_key_variable(self):
        dialog, values = self._make_text_dialog()
        picker = dialog.text_model_picker
        fetches = []
        dialog._fetch_catalog_models = lambda provider, picker, force=False: (
            fetches.append((provider, force))
        )
        picker.set_provider("vllm")
        opened = []

        class _EditedPreset:
            def __init__(self, profile=None, parent=None):
                opened.append(profile)

            def exec(self):
                return QDialog.DialogCode.Accepted

            def result_payload(self):
                return {
                    "name": "vLLM",
                    "base_url": "http://192.168.1.60:8000/v1",
                    "api_key_env": "VLLM_API_KEY",
                    "protocol": "chat",
                }

        def update_settings(updates):
            values.update(updates)

        with patch(
            "ui_qt.dialogs.text_endpoint_dialog.TextEndpointDialog",
            _EditedPreset,
        ), patch(
            "services.settings.settings_manager.update_settings",
            side_effect=update_settings,
        ):
            dialog._edit_text_endpoint("vllm")

        assert opened[0].id == "vllm"
        assert values["vllm_base_url"] == "http://192.168.1.60:8000/v1"
        assert values["vllm_api_key_env"] == "VLLM_API_KEY"
        profile = picker.current_profile()
        assert profile.base_url == "http://192.168.1.60:8000/v1"
        assert profile.api_key_env == "VLLM_API_KEY"
        assert fetches == [("vllm", True)]
        assert picker.provider_requirement.text() == "Key needed in Settings → App → API keys"
        assert 'Updated "vLLM"' in dialog.message_label.text()
        assert values.get(SettingsKey.TEXT_LLM_PROFILES, []) == []

    def test_custom_endpoint_appears_and_activation_persists(self):
        dialog, values = self._make_dialog(
            extra_settings={
                SettingsKey.TEXT_LLM_PROFILES: [
                    {
                        "id": "custom_abcd1234",
                        "name": "LM Studio",
                        "base_url": "http://127.0.0.1:1234/v1",
                        "api_key_env": "",
                    }
                ],
                SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "custom_abcd1234",
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "local-qwen",
            }
        )
        picker = dialog.text_model_picker
        labels = [
            picker.provider_combo.itemText(i)
            for i in range(picker.provider_combo.count())
        ]
        assert "LM Studio" in labels
        assert picker.provider == "custom_abcd1234"
        assert picker.provider_url.toolTip() == "http://127.0.0.1:1234/v1"
        assert picker.provider_requirement.text() == "No API key required"

        picker.model_combo.setCurrentText("other-local")
        dialog._activate_text_model("custom_abcd1234")
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "custom_abcd1234"
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "other-local"

    def test_assigned_custom_endpoint_cannot_be_deleted(self):
        dialog, values = self._make_dialog(
            extra_settings={
                SettingsKey.TEXT_LLM_PROFILES: [
                    {
                        "id": "custom_abcd1234",
                        "name": "LM Studio",
                        "base_url": "http://127.0.0.1:1234/v1",
                        "api_key_env": "",
                    }
                ],
                SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "custom_abcd1234",
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "local-qwen",
            }
        )
        dialog._delete_text_endpoint("custom_abcd1234")
        assert "in use" in dialog.message_label.text()
        assert len(values[SettingsKey.TEXT_LLM_PROFILES]) == 1

    @pytest.mark.parametrize("saved_model,expected_model", [
        ("gpt-4o-mini", "gpt-6-luna"),
        ("gpt-4.1", "gpt-4.1"),
    ])
    def test_catalog_result_populates_matching_provider(self, saved_model, expected_model):
        dialog, values = self._make_text_dialog(model=saved_model)
        models = ["gpt-4.1", "gpt-4o-mini", "o4-mini"]

        dialog._on_text_models_loaded(
            TranscriptCleanupProvider.OPENAI,
            TranscriptCleanupModelSort.ALPHABETICAL,
            models,
            "",
        )

        picker = dialog.text_model_picker
        assert picker.model_combo.count() == len(models)
        assert picker.model_combo.currentText() == expected_model
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == saved_model
        assert picker.status_label.text() == "3 models available"

    def test_opening_a_text_destination_loads_that_provider_catalog(self):
        dialog, _values = self._make_text_dialog()
        requests = []
        dialog._fetch_catalog_models = lambda provider, picker, force=False: (
            requests.append((provider, picker))
        )

        dialog.rail.select(ONDEMAND_TEXT)
        dialog.rail.select(MEETING_TEXT)

        assert requests[0][1] is dialog.text_model_picker
        assert requests[1][1] is dialog.meeting_model_picker


class TestMeetingDestinations(_DialogTestCase):
    """Meeting voice and intelligence own their own model choices."""

    def _make_meeting_dialog(
        self,
        whisper="auto",
        provider="openrouter",
        model="deepseek/test-model",
        cached=None,
        extra=None,
    ):
        settings = {
            SettingsKey.MEETING_SPEECH_SEPARATE: True,
            SettingsKey.MEETING_WHISPER_MODEL: whisper,
            SettingsKey.MEETING_LLM_PROVIDER: provider,
            SettingsKey.MEETING_LLM_MODEL: model,
        }
        if extra:
            settings.update(extra)
        return self._make_dialog(cached=cached, extra_settings=settings)

    def test_meeting_picker_offers_auto(self):
        dialog, _values = self._make_meeting_dialog()
        names = [
            dialog.meeting_whisper_picker.model_combo.itemData(i)
            for i in range(dialog.meeting_whisper_picker.model_combo.count())
        ]
        assert "auto" in names

    def test_meeting_picker_persists_whisper_model(self):
        dialog, values = self._make_meeting_dialog(
            whisper="auto",
            cached={TINY_REPO: _cached(TINY_REPO, 76_000_000)},
        )
        index = dialog.meeting_whisper_picker.model_combo.findData("tiny")
        dialog.meeting_whisper_picker.model_combo.setCurrentIndex(index)

        assert values[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"
        assert dialog.rail.value(MEETING_VOICE) == "tiny · Detect automatically"

    def test_meeting_llm_activation_persists_provider_and_model(self):
        dialog, values = self._make_meeting_dialog()
        picker = dialog.meeting_model_picker
        index = picker.provider_combo.findData(
            TranscriptCleanupProvider.OPENAI
        )
        picker.provider_combo.setCurrentIndex(index)
        picker.model_combo.setCurrentText("gpt-4o-mini")

        dialog._activate_meeting_llm_model(TranscriptCleanupProvider.OPENAI)

        assert values[SettingsKey.MEETING_LLM_PROVIDER] == "openai"
        assert values[SettingsKey.MEETING_LLM_MODEL] == "gpt-4o-mini"
        assert picker.model_combo.badge_text() == "Active"
        assert dialog.rail.value(MEETING_TEXT) == "OpenAI · gpt-4o-mini"

    def test_meeting_custom_endpoint_activation_persists(self):
        dialog, values = self._make_meeting_dialog(
            provider="custom_abcd1234",
            model="local-qwen",
            extra={
                SettingsKey.TEXT_LLM_PROFILES: [
                    {
                        "id": "custom_abcd1234",
                        "name": "LM Studio",
                        "base_url": "http://127.0.0.1:1234/v1",
                        "api_key_env": "",
                    }
                ]
            },
        )
        picker = dialog.meeting_model_picker
        assert picker.provider == "custom_abcd1234"
        assert picker.provider_url.toolTip() == "http://127.0.0.1:1234/v1"
        picker.model_combo.setCurrentText("other-local")
        dialog._activate_meeting_llm_model("custom_abcd1234")
        assert values[SettingsKey.MEETING_LLM_PROVIDER] == "custom_abcd1234"
        assert values[SettingsKey.MEETING_LLM_MODEL] == "other-local"

    def test_meeting_language_and_core_persist(self):
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value="C:/payload"):
            dialog, values = self._make_meeting_dialog()
        language_index = dialog.meeting_language_combo.findData("en")
        dialog.meeting_language_combo.setCurrentIndex(language_index)
        core_index = dialog.meeting_agent_core_combo.findData(
            MeetingAgentCore.OPENCODE
        )
        dialog.meeting_agent_core_combo.setCurrentIndex(core_index)

        assert values[SettingsKey.MEETING_LANGUAGE] == "en"
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.OPENCODE
        assert dialog.meeting_notes_mode_bar.currentIndex() == 1
        assert dialog.rail.value(MEETING_VOICE).endswith("· English")

    def test_speaker_id_combo_includes_off_and_persists(self):
        dialog, values = self._make_meeting_dialog()
        combo = dialog.meeting_speaker_id_combo
        backends = [combo.itemData(i) for i in range(combo.count())]
        assert backends == [
            MeetingSpeakerIdBackend.OFF,
            MeetingSpeakerIdBackend.LOCAL,
            MeetingSpeakerIdBackend.OPENAI,
        ]
        off_index = combo.findData(MeetingSpeakerIdBackend.OFF)
        combo.setCurrentIndex(off_index)
        assert values[SettingsKey.MEETING_SPEAKER_ID_BACKEND] == (
            MeetingSpeakerIdBackend.OFF
        )
        status = dialog.speaker_id_status.text()
        assert "Me" in status
        assert "Others" in status
        assert "No on-device model" in status

    def test_openai_consent_decline_restores_previous_off(self):
        dialog, values = self._make_meeting_dialog(
            extra={
                SettingsKey.MEETING_SPEAKER_ID_BACKEND: (
                    MeetingSpeakerIdBackend.OFF
                )
            }
        )
        assert dialog.meeting_speaker_id_combo.currentData() == (
            MeetingSpeakerIdBackend.OFF
        )

        class _DeclinedConsent:
            RESULT_ENABLE = "enable"
            result_action = "cancel"

            def __init__(self, parent=None):
                pass

            def exec(self):
                return 0

        with (
            patch.object(
                dialog_module,
                "resolve_meeting_audio_upload_consent",
                return_value=False,
            ),
            patch(
                "ui_qt.dialogs.meeting_audio_consent_dialog.MeetingAudioConsentDialog",
                _DeclinedConsent,
            ),
        ):
            openai_index = dialog.meeting_speaker_id_combo.findData(
                MeetingSpeakerIdBackend.OPENAI
            )
            dialog.meeting_speaker_id_combo.setCurrentIndex(openai_index)

        assert dialog.meeting_speaker_id_combo.currentData() == (
            MeetingSpeakerIdBackend.OFF
        )
        assert values[SettingsKey.MEETING_SPEAKER_ID_BACKEND] == (
            MeetingSpeakerIdBackend.OFF
        )

    def test_speaker_id_status_explains_first_meeting_download(self):
        """No Downloads row exists: the first meeting fetches the model."""
        dialog, _values = self._make_meeting_dialog()
        with patch.object(dialog_module, "speaker_model_path", return_value=None), \
                patch.object(dialog_module, "speaker_model_download_blocked", return_value=""), \
                patch.object(dialog_module, "speaker_model_error", return_value=""):
            dialog.refresh_component_state()
        status = dialog.speaker_id_status.text()
        assert "Hugging Face" in status
        assert "next meeting" in status
        assert "Downloads" not in status
        assert "system audio only" in status
        assert not dialog.speaker_model_download.isHidden()

    def test_speaker_id_status_reports_a_cached_model(self):
        dialog, _values = self._make_meeting_dialog()
        with patch.object(
            dialog_module, "speaker_model_path", return_value="C:/cache/model.onnx"
        ):
            dialog.refresh_component_state()
        assert "is ready" in dialog.speaker_id_status.text()
        assert dialog.speaker_model_download.isHidden()

    def test_speaker_id_status_shows_the_last_failure_with_a_retry(self):
        dialog, _values = self._make_meeting_dialog()
        error = "Could not reach Hugging Face to download the speaker model (network error)."
        with patch.object(dialog_module, "speaker_model_path", return_value=None), \
                patch.object(dialog_module, "speaker_model_download_blocked", return_value=""), \
                patch.object(dialog_module, "speaker_model_error", return_value=error):
            dialog.refresh_component_state()
        assert f"The last download failed. {error}" in dialog.speaker_id_status.text()
        assert not dialog.speaker_model_download.isHidden()

    def test_speaker_id_status_explains_a_blocked_download_without_a_retry(self):
        dialog, _values = self._make_meeting_dialog()
        blocked = "Hugging Face access is set to Never connect, so the speaker model can't download."
        with patch.object(dialog_module, "speaker_model_path", return_value=None), \
                patch.object(dialog_module, "speaker_model_download_blocked", return_value=blocked):
            dialog.refresh_component_state()
        assert blocked in dialog.speaker_id_status.text()
        assert dialog.speaker_model_download.isHidden()

    def test_download_now_fetches_the_speaker_model_off_the_qt_thread(self):
        dialog, _values = self._make_meeting_dialog()
        threads, statuses = [], []

        class _Thread:
            def __init__(self, target, name, daemon):
                threads.append(name)
                self._target = target

            def start(self):
                statuses.append(dialog.speaker_id_status.text())
                self._target()

        installed = []
        with patch.object(dialog_module.threading, "Thread", _Thread), \
                patch("services.update.components.ensure_speaker_model",
                      side_effect=lambda: installed.append(True)), \
                patch.object(dialog_module, "speaker_model_path",
                             side_effect=lambda: "C:/m.onnx" if installed else None), \
                patch.object(dialog_module, "speaker_model_download_blocked", return_value=""), \
                patch.object(dialog_module, "speaker_model_error", return_value=""):
            dialog.refresh_component_state()
            dialog.speaker_model_download.click()
        assert threads == ["speaker-model-download"]
        assert statuses[0].startswith("Downloading")
        assert "is ready" in dialog.speaker_id_status.text()
        assert dialog.speaker_model_download.isHidden()

    def test_refresh_component_state_enables_pi_after_install(self):
        with patch.object(
            dialog_module, "meeting_agent_payload_dir", return_value=None
        ), patch.object(
            dialog_module, "meeting_agent_needs_update", return_value=False
        ), patch.object(dialog_module, "is_frozen", return_value=False):
            dialog, _values = self._make_meeting_dialog()
        item = dialog.meeting_agent_core_combo.model().item(0)
        assert item is not None
        assert not item.isEnabled()
        assert "not built" in dialog.meeting_agent_core_combo.itemText(0)

        with patch.object(
            dialog_module, "meeting_agent_payload_dir", return_value="C:/payload"
        ):
            dialog.refresh_component_state()
        assert item.isEnabled()
        assert dialog.meeting_agent_core_combo.itemText(0) == "Pi (sidecar)"

    def test_pi_label_says_why_it_is_unavailable(self):
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value=None):
            dialog, _values = self._make_meeting_dialog()
        combo = dialog.meeting_agent_core_combo
        for needs_update, frozen, label in (
            (True, True, "Pi (update from Models & engines)"),
            (True, False, "Pi (update from Models & engines)"),
            (False, True, "Pi (install from Models & engines)"),
            (False, False, "Pi (sidecar not built)"),
        ):
            with patch.object(dialog_module, "meeting_agent_payload_dir", return_value=None), \
                    patch.object(dialog_module, "meeting_agent_needs_update",
                                 return_value=needs_update), \
                    patch.object(dialog_module, "is_frozen", return_value=frozen):
                dialog.refresh_component_state()
            assert combo.itemText(0) == label
            assert not combo.model().item(0).isEnabled()

    def test_refresh_component_state_restores_saved_pi_core(self):
        with patch.object(
            dialog_module, "meeting_agent_payload_dir", return_value=None
        ):
            dialog, _values = self._make_meeting_dialog(
                extra={SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI}
            )
        assert dialog.meeting_agent_core_combo.currentData() == MeetingAgentCore.PI
        assert "Pi" in dialog.meeting_agent_core_notice.text()
        assert "no direct API fallback" in dialog.meeting_agent_core_notice.text()
        assert not dialog.meeting_agent_core_notice.isHidden()

        with patch.object(
            dialog_module, "meeting_agent_payload_dir", return_value="C:/payload"
        ):
            dialog.refresh_component_state()
        assert dialog.meeting_agent_core_combo.currentData() == MeetingAgentCore.PI
        assert dialog.meeting_agent_core_notice.isHidden()

    def test_agent_core_combo_lists_only_the_built_in_cores(self):
        dialog, _values = self._make_meeting_dialog()
        combo = dialog.meeting_agent_core_combo
        cores = [combo.itemData(i) for i in range(combo.count())]
        assert cores == [
            MeetingAgentCore.PI,
            MeetingAgentCore.OPENCODE,
        ]
        assert all("Standard API" not in combo.itemText(i) for i in range(combo.count()))
        assert "Downloads" not in dialog.meeting_model_tile.description_label.text()
        assert dialog_module.agent_core_label(MeetingAgentCore.CLAUDE_CODE) == "Claude Code"
        assert dialog_module.agent_core_label(MeetingAgentCore.OPENCODE_CLI) == "OpenCode"
        assert dialog_module.agent_core_label(MeetingAgentCore.NONE) == "Off (Pulses & MCP)"
        assert dialog_module.agent_core_label(MeetingAgentCore.EXTERNAL_MCP) == "External MCP agent"


class TestMeetingAgentChoice(_DialogTestCase):
    """Who runs AI insights: an installed agent or OpenWhisper's engine."""

    @pytest.fixture(autouse=True)
    def _agents_found(self):
        """Claude Code and Codex are found; OpenCode is not installed."""
        scan = {
            MeetingAgentCore.CLAUDE_CODE: CLAUDE,
            MeetingAgentCore.CODEX: CODEX,
            MeetingAgentCore.OPENCODE_CLI: None,
        }
        models = {
            MeetingAgentCore.CLAUDE_CODE: [
                AgentModel("", "Claude Code default"),
                AgentModel("haiku", "Haiku (fastest)"),
                AgentModel("sonnet", "Sonnet"),
            ],
            MeetingAgentCore.CODEX: [AgentModel("", "Codex default")],
        }
        with patch.object(agent_picker, "cached_agents", return_value=scan), \
                patch.object(agent_picker, "scan_installed_agents", return_value=scan), \
                patch.object(agent_picker, "list_agent_models",
                             side_effect=lambda agent: models[agent.id]), \
                patch.object(installed_agents, "configured_default_model",
                             return_value=""):
            yield

    def _make_agent_dialog(self, core, models=None, pi=False):
        extra = {SettingsKey.MEETING_AGENT_CORE: core}
        if models is not None:
            extra[SettingsKey.MEETING_AGENT_MODELS] = models
        with patch.object(dialog_module, "meeting_agent_payload_dir",
                          return_value="C:/pi" if pi else None):
            return self._make_dialog(extra_settings=extra)

    def test_saved_agent_is_chosen_and_hides_the_built_in_insights_model(self):
        dialog, _values = self._make_agent_dialog(
            MeetingAgentCore.CLAUDE_CODE, models={MeetingAgentCore.CLAUDE_CODE: "haiku"}
        )
        picker = dialog.meeting_agent_picker
        assert picker.choice() == MeetingAgentCore.CLAUDE_CODE
        assert picker.tiles[MeetingAgentCore.CLAUDE_CODE].selected
        assert not dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)
        assert dialog.rail.value(MEETING_TEXT) == "Claude Code · Haiku"
        assert picker.model_combo().currentData() == "haiku"
        assert "Claude Team" in picker.usage_label.text()

    def test_agent_thinking_levels_load_and_save(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.CLAUDE_CODE)
        live, final = dialog.meeting_live_thinking_combo, dialog.meeting_final_thinking_combo
        assert dialog.meeting_model_tile.isAncestorOf(dialog.meeting_agent_picker.model_card)
        assert "Claude Code runs live cards" in dialog.meeting_model_tile.description_label.text()
        assert (live.currentData(), final.currentData()) == ("low", "medium")
        assert live.isEnabled() and final.findData("max") >= 0
        final.setCurrentIndex(final.findData("max"))
        assert values[SettingsKey.MEETING_FINAL_THINKING] == "max"
        assert "Sent to Claude Code" in dialog.meeting_thinking_note.text()

    def test_backup_agent_is_off_until_chosen(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.PI)
        combo = dialog.meeting_backup_agent_combo
        assert combo.currentData() == ""
        assert SettingsKey.MEETING_BACKUP_AGENT not in values
        combo.setCurrentIndex(combo.findData(MeetingAgentCore.CODEX))
        assert values[SettingsKey.MEETING_BACKUP_AGENT] == MeetingAgentCore.CODEX

    def test_packaged_sdk_hides_thinking_controls(self):
        dialog, _values = self._make_agent_dialog(MeetingAgentCore.PI)
        assert dialog.meeting_thinking_section.isHidden()
        for combo in (dialog.meeting_live_thinking_combo, dialog.meeting_final_thinking_combo):
            assert not combo.isEnabled() and combo.currentData() == "medium"
        assert dialog.meeting_thinking_note.text().startswith("Pi (sidecar) thinks at Medium")

    def test_built_in_core_shows_the_insights_model_tile(self):
        dialog, _values = self._make_agent_dialog(MeetingAgentCore.PI)
        assert dialog.meeting_notes_mode_bar.currentIndex() == 1
        assert dialog.meeting_agent_picker.isHidden()
        assert dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)
        assert dialog.meeting_advanced_body.isHidden()
        assert dialog.rail.value(MEETING_TEXT) == "OpenRouter · deepseek/test-model"

    def test_off_mode_hides_agent_and_model_pickers(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.PI)
        dialog.meeting_notes_mode_bar.activated.emit(0)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.NONE
        assert dialog.meeting_notes_mode_bar.currentIndex() == 0
        assert not dialog.meeting_no_agent_tile.isHidden()
        assert dialog.meeting_agent_picker.isHidden()
        assert dialog.meeting_model_tile.isHidden()
        assert dialog.rail.value(MEETING_TEXT) == "Off · pulses & MCP"

    def test_choosing_an_agent_saves_it_and_openwhisper_restores_pi_even_if_missing(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.PI)
        picker = dialog.meeting_agent_picker
        picker.tiles[MeetingAgentCore.CODEX].clicked.emit(MeetingAgentCore.CODEX)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.CODEX
        assert picker.choice() == MeetingAgentCore.CODEX
        assert not dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)
        assert dialog.rail.value(MEETING_TEXT) == "Codex · default model"

        dialog.meeting_notes_mode_bar.activated.emit(1)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI
        assert dialog.meeting_agent_core_combo.currentData() == MeetingAgentCore.PI
        assert not dialog.meeting_agent_core_notice.isHidden()
        assert dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)

    def test_openwhisper_restores_pi_when_it_was_the_last_built_in_core(self):
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value="C:/pi"):
            dialog, values = self._make_agent_dialog(MeetingAgentCore.PI, pi=True)
            picker = dialog.meeting_agent_picker
            picker.tiles[MeetingAgentCore.CLAUDE_CODE].clicked.emit(
                MeetingAgentCore.CLAUDE_CODE
            )
            assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.CLAUDE_CODE
            dialog.meeting_notes_mode_bar.activated.emit(1)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI

    def test_saved_agent_starts_from_pi_when_the_payload_is_there(self):
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value="C:/pi"):
            dialog, values = self._make_agent_dialog(MeetingAgentCore.CODEX, pi=True)
            dialog.meeting_notes_mode_bar.activated.emit(1)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI

    def test_agent_core_combo_does_not_save_while_an_agent_is_chosen(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.CLAUDE_CODE)
        combo = dialog.meeting_agent_core_combo
        combo.setCurrentIndex(combo.findData(MeetingAgentCore.PI))
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.CLAUDE_CODE

    def test_switching_to_an_installed_agent_restores_packaged_sdk_choice(self):
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value="C:/payload"):
            dialog, values = self._make_agent_dialog(MeetingAgentCore.OPENCODE, pi=True)
            combo = dialog.meeting_agent_core_combo
            picker = dialog.meeting_agent_picker
            assert combo.currentData() == MeetingAgentCore.OPENCODE
            assert combo.model().item(combo.findData(MeetingAgentCore.OPENCODE)).isEnabled()
            assert combo.currentText() == "OpenCode SDK"
            picker.tiles[MeetingAgentCore.CODEX].clicked.emit(MeetingAgentCore.CODEX)
            assert not dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)
            dialog.refresh_component_state()
            dialog.meeting_notes_mode_bar.activated.emit(1)
            assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.OPENCODE
            assert dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)

    def test_sdk_download_state_refresh_preserves_selection(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.OPENCODE)
        combo = dialog.meeting_agent_core_combo
        index = combo.findData(MeetingAgentCore.OPENCODE)
        assert not combo.model().item(index).isEnabled()
        with patch.object(dialog_module, "meeting_agent_payload_dir", return_value="C:/sdk"):
            dialog.refresh_component_state()
        assert combo.model().item(index).isEnabled()
        assert combo.currentText() == "OpenCode SDK"
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.OPENCODE

    def test_model_choice_merges_into_the_saved_models(self):
        dialog, values = self._make_agent_dialog(
            MeetingAgentCore.CLAUDE_CODE, models={MeetingAgentCore.CODEX: "gpt-x"}
        )
        combo = dialog.meeting_agent_picker.model_combo()
        combo.activated.emit(combo.findData("sonnet"))
        assert values[SettingsKey.MEETING_AGENT_MODELS] == {
            MeetingAgentCore.CODEX: "gpt-x",
            MeetingAgentCore.CLAUDE_CODE: "sonnet",
        }
        assert dialog.rail.value(MEETING_TEXT) == "Claude Code · Sonnet"
        combo.activated.emit(combo.findData(""))
        assert values[SettingsKey.MEETING_AGENT_MODELS][MeetingAgentCore.CLAUDE_CODE] == ""

    def test_saved_agent_that_is_missing_stays_selected_with_a_notice(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.OPENCODE_CLI)
        picker = dialog.meeting_agent_picker
        tile = picker.tiles[MeetingAgentCore.OPENCODE_CLI]
        assert tile.selected
        assert tile.state.tone == agent_picker.MISSING
        assert not tile.selectable
        assert not picker.notice.isHidden()
        assert "until it is installed" in picker.notice_label.text()
        assert picker.model_card.isHidden()
        assert not dialog.meeting_model_picker.isVisibleTo(dialog.meeting_model_tile)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.OPENCODE_CLI
        assert dialog.rail.value(MEETING_TEXT) == "OpenCode · not installed"

    def test_legacy_direct_selection_shows_pi_without_an_api_option(self):
        dialog, values = self._make_agent_dialog(MeetingAgentCore.DIRECT)
        assert dialog.meeting_agent_core() == MeetingAgentCore.PI
        assert dialog.meeting_agent_core_combo.currentData() == MeetingAgentCore.PI
        assert dialog.meeting_agent_core_combo.findData(MeetingAgentCore.DIRECT) == -1
        assert not dialog.meeting_agent_core_notice.isHidden()
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.DIRECT
        dialog.meeting_agent_picker.tiles[MeetingAgentCore.CODEX].clicked.emit(MeetingAgentCore.CODEX)
        dialog.meeting_notes_mode_bar.activated.emit(1)
        assert values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI

    def test_opening_intelligence_uses_the_cached_scan(self):
        dialog, _values = self._make_agent_dialog(MeetingAgentCore.PI)
        with patch.object(agent_picker, "scan_installed_agents") as scan:
            dialog.on_destination_shown(MEETING_INTELLIGENCE)
        scan.assert_not_called()
        assert not dialog.meeting_agent_picker.is_scanning()

    def test_overview_names_the_agent_and_its_sign_in(self):
        dialog, _values = self._make_agent_dialog(
            MeetingAgentCore.CLAUDE_CODE, models={MeetingAgentCore.CLAUDE_CODE: "haiku"}
        )
        assert dialog.meeting_intelligence_overview() == (
            "Haiku", "Claude Code · your Claude Team sign-in"
        )
        assert dialog.meeting_intelligence_is_remote(lambda provider: False)
        assert dialog.meeting_agent_core_label() == "Claude Code"


class TestSharedRuntime(_DialogTestCase):
    """Device and quantization are shared, and runtime_summary reflects the active engine."""

    def test_runtime_summary_tracks_active_engine(self):
        dialog, values = self._make_dialog(
            extra_settings={
                SettingsKey.SELECTED_MODEL: "local_whisper",
                SettingsKey.WHISPER_DEVICE: "cpu",
                SettingsKey.WHISPER_COMPUTE_TYPE: "int8",
            }
        )
        assert dialog.runtime_summary() == "CPU · int8"

        values[SettingsKey.SELECTED_MODEL] = "api"
        assert dialog.runtime_summary() == "Cloud API"

        values[SettingsKey.SELECTED_MODEL] = "parakeet"
        values[SettingsKey.LOCAL_ASR_DEVICES] = {"parakeet": "cuda"}
        assert dialog.runtime_summary() == "GPU"

    def test_meeting_voice_names_the_shared_runtime_destination(self):
        dialog, _values = self._make_dialog(
            extra_settings={SettingsKey.MEETING_SPEECH_SEPARATE: True})
        assert "Models & storage → Models & engines" in dialog.meeting_runtime_label.text()
        assert "Auto · auto" in dialog.meeting_runtime_label.text()


class TestMeetingFollowsDictation(_DialogTestCase):
    """Meetings use the dictation engine until given one of their own."""

    @pytest.mark.parametrize("appearance", ["classic", "omarchy"])
    def test_quick_record_defaults_to_private_and_persists_changes(self, monkeypatch, appearance):
        monkeypatch.setenv("OPENWHISPER_UI", appearance)
        dialog, values = self._make_dialog(active_model="base")
        refreshed = []
        dialog.on_meeting_quick_record_changed = lambda: refreshed.append(values[SettingsKey.MEETING_QUICK_RECORD])
        combo = dialog.meeting_quick_record_combo
        assert combo.currentData() == "private"
        for mode in ("shared", "private"):
            combo.setCurrentIndex(combo.findData(mode))
            assert values[SettingsKey.MEETING_QUICK_RECORD] == mode
        assert refreshed == ["shared", "private"]

    def test_following_shows_one_choice_and_names_the_engine(self):
        dialog, _values = self._make_dialog(active_model="base")
        assert dialog.meeting_engine_combo.currentData() is False
        assert dialog.meeting_source_field.isHidden()
        assert dialog.meeting_local_model_field.isHidden()
        assert dialog.meeting_remote_controls.isHidden()
        assert dialog.meeting_runtime_label.text() == (
            "Meetings use Local Whisper base, the same as dictation. "
            "Change the dictation engine on Dictation → Voice model."
        )

    def test_choosing_a_different_engine_reveals_and_saves_it(self):
        dialog, values = self._make_dialog(
            active_model="base", cached={TINY_REPO: _cached(TINY_REPO, 76_000_000)})
        combo = dialog.meeting_engine_combo
        combo.setCurrentIndex(combo.findData(True))

        assert values[SettingsKey.MEETING_SPEECH_SEPARATE] is True
        assert not dialog.meeting_source_field.isHidden()
        assert not dialog.meeting_local_model_field.isHidden()
        assert dialog.rail.value(MEETING_VOICE) == "auto · Detect automatically"

        picker = dialog.meeting_whisper_picker.model_combo
        picker.setCurrentIndex(picker.findData("tiny"))
        assert dialog.rail.value(MEETING_VOICE) == "tiny · Detect automatically"

        # Back to following: the saved choice stays for next time.
        combo.setCurrentIndex(combo.findData(False))
        assert values[SettingsKey.MEETING_SPEECH_SEPARATE] is False
        assert values[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"
        assert dialog.meeting_local_model_field.isHidden()
        assert dialog.rail.value(MEETING_VOICE) == "base · Detect automatically"

    # Moonshine runs on Windows and macOS only; there is no Linux runtime.
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_a_following_meeting_tracks_a_change_of_dictation_engine(self, _platform):
        dialog, _values = self._make_dialog(active_model="base")
        dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("moonshine"))
        assert dialog.rail.value(MEETING_VOICE).startswith("Moonshine")
        assert "the same as dictation" in dialog.meeting_runtime_label.text()

    def test_an_engine_that_cannot_run_meetings_says_what_meetings_use(self):
        dialog, _values = self._make_dialog(
            extra_settings={SettingsKey.SELECTED_MODEL: "qwen_asr"})
        text = dialog.meeting_runtime_label.text()
        assert text.startswith("Qwen3-ASR 0.6B can't transcribe meetings, so meetings use ")

    def test_parakeet_unified_follows_dictation_for_meetings(self):
        dialog, _values = self._make_dialog(
            extra_settings={
                SettingsKey.SELECTED_MODEL: "parakeet_unified",
                SettingsKey.LOCAL_ASR_MODELS: {"parakeet_unified": "parakeet-unified-en"},
            })
        text = dialog.meeting_runtime_label.text()
        assert "Parakeet Unified EN 0.6B, the same as dictation." in text

    def test_use_for_meetings_gives_meetings_the_paired_computer(self):
        dialog, values = self._make_dialog(active_model="base")
        dialog.use_remote_for_meetings()
        assert values[SettingsKey.MEETING_SPEECH_SEPARATE] is True
        assert values[SettingsKey.MEETING_ASR_SOURCE] == "remote"
        assert dialog.meeting_engine_combo.currentData() is True
        assert dialog.meeting_source_combo.currentData() == "remote"
        assert dialog.rail.value(MEETING_VOICE).startswith("Remote computer")


class TestOnDemandEngine(_DialogTestCase):
    """On-demand recording engine routes through the main-window path."""

    def test_engine_combo_invokes_backend_callback(self):
        dialog, _values = self._make_dialog()
        requested = []
        dialog.on_backend_changed = requested.append
        index = dialog.engine_combo.findData("api")
        dialog.engine_combo.setCurrentIndex(index)
        assert requested == ["API"]
        assert not dialog.ondemand_whisper_picker.isEnabled()


class TestCleanupSettingsOwnership(_DialogTestCase):
    """Cleanup Settings must not overwrite Model Manager selections."""

    @pytest.mark.parametrize("reasoning", ["off", "low", "medium", "high"])
    def test_thinking_level_loads_saves_and_refreshes(self, reasoning):
        dialog, values = self._make_dialog(extra_settings={
            SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "gpt-5-mini",
            SettingsKey.TRANSCRIPT_CLEANUP_REASONING: reasoning,
        })
        assert dialog.cleanup_reasoning_combo.currentData() == reasoning
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == reasoning

        combo = dialog.cleanup_reasoning_combo
        combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == combo.currentData()

        values[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] = reasoning
        dialog.refresh()
        assert combo.currentData() == reasoning

    def test_saving_cleanup_settings_preserves_text_model_keys(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            isolated.save_all_settings(
                {
                    SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "openrouter",
                    SettingsKey.TRANSCRIPT_CLEANUP_MODEL: "provider/model-test",
                    SettingsKey.TRANSCRIPT_CLEANUP_REASONING: "high",
                    SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT: (
                        TranscriptCleanupModelSort.NEWEST
                    ),
                }
            )
            with _isolated_settings(isolated):
                dialog = settings_dialog_module.SettingsDialog(
                    background_cache_scan=False
                )
                dialog.transcript_cleanup_check.toggle()

            saved = isolated.load_all_settings()
            assert saved[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "openrouter"
            assert saved[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] == "provider/model-test"
            assert saved[SettingsKey.TRANSCRIPT_CLEANUP_REASONING] == "high"
            assert saved[SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT] == TranscriptCleanupModelSort.NEWEST

    def test_cleanup_page_hosts_the_cleanup_model_picker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            with _isolated_settings(isolated):
                dialog = settings_dialog_module.SettingsDialog(
                    background_cache_scan=False
                )
                page = dialog._pages[CLEANUP]
                picker = dialog.models.text_model_picker
                assert page.isAncestorOf(picker)
                assert page.isAncestorOf(dialog.models.cleanup_reasoning_combo)
                assert dialog.cleanup_model_tile.isAncestorOf(picker)
                assert not hasattr(dialog, "open_model_manager_btn")

    def test_saving_meeting_settings_preserves_model_keys(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            isolated.save_all_settings(
                {
                    SettingsKey.MEETING_SPEECH_SEPARATE: True,
                    SettingsKey.MEETING_WHISPER_MODEL: "tiny",
                    SettingsKey.MEETING_LLM_PROVIDER: "openai",
                    SettingsKey.MEETING_LLM_MODEL: "gpt-4o-mini",
                    SettingsKey.MEETING_LANGUAGE: "fr",
                    SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI,
                    SettingsKey.MEETING_SPEAKER_ID_BACKEND: (
                        MeetingSpeakerIdBackend.OPENAI
                    ),
                    SettingsKey.TEXT_LLM_PROFILES: [
                        {
                            "id": "custom_abcd1234",
                            "name": "LM Studio",
                            "base_url": "http://127.0.0.1:1234/v1",
                            "api_key_env": "",
                        }
                    ],
                }
            )
            with _isolated_settings(isolated):
                dialog = settings_dialog_module.SettingsDialog(
                    background_cache_scan=False
                )
                assert dialog.rail.value(MEETING_VOICE) == "tiny · French"
                assert dialog.rail.value(MEETING_INTELLIGENCE) == "OpenAI · gpt-4o-mini"
                assert dialog.models.meeting_agent_core_label() == "Pi (sidecar)"
                assert dialog.models.speaker_id_is_remote()
                dialog.meeting_end_polish_check.setChecked(
                    not dialog.meeting_end_polish_check.isChecked()
                )

            saved = isolated.load_all_settings()
            assert saved[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"
            assert saved[SettingsKey.MEETING_LLM_PROVIDER] == "openai"
            assert saved[SettingsKey.MEETING_LLM_MODEL] == "gpt-4o-mini"
            assert saved[SettingsKey.MEETING_LANGUAGE] == "fr"
            assert saved[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI
            assert saved[SettingsKey.MEETING_SPEAKER_ID_BACKEND] == MeetingSpeakerIdBackend.OPENAI
            assert saved[SettingsKey.TEXT_LLM_PROFILES][0]["id"] == "custom_abcd1234"

    def test_meeting_voice_detail_shows_off_speaker_id(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            isolated.save_all_settings(
                {
                    SettingsKey.MEETING_SPEAKER_ID_BACKEND: (
                        MeetingSpeakerIdBackend.OFF
                    ),
                }
            )
            with _isolated_settings(isolated):
                dialog = settings_dialog_module.SettingsDialog(
                    background_cache_scan=False
                )
                assert "Me / Others labels" in dialog.models.meeting_voice_detail()

    def test_intelligence_page_hosts_the_meeting_picker_and_agent_core(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            with _isolated_settings(isolated):
                dialog = settings_dialog_module.SettingsDialog(
                    background_cache_scan=False
                )
                page = dialog._pages[MEETING_INTELLIGENCE]
                assert page.isAncestorOf(dialog.models.meeting_model_picker)
                assert page.isAncestorOf(dialog.models.meeting_agent_core_combo)
                assert page.isAncestorOf(dialog.meeting_past_recall_tile)
                assert not hasattr(dialog, "open_meeting_model_manager_btn")
                # Who runs AI insights comes first, above the insights model.
                picker = dialog.meeting_agent_picker
                assert page.isAncestorOf(picker)
                assert picker.y() < dialog.meeting_model_tile.y()
                entries = [
                    entry for entry in dialog._search_index()
                    if entry.title == "Who runs AI insights"
                ]
                assert len(entries) == 1
                assert entries[0].target is picker
                assert entries[0].destination == MEETING_INTELLIGENCE
                assert "claude code" in entries[0].keywords
                assert "pi" in entries[0].keywords.split()
                heading, subtitle = dialog._headings[MEETING_INTELLIGENCE]
                assert "coding agent" in subtitle and "MCP" in subtitle
                assert "OpenWhisper's built-in engine" not in subtitle


class TestApiModelSelection(_DialogTestCase):
    def test_model_selection_persists_and_updates_rail(self):
        dialog, values = self._make_dialog(extra_settings={
            SettingsKey.SELECTED_MODEL: "api",
            SettingsKey.API_TRANSCRIPTION_MODEL: "whisper-1",
        })
        requested = []
        dialog.on_backend_changed = requested.append
        assert not dialog.api_server.isHidden()
        assert dialog.ondemand_whisper_field.isHidden()
        assert dialog.api_server.server_combo.currentData() == "openai"
        combo = dialog.api_server.model_combo
        assert combo.currentData() == "whisper-1"
        assert combo.currentText() == "whisper-1 (retiring Feb 26, 2027)"
        combo.setCurrentIndex(combo.findData("gpt-transcribe"))
        assert values[SettingsKey.API_TRANSCRIPTION_MODEL] == "gpt-transcribe"
        assert requested == ["API"]
        assert dialog.rail.value(ONDEMAND_VOICE) == "OpenAI · gpt-transcribe"
        assert dialog.voice_detail() == "Sent to OpenAI (api.openai.com) for transcription"
        assert dialog.voice_is_cloud() and dialog.voice_is_remote()
        dialog.refresh()
        assert requested == ["API"]

    def test_a_server_on_this_computer_keeps_audio_here(self):
        dialog, values = self._make_dialog(extra_settings={
            SettingsKey.SELECTED_MODEL: "api",
            SettingsKey.API_TRANSCRIPTION_ENDPOINT: "speaches",
        })
        requested = []
        dialog.on_backend_changed = requested.append
        assert dialog.api_server.server_combo.currentData() == "speaches"
        assert dialog.rail.value(ONDEMAND_VOICE) == "Speaches · Systran/faster-whisper-small"
        assert dialog.voice_detail() == "On this computer · Speaches"
        assert not dialog.voice_is_cloud() and not dialog.voice_is_remote()
        servers = dialog.api_server.server_combo
        servers.setCurrentIndex(servers.findData("groq"))
        assert values[SettingsKey.API_TRANSCRIPTION_ENDPOINT] == "groq"
        assert requested == ["API"]
        assert dialog.rail.value(ONDEMAND_VOICE) == "Groq · whisper-large-v3-turbo"
        assert dialog.voice_is_cloud()
        assert dialog.voice_detail() == "Sent to Groq (api.groq.com) for transcription"

    def test_retired_models_leave_the_picker_after_shutdown(self):
        from datetime import date

        from services.speech import openai_retirement

        with patch.object(openai_retirement, "_today", lambda: date(2027, 2, 26)):
            dialog, _values = self._make_dialog(extra_settings={
                SettingsKey.SELECTED_MODEL: "api",
                SettingsKey.API_TRANSCRIPTION_MODEL: "whisper-1",
                SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
            })
            combo = dialog.api_server.model_combo
            assert [combo.itemData(i) for i in range(combo.count())] == ["gpt-transcribe", "gpt-6.3-astra"]
            assert combo.currentData() == "gpt-transcribe"
            speaker = dialog.meeting_speaker_id_combo
            backends = [speaker.itemData(i) for i in range(speaker.count())]
            assert backends == [MeetingSpeakerIdBackend.OFF, MeetingSpeakerIdBackend.LOCAL]
            assert speaker.currentData() == MeetingSpeakerIdBackend.LOCAL


class TestOptionalSpeechSummary(_DialogTestCase):
    # Moonshine runs on Windows and macOS only; there is no Linux runtime.
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_rail_reports_optional_family_and_meeting_model(self, _platform):
        dialog, _ = self._make_dialog(extra_settings={
            SettingsKey.SELECTED_MODEL: "parakeet",
            SettingsKey.MEETING_SPEECH_SEPARATE: True,
            SettingsKey.MEETING_ASR_MODEL: "moonshine-small",
        })
        assert dialog.rail.value(ONDEMAND_VOICE) == "Parakeet TDT 0.6B v3"
        assert dialog.rail.value(MEETING_VOICE) == (
            "Moonshine Streaming Small · Detect automatically"
        )
        dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("moonshine"))
        assert "Moonshine" in dialog.rail.value(ONDEMAND_VOICE)


def test_display_name_falls_back_to_the_default_backend():
    from config import config

    default_display = next(
        display for display, value in config.MODEL_VALUE_MAP.items()
        if value == config.DEFAULT_BACKEND
    )
    assert dialog_module._display_name_for_backend("parakeet") == "Parakeet"
    assert dialog_module._display_name_for_backend("api") == "API"
    assert dialog_module._display_name_for_backend("not-a-backend") == default_display
    assert dialog_module._display_name_for_backend("") == default_display

class TestNewTextProviders(_DialogTestCase):
    def test_independent_model_memory_survives_dialog_recreation(self):
        dialog, values = self._make_dialog()
        dialog.text_model_picker.set_provider("ollama", "llama3.2")
        dialog._activate_text_model("ollama")
        dialog.meeting_model_picker.set_provider("groq", "llama-3.3-70b-versatile")
        dialog._activate_meeting_llm_model("groq")
        assert values["cleanup_model_memory"] == {"ollama": "llama3.2"}
        assert values["meeting_model_memory"] == {"groq": "llama-3.3-70b-versatile"}
        reopened, _ = self._make_dialog(extra_settings=values)
        assert reopened.text_model_picker._staged_models["ollama"] == "llama3.2"
        assert reopened.meeting_model_picker._staged_models["groq"] == "llama-3.3-70b-versatile"

    def test_unknown_go_model_cannot_be_assigned(self):
        dialog, values = self._make_dialog()
        picker = dialog.text_model_picker
        picker.set_provider("opencode_go")
        picker.set_models(["glm-5.2", "future-model"])
        assert not picker.model_combo.model().item(1).isEnabled()
        picker.model_combo.setCurrentText("future-model")
        dialog._activate_text_model("opencode_go")
        assert values[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] == "openai"
        assert "no supported API route" in dialog.message_label.text()

    def test_stale_ollama_catalog_result_is_discarded(self):
        dialog, _ = self._make_dialog()
        key = ("ollama", "alphabetical")
        old_token = object()
        dialog._catalog_tokens[key] = old_token
        dialog._text_models_loading.add(key)
        dialog._invalidate_text_catalog("ollama")
        dialog._on_text_models_loaded("ollama", "alphabetical", ["old-model"], "", old_token)
        assert key not in dialog._text_models_cache

    def test_failed_refresh_keeps_last_catalog_after_provider_switch(self):
        dialog, _ = self._make_dialog()
        picker = dialog.text_model_picker
        picker.set_provider("groq")
        dialog._on_text_models_loaded("groq", "alphabetical", ["llama-3.3-70b-versatile"], "")
        picker.set_provider("ollama")
        picker.set_provider("groq")
        dialog._on_text_models_loaded("groq", "alphabetical", [], "offline")
        assert picker.model_combo.count() == 1
        assert "offline" in picker.status_label.text()

    def test_running_local_servers_are_marked_and_offered_instead_of_a_missing_key(self):
        dialog, _ = self._make_dialog()
        picker = dialog.text_model_picker
        picker.set_provider("openrouter")
        found = {"http://127.0.0.1:1234/v1": "lm_studio", "http://127.0.0.1:8080/v1": "llama_cpp"}
        with patch("services.ai.local_text_servers.detect_running_servers",
                   return_value=found) as detect:
            dialog.on_destination_shown(CLEANUP)
            deadline = time.monotonic() + 5
            while "Running" not in picker.provider_combo.itemText(
                    picker.provider_combo.findData("lm_studio")) and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.01)
            dialog.on_destination_shown(CLEANUP)
        assert detect.call_count == 1  # once per Settings, no polling
        probed = detect.call_args.args[0]
        assert "http://127.0.0.1:9931/v1" in probed and "http://127.0.0.1:8080/v1" in probed
        assert picker.provider_combo.itemText(picker.provider_combo.findData("lm_studio")) == "LM Studio · Running"
        assert picker.provider_combo.itemText(picker.provider_combo.findData("llama_cpp")) == "llama.cpp"
        assert picker.provider == "openrouter"
        assert picker.provider_requirement.text() == (
            "Key needed in Settings → App → API keys, or choose LM Studio, "
            "running on this computer"
        )
        assert picker.provider_requirement.toolTip() == (
            "Requires OpenRouter API key — add it in Settings → App → API keys"
        )
        picker.set_provider("llama_cpp")
        assert "Answering at http://127.0.0.1:8080/v1" in picker.provider_combo.toolTip()
        picker.set_provider("lm_studio")
        assert picker.provider_requirement.text() == "No API key required"
        assert "Running on this computer." in picker.provider_combo.toolTip()

    def test_local_thinking_model_enables_the_thinking_level(self):
        from services.ai.text_model_catalog import TextModelSpec, remember_server_specs

        dialog, _ = self._make_dialog()
        picker = dialog.text_model_picker
        picker.set_provider("ollama", "qwen3")
        dialog._on_text_provider_changed("ollama")
        assert not dialog.cleanup_reasoning_combo.isEnabled()
        remember_server_specs("http://localhost:11434/v1", {"qwen3": TextModelSpec(
            reasoning=True, reasoning_format="openai", thinking_levels={"off": "none"})})
        dialog._on_text_models_loaded("ollama", "alphabetical", ["qwen3"], "")
        assert dialog.cleanup_reasoning_combo.isEnabled()

    def test_ollama_exposes_edit_but_not_delete(self):
        dialog, _ = self._make_dialog()
        picker = dialog.text_model_picker
        picker.set_provider("ollama")
        assert picker.edit_endpoint_button.isEnabled()
        assert not picker.delete_endpoint_button.isEnabled()
        assert picker.provider_requirement.text() == "No API key required"

def test_meeting_remote_source_is_independent_and_preserves_local_model():
    settings = InMemorySettings({SettingsKey.SELECTED_MODEL: "local_whisper",
                              SettingsKey.MEETING_SPEECH_SEPARATE: True,
                              SettingsKey.MEETING_WHISPER_MODEL: "tiny"})
    with _isolated_settings(settings):
        host = _Host(lambda: "base")
        models = host.models
        models.refresh()
        assert models.meeting_source_combo.currentData() == "local"
        assert not models.meeting_local_model_field.isHidden()
        models.meeting_source_combo.setCurrentIndex(models.meeting_source_combo.findData("remote"))
        assert models.meeting_local_model_field.isHidden()
        assert not models.meeting_remote_controls.isHidden()
        assert "Microphone and system audio are sent" in models.meeting_runtime_label.text()
        assert settings.values[SettingsKey.SELECTED_MODEL] == "local_whisper"
        assert settings.values[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"
        reopened = _Host(lambda: "base")
        reopened.models.refresh()
        assert reopened.models.meeting_source_combo.currentData() == "remote"
        reopened.models.meeting_source_combo.setCurrentIndex(0)
        assert reopened.models.meeting_whisper_picker.current_model() == "tiny"


def test_meeting_remote_settings_link_and_unpaired_connection_check(monkeypatch):
    from ui_qt.dialogs.settings_destinations import REMOTE_ENGINE
    from tests.test_remote_engine import _wait_for
    settings = InMemorySettings({SettingsKey.MEETING_SPEECH_SEPARATE: True,
                                 SettingsKey.MEETING_ASR_SOURCE: "remote"})
    with _isolated_settings(settings):
        host = _Host(lambda: None)
        selected = []
        host.select_destination = selected.append
        host.models.refresh()
        host.models._open_meeting_remote_settings()
        assert selected == [REMOTE_ENGINE]
        host.models._test_meeting_remote()
        assert _wait_for(lambda: (QApplication.processEvents() or True)
                         and host.models.meeting_remote_test.isEnabled())
        assert "Pair a computer" in host.models.meeting_remote_status.text()


def test_settings_closed_mid_scan_is_not_held_by_the_worker():
    # The worker used to emit on Settings from its own thread, which raced
    # Settings being destroyed (every test's teardown, and app shutdown).
    gate = threading.Event()

    def scan(max_age_seconds=None):
        gate.wait(5)
        return {}

    settings = InMemorySettings({SettingsKey.SELECTED_MODEL: "local_whisper"})
    with _isolated_settings(settings), \
            patch.object(dialog_module, "scan_cached_models", side_effect=scan):
        host = QWidget()
        models = ModelAssignments(host, NavRail(host), QLabel(host))
        models.refresh()
        workers = [t for t in threading.enumerate()
                   if t.name == "settings-models-cache-scan"]
        assert workers
        ref = weakref.ref(models)
        del models
        host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        del host
        gc.collect()
        assert ref() is None
        gate.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
        QApplication.processEvents()
