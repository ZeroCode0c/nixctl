import subprocess

import pytest

from nixctl_lib import git as G
from nixctl_lib.common import load_config


def sh(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(cwd), "PATH": __import__("os").environ["PATH"]})


def commit(repo, name, text="x"):
    (repo / name).write_text(text)
    sh(repo, "add", name)
    sh(repo, "commit", "-q", "-m", f"add {name}")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """A bare 'GitHub' remote, our clone, and a second clone that pushes for us."""
    remote = tmp_path / "remote.git"
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"
    sh(tmp_path, "clone", "-q", str(remote), str(seed))
    sh(seed, "checkout", "-q", "-b", "main")
    commit(seed, "flake.nix", "{}")
    sh(seed, "push", "-q", "origin", "main")
    ours = tmp_path / "ours"
    sh(tmp_path, "clone", "-q", str(remote), str(ours))
    monkeypatch.setenv("NIXCTL_REPO", str(ours))
    return remote, seed, ours


def test_clean_up_to_date(repos):
    _, _, ours = repos
    st = G.repo_state(load_config(), do_fetch=True)
    assert st["branch"] == "main"
    assert st["dirty"] is False and st["changes"] == []
    assert st["head"]["subject"] == "add flake.nix" and len(st["head"]["sha"]) == 40
    r = st["remote"]
    assert (r["name"], r["ref"], r["state"]) == ("origin", "refs/heads/main", "ok")
    assert (r["ahead"], r["behind"], r["incoming"]) == (0, 0, [])
    assert r["checked_at"].endswith("Z")


def test_behind_only_after_fetch(repos):
    _, seed, ours = repos
    commit(seed, "a.nix")
    commit(seed, "b.nix")
    sh(seed, "push", "-q", "origin", "main")
    before = G.repo_state(load_config(), do_fetch=False)["remote"]
    assert before["behind"] == 0  # nothing fetched yet
    after = G.repo_state(load_config(), do_fetch=True)["remote"]
    assert after["behind"] == 2 and after["ahead"] == 0
    assert [c["subject"] for c in after["incoming"]] == ["add b.nix", "add a.nix"]
    assert set(after["incoming"][0]) == {"sha", "short", "subject", "author", "date"}
    # The last check is remembered for --no-fetch.
    again = G.repo_state(load_config(), do_fetch=False)["remote"]
    assert again["state"] == "ok" and again["checked_at"] == after["checked_at"]


def test_ahead_and_diverged(repos):
    _, seed, ours = repos
    commit(ours, "local.nix")
    r = G.repo_state(load_config(), do_fetch=True)["remote"]
    assert (r["ahead"], r["behind"]) == (1, 0)
    commit(seed, "theirs.nix")
    sh(seed, "push", "-q", "origin", "main")
    r = G.repo_state(load_config(), do_fetch=True)["remote"]
    assert (r["ahead"], r["behind"]) == (1, 1)


def test_dirty_changes(repos):
    _, _, ours = repos
    (ours / "flake.nix").write_text("{ x = 1; }")
    (ours / "new file.txt").write_text("n")
    st = G.repo_state(load_config())
    assert st["dirty"] is True
    assert {"path": "flake.nix", "status": "M"} in st["changes"]
    assert {"path": "new file.txt", "status": "?"} in st["changes"]


def test_unreachable_remote_is_unknown(repos, tmp_path):
    _, _, ours = repos
    sh(ours, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    r = G.repo_state(load_config(), do_fetch=True)["remote"]
    assert r["state"] == "unknown" and r["error"]
    assert r["checked_at"]


def test_no_upstream(repos):
    _, _, ours = repos
    sh(ours, "checkout", "-q", "-b", "solo")
    r = G.repo_state(load_config())["remote"]
    assert r["state"] == "none" and r["name"] is None


def test_missing_flake(tmp_path, monkeypatch):
    monkeypatch.setenv("NIXCTL_REPO", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        G.repo_state(load_config())


def test_changes_never_writes_the_index(tmp_path):
    """A status poll must not take .git/index.lock: a sync run may be committing."""
    import os, subprocess, time
    from nixctl_lib import git as gitmod
    repo = tmp_path / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "f").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    index = repo / ".git" / "index"
    stamp = time.time() + 5
    os.utime(repo / "f", (stamp, stamp))  # stale stat info: a plain `git status` would refresh the index
    before = index.stat().st_mtime_ns
    gitmod.changes(repo)
    assert index.stat().st_mtime_ns == before
