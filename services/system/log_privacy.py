"""Find what a log gives away about its owner, and take it out of a copy.

Logs name files, computers, microphones and the signed-in user, because that
is what makes them useful here. A copy meant for someone else rarely needs
any of it. The checks are patterns over free text: they find what the app is
known to write, and can't promise to catch everything.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

SECRET = "secret"
USER = "user"
FILE = "file"
COMPUTER = "computer"
DEVICE = "device"
ADDRESS = "address"
CUSTOM = "custom"

#: Every kind, in the order a list shows them.
KINDS = (SECRET, USER, FILE, COMPUTER, DEVICE, ADDRESS, CUSTOM)

REPLACEMENTS = {
    SECRET: "[key]",
    USER: "[user]",
    FILE: "[file]",
    COMPUTER: "[computer]",
    DEVICE: "[device]",
    ADDRESS: "[address]",
    CUSTOM: "[hidden]",
}

#: Shorter names would match inside ordinary words.
MIN_NAME_LENGTH = 3

#: Account names that are also everyday log words. Only their place in a path
#: is private, so they are never looked for on their own.
_ORDINARY_USERS = frozenset({
    "admin", "administrator", "app", "audio", "default", "error", "guest", "home",
    "host", "info", "local", "model", "owner", "public", "root", "system", "test",
    "user", "users", "warning", "windows",
})

_HEADER = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - [A-Z]+ - (?P<logger>[^\r\n]*?) - "
)

# A path in an exception's repr doubles its backslashes, hence the [\\/]+.
_HOME = re.compile(
    r"(?:\b[A-Za-z]:[\\/]+Users|(?<![\w.])/(?:Users|home))[\\/]+"
    r"(?P<user>[^\\/:*?\"'<>|\r\n]+)(?=[\\/]|[\"'\s:,;)]|$)",
    re.IGNORECASE,
)
_HOME_PREFIX = re.compile(
    r"^.*?(?:[A-Za-z]:[\\/]+Users|/(?:Users|home))[\\/]+[^\\/]+[\\/]+"
    # The app's own data folder is the same for everyone, and worth reading.
    r"(?:(?:AppData[\\/]+Local|Library[\\/]+Application Support|\.local[\\/]+share)"
    r"[\\/]+OpenWhisper[\\/]+(?:recordings[\\/]+)?)?",
    re.IGNORECASE,
)

_MEDIA = r"(?:wav|mp3|m4a|mp4|aac|ogg|oga|opus|flac|webm|wma|aiff?|mov|mkv|avi|mpe?g|txt|md|docx?|pdf|json|srt|vtt|png|jpe?g|zip)"

_CODE_FILE = re.compile(r"\.(?:py[cdw]?|so[.\d]*|dll|exe|dylib|qss|svg)$", re.IGNORECASE)

_FILES = (
    # Messages that end in, or set off, a name the user chose. The name may
    # hold spaces, so the words around it are what mark where it stops.
    re.compile(
        r"(?:Processing uploaded audio file|Uploaded audio file not found|"
        r"Re-transcribing audio file|Audio file not found for re-transcription|"
        r"Saved recording|Removed old recording|Deleted saved recording|"
        r"Saved recording already absent): (?P<file>[^\r\n]+)"
    ),
    re.compile(r"Could not create recordings folder (?P<file>[^\r\n]+)"),
    re.compile(r"Audio saved to (?P<file>[^\r\n]+?) at \d{4}-\d{2}-\d{2} "),
    re.compile(r"Failed to save audio to (?P<file>[^\r\n]+?): "),
    re.compile(r"Failed to (?:remove|delete saved) recording (?P<file>[^\r\n]+?): "),
    re.compile(r"Audio preview: (?P<file>[^\r\n]+?), \d+\.\d+ MB"),
    re.compile(r"Batch file (?P<file>[^\r\n]+?) failed: "),
    re.compile(r"Could not read (?P<file>[^\r\n]+?) as audio: "),
    # A quoted absolute path, as exceptions print them.
    re.compile(r"'(?P<file>(?:[A-Za-z]:[\\/]|\\\\|/)[^'\r\n]+)'"),
    re.compile(r"\"(?P<file>(?:[A-Za-z]:[\\/]|\\\\|/)[^\"\r\n]+)\""),
    re.compile(rf"(?P<file>[^\\/\s:*?\"'<>|,()\[\]]+\.{_MEDIA})\b", re.IGNORECASE),
)

_ADDRESSES = (
    re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\d)"),
    re.compile(r"(?<![\w:.])(?:[0-9a-fA-F]{1,4}:){4,7}[0-9a-fA-F]{1,4}(?![\w:])"),
    re.compile(r"(?<![\w:.])(?:[0-9a-fA-F]{1,4}:){1,6}(?::[0-9a-fA-F]{1,4}){1,6}(?![\w:])"),
    re.compile(r"(?<![\w-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![\w-])"),
    re.compile(r"(?<![\w.-])[\w-]+(?:\.[\w-]+)*\.(?:ts\.net|local|lan)\b", re.IGNORECASE),
)
#: This computer talking to itself says nothing about its owner.
_NOT_PRIVATE_ADDRESS = re.compile(r"127\.|0\.0\.0\.0$|255\.255\.255\.255$")

#: What a message must hold before the patterns below are worth trying.
_HINT_ADDRESS = re.compile(r"\d\.\d|[0-9a-f][:-][0-9a-f:]|@|\.(?:ts\.net|local|lan)\b", re.I)
_HINT_SECRET = re.compile(r"[psr]k-|hf_|gh[pousr]_|xox|AIza|bearer|key|token|secret|password", re.I)

_SECRETS = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\b(?:hf|gh[pousr]|xox[abprs])[_-][A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bBearer\s+(?P<secret>[A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
    re.compile(
        r"\b(?:api[_-]?key|access[_-]?token|token|secret|password)[\"']?\s*[=:]\s*[\"']?"
        r"(?P<secret>[A-Za-z0-9._~+/=-]{8,})",
        re.IGNORECASE,
    ),
)

# The app's own messages about paired computers and microphones, matched
# after the time, level and logger. A name learned from one is then looked
# for in the whole log, tracebacks included.
_COMPUTER_MESSAGES = (
    re.compile(r"Remote engine client (?P<name>[^\r\n]+?) (?:disconnected: |dropped after an error)"),
    re.compile(r" for paired computer (?P<name>[^\r\n]+)"),
    re.compile(r"Paired computer (?P<name>[^\r\n]+?) switched this computer to "),
    re.compile(r"(?:Pairing request from|Paired remote engine device) (?P<q>['\"])(?P<name>[^\r\n]+?)(?P=q) (?:at|from) "),
    re.compile(r"Paired with remote engine host (?P<name>[^\r\n]+?) at "),
    re.compile(r"The paired host (?P<name>[^\r\n]+?) moved from "),
    re.compile(r"Renamed the paired host to (?P<name>[^\r\n]+)"),
    re.compile(r"(?:Model|MCP|Record) request \S+ from (?P<name>[^\r\n]+?) failed"),
    re.compile(r"Remote \S+ request from (?P<name>[^\r\n]+?) failed"),
    re.compile(r"(?:Runtime change|Model switch) from (?P<name>[^\r\n]+?) failed"),
    re.compile(r"^(?P<name>[^\r\n]+?) changed this computer's MCP settings"),
)
_DEVICE_MESSAGES = (
    re.compile(
        r"^(?P<name>[^\r\n]+?) stopped delivering audio; "
        r"recording continues on (?P<other>[^\r\n]+)"
    ),
    re.compile(r"^Couldn't (?:open|switch to) (?P<name>[^\r\n]+?): "),
    re.compile(r"^Microphone device: (?P<name>[^\r\n]+?) \(index \d"),
    re.compile(r"^Loopback device matches default render device: (?P<name>[^\r\n]+)"),
    re.compile(r"^No loopback device matches default render device '(?P<name>[^\r\n]+?)'; "),
)
_NAME_HINTS = (
    "emote engine ", "aired computer ", "aired host ", "Pairing request ", " request ",
    " change from ", " switch from ", " MCP settings", "stopped delivering", "Couldn't ",
    "Microphone device: ", "default render device",
)
_NOT_A_DEVICE = re.compile(r"the default input|input device \d+|None", re.IGNORECASE)


@dataclass(frozen=True)
class PrivateSpan:
    """One private stretch of a text, as character offsets."""

    start: int
    end: int
    kind: str


@dataclass
class KnownNames:
    """Names the app already holds, so they are found wherever they turn up."""

    users: list[str] = field(default_factory=list)
    computers: list[str] = field(default_factory=list)
    devices: list[str] = field(default_factory=list)


def known_names() -> KnownNames:
    """This account's names: the user, this computer, paired ones and microphones."""
    import getpass
    import platform
    from pathlib import Path

    names = KnownNames()
    for read in (getpass.getuser, lambda: Path.home().name):
        try:
            names.users.append(read())
        except Exception:
            # No account name on this system; paths still give the folder away.
            continue
    names.computers.append(platform.node())
    try:
        from services.remote_asr.settings import load_client_pairing, load_host_devices

        pairing = load_client_pairing()
        if pairing is not None:
            names.computers += [pairing.host_name, pairing.paired_name]
        names.computers += [
            str(device.get("name") or "")
            for device in load_host_devices()
            if isinstance(device, dict)
        ]
    except Exception:
        logger.warning("Couldn't read the paired computers' names", exc_info=True)
    try:
        from services.settings import SettingsKey, settings_manager

        saved = SettingsKey.AUDIO_INPUT_PRIORITY.read(settings_manager.load_all_settings())
        names.devices += [
            str(entry.get("name") or "") for entry in saved if isinstance(entry, dict)
        ]
    except Exception:
        logger.warning("Couldn't read the saved microphones' names", exc_info=True)
    return names


