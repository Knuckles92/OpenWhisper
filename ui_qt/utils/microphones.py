"""The same stable microphone choices in Settings and Quick Record."""
from __future__ import annotations

import json
from typing import List, Optional, Sequence

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import QComboBox

from services.audio import audio_devices
from services.audio.audio_devices import InputDevice, display_name, hostapi_label, match_entry
from services.settings import SettingsKey

SYSTEM_DEFAULT = ""
# Windows host APIs that carry friendly Core Audio endpoint names and work in
# shared mode (WASAPI via auto_convert=True, DirectSound directly). WDM-KS is
# deliberately excluded: it exposes raw kernel-streaming pins and exclusive
# streams that fail or steal the device from other apps.
_SUPPLEMENTARY_HOSTAPIS = ("Windows WASAPI", "Windows DirectSound")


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
    # Default host API inputs (MME, Core Audio, ALSA), excluding system aliases.
    return device.default_api and not audio_devices.is_system_alias(device)


def choice_label(device: InputDevice) -> str:
    """How a microphone reads in pickers: append the host API when not default."""
    if device.default_api:
        return device.display
    return f"{device.display} · {hostapi_label(device.hostapi)}"


def _same_microphone(existing: InputDevice, candidate: InputDevice) -> bool:
    """True when ``candidate`` is the same endpoint as ``existing`` on another host API."""
    existing_name = existing.label or existing.name
    candidate_name = candidate.label or candidate.name
    if (
        existing_name == candidate_name
        or audio_devices._same_without_duplicate_prefix(existing_name, candidate_name)
        or audio_devices._same_without_hw_suffix(existing_name, candidate_name)
    ):
        return True
    # Only fall back to MME's 31-character prefix match when neither device has
    # an untruncated label; otherwise two endpoints sharing a 31-character
    # prefix (e.g. "... - Desk" vs "... - Boom") collapse into one row.
    if not existing.label and not candidate.label:
        return audio_devices._same_but_truncated(existing.name, candidate.name)
    return False


def listed_devices(devices: Sequence[InputDevice]) -> List[InputDevice]:
    """One row per usable microphone across the host APIs worth offering.

    The default host API comes first (MME on Windows, Core Audio on macOS,
    ALSA on Linux). On Windows, some USB microphones and headsets appear only
    under WASAPI or DirectSound, or collide on MME's 31-character name limit;
    append any non-alias WASAPI or DirectSound input not already represented,
    preferring WASAPI over DirectSound.
    """
    chosen: List[InputDevice] = []
    seen_keys: set[tuple[str, str]] = set()
    for device in devices:
        if not listed(device):
            continue
        key = (device.hostapi, device.name)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        chosen.append(device)
    for hostapi in _SUPPLEMENTARY_HOSTAPIS:
        for device in devices:
            if (
                device.default_api
                or device.hostapi != hostapi
                or audio_devices.is_system_alias(device)
            ):
                continue
            key = (device.hostapi, device.name)
            if key in seen_keys or any(_same_microphone(existing, device) for existing in chosen):
                continue
            seen_keys.add(key)
            chosen.append(device)
    return chosen


def device_label(entry: dict, devices: list[InputDevice] | None) -> tuple[str, bool]:
    """What to call a saved entry, and whether it may be connected."""
    device = match_entry(entry, devices) if devices else None
    if device is None:
        return display_name(entry["name"]), devices is None
    return choice_label(device), True


def fill_preferred(combo: QComboBox, priority: list[dict], devices: list[InputDevice] | None) -> None:
    """Retain saved devices even when disconnected, or before enumeration finishes."""
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("System default", SYSTEM_DEFAULT)
        tokens = {SYSTEM_DEFAULT}
        for device in listed_devices(devices or ()):
            saved = next((entry for entry in priority if match_entry(entry, devices) == device), None)
            token = entry_token(saved or device.key)
            if token not in tokens:
                combo.addItem(choice_label(device), token)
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
