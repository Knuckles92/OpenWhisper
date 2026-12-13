"""Timestamped PNGs kept with a meeting's recording, outside its shared notes."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

_NAME = re.compile(r"snap-(\d{9})-([0-9a-f]{32})\.png")


def screenshot_name(seconds: int) -> str:
    if not 0 <= seconds < 1_000_000_000:
        raise ValueError("Invalid screenshot time")
    return f"snap-{seconds:09d}-{uuid4().hex}.png"


def is_screenshot(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def timestamp(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    return f"{hours:02d}:{rest // 60:02d}:{rest % 60:02d}"


def list_screenshots(spool: str) -> list[tuple[int, Path]]:
    if not spool:
        return []
    try:
        return sorted(
            (int(match[1]), path)
            for path in Path(spool).glob("snap-*.png")
            if (match := _NAME.fullmatch(path.name)) and not path.is_symlink() and path.is_file()
        )
    except OSError:
        return []
