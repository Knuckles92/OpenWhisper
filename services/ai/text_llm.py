"""Shared text-provider profiles for cleanup, catalogs and meeting intelligence.

Credentials resolve through the OS store, then environment / .env; endpoint
snapshots persist only non-secret connection and model metadata.
"""
from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from config import config
from services.storage.credentials import resolve_credential

if TYPE_CHECKING:
    import openai

logger = logging.getLogger(__name__)

# The openai SDK loads with the first client rather than at startup, where it
# measured 0.7 s: dictation on a local or remote engine never builds one.
# Tests replace this.
OpenAI = None


def _openai_class():
    global OpenAI
    if OpenAI is None:
        from openai import OpenAI as client_class

        OpenAI = client_class
    return OpenAI

PROFILE_KIND_OPENAI = "openai"
PROFILE_KIND_OPENROUTER = "openrouter"
PROFILE_KIND_CUSTOM = "custom"

# Built-in local inference servers: one slot each, shipping the server's
# standard local address so the user only edits it when the server lives
# somewhere else. Each saves its overrides under "<id>_base_url" and, for a
# server started with an API key, "<id>_api_key_env".
LOCAL_SERVER_DEFAULT_URLS = {
    "ollama": "http://localhost:11434/v1",
    "lm_studio": "http://127.0.0.1:1234/v1",
    "vllm": "http://127.0.0.1:8000/v1",
    # llama-server moved from 8080 to 9931 in October 2026, leaving 8080 to
    # LocalAI; an older llama.cpp is found there by server detection.
    "llama_cpp": "http://127.0.0.1:9931/v1",
    "localai": "http://127.0.0.1:8080/v1",
}
LOCAL_SERVER_NAMES = {
    "ollama": "Ollama",
    "lm_studio": "LM Studio",
    "vllm": "vLLM",
    "llama_cpp": "llama.cpp",
    "localai": "LocalAI",
}
LOCAL_SERVER_PROFILE_IDS = tuple(LOCAL_SERVER_DEFAULT_URLS)
# Hosted providers whose request shape comes from a reviewed catalog rather
# than from the caller, unlike the generic servers above and custom endpoints.
HOSTED_CATALOG_PROFILE_IDS = ("groq", "opencode_go", "opencode_zen")

BUILTIN_KINDS = (PROFILE_KIND_OPENAI, PROFILE_KIND_OPENROUTER,
                 *LOCAL_SERVER_PROFILE_IDS, *HOSTED_CATALOG_PROFILE_IDS)
PROFILE_KINDS = (*BUILTIN_KINDS, PROFILE_KIND_CUSTOM)

OPENAI_PROFILE_ID = "openai"
OPENROUTER_PROFILE_ID = "openrouter"
# Every built-in profile's id is its kind.
BUILTIN_PROFILE_IDS = BUILTIN_KINDS

# OpenAI's client requires a non-empty api_key even when the server ignores it.
AUTH_FREE_API_KEY = "dummy"
SIDECAR_API_KEY_ENV = "OPENWHISPER_LLM_API_KEY"

MAX_PROFILE_NAME_LEN = 80
MAX_CUSTOM_PROFILES = 50
_CUSTOM_ID_PREFIX = "custom_"
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_OPENROUTER_HEADERS = {"X-Title": "OpenWhisper"}
# Groq lists speech, safety and agent models beside its chat models.
_GROQ_NON_CHAT_MARKERS = ("whisper", "tts", "orpheus", "guard", "compound")
_OPENAI_CHAT_PREFIXES = ("gpt-", "chatgpt-", "o1", "o3", "o4")
_OPENAI_NON_CHAT_MARKERS = (
    "audio", "realtime", "tts", "whisper", "embedding", "moderation",
    "dall-e", "transcribe", "image", "search", "instruct",
)


def is_loopback_url(url: Optional[str]) -> bool:
    """True when ``url``'s host is this computer."""
    return bool(url) and (urlsplit(url).hostname or "").lower() in _LOCAL_HOSTS


