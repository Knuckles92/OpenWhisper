"""Shared TypeSafe (System One) client for fast typed judgments.

TypeSafe is a remote decision service, not a text generator. A caller sends
explicit ``state`` plus one or more narrow ``questions`` and receives typed
answers: a Noul probability of yes, a Choice with a probability distribution
and a confidence, or a Score over ordered levels. This module owns the
credential, the pinned model, HTTP transport, response validation and the
failure policy, so that every feature built on it degrades to "no judgment"
instead of raising into capture, scheduler or UI code.

Every caller must be gated by the ``typesafe_enabled`` setting and, inside a
meeting, by that meeting's AI insights consent unless the judge runs on this
computer (:attr:`JudgeRoute.is_local`). Nothing in this module reads settings
implicitly except the ``*_from_settings`` helpers and :func:`key_present`.

The same pinned Jev model is reachable two ways (:class:`JudgeRoute`): directly
at TypeSafe with a TypeSafe key, or through OpenRouter's System One API with
the OpenRouter key the text features already use. OpenRouter implements
TypeSafe's request and response shapes, so only the endpoint, key, model id
and an attribution header differ. A third route uses OpenAI's Decisions API
(``gpt-6-luna`` at ``api.openai.com/v1/decisions``; :mod:`services.openai_decisions`)
with ``OPENAI_API_KEY``. A fourth route asks the same questions of one of the
user's own text models instead (:mod:`services.text_judge`), which can keep
every judgment on this computer.

Measured on September 18, 2026 against AMI human labels: median request
latency 0.14 to 0.17 s, p95 under 0.3 s, roughly 1,300 input tokens per
judgment at $0.042 per million (output tokens are free).
"""
from __future__ import annotations

import http.client
import json
import logging
import select
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from services.storage.credentials import resolve_credential
from services.system.http_tls import verified_context
from services.settings import (
    TypeSafeProvider,
    TypeSafeTextModel,
    resolve_meeting_llm_model,
    resolve_meeting_llm_profile,
    resolve_transcript_cleanup_model,
    resolve_transcript_cleanup_provider,
    resolve_typesafe_enabled,
    resolve_typesafe_provider,
    resolve_typesafe_text_model,
    settings_manager,
)
from services.ai.text_llm import (
    AUTH_FREE_API_KEY,
    OPENAI_PROFILE_ID,
    OPENROUTER_PROFILE_ID,
    TextLLMProfile,
    builtin_profile,
    get_profile,
    provider_headers,
)

logger = logging.getLogger(__name__)

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
#: Pinned rather than ``jev-latest``: thresholds below were measured on it.
MODEL = "jev-1.13.0"
#: OpenRouter's id for the same 1.13 release. Its versions have no patch
#: digit; responses name the dated snapshot (``typesafe/jev-1.13-20260917``).
#: Prefixing ``MODEL`` would ask for ``typesafe/jev-1.13.0``, which it lacks.
OPENROUTER_MODEL = "typesafe/jev-1.13"
CREDENTIAL_ENV = "TYPESAFE_API_KEY"
#: Where a profile without a base URL (OpenAI's) sends requests.
_OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENAI_DECISIONS_ENDPOINT = _OPENAI_BASE_URL + "/decisions"
#: The model served by OpenAI's Decisions API.
OPENAI_DECISIONS_MODEL = "gpt-6-luna"

#: Long enough for the p95 plus a slow network, short enough that a stalled
#: judgment cannot hold a worker thread for a noticeable stretch.
DEFAULT_TIMEOUT_S = 4.0
#: A text model writes its answer token by token: a minute of transcript
#: with a dozen questions takes seconds on a small local model, not Jev's
#: 0.2 s. Kept under a minute so live highlights, asked once per completed
#: minute, can never fall behind the meeting.
TEXT_MODEL_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class JudgeRoute:
    """One way to reach a judge: endpoint, key, and model id there."""

    id: str
    name: str
    endpoint: str
    model: str
    #: Empty when the endpoint takes no key (a local server).
    credential_env: str
    #: Sent with every request on top of auth and content headers.
    headers: Mapping[str, str] = field(default_factory=dict)
    #: Budget for one judgment unless the caller allows less.
    timeout_s: float = DEFAULT_TIMEOUT_S
    #: The text model profile that answers on the text-model route; None for decision APIs.
    profile: Optional[TextLLMProfile] = None

    @property
    def is_local(self) -> bool:
        """True when judgments are answered on this computer and never leave it."""
        return self.profile is not None and self.profile.is_local

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.endpoint).hostname or self.endpoint

    @property
    def key_label(self) -> str:
        return f"{self.name} API key"

    @property
    def key_phrase(self) -> str:
        """``key_label`` with its article, for "Add …" copy."""
        article = "an" if self.name[:1].lower() in "aeiou" else "a"
        return f"{article} {self.key_label}"


