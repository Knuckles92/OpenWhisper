"""Settings → Recording: the preferred microphone, its backups, and Home's mirror."""
import gc
import os
import threading
import time
import weakref
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QAbstractButton, QApplication, QComboBox, QLabel, QPushButton

from services.audio import audio_devices
from services.audio.audio_devices import InputDevice
from services.settings import SettingsKey
from ui_qt.dialogs import settings_cleanup_rules
from ui_qt.dialogs import settings_dialog as settings_dialog_module
from ui_qt.dialogs.settings_destinations import RECORDING
from ui_qt.dialogs.settings_microphones import SYSTEM_DEFAULT, entry_token, rail_value
from tests.fakes.personalize import assert_wrapped_labels_fit, large_fonts, settings_dialogs

MME, DSOUND = "MME", "Windows DirectSound"
USB = {"name": "Microphone (2- USB Audio Device", "hostapi": MME}
SNOWBALL = {"name": "Microphone (Blue Snowball )", "hostapi": MME}
LAPEL = {"name": "Microphone (Lapel)", "hostapi": MME}
DSOUND_USB = {"name": "Microphone (2- USB Audio Device)", "hostapi": DSOUND}
DEVICES = [
    InputDevice(0, "Microsoft Sound Mapper - Input", MME, 2, default_api=True),
    InputDevice(1, SNOWBALL["name"], MME, default_api=True),
    InputDevice(2, USB["name"], MME, label="Microphone (2- USB Audio Device)", default_api=True),
    InputDevice(3, "Microphone (Webcam)", MME, default_api=True),
    InputDevice(4, DSOUND_USB["name"], DSOUND),
    InputDevice(5, "Microphone (Webcam)", DSOUND),
]


def _pump_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        threading.Event().wait(0.001)
    assert predicate()


@pytest.fixture
def make_dialog(monkeypatch):
    devices = list(DEVICES)
    monkeypatch.setattr(settings_dialog_module.AudioRecorder, "get_input_devices", staticmethod(lambda: list(devices)))
    with settings_dialogs(mocks=("on_audio_device_changed",), get_loaded_model=lambda: None) as new:
        def build(values=None, *, wait=True):
            dialog, store = new(values)
            new.dialogs.clear()  # one test checks a closed dialog is freed
            dialog.select_destination(RECORDING)
            if wait:
                _pump_until(lambda: dialog._microphones is not None and dialog._microphones.devices is not None)
            return dialog, store

        build.devices = devices
        yield build


def _rows(dialog):
    layout = dialog._microphones.rows_layout
    return [layout.itemAt(i).widget() for i in range(layout.count())]


def _row_text(row):
    return [label.text() for label in row.findChildren(QLabel)]


def _button(row, kind):
    return next(button for button in row.findChildren(QPushButton) if button.property("kind") == kind)


def _combo_items(combo):
    return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]


def test_preferred_combo_lists_one_row_per_microphone_and_keeps_saved_ones(make_dialog):
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL, DSOUND_USB]})

    assert _combo_items(dialog.audio_device_combo) == [
        ("System default", SYSTEM_DEFAULT),
        ("Microphone (Blue Snowball)", entry_token(SNOWBALL)),
        ("Microphone (USB Audio Device)", entry_token(USB)),
        ("Microphone (Webcam)", entry_token({"name": "Microphone (Webcam)", "hostapi": MME})),
        ("Microphone (Lapel) · Not connected", entry_token(LAPEL)),
        ("Microphone (USB Audio Device) · DirectSound", entry_token(DSOUND_USB)),
    ]
    assert dialog.audio_device_combo.currentData() == entry_token(USB)


