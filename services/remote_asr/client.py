"""Client side of the remote engine: pairing and the request connection.

``RemoteConnection.request`` has the signature of ``SpeechProcess.request``
(services/local_asr/process.py), so ``RemoteSpeechBackend`` drives a host
exactly as ``LocalSpeechBackend`` drives its local worker.
"""
from __future__ import annotations

import hmac
import json
import logging
import secrets
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Callable, Optional

from services.remote_asr import protocol
from services.remote_asr.tls import client_context, peer_fingerprint

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 6.0
#: Per address when there are others to try after it, so a laptop away from
#: home doesn't wait the full timeout on its LAN address before Tailscale.
FALLBACK_CONNECT_TIMEOUT_S = 2.5
#: Waiting for ``ready``/``paired`` after the socket opens.
HANDSHAKE_TIMEOUT_S = 10.0
PROBE_TIMEOUT_S = 2.0
#: A paired connection pings the host this often, and closes when a pong
#: takes longer than the timeout (as websockets' own keepalive would).
KEEPALIVE_INTERVAL_S = 20.0
KEEPALIVE_TIMEOUT_S = 20.0
#: How often a request waiting on the host checks for a cancel, which keeps
#: the connection and so can't interrupt the read the way closing it did.
_REQUEST_POLL_S = 0.05
#: A host missing from its saved addresses is looked for on the network at
#: most this often.
REDISCOVER_INTERVAL_S = 30.0


class RemoteEngineError(RuntimeError):
    """A user-facing reason the remote engine can't be used right now."""


class RemoteHostBusy(RemoteEngineError):
    """The host rejected a connection before work; a later retry is safe."""

    retryable = True

    def __init__(self, message: str, *, retry_after_ms=None):
        super().__init__(message)
        self.retry_after_s = (
            retry_after_ms / 1000 if isinstance(retry_after_ms, (int, float))
            and not isinstance(retry_after_ms, bool) and retry_after_ms >= 0 else None
        )


class RemoteRequestError(RuntimeError):
    """The host answered a request with an error; ``code`` names the kind, if any."""

    def __init__(self, message: str, *, code=None, retry_after_ms=None):
        super().__init__(message)
        self.code = code if isinstance(code, str) else None
        self.retry_after_s = (
            retry_after_ms / 1000 if isinstance(retry_after_ms, (int, float))
            and not isinstance(retry_after_ms, bool) and retry_after_ms >= 0 else None
        )
        self.retryable = self.code == "busy"


class RemoteConnectionLost(RemoteEngineError):
    """The connection dropped. ``sent`` says whether the host got the request."""

    def __init__(self, message: str, *, sent: bool):
        super().__init__(message)
        self.sent = sent


class RemoteDecodeNotStarted(RemoteEngineError):
    """The request was not sent or the host refused it before decoding."""


class RemoteUnreachable(RemoteEngineError):
    """Nothing accepted a connection at the address.

    ``refused`` when a computer there turned it away (nothing listening on
    the port), as opposed to no answer at all (a firewall, another network,
    or nothing at that address).
    """

    def __init__(self, message: str, *, refused: bool = False):
        super().__init__(message)
        self.refused = refused


class PairingCanceled(RemoteEngineError):
    """The person stopped waiting for the host to allow pairing."""


@dataclass(frozen=True)
class PairingResult:
    token: str
    device_id: str
    host_name: str
    fingerprint: str
    #: The host's other addresses, tried when the paired one is out of reach.
    alternates: tuple = ()
    via: str = "code"


@dataclass(frozen=True)
class ProbeResult:
    host_name: str
    protocol: int
    engine: dict
    tailscale_pairing: bool
    #: The certificate the host presented, so finds by different routes merge.
    fingerprint: str = ""
    #: Takes pairing requests its owner allows on its own screen.
    approval: bool = False

    @property
    def compatible(self) -> bool:
        return self.protocol == protocol.PROTOCOL_VERSION


def _uri(host: str, port: int) -> str:
    return f"wss://{protocol.format_address(host, port)}{protocol.PATH}"


