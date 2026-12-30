"""Static checks of the Noctalia plugin and of tools/fake-nixctl (no Noctalia needed)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin" / "nixctl"
FAKE = ROOT / "tools" / "fake-nixctl"
FIXTURES = ROOT / "tests" / "fixtures"
SOURCES = sorted(PLUGIN.rglob("*.luau"))
ENTRY_KINDS = ("widget", "service", "panel", "shortcut", "launcher_provider", "desktop_widget", "layer")

# Plugin API level that introduced each capability we use (docs/plugin-api.json, Noctalia 5.6).
FEATURE_LEVELS = {
    r"\bui\.ring\(": 55,                      # ring
    r"onAction\s*=": 56,                     # notification-actions
    r"\bonResume\b|\bonSuspend\b": 48,        # sleep-callbacks
    r"\bstickToBottom\b": 21,                 # plugin-ui-props
    r"\brequire\(": 22,                       # module-require
    r"\bgetSetting\(": 26,                    # get-setting
    r"\btooltip\s*=": 32,                     # container-tooltip (on rows/columns)
    r"\brotation\s*=": 52,                    # declarative-compositing
    r"\bonClick\s*=\s*function": 9,           # ui-callback-closures
}


def manifest():
    with (PLUGIN / "plugin.toml").open("rb") as f:
        return tomllib.load(f)


def source_text():
    return {p: p.read_text(encoding="utf-8") for p in SOURCES}


def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = v
    return out


def catalogs():
    return {p.stem: flatten(json.loads(p.read_text(encoding="utf-8")))
            for p in sorted((PLUGIN / "translations").glob("*.json"))}


# ── manifest ────────────────────────────────────────────────────────────────

def test_manifest_required_keys():
    m = manifest()
    for key in ("id", "name", "version", "plugin_api"):
        assert key in m, key
    assert m["id"] == "zerocode0c/nixctl"
    assert re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", m["version"])
    assert isinstance(m["plugin_api"], int) and m["plugin_api"] > 0
    assert PLUGIN.name == m["id"].split("/")[1], "plugin directory must match the id"


def test_every_entry_file_exists_and_ids_are_unique():
    m = manifest()
    seen = set()
    for kind in ENTRY_KINDS:
        for entry in m.get(kind, []):
            assert (PLUGIN / entry["entry"]).is_file(), entry
            assert entry["id"] not in seen, entry["id"]
            seen.add(entry["id"])
    assert {"service", "status", "panel", "shortcut"} <= seen


def test_every_luau_file_is_used():
    m = manifest()
    entries = {PLUGIN / e["entry"] for kind in ENTRY_KINDS for e in m.get(kind, [])}
    required = set()
    for path, text in source_text().items():
        for rel in re.findall(r'require\("(\.\.?/[^"]+\.luau)"\)', text):
            target = (path.parent / rel).resolve()
            assert target.is_file(), f"{path.name} requires missing {rel}"
            required.add(target)
    assert set(SOURCES) == {p.resolve() for p in entries} | required


def test_plugin_api_is_the_minimum_needed():
    text = "\n".join(source_text().values())
    needed = max(level for pattern, level in FEATURE_LEVELS.items() if re.search(pattern, text))
    assert manifest()["plugin_api"] == needed


def test_get_config_keys_are_declared():
    declared = {s["key"] for s in manifest().get("setting", [])}
    used = set()
    for text in source_text().values():
        used |= set(re.findall(r'getConfig\("([^"]+)"\)', text))
    assert used <= declared, used - declared
    assert declared <= used, f"declared but unread: {declared - used}"


# ── translations ────────────────────────────────────────────────────────────

def test_catalogs_have_identical_keys_and_placeholders():
    cats = catalogs()
    assert {"en", "es"} <= set(cats)
    base = cats["en"]
    for lang, cat in cats.items():
        assert set(cat) == set(base), f"{lang}: {set(cat) ^ set(base)}"
        for key, text in base.items():
            assert set(re.findall(r"\{(\w+)\}", cat[key])) == set(re.findall(r"\{(\w+)\}", text)), (lang, key)


def test_manifest_label_keys_exist():
    en = catalogs()["en"]
    for s in manifest().get("setting", []):
        for k in ("label_key", "description_key"):
            if k in s:
                assert s[k] in en, s[k]


def test_literal_translation_keys_exist():
    en = catalogs()["en"]
    keys = set()
    for text in source_text().values():
        keys |= {("tr", k) for k in re.findall(r'noctalia\.tr\("([^"]+)"\s*[,)]', text)}
        keys |= {("trp", k) for k in re.findall(r'noctalia\.trp\("([^"]+)"\s*[,)]', text)}
    for kind, key in keys:
        if kind == "tr":
            assert key in en, key
        else:
            assert f"{key}.one" in en and f"{key}.other" in en, key


def test_dynamic_translation_families_are_complete():
    en = catalogs()["en"]
    for tab in ("status", "run", "storage", "history"):
        assert f"tabs.{tab}" in en


def test_engine_texts_are_not_translated_here():
    # Goal names, hints, decision options, resolutions, levels and danger names come
    # from nixctl (status.actions/texts, plan choices: SPEC §5.1); the plugin keeps no copy.
    en = catalogs()["en"]
    for family in ("goal.", "goal_hint.", "plan.option.", "plan.resolution.", "risk."):
        assert not [k for k in en if k.startswith(family)], family
    assert [k for k in en if k.startswith("level.")] == ["level.unknown"]  # shown when nixctl gave nothing
    code = "\n".join(source_text().values())
    for gone in ("GOAL_RISK", "RISK_COLOR", "LEVEL_COLOR", "STEP_COLOR"):
        assert gone not in code, gone


# ── safety of subprocess use ────────────────────────────────────────────────

# The getters of a validated external-viewer argv (lib/cli.luau viewerArgv).
VIEWER_GETTERS = ("advancedView", "configView", "networkView")


def test_run_async_always_uses_argv():
    getters = "|".join(VIEWER_GETTERS)
    for path, text in source_text().items():
        # A local is fine only when it holds a validated viewer argv: cli.<getter>(), or
        # openViewer's `read()`, whose every caller passes one of those getters.
        viewers = set(re.findall(rf"local\s+(\w+)\s*=\s*cli\.(?:{getters})\(\)", text))
        if re.search(r"local function openViewer\(read,", text):
            viewers |= set(re.findall(r"local\s+(\w+)\s*=\s*read\(\)", text))
            for arg in re.findall(r"openViewer\(([^,]+),", text):
                assert arg == "read" or re.fullmatch(rf"cli\.(?:{getters})", arg), \
                    f"{path.name}: openViewer with an unvalidated getter: {arg}"
        for m in re.finditer(r"noctalia\.runAsync\(\s*([^\s,)]+)", text):
            arg = m.group(1)
            assert arg.startswith("{") or arg.startswith(("M.argv(", "cli.argv(")) or arg in viewers, \
                f"{path.name}: runAsync with a non-argv command: {arg}"


@pytest.mark.parametrize("key,texts", [
    ("storage_advanced_view", ("storage.advanced", "storage.advanced_hint", "storage.advanced_failed")),
    ("config_view", ("panel.config", "panel.config_hint", "panel.config_failed")),
    ("network_view", ("panel.network", "panel.network_hint", "panel.network_failed")),
])
def test_viewer_settings_are_argv_lists_and_never_a_shell(key, texts):
    setting = next(s for s in manifest()["setting"] if s["key"] == key)
    assert setting["type"] == "string_list" and setting["default"] == [] and setting.get("advanced") is True
    cats = catalogs()
    for lang in ("en", "es"):
        for k in (*texts, f"settings.{key}.label", f"settings.{key}.description"):
            assert cats[lang].get(k), (lang, k)
    cli = (PLUGIN / "lib" / "cli.luau").read_text(encoding="utf-8")
    getter = re.search(r"function M\.(\w+)\(\)\n\s*return viewerArgv\(\"" + key + r"\", noctalia\.getConfig\(\"" + key
                       + r"\"\)\)\nend\n", cli)
    assert getter and getter.group(1) in VIEWER_GETTERS, f"{key}: read through viewerArgv"
    body = re.search(r"local function viewerArgv\(key, v\)([\s\S]*?)\nend\n", cli).group(1)
    # The viewer argv is handed over as is: never joined, quoted or passed to a shell.
    assert not re.search(r"concat|M\.shell|M\.quote|runStream|/bin/sh|runInTerminal", body)
    panel = (PLUGIN / "panel.luau").read_text(encoding="utf-8")
    assert re.search(r"local viewer = read\(\)[\s\S]*?noctalia\.runAsync\(viewer\)\s*then", panel), \
        "viewer is spawned detached (no callback) from the validated argv"
    assert re.search(rf"openViewer\(cli\.{getter.group(1)}, noctalia\.tr\(\"{texts[2]}\"\)\)", panel), \
        f"{key}: opened by openViewer, failure notified with {texts[2]}"


def test_viewer_labels():
    es, en = catalogs()["es"], catalogs()["en"]
    assert es["storage.advanced"] == "Vista avanzada"
    assert es["storage.advanced_hint"] == "Mapa de qué ocupa el almacén y por qué"
    assert (es["panel.config"], en["panel.config"]) == ("Configuración", "Configuration")


def test_run_stream_is_quoted():
    for path, text in source_text().items():
        for m in re.finditer(r"noctalia\.runStream\(\s*([^\s,)]+)", text):
            assert m.group(1).startswith("cli.shell("), f"{path.name}: runStream must use cli.shell()"


def test_no_run_without_confirmation():
    """Only the plan view's Start (startRun) may call `nixctl run`."""
    for path, text in source_text().items():
        hits = re.findall(r'\{\s*"run",', text)
        if path.name == "panel.luau":
            assert len(hits) == 1
            assert re.search(r'function startRun\(\)[\s\S]*?\{\s*"run",', text)
        else:
            assert not hits, path.name


