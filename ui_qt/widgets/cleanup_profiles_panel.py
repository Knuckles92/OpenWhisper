"""Settings → Profiles: every profile as its tile, and an editor a tile opens into."""
from __future__ import annotations

import logging
from dataclasses import replace
from uuid import uuid4

from PyQt6.QtCore import QEvent, QPropertyAnimation, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from services.ai.text_llm import profile_display_name
from services.cleanup.cleanup_profiles import (
    PROFILE_IDEAS,
    STANDARD_CLEANUP,
    CleanupProfile,
    choose_start_profile,
    delete_cleanup_profile,
    find_cleanup_profile,
    is_standard_cleanup,
    load_cleanup_profiles,
    save_cleanup_profile,
    start_profile_id,
)
from services.input.hotkey_manager import format_hotkey_display
from services.settings import (
    SettingsKey,
    resolve_app_context_enabled,
    resolve_transcript_cleanup_provider,
    settings_manager,
)
from ui_qt.dialogs.settings_destinations import CLEANUP, STYLES
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import (
    Button,
    compact_primary_button,
    fit_compact_button,
    literal_ampersands,
    neutral_button,
)
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.flow_layout import FlowLayout
from ui_qt.widgets.profile_hotkey_input import ProfileHotkeyInput
from ui_qt.widgets.profile_parts import (
    FOOTER_HEIGHT,
    ColorDots,
    IdeaTile,
    LibraryTile,
    LookBadge,
    TargetChips,
    TryCard,
)
from ui_qt.widgets.profile_tile import (
    GROW_MS,
    ICONS,
    TILE_HEIGHT,
    Look,
    NewProfileTile,
    TileGrowth,
    profile_look,
)
from ui_qt.widgets.quick_record_stage import StagePane, link_button, text_label
from ui_qt.widgets.reflow import Reflow
from ui_qt.widgets.studio import scaled
from ui_qt.widgets.switch_option import SwitchOption

logger = logging.getLogger(__name__)

TILE_MIN_WIDTH = 200
COLUMNS = 3
#: Formats offered under the library, besides the ones already in it.
IDEAS_SHOWN = 6
#: The two lower cards sit side by side from this width, at 100% type.
CARDS_WIDTH = 680
INSTRUCTIONS_HEIGHT = 128


def automatic_blocker(settings) -> tuple[str, str]:
    """Why no profile is used automatically now, and the page that changes it; ("", "") if one can."""
    if not SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings):
        return "Not yet: this needs AI cleanup on.", CLEANUP
    if not resolve_app_context_enabled(settings):
        return "Not yet: OpenWhisper isn't told which app you're in.", STYLES
    chosen = find_cleanup_profile(settings, SettingsKey.QUICK_RECORD_PROFILE.read(settings))
    if chosen is not None:
        return f"Not yet: Start always uses {chosen.name}.", ""
    return "", ""


