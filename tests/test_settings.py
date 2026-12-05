import pytest

from tests.helpers import patch_setting_defaults
import tempfile
import os
import json
import sys
import threading
from unittest.mock import patch

from services.settings import (
    RecordingTriggerMode,
    SettingsKey,
    SettingsManager,
    UiFontScale,
    resolve_recording_trigger_mode,
    resolve_ui_font_scale,
    resolve_update_check_enabled,
    resolve_update_notify_enabled,
    setting_value,
)
from config import config


class TestSettingsManager:
    @pytest.fixture(autouse=True)
    def _setup(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_settings_file = os.path.join(self.temp_dir, "test_settings.json")
        self.settings_manager = SettingsManager(self.test_settings_file)

    @pytest.fixture(autouse=True)
    def _teardown(self):
        yield
        if os.path.exists(self.test_settings_file):
            os.remove(self.test_settings_file)
        os.rmdir(self.temp_dir)

    def test_restore_clipboard_is_off_until_saved_on(self):
        assert setting_value(
            SettingsKey.RESTORE_CLIPBOARD, self.settings_manager.load_all_settings()
        ) is False

        # Someone who turned it on before the default changed keeps it on.
        with open(self.test_settings_file, "w") as f:
            json.dump({SettingsKey.RESTORE_CLIPBOARD: True}, f)
        assert setting_value(
            SettingsKey.RESTORE_CLIPBOARD, self.settings_manager.load_all_settings()
        ) is True

    def test_load_hotkey_settings_default(self):
        hotkeys = self.settings_manager.load_hotkey_settings()
        assert hotkeys == config.DEFAULT_HOTKEYS

    def test_save_and_load_hotkey_settings(self):
        test_hotkeys = {
            'record_toggle': 'f1',
            'cancel': 'f2',
            'enable_disable': 'ctrl+f3'
        }

        self.settings_manager.save_hotkey_settings(test_hotkeys)

        loaded_hotkeys = self.settings_manager.load_hotkey_settings()
        assert loaded_hotkeys == test_hotkeys

    def test_load_hotkey_settings_partial(self):
        partial_settings = {
            'hotkeys': {
                'record_toggle': 'f1'
                # Missing other keys
            }
        }

        with open(self.test_settings_file, 'w') as f:
            json.dump(partial_settings, f)

        # Should return the partial data, not defaults
        loaded_hotkeys = self.settings_manager.load_hotkey_settings()
        assert loaded_hotkeys == {'record_toggle': 'f1'}

    def test_save_hotkey_settings_invalid_file(self):
        invalid_manager = SettingsManager("/invalid/path/settings.json")

        with pytest.raises(Exception):
            invalid_manager.save_hotkey_settings({'test': 'value'})

    def test_load_all_settings(self):
        test_settings = {
            'hotkeys': {'record_toggle': 'f1'},
            'other_setting': 'value'
        }

        with open(self.test_settings_file, 'w') as f:
            json.dump(test_settings, f)

        loaded_settings = self.settings_manager.load_all_settings()
        assert loaded_settings == test_settings

    def test_load_all_settings_empty(self):
        loaded_settings = self.settings_manager.load_all_settings()
        assert loaded_settings == {}

    def test_each_whole_load_is_an_independent_copy_of_what_was_saved(self):
        saved = {
            "hotkeys": {"record_toggle": "f1"},
            "dictation_dictionary": [{"term": "Kubernetes", "starred": True, "uses": 3}],
            "ratio": 0.5, "count": 12, "big": 2 ** 70, "nothing": None, "text": "naïve ☕",
        }
        self.settings_manager.save_all_settings(saved)

        first = self.settings_manager.load_all_settings()
        first["hotkeys"]["record_toggle"] = "f9"
        first["dictation_dictionary"][0]["term"] = "changed"
        first["added"] = True
        second = self.settings_manager.load_all_settings()

        assert second == saved
        assert [type(second[key]) for key in ("ratio", "count", "big", "nothing")] == [
            float, int, int, type(None)]
        assert list(second) == list(saved)

    def test_load_settings_returns_only_the_saved_keys_asked_for(self):
        self.settings_manager.save_all_settings({
            "auto_paste": False, "remote_host_devices": [{"id": "a"}], "other": 1,
        })

        loaded = self.settings_manager.load_settings(
            (SettingsKey.AUTO_PASTE, SettingsKey.REMOTE_HOST_DEVICES, SettingsKey.HOST_MODE))

        assert loaded == {"auto_paste": False, "remote_host_devices": [{"id": "a"}]}
        assert SettingsKey.AUTO_PASTE.read(loaded) is False
        # Not saved, so its declared default applies.
        assert SettingsKey.HOST_MODE.read(loaded) is False

    def test_load_settings_copies_what_it_returns(self):
        self.settings_manager.save_all_settings({"remote_host_devices": [{"id": "a"}]})

        loaded = self.settings_manager.load_settings(("remote_host_devices",))
        loaded["remote_host_devices"][0]["id"] = "changed"
        loaded["remote_host_devices"].append({"id": "b"})

        assert self.settings_manager.load_settings(("remote_host_devices",)) == {
            "remote_host_devices": [{"id": "a"}]}
        assert self.settings_manager.load_all_settings() == {
            "remote_host_devices": [{"id": "a"}]}
        assert self.settings_manager.get("remote_host_devices") == [{"id": "a"}]

    def test_load_settings_follows_saves_and_outside_edits_without_rereading_between(self):
        self.settings_manager.save_all_settings({"auto_paste": True})
        native_open = open
        reads = []

        def counting_open(path, mode="r", *args, **kwargs):
            if str(path) == self.test_settings_file and mode == "r":
                reads.append(path)
            return native_open(path, mode, *args, **kwargs)

        with patch("builtins.open", counting_open):
            for _ in range(5):
                assert self.settings_manager.load_settings(("auto_paste",)) == {"auto_paste": True}
                assert self.settings_manager.get("auto_paste") is True
            assert len(reads) == 0

            self.settings_manager.save_setting("auto_paste", False)
            assert self.settings_manager.load_settings(("auto_paste",)) == {"auto_paste": False}
            assert len(reads) == 1  # save_setting reads strict once; subsequent load hits cache

            replacement = os.path.join(self.temp_dir, "replacement.json")
            with native_open(replacement, "w", encoding="utf-8") as handle:
                json.dump({"auto_paste": True, "added_outside": 1}, handle)
            os.replace(replacement, self.test_settings_file)
            assert self.settings_manager.load_settings(("auto_paste", "added_outside")) == {
                "auto_paste": True, "added_outside": 1}

    def test_get_returns_the_default_for_a_key_that_is_not_saved(self):
        self.settings_manager.save_all_settings({"saved_none": None})
        assert self.settings_manager.get("missing", "fallback") == "fallback"
        assert self.settings_manager.get("missing") is None
        assert self.settings_manager.get("saved_none", "fallback") is None

    def test_save_all_settings(self):
        test_settings = {
            'hotkeys': {'record_toggle': 'f1'},
            'window_size': '400x300'
        }

        self.settings_manager.save_all_settings(test_settings)

        with open(self.test_settings_file, 'r') as f:
            saved_data = json.load(f)

        assert saved_data == test_settings

    def test_concurrent_setting_writes_preserve_every_key(self):
        threads = [
            threading.Thread(
                target=self.settings_manager.save_setting,
                args=(f"worker_{index}", index),
            )
            for index in range(20)
        ]

        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        assert not any(thread.is_alive() for thread in threads)
        assert self.settings_manager.load_all_settings() == {
            f"worker_{index}": index for index in range(20)
        }

    def test_failed_atomic_replace_preserves_previous_settings(self):
        original = {"kept": True}
        self.settings_manager.save_all_settings(original)

        with patch("services.settings.core.os.replace", side_effect=OSError("blocked")):
            with pytest.raises(OSError, match="blocked"):
                self.settings_manager.save_setting("new", "value")

        assert self.settings_manager.load_all_settings() == original
        assert os.listdir(self.temp_dir) == ["test_settings.json"]

    def test_malformed_file_is_not_overwritten_by_single_setting(self):
        with open(self.test_settings_file, "w", encoding="utf-8") as handle:
            handle.write("{not-json")

        with pytest.raises(json.JSONDecodeError):
            self.settings_manager.save_setting("new", "value")

        with open(self.test_settings_file, encoding="utf-8") as handle:
            assert handle.read() == "{not-json"

    def test_update_settings_merges_and_removes_in_one_transaction(self):
        self.settings_manager.save_all_settings({"keep": 1, "remove": 2})

        committed = self.settings_manager.update_settings(
            {"added": 3}, remove=("remove",)
        )

        assert committed == {"keep": 1, "added": 3}
        assert self.settings_manager.load_all_settings() == committed

    def test_mutate_settings_commits_structured_change_and_returns_result(self):
        self.settings_manager.save_all_settings({"profiles": [{"id": "a"}]})

        def append_profile(settings):
            settings["profiles"].append({"id": "b"})
            return "b"

        result = self.settings_manager.mutate_settings(append_profile)

        assert result == "b"
        assert self.settings_manager.load_all_settings()["profiles"] == [
            {"id": "a"}, {"id": "b"},
        ]

    def test_mutate_settings_does_not_write_when_callback_fails(self):
        original = {"keep": True}
        self.settings_manager.save_all_settings(original)

        def fail(settings):
            settings["leak"] = True
            raise RuntimeError("invalid mutation")

        with pytest.raises(RuntimeError, match="invalid mutation"):
            self.settings_manager.mutate_settings(fail)

        assert self.settings_manager.load_all_settings() == original

    def test_is_hf_hub_offline_env_set(self):
        """Env helper should reflect the externally supplied HF_HUB_OFFLINE."""
        from services.settings import is_hf_hub_offline_env_set

        previous = os.environ.pop("HF_HUB_OFFLINE", None)
        try:
            assert not is_hf_hub_offline_env_set()
            os.environ["HF_HUB_OFFLINE"] = "1"
            assert is_hf_hub_offline_env_set()
            os.environ["HF_HUB_OFFLINE"] = "0"
            assert not is_hf_hub_offline_env_set()
        finally:
            if previous is None:
                os.environ.pop("HF_HUB_OFFLINE", None)
            else:
                os.environ["HF_HUB_OFFLINE"] = previous

    def test_hf_access_policy_defaults_to_ask(self):
        """A new installation (no settings file) should default to 'ask'."""
        from services.settings import HuggingFaceAccessPolicy

        policy = self.settings_manager.load_hf_access_policy()
        assert policy == HuggingFaceAccessPolicy.ASK
        # No settings file should be created just by reading the default
        assert not os.path.exists(self.test_settings_file)

    def test_hf_access_policy_migrates_legacy_offline_true_to_never(self):
        """Legacy hf_hub_offline=true should migrate to the 'never' policy."""
        from services.settings import HuggingFaceAccessPolicy, SettingsKey

        self.settings_manager.save_all_settings({SettingsKey.HF_HUB_OFFLINE: True})
        policy = self.settings_manager.load_hf_access_policy()
        assert policy == HuggingFaceAccessPolicy.NEVER

        # Migration should be persisted and the legacy key removed
        stored = self.settings_manager.load_all_settings()
        assert stored.get(SettingsKey.HF_ACCESS_POLICY) == HuggingFaceAccessPolicy.NEVER
        assert SettingsKey.HF_HUB_OFFLINE not in stored

    def test_hf_access_policy_migrates_legacy_offline_false_to_ask(self):
        """Legacy hf_hub_offline=false should migrate to 'ask' for existing installs."""
        from services.settings import HuggingFaceAccessPolicy, SettingsKey

        self.settings_manager.save_all_settings({SettingsKey.HF_HUB_OFFLINE: False})
        policy = self.settings_manager.load_hf_access_policy()
        assert policy == HuggingFaceAccessPolicy.ASK

        stored = self.settings_manager.load_all_settings()
        assert stored.get(SettingsKey.HF_ACCESS_POLICY) == HuggingFaceAccessPolicy.ASK
        assert SettingsKey.HF_HUB_OFFLINE not in stored

    def test_hf_access_policy_invalid_value_falls_back_to_ask(self):
        """A corrupted policy value should fall back to 'ask' and be repaired."""
        from services.settings import HuggingFaceAccessPolicy, SettingsKey

        self.settings_manager.save_all_settings(
            {SettingsKey.HF_ACCESS_POLICY: "yolo"}
        )
        policy = self.settings_manager.load_hf_access_policy()
        assert policy == HuggingFaceAccessPolicy.ASK
        stored = self.settings_manager.load_all_settings()
        assert stored.get(SettingsKey.HF_ACCESS_POLICY) == HuggingFaceAccessPolicy.ASK

    def test_save_hf_access_policy_roundtrip_and_legacy_cleanup(self):
        """Saving a policy should persist it and drop the legacy key."""
        from services.settings import HuggingFaceAccessPolicy, SettingsKey

        self.settings_manager.save_all_settings({SettingsKey.HF_HUB_OFFLINE: True})
        self.settings_manager.save_hf_access_policy(HuggingFaceAccessPolicy.ALWAYS)

        assert self.settings_manager.load_hf_access_policy() == HuggingFaceAccessPolicy.ALWAYS
        stored = self.settings_manager.load_all_settings()
        assert SettingsKey.HF_HUB_OFFLINE not in stored

    def test_save_hf_access_policy_rejects_invalid_value(self):
        """Saving an unrecognized policy value should raise ValueError."""
        with pytest.raises(ValueError):
            self.settings_manager.save_hf_access_policy("sometimes")


class TestTranscriptCleanupRules:
    """Learned-rules resolution and prompt composition."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from services.settings import (
            SettingsKey,
            compose_transcript_cleanup_prompt,
            resolve_transcript_cleanup_rules,
        )
        self.key = SettingsKey.TRANSCRIPT_CLEANUP_RULES
        self.resolve = resolve_transcript_cleanup_rules
        self.compose = compose_transcript_cleanup_prompt

    def test_missing_key_returns_empty_list(self):
        assert self.resolve({}) == []

    def test_non_list_value_returns_empty_list(self):
        assert self.resolve({self.key: "not a list"}) == []
        assert self.resolve({self.key: {"a": 1}}) == []
        assert self.resolve({self.key: None}) == []

    def test_entries_are_filtered_and_stripped(self):
        rules = self.resolve(
            {self.key: ["  Rule one  ", "", "   ", 42, None, "Rule two"]}
        )
        assert rules == ["Rule one", "Rule two"]

    def test_rules_capped_at_config_limit(self):
        rules = self.resolve(
            {self.key: [f"Rule {i}" for i in range(config.MAX_TRANSCRIPT_CLEANUP_RULES + 10)]}
        )
        assert len(rules) == config.MAX_TRANSCRIPT_CLEANUP_RULES

    def test_compose_without_rules_returns_base_unchanged(self):
        assert self.compose("Base prompt.", []) == "Base prompt."

    def test_compose_appends_numbered_rules(self):
        result = self.compose(
            "Base prompt.", ['Spell "Alex Rivera".', "Expand SCWA."]
        )
        assert result.startswith("Base prompt.\n\n")
        assert "Additional user-taught rules (always apply):" in result
        assert '1. Spell "Alex Rivera".' in result
        assert "2. Expand SCWA." in result

    def test_rules_round_trip_through_settings_file(self):
        temp_dir = tempfile.mkdtemp()
        path = os.path.join(temp_dir, "settings.json")
        try:
            manager = SettingsManager(path)
            rules = ['Always spell my name "Alex Rivera".', "Use bullet lists."]
            manager.save_setting(self.key, rules)
            assert self.resolve(manager.load_all_settings()) == rules
        finally:
            if os.path.exists(path):
                os.remove(path)
            os.rmdir(temp_dir)


class TestTranscriptBatchSettings:
    """Multi-file upload relation preset and Custom description."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from services.settings import (
            resolve_transcript_batch_custom_combine,
            resolve_transcript_batch_custom_instructions,
            resolve_transcript_batch_relation,
        )
        self.resolve_relation = resolve_transcript_batch_relation
        self.resolve_instructions = resolve_transcript_batch_custom_instructions
        self.resolve_combine = resolve_transcript_batch_custom_combine

    def test_relation_defaults_to_separate(self):
        assert self.resolve_relation({}) == "separate"
        assert config.TRANSCRIPT_BATCH_RELATION == "separate"

    def test_relation_accepts_known_presets_only(self):
        key = SettingsKey.TRANSCRIPT_BATCH_RELATION
        assert self.resolve_relation({key: "sequential"}) == "sequential"
        assert self.resolve_relation({key: "custom"}) == "custom"
        assert self.resolve_relation({key: "stitched"}) == "separate"
        assert self.resolve_relation({key: 3}) == "separate"

    def test_instructions_are_stripped_and_capped(self):
        key = SettingsKey.TRANSCRIPT_BATCH_CUSTOM_INSTRUCTIONS
        assert self.resolve_instructions({key: "  memo set  "}) == "memo set"
        assert self.resolve_instructions({key: 12}) == ""
        assert self.resolve_instructions({}) == ""
        long = "x" * (config.MAX_TRANSCRIPT_BATCH_INSTRUCTION_CHARS + 50)
        assert len(self.resolve_instructions({key: long})) == (
            config.MAX_TRANSCRIPT_BATCH_INSTRUCTION_CHARS
        )

    def test_combine_is_a_strict_bool(self):
        key = SettingsKey.TRANSCRIPT_BATCH_CUSTOM_COMBINE
        assert self.resolve_combine({key: True}) is True
        assert self.resolve_combine({key: "yes"}) is False
        assert self.resolve_combine({}) is False

    def test_values_round_trip_through_settings_file(self):
        temp_dir = tempfile.mkdtemp()
        path = os.path.join(temp_dir, "settings.json")
        try:
            manager = SettingsManager(path)
            manager.save_setting(SettingsKey.TRANSCRIPT_BATCH_RELATION, "custom")
            manager.save_setting(
                SettingsKey.TRANSCRIPT_BATCH_CUSTOM_INSTRUCTIONS, "Two halves."
            )
            manager.save_setting(SettingsKey.TRANSCRIPT_BATCH_CUSTOM_COMBINE, True)
            loaded = manager.load_all_settings()
            assert self.resolve_relation(loaded) == "custom"
            assert self.resolve_instructions(loaded) == "Two halves."
            assert self.resolve_combine(loaded) is True
        finally:
            if os.path.exists(path):
                os.remove(path)
            os.rmdir(temp_dir)


