import json

from conftest import load_fixture
from nixctl_lib import stats as SS
from nixctl_lib.common import Result, paths


def test_disks_have_root():
    d = SS.disks()
    assert d and d[0]["mount"] == "/"
    assert d[0]["size"] >= d[0]["used"] >= 0 and d[0]["free"] >= 0


def test_path_info_formats():
    assert SS._path_infos('{"/nix/store/a": {"narSize": 3}}') == [{"narSize": 3, "path": "/nix/store/a"}]
    assert SS._path_infos('[{"path": "/nix/store/a", "narSize": 3}]') == [{"path": "/nix/store/a", "narSize": 3}]


def test_store_unmeasured_is_stale():
    s = SS.store_info()
    assert s == {"bytes": None, "paths": None, "measured_at": None, "stale": True}


def test_refresh_measures_and_appends_history(monkeypatch):
    def fake_run(argv, **kw):
        if argv[:3] == ["nix", "path-info", "--all"]:
            return Result(0, json.dumps({"/nix/store/a": {"narSize": 10}, "/nix/store/b": {"narSize": 5}}), "")
        if argv[0] == "nix-store":
            return Result(0, "/x -> /nix/store/a\n/y -> /nix/store/b\n", "")
        return Result(0, "{}", "")
    monkeypatch.setattr(SS, "run", fake_run)
    monkeypatch.setattr(SS, "generations", lambda p: [])
    assert SS.refresh() == []
    assert SS.refresh() == []
    doc = SS.stats_document()
    assert doc["store"]["bytes"] == 15 and doc["store"]["paths"] == 2 and not doc["store"]["stale"]
    assert doc["gc_roots"] == 2
    assert len(doc["history"]["store"]) == 2


def test_refresh_reports_failure(monkeypatch):
    monkeypatch.setattr(SS, "run", lambda argv, **kw: Result(1, "", "error: boom"))
    monkeypatch.setattr(SS, "generations", lambda p: [])
    assert SS.refresh() == ["store: error: boom"]


def test_runs_history_skips_active():
    runs = paths().runs_dir
    for i, state in enumerate(["ok", "failed", "running"]):
        (runs / f"r{i}.json").write_text(json.dumps({"id": f"r{i}", "goal": "apply", "state": state,
                                                      "started_at": f"2026-12-1{i}T00:00:00Z",
                                                      "duration_s": 5}))
    (runs / "junk.json").write_text("not json")
    h = SS.runs_history()
    assert [r["id"] for r in h] == ["r1", "r0"]
    assert h[0]["ok"] is False and h[1]["ok"] is True


def test_document_matches_fixture_keys(monkeypatch):
    monkeypatch.setattr(SS, "generations", lambda p: [])
    doc = SS.stats_document()
    want = load_fixture("stats.json")
    assert set(doc) == set(want)
    assert set(doc["store"]) == set(want["store"])
    assert set(doc["history"]) == set(want["history"])
    assert set(doc["generations"]) == set(want["generations"])
    assert set(doc["disks"][0]) == set(want["disks"][0])


def test_btrfs_subvolumes_share_capacity(monkeypatch):
    from types import SimpleNamespace
    mounts = [("/", "/dev/a"), ("/nix", "/dev/a"), ("/home", "/dev/a"), ("/boot", "/dev/b")]
    monkeypatch.setattr(SS, "_mounts", lambda: mounts)
    monkeypatch.setattr(SS, "os", SimpleNamespace(
        stat=lambda path: SimpleNamespace(st_dev=path),
        statvfs=lambda path: SimpleNamespace(f_blocks=100, f_frsize=1, f_bfree=40, f_bavail=35)))
    assert [d["mount"] for d in SS.disks()] == ["/"]
    assert [d["mount"] for d in SS.disks(include_boot=True)] == ["/", "/boot"]


def test_stats_embeds_only_cached_totals(monkeypatch):
    monkeypatch.setattr(SS, "generations", lambda p: [])
    data = {"scan": {"state": "ready", "measured_at": "2026-12-19T10:11:12Z"},
            "totals": {"current": 100, "dead": 0}, "nodes": [{"name": "hidden"}]}
    (paths().cache_dir / "storage.json").write_text(json.dumps(data))
    atlas = SS.stats_document()["atlas"]
    assert atlas["current"] == 100 and atlas["dead"] == 0 and "nodes" not in atlas
