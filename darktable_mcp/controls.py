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
    # detail and finishing
    "local_contrast": "iop/bilat/detail",
    "sharpen": "iop/sharpen/amount",
    "sharpen_radius": "iop/sharpen/radius",
    "dehaze": "iop/hazeremoval/strength",
    "vignette": "iop/vignette/brightness",
    "vignette_start": "iop/vignette/fall-off start",
    "vignette_falloff": "iop/vignette/fall-off radius",
    "grain": "iop/grain/strength",
    "grain_size": "iop/grain/coarseness",
    "denoise_strength": "iop/denoiseprofile/strength",
    "ca_strength": "iop/cacorrectrgb/strength",
    "highlight_clip": "iop/highlights/clipping threshold",
    # agx and sigmoid tone mappers (pick one tone mapper per photo)
    "agx_contrast": "iop/agx/curve/contrast",
    "agx_slope": "iop/agx/look/slope",
    "agx_lift": "iop/agx/look/lift",
    "agx_brightness": "iop/agx/look/brightness",
    "agx_saturation": "iop/agx/look/saturation",
    "agx_white": "iop/agx/white relative exposure",
    "agx_black": "iop/agx/black relative exposure",
    "sigmoid_skew": "iop/sigmoid/skew",
    "sigmoid_white": "iop/sigmoid/target white",
    "sigmoid_black": "iop/sigmoid/target black",
    # more color balance rgb
    "chroma": "iop/colorbalancergb/global chroma",
    "brilliance": "iop/colorbalancergb/global brilliance",
    "hue_shift": "iop/colorbalancergb/hue shift",
    "saturation_shadows": "iop/colorbalancergb/saturation/shadows",
    "saturation_midtones": "iop/colorbalancergb/saturation/mid-tones",
    "saturation_highlights": "iop/colorbalancergb/saturation/highlights",
    "brilliance_shadows": "iop/colorbalancergb/brilliance/shadows",
    "brilliance_midtones": "iop/colorbalancergb/brilliance/mid-tones",
    "brilliance_highlights": "iop/colorbalancergb/brilliance/highlights",
    # tone equalizer: nine exposure bands (the mask exposure each one acts on), then the mask settings
    "tone_blacks": "iop/toneequal/simple/-8 EV",
    "tone_deep_shadows": "iop/toneequal/simple/-7 EV",
    "tone_shadows": "iop/toneequal/simple/-6 EV",
    "tone_light_shadows": "iop/toneequal/simple/-5 EV",
    "tone_midtones": "iop/toneequal/simple/-4 EV",
    "tone_dark_highlights": "iop/toneequal/simple/-3 EV",
    "tone_highlights": "iop/toneequal/simple/-2 EV",
    "tone_whites": "iop/toneequal/simple/-1 EV",
    "tone_speculars": "iop/toneequal/simple/+0 EV",
    "tone_mask_exposure": "iop/toneequal/mask exposure compensation",
    "tone_mask_contrast": "iop/toneequal/mask contrast compensation",
    "tone_smoothing": "iop/toneequal/smoothing diameter",
    "tone_feathering": "iop/toneequal/edges refinement@<feathering",
    # color equalizer options (the per-hue sliders are driven by the `color_equalizer` tool)
    "color_white_level": "iop/colorequal/white level",
    "color_hue_curve": "iop/colorequal/hue curve",
    "color_threshold": "iop/colorequal/saturation threshold",
    "color_contrast": "iop/colorequal/contrast",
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
    "local_contrast": "bilat",
    "sharpen": "sharpen",
    "dehaze": "hazeremoval",
    "vignette": "vignette",
    "grain": "grain",
    "agx": "agx",
    "tone_equalizer": "toneequal",
    "color_equalizer": "colorequal",
}

