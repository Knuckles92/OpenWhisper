"""Rerun failed CI jobs when every failure was an unacquired hosted runner.

GitHub Actions occasionally cancels queued hosted runner jobs (especially
``macos-15`` arm64 runners during capacity constraints) before any step starts,
leaving ``runner_id: 0``, ``runner_name: ""``, ``steps: []``, and the check-run
annotation ``The job was not acquired by Runner of type hosted even after
multiple attempts``.

This script evaluates a completed ``.github/workflows/ci.yml`` workflow run and
triggers ``rerun-failed-jobs`` only when:

1. The run belongs to ``.github/workflows/ci.yml`` on ``push`` or
   ``pull_request``, concluded with ``failure``, and is below ``--max-attempts``.
2. No newer ``ci.yml`` run has superseded the same head repository, branch, and
   event.
3. At least one job in the completed attempt was cancelled before acquiring a
   runner (zero steps, no assigned runner, matching GitHub check-run
   annotation), and every other non-success job is solely an aggregator gate
   whose upstream shard/dependency was unacquired.

Genuine test failures, build errors, timeouts after starting, and manual or
concurrency cancellations are never retried.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
ELIGIBLE_EVENTS = frozenset({"push", "pull_request"})
DEFAULT_MAX_ATTEMPTS = 3
UNACQUIRED_ANNOTATION_SUBSTRING = "the job was not acquired by runner of type hosted"

# Aggregator job name -> exact names or prefixes of its upstream jobs in ci.yml.
# Including ``macOS tests`` keeps pre-unsharding PR runs handled cleanly too;
# when ``macOS tests`` runs directly without shard jobs, no upstream shard jobs
# exist in the attempt, so a failure on ``macOS tests`` itself is only retried
# if ``macOS tests`` itself was unacquired.
AGGREGATOR_UPSTREAM_PREFIXES: dict[str, tuple[str, ...]] = {
    "Python and Qt tests": (
        "Python lint, types and lockfile",
        "Python and Qt tests (shard ",
    ),
    "Windows tests": (
        "Windows tests (shard ",
        "Windows OpenCode adapter and component",
    ),
    "macOS tests": (
        "macOS tests (shard ",
    ),
}


@dataclass(frozen=True)
class EvaluationResult:
    action: str  # "RERUN" or "SKIP"
    reason: str
    unacquired_jobs: tuple[str, ...] = ()
    cascade_jobs: tuple[str, ...] = ()
    blocking_jobs: tuple[str, ...] = ()


def _matches_upstream(job_name: str, prefixes: Sequence[str]) -> bool:
    for pattern in prefixes:
        if pattern.endswith(" "):
            if job_name.startswith(pattern):
                return True
        elif job_name == pattern:
            return True
    return False


def is_unacquired_candidate(job: Mapping[str, Any]) -> bool:
    """Return True if job metadata matches a pre-start hosted-runner cancel."""
    if job.get("status") != "completed":
        return False
    if job.get("conclusion") != "cancelled":
        return False
    if job.get("runner_name"):
        return False
    runner_id = job.get("runner_id")
    if runner_id not in (None, 0):
        return False
    steps = job.get("steps")
    if steps:
        return False
    return True


def has_unacquired_annotation(annotations: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if check-run annotations confirm hosted-runner starvation."""
    for annotation in annotations:
        message = str(annotation.get("message") or "").lower()
        if UNACQUIRED_ANNOTATION_SUBSTRING in message:
            return True
    return False


