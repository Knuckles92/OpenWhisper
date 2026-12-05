"""Fast judgments answered by OpenAI's Decisions API (``POST /v1/decisions``).

OpenAI's Decisions API evaluates text and structured JSON against typed
questions using ``gpt-6-luna`` and returns calibrated probabilities without
generating prose. Callers in OpenWhisper see no difference from TypeSafe Jev
(:mod:`services.typesafe`): the same ``ask`` / ``noul`` / ``choice`` contract,
the same validated answer shapes, and the same failure policy (every failure
returns ``None`` and logs sparsely).

How OpenWhisper's System One questions map onto OpenAI's Decisions schema:

- ``state`` -> ``input``: a string is sent directly; a JSON object or list of
  objects is sent as an ``input_json`` part in a user message; any other JSON
  value is serialized as text.
- ``noul`` -> ``predicate`` (folding any optional ``criteria`` mapping into
  ``instructions``, since OpenAI predicates take only ``instructions``). The
  answer's ``probability`` maps back to ``noul``.
- ``choice`` -> ``choice`` with ``choices: [{value, description?}, ...]``
  (2 to 255 unique options; non-string criteria are serialized to JSON and
  ``None`` descriptions are omitted). The answer's ``probabilities`` array of
  ``{value, probability}`` objects maps back to a ``{value: probability}``
  dictionary.
- ``score`` -> ``score`` with ``levels: [{label, description?}, ...]``
  (2 to 10 ordered levels, lowest first). Both APIs compute ``score`` as the
  0-based probability-weighted average of level indices.
- ``refusal`` answers are rejected as ``TypeSafeError``, degrading to "no
  judgment" at runtime and reported explicitly by :func:`verify_openai_decisions`.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from services.ai import typesafe
from services.ai.typesafe import (
    _VERIFY_QUESTIONS,
    _VERIFY_STATE,
    MAX_STATE_CHARS,
    JudgeRoute,
    Transport,
    TypeSafeError,
    _RouteJudge,
    validate_answers,
)

logger = logging.getLogger(__name__)

ENDPOINT = "https://api.openai.com/v1/decisions"
#: The model served by OpenAI's Decisions API (GA as of October 2026).
MODEL = "gpt-6-luna"
CREDENTIAL_ENV = "OPENAI_API_KEY"

#: Documented OpenAI Decisions API limits.
MAX_QUESTIONS = 400
MIN_CHOICES = 2
MAX_CHOICES = 255
MIN_SCORE_LEVELS = 2
MAX_SCORE_LEVELS = 10

_DEFAULT_PREDICATE_INSTRUCTIONS = "Is this true of the input?"
_DEFAULT_CHOICE_INSTRUCTIONS = "Choose the option that best matches the input."
_DEFAULT_SCORE_INSTRUCTIONS = "Rate the input against the levels."


def _format_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _encode_input(state: Any) -> Any:
    """Turn OpenWhisper's ``state`` into a valid OpenAI Decisions ``input``."""
    if isinstance(state, str):
        return state
    if isinstance(state, Mapping):
        return [{"role": "user", "content": [{"type": "input_json", "data": dict(state)}]}]
    if (isinstance(state, list) and state
            and all(isinstance(item, Mapping) for item in state)):
        return [{
            "role": "user",
            "content": [{"type": "input_json", "data": [dict(item) for item in state]}],
        }]
    return json.dumps(state, ensure_ascii=False)


def _build_predicate(name: str, question: Mapping[str, Any]) -> Dict[str, Any]:
    instructions = _format_text(question.get("instructions")).strip()
    criteria = question.get("criteria")
    if isinstance(criteria, Mapping) and criteria:
        parts = [f"{k}: {_format_text(v)}" for k, v in criteria.items() if v is not None]
        if parts:
            suffix = "Criteria: " + "; ".join(parts)
            instructions = f"{instructions}\n{suffix}" if instructions else suffix
    return {
        "type": "predicate",
        "name": name,
        "instructions": instructions or _DEFAULT_PREDICATE_INSTRUCTIONS,
    }


def _build_choice(name: str, question: Mapping[str, Any]) -> Dict[str, Any]:
    criteria = question.get("criteria")
    if not isinstance(criteria, Mapping) or not MIN_CHOICES <= len(criteria) <= MAX_CHOICES:
        raise TypeSafeError(
            f"choice question {name} requires {MIN_CHOICES} to {MAX_CHOICES} options"
        )
    choices: List[Dict[str, Any]] = []
    seen = set()
    for option, description in criteria.items():
        value = str(option)
        if value in seen:
            raise TypeSafeError(f"duplicate choice on {name}")
        seen.add(value)
        entry: Dict[str, Any] = {"value": value}
        if description is not None:
            desc_text = _format_text(description).strip()
            if desc_text:
                entry["description"] = desc_text
        choices.append(entry)
    instructions = _format_text(question.get("instructions")).strip()
    return {
        "type": "choice",
        "name": name,
        "instructions": instructions or _DEFAULT_CHOICE_INSTRUCTIONS,
        "choices": choices,
    }


