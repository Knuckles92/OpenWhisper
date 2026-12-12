"""Single-model row for Settings → Downloads.

Shows one catalog model's identity (name, Hugging Face repo), its cache
status (downloaded / active / downloading / not downloaded), its size
(actual on-disk when cached, bundled estimate otherwise), and the actions
that apply in the current state (Download / Set Active / Delete).
"""
import logging
from typing import Optional

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
)

from services.speech.hf_access import (
    CachedModelInfo,
    MODEL_DOWNLOAD_SIZE_MB,
    format_download_size,
    format_size_bytes,
    resolve_model_repo,
)
from services.local_asr.catalog import backend_of
from ui_qt.utils.fuzzy_match import fuzzy_match
from ui_qt.utils.restyle import repolish, set_style_property
from ui_qt.widgets.buttons import Button, DangerButton, PrimaryButton
from ui_qt.widgets.download_row import DownloadRow, row_style
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.speech_backend_picker import speech_model_picker_label
from ui_qt.utils.font_scale import apply_scaled_font, scaled_font

logger = logging.getLogger(__name__)

# Everything but the model-only rules comes from the shared row stylesheet.
_ROW_STYLE = row_style(
    "modelRow",
    primary="modelDownloadButton",
    secondary="modelSetActiveButton",
    remove="modelDeleteButton",
    progress="modelRowProgress",
    state_rules="""
    QFrame#modelRow[active="true"] {
        background-color: @accent-tint;
        border: 1px solid @accent-tint-border;
    }
    QFrame#modelRow[active="true"]:hover {
        background-color: @accent-tint-strong;
        border: 1px solid @accent-tint-border-strong;
    }""",
    extra="""
    QLabel#modelRowSize[muted="true"] {
        color: @slate-text-4;
    }
    QLabel#modelRowBadge[tone="active"] {
        background-color: rgba(@accent-rgb, 0.14);
        color: @accent-soft;
        border: 1px solid rgba(@accent-rgb, 0.28);
    }
    QLabel#modelRowBadge[tone="downloaded"] {
        background-color: rgba(@success-rgb, 0.12);
        color: @success-text-strong;
        border: 1px solid rgba(@success-rgb, 0.28);
    }
    QLabel#modelRowBadge[tone="queued"] {
        background-color: rgba(@accent-rgb, 0.08);
        color: @slate-text-3;
        border: 1px solid rgba(@accent-rgb, 0.18);
    }
    QCheckBox#modelSelectCheckbox {
        background-color: transparent;
        border: none;
    }
    QLabel#modelRowUsage {
        background-color: rgba(@accent-rgb, 0.10);
        color: @accent-soft;
        border: 1px solid rgba(@accent-rgb, 0.22);
        border-radius: 6px;
        padding: 2px 8px;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#modelRowEngine {
        border-radius: 5px;
        padding: 1px 6px;
        margin-left: 6px;
        font-size: 10px;
        font-weight: 600;
    }
    QPushButton#modelSetActiveButton {
        background-color: @slate-raised;
        color: @slate-text;
        border: 1px solid @slate-border-strong;
    }
    QPushButton#modelSetActiveButton:hover {
        background-color: @slate-raised;
        border: 1px solid @slate-border-hover;
    }
    QProgressBar#modelRowProgress,
    QProgressBar#modelRowProgress::chunk {
        border-radius: 1px;
        min-height: 3px;
        max-height: 3px;
    }
    QPushButton#modelDeleteButton:disabled {
        color: @slate-text-disabled;
        border: 1px solid @slate-border-subtle;
    }
""",
)


class _RuntimePill(ElidingLabel):
    """The row's engine/family pill: shown in full or not at all, and never part of
    the row's minimum width, so it can't push the row past the list column or
    squeeze the model name at the narrowest Settings width.

    Clicking it emits ``clicked`` without letting the enclosing row open the
    profile inspector.
    """

    clicked = pyqtSignal()

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent=parent)
        self._clickable = False

    def set_clickable(self, clickable: bool) -> None:
        self._clickable = bool(clickable)
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if self._clickable
            else Qt.CursorShape.ArrowCursor
        )

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def mousePressEvent(self, event) -> None:
        if self._clickable and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        if self.width() >= self.sizeHint().width():
            super().paintEvent(event)


