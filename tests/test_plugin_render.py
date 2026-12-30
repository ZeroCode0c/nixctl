"""Runs the Noctalia plugin's entries in a real Luau VM with stubbed host APIs.

Every `nixctl` call the plugin makes is answered with the output of tools/fake-nixctl,
so the plugin is exercised against the contract fixtures. Every ui.* tree is checked
against Noctalia 5.6's per-control prop lists, palette roles and (when the Noctalia
source is available) the Tabler glyph names.

Needs the `luau` interpreter; skipped when it is not on PATH.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin" / "nixctl"
FAKE = ROOT / "tools" / "fake-nixctl"
HARNESS = ROOT / "tests" / "plugin_harness.luau"
LUAU = shutil.which("luau")

pytestmark = pytest.mark.skipif(LUAU is None, reason="luau interpreter not available")

# Noctalia 5.6.0, src/scripting/ui/ui_tree_reconciler.cpp knownProps().
COMMON = {"width", "height", "flexGrow", "opacity", "visible"}
KNOWN_PROPS = {
    "flex": COMMON | {"gap", "padding", "paddingH", "paddingV", "align", "justify", "fill", "radius", "border",
                      "borderWidth", "minWidth", "minHeight", "onClick", "onHover", "tooltip", "clip"},
    "box": COMMON | {"fill", "radius", "border", "borderWidth", "softness", "onClick", "onHover", "tooltip"},
    "label": COMMON | {"text", "fontSize", "color", "fontWeight", "maxWidth", "maxLines", "textAlign",
                       "fontFamily", "baseline", "shadow"},
    "glyph": COMMON | {"name", "size", "color"},
    "image": COMMON | {"path", "radius", "fit", "border", "borderWidth", "onClick", "onHover", "tooltip"},
    "separator": COMMON | {"thickness", "color", "spacing", "orientation"},
    "spacer": COMMON,
    "progress": COMMON | {"progress", "fill", "track", "radius", "marker", "markerColor"},
    "ring": COMMON | {"progress", "fill", "track", "thickness"},
    "button": COMMON | {"text", "glyph", "fontSize", "glyphSize", "variant", "contentAlign", "enabled", "selected",
                        "onClick", "onRightClick", "tooltip", "controlSize", "onHover"},
    "graph": COMMON | {"values", "values2", "color", "color2", "lineWidth", "fillOpacity", "onPointerMove",
                       "onPointerLeave"},
    "toggle": COMMON | {"checked", "enabled", "onChange"},
    "slider": COMMON | {"min", "max", "step", "value", "enabled", "onChange", "onDragEnd", "controlSize"},
    "select": COMMON | {"options", "selectedIndex", "enabled", "placeholder", "onChange", "controlSize"},
    "input": COMMON | {"value", "placeholder", "fontSize", "enabled", "password", "multiline", "focus", "onChange",
                       "onSubmit", "controlSize", "submitOnEnter", "frameVisible"},
    "markdown": COMMON | {"text"},
    "scroll": COMMON | {"fill", "radius", "border", "borderWidth", "gap", "padding", "paddingH", "paddingV",
                        "align", "justify", "stickToBottom", "onScroll", "scrollToBottomRev", "revealKey"},
    "compositing": {"translateX", "translateY", "scale", "scaleX", "scaleY", "rotation"},
}
# docs/user/theming/palette.mdx
PALETTE = {
    "primary", "on_primary", "primary_container", "on_primary_container", "secondary", "on_secondary",
    "secondary_container", "on_secondary_container", "tertiary", "on_tertiary", "tertiary_container",
    "on_tertiary_container", "error", "on_error", "error_container", "on_error_container", "surface",
    "on_surface", "surface_variant", "on_surface_variant", "surface_container", "surface_container_low",
    "surface_container_high", "surface_container_highest", "outline", "outline_variant", "shadow", "scrim",
    "hover", "on_hover",
}


def noctalia_source() -> Path | None:
    env = os.environ.get("NOCTALIA_SRC")
    if env and Path(env).is_dir():
        return Path(env)
    return None


def glyph_names() -> set[str] | None:
    src = noctalia_source()
    if not src:
        return None
    table = src / "lib" / "assets" / "fonts" / "tabler.json"
    return set(json.loads(table.read_text())) if table.is_file() else None


def lua_str(s: str) -> str:
    return "[==[" + s + "]==]"


def lua_value(v) -> str:
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return lua_str(v)
    if isinstance(v, (list, tuple, set)):
        return "{" + ", ".join(lua_value(x) for x in v) + "}"
    if isinstance(v, dict):
        return "{" + ", ".join(f"[ {lua_value(str(k))} ] = {lua_value(x)}" for k, x in v.items()) + "}"
    raise TypeError(type(v))


def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        else:
            out[key] = v
    return out


def inline_requires(path: Path, patch=None) -> str:
    text = path.read_text(encoding="utf-8")
    if patch and patch[0] in text:  # (old, new): a one-off edit of the sources, for overrides
        text = text.replace(patch[0], patch[1])

    def repl(m):
        target = (path.parent / m.group(1)).resolve()
        return "(function()\n" + inline_requires(target, patch) + "\nend)()"

    return re.sub(r'require\("(\.\.?/[^"]+\.luau)"\)', repl, text)


def fake(args, env):
    r = subprocess.run([str(FAKE), *args], capture_output=True, text=True, env=env, timeout=30)
    return {"exitCode": r.returncode, "stdout": r.stdout, "stderr": r.stderr, "timedOut": False}


CANNED = [
    ["status", "--json", "--no-fetch"],
    ["status", "--json", "--fetch"],
    ["stats", "--json"],
    ["runs", "--json", "--limit", "50"],
    ["plan", "update", "--json", "--host", "desktop"],
    ["plan", "update", "--json", "--host", "laptop"],
    ["plan", "gc", "--json", "--older-than", "3", "--host", "desktop"],
    ["plan", "clean", "--json", "--preset", "deep", "--host", "desktop"],
    ["plan", "sync", "--json", "--host", "desktop"],
    ["plan", "lock-reset", "--json", "--host", "desktop"],
    ["run", "update", "--json", "--yes", "--host", "desktop", "--decide", "dots_local=keep"],
    ["run", "clean", "--json", "--yes", "--preset", "deep", "--host", "desktop"],
    ["run", "gc", "--json", "--yes", "--older-than", "3", "--host", "desktop"],
    ["run", "sync", "--json", "--yes", "--host", "desktop"],
]


BASE_CONFIG = {'command': 'nixctl', 'poll_seconds': 60, 'fetch_minutes': 15, 'notify_remote': True,
               'notify_runs': True, 'terminal_command': 'NIX', 'storage_advanced_view': [],
               'config_view': []}


def run_entry(tmp_path, entry: str, script: str, scenario="behind", lang="es", stream_fixture=None,
              error=False, missing=False, config=None, prelude="", patch=None):
    env = dict(os.environ, NIXCTL_FAKE_STATUS=scenario, NIXCTL_FAKE_DELAY="0",
               NIXCTL_FAKE_STATE=tempfile.mkdtemp(dir=tmp_path))
    if error:
        env["NIXCTL_FAKE_ERROR"] = "1"
    responses = {}
    for args in CANNED:
        key = " ".join(["--lang", lang, *args])
        if missing:
            responses[key] = {"exitCode": 127, "stdout": "", "stderr": "nixctl: not found", "timedOut": False}
        else:
            responses[key] = fake(["--lang", lang, *args], env)
    stream = []
    if stream_fixture:
        stream = (ROOT / "tests" / "fixtures" / stream_fixture).read_text().splitlines()
    translations = flatten(json.loads((PLUGIN / "translations" / f"{lang}.json").read_text()))
    glyphs = glyph_names()
    bundle = "\n".join([
        f"KNOWN_PROPS = {lua_value({k: {p: True for p in v} for k, v in KNOWN_PROPS.items()})}",
        f"PALETTE = {lua_value({p: True for p in PALETTE})}",
        ("GLYPHS = " + lua_value({g: True for g in glyphs})) if glyphs else
        "GLYPHS = setmetatable({}, { __index = function() return true end })",
        f"CONFIG = {lua_value({**BASE_CONFIG, **(config or {})})}",
        f"SETTINGS = {lua_value({'shell.lang': lang, 'shell.show_close_buttons': True})}",
        f"RESPONSES = {lua_value(responses)}",
        f"STREAM_LINES = {lua_value(stream)}",
        HARNESS.read_text(encoding="utf-8"),
        prelude,
        f"setTranslations({lua_value(translations)})",
        "do",
        inline_requires(PLUGIN / entry, patch),
        "end",
        "drain()",
        script,
        "print('OK')",
    ])
    path = tmp_path / f"bundle-{entry}"
    path.write_text(bundle, encoding="utf-8")
    r = subprocess.run([LUAU, str(path)], capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr
    assert r.returncode == 0 and out.rstrip().endswith("OK"), out[-3000:]
    return out


def test_panel_status_tab(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(hasText("Repositorio"), "status tab shows the repository card")
      expect(hasText("2 commits por recibir"), "behind count, pluralised")
      expect(hasText("fix: keep the dock on the left monitor"), "incoming commits listed")
    """)


