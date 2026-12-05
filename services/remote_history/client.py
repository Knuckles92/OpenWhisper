from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from services.agent_api.store import (
    HistoryStore,
    InvalidQuery,
    NotFound,
    SnapshotUnavailable,
)
from services.automation.control import ControlError as LiveControlError
from services.automation.control import require_app_control
from services.remote_asr import protocol, settings as remote_settings
from services.remote_asr.client import RemoteConnection
from services.remote_history.channel import MEETING_READ_OPS, MEETING_WRITE_OPS

logger = logging.getLogger(__name__)


class _Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    q: str | None = Field(default=None, min_length=1, max_length=500)
    kind: Literal["all", "meeting", "transcription"] = "all"
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=2048)
    since: str | None = Field(default=None, max_length=80)
    before: str | None = Field(default=None, max_length=80)
    record_id: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[^/\\?#\x00-\x1f]+$"
    )
    meeting_id: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[^/\\?#\x00-\x1f]+$"
    )
    segment_id: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[^/\\?#\x00-\x1f]+$"
    )
    start_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    end_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class _MeetingQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    meeting_id: str | None = Field(default=None, max_length=200)
    since_segment_id: str | None = Field(default=None, max_length=200)
    after_start_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    limit: int = Field(default=150, ge=1, le=300)
    include_recent_context: int = Field(default=24, ge=0, le=50)
    ops: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=25)
    pass_kind: Literal["", "cards", "notes", "polish", "consolidation"] = "cards"
    agent_name: str = Field(default="", max_length=80)
    label: str | None = Field(default=None, min_length=1, max_length=240)
    kind: Literal[
        "thinking", "writing", "tool", "turn", "retry", "compaction", "start", "settled", "update"
    ] = "update"
    tool: str = Field(default="", max_length=80)
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    ok: bool = True
    message: str = Field(default="", max_length=500)
    applied: int = Field(default=0, ge=0, le=500)
    status: Literal["completed", "failed", "ready"] = "completed"
    run_repair: bool = True
    markdown: str = Field(default="", max_length=60_000)
    report_id: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=200)
    request_text: str = Field(default="", max_length=2_000)
    sources: dict[str, Any] | None = None


_FIELDS = {
    "check": set(),
    "transcriptions": {"q", "limit", "cursor", "since", "before"},
    "meetings": {"q", "limit", "cursor", "since", "before"},
    "search": {"q", "kind", "limit", "cursor", "since", "before"},
    "transcription": {"record_id"},
    "meeting": {"meeting_id"},
    "segments": {"meeting_id", "limit", "cursor", "start_s", "end_s"},
    "segment": {"meeting_id", "segment_id"},
    "insights": {"meeting_id"},
}
_REQUIRED = {
    "transcription": ("record_id",),
    "meeting": ("meeting_id",),
    "segments": ("meeting_id",),
    "segment": ("meeting_id", "segment_id"),
    "insights": ("meeting_id",),
    "search": ("q",),
}

_MEETING_FIELDS = {
    "meeting_live_state": set(),
    "meeting_dashboard_state": {"meeting_id"},
    "meeting_intelligence_context": {
        "meeting_id",
        "since_segment_id",
        "after_start_s",
        "limit",
        "include_recent_context",
    },
    "patch_meeting_state": {"ops", "meeting_id", "pass_kind", "agent_name"},
    "report_meeting_agent_activity": {
        "label",
        "kind",
        "tool",
        "pass_kind",
        "agent_name",
        "meeting_id",
    },
    "complete_meeting_note_adjustment": {
        "request_id",
        "ok",
        "message",
        "applied",
        "meeting_id",
    },
    "complete_meeting_finalization": {
        "status",
        "message",
        "meeting_id",
        "run_repair",
    },
    "submit_meeting_custom_report": {
        "markdown",
        "meeting_id",
        "report_id",
        "title",
        "request_text",
        "status",
        "message",
        "sources",
    },
}
_MEETING_REQUIRED = {
    "patch_meeting_state": ("ops",),
    "report_meeting_agent_activity": ("label",),
    "complete_meeting_note_adjustment": ("request_id",),
}