def test_run_logs_are_never_decoded_in_the_plugin():
    """Decoding a whole build log in one callback exceeds Noctalia's 25 ms CPU budget and
    gets the entry disabled: the text of a run comes ready-made from `nixctl report`."""
    text = (PLUGIN / "lib" / "report.luau").read_text(encoding="utf-8")
    assert "json.decode" not in text and "gmatch" not in text
    assert '"report"' in text and '"--copy"' in text


def test_glyph_names_exist():
    src = os.environ.get("NOCTALIA_SRC")
    table = Path(src) / "lib" / "assets" / "fonts" / "tabler.json" if src else None
    if not table or not table.is_file():
        pytest.skip("NOCTALIA_SRC not set")
    names = set(json.loads(table.read_text()))
    used = set()
    for text in source_text().values():
        used |= set(re.findall(r'(?:name|glyph)\s*=\s*"([a-z0-9-]+)"', text))
        used |= set(re.findall(r'setIcon\("([a-z0-9-]+)"', text))
        used |= set(re.findall(r'glyphLine\("([a-z0-9-]+)"', text))
    from_tables = re.findall(r'=\s*"([a-z0-9]+(?:-[a-z0-9]+)+)",', (PLUGIN / "lib" / "format.luau").read_text())
    used |= set(from_tables)
    missing = sorted(u for u in used if u not in names)
    assert not missing, missing


