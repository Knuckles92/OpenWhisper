"""Bundled technical metadata for local Whisper models.

Settings → Downloads uses this catalog to explain model tradeoffs without
contacting Hugging Face.  Values are curated from the upstream OpenAI Whisper
model table, the Distil-Whisper model cards, and the CTranslate2 conversion
repositories used by faster-whisper.
"""

import json
from pathlib import Path
from urllib.parse import urlparse

from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Final, Mapping, Tuple

from services.system.gpu_info import memory_guidance
from services.local_asr import catalog as speech_catalog


OPENAI_MODEL_TABLE_URL: Final[str] = (
    "https://github.com/openai/whisper#available-models-and-languages"
)
DISTIL_PAPER_URL: Final[str] = "https://arxiv.org/abs/2311.00430"
RUNTIME_FORMAT: Final[str] = "CTranslate2 conversion (FP16 weights)"
LICENSE: Final[str] = "MIT"
WHISPER_REVISIONS: Final[Mapping[str, str]] = MappingProxyType({
    repo: spec["revision"] for repo, spec in json.loads(
        Path(__file__).resolve().parents[1].joinpath("whisper_models.json").read_text(encoding="utf-8")
    ).items()
})
MODEL_SECURITY_NOTICE: Final[str] = (
    "Models are provided by third-party publishers. Model files and speech runtimes "
    "can have security vulnerabilities. Keep OpenWhisper and its runtimes updated, "
    "and review important transcripts for errors."
)
CUSTOM_MODEL_NOTICE: Final[str] = (
    "This source has not been reviewed by OpenWhisper. Only load models from publishers you trust."
)


def format_download_mb(size_mb: float) -> str:
    """Approximate download size for display, like ``~145 MB`` or ``~1.6 GB``."""
    if size_mb >= 1000:
        return f"~{size_mb / 1000:.1f} GB"
    return f"~{size_mb:.0f} MB"


@dataclass(frozen=True)
class ModelDetails:
    """Immutable user-facing metadata for one local Whisper model."""

    model_name: str
    description: str
    origin_name: str
    origin_url: str
    repository_id: str
    repository_url: str
    maintainer: str
    family: str
    language_support: str
    task_support: str
    parameter_count: str
    relative_performance: str
    memory_guidance: str
    download_size_mb: int
    runtime_format: str
    license: str
    best_for: str
    limitations: Tuple[str, ...]
    source_urls: Tuple[str, ...]
    license_url: str = ""
    revision: str = ""
    download_hosts: Tuple[str, ...] = ()
    verification: str = "Publisher-managed files; no OpenWhisper checksum manifest"
    #: Terms a person must see before downloading, such as noncommercial use.
    notice: str = ""

    @property
    def download_size(self) -> str:
        if not self.download_size_mb:
            return "Unknown"
        return format_download_mb(self.download_size_mb)

    @property
    def compact_tags(self) -> str:
        parts = [self.language_support]
        if self.family == "Distil-Whisper":
            parts.append("Distilled")
        return " / ".join(parts)


