"""Persistent walkthrough documents, review, recovery and opt-in retention.

Only local, regular files directly inside a capture are accepted. Review removes
images from the document, not the original PNGs, so a correction is reversible.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
import time
import wave
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from services.walkthrough.session import Note, Shot, WalkthroughResult, WalkthroughSession
from services.walkthrough.storage import DOCX_NAME, MANIFEST_NAME, MARKDOWN_NAME, PDF_NAME

if TYPE_CHECKING:
    from services.walkthrough.document import Walkthrough

DRAFT_NAME = "draft.json"
AUDIO_NAME = "audio.wav"
PREFERENCES_NAME = "retention.json"
COUNTER_NAME = "counter.json"
_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:-\d+)?\Z")
_SHOT = re.compile(r"shot-[1-9]\d*\.png\Z")
_RESUMED_AUDIO = re.compile(r"audio-[0-9a-f]{32}\.wav\Z")
_REF_NUMBER = re.compile(r"^(?:#?w(?:alkthrough|t)?[-_\s#]?|#)?0*([1-9]\d{0,8})$", re.IGNORECASE)
#: An earlier write-up, kept when a newer one took its place: write-up-1.md is the first.
_EARLIER = re.compile(r"write-up-([1-9]\d*)\.(?:md|pdf|docx)\Z")
_FIXED = {DRAFT_NAME, AUDIO_NAME, "walkthrough.json", "walkthrough.md", "walkthrough.pdf",
          "walkthrough.docx", "write-up.md", "write-up.pdf", "write-up.docx",
          "walkthrough.original.json"}


def atomic_json(path: Path, value) -> None:
    """Replace a checkpoint only after its complete contents are durable."""
    fd, temporary = tempfile.mkstemp(prefix=".checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def publish_files(stage: Path, folder: Path, names: tuple[str, ...],
                  *, remove: tuple[str, ...] = ()) -> None:
    """Publish rendered artifacts together, rolling back a failed file replacement."""
    previous = stage / ".previous"
    previous.mkdir()
    existed = set()
    for name in (*names, *remove):
        target = folder / name
        if target.exists() or target.is_symlink():
            source = local_file(folder, name)
            shutil.copyfile(source, previous / name)
            existed.add(name)
    published = []
    removed = []
    try:
        for name in remove:
            if name in existed:
                (folder / name).unlink()
                removed.append(name)
        for name in names:
            os.replace(stage / name, folder / name)
            published.append(name)
    except OSError:
        for name in reversed(published + removed):
            if name in existed:
                os.replace(previous / name, folder / name)
            else:
                (folder / name).unlink(missing_ok=True)
        raise


def local_file(folder: Path, name: str) -> Path:
    if not isinstance(name, str) or Path(name).name != name or "/" in name or "\\" in name:
        raise ValueError("Invalid walkthrough filename")
    path = folder / name
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe walkthrough file: {name}")
    return path


def read_json(path: Path):
    if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Unsafe or oversized walkthrough metadata")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Walkthrough metadata must be an object")
    return value


def _seconds(value) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid walkthrough time")
    return value


def _shot_file(folder: Path, name, *, required: bool = True) -> Path | None:
    if name is not None and not (isinstance(name, str) and _SHOT.fullmatch(name)):
        raise ValueError("Invalid screenshot name")
    if not name:
        return None
    try:
        return local_file(folder, name)
    except ValueError:
        if required:
            raise
        return None  # an omitted PNG deleted by hand just can't come back


def load_document(folder: Path) -> Walkthrough:
    # The Qt renderer loads only here and below: recovery and retention run
    # on the startup worker, which must not import it.
    from services.walkthrough import document

    value = read_json(folder / MANIFEST_NAME)
    if value.get("version") != document.MANIFEST_VERSION:
        raise ValueError("Unsupported walkthrough version")
    sections = []
    for section in value["sections"]:
        shot = _shot_file(folder, section.get("shot"))
        omitted = _shot_file(folder, section.get("omitted_shot"), required=False)
        stamp = section.get("kept_at_s")
        notes = section.get("notes", [])
        if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
            raise ValueError("Invalid walkthrough notes")
        sections.append(document.Section(str(section["text"]), shot,
                                         _seconds(stamp) if stamp is not None else None,
                                         None if shot else omitted, tuple(notes)))
    raw_number = value.get("number")
    number = raw_number if type(raw_number) is int and raw_number >= 1 else None
    return document.Walkthrough(datetime.fromisoformat(value["started_at"]),
                                _seconds(value["duration_s"]), tuple(sections),
                                number=number)


def format_number(number: int | None) -> str:
    """User-facing reference label for a walkthrough number, e.g. ``W-001``."""
    if type(number) is not int or number < 1:
        return ""
    return f"W-{number:03d}"


def parse_ref_number(ref: str) -> int | None:
    """Parse ``W-001``, ``#001``, ``001``, ``1``, or ``wt-001`` into its positive integer."""
    if not isinstance(ref, str):
        return None
    match = _REF_NUMBER.fullmatch(ref.strip())
    return int(match.group(1)) if match else None


