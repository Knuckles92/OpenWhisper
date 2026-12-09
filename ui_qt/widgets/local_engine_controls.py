"""Local speech fields that persist settings and request controller reloads.

Also the "Languages I dictate in" field, which only saves the dictation
language list and never reloads the engine.
"""
import logging
import sys

from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtCore import QPoint, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QFont

from config import config
from services.speech import dictation_language
from services.settings import SettingsKey, TranscriptStyle, settings_manager
from services.local_asr.languages import (
    LANGUAGE_LABELS,
    model_language_choices,
    selected_language,
)
from ui_qt.utils.icons import design_icon
from ui_qt.utils.restyle import repolish, set_style_property
from ui_qt.widgets.buttons import Button, neutral_button
from ui_qt.widgets.engine_field import engine_combo, engine_field, set_device_choices
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

_BACKEND_ROLE = Qt.ItemDataRole.UserRole + 1
_HEADER_ROLE = Qt.ItemDataRole.UserRole + 2

_MODEL_HELP = (
    "The speech model turns audio into text. Models are grouped by family and "
    "filtered to what can run on this computer. Larger models generally improve "
    "accuracy but need more memory and processing time."
)
_ENGINE_HELP = (
    "The local inference engine executing this model (such as transcribe.cpp, "
    "NeMo-Speech, MLX, or faster-whisper). Auto-filled for single-engine models; "
    "opens as a selector when a model supports multiple engines on this computer."
)
_DEVICE_HELP = (
    "Choose the hardware used for transcription. Auto picks an available GPU "
    "and falls back to CPU. GPU uses your graphics card (Vulkan for transcribe.cpp, "
    "CUDA/Metal for NeMo-Speech and Whisper). CPU uses your main processor. "
    "Moonshine runs on CPU only."
)
_QUANT_HELP = (
    "Controls how Whisper stores and calculates model numbers. Start with Auto. "
    "int8 uses less memory; float16 is suited to GPUs; float32 uses more memory. "
    "Lower precision may affect accuracy."
)
_LANGUAGE_HELP = (
    "Choose a language supported by this model, or Auto for language detection. "
    "Coverage and accuracy vary by model; this transcribes rather than translates."
)
_STYLE_HELP = (
    "How the model writes what it hears. Verbatim keeps every word as spoken. "
    "Clean leaves out filler words and repeated words. Cohere Transcribe "
    "offers the choice; it applies to dictation, files and meetings."
)
_VOICE_MODEL_LINK = ("Open Settings → Voice model", "ondemand")
_DOWNLOADS_LINK = ("Open Settings → Models & engines", "downloads")


def show_download_sizes(combo) -> None:
    """Give each model its download size as a tooltip.

    Only the tooltip: the item text is the model id that settings store and
    ``set_values`` finds again.
    """
    from services.speech.model_catalog import MODEL_DOWNLOAD_SIZE_MB, format_download_mb

    for index in range(combo.count()):
        if combo.itemData(index, _HEADER_ROLE):
            continue
        key = combo.itemData(index) or combo.itemText(index)
        size_mb = MODEL_DOWNLOAD_SIZE_MB.get(key)
        combo.setItemData(
            index,
            f"About {format_download_mb(size_mb).lstrip('~')} download" if size_mb else None,
            Qt.ItemDataRole.ToolTipRole,
        )


def _add_group_header(combo, title: str) -> None:
    """Insert a non-selectable family header row into ``combo``."""
    combo.addItem(title, None)
    idx = combo.count() - 1
    combo.setItemData(idx, True, _HEADER_ROLE)
    model = combo.model()
    item = model.item(idx) if hasattr(model, "item") else None
    if item is not None:
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        font = QFont(item.font())
        font.setBold(True)
        font.setPointSize(max(8, font.pointSize() - 1))
        item.setFont(font)