def _standard_model(
    model_name: str,
    *,
    description: str,
    parameters: str,
    relative_speed: str,
    download_size_mb: int,
    best_for: str,
    limitations: Tuple[str, ...],
    repository_id: str | None = None,
    origin_name: str | None = None,
    repository_url: str | None = None,
    maintainer: str = "Systran",
) -> ModelDetails:
    english_only = model_name.endswith(".en")
    upstream_name = origin_name or f"openai/whisper-{model_name}"
    repo_id = repository_id or f"Systran/faster-whisper-{model_name}"
    repo_url = repository_url or f"https://huggingface.co/{repo_id}"
    is_turbo = model_name == "turbo"
    if english_only:
        task_support = "English speech transcription"
        language_support = "English only"
    elif is_turbo:
        task_support = "Multilingual transcription and language identification"
        language_support = "Multilingual"
    else:
        task_support = (
            "Multilingual transcription, translation to English, and "
            "language identification"
        )
        language_support = "Multilingual"

    return ModelDetails(
        model_name=model_name,
        description=description,
        origin_name=upstream_name,
        origin_url=f"https://huggingface.co/{upstream_name}",
        repository_id=repo_id,
        repository_url=repo_url,
        maintainer=maintainer,
        family="OpenAI Whisper",
        language_support=language_support,
        task_support=task_support,
        parameter_count=parameters,
        relative_performance=(
            f"{relative_speed} vs. large on an NVIDIA A100 for English "
            "transcription; real-world speed varies by hardware and audio."
        ),
        # Not OpenAI's reference table: that is PyTorch at float16 (turbo
        # "6 GB"), while faster-whisper runs turbo in 1.4 GB at int8.
        # Settings → Downloads says it for this computer's GPU instead.
        memory_guidance=memory_guidance(model_name),
        download_size_mb=download_size_mb,
        runtime_format=RUNTIME_FORMAT,
        license=LICENSE,
        best_for=best_for,
        limitations=limitations,
        source_urls=(repo_url, f"https://huggingface.co/{upstream_name}", OPENAI_MODEL_TABLE_URL),
        license_url="https://github.com/openai/whisper/blob/main/LICENSE",
        revision=WHISPER_REVISIONS[repo_id], download_hosts=("huggingface.co",),
        verification="Pinned version; downloaded through Hugging Face",

    )


def _distilled_model(
    model_name: str,
    *,
    description: str,
    origin_name: str,
    parameters: str,
    relative_latency: str,
    download_size_mb: int,
    best_for: str,
    limitations: Tuple[str, ...],
) -> ModelDetails:
    repo_id = f"Systran/faster-distil-whisper-{model_name.removeprefix('distil-')}"
    repo_url = f"https://huggingface.co/{repo_id}"
    origin_url = f"https://huggingface.co/{origin_name}"
    return ModelDetails(
        model_name=model_name,
        description=description,
        origin_name=origin_name,
        origin_url=origin_url,
        repository_id=repo_id,
        repository_url=repo_url,
        maintainer="Systran (conversion); Hugging Face Distil-Whisper (upstream)",
        family="Distil-Whisper",
        language_support="English only",
        task_support="English speech transcription",
        parameter_count=parameters,
        relative_performance=(
            f"{relative_latency} published relative latency vs. Whisper "
            "large-v3; results depend on hardware, decoding, and audio."
        ),
        memory_guidance=memory_guidance(model_name),
        download_size_mb=download_size_mb,
        runtime_format=RUNTIME_FORMAT,
        license=LICENSE,
        best_for=best_for,
        limitations=limitations,
        source_urls=(repo_url, origin_url, DISTIL_PAPER_URL),
        license_url=origin_url + "#license", revision=WHISPER_REVISIONS[repo_id],
        download_hosts=("huggingface.co",),
        verification="Pinned version; downloaded through Hugging Face",

    )


