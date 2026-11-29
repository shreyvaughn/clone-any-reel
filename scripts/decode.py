#!/usr/bin/env python3
"""decode.py: measure the edit of one video. Local and free. No network.

Writes decode.json plus images that Claude reads with its Read tool:
  contact-sheet-N.jpg   one mid frame per shot, with times
  strip-1fps-N.jpg      one frame per second
  frames/shot-NNN.jpg   full mid frame of every shot
  caption-crops.jpg     the guessed caption band from many moments
  grid-frames.jpg       frames with a percent grid (read face and caption positions as numbers)

Usage:
  decode.py <video> --out <dir> [--threshold 0.25] [--model base] [--no-transcribe] [--words words.json]
"""
import argparse
import os
import subprocess
import sys

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (NO_WHISPER_MSG, contact_sheet, grab_frame, grid_overlay, loudness, need, pct, probe,
                    read_frames, save_json, sh, transcribe, word_gaps)
import re


# ---------- cuts ----------
def detect_cuts(path, threshold, duration, min_shot=0.3):
    r = sh(["ffmpeg", "-i", path, "-an", "-vf", f"select='gt(scene,{threshold})',showinfo", "-f", "null", "-"])
    cuts = sorted(float(x) for x in re.findall(r"pts_time:([0-9.]+)", r.stderr))
    bounds = [0.0]
    for c in cuts:
        if c - bounds[-1] >= min_shot and duration - c >= min_shot:
            bounds.append(c)
    bounds.append(duration)
    return [{"i": i + 1, "start": round(bounds[i], 3), "end": round(bounds[i + 1], 3),
             "dur": round(bounds[i + 1] - bounds[i], 3)} for i in range(len(bounds) - 1)]


def shot_stats(shots, duration):
    d = [s["dur"] for s in shots]
    return {"n_shots": len(shots), "cuts": len(shots) - 1,
            "cuts_per_10s": round((len(shots) - 1) / duration * 10, 2),
            "mean_shot_s": round(float(np.mean(d)), 2), "median_shot_s": round(pct(d, 50), 2),
            "p90_shot_s": round(pct(d, 90), 2), "min_shot_s": round(min(d), 2), "max_shot_s": round(max(d), 2),
            "first_cut_s": shots[1]["start"] if len(shots) > 1 else None}


# ---------- zoom ----------
def _resize_box(img, box, size):
    return np.asarray(img.resize(size, Image.BILINEAR, box=box), dtype=np.float32)


def estimate_scale(a, b, max_zoom=1.35, step=0.01, anchors=((0.5, 0.5), (0.5, 0.38), (0.5, 0.28))):
    """Scale of frame b relative to frame a (>1 means b is zoomed in), around a few anchor points.
    Returns (scale, mse_at_1, mse_best)."""
    h, w = a.shape
    a = a.astype(np.float32)
    b = b.astype(np.float32)
    # normalise brightness and contrast so dark footage scores like bright footage
    a = (a - a.mean()) / (a.std() + 1e-3) * 40 + 128
    b = (b - b.mean()) / (b.std() + 1e-3) * 40 + 128
    a, b = np.clip(a, 0, 255).astype(np.uint8), np.clip(b, 0, 255).astype(np.uint8)
    ia, ib = Image.fromarray(a), Image.fromarray(b)
    af, bf = a.astype(np.float32), b.astype(np.float32)
    mse1 = float(np.mean((af - bf) ** 2))
    best_s, best = 1.0, mse1
    for ax, ay in anchors:
        s = 1.0 + step
        while s <= max_zoom:
            box = (ax * w * (1 - 1 / s), ay * h * (1 - 1 / s), ax * w * (1 - 1 / s) + w / s, ay * h * (1 - 1 / s) + h / s)
            m = float(np.mean((_resize_box(ia, box, (w, h)) - bf) ** 2))
            if m < best:
                best_s, best = s, m
            m2 = float(np.mean((_resize_box(ib, box, (w, h)) - af) ** 2))
            if m2 < best:
                best_s, best = 1.0 / s, m2
            s += step
    return best_s, mse1, best


