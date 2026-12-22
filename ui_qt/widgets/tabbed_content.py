"""The main window's modes: the page stack, and which one the rail shows as open."""
import logging
import sys
from typing import Optional
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QStackedWidget
from PyQt6.QtCore import QTimer, pyqtSignal

from meeting.platform import (
    linux_meeting_implementation_ready,
    meeting_mode_supported,
    meeting_unsupported_os_name,
)
from services.settings import (
    SettingsKey,
    resolve_meeting_linux_preview_ack,
    resolve_meeting_unsupported_platform_ack,
    settings_manager,
)
from ui_qt.widgets.mode_rail import ModeRail

logger = logging.getLogger(__name__)


class TabbedContentWidget(QWidget):
    """The stacked mode pages, and the rail that switches them.

    ``rail`` is not laid out here: the window puts it down its own left side.
    """

    tab_changed = pyqtSignal(int)
    #: A person opened a mode from the rail, the open one included.
    tab_chosen = pyqtSignal(int)

    #: In the order of ``ModeRail.MODES``.
    TAB_QUICK_RECORD = 0
    TAB_WALKTHROUGH = 1
    TAB_MEETING_MODE = 2

    #: What ``LAST_TAB_INDEX`` stores for each tab: the historical IDs so a
    #: saved tab still opens the same one (saved Upload File = 1 falls back to
    #: Quick Record, where file upload now lives).
    SAVED_TAB_IDS = {
        TAB_QUICK_RECORD: 0,
        TAB_MEETING_MODE: 2,
        TAB_WALKTHROUGH: 3,
    }

    def __init__(self, parent=None):
        super().__init__(parent)

        self._last_saved_tab_index: Optional[int] = None
        self._pending_tab_index: Optional[int] = None
        self._index = self.TAB_QUICK_RECORD
        self._meeting_unlocked = True
        self._tab_save_timer = QTimer(self)
        self._tab_save_timer.setSingleShot(True)
        self._tab_save_timer.timeout.connect(self._save_pending_tab_selection)

        self._setup_ui()
        self._init_meeting_tab_lock()
        self._restore_last_tab()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        # With the pages' own margin, as much air above a page as below it.
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(0)

        self.rail = ModeRail()
        self.rail.mode_chosen.connect(self._on_mode_chosen)

        if sys.platform == "darwin" and getattr(sys, "frozen", False):
            from ui_qt.widgets.macos_signing_notice import MacSigningNotice

            layout.addWidget(MacSigningNotice())

        self.stack = QStackedWidget()
        self.stack.setObjectName("contentStack")
        layout.addWidget(self.stack, stretch=1)

    def _init_meeting_tab_lock(self) -> None:
        """Draw Meeting Mode quieter on unsupported OSes, before and after the first ack."""
        supported = meeting_mode_supported()
        acknowledged = (
            resolve_meeting_linux_preview_ack()
            if self._meeting_is_preview() else resolve_meeting_unsupported_platform_ack()
        )
        self._meeting_unlocked = supported or acknowledged
        self.rail.modes[self.TAB_MEETING_MODE].set_muted(not supported)
        self._apply_meeting_tab_tooltip()

    @staticmethod
    def _meeting_is_preview() -> bool:
        """Linux with capture implemented but not publicly supported yet."""
        return sys.platform.startswith("linux") and linux_meeting_implementation_ready()

    def _apply_meeting_tab_tooltip(self) -> None:
        meeting = self.rail.modes[self.TAB_MEETING_MODE]
        if meeting_mode_supported():
            meeting.set_tip("Meeting Mode is in beta. Transcripts and insights may be inaccurate.")
            return
        os_name = meeting_unsupported_os_name()
        if self._meeting_is_preview():
            if self._meeting_unlocked:
                tip = (
                    f"Meeting Mode on {os_name} is a preview; "
                    "capture is implemented but not publicly supported yet."
                )
            else:
                tip = (
                    f"Meeting Mode on {os_name} is a preview "
                    "(not publicly supported yet). Click to continue."
                )
        elif self._meeting_unlocked:
            tip = (
                f"Meeting Mode is unsupported on {os_name}; "
                "system audio is unavailable."
            )
        else:
            tip = (
                f"Meeting Mode is not supported on {os_name}. "
                "Click to continue anyway."
            )
        meeting.set_tip(tip)

    def meeting_tab_is_locked(self) -> bool:
        """True when Meeting Mode still needs its platform acknowledgement."""
        return not meeting_mode_supported() and not self._meeting_unlocked

    def unlock_meeting_tab(self) -> None:
        """Record that the unsupported-platform warning was accepted."""
        self._meeting_unlocked = True
        self._apply_meeting_tab_tooltip()

    def _on_mode_chosen(self, index: int) -> None:
        if index == self.TAB_MEETING_MODE and self.meeting_tab_is_locked():
            self._ask_to_unlock_meeting()
            if self.meeting_tab_is_locked():
                return
        self.set_current_index(index)
        self.tab_chosen.emit(index)

    def _ask_to_unlock_meeting(self) -> None:
        """Prompt for the first-time platform acknowledgement."""
        from ui_qt.dialogs.meeting_unsupported_dialog import (
            acknowledge_unsupported_meeting_mode,
        )

        if not acknowledge_unsupported_meeting_mode(self.window()):
            return
        self.unlock_meeting_tab()

    def _restore_last_tab(self):
        try:
            settings = settings_manager.load_all_settings()
            saved = SettingsKey.LAST_TAB_INDEX.read(settings)
            last_tab = next(
                (tab for tab, saved_id in self.SAVED_TAB_IDS.items() if saved_id == saved),
                self.TAB_QUICK_RECORD,
            )
            if last_tab == self.TAB_MEETING_MODE and self.meeting_tab_is_locked():
                last_tab = self.TAB_QUICK_RECORD
            self._last_saved_tab_index = last_tab
            self._index = last_tab
        except Exception as e:
            logger.warning(f"Failed to restore last tab: {e}", exc_info=True)
        self.rail.set_current(self._index)

    def set_current_index(self, index: int):
        if index == self._index or index not in self.SAVED_TAB_IDS:
            return
        self._index = index
        self.rail.set_current(index)
        self.stack.setCurrentIndex(index)
        self._schedule_tab_selection_save(index)
        self.tab_changed.emit(index)
        logger.debug(f"Tab changed to index {index}")

    def _schedule_tab_selection_save(self, index: int) -> None:
        """Persist tab selection after the UI has had time to switch."""
        if index == self._last_saved_tab_index:
            self._pending_tab_index = None
            if self._tab_save_timer.isActive():
                self._tab_save_timer.stop()
            return

        self._pending_tab_index = index
        self._tab_save_timer.start(250)

    def _save_pending_tab_selection(self) -> None:
        """Save the most recent tab selection outside the tab-click path."""
        if self._pending_tab_index is None:
            return

        index = self._pending_tab_index
        self._pending_tab_index = None

        try:
            settings_manager.save_setting(SettingsKey.LAST_TAB_INDEX, self.SAVED_TAB_IDS[index])
            self._last_saved_tab_index = index
        except Exception as e:
            logger.warning(f"Failed to save tab selection: {e}", exc_info=True)

    def flush_pending_tab_selection(self) -> None:
        """Synchronously persist any queued tab selection."""
        if self._tab_save_timer.isActive():
            self._tab_save_timer.stop()
        self._save_pending_tab_selection()

    def add_tab(self, widget: QWidget, title: str) -> int:
        index = self.stack.addWidget(widget)
        if index == self._index:
            # The saved tab was chosen before there were pages to show.
            self.stack.setCurrentIndex(index)
        logger.debug(f"Added tab '{title}' at index {index}")
        return index

    def set_meeting_active(self, active: bool) -> None:
        """A walkthrough waits for the meeting to end; Quick Record does not."""
        walkthrough = self.rail.modes[self.TAB_WALKTHROUGH]
        walkthrough.setEnabled(not active)
        walkthrough.set_tip("Available when the meeting ends." if active else "")

    def current_index(self) -> int:
        return self._index