@contextmanager
def _open(host: str, port: int, timeout: float):
    """Open the TLS WebSocket, translating failures into plain language."""
    from inspect import signature

    from websockets.exceptions import InvalidHandshake, InvalidStatus
    from websockets.sync.client import connect

    where = protocol.format_address(host, port)
    # RemoteConnection runs its own heartbeat. Before websockets 15 the
    # threaded client had no keepalive and passed extra options to socket.
    keepalive = {"ping_interval": None} if "ping_interval" in signature(connect).parameters else {}
    stack = ExitStack()
    try:
        connection = connect(
            _uri(host, port),
            ssl=client_context(),
            open_timeout=timeout,
            close_timeout=2,
            max_size=protocol.MAX_REPLY_BYTES,
            compression=None,
            logger=logging.getLogger("websockets.remote_engine"),
            **keepalive,
        )
        ws = stack.enter_context(connection)
    except InvalidStatus as exc:
        raise RemoteEngineError(
            f"{where} answered, but it isn't an OpenWhisper remote engine "
            f"(HTTP {exc.response.status_code})."
        ) from exc
    except InvalidHandshake as exc:
        raise RemoteEngineError(f"{where} isn't an OpenWhisper remote engine.") from exc
    except socket.gaierror as exc:
        raise RemoteUnreachable(f"Couldn't find a computer named {host}.") from exc
    except ConnectionRefusedError as exc:
        raise RemoteUnreachable(
            f"Couldn't reach {where}: nothing there is accepting connections on that "
            "port. Check that the host is sharing its engine, on that port.",
            refused=True,
        ) from exc
    except (OSError, TimeoutError) as exc:
        raise RemoteUnreachable(
            f"Couldn't reach {where}. Check that the host is on, sharing its "
            "engine, and allowed through its firewall."
        ) from exc

    # Only translate failures during opening. A failed close mustn't hide
    # an error from a request, or turn successful pairing into a failure.
    try:
        yield ws
    finally:
        try:
            stack.close()
        except Exception:
            logger.debug("Remote engine socket close raised", exc_info=True)


def _socket_state(ws):
    try:
        return ws.state
    except AttributeError:  # websockets 13 exposes the state on the protocol only.
        return ws.protocol.state


def _host_seconds(reply: dict) -> Optional[float]:
    """The time the host says it spent on a request; None from a host too old to say."""
    host_ms = reply.get("host_ms")
    if isinstance(host_ms, (int, float)) and host_ms >= 0:
        return host_ms / 1000
    return None


def _read_json(ws, timeout: float) -> dict:
    from websockets.exceptions import ConnectionClosed

    try:
        raw = ws.recv(timeout=timeout)
    except TimeoutError as exc:
        raise RemoteEngineError("The host didn't answer in time.") from exc
    except ConnectionClosed as exc:
        raise RemoteEngineError("The host closed the connection.") from exc
    try:
        message = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RemoteEngineError("The host sent a reply this version can't read.") from exc
    if not isinstance(message, dict):
        raise RemoteEngineError("The host sent a reply this version can't read.")
    return message


def probe_host(host: str, port: int = protocol.DEFAULT_PORT, *,
               timeout: float = PROBE_TIMEOUT_S) -> ProbeResult:
    """Ask whether ``host`` is sharing an engine, without pairing or a token."""
    with _open(host, port, timeout) as ws:
        fingerprint = peer_fingerprint(ws.socket)
        ws.send(json.dumps({"type": "probe", "protocol": protocol.PROTOCOL_VERSION}))
        reply = _read_json(ws, timeout)
    if reply.get("type") != "probe":
        raise RemoteEngineError(f"{protocol.format_address(host, port)} didn't answer the probe.")
    host_info = reply.get("host") if isinstance(reply.get("host"), dict) else {}
    engine = reply.get("engine") if isinstance(reply.get("engine"), dict) else {}
    try:
        version = int(reply.get("protocol"))
    except (TypeError, ValueError):
        version = 0
    return ProbeResult(
        host_name=str(host_info.get("name") or host),
        protocol=version,
        engine=engine,
        tailscale_pairing=reply.get("tailscale_pairing") is True,
        fingerprint=fingerprint,
        approval=reply.get("approval") is True,
    )


