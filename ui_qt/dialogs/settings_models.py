"""Model assignments hosted by the Settings window.

Builds the model pages Settings shows under Dictation, Meeting Mode, and
Models & storage (Voice model, Voice & speakers, Runtime), plus the two chat
model sections the AI cleanup and Meeting intelligence pages embed, so every
model choice sits on the page for the feature it powers. Every choice persists
on change.

The host owns the window, the rail, and navigation. This object only reports
each model destination's current value through ``rail.set_value`` and emits
``assignments_changed`` so the host can refresh values that combine a model
with its own settings (AI cleanup, the Overview).
"""
import itertools
import logging
import sys
import threading
from typing import Callable, Dict, Optional

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from config import config, is_frozen
from services.update.components import (
    component_coordinator,
    current_platform_tag,
    meeting_agent_needs_update,
    meeting_agent_payload_dir,
    speaker_model_download_blocked,
    speaker_model_error,
    speaker_model_path,
)
from services.ai import installed_agents
from services.speech import openai_retirement
from services.remote_asr import invite as remote_invite
from services.speech.hf_access import (
    CachedModelInfo,
    custom_model_cache_info,
    peek_cached_models,
    resolve_model_repo,
    scan_cached_models,
)
from services.ai.installed_agents import AGENT_SPECS
from services.speech.whisper_sources import custom_models
from ui_qt.dialogs.custom_whisper_dialog import add_custom_models
from services.settings import (
    MeetingAgentCore,
    MeetingLanguage,
    MeetingSpeakerIdBackend,
    SettingsKey,
    TranscriptCleanupProvider,
    default_transcript_cleanup_model,
    resolve_meeting_agent_core,
    resolve_meeting_agent_model,
    resolve_meeting_agent_models,
    resolve_meeting_backup_agent,
    resolve_meeting_audio_upload_consent,
    resolve_meeting_language,
    resolve_meeting_llm_model,
    resolve_meeting_llm_provider,
    resolve_meeting_speaker_id_backend,
    meeting_model_label,
    own_meeting_speech,
    resolve_meeting_speech,
    resolve_meeting_final_thinking,
    resolve_meeting_live_thinking,
    resolve_transcript_cleanup_model,
    resolve_transcript_cleanup_provider,
    resolve_transcript_cleanup_reasoning,
    settings_manager,
)
from services.ai.text_llm import (
    LOCAL_SERVER_DEFAULT_URLS,
    LOCAL_SERVER_PROFILE_IDS,
    get_profile,
    list_profiles,
    profile_display_name,
    remove_custom_profile,
    save_local_server,
    upsert_custom_profile,
)
from ui_qt.dialogs.settings_destinations import (
    CLEANUP,
    MEETING_INTELLIGENCE,
    MEETING_VOICE,
    RUNTIME,
    VOICE_MODEL,
)
from ui_qt.dialogs.settings_metadata import MODEL_CONTROL_DESTINATIONS
from ui_qt.dialogs.settings_fields import (
    group_title,
    settings_caption,
    settings_field,
)
from ui_qt.utils.engine_selection import engine_selection_relay
from ui_qt.utils.icons import design_icon as _design_icon
from ui_qt.widgets import Button, ElidingComboBox, InfoTile
from ui_qt.widgets.button_row import ButtonRow
from ui_qt.widgets.buttons import neutral_button
from ui_qt.widgets.engine_field import DEVICE_LABELS, set_device_choices
from ui_qt.widgets.agent_picker import BUILTIN, AgentPicker
from ui_qt.widgets.local_model_picker import LocalModelPicker
from ui_qt.widgets.nav_rail import NavRail
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.text_model_picker import TextModelPicker
from ui_qt.widgets.wrapped_label import WrappedLabel
from ui_qt.widgets.speech_backend_picker import (
    backend_display_name,
    backend_picker_tooltip,
    ensure_backend_item,
    populate_backend_combo,
)

logger = logging.getLogger(__name__)

_MEETING_SDK_DESCRIPTION = (
    "Pi or OpenCode SDK runs live cards, the note taker, polish, summaries, "
    "and the final report with this endpoint and your API key."
)

_MEETING_EXTERNAL_MCP_DESCRIPTION = (
    "An external agent connected over MCP runs live cards, the note taker, "
    "transcript cleanup, custom reports, and post-meeting finalization."
)

_CLEANUP_ENDPOINT_DESCRIPTION = (
    "The provider and model that rewrite each dictation. Cleanup "
    "profiles use it too. The provider's key lives under API keys."
)

def _fill_thinking_combo(combo, offered, saved: str):
    """List ``offered`` levels and select ``saved``, or the nearest offered.

    With nothing offered the combo shows the provider default, disabled.
    Returns the level shown. Filling never saves.
    """
    from services.ai.thinking_levels import LABELS, nearest

    shown = nearest(saved, tuple(offered))
    blocker = combo.blockSignals(True)
    combo.clear()
    if offered:
        for level in offered:
            combo.addItem(LABELS[level], level)
        combo.setCurrentIndex(combo.findData(shown))
    else:
        combo.addItem("Provider default", None)
    combo.setEnabled(bool(offered))
    combo.blockSignals(blocker)
    return shown


_ENGINE_CAPTIONS = {
    "local_whisper": "Local faster-whisper on this computer.",
    "api": (
        "OpenAI, Groq, Google Gemini, AssemblyAI, Cohere, or an OpenAI-compatible speech server you run. Hosted "
        "services need an API key in Settings → App → API keys."
    ),
    "remote": (
        "Another computer's engine, over your network. Pair with it in "
        "Settings → Remote engine."
    ),
}

#: Downloads filter value for the Whisper family.
WHISPER_FILTER = "local_whisper"


def _display_name_for_backend(model_value: str) -> str:
    return backend_display_name(model_value)


_MEETING_NOTES_MODES = ("none", "builtin", "installed")


def agent_core_label(core: str) -> str:
    """Short display name for a ``MeetingAgentCore`` value."""
    if core == remote_invite.REMOTE_HOST_PROVIDER:
        return "Paired host"
    if core in (MeetingAgentCore.PI, MeetingAgentCore.DIRECT):
        return "Pi (sidecar)"
    if core == MeetingAgentCore.OPENCODE:
        return "OpenCode SDK"
    if core == MeetingAgentCore.NONE:
        return "Off (Pulses & MCP)"
    if core == MeetingAgentCore.EXTERNAL_MCP:
        return "External MCP agent"
    if core in installed_agents.AGENT_SPECS:
        return installed_agents.AGENT_SPECS[core].name
    return "Unknown agent"


def _opencode_in_downloads() -> bool:
    """Whether Downloads offers the packaged OpenCode component."""
    from services.update.components import ComponentId, component_is_published
    return component_is_published(ComponentId.MEETING_AGENT_OPENCODE)


def speaker_id_label(backend: str) -> str:
    """Short display name for a ``MeetingSpeakerIdBackend`` value."""
    if backend == remote_invite.REMOTE_HOST_PROVIDER:
        return "Paired host speaker labels"
    if backend == MeetingSpeakerIdBackend.OFF:
        return "Me / Others labels"
    if backend == MeetingSpeakerIdBackend.OPENAI:
        return "OpenAI speaker labels"
    return "On-device speaker labels"


def meeting_language_label(code: str) -> str:
    return next(
        (label for value, label in MeetingLanguage.CHOICES if value == code), code
    )


class _WorkerRelay(QObject):
    """Brings worker results to the Qt thread for whichever Settings exist then.

    It lives for the session, so a worker thread never emits on Settings:
    emitting on it raced Settings closing, which can crash the process. Qt
    drops a deleted receiver's connection, and each result carries the token
    of the request it answers, so it reaches only the Settings that asked.
    """

    text_models_loaded = pyqtSignal(str, str, list, str, object)
    cache_scan_finished = pyqtSignal(int, object)
    engine_runtime_checked = pyqtSignal(object, str, int)
    meeting_remote_checked = pyqtSignal(int, str)
    local_servers_detected = pyqtSignal(int, object)
    speaker_model_downloaded = pyqtSignal(int)


_relay: Optional[_WorkerRelay] = None
#: Request tokens, unique across Settings windows because they share the relay.
_tokens = itertools.count(1)


def _worker_relay() -> _WorkerRelay:
    global _relay
    if _relay is None:
        _relay = _WorkerRelay()
    return _relay


def _check_engine_runtime(key: tuple[str, str], token: int, checked) -> None:
    """Report through ``checked`` whether ``key``'s runtime is installed."""
    # Auto detection can import CTranslate2/PyTorch. Keep it off the Qt
    # thread even when the user only opens Overview or General.
    try:
        from services.update.components import is_installed
        from services.local_asr.catalog import resolve_runtime

        component, _device = resolve_runtime(*key)
        name = component_coordinator.describe(component).display_name
        state = "installed" if is_installed(component) else "not installed"
        label = f" · {name} {state}."
    except Exception:
        logger.debug("Engine runtime lookup failed", exc_info=True)
        label = ". Open Downloads to check its runtime."
    checked.emit(key, label, token)


