"""A reusable library and editor for on-demand cleanup profiles."""

import logging
from dataclasses import replace
from uuid import uuid4

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from services.cleanup.cleanup_profiles import (
    STARTER_PROFILES,
    CleanupProfile,
    delete_cleanup_profile,
    find_cleanup_profile,
    load_cleanup_profiles,
    profile_targets,
    save_cleanup_profile,
)
from services.focus_context import catalog
from services.input.hotkey_manager import format_hotkey_display
from services.settings import settings_manager
from ui_qt.widgets.button_row import ButtonRow
from ui_qt.widgets.buttons import (
    Button,
    compact_primary_button,
    fit_compact_button,
    neutral_button,
)
from ui_qt.widgets.profile_hotkey_input import ProfileHotkeyInput
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

#: Wide enough for Duplicate and Delete to sit side by side at every font scale.
LIBRARY_WIDTH = 210


class CleanupProfilesPanel(QWidget):
    profiles_changed = pyqtSignal()
    capture_changed = pyqtSignal(bool)
    model_requested = pyqtSignal()

    def __init__(self, parent=None, *, manager=None):
        super().__init__(parent)
        self.setObjectName("cleanupProfilesPanel")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.manager = manager or settings_manager
        self._profile_id = ""
        self._saved = None
        self._loading = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        intro = WrappedLabel(
            "Choose a format on Quick Record, assign it to an app, or give it a shortcut. "
            "Choosing a profile manually always runs AI cleanup."
        )
        intro.setObjectName("infoLabel")
        layout.addWidget(intro)

        root = layout
        columns = self._columns = QHBoxLayout()
        columns.setSpacing(18)
        root.addLayout(columns, 1)
        library = self._library = QWidget()
        library.setObjectName("cleanupProfileLibrary")
        library.setFixedWidth(LIBRARY_WIDTH)
        library_layout = QVBoxLayout(library)
        library_layout.setContentsMargins(0, 0, 0, 0)
        library_layout.setSpacing(8)
        columns.addWidget(library)
        editor = self._editor = QWidget()
        editor.setObjectName("cleanupProfileEditor")
        editor.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(editor)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(6)
        columns.addWidget(editor, 1)

        self.profile_list = QListWidget()
        self.profile_list.setObjectName("cleanupProfilesList")
        self.profile_list.setAccessibleName("Cleanup profiles")
        self.profile_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.profile_list.setMinimumHeight(95)
        self.profile_list.currentItemChanged.connect(self._selection_changed)
        library_layout.addWidget(self.profile_list, 1)
        # "New profile" is the one action most visits want; the other two
        # sit side by side beneath it instead of three stacked full-width blocks.
        actions = QGridLayout()
        actions.setHorizontalSpacing(8)
        actions.setVerticalSpacing(8)
        for text, callback, row, column, span in (
            ("New profile", self.new_profile, 0, 0, 2),
            ("Duplicate", self.duplicate_profile, 1, 0, 1),
            ("Delete", self.delete_profile, 1, 1, 1),
        ):
            button = Button(text)
            if text == "New profile":
                compact_primary_button(button)
            else:
                neutral_button(button)
            button.set_base_minimum_size(0, 34)
            button.clicked.connect(callback)
            actions.addWidget(button, row, column, 1, span)
            if text == "Delete":
                self.delete_button = button
            elif text == "Duplicate":
                self.duplicate_button = button
        library_layout.addLayout(actions)

        label = QLabel("Name")
        label.setObjectName("textModelFieldLabel")
        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(80)
        self.name_edit.setPlaceholderText("e.g. Support ticket, Email, Release notes")
        label.setBuddy(self.name_edit)
        layout.addWidget(label)
        layout.addWidget(self.name_edit)
        label = QLabel("Output instructions")
        label.setObjectName("textModelFieldLabel")
        self.instructions_edit = QTextEdit()
        self.instructions_edit.setAcceptRichText(False)
        self.instructions_edit.setMinimumHeight(135)
        self.instructions_edit.setPlaceholderText(
            "Describe the structure, tone, headings, and details you want in the finished text…"
        )
        label.setBuddy(self.instructions_edit)
        layout.addWidget(label)
        layout.addWidget(self.instructions_edit, 1)
        start_from = QLabel("Start from")
        start_from.setObjectName("textModelFieldLabel")
        layout.addWidget(start_from)
        templates = []
        for profile in STARTER_PROFILES:
            button = neutral_button(Button(profile.name))
            fit_compact_button(button)
            button.clicked.connect(
                lambda _checked=False, p=profile: self.use_template(p)
            )
            templates.append(button)
        # The same chip row as the transform editor's starters.
        self.template_row = ButtonRow(templates, stretch=False)
        self.template_row.setProperty("tileId", "transformStarters")
        layout.addWidget(self.template_row)
        self.rules_check = QCheckBox("Also apply my learned rules")
        layout.addWidget(self.rules_check)

        label = QLabel("Use automatically in apps or sites")
        label.setObjectName("textModelFieldLabel")
        self.targets_edit = QLineEdit()
        self.targets_edit.setPlaceholderText("Gmail, Outlook, notepad.exe")
        label.setBuddy(self.targets_edit)
        layout.addWidget(label)
        targets = QHBoxLayout()
        targets.addWidget(self.targets_edit, 1)
        self.target_picker = QComboBox()
        self.target_picker.setAccessibleName("Add app or site")
        self.target_picker.addItems(["Add…", *catalog.known_names()])
        self.target_picker.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.target_picker.setMinimumContentsLength(6)
        self.target_picker.activated.connect(self._add_target)
        targets.addWidget(self.target_picker)
        layout.addLayout(targets)
        hint = WrappedLabel("Separate names with commas. Automatic profiles need app awareness and AI cleanup.")
        hint.setObjectName("infoLabel")
        layout.addWidget(hint)

        shortcut_label = QLabel("Recording shortcut (optional)")
        shortcut_label.setObjectName("textModelFieldLabel")
        self.hotkey_input = ProfileHotkeyInput()
        shortcut_label.setBuddy(self.hotkey_input)
        self.hotkey_input.capture_changed.connect(self.capture_changed)
        layout.addWidget(shortcut_label)
        shortcut = QHBoxLayout()
        shortcut.addWidget(self.hotkey_input, 1)
        clear = neutral_button(Button("Clear"))
        clear.set_base_minimum_size(60, 34)
        clear.clicked.connect(lambda: self.hotkey_input.set_hotkey(""))
        shortcut.addWidget(clear)
        layout.addLayout(shortcut)
        hint = WrappedLabel(
            "Press once to start, again to stop. Profile shortcuts use toggle mode; "
            "the standard recording shortcut keeps its own mode."
        )
        hint.setObjectName("infoLabel")
        layout.addWidget(hint)
        self.message = WrappedLabel("")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setObjectName("infoLabel")
        root.addWidget(self.message)
        footer = QHBoxLayout()
        model = neutral_button(Button("Choose cleanup model…"))
        model.clicked.connect(self.model_requested)
        footer.addWidget(model)
        footer.addStretch()
        self.save_button = compact_primary_button(Button("Save profile"))
        fit_compact_button(self.save_button, 132)
        self.save_button.clicked.connect(self.save_profile)
        footer.addWidget(self.save_button)
        root.addLayout(footer)
        self.refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not hasattr(self, "_editor"):
            return
        narrow = self.width() < LIBRARY_WIDTH + self._columns.spacing() + self._editor.minimumSizeHint().width()
        self._columns.setDirection(
            QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight
        )
        self._library.setMinimumWidth(0 if narrow else LIBRARY_WIDTH)
        self._library.setMaximumWidth(16777215 if narrow else LIBRARY_WIDTH)
        self.profile_list.setMaximumHeight(160 if narrow else 16777215)

    def _add_target(self, index: int) -> None:
        if index > 0:
            names = self.targets_edit.text().split(",") + [self.target_picker.itemText(index)]
            self.targets_edit.setText(", ".join(profile_targets(names)))
            self.target_picker.setCurrentIndex(0)

    def _draft(self) -> CleanupProfile:
        return CleanupProfile(
            self._profile_id,
            self.name_edit.text().strip(),
            self.instructions_edit.toPlainText().strip(),
            self.hotkey_input.hotkey,
            self.rules_check.isChecked(),
            profile_targets(self.targets_edit.text().split(",")),
        )

    def has_unsaved_changes(self) -> bool:
        return self._saved is not None and self._draft() != self._saved

    def save_draft(self, *, ask: bool = False) -> bool:
        """Save an unsaved edit when Settings is left, as its other editors do.

        A draft that can't be saved yet stays in the editor with the reason.
        With ``ask`` the user discards it or keeps editing instead.

        Returns:
            False when the user chose to keep editing.
        """
        if not self.has_unsaved_changes() or self.save_profile() or not ask:
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved profile",
            f"{self.message.text()} Discard your changes to this profile?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Discard:
            return False
        self.refresh(self._profile_id)
        return True

    def _save_before_switch(self) -> bool:
        if self.has_unsaved_changes():
            answer = QMessageBox.question(
                self,
                "Unsaved profile",
                "Save your changes to this profile?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )
            if answer == QMessageBox.StandardButton.Save:
                return self.save_profile()
            return answer == QMessageBox.StandardButton.Discard
        return True

    def refresh(self, selected_id=None) -> None:
        # Raising Settings must not discard an in-progress draft.
        if selected_id is None and self.has_unsaved_changes():
            self._follow_saved_hotkey()
            return
        selected_id = self._profile_id if selected_id is None else selected_id
        self._loading = True
        self.profile_list.clear()
        profiles = load_cleanup_profiles(self.manager.load_all_settings())
        selected = None
        for profile in profiles:
            label = profile.name
            if profile.targets:
                label += "\n" + ", ".join(profile.targets)
            if profile.hotkey:
                label += f"\n{format_hotkey_display(profile.hotkey)}"
            item = QListWidgetItem(label)
            item.setToolTip(label)
            item.setData(Qt.ItemDataRole.UserRole, profile)
            self.profile_list.addItem(item)
            if profile.id == selected_id:
                selected = item
        if profiles:
            selected = selected or self.profile_list.item(0)
            self.profile_list.setCurrentItem(selected)
            self._show_profile(selected.data(Qt.ItemDataRole.UserRole))
        else:
            self._show_profile(CleanupProfile(uuid4().hex, "", ""))
        self._loading = False

    def _follow_saved_hotkey(self) -> None:
        """Take a shortcut saved elsewhere (the Hotkeys page) into the draft, unless you changed it."""
        saved = find_cleanup_profile(self.manager.load_all_settings(), self._profile_id)
        if saved is None or saved.hotkey == self._saved.hotkey:
            return
        if self.hotkey_input.hotkey == self._saved.hotkey:
            self.hotkey_input.set_hotkey(saved.hotkey)
        self._saved = replace(self._saved, hotkey=saved.hotkey)

    def _show_profile(self, profile: CleanupProfile) -> None:
        self.hotkey_input.cancel_capture()
        self._profile_id = profile.id
        self.name_edit.setText(profile.name)
        self.instructions_edit.setPlainText(profile.instructions)
        self.hotkey_input.set_hotkey(profile.hotkey)
        self.rules_check.setChecked(profile.use_learned_rules)
        self.targets_edit.setText(", ".join(profile.targets))
        self._saved = profile
        exists = any(
            p.id == profile.id
            for p in load_cleanup_profiles(self.manager.load_all_settings())
        )
        self.delete_button.setEnabled(exists)
        self.duplicate_button.setEnabled(bool(profile.name))
        self.message.clear()

    def _selection_changed(self, current, previous) -> None:
        if self._loading or current is None:
            return
        profile = current.data(Qt.ItemDataRole.UserRole)
        if not self._save_before_switch():
            self.profile_list.blockSignals(True)
            self.profile_list.setCurrentItem(previous)
            self.profile_list.blockSignals(False)
            return
        self.refresh(profile.id)

    def new_profile(self) -> None:
        if self._save_before_switch():
            self.profile_list.blockSignals(True)
            self.profile_list.setCurrentRow(-1)
            self.profile_list.blockSignals(False)
            self._show_profile(CleanupProfile(uuid4().hex, "", ""))
            self.name_edit.setFocus()

    def duplicate_profile(self) -> None:
        source = self._draft()
        if not self._save_before_switch():
            return
        names = {
            p.name.casefold()
            for p in load_cleanup_profiles(self.manager.load_all_settings())
        }
        name = f"{source.name[:65]} copy"
        suffix = 2
        while name.casefold() in names:
            name = f"{source.name[:65]} copy {suffix}"
            suffix += 1
        self.profile_list.blockSignals(True)
        self.profile_list.setCurrentRow(-1)
        self.profile_list.blockSignals(False)
        self._show_profile(
            CleanupProfile(
                uuid4().hex, name, source.instructions, "", source.use_learned_rules
            )
        )
        # A duplicate is a draft until saved.
        self._saved = CleanupProfile(self._profile_id, "", "")

    def use_template(self, profile: CleanupProfile) -> None:
        if self.instructions_edit.toPlainText().strip():
            answer = QMessageBox.question(
                self,
                "Use starter instructions?",
                "Replace the current output instructions?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if not self.name_edit.text().strip():
            self.name_edit.setText(profile.name)
        self.instructions_edit.setPlainText(profile.instructions)

    def save_profile(self) -> bool:
        self.hotkey_input.cancel_capture()
        profile = self._draft()
        try:
            self.manager.mutate_settings(
                lambda settings: save_cleanup_profile(settings, profile)
            )
        except Exception as exc:
            if not isinstance(exc, ValueError):  # ValueError is a validation message.
                logger.warning("Could not save the cleanup profile", exc_info=True)
            self.message.setText(str(exc))
            return False
        self._saved = profile
        self.refresh(profile.id)
        self.message.setText(f"Saved {profile.name}. Available on Quick Record.")
        self.profiles_changed.emit()
        return True

    def delete_profile(self) -> None:
        answer = QMessageBox.question(
            self,
            "Delete profile?",
            "Delete this profile and its recording shortcut?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.manager.mutate_settings(
                lambda settings: delete_cleanup_profile(settings, self._profile_id)
            )
        except Exception as exc:
            logger.warning("Could not delete the cleanup profile", exc_info=True)
            self.message.setText(str(exc))
            return
        self.refresh("")
        self.profiles_changed.emit()