def test_panel_every_tab_renders(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      for _, t in ipairs({ "run", "storage", "history", "status" }) do
        onIpc("tab", t); drain()
        expect(OBS.renders > 0, "rendered " .. t)
      end
      onIpc("tab", "storage"); drain()
      expect(hasText("Discos"), "storage tab")
      onIpc("tab", "history"); drain()
      expect(hasText("Historial"), "history tab button")
      expect(hasText("Limpiar generaciones") or hasText("Aplicar sistema"), "history lists runs by goal")
    """)


def test_panel_plan_then_run_passes_decisions(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      onIpc("plan", "update"); drain()
      expect(hasText("Tu decisión"), "decision shown")
      expect(hasText("pide tu contraseña"), "privileged step marked")
      onIpc("confirm", nil); drain()
      local found = false
      for _, c in ipairs(CALLS) do
        if c[2] == "--lang" and c[4] == "run" then
          local line = table.concat(c, " ")
          expect(string.find(line, "--yes", 1, true) ~= nil, "run passes --yes")
          expect(string.find(line, "--decide dots_local=keep", 1, true) ~= nil, "run passes the decision")
          found = true
        end
      end
      expect(found, "run was started")
      local cmd = noctalia.state.get("command")
      expect(cmd and cmd.action == "watch", "service asked to follow the run")
    """)


