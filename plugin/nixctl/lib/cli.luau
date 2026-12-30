--!nonstrict
-- Talking to the nixctl engine. Every call uses the argv form of runAsync, so no value
-- (settings, run ids, decisions) ever goes through a shell. The one exception is
-- runStream, which only takes a command string: `shell()` quotes every word.

local M = {}

-- The configured program: a name on PATH or a path (~ expanded).
function M.command()
  local c = noctalia.getConfig("command")
  if type(c) ~= "string" or noctalia.string.trim(c) == "" then
    c = "nixctl"
  end
  c = noctalia.string.trim(c)
  if string.sub(c, 1, 1) == "~" then
    c = noctalia.expandPath(c)
  end
  return c
end

-- Noctalia's interface language, passed on so engine messages match the shell.
function M.lang()
  local ok, lang = pcall(noctalia.getSetting, "shell.lang")
  if ok and type(lang) == "string" and lang ~= "" then
    return lang
  end
  return nil
end

function M.argv(args)
  local argv = { M.command() }
  local lang = M.lang()
  if lang then
    table.insert(argv, "--lang")
    table.insert(argv, lang)
  end
  for _, a in ipairs(args) do
    table.insert(argv, tostring(a))
  end
  return argv
end

-- External viewers: the command a setting names (`storage_advanced_view` for the Storage
-- tab, `config_view` for the header's Configuration button), as a fresh argv copy to pass
-- to runAsync as is, or nil when unset or empty. Anything but a list of strings whose
-- first one names a program is ignored and logged once per setting (until it changes).
local warnedView = {}

local function viewerArgv(key, v)
  if v == nil or (type(v) == "table" and next(v) == nil) then
    warnedView[key] = nil
    return nil
  end
  local argv = nil
  if type(v) == "table" then
    -- A proper list: only keys 1..n (no holes, no names), every value a string.
    local count = 0
    argv = {}
    for k, w in pairs(v) do
      count += 1
      if type(k) ~= "number" or type(w) ~= "string" then
        argv = nil
        break
      end
    end
    if argv then
      for i = 1, #v do
        argv[i] = v[i]
      end
      if count ~= #v or noctalia.string.trim(argv[1] or "") == "" then
        argv = nil
      end
    end
  end
  if argv == nil then
    local shown = tostring(v)
    if type(v) == "table" then
      local ok, text = pcall(noctalia.json.encode, v)
      shown = ok and tostring(text) or "table"
    end
    if warnedView[key] ~= shown then
      warnedView[key] = shown
      noctalia.log(`nixctl: ignoring {key}, expected a list of strings (program first), got {type(v)}: {shown}`)
    end
    return nil
  end
  warnedView[key] = nil
  if string.sub(argv[1], 1, 1) == "~" then
    argv[1] = noctalia.expandPath(argv[1])
  end
  return argv
end

function M.advancedView()
  return viewerArgv("storage_advanced_view", noctalia.getConfig("storage_advanced_view"))
end

function M.configView()
  return viewerArgv("config_view", noctalia.getConfig("config_view"))
end

function M.networkView()
  return viewerArgv("network_view", noctalia.getConfig("network_view"))
end

-- POSIX single-quote quoting, for runStream's command string only.
function M.quote(word)
  return "'" .. string.gsub(tostring(word), "'", "'\\''") .. "'"
end

function M.shell(args)
  local words = {}
  for _, w in ipairs(M.argv(args)) do
    table.insert(words, M.quote(w))
  end
  return table.concat(words, " ")
end

local function tail(text, n)
  text = noctalia.string.trim(text or "")
  if #text > n then
    return "…" .. string.sub(text, -n)
  end
  return text
end

-- What is kept of a failed command for "Copy": its whole output, up to RAW_LIMIT.
local RAW_LIMIT = 20000

local function raw(result)
  local parts = {}
  local stderr = noctalia.string.trim(result.stderr or "")
  local stdout = noctalia.string.trim(result.stdout or "")
  if stdout ~= "" then
    table.insert(parts, stdout)
  end
  if stderr ~= "" then
    table.insert(parts, stderr)
  end
  return tail(table.concat(parts, "\n"), RAW_LIMIT)
end

-- Classify a finished process into (doc, err). err = { code, message, detail, raw }:
-- detail is a short tail for the card, raw the whole output for the clipboard.
function M.parse(result)
  if result == nil then
    return nil, { code = "failed", message = noctalia.tr("error.failed") }
  end
  local stdout = noctalia.string.trim(result.stdout or "")
  local stderr = result.stderr or ""
  if result.exitCode == 127 or (stdout == "" and string.find(stderr, "not found", 1, true)) then
    return nil, { code = "missing", message = noctalia.tr("error.missing"), detail = noctalia.tr("error.missing_body") }
  end
  if stdout == "" then
    local detail = tail(stderr, 400)
    if result.timedOut then
      detail = "timeout"
    end
    return nil, { code = "failed", message = noctalia.tr("error.failed"), detail = detail, raw = raw(result) }
  end
  -- One JSON document is expected; tolerate stray lines before it.
  local doc = noctalia.json.decode(stdout)
  if doc == nil then
    local last = string.match(stdout, "([^\n]+)$")
    doc = last and noctalia.json.decode(last) or nil
  end
  if type(doc) ~= "table" then
    return nil, { code = "invalid", message = noctalia.tr("error.invalid"), detail = tail(stdout, 200), raw = raw(result) }
  end
  if type(doc.error) == "table" then
    return nil, {
      code = tostring(doc.error.code or "failed"),
      message = tostring(doc.error.message or noctalia.tr("error.failed")),
      raw = raw(result),
    }
  end
  return doc, nil
end

-- Run `nixctl <args…>` and call cb(doc, err, exitCode) once.
function M.json(args, cb, timeoutMs)
  local launched = noctalia.runAsync(M.argv(args), function(result)
    local doc, err = M.parse(result)
    cb(doc, err, result and result.exitCode)
  end, timeoutMs or 30000)
  if not launched then
    cb(nil, { code = "missing", message = noctalia.tr("error.missing"), detail = noctalia.tr("error.missing_body") }, nil)
  end
  return launched
end

return M
