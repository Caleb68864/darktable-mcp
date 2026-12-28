"""Playbooks: step-by-step editing workflows for a model that has to choose between many tools.

Each playbook names the exact tools and argument patterns, says what to look at after each step,
gives starting values and ranges, and lists the usual mistakes. They are served by the
`list_playbooks` / `get_playbook` tools, as MCP prompts, and indexed in `skills/darktable-editing/SKILL.md`.

Conventions the tests in `tests/test_playbooks.py` rely on (so a playbook cannot go stale):
- every tool is written as a call in backticks, e.g. `add_mask("exposure", [...])`; the call must be a
  registered tool, use only parameters it has, and name only controls, modules and looks that exist;
- shapes written out in full are checked against the real shape validators;
- other backticked words must be a tool, control, module, look, parameter or a name the code really uses.
"""

from __future__ import annotations

from dataclasses import dataclass

# Tools that another change adds; playbooks may mention them as an OPTIONAL alternative step, so the
# tests allow them to be missing (every playbook must work without them) but check calls when present.
OPTIONAL_TOOLS: frozenset[str] = frozenset()

SERVER_INSTRUCTIONS = (
    "darktable-mcp drives a live darktable session. Before any local edit (mask, retouch, crop, "
    "straighten, extra module instance, batch copy) call `list_playbooks` and read the matching "
    "`get_playbook(name)`: it gives the exact tool sequence, starting values and common mistakes. "
    "`darktable_guide` translates plain-language requests into controls."
)


@dataclass(frozen=True)
class Playbook:
    name: str
    use_when: str
    body: str