def read_number(folder: Path) -> int | None:
    """Read the persisted walkthrough number from ``folder/walkthrough.json``, if any."""
    manifest_path = folder / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        value = read_json(manifest_path)
    except (OSError, ValueError, TypeError):
        return None
    raw = value.get("number")
    return raw if type(raw) is int and raw >= 1 else None


def folder_numbers(root: Path) -> dict[Path, int]:
    """Stable reference number for every walkthrough folder under ``root``.

    Folders with a saved ``number`` keep it; legacy folders without one get
    deterministic chronological numbers starting at 1 without mutating disk.
    """
    folders = list(reversed(entries(root)))  # oldest first
    assigned: dict[Path, int] = {}
    used: set[int] = set()
    unnumbered: list[Path] = []
    for folder in folders:
        num = read_number(folder)
        if num is not None and num not in used:
            assigned[folder] = num
            used.add(num)
        else:
            unnumbered.append(folder)
    candidate = 1
    for folder in unnumbered:
        while candidate in used:
            candidate += 1
        assigned[folder] = candidate
        used.add(candidate)
        candidate += 1
    return assigned


def number_for(folder: Path, root: Path | None = None) -> int | None:
    """Reference number for ``folder`` (saved, else chronological fallback)."""
    saved = read_number(folder)
    if saved is not None:
        return saved
    parent = root if root is not None else folder.parent
    return folder_numbers(parent).get(folder)


def allocate_number(root: Path) -> int:
    """Reserve and persist the next monotonic walkthrough number under ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    last = 0
    counter_path = root / COUNTER_NAME
    if counter_path.is_file():
        try:
            saved = read_json(counter_path).get("last", 0)
            if type(saved) is int and saved > 0:
                last = saved
        except (OSError, ValueError, TypeError):
            pass
    existing = folder_numbers(root)
    if existing:
        last = max(last, max(existing.values()))
    number = last + 1
    try:
        atomic_json(counter_path, {"last": number})
    except OSError:
        pass
    return number


def resolve_folder(root: Path, ref: str) -> Path | None:
    """Resolve a walkthrough by ``#001`` / ``1``, ``latest``, or exact folder name."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    token = ref.strip()
    folders = entries(root)
    if not folders:
        return None
    if token.casefold() == "latest":
        finished = [p for p in folders if (p / MANIFEST_NAME).is_file()]
        return finished[0] if finished else folders[0]
    if _FOLDER.fullmatch(token):
        target = root / token
        if target in folders:
            return target
    wanted = parse_ref_number(token)
    if wanted is not None:
        numbers = folder_numbers(root)
        for folder, num in numbers.items():
            if num == wanted:
                return folder
    return None