def _pairing_result(reply: dict, fingerprint: str, host: str, via: str) -> PairingResult:
    """The host's ``paired`` reply, checked against the certificate this socket saw."""
    if reply.get("type") == "error":
        raise RemoteEngineError(str(reply.get("message") or "The host refused to pair."))
    token = reply.get("token")
    host_info = reply.get("host") if isinstance(reply.get("host"), dict) else {}
    if reply.get("type") != "paired" or not isinstance(token, str) or not token:
        raise RemoteEngineError("The host sent a pairing reply this version can't read.")
    advertised = str(host_info.get("fingerprint") or "")
    if advertised and not hmac.compare_digest(advertised.upper(), fingerprint):
        # The certificate we saw is not the one the host says it has: someone
        # is between the two computers.
        raise RemoteEngineError(
            "The host's certificate didn't match what it reported. Pairing was "
            "stopped; try again on a network you trust."
        )
    addresses = host_info.get("addresses") if isinstance(host_info.get("addresses"), list) else []
    return PairingResult(
        token=token,
        device_id=str(reply.get("device_id") or ""),
        host_name=str(host_info.get("name") or host),
        fingerprint=fingerprint,
        alternates=tuple(dict.fromkeys(
            str(a) for a in addresses if isinstance(a, str) and a and a != host
        )),
        via=via,
    )


def pair_with_host(
    host: str,
    port: int,
    code: Optional[str],
    device_name: str,
    *,
    tailscale: bool = False,
    expected_fingerprint: Optional[str] = None,
    timeout: float = CONNECT_TIMEOUT_S,
) -> PairingResult:
    """Trade the code shown on the host for this computer's own token.

    With ``tailscale=True`` no code is sent: the host checks through
    Tailscale that this computer belongs to its owner. When
    ``expected_fingerprint`` is given, the peer's TLS certificate SHA-256
    fingerprint is verified in constant time BEFORE sending the pairing
    request so the code is never exposed to a wrong or MITM host. Either
    way, the certificate seen here is the one pinned from now on, so
    compare the fingerprint the host shows with ``PairingResult.fingerprint``.
    """
    request = {
        "type": "pair",
        "protocol": protocol.PROTOCOL_VERSION,
        "device_name": device_name,
    }
    if tailscale:
        request["tailscale"] = True
    else:
        code = "".join(ch for ch in str(code or "") if ch.isdigit())
        if not code:
            raise RemoteEngineError("Enter the pairing code shown on the host.")
        request["code"] = code
    expected = (expected_fingerprint or "").strip().upper()
    with _open(host, port, timeout) as ws:
        fingerprint = peer_fingerprint(ws.socket)
        if expected and not hmac.compare_digest(fingerprint.upper(), expected):
            raise RemoteEngineError(
                f"The host at {protocol.format_address(host, port)} presented "
                f"a different security identity ({protocol.short_fingerprint(fingerprint) or 'unknown'}) "
                f"than expected ({protocol.short_fingerprint(expected)}). Pairing was stopped."
            )
        ws.send(json.dumps(request))
        reply = _read_json(ws, HANDSHAKE_TIMEOUT_S)
    return _pairing_result(reply, fingerprint, host, "tailscale" if tailscale else "code")


#: Longest a pairing request waits for the host's owner to answer.
APPROVAL_WAIT_S = 150.0


def request_pairing(
    host: str,
    port: int,
    device_name: str,
    *,
    on_code: Callable[[str], None],
    canceled: Optional[threading.Event] = None,
    timeout: float = CONNECT_TIMEOUT_S,
) -> PairingResult:
    """Ask the host's owner to allow this computer, with no code to type.

    ``on_code`` gets the six digits to show here once both sides have them
    (see ``protocol.pairing_sas``); the host shows the same six while it
    asks. Blocks until the host answers, or ``canceled`` is set, which
    raises PairingCanceled.
    """
    canceled = canceled or threading.Event()
    with _open(host, port, timeout) as ws:
        fingerprint = peer_fingerprint(ws.socket)
        ws.send(json.dumps({
            "type": "pair_request",
            "protocol": protocol.PROTOCOL_VERSION,
            "device_name": device_name,
        }))
        reply = _read_json(ws, HANDSHAKE_TIMEOUT_S)
        if reply.get("type") == "error":
            raise RemoteEngineError(str(reply.get("message") or "The host refused to pair."))
        commitment = reply.get("commit")
        if reply.get("type") != "pair_commit" or not isinstance(commitment, str):
            raise RemoteEngineError("The host sent a pairing reply this version can't read.")
        client_nonce = secrets.token_bytes(protocol.PAIRING_NONCE_BYTES)
        ws.send(json.dumps({"type": "pair_nonce", "nonce": client_nonce.hex()}))
        reveal = _read_json(ws, HANDSHAKE_TIMEOUT_S)
        if reveal.get("type") == "error":
            raise RemoteEngineError(str(reveal.get("message") or "The host refused to pair."))
        try:
            host_nonce = bytes.fromhex(str(reveal.get("nonce") or ""))
        except ValueError:
            host_nonce = b""
        if (reveal.get("type") != "pair_reveal"
                or len(host_nonce) != protocol.PAIRING_NONCE_BYTES
                or not hmac.compare_digest(protocol.pairing_commitment(host_nonce), commitment)):
            raise RemoteEngineError(
                "The host's pairing answer didn't check out. Pairing was stopped; "
                "try again on a network you trust."
            )
        on_code(protocol.pairing_sas(host_nonce, client_nonce, fingerprint))
        reply = _await_decision(ws, canceled)
    return _pairing_result(reply, fingerprint, host, "approval")


