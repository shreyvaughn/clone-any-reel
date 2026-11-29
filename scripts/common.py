"""Shared helpers for clone-any-reel. Local only. No network calls."""
import json
import os
import re
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def need(tool):
    from shutil import which
    if not which(tool):
        sys.exit(f"{tool} not found. Install ffmpeg (it ships ffprobe) and try again.")


def probe(path):
    need("ffprobe")
    r = sh(["ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate:stream_tags=rotate:stream_side_data=rotation",
            "-show_entries", "format=duration", "-of", "json", path])
    if r.returncode != 0 or not r.stdout.strip():
        sys.exit(f"ffprobe could not read {path}")
    j = json.loads(r.stdout)
    st = j["streams"][0]
    num, den = st["r_frame_rate"].split("/")
    fps = float(num) / float(den or 1)
    w, h = int(st["width"]), int(st["height"])
    rot = 0
    for sd in st.get("side_data_list", []) or []:
        rot = int(sd.get("rotation", rot))
    if str(st.get("tags", {}).get("rotate", "")) in ("90", "270") or abs(rot) in (90, 270):
        w, h = h, w
    dur = float(j["format"]["duration"])
    has_audio = bool(sh(["ffprobe", "-v", "error", "-select_streams", "a:0",
                         "-show_entries", "stream=codec_type", "-of", "csv=p=0", path]).stdout.strip())
    return {"duration": round(dur, 3), "fps": round(fps, 3), "width": w, "height": h,
            "aspect": "9:16" if h > w else "16:9" if w > h else "1:1", "has_audio": has_audio}


def read_frames(path, fps, w, h, pix="rgb24", start=None, dur=None):
    """Decode a video to a numpy array of small frames. Returns (N, h, w, C) uint8."""
    ch = 3 if pix == "rgb24" else 1
    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start}"]
    if dur is not None:
        cmd += ["-t", f"{dur}"]
    cmd += ["-i", path, "-an", "-vf", f"fps={fps},scale={w}:{h}:flags=area",
            "-f", "rawvideo", "-pix_fmt", pix, "-"]
    r = subprocess.run(cmd, capture_output=True)
    buf = np.frombuffer(r.stdout, dtype=np.uint8)
    n = len(buf) // (w * h * ch)
    return buf[: n * w * h * ch].reshape(n, h, w, ch)


def pct(vals, p):
    return float(np.percentile(vals, p)) if len(vals) else None


def save_json(obj, path):
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


