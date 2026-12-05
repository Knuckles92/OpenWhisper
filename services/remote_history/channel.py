from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field

from services.remote_asr import protocol

logger = logging.getLogger(__name__)
QUERY_TIMEOUT = 5.0
MEETING_QUERY_TIMEOUT = 15.0
LIVE_STATE_FANOUT_TIMEOUT = 2.5

MEETING_READ_OPS = frozenset({
    "meeting_live_state",
    "meeting_dashboard_state",
    "meeting_intelligence_context",
})
MEETING_WRITE_OPS = frozenset({
    "patch_meeting_state",
    "report_meeting_agent_activity",
    "complete_meeting_note_adjustment",
    "complete_meeting_finalization",
    "submit_meeting_custom_report",
})
MEETING_OPS = MEETING_READ_OPS | MEETING_WRITE_OPS

_ERROR_CODES = frozenset({
    "unavailable",
    "sharing_disabled",
    "permission_denied",
    "not_found",
    "invalid_query",
    "snapshot_unavailable",
    "unsupported",
    "refused",
    "busy",
})

_DEFAULT_MESSAGES = {
    "sharing_disabled": "History sharing is disabled on this client.",
    "permission_denied": "Act as Meeting Intelligence is turned off on this paired client.",
    "not_found": "Record not found on this client.",
    "invalid_query": "Invalid client query.",
    "snapshot_unavailable": "This client's saved insights are unavailable.",
    "unsupported": "Direct client queries are not available on this server.",
    "refused": "The paired client refused that live meeting operation.",
    "busy": "The paired client's meeting is busy right now. Retry shortly.",
}


def _safe_error_message(message: object) -> str | None:
    if not isinstance(message, str):
        return None
    cleaned = message.strip()
    if not cleaned or len(cleaned) > 300 or any(ord(ch) < 32 for ch in cleaned):
        return None
    return cleaned


class ClientUnavailable(RuntimeError):
    def __init__(self, code="unavailable", message: str | None = None):
        if not isinstance(code, str) or code not in _ERROR_CODES:
            code = "unavailable"
        self.code = code
        safe_msg = _safe_error_message(message)
        super().__init__(
            safe_msg
            or _DEFAULT_MESSAGES.get(
                code, "Client history is unavailable. The client may be offline."
            )
        )


@dataclass
class _Peer:
    ws: object
    enabled: bool
    meeting_intelligence: bool = False
    supports_meeting: bool = False
    pending: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    send_lock: threading.Lock = field(default_factory=threading.Lock)

    def _send_and_wait(self, msg_type: str, operation: str, params: dict, *, timeout: float):
        event = threading.Event()
        request_id = uuid.uuid4().hex
        with self.lock:
            if len(self.pending) >= 8:
                raise ClientUnavailable()
            response = {}
            self.pending[request_id] = (event, response)
        try:
            payload = json.dumps(
                {
                    "type": msg_type,
                    "id": request_id,
                    "operation": operation,
                    "params": params,
                }
            )
            with self.send_lock:
                self.ws.send(payload)
            if not event.wait(timeout):
                raise ClientUnavailable()
            if response.get("error"):
                raise ClientUnavailable(response["error"], response.get("message"))
            return response["result"]
        except (KeyError, OSError) as exc:
            raise ClientUnavailable() from exc
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def query(self, operation, params):
        with self.lock:
            if not self.enabled:
                raise ClientUnavailable("sharing_disabled")
        return self._send_and_wait("history_query", operation, params, timeout=QUERY_TIMEOUT)

    def meeting_query(self, operation, params, *, timeout: float = MEETING_QUERY_TIMEOUT):
        if operation not in MEETING_OPS:
            raise ClientUnavailable("invalid_query")
        with self.lock:
            if not self.supports_meeting:
                raise ClientUnavailable(
                    "unsupported",
                    "This paired client needs an update to support remote live meeting intelligence.",
                )
            if operation in MEETING_WRITE_OPS and not self.meeting_intelligence:
                raise ClientUnavailable("permission_denied")
            if operation in MEETING_READ_OPS and not (self.enabled or self.meeting_intelligence):
                raise ClientUnavailable("sharing_disabled")
        return self._send_and_wait("meeting_query", operation, params, timeout=timeout)

    def disconnect(self):
        with self.lock:
            self.enabled = False
            self.meeting_intelligence = False
            for event, response in self.pending.values():
                response["error"] = "unavailable"
                event.set()


