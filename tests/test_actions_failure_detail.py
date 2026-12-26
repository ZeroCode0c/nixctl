"""Why a build failed, and which repo the CLI works on.

Two defects found on 2026-12-26 while diagnosing a real `nixos-rebuild` failure:
the reported reason was a progress line, and `explain` could not find the repo it
was standing in.
"""

from pathlib import Path

from nixctl_lib.actions import failure_detail
from nixctl_lib.common import DEFAULT_REPO, load_config, repo_from_cwd

# What nix actually emitted that day, in order. The last entry is the store optimiser's
# progress, relayed at error level because `auto-optimise-store` was on.
REAL = [
    "error: unable to download 'https://cache.nixos.org/nar/0n6263.nar.xz': HTTP error 200",
    "error: ... mullvad-browser-linux-x86_64-16.0.4.tar.xz\n"
    "  no substituter that can build it\n"
    "  (try '--fallback')",
    "linking '/nix/store/x-console-getty.service' to '/nix/store/.links/1g4i0'",
]


def test_reports_the_first_error_not_the_last_message():
    detail = failure_detail(REAL)
    assert detail.startswith("error: unable to download")
    assert "linking" not in detail  # the old behaviour showed exactly this


def test_passes_on_nix_own_suggestion():
    assert "(try '--fallback')" in failure_detail(REAL)


def test_a_progress_line_alone_is_still_reported_rather_than_nothing():
    # No `error:` at all: better the first message than an empty reason.
    assert failure_detail(["linking 'a' to 'b'"]) == "linking 'a' to 'b'"


def test_no_errors_gives_no_detail():
    assert failure_detail([]) == ""
    assert failure_detail(["", "   "]) == ""


def test_hint_is_not_repeated_when_the_error_line_already_carries_it():
    one = ["error: boom (try '--fallback')"]
    assert failure_detail(one).count("--fallback") == 1


def test_repo_discovery_finds_the_instance_that_contains_the_directory(tmp_path):
    repo = tmp_path / "myrepo"
    (repo / "modules" / "packages").mkdir(parents=True)
    (repo / "flake.nix").write_text("{}")
    (repo / ".nixctl.toml").write_text("")
    assert repo_from_cwd(repo / "modules" / "packages") == repo.resolve()


def test_repo_discovery_ignores_a_flake_without_the_marker(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "flake.nix").write_text("{}")  # a flake, but not an instance
    assert repo_from_cwd(plain) is None


def test_repo_discovery_returns_none_outside_any_instance(tmp_path):
    assert repo_from_cwd(tmp_path) is None


def test_env_still_wins_over_the_current_directory(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "flake.nix").write_text("{}")
    (repo / ".nixctl.toml").write_text("")
    monkeypatch.setenv("NIXCTL_REPO", str(tmp_path / "chosen"))
    cfg = load_config()
    assert cfg.repo == Path(tmp_path / "chosen").resolve()
    assert cfg.repo_source == "env"


def test_without_env_or_config_or_instance_it_is_the_default():
    cfg = load_config()
    assert cfg.repo == Path(DEFAULT_REPO).resolve()
    assert cfg.repo_source == "default"
