# Edit template

Fill every row. Use a measured number when one exists. Say where it came from (decode.json field, a frame, a guess).
With more than one reference, add a column per reference and mark each trait:
- consistent: same in most references. This is style. Put it in template.json.
- one-off: shows up once. Ignore it.

Name: 
References used: 

| Area | Field | Value | Source | Consistent or one-off |
|---|---|---|---|---|
| Canvas and framing | Output size and fps | 1080x1920, 30 | decode.json meta | |
| | Face centre x, y (% of frame) | | grid-frames.jpg | |
| | Face height, hair to chin (% of frame height) | | grid-frames.jpg | |
| | Crop or head shape (full head, head in a box, wide) | | frames | |
| Hook (first 3 s) | On-screen text and where | | frames at 0 to 3 s | |
| | Zoom or motion in the first 3 s | | zooms.events | |
| | First cut time (s) | | shots.first_cut_s | |
| Pacing | Cuts per 10 s | | shots.cuts_per_10s | |
| | Median shot length (s) | | shots.median_shot_s | |
| | p90 shot length (s) | | shots.p90_shot_s | |
| | Pause cap between sentences (s) | | pauses.p90_gap_s, sentence_gap_max_s | |
| | Speech rate (words per second) | | pauses.words_per_sec | |
| Captions | Words per line | | caption-crops.jpg | |
| | Case (upper, lower, title) | | caption-crops.jpg | |
| | Font family guess and closest free Google Font | | caption-crops.jpg | |
| | Cap height (% of frame height) | | caption_guess, then check by eye | |
| | Centre y (% of frame height) | | caption_guess, then check by eye | |
| | Text colour and highlight colour | | caption-crops.jpg | |
| | Highlight rule (current word, key words, none) and style (colour or pill) | | caption-crops.jpg | |
| | Stroke or shadow | | caption-crops.jpg | |
| | Entry animation (none, slide up, pop) | | consecutive frames | |
| Zooms | Type (jump, ramp, none) | | zooms.events kind | |
| | Punch-in scale | | zooms.mean_scale_in | |
| | Duration (s) | | zooms.events dur_s | |
| | Frequency per 10 s | | zooms.events_per_10s | |
| B-roll, graphics, screens | Share of runtime | | contact sheet | |
| | Placement and layout (split, full screen, picture in picture) | | contact sheet | |
| | Typical slot length (s) | | shot_list | |
| Transitions | Hard cut, whip, flash, fade | | frames either side of cuts | |
| SFX | Hits per 10 s | | audio.sfx_hits_per_10s | |
| | On cuts or on words | | audio.share_on_cuts | |
| Music | Present, level vs voice (dB) | | audio.bed | |
| Grade | Mean brightness (0 to 255) | | grade.overall.luma | |
| | Saturation (0 to 1) | | grade.overall.saturation | |
| | Warmth (red minus blue, 0 to 1) | | grade.overall.warmth | |
| Loudness | Integrated LUFS and true peak | | audio.loudness | |
| CTA and ending | What the last 2 to 3 s show and say | | last frames | |

## Notes

Anything that matters and has no row above.

## Needs a human or another tool

List b-roll, custom graphics, screen recordings and music the edit relies on. apply.py will not make them.
