"""Desktop-only screenshot capture and viewer for a meeting recording."""

from pathlib import Path

from PyQt6.QtCore import QIODevice, QSaveFile, Qt
from PyQt6.QtGui import QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QSizePolicy,
    QVBoxLayout,
)

from meeting.persist.screenshots import list_screenshots, screenshot_name, timestamp
from ui_qt.widgets.buttons import Button, compact_primary_button, neutral_button


def save_screenshot(folder: str, seconds: int, image: QImage) -> None:
    """Never recreate a deleted spool or expose a partially written PNG."""
    if not folder or image.isNull():
        raise ValueError("Missing recording folder or empty screenshot")
    file = QSaveFile(str(Path(folder) / screenshot_name(seconds)))
    if not file.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(file.errorString())
    if not image.save(file, "PNG"):
        file.cancelWriting()
        raise OSError("PNG encoding failed")
    if not file.commit():
        raise OSError(file.errorString())


class MeetingScreenshots(QDialog):
    """Load only the selected screenshot, even for a long meeting."""

    def __init__(self, folder: str, parent=None):
        super().__init__(parent)
        self.setObjectName("meetingScreenshotsDialog")
        self.setWindowTitle("Meeting screenshots")
        self.resize(900, 560)
        self.shots = list_screenshots(folder)
        self.image = QImage()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        heading = QLabel("Screenshots by recording time")
        heading.setObjectName("headerLabel")
        layout.addWidget(heading)
        body = QHBoxLayout()
        body.setSpacing(12)
        layout.addLayout(body, 1)
        self.times = QListWidget()
        self.times.setAccessibleName("Screenshot time")
        self.times.setMaximumWidth(155)
        body.addWidget(self.times)
        self.preview = QLabel("No screenshots yet")
        self.preview.setObjectName("infoLabel")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        body.addWidget(self.preview, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        layout.addLayout(buttons)
        self.copy_button = neutral_button(Button("Copy image"))
        self.copy_button.clicked.connect(lambda: QApplication.clipboard().setImage(self.image))
        buttons.addWidget(self.copy_button)
        self.save_button = neutral_button(Button("Save as…"))
        self.save_button.clicked.connect(self._save_as)
        buttons.addWidget(self.save_button)
        buttons.addStretch()
        close = compact_primary_button(Button("Close"))
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        for seconds, _ in self.shots:
            self.times.addItem(timestamp(seconds))
        self.times.currentRowChanged.connect(self._load)
        self.copy_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.times.setCurrentRow(len(self.shots) - 1)

    def _load(self, row: int) -> None:
        if not 0 <= row < len(self.shots):
            return
        seconds, path = self.shots[row]
        self.preview.setAccessibleName(f"Screenshot at {timestamp(seconds)}")
        reader = QImageReader(str(path), b"png")
        reader.setAutoDetectImageFormat(False)
        self.image = reader.read()
        self.copy_button.setEnabled(not self.image.isNull())
        self.save_button.setEnabled(not self.image.isNull())
        if self.image.isNull():
            self.preview.setText("This screenshot could not be opened.")
        else:
            self._fit()

    def _fit(self) -> None:
        if not self.image.isNull():
            self.preview.setPixmap(QPixmap.fromImage(self.image).scaled(
                self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _save_as(self) -> None:
        seconds, _ = self.shots[self.times.currentRow()]
        name = "meeting-" + timestamp(seconds).replace(":", "-") + ".png"
        # Apply the suffix before the dialog's overwrite check.
        dialog = QFileDialog(self, "Save screenshot", "", "PNG (*.png)")
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setDefaultSuffix("png")
        dialog.selectFile(name)
        if dialog.exec() and not self.image.save(dialog.selectedFiles()[0], "PNG"):
            QMessageBox.warning(self, "Save screenshot", "Could not write that file.")
        dialog.deleteLater()