@dataclass(frozen=True)
class TextLLMProfile:
    """Named chat endpoint whose credential remains outside persisted settings."""

    id: str
    name: str
    kind: str
    base_url: Optional[str]
    api_key_env: str
    builtin: bool = False
    model_metadata: Optional[Dict[str, Any]] = None
    protocol: str = "chat"

    @property
    def requires_api_key(self) -> bool:
        return bool(self.api_key_env)

    @property
    def is_local(self) -> bool:
        """True when the endpoint host is loopback."""
        return is_loopback_url(self.base_url)

    @property
    def self_hosted(self) -> bool:
        """True for a server the user runs: a local server preset wherever
        it lives, or any endpoint on this computer."""
        return self.kind in LOCAL_SERVER_PROFILE_IDS or self.is_local

    @property
    def refuses_unsupported_tools(self) -> bool:
        """True when the API itself answers an error for tools a model cannot call.

        OpenAI does, and OpenRouter routes a tool request only to providers
        that support tools. Anywhere else (a server the user runs, Groq,
        OpenCode, any custom endpoint) a model may ignore the tools and
        answer in prose, so only a test call proves it uses them.
        """
        return self.kind in (PROFILE_KIND_OPENAI, PROFILE_KIND_OPENROUTER)


@dataclass(frozen=True)
class TextLLMSnapshot:
    """Non-secret connection snapshot persisted with a meeting."""

    profile_id: str
    name: str
    kind: str
    base_url: Optional[str]
    api_key_env: str
    model_metadata: Optional[Dict[str, Any]] = None
    protocol: str = "chat"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            **({"model_metadata": self.model_metadata} if self.model_metadata else {}),
            **({"protocol": self.protocol} if self.protocol != "chat" else {}),
        }

    def to_profile(self) -> TextLLMProfile:
        return TextLLMProfile(
            id=self.profile_id,
            name=self.name,
            kind=self.kind if self.kind in PROFILE_KINDS else PROFILE_KIND_CUSTOM,
            base_url=self.base_url,
            api_key_env=self.api_key_env or "",
            model_metadata=self.model_metadata,
            protocol=self.protocol,
            builtin=(
                self.profile_id in BUILTIN_PROFILE_IDS
                and self.kind == self.profile_id
            ),
        )


def builtin_profiles() -> Tuple[TextLLMProfile, ...]:
    """Return built-in connection defaults; configured URLs resolve in get_profile."""
    return (
        TextLLMProfile(
            id=OPENAI_PROFILE_ID,
            name="OpenAI",
            kind=PROFILE_KIND_OPENAI,
            base_url=None,
            api_key_env="OPENAI_API_KEY",
            builtin=True,
        ),
        TextLLMProfile(
            id=OPENROUTER_PROFILE_ID,
            name="OpenRouter",
            kind=PROFILE_KIND_OPENROUTER,
            base_url=config.OPENROUTER_BASE_URL,
            api_key_env="OPENROUTER_API_KEY",
            builtin=True,
        ),
        *(
            TextLLMProfile(server, name, server, LOCAL_SERVER_DEFAULT_URLS[server], "", True)
            for server, name in LOCAL_SERVER_NAMES.items()
        ),
        TextLLMProfile("groq", "Groq", "groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", True),
        TextLLMProfile(
            "opencode_go", "OpenCode Go", "opencode_go", "https://opencode.ai/zen/go/v1",
            "OPENCODE_GO_API_KEY", True,
        ),
        TextLLMProfile(
            "opencode_zen", "OpenCode Zen", "opencode_zen", "https://opencode.ai/zen/v1",
            "OPENCODE_ZEN_API_KEY", True,
        ),
    )


def builtin_profile(profile_id: str) -> Optional[TextLLMProfile]:
    for profile in builtin_profiles():
        if profile.id == profile_id:
            return profile
    return None


def normalize_base_url(url: str) -> str:
    """Return a canonical HTTP(S) API URL or raise ValueError."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Base URL is required")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise ValueError("Base URL must use http or https")
    if not parts.netloc:
        raise ValueError("Base URL is missing a host")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def validate_profile_name(name: str) -> str:
    """Return a stripped profile name, or raise ``ValueError``."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("Endpoint name is required")
    if len(cleaned) > MAX_PROFILE_NAME_LEN:
        raise ValueError(
            f"Endpoint name must be {MAX_PROFILE_NAME_LEN} characters or fewer"
        )
    return cleaned


