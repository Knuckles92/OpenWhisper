"""Run a deterministic, size-balanced shard of the pytest suite.

Sharding at the test-file level before pytest starts avoids paying full-suite
collection overhead (hundreds of modules) on every CI runner while ensuring the
union of all shards covers every ``test_*.py`` file exactly once.
"""

from __future__ import annotations

import argparse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def discover_test_files(tests_dir: Path, *, relative_to: Path | None = None) -> list[tuple[str, int]]:
    """Return ``(path_str, size_bytes)`` for every ``test_*.py`` under ``tests_dir``."""
    base = relative_to.resolve() if relative_to is not None else None
    discovered: list[tuple[str, int]] = []
    for path in sorted(tests_dir.rglob("test_*.py")):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if base is not None:
            try:
                label = resolved.relative_to(base).as_posix()
            except ValueError:
                label = resolved.as_posix()
        else:
            label = path.as_posix()
        discovered.append((label, resolved.stat().st_size))
    discovered.sort(key=lambda item: item[0])
    return discovered


def partition_test_files(
    files: list[tuple[str, int]],
    total_shards: int,
) -> list[list[str]]:
    """Partition ``files`` into ``total_shards`` balanced, disjoint lists.

    Uses greedy longest-processing-time-first (LPT) bin packing by file byte
    size, with deterministic tie-breaking on path and shard index.
    """
    if total_shards < 1:
        raise ValueError(f"total_shards must be >= 1, got {total_shards}")
    ordered = sorted(files, key=lambda item: (-item[1], item[0]))
    buckets: list[list[str]] = [[] for _ in range(total_shards)]
    weights: list[int] = [0] * total_shards
    for path_str, size in ordered:
        idx = min(range(total_shards), key=lambda i: (weights[i], i))
        buckets[idx].append(path_str)
        weights[idx] += size
    for bucket in buckets:
        bucket.sort()
    return buckets


def select_shard(
    tests_dir: Path,
    shard: int,
    total_shards: int,
    *,
    relative_to: Path | None = REPO_ROOT,
) -> tuple[list[str], int, int]:
    """Return ``(selected_paths, total_file_count, selected_bytes)`` for 1-based ``shard``."""
    if total_shards < 1:
        raise ValueError(f"total_shards must be >= 1, got {total_shards}")
    if not (1 <= shard <= total_shards):
        raise ValueError(f"shard must be in 1..{total_shards}, got {shard}")
    discovered = discover_test_files(tests_dir, relative_to=relative_to)
    if not discovered:
        raise ValueError(f"No test_*.py files found under {tests_dir}")
    sizes = dict(discovered)
    partitions = partition_test_files(discovered, total_shards)
    selected = partitions[shard - 1]
    selected_bytes = sum(sizes[p] for p in selected)
    return selected, len(discovered), selected_bytes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True, help="1-based shard index")
    parser.add_argument("--total", type=int, required=True, help="Total number of shards")
    parser.add_argument(
        "--tests-dir",
        type=Path,
        default=REPO_ROOT / "tests",
        help="Directory containing test_*.py files (default: tests/)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print selected test files and exit without running pytest",
    )
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to pytest (prefix with --)",
    )
    args = parser.parse_args(argv)

    pytest_args = list(args.pytest_args)
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]

    selected, total_files, selected_bytes = select_shard(
        args.tests_dir,
        args.shard,
        args.total,
    )
    print(
        f"Shard {args.shard}/{args.total}: {len(selected)}/{total_files} test files "
        f"({selected_bytes / 1024:.0f} KB)",
        flush=True,
    )
    if args.dry_run:
        for path in selected:
            print(path)
        return 0
    if not selected:
        return 0

    import pytest

    return int(pytest.main([*pytest_args, *selected]))


if __name__ == "__main__":
    raise SystemExit(main())