def _build_score(name: str, question: Mapping[str, Any]) -> Dict[str, Any]:
    criteria = question.get("criteria")
    if (not isinstance(criteria, (list, tuple))
            or not MIN_SCORE_LEVELS <= len(criteria) <= MAX_SCORE_LEVELS):
        raise TypeSafeError(
            f"score question {name} requires {MIN_SCORE_LEVELS} to {MAX_SCORE_LEVELS} levels"
        )
    levels: List[Dict[str, Any]] = []
    for item in criteria:
        if isinstance(item, Mapping) and "label" in item:
            entry: Dict[str, Any] = {"label": _format_text(item["label"])}
            if item.get("description") is not None:
                desc_text = _format_text(item["description"]).strip()
                if desc_text:
                    entry["description"] = desc_text
            levels.append(entry)
        else:
            levels.append({"label": _format_text(item)})
    instructions = _format_text(question.get("instructions")).strip()
    return {
        "type": "score",
        "name": name,
        "instructions": instructions or _DEFAULT_SCORE_INSTRUCTIONS,
        "levels": levels,
    }


def build_request(
    state: Any,
    questions: Mapping[str, Mapping[str, Any]],
    *,
    model: str = MODEL,
) -> Dict[str, Any]:
    """Build an OpenAI ``POST /v1/decisions`` body from System One state and questions."""
    if not questions:
        raise TypeSafeError("at least one question is required")
    if len(questions) > MAX_QUESTIONS:
        raise TypeSafeError(f"too many questions ({len(questions)} > {MAX_QUESTIONS})")
    encoded_questions: List[Dict[str, Any]] = []
    for raw_name, question in questions.items():
        name = str(raw_name)
        if not isinstance(question, Mapping):
            raise TypeSafeError(f"malformed question on {name}")
        kind = question.get("type")
        if kind == "noul":
            encoded_questions.append(_build_predicate(name, question))
        elif kind == "choice":
            encoded_questions.append(_build_choice(name, question))
        elif kind == "score":
            encoded_questions.append(_build_score(name, question))
        else:
            raise TypeSafeError(f"unsupported question type on {name}")
    return {
        "model": model,
        "input": _encode_input(state),
        "questions": encoded_questions,
    }


def _parse_choice_probabilities(name: str, raw: Any) -> Dict[str, float]:
    if raw is None:
        return {}
    if isinstance(raw, list):
        result: Dict[str, float] = {}
        for entry in raw:
            if not isinstance(entry, Mapping) or "value" not in entry:
                raise TypeSafeError(f"invalid probabilities on {name}")
            prob = entry.get("probability")
            if not _is_number(prob) or not 0.0 <= float(prob) <= 1.0:
                raise TypeSafeError(f"invalid probabilities on {name}")
            result[str(entry["value"])] = float(prob)
        return result
    if isinstance(raw, Mapping):
        result = {}
        for key, prob in raw.items():
            if not _is_number(prob) or not 0.0 <= float(prob) <= 1.0:
                raise TypeSafeError(f"invalid probabilities on {name}")
            result[str(key)] = float(prob)
        return result
    raise TypeSafeError(f"invalid probabilities on {name}")


