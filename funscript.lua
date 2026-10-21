-- Starts the mpv-funscript bridge when a file with a matching .funscript
-- loads, and adds key bindings that adjust it. Files without a script leave
-- mpv untouched. Installed as scripts/funscript/main.lua, with the bridge
-- beside it. Keys and steps are set in script-opts/funscript.conf (see
-- funscript.conf in the repo).
local utils = require "mp.utils"
local unpack = table.unpack or unpack

local opts = {
  max_up = "Ctrl+UP",
  max_down = "Ctrl+DOWN",
  min_up = "Ctrl+RIGHT",
  min_down = "Ctrl+LEFT",
  offset_up = "Ctrl+]",
  offset_down = "Ctrl+[",
  mode = "Ctrl+m",
  invert = "Ctrl+i",
  -- » and « are what AltGr+] and AltGr+[ type on US international
  contrast_up = "Alt+] »",
  contrast_down = "Alt+[ «",
  intensity_step = 10,
  offset_step = 25,
  contrast_step = 0.1,
  contrast_window = 6,
}
require("mp.options").read_options(opts, "funscript")

local windows = package.config:sub(1, 1) == "\\"
local bridge = utils.join_path(mp.get_script_directory() or "", "mpv-funscript.py")
local started = false

local function funscript_for(path)
  if not path or path:find("://") then return nil end
  local full = utils.join_path(mp.get_property("working-directory"), path)
  local candidate = full:gsub("%.[^./\\]+$", "") .. ".funscript"
  if utils.file_info(candidate) then return candidate end
end

local function send(...)
  mp.commandv("script-message", "funscript", ...)
end

-- Option name, then the bridge command and its argument. Binding names (for
-- script-binding funscript/<name>) are the option names with dashes.
local bindings = {
  { "max_up", "max", opts.intensity_step },
  { "max_down", "max", -opts.intensity_step },
  { "min_up", "min", opts.intensity_step },
  { "min_down", "min", -opts.intensity_step },
  { "offset_up", "offset", opts.offset_step },
  { "offset_down", "offset", -opts.offset_step },
  { "mode", "mode" },
  { "invert", "invert" },
  { "contrast_up", "contrast", opts.contrast_step },
  { "contrast_down", "contrast", -opts.contrast_step },
}

local function start()
  local socket = mp.get_property("input-ipc-server")
  if socket == "" then
    local name = "mpv-funscript-" .. mp.get_property("pid")
    if windows then
      socket = "\\\\.\\pipe\\" .. name
    else
      socket = (os.getenv("XDG_RUNTIME_DIR") or "/tmp") .. "/" .. name .. ".sock"
    end
    mp.set_property("input-ipc-server", socket)
  end

  mp.command_native_async({
    name = "subprocess",
    -- uvw is uv without a console window
    args = { windows and "uvw" or "uv", "run", "--quiet", "--script", bridge, socket, tostring(opts.contrast_window) },
    playback_only = false,
    detach = true,
  }, function() end)

  for _, b in ipairs(bindings) do
    local option, args = b[1], { unpack(b, 2) }
    for i, arg in ipairs(args) do args[i] = tostring(arg) end
    local name = option:gsub("_", "-")
    local handler = function() send(unpack(args)) end
    -- Options can list several keys separated by spaces. The first takes the
    -- binding's name; an empty option leaves it usable only from input.conf.
    local keys = {}
    for key in opts[option]:gmatch("%S+") do keys[#keys + 1] = key end
    mp.add_key_binding(keys[1], name, handler, { repeatable = true })
    for i = 2, #keys do
      mp.add_key_binding(keys[i], name .. "-" .. i, handler, { repeatable = true })
    end
  end
  started = true
end

mp.register_event("file-loaded", function()
  if not started and funscript_for(mp.get_property("path")) then start() end
end)
