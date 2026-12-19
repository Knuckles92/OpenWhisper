"""Cohere Transcribe 2 on transcribe.cpp: catalog, runtime, worker engine, styles, UI."""
import array
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from config import config
from services.local_asr import cache, catalog, custom, gguf_meta, transcribe_engine, worker
from services.local_asr.languages import (
    COHERE_LANGUAGES,
    LANGUAGE_LABELS,
    PRESET_LANGUAGES,
    cohere_language_code,
    language_choices,
    model_language_choices,
    selected_language,
)
from services.runtime.streaming import (
    PREVIEW_UNAVAILABLE_STATUS,
    StreamingRuntime,
    preview_unavailable_reason,
)
from services.settings import SettingsKey, SettingsManager, TranscriptStyle, settings_manager
from services.speech import dictation_language
from services.speech.model_catalog import MODEL_CATALOG
from services.update import components
from tests.test_model_interchange_and_import import _write_gguf
from transcriber.optional_backend import LocalSpeechBackend

NANO = "cohere-transcribe-2.0-nano"
BIG = "cohere-transcribe-2.0"
BACKEND = "cohere_transcribe"
SLOW_REASON = "Live preview needs a faster model than Cohere Transcribe 2, such as Cohere Transcribe 2 Nano"


def _on_linux():
    return patch.object(components, "current_platform_tag", return_value="linux_x86_64")


# --- catalog ---------------------------------------------------------------

@pytest.mark.parametrize(("key", "label"), [
    (NANO, "Cohere Transcribe 2 Nano"), (BIG, "Cohere Transcribe 2"),
])
def test_both_models_are_multilingual_meeting_models_on_the_transcribe_runtime(key, label):
    model = catalog.MODELS[key]
    assert (model.backend, model.family, model.label, model.license) == (
        BACKEND, "cohere", label, "Apache-2.0",
    )
    assert model.platforms == ("win_amd64", "linux_x86_64")
    assert model.language_codes == COHERE_LANGUAGES
    assert model.meeting and model.transcript_styles and model.warmup and model.incremental
    # Neither model uses streaming or the optional VAD gate.
    assert not (model.streaming or model.stream_final or model.native_stream_preview or model.vad_gate)
    assert not catalog.is_english_only_model(model)
    assert catalog.model_runtime_label(key) == "transcribe.cpp"
    assert catalog.model_supported_here(key, "linux_x86_64")
    assert catalog.model_supported_here(key, "win_amd64")
    assert not catalog.model_supported_here(key, "darwin_arm64")


def test_the_engine_is_registered_everywhere_an_engine_is_listed():
    assert catalog.BACKENDS[BACKEND] == "Cohere Transcribe"
    assert catalog.DEFAULT_MODELS[BACKEND] == NANO
    assert config.MODEL_VALUE_MAP["Cohere Transcribe"] == BACKEND
    assert "Cohere Transcribe" in config.MODEL_CHOICES
    assert catalog.family_of(BACKEND) == catalog.family_of(BIG) == "cohere"
    assert catalog.backends_in_family("cohere") == (BACKEND,)
    assert catalog.uses_transcribe_cpp(BACKEND)
    for device in ("auto", "cpu", "cuda"):
        assert catalog.runtime_id(BACKEND, device) == catalog.TRANSCRIBE_RUNTIME
        assert catalog.resolve_runtime(BACKEND, device) == (catalog.TRANSCRIBE_RUNTIME, device)
    for tag in ("linux_x86_64", "win_amd64"):
        families = catalog.supported_families(tag)
        assert families.index("cohere") == families.index(catalog.WHISPER_FAMILY) + 1
    assert "cohere" not in catalog.supported_families("darwin_arm64")


def test_only_nano_previews_and_both_warm_up_and_decode_while_recording():
    assert catalog.MODELS[NANO].preview and not catalog.MODELS[BIG].preview
    assert BACKEND in config.STREAMING_PREVIEW_BACKENDS
    assert BACKEND in config.SPEECH_WARMUP_BACKENDS
    assert BACKEND in config.INCREMENTAL_DICTATION_BACKENDS
    assert BACKEND not in config.STREAMING_NATIVE_PREVIEW_BACKENDS
    for key in (NANO, BIG):
        assert catalog.model_supports(key, BACKEND, "warmup")
        assert catalog.model_supports(key, BACKEND, "incremental")


@pytest.mark.parametrize(("key", "name", "size", "revision"), [
    (NANO, "cohere-transcribe-2.0-nano-Q8_0.gguf", 527797280,
     "e964315c3683c5c767418452ccce0819f455ac11"),
    (BIG, "cohere-transcribe-2.0-Q8_0.gguf", 2352361856,
     "c5ee570b152bafdede71a08da15a10526d889209"),
])
def test_artifacts_pin_one_q8_gguf_at_a_revision(key, name, size, revision):
    spec = catalog.artifacts(key)
    (gguf,) = spec["files"]
    assert (gguf["name"], gguf["size_bytes"], spec["revision"]) == (name, size, revision)
    assert gguf["url"] == f"https://huggingface.co/{spec['repo']}/resolve/{revision}/{name}"
    assert len(gguf["sha256"]) == 64
    details = MODEL_CATALOG[key]
    assert details.license == "Apache-2.0"
    # The conversion carries no license file; Cohere's model card states the terms.
    assert details.license_url == f"https://huggingface.co/CohereLabs/{key}"
    assert details.download_hosts == ("huggingface.co",)
    assert details.runtime_format == "GGUF Q8" and details.revision == revision
    assert details.download_size_mb == round(size / 1_000_000)