class TestMeetingSettings:
    """Meeting Mode resolvers backing the Settings dialog's Meeting tab."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from services.settings import (
            MEETING_LINUX_PREVIEW_ACK_VERSION,
            MeetingAgentCore,
            MeetingLanguage,
            MeetingServerBind,
            MeetingSpeakerIdBackend,
            SettingsKey,
            resolve_meeting_agent_core,
            resolve_meeting_audio_upload_consent,
            resolve_meeting_linux_preview_ack,
            resolve_meeting_unsupported_platform_ack,
            resolve_meeting_mode_intro_seen,
            resolve_meeting_context_folder_enabled,
            resolve_meeting_context_folder_path,
            resolve_meeting_past_recall_enabled,
            resolve_meeting_end_polish,
            resolve_meeting_end_redecode,
            resolve_meeting_end_report,
            resolve_meeting_report_brief,
            resolve_meeting_report_ribbon,
            resolve_meeting_report_signal,
            resolve_meeting_report_views,
            resolve_developer_mode,
            resolve_meeting_llm_model,
            resolve_meeting_llm_provider,
            resolve_meeting_language,
            resolve_meeting_server_bind,
            resolve_meeting_server_port,
            resolve_meeting_speaker_id_backend,
            resolve_meeting_whisper_model,
        )
        self.keys = SettingsKey
        self.agent_cores = MeetingAgentCore
        self.speaker_backends = MeetingSpeakerIdBackend
        self.languages = MeetingLanguage
        self.binds = MeetingServerBind
        self.resolve_whisper_model = resolve_meeting_whisper_model
        self.resolve_provider = resolve_meeting_llm_provider
        self.resolve_language = resolve_meeting_language
        self.resolve_llm_model = resolve_meeting_llm_model
        self.resolve_agent_core = resolve_meeting_agent_core
        self.resolve_speaker_id = resolve_meeting_speaker_id_backend
        self.resolve_audio_consent = resolve_meeting_audio_upload_consent
        self.preview_ack_version = MEETING_LINUX_PREVIEW_ACK_VERSION
        self.resolve_preview_ack = resolve_meeting_linux_preview_ack
        self.resolve_platform_ack = resolve_meeting_unsupported_platform_ack
        self.resolve_intro_seen = resolve_meeting_mode_intro_seen
        self.resolve_past_recall = resolve_meeting_past_recall_enabled
        self.resolve_context_folder = resolve_meeting_context_folder_enabled
        self.resolve_context_folder_path = resolve_meeting_context_folder_path
        self.resolve_end_redecode = resolve_meeting_end_redecode
        self.resolve_end_polish = resolve_meeting_end_polish
        self.resolve_end_report = resolve_meeting_end_report
        self.resolve_report_ribbon = resolve_meeting_report_ribbon
        self.resolve_report_brief = resolve_meeting_report_brief
        self.resolve_report_signal = resolve_meeting_report_signal
        self.resolve_report_views = resolve_meeting_report_views
        self.resolve_developer_mode = resolve_developer_mode
        self.resolve_bind = resolve_meeting_server_bind
        self.resolve_port = resolve_meeting_server_port

    def test_defaults_come_from_config(self):
        # A meeting engine of its own with nothing saved; one that follows
        # dictation takes the dictation model instead.
        settings = {self.keys.SELECTED_MODEL: "local_whisper", self.keys.MEETING_SPEECH_SEPARATE: True}
        assert self.resolve_whisper_model(settings) == (config.MEETING_ASR_MODEL or config.MEETING_WHISPER_MODEL)
        assert self.resolve_language({}) == config.MEETING_LANGUAGE
        assert self.resolve_provider({}) == "openrouter"
        assert self.resolve_llm_model({}) == config.MEETING_LLM_MODEL
        assert self.resolve_agent_core({}) == config.MEETING_AGENT_CORE
        assert config.MEETING_AGENT_CORE == self.agent_cores.PI
        assert self.resolve_speaker_id({}) == config.MEETING_SPEAKER_ID_BACKEND
        assert config.MEETING_SPEAKER_ID_BACKEND == self.speaker_backends.LOCAL
        assert not self.resolve_audio_consent({})
        assert not self.resolve_preview_ack({})
        assert not self.resolve_platform_ack({})
        assert not self.resolve_intro_seen({})
        assert not self.resolve_past_recall({})
        assert not self.resolve_context_folder({})
        assert self.resolve_context_folder_path({}) == ""
        assert self.resolve_bind({}) == config.MEETING_SERVER_BIND
        assert self.resolve_port({}) == config.MEETING_SERVER_PORT
        assert self.resolve_end_redecode({}) == config.MEETING_END_REDECODE
        assert self.resolve_end_polish({})
        assert self.resolve_end_report({})
        assert self.resolve_report_ribbon({})
        assert self.resolve_report_brief({})
        assert self.resolve_report_signal({})
        assert self.resolve_report_views({}) == ("ribbon", "brief", "signal")
        assert not self.resolve_developer_mode({})

    def test_saved_choices_round_trip(self):
        saved = {
            self.keys.MEETING_SPEECH_SEPARATE: True,
            self.keys.MEETING_WHISPER_MODEL: "small.en",
            self.keys.MEETING_LANGUAGE: "en",
            self.keys.MEETING_LLM_PROVIDER: "openai",
            self.keys.MEETING_LLM_MODEL: "  gpt-4o-mini  ",
            self.keys.MEETING_AGENT_CORE: self.agent_cores.PI,
            self.keys.MEETING_SPEAKER_ID_BACKEND: self.speaker_backends.OPENAI,
            self.keys.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: True,
            self.keys.MEETING_LINUX_PREVIEW_ACK_VERSION: self.preview_ack_version,
            self.keys.MEETING_UNSUPPORTED_PLATFORM_ACK: True,
            self.keys.MEETING_MODE_INTRO_SEEN: True,
            self.keys.MEETING_PAST_RECALL_ENABLED: True,
            self.keys.MEETING_CONTEXT_FOLDER_ENABLED: True,
            self.keys.MEETING_CONTEXT_FOLDER_PATH: "  ~/Notes  ",
            self.keys.MEETING_SERVER_BIND: self.binds.LAN,
            self.keys.MEETING_SERVER_PORT: 8099,
            self.keys.MEETING_END_REDECODE: True,
            self.keys.MEETING_END_POLISH: False,
            self.keys.MEETING_END_REPORT: False,
            self.keys.MEETING_REPORT_RIBBON: True,
            self.keys.MEETING_REPORT_BRIEF: False,
            self.keys.MEETING_REPORT_SIGNAL: False,
        }
        assert self.resolve_whisper_model(saved) == "small.en"
        assert self.resolve_language(saved) == "en"
        assert self.resolve_provider(saved) == "openai"
        assert self.resolve_llm_model(saved) == "gpt-4o-mini"
        assert self.resolve_agent_core(saved) == self.agent_cores.PI
        assert self.resolve_speaker_id(saved) == self.speaker_backends.OPENAI
        assert self.resolve_speaker_id(
            {self.keys.MEETING_SPEAKER_ID_BACKEND: self.speaker_backends.OFF}
        ) == self.speaker_backends.OFF
        assert self.resolve_audio_consent(saved)
        assert self.resolve_preview_ack(saved)
        assert self.resolve_platform_ack(saved)
        assert self.resolve_intro_seen(saved)
        assert self.resolve_past_recall(saved)
        assert self.resolve_context_folder(saved)
        assert self.resolve_context_folder_path(saved) == os.path.normpath(os.path.expanduser("~/Notes"))
        assert self.resolve_bind(saved) == self.binds.LAN
        assert self.resolve_port(saved) == 8099
        assert self.resolve_end_redecode(saved)
        assert not self.resolve_end_polish(saved)
        assert not self.resolve_end_report(saved)
        assert self.resolve_report_ribbon(saved)
        assert not self.resolve_report_brief(saved)
        assert not self.resolve_report_signal(saved)
        assert self.resolve_report_views(saved) == ("ribbon",)
        assert self.resolve_report_views({
                self.keys.MEETING_REPORT_RIBBON: False,
                self.keys.MEETING_REPORT_BRIEF: False,
                self.keys.MEETING_REPORT_SIGNAL: False,
            }) == ("ribbon",)
        assert self.resolve_report_views({
                self.keys.MEETING_REPORT_RIBBON: "yes",
            }) == ("ribbon", "brief", "signal")
        assert self.resolve_developer_mode(
            {self.keys.DEVELOPER_MODE: True}
        )
        assert not self.resolve_developer_mode(
            {self.keys.DEVELOPER_MODE: "yes"}
        )

    def test_retired_direct_agent_resolves_to_pi(self):
        saved = {self.keys.MEETING_AGENT_CORE: "direct"}
        assert self.resolve_agent_core(saved) == self.agent_cores.PI
        assert "direct" not in self.agent_cores.ALL
        assert saved[self.keys.MEETING_AGENT_CORE] == "direct"

    def test_unknown_values_fall_back_to_defaults(self):
        saved = {
            self.keys.MEETING_WHISPER_MODEL: "not-a-model",
            self.keys.MEETING_LANGUAGE: "klingon",
            self.keys.MEETING_LLM_PROVIDER: "not-a-provider",
            self.keys.MEETING_LLM_MODEL: "   ",
            self.keys.MEETING_AGENT_CORE: "not-a-core",
            self.keys.MEETING_SPEAKER_ID_BACKEND: "not-a-backend",
            self.keys.MEETING_SERVER_BIND: "everywhere",
        }
        assert self.resolve_whisper_model(saved) == self.resolve_whisper_model({})
        assert self.resolve_language(saved) == config.MEETING_LANGUAGE
        assert self.resolve_provider(saved) == "openrouter"
        assert self.resolve_llm_model(saved) == config.MEETING_LLM_MODEL
        assert self.resolve_agent_core(saved) == config.MEETING_AGENT_CORE
        assert self.resolve_speaker_id(saved) == config.MEETING_SPEAKER_ID_BACKEND
        assert self.resolve_bind(saved) == config.MEETING_SERVER_BIND
        assert not self.resolve_context_folder(
            {self.keys.MEETING_CONTEXT_FOLDER_ENABLED: "yes"}
        )
        assert not self.resolve_platform_ack(
            {self.keys.MEETING_UNSUPPORTED_PLATFORM_ACK: "yes"}
        )
        for value in (True, "1", 0, self.preview_ack_version + 1):
            assert not self.resolve_preview_ack(
                {self.keys.MEETING_LINUX_PREVIEW_ACK_VERSION: value}
            )
        assert not self.resolve_intro_seen(
            {self.keys.MEETING_MODE_INTRO_SEEN: "yes"}
        )
        assert self.resolve_context_folder_path(
                {self.keys.MEETING_CONTEXT_FOLDER_PATH: 12}
            ) == ""

    def test_port_is_clamped_and_tolerates_junk(self):
        assert self.resolve_port({self.keys.MEETING_SERVER_PORT: -5}) == 0
        assert self.resolve_port({self.keys.MEETING_SERVER_PORT: 99999}) == 65535
        assert self.resolve_port({self.keys.MEETING_SERVER_PORT: "nope"}) == config.MEETING_SERVER_PORT

    def test_custom_profile_id_is_accepted(self):
        from services.settings import resolve_transcript_cleanup_provider

        settings = {
            self.keys.TEXT_LLM_PROFILES: [
                {
                    "id": "custom_abcd1234",
                    "name": "LM Studio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "api_key_env": "",
                }
            ],
            self.keys.MEETING_LLM_PROVIDER: "custom_abcd1234",
            self.keys.MEETING_LLM_MODEL: "local-qwen",
            self.keys.TRANSCRIPT_CLEANUP_PROVIDER: "custom_abcd1234",
            self.keys.TRANSCRIPT_CLEANUP_MODEL: "local-qwen",
        }
        assert self.resolve_provider(settings) == "custom_abcd1234"
        assert resolve_transcript_cleanup_provider(settings) == "custom_abcd1234"

    def test_unknown_custom_profile_falls_back(self):
        from services.settings import resolve_transcript_cleanup_provider

        settings = {
            self.keys.MEETING_LLM_PROVIDER: "custom_missing",
            self.keys.TRANSCRIPT_CLEANUP_PROVIDER: "custom_missing",
        }
        assert self.resolve_provider(settings) == "openrouter"
        assert resolve_transcript_cleanup_provider(settings) == config.TRANSCRIPT_CLEANUP_PROVIDER

    def test_text_llm_assignment_is_a_pair(self):
        """Last chosen is kept only when the provider is still known."""
        from services.settings import (
            resolve_meeting_llm_model,
            resolve_meeting_llm_provider,
            resolve_transcript_cleanup_model,
            resolve_transcript_cleanup_provider,
        )

        leftover = {
            self.keys.TRANSCRIPT_CLEANUP_PROVIDER: "custom_abcd1234",
            self.keys.TRANSCRIPT_CLEANUP_MODEL: "other-local",
            self.keys.MEETING_LLM_PROVIDER: "custom_abcd1234",
            self.keys.MEETING_LLM_MODEL: "other-local",
        }
        assert resolve_transcript_cleanup_provider(leftover) == "openrouter"
        assert resolve_transcript_cleanup_model(leftover) == "openrouter/free"
        assert resolve_meeting_llm_provider(leftover) == "openrouter"
        assert resolve_meeting_llm_model(leftover) == "openrouter/free"

        custom = {
            self.keys.TEXT_LLM_PROFILES: [
                {
                    "id": "custom_abcd1234",
                    "name": "LM Studio",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "api_key_env": "",
                }
            ],
            self.keys.TRANSCRIPT_CLEANUP_PROVIDER: "custom_abcd1234",
            self.keys.TRANSCRIPT_CLEANUP_MODEL: "local-qwen",
            self.keys.MEETING_LLM_PROVIDER: "custom_abcd1234",
            self.keys.MEETING_LLM_MODEL: "local-qwen",
        }
        assert resolve_transcript_cleanup_provider(custom) == "custom_abcd1234"
        assert resolve_transcript_cleanup_model(custom) == "local-qwen"
        assert resolve_meeting_llm_provider(custom) == "custom_abcd1234"
        assert resolve_meeting_llm_model(custom) == "local-qwen"

        openai = {
            self.keys.TRANSCRIPT_CLEANUP_PROVIDER: "openai",
            self.keys.TRANSCRIPT_CLEANUP_MODEL: "gpt-4o-mini",
            self.keys.MEETING_LLM_PROVIDER: "openai",
            self.keys.MEETING_LLM_MODEL: "gpt-4o-mini",
        }
        assert resolve_transcript_cleanup_provider(openai) == "openai"
        assert resolve_transcript_cleanup_model(openai) == "gpt-6-luna"
        assert resolve_meeting_llm_provider(openai) == "openai"
        assert resolve_meeting_llm_model(openai) == "gpt-4o-mini"


class TestRecordingTriggerMode:
    """Resolver for the record hotkey activation mode."""

    def test_missing_key_falls_back_to_config_default(self):
        assert config.RECORDING_TRIGGER_MODE == "toggle"
        assert resolve_recording_trigger_mode({}) == RecordingTriggerMode.TOGGLE

    def test_saved_mode_round_trips(self):
        settings = {
            SettingsKey.RECORDING_TRIGGER_MODE: RecordingTriggerMode.PUSH_HOLD
        }
        assert (
            resolve_recording_trigger_mode(settings)
            == RecordingTriggerMode.PUSH_HOLD
        )

    def test_invalid_value_falls_back_to_config_default(self):
        settings = {SettingsKey.RECORDING_TRIGGER_MODE: "pressy"}
        assert resolve_recording_trigger_mode(settings) == "toggle"


class TestUiFontScale:
    def test_missing_key_falls_back_to_default(self):
        assert config.UI_FONT_SCALE == UiFontScale.DEFAULT
        assert resolve_ui_font_scale({}) == UiFontScale.DEFAULT

    def test_saved_percent_round_trips(self):
        settings = {SettingsKey.UI_FONT_SCALE: UiFontScale.LARGE}
        assert resolve_ui_font_scale(settings) == UiFontScale.LARGE

    def test_invalid_value_falls_back_to_default(self):
        assert resolve_ui_font_scale({SettingsKey.UI_FONT_SCALE: 150}) == 100
        assert resolve_ui_font_scale({SettingsKey.UI_FONT_SCALE: "large"}) == 100


class TestUpdatePreferences:
    """Resolvers for automatic update check / notify preferences."""

    def test_defaults_are_on(self):
        assert config.UPDATE_CHECK_ENABLED is True
        assert config.UPDATE_NOTIFY_ENABLED is True
        assert resolve_update_check_enabled({})
        assert resolve_update_notify_enabled({})

    def test_saved_false_round_trips(self):
        saved = {
            SettingsKey.UPDATE_CHECK_ENABLED: False,
            SettingsKey.UPDATE_NOTIFY_ENABLED: False,
        }
        assert not resolve_update_check_enabled(saved)
        assert not resolve_update_notify_enabled(saved)

    def test_notify_off_with_check_on(self):
        saved = {
            SettingsKey.UPDATE_CHECK_ENABLED: True,
            SettingsKey.UPDATE_NOTIFY_ENABLED: False,
        }
        assert resolve_update_check_enabled(saved)
        assert not resolve_update_notify_enabled(saved)

    def test_non_bool_falls_back_to_default(self):
        saved = {
            SettingsKey.UPDATE_CHECK_ENABLED: "yes",
            SettingsKey.UPDATE_NOTIFY_ENABLED: 0,
        }
        assert resolve_update_check_enabled(saved)
        assert resolve_update_notify_enabled(saved)


def test_config_version_tracks_version_module():
    from _version import __version__

    assert config.VERSION == __version__



@pytest.mark.parametrize("legacy, expected", [
    ("api_whisper", "whisper-1"),
    ("api_gpt4o", "gpt-4o-transcribe"),
    ("api_gpt4o_mini", "gpt-4o-mini-transcribe"),
])
def test_api_backend_migration_preserves_model(tmp_path, legacy, expected):
    manager = SettingsManager(str(tmp_path / "settings.json"))
    manager.save_all_settings({SettingsKey.SELECTED_MODEL: legacy, "unrelated": True})
    assert manager.load_model_selection() == "api"
    settings = manager.load_all_settings()
    assert settings[SettingsKey.API_TRANSCRIPTION_MODEL] == expected
    assert settings[SettingsKey.SELECTED_MODEL] == "api"
    assert settings["unrelated"] is True
    restarted = SettingsManager(manager.settings_file)
    assert restarted.load_model_selection() == "api"
    restarted.save_model_selection("local_whisper")
    restarted.save_model_selection("api")
    assert restarted.get(SettingsKey.API_TRANSCRIPTION_MODEL) == expected


def test_api_model_resolution_defaults_and_preserves_explicit_choice(tmp_path):
    from services.settings import resolve_api_transcription_model

    assert resolve_api_transcription_model({}) == "gpt-transcribe"
    assert resolve_api_transcription_model({SettingsKey.API_TRANSCRIPTION_MODEL: []}) == "gpt-transcribe"
    manager = SettingsManager(str(tmp_path / "settings.json"))
    manager.save_all_settings({
        SettingsKey.SELECTED_MODEL: "api_whisper",
        SettingsKey.API_TRANSCRIPTION_MODEL: "gpt-4o-mini-transcribe",
    })
    assert manager.load_model_selection() == "api"
    assert manager.get(SettingsKey.API_TRANSCRIPTION_MODEL) == "gpt-4o-mini-transcribe"


def test_model_selection_falls_back_to_platform_default(tmp_path):
    manager = SettingsManager(str(tmp_path / "settings.json"))
    assert manager.load_model_selection() == config.DEFAULT_BACKEND
    manager.save_all_settings({SettingsKey.SELECTED_MODEL: "not-a-backend"})
    assert manager.load_model_selection() == config.DEFAULT_BACKEND
    manager.save_model_selection("local_whisper")
    assert manager.load_model_selection() == "local_whisper"


@pytest.fixture
def linux_parakeet_default(monkeypatch):
    """A Linux x86_64 host, whatever this test runs on."""

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(config, "DEFAULT_BACKEND", "parakeet")
    patch_setting_defaults(monkeypatch, {SettingsKey.SELECTED_MODEL: "parakeet"})


def test_a_new_install_keeps_the_default_it_started_with(tmp_path, linux_parakeet_default):
    from services.settings import keep_unchosen_engine

    manager = SettingsManager(str(tmp_path / "openwhisper_settings.json"))
    assert manager.is_new_install()
    assert keep_unchosen_engine(manager)
    assert manager.get(SettingsKey.SELECTED_MODEL) == "parakeet"
    assert not keep_unchosen_engine(manager)


def test_an_existing_linux_install_keeps_local_whisper(tmp_path, linux_parakeet_default):
    from services.settings import keep_unchosen_engine

    path = tmp_path / "openwhisper_settings.json"
    path.write_text(json.dumps({"ui_theme": "dark"}), encoding="utf-8")
    manager = SettingsManager(str(path))

    assert manager.load_model_selection() == "parakeet"
    assert keep_unchosen_engine(manager)
    assert manager.load_model_selection() == "local_whisper"
    assert manager.get("ui_theme") == "dark"
    assert not keep_unchosen_engine(manager)


@pytest.mark.parametrize("saved", ["parakeet", "local_whisper", "api"])
def test_a_chosen_engine_is_never_replaced(tmp_path, linux_parakeet_default, saved):
    from services.settings import keep_unchosen_engine

    path = tmp_path / "openwhisper_settings.json"
    path.write_text(json.dumps({SettingsKey.SELECTED_MODEL: saved}), encoding="utf-8")
    manager = SettingsManager(str(path))
    stamp = path.stat().st_mtime_ns

    assert not keep_unchosen_engine(manager)
    assert manager.load_model_selection() == saved
    assert path.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("host,default", [
    ("win32", "parakeet"), ("darwin", "parakeet_mlx"), ("linux", "local_whisper"),
])
def test_existing_installs_elsewhere_still_follow_the_default(tmp_path, monkeypatch, host, default):
    from services.settings import keep_unchosen_engine

    monkeypatch.setattr(sys, "platform", host)
    monkeypatch.setattr(config, "DEFAULT_BACKEND", default)
    path = tmp_path / "openwhisper_settings.json"
    path.write_text("{}", encoding="utf-8")
    manager = SettingsManager(str(path))

    assert not keep_unchosen_engine(manager)
    assert SettingsKey.SELECTED_MODEL not in manager.load_all_settings()


def test_keeping_the_engine_tolerates_stand_in_managers():
    from services.settings import keep_unchosen_engine

    assert not keep_unchosen_engine(object())


@pytest.mark.parametrize("host,kept", [
    ("win32", "parakeet"),
    ("linux", "local_whisper"),
])
def test_existing_install_keeps_prior_default_when_parakeet_unified_becomes_default(
    tmp_path, monkeypatch, host, kept,
):
    from services.settings import keep_unchosen_engine

    monkeypatch.setattr(sys, "platform", host)
    monkeypatch.setattr(config, "DEFAULT_BACKEND", "parakeet_unified")
    path = tmp_path / "openwhisper_settings.json"
    path.write_text(json.dumps({"ui_theme": "dark"}), encoding="utf-8")
    manager = SettingsManager(str(path))

    assert keep_unchosen_engine(manager)
    assert manager.load_model_selection() == kept
    assert manager.get("ui_theme") == "dark"
    assert not keep_unchosen_engine(manager)


def test_default_backend_prefers_the_supported_platform_runtime():
    from config import parakeet_default_supported, parakeet_mlx_supported

    assert parakeet_default_supported("win32", "AMD64")
    assert parakeet_default_supported("win32", "x86_64")
    assert not parakeet_default_supported("win32", "ARM64")
    assert parakeet_default_supported("linux", "x86_64")
    assert parakeet_default_supported("linux", "AMD64")
    assert not parakeet_default_supported("linux", "aarch64")
    assert not parakeet_default_supported("darwin", "arm64")
    assert not parakeet_default_supported("darwin", "x86_64")
    expected = ("parakeet_mlx" if parakeet_mlx_supported() else
                "parakeet_unified" if parakeet_default_supported() else "local_whisper")
    assert config.DEFAULT_BACKEND == expected
    assert config.DEFAULT_BACKEND in config.MODEL_VALUE_MAP.values()


def _platform_machine_must_not_run():
    # On Windows it queries WMI, which killed startup with 0xC000070A.
    raise AssertionError("platform.machine() was called")


def test_platform_helpers_skip_the_architecture_query_off_their_platform(monkeypatch):
    from config import parakeet_default_supported, parakeet_mlx_supported

    monkeypatch.setattr("config.platform.machine", _platform_machine_must_not_run)
    assert not parakeet_mlx_supported(platform_name="win32")
    assert not parakeet_mlx_supported(platform_name="linux")
    assert not parakeet_default_supported(platform_name="darwin")


@pytest.mark.parametrize("native,supported", [("AMD64", True), ("ARM64", False)])
def test_windows_architecture_comes_from_the_kernel_not_wmi(monkeypatch, native, supported):
    from config import host_machine, parakeet_default_supported
    from services.update.components import PLATFORM_WIN_AMD64, current_platform_tag

    monkeypatch.setattr("config.sys.platform", "win32")
    monkeypatch.setattr("config.platform.machine", _platform_machine_must_not_run)
    monkeypatch.setattr("config._windows_native_machine", lambda: native)
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")  # emulated x64 on ARM64 says this
    assert host_machine() == native
    assert parakeet_default_supported() is supported
    assert (current_platform_tag() == PLATFORM_WIN_AMD64) is supported


@pytest.mark.parametrize("wow64,arch,expected", [
    ("AMD64", "x86", "AMD64"),
    (None, "ARM64", "ARM64"),
    (None, None, ""),
])
def test_windows_architecture_falls_back_to_cpython_environment(monkeypatch, wow64, arch, expected):
    from config import host_machine

    monkeypatch.setattr("config.sys.platform", "win32")
    monkeypatch.setattr("config.platform.machine", _platform_machine_must_not_run)
    monkeypatch.setattr("config._windows_native_machine", lambda: None)
    for name, value in (("PROCESSOR_ARCHITEW6432", wow64), ("PROCESSOR_ARCHITECTURE", arch)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert host_machine() == expected


@pytest.mark.skipif(sys.platform != "win32", reason="asks the Windows kernel")
def test_windows_kernel_reports_a_known_architecture():
    from config import _windows_native_machine

    assert _windows_native_machine() in {"AMD64", "ARM64", "x86"}


@pytest.mark.parametrize("host,arch,release,backend,meeting_model", [
    ("darwin", "arm64", "14.0", "parakeet_mlx", "parakeet-v3-mlx"),
    ("darwin", "aarch64", "26.0.1", "parakeet_mlx", "parakeet-v3-mlx"),
    ("darwin", "arm64", "13.6", "local_whisper", ""),
    ("darwin", "arm64", "", "local_whisper", ""),
    ("darwin", "arm64", "unknown", "local_whisper", ""),
    ("darwin", "x86_64", "14.0", "local_whisper", ""),
    ("win32", "AMD64", "", "parakeet_unified", ""),
    ("win32", "ARM64", "", "local_whisper", ""),
    ("linux", "aarch64", "14.0", "local_whisper", ""),
    ("linux", "x86_64", "", "parakeet_unified", ""),
])
def test_speech_defaults_follow_mlx_hardware_and_os_support(
    monkeypatch, host, arch, release, backend, meeting_model,
):
    from config import AppConfig, parakeet_mlx_supported

    monkeypatch.setattr("config.sys.platform", host)
    monkeypatch.setattr("config.host_machine", lambda: arch)
    monkeypatch.setattr("config.platform.mac_ver", lambda: (release, (), arch))
    defaults = AppConfig()
    assert parakeet_mlx_supported() == (backend == "parakeet_mlx")
    assert defaults.DEFAULT_BACKEND == backend
    assert defaults.MEETING_ASR_MODEL == meeting_model


def test_mlx_meeting_default_preserves_explicit_selections(monkeypatch):
    from services.settings import own_meeting_speech, resolve_meeting_whisper_model

    patch_setting_defaults(monkeypatch, {
        SettingsKey.SELECTED_MODEL: "parakeet_mlx",
        SettingsKey.MEETING_ASR_MODEL: "parakeet-v3-mlx",
    })

    def own(settings):
        return own_meeting_speech(settings).model

    assert resolve_meeting_whisper_model({}) == "parakeet-v3-mlx"
    assert own({}) == "parakeet-v3-mlx"
    assert own({SettingsKey.MEETING_WHISPER_MODEL: "auto"}) == "auto"
    assert own({SettingsKey.MEETING_WHISPER_MODEL: "tiny"}) == "tiny"
    assert own({SettingsKey.MEETING_ASR_MODEL: "parakeet-v3"}) == "parakeet-v3"


def test_a_separate_meeting_engine_with_no_model_saved_takes_dictation_parakeet(monkeypatch):
    from services import settings as module

    monkeypatch.setattr("config.parakeet_default_supported", lambda: True)
    patch_setting_defaults(monkeypatch, {SettingsKey.SELECTED_MODEL: "parakeet"})

    def resolve(settings):
        return module.own_meeting_speech(settings).model

    assert resolve({}) == "parakeet-v3"
    choices = {SettingsKey.LOCAL_ASR_MODELS: {"parakeet": "orukeet-v0.1"}}
    assert resolve(choices) == "orukeet-v0.1"
    assert resolve({**choices, SettingsKey.MEETING_WHISPER_MODEL: "auto"}) == "auto"
    assert resolve({**choices, SettingsKey.MEETING_ASR_MODEL: "nemotron-3.5"}) == "nemotron-3.5"
    assert resolve({**choices, SettingsKey.SELECTED_MODEL: "parakeet_unified"}) != "parakeet-unified-en"


_UNREADABLE_SETTINGS = {
    "not json": (b"{not-json", json.JSONDecodeError),
    "not utf-8": (b'{"a": "\xff\xfe"}', UnicodeDecodeError),
    "not an object": (b"[1, 2]", ValueError),
    "nested too deeply": (b"[" * 200_000 + b"]" * 200_000, RecursionError),
}


@pytest.mark.parametrize("content,error", _UNREADABLE_SETTINGS.values(),
                         ids=list(_UNREADABLE_SETTINGS))
def test_unreadable_settings_load_as_empty_and_block_writes(tmp_path, caplog, content, error):
    """A bad file is an empty mapping to readers and stops read-modify-write saves."""
    path = tmp_path / "settings.json"
    path.write_bytes(content)
    manager = SettingsManager(str(path))

    with caplog.at_level("WARNING", logger="services.settings"):
        assert manager.load_all_settings() == {}
    assert "Failed to load all settings" in caplog.text

    with pytest.raises(error):
        manager.save_setting("new", "value")
    assert path.read_bytes() == content


def test_settings_path_that_cannot_be_read_loads_as_empty(tmp_path):
    """An OSError on open (here, a directory in the file's place) never reaches a reader."""
    path = tmp_path / "settings.json"
    path.mkdir()
    manager = SettingsManager(str(path))

    assert manager.load_all_settings() == {}
    with pytest.raises(OSError):
        manager.update_settings({"new": "value"})