def find_superseding_run(
    run: Mapping[str, Any],
    recent_runs: Sequence[Mapping[str, Any]],
) -> int | None:
    """Return a newer run ID for the same head repo, branch, and event, if any."""
    run_id = int(run["id"])
    event = run.get("event")
    head_branch = run.get("head_branch")
    head_repo = (run.get("head_repository") or {}).get("full_name")
    if not head_branch or not head_repo:
        return None
    for candidate in recent_runs:
        try:
            candidate_id = int(candidate["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if candidate_id <= run_id:
            continue
        if candidate.get("path") != CI_WORKFLOW_PATH:
            continue
        if candidate.get("event") != event:
            continue
        if candidate.get("head_branch") != head_branch:
            continue
        candidate_head_repo = (candidate.get("head_repository") or {}).get("full_name")
        if candidate_head_repo != head_repo:
            continue
        return candidate_id
    return None


def evaluate_run(
    *,
    repo: str,
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    fetch_annotations: Callable[[int], Sequence[Mapping[str, Any]]],
    recent_runs: Sequence[Mapping[str, Any]] = (),
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ignore_superseded: bool = False,
) -> EvaluationResult:
    """Classify a completed CI workflow run as ``RERUN`` or ``SKIP``."""
    if max_attempts < 2:
        return EvaluationResult("SKIP", f"invalid max_attempts={max_attempts}")

    run_repo = (run.get("repository") or {}).get("full_name")
    if run_repo != repo:
        return EvaluationResult("SKIP", f"repository mismatch ({run_repo!r} != {repo!r})")

    if run.get("path") != CI_WORKFLOW_PATH:
        return EvaluationResult("SKIP", f"unexpected workflow path {run.get('path')!r}")

    event = run.get("event")
    if event not in ELIGIBLE_EVENTS:
        return EvaluationResult("SKIP", f"event {event!r} is not eligible")

    status = run.get("status")
    conclusion = run.get("conclusion")
    if status != "completed":
        return EvaluationResult("SKIP", f"run is not completed (status={status!r})")
    if conclusion != "failure":
        return EvaluationResult("SKIP", f"run conclusion is {conclusion!r}, not 'failure'")

    attempt = int(run.get("run_attempt") or 1)
    if attempt >= max_attempts:
        return EvaluationResult(
            "SKIP",
            f"attempt limit reached (run_attempt={attempt} >= max_attempts={max_attempts})",
        )

    if not ignore_superseded:
        superseding = find_superseding_run(run, recent_runs)
        if superseding is not None:
            return EvaluationResult("SKIP", f"superseded by newer CI run {superseding}")

    if not jobs:
        return EvaluationResult("SKIP", "attempt has no jobs")

    incomplete = [str(job.get("name") or job.get("id")) for job in jobs if job.get("status") != "completed"]
    if incomplete:
        return EvaluationResult(
            "SKIP",
            f"attempt still has incomplete jobs: {', '.join(incomplete)}",
            blocking_jobs=tuple(incomplete),
        )

    unacquired_jobs: list[str] = []
    unacquired_set: set[str] = set()
    other_non_success: list[Mapping[str, Any]] = []

    for job in jobs:
        conclusion_j = job.get("conclusion")
        if conclusion_j in {"success", "skipped"}:
            continue
        name = str(job.get("name") or job.get("id"))
        if is_unacquired_candidate(job):
            annotations = fetch_annotations(int(job["id"]))
            if has_unacquired_annotation(annotations):
                unacquired_jobs.append(name)
                unacquired_set.add(name)
                continue
        other_non_success.append(job)

    if not unacquired_jobs:
        blocking = tuple(str(job.get("name") or job.get("id")) for job in other_non_success)
        return EvaluationResult(
            "SKIP",
            "no zero-step unacquired hosted-runner cancellations found",
            blocking_jobs=blocking,
        )

    all_job_conclusions = {
        str(job.get("name") or job.get("id")): job.get("conclusion")
        for job in jobs
    }
    cascade_jobs: list[str] = []
    blocking_jobs: list[str] = []

    for job in other_non_success:
        name = str(job.get("name") or job.get("id"))
        prefixes = AGGREGATOR_UPSTREAM_PREFIXES.get(name)
        if prefixes and job.get("conclusion") == "failure":
            upstream_names = [
                n for n in all_job_conclusions if _matches_upstream(n, prefixes)
            ]
            upstream_unacquired = [n for n in upstream_names if n in unacquired_set]
            upstream_only_ok_or_unacquired = all(
                n in unacquired_set or all_job_conclusions[n] in {"success", "skipped"}
                for n in upstream_names
            )
            if upstream_names and upstream_unacquired and upstream_only_ok_or_unacquired:
                cascade_jobs.append(name)
                continue
        blocking_jobs.append(name)

    if blocking_jobs:
        return EvaluationResult(
            "SKIP",
            f"non-infrastructure failure(s) present: {', '.join(blocking_jobs)}",
            unacquired_jobs=tuple(unacquired_jobs),
            cascade_jobs=tuple(cascade_jobs),
            blocking_jobs=tuple(blocking_jobs),
        )

    return EvaluationResult(
        "RERUN",
        f"all failed/cancelled jobs were unacquired hosted runners ({', '.join(unacquired_jobs)})",
        unacquired_jobs=tuple(unacquired_jobs),
        cascade_jobs=tuple(cascade_jobs),
    )


def _gh_api_json(endpoint: str, *, paginate: bool = False, method: str = "GET") -> Any:
    cmd = ["gh", "api"]
    if method != "GET":
        cmd.extend(["-X", method])
    if paginate:
        cmd.append("--paginate")
    cmd.append(endpoint)
    output = subprocess.check_output(cmd, text=True)
    if not output.strip():
        return None
    if not paginate:
        return json.loads(output)

    decoder = json.JSONDecoder()
    idx = 0
    pages: list[Any] = []
    while idx < len(output):
        while idx < len(output) and output[idx].isspace():
            idx += 1
        if idx >= len(output):
            break
        page, idx = decoder.raw_decode(output, idx)
        pages.append(page)
    return pages


def _fetch_attempt_jobs(repo: str, run_id: int, attempt: int) -> list[dict[str, Any]]:
    pages = _gh_api_json(
        f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        paginate=True,
    )
    jobs: list[dict[str, Any]] = []
    for page in pages or []:
        if isinstance(page, dict):
            jobs.extend(page.get("jobs", []))
    return jobs


def _fetch_annotations(repo: str, job_id: int) -> list[dict[str, Any]]:
    pages = _gh_api_json(
        f"repos/{repo}/check-runs/{job_id}/annotations?per_page=100",
        paginate=True,
    )
    annotations: list[dict[str, Any]] = []
    for page in pages or []:
        if isinstance(page, list):
            annotations.extend(page)
    return annotations


def _fetch_recent_runs(repo: str, run: Mapping[str, Any]) -> list[dict[str, Any]]:
    head_branch = run.get("head_branch")
    event = run.get("event")
    if not head_branch or not event:
        return []
    query = urllib.parse.urlencode({"branch": head_branch, "event": event, "per_page": 20})
    payload = _gh_api_json(f"repos/{repo}/actions/workflows/ci.yml/runs?{query}")
    if isinstance(payload, dict):
        return list(payload.get("workflow_runs", []))
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="Repository in owner/name format")
    parser.add_argument("--run-id", required=True, type=int, help="Workflow run ID")
    parser.add_argument(
        "--attempt",
        type=int,
        default=None,
        help="Workflow run attempt to inspect (defaults to run.run_attempt)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"Stop retrying once run_attempt reaches this value (default: {DEFAULT_MAX_ATTEMPTS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and print the decision without calling rerun-failed-jobs",
    )
    parser.add_argument(
        "--ignore-superseded",
        action="store_true",
        help="Skip newer-run supersession checks (for historical --dry-run checks)",
    )
    args = parser.parse_args(argv)

    if args.dry_run and args.attempt is not None:
        run_endpoint = f"repos/{args.repo}/actions/runs/{args.run_id}/attempts/{args.attempt}"
    else:
        run_endpoint = f"repos/{args.repo}/actions/runs/{args.run_id}"

    run = _gh_api_json(run_endpoint)
    if not isinstance(run, dict):
        raise SystemExit(f"Unexpected response for run {args.run_id}")

    live_attempt = int(run.get("run_attempt") or 1)
    if not args.dry_run and args.attempt is not None and live_attempt != args.attempt:
        print(
            f"run={args.run_id} attempt={args.attempt} decision=SKIP: "
            f"run already moved to attempt {live_attempt}",
            flush=True,
        )
        return 0

    attempt = args.attempt if args.attempt is not None else live_attempt
    jobs = _fetch_attempt_jobs(args.repo, args.run_id, attempt)
    recent_runs = [] if args.ignore_superseded else _fetch_recent_runs(args.repo, run)

    result = evaluate_run(
        repo=args.repo,
        run=run,
        jobs=jobs,
        fetch_annotations=lambda job_id: _fetch_annotations(args.repo, job_id),
        recent_runs=recent_runs,
        max_attempts=args.max_attempts,
        ignore_superseded=args.ignore_superseded,
    )

    print(
        f"run={args.run_id} attempt={attempt} decision={result.action}: {result.reason}",
        flush=True,
    )
    if result.unacquired_jobs:
        print(f"unacquired_jobs={list(result.unacquired_jobs)}", flush=True)
    if result.cascade_jobs:
        print(f"cascade_jobs={list(result.cascade_jobs)}", flush=True)
    if result.blocking_jobs:
        print(f"blocking_jobs={list(result.blocking_jobs)}", flush=True)

    if result.action == "RERUN" and not args.dry_run:
        _gh_api_json(
            f"repos/{args.repo}/actions/runs/{args.run_id}/rerun-failed-jobs",
            method="POST",
        )
        print(f"Triggered rerun-failed-jobs for run {args.run_id}.", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