_CATALOG = {
    "tiny": _standard_model(
        "tiny",
        description=(
            "The smallest multilingual Whisper model, optimized for very fast transcription and minimal resource use."
        ),
        parameters="39 million",
        relative_speed="~10x",
        download_size_mb=76,
        best_for=(
            "Fast drafts, lightweight devices, and workflows where responsiveness matters more than maximum accuracy."
        ),
        limitations=(
            (
                "Lowest accuracy in the standard Whisper family, especially "
                "with noise, accents, or specialized vocabulary."
            ),
            "Multilingual quality varies significantly by language.",
        ),
    ),
    "tiny.en": _standard_model(
        "tiny.en",
        description="The English-only tiny Whisper model, tuned for fast and lightweight English transcription.",
        parameters="39 million",
        relative_speed="~10x",
        download_size_mb=76,
        best_for="Quick English drafts on resource-constrained systems.",
        limitations=(
            "English speech only.",
            "Lower accuracy than larger models on difficult or noisy audio.",
        ),
    ),
    "base": _standard_model(
        "base",
        description=(
            "A compact multilingual model that improves accuracy over tiny while remaining suitable for CPU use."
        ),
        parameters="74 million",
        relative_speed="~7x",
        download_size_mb=145,
        best_for="General-purpose multilingual transcription on CPUs and modest hardware.",
        limitations=(
            "Less accurate than small and larger models on challenging audio.",
            "Language performance varies across the multilingual training set.",
        ),
    ),
    "base.en": _standard_model(
        "base.en",
        description=(
            "An English-only compact model offering a practical balance of CPU speed and transcription quality."
        ),
        parameters="74 million",
        relative_speed="~7x",
        download_size_mb=145,
        best_for="Everyday English dictation and transcription on CPU-focused systems.",
        limitations=(
            "English speech only.",
            "May struggle with heavy noise, overlapping speakers, or uncommon terminology.",
        ),
    ),
    "small": _standard_model(
        "small",
        description=(
            "A mid-sized multilingual Whisper model with a stronger accuracy and speed balance than tiny or base."
        ),
        parameters="244 million",
        relative_speed="~4x",
        download_size_mb=484,
        best_for="Higher-quality multilingual transcription where moderate compute use is acceptable.",
        limitations=(
            "Slower and more memory-intensive than tiny or base.",
            "Still trails medium and large models on difficult audio.",
        ),
    ),
    "small.en": _standard_model(
        "small.en",
        description=(
            "The English-only small model, providing stronger recognition than compact variants at moderate cost."
        ),
        parameters="244 million",
        relative_speed="~4x",
        download_size_mb=484,
        best_for="Reliable English transcription when base-class accuracy is not sufficient.",
        limitations=(
            "English speech only.",
            "Requires more memory and processing time than tiny or base.",
        ),
    ),
    "medium": _standard_model(
        "medium",
        description=(
            "A high-accuracy multilingual model that approaches large-model quality with lower resource requirements."
        ),
        parameters="769 million",
        relative_speed="~2x",
        download_size_mb=1530,
        best_for="Accuracy-focused multilingual transcription and translation on capable hardware.",
        limitations=(
            "Substantially slower and larger than small or base.",
            "CPU transcription may be slow for interactive workflows.",
        ),
    ),
    "medium.en": _standard_model(
        "medium.en",
        description="The high-capacity English-only medium model for accuracy-focused transcription.",
        parameters="769 million",
        relative_speed="~2x",
        download_size_mb=1530,
        best_for="High-quality English transcription on systems with ample memory or GPU acceleration.",
        limitations=(
            "English speech only.",
            "Large download and relatively high compute requirements.",
        ),
    ),
    "large-v1": _standard_model(
        "large-v1",
        description=(
            "The first-generation full-size multilingual Whisper "
            "checkpoint, retained for compatibility and comparison."
        ),
        parameters="1.55 billion",
        relative_speed="1x",
        download_size_mb=3090,
        best_for="Reproducing workflows that specifically depend on the original large checkpoint.",
        limitations=(
            "Older and generally less capable than later large revisions.",
            "Highest resource class and slow reference speed.",
        ),
    ),
    "large-v2": _standard_model(
        "large-v2",
        description="The second-generation full-size multilingual Whisper model with improvements over large-v1.",
        parameters="1.55 billion",
        relative_speed="1x",
        download_size_mb=3090,
        best_for="High-accuracy multilingual transcription when compatibility with the v2 checkpoint matters.",
        limitations=(
            "Superseded by large-v3 for most new accuracy-focused use cases.",
            "Large download and high memory requirements.",
        ),
    ),
    "large-v3": _standard_model(
        "large-v3",
        description=(
            "The third-generation full-size multilingual Whisper model and "
            "the most capable standard checkpoint in this catalog."
        ),
        parameters="1.55 billion",
        relative_speed="1x",
        download_size_mb=3090,
        best_for="Maximum multilingual transcription and translation quality when compute resources permit.",
        limitations=(
            "Largest download and highest memory requirement in the catalog.",
            "Often too slow for interactive CPU-only transcription.",
        ),
    ),
    "turbo": _standard_model(
        "turbo",
        description=(
            "An optimized large-v3 variant designed for much faster "
            "multilingual transcription with minimal accuracy loss."
        ),
        parameters="809 million",
        relative_speed="~8x",
        download_size_mb=1620,
        best_for="Fast, high-quality multilingual transcription on a GPU; OpenWhisper's automatic GPU choice.",
        limitations=(
            "Not trained for speech translation to English; use a standard multilingual model for translation.",
            "Heavier than compact models and best suited to GPU acceleration.",
        ),
        origin_name="openai/whisper-large-v3-turbo",
        repository_id="mobiuslabsgmbh/faster-whisper-large-v3-turbo",
        repository_url="https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo",
        maintainer="Dropbox Dash (formerly Mobius Labs)",
    ),
    "distil-small.en": _distilled_model(
        "distil-small.en",
        description=(
            "The smallest English Distil-Whisper checkpoint, distilled "
            "from Whisper small.en for memory-constrained use."
        ),
        origin_name="distil-whisper/distil-small.en",
        parameters="166 million",
        relative_latency="~5.6x faster",
        download_size_mb=330,
        best_for="English transcription where a small distilled checkpoint is the primary constraint.",
        limitations=(
            "English speech recognition only; no multilingual transcription or translation.",
            "Its four decoder layers make it slower than some larger Distil-Whisper variants despite its smaller size.",
        ),
    ),
    "distil-medium.en": _distilled_model(
        "distil-medium.en",
        description=(
            "An English model distilled from Whisper medium.en, "
            "targeting strong quality with substantially lower latency."
        ),
        origin_name="distil-whisper/distil-medium.en",
        parameters="394 million",
        relative_latency="~6.8x faster",
        download_size_mb=790,
        best_for="Fast, accurate English transcription with a balanced distilled checkpoint.",
        limitations=(
            "English speech recognition only; no multilingual transcription or translation.",
            "Published performance figures are benchmark-dependent and may not match local hardware.",
        ),
    ),
    "distil-large-v2": _distilled_model(
        "distil-large-v2",
        description="An English checkpoint distilled from Whisper large-v2 for high accuracy at much lower latency.",
        origin_name="distil-whisper/distil-large-v2",
        parameters="756 million",
        relative_latency="~5.8x faster",
        download_size_mb=1510,
        best_for="High-quality English transcription in workflows standardized on the large-v2 generation.",
        limitations=(
            "English speech recognition only; no multilingual transcription or translation.",
            "Superseded by distil-large-v3 for most new long-form workflows.",
        ),
    ),
    "distil-large-v3": _distilled_model(
        "distil-large-v3",
        description=(
            "The latest English Distil-Whisper checkpoint, distilled from"
            " large-v3 and optimized for long-form transcription."
        ),
        origin_name="distil-whisper/distil-large-v3",
        parameters="756 million",
        relative_latency="~6.3x faster",
        download_size_mb=1510,
        best_for="Fast, high-quality English transcription, especially for long recordings.",
        limitations=(
            "English speech recognition only; no multilingual transcription or translation.",
            "Large distilled download compared with small and medium variants.",
        ),
    ),
}

