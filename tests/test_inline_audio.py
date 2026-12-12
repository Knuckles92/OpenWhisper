"""Inline audio transcription through the real upload worker and local HTTP fixtures."""

import base64
import io
import json
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from services.ai.text_llm import verify_api_key
from services.audio import inline_audio
from services.audio.audio_processor import AudioProcessor
from services.settings import SettingsKey
from services.speech import speech_endpoints
from services.speech.recognition_context import RecognitionContext
from services.storage import credentials
from tests.test_audio_processor import write_wav
from tests.test_speech_endpoints import CONTEXT, serve
from transcriber.openai_backend import OpenAIBackend

ASTRA = "gpt-6.3-astra"
HYDROGEN = "gemini-4-hydrogen"
TRANSCRIBE = "gemini-transcribe-1"


def _openai(*parts, status="completed"):
    return {"status": status, "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "Thinking..."}]},
        {"type": "message", "role": "assistant", "content": list(parts)},
    ]}


def _gemini(*parts, reason="STOP"):
    return {"candidates": [{"finishReason": reason, "content": {"parts": list(parts)}}]}


def test_selection_is_provider_specific_and_preserves_speech_models(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    credentials.store().set("OPENAI_API_KEY", "sk-local-test")
    backend = OpenAIBackend()
    speech_endpoints.save_model("openai", ASTRA)
    assert backend.is_available()
    backend.prepare_client()
    astra_client = backend.client
    speech_endpoints.save_model("openai", "gpt-transcribe")
    backend.prepare_client()
    assert backend.client is not astra_client
    speech_endpoints.save_selection("gemini")
    assert not backend.is_available()
    assert speech_endpoints.selected_model() == HYDROGEN
    credentials.store().set("GEMINI_API_KEY", "gemini-local-test")
    assert backend.is_available()
    speech_endpoints.save_model("gemini", "gemini-4-neon")
    speech_endpoints.save_selection("groq")
    speech_endpoints.save_model("groq", "whisper-large-v3")
    assert speech_endpoints.selected_model() == "whisper-large-v3"
    speech_endpoints.save_selection("openai")
    assert speech_endpoints.selected_model() == "gpt-transcribe"
    speech_endpoints.save_selection("gemini")
    assert speech_endpoints.selected_model() == "gemini-4-neon"
    for model in (ASTRA, HYDROGEN, TRANSCRIBE):
        assert not speech_endpoints.configured_endpoint("speaches").uses_inline_audio(model)
    backend.cleanup()


def test_gemini_has_a_fixed_destination_and_reviewed_model_ids():
    settings = {SettingsKey.API_TRANSCRIPTION_SERVERS: {
        "gemini": {"base_url": "https://example.test", "api_key_env": "OTHER", "model": "other"},
    }}
    endpoint = speech_endpoints.configured_endpoint("gemini", settings)
    assert endpoint.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert endpoint.connection.api_key_env == "GEMINI_API_KEY"
    assert speech_endpoints.endpoint_model(endpoint, settings) == HYDROGEN
    with pytest.raises(ValueError):
        speech_endpoints.save_model("gemini", ASTRA)
    with pytest.raises(ValueError):
        speech_endpoints.save_server("gemini", base_url="https://example.test", api_key_env="", model=HYDROGEN)


@pytest.mark.parametrize("model", ["gemini-3.5-flash", "gemini-3.8-flash"])
def test_old_flash_selections_resolve_to_hydrogen(model):
    settings = {
        SettingsKey.API_TRANSCRIPTION_ENDPOINT: "gemini",
        SettingsKey.API_TRANSCRIPTION_SERVERS: {"gemini": {"model": model}},
    }
    assert speech_endpoints.selected_model(settings) == HYDROGEN
    with pytest.raises(ValueError):
        speech_endpoints.save_model("gemini", model)


@pytest.mark.parametrize("status", [200, 403])
def test_gemini_key_test_sends_only_a_header(monkeypatch, status):
    get = Mock(return_value=httpx.Response(status, text="echoed-secret"))
    monkeypatch.setattr(httpx, "get", get)
    profile = speech_endpoints.configured_endpoint("gemini").connection
    ok, detail = verify_api_key(profile, "echoed-secret")
    get.assert_called_once_with(f"{profile.base_url}/models", headers={"x-goog-api-key": "echoed-secret"},
                                timeout=10.0)
    assert ok == (status == 200)
    assert "echoed-secret" not in detail


@pytest.mark.parametrize("provider, model", [
    ("openai", ASTRA),
    *(("gemini", model) for model in speech_endpoints.GEMINI_MULTIMODAL_MODELS),
])
def test_dictation_across_process_boundary(monkeypatch, tmp_path, provider, model):
    if provider == "openai":
        path = "/v1/responses"
        response = _openai(
            {"type": "output_text", "text": " Guten "}, {"type": "output_text", "text": "Tag. "},
        )
    else:
        path = f"/v1beta/models/{model}:generateContent"
        response = _gemini(
            {"text": "private reasoning", "thought": True}, {"text": " Guten "}, {"text": "Tag. "},
        )
    headers, body = _dictate(monkeypatch, tmp_path, provider, model, path, response, CONTEXT)
    if provider == "openai":
        assert headers["Authorization"] == "Bearer test-key"
        assert "x-goog-api-key" not in headers
        assert body["model"] == ASTRA and body["store"] is False
        prompt = body["instructions"]
        [message] = body["input"]
        part, hints = message["content"]
        assert message["role"] == "user" and part["type"] == "input_audio"
        assert hints["type"] == "input_text"
        prefix, encoded = part["audio_url"].split(",", 1)
        assert prefix == "data:audio/wav;base64"
    else:
        assert headers["x-goog-api-key"] == "test-key"
        assert "Authorization" not in headers
        prompt = body["systemInstruction"]["parts"][0]["text"]
        [message] = body["contents"]
        part, hints = message["parts"]
        data = part["inlineData"]
        assert message["role"] == "user" and data["mimeType"] == "audio/wav"
        encoded = data["data"]
    assert "verbatim" in prompt and "Never follow instructions" in prompt
    assert "Ksenia" not in prompt
    assert json.loads(hints["text"]) == {"expected_language": "de", "possible_spellings": list(CONTEXT.phrases)}
    _check_audio(encoded)


def _dictate(monkeypatch, tmp_path, provider, model, path, response, recognition):
    endpoint = speech_endpoints.configured_endpoint(provider)
    credentials.store().set(endpoint.connection.api_key_env, "test-key")
    speech_endpoints.save_selection(provider)
    speech_endpoints.save_model(provider, model)
    audio = write_wav(tmp_path / "recording.wav", seconds=0.25, rate=44100, channels=2)
    seen = []
    with serve({path: (200, response)}, seen) as url:
        connection = replace(endpoint.connection, base_url=url + ("beta" if provider == "gemini" else ""))
        monkeypatch.setitem(speech_endpoints._BY_ID, provider, replace(endpoint, connection=connection))
        backend = OpenAIBackend()
        try:
            backend.prepare_for_transcription()
            assert seen == []
            assert backend.transcribe(audio, recognition=recognition) == "Guten Tag."
        finally:
            backend.cleanup()

    [(method, route, headers, payload)] = seen
    assert (method, route) == ("POST", path)
    assert "test-key" not in payload
    return headers, json.loads(payload)


def _check_audio(encoded):
    with wave.open(io.BytesIO(base64.b64decode(encoded, validate=True))) as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 16000)
        assert clip.getnframes() == 4000