_LOCAL_EDIT_BASICS = """\
The core loop for any masked (local) edit: look, place, confirm, judge, adjust. The other playbooks
build on it.

## Steps
1. `open_in_darkroom("photo.jpg")`, then `mark_checkpoint("before local edit")`. There is no undo;
   the checkpoint is the way back.
2. `get_preview(grid=true)`. Read the picture against the labelled lines (every 0.1; x labels along
   the top, y labels down the left). Write down the target's centre and its left, right, top and
   bottom edges as fractions. Never guess a position without the grid.
3. Small target? Zoom in: `get_preview(grid=true, region=[0.4, 0.5, 0.6, 0.9])` (each side of the
   region at least 0.02). The labels stay in FULL-photo coordinates, so pass what you read straight
   to the tools.
4. Choose the mask type (next section). Put the module's control in place FIRST:
   `set_control("exposure", 0.4)`. A module that is not yet part of the edit is refused with
   `module_not_in_history`.
5. Place the mask:
   `add_mask("exposure", [{"type": "ellipse", "x": 0.5, "y": 0.675, "radius_x": 0.1, "radius_y": 0.13, "feather": 0.05}])`.
   The control now acts only inside the shape (`invert=true`: only outside).
6. See what the mask really covers: `show_effect("exposure")` tints every changed pixel yellow and
   reports the changed share and its bounding box (it includes feathering, tone/colour masks and opacity).
   Confirm placement: `get_preview(show_masks=true, grid=true)`. The outline is labelled with the
   module name and must sit on the target with its edges where you meant them. If it is off,
   adjust that one shape: `list_masks()` gives its `id`, then
   `edit_mask("exposure", 1700000001, move=[0.02, -0.01], scale=1.15)` shifts it 2% right and 1% up and
   makes it 15% larger; `edit_mask("exposure", 1700000001, changes={"feather": 0.08})` softens its edge;
   `edit_mask("exposure", 1700000001, remove=true)` deletes just that shape. To start over instead,
   re-issue with `replace=true`:
   `add_mask("exposure", [{"type": "circle", "x": 0.5, "y": 0.675, "radius": 0.12}], replace=true)`.
   Without `replace=true` the new shape is ADDED to the old one.
   Numbers instead of eyeballing: `measure_photo(regions=[[0.4, 0.55, 0.6, 0.8]])` gives that area's
   brightness before and after, and `clipped_highlights_pct` tells whether a brightening went too far.
   Thin or winding targets (a hairline, a river, a road, the rim of a face): a brush stroke,
   `add_mask("exposure", [{"type": "brush", "points": [[0.2, 0.5], [0.4, 0.45], [0.6, 0.5]], "width": 0.05, "hardness": 0.4}])`.
7. Judge the effect: `get_preview()` then `compare_preview()` (before left, after right;
   `region=[x0, y0, x1, y1]` zooms both halves; the default `against="original"` needs darktable-cli).
   The change should be visible but the mask edge, a halo or a "cut-out" look should not.
8. Adjust, in this order of preference: weaker with `set_blend("exposure", opacity=70)`; softer edge
   with a larger `feather` or `set_blend("exposure", mask_blur=30)`; different strength with
   `set_control("exposure", 0.3)`.
9. `mark_checkpoint("local edit done")` when you are happy.

## Which mask
- A PLACE ("his face", "the left side", "above the horizon"): a drawn mask, `add_mask`.
- A TONE or COLOUR ("the shadows", "only the greens"): a parametric mask,
  `add_parametric_mask("exposure", "luminance", 0, 30)`. It follows the picture, so no shape to place.
  Parametric masks are NOT drawn by `show_masks`; read them with `list_masks` and judge by the picture.
- BOTH ("the shadows in the lower half"): add both to the same module; it then acts only inside the
  shapes AND inside the range.
- Shapes: `circle` / `ellipse` for round things; `polygon` with `"smooth": true` (6-12 points, a
  point at every bend) for people and organic outlines; plain `polygon` for buildings; `gradient` for
  skies and wide fades. One `add_mask` call takes several shapes (`"combine": "difference"` cuts one
  out of the earlier ones).
- Sizes (`radius`, `radius_x`, `radius_y`, `feather`) are fractions of the photo's WIDTH, also
  `radius_y`. On a 3:2 landscape `radius_y=0.1` is 0.15 of the height.
- `feather` 0.03-0.1 for subjects (default 0.02 is crisp; near 0 is almost never right). The solid
  core of a shape is exactly its radius and the feather fades the effect out OUTSIDE it (on a 1200 px
  wide photo, `feather` 0.05 adds a 60 px soft border), so size the shape to the subject, not to
  the subject plus its feather. A gradient has `softness` 0-1 instead (default 0.5 fades over most of
  the photo).

## Module itself or a new instance
- The module itself (instance 0) when it has no other job: `set_control` then `add_mask`.
- If the module already does a global job (you set `exposure` for the whole picture), masking it
  would confine that global edit to the shape. Add an instance instead:
  `add_module_instance("exposure", name="face", settings={"exposure": 0.5})` returns the new number
  (`instance: 1` for the first one); then
  `add_mask("exposure", [{"type": "circle", "x": 0.5, "y": 0.4, "radius": 0.1}], instance=1)`.
  The instance runs after the base and its effect stacks on top of it: with a global +0.3 EV on the
  base and +0.5 EV on the instance, the masked area gets +0.8 EV and the rest stays at +0.3 EV.
  ALWAYS use the number the call returns: the number of a switched-off instance stays reserved (measured:
  add, add, `remove_module_instance` of the second, add again returned 3), so it can be higher than
  you expect. The module must already be part
  of the edit: on a photo where you never touched it, `set_control("exposure", 0)` first (a neutral
  value that puts the module in the edit), otherwise the call fails with `module_not_in_history`.
- A new instance starts as an UNMASKED copy and affects the whole photo: mask it in the very next
  call. Two local jobs with the same module (brighten a face AND darken a sky) need two instances.
- `settings` works for `exposure` only ({"exposure": EV, "black": level}); for other modules change
  the copy with `set_control("saturation", -0.3, instance=1)`. `set_blend`, `add_parametric_mask`
  and `clear_mask` take `instance=` too.
- Limits: `remove_module_instance` only switches an instance off (it keeps its number; at most 9
  numbers per module). `adjust`, `apply_look` and `apply_recipe` act on one instance only (the one
  darktable used last): do not use them on a module that has extra instances. Not available for
  modules darktable runs once (white balance, crop, orientation, ...) or for `retouch`.

## Starting values and range
- Local exposure +-0.2 to +-0.7 EV; beyond +-1.5 looks processed. Local `saturation` +-0.2 to +-0.4.
- `set_blend("exposure", opacity=70)`: 50-80 is a good first try. `set_control` returns the value darktable applied.

## Common mistakes
- Masking before the control is set (`module_not_in_history`); masking from an unchecked guess.
- Forgetting `replace=true` when re-placing: two shapes now overlap.
- Treating `radius_y` as a fraction of the height.
- Hard edges; effects strong enough to see at a glance in the final picture.
- An inverted mask with a big feather next to a bright or dark region: the feather protects the
  neighbouring background too and leaves a glow or a dark smudge there. Check the neighbours in `compare_preview`.
- Global `adjust("brightness", ...)` after masking `exposure`: it now changes only the masked area.
  Do global corrections BEFORE local ones.
- Framing after masking: `crop` and `straighten` keep masks on the same content, but do them first anyway
  (see `crop-and-straighten`: `add_mask` on `denoise` or `dehaze` is refused once the photo is rotated).
"""

