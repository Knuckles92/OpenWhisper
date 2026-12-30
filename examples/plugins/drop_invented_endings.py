# /// openwhisper
# {
#   "api": 1,
#   "id": "openwhisper.drop-invented-endings",
#   "name": "Drop invented endings",
#   "version": "1.0.1",
#   "description": "Remove text local Whisper likely made up at the end of a dictation, such as a thank-you nobody said. It judges by Whisper's scores and can be wrong.",
#   "triggers": ["before_cleanup"],
#   "options": {
#     "phrases": "you, thank you, thank you for watching, thanks for watching, thank you for watching and see you next time, thank you so much for watching, please subscribe, like and subscribe, subscribe to my channel, please like and subscribe, see you in the next video, subtitles by the amara org community, transcription by castingwords, captions by, dziękuję, dziękuje, dziękuję za uwagę, dziękuje za uwagę, dziękuję za oglądanie, dzięki za oglądanie, koniec"
#   }
# }
# ///
"""Based on KubaMiszcz's filter in https://github.com/Knuckles92/OpenWhisper/pull/254.

Whisper scores up to 30 seconds of speech at once, so one bad score can cover
real words too. Every rule therefore needs a second sign before it drops text,
and only the end of the dictation is examined.
"""
import re

#: Whisper's own limits for a decode that is silence, a guess or a loop.
SILENCE = 0.6
GUESSED = -1.0
LOOPED = 2.4
#: Below this Whisper was unsure. Real words said several times score well
#: above it, although they look like a loop.
UNSURE = -0.8
#: A listed phrase is dropped when it is likelier than this to be silence.
MAYBE_SILENCE = 0.3
#: Characters a second. Nobody talks faster than the first (Whisper timed a
#: normal "Dziękuję." at 28), and a phrase slower than the second was stretched
#: over a hum or a pause, often to 30 seconds.
TOO_FAST = 40.0
TOO_SLOW = 2.0


def normalized(text):
    return " ".join(re.sub(r"[^\w\s]+", " ", text.lower()).split())


def invented(segment, previous, phrases):
    confidence = segment.get("avg_logprob", 0.0)
    silence = segment.get("no_speech_prob", 0.0)
    retried = segment.get("temperature", 0.0) > 0
    if confidence < GUESSED and (retried or silence > SILENCE):
        return True
    if confidence < UNSURE and segment.get("compression_ratio", 0.0) > LOOPED:
        return True
    said = normalized(segment["text"])
    pace = len(segment["text"]) / max(segment["end_s"] - segment["start_s"], 0.01)
    if said in phrases:
        return (pace > TOO_FAST or pace < TOO_SLOW
                or confidence < UNSURE or silence > MAYBE_SILENCE)
    repeated = previous is not None and said == normalized(previous["text"])
    return pace > TOO_FAST and (retried or confidence < UNSURE or repeated)


def trim_ending(text, dropped):
    """Drop the trailing segments from ``text``, keeping earlier whitespace."""
    tail = "".join("".join(s["text"].split()) for s in dropped)
    if not tail:
        return None
    pos = len(text)
    for ch in reversed(tail):
        while pos > 0 and text[pos - 1].isspace():
            pos -= 1
        if pos == 0 or text[pos - 1] != ch:
            return None
        pos -= 1
    return text[:pos].rstrip()


def handle(request, options):
    segments = request.get("segments") or []
    # Without scores (other engines, or text reused from the live preview)
    # there is nothing to judge by.
    if not segments or any("avg_logprob" not in s for s in segments):
        return {}
    phrases = {normalized(p) for p in options["phrases"].split(",")} - {""}
    end = len(segments)
    while end and invented(segments[end - 1], segments[end - 2] if end > 1 else None, phrases):
        end -= 1
    if end == len(segments):
        return {}
    if not end:
        # Pastes nothing, but History keeps the words.
        return {"cancel": True}
    text = request.get("text")
    if isinstance(text, str):
        trimmed = trim_ending(text, segments[end:])
        if trimmed:
            return {"text": trimmed}
    return {"text": " ".join(s["text"] for s in segments[:end])}
