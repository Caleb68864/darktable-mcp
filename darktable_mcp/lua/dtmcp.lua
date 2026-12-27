-- dtmcp.lua -- helper functions for darktable-mcp.
-- Injected into a live darktable session over DBus Remote.Lua by the Python bridge.
-- Every function returns a JSON string (the bridge decodes it). No external deps.

local dt = require "darktable"

dtmcp = dtmcp or {}
dtmcp._current = dtmcp._current or nil  -- last image opened in the darkroom by us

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

-- Wait until the darkroom is active and its pixelpipe is ready (a slider reads a real number,
-- not nan). Breaks as soon as ready, so it adds negligible latency when already warm. This is the
-- guard against the async races: view switching and post-reset re-rendering both take a moment.
function dtmcp._wait_ready()
  local darkroom = dt.gui.views.darkroom
  for _ = 1, 80 do
    local ok = (dt.gui.current_view() == darkroom)
    local val = dt.gui.action("iop/exposure/exposure", 0, "value", "", 0)
    if ok and val == val then break end  -- val==val is false only for nan
    dt.control.sleep(50)
  end
  dt.control.sleep(80)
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
}

-- ---- internal helpers ----------------------------------------------------

local function current_image()
  if dtmcp._current then return dtmcp._current end
  local sel = dt.gui.selection()
  return sel and sel[1] or nil
end

-- Modules whose controls only exist for raw photos. Acting on their (never built) widgets with a
-- JPEG/PNG open crashed darktable in testing, so refuse before touching them.
local RAW_ONLY = { highlights = true }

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

local function image_info(img)
  if not img then return nil end
  return {
    filename = img.filename,
    path = img.path,
    rating = img.rating,
    id = img.id,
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
      out[#out + 1] = { filename = img.filename, path = img.path, rating = img.rating }
      if #out >= limit then break end
    end
  end
  return encode({ count = #out, images = out })
end

function dtmcp.open_in_darkroom(query)
  query = query and query:lower() or ""
  for i = 1, #dt.database do
    local img = dt.database[i]
    if img.filename:lower():find(query, 1, true) then
      local darkroom = dt.gui.views.darkroom
      -- Select first: on Linux (5.6.2) leaving lighttable for darkroom is silently refused
      -- unless an image is selected/acted-on, so the view stays "lighttable".
      dt.gui.selection({ img })
      if dt.gui.current_view() == darkroom then
        darkroom.display_image(img)
      else
        dt.gui.current_view(darkroom)  -- explicit setter: reliably switches view (display_image alone isn't)
        dtmcp._wait_ready()
        darkroom.display_image(img)
      end
      dtmcp._current = img
      -- The view switch + image load is asynchronous; wait until darkroom is active AND the
      -- pixelpipe is ready (a module slider reads a real number, not nan) before returning, so
      -- the first following adjust actually lands on this image.
      dtmcp._wait_ready()
      return encode({ opened = image_info(img), view = dt.gui.current_view().id })
    end
  end
  return encode({ error = "no image matching '" .. query .. "'" })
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
  local value = dt.gui.action(path, 0, "value", "", 0)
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
}
local WHITE_BALANCE = { as_shot = "as shot", camera_reference = "camera reference" }

local function ensure_darkroom()
  if dt.gui.current_view() ~= dt.gui.views.darkroom then
    return "current view is not the darkroom"
  end
  return nil
end

local function set_control_value(control, value)
  local path = CONTROLS[control]
  if not path then return { ok = false, path = nil, error = "unknown control: " .. tostring(control) } end
  local raw_err = needs_raw(path)
  if raw_err then return { ok = false, path = path, error = raw_err } end
  -- gsub returns (string, count): bind to a local so the count isn't passed as an extra arg.
  local module = path:gsub("/[^/]*$", "")
  dt.gui.action(module, 0, "enable", "on", 1)  -- form validated live on 5.6.2
  -- "set" returns the value darktable actually applied, in real units and after clamping to the
  -- slider's limits; the plain "value" readback is only a position (0..1, plus flag bits).
  local applied = dt.gui.action(path, 0, "value", "set", value)
  local readback = dt.gui.action(path, 0, "value", "", 0)
  if type(readback) ~= "number" or readback ~= readback then
    return { ok = false, path = path, readback = nil, error = "control readback was nil or invalid" }
  end
  if type(applied) ~= "number" or applied ~= applied then applied = nil end
  return { ok = true, path = path, readback = readback, applied = applied }
end

function dtmcp.set_control(control, value)
  local err = ensure_darkroom()
  if err then return encode({ error = err }) end
  dtmcp._wait_ready()
  local result = set_control_value(control and control:lower() or "", tonumber(value))
  if not result.ok then return encode({ error = result.error, where = "set_control" }) end
  return encode(result)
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
function dtmcp.copy_edit(from_query, all_selected)
  from_query = from_query and from_query:lower() or ""
  local source
  for i = 1, #dt.database do
    if dt.database[i].filename:lower():find(from_query, 1, true) then source = dt.database[i]; break end
  end
  if not source then return encode({ error = "no source image matching '" .. from_query .. "'" }) end
  local imgs = targets(all_selected)
  if #imgs == 0 then return encode({ error = "no target image" }) end
  local tmp = "__dtmcp_copyedit__"
  for i = #dt.styles, 1, -1 do if dt.styles[i].name == tmp then dt.styles.delete(dt.styles[i]) end end
  dt.styles.create(source, tmp, "")
  local style
  for i = 1, #dt.styles do if dt.styles[i].name == tmp then style = dt.styles[i] end end
  for _, img in ipairs(imgs) do dt.styles.apply(style, img) end
  dt.styles.delete(style)
  return encode({ copied_from = source.filename, count = #imgs })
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
  dt.gui.current_view(dt.gui.views.lighttable)
  for _ = 1, 60 do
    if dt.gui.current_view() ~= darkroom then break end
    dt.control.sleep(50)
  end
  dt.control.sleep(150)
  local ok, res = pcall(fn)
  dt.gui.selection({ img })
  dt.gui.current_view(darkroom)
  dtmcp._wait_ready()
  darkroom.display_image(img)
  dtmcp._wait_ready()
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
    fmt:write_image(img, path, true)
    return encode({ exported = path, image = img.filename })
  end)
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
    title = img.title, creator = img.creator, publisher = img.publisher,
    rights = img.rights, description = img.description,
    exif = dtmcp._object({
      maker = img.exif_maker, model = img.exif_model, lens = img.exif_lens,
      iso = img.exif_iso, aperture = img.exif_aperture, exposure = img.exif_exposure,
      focal_length = img.exif_focal_length, datetime = img.exif_datetime_taken,
    }),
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
    out[#out + 1] = { filename = img.filename, rating = img.rating }
    if #out >= limit then break end
  end
  return encode({ count = #out, images = out })
end

function dtmcp.get_selection()
  local s = dt.gui.selection()
  local out = {}
  for i = 1, #s do out[#out + 1] = s[i].filename end
  return encode({ count = #out, selection = out })
end

function dtmcp.duplicate_image()
  local img = current_image()
  if not img then return encode({ error = "no image open in the darkroom" }) end
  local dup = img:duplicate()
  return encode({ duplicated = img.filename, new_id = dup.id })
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

return "dtmcp loaded"
