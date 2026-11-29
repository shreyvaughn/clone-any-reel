#!/usr/bin/env python3
"""compare.py: score how close a draft is to the reference edit.

Decodes the draft, compares it with the reference decode.json, and writes:
  compare.md / compare.json    score 0 to 100 and a per-field gap table
  side-by-side.png             reference frame and draft frame, both 9:16, next to each other
  side-by-side-sheet.png       four such pairs at different moments

Usage:
  compare.py --reference ref/decode.json --draft draft.mp4 [--out dir]
For several references, pass --reference more than once. The score is the average.
"""
import argparse
import json
import os
import sys

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import find_font, grab_frame, load_font, save_json
from decode import decode_video

# field, path in decode.json, tolerance (the gap at which the score hits 0), kind, weight, label
FIELDS = [
    ("cuts_per_10s", ("shots", "cuts_per_10s"), 0.6, "rel", 14, "Cuts per 10 s"),
    ("median_shot_s", ("shots", "median_shot_s"), 0.6, "rel", 10, "Median shot (s)"),
    ("p90_shot_s", ("shots", "p90_shot_s"), 0.7, "rel", 5, "p90 shot (s)"),
    ("first_cut_s", ("shots", "first_cut_s"), 3.0, "abs", 5, "First cut (s)"),
    ("pause_p90_s", ("pauses", "p90_gap_s"), 0.4, "abs", 6, "Pause p90 (s)"),
    ("caption_y_pct", ("caption_guess", "y_center_pct"), 12.0, "abs", 12, "Caption centre y (%)"),
    ("caption_h_pct", ("caption_guess", "block_height_pct"), 0.7, "rel", 8, "Caption block height (%)"),
    ("zoom_per_10s", ("zooms", "events_per_10s"), 3.0, "abs", 10, "Zoom events per 10 s"),
    ("zoom_scale", ("zooms", "mean_scale_in"), 0.12, "abs", 4, "Mean punch scale"),
    ("lufs", ("audio", "loudness", "lufs"), 4.0, "abs", 8, "Loudness (LUFS)"),
    ("sfx_per_10s", ("audio", "sfx_hits_per_10s"), 5.0, "abs", 4, "SFX hits per 10 s"),
    ("luma", ("grade", "overall", "luma"), 45.0, "abs", 5, "Brightness (0-255)"),
    ("saturation", ("grade", "overall", "saturation"), 0.25, "abs", 4, "Saturation"),
    ("warmth", ("grade", "overall", "warmth"), 0.12, "abs", 3, "Warmth"),
]


def dig(d, path):
    for p in path:
        if not isinstance(d, dict) or p not in d or d[p] is None:
            return None
        d = d[p]
    return d


def score_field(ref, dr, tol, kind):
    gap = abs(ref - dr)
    err = gap / max(abs(ref), 1e-6) if kind == "rel" else gap
    return gap, max(0.0, 1.0 - err / tol)


def compare_one(ref, dr, skip=()):
    rows, tw, ts = [], 0.0, 0.0
    for key, path, tol, kind, w, label in FIELDS:
        if key in skip:
            continue
        a, b = dig(ref, path), dig(dr, path)
        if key == "zoom_scale" and a is None and b is None:
            continue
        if key == "zoom_scale" and (a is None or b is None):
            a = a or 1.0
            b = b or 1.0
        if a is None or b is None:
            rows.append({"field": label, "reference": a, "draft": b, "gap": None, "score": None,
                         "note": "not measured on one side"})
            continue
        gap, sc = score_field(a, b, tol, kind)
        rows.append({"field": label, "reference": round(a, 3), "draft": round(b, 3), "gap": round(b - a, 3),
                     "score": round(sc * 100)})
        tw += w
        ts += w * sc
    # canvas
    ra, da = ref["meta"]["aspect"], dr["meta"]["aspect"]
    ok = ra == da and dr["meta"]["height"] >= 1280
    rows.append({"field": "Canvas (9:16, 720p or more)", "reference": ra, "draft": f"{da} {dr['meta']['width']}x{dr['meta']['height']}",
                 "gap": None, "score": 100 if ok else 0})
    tw += 5
    ts += 5 * (1.0 if ok else 0.0)
    return round(ts / tw * 100) if tw else 0, rows


def advice(rows):
    tips = {
        "Cuts per 10 s": "Change pacing.median_shot_s or pacing.cuts_per_10s and re-run apply.py.",
        "Median shot (s)": "Lower pacing.median_shot_s to add cuts, raise it to remove cuts.",
        "First cut (s)": "Set hook.first_cut_s.",
        "Pause p90 (s)": "Lower pacing.pause_cap_s to cut pauses harder.",
        "Caption centre y (%)": "Set captions.y_center_pct. Check the reference grid frames for the true row.",
        "Caption block height (%)": "Set captions.size_pct_of_frame_height.",
        "Zoom events per 10 s": "Set zooms.per_10s.",
        "Mean punch scale": "Set zooms.punch_scale.",
        "Loudness (LUFS)": "Set loudness.lufs.",
        "SFX hits per 10 s": "Set sfx.hits_per_10s and pass --sfx-dir.",
        "Brightness (0-255)": "Set grade.apply true and grade.mean_luma.",
        "Saturation": "Set grade.apply true and grade.saturation.",
        "Warmth": "Set grade.apply true and grade.warmth.",
    }
    return [(r["field"], tips[r["field"]]) for r in rows if r.get("score") is not None and r["score"] < 70
            and r["field"] in tips]


