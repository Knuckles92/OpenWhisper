"""Tests for bounded automatic retries of unacquired GitHub-hosted CI runners."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from scripts import retry_unacquired_ci as retry_ci

ROOT = Path(__file__).resolve().parents[1]
REPO = "Knuckles92/OpenWhisper"

UNACQUIRED_ANNOTATIONS = [
    {
        "annotation_level": "failure",
        "message": "The job was not acquired by Runner of type hosted even after multiple attempts",
    },
    {
        "annotation_level": "notice",
        "message": "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.",
    },
]


def _make_run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": 1000,
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "status": "completed",
        "conclusion": "failure",
        "run_attempt": 1,
        "head_branch": "main",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }
    run.update(overrides)
    return run


def _ok_job(job_id: int, name: str) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "runner_id": 42,
        "runner_name": "GitHub Actions 42",
        "steps": [{"name": "Run tests", "conclusion": "success"}],
    }


def _unacquired_job(job_id: int, name: str) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": "cancelled",
        "runner_id": 0,
        "runner_name": "",
        "steps": [],
    }


def _failed_job(job_id: int, name: str) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": "failure",
        "runner_id": 99,
        "runner_name": "GitHub Actions 99",
        "steps": [{"name": "Run tests", "conclusion": "failure"}],
    }


def test_reruns_when_single_macos_job_was_never_acquired():
    jobs = [
        _ok_job(1, "Python and Qt tests"),
        _ok_job(2, "Windows tests"),
        _unacquired_job(3, "macOS tests"),
        _ok_job(4, "Core lifecycle (macos-15, release)"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(),
        jobs=jobs,
        fetch_annotations=lambda jid: UNACQUIRED_ANNOTATIONS if jid == 3 else [],
    )
    assert res.action == "RERUN"
    assert res.unacquired_jobs == ("macOS tests",)
    assert res.cascade_jobs == ()
    assert res.blocking_jobs == ()


def test_reruns_when_unacquired_shard_cascades_into_aggregator():
    jobs = [
        _ok_job(1, "macOS tests (shard 1/2)"),
        _unacquired_job(2, "macOS tests (shard 2/2)"),
        _failed_job(3, "macOS tests"),
        _unacquired_job(4, "Core lifecycle (macos-15, release)"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(),
        jobs=jobs,
        fetch_annotations=lambda jid: UNACQUIRED_ANNOTATIONS if jid in {2, 4} else [],
    )
    assert res.action == "RERUN"
    assert res.unacquired_jobs == ("macOS tests (shard 2/2)", "Core lifecycle (macos-15, release)")
    assert res.cascade_jobs == ("macOS tests",)
    assert res.blocking_jobs == ()


def test_reruns_windows_shard_unacquired_with_aggregator_cascade():
    jobs = [
        _ok_job(1, "Windows tests (shard 1/4)"),
        _unacquired_job(2, "Windows tests (shard 2/4)"),
        _ok_job(3, "Windows OpenCode adapter and component"),
        _failed_job(4, "Windows tests"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(event="pull_request", head_branch="fix-something"),
        jobs=jobs,
        fetch_annotations=lambda jid: UNACQUIRED_ANNOTATIONS if jid == 2 else [],
    )
    assert res.action == "RERUN"
    assert res.unacquired_jobs == ("Windows tests (shard 2/4)",)
    assert res.cascade_jobs == ("Windows tests",)


def test_skips_when_real_test_failure_coexists_with_unacquired_job():
    # Matches run 48098471446: macOS shard 2/2 was unacquired AND Windows shard 4/4 failed tests.
    jobs = [
        _ok_job(1, "macOS tests (shard 1/2)"),
        _unacquired_job(2, "macOS tests (shard 2/2)"),
        _failed_job(3, "macOS tests"),
        _failed_job(4, "Windows tests (shard 4/4)"),
        _failed_job(5, "Windows tests"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(event="pull_request"),
        jobs=jobs,
        fetch_annotations=lambda jid: UNACQUIRED_ANNOTATIONS if jid == 2 else [],
    )
    assert res.action == "SKIP"
    assert "Windows tests (shard 4/4)" in res.blocking_jobs


def test_skips_when_unsharded_macos_tests_fails_normally():
    jobs = [
        _ok_job(1, "Python and Qt tests"),
        _failed_job(2, "macOS tests"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(),
        jobs=jobs,
        fetch_annotations=lambda _jid: [],
    )
    assert res.action == "SKIP"
    assert res.blocking_jobs == ("macOS tests",)


def test_skips_manual_or_concurrency_cancellation_without_unacquired_annotation():
    jobs = [
        _ok_job(1, "Python and Qt tests"),
        _unacquired_job(2, "macOS tests"),
    ]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(),
        jobs=jobs,
        fetch_annotations=lambda _jid: [],
    )
    assert res.action == "SKIP"


def test_skips_cancelled_job_that_already_acquired_a_runner_or_ran_steps():
    started_then_cancelled = {
        "id": 2,
        "name": "macOS tests",
        "status": "completed",
        "conclusion": "cancelled",
        "runner_id": 123,
        "runner_name": "GitHub Actions 123",
        "steps": [{"name": "Run test suite", "conclusion": "cancelled"}],
    }
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(),
        jobs=[_ok_job(1, "Python and Qt tests"), started_then_cancelled],
        fetch_annotations=lambda _jid: UNACQUIRED_ANNOTATIONS,
    )
    assert res.action == "SKIP"


def test_enforces_attempt_cap():
    jobs = [_unacquired_job(1, "macOS tests")]
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(run_attempt=3),
        jobs=jobs,
        fetch_annotations=lambda _jid: UNACQUIRED_ANNOTATIONS,
        max_attempts=3,
    )
    assert res.action == "SKIP"
    assert "attempt limit" in res.reason


def test_skips_when_superseded_by_newer_run_on_same_repo_branch_and_event():
    jobs = [_unacquired_job(1, "macOS tests")]
    newer_same_branch = _make_run(id=1005, status="in_progress", conclusion=None)
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(id=1000),
        jobs=jobs,
        fetch_annotations=lambda _jid: UNACQUIRED_ANNOTATIONS,
        recent_runs=[newer_same_branch],
    )
    assert res.action == "SKIP"
    assert "1005" in res.reason


def test_fork_branch_with_same_name_does_not_supersede_base_run():
    jobs = [_unacquired_job(1, "macOS tests")]
    newer_fork_run = _make_run(
        id=1005,
        event="pull_request",
        head_branch="fix",
        head_repository={"full_name": "other-user/OpenWhisper"},
    )
    res = retry_ci.evaluate_run(
        repo=REPO,
        run=_make_run(id=1000, event="pull_request", head_branch="fix"),
        jobs=jobs,
        fetch_annotations=lambda _jid: UNACQUIRED_ANNOTATIONS,
        recent_runs=[newer_fork_run],
    )
    assert res.action == "RERUN"


def test_skips_ineligible_workflow_event_or_conclusion():
    jobs = [_unacquired_job(1, "macOS tests")]
    for overrides in (
        {"path": ".github/workflows/build-installers.yml"},
        {"event": "workflow_dispatch"},
        {"conclusion": "cancelled"},
        {"conclusion": "success"},
        {"status": "in_progress", "conclusion": None},
        {"repository": {"full_name": "someone/else"}},
    ):
        res = retry_ci.evaluate_run(
            repo=REPO,
            run=_make_run(**overrides),
            jobs=jobs,
            fetch_annotations=lambda _jid: UNACQUIRED_ANNOTATIONS,
        )
        assert res.action == "SKIP", f"Expected SKIP for {overrides}, got {res}"


def test_retry_workflow_contract_and_security():
    workflow = yaml.load(
        (ROOT / ".github/workflows/retry-unacquired-ci.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    on_block = workflow["on"]
    assert set(on_block) == {"workflow_run"}
    assert on_block["workflow_run"]["workflows"] == ["Continuous integration"]
    assert on_block["workflow_run"]["types"] == ["completed"]

    assert workflow["permissions"] == {
        "actions": "write",
        "checks": "read",
        "contents": "read",
    }

    job = workflow["jobs"]["retry-unacquired"]
    assert "github.event.workflow_run.conclusion == 'failure'" in job["if"]
    assert "github.event.workflow_run.run_attempt < 3" in job["if"]
    assert "push" in job["if"] and "pull_request" in job["if"]

    sha_pin = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    for step in job["steps"]:
        uses = step.get("uses")
        if uses:
            assert sha_pin.match(uses), f"Action not pinned to 40-char SHA: {uses}"
        if uses and uses.startswith("actions/checkout@"):
            # Must check out the trusted default branch, never PR head code.
            assert "ref" not in (step.get("with") or {})
        run_cmd = step.get("run", "")
        assert "${{" not in run_cmd, "Pass event values via env, not ${{ ... }} in run"

    run_text = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/retry_unacquired_ci.py" in run_text
    assert "--max-attempts 3" in run_text