def held_notes(walkthrough: Walkthrough) -> list[Note]:
    """The notes held for the agent, each before the next screenshot the documents show."""
    notes, shown = [], 0
    for section in walkthrough.sections:
        notes += [Note(text, shown) for text in section.notes]
        if section.shot:
            shown += 1
    return notes


def written_up(folder: Path) -> bool:
    """Whether ``folder``'s documents are an AI write-up, not the words as spoken."""
    return (folder / "write-up.pdf").is_file() and (folder / "write-up.md").is_file()


def write_up_names(version: int | None = None) -> tuple[str, str, str]:
    """The Markdown, PDF and Word names of write-up ``version``; None is the latest."""
    stem = "write-up" if version is None else f"write-up-{int(version)}"
    return f"{stem}.md", f"{stem}.pdf", f"{stem}.docx"


def earlier_write_ups(folder: Path) -> list[int]:
    """The earlier write-ups kept in ``folder``, oldest first.

    The latest, write-up.md, is the one after the last of them.
    """
    if not written_up(folder):
        return []
    found = set()
    for path in folder.iterdir():
        match = _EARLIER.fullmatch(path.name)
        if match and path.suffix == ".md":
            version = int(match[1])
            md, pdf, _docx = write_up_names(version)
            if (folder / pdf).is_file() and (folder / md).is_file():
                found.add(version)
    return sorted(found)


def load_result(folder: Path, *, spoken: bool = False,
                version: int | None = None) -> WalkthroughResult:
    """``folder``'s walkthrough: its latest write-up, an earlier ``version``, or as spoken."""
    from services.walkthrough import document
    from services.walkthrough.write_up import _IMAGE

    walkthrough = load_document(folder)
    shots = [section.shot for section in walkthrough.sections if section.shot]
    written = not spoken and written_up(folder)
    md_name, pdf_name, _docx = write_up_names(version) if written else (
        MARKDOWN_NAME, PDF_NAME, DOCX_NAME)
    pdf = local_file(folder, pdf_name)
    md = local_file(folder, md_name)
    # Normalize image paths from disk; never reuse another computer's paths.
    names = {shot.name for shot in shots}
    text = md.read_text(encoding="utf-8")
    def absolute(match):
        name = match[2].strip("<>")
        if name not in names:
            return ""
        return f"![{match[1]}]({document._image_target(folder / name, folder, True)})"
    text = _IMAGE.sub(absolute, text)
    parts = []
    number = 0
    for section in walkthrough.sections:
        if section.text.strip():
            parts.append(section.text.strip())
        if section.shot:
            number += 1
            parts.append(f"[Screenshot {number}]")
    history = "\n\n".join(parts)
    number = walkthrough.number if walkthrough.number is not None else number_for(folder)
    return WalkthroughResult(folder, pdf, md, text, history, None, len(shots),
                             walkthrough.duration_s, shots[0] if shots else None, written,
                             number=number)


def entries(root: Path) -> list[Path]:
    if not root.exists() or root.is_symlink():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                   and _FOLDER.fullmatch(p.name)
                   and ((p / MANIFEST_NAME).is_file() or (p / DRAFT_NAME).is_file())),
                  reverse=True)


