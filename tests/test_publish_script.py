"""scripts/publish.sh uploads to PyPI only what its public repository already holds."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "publish.sh"
PACKAGE = "schema_analyzer"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash and git"
)


def _env(**extra: str) -> dict[str, str]:
    """The environment without Git's own variables. A Git hook that runs these tests sets
    ``GIT_DIR``, which would point every command here at the real repository."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **extra}


def _git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *args], cwd=cwd, env=_env(), check=True, capture_output=True)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project whose one commit is on the default branch of the repository its
    ``Repository`` link names, and a ``python`` that records its calls instead of
    building or uploading."""
    remote, repo, bin_dir = tmp_path / "remote.git", tmp_path / "repo", tmp_path / "bin"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    _git(tmp_path, "init", "--initial-branch=main", str(repo))
    (repo / "scripts").mkdir()
    shutil.copy(SCRIPT, repo / "scripts")
    (repo / PACKAGE).mkdir()
    (repo / PACKAGE / "__init__.py").write_text("")
    (repo / "pyproject.toml").write_text(f'[project.urls]\nRepository = "{remote.as_uri()}"\n')
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env").write_text("PYPI_TOKEN=pypi-x\nTESTPYPI_TOKEN=pypi-y\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "one")
    _git(repo, "push", str(remote), "main")
    bin_dir.mkdir()
    python = bin_dir / "python"
    python.write_text(f'#!/bin/sh\necho "$2 $3" >> "{tmp_path / "calls"}"\n')
    python.chmod(0o755)
    return repo


def _publish(repo: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], str]:
    python = repo.parent / "bin" / "python"
    env = _env(
        PATH=f"{python.parent}{os.pathsep}{os.environ['PATH']}",
        PYTHON=str(python),
        ENV_FILE=str(repo / ".env"),
    )
    done = subprocess.run(
        ["bash", str(repo / "scripts" / "publish.sh"), *args],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = repo.parent / "calls"
    return done, calls.read_text() if calls.exists() else ""


def _refused(repo: Path, reason: str) -> None:
    done, calls = _publish(repo)
    assert done.returncode != 0
    assert reason in done.stderr
    assert calls == ""  # nothing is even built


def test_a_commit_on_the_public_default_branch_is_uploaded(project: Path) -> None:
    done, calls = _publish(project)
    assert done.returncode == 0, done.stderr
    assert "twine upload" in calls


def test_an_older_commit_of_the_default_branch_is_uploaded(project: Path) -> None:
    _git(project, "commit", "--allow-empty", "-m", "two")
    _git(project, "push", str(project.parent / "remote.git"), "main")
    _git(project, "checkout", "HEAD~1")
    done, calls = _publish(project)
    assert done.returncode == 0, done.stderr
    assert "twine upload" in calls


def test_a_repository_that_does_not_exist_is_refused(project: Path) -> None:
    shutil.rmtree(project.parent / "remote.git")
    _refused(project, "without signing in")


def test_a_commit_that_was_not_pushed_is_refused(project: Path) -> None:
    _git(project, "commit", "--allow-empty", "-m", "two")
    _refused(project, "not on the default branch")


def test_a_commit_only_on_another_branch_is_refused(project: Path) -> None:
    _git(project, "commit", "--allow-empty", "-m", "two")
    _git(project, "push", str(project.parent / "remote.git"), "main:dev")
    _refused(project, "not on the default branch")


@pytest.mark.parametrize("name", ["__init__.py", "new.py"])
def test_an_uncommitted_package_file_is_refused(project: Path, name: str) -> None:
    (project / PACKAGE / name).write_text("x = 1\n")
    _refused(project, "uncommitted changes")


def test_an_untracked_file_outside_the_package_is_allowed(project: Path) -> None:
    (project / "notes.md").write_text("")
    done, _ = _publish(project)
    assert done.returncode == 0, done.stderr


def test_a_project_without_a_repository_link_is_refused(project: Path) -> None:
    (project / "pyproject.toml").write_text("[project.urls]\n")
    _refused(project, "no Repository link")


@pytest.mark.parametrize("option", ["--check", "--test"])
def test_a_rehearsal_does_not_need_the_commit_to_be_public(project: Path, option: str) -> None:
    shutil.rmtree(project.parent / "remote.git")
    done, calls = _publish(project, option)
    assert done.returncode == 0, done.stderr
    assert ("twine upload" in calls) is (option == "--test")
