"""Process boundary for native Whisper and potentially stalled network operations.

Launched through main.py after the same native library bootstrap as the app.
Secrets arrive over an authenticated local socket, never in process arguments.
"""
from __future__ import annotations

import json
import os
import socket
import select
import sys
import threading
import traceback


#: Optional transcription fields, sent only when the request carries them.
_OPENAI_HINTS = ("prompt", "language", "languages", "keywords")
_ASSEMBLYAI_HINTS = ("keyterms_prompt", "language_codes")
#: ``transcriber.base.SEGMENT_SCORES``, repeated so this worker starts without it.
_WHISPER_SCORES = ("avg_logprob", "no_speech_prob", "compression_ratio", "temperature")
_ASSEMBLYAI_DEFAULT_BASE_URL = "https://dictation.assemblyai.com/v1"
_COHERE_DEFAULT_BASE_URL = "https://api.cohere.com/v2"
_AUDIO_CONTENT_TYPES = {
    ".wav": "audio/wav",
    ".pcm": "audio/pcm",
    ".aac": "audio/aac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".oga": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}


class _AssemblyAIStatusError(RuntimeError):
    """HTTP error from AssemblyAI carrying status_code/code for retry handling."""

    def __init__(self, message: str, *, status_code: int, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class _CohereStatusError(RuntimeError):
    """HTTP error from Cohere carrying status_code for the caller's handling."""

    def __init__(self, message: str, *, status_code: int):
        super().__init__(message)
        self.status_code = status_code
        self.code = None


def _audio_content_type(audio_path: str) -> str:
    import mimetypes

    ext = os.path.splitext(audio_path)[1].lower()
    if ext in _AUDIO_CONTENT_TYPES:
        return _AUDIO_CONTENT_TYPES[ext]
    guessed, _ = mimetypes.guess_type(audio_path)
    return guessed or "audio/wav"


def _extract_assemblyai_error(response) -> tuple[str, str | None]:
    """Read both AssemblyAI Dictation error shapes: {status, title, detail} and {error, error_code}."""
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        message = payload.get("detail") or payload.get("error") or payload.get("title")
        code = payload.get("error_code")
        if isinstance(message, str) and message.strip():
            return message.strip(), code if isinstance(code, str) else None
    return f"HTTP {response.status_code}", None


def _openai_client(request: dict):
    from openai import OpenAI, Timeout

    # The parent enforces an absolute deadline as well. Disabling
    # automatic retries avoids duplicate paid requests on cancel.
    # No base_url means OpenAI (or the SDK's OPENAI_BASE_URL).
    return OpenAI(api_key=request["api_key"], base_url=request.get("base_url"), max_retries=0,
                  timeout=Timeout(request["read_timeout"], connect=10.))


def _connection(request: dict) -> tuple:
    return request["api_key"], request.get("base_url"), request["read_timeout"]


class PreparedUpload:
    """The client an ``openai_prepare`` built, kept for the upload that follows it."""

    def __init__(self):
        self._client = None
        self._connection = None

    def prepare(self, request: dict) -> dict:
        """Load the SDK and build the upload's client. Nothing is sent anywhere."""
        self.take(None)
        client = _openai_client(request)
        # The SDK loads this part of itself when it is first touched, which
        # took the first upload in a process 0.38 s (November 2026).
        _ = client.audio.transcriptions
        self._client, self._connection = client, _connection(request)
        return {"ready": True}

    def take(self, request):
        """The prepared client if it connects where ``request`` goes, else None.

        Either way it is no longer kept; one made for another server or key
        is closed.
        """
        client, self._client = self._client, None
        if client is not None and (request is None or self._connection != _connection(request)):
            client.close()
            return None
        return client


def openai_transcribe(request: dict, client=None) -> dict:
    """Upload one file; ``client`` is the prepared one, when there is one."""
    hints = {name: request[name] for name in _OPENAI_HINTS if request.get(name)}
    with (client if client is not None else _openai_client(request)) as client:
        with open(request["audio_path"], "rb") as audio:
            response = client.audio.transcriptions.create(
                file=audio, model=request["model"], response_format=request["response_format"],
                **hints)
    return {"text": response if isinstance(response, str) else response.text}


def assemblyai_transcribe(request: dict) -> dict:
    """Upload one file to AssemblyAI's Dictation API (POST /v1/transcribe)."""
    import httpx

    base_url = (request.get("base_url") or _ASSEMBLYAI_DEFAULT_BASE_URL).rstrip("/")
    url = f"{base_url}/transcribe"
    audio_path = request["audio_path"]
    filename = os.path.basename(audio_path) or "audio.wav"
    content_type = _audio_content_type(audio_path)
    config_payload = {name: request[name] for name in _ASSEMBLYAI_HINTS if request.get(name)}
    timeout = httpx.Timeout(request["read_timeout"], connect=10.)

    with httpx.Client(timeout=timeout) as client:
        with open(audio_path, "rb") as audio:
            files: list[tuple[str, tuple]] = []
            if config_payload:
                # Send config before audio so the multipart layout also matches /v1/transcribe/live.
                files.append(("config", (None, json.dumps(config_payload), "application/json")))
            files.append(("audio", (filename, audio, content_type)))
            response = client.post(
                url,
                headers={"Authorization": request["api_key"]},
                files=files,
            )

    if response.status_code >= 400:
        detail, code = _extract_assemblyai_error(response)
        raise _AssemblyAIStatusError(
            f"AssemblyAI Dictation API error (HTTP {response.status_code}): {detail}",
            status_code=response.status_code,
            code=code,
        )

    payload = response.json()
    raw_text = payload.get("text") if isinstance(payload.get("text"), str) else ""
    if request.get("model") == "verbatim":
        chosen = raw_text
    else:
        llm_text = payload.get("llm_response")
        chosen = llm_text if isinstance(llm_text, str) and llm_text.strip() else raw_text
    return {"text": chosen}


def _cohere_error_detail(response) -> str:
    """Cohere's error body is ``{"message": ..., "id": ...}``."""
    try:
        payload = response.json()
    except Exception:
        payload = None
    message = payload.get("message") if isinstance(payload, dict) else None
    if isinstance(message, str) and message.strip():
        return message.strip()
    return f"HTTP {response.status_code}"


def cohere_transcribe(request: dict) -> dict:
    """Upload one file to Cohere's Audio Transcriptions API (POST /v2/audio/transcriptions).

    ``language`` is required there: "auto" has Transcribe 2 detect it.
    ``transcript_mode`` is sent only when the request names one, so the
    model's own default (verbatim) applies otherwise.
    """
    import httpx

    base_url = (request.get("base_url") or _COHERE_DEFAULT_BASE_URL).rstrip("/")
    audio_path = request["audio_path"]
    filename = os.path.basename(audio_path) or "audio.wav"
    fields = {"model": request["model"], "language": request.get("language") or "auto"}
    if request.get("transcript_mode"):
        fields["transcript_mode"] = request["transcript_mode"]
    timeout = httpx.Timeout(request["read_timeout"], connect=10.)

    with httpx.Client(timeout=timeout) as client:
        with open(audio_path, "rb") as audio:
            response = client.post(
                f"{base_url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {request['api_key']}"},
                data=fields,
                files={"file": (filename, audio, _audio_content_type(audio_path))},
            )

    if response.status_code in (401, 403):
        # Cohere's answer to a refused key quotes the end of it.
        raise _CohereStatusError(
            f"Cohere rejected the API key (HTTP {response.status_code}).",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        raise _CohereStatusError(
            f"Cohere transcription error (HTTP {response.status_code}): "
            f"{_cohere_error_detail(response)}",
            status_code=response.status_code,
        )

    payload = response.json()
    text = payload.get("text") if isinstance(payload, dict) else None
    return {"text": text if isinstance(text, str) else ""}


def _redirect_stdout_to_stderr() -> None:
    # Libraries that write progress to stdout must not corrupt protocol data.
    # A frozen GUI executable may have no standard Python streams at all.
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    sys.stdout = sys.stderr
    try:
        os.dup2(sys.stderr.fileno(), 1)
    except OSError:
        pass


def _watch_parent(connection: socket.socket) -> None:
    # A crashed parent cannot run cleanup. Stop even if the main worker
    # thread is stuck in native inference or a network read at that time.
    while True:
        try:
            readable, _, _ = select.select([connection], [], [], .5)
            if readable and connection.recv(1, socket.MSG_PEEK) == b"":
                os._exit(0)
        except OSError:
            os._exit(0)
        threading.Event().wait(.2)


def _progress_writer(protocol, request: dict):
    def progress(done, total):
        protocol.write(json.dumps({"id": request["id"], "progress": [done, total]}) + "\n")
        protocol.flush()

    return progress


def _load_whisper(request: dict):
    from faster_whisper import WhisperModel
    from services.speech.whisper_sources import cached_model_path, is_custom_model, model_revision
    name = request["model"]
    path = name
    if is_custom_model(name) or model_revision(name):
        path = cached_model_path(name)
    return WhisperModel(path, **request["options"])


def _transcribe_whisper(model, request: dict, protocol=None) -> dict:
    if model is None:
        raise RuntimeError("Whisper model is not loaded")
    audio = request["audio_path"]
    if request.get("numpy_audio"):
        import numpy as np
        audio_path = audio
        audio = np.load(audio_path, allow_pickle=False)
        # Don't retain raw preview audio while native inference is
        # running: a parent crash must not leave it on disk.
        os.unlink(audio_path)
    segments, info = model.transcribe(audio, **request["options"])
    # faster-whisper decodes as ``segments`` is consumed, so each segment's end
    # says how far into the recording the decode has got.
    progress = _progress_writer(protocol, request) if request.get("report_position") else None
    results = []
    for s in segments:
        if progress is not None:
            progress(s.end, info.duration)
        result = {"text": s.text, "start": s.start, "end": s.end,
                  **{name: getattr(s, name, None) for name in _WHISPER_SCORES}}
        if request["options"].get("word_timestamps"):
            result["words"] = [{"word": w.word, "start": w.start, "end": w.end}
                               for w in s.words or ()]
        results.append(result)
    return {"segments": results,
            "info": {"language": info.language,
                     "language_probability": info.language_probability}}


def _run_operation(op, request: dict, model, protocol, prepared: PreparedUpload) -> dict:
    """Every operation but ``whisper_load``, which replaces the worker's model."""
    if op == "discover_whisper_models":
        from services.speech.whisper_sources import discover_hub_models_in_process
        return {"models": discover_hub_models_in_process(
            request["repo_id"], request.get("subfolder", ""))}
    if op == "whisper_transcribe":
        return _transcribe_whisper(model, request, protocol)
    if op == "download_model":
        from services.speech.hf_access import _download_model_files_in_process
        progress = _progress_writer(protocol, request)
        return {"path": _download_model_files_in_process(request["model"], progress)}
    if op == "openai_prepare":
        return prepared.prepare(request)
    if op == "openai_transcribe":
        return openai_transcribe(request, prepared.take(request))
    if op == "assemblyai_transcribe":
        return assemblyai_transcribe(request)
    if op == "inline_transcribe":
        from services.audio.inline_audio import upload

        return {"text": upload(request)}
    if op == "cohere_transcribe":
        return cohere_transcribe(request)
    if op == "ping":
        return {"ready": True}
    raise ValueError("Unknown isolated worker operation")


def main():
    port = int(os.environ.pop("OPENWHISPER_WORKER_PORT"))
    token = os.environ.pop("OPENWHISPER_WORKER_TOKEN")
    connection = socket.create_connection(("127.0.0.1", port), timeout=10.)
    connection.sendall(token.encode("ascii"))
    connection.settimeout(None)
    protocol = connection.makefile("w", encoding="utf-8", buffering=1)
    incoming = connection.makefile("r", encoding="utf-8")
    _redirect_stdout_to_stderr()

    threading.Thread(
        target=_watch_parent, args=(connection,), name="worker-parent-watch", daemon=True
    ).start()
    model = None
    prepared = PreparedUpload()
    for line in incoming:
        request = {}
        try:
            request = json.loads(line)
            op = request["op"]
            if op == "whisper_load":
                model = _load_whisper(request)
                result = {}
            else:
                result = _run_operation(op, request, model, protocol, prepared)
            response = {"id": request["id"], "result": result}
        except Exception as exc:
            # The parent keeps the last stderr lines and logs them if this
            # worker stops; the reply carries only the one-line message.
            traceback.print_exc(file=sys.stderr)
            response = {"id": request.get("id"), "error": str(exc),
                        "status_code": getattr(exc, "status_code", None),
                        "code": getattr(exc, "code", None)}
        protocol.write(json.dumps(response, ensure_ascii=True) + "\n")
        protocol.flush()


if __name__ == "__main__":
    main()
