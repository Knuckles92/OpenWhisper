"""Compact local speech-model assignment control for Settings."""
from typing import Dict, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from config import config
from services.speech.hf_access import CachedModelInfo, resolve_model_repo
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.no_wheel import ElidingComboBox
from ui_qt.widgets.speech_backend_picker import (
    backend_picker_tooltip,
    speech_model_picker_label,
)


def _option_label(name: str) -> str:
    """How a model reads in the picker."""
    from services.local_asr.catalog import MODELS
    from services.speech.whisper_sources import custom_model_label, is_custom_model
    if name == "auto":
        return "auto — turbo on GPU · base on CPU"
    if name in MODELS:
        return speech_model_picker_label(name)
    if is_custom_model(name):
        return custom_model_label(name)
    return name


class LocalModelPicker(QWidget):
    """Assign a local model from Whisper sizes and optional speech engines.

    Settings → Downloads owns download and delete. Each Settings model
    page uses this picker to choose which cached model it should load.
    """

    model_changed = pyqtSignal(str)
    manage_downloads_requested = pyqtSignal()
    custom_models_requested = pyqtSignal()

    def __init__(self, parent=None, *, include_speech_models=False):
        """Build the compact assignment combo and manage-downloads link."""
        super().__init__(parent)
        self.include_speech_models = include_speech_models
        self.setObjectName("localModelPicker")
        self._selected = config.DEFAULT_WHISPER_MODEL
        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)

        self.model_combo = ElidingComboBox()
        self.model_combo.setObjectName("localModelPickerCombo")
        self.model_combo.setMinimumHeight(40)
        self.model_combo.currentIndexChanged.connect(self._on_combo_changed)
        row.addWidget(self.model_combo, stretch=1)

        self.manage_button = QPushButton("Manage models")
        self.manage_button.setObjectName("localModelPickerManage")
        self.manage_button.setFlat(True)
        self.manage_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.manage_button.setToolTip(
            "Open Models & engines to add or delete speech models"
        )
        self.manage_button.clicked.connect(self.manage_downloads_requested)
        row.addWidget(self.manage_button)
        layout.addLayout(row)

        self.custom_button = QPushButton("Add custom models…")
        self.custom_button.setFlat(True)
        set_style_property(self.custom_button, "tone", "neutral")
        self.custom_button.setMinimumHeight(34)
        self.custom_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.custom_button.clicked.connect(self.custom_models_requested)
        layout.addWidget(self.custom_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.caption_label = QLabel("")
        self.caption_label.setObjectName("localModelPickerCaption")
        self.caption_label.setWordWrap(True)
        layout.addWidget(self.caption_label)

    def current_model(self) -> str:
        """Return the staged speech-model ID."""
        data = self.model_combo.currentData()
        if isinstance(data, str) and data:
            return data
        return self.model_combo.currentText().strip() or self._selected

    def set_caption(self, text: str) -> None:
        """Update the resolved-state or explanatory caption.

        Args:
            text: Caption shown under the combo. Empty hides the line.
        """
        self.caption_label.setText(text)
        self.caption_label.setVisible(bool(text))

    def set_options(
        self,
        cached: Dict[str, CachedModelInfo],
        selected: str,
        resolved: Optional[str] = None,
        custom: Optional[list[str]] = None,
    ) -> None:
        """Rebuild the combo from cache state without emitting ``model_changed``.

        Args:
            cached: Repo-id keyed cache scan from ``scan_cached_models``.
            selected: Persisted speech-model ID, including ``auto``.
            resolved: Concrete model ``auto`` currently maps to, if known.
        """
        from services.local_asr.catalog import MODELS, model_supported_here
        choices = [*config.WHISPER_MODEL_CHOICES]
        choices.extend(custom or [])
        if self.include_speech_models:
            choices.extend(sorted(
                (key for key, model in MODELS.items()
                 if model.meeting and (model_supported_here(key) or key == selected)),
                key=lambda key: MODELS[key].label.casefold(),
            ))
        if selected not in choices:
            selected = config.DEFAULT_WHISPER_MODEL
        self._selected = selected

        names = ["auto"]
        for name in choices:
            if name == "auto":
                continue
            repo_id = resolve_model_repo(name)
            if name in (custom or []) or name in MODELS or repo_id in cached or name == selected:
                names.append(name)
        if selected not in names:
            names.append(selected)

        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for name in names:
            self.model_combo.addItem(_option_label(name), name)
            self.model_combo.setItemData(self.model_combo.count() - 1, name,
                                         Qt.ItemDataRole.ToolTipRole)
        index = self.model_combo.findData(selected)
        self.model_combo.setCurrentIndex(max(0, index))
        self.model_combo.blockSignals(False)
        self._show_selection_caption(selected, resolved)

    def _show_selection_caption(self, selected: str, resolved: Optional[str]) -> None:
        from services.local_asr.catalog import MODELS
        if selected == "auto" and resolved:
            self.set_caption(f"Automatic selection currently resolves to {resolved}.")
        elif selected == "auto":
            self.set_caption("Automatic selection: turbo on GPU, base on CPU.")
        elif selected in MODELS:
            from services.local_asr.catalog import BACKENDS
            display = BACKENDS[MODELS[selected].backend]
            tip = backend_picker_tooltip(display)
            self.set_caption(tip if tip != display else "")
        else:
            self.set_caption("")

    def _on_combo_changed(self, _index: int) -> None:
        """Emit the newly assigned model name."""
        model = self.current_model()
        if not model or model == self._selected:
            return
        self._selected = model
        self.model_changed.emit(model)
