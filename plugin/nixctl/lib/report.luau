--!nonstrict
-- Copying a run or an error to the clipboard.
--
-- A run is copied by the engine itself: `nixctl report <id> --copy` builds the text
-- (header, steps, whole log) and hands it to wl-copy. The text must not go through
-- the plugin: decoding a build log in a callback blows Noctalia's per-call CPU budget
-- (25 ms, the entry gets disabled), and a command's output is capped at 1 MiB keeping
-- the start, so a long build would lose its end, where the error is.

local cli = require("./cli.luau")

local M = {}

function M.copy(text)
  if type(text) ~= "string" or text == "" then
    return false
  end
  return noctalia.copyToClipboard(text, "text/plain") == true
end

-- Copy the report of run `id`; cb(ok, err) once it is on the clipboard (or not).
function M.copyRun(id, cb)
  cli.json({ "report", id, "--copy", "--json" }, function(doc, err)
    cb(doc ~= nil and doc.copied == true, err)
  end, 20000)
end

-- Text of an engine error card: message, code and the full output behind it.
function M.errorText(err)
  local head = tostring(err.message or noctalia.tr("error.failed"))
  if err.code then
    head = `{head} ({err.code})`
  end
  local body = (type(err.raw) == "string" and err.raw ~= "" and err.raw) or err.detail
  if type(body) == "string" and body ~= "" then
    return head .. "\n\n" .. body
  end
  return head
end

return M