def save_review(folder: Path, texts: list[str], keep: list[bool],
                order: list[int] | None = None) -> WalkthroughResult:
    """Regenerate all four documents; keep omitted images and the original manifest.

    Every write-up is kept as it is: one written from the old words is still
    the user's, and Review offers to write it up again from the new ones.

    ``texts`` and ``keep`` follow the sections as Review shows them, and
    ``order`` names the saved section each one is (the saved order when None),
    so a moved screenshot takes the words that led to it along.
    """
    from services.walkthrough import document
    from services.walkthrough.finish import document_settings
    from services.walkthrough.word import write_docx

    original = load_document(folder)
    count = len(original.sections)
    order = list(range(count)) if order is None else list(order)
    if len(texts) != count or len(keep) != count or sorted(order) != list(range(count)):
        raise ValueError("The document changed; reopen Review")
    def revise(section, text, included):
        image = section.shot or section.omitted
        return replace(section, text=text, shot=image if included else None,
                       omitted=None if included else image)
    updated = replace(original, sections=tuple(
        revise(original.sections[index], text, included)
        for index, text, included in zip(order, texts, keep, strict=True)))
    fmt, page_size = document_settings()
    # Render in isolation first: a failed PDF cannot destroy the saved document.
    with tempfile.TemporaryDirectory(prefix=".review-", dir=folder) as staging:
        stage = Path(staging)
        staged = replace(updated, sections=tuple(
            replace(s, shot=s.shot and stage / s.shot.name,
                    omitted=s.omitted and stage / s.omitted.name) for s in updated.sections))
        for s in updated.sections:
            if s.shot or s.omitted:
                shutil.copyfile(s.shot or s.omitted, stage / (s.shot or s.omitted).name)
        document.write_markdown(staged, stage, document_format=fmt)
        document.write_pdf(staged, stage, document_format=fmt, page_size=page_size)
        write_docx(staged, stage, document_format=fmt, page_size=page_size)
        document.write_manifest(staged, stage)
        if not (folder / "walkthrough.original.json").exists():
            atomic_json(folder / "walkthrough.original.json", read_json(folder / MANIFEST_NAME))
        publish_files(stage, folder, (MARKDOWN_NAME, PDF_NAME, DOCX_NAME, MANIFEST_NAME))
    return load_result(folder, spoken=True)


def write_up_parts(text: str) -> list[tuple[str, str]]:
    """A write-up's Markdown cut after each screenshot that has a line of its own.

    Each part is the words before a screenshot and that screenshot's line as
    written, indent included, so a screenshot inside a list item stays in it.
    Words after the last screenshot make a last part whose line is "".
    """
    from services.walkthrough.write_up import _IMAGE

    parts, words = [], []
    for line in text.splitlines():
        if _IMAGE.fullmatch(line.strip()):
            parts.append(("\n".join(words).strip("\n"), line))
            words = []
        else:
            words.append(line)
    rest = "\n".join(words).strip("\n")
    if rest.strip() or not parts:
        parts.append((rest, ""))
    return parts


def join_write_up(parts: list[tuple[str, str]]) -> str:
    """The Markdown ``write_up_parts`` cut, in the parts' (possibly new) order."""
    blocks = []
    for words, line in parts:
        if words.strip():
            blocks.append(words.strip("\n"))
        if line:
            blocks.append(line)
    return "\n\n".join(blocks)


def write_up_shot(folder: Path, line: str) -> Path | None:
    """The screenshot a write-up ``line`` shows, when it is one of ``folder``'s."""
    from services.walkthrough.write_up import _IMAGE

    match = _IMAGE.fullmatch(line.strip())
    if match is None:
        return None
    try:
        return _shot_file(folder, match[2].strip("<>"), required=False)
    except ValueError:
        return None  # not one of this walkthrough's screenshots


def save_write_up(folder: Path, text: str, *, version: int | None = None) -> WalkthroughResult:
    """Rebuild a write-up's Markdown, PDF and Word document from edited Markdown.

    ``version`` is an earlier write-up to save in place; None is the latest.
    The look a spoken note asked for is never saved with a write-up, so the
    rebuilt documents have the usual look.
    """
    from services.walkthrough.document import Look
    from services.walkthrough.write_up import _write

    if not written_up(folder) or (version is not None
                                  and version not in earlier_write_ups(folder)):
        raise ValueError("This walkthrough has no write-up to save")
    return _write(load_result(folder, version=version), text.strip(), Look(), version=version)