class ModelRowWidget(DownloadRow):
    """One row in the Settings → Downloads model list.

    The row is "dumb": it renders the state handed to :meth:`update_state`
    and re-emits button clicks with its model name; all cache scanning and
    download/delete logic stays with the dialog and controller.
    """

    download_clicked = pyqtSignal(str)
    delete_clicked = pyqtSignal(str)
    set_active_clicked = pyqtSignal(str)
    selection_toggled = pyqtSignal(str, bool)
    #: Emitted when the user clicks the row's engine/family pill (passes target key).
    badge_clicked = pyqtSignal(str)

    def __init__(self, model_name: str, parent=None):
        """Represent one concrete faster-whisper catalog model.

        Args:
            model_name: Concrete faster-whisper model name (e.g. ``"base"``).
        """
        super().__init__(
            model_name,
            object_name="modelRow",
            style=_ROW_STYLE,
            tooltip="Click to view technical details",
            accessible_name=f"{model_name} model",
            accessible_description=(
                "Open technical details. Model management actions are separate."
            ),
            parent=parent,
        )
        self.model_name = model_name
        self.repo_id = resolve_model_repo(model_name)
        self.backend = backend_of(model_name)
        self.is_cached = False
        self.is_active = False
        self.sort_size_bytes = 0
        self._setup_ui()

    def _setup_ui(self):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(10)

        self.select_checkbox = QCheckBox()
        self.select_checkbox.setObjectName("modelSelectCheckbox")
        self.select_checkbox.setToolTip("Select for batch download")
        self.select_checkbox.setAccessibleName(f"Select {self.model_name} for download")
        self.select_checkbox.toggled.connect(
            lambda checked: self.selection_toggled.emit(self.model_name, checked)
        )
        layout.addWidget(self.select_checkbox)

        identity = QVBoxLayout()
        identity.setSpacing(2)

        from services.local_asr.catalog import MODELS
        from services.speech.whisper_sources import custom_model_label, is_custom_model
        label = (speech_model_picker_label(self.model_name) if self.model_name in MODELS else
                 custom_model_label(self.model_name) if is_custom_model(self.model_name) else self.model_name)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(0)  # the pill carries its own gap (margin-left)

        name_label = ElidingLabel(label)
        name_label.setToolTip(self.model_name)
        name_label.setObjectName("modelRowName")
        name_font = scaled_font(10)
        name_font.setBold(True)
        name_label.setFont(name_font)
        # A fixed floor: an ElidingLabel's minimum follows the text it shows,
        # so once squeezed to "…" the name would stay starved by the pill.
        name_label.setMinimumWidth(min(name_label.sizeHint().width(),
                                       name_label.minimumSizeHint().width()))
        title_row.addWidget(name_label, stretch=1)

        self.engine_badge = _RuntimePill("")
        self.engine_badge.setObjectName("modelRowEngine")
        self.engine_badge.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        self.engine_badge.setVisible(False)
        self._badge_target = ""
        self.engine_badge.clicked.connect(self._on_badge_clicked)
        title_row.addWidget(self.engine_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        identity.addLayout(title_row)

        # Elides: this secondary line is long enough that a plain QLabel would
        # raise the whole window's minimum width past the list column.
        self.repo_label = ElidingLabel(self._model_summary())
        self.repo_label.setObjectName("modelRowSummary")
        apply_scaled_font(self.repo_label, 8)
        self.repo_label.setToolTip(self.repo_id)
        identity.addWidget(self.repo_label)

        layout.addLayout(identity, stretch=1)

        self.size_label = QLabel("")
        self.size_label.setObjectName("modelRowSize")
        apply_scaled_font(self.size_label, 9)
        self.size_label.setMinimumWidth(56)
        self.size_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        layout.addWidget(self.size_label)

        self.usage_label = QLabel("")
        self.usage_label.setObjectName("modelRowUsage")
        self.usage_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # A long usage chip must not push every row's actions out of the viewport.
        self.usage_label.setWordWrap(True)
        self.usage_label.setMinimumHeight(22)
        self.usage_label.setVisible(False)
        layout.addWidget(self.usage_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.badge = QLabel("")
        self.badge.setObjectName("modelRowBadge")
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setFixedHeight(22)
        layout.addWidget(self.badge)

        self.download_button = PrimaryButton("Download")
        self.download_button.setObjectName("modelDownloadButton")
        self._compact_button(self.download_button, 0)
        self.download_button.clicked.connect(
            lambda: self.download_clicked.emit(self.model_name)
        )
        layout.addWidget(self.download_button)

        self.set_active_button = Button("Set Active")
        self.set_active_button.setObjectName("modelSetActiveButton")
        self._compact_button(self.set_active_button, 90)
        self.set_active_button.clicked.connect(
            lambda: self.set_active_clicked.emit(self.model_name)
        )
        layout.addWidget(self.set_active_button)

        self.delete_button = DangerButton("Delete")
        self.delete_button.setObjectName("modelDeleteButton")
        self._compact_button(self.delete_button, 72)
        self.delete_button.clicked.connect(
            lambda: self.delete_clicked.emit(self.model_name)
        )
        layout.addWidget(self.delete_button)

        # Overlay, not a layout child: a hidden QProgressBar still inflates
        # the catalog column's minimum width past the Downloads viewport.
        self.progress = QProgressBar(self)
        self.progress.setObjectName("modelRowProgress")
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        self.progress.hide()

    def _model_summary(self) -> str:
        from services.speech.whisper_sources import is_custom_model
        if is_custom_model(self.model_name):
            return "Custom Whisper / CTranslate2"
        from services.local_asr.catalog import MODELS
        if self.model_name in MODELS:
            model = MODELS[self.model_name]
            if model.custom:
                return f"Your own model / {model.languages}"
            return model.languages + (" / Live meetings" if model.streaming else "")
        language = "English only" if self.model_name.endswith(".en") else "Multilingual"
        family = "Distilled" if self.model_name.startswith("distil-") else ""
        return " / ".join(part for part in (language, family) if part)

    def _set_active_style(self, active: bool) -> None:
        set_style_property(self, "active", active)

    def update_state(
        self,
        info: Optional[CachedModelInfo],
        is_active: bool,
        is_loaded: bool,
        downloading: bool,
        downloads_blocked: bool = False,
        download_slot_busy: bool = False,
        queued: bool = False,
        selection_enabled: bool = True,
    ) -> None:
        """Render the row for the current cache/engine state.

        Args:
            info: Cache entry for this model's repo, or None when not
                downloaded.
            is_active: True when this model is the persisted selection.
            is_loaded: True when the engine currently has this model loaded
                (Delete is disabled — the files are memory-mapped).
            downloading: True while a download for this model is in flight.
            downloads_blocked: True when ``HF_HUB_OFFLINE`` disables all
                downloads.
            download_slot_busy: True while any model is downloading (only one
                download runs at a time).
            queued: True while this model waits in a batch download queue.
            selection_enabled: False while downloads are busy or blocked; the
                batch checkbox then cannot be toggled.
        """
        cached = info is not None
        bundled = bool(info is not None and info.bundled)
        linked = bool(info is not None and getattr(info, "linked", False))
        self.is_cached = cached
        self.is_active = is_active
        self._set_active_style(is_active and cached)

        if cached:
            self.size_label.setText(format_size_bytes(info.size_bytes))
            self.size_label.setProperty("muted", False)
            self.sort_size_bytes = info.size_bytes
        else:
            estimate = format_download_size(self.model_name)
            self.size_label.setText(estimate or "size unknown")
            self.size_label.setProperty("muted", True)
            self.sort_size_bytes = (
                MODEL_DOWNLOAD_SIZE_MB.get(self.model_name, float("inf"))
                * 1_000_000
            )
        repolish(self.size_label)

        if downloading:
            self._set_badge("Downloading…", "downloading")
            self._show_progress()
        else:
            self._hide_progress()
            if queued:
                self._set_badge("Queued", "queued")
            elif is_active and cached:
                self._set_badge("Active", "active")
            elif bundled:
                self._set_badge("Included", "downloaded")
            elif linked:
                self._set_badge("Linked", "downloaded")
            elif cached:
                self._set_badge("Downloaded", "downloaded")
            else:
                self._set_badge("Not downloaded", "idle")
        # The Download button already says a model isn't here; the chip only
        # adds something for the other states.
        self.badge.setVisible(downloading or queued or cached)

        self.select_checkbox.setVisible(not cached)
        self.select_checkbox.setEnabled(selection_enabled and not downloading)
        self.download_button.setVisible(not cached)
        self.download_button.setEnabled(
            not downloading and not downloads_blocked and not download_slot_busy
        )
        if downloads_blocked:
            self.download_button.setToolTip(
                "Downloads are disabled by HF_HUB_OFFLINE"
            )
        elif download_slot_busy and not downloading:
            self.download_button.setToolTip("Another download is in progress")
        else:
            self.download_button.setToolTip("")

        self.set_active_button.setVisible(cached and not is_active)
        self.set_active_button.setEnabled(not downloading)

        self.delete_button.setText("Unlink" if linked else "Delete")
        self.delete_button.setVisible(cached and not bundled)
        self.delete_button.setEnabled(not is_loaded and not downloading)
        self.delete_button.setToolTip(
            "In use — switch models first" if is_loaded
            else "Unlink from OpenWhisper; keeps the original file on disk" if linked
            else ""
        )

    def _show_progress(self) -> None:
        self.progress.show()
        self._place_progress()

    def _hide_progress(self) -> None:
        self.progress.hide()
        self.progress.setValue(0)

    def _place_progress(self) -> None:
        if not self.progress.isVisible():
            return
        # A hairline inside the bottom padding, below the summary text rather
        # than over it; the side inset keeps it clear of the rounded corners.
        margins = self.layout().contentsMargins()
        height = 3
        self.progress.setGeometry(
            margins.left(),
            self.height() - (margins.bottom() + height) // 2 - 1,
            max(0, self.width() - margins.left() - margins.right()),
            height,
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_progress()

    def set_progress(self, done: int, total: int) -> None:
        """Update the in-row download bar with bytes or an indeterminate state."""
        self._show_progress()
        if total <= 0:
            self.progress.setRange(0, 0)
            return
        self.progress.setRange(0, 100)
        self.progress.setValue(int(done * 100 / total))
        self.size_label.setText(
            f"{format_size_bytes(done)} of {format_size_bytes(total)}"
        )

    def set_usage(self, text: str) -> None:
        """Show which mode pages currently assign this model.

        Args:
            text: Usage chip copy such as ``"On-demand"`` or
                ``"On-demand · Meetings"``. Empty hides the chip.
        """
        self.usage_label.setText(text)
        self.usage_label.setVisible(bool(text))

    def _on_badge_clicked(self) -> None:
        if self._badge_target:
            self.badge_clicked.emit(self._badge_target)

    def set_engine_badge(
        self,
        label: str,
        rgb: str = "",
        visible: bool = True,
        *,
        target_key: str = "",
        tooltip: str = "",
    ) -> None:
        """Show a compact engine or family pill on the row."""
        self._badge_target = target_key if visible and label else ""
        self.engine_badge.set_clickable(bool(self._badge_target))
        if tooltip:
            self.engine_badge.setToolTip(tooltip)
        elif not self._badge_target:
            self.engine_badge.setToolTip("")
        if not visible or not label:
            if self.engine_badge.isVisible():
                self.engine_badge.setVisible(False)
            return
        if self.engine_badge.text() != label:
            self.engine_badge.setText(label)
        if rgb and getattr(self, "_engine_badge_rgb", None) != rgb:
            self._engine_badge_rgb = rgb
            self.engine_badge.setStyleSheet(
                f"QLabel#modelRowEngine {{"
                f" background-color: rgba({rgb}, 0.14);"
                f" color: rgb({rgb});"
                f" border: 1px solid rgba({rgb}, 0.30);"
                f" border-radius: 5px; padding: 1px 6px; margin-left: 6px;"
                f" font-size: 10px; font-weight: 600;"
                f"}}"
            )
        if not self.engine_badge.isVisible():
            self.engine_badge.setVisible(True)

    def matches_filter(self, text: str) -> bool:
        from services.local_asr.catalog import (
            BACKENDS,
            MODEL_FAMILIES,
            MODELS,
            engine_label,
            family_of,
        )
        backend_label = BACKENDS.get(self.backend, "Whisper")
        family_label = MODEL_FAMILIES.get(family_of(self.backend), "")
        eng_label = engine_label(self.model_name, backend=self.backend)
        display_label = MODELS[self.model_name].label if self.model_name in MODELS else ""
        return (
            fuzzy_match(text, self.model_name)
            or fuzzy_match(text, self.repo_id)
            or fuzzy_match(text, backend_label)
            or (bool(family_label) and fuzzy_match(text, family_label))
            or (bool(eng_label) and fuzzy_match(text, eng_label))
            or (bool(display_label) and fuzzy_match(text, display_label))
        )