TYPESAFE_ROUTE = JudgeRoute(
    id=TypeSafeProvider.TYPESAFE,
    name="TypeSafe",
    endpoint=ENDPOINT,
    model=MODEL,
    credential_env=CREDENTIAL_ENV,
)


def _openrouter_route() -> JudgeRoute:
    # Built from the OpenRouter text profile so the base URL, key variable and
    # attribution header cannot drift from the ones cleanup and AI insights use.
    profile = builtin_profile(OPENROUTER_PROFILE_ID)
    return JudgeRoute(
        id=TypeSafeProvider.OPENROUTER,
        name="OpenRouter",
        endpoint=profile.base_url.rstrip("/") + "/systemone",
        model=OPENROUTER_MODEL,
        credential_env=profile.api_key_env,
        headers=provider_headers(profile) or {},
    )


def _openai_decisions_route() -> JudgeRoute:
    # Built from the OpenAI text profile so the key variable cannot drift from
    # the one OpenAI transcription, cleanup and AI insights already use.
    profile = builtin_profile(OPENAI_PROFILE_ID)
    return JudgeRoute(
        id=TypeSafeProvider.OPENAI,
        name="OpenAI",
        endpoint=OPENAI_DECISIONS_ENDPOINT,
        model=OPENAI_DECISIONS_MODEL,
        credential_env=profile.api_key_env,
    )


OPENROUTER_ROUTE = _openrouter_route()
OPENAI_ROUTE = _openai_decisions_route()
REMOTE_HOST_ROUTE = JudgeRoute(
    id=TypeSafeProvider.REMOTE_HOST,
    name="Paired host",
    endpoint="remote_host://fast_judge",
    model="remote_host",
    credential_env="",
    timeout_s=TEXT_MODEL_TIMEOUT_S,
)
#: Fixed hosted decision routes; the text-model and remote-host routes depend on Settings.
ROUTES: Dict[str, JudgeRoute] = {
    route.id: route for route in (TYPESAFE_ROUTE, OPENROUTER_ROUTE, OPENAI_ROUTE)
}

#: Bound on the JSON body so a runaway caller cannot exceed the documented
#: 32k-token state budget or ship a whole transcript by accident.
MAX_STATE_CHARS = 24_000
#: Space warnings out so a dead network does not flood the log.
_WARN_SPACING_S = 60.0

#: A transport takes the JSON payload and returns ``(status, body_text)``.
Transport = Callable[[Dict[str, Any], float], Tuple[int, str]]


class TypeSafeError(RuntimeError):
    """Malformed request or response; never carries the API key."""


@dataclass(frozen=True)
class ChoiceAnswer:
    """One Choice answer: the selected option and how concentrated the distribution is."""

    choice: str
    confidence: float
    probabilities: Mapping[str, float] = field(default_factory=dict)


@dataclass
class JudgeUsage:
    requests: int = 0
    failures: int = 0
    input_tokens: int = 0
    last_latency_s: float = 0.0


#: Idle connections kept per origin; meeting mode judges from a few threads.
_POOL_MAX_IDLE = 4
#: How long an idle connection stays eligible for reuse. The server held an
#: idle connection open for over 7 minutes (September 22, 2026), so the risk
#: is a NAT or firewall silently forgetting it: the next judgment would stall
#: until its timeout and then come back as no judgment at all.
#: Browsers keep idle connections for about two to five minutes.
_POOL_IDLE_S = 115.0


def _reused_wait_s(timeout_s: float) -> float:
    """How long a reused connection may stay silent before it is given up.

    A connection a NAT or firewall silently forgot still accepts the request
    and then never answers. Judgments take 0.14-0.17 s median and under 0.3 s
    at p95, so a reused connection gets half the budget (at least a second)
    and the judgment goes out again on a fresh connection with what is left,
    instead of the whole wait ending in no judgment at all.
    """
    return min(timeout_s, max(1.0, timeout_s / 2))


#: A fresh connection's TCP and TLS handshake alone takes about 100 ms here,
#: so a resend with less budget than this could not be answered in time.
_FRESH_ATTEMPT_MIN_S = 0.1

