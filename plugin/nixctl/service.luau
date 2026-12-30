--!nonstrict
-- nixctl service: the only entry that polls the engine and follows runs.
--
-- Publishes (noctalia.state):
--   "status"  { doc = <status document>|nil, error = {code,message,detail}|nil, at = ms }
--   "run"     the run being followed or the last one followed:
--             { id, goal, host, steps = {{id,label,kind,privileged,state,message}},
--               log = {{step,stream,line}}, progress = {step,done,total}|nil,
--               ended, ok, code, message, rollback_available }
-- Listens:
--   "command" { action = "refresh" | "fetch" | "watch", id = <run id>, nonce = ms }
--
-- Notifications: once per new set of incoming commits, and when a followed run ends.

local cli = require("./lib/cli.luau")
local fmt = require("./lib/format.luau")
local report = require("./lib/report.luau")

local LOG_LIMIT = 400

local lastPoll = -math.huge
local lastFetch = -math.huge
local polling = false
local pendingPoll = nil -- "fetch" | "local": a poll requested while one was running
local watching = nil -- id of the run being streamed
local run = nil
local runDirty = false
local notified = { remote = nil, run = nil }

-- ── persistence (what was already notified survives restarts) ────────────────

local function dataFile()
  local dir = noctalia.pluginDataDir()
  return dir and (dir .. "/notified.json") or nil
end

do
  local path = dataFile()
  if path and noctalia.fileExists(path) then
    local raw = noctalia.readFile(path)
    local data = raw and noctalia.json.decode(raw)
    if type(data) == "table" then
      notified.remote = data.remote
      notified.run = data.run
    end
  end
end

local function saveNotified()
  local path = dataFile()
  if path then
    noctalia.writeFile(path, noctalia.json.encode(notified))
  end
end

-- ── notifications ─────────────────────────────────────────────────────────────