# --- languages --------------------------------------------------------------

def test_the_fourteen_languages_and_auto_are_offered_with_names():
    assert language_choices(BACKEND) == COHERE_LANGUAGES
    assert len(COHERE_LANGUAGES) == 15 and COHERE_LANGUAGES[-1] == "auto"
    assert set(COHERE_LANGUAGES) - {"auto"} == {
        "en", "fr", "de", "it", "es", "pt", "el", "nl", "pl", "zh", "ja", "ko", "vi", "ar",
    }
    assert selected_language(BACKEND, "ja", model_name=NANO) == "ja"
    # A language saved for another engine falls back to detection.
    assert selected_language(BACKEND, "ru", model_name=BIG) == "auto"


def test_every_listed_language_has_a_label_and_other_engines_keep_their_short_list():
    for key in catalog.BUILTIN_MODELS:
        for code in model_language_choices(key):
            assert code in LANGUAGE_LABELS, (key, code)
    assert language_choices("qwen_asr") == language_choices("nemotron") == PRESET_LANGUAGES
    assert PRESET_LANGUAGES == ("en", "ru", "es", "fr", "pt", "zh", "auto")


@pytest.mark.parametrize(("language", "code"), [
    (None, None), ("", None), ("auto", None), ("de", "de"), ("DE", "de"), ("pt-BR", "pt"),
    ("zh_CN", "zh"), ("ru", None), ("uk", None),
])
def test_requests_name_one_of_the_models_languages_or_none(language, code):
    assert cohere_language_code(language) == code


def test_dictation_languages_follow_the_model():
    settings = {SettingsKey.SELECTED_MODEL: BACKEND, SettingsKey.LOCAL_ASR_MODELS: {BACKEND: BIG}}
    accepted = dictation_language.accepted_languages(settings)
    assert accepted == tuple(code for code in COHERE_LANGUAGES if code != "auto")
    assert dictation_language.single_language_reason(settings) == ""
    assert not dictation_language.is_english_only_engine(settings)
    assert all(dictation_language.label(code) for code in accepted)


def test_it_is_offered_as_a_multilingual_engine_only_where_it_runs():
    with _on_linux():
        options = dictation_language.multilingual_engine_options()
    assert (BACKEND, "Cohere Transcribe 2", "14 languages · downloads model") in options
    with patch.object(components, "current_platform_tag", return_value="darwin_arm64"):
        assert BACKEND not in [backend for backend, _label, _detail in
                               dictation_language.multilingual_engine_options()]


# --- the runtime that reads these models -------------------------------------

@pytest.mark.parametrize(("version", "outdated"), [
    ("0.4.1-linux", True), ("0.5.2-py312", True), ("0.6.0-linux", False),
    ("0.6.0-py312", False), ("0.10.0-linux", False), ("", False), (None, False),
])
def test_a_runtime_from_before_cohere_support_is_outdated_for_cohere_only(monkeypatch, version, outdated):
    monkeypatch.setattr(components, "is_installed", lambda component: True)
    monkeypatch.setattr(components, "read_manifest", lambda component: {"version": version})
    assert catalog.runtime_outdated(BACKEND) is outdated
    assert catalog.runtime_outdated("parakeet_unified") is False
    assert catalog.runtime_outdated("qwen_asr") is False


def test_no_runtime_is_missing_rather_than_outdated(monkeypatch):
    monkeypatch.setattr(components, "is_installed", lambda component: False)
    monkeypatch.setattr(components, "read_manifest", lambda component: {"version": "0.4.1-linux"})
    assert catalog.runtime_outdated(BACKEND) is False


def test_the_shipped_runtime_is_new_enough():
    for entry in catalog.runtime_catalog()[catalog.TRANSCRIBE_RUNTIME]["platforms"].values():
        assert catalog._release(entry["version"]) >= catalog._MIN_TRANSCRIBE_RELEASE[BACKEND]


def test_an_outdated_runtime_is_offered_again_as_the_models_required_runtime(monkeypatch):
    monkeypatch.setattr(components, "is_installed", lambda component: True)
    monkeypatch.setattr(components, "check_compatibility", lambda entry: None)
    version = {"version": "0.4.1-linux"}
    monkeypatch.setattr(components, "read_manifest", lambda component: version)
    with _on_linux():
        assert catalog.missing_runtime(NANO, {}) == catalog.TRANSCRIBE_RUNTIME
        # The same runtime still runs the models it always did.
        assert catalog.missing_runtime("parakeet-unified-en", {}) is None
        version["version"] = "0.6.0-linux"
        assert catalog.missing_runtime(NANO, {}) is None