def test_backups_list_in_order_with_a_greyed_disconnected_row_and_system_default_last(make_dialog):
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL, SNOWBALL]})

    rows = _rows(dialog)
    assert [_row_text(row) for row in rows] == [
        ["Microphone (Lapel)", "Not connected"],
        ["Microphone (Blue Snowball)"],
        ["System default", "Always last"],
    ]
    assert [row.property("state") for row in rows] == ["missing", "", "fixed"]
    assert not _button(rows[0], "up").isEnabled() and _button(rows[0], "down").isEnabled()
    assert _button(rows[1], "up").isEnabled() and not _button(rows[1], "down").isEnabled()
    assert rows[2].findChildren(QPushButton) == []
    assert dialog.rail.value(RECORDING) == "USB Audio Device → Lapel +1"


def test_up_down_and_remove_save_the_new_order(make_dialog):
    dialog, store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL, SNOWBALL]})

    _button(_rows(dialog)[1], "up").click()
    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [USB, SNOWBALL, LAPEL]
    _button(_rows(dialog)[0], "down").click()
    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [USB, LAPEL, SNOWBALL]
    _button(_rows(dialog)[0], "remove").click()
    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [USB, SNOWBALL]

    assert [call.args[0] for call in dialog.on_audio_device_changed.call_args_list] == [
        [USB, SNOWBALL, LAPEL], [USB, LAPEL, SNOWBALL], [USB, SNOWBALL],
    ]
    assert dialog.rail.value(RECORDING) == "USB Audio Device → Blue Snowball"


def test_add_offers_connected_microphones_not_already_ranked(make_dialog):
    dialog, store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB]})
    add = dialog._microphones.add_combo
    webcam = {"name": "Microphone (Webcam)", "hostapi": MME}

    assert [text for text, _data in _combo_items(add)] == [
        "Add a microphone…", "Microphone (Blue Snowball)", "Microphone (Webcam)",
    ]
    add.setCurrentIndex(add.findData(entry_token(webcam)))
    add.activated.emit(add.currentIndex())

    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [USB, webcam]
    assert add.currentIndex() == 0
    assert [text for text, _data in _combo_items(add)] == ["Add a microphone…", "Microphone (Blue Snowball)"]


def test_choosing_a_backup_as_preferred_moves_it_to_the_front(make_dialog):
    dialog, store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL, SNOWBALL]})
    combo = dialog.audio_device_combo

    combo.setCurrentIndex(combo.findData(entry_token(SNOWBALL)))

    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [SNOWBALL, USB, LAPEL]
    assert store.get(SettingsKey.AUDIO_INPUT_DEVICE) == 1
    assert [_row_text(row)[0] for row in _rows(dialog)] == [
        "Microphone (USB Audio Device)", "Microphone (Lapel)", "System default",
    ]


def test_system_default_clears_the_order_and_hides_backups(make_dialog):
    dialog, store = make_dialog({
        SettingsKey.AUDIO_INPUT_PRIORITY: [USB, SNOWBALL], SettingsKey.AUDIO_INPUT_DEVICE: 2,
    })
    combo = dialog.audio_device_combo

    combo.setCurrentIndex(combo.findData(SYSTEM_DEFAULT))

    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == []
    assert SettingsKey.AUDIO_INPUT_DEVICE not in store.load_all_settings()
    assert dialog.microphone_backup_tile.isHidden()
    assert dialog.rail.value(RECORDING) == "System default"


def test_a_preferred_microphone_on_another_host_api_drops_the_legacy_index(make_dialog):
    dialog, store = make_dialog({SettingsKey.AUDIO_INPUT_DEVICE: 2, SettingsKey.AUDIO_INPUT_PRIORITY: [USB, DSOUND_USB]})
    combo = dialog.audio_device_combo

    combo.setCurrentIndex(combo.findData(entry_token(DSOUND_USB)))

    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [DSOUND_USB, USB]
    assert SettingsKey.AUDIO_INPUT_DEVICE not in store.load_all_settings()