_SAFE_CONTROL_ERRORS = frozenset({"not_found", "refused", "busy", "unavailable", "invalid_value"})

# Seconds before reconnecting, and before asking again a host without client history.
_RETRY_S = 10
_RETRY_UNSUPPORTED_S = 60


def _default_meeting_intelligence_enabled() -> bool:
    try:
        from services.settings import SettingsKey, settings_manager

        saved = settings_manager.load_settings((SettingsKey.API_MEETING_INTELLIGENCE,))
        return SettingsKey.API_MEETING_INTELLIGENCE.read(saved) is True
    except Exception:
        return False


def _query_values(operation, params):
    """The store arguments for a host's query, or InvalidQuery/ValidationError."""
    if (
        operation not in _FIELDS
        or not isinstance(params, dict)
        or set(params) - _FIELDS[operation]
    ):
        raise InvalidQuery()
    query = _Query.model_validate(params)
    values = query.model_dump(include=query.model_fields_set, exclude_none=True)
    _dates_to_utc(values)
    if (
        values.get("since")
        and values.get("before")
        and values["since"] >= values["before"]
    ):
        raise InvalidQuery()
    if (
        query.start_s is not None
        and query.end_s is not None
        and query.start_s >= query.end_s
    ):
        raise InvalidQuery()
    if any(name not in values for name in _REQUIRED.get(operation, ())):
        raise InvalidQuery()
    return values


def _meeting_query_values(operation, params):
    """Validated kwargs for a host's live meeting query, or InvalidQuery/ValidationError."""
    if (
        operation not in _MEETING_FIELDS
        or not isinstance(params, dict)
        or set(params) - _MEETING_FIELDS[operation]
    ):
        raise InvalidQuery()
    query = _MeetingQuery.model_validate(params)
    values = query.model_dump(include=query.model_fields_set)
    for name in _MEETING_REQUIRED.get(operation, ()):
        if name not in values or values[name] is None:
            raise InvalidQuery()
    if operation == "patch_meeting_state" and values.get("pass_kind") == "":
        raise InvalidQuery()
    if operation == "complete_meeting_finalization" and values.get("status") == "ready":
        raise InvalidQuery()
    if operation == "submit_meeting_custom_report" and values.get("status") == "completed":
        raise InvalidQuery()
    return values


def _dates_to_utc(values):
    for name in ("since", "before"):
        if name in values:
            date = datetime.fromisoformat(values[name])
            if date.tzinfo is None:
                raise InvalidQuery()
            values[name] = date.astimezone(UTC).isoformat()


class HistoryReader:
    def __init__(self, database, enabled):
        self.store = HistoryStore(database)
        self.enabled = enabled

    def query(self, operation, params):
        if not self.enabled():
            return {"error": "sharing_disabled"}
        try:
            values = _query_values(operation, params)
            result = getattr(self.store, operation)(**values)
            data = result.model_dump(mode="json") if result is not None else {}
            return {"result": data} if self.enabled() else {"error": "sharing_disabled"}
        except NotFound:
            return {"error": "not_found"}
        except SnapshotUnavailable:
            return {"error": "snapshot_unavailable"}
        except (InvalidQuery, ValidationError, ValueError, TypeError):
            return {"error": "invalid_query"}
        except Exception as exc:
            # Type only: a message could carry the query or the database path.
            logger.warning("Could not answer the host's history query: %s", type(exc).__name__)
            return {"error": "unavailable"}


