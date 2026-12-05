"""Persisted remote engine state for both roles.

Client: the paired host's address, pinned certificate fingerprint and name
live in settings; the device token lives in the OS credential store.
Host: whether sharing is on, the port, and the paired devices (token
digests only).
"""
from __future__ import annotations

import ipaddress
import logging
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

from services.remote_asr import protocol

logger = logging.getLogger(__name__)

#: The installed app's token. A source checkout with its own data directory
#: pairs as a separate device under a name scoped to that directory; see
#: ``token_credential``.
TOKEN_CREDENTIAL = "OPENWHISPER_REMOTE_ENGINE_TOKEN"
#: Pairing, forgetting, and following a moved host each read then write the
#: saved pairing; a connection finishing as the host is forgotten must not
#: write it back.
_PAIRING_LOCK = threading.RLock()


#: How a computer paired: a code from the host's screen, the owner's own
#: Tailscale account, or the host's owner allowing a request on their screen.
PAIRING_ROUTES = ("code", "tailscale", "approval")


@dataclass(frozen=True)
class ClientPairing:
    """The paired host. Two are equal when they are the same pairing.

    The addresses aren't compared: they follow the host as it moves (see
    ``remember_host_addresses``), and an open window holding the pairing
    from before must still find it the same one. Nor is the name, which
    this computer's owner may change (see ``rename_client_host``).
    """

    host: str = field(compare=False)
    port: int = field(compare=False)
    fingerprint: str = ""
    #: What this computer calls the host: the name it gave when pairing, or
    #: the one it was renamed to here.
    host_name: str = field(default="", compare=False)
    device_id: str = ""
    paired_at: str = ""
    #: The host's other addresses (LAN, Tailscale), tried when ``host`` isn't.
    alternates: tuple = field(default=(), compare=False)
    #: One of PAIRING_ROUTES: how this computer paired.
    via: str = "code"
    #: The name the host gave when pairing, kept while it goes by another
    #: here; empty when it hasn't been renamed.
    paired_name: str = field(default="", compare=False)

    @property
    def renamed(self) -> bool:
        return bool(self.paired_name)

    def name_for(self, reported) -> str:
        """What to call the host, given the name it reported just now."""
        return self.host_name if self.renamed else str(reported or "") or self.host_name

    @property
    def address(self) -> str:
        return protocol.format_address(self.host, self.port)

    @property
    def over_tailscale(self) -> bool:
        from services.remote_asr.tailscale import is_tailscale_address

        return is_tailscale_address(self.host)

    @property
    def tailscale_fallback(self) -> str:
        """A Tailscale address to fall back on, when ``host`` is a LAN one."""
        from services.remote_asr.tailscale import is_tailscale_address

        if self.over_tailscale:
            return ""
        return next((a for a in self.alternates if is_tailscale_address(a)), "")