def test_home_microphone_writes_the_first_entry_and_keeps_the_backups(make_dialog):
    dialog, store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, SNOWBALL]})
    _pump_until(lambda: dialog._microphones.devices is not None)
    dialog.show_home()
    combo = dialog.home.controls[SettingsKey.AUDIO_INPUT_PRIORITY]
    assert combo.currentData() == entry_token(USB)
    webcam = {"name": "Microphone (Webcam)", "hostapi": MME}

    combo.setCurrentIndex(combo.findData(entry_token(webcam)))

    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [webcam, USB, SNOWBALL]
    dialog.on_audio_device_changed.assert_called_once_with([webcam, USB, SNOWBALL])


def test_nothing_is_called_disconnected_before_the_device_list_arrives(make_dialog, monkeypatch):
    release = threading.Event()

    def slow():
        assert release.wait(2)
        return list(DEVICES)

    monkeypatch.setattr(settings_dialog_module.AudioRecorder, "get_input_devices", staticmethod(slow))
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL]}, wait=False)
    try:
        assert [_row_text(row) for row in _rows(dialog)][0] == ["Microphone (Lapel)"]
        assert dialog._microphones.add_combo.itemText(0) == "Looking for microphones…"
        assert not dialog._microphones.add_combo.isEnabled()
    finally:
        release.set()
    _pump_until(lambda: dialog._microphones.devices is not None)
    assert _row_text(_rows(dialog)[0]) == ["Microphone (Lapel)", "Not connected"]


def test_a_window_closed_while_listing_microphones_is_not_held_by_the_worker(
    make_dialog, monkeypatch
):
    # The worker used to capture the microphone section, and through it the
    # window: it kept a closed window alive, then could drop the last
    # reference (deleting a QWidget) off the Qt thread.
    gate = threading.Event()

    def slow():
        gate.wait(5)
        return list(DEVICES)

    monkeypatch.setattr(settings_dialog_module.AudioRecorder, "get_input_devices", staticmethod(slow))
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB]}, wait=False)
    workers = [t for t in threading.enumerate() if t.name == "settings-audio-devices"]
    assert workers
    ref = weakref.ref(dialog)
    dialog.deleteLater()
    del dialog
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    # PyQt releases the window's lambda slots by a queued call, then
    # deleteLater; until both run they hold it too.
    QApplication.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    gc.collect()
    assert ref() is None
    gate.set()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    QApplication.processEvents()


def test_refresh_rereads_devices_only_while_nothing_records(make_dialog, monkeypatch):
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB]})
    refreshed = []
    monkeypatch.setattr(audio_devices, "refresh_portaudio", lambda sd=None: refreshed.append(True) or True)
    stream = object()
    audio_devices.register_stream(stream)
    try:
        dialog._microphones.refresh_button.click()
        assert "in use" in dialog._microphones.status.text()
        assert refreshed == []
    finally:
        audio_devices.unregister_stream(stream)
    dialog.get_meeting_active = lambda: True
    dialog._microphones.refresh_button.click()
    assert refreshed == []

    dialog.get_meeting_active = lambda: False
    before = dialog._microphones.devices
    dialog._microphones.refresh_button.click()
    assert not dialog._microphones.refresh_button.isEnabled()
    _pump_until(lambda: dialog._microphones.refresh_button.isEnabled())
    assert refreshed == [True]
    assert dialog._microphones.status.isHidden()
    assert dialog._microphones.devices is not before


def test_rule_dictation_records_from_the_saved_order(make_dialog):
    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [SNOWBALL, USB]})
    created = []

    class FakeRecorder:
        def __init__(self, device_id=None, output_file=None, *, device_priority=None):
            created.append(device_priority)
            self.last_start_error = None

        def set_audio_level_callback(self, _callback):
            pass

        def start_recording(self):
            return False

        def cleanup(self):
            pass

    dialog.on_dictation_transcribe = MagicMock()
    with patch.object(settings_cleanup_rules, "AudioRecorder", FakeRecorder):
        dialog.cleanup_rules.toggle_dictation()
        dialog.cleanup_rules.toggle_dictation()

    assert created == [[SNOWBALL, USB]]


def test_rail_value_reads_short_names():
    assert rail_value({}) == "System default"
    assert rail_value({SettingsKey.AUDIO_INPUT_PRIORITY: [SNOWBALL]}) == "Blue Snowball"