_SKY_AND_FOREGROUND = """\
Balance a bright sky against a darker foreground: darken the sky (or lift the ground) without the
other half changing. Read `local-edit-basics` first for the loop and the checks.

## Steps
1. `open_in_darkroom("landscape.jpg")`, `mark_checkpoint("before sky")`, `get_preview(grid=true)`.
   Read the horizon height as a fraction (y), and note what crosses it (trees, buildings, people,
   mountains). A tilted horizon: `straighten` first.
2. Pick the mask:
   - Straight, clean horizon: a gradient.
   - Ragged horizon (trees, mountains, buildings) or a sky of clearly different brightness: a
     luminance mask, optionally with a gradient.
3. Set the effect: `set_control("exposure", -0.7)`. Range -0.3 to -1.2 EV. For a luminance mask take
   the range from the picture rather than guessing: `measure_photo(regions=[[0.1, 0.05, 0.9, 0.3], [0.1, 0.7, 0.9, 0.95]], as_seen_by="exposure")`
   (sky, ground; `as_seen_by` reads the tones the way exposure's mask sees them, which on a raw
   differ from the finished picture) returns each area's luminance p5 / p95; a range from just above the ground's p95 to 100
   selects the sky and leaves the ground.
4. Gradient: `add_mask("exposure", [{"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90, "softness": 0.2}])`.
   `y` is the horizon, `rotation` 90 covers everything ABOVE the line (270 everything below). A
   gradient is a fade, not a cut: the default `softness` 0.5 still dims the lower part of the
   picture. Use 0.05-0.2 for a horizon; the line itself is the middle of the fade, so put `y` a
   little above the horizon if the fade must be finished by the horizon.
5. Luminance (alternative or addition):
   `add_parametric_mask("exposure", "luminance", 60, 100)`. Luminance is 0-100 as an sRGB picture
   shows it (about 46 is mid grey). It selects every bright thing, so a bright subject (white dress,
   pale roof) is darkened too. Protect it by adding the gradient on the same module (inside the
   gradient AND inside the range), or by cutting the subject out of a drawn mask with
   `{"type": "ellipse", "x": 0.5, "y": 0.7, "radius_x": 0.1, "radius_y": 0.1, "combine": "difference"}`.
6. Confirm placement: `get_preview(show_masks=true, grid=true)`. The line must sit on the horizon and
   the arrow must point TOWARDS the foreground (the way the mask fades out). Parametric masks are not
   drawn: to see what a range catches, temporarily `set_control("exposure", -2.5)`,
   `get_preview()`, then set the real value again.
7. Judge: `compare_preview()`. Check the horizon for a bright or dark band, the sky for a grey muddy
   look, the foreground for any dimming, and any bright subject for darkening.
8. Lift the foreground too: a second instance, `add_module_instance("exposure", name="ground", settings={"exposure": 0.3})`
   returns the new `instance` number (1 on a photo without earlier instances; use what it returns);
   then `add_mask("exposure", [{"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 270, "softness": 0.2}], instance=1)`.
   Mask it at once: an unmasked instance changes the whole photo.
9. Colour the sky without touching the ground: `set_control("saturation", 0.2)` then
   `add_mask("color_balance", [{"type": "gradient", "x": 0.5, "y": 0.4, "rotation": 90, "softness": 0.2}])`.
   Range +0.1 to +0.4.
10. Tone down: `set_blend("exposure", opacity=75)`. Then `mark_checkpoint("sky done")`.

Alternative: `tone_equalizer(highlights=-0.7)` darkens the bright
tones everywhere with no mask; use it when the sky is the only bright area, not when the foreground
has bright parts that must stay.

## Common mistakes
- Default gradient softness: the foreground ends up slightly dark.
- `rotation` 270 for a sky (that covers the ground).
- A luminance mask alone on a photo with a bright subject.
- Darkening more than about -1.2 EV: the sky turns grey and the horizon glows.
- An unmasked second instance.
- Masking `exposure` for the sky after setting a global exposure: add an instance (see `local-edit-basics`).
"""

