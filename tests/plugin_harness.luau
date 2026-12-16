--!nonstrict
-- Runs a nixctl plugin entry outside Noctalia with stubbed host APIs.
-- tests/test_plugin_render.py builds a bundle: this harness, a RESPONSES table of
-- canned `nixctl` outputs (from tools/fake-nixctl), the entry with its require()s
-- inlined, and a SCRIPT of steps. Every ui.* tree passed to render() is checked
-- against the control prop lists, and printed as one JSON line prefixed "TREE ".

local unpack = table.unpack

local function encode(v, seen)
  local t = type(v)
  if t == "nil" then
    return "null"
  elseif t == "boolean" or t == "number" then
    return tostring(v)
  elseif t == "string" then
    return '"' .. string.gsub(v, '[%c"\\]', function(c)
      return string.format("\\u%04x", string.byte(c))
    end) .. '"'
  elseif t == "function" then
    return '"<fn>"'
  elseif t == "table" then
    if #v > 0 or next(v) == nil then
      local out = {}
      for _, x in ipairs(v) do
        table.insert(out, encode(x))
      end
      return "[" .. table.concat(out, ",") .. "]"
    end
    local out = {}
    for k, x in pairs(v) do
      table.insert(out, encode(tostring(k)) .. ":" .. encode(x))
    end
    table.sort(out)
    return "{" .. table.concat(out, ",") .. "}"
  end
  return '"?"'
end

