from typing import Optional

from PyQt6.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont

from services.cleanup.format_utils import format_audio_duration, format_file_size, format_short_duration
from ui_qt.utils.font_scale import apply_scaled_font


def remote_timing_text(remote) -> str:
    """Where a remote engine's pass went, as "on jed · 31 ms network".

    ``remote`` is a ``RemoteTiming`` or None. The network share is only shown
    when the host timed every request (older hosts don't).
    """
    if remote is None or not remote.host:
        return ""
    text = f"on {remote.host}"
    network = remote.network_s
    if network is not None and remote.requests:
        text += f" · {format_short_duration(network)} network"
    return text


class TranscriptionStatsWidget(QWidget):
    visibility_changed = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("statsWidget")
        self._setup_ui()
        self.hide()

    def _setup_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(24)

        main_layout.addStretch()

        self.transcription_time_widget = self._create_stat_item(
            "Transcription Time",
            "--"
        )
        # Which computer did the work, under the time, for a remote engine.
        detail = QLabel()
        detail.setObjectName("statsRemoteDetail")
        apply_scaled_font(detail, 9)
        detail.setStyleSheet("color: @accent;")
        detail.hide()
        self.transcription_time_widget.layout().addWidget(detail)
        self.transcription_time_widget.detail_label = detail
        # Top-aligned, so the labels and values stay in line and the detail
        # hangs below the time.
        main_layout.addWidget(self.transcription_time_widget, 0, Qt.AlignmentFlag.AlignTop)

        main_layout.addWidget(self._create_separator())

        self.audio_duration_widget = self._create_stat_item(
            "Audio Duration",
            "--"
        )
        main_layout.addWidget(self.audio_duration_widget, 0, Qt.AlignmentFlag.AlignTop)

        main_layout.addWidget(self._create_separator())

        self.file_size_widget = self._create_stat_item(
            "File Size",
            "--"
        )
        main_layout.addWidget(self.file_size_widget, 0, Qt.AlignmentFlag.AlignTop)

        main_layout.addStretch()

    def _create_stat_item(self, label_text: str, value_text: str) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        label = QLabel(label_text)
        label.setObjectName("statsLabel")
        apply_scaled_font(label, 10)
        label.setStyleSheet("color: @text-secondary;")
        layout.addWidget(label)

        value = QLabel(value_text)
        value.setObjectName("statsValue")
        apply_scaled_font(value, 13, QFont.Weight.Bold)
        value.setStyleSheet("color: @text;")
        layout.addWidget(value)

        widget.value_label = value

        return widget

    def _create_separator(self) -> QWidget:
        separator = QWidget()
        separator.setFixedWidth(1)
        separator.setStyleSheet("background-color: @border;")
        return separator

    def set_stats(
        self,
        transcription_time: float,
        audio_duration: float,
        file_size: int,
        cleanup_time: Optional[float] = None,
        remote=None,
    ):
        self.transcription_time_widget.value_label.setText(
            format_audio_duration(transcription_time)
        )
        detail = remote_timing_text(remote)
        self.transcription_time_widget.detail_label.setText(detail)
        self.transcription_time_widget.detail_label.setVisible(bool(detail))
        self.audio_duration_widget.value_label.setText(
            format_audio_duration(audio_duration)
        )

        self.file_size_widget.value_label.setText(format_file_size(file_size))

        self.show()
        self.visibility_changed.emit(True)

    def clear(self):
        self.transcription_time_widget.value_label.setText("--")
        self.transcription_time_widget.detail_label.clear()
        self.transcription_time_widget.detail_label.hide()
        self.audio_duration_widget.value_label.setText("--")
        self.file_size_widget.value_label.setText("--")
        self.hide()
        self.visibility_changed.emit(False)