class _Grid(QWidget):
    """Tiles in as many columns as fit, up to three."""

    def __init__(self):
        super().__init__()
        self.setObjectName("quickPlain")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(12)
        self._tiles: list[QWidget] = []
        self._columns = 0

    def set_tiles(self, tiles: list[QWidget]) -> None:
        """Show ``tiles`` in order; ones that were here and are not in it are deleted."""
        for tile in self._tiles:
            self._layout.removeWidget(tile)
            if tile not in tiles:
                tile.hide()
                tile.setParent(None)
                tile.deleteLater()
        self._tiles = list(tiles)
        self._columns = 0
        self._place()

    def _place(self) -> None:
        gap = self._layout.spacing()
        columns = max(1, min(COLUMNS, (self.width() + gap) // (scaled(TILE_MIN_WIDTH) + gap)))
        if columns == self._columns:
            return
        self._columns = columns
        for tile in self._tiles:
            self._layout.removeWidget(tile)
        for index, tile in enumerate(self._tiles):
            self._layout.addWidget(tile, index // columns, index % columns)
        for column in range(COLUMNS):
            self._layout.setColumnStretch(column, 1 if column < columns else 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and self._columns:
            self._place()


class CleanupProfilesPanel(QWidget):
    profiles_changed = pyqtSignal()
    capture_changed = pyqtSignal(bool)
    model_requested = pyqtSignal()
    #: Another Settings page, by its stable key.
    destination_requested = pyqtSignal(str)

    def __init__(self, parent=None, *, manager=None):
        super().__init__(parent)
        self.setObjectName("cleanupProfilesPanel")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.manager = manager or settings_manager
        self.tiles: dict[str, LibraryTile] = {}
        self.idea_tiles: list[IdeaTile] = []
        self._profile_id = ""
        #: The profile open in the editor as it is saved, or None on the library.
        self._saved: CleanupProfile | None = None
        #: Whether Start uses the open profile, as saved.
        self._saved_default = False
        #: The open profile has never been saved.
        self._is_new = False
        self._place_in_list = 0
        self._color = self._icon = ""
        #: ``automatic_blocker`` with the settings as last read.
        self._blocker = ("", "")
        self._loading = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.library = self._build_library()
        self.editor = self._build_editor()
        root.addWidget(self.library)
        root.addWidget(self.editor)
        self._growth = TileGrowth(self)
        self._growth.finished.connect(self._settle)
        self.show_library()

    # -- building

    def _build_library(self) -> QWidget:
        page = QWidget()
        page.setObjectName("quickPlain")
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 4, 0, 8)
        column.setSpacing(0)
        column.addWidget(text_label(
            "Click a profile to edit it. Select its tile on Quick Record to use it for Start.",
            "quickNote", wrap=True))
        column.addSpacing(12)
        self.grid = _Grid()
        self.new_tile = NewProfileTile()
        self.new_tile.clicked.connect(lambda: self.new_profile())
        column.addWidget(self.grid)
        self.ideas_label = text_label("Start from an idea", "quickSection")
        self.ideas_label.setContentsMargins(0, 22, 0, 8)
        column.addWidget(self.ideas_label)
        self.ideas = _Grid()
        column.addWidget(self.ideas)
        column.addSpacing(18)
        model = QHBoxLayout()
        model.setSpacing(8)
        self.model_note = text_label("", "quickNote", wrap=True)
        model.addWidget(self.model_note, 1)
        self.model_button = link_button("Change model")
        self.model_button.clicked.connect(self.model_requested)
        model.addWidget(self.model_button)
        column.addLayout(model)
        self.library_message = text_label("", "quickNotice", wrap=True)
        self.library_message.hide()
        column.addWidget(self.library_message)
        return page

    def _build_editor(self) -> QWidget:
        page = QWidget()
        page.setObjectName("quickPlain")
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 8)
        column.setSpacing(12)

        self.back_button = link_button("‹  All profiles")
        self.back_button.clicked.connect(self.close_editor)
        actions = QWidget()
        actions.setObjectName("quickPlain")
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.duplicate_button = neutral_button(Button("Duplicate"))
        self.duplicate_button.clicked.connect(self.duplicate_profile)
        self.delete_button = neutral_button(Button("Delete"))
        self.delete_button.clicked.connect(self.delete_profile)
        self.save_button = compact_primary_button(Button("Save"))
        self.save_button.clicked.connect(self.save_profile)
        for button in (self.duplicate_button, self.delete_button, self.save_button):
            fit_compact_button(button)
            row.addWidget(button)
        back = QWidget()
        back.setObjectName("quickPlain")
        lead = QHBoxLayout(back)
        lead.setContentsMargins(0, 0, 0, 0)
        lead.addWidget(self.back_button)
        lead.addStretch(1)
        self._bar = Reflow(back, actions)
        column.addWidget(self._bar)
        self.message = text_label("", "profileMessage", wrap=True)
        self.message.hide()
        column.addWidget(self.message)

        column.addWidget(self._build_hero())
        cards = self._cards = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        cards.setSpacing(12)
        cards.addWidget(self._build_uses(), 1)
        self.try_card = TryCard()
        self.try_card.model_requested.connect(self.model_requested)
        # Once the page has grown to hold the answer.
        self._reveal_answer = QTimer(self)
        self._reveal_answer.setSingleShot(True)
        self._reveal_answer.timeout.connect(self._scroll_to_answer)
        self.try_card.answered.connect(lambda: self._reveal_answer.start(30))
        cards.addWidget(self.try_card, 1)
        column.addLayout(cards)
        return page

    def _build_hero(self) -> QWidget:
        hero = self.hero = StagePane()
        column = QVBoxLayout(hero)
        column.setContentsMargins(20, 18, 20, 14)
        column.setSpacing(8)
        title = QWidget()
        title.setObjectName("quickPlain")
        head = QHBoxLayout(title)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(14)
        self.badge = LookBadge()
        self.badge.icon_picked.connect(self._pick_icon)
        head.addWidget(self.badge)
        self.name_edit = QLineEdit()
        self.name_edit.setObjectName("profileName")
        self.name_edit.setMaxLength(80)
        self.name_edit.setAccessibleName("Profile name")
        self.name_edit.setPlaceholderText("Name this profile")
        self.name_edit.textChanged.connect(self._edited)
        head.addWidget(self.name_edit, 1)
        self.colors = ColorDots()
        self.colors.picked.connect(self._pick_color)
        # The colours go under the name when there is no room beside it.
        self._head = Reflow(title, self.colors, lead_width=260)
        column.addWidget(self._head)
        column.addSpacing(4)
        label = text_label("What should come back?", "quickSection")
        column.addWidget(label)
        self.instructions_edit = QTextEdit()
        self.instructions_edit.setObjectName("profileField")
        self.instructions_edit.setAcceptRichText(False)
        self.instructions_edit.setTabChangesFocus(True)
        self.instructions_edit.setAccessibleName("What should come back")
        self.instructions_edit.setPlaceholderText(
            "The layout, the tone, any headings, what to leave out…")
        self.instructions_edit.textChanged.connect(self._edited)
        label.setBuddy(self.instructions_edit)
        column.addWidget(self.instructions_edit)

        self.starters = QWidget()
        self.starters.setObjectName("quickPlain")
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.starters.setSizePolicy(policy)
        flow = FlowLayout(self.starters, spacing=8)
        flow.addWidget(text_label("Or start from", "quickNote"))
        for idea in PROFILE_IDEAS:
            chip = link_button(literal_ampersands(idea.name))
            chip.setObjectName("profileChip")
            chip.clicked.connect(lambda _checked=False, chosen=idea: self.use_template(chosen))
            flow.addWidget(chip)
        column.addWidget(self.starters)
        self.rules_check = SwitchOption("Also follow my learned rules")
        self.rules_check.setToolTip("Your spellings and preferences from Learned rules. The format wins a conflict.")
        self.rules_check.toggled.connect(self._edited)
        column.addWidget(self.rules_check)
        return hero

    def _build_uses(self) -> QWidget:
        card = QFrame()
        card.setObjectName("quickCard")
        column = QVBoxLayout(card)
        column.setContentsMargins(18, 14, 18, 14)
        column.setSpacing(8)
        column.addWidget(text_label("When to use it", "quickCardTitle"))

        label = text_label("Its own shortcut", "quickSection")
        column.addWidget(label)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.hotkey_input = ProfileHotkeyInput()
        self.hotkey_input.capture_changed.connect(self.capture_changed)
        self.hotkey_input.textChanged.connect(self._edited)
        label.setBuddy(self.hotkey_input)
        row.addWidget(self.hotkey_input, 1)
        self.clear_hotkey = neutral_button(Button("Clear"))
        fit_compact_button(self.clear_hotkey)
        self.clear_hotkey.setAccessibleName("Clear the shortcut")
        self.clear_hotkey.clicked.connect(lambda: self.hotkey_input.set_hotkey(""))
        row.addWidget(self.clear_hotkey)
        column.addLayout(row)
        column.addWidget(text_label(
            "Works in any app. Press once to record, again to stop.", "quickNote", wrap=True))
        column.addSpacing(6)

        column.addWidget(text_label("Automatically, in these apps and sites", "quickSection"))
        self.targets = TargetChips()
        self.targets.changed.connect(self._edited)
        column.addWidget(self.targets)
        self.automatic_note = text_label("", "quickNote", wrap=True)
        column.addWidget(self.automatic_note)
        self.automatic_link = link_button("Fix this")
        self.automatic_link.clicked.connect(
            lambda: self.destination_requested.emit(self.automatic_link.property("destination")))
        column.addWidget(self.automatic_link)
        column.addSpacing(6)
        self.default_check = SwitchOption("For Start and the record shortcut")
        self.default_check.toggled.connect(self._edited)
        column.addWidget(self.default_check)
        column.addStretch(1)
        return card

    # -- layout

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and hasattr(self, "_growth"):
            self._fit()

    def _fit(self) -> None:
        if not hasattr(self, "_cards"):
            return
        self.instructions_edit.setFixedHeight(scaled(INSTRUCTIONS_HEIGHT))
        self._cards.setDirection(
            QBoxLayout.Direction.LeftToRight if self.width() >= scaled(CARDS_WIDTH)
            else QBoxLayout.Direction.TopToBottom)
        self._bar.refit()
        self._head.refit()

    def _scroll_area(self) -> QScrollArea | None:
        """The page's scroller, which belongs to Settings."""
        area = self.parentWidget()
        while area is not None and not isinstance(area, QScrollArea):
            area = area.parentWidget()
        return area

    def _scroll_to_top(self) -> None:
        area = self._scroll_area()
        if area is not None:
            area.verticalScrollBar().setValue(0)

    def _scroll_to_answer(self) -> None:
        area = self._scroll_area()
        if area is not None:
            area.ensureWidgetVisible(self.try_card.result, 0, 16)

    # -- the library

    @property
    def editing(self) -> bool:
        return self._saved is not None

    def show_library(self) -> None:
        """Show every profile, dropping whatever the editor holds."""
        self._settle()
        self.hotkey_input.cancel_capture()
        self.try_card.reset()
        self._saved = None
        self._profile_id = ""
        self._fill_library()
        self.editor.hide()
        self.library.show()
        self._scroll_to_top()

    def close_editor(self) -> bool:
        """Back to the library, asking about unsaved changes; False when they stay."""
        if not self._save_before_switch():
            return False
        tile_id = self._profile_id
        self.show_library()
        tile = self.tiles.get(tile_id)
        if tile is not None:
            tile.setFocus()
        return True

    def _fill_library(self) -> None:
        settings = self.manager.load_all_settings()
        profiles = load_cleanup_profiles(settings)
        default = start_profile_id(settings)
        footer = any(profile.targets for profile in profiles)
        self.tiles = {}
        # First here as on Quick Record, and at no place of its own, so the
        # other profiles keep the colours their order gives them.
        for place, profile in enumerate((STANDARD_CLEANUP, *profiles), -1):
            tile = LibraryTile(
                profile, profile_look(profile, place),
                format_hotkey_display(profile.hotkey) if profile.hotkey else "", footer=footer)
            tile.set_default(profile.id == default)
            tile.clicked.connect(lambda _checked=False, pid=profile.id: self.open_profile(pid))
            if is_standard_cleanup(profile):
                tile.setAccessibleName("Open the AI cleanup settings")
                tile.setToolTip("Its level, prompt and model are in AI cleanup\nRight-click for more")
            tile.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tile.customContextMenuRequested.connect(
                lambda pos, source=tile: self._tile_menu(source).popup(source.mapToGlobal(pos)))
            self.tiles[profile.id] = tile
        self.new_tile.tile_height = TILE_HEIGHT + (FOOTER_HEIGHT if footer else 0)
        self.new_tile.updateGeometry()
        self.grid.set_tiles([*self.tiles.values(), self.new_tile])

        have = {profile.name.casefold() for profile in profiles}
        ideas = [idea for idea in PROFILE_IDEAS if idea.name.casefold() not in have][:IDEAS_SHOWN]
        self.idea_tiles = [IdeaTile(idea) for idea in ideas]
        for tile in self.idea_tiles:
            tile.clicked.connect(lambda _checked=False, chosen=tile.idea: self.new_profile(chosen))
        self.ideas.set_tiles(self.idea_tiles)
        self.ideas_label.setVisible(bool(ideas))
        self.ideas.setVisible(bool(ideas))
        self.model_note.setText(
            f"Profiles are written by {self._provider(settings)}, your AI cleanup choice. "
            "Recording with one always uses it, even when Start uses plain dictation.")
        self.library_message.hide()

    @staticmethod
    def _provider(settings) -> str:
        return (profile_display_name(resolve_transcript_cleanup_provider(settings), settings)
                or "your provider")

    def _tile_menu(self, tile: LibraryTile):
        profile_id = tile.profile.id
        menu = context_menu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        standard = is_standard_cleanup(tile.profile)
        menu.addAction("Cleanup settings" if standard else "Edit").triggered.connect(
            lambda: self.open_profile(profile_id))
        if not standard:
            menu.addAction("Duplicate").triggered.connect(lambda: self._duplicate(tile.profile))
        if tile.is_default:
            menu.addAction("Stop using it for Start").triggered.connect(self._clear_default)
        else:
            menu.addAction("Use for Start and the record shortcut").triggered.connect(
                lambda: self._set_default(profile_id))
        if not standard:
            menu.addSeparator()
            menu.addAction("Delete…").triggered.connect(lambda: self._delete(tile.profile))
        return menu

    def _clear_default(self) -> None:
        """Back from a saved profile to what cleanup is set to; from standard cleanup, to none."""
        settings = self.manager.load_all_settings()
        chosen = start_profile_id(settings) != STANDARD_CLEANUP.id
        cleans = SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings)
        self._set_default(STANDARD_CLEANUP.id if chosen and cleans else "")

    def _set_default(self, profile_id: str) -> None:
        self.manager.mutate_settings(lambda settings: choose_start_profile(settings, profile_id))
        self._fill_library()
        self.profiles_changed.emit()

    # -- opening the editor

    def open_profile(self, profile_id: str) -> bool:
        """Open a saved profile, asking first about unsaved changes to another one.

        Standard cleanup has no editor here: its settings are the AI cleanup page.
        """
        if profile_id == STANDARD_CLEANUP.id:
            self.destination_requested.emit(CLEANUP)
            return False
        if self.editing and self._profile_id == profile_id:
            return True
        if not self._save_before_switch():
            return False
        profile = find_cleanup_profile(self.manager.load_all_settings(), profile_id)
        if profile is None:
            self.show_library()
            return False
        start = self._tile_rect(self.tiles.get(profile_id))
        self._show_profile(profile)
        self._grow_from(start)
        return True

    def new_profile(self, idea: CleanupProfile | None = None) -> None:
        """Open an empty profile, or one that starts as ``idea``."""
        if not self._save_before_switch():
            return
        source = next((t for t in self.idea_tiles if t.idea is idea), self.new_tile)
        start = self._tile_rect(source)
        draft = CleanupProfile(uuid4().hex, "", "")
        if idea is not None:
            draft = replace(draft, name=idea.name, instructions=idea.instructions)
        self._show_profile(draft, new=True)
        self._grow_from(start)
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def _tile_rect(self, tile: QWidget | None) -> QRect | None:
        if tile is None or not self.library.isVisible() or tile.visibleRegion().isEmpty():
            return None
        return QRect(tile.mapToGlobal(tile.rect().topLeft()), tile.size())

    def _grow_from(self, on_screen: QRect | None) -> None:
        """Grow the clicked tile into the profile's card while the rest fades in."""
        if on_screen is None:
            return
        self._settle()
        self.layout().activate()
        self.editor.layout().activate()
        start = QRect(self.mapFromGlobal(on_screen.topLeft()), on_screen.size())
        end = QRect(self.hero.mapTo(self, self.hero.rect().topLeft()), self.hero.size())
        effect = QGraphicsOpacityEffect(self.editor)
        effect.setOpacity(0.0)
        self.editor.setGraphicsEffect(effect)
        fade = QPropertyAnimation(effect, b"opacity", effect)
        fade.setDuration(GROW_MS)
        fade.setStartValue(0.0)
        fade.setKeyValueAt(0.6, 0.0)
        fade.setEndValue(1.0)
        fade.start()
        self._growth.start(start, self.hero.tint, end)

    def _settle(self) -> None:
        """End the growing tile, wherever it got to."""
        self._growth.stop()
        self.editor.setGraphicsEffect(None)

    def _show_profile(self, profile: CleanupProfile, *, new: bool = False, touched: bool = False) -> None:
        """Fill the editor. ``touched`` counts what it shows as unsaved work already."""
        settings = self.manager.load_all_settings()
        profiles = load_cleanup_profiles(settings)
        self._loading = True
        self.hotkey_input.cancel_capture()
        self._profile_id = profile.id
        self._is_new = new
        self._place_in_list = next(
            (index for index, each in enumerate(profiles) if each.id == profile.id), len(profiles))
        self._color, self._icon = profile.color, profile.icon
        self.name_edit.setText(profile.name)
        self.name_edit.setCursorPosition(0)
        self.instructions_edit.setPlainText(profile.instructions)
        self.hotkey_input.set_hotkey(profile.hotkey)
        self.rules_check.setChecked(profile.use_learned_rules)
        self.targets.set_names(profile.targets)
        self._saved_default = SettingsKey.QUICK_RECORD_PROFILE.read(settings) == profile.id
        self.default_check.setChecked(self._saved_default)
        self._loading = False
        self._saved = CleanupProfile(profile.id, "", "") if touched else self._draft()
        self.try_card.reset()
        self.try_card.show_provider(self._provider(settings))
        self._say("")
        self._blocker = automatic_blocker(settings)
        self.library.hide()
        self.editor.show()
        self._edited()
        self._fit()
        self._scroll_to_top()

    # -- editing

    def _draft(self) -> CleanupProfile:
        return CleanupProfile(
            self._profile_id,
            self.name_edit.text().strip(),
            self.instructions_edit.toPlainText().strip(),
            self.hotkey_input.hotkey,
            self.rules_check.isChecked(),
            self.targets.names(),
            self._color,
            self._icon,
        )

    def look(self) -> Look:
        """The open profile's look as it stands, saved or not."""
        return profile_look(self._draft(), self._place_in_list)

    def _pick_color(self, name: str) -> None:
        self._color = name
        self._edited()

    def _pick_icon(self, name: str) -> None:
        self._icon = name if name in ICONS else ""
        self._edited()

    def _edited(self, *_args) -> None:
        """Bring everything that follows from the fields up to date."""
        if self._loading or self._saved is None:
            return
        draft, look = self._draft(), self.look()
        self.hero.set_tint(look.tint)
        self.badge.set_look(look, self._icon)
        self.colors.show_color(look.tint.name)
        self.try_card.set_profile(draft, look.tint)
        self.starters.setVisible(self._is_new and not draft.instructions)
        self.clear_hotkey.setEnabled(bool(draft.hotkey))
        self.delete_button.setVisible(not self._is_new)
        self.duplicate_button.setVisible(not self._is_new)
        self.save_button.setEnabled(self._is_new or self.has_unsaved_changes())
        text, destination = self._blocker if draft.targets else ("", "")
        self.automatic_note.setText(text)
        self.automatic_note.setVisible(bool(text))
        self.automatic_link.setProperty("destination", destination)
        self.automatic_link.setVisible(bool(destination))

    def _say(self, text: str, *, problem: bool = False) -> None:
        self.message.setText(text)
        set_style_property(self.message, "problem", problem)
        self.message.setVisible(bool(text))

    def use_template(self, idea: CleanupProfile) -> None:
        """Fill the empty instructions with ``idea``'s, and its name if there is none."""
        if not self.name_edit.text().strip():
            self.name_edit.setText(idea.name)
        self.instructions_edit.setPlainText(idea.instructions)
        self.instructions_edit.setFocus()

    # -- drafts

    def has_unsaved_changes(self) -> bool:
        return self._saved is not None and (
            self._draft() != self._saved or self.default_check.isChecked() != self._saved_default)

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
        self.show_library()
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

    def refresh(self) -> None:
        """Settings changed elsewhere: show them, without touching a draft in progress."""
        if not self.editing:
            self._fill_library()
            return
        settings = self.manager.load_all_settings()
        self._blocker = automatic_blocker(settings)
        self.try_card.show_provider(self._provider(settings))
        if self._is_new or self.has_unsaved_changes():
            self._follow_saved_hotkey(settings)
            self._edited()
            return
        saved = find_cleanup_profile(settings, self._profile_id)
        default = SettingsKey.QUICK_RECORD_PROFILE.read(settings) == self._profile_id
        if saved is None:
            self.show_library()
        elif saved != self._saved or default != self._saved_default:
            self._show_profile(saved)
        else:
            self._edited()

    def _follow_saved_hotkey(self, settings) -> None:
        """Take a shortcut saved elsewhere (the Hotkeys page) into the draft, unless you changed it."""
        saved = find_cleanup_profile(settings, self._profile_id)
        if saved is None or saved.hotkey == self._saved.hotkey:
            return
        if self.hotkey_input.hotkey == self._saved.hotkey:
            self.hotkey_input.set_hotkey(saved.hotkey)
        self._saved = replace(self._saved, hotkey=saved.hotkey)

    # -- actions

    def duplicate_profile(self) -> None:
        source = self._draft()
        if self._save_before_switch():
            self._duplicate(source)

    def _duplicate(self, source: CleanupProfile) -> None:
        names = {p.name.casefold() for p in load_cleanup_profiles(self.manager.load_all_settings())}
        name = f"{source.name[:65]} copy"
        suffix = 2
        while name.casefold() in names:
            name = f"{source.name[:65]} copy {suffix}"
            suffix += 1
        # Its shortcut and apps stay with the original: only one profile can have them.
        copy = replace(source, id=uuid4().hex, name=name, hotkey="", targets=())
        # A duplicate is a draft until saved.
        self._show_profile(copy, new=True, touched=True)
        self.name_edit.setFocus()
        self.name_edit.selectAll()

    def save_profile(self) -> bool:
        self.hotkey_input.cancel_capture()
        profile, default = self._draft(), self.default_check.isChecked()

        def save(settings) -> None:
            save_cleanup_profile(settings, profile)
            if default != self._saved_default:
                settings[SettingsKey.QUICK_RECORD_PROFILE] = profile.id if default else ""

        try:
            self.manager.mutate_settings(save)
        except Exception as exc:
            if not isinstance(exc, ValueError):  # ValueError is a validation message.
                logger.warning("Could not save the cleanup profile", exc_info=True)
            self._say(str(exc), problem=True)
            self._scroll_to_top()
            return False
        self._saved, self._saved_default, self._is_new = profile, default, False
        self._blocker = automatic_blocker(self.manager.load_all_settings())
        # A name still being typed is a chip now.
        self.targets.set_names(profile.targets)
        self._edited()
        self._fit()
        self._say(f"Saved. {profile.name} is on Quick Record.")
        self.profiles_changed.emit()
        return True

    def delete_profile(self) -> None:
        saved = find_cleanup_profile(self.manager.load_all_settings(), self._profile_id)
        if saved is not None:
            self._delete(saved)

    def _delete(self, profile: CleanupProfile) -> None:
        answer = QMessageBox.question(
            self,
            "Delete profile?",
            f"Delete {profile.name} and its recording shortcut?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.manager.mutate_settings(
                lambda settings: delete_cleanup_profile(settings, profile.id))
        except Exception as exc:
            logger.warning("Could not delete the cleanup profile", exc_info=True)
            if self.editing:
                self._say(str(exc), problem=True)
            else:
                self.library_message.setText(str(exc))
                self.library_message.show()
            return
        self.show_library()
        self.profiles_changed.emit()
