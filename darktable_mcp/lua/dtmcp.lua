-- dtmcp.lua -- helper functions for darktable-mcp.
-- Injected into a live darktable session over DBus Remote.Lua by the Python bridge.
-- Every function returns a JSON string (the bridge decodes it). No external deps.

local dt = require "darktable"

dtmcp = dtmcp or {}
dtmcp._current = dtmcp._current or nil  -- last image opened in the darkroom by us

-- Size argument for reading a control without acting on it. Any real number, 0 included, makes
-- darktable PERFORM the control's default effect, which for sliders and dropdowns is "popup": the
-- control's popup then opens on the user's screen after every read. NaN means "read only".
local READ = 0 / 0

-- ---- minimal JSON encoder ------------------------------------------------

local function esc(s)
  return (s:gsub('[%z\1-\31\\"]', function(c)
    local map = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n',
                  ['\r'] = '\\r', ['\t'] = '\\t' }
    return map[c] or string.format('\\u%04x', c:byte())
  end))
end

local function encode(v)
  local t = type(v)
  if v == nil then return "null"
  elseif t == "boolean" then return tostring(v)
  elseif t == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return "null" end  -- NaN/inf -> null
    if math.type(v) == "integer" then return string.format("%d", v) end    -- ids, sizes: exact
    return string.format("%.12g", v)
  elseif t == "string" then return '"' .. esc(v) .. '"'
  elseif t == "table" then
    local n = 0
    for _ in pairs(v) do n = n + 1 end
    if n == 0 and getmetatable(v) == dtmcp._OBJECT then return "{}" end
    if n == #v then                          -- array
      local parts = {}
      for i = 1, #v do parts[i] = encode(v[i]) end
      return "[" .. table.concat(parts, ",") .. "]"
    end
    local parts = {}                         -- object
    for k, val in pairs(v) do
      parts[#parts + 1] = '"' .. esc(tostring(k)) .. '":' .. encode(val)
    end
    return "{" .. table.concat(parts, ",") .. "}"
  end
  return "null"
end

dtmcp._encode = encode

-- An empty Lua table is ambiguous; wrap with dtmcp._object() to encode it as {} rather than [].
dtmcp._OBJECT = dtmcp._OBJECT or {}
function dtmcp._object(t) return setmetatable(t or {}, dtmcp._OBJECT) end

-- ---- darktable events (diagnostics) --------------------------------------
-- darktable raises events when a view switch completes, an image finishes loading in the
-- darkroom, its history is written and the preview pixelpipe finishes. dtmcp.events() counts
-- them, starting at its first call (registering is skipped until then so a normal session pays
-- nothing). The waits in this file deliberately do NOT use them: measured live on darktable 5.6.0
-- (get_preview, add_mask, retouch sequences), waiting for these events was no faster than the fixed
-- sleeps (on a raw it was slower) and no more reliable. The counters are for diagnosing a stuck
-- pipeline: call twice and see which ones move.
-- The counters live in a persistent global, so a reload of this file keeps them, and registering is
-- idempotent: darktable raises an error when an id is registered twice, so a previous
-- registration is destroyed first and a reload with the same EVENTS_VERSION does nothing.

darktable_mcp_events = darktable_mcp_events or { n = {}, retries = 0, seq = 0, last = {} }

local EVENTS_VERSION = 1  -- bump when the callbacks below change: re-registers on the next call
local WATCHED_EVENTS = {
  pipe = "pixelpipe-processing-complete",       -- the preview pixelpipe finished a run
  loaded = "darkroom-image-loaded",             -- (clean=true) an image is fully loaded in the darkroom
  history = "darkroom-image-history-changed",   -- leaving the darkroom wrote the history
  view = "view-changed",                        -- a view switch completed (new view fully entered)
}

local function event_handler(kind)
  return function(_, clean)
    local E = darktable_mcp_events
    -- darktable re-raises "loaded" with clean=false every few ms while the pipes are busy
    if kind == "loaded" and not clean then E.retries = E.retries + 1; return end
    E.n[kind] = (E.n[kind] or 0) + 1
    E.seq = E.seq + 1
    E.last[kind] = E.seq
  end
end

function dtmcp._register_events()
  local E = darktable_mcp_events
  if E.version == EVENTS_VERSION and E.live then return true end
  E.live = false
  local failed
  for kind, name in pairs(WATCHED_EVENTS) do
    local id = "dtmcp_" .. kind
    pcall(dt.destroy_event, id, name)
    local ok, err = pcall(dt.register_event, id, name, event_handler(kind))
    if not ok then failed = name .. ": " .. tostring(err) end
  end
  E.version, E.live, E.error = EVENTS_VERSION, failed == nil, failed
  return E.live
end

-- Event counters since the first call: counts per kind (pipe, loaded, history, view), the number of
-- times darktable retried loading an image because its pipes were busy, and a sequence number per
-- kind giving the order in which the kinds last fired. Callbacks only run while a Lua call is
-- yielding, so counters can lag a few ms behind what darktable has done.
function dtmcp.events()
  pcall(dtmcp._register_events)
  local E = darktable_mcp_events
  return encode(dtmcp._object({
    live = E.live, error = E.error, version = E.version, counts = dtmcp._object(E.n),
    load_retries = E.retries, last = dtmcp._object(E.last),
  }))
end

-- Wait until the darkroom is active and its pixelpipe is ready (a slider reads a real number,
-- not nan). Breaks as soon as ready, so it adds negligible latency when already warm. This is the
-- guard against the async races: view switching and post-reset re-rendering both take a moment.
function dtmcp._wait_ready()
  local darkroom = dt.gui.views.darkroom
  for _ = 1, 80 do
    local ok = (dt.gui.current_view() == darkroom)
    local val = dt.gui.action("iop/exposure/exposure", 0, "value", "", READ)
    if ok and val == val then break end  -- val==val is false only for nan
    dt.control.sleep(50)
  end
  dt.control.sleep(80)
end

-- Which image the darkroom last finished loading (set by darktable's "darkroom-image-loaded" event).
dtmcp._shown = nil
if dt.register_event then
  dt.register_event("dtmcp-darkroom-shown", "darkroom-image-loaded", function(_, clean, image)
    if clean and image then dtmcp._shown = image.id end
  end)
end

-- After switching to the darkroom view with `img` selected, make sure `img` is what it shows. The
-- switch itself loads the selected image; loading it a second time with display_image() right
-- behind it crashed darktable 5.6.0 whenever the edit has extra module instances (the first load
-- focuses an instance that the second load frees: use after free in dt_iop_request_focus). So wait
-- for the load that is under way, and only fall back to display_image() if it never arrives.
function dtmcp._show_after_switch(img)
  for _ = 1, 300 do   -- up to 15 s: a slow raw load must not trigger the risky fallback below
    if dtmcp._shown == img.id then return end
    dt.control.sleep(50)
  end
  dt.gui.views.darkroom.display_image(img)
end

-- Safe dispatcher: the Python bridge calls dtmcp._call("name", ...). Any Lua error inside a
-- helper is caught and returned as a structured {"error": ...} JSON string, so the client always
-- gets something diagnosable instead of a raw DBus LuaError.
function dtmcp._call(name, ...)
  local fn = dtmcp[name]
  if type(fn) ~= "function" then
    return encode({ error = "unknown function: " .. tostring(name) })
  end
  local ok, res = pcall(fn, ...)
  if not ok then
    return encode({ error = tostring(res), where = tostring(name) })
  end
  return res
end

-- ---- control registry (validated live) ----------------------------------

local CONTROLS = {
  brightness      = "iop/exposure/exposure",
  exposure        = "iop/exposure/exposure",
  warmth          = "iop/temperature/temperature",
  temperature     = "iop/temperature/temperature",
  tint            = "iop/temperature/tint",
  contrast        = "iop/colorbalancergb/contrast",
  saturation      = "iop/colorbalancergb/global saturation",
  vibrance        = "iop/velvia/strength",
  global_vibrance = "iop/colorbalancergb/global vibrance",
  sigmoid_contrast = "iop/sigmoid/contrast",
  shadows         = "iop/shadhi/shadows",
  highlights      = "iop/shadhi/highlights",
  filmic_contrast = "iop/filmicrgb/contrast",
  whites          = "iop/filmicrgb/white relative exposure",
  blacks          = "iop/filmicrgb/black relative exposure",
  local_contrast  = "iop/bilat/detail",
  sharpen         = "iop/sharpen/amount",
  sharpen_radius  = "iop/sharpen/radius",
  dehaze          = "iop/hazeremoval/strength",
  vignette        = "iop/vignette/brightness",
  vignette_start  = "iop/vignette/fall-off start",
  vignette_falloff = "iop/vignette/fall-off radius",
  grain           = "iop/grain/strength",
  grain_size      = "iop/grain/coarseness",
  denoise_strength = "iop/denoiseprofile/strength",
  ca_strength     = "iop/cacorrectrgb/strength",
  highlight_clip  = "iop/highlights/clipping threshold",
  agx_contrast    = "iop/agx/curve/contrast",
  agx_slope       = "iop/agx/look/slope",
  agx_lift        = "iop/agx/look/lift",
  agx_brightness  = "iop/agx/look/brightness",
  agx_saturation  = "iop/agx/look/saturation",
  agx_white       = "iop/agx/white relative exposure",
  agx_black       = "iop/agx/black relative exposure",
  sigmoid_skew    = "iop/sigmoid/skew",
  sigmoid_white   = "iop/sigmoid/target white",
  sigmoid_black   = "iop/sigmoid/target black",
  chroma          = "iop/colorbalancergb/global chroma",
  brilliance      = "iop/colorbalancergb/global brilliance",
  hue_shift       = "iop/colorbalancergb/hue shift",
  saturation_shadows    = "iop/colorbalancergb/saturation/shadows",
  saturation_midtones   = "iop/colorbalancergb/saturation/mid-tones",
  saturation_highlights = "iop/colorbalancergb/saturation/highlights",
  brilliance_shadows    = "iop/colorbalancergb/brilliance/shadows",
  brilliance_midtones   = "iop/colorbalancergb/brilliance/mid-tones",
  brilliance_highlights = "iop/colorbalancergb/brilliance/highlights",
  -- tone equalizer: nine exposure bands (mask exposure -8 .. 0 EV), then its mask settings
  tone_blacks           = "iop/toneequal/simple/-8 EV",
  tone_deep_shadows     = "iop/toneequal/simple/-7 EV",
  tone_shadows          = "iop/toneequal/simple/-6 EV",
  tone_light_shadows    = "iop/toneequal/simple/-5 EV",
  tone_midtones         = "iop/toneequal/simple/-4 EV",
  tone_dark_highlights  = "iop/toneequal/simple/-3 EV",
  tone_highlights       = "iop/toneequal/simple/-2 EV",
  tone_whites           = "iop/toneequal/simple/-1 EV",
  tone_speculars        = "iop/toneequal/simple/+0 EV",
  tone_mask_exposure    = "iop/toneequal/mask exposure compensation",
  tone_mask_contrast    = "iop/toneequal/mask contrast compensation",
  tone_smoothing        = "iop/toneequal/smoothing diameter",
  tone_feathering       = "iop/toneequal/edges refinement@<feathering",
  -- color equalizer options (the per-hue sliders are driven by the color_equalizer tool)
  color_white_level     = "iop/colorequal/white level",
  color_hue_curve       = "iop/colorequal/hue curve",
  color_threshold       = "iop/colorequal/saturation threshold",
  color_contrast        = "iop/colorequal/contrast",
}

-- ---- internal helpers ----------------------------------------------------

local function current_image()
  if dtmcp._current then return dtmcp._current end
  local sel = dt.gui.selection()
  return sel and sel[1] or nil
end

-- Modules whose controls only exist for raw photos. Acting on their (never built) widgets with a
-- JPEG/PNG open crashed darktable in testing, so refuse before touching them.
local RAW_ONLY = { highlights = true, cacorrect = true, demosaic = true, hotpixels = true, rawdenoise = true }

local function needs_raw(path)
  local op = path:match("^iop/([^/]+)")
  if op and RAW_ONLY[op] then
    local img = current_image()
    if not (img and img.is_raw) then
      return "the " .. op .. " module only applies to raw photos; the open photo is not raw"
    end
  end
  return nil
end

-- Images to act on: the lighttable selection if `all_selected` and non-empty, else current image.
local function targets(all_selected)
  if all_selected then
    local s = dt.gui.selection()
    if s and #s > 0 then return s end
  end
  local img = current_image()
  return img and { img } or {}
end

local function nonempty(v)
  if type(v) == "string" and v ~= "" then return v end
  return nil
end

local function positive(v)  -- a usable EXIF number (0, nan and absent all mean "unknown")
  if type(v) == "number" and v == v and v > 0 then return v end
  return nil
end

-- "1/250s" for fast shutters, "2.5s" for slow ones; nil when unknown.
local function shutter_text(seconds)
  if not seconds then return nil end
  if seconds >= 0.5 then return (string.format("%.1f", seconds):gsub("%.0$", "")) .. "s" end
  return "1/" .. string.format("%d", math.floor(1 / seconds + 0.5)) .. "s"
end

-- Capture time as ISO "YYYY-MM-DDTHH:MM:SS" (nil when the file has none).
local function taken_iso(img)
  local s = img.exif_datetime_taken
  if type(s) ~= "string" then return nil end
  local y, mo, d, h, mi, sec = s:match("^(%d%d%d%d):(%d%d):(%d%d)[ T](%d%d):(%d%d):(%d%d)")
  if not y or tonumber(y) < 1900 then return nil end
  return y .. "-" .. mo .. "-" .. d .. "T" .. h .. ":" .. mi .. ":" .. sec
end

local function exif_info(img)
  local exposure = positive(img.exif_exposure)
  return dtmcp._object({
    maker = nonempty(img.exif_maker), model = nonempty(img.exif_model), lens = nonempty(img.exif_lens),
    iso = positive(img.exif_iso), aperture = positive(img.exif_aperture),
    exposure = exposure, shutter = shutter_text(exposure),
    focal_length = positive(img.exif_focal_length), datetime = taken_iso(img),
  })
end

local function image_info(img)
  if not img then return nil end
  return {
    filename = img.filename,
    path = img.path,
    rating = img.rating,
    id = img.id,
    version = img.duplicate_index,
    is_raw = img.is_raw,
    is_altered = img.is_altered,
    width = img.width,
    height = img.height,
    exif = exif_info(img),
  }
end

-- ---- public API ----------------------------------------------------------

function dtmcp.status()
  local c = dt.configuration
  return encode({
    version = c.version,
    api = c.api_version_string,
    os = c.running_os,
    images = #dt.database,
  })
end

function dtmcp.list_images(filter, limit)
  filter = filter and filter:lower() or nil
  limit = limit or 50
  local out = {}
  for i = 1, #dt.database do
    local img = dt.database[i]
    if (not filter) or img.filename:lower():find(filter, 1, true) then
      out[#out + 1] = { id = img.id, filename = img.filename, path = img.path, rating = img.rating }
      if #out >= limit then break end
    end
  end
  return encode({ count = #out, images = out })
end

-- Photos that match a lookup. `image_id` is exact; otherwise `query` is a filename substring,
-- narrowed by an optional `folder` substring. Exact filename matches are listed first.
local function brief(img)
  return { id = img.id, filename = img.filename, folder = img.path, version = img.duplicate_index }
end

local function slashes(s) return (s:gsub("\\", "/")):lower() end

local function find_matches(query, image_id, folder)
  if image_id then
    for i = 1, #dt.database do
      local img = dt.database[i]
      if img.id == image_id then return { img } end
    end
    return {}
  end
  query = (query or ""):lower()
  folder = (folder and folder ~= "") and slashes(folder) or nil
  local exact, partial = {}, {}
  for i = 1, #dt.database do
    local img = dt.database[i]
    local name = img.filename:lower()
    if name:find(query, 1, true) and ((not folder) or slashes(img.path):find(folder, 1, true)) then
      if name == query then exact[#exact + 1] = img else partial[#partial + 1] = img end
    end
  end
  for _, img in ipairs(partial) do exact[#exact + 1] = img end
  return exact
end

local MAX_CANDIDATES = 10

-- `brief` entries for matches[first..], capped so a huge match set stays readable.
local function candidates_from(matches, first)
  local out = {}
  for i = first, math.min(#matches, first + MAX_CANDIDATES - 1) do out[#out + 1] = brief(matches[i]) end
  return out
end

local function no_match_error(what, query, image_id, folder)
  if image_id then return "no " .. what .. " with id " .. tostring(image_id) end
  local msg = "no " .. what .. " matching '" .. (query or ""):lower() .. "'"
  if folder and folder ~= "" then msg = msg .. " in a folder matching '" .. folder .. "'" end
  return msg
end

function dtmcp.open_in_darkroom(query, image_id, folder)
  local matches = find_matches(query, image_id, folder)
  local img = matches[1]
  if not img then return encode({ error = no_match_error("image", query, image_id, folder) }) end
  local darkroom = dt.gui.views.darkroom
  -- Select first: on Linux (5.6.2) leaving lighttable for darkroom is silently refused
  -- unless an image is selected/acted-on, so the view stays "lighttable".
  dt.gui.selection({ img })
  if dt.gui.current_view() == darkroom then
    -- Never load another photo while staying in the darkroom: darktable 5.6.0 keeps a pointer to the
    -- focused module, and when that is an extra instance the load frees it and then uses it
    -- (segfault in dt_iop_request_focus). Leaving the darkroom drops the focus cleanly.
    dt.gui.current_view(dt.gui.views.lighttable)
    for _ = 1, 60 do
      if dt.gui.current_view() ~= darkroom then break end
      dt.control.sleep(50)
    end
    dt.control.sleep(150)
    dt.gui.selection({ img })
  end
  dtmcp._shown = nil
  dt.gui.current_view(darkroom)  -- explicit setter: reliably switches view (display_image alone isn't)
  dtmcp._wait_ready()
  dtmcp._show_after_switch(img)
  dtmcp._current = img
  -- The view switch + image load is asynchronous; wait until darkroom is active AND the
  -- pixelpipe is ready (a module slider reads a real number, not nan) before returning, so
  -- the first following adjust actually lands on this image.
  dtmcp._wait_ready()
  local result = { opened = image_info(img), view = dt.gui.current_view().id, match_count = #matches }
  if #matches > 1 then
    result.ambiguous = true
    result.other_candidates = candidates_from(matches, 2)
    result.hint = "several photos match; the first was opened. Call open_in_darkroom again with "
      .. "image_id (or a folder hint) to open a specific one."
  end
  return encode(result)
end

function dtmcp.get_current_image()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  return encode({ image = image_info(img) })
end

function dtmcp.adjust(control, direction, amount)
  local path = CONTROLS[control and control:lower() or ""]
  if not path then return encode({ error = "unknown control: " .. tostring(control) }) end
  if dt.gui.current_view() ~= dt.gui.views.darkroom then
    return encode({ error = "current view is not the darkroom", where = "adjust" })
  end
  local effect = (direction == "down") and "down" or "up"
  amount = tonumber(amount) or 3
  local raw_err = needs_raw(path)
  if raw_err then return encode({ error = raw_err, where = "adjust" }) end
  dtmcp._wait_ready()                               -- don't race a pending render
  local module = path:gsub("/[^/]*$", "")
  dt.gui.action(module, 0, "enable", "on", 1)       -- ensure module enabled (element "on" is rejected)
  dt.gui.action(path, 0, "value", effect, amount)   -- the live nudge
  local value = dt.gui.action(path, 0, "value", "", READ)
  if type(value) ~= "number" or value ~= value then
    return encode({ error = "control readback was nil or invalid after adjustment", where = "adjust" })
  end
  return encode({ control = control, direction = effect, amount = amount, value = value })
end

local MODULES = {
  denoise = "denoiseprofile", color_calibration = "channelmixerrgb",
  shadows_highlights = "shadhi", color_balance = "colorbalancergb",
  sigmoid = "sigmoid", filmic = "filmicrgb", exposure = "exposure",
  local_contrast = "bilat", sharpen = "sharpen", dehaze = "hazeremoval",
  vignette = "vignette", grain = "grain", agx = "agx",
  tone_equalizer = "toneequal", color_equalizer = "colorequal",
}
local WHITE_BALANCE = { as_shot = "as shot", camera_reference = "camera reference" }

local function ensure_darkroom()
  if dt.gui.current_view() ~= dt.gui.views.darkroom then
    return "current view is not the darkroom"
  end
  return nil
end

-- `position` addresses an extra module instance: darktable's action system counts the instances of
-- a module in pipeline order, from 1 (0 = the preferred instance, which is what every caller but
-- set_control uses). A position past the last instance silently lands on another one, so the caller
-- (server.py) works the position out from the sidecar and has checked that the instance exists.
local function set_control_value(control, value, position)
  local path = CONTROLS[control]
  if not path then return { ok = false, path = nil, error = "unknown control: " .. tostring(control) } end
  local raw_err = needs_raw(path)
  if raw_err then return { ok = false, path = path, error = raw_err } end
  position = tonumber(position) or 0
  -- gsub returns (string, count): bind to a local so the count isn't passed as an extra arg.
  local module = path:gsub("/[^/]*$", "")
  dt.gui.action(module, position, "enable", "on", 1)  -- form validated live on 5.6.2
  -- "set" returns the value darktable actually applied, in real units and after clamping to the
  -- slider's limits; the plain "value" readback is only a position (0..1, plus flag bits).
  local applied = dt.gui.action(path, position, "value", "set", value)
  local readback = dt.gui.action(path, position, "value", "", READ)
  if type(readback) ~= "number" or readback ~= readback then
    return { ok = false, path = path, readback = nil, error = "control readback was nil or invalid" }
  end
  if type(applied) ~= "number" or applied ~= applied then applied = nil end
  return { ok = true, path = path, readback = readback, applied = applied }
end

function dtmcp.set_control(control, value, position)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  dtmcp._wait_ready()
  local result = set_control_value(control and control:lower() or "", tonumber(value), position)
  if not result.ok then return encode({ error = result.error, where = "set_control" }) end
  return encode(result)
end

-- Set one control of any module by its action path. `kind` is "slider" (value: a number in the
-- slider's own units), "dropdown" (value: the option's label) or "toggle" (value: true/false).
-- The path comes from the server's catalog of checked controls, never from the caller's free text.
-- Replies with what darktable applied: sliders the clamped value, dropdowns the option's index
-- (0-based; darktable reads a selection back as -(index + 1)), toggles the new state.
function dtmcp.set_param(path, kind, value, position)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  if type(path) ~= "string" or not path:match("^iop/[%w_]+/.") then return encode({ error = "bad control path" }) end
  local raw_err = needs_raw(path)
  if raw_err then return encode({ error = raw_err }) end
  dtmcp._wait_ready()
  position = tonumber(position) or 0
  local module = path:match("^(iop/[^/]+)")
  dt.gui.action(module, position, "enable", "on", 1)
  local function number(x) if type(x) == "number" and x == x then return x end return nil end
  if kind == "slider" then
    local applied = number(dt.gui.action(path, position, "value", "set", tonumber(value)))
    local readback = number(dt.gui.action(path, position, "value", "", READ))
    if not readback then return encode({ error = "darktable did not accept this control on this photo" }) end
    return encode({ applied = applied })
  elseif kind == "dropdown" then
    dt.gui.action(path, position, "selection", "item:" .. tostring(value), 1)
    local readback = number(dt.gui.action(path, position, "selection", "", READ))
    if not readback then return encode({ error = "darktable did not accept this control on this photo" }) end
    return encode({ index = math.floor(-readback - 1 + 0.5) })
  elseif kind == "toggle" then
    local state = number(dt.gui.action(path, position, "", value and "on" or "off", 1))
    if not state then return encode({ error = "darktable did not accept this control on this photo" }) end
    return encode({ state = state ~= 0 })
  end
  return encode({ error = "unknown control kind: " .. tostring(kind) })
end

-- Switch any module on or off by darktable's own module name.
function dtmcp.set_module_op(op, enabled, position)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  if type(op) ~= "string" or not op:match("^[%w_]+$") then return encode({ error = "bad module name" }) end
  local raw_err = needs_raw("iop/" .. op)
  if raw_err and enabled then return encode({ error = raw_err }) end
  dtmcp._wait_ready()
  local state = dt.gui.action("iop/" .. op, tonumber(position) or 0, "enable", enabled and "on" or "off", 1)
  if type(state) ~= "number" or state ~= state then return encode({ error = "darktable has no module " .. op }) end
  return encode({ enabled = state ~= 0 })
end

function dtmcp.set_module(module, enabled)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local id = MODULES[module]
  if not id then return encode({ error = "unknown module: " .. tostring(module) }) end
  dt.gui.action("iop/" .. id, 0, "enable", enabled and "on" or "off", 1)
  return encode({ module = module, path = "iop/" .. id, enabled = enabled })
end

function dtmcp.set_white_balance(mode)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local preset = WHITE_BALANCE[mode]
  if not preset then return encode({ error = "unknown white balance mode: " .. tostring(mode) }) end
  local path = "iop/temperature/settings/" .. preset
  dt.gui.action(path, 0, "", "on", 1)
  return encode({ mode = mode, path = path, ok = true })
end

-- `steps` is a newline-delimited, validated wire format: kind|name|value.
function dtmcp.apply_recipe(steps, reset)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  if reset then
    local img = current_image()
    if not img then return encode({ error = "no image open in the darkroom" }) end
    img:reset()
    dtmcp._wait_ready()
  end
  local results = {}
  for line in (steps .. ";"):gmatch("(.-);") do
    local kind, name, val = line:match("^([^|]+)|([^|]+)|([^|]*)$")
    local result
    if kind == "control" then
      result = set_control_value(name, tonumber(val))
    elseif kind == "module" then
      local id = MODULES[name]
      local enabled = val == "true"
      if not id then
        result = { ok = false, error = "unknown module: " .. tostring(name) }
      else
        local okc, errc = pcall(dt.gui.action, "iop/" .. id, 0, "enable", enabled and "on" or "off", 1)
        if okc then
          result = { ok = true, path = "iop/" .. id, readback = enabled }
        else
          result = { ok = false, path = "iop/" .. id, error = tostring(errc) }
        end
      end
    elseif kind == "white_balance" then
      local preset = WHITE_BALANCE[name]
      if not preset then
        result = { ok = false, error = "unknown white balance mode: " .. tostring(name) }
      else
        local path = "iop/temperature/settings/" .. preset
        local okc, errc = pcall(dt.gui.action, path, 0, "", "on", 1)
        if okc then
          result = { ok = true, path = path, readback = name }
        else
          result = { ok = false, path = path, error = tostring(errc) }
        end
      end
    else
      result = { ok = false, error = "unknown step kind: " .. tostring(kind) }
    end
    results[#results + 1] = result
    dt.control.sleep(400)
  end
  dtmcp._wait_ready()
  return encode({ steps = results })
end

-- ---- tone equalizer and color equalizer ------------------------------------
-- Both modules are heavy. A slider set that arrives within about a second of the module being switched
-- on, or of the darkroom being re-entered (every get_preview does that), can be swallowed without a
-- history entry even though the action reports the value; a set is idempotent, so the Python side
-- calls these helpers twice, a little apart. The waiting has to happen on the Python side too:
-- while a Lua call sleeps, darktable's own window does not redraw, and the tone equalizer's
-- auto-adjust wands only work once its graph has been redrawn.

-- Set `items` ({path=, value=} each) and return the values darktable applied, in order.
local function set_group(items)
  local applied = {}
  for i, item in ipairs(items) do
    local v = dt.gui.action(item.path, 0, "value", "set", item.value)
    if type(v) ~= "number" or v ~= v then
      return nil, "darktable did not accept " .. item.path
    end
    applied[i] = v
  end
  return applied
end

local TONE_EXPOSURE = CONTROLS.tone_mask_exposure
local TONE_CONTRAST = CONTROLS.tone_mask_contrast

-- Slider position 0..1 (the readback also carries flag bits +2/+4).
local function slider_position(path)
  local v = dt.gui.action(path, 0, "value", "", READ)
  if type(v) ~= "number" or v ~= v then return nil end
  return v % 2.0
end

-- Where the two mask sliders are, as slider positions 0..1.
function dtmcp.tone_mask_state()
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local exposure, contrast = slider_position(TONE_EXPOSURE), slider_position(TONE_CONTRAST)
  if not (exposure and contrast) then
    return encode({ error = "the tone equalizer's mask sliders could not be read", where = "tone_mask_state" })
  end
  return encode({ exposure_position = exposure, contrast_position = contrast })
end

-- First part of the mask fit: the auto-adjust wands need the module on, expanded on its "advanced"
-- page, and on screen with its graph drawn. Expanding a module that is not in the module list's
-- current group switches the group, but only once darktable's main loop gets a turn, so the caller
-- runs these steps one call at a time with a pause between them. A module that is already expanded
-- (it remembers that) is collapsed first so that expanding it really happens.
local TONE_PREPARE_STEPS = {
  enable = function() dt.gui.action("iop/toneequal", 0, "enable", "on", 1) end,
  collapse = function() dt.gui.action("iop/toneequal", 0, "show", "off", 1) end,
  expand = function() dt.gui.action("iop/toneequal", 0, "show", "on", 1) end,
  page = function() dt.gui.action("iop/toneequal/page", 0, "advanced", "", 1) end,
}

function dtmcp.tone_mask_prepare(step)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local run = TONE_PREPARE_STEPS[step]
  if not run then return encode({ error = "unknown step: " .. tostring(step), where = "tone_mask_prepare" }) end
  if step == "enable" then dtmcp._wait_ready() end
  run()
  return encode({ prepared = step })
end

-- Press one auto-adjust wand ("exposure" or "contrast"). It does nothing while the mask is still being
-- computed ("wait for the preview to finish recomputing"), so the caller presses again until the
-- slider moves.
function dtmcp.tone_mask_press(kind)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local path = (kind == "exposure" and TONE_EXPOSURE) or (kind == "contrast" and TONE_CONTRAST) or nil
  if not path then return encode({ error = "unknown mask slider: " .. tostring(kind), where = "tone_mask_press" }) end
  dt.gui.action(path, 0, "button", "on", 1)
  return encode({ pressed = kind })
end

-- `spec` is "tone_blacks=0.1;tone_shadows=0.5;..." naming tone equalizer bands (EV, -2..2).
function dtmcp.tone_equalizer(spec)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  local items, names = {}, {}
  for name, value in (spec or ""):gmatch("([%w_]+)=([^;]+)") do
    local path = CONTROLS[name]
    local number = tonumber(value)
    if not (path and name:match("^tone_") and number) then
      return encode({ error = "bad tone equalizer entry: " .. name .. "=" .. value, where = "tone_equalizer" })
    end
    items[#items + 1] = { path = path, value = number }
    names[#names + 1] = name
  end
  if #items == 0 then return encode({ error = "no tone equalizer bands given", where = "tone_equalizer" }) end
  dtmcp._wait_ready()
  dt.gui.action("iop/toneequal", 0, "enable", "on", 1)
  local applied, set_err = set_group(items)
  if not applied then return encode({ error = set_err, where = "tone_equalizer" }) end
  local bands = dtmcp._object()
  for i, name in ipairs(names) do bands[name] = applied[i] end
  return encode({ bands = bands })
end

-- Colour equalizer: one hue's saturation / brightness (stored multipliers, 1 = unchanged) and hue
-- rotation (degrees). Pass "" for a channel that should stay as it is.
local COLOR_HUES = {
  red = true, orange = true, yellow = true, green = true,
  cyan = true, blue = true, lavender = true, magenta = true,
}

function dtmcp.color_equalizer(hue, saturation, brightness, hue_shift)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  if not COLOR_HUES[hue] then return encode({ error = "unknown hue: " .. tostring(hue), where = "color_equalizer" }) end
  local items, channels = {}, {}
  for _, channel in ipairs({
    { "saturation", saturation }, { "brightness", brightness }, { "hue_shift", hue_shift },
  }) do
    local number = tonumber(channel[2])
    if number then
      local page = channel[1] == "hue_shift" and "hue" or channel[1]
      items[#items + 1] = { path = "iop/colorequal/" .. page .. "/" .. hue, value = number }
      channels[#channels + 1] = channel[1]
    end
  end
  if #items == 0 then return encode({ error = "nothing to set", where = "color_equalizer" }) end
  dtmcp._wait_ready()
  dt.gui.action("iop/colorequal", 0, "enable", "on", 1)
  local applied, set_err = set_group(items)
  if not applied then return encode({ error = set_err, where = "color_equalizer" }) end
  local out = dtmcp._object()
  for i, channel in ipairs(channels) do out[channel] = applied[i] end
  return encode({ hue = hue, applied = out })
end

function dtmcp.list_styles()
  local out = {}
  for i = 1, #dt.styles do
    local s = dt.styles[i]
    out[#out + 1] = { name = s.name, description = s.description }
  end
  return encode({ count = #out, styles = out })
end

function dtmcp.apply_style(name, all_selected)
  local style
  for i = 1, #dt.styles do
    if dt.styles[i].name == name then style = dt.styles[i] end
  end
  if not style then return encode({ error = "style not found: " .. tostring(name) }) end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no image open in the darkroom" }) end
  for _, img in ipairs(imgs) do dt.styles.apply(style, img) end
  return encode({ applied = name, count = #imgs })
end

function dtmcp.import_style(path)
  if not path or path == "" then return encode({ error = "path required" }) end
  local before = #dt.styles
  dt.styles.import(path)
  return encode({ imported = path, styles_added = #dt.styles - before, total = #dt.styles })
end

function dtmcp.export_style(name, directory)
  for i = 1, #dt.styles do
    if dt.styles[i].name == name then
      dt.styles.export(dt.styles[i], directory)
      return encode({ exported = name, directory = directory })
    end
  end
  return encode({ error = "style not found: " .. tostring(name) })
end

function dtmcp.delete_style(name)
  for i = 1, #dt.styles do
    if dt.styles[i].name == name then
      dt.styles.delete(dt.styles[i])
      return encode({ deleted = name })
    end
  end
  return encode({ error = "style not found: " .. tostring(name) })
end

-- Copy the full edit from one photo onto the current image (or the whole selection), via a
-- temporary style. `from_query` is a filename substring of the source photo.
function dtmcp.copy_edit(from_query, all_selected, from_image_id, from_folder)
  local matches = find_matches(from_query, from_image_id, from_folder)
  local source = matches[1]
  if not source then
    return encode({ error = no_match_error("source image", from_query, from_image_id, from_folder) })
  end
  if #matches > 1 then  -- applying the wrong edit is hard to notice and undo, so never guess
    return encode({
      error = #matches .. " photos match '" .. tostring(from_query) .. "'; nothing was changed. "
        .. "Call again with from_image_id (or from_folder) to choose the source.",
      code = "ambiguous_source", match_count = #matches, candidates = candidates_from(matches, 1),
    })
  end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no target image" }) end
  local tmp = "__dtmcp_copyedit__"
  for i = #dt.styles, 1, -1 do if dt.styles[i].name == tmp then dt.styles.delete(dt.styles[i]) end end
  dt.styles.create(source, tmp, "")
  local style
  for i = 1, #dt.styles do if dt.styles[i].name == tmp then style = dt.styles[i] end end
  for _, img in ipairs(imgs) do dt.styles.apply(style, img) end
  dt.styles.delete(style)
  return encode({ copied_from = source.filename, source_id = source.id, count = #imgs })
end

function dtmcp.create_style_from_current(name, description)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  dt.styles.create(img, name, description or "")
  return encode({ created = name })
end

function dtmcp.reset_current()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  img:reset()
  dtmcp._wait_ready()  -- let the reset re-render settle before the next edit
  return encode({ reset = img.filename })
end

-- Export the current edit to a JPEG at `path` (forward-slash path). `max_size` caps the long edge.
-- Live darkroom edits are not written to the library history (which exports render from)
-- until the darkroom is left; autosave did not flush them on Linux 5.6.2. Step out to the
-- lighttable (writes history), let `fn` run, then step back into the darkroom on `img`.
function dtmcp._with_flushed_history(img, fn)
  local darkroom = dt.gui.views.darkroom
  if dt.gui.current_view() ~= darkroom then return fn() end
  -- Re-entering the darkroom needs `img` alone selected; put the user's selection back afterwards,
  -- or every preview and sidecar edit would silently undo a selection made for a batch tool.
  local selected = dt.gui.selection()
  dt.gui.current_view(dt.gui.views.lighttable)
  for _ = 1, 60 do
    if dt.gui.current_view() ~= darkroom then break end
    dt.control.sleep(50)
  end
  dt.control.sleep(150)
  local ok, res = pcall(fn)
  dt.gui.selection({ img })
  dtmcp._shown = nil
  dt.gui.current_view(darkroom)
  dtmcp._wait_ready()
  dtmcp._show_after_switch(img)
  dtmcp._wait_ready()
  if selected and #selected > 1 then pcall(dt.gui.selection, selected) end
  if not ok then error(res) end
  return res
end

function dtmcp.export_preview(path, max_size)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  return dtmcp._with_flushed_history(img, function()
    return dtmcp._export_preview(img, path, max_size)
  end)
end

function dtmcp._export_preview(img, path, max_size)
  max_size = tonumber(max_size) or 1024
  local fmt = dt.new_format("jpeg")
  fmt.quality = 88
  fmt.max_width = max_size
  fmt.max_height = max_size
  -- high_quality=true forces a complete render through the export pipeline (deterministic),
  -- instead of grabbing the darkroom's still-rendering preview cache.
  fmt:write_image(img, path, true)
  return encode({ path = path, image = img.filename })
end

-- Export the current edit to a real file at `path`, format inferred from `ext` (jpeg/png/tiff).
function dtmcp.export_image(path, ext, max_size)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  ext = (ext or "jpeg"):lower()
  local fmt = dt.new_format(ext)
  if ext == "jpeg" or ext == "jpg" then fmt.quality = 95 end
  if max_size and tonumber(max_size) then
    fmt.max_width = tonumber(max_size)
    fmt.max_height = tonumber(max_size)
  end
  return dtmcp._with_flushed_history(img, function()
    -- The third argument is allow_upscale. With true, darktable enlarges the photo to max_width x
    -- max_height, and a format's default maximum is 65535 px: a full-resolution export then asked
    -- for a 65535 px wide picture and crashed darktable. false = never larger than the photo.
    fmt:write_image(img, path, false)
    return encode({ exported = path, image = img.filename })
  end)
end

-- Export one library photo (by id) with its edit to `path`; used for batch exports, one call per
-- photo so a long batch cannot run into the bridge timeout. A photo open in the darkroom is
-- flushed first, as for export_image.
function dtmcp.export_one(image_id, path, ext, max_size)
  local img
  for i = 1, #dt.database do
    if dt.database[i].id == image_id then img = dt.database[i]; break end
  end
  if not img then return encode({ error = "no photo with id " .. tostring(image_id) }) end
  ext = (ext or "jpeg"):lower()
  local fmt = dt.new_format(ext)
  if ext == "jpeg" or ext == "jpg" then fmt.quality = 95 end
  if max_size and tonumber(max_size) then
    fmt.max_width = tonumber(max_size)
    fmt.max_height = tonumber(max_size)
  end
  local function run()
    fmt:write_image(img, path, false)   -- false = never larger than the photo (see export_image)
    return encode({ exported = path, image = img.filename, id = img.id })
  end
  local open = dtmcp._current
  if open and open.id == img.id and dt.gui.current_view() == dt.gui.views.darkroom then
    return dtmcp._with_flushed_history(img, run)
  end
  return run()
end

-- ---- organizing: ratings, labels, tags, metadata --------------------------

local COLOR_LABELS = { red = true, yellow = true, green = true, blue = true, purple = true }

function dtmcp.set_rating(rating, all_selected)
  rating = tonumber(rating)
  if not rating or rating < -1 or rating > 5 then
    return encode({ error = "rating must be -1 (reject) to 5" })
  end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no image open in the darkroom or selected" }) end
  for _, img in ipairs(imgs) do img.rating = rating end
  return encode({ rating = rating, count = #imgs })
end

function dtmcp.set_color_label(color, on, all_selected)
  color = color and color:lower() or ""
  if not COLOR_LABELS[color] then
    return encode({ error = "color must be red/yellow/green/blue/purple" })
  end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no image open in the darkroom or selected" }) end
  for _, img in ipairs(imgs) do img[color] = (on and true or false) end
  return encode({ color = color, on = (on and true or false), count = #imgs })
end

function dtmcp.get_labels()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  local labels = {}
  for c in pairs(COLOR_LABELS) do if img[c] then labels[#labels + 1] = c end end
  return encode({ rating = img.rating, labels = labels })
end

function dtmcp.add_tag(tag, all_selected)
  if not tag or tag == "" then return encode({ error = "tag name required" }) end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no image open in the darkroom or selected" }) end
  local t = dt.tags.create(tag)
  for _, img in ipairs(imgs) do img:attach_tag(t) end
  return encode({ tag = tag, attached = #imgs })
end

function dtmcp.remove_tag(tag, all_selected)
  local t = dt.tags.find(tag)
  if not t then return encode({ error = "tag not found: " .. tostring(tag) }) end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no image open in the darkroom or selected" }) end
  for _, img in ipairs(imgs) do img:detach_tag(t) end
  return encode({ tag = tag, detached = #imgs })
end

function dtmcp.get_tags()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  local out = {}
  for _, t in ipairs(img:get_tags()) do out[#out + 1] = t.name end
  return encode({ tags = out })
end

local META_FIELDS = { title = true, creator = true, publisher = true, rights = true, description = true }

function dtmcp.set_metadata(field, value)
  field = field and field:lower() or ""
  if not META_FIELDS[field] then
    return encode({ error = "field must be title/creator/publisher/rights/description" })
  end
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  img[field] = value or ""
  return encode({ field = field, value = img[field], image = img.filename })
end

function dtmcp.get_metadata()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  return encode({
    filename = img.filename,
    id = img.id, folder = img.path, version = img.duplicate_index,
    is_raw = img.is_raw, width = img.width, height = img.height, is_altered = img.is_altered,
    title = img.title, creator = img.creator, publisher = img.publisher,
    rights = img.rights, description = img.description,
    exif = exif_info(img),
    gps = dtmcp._object({ latitude = img.latitude, longitude = img.longitude, elevation = img.elevation }),
  })
end

function dtmcp.set_location(latitude, longitude, elevation)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  if latitude ~= nil then img.latitude = tonumber(latitude) end
  if longitude ~= nil then img.longitude = tonumber(longitude) end
  if elevation ~= nil then img.elevation = tonumber(elevation) end
  return encode({ latitude = img.latitude, longitude = img.longitude, elevation = img.elevation })
end

-- ---- browsing: collection, selection, duplicate, import ------------------

function dtmcp.list_collection(limit)
  limit = tonumber(limit) or 100
  local out = {}
  for i = 1, #dt.collection do
    local img = dt.collection[i]
    out[#out + 1] = { id = img.id, filename = img.filename, folder = img.path, rating = img.rating }
    if #out >= limit then break end
  end
  return encode({ count = #out, total = #dt.collection, images = out })
end

local MAX_SELECTION_LISTED = 200

local function selection_report(s, extra)
  local names, images = {}, {}
  for i = 1, #s do
    names[#names + 1] = s[i].filename
    if i <= MAX_SELECTION_LISTED then
      images[#images + 1] = { id = s[i].id, filename = s[i].filename, folder = s[i].path,
                              version = s[i].duplicate_index }
    end
  end
  local out = extra or {}
  out.count, out.selection, out.images = #s, names, images
  if #s > MAX_SELECTION_LISTED then out.images_truncated = true end
  return encode(out)
end

function dtmcp.get_selection()
  return selection_report(dt.gui.selection())
end

-- The photos with these ids, in the order given, reported like a selection (nothing is selected).
function dtmcp.select_images_lookup(ids)
  local want, found = {}, {}
  for _, id in ipairs(ids or {}) do want[id] = true end
  for i = 1, #dt.database do
    local img = dt.database[i]
    if want[img.id] then found[img.id] = img end
  end
  local out, missing = {}, {}
  for _, id in ipairs(ids or {}) do
    if found[id] then out[#out + 1] = found[id] else missing[#missing + 1] = id end
  end
  if #missing > 0 then
    return encode({ error = "no photo with id " .. table.concat(missing, ", "), code = "unknown_ids",
                    missing = missing })
  end
  return selection_report(out)
end

-- Change the lighttable selection. mode: replace (default), add, remove, clear. The photos are
-- `ids`, or with `whole_collection` every photo the lighttable currently shows. Ids that match no
-- photo are reported and nothing is changed.
function dtmcp.select_images(ids, mode, whole_collection)
  mode = mode or "replace"
  if mode == "clear" then
    dt.gui.selection({})
    return selection_report(dt.gui.selection(), { mode = mode })
  end
  local picked, missing = {}, {}
  if whole_collection then
    for i = 1, #dt.collection do picked[#picked + 1] = dt.collection[i] end
  else
    local want, found = {}, {}
    for _, id in ipairs(ids or {}) do want[id] = true end
    for i = 1, #dt.database do
      local img = dt.database[i]
      if want[img.id] then found[img.id] = img end
    end
    for _, id in ipairs(ids or {}) do
      if found[id] then picked[#picked + 1] = found[id] else missing[#missing + 1] = id end
    end
  end
  if #missing > 0 then
    return encode({ error = "no photo with id " .. table.concat(missing, ", "), code = "unknown_ids",
                    missing = missing })
  end
  local result = picked
  if mode ~= "replace" then
    local in_picked, seen = {}, {}
    for _, img in ipairs(picked) do in_picked[img.id] = true end
    result = {}
    for _, img in ipairs(dt.gui.selection()) do
      if not (mode == "remove" and in_picked[img.id]) and not seen[img.id] then
        result[#result + 1] = img; seen[img.id] = true
      end
    end
    if mode == "add" then
      for _, img in ipairs(picked) do
        if not seen[img.id] then result[#result + 1] = img; seen[img.id] = true end
      end
    end
  end
  dt.gui.selection(result)
  return selection_report(dt.gui.selection(), { mode = mode })
end

function dtmcp.duplicate_image(with_edit)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  local dup
  if with_edit then dup = img:duplicate_with_history() else dup = img:duplicate() end
  return encode({
    duplicated = img.filename, source_id = img.id, new_id = dup.id, version = dup.duplicate_index,
    folder = dup.path, with_edit = with_edit and true or false, is_altered = dup.is_altered,
  })
end

function dtmcp.import_images(path)
  if not path or path == "" then return encode({ error = "path required" }) end
  local imported = dt.database.import(path)
  local n = 0
  if type(imported) == "table" then n = #imported elseif imported then n = 1 end
  return encode({ imported = n, path = path })
end

function dtmcp.flush_history()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  return dtmcp._with_flushed_history(img, function()
    return encode({ flushed = img.filename })
  end)
end

-- ---- library: search, collections, film rolls, groups -----------------------

local MAX_LISTED_TAGS = 20

local function user_tag_names(img)
  local names = {}
  for _, t in ipairs(img:get_tags()) do
    if t.name:sub(1, 10) ~= "darktable|" then names[#names + 1] = t.name end  -- hide darktable's own bookkeeping tags
  end
  table.sort(names)
  return names
end

local function label_names(img)
  local labels = {}
  for _, c in ipairs({ "red", "yellow", "green", "blue", "purple" }) do
    if img[c] then labels[#labels + 1] = c end
  end
  return labels
end

local function search_entry(img, include_tags)
  local entry = {
    id = img.id, filename = img.filename, folder = img.path, version = img.duplicate_index,
    rating = img.rating, labels = label_names(img), is_altered = img.is_altered,
    exif = exif_info(img),
  }
  if include_tags then
    local names = user_tag_names(img)
    entry.tags = {}
    for i = 1, math.min(#names, MAX_LISTED_TAGS) do entry.tags[i] = names[i] end
    if #names > MAX_LISTED_TAGS then entry.more_tags = #names - MAX_LISTED_TAGS end
  end
  return entry
end

-- Ids of every photo carrying a tag named `name` (or, with `prefix`, one that starts with it).
-- Walks the tag -> images index instead of asking every photo for its tags.
local function tagged_ids(name, prefix)
  local want, ids = name:lower(), {}
  for i = 1, #dt.tags do
    local tag = dt.tags[i]
    local have = tag.name:lower()
    if have == want or (prefix and have:sub(1, #want) == want) then
      for j = 1, #tag do ids[tag[j].id] = true end
    end
  end
  return ids
end

-- Criteria (all optional, AND-combined): filename, folder, min_rating, max_rating, rejected, color,
-- tag + tag_match ("exact"|"prefix"), camera, lens, iso_min, iso_max, focal_min, focal_max,
-- date_from, date_to ("YYYY-MM-DD", inclusive), edited. A photo that lacks the data a criterion
-- needs (no EXIF ISO, no capture date) does not match it.
function dtmcp.search_images(criteria, limit, include_tags)
  local c = criteria or {}
  limit = tonumber(limit) or 50
  local filename = c.filename and c.filename:lower()
  local folder = c.folder and slashes(c.folder)
  local camera = c.camera and c.camera:lower()
  local lens = c.lens and c.lens:lower()
  local tag_ids = c.tag and tagged_ids(c.tag, c.tag_match == "prefix")
  local star_range = c.min_rating ~= nil or c.max_rating ~= nil

  local function matches(img)
    if filename and not img.filename:lower():find(filename, 1, true) then return false end
    if folder and not slashes(img.path):find(folder, 1, true) then return false end
    if tag_ids and not tag_ids[img.id] then return false end
    local rating = img.rating
    if c.rejected == true and rating ~= -1 then return false end
    if (c.rejected == false or (c.rejected == nil and star_range)) and rating == -1 then return false end
    if c.min_rating and rating < c.min_rating then return false end
    if c.max_rating and rating > c.max_rating then return false end
    if c.color and not img[c.color] then return false end
    if camera and not ((img.exif_maker or "") .. " " .. (img.exif_model or "")):lower():find(camera, 1, true) then
      return false
    end
    if lens and not (img.exif_lens or ""):lower():find(lens, 1, true) then return false end
    if c.iso_min or c.iso_max then
      local iso = positive(img.exif_iso)
      if not iso or (c.iso_min and iso < c.iso_min) or (c.iso_max and iso > c.iso_max) then return false end
    end
    if c.focal_min or c.focal_max then
      local focal = positive(img.exif_focal_length)
      if not focal or (c.focal_min and focal < c.focal_min) or (c.focal_max and focal > c.focal_max) then
        return false
      end
    end
    if c.date_from or c.date_to then
      local day = taken_iso(img)
      day = day and day:sub(1, 10)
      if not day or (c.date_from and day < c.date_from) or (c.date_to and day > c.date_to) then return false end
    end
    if c.edited ~= nil and (img.is_altered and true or false) ~= c.edited then return false end  -- a query per photo: last
    return true
  end

  local out, scanned, truncated = {}, 0, false
  for i = 1, #dt.database do
    local img = dt.database[i]
    scanned = scanned + 1
    if matches(img) then
      if #out >= limit then truncated = true; break end  -- one match past the limit is enough to know
      out[#out + 1] = search_entry(img, include_tags)
    end
  end
  return encode({ matched = #out, truncated = truncated, scanned = scanned, total = #dt.database, images = out })
end

-- Film rolls (the folders photos were imported from) with their photo counts.
function dtmcp.list_folders()
  local out = {}
  for i = 1, #dt.films do
    local film = dt.films[i]
    out[#out + 1] = { id = film.id, path = film.path, count = #film }
  end
  table.sort(out, function(a, b) return a.path < b.path end)
  return encode({ count = #out, folders = out })
end

-- Collection rule vocabulary (each checked live on darktable 5.6): our name -> darktable property.
local COLLECT_FIELDS = {
  folder = "DT_COLLECTION_PROP_FOLDERS", film_roll = "DT_COLLECTION_PROP_FILMROLL",
  tag = "DT_COLLECTION_PROP_TAG", rating = "DT_COLLECTION_PROP_RATING",
  color_label = "DT_COLLECTION_PROP_COLORLABEL", camera = "DT_COLLECTION_PROP_CAMERA",
  lens = "DT_COLLECTION_PROP_LENS", iso = "DT_COLLECTION_PROP_ISO",
  date = "DT_COLLECTION_PROP_DAY", filename = "DT_COLLECTION_PROP_FILENAME",
}
local COLLECT_MODES = {
  ["and"] = "DT_LIB_COLLECT_MODE_AND", ["or"] = "DT_LIB_COLLECT_MODE_OR",
  except = "DT_LIB_COLLECT_MODE_AND_NOT",
}

-- Make the lighttable show the photos selected by `rules` (a list of {field, value, mode}), or
-- everything when `reset`. darktable's own collection engine does the filtering; an empty rule
-- list is ignored by darktable (it keeps the old collection), so "all images" is the film-roll
-- rule "%" that darktable itself starts with.
function dtmcp.set_collection(rules, reset)
  local collect = dt.gui.libs.collect
  if not collect then return encode({ error = "darktable's collections module is not available" }) end
  local list = {}
  if reset then
    local rule = collect.new_rule()
    rule.item, rule.data, rule.mode = COLLECT_FIELDS.film_roll, "%", COLLECT_MODES["and"]
    list[1] = rule
  else
    for _, r in ipairs(rules or {}) do
      local item, mode = COLLECT_FIELDS[r.field], COLLECT_MODES[r.mode or "and"]
      if not item then return encode({ error = "unknown collection field: " .. tostring(r.field) }) end
      if not mode then return encode({ error = "unknown collection mode: " .. tostring(r.mode) }) end
      local rule = collect.new_rule()
      rule.item, rule.data, rule.mode = item, r.value, mode
      list[#list + 1] = rule
    end
    if #list == 0 then return encode({ error = "no rules given" }) end
  end
  collect.filter(list)
  local back, names = {}, {}
  for name, item in pairs(COLLECT_FIELDS) do names[item] = name end
  for i, rule in ipairs(collect.filter()) do
    local mode = tostring(rule.mode)
    back[i] = {
      field = names[tostring(rule.item)] or tostring(rule.item), value = rule.data,
      mode = (mode:find("AND_NOT") and "except") or (mode:find("OR") and "or") or "and",
    }
  end
  return encode({ count = #dt.collection, rules = back })
end

-- Photos to act on for group_images: explicit ids (in the order given), else the selection, else
-- the current photo. Returns the list and the ids that matched no photo.
local function images_for(ids, all_selected)
  if not ids or #ids == 0 then return targets(all_selected), {} end
  local want, found = {}, {}
  for _, id in ipairs(ids) do want[id] = true end
  for i = 1, #dt.database do
    local img = dt.database[i]
    if want[img.id] then found[img.id] = img end
  end
  local out, missing = {}, {}
  for _, id in ipairs(ids) do
    if found[id] then out[#out + 1] = found[id] else missing[#missing + 1] = id end
  end
  return out, missing
end

local function group_report(img)
  -- Virtual copies belong to their original's group, so a group can be large: list the first few.
  local members = img:get_group_members()
  local list = {}
  for i = 1, math.min(#members, 50) do list[i] = brief(members[i]) end
  return { leader = brief(members.leader), member_count = #members, members = list }
end

-- action: "get" (the group of the first photo), "group" (join every other photo to the first
-- photo's group), "ungroup" (take each photo out of its group), "set_leader" (make the first
-- photo its group's leader).
function dtmcp.group_images(action, ids, all_selected)
  local imgs, missing = images_for(ids, all_selected)
  if #missing > 0 then return encode({ error = "no image with id " .. table.concat(missing, ", ") }) end
  if #imgs == 0 then return encode({ error = "no image to act on: open one, select some, or pass image_ids" }) end
  if action == "get" then
    return encode({ action = action, group = group_report(imgs[1]) })
  elseif action == "set_leader" then
    imgs[1]:make_group_leader()
    return encode({ action = action, group = group_report(imgs[1]) })
  elseif action == "group" then
    if #imgs < 2 then return encode({ error = "grouping needs at least two photos" }) end
    for i = 2, #imgs do imgs[i]:group_with(imgs[1]) end
    return encode({ action = action, grouped = #imgs - 1, group = group_report(imgs[1]) })
  elseif action == "ungroup" then
    for _, img in ipairs(imgs) do img:group_with(nil) end
    return encode({ action = action, ungrouped = #imgs })
  end
  return encode({ error = "unknown group action: " .. tostring(action) })
end

-- ---- reading and applying edits by photo (get_edit, copy_modules) -----------
-- The server reads a photo's XMP sidecar, builds the new edit in Python and loads it back with
-- image:apply_sidecar. These helpers locate the files and keep the sidecars on disk current.

local function file_info(img)
  return {
    id = img.id, filename = img.filename, path = img.path, sidecar = img.sidecar,
    width = img.width, height = img.height, is_raw = img.is_raw, version = img.duplicate_index,
  }
end

local function image_by_id(image_id)
  for i = 1, #dt.database do
    local img = dt.database[i]
    if img.id == image_id then return img end
  end
  return nil
end

-- True when `img` is the photo the darkroom is showing right now (its live edit is not on disk yet).
local function shown_in_darkroom(img)
  if dt.gui.current_view() ~= dt.gui.views.darkroom then return false end
  local cur = current_image()
  return cur ~= nil and cur.id == img.id
end

-- Where to read one photo's edit: a filename `query` (like copy_edit; several matches are refused
-- and listed) or an exact `image_id`. A photo open in the darkroom is flushed to its sidecar first.
function dtmcp.edit_source(query, image_id, folder)
  local matches = find_matches(query, image_id, folder)
  local img = matches[1]
  if not img then return encode({ error = no_match_error("photo", query, image_id, folder), code = "not_found" }) end
  if #matches > 1 then
    return encode({
      error = #matches .. " photos match '" .. tostring(query) .. "'; nothing was changed. "
        .. "Call again with from_image_id (or from_folder) to choose the source.",
      code = "ambiguous_source", match_count = #matches, candidates = candidates_from(matches, 1),
    })
  end
  local function info()
    local result = file_info(img)
    result.open_in_darkroom = shown_in_darkroom(img)
    return encode(result)
  end
  if shown_in_darkroom(img) then return dtmcp._with_flushed_history(img, info) end
  return info()
end

-- The lighttable selection with the files needed to read each edit (the photo open in the darkroom
-- is flushed first). Nothing is guessed: an empty selection is an error.
function dtmcp.selected_edit_targets()
  local selected = dt.gui.selection()
  if not selected or #selected == 0 then
    return encode({ error = "no photos are selected", code = "no_selection" })
  end
  local function collect()
    local out = {}
    for _, img in ipairs(selected) do
      local result = file_info(img)
      result.open_in_darkroom = shown_in_darkroom(img)
      out[#out + 1] = result
    end
    return encode({ count = #out, images = out })
  end
  for _, img in ipairs(selected) do
    if shown_in_darkroom(img) then return dtmcp._with_flushed_history(img, collect) end
  end
  return collect()
end

-- Replace one photo's edit (by id) with the sidecar at `path` without opening it in the darkroom.
-- apply_sidecar leaves the photo's own XMP stale (darktable skips that write), so rewrite it with a
-- no-op property assignment: that release writes the sidecar and keeps later reads of it current.
function dtmcp.apply_sidecar_to(image_id, path)
  local img = image_by_id(image_id)
  if not img then return encode({ error = "no photo with id " .. tostring(image_id) }) end
  if not path or path == "" then return encode({ error = "path required" }) end
  local function run()
    if not img:apply_sidecar(path) then
      return encode({ error = "darktable could not read the sidecar: " .. path })
    end
    img.exif_maker = img.exif_maker
    return encode({ applied = img.filename, id = img.id })
  end
  if shown_in_darkroom(img) then return dtmcp._with_flushed_history(img, run) end
  return run()
end

-- ---- sidecar round trip (drawn masks, retouch) ------------------------------
-- The Lua API cannot draw mask shapes. The server edits a copy of the photo's XMP sidecar and
-- loads it back with image:apply_sidecar (one undoable step in darktable).

-- Flush the live edit to disk and report where the sidecar is, plus the sizes needed to place masks.
function dtmcp.sidecar_info()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  return dtmcp._with_flushed_history(img, function()
    return encode({
      sidecar = img.sidecar, path = img.path, filename = img.filename, id = img.id,
      width = img.width, height = img.height,
      final_width = img.final_width, final_height = img.final_height,
      is_raw = img.is_raw,
    })
  end)
end

-- Replace the current photo's edit with the one in the sidecar at `path`, then show it again.
function dtmcp.apply_sidecar(path)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  if not path or path == "" then return encode({ error = "path required" }) end
  return dtmcp._with_flushed_history(img, function()
    local applied = img:apply_sidecar(path)
    if not applied then return encode({ error = "darktable could not read the sidecar: " .. path }) end
    return encode({ applied = img.filename })
  end)
end

-- Go back to a saved edit: like apply_sidecar, but the photo's rating, colour labels, tags and
-- text metadata are kept as they are now. The sidecar carries those too, so loading it would
-- otherwise put them back to what they were when it was saved.
function dtmcp.restore_edit(path)
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  if not path or path == "" then return encode({ error = "path required" }) end
  return dtmcp._with_flushed_history(img, function()
    local keep = { rating = img.rating, labels = {}, text = {}, tags = {} }
    for color in pairs(COLOR_LABELS) do keep.labels[color] = img[color] and true or false end
    for field in pairs(META_FIELDS) do keep.text[field] = img[field] end
    for _, tag in ipairs(img:get_tags()) do keep.tags[tag.name] = tag end
    local applied = img:apply_sidecar(path)
    if not applied then return encode({ error = "darktable could not read the sidecar: " .. path }) end
    img.rating = keep.rating
    for color, on in pairs(keep.labels) do img[color] = on end
    for field, value in pairs(keep.text) do img[field] = value or "" end
    local now = {}
    for _, tag in ipairs(img:get_tags()) do now[tag.name] = tag end
    for name, tag in pairs(now) do   -- tags the saved sidecar brought back
      if not keep.tags[name] and name:sub(1, 10) ~= "darktable|" then img:detach_tag(tag) end
    end
    for name, tag in pairs(keep.tags) do   -- tags the saved sidecar did not have
      if not now[name] and name:sub(1, 10) ~= "darktable|" then img:attach_tag(tag) end
    end
    return encode({ applied = img.filename })
  end)
end

return "dtmcp loaded"