def detect_zooms(path, cuts_t, fps=15, w=90, h=160):
    """Find punch-in events: runs of frame pairs whose best fit is a centre zoom."""
    fr = read_frames(path, fps, w, h, pix="gray")
    if len(fr) < 3:
        return {"events": [], "cut_scales": []}
    fr = fr[:, :, :, 0]
    cut_idx = {int(round(t * fps)) for t in cuts_t}
    pair, cutpair = [], []
    for i in range(len(fr) - 1):
        s, m1, mb = estimate_scale(fr[i], fr[i + 1])
        ok = m1 > 12.0 and mb < 0.6 * m1 and abs(s - 1.0) >= 0.025
        is_cut = any(abs((i + 1) - c) <= 1 for c in cut_idx)
        (cutpair if is_cut else pair).append((i, s if ok else 1.0, ok))
    events, cur = [], None
    for i, s, ok in pair:
        if ok:
            direction = 1 if s > 1 else -1
            if cur and cur["dir"] == direction and i - cur["last"] <= 1:
                cur["scale"] *= s
                cur["last"] = i
            else:
                if cur:
                    events.append(cur)
                cur = {"dir": direction, "first": i, "last": i, "scale": s}
        elif cur and i - cur["last"] > 1:
            events.append(cur)
            cur = None
    if cur:
        events.append(cur)
    out = []
    for e in events:
        dur = (e["last"] - e["first"] + 1) / fps
        if abs(e["scale"] - 1) < 0.04:
            continue
        out.append({"t": round(e["first"] / fps, 2), "scale": round(e["scale"], 3), "dur_s": round(dur, 2),
                    "kind": "jump" if dur <= 2.1 / fps else "ramp", "direction": "in" if e["dir"] > 0 else "out"})
    cut_scales = [{"t": round((i + 1) / fps, 2), "scale": round(s, 3)} for i, s, ok in cutpair if ok]
    return {"events": out, "cut_scales": cut_scales}


