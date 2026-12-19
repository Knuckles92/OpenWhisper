"""Cohere's Audio Transcriptions API as an API transcription server."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.audio import isolated_worker
from services.audio.isolated import IsolatedOpenAIClient
from services.settings import SettingsKey, settings_manager
from services.speech import speech_endpoints
from services.speech.recognition_context import RecognitionContext
from services.speech.speech_endpoints import (
    COHERE_ENDPOINT_ID,
    COHERE_MODEL,
    COHERE_NANO_MODEL,
    configured_endpoint,
)
from services.storage import credentials
from tests.test_openai_backend import make_backend
from tests.test_speech_endpoints import serve
from transcriber.openai_backend import OpenAIBackend, request_fields, transcription_hints

ROUTE = "/v2/audio/transcriptions"
CONTEXT = RecognitionContext(language="de-DE", phrases=("Ksenia", "Kubernetes"))


def _v2(url: str) -> str:
    """``serve`` hands out a /v1 address; Cohere's API lives under /v2."""
    return url.removesuffix("/v1") + "/v2"


def _clip(tmp_path, name="clip.wav"):
    audio = tmp_path / name
    audio.write_bytes(b"RIFF" + b"0" * 64)
    return audio


@pytest.fixture
def local_cohere(monkeypatch):
    """Point the Cohere preset at a localhost server and give it a key."""
    def use(url):
        preset = configured_endpoint(COHERE_ENDPOINT_ID)
        local = replace(preset, connection=replace(preset.connection, base_url=_v2(url)))
        monkeypatch.setitem(speech_endpoints._BY_ID, COHERE_ENDPOINT_ID, local)
        credentials.store().set("COHERE_API_KEY", "co-live-key")
        speech_endpoints.save_selection(COHERE_ENDPOINT_ID)
        return local
    return use


# --- the preset ----------------------------------------------------------------

def test_cohere_is_a_hosted_server_with_both_transcribe_2_models():
    endpoint = configured_endpoint(COHERE_ENDPOINT_ID)
    assert (endpoint.name, endpoint.base_url, endpoint.configurable) == (
        "Cohere", "https://api.cohere.com/v2", False,
    )
    assert endpoint.is_cohere and endpoint.transcript_styles
    assert not (endpoint.is_openai or endpoint.is_assemblyai or endpoint.is_local or endpoint.self_hosted)
    assert endpoint.timeout_s == speech_endpoints.HOSTED_TIMEOUT_S
    assert endpoint.connection.api_key_env == "COHERE_API_KEY"
    assert speech_endpoints.list_models(endpoint) == [COHERE_MODEL, COHERE_NANO_MODEL] == [
        "cohere-transcribe-2.0", "cohere-transcribe-2.0-nano",
    ]
    assert speech_endpoints.model_label(endpoint, COHERE_MODEL) == "Transcribe 2"
    assert speech_endpoints.model_label(endpoint, COHERE_NANO_MODEL) == "Transcribe 2 Nano"
    assert speech_endpoints.endpoint_model(endpoint) == COHERE_MODEL
    assert COHERE_ENDPOINT_ID in speech_endpoints.ENDPOINT_IDS


def test_only_its_known_models_are_saved_and_its_address_is_fixed():
    speech_endpoints.save_model(COHERE_ENDPOINT_ID, COHERE_NANO_MODEL)
    assert speech_endpoints.endpoint_model(configured_endpoint(COHERE_ENDPOINT_ID)) == COHERE_NANO_MODEL
    # The earlier Cohere models take neither detection nor a clean transcript.
    with pytest.raises(ValueError, match="no transcription model"):
        speech_endpoints.save_model(COHERE_ENDPOINT_ID, "cohere-transcribe-03-2026")
    with pytest.raises(ValueError, match="can't be edited"):
        speech_endpoints.save_server(
            COHERE_ENDPOINT_ID, base_url="http://127.0.0.1:1/v2", api_key_env="", model=COHERE_MODEL,
        )


def test_it_says_where_audio_goes_and_which_key_it_sends():
    endpoint = configured_endpoint(COHERE_ENDPOINT_ID)
    assert speech_endpoints.destination(endpoint) == "Cohere (api.cohere.com)"
    assert speech_endpoints.audio_destination_sentence(endpoint) == (
        "Audio is uploaded to Cohere (api.cohere.com)."
    )
    assert ("COHERE_API_KEY", "Cohere") in speech_endpoints.credential_owners()
    assert speech_endpoints.api_key(endpoint) is None
    credentials.store().set("COHERE_API_KEY", "co-test")
    assert speech_endpoints.api_key(endpoint) == "co-test"


