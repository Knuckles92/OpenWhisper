from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from ui_qt.utils.desktop import compositor_managed
from ui_qt.utils.font_scale import apply_scaled_font
from ui_qt.widgets.buttons import (
    Button, DangerButton, HotkeyHintFilter, SuccessButton, WarningButton,
)


class CompactRecordController(QWidget):
    record_requested = pyqtSignal()
    stop_requested = pyqtSignal()
    cancel_requested = pyqtSignal()

    _FOOTER_BAR_STYLE = """
        QWidget#footerBar {
            background-color: @bg;
            border-top: 1px solid @border-subtle;
        }
    """

    _TRAY_BUTTON_STYLE = """
        QPushButton#trayButton {
            background-color: @surface;
            color: @text-body;
            border: 1px solid @border;
            border-radius: 8px;
            padding: 6px 18px;
            font-weight: 600;
            font-size: 13px;
        }
        QPushButton#trayButton:hover {
            background-color: @accent;
            color: @on-accent;
            border: 1px solid @accent;
        }
        QPushButton#trayButton:pressed {
            background-color: @accent-pressed;
            color: @on-accent;
        }
    """

    _SETTINGS_BUTTON_STYLE = """
        QPushButton#settingsButton {
            background-color: @surface;
            color: @accent-cyan;
            border: 1px solid @border;
            border-radius: 8px;
            padding: 6px 18px;
            font-weight: 600;
            font-size: 13px;
        }
        QPushButton#settingsButton:hover {
            background-color: @accent;
            color: @on-accent;
            border: 1px solid @accent;
        }
        QPushButton#settingsButton:pressed {
            background-color: @accent-pressed;
            color: @on-accent;
        }
    """

    _QUIT_BUTTON_STYLE = """
        QPushButton#quitButton {
            background-color: @surface;
            color: @danger-text;
            border: 1px solid @border;
            border-radius: 8px;
            padding: 6px 18px;
            font-weight: 600;
            font-size: 13px;
        }
        QPushButton#quitButton:hover {
            background-color: @danger;
            color: @on-accent;
            border: 1px solid @danger;
        }
        QPushButton#quitButton:pressed {
            background-color: @danger-pressed;
            color: @on-accent;
        }
    """

    def __init__(self, quit_shortcut: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("compactRecordController")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        layout = QVBoxLayout()
        outer.addLayout(layout, 1)
        outer.addWidget(self._build_footer(quit_shortcut))
        layout.setContentsMargins(12, 18, 12, 18)
        layout.setSpacing(14)
        layout.addStretch()

        self.status_label = QLabel("Ready to record")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        apply_scaled_font(self.status_label, 13)
        layout.addWidget(self.status_label)

        button_layout = QHBoxLayout()
        button_layout.setContentsMargins(0, 0, 0, 0)
        button_layout.setSpacing(8)

        self.record_button = SuccessButton("Record")
        self.stop_button = DangerButton("Stop")
        self.cancel_button = WarningButton("Cancel")
        for button in (self.record_button, self.stop_button, self.cancel_button):
            button.set_base_minimum_size(88, 44)
            button_layout.addWidget(button, stretch=1)

        self.stop_button.set_active(False)
        self.cancel_button.set_active(False)

        self.record_button.clicked.connect(self.record_requested)
        self.stop_button.clicked.connect(self.stop_requested)
        self.cancel_button.clicked.connect(self.cancel_requested)

        layout.addLayout(button_layout)
        layout.addStretch()

    def _build_footer(self, quit_shortcut: str) -> QWidget:
        """The app's own buttons, which the full window keeps on its rail and in its menus."""
        footer = QWidget()
        footer.setObjectName("footerBar")
        footer.setFixedHeight(48)
        footer.setStyleSheet(self._FOOTER_BAR_STYLE)
        row = QHBoxLayout(footer)
        row.setContentsMargins(16, 7, 16, 7)
        row.setSpacing(10)
        row.addStretch()

        hides = compositor_managed()
        self.tray_button = Button("Hide" if hides else "Minimize to Tray")
        self.tray_button.setObjectName("trayButton")
        self.tray_button.setMinimumWidth(60 if hides else 140)
        self.tray_button.setToolTip("Hide OpenWhisper in the system tray")
        self.tray_button.setStyleSheet(self._TRAY_BUTTON_STYLE)

        self.settings_button = QPushButton("Settings")
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setMinimumWidth(100)
        self.settings_button.setStyleSheet(self._SETTINGS_BUTTON_STYLE)
        self.settings_button.setToolTip("Settings, models, and downloads")

        self.quit_button = QPushButton("Quit")
        self.quit_button.setObjectName("quitButton")
        self.quit_button.setMinimumWidth(100)
        self.quit_button.setStyleSheet(self._QUIT_BUTTON_STYLE)
        HotkeyHintFilter(self.quit_button, quit_shortcut)

        for button in (self.tray_button, self.settings_button, self.quit_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(34)
            row.addWidget(button)
        row.addStretch()
        return footer

    def set_recording_state(self, recording: bool) -> None:
        self.record_button.set_active(not recording)
        self.record_button.setText("Recording" if recording else "Record")
        self.stop_button.set_active(recording)
        self.cancel_button.set_active(recording)

    def set_status(self, status_text: str) -> None:
        self.status_label.setText(status_text)

    def update_hotkeys(self, record_key: str, cancel_key: str, minimize_key: str = "") -> None:
        self.record_button.set_hotkey(record_key)
        self.stop_button.set_hotkey(record_key)
        self.cancel_button.set_hotkey(cancel_key)
        self.tray_button.set_hotkey(minimize_key)