def retry_write_up(folder: Path, *, instructions: str | None = None,
                   cancel_event=None) -> WalkthroughResult:
    """Write ``folder`` up again: with ``instructions``, or Settings' when None."""
    from services.settings import (
        resolve_walkthrough_write_up_agent,
        resolve_walkthrough_write_up_instructions,
        resolve_walkthrough_write_up_notes,
        settings_manager,
    )
    from services.walkthrough.write_up import write_up

    result = load_result(folder, spoken=True)
    settings = settings_manager.load_all_settings()
    walkthrough = load_document(folder)
    shots = [s.shot for s in walkthrough.sections if s.shot]
    if instructions is None:
        instructions = resolve_walkthrough_write_up_instructions(settings)
    return write_up(result, shots, agent=resolve_walkthrough_write_up_agent(settings),
                    instructions=instructions.strip(),
                    follow_notes=resolve_walkthrough_write_up_notes(settings),
                    notes=held_notes(walkthrough), cancel_event=cancel_event)


def draft_audio_name(draft: dict) -> str:
    if draft.get("version") == 1:
        return AUDIO_NAME
    journal = draft.get("journal_id")
    if draft.get("version") == 2 and isinstance(journal, str) and re.fullmatch(r"[0-9a-f]{32}", journal):
        return f"audio-{journal}.wav"
    raise ValueError("Unsupported or invalid walkthrough draft")


def draft_has_audio(folder: Path) -> bool:
    try:
        audio = local_file(folder, draft_audio_name(read_json(folder / DRAFT_NAME)))
        _check_wav(audio)
        return True
    except (EOFError, OSError, ValueError, wave.Error):
        return False


def _check_wav(path: Path) -> None:
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        if not frames:
            raise ValueError("The recording is empty")
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != wav.getnchannels() * wav.getsampwidth():
            raise ValueError("The WAV is incomplete")


def consolidate_resumed_audio(folder: Path, name: str) -> None:
    """Keep the completed narration in audio.wav once the draft has been committed."""
    if _RESUMED_AUDIO.fullmatch(name):
        os.replace(local_file(folder, name), folder / AUDIO_NAME)
        for path in folder.glob("audio-*.wav"):
            if _RESUMED_AUDIO.fullmatch(path.name) and not path.is_symlink():
                path.unlink()


def attach_draft_audio(folder: Path, source: Path) -> None:
    """Attach a complete, readable PCM WAV to an interrupted draft."""
    destination = folder / draft_audio_name(read_json(local_file(folder, DRAFT_NAME)))
    if draft_has_audio(folder):
        return
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        shutil.copyfile(source, temporary)
        _check_wav(temporary)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def find_draft_audio(folder: Path, recordings: Path, *, recording_file: str | None = None) -> None:
    """Retry this draft's journal and attach only a WAV carrying its exact ID."""
    if draft_has_audio(folder):
        return
    journal = read_json(local_file(folder, DRAFT_NAME)).get("journal_id")
    if isinstance(journal, str) and re.fullmatch(r"[0-9a-f]{32}", journal):
        if recording_file is not None:
            from services.audio.recording_journal import recover_recordings

            recover_recordings(recording_file, str(recordings), journal_id=journal)
        matches = list(recordings.glob(f"recording_*-recovered-{journal}.wav"))
        if len(matches) == 1:
            attach_draft_audio(folder, local_file(recordings, matches[0].name))
            return
    raise FileNotFoundError("No matching audio is available yet. Retry recovery or choose the saved WAV.")


def attach_recovered_audio(root: Path, recordings: Path) -> int:
    """Join a draft to its journal's idempotently recovered WAV, even on a later restart."""
    count = 0
    for folder in entries(root):
        if (folder / MANIFEST_NAME).exists() or draft_has_audio(folder):
            continue
        try:
            find_draft_audio(folder, recordings)
            count += 1
        except (EOFError, OSError, ValueError, KeyError, TypeError, wave.Error):
            continue
    return count


