--!nonstrict
-- Formatting and presentation helpers shared by every entry.

local M = {}

-- ISO-8601 UTC ("2026-12-15T21:30:00Z") → unix seconds, or nil.
function M.parseIso(iso)
  if type(iso) ~= "string" then
    return nil
  end
  local y, mo, d, h, mi, s = string.match(iso, "^(%d+)-(%d+)-(%d+)T(%d+):(%d+):(%d+)")
  if not y then
    return nil
  end
  y, mo, d = tonumber(y), tonumber(mo), tonumber(d)
  -- days_from_civil (Howard Hinnant), independent of the local time zone.
  if mo <= 2 then
    y = y - 1
  end
  local era = math.floor(y / 400)
  local yoe = y - era * 400
  local mp = (mo + 9) % 12
  local doy = math.floor((153 * mp + 2) / 5) + d - 1
  local doe = yoe * 365 + math.floor(yoe / 4) - math.floor(yoe / 100) + doy
  local days = era * 146097 + doe - 719468
  return days * 86400 + tonumber(h) * 3600 + tonumber(mi) * 60 + tonumber(s)
end

function M.ago(iso)
  local t = M.parseIso(iso)
  if not t then
    return "—"
  end
  local diff = os.time() - t
  if diff < 60 then
    return noctalia.tr("time.now")
  elseif diff < 3600 then
    return noctalia.trp("time.minutes", math.floor(diff / 60))
  elseif diff < 86400 then
    return noctalia.trp("time.hours", math.floor(diff / 3600))
  end
  return noctalia.trp("time.days", math.floor(diff / 86400))
end

function M.when(iso)
  local t = M.parseIso(iso)
  if not t then
    return "—"
  end
  return noctalia.formatTime("%d %b %H:%M", t)
end

function M.bytes(n)
  if type(n) ~= "number" then
    return "—"
  end
  local units = { "B", "KiB", "MiB", "GiB", "TiB" }
  local i = 1
  while n >= 1024 and i < #units do
    n = n / 1024
    i = i + 1
  end
  if i == 1 then
    return string.format("%d %s", n, units[i])
  end
  return string.format(n >= 100 and "%.0f %s" or "%.1f %s", n, units[i])
end

function M.duration(s)
  if type(s) ~= "number" then
    return "—"
  end
  s = math.floor(s)
  if s < 60 then
    return `{s} s`
  elseif s < 3600 then
    return string.format("%dm %02ds", math.floor(s / 60), s % 60)
  end
  return string.format("%dh %02dm", math.floor(s / 3600), math.floor(s % 3600 / 60))
end

M.LEVEL_COLOR = {
  ok = "on_surface",
  info = "primary",
  warn = "tertiary",
  error = "error",
  unknown = "on_surface_variant",
}

M.LEVEL_GLYPH = {
  ok = "circle-check",
  info = "info-circle",
  warn = "alert-triangle",
  error = "alert-circle",
  unknown = "help-circle",
}

M.STEP_GLYPH = {
  pending = "circle",
  running = "loader-2",
  ok = "circle-check",
  failed = "circle-x",
  skipped = "circle-dot",
}

M.STEP_COLOR = {
  pending = "on_surface_variant",
  running = "primary",
  ok = "primary",
  failed = "error",
  skipped = "on_surface_variant",
}

function M.levelColor(level)
  return M.LEVEL_COLOR[level or "unknown"] or M.LEVEL_COLOR.unknown
end

function M.levelGlyph(level)
  return M.LEVEL_GLYPH[level or "unknown"] or M.LEVEL_GLYPH.unknown
end

-- Scale numbers into 0..1 for ui.graph, with a margin so a flat series is visible.
function M.normalize(values)
  local lo, hi = math.huge, -math.huge
  for _, v in ipairs(values) do
    lo = math.min(lo, v)
    hi = math.max(hi, v)
  end
  local out = {}
  if #values == 0 then
    return out
  end
  local span = hi - lo
  for _, v in ipairs(values) do
    if span <= 0 then
      table.insert(out, 0.5)
    else
      table.insert(out, 0.1 + 0.8 * (v - lo) / span)
    end
  end
  return out
end

-- How much a goal can change, for ordering and colouring the actions (see the panel).
--   low     only your user, or only the repository (nothing is applied)
--   medium  builds and activates the system, or brings big changes to the next apply
--   high    reaches the other machines (push) or switches the system at once (rollback)
M.GOAL_RISK = {
  ["apply-home"] = "low",
  receive = "low",
  apply = "medium",
  update = "medium",
  ["flake-update"] = "medium",
  ["lock-reset"] = "medium",
  ["lock-hold"] = "low",
  ["lock-release"] = "medium",
  commit = "low",
  sync = "high",
  publish = "high",
  rollback = "high",
  gc = "high",
  optimise = "low",
  clean = "high",
}
M.RISK_COLOR = { low = "primary", medium = "tertiary", high = "error" }
M.RISK_GLYPH = { low = "shield-check", medium = "alert-triangle", high = "alert-octagon" }

function M.goalLabel(goal)
  if type(goal) ~= "string" then
    return "—"
  end
  return noctalia.tr("goal." .. goal)
end

-- A status as the entries share it: { doc = <status document>|nil, error = {code,message}|nil }.
function M.summary(status)
  if type(status) ~= "table" then
    return { level = "unknown", message = noctalia.tr("panel.loading"), badge = nil, code = "loading" }
  end
  if status.error then
    return { level = "error", message = status.error.message, badge = nil, code = status.error.code }
  end
  local s = status.doc and status.doc.summary
  if type(s) ~= "table" then
    return { level = "unknown", message = noctalia.tr("level.unknown"), badge = nil, code = "unknown" }
  end
  return s
end

return M