# ---------- audio ----------
def audio_hits(path, words, cuts_t, duration):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "24000", "-f", "f32le", "-"],
                       capture_output=True)
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if len(x) < 24000:
        return {}
    sr, n, hop = 24000, 512, 240
    win = np.hanning(n).astype(np.float32)
    nfr = (len(x) - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(nfr)[:, None]
    spec = np.abs(np.fft.rfft(x[idx] * win, axis=1))
    freqs = np.fft.rfftfreq(n, 1 / sr)
    hf = spec[:, freqs > 2000]
    flux = np.maximum(0, np.diff(np.log1p(hf * 50), axis=0)).sum(axis=1)
    rms = np.sqrt(np.mean(x[idx] ** 2, axis=1)) + 1e-9
    db = 20 * np.log10(rms)
    med = np.median(flux)
    mad = np.median(np.abs(flux - med)) + 1e-9
    thr = med + 7 * mad
    peaks, last = [], -1
    for i in range(1, len(flux) - 1):
        if flux[i] > thr and flux[i] >= flux[i - 1] and flux[i] >= flux[i + 1] and i - last >= 8:
            peaks.append(i + 1)
            last = i
    times = [round(i * hop / sr, 3) for i in peaks]
    spans = [(w["start"] - 0.03, w["end"] + 0.03) for w in words]

    def in_speech(t):
        return any(a <= t <= b for a, b in spans)
    if words:
        hits = [t for t in times if not in_speech(t)]
    else:
        hits = times
    on_cut = [t for t in hits if any(abs(t - c) <= 0.08 for c in cuts_t)]
    # level of the quiet parts versus speech, for music / bed detection
    t_fr = np.arange(nfr) * hop / sr
    speech_mask = np.zeros(nfr, bool)
    for a, b in spans:
        speech_mask[(t_fr >= a) & (t_fr <= b)] = True
    bed = None
    if words and speech_mask.sum() > 20 and (~speech_mask).sum() > 20:
        gap_db = float(np.percentile(db[~speech_mask], 50))
        speech_db = float(np.percentile(db[speech_mask], 50))
        bed = {"gap_level_dbfs": round(gap_db, 1), "speech_level_dbfs": round(speech_db, 1),
               "bed_vs_voice_db": round(gap_db - speech_db, 1),
               "likely_music_or_loud_bed": bool(gap_db > -42)}
    return {"onsets_total": len(times), "sfx_candidates": len(hits),
            "sfx_hits_per_10s": round(len(hits) / duration * 10, 2),
            "share_on_cuts": round(len(on_cut) / len(hits), 2) if hits else None,
            "hit_times": [round(t, 2) for t in hits[:80]], "bed": bed}


# ---------- caption band guess ----------
def guess_caption_band(video, words, meta):
    """Rows that change at word starts but not in the middle of words are caption rows.
    Motion changes everywhere at random, so the median over many words isolates the captions."""
    if len(words) < 8:
        return None
    fps, w = 15, 135
    h = int(round(w * meta["height"] / meta["width"] / 2) * 2)
    fr = read_frames(video, fps, w, h, pix="gray")[:, :, :, 0].astype(np.float32)
    n = len(fr)
    if n < 20:
        return None
    on, ctl = [], []
    for wd in words:
        i0, i1 = int(round((wd["start"] - 0.07) * fps)), int(round((wd["start"] + 0.07) * fps))
        mid = (wd["start"] + wd["end"]) / 2
        c0, c1 = int(round((mid - 0.07) * fps)), int(round((mid + 0.07) * fps))
        if 0 <= i0 < i1 < n and wd["end"] - wd["start"] > 0.22 and 0 <= c0 < c1 < n:
            on.append(np.abs(fr[i1] - fr[i0]).mean(axis=1))
            ctl.append(np.abs(fr[c1] - fr[c0]).mean(axis=1))
    if len(on) < 8:
        return None
    score = np.median(np.array(on), axis=0) - np.median(np.array(ctl), axis=0)
    k = max(3, h // 50)
    sm = np.convolve(score, np.ones(k) / k, mode="same")
    sm[: int(h * 0.04)] = 0
    sm[int(h * 0.97):] = 0
    peak = int(np.argmax(sm))
    pv = sm[peak]
    if pv < 0.15:
        return None
    lo = hi = peak
    while lo > 0 and sm[lo - 1] >= 0.5 * pv and peak - lo < h * 0.08:
        lo -= 1
    while hi < h - 1 and sm[hi + 1] >= 0.5 * pv and hi - peak < h * 0.08:
        hi += 1
    return {"y_top_pct": round(lo / h * 100, 1), "y_bottom_pct": round((hi + 1) / h * 100, 1),
            "y_center_pct": round((lo + hi + 1) / 2 / h * 100, 1),
            "block_height_pct": round((hi + 1 - lo) / h * 100, 1),
            "confidence": "medium" if pv > 0.6 else "low",
            "note": "Heuristic guess. Always confirm in caption-crops.jpg and grid-frames.jpg."}


def grade_stats(fr):
    """fr: (h,w,3) uint8. Mean luma, contrast, saturation, warmth."""
    f = fr.astype(np.float32)
    luma = 0.2126 * f[..., 0] + 0.7152 * f[..., 1] + 0.0722 * f[..., 2]
    mx, mn = f.max(axis=2), f.min(axis=2)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1), 0)
    warmth = (f[..., 0].mean() - f[..., 2].mean()) / 255.0
    return {"luma": round(float(luma.mean()), 1), "contrast_std": round(float(luma.std()), 1),
            "saturation": round(float(sat.mean()), 3), "warmth": round(float(warmth), 3)}