_MOONSHINE_SOURCE: Final[str] = "https://github.com/moonshine-ai/moonshine"
_NATIVE_BACKENDS: Final[Tuple[str, ...]] = ("parakeet", "nemotron")
_SPEECH_PARAMETER_COUNTS: Final[Mapping[str, str]] = MappingProxyType({
    "moonshine-small": "123 million",
    "moonshine-medium": "245 million",
    "qwen-1.7b": "1.7 billion",
    "fourier-2b": "2.04 billion",
    "parakeet-unified-en": "618 million",
    "parakeet-110m-en": "114 million",
    "cohere-transcribe-2.0-nano": "456 million",
    "cohere-transcribe-2.0": "2.1 billion",
})
_SPEECH_RUNTIME_FORMATS: Final[Mapping[str, str]] = MappingProxyType({
    "parakeet_mlx": "MLX Safetensors",
    **{backend: "GGUF Q8" for backend in _NATIVE_BACKENDS},
    "moonshine": "ORT quantized",
    "parakeet_unified": "GGUF Q8",
    "cohere_transcribe": "GGUF Q8",
})
#: What each backend needs installed before it can run.
_SPEECH_RUNTIME_NOTES: Final[Mapping[str, str]] = MappingProxyType({
    "parakeet_mlx": (
        "Requires its optional MLX runtime from Downloads and an Apple Silicon Mac "
        "running macOS 14 or newer."
    ),
    **{
        backend: (
            "Requires its optional runtime from Downloads (Windows x64, Linux x86_64, "
            "or Apple Silicon Mac CPU)."
        )
        for backend in _NATIVE_BACKENDS
    },
    "parakeet_unified": (
        "Uses the transcribe.cpp runtime included with the Windows x64 and Linux x86_64 installers."
    ),
    "cohere_transcribe": (
        "Uses the transcribe.cpp runtime included with the Windows x64 and Linux x86_64 "
        "installers, release 0.6.0 or newer: a runtime downloaded earlier needs its update "
        "from Downloads. Not available on macOS; Cohere's API runs the same models there."
    ),
    "qwen_asr": "Requires its optional PyTorch runtime from Downloads on Apple Silicon.",
})
#: Where each backend runs, and what that costs.
_SPEECH_DEVICE_NOTES: Final[Mapping[str, str]] = MappingProxyType({
    "parakeet_mlx": (
        "Auto uses the Apple GPU through Metal; CPU uses the same MLX weights. "
        "Language is detected automatically."
    ),
    "qwen_asr": (
        "Qwen CPU needs substantially more memory than the native engines; "
        "1.7B is best suited to a GPU."
    ),
    "moonshine": "English only; CPU execution.",
    "parakeet_unified": (
        "English only. Auto runs on a dedicated GPU through Vulkan (NVIDIA, AMD or Intel), "
        "else on the CPU."
    ),
    "cohere_transcribe": (
        "Auto runs on a dedicated GPU through Vulkan (NVIDIA, AMD or Intel), else on the CPU. "
        "Transcribes only: no translation, speaker labels or custom vocabulary."
    ),
})
_SPEECH_UPSTREAM_URLS: Final[Mapping[str, str]] = MappingProxyType({
    "parakeet_mlx": "https://github.com/senstella/parakeet-mlx",
    **{backend: "https://github.com/NVIDIA/NeMo-Speech.cpp" for backend in _NATIVE_BACKENDS},
    "qwen_asr": "https://github.com/QwenLM/Qwen3-ASR",
    "parakeet_unified": "https://github.com/handy-computer/transcribe.cpp",
    "cohere_transcribe": "https://github.com/handy-computer/transcribe.cpp",
})
#: Cohere's own model cards: the GGUF conversions carry no license file, and
#: these state the Apache 2.0 terms.
_COHERE_MODEL_CARDS: Final[Mapping[str, str]] = MappingProxyType({
    "cohere-transcribe-2.0-nano": "https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano",
    "cohere-transcribe-2.0": "https://huggingface.co/CohereLabs/cohere-transcribe-2.0",
})