# The Advanced view's narrowest widths; Basic's 460/720 rows are covered by
# test_settings_unified's test_home_rows_fit_narrow_windows_and_large_fonts.
@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("ui_mode,width", [("classic", 940), ("omarchy", 560)])
def test_recording_page_fits_narrow_windows_and_large_fonts(make_dialog, monkeypatch, ui_mode, width):
    app = large_fonts(monkeypatch, ui_mode)
    dialog = None
    try:
        dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB, LAPEL, SNOWBALL]})
        dialog.show()
        dialog._fit_to_screen()
        dialog.resize(width, 600)
        for _ in range(8):
            app.processEvents()
        page = dialog._pages[RECORDING]
        tile = dialog.microphone_backup_tile
        assert tile.isVisible()
        for control in tile.findChildren(QAbstractButton) + dialog.audio_device_tile.findChildren(QComboBox) \
                + tile.findChildren(QComboBox) + [dialog._microphones.refresh_button]:
            if not control.isVisible():
                continue
            assert control.mapTo(page, control.rect().topLeft()).x() >= 0
            assert control.mapTo(page, control.rect().bottomRight()).x() < page.width()
        for row in _rows(dialog):
            for label in row.findChildren(QLabel):
                assert label.width() > 0 and label.height() >= label.sizeHint().height() - 1
        assert_wrapped_labels_fit(page)
    finally:
        if dialog is not None:
            dialog.close()


def test_search_finds_both_microphone_tiles(make_dialog):
    from ui_qt.dialogs import settings_metadata

    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB]})

    found = {entry.title: entry.destination for entry in dialog._search_index()}

    assert found["Preferred microphone"] == RECORDING
    assert found["If it's unplugged, use"] == RECORDING
    # Before the page is built, search reads its copy from the metadata.
    unbuilt = {name: title for name, title, _ in settings_metadata.PAGE_SEARCH_FIELDS[RECORDING]}
    assert unbuilt["audio_device_tile"] == dialog.audio_device_tile.title_label.text()
    assert unbuilt["microphone_backup_tile"] == dialog.microphone_backup_tile.title_label.text()


def test_system_default_suggests_choosing_a_microphone_for_backups(make_dialog):
    dialog, _store = make_dialog()
    assert "backups" in dialog.audio_device_tile.description_label.text()

    combo = dialog.audio_device_combo
    combo.setCurrentIndex(combo.findData(entry_token(SNOWBALL)))

    assert dialog.audio_device_tile.description_label.text() == "Used for dictation and meetings."
    assert not dialog.microphone_backup_tile.isHidden()


def test_refresh_moves_under_the_combo_in_a_narrow_column(make_dialog):
    from PyQt6.QtWidgets import QBoxLayout

    dialog, _store = make_dialog({SettingsKey.AUDIO_INPUT_PRIORITY: [USB]})
    row = dialog.audio_device_combo.parentWidget()
    dialog.show()
    # Omarchy's floor. No explicit minimum would hand the window the layout's,
    # which counts the rail until the narrow window folds it away.
    dialog.setMinimumSize(360, 240)
    try:
        # 420 folds the rail away, so the page itself is that narrow.
        for width, direction in ((1100, QBoxLayout.Direction.LeftToRight),
                                 (420, QBoxLayout.Direction.TopToBottom),
                                 (1100, QBoxLayout.Direction.LeftToRight)):
            dialog.resize(width, 700)
            for _ in range(8):
                QApplication.instance().processEvents()
            assert row.layout().direction() == direction, width
    finally:
        dialog.close()