# Tone equalizer: the nine bands in order, with the exposure (EV below white, in the module's mask) each
# one is centred on. `tone_equalizer` drives three named zones that fall off smoothly over these bands.
TONE_BANDS: tuple[str, ...] = (
    "tone_blacks", "tone_deep_shadows", "tone_shadows", "tone_light_shadows", "tone_midtones",
    "tone_dark_highlights", "tone_highlights", "tone_whites", "tone_speculars",
)
TONE_BAND_EV: tuple[float, ...] = (-8.0, -7.0, -6.0, -5.0, -4.0, -3.0, -2.0, -1.0, 0.0)
# Zone centres on the mask scale: darktable's own auto-fit spreads 90% of a photo's tones over -7..-1 EV
# with the middle at -4, so these are the dark end, the middle and the bright end of a fitted photo.
TONE_ZONES: dict[str, float] = {"shadows": -7.0, "midtones": -4.0, "highlights": -1.0}
TONE_ZONE_SPAN = 3.0   # a zone fades out linearly over this many EV; the outer two stay full beyond their centre
TONE_BAND_LIMIT = 2.0  # each band slider is limited to +-2 EV
# Measured on real photos (JPEG test images fitted with darktable's own wands, 0.5 to 2 EV in each range): the
# tone a pixel ends up at rises more slowly than the plain band-to-band change suggests, by about this factor
# (1.7 to 2.8 observed; the larger end is lifting shadows or lowering midtones), and by a further factor
# 2**(mask contrast in EV). An estimate: tones inverted from about 1.0 and came close to it from about 0.9.
TONE_SLOPE_FACTOR = 2.3

# Colour equalizer hues (the nodes of the module) and a few plain-language names for them.
COLOR_HUES: tuple[str, ...] = ("red", "orange", "yellow", "green", "cyan", "blue", "lavender", "magenta")
COLOR_ALIASES: dict[str, str] = {
    "skin": "orange", "sky": "blue", "foliage": "green", "grass": "green", "teal": "cyan",
    "purple": "lavender", "violet": "lavender", "pink": "magenta",
}


def tone_zone_weights(ev: float) -> dict[str, float]:
    """How much each named zone drives the band centred on `ev`: linear fades between the zone centres
    (3 EV apart) that add up to exactly 1 everywhere, with the darkest zone full below its centre and the
    brightest full above its own, so equal zone values give a flat curve."""
    names = list(TONE_ZONES)
    weights = {}
    for index, (zone, centre) in enumerate(TONE_ZONES.items()):
        weight = max(0.0, 1.0 - abs(ev - centre) / TONE_ZONE_SPAN)
        if (index == 0 and ev <= centre) or (index == len(names) - 1 and ev >= centre):
            weight = 1.0
        weights[zone] = weight
    return weights


def tone_band_values(zones: dict[str, float]) -> list[float]:
    """The nine band values (EV) for the given zone values (missing zones count as 0)."""
    values = []
    for ev in TONE_BAND_EV:
        weights = tone_zone_weights(ev)
        values.append(sum(weights[zone] * float(zones.get(zone, 0.0)) for zone in TONE_ZONES))
    return values


def tone_curve_drop(values: list[float]) -> float:
    """The steepest fall of the correction from one band to the next brighter one (EV per EV).
    The correction is a gain in EV, so a fall of 1 or more means tones swap order."""
    return max([a - b for a, b in zip(values, values[1:])] + [0.0])


def tone_steepness(values: list[float], mask_contrast_ev: float = 0.0) -> float:
    """Estimated fall of the correction per EV of the PHOTO (not of the mask scale), allowing for the
    measured extra steepness of darktable's curve and for the mask contrast spreading the photo's tones
    over more of the scale. 1 or more means tones in that range stop rising or swap order."""
    return tone_curve_drop(values) * TONE_SLOPE_FACTOR * 2.0 ** mask_contrast_ev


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
    "crisp": [("local_contrast", "up", 8), ("sharpen", "up", 10), ("contrast", "up", 1)],
    "grainy": [("grain", "up", 10)],
    "vignetted": [("vignette", "down", 5)],
    "film": [("grain", "up", 6), ("vignette", "down", 3), ("saturation", "down", 1), ("contrast", "up", 1)],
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

## Playbooks
Before a local edit (mask, retouch, crop/straighten, extra module instance, batch copy) call
`list_playbooks`, then `get_playbook(name)` for the matching workflow (start with `local-edit-basics`).

