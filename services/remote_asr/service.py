"""One object for both remote engine roles, owned by the app controller.

Host: starts and stops ``SpeechHost`` from settings and serves whichever
engine is selected on this computer. Client: pairs with a host and forgets
it. The Settings page calls in here and listens for changes; nothing here
imports Qt, so listeners are called on whatever thread the change happened
(the page re-posts them to the UI thread).
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from services.remote_asr import discovery, protocol
from services.remote_asr import settings as remote_settings
from services.remote_asr import tailscale
from services.remote_asr.engines import HostEngine, host_engine_for, host_models
from services.remote_records.gate import RecordGate

logger = logging.getLogger(__name__)

Listener = Callable[[str], None]

#: A cached ``tailscale status`` older than this is refreshed in the background.
TAILSCALE_STATUS_MAX_AGE_S = 30.0
#: How long a client's model switch may take to load here before the host
#: stops waiting. A cold large Whisper on CPU is the slow case.
SWITCH_TIMEOUT_S = 240.0
_SWITCH_POLL_S = 0.1
#: Peers probed at once while looking for hosts on the tailnet.
_PROBE_WORKERS = 12
#: Windows network profiles older than this are read again (in the background).
NETWORK_PROFILES_MAX_AGE_S = 60.0


@dataclass(frozen=True)
class TailnetHost:
    """A computer on the tailnet that answered the remote engine probe."""

    peer: tailscale.TailscalePeer
    port: int
    host_name: str
    engine: dict
    tailscale_pairing: bool
    compatible: bool
    fingerprint: str = ""
    approval: bool = False

    @property
    def address(self) -> str:
        return protocol.format_address(self.peer.address, self.port)

    @property
    def can_pair_without_code(self) -> bool:
        return self.compatible and self.tailscale_pairing and self.peer.mine


@dataclass(frozen=True)
class TailnetScan:
    status: tailscale.TailscaleStatus
    hosts: Tuple[TailnetHost, ...] = ()


@dataclass(frozen=True)
class NearbyHost:
    """A computer sharing its engine, found on this network, the tailnet, or both.

    Finds by both routes are one entry, matched by certificate.
    """

    host_name: str
    fingerprint: str
    engine: dict
    compatible: bool
    #: Takes pairing requests that its owner allows on its own screen.
    approval: bool
    lan: Optional[discovery.LanHost] = None
    tailnet: Optional[TailnetHost] = None

    @property
    def name(self) -> str:
        """Its Tailscale machine name when it has one, as the tailnet lists it."""
        return self.tailnet.peer.name if self.tailnet is not None else self.host_name

    @property
    def can_pair_without_code(self) -> bool:
        return self.tailnet is not None and self.tailnet.can_pair_without_code

    @property
    def address(self) -> str:
        """Where to pair: the tailnet for a code-free pairing, else this network."""
        if self.lan is not None and not self.can_pair_without_code:
            return self.lan.where
        return self.tailnet.address if self.tailnet is not None else ""


@dataclass(frozen=True)
class NearbyScan:
    status: tailscale.TailscaleStatus
    hosts: Tuple[NearbyHost, ...] = ()
    #: Every address of this network was tried as well (see discovery.sweep).
    swept: bool = False


def _default_identity_dir() -> str:
    from config import user_data_path
    from services.remote_asr.tls import CERT_FILENAME

    return os.path.dirname(os.path.abspath(user_data_path(CERT_FILENAME)))


class RemoteEngineService:
    """``switch_engine(family, model, device_name[, device])`` selects one of this
    computer's models on its UI thread for a paired client, raising with the
    reason when it can't right now; ``engine_settled()`` says when the load
    that started has finished. Without them, clients can't change the model.
    """

    def __init__(
        self,
        backend_provider: Callable[[], object],
        *,
        identity_dir: Optional[str] = None,
        on_client_changed: Optional[Callable[[], None]] = None,
        bind: str = "0.0.0.0",
        switch_engine: Optional[Callable[..., None]] = None,
        engine_settled: Optional[Callable[[], bool]] = None,
        configure_engine: Optional[Callable[[str, str, dict, str], None]] = None,
        on_host_catalog: Optional[Callable[[object, dict, dict], None]] = None,
        on_runtime_activated: Optional[Callable[[str], None]] = None,
        records_root: Optional[str] = None,
        ai_services=None,
        meeting_services=None,
        meeting_ai_handler: Optional[Callable[[str, dict, bytes, dict], dict]] = None,
        meeting_ai_capabilities: Optional[Callable[[], dict]] = None,
        file_decode_handler: Optional[Callable[[str, dict, bytes, dict], dict]] = None,
        extra_record_kinds: Optional[dict] = None,
        invite_server=None,
    ):
        self._backend_provider = backend_provider
        self._records_root = records_root
        self._records = None
        self._extra_record_kinds = dict(extra_record_kinds or {})
        self._mcp_control = None
        self._ai_services = ai_services
        self._meeting_services = meeting_services
        self._meeting_ai_handler = meeting_ai_handler
        self._meeting_ai_capabilities = meeting_ai_capabilities
        self._file_decode_handler = file_decode_handler
        self._invite_server = invite_server
        self._invite_url = ""
        self._invite_error = ""
        self._invite_port_override: Optional[int] = None
        self._record_gate = RecordGate()
        from services.remote_asr.host import DeviceRegistry
        from services.remote_history.channel import HistoryBroker

        # History and speech connections mutate the same saved collection.
        # Keep their read-modify-write operations under one registry lock.
        self._registry = DeviceRegistry(
            remote_settings.load_host_devices, remote_settings.save_host_devices
        )
        self.history = HistoryBroker(self._registry)
        self._history_client = None
        self._switch_engine = switch_engine
        self._configure_engine = configure_engine
        self._runtime_lock = threading.Lock()
        self._engine_settled = engine_settled or (lambda: True)
        self._identity_dir = identity_dir
        # Every interface, so other computers can connect. Tests pass
        # 127.0.0.1, which also keeps Windows from asking about the firewall.
        self._bind = bind
        self.on_client_changed = on_client_changed
        self.on_host_catalog = on_host_catalog
        self._lock = threading.RLock()
        self._apply_lock = threading.Lock()
        self._pairing_save_lock = threading.RLock()
        # Keep an approved token only in memory until the OS store accepts it.
        self._pending_pairing = None
        self._host = None
        self._stop_style_watch = None
        self._host_error = ""
        self._listeners: List[Listener] = []
        self._engine_cache: tuple = (None, None)
        self._tailscale: Optional[tailscale.TailscaleStatus] = None
        self._tailscale_at = 0.0
        self._tailscale_refreshing = False
        self._profiles = None
        self._profiles_at = 0.0
        self._profiles_refreshing = False
        from services.remote_asr.model_management import HostModelManager

        self._model_manager = HostModelManager(lambda: self._notify("models"))
        from services.remote_asr.dependencies import HostRuntimeInstaller

        self._runtime_installer = HostRuntimeInstaller(
            lambda: self._notify("components"), on_activated=on_runtime_activated
        )

    # ---- listeners ----

    def add_listener(self, listener: Listener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Listener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _notify(self, kind: str) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(kind)
            except Exception:
                logger.warning("Remote engine listener raised", exc_info=True)

    # ---- tailscale ----

    def tailscale_status(self, *, refresh: bool = False) -> Optional[tailscale.TailscaleStatus]:
        """The last known Tailscale status; None until the first check finishes.

        Never blocks: a stale or missing status is refreshed on a background
        thread and listeners hear "tailscale" when it lands. ``refresh``
        forces that check.
        """
        with self._lock:
            status = self._tailscale
            stale = time.monotonic() - self._tailscale_at > TAILSCALE_STATUS_MAX_AGE_S
            start = (refresh or stale or status is None) and not self._tailscale_refreshing
            if start:
                self._tailscale_refreshing = True
        if start:
            threading.Thread(
                target=self._refresh_tailscale, name="remote-engine-tailscale", daemon=True
            ).start()
        return status

    def _refresh_tailscale(self) -> tailscale.TailscaleStatus:
        try:
            status = tailscale.status()
        finally:
            with self._lock:
                self._tailscale_refreshing = False
        with self._lock:
            changed = status != self._tailscale
            self._tailscale = status
            self._tailscale_at = time.monotonic()
        if changed:
            self._notify("tailscale")
        return status

    def _current_tailscale(self, max_age: float = 120.0) -> tailscale.TailscaleStatus:
        """A status no older than ``max_age``, checking now if needed (blocks)."""
        with self._lock:
            status = self._tailscale
            fresh = status is not None and time.monotonic() - self._tailscale_at <= max_age
        return status if fresh else self._refresh_tailscale()

    def _trusted_tailscale_owner(self) -> str:
        """For the host: whose Tailscale computers may pair without a code."""
        if not remote_settings.host_tailscale_trust():
            return ""
        status = self._current_tailscale()
        return status.owner if status.running else ""

    def _host_addresses(self) -> List[str]:
        """Addresses a paired client can fall back on: LAN, then Tailscale."""
        addresses = []
        try:
            from services.system.lan_address import LAN, best_lan_address

            # Not a VPN's address: the computers at home can't reach it.
            lan = best_lan_address()
            if lan is not None and lan.kind == LAN:
                addresses.append(lan.address)
        except Exception:
            logger.debug("LAN address lookup failed", exc_info=True)
        status = self._current_tailscale()
        if status.running and status.address:
            addresses.append(status.address)
        return addresses

    def set_tailscale_trust(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_TAILSCALE_TRUST, bool(enabled))
        self._notify("state")

    def scan_tailnet(self, port: Optional[int] = None) -> TailnetScan:
        """Find computers on the tailnet sharing their engine. Blocking.

        Only the default port is probed; a host on another port is paired
        by typing its address.
        """
        from services.remote_asr import client

        port = port or protocol.DEFAULT_PORT
        status = self._refresh_tailscale()
        if not status.running:
            return TailnetScan(status)
        peers = [peer for peer in status.peers if peer.online and peer.is_desktop]

        def probe(peer):
            try:
                result = client.probe_host(peer.address, port)
            except client.RemoteEngineError:
                return None
            except Exception:
                logger.debug("Probe of %s failed", peer.address, exc_info=True)
                return None
            return TailnetHost(
                peer=peer,
                port=port,
                host_name=result.host_name,
                engine=result.engine,
                tailscale_pairing=result.tailscale_pairing,
                compatible=result.compatible,
                fingerprint=result.fingerprint,
                approval=result.approval,
            )

        if not peers:
            return TailnetScan(status)
        with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(peers))) as pool:
            found = [host for host in pool.map(probe, peers) if host is not None]
        return TailnetScan(status, tuple(found))

    def scan_lan(self, *, sweep: bool = False) -> List[discovery.LanHost]:
        """Computers on this network sharing their engine. Blocking, a second or so.

        With ``sweep``, also every address of this network that accepts a
        connection on the default port, for routers that drop broadcasts.
        """
        from services.remote_asr import client

        found = {host.fingerprint: host for host in discovery.search()}
        if not sweep:
            return list(found.values())
        seen = {host.address for host in found.values()}
        port = protocol.DEFAULT_PORT

        def probe(address):
            try:
                result = client.probe_host(address, port)
            except client.RemoteEngineError:
                return None
            except Exception:
                logger.debug("Probe of %s failed", address, exc_info=True)
                return None
            return discovery.LanHost(
                address=address, port=port, host_name=result.host_name,
                fingerprint=result.fingerprint, engine=result.engine,
                protocol=result.protocol, approval=result.approval,
            )

        answered = [address for address in discovery.sweep(port) if address not in seen]
        if answered:
            with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(answered))) as pool:
                for host in pool.map(probe, answered):
                    if host is not None and host.fingerprint:
                        found.setdefault(host.fingerprint, host)
        return list(found.values())

    def scan_nearby(self, *, sweep: bool = False) -> NearbyScan:
        """This network and the tailnet searched together, one entry per computer. Blocking.

        A broadcast reaches this computer too, so its own answer (when it
        shares as well) is left out; Tailscale never lists this computer.
        """
        with ThreadPoolExecutor(max_workers=2) as pool:
            tailnet_future = pool.submit(self.scan_tailnet)
            lan_future = pool.submit(self.scan_lan, sweep=sweep)
            try:
                lan_hosts = lan_future.result()
            except Exception:
                logger.warning("Searching this network for hosts failed", exc_info=True)
                lan_hosts = []
            tailnet = tailnet_future.result()
        own = self._own_fingerprint()
        lan_hosts = [host for host in lan_hosts if not own or host.fingerprint != own]
        merged: dict = {}
        for host in tailnet.hosts:
            key = host.fingerprint or f"tailnet:{host.peer.address}"
            merged[key] = NearbyHost(
                host_name=host.host_name, fingerprint=host.fingerprint, engine=host.engine,
                compatible=host.compatible, approval=host.approval, tailnet=host,
            )
        for host in lan_hosts:
            known = merged.get(host.fingerprint)
            if known is not None:
                merged[host.fingerprint] = NearbyHost(
                    host_name=known.host_name, fingerprint=known.fingerprint,
                    engine=known.engine, compatible=known.compatible,
                    approval=known.approval or host.approval, lan=host, tailnet=known.tailnet,
                )
            else:
                merged[host.fingerprint] = NearbyHost(
                    host_name=host.host_name, fingerprint=host.fingerprint, engine=host.engine,
                    compatible=host.compatible, approval=host.approval, lan=host,
                )
        hosts = tuple(sorted(merged.values(), key=lambda host: host.name.lower()))
        return NearbyScan(tailnet.status, hosts, swept=sweep)

    def _own_fingerprint(self) -> str:
        with self._lock:
            host = self._host
        if host is not None:
            return host.identity.fingerprint
        from services.remote_asr.tls import own_fingerprint

        try:
            return own_fingerprint(self._identity_dir or _default_identity_dir())
        except Exception:  # no identity yet: nothing of this computer's to leave out
            return ""

    # ---- host ----

    def _engine(self) -> HostEngine:
        backend = self._backend_provider()
        with self._lock:
            cached_backend, cached = self._engine_cache
            if cached is None or cached_backend is not backend:
                cached = host_engine_for(backend)
                self._engine_cache = (backend, cached)
            return cached

    def _ensure_host(self):
        from services.remote_asr.host import SpeechHost
        from services.remote_asr.tls import ensure_host_identity

        if self._host is None:
            identity = ensure_host_identity(self._identity_dir or _default_identity_dir())
            self._host = SpeechHost(
                engine_provider=self._engine,
                registry=self._registry,
                identity=identity,
                on_event=lambda kind, _detail: self._notify(kind),
                tailscale_owner=self._trusted_tailscale_owner,
                addresses=self._host_addresses,
                models=self.host_models,
                select_model=self.select_model if self._switch_engine is not None else None,
                model_management=remote_settings.host_model_management,
                manage_models=self.manage_host_models,
                runtime=self.runtime_state,
                engine_settled=self._engine_settled,
                configure_runtime=self.configure_runtime if self._configure_engine is not None else None,
                records_enabled=remote_settings.host_keeps_records,
                records=self.records_request,
                records_summary=self.records_summary,
                mcp_enabled=remote_settings.host_manages_mcp,
                mcp=self.mcp_request,
                history=self.history,
                ai_handler=self.ai_request,
                ai_capabilities=self.ai_capabilities,
                meeting_ai_enabled=remote_settings.host_meeting_ai,
                meeting_ai_capabilities=self.meeting_ai_capabilities,
                meeting_ai_handler=self.meeting_ai_request,
                file_decode_handler=self.file_decode_request,
                record_kinds=self.record_kinds,
                on_stat=self._record_host_stat,
                stats_snapshot=self._host_stats_snapshot,
            )
        return self._host

    @staticmethod
    def _record_host_stat(payload: dict) -> None:
        from services.storage.host_stats import record_event

        record_event(payload)

    @staticmethod
    def _host_stats_snapshot(device_id: str) -> dict:
        from services.remote_asr.stats import snapshot

        return snapshot(device_id)

    # ---- host-facilitated AI & pluggable Phase 2/4 slots ----

    def ai_services(self):
        """Lazily instantiated Phase 1 host AI service dispatcher."""
        with self._lock:
            if self._ai_services is None:
                from services.remote_asr.ai_host import HostAIServices

                self._ai_services = HostAIServices()
            return self._ai_services

    def ai_capabilities(self) -> dict:
        return self.ai_services().advertised()

    def ai_request(self, op: str, header: dict, payload: bytes, device: dict,
                   cancel_event: Optional[threading.Event] = None) -> dict:
        return self.ai_services().handle(op, header, payload, device, cancel_event=cancel_event)

    def meeting_services(self):
        """Lazily instantiated Phase 2 host meeting AI, speaker ID, and file decode dispatcher."""
        with self._lock:
            if self._meeting_services is None:
                from services.remote_asr.meeting_host import HostMeetingServices

                self._meeting_services = HostMeetingServices(engine_provider=self._engine)
            return self._meeting_services

    def _attach_meeting_services(self, services) -> None:
        with self._lock:
            self._meeting_services = services

    def register_meeting_services(self, services) -> None:
        """Attach a ``HostMeetingServices`` instance and wire its handlers and lifecycle."""
        self._attach_meeting_services(services)
        services.register_on_service(self)

    def meeting_ai_capabilities(self) -> dict:
        with self._lock:
            cap_fn = self._meeting_ai_capabilities
        if cap_fn is not None:
            return cap_fn()
        return self.meeting_services().meeting_ai_capabilities()

    def meeting_ai_request(self, op: str, header: dict, payload: bytes, device: dict) -> dict:
        with self._lock:
            handler = self._meeting_ai_handler
        if handler is not None:
            return handler(op, header, payload, device)
        return self.meeting_services().handle_meeting_ai(op, header, payload, device)

    def file_decode_request(self, op: str, header: dict, payload: bytes, device: dict) -> dict:
        with self._lock:
            handler = self._file_decode_handler
        if handler is not None:
            return handler(op, header, payload, device)
        return self.meeting_services().handle_file_decode(op, header, payload, device)

    def register_meeting_ai_handler(
        self,
        handler: Optional[Callable[[str, dict, bytes, dict], dict]],
        *,
        capabilities: Optional[Callable[[], dict]] = None,
    ) -> None:
        """Attach or replace the Phase 2 meeting AI / speaker diarization handler."""
        with self._lock:
            self._meeting_ai_handler = handler
            self._meeting_ai_capabilities = capabilities
            host = self._host
        if host is not None:
            host.set_meeting_ai_handler(
                None if handler is None else self.meeting_ai_request,
                enabled=remote_settings.host_meeting_ai,
                capabilities=None if handler is None else self.meeting_ai_capabilities,
            )
        self._notify("state")

    def register_file_decode_handler(
        self,
        handler: Optional[Callable[[str, dict, bytes, dict], dict]],
    ) -> None:
        """Attach or replace the Phase 2 remote audio file decode handler."""
        with self._lock:
            self._file_decode_handler = handler
            host = self._host
        if host is not None:
            host.set_file_decode_handler(None if handler is None else self.file_decode_request)
        self._notify("state")

    def register_record_kind(self, kind: str, handler) -> None:
        """Register an additional remote record kind (e.g. ``"walkthrough"``)."""
        with self._lock:
            self._extra_record_kinds[kind] = handler
            if self._records is not None:
                self._records.kinds[kind] = handler
        self._notify("state")

    def invite_server(self):
        """Lazily instantiated Phase 4 host invite HTTP server."""
        with self._lock:
            if self._invite_server is None:
                from services.remote_asr.invite import (
                    HostInviteServer,
                    build_host_info_for_service,
                )

                self._invite_server = HostInviteServer(
                    host_info_provider=lambda: build_host_info_for_service(self),
                    pairing_code_provider=self.open_pairing,
                    cache_enabled_provider=remote_settings.host_invite_cache,
                )
            return self._invite_server

    def register_invite_server(self, server) -> None:
        """Attach an optional host invite server managed on shutdown."""
        with self._lock:
            self._invite_server = server
        self._notify("state")

    def _sync_invite_server_locked(self) -> None:
        """Start or stop ``HostInviteServer`` to match sharing & invite settings.

        Caller must hold ``self._apply_lock``.
        """
        with self._lock:
            host = self._host
            host_running = host is not None and host.running
            server = self._invite_server
            port_override = self._invite_port_override
        want_running = host_running and remote_settings.host_invite_enabled()
        port = port_override if port_override is not None else remote_settings.host_invite_port()
        error = ""
        try:
            if not want_running:
                if server is not None and getattr(server, "running", False):
                    server.stop()
                with self._lock:
                    self._invite_url = ""
                    self._invite_port_override = None
            else:
                if server is None:
                    server = self.invite_server()
                if server.running and port != 0 and server.port != port:
                    server.stop()
                if not server.running:
                    server.start(port=port, bind=self._bind)
        except OSError as exc:
            error = (
                f"Couldn't listen for client invites on port {port} ({exc.strerror or exc})."
            )
            logger.warning("Host invite server could not start: %s", exc)
        except Exception as exc:
            error = f"Couldn't start the invite server: {exc}"
            logger.exception("Host invite server could not start")
        with self._lock:
            self._invite_error = error

    def _sync_invite_server(self) -> None:
        with self._apply_lock:
            self._sync_invite_server_locked()

    def invite_state(self) -> dict:
        """Snapshot of the host invite HTTP server and current active invite link."""
        with self._lock:
            server = self._invite_server
            url = self._invite_url
            error = self._invite_error
        running = bool(server is not None and getattr(server, "running", False))
        session = server.active_invite() if server is not None else None
        active = bool(running and session is not None)
        expires_in_s = (
            session.remaining_seconds(time.monotonic())
            if active and session is not None
            else 0.0
        )
        if not active:
            url = ""
        return {
            "enabled": remote_settings.host_invite_enabled(),
            "running": running,
            "port": server.port if running and server is not None else remote_settings.host_invite_port(),
            "cache_enabled": remote_settings.host_invite_cache(),
            "active": active,
            "url": url,
            "token": session.token if active and session is not None else "",
            "expires_in_s": expires_in_s,
            "error": error,
        }

    def generate_invite(
        self,
        *,
        ttl_seconds: Optional[float] = None,
        pairing_code: Optional[str] = None,
        port: Optional[int] = None,
    ) -> dict:
        """Start the invite HTTP server (if needed) and create a fresh revocable invite."""
        from services.remote_asr.invite import (
            DEFAULT_INVITE_TTL_S,
            build_host_info_for_service,
        )
        from services.settings import SettingsKey, settings_manager

        with self._apply_lock:
            with self._lock:
                host = self._host
                host_running = host is not None and host.running
            if not host_running:
                raise RuntimeError("Turn on sharing before generating a client invite link.")
            settings_manager.save_setting(SettingsKey.REMOTE_HOST_INVITE_ENABLED, True)
            if port is not None:
                with self._lock:
                    self._invite_port_override = int(port)
            self._sync_invite_server_locked()
            with self._lock:
                error = self._invite_error
            if error:
                raise RuntimeError(error)
            server = self.invite_server()
            ttl = DEFAULT_INVITE_TTL_S if ttl_seconds is None else float(ttl_seconds)
            session = server.create_invite(ttl_seconds=ttl, pairing_code=pairing_code)
            info = build_host_info_for_service(self)
            addr = info.get("address") or "127.0.0.1"
            url = server.invite_url(str(addr), session.token)
            with self._lock:
                self._invite_url = url
        self._notify("state")
        return {
            "url": url,
            "token": session.token,
            "pairing_code": session.pairing_code,
            "port": server.port,
            "expires_at": session.expires_at,
            "session": session,
        }

    def revoke_invite(self, token: Optional[str] = None) -> bool:
        """Revoke the active invite (or one ``token``) and stop the server when revoking all."""
        from services.settings import SettingsKey, settings_manager

        with self._apply_lock:
            with self._lock:
                server = self._invite_server
            revoked = bool(server.revoke_invite(token)) if server is not None else False
            if token is None:
                settings_manager.save_setting(SettingsKey.REMOTE_HOST_INVITE_ENABLED, False)
                with self._lock:
                    self._invite_url = ""
                    self._invite_port_override = None
                self._sync_invite_server_locked()
            elif server is not None and server.active_invite() is None:
                with self._lock:
                    self._invite_url = ""
        self._notify("state")
        return revoked

    def record_kinds(self) -> Tuple[str, ...]:
        """Record kind ids offered by this host, without forcing disk initialization."""
        with self._lock:
            if self._records is not None:
                return tuple(self._records.kinds)
            return tuple(dict.fromkeys(("dictation", "meeting", "walkthrough", *self._extra_record_kinds)))

    # ---- records paired computers keep here ----

    def record_store(self):
        """Where paired computers' records are kept (services/remote_records)."""
        with self._lock:
            if self._records is None:
                from config import user_data_path
                from services.remote_records.host_store import HostRecordStore
                from services.remote_records.kinds import (
                    DictationRecords,
                    MeetingRecords,
                    WalkthroughRecords,
                )

                self._records = HostRecordStore(
                    self._records_root or user_data_path("remote_records"),
                    {
                        "dictation": DictationRecords(),
                        "meeting": MeetingRecords(),
                        "walkthrough": WalkthroughRecords(),
                        **self._extra_record_kinds,
                    },
                    max_total_bytes=lambda: remote_settings.host_max_storage_gb() * (1024 ** 3),
                    max_device_bytes=lambda: remote_settings.host_max_client_storage_gb() * (1024 ** 3),
                    device_owners=self._record_owners,
                )
            return self._records

    def records_request(self, op: str, header: dict, payload: bytes, device: dict) -> dict:
        with self._record_gate.request():
            grant = dict(device)
            grant["record_owner_ids"] = self._record_owners(device["id"])[1:]
            return self.record_store().handle(op, header, payload, grant)

    def paused_records_for_backup(self):
        return self._record_gate.paused()

    def _record_owners(self, device_id: str) -> list:
        device = next((entry for entry in self._registry.list() if entry["id"] == device_id), {})
        return [device_id, *device.get("record_owner_ids", [])]

    def records_summary(self, device_id: str) -> dict:
        """What a paired computer keeps here, per kind: ``{"count", "bytes"}``."""
        combined = {}
        store = self.record_store()
        for owner in self._record_owners(device_id):
            for kind, summary in store.summary(owner).items():
                total = combined.setdefault(kind, {"count": 0, "bytes": 0})
                for key in total:
                    total[key] += int(summary.get(key) or 0)
        return combined

    def recoverable_record_owners(self) -> list:
        paired = set()
        for device in self._registry.list():
            paired.update([device["id"], *device.get("record_owner_ids", [])])
        groups = {}
        for kind, handler in self.record_store().kinds.items():
            for owner in handler.owners():
                if owner["id"] in paired:
                    continue
                group = groups.setdefault(owner["id"], {
                    "id": owner["id"], "name": owner["name"], "counts": {},
                })
                group["counts"][kind] = owner["count"]
        return sorted(groups.values(), key=lambda group: (group["name"], group["id"]))

    def recover_device_records(self, owner_id: str, device_id: str) -> None:
        """Assign orphaned records only through the host owner's local UI."""
        with self._record_gate.paused():
            if not any(group["id"] == owner_id for group in self.recoverable_record_owners()):
                raise ValueError("These records are no longer available for recovery.")
            self._registry.attach_record_owner(device_id, owner_id)
        self._notify("records")

    def delete_orphaned_records(self, owner_id: str) -> int:
        """Delete kept records belonging to an unpaired computer."""
        with self._record_gate.paused():
            recoverable_ids = {group["id"] for group in self.recoverable_record_owners()}
            if owner_id not in recoverable_ids:
                raise ValueError("These records are not orphaned or are no longer available.")
            removed = self.record_store().delete_device(owner_id)
            self._prune_client_save_directories((owner_id,))
        self._notify("records")
        return removed

    def clean_host_temporary_files(self) -> dict:
        """Remove staged upload and export directories while record transfers are paused."""
        with self._record_gate.paused(timeout=5):
            result = self.record_store().clean_temporary()
        self._notify("records")
        return result

    def clear_invite_cache(self, cache_dir: Optional[str] = None) -> dict:
        """Delete regular files inside the LAN client installer cache directory."""
        from services.remote_asr.invite import default_invite_cache_dir

        target = os.path.abspath(str(cache_dir or default_invite_cache_dir()))
        removed_files = 0
        freed_bytes = 0
        if not os.path.islink(target) and os.path.isdir(target):
            try:
                with os.scandir(target) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                                continue
                            size = entry.stat(follow_symlinks=False).st_size
                            os.unlink(entry.path)
                            removed_files += 1
                            freed_bytes += size
                        except OSError:
                            logger.warning(
                                "Could not remove cached invite file %s",
                                entry.path,
                                exc_info=True,
                            )
            except OSError:
                logger.warning("Could not scan invite cache directory %s", target, exc_info=True)
        self._notify("state")
        return {"removed_files": removed_files, "freed_bytes": freed_bytes}

    def host_storage_snapshot(
        self,
        *,
        invite_cache_dir: Optional[str] = None,
        database_path: Optional[str] = None,
    ):
        """Return a thread-safe ``HostStorageSnapshot`` of Host Mode and client storage."""
        from services.remote_records.storage_inspector import inspect_host_storage

        return inspect_host_storage(
            self,
            invite_cache_dir=invite_cache_dir,
            database_path=database_path,
        )

    def set_keep_records(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_KEEP_RECORDS, bool(enabled))
        self._notify("state")

    def set_model_management(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MODEL_MANAGEMENT, bool(enabled))
        self._notify("state")

    def set_manage_mcp(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MANAGE_MCP, bool(enabled))
        self._notify("state")

    def set_text_cleanup(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_TEXT_CLEANUP, bool(enabled))
        self._notify("state")

    def set_fast_judgments(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_FAST_JUDGMENTS, bool(enabled))
        self._notify("state")

    def set_walkthrough_writeup(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_WALKTHROUGH_WRITEUP, bool(enabled))
        self._notify("state")

    def set_meeting_ai(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MEETING_AI, bool(enabled))
        self._notify("state")

    def set_agent_ask(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_AGENT_ASK, bool(enabled))
        self._notify("state")

    def set_invite_enabled(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_INVITE_ENABLED, bool(enabled))
        self._sync_invite_server()
        self._notify("state")

    def set_invite_port(self, port: int) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_INVITE_PORT, int(port))
        with self._lock:
            self._invite_port_override = None
        self._sync_invite_server()
        self._notify("state")

    def set_invite_cache(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_INVITE_CACHE, bool(enabled))
        self._notify("state")

    def set_host_max_storage_gb(self, gb: int) -> None:
        from services.settings import SettingsKey, settings_manager

        clamped = min(100_000, max(0, int(gb)))
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_STORAGE_GB, clamped)
        self._notify("state")

    def set_host_max_client_storage_gb(self, gb: int) -> None:
        from services.settings import SettingsKey, settings_manager

        clamped = min(100_000, max(0, int(gb)))
        settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB, clamped)
        self._notify("state")

    def _prune_client_save_directories(self, owner_ids) -> None:
        from services.settings import SettingsKey, settings_manager
        from services.storage.storage_paths import host_client_directories

        current = host_client_directories()
        changed = False
        for oid in owner_ids:
            if oid in current:
                current.pop(oid, None)
                changed = True
        if changed:
            settings_manager.save_setting(SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES, current)

    def _store_roots_and_backends(self) -> tuple:
        store = self.record_store()
        dict_handler = store.kinds.get("dictation")
        meet_handler = store.kinds.get("meeting")
        wt_handler = store.kinds.get("walkthrough")
        rec_root = getattr(dict_handler, "root", None)
        meet_root = getattr(meet_handler, "root", None)
        wt_root = getattr(wt_handler, "root", None)
        database = getattr(dict_handler, "db", None)
        repository = getattr(meet_handler, "repository", None)
        return rec_root, meet_root, wt_root, database, repository

    def set_host_save_directory(self, path: str, *, move_existing: bool = False) -> dict:
        """Set or reset the main save folder housing paired clients' files on this host.

        Clients with their own individual custom save folder are unaffected.
        """
        from services.settings import SettingsKey, settings_manager
        from services.storage.storage_paths import (
            client_dictation_dir,
            client_known_dictation_dirs,
            client_known_walkthrough_dirs,
            client_meetings_dir,
            client_walkthroughs_dir,
            ensure_writable_directory,
            host_client_directories,
            move_client_owner_files,
            recordings_dir,
        )

        normalized = ensure_writable_directory(path) if (path or "").strip() else ""
        moved_totals = {"dictations": 0, "meetings": 0, "walkthroughs": 0}
        with self._record_gate.paused(timeout=10):
            custom_map = host_client_directories()
            rec_root, meet_root, wt_root, database, repository = self._store_roots_and_backends()
            rec_root = rec_root or recordings_dir()

            # Collect all owners that inherit the main host save folder (not custom-overridden).
            owner_ids = set()
            for dev in self._registry.list():
                owner_ids.update(self._record_owners(dev["id"]))
            for group in self.recoverable_record_owners():
                if group.get("id"):
                    owner_ids.add(str(group["id"]))
            inheriting = sorted(oid for oid in owner_ids if oid not in custom_map)

            if move_existing and inheriting:
                target_settings = {
                    SettingsKey.REMOTE_HOST_SAVE_DIRECTORY: normalized,
                    SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES: custom_map,
                }
                for oid in inheriting:
                    old_dict_dirs = client_known_dictation_dirs(
                        oid, default_recordings_root=rec_root
                    )
                    old_wt_dirs = client_known_walkthrough_dirs(
                        oid, default_captures_root=wt_root
                    )
                    res = move_client_owner_files(
                        oid,
                        old_dictation_dirs=old_dict_dirs,
                        new_dictation_dir=client_dictation_dir(
                            oid, default_recordings_root=rec_root, settings=target_settings
                        ),
                        new_meetings_dir=client_meetings_dir(
                            oid, default_meetings_root=meet_root, settings=target_settings
                        ),
                        old_walkthrough_dirs=old_wt_dirs,
                        new_walkthrough_dir=client_walkthroughs_dir(
                            oid, default_captures_root=wt_root, settings=target_settings
                        ),
                        recordings_root=rec_root,
                        database=database,
                        repository=repository,
                    )
                    for k in moved_totals:
                        moved_totals[k] += int(res.get(k) or 0)

            settings_manager.save_setting(SettingsKey.REMOTE_HOST_SAVE_DIRECTORY, normalized)
        self._notify("records")
        self._notify("state")
        return {"path": normalized, "moved": moved_totals}

    def set_client_save_directory(
        self,
        device_id: str,
        path: str,
        *,
        move_existing: bool = False,
    ) -> dict:
        """Set or reset an individual client's save folder on this host."""
        from services.settings import SettingsKey, settings_manager
        from services.storage.storage_paths import (
            client_dictation_dir,
            client_known_dictation_dirs,
            client_known_walkthrough_dirs,
            client_meetings_dir,
            client_walkthroughs_dir,
            ensure_writable_directory,
            host_client_directories,
            host_save_directory,
            move_client_owner_files,
            recordings_dir,
        )

        normalized = ensure_writable_directory(path) if (path or "").strip() else ""
        moved_totals = {"dictations": 0, "meetings": 0, "walkthroughs": 0}
        with self._record_gate.paused(timeout=10):
            owner_ids = self._record_owners(device_id)
            rec_root, meet_root, wt_root, database, repository = self._store_roots_and_backends()
            rec_root = rec_root or recordings_dir()

            updated_map = host_client_directories()
            for oid in owner_ids:
                if normalized:
                    updated_map[oid] = normalized
                else:
                    updated_map.pop(oid, None)

            if move_existing:
                target_settings = {
                    SettingsKey.REMOTE_HOST_SAVE_DIRECTORY: host_save_directory(),
                    SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES: updated_map,
                }
                for oid in owner_ids:
                    old_dict_dirs = client_known_dictation_dirs(
                        oid, default_recordings_root=rec_root
                    )
                    old_wt_dirs = client_known_walkthrough_dirs(
                        oid, default_captures_root=wt_root
                    )
                    res = move_client_owner_files(
                        oid,
                        old_dictation_dirs=old_dict_dirs,
                        new_dictation_dir=client_dictation_dir(
                            oid, default_recordings_root=rec_root, settings=target_settings
                        ),
                        new_meetings_dir=client_meetings_dir(
                            oid, default_meetings_root=meet_root, settings=target_settings
                        ),
                        old_walkthrough_dirs=old_wt_dirs,
                        new_walkthrough_dir=client_walkthroughs_dir(
                            oid, default_captures_root=wt_root, settings=target_settings
                        ),
                        recordings_root=rec_root,
                        database=database,
                        repository=repository,
                    )
                    for k in moved_totals:
                        moved_totals[k] += int(res.get(k) or 0)

            settings_manager.save_setting(
                SettingsKey.REMOTE_HOST_CLIENT_DIRECTORIES, updated_map
            )
        self._notify("records")
        self._notify("state")
        return {"device_id": device_id, "path": normalized, "moved": moved_totals}

    def clear_client_save_directory(
        self,
        device_id: str,
        *,
        move_existing: bool = False,
    ) -> dict:
        """Reset an individual client back to inheriting the host main/default folder."""
        return self.set_client_save_directory(device_id, "", move_existing=move_existing)

    def mcp_request(self, op: str, header: dict, device_name: str) -> dict:
        """A paired computer's MCP request; the host re-checked its permission."""
        with self._lock:
            if self._mcp_control is None:
                from services.agent_mcp.host_control import HostMcpControl
                from services.agent_mcp.runtime import runtime
                from services.settings import settings_manager

                # One instance, so its lock serializes every paired computer.
                self._mcp_control = HostMcpControl(settings_manager, runtime)
            control = self._mcp_control
        if op == "mcp_state":
            return control.state()
        return control.configure(header["settings"])

    def manage_host_models(self, op: str, fields: dict, device_name: str) -> dict:
        """Authenticated host operations; permission remains host-controlled."""
        if not remote_settings.host_model_management():
            raise RuntimeError("Model management is disabled on the host.")
        if op == "model_catalog":
            result = self._model_manager.catalog()
            result["installation"] = self._runtime_installer.job()
            result["engine_loading"] = not self._engine_settled()
            result["engine"] = self._engine().describe()
            result["can_select"] = self._switch_engine is not None
            result["can_install_runtime"] = True
            result["runtime"] = self.runtime_state()
            return result
        if op == "download_model":
            return self._model_manager.download(fields.get("family"), fields.get("model"), device_name)
        if op == "install_runtime":
            return self._runtime_installer.install(fields.get("family"), fields.get("model"),
                                                   fields.get("device"), device_name)
        raise ValueError("Unknown model management operation.")

    def host_models(self) -> List[dict]:
        """What paired clients may switch to; none when switching isn't wired up."""
        return host_models() if self._switch_engine is not None else []

    def runtime_state(self) -> dict:
        from services.remote_asr.runtime import runtime_state

        return runtime_state(self._engine().describe())

    def configure_runtime(self, family: str, model: str, changes: dict, device_name: str) -> dict:
        """Apply bounded runtime choices to the current host engine, then await load."""
        from services.remote_asr.runtime import validate_runtime

        if self._configure_engine is None:
            raise RuntimeError("The host doesn't support remote runtime controls.")
        if not self._runtime_lock.acquire(blocking=False):
            raise RuntimeError("The host is changing its runtime. Try again in a moment.")
        try:
            if not self._engine_settled():
                raise RuntimeError("The host is loading its engine. Try again in a moment.")
            validate_runtime(self._engine().describe(), family, model, changes)
            self._configure_engine(family, model, changes, device_name)
            deadline = time.monotonic() + SWITCH_TIMEOUT_S
            while not self._engine_settled():
                if time.monotonic() >= deadline:
                    raise RuntimeError("The host is still loading its runtime. Reconnect in a moment.")
                time.sleep(_SWITCH_POLL_S)
            engine = self._engine().describe()
            if not engine.get("available"):
                raise RuntimeError(engine.get("status") or "The host couldn't load this runtime.")
            if (engine.get("family"), engine.get("model")) != (family, model):
                raise RuntimeError("The host switched models while changing its runtime.")
            return engine
        finally:
            self._runtime_lock.release()

    def select_model(self, family: str, model: str, device_name: str, device: Optional[str] = None) -> dict:
        if not self._runtime_lock.acquire(blocking=False):
            raise RuntimeError("The host is changing its engine. Try again in a moment.")
        try:
            return self._select_model(family, model, device_name, device)
        finally:
            self._runtime_lock.release()

    def _select_model(self, family: str, model: str, device_name: str, device: Optional[str]) -> dict:
        """Switch this computer to ``model`` for a paired client. Blocking.

        Runs on the client's connection thread and returns the new engine's
        ``describe()`` once it has loaded. Raises RuntimeError with a reason
        the client shows as is.
        """
        name = socket.gethostname()
        choices = self.host_models()
        if device is not None:
            from services.remote_asr.dependencies import validate_model_device

            # Rechecked by the controller on the UI thread before saving anything.
            choices = [validate_model_device(family, model, device)]
        choice = next((entry for entry in choices
                       if entry["family"] == family and entry["model"] == model), None)
        if choice is None:
            raise RuntimeError(f"{model} isn't ready on {name}. Download it there first.")
        label = choice["label"]
        current = self._engine().describe()
        running = current.get("available") and (current.get("family"), current.get("model")) == (family, model)
        if device is None and running:
            return current
        # Raises with the reason when this computer can't switch right now.
        if device is None:
            self._switch_engine(family, model, device_name)
        else:
            self._switch_engine(family, model, device_name, device)
        deadline = time.monotonic() + SWITCH_TIMEOUT_S
        while not self._engine_settled():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{name} is still loading {label}. Try again in a moment.")
            time.sleep(_SWITCH_POLL_S)
        engine = self._engine().describe()
        if not engine.get("available"):
            raise RuntimeError(engine.get("status") or f"{name} couldn't load {label}.")
        if (engine.get("family"), engine.get("model")) != (family, model):
            raise RuntimeError(f"{name} switched to another model while loading {label}.")
        logger.info("Switched to %s for paired computer %s", label, device_name)
        return engine

    def apply_host_settings(self) -> None:
        """Start or stop sharing to match settings. Errors land in host_state().

        Blocking: stopping waits for connected computers' requests to finish,
        so the Qt thread calls it on a worker. Applies run one at a time, and
        ``_lock`` is not held while the server stops or starts, so
        ``host_state`` answers meanwhile.
        """
        from services.settings import SettingsKey, settings_manager

        with self._apply_lock:
            enabled = remote_settings.host_enabled()
            port = remote_settings.host_port()
            error = ""
            try:
                with self._lock:
                    host = self._ensure_host() if enabled else self._host
                if host is not None and host.running and (not enabled or host.port != port):
                    host.stop()
                # Unlike a device change, a style change has no load event to
                # refresh the other paired computers' controls.
                if enabled and self._stop_style_watch is None:
                    self._stop_style_watch = settings_manager.watch(
                        (SettingsKey.TRANSCRIPT_STYLE,), lambda _keys: self.engine_changed()
                    )
                elif not enabled and self._stop_style_watch is not None:
                    self._stop_style_watch()
                    self._stop_style_watch = None
                if enabled and not host.running:
                    host.start(port, bind=self._bind, discovery_port=discovery.DISCOVERY_PORT)
                    # Read fresh: the network may have changed since sharing was last on.
                    self.network_profiles(refresh=True)
            except OSError as exc:
                error = (
                    f"Couldn't listen on port {port} ({exc.strerror or exc}). "
                    "Another program may be using it; choose a different port."
                )
                logger.warning("Remote engine host could not start: %s", exc)
            except Exception as exc:
                error = f"Couldn't start sharing: {exc}"
                logger.exception("Remote engine host could not start")
            with self._lock:
                self._host_error = error
            self._sync_invite_server_locked()
        self._notify("state")

    def set_host_enabled(self, enabled: bool) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_ENABLED, bool(enabled))
        self.apply_host_settings()

    def set_host_port(self, port: int) -> None:
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_HOST_PORT, int(port))
        if remote_settings.host_enabled():
            self.apply_host_settings()

    def open_pairing(self) -> Optional[str]:
        with self._lock:
            host = self._host
        if host is None or not host.running:
            return None
        return host.open_pairing()

    def cancel_pairing(self) -> None:
        with self._lock:
            host = self._host
        if host is not None:
            host.close_pairing()

    def pending_pair_request(self) -> Optional[dict]:
        """A computer asking to pair, waiting for an answer here: id, name, address, sas."""
        with self._lock:
            host = self._host
        return host.pending_request() if host is not None and host.running else None

    def pairing_grants(self) -> List[str]:
        """What a newly paired computer may do here beyond transcribing, as phrases."""
        grants = []
        if remote_settings.host_model_management():
            grants.append("download models and runtimes here")
        if remote_settings.host_keeps_records():
            grants.append("keep its dictations and meetings here")
        if remote_settings.host_manages_mcp():
            grants.append("manage MCP here, including the access token that reads every "
                          "saved dictation and meeting")
        if remote_settings.host_text_cleanup():
            grants.append("use this computer's AI cleanup and text rewrites")
        if remote_settings.host_fast_judgments():
            grants.append("run fast judgments here")
        if remote_settings.host_walkthrough_writeup():
            grants.append("run walkthrough AI write-ups here")
        if remote_settings.host_meeting_ai():
            grants.append("use meeting AI and speaker identification here")
        if remote_settings.host_agent_ask():
            grants.append("ask this computer's coding agents quick questions")
        return grants

    def answer_pair_request(self, request_id: str, allow: bool) -> bool:
        """Allow or deny it. False when it's gone (answered, canceled, or timed out)."""
        with self._lock:
            host = self._host
        return host is not None and host.answer_request(request_id, allow)

    # ---- whether other computers can reach this one ----

    def network_profiles(self, *, refresh: bool = False):
        """The Windows network profiles; None until first read. Never blocks.

        Like ``tailscale_status``: a stale or missing answer is read again on
        a background thread, and listeners hear "state" when it changes.
        """
        import sys

        if sys.platform != "win32":
            return []
        with self._lock:
            profiles = self._profiles
            stale = time.monotonic() - self._profiles_at > NETWORK_PROFILES_MAX_AGE_S
            start = (refresh or stale or profiles is None) and not self._profiles_refreshing
            if start:
                self._profiles_refreshing = True
        if start:
            threading.Thread(
                target=self._refresh_profiles, name="remote-engine-network-profiles", daemon=True
            ).start()
        return profiles

    def _refresh_profiles(self) -> None:
        from services.remote_asr.reachability import windows_network_profiles

        try:
            profiles = windows_network_profiles()
        finally:
            with self._lock:
                self._profiles_refreshing = False
        with self._lock:
            changed = profiles != self._profiles
            self._profiles = profiles
            self._profiles_at = time.monotonic()
        if changed:
            self._notify("state")

    def _reachability_notes(self, lan, discovery_error: str) -> list:
        from services.system.lan_address import local_ipv4_addresses
        from services.remote_asr.reachability import host_notes

        try:
            return host_notes(lan, local_ipv4_addresses(), self.network_profiles(), discovery_error)
        except Exception:
            logger.debug("Reachability check failed", exc_info=True)
            return []

    def remove_device(self, device_id: str, *, delete_records: bool = False) -> bool:
        """Forget a paired computer; with ``delete_records``, what it stored here too.

        Kept records stay in this computer's History and Past Meetings,
        badged with the computer they came from.
        """
        if delete_records:
            with self._record_gate.paused():
                owners = self._record_owners(device_id)
                for owner in owners:
                    self.record_store().delete_device(owner)
                self._prune_client_save_directories(owners)
                removed = self.remove_device(device_id)
            self._notify("records")
            return removed
        with self._lock:
            host = self._host
        if host is not None:
            removed = host.remove_device(device_id)
        else:
            removed = self._registry.remove(device_id)
            self._notify("devices")
        return removed

    def rename_device(self, device_id: str, name: str) -> Optional[dict]:
        """Call a paired computer ``name`` on this one, on what it keeps here too.

        An empty name goes back to the one it paired with. Returns its entry
        as ``host_state()["devices"]`` lists it, or None when it isn't paired.
        """
        with self._lock:
            host = self._host
        if host is not None:
            device = host.rename_device(device_id, name)
        else:
            device = self._registry.rename(device_id, name)
            if device is not None:
                self._notify("devices")
        if device is None:
            return None
        store = self.record_store()
        if sum(store.rename_device(owner, device["name"]) for owner in self._record_owners(device_id)):
            self._notify("records")
        return device

    def engine_changed(self) -> None:
        """This computer's engine may have changed (it just finished loading).

        Refreshes the share line, and has the host tell connected clients
        still on the old engine, on a background thread since each close
        waits for its handshake. A no-op for clients already on this engine.
        """
        self._notify("engine")
        with self._lock:
            host = self._host
        if host is None or not host.running:
            return
        threading.Thread(
            target=host.engine_changed, name="remote-engine-changed", daemon=True
        ).start()

    def connected_clients(self) -> List[dict]:
        """The paired computers connected now, each with whether it's being served.

        What ``host_state()["clients"]`` lists, without the rest of the state,
        so it is cheap enough to ask on every ``activity`` event.
        """
        with self._lock:
            host = self._host
        return host.connected_clients() if host is not None and host.running else []

    def update_active(self) -> bool:
        host = self._host
        return host is not None and host.update_active()

    def prepare_update(self) -> dict:
        host = self._host
        return host.prepare_update() if host is not None else {"reason": "Speech sharing is off"}

    def cancel_update(self, token: str) -> bool:
        host = self._host
        return host is not None and host.cancel_update(token)

    def update_status(self) -> dict:
        host = self._host
        running = host is not None and host.running
        activity = host.update_status() if running else {}
        ready = bool(running and not activity["maintenance"] and self._engine_settled()
                     and self._engine().describe().get("available"))
        return {**activity, "running": running, "engine_ready": ready}

    def host_activity(self, events: Optional[int] = None) -> dict:
        """What paired computers asked of this host since sharing started.

        In memory and cheap, like ``connected_clients()``; the last session's
        counts stay readable after sharing stops, until it starts again.
        """
        from services.remote_asr.activity import empty_snapshot

        with self._lock:
            host = self._host
        return host.activity.snapshot(events) if host is not None else empty_snapshot()

    def engine_state(self) -> dict:
        """``describe()`` of the engine this computer would share, even while sharing is off."""
        return self._engine().describe()

    def host_state(self) -> dict:
        with self._lock:
            host = self._host
            error = self._host_error
        running = host is not None and host.running
        state = {
            "enabled": remote_settings.host_enabled(),
            "running": running,
            "port": host.port if running else remote_settings.host_port(),
            "error": error,
            "host_name": socket.gethostname(),
            "address": None,
            # "lan", or "vpn" when a VPN's is the only address there is.
            "address_kind": None,
            "fingerprint": host.identity.fingerprint if host is not None else "",
            "pairing": host.pairing_status() if running else None,
            "clients": host.connected_clients() if running else [],
            "devices": self._registry.list(),
            "engine": self._engine().describe() if running else None,
            "tailscale": self.tailscale_status(),
            "tailscale_trust": remote_settings.host_tailscale_trust(),
            "model_management": remote_settings.host_model_management(),
            "keep_records": remote_settings.host_keeps_records(),
            "manage_mcp": remote_settings.host_manages_mcp(),
            "text_cleanup": remote_settings.host_text_cleanup(),
            "fast_judgments": remote_settings.host_fast_judgments(),
            "walkthrough_writeup": remote_settings.host_walkthrough_writeup(),
            "meeting_ai": remote_settings.host_meeting_ai(),
            "agent_ask": remote_settings.host_agent_ask(),
            "invite_enabled": remote_settings.host_invite_enabled(),
            "invite_port": remote_settings.host_invite_port(),
            "invite_cache": remote_settings.host_invite_cache(),
            "max_storage_gb": remote_settings.host_max_storage_gb(),
            "max_client_storage_gb": remote_settings.host_max_client_storage_gb(),
            "save_directory": remote_settings.host_save_directory(),
            "client_directories": remote_settings.host_client_directories(),
            "pair_request": host.pending_request() if running else None,
            # Why other computers may not reach this one (reachability.Note).
            "notes": [],
        }
        if running:
            lan = None
            try:
                from services.system.lan_address import best_lan_address

                lan = best_lan_address()
                if lan is not None:
                    state["address"], state["address_kind"] = lan.address, lan.kind
            except Exception:
                logger.debug("LAN address lookup failed", exc_info=True)
            state["notes"] = self._reachability_notes(lan, host.discovery.error)
        return state

    def shutdown(self) -> None:
        if self._history_client is not None:
            self._history_client.stop()
        with self._apply_lock:
            if self._stop_style_watch is not None:
                self._stop_style_watch()
                self._stop_style_watch = None
            with self._lock:
                host = self._host
                ai_services = self._ai_services
                meeting_services = self._meeting_services
                invite_server = self._invite_server
                self._invite_url = ""
                self._invite_port_override = None
                self._pending_pairing = None
            if host is not None:
                host.stop()
            if ai_services is not None:
                try:
                    ai_services.shutdown()
                except Exception:
                    logger.debug("Host AI services shutdown raised", exc_info=True)
            if meeting_services is not None and hasattr(meeting_services, "shutdown"):
                try:
                    meeting_services.shutdown()
                except Exception:
                    logger.debug("Host meeting services shutdown raised", exc_info=True)
            if invite_server is not None and hasattr(invite_server, "stop"):
                try:
                    invite_server.stop()
                except Exception:
                    logger.debug("Host invite server shutdown raised", exc_info=True)

    def start_client_history(self):
        if self._history_client is None:
            from services.remote_history.client import HistoryClient

            self._history_client = HistoryClient()
        self._history_client.start()

    def set_share_history(self, enabled):
        from services.settings import SettingsKey, settings_manager

        settings_manager.save_setting(SettingsKey.REMOTE_CLIENT_HISTORY, enabled is True)
        self.refresh_client_history()
        self._notify("client")

    def refresh_client_history(self):
        if self._history_client is not None:
            self._history_client.refresh()

    # ---- client ----

    def client_pairing(self) -> Optional[remote_settings.ClientPairing]:
        return remote_settings.load_client_pairing()

    def pair(self, address: str, code: Optional[str], *,
             tailscale: bool = False) -> remote_settings.ClientPairing:
        """Pair with the host at ``address``. Blocking; run it off the UI thread.

        ``tailscale=True`` pairs without a code, which the host allows only
        for its owner's own Tailscale computers.
        """
        from services.remote_asr.client import pair_with_host

        host, port = protocol.parse_address(address)
        result = pair_with_host(host, port, code, socket.gethostname(), tailscale=tailscale)
        return self._paired(host, port, result)

    def request_pairing(self, address: str, *, on_code: Callable[[str], None],
                        canceled: Optional[threading.Event] = None) -> remote_settings.ClientPairing:
        """Ask the host at ``address`` to let this computer pair, with no code to type.

        Blocking until its owner answers; run it off the UI thread.
        ``on_code`` gets the six digits to show here, which the host shows too.
        """
        from services.remote_asr.client import request_pairing

        host, port = protocol.parse_address(address)
        result = request_pairing(host, port, socket.gethostname(), on_code=on_code,
                                 canceled=canceled)
        return self._paired(host, port, result)

    def _paired(self, host: str, port: int, result) -> remote_settings.ClientPairing:
        from services.storage.credentials import CredentialStoreError

        with self._pairing_save_lock:
            try:
                pairing = remote_settings.save_client_pairing(host, port, result)
            except CredentialStoreError:
                with self._lock:
                    self._pending_pairing = (host, port, result)
                raise
            with self._lock:
                self._pending_pairing = None
        if self._history_client is not None:
            self._history_client.refresh()
        from services.remote_asr.ai_client import reset_ai_connection_pool

        reset_ai_connection_pool()
        logger.info("Paired with remote engine host %s at %s (%s)",
                    pairing.host_name, pairing.address, pairing.via)
        self._notify("client")
        if self.on_client_changed is not None:
            self.on_client_changed()
        return pairing

    def pending_pairing_name(self) -> str:
        with self._lock:
            return self._pending_pairing[2].host_name if self._pending_pairing else ""

    def retry_pairing_save(self) -> remote_settings.ClientPairing:
        """Ask for credential access and save the already-approved pairing. Blocking."""
        from services.storage.credentials import store

        with self._pairing_save_lock:
            with self._lock:
                pending = self._pending_pairing
            if pending is None:
                raise ValueError("Connect to a computer before retrying key storage.")
            store().request_access(remote_settings.token_credential())
            return self._paired(*pending)

    def remote_host_stats(self):
        """Fetch a host-wide snapshot off the UI thread, independently of dictation."""
        from services.remote_asr.client import (
            RemoteConnection,
            RemoteEngineError,
            RemoteRequestError,
        )
        from services.remote_asr.stats import read_snapshot

        pairing = self.client_pairing()
        if pairing is None:
            raise RemoteEngineError("Pair with a host in Settings → Remote engine to see its stats.")
        token = remote_settings.load_client_token()
        if not token:
            raise RemoteEngineError("Pair with the host again in Settings → Remote engine.")
        connection = RemoteConnection(
            pairing.host, pairing.port, token, pairing.fingerprint, alternates=pairing.alternates,
        )
        try:
            ready = connection.connect()
            capabilities = ready.get("capabilities")
            if not isinstance(capabilities, dict) or capabilities.get("host_stats") is not True:
                raise RemoteEngineError("Update OpenWhisper on the host to view its stats here.")
            try:
                summary = read_snapshot(connection.request("host_stats", timeout=20))
            except (ValueError, RemoteRequestError) as exc:
                raise RemoteEngineError("Couldn’t read the host’s stats. Try refreshing.") from exc
            if pairing != self.client_pairing():
                raise RemoteEngineError("The paired host changed. Refresh to see its stats.")
            return pairing.name_for(ready.get("host", {}).get("name")), summary
        finally:
            connection.close()

    def remote_model_request(self, op: str, *, expected_pairing=None, **fields) -> dict:
        """One off-UI-thread management request, separate from dictation.

        No automatic retry: a dropped reply may already have started a download
        or switched the engine. A fresh catalog read reconciles that state.
        """
        from services.remote_asr.client import RemoteConnection, RemoteEngineError

        if op not in ("model_catalog", "download_model", "install_runtime", "select_model"):
            raise ValueError("Unknown model management operation.")
        pairing = self.client_pairing()
        token = remote_settings.load_client_token()
        if pairing is None or not token:
            raise RemoteEngineError("Pair with a host before managing its models.")
        if expected_pairing is not None and pairing != expected_pairing:
            raise RemoteEngineError("The paired host changed. Close this window and open Manage host models again.")
        connection = RemoteConnection(
            pairing.host, pairing.port, token, pairing.fingerprint, alternates=pairing.alternates,
        )
        try:
            ready = connection.connect()
            capabilities = ready.get("capabilities")
            if not isinstance(capabilities, dict) or "model_management" not in capabilities:
                raise RemoteEngineError("Update OpenWhisper on the host to manage its models remotely.")
            if capabilities.get("model_management") is not True:
                raise RemoteEngineError(
                    "Model management is disabled on the host. Enable it in Settings → Remote engine there."
                )
            installs = op == "install_runtime" or "device" in fields
            if installs and capabilities.get("runtime_installation") is not True:
                raise RemoteEngineError(
                    "Update OpenWhisper on the host to install runtimes and choose a model's device remotely."
                )
            # A model switch replies only once the host has loaded it.
            timeout = SWITCH_TIMEOUT_S + 10 if op == "select_model" else 30
            result = connection.request(op, timeout=timeout, **fields)
            if op == "model_catalog":
                if "engine_by_backend" not in result:
                    from services.remote_asr.model_management import reconcile_legacy_catalog

                    reconcile_legacy_catalog(ready, result)
                if self.on_host_catalog is not None:
                    self.on_host_catalog(pairing, ready, result)
            return result
        finally:
            connection.close()

    def remote_mcp_request(self, op: str, *, expected_pairing=None, **fields) -> dict:
        """One off-UI-thread request to the paired host's MCP server.

        A ``RemoteRequestError`` whose ``code`` is "unsupported" (an older host)
        or "forbidden" (its owner hasn't allowed it) says why the host won't
        answer; any other ``RemoteEngineError`` means it is out of reach.
        Writes are never retried:
        a dropped reply may already have applied, and a fresh ``mcp_state``
        read shows what the host now has.
        """
        from services.remote_asr.client import (
            RemoteConnection,
            RemoteEngineError,
            RemoteRequestError,
        )

        if op not in ("mcp_state", "mcp_configure"):
            raise ValueError("Unknown MCP operation.")
        pairing = self.client_pairing()
        token = remote_settings.load_client_token()
        if pairing is None or not token:
            raise RemoteEngineError("Pair with a host before managing its MCP server.")
        if expected_pairing is not None and pairing != expected_pairing:
            raise RemoteEngineError("The paired host changed.")
        connection = RemoteConnection(
            pairing.host, pairing.port, token, pairing.fingerprint, alternates=pairing.alternates,
        )
        try:
            ready = connection.connect()
            capabilities = ready.get("capabilities")
            if not isinstance(capabilities, dict) or "mcp_control" not in capabilities:
                raise RemoteRequestError(
                    "Update OpenWhisper on the host to manage its MCP server from here.",
                    code="unsupported",
                )
            if capabilities.get("mcp_control") is not True:
                raise RemoteRequestError(
                    f"{pairing.host_name} isn't letting paired computers manage its MCP server. "
                    "Turn on \"Allow paired computers to manage MCP\" in Settings → Remote engine there.",
                    code="forbidden",
                )
            return connection.request(op, timeout=30, **fields)
        finally:
            connection.close()

    def rename_host(self, name: str) -> Optional[remote_settings.ClientPairing]:
        """Call the paired host ``name`` on this computer; "" goes back to its own name."""
        pairing = remote_settings.rename_client_host(name)
        if pairing is not None:
            logger.info("Renamed the paired host to %s", pairing.host_name)
            self._notify("host_renamed")
        return pairing

    def forget_host(self) -> None:
        with self._pairing_save_lock:
            with self._lock:
                self._pending_pairing = None
            remote_settings.forget_client_pairing()
        if self._history_client is not None:
            self._history_client.refresh()
        from services.remote_asr.ai_client import reset_ai_connection_pool

        reset_ai_connection_pool()
        self._notify("client")
        if self.on_client_changed is not None:
            self.on_client_changed()