def pair_image(ref_video, dr_video, t_ref, t_dr, h=960):
    a, b = grab_frame(ref_video, t_ref), grab_frame(dr_video, t_dr)
    if a is None or b is None:
        return None
    w = int(h * 9 / 16)

    def fit(im):
        # keep the real aspect, pad to 9:16 on a dark canvas. Vertical stays vertical.
        s = min(w / im.width, h / im.height)
        im = im.resize((int(im.width * s), int(im.height * s)))
        c = Image.new("RGB", (w, h), (18, 18, 18))
        c.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
        return c
    return fit(a), fit(b)


def main():
    ap = argparse.ArgumentParser(description="Score how close a draft edit is to a reference decode.")
    ap.add_argument("--reference", action="append", required=True, help="decode.json of a reference (repeatable)")
    ap.add_argument("--draft", required=True, help="draft.mp4")
    ap.add_argument("--out", help="output folder (default: next to the draft)")
    ap.add_argument("--model", default="base")
    ap.add_argument("--skip", default="", help="comma list of field keys to ignore, for example luma,saturation,warmth "
                                                "when the reference frames are full of graphics")
    a = ap.parse_args()
    out = os.path.abspath(a.out or os.path.join(os.path.dirname(os.path.abspath(a.draft)), "compare"))
    os.makedirs(out, exist_ok=True)

    dwords = os.path.join(os.path.dirname(os.path.abspath(a.draft)), "draft-words.json")
    dr = decode_video(a.draft, os.path.join(out, "draft-decode"), model=a.model,
                      words_file=dwords if os.path.exists(dwords) else None, images=False)

    results = []
    for rp in a.reference:
        ref = json.load(open(rp))
        sc, rows = compare_one(ref, dr, [x for x in a.skip.split(',') if x])
        results.append({"reference": rp, "score": sc, "rows": rows})
    final = round(sum(r["score"] for r in results) / len(results))

    md = [f"# Closeness: {final} / 100\n"]
    for r in results:
        md.append(f"## vs {os.path.basename(os.path.dirname(os.path.abspath(r['reference'])))} (score {r['score']})\n")
        md.append("| Field | Reference | Draft | Gap | Score |")
        md.append("|---|---|---|---|---|")
        for x in r["rows"]:
            md.append(f"| {x['field']} | {x['reference']} | {x['draft']} | {x['gap'] if x['gap'] is not None else '-'} | "
                      f"{x['score'] if x['score'] is not None else x.get('note', '-')} |")
        md.append("")
    tips = advice(results[0]["rows"])
    if tips:
        md.append("## Fix next\n")
        md += [f"- {f}: {t}" for f, t in tips]
    md.append("\nCaption fields come from a heuristic that reads pixels. Look at side-by-side.png before you trust a caption gap.")
    open(os.path.join(out, "compare.md"), "w").write("\n".join(md) + "\n")
    save_json({"score": final, "results": results, "draft": dr["shots"]}, os.path.join(out, "compare.json"))

    # stills: reference video is next to its decode.json
    ref0 = json.load(open(a.reference[0]))
    ref_video = os.path.join(os.path.dirname(os.path.abspath(a.reference[0])), "..", ref0["file"])
    cand = [ref0.get("source_path", ""), ref_video, os.path.join(os.path.dirname(os.path.abspath(a.reference[0])), ref0["file"])]
    ref_video = next((c for c in cand if os.path.exists(c)), None)
    if ref_video is None:
        print("[compare] reference video not found next to decode.json. Pass the video in the folder above "
              "the decode folder, or skip the stills.")
    else:
        rd, dd = ref0["meta"]["duration"], dr["meta"]["duration"]
        # pick draft moments that have a caption (middle of a word), map to the same fraction of the reference
        dw = [w for w in dr["words"]]
        fr_list = [0.1, 0.3, 0.55, 0.8]
        pairs = []
        for f in fr_list:
            t_d = f * dd
            near = min(dw, key=lambda w: abs(w["start"] - t_d), default=None)
            if near:
                t_d = (near["start"] + near["end"]) / 2
            p = pair_image(ref_video, a.draft, f * rd, t_d)
            if p:
                pairs.append(p)
        if pairs:
            gap = 12
            w, h = pairs[0][0].size
            main_img = Image.new("RGB", (2 * w + gap, h + 30), (0, 0, 0))
            main_img.paste(pairs[1][0] if len(pairs) > 1 else pairs[0][0], (0, 30))
            main_img.paste(pairs[1][1] if len(pairs) > 1 else pairs[0][1], (w + gap, 30))
            d = ImageDraw.Draw(main_img)
            f = load_font(find_font("sans-bold"), 18)
            d.text((10, 5), "REFERENCE", fill=(255, 255, 255), font=f)
            d.text((w + gap + 10, 5), "DRAFT", fill=(255, 255, 255), font=f)
            main_img.save(os.path.join(out, "side-by-side.png"))
            sheet = Image.new("RGB", (len(pairs) * (2 * w + gap) + (len(pairs) - 1) * 30, h), (0, 0, 0))
            x = 0
            for r_, d_ in pairs:
                sheet.paste(r_, (x, 0))
                sheet.paste(d_, (x + w + gap, 0))
                x += 2 * w + gap + 30
            sheet.save(os.path.join(out, "side-by-side-sheet.png"))

    print("\n".join(md))
    print(f"\n[compare] wrote {out}")


if __name__ == "__main__":
    main()