def validate_api_key_env(name: str) -> str:
    """Return a stripped env-var name (possibly empty), or raise ``ValueError``."""
    cleaned = (name or "").strip()
    if not cleaned:
        return ""
    if not _ENV_NAME_RE.match(cleaned):
        raise ValueError(
            "API key variable must be empty or an uppercase identifier "
            "(A–Z, digits, underscore)"
        )
    return cleaned


def new_custom_profile_id() -> str:
    return f"{_CUSTOM_ID_PREFIX}{secrets.token_hex(4)}"


def validate_text_protocol(protocol: str) -> str:
    if protocol not in ("chat", "responses"):
        raise ValueError("Choose Chat Completions or Responses for this endpoint.")
    return protocol


def snapshot_from_profile(profile: TextLLMProfile, model: str = "") -> TextLLMSnapshot:
    """Freeze ``profile``'s connection and, given ``model``, what it is.

    A meeting runs every agent request, re-run and report on the snapshot's
    metadata, so a server the user runs is asked about its models first
    (see :func:`learn_server_models`): off the GUI thread when ``model`` is
    given.
    """
    metadata = profile.model_metadata
    if model:
        from services.ai.text_model_catalog import model_spec

        learn_server_models(profile)
        metadata = {"model": model, **model_spec(profile, model).to_dict()}
    return TextLLMSnapshot(
        profile_id=profile.id,
        name=profile.name,
        kind=profile.kind,
        base_url=profile.base_url,
        api_key_env=profile.api_key_env,
        model_metadata=metadata,
        protocol=profile.protocol,
    )


def _decoded_mapping(raw: Any) -> Optional[Dict[str, Any]]:
    """``raw`` as a dict, decoding a non-blank JSON string first; None otherwise."""
    if isinstance(raw, str) and raw.strip():
        try:
            import json

            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    if not isinstance(raw, dict):
        return None
    return raw


def _saved_api_key_env(api_key_env: Any) -> str:
    if not isinstance(api_key_env, str):
        return ""
    try:
        return validate_api_key_env(api_key_env)
    except ValueError:
        return ""


def _saved_model_metadata(metadata: Any) -> Optional[Dict[str, Any]]:
    if metadata is None:
        return None
    from services.ai.text_model_catalog import spec_from_mapping

    if not isinstance(metadata, dict) or not isinstance(metadata.get("model"), str):
        raise ValueError("Invalid saved text model metadata")
    return {"model": metadata["model"], **spec_from_mapping(metadata).to_dict()}


def snapshot_from_mapping(raw: Any) -> Optional[TextLLMSnapshot]:
    raw = _decoded_mapping(raw)
    if raw is None:
        return None
    profile_id = raw.get("profile_id") or raw.get("id")
    name = raw.get("name")
    kind = raw.get("kind") or PROFILE_KIND_CUSTOM
    base_url = raw.get("base_url")
    api_key_env = raw.get("api_key_env") or ""
    if not isinstance(profile_id, str) or not profile_id.strip():
        return None
    if not isinstance(name, str) or not name.strip():
        name = profile_id
    if kind not in PROFILE_KINDS:
        kind = PROFILE_KIND_CUSTOM
    url = None
    if isinstance(base_url, str) and base_url.strip():
        try:
            url = normalize_base_url(base_url)
        except ValueError:
            return None
    if kind != PROFILE_KIND_OPENAI and not url:
        return None
    api_key_env = _saved_api_key_env(api_key_env)
    metadata = raw.get("model_metadata")
    protocol = validate_text_protocol(raw.get("protocol", "chat"))
    metadata = _saved_model_metadata(metadata)
    return TextLLMSnapshot(
        model_metadata=metadata,
        protocol=protocol,
        profile_id=profile_id.strip(),
        name=name.strip(),
        kind=kind,
        base_url=url,
        api_key_env=api_key_env,
    )