def test_panel_shows_the_local_lock_and_what_update_means_here(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(hasText("Este equipo va por delante del lock de fábrica en: nixpkgs"), "ahead, as information")
      expect(hasText("Usar la de fábrica") and hasText("Mantener"), "per input: adopt the factory's or hold")
      expect(hasText("Mantenido: home-manager en aa11bb22cc33"), "the hold is listed as an exception")
      expect(hasText("se salta dd44ee55ff66"), "the newer version it skips")
      expect(hasText("Soltar"), "release offered")
      expect(hasText("Siempre como en el repo: nixctl, ariadne"), "follow_repo shown")
      expect(hasText("Actualizar versiones (este equipo)"), "flake-update writes this machine's lock")
      expect(hasText("Volver al lock de fábrica"), "return to the factory lock offered")
      onIpc("plan", "lock-reset"); drain()
      expect(hasText("Volver al lock de fábrica"), "its plan opens")
    """)
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(not hasText("Este equipo va por delante"), "no card with the factory lock")
      expect(not hasText("Actualizar versiones (este equipo)"), "the usual label")
    """, scenario="up_to_date")


def test_panel_partial_send_dialog_needs_a_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("NIXCTL_FAKE_PLAN", "partial")
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      onIpc("plan", "sync"); drain()
      expect(hasText("These changes cannot be sent because:"), "the dialog message")
      onIpc("confirm", nil); drain()
      for _, c in ipairs(CALLS) do
        expect(c[4] ~= "run", "no run before choosing what to send")
      end
    """)


def test_panel_blocked_plan_cannot_start(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      onIpc("plan", "update"); drain()
      expect(hasText("No se puede empezar"), "blockers shown")
      onIpc("confirm", nil); drain()
      for _, c in ipairs(CALLS) do
        expect(c[4] ~= "run", "a blocked plan must not start a run")
      end
    """, scenario="dots_conflict")