_PORTRAIT_RETOUCH = """\
Remove blemishes, tidy skin gently, lift the eyes slightly: with restraint. Read `local-edit-basics`
first.

## Steps
1. `open_in_darkroom("portrait.jpg")`, `mark_checkpoint("before retouch")`, `get_preview(grid=true)`.
   Locate the face. Do `straighten` / `crop` first (see `crop-and-straighten`).
2. Survey in tiles: `get_preview(grid=true, region=[0.2, 0.3, 0.4, 0.5], max_size=1600)`, one region
   per part of the face. List each blemish with its (x, y) read off the grid and its size.
3. Heal each one:
   `retouch([{"x": 0.25, "y": 0.375, "radius": 0.024, "mode": "heal", "source_x": 0.36, "source_y": 0.375}])`.
   - `radius` slightly larger than the blemish (1.3x to 1.5x its radius), as a fraction of the width.
   - The area a spot works on is its `radius` PLUS its `feather` (default 0.02, so 0.044 here). The
     source area must not overlap the spot or the blemish: keep the source centre more than 2 x
     (radius + feather) away from the spot centre (0.11 here). Too close and the heal drags the
     blemish's edge into the patch: a tinted smear beside the spot. A smaller `feather` (0.005-0.01)
     makes the area smaller.
   - `source_x`/`source_y`: clean skin of the same tone, texture and light, not across an edge
     (hairline, eye, lip, shadow boundary) and not on another blemish. If you leave it out a point
     just beside the spot is used and reported back as `source_defaulted: true` with `source_x`/`source_y`:
     that default is usually too close, so give a source.
   - Several spots in one call is cheaper than one call each.
4. Check: `get_preview(show_masks=true, region=[0.2, 0.3, 0.4, 0.5])`. Each spot shows a circle, a cross
   at its source and a line between them: the circle covers the blemish, the cross sits on clean skin.
   Then `get_preview(region=[0.2, 0.3, 0.4, 0.5])` without overlays: no smear, no repeated texture.
5. Fixing one spot: `list_masks()` gives each spot's `id`. `edit_mask("retouch", 1700000002, move=[0.005, 0])`
   nudges it (its source moves along), `edit_mask("retouch", 1700000002, changes={"source_x": 0.45, "source_y": 0.3})`
   picks a cleaner source, `edit_mask("retouch", 1700000002, remove=true)` deletes that one spot.
   `clear_mask("retouch")` removes ALL spots.
6. Choosing the mode:
   - `heal`: copies texture from the source and matches tone and colour to the surroundings. Skin, sky, dust.
   - `clone`: an exact copy. Hair, fabric, patterns, hard edges where heal would blur the tone.
   - `blur`: softens inside the spot, `"blur_radius"` 0.1-200 (default 10). For a patch of uneven skin.
   - `fill`: a flat colour. Always give `fill_color`, e.g.
     `{"x": 0.4, "y": 0.4, "radius": 0.02, "mode": "fill", "fill_color": [0.8, 0.6, 0.5]}`: without it the spot
     is filled with BLACK (plus `fill_brightness`, -1..1).
7. Gentle skin softening, only if asked: `set_control("local_contrast", -0.3)` then
   `add_mask("local_contrast", [{"type": "polygon", "points": [[0.4, 0.3], [0.6, 0.3], [0.62, 0.55], [0.5, 0.65], [0.38, 0.55]], "smooth": true, "feather": 0.05}])`
   (trace the face with 8-12 points; cut eyes, brows and lips out with extra shapes that have
   `"combine": "difference"`), then `set_blend("local_contrast", opacity=50)`. Range -0.1 to -0.5.
8. Eyes: a small lift. Put exposure in the edit with `set_control("exposure", 0)` if you have not used it, then
   `add_module_instance("exposure", name="eyes", settings={"exposure": 0.25})`, then
   `add_mask("exposure", [{"type": "circle", "x": 0.45, "y": 0.4, "radius": 0.012, "feather": 0.01}, {"type": "circle", "x": 0.55, "y": 0.4, "radius": 0.012, "feather": 0.01}], instance=1)`
   (both eyes in one call, one instance). Range +0.15 to +0.4 EV.
9. `compare_preview(region=[0.3, 0.25, 0.7, 0.6])`, then `mark_checkpoint("retouch done")`.

## Restraint
- Remove what is temporary: pimples, stray hairs, dust, lint. Keep what is the person: freckles, moles,
  scars, laugh lines, skin texture, unless asked.
- If the retouch shows in the zoomed `compare_preview`, undo it (checkpoint) and use less.
- Smoothing should keep pores visible: softening at 50% opacity beats 100%.

## Common mistakes
- A source too close to the spot (less than 2 x (radius + feather) away), across an edge, or in different
  light: the patch shows (a tinted or smeared halo).
- `fill` without `fill_color` (black holes).
- Radius far larger than the blemish: the patch becomes the defect.
- Many tiny retouch calls, each followed by a full render: batch the spots, then check once.
- Masking `denoise` or `dehaze` after `straighten` (refused; see `crop-and-straighten`).
"""

_DODGE_AND_BURN = """\
Local lightening (dodge) and darkening (burn) with soft masks, one exposure instance per job. Read
`local-edit-basics` first.

## Steps
1. `open_in_darkroom("photo.jpg")`, `mark_checkpoint("before dodge and burn")`, `get_preview(grid=true)`.
   Decide what to lighten (face turned from the light, eye sockets, a subject against a dark
   background) and what to darken (a bright patch pulling the eye, frame edges, a bright background).
2. Do global tone first (`set_control("exposure", 0.2)`, `set_control("shadows", 10)`), then local jobs. If you
   have no global exposure change, `set_control("exposure", 0)` still puts the module in the edit, which
   `add_module_instance` requires (`module_not_in_history` otherwise).
3. One instance per job, because one instance has one exposure value. Dodge:
   `add_module_instance("exposure", name="dodge", settings={"exposure": 0.25})` returns the new number (here 1);
   `add_mask("exposure", [{"type": "ellipse", "x": 0.45, "y": 0.4, "radius_x": 0.08, "radius_y": 0.1, "rotation": 0, "feather": 0.08}], instance=1)`
   (use the instance number the call returned).
4. Burn: `add_module_instance("exposure", name="burn", settings={"exposure": -0.3})` returns the next number (here 2);
   `add_mask("exposure", [{"type": "ellipse", "x": 0.9, "y": 0.1, "radius_x": 0.2, "radius_y": 0.15, "feather": 0.1}], instance=2)`.
   Several shapes that need the same strength go in ONE `add_mask` call.
5. Check: `get_preview(show_masks=true)`: each outline is labelled with its module and instance
   (`exposure[1]`, `exposure[2]`); `list_masks` lists the instances too. Then `compare_preview()`.
6. Strength: `set_control("exposure", 0.4, instance=1)`; weaker: `set_blend("exposure", opacity=60, instance=1)`.
   Softer: `set_blend("exposure", mask_blur=40, instance=1)` (pixels of the full-size photo).
7. Only the tones you mean: dodge just the shadows inside a shape with
   `add_parametric_mask("exposure", "luminance", 0, 45, instance=1)` (shape AND range).
8. Repeat in small steps; stop when you stop seeing improvement. `mark_checkpoint("dodge and burn done")`.

`tone_equalizer` reshapes tones across the whole picture (no mask); it does
not replace local dodge and burn.

## Starting values and range
- Dodge +0.15 to +0.4 EV, burn -0.2 to -0.5 EV per instance. Beyond +-0.7 reads as a visible patch.
- `feather` 0.05-0.12 for large soft shapes, never near 0.
- Two or three big soft shapes beat many small ones.

## Common mistakes
- Dodge and burn in the same instance (they share one exposure value).
- Skipping `instance=` in `add_mask`: that masks the base module, not the dodge.
- An instance left unmasked: it changes the whole photo until masked.
- Using `adjust` or `apply_look` while instances exist: they act on one instance only.
- Hard edges and halos around the shapes; over-strength (muddy, "dirty" look).
- `remove_module_instance` only switches an instance off: its number stays used (max 9 per module).
"""

