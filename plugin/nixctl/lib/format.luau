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

-- Colours are nixctl's suggestion (`style: {tone, color}` on actions, choices, warnings,
-- levels and steps, SPEC §5.1). The panel uses `style.color` unless this table overrides
-- the tone: a theme role ("error", "primary/0.8") or a hex colour per tone, e.g.
--   M.TONE_OVERRIDE = { danger = "error", ok = "primary" }
-- Empty by default, so what nixctl suggests (and its config.toml [ui.colors]) is what shows.
M.TONE_OVERRIDE = {}

-- Only for documents without styles (an older nixctl) or a missing tone.
local FALLBACK = "on_surface_variant"

function M.styleColor(style, fallback)
  if type(style) ~= "table" then
    return fallback or FALLBACK
  end
  local override = type(style.tone) == "string" and M.TONE_OVERRIDE[style.tone] or nil
  if type(override) == "string" and override ~= "" then
    return override
  end
  if type(style.color) == "string" and string.match(style.color, "^#%x%x%x%x%x%x$") then
    return style.color
  end
  return fallback or FALLBACK
end

-- The engine's names and styles for its codes (status.texts), or {} with an older nixctl.
function M.texts(doc)
  return type(doc) == "table" and type(doc.texts) == "table" and doc.texts or {}
end

-- Glyphs are the panel's own: one per level, step state and danger.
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

M.DANGER_GLYPH = { none = "shield-check", low = "alert-triangle", high = "alert-octagon" }

local function entry(doc, group, code)
  local t = M.texts(doc)[group]
  return type(t) == "table" and type(code) == "string" and t[code] or nil
end

function M.levelColor(level, doc)
  local e = entry(doc, "levels", level or "unknown")
  return M.styleColor(e and e.style)
end

function M.levelGlyph(level)
  return M.LEVEL_GLYPH[level or "unknown"] or M.LEVEL_GLYPH.unknown
end

function M.stepColor(state, doc)
  local e = entry(doc, "step_states", state or "pending")
  return M.styleColor(e and e.style)
end

-- A level's name: the engine's (texts.levels), else the plugin's own word for "unknown".
function M.levelLabel(level, doc)
  local e = entry(doc, "levels", level or "unknown")
  return e and type(e.label) == "string" and e.label or nil
end

function M.dangerLabel(danger, doc)
  local e = entry(doc, "dangers", danger)
  return e and e.label or tostring(danger or "")
end

function M.resolutionLabel(id, doc)
  return entry(doc, "resolutions", id) or tostring(id)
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

-- The actions nixctl offers (status.actions, SPEC §5.1), or nil with an older nixctl.
function M.actions(doc)
  if type(doc) == "table" and type(doc.actions) == "table" then
    return doc.actions
  end
  return nil
end

function M.action(doc, goal)
  for _, a in ipairs(M.actions(doc) or {}) do
    if type(a) == "table" and a.id == goal then
      return a
    end
  end
  return nil
end

-- A goal's name is nixctl's (its action label); the id when nixctl does not say.
function M.goalLabel(goal, doc)
  if type(goal) ~= "string" then
    return "—"
  end
  local a = M.action(doc, goal)
  return a and type(a.label) == "string" and a.label or goal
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
    return { level = "unknown", message = M.levelLabel("unknown", status.doc) or noctalia.tr("level.unknown"), badge = nil, code = "unknown" }
  end
  return s
end

return M
