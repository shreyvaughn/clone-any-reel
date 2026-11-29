---
name: clone-any-reel
description: Turn 1 to 5 of a creator's best Reels into a measured edit template, then edit your own talking-head recording to match. Use for "clone this creator's edit style", "edit like <creator>", "templatize this reel".
---

# clone-any-reel

You turn reference Reels into a measured edit template. Then you apply it to the user's raw take.
Everything runs on this machine. No accounts, no scraping, no paid APIs.

`SK` below means this skill folder, for example `~/.claude/skills/clone-any-reel`.
Work in a fresh folder for the project, for example `./clone-work/`. Never write into `SK`.

## Rules

- Never open, scrape or log in to Instagram, TikTok, YouTube or any social site. The user supplies local video files.
- Use the references only to measure style. Do not copy footage, music, graphics or words.
- Measure first. Guess last. Every template field gets a number when a number exists.
- Say plainly what this cannot do: b-roll, custom graphics and music need a human or another tool.

## Workflow

### 1. Get the files

Ask the user for:
- 3 to 5 of the creator's best Reels as local video files. Tell them to pick by views, the top performers.
  One Reel works. Several let you tell style from one-offs.
- Their own raw recording, a talking head, any length.

Check that ffmpeg is installed (`ffmpeg -version`).
The scripts run from their own Python 3.10 to 3.12 environment, because a speech package does not build on newer Python yet.
If `$SK/.venv` is missing, create it once:

```bash
python3.12 -m venv $SK/.venv   # or python3.11 / python3.10
$SK/.venv/bin/pip install -r $SK/requirements.txt
```

Then use `PY=$SK/.venv/bin/python` for every script below.

### 2. Decode every reference

```bash
$PY $SK/scripts/decode.py ref-1.mp4 --out clone-work/ref-1
```

First run downloads a small speech model. If no whisper engine is installed, the script says so and skips word timing.
If cuts look wrong, change `--threshold` (lower finds more cuts, default 0.25) and run again.

### 3. Read the images, fill the template

For each reference, open with your Read tool:
- `contact-sheet-*.jpg`: one frame per shot, with times
- `frames/shot-NNN.jpg`: full frames
- `strip-1fps-*.jpg`: one frame per second
- `caption-crops.jpg`: the guessed caption band over many words
- `grid-frames.jpg`: frames with a percent grid. Read face position and caption rows off it as numbers.

Also read `decode.json`: `shots`, `pauses`, `zooms`, `audio`, `grade`, `caption_guess`, `transcript`.
`caption_guess` is a pixel heuristic. Trust your eyes over it.

Then copy `$SK/templates/TEMPLATE.md` to `clone-work/TEMPLATE.md` and fill it. Then write `clone-work/template.json`.
Use `$SK/templates/template.example.json` as the shape. Field meanings:

- `framing`: face centre x and y, face height as % of the output frame. Use the layout that shows the head. If the reference mixes panels and head, pick the head layout and describe the panels under `broll`.
- `hook.first_cut_s`, `pacing.cuts_per_10s`, `median_shot_s`, `p90_shot_s`, `pause_cap_s`: copy from decode.json.
- `captions`: `words_per_line`, `case`, `font_style` (sans-bold, sans, serif, serif-italic, serif-bold-italic, mono), `font_family_guess`, `closest_google_font`, `size_pct_of_frame_height` (height of capital letters), `y_center_pct`, colours, `highlight_rule` (current_word, key_words, none), `highlight_style` (color or pill), stroke, shadow, `entry_animation` (none, slide_up, pop).
- `zooms`: `type` (jump, ramp, none), `punch_scale`, `duration_s`, `per_10s`. Set `alternate_on_cuts` true when the reference shows a visible change at every cut and you cannot make that change another way.
- `broll`: `share_of_runtime`, `median_slot_s`, `layout`, `placement`.
- `sfx`, `music`, `grade` (set `apply` true only if the grade is clearly part of the look), `loudness`, `cta`.

With several references: compare each trait. Same in most of them is style, keep it. Seen once is a one-off, drop it.
Mark this in `TEMPLATE.md` and in `template.json` under `consistency`.
Average numbers over the consistent references. Use the median for shot lengths.

### 4. Draft

Find the user's face in the raw frame. If OpenCV is installed, apply.py finds it. If not, or if it looks wrong:

```bash
$PY $SK/scripts/apply.py raw.mp4 --probe --out clone-work/probe
```

Read `raw-grid.jpg`, then pass `--face X,Y,H` (centre x, centre y, face height, all in percent of the raw frame).

```bash
$PY $SK/scripts/apply.py raw.mp4 --template clone-work/template.json --out clone-work/draft.mp4 \
  [--sfx-dir ~/my-sfx] [--font ~/fonts/Closest.ttf] [--hook-text "..."] [--cta-text "..."]
```

If the template names a Google Font, tell the user the name. They can download it free and pass `--font`.
Read `clone-work/EDIT-PLAN.md`.

### 5. Score and fix (max 3 loops)

```bash
$PY $SK/scripts/compare.py --reference clone-work/ref-1/decode.json --draft clone-work/draft.mp4
```

Add `--reference` once per reference. Add `--skip luma,saturation,warmth` when the reference frames are mostly graphics, because the grade comparison is then meaningless.

Open `compare/side-by-side.png` and `compare/side-by-side-sheet.png`. Reference is left, draft is right.
Check by eye: caption size and place, face framing, zoom feel. Read `compare/compare.md`: score 0 to 100, gap per field, and a fix list.
Change `template.json` where the gap is real, run `apply.py` again, then `compare.py` again. Stop after 3 loops or when the score stops rising.
Do not chase a number that the footage cannot reach. Example: a face that needs 4x upscale. Say so instead.

### 6. Hand over

Tell the user:
- the draft path, the score, and what you changed in each loop
- the gaps left
- a list of what still needs a human or another tool, with timestamps from `EDIT-PLAN.md`: b-roll, screen recordings, custom graphics, music, logos
- remind them the references were measured, not copied, and to respect the creator's rights

## Limits you must state

- It matches the edit grammar: pace, captions, zooms, loudness. It does not copy footage, music or graphics.
- Fixed crop per shot. No smooth face tracking.
- Zoom, cut and caption measurements are estimates from pixels. Treat them as close, not exact.
