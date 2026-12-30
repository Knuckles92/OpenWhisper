"""Text filters: outside programs and services that change dictated text.

A filter sees the words of a live dictation or action at one stage
(``before_cleanup`` or ``after_cleanup``) and answers with new text, no
change, or "deliver nothing". Saved filters (Settings > Hooks) run first, in
their saved order, then plugins, then filters leased over the API in the order they
were registered; a dictation Route by voice may send to an action is routed
before plugins and leases (``StageRun``). Words either changed are a program's, not
the user's (``FilterOutcome.program_changed``).

Request: ``{"v":1,"stage","job_id","mode","action_id","text","language","app"}``
as JSON (POSTed to an ``http`` filter; on stdin, with a newline, for a
``program`` filter). Before cleanup, unchanged text may also carry timed
``segments``, and ``words`` when a saved before-cleanup filter asks for word
timings. Reply: ``{"text": "…"}`` replaces the text, ``{}``, an
empty body or HTTP 204 keeps it, ``{"cancel": true}`` delivers nothing (so
does an empty ``text``). Anything else (an error, a timeout, a reply that
isn't a JSON object or has the wrong types) keeps the text and publishes
``filter.failed`` without the text.

A filter has its own time limit and a stage has ``STAGE_BUDGET_S`` in all;
filters left when the budget is spent are skipped. A canceled dictation
stops waiting on its filters at once. A reply whose text can't be encoded
(a lone UTF-16 surrogate escaped in the JSON) is a bad reply. Dictated text
is never logged. Contract: docs/design/automation/design.md.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import httpx
    from services.plugins.runtime import Handler

logger = logging.getLogger(__name__)

LEASE_TTL_S = 60.0
#: Live leases at most.
MAX_LEASES = 10
#: All the filters of one stage, together.
STAGE_BUDGET_S = 3.0
#: A filter isn't started with less time than this left.
MIN_SLICE_S = 0.05
#: Job modes filters apply to (never Command Mode, transforms or files).
MODES: tuple[str, ...] = ("dictation", "action")
#: Hosts a leased filter may listen on.
LOOPBACK_HOSTS: tuple[str, ...] = ("127.0.0.1", "::1", "localhost")
#: Most of a reply that is read.
MAX_REPLY_BYTES = 1024 * 1024
REQUEST_VERSION = 1


@dataclass(frozen=True)
class FilterOutcome:
    text: str
    canceled: bool = False
    changed: bool = False
    #: A plugin or filter leased over the live API changed the words.
    program_changed: bool = False


@dataclass(frozen=True)
class Lease:
    id: str
    url: str
    stage: str
    timeout_ms: int
    modes: tuple[str, ...]
    #: Wall-clock time (``time.time()``) it lapses unless renewed.
    expires_at: float


# -- leases -----------------------------------------------------------------------

_lease_lock = threading.Lock()
_leases: dict[str, Lease] = {}
#: ``time.monotonic()`` each lease lapses at; immune to clock changes.
_lease_deadlines: dict[str, float] = {}


def _purge_expired() -> None:
    # Caller holds _lease_lock.
    now = time.monotonic()
    for lease_id in [i for i, at in _lease_deadlines.items() if at <= now]:
        del _lease_deadlines[lease_id]
        del _leases[lease_id]


def _lease_timeout(timeout_ms: Any) -> int:
    from services.automation.models import FILTER_TIMEOUT_MAX_MS, FILTER_TIMEOUT_MIN_MS

    if isinstance(timeout_ms, float) and timeout_ms.is_integer():
        timeout_ms = int(timeout_ms)
    if (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
            or not FILTER_TIMEOUT_MIN_MS <= timeout_ms <= FILTER_TIMEOUT_MAX_MS):
        raise ValueError(
            f"Use a timeout_ms from {FILTER_TIMEOUT_MIN_MS} to {FILTER_TIMEOUT_MAX_MS}."
        )
    return timeout_ms


def _lease_modes(modes: Any) -> tuple[str, ...]:
    if isinstance(modes, (str, bytes)) or not isinstance(modes, Sequence):
        raise ValueError("Give modes as a list: dictation, action or both.")
    cleaned = tuple(dict.fromkeys(modes))
    if not cleaned or any(m not in MODES for m in cleaned):
        raise ValueError("Give modes as a list: dictation, action or both.")
    return cleaned


def register_lease(url: str, stage: str, *, timeout_ms: int = 1500,
                   modes: Sequence[str] = MODES) -> Lease:
    """Lease a filter on this computer for ``LEASE_TTL_S`` seconds; thread-safe.

    Raises:
        ValueError: user-facing copy, when the URL is not http(s) on
            127.0.0.1, ::1 or localhost, the stage, modes or timeout is not
            valid, or ``MAX_LEASES`` are already live.
    """
    from services.automation.models import STAGES, validate_url

    url = url.strip() if isinstance(url, str) else ""
    validate_url(url)
    host = (urlsplit(url).hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            "A filter added over the API must listen on this computer "
            "(127.0.0.1, ::1 or localhost)."
        )
    if stage not in STAGES:
        raise ValueError(f"Use the stage {' or '.join(STAGES)}.")
    timeout = _lease_timeout(timeout_ms)
    cleaned_modes = _lease_modes(modes)
    with _lease_lock:
        _purge_expired()
        if len(_leases) >= MAX_LEASES:
            raise ValueError(
                f"{MAX_LEASES} filters are already registered. Remove one first."
            )
        lease = Lease("flt_" + secrets.token_hex(8), url, stage, timeout, cleaned_modes,
                      time.time() + LEASE_TTL_S)
        _leases[lease.id] = lease
        _lease_deadlines[lease.id] = time.monotonic() + LEASE_TTL_S
    # Ready before the next dictation, without slowing this API call.
    _warm_in_background(True)
    return lease


def renew_lease(lease_id: str) -> Lease:
    """Extend a live lease by ``LEASE_TTL_S`` from now.

    Raises:
        KeyError: it expired, was dropped, or never existed.
    """
    with _lease_lock:
        _purge_expired()
        lease = _leases.get(lease_id)
        if lease is None:
            raise KeyError(lease_id)
        renewed = Lease(lease.id, lease.url, lease.stage, lease.timeout_ms, lease.modes,
                        time.time() + LEASE_TTL_S)
        _leases[lease_id] = renewed
        _lease_deadlines[lease_id] = time.monotonic() + LEASE_TTL_S
    return renewed


def drop_lease(lease_id: str) -> bool:
    """Forget a lease; False when it was not live."""
    with _lease_lock:
        _purge_expired()
        _lease_deadlines.pop(lease_id, None)
        return _leases.pop(lease_id, None) is not None


def drop_all_leases() -> int:
    """Forget every lease (the live API stopped); returns how many were live."""
    with _lease_lock:
        _purge_expired()
        count = len(_leases)
        _leases.clear()
        _lease_deadlines.clear()
    return count


def leases() -> list[Lease]:
    """Live leases, oldest registration first."""
    with _lease_lock:
        _purge_expired()
        return list(_leases.values())


# -- running filters --------------------------------------------------------------

@dataclass(frozen=True)
class _Step:
    id: str
    name: str
    kind: str
    url: str
    argv: tuple[str, ...]
    timeout_s: float
    #: Leased over the live API by a program, rather than saved by the user.
    leased: bool = False
    plugin: Optional[Handler] = None


@dataclass(frozen=True)
class _Verdict:
    """What one filter said: keep, replace (with ``text``), cancel, or failed."""

    kind: str
    text: str = ""
    reason: str = ""


_KEEP, _REPLACE, _CANCEL, _FAILED = "keep", "replace", "cancel", "failed"


def _interpret(raw: bytes) -> _Verdict:
    if not raw.strip():
        return _Verdict(_KEEP)
    try:
        reply = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _Verdict(_FAILED, reason="The reply wasn't JSON")
    if not isinstance(reply, dict):
        return _Verdict(_FAILED, reason="The reply wasn't a JSON object")
    cancel = reply.get("cancel", False)
    if not isinstance(cancel, bool):
        return _Verdict(_FAILED, reason='"cancel" wasn\'t true or false')
    if cancel:
        return _Verdict(_CANCEL)
    if "text" not in reply:
        return _Verdict(_KEEP)
    text = reply["text"]
    if not isinstance(text, str):
        return _Verdict(_FAILED, reason='"text" wasn\'t a string')
    try:
        # JSON may escape half of a surrogate pair ("\ud83d"); such text
        # can't be pasted, saved or published.
        text.encode("utf-8")
    except UnicodeEncodeError:
        return _Verdict(_FAILED, reason='"text" wasn\'t valid Unicode')
    return _Verdict(_REPLACE, text=text)


_clients_lock = threading.Lock()
_clients: dict[bool, Any] = {}


def _client(private: bool) -> httpx.Client:
    """A shared client per kind of address, kept for the app's lifetime.

    The first one imports httpx and builds a TLS context (a few hundred ms),
    so ``apply`` makes it before any filter's time starts.
    """
    from services.automation.webhooks import _new_client

    with _clients_lock:
        if private not in _clients:
            _clients[private] = _new_client(private)
        return _clients[private]


def _warm_in_background(private: bool) -> None:
    with _clients_lock:
        if private in _clients:
            return
    threading.Thread(target=_client, args=(private,), name="text-filter-warm",
                     daemon=True).start()


def _post(url: str, body: bytes, timeout_s: float) -> _Verdict:
    from services.automation.models import url_is_private
    from services.automation.webhooks import CONTENT_TYPE, _exchange

    result = _exchange(
        _client(url_is_private(url)), url, body, {"Content-Type": CONTENT_TYPE},
        timeout_s=timeout_s, read_limit=MAX_REPLY_BYTES,
        deadline=time.monotonic() + timeout_s,
    )
    if not result.ok:
        return _Verdict(_FAILED, reason=result.error)
    if result.status == 204:
        return _Verdict(_KEEP)
    return _interpret(result.body)


#: How often a wait on a filter looks at whether the dictation was canceled.
_CANCEL_POLL_S = 0.02
#: What a wait returns when the dictation was canceled.
_CANCELED = _Verdict("canceled")


def _await(work: Callable[[], _Verdict], timeout_s: Optional[float],
           cancel: Optional[threading.Event], failed_copy: str) -> _Verdict:
    """``work()`` on a helper thread, waited on until it answers, ``timeout_s``
    passes, or ``cancel`` is set (``_CANCELED``); never raises.

    An abandoned ``work`` finishes on its own: a request ends at its own
    timeout and a program is stopped at its time limit.
    """
    done = threading.Event()
    answer: list[_Verdict] = []

    def run() -> None:
        try:
            answer.append(work())
        except Exception as exc:
            answer.append(_Verdict(_FAILED, reason=f"{failed_copy} ({type(exc).__name__})"))
        finally:
            done.set()

    threading.Thread(target=run, name="text-filter", daemon=True).start()
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while True:
        # A cancel wins over an answer that arrived with it: a program filter
        # sees the same cancel and answers that it was stopped.
        if cancel is not None and cancel.is_set():
            return _CANCELED
        if done.is_set():
            return answer[0]
        wait = None if deadline is None else deadline - time.monotonic()
        if wait is not None and wait <= 0:
            from services.automation.webhooks import no_answer_copy

            return _Verdict(_FAILED, reason=no_answer_copy(timeout_s))
        if cancel is not None:
            wait = _CANCEL_POLL_S if wait is None else min(wait, _CANCEL_POLL_S)
        done.wait(wait)


def _run_http(url: str, body: bytes, timeout_s: float,
              cancel: Optional[threading.Event]) -> _Verdict:
    """POST, waiting no longer than ``timeout_s`` or until ``cancel``."""
    return _await(lambda: _post(url, body, timeout_s), timeout_s, cancel,
                  "The request failed")


def _program_verdict(argv: Sequence[str], body: bytes, timeout_s: float,
                     cancel: Optional[threading.Event] = None) -> _Verdict:
    from services.automation.programs import run_once

    code, stdout, error = run_once(argv, body + b"\n", timeout_s=timeout_s, cancel=cancel)
    if error:
        return _Verdict(_FAILED, reason=error)
    if code != 0:
        return _Verdict(_FAILED, reason=f"Exited with code {code}")
    return _interpret(stdout)


def _run_program(argv: Sequence[str], body: bytes, timeout_s: float,
                 cancel: Optional[threading.Event]) -> _Verdict:
    """Run the program; ``run_once`` stops it, with everything it started, at
    ``timeout_s`` or as soon as ``cancel`` is set."""
    return _await(lambda: _program_verdict(argv, body, timeout_s, cancel), None, cancel,
                  "The filter couldn't run")


def _run_step(step: _Step, body: bytes, timeout_s: float,
              cancel: Optional[threading.Event]) -> _Verdict:
    from services.automation.models import FILTER_HTTP

    if step.kind == FILTER_HTTP:
        return _run_http(step.url, body, timeout_s, cancel)
    return _run_program(step.argv, body, timeout_s, cancel)


def _step_verdict(step: _Step, body: bytes, timeout_s: float,
                  cancel: Optional[threading.Event]) -> _Verdict:
    """``_run_step``, with a step that raised counted as failed."""
    try:
        return _run_step(step, body, timeout_s, cancel)
    except Exception as exc:
        return _Verdict(_FAILED, reason=f"The filter couldn't run ({type(exc).__name__})")


def _plugin_verdict(handler: Handler, request: dict, timeout_s: float,
                    cancel: Optional[threading.Event]) -> _Verdict:
    from services.automation.programs import CANCELED

    # A timed-out worker may still be winding down as the next step starts.
    packet = dict(request)

    def run():
        output, error = handler.invoke(packet, timeout_s, cancel)
        if error == CANCELED:  # Disabled during this dictation.
            return _Verdict(_KEEP)
        if error:
            return _Verdict(_FAILED, reason=error)
        return _interpret(output)

    started = time.monotonic()
    verdict = _await(run, timeout_s, cancel, "Plugin failed")
    if verdict.kind == _FAILED:
        result = verdict.reason
    elif verdict.kind == _CANCEL or (verdict.kind == _REPLACE and not verdict.text.strip()):
        result = "Canceled delivery"
    elif verdict.kind == _REPLACE and verdict.text != packet["text"]:
        result = "Changed text"
    else:
        result = "Canceled" if verdict is _CANCELED else "Kept text"
    handler.record(packet["stage"], started, result, ok=verdict.kind != _FAILED)
    return verdict


def _failed(step: _Step, stage: str, reason: str) -> None:
    from services.automation import catalog, events

    logger.info("Text filter %s at %s kept the text: %s", step.id, stage, reason)
    events.publish(catalog.FILTER_FAILED, catalog.filter_failed(step.id, step.name, stage, reason))


def _skip_out_of_time(steps: list[_Step], stage: str) -> None:
    for skipped in steps:
        reason = f"Skipped: this stage's {STAGE_BUDGET_S:g} s for filters ran out"
        if skipped.plugin:
            skipped.plugin.record(stage, time.monotonic(), reason, ok=False)
        _failed(skipped, stage, reason)


def _programs_apply(job, settings: Mapping) -> bool:
    """Skip plugins and leases for actions that refuse program-supplied words."""
    if job.mode != "action":
        return True
    from services.actions.model import find_action
    from services.actions.runtime import program_words_allowed

    action = find_action(settings, job.action_id)
    return action is None or program_words_allowed(action, settings)


def _steps(stage: str, job, settings: Mapping, *, saved: bool = True,
           leased: bool = True) -> list[_Step]:
    from services.automation.models import FILTER_HTTP, load_filters

    steps = []
    if saved:
        steps = [
            _Step(f.id, f.name, f.kind, f.url, (f.program, *f.args), f.timeout_ms / 1000)
            for f in load_filters(settings) if f.enabled and f.stage == stage
        ]
    if not leased:
        return steps
    from services.automation import permissions
    from services.plugins import runtime

    plugins = runtime.handlers(stage)
    allow_leases = permissions.granted(settings, permissions.TEXT_FILTERS)
    if not (plugins or allow_leases) or not _programs_apply(job, settings):
        return steps
    steps.extend(
        _Step("plugin:" + handler.plugin.id, handler.plugin.name, "plugin", "", (),
              runtime.FILTER_TIMEOUT_S, plugin=handler)
        for handler in plugins
    )
    if allow_leases:
        steps.extend(
            _Step(lease.id, "API filter", FILTER_HTTP, lease.url, (), lease.timeout_ms / 1000,
                  leased=True)
            for lease in leases() if lease.stage == stage and job.mode in lease.modes
        )
    return steps


def wants_word_timestamps(job, settings: Optional[Mapping] = None) -> bool:
    """Whether an enabled before-cleanup filter asks this job for word timings.

    Read before the decode, so it never raises: a problem means no timings.
    """
    if getattr(job, "mode", None) not in MODES:
        return False
    try:
        from services.automation.models import BEFORE_CLEANUP, load_filters

        return any(
            f.enabled and f.stage == BEFORE_CLEANUP and f.word_timestamps
            for f in load_filters(_load_settings() if settings is None else settings)
        )
    except Exception:
        logger.warning("Could not read text filters for word timings", exc_info=True)
        return False


def _context(job, settings: Mapping) -> tuple[Optional[str], Optional[dict]]:
    """The job's language and app, from what is known now (never waits)."""
    try:
        from services.speech import dictation_pipeline
        from services.automation.catalog import app_from_fields

        fields = dictation_pipeline.history_fields(job, None, live=True, settings=settings)
    except Exception:
        logger.warning("Filter context unavailable", exc_info=True)
        return None, None
    return fields.get("language") or None, app_from_fields(fields)