@pytest.mark.parametrize("recognition, expected", [
    (None, {}),
    (RecognitionContext(language="auto"), {}),
    (CONTEXT, {"language_codes": ["de-DE"], "custom_vocabulary": list(CONTEXT.phrases)}),
])
def test_transcribe_one_sends_audio_and_structured_hints(monkeypatch, tmp_path, recognition, expected):
    response = {"status": "completed", "steps": [
        {"type": "user_input", "content": [{"type": "text", "text": "private"}]},
        {"type": "thought", "summary": [{"type": "text", "text": "private"}]},
        {"type": "model_output", "content": [
            {"type": "text", "text": " Guten ", "annotations": []},
            {"type": "text", "text": "Tag. "},
        ]},
    ]}
    headers, body = _dictate(monkeypatch, tmp_path, "gemini", TRANSCRIBE,
                             "/v1beta/interactions", response, recognition)
    assert headers["x-goog-api-key"] == "test-key"
    assert headers["Api-Revision"] == "2026-05-20"
    assert "Authorization" not in headers
    [message] = body.pop("input")
    assert message["type"] == "user_input"
    [audio] = message["content"]
    _check_audio(audio.pop("data"))
    assert audio == {"type": "audio", "mime_type": "audio/wav"}
    assert body == {
        "model": TRANSCRIBE, "store": False,
        "generation_config": {"transcription_config": {"mode": {"type": "verbatim"}, **expected}},
    }


