"""`nixctl storage …` (SPEC §14.1, §4): the cached document, --refresh (lock,
atomic files, progress), why / simulate / diff on the cache, --plan, exit
codes and JSON errors."""

import json
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest

from conftest import FIXTURES, load_fixture
from nixctl_lib import cli
from nixctl_lib.common import Lock, paths
import nixctl_lib.storage as S
from nixctl_lib.storage.contract import validate


def run(capsys, *argv):
    code = cli.main(["--no-lang-prompt", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def js(out):
    return json.loads(out)


def install_cache(generated_at=None, lang=""):
    doc = load_fixture(f"storage{lang}.json")
    if generated_at:
        doc["generated_at"] = generated_at
    cuts = load_fixture("storage-a5-cuts.json")
    cuts["generated_at"] = doc["generated_at"]
    S.write_atomic(S.doc_path(), doc)
    S.write_atomic(S.cuts_path(), cuts)
    return doc


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# -- storage [--json] ------------------------------------------------------------------

def test_missing_cache_is_a_valid_empty_document(capsys):
    code, out, _ = run(capsys, "storage", "--json")
    doc = js(out)
    assert code == 0 and doc["scan"]["state"] == "missing" and validate(doc) == []
    assert doc["apps"] == doc["findings"] == [] and doc["provenance"] is None
    code, out, _ = run(capsys, "storage")
    assert code == 0 and "--refresh" in out


def test_fresh_cache_is_ready_and_printed_as_is(capsys):
    want = install_cache(iso(datetime.now(timezone.utc) - timedelta(hours=1)))
    code, out, _ = run(capsys, "storage", "--json")
    assert code == 0 and js(out) == want


def test_old_cache_is_stale(capsys):
    install_cache(iso(datetime.now(timezone.utc) - timedelta(hours=30)))
    code, out, _ = run(capsys, "storage", "--json")
    assert code == 0 and js(out)["scan"]["state"] == "stale"


def test_human_summary_is_short_and_localized(capsys):
    install_cache(iso(datetime.now(timezone.utc)), lang=".es")
    code, out, _ = run(capsys, "--lang", "es", "storage")
    assert code == 0 and "Análisis del almacén" in out and "hallazgos" in out
    assert len(out.splitlines()) <= 14


# -- --refresh -------------------------------------------------------------------------

def fake_build(seen):
    doc, cuts = load_fixture("storage.json"), load_fixture("storage-a5-cuts.json")

    def build(config, lang=None, progress=None, machine=None):
        # the lock is held while computing: a second refresh would wait
        seen["locked"] = not Lock("storage").try_acquire()
        seen["lang"] = lang
        if progress:
            progress("graph", 1, 2)
            progress("detectors", 9, 9)
        return doc, cuts
    return build


def test_refresh_writes_both_files_under_the_lock(capsys, monkeypatch):
    seen = {}
    monkeypatch.setattr(S, "build_document", fake_build(seen))
    code, out, err = run(capsys, "storage", "--refresh", "--json", "--progress")
    assert code == 0 and seen["locked"] is True
    assert js(out) == load_fixture("storage.json")
    assert json.loads(S.doc_path().read_text()) == load_fixture("storage.json")
    assert json.loads(S.cuts_path().read_text()) == load_fixture("storage-a5-cuts.json")
    events = [json.loads(line) for line in err.splitlines()]
    assert events == [{"type": "progress", "phase": "graph", "done": 1, "total": 2},
                      {"type": "progress", "phase": "detectors", "done": 9, "total": 9}]
    # nothing left behind: no temporary files, the lock is free again
    assert sorted(p.name for p in paths().cache_dir.iterdir()) == ["storage-cuts.json", "storage.json"]
    assert Lock("storage").try_acquire()


def test_refresh_without_progress_is_quiet_on_stderr(capsys, monkeypatch):
    monkeypatch.setattr(S, "build_document", fake_build({}))
    code, _, err = run(capsys, "storage", "--refresh", "--json")
    assert code == 0 and err == ""


def test_a_second_refresh_waits_for_the_first(capsys, monkeypatch):
    monkeypatch.setattr(S, "build_document", fake_build({}))
    holder = Lock("storage")
    assert holder.try_acquire()
    done = threading.Event()

    def second():
        S.refresh(progress=True)
        done.set()
    t = threading.Thread(target=second)
    t.start()
    assert not done.wait(0.3)          # blocked on the lock
    holder.release()
    t.join(5)
    assert done.is_set()


def test_failed_refresh_keeps_the_old_cache(capsys, monkeypatch):
    from nixctl_lib.common import NixctlError
    old = install_cache(iso(datetime.now(timezone.utc)))

    def boom(*a, **k):
        raise NixctlError("storage_graph", "no store")
    monkeypatch.setattr(S, "build_document", boom)
    code, out, _ = run(capsys, "storage", "--refresh", "--json")
    assert code == 2 and js(out)["error"]["code"] == "storage_graph"
    assert json.loads(S.doc_path().read_text()) == old


def test_atomic_write_never_leaves_a_partial_file(tmp_path, monkeypatch):
    (tmp_path / "w").mkdir()
    target = tmp_path / "w" / "x.json"
    S.write_atomic(target, {"a": 1})

    def bad_replace(a, b):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", bad_replace)
    with pytest.raises(OSError):
        S.write_atomic(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 1} and [p.name for p in target.parent.iterdir()] == ["x.json"]


# -- why / simulate / diff -------------------------------------------------------------

@pytest.mark.parametrize("argv", [["why", "app:ags"], ["simulate", "--action", "a:unify:llvm"],
                                  ["diff", "--action", "a:unify:llvm"]])
def test_without_a_scan_the_error_is_no_scan(capsys, argv):
    code, out, _ = run(capsys, "storage", *argv, "--json")
    assert code == 2 and js(out)["error"]["code"] == "no_scan"
    code, _, err = run(capsys, "storage", *argv)
    assert code == 2 and "--refresh" in err


def test_why_from_the_cache(capsys):
    install_cache()
    focus = load_fixture("storage-why.json")["focus"]
    code, out, _ = run(capsys, "storage", "why", focus, "--json")
    assert code == 0 and js(out) == load_fixture("storage-why.json")
    code, out, _ = run(capsys, "storage", "--json", "why", "app:pdfsam", "--depth", "1")
    assert code == 0 and js(out)["query"] == "app:pdfsam"
    code, out, _ = run(capsys, "storage", "why", "app:nope", "--json")
    assert code == 2 and js(out)["error"]["code"] == "unknown_id"
    code, out, _ = run(capsys, "storage", "why", focus)
    assert code == 0 and "python3-3.12.5" in out and "app:ags" in out


def test_simulate_actions_and_plan_file(capsys, tmp_path):
    install_cache()
    plan = ["a:trim:tesseract", "a:remove:nerd-fonts-iosevka-term", "a:drop:result-old-project"]
    args = [x for a in plan for x in ("--action", a)]
    code, out, _ = run(capsys, "storage", "simulate", *args, "--json")
    assert code == 0 and js(out) == load_fixture("storage-simulate.json")
    f = tmp_path / "plan.json"
    f.write_text(json.dumps({"actions": plan[1:]}))
    code, out, _ = run(capsys, "storage", "simulate", "--action", plan[0], "--plan", str(f), "--json")
    assert code == 0 and js(out) == load_fixture("storage-simulate.json")
    code, out, _ = run(capsys, "storage", "simulate", "--plan", str(f))
    assert code == 0 and "free" in out


@pytest.mark.parametrize("content", ["{", '{"actions": "a:x"}', '{"nope": []}', None])
def test_bad_plan_files_are_errors(capsys, tmp_path, content):
    install_cache()
    f = tmp_path / "plan.json"
    if content is not None:
        f.write_text(content)
    code, out, _ = run(capsys, "storage", "simulate", "--plan", str(f), "--json")
    assert code == 2 and js(out)["error"]["code"] == "plan_invalid"


def test_simulate_errors_are_documents_with_exit_2(capsys):
    install_cache()
    code, out, _ = run(capsys, "storage", "simulate", "--action", "a:nope", "--json")
    assert code == 2 and js(out)["error"]["code"] == "unknown_action"
    code, out, _ = run(capsys, "storage", "simulate", "--json")
    assert code == 2 and js(out)["error"]["code"] == "no_actions"
    S.cuts_path().unlink()
    code, out, _ = run(capsys, "storage", "simulate", "--action", "a:unify:llvm", "--json")
    assert code == 2 and js(out)["error"]["code"] == "no_cut"


def test_diff_uses_the_configured_repo(capsys, monkeypatch):
    install_cache()
    monkeypatch.setenv("NIXCTL_REPO", str(FIXTURES / "storage-a5-repo"))
    plan = ["a:trim:tesseract", "a:remove:nerd-fonts-iosevka-term", "a:drop:result-old-project", "a:unify:llvm"]
    args = [x for a in plan for x in ("--action", a)]
    code, out, _ = run(capsys, "storage", "diff", *args, "--json")
    # unify_family is refused (manual): the command reports a problem
    assert code == 1 and js(out) == load_fixture("storage-diff.json")
    code, out, _ = run(capsys, "storage", "diff", "--action", "a:remove:pdfsam")
    assert code == 0 and out.startswith("--- a/hosts/desktop/packages.nix") and "-    pdfsam" in out
    code, out, _ = run(capsys, "storage", "diff", "--action", "a:drop:result-old-project")
    assert code == 0 and out.strip()


def test_diff_without_a_flake_repo_is_an_error(capsys, monkeypatch, tmp_path):
    install_cache()
    monkeypatch.setenv("NIXCTL_REPO", str(tmp_path))
    code, out, _ = run(capsys, "storage", "diff", "--action", "a:remove:pdfsam", "--json")
    assert code == 2 and js(out)["error"]["code"] == "storage_no_repo"