# ── fake-nixctl serves the contract ─────────────────────────────────────────

def fake(args, tmp_path, **env):
    full = dict(os.environ, NIXCTL_FAKE_STATE=str(tmp_path), NIXCTL_FAKE_DELAY="0", **env)
    return subprocess.run([str(FAKE), *args], capture_output=True, text=True, env=full, timeout=30)


@pytest.mark.parametrize("scenario", ["up_to_date", "behind", "dots_conflict", "running", "failed", "offline"])
def test_fake_status_scenarios(tmp_path, scenario):
    r = fake(["--lang", "es", "status", "--json", "--no-fetch"], tmp_path, NIXCTL_FAKE_STATUS=scenario)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    expected = json.loads((FIXTURES / f"status-{scenario}.json").read_text())
    assert doc["schema"] == 1
    assert doc["summary"] == expected["summary"]
    assert set(doc) == set(expected)


def test_fake_stats_and_plan(tmp_path):
    stats = json.loads(fake(["stats", "--json"], tmp_path).stdout)
    assert stats == json.loads((FIXTURES / "stats.json").read_text())
    plan = json.loads(fake(["plan", "update", "--json"], tmp_path).stdout)
    assert plan["ok"] is True and plan["goal"] == "update"
    blocked = fake(["plan", "update", "--json"], tmp_path, NIXCTL_FAKE_STATUS="dots_conflict")
    assert blocked.returncode == 1 and json.loads(blocked.stdout)["ok"] is False


@pytest.mark.parametrize("kind", ["ok", "failed"])
def test_fake_run_and_watch_replay_the_fixture(tmp_path, kind):
    assert "error" in json.loads(fake(["run", "update", "--json"], tmp_path).stdout), "needs --yes"
    started = json.loads(fake(["run", "update", "--json", "--yes", "--decide", "dots_local=keep"],
                              tmp_path, NIXCTL_FAKE_RUN=kind).stdout)
    events = [json.loads(line) for line in fake(["watch", started["id"]], tmp_path).stdout.splitlines()]
    fixture = [json.loads(line) for line in (FIXTURES / f"run-{kind}.ndjson").read_text().splitlines()]
    assert [e["type"] for e in events] == [e["type"] for e in fixture]
    assert events[0]["id"] == started["id"]
    assert events[-1]["ok"] is (kind == "ok")
    idle = fake(["watch", "--current"], tmp_path).stdout.strip()
    assert json.loads(idle) == {"type": "idle"}


def test_fake_errors(tmp_path):
    r = fake(["status", "--json"], tmp_path, NIXCTL_FAKE_ERROR="1")
    assert r.returncode == 2 and json.loads(r.stdout)["error"]["code"] == "fake_error"
    r = fake(["status", "--json"], tmp_path, NIXCTL_FAKE_MISSING="1")
    assert r.returncode == 127 and r.stdout == ""