def _speech_model_details(key: str, model) -> ModelDetails:
    spec = speech_catalog.artifacts(key)
    backend = model.backend
    files = spec["files"]
    native_qwen = backend == "qwen_asr" and (
        speech_catalog.uses_transcribe_cpp(backend)
        or any(f["name"].endswith(".gguf") for f in files)
    )
    if backend == "moonshine":
        source = _MOONSHINE_SOURCE
    else:
        source = "https://huggingface.co/" + spec["repo"]
    if key == "orukeet-v0.1":
        license_url = "https://huggingface.co/oruk/orukeet/blob/main/NOTICE.md"
    elif key == "fourier-2b":
        license_url = f"{source}/blob/{spec['revision']}/README.md#license"
    elif native_qwen:
        license_url = f"{source}/blob/{spec['revision']}/LICENSE"
    elif key in _COHERE_MODEL_CARDS:
        license_url = _COHERE_MODEL_CARDS[key]
    else:
        license_url = source + "#license"
    runtime_format = _SPEECH_RUNTIME_FORMATS.get(backend, "Safetensors")
    runtime_note = _SPEECH_RUNTIME_NOTES.get(backend, "Requires its optional Windows x64 runtime from Downloads.")
    device_note = _SPEECH_DEVICE_NOTES.get(backend, "CPU and NVIDIA GPU use separately installed runtimes.")
    if native_qwen:
        runtime_format = "GGUF Q8"
        runtime_note = _SPEECH_RUNTIME_NOTES["parakeet_unified"]
        device_note = "Auto uses a dedicated GPU through Vulkan, or falls back to the CPU."
    return ModelDetails(
        model_name=key, description=model.purpose, origin_name=model.label,
        origin_url=source, repository_id=spec["repo"], repository_url=source,
        maintainer=spec["repo"].split("/")[0], family=backend,
        language_support=model.languages, task_support="Speech transcription",
        parameter_count=_SPEECH_PARAMETER_COUNTS.get(key, "600 million"),
        relative_performance="Measure on your hardware; published throughput is not dictation latency.",
        memory_guidance="CPU RAM / GPU memory use depends on model and audio length.",
        download_size_mb=round(sum(f["size_bytes"] for f in files) / 1_000_000),
        runtime_format=runtime_format,
        license=model.license, best_for=model.purpose,
        limitations=(runtime_note, device_note),
        license_url=license_url,
        revision=spec["revision"],
        download_hosts=tuple(sorted({urlparse(f["url"]).hostname for f in files})),
        verification="Pinned version; size and SHA-256 checked during download",
        source_urls=(source, _SPEECH_UPSTREAM_URLS.get(backend, "https://moonshine-voice.readthedocs.io/")),
    )