-- Minimal JSON decoder (enough for fixtures).
local function decode(s)
  local i = 1
  local function ws()
    i = string.find(s, "[^ \t\r\n]", i) or (#s + 1)
  end
  local value
  local function str()
    i += 1
    local out = {}
    while true do
      local c = string.sub(s, i, i)
      if c == '"' then
        i += 1
        return table.concat(out)
      elseif c == "\\" then
        local n = string.sub(s, i + 1, i + 1)
        if n == "u" then
          local code = tonumber(string.sub(s, i + 2, i + 5), 16)
          table.insert(out, utf8.char(code))
          i += 6
        else
          local map = { n = "\n", t = "\t", r = "\r", b = "\b", f = "\f" }
          table.insert(out, map[n] or n)
          i += 2
        end
      elseif c == "" then
        error("unterminated string")
      else
        table.insert(out, c)
        i += 1
      end
    end
  end
  function value()
    ws()
    local c = string.sub(s, i, i)
    if c == "{" then
      i += 1
      local obj = {}
      ws()
      if string.sub(s, i, i) == "}" then
        i += 1
        return obj
      end
      while true do
        ws()
        local k = str()
        ws()
        i += 1 -- :
        obj[k] = value()
        ws()
        local d = string.sub(s, i, i)
        i += 1
        if d == "}" then
          return obj
        end
      end
    elseif c == "[" then
      i += 1
      local arr = {}
      ws()
      if string.sub(s, i, i) == "]" then
        i += 1
        return arr
      end
      while true do
        table.insert(arr, value())
        ws()
        local d = string.sub(s, i, i)
        i += 1
        if d == "]" then
          return arr
        end
      end
    elseif c == '"' then
      return str()
    elseif string.sub(s, i, i + 3) == "true" then
      i += 4
      return true
    elseif string.sub(s, i, i + 4) == "false" then
      i += 5
      return false
    elseif string.sub(s, i, i + 3) == "null" then
      i += 4
      return nil
    else
      local num = string.match(s, "^-?%d+%.?%d*[eE]?[-+]?%d*", i)
      if not num or num == "" then
        error("bad json at " .. i .. ": " .. string.sub(s, i, i + 20))
      end
      i += #num
      return tonumber(num)
    end
  end
  local ok, res = pcall(value)
  if ok then
    return res
  end
  return nil, res
end

-- ── host stubs ───────────────────────────────────────────────────────────────

local stateStore, watchers = {}, {}
CALLS = {}
NOTIFICATIONS = {}
OBS = { renders = 0, tree = nil, shortcutLabel = nil, shortcutActive = nil, tooltip = nil }

local function copy(v)
  if type(v) ~= "table" then
    return v
  end
  local out = {}
  for k, x in pairs(v) do
    out[k] = copy(x)
  end
  return out
end

local TRANSLATIONS = {}

noctalia = {
  log = function(msg)
    print("LOG " .. tostring(msg))
  end,
  getConfig = function(key)
    return CONFIG[key]
  end,
  getSetting = function(path)
    return SETTINGS[path]
  end,
  tr = function(key, subst)
    local text = TRANSLATIONS[key] or key
    if subst then
      text = string.gsub(text, "{(%w+)}", function(n)
        return subst[n] ~= nil and tostring(subst[n]) or "{" .. n .. "}"
      end)
    end
    return text
  end,
  trp = function(key, count, subst)
    local s = copy(subst or {})
    s.count = count
    local k = (count == 1 and TRANSLATIONS[key .. ".one"]) and (key .. ".one") or (key .. ".other")
    return noctalia.tr(TRANSLATIONS[k] and k or key, s)
  end,
  json = {
    decode = decode,
    encode = function(v)
      return encode(v)
    end,
  },
  string = {
    trim = function(s)
      return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
    end,
  },
  expandPath = function(p)
    return (string.gsub(p, "^~", "/home/test"))
  end,
  runAsync = function(argv, cb, timeout)
    table.insert(CALLS, argv)
    if type(argv) ~= "table" then
      error("runAsync called with a string command: " .. tostring(argv))
    end
    local key = table.concat(argv, " ", 2)
    local r = RESPONSES[key]
    if r == nil then
      for pattern, resp in pairs(RESPONSES) do
        if string.find(key, pattern, 1, true) == 1 then
          r = resp
        end
      end
    end
    if cb then
      table.insert(PENDING, function()
        cb(r or { exitCode = 2, stdout = "", stderr = "no canned response for: " .. key, timedOut = false })
      end)
    end
    return true
  end,
  runStream = function(cmd, onLine)
    table.insert(CALLS, { "STREAM", cmd })
    for _, line in ipairs(STREAM_LINES) do
      table.insert(PENDING, function()
        onLine(line)
      end)
    end
    return true
  end,
  copyToClipboard = function(text, mime)
    if type(text) ~= "string" or text == "" or type(mime) ~= "string" then
      return false
    end
    table.insert(CLIPBOARD, { text = text, mime = mime })
    return true
  end,
  runInTerminal = function(cmd)
    table.insert(CALLS, { "TERMINAL", cmd })
    return true
  end,
  notify = function(title, body, opts)
    table.insert(NOTIFICATIONS, { title = title, body = body, opts = opts })
  end,
  notifyError = function(title, body, opts)
    table.insert(NOTIFICATIONS, { title = title, body = body, opts = opts, error = true })
  end,
  togglePanel = function(id)
    table.insert(CALLS, { "TOGGLE", id })
  end,
  nowMs = function()
    return os.clock() * 1000 + 1e6
  end,
  formatTime = function(fmt, t)
    return os.date("!%d %b %H:%M", t)
  end,
  setUpdateInterval = function(ms) end,
  pluginDataDir = function()
    return nil, "no data dir in tests"
  end,
  fileExists = function()
    return false
  end,
  readFile = function()
    return nil, "none"
  end,
  writeFile = function()
    return true
  end,
  state = {
    get = function(k)
      return copy(stateStore[k])
    end,
    set = function(k, v)
      stateStore[k] = copy(v)
      for _, fn in ipairs(watchers[k] or {}) do
        table.insert(PENDING, function()
          fn(copy(v))
        end)
      end
    end,
    watch = function(k, fn)
      watchers[k] = watchers[k] or {}
      table.insert(watchers[k], fn)
    end,
  },
}

-- ui.* constructors build plain nodes and validate their props.
local CONTROLS = {
  column = "flex", row = "flex", scroll = "scroll", label = "label", glyph = "glyph",
  box = "box", separator = "separator", spacer = "spacer", progress = "progress",
  ring = "ring", button = "button", graph = "graph", toggle = "toggle", slider = "slider",
  select = "select", input = "input", image = "image", markdown = "markdown",
}
ui = {}
for name, kind in pairs(CONTROLS) do
  ui[name] = function(props, children)
    props = props or {}
    for k, _ in pairs(props) do
      if k ~= "key" and not KNOWN_PROPS[kind][k] and not KNOWN_PROPS.compositing[k] then
        error(string.format("ui.%s has no prop '%s'", name, k))
      end
    end
    if children ~= nil then
      for idx, c in pairs(children) do
        if type(idx) ~= "number" then
          error("ui." .. name .. " children must be an array")
        end
        if type(c) ~= "table" or c.__ui == nil then
          error(string.format("ui.%s child %s is not a ui node (%s)", name, tostring(idx), type(c)))
        end
      end
    end
    for _, k in ipairs({ "color", "fill", "track", "border" }) do
      local v = props[k]
      if type(v) == "string" and not string.match(v, "^#") then
        local role = string.match(v, "^([%w_]+)")
        if not PALETTE[role] then
          error(string.format("ui.%s: unknown color role '%s'", name, v))
        end
      end
    end
    if name == "glyph" and props.name and not GLYPHS[props.name] then
      error("unknown glyph '" .. tostring(props.name) .. "'")
    end
    if name == "button" and props.glyph and not GLYPHS[props.glyph] then
      error("unknown glyph '" .. tostring(props.glyph) .. "'")
    end
    return { __ui = name, props = props, children = children or {} }
  end
end

local function onRender(tree)
  if type(tree) ~= "table" or tree.__ui == nil then
    error("render() expects a ui node")
  end
  OBS.renders += 1
  OBS.tree = tree
end

panel = {
  render = onRender,
  close = function()
    table.insert(CALLS, { "CLOSE" })
  end,
  openContextMenu = function()
    return false
  end,
  setWantsSecondTicks = function() end,
  setNeedsFrameTick = function() end,
}
barWidget = {
  render = onRender,
  setTooltip = function(t)
    OBS.tooltip = t
  end,
  isVertical = function()
    return false
  end,
  setVisible = function() end,
}
shortcut = {
  setLabel = function(l)
    OBS.shortcutLabel = l
  end,
  setIcon = function() end,
  setActive = function(a)
    OBS.shortcutActive = a
  end,
  setEnabled = function() end,
}

function drain()
  local guard = 0
  while #PENDING > 0 do
    guard += 1
    if guard > 10000 then
      error("event loop did not settle")
    end
    local fn = table.remove(PENDING, 1)
    fn()
  end
end

-- Text of every label/button in the last tree, for assertions.
function texts(node, out)
  out = out or {}
  node = node or OBS.tree
  if node == nil then
    return out
  end
  if node.props.text then
    table.insert(out, tostring(node.props.text))
  end
  for _, c in ipairs(node.children) do
    texts(c, out)
  end
  return out
end

function hasText(needle)
  for _, t in ipairs(texts()) do
    if string.find(t, needle, 1, true) then
      return true
    end
  end
  return false
end

function expect(cond, msg)
  if not cond then
    error("EXPECT FAILED: " .. msg)
  end
end

function setTranslations(flat)
  TRANSLATIONS = flat
end

encodeJson = encode
decodeJson = decode
PENDING = {}
CLIPBOARD = {}
STREAM_LINES = STREAM_LINES or {}