## Two ways to edit
- `apply_look(look)` — a one-word semantic move that nudges several controls together. Best first
  step for a vibe: warmer, cooler, brighter, darker, punchy, vivid, muted, faded, moody, golden,
  cinematic, soft, crisp, grainy, vignetted, film.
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
- global_vibrance — color balance rgb vibrance: boosts the dull colors more than the vivid ones.
- chroma — overall colorfulness at the same lightness (color balance rgb). brilliance — lightness
  of the colors themselves. hue_shift — rotate all hues (degrees).
- saturation_shadows / saturation_midtones / saturation_highlights and brilliance_shadows /
  brilliance_midtones / brilliance_highlights — the same two moves, limited to one tonal range
  (e.g. brilliance_shadows up opens the shadows without touching the highlights).
- local_contrast — midtone detail and texture ("clarity"). up = crisper. sharpen / sharpen_radius
  — amount and radius of sharpening (sharpen is a gentle step; use `set_control` for more).
- dehaze — haze removal strength. up = clearer, more contrasty distance; negative adds haze.
- vignette — corner brightness. down = darker corners, up = lighter. vignette_start = how far
  from the centre it begins (smaller = bigger effect), vignette_falloff = how soft the edge is.
- grain — film grain strength. grain_size — grain coarseness (darktable's own slider).
- denoise_strength — noise reduction strength of the denoise (profiled) module. Works best on raw
  photos; the effect is slight on JPEGs.
- sigmoid_contrast, sigmoid_skew, sigmoid_white, sigmoid_black — the sigmoid tone mapper.
  agx_contrast (the curve), agx_slope / agx_lift / agx_brightness / agx_saturation (its "look") and
  agx_white / agx_black (its exposure range; agx_white alone has a subtle effect) — the agx tone
  mapper. A photo should use ONE tone mapper (filmic, sigmoid or agx): enabling a second one stacks
  on top of the first; turn the other off with `set_module`.
- ca_strength — chromatic aberration (colored edge fringes) correction strength.
- highlight_clip — the highlight reconstruction module's clipping threshold. Raw photos only: on a
  JPEG/PNG it is refused.
- tone_blacks, tone_deep_shadows, tone_shadows, tone_light_shadows, tone_midtones,
  tone_dark_highlights, tone_highlights, tone_whites, tone_speculars — the nine bands of the tone
  equalizer (-8, -7, ... 0 EV: darkest to brightest tones); up = brighter. Prefer the
  `tone_equalizer` tool, which sets neighbouring bands together. tone_mask_exposure /
  tone_mask_contrast place its brightness map (see "Tone and colour by range"); tone_smoothing,
  tone_feathering shape the map.
- color_white_level, color_hue_curve, color_threshold, color_contrast — options of the color
  equalizer. The per-hue moves are the `color_equalizer` tool.

`amount` is a relative step, 1 (tiny) to 10 (large). Default 3 for a first move; smaller for
fine-tuning. Step sizes differ per control (sharpen, dehaze and vignette move in very small steps):
for those, prefer `set_control` with an exact value.

## Exact values (set_control)
Real units, as darktable's sliders show them (a value past the slider's limit is clamped and the
reply says `clamped`). Defaults in brackets.
- local_contrast -1..4 [0.25]; sharpen 0..2 [0.5]; sharpen_radius 0..99 [2]; dehaze -1..1 [0.2];
  denoise_strength 0.001..1000 [1].
- vignette -1..1 [-0.5]; vignette_start 0..200 [80]; vignette_falloff 0..200 [50].
- grain 0..100 [25]; grain_size 0.1..30 [7.5, about ISO 1600].
- chroma, brilliance and the saturation_* / brilliance_* range controls -1..1 [0]; hue_shift
  -180..180 degrees [0]; global_vibrance, contrast -1..1 [0].
- sigmoid_contrast 0.1..10 [1.5]; sigmoid_skew -1..1 [0]; sigmoid_white 20..1600 [100];
  sigmoid_black 0..15 [0.0152].
- agx_contrast 0.1..10 [3]; agx_slope 0..10 [1]; agx_lift -1..1 [0]; agx_brightness 0..100 [1];
  agx_saturation 0..10 [1]; agx_white 0.1..20 [6.5]; agx_black -20..-0.1 [-10].
