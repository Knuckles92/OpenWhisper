"""ONNX speaker-embedding wrapper for diarization.

Runs a WeSpeaker-family speaker-verification model with onnxruntime on CPU.
onnxruntime is imported lazily so this module can be imported (and the rest
of Meeting Mode can run) on machines without the dependency; every
onnxruntime failure is normalized into ``EmbedderUnavailable`` so callers
have a single error surface to degrade on.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Optional

import numpy as np

from meeting.diarize.fbank import SAMPLE_RATE, apply_cmn, compute_fbank

logger = logging.getLogger(__name__)

#: Minimum audio length for a usable embedding; shorter segments return None.
MIN_AUDIO_SECONDS = 0.8


def has_local_speaker_runtime() -> bool:
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return False
    return True


class EmbedderUnavailable(Exception):
    """Raised when the ONNX runtime or model cannot produce embeddings."""


class SpeakerEmbedder:
    """Computes L2-normalized speaker embeddings from 16 kHz mono audio."""

    def __init__(self, model_path: str) -> None:
        """Load the ONNX model on the CPU execution provider.

        Args:
            model_path: Path to the speaker-embedding ONNX model file.

        Raises:
            EmbedderUnavailable: onnxruntime is missing, or the model failed
                to load.
        """
        self.model_path = model_path
        self._session = None
        self._input_name: Optional[str] = None
        self._length_name: Optional[str] = None
        self._output_name: Optional[str] = None
        try:
            import onnxruntime  # imported lazily; optional dependency

            options = onnxruntime.SessionOptions()
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = 1
            self._session = onnxruntime.InferenceSession(
                model_path,
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            inputs = self._session.get_inputs()
            self._input_name = inputs[0].name
            for extra in inputs[1:]:
                if "len" in extra.name.lower():
                    self._length_name = extra.name
                    break
            outputs = [item.name for item in self._session.get_outputs()]
            if "embs" in outputs:
                self._output_name = "embs"
        except Exception as exc:
            raise EmbedderUnavailable(
                f"Failed to load speaker embedding model '{model_path}': {exc}"
            ) from exc
        logger.info("Speaker embedder loaded: %s (input '%s')",
                    model_path, self._input_name)

    @property
    def available(self) -> bool:
        """True when the ONNX session is loaded and usable."""
        return self._session is not None

    def embed(self, audio_f32_16k: np.ndarray) -> np.ndarray | None:
        """Compute one speaker embedding for a segment of audio.

        Pipeline: 80-dim log-mel fbank -> cepstral mean normalization ->
        batch dim -> ONNX session -> squeeze -> L2 normalization.

        Args:
            audio_f32_16k: 1-D float32 mono audio at 16 kHz in [-1, 1].

        Returns:
            Float32 embedding of shape [D], L2-normalized; None when the
            audio is shorter than ``MIN_AUDIO_SECONDS`` or yields no usable
            features.

        Raises:
            EmbedderUnavailable: The ONNX session failed (any runtime error).
        """
        if self._session is None:
            raise EmbedderUnavailable("Speaker embedder has no loaded session")

        audio = np.asarray(audio_f32_16k, dtype=np.float32).reshape(-1)
        if audio.size < int(MIN_AUDIO_SECONDS * SAMPLE_RATE):
            return None

        feats = compute_fbank(audio)
        if feats.shape[0] == 0:
            return None
        feats = apply_cmn(feats)
        batch = feats[np.newaxis, :, :].astype(np.float32)  # [1, T, 80]

        feeds = {self._input_name: batch}
        if self._length_name:
            feeds[self._length_name] = np.array([batch.shape[1]], dtype=np.int64)

        try:
            output_names = [self._output_name] if self._output_name else None
            outputs = self._session.run(output_names, feeds)
        except Exception as exc:
            raise EmbedderUnavailable(
                f"Speaker embedding inference failed: {exc}"
            ) from exc

        embedding = np.asarray(outputs[0], dtype=np.float32).squeeze()
        if embedding.ndim != 1:
            embedding = embedding.reshape(-1)
        norm = float(np.linalg.norm(embedding))
        if not np.isfinite(norm) or norm < 1e-8:
            return None
        return (embedding / norm).astype(np.float32)


class RemoteSpeakerEmbedder:
    """Computes L2-normalized speaker embeddings on a paired OpenWhisper host.

    Matches the ``SpeakerEmbedder`` interface (``available``, ``embed``) without
    importing ``onnxruntime`` on the client. Any offline or protocol failure
    flips ``available`` to False and raises ``EmbedderUnavailable`` so Meeting
    Mode degrades cleanly to channel-level labels.
    """

    def __init__(
        self,
        *,
        client: Any | None = None,
        connect_fn: Callable[[], Any] | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._timeout_s = float(timeout_s)
        self._owns_client = client is None
        self._available = False
        if client is None:
            try:
                from services.remote_asr.meeting_client import RemoteMeetingClient

                client = RemoteMeetingClient(connect_fn=connect_fn)
            except Exception as exc:
                raise EmbedderUnavailable(
                    f"Remote speaker embedder client unavailable: {exc}"
                ) from exc
        self._client = client
        try:
            caps = self._client.capabilities()
        except Exception as exc:
            self.close()
            raise EmbedderUnavailable(
                f"Could not reach paired host for speaker identification: {exc}"
            ) from exc
        if caps.get("speaker_diarization") is not True:
            self.close()
            raise EmbedderUnavailable(
                "Speaker identification is not enabled or no speaker model is "
                "installed on the paired host."
            )
        self._available = True
        logger.info("Remote speaker embedder connected to paired host")

    @property
    def available(self) -> bool:
        """True while the paired host can compute speaker embeddings."""
        return self._available

    def embed(self, audio_f32_16k: np.ndarray) -> np.ndarray | None:
        """Request one L2-normalized float32 speaker embedding from the host.

        Args:
            audio_f32_16k: 1-D float32 mono audio at 16 kHz in [-1, 1].

        Returns:
            L2-normalized float32 embedding of shape ``[D]``, or None when the
            audio is shorter than ``MIN_AUDIO_SECONDS`` or unusable.

        Raises:
            EmbedderUnavailable: Host is offline, disabled, or failed.
        """
        if not self._available:
            raise EmbedderUnavailable("Remote speaker embedder is unavailable")

        audio = np.asarray(audio_f32_16k, dtype=np.float32).reshape(-1)
        if audio.size < int(MIN_AUDIO_SECONDS * SAMPLE_RATE):
            return None

        try:
            embedding = self._client.speaker_embed(audio, timeout_s=self._timeout_s)
        except Exception as exc:
            self._available = False
            raise EmbedderUnavailable(
                f"Remote speaker embedding failed: {exc}"
            ) from exc

        if embedding is None:
            return None
        arr = np.asarray(embedding, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(arr))
        if not np.isfinite(norm) or norm < 1e-8:
            return None
        return (arr / norm).astype(np.float32)

    def close(self) -> None:
        """Close the dedicated host connection if owned by this embedder."""
        self._available = False
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                logger.debug("Closing remote speaker embedder raised", exc_info=True)