def test_loading_on_an_outdated_runtime_says_to_update_it_and_starts_no_worker(monkeypatch):
    monkeypatch.setattr(LocalSpeechBackend, "_settings", staticmethod(lambda: {}))
    monkeypatch.setattr(cache, "is_cached", lambda key: key == NANO)
    monkeypatch.setattr(components, "is_installed", lambda component: True)
    monkeypatch.setattr(components, "read_manifest", lambda component: {"version": "0.4.1-linux"})
    backend = LocalSpeechBackend(BACKEND, NANO)
    backend._start_worker = Mock()
    backend.reload_model()
    assert backend.last_error == "Update the transcribe.cpp runtime in Downloads to use Cohere Transcribe."
    assert not backend.is_available()
    # Parakeet goes on to its own next step on the same runtime.
    parakeet = LocalSpeechBackend("parakeet_unified", "parakeet-unified-en")
    parakeet._start_worker = Mock()
    parakeet.reload_model()
    assert parakeet.last_error == "Download Parakeet Unified EN 0.6B in Downloads."
    backend._start_worker.assert_not_called()
    parakeet._start_worker.assert_not_called()


def test_a_host_offers_cohere_only_with_a_runtime_that_reads_it(monkeypatch):
    from services.remote_asr import engines
    from services.speech import hf_access

    version = {"version": "0.6.0-linux"}
    monkeypatch.setattr(components, "is_installed", lambda component: True)
    monkeypatch.setattr(components, "read_manifest", lambda component: version)
    monkeypatch.setattr(cache, "is_cached", lambda key: key.startswith("cohere-"))
    monkeypatch.setattr(hf_access, "scan_cached_models", lambda **_options: {})
    with _on_linux():
        assert engines.host_models() == [
            {"family": BACKEND, "model": NANO, "label": "Cohere Transcribe 2 Nano"},
            {"family": BACKEND, "model": BIG, "label": "Cohere Transcribe 2"},
        ]
        version["version"] = "0.4.1-linux"
        assert engines.host_models() == []


def test_a_paired_computer_may_choose_any_of_the_hosts_cohere_languages(monkeypatch):
    from services.remote_asr.runtime import runtime_state, validate_runtime
    from services.system import gpu_info

    monkeypatch.setattr(components, "is_installed", lambda component: True)
    monkeypatch.setattr(components, "read_manifest", lambda component: {"version": "0.6.0-linux"})
    monkeypatch.setattr(gpu_info, "nvidia_gpu", lambda: None)
    engine = {"family": BACKEND, "model": NANO}
    settings_manager.save_setting(SettingsKey.LOCAL_ASR_LANGUAGE, "ru")
    state = runtime_state(engine)
    assert state["languages"] == list(COHERE_LANGUAGES)
    assert state["selected"]["language"] == "auto"
    updates = validate_runtime(engine, BACKEND, NANO, {"device": "cpu", "language": "ja"})
    assert updates[SettingsKey.LOCAL_ASR_LANGUAGE] == "ja"
    with pytest.raises(ValueError, match="language"):
        validate_runtime(engine, BACKEND, NANO, {"device": "cpu", "language": "ru"})


# --- worker engine ----------------------------------------------------------

_FOURTEEN = tuple(code for code in COHERE_LANGUAGES if code != "auto")


def _fake_binding(*, styles=True, languages=_FOURTEEN, detects=True):
    """A transcribe_cpp stand-in that reports what Cohere Transcribe 2 does."""
    tc = types.ModuleType("transcribe_cpp")
    tc.TranscribeError = type("TranscribeError", (Exception,), {})
    tc.InputTooShort = type("InputTooShort", (tc.TranscribeError,), {})
    tc.OutputTruncated = type("OutputTruncated", (tc.TranscribeError,), {})
    tc.OutputRepetition = type("OutputRepetition", (tc.OutputTruncated,), {})
    tc.InputTooLong = type("InputTooLong", (tc.TranscribeError,), {})
    tc.set_log_callback = lambda handler: None
    tc.backends = lambda: []
    tc.loaded = []
    tc.calls = []

    def word(text, start, end):
        return SimpleNamespace(text=text, t0_ms=start, t1_ms=end)

    class Session:
        def run(self, samples, language=None, **options):
            tc.calls.append(dict(language=language, **options))
            if options.get("transcript_style") == "clean":
                words = [word("Ship", 400, 600), word("it.", 600, 900), word("On", 1500, 1700),
                         word("Monday.", 1700, 2300)]
            else:
                words = [word("Um,", 100, 300), word("ship", 400, 600), word("it.", 600, 900),
                         word("On", 1500, 1700), word("Monday.", 1700, 2300)]
            text = " ".join(item.text for item in words)
            return SimpleNamespace(
                text=f" {text} ", words=words,
                segments=[SimpleNamespace(text=text, t0_ms=0, t1_ms=3000)],
            )

        def close(self):
            pass

    class Model:
        capabilities = SimpleNamespace(languages=languages, supports_language_detect=detects)

        def __init__(self, path, backend="auto", device=None):
            tc.loaded.append((path, backend, device))

        def supports(self, feature):
            if feature != "transcript_style":
                raise ValueError(f"unknown feature {feature!r}")
            return styles

        def session(self):
            return Session()

        def close(self):
            pass

    tc.Model = Model
    return tc