def test_wasapi_and_directsound_only_usb_microphones_are_listed_and_selectable(make_dialog):
    wasapi, wdm_ks = "Windows WASAPI", "Windows WDM-KS"
    fifine_wasapi = InputDevice(6, "Microphone (Fifine USB)", wasapi)
    fifine_dsound = InputDevice(7, "Microphone (Fifine USB)", DSOUND)
    headset_dsound = InputDevice(8, "Headset (soundcore V20i)", DSOUND)
    wdm_pin = InputDevice(9, "Mic in at front panel (Realtek HD Audio)", wdm_ks)
    make_dialog.devices.extend([fifine_dsound, fifine_wasapi, headset_dsound, wdm_pin])

    dialog, store = make_dialog()
    preferred = _combo_items(dialog.audio_device_combo)
    assert preferred == [
        ("System default", SYSTEM_DEFAULT),
        ("Microphone (Blue Snowball)", entry_token(SNOWBALL)),
        ("Microphone (USB Audio Device)", entry_token(USB)),
        ("Microphone (Webcam)", entry_token({"name": "Microphone (Webcam)", "hostapi": MME})),
        ("Microphone (Fifine USB) · WASAPI", entry_token(fifine_wasapi.key)),
        ("Headset (soundcore V20i) · DirectSound", entry_token(headset_dsound.key)),
    ]

    # Choosing a WASAPI-only USB mic saves its host API key and drops the legacy index.
    dialog.audio_device_combo.setCurrentIndex(
        dialog.audio_device_combo.findData(entry_token(fifine_wasapi.key))
    )
    assert store.get(SettingsKey.AUDIO_INPUT_PRIORITY) == [fifine_wasapi.key]
    assert SettingsKey.AUDIO_INPUT_DEVICE not in store.load_all_settings()
    assert [text for text, _data in _combo_items(dialog._microphones.add_combo)] == [
        "Add a microphone…",
        "Microphone (Blue Snowball)",
        "Microphone (USB Audio Device)",
        "Microphone (Webcam)",
        "Headset (soundcore V20i) · DirectSound",
    ]


def test_mme_31_char_collision_keeps_distinct_wasapi_microphone_visible(make_dialog):
    wasapi = "Windows WASAPI"
    cut = "Microphone (USB Audio Interface"  # 31 chars (MME_NAME_LIMIT)
    make_dialog.devices[:] = [
        InputDevice(0, "Microsoft Sound Mapper - Input", MME, 2, default_api=True),
        InputDevice(1, cut, MME, label="Microphone (USB Audio Interface Pro)", default_api=True),
        InputDevice(2, cut, MME, label="Microphone (USB Audio Interface Pro)", default_api=True),
        InputDevice(3, "Microphone (USB Audio Interface Pro)", wasapi),
        InputDevice(4, "Microphone (USB Audio Interface Mini)", wasapi),
    ]

    dialog, _store = make_dialog()
    assert _combo_items(dialog.audio_device_combo) == [
        ("System default", SYSTEM_DEFAULT),
        ("Microphone (USB Audio Interface Pro)", entry_token({"name": cut, "hostapi": MME})),
        (
            "Microphone (USB Audio Interface Mini) · WASAPI",
            entry_token({"name": "Microphone (USB Audio Interface Mini)", "hostapi": wasapi}),
        ),
    ]


def test_reopening_settings_quietly_refreshes_microphones_when_idle(make_dialog, monkeypatch):
    dialog, _store = make_dialog()
    refreshed = []
    monkeypatch.setattr(audio_devices, "refresh_portaudio", lambda sd=None: refreshed.append(True) or True)
    usb_new = InputDevice(9, "Microphone (New USB Mic)", "Windows WASAPI")
    make_dialog.devices.append(usb_new)

    dialog.show()
    try:
        _pump_until(lambda: dialog.audio_device_combo.findData(entry_token(usb_new.key)) >= 0)
        assert refreshed == [True]
        assert dialog._microphones.status.isHidden()

        # While a recording stream is active, reopening skips PortAudio teardown quietly.
        dialog.hide()
        stream = object()
        audio_devices.register_stream(stream)
        try:
            dialog.show()
            QCoreApplication.processEvents()
            assert refreshed == [True]
            assert dialog._microphones.status.isHidden()
        finally:
            audio_devices.unregister_stream(stream)
    finally:
        dialog.close()
