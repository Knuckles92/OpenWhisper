"""Fail when app code uses a function, attribute or module that doesn't exist.

2.9.21 shipped three buttons that called functions that were never written.
mypy sees that, but CI runs it on a list of modules those files aren't on, and
the whole app has over 2,000 older typing complaints. This checks all app code
for that one kind of mistake, and compares it with a baseline of the reports
that were already there and are false alarms.

mypy only reads the code for one platform at a time, so this runs it for
Linux, Windows and macOS.

    uv run --locked python scripts/check_missing_names.py            # check
    uv run --locked python scripts/check_missing_names.py --update   # rewrite the baseline

Read a new report before updating the baseline: it is usually a crash. The
baseline matches the locked Linux environment CI uses; other systems can
have packages installed that change a few reports.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "scripts" / "mypy_missing_names.ini"
BASELINE = ROOT / "scripts" / "missing_names_baseline.txt"
TARGETS = ("main.py", "config.py", "services", "meeting", "transcriber", "ui_qt")
PLATFORMS = ("linux", "win32", "darwin")
CODES = ("attr-defined", "call-arg", "import-not-found", "name-defined")

_ERROR = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+): error: (?P<message>.*?)\s+\[(?P<code>[a-z-]+)\]$"
)
# The suggestion changes when an unrelated name is added.
_SUGGESTION = re.compile(r"; maybe .*\?$")
_IGNORED = (
    # An attribute set to None in __init__ and filled in later.
    re.compile(r'^"None" has no attribute '),
    # PyQt6's stubs leave out connect()'s connection type.
    re.compile(r'^Too many arguments for "connect" of "pyqtBoundSignal"$'),
)
# ctypes.WinDLL or os.getuid: missing only from another platform's library.
_STANDARD_LIBRARY = re.compile(r"^Module has no attribute ")

Problem = tuple[str, str]  # (path, "message  [code]")


def parse(output: str) -> dict[Problem, set[int]]:
    """The reports this check is about, with the lines each one is on."""
    problems: dict[Problem, set[int]] = defaultdict(set)
    for text in output.splitlines():
        match = _ERROR.match(text)
        if match is None or match["code"] not in CODES:
            continue
        message = _SUGGESTION.sub("", match["message"])
        if any(pattern.match(message) for pattern in _IGNORED):
            continue
        path = match["path"].replace("\\", "/")
        problems[path, f"{message}  [{match['code']}]"].add(int(match["line"]))
    return dict(problems)


def merge(by_platform: list[dict[Problem, set[int]]]) -> dict[Problem, set[int]]:
    """Every platform's reports, less names only another platform's library has."""
    merged: dict[Problem, set[int]] = defaultdict(set)
    for problems in by_platform:
        for problem, lines in problems.items():
            if _STANDARD_LIBRARY.match(problem[1]):
                lines = lines.intersection(
                    *(other.get(problem, set()) for other in by_platform)
                )
            if lines:
                merged[problem] |= lines
    return dict(merged)


def new_problems(
    found: dict[Problem, set[int]], baseline: Counter[Problem]
) -> dict[Problem, set[int]]:
    """Reports there are more of than the baseline has. Line numbers don't count."""
    return {p: lines for p, lines in found.items() if len(lines) > baseline[p]}


def read_baseline(text: str) -> Counter[Problem]:
    baseline: Counter[Problem] = Counter()
    for line in text.splitlines():
        if line and not line.startswith("#"):
            count, path, message = line.split("\t", 2)
            baseline[path, message] = int(count)
    return baseline


def format_baseline(found: dict[Problem, set[int]]) -> str:
    header = (
        "# Known false alarms: count, file, mypy's message.\n"
        "# Written by scripts/check_missing_names.py --update.\n"
    )
    return header + "".join(
        f"{len(lines)}\t{path}\t{message}\n"
        for (path, message), lines in sorted(found.items())
    )


def run_mypy(platform: str) -> dict[Problem, set[int]]:
    result = subprocess.run(
        [
            sys.executable, "-m", "mypy", "--config-file", str(CONFIG),
            "--platform", platform,
            # One cache for all platforms would be thrown away by each run.
            "--cache-dir", str(ROOT / ".mypy_cache" / f"missing-names-{platform}"),
            "--no-pretty", "--no-color-output", "--show-error-codes",
            "--hide-error-context", "--no-error-summary", *TARGETS,
        ],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
    )
    # 0: no errors; 1: errors found; anything else: mypy itself failed.
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise SystemExit(f"mypy failed for {platform}:\n{result.stdout[-4000:]}{result.stderr}")
    return parse(result.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--update", action="store_true", help="rewrite the baseline")
    options = parser.parse_args(argv)

    with ThreadPoolExecutor(len(PLATFORMS)) as pool:
        found = merge(list(pool.map(run_mypy, PLATFORMS)))

    if options.update:
        BASELINE.write_text(format_baseline(found), encoding="utf-8", newline="\n")
        print(f"Wrote {len(found)} known reports to {BASELINE.relative_to(ROOT).as_posix()}")
        return 0

    baseline = read_baseline(BASELINE.read_text(encoding="utf-8"))
    problems = new_problems(found, baseline)
    if not problems:
        print("No new uses of names that don't exist.")
        gone = sum(1 for p, count in baseline.items() if len(found.get(p, ())) < count)
        if gone:
            print(f"{gone} baseline entries can go: run this with --update.")
        return 0

    for (path, message), lines in sorted(problems.items()):
        known = baseline[path, message]
        note = f"  ({known} of these are in the baseline)" if known else ""
        for line in sorted(lines):
            print(f"{path}:{line}: {message}{note}")
    print(
        "\nThis code uses something that doesn't exist, which is a crash when it runs."
        "\nIf it does exist and mypy can't see it, add a type annotation, or a"
        "\n`# type: ignore[code]` that says why."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