@pytest.fixture
def binding(monkeypatch):
    def install(**options):
        fake = _fake_binding(**options)
        monkeypatch.setitem(sys.modules, "transcribe_cpp", fake)
        return fake
    monkeypatch.setenv("TRANSCRIBE_LIBRARY", "")
    return install


def _samples(seconds):
    return array.array("f", [0.1] * int(16000 * seconds))


def _loaded_worker(tmp_path):
    state = worker.WorkerState()
    result = worker.load_engine(state, dict(backend=BACKEND, device="cpu", runtime=str(tmp_path),
                                            model_path="cohere.gguf"))
    audio = tmp_path / "speech.pcm"
    audio.write_bytes(_samples(3).tobytes())
    return state, result, str(audio)


def test_the_worker_loads_cohere_through_transcribe_cpp(binding, tmp_path):
    fake = binding()
    state, result, _audio = _loaded_worker(tmp_path)
    assert result == {"device": "cpu"}
    assert fake.loaded == [("cohere.gguf", "cpu", None)]
    assert state.native and state.engine.transcript_styles
    assert BACKEND in worker.NATIVE_FAMILIES and BACKEND in worker.TRANSCRIBE_FAMILIES


def test_languages_outside_the_model_are_detected_instead_of_refused(binding, tmp_path):
    fake = binding()
    state, _result, audio = _loaded_worker(tmp_path)
    for language in ("auto", None, "de", "pt-BR", "ru", "zh-CN"):
        worker.transcribe(state, "transcribe", dict(audio_path=audio, language=language))
    assert [call["language"] for call in fake.calls] == [None, None, "de", "pt", None, "zh"]
    # No style asked for: the request is the one every transcribe.cpp model gets.
    assert all(set(call) == {"language"} for call in fake.calls)


def test_word_times_become_sentence_segments_for_meetings(binding, tmp_path):
    binding()
    state, _result, audio = _loaded_worker(tmp_path)
    result = worker.transcribe(state, "transcribe", dict(audio_path=audio, language="en"))
    assert result == dict(
        text="Um, ship it. On Monday.",
        segments=[dict(text="Um, ship it.", start=.1, end=.9),
                  dict(text="On Monday.", start=1.5, end=2.3)],
    )


def test_truncated_cohere_retries_all_samples_and_offsets_meeting_times(binding, tmp_path):
    tc = binding()
    state, _, path = _loaded_worker(tmp_path)
    samples = _samples(6)
    cut = 44_000  # quiet spot at 2.75 seconds
    samples[cut - 400:cut + 400] = array.array("f", [0.0]) * 800
    with open(path, "wb") as audio:
        audio.write(samples.tobytes())
    failure = tc.OutputTruncated("generation cap")
    failure.partial_result = SimpleNamespace(text="incomplete")
    run = state.engine.session.run = Mock(side_effect=[
        failure, SimpleNamespace(text="First."), SimpleNamespace(text="Second."),
    ])
    result = worker.transcribe(state, "transcribe", dict(
        audio_path=path, language="de", transcript_style="clean",
    ))
    assert [call.args[0] for call in run.call_args_list] == [samples, samples[:cut], samples[cut:]]
    assert all(call.kwargs == dict(language="de", transcript_style="clean")
               for call in run.call_args_list)
    assert result == dict(text="First. Second.", segments=[
        dict(text="First.", start=0., end=2.75),
        dict(text="Second.", start=2.75, end=6.),
    ])