class MeetingIntelligenceHandler:
    """Execute validated live Meeting Mode reads/writes for a paired host's MCP."""

    def __init__(self, app_control, history_enabled, meeting_intelligence_enabled):
        self.app_control = app_control
        self.history_enabled = history_enabled
        self.meeting_intelligence_enabled = meeting_intelligence_enabled

    def query(self, operation, params):
        if operation in MEETING_WRITE_OPS:
            if not self.meeting_intelligence_enabled():
                return {"error": "permission_denied"}
        elif operation in MEETING_READ_OPS:
            if not (self.history_enabled() or self.meeting_intelligence_enabled()):
                return {"error": "sharing_disabled"}
        else:
            return {"error": "invalid_query"}

        try:
            values = _meeting_query_values(operation, params)
            ctrl = self.app_control()
            result = self._dispatch(ctrl, operation, values)
            if operation in MEETING_WRITE_OPS and not self.meeting_intelligence_enabled():
                return {"error": "permission_denied"}
            if operation in MEETING_READ_OPS and not (
                self.history_enabled() or self.meeting_intelligence_enabled()
            ):
                return {"error": "sharing_disabled"}
            return {"result": result if isinstance(result, dict) else {}}
        except LiveControlError as exc:
            code = exc.code if exc.code in _SAFE_CONTROL_ERRORS else "unavailable"
            if code == "invalid_value":
                code = "invalid_query"
            reply: dict[str, Any] = {"error": code}
            if exc.message:
                reply["message"] = str(exc.message)[:300]
            return reply
        except (InvalidQuery, ValidationError, ValueError, TypeError):
            return {"error": "invalid_query"}
        except Exception as exc:
            logger.warning("Could not answer the host's meeting query: %s", type(exc).__name__)
            return {"error": "unavailable"}

    @staticmethod
    def _dispatch(ctrl, operation: str, values: dict[str, Any]):
        if operation == "meeting_live_state":
            return ctrl.meeting_status()
        if operation == "meeting_dashboard_state":
            return ctrl.get_meeting_dashboard_state(**values)
        if operation == "meeting_intelligence_context":
            return ctrl.get_meeting_intelligence_context(**values)
        if operation == "patch_meeting_state":
            return ctrl.patch_meeting_state(**values)
        if operation == "report_meeting_agent_activity":
            return ctrl.report_meeting_agent_activity(**values)
        if operation == "complete_meeting_note_adjustment":
            return ctrl.complete_meeting_note_adjustment(**values)
        if operation == "complete_meeting_finalization":
            return ctrl.complete_meeting_finalization(**values)
        if operation == "submit_meeting_custom_report":
            if "title" in values and values["title"] is None:
                values["title"] = ""
            return ctrl.submit_meeting_custom_report(**values)
        raise InvalidQuery()