def _timed(segment) -> dict:
    """A segment or word as a filter receives it, without the scores it lacks."""
    return {name: value for name, value in segment._asdict().items() if value is not None}


def _only_whitespace_changed(before: str, after: str) -> bool:
    """True when only whitespace changed, so segment and word timings still match."""
    return "".join(before.split()) == "".join(after.split())


def _filter_request(stage: str, job, settings: Mapping, text: str) -> dict:
    """The JSON request every filter of this stage gets; ``text`` changes per step."""
    language, app = _context(job, settings)
    request = {
        "v": REQUEST_VERSION,
        "stage": stage,
        "job_id": getattr(job, "id", "") or "",
        "mode": job.mode,
        "action_id": getattr(job, "action_id", "") or None,
        "text": text,
        "language": language,
        "app": app,
    }
    from services.automation.models import BEFORE_CLEANUP
    from transcriber.base import TimedTranscript

    if stage == BEFORE_CLEANUP and isinstance(text, TimedTranscript):
        if text.segments:
            request["segments"] = [_timed(segment) for segment in text.segments]
        if text.words:
            request["words"] = [_timed(word) for word in text.words]
    return request


def _prepare_clients(steps: list[_Step]) -> None:
    """Make the HTTP clients the steps need, once per app session; never raises."""
    from services.automation.models import FILTER_HTTP, url_is_private

    try:
        for private in {url_is_private(s.url) for s in steps if s.kind == FILTER_HTTP}:
            _client(private)
    except Exception as exc:
        logger.warning("Could not prepare text filter requests: %s", type(exc).__name__)


