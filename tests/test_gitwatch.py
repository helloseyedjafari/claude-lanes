import os
import subprocess
from pathlib import Path

import pytest

from lanes.gitwatch import branch_head


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch, tmp_path):
    """Git behaves the same on any machine: no global config, no repo above tmp_path."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    git(path, "config", "user.name", "Lanes Test")
    git(path, "config", "user.email", "lanes-test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit(repo: Path, message: str) -> str:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def test_branch_head_tracks_commit(repo):
    first = commit(repo, "one")
    assert branch_head(repo, "main") == first
    assert branch_head(repo, None) == first

    second = commit(repo, "two")
    assert second != first
    assert branch_head(repo, "main") == second
    assert branch_head(repo, None) == second


def test_branch_head_follows_the_named_branch_not_the_checkout(repo):
    on_main = commit(repo, "one")
    git(repo, "checkout", "-q", "-b", "feature")
    on_feature = commit(repo, "two")
    assert branch_head(repo, "main") == on_main
    assert branch_head(repo, "feature") == on_feature
    assert branch_head(repo, None) == on_feature


def test_branch_head_none_outside_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert branch_head(plain, None) is None
    assert branch_head(plain, "main") is None
    assert branch_head(tmp_path / "does-not-exist", None) is None


def test_branch_head_none_for_unknown_branch_or_empty_repo(repo):
    assert branch_head(repo, None) is None  # no commits yet
    commit(repo, "one")
    assert branch_head(repo, "no-such-branch") is None


def test_branch_head_refuses_option_looking_names(repo):
    commit(repo, "one")
    assert branch_head(repo, "--all") is None


def test_branch_head_none_when_git_is_missing(repo, monkeypatch, tmp_path):
    commit(repo, "one")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert branch_head(repo, "main") is None


def test_branch_head_never_prints_to_the_terminal(tmp_path, repo, capfd):
    plain = tmp_path / "plain"
    plain.mkdir()
    branch_head(plain, None)
    branch_head(repo, "no-such-branch")
    out, err = capfd.readouterr()
    assert out == ""
    assert err == ""


def test_branch_head_survives_output_that_is_not_utf8(tmp_path):
    # git echoes the path it could not enter, bytes and all, on stderr.
    undecodable = Path(os.fsdecode(os.fsencode(tmp_path) + b"/bad-\xff-name"))
    assert branch_head(undecodable, None) is None
