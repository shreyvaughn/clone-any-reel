#!/usr/bin/env python3
"""apply.py: apply a measured edit template to your raw talking-head recording.

What it does, all local:
  1. word timing of your raw take (faster-whisper or mlx-whisper)
  2. tighten pauses to the template pause cap, add jump cuts at the template pace
  3. reframe to 1080x1920 at the template face framing
  4. punch zooms at the template rhythm
  5. word-synced captions drawn with Pillow (no drawtext or libass needed)
  6. optional SFX on cuts from your own folder
  7. loudness to the template LUFS
Also writes EDIT-PLAN.md (what was applied plus b-roll and graphic slots) and draft-words.json.

Usage:
  apply.py <raw> --template template.json --out draft.mp4 [--sfx-dir dir] [--face X,Y,H] [--font file.ttf]
  apply.py <raw> --probe --out outdir      (writes a gridded frame so you can read the face position)
"""
import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (NO_WHISPER_MSG, find_font, font_for_cap_height, grab_frame, grid_overlay, load_font, need,
                    probe, read_frames, save_json, sh, transcribe)

W, H, FPS = 1080, 1920, 30

DEFAULTS = {
    "canvas": {"width": 1080, "height": 1920, "fps": 30},
    "framing": {"face_center_x_pct": 50, "face_center_y_pct": 40, "face_height_pct": 24},
    "hook": {"first_cut_s": 2.0, "punch_first_shot": False, "text_y_pct": 22, "text_size_pct": 4.5,
             "text_duration_s": 2.5},
    "pacing": {"cuts_per_10s": 3.0, "median_shot_s": 3.0, "p90_shot_s": 5.0, "pause_cap_s": 0.25},
    "captions": {"enabled": True, "words_per_line": 2, "case": "upper", "font_style": "sans-bold",
                 "size_pct_of_frame_height": 3.2, "y_center_pct": 68, "color": "#FFFFFF",
                 "highlight_color": "#FFD400", "highlight_rule": "current_word", "highlight_style": "color",
                 "stroke_color": "#000000", "stroke_pct_of_cap_height": 14, "shadow": False,
                 "entry_animation": "none", "max_width_pct": 86},
    "zooms": {"type": "jump", "punch_scale": 1.12, "duration_s": 0.25, "per_10s": 2.0, "alternate_on_cuts": False},
    "sfx": {"hits_per_10s": 0.0, "on": "cuts", "level_db_vs_voice": -12},
    "grade": {"apply": False},
    "loudness": {"lufs": -14, "true_peak_db": -1.5},
    "cta": {"text_y_pct": 70, "text_size_pct": 4.5, "duration_s": 2.5},
}


def merge(a, b):
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


# ---------------------------------------------------------------- planning
def plan_runs(words, dur, cap, lead=0.0):
    """Speech runs: stretches of source time to keep. Pauses longer than cap are cut down to cap."""
    cap = max(cap, 0.16)
    half = cap / 2
    if not words:
        return [(0.0, dur)]
    runs = []
    start = max(0.0, words[0]["start"] - half)
    for a, b in zip(words, words[1:]):
        gap = b["start"] - a["end"]
        if gap > cap:
            runs.append((start, a["end"] + half))
            start = b["start"] - half
    runs.append((start, min(dur, words[-1]["end"] + half)))
    return runs


def split_run(a, b, words, target, min_shot):
    """Split one run at word gaps so pieces are near the target shot length."""
    D = b - a
    n = max(1, int(round(D / target)))
    if n == 1:
        return [(a, b)]
    cand = []
    for x, y in zip(words, words[1:]):
        if a + min_shot < x["end"] and y["start"] < b - min_shot:
            g = max(0.0, y["start"] - x["end"])
            punct = 1 if x["word"].endswith((".", "?", "!", ",", ":")) else 0
            cand.append(((x["end"] + y["start"]) / 2, g + 0.15 * punct))
    cuts, last = [], a
    for i in range(1, n):
        ideal = a + D * i / n
        pool = [c for c in cand if c[0] - last >= min_shot and b - c[0] >= min_shot * 0.9]
        if not pool:
            break
        best = min(pool, key=lambda c: abs(c[0] - ideal) - 0.5 * c[1])
        if abs(best[0] - ideal) > D / n * 0.6:
            continue
        cuts.append(best[0])
        last = best[0]
    pts = [a] + cuts + [b]
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def quantize(shots):
    """Round every shot length to the frame grid so audio and video stay in sync."""
    out = []
    for (a, b, *rest) in shots:
        n = max(2, int(round((b - a) * FPS)))
        out.append((a, a + n / FPS, *rest))
    return out