class LocalEngineControls(QWidget):
    """The Model / Device / Quant / Language / Style columns of the engine card's field row.

    Persists changes to settings and emits ``engine_settings_changed`` so the
    controller can reload the backend. Instantiate one per tab and keep them in
    sync via :meth:`set_values`, which blocks signals during the update.

    When ``unified=True`` (used in the main window's engine card), ``model_combo``
    lists every local model supported on this computer grouped by model family
    (Parakeet, Whisper, Qwen3-ASR, Nemotron, Moonshine), and switching to a
    model owned by another backend emits ``backend_changed(backend_id)``.

    With ``dictation`` (Voice model, Quick Record), the Language field steps
    aside while "Languages I dictate in" sets the dictation language, so the
    page shows one language control. Upload File keeps it: files always use
    the engine's language.

    Style shows only for a model that writes a clean transcript as well as a
    verbatim one. It is read by each decode, so changing it saves the choice
    and reloads nothing.
    """

    #: Emitted after a *user-initiated* change has been persisted to settings.
    engine_settings_changed = pyqtSignal()
    #: Emitted in unified mode when the user picks a model from a different backend.
    backend_changed = pyqtSignal(str)
    help_requested = pyqtSignal(str)

    COMPUTE_CHOICES = ["auto", "float16", "float32", "int8"]

    def __init__(self, parent=None, *, dictation: bool = False, unified: bool = False):
        super().__init__(parent)
        self._dictation = dictation
        self._unified = unified
        self._backend = "local_whisper"
        self._setup_ui()
        self.load_from_settings()
        self._connect_signals()

    def _setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8 if self._unified else 10)

        self.model_combo = engine_combo(
            () if self._unified else config.WHISPER_MODEL_CHOICES,
            primary=self._unified,
        )
        if not self._unified:
            show_download_sizes(self.model_combo)
        self.engine_combo = engine_combo(())
        # CUDA is unavailable on macOS (no Metal backend in faster-whisper).
        device_choices = (
            ["auto", "cpu"] if sys.platform == "darwin" else ["auto", "cuda", "cpu"]
        )
        self.device_combo = engine_combo(())
        set_device_choices(self.device_combo, device_choices)
        self.compute_combo = engine_combo(self.COMPUTE_CHOICES)
        self.language_combo = engine_combo(())

        on_help = self.help_requested.emit
        self._model_stretch = 3 if self._unified else 2
        layout.addWidget(engine_field("Model", self.model_combo, _MODEL_HELP,
                                      [_VOICE_MODEL_LINK, _DOWNLOADS_LINK], on_help),
                         stretch=self._model_stretch)
        self.engine_field = engine_field("Engine", self.engine_combo, _ENGINE_HELP,
                                         [_DOWNLOADS_LINK], on_help)
        layout.addWidget(self.engine_field, stretch=1)
        if not self._unified:
            self.engine_field.hide()
        layout.addWidget(engine_field("Device", self.device_combo, _DEVICE_HELP,
                                      [_VOICE_MODEL_LINK], on_help), stretch=1)
        layout.addWidget(engine_field("Quant", self.compute_combo, _QUANT_HELP,
                                      [_VOICE_MODEL_LINK], on_help), stretch=1)
        self.language_field = engine_field("Language", self.language_combo, _LANGUAGE_HELP,
                                           [_VOICE_MODEL_LINK], on_help)
        layout.addWidget(self.language_field, stretch=1)
        self.language_field.hide()
        self.style_combo = engine_combo(())
        for value, label in TranscriptStyle.CHOICES:
            self.style_combo.addItem(label, value)
        self.style_field = engine_field("Style", self.style_combo, _STYLE_HELP,
                                        [_VOICE_MODEL_LINK], on_help)
        layout.addWidget(self.style_field, stretch=1)
        self.style_field.hide()

    def _connect_signals(self):
        self.model_combo.currentIndexChanged.connect(self._on_model_index_changed)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_index_changed)
        self.device_combo.currentTextChanged.connect(self._on_changed)
        self.compute_combo.currentTextChanged.connect(self._on_changed)
        self.language_combo.currentTextChanged.connect(self._on_changed)
        self.style_combo.currentIndexChanged.connect(self._on_style_changed)

    def _populate_unified_models(self, active_backend: str, active_model: str, settings: dict) -> None:
        """Fill ``model_combo`` with every local model supported here, grouped by family."""
        from services.local_asr.catalog import (
            MODEL_FAMILIES,
            MODELS,
            WHISPER_BACKEND,
            WHISPER_FAMILY,
            backends_in_family,
            engine_variants,
            family_of,
            model_supported_here,
            supported_families,
        )
        from services.speech.whisper_sources import custom_models
        from ui_qt.widgets.speech_backend_picker import speech_model_picker_label

        self.model_combo.clear()
        families = list(supported_families())
        active_family = family_of(active_backend)
        if active_family not in families and active_family in MODEL_FAMILIES:
            families.append(active_family)

        whisper_choices = [*config.WHISPER_MODEL_CHOICES, *custom_models(settings)]
        if active_backend == WHISPER_BACKEND and active_model and active_model not in whisper_choices:
            whisper_choices.append(active_model)

        seen_canonical: set[str] = set()
        for fam in families:
            entries: list[tuple[str, str, str]] = []
            if fam == WHISPER_FAMILY:
                for name in whisper_choices:
                    entries.append((name, name, WHISPER_BACKEND))
            else:
                for backend_id in backends_in_family(fam):
                    for key, model in MODELS.items():
                        if model.backend != backend_id:
                            continue
                        if not model_supported_here(key) and not (
                            backend_id == active_backend and key == active_model
                        ):
                            continue
                        if model.canonical_id:
                            if model.canonical_id in seen_canonical:
                                continue
                            seen_canonical.add(model.canonical_id)
                            variants = list(engine_variants(key))
                            active_obj = MODELS.get(active_model)
                            if (
                                active_obj is not None
                                and active_obj.canonical_id == model.canonical_id
                                and active_obj not in variants
                            ):
                                variants.append(active_obj)
                            chosen = next(
                                (v for v in variants if v.key == active_model and v.backend == active_backend),
                                next((v for v in variants if v.backend == active_backend), variants[0]),
                            )
                            if len(variants) > 1:
                                clean_label = chosen.label.removesuffix(" (MLX)")
                                entries.append((clean_label, chosen.key, chosen.backend))
                            else:
                                entries.append((speech_model_picker_label(chosen.key), chosen.key, chosen.backend))
                            continue
                        entries.append((speech_model_picker_label(key), key, backend_id))
            if not entries:
                continue
            _add_group_header(self.model_combo, MODEL_FAMILIES[fam])
            for label, key, backend_id in entries:
                self.model_combo.addItem(label, key)
                idx = self.model_combo.count() - 1
                self.model_combo.setItemData(idx, backend_id, _BACKEND_ROLE)

        show_download_sizes(self.model_combo)
        target_index = self._find_model_index(active_backend, active_model)
        if target_index >= 0:
            self.model_combo.setCurrentIndex(target_index)

    def _refresh_engine_combo(self, backend: str, model_key: str | None) -> None:
        """Show the active inference engine, unlocking a selector when >1 engine fits."""
        if not self._unified:
            return
        from config import parakeet_mlx_supported
        from services.local_asr.catalog import (
            BACKENDS,
            WHISPER_BACKEND,
            engine_label,
            engine_variants,
        )

        blocker = self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        if backend not in BACKENDS:
            label = engine_label(WHISPER_BACKEND)
            self.engine_combo.addItem(label, (WHISPER_BACKEND, model_key or ""))
            self.engine_combo.setCurrentIndex(0)
            multi = False
            tip = f"Runs locally via {label}"
        else:
            variants = engine_variants(model_key) if model_key else ()
            if len(variants) > 1:
                for variant in variants:
                    eng_name = engine_label(variant.key, backend=variant.backend)
                    if parakeet_mlx_supported() and variant.backend == "parakeet_mlx":
                        eng_name = f"{eng_name} (recommended)"
                    self.engine_combo.addItem(eng_name, (variant.backend, variant.key))
                target = next(
                    (i for i in range(self.engine_combo.count())
                     if self.engine_combo.itemData(i) == (backend, model_key)),
                    0,
                )
                self.engine_combo.setCurrentIndex(target)
                multi = True
                tip = "Choose which local inference engine runs this model"
            else:
                label = engine_label(model_key or "", backend=backend)
                self.engine_combo.addItem(label, (backend, model_key or ""))
                self.engine_combo.setCurrentIndex(0)
                multi = False
                tip = f"Runs locally via {label}"
        self.engine_combo.blockSignals(blocker)
        self.engine_combo.setEnabled(multi)
        self.engine_combo.setToolTip(tip)
        set_style_property(self.engine_combo, "auto_locked", "false" if multi else "true")
        repolish(self.engine_combo)

    def _on_engine_index_changed(self, index: int) -> None:
        if not self._unified or index < 0:
            return
        payload = self.engine_combo.itemData(index)
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        chosen_backend, chosen_model = payload
        if not chosen_backend:
            return
        from services.local_asr.catalog import BACKENDS

        if chosen_backend in BACKENDS and chosen_model:
            settings = settings_manager.load_all_settings()
            models = dict(SettingsKey.LOCAL_ASR_MODELS.read(settings))
            models[chosen_backend] = chosen_model
            settings_manager.save_setting(SettingsKey.LOCAL_ASR_MODELS, models)
        if chosen_backend != self._backend:
            self.set_backend(chosen_backend)
            self.backend_changed.emit(chosen_backend)
        else:
            self.set_backend(chosen_backend)
            self.engine_settings_changed.emit()

    def _find_model_index(self, backend: str, model_key: str) -> int:
        for index in range(self.model_combo.count()):
            if self.model_combo.itemData(index, _HEADER_ROLE):
                continue
            if (self.model_combo.itemData(index, _BACKEND_ROLE) == backend
                    and self.model_combo.itemData(index) == model_key):
                return index
        return self.model_combo.findData(model_key)

    def _refresh_language_combo(self, backend: str, model_key: str | None, settings: dict) -> None:
        self.language_combo.blockSignals(True)
        stored_lang = SettingsKey.LOCAL_ASR_LANGUAGE.read(settings)
        self.language_combo.clear()
        for code in model_language_choices(model_key, backend):
            self.language_combo.addItem(LANGUAGE_LABELS[code], code)
        language = selected_language(backend, stored_lang, model_name=model_key)
        self.language_combo.setCurrentIndex(max(0, self.language_combo.findData(language)))
        self.language_combo.blockSignals(False)
        self.language_combo.setEnabled(self.language_combo.count() > 1)

    def _refresh_style_field(self, model_key: str | None, settings: dict) -> None:
        """Show Style for a model that writes both styles, with the saved one."""
        from services.local_asr.catalog import MODELS

        model = MODELS.get(model_key) if model_key else None
        shown = model is not None and model.transcript_styles
        self.style_field.setVisible(shown)
        # Five fields total when Style is shown (Model, Engine, Device, Language,
        # Style): give Model equal stretch at narrowest widths so every field
        # stays above FIELD_MINIMUM_WIDTH.
        if shown:
            model_stretch = 1 if self._unified else min(self._model_stretch, 2)
        else:
            model_stretch = self._model_stretch
        self.layout().setStretch(0, model_stretch)
        blocked = self.style_combo.blockSignals(True)
        self.style_combo.setCurrentIndex(
            max(0, self.style_combo.findData(SettingsKey.TRANSCRIPT_STYLE.read(settings))))
        self.style_combo.blockSignals(blocked)

    def _on_style_changed(self, _index: int) -> None:
        settings_manager.save_setting(SettingsKey.TRANSCRIPT_STYLE, self.style_combo.currentData())

    def set_backend(self, backend: str):
        from services.local_asr.catalog import MODELS, BACKENDS, selected_model, selected_device
        self._backend = backend
        settings = settings_manager.load_all_settings()
        self.device_combo.blockSignals(True)
        # No CUDA on a Mac, nor for the Apple-only Parakeet MLX.
        if backend == "moonshine":
            set_device_choices(self.device_combo, ["cpu"])
        elif backend == "parakeet_mlx" or sys.platform == "darwin":
            set_device_choices(self.device_combo, ["auto", "cpu"])
        else:
            set_device_choices(self.device_combo, ["auto", "cuda", "cpu"])
        self.device_combo.blockSignals(False)

        active_model = (
            selected_model(backend, settings)
            if backend in BACKENDS
            else (SettingsKey.WHISPER_MODEL.read(settings) or config.DEFAULT_WHISPER_MODEL)
        )
        self.model_combo.blockSignals(True)
        if self._unified:
            self._populate_unified_models(backend, active_model, settings)
        else:
            self.model_combo.clear()
            if backend in BACKENDS:
                for key, model in MODELS.items():
                    if model.backend == backend:
                        self.model_combo.addItem(model.label, key)
                self.model_combo.setCurrentIndex(self.model_combo.findData(active_model))
            else:
                from services.speech.whisper_sources import custom_models
                self.model_combo.addItems([*config.WHISPER_MODEL_CHOICES,
                                          *custom_models(settings)])
            show_download_sizes(self.model_combo)
        self.model_combo.blockSignals(False)

        if backend in BACKENDS:
            self.device_combo.blockSignals(True)
            # A saved device this computer doesn't offer (CUDA on a Mac) shows Auto.
            self.device_combo.setCurrentIndex(
                max(0, self.device_combo.findData(selected_device(backend, settings))))
            self.device_combo.blockSignals(False)
        self.compute_combo.parentWidget().setVisible(backend not in BACKENDS)
        self._refresh_engine_combo(backend, active_model)
        self.sync_language_field()
        self._refresh_language_combo(backend, active_model if backend in BACKENDS else None, settings)
        self._refresh_style_field(active_model if backend in BACKENDS else None, settings)
        self.device_combo.setEnabled(backend != "moonshine")
        if backend not in BACKENDS:
            self.set_values(
                active_model,
                SettingsKey.WHISPER_DEVICE.read(settings),
                SettingsKey.WHISPER_COMPUTE_TYPE.read(settings),
            )

    def sync_language_field(self) -> None:
        """Show the Language field unless the dictation languages decide instead."""
        from services.local_asr.catalog import BACKENDS

        backend = getattr(self, "_backend", "local_whisper")
        shown = backend in BACKENDS
        if shown and self._dictation:
            settings = settings_manager.load_all_settings()
            settings[SettingsKey.SELECTED_MODEL] = backend
            # A one-language engine hides the chips and keeps its own field.
            shown = (not dictation_language.job_language(settings)
                     or bool(dictation_language.single_language_reason(settings)))
        self.language_field.setVisible(shown)

    def _on_model_index_changed(self, index: int):
        if index < 0 or self.model_combo.itemData(index, _HEADER_ROLE):
            return
        if self._unified:
            from services.local_asr.catalog import BACKENDS

            chosen_backend = self.model_combo.itemData(index, _BACKEND_ROLE)
            chosen_model = self.model_combo.itemData(index) or self.model_combo.currentText()
            if chosen_backend and chosen_backend != self._backend:
                if chosen_backend in BACKENDS:
                    settings = settings_manager.load_all_settings()
                    models = dict(SettingsKey.LOCAL_ASR_MODELS.read(settings))
                    models[chosen_backend] = chosen_model
                    settings_manager.save_setting(SettingsKey.LOCAL_ASR_MODELS, models)
                else:
                    settings_manager.save_setting(SettingsKey.WHISPER_MODEL, chosen_model)
                self.set_backend(chosen_backend)
                self.backend_changed.emit(chosen_backend)
                return
        self._on_changed(self.model_combo.currentText())

    def _on_changed(self, _value: str):
        from services.local_asr.catalog import BACKENDS
        backend = getattr(self, "_backend", "local_whisper")
        if backend in BACKENDS:
            settings = settings_manager.load_all_settings()
            models = dict(SettingsKey.LOCAL_ASR_MODELS.read(settings))
            devices = dict(SettingsKey.LOCAL_ASR_DEVICES.read(settings))
            model_key = self.model_combo.currentData()
            models[backend] = model_key
            devices[backend] = self.device_combo.currentData()
            self._refresh_engine_combo(backend, model_key)
            self._refresh_language_combo(backend, model_key, {
                **settings,
                SettingsKey.LOCAL_ASR_LANGUAGE: self.language_combo.currentData(),
            })
            self._refresh_style_field(model_key, settings)
            lang_code = selected_language(
                backend, self.language_combo.currentData(), model_name=model_key
            )
            settings_manager.update_settings({
                SettingsKey.LOCAL_ASR_MODELS: models,
                SettingsKey.LOCAL_ASR_DEVICES: devices,
                SettingsKey.LOCAL_ASR_LANGUAGE: lang_code,
            })
            self.engine_settings_changed.emit()
            return
        model_name = self.model_combo.currentData() if self._unified else self.model_combo.currentText()
        model_name = model_name or self.model_combo.currentText()
        settings = settings_manager.update_settings({
            SettingsKey.WHISPER_MODEL: model_name,
            SettingsKey.WHISPER_DEVICE: self.device_combo.currentData(),
            SettingsKey.WHISPER_COMPUTE_TYPE: self.compute_combo.currentText(),
        })
        logger.debug(
            "Engine settings changed: model=%s device=%s compute=%s",
            settings[SettingsKey.WHISPER_MODEL],
            settings[SettingsKey.WHISPER_DEVICE],
            settings[SettingsKey.WHISPER_COMPUTE_TYPE],
        )
        self.engine_settings_changed.emit()

    def load_from_settings(self):
        """Populate the fields from persisted settings (no signal emitted)."""
        from services.local_asr.catalog import BACKENDS
        if self._unified or getattr(self, "_backend", "local_whisper") in BACKENDS:
            self.set_backend(self._backend)
            return
        settings = settings_manager.load_all_settings()
        self.set_values(
            SettingsKey.WHISPER_MODEL.read(settings),
            SettingsKey.WHISPER_DEVICE.read(settings),
            SettingsKey.WHISPER_COMPUTE_TYPE.read(settings),
        )

    def set_values(self, model: str, device: str, compute: str):
        """Reflect values without emitting signals."""
        from services.local_asr.catalog import BACKENDS, WHISPER_BACKEND
        if getattr(self, "_backend", "local_whisper") in BACKENDS:
            self.set_backend(self._backend)
            return
        index = self.device_combo.findData(device or "auto")
        if index >= 0:
            blocked = self.device_combo.blockSignals(True)
            self.device_combo.setCurrentIndex(index)
            self.device_combo.blockSignals(blocked)
        target_model = model or config.DEFAULT_WHISPER_MODEL
        self.model_combo.blockSignals(True)
        if self._unified:
            idx = self._find_model_index(WHISPER_BACKEND, target_model)
            if idx < 0:
                self.model_combo.addItem(target_model, target_model)
                idx = self.model_combo.count() - 1
                self.model_combo.setItemData(idx, WHISPER_BACKEND, _BACKEND_ROLE)
                show_download_sizes(self.model_combo)
            self.model_combo.setCurrentIndex(idx)
        else:
            if self.model_combo.findText(target_model) < 0:
                self.model_combo.addItem(target_model)
                show_download_sizes(self.model_combo)
            self.model_combo.setCurrentText(target_model)
        self.model_combo.blockSignals(False)

        target_compute = compute or "auto"
        self.compute_combo.blockSignals(True)
        # A paired client can select any precision supported by this
        # host, including mixed types beyond the short default menu.
        if self.compute_combo.findText(target_compute) < 0:
            self.compute_combo.addItem(target_compute)
        self.compute_combo.setCurrentText(target_compute)
        self.compute_combo.blockSignals(False)

    def set_busy(self, busy: bool):
        """Disable the fields while a reload is in flight or during recording."""
        for combo in (self.model_combo, self.engine_combo, self.device_combo,
                      self.compute_combo, self.language_combo, self.style_combo):
            combo.setEnabled(not busy)
        if not busy and self.engine_combo.count() <= 1:
            self.engine_combo.setEnabled(False)
        if getattr(self, "_backend", "") == "moonshine":
            self.device_combo.setEnabled(False)
            self.language_combo.setEnabled(False)
        elif not busy and self.language_combo.count() <= 1:
            self.language_combo.setEnabled(False)


