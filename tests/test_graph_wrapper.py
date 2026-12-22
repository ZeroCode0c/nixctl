"""`nixctl graph|check|explain|spec` hand over to Ariadne's CLI (SPEC §15).

A fake `ariadne` (NIXCTL_ARIADNE) records how it was called, echoes stdin, answers a
document and, unless told not to, rewrites Ariadne's cache like the real one does.
"""

import json
import os
import sys

import pytest

from nixctl_lib import cli, graph
from nixctl_lib.common import paths

FAKE = r'''#!{python}
import json, os, sys
argv = sys.argv[1:]
if argv == ["commands", "--json"]:
    cache = os.path.join(os.environ["XDG_CACHE_HOME"], "ariadne")
    print(json.dumps({{"schema": int(os.environ.get("FAKE_SCHEMA", "2")), "version": "0",
                      "commands": os.environ.get("FAKE_COMMANDS", "graph check explain spec ops diff commands status").split(),
                      "cache": {{"graph": os.path.join(cache, "graph.json"), "rev": os.path.join(cache, "rev", "2")}}}}))
    sys.exit(0)
data = sys.stdin.read() if "batch" in argv else ""
log = os.environ["FAKE_LOG"]
with open(log, "a") as f:
    f.write(json.dumps({{"argv": argv, "stdin": data}}) + "\n")
doc = {{"schema": 1, "argv": argv}}
if os.environ.get("FAKE_WRITE", "1") == "1":
    cache = os.path.join(os.environ["XDG_CACHE_HOME"], "ariadne")
    os.makedirs(cache, exist_ok=True)
    tmp = os.path.join(cache, "graph.json.tmp")
    open(tmp, "w").write(json.dumps(doc) + "\n")
    os.replace(tmp, os.path.join(cache, "graph.json"))
print(json.dumps(doc))
sys.exit(int(os.environ.get("FAKE_CODE", "0")))
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    exe = tmp_path / "ariadne"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("NIXCTL_ARIADNE", str(exe))
    monkeypatch.setenv("NIXCTL_REPO", str(repo))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls.log"))

    def calls():
        return [json.loads(x) for x in (tmp_path / "calls.log").read_text().splitlines()]
    return repo, calls


def nixctl_cache():
    return paths().cache_dir / "graph.json"


@pytest.mark.parametrize("argv", [
    ["graph", "--json"], ["graph", "desktop", "engine"], ["check"], ["explain", "desktop", "engine.extra", "--user", "alice"],
    ["spec", "set", "host:desktop", "engine.extra", "[\"gimp\"]", "--yes", "--json"],
])
def test_the_command_reaches_ariadne_whole_with_the_repo_and_the_language(fake, capfd, argv):
    repo, calls = fake
    code = cli.main(["--lang", "es", *argv])
    assert code == 0
    assert calls() == [{"argv": ["--lang", "es", "--flake", str(repo), *argv], "stdin": ""}]
    assert json.loads(capfd.readouterr().out)["argv"][-len(argv):] == argv


def test_the_exit_code_and_stdin_pass_through(fake, capfd, monkeypatch):
    _, calls = fake
    monkeypatch.setenv("FAKE_CODE", "1")
    import subprocess
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: real(argv, **kw) if "commands" in argv
                        else real(argv, input='[{"op":"attach"}]', text=True, **kw))
    assert cli.main(["spec", "batch", "--yes", "--json"]) == 1
    assert calls()[0]["stdin"] == '[{"op":"attach"}]'


def test_nixctls_cache_follows_ariadnes_byte_for_byte(fake, capfd):
    cli.main(["graph", "--json"])
    assert nixctl_cache().read_bytes() == graph.ariadne_cache().read_bytes()
    assert not list(nixctl_cache().parent.glob("*.tmp"))
    first = nixctl_cache().stat().st_ino
    cli.main(["check"])  # a new evaluation: rewritten again (watchers see it)
    assert nixctl_cache().stat().st_ino != first
    assert json.loads(nixctl_cache().read_text())["argv"][-1] == "check"


def test_an_evaluation_that_writes_nothing_leaves_nixctls_cache_alone(fake, capfd, monkeypatch):
    cli.main(["graph"])
    before = nixctl_cache().read_bytes(), nixctl_cache().stat().st_ino
    monkeypatch.setenv("FAKE_WRITE", "0")
    cli.main(["graph"])
    assert (nixctl_cache().read_bytes(), nixctl_cache().stat().st_ino) == before


def test_without_ariadne_it_is_an_error_document(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NIXCTL_ARIADNE", "")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cli.main(["graph", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "graph_no_ariadne"


@pytest.mark.parametrize("argv,want", [
    (["graph"], ["graph"]), (["--lang", "es", "check", "--json"], ["check", "--json"]),
    (["--lang=es", "spec", "batch"], ["spec", "batch"]), (["status"], None), (["--help"], None),
    (["lang", "graph"], None), ([], None),
])
def test_split_finds_the_command_after_the_global_options(argv, want):
    assert graph.split(argv) == want


def test_help_still_lists_the_commands(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert all(c in out for c in graph.COMMANDS)


def test_whatever_ariadne_lists_is_handed_over_verbatim(fake, capfd):
    repo, calls = fake
    assert graph.split(["ops", "replay", "--json"]) == ["ops", "replay", "--json"]
    assert cli.main(["diff", "HEAD~1", "--host", "desktop", "--json"]) == 0
    assert calls()[-1]["argv"] == ["--lang", "en", "--flake", str(repo), "diff", "HEAD~1", "--host", "desktop", "--json"]


def test_nixctls_own_names_win(fake):
    assert graph.split(["status"]) is None   # Ariadne lists "status" too in the fake


def test_the_list_is_kept_per_executable(fake, monkeypatch, tmp_path):
    graph.commands()
    monkeypatch.setenv("FAKE_COMMANDS", "graph")
    assert "diff" in graph.commands()          # same executable: the kept answer
    exe = tmp_path / "ariadne"
    exe.write_text(exe.read_text() + "\n")    # a new Ariadne
    assert graph.commands() == ["graph"]


def test_an_unknown_schema_is_refused(fake, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_SCHEMA", "9")
    assert cli.main(["graph", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "graph_schema"


def test_ariadne_hears_which_lock_wins(fake, capfd, monkeypatch):
    repo, _ = fake
    from nixctl_lib import flakelock
    local = flakelock.local_path(repo)
    monkeypatch.setattr(flakelock, "prepare", lambda repo, config=None: local)
    seen = {}
    real = __import__("subprocess").run

    def spy(argv, **kw):
        if "commands" not in argv:
            seen.update(kw.get("env") or {})
        return real(argv, **kw)
    monkeypatch.setattr(__import__("subprocess"), "run", spy)
    cli.main(["check"])
    assert seen.get(flakelock.ARIADNE_ENV) == str(local)


def test_own_names_match_the_parser():
    from nixctl_lib.plan import GOALS
    parser = cli.build_parser()
    names = set(parser._subparsers._group_actions[0].choices) - set(graph.commands())
    assert names <= graph.OWN and set(GOALS) <= graph.OWN