class HistoryBroker:
    def __init__(self, registry):
        self.registry = registry
        self._lock = threading.Lock()
        self._peers = {}
        self._accepting = False

    def start(self):
        with self._lock:
            self._accepting = True

    def clients(self):
        with self._lock:
            return [
                {
                    "device_id": device["id"],
                    "name": device["name"],
                    "status": (
                        "online"
                        if self._peers[device["id"]].enabled
                        else "sharing_disabled"
                    )
                    if device["id"] in self._peers
                    else "unavailable",
                    "meeting_intelligence": (
                        self._peers[device["id"]].meeting_intelligence
                        if device["id"] in self._peers
                        else False
                    ),
                }
                for device in self.registry.list()
            ]

    def device_name(self, device_id: str) -> str:
        for device in self.registry.list():
            if device["id"] == device_id:
                return str(device.get("name") or "")
        return ""

    def query(self, device_id, operation, params):
        with self._lock:
            peer = self._peers.get(device_id)
        if peer is None or not any(d["id"] == device_id for d in self.registry.list()):
            raise ClientUnavailable()
        try:
            return peer.query(operation, params)
        except ClientUnavailable:
            raise
        except Exception as exc:
            raise ClientUnavailable() from exc

    def meeting_query(self, device_id, operation, params, *, timeout: float = MEETING_QUERY_TIMEOUT):
        devices = self.registry.list()
        device = next((d for d in devices if d["id"] == device_id), None)
        with self._lock:
            peer = self._peers.get(device_id)
        if peer is None or device is None:
            raise ClientUnavailable(
                "unavailable",
                f"Paired client {device['name']!r} is offline or unavailable."
                if device is not None
                else "Paired client is offline or unknown.",
            )
        name = str(device.get("name") or device_id)
        try:
            return peer.meeting_query(operation, params, timeout=timeout)
        except ClientUnavailable as exc:
            if exc.code == "permission_denied":
                raise ClientUnavailable(
                    "permission_denied",
                    f"Act as Meeting Intelligence is turned off on paired client {name!r}. "
                    f"Enable it in Meeting Mode or Settings > API & MCP on {name!r}.",
                ) from None
            if exc.code == "sharing_disabled":
                raise ClientUnavailable(
                    "sharing_disabled",
                    f"History sharing and Act as Meeting Intelligence are both off on paired client {name!r}.",
                ) from None
            raise
        except Exception as exc:
            raise ClientUnavailable() from exc

    def remote_live_meetings(self, *, timeout: float = LIVE_STATE_FANOUT_TIMEOUT) -> list[dict[str, object]]:
        """Query reachable paired clients for active, starting, paused, or finalizing meetings."""
        devices = self.registry.list()
        targets: list[tuple[str, str, _Peer, bool]] = []
        with self._lock:
            for device in devices:
                did = device["id"]
                peer = self._peers.get(did)
                if peer is None or not peer.supports_meeting:
                    continue
                if not (peer.enabled or peer.meeting_intelligence):
                    continue
                targets.append((did, str(device.get("name") or did), peer, peer.meeting_intelligence))
        if not targets:
            return []

        def _probe(entry: tuple[str, str, _Peer, bool]) -> dict[str, object] | None:
            did, name, peer, mi_enabled = entry
            try:
                res = peer.meeting_query("meeting_live_state", {}, timeout=timeout)
            except Exception:
                return None
            if not isinstance(res, dict):
                return None
            has_live = bool(
                res.get("active")
                or res.get("starting")
                or res.get("paused")
                or res.get("finalizing")
                or (res.get("background_count") or 0) > 0
            )
            if not has_live:
                return None
            summary: dict[str, object] = {
                "device_id": did,
                "device_name": name,
                "meeting_intelligence_enabled": mi_enabled,
                "active": bool(res.get("active", False)),
                "starting": bool(res.get("starting", False)),
                "paused": bool(res.get("paused", False)),
                "finalizing": bool(res.get("finalizing", False)),
                "meeting_id": res.get("meeting_id"),
                "ref": res.get("ref"),
                "status": str(res.get("status") or "idle"),
                "elapsed_s": res.get("elapsed_s", 0.0),
                "background_count": res.get("background_count", 0),
                "background_jobs": res.get("background_jobs", []),
            }
            for key in ("title", "display_title", "live_highlights_status", "counts", "finalization"):
                if key in res:
                    summary[key] = res[key]
            return summary

        if len(targets) == 1:
            one = _probe(targets[0])
            return [one] if one is not None else []
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            results = list(pool.map(_probe, targets))
        return [item for item in results if item is not None]

    def serve(self, ws, device, token, enabled, *, meeting_intelligence_enabled=None):
        peer = _Peer(
            ws,
            enabled is True,
            meeting_intelligence=(meeting_intelligence_enabled is True),
            supports_meeting=(meeting_intelligence_enabled is not None),
        )
        with self._lock:
            if not self._accepting:
                ws.close(1001, "host stopped sharing")
                return
            previous = self._peers.get(device["id"])
            self._peers[device["id"]] = peer
        if previous is not None:
            previous.disconnect()
            previous.ws.close(1001, "history connection replaced")
        try:
            with peer.send_lock:
                ws.send(
                    json.dumps(
                        {
                            "type": "ready",
                            "capabilities": {
                                "client_history": True,
                                "client_meeting_intelligence": True,
                            },
                        }
                    )
                )
            for frame in ws:
                if self.registry.authenticate(token) is None:
                    break
                if (
                    not isinstance(frame, str)
                    or len(frame.encode("utf-8")) > protocol.MAX_REPLY_BYTES
                ):
                    break
                reply = json.loads(frame)
                if not isinstance(reply, dict) or reply.get("type") not in (
                    "history_result",
                    "meeting_result",
                ):
                    break
                with peer.lock:
                    pending = peer.pending.get(reply.get("id"))
                    if pending:
                        event, response = pending
                        response.update(
                            {
                                k: reply[k]
                                for k in ("result", "error", "message")
                                if k in reply
                            }
                        )
                        event.set()
        except Exception:
            logger.debug("Client history connection closed", exc_info=True)
        finally:
            peer.disconnect()
            with self._lock:
                if self._peers.get(device["id"]) is peer:
                    self._peers.pop(device["id"], None)
            ws.close()

    def remove(self, device_id=None):
        with self._lock:
            if device_id is None:
                self._accepting = False
            peers = [
                p for d, p in self._peers.items() if device_id is None or d == device_id
            ]
            for d in list(self._peers):
                if device_id is None or d == device_id:
                    self._peers.pop(d)
        for peer in peers:
            peer.disconnect()
            peer.ws.close(1001, "history connection closed")