@pytest.mark.parametrize(("name", "taken"), [
    ("a.wav", True), ("a.MP3", True), ("a.flac", True), ("a.ogg", True), ("a.mpga", True),
    ("a.mpeg", True), ("a.m4a", False), ("a.wma", False), ("a.webm", False), ("recording", False),
])
def test_only_the_documented_file_types_go_as_they_are(name, taken):
    assert configured_endpoint(COHERE_ENDPOINT_ID).takes_file(name) is taken
    # Servers that name no list are sent every file unchanged, as before.
    assert configured_endpoint("openai").takes_file(name)
    assert configured_endpoint("groq").takes_file(name)


# --- what a request carries -------------------------------------------------------

@pytest.mark.parametrize(("language", "sent"), [
    ("", "auto"), ("auto", "auto"), ("de-DE", "de"), ("ja", "ja"), ("ru", "auto"), ("uk", "auto"),
])
def test_every_request_names_a_language_the_model_has_or_asks_it_to_detect(language, sent):
    cohere = configured_endpoint(COHERE_ENDPOINT_ID)
    context = RecognitionContext(language=language, phrases=("Ksenia",))
    assert request_fields(cohere, context) == {"language": sent, "transcript_mode": "clean"}
    # Cohere takes no vocabulary, so nothing is a hint that could be dropped.
    assert transcription_hints(cohere, COHERE_MODEL, context) == {}


def test_without_a_context_the_language_is_detected():
    assert request_fields(configured_endpoint(COHERE_ENDPOINT_ID), None) == {
        "language": "auto", "transcript_mode": "clean",
    }


def test_the_clean_style_is_sent_as_the_transcript_mode():
    cohere = configured_endpoint(COHERE_ENDPOINT_ID)
    settings_manager.save_setting(SettingsKey.TRANSCRIPT_STYLE, "clean")
    assert request_fields(cohere, CONTEXT) == {"language": "de", "transcript_mode": "clean"}
    # Verbatim is the model's own default and is left unsaid.
    settings_manager.save_setting(SettingsKey.TRANSCRIPT_STYLE, "verbatim")
    assert request_fields(cohere, CONTEXT) == {"language": "de"}


def test_other_servers_have_no_required_fields():
    settings_manager.save_setting(SettingsKey.TRANSCRIPT_STYLE, "clean")
    for endpoint_id in ("openai", "groq", "assemblyai", "speaches", "whisper_cpp"):
        assert request_fields(configured_endpoint(endpoint_id), CONTEXT) == {}


# --- the upload ---------------------------------------------------------------------

def test_the_worker_posts_cohere_documented_form(tmp_path):
    seen = []
    audio = _clip(tmp_path)
    with serve({ROUTE: (200, {"text": " So, I think we should ship it on Monday. "})}, seen) as url:
        request = {"api_key": "co-secret", "base_url": _v2(url), "audio_path": str(audio),
                   "model": COHERE_MODEL, "read_timeout": 90.0}
        chosen = isolated_worker.cohere_transcribe(
            {**request, "language": "de", "transcript_mode": "clean"})
        plain = isolated_worker.cohere_transcribe(request)

    assert chosen == plain == {"text": " So, I think we should ship it on Monday. "}
    method, path, headers, body = seen[0]
    assert (method, path) == ("POST", ROUTE)
    assert headers["Authorization"] == "Bearer co-secret"
    assert 'name="model"\r\n\r\ncohere-transcribe-2.0\r\n' in body
    assert 'name="language"\r\n\r\nde\r\n' in body
    assert 'name="transcript_mode"\r\n\r\nclean\r\n' in body
    assert 'name="file"; filename="clip.wav"' in body and "Content-Type: audio/wav" in body
    # The language is required, so a request without one asks for detection.
    assert 'name="language"\r\n\r\nauto\r\n' in seen[1][3]
    for body in (seen[0][3], seen[1][3]):
        assert 'name="prompt"' not in body and 'name="response_format"' not in body
    assert 'name="transcript_mode"' not in seen[1][3]


def test_the_worker_uses_coheres_address_when_given_none(monkeypatch, tmp_path):
    import httpx

    posted = {}

    class Client:
        def __init__(self, **_options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, url, **options):
            posted["url"] = url
            return SimpleNamespace(status_code=200, json=lambda: {"text": "ok"})

    monkeypatch.setattr(httpx, "Client", Client)
    result = isolated_worker.cohere_transcribe({
        "api_key": "k", "audio_path": str(_clip(tmp_path)), "model": COHERE_NANO_MODEL,
        "read_timeout": 90.0,
    })
    assert result == {"text": "ok"}
    assert posted["url"] == "https://api.cohere.com/v2/audio/transcriptions"