def build_plan(words, dur, tpl):
    pc = tpl["pacing"]
    runs = plan_runs(words, dur, pc["pause_cap_s"])
    target = max(0.8, pc.get("median_shot_s") or 3.0)
    min_shot = max(0.5, 0.4 * target)
    first_cut = tpl["hook"].get("first_cut_s")
    shots = []
    for ri, (a, b) in enumerate(runs):
        pieces = split_run(a, b, words, target, min_shot)
        for pi, (x, y) in enumerate(pieces):
            shots.append({"src_start": x, "src_end": y, "run": ri, "joins_prev": pi > 0})
    # force a first cut near the hook time when the opening shot is long
    if shots and first_cut:
        s0 = shots[0]
        if s0["src_end"] - s0["src_start"] > first_cut + min_shot:
            cands = [(x["end"] + y["start"]) / 2 for x, y in zip(words, words[1:])
                     if abs((x["end"] + y["start"]) / 2 - (s0["src_start"] + first_cut)) < 0.9
                     and s0["src_start"] + 0.6 < (x["end"] + y["start"]) / 2 < s0["src_end"] - min_shot]
            if cands:
                c = min(cands, key=lambda t: abs(t - (s0["src_start"] + first_cut)))
                shots[0:1] = [{**s0, "src_end": c}, {**s0, "src_start": c, "joins_prev": True}]
    # quantise
    t = 0.0
    for s in shots:
        n = max(2, int(round((s["src_end"] - s["src_start"]) * FPS)))
        s["src_end"] = s["src_start"] + n / FPS
        s["out_start"], s["out_end"] = t, t + n / FPS
        t += n / FPS
    # zooms
    z = tpl["zooms"]
    n_sh = len(shots)
    total = t
    target_n = z["per_10s"] * total / 10.0
    ratio = min(1.0, target_n / max(1, n_sh)) if z["type"] != "none" else 0.0
    if z.get("alternate_on_cuts") and z["type"] != "none":
        ratio = 0.5  # every second shot is punched in, so every cut is visible
    acc = 0.0
    fc_ = tpl["hook"].get("first_cut_s") or 0
    started = False
    for i, s in enumerate(shots):
        if fc_ and not started and z["type"] != "none" and z.get("alternate_on_cuts"):
            # keep the opening shot calm until the template's first cut time
            if s["out_start"] + 0.3 < fc_:
                s["zoom"], s["zoom_type"] = 1.0, "none"
                continue
            started, acc = True, 0.5
        acc += ratio
        punch = acc >= 1.0 - 1e-9 or (i == 0 and tpl["hook"].get("punch_first_shot"))
        if acc >= 1.0 - 1e-9:
            acc -= 1.0
        s["zoom"] = z["punch_scale"] if punch else 1.0
        s["zoom_type"] = z["type"] if punch else "none"
    return shots, total


# ---------------------------------------------------------------- reframing
def reframe_params(src_w, src_h, face, tpl):
    """Crop window in source pixels so the face lands where the template says."""
    fx, fy, fh = face  # percent of source
    fr = tpl["framing"]
    face_px = max(8.0, fh / 100 * src_h)
    want_px = fr["face_height_pct"] / 100 * H
    k = want_px / face_px  # output pixels per source pixel
    k = min(k, fr.get("max_upscale", 3.2) * 1.0)  # do not blow the source up beyond this
    k = max(k, H / src_h, W / src_w)  # window cannot exceed the source
    return k, fx / 100 * src_w, fy / 100 * src_h, fr["face_center_x_pct"] / 100, fr["face_center_y_pct"] / 100


def shot_filter(src_w, src_h, rp, zoom, ztype, zdur, shot_len, grade_f):
    k, fx, fy, ax, ay = rp
    z = zoom if ztype == "jump" else 1.0
    kk = k * z
    cw, ch = W / kk, H / kk
    x0 = min(max(0.0, fx - ax * cw), src_w - cw)
    y0 = min(max(0.0, fy - ay * ch), src_h - ch)
    vf = [f"fps={FPS}"]
    if ztype == "ramp" and zoom > 1.0:
        cw, ch = W / k, H / k
        x0 = min(max(0.0, fx - ax * cw), src_w - cw)
        y0 = min(max(0.0, fy - ay * ch), src_h - ch)
        d = max(0.1, min(zdur, shot_len))
        vf.append(f"crop={cw:.2f}:{ch:.2f}:{x0:.2f}:{y0:.2f}")
        vf.append(f"scale=w='ceil({W}*(1+({zoom}-1)*min(1,t/{d:.3f}))/2)*2':"
                  f"h='ceil({H}*(1+({zoom}-1)*min(1,t/{d:.3f}))/2)*2':eval=frame:flags=bicubic")
        vf.append(f"crop={W}:{H}:{ax}*(iw-{W}):{ay}*(ih-{H})")
    else:
        vf.append(f"crop={cw:.2f}:{ch:.2f}:{x0:.2f}:{y0:.2f}")
        vf.append(f"scale={W}:{H}:flags=lanczos")
    if grade_f:
        vf.append(grade_f)
    vf.append("setsar=1,format=yuv420p")
    return ",".join(vf)