def recovery_session(folder: Path, *, resume: bool = False) -> WalkthroughSession:
    draft = read_json(folder / DRAFT_NAME)
    audio_name = draft_audio_name(draft)
    audio = local_file(folder, audio_name)
    session = WalkthroughSession(started_at=datetime.fromisoformat(draft["started_at"]),
                                  make_folder=lambda _: folder)
    session.recovering = not resume
    session.audio_name = audio_name
    # Reconstitute only successfully written screenshots. No writer is needed.
    from concurrent.futures import Future
    last = 0.0
    for item in draft["shots"]:
        name = item["shot"]
        if not _SHOT.fullmatch(name):
            raise ValueError("Invalid screenshot name")
        stamp = _seconds(item["kept_at_s"])
        if stamp < last:
            raise ValueError("Unordered screenshot times")
        last = stamp
        try:
            path = local_file(folder, name)
        except ValueError:
            continue  # a crash may precede the PNG write
        from PyQt6.QtGui import QImage
        if QImage(str(path)).isNull():
            continue
        session._shots.append(Shot(len(session._shots) + 1, path, stamp))
        saved = Future()
        saved.set_result(True)
        session._saves.append(saved)
    # Held for the agent, so cut out of the sections; null runs to the end.
    end = 0.0
    for start, stop in draft.get("notes_s", []):
        start = _seconds(start)
        stop = math.inf if stop is None else _seconds(stop)
        if start < end or stop < start:
            raise ValueError("Unordered note times")
        end = stop
        session._notes.append((start, stop))
    session._folder = folder
    removed = draft.get("pending_removals", [])
    kept = {shot.path.name for shot in session._shots}
    if not isinstance(removed, list) or any(not isinstance(name, str) or not _SHOT.fullmatch(name)
                                            or name in kept for name in removed):
        raise ValueError("Invalid removed screenshot names")
    session.pending_removals = set(removed)
    if resume:
        with wave.open(str(audio), "rb") as wav:
            duration = wav.getnframes() / wav.getframerate()
        session.prepare_continuation(draft, duration)
    else:
        session.close()
    return session


def retention_days(root: Path) -> int:
    try:
        value = read_json(root / PREFERENCES_NAME)["days"]
        return value if type(value) is int and 0 <= value <= 3650 else 0
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def set_retention(root: Path, days: int) -> None:
    if type(days) is not int or not 0 <= days <= 3650:
        raise ValueError("Keep captures for 0–3650 days; 0 means forever")
    root.mkdir(parents=True, exist_ok=True)
    atomic_json(root / PREFERENCES_NAME, {"days": days})


def expired_entries(root: Path, *, now: float | None = None) -> list[Path]:
    days = retention_days(root)
    if not days:
        return []
    cutoff = (time.time() if now is None else now) - days * 86400
    return [folder for folder in entries(root)
            if not (folder / DRAFT_NAME).exists()
            and (folder / MANIFEST_NAME).is_file()
            and (folder / MANIFEST_NAME).stat().st_mtime < cutoff]


def delete_entry(folder: Path) -> None:
    """Refuse links and unexpected files instead of recursively deleting user data."""
    if folder.is_symlink() or not _FOLDER.fullmatch(folder.name):
        raise ValueError("Not a walkthrough folder")
    files = list(folder.iterdir())
    if any(p.is_symlink() or not p.is_file()
           or (p.name not in _FIXED and not _SHOT.fullmatch(p.name) and not _RESUMED_AUDIO.fullmatch(p.name)
               and not _EARLIER.fullmatch(p.name)) for p in files):
        raise ValueError("Folder contains extra files; remove it in your file manager")
    for path in files:
        path.unlink()
    folder.rmdir()


def prune(root: Path) -> int:
    removed = 0
    for folder in expired_entries(root):
        try:
            delete_entry(folder)
            removed += 1
        except (OSError, ValueError):
            continue
    return removed