_SUBJECT_POP = """\
Draw attention to a subject by quieting everything around it: darker, less colourful, vignetted.
Read `local-edit-basics` first.

## Steps
1. `open_in_darkroom("photo.jpg")`, `mark_checkpoint("before pop")`, `get_preview(grid=true)`. Read the
   subject's centre and extent.
2. Darken the surroundings: `set_control("exposure", -0.5)`, then
   `add_mask("exposure", [{"type": "ellipse", "x": 0.5, "y": 0.675, "radius_x": 0.12, "radius_y": 0.15, "feather": 0.06}], invert=true)`.
   `invert=true` applies the module everywhere EXCEPT the shape. Make the shape a little larger than
   the subject, with `feather` 0.05-0.1 so it does not read as a spotlight cut-out; the feather fades
   OUTWARD from the radius, so subject edge + radius margin + feather is the size of the protected area. A subject
   with an irregular outline: `{"type": "polygon", "points": [[0.4, 0.5], [0.6, 0.5], [0.62, 0.8], [0.38, 0.8]], "smooth": true, "feather": 0.1}`
   with a point at every bend. Range -0.3 to -0.8 EV.
3. Quiet the colour: `set_control("saturation", -0.3)`, then `add_mask("color_balance", same_shapes, invert=true)`
   (each module needs its own `add_mask` call; masks are not shared). Range -0.2 to -0.5.
4. Vignette (no mask needed): `set_control("vignette", -0.4)`. `vignette_start` (smaller = bigger
   effect) and `vignette_falloff` (bigger = softer) shape it. Range -0.2 to -0.5.
5. Subject pop: `set_control("local_contrast", 0.8)`, then `add_mask("local_contrast", subject_shapes)`
   (not inverted). Default 0.25; stay between 0.4 and 1.0.
6. Confirm: `get_preview(show_masks=true, grid=true)`: the outlines (one per module) sit around the
   subject. Judge with `compare_preview()`: the subject should look unchanged, the surroundings calmer,
   and no bright ring (halo) at the shape's edge. A ring means: larger `feather`,
   `set_blend("exposure", mask_blur=50)`, or a weaker effect.
7. Pick one or two of the steps 3-5, not all: stacking every effect looks processed.
   `mark_checkpoint("pop done")`.

## Common mistakes
- Forgetting `invert=true` (darkens the subject instead).
- A tight shape with a small feather: obvious cut-out. A huge feather: the protected area spills over a
  nearby edge (a bright glow in the sky above a horizon, a lighter patch): check the neighbours.
- Exposure already used globally: put the surroundings darkening on an instance (`local-edit-basics`).
- Drawing the shape once and reusing the numbers after a crop: re-read the grid on the cropped preview.
- Pushing the vignette and the mask together: the corners go black.
"""