def grade_filter(raw, tpl, ref_frames):
    g = tpl.get("grade", {})
    if not g.get("apply") or not ref_frames:
        return None
    fr = ref_frames
    f = fr.astype(np.float32)
    luma = (0.2126 * f[..., 0] + 0.7152 * f[..., 1] + 0.0722 * f[..., 2]).mean()
    mx, mn = f.max(axis=3), f.min(axis=3)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1), 0).mean()
    warm = (f[..., 0].mean() - f[..., 2].mean()) / 255.0
    parts = []
    if g.get("mean_luma"):
        parts.append(f"brightness={float(np.clip((g['mean_luma'] - luma) / 255 * 0.8, -0.12, 0.12)):.3f}")
    if g.get("saturation") and sat > 0.01:
        parts.append(f"saturation={float(np.clip(g['saturation'] / sat, 0.7, 1.4)):.3f}")
    out = ["eq=" + ":".join(parts)] if parts else []
    if g.get("warmth") is not None:
        d = float(np.clip(g["warmth"] - warm, -0.08, 0.08))
        out.append(f"colorchannelmixer=rr={1 + d:.3f}:bb={1 - d:.3f}")
    return ",".join(out) if out else None


# ---------------------------------------------------------------- face finding (optional, needs opencv)
def detect_faces(raw, shots, src_w, src_h):
    """Per shot face (x%, y%, h%) with OpenCV Haar. Returns list (None where nothing found) or None."""
    try:
        import cv2
    except ImportError:
        return None
    cas = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    out = []
    for s in shots:
        found = []
        for f in (0.2, 0.5, 0.8):
            t = s["src_start"] + (s["src_end"] - s["src_start"]) * f
            r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", raw, "-frames:v", "1",
                                "-vf", "scale=1280:-2", "-f", "image2pipe", "-vcodec", "bmp", "-"], capture_output=True)
            img = cv2.imdecode(np.frombuffer(r.stdout, np.uint8), cv2.IMREAD_GRAYSCALE)
            if img is None:
                continue
            ih, iw = img.shape
            boxes = cas.detectMultiScale(img, 1.1, 6, minSize=(int(iw * 0.02), int(iw * 0.02)))
            if len(boxes):
                x, y, w_, h_ = max(boxes, key=lambda b: b[2] * b[3])
                found.append(((x + w_ / 2) / iw * 100, (y + h_ * 0.42) / ih * 100, h_ / 0.75 / ih * 100))
        out.append(tuple(float(np.median([f[i] for f in found])) for i in range(3)) if found else None)
    return out


# ---------------------------------------------------------------- captions
def chunk_words(words, n, gap_break=0.5):
    chunks, cur = [], []
    for w in words:
        if cur and w["start"] - cur[-1]["end"] > gap_break:
            chunks.append(cur)
            cur = []
        cur.append(w)
        if len(cur) >= n or w["word"].endswith((".", "?", "!", ",", ":", ";")):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def style_text(t, case):
    t = t.strip()
    if case == "upper":
        return t.upper()
    if case == "lower":
        return t.lower()
    if case == "title":
        return t.title()
    return t


def is_key(word):
    w = word.strip(".,?!:;\"'")
    return any(c.isdigit() for c in w) or (len(w) > 1 and w.isupper()) or len(w) >= 8