for _key, _model in speech_catalog.BUILTIN_MODELS.items():
    _CATALOG[_key] = _speech_model_details(_key, _model)
_CATALOG["parakeet-unified-en"] = replace(
    _CATALOG["parakeet-unified-en"],
    limitations=(*_CATALOG["parakeet-unified-en"].limitations,
                 "Its live preview streams words as you speak."),
)
_CATALOG["parakeet-110m-en"] = replace(
    _CATALOG["parakeet-110m-en"],
    limitations=(*_CATALOG["parakeet-110m-en"].limitations,
                 "Included in the all-in-one installer; uses windowed live preview rather than native streaming."),
)
_COHERE_LIMITATIONS: Final[Tuple[str, ...]] = (
    "14 languages: Arabic, Chinese, Dutch, English, French, German, Greek, Italian, "
    "Japanese, Korean, Polish, Portuguese, Spanish and Vietnamese. Auto detects which, "
    "less reliably on clips under about four seconds.",
    "Style chooses a verbatim transcript or a clean one, without filler words and repetitions.",
)
_CATALOG["cohere-transcribe-2.0-nano"] = replace(
    _CATALOG["cohere-transcribe-2.0-nano"],
    maintainer="handy-computer (GGUF conversion); Cohere (model)",
    origin_name="Cohere Transcribe 2 Nano, converted for transcribe.cpp",
    relative_performance=(
        "Publisher reports 5.77% mean WER on the Open ASR Leaderboard's nine English sets. "
        "Measured at about 15x real time on a 4-core CPU; yours will differ."
    ),
    limitations=(*_CATALOG["cohere-transcribe-2.0-nano"].limitations, *_COHERE_LIMITATIONS),
    source_urls=(*_CATALOG["cohere-transcribe-2.0-nano"].source_urls,
                 _COHERE_MODEL_CARDS["cohere-transcribe-2.0-nano"]),
)
_CATALOG["cohere-transcribe-2.0"] = replace(
    _CATALOG["cohere-transcribe-2.0"],
    maintainer="handy-computer (GGUF conversion); Cohere (model)",
    origin_name="Cohere Transcribe 2, converted for transcribe.cpp",
    relative_performance=(
        "Publisher reports 4.97% mean WER on the Open ASR Leaderboard's nine English sets, "
        "the most accurate open model there at release. Measured at about 4x real time on a "
        "4-core CPU; yours will differ."
    ),
    memory_guidance="About 2.4 GB of RAM or GPU memory for the weights; best suited to a GPU.",
    limitations=(*_CATALOG["cohere-transcribe-2.0"].limitations, *_COHERE_LIMITATIONS,
                 "No live preview: a 3 s preview window took 0.8 s on a 4-core CPU, against 0.23 s for Nano."),
    source_urls=(*_CATALOG["cohere-transcribe-2.0"].source_urls,
                 _COHERE_MODEL_CARDS["cohere-transcribe-2.0"]),
)
_CATALOG["parakeet-v3-mlx"] = replace(
    _CATALOG["parakeet-v3-mlx"],
    limitations=(*_CATALOG["parakeet-v3-mlx"].limitations,
                 "Experimental integration; actual transcription on Apple Silicon has not yet been validated."),
)
_CATALOG["orukeet-v0.1"] = replace(
    _CATALOG["orukeet-v0.1"], maintainer="Oruk AI (adaptation); NVIDIA (base model)",
    parameter_count="627 million", origin_name="Orukeet, based on NVIDIA Parakeet TDT v3",
    relative_performance="Publisher reports improvements over Parakeet; results depend on datasets and decoding.",
    limitations=(*_CATALOG["orukeet-v0.1"].limitations,
                 "Community model; independently evaluate quality on your recordings.",
                 "Validated on Windows/Linux CPU and CUDA; Orukeet on Apple Silicon has not been tested.",
                 "One reported benchmark split was also used for training and checkpoint selection.",
                 "CC BY-SA 4.0 weights retain attribution and applicable ShareAlike terms."),
)
_CATALOG["fourier-2b"] = replace(
    _CATALOG["fourier-2b"], maintainer="Oruk AI (fine-tune); Qwen (base model)",
    origin_name="Oruk Fourier 2B, based on Qwen3-ASR 1.7B",
    relative_performance="Publisher reports 4.95% mean WER on the Open ASR Leaderboard English splits.",
    limitations=("Runs on transcribe.cpp on Windows x64 and Linux x86_64 only.",
                 *_CATALOG["fourier-2b"].limitations[1:],
                 "English only. Community model; evaluate quality on your recordings."),
    notice=("Noncommercial use only. Fourier 2B by Oruk (oruk.ai) is licensed under CC BY-NC 4.0. "
            "Oruk permits personal, noncommercial use in OpenWhisper across devices you own, "
            "including Host Mode. Commercial use, commercial integration, and serving it to "
            "others require a separate license from Oruk. Its model card, with the full notice, "
            "downloads with it."),
)
MODEL_CATALOG: Final[Mapping[str, ModelDetails]] = MappingProxyType(_CATALOG)