def _await_decision(ws, canceled: threading.Event) -> dict:
    """The host's answer once its owner decides; cancel tells the host and stops."""
    from websockets.exceptions import ConnectionClosed

    deadline = time.monotonic() + APPROVAL_WAIT_S
    while True:
        if canceled.is_set():
            try:
                ws.send(json.dumps({"type": "pair_cancel"}))
            except Exception:
                logger.debug("Could not tell the host pairing was canceled", exc_info=True)
            raise PairingCanceled("Pairing canceled.")
        if time.monotonic() >= deadline:
            raise RemoteEngineError("The host didn't answer in time. Try again.")
        try:
            raw = ws.recv(timeout=0.2)
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            raise RemoteEngineError("The host closed the connection before answering.") from exc
        try:
            message = json.loads(raw) if isinstance(raw, str) else None
        except ValueError:
            message = None
        if not isinstance(message, dict):
            raise RemoteEngineError("The host sent a reply this version can't read.")
        return message


class _WrongPlace(RemoteEngineError):
    """Nothing, or some other computer, answered at this address; try the next."""


class RemoteConnection:
    """One authenticated connection to a host; one request in flight at a time.

    ``alternates`` are the host's other addresses (its LAN and Tailscale
    IPs). They are tried in order when ``host`` doesn't answer, or answers
    with a different certificate, which is what a laptop away from home
    sees at its home LAN address. The token is only ever sent after the
    pinned certificate matches, whichever address answered.

    websockets reads close frames on its own thread, and ``_heartbeat``
    pings every 20 s, so ``alive``, ``latency`` and ``beats`` describe the
    socket between requests without anything more going over it.
    """

    #: The address that last worked for each host certificate, tried first
    #: next time so only the first connection pays for a dead address.
    _last_good: dict = {}
    _last_good_lock = threading.Lock()

    def __init__(self, host: str, port: int, token: str, fingerprint: str, *,
                 alternates=(), timeout: float = CONNECT_TIMEOUT_S, history_enabled=None,
                 meeting_intelligence_enabled=None,
                 reports_recording: bool = False):
        self.host = host
        self.port = port
        self._hosts = tuple(dict.fromkeys([host, *[a for a in alternates if a]]))
        self._token = token
        self._fingerprint = (fingerprint or "").upper()
        self._timeout = timeout
        self._history_enabled = history_enabled
        self._meeting_intelligence_enabled = meeting_intelligence_enabled
        self._reports_recording = reports_recording
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._serial = 0
        #: Requests up to this serial were given up on; their replies are skipped.
        self._abandoned = 0
        self._closed = False
        self._stopped = threading.Event()
        self._ws = None
        self._socket_context = None
        self._rtt: Optional[float] = None
        self._beats = 0
        self.ready: dict = {}

    @property
    def where(self) -> str:
        return protocol.format_address(self.host, self.port)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def alive(self) -> bool:
        """Open as far as this computer can tell, without sending anything.

        A host that quits or stops sharing closes the socket at once; one
        that sleeps or leaves the network is noticed when a keepalive ping
        goes unanswered, 20 to 40 s later.
        """
        from websockets.protocol import State

        ws = self._ws
        return not self._closed and ws is not None and _socket_state(ws) is State.OPEN

    @property
    def closed_for_engine_change(self) -> bool:
        """The host closed this connection because it switched engines.

        Reads the close frame itself. ``ws.close_code`` stays None until the
        socket is fully closed, but ``alive`` is already False while it is
        closing, and check_link asks for the reason right then.
        """
        ws = self._ws
        try:
            frame = ws.protocol.close_rcvd if ws is not None else None
            return frame is not None and frame.code == protocol.CLOSE_ENGINE_CHANGED
        except Exception:  # a socket that can't say why it closed: not an engine change
            return False

    @property
    def latency(self) -> Optional[float]:
        """The last keepalive's round trip in seconds; None before one returns."""
        return self._rtt

    @property
    def beats(self) -> int:
        """Keepalive pongs so far: one right after connecting, then every 20 s."""
        return self._beats

    @property
    def via_tailscale(self) -> bool:
        """Whether the address that answered is on the tailnet.

        Judged by the peer's IP rather than the name paired with, which may
        be a MagicDNS name or a LAN host name.
        """
        from services.remote_asr.tailscale import is_tailscale_address

        ws = self._ws
        try:
            peer = ws.remote_address[0] if ws is not None else self.host
        except (AttributeError, IndexError, OSError, TypeError):
            peer = self.host
        return is_tailscale_address(peer)

    def _candidates(self) -> tuple:
        with self._last_good_lock:
            preferred = self._last_good.get(self._fingerprint)
        if preferred in self._hosts:
            return (preferred, *[host for host in self._hosts if host != preferred])
        return self._hosts

    def connect(self) -> dict:
        """Open, verify the pinned certificate, authenticate. Returns ``ready``.

        When no known address has the host, it is looked for on this network
        by its certificate (``discovery.find_host``), which follows a host
        the router gave a new address. The certificate is checked there as
        anywhere else, so a forged discovery answer gets no token.
        """
        candidates = self._candidates()
        errors = {}
        for index, host in enumerate(candidates):
            final = index == len(candidates) - 1
            timeout = self._timeout if final else min(self._timeout, FALLBACK_CONNECT_TIMEOUT_S)
            try:
                reply = self._connect_to(host, timeout)
            except _WrongPlace as exc:
                errors[host] = exc
                if not final:
                    logger.info("Remote engine not at %s (%s); trying %s",
                                host, exc, candidates[index + 1])
                continue
            self._arrived(host, reply, remember_route=len(candidates) > 1)
            return reply
        moved = self._search_network(candidates)
        if moved is not None:
            logger.info("Remote engine isn't at its saved addresses; trying %s, where it answered",
                        moved.where)
            port, self.port = self.port, moved.port
            try:
                reply = self._connect_to(moved.address, self._timeout)
            except _WrongPlace as exc:
                self.port = port
                errors[moved.address] = exc
            else:
                self._hosts = (*self._hosts, moved.address)
                self._arrived(moved.address, reply, remember_route=True)
                return reply
        # Report the address the user paired with; the others were a bonus.
        raise errors.get(self._hosts[0]) or next(iter(errors.values()))

    #: When each certificate was last looked for on the network, so a host
    #: that is simply off isn't searched for on every retry.
    _searched_at: dict = {}

    def _search_network(self, tried) -> Optional[object]:
        """Where the host answers discovery now, if that's somewhere not yet tried."""
        fingerprint = self._fingerprint
        if not fingerprint:
            return None
        now = time.monotonic()
        with self._last_good_lock:
            last = self._searched_at.get(fingerprint)
            if last is not None and now - last < REDISCOVER_INTERVAL_S:
                return None
            self._searched_at[fingerprint] = now
        try:
            from services.remote_asr import discovery

            found = discovery.find_host(fingerprint)
        except Exception:
            logger.debug("Looking for the remote engine on the network failed", exc_info=True)
            return None
        if found is None or (found.address in tried and found.port == self.port):
            return None
        return found

    def _arrived(self, host: str, reply: dict, *, remember_route: bool) -> None:
        if remember_route:
            with self._last_good_lock:
                self._last_good[self._fingerprint] = host
        info = reply.get("host") if isinstance(reply.get("host"), dict) else {}
        addresses = info.get("addresses")
        if not isinstance(addresses, list):
            return
        try:
            from services.remote_asr import settings as remote_settings

            # The host lists where it is now; a saved pairing follows it.
            remote_settings.remember_host_addresses(self._fingerprint, host, self.port, addresses)
        except Exception as exc:
            # Type only: the pairing being saved holds the access token.
            logger.warning("Could not save the remote engine's addresses: %s", type(exc).__name__)

    def _connect_to(self, host: str, timeout: float) -> dict:
        from websockets.exceptions import ConnectionClosed

        # Keep the context open beyond authentication only on success.
        with ExitStack() as opening:
            try:
                ws = opening.enter_context(_open(host, self.port, timeout))
            except RemoteEngineError as exc:
                raise _WrongPlace(str(exc)) from exc
            where = protocol.format_address(host, self.port)
            seen = peer_fingerprint(ws.socket)
            if not self._fingerprint or not hmac.compare_digest(seen, self._fingerprint):
                raise _WrongPlace(
                    f"{where} presented a different certificate than when this "
                    "computer paired with it. If OpenWhisper was reinstalled there, "
                    "pair again; otherwise something is intercepting the connection."
                )
            hello = {
                "type": "hello",
                "protocol": protocol.PROTOCOL_VERSION,
                "token": self._token,
            }
            if self._history_enabled is not None:
                hello.update(purpose="history", history_enabled=self._history_enabled is True)
                if self._meeting_intelligence_enabled is not None:
                    hello["meeting_intelligence_enabled"] = (
                        self._meeting_intelligence_enabled is True
                    )
            elif self._reports_recording:
                hello["capabilities"] = {"recording_activity": True}
            try:
                ws.send(json.dumps(hello))
            except ConnectionClosed:
                # A full host can send its refusal and close before hello.
                # Read the queued reply so its retry delay still reaches callers.
                pass
            reply = _read_json(ws, HANDSHAKE_TIMEOUT_S)
            if reply.get("type") == "error":
                if reply.get("code") == "busy":
                    raise RemoteHostBusy(
                        str(reply.get("message") or "The host is busy. Try again shortly."),
                        retry_after_ms=reply.get("retry_after_ms"),
                    )
                raise RemoteEngineError(str(reply.get("message") or "The host refused the connection."))
            if reply.get("type") != "ready":
                raise RemoteEngineError("The host sent a reply this version can't read.")
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("Transcription canceled")
                self._ws = ws
                self._socket_context = opening.pop_all()
                self.host = host
        self.ready = reply
        try:
            threading.Thread(
                target=self._heartbeat, args=(ws,), name="remote-engine-keepalive", daemon=True,
            ).start()
        except BaseException:
            self._mark_closed()
            raise
        return reply

    def _heartbeat(self, ws) -> None:
        """Ping now and every KEEPALIVE_INTERVAL_S, timing each pong.

        This stands in for websockets' own keepalive, which times pongs with
        time.monotonic(): on Windows before Python 3.13 that ticks every
        15.6 ms, so a home network's round trip always read 0. A pong missing
        for KEEPALIVE_TIMEOUT_S closes the connection, as websockets' would.
        """
        from websockets.protocol import State

        while not self._stopped.is_set():
            started = time.perf_counter()
            try:
                try:
                    pong = ws.ping(ack_on_close=True)
                except TypeError:  # websockets before ack_on_close
                    pong = ws.ping()
            except Exception:
                return  # closed
            answered = pong.wait(KEEPALIVE_TIMEOUT_S)
            if self._stopped.is_set() or _socket_state(ws) is not State.OPEN:
                return
            if not answered:
                logger.info("Remote engine at %s missed a keepalive ping; closing", self.where)
                self._mark_closed()
                return
            with self._state_lock:
                self._rtt = time.perf_counter() - started
                self._beats += 1
            self._stopped.wait(KEEPALIVE_INTERVAL_S)

    def request(self, op: str, *, timeout: float = 180.0, audio=None,
                payload: Optional[bytes] = None, **fields) -> dict:
        return self.request_timed(op, timeout=timeout, audio=audio, payload=payload, **fields)[0]

    def recording_activity(self, op: str, recording_id: str) -> None:
        """A capture start should wait only briefly for its reservation."""
        timeout = 0.75
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            raise RemoteEngineError("The remote speech connection is busy. Try again shortly.")
        try:
            ws, serial = self._send_request(op, None, None, {"recording_id": recording_id})
            self._await_reply(ws, serial, deadline)
        finally:
            self._lock.release()

    def receive_history(self, timeout=1):
        if self._history_enabled is None or self.closed:
            raise RemoteEngineError("The client history connection is closed.")
        return self._ws.recv(timeout=timeout)

    def send_history(self, payload):
        if self._history_enabled is None or self.closed:
            raise RemoteEngineError("The client history connection is closed.")
        self._ws.send(payload)

    def request_timed(self, op: str, *, timeout: float = 180.0, audio=None,
                      payload: Optional[bytes] = None,
                      **fields) -> tuple[dict, Optional[float]]:
        """``request``, plus the seconds the host says it spent on it.

        The host's time is None from a host too old to report it.
        ``payload`` sends raw bytes (a record's file) in place of audio.
        """
        with self._lock:
            ws, serial = self._send_request(op, audio, payload, fields)
            deadline = time.monotonic() + timeout
            reply = self._await_reply(ws, serial, deadline)
            result = reply.get("result")
            return (result if isinstance(result, dict) else {}), _host_seconds(reply)

    def _send_request(self, op: str, audio, payload: Optional[bytes], fields: dict):
        """Send one request; returns the socket it went out on and its serial."""
        from websockets.exceptions import ConnectionClosed

        with self._state_lock:
            if self._closed or self._ws is None:
                raise RemoteConnectionLost(f"Lost the connection to {self.where}.", sent=False)
            ws = self._ws
            self._serial += 1
            serial = self._serial
        try:
            ws.send(protocol.pack_request({"id": serial, "op": op, **fields}, audio,
                                          payload=payload))
        except (ConnectionClosed, OSError) as exc:
            self._mark_closed()
            raise RemoteConnectionLost(
                f"Lost the connection to {self.where}.", sent=False
            ) from exc
        return ws, serial

    def _await_reply(self, ws, serial: int, deadline: float) -> dict:
        """The reply to request ``serial``; host errors are raised."""
        while True:
            raw = self._receive(ws, serial, deadline)
            if raw is None:
                continue
            try:
                reply = json.loads(raw)
            except (TypeError, ValueError):
                continue
            # A reply to an abandoned request arrives late and is skipped
            # here, by the next request, since its id is older.
            if not isinstance(reply, dict) or reply.get("id") != serial:
                continue
            if reply.get("code") == "engine_changed":
                self._mark_closed()
                raise RemoteConnectionLost(str(reply.get("error")), sent=True)
            if "error" in reply:
                raise RemoteRequestError(
                    str(reply["error"]), code=reply.get("code"),
                    retry_after_ms=reply.get("retry_after_ms"),
                )
            return reply

    def _receive(self, ws, serial: int, deadline: float):
        """The next frame, or None when a poll interval passed without one."""
        from websockets.exceptions import ConnectionClosed

        if self._abandoned >= serial:
            raise RuntimeError("Transcription canceled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.close()
            raise RuntimeError(
                f"The remote engine on {self.where} timed out; the connection was closed."
            )
        try:
            raw = ws.recv(timeout=min(_REQUEST_POLL_S, remaining))
        except TimeoutError:
            if self._closed:
                raise RuntimeError("Transcription canceled")
            return None
        except (ConnectionClosed, OSError) as exc:
            if self._closed:
                raise RuntimeError("Transcription canceled")
            self._mark_closed()
            raise RemoteConnectionLost(
                f"Lost the connection to {self.where}.", sent=True
            ) from exc
        if self._closed:
            raise RuntimeError("Transcription canceled")
        return raw

    def abandon(self) -> None:
        """Stop waiting for the request in flight, but keep the connection.

        What a cancel does: the host finishes that request either way, since
        a disconnect doesn't interrupt a decode, so closing would only cost
        the next dictation a reconnect.
        """
        with self._state_lock:
            self._abandoned = self._serial

    def _mark_closed(self) -> None:
        with self._state_lock:
            self._closed = True
            self._ws = None
            context, self._socket_context = self._socket_context, None
        self._stopped.set()
        if context is not None:
            context.close()

    def close(self) -> None:
        """Drop the connection; a request waiting on another thread is canceled."""
        with self._state_lock:
            if self._closed:
                return
        self._mark_closed()