- ca_strength 0..4 [0.5]; highlight_clip 0..2 [1].
- tone_blacks ... tone_speculars -2..2 EV [0]; tone_mask_exposure -4..4 EV and tone_mask_contrast
  -2..2 EV [0] (the sliders accept more, but darktable's own fit stays inside these).

## Tone and colour by range
Three ways to change only part of the tones, and when to use which:
- `shadows` / `highlights` (shadows and highlights module): quick and gentle, no setup. Use for a
  first lift or tame.
- `tone_equalizer(shadows, midtones, highlights)` (EV, -2..2 each): changes tones by brightness
  wherever they are in the picture and keeps local contrast. Every call sets all three ranges (an
  omitted one returns to 0). The ranges fade into each other over about 3 EV; `shadows` also covers
  the very darkest bands and `highlights` the very brightest. For one band use `set_control` with
  the band name: tone_blacks (-8 EV), tone_deep_shadows (-7), tone_shadows (-6),
  tone_light_shadows (-5), tone_midtones (-4), tone_dark_highlights (-3), tone_highlights (-2),
  tone_whites (-1), tone_speculars (0 EV). Lifting one range far above its neighbour squeezes the
  tones between them: the tool refuses that and warns when close.
- `add_parametric_mask` (a luminosity mask on another module): when the change must be a different
  module (colour grading, blur, sharpening) limited to a tonal range, or limited by colour.

The tone equalizer's bands act on a brightness map of the photo, which must cover the scale from
-8 EV (black) to 0 EV (white) with the middle near -4 EV. If it does not, the bands do nothing where
the photo has no tones: highlights on a bright photo, shadows on a dark one. `tone_equalizer` fits
the map first by default (`auto_mask=true`, about 10 s) using darktable's own auto-adjust; the reply
shows `tone_mask_exposure` and `tone_mask_contrast` as fitted (measured: a bright test image
-3.0 EV / +1.6 EV, a dark one +3.1 / +1.0, a raw about -1.5 / +0.3). Tell the map is off when both
read 0 while the photo is clearly dark or bright, or when a band you moved changes nothing on a
fresh `get_preview`. Fix it by calling `tone_equalizer` again with auto_mask on, or by setting
tone_mask_exposure (negative for a bright photo, positive for a dark one) and tone_mask_contrast
(positive when the tones are bunched together) yourself.

Colour by hue: `color_equalizer(hue, saturation, brightness, hue_shift)` changes one of eight hues
(red, orange, yellow, green, cyan, blue, lavender, magenta; skin = orange, sky = blue, foliage and
grass = green, teal = cyan, purple = lavender). saturation and brightness are percent changes
(-100..100 on darktable's scale, 0 = unchanged), hue_shift is degrees (-180..180; positive turns the
colour towards the next one in that list). The percent is not a percent of the colour's chroma: on
saturated colours -50 can take most of it away (measured: green -80%, blue -30..-60%), so start with
about half of what you want. Use it instead of `saturation` / `vibrance` when only one colour should
change. The next hue on each side moves a good part of the way too (green -50 also dims cyan by about a
third), hues further away barely at all, greys not at all: look at `get_preview`. For a colour limited
by place, use a hue-based parametric mask instead.

Demosaic: `demosaic(method)` chooses how a raw's sensor data becomes pixels ("RCD" default, "AMaZE"
for most fine detail, "LMMSE" for noisy high-ISO photos, "VNG4" against maze patterns). It only
shows at 100%; leave it alone unless fine detail has artefacts.
Levels: `rgb_levels(black, grey, white, channel)` sets black, grey and white points, for all channels
or one (a flat, hazy photo: raise black a little, lower white; a cast: one channel).
Colour by zone: `color_zones(select_by, saturation, lightness, hue_shift, width)` does the same kind
of change with a chosen width and for several colours at once (`saturation=[["sky", 30]]`,
`width=30` degrees leaves the neighbouring colours alone), and it can pick its zones by brightness or
by colourfulness instead of by colour: `select_by="lightness", saturation=[[0, -80]], width=25` for
colourless shadows, `select_by="chroma", saturation=[[90, -40]], width=40` to tame only the loudest
colours. Saturation is a true percent of the colour there, lightness is in EV, hue_shift in degrees.