_SPOT_AND_DISTRACTION_REMOVAL = """\
Remove sensor dust and small or medium distractions (a bin, a sign, a stray person, a bright twig)
with `retouch`. Read `local-edit-basics` for the coordinate rules.

## Dust
1. `open_in_darkroom("sky.jpg")`, `mark_checkpoint("before spotting")`. Dust shows as faint, soft, dark
   round blobs, mostly in smooth bright areas (sky), and usually sits in the same place on every frame of a shoot.
2. Make it visible: `set_control("contrast", 0.5)` to exaggerate, then scan tiles with
   `get_preview(grid=true, region=[0.0, 0.0, 0.34, 0.5], max_size=1600)`. Write down each blob's
   (x, y) and radius, then `restore_checkpoint("before spotting")` to remove the exaggeration (it
   replaces the whole edit, so do not place spots before restoring).
3. Heal: `retouch([{"x": 0.62, "y": 0.18, "radius": 0.012, "mode": "heal", "source_x": 0.72, "source_y": 0.18}])`.
   Radius a bit larger than the blob; source in clean sky at the same brightness, more than
   2 x (radius + feather) away (feather defaults to 0.02: 0.064 here; 0.1 is safe).
4. Confirm: `get_preview(show_masks=true, region=[0.5, 0.05, 0.8, 0.3])`, then `get_preview(region=[0.5, 0.05, 0.8, 0.3])`
   without overlays.
5. Same dust on the rest of the shoot: same-size frames share dust positions. Open another photo
   (`open_in_darkroom(image_id=...)`) and `copy_modules(from_image_id=1, modules=["retouch"])`; check
   with `get_preview(show_masks=true)`. A warning appears when the frames differ in size or orientation.

## Distractions
1. `get_preview(grid=true)`; measure the object: a box of x and y extent.
2. Small object: a `heal` circle just larger than it. Larger or irregular: an ellipse
   (`{"type": "ellipse", "x": 0.7, "y": 0.5, "radius_x": 0.04, "radius_y": 0.06, "mode": "heal", "source_x": 0.85, "source_y": 0.5}`)
   or a `polygon` spot (a polygon spot MUST have `source_x`/`source_y`: where its first point samples from).
3. The source must hold the same kind of content (grass for grass, sky for sky), no edge crossing, no
   second object, and clear of the object: its centre more than 2 x (radius + feather) from the spot's
   (here 2 x (0.04 + 0.02) = 0.12 in x; 0.15 used). For a thing against a clean backdrop use `heal`; for a
   pattern (bricks, fence) use `clone`.
4. Do big objects in several overlapping smaller spots, each with its own nearby source, then judge with
   `compare_preview(region=[0.5, 0.3, 0.9, 0.7])`: look for smears and repeated texture (a "stamp" look).
5. Objects that touch a strong edge (horizon, a building line): put the source on the same line, along
   the edge, so the edge continues.

## Limits and mistakes
- Up to 300 spots in total; up to 100 per call. Spots add to existing ones unless `replace=true`.
- No per-spot removal: `clear_mask("retouch")` removes all; re-issue the keepers with `replace=true`.
- `fill` without `fill_color` fills black; `blur` only softens (it does not remove an object).
- The default source (just beside the spot) is reported as `source_defaulted: true`; it is often too
  close (see step 3): give `source_x`/`source_y` yourself.
- A source over another dust spot copies the dust.
- Cropping or straightening afterwards is fine: spots stay on the same picture content.
"""

_CROP_AND_STRAIGHTEN = """\
Level a tilted horizon and frame the picture. Default order: `straighten`, then `crop`, then masks and
retouch (positions are then read once, on the final picture).

## Steps
1. `open_in_darkroom("photo.jpg")`, `mark_checkpoint("before framing")`, `get_preview(grid=true)`.
   Use the grid's horizontal and vertical lines as a ruler against the horizon and verticals.
2. Straighten: `straighten(1.5)`. Range -10 to 10 degrees; positive turns the picture counter-clockwise
   on screen (the right side rises), so use positive when the horizon runs DOWNHILL to the right, negative
   when it runs uphill. Start with 0.5-2 degrees. `get_preview(grid=true)` and repeat: calling again
   replaces the angle (it does not add). `straighten(0)` removes it.
3. `crop_to_fit` (default true) crops away the empty corners at the photo's own aspect ratio, so the
   picture gets slightly tighter. `straighten(1.5, crop_to_fit=false)` keeps the whole rotated frame with
   empty corners.
4. Crop: `crop(0.1, 0.05, 0.9, 0.95)`: left, top, right, bottom as fractions of the WHOLE uncropped
   frame as displayed (0,0 top-left; 1,1 bottom-right). Standard shapes: `crop(0, 0, 1, 1, aspect="4:5")`
   is the largest centred 4:5; `crop(0.3, 0, 1, 1, aspect="1:1")` the largest square in the right 70%;
   `"3:2"`, `"16:9"`, `"original"` also work, `"2:3"` is portrait. `crop(0, 0, 1, 1)` removes the crop.
   The reply gives the final box, `size_px` and `aspect`.
5. `get_preview(grid=true)`. After a crop the preview shows the CROPPED picture and its grid is relative to
   that. Masks and retouch use these preview coordinates; `crop` always uses the uncropped frame. So decide
   a crop on the uncropped preview (before calling it), and never read crop numbers off a cropped preview.
   A second `crop` replaces the first: compute from the full frame.
6. Masks and spots placed BEFORE a crop or straighten stay on the same picture content;
   `list_masks` reports them where they now appear. Masks added AFTER land where you ask on the
   straightened and cropped picture. So for most modules the order is not required for correctness;
   the one exception is below.

## What the code refuses or warns about
- `straighten` is refused when the photo already has perspective correction (lens shift or shear), and
  for a photo stored mirrored. Use darktable's own rotate and perspective module there.
- After a straighten, `add_mask` on a module that runs BEFORE the rotation (`denoise`, `dehaze`) is refused
  with `mask_before_rotation` (hint: `straighten(0)`, add the mask, straighten again). So if you need a
  drawn mask on one of those, add it before `straighten`; `list_masks` then warns that those shapes are
  reported approximately. Modules that run after the rotation work either way: `exposure`, `color_balance`,
  `shadows_highlights`, `local_contrast`, `sharpen`, `vignette`, `retouch`.
- `straighten` warns "an existing crop was set against the previous frame; call crop() again": redo the crop.
- A `warnings` entry on any result (perspective or lens correction, legacy crop, unusual module order)
  means positions are approximate: verify with `get_preview(show_masks=true)`.
- `crop` with an `aspect` is refused on a photo with perspective correction; give explicit fractions.

## Common mistakes
- Straightening the wrong way: look at the first preview; if it got worse, use the opposite sign.
- Cropping before straightening: the crop is stale afterwards.
- Cropping hard (more than ~20% of the width) and forgetting `compare_preview`.
- Placing masks with numbers read before the crop.
"""