class HistoryClient:
    def __init__(
        self,
        database=None,
        *,
        pairing=None,
        token=None,
        enabled=None,
        meeting_intelligence_enabled=None,
        app_control=None,
    ):
        self.database = database
        self.pairing = pairing or remote_settings.load_client_pairing
        self.token = token or remote_settings.load_client_token
        self.enabled = enabled or remote_settings.client_shares_history
        self._custom_mi = meeting_intelligence_enabled is not None
        self.meeting_intelligence_enabled = (
            meeting_intelligence_enabled or _default_meeting_intelligence_enabled
        )
        self.app_control = app_control or require_app_control
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._connection = None
        self._unwatch = None

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            if not self._custom_mi and self._unwatch is None:
                try:
                    from services.settings import SettingsKey, settings_manager

                    self._unwatch = settings_manager.watch(
                        (SettingsKey.API_MEETING_INTELLIGENCE, SettingsKey.REMOTE_CLIENT_HISTORY),
                        lambda _keys: self.refresh(),
                    )
                except Exception:
                    logger.debug("Could not install HistoryClient settings watch", exc_info=True)
            self._thread = threading.Thread(
                target=self._run, name="client-history", daemon=True
            )
            self._thread.start()

    def refresh(self):
        self._wake.set()
        with self._lock:
            connection = self._connection
        if connection:
            connection.close()

    def stop(self):
        self._stop.set()
        with self._lock:
            unwatch, self._unwatch = self._unwatch, None
        if unwatch is not None:
            try:
                unwatch()
            except Exception:
                pass
        self.refresh()
        if self._thread:
            self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            delay = self._connect_once()
            if delay > 0:
                self._wake.wait(delay)

    def _connect_once(self):
        """Serve the host's queries over one connection; returns the seconds to wait after."""
        connection = None
        reader = None
        retry_delay = _RETRY_S
        try:
            pairing = self.pairing()
            token = self.token() if pairing else None
            if pairing and token:
                hist_on = self.enabled() is True
                mi_on = self.meeting_intelligence_enabled() is True
                connection = RemoteConnection(
                    pairing.host,
                    pairing.port,
                    token,
                    pairing.fingerprint,
                    alternates=pairing.alternates,
                    history_enabled=hist_on,
                    meeting_intelligence_enabled=mi_on,
                )
                with self._lock:
                    self._connection = connection
                ready = connection.connect()
                if ready.get("capabilities", {}).get("client_history") is True:
                    from config import config

                    reader = HistoryReader(
                        self.database or config.DATABASE_FILE, self.enabled
                    )
                    meeting_handler = MeetingIntelligenceHandler(
                        self.app_control, self.enabled, self.meeting_intelligence_enabled
                    )
                    if self._answer_queries(connection, reader, meeting_handler, hist_on, mi_on):
                        retry_delay = 0.0
                else:
                    retry_delay = _RETRY_UNSUPPORTED_S
        except Exception as exc:
            # Reconnection never interrupts speech or moves saved records.
            logger.debug("History connection to the host ended: %s", type(exc).__name__)
        finally:
            if connection:
                connection.close()
            if reader:
                reader.store.close()
            with self._lock:
                self._connection = None
        return retry_delay

    def _answer_queries(self, connection, reader, meeting_handler, hist_on, mi_on) -> bool:
        """Process incoming queries; returns True when flags changed and we should reconnect now."""
        while not self._stop.is_set() and not self._wake.is_set():
            try:
                frame = connection.receive_history()
            except TimeoutError:
                if (self.enabled() is True) != hist_on or (
                    self.meeting_intelligence_enabled() is True
                ) != mi_on:
                    return True
                continue
            request = _incoming_query(frame)
            if request is None:
                break
            if request.get("type") == "meeting_query":
                connection.send_history(_meeting_reply(meeting_handler, request))
            else:
                connection.send_history(_history_reply(reader, request))
        return False


def _incoming_query(frame):
    """The host's query in ``frame``, or None for anything else (which ends the session)."""
    if not isinstance(frame, str):
        return None
    raw_len = len(frame.encode("utf-8"))
    if raw_len > protocol.MAX_MEETING_QUERY_BYTES:
        return None
    request = json.loads(frame)
    if not isinstance(request, dict):
        return None
    msg_type = request.get("type")
    if msg_type == "history_query":
        return request if raw_len <= protocol.MAX_HEADER_BYTES else None
    if msg_type == "meeting_query":
        return request
    return None


def _history_reply(reader, request):
    response = reader.query(request.get("operation"), request.get("params"))
    response.update(type="history_result", id=request.get("id"))
    payload = json.dumps(response)
    if len(payload.encode("utf-8")) > protocol.MAX_REPLY_BYTES:
        payload = json.dumps(
            {
                "type": "history_result",
                "id": request.get("id"),
                "error": "unavailable",
            }
        )
    return payload


def _meeting_reply(handler, request):
    response = handler.query(request.get("operation"), request.get("params"))
    response.update(type="meeting_result", id=request.get("id"))
    payload = json.dumps(response)
    if len(payload.encode("utf-8")) > protocol.MAX_REPLY_BYTES:
        payload = json.dumps(
            {
                "type": "meeting_result",
                "id": request.get("id"),
                "error": "unavailable",
            }
        )
    return payload
