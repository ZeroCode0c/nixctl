--!nonstrict
-- nixctl panel: Status / Run / Storage / History.
--
-- State comes from the service ("status", "run"); storage and history are read on
-- demand with `nixctl stats --json` / `nixctl runs --json`. Every run goes through a
-- plan preview: `nixctl plan <goal> --json` → blockers, decisions, steps → Start →
-- `nixctl run <goal> --yes [--decide id=option]…`. Nothing runs without that click.

local cli = require("./lib/cli.luau")
local fmt = require("./lib/format.luau")
local report = require("./lib/report.luau")

local TABS = { "status", "run", "storage", "history" }
-- Goals that need an input name: offered per input in the Versions card.
local PER_INPUT = { ["lock-hold"] = true, ["lock-release"] = true }
local LOG_SHOWN = 160

local isOpen = false
local tab = "status"
local status = noctalia.state.get("status")
local run = noctalia.state.get("run")
local stats, statsError, statsLoading = nil, nil, false
local runs, runsError, runsLoading = nil, nil, false
local plan = nil -- { goal, loading, doc, error, choices = {id -> option}, starting, startError }
local closeButton = true
local lastRunSeen = nil
local lastRequestNonce = nil
local copied = nil -- key of the last thing copied, shown as "Copied" on its button
local copyError = nil -- why the last copy failed (engine message), shown under the button
local render -- forward declaration

-- ── small builders ───────────────────────────────────────────────────────────

local function muted(text, extra)
  local props = { text = text, color = "on_surface_variant", fontSize = 12 }
  if extra then
    for k, v in pairs(extra) do
      props[k] = v
    end
  end
  return ui.label(props)
end

local function heading(text)
  return ui.label({ text = text, fontWeight = "bold", color = "on_surface" })
end

local function card(children, fill)
  return ui.column({ gap = 6, padding = 12, radius = 12, fill = fill or "surface_container" }, children)
end

local function kv(key, value, color)
  return ui.row({ gap = 8, align = "center" }, {
    ui.label({ text = key, color = "on_surface_variant", fontSize = 12, width = 120 }),
    ui.label({ text = tostring(value or "—"), color = color or "on_surface", flexGrow = 1, maxLines = 2 }),
  })
end

local function glyphLine(glyph, color, text, textColor)
  return ui.row({ gap = 8, align = "center" }, {
    ui.glyph({ name = glyph, color = color, size = 16 }),
    ui.label({ text = text, color = textColor or "on_surface", flexGrow = 1, maxLines = 12 }),
  })
end

-- ── copying (to paste a failure somewhere: an issue, a chat, a note) ─────────

local function markCopied(key, ok, err)
  copied = ok and key or ("failed:" .. key)
  copyError = (not ok and err) and report.errorText(err) or nil
  render()
end

-- The reason of a failed copy, under the button that failed.
local function copyFailure(key)
  if copied == ("failed:" .. key) and copyError then
    return muted(copyError, { maxLines = 4, color = "error" })
  end
  return nil
end

-- A button that copies getText() when pressed. getText may be a string or a function.
local function copyButton(key, getText, label)
  local done = copied == key
  local failed = copied == ("failed:" .. key)
  return ui.button({
    key = "copy-" .. key,
    text = done and noctalia.tr("copy.done") or (failed and noctalia.tr("copy.failed") or label),
    glyph = done and "check" or "copy",
    tooltip = noctalia.tr("copy.hint"),
    variant = "ghost",
    controlSize = "sm",
    onClick = function()
      local text = type(getText) == "function" and getText() or getText
      markCopied(key, report.copy(text))
    end,
  })
end

-- Same, for a run: the full report is read from the engine first.
local function copyRunButton(id, label)
  local key = "run-" .. tostring(id)
  local done = copied == key
  local failed = copied == ("failed:" .. key)
  return ui.button({
    key = "copy-" .. key,
    text = done and noctalia.tr("copy.done") or (failed and noctalia.tr("copy.failed") or label),
    glyph = done and "check" or "copy",
    tooltip = noctalia.tr("copy.log_hint"),
    variant = "ghost",
    controlSize = "sm",
    onClick = function()
      report.copyRun(id, function(ok, err)
        markCopied(key, ok, err)
      end)
    end,
  })
end

local function doc()
  return type(status) == "table" and status.doc or nil
end

local function runActive()
  if type(run) == "table" and run.id and not run.ended then
    return true
  end
  local d = doc()
  return d ~= nil and type(d.run) == "table" and d.run.state == "running"
end

-- What nixctl says about a goal (status.actions, SPEC §5.1): its name, what it does,
-- whether it can start now and why not. The panel only decides layout, glyphs and
-- (through fmt.TONE_OVERRIDE) colours; it never works out availability by itself.
local function actionOf(goal)
  return fmt.action(doc(), goal)
end

local function whyNot(a)
  if type(a) == "table" and a.available == false and type(a.reason) == "table" then
    return tostring(a.reason.message or a.reason.code or "")
  end
  return nil
end

-- ── data loading ─────────────────────────────────────────────────────────────

local measureFailed = false
local function loadStats(measure)
  if statsLoading then
    return
  end
  statsLoading = true
  measureFailed = false
  if isOpen then render() end
  local args = measure and { "stats", "--refresh", "--json" } or { "stats", "--json" }
  cli.json(args, function(d, err, code)
    statsLoading = false
    measureFailed = measure and (err ~= nil or code ~= 0)
    stats, statsError = d or stats, err
    if isOpen then
      render()
    end
  end, measure and 1650000 or 30000)
end

local function loadRuns()
  if runsLoading then
    return
  end
  runsLoading = true
  cli.json({ "runs", "--json", "--limit", "50" }, function(d, err)
    runsLoading = false
    runs = d and d.items or nil
    runsError = err
    if isOpen then
      render()
    end
  end)
end

-- Cleanup: the presets are nixctl's (status.cleanup, SPEC §8.1); the panel only keeps
-- which one the user picked ("custom" = `gc --older-than DAYS`) while it is loaded.
local gcChoice = nil -- preset id or "custom"; nil = nixctl's default preset
local gcDays = nil -- the custom days as typed; nil = the default preset's own

local statusPicker = {}

