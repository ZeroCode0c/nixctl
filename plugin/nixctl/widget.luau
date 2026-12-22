--!nonstrict
-- nixctl bar widget: a snowflake coloured by the summary level, the number of commits
-- to receive, and a spinning glyph while a run is active. Thin client of the service.
--   left click   toggle the panel
--   right click  open the terminal menu (setting `terminal_command`, default NIX)

local fmt = require("./lib/format.luau")

local status = noctalia.state.get("status")
local run = noctalia.state.get("run")
local angle = 0

local function running()
  if type(run) == "table" and run.id and not run.ended then
    return true
  end
  local doc = type(status) == "table" and status.doc
  return type(doc) == "table" and type(doc.run) == "table" and doc.run.state == "running"
end

local function tooltipRows(summary)
  local rows = { { noctalia.tr("panel.title"), summary.message or "" } }
  local doc = type(status) == "table" and status.doc
  if type(doc) == "table" then
    local m = doc.machine or {}
    table.insert(rows, { noctalia.tr("status.profile"), tostring(m.host or noctalia.tr("status.no_profile")) })
  end
  if running() and type(run) == "table" then
    local step = run.current and run.current or "…"
    table.insert(rows, { fmt.goalLabel(run.goal, doc), tostring(step) })
  elseif type(status) == "table" and status.error and status.error.detail then
    table.insert(rows, { "", status.error.detail })
  end
  return rows
end

local function render()
  local summary = fmt.summary(status)
  local busy = running()
  local doc = type(status) == "table" and status.doc or nil
  -- nixctl's suggested colours (texts.levels / texts.step_states), unless fmt.TONE_OVERRIDE says otherwise.
  local color = busy and fmt.stepColor("running", doc) or fmt.levelColor(summary.level, doc)
  local children = {
    ui.glyph({
      name = busy and "loader-2" or "snowflake",
      color = color,
      rotation = busy and angle or 0,
    }),
  }
  local badge = summary.badge
  if type(badge) == "number" and badge > 0 then
    table.insert(children, ui.label({ text = tostring(badge), color = color, fontWeight = "bold" }))
  end
  local container = barWidget.isVertical() and ui.column or ui.row
  barWidget.render(container({ gap = 4, align = "center" }, children))
  barWidget.setTooltip(tooltipRows(summary))
  noctalia.setUpdateInterval(busy and 80 or 1000)
end

noctalia.state.watch("status", function(value)
  status = value
  render()
end)

noctalia.state.watch("run", function(value)
  run = value
  render()
end)

function update()
  if running() then
    angle = (angle + 24) % 360
  end
  render()
end

function onClick()
  noctalia.togglePanel("zerocode0c/nixctl:panel")
end

function onRightClick()
  local cmd = noctalia.getConfig("terminal_command")
  if type(cmd) ~= "string" or cmd == "" then
    cmd = "NIX"
  end
  noctalia.runInTerminal(cmd)
end

render()