# Keep display and cache lookups independent of faster-whisper's package
# import, which also initializes CTranslate2 and its optional converters.
MODEL_REPOSITORIES: Final[Mapping[str, str]] = MappingProxyType({
    "large": _CATALOG["large-v3"].repository_id,
    "large-v3-turbo": _CATALOG["turbo"].repository_id,
    "distil-large-v3.5": "distil-whisper/distil-large-v3.5-ct2",
    **{name: details.repository_id for name, details in _CATALOG.items()},
})

#: Approximate download sizes (MB) by model name, bundled so the consent
#: dialog never contacts Hugging Face just to show an estimate: every catalog
#: model, plus the faster-whisper names the catalog does not list.
MODEL_DOWNLOAD_SIZE_MB: Final[Mapping[str, int]] = MappingProxyType({
    "large": 3090,
    "large-v3-turbo": 1620,
    "distil-large-v3.5": 1510,
    **{name: details.download_size_mb for name, details in _CATALOG.items()},
})


def get_model_details(model_name: str) -> ModelDetails:
    """Return bundled metadata, or a custom speech model's; KeyError for unmanaged models."""
    details = MODEL_CATALOG.get(model_name)
    if details is not None:
        return details
    model = speech_catalog.MODELS[model_name]
    return custom_speech_model_details(model)