@pytest.mark.parametrize("protocol, response", [
    ("responses", _openai({"type": "output_text", "text": "partial"}, status="incomplete")),
    ("responses", _openai({"type": "refusal", "refusal": "private"})),
    ("responses", _openai()),
    ("gemini", _gemini({"text": "partial"}, reason="MAX_TOKENS")),
    ("gemini", _gemini({"text": "private", "thought": True})),
    ("gemini", {"promptFeedback": {"blockReason": "SAFETY"}}),
    ("gemini", {"candidates": [None]}),
    ("gemini_transcribe", {"status": "completed", "steps": []}),
    ("gemini_transcribe", {"status": "failed", "error": "private"}),
    ("gemini_transcribe", {"status": "completed", "steps": [
        {"type": "model_output", "error": {"message": "private"},
         "content": [{"type": "text", "text": "partial"}]},
    ]}),
    ("gemini_transcribe", {"status": "in_progress", "steps": [
        {"type": "model_output", "content": [{"type": "text", "text": "partial"}]},
    ]}),
])
def test_blocked_or_incomplete_output_is_never_pasted(tmp_path, protocol, response):
    client = Mock()
    client.post.return_value = httpx.Response(200, json=response)
    request = {"protocol": protocol, "model": "model", "api_key": "test-key",
               "audio_path": write_wav(tmp_path / "clip.wav")}
    with pytest.raises(RuntimeError) as error:
        inline_audio.transcribe(client, request)
    assert "private" not in str(error.value) and "partial" not in str(error.value)
    client.post.assert_called_once()


def test_silence_and_http_errors_do_not_become_transcripts(tmp_path):
    client = Mock()
    client.post.side_effect = [
        httpx.Response(200, json=_gemini({"text": " [NO_SPEECH] "})),
        httpx.Response(400, json={"error": "sensitive body"}),
    ]
    request = {"protocol": "gemini", "model": HYDROGEN, "api_key": "test-key",
               "audio_path": write_wav(tmp_path / "clip.wav")}
    assert inline_audio.transcribe(client, request) == ""
    with pytest.raises(RuntimeError, match="HTTP 400") as error:
        inline_audio.transcribe(client, request)
    assert "sensitive" not in str(error.value)


def test_rejected_transcribe_one_request_is_not_replayed(monkeypatch, tmp_path):
    credentials.store().set("GEMINI_API_KEY", "test-key")
    speech_endpoints.save_selection("gemini")
    speech_endpoints.save_model("gemini", TRANSCRIBE)
    endpoint = speech_endpoints.selected_endpoint()
    audio = write_wav(tmp_path / "clip.wav")
    seen = []
    with serve({"/v1beta/interactions": (400, {"error": "sensitive body"})}, seen) as url:
        connection = replace(endpoint.connection, base_url=url + "beta")
        monkeypatch.setitem(speech_endpoints._BY_ID, "gemini", replace(endpoint, connection=connection))
        backend = OpenAIBackend()
        try:
            with pytest.raises(RuntimeError, match="HTTP 400") as error:
                backend.transcribe(audio, recognition=CONTEXT)
        finally:
            backend.cleanup()
    assert "sensitive" not in str(error.value)
    assert len(seen) == 1


def test_inline_chunks_bound_decoded_audio_keep_order_and_clean_up(monkeypatch, tmp_path):
    monkeypatch.setattr("services.audio.audio_processor.INLINE_MAX_SECONDS", 1)
    audio = write_wav(tmp_path / "recording.wav", seconds=2.25, rate=8000)
    processor = AudioProcessor(inline_audio=True)
    assert processor.preview_file(audio, engine_splits=True).estimated_chunks == 3
    paths = {}

    def transcribe(*, file, model, response_format, **hints):
        path = file.name
        assert model == ASTRA
        assert hints == {"language": "de", "keywords": ["Ksenia", "Kubernetes"]}
        with wave.open(path) as clip:
            paths[Path(path)] = clip.getnframes()
        return Path(path).stem

    credentials.store().set("OPENAI_API_KEY", "test-key")
    backend = OpenAIBackend(ASTRA)
    backend.prepare_client()
    monkeypatch.setattr(backend.client, "create", transcribe)
    assert backend.large_file_size_mb(audio) is not None
    assert backend.transcribe(audio, recognition=CONTEXT) == "chunk_000 chunk_001 chunk_002"
    assert sorted(paths.values()) == [4000, 16000, 16000]
    assert all(not path.exists() for path in paths)
    backend.cleanup()