@pytest.mark.parametrize(("status", "payload", "expected"), [
    (400, {"id": "x", "message": "language 'xx' is not supported"}, "language 'xx' is not supported"),
    (429, {"message": "Too many requests"}, "Too many requests"),
    (500, "not json", "HTTP 500"),
])
def test_the_worker_reports_coheres_error_message_and_status(tmp_path, status, payload, expected):
    with serve({ROUTE: (status, payload)}) as url:
        with pytest.raises(isolated_worker._CohereStatusError) as raised:
            isolated_worker.cohere_transcribe({
                "api_key": "k", "base_url": _v2(url), "audio_path": str(_clip(tmp_path)),
                "model": COHERE_MODEL, "read_timeout": 90.0,
            })
    assert raised.value.status_code == status
    assert expected in str(raised.value)


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_is_reported_without_coheres_text(tmp_path, status):
    # Cohere's answer quotes the end of the key it refused.
    payload = {"message": "Incorrect API key provided: ************9fQz."}
    with serve({ROUTE: (status, payload)}) as url:
        with pytest.raises(isolated_worker._CohereStatusError) as raised:
            isolated_worker.cohere_transcribe({
                "api_key": "co-secret-9fQz", "base_url": _v2(url),
                "audio_path": str(_clip(tmp_path)), "model": COHERE_MODEL, "read_timeout": 90.0,
            })
    assert str(raised.value) == f"Cohere rejected the API key (HTTP {status})."
    assert raised.value.status_code == status


def test_the_client_sends_cohere_only_its_own_fields(tmp_path):
    client = IsolatedOpenAIClient("k", "https://api.cohere.com/v2", protocol="cohere")
    sent = {}

    class Worker:
        def request(self, op, **fields):
            sent.update(op=op, **fields)
            return {"text": "ok"}

        def close(self):
            pass

    client._upload_worker = lambda: Worker()
    with open(_clip(tmp_path), "rb") as audio:
        assert client.create(
            model=COHERE_MODEL, file=audio, response_format="json", language="auto",
            transcript_mode="clean", prompt="Ksenia.", keywords=["Ksenia"],
        ) == "ok"
    assert sent["op"] == "cohere_transcribe"
    assert (sent["language"], sent["transcript_mode"], sent["model"]) == ("auto", "clean", COHERE_MODEL)
    assert not {"prompt", "keywords", "response_format"} & set(sent)
    # Nothing is warmed for it: the warm-up builds an OpenAI SDK client.
    client.warm()
    assert client._standby is None


def test_a_dictation_reaches_cohere_with_its_language_and_style(local_cohere, tmp_path):
    """Real worker process, real httpx, a localhost server shaped like Cohere's."""
    seen = []
    with serve({ROUTE: (200, {"text": " Hallo Welt. "})}, seen) as url:
        local_cohere(url)
        settings_manager.save_setting(SettingsKey.TRANSCRIPT_STYLE, "clean")
        backend = OpenAIBackend("api")
        try:
            assert backend.is_available()
            assert backend.transcribe(str(_clip(tmp_path, "dictation.wav")), recognition=CONTEXT) == "Hallo Welt."
            assert backend.name == "Cohere (cohere-transcribe-2.0)"
        finally:
            backend.cleanup()
    (request,) = seen
    assert request[1] == ROUTE
    assert request[2]["Authorization"] == "Bearer co-live-key"
    assert 'name="language"\r\n\r\nde\r\n' in request[3]
    assert 'name="transcript_mode"\r\n\r\nclean\r\n' in request[3]
    assert "Ksenia" not in request[3]


def test_a_rejected_request_is_not_sent_again_without_its_language(local_cohere, tmp_path):
    seen = []
    with serve({ROUTE: (400, {"message": "audio is too short"})}, seen) as url:
        local_cohere(url)
        backend = OpenAIBackend("api")
        try:
            with pytest.raises(Exception, match="audio is too short") as raised:
                backend.transcribe(str(_clip(tmp_path)), recognition=CONTEXT)
        finally:
            backend.cleanup()
    assert getattr(raised.value, "status_code", None) == 400
    assert len(seen) == 1