def test_repeated_truncation_is_bounded_and_never_commits_partial_text(binding, tmp_path):
    tc = binding()
    state, _, _ = _loaded_worker(tmp_path)
    failure = tc.OutputTruncated("generation cap")
    run = state.engine.session.run = Mock(side_effect=[
        failure, SimpleNamespace(text="First."), failure, failure,
    ])
    with pytest.raises(tc.OutputTruncated):
        state.engine.transcribe(_samples(12))
    assert [len(call.args[0]) // 16000 for call in run.call_args_list] == [12, 6, 6, 3]


@pytest.mark.parametrize("leading", [False, True])
def test_recovery_skips_digital_silence_and_keeps_source_times(binding, tmp_path, leading):
    tc = binding()
    state, _, _ = _loaded_worker(tmp_path)
    quiet = array.array("f", [0.0]) * 16000
    speech = _samples(1)
    samples = quiet + speech if leading else speech + quiet
    run = state.engine.session.run = Mock(side_effect=[
        tc.OutputTruncated(), SimpleNamespace(text="Hello."),
    ])
    result = state.engine.transcribe(samples)
    assert [call.args[0] for call in run.call_args_list] == [samples, speech]
    start = 1.0 if leading else 0.0
    assert result == dict(text="Hello.", segments=[dict(text="Hello.", start=start, end=start + 1)])


def test_recovery_preserves_nonzero_quiet_audio(binding, tmp_path):
    tc = binding()
    state, _, _ = _loaded_worker(tmp_path)
    quiet = array.array("f", [0.0]) * 16000
    quiet[-1] = 1e-6
    run = state.engine.session.run = Mock(side_effect=[
        tc.OutputTruncated(), SimpleNamespace(text="A"), SimpleNamespace(text="B"),
    ])
    assert state.engine.transcribe(_samples(1) + quiet)["text"] == "A B"
    assert run.call_args.args[0] == quiet


def test_too_short_retry_does_not_silently_drop_part_of_a_recording(binding, tmp_path):
    tc = binding()
    state, _, _ = _loaded_worker(tmp_path)
    state.engine.session.run = Mock(side_effect=[
        tc.OutputTruncated(), SimpleNamespace(text="First."), tc.InputTooShort(),
    ])
    with pytest.raises(tc.InputTooShort):
        state.engine.transcribe(_samples(3))


def test_other_decode_failures_are_not_split(binding, tmp_path):
    tc = binding()
    for family, error, seconds in [
        (BACKEND, tc.TranscribeError, 5),
        (BACKEND, tc.OutputTruncated, 1),
        ("parakeet_unified", tc.TranscribeError, 5),
    ]:
        engine = transcribe_engine.TranscribeRecognizer(str(tmp_path), "m.gguf", "cpu", family=family)
        engine.session.run = Mock(side_effect=error())
        with pytest.raises(error):
            engine.transcribe(_samples(seconds))
        engine.session.run.assert_called_once()


@pytest.mark.parametrize("key", [
    NANO, BIG, "qwen-0.6b", "qwen-1.7b", "fourier-2b", "parakeet-unified-en", "parakeet-110m-en",
])
@pytest.mark.parametrize("signal", ["OutputTruncated", "OutputRepetition", "InputTooLong"])
def test_native_worker_handles_explicit_limits_independently_of_model(binding, tmp_path, key, signal):
    # A contract test. Parakeet doesn't currently generate these statuses.
    tc = binding()
    state = worker.WorkerState()
    worker.load_engine(state, dict(backend=catalog.BUILTIN_MODELS[key].backend, device="cpu",
                                   runtime=str(tmp_path), model_path=key + ".gguf"))
    path = tmp_path / "sample.f32"
    path.write_bytes(_samples(4).tobytes())
    run = state.engine.session.run = Mock(side_effect=[
        getattr(tc, signal)(), SimpleNamespace(text="Yes, yes."), SimpleNamespace(text="Yes, yes."),
    ])
    result = worker.transcribe(state, "transcribe", dict(audio_path=str(path), language="en"))
    assert run.call_count == 3
    assert result["text"] == "Yes, yes. Yes, yes."
    assert [seg["start"] for seg in result["segments"]] == [0., 2.]


def test_legacy_binding_never_retries_based_on_the_error_message(binding, tmp_path):
    tc = binding()
    del tc.InputTooLong, tc.OutputTruncated, tc.OutputRepetition
    state, _, _ = _loaded_worker(tmp_path)
    run = state.engine.session.run = Mock(side_effect=tc.TranscribeError("output truncated (status 18)"))
    with pytest.raises(tc.TranscribeError):
        state.engine.transcribe(_samples(4))
    run.assert_called_once()


def test_the_requested_style_reaches_a_model_that_writes_both(binding, tmp_path):
    fake = binding()
    state, _result, audio = _loaded_worker(tmp_path)
    request = dict(audio_path=audio, language="en")
    clean = worker.transcribe(state, "transcribe", dict(request, transcript_style="clean"))
    worker.transcribe(state, "transcribe", dict(request, transcript_style="verbatim"))
    # A style nobody defined is left to the model.
    worker.transcribe(state, "transcribe", dict(request, transcript_style="shouting"))
    assert clean["text"] == "Ship it. On Monday."
    assert fake.calls == [
        dict(language="en", transcript_style="clean"),
        dict(language="en", transcript_style="verbatim"),
        dict(language="en"),
    ]


def test_a_model_that_writes_one_style_is_never_asked_for_another(binding, tmp_path):
    fake = binding(styles=False)
    state, _result, audio = _loaded_worker(tmp_path)
    assert not state.engine.transcript_styles
    worker.transcribe(state, "transcribe",
                      dict(audio_path=audio, language="en", transcript_style="clean"))
    assert fake.calls == [dict(language="en")]


def test_a_model_that_cannot_detect_keeps_the_language_it_was_given(binding, tmp_path):
    fake = binding(detects=False)
    engine = transcribe_engine.TranscribeRecognizer(str(tmp_path), "m.gguf", "cpu", family=BACKEND)
    engine.transcribe(_samples(1), "ru")
    engine.transcribe(_samples(1), "auto")
    assert [call["language"] for call in fake.calls] == ["ru", None]


def test_a_multilingual_parakeet_model_detects_for_auto_and_for_a_language_it_lacks(binding, tmp_path):
    # transcribe.cpp refuses "auto" and unlisted codes; Parakeet v3 detects when given none.
    fake = binding(languages=("en", "de", "ru"), styles=False)
    engine = transcribe_engine.TranscribeRecognizer(
        str(tmp_path), "parakeet-v3.gguf", "cpu", family="parakeet_unified", english_only=False,
    )
    for language in ("auto", "de", "zh"):
        engine.transcribe(_samples(1), language)
    assert [call["language"] for call in fake.calls] == [None, "de", None]


def test_an_english_model_still_refuses_other_languages(binding, tmp_path):
    binding(languages=("en",), detects=False, styles=False)
    engine = transcribe_engine.TranscribeRecognizer(str(tmp_path), "unified.gguf", "cpu")
    with pytest.raises(ValueError, match="English only"):
        engine.transcribe(_samples(1), "ru")


def test_a_binding_from_before_styles_existed_has_none(tmp_path, monkeypatch):
    fake = _fake_binding()
    del fake.Model.supports
    monkeypatch.setitem(sys.modules, "transcribe_cpp", fake)
    monkeypatch.setenv("TRANSCRIBE_LIBRARY", "")
    engine = transcribe_engine.TranscribeRecognizer(str(tmp_path), "m.gguf", "cpu")
    assert engine.transcript_styles is False


# --- the saved style ---------------------------------------------------------

def test_the_default_and_saved_style_go_with_each_decode_of_a_cohere_model_only(monkeypatch):
    settings = {}
    monkeypatch.setattr(LocalSpeechBackend, "_settings", staticmethod(lambda: settings))
    sent = []

    def request(self, op, audio, language=None, **options):
        sent.append((op, options))
        return dict(text="", segments=[])

    monkeypatch.setattr(LocalSpeechBackend, "_request_audio", request)
    audio = np.zeros(16000, dtype=np.float32)
    cohere = LocalSpeechBackend(BACKEND, BIG)
    cohere._recognize(audio)
    LocalSpeechBackend("parakeet_unified", "parakeet-unified-en")._recognize(audio)
    settings[SettingsKey.TRANSCRIPT_STYLE] = "verbatim"
    cohere._recognize(audio, phrases=("Ksenia",))
    assert sent == [
        ("transcribe", {"transcript_style": "clean"}),
        ("transcribe", {}),
        ("transcribe", {"phrases": ["Ksenia"], "transcript_style": "verbatim"}),
    ]


def test_a_remote_engine_leaves_the_style_to_its_host(monkeypatch):
    monkeypatch.setattr(LocalSpeechBackend, "_settings",
                        staticmethod(lambda: {SettingsKey.TRANSCRIPT_STYLE: "clean"}))

    class Remote(LocalSpeechBackend):
        is_remote = True

    assert Remote(BACKEND, BIG).transcript_style() == ""
    assert LocalSpeechBackend(BACKEND, BIG).transcript_style() == "clean"


def test_the_style_setting_defaults_to_clean_and_respects_saved_choices():
    assert SettingsKey.TRANSCRIPT_STYLE.read({}) == TranscriptStyle.CLEAN == "clean"
    assert SettingsKey.TRANSCRIPT_STYLE.read({"transcript_style": "clean"}) == "clean"
    assert SettingsKey.TRANSCRIPT_STYLE.read({"transcript_style": "verbatim"}) == "verbatim"
    assert SettingsKey.TRANSCRIPT_STYLE.read({"transcript_style": "tidy"}) == "clean"
    assert TranscriptStyle.ALL == transcribe_engine.TRANSCRIPT_STYLES


# --- live preview -------------------------------------------------------------

def test_live_preview_runs_on_nano_and_says_why_not_on_the_2b_model():
    assert preview_unavailable_reason(BACKEND) == ""
    assert preview_unavailable_reason(BACKEND, model=NANO) == ""
    assert preview_unavailable_reason(BACKEND, model=BIG) == SLOW_REASON
    assert preview_unavailable_reason("remote", "devbox", BACKEND, BIG) == SLOW_REASON + " on devbox"
    assert preview_unavailable_reason("remote", "devbox", BACKEND, NANO) == ""
    # Engines whose every model previews, or none, answer as before.
    assert preview_unavailable_reason("parakeet", model="parakeet-v3") == ""
    assert preview_unavailable_reason("local_whisper", model="turbo") == ""
    assert preview_unavailable_reason("qwen_asr", model="qwen-0.6b") == PREVIEW_UNAVAILABLE_STATUS
    assert "Cohere Transcribe 2 Nano" in PREVIEW_UNAVAILABLE_STATUS


def test_the_preview_shares_the_loaded_engine_for_nano_only(monkeypatch):
    monkeypatch.setattr(LocalSpeechBackend, "_settings", staticmethod(lambda: {}))
    nano, big = LocalSpeechBackend(BACKEND, NANO), LocalSpeechBackend(BACKEND, BIG)
    assert StreamingRuntime._shares_preview_decoder(nano)
    assert not StreamingRuntime._shares_preview_decoder(big)
    assert not StreamingRuntime._streams_natively(nano)
    assert StreamingRuntime._unavailable_status(big) == SLOW_REASON


# --- custom models -------------------------------------------------------------

def _cohere_gguf(path, name="Cohere Transcribe 2.0"):
    return _write_gguf(path, {
        "general.architecture": "cohere_v2",
        "general.name": name,
        "stt.sample_rate": 16000,
        "tokenizer.ggml.tokens": ["<s>", "a"],
    })


def test_a_cohere_gguf_is_recognised_and_kept_apart_from_cohere_text_models(tmp_path):
    speech = _cohere_gguf(tmp_path / "cohere-transcribe-2.0-Q4_K_M.gguf")
    info = gguf_meta.inspect_gguf(speech)
    assert (info.kind, info.runtime, info.suggested_backend, info.streaming, info.multilingual) == (
        "speech", "transcribe_cpp", BACKEND, False, True,
    )
    assert info.describe_detected() == "Cohere Transcribe · transcribe.cpp · arch: cohere_v2"
    assert info.rejection_reason(BACKEND, speech.name) == ""
    assert info.rejection_reason("parakeet_unified", speech.name) == (
        f"{speech.name} is a Cohere Transcribe model and should be added under "
        "Cohere Transcribe instead of Parakeet Unified."
    )
    assert "built for transcribe.cpp, not Parakeet" in info.rejection_reason("parakeet", speech.name)
    # Cohere's text models use other architecture names and stay rejected.
    text = _write_gguf(tmp_path / "command-r7b.gguf", {
        "general.architecture": "cohere2", "cohere2.block_count": 32,
    })
    assert gguf_meta.inspect_gguf(text).kind == "non_speech"
    assert gguf_meta.suggest_backend_from_filename("cohere-transcribe-2.0-nano-Q6_K.gguf") == BACKEND
    assert gguf_meta.suggest_backend_from_filename("command-r-plus.gguf") == ""


def test_other_transcribe_cpp_models_are_sent_to_their_own_engine(tmp_path):
    parakeet = _write_gguf(tmp_path / "parakeet-unified-en.gguf", {
        "general.architecture": "parakeet", "transcribe.family": "parakeet",
    })
    qwen = _write_gguf(tmp_path / "Qwen3-ASR-0.6B.gguf", {
        "general.architecture": "qwen3_asr", "stt.sample_rate": 16000,
    })
    assert gguf_meta.inspect_gguf(parakeet).rejection_reason(BACKEND, parakeet.name) == (
        f"{parakeet.name} is a Parakeet model and should be added under "
        "Parakeet Unified instead of Cohere Transcribe."
    )
    assert gguf_meta.inspect_gguf(qwen).rejection_reason(BACKEND, qwen.name) == (
        f"{qwen.name} is a Qwen3-ASR model and should be added under "
        "Qwen3-ASR instead of Cohere Transcribe."
    )
    # The sentences the two older engines already used are unchanged.
    assert gguf_meta.inspect_gguf(qwen).rejection_reason("parakeet_unified", qwen.name) == (
        f"{qwen.name} is a Qwen3-ASR model and should be added under "
        "Qwen3-ASR instead of Parakeet Unified."
    )


def test_another_quantization_can_be_added_as_a_custom_cohere_model(tmp_path):
    source = _cohere_gguf(tmp_path / "cohere-transcribe-2.0-Q4_K_M.gguf")
    with _on_linux():
        option, checked = custom.runtime_format_for_backend(BACKEND)
        assert (option.id, option.default_backend, option.gguf, checked) == (
            "cohere_gguf", BACKEND, True, False,
        )
        assert custom.inspect_source(source, verify_builtin_hash=False).suggested_backend == BACKEND
        key = custom.register(BACKEND, source, "Transcribe 2 Q4")
    model = catalog.MODELS[key]
    assert (model.backend, model.label, model.custom) == (BACKEND, "Transcribe 2 Q4", True)
    assert model.transcript_styles and model.meeting and not model.streaming
    assert model_language_choices(key) == COHERE_LANGUAGES


# --- fields -------------------------------------------------------------------

@pytest.fixture
def widget(tmp_path, monkeypatch):
    from ui_qt.widgets import local_engine_controls as controls

    manager = SettingsManager(str(tmp_path / "settings.json"))
    monkeypatch.setattr(controls, "settings_manager", manager)
    field = controls.LocalEngineControls()
    yield field, manager
    field.close()


def test_the_language_field_lists_all_fifteen_choices_by_name(widget):
    field, manager = widget
    manager.save_setting(SettingsKey.LOCAL_ASR_LANGUAGE, "ko")
    field.set_backend(BACKEND)
    combo = field.language_combo
    assert [combo.itemData(i) for i in range(combo.count())] == list(COHERE_LANGUAGES)
    assert [combo.itemText(i) for i in range(combo.count())] == [
        LANGUAGE_LABELS[code] for code in COHERE_LANGUAGES
    ]
    assert combo.currentData() == "ko" and combo.currentText() == "Korean"
    assert [field.model_combo.itemData(i) for i in range(field.model_combo.count())] == [NANO, BIG]


def test_the_style_field_shows_for_cohere_and_saves_without_reloading(widget):
    field, manager = widget
    assert field.style_field.isHidden()
    field.set_backend(BACKEND)
    assert not field.style_field.isHidden()
    assert [field.style_combo.itemText(i) for i in range(field.style_combo.count())] == [
        "Verbatim", "Clean",
    ]
    assert field.style_combo.currentData() == "clean"
    reloaded = Mock()
    field.engine_settings_changed.connect(reloaded)
    field.style_combo.setCurrentIndex(field.style_combo.findData("verbatim"))
    assert manager.get(SettingsKey.TRANSCRIPT_STYLE) == "verbatim"
    # The next decode reads the setting; the loaded model is the same one.
    reloaded.assert_not_called()
    for other in ("parakeet_unified", "qwen_asr", "local_whisper"):
        field.set_backend(other)
        assert field.style_field.isHidden(), other
    field.set_backend(BACKEND)
    assert not field.style_field.isHidden() and field.style_combo.currentData() == "verbatim"
    field.set_busy(True)
    assert not field.style_combo.isEnabled()
    field.set_busy(False)
    assert field.style_combo.isEnabled()


def test_four_fields_keep_their_minimum_width_in_the_narrowest_engine_card(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui_qt.widgets import local_engine_controls as controls
    from ui_qt.widgets.engine_field import FIELD_MINIMUM_WIDTH

    monkeypatch.setattr(controls, "settings_manager", SettingsManager(str(tmp_path / "settings.json")))
    field = controls.LocalEngineControls(unified=True)
    try:
        field.set_backend(BACKEND)
        # The main window's engine card at its minimum width.
        field.resize(546, 90)
        field.show()
        QApplication.processEvents()
        for combo in (field.device_combo, field.language_combo, field.style_combo):
            assert combo.width() >= FIELD_MINIMUM_WIDTH
        # Without the Style field, Model takes its usual share again.
        field.set_backend("parakeet_unified")
        assert field.layout().stretch(0) == 3
    finally:
        field.close()


def test_a_style_saved_elsewhere_is_one_of_the_engine_fields_views_reload_for():
    from ui_qt.utils.engine_selection import ENGINE_KEYS

    assert SettingsKey.TRANSCRIPT_STYLE in ENGINE_KEYS


@pytest.mark.parametrize("persistent", [False, True])
def test_saved_meeting_recovery_is_atomic_in_live_and_finalize_paths(binding, tmp_path, persistent):
    from meeting.asr.offline import OfflineWindowError, transcribe_session_audio
    from meeting.interfaces import SpooledChunk
    from tests.helpers import write_wav
    from tests.test_meeting_asr import FakeRepository, _make_engine
    from transcriber.optional_backend import SpeechDecoder

    tc = binding()
    state, _, _ = _loaded_worker(tmp_path)
    backend = LocalSpeechBackend(BACKEND, NANO)
    backend.model = SpeechDecoder(backend)
    backend._recognize = lambda samples, language: state.engine.transcribe(
        array.array("f", samples.tobytes()), language
    )

    def run(samples, **options):
        if len(samples) == 64000 or (persistent and samples[0] < 0):
            raise tc.OutputTruncated("generation cap")
        return SimpleNamespace(text="First." if samples[0] > 0 else "Second.")

    state.engine.session.run = run
    path = tmp_path / "meeting.wav"
    frames = np.repeat(np.array([1000, -1000], dtype=np.int16), 32000)
    write_wav(path, value=frames, duration_s=4.)
    original = path.read_bytes()
    chunk = SpooledChunk(chunk_id=42, meeting_id="m_test", channel="mic", seq=0,
                         file_path=str(path), start_s=37., duration_s=4., sample_rate=16000)
    engine = _make_engine(FakeRepository(), backend)
    committed = []
    engine._on_chunk_result = lambda chunk, segments: committed.append(segments)
    engine._attempt_chunk(chunk, remote=False, attempts=3)
    assert path.read_bytes() == original

    def finalize():
        return transcribe_session_audio(backend.model, frames, 16000, meeting_id="m_test",
                                        channel="mic", origin_s=37.)

    if persistent:
        assert committed == []
        with pytest.raises(OfflineWindowError):
            finalize()
    else:
        assert len(committed) == 1
        for segments in (committed[0], finalize()):
            assert [(s.text, s.start_s, s.end_s) for s in segments] == [
                ("First.", 37., 39.), ("Second.", 39., 41.),
            ]
    assert not backend.is_transcribing
