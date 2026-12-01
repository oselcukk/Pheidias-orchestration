# Image generation

Image generation is class 11: a low-risk worker lane. Everything image-related
lives here so the core stays short. See [routing.md](routing.md) to decide whether
an image should come from an image model or be drawn with code.

## Choosing the provider

Images come from Codex or Gemini (through agy); Claude has no image tool.
Check quota first ([quota.md](quota.md)), then:

- **Both have ample quota:** generate with both from the same prompt and
  show the user both results.
- **One is tight on quota:** use the other.
- **Only one is wanted or possible:** Codex first, Gemini as the fallback.

For the comparison, both lanes get the same description; the Codex lane adds
the tool directive below, while the agy lane does not need it.

## Codex

The size, quality, prompt writing, transparency, and reference-chain details below
come from upstream documentation and are not yet tested here, except where marked
tested.

### The lane

Codex's built-in `image_gen` tool renders with `gpt-image-2`. The agent model
that calls the tool only has to follow the prompt and copy a file: the fast
tier at medium effort is enough (tested). This is the fast tier of the tier
mapping, not Codex's fast service tier. Use a fresh session per image. Under
`--approve-for-me`, full access was not needed (tested on macOS). Launch the
lane through heighliner like any Codex lane; flags and mechanics are in
[providers/codex.md](providers/codex.md).

### Force the image tool

When asked to "make an image", Codex tends to write Python and draw with Pillow —
producing a small procedural file instead of a render. Every Codex image prompt starts with the
`$imagegen` marker (it biases Codex to its own image skill) and this directive:

```
$imagegen
TOOL DIRECTIVE: You MUST use the built-in image generation tool (image_gen / gpt-image-2).
DO NOT write Python. DO NOT use PIL/Pillow/canvas/sharp/any drawing library.
DO NOT generate procedurally with code.
You MAY use shell commands (cp, mv, ls, find) to relocate the resulting file from
~/.codex/generated_images/ to the target output path.
If the image gen tool is unavailable, refuse and say so explicitly.
```

Keep the `cp`/`mv` line: without it Codex reads the ban too widely, refuses to
copy the result out of its cache, and the image is left behind. In a
double-quoted shell string, write the marker as `\$imagegen`.

### Size

`gpt-image-2` takes `auto` or `WIDTHxHEIGHT` within all of these limits:
longest edge at most 3840 px; both edges multiples of 16; long-to-short ratio
at most 3:1; total pixels between 655,360 and 8,294,400. Above 2560×1440 output
is experimental and varies more in quality.

| Use | Size |
|---|---|
| Square (fastest) | `1024x1024` |
| Landscape | `1536x1024` |
| Portrait | `1024x1536` |
| 2K square | `2048x2048` |
| 2K widescreen | `2048x1152` |
| 4K landscape | `3840x2160` |
| 4K portrait | `2160x3840` |

Do not ask for small sizes such as `256x256`; they fall below the pixel
minimum. Generate at a supported size and resize afterward (see Resizing).
Name the size in the prompt; if the ratio comes out wrong, re-prompt with a
size from the table or crop.

### Quality

Levels: `low` for drafts and candidate sweeps, `medium` for most previews,
`high` for finals, dense or small text, tight composition, identity-sensitive
edits, and large outputs, and `auto` to let the model choose. The built-in tool
takes no quality flag; ask in the prompt ("high quality, fine detail"), which it
usually honors. Exact control exists only on the paid path below.

### Writing the prompt

Order the prompt from scene to subject to details to constraints, and state
where the image will be used; that sets the polish. In order of weight:

1. **Use**: "landing page hero", "tarot card icon", "infographic frame".
2. **Subject and composition**: what is centered, what surrounds it, camera angle.
3. **Material or medium**: "matte ceramic", "bronze", "35mm film".
4. **Lighting and mood**: "soft studio softbox", "deep amber inner glow".
5. **Style anchor**: name a concrete visual reference. For photoreal, avoid
   "studio polish" wording; describe it as a captured real moment.
6. **Palette**: hex codes when color matters (`#ff6a3d`, `#4a8eff`).
7. **Negative space**: "leave the upper third calm for overlay text".
8. **Background**: a scene, a gradient, or a flat key color (Transparency).
9. **Constraints**: "no text, no watermark, no logos"; for edits, "change only
   X; keep Y unchanged".

Text inside the image: put the literal text in straight quotes, give font style
and placement, and ask for high quality; spell hard words letter by letter and ask
for verbatim rendering. For iconic centered assets, "tarot card icon" or "game
faction crest" works reliably. For a polished pixel look, ask for "a
high-fidelity digital painting in the visual language of detailed pixel art";
"pure pixel art" gives blocky output.

A prompt skeleton:

```
Generate one image, save to <absolute target path>. Size: 1024x1024.
Use case: <use>
Subject: <subject>. Composition: <composition>.
Style: <style anchor>. Lighting/mood: <lighting>.
Palette: <hex codes>. Background: <background>.
Constraints: no text, no watermark, no logos.
```

### Transparency: the green screen

`gpt-image-2` has no transparent background. Generate on a flat key color and
key it out:

1. Background `#00ff00`; for green subjects use `#ff00ff`; avoid `#0000ff` for
   blue subjects. Add to the prompt:
   ```
   Create the requested subject on a perfectly flat solid #00ff00 chroma-key background for background removal.
   The background must be one uniform color with no shadows, gradients, texture, reflections, floor plane, or lighting variation.
   Keep the subject fully separated from the background with crisp edges and generous padding.
   Do not use #00ff00 anywhere in the subject.
   No cast shadow, no contact shadow, no reflection, no watermark, and no text unless explicitly requested.
   ```