def custom_speech_model_details(model) -> ModelDetails:
    """Describe a speech model the person added from their own files."""
    from pathlib import Path
    from services.local_asr.custom import model_format

    # The folder, not the file: opening a .gguf would hand it to whatever
    # program the system pairs with that extension.
    source = Path(model.path)
    url = (source if source.is_dir() else source.parent).as_uri()
    engine = speech_catalog.BACKENDS[model.backend]
    fmt = model_format(model.backend)
    return ModelDetails(
        model_name=model.key, description=f"A {engine} model you added from this computer.",
        origin_name=model.path, origin_url=url, repository_id=model.path, repository_url=url,
        maintainer="See the model's card", family=model.backend,
        language_support=model.languages, task_support="Speech transcription",
        parameter_count="Unknown", relative_performance="Unknown",
        memory_guidance="Depends on the model and the device it runs on",
        download_size_mb=0, runtime_format="GGUF" if fmt.gguf else "Model folder",
        license=model.license, best_for="Using your own or community weights with this engine",
        limitations=(
            f"Loads with {engine}'s runtime, so it must be a model that engine supports.",
            "Stays on this computer: a host never offers it to paired computers.",
            CUSTOM_MODEL_NOTICE,
        ),
        source_urls=(url,), license_url=url, download_hosts=(),
        verification="Your own files on this computer; nothing is downloaded",
    )


def custom_model_details(model_name: str) -> ModelDetails:
    """Describe a user-added source without inventing upstream model metadata."""
    from pathlib import Path
    from urllib.parse import quote
    from services.speech.whisper_sources import parse_source

    source = parse_source(model_name)
    if source.local_path:
        url = Path(source.local_path).as_uri()
    else:
        url = f"https://huggingface.co/{source.repo_id}"
        if source.subfolder:
            url += f"/tree/main/{quote(source.subfolder)}"
    return ModelDetails(
        model_name=model_name, description="A custom CTranslate2 Whisper model you added.",
        origin_name=source.local_path or source.repo_id, origin_url=url,
        repository_id=source.local_path or source.name, repository_url=url,
        maintainer="See model source", family="Whisper", language_support="Model-defined",
        task_support="Transcription", parameter_count="Unknown", relative_performance="Unknown",
        memory_guidance="Depends on the model and selected compute type", download_size_mb=0,
        runtime_format="CTranslate2", license="See model source",
        best_for="Using your own or community Whisper weights",
        limitations=("Requires a compatible CTranslate2 Whisper model.", CUSTOM_MODEL_NOTICE),
        source_urls=(url,), license_url=url,
        download_hosts=() if source.local_path else ("huggingface.co",),

    )