class _FlowLayout(QLayout):
    """Lays items out left to right, wrapping onto new rows that fit the width."""

    def __init__(self, parent=None, spacing: int = 6):
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            if not item.isEmpty():
                size = size.expandedTo(item.minimumSize())
        return size

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        space = self.spacing()
        rows, row, used = [], [], 0
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            if row and used + space + hint.width() > rect.width():
                rows.append(row)
                row, used = [], 0
            used += (space if row else 0) + hint.width()
            row.append((item, hint))
        if row:
            rows.append(row)
        y = rect.y()
        for row in rows:
            height = max(hint.height() for _item, hint in row)
            x = rect.x()
            for item, hint in row:
                if apply:
                    width = min(hint.width(), rect.width())
                    top = y + (height - hint.height()) // 2
                    item.setGeometry(QRect(QPoint(x, top), QSize(width, hint.height())))
                x += hint.width() + space
            y += height + space
        return max(0, y - space - rect.y()) if rows else 0


class _ChipArea(QWidget):
    """Holds the flow of chips and reports the height they need at its width.

    Like ``WrappedLabel``: the size hints carry the wrapped height, because
    Qt's height-for-width path estimates nested cards at the wrong width.
    """

    def sizeHint(self) -> QSize:
        flow = self.layout()
        widest = flow.minimumSize()
        width = self.width()
        if width <= 0:
            return widest
        return QSize(widest.width(), flow.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.updateGeometry()


class _LanguageChip(QFrame):
    removed = pyqtSignal(str)

    def __init__(self, code: str, *, available: bool, active: bool, unavailable_reason: str):
        super().__init__()
        name = dictation_language.label(code)
        self.code = code
        self.setObjectName("dictationLanguageChip")
        self.setProperty("available", available)
        self.setProperty("active", active)
        self.setFixedHeight(30)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if not available:
            self.setToolTip(unavailable_reason)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 5, 0)
        layout.setSpacing(4)
        label = QLabel(name)
        label.setObjectName("dictationLanguageChipLabel")
        layout.addWidget(label)
        self.remove_button = QToolButton()
        self.remove_button.setObjectName("dictationLanguageChipRemove")
        self.remove_button.setIcon(design_icon("x-gray.svg"))
        self.remove_button.setIconSize(QSize(13, 13))
        self.remove_button.setFixedSize(22, 22)
        self.remove_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_button.setToolTip(f"Remove {name}")
        self.remove_button.setAccessibleName(f"Remove {name}")
        self.remove_button.clicked.connect(lambda: self.removed.emit(self.code))
        layout.addWidget(self.remove_button)


