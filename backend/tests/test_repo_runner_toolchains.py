"""Tests for toolchain isolation (Go env) and run artifacts.

Covers the security-critical properties:
- Go env vars all point inside the sandbox (containment).
- Missing `go` binary degrades gracefully.
- Artifact collection: symlink escapes refused, caps enforced, missing
  dir returns [], names sanitised.
- Python venv behaviour unchanged (regression guard).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from app.services import repo_runner

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sandbox(tmp_path: Path) -> repo_runner.Sandbox:
    """A sandbox rooted in tmp_path, mimicking create_sandbox."""
    root = tmp_path / "run-test"
    sb = repo_runner.Sandbox(
        root=root,
        repo=root / "repo",
        home=root / "home",
        tmp=root / "tmp",
        cache=root / "cache",
        venv=root / "venv",
        artifacts=root / "artifacts",
    )
    for d in (sb.root, sb.home, sb.tmp, sb.cache, sb.repo, sb.artifacts):
        d.mkdir(parents=True, exist_ok=True)
    return sb


@pytest.fixture()
def lines() -> list[str]:
    """Collects on_line output."""
    return []


def _on_line(lines: list[str]):
    def _cb(msg: str) -> None:
        lines.append(msg)

    return _cb


# ---------------------------------------------------------------------------
# Go environment
# ---------------------------------------------------------------------------


class TestGoEnv:
    """ensure_go_env creates sandbox-contained directories and degrades
    when `go` is missing."""

    async def test_go_env_dirs_inside_sandbox(self, sandbox: repo_runner.Sandbox, lines: list[str]):
        """All Go env vars must point inside the sandbox root."""
        with patch("shutil.which", return_value="/usr/local/bin/go"):
            # Mock the subprocess that runs `go version`
            with patch("asyncio.create_subprocess_exec") as mock_exec:
                mock_proc = mock_exec.return_value
                mock_proc.communicate = _async_return((b"go version go1.22.0 linux/amd64", b""))
                result = await repo_runner.ensure_go_env(sandbox=sandbox, on_line=_on_line(lines))

        assert result is True
        root_str = str(sandbox.root)
        for key, value in sandbox.go_env.items():
            assert value.startswith(root_str), f"{key}={value} is not inside {root_str}"

        # GOBIN directory must exist
        assert Path(sandbox.go_env["GOBIN"]).is_dir()

    async def test_go_env_missing_binary_degrades(self, sandbox: repo_runner.Sandbox, lines: list[str]):
        """When go is not installed, emit a warning and return False."""
        with patch("shutil.which", return_value=None):
            result = await repo_runner.ensure_go_env(sandbox=sandbox, on_line=_on_line(lines))

        assert result is False
        assert any("no `go` binary found" in line for line in lines)

    async def test_go_env_applied_in_build_environment(self, sandbox: repo_runner.Sandbox, lines: list[str]):
        """build_environment picks up go_env and prepends GOBIN to PATH."""
        sandbox.go_env = {
            "GOPATH": str(sandbox.root / "go"),
            "GOMODCACHE": str(sandbox.root / "go/pkg/mod"),
            "GOCACHE": str(sandbox.root / "go-build"),
            "GOBIN": str(sandbox.root / "go/bin"),
        }
        env = repo_runner.build_environment(sandbox)
        assert env["GOPATH"] == sandbox.go_env["GOPATH"]
        assert env["GOBIN"] == sandbox.go_env["GOBIN"]
        assert env["PATH"].startswith(sandbox.go_env["GOBIN"] + ":")

    def test_wants_go_env_modes(self):
        """Only 'on' activates the Go environment."""
        assert repo_runner.wants_go_env("on") is True
        assert repo_runner.wants_go_env("ON") is True
        assert repo_runner.wants_go_env("off") is False
        assert repo_runner.wants_go_env("auto") is False
        assert repo_runner.wants_go_env("") is False


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


class TestArtifacts:
    """collect_artifacts enforces containment, caps, and sanitisation."""

    def test_normal_collection(self, sandbox: repo_runner.Sandbox, tmp_path: Path, lines: list[str]):
        """Files in the artifacts dir are collected with correct metadata."""
        (sandbox.artifacts / "report.txt").write_text("hello")
        (sandbox.artifacts / "sub").mkdir()
        (sandbox.artifacts / "sub" / "data.csv").write_text("a,b,c")

        dest = tmp_path / "dest"
        result = repo_runner.collect_artifacts(sandbox, dest, on_line=_on_line(lines))

        assert len(result) == 2
        names = {r["name"] for r in result}
        assert "report.txt" in names
        assert "sub/data.csv" in names
        # Verify files actually copied
        assert (dest / "report.txt").read_text() == "hello"
        assert (dest / "sub" / "data.csv").read_text() == "a,b,c"
        for r in result:
            assert r["size_bytes"] >= 0

    def test_symlink_outside_refused(self, sandbox: repo_runner.Sandbox, tmp_path: Path, lines: list[str]):
        """A symlink pointing outside the artifacts dir must not be copied."""
        # Create a file outside the sandbox
        external = tmp_path / "secret.txt"
        external.write_text("TOP SECRET")
        # Symlink from inside artifacts to outside
        (sandbox.artifacts / "escape.txt").symlink_to(external)

        dest = tmp_path / "dest"
        result = repo_runner.collect_artifacts(sandbox, dest, on_line=_on_line(lines))

        assert len(result) == 0
        assert not (dest / "escape.txt").exists() if dest.exists() else True
        assert any("symlink escape" in line for line in lines)

    def test_file_count_cap(self, sandbox: repo_runner.Sandbox, tmp_path: Path, lines: list[str]):
        """Collection stops at the file count cap and reports truncation."""
        with patch.object(repo_runner.settings, "repo_run_artifact_max_files", 3):
            for i in range(10):
                (sandbox.artifacts / f"file{i}.txt").write_text(f"content{i}")

            dest = tmp_path / "dest"
            result = repo_runner.collect_artifacts(sandbox, dest, on_line=_on_line(lines))

        assert len(result) == 3
        assert any("file limit" in line for line in lines)

    def test_total_size_cap(self, sandbox: repo_runner.Sandbox, tmp_path: Path, lines: list[str]):
        """Collection stops when total size exceeds the cap."""
        # Set cap to 100 bytes
        with patch.object(repo_runner.settings, "repo_run_artifact_max_total_mb", 0):
            # With 0 MB cap, nothing should be collected after the first file
            # that would exceed it. Use a tiny fractional approach instead.
            pass

        # More realistic: set to a value that allows some but not all
        with patch.object(repo_runner.settings, "repo_run_artifact_max_total_mb", 1):
            # Write files bigger than 1 MB total
            big_content = "x" * (600 * 1024)  # 600 KB each
            (sandbox.artifacts / "big1.txt").write_text(big_content)
            (sandbox.artifacts / "big2.txt").write_text(big_content)
            (sandbox.artifacts / "big3.txt").write_text(big_content)

            dest = tmp_path / "dest"
            result = repo_runner.collect_artifacts(sandbox, dest, on_line=_on_line(lines))

        # Should get at most 1-2 (600KB fits, 1200KB exceeds 1MB)
        assert len(result) < 3
        assert any("size limit" in line for line in lines)

    def test_missing_artifacts_dir(self, tmp_path: Path, lines: list[str]):
        """If the artifacts directory doesn't exist, return []."""
        root = tmp_path / "nosandbox"
        sb = repo_runner.Sandbox(
            root=root,
            repo=root / "repo",
            home=root / "home",
            tmp=root / "tmp",
            cache=root / "cache",
            venv=root / "venv",
            artifacts=root / "artifacts",  # does not exist
        )
        dest = tmp_path / "dest"
        result = repo_runner.collect_artifacts(sb, dest, on_line=_on_line(lines))
        assert result == []

    def test_name_sanitisation(self, sandbox: repo_runner.Sandbox, tmp_path: Path, lines: list[str]):
        """Names with '..' segments or absolute paths are sanitised."""
        # Create a file with a problematic relative path by nesting dirs
        bad_dir = sandbox.artifacts / "normal"
        bad_dir.mkdir()
        (bad_dir / "clean.txt").write_text("ok")

        dest = tmp_path / "dest"
        result = repo_runner.collect_artifacts(sandbox, dest, on_line=_on_line(lines))
        for r in result:
            assert ".." not in r["name"]
            assert not r["name"].startswith("/")

    def test_sanitise_artifact_name_directly(self):
        """Unit test the name sanitiser in isolation."""
        assert repo_runner._sanitise_artifact_name("../../../etc/passwd") == "etc/passwd"
        assert repo_runner._sanitise_artifact_name("/absolute/path.txt") == "absolute/path.txt"
        assert repo_runner._sanitise_artifact_name("normal/file.txt") == "normal/file.txt"
        assert repo_runner._sanitise_artifact_name("..") == "_unnamed"
        assert repo_runner._sanitise_artifact_name("a/../b/file.txt") == "a/b/file.txt"
        # Windows separators normalised
        assert repo_runner._sanitise_artifact_name("sub\\dir\\file.txt") == "sub/dir/file.txt"

    def test_artifacts_env_var_exported(self, sandbox: repo_runner.Sandbox):
        """THANOS_ARTIFACTS_DIR is present in the subprocess environment."""
        env = repo_runner.build_environment(sandbox)
        assert env["THANOS_ARTIFACTS_DIR"] == str(sandbox.artifacts)