def _load_settings() -> Mapping:
    from services import settings

    return settings.settings_manager.load_all_settings() or {}


def apply(stage: str, text: str, job, settings: Optional[Mapping] = None, *,
          cancel: Optional[threading.Event] = None) -> FilterOutcome:
    """Run the filters for ``stage`` on a live dictation or action; worker thread.

    Returns ``FilterOutcome(text)`` at once when none apply: a job of None,
    Command Mode, transforms, no words (silence: never a cancel), no enabled
    saved filter or plugin for the stage and no live lease (leases also need the text
    filters permission). Never raises for a filter's sake: a failing filter
    keeps the text.

    ``canceled`` is True only when a filter answered cancel, or turned the
    words into none. ``program_changed`` is True when a plugin or lease left different
    words than the saved filters did. When ``cancel`` is set (the dictation
    was canceled), the wait on the current filter ends at once, the rest are
    skipped, and ``FilterOutcome(text)`` comes back unchanged, without
    ``filter.failed``. ``StageRun`` runs a stage in two parts instead.
    """
    return StageRun(stage, settings, cancel=cancel)._run(text, job)


class StageRun:
    """One stage's filters for one job, in two parts sharing ``STAGE_BUDGET_S``.

    A dictation Route by voice may send to an action runs the user's
    ``saved`` filters, is routed, then runs plugins and leases in ``leased``.
    They see where the words are going and can't steer them.
    Each part returns what ``apply`` would for its
    filters alone.
    """

    def __init__(self, stage: str, settings: Optional[Mapping] = None, *,
                 cancel: Optional[threading.Event] = None) -> None:
        self.stage = stage
        self.settings = settings
        self.cancel = cancel
        self._budget_s = STAGE_BUDGET_S

    def saved(self, text: str, job) -> FilterOutcome:
        """The user's saved filters; never ``program_changed``."""
        return self._run(text, job, leased=False)

    def leased(self, text: str, job) -> FilterOutcome:
        """Plugins and filters leased over the live API, for ``job`` as it is now."""
        return self._run(text, job, saved=False)

    def _run(self, text: str, job, *, saved: bool = True, leased: bool = True) -> FilterOutcome:
        stage, cancel = self.stage, self.cancel
        mode = getattr(job, "mode", None) if job is not None else None
        if (mode not in MODES or not isinstance(text, str) or not text.strip()
                or (cancel is not None and cancel.is_set())):
            return FilterOutcome(text)
        if self.settings is None:
            self.settings = _load_settings()
        settings = self.settings
        steps = _steps(stage, job, settings, saved=saved, leased=leased)
        if not steps:
            return FilterOutcome(text)
        _prepare_clients(steps)
        deadline = time.monotonic() + self._budget_s
        try:
            return self._run_steps(steps, text, job, settings, deadline)
        finally:
            # What a later part of this stage has left.
            self._budget_s = max(0.0, deadline - time.monotonic())

    def _run_steps(self, steps: list[_Step], text: str, job, settings: Mapping,
                   deadline: float) -> FilterOutcome:
        stage, cancel = self.stage, self.cancel
        request = _filter_request(stage, job, settings, text)
        # Saved filters run before leases: what they leave is still the user's.
        current = users_text = text
        for index, step in enumerate(steps):
            if cancel is not None and cancel.is_set():
                return FilterOutcome(text)
            remaining = deadline - time.monotonic()
            if remaining < MIN_SLICE_S:
                _skip_out_of_time(steps[index:], stage)
                break
            request["text"] = current
            timeout = min(step.timeout_s, remaining)
            if step.plugin:
                verdict = _plugin_verdict(step.plugin, request, timeout, cancel)
            else:
                body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                verdict = _step_verdict(step, body, timeout, cancel)
            if verdict is _CANCELED:
                return FilterOutcome(text)
            if verdict.kind == _FAILED:
                _failed(step, stage, verdict.reason)
            elif verdict.kind == _CANCEL or (verdict.kind == _REPLACE and not verdict.text.strip()):
                return FilterOutcome(current, canceled=True, changed=current != text,
                                     program_changed=current != users_text)
            elif verdict.kind == _REPLACE and verdict.text != current:
                from transcriber.base import TimedTranscript

                if _only_whitespace_changed(current, verdict.text):
                    # Paragraph breaks and other whitespace edits leave the
                    # decoded words untouched, so later filters and plugins can
                    # still inspect timings and Whisper scores.
                    if isinstance(current, TimedTranscript):
                        current = TimedTranscript(verdict.text, current.segments, current.words)
                    else:
                        current = verdict.text
                else:
                    # A word edit invalidates the original timings.
                    request.pop("segments", None)
                    request.pop("words", None)
                    current = verdict.text
                if not step.leased and not step.plugin:
                    users_text = current
        if cancel is not None and cancel.is_set():
            return FilterOutcome(text)
        return FilterOutcome(current, changed=current != text,
                             program_changed=current != users_text)