_Origin = Tuple[str, str, int]


def _still_open(conn: http.client.HTTPConnection) -> bool:
    """True when the peer has not closed an idle keep-alive connection.

    Between requests the server has nothing to send, so a readable socket
    means EOF or a reset, never an answer.
    """
    sock = conn.sock
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not readable


class _KeepAlivePool:
    """Idle HTTP/1.1 connections per origin, shared by every judge in the process.

    urllib sends ``Connection: close``, so every judgment paid a fresh TCP and
    TLS handshake: 207 ms median against 112 ms over a reused connection (ten
    sequential judgments, September 22, 2026). Several callers build
    short-lived judges, so the pool lives at module level rather than on a
    judge. A connection serves one request at a time; the lock guards the
    idle lists, never a round trip.
    """

    def __init__(self, *, max_idle: int = _POOL_MAX_IDLE, idle_s: float = _POOL_IDLE_S,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._max_idle = max_idle
        self._idle_s = idle_s
        self._monotonic = monotonic
        self._idle: Dict[_Origin, List[Tuple[http.client.HTTPConnection, float]]] = {}
        self._lock = threading.Lock()

    def acquire(self, origin: _Origin, timeout_s: float) -> Tuple[http.client.HTTPConnection, bool]:
        """Return ``(connection, reused)``, preferring the most recent live idle one."""
        while True:
            with self._lock:
                idle = self._idle.get(origin)
                if not idle:
                    break
                conn, released = idle.pop()
            if self._monotonic() - released < self._idle_s and _still_open(conn):
                conn.timeout = timeout_s
                conn.sock.settimeout(timeout_s)
                return conn, True
            conn.close()
        scheme, host, port = origin
        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout_s, context=verified_context()), False
        return http.client.HTTPConnection(host, port, timeout=timeout_s), False

    def release(self, origin: _Origin, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            idle = self._idle.setdefault(origin, [])
            if len(idle) < self._max_idle:
                idle.append((conn, self._monotonic()))
                return
        conn.close()

    def discard(self, origin: _Origin) -> None:
        """Close every idle connection to ``origin``, e.g. after the server restarted."""
        with self._lock:
            idle = self._idle.pop(origin, [])
        for conn, _ in idle:
            conn.close()


_POOL = _KeepAlivePool()


def _proxied(parts: urllib.parse.SplitResult) -> bool:
    """True when the system routes this URL through a proxy.

    Checked per request, as urllib did, so a proxy change applies to the next
    judgment; the check costs about 45 us.
    """
    try:
        return (bool(urllib.request.getproxies().get(parts.scheme))
                and not urllib.request.proxy_bypass(parts.hostname or ""))
    except Exception:
        return True


def _urlopen_post(endpoint: str, body: bytes, headers: Dict[str, str],
                  timeout_s: float) -> Tuple[int, str]:
    """One-shot request through urllib, which knows how to tunnel through a proxy."""
    request = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(
            request, timeout=timeout_s, context=verified_context(),
        ) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        # The body may echo the request; keep only the status.
        return exc.code, ""


def _http_post(payload: Dict[str, Any], timeout_s: float, *, api_key: str,
               endpoint: str, extra_headers: Optional[Mapping[str, str]] = None,
               ) -> Tuple[int, str]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        **(extra_headers or {}),
        "Authorization": "Bearer " + api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "OpenWhisper",
    }
    parts = urllib.parse.urlsplit(endpoint)
    if parts.scheme not in ("http", "https") or not parts.hostname or _proxied(parts):
        return _urlopen_post(endpoint, body, headers, timeout_s)
    origin = (parts.scheme, parts.hostname,
              parts.port or (443 if parts.scheme == "https" else 80))
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    deadline = time.monotonic() + timeout_s
    budget = timeout_s
    retried = False
    while True:
        conn, reused = _POOL.acquire(origin, budget)
        if reused:
            conn.timeout = _reused_wait_s(budget)
            conn.sock.settimeout(conn.timeout)
        try:
            conn.request("POST", target, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
        except (ConnectionError, ssl.SSLEOFError, TimeoutError):
            conn.close()
            if not reused or retried:
                raise
            # The server dropped an idle connection as this request went out,
            # or a NAT forgot it and it went silent, so nothing was answered.
            # A judgment has no side effects: send it once more on a fresh
            # connection within the remaining budget, and drop idle siblings
            # that probably died with it.
            _POOL.discard(origin)
            budget = deadline - time.monotonic()
            if budget < _FRESH_ATTEMPT_MIN_S:
                raise
            retried = True
            continue
        except BaseException:
            conn.close()
            raise
        if response.will_close:
            conn.close()
        else:
            _POOL.release(origin, conn)
        if not 200 <= response.status < 300:
            # The body may echo the request; keep only the status.
            return response.status, ""
        return response.status, data.decode("utf-8", "replace")


def validate_answers(body: Any, questions: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Check that the response answers exactly the asked questions with the right types."""
    if not isinstance(body, Mapping) or not isinstance(body.get("answers"), Mapping):
        raise TypeSafeError("response has no answers")
    answers = body["answers"]
    if set(answers) != set(questions):
        raise TypeSafeError("response question ids do not match the request")
    checked: Dict[str, Dict[str, Any]] = {}
    for name, question in questions.items():
        answer = answers[name]
        kind = question.get("type")
        if not isinstance(answer, Mapping) or answer.get("type") != kind:
            raise TypeSafeError(f"answer type mismatch on {name}")
        if kind == "noul":
            checked[name] = _checked_noul(name, answer)
        elif kind == "choice":
            checked[name] = _checked_choice(name, question, answer)
        elif kind == "score":
            checked[name] = _checked_score(name, question, answer)
        else:
            raise TypeSafeError(f"unsupported question type on {name}")
    return checked


def _is_unit_interval(value: Any) -> bool:
    return isinstance(value, (int, float)) and 0.0 <= float(value) <= 1.0


def _checked_noul(name: str, answer: Mapping[str, Any]) -> Dict[str, Any]:
    value = answer.get("noul")
    if isinstance(value, bool) or not _is_unit_interval(value):
        raise TypeSafeError(f"invalid probability on {name}")
    return {"type": "noul", "noul": float(value)}


def _checked_choice(name: str, question: Mapping[str, Any], answer: Mapping[str, Any]) -> Dict[str, Any]:
    choice = answer.get("choice")
    if choice not in question.get("criteria", {}):
        raise TypeSafeError(f"unknown choice on {name}")
    confidence = answer.get("confidence", 0.0)
    if not _is_unit_interval(confidence):
        raise TypeSafeError(f"invalid confidence on {name}")
    probabilities = answer.get("probabilities") or {}
    if not isinstance(probabilities, Mapping):
        raise TypeSafeError(f"invalid probabilities on {name}")
    return {
        "type": "choice", "choice": str(choice), "confidence": float(confidence),
        "probabilities": {str(k): float(v) for k, v in probabilities.items()
                          if isinstance(v, (int, float))},
    }


def _checked_score(name: str, question: Mapping[str, Any], answer: Mapping[str, Any]) -> Dict[str, Any]:
    score = answer.get("score")
    top = max(0, len(question.get("criteria") or []) - 1)
    if not isinstance(score, (int, float)) or not 0.0 <= float(score) <= top:
        raise TypeSafeError(f"invalid score on {name}")
    confidence = answer.get("confidence", 0.0)
    return {
        "type": "score", "score": float(score),
        "confidence": float(confidence) if isinstance(confidence, (int, float)) else 0.0,
    }


class _Primitives:
    """The convenience questions, built on whatever ``ask`` the class provides."""

    def ask(self, state: Any, questions: Mapping[str, Mapping[str, Any]],
            timeout_s: Optional[float] = None) -> Optional[Dict[str, Dict[str, Any]]]:
        raise NotImplementedError

    def noul(self, state: Any, instructions: Any,
             criteria: Optional[Mapping[str, str]] = None, *,
             timeout_s: Optional[float] = None) -> Optional[float]:
        """Probability that the yes/no ``instructions`` hold for ``state``."""
        question: Dict[str, Any] = {"type": "noul", "instructions": instructions}
        if criteria:
            question["criteria"] = dict(criteria)
        answers = self.ask(state, {"q": question}, timeout_s=timeout_s)
        return None if answers is None else answers["q"]["noul"]

    def choice(self, state: Any, instructions: Any,
               criteria: Mapping[str, str]) -> Optional[ChoiceAnswer]:
        """Select one option of ``criteria`` for ``state``."""
        answers = self.ask(state, {"q": {"type": "choice", "instructions": instructions,
                                         "criteria": dict(criteria)}})
        if answers is None:
            return None
        answer = answers["q"]
        return ChoiceAnswer(answer["choice"], answer["confidence"], answer["probabilities"])


#: Anything callers can ask: a concrete judge or a :class:`FollowingJudge`.
Judge = _Primitives


class _RouteJudge(_Primitives):
    """What every concrete judge shares: its route, budget, usage and sparse warnings.

    ``ask`` takes an optional ``timeout_s`` that can only shorten the judge's
    own budget: callers pass what their situation allows (a dictation waiting
    to paste, a final pass running out of time), never more than the route
    is given.
    """

    def __init__(self, route: JudgeRoute, model: Optional[str],
                 timeout_s: Optional[float],
                 monotonic: Optional[Callable[[], float]]) -> None:
        self.route = route
        self.model = model or route.model
        self.timeout_s = float(route.timeout_s if timeout_s is None else timeout_s)
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._last_warn_mono = -_WARN_SPACING_S
        self.usage = JudgeUsage()

    @property
    def is_local(self) -> bool:
        return self.route.is_local

    def _budget(self, timeout_s: Optional[float]) -> float:
        return self.timeout_s if timeout_s is None else min(float(timeout_s), self.timeout_s)

    def _record(self, started: float, *, ok: bool, tokens: int = 0) -> None:
        with self._lock:
            self.usage.requests += 1
            if not ok:
                self.usage.failures += 1
            self.usage.input_tokens += tokens
            self.usage.last_latency_s = self._monotonic() - started

    def _warn(self, message: str, *args: Any) -> None:
        now = self._monotonic()
        with self._lock:
            if now - self._last_warn_mono < _WARN_SPACING_S:
                logger.debug(message, *args)
                return
            self._last_warn_mono = now
        logger.warning(message, *args)


class TypeSafeJudge(_RouteJudge):
    """Ask narrow typed questions; every failure returns ``None`` and is logged sparsely.

    Instances are safe to share between threads: each call is one blocking
    HTTP round trip with its own timeout on a connection no other thread is
    using, and usage counters are locked.
    """

    def __init__(self, api_key: str, *, route: JudgeRoute = TYPESAFE_ROUTE,
                 model: Optional[str] = None,
                 timeout_s: Optional[float] = None,
                 endpoint: Optional[str] = None,
                 transport: Optional[Transport] = None,
                 monotonic: Optional[Callable[[], float]] = None) -> None:
        if not api_key:
            raise ValueError(f"{route.key_label} is required")
        super().__init__(route, model, timeout_s, monotonic)
        self._api_key = api_key
        self.endpoint = endpoint or route.endpoint
        self._transport = transport
        self._label = "TypeSafe" if route is TYPESAFE_ROUTE else f"TypeSafe via {route.name}"

    # -- public API ---------------------------------------------------------

    def ask(self, state: Any, questions: Mapping[str, Mapping[str, Any]],
            timeout_s: Optional[float] = None) -> Optional[Dict[str, Dict[str, Any]]]:
        """Return validated answers keyed by question id, or ``None`` on any failure."""
        if not questions:
            return None
        timeout_s = self._budget(timeout_s)
        payload = {"model": self.model, "state": state, "questions": dict(questions)}
        try:
            encoded = json.dumps(payload)
        except (TypeError, ValueError):
            self._warn("%s state is not JSON-serializable; skipping judgment", self._label)
            return None
        if len(encoded) > MAX_STATE_CHARS:
            self._warn("%s request of %d chars exceeds the %d bound; skipping",
                       self._label, len(encoded), MAX_STATE_CHARS)
            return None
        started = self._monotonic()
        try:
            if self._transport is not None:
                status, text = self._transport(payload, timeout_s)
            else:
                status, text = _http_post(payload, timeout_s,
                                          api_key=self._api_key, endpoint=self.endpoint,
                                          extra_headers=self.route.headers)
        except Exception as exc:  # network, timeout, TLS
            self._record(started, ok=False)
            self._warn("%s request failed: %s", self._label, type(exc).__name__)
            return None
        if status != 200:
            self._record(started, ok=False)
            self._warn("%s returned HTTP %s", self._label, status)
            return None
        try:
            body = json.loads(text)
            answers = validate_answers(body, questions)
        except (ValueError, TypeSafeError) as exc:
            self._record(started, ok=False)
            self._warn("%s response rejected: %s", self._label, exc)
            return None
        usage = body.get("usage") if isinstance(body, Mapping) else None
        tokens = usage.get("input_tokens", 0) if isinstance(usage, Mapping) else 0
        self._record(started, ok=True, tokens=tokens if isinstance(tokens, int) else 0)
        return answers

    def same_connection(self, other: Any) -> bool:
        """True when ``other`` would send to the same place with the same key."""
        return (isinstance(other, TypeSafeJudge)
                and (self.endpoint, self.model, self._api_key)
                == (other.endpoint, other.model, other._api_key))


class RemoteFastJudge(_RouteJudge):
    """Delegate fast typed judgments to the paired OpenWhisper host."""

    def __init__(
        self,
        *,
        route: JudgeRoute = REMOTE_HOST_ROUTE,
        model: Optional[str] = None,
        timeout_s: Optional[float] = None,
        monotonic: Optional[Callable[[], float]] = None,
        pool: Any = None,
    ) -> None:
        super().__init__(route, model, timeout_s, monotonic)
        self._pool = pool
        self._label = f"Fast judgments on {route.name}"

    def ask(
        self,
        state: Any,
        questions: Mapping[str, Mapping[str, Any]],
        timeout_s: Optional[float] = None,
    ) -> Optional[Dict[str, Dict[str, Any]]]:
        """Return validated answers from the paired host, or ``None`` on failure."""
        if not questions:
            return None
        budget = self._budget(timeout_s)
        try:
            encoded = json.dumps({"state": state, "questions": dict(questions)})
        except (TypeError, ValueError):
            self._warn("%s state is not JSON-serializable; skipping judgment", self._label)
            return None
        if len(encoded) > MAX_STATE_CHARS:
            self._warn("%s request of %d chars exceeds the %d bound; skipping",
                       self._label, len(encoded), MAX_STATE_CHARS)
            return None
        started = self._monotonic()
        try:
            from services.remote_asr.ai_client import remote_fast_judge

            reply = remote_fast_judge(state, questions, timeout_s=budget, pool=self._pool)
            answers = validate_answers({"answers": reply.get("answers")}, questions)
        except Exception as exc:
            self._record(started, ok=False)
            self._warn("%s request failed: %s", self._label, type(exc).__name__)
            return None
        self._record(started, ok=True)
        return answers

    def same_connection(self, other: Any) -> bool:
        return (
            isinstance(other, RemoteFastJudge)
            and (self.route.endpoint, self._pool) == (other.route.endpoint, other._pool)
        )


class FollowingJudge(_Primitives):
    """Ask through whichever judge ``provider`` returns at the moment of asking.

    Meeting workers live as long as the meeting. A worker holding one fixed
    client would keep sending excerpts over the route chosen when it started,
    even after Fast judgments were switched to another route; this looks the
    route up per question instead.
    """

    def __init__(self, provider: Callable[[], Optional[_RouteJudge]]) -> None:
        self._provider = provider

    @property
    def model(self) -> str:
        """The model that answers the next question, "" when none would."""
        judge = self._provider()
        return judge.model if judge is not None else ""

    def ask(self, state: Any, questions: Mapping[str, Mapping[str, Any]],
            timeout_s: Optional[float] = None) -> Optional[Dict[str, Dict[str, Any]]]:
        judge = self._provider()
        if judge is None:
            return None
        if timeout_s is None:
            return judge.ask(state, questions)
        return judge.ask(state, questions, timeout_s=timeout_s)


def text_model_route(settings: Optional[Dict[str, Any]] = None) -> JudgeRoute:
    """The text-model route over the model Settings → Fast judgments names.

    That is the AI insights model unless AI cleanup's was chosen, so the
    profile, base URL, key and model are the ones the user already set up on
    the Models page.
    """
    if settings is None:
        settings = settings_manager.load_all_settings()
    if resolve_typesafe_text_model(settings) == TypeSafeTextModel.CLEANUP:
        profile = get_profile(resolve_transcript_cleanup_provider(settings), settings)
        model = resolve_transcript_cleanup_model(settings)
    else:
        profile = resolve_meeting_llm_profile(settings)
        model = resolve_meeting_llm_model(settings)
    # Both resolvers fall back to OpenRouter for an unknown profile id.
    profile = profile or builtin_profile(OPENROUTER_PROFILE_ID)
    return JudgeRoute(
        id=TypeSafeProvider.TEXT_MODEL,
        name=profile.name,
        endpoint=profile.base_url or _OPENAI_BASE_URL,
        model=model,
        credential_env=profile.api_key_env,
        headers=provider_headers(profile) or {},
        timeout_s=TEXT_MODEL_TIMEOUT_S,
        profile=profile,
    )


def remote_host_route(settings: Optional[Dict[str, Any]] = None) -> JudgeRoute:
    """The fast-judgments route pointing at the paired OpenWhisper host."""
    from services.remote_asr import settings as remote_settings

    pairing = remote_settings.load_client_pairing(settings)
    if pairing is None:
        return REMOTE_HOST_ROUTE
    return JudgeRoute(
        id=TypeSafeProvider.REMOTE_HOST,
        name=pairing.host_name or "Paired host",
        endpoint=f"wss://{pairing.address}",
        model="remote_host",
        credential_env="",
        timeout_s=TEXT_MODEL_TIMEOUT_S,
    )


def route_from_settings(settings: Optional[Dict[str, Any]] = None) -> JudgeRoute:
    """The route Settings → Fast judgments names, TypeSafe unless another was chosen."""
    provider = resolve_typesafe_provider(settings)
    if provider == TypeSafeProvider.TEXT_MODEL:
        return text_model_route(settings)
    if provider == TypeSafeProvider.REMOTE_HOST:
        return remote_host_route(settings)
    return ROUTES[provider]


def route_is_local(settings: Optional[Dict[str, Any]] = None) -> bool:
    """True when the chosen route answers on this computer, so no consent to share is needed."""
    return route_from_settings(settings).is_local


def route_key(route: JudgeRoute) -> Optional[str]:
    """The key ``route`` sends, or None when it needs one that cannot be resolved."""
    if not route.credential_env:
        # The OpenAI client insists on some key even for a server without auth.
        return AUTH_FREE_API_KEY
    return resolve_credential(route.credential_env)


def key_present(settings: Optional[Dict[str, Any]] = None, *,
                route: Optional[JudgeRoute] = None) -> bool:
    """True when the chosen route's key resolves from the store, the environment or ``.env``.

    Separate from :func:`is_configured` so the UI can tell "switched off" from
    "switched on but unusable" — the two need different copy and a different
    next step. Pass ``route`` to ask about one route regardless of Settings.
    A route whose endpoint takes no key always has what it needs.
    """
    route = route or route_from_settings(settings)
    if route.id == TypeSafeProvider.REMOTE_HOST:
        from services.remote_asr import settings as remote_settings

        return remote_settings.has_paired_host(settings)
    return bool(route_key(route))


def is_configured(settings: Optional[Dict[str, Any]] = None) -> bool:
    """True when the master switch is on and the chosen route's key can be resolved."""
    return resolve_typesafe_enabled(settings) and key_present(settings)


def build_judge(route: JudgeRoute, api_key: str, **kwargs: Any) -> _RouteJudge:
    """Build the concrete judge for ``route`` using ``api_key``."""
    if route.id == TypeSafeProvider.OPENAI:
        from services.ai.openai_decisions import OpenAIDecisionsJudge

        return OpenAIDecisionsJudge(api_key, route=route, **kwargs)
    if route.profile is None:
        return TypeSafeJudge(api_key, route=route, **kwargs)
    from services.ai.text_judge import TextModelJudge

    return TextModelJudge(api_key, route=route, **kwargs)


def judge_from_settings(settings: Optional[Dict[str, Any]] = None,
                        **kwargs: Any) -> Optional[_RouteJudge]:
    """Build a judge on the chosen route when Fast judgments are on and its key exists, else ``None``."""
    if not resolve_typesafe_enabled(settings):
        return None
    route = route_from_settings(settings)
    if route.id == TypeSafeProvider.REMOTE_HOST:
        if not key_present(settings, route=route):
            logger.debug("Fast judgments set to paired host, but no host is paired")
            return None
        return RemoteFastJudge(route=route, **kwargs)
    key = route_key(route)
    if not key:
        logger.debug("Fast judgments enabled but %s is not set", route.credential_env)
        return None
    return build_judge(route, key, **kwargs)


#: Host shown in verification copy, so the user knows who answered.
VERIFY_HOST = TYPESAFE_ROUTE.host
#: A manual test is a one-off, so it can wait longer than a live judgment.
VERIFY_TIMEOUT_S = 10.0
#: The smallest real judgment there is. It proves the key and the pinned model
#: in one round trip and carries nothing about the user.
_VERIFY_STATE = {"text": "ok"}
_VERIFY_QUESTIONS: Dict[str, Dict[str, Any]] = {
    "q": {"type": "noul", "instructions": "Is `text` non-empty?"}
}


def verify_key(api_key: str, *, route: JudgeRoute = TYPESAFE_ROUTE,
               timeout_s: float = VERIFY_TIMEOUT_S,
               endpoint: Optional[str] = None,
               transport: Optional[Transport] = None) -> Tuple[bool, str]:
    """Make one authenticated judgment with ``api_key`` over ``route`` and report the outcome.

    Unlike :meth:`TypeSafeJudge.ask`, this reports failures instead of
    swallowing them: it exists precisely so somebody can find out why nothing
    is happening. Only the status class reaches the caller — an error body may
    echo the credential back.
    """
    if route.id == TypeSafeProvider.REMOTE_HOST:
        from services.remote_asr.ai_client import remote_fast_judge

        started = time.monotonic()
        try:
            reply = remote_fast_judge(
                _VERIFY_STATE, _VERIFY_QUESTIONS, timeout_s=max(timeout_s, route.timeout_s),
            )
            validate_answers({"answers": reply.get("answers")}, _VERIFY_QUESTIONS)
        except Exception as exc:
            return False, str(exc) or f"Couldn't reach {route.name}."
        elapsed = time.monotonic() - started
        model_label = str(reply.get("model") or route.model)
        return True, f"{route.name} ({model_label}) answered in {elapsed:.2f} s."
    key = (api_key or "").strip()
    if not key:
        return False, "Paste a key first."
    if route.id == TypeSafeProvider.OPENAI:
        from services.ai.openai_decisions import verify_openai_decisions

        return verify_openai_decisions(
            key, route=route, timeout_s=timeout_s, endpoint=endpoint, transport=transport,
        )
    if route.profile is not None:
        from services.ai.text_judge import verify_text_model

        # A local server may first have to load the model into memory.
        return verify_text_model(key, route=route, timeout_s=max(timeout_s, route.timeout_s))
    endpoint = endpoint or route.endpoint
    host = urllib.parse.urlsplit(endpoint).hostname or route.host
    payload = {"model": route.model, "state": _VERIFY_STATE, "questions": dict(_VERIFY_QUESTIONS)}
    post = transport or (lambda body, seconds: _http_post(
        body, seconds, api_key=key, endpoint=endpoint, extra_headers=route.headers))
    started = time.monotonic()
    try:
        status, text = post(payload, timeout_s)
    except Exception as exc:  # network, timeout, TLS
        logger.debug("TypeSafe key verification failed: %s", type(exc).__name__)
        return False, f"Couldn't reach {host} ({type(exc).__name__})."
    elapsed = time.monotonic() - started
    outcome = _status_outcome(status, host, route)
    if outcome is not None:
        return outcome
    try:
        validate_answers(json.loads(text), _VERIFY_QUESTIONS)
    except (ValueError, TypeSafeError) as exc:
        return False, f"{host} accepted the key but answered oddly: {exc}."
    return True, f"{host} accepted the key and {route.model} answered in {elapsed:.2f} s."


def _status_outcome(status: int, host: str, route: JudgeRoute) -> Optional[Tuple[bool, str]]:
    """The verification outcome an HTTP status decides, or None for 200."""
    if status == HTTPStatus.UNAUTHORIZED:
        return False, f"{host} rejected the key (HTTP 401)."
    if status == HTTPStatus.PAYMENT_REQUIRED:
        # OpenRouter's answer for an account with no credits left.
        return False, f"{host} accepted the key, but the account is out of credits (HTTP 402)."
    if status == HTTPStatus.FORBIDDEN:
        return False, f"{host} accepted the key but denied access (HTTP 403)."
    if status == HTTPStatus.NOT_FOUND and route is OPENROUTER_ROUTE:
        # For chat models OpenRouter answers 404 when the account's privacy
        # settings exclude every provider of the model; assume the same here.
        return False, (f"{host} has no route to {route.model} for this key (HTTP 404). "
                       "Check the provider and privacy settings on your OpenRouter account.")
    if status == HTTPStatus.NOT_FOUND and route is OPENAI_ROUTE:
        return False, (f"{host} has no Decisions route for {route.model} for this key (HTTP 404). "
                       "Check that your OpenAI organization has access to the Decisions API.")
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        # Throttling only happens after authentication, so the key is good.
        return True, f"{host} accepted the key but is rate limiting it (HTTP 429)."
    if status != HTTPStatus.OK:
        return False, f"{host} answered HTTP {status}."
    return None
