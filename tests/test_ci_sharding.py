"""Tests for CI pytest sharding, workflow contracts, and fast HTTPServer binding."""

from __future__ import annotations

import http.server
import re
import socket
from pathlib import Path

import pytest
import yaml

from scripts import run_pytest_shard
from services.remote_asr.invite import _QuietThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]


def test_partition_test_files_is_exact_disjoint_deterministic_and_balanced():
    files = [(f"tests/test_{i:02d}.py", (i + 1) * 100) for i in range(20)]
    for total in (1, 2, 3, 4, 5):
        first = run_pytest_shard.partition_test_files(files, total)
        second = run_pytest_shard.partition_test_files(list(reversed(files)), total)
        assert first == second
        assert len(first) == total
        combined = [path for bucket in first for path in bucket]
        assert len(combined) == len(files)
        assert set(combined) == {path for path, _ in files}
        sizes = dict(files)
        bucket_weights = [sum(sizes[p] for p in bucket) for bucket in first]
        assert max(bucket_weights) - min(bucket_weights) <= max(sizes.values())


def test_select_shard_covers_every_real_test_file_once():
    discovered = run_pytest_shard.discover_test_files(ROOT / "tests", relative_to=ROOT)
    expected = {path for path, _ in discovered}
    assert expected

    for total in (2, 3, 4):
        seen: list[str] = []
        for shard in range(1, total + 1):
            selected, count, total_bytes = run_pytest_shard.select_shard(
                ROOT / "tests",
                shard,
                total,
            )
            assert count == len(expected)
            assert total_bytes > 0
            seen.extend(selected)
        assert len(seen) == len(expected)
        assert set(seen) == expected