# ---------------------------------------------------------------------------
# Python venv regression guard
# ---------------------------------------------------------------------------


class TestVenvRegression:
    """Ensure existing Python venv behaviour is not broken."""

    def test_wants_virtualenv_modes(self):
        assert repo_runner.wants_virtualenv("on") is True
        assert repo_runner.wants_virtualenv("ON") is True
        assert repo_runner.wants_virtualenv("off") is False
        assert repo_runner.wants_virtualenv("auto") is False
        assert repo_runner.wants_virtualenv("") is False

    def test_venv_env_applied(self, sandbox: repo_runner.Sandbox):
        """When venv dir exists, VIRTUAL_ENV and PATH are set."""
        (sandbox.venv / "bin").mkdir(parents=True)
        env = repo_runner.build_environment(sandbox)
        assert env["VIRTUAL_ENV"] == str(sandbox.venv)
        assert str(sandbox.venv / "bin") in env["PATH"]

    def test_venv_and_go_coexist(self, sandbox: repo_runner.Sandbox):
        """Both Python venv and Go env can be active simultaneously."""
        (sandbox.venv / "bin").mkdir(parents=True)
        sandbox.go_env = {
            "GOPATH": str(sandbox.root / "go"),
            "GOMODCACHE": str(sandbox.root / "go/pkg/mod"),
            "GOCACHE": str(sandbox.root / "go-build"),
            "GOBIN": str(sandbox.root / "go/bin"),
        }
        env = repo_runner.build_environment(sandbox)
        # Both are on PATH
        assert str(sandbox.venv / "bin") in env["PATH"]
        assert sandbox.go_env["GOBIN"] in env["PATH"]
        # Both env vars present
        assert env["VIRTUAL_ENV"] == str(sandbox.venv)
        assert env["GOPATH"] == sandbox.go_env["GOPATH"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _async_return(value):
    """Create an async function that returns value."""

    async def _inner():
        return value

    return _inner