def _names_pattern(names: Iterable[str]) -> re.Pattern | None:
    wanted = {name.strip() for name in names}
    wanted = {name for name in wanted if len(name) >= MIN_NAME_LENGTH}
    if not wanted:
        return None
    # Longest first, so "Front desk PC" isn't found as "Front desk" and " PC".
    choices = "|".join(re.escape(name) for name in sorted(wanted, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{choices})(?!\w)", re.IGNORECASE)


class LogPrivacy:
    """The private parts of some log text, found once and hidden by kind.

    Spans never overlap: a user name inside a file's path stays its own span,
    so showing file names doesn't also show whose they are.
    """

    def __init__(
        self,
        texts: Sequence[str],
        known: KnownNames | None = None,
        *,
        words: Iterable[str] = (),
    ):
        self.texts = list(texts)
        self._known = known or KnownNames()
        self._computers = set(self._known.computers)
        self._devices = set(self._known.devices)
        for text in self.texts:
            self._learn(text)
        # The same few messages make up most of a log; each is searched once.
        self._seen: dict[str, list[PrivateSpan]] = {}
        self._found = [self._scan(text) for text in self.texts]
        self._seen.clear()
        self.words: tuple[str, ...] = ()
        self.spans = self._found
        self.set_words(words)

    def set_words(self, words: Iterable[str]) -> None:
        """Also find these, whatever they are. They win over every other kind."""
        self.words = tuple(dict.fromkeys(w for w in (w.strip() for w in words) if w))
        if not self.words:
            self.spans = self._found
            return
        choices = "|".join(
            re.escape(w) for w in sorted(self.words, key=len, reverse=True)
        )
        pattern = re.compile(choices, re.IGNORECASE)
        self.spans = [
            _resolve([
                [PrivateSpan(*match.span(), CUSTOM) for match in pattern.finditer(text)],
                found,
            ])
            for text, found in zip(self.texts, self._found)
        ]

    def counts(self) -> Counter[str]:
        """How many places each kind was found in."""
        return Counter(span.kind for spans in self.spans for span in spans)

    def redacted(self, index: int, hidden: Collection[str]) -> tuple[str, list[PrivateSpan]]:
        """One text with the ``hidden`` kinds replaced, and where every find is now."""
        text = self.texts[index]
        parts: list[str] = []
        moved: list[PrivateSpan] = []
        length = at = 0
        for span in self.spans[index]:
            before = text[at:span.start]
            shown = (
                REPLACEMENTS[span.kind] if span.kind in hidden else text[span.start:span.end]
            )
            parts += (before, shown)
            start = length + len(before)
            length = start + len(shown)
            moved.append(PrivateSpan(start, length, span.kind))
            at = span.end
        parts.append(text[at:])
        return "".join(parts), moved

    def redacted_text(self, hidden: Collection[str]) -> str:
        return "".join(self.redacted(i, hidden)[0] for i in range(len(self.texts)))

    def _learn(self, text: str) -> None:
        # Every one of these messages is rare, and cheap to rule out.
        if not any(hint in text for hint in _NAME_HINTS):
            return
        head = _HEADER.match(text)
        if head is None:
            return
        message = text[head.end():]
        about_devices = head["logger"].startswith(("services.audio.", "meeting.capture."))
        for patterns, names in (
            (_COMPUTER_MESSAGES, self._computers),
            (_DEVICE_MESSAGES if about_devices else (), self._devices),
        ):
            for pattern in patterns:
                match = pattern.search(message)
                if match is None:
                    continue
                for key, name in match.groupdict().items():
                    if key != "q" and name and not _NOT_A_DEVICE.fullmatch(name.strip()):
                        names.add(name.strip())

    @property
    def _name_patterns(self) -> list[tuple[str, re.Pattern]]:
        cached = self.__dict__.get("_compiled")
        if cached is None:
            users = [u for u in self._known.users if u.strip().lower() not in _ORDINARY_USERS]
            found = (
                (USER, _names_pattern(users)),
                (COMPUTER, _names_pattern(self._computers)),
                (DEVICE, _names_pattern(self._devices)),
            )
            cached = self.__dict__["_compiled"] = [(k, p) for k, p in found if p]
        return cached

    def _scan(self, text: str) -> list[PrivateSpan]:
        head = _HEADER.match(text)
        body = head.end() if head else 0
        message = text[body:]
        spans = self._seen.get(message)
        if spans is None:
            spans = self._seen[message] = self._scan_message(message)
        return [PrivateSpan(s.start + body, s.end + body, s.kind) for s in spans]

    def _scan_message(self, text: str) -> list[PrivateSpan]:
        def every(kind: str, patterns: Iterable[re.Pattern]) -> list[PrivateSpan]:
            return [
                PrivateSpan(*match.span(kind if kind in match.re.groupindex else 0), kind)
                for pattern in patterns
                for match in pattern.finditer(text)
            ]

        addresses = [
            span
            for span in (every(ADDRESS, _ADDRESSES) if _HINT_ADDRESS.search(text) else ())
            if not _NOT_PRIVATE_ADDRESS.match(text, span.start, span.end)
        ]
        names = [span for kind, pattern in self._name_patterns for span in every(kind, [pattern])]
        return _resolve([
            every(SECRET, _SECRETS) if _HINT_SECRET.search(text) else [],
            every(USER, [_HOME]) if "/" in text or "\\" in text else [],
            names,
            self._file_spans(text) if "." in text or "/" in text or "\\" in text else [],
            addresses,
        ])

    @staticmethod
    def _file_spans(text: str) -> list[PrivateSpan]:
        spans = []
        for pattern in _FILES:
            for match in pattern.finditer(text):
                start, end = match.span("file")
                path = text[start:end]
                if _CODE_FILE.search(path):
                    # Which source file failed is what a traceback is for.
                    continue
                home = _HOME_PREFIX.match(path)
                spans.append(PrivateSpan(start + (home.end() if home else 0), end, FILE))
        return spans


def _resolve(groups: Iterable[Iterable[PrivateSpan]]) -> list[PrivateSpan]:
    """Keep earlier groups whole and cut later ones around them.

    What is cut stays marked: a computer's name inside a file name must not
    let the rest of that name through.
    """
    kept: list[PrivateSpan] = []
    for group in groups:
        for span in sorted(group, key=lambda s: (s.start - s.end, s.start)):
            pieces = [(span.start, span.end)]
            for other in kept:
                if other.start >= span.end or other.end <= span.start:
                    continue
                pieces = [
                    piece
                    for start, end in pieces
                    for piece in ((start, min(end, other.start)), (max(start, other.end), end))
                    if piece[0] < piece[1]
                ]
            kept += [PrivateSpan(start, end, span.kind) for start, end in pieces]
    return sorted(kept, key=lambda s: s.start)
