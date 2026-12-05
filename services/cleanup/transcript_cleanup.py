"""Post-ASR cleanup via text endpoints or installed coding agents."""
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Protocol, Tuple

from config import config
from services.ai.text_generation import generate
from services.ai.text_llm import (
    AUTH_FREE_API_KEY,
    connection_fingerprint,
    create_openai_client,
    chat_request_options,
    filter_openai_chat_models,
    get_profile,
    learn_server_models,
    list_chat_models,
    lookup_env_value,
    resolve_api_key,
)
from services.settings import (
    TranscriptCleanupProvider,
    TranscriptCleanupReasoning,
    default_transcript_cleanup_model,
)

if TYPE_CHECKING:
    from openai import OpenAI

logger = logging.getLogger(__name__)

#: ``last_error`` value when the owner's cancel event ended the wait.
CANCELED_REASON = "canceled"

#: Slack on top of the attempts' timeouts for the SDK's retry backoff, which
#: is ~0.5 s before the one dictation retry.
_RETRY_BACKOFF_ALLOWANCE_S = 1.0
#: How often a waiting cleanup looks at the cancel event.
_CANCEL_POLL_S = 0.05


class _CleanupTimedOut(Exception):
    pass


class _CleanupCanceled(Exception):
    pass


def _call_with_deadline(
    call: Callable[[], Any],
    deadline_s: float,
    cancel_event: Optional[threading.Event],
) -> Any:
    """Return ``call()``, giving up after ``deadline_s`` or on a cancel.

    The HTTP timeout cannot bound a request by itself: it limits each socket
    read, and OpenRouter answers 200 as soon as the provider accepts, then
    keeps the connection alive while the model runs. A body that arrives a
    few bytes at a time resets it on every read, so a slow model held the
    paste — and the job slot — for as long as it liked. The request runs on
    a daemon thread instead, and a wait that gives up leaves it to finish in
    the background with its result dropped; closing its socket from here
    could race the read on POSIX.
    """
    outcome: dict = {}
    finished = threading.Event()

    def run() -> None:
        try:
            outcome["value"] = call()
        except Exception as exc:
            outcome["error"] = exc
        finally:
            finished.set()

    threading.Thread(target=run, name="transcript-cleanup", daemon=True).start()
    give_up_at = time.monotonic() + deadline_s
    while True:
        remaining = give_up_at - time.monotonic()
        if remaining <= 0:
            raise _CleanupTimedOut(f"timed out after {deadline_s:.0f} s")
        if finished.wait(min(_CANCEL_POLL_S, remaining)):
            break
        if cancel_event is not None and cancel_event.is_set():
            raise _CleanupCanceled(CANCELED_REASON)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


_PROVIDER_ENV_KEYS = {
    TranscriptCleanupProvider.OPENAI: "OPENAI_API_KEY",
    TranscriptCleanupProvider.OPENROUTER: "OPENROUTER_API_KEY",
}


class _Delegate(Protocol):
    """Something that cleans up in our place, with its own model and sign-in.

    A text endpoint is called from :class:`TranscriptCleanup` itself, with a
    client and a key of ours. An installed agent and the paired host need
    neither, so each is one of these, and adding another touches no branch
    in the class.
    """

    #: How long one attempt may take unless the caller says otherwise.
    timeout_s: float

    def available(self) -> bool:
        """Whether a cleanup can be attempted now."""
        ...

    def run(self, cleaner: "TranscriptCleanup", text: str, prompt: str,
            timeout_s: Optional[float], deadline_s: Optional[float]) -> str:
        """The reply to ``text`` under ``prompt``, which may be blank.

        Raises:
            _CleanupCanceled: ``cleaner.cancel_event`` ended the wait.
            Exception: It failed; the message is the reason shown.
        """
        ...


class _AgentRoute:
    """Cleanup by an installed coding agent, signed in with its own account."""

    #: CLI startup and sign-in take longer than an HTTP request.
    timeout_s = 60.0

    def __init__(self, agent: str) -> None:
        self.agent = agent

    def available(self) -> bool:
        from services.ai.installed_agents import resolve_agent

        agent = resolve_agent(self.agent)
        return agent is not None and agent.usable

    def run(self, cleaner: "TranscriptCleanup", text: str, prompt: str,
            timeout_s: Optional[float], deadline_s: Optional[float]) -> str:
        from meeting.agent.installed.core import run_agent_task

        budget = deadline_s if deadline_s is not None else (
            timeout_s if timeout_s is not None else cleaner.attempt_timeout_s
        )
        cancel = threading.Event()
        try:
            outcome = _call_with_deadline(
                lambda: run_agent_task(
                    self.agent, model=cleaner.model, system_prompt=prompt,
                    user_prompt=text, tools=[], handler=lambda *_: ("Tools are disabled.", True),
                    timeout_s=budget,
                    closing="Return only the finished text requested by the instructions, without commentary.",
                    effort=cleaner._sent_reasoning(),
                    cancel_event=cancel,
                ),
                budget, cleaner.cancel_event,
            )
        finally:
            # Stop the CLI as well as returning promptly to the dictation job.
            cancel.set()
        if outcome.canceled or (cleaner.cancel_event is not None and cleaner.cancel_event.is_set()):
            raise _CleanupCanceled(CANCELED_REASON)
        if not outcome.ok:
            raise RuntimeError(outcome.error or "Agent cleanup failed")
        return outcome.text


