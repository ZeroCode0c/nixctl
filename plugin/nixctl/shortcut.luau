--!nonstrict
-- nixctl control-center tile: mirrors the summary published by the service.
-- Active (highlighted) whenever the machine needs attention or a run is going on.

local fmt = require("./lib/format.luau")

local function apply(status)
  local summary = fmt.summary(status)
  local level = summary.level or "unknown"
  if level == "ok" then
    shortcut.setLabel(noctalia.tr("shortcut.label"))
  elseif type(summary.badge) == "number" and summary.badge > 0 then
    shortcut.setLabel(noctalia.trp("status.behind", summary.badge))
  else
    -- nixctl names its levels (texts.levels); an older one: its summary says it.
    local doc = type(status) == "table" and status.doc or nil
    shortcut.setLabel(fmt.levelLabel(level, doc) or tostring(summary.message or level))
  end
  shortcut.setIcon("snowflake")
  shortcut.setActive(level ~= "ok")
  shortcut.setEnabled(true)
end

apply(noctalia.state.get("status"))
noctalia.state.watch("status", apply)

function onClick()
  noctalia.togglePanel("zerocode0c/nixctl:panel")
end

function onRightClick()
  noctalia.state.set("command", { action = "fetch", nonce = noctalia.nowMs() })
end