# ---------- main ----------
def decode_video(video, out, threshold=0.25, model="base", do_transcribe=True, words_file=None, images=True):
    need("ffmpeg")
    os.makedirs(out, exist_ok=True)
    video = os.path.abspath(video)
    meta = probe(video)
    dur = meta["duration"]
    print(f"[decode] {os.path.basename(video)}: {meta['width']}x{meta['height']} {meta['fps']}fps {dur}s")

    shots = detect_cuts(video, threshold, dur)
    scene_cuts = [s["start"] for s in shots[1:]]
    zooms = detect_zooms(video, scene_cuts)
    # a hard jump in scale is a visible cut too (punch-in jump cut), even when the scene score stays low
    jump_t = [e["t"] + 1 / 15 for e in zooms["events"] if e["kind"] == "jump"]
    bounds = sorted(set([0.0] + scene_cuts + jump_t))
    merged = [0.0]
    for c in bounds[1:]:
        if c - merged[-1] >= 0.3 and dur - c >= 0.3:
            merged.append(c)
    merged.append(dur)
    shots = [{"i": i + 1, "start": round(merged[i], 3), "end": round(merged[i + 1], 3),
              "dur": round(merged[i + 1] - merged[i], 3)} for i in range(len(merged) - 1)]
    stats = shot_stats(shots, dur)
    stats["scene_cuts"] = len(scene_cuts)
    stats["scale_jump_cuts"] = len(jump_t)
    cuts_t = [s["start"] for s in shots[1:]]
    print(f"[decode] {stats['n_shots']} shots, {stats['cuts_per_10s']} cuts per 10 s, median {stats['median_shot_s']} s "
          f"({len(scene_cuts)} scene cuts, {len(jump_t)} zoom jumps)")

    words, text, engine = [], "", None
    if words_file and os.path.exists(words_file):
        j = json_load(words_file)
        words, text, engine = j.get("words", []), j.get("text", ""), j.get("engine", "file")
    elif do_transcribe and meta["has_audio"]:
        print("[decode] transcribing (first run downloads the model) ...")
        t = transcribe(video, model)
        if t is None:
            print(f"[decode] {NO_WHISPER_MSG}")
        else:
            words, text, engine = t["words"], t["text"], t["engine"]
    print(f"[decode] {len(words)} words ({engine})")

    gaps = word_gaps(words)
    pg = [g for g, _ in gaps if g > 0.05]
    sg = [g for g, e in gaps if e and g > 0.05]
    pauses = {"count_gaps_over_50ms": len(pg), "median_gap_s": round(pct(pg, 50), 2) if pg else None,
              "p90_gap_s": round(pct(pg, 90), 2) if pg else None, "max_gap_s": round(max(pg), 2) if pg else None,
              "sentence_gap_median_s": round(pct(sg, 50), 2) if sg else None,
              "sentence_gap_max_s": round(max(sg), 2) if sg else None,
              "words_per_sec": round(len(words) / max(0.1, words[-1]["end"] - words[0]["start"]), 2) if words else None}

    lo = loudness(video) if meta["has_audio"] else {}
    ah = audio_hits(video, words, cuts_t, dur) if meta["has_audio"] else {}
    ev = zooms["events"]
    zsum = {"events_per_10s": round(sum(e["direction"] == "in" for e in ev) / dur * 10, 2),
            "mean_scale_in": round(float(np.mean([e["scale"] for e in ev if e["direction"] == "in"])), 3)
            if any(e["direction"] == "in" for e in ev) else None,
            "jump_share": round(sum(e["kind"] == "jump" for e in ev) / len(ev), 2) if ev else None,
            "events": ev, "cut_scale_changes": zooms["cut_scales"]}

    # low-res frames at 6 fps for grade and caption guess
    lw = 180
    lh = int(round(lw * meta["height"] / meta["width"] / 2) * 2)
    fr = read_frames(video, 6, lw, lh)
    ftimes = np.arange(len(fr)) / 6.0
    cap = guess_caption_band(video, words, meta)

    shot_info = []
    for s in shots:
        mid = (s["start"] + s["end"]) / 2
        k = min(len(fr) - 1, int(mid * 6))
        g = grade_stats(fr[k])
        shot_info.append({**s, "mid": round(mid, 2), **g})
    allg = grade_stats(fr[len(fr) // 2:len(fr) // 2 + 1]) if len(fr) else {}
    if len(fr):
        sample = fr[:: max(1, len(fr) // 40)]
        allg = {k: round(float(np.mean([grade_stats(x)[k] for x in sample])), 3) for k in
                ("luma", "contrast_std", "saturation", "warmth")}

    files = {}
    if images:
        fdir = os.path.join(out, "frames")
        os.makedirs(fdir, exist_ok=True)
        thumbs, labels = [], []
        for s in shot_info:
            im = grab_frame(video, s["mid"], 360)
            if im is None:
                continue
            im.save(os.path.join(fdir, f"shot-{s['i']:03d}.jpg"), quality=90)
            thumbs.append(im)
            labels.append(f"#{s['i']} {s['start']:.1f}-{s['end']:.1f}s")
        sheets = []
        for n, a in enumerate(range(0, len(thumbs), 32), 1):
            p = contact_sheet(thumbs[a:a + 32], labels[a:a + 32], 8, 150, os.path.join(out, f"contact-sheet-{n}.jpg"))
            sheets.append(os.path.basename(p))
        files["contact_sheets"] = sheets
        strips, st_labels = [], []
        for t in range(0, int(dur), 1):
            im = grab_frame(video, t + 0.02, 150)
            if im:
                strips.append(im)
                st_labels.append(f"{t}s")
        sl = []
        for n, a in enumerate(range(0, len(strips), 40), 1):
            p = contact_sheet(strips[a:a + 40], st_labels[a:a + 40], 10, 108, os.path.join(out, f"strip-1fps-{n}.jpg"))
            sl.append(os.path.basename(p))
        files["strips_1fps"] = sl
        longest = sorted(shot_info, key=lambda s: -s["dur"])[:3]
        gims = [grid_overlay(grab_frame(video, s["mid"], 360)) for s in longest if grab_frame(video, s["mid"], 360)]
        if gims:
            contact_sheet(gims, [f"{s['mid']:.1f}s" for s in longest], 3, 360, os.path.join(out, "grid-frames.jpg"))
            files["grid_frames"] = "grid-frames.jpg"
        if cap and words:
            pick = [w for w in words][:: max(1, len(words) // 14)][:14]
            crops, cl = [], []
            for w in pick:
                im = grab_frame(video, (w["start"] + w["end"]) / 2, 540)
                if im:
                    y0 = max(0, int((cap["y_top_pct"] - 4) / 100 * im.height))
                    y1 = min(im.height, int((cap["y_bottom_pct"] + 4) / 100 * im.height))
                    crops.append(im.crop((0, y0, im.width, y1)))
                    cl.append(f"{w['start']:.1f}s {w['word']}")
            if crops:
                ch = crops[0].height
                canvas = Image.new("RGB", (crops[0].width, (ch + 4) * len(crops)), (30, 30, 30))
                for i, c in enumerate(crops):
                    canvas.paste(c, (0, i * (ch + 4)))
                canvas.save(os.path.join(out, "caption-crops.jpg"), quality=90)
                files["caption_crops"] = "caption-crops.jpg"

    result = {"file": os.path.basename(video), "source_path": video, "meta": meta, "scene_threshold": threshold, "shots": stats,
              "shot_list": shot_info, "pauses": pauses, "transcript": text, "words": words,
              "transcript_engine": engine, "audio": {"loudness": lo, **ah}, "zooms": zsum,
              "caption_guess": cap, "grade": {"overall": allg}, "files": files}
    save_json(result, os.path.join(out, "decode.json"))
    save_json({"engine": engine, "text": text, "words": words}, os.path.join(out, "words.json"))
    print(f"[decode] wrote {os.path.join(out, 'decode.json')}")
    return result


def json_load(p):
    import json
    return json.load(open(p))


def main():
    ap = argparse.ArgumentParser(description="Measure the edit of one video (cuts, words, audio, zooms, grade, caption band).")
    ap.add_argument("video")
    ap.add_argument("--out", required=True, help="output folder")
    ap.add_argument("--threshold", type=float, default=0.25,
                    help="scene score for a cut, 0 to 1 (default 0.25). Lower finds more cuts.")
    ap.add_argument("--model", default="base", help="whisper model: tiny, base, small (default base)")
    ap.add_argument("--no-transcribe", action="store_true", help="skip word timing")
    ap.add_argument("--words", help="reuse a words.json instead of transcribing")
    ap.add_argument("--no-images", action="store_true")
    a = ap.parse_args()
    if not os.path.exists(a.video):
        sys.exit(f"File not found: {a.video}")
    decode_video(a.video, a.out, a.threshold, a.model, not a.no_transcribe, a.words, not a.no_images)


if __name__ == "__main__":
    main()
