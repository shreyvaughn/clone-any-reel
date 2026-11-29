# clone-any-reel

A Claude Code skill. Give it 1 to 5 of a creator's best Reels. It measures their edit and builds a template.
Then it applies that template to your own raw talking-head recording and scores how close it got.

Everything runs on your machine. It is free. It never logs in to or scrapes any site.
You bring the video files.

## What it measures

- cuts per 10 s, median and p90 shot length, pause length, first cut time
- caption position, size, words per line, colours
- punch zoom scale and rate
- loudness, SFX hits, music bed
- brightness, saturation, warmth
- how much of the runtime is b-roll or graphics, and how it is laid out

Claude reads the contact sheets and frames with its own vision. No outside AI service is called.

## Install

1. Install ffmpeg (`brew install ffmpeg`, or your package manager).
2. Copy this folder:

```bash
cp -r clone-any-reel ~/.claude/skills/clone-any-reel
```

3. Install the Python packages in their own environment. Use Python 3.10 to 3.12; the speech package does not build on newer Python yet.

```bash
python3.12 -m venv ~/.claude/skills/clone-any-reel/.venv
~/.claude/skills/clone-any-reel/.venv/bin/pip install -r ~/.claude/skills/clone-any-reel/requirements.txt
```

No Python 3.12? On a Mac: `brew install python@3.12`.

`faster-whisper` gives word timing. On Apple Silicon you can use `mlx-whisper` instead. The first run downloads a small speech model once.
`opencv-python-headless` is optional. It finds your face per shot. Without it, pass `--face X,Y,H`.
On macOS you may see an "objc ... implemented in both" warning. It is harmless.

## Quick start

Open Claude Code in an empty folder with your files in it and say:

> Use the clone-any-reel skill. The creator's best Reels are ref-1.mp4, ref-2.mp4, ref-3.mp4. My raw recording is raw.mp4. Make my video edit like theirs.

Claude will decode each reference, fill the template, make a draft, score it, fix it, and tell you what still needs a human.

## Run the scripts yourself

```bash
PY=~/.claude/skills/clone-any-reel/.venv/bin/python
$PY scripts/decode.py ref-1.mp4 --out work/ref-1
$PY scripts/apply.py raw.mp4 --template work/template.json --out work/draft.mp4
$PY scripts/compare.py --reference work/ref-1/decode.json --draft work/draft.mp4
```

Every script has `--help`.

## Example of a filled template

See `templates/template.example.json`. A short version:

```json
{
  "framing": {"face_center_x_pct": 50, "face_center_y_pct": 36, "face_height_pct": 30},
  "pacing": {"cuts_per_10s": 2.9, "median_shot_s": 3.0, "pause_cap_s": 0.22},
  "captions": {"words_per_line": 2, "case": "lower", "size_pct_of_frame_height": 3.8,
               "y_center_pct": 60, "highlight_rule": "current_word", "highlight_style": "pill"},
  "zooms": {"type": "jump", "punch_scale": 1.12, "alternate_on_cuts": true},
  "loudness": {"lufs": -14}
}
```

The blank form with every field is `templates/TEMPLATE.md`.

## What you get

- `decode.json` and images for each reference
- `draft.mp4`, 1080x1920
- `EDIT-PLAN.md`: what was applied, plus timed slots for b-roll and graphics
- `compare/compare.md`: score 0 to 100 and a gap per field
- `compare/side-by-side.png`: reference and draft, both 9:16

## Limits

- It gets the edit grammar close. It does not copy anyone's footage, music or graphics.
- If the reference is mostly panels and graphics, the draft is a talking head with the same pace and captions. The panels are listed as slots in `EDIT-PLAN.md`. You add them.
- The crop is fixed per shot. A wide raw shot gets upscaled and looks soft. Record closer for a better match.
- Caption position and zoom numbers are pixel estimates. Check the images.
- Fonts: pass a `.ttf` with `--font`. Without one it uses a system font.
- Whisper can miss speech. Words it misses get no caption.
- Respect creators' rights. Use their Reels only as a private reference to learn pacing and style.

## License

MIT. See `LICENSE`.