def parse_response(
    body: Any,
    questions: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Translate and validate an OpenAI Decisions response into System One answer shapes."""
    if not isinstance(body, Mapping) or not isinstance(body.get("answers"), list):
        raise TypeSafeError("response has no answers")
    raw_answers = body["answers"]
    if len(raw_answers) != len(questions):
        raise TypeSafeError("response question ids do not match the request")
    translated: Dict[str, Dict[str, Any]] = {}
    for item in raw_answers:
        if not isinstance(item, Mapping):
            raise TypeSafeError("malformed answer entry")
        name = item.get("name")
        if not isinstance(name, str) or name not in questions or name in translated:
            raise TypeSafeError("response question ids do not match the request")
        answer_type = item.get("type")
        if answer_type == "refusal":
            raise TypeSafeError(f"model refused question {name}")
        expected_kind = questions[name].get("type")
        if expected_kind == "noul":
            if answer_type != "predicate":
                raise TypeSafeError(f"answer type mismatch on {name}")
            translated[name] = {"type": "noul", "noul": item.get("probability")}
        elif expected_kind == "choice":
            if answer_type != "choice":
                raise TypeSafeError(f"answer type mismatch on {name}")
            choice = item.get("choice")
            if isinstance(choice, bool):
                raise TypeSafeError(f"unknown choice on {name}")
            confidence = item.get("confidence", 0.0)
            if not _is_number(confidence):
                raise TypeSafeError(f"invalid confidence on {name}")
            probabilities = _parse_choice_probabilities(name, item.get("probabilities"))
            translated[name] = {
                "type": "choice",
                "choice": choice,
                "confidence": float(confidence),
                "probabilities": probabilities,
            }
        elif expected_kind == "score":
            if answer_type != "score":
                raise TypeSafeError(f"answer type mismatch on {name}")
            score = item.get("score")
            if not _is_number(score):
                raise TypeSafeError(f"invalid score on {name}")
            confidence = item.get("confidence", 0.0)
            if not _is_number(confidence):
                raise TypeSafeError(f"invalid confidence on {name}")
            translated[name] = {
                "type": "score",
                "score": float(score),
                "confidence": float(confidence),
            }
        else:
            raise TypeSafeError(f"unsupported question type on {name}")
    return validate_answers({"answers": translated}, questions)


class OpenAIDecisionsJudge(_RouteJudge):
    """Ask narrow typed questions via OpenAI's Decisions API; every failure returns ``None``.

    Safe to share between threads: each call is one blocking HTTP round trip on
    a pooled keep-alive connection no other thread is using, and usage counters
    are locked.
    """

    def __init__(
        self,
        api_key: str,
        *,
        route: Optional[JudgeRoute] = None,
        model: Optional[str] = None,
        timeout_s: Optional[float] = None,
        endpoint: Optional[str] = None,
        transport: Optional[Transport] = None,
        monotonic: Optional[Callable[[], float]] = None,
    ) -> None:
        resolved_route = route or typesafe.OPENAI_ROUTE
        if not api_key:
            raise ValueError(f"{resolved_route.key_label} is required")
        super().__init__(resolved_route, model, timeout_s, monotonic)
        self._api_key = api_key
        self.endpoint = endpoint or resolved_route.endpoint
        self._transport = transport
        self._label = (
            "OpenAI Decisions"
            if resolved_route is typesafe.OPENAI_ROUTE
            else f"OpenAI Decisions via {resolved_route.name}"
        )

    def ask(
        self,
        state: Any,
        questions: Mapping[str, Mapping[str, Any]],
        timeout_s: Optional[float] = None,
    ) -> Optional[Dict[str, Dict[str, Any]]]:
        """Return validated answers keyed by question id, or ``None`` on any failure."""
        if not questions:
            return None
        timeout_s = self._budget(timeout_s)
        try:
            payload = build_request(state, questions, model=self.model)
            encoded = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError, TypeSafeError) as exc:
            self._warn("%s request skipped: %s", self._label, exc)
            return None
        if len(encoded) > MAX_STATE_CHARS:
            self._warn(
                "%s request of %d chars exceeds the %d bound; skipping",
                self._label, len(encoded), MAX_STATE_CHARS,
            )
            return None
        started = self._monotonic()
        try:
            if self._transport is not None:
                status, text = self._transport(payload, timeout_s)
            else:
                status, text = typesafe._http_post(
                    payload,
                    timeout_s,
                    api_key=self._api_key,
                    endpoint=self.endpoint,
                    extra_headers=self.route.headers,
                )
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
            answers = parse_response(body, questions)
        except (ValueError, TypeSafeError) as exc:
            self._record(started, ok=False)
            self._warn("%s response rejected: %s", self._label, exc)
            return None
        usage = body.get("usage") if isinstance(body, Mapping) else None
        tokens = usage.get("input_tokens", 0) if isinstance(usage, Mapping) else 0
        self._record(
            started,
            ok=True,
            tokens=tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else 0,
        )
        return answers

    def same_connection(self, other: Any) -> bool:
        """True when ``other`` would send to the same place with the same key."""
        return (
            isinstance(other, OpenAIDecisionsJudge)
            and (self.endpoint, self.model, self._api_key)
            == (other.endpoint, other.model, other._api_key)
        )


def verify_openai_decisions(
    api_key: str,
    *,
    route: JudgeRoute,
    timeout_s: float,
    endpoint: Optional[str] = None,
    transport: Optional[Transport] = None,
) -> Tuple[bool, str]:
    """Make one authenticated OpenAI Decisions judgment and report the outcome."""
    key = (api_key or "").strip()
    if not key:
        return False, "Paste a key first."
    endpoint = endpoint or route.endpoint
    host = urllib.parse.urlsplit(endpoint).hostname or route.host
    payload = build_request(_VERIFY_STATE, _VERIFY_QUESTIONS, model=route.model)
    post = transport or (lambda body, seconds: typesafe._http_post(
        body, seconds, api_key=key, endpoint=endpoint, extra_headers=route.headers))
    started = time.monotonic()
    try:
        status, text = post(payload, timeout_s)
    except Exception as exc:  # network, timeout, TLS
        logger.debug("OpenAI Decisions verification failed: %s", type(exc).__name__)
        return False, f"Couldn't reach {host} ({type(exc).__name__})."
    elapsed = time.monotonic() - started
    outcome = typesafe._status_outcome(status, host, route)
    if outcome is not None:
        return outcome
    try:
        parse_response(json.loads(text), _VERIFY_QUESTIONS)
    except (ValueError, TypeSafeError) as exc:
        return False, f"{host} accepted the key but answered oddly: {exc}."
    return True, f"{host} accepted the key and {route.model} answered in {elapsed:.2f} s."