def test_a_file_type_cohere_refuses_is_uploaded_as_wav(monkeypatch, tmp_path):
    from services.audio.audio_processor import audio_processor

    calls = []

    class Transcriptions:
        def create(self, **kwargs):
            # Chunks upload side by side, so the reply names its own file.
            name = Path(kwargs["file"].name).name
            calls.append({**kwargs, "file": name})
            return SimpleNamespace(text=f"<{name}>")

    credentials.store().set("COHERE_API_KEY", "co-test")
    backend = make_backend(Transcriptions(), "api")
    speech_endpoints.save_selection(COHERE_ENDPOINT_ID)
    chunks = [str(_clip(tmp_path, f"chunk_{index:03d}.wav")) for index in range(2)]
    split = Mock(return_value=chunks)
    monkeypatch.setattr(audio_processor, "split_audio_file", split)
    monkeypatch.setattr(audio_processor, "cleanup_temp_files", lambda *_args, **_options: None)

    memo = tmp_path / "memo.m4a"
    memo.write_bytes(b"\x00" * 64)
    assert backend.transcribe(str(memo)) == "<chunk_000.wav> <chunk_001.wav>"
    assert split.call_args.args[0] == str(memo)
    assert sorted(call["file"] for call in calls) == ["chunk_000.wav", "chunk_001.wav"]
    assert {(call["model"], call["language"]) for call in calls} == {(COHERE_MODEL, "auto")}

    # A type it takes goes as it is.
    calls.clear()
    split.reset_mock()
    assert backend.transcribe(str(_clip(tmp_path, "memo.mp3"))) == "<memo.mp3>"
    split.assert_not_called()
    assert [call["file"] for call in calls] == ["memo.mp3"]


def test_other_servers_still_get_an_m4a_unchanged(monkeypatch, tmp_path):
    from services.audio.audio_processor import audio_processor

    calls = []

    class Transcriptions:
        def create(self, **kwargs):
            calls.append(Path(kwargs["file"].name).name)
            return "text"

    backend = make_backend(Transcriptions(), "api")
    split = Mock()
    monkeypatch.setattr(audio_processor, "split_audio_file", split)
    memo = tmp_path / "memo.m4a"
    memo.write_bytes(b"\x00" * 64)
    assert backend.transcribe(str(memo)) == "text"
    assert calls == ["memo.m4a"]
    split.assert_not_called()


# --- the key --------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "expected_ok", "fragment"), [
    (200, True, "accepted the key"),
    (401, False, "rejected the key (HTTP 401)"),
    (403, False, "denied access (HTTP 403)"),
    (503, False, "answered HTTP 503"),
])
def test_a_key_is_checked_against_coheres_model_list(status, expected_ok, fragment):
    from services.ai.text_llm import verify_api_key

    seen = []
    with serve({"/v1/models?page_size=1": (status, {"message": "should-not-leak"})}, seen) as url:
        profile = replace(configured_endpoint(COHERE_ENDPOINT_ID).connection, base_url=_v2(url))
        ok, detail = verify_api_key(profile, "co-test-key")
    assert ok is expected_ok
    assert fragment in detail and "should-not-leak" not in detail
    method, path, headers, _body = seen[0]
    assert (method, path) == ("GET", "/v1/models?page_size=1")
    assert headers["Authorization"] == "Bearer co-test-key"


# --- the fields ---------------------------------------------------------------------------

def _items(combo):
    return [combo.itemData(index) for index in range(combo.count())]


def _choose(combo, data):
    combo.setCurrentIndex(combo.findData(data))


def test_picking_cohere_shows_its_models_and_a_style_field():
    from ui_qt.widgets.speech_server_controls import SpeechServerControls

    controls = SpeechServerControls()
    try:
        assert controls.style_field.isHidden()
        _choose(controls.server_combo, COHERE_ENDPOINT_ID)
        assert settings_manager.get(SettingsKey.API_TRANSCRIPTION_ENDPOINT) == COHERE_ENDPOINT_ID
        assert _items(controls.model_combo) == [COHERE_MODEL, COHERE_NANO_MODEL]
        assert [controls.model_combo.itemText(index) for index in range(2)] == [
            "Transcribe 2", "Transcribe 2 Nano",
        ]
        assert "uploaded to Cohere (api.cohere.com)" in controls.server_combo.toolTip()
        assert not controls.style_field.isHidden()
        assert controls.style_combo.currentData() == "clean"

        changed = Mock()
        controls.changed.connect(changed)
        _choose(controls.style_combo, "verbatim")
        assert settings_manager.get(SettingsKey.TRANSCRIPT_STYLE) == "verbatim"
        # A style is read by each upload; the server and model did not change.
        changed.assert_not_called()
        _choose(controls.model_combo, COHERE_NANO_MODEL)
        assert speech_endpoints.selected_model() == COHERE_NANO_MODEL
        changed.assert_called_once_with()

        _choose(controls.server_combo, "groq")
        assert controls.style_field.isHidden()
        _choose(controls.server_combo, COHERE_ENDPOINT_ID)
        assert controls.style_combo.currentData() == "verbatim"
        assert controls.model_combo.currentData() == COHERE_NANO_MODEL
    finally:
        controls.close()
