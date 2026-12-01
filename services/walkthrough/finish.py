"""Turn a stopped walkthrough into its document; job worker thread.

Each section is transcribed on its own, through the same call a dictation
uses, so every engine works and no engine needs to report timestamps.
"""

from __future__ import annotations

import logging
import tempfile
import wave
from pathlib import Path
from typing import Callable, Optional, Sequence

from services.walkthrough.sections import clip_stretches, split_recording
from services.walkthrough.session import (
    Note,
    Shot,
    Storyboard,
    WalkthroughResult,
    WalkthroughSession,
)

logger = logging.getLogger(__name__)


def transcribe_sections(
    audio_path: str,
    board: Storyboard,
    transcribe: Callable[[str], str],
    *,
    before_each: Callable[[int, int], None] = lambda index, total: None,
) -> tuple[list[str], list[Note]]:
    """The words of each section, one more than there are screenshots, and the notes.

    Args:
        audio_path: The whole recording.
        board: Where it is cut, which pieces each section reads, and the
            stretches held for a note, which no section reads.
        transcribe: Decodes one WAV path to text.
        before_each: Called with (index, total) before each clip is
            decoded; it may raise to stop (a Cancel).
    """
    with tempfile.TemporaryDirectory(prefix="openwhisper-walkthrough-") as folder:
        try:
            clips = split_recording(Path(audio_path), board.cuts_s, Path(folder),
                                    leave_out_s=board.notes_s)
            held = clip_stretches(Path(audio_path), board.notes_s, Path(folder))
        except (OSError, ValueError, wave.Error):
            # Every word above the first screenshot beats losing them.
            logger.warning("Could not cut the walkthrough audio; transcribing it whole", exc_info=True)
            before_each(1, 1)
            return [transcribe(audio_path)] + [""] * len(board.shots), []
        total = len(clips) + len(held)
        decoded = []
        for index, clip in enumerate([*clips, *held], start=1):
            before_each(index, total)
            decoded.append((transcribe(str(clip.path)) if clip.path is not None else "").strip())
    words, said = decoded[:len(clips)], decoded[len(clips):]
    texts = [" ".join(words[piece] for piece in pieces if words[piece]) for pieces in board.sections]
    notes = [Note(text, board.section_at(start))
             for text, (start, _end) in zip(said, board.notes_s, strict=True) if text]
    return texts, notes


def marked_text(texts: Sequence[str], shots: int) -> str:
    """The sections' words with ``[Screenshot N]`` where each screenshot sits."""
    parts = []
    for index, text in enumerate(texts):
        if (text or "").strip():
            parts.append(text.strip())
        if index < shots:
            parts.append(f"[Screenshot {index + 1}]")
    return "\n\n".join(parts)


def build_documents(
    session: WalkthroughSession,
    shots: Sequence[Shot],
    texts: Sequence[str],
    raw_texts: Sequence[str],
    *,
    duration_s: float,
    notes: Sequence[Note] = (),
) -> WalkthroughResult:
    """Write the walkthrough's Markdown, PDF, Word document and manifest into its folder.

    ``notes`` go into the manifest only, with the section they were said in.
    """
    from services.walkthrough.document import (
        Section,
        Walkthrough,
        markdown,
        write_manifest,
        write_markdown,
        write_pdf,
    )
    from services.walkthrough.word import write_docx

    def held(index: int) -> tuple[str, ...]:
        return tuple(note.text for note in notes if note.section == index)

    sections = [
        Section(text=texts[index], shot=shot.path, kept_at_s=shot.kept_at_s, notes=held(index))
        for index, shot in enumerate(shots)
    ]
    sections.append(Section(text=texts[len(shots)], notes=held(len(shots))))
    from services.walkthrough import library

    folder = session.folder()
    number = library.read_number(folder)
    if number is None:
        number = library.allocate_number(folder.parent)
    walkthrough = Walkthrough(
        started_at=session.started_at, duration_s=duration_s, sections=tuple(sections),
        number=number,
    )
    document_format, page_size = document_settings()
    markdown_path = write_markdown(walkthrough, folder, document_format=document_format)
    pdf = write_pdf(walkthrough, folder, page_size=page_size, document_format=document_format)
    write_docx(walkthrough, folder, page_size=page_size, document_format=document_format)
    write_manifest(walkthrough, folder)
    # A resumed recording held the original images for Cancel. Once committed,
    # removed images must stay out of both the capture folder and record sync.
    for name in session.pending_removals:
        (folder / name).unlink(missing_ok=True)
    (folder / "draft.json").unlink(missing_ok=True)
    try:
        library.consolidate_resumed_audio(folder, session.audio_name)
    except (OSError, ValueError):
        logger.warning("Could not consolidate the finished walkthrough's audio", exc_info=True)
    text = marked_text(texts, len(shots))
    raw = marked_text(raw_texts, len(shots))
    return WalkthroughResult(
        folder=folder,
        pdf=pdf,
        markdown=markdown_path,
        clipboard_text=markdown(
            walkthrough, folder=folder, absolute_images=True, document_format=document_format,
        ),
        history_text=text,
        history_raw=raw if raw != text else None,
        shots=len(shots),
        duration_s=duration_s,
        first_shot=shots[0].path if shots else None,
        number=number,
    )


def document_settings(settings=None):
    """The saved ``(DocumentFormat, QPageSize or None)``; None is the locale's paper."""
    from PyQt6.QtGui import QPageSize

    from services.settings import (
        WalkthroughPageSize,
        resolve_walkthrough_page_size,
        resolve_walkthrough_show_about,
        resolve_walkthrough_show_captions,
        resolve_walkthrough_show_details,
        resolve_walkthrough_title,
        settings_manager,
    )
    from services.walkthrough.document import DocumentFormat

    if settings is None:
        settings = settings_manager.load_all_settings()
    document_format = DocumentFormat(
        title=resolve_walkthrough_title(settings),
        details=resolve_walkthrough_show_details(settings),
        about=resolve_walkthrough_show_about(settings),
        captions=resolve_walkthrough_show_captions(settings),
    )
    page_ids = {
        WalkthroughPageSize.LETTER: QPageSize.PageSizeId.Letter,
        WalkthroughPageSize.A4: QPageSize.PageSizeId.A4,
    }
    page_id = page_ids.get(resolve_walkthrough_page_size(settings))
    return document_format, QPageSize(page_id) if page_id is not None else None


def kept_note(session: Optional[WalkthroughSession]) -> str:
    """Where a failed walkthrough's screenshots are, for its error status, or ""."""
    if session is None:
        return ""
    if session.has_recovery_audio():
        return " — open Saved Walkthroughs and choose Recover draft"
    if session.shot_count == 0:
        return ""
    return f" — screenshots kept in {session.folder()}"