local function notifyRemote(doc)
  if noctalia.getConfig("notify_remote") == false then
    return
  end
  local remote = doc.repo and doc.repo.remote
  if type(remote) ~= "table" or remote.state ~= "ok" or (remote.behind or 0) <= 0 then
    return
  end
  local incoming = remote.incoming or {}
  local shas, latest = {}, nil
  for _, c in ipairs(incoming) do
    table.insert(shas, tostring(c.sha))
    if latest == nil or tostring(c.date or "") > tostring(latest.date or "") then
      latest = c
    end
  end
  table.sort(shas)
  local key = (#shas > 0) and table.concat(shas, ",") or ("behind:" .. tostring(remote.behind))
  if key == notified.remote then
    return
  end
  notified.remote = key
  saveNotified()
  noctalia.notify(
    noctalia.tr("notify.remote_title"),
    noctalia.trp("notify.remote_body", remote.behind, { subject = latest and latest.subject or "" }),
    {
      actions = {
        { id = "update", label = noctalia.tr("notify.update_now") },
        { id = "show", label = noctalia.tr("notify.show") },
      },
      onAction = "onNotifyAction",
      context = "remote",
    }
  )
end

local function notifyRunEnd()
  if run == nil or not run.ended or notified.run == run.id then
    return
  end
  notified.run = run.id
  saveNotified()
  if noctalia.getConfig("notify_runs") == false then
    return
  end
  local st = noctalia.state.get("status")
  local goal = fmt.goalLabel(run.goal, type(st) == "table" and st.doc or nil)
  local opts = {
    actions = { { id = "show", label = noctalia.tr("notify.show") } },
    onAction = "onNotifyAction",
    context = "run",
  }
  if run.ok then
    noctalia.notify(noctalia.tr("notify.run_ok", { goal = goal }), run.message or "", opts)
  elseif run.code == "cancelled" then
    noctalia.notify(noctalia.tr("notify.run_cancelled", { goal = goal }), run.message or "", opts)
  else
    -- A failure is what you want to paste somewhere: offer the full log right in the toast.
    table.insert(opts.actions, 1, { id = "copy", label = noctalia.tr("copy.log") })
    noctalia.notifyError(noctalia.tr("notify.run_failed", { goal = goal }), run.message or "", opts)
  end
end

function onNotifyAction(id, context)
  if id == "copy" and run and run.id then
    report.copyRun(run.id, function(ok, err)
      if not ok then
        noctalia.notifyError(noctalia.tr("copy.failed"), err and report.errorText(err) or "")
      end
    end)
  elseif id == "update" then
    -- Never start a run from a toast: open the panel on the plan, which asks first.
    noctalia.state.set("panel_request", { goal = "update", nonce = noctalia.nowMs() })
    noctalia.togglePanel("zerocode0c/nixctl:panel")
  elseif id == "show" or id == "default" then
    noctalia.state.set("panel_request", { tab = (context == "run") and "run" or "status", nonce = noctalia.nowMs() })
    noctalia.togglePanel("zerocode0c/nixctl:panel")
  end
end

-- ── following a run ──────────────────────────────────────────────────────────

local function findStep(id)
  for _, s in ipairs(run.steps) do
    if s.id == id then
      return s
    end
  end
  local s = { id = id, label = id, kind = id, state = "pending" }
  table.insert(run.steps, s)
  return s
end

local poll -- forward declaration

local function onEvent(line)
  local ev = noctalia.json.decode(line)
  if type(ev) ~= "table" or run == nil then
    return
  end
  local kind = ev.type
  if kind == "idle" then
    watching = nil
    return
  elseif kind == "start" then
    run.goal = ev.goal or run.goal
    run.host = ev.host or run.host
    local plan = ev.plan
    if type(plan) == "table" and type(plan.steps) == "table" then
      run.steps = {}
      for _, s in ipairs(plan.steps) do
        table.insert(run.steps, {
          id = s.id, label = s.label or s.id, kind = s.kind,
          privileged = s.privileged == true, state = "pending",
        })
      end
    end
  elseif kind == "step" then
    local s = findStep(ev.step)
    s.state = ev.state or s.state
    s.message = ev.message
    run.current = ev.step
  elseif kind == "log" then
    table.insert(run.log, { step = ev.step, stream = ev.stream, line = tostring(ev.line or "") })
    while #run.log > LOG_LIMIT do
      table.remove(run.log, 1)
    end
  elseif kind == "progress" then
    run.progress = { step = ev.step, done = ev.done, total = ev.total }
  elseif kind == "end" then
    run.ended = true
    run.ok = ev.ok == true
    run.code = ev.code
    run.message = ev.message
    run.rollback_available = ev.rollback_available == true
    run.progress = nil
    watching = nil
    runDirty = true
    noctalia.state.set("run", run)
    runDirty = false
    notifyRunEnd()
    poll(false)
    return
  end
  runDirty = true
end

local function startWatch(id, goal)
  if watching == id then
    return
  end
  watching = id
  run = {
    id = id, goal = goal, host = nil, steps = {}, log = {}, progress = nil,
    ended = false, ok = nil, code = nil, message = nil, rollback_available = false,
  }
  noctalia.state.set("run", run)
  local ok = noctalia.runStream(cli.shell({ "watch", id, "--compact" }), onEvent)
  if not ok then
    watching = nil
    run.ended = true
    run.ok = false
    run.code = "failed"
    run.message = noctalia.tr("error.missing")
    noctalia.state.set("run", run)
  end
  noctalia.setUpdateInterval(250)
end

-- ── polling ──────────────────────────────────────────────────────────────────

poll = function(fetch)
  if polling then
    pendingPoll = (fetch or pendingPoll == "fetch") and "fetch" or "local"
    return
  end
  polling = true
  local now = noctalia.nowMs()
  lastPoll = now
  if fetch then
    lastFetch = now
  end
  cli.json({ "status", "--json", fetch and "--fetch" or "--no-fetch" }, function(doc, err)
    polling = false
    noctalia.state.set("status", { doc = doc, error = err, at = noctalia.nowMs() })
    if doc then
      notifyRemote(doc)
      local active = doc.run
      if type(active) == "table" and active.id and active.state == "running" and watching ~= active.id then
        startWatch(active.id, active.goal)
      end
    end
    if pendingPoll then
      local again = pendingPoll == "fetch"
      pendingPoll = nil
      poll(again)
    end
  end, fetch and 60000 or 15000)
end

local function interval(value, default, scale)
  local v = tonumber(value)
  if v == nil then
    v = default
  end
  return v * scale
end

function update()
  if runDirty then
    runDirty = false
    noctalia.state.set("run", run)
  end
  if watching == nil then
    noctalia.setUpdateInterval(1000)
  end
  local now = noctalia.nowMs()
  local fetchEvery = interval(noctalia.getConfig("fetch_minutes"), 15, 60000)
  if fetchEvery > 0 and now - lastFetch >= fetchEvery then
    poll(true)
  elseif now - lastPoll >= interval(noctalia.getConfig("poll_seconds"), 60, 1000) then
    poll(false)
  end
end

noctalia.state.watch("command", function(cmd)
  if type(cmd) ~= "table" then
    return
  end
  if cmd.action == "refresh" then
    poll(false)
  elseif cmd.action == "fetch" then
    poll(true)
  elseif cmd.action == "watch" and type(cmd.id) == "string" then
    startWatch(cmd.id, cmd.goal)
    poll(false)
  end
end)

function onConfigChanged()
  -- The command or intervals may have changed: start over with a fresh local read.
  poll(false)
end

function onResume()
  -- After sleep the remote may have moved and a run may have ended.
  poll(true)
end

-- First read right away; GitHub is checked on the first tick (fetch interval).
noctalia.setUpdateInterval(1000)
poll(false)
