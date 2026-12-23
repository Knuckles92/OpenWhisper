"""The same stable microphone choices in Settings and Quick Record."""
from __future__ import annotations

import json
from typing import List, Optional

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import QComboBox

from services.audio import audio_devices
from services.audio.audio_devices import InputDevice, display_name, hostapi_label, match_entry
from services.settings import SettingsKey

SYSTEM_DEFAULT = ""


def entry_token(entry: dict) -> str:
    return json.dumps([entry["hostapi"], entry["name"]])


def token_entry(token) -> Optional[dict]:
    try:
        hostapi, name = json.loads(token)
    except (TypeError, ValueError):
        return None
    if not isinstance(hostapi, str) or not isinstance(name, str) or not name:
        return None
    return {"name": name, "hostapi": hostapi}


def saved_priority(settings: dict) -> List[dict]:
    return audio_devices.normalize_priority(SettingsKey.AUDIO_INPUT_PRIORITY.read(settings))


def preferred_token(settings: dict) -> str:
    priority = saved_priority(settings)
    return entry_token(priority[0]) if priority else SYSTEM_DEFAULT


def listed(device: InputDevice) -> bool:
    # One row per microphone: Windows lists each under MME, DirectSound,
    # WASAPI and WDM-KS, and the default host API opens all of them.
    return device.default_api and not audio_devices.is_system_alias(device)


def device_label(entry: dict, devices: list[InputDevice] | None) -> tuple[str, bool]:
    """What to call a saved entry, and whether it may be connected."""
    device = match_entry(entry, devices) if devices else None
    if device is None:
        return display_name(entry["name"]), devices is None
    label = device.display
    if not device.default_api:
        label = f"{label} · {hostapi_label(device.hostapi)}"
    return label, True


def fill_preferred(combo: QComboBox, priority: list[dict], devices: list[InputDevice] | None) -> None:
    """Retain saved devices even when disconnected, or before enumeration finishes."""
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("System default", SYSTEM_DEFAULT)
        tokens = {SYSTEM_DEFAULT}
        for device in devices or ():
            if not listed(device):
                continue
            saved = next((entry for entry in priority if match_entry(entry, devices) == device), None)
            token = entry_token(saved or device.key)
            if token not in tokens:
                combo.addItem(device.display, token)
                tokens.add(token)
        for entry in priority:
            token = entry_token(entry)
            if token not in tokens:
                label, connected = device_label(entry, devices)
                combo.addItem(label if connected else f"{label} · Not connected", token)
                tokens.add(token)
        wanted = entry_token(priority[0]) if priority else SYSTEM_DEFAULT
        combo.setCurrentIndex(max(0, combo.findData(wanted)))


def preference_update(token: str, priority: list[dict], devices: list[InputDevice] | None):
    """Promote a microphone without losing backups. System default clears the order."""
    if token == SYSTEM_DEFAULT:
        priority = []
    else:
        entry = token_entry(token)
        if entry is None:
            return None
        priority = [entry] + [saved for saved in priority if saved != entry]
    updates = {SettingsKey.AUDIO_INPUT_PRIORITY: priority}
    # Keep the legacy index usable on downgrade, except for non-default host APIs.
    device = match_entry(priority[0], devices) if priority and devices else None
    if device is not None and device.default_api:
        updates[SettingsKey.AUDIO_INPUT_DEVICE] = device.index
        return updates, ()
    return updates, (SettingsKey.AUDIO_INPUT_DEVICE,)