2. Convert the key color to alpha with the helper Codex ships in its own
   image skill:
   ```bash
   python3 "${CODEX_HOME:-$HOME/.codex}/skills/.system/imagegen/scripts/remove_chroma_key.py" \
     --input in.png --out out.png --auto-key border --soft-matte \
     --transparent-threshold 12 --opaque-threshold 220 --despill
   ```
3. If a thin fringe remains, retry once with `--edge-contract 1`. For stair-stepped
   edges on a non-shiny subject, add `--edge-feather 0.25`.

The key fails on hair, fur, feathers, smoke, glass, liquids, translucent or
reflective objects, soft shadows, realistic product grounding, and subjects
whose colors clash with every practical key. True alpha requires the paid path;
inform the user and let them decide.

### One prompt, one image

Each Codex call generates one image. Requesting several unrelated images in one prompt lowers
quality, and often only the first is copied out. Run independent images as
parallel lanes launched in a single message. The tool's `n` setting produces
variants of one prompt, not different images.

### Reference chains

Codex attaches reference images with `-i`; the trap where `-i` swallows the
prompt and its fix are in [providers/codex.md](providers/codex.md).

- **Series that must stay consistent** (frames of a sequence, one character
  across scenes): one mode B lane per frame, run one after another. Launch
  frame N only after frame N−1's lane is done and its image exists, and name
  that image and the earlier references by absolute path in the brief. A
  failed frame stops the series. heighliner does not attach images with `-i`
  itself (the `image_input` entry in `providers/codex.json` is not used yet),
  so whether a lane attaches the named files is not yet tested.
- **Independent images:** separate parallel lanes, not a chain.
- **Say which reference is which** in the prompt: "reference 1 is the
  character sheet, reference 2 is the previous frame".

Reference hierarchy for multi-shot work:

1. **Character sheet**: three poses on white; fixes body, material, proportion
   and clothing. Every later image of that character gets it.
2. **Key art**: one environment shot that fixes the character's world and tone;
   optional second reference.
3. **Scene frames**: the actual images, made from the sheet plus earlier frames.

Which references to attach: the sheet for character consistency; the previous
frame for scene continuity; each character's sheet for a scene with several;
an earlier frame of the series as a style anchor across different scenes.

### Recovering from the cache

The tool takes no output path; renders land in
`${CODEX_HOME:-~/.codex}/generated_images/<session-id>/ig_<hash>.png`. The lane
log records this path when the tool was actually used. If the file is not at the
target, find it and copy it yourself:

```bash
find "${CODEX_HOME:-$HOME/.codex}/generated_images" -type f -name '*.png' -mmin -10
```

An empty cache means Codex refused or failed; the log shows why (content
policy, rate limit). Content policy applies as in ChatGPT: identifiable real
people, gore and explicit violence are refused or softened.

## Gemini (agy)

agy has a built-in `image-generator` sub-agent. An agy chef calls it directly
as a mode A lane. Any other chef launches a mode B agy lane through
heighliner ([providers/agy.md](providers/agy.md)) with sub-agent permission
set to yes in its lane record ([fleet.md](fleet.md)), instructing it in the brief
to invoke that sub-agent with the description and the absolute target path (saving
to the requested folder is tested). Like the Codex lane, it runs at the fast
tier, medium effort. Which underlying image model it uses is not yet tested.
The Codex tool directive, `$imagegen`, the size table, and the cache path do not
apply here.

## Acceptance

Before reporting an image done:

1. The file exists at the target. For Codex, it is larger than 100 KB; real
   renders are roughly 0.7–2.3 MB at medium and 1–4 MB at high. A file of
   5–20 KB is the procedural fallback: add the directive and run again. A file
   of 20–100 KB: look at it, and regenerate if it looks suspect.
2. Open the image and look at it: does the composition match the prompt?
3. If one image is off, rerun that single prompt with tighter wording, not the
   whole batch. At most two regenerations per image; after that, the user
   decides.

## Quota

An image turn consumes Codex quota 3–5 times faster than a text turn. Account for
this in the quota check before a batch ([quota.md](quota.md)); when Codex quota
runs tight, switch to Gemini (see Choosing the provider).

## Resizing

Perform resizing and cropping after generation using local tools, which work the
same regardless of which model generated the image:

- **macOS:** `sips -Z 512 in.png --out out.png` (longest edge),
  `sips -z <h> <w> in.png --out out.png` (exact size),
  `sips -c <h> <w> in.png --out out.png` (center crop).
- **Linux** (not yet tested): ImageMagick, `magick in.png -resize 512x512 out.png`
  (`convert` on version 6), or Pillow:
  `python3 -c "from PIL import Image; im = Image.open('in.png'); im.thumbnail((512, 512)); im.save('out.png')"`.

Windows helpers are not included.

## The paid API path

Use only when the user explicitly asks. Codex's image skill ships a CLI,
`${CODEX_HOME:-~/.codex}/skills/.system/imagegen/scripts/image_gen.py`, that
calls the image API with `OPENAI_API_KEY` at API prices instead of the
subscription. It provides features the built-in tool lacks: true transparency
(`--model gpt-image-1.5 --background transparent --output-format png`, an
older model), exact `--size`, `--quality`, `--output-format`, `--mask` and
`--background`, editing a local file with a mask (`edit --image <path> --mask
<path>`), and large batches from a JSONL file (`generate-batch --jobs <file>
--concurrency 5`). Subcommands: `generate`, `edit`, `generate-batch`;
`--dry-run` prints the request without calling the API. Do not modify the
script; Codex updates it.