# ---------- fonts ----------
FONT_CANDIDATES = {
    "sans-bold": [
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Black.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ],
    "sans": [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ],
    "serif-italic": [
        "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
        "C:/Windows/Fonts/georgiai.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Italic.ttf",
    ],
    "serif-bold-italic": [
        "/System/Library/Fonts/Supplemental/Georgia Bold Italic.ttf",
        "C:/Windows/Fonts/georgiaz.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-BoldItalic.ttf",
    ],
    "serif": [
        "/System/Library/Fonts/Supplemental/Georgia.ttf",
        "C:/Windows/Fonts/georgia.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    ],
    "mono": [
        "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
        "C:/Windows/Fonts/consolab.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    ],
}


def find_font(style="sans-bold", font_file=None):
    """Return a font path or None. A user path wins. Else search common system folders."""
    if font_file and os.path.exists(os.path.expanduser(font_file)):
        return os.path.expanduser(font_file)
    for key in (style, "sans-bold", "sans"):
        for p in FONT_CANDIDATES.get(key, []):
            if os.path.exists(p):
                return p
    return None


def load_font(path, size):
    size = max(8, int(size))
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def cap_height(font):
    b = font.getbbox("H")
    return b[3] - b[1]


def font_for_cap_height(path, target_px):
    """Pick the font size whose capital letters are target_px tall."""
    size = max(10, int(target_px * 1.4))
    for _ in range(6):
        f = load_font(path, size)
        ch = cap_height(f)
        if ch <= 0:
            break
        new = max(8, round(size * target_px / ch))
        if new == size:
            break
        size = new
    return load_font(path, size)


# ---------- images ----------
def contact_sheet(images, labels, cols, thumb_w, path):
    """images: list of PIL images. Saves one sheet. Keeps each frame's own aspect."""
    if not images:
        return None
    th = int(thumb_w * images[0].height / images[0].width)
    pad, lab = 6, 16
    rows = (len(images) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (thumb_w + pad) + pad, rows * (th + lab + pad) + pad), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    f = load_font(find_font("sans"), 12)
    for i, im in enumerate(images):
        x = pad + (i % cols) * (thumb_w + pad)
        y = pad + (i // cols) * (th + lab + pad)
        sheet.paste(im.resize((thumb_w, th)), (x, y + lab))
        d.text((x + 2, y + 1), labels[i], fill=(255, 255, 255), font=f)
    sheet.save(path, quality=88)
    return path


def grid_overlay(im, step=10):
    """Draw a labelled percent grid so frame positions can be read as numbers."""
    im = im.convert("RGB").copy()
    d = ImageDraw.Draw(im, "RGBA")
    W, H = im.size
    f = load_font(find_font("sans-bold"), max(10, W // 40))
    for p in range(step, 100, step):
        x, y = W * p / 100, H * p / 100
        d.line([(x, 0), (x, H)], fill=(255, 0, 255, 150), width=1)
        d.line([(0, y), (W, y)], fill=(0, 255, 255, 150), width=1)
        d.text((x + 2, 2), str(p), fill=(255, 0, 255, 255), font=f)
        d.text((2, y + 2), str(p), fill=(0, 255, 255, 255), font=f)
    return im


def grab_frame(path, t, w=None):
    vf = f"scale={w}:-2" if w else "null"
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t):.3f}", "-i", path, "-frames:v", "1",
                        "-vf", vf, "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
    if not r.stdout:
        return None
    import io
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


# ---------- loudness ----------
def loudness(path):
    r = sh(["ffmpeg", "-nostats", "-i", path, "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"])
    txt = r.stderr
    i = txt.rfind("Summary:")
    s = txt[i:] if i >= 0 else txt

    def grab(pat):
        m = re.search(pat, s)
        return float(m.group(1)) if m else None
    return {"lufs": grab(r"I:\s+(-?[0-9.]+) LUFS"), "lra": grab(r"LRA:\s+(-?[0-9.]+) LU"),
            "true_peak_db": grab(r"Peak:\s+(-?[0-9.]+) dBFS")}


# ---------- transcription ----------
def transcribe(path, model="base", language=None):
    """Word timings. faster-whisper first, mlx-whisper second. Returns dict or None."""
    wav = path + ".16k.wav"
    r = sh(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-ar", "16000", "-ac", "1", wav])
    if not os.path.exists(wav):
        return None
    try:
        try:
            from faster_whisper import WhisperModel
            m = WhisperModel(model, device="cpu", compute_type="int8")
            import numpy as _np
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
                                 capture_output=True).stdout
            audio = _np.frombuffer(raw, dtype=_np.float32)
            segs, info = m.transcribe(audio, word_timestamps=True, language=language, vad_filter=False,
                                      condition_on_previous_text=False)
            words, text = [], []
            for s in segs:
                text.append(s.text.strip())
                for w in s.words or []:
                    words.append({"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word.strip()})
            return {"engine": "faster-whisper", "model": model, "text": " ".join(text), "words": words}
        except ImportError:
            pass
        try:
            import mlx_whisper
            repo = f"mlx-community/whisper-{model}-mlx"
            j = mlx_whisper.transcribe(wav, path_or_hf_repo=repo, word_timestamps=True, language=language)
            words = []
            for s in j.get("segments", []):
                for w in s.get("words", []) or []:
                    words.append({"start": round(w["start"], 3), "end": round(w["end"], 3),
                                  "word": w["word"].strip()})
            return {"engine": "mlx-whisper", "model": model, "text": j.get("text", "").strip(), "words": words}
        except ImportError:
            return None
    finally:
        if os.path.exists(wav):
            os.remove(wav)


NO_WHISPER_MSG = ("No speech-to-text engine found. Install one: pip install faster-whisper "
                  "(or pip install mlx-whisper on Apple Silicon). Word timing is skipped.")


def word_gaps(words):
    """Gaps between consecutive words. Returns list of (gap_s, after_sentence_end)."""
    out = []
    for a, b in zip(words, words[1:]):
        g = b["start"] - a["end"]
        out.append((max(0.0, g), a["word"].rstrip().endswith((".", "?", "!"))))
    return out