darktable can ignore a slider change made right after `get_preview` (measured on a JPEG: within about a
second; on a raw photo it is longer and was not timed). `tone_equalizer` and `color_equalizer` check
and repeat; with `set_control` on these modules, wait a moment after `get_preview`, and set it again if
the next preview shows no change.

## Seeing the result
- `get_preview` renders the current edit to an image you can actually look at. Use it to close the
  loop: make a change, call `get_preview`, judge it, then decide the next nudge — rather than
  editing blind. Especially call it before telling the user something looks a certain way.
- `measure_photo` gives numbers for what a small preview hides: luminance percentiles, the share of
  clipped highlights and shadows, and the luminance / hue / chroma at chosen `points` or inside
  `regions` (in the units `add_parametric_mask` takes). Use it to decide how far to go and to
  confirm a change did what was meant, e.g. before export: no clipped highlights. When the numbers
  are for a parametric mask, pass `as_seen_by="<the masked module>"`: a mask looks at its module's
  input, which on a raw differs from the finished picture.
- `tone_curve([[input, output], ...])` shapes tones with a curve (lightness 0-100): an S-curve with
  a chosen pivot, opening only the deep shadows, taming only the top highlights, matte blacks. Use
  it when one slider cannot do it; take the inputs from `measure_photo` percentiles. Its `a=` and
  `b=` curves do the same for colour (Lab axes, -128..128, 0 = grey; a: green to magenta, b: blue
  to yellow): strengthen or mute one side of an axis, or shift everything for a cast.
- `rgb_curve(red=..., green=..., blue=...)` gives each colour channel its own curve (0-100, middle
  grey at 50): tint only the shadows or only the highlights, split toning, a cast that sits in one
  tonal range. Raising a channel adds its colour, lowering adds the opposite (red/cyan,
  green/magenta, blue/yellow). Small moves (3-10). For an overall cast use the white balance tools.
  `rgb_curve(all_channels=...)` is one curve for all three channels instead (contrast or brightness
  on the colour channels, with `preserve_colors` choosing how colours are kept).
- `lens_correction()` tells which camera and lens the lens correction uses and whether darktable has
  data for them; when the photo does not name its lens, `lens_correction(find="...")` searches the
  lens database and `lens_correction(lens="<exact name>")` chooses one. `show_effect("lens")`
  confirms that it corrects something.
- Black-and-white: `channel_mixer(grey=[from_red, from_green, from_blue])` with the weights chosen
  like a coloured filter (more red and less blue for a dark sky, more green for light foliage);
  `grey=[0, 0, 0]` returns to colour. Its `red` / `green` / `blue` rows mix or swap the colour
  channels; `colorfulness=[0.2, 0.2, 0.2]` strengthens colours without touching greys and
  `brightness=[0, 0, -0.2]` darkens the blue-heavy parts most (0.05-0.3 is plenty for both).
- A film or cinema look from a LUT file: `apply_lut()` lists the files in darktable's LUT folder,
  `apply_lut(file="...")` applies one; soften it with `set_blend("lut3d", opacity=...)`. Do the
  exposure and white balance first: a look is made for a normally exposed, neutral picture.
- A border or mat as the very last step: `add_frame(size_percent=8)` (white), `color="black"`,
  `aspect="1:1"` for a square canvas. It changes the picture's size, so do masks and crops first.
- A signature or copyright line: `add_watermark(text="© 2026 Name", position="bottom right",
  size_percent=15, color="white", opacity=50)`; `shadow=true` when the background is mixed.