class _HostRoute:
    """Cleanup by the paired OpenWhisper host, with whatever it is set to use."""

    #: The paired host may run a local model or coding agent.
    timeout_s = 120.0

    def available(self) -> bool:
        from services.remote_asr.ai_client import has_remote_host

        return has_remote_host()

    def run(self, cleaner: "TranscriptCleanup", text: str, prompt: str,
            timeout_s: Optional[float], deadline_s: Optional[float]) -> str:
        from services.remote_asr.ai_client import RemoteAICanceled, remote_text_cleanup

        try:
            reply = remote_text_cleanup(
                text,
                system_prompt=prompt,
                reasoning=cleaner.reasoning,
                timeout_s=timeout_s if timeout_s is not None else cleaner.attempt_timeout_s,
                deadline_s=deadline_s,
                cancel_event=cleaner.cancel_event,
            )
        except RemoteAICanceled:
            raise _CleanupCanceled(CANCELED_REASON) from None
        return str(reply.get("text") or "")


def _delegate(provider: Optional[str]) -> Optional[_Delegate]:
    """Who cleans up for ``provider`` in our place, or None for a text endpoint."""
    if provider == TranscriptCleanupProvider.REMOTE_HOST:
        return _HostRoute()
    if provider in TranscriptCleanupProvider.INSTALLED:
        return _AgentRoute(provider)
    return None


@dataclass(frozen=True)
class CleanupInfo:
    """Provider/model that produced a cleaned transcript."""

    provider: str
    model: str
    elapsed_s: float = 0.0
    #: The preset that ran (light/medium/high), "custom", "profile", or "".
    level: str = ""


def provider_env_key(provider: str) -> str:
    """Return the environment variable name holding the provider's API key."""
    if _delegate(provider) is not None:
        return ""
    profile = get_profile(provider)
    if profile is not None:
        return profile.api_key_env or ""
    return _PROVIDER_ENV_KEYS.get(
        provider, _PROVIDER_ENV_KEYS[TranscriptCleanupProvider.OPENAI]
    )


def find_api_key(provider: str) -> Optional[str]:
    """Resolve credentials, including a dummy key for auth-free endpoints."""
    if _delegate(provider) is not None:
        return None
    profile = get_profile(provider)
    if profile is not None:
        return resolve_api_key(profile)
    env_key = provider_env_key(provider)
    if not env_key:
        return AUTH_FREE_API_KEY
    return lookup_env_value(env_key)


def _filter_openai_chat_models(model_ids: List[str]) -> List[str]:
    return filter_openai_chat_models(model_ids)


def list_cleanup_models(
    provider: str,
    api_key: Optional[str] = None,
    sort: Optional[str] = None,
) -> List[str]:
    """Fetch chat model IDs, preserving requested OpenRouter server ranking."""
    profile = get_profile(provider)
    if profile is None:
        raise RuntimeError(f"Unknown text model endpoint '{provider}'")
    return list_chat_models(profile, api_key=api_key, sort=sort)


