"""Bounded recovery for a single complete 16 kHz recording or file window.

Workers using the native binding may have no NumPy installation.
"""
from __future__ import annotations

SAMPLE_RATE = 16000
_MAX_DEPTH = 2


def _quiet_midpoint(samples) -> int:
    """Pick the quietest 50 ms near the center, breaking ties by proximity."""
    middle = len(samples) // 2
    frame = SAMPLE_RATE // 20
    # Leave a second per side and keep each piece at most ~2/3 of the input.
    radius = min(middle - SAMPLE_RATE, len(samples) // 6, SAMPLE_RATE // 2) // frame

    def energy(center):
        window = samples[center - frame // 2:center + frame // 2]
        return sum(float(x) ** 2 for x in window), abs(center - middle)

    return min((middle + i * frame for i in range(-radius, radius + 1)), key=energy)


def decode_with_recovery(samples, decode, limits, *, depth=0):
    """Retry explicit length limits, keeping a result only if every piece succeeds.

    At most seven calls (four final pieces). Never infer a failure from the
    transcript itself, which can legitimately contain repeated words.
    """
    try:
        return decode(samples)
    except limits:
        if depth >= _MAX_DEPTH or len(samples) < 2 * SAMPLE_RATE:
            raise

    # Leave the exception handler before decoding again so the failed call's
    # traceback, partial result and any GPU tensors can be released.
    cut = _quiet_midpoint(samples)
    left = decode_with_recovery(samples[:cut], decode, limits, depth=depth + 1)
    right = decode_with_recovery(samples[cut:], decode, limits, depth=depth + 1)
    offset = cut / SAMPLE_RATE
    return dict(
        text=" ".join(filter(None, (left["text"].strip(), right["text"].strip()))),
        segments=left["segments"] + [
            dict(seg, start=seg["start"] + offset, end=seg["end"] + offset)
            for seg in right["segments"]
        ],
    )