class ModelAssignments(QObject):
    """Every model assignment, built as pages and sections for Settings.

    Args:
        host: Parent for the confirmation and endpoint dialogs this opens.
        rail: The host's rail; model destinations report their value here.
        message_label: Where status and error messages are shown.
        get_loaded_model: Provider returning the model name currently loaded
            by the engine (or None). Used to resolve what "auto" means.
        background_cache_scan: Scan the model cache on a worker thread. Tests
            pass False to scan synchronously through a patched scanner.
    """

    #: The model page needs Downloads, filtered to one backend ("" for all).
    downloads_requested = pyqtSignal(str)
    #: A model assignment or its rail value changed.
    assignments_changed = pyqtSignal()

    COMPUTE_CHOICES = ("auto", "float16", "float32", "int8")

    #: Assigned by UIController.
    on_set_active_requested: Optional[Callable[[str], None]] = None
    on_backend_changed: Optional[Callable[[str], None]] = None
    on_runtime_settings_changed: Optional[Callable[[], None]] = None
    on_meeting_quick_record_changed: Optional[Callable[[], None]] = None

    def __init__(
        self,
        host: QWidget,
        rail: NavRail,
        message_label: QLabel,
        get_loaded_model: Optional[Callable[[], Optional[str]]] = None,
        background_cache_scan: bool = True,
    ):
        super().__init__(host)
        self._host = host
        self.rail = rail
        self.message_label = message_label
        self._get_loaded_model = get_loaded_model
        self._background_cache_scan = bool(background_cache_scan)
        self._cache_scan_generation = 0
        self._meeting_remote_token = 0
        self._local_servers_token = 0
        #: Token of the speaker-model download under way, or 0.
        self._speaker_download_token = 0
        #: Engine runtime checks under way, each with its request's token.
        self._engine_runtime_pending: Dict[tuple[str, str], int] = {}
        self._engine_runtime_labels: Dict[tuple[str, str], str] = {}
        self._engine_inventory_label_key: Optional[tuple[str, str]] = None
        self._engine_inventory_prefix = ""
        self._cached: Dict[str, CachedModelInfo] = {}
        self._text_models_cache: Dict[tuple, list] = {}
        self._catalog_tokens = {}
        self._text_models_loading = set()
        self._active_text_provider = TranscriptCleanupProvider.OPENAI
        self._active_text_model = default_transcript_cleanup_model(
            self._active_text_provider
        )
        self._active_meeting_provider = TranscriptCleanupProvider.OPENROUTER
        self._active_meeting_llm_model = config.MEETING_LLM_MODEL
        self._pi_payload_available = meeting_agent_payload_dir() is not None
        self._opencode_payload_available = meeting_agent_payload_dir("opencode") is not None
        self._built = set()
        relay = _worker_relay()
        relay.text_models_loaded.connect(self._on_text_models_loaded)
        relay.cache_scan_finished.connect(self._on_cache_scan_finished)
        relay.engine_runtime_checked.connect(self._on_engine_runtime_checked)
        relay.meeting_remote_checked.connect(self._on_meeting_remote_checked)
        relay.local_servers_detected.connect(self._on_local_servers_detected)
        relay.speaker_model_downloaded.connect(self._on_speaker_model_downloaded)
        engine_selection_relay().changed.connect(self._on_engine_selection_saved)

    def _on_engine_selection_saved(self) -> None:
        """The engine was saved, here or from the main window: show it."""
        self._load_engine_and_runtime()
        self._refresh_cached_model_state(self._cached)

    def __getattr__(self, name):
        destination = MODEL_CONTROL_DESTINATIONS.get(name)
        host = self.__dict__.get("_host")
        if destination and host is not None and hasattr(host, "ensure_page"):
            host.ensure_page(destination)
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(name)

    def _engine_value(self):
        if VOICE_MODEL in self._built:
            return self.engine_combo.currentData() or "local_whisper"
        return SettingsKey.SELECTED_MODEL.read(self._settings_snapshot())

    def _meeting_speech(self):
        """The meeting's engine as the page shows it once built, else as saved."""
        settings = dict(self._settings_snapshot())
        if MEETING_VOICE in self._built:
            settings[SettingsKey.MEETING_SPEECH_SEPARATE] = bool(
                self.meeting_engine_combo.currentData())
            settings[SettingsKey.MEETING_ASR_SOURCE] = self.meeting_source_combo.currentData()
        return resolve_meeting_speech(settings)

    def _meeting_source(self):
        return self._meeting_speech().source

    # ---- construction helpers ----

    _field = staticmethod(settings_field)
    _group_title = staticmethod(group_title)
    _caption = staticmethod(settings_caption)

    @staticmethod
    def _card(layout: QVBoxLayout) -> QVBoxLayout:
        """Add a resting settings card and return its content layout."""
        card = QFrame()
        card.setObjectName("settingsTile")
        card.setProperty("kind", "field")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(16, 14, 16, 14)
        inner.setSpacing(10)
        layout.addWidget(card)
        return inner

    def _footnote(self, text: str) -> QWidget:
        card = QFrame()
        card.setObjectName("textModelFootnoteCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(14, 9, 14, 9)
        layout.setSpacing(12)
        icon = QLabel()
        icon.setObjectName("textModelFootnoteIcon")
        icon.setFixedSize(18, 18)
        icon.setPixmap(_design_icon("info-blue.svg").pixmap(16, 16))
        layout.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)
        note = WrappedLabel(text)
        note.setObjectName("textModelFootnote")
        layout.addWidget(note, stretch=1)
        return card

    def _say(self, text: str) -> None:
        self.message_label.setText(text)

    # ---- page builders (the host passes its page layout) ----

    def build_voice_page(self, layout: QVBoxLayout) -> None:
        """Dictation → Voice model: engine, model, and what is downloaded."""
        client_only = remote_invite.is_client_only_edition()

        self.client_host_card = InfoTile(
            "Powered by your OpenWhisper Host",
            "Speech recognition runs on your paired host. Cloud API fallback remains available below.",
            _design_icon("server-blue.svg"),
        )
        self.client_host_card.setProperty("tileId", "clientOnlyHostCard")
        client_actions = QHBoxLayout()
        client_actions.setContentsMargins(0, 0, 0, 0)
        client_actions.setSpacing(8)
        self.client_manage_host_button = neutral_button(Button("Manage host models"))
        self.client_manage_host_button.setObjectName("clientManageHostModelsButton")
        self.client_manage_host_button.clicked.connect(self._open_host_models_or_remote)
        client_actions.addWidget(self.client_manage_host_button)
        client_actions.addStretch(1)
        self.client_host_card.add_body_layout(client_actions)
        self.client_full_edition_link = WrappedLabel(
            f'Want local models on this PC? <a href="{remote_invite.GITHUB_RELEASES_URL}">'
            "Get Full OpenWhisper</a>."
        )
        self.client_full_edition_link.setObjectName("clientFullEditionLink")
        self.client_full_edition_link.setTextFormat(Qt.TextFormat.RichText)
        self.client_full_edition_link.setOpenExternalLinks(True)
        self.client_host_card.add_body(self.client_full_edition_link)
        self.client_host_card.setVisible(client_only)
        layout.addWidget(self.client_host_card)

        self._group_title(layout, "Engine")
        card = self._card(layout)
        self.engine_combo = ElidingComboBox()
        self.engine_combo.setObjectName("ondemandEngineCombo")
        self.engine_combo.setMinimumHeight(40)
        if client_only:
            self.engine_combo.addItem("Remote computer", "remote")
            self.engine_combo.addItem("API", "api")
        else:
            populate_backend_combo(self.engine_combo)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        card.addWidget(self._field("Recording engine", self.engine_combo))

        self.engine_caption = self._caption("")
        card.addWidget(self.engine_caption)

        self.ondemand_whisper_picker = LocalModelPicker()
        self.ondemand_whisper_picker.custom_models_requested.connect(self._add_custom_models)
        self.ondemand_whisper_picker.model_changed.connect(
            self._on_set_active_clicked
        )
        self.ondemand_whisper_picker.manage_downloads_requested.connect(
            lambda: self.downloads_requested.emit(WHISPER_FILTER)
        )
        self.ondemand_whisper_field = self._field(
            "Model", self.ondemand_whisper_picker
        )
        card.addWidget(self.ondemand_whisper_field)

        from ui_qt.widgets.local_engine_controls import LocalEngineControls
        self.speech_controls = LocalEngineControls(dictation=True)
        self.speech_controls.engine_settings_changed.connect(
            self._on_speech_settings_changed
        )
        card.addWidget(self.speech_controls)
        from ui_qt.widgets.speech_server_controls import SpeechServerControls
        self.api_server = SpeechServerControls()
        self.api_server.changed.connect(self._on_api_server_changed)
        self.api_server.help_requested.connect(self._open_api_server_help)
        card.addWidget(self.api_server)

        from ui_qt.widgets.local_engine_controls import DictationLanguagesField
        self.dictation_languages = DictationLanguagesField()
        self.dictation_languages.changed.connect(self._on_dictation_languages_changed)
        self.dictation_languages.engine_requested.connect(self.choose_backend)
        self.dictation_languages_field = self._field("Languages I dictate in", self.dictation_languages)
        self.dictation_languages_field.setVisible(not client_only)
        card.addWidget(self.dictation_languages_field)

        self.engine_inventory_title = self._group_title(layout, "On this computer")
        self.engine_inventory_row = QWidget()
        self.engine_inventory_row.setObjectName("engineInventoryRow")
        row = QHBoxLayout(self.engine_inventory_row)
        row.setContentsMargins(3, 0, 0, 0)
        row.setSpacing(12)
        self.engine_inventory_label = self._caption("")
        self.engine_inventory_label.setObjectName("engineInventoryLabel")
        row.addWidget(self.engine_inventory_label, stretch=1)
        self.speech_download_button = neutral_button(Button("Get models and engines"))
        self.speech_download_button.setObjectName("engineInventoryButton")
        self.speech_download_button.clicked.connect(
            lambda: self.downloads_requested.emit(self._engine_filter())
        )
        row.addWidget(self.speech_download_button)
        layout.addWidget(self.engine_inventory_row)

        self.voice_local_footnote = self._footnote(
            "For dictation previews, Nemotron uses native streaming; Parakeet "
            "transcribes short audio chunks with the loaded model; Local "
            "Whisper uses a separate tiny.en model. The final transcript uses "
            "your selected model. Nemotron and Moonshine provide native live "
            "previews in Meeting Mode."
        )
        self.voice_local_footnote.setVisible(not client_only)
        layout.addWidget(self.voice_local_footnote)
        self._built.add(VOICE_MODEL)

    def _open_host_models_or_remote(self) -> None:
        if hasattr(self._host, "show_host_models"):
            self._host.show_host_models()
        else:
            self._open_meeting_remote_settings()

    def build_cleanup_model_section(self, layout: QVBoxLayout) -> InfoTile:
        """The language model AI cleanup runs, embedded in the AI cleanup page."""
        self.cleanup_agent_picker = AgentPicker(purpose="AI cleanup", framed_models=False)
        self.cleanup_agent_picker.choice_requested.connect(self._on_cleanup_agent_choice)
        self.cleanup_agent_picker.model_chosen.connect(self._on_cleanup_agent_model_chosen)
        layout.addWidget(self.cleanup_agent_picker)
        self.text_model_picker = TextModelPicker()
        self._connect_picker_profile_signals(self.text_model_picker)
        self.text_model_picker.provider_changed.connect(
            self._on_text_provider_changed
        )
        self.text_model_picker.refresh_requested.connect(
            lambda provider: self._fetch_text_models(provider, force=True)
        )
        self.text_model_picker.activation_requested.connect(
            self._activate_text_model
        )
        self.text_model_picker.sort_changed.connect(self._on_text_sort_changed)

        self.cleanup_reasoning_combo = ElidingComboBox()
        self.cleanup_reasoning_combo.setMinimumHeight(40)
        # Filled per runner and model by _update_cleanup_reasoning_controls.
        self.cleanup_reasoning_combo.currentIndexChanged.connect(
            self._on_cleanup_reasoning_changed
        )

        # One card for whichever runner is chosen above: its model, then the
        # thinking level, which agents and API models both take.
        self.cleanup_model_tile = InfoTile(
            "Cleanup model", _CLEANUP_ENDPOINT_DESCRIPTION, _design_icon("cpu-blue.svg"),
        )
        self.cleanup_model_tile.add_body(self.cleanup_agent_picker.model_card)
        self.cleanup_model_tile.add_body(self.text_model_picker)
        self.cleanup_model_tile.add_body(
            self._field("Thinking level", self.cleanup_reasoning_combo)
        )
        self.cleanup_reasoning_note = self._caption("")
        self.cleanup_model_tile.add_body(self.cleanup_reasoning_note)
        layout.addWidget(self.cleanup_model_tile)
        self._built.add(CLEANUP)
        return self.cleanup_model_tile

    def build_meeting_voice_page(self, layout: QVBoxLayout) -> None:
        """Meeting Mode → Voice & speakers."""
        self._group_title(layout, "Speech")
        card = self._card(layout)
        # Meetings use the dictation engine unless given one of their own;
        # only then do the source and model below it show.
        self.meeting_engine_combo = ElidingComboBox()
        self.meeting_engine_combo.setObjectName("meetingSpeechEngineCombo")
        self.meeting_engine_combo.setMinimumHeight(40)
        self.meeting_engine_combo.addItem("Same as dictation", False)
        self.meeting_engine_combo.addItem("A different engine", True)
        self.meeting_engine_combo.currentIndexChanged.connect(self._on_meeting_engine_changed)
        card.addWidget(self._field("Speech engine", self.meeting_engine_combo))
        self.meeting_source_combo = ElidingComboBox()
        self.meeting_source_combo.setObjectName("meetingSpeechSourceCombo")
        self.meeting_source_combo.setMinimumHeight(40)
        if not remote_invite.is_client_only_edition():
            self.meeting_source_combo.addItem("This computer", "local")
        self.meeting_source_combo.addItem("Remote computer", "remote")
        self.meeting_source_combo.currentIndexChanged.connect(self._on_meeting_source_changed)
        self.meeting_source_field = self._field("Runs on", self.meeting_source_combo)
        card.addWidget(self.meeting_source_field)
        self.meeting_whisper_picker = LocalModelPicker(include_speech_models=True)
        self.meeting_whisper_picker.custom_models_requested.connect(self._add_custom_models)
        self.meeting_whisper_picker.model_changed.connect(
            self._on_meeting_set_active_clicked
        )
        self.meeting_whisper_picker.manage_downloads_requested.connect(
            lambda: self.downloads_requested.emit("")
        )
        self.meeting_local_model_field = self._field("Meeting speech model", self.meeting_whisper_picker)
        card.addWidget(self.meeting_local_model_field)
        configure_remote = neutral_button(Button("Configure remote engine"))
        configure_remote.setObjectName("meetingConfigureRemoteButton")
        configure_remote.clicked.connect(self._open_meeting_remote_settings)
        self.meeting_remote_test = neutral_button(Button("Test connection"))
        self.meeting_remote_test.setObjectName("meetingTestRemoteButton")
        self.meeting_remote_test.clicked.connect(self._test_meeting_remote)
        self.meeting_remote_controls = ButtonRow(
            (configure_remote, self.meeting_remote_test),
            spacing=8,
            stretch=False,
        )
        self.meeting_remote_controls.setObjectName("meetingRemoteControls")
        card.addWidget(self.meeting_remote_controls)
        self.meeting_remote_status = self._caption("")
        self.meeting_remote_status.hide()
        card.addWidget(self.meeting_remote_status)
        self.meeting_runtime_label = self._caption("")
        card.addWidget(self.meeting_runtime_label)

        self.meeting_language_combo = ElidingComboBox()
        self.meeting_language_combo.setObjectName("meetingLanguageCombo")
        self.meeting_language_combo.setMinimumHeight(40)
        for code, label in MeetingLanguage.CHOICES:
            self.meeting_language_combo.addItem(label, code)
        self.meeting_language_combo.setToolTip(
            "Choose the meeting language when known. This avoids unreliable "
            "language detection on short chunks and strong accents."
        )
        self.meeting_language_combo.currentIndexChanged.connect(
            self._on_meeting_language_changed
        )
        card.addWidget(self._field("Spoken language", self.meeting_language_combo))

        self.meeting_quick_record_combo = ElidingComboBox()
        self.meeting_quick_record_combo.setObjectName("meetingQuickRecordCombo")
        self.meeting_quick_record_combo.setMinimumHeight(40)
        self.meeting_quick_record_combo.addItem("Private · Exclude mic from meeting", "private")
        self.meeting_quick_record_combo.addItem("Shared · Include mic in meeting", "shared")
        self.meeting_quick_record_combo.currentIndexChanged.connect(
            self._on_meeting_quick_record_changed
        )
        card.addWidget(self._field("Quick Record during meetings", self.meeting_quick_record_combo))
        card.addWidget(self._caption(
            "Applies to your next Quick Record, even in a meeting already underway. "
            "Private silences your mic in the meeting recording and transcript while you dictate. "
            "System audio continues. Mute yourself in the call app separately. "
            "Your usual dictation history and cloud settings still apply."
        ))

        self._group_title(layout, "Speakers")
        card = self._card(layout)
        self.meeting_speaker_id_combo = ElidingComboBox()
        self.meeting_speaker_id_combo.setObjectName("meetingSpeakerIdCombo")
        self.meeting_speaker_id_combo.setMinimumHeight(40)
        self.meeting_speaker_id_combo.addItem(
            "Off (Me / Others channel labels only)",
            MeetingSpeakerIdBackend.OFF,
        )
        client_only = remote_invite.is_client_only_edition()
        show_remote_speaker = (
            client_only
            or self._remote_pairing() is not None
            or resolve_meeting_speaker_id_backend(self._settings_snapshot())
            == remote_invite.REMOTE_HOST_PROVIDER
        )
        if not client_only:
            self.meeting_speaker_id_combo.addItem(
                "On-device (WeSpeaker · Speaker 1, Speaker 2, …)",
                MeetingSpeakerIdBackend.LOCAL,
            )
        if show_remote_speaker:
            self.meeting_speaker_id_combo.addItem(
                "Paired host (Speaker 1, Speaker 2, … on host)",
                remote_invite.REMOTE_HOST_PROVIDER,
            )
        if not openai_retirement.retired():
            self.meeting_speaker_id_combo.addItem(
                "OpenAI (system audio after End · ends "
                f"{openai_retirement.SHUTDOWN_LABEL})",
                MeetingSpeakerIdBackend.OPENAI,
            )
        self._speaker_id_backend_previous = MeetingSpeakerIdBackend.LOCAL
        self.meeting_speaker_id_combo.currentIndexChanged.connect(
            self._on_speaker_id_backend_changed
        )
        card.addWidget(
            self._field("Speaker identification", self.meeting_speaker_id_combo)
        )
        self.speaker_id_status = self._caption("")
        card.addWidget(self.speaker_id_status)
        self.speaker_model_download = neutral_button(Button("Download now"))
        self.speaker_model_download.setObjectName("speakerModelDownloadButton")
        self.speaker_model_download.clicked.connect(self._download_speaker_model)
        download_row = QHBoxLayout()
        download_row.addWidget(self.speaker_model_download)
        download_row.addStretch()
        card.addLayout(download_row)
        self._built.add(MEETING_VOICE)

    def build_meeting_model_section(self, layout: QVBoxLayout) -> InfoTile:
        """Who runs AI insights, then one Insights model card, in Intelligence.

        The card shows the chosen agent's model, or for the packaged SDK tile
        (Pi by default) its endpoint, model and agent core; then the thinking
        levels, which every runner shows.
        """
        self._last_installed_meeting_agent = MeetingAgentCore.CLAUDE_CODE

        self.meeting_notes_mode_bar = SegmentedBar(
            [
                ("Off (Pulses & MCP)", "No built-in notes agent"),
                ("API / Local model", "Your API key or local server"),
                ("Installed CLI agent", "Claude Code, Codex, OpenCode"),
            ]
        )
        self.meeting_notes_mode_bar.activated.connect(self._on_meeting_notes_mode_activated)
        self.meeting_notes_mode_tile = InfoTile(
            "Built-in meeting notes",
            "Choose whether OpenWhisper runs its own notes agent during meetings, "
            "or leave it off to use live highlight pulses and your own MCP agent.",
            _design_icon("stack-purple.svg"),
        )
        self.meeting_notes_mode_tile.add_body(self.meeting_notes_mode_bar)
        layout.addWidget(self.meeting_notes_mode_tile)

        self.meeting_no_agent_tile = InfoTile(
            "Pulses & MCP only",
            "No built-in notes agent runs during meetings. Recording, transcription, "
            "and Live highlight pulses (Jev) continue to work when enabled in Fast judgments.",
            _design_icon("notes-blue.svg"),
        )
        self.meeting_no_agent_tile.add_body(self._caption(
            "Want an AI assistant to take notes? Use Copy agent prompt in Meeting Mode "
            "to let your own MCP agent listen in and push notes to the dashboard."
        ))
        self.meeting_no_agent_tile.hide()
        layout.addWidget(self.meeting_no_agent_tile)

        self.meeting_agent_picker = AgentPicker(framed_models=False, include_builtin=False)
        self.meeting_agent_picker.choice_requested.connect(self._on_meeting_agent_choice)
        self.meeting_agent_picker.model_chosen.connect(self._on_meeting_agent_model_chosen)
        self.meeting_agent_picker.results_changed.connect(self._refresh_rail_values)
        layout.addWidget(self.meeting_agent_picker)

        self.meeting_model_picker = TextModelPicker(
            idle_status="Open Meeting intelligence to load the model catalog."
        )
        self._connect_picker_profile_signals(self.meeting_model_picker)
        self.meeting_model_picker.provider_changed.connect(
            self._on_meeting_provider_changed
        )
        self.meeting_model_picker.refresh_requested.connect(
            lambda provider: self._fetch_catalog_models(
                provider,
                picker=self.meeting_model_picker,
                force=True,
            )
        )
        self.meeting_model_picker.activation_requested.connect(
            self._activate_meeting_llm_model
        )
        self.meeting_model_picker.sort_changed.connect(
            self._on_meeting_sort_changed
        )

        self.meeting_agent_core_combo = ElidingComboBox()
        self.meeting_agent_core_combo.setObjectName("meetingAgentCoreCombo")
        self.meeting_agent_core_combo.setMinimumHeight(40)
        self.meeting_agent_core_combo.addItem(self._pi_label(), MeetingAgentCore.PI)
        model = self.meeting_agent_core_combo.model()
        item = model.item(0) if hasattr(model, "item") else None
        if item is not None:
            item.setEnabled(self._pi_payload_available)
        self.meeting_agent_core_combo.addItem(self._opencode_label(), MeetingAgentCore.OPENCODE)
        oc_item = model.item(1) if hasattr(model, "item") else None
        if oc_item is not None:
            oc_item.setEnabled(self._opencode_payload_available)
        self.meeting_agent_core_combo.currentIndexChanged.connect(
            self._on_meeting_agent_core_changed
        )

        self.meeting_live_thinking_combo = ElidingComboBox()
        self.meeting_final_thinking_combo = ElidingComboBox()
        for combo, key in ((self.meeting_live_thinking_combo, SettingsKey.MEETING_LIVE_THINKING),
                           (self.meeting_final_thinking_combo, SettingsKey.MEETING_FINAL_THINKING)):
            combo.setMinimumHeight(40)
            combo.currentIndexChanged.connect(
                lambda _index, combo=combo, key=key: self._on_meeting_thinking_changed(combo, key)
            )

        self.meeting_model_tile = InfoTile(
            "Insights model", _MEETING_SDK_DESCRIPTION, _design_icon("cpu-blue.svg"),
        )
        self.meeting_model_tile.add_body(self.meeting_agent_picker.model_card)
        self.meeting_model_tile.add_body(self.meeting_model_picker)
        self.meeting_agent_core_notice = self._caption("")
        self.meeting_model_tile.add_body(self.meeting_agent_core_notice)

        self.meeting_advanced_toggle = QToolButton()
        self.meeting_advanced_toggle.setObjectName("mcpDisclosureToggle")
        self.meeting_advanced_toggle.setText("Advanced")
        self.meeting_advanced_toggle.setAccessibleName("Advanced meeting notes options")
        self.meeting_advanced_toggle.setCheckable(True)
        self.meeting_advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.meeting_advanced_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.meeting_advanced_toggle.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.meeting_advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.meeting_advanced_body = QWidget()
        self.meeting_advanced_body.setObjectName("mcpDisclosureBody")
        adv_layout = QVBoxLayout(self.meeting_advanced_body)
        adv_layout.setContentsMargins(0, 4, 0, 0)
        adv_layout.setSpacing(10)

        self.meeting_agent_core_field = self._field("Agent core", self.meeting_agent_core_combo)
        adv_layout.addWidget(self.meeting_agent_core_field)

        self.meeting_thinking_section = QWidget()
        thinking_wrap = QVBoxLayout(self.meeting_thinking_section)
        thinking_wrap.setContentsMargins(0, 0, 0, 0)
        thinking_wrap.setSpacing(6)
        thinking = QHBoxLayout()
        thinking.setSpacing(12)
        thinking.addWidget(self._field("Thinking during the meeting", self.meeting_live_thinking_combo))
        thinking.addWidget(self._field("Thinking for the final report", self.meeting_final_thinking_combo))
        thinking_wrap.addLayout(thinking)
        self.meeting_thinking_note = self._caption("")
        thinking_wrap.addWidget(self.meeting_thinking_note)
        adv_layout.addWidget(self.meeting_thinking_section)

        self.meeting_backup_agent_combo = ElidingComboBox()
        self.meeting_backup_agent_combo.setMinimumHeight(40)
        self.meeting_backup_agent_combo.addItem("No backup", "")
        for agent_id in MeetingAgentCore.INSTALLED:
            self.meeting_backup_agent_combo.addItem(AGENT_SPECS[agent_id].name, agent_id)
        self.meeting_backup_agent_combo.currentIndexChanged.connect(
            self._on_meeting_backup_agent_changed
        )
        adv_layout.addWidget(self._field("Backup agent", self.meeting_backup_agent_combo))
        adv_layout.addWidget(self._caption(
            "If AI insights stop working during a meeting, this agent takes over "
            "and receives the transcript through its own sign-in."
        ))

        self.meeting_advanced_body.hide()
        self.meeting_advanced_toggle.toggled.connect(self._on_meeting_advanced_toggled)
        self.meeting_model_tile.add_body(self.meeting_advanced_toggle)
        self.meeting_model_tile.add_body(self.meeting_advanced_body)
        layout.addWidget(self.meeting_model_tile)
        self._built.add(MEETING_INTELLIGENCE)
        return self.meeting_model_tile

    def build_runtime_page(self, layout: QVBoxLayout) -> None:
        """Models & storage → Runtime: device and quantization."""
        client_only = remote_invite.is_client_only_edition()
        self.runtime_client_card = InfoTile(
            "Powered by your OpenWhisper Host",
            "GPU and speech runtime settings live on your paired host. Open Manage host models "
            "to change the host's active model or hardware.",
            _design_icon("server-blue.svg"),
        )
        rt_btn = neutral_button(Button("Manage host models"))
        rt_btn.clicked.connect(self._open_host_models_or_remote)
        rt_row = QHBoxLayout()
        rt_row.addWidget(rt_btn)
        rt_row.addStretch(1)
        self.runtime_client_card.add_body_layout(rt_row)
        rt_link = WrappedLabel(
            f'Want local models on this PC? <a href="{remote_invite.GITHUB_RELEASES_URL}">'
            "Get Full OpenWhisper</a>."
        )
        rt_link.setTextFormat(Qt.TextFormat.RichText)
        rt_link.setOpenExternalLinks(True)
        self.runtime_client_card.add_body(rt_link)
        self.runtime_client_card.setVisible(client_only)
        layout.addWidget(self.runtime_client_card)

        self.runtime_local_section = QWidget()
        local_layout = QVBoxLayout(self.runtime_local_section)
        local_layout.setContentsMargins(0, 0, 0, 0)
        local_layout.setSpacing(10)
        self._group_title(local_layout, "Local Whisper")
        card = self._card(local_layout)
        runtime_row = QHBoxLayout()
        runtime_row.setSpacing(12)
        device_choices = (
            ["auto", "cpu"] if sys.platform == "darwin" else ["auto", "cuda", "cpu"]
        )
        self.device_combo = ElidingComboBox()
        self.device_combo.setObjectName("libraryDeviceCombo")
        set_device_choices(self.device_combo, device_choices)
        self.device_combo.setMinimumHeight(40)
        self.device_combo.currentTextChanged.connect(self._on_runtime_changed)
        self.compute_combo = ElidingComboBox()
        self.compute_combo.setObjectName("libraryComputeCombo")
        self.compute_combo.addItems(self.COMPUTE_CHOICES)
        self.compute_combo.setMinimumHeight(40)
        self.compute_combo.currentTextChanged.connect(self._on_runtime_changed)
        runtime_row.addWidget(self._field("Device", self.device_combo))
        runtime_row.addWidget(self._field("Quantization", self.compute_combo))
        card.addLayout(runtime_row)
        card.addWidget(
            self._caption(
                "auto picks CUDA when a supported GPU is present and falls back "
                "to CPU otherwise. Changing either value reloads the local "
                "engine."
            )
        )
        local_layout.addWidget(
            self._footnote(
                "Parakeet, Nemotron, Moonshine, and Qwen3-ASR set their device on "
                "Dictation → Voice model. Downloaded models and optional "
                "components are managed in Models & engines."
            )
        )
        self.runtime_local_section.setVisible(not client_only)
        layout.addWidget(self.runtime_local_section)
        self._built.add(RUNTIME)

    def _pi_label(self) -> str:
        if self._pi_payload_available:
            return "Pi (sidecar)"
        if meeting_agent_needs_update():
            return "Pi (update from Models & engines)"
        if is_frozen():
            return "Pi (install from Models & engines)"
        return "Pi (sidecar not built)"

    def _opencode_label(self) -> str:
        if self._opencode_payload_available:
            return "OpenCode SDK"
        from services.update.opencode_component import SUPPORTED_PLATFORMS
        if current_platform_tag() not in SUPPORTED_PLATFORMS:
            return "OpenCode SDK (Windows and Linux only)"
        if not _opencode_in_downloads():
            return "OpenCode SDK (not in Models & engines yet)"
        return "OpenCode SDK (install from Models & engines)"

    # ---- navigation hooks ----

    def on_destination_shown(self, key: str) -> None:
        """Load the chat-model catalog a destination shows, once it is open."""
        if key == MEETING_VOICE:
            self._refresh_meeting_source()
        elif key == CLEANUP:
            self.cleanup_agent_picker.ensure_scanned()
            if self._active_text_provider in TranscriptCleanupProvider.INSTALLED:
                return
            self._detect_local_servers()
            self._fetch_catalog_models(
                self.text_model_picker.provider, picker=self.text_model_picker
            )
        elif key == MEETING_INTELLIGENCE:
            core = self.meeting_agent_core()
            if core in MeetingAgentCore.INSTALLED:
                self.meeting_agent_picker.ensure_scanned()
            elif core not in (MeetingAgentCore.NONE, MeetingAgentCore.EXTERNAL_MCP):
                self._detect_local_servers()
                self._fetch_catalog_models(
                    self.meeting_model_picker.provider,
                    picker=self.meeting_model_picker,
                )

    def _detect_local_servers(self, force: bool = False) -> None:
        """Look once per Settings for local servers answering on this computer.

        Each preset's own address and every preset's standard one are probed
        off the Qt thread; the pickers mark what answers. Nothing polls.
        """
        if self._local_servers_token and not force:
            return
        token = self._local_servers_token = next(_tokens)
        urls = [p.base_url for p in list_profiles(self._settings_snapshot())
                if p.id in LOCAL_SERVER_PROFILE_IDS]
        urls += list(LOCAL_SERVER_DEFAULT_URLS.values())
        detected = _worker_relay().local_servers_detected

        def detect():
            try:
                from services.ai.local_text_servers import detect_running_servers

                found = detect_running_servers(urls)
            except Exception:
                logger.debug("Local server detection failed", exc_info=True)
                found = {}
            detected.emit(token, found)

        threading.Thread(target=detect, name="local-text-servers", daemon=True).start()

    def _on_local_servers_detected(self, token: int, found) -> None:
        if token != self._local_servers_token:
            return
        for name in ("text_model_picker", "meeting_model_picker"):
            picker = self.__dict__.get(name)
            if picker is not None:
                picker.set_running_servers(found)

    # ---- assignment handlers ----

    def _open_meeting_remote_settings(self):
        from ui_qt.dialogs.settings_destinations import REMOTE_ENGINE
        self._host.select_destination(REMOTE_ENGINE)

    def _on_meeting_engine_changed(self, _index):
        separate = bool(self.meeting_engine_combo.currentData())
        try:
            settings_manager.save_setting(SettingsKey.MEETING_SPEECH_SEPARATE, separate)
        except Exception as exc:
            logger.error("Couldn't save the meeting speech engine choice: %s", exc, exc_info=True)
            self._say(f"Couldn't save the meeting speech engine: {exc}")
            self._load_meeting_settings()
            return
        self.meeting_remote_status.setText("")
        self._refresh_meeting_source()
        self._refresh_rail_values()

    def use_remote_for_meetings(self) -> None:
        """Send meeting speech to the paired computer, as its own engine if needed."""
        if resolve_meeting_speech(self._settings_snapshot()).source != "remote":
            settings_manager.update_settings({
                SettingsKey.MEETING_SPEECH_SEPARATE: True,
                SettingsKey.MEETING_ASR_SOURCE: "remote",
            })
        self._load_meeting_settings()
        self._refresh_rail_values()

    def _on_meeting_source_changed(self, _index):
        source = self.meeting_source_combo.currentData()
        settings_manager.save_setting(SettingsKey.MEETING_ASR_SOURCE, source)
        self.meeting_remote_status.setText("")
        self._refresh_meeting_source()
        self._refresh_rail_values()

    def _set_meeting_remote_status(self, message: str) -> None:
        self.meeting_remote_status.setText(message)
        separate = bool(self.meeting_engine_combo.currentData())
        remote = separate and self.meeting_source_combo.currentData() == "remote"
        self.meeting_remote_status.setVisible(remote and bool(message))

    def _refresh_meeting_source(self):
        separate = bool(self.meeting_engine_combo.currentData())
        remote = separate and self.meeting_source_combo.currentData() == "remote"
        self.meeting_source_field.setVisible(separate)
        self.meeting_local_model_field.setVisible(separate and not remote)
        self.meeting_remote_controls.setVisible(remote)
        self.meeting_remote_status.setVisible(remote and bool(self.meeting_remote_status.text()))
        self._refresh_meeting_runtime_label()

    def _test_meeting_remote(self):
        # Handshake and capability check only: no audio or model switches.
        settings = self._settings_snapshot()
        self.meeting_remote_test.setEnabled(False)
        self._set_meeting_remote_status("Connecting to the paired computer…")
        token = self._meeting_remote_token = next(_tokens)
        checked = _worker_relay().meeting_remote_checked

        def check():
            backend = None
            try:
                from meeting.asr.remote import MeetingRemoteBackend, remote_route
                backend = MeetingRemoteBackend(remote_route(settings))
                backend.reload_model()
                message = (f"Ready: {backend.device_info}" if backend.is_available()
                           else backend.last_error or "Remote speech is unavailable.")
            except Exception as exc:
                logger.warning("Remote meeting speech check failed", exc_info=True)
                message = str(exc)
            finally:
                if backend is not None:
                    backend.cleanup()
            checked.emit(token, message)

        threading.Thread(target=check, name="meeting-remote-check", daemon=True).start()

    def _on_meeting_remote_checked(self, token, message):
        if token != self._meeting_remote_token:
            return
        self.meeting_remote_test.setEnabled(True)
        self._set_meeting_remote_status(message)

    def _on_set_active_clicked(self, model_name: str):
        if self.on_set_active_requested:
            self.on_set_active_requested(model_name)
        self.refresh()

    def _add_custom_models(self):
        added = add_custom_models(self._host, settings_manager, self._cached)
        if added:
            self.refresh()
            self._say(f"Added {len(added)} custom models. Choose a model above to load it.")
            self.assignments_changed.emit()

    def _on_meeting_set_active_clicked(self, model_name: str) -> None:
        try:
            from services.local_asr.catalog import MODELS
            if model_name in MODELS:
                settings_manager.save_setting(SettingsKey.MEETING_ASR_MODEL, model_name)
            else:
                settings_manager.update_settings({
                    SettingsKey.MEETING_ASR_MODEL: "",
                    SettingsKey.MEETING_WHISPER_MODEL: model_name,
                })
        except Exception as exc:
            logger.error("Couldn't set meeting Whisper model: %s", exc, exc_info=True)
            self._say(f"Couldn't set meeting transcription model: {exc}")
            return
        self._say(f'Meeting transcription model set to "{model_name}"')
        self.refresh()

    def _on_engine_changed(self, _index: int) -> None:
        """Route a recording-engine change through the main-window path."""
        self.choose_backend(self.engine_combo.currentData())

    def choose_backend(self, backend: str) -> None:
        """Shared Basic/Advanced engine choice without building a model page."""
        if backend not in config.MODEL_VALUE_MAP.values():
            return
        from ui_qt.widgets.speech_backend_picker import backend_display_name

        try:
            if self.on_backend_changed:
                self.on_backend_changed(backend_display_name(backend))
            else:
                settings_manager.save_setting(SettingsKey.SELECTED_MODEL, backend)
        except Exception as exc:
            logger.warning("Couldn't change voice model", exc_info=True)
            self._say(f"Couldn't change voice model: {exc}")
            self.refresh_engine_selection()
            return
        if VOICE_MODEL in self._built:
            blocker = self.engine_combo.blockSignals(True)
            index = ensure_backend_item(self.engine_combo, backend)
            self.engine_combo.setCurrentIndex(max(0, index))
            self.engine_combo.blockSignals(blocker)
            self._update_engine_caption()
            self._update_ondemand_whisper_enabled()
            self._refresh_engine_inventory()
        self._refresh_meeting_runtime_label()
        self._refresh_rail_values()

    def _on_dictation_languages_changed(self) -> None:
        self.speech_controls.sync_language_field()
        notify = getattr(self._host, "notify_changed", None)
        if callable(notify):
            notify("languages")

    def _on_speech_settings_changed(self):
        self._refresh_meeting_runtime_label()
        self._refresh_engine_inventory()
        if self.on_runtime_settings_changed:
            self.on_runtime_settings_changed()
        self._refresh_rail_values()

    def _on_api_server_changed(self) -> None:
        """The fields saved a server or model; the engine follows it."""
        if self.on_backend_changed:
            self.on_backend_changed("API")
        self._refresh_rail_values()

    def _open_api_server_help(self, destination: str) -> None:
        if destination == "api_keys":
            endpoint = self.api_server.endpoint
            self._host.focus_api_keys(endpoint.connection.api_key_env or None)

    def _on_runtime_changed(self, _text: str = "") -> None:
        """Persist shared device/quant and ask the controller to reload."""
        try:
            settings_manager.update_settings({
                SettingsKey.WHISPER_DEVICE: self.device_combo.currentData(),
                SettingsKey.WHISPER_COMPUTE_TYPE: (
                    self.compute_combo.currentText()
                ),
            })
        except Exception as exc:
            logger.error("Couldn't save shared Whisper runtime: %s", exc, exc_info=True)
            self._say(f"Couldn't save device or quant: {exc}")
            return
        if self.on_runtime_settings_changed:
            self.on_runtime_settings_changed()
        self._refresh_meeting_runtime_label()
        self._refresh_rail_values()

    def _on_meeting_quick_record_changed(self, _index: int) -> None:
        combo = self.meeting_quick_record_combo
        key = SettingsKey.MEETING_QUICK_RECORD
        try:
            settings_manager.save_setting(key, combo.currentData())
        except Exception as exc:
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(key.read(self._settings_snapshot())))
            combo.blockSignals(blocked)
            self._say(f"Couldn't save Quick Record privacy: {exc}")
            return
        if self.on_meeting_quick_record_changed:
            self.on_meeting_quick_record_changed()

    def _on_meeting_language_changed(self, _index: int) -> None:
        language = self.meeting_language_combo.currentData()
        if language is None:
            return
        try:
            settings_manager.save_setting(SettingsKey.MEETING_LANGUAGE, language)
        except Exception as exc:
            logger.error("Couldn't save meeting language: %s", exc, exc_info=True)
            self._say(f"Couldn't save spoken language: {exc}")
            return
        self._refresh_rail_values()

    def _on_meeting_advanced_toggled(self, expanded: bool) -> None:
        self.meeting_advanced_toggle.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        )
        self.meeting_advanced_body.setVisible(expanded)

    def _on_meeting_notes_mode_activated(self, index: int) -> None:
        """Switch between Off (Pulses & MCP), API/Local model, and Installed CLI agent."""
        if not (0 <= index < len(_MEETING_NOTES_MODES)):
            return
        mode = _MEETING_NOTES_MODES[index]
        if mode == "none":
            core = MeetingAgentCore.NONE
        elif mode == "builtin":
            core = self.meeting_agent_core_combo.currentData() or MeetingAgentCore.PI
        else:
            self.meeting_agent_picker.ensure_scanned()
            scanned = self.meeting_agent_picker.agents() or {}
            preferred = self._last_installed_meeting_agent
            if preferred in MeetingAgentCore.INSTALLED and (
                not scanned or (scanned.get(preferred) is not None and scanned[preferred].usable)
            ):
                core = preferred
            else:
                usable = next(
                    (
                        aid for aid in MeetingAgentCore.INSTALLED
                        if scanned.get(aid) is not None and scanned[aid].usable
                    ),
                    preferred,
                )
                core = usable
        if not self._save_meeting_agent_core(core):
            return
        self._apply_meeting_agent_choice(core)
        if core == MeetingAgentCore.NONE:
            self._say("Built-in meeting notes are off; pulses and MCP agents remain available")
        elif core in MeetingAgentCore.INSTALLED:
            self._say(f"AI insights will run through {self.meeting_text_summary()}")
        else:
            self._say(f"AI insights will run through {agent_core_label(core)}")
            if self.rail.current_key() == MEETING_INTELLIGENCE:
                self._detect_local_servers()
                self._fetch_catalog_models(
                    self.meeting_model_picker.provider,
                    picker=self.meeting_model_picker,
                )

    def _on_meeting_agent_core_changed(self, _index: int) -> None:
        """The packaged SDK inside OpenWhisper's insights model tile."""
        core = self.meeting_agent_core_combo.currentData()
        current = self.meeting_agent_core()
        if core is None or current in MeetingAgentCore.INSTALLED or current in (
            MeetingAgentCore.NONE,
            MeetingAgentCore.EXTERNAL_MCP,
        ):
            return
        if self._save_meeting_agent_core(core):
            self._apply_meeting_agent_choice(core)

    def _save_meeting_agent_core(self, core: str) -> bool:
        try:
            settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, core)
        except Exception as exc:
            logger.error("Couldn't save meeting agent core: %s", exc, exc_info=True)
            self._say(f"Couldn't save who runs AI insights: {exc}")
            return False
        self._refresh_rail_values()
        return True

    def _on_meeting_backup_agent_changed(self, _index: int) -> None:
        try:
            settings_manager.save_setting(
                SettingsKey.MEETING_BACKUP_AGENT,
                self.meeting_backup_agent_combo.currentData() or "",
            )
        except Exception as exc:
            logger.error("Couldn't save the backup agent: %s", exc, exc_info=True)
            self._say(f"Couldn't save the backup agent: {exc}")

    def _on_meeting_agent_choice(self, choice: str) -> None:
        """A tile was chosen: an installed agent, or OpenWhisper's own engine."""
        if choice == BUILTIN:
            core = self.meeting_agent_core_combo.currentData() or MeetingAgentCore.PI
        elif choice in MeetingAgentCore.INSTALLED:
            core = choice
        else:
            return
        if not self._save_meeting_agent_core(core):
            return
        self._apply_meeting_agent_choice(core)
        if core in MeetingAgentCore.INSTALLED:
            self._say(f"AI insights will run through {self.meeting_text_summary()}")
        else:
            self._say(f"AI insights will run through {agent_core_label(core)}")
            if self.rail.current_key() == MEETING_INTELLIGENCE:
                self._fetch_catalog_models(
                    self.meeting_model_picker.provider,
                    picker=self.meeting_model_picker,
                )

    def _on_meeting_agent_model_chosen(self, agent_id: str, model: str) -> None:
        """Save one agent's model, keeping every other agent's entry."""
        try:
            def merge(settings: dict) -> None:
                merged = dict(SettingsKey.MEETING_AGENT_MODELS.read(settings))
                merged[agent_id] = model
                settings[SettingsKey.MEETING_AGENT_MODELS] = merged

            settings_manager.mutate_settings(merge)
        except Exception as exc:
            logger.error("Couldn't save the agent model: %s", exc, exc_info=True)
            self._say(f"Couldn't save the model: {exc}")
            return
        self.meeting_agent_picker.set_saved_models(
            resolve_meeting_agent_models(self._settings_snapshot())
        )
        if agent_id == self.meeting_agent_core():
            self._say(f"AI insights will run through {self.meeting_text_summary()}")
            # Codex models take different levels.
            self._refresh_meeting_thinking(agent_id)
        self._refresh_rail_values()

    def _apply_meeting_agent_choice(self, core: str) -> None:
        """Show only the controls relevant to the selected notes mode."""
        agent = AGENT_SPECS.get(core) if core in MeetingAgentCore.INSTALLED else None
        no_agent = core in (MeetingAgentCore.NONE, MeetingAgentCore.EXTERNAL_MCP)
        if agent is not None:
            self._last_installed_meeting_agent = core
            mode_index = _MEETING_NOTES_MODES.index("installed")
        elif no_agent:
            mode_index = _MEETING_NOTES_MODES.index("none")
        else:
            mode_index = _MEETING_NOTES_MODES.index("builtin")

        self.meeting_notes_mode_bar.setCurrentIndex(mode_index)
        self.meeting_agent_picker.set_choice(core)
        self.meeting_no_agent_tile.setVisible(no_agent)
        self.meeting_agent_picker.setVisible(agent is not None)
        self.meeting_model_tile.setVisible(not no_agent)
        self.meeting_model_picker.setVisible(agent is None and not no_agent)
        self.meeting_agent_core_field.setVisible(agent is None and not no_agent)
        self.meeting_thinking_section.setVisible(agent is not None)
        if agent is not None:
            description = (
                f"{agent.name} runs live cards, the note taker, polish, summaries, "
                "and the final report."
            )
        else:
            description = _MEETING_SDK_DESCRIPTION
        self.meeting_model_tile.set_description(description)
        self._refresh_meeting_agent_core_notice(core)
        self._refresh_meeting_thinking(core)

    def _refresh_meeting_thinking(self, core: str) -> None:
        """Offer the levels the chosen installed agent supports."""
        from services.ai.thinking_levels import LABELS, agent_levels
        settings = self._settings_snapshot()
        combos = (self.meeting_live_thinking_combo, self.meeting_final_thinking_combo)
        if core not in MeetingAgentCore.INSTALLED:
            for combo in combos:
                _fill_thinking_combo(combo, ("medium",), "medium")
                combo.setEnabled(False)
            note = f"{agent_core_label(core)} thinks at Medium on every pass when the model can think."
        else:
            name = AGENT_SPECS[core].name
            offered = agent_levels(core, resolve_meeting_agent_model(core, settings))
            saved = (resolve_meeting_live_thinking(settings), resolve_meeting_final_thinking(settings))
            shown = [_fill_thinking_combo(combo, offered, level)
                     for combo, level in zip(combos, saved, strict=True)]
            note = (f"Sent to {name} as its reasoning effort. Live passes run every "
                    "few minutes, so a lower level keeps cards quick.")
            moved = [f"{LABELS[level]} runs at {LABELS[runs]}"
                     for level, runs in zip(saved, shown, strict=True) if runs != level]
            if moved:
                note += f" With this model, {' and '.join(dict.fromkeys(moved))}."
        for combo in combos:
            combo.setToolTip(note)
        self.meeting_thinking_note.setText(note)

    def _on_meeting_thinking_changed(self, combo, key: str) -> None:
        level = combo.currentData()
        if not level:
            return
        try:
            settings_manager.save_setting(key, level)
        except Exception as exc:
            logger.error("Couldn't save meeting thinking level: %s", exc, exc_info=True)
            self._say(f"Couldn't save thinking level: {exc}")

    def _refresh_meeting_agent_core_notice(self, core: str) -> None:
        """A missing SDK blocks AI insights, not recording or agent selection."""
        if core in (MeetingAgentCore.NONE, MeetingAgentCore.EXTERNAL_MCP):
            self.meeting_agent_core_notice.setText("")
            self.meeting_agent_core_notice.setVisible(False)
            return
        notice = ""
        if core == MeetingAgentCore.PI and not self._pi_payload_available:
            if is_frozen():
                fix = "Install or update Pi from Models & engines → Components."
            else:
                fix = "Build the Pi sidecar, or install/update it from Models & engines → Components."
            notice = f"{fix} Or choose an installed coding agent above."
        elif core == MeetingAgentCore.OPENCODE and not self._opencode_payload_available:
            notice = "Install OpenCode SDK from Models & engines → Components, or choose another agent above."
        if notice:
            notice += " Meetings can still record without AI insights; there is no direct API fallback."
        self.meeting_agent_core_notice.setText(notice)
        self.meeting_agent_core_notice.setVisible(bool(notice))

    def _on_speaker_id_backend_changed(self, _index: int = 0) -> None:
        """Ask for audio-upload consent when the user picks OpenAI speaker ID."""
        backend = self.meeting_speaker_id_combo.currentData()
        if backend == MeetingSpeakerIdBackend.OPENAI:
            if not resolve_meeting_audio_upload_consent():
                from ui_qt.dialogs.meeting_audio_consent_dialog import (
                    MeetingAudioConsentDialog,
                )

                dialog = MeetingAudioConsentDialog(self._host)
                dialog.exec()
                granted = (
                    dialog.result_action == MeetingAudioConsentDialog.RESULT_ENABLE
                )
                if granted:
                    settings_manager.save_setting(
                        SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN, True,
                    )
                else:
                    previous = getattr(
                        self,
                        "_speaker_id_backend_previous",
                        MeetingSpeakerIdBackend.LOCAL,
                    )
                    previous_index = self.meeting_speaker_id_combo.findData(
                        previous
                    )
                    blocker = self.meeting_speaker_id_combo.blockSignals(True)
                    self.meeting_speaker_id_combo.setCurrentIndex(
                        max(0, previous_index)
                    )
                    self.meeting_speaker_id_combo.blockSignals(blocker)
                    return
        if backend is None:
            return
        try:
            settings_manager.save_setting(
                SettingsKey.MEETING_SPEAKER_ID_BACKEND, backend
            )
        except Exception as exc:
            logger.error("Couldn't save speaker identification: %s", exc, exc_info=True)
            self._say(f"Couldn't save speaker identification: {exc}")
        else:
            self._speaker_id_backend_previous = backend
        self._refresh_speaker_id_status()
        self._refresh_rail_values()

    # ---- text endpoint profiles ----

    def _settings_snapshot(self) -> dict:
        """Load settings, or an empty dict when the store is unavailable."""
        host_snapshot = getattr(self._host, "_settings_snapshot", None)
        if host_snapshot is not None:
            return host_snapshot()
        try:
            return settings_manager.load_all_settings()
        except Exception:
            logger.warning("Could not load settings for the Models page", exc_info=True)
            return {}

    def _page_is_loading(self, key: str) -> bool:
        return (key in self._built
                and self._host.__dict__.get("_initializing_page") in (None, key))

    def _connect_picker_profile_signals(self, picker: TextModelPicker) -> None:
        picker.add_endpoint_requested.connect(self._add_text_endpoint)
        picker.edit_endpoint_requested.connect(self._edit_text_endpoint)
        picker.delete_endpoint_requested.connect(self._delete_text_endpoint)

    def _refresh_picker_profiles(self) -> None:
        settings = self._settings_snapshot()
        profiles = list_profiles(settings)
        pickers = (
            (self.__dict__.get("text_model_picker"), SettingsKey.CLEANUP_MODEL_MEMORY, CLEANUP),
            (self.__dict__.get("meeting_model_picker"), SettingsKey.MEETING_MODEL_MEMORY, MEETING_INTELLIGENCE),
        )
        for picker, key, page in pickers:
            if picker is None or not self._page_is_loading(page):
                continue
            memory = settings.get(key, {})
            if isinstance(memory, dict):
                picker._staged_models.update({p: m for p, m in memory.items()
                                               if isinstance(m, str)})
            picker.set_profiles(profiles)

    def _add_text_endpoint(self) -> None:
        from ui_qt.dialogs.text_endpoint_dialog import TextEndpointDialog

        sender = self.sender()
        dialog = TextEndpointDialog(parent=self._host)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.result_payload() or {}
        try:
            profile = settings_manager.mutate_settings(
                lambda settings: upsert_custom_profile(
                    settings,
                    name=payload["name"],
                    base_url=payload["base_url"],
                    api_key_env=payload.get("api_key_env", ""),
                    protocol=payload.get("protocol", "chat"),
                )
            )
        except Exception as exc:
            logger.error("Couldn't add text endpoint: %s", exc, exc_info=True)
            self._say(f"Couldn't add endpoint: {exc}")
            return
        self._refresh_picker_profiles()
        if sender is self.meeting_model_picker:
            self.meeting_model_picker.set_provider(profile.id)
            self._fetch_catalog_models(
                profile.id, picker=self.meeting_model_picker
            )
        else:
            self.text_model_picker.set_provider(profile.id)
            self._fetch_catalog_models(
                profile.id, picker=self.text_model_picker
            )
        self._say(f'Added endpoint "{profile.name}"')

    def _edit_text_endpoint(self, profile_id: str) -> None:
        from ui_qt.dialogs.text_endpoint_dialog import TextEndpointDialog

        profile = get_profile(profile_id, self._settings_snapshot())
        if profile is None or (
            profile.builtin and profile.id not in LOCAL_SERVER_PROFILE_IDS
        ):
            return
        dialog = TextEndpointDialog(profile, parent=self._host)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.result_payload() or {}
        try:
            if profile.builtin:
                save_local_server(
                    profile.id, payload["base_url"], payload.get("api_key_env", "")
                )
            else:
                settings_manager.mutate_settings(
                    lambda settings: upsert_custom_profile(
                        settings,
                        name=payload["name"],
                        base_url=payload["base_url"],
                        api_key_env=payload.get("api_key_env", ""),
                        profile_id=profile_id,
                        protocol=payload.get("protocol", profile.protocol),
                    )
                )
        except Exception as exc:
            logger.error("Couldn't edit text endpoint: %s", exc, exc_info=True)
            self._say(f"Couldn't save endpoint: {exc}")
            return
        self._invalidate_text_catalog(profile_id)
        self._refresh_picker_profiles()
        if profile.builtin:
            self._detect_local_servers(force=True)
        for picker in (self.text_model_picker, self.meeting_model_picker):
            if picker.provider == profile_id:
                self._fetch_catalog_models(profile_id, picker=picker, force=True)
        self._say(
            f'Updated "{profile_display_name(profile_id, self._settings_snapshot())}". '
            "Active meetings keep their original endpoint."
        )

    def _delete_text_endpoint(self, profile_id: str) -> None:
        """Delete a custom endpoint that is not currently assigned."""
        settings = self._settings_snapshot()
        profile = get_profile(profile_id, settings)
        if profile is None or profile.builtin:
            return
        cleanup_id = resolve_transcript_cleanup_provider(settings)
        meeting_id = resolve_meeting_llm_provider(settings)
        if profile_id in (cleanup_id, meeting_id):
            self._say(
                f'"{profile.name}" is in use. Choose another text model '
                "before deleting this endpoint."
            )
            return
        confirmed = QMessageBox.question(
            self._host,
            "Delete endpoint",
            f'Delete "{profile.name}"?\n\n'
            "Meetings that already recorded this endpoint can still retry "
            "using the stored connection snapshot.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmed != QMessageBox.StandardButton.Yes:
            return
        try:
            settings_manager.mutate_settings(
                lambda stored: remove_custom_profile(stored, profile_id)
            )
        except Exception as exc:
            logger.error("Couldn't delete text endpoint: %s", exc, exc_info=True)
            self._say(f"Couldn't delete endpoint: {exc}")
            return
        self._refresh_picker_profiles()
        self._say(f'Deleted endpoint "{profile.name}"')

    # ---- catalog loading ----

    def _on_text_provider_changed(self, provider: str) -> None:
        self._update_cleanup_reasoning_controls()
        if self.rail.current_key() == CLEANUP:
            self._fetch_catalog_models(
                provider, picker=self.text_model_picker
            )

    def _on_meeting_provider_changed(self, provider: str) -> None:
        if self.rail.current_key() == MEETING_INTELLIGENCE:
            self._fetch_catalog_models(
                provider, picker=self.meeting_model_picker
            )

    def _on_text_sort_changed(self, provider: str) -> None:
        """Persist OpenRouter's catalog order and reload that catalog."""
        try:
            settings_manager.save_setting(
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT,
                self.text_model_picker.current_sort(),
            )
        except Exception as exc:
            logger.warning("Couldn't save text model sort: %s", exc, exc_info=True)
        self._fetch_catalog_models(provider, picker=self.text_model_picker)

    def _on_meeting_sort_changed(self, provider: str) -> None:
        """Reload the meeting catalog order without touching cleanup sort."""
        self._fetch_catalog_models(
            provider, picker=self.meeting_model_picker
        )

    def _fetch_text_models(self, provider: str, force: bool = False) -> None:
        """Compatibility wrapper for cleanup catalog loads."""
        self._fetch_catalog_models(
            provider, picker=self.text_model_picker, force=force
        )

    def _invalidate_text_catalog(self, provider: str) -> None:
        for key in list(self._text_models_cache):
            if key[0] == provider:
                self._text_models_cache.pop(key, None)
        for key in list(self._catalog_tokens):
            if key[0] == provider:
                self._catalog_tokens.pop(key, None)
                self._text_models_loading.discard(key)

    def _fetch_catalog_models(
        self,
        provider: str,
        picker: TextModelPicker,
        force: bool = False,
    ) -> None:
        """Load one provider's chat-model catalog on a worker thread.

        Args:
            provider: A ``TranscriptCleanupProvider`` value.
            picker: Cleanup or Meeting picker that requested the catalog.
            force: Bypass the in-memory cache when true.
        """
        if provider == picker.provider:
            picker._update_credential_status()
        sort = picker.current_sort()
        key = (provider, sort)
        if not force and key in self._text_models_cache:
            models = self._text_models_cache[key]
            self._apply_catalog_to_picker(picker, provider, sort, models, "")
            return
        if key in self._text_models_loading:
            if provider == picker.provider:
                picker.set_loading(True)
            return

        self._text_models_loading.add(key)
        token = object()
        self._catalog_tokens[key] = token
        if provider == picker.provider:
            picker.set_loading(True)
        loaded = _worker_relay().text_models_loaded

        def worker():
            try:
                from services.cleanup.transcript_cleanup import list_cleanup_models

                models = list_cleanup_models(provider, sort=sort)
                error = ""
            except Exception as exc:
                logger.warning("Couldn't list %s text models", provider, exc_info=True)
                models = []
                error = str(exc)
            loaded.emit(provider, sort, models, error, token)

        threading.Thread(
            target=worker,
            name=f"text-models-{provider}",
            daemon=True,
        ).start()

    def _apply_catalog_to_picker(
        self,
        picker: TextModelPicker,
        provider: str,
        sort: str,
        models: list,
        error: str,
    ) -> None:
        """Apply a catalog result to one picker when it still matches."""
        if picker is None or provider != picker.provider:
            return
        provider_loading = any(
            loading_provider == provider
            for loading_provider, _loading_sort in self._text_models_loading
        )
        picker.set_loading(provider_loading)
        if sort != picker.current_sort():
            return
        if error:
            cached = self._text_models_cache.get((provider, sort))
            if cached is not None:
                picker.set_models(cached)
            picker.status_label.setText(f"Couldn't load models: {error}")
            return
        picker.set_models(models)
        picker.status_label.setText(f"{len(models)} models available")

    def _on_text_models_loaded(
        self, provider: str, sort: str, models: list, error: str, token=None
    ) -> None:
        """Apply a provider catalog result on the Qt thread."""
        key = (provider, sort)
        if token is not None and token is not self._catalog_tokens.get(key):
            return
        self._text_models_loading.discard(key)
        if not error:
            self._text_models_cache[key] = models
        text_picker = self.__dict__.get("text_model_picker")
        self._apply_catalog_to_picker(text_picker, provider, sort, models, error)
        self._apply_catalog_to_picker(
            self.__dict__.get("meeting_model_picker"), provider, sort, models, error
        )
        if text_picker is not None and text_picker.provider == provider:
            # A server the user runs reports each model's reasoning control
            # with its catalog.
            self._update_cleanup_reasoning_controls()

    def _show_cleanup_runner(self) -> None:
        """Fit the Cleanup model card to the runner: an agent or an endpoint."""
        provider = self._active_text_provider
        agent = AGENT_SPECS[provider] if provider in TranscriptCleanupProvider.INSTALLED else None
        self.text_model_picker.setVisible(agent is None)
        self.cleanup_model_tile.set_description(
            f"{agent.name} rewrites each dictation. Cleanup profiles use it too."
            if agent is not None else _CLEANUP_ENDPOINT_DESCRIPTION
        )
        self._update_cleanup_reasoning_controls()

    def _update_cleanup_reasoning_controls(self, refill: bool = True) -> None:
        """Offer the levels the card's runner takes, and say what they do.

        ``refill`` False keeps the list, for a choice made in it.
        """
        from services.ai.thinking_levels import LABELS, agent_levels, endpoint_levels
        settings = self._settings_snapshot()
        provider = self._active_text_provider
        if provider in TranscriptCleanupProvider.INSTALLED:
            spec = AGENT_SPECS[provider]
            offered = agent_levels(provider, self._active_text_model)
            note = (f"Sent to {spec.name} as its reasoning effort when the model "
                    "offers that level." if spec.transport == "acp"
                    else f"Sent to {spec.name} as its reasoning effort.")
        else:
            # The API picker may show a choice that isn't saved yet.
            offered = endpoint_levels(
                get_profile(self.text_model_picker.provider, settings),
                self.text_model_picker.model_combo.currentText().strip(),
            )
            note = ("How much the model reasons before it rewrites. Higher is slower."
                    if offered else
                    "This model doesn't take a thinking level, so it uses its provider's default.")
        saved = resolve_transcript_cleanup_reasoning(settings)
        shown = (_fill_thinking_combo(self.cleanup_reasoning_combo, offered, saved)
                 if refill else self.cleanup_reasoning_combo.currentData())
        if offered and shown != saved:
            note += f" Your {LABELS[saved]} setting runs at {LABELS[shown]} here."
        self.cleanup_reasoning_combo.setToolTip(note)
        self.cleanup_reasoning_note.setText(note)

    def _validate_text_model(self, provider: str, model: str) -> bool:
        from services.ai.text_model_catalog import model_spec
        if not model:
            return False
        try:
            model_spec(get_profile(provider, self._settings_snapshot()), model)
            return True
        except ValueError as exc:
            self._say(str(exc))
            return False

    def _on_cleanup_agent_choice(self, choice: str) -> None:
        if choice == BUILTIN:
            self._activate_text_model(self.text_model_picker.provider)
            if self._active_text_provider == self.text_model_picker.provider:
                self._detect_local_servers()
                self._fetch_text_models(self.text_model_picker.provider)
            return
        if choice not in TranscriptCleanupProvider.INSTALLED:
            return
        model = SettingsKey.CLEANUP_MODEL_MEMORY.read(self._settings_snapshot()).get(choice, "")
        self._save_cleanup_agent(choice, model if isinstance(model, str) else "")

    def _on_cleanup_agent_model_chosen(self, agent_id: str, model: str) -> None:
        if agent_id == self._active_text_provider:
            self._save_cleanup_agent(agent_id, model)

    def _save_cleanup_agent(self, agent_id: str, model: str) -> None:
        try:
            def merge(settings: dict) -> None:
                memory = dict(SettingsKey.CLEANUP_MODEL_MEMORY.read(settings))
                previous_provider = SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER.stored(settings)
                previous_model = SettingsKey.TRANSCRIPT_CLEANUP_MODEL.stored(settings)
                if (previous_provider is not None and previous_model is not None
                        and previous_provider not in TranscriptCleanupProvider.INSTALLED):
                    settings[SettingsKey.CLEANUP_ENDPOINT_PROVIDER] = previous_provider
                    memory[previous_provider] = previous_model
                memory[agent_id] = model
                settings[SettingsKey.CLEANUP_MODEL_MEMORY] = memory
                settings[SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER] = agent_id
                settings[SettingsKey.TRANSCRIPT_CLEANUP_MODEL] = model

            settings_manager.mutate_settings(merge)
        except Exception as exc:
            logger.warning("Couldn't set cleanup agent", exc_info=True)
            self._say(f"Couldn't set cleanup agent: {exc}")
            return
        self._active_text_provider = agent_id
        self._active_text_model = model
        self.cleanup_agent_picker.set_saved_models(
            SettingsKey.CLEANUP_MODEL_MEMORY.read(self._settings_snapshot())
        )
        self.cleanup_agent_picker.set_choice(agent_id)
        self._show_cleanup_runner()
        self._say(f"AI cleanup will run through {self.text_summary()}")
        self._refresh_rail_values()

    def _activate_text_model(self, provider: str) -> None:
        if provider != self.text_model_picker.provider:
            return
        model = self.text_model_picker.model_combo.currentText().strip()
        if not self._validate_text_model(provider, model):
            return
        if (
            provider == self._active_text_provider
            and model == self._active_text_model
        ):
            return
        try:
            memory = {**SettingsKey.CLEANUP_MODEL_MEMORY.read(self._settings_snapshot()),
                      provider: model}
            settings_manager.update_settings({
                SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: provider,
                SettingsKey.TRANSCRIPT_CLEANUP_MODEL: model,
                SettingsKey.CLEANUP_MODEL_MEMORY: memory,
                SettingsKey.CLEANUP_ENDPOINT_PROVIDER: provider,
            })
        except Exception as exc:
            logger.error("Couldn't activate text model: %s", exc, exc_info=True)
            self._say(f"Couldn't set text model: {exc}")
            return

        self._active_text_provider = provider
        self._active_text_model = model
        self.text_model_picker.set_active_selection(provider, model)
        self.cleanup_agent_picker.set_choice(BUILTIN)
        self._show_cleanup_runner()
        self._say(f"Text model set to {self.text_summary()}")
        self._refresh_rail_values()

    def _activate_meeting_llm_model(self, provider: str) -> None:
        if provider != self.meeting_model_picker.provider:
            return
        model = self.meeting_model_picker.model_combo.currentText().strip()
        if not self._validate_text_model(provider, model):
            return
        if (
            provider == self._active_meeting_provider
            and model == self._active_meeting_llm_model
        ):
            return
        try:
            memory = {**SettingsKey.MEETING_MODEL_MEMORY.read(self._settings_snapshot()),
                      provider: model}
            settings_manager.update_settings({
                SettingsKey.MEETING_LLM_PROVIDER: provider,
                SettingsKey.MEETING_LLM_MODEL: model,
                SettingsKey.MEETING_MODEL_MEMORY: memory,
            })
        except Exception as exc:
            logger.error("Couldn't activate meeting LLM model: %s", exc, exc_info=True)
            self._say(f"Couldn't set meeting model: {exc}")
            return

        self._active_meeting_provider = provider
        self._active_meeting_llm_model = model
        self.meeting_model_picker.set_active_selection(provider, model)
        self._say(f"Meeting intelligence model set to {self.meeting_text_summary()}")
        self._refresh_rail_values()

    # ---- state loading ----

    def _on_cleanup_reasoning_changed(self, _index: int = 0) -> None:
        try:
            settings_manager.save_setting(
                SettingsKey.TRANSCRIPT_CLEANUP_REASONING,
                self.cleanup_reasoning_combo.currentData(),
            )
        except Exception as exc:
            logger.error("Couldn't save cleanup thinking level: %s", exc, exc_info=True)
            self._say(f"Couldn't save thinking level: {exc}")
            return
        self._update_cleanup_reasoning_controls(refill=False)

    def _load_text_settings(self) -> None:
        settings = self._settings_snapshot()
        provider = resolve_transcript_cleanup_provider(settings)
        model = resolve_transcript_cleanup_model(settings)
        if not isinstance(model, str):
            model = ""
        model = model.strip()

        sort = SettingsKey.TRANSCRIPT_CLEANUP_MODEL_SORT.read(
            settings_manager.load_all_settings())

        self._active_text_provider = provider
        self._active_text_model = model
        if not self._page_is_loading(CLEANUP):
            return
        self.text_model_picker.set_sort(sort)
        self._refresh_picker_profiles()
        installed = provider in TranscriptCleanupProvider.INSTALLED
        endpoint = SettingsKey.CLEANUP_ENDPOINT_PROVIDER.read(settings)
        if get_profile(endpoint, settings) is None:
            endpoint = config.TRANSCRIPT_CLEANUP_PROVIDER
        self.text_model_picker.set_provider(endpoint if installed else provider, "" if installed else model)
        self.text_model_picker.set_active_selection(provider, model)
        memory = dict(SettingsKey.CLEANUP_MODEL_MEMORY.read(settings))
        if installed:
            # The saved model is what runs, whatever the memory last held.
            memory[provider] = model
        self.cleanup_agent_picker.set_saved_models(memory)
        self.cleanup_agent_picker.set_choice(provider if installed else BUILTIN)
        self._show_cleanup_runner()

    def _load_meeting_settings(self) -> None:
        settings = self._settings_snapshot()
        provider = resolve_meeting_llm_provider(settings)
        model = resolve_meeting_llm_model(settings)
        self._active_meeting_provider = provider
        self._active_meeting_llm_model = model
        if self._page_is_loading(MEETING_INTELLIGENCE):
            self._refresh_picker_profiles()
            self.meeting_model_picker.set_provider(provider, model)
            self.meeting_model_picker.set_active_selection(provider, model)
            self._sync_pi_core_availability(settings)
        if self._page_is_loading(MEETING_VOICE):
            separate = resolve_meeting_speech(settings).separate
            blocker = self.meeting_engine_combo.blockSignals(True)
            self.meeting_engine_combo.setCurrentIndex(self.meeting_engine_combo.findData(separate))
            self.meeting_engine_combo.blockSignals(blocker)
            blocker = self.meeting_source_combo.blockSignals(True)
            source = own_meeting_speech(settings).source
            self.meeting_source_combo.setCurrentIndex(self.meeting_source_combo.findData(source))
            self.meeting_source_combo.blockSignals(blocker)
            self._refresh_meeting_source()
            combo = self.meeting_quick_record_combo
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(SettingsKey.MEETING_QUICK_RECORD.read(settings)))
            combo.blockSignals(blocked)
            blocker = self.meeting_language_combo.blockSignals(True)
            language = resolve_meeting_language(settings)
            self.meeting_language_combo.setCurrentIndex(max(0, self.meeting_language_combo.findData(language)))
            self.meeting_language_combo.blockSignals(blocker)
            backend = resolve_meeting_speaker_id_backend(settings)
            blocker = self.meeting_speaker_id_combo.blockSignals(True)
            self.meeting_speaker_id_combo.setCurrentIndex(max(0, self.meeting_speaker_id_combo.findData(backend)))
            self.meeting_speaker_id_combo.blockSignals(blocker)
            self._speaker_id_backend_previous = backend
            self._refresh_speaker_id_status()

    def refresh_engine_selection(self) -> None:
        self._load_engine_and_runtime()
        self._refresh_engine_inventory()
        self._refresh_rail_values()

    def _load_engine_and_runtime(self) -> None:
        settings = self._settings_snapshot()
        if self._page_is_loading(VOICE_MODEL):
            try:
                model_value = settings_manager.load_model_selection()
            except Exception:
                logger.warning("Could not load the voice model selection; showing the default",
                               exc_info=True)
                model_value = config.DEFAULT_BACKEND
            blocker = self.engine_combo.blockSignals(True)
            if remote_invite.is_client_only_edition():
                effective = model_value if model_value in ("remote", "api") else "remote"
                index = self.engine_combo.findData(effective)
                self.engine_combo.setCurrentIndex(max(0, index))
            else:
                index = ensure_backend_item(self.engine_combo, model_value)
                if index < 0:
                    index = ensure_backend_item(self.engine_combo, config.DEFAULT_BACKEND)
                self.engine_combo.setCurrentIndex(max(0, index))
            self.engine_combo.blockSignals(blocker)
            self._refresh_client_host_card()
            self._update_engine_caption()
            self._update_ondemand_whisper_enabled()
            self.api_server.refresh()
        if self._page_is_loading(RUNTIME):
            device = SettingsKey.WHISPER_DEVICE.read(settings)
            compute = SettingsKey.WHISPER_COMPUTE_TYPE.read(settings)
            if self.device_combo.findData(str(device)) < 0:
                device = "auto"
            blocker = self.device_combo.blockSignals(True)
            self.device_combo.setCurrentIndex(self.device_combo.findData(str(device)))
            self.device_combo.blockSignals(blocker)
            blocker = self.compute_combo.blockSignals(True)
            if self.compute_combo.findText(str(compute)) < 0:
                self.compute_combo.addItem(str(compute))
            self.compute_combo.setCurrentText(str(compute))
            self.compute_combo.blockSignals(blocker)
        self._refresh_meeting_runtime_label()

    def _update_engine_caption(self) -> None:
        value = self.engine_combo.currentData() or "local_whisper"
        from services.local_asr.catalog import BACKENDS, DEFAULT_MODELS, MODELS
        if value in BACKENDS:
            caption = MODELS[DEFAULT_MODELS[value]].purpose + ". Runs locally."
        else:
            caption = _ENGINE_CAPTIONS.get(value, "")
        display_name = _display_name_for_backend(value)
        tip = backend_picker_tooltip(display_name)
        if tip != display_name:
            caption += " " + tip
        self.engine_caption.setText(caption)

    def _refresh_client_host_card(self) -> None:
        if VOICE_MODEL not in self._built:
            return
        client_only = remote_invite.is_client_only_edition()
        self.client_host_card.setVisible(client_only)
        if not client_only:
            return
        service = getattr(self._host, "_remote_service", None)
        pairing = service.client_pairing() if service is not None and hasattr(service, "client_pairing") else None
        if pairing is None:
            pairing = self._remote_pairing()
        if pairing is not None:
            self.client_host_card.title_label.setText(f"Powered by {pairing.host_name}")
            self.client_host_card.set_description(
                f"Speech recognition runs on {pairing.host_name} ({pairing.address}). "
                "Cloud API fallback remains available below."
            )
            self.client_manage_host_button.setText("Manage host models")
        else:
            self.client_host_card.title_label.setText("Powered by your OpenWhisper Host")
            self.client_host_card.set_description(
                "Pair with an OpenWhisper Host in Remote engine to use its GPU and speech models, "
                "or choose API below for a cloud speech endpoint."
            )
            self.client_manage_host_button.setText("Connect to a Host")

    def _update_ondemand_whisper_enabled(self) -> None:
        client_only = remote_invite.is_client_only_edition()
        backend = self.engine_combo.currentData()
        if client_only:
            self.ondemand_whisper_picker.setEnabled(False)
            self.ondemand_whisper_field.setVisible(False)
            self.speech_controls.setVisible(False)
            self.speech_download_button.setVisible(False)
            self.api_server.setVisible(backend == "api")
            self.dictation_languages_field.setVisible(False)
            self.engine_inventory_title.setVisible(False)
            self.engine_inventory_row.setVisible(False)
            self.voice_local_footnote.setVisible(False)
            return
        is_local = backend == "local_whisper"
        self.ondemand_whisper_picker.setEnabled(is_local)
        self.ondemand_whisper_field.setVisible(is_local)
        from services.local_asr.catalog import BACKENDS
        is_speech = backend in BACKENDS
        self.speech_controls.setVisible(is_speech)
        self.speech_download_button.setVisible(is_speech)
        if is_speech:
            self.speech_controls.set_backend(backend)
        self.api_server.setVisible(backend == "api")
        self.dictation_languages.set_backend(backend)
        # Neither engine keeps anything on this computer.
        on_this_computer = backend not in ("api", "remote")
        self.engine_inventory_title.setVisible(on_this_computer)
        self.engine_inventory_row.setVisible(on_this_computer)

    def _engine_filter(self) -> str:
        """Downloads backend filter for the selected recording engine."""
        backend = self.engine_combo.currentData() or WHISPER_FILTER
        return "" if backend in ("api", "remote") else backend

    def _refresh_engine_inventory(self) -> None:
        """Say what the selected engine has on this computer."""
        if VOICE_MODEL not in self._built:
            return
        backend = self.engine_combo.currentData() or WHISPER_FILTER
        if backend in ("api", "remote"):
            self.engine_inventory_label.setText("")
            return
        try:
            if backend == WHISPER_FILTER:
                repos = {
                    resolve_model_repo(name)
                    for name in config.WHISPER_MODEL_CHOICES
                    if name != "auto"
                }
                present = sum(1 for repo in repos if repo in self._cached)
                custom = custom_models(self._settings_snapshot())
                present += sum(custom_model_cache_info(name) is not None for name in custom)
                text = f"{present} of {len(repos) + len(custom)} Whisper models on this computer."
            else:
                from services.local_asr.cache import is_cached
                from services.local_asr.catalog import (
                    BACKENDS,
                    MODELS,
                    selected_device,
                )
                keys = [key for key, model in MODELS.items() if model.backend == backend]
                present = sum(1 for key in keys if is_cached(key))
                noun = "model" if len(keys) == 1 else "models"
                text = (
                    f"{present} of {len(keys)} {BACKENDS[backend]} {noun} on this "
                    "computer"
                )
                key = (backend, selected_device(backend, self._settings_snapshot()))
                self._engine_inventory_prefix = text
                text += self._engine_runtime_labels.get(key, ".")
                self._engine_inventory_label_key = key
                self.engine_inventory_label.setText(text)
                if key not in self._engine_runtime_pending:
                    token = self._engine_runtime_pending[key] = next(_tokens)
                    checked = _worker_relay().engine_runtime_checked
                    if self._background_cache_scan:
                        threading.Thread(
                            target=_check_engine_runtime,
                            args=(key, token, checked),
                            name="settings-engine-runtime",
                            daemon=True,
                        ).start()
                    else:
                        _check_engine_runtime(key, token, checked)
                return
        except Exception:
            logger.debug("Engine inventory lookup failed", exc_info=True)
            text = "Open Models & engines to see which models are on this computer."
        self.engine_inventory_label.setText(text)

    def _on_engine_runtime_checked(
        self, key: tuple[str, str], label: str, token: int
    ) -> None:
        if self._engine_runtime_pending.get(key) != token:
            return  # Another Settings window asked.
        del self._engine_runtime_pending[key]
        self._engine_runtime_labels[key] = label
        if (
            self.engine_combo.currentData() == key[0]
            and self._engine_inventory_label_key == key
        ):
            self.engine_inventory_label.setText(self._engine_inventory_prefix + label)

    def _refresh_meeting_runtime_label(self) -> None:
        if MEETING_VOICE not in self._built:
            return
        speech = self._meeting_speech()
        if speech.source == "remote":
            from services.remote_asr.settings import load_client_pairing
            pairing = load_client_pairing(self._settings_snapshot())
            host = pairing.host_name if pairing else "your paired computer"
            manage = ("Configure remote engine" if speech.separate
                      else "Dictation → Remote engine")
            self.meeting_runtime_label.setText(
                ("" if speech.separate else "Dictation uses the Remote computer, so meetings do too. ")
                + f"Microphone and system audio are sent to {host} over an encrypted connection. "
                "Recordings and transcripts are saved on this computer. Uses the host's "
                f"selected meeting-capable model and device; change them in {manage} "
                "→ Manage host models. Changes there affect all connected clients. "
                "If disconnected, recording continues here and transcription retries. "
                "Speaker identification and AI insights have separate settings."
            )
            return
        if not speech.separate:
            uses = speech.note or f"Meetings use {meeting_model_label(speech.model)}, the same as dictation."
            self.meeting_runtime_label.setText(
                f"{uses} Change the dictation engine on Dictation → Voice model."
            )
            return
        from services.local_asr.catalog import MODELS, selected_device
        model = speech.model
        if model in MODELS:
            device = DEVICE_LABELS[selected_device(MODELS[model].backend, self._settings_snapshot())]
            self.meeting_runtime_label.setText(
                f"Uses {MODELS[model].label} with its {device} device preference. "
                "Set its device or install its runtime and model in Models & storage → Models & engines."
            )
            return
        settings = self._settings_snapshot()
        device = SettingsKey.WHISPER_DEVICE.read(settings)
        device = DEVICE_LABELS.get(device, device)
        compute = SettingsKey.WHISPER_COMPUTE_TYPE.read(settings)
        self.meeting_runtime_label.setText(
            f"Device and quantization come from Models & storage → Models & engines "
            f"({device} · {compute}) and are shared with dictation's Local "
            "Whisper."
        )

    def _refresh_speaker_id_status(self) -> None:
        if MEETING_VOICE not in self._built:
            return
        backend = self.meeting_speaker_id_combo.currentData()
        if backend != MeetingSpeakerIdBackend.LOCAL:
            self.speaker_model_download.setVisible(False)
        if backend == remote_invite.REMOTE_HOST_PROVIDER:
            pairing = self._remote_pairing()
            host = pairing.host_name if pairing else "your paired host"
            self.speaker_id_status.setText(
                f"Speaker embeddings run on {host} when Meeting AI & Speaker ID is enabled there. "
                "No local ONNX runtime or speaker model is downloaded on this computer."
            )
            return
        if backend == MeetingSpeakerIdBackend.OFF:
            self.speaker_id_status.setText(
                "Channel labels only: microphone is Me, system audio is "
                "Others. No on-device model and no audio upload."
            )
            return
        if backend == MeetingSpeakerIdBackend.OPENAI:
            self.speaker_id_status.setText(
                "Uploads system audio after End and relabels speakers on the "
                "saved transcript. Requires an OpenAI API key (Settings → App → API "
                "keys). This speaker pass does not upload microphone audio. OpenAI "
                "retires the model this uses (gpt-4o-transcribe-diarize) on "
                "February 26, 2027; after that, on-device labels are used."
            )
            return
        status, offer_download = self._local_speaker_model_status()
        self.speaker_id_status.setText(
            f"{status} Speakers are told apart on system audio only, so "
            "everyone sharing your microphone is Me."
        )
        self.speaker_model_download.setVisible(offer_download)

    def _local_speaker_model_status(self) -> tuple[str, bool]:
        """Where the on-device model stands, and whether to offer Download now."""
        # The model is not a Downloads component: the first meeting that
        # needs it fetches it into a per-user cache (ensure_speaker_model).
        if self._speaker_download_token:
            return ("Downloading on-device WeSpeaker (voxceleb_resnet34_LM.onnx, "
                    "about 26 MB) from Hugging Face…"), False
        if speaker_model_path():
            return ("On-device WeSpeaker (voxceleb_resnet34_LM.onnx) is ready on "
                    "this computer."), False
        blocked = speaker_model_download_blocked()
        if blocked:
            return f"{blocked} Meetings use Me/Others channel labels.", False
        error = speaker_model_error()
        if error:
            return (f"The last download failed. {error} Meetings use Me/Others "
                    "channel labels until it downloads."), True
        return ("On-device WeSpeaker (voxceleb_resnet34_LM.onnx, about 26 MB) "
                "downloads from Hugging Face when your next meeting starts, or "
                "now with Download now."), True

    def _download_speaker_model(self) -> None:
        token = self._speaker_download_token = next(_tokens)
        downloaded = _worker_relay().speaker_model_downloaded
        self._refresh_speaker_id_status()

        def download():
            try:
                from services.update.components import ensure_speaker_model

                ensure_speaker_model()
            except Exception:
                # ensure_speaker_model keeps the reason for the status line.
                logger.debug("Speaker model download failed", exc_info=True)
            downloaded.emit(token)

        threading.Thread(target=download, name="speaker-model-download",
                         daemon=True).start()

    def _on_speaker_model_downloaded(self, token: int) -> None:
        if token != self._speaker_download_token:
            return
        self._speaker_download_token = 0
        self._refresh_speaker_id_status()

    # ---- refresh ----

    def _sync_pi_core_availability(self, settings: Optional[dict] = None) -> None:
        """Refresh the Pi item and who runs AI insights from settings.

        Settings is non-modal and cached, so ``_pi_payload_available`` cannot
        stay as the value computed in ``__init__``. While an installed agent
        is chosen, the Agent core combo holds the built-in core OpenWhisper
        would return to.
        """
        self._pi_payload_available = meeting_agent_payload_dir() is not None
        self._opencode_payload_available = meeting_agent_payload_dir("opencode") is not None
        combo = self.__dict__.get("meeting_agent_core_combo")
        if combo is None:
            return
        combo.setItemText(0, self._pi_label())
        model = combo.model()
        item = model.item(0) if hasattr(model, "item") else None
        if item is not None:
            item.setEnabled(self._pi_payload_available)
        oc_index = combo.findData(MeetingAgentCore.OPENCODE)
        combo.setItemText(oc_index, self._opencode_label())
        oc_item = model.item(oc_index) if hasattr(model, "item") else None
        if oc_item is not None:
            oc_item.setEnabled(self._opencode_payload_available)
        snapshot = settings if settings is not None else self._settings_snapshot()
        core = resolve_meeting_agent_core(snapshot)
        builtin = core
        if core in MeetingAgentCore.INSTALLED or core in (
            MeetingAgentCore.NONE,
            MeetingAgentCore.EXTERNAL_MCP,
        ):
            builtin = combo.currentData() or MeetingAgentCore.PI
        core_index = combo.findData(builtin)
        blocker = combo.blockSignals(True)
        combo.setCurrentIndex(max(0, core_index))
        combo.blockSignals(blocker)
        self.meeting_agent_picker.set_saved_models(resolve_meeting_agent_models(snapshot))
        self._apply_meeting_agent_choice(core)
        backup = self.meeting_backup_agent_combo
        blocker = backup.blockSignals(True)
        backup.setCurrentIndex(max(0, backup.findData(resolve_meeting_backup_agent(snapshot))))
        backup.blockSignals(blocker)

    def refresh_component_state(self) -> None:
        """Re-read component install state these pages report on."""
        self._sync_pi_core_availability()
        self._refresh_speaker_id_status()
        self._refresh_engine_inventory()

    def refresh(self, scan: bool = True) -> None:
        """Reload every assignment, then the model cache it depends on.

        Args:
            scan: Rescan the model cache. Without it, the last shared scan is
                reused, so loading a hidden window never touches the disk.
        """
        self._load_text_settings()
        self._load_meeting_settings()
        self._load_engine_and_runtime()
        if remote_invite.is_client_only_edition():
            self._refresh_rail_values()
            return
        if not self._background_cache_scan:
            self._refresh_cached_model_state(
                scan_cached_models(max_age_seconds=30.0)
            )
            return

        self._refresh_cached_model_state(peek_cached_models() or {})
        if not scan:
            return
        generation = self._cache_scan_generation = next(_tokens)
        # Bound here: the worker must not reach back into Settings.
        scan_cache = scan_cached_models
        finished = _worker_relay().cache_scan_finished

        def load() -> None:
            finished.emit(generation, scan_cache(max_age_seconds=30.0))

        threading.Thread(
            target=load,
            name="settings-models-cache-scan",
            daemon=True,
        ).start()

    def _on_cache_scan_finished(self, generation: int, cached) -> None:
        if generation != self._cache_scan_generation:
            return
        self._refresh_cached_model_state(dict(cached or {}))

    def _refresh_cached_model_state(
        self,
        cached: Dict[str, CachedModelInfo],
    ) -> None:
        self._cached = dict(cached)
        settings = self._settings_snapshot()
        active_model = SettingsKey.WHISPER_MODEL.read(settings_manager.load_all_settings())
        custom = custom_models(settings)
        if active_model not in [*config.WHISPER_MODEL_CHOICES, *custom]:
            active_model = config.DEFAULT_WHISPER_MODEL
        # The picker holds the meetings' own model, shown or not.
        meeting_model = own_meeting_speech(settings).model
        loaded_model = self._get_loaded_model() if self._get_loaded_model else None

        if self._page_is_loading(VOICE_MODEL):
            self.ondemand_whisper_picker.set_options(cached, active_model, resolved=loaded_model, custom=custom)
            self._update_ondemand_whisper_enabled()
        if self._page_is_loading(MEETING_VOICE):
            self.meeting_whisper_picker.set_options(cached, meeting_model, custom=custom)
        self._refresh_engine_inventory()
        self._refresh_rail_values()

    def set_downloading(self, model_name: str) -> None:
        self.refresh()

    def set_download_progress(self, model_name: str, done: int, total: int) -> None:
        return

    def finish_download(self, model_name: str, success: bool) -> None:
        self.refresh()

    # ---- summaries read by the host (rail, AI cleanup, Overview) ----

    @property
    def active_text_provider(self) -> str:
        return self._active_text_provider

    def voice_summary(self) -> str:
        """The dictation engine and model, as the rail shows it."""
        engine_value = self._engine_value()
        if engine_value == "local_whisper":
            if VOICE_MODEL in self._built:
                model = self.ondemand_whisper_picker.current_model()
            else:
                model = SettingsKey.WHISPER_MODEL.read(self._settings_snapshot())
            return f"Local Whisper · {model}"
        if engine_value == "api":
            from services.speech import speech_endpoints

            settings = self._settings_snapshot()
            endpoint = speech_endpoints.selected_endpoint(settings)
            return f"{endpoint.name} · {speech_endpoints.endpoint_model(endpoint, settings)}"
        if engine_value == "remote":
            pairing = self._remote_pairing()
            return f"Remote · {pairing.host_name}" if pairing else "Remote · not paired"
        if VOICE_MODEL in self._built:
            return self.speech_controls.model_combo.currentText()
        from services.local_asr.catalog import MODELS, selected_model
        model = selected_model(engine_value, self._settings_snapshot())
        return MODELS[model].label if model in MODELS else model

    def voice_detail(self) -> str:
        """Where dictation runs, for the Overview card."""
        engine_value = self._engine_value()
        if engine_value == "api":
            from services.speech import speech_endpoints

            endpoint = speech_endpoints.selected_endpoint(self._settings_snapshot())
            if endpoint.is_local:
                return f"On this computer · {endpoint.name}"
            return f"Sent to {speech_endpoints.destination(endpoint)} for transcription"
        if engine_value == "remote":
            pairing = self._remote_pairing()
            if pairing is None:
                return "Pair with a host in Remote engine"
            return f"Sent to {pairing.host_name} on your network"
        if engine_value == "local_whisper":
            device = SettingsKey.WHISPER_DEVICE.read(self._settings_snapshot())
            return f"On this computer · {device}"
        from services.local_asr.catalog import selected_device
        return f"On this computer · {selected_device(engine_value, self._settings_snapshot())}"

    def voice_is_remote(self) -> bool:
        """True when dictation audio leaves this computer."""
        return self._engine_value() == "remote" or self.voice_is_cloud()

    def voice_is_cloud(self) -> bool:
        """True when dictation audio goes to an API server off this computer."""
        if self._engine_value() != "api":
            return False
        from services.speech import speech_endpoints

        return not speech_endpoints.selected_endpoint(self._settings_snapshot()).is_local

    @staticmethod
    def _remote_pairing():
        from services.remote_asr.settings import load_client_pairing

        try:
            return load_client_pairing()
        except Exception:
            logger.warning("Could not load the remote engine pairing", exc_info=True)
            return None

    def text_summary(self) -> str:
        provider = profile_display_name(
            self._active_text_provider, self._settings_snapshot()
        )
        return f"{provider} · {self._active_text_model or 'default model'}"

    def meeting_model_label(self) -> str:
        speech = self._meeting_speech()
        if speech.source == "remote":
            return "Remote computer"
        from services.local_asr.catalog import MODELS
        model = speech.model
        if speech.separate and MEETING_VOICE in self._built:
            model = self.meeting_whisper_picker.current_model()
        return MODELS[model].label if model in MODELS else model

    def _meeting_language_value(self):
        """The meeting language on the page once it's built, else the saved one."""
        if MEETING_VOICE in self._built:
            return self.meeting_language_combo.currentData()
        return resolve_meeting_language(self._settings_snapshot())

    def meeting_voice_summary(self) -> str:
        language = meeting_language_label(self._meeting_language_value())
        return f"{self.meeting_model_label()} · {language}"

    def meeting_voice_detail(self) -> str:
        language = meeting_language_label(self._meeting_language_value())
        if MEETING_VOICE in self._built:
            backend = self.meeting_speaker_id_combo.currentData()
        else:
            backend = resolve_meeting_speaker_id_backend(self._settings_snapshot())
        speakers = speaker_id_label(backend)
        detail = f"{language} · {speakers}"
        if self._meeting_source() == "remote":
            detail += " · audio sent to paired host"
        return detail

    def speaker_id_is_remote(self) -> bool:
        return resolve_meeting_speaker_id_backend(self._settings_snapshot()) == MeetingSpeakerIdBackend.OPENAI

    def meeting_agent_core(self) -> str:
        """The saved ``MeetingAgentCore``: a packaged SDK or an installed agent."""
        return resolve_meeting_agent_core(self._settings_snapshot())

    def meeting_agent_is_installed(self) -> bool:
        """True when an installed coding agent runs AI insights."""
        return self.meeting_agent_core() in MeetingAgentCore.INSTALLED

    def meeting_text_summary(self) -> str:
        """Who runs AI insights, as the rail shows it."""
        settings = self._settings_snapshot()
        core = resolve_meeting_agent_core(settings)
        if core == MeetingAgentCore.NONE:
            return "Off · pulses & MCP"
        if core == MeetingAgentCore.EXTERNAL_MCP:
            return "External MCP agent"
        if core in MeetingAgentCore.INSTALLED:
            scanned = self.meeting_agent_picker.agents() if MEETING_INTELLIGENCE in self._built else None
            if scanned is not None:
                name = installed_agents.AGENT_SPECS[core].name
                agent = scanned.get(core)
                if agent is None:
                    return f"{name} · not installed"
                if agent.problem:
                    return f"{name} · update needed"
                if agent.signed_in is False:
                    return f"{name} · sign in needed"
            return installed_agents.describe_choice(
                core, resolve_meeting_agent_model(core, settings)
            )
        provider = profile_display_name(self._active_meeting_provider, settings)
        return f"{provider} · {self._active_meeting_llm_model}"

    def meeting_intelligence_overview(self) -> tuple:
        """``(value, detail)`` for the Overview's Meeting intelligence card."""
        settings = self._settings_snapshot()
        core = resolve_meeting_agent_core(settings)
        if core == MeetingAgentCore.NONE:
            return "Off", "Pulses & MCP agents only"
        if core == MeetingAgentCore.EXTERNAL_MCP:
            return "External MCP agent", "Connected over OpenWhisper MCP"
        if core in MeetingAgentCore.INSTALLED:
            model = resolve_meeting_agent_model(core, settings)
            name = installed_agents.AGENT_SPECS[core].name
            agent = self.meeting_agent_picker.agent(core) if MEETING_INTELLIGENCE in self._built else None
            account = agent.account if agent is not None else ""
            detail = f"{name} · your {account} sign-in" if account else f"{name} · your sign-in"
            return installed_agents.model_display_name(core, model), detail
        provider = profile_display_name(self._active_meeting_provider, settings)
        return (
            self._active_meeting_llm_model,
            f"{provider} · {self.meeting_agent_core_label()}",
        )

    def meeting_intelligence_is_remote(self, provider_is_remote: Callable[[str], bool]) -> bool:
        """Whether AI insights send transcript text off this computer.

        An installed or external MCP agent sends it to whichever provider it
        signs in to, which OpenWhisper cannot see, so it counts as leaving.
        """
        core = self.meeting_agent_core()
        if core == MeetingAgentCore.NONE:
            return False
        if self.meeting_agent_is_installed() or core == MeetingAgentCore.EXTERNAL_MCP:
            return True
        return provider_is_remote(self._active_meeting_provider)

    def meeting_agent_core_label(self) -> str:
        core = self.meeting_agent_core()
        if core in (MeetingAgentCore.NONE, MeetingAgentCore.EXTERNAL_MCP) or self.meeting_agent_is_installed():
            return agent_core_label(core)
        if MEETING_INTELLIGENCE in self._built:
            core = self.meeting_agent_core_combo.currentData()
        return agent_core_label(core)

    def runtime_summary(self) -> str:
        settings = self._settings_snapshot()
        if RUNTIME in self._built:
            device = self.device_combo.currentText()
            compute = self.compute_combo.currentText()
        else:
            device = SettingsKey.WHISPER_DEVICE.read(settings)
            device = DEVICE_LABELS.get(device, device)
            compute = SettingsKey.WHISPER_COMPUTE_TYPE.read(settings)
        return f"{device} · {compute}"

    def _refresh_rail_values(self) -> None:
        """Mirror each model destination's current assignment into the rail."""
        self.rail.set_value(VOICE_MODEL, self.voice_summary())
        self.rail.set_value(MEETING_VOICE, self.meeting_voice_summary())
        self.rail.set_value(MEETING_INTELLIGENCE, self.meeting_text_summary())
        if RUNTIME in self.rail.keys():
            self.rail.set_value(RUNTIME, self.runtime_summary())
        self.assignments_changed.emit()