def polish_cleanup_rule(
    instruction: str,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    reasoning: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Return ``(rule, error)``, falling back to the stripped instruction."""
    instruction = instruction.strip()
    if not instruction:
        return "", "empty instruction"
    with TranscriptCleanup(
        provider=provider, model=model, reasoning=reasoning
    ) as cleaner:
        result = cleaner.cleanup(
            instruction,
            system_prompt=config.TRANSCRIPT_CLEANUP_RULE_POLISH_PROMPT,
        )
        return result.strip(), cleaner.last_error


class TranscriptCleanup:
    """Optional text-model cleanup step applied after ASR."""

    def __init__(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        reasoning: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        *,
        defer_client: bool = False,
    ):
        """``defer_client`` leaves the client to the first ``configure()``.

        The dictation runtime builds its instance at startup, and building a
        client there would import the openai SDK, most of a second, in
        sessions that never clean anything up.
        """
        self.provider = self._normalize_provider(provider)
        self.model = model or default_transcript_cleanup_model(self.provider)
        self.reasoning = (
            reasoning if reasoning in TranscriptCleanupReasoning.ALL
            else TranscriptCleanupReasoning.OFF
        )
        self.api_key = api_key or find_api_key(self.provider)
        self.client: Optional[OpenAI] = None
        # None after a successful cleanup() run; reason string otherwise.
        # Lets callers distinguish "cleanup ran, no changes" from "failed".
        self.last_error: Optional[str] = "not run"
        self._connection: Optional[tuple] = None
        # Per-attempt HTTP timeout of the current client.
        self._timeout_s = config.TRANSCRIPT_CLEANUP_TIMEOUT_S
        # Owned by the caller; once set, a waiting cleanup() returns the raw
        # text at once instead of when the provider finishes.
        self.cancel_event = cancel_event
        # With no ``_connection`` yet, the next configure() builds the client.
        if not defer_client:
            self._initialize_client()

    def close(self) -> None:
        """Close the underlying HTTP client pool, if initialized."""
        client, self.client = self.client, None
        self._connection = None
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                logger.debug("Error closing transcript cleanup client: %s", exc)

    def __enter__(self) -> "TranscriptCleanup":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @staticmethod
    def _normalize_provider(provider: Optional[str]) -> str:
        if isinstance(provider, str) and get_profile(provider) is not None:
            return provider
        if provider in TranscriptCleanupProvider.ALL or _delegate(provider) is not None:
            return provider
        return config.TRANSCRIPT_CLEANUP_PROVIDER

    def _initialize_client(self) -> None:
        delegate = _delegate(self.provider)
        if delegate is not None:
            # Nothing of ours to connect to.
            if self.client is not None:
                self.client.close()
            self.client = None
            self._connection = None
            self._timeout_s = delegate.timeout_s
            return
        profile = get_profile(self.provider)
        if profile is None:
            # ``_normalize_provider`` only returns ids that resolve, so this
            # guards a config default pointing at a deleted endpoint rather
            # than a reachable user path. Cleanup is optional: stay quiet and
            # unavailable instead of raising out of the constructor.
            logger.debug(
                "No text model endpoint '%s'; transcript cleanup unavailable",
                self.provider,
            )
            self.client = None
            self._connection = None
            return

        key = self.api_key or find_api_key(self.provider)
        self.api_key = key
        if not key:
            logger.debug(
                "No %s API key; transcript cleanup unavailable",
                profile.api_key_env,
            )
            self.client = None
            self._connection = None
            return

        try:
            old_client = self.client
            if old_client is not None:
                old_client.close()
            # A server the user runs may load the model before generating.
            self._timeout_s = (
                120.0 if profile.self_hosted else config.TRANSCRIPT_CLEANUP_TIMEOUT_S
            )
            self.client = create_openai_client(
                profile,
                timeout=self._timeout_s,
                api_key=key,
                max_retries=config.TRANSCRIPT_CLEANUP_MAX_RETRIES,
            )
            self._connection = connection_fingerprint(profile)
            logger.info(
                "Transcript cleanup client initialized (%s)", profile.id
            )
        except Exception as exc:
            logger.error(
                "Failed to initialize transcript cleanup client: %s", exc,
                exc_info=True,
            )
            self.client = None
            self._connection = None

    def configure(
        self, provider: str, model: str, reasoning: Optional[str] = None
    ) -> None:
        """Apply settings, rebuilding only when endpoint or credentials change."""
        normalized = self._normalize_provider(provider)
        profile = get_profile(normalized)
        fingerprint = (
            connection_fingerprint(profile) if profile is not None else None
        )
        needs_rebuild = normalized != self.provider or (
            fingerprint is not None and fingerprint != self._connection
        )
        if needs_rebuild:
            self.provider = normalized
            self.api_key = find_api_key(normalized)
            self._initialize_client()
        self.model = model.strip() if isinstance(model, str) else ""
        if reasoning in TranscriptCleanupReasoning.ALL:
            self.reasoning = reasoning

    @property
    def attempt_timeout_s(self) -> float:
        """The per-attempt timeout this client was built with (longer for a
        server the user runs)."""
        return self._timeout_s

    def is_available(self) -> bool:
        """Whether cleanup can be attempted."""
        delegate = _delegate(self.provider)
        if delegate is not None:
            return delegate.available()
        return self.client is not None and self.api_key is not None and bool(self.model)

    def _request_options(self) -> dict:
        """Build per-request kwargs for the current reasoning level.

        Reasoning models reject an explicit ``temperature``, so it is only
        sent when reasoning is off. OpenAI takes ``reasoning_effort`` as a
        first-class param; OpenRouter takes a ``reasoning`` object. Custom
        endpoints always use ``temperature=0``.
        """
        profile = get_profile(self.provider)
        if profile is not None:
            return chat_request_options(profile, self._sent_reasoning())
        if self.reasoning == TranscriptCleanupReasoning.OFF:
            return {"temperature": 0}
        if self.provider == TranscriptCleanupProvider.OPENROUTER:
            return {"extra_body": {"reasoning": {"effort": self.reasoning}}}
        return {"reasoning_effort": self.reasoning}

    def _sent_reasoning(self) -> str:
        """The saved level, or the nearest one this model accepts."""
        from services.ai.thinking_levels import effective_level, levels_for

        return effective_level(self.reasoning, levels_for(self.provider, self.model))

    def cleanup(
        self,
        text: str,
        system_prompt: Optional[str] = None,
        timeout_s: Optional[float] = None,
        deadline_s: Optional[float] = None,
    ) -> str:
        """Clean up transcript text, falling back to the original on failure.

        Args:
            text: Raw ASR transcript.
            system_prompt: Optional system prompt. Falls back to the config
                default when empty or omitted.
            timeout_s: Per-request timeout that overrides the client's
                default for this call only, e.g. for a stitched multi-file
                transcript that is far longer than a dictation. Such a call
                is a long job nobody is waiting to paste, so it also gets
                ``TRANSCRIPT_BATCH_CLEANUP_MAX_RETRIES`` instead of the
                client's dictation cap.
            deadline_s: Wall-clock limit for the whole call, retries
                included. A quick failure is still retried inside it, but a
                slow model is not asked a second time.

        Returns:
            Cleaned text, or the original text if cleanup is skipped or fails.
            ``last_error`` is None afterwards only when cleanup succeeded.
            The call returns within its attempts' timeouts plus a second of
            backoff even when the provider keeps the response open, and at
            once when ``cancel_event`` is set.
        """
        if not text or not text.strip():
            self.last_error = "empty input"
            return text

        if not self.is_available():
            self.last_error = "cleanup unavailable"
            logger.warning("Transcript cleanup unavailable; returning raw text")
            return text

        prompt = (system_prompt or "").strip() or config.TRANSCRIPT_CLEANUP_PROMPT
        request_kwargs = self._request_options()
        if timeout_s is not None:
            request_kwargs["timeout"] = timeout_s

        if self.cancel_event is not None and self.cancel_event.is_set():
            self.last_error = CANCELED_REASON
            return text

        try:
            delegate = _delegate(self.provider)
            if delegate is not None:
                cleaned = delegate.run(self, text, prompt, timeout_s, deadline_s).strip()
            else:
                cleaned = self._ask_endpoint(text, prompt, request_kwargs, timeout_s, deadline_s)
            if not cleaned:
                self.last_error = "empty response"
                logger.warning("Transcript cleanup returned empty; using raw text")
                return text
            self.last_error = None
            return cleaned
        except _CleanupCanceled:
            self.last_error = CANCELED_REASON
            logger.info("Transcript cleanup canceled; its response will be ignored")
            return text
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Transcript cleanup failed; using raw text: %s", exc, exc_info=True)
            return text

    def _ask_endpoint(self, text: str, prompt: str, request_kwargs: dict,
                      timeout_s: Optional[float], deadline_s: Optional[float]) -> str:
        """The text endpoint's reply, called with this instance's client."""
        client, give_up_s = self._attempt_budget(timeout_s, deadline_s)
        profile = get_profile(self.provider)
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": text},
        ]
        response = _call_with_deadline(
            lambda: self._generate(client, profile, messages, request_kwargs),
            give_up_s,
            self.cancel_event,
        )
        return response.text.strip()

    def _attempt_budget(self, timeout_s: Optional[float], deadline_s: Optional[float]):
        """The client to call and the wall-clock limit for all of its attempts."""
        client = self.client
        attempt_timeout_s = self._timeout_s
        retries = config.TRANSCRIPT_CLEANUP_MAX_RETRIES
        if timeout_s is not None:
            attempt_timeout_s = timeout_s
            retries = config.TRANSCRIPT_BATCH_CLEANUP_MAX_RETRIES
            # A copy that shares the client's connection pool.
            client = client.with_options(max_retries=retries)
        give_up_s = attempt_timeout_s * (retries + 1) + _RETRY_BACKOFF_ALLOWANCE_S
        if deadline_s is not None:
            give_up_s = deadline_s
        return client, give_up_s

    def _generate(self, client, profile, messages: list, request_kwargs: dict):
        if profile is not None:
            learn_server_models(profile, self.api_key)
        return generate(
            client, profile,
            session_id=str(uuid.uuid4()),
            reasoning_level=self._sent_reasoning(),
            model=self.model,
            messages=messages,
            **request_kwargs,
        )