- Beyond the everyday controls above, EVERY darktable module with sliders is drivable: `list_modules`
  (optionally `search="blur"`), then `describe_module("<module>")` for its settings and ranges, then
  `set_module_params("<module>", {"<setting>": value})`. Use this for bloom, soften, split-toning,
  monochrome, graduated density, diffuse or sharpen, blurs, censorize, color calibration,
  highlight reconstruction, hot pixels, lens correction (`set_module("lens", true)`) and the rest.
  A setting marked `only_when` exists only in one mode of its module: give the setting that reveals
  it in the same call, e.g. `set_module_params("local contrast", {"mode": "local laplacian filter",
  "highlights": 1.2})` or `set_module_params("highlights", {"method": "segmentation based", "combine": 4})`.
- `show_effect("<module>")` shows where that module changes the picture (yellow tint) and how much,
  in numbers: the check for any mask, above all tone and colour masks, which have no outline.
- To judge whether an edit helped, look at `compare_preview` (left: before, right: after) instead
  of remembering the old picture. `against="original"` shows the untouched photo; zoom both halves
  with `region=[x0, y0, x1, y1]` to check a detail.
- Before a risky experiment (a strong look, a big mask) call `mark_checkpoint("name")`. If the
  result is worse, `restore_checkpoint("name")` puts the edit back; `compare_preview(
  against="checkpoint")` shows what changed since. There is no step-by-step undo: checkpoints are
  the way back, so mark one before you start rather than after it goes wrong.

## Crop and straighten
Do these first, before masks and retouch: they change what the picture's coordinates mean.
- `straighten(degrees)` levels a tilted horizon, -10 to 10. Positive turns the picture
  counter-clockwise on screen, so use it when the horizon runs downhill to the right (the right
  side rises); negative when it runs uphill. Judge the tilt on a `get_preview` first. By default
  the empty corners are cropped away (`crop_to_fit=false` keeps them), so the picture gets a little
  tighter. `straighten(0)` removes it. Photos that already have perspective correction are refused.
- `crop(left, top, right, bottom)` keeps the box given as fractions of the WHOLE photo as it
  currently looks (0,0 = top-left corner, 1,1 = bottom-right). The numbers always refer to the full
  frame, so a second `crop` replaces the first. `crop(0, 0, 1, 1)` removes the crop.
- `crop(0, 0, 1, 1, aspect="4:5")` is the quick way to a standard shape: the largest centred box of
  that proportion ("3:2", "1:1", "16:9"; "2:3" is portrait; "original" keeps the photo's own).
  Give a smaller box plus `aspect` to keep a subject: `crop(0.3, 0, 1, 1, "1:1")` is the largest
  square in the right 70%.
- Always `get_preview` afterwards. Existing masks and retouch spots stay on the same picture
  content when you crop or straighten, and `list_masks` reports them where they now appear. Masks
  and retouch placed after a `straighten` land where you ask on the straightened picture.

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
- If a result includes `warnings` (perspective correction, lens correction or similar active),
  positions are approximate: verify with `get_preview` and adjust. A plain `straighten` needs none.

## Organizing photos (not editing)
Beyond editing, you can manage the library. These act on the current darkroom photo by default;
pass `all_selected=true` to act on the whole lighttable selection (choose it with `select_images`,
read it with `get_selection`). `export_images(folder, ...)` exports the selection or a list of ids.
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
- `get_edit(image_id)` — what a photo's edit consists of (modules, masks, which were applied
  automatically). Call it on the source before copying part of an edit.
- `copy_modules(from_query | from_image_id, modules, all_selected, include_masks)` — copy only the
  named modules (e.g. `["color_balance", "exposure"]`) onto the current photo or the selection and
  leave the rest of the target's edit alone. Drawn masks and retouch spots come along; they keep
  their place on same-size frames of a burst, and a `warnings` entry says when the frames differ.
- `copy_modules(["exposure"])` also copies the source's enabled extra instances of `exposure`
  (with their masks) as NEW instances on the target; the target's own extra instances are kept.
  `"exposure:1"` copies just that instance and replaces the target's instance 1; `get_edit` rows
  carry the `selector` to use.
- `copy_modules` refuses `rawprepare`/`demosaic`/`colorin`/`colorout`/`gamma` unless
  `allow_technical=true`.
  With `all_selected=true` check `results` for each photo, then `get_preview` on one of them.
- To copy "the grade but not the retouch": `get_edit` the source, then name only the grade modules.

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