def render_caption(texts, hi_idx, cs, font, fontpath, band_h):
    """One caption state. texts: list of words. hi_idx: index to highlight or None."""
    img = Image.new("RGBA", (W, band_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cap = hex_rgb(cs["color"])
    hic = hex_rgb(cs["highlight_color"])
    stroke_c = hex_rgb(cs["stroke_color"])
    sw = int(round(font.size * 0.0 + cs["_cap_px"] * cs["stroke_pct_of_cap_height"] / 100)) if cs["stroke_pct_of_cap_height"] else 0
    space = d.textlength(" ", font=font)
    f = font
    widths = [d.textlength(t, font=f) for t in texts]
    total = sum(widths) + space * (len(texts) - 1)
    maxw = W * cs["max_width_pct"] / 100
    if total > maxw:  # shrink to fit
        f = load_font(fontpath, f.size * maxw / total)
        space = d.textlength(" ", font=f)
        widths = [d.textlength(t, font=f) for t in texts]
        total = sum(widths) + space * (len(texts) - 1)
    x = (W - total) / 2
    bb = f.getbbox("Hx")
    ty = (band_h - (bb[3] - bb[1])) / 2 - bb[1]
    layers = []
    for i, (t, wd) in enumerate(zip(texts, widths)):
        hi = hi_idx is not None and (i == hi_idx if cs["highlight_rule"] == "current_word" else False)
        if cs["highlight_rule"] == "key_words":
            hi = is_key(t)
        col = cap
        if hi and cs["highlight_style"] == "pill":
            pad = f.size * 0.18
            d.rounded_rectangle([x - pad, ty + bb[1] - pad * 0.6, x + wd + pad, ty + bb[3] + pad * 0.6],
                                radius=f.size * 0.25, fill=hic)
            col = hex_rgb(cs.get("pill_text_color", "#FFFFFF"))
        elif hi:
            col = hic
        layers.append((x, t, col))
        x += wd + space
    if cs.get("shadow"):
        sh_img = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh_img)
        for x, t, _ in layers:
            sd.text((x + 3, ty + 5), t, font=f, fill=(0, 0, 0, 200))
        img.alpha_composite(sh_img.filter(ImageFilter.GaussianBlur(4)))
    for x, t, col in layers:
        kw = {"stroke_width": sw, "stroke_fill": stroke_c} if sw else {}
        d.text((x, ty), t, font=f, fill=col, **kw)
    return img


def render_block(text, size_pct, y_pct, cs, fontpath, color=None):
    """Hook or CTA text block: wrapped, centred, same look as captions."""
    cap_px = size_pct / 100 * H
    font = font_for_cap_height(fontpath, cap_px)
    band_h = int(cap_px * 6)
    words = text.split()
    lines, cur = [], ""
    probe_d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    for w_ in words:
        t = (cur + " " + w_).strip()
        if probe_d.textlength(t, font=font) > W * 0.84 and cur:
            lines.append(cur)
            cur = w_
        else:
            cur = t
    lines.append(cur)
    lh = int(cap_px * 1.55)
    band_h = lh * len(lines) + int(cap_px)
    img = Image.new("RGBA", (W, band_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    sw = max(1, int(cap_px * cs["stroke_pct_of_cap_height"] / 100)) if cs["stroke_pct_of_cap_height"] else 0
    for i, ln in enumerate(lines):
        ln = style_text(ln, cs["case"])
        tw = d.textlength(ln, font=font)
        kw = {"stroke_width": sw, "stroke_fill": hex_rgb(cs["stroke_color"])} if sw else {}
        d.text(((W - tw) / 2, i * lh + cap_px * 0.3), ln, font=font, fill=hex_rgb(color or cs["color"]), **kw)
    return img, int(y_pct / 100 * H - band_h / 2)


# ---------------------------------------------------------------- audio
def build_audio(raw, runs_out, work):
    """Concatenate kept source ranges with short fades. Returns wav path."""
    fc = []
    for i, (a, b) in enumerate(runs_out):
        d = b - a
        fc.append(f"[0:a]atrim={a:.4f}:{b:.4f},asetpts=PTS-STARTPTS,"
                  f"afade=t=in:d=0.008,afade=t=out:st={max(0, d - 0.008):.4f}:d=0.008[a{i}]")
    fc.append("".join(f"[a{i}]" for i in range(len(runs_out))) + f"concat=n={len(runs_out)}:v=0:a=1[out]")
    wav = os.path.join(work, "voice.wav")
    r = sh(["ffmpeg", "-y", "-v", "error", "-i", raw, "-filter_complex", ";".join(fc), "-map", "[out]",
            "-ar", "48000", "-ac", "2", wav])
    if not os.path.exists(wav):
        sys.exit("audio build failed:\n" + r.stderr[-600:])
    return wav


def read_wav(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-ac", "2", "-ar", "48000", "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()


def write_wav(x, path):
    p = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", "48000", "-ac", "2", "-i", "-", path],
                         stdin=subprocess.PIPE)
    p.communicate(np.clip(x, -1, 1).astype(np.float32).tobytes())


def mix_sfx(voice_wav, sfx_dir, times, level_db, out_wav):
    files = sorted(os.path.join(sfx_dir, f) for f in os.listdir(sfx_dir)
                   if f.lower().endswith((".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg")))
    if not files or not times:
        return voice_wav, 0
    v = read_wav(voice_wav)
    act = np.abs(v).max(axis=1) > 0.02
    vrms = float(np.sqrt(np.mean(v[act] ** 2))) if act.any() else 0.1
    rng = random.Random(7)
    cache = {}
    n = 0
    for t in times:
        f = rng.choice(files)
        if f not in cache:
            s = read_wav(f)[: 48000 * 3]
            rms = float(np.sqrt(np.mean(s ** 2))) + 1e-9
            cache[f] = s * (vrms * 10 ** (level_db / 20) / rms)
        s = cache[f]
        i = int(t * 48000)
        if i + len(s) > len(v):
            s = s[: max(0, len(v) - i)]
        v[i:i + len(s)] += s
        n += 1
    write_wav(v, out_wav)
    return out_wav, n


def loudnorm(inp, out, lufs, tp):
    import re
    r = sh(["ffmpeg", "-nostats", "-i", inp, "-af", f"loudnorm=I={lufs}:TP={tp}:LRA=11:print_format=json",
            "-f", "null", "-"])
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr, re.S)
    if m:
        j = json.loads(m.group(0))
        af = (f"loudnorm=I={lufs}:TP={tp}:LRA=11:measured_I={j['input_i']}:measured_TP={j['input_tp']}:"
              f"measured_LRA={j['input_lra']}:measured_thresh={j['input_thresh']}:offset={j['target_offset']}:linear=true")
    else:
        af = f"loudnorm=I={lufs}:TP={tp}:LRA=11"
    sh(["ffmpeg", "-y", "-v", "error", "-i", inp, "-af", af, "-ar", "48000", out])
    return out


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Apply an edit template to a raw talking-head recording.")
    ap.add_argument("raw")
    ap.add_argument("--template", help="template.json")
    ap.add_argument("--out", required=True, help="draft.mp4 path (or an output folder with --probe)")
    ap.add_argument("--sfx-dir", help="folder of your own SFX files (wav, mp3 ...)")
    ap.add_argument("--face", help="face in the raw frame as X,Y,H in percent: centre x, centre y, face height. "
                                   "Default 50,38,25. Use --probe to read it off a gridded frame.")
    ap.add_argument("--font", help="path to a .ttf or .otf for captions (for example a Google Font)")
    ap.add_argument("--model", default="base", help="whisper model (default base)")
    ap.add_argument("--words", help="reuse a words.json from an earlier run")
    ap.add_argument("--hook-text", help="optional text for the first seconds")
    ap.add_argument("--cta-text", help="optional text for the last seconds")
    ap.add_argument("--probe", action="store_true", help="only write a gridded frame, then stop")
    ap.add_argument("--keep-work", action="store_true")
    a = ap.parse_args()
    need("ffmpeg")
    raw = os.path.abspath(a.raw)
    if not os.path.exists(raw):
        sys.exit(f"File not found: {raw}")
    meta = probe(raw)

    if a.probe:
        os.makedirs(a.out, exist_ok=True)
        ims = [grid_overlay(grab_frame(raw, meta["duration"] * p, 800)) for p in (0.15, 0.5)]
        p = os.path.join(a.out, "raw-grid.jpg")
        wide = Image.new("RGB", (sum(i.width for i in ims), ims[0].height))
        x = 0
        for i in ims:
            wide.paste(i, (x, 0))
            x += i.width
        wide.save(p, quality=90)
        print(f"wrote {p}. Read the face centre x, centre y and face height (hair to chin) in percent, "
              f"then pass --face X,Y,H")
        return

    if not a.template or not os.path.exists(a.template):
        sys.exit("Pass --template template.json")
    tpl = merge(DEFAULTS, json.load(open(a.template)))
    out = os.path.abspath(a.out)
    outdir = os.path.dirname(out)
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="car_", dir=outdir)

    # words
    words_json = a.words or os.path.join(outdir, "raw-words.json")
    if os.path.exists(words_json):
        words = json.load(open(words_json))["words"]
    else:
        print("[apply] transcribing the raw take ...")
        t = transcribe(raw, a.model)
        if t is None:
            sys.exit(NO_WHISPER_MSG + " apply.py needs word timing.")
        words = t["words"]
        save_json(t, words_json)
    words = [w for w in words if w["word"]]
    print(f"[apply] {len(words)} words")

    shots, total = build_plan(words, meta["duration"], tpl)
    print(f"[apply] {len(shots)} shots, {total:.1f} s (raw {meta['duration']:.1f} s)")

    warn = []
    face = tuple(float(x) for x in a.face.split(",")) if a.face else (50.0, 38.0, 25.0)
    faces = None
    if not a.face:
        print("[apply] looking for your face in each shot (OpenCV) ...")
        faces = detect_faces(raw, shots, meta["width"], meta["height"])
        if faces is None:
            warn.append("OpenCV is not installed, so no face finding. Using face 50,38,25. Run --probe and pass --face X,Y,H.")
        else:
            got = [f for f in faces if f]
            if got:
                gh = float(np.median([f[2] for f in got]))
                last = (got[0][0], got[0][1])
                for i, f in enumerate(faces):
                    if f:
                        last = (f[0], f[1])
                    faces[i] = (last[0], last[1], gh)
                for rn in {sh_["run"] for sh_ in shots}:  # one crop per speech run, so same-scale cuts stay calm
                    idx = [i for i, sh_ in enumerate(shots) if sh_["run"] == rn and faces[i]]
                    if idx:
                        mx_ = float(np.median([faces[i][0] for i in idx]))
                        my_ = float(np.median([faces[i][1] for i in idx]))
                        for i, sh_ in enumerate(shots):
                            if sh_["run"] == rn:
                                faces[i] = (mx_, my_, gh)
                face = (float(np.median([f[0] for f in got])), float(np.median([f[1] for f in got])), gh)
                print(f"[apply] face found in {len(got)} of {len(faces)} shots, median {face[0]:.0f},{face[1]:.0f},{face[2]:.0f}")
            else:
                faces = None
                warn.append("No face found. Using face 50,38,25. Run --probe and pass --face X,Y,H.")
    rps = [reframe_params(meta["width"], meta["height"], (faces[i] if faces else face), tpl) for i in range(len(shots))]
    rp = reframe_params(meta["width"], meta["height"], face, tpl)
    if rp[0] > 2.6:
        warn.append(f"The crop upscales the raw frame {rp[0]:.1f}x, so it will look soft and your face will be "
                    f"smaller than the template wants (limit framing.max_upscale = {tpl['framing'].get('max_upscale', 3.2)}). "
                    f"Record closer to the camera for a closer match.")
    sample = read_frames(raw, 1, 160, 90, start=meta["duration"] * 0.3, dur=3)
    gfilter = grade_filter(raw, tpl, sample)

    # video clips
    clips = []
    for i, s in enumerate(shots):
        d = s["src_end"] - s["src_start"]
        vf = shot_filter(meta["width"], meta["height"], rps[i], s["zoom"], s["zoom_type"],
                         tpl["zooms"]["duration_s"], d, gfilter)
        p = os.path.join(work, f"clip{i:04d}.mp4")
        r = sh(["ffmpeg", "-y", "-v", "error", "-ss", f"{s['src_start']:.4f}", "-t", f"{d:.4f}", "-i", raw,
                "-an", "-vf", vf, "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
                "-pix_fmt", "yuv420p", p])
        if not os.path.exists(p):
            sys.exit(f"clip {i} failed:\n{r.stderr[-800:]}")
        clips.append(p)
        print(f"\r[apply] clips {i + 1}/{len(shots)}", end="", flush=True)
    print()
    lst = os.path.join(work, "list.txt")
    open(lst, "w").write("\n".join(f"file '{c}'" for c in clips))
    body = os.path.join(work, "body.mp4")
    sh(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", body])

    # audio: merge adjacent shots into runs
    runs = []
    for s in shots:
        if runs and s["joins_prev"] and abs(runs[-1][1] - s["src_start"]) < 1e-6:
            runs[-1][1] = s["src_end"]
        else:
            runs.append([s["src_start"], s["src_end"]])
    voice = build_audio(raw, runs, work) if meta["has_audio"] else None

    # word map: source time -> output time
    def to_out(t):
        for s in shots:
            if s["src_start"] - 1e-6 <= t <= s["src_end"] + 1e-6:
                return s["out_start"] + (t - s["src_start"])
        return None
    ow = []
    for w in words:
        a_, b_ = to_out(w["start"]), to_out(w["end"] - 1e-3)
        if a_ is not None:
            ow.append({"start": round(a_, 3), "end": round(b_ if b_ is not None else a_ + 0.2, 3), "word": w["word"]})

    cuts_out = [s["out_start"] for s in shots[1:]]
    # sfx
    n_sfx = 0
    if voice and a.sfx_dir:
        rng = random.Random(3)
        hits = tpl["sfx"]["hits_per_10s"] * total / 10
        if tpl["sfx"]["on"] == "words":
            pool = [w["start"] for w in ow if is_key(w["word"])]
        else:
            pool = cuts_out
        times = sorted(rng.sample(pool, min(len(pool), int(round(hits))))) if pool else []
        voice, n_sfx = mix_sfx(voice, os.path.expanduser(a.sfx_dir), times, tpl["sfx"]["level_db_vs_voice"],
                               os.path.join(work, "mix.wav"))
    audio = None
    if voice:
        audio = loudnorm(voice, os.path.join(work, "final.wav"), tpl["loudness"]["lufs"], tpl["loudness"]["true_peak_db"])

    # captions
    cs = dict(tpl["captions"])
    fontpath = find_font(cs["font_style"], a.font or cs.get("font_file"))
    if not fontpath:
        print("[apply] no TrueType font found, using the Pillow default. Pass --font for a better look.")
    cap_px = cs["size_pct_of_frame_height"] / 100 * H
    cs["_cap_px"] = cap_px
    font = font_for_cap_height(fontpath, cap_px)
    band_h = int(cap_px * 3.2)
    overlays = []  # (png, start, end, x, y_expr_base)
    if cs["enabled"]:
        y0 = int(cs["y_center_pct"] / 100 * H - band_h / 2)
        for ch in chunk_words(ow, cs["words_per_line"]):
            texts = [style_text(w["word"], cs["case"]) for w in ch]
            for k, w in enumerate(ch):
                st = w["start"] if k else ch[0]["start"]
                en = ch[k + 1]["start"] if k + 1 < len(ch) else min(ch[-1]["end"] + 0.18, total)
                if cs["highlight_rule"] not in ("current_word",) and k > 0:
                    continue
                if cs["highlight_rule"] != "current_word":
                    en = min(ch[-1]["end"] + 0.18, total)
                img = render_caption(texts, k if cs["highlight_rule"] == "current_word" else None, cs, font,
                                     fontpath, band_h)
                p = os.path.join(work, f"cap{len(overlays):04d}.png")
                img.save(p)
                overlays.append((p, st, en, y0, ch[0]["start"]))
    extra = []
    if a.hook_text:
        img, y = render_block(a.hook_text, tpl["hook"]["text_size_pct"], tpl["hook"]["text_y_pct"], cs, fontpath)
        p = os.path.join(work, "hook.png")
        img.save(p)
        extra.append((p, 0.0, min(total, tpl["hook"]["text_duration_s"]), y, 0.0))
    if a.cta_text:
        img, y = render_block(a.cta_text, tpl["cta"]["text_size_pct"], tpl["cta"]["text_y_pct"], cs, fontpath,
                              cs["highlight_color"])
        p = os.path.join(work, "cta.png")
        img.save(p)
        extra.append((p, max(0, total - tpl["cta"]["duration_s"]), total, y, max(0, total - tpl["cta"]["duration_s"])))
    allov = overlays + extra
    anim = cs["entry_animation"]
    inputs = ["-i", body]
    for o in allov:
        inputs += ["-i", o[0]]
    if audio:
        inputs += ["-i", audio]
    fc, cur = [], "0:v"
    for i, (p, st, en, y, t_in) in enumerate(allov):
        if anim in ("slide_up", "pop") and p.endswith(tuple(f"cap{j:04d}.png" for j in range(len(overlays)))):
            trav = 34 if anim == "slide_up" else 16
            yexp = f"{y}+if(lt(t-{t_in:.3f},0.12),(0.12-(t-{t_in:.3f}))/0.12*{trav},0)"
        else:
            yexp = f"{y}"
        nxt = f"v{i + 1}"
        fc.append(f"[{cur}][{i + 1}:v]overlay=x=0:y='{yexp}':enable='between(t,{st:.3f},{en:.3f})'[{nxt}]")
        cur = nxt
    if not fc:
        fc, cur = ["[0:v]null[v1]"], "v1"
    cmd = ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(fc), "-map", f"[{cur}]"]
    if audio:
        cmd += ["-map", f"{len(allov) + 1}:a", "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-movflags", "+faststart", "-shortest", out]
    print(f"[apply] final render with {len(allov)} text overlays ...")
    r = sh(cmd)
    if not os.path.exists(out):
        sys.exit("final render failed:\n" + r.stderr[-1000:])

    save_json({"engine": "apply", "text": " ".join(w["word"] for w in ow), "words": ow},
              os.path.join(outdir, "draft-words.json"))
    save_json({"shots": shots, "total_s": total, "face": face, "reframe_scale": rp[0], "sfx_hits": n_sfx},
              os.path.join(outdir, "draft-plan.json"))
    write_plan(os.path.join(outdir, "EDIT-PLAN.md"), tpl, shots, total, ow, meta, face, rp, n_sfx, a, warn, bool(fontpath))
    if not a.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    print(f"[apply] done: {out}  ({total:.1f} s)")
    for w_ in warn:
        print("[apply] WARNING:", w_)


# ---------------------------------------------------------------- plan doc
def write_plan(path, tpl, shots, total, ow, meta, face, rp, n_sfx, a, warn, has_font):
    L = []
    L.append("# Edit plan\n")
    L.append("## Applied\n")
    L.append(f"- Raw take {meta['duration']:.1f} s, {meta['width']}x{meta['height']}. Draft {total:.1f} s at {W}x{H}, {FPS} fps.")
    L.append(f"- Pauses cut down to a cap of {max(tpl['pacing']['pause_cap_s'], 0.16):.2f} s.")
    cps = (len(shots) - 1) / total * 10 if total else 0
    L.append(f"- {len(shots)} shots, {cps:.1f} cuts per 10 s (template {tpl['pacing']['cuts_per_10s']}).")
    nz = sum(1 for s in shots if s["zoom"] > 1.0)
    L.append(f"- {nz} punch zooms, type {tpl['zooms']['type']}, scale {tpl['zooms']['punch_scale']}.")
    L.append(f"- Framing: face at x {tpl['framing']['face_center_x_pct']}%, y {tpl['framing']['face_center_y_pct']}%, "
             f"face height {tpl['framing']['face_height_pct']}% of the frame. Raw face read as {face[0]:.0f},{face[1]:.0f},{face[2]:.0f} "
             f"(x, y, height in percent). Upscale {rp[0]:.2f}x.")
    c = tpl["captions"]
    L.append(f"- Captions: {c['words_per_line']} words per line, case {c['case']}, cap height {c['size_pct_of_frame_height']}% "
             f"of frame height, centre y {c['y_center_pct']}%, highlight {c['highlight_rule']} ({c['highlight_style']}).")
    L.append(f"- Loudness target {tpl['loudness']['lufs']} LUFS.")
    L.append(f"- SFX mixed in: {n_sfx}." + ("" if a.sfx_dir else " No --sfx-dir given. Suggested hit times are listed below."))
    for w_ in warn:
        L.append(f"- Warning: {w_}")
    if not has_font:
        L.append("- No TrueType font was found. Captions used the Pillow default. Pass --font.")
    L.append("\n## Shots\n")
    L.append("| # | out start | out end | zoom |")
    L.append("|---|---|---|---|")
    for i, s in enumerate(shots, 1):
        L.append(f"| {i} | {s['out_start']:.2f} | {s['out_end']:.2f} | {s['zoom'] if s['zoom'] > 1 else '-'} |")

    # b-roll slots
    b = tpl.get("broll", {})
    share = b.get("share_of_runtime", 0) or 0
    L.append("\n## B-roll and graphic slots (needs a human or another tool)\n")
    if share <= 0:
        L.append("The template has no b-roll pattern. Nothing to add.")
    else:
        slot = max(1.5, b.get("median_slot_s", 3.0))
        n = max(1, int(round(share * total / slot)))
        L.append(f"Template: about {share * 100:.0f}% of runtime is b-roll or graphics, slots near {slot:.1f} s, "
                 f"layout {b.get('layout', 'n/a')}, placement {b.get('placement', 'n/a')}. {b.get('notes', '')}\n")
        sent_ends = [w["end"] for w in ow if w["word"].endswith((".", "?", "!"))]
        step = total / n
        used = 0.0
        for i in range(n):
            ideal = i * step + step * 0.15
            pool = [t for t in sent_ends if abs(t - ideal) < step * 0.5 and t >= used] or [ideal]
            st = max(used, min(pool, key=lambda t: abs(t - ideal)) if pool else ideal)
            en = min(total - 0.3, st + slot)
            if en - st < 1.0:
                continue
            used = en + 0.3
            said = [w for w in ow if st - 0.1 <= w["start"] <= en]
            key = max((w["word"].strip(".,?!") for w in said), key=len, default="")
            line = " ".join(w["word"] for w in said)
            L.append(f"- {st:.1f} to {en:.1f} s: show a {b.get('layout', 'screen or graphic')} for \"{line}\". "
                     f"Key word: {key}.")
    # sfx suggestions
    if tpl["sfx"]["hits_per_10s"] > 0 and not a.sfx_dir:
        L.append("\n## Suggested SFX times\n")
        want = int(round(tpl["sfx"]["hits_per_10s"] * total / 10))
        cuts = [s["out_start"] for s in shots[1:]]
        L.append(", ".join(f"{t:.1f}" for t in cuts[:want]) + " s (on cuts).")
    L.append("\n## Not done by this script\n")
    L.append("- Music, custom graphics, screen recordings, b-roll footage and logos. Add them by hand or with another tool.")
    L.append("- Face tracking. The crop is fixed per shot. If you move in frame, set --face to your average position.")
    open(path, "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