def test_panel_dots_conflict_shows_message_not_reason(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(hasText("Changed here and in the repo since the last sync."), "localized message shown")
      expect(not hasText("both_changed"), "reason code is not shown")
    """, scenario="dots_conflict")


@pytest.mark.parametrize("kind", ["error", "missing"])
def test_panel_engine_errors(tmp_path, kind):
    run_entry(tmp_path, "panel.luau", """
      onOpen(nil); drain()
      onIpc("tab", "storage"); drain()
      onIpc("tab", "history"); drain()
      onIpc("plan", "update"); drain()
      expect(OBS.renders > 0, "still renders")
    """, error=kind == "error", missing=kind == "missing")


def test_service_follows_run_and_notifies(tmp_path):
    out = run_entry(tmp_path, "service.luau", """
      local st = noctalia.state.get("status")
      expect(st and st.doc and st.doc.summary.code == "behind", "service published the status")
      expect(#NOTIFICATIONS == 1, "one notification for the incoming commits")
      expect(NOTIFICATIONS[1].opts.actions[1].id == "update", "notification offers Update")
      noctalia.state.set("command", { action = "watch", id = "20261216-100500-update", nonce = 1 })
      drain()
      local run = noctalia.state.get("run")
      expect(run and run.ended and run.ok, "run followed to its end")
      expect(#run.steps == 7, "steps from the start event")
      expect(#NOTIFICATIONS == 2, "run end notified")
      -- same incoming commits again: no second remote notification
      noctalia.state.set("command", { action = "refresh", nonce = 2 }); drain()
      expect(#NOTIFICATIONS == 2, "no repeated remote notification")
      for _, c in ipairs(CALLS) do
        if c[1] == "STREAM" then
          expect(string.find(c[2], "'watch' '20261216-100500-update'", 1, true) ~= nil, "watch command is quoted")
        end
      end
    """, stream_fixture="run-ok.ndjson")
    assert "OK" in out


def test_service_failed_run_notifies_error(tmp_path):
    run_entry(tmp_path, "service.luau", """
      noctalia.state.set("command", { action = "watch", id = "x", nonce = 1 }); drain()
      local run = noctalia.state.get("run")
      expect(run.ended and not run.ok and run.code == "failed", "failed run")
      expect(NOTIFICATIONS[#NOTIFICATIONS].error, "error notification")
    """, stream_fixture="run-failed.ndjson")


def test_service_missing_command(tmp_path):
    run_entry(tmp_path, "service.luau", """
      local st = noctalia.state.get("status")
      expect(st and st.error and st.error.code == "missing", "missing engine reported")
    """, missing=True)


def test_widget_and_shortcut(tmp_path):
    run_entry(tmp_path, "widget.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) }); drain()
      expect(hasText("2"), "badge with commits to receive")
      onRightClick()
      expect(CALLS[#CALLS][1] == "TERMINAL" and CALLS[#CALLS][2] == "NIX", "right click opens the terminal")
    """)
    run_entry(tmp_path, "shortcut.luau", """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) }); drain()
      expect(OBS.shortcutActive == true, "tile active when behind")
      expect(OBS.shortcutLabel == "2 commits por recibir", "tile label")
    """)


# ── copying failures ─────────────────────────────────────────────────────────

FAILED_ID = "20261216-100500-update"


def _press(label):
    """Lua snippet: click the first button whose text is `label` in the last tree."""
    return f"""
      local function find(node)
        if node.__ui == "button" and node.props.text == {lua_str(label)} then return node end
        for _, c in ipairs(node.children) do
          local hit = find(c)
          if hit then return hit end
        end
      end
      local btn = find(OBS.tree)
      expect(btn ~= nil, "button " .. {lua_str(label)} .. " is shown")
      btn.props.onClick(); drain()
    """


def _canned_report(run_id, ok=True):
    if ok:
        doc = '{"schema": 1, "copied": true, "id": "%s", "lines": 4, "bytes": 120}' % run_id
        code = 0
    else:
        doc = '{"schema": 1, "error": {"code": "copy_unavailable", "message": "No se encontró wl-copy (wl-clipboard)."}}'
        code = 2
    return f'RESPONSES["--lang es report {run_id} --copy --json"] = {{ exitCode = {code}, stdout = {lua_str(doc)}, stderr = "" }}'


def _asked_engine_to_copy(run_id):
    return f"""
      local asked = false
      for _, c in ipairs(CALLS) do
        local line = table.concat(c, " ")
        if string.find(line, "report {run_id} --copy --json", 1, true) then asked = true end
        expect(c[4] ~= "watch", "never `watch` from a callback: it would follow the run")
      end
      expect(asked, "the engine was asked to copy the run")
      expect(#CLIPBOARD == 0, "the run text never goes through the plugin (1 MiB output cap)")
    """


def test_panel_copy_of_a_failed_run_is_done_by_the_engine(tmp_path):
    run_entry(tmp_path, "panel.luau", _canned_report(FAILED_ID) + f"""
      noctalia.state.set("run", {{ id = "{FAILED_ID}", goal = "update", host = "desktop", steps = {{}}, log = {{}},
        ended = true, ok = false, code = "failed", message = "The build failed" }})
      onOpen(nil); drain()
      onIpc("tab", "run"); drain()
      {_press("Copiar registro")}
      {_asked_engine_to_copy(FAILED_ID)}
      expect(hasText("Copiado"), "button confirms the copy")
    """)


def test_panel_copy_of_a_running_run_also_asks_the_engine(tmp_path):
    run_entry(tmp_path, "panel.luau", _canned_report("r1") + """
      noctalia.state.set("run", { id = "r1", goal = "apply", host = "desktop", steps = {}, log = {}, ended = false })
      onOpen(nil); drain()
      onIpc("tab", "run"); drain()
    """ + _press("Copiar") + _asked_engine_to_copy("r1"))


def test_panel_copy_failure_shows_the_reason(tmp_path):
    run_entry(tmp_path, "panel.luau", _canned_report("gone", ok=False) + """
      noctalia.state.set("run", { id = "gone", goal = "apply", steps = {}, log = {}, ended = true, ok = false, code = "failed" })
      onOpen(nil); drain()
      onIpc("tab", "run"); drain()
    """ + _press("Copiar registro") + """
      expect(hasText("No se pudo copiar"), "the button says so")
      expect(hasText("No se encontró wl-copy"), "and why, from the engine")
    """)


def test_panel_copy_with_an_outdated_engine_explains_it(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      RESPONSES["--lang es report old --copy --json"] = { exitCode = 2, stdout = "",
        stderr = "nixctl: error: argument <command>: invalid choice: 'report'" }
      noctalia.state.set("run", { id = "old", goal = "apply", steps = {}, log = {}, ended = true, ok = false, code = "failed" })
      onOpen(nil); drain()
      onIpc("tab", "run"); drain()
    """ + _press("Copiar registro") + """
      expect(hasText("invalid choice: 'report'"), "the engine's own error is shown")
    """)


@pytest.mark.parametrize("kind", ["error", "missing"])
def test_panel_error_cards_can_be_copied(tmp_path, kind):
    run_entry(tmp_path, "panel.luau", """
      onOpen(nil); drain()
      onIpc("tab", "storage"); drain()
    """ + _press("Copiar error") + """
      expect(#CLIPBOARD == 1, "error copied")
      expect(#CLIPBOARD[1].text > 0, "with its text")
    """, error=kind == "error", missing=kind == "missing")


def test_failed_run_notification_offers_copy(tmp_path):
    run_entry(tmp_path, "service.luau", _canned_report("x") + """
      noctalia.state.set("command", { action = "watch", id = "x", nonce = 1 }); drain()
      local n = NOTIFICATIONS[#NOTIFICATIONS]
      expect(n.error and n.opts.actions[1].id == "copy", "failure toast offers Copy log first")
      local before = #NOTIFICATIONS
      onNotifyAction("copy", "run"); drain()
    """ + _asked_engine_to_copy("x") + """
      expect(#NOTIFICATIONS == before, "no error toast when the copy worked")
    """, stream_fixture="run-failed.ndjson")


def test_actions_are_nixctls_list_in_its_order(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      local d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      noctalia.state.set("status", { doc = d })
      onOpen(nil); drain()
      local order, primary = {}, nil
      local function walk(node)
        local key = node.props.key
        if type(key) == "string" then
          if key == "goal-apply" then
            primary = node.props.variant
            table.insert(order, "apply")
          elseif string.sub(key, 1, 4) == "act-" then
            table.insert(order, string.sub(key, 5))
          end
        end
        for _, c in ipairs(node.children) do walk(c) end
      end
      walk(OBS.tree)
      expect(primary == "primary", "Apply system is the highlighted action")
      -- nixctl's order, without the store goals (Storage tab) and the per-input lock goals.
      local want = {}
      for _, a in ipairs(d.actions) do
        if a.group ~= "store" and a.id ~= "lock-hold" and a.id ~= "lock-release" then table.insert(want, a.id) end
      end
      expect(table.concat(order, ",") == table.concat(want, ","), "order: " .. table.concat(order, ","))
      expect(table.concat(order, ",") == "apply,apply-home,update,rollback,receive,commit,sync,publish,flake-update,lock-reset",
        "order: " .. table.concat(order, ","))
      expect(hasText("Guardar y subir a GitHub"), "nixctl's label")
      expect(hasText("Riesgo alto"), "nixctl's danger name")
      expect(hasText("2 nuevos"), "nixctl's badge")
    """)


def test_an_unavailable_action_is_disabled_and_says_why(tmp_path):
    run_entry(tmp_path, "panel.luau", FIND + """
      local d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      for _, a in ipairs(d.actions) do
        if a.id == "commit" then
          a.available = false
          a.reason = { code = "lock_not_committed", message = "Solo laptop actualiza el lock de fábrica." }
        end
        if a.id == "receive" then a.available = true; a.reason = nil end
      end
      noctalia.state.set("status", { doc = d })
      onOpen(nil); drain()
      local commit = find("act-commit")
      expect(commit.onClick == nil and commit.opacity < 1, "commit is disabled")
      expect(commit.tooltip == "Solo laptop actualiza el lock de fábrica.", "the tooltip is the reason")
      expect(hasText("→ Solo laptop actualiza el lock de fábrica."), "the reason is shown in the row")
      expect(find("act-receive").onClick ~= nil, "an available one opens its plan")
      -- And with the engine's own answer: nothing to commit on this machine.
      d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      noctalia.state.set("status", { doc = d }); drain()
      expect(find("act-commit").onClick == nil and hasText("→ No hay cambios sin commit."), "engine reason shown")
    """)


def test_variant_labels_come_from_nixctl(tmp_path):
    # Off the authority, "update versions" writes this machine's lock; on it, the repo's.
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(hasText("Actualizar versiones (este equipo)"), "local variant")
      expect(not hasText("Actualizar versiones (flake.lock del repo)"), "not the repo one")
    """, scenario="behind")
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang en status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(hasText("Update versions (the repo's flake.lock)"), "repo variant, in English")
    """, scenario="up_to_date", lang="en")


def test_colours_are_nixctls_unless_the_panel_overrides_a_tone(tmp_path):
    script = FIND + """
      local d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      noctalia.state.set("status", { doc = d })
      onOpen(nil); drain()
      local function glyphColor(key)
        local row
        local function walk(node)
          if node.props.key == key then row = node end
          for _, c in ipairs(node.children) do walk(c) end
        end
        walk(OBS.tree)
        return row.children[1].props.color
      end
      expect(glyphColor("act-rollback") == WANT, "rollback glyph: " .. tostring(glyphColor("act-rollback")))
    """
    run_entry(tmp_path, "panel.luau", 'WANT = "#e5484d"\n' + script)
    run_entry(tmp_path, "panel.luau", 'WANT = "error"\n' + script,
              prelude="", patch=("M.TONE_OVERRIDE = {}", 'M.TONE_OVERRIDE = { danger = "error" }'))


def test_a_dangerous_plan_is_confirmed_twice(tmp_path):
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      onIpc("plan", "sync"); drain()
      onIpc("confirm", nil); drain()
      expect(hasText("Pulsa otra vez para confirmar"), "armed, not started")
      for _, c in ipairs(CALLS) do expect(c[4] ~= "run", "no run after one press") end
      onIpc("confirm", nil); drain()
      local started = false
      for _, c in ipairs(CALLS) do if c[4] == "run" then started = true end end
      expect(started, "the second press starts it")
    """)


def test_an_older_nixctl_without_actions_says_update(tmp_path, monkeypatch):
    monkeypatch.setenv("NIXCTL_FAKE_OLD", "1")
    run_entry(tmp_path, "panel.luau", FIND + """
      local d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      expect(d.actions == nil, "fake serves an old document")
      noctalia.state.set("status", { doc = d })
      onOpen(nil); drain()
      expect(hasText("Este nixctl no describe sus acciones"), "asks to update nixctl")
      expect(find("goal-apply") == nil and find("act-sync") == nil, "no guessed actions")
      onIpc("tab", "run"); drain(); onIpc("tab", "storage"); drain(); onIpc("tab", "history"); drain()
      expect(OBS.renders > 0, "the other tabs still render")
    """)


def test_changing_a_decision_asks_nixctl_for_the_plan_again(tmp_path):
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      onIpc("plan", "update"); drain()
      local before = #CALLS
      find("dec-dots_local").onChange(1)
      expect(not find("goal-gc") and hasText("Actualizando el plan"), "says it is updating")
      drain()
      local asked = table.concat(CALLS[before + 1] or {}, " ")
      expect(string.find(asked, "plan update --json --host desktop --decide dots_local=import", 1, true) ~= nil,
        "re-planned with the choice: " .. asked)
      expect(not hasText("Actualizando el plan"), "done")
      onIpc("confirm", nil); drain()
      expect(string.find(lastRun(), "--decide dots_local=import", 1, true) ~= nil, "the run keeps the choice")
    """)


def test_panel_and_tile_are_called_nix_status(tmp_path):
    for lang, name in (("es", "Estado de Nix"), ("en", "Nix status")):
        run_entry(tmp_path, "panel.luau", f"""
          noctalia.state.set("status", {{ doc = decodeJson(RESPONSES["--lang {lang} status --json --no-fetch"].stdout) }})
          onOpen(nil); drain()
          expect(hasText({lua_str(name)}), "panel title")
        """, lang=lang)


def test_no_host_save_then_preview(tmp_path):
    run_entry(tmp_path, "panel.luau", """
      local function reply(args, doc)
        RESPONSES["--lang es " .. args] = { exitCode = 0, stdout = encodeJson(doc), stderr = "" }
      end
      local function control(key, node)
        node = node or OBS.tree
        if node.props.key == key then return node.props end
        for _, child in ipairs(node.children) do
          local match = control(key, child)
          if match then return match end
        end
      end
      reply("plan apply --json", {goal="apply", blockers={{code="no_host", resolutions={"choose_host"}}}})
      reply("hosts --json", {hosts={"desktop","laptop"}, hostname="laptop"})
      reply("host set desktop --json", {host="desktop"})
      reply("plan apply --json --host desktop", {goal="apply", host="desktop", ok=true})
      onOpen(nil); drain()
      onIpc("plan", "apply"); drain()
      expect(control("host-list").selectedIndex == 1, "suggest matching hostname")
      control("host-list").onChange(0); drain()
      control("save-host").onClick(); drain()
      expect(hasText("desktop"), "new preview uses selected host")
      expect(noctalia.state.get("command").action == "refresh", "refresh status")
      for _, call in ipairs(CALLS) do expect(call[4] ~= "run", "requires confirmation") end
    """)


FIND = """
  local function find(key, node)
    node = node or OBS.tree
    if node.props.key == key then return node.props end
    for _, child in ipairs(node.children) do
      local match = find(key, child)
      if match then return match end
    end
  end
  local function lastRun()
    for i = #CALLS, 1, -1 do
      if CALLS[i][4] == "run" then return table.concat(CALLS[i], " ") end
    end
  end
"""


def test_storage_cleanup_offers_nixctls_presets(tmp_path):
    # The presets, their names and the default come from nixctl (status.cleanup): the
    # panel only remembers which one was picked.
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); onIpc("tab", "storage"); drain()
      local mode = find("gc-mode")
      expect(mode.options[1] == "Recommended" and mode.options[2] == "Deep" and mode.options[3] == "Garbage only",
        "nixctl's presets, in its order: " .. table.concat(mode.options, ","))
      expect(mode.selectedIndex == 0, "nixctl's default preset is selected")
      expect(hasText("Keeps the 5 newest generations"), "the preset says what it keeps")
      mode.onChange(1); drain()
      expect(find("gc-mode").selectedIndex == 1, "the choice is kept")
      expect(hasText("You will not be able to go back"), "the dangerous preset warns before the plan")
      find("goal-gc").onClick(); drain()
      expect(hasText("Limpiar generaciones antiguas · Deep"), "plan title names the preset")
      expect(hasText("you will not be able to go back to them"), "nixctl's warning is shown")
      onIpc("confirm", nil); drain()
      expect(string.find(lastRun(), "run clean --json --yes --preset deep", 1, true) ~= nil,
        "the run is the preset: " .. tostring(lastRun()))
      onIpc("tab", "storage"); drain()
      expect(find("gc-mode").selectedIndex == 1, "still the user's preset afterwards")
    """)


def test_storage_cleanup_custom_age_is_gc_older_than(tmp_path):
    run_entry(tmp_path, "panel.luau", FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); onIpc("tab", "storage"); drain()
      find("gc-mode").onChange(3); drain()
      expect(find("gc-days").value == "14", "custom starts at the default preset's age (nixctl's)")
      find("gc-days").onChange("0"); drain()
      expect(not find("goal-gc").enabled, "reject zero")
      find("gc-days").onChange("3"); drain()
      expect(find("goal-gc").enabled, "accept three days")
      find("goal-gc").onClick(); drain()
      expect(find("step-gc").maxLines > 2, "allow long steps")
      onIpc("confirm", nil); drain()
      expect(string.find(lastRun(), "run gc --json --yes --older-than 3", 1, true) ~= nil, tostring(lastRun()))
    """)


def test_storage_cleanup_without_presets_from_an_old_nixctl(tmp_path):
    run_entry(tmp_path, "panel.luau", FIND + """
      local d = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout)
      d.cleanup = nil
      noctalia.state.set("status", { doc = d })
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(#find("gc-mode").options == 1, "only the custom age")
      expect(not find("goal-gc").enabled, "no age to start from: the user types one")
    """)


# ── Storage tab: optional "Advanced view" (setting storage_advanced_view) ───

ADVANCED_FIND = """
  local function find(key, node)
    node = node or OBS.tree
    if node.props.key == key then return node.props end
    for _, child in ipairs(node.children) do
      local match = find(key, child)
      if match then return match end
    end
  end
  local function logs(needle)
    local n = 0
    for _, line in ipairs(LOGS) do
      if string.find(line, needle, 1, true) then n += 1 end
    end
    return n
  end
"""

# Capture noctalia.log lines so the warning can be counted.
LOG_PRELUDE = """
LOGS = {}
local realLog = noctalia.log
noctalia.log = function(msg) table.insert(LOGS, tostring(msg)); realLog(msg) end
"""

VIEWER = ["qs", "ipc", "-c", "modals", "call", "atlas-storage", "open"]


@pytest.mark.parametrize("lang,label,hint", [
    ("es", "Vista avanzada", "Mapa de qué ocupa el almacén y por qué"),
    ("en", "Advanced view", "Map of what fills the store and why"),
])
def test_storage_advanced_view_button_runs_the_viewer_and_closes(tmp_path, lang, label, hint):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + f"""
      onOpen(nil); onIpc("tab", "storage"); drain()
      local b = find("storage-advanced")
      expect(b ~= nil, "button shown")
      expect(b.text == {lua_str(label)}, "label: " .. tostring(b.text))
      expect(b.tooltip == {lua_str(hint)}, "tooltip: " .. tostring(b.tooltip))
      local before = #CALLS
      b.onClick(); drain()
      expect(#CALLS == before + 2, "one spawn and one close, got " .. (#CALLS - before))
      local spawned = CALLS[before + 1]
      expect(encodeJson(spawned) == encodeJson({lua_value(VIEWER)}), "exact argv: " .. encodeJson(spawned))
      expect(CALLS[before + 2][1] == "CLOSE", "panel closed")
      expect(#NOTIFICATIONS == 0, "no error")
    """, lang=lang, config={"storage_advanced_view": VIEWER})


def test_storage_advanced_view_shown_even_when_stats_fail(tmp_path):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(find("storage-advanced") ~= nil, "button shown above the error card")
    """, error=True, config={"storage_advanced_view": ["viewer"]})


def test_storage_advanced_view_absent_by_default(tmp_path):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(hasText("Discos"), "storage tab unchanged")
      expect(find("storage-advanced") == nil, "no button")
      expect(not hasText("Vista avanzada"), "no label")
      expect(logs("storage_advanced_view") == 0, "no warning for the default")
    """, prelude=LOG_PRELUDE)


@pytest.mark.parametrize("value", [
    "qs ipc call atlas-storage open",          # a string: would need a shell to split
    ["qs", 3],                          # not only strings
    [""],                               # no program
    ["  "],
    {"program": "qs"},                  # a map, not a list
    True,
])
def test_storage_advanced_view_invalid_value_hides_and_warns_once(tmp_path, value):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(find("storage-advanced") == nil, "no button")
      expect(hasText("Discos"), "rest of the tab unchanged")
      for _ = 1, 3 do onIpc("tab", "storage"); drain() end
      expect(logs("ignoring storage_advanced_view") == 1, "warned once, got " .. logs("ignoring storage_advanced_view"))
      for _, c in ipairs(CALLS) do
        expect(c[1] == "nixctl", "nothing else spawned: " .. tostring(c[1]))
      end
    """, prelude=LOG_PRELUDE, config={"storage_advanced_view": value})


def test_storage_advanced_view_launch_failure_keeps_panel_open(tmp_path):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      noctalia.runAsync = function(argv) table.insert(CALLS, argv); return false end
      find("storage-advanced").onClick(); drain()
      expect(CALLS[#CALLS][1] == "/home/test/bin/viewer", "~ expanded in the program")
      expect(CALLS[#CALLS][2] == "--flag with spaces", "arguments kept whole")
      for _, c in ipairs(CALLS) do expect(c[1] ~= "CLOSE", "panel stays open") end
      expect(#NOTIFICATIONS == 1 and NOTIFICATIONS[1].error, "error notified")
      expect(NOTIFICATIONS[1].title == "No se pudo abrir la vista avanzada", NOTIFICATIONS[1].title)
    """, config={"storage_advanced_view": ["~/bin/viewer", "--flag with spaces"]})


# ── Header: optional "Configuration" button (setting config_view) ────────────

CONFIG_VIEWER = ["qs", "ipc", "-c", "modals", "call", "atlas-config", "open"]

# The header row is the first child of the panel's root column.
HEADER_FIND = ADVANCED_FIND + """
  local function header()
    return OBS.tree.children[1]
  end
  local function headerIndex(key)
    for i, child in ipairs(header().children) do
      if child.props.key == key then return i end
    end
  end
"""


@pytest.mark.parametrize("lang,label,hint", [
    ("es", "Configuración", "Mapa de la configuración del sistema"),
    ("en", "Configuration", "Map of this system's configuration"),
])
def test_config_view_button_in_the_header_runs_the_viewer_and_closes(tmp_path, lang, label, hint):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + f"""
      noctalia.state.set("status", {{ doc = decodeJson(RESPONSES["--lang {lang} status --json --no-fetch"].stdout) }})
      onOpen(nil); drain()
      local i = headerIndex("config-view")
      expect(i == 3, "right after the title, before refresh: " .. tostring(i))
      expect(header().children[4].props.glyph == "refresh", "refresh follows it")
      local b = find("config-view")
      expect(b.text == {lua_str(label)}, "label: " .. tostring(b.text))
      expect(b.tooltip == {lua_str(hint)}, "tooltip: " .. tostring(b.tooltip))
      expect(b.glyph == "settings" and b.variant == "outline", "visible, like the other viewer button")
      local before = #CALLS
      b.onClick(); drain()
      expect(#CALLS == before + 2, "one spawn and one close, got " .. (#CALLS - before))
      local spawned = CALLS[before + 1]
      expect(encodeJson(spawned) == encodeJson({lua_value(CONFIG_VIEWER)}), "exact argv: " .. encodeJson(spawned))
      expect(CALLS[before + 2][1] == "CLOSE", "panel closed")
      expect(#NOTIFICATIONS == 0, "no error")
    """, lang=lang, config={"config_view": CONFIG_VIEWER})


def test_config_view_on_every_tab_in_a_plan_and_when_status_fails(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      for _, t in ipairs({ "run", "storage", "history", "status" }) do
        onIpc("tab", t); drain()
        expect(headerIndex("config-view") == 3, "in the header on " .. t)
      end
      onIpc("plan", "update"); drain()
      expect(headerIndex("config-view") == 3, "in the header of a plan preview")
      noctalia.state.set("status", { error = { code = "missing", message = "nixctl was not found" } }); drain()
      onIpc("tab", "status"); drain()
      expect(hasText("nixctl was not found"), "status error shown")
      expect(headerIndex("config-view") == 3, "still there: the viewer reads the engine on its own")
    """, config={"config_view": ["viewer"]})


def test_config_view_absent_by_default(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      noctalia.state.set("status", { doc = decodeJson(RESPONSES["--lang es status --json --no-fetch"].stdout) })
      onOpen(nil); drain()
      expect(find("config-view") == nil, "no button")
      expect(not hasText("Configuración"), "no label")
      expect(#header().children == 5, "header as before: glyph, title, refresh, terminal, close")
      expect(logs("config_view") == 0, "no warning for the default")
    """, prelude=LOG_PRELUDE)


@pytest.mark.parametrize("value", [
    "qs ipc call atlas-config open",    # a string: would need a shell to split
    ["qs", 3],
    [""],
    {"program": "qs"},
    False,
])
def test_config_view_invalid_value_hides_and_warns_once(tmp_path, value):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      onOpen(nil); drain()
      expect(find("config-view") == nil, "no button")
      for _, t in ipairs({ "storage", "history", "status" }) do onIpc("tab", t); drain() end
      expect(logs("ignoring config_view") == 1, "warned once, got " .. logs("ignoring config_view"))
      expect(logs("storage_advanced_view") == 0, "the other viewer's setting is not blamed")
      for _, c in ipairs(CALLS) do
        expect(c[1] == "nixctl", "nothing else spawned: " .. tostring(c[1]))
      end
    """, prelude=LOG_PRELUDE, config={"config_view": value})


def test_config_and_storage_viewers_are_independent(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(find("config-view") ~= nil and find("storage-advanced") ~= nil, "both buttons")
      local before = #CALLS
      find("storage-advanced").onClick(); drain()
      expect(CALLS[before + 1][1] == "storage-viewer", "storage runs its own command")
      before = #CALLS
      find("config-view").onClick(); drain()
      expect(CALLS[before + 1][1] == "config-viewer" and CALLS[before + 1][2] == "--x", "config runs its own")
      expect(#NOTIFICATIONS == 0, "no error")
    """, config={"config_view": ["config-viewer", "--x"], "storage_advanced_view": ["storage-viewer"]})


def test_config_view_with_a_bad_storage_setting_still_works(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(find("storage-advanced") == nil, "bad storage setting: no storage button")
      expect(logs("ignoring storage_advanced_view") == 1, "storage warned once")
      expect(find("config-view") ~= nil, "config button unaffected")
      expect(logs("config_view") == 0, "config not warned")
    """, prelude=LOG_PRELUDE, config={"config_view": ["viewer"], "storage_advanced_view": "a b"})


def test_config_view_launch_failure_keeps_panel_open(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      onOpen(nil); drain()
      noctalia.runAsync = function(argv) table.insert(CALLS, argv); return false end
      find("config-view").onClick(); drain()
      expect(CALLS[#CALLS][1] == "/home/test/bin/atlas", "~ expanded in the program")
      expect(CALLS[#CALLS][2] == "--flag with spaces", "arguments kept whole")
      for _, c in ipairs(CALLS) do expect(c[1] ~= "CLOSE", "panel stays open") end
      expect(#NOTIFICATIONS == 1 and NOTIFICATIONS[1].error, "error notified")
      expect(NOTIFICATIONS[1].title == "No se pudo abrir la vista de configuración", NOTIFICATIONS[1].title)
      expect(NOTIFICATIONS[1].body == "/home/test/bin/atlas", "names the program")
    """, config={"config_view": ["~/bin/atlas", "--flag with spaces"]})


def test_config_view_setting_cleared_before_the_click(tmp_path):
    run_entry(tmp_path, "panel.luau", HEADER_FIND + """
      onOpen(nil); drain()
      local b = find("config-view")
      CONFIG["config_view"] = {}
      local before = #CALLS
      b.onClick(); drain()
      expect(#CALLS == before, "nothing spawned or closed")
      expect(find("config-view") == nil, "re-rendered without the button")
    """, config={"config_view": ["viewer"]})


def test_storage_amounts_and_explicit_refresh(tmp_path):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      local stats = RESPONSES["--lang es stats --json"]
      stats.stdout = encodeJson({
        disks={{mount="/", size=500000000000, used=64000000000, free=430000000000}},
        store={bytes=57700000000, paths=30},
        atlas={current=56000000000, dead=0, old_generations=0},
      })
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(hasText("430,0 GB") and hasText("64,0 GB") and hasText("13%"), "physical bytes")
      expect(hasText("57,7 GB") and hasText("56,0 GB"), "NAR and Atlas")
      RESPONSES["--lang es stats --refresh --json"] = stats
      find("measure-store").onClick()
      expect(not find("measure-store").enabled, "disable duplicate measurements")
      drain()
      expect(find("measure-store").enabled and CALLS[#CALLS][5] == "--refresh", "measure on demand")
    """)


@pytest.mark.parametrize("goal", ["gc", "optimise", "apply", "apply-home", "rollback", "update", "flake-update"])
def test_follow_run_only_after_confirmation(tmp_path, goal):
    run_entry(tmp_path, "panel.luau", ADVANCED_FIND + """
      local goal = "GOAL"
      local id = "20261219-120001-" .. goal
      RESPONSES["--lang es plan " .. goal .. " --json"] = {
        exitCode=0, stdout=encodeJson({goal=goal,ok=true,steps={{id=goal,label="Paso"}}})}
      RESPONSES["--lang es run " .. goal .. " --json --yes"] = {
        exitCode=0, stdout=encodeJson({id=id})}
      onOpen(nil); onIpc("tab", "storage"); drain()
      expect(find("storage-clean") ~= nil, "Atlas cleanup shortcut")
      onIpc("plan", goal); drain()
      for _, c in ipairs(CALLS) do expect(c[1] ~= "qs", "no viewer before confirmation") end
      onIpc("confirm"); drain()
      local last = CALLS[#CALLS]
      expect(table.concat(last, " ") == "qs ipc -c modals call atlas-storage follow " .. id, "watch only")
      expect(noctalia.state.get("command").action == "watch", "native monitoring stays active")
    """.replace("GOAL", goal), config={"storage_advanced_view": ["qs", "ipc", "-c", "modals", "call", "atlas-storage", "open"]})