_BATCH_CONSISTENT_LOOK = """\
Edit one photo well, then give the rest of a set the same look. Read `safe-experimenting` for checkpoints.

## Steps
1. Edit the hero frame with the usual tools until it is right. `mark_checkpoint("hero final")`.
2. See what the edit consists of: `get_edit()` lists every module (`selector`, `automatic`, `technical`,
   `drawn_mask`, `parametric_mask`). The modules worth copying are those with `automatic: false` and
   `technical: false`.
3. Choose the targets: `search_images(folder="2024-06-wedding", edited=false, min_rating=3)` returns ids with
   EXIF; narrow with `camera`, `lens`, `iso_min`/`iso_max`, `date_from`/`date_to`, `tag`. Say so when
   `truncated` is true. `list_folders` shows what exists.
4. Copy, per photo (works with no selection): `open_in_darkroom(image_id=42)` then
   `copy_modules(from_image_id=7, modules=["exposure", "color_balance", "filmic"])`. Then
   `get_preview()` on it and fix per-photo differences with `set_control`.
5. Copy to many at once: `select_images(image_ids=[42, 43, 44])` (ids from `search_images`), then
   `copy_modules(from_image_id=7, modules=["color_balance"], all_selected=true)`. `set_collection` alone
   changes what the lighttable shows but does not select; follow it with
   `select_images(whole_collection=true)` to take everything shown. `get_selection` tells what is
   selected. All targets are checked first and nothing is applied if one is refused; read `results`.
6. Verify on at least two frames, a dark one and a bright one: `open_in_darkroom(image_id=...)`,
   `get_preview()`.
7. Deliver the set: `export_images("/photos/out", all_selected=true, max_size=2560)` writes one file
   per selected photo (or pass `image_ids`); existing files are skipped unless `overwrite=true`.
8. Alternatives that copy the ENTIRE edit: `copy_edit(from_image_id=7)` and a style
   (`create_style_from_current("Wedding look")`, then `apply_style`). Read the warning below first.

## What to copy and what not
- Copy global, look-defining modules: `exposure`, `color_balance`, `filmic` or `sigmoid`, `shadows_highlights`,
  `local_contrast`, `sharpen`, `vignette`, `grain`.
- Do NOT copy `crop`, `retouch`, `flip` and other geometry or spot modules to different frames: they are
  tied to one picture. Drawn masks are stored in image coordinates: they land in the same place only on
  same-size, same-orientation frames of a burst; a subject that moved is missed (a `warnings` entry says
  when the frames differ; nothing is remapped).
- Photos that differ in light: copy parametric masks (they follow the tones) but pass
  `include_masks=false` to leave out drawn shapes (the module is copied without its drawn mask;
  `retouch` is then refused).
- `copy_edit` copies EVERYTHING (crop included) through darktable's style mechanism, which cannot carry
  drawn masks or extra module instances. It refuses such a source with `has_local_edits` and lists the
  modules; use `copy_modules` for those. A style from `create_style_from_current` has the same limit: saving
  one from such an edit returns a `warning` and lists the modules under `not_carried`, but applying a style is
  NOT checked: measured on a masked `exposure`, the target got `exposure` twice and no mask, so the
  change hit the whole picture twice. After applying a style check `get_edit`, `list_masks` and
  `get_preview`.
- Exposure and white balance are per-photo facts: after copying, check each frame, and leave `temperature`
  alone unless the light is identical.
- `copy_modules` refuses `rawprepare`, `demosaic`, `colorin`, `colorout`, `gamma` unless `allow_technical=true`;
  you almost never want that.
- Extra instances: a bare module name copies the enabled extra instances too (added as new instances);
  `"exposure:1"` copies that instance only and REPLACES the target's instance 1.
- A target with a custom module order is refused (`unsupported_order`).

## Common mistakes
- Copying onto the wrong photo: with `all_selected=false` the target is the photo open in the darkroom.
- Assuming `set_collection` selected the photos (use `select_images`).
- Selecting before `open_in_darkroom`: opening a photo resets the selection to that photo.
- Copying a mask-bound look to frames where the subject sits elsewhere.
- Not looking at the results: every photo is reported in `results`.
- `copy_edit` for an edit that contains drawn masks (see above).
"""