def _settings(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if settings is not None:
        return settings
    from services.settings import settings_manager

    return settings_manager.load_all_settings()


def load_client_pairing(settings: Optional[Dict[str, Any]] = None) -> Optional[ClientPairing]:
    from services.settings import SettingsKey

    raw = SettingsKey.REMOTE_ENGINE_CLIENT.read(_settings(settings))
    if raw is None:
        return None
    host = raw.get("host")
    fingerprint = raw.get("fingerprint")
    try:
        port = int(raw.get("port", protocol.DEFAULT_PORT))
    except (TypeError, ValueError):
        return None
    if not isinstance(host, str) or not host or not isinstance(fingerprint, str) or not fingerprint:
        return None
    if not 1 <= port <= 65535:
        return None
    alternates = raw.get("alternates")
    if not isinstance(alternates, list):
        alternates = []
    via = raw.get("via")
    return ClientPairing(
        host=host,
        port=port,
        fingerprint=fingerprint,
        host_name=str(raw.get("host_name") or host),
        device_id=str(raw.get("device_id") or ""),
        paired_at=str(raw.get("paired_at") or ""),
        alternates=tuple(a for a in alternates if isinstance(a, str) and a and a != host),
        via=via if isinstance(via, str) and via in PAIRING_ROUTES else "code",
        paired_name=str(raw.get("paired_name") or ""),
    )


def token_credential() -> str:
    """The credential name holding this data directory's device token.

    Pairings live in each data directory's settings, but the OS credential
    store is per user. A development checkout keeps its own settings
    (``config._source_data_dir``), so one shared name let the installed app
    and a ``uv run`` overwrite each other's token while each kept its own
    pairing, and the host then refused whichever token was overwritten.
    The per-user directory keeps the original name; any other data directory
    gets a name derived from its path.
    """
    import hashlib
    import os

    from config import data_root, local_app_dir

    root = os.path.normcase(os.path.realpath(data_root()))
    if root == os.path.normcase(os.path.realpath(local_app_dir())):
        return TOKEN_CREDENTIAL
    suffix = hashlib.sha256(root.encode("utf-8")).hexdigest()[:12].upper()
    return f"{TOKEN_CREDENTIAL}_{suffix}"


def load_client_token() -> Optional[str]:
    from services.storage.credentials import resolve_credential

    name = token_credential()
    token = resolve_credential(name)
    if token or name == TOKEN_CREDENTIAL:
        return token
    # A checkout paired before tokens were scoped saved under the shared
    # name. Read it until the next pairing saves a scoped one; never write
    # or delete it from here, since it may be the installed app's.
    return resolve_credential(TOKEN_CREDENTIAL)


def save_client_pairing(host: str, port: int, result) -> ClientPairing:
    """Store a fresh pairing: token first, so settings never name a host we can't use."""
    from services.storage.credentials import store

    store().set(token_credential(), result.token)
    pairing = ClientPairing(
        host=host,
        port=port,
        fingerprint=result.fingerprint,
        host_name=result.host_name,
        device_id=result.device_id,
        paired_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        alternates=tuple(a for a in getattr(result, "alternates", ()) if a != host),
        via=getattr(result, "via", "code"),
    )
    _write_pairing(pairing)
    return pairing


def _write_pairing(pairing: ClientPairing) -> None:
    from services.settings import SettingsKey, settings_manager

    saved = {
        "host": pairing.host,
        "port": pairing.port,
        "fingerprint": pairing.fingerprint,
        "host_name": pairing.host_name,
        "device_id": pairing.device_id,
        "paired_at": pairing.paired_at,
        "alternates": list(pairing.alternates),
        "via": pairing.via,
    }
    if pairing.paired_name:
        saved["paired_name"] = pairing.paired_name
    settings_manager.save_setting(SettingsKey.REMOTE_ENGINE_CLIENT, saved)


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def remember_host_addresses(fingerprint: str, reached: str, port: int,
                            addresses: Iterable) -> Optional[ClientPairing]:
    """Follow the paired host to where it is now. The new pairing, or None if unchanged.

    ``addresses`` are the ones the host just listed in ``ready``, and
    ``reached`` the one that answered on ``port``. The address paired with
    stays first unless it's an IP the host no longer has that didn't answer,
    as when the router gave the host a new one; the host's own LAN address
    (or else the one that answered) takes its place. A Tailscale address
    stays known while the host lists none, since Tailscale keeps it for good
    and may only be off there for now.
    """
    from services.remote_asr.tailscale import is_tailscale_address

    with _PAIRING_LOCK:
        pairing = load_client_pairing()
        if pairing is None or pairing.fingerprint.upper() != (fingerprint or "").upper():
            return None
        listed = list(dict.fromkeys(a for a in addresses if isinstance(a, str) and a))
        host, host_port = pairing.host, pairing.port
        if reached == host:
            host_port = port
        elif _is_ip(host) and host not in listed:
            host = next((a for a in listed if not is_tailscale_address(a)), "") or reached
            host_port = port
        known_tailnet = [a for a in pairing.alternates if is_tailscale_address(a)]
        if any(is_tailscale_address(a) for a in listed):
            known_tailnet = []
        alternates = tuple(dict.fromkeys(
            a for a in (*listed, reached, *known_tailnet) if a and a != host
        ))
        if (host, host_port, alternates) == (pairing.host, pairing.port, pairing.alternates):
            return None
        moved = replace(pairing, host=host, port=host_port, alternates=alternates)
        _write_pairing(moved)
    if host != pairing.host:
        logger.info("The paired host %s moved from %s to %s", pairing.host_name, pairing.host, host)
    return moved


def rename_client_host(name) -> Optional[ClientPairing]:
    """Call the paired host ``name`` here; an empty name goes back to the one it gave.

    The renamed pairing, or None when this computer isn't paired.
    """
    with _PAIRING_LOCK:
        pairing = load_client_pairing()
        if pairing is None:
            return None
        own = pairing.paired_name or pairing.host_name
        chosen = protocol.clean_name(name) or own
        renamed = replace(pairing, host_name=chosen, paired_name=own if chosen != own else "")
        if (renamed.host_name, renamed.paired_name) != (pairing.host_name, pairing.paired_name):
            _write_pairing(renamed)
        return renamed


def forget_client_pairing() -> None:
    from services.storage.credentials import store
    from services.settings import SettingsKey, settings_manager

    with _PAIRING_LOCK:
        settings_manager.update_settings({}, remove=(SettingsKey.REMOTE_ENGINE_CLIENT,))
    try:
        store().delete(token_credential())
    except Exception as exc:
        logger.warning("Could not delete the remote engine token: %s", type(exc).__name__)


def host_enabled(settings: Optional[Dict[str, Any]] = None) -> bool:
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_ENABLED.read(_settings(settings))


def host_model_management(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never grants model administration."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_MODEL_MANAGEMENT.read(_settings(settings))


def host_keeps_records(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer store files here."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_KEEP_RECORDS.read(_settings(settings))


def host_manages_mcp(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer run this one's MCP."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_MANAGE_MCP.read(_settings(settings))


def host_text_cleanup(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer run AI cleanup here."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_TEXT_CLEANUP.read(_settings(settings))


def host_fast_judgments(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer run fast judgments here."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_FAST_JUDGMENTS.read(_settings(settings))


def host_walkthrough_writeup(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer run walkthrough write-ups here."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_WALKTHROUGH_WRITEUP.read(_settings(settings))


def host_meeting_ai(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer run meeting AI or speaker ID here."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_MEETING_AI.read(_settings(settings))


def host_agent_ask(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; pairing alone never lets a computer ask this host's coding agents."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_AGENT_ASK.read(_settings(settings))


def host_invite_enabled(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; controls whether the LAN invite/download server may run."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_INVITE_ENABLED.read(_settings(settings))


def host_invite_port(settings: Optional[Dict[str, Any]] = None) -> int:
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_INVITE_PORT.read(_settings(settings))


def host_invite_cache(settings: Optional[Dict[str, Any]] = None) -> bool:
    """Off by default; controls optional host-side LAN client installer caching."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_INVITE_CACHE.read(_settings(settings))


def has_paired_host(settings: Optional[Dict[str, Any]] = None) -> bool:
    """True when a paired host and device token are available on this computer."""
    return load_client_pairing(settings) is not None and bool(load_client_token())


RECORD_LOCATIONS = ("local", "host", "both")


def client_shares_history(settings: Optional[Dict[str, Any]] = None) -> bool:
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_CLIENT_HISTORY.read(_settings(settings))


def records_location(settings: Optional[Dict[str, Any]] = None) -> str:
    """Where this computer keeps its records while paired; "local" by default."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_RECORDS_LOCATION.read(_settings(settings))


def host_port(settings: Optional[Dict[str, Any]] = None) -> int:
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_PORT.read(_settings(settings))


def host_tailscale_trust(settings: Optional[Dict[str, Any]] = None) -> bool:
    """On unless turned off: the owner's own Tailscale computers pair without a code."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_TAILSCALE_TRUST.read(_settings(settings))


def host_max_storage_gb(settings: Optional[Dict[str, Any]] = None) -> int:
    """Total host storage quota for client records in GiB; 0 means unlimited."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_MAX_STORAGE_GB.read(_settings(settings))


def host_max_client_storage_gb(settings: Optional[Dict[str, Any]] = None) -> int:
    """Per-client storage quota on this host in GiB; 0 means unlimited."""
    from services.settings import SettingsKey

    return SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB.read(_settings(settings))


def host_save_directory(settings: Optional[Dict[str, Any]] = None) -> str:
    """Main save folder housing all paired clients' stored files, or ``""``."""
    from services.storage.storage_paths import host_save_directory as _host_save_dir

    return _host_save_dir(settings)


def host_client_directories(settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Per-client custom save directory overrides ``{device_id: abs_dir}``."""
    from services.storage.storage_paths import host_client_directories as _client_dirs

    return _client_dirs(settings)


def host_client_directory(device_id: str, settings: Optional[Dict[str, Any]] = None) -> str:
    """Custom save directory for ``device_id``, or ``""`` when inheriting."""
    from services.storage.storage_paths import client_custom_dir

    return client_custom_dir(device_id, settings)


def load_host_devices() -> list:
    from services.settings import SettingsKey, settings_manager

    # Read on its own: the host checks the paired devices for every request
    # a paired computer sends, and a copy of every setting cost each one
    # 0.7 ms with a 45 KB settings file and 3.9 ms with a 226 KB one, which
    # a long dictionary makes (November 2026).
    return SettingsKey.REMOTE_HOST_DEVICES.read(
        settings_manager.load_settings((SettingsKey.REMOTE_HOST_DEVICES,)))


def save_host_devices(devices: list) -> None:
    from services.settings import SettingsKey, settings_manager

    settings_manager.save_setting(SettingsKey.REMOTE_HOST_DEVICES, list(devices))