def test_select_shard_rejects_invalid_bounds(tmp_path):
    (tmp_path / "test_a.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="total_shards"):
        run_pytest_shard.select_shard(tmp_path, 1, 0)
    with pytest.raises(ValueError, match="shard"):
        run_pytest_shard.select_shard(tmp_path, 0, 2)
    with pytest.raises(ValueError, match="shard"):
        run_pytest_shard.select_shard(tmp_path, 3, 2)


def test_dry_run_prints_selected_files_and_exits_zero(tmp_path, capsys):
    for name in ("test_alpha.py", "test_beta.py", "test_gamma.py"):
        (tmp_path / name).write_text("def test_x(): pass\n", encoding="utf-8")
    rc = run_pytest_shard.main(["--shard", "1", "--total", "2", "--tests-dir", str(tmp_path), "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Shard 1/2:" in out
    assert "test_" in out


def test_http_servers_bind_without_reverse_dns_lookup(monkeypatch):
    def fail_getfqdn(*_args, **_kwargs):
        raise AssertionError("socket.getfqdn should not be called during server_bind")

    monkeypatch.setattr(socket, "getfqdn", fail_getfqdn)

    for server_cls in (http.server.ThreadingHTTPServer, _QuietThreadingHTTPServer):
        server = server_cls(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
        try:
            assert server.server_name == "127.0.0.1"
            assert server.server_port > 0
        finally:
            server.server_close()


def test_core_lifecycle_test_list_entries_exist_and_are_unique(capsys):
    from scripts import run_core_lifecycle_tests

    entries = run_core_lifecycle_tests.CORE_LIFECYCLE_TESTS
    assert entries
    assert len(entries) == len(set(entries))
    for rel in entries:
        assert rel.startswith("tests/test_") and rel.endswith(".py")
        assert (ROOT / rel).is_file(), f"Missing core lifecycle test file: {rel}"

    rc = run_core_lifecycle_tests.main(["--dry-run"])
    assert rc == 0
    lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert tuple(lines) == entries


def test_ci_workflow_preserves_required_checks_and_shard_integrity():
    workflow = yaml.load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    jobs = workflow["jobs"]

    # Every required check name on the main branch ruleset must stay intact.
    job_names = {job.get("name") for job in jobs.values()}
    for required in (
        "Python and Qt tests",
        "macOS tests",
        "Windows tests",
        "Dashboard tests, typecheck and bundle",
        "Meeting sidecar checks",
    ):
        assert required in job_names

    # Both platforms keep their release and source Core lifecycle checks with
    # the exact names required by the branch ruleset and build-installers.yml.
    win_core = jobs["desktop-core-windows"]
    mac_core = jobs["desktop-core-macos"]
    assert win_core["runs-on"] == "windows-2022"
    assert win_core["name"] == "Core lifecycle (windows-2022, ${{ matrix.dependencies }})"
    assert mac_core["runs-on"] == "macos-15"
    assert mac_core["name"] == "Core lifecycle (macos-15, ${{ matrix.dependencies }})"
    assert int(mac_core["strategy"]["max-parallel"]) == 1

    core_pairs = {
        ("windows-2022", entry["dependencies"])
        for entry in win_core["strategy"]["matrix"]["include"]
    } | {
        ("macos-15", entry["dependencies"])
        for entry in mac_core["strategy"]["matrix"]["include"]
    }
    assert core_pairs == {
        ("windows-2022", "release"),
        ("macos-15", "release"),
        ("windows-2022", "source"),
        ("macos-15", "source"),
    }

    # Peak concurrent macos-15 demand stays capped at 2 runners per CI run
    # (1 for macOS tests + 1 serialized desktop-core-macos runner) to avoid
    # GitHub-hosted macOS arm64 runner starvation.
    assert "macos-shard" not in jobs
    assert jobs["macos"]["runs-on"] == "macos-15"
    macos_run_text = "\n".join(step.get("run", "") for step in jobs["macos"]["steps"])
    assert "pytest" in macos_run_text
    assert "scripts/check_testclient_compat.py" in macos_run_text
    assert "127.0.0.2" in macos_run_text

    peak_macos_runners = 0
    for job in jobs.values():
        if job.get("runs-on") != "macos-15":
            continue
        strategy = job.get("strategy") or {}
        if "max-parallel" in strategy:
            peak_macos_runners += int(strategy["max-parallel"])
        elif "matrix" in strategy:
            matrix = strategy["matrix"]
            if "include" in matrix:
                peak_macos_runners += len(matrix["include"])
            else:
                count = 1
                for values in matrix.values():
                    if isinstance(values, list):
                        count *= len(values)
                peak_macos_runners += count
        else:
            peak_macos_runners += 1
    assert peak_macos_runners <= 2

    # Aggregator jobs must cover all shards + lint / Windows OpenCode build.
    assert set(jobs["python"]["needs"]) == {"lint", "python-shard"}
    assert set(jobs["windows"]["needs"]) == {"windows-shard", "windows-opencode"}
    for agg in ("python", "windows"):
        assert jobs[agg]["if"] == "always() && !cancelled()"

    # Each sharded job's matrix must match its --total count and check out source_ref.
    sha_pin = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    for job_id, job in jobs.items():
        # GitHub Actions does not expose the `runner` context in job-level env.
        assert "runner." not in str(job.get("env", {})), (
            f"{job_id} must not reference runner.* in job-level env"
        )
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                assert sha_pin.match(uses), f"{job_id} action is not pinned to a 40-char SHA: {uses}"
            if uses and uses.startswith("actions/checkout@"):
                assert step["with"]["ref"] == "${{ inputs.source_ref || github.sha }}"

        if job_id.endswith("-shard"):
            shards = [int(s) for s in job["strategy"]["matrix"]["shard"]]
            assert shards == list(range(1, len(shards) + 1))
            run_text = "\n".join(step.get("run", "") for step in job["steps"])
            assert f"--total {len(shards)}" in run_text
            assert "scripts/run_pytest_shard.py" in run_text

    # Source legs in both desktop-core jobs must pass --no-config so uv does not
    # apply pyproject.toml's [tool.uv].constraint-dependencies (which target Python 3.12)
    # and must share the same core lifecycle test runner script.
    for core_job_id in ("desktop-core-windows", "desktop-core-macos"):
        core_steps = jobs[core_job_id]["steps"]
        source_install = next(
            step for step in core_steps
            if step.get("name") == "Install documented source dependencies without release constraints"
        )
        assert "--no-config" in source_install["run"]
        regression_step = next(
            step for step in core_steps
            if step.get("name") == "Run cross-platform recording, cancellation and persistence regressions"
        )
        assert "scripts/run_core_lifecycle_tests.py" in regression_step["run"]

    # OpenCode Windows artifact upload stays intact on the dedicated parallel job.
    uploads = [
        step["with"]["name"]
        for step in jobs["windows-opencode"]["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert "opencode-component-windows" in uploads