_SAFE_EXPERIMENTING = """\
Try bold things without losing a good edit. darktable's own undo is cleared whenever the darkroom is left
(every `get_preview`, `add_mask`, and similar call), so there is NO step-by-step undo here. Checkpoints are
the way back.

## Steps
1. Before any risky step (a strong look, a big mask, a retouch pass, a batch copy):
   `mark_checkpoint("before moody")`. It saves the open photo's edit; same name replaces; the last 10 per
   photo are kept; checkpoints live in the server process and are gone when it stops.
2. Try the thing: `apply_look("moody")`, or `set_control("exposure", 0.5)` followed by `add_mask("exposure", sky_shapes)`.
3. Look: `get_preview()`. See the difference: `compare_preview(against="checkpoint", checkpoint="before moody")`
   (left = the checkpoint, right = now) or `compare_preview()` against the untouched original
   (needs darktable-cli).
4. Better? `mark_checkpoint("moody ok")` and carry on. Worse?
   `restore_checkpoint("before moody")`: the photo's whole edit is replaced by the saved one; the
   checkpoint stays so you can restore it again. Then `get_preview()` to confirm.
5. Two candidate looks: `mark_checkpoint("A")`, build B, `mark_checkpoint("B")`, then
   `compare_preview(against="checkpoint", checkpoint="A")` and restore whichever wins.
6. A/B on a separate photo: `duplicate_image(with_edit=true)` makes a virtual copy that keeps the edit;
   open it with `open_in_darkroom(image_id=...)` (copies share the original's filename).

## Facts to rely on
- `restore_checkpoint` restores the edit only: rating, labels, tags and metadata stay as they are.
  Everything done since the checkpoint is lost, so `mark_checkpoint` first if you may want it.
- `reset_current` discards every edit: mark a checkpoint before you use it.
- Without a name, `restore_checkpoint()` restores the most recent checkpoint and `mark_checkpoint()` names
  it "checkpoint N".
- `compare_preview(against="checkpoint")` renders the old edit with darktable-cli, so the live photo is
  untouched while comparing.

## Common mistakes
- Marking the checkpoint after the experiment, not before.
- Restoring when you only wanted one part back: restore replaces the whole edit. Mark a checkpoint after
  each good stage, so one restore loses little.
- Restarting the server and expecting old checkpoints.
- Restoring while another photo is open: checkpoints belong to the photo that was open when marked, so
  `open_in_darkroom` that photo first.
"""

PLAYBOOKS: dict[str, Playbook] = {
    pb.name: pb for pb in (
        Playbook("local-edit-basics",
                 "Any masked (local) edit: brighten a face, darken a corner, tweak one area. Start here.",
                 _LOCAL_EDIT_BASICS),
        Playbook("sky-and-foreground",
                 "A bright sky must be darkened (or the ground lifted) without the other half changing.",
                 _SKY_AND_FOREGROUND),
        Playbook("portrait-retouch",
                 "Remove blemishes, tidy skin gently, lift the eyes in a portrait, with restraint.",
                 _PORTRAIT_RETOUCH),
        Playbook("dodge-and-burn",
                 "Lighten some areas and darken others locally with soft masks (sculpt light).",
                 _DODGE_AND_BURN),
        Playbook("subject-pop",
                 "Make a subject stand out: darker or calmer surroundings, vignette, local contrast.",
                 _SUBJECT_POP),
        Playbook("spot-and-distraction-removal",
                 "Remove sensor dust or a distracting object with the retouch module.",
                 _SPOT_AND_DISTRACTION_REMOVAL),
        Playbook("crop-and-straighten",
                 "Level a horizon, crop or change the aspect ratio, and know how it affects masks.",
                 _CROP_AND_STRAIGHTEN),
        Playbook("batch-consistent-look",
                 "Give a set of photos the same look as one edited photo (copy_modules, copy_edit).",
                 _BATCH_CONSISTENT_LOOK),
        Playbook("safe-experimenting",
                 "Try a bold edit and be able to go back, compare, or keep two versions (no undo exists).",
                 _SAFE_EXPERIMENTING),
    )
}

_SKILL_START = "<!-- playbooks:start (generated by `python -m darktable_mcp.playbooks`; do not edit by hand) -->"
_SKILL_END = "<!-- playbooks:end -->"


def normalise(name: str) -> str:
    """The registry key a user-typed name refers to ("Local_Edit_Basics " -> "local-edit-basics")."""
    return str(name).strip().lower().replace("_", "-").replace(" ", "-")


def get(name: str) -> Playbook | None:
    return PLAYBOOKS.get(normalise(name))


def names() -> list[str]:
    return list(PLAYBOOKS)


def index_lines() -> list[str]:
    """One line per playbook; this exact text is kept in the packaged skill (and tested)."""
    return [f"- `{pb.name}`: {pb.use_when}" for pb in PLAYBOOKS.values()]


def skill_index_block() -> str:
    return "\n".join([_SKILL_START, *index_lines(), _SKILL_END])


def main() -> None:
    print(skill_index_block())


if __name__ == "__main__":
    main()
