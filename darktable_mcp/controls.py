"""The knowledge layer: what controls exist and how plain-language intent maps to them.

This is what lets the user stay ignorant of darktable's internals — Claude reads the guide and
translates "make it moody" into concrete `adjust`/`apply_look` calls. Every control here was
validated live against darktable 5.6.0 (Lua API 9.7.0).
"""

from __future__ import annotations

import math

# Friendly control names Claude can pass to `adjust`. All confirmed drivable via the action system.
CONTROLS: dict[str, str] = {
    "brightness": "iop/exposure/exposure",
    "exposure": "iop/exposure/exposure",
    "warmth": "iop/temperature/temperature",
    "temperature": "iop/temperature/temperature",
    "tint": "iop/temperature/tint",
    "contrast": "iop/colorbalancergb/contrast",
    "saturation": "iop/colorbalancergb/global saturation",
    "vibrance": "iop/velvia/strength",
    "global_vibrance": "iop/colorbalancergb/global vibrance",
    "sigmoid_contrast": "iop/sigmoid/contrast",
    # tonal controls via the shadows/highlights module
    "shadows": "iop/shadhi/shadows",
    "highlights": "iop/shadhi/highlights",
    # tone-mapping controls via filmic
    "filmic_contrast": "iop/filmicrgb/contrast",
    "whites": "iop/filmicrgb/white relative exposure",
    "blacks": "iop/filmicrgb/black relative exposure",
}

# Slider ranges used to convert darktable's normalized readback into real units.
CONTROL_RANGES: dict[str, tuple[float, float]] = {
    "brightness": (-3.0, 4.0),
    "exposure": (-3.0, 4.0),
}

MODULES: dict[str, str] = {
    "denoise": "denoiseprofile",
    "color_calibration": "channelmixerrgb",
    "shadows_highlights": "shadhi",
    "color_balance": "colorbalancergb",
    "sigmoid": "sigmoid",
    "filmic": "filmicrgb",
    "exposure": "exposure",
}
WHITE_BALANCE_MODES = {"as_shot": "as shot", "camera_reference": "camera reference"}

RECIPES: dict[str, list[dict[str, object]]] = {
    "night_lights": [
        {"module": "color_calibration", "enabled": False},
        {"module": "denoise", "enabled": True},
        {"control": "global_vibrance", "value": 15},
        {"control": "shadows", "value": 10},
        {"control": "highlights", "value": -15},
        {"control": "exposure", "value": 1.2},
    ],
    "indoor_gym": [
        {"module": "color_calibration", "enabled": False},
        {"white_balance": "as_shot"},
        {"module": "denoise", "enabled": True},
        {"control": "global_vibrance", "value": 10},
        {"control": "shadows", "value": 15},
        {"control": "highlights", "value": -20},
        {"control": "exposure", "value": 0.5},
    ],
}

# Directions accepted by `adjust`.
DIRECTIONS = {"up", "down"}

# Organizing metadata vocabularies (validated live).
COLOR_LABELS = {"red", "yellow", "green", "blue", "purple"}
METADATA_FIELDS = {"title", "creator", "publisher", "rights", "description"}
EXPORT_FORMATS = {"jpeg", "jpg", "png", "tiff"}

# Semantic "looks": one word -> a sequence of (control, direction, amount) nudges.
# This is the convenience layer so the user can say "moodier" and get a coherent multi-control move.
LOOKS: dict[str, list[tuple[str, str, int]]] = {
    "warmer": [("warmth", "up", 3)],
    "cooler": [("warmth", "down", 3)],
    "brighter": [("brightness", "up", 3)],
    "darker": [("brightness", "down", 3)],
    "punchy": [("contrast", "up", 3), ("vibrance", "up", 2)],
    "vivid": [("vibrance", "up", 4), ("saturation", "up", 2)],
    "muted": [("contrast", "down", 2), ("saturation", "down", 3)],
    "faded": [("contrast", "down", 3), ("saturation", "down", 2), ("blacks", "up", 2)],
    "moody": [
        ("warmth", "down", 2), ("brightness", "down", 2), ("saturation", "down", 2),
        ("contrast", "up", 2), ("shadows", "down", 2),
    ],
    "golden": [("warmth", "up", 3), ("vibrance", "up", 2), ("highlights", "up", 1)],
    "cinematic": [
        ("warmth", "down", 2), ("filmic_contrast", "up", 2),
        ("saturation", "down", 1), ("shadows", "down", 2),
    ],
    "soft": [("contrast", "down", 2), ("highlights", "down", 1), ("shadows", "up", 1)],
}

# Starter styles built from the live pipeline (name -> nudge sequence). Running `build_starter_styles`
# applies each sequence to a photo and saves it as a reusable "MCP - <name>" style, so Claude has
# richer looks to apply without hand-authoring darktable's style format.
STARTER_STYLES: dict[str, list[tuple[str, str, int]]] = {
    "Warm Punch": [("warmth", "up", 3), ("contrast", "up", 3), ("vibrance", "up", 3)],
    "Golden Hour": LOOKS["golden"],
    "Moody": LOOKS["moody"],
    "Vivid Pop": LOOKS["vivid"],
    "Faded Film": LOOKS["faded"],
    "Cinematic": LOOKS["cinematic"],
}