def _load_settings(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if settings is not None:
        return settings
    try:
        from services.settings import settings_manager

        return settings_manager.load_all_settings()
    except Exception:
        logger.warning("Could not load settings for text model profiles", exc_info=True)
        return {}


def _custom_payload(settings: Dict[str, Any]) -> List[Any]:
    from services.settings import SettingsKey

    return SettingsKey.TEXT_LLM_PROFILES.read(settings)


def parse_custom_profile(raw: Any) -> Optional[TextLLMProfile]:
    if not isinstance(raw, dict):
        return None
    profile_id = raw.get("id")
    if not isinstance(profile_id, str) or not profile_id.startswith(
        _CUSTOM_ID_PREFIX
    ):
        return None
    try:
        name = validate_profile_name(str(raw.get("name") or ""))
        base_url = normalize_base_url(str(raw.get("base_url") or ""))
        api_key_env = validate_api_key_env(str(raw.get("api_key_env") or ""))
        protocol = validate_text_protocol(raw.get("protocol", "chat"))
    except ValueError:
        return None
    return TextLLMProfile(
        id=profile_id,
        name=name,
        kind=PROFILE_KIND_CUSTOM,
        base_url=base_url,
        api_key_env=api_key_env,
        builtin=False,
        protocol=protocol,
    )


def list_custom_profiles(
    settings: Optional[Dict[str, Any]] = None,
) -> List[TextLLMProfile]:
    """Return validated custom profiles in persisted order."""
    seen = set()
    profiles: List[TextLLMProfile] = []
    for raw in _custom_payload(_load_settings(settings)):
        profile = parse_custom_profile(raw)
        if profile is None or profile.id in seen:
            continue
        seen.add(profile.id)
        profiles.append(profile)
        if len(profiles) >= MAX_CUSTOM_PROFILES:
            break
    return profiles


def list_profiles(
    settings: Optional[Dict[str, Any]] = None,
) -> List[TextLLMProfile]:
    """Return built-in profiles followed by the user's custom endpoints."""
    settings = _load_settings(settings)
    return [*(_configured_builtin(p, settings) for p in builtin_profiles()), *list_custom_profiles(settings)]


def _local_server_keys(profile_id: str) -> Tuple[str, str]:
    return f"{profile_id}_base_url", f"{profile_id}_api_key_env"


def _configured_builtin(profile: TextLLMProfile, settings: Dict[str, Any]) -> TextLLMProfile:
    default_url = LOCAL_SERVER_DEFAULT_URLS.get(profile.id)
    if default_url is None:
        return profile
    url_key, env_key = _local_server_keys(profile.id)
    try:
        api_key_env = validate_api_key_env(str(settings.get(env_key) or ""))
    except ValueError:
        api_key_env = ""
    try:
        base_url = normalize_base_url(settings.get(url_key) or default_url)
    except (ValueError, AttributeError):
        # A hand-edited address must not take every profile lookup down.
        base_url = normalize_base_url(default_url)
    return replace(profile, base_url=base_url, api_key_env=api_key_env)


def normalize_local_server_url(url: str) -> str:
    """Return a local server's API URL, rejecting embedded secrets.

    A bare host gets the ``/v1`` route every local server serves.
    """
    normalized = normalize_base_url(url)
    parts = urlsplit(normalized)
    if parts.username or parts.password or parts.query:
        raise ValueError("Use a server URL without credentials or query parameters.")
    return normalized if parts.path else normalized + "/v1"


def save_local_server(profile_id: str, url: str, api_key_env: str = "") -> None:
    """Persist one local server preset's URL and optional API key variable."""
    if profile_id not in LOCAL_SERVER_DEFAULT_URLS:
        raise ValueError(f"'{profile_id}' is not a built-in local server.")
    from services.settings import settings_manager

    url_key, env_key = _local_server_keys(profile_id)
    settings_manager.update_settings({
        url_key: normalize_local_server_url(url),
        env_key: validate_api_key_env(api_key_env),
    })


def get_profile(
    profile_id: Optional[str],
    settings: Optional[Dict[str, Any]] = None,
) -> Optional[TextLLMProfile]:
    """Look up a built-in or custom profile by id."""
    if not isinstance(profile_id, str) or not profile_id.strip():
        return None
    profile_id = profile_id.strip()
    builtin = builtin_profile(profile_id)
    if builtin is not None:
        return _configured_builtin(builtin, _load_settings(settings))
    for profile in list_custom_profiles(settings):
        if profile.id == profile_id:
            return profile
    return None


def known_profile_ids(settings: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    return tuple(profile.id for profile in list_profiles(settings))


def custom_profiles_payload(profiles: Sequence[TextLLMProfile]) -> List[Dict[str, str]]:
    payload = []
    for profile in profiles:
        if profile.builtin or profile.kind != PROFILE_KIND_CUSTOM:
            continue
        payload.append({
            "id": profile.id,
            "name": profile.name,
            "base_url": profile.base_url or "",
            "api_key_env": profile.api_key_env,
            "protocol": profile.protocol,
        })
        if len(payload) >= MAX_CUSTOM_PROFILES:
            break
    return payload


def upsert_custom_profile(
    settings: Dict[str, Any],
    *,
    name: str,
    base_url: str,
    api_key_env: str = "",
    profile_id: Optional[str] = None,
    protocol: str | None = None,
) -> TextLLMProfile:
    """Create or replace a validated custom endpoint in mutable settings."""
    from services.settings import SettingsKey

    name = validate_profile_name(name)
    base_url = normalize_base_url(base_url)
    api_key_env = validate_api_key_env(api_key_env)
    existing = list_custom_profiles(settings)
    previous = next((p for p in existing if p.id == profile_id), None)
    protocol = validate_text_protocol(
        protocol if protocol is not None else previous.protocol if previous else "chat"
    )
    if profile_id:
        if get_profile(profile_id, settings) is None or (
            builtin_profile(profile_id) is not None
        ):
            raise ValueError("Cannot edit a built-in endpoint")
        updated = [
            TextLLMProfile(
                id=profile_id,
                name=name,
                kind=PROFILE_KIND_CUSTOM,
                base_url=base_url,
                api_key_env=api_key_env,
                protocol=protocol,
            )
            if profile.id == profile_id else profile
            for profile in existing
        ]
        profile = next(p for p in updated if p.id == profile_id)
    else:
        if len(existing) >= MAX_CUSTOM_PROFILES:
            raise ValueError(
                f"At most {MAX_CUSTOM_PROFILES} custom endpoints can be saved"
            )
        profile = TextLLMProfile(
            id=new_custom_profile_id(),
            name=name,
            kind=PROFILE_KIND_CUSTOM,
            base_url=base_url,
            api_key_env=api_key_env,
            protocol=protocol,
        )
        updated = [*existing, profile]
    settings[SettingsKey.TEXT_LLM_PROFILES] = custom_profiles_payload(updated)
    return profile


def remove_custom_profile(settings: Dict[str, Any], profile_id: str) -> bool:
    """Delete a custom profile, rejecting built-in IDs."""
    from services.settings import SettingsKey

    if builtin_profile(profile_id) is not None:
        raise ValueError("Built-in endpoints cannot be deleted")
    remaining = [
        profile for profile in list_custom_profiles(settings)
        if profile.id != profile_id
    ]
    removed = len(remaining) != len(list_custom_profiles(settings))
    settings[SettingsKey.TEXT_LLM_PROFILES] = custom_profiles_payload(remaining)
    return removed


def profile_display_name(
    profile_id: Optional[str],
    settings: Optional[Dict[str, Any]] = None,
) -> str:
    """User-visible name for a profile id, falling back to the raw id."""
    agent_names = {"claude_code": "Claude Code", "codex": "Codex", "opencode_cli": "OpenCode"}
    if profile_id in agent_names:
        return agent_names[profile_id]
    if profile_id == "remote_host":
        host_name = ""
        if isinstance(settings, dict):
            pairing = settings.get("remote_client_pairing")
            if isinstance(pairing, dict):
                host_name = str(pairing.get("host_name") or "").strip()
        return f"Remote engine ({host_name})" if host_name else "Remote engine"
    profile = get_profile(profile_id, settings)
    if profile is not None:
        return profile.name
    return (profile_id or "").strip()


def default_model_for_profile(profile: TextLLMProfile) -> str:
    if profile.id == OPENROUTER_PROFILE_ID or profile.kind == PROFILE_KIND_OPENROUTER:
        return config.TRANSCRIPT_CLEANUP_OPENROUTER_MODEL
    if profile.id == OPENAI_PROFILE_ID or profile.kind == PROFILE_KIND_OPENAI:
        return config.TRANSCRIPT_CLEANUP_MODEL
    return ""


def lookup_env_value(env_name: str) -> Optional[str]:
    """Resolve one credential by its variable name without logging it.

    Order is the saved key from :mod:`services.credentials`, then the process
    environment, then the ``.env`` file.
    """
    if not env_name:
        return None
    return resolve_credential(env_name)


def resolve_api_key(profile: TextLLMProfile) -> Optional[str]:
    """Return the SDK key for ``profile``, or None when a required key is missing."""
    if not profile.api_key_env:
        return AUTH_FREE_API_KEY
    return lookup_env_value(profile.api_key_env)


def credential_label(profile: TextLLMProfile) -> str:
    """User-facing name of the credential a profile needs."""
    if profile.id == OPENAI_PROFILE_ID:
        return "OpenAI API key"
    if profile.id == OPENROUTER_PROFILE_ID:
        return "OpenRouter API key"
    if profile.builtin:
        return f"{profile.name} API key" if profile.api_key_env else ""
    return profile.api_key_env


def credential_status(profile: TextLLMProfile) -> Tuple[bool, str]:
    """Return ``(available, status_copy)`` for the profile's credential."""
    if not profile.api_key_env:
        return True, "No API key required"
    label = credential_label(profile)
    if lookup_env_value(profile.api_key_env):
        return True, f"{label} found"
    return False, f"Requires {label} — add it in Settings → App → API keys"


def connection_fingerprint(profile: TextLLMProfile) -> Tuple[Any, ...]:
    return (
        profile.id,
        profile.kind,
        profile.base_url,
        profile.api_key_env,
        resolve_api_key(profile),
    )


def provider_headers(profile: TextLLMProfile, session_id: str = "") -> Optional[Dict[str, str]]:
    if profile.kind == PROFILE_KIND_OPENROUTER:
        return dict(_OPENROUTER_HEADERS)
    if profile.kind in ("opencode_go", "opencode_zen"):
        headers = {"User-Agent": "OpenWhisper"}
        if profile.kind == "opencode_go" and session_id:
            headers["x-opencode-session"] = session_id
        return headers
    return None


def create_openai_client(
    profile: TextLLMProfile,
    *,
    timeout: float = 15.0,
    api_key: Optional[str] = None,
    session_id: str = "",
    max_retries: Optional[int] = None,
) -> openai.OpenAI:
    """Build a client, resolving credentials when no explicit key is supplied.

    ``max_retries`` of None keeps the SDK default (two retries).
    """
    key = api_key or resolve_api_key(profile)
    if not key:
        raise RuntimeError(
            f"No API key found for {profile.name} (set {profile.api_key_env})"
        )
    retries = {} if max_retries is None else {"max_retries": max_retries}
    return _openai_class()(
        api_key=key,
        base_url=profile.base_url,
        default_headers=provider_headers(profile, session_id),
        timeout=timeout,
        **retries,
    )


def verify_api_key(
    profile: TextLLMProfile, api_key: str, *, timeout: float = 10.0
) -> Tuple[bool, str]:
    """Make one authenticated request with ``api_key`` and report the outcome.

    Only the HTTP status class reaches the caller. Provider error bodies can
    echo the credential back, so they are never surfaced or logged.
    """
    import httpx
    import openai

    host = "api.openai.com"
    if profile.base_url:
        host = urlsplit(profile.base_url).hostname or "the endpoint"
    if profile.kind == "assemblyai":
        base = (profile.base_url or "https://dictation.assemblyai.com/v1").rstrip("/")
        try:
            # AssemblyAI Dictation authenticates with the raw key (no Bearer prefix)
            # before validating the request body, so an empty POST distinguishes
            # 401/403 auth failures from 400/415/422 missing-audio responses.
            response = httpx.post(
                f"{base}/transcribe",
                headers={"Authorization": api_key},
                timeout=timeout,
            )
        except httpx.RequestError:
            return False, f"Couldn't reach {host}."
        except Exception as exc:
            logger.debug("Key verification failed: %s", type(exc).__name__)
            return False, f"Verification failed ({type(exc).__name__})."
        if response.status_code == 401:
            return False, f"{host} rejected the key (HTTP 401)."
        if response.status_code == 403:
            return False, f"{host} accepted the key but denied access (HTTP 403)."
        if response.status_code in (200, 400, 415, 422):
            return True, f"{host} accepted the key."
        return False, f"{host} answered HTTP {response.status_code}."
    if profile.kind == "cohere":
        # Cohere lists its models on the v1 route only, and that needs the key.
        parts = urlsplit(profile.base_url or "https://api.cohere.com/v2")
        try:
            response = httpx.get(
                f"{parts.scheme}://{parts.netloc}/v1/models",
                params={"page_size": 1},
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
        except httpx.RequestError:
            return False, f"Couldn't reach {host}."
        except Exception as exc:
            logger.debug("Key verification failed: %s", type(exc).__name__)
            return False, f"Verification failed ({type(exc).__name__})."
        if response.status_code == 401:
            return False, f"{host} rejected the key (HTTP 401)."
        if response.status_code == 403:
            return False, f"{host} accepted the key but denied access (HTTP 403)."
        if response.status_code == 200:
            return True, f"{host} accepted the key."
        return False, f"{host} answered HTTP {response.status_code}."
    try:
        if profile.kind == "gemini":
            response = httpx.get(f"{profile.base_url}/models", timeout=timeout,
                                 headers={"x-goog-api-key": api_key})
            if not response.is_success:
                return False, f"{host} answered HTTP {response.status_code}."
            return True, f"{host} accepted the key."
        client = create_openai_client(profile, timeout=timeout, api_key=api_key)
        try:
            if profile.kind == PROFILE_KIND_OPENROUTER:
                # OpenRouter's model catalog is public, so listing it proves
                # nothing about the key; /auth/key requires it.
                client.get("/auth/key", cast_to=httpx.Response)
            else:
                client.models.list()
        finally:
            client.close()
    except openai.AuthenticationError:
        return False, f"{host} rejected the key (HTTP 401)."
    except openai.PermissionDeniedError:
        return False, f"{host} accepted the key but denied access (HTTP 403)."
    except (openai.APIConnectionError, httpx.RequestError):
        return False, f"Couldn't reach {host}."
    except openai.APIStatusError as exc:
        return False, f"{host} answered HTTP {exc.status_code}."
    except Exception as exc:
        logger.debug("Key verification failed: %s", type(exc).__name__)
        return False, f"Verification failed ({type(exc).__name__})."
    if profile.kind in ("opencode_go", "opencode_zen"):
        return True, "Catalog reachable. OpenCode's public catalog cannot verify a key; a model request is required."
    return True, f"{host} accepted the key."


def filter_openai_chat_models(model_ids: Iterable[str]) -> List[str]:
    """Keep only OpenAI model ids usable with the chat completions API."""
    filtered = []
    for model_id in model_ids:
        lowered = model_id.lower()
        if not lowered.startswith(_OPENAI_CHAT_PREFIXES):
            continue
        if any(marker in lowered for marker in _OPENAI_NON_CHAT_MARKERS):
            continue
        filtered.append(model_id)
    return filtered


def list_chat_models(
    profile: TextLLMProfile,
    *,
    api_key: Optional[str] = None,
    sort: Optional[str] = None,
    timeout: float = 15.0,
) -> List[str]:
    """Fetch chat model ids from the profile's ``/models`` endpoint.

    Catalog failure is the caller's problem: the UI still lets the user type
    a model id by hand. A server the user runs is asked what each model is,
    which also records its limits for :func:`model_spec`.

    """
    if profile.self_hosted:
        return discover_server_models(profile, api_key=api_key, timeout=timeout)
    client = create_openai_client(profile, timeout=timeout, api_key=api_key)
    server_sort = (
        profile.kind == PROFILE_KIND_OPENROUTER
        and sort
        and sort != "alphabetical"
    )
    try:
        if server_sort:
            return [model.id for model in client.models.list(extra_query={"sort": sort})]
        model_ids = [model.id for model in client.models.list()]
    finally:
        client.close()
    if profile.kind == PROFILE_KIND_OPENAI:
        model_ids = filter_openai_chat_models(model_ids)
    if profile.kind == "groq":
        model_ids = [m for m in model_ids if not any(x in m.lower() for x in _GROQ_NON_CHAT_MARKERS)]
    return sorted(model_ids)


def discover_server_models(
    profile: TextLLMProfile,
    *,
    api_key: Optional[str] = None,
    timeout: float = 15.0,
) -> List[str]:
    """List a self-hosted server's chat models, recording what it reports.

    A preset names its server; a custom endpoint is identified first.
    """
    from services.ai.local_text_servers import discover_chat_models

    key = api_key or resolve_api_key(profile)
    if not key:
        raise RuntimeError(
            f"No API key found for {profile.name} (set {profile.api_key_env})"
        )
    return discover_chat_models(
        profile.base_url,
        profile.kind if profile.kind in LOCAL_SERVER_PROFILE_IDS else None,
        None if key == AUTH_FREE_API_KEY else key,
        timeout=timeout,
    )


def learn_server_models(
    profile: TextLLMProfile,
    api_key: Optional[str] = None,
    *,
    timeout: float = 3.0,
) -> None:
    """Ask a server the user runs about its models once per session.

    :func:`services.text_model_catalog.model_spec` knows a self-hosted
    model's real context and reasoning control only after
    :func:`discover_server_models`, and a dictation, a fast judgment or a
    meeting can be the first request since launch, before Settings ever
    loaded the catalog. Other endpoints are left alone, and a server that
    will not say keeps the defaults. Makes HTTP requests: never call it on
    the GUI thread.
    """
    if not profile.self_hosted:
        return
    from services.ai.text_model_catalog import server_specs_known

    if server_specs_known(profile.base_url):
        return
    try:
        discover_server_models(profile, api_key=api_key, timeout=timeout)
    except Exception as exc:
        logger.debug("Couldn't read %s's model list: %s", profile.name, type(exc).__name__)


def chat_request_options(profile: TextLLMProfile, reasoning: str = "off") -> dict:
    """Build per-request kwargs for cleanup-style chat calls.

    Only OpenAI and OpenRouter take reasoning from here. Everyone else gets
    ``temperature=0``, and :func:`services.text_generation.generate` adds the
    reasoning control the model's spec says its server accepts.
    """
    if reasoning == "off" or profile.kind not in (PROFILE_KIND_OPENAI, PROFILE_KIND_OPENROUTER):
        return {"temperature": 0}
    if profile.kind == PROFILE_KIND_OPENROUTER:
        return {"extra_body": {"reasoning": {"effort": reasoning}}}
    return {"reasoning_effort": reasoning}


def consent_destination(profile: TextLLMProfile) -> str:
    if profile.is_local:
        host = urlsplit(profile.base_url or "").netloc or "localhost"
        return f"your local server at {host}"
    if profile.kind == PROFILE_KIND_OPENROUTER:
        return "OpenRouter (openrouter.ai)"
    if profile.kind == PROFILE_KIND_OPENAI:
        return "OpenAI (api.openai.com)"
    host = urlsplit(profile.base_url or "").netloc or profile.name
    return f"{profile.name} ({host})"


def destination_is_remote(profile: TextLLMProfile) -> bool:
    return not profile.is_local


def _profile_or_meeting_default(
    provider: Optional[str], settings: Optional[Dict[str, Any]]
) -> TextLLMProfile:
    """Resolve ``provider``, or the meeting endpoint the user has chosen now.

    An endpoint that no longer exists is never swapped for a fixed cloud
    provider: a meeting recorded on a deleted local server would otherwise
    send its transcript somewhere the user never picked.
    """
    profile = get_profile(provider, settings)
    if profile is not None:
        return profile
    from services.settings import resolve_meeting_llm_profile

    return resolve_meeting_llm_profile(_load_settings(settings))


def snapshot_from_meeting(
    meeting: Optional[Dict[str, Any]],
    settings: Optional[Dict[str, Any]] = None,
    *,
    fallback_provider: str = OPENROUTER_PROFILE_ID,
) -> TextLLMSnapshot:
    """Resolve the endpoint snapshot stored on a meeting row.

    Prefers the persisted ``agent_endpoint_json`` snapshot so deleted or
    renamed custom profiles can still be retried. Older rows reconstruct a
    built-in snapshot from ``agent_provider``; rows that predate it were
    all recorded on ``fallback_provider``.
    """
    meeting = meeting or {}
    snapshot = snapshot_from_mapping(meeting.get("agent_endpoint_json"))
    if snapshot is not None:
        return snapshot
    provider = meeting.get("agent_provider") or fallback_provider
    return snapshot_from_profile(_profile_or_meeting_default(provider, settings))


def profile_from_agent_config(
    provider: str,
    endpoint: Optional[Any] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> TextLLMProfile:
    """Resolve a live profile, preferring the meeting's persisted snapshot."""
    snapshot = snapshot_from_mapping(endpoint)
    if snapshot is not None:
        return snapshot.to_profile()
    return _profile_or_meeting_default(provider, settings)