local function loadHosts(picker)
  picker.busy, picker.error = true, nil
  cli.json({ "hosts", "--json" }, function(result, err)
    picker.busy, picker.error = false, err
    picker.names = result and result.hosts
    if not err and (type(picker.names) ~= "table" or #picker.names == 0) then
      picker.names = nil
      picker.error = { message = noctalia.tr("plan.no_hosts") }
    end
    picker.index = 1
    for i, name in ipairs(picker.names or {}) do
      if name == result.hostname then picker.index = i end
    end
    render()
  end, 60000)
end

-- Ask nixctl for the plan of `plan` (its goal, extra arguments, host and the choices made
-- so far). Called again whenever a decision changes, so what the plan says (warnings,
-- steps) is always nixctl's answer for the current choices, never a guess of the panel.
local function requestPlan(selectedHost)
  local pending = plan
  local args = { "plan", plan.goal, "--json" }
  for _, a in ipairs(plan.extra or {}) do
    table.insert(args, a)
  end
  local d = doc()
  local host = selectedHost or (plan.doc and plan.doc.host) or (d and d.machine and d.machine.host)
  if type(host) == "string" and host ~= "" then
    table.insert(args, "--host")
    table.insert(args, host)
  end
  -- Only decisions the last plan has: nixctl refuses an id it did not ask for.
  for _, dec in ipairs((plan.doc and plan.doc.decisions) or {}) do
    if plan.choices[dec.id] ~= nil then
      table.insert(args, "--decide")
      table.insert(args, tostring(dec.id) .. "=" .. tostring(plan.choices[dec.id]))
    end
  end
  plan.seq = (plan.seq or 0) + 1
  local seq = plan.seq
  cli.json(args, function(p, err)
    if plan ~= pending or plan.seq ~= seq then
      return
    end
    plan.loading, plan.refreshing = false, false
    plan.doc, plan.error = p, err
    for _, blocker in ipairs((p and p.blockers) or {}) do
      if blocker.code == "no_host" then
        plan.picker = {}
        loadHosts(plan.picker)
        break
      end
    end
    if p and type(p.decisions) == "table" then
      local kept = {}
      for _, dec in ipairs(p.decisions) do
        local mine = plan.choices[dec.id]
        if dec.chosen ~= nil then
          kept[dec.id] = dec.chosen
        elseif mine ~= nil then
          kept[dec.id] = mine
        elseif dec.default ~= nil then
          kept[dec.id] = dec.default
        end
      end
      plan.choices = kept
    end
    render()
  end, (plan.goal == "sync" or plan.goal == "publish") and 900000 or 60000) -- sync/publish evaluate what they send
end

-- `extra`: more arguments for both the plan and the run (e.g. { "--input", "nixpkgs" }).
local function openPlan(goal, extra, selectedHost)
  plan = { goal = goal, loading = true, choices = {}, extra = extra }
  tab = (goal == "gc" or goal == "clean") and "storage" or "status"
  render()
  requestPlan(selectedHost)
end

-- A decision changed: nixctl plans again with it.
local function choose(id, option)
  if plan == nil or plan.choices[id] == option then
    return
  end
  plan.choices[id] = option
  plan.refreshing, plan.armed = true, false
  render()
  requestPlan()
end

local function planReady()
  if plan == nil or plan.doc == nil or plan.starting or plan.refreshing then
    return false
  end
  if plan.doc.ok == false or (type(plan.doc.blockers) == "table" and #plan.doc.blockers > 0) then
    return false
  end
  for _, dec in ipairs(plan.doc.decisions or {}) do
    if plan.choices[dec.id] == nil then
      return false
    end
  end
  return not runActive()
end

-- A second, explicit confirmation: the goal asks for it (action.confirm = "double") or
-- the plan warns of high danger (a cleanup that leaves nothing to roll back to).
local function needsSecondConfirm()
  local a = actionOf(plan.goal)
  if a and a.confirm == "double" then
    return true
  end
  for _, w in ipairs((plan.doc and plan.doc.warnings) or {}) do
    if type(w) == "table" and w.danger == "high" then
      return true
    end
  end
  return false
end

-- Only Atlas understands the cleanup IPC. Leave other configured viewers alone.
local function usesAtlas()
  local viewer = cli.advancedView()
  local expected = { "qs", "ipc", "-c", "modals", "call", "atlas-storage", "open" }
  if not viewer or #viewer ~= #expected then return false end
  for i, arg in ipairs(expected) do
    if viewer[i] ~= arg then return false end
  end
  return true
end

local visualGoals = {
  apply = true, ["apply-home"] = true, update = true, rollback = true, ["flake-update"] = true,
  gc = true, optimise = true, clean = true,
}

local function startRun()
  if not planReady() then
    return
  end
  if needsSecondConfirm() and not plan.armed then
    plan.armed = true
    render()
    return
  end
  local p = plan.doc
  local args = { "run", p.goal or plan.goal, "--json", "--yes" }
  for _, a in ipairs(plan.extra or {}) do
    table.insert(args, a)
  end
  if type(p.host) == "string" then
    table.insert(args, "--host")
    table.insert(args, p.host)
  end
  for _, dec in ipairs(p.decisions or {}) do
    table.insert(args, "--decide")
    table.insert(args, tostring(dec.id) .. "=" .. tostring(plan.choices[dec.id]))
  end
  plan.starting = true
  render()
  local goal = p.goal or plan.goal
  cli.json(args, function(res, err)
    if res and type(res.id) == "string" then
      noctalia.state.set("command", { action = "watch", id = res.id, goal = goal, nonce = noctalia.nowMs() })
      plan = nil
      tab = "run"
      -- The service keeps watching even when Atlas is closed or unavailable.
      if visualGoals[goal] then
        if usesAtlas() then
          noctalia.runAsync({ "qs", "ipc", "-c", "modals", "call", "atlas-storage", "follow", res.id }, function(reply)
            if reply and reply.exitCode == 0 and isOpen and tab == "run" then panel.close() end
          end)
        end
      end
    elseif plan then
      plan.starting = false
      plan.startError = err or { message = noctalia.tr("error.invalid") }
    end
    render()
  end)
end

-- ── Status tab ───────────────────────────────────────────────────────────────

local function errorCard(err, key)
  local rows = { glyphLine("alert-circle", "error", err.message or noctalia.tr("error.failed"), "error") }
  if err.detail and err.detail ~= "" then
    table.insert(rows, muted(err.detail, { maxLines = 6 }))
  end
  table.insert(rows, ui.row({ justify = "end" }, {
    copyButton("error-" .. (key or "x"), function()
      return report.errorText(err)
    end, noctalia.tr("copy.error")),
  }))
  return card(rows, "error_container/0.35")
end

local function hostPicker(rows, picker, pending)
  if picker.error then table.insert(rows, errorCard(picker.error, "host")) end
  if picker.busy then
    table.insert(rows, muted(noctalia.tr("plan.loading")))
  elseif not picker.names then
    table.insert(rows, ui.button({
      key = "load-hosts", text = fmt.resolutionLabel("choose_host", doc()),
      onClick = function() loadHosts(picker); render() end,
    }))
  else
    table.insert(rows, ui.select({
      key = "host-list", options = picker.names, selectedIndex = picker.index - 1,
      controlSize = "sm",
      onChange = function(index)
        picker.index = tonumber(index) + 1
        render()
      end,
    }))
    table.insert(rows, ui.button({
      key = "save-host", text = noctalia.tr("plan.save_host"), controlSize = "sm",
      onClick = function()
        local name = picker.names[picker.index]
        if picker.busy or not name then return end
        picker.busy, picker.error = true, nil
        render()
        cli.json({ "host", "set", name, "--json" }, function(saved, err)
          picker.busy = false
          if not saved or saved.host ~= name then
            picker.error = err or { message = noctalia.tr("error.invalid") }
            render()
            return
          end
          statusPicker = {}
          noctalia.state.set("command", { action = "refresh", nonce = noctalia.nowMs() })
          if pending and plan == pending then
            openPlan(pending.goal, pending.extra, name)
          else
            render()
          end
        end, 60000)
      end,
    }))
  end
end

local function goalButton(goal, variant)
  local a = actionOf(goal)
  return ui.button({
    key = "goal-" .. goal,
    text = fmt.goalLabel(goal, doc()),
    tooltip = whyNot(a) or (a and a.description) or nil,
    variant = variant or "default",
    controlSize = "sm",
    -- Without a catalog (an older nixctl) the plan alone decides.
    enabled = (a == nil or a.available ~= false) and not runActive(),
    onClick = function()
      openPlan(goal)
    end,
  })
end

-- One action of the list: danger glyph, name and what it does, its badge, why it cannot
-- start (when it cannot), the danger level. Everything but the glyph is nixctl's.
local function actionRow(a)
  local goal = tostring(a.id)
  local d = doc()
  local color = fmt.styleColor(a.style)
  local why = whyNot(a)
  local enabled = a.available ~= false and not runActive()
  local title = { ui.label({ text = tostring(a.label or goal), fontWeight = "bold", color = "on_surface" }) }
  if type(a.badge) == "table" and a.badge.text then
    table.insert(title, ui.label({ text = tostring(a.badge.text), fontSize = 11, color = color }))
  end
  if a.needs_password then
    table.insert(title, ui.glyph({ name = "lock", color = "on_surface_variant", size = 12 }))
  end
  return ui.row({
    key = "act-" .. goal,
    gap = 10,
    align = "center",
    padding = 8,
    radius = 10,
    fill = "surface_container_high/0.55",
    opacity = enabled and 1 or 0.45,
    tooltip = why or a.description,
    onClick = enabled and function()
      openPlan(goal)
    end or nil,
  }, {
    ui.glyph({ name = fmt.DANGER_GLYPH[a.danger] or fmt.DANGER_GLYPH.low, color = color, size = 18 }),
    ui.column({ gap = 2, flexGrow = 1 }, {
      ui.row({ gap = 8, align = "center" }, title),
      muted(tostring(a.description or ""), { maxLines = 3 }),
      why and muted("→ " .. why, { maxLines = 3 }) or nil,
    }),
    ui.label({ text = fmt.dangerLabel(a.danger, d), fontSize = 11, color = color }),
  })
end

local function remoteLine(remote)
  if type(remote) ~= "table" or remote.state == "none" then
    return noctalia.tr("status.remote_none"), "on_surface_variant"
  end
  if remote.state == "unknown" then
    return noctalia.tr("status.remote_unknown"), "tertiary"
  end
  local parts = {}
  if (remote.behind or 0) > 0 then
    table.insert(parts, noctalia.trp("status.behind", remote.behind))
  end
  if (remote.ahead or 0) > 0 then
    table.insert(parts, noctalia.trp("status.ahead", remote.ahead))
  end
  if #parts == 0 then
    return noctalia.tr("status.remote_ok"), "on_surface"
  end
  return table.concat(parts, " · "), ((remote.behind or 0) > 0) and "tertiary" or "primary"
end

local function statusTab()
  local out = {}
  if type(status) == "table" and status.error then
    table.insert(out, errorCard(status.error, "status"))
    table.insert(out, ui.row({ gap = 8 }, {
      ui.button({ text = noctalia.tr("panel.terminal"), glyph = "terminal-2", controlSize = "sm", onClick = "onTerminal" }),
    }))
    return out
  end
  local d = doc()
  if d == nil then
    table.insert(out, muted(noctalia.tr("panel.loading")))
    return out
  end

  local s = fmt.summary(status)
  table.insert(out, card({
    glyphLine(fmt.levelGlyph(s.level), fmt.levelColor(s.level, d), s.message or "", "on_surface"),
  }))

  -- Machine and repository
  local m = d.machine or {}
  local repo = d.repo or {}
  local head = repo.head or {}
  local remote = repo.remote or {}
  local remoteText, remoteColor = remoteLine(remote)
  local repoRows = {
    heading(noctalia.tr("status.repo")),
    kv(noctalia.tr("status.machine"), `{m.hostname or "—"} · {m.host or noctalia.tr("status.no_profile")}`),
    kv(noctalia.tr("status.branch"), repo.branch),
    kv(noctalia.tr("status.head"), head.short and `{head.short} {head.subject or ""}` or nil),
    kv(noctalia.tr("status.dirty"),
      repo.dirty and noctalia.trp("status.dirty_count", #(repo.changes or {})) or noctalia.tr("status.clean"),
      repo.dirty and "tertiary" or nil),
    kv(noctalia.tr("status.remote"), remoteText, remoteColor),
  }
  if not m.host or m.host_source == "hostname" then
    hostPicker(repoRows, statusPicker, nil)
  end
  if remote.checked_at then
    table.insert(repoRows, muted(noctalia.tr("status.checked", { when = fmt.ago(remote.checked_at) })))
  end
  if remote.error then
    table.insert(repoRows, muted(tostring(remote.error)))
  end
  local incoming = remote.incoming or {}
  if #incoming > 0 then
    table.insert(repoRows, muted(noctalia.tr("status.incoming")))
    for i, c in ipairs(incoming) do
      if i > 6 then
        break
      end
      table.insert(repoRows, ui.row({ key = "in-" .. tostring(c.sha), gap = 8 }, {
        ui.label({ text = tostring(c.short or ""), color = "primary", fontSize = 12 }),
        ui.label({ text = tostring(c.subject or ""), fontSize = 12, flexGrow = 1, maxLines = 1 }),
      }))
    end
  end
  table.insert(out, card(repoRows))

  -- System
  local sys = d.system or {}
  local sysRows = { heading(noctalia.tr("status.system")) }
  table.insert(sysRows, kv(noctalia.tr("status.profile"),
    sys.generation and noctalia.tr("status.generation", { n = sys.generation }) or nil))
  local rev
  if sys.revision then
    rev = string.sub(tostring(sys.revision), 1, 7) .. (sys.revision_dirty and "-dirty" or "")
      .. " · " .. noctalia.tr(sys.matches_head and "status.matches" or "status.not_applied")
  else
    rev = noctalia.tr("status.revision_unknown")
  end
  table.insert(sysRows, kv(noctalia.tr("status.applied"), rev, if sys.matches_head then nil else "tertiary"))
  if sys.nixos_version then
    table.insert(sysRows, muted(`NixOS {sys.nixos_version} · {sys.kernel or ""}`))
  end
  if sys.booted_differs then
    table.insert(sysRows, glyphLine("refresh", "tertiary", noctalia.tr("status.booted_differs"), "tertiary"))
  end
  table.insert(out, card(sysRows))

  -- Dotfiles
  local dots = d.dots or {}
  local dotsRows = { heading(noctalia.tr("status.dots")) }
  if dots.state == "unsupported" then
    table.insert(dotsRows, muted(noctalia.tr("status.dots_unsupported")))
  elseif dots.state == "clean" then
    table.insert(dotsRows, muted(noctalia.tr("status.dots_clean")))
  else
    local c = dots.counts or {}
    table.insert(dotsRows, kv(noctalia.tr("status.dots"),
      noctalia.tr("status.dots_counts", { ["local"] = c["local"] or 0, incoming = c.incoming or 0, conflict = c.conflict or 0 }),
      dots.state == "conflict" and "error" or "tertiary"))
    for i, item in ipairs(dots.items or {}) do
      if i > 8 then
        break
      end
      local color = item.kind == "conflict" and "error" or "on_surface"
      local glyph = item.kind == "conflict" and "alert-circle" or (item.kind == "incoming" and "arrow-down" or "arrow-up")
      local rows = { glyphLine(glyph, color, tostring(item.name), color) }
      if type(item.message) == "string" and item.message ~= "" then
        table.insert(rows, muted(item.message))
      end
      table.insert(dotsRows, ui.column({ key = "dot-" .. tostring(item.name), gap = 2 }, rows))
    end
  end
  if dots.error then
    table.insert(dotsRows, muted(tostring(dots.error)))
  end
  table.insert(out, card(dotsRows))

  -- Versions: this machine's lock and the factory lock (the repo's). Being ahead of the
  -- factory lock is the normal case; holds are the explicit exceptions (SPEC §7 rule 10).
  local lock = d.lock or {}
  local holds = lock.holds or {}
  if lock.mode == "local" or lock.error or #holds > 0 or #(lock.follow_missing or {}) > 0 then
    local lockRows = { heading(noctalia.tr("status.lock")) }
    local function inputRow(key, text, color, buttons)
      local cells = { muted(text, { flexGrow = 1, color = color }) }
      for _, b in ipairs(buttons) do
        table.insert(cells, ui.button({
          key = key .. "-" .. b.goal, text = b.text, controlSize = "sm", variant = "ghost", enabled = not runActive(),
          onClick = function() openPlan(b.goal, b.args) end,
        }))
      end
      table.insert(lockRows, ui.row({ key = key, gap = 8, align = "center" }, cells))
    end
    if #(lock.ahead or {}) > 0 then
      table.insert(lockRows, glyphLine("arrow-up", "primary",
        noctalia.tr("status.lock_ahead", { inputs = table.concat(lock.ahead, ", ") }), "on_surface"))
    end
    local shown = 0
    for _, inp in ipairs(lock.inputs or {}) do
      if inp.newer == "local" and shown < 6 then
        shown += 1
        local here = inp["local"] and `{inp["local"].rev or "—"} {inp["local"].date or ""}` or "—"
        local there = inp.repo and `{inp.repo.rev or "—"} {inp.repo.date or ""}` or "—"
        inputRow("lock-" .. tostring(inp.name),
          noctalia.tr("status.lock_input", { name = tostring(inp.name), here = here, repo = there }), nil, {
            { goal = "lock-hold", text = noctalia.tr("status.lock_hold"), args = { "--input", tostring(inp.name) } },
            { goal = "lock-reset", text = noctalia.tr("status.lock_adopt"), args = { "--input", tostring(inp.name) } },
          })
      end
    end
    for _, h in ipairs(holds) do
      local held = h.held and `{h.held.rev or "—"} {h.held.date or ""}` or "—"
      local text = noctalia.tr("status.lock_held", { name = tostring(h.name), held = held })
      if h.skipped then
        text ..= " · " .. noctalia.tr("status.lock_skipped", { repo = `{h.skipped.rev or "—"} {h.skipped.date or ""}` })
      end
      if type(h.reason) == "string" and h.reason ~= "" then
        text ..= " · " .. h.reason
      end
      inputRow("hold-" .. tostring(h.name), text, "tertiary", {
        { goal = "lock-release", text = noctalia.tr("status.lock_release"), args = { "--input", tostring(h.name) } },
      })
    end
    if lock.error then
      table.insert(lockRows, glyphLine("alert-triangle", "tertiary",
        noctalia.tr("status.lock_invalid", { error = tostring(lock.error) }), "tertiary"))
    end
    if #(lock.follow_missing or {}) > 0 then
      table.insert(lockRows, glyphLine("alert-triangle", "tertiary",
        noctalia.tr("status.lock_follow_missing", { inputs = table.concat(lock.follow_missing, ", ") }), "tertiary"))
    end
    if #(lock.follow_repo or {}) > 0 then
      table.insert(lockRows, muted(noctalia.tr("status.lock_follow", { inputs = table.concat(lock.follow_repo, ", ") })))
    end
    if #(lock.rolling_missing or {}) > 0 then
      table.insert(lockRows, glyphLine("alert-triangle", "tertiary",
        noctalia.tr("status.lock_rolling_missing", { inputs = table.concat(lock.rolling_missing, ", ") }), "tertiary"))
    end
    -- Rolling (SPEC §7 rule 13): the one place this system is not reproducible, on purpose.
    if #(lock.rolling_targets or {}) > 0 then
      table.insert(lockRows, muted(noctalia.tr("status.lock_rolling",
        { inputs = table.concat(lock.rolling_targets, ", ") })))
    end
    table.insert(out, card(lockRows))
  end

  -- Health and last run
  local health = d.health or {}
  local failed = {}
  for _, u in ipairs(health.failed_units or {}) do
    table.insert(failed, u)
  end
  for _, u in ipairs(health.failed_user_units or {}) do
    table.insert(failed, u)
  end
  local healthRows = { heading(noctalia.tr("status.health")) }
  if #failed == 0 then
    table.insert(healthRows, muted(noctalia.tr("status.health_ok")))
  else
    table.insert(healthRows, glyphLine("alert-triangle", "tertiary",
      noctalia.tr("status.failed_units", { units = table.concat(failed, ", ") }), "tertiary"))
  end
  local last = d.last_run
  if type(last) == "table" then
    local ok = last.state == "ok"
    table.insert(healthRows, kv(noctalia.tr("status.last_run"),
      `{fmt.goalLabel(last.goal)} · {fmt.ago(last.started_at)} · {fmt.duration(last.duration_s)}`,
      if ok then nil else "error"))
    if not ok and last.message then
      table.insert(healthRows, muted(last.message))
    end
  end
  table.insert(out, card(healthRows))

  -- Actions: nixctl's list (status.actions), in its order. "Apply system" is the main
  -- button; the store goals live in the Storage tab and the per-input lock goals in the
  -- Versions card, so they are not repeated here.
  table.insert(out, heading(noctalia.tr("status.actions")))
  local actions = fmt.actions(d)
  if actions == nil then
    -- An older nixctl does not describe its actions. Its plan would still guard every
    -- goal, but guessing labels and availability is exactly what the panel stopped doing.
    table.insert(out, card({
      glyphLine("alert-triangle", fmt.levelColor("warn", d), noctalia.tr("status.actions_outdated")),
      ui.row({ justify = "end" }, {
        ui.button({ text = noctalia.tr("panel.terminal"), glyph = "terminal-2", controlSize = "sm", onClick = "onTerminal" }),
      }),
    }))
    return out
  end
  local apply = actionOf("apply")
  if apply then
    table.insert(out, ui.row({ gap = 10, align = "center" }, {
      ui.button({
        key = "goal-apply",
        text = tostring(apply.label or "apply"),
        glyph = "player-play",
        tooltip = whyNot(apply) or apply.description,
        variant = "primary",
        enabled = apply.available ~= false and not runActive(),
        onClick = function()
          openPlan("apply")
        end,
      }),
      muted(whyNot(apply) or tostring(apply.description or ""), { flexGrow = 1, maxLines = 2 }),
    }))
  end

  table.insert(out, muted(noctalia.tr("status.more_actions")))
  local rows = {}
  for _, a in ipairs(actions) do
    if type(a) == "table" and a.id ~= "apply" and a.group ~= "store" and not PER_INPUT[a.id] then
      table.insert(rows, actionRow(a))
    end
  end
  table.insert(out, card(rows))
  return out
end

-- ── plan preview (shown in place of the tab body) ────────────────────────────

local function planView()
  local p = plan.doc
  local host = (p and p.host) or (doc() and doc().machine and doc().machine.host) or "—"
  -- A cleanup preset is "clean old generations" with nixctl's name for the preset.
  local goalText = fmt.goalLabel(plan.goal, doc())
  for _, pr in ipairs((p and p.preset and p.presets) or {}) do
    if pr.id == p.preset and pr.label then goalText = goalText .. " · " .. tostring(pr.label) end
  end
  local out = {
    ui.label({
      text = noctalia.tr("plan.title", { goal = goalText, host = host }),
      fontSize = 15, fontWeight = "bold", color = "primary",
    }),
  }
  if plan.loading then
    local sending = plan.goal == "sync" or plan.goal == "publish"
    table.insert(out, glyphLine("loader-2", "primary", noctalia.tr(sending and "plan.loading_send" or "plan.loading")))
  elseif plan.error then
    table.insert(out, errorCard(plan.error, "plan"))
  end
  if plan.refreshing then
    table.insert(out, glyphLine("loader-2", "primary", noctalia.tr("plan.updating")))
  end
  if not plan.loading and not plan.error and p then
    if #(p.blockers or {}) > 0 then
      local rows = { heading(noctalia.tr("plan.blockers")) }
      for _, b in ipairs(p.blockers) do
        table.insert(rows, glyphLine("alert-circle", "error", tostring(b.message or b.code), "error"))
        for i, path in ipairs(b.paths or {}) do
          if i > 6 then
            break
          end
          table.insert(rows, muted("  " .. tostring(path)))
        end
        if b.code == "no_host" and plan.picker then
          hostPicker(rows, plan.picker, plan)
        end
        local res = {}
        for _, r in ipairs(b.resolutions or {}) do
          if r ~= "choose_host" then
            table.insert(res, fmt.resolutionLabel(tostring(r), doc()))
          end
        end
        if #res > 0 then
          table.insert(rows, muted("→ " .. table.concat(res, " · ")))
        end
      end
      table.insert(rows, ui.row({ justify = "end" }, {
        copyButton("blockers-" .. tostring(plan.goal), function()
          local lines = { noctalia.tr("plan.title", { goal = goalText, host = host }) }
          for _, b in ipairs(p.blockers) do
            table.insert(lines, `- {b.message or b.code} ({b.code or "?"})`)
            for _, path in ipairs(b.paths or {}) do
              table.insert(lines, "    " .. tostring(path))
            end
          end
          return table.concat(lines, "\n")
        end, noctalia.tr("copy.error")),
      }))
      table.insert(out, card(rows, "error_container/0.35"))
    end
    if #(p.decisions or {}) > 0 then
      local rows = { heading(noctalia.tr("plan.decisions")) }
      for _, dec in ipairs(p.decisions) do
        local labels, selected = {}, -1
        -- nixctl names each option (decisions[].choices); the id if it does not.
        local names = {}
        for _, c in ipairs(dec.choices or {}) do
          if type(c) == "table" and c.id ~= nil then names[c.id] = c.label end
        end
        for i, opt in ipairs(dec.options or {}) do
          table.insert(labels, tostring(names[opt] or opt))
          if plan.choices[dec.id] == opt then
            selected = i - 1
          end
        end
        -- The partial-send dialog says, per file, why it stays and what would go.
        local partial = dec.id == "send_partial"
        table.insert(rows, ui.label({ text = tostring(dec.message or dec.id), maxLines = partial and 40 or 5 }))
        for i, path in ipairs(partial and {} or dec.paths or {}) do
          if i > 6 then
            break
          end
          table.insert(rows, muted("  " .. tostring(path)))
        end
        table.insert(rows, ui.select({
          key = "dec-" .. tostring(dec.id),
          options = labels,
          selectedIndex = selected,
          controlSize = "sm",
          onChange = function(index)
            local opt = (dec.options or {})[(tonumber(index) or 0) + 1]
            if opt ~= nil then
              choose(dec.id, opt)
            end
          end,
        }))
      end
      table.insert(out, card(rows))
    end
    if #(p.warnings or {}) > 0 then
      local rows = { heading(noctalia.tr("plan.warnings")) }
      for _, w in ipairs(p.warnings) do
        table.insert(rows, glyphLine(w.danger == "high" and "alert-octagon" or "alert-triangle",
          fmt.styleColor(w.style), tostring(w.message or w.code)))
      end
      table.insert(out, card(rows))
    end
    local rows = { heading(noctalia.tr("plan.steps")) }
    for i, step in ipairs(p.steps or {}) do
      local label = `{i}. {step.label or step.id}`
      table.insert(rows, ui.label({ key = "step-" .. tostring(step.id), text = label, maxLines = 12 }))
      if step.privileged then
        table.insert(rows, ui.row({ gap = 6, align = "center" }, {
          ui.glyph({ name = "lock", color = "tertiary", size = 14 }),
          muted(noctalia.tr("plan.privileged")),
        }))
      end
    end
    table.insert(out, card(rows))
    if p.ok == false then
      table.insert(out, muted(noctalia.tr("plan.blocked")))
    end
  end
  if plan.startError then
    table.insert(out, errorCard(plan.startError, "start"))
  end
  table.insert(out, ui.row({ gap = 8, justify = "end" }, {
    ui.button({ text = noctalia.tr("plan.cancel"), variant = "ghost", onClick = function()
      plan = nil
      render()
    end }),
    ui.button({
      text = noctalia.tr(plan.armed and "plan.confirm_again" or "plan.confirm"),
      glyph = plan.starting and "loader-2" or "player-play",
      variant = plan.armed and "destructive" or "primary",
      enabled = planReady(),
      onClick = startRun,
    }),
  }))
  return out
end

-- ── Run tab ──────────────────────────────────────────────────────────────────

local function runTab()
  local out = {}
  if type(run) ~= "table" or not run.id then
    table.insert(out, muted(noctalia.tr("run.idle")))
    local last = doc() and doc().last_run
    if type(last) == "table" then
      table.insert(out, kv(noctalia.tr("status.last_run"),
        `{fmt.goalLabel(last.goal)} · {fmt.ago(last.started_at)}`, if last.state == "ok" then nil else "error"))
    end
    return out
  end
  local stateText, stateColor, stateGlyph
  if not run.ended then
    stateText, stateColor, stateGlyph = noctalia.tr("run.running"), fmt.stepColor("running", doc()), "loader-2"
  elseif run.ok then
    stateText, stateColor, stateGlyph = noctalia.tr("run.ok"), fmt.stepColor("ok", doc()), "circle-check"
  elseif run.code == "cancelled" then
    stateText, stateColor, stateGlyph = noctalia.tr("run.cancelled"), fmt.stepColor("skipped", doc()), "player-stop"
  else
    stateText, stateColor, stateGlyph = noctalia.tr("run.failed"), fmt.stepColor("failed", doc()), "circle-x"
  end
  local header = {
    ui.row({ gap = 8, align = "center" }, {
      ui.glyph({ name = stateGlyph, color = stateColor, size = 18 }),
      ui.label({ text = `{fmt.goalLabel(run.goal, doc())} · {run.host or ""}`, fontWeight = "bold", flexGrow = 1 }),
      ui.label({ text = stateText, color = stateColor }),
    }),
    muted(tostring(run.id)),
  }
  if run.message then
    table.insert(header, ui.label({ text = run.message, color = run.ok and "on_surface" or stateColor, maxLines = 4 }))
  end
  if run.ended and not run.ok then
    table.insert(header, ui.row({ justify = "end" }, { copyRunButton(run.id, noctalia.tr("copy.log")) }))
    local why = copyFailure("run-" .. tostring(run.id))
    if why then
      table.insert(header, why)
    end
  end
  if run.ended and run.rollback_available then
    table.insert(header, ui.row({ gap = 8, align = "center" }, {
      muted(noctalia.tr("run.rollback_available"), { flexGrow = 1 }),
      goalButton("rollback", "outline"),
    }))
  end
  table.insert(out, card(header))

  local steps = {}
  for _, s in ipairs(run.steps or {}) do
    local st = s.state or "pending"
    local children = {
      ui.glyph({ name = fmt.STEP_GLYPH[st] or "circle", color = fmt.stepColor(st, doc()), size = 16 }),
      ui.column({ gap = 2, flexGrow = 1 }, {
        ui.label({ text = tostring(s.label or s.id), color = st == "pending" and "on_surface_variant" or "on_surface" }),
        s.message and muted(tostring(s.message), { maxLines = 12 }) or nil,
      }),
    }
    if s.privileged then
      table.insert(children, ui.glyph({ name = "lock", color = "tertiary", size = 14 }))
    end
    table.insert(steps, ui.row({ key = "rs-" .. tostring(s.id), gap = 8, align = "center" }, children))
    local pr = run.progress
    if type(pr) == "table" and pr.step == s.id and (pr.total or 0) > 0 then
      table.insert(steps, ui.row({ key = "rp-" .. tostring(s.id), gap = 8, align = "center" }, {
        ui.progress({ progress = math.clamp((pr.done or 0) / pr.total, 0, 1), height = 6, flexGrow = 1 }),
        muted(noctalia.tr("run.progress", { done = pr.done or 0, total = pr.total })),
      }))
    end
  end
  if #steps > 0 then
    table.insert(out, card(steps))
  end

  local lines = {}
  local log = run.log or {}
  local first = math.max(1, #log - LOG_SHOWN + 1)
  for i = first, #log do
    local entry = log[i]
    table.insert(lines, ui.label({
      key = "log-" .. tostring(i),
      text = tostring(entry.line),
      fontSize = 11,
      color = entry.stream == "stderr" and "on_surface_variant" or "on_surface",
      maxLines = 3,
    }))
  end
  table.insert(out, ui.row({ gap = 8, align = "center" }, {
    ui.label({ text = noctalia.tr("run.log"), fontWeight = "bold", color = "on_surface", flexGrow = 1 }),
    copyRunButton(run.id, noctalia.tr("copy.button")),
  }))
  if run.ok or not run.ended then
    local why = copyFailure("run-" .. tostring(run.id))
    if why then
      table.insert(out, why)
    end
  end
  table.insert(out, ui.scroll({
    height = 200, gap = 2, padding = 8, radius = 8, fill = "surface_container_low",
    stickToBottom = true,
  }, lines))
  if not run.ended then
    table.insert(out, ui.row({ justify = "end" }, {
      ui.button({
        text = noctalia.tr("run.cancel"), glyph = "player-stop", variant = "destructive", controlSize = "sm",
        onClick = function()
          noctalia.runAsync(cli.argv({ "cancel", run.id }), function()
            noctalia.state.set("command", { action = "refresh", nonce = noctalia.nowMs() })
          end)
        end,
      }),
    }))
  end
  return out
end

-- ── Storage tab ──────────────────────────────────────────────────────────────

-- Decimal units match Atlas. NAR bytes describe content, not disk allocation.
local function amount(n)
  if type(n) ~= "number" or n < 0 then return "—" end
  local units = { "B", "kB", "MB", "GB", "TB" }
  local i = 1
  while n >= 1000 and i < #units do
    n /= 1000
    i += 1
  end
  local value = string.format(i == 1 and "%.0f" or "%.1f", n)
  if string.sub(cli.lang() or "", 1, 2) == "es" then
    value = string.gsub(value, "%.", ",")
  end
  return value .. " " .. units[i]
end

local function diskRows(disks)
  local rows = { heading(noctalia.tr("storage.disks")) }
  for _, d in ipairs(disks or {}) do
    local valid = type(d.size) == "number" and d.size > 0 and type(d.used) == "number"
    local ratio = valid and math.clamp(d.used / d.size, 0, 1) or 0
    local color = ratio >= 0.9 and "error" or (ratio >= 0.75 and "tertiary" or "primary")
    local title = tostring(d.mount or "—") .. (d.source and "   " .. d.source or "")
    table.insert(rows, ui.column({ key = "disk-" .. tostring(d.mount), gap = 5 }, {
      ui.row({ align = "center", gap = 8 }, {
        ui.label({ text = title, flexGrow = 1, fontWeight = "bold", maxLines = 1 }),
        ui.label({ text = valid and string.format("%.0f%%", ratio * 100) or "—", color = color, fontWeight = "bold" }),
      }),
      ui.progress({ progress = ratio, height = 9, fill = color, radius = 5 }),
      muted(noctalia.tr("storage.disk_line", { used = amount(d.used), size = amount(d.size), free = amount(d.free) })),
    }))
  end
  if #rows == 1 then table.insert(rows, muted(noctalia.tr("storage.unavailable"))) end
  return card(rows)
end

local function generationRows(items, profile)
  local rows = {}
  for i, g in ipairs(items or {}) do
    if i > 12 then
      break
    end
    local tags = {}
    if g.current then
      table.insert(tags, noctalia.tr("storage.current"))
    end
    if g.booted then
      table.insert(tags, noctalia.tr("storage.booted"))
    end
    local size = g.closure_bytes and amount(g.closure_bytes) or noctalia.tr("storage.size_unknown")
    local rev = g.revision and string.sub(tostring(g.revision), 1, 7) or "—"
    table.insert(rows, ui.row({ key = "gen-" .. profile .. "-" .. tostring(g.number or i), gap = 8, align = "center" }, {
      ui.label({ text = g.number and `#{g.number}` or "—", color = g.current and "primary" or "on_surface", fontWeight = g.current and "bold" or "normal", width = 48 }),
      ui.label({ text = fmt.when(g.date), fontSize = 12, width = 100 }),
      ui.label({ text = rev, fontSize = 12, color = "on_surface_variant", width = 60 }),
      ui.label({ text = size, fontSize = 12, flexGrow = 1 }),
      ui.label({ text = table.concat(tags, " · "), fontSize = 12, color = "primary" }),
    }))
  end
  return rows
end

-- The optional external viewers: Storage's advanced view (setting
-- `storage_advanced_view`) and the header's configuration view (`config_view`). A viewer
-- runs detached, without a shell, and reads the engine on its own: the panel only gets
-- out of its way. `read` is cli.advancedView or cli.configView: the setting is read again
-- on click, in case it changed meanwhile.
local function openViewer(read, failedText)
  local viewer = read()
  if viewer == nil then
    render()
    return
  end
  if noctalia.runAsync(viewer) then
    panel.close()
  else
    noctalia.notifyError(failedText, viewer[1])
  end
end

local function openAdvancedView()
  openViewer(cli.advancedView, noctalia.tr("storage.advanced_failed"))
end

local function openConfigView()
  openViewer(cli.configView, noctalia.tr("panel.config_failed"))
end

local function openNetworkView()
  openViewer(cli.networkView, noctalia.tr("panel.network_failed"))
end

-- Next to Configuration: a network view (`network_view`), when the machine has one.
local function networkViewButton()
  if cli.networkView() == nil then
    return nil
  end
  return ui.button({
    key = "network-view",
    text = noctalia.tr("panel.network"),
    glyph = "wifi",
    tooltip = noctalia.tr("panel.network_hint"),
    variant = "outline",
    controlSize = "sm",
    onClick = openNetworkView,
  })
end

-- In the header, so it is there on every tab, in a plan preview and when status fails.
local function configViewButton()
  if cli.configView() == nil then
    return nil
  end
  return ui.button({
    key = "config-view",
    text = noctalia.tr("panel.config"),
    glyph = "settings",
    tooltip = noctalia.tr("panel.config_hint"),
    variant = "outline",
    controlSize = "sm",
    onClick = openConfigView,
  })
end

local function advancedViewRow()
  if cli.advancedView() == nil then
    return nil
  end
  local buttons = {}
  if usesAtlas() then
    table.insert(buttons, ui.button({
      key = "storage-clean", text = noctalia.tr("storage.custom_clean"),
      variant = "outline", controlSize = "sm",
      onClick = function()
        if noctalia.runAsync({ "qs", "ipc", "-c", "modals", "call", "atlas-storage", "clean" }) then panel.close()
        else noctalia.notifyError(noctalia.tr("storage.advanced_failed"), "qs") end
      end,
    }))
  end
  table.insert(buttons, ui.button({
      key = "storage-advanced",
      text = noctalia.tr("storage.advanced"),
      glyph = "chart-treemap",
      tooltip = noctalia.tr("storage.advanced_hint"),
      variant = "outline",
      controlSize = "sm",
      onClick = openAdvancedView,
  }))
  return ui.row({ justify = "end", gap = 8 }, buttons)
end

local function storageTab()
  local out = {}
  -- Above everything, so it is there even when `nixctl stats` fails or is loading.
  local advanced = advancedViewRow()
  if advanced then
    table.insert(out, advanced)
  end
  if statsError then
    table.insert(out, errorCard(statsError, "stats"))
    if not stats then return out end
  end
  if stats == nil then
    table.insert(out, muted(noctalia.tr("panel.loading")))
    return out
  end
  table.insert(out, diskRows(stats.disks))
  local store = stats.store or {}
  local storeRows = {
    ui.row({ align = "center", gap = 8 }, {
      ui.label({ text = noctalia.tr("storage.store"), fontWeight = "bold", flexGrow = 1 }),
      ui.button({ key = "measure-store", glyph = "refresh", variant = "outline", controlSize = "sm",
        enabled = not statsLoading, text = noctalia.tr(statsLoading and "panel.loading" or "storage.measure"),
        onClick = function() loadStats(true) end }),
    }),
  }
  if measureFailed then
    table.insert(storeRows, muted(noctalia.tr("storage.measure_failed"), { color = "error" }))
  end
  if type(store.bytes) == "number" then
    table.insert(storeRows, ui.label({ color = "primary", fontSize = 16, fontWeight = "bold",
      text = noctalia.tr("storage.store_size", { size = amount(store.bytes), paths = store.paths or "—" }) }))
    table.insert(storeRows, muted(noctalia.tr("storage.logical") .. (store.stale and "" or " · " .. fmt.ago(store.measured_at))))
    if store.stale then
      table.insert(storeRows, muted(noctalia.tr("storage.store_stale", { when = fmt.ago(store.measured_at) }), { color = "tertiary" }))
    end
  else
    table.insert(storeRows, muted(noctalia.tr("storage.store_never")))
  end
  local atlas = stats.atlas
  if atlas then
    table.insert(storeRows, ui.separator({}))
    table.insert(storeRows, muted("Atlas · " .. fmt.ago(atlas.measured_at)))
    for _, k in ipairs({ "current", "old_generations", "other_roots", "dead" }) do
      table.insert(storeRows, kv(noctalia.tr("storage.part_" .. k), amount(atlas[k]), k == "dead" and "tertiary" or "on_surface"))
    end
  end
  local hist = (stats.history and stats.history.store) or {}
  if #hist >= 2 then
    local values = {}
    for _, h in ipairs(hist) do
      table.insert(values, tonumber(h.bytes) or 0)
    end
    table.insert(storeRows, muted(noctalia.tr("storage.store_history", { count = #hist })))
    table.insert(storeRows, ui.graph({ values = fmt.normalize(values), color = "primary", fillOpacity = 0.25, lineWidth = 2, height = 72 }))
    table.insert(storeRows, ui.row({ justify = "space_between" }, {
      muted(fmt.when(hist[1].t)), muted(fmt.when(hist[#hist].t)),
    }))
  end
  table.insert(storeRows, goalButton("optimise", "outline"))
  table.insert(out, card(storeRows))

  -- Generations
  local gens = stats.generations or {}
  local genRows = { heading(noctalia.tr("storage.generations")), muted(noctalia.tr("storage.shared")), muted(noctalia.tr("storage.system_gens")) }
  for _, r in ipairs(generationRows(gens.system, "system")) do
    table.insert(genRows, r)
  end
  if #(gens.home or {}) > 0 then
    table.insert(genRows, muted(noctalia.tr("storage.home_gens")))
    for _, r in ipairs(generationRows(gens.home, "home")) do
      table.insert(genRows, r)
    end
  end
  if stats.gc_roots then
    table.insert(genRows, muted(noctalia.trp("storage.gc_roots", stats.gc_roots)))
  end
  table.insert(out, card(genRows))

  -- Cleanup: nixctl's presets (`clean --preset ID`), or a custom age (`gc --older-than`).
  -- The plan that opens says what goes and warns that it cannot be rolled back to.
  local cleanupDoc = (doc() and doc().cleanup) or {}
  local presets = {}
  for _, pr in ipairs(cleanupDoc.presets or {}) do
    if type(pr) == "table" and type(pr.id) == "string" then table.insert(presets, pr) end
  end
  local choice = gcChoice or cleanupDoc.default or "custom"
  local options, selected, chosen = {}, #presets, nil
  for i, pr in ipairs(presets) do
    table.insert(options, tostring(pr.label or pr.id))
    if pr.id == choice then selected, chosen = i - 1, pr end
  end
  table.insert(options, noctalia.tr("storage.gc_custom"))
  local custom = chosen == nil
  -- The custom age starts at the default preset's own (nixctl's gc_older_than_days).
  local baseDays = nil
  for _, pr in ipairs(presets) do
    if pr.id == cleanupDoc.default and type(pr.options) == "table" then baseDays = pr.options.older_than end
  end
  local daysText = gcDays or (baseDays and tostring(baseDays)) or ""
  local days = string.match(daysText, "^%d+$") and tonumber(daysText) or nil
  local valid = days ~= nil and days >= 1 and days <= 3650
  local controls = {
    ui.select({
      key = "gc-mode", options = options, selectedIndex = selected, flexGrow = 1, controlSize = "sm",
      onChange = function(index)
        local pr = presets[(tonumber(index) or 0) + 1]
        gcChoice = pr and pr.id or "custom"
        render()
      end,
    }),
    ui.button({
      key = "goal-gc", text = noctalia.tr("storage.gc_review"), variant = "primary",
      tooltip = whyNot(actionOf(custom and "gc" or "clean")),
      controlSize = "sm", enabled = (not custom or valid) and not whyNot(actionOf(custom and "gc" or "clean"))
        and not runActive(),
      onClick = function()
        if not custom then
          openPlan("clean", { "--preset", chosen.id })
        elseif valid then
          openPlan("gc", { "--older-than", tostring(days) })
        end
      end,
    }),
  }
  local cleanup = { heading(fmt.goalLabel("clean", doc())), ui.row({ gap = 8, align = "center" }, controls) }
  if custom then
    table.insert(cleanup, ui.row({ gap = 8, align = "center" }, {
      ui.input({
        key = "gc-days", value = daysText, width = 88, controlSize = "sm",
        onChange = function(value)
          gcDays = tostring(value)
          render()
        end,
      }),
      muted(noctalia.tr("storage.gc_days"), { color = valid and "on_surface_variant" or "error" }),
    }))
  elseif type(chosen.hint) == "string" and chosen.hint ~= "" then
    if chosen.danger then
      table.insert(cleanup, glyphLine("alert-triangle", "error", chosen.hint, "error"))
    else
      table.insert(cleanup, muted(chosen.hint, { maxLines = 4 }))
    end
  end
  table.insert(out, card(cleanup))
  return out
end

-- ── History tab ──────────────────────────────────────────────────────────────

local function historyTab()
  local out = {}
  if runsError then
    table.insert(out, errorCard(runsError, "runs"))
    return out
  end
  if runs == nil then
    table.insert(out, muted(noctalia.tr("panel.loading")))
    return out
  end
  if #runs == 0 then
    table.insert(out, muted(noctalia.tr("history.empty")))
    return out
  end
  -- Durations, oldest → newest
  local durations = {}
  for i = #runs, 1, -1 do
    local d = runs[i].duration_s
    if type(d) == "number" then
      table.insert(durations, d)
    end
  end
  if #durations >= 2 then
    table.insert(out, card({
      muted(noctalia.tr("history.durations", { count = #durations })),
      ui.graph({ values = fmt.normalize(durations), color = "secondary", fillOpacity = 0.2, lineWidth = 2, height = 56 }),
    }))
  end
  local rows = {}
  for _, r in ipairs(runs) do
    local st = r.state or "failed"
    local glyph = (st == "ok" and "circle-check") or (st == "running" and "loader-2")
      or (st == "cancelled" and "player-stop") or "circle-x"
    local color = (st == "ok" and "primary") or (st == "running" and "primary")
      or (st == "cancelled" and "on_surface_variant") or "error"
    local children = {
      ui.row({ gap = 8, align = "center" }, {
        ui.glyph({ name = glyph, color = color, size = 16 }),
        ui.label({ text = fmt.goalLabel(r.goal, doc()), fontWeight = "bold", width = 140 }),
        ui.label({ text = tostring(r.host or ""), fontSize = 12, color = "on_surface_variant", width = 50 }),
        ui.label({ text = fmt.when(r.started_at), fontSize = 12, flexGrow = 1 }),
        ui.label({ text = fmt.duration(r.duration_s), fontSize = 12 }),
      }),
    }
    if st ~= "ok" and r.message then
      table.insert(children, muted(tostring(r.message), { maxLines = 2 }))
    end
    if st ~= "ok" and st ~= "running" and r.id then
      table.insert(children, ui.row({ justify = "end" }, { copyRunButton(r.id, noctalia.tr("copy.log")) }))
      local why = copyFailure("run-" .. tostring(r.id))
      if why then
        table.insert(children, why)
      end
    end
    table.insert(rows, ui.column({ key = "run-" .. tostring(r.id), gap = 2 }, children))
  end
  table.insert(out, card(rows))
  return out
end

-- ── frame ────────────────────────────────────────────────────────────────────

local function tabButton(id)
  local label = noctalia.tr("tabs." .. id)
  if id == "run" and runActive() then
    label = label .. " •"
  end
  return ui.button({
    key = "tab-" .. id,
    text = label,
    variant = tab == id and "secondary" or "ghost",
    selected = tab == id,
    controlSize = "sm",
    flexGrow = 1,
    onClick = function()
      tab = id
      plan = nil
      copied = nil
      copyError = nil
      if id == "storage" then
        loadStats()
      elseif id == "history" then
        loadRuns()
      end
      render()
    end,
  })
end

render = function()
  if not isOpen then
    return
  end
  local d = doc()
  local s = fmt.summary(status)
  local headerChildren = {
    ui.glyph({ name = "snowflake", color = fmt.levelColor(s.level, doc()), size = 20 }),
    ui.column({ gap = 0, flexGrow = 1 }, {
      ui.label({ text = noctalia.tr("panel.title"), fontSize = 16, fontWeight = "bold" }),
      muted(d and d.machine and `{d.machine.hostname or ""} · {d.machine.host or noctalia.tr("status.no_profile")}` or ""),
    }),
    ui.button({ glyph = "refresh", variant = "ghost", tooltip = noctalia.tr("panel.refresh"), onClick = function()
      noctalia.state.set("command", { action = "fetch", nonce = noctalia.nowMs() })
      if tab == "storage" then
        loadStats()
      elseif tab == "history" then
        loadRuns()
      end
    end }),
    ui.button({ glyph = "terminal-2", variant = "ghost", tooltip = noctalia.tr("panel.terminal"), onClick = "onTerminal" }),
  }
  local configView = configViewButton()
  if configView then
    table.insert(headerChildren, 3, configView)  -- after the title, before refresh
  end
  local networkView = networkViewButton()
  if networkView then
    table.insert(headerChildren, configView and 4 or 3, networkView)  -- after Configuration
  end
  if closeButton then
    table.insert(headerChildren, ui.button({ glyph = "x", variant = "ghost", tooltip = noctalia.tr("panel.close"), onClick = function()
      panel.close()
    end }))
  end
  local tabs = {}
  for _, id in ipairs(TABS) do
    table.insert(tabs, tabButton(id))
  end
  local body
  if plan then
    body = planView()
  elseif tab == "run" then
    body = runTab()
  elseif tab == "storage" then
    body = storageTab()
  elseif tab == "history" then
    body = historyTab()
  else
    body = statusTab()
  end
  panel.render(ui.column({ flexGrow = 1, gap = 12 }, {
    ui.row({ gap = 8, align = "center" }, headerChildren),
    ui.row({ gap = 4 }, tabs),
    ui.scroll({ key = "body-" .. (plan and "plan" or tab), flexGrow = 1, gap = 10 }, body),
  }))
end

function onTerminal()
  local cmd = noctalia.getConfig("terminal_command")
  if type(cmd) ~= "string" or cmd == "" then
    cmd = "NIX"
  end
  noctalia.runInTerminal(cmd)
end

local function applyRequest(req)
  if type(req) ~= "table" or req.nonce == lastRequestNonce then
    return
  end
  lastRequestNonce = req.nonce
  if type(req.tab) == "string" then
    tab = req.tab
    plan = nil
  end
  if type(req.goal) == "string" then
    openPlan(req.goal)
  end
end

noctalia.state.watch("status", function(value)
  status = value
  local last = doc() and doc().last_run
  local id = type(last) == "table" and last.id or nil
  if id ~= lastRunSeen then
    lastRunSeen = id
    if isOpen and tab == "storage" then
      loadStats()
    elseif isOpen and tab == "history" then
      loadRuns()
    end
  end
  render()
end)

noctalia.state.watch("run", function(value)
  run = value
  render()
end)

noctalia.state.watch("panel_request", function(req)
  if isOpen then
    applyRequest(req)
    if tab == "storage" then loadStats() end
    render()
  end
end)

function onOpen(_context)
  isOpen = true
  copied = nil
  copyError = nil
  closeButton = noctalia.getSetting("shell.show_close_buttons") ~= false
  status = noctalia.state.get("status")
  run = noctalia.state.get("run")
  applyRequest(noctalia.state.get("panel_request"))
  if tab == "storage" then
    loadStats()
  elseif tab == "history" then
    loadRuns()
  end
  noctalia.state.set("command", { action = "refresh", nonce = noctalia.nowMs() })
  render()
end

-- `noctalia msg plugin zerocode0c/nixctl:panel all <event> [payload]`
--   tab <status|run|storage|history>   switch tab
--   plan <goal>                         open the plan preview for a goal
--   confirm                             press Start on the open plan (same checks)
-- Handy for keybindings and for testing the panel without a pointer.
function onIpc(event, payload)
  if event == "tab" and table.find(TABS, payload) then
    tab = payload
    plan = nil
    if tab == "storage" then
      loadStats()
    elseif tab == "history" then
      loadRuns()
    end
  elseif event == "plan" and type(payload) == "string" and payload ~= "" then
    openPlan(payload)
  elseif event == "confirm" then
    startRun()
  end
  render()
end

function onClose()
  isOpen = false
end