# Additional community/agent-designed style recipes are merged in from extra_styles if present.
try:
    from .extra_styles import EXTRA_STYLES

    STARTER_STYLES = {**STARTER_STYLES, **EXTRA_STYLES}
except ImportError:  # optional module
    pass

INTENT_GUIDE = """\
# darktable live-edit guide (for Claude)

You control a live darktable darkroom. Edits appear on screen as you make them. Prefer exact values
with `set_control` or `apply_recipe`; use nudges only for small follow-up changes.

## Two ways to edit
- `apply_look(look)` — a one-word semantic move that nudges several controls together. Best first
  step for a vibe: warmer, cooler, brighter, darker, punchy, vivid, muted, faded, moody, golden,
  cinematic, soft.
- `adjust(control, direction, amount)` — fine-tune a single control after the user reacts.
- `set_control(control, value)` — set an exact value in the control's real units.
- `apply_recipe(name_or_steps)` — apply `night_lights`, `indoor_gym`, or explicit exact steps.

## Single controls (adjust)
- brightness / exposure — overall lightness. up = brighter.
- warmth / temperature — white balance warmth. up = warmer, down = cooler.
- tint — green/magenta balance. up = more magenta.
- contrast — tonal contrast (color balance). up = punchier.
- filmic_contrast — contrast via the tone mapper; a more cinematic contrast.
- saturation — overall color intensity (subtle). up = more colorful.
- vibrance — stronger color boost (velvia). up = vivid, punchy color.
- shadows — lift/lower the dark tones. up = brighter shadows (opens them up).
- highlights — lift/lower the bright tones. down = tames blown highlights.
- whites / blacks — the white/black points via filmic (advanced; small nudges).

`amount` is a relative step, 1 (tiny) to 10 (large). Default 3 for a first move; smaller for
fine-tuning.

## Seeing the result
- `get_preview` renders the current edit to an image you can actually look at. Use it to close the
  loop: make a change, call `get_preview`, judge it, then decide the next nudge — rather than
  editing blind. Especially call it before telling the user something looks a certain way.

## Local edits: masks and retouch
Coordinates are fractions of the image `get_preview` returns: x 0 = left, 1 = right; y 0 = top,
1 = bottom. Sizes (radius, feather) are fractions of the image width. Look at a fresh preview
before placing anything, and again afterwards to confirm it landed.
- Workflow: `get_preview(grid=true)` and read positions off the labelled lines; then zoom with
  `get_preview(grid=true, region=[x0, y0, x1, y1])` to hunt for small defects and to place small
  shapes (the labels stay in full-photo coordinates, so pass them straight to the tools); place
  the mask or spots; finally `get_preview(show_masks=true)` outlines every mask and spot with its
  module name (heal/clone spots show their source) so you can check it before telling the user.
- `add_mask(module, shapes)` restricts one module to drawn shapes. The module has to be part of the
  edit first, so the order is: set the control (e.g. `set_control("exposure", 0.7)`), then mask it.
  The control then applies only inside the shapes (`invert=true`: only outside).
  - Darken or cool a sky: gradient `{"type": "gradient", "x": 0.5, "y": <horizon>, "rotation": 90}`
    covers everything above the line. `rotation` 270 covers the foreground instead.
  - Brighten a face or subject: an ellipse over it with a generous `feather` (0.05-0.1) so the edge
    does not show. Hard edges (feather near 0) are almost never what you want.
  - Irregular area: a `polygon` of 4-12 points traced around it. Straight edges suit buildings and
    horizons; add `"smooth": true` for a curve through the points, which suits people, animals,
    hair, clouds and anything rounded (put a point at every bend, and a few on long stretches).
  - A module instance carries one mask. A second `add_mask` on the same instance adds shapes to it
    (`"combine": "difference"` cuts a shape out); `replace=true` starts over.
  - Two local jobs with the same module ("brighten the face AND darken the sky"): make a second
    instance. `set_control("exposure", 0.5)`, `add_mask("exposure", [face])`, then
    `add_module_instance("exposure", settings={"exposure": -0.7})` returns `instance: 1`, and
    `add_mask("exposure", [sky], instance=1)` masks that one. Every mask and blend tool
    (`add_mask`, `add_parametric_mask`, `set_blend`, `clear_mask`) takes `instance=` (0 is the module
    itself) and so does `set_control` (`set_control("exposure", -1.0, instance=1)`). The new instance
    starts as a copy of the first one with no mask, so mask it right away or it affects the whole
    photo. `list_masks` shows each instance; `remove_module_instance` switches one off. `adjust`,
    `apply_look` and recipes know only one instance of a module, so finish those before adding
    instances. Instances run one after the other, so where two masks overlap both effects apply.
- `retouch(spots)` removes small defects. Use `heal` for skin, sky and dust (it matches tone);
  `clone` when an exact copy is needed. Radius slightly larger than the defect. Give
  `source_x`/`source_y` in a clean area of similar texture nearby; the default is just beside the
  spot. Several spots in one call is cheaper than one call each.
- `set_blend(module, opacity=..)` mixes a module's effect in at 0-100%: the easy way to say "a bit
  less", "half as strong" or "subtle" about an effect that is already on, without redoing its control.
  It needs no mask. `blend_mode` ("multiply", "screen", "overlay", "softlight", ...) changes how the
  effect combines with the photo; scene-referred modules (exposure, color balance rgb, sigmoid)
  offer only normal/multiply/difference/average/addition/subtract, and unavailable modes are refused.
  After a mask exists, `mask_blur` (px) softens its edge, `mask_feather` (px) softens it along the
  photo's edges, `mask_contrast`/`mask_brightness` (-100..100) harden/soften or grow/shrink it.
- `add_parametric_mask(module, channel, low, high)` limits a module by tone or colour instead of by
  position, so it follows the picture itself. Prefer it to a drawn mask when the request names a
  tone or colour rather than a place: "lift the shadows" = luminance 0-35, "recover the highlights" =
  luminance 70-100, "boost only the greens" = hue 90-150, "warm the skin" = hue 15-45,
  "saturate only the dull colours" = chroma 0-30. Prefer a drawn mask when it names a place ("the
  left side", "his face"). Use both together for "the shadows in the lower half": the module then
  affects only what is inside the shapes AND inside the range. For a hue range that must exclude
  greys add a second call with `channel="chroma", low=10, high=100`. Keep `soft` at its default or
  larger; hard edges show.
- `list_masks` shows what is in place (shapes, opacity, blend mode, tone/colour ranges);
  `clear_mask(module)` removes a mask (`kind="drawn"` or `"parametric"` removes just that part;
  `clear_mask("retouch")` removes all spots).
- If a result includes `warnings` (rotate/perspective or lens correction active), positions are
  approximate: verify with `get_preview` and adjust.

## Organizing photos (not editing)
Beyond editing, you can manage the library. These act on the current darkroom photo by default;
pass `all_selected=true` to act on the whole lighttable selection (see `get_selection`).
- `set_rating(-1..5)` — reject (-1) or 0-5 stars. `get_labels` reads rating + color labels.
- `set_color_label(color, on)` — red/yellow/green/blue/purple flags for sorting.
- `add_tag(tag)` / `remove_tag(tag)` / `get_tags` — keyword tags (created on demand).
- `set_metadata(field, value)` / `get_metadata` — title/creator/publisher/rights/description,
  plus read-only EXIF (camera, lens, ISO, aperture, shutter, focal length, capture time) and state
  (id, folder, raw?, size, edited?).
- `list_collection` — the photos in the active lighttable filter. `import_images(path)` — add
  files/folders. `export_image(path, format, max_size)` — write the edited photo to a real
  JPEG/PNG/TIFF.
- Finding photos: `search_images(...)` answers "which photos are ...?" — by filename, folder,
  rating, color label, tag, camera, lens, ISO, focal length, date or edited/untouched — and returns
  ids with their EXIF; `truncated` means more matched. `list_folders` lists the film rolls.
  `set_collection(rules)` makes the lighttable show a filtered set (folder, tag, rating, color
  label, camera, lens, ISO, date, filename; and/or/except); `set_collection(reset=true)` shows
  everything again. Check it with `list_collection`, then use `all_selected=true` tools.
- Same filename in several folders, or virtual copies? `open_in_darkroom(query)` reports
  `match_count` and `other_candidates`; open the exact one with `open_in_darkroom(image_id=...)`
  (or narrow with `folder=`). `copy_edit` refuses an ambiguous source and lists `candidates`;
  repeat with `from_image_id`.
- `duplicate_image` — a virtual copy; `with_edit=true` keeps the current edit (try an A/B variant
  without losing the original), and the result's `new_id` opens with `open_in_darkroom(image_id=)`.
- `group_images(action, image_ids)` — "group"/"ungroup"/"set_leader"/"get" for bursts and brackets.
- `set_location(lat, lon, elevation)` — geotag the photo.
- Styles: `apply_style(name, all_selected=true)` batches a look across the selection.
  `import_style(path)` loads a downloaded .dtstyle (including LUT-based looks); `export_style`
  saves one; `delete_style` removes one.
- `copy_edit(from_query, all_selected)` — copy the entire edit from one photo onto the current
  photo or the whole selection. Great for applying one good edit to a burst of similar shots.

## Workflow tips
- Call `open_in_darkroom` first so the user sees the photo. Confirm with `get_current_image`.
- For holiday or light displays, turn color calibration off. At night keep shadow lift near 10 and
  enable denoise. For indoor gyms, tungsten, or LED lighting, turn color calibration off and set
  white balance to `as_shot`.
- After edits, always call `get_preview` to check the result.
- Start with `apply_look` for the overall vibe, call `get_preview` to check, then `adjust` to taste.
- Prefer a saved style as a fast starting point: `list_styles` then `apply_style` (styles named
  "MCP - ..." are the starter pack). Fine-tune with nudges afterward.
- If the user likes the result, offer `create_style_from_current` to save it.
- `reset_current` discards all edits — use it to start over.
"""
