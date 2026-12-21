"""Compact app chrome for a compositor-owned window."""

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenuBar, QPushButton

from services.system.desktop_session import use_omarchy_ui


class DesktopHeader(QFrame):
    """Application menus stay available; moving and sizing belong to Hyprland."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("desktopHeader")
        self.setStyleSheet("""
            QFrame#desktopHeader {
                background: @bg;
                border-bottom: 1px solid @border;
            }
            QLabel#desktopBrand {
                color: @text-heading;
                font-size: 13px;
                font-weight: 600;
                padding: 6px 0;
            }
            QLabel#desktopBadge {
                color: @accent;
                font-size: 10px;
                font-weight: 600;
                padding: 3px 6px;
                border: 1px solid @accent-muted;
            }
            QPushButton#titleHostModeButton {
                background-color: @surface-hover;
                color: @text-secondary;
                border: 1px solid @border;
                border-radius: 11px;
                padding: 2px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#titleHostModeButton:hover {
                background-color: @surface-active;
                color: @text-heading;
                border-color: @accent;
            }
            QPushButton#titleHostModeButton:checked {
                background-color: rgba(@success-rgb, 0.16);
                color: @success-text;
                border: 1px solid rgba(@success-rgb, 0.45);
            }
            QPushButton#titleHostModeButton:checked:hover {
                background-color: rgba(@success-rgb, 0.24);
            }
            QMenuBar { background: transparent; color: @text; border: none; }
            QMenuBar::item { padding: 6px 8px; }
            QMenuBar::item:selected { background: @surface-hover; }
        """)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(10)
        self.title_label = QLabel("OpenWhisper")
        self.title_label.setObjectName("desktopBrand")
        layout.addWidget(self.title_label)
        self.badge = QLabel("OMARCHY")
        self.badge.setObjectName("desktopBadge")
        self.badge.setVisible(use_omarchy_ui())
        layout.addWidget(self.badge)
        self.host_mode_button = QPushButton("Host Mode")
        self.host_mode_button.setObjectName("titleHostModeButton")
        self.host_mode_button.setCheckable(True)
        self.host_mode_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.host_mode_button.setFixedHeight(22)
        host_key = QKeySequence("Ctrl+Shift+H").toString(
            QKeySequence.SequenceFormat.NativeText
        )
        self.host_mode_button.setToolTip(
            f"Switch to Host Mode — primarily use this computer as a host ({host_key})"
        )
        self.host_mode_button.setAccessibleName("Toggle Host Mode")
        try:
            from services.system.edition import is_client_only

            if is_client_only():
                self.host_mode_button.hide()
        except Exception:
            pass
        layout.addWidget(self.host_mode_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch()
        self.menu_bar = QMenuBar()
        self.menu_bar.setNativeMenuBar(False)
        layout.addWidget(self.menu_bar, 0, Qt.AlignmentFlag.AlignVCenter)

    def add_notice(self, widget) -> None:
        """Place ``widget`` after the menus, at the trailing edge."""
        self.layout().addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def resizeEvent(self, event):
        self.badge.setVisible(use_omarchy_ui() and event.size().width() >= 520)
        super().resizeEvent(event)
