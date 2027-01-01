"""Where version 3 is published, read from a small file on GitHub.

Version 3 is a separate application with its own installer, so the ordinary
update path must never install it (:data:`NEXT_APP_MAJOR`). The move file is a
release asset at a fixed address in this repository. It names the version 3
release, which may live in either allowed repository, so that choice is not
built into the app. While the file does not exist there is nothing to offer.
See ``docs/moving-to-v3.md``.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Final, Mapping, Optional, Tuple

from services.update.update_contract import VALID_EDITIONS, parse_strict_version

#: First major version that is not an update of this application.
NEXT_APP_MAJOR: Final[int] = 3

# Not a version tag, so neither release track can select this release.
MOVE_FILE_URL: Final[str] = (
    "https://github.com/Knuckles92/OpenWhisper/releases/download/"
    "v3-move/move.json"
)
MAX_MOVE_FILE_BYTES: Final[int] = 64 * 1024
# Built in, so a wrong or tampered move file cannot send anyone elsewhere.
ALLOWED_REPOS: Final[Tuple[str, ...]] = (
    "Knuckles92/OpenWhisper",
    "Knuckles92/RustyWhisper",
)
_SCHEMA_VERSION: Final[int] = 1
_AUDIENCES: Final[Tuple[str, ...]] = ("beta", "everyone")
_PLATFORMS: Final[Tuple[str, ...]] = ("windows", "macos")
_MAX_PACKAGE_BYTES: Final[int] = 2 * 1024 * 1024 * 1024
_TAG_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_FILE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class MovePackage:
    """One version 3 installer with the checks its download must pass."""

    name: str
    url: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class MoveOffer:
    """The version 3 release this copy may move to."""

    version: str
    release_url: str
    #: By platform, for this copy's edition. A platform without one (always
    #: Linux, whose package manager owns the app) gets ``release_url`` only.
    packages: Mapping[str, MovePackage]


def is_next_app(version: Tuple[int, int, int]) -> bool:
    """Whether a release is version 3 or later, which is not an update."""
    return version[0] >= NEXT_APP_MAJOR


def parse_move_file(
    raw: bytes, *, edition: str, beta_track: bool
) -> Optional[MoveOffer]:
    """Return the offer in ``raw``, or ``None`` when it is not for this copy.

    Raises:
        ValueError: The file is malformed or names something not allowed. No
            part of it may be used.
    """
    if len(raw) > MAX_MOVE_FILE_BYTES:
        raise ValueError("The move file is too large")
    payload = _mapping(json.loads(raw.decode("utf-8")), "move file")
    if payload.get("schema_version") != _SCHEMA_VERSION:
        raise ValueError("Unsupported move file schema")
    version = _text(payload, "version")
    if not is_next_app(parse_strict_version(version)):
        raise ValueError("The move file does not name a version 3 release")
    repo = _text(payload, "repo")
    if repo not in ALLOWED_REPOS:
        raise ValueError("The move file names a repository that is not allowed")
    tag = _matching(payload, "tag", _TAG_RE)
    audience = _text(payload, "audience")
    if audience not in _AUDIENCES:
        raise ValueError("The move file has an unknown audience")
    packages = _parse_packages(
        payload.get("packages"),
        base_url=f"https://github.com/{repo}/releases/download/{tag}",
    )
    if audience == "beta" and not beta_track:
        return None
    return MoveOffer(
        version=version,
        release_url=f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}",
        packages=packages.get(edition, {}),
    )


def _parse_packages(raw: Any, *, base_url: str) -> Dict[str, Dict[str, MovePackage]]:
    """Parse every edition, so a mistake in one is noticed by every copy."""
    result: Dict[str, Dict[str, MovePackage]] = {}
    for edition, platforms in _mapping(raw, "packages").items():
        if edition not in VALID_EDITIONS:
            raise ValueError("The move file has an unknown edition")
        result[edition] = {}
        for platform, entry in _mapping(platforms, edition).items():
            if platform not in _PLATFORMS:
                raise ValueError("The move file has an unknown platform")
            fields = _mapping(entry, platform)
            name = _matching(fields, "name", _FILE_NAME_RE)
            size = fields.get("size")
            if type(size) is not int or not 0 < size <= _MAX_PACKAGE_BYTES:
                raise ValueError("The move file has an invalid package size")
            result[edition][platform] = MovePackage(
                name=name,
                url=f"{base_url}/{name}",
                size_bytes=size,
                sha256=_matching(fields, "sha256", _SHA256_RE),
            )
    return result


def _mapping(value: Any, label: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"The move file's {label} is not an object")
    return value


def _text(fields: Mapping[str, Any], key: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"The move file has no {key}")
    return value


def _matching(fields: Mapping[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    value = _text(fields, key)
    if not pattern.fullmatch(value):
        raise ValueError(f"The move file has an invalid {key}")
    return value