class DictationLanguagesField(QWidget):
    """The languages someone dictates in: removable chips and an Add menu.

    Saves ``dictation_languages`` (keeping the active language valid) as soon
    as a chip is added or removed. Languages the current engine can't use stay
    saved and show muted, so switching engines back restores them.
    """

    #: The saved list changed (a person's edit, never a refresh).
    changed = pyqtSignal()
    #: User chose a multilingual engine from the English-only prompt.
    engine_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("dictationLanguages")
        self._backend = ""
        self._remaining: list = []
        self.chips: list = []
        self.add_menu = QMenu(self)
        self.switch_engine_menu = QMenu(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.chip_area = _ChipArea()
        self.chip_area.setObjectName("dictationLanguageChips")
        self._flow = _FlowLayout(self.chip_area)
        # "Add" beside the plus fits a 460 px tiled window at large fonts.
        self.add_button = neutral_button(Button("Add"))
        self.add_button.setIcon(design_icon("plus-blue.svg"))
        self.add_button.setToolTip("Add a language")
        self.add_button.setAccessibleName("Add a language")
        self.add_button.clicked.connect(self._open_add_menu)
        layout.addWidget(self.chip_area)
        self.caption = WrappedLabel("")
        self.caption.setObjectName("infoLabel")
        layout.addWidget(self.caption)
        self.switch_engine_button = neutral_button(Button("Switch to a multilingual engine"))
        self.switch_engine_button.setObjectName("switchMultilingualEngineButton")
        self.switch_engine_button.clicked.connect(self._open_switch_engine_menu)
        layout.addWidget(self.switch_engine_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.refresh()

    def set_backend(self, backend: str) -> None:
        """Show the choices for ``backend``, which may not be saved yet."""
        self._backend = backend or ""
        self.refresh()

    def _settings(self) -> dict:
        settings = settings_manager.load_all_settings()
        if self._backend:
            settings[SettingsKey.SELECTED_MODEL] = self._backend
        return settings

    def refresh(self) -> None:
        from ui_qt.widgets.speech_backend_picker import backend_display_name

        settings = self._settings()
        chosen = dictation_language.chosen_languages(settings)
        accepted = dictation_language.accepted_languages(settings)
        choices = dictation_language.language_choices(settings)
        reason = dictation_language.single_language_reason(settings)
        active = dictation_language.job_language(settings)
        engine_name = backend_display_name(dictation_language.engine(settings))
        unavailable = f"{engine_name} can't use this language."
        self._flow.removeWidget(self.add_button)
        for chip in self.chips:
            self._flow.removeWidget(chip)
            chip.hide()
            chip.deleteLater()
        self.chips = []
        if not reason:
            for code in chosen:
                chip = _LanguageChip(
                    code, available=code in accepted, active=code == active and len(choices) > 1,
                    unavailable_reason=unavailable,
                )
                chip.removed.connect(self._remove)
                self._flow.addWidget(chip)
                self.chips.append(chip)
            self._flow.addWidget(self.add_button)
        self.chip_area.setVisible(not reason)
        self._remaining = [code for code in accepted if code not in chosen]
        self.add_button.setEnabled(bool(self._remaining))
        current = dictation_language.current_language(settings)
        self.caption.setText(reason or self._caption(chosen, choices, current, engine_name))
        show_switch = (
            bool(reason)
            and dictation_language.is_english_only_engine(settings)
            and bool(dictation_language.multilingual_engine_options())
        )
        self.switch_engine_button.setVisible(show_switch)
        self.chip_area.updateGeometry()

    @staticmethod
    def _caption(chosen, choices, current, engine_name) -> str:
        """Which language the next dictation uses, and what adding more does."""
        if current == dictation_language.AUTO:
            uses = "detects the language"
        else:
            uses = f"uses {dictation_language.label(current)}"
        if not chosen:
            return (f"Dictation {uses}. Add languages to switch between them "
                    "from the overlay, the tray or a shortcut.")
        if not choices:
            return f"{engine_name} can't use these, so dictation {uses}."
        if len(choices) == 1:
            return f"Dictation {uses}. Add another to switch between them."
        if current == dictation_language.AUTO:
            return f"Dictation {uses}. Switch from the overlay, the tray or a shortcut."
        return (f"Now dictating in {dictation_language.label(current)}. "
                "Switch from the overlay, the tray or a shortcut.")

    def _open_add_menu(self) -> None:
        self.add_menu.clear()
        for code in self._remaining:
            action = self.add_menu.addAction(dictation_language.label(code))
            action.triggered.connect(lambda _checked=False, code=code: self.add(code))
        self.add_menu.popup(self.add_button.mapToGlobal(QPoint(0, self.add_button.height())))

    def _open_switch_engine_menu(self) -> None:
        self.switch_engine_menu.clear()
        for backend, label, detail in dictation_language.multilingual_engine_options():
            action = self.switch_engine_menu.addAction(f"{label} \u2014 {detail}")
            action.triggered.connect(
                lambda _checked=False, backend=backend: self.engine_requested.emit(backend)
            )
        self.switch_engine_menu.popup(
            self.switch_engine_button.mapToGlobal(QPoint(0, self.switch_engine_button.height()))
        )

    def add(self, code: str) -> None:
        self._save(lambda settings: dictation_language.add_chosen(settings, code))

    def _remove(self, code: str) -> None:
        codes = [other for other in dictation_language.chosen_languages(self._settings()) if other != code]
        self._save(lambda settings: dictation_language.set_chosen(settings, codes))

    def _save(self, change) -> None:
        try:
            settings_manager.mutate_settings(change)
        except Exception:
            logger.exception("Couldn't save the dictation languages")
            self.caption.setText("Couldn't save your languages. Try again.")
            return
        self.refresh()
        self.changed.emit()
