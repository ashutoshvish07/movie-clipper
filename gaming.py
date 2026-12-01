"""Gaming Shorts editing engine.

Builds real FFmpeg renders for five vertical (1080x1920) layouts:
  split    - Smart Split Screen: streamer facecam on top, gameplay below
  facecam  - Facecam Overlay: full-screen gameplay, facecam in a corner
  crop     - Smart Vertical Crop: 9:16 crop that follows the on-screen action
  blur     - Cinematic Blur: whole landscape frame over a blurred copy
  montage  - Highlight Montage: action crop + tighter dead-air cuts + zoom punches

Also: facecam detection (OpenCV), highlight detection (audio loudness + motion),
action-centred cropping, dead-air trimming, animated word-by-word captions (ASS/libass),
optional background music and loudness normalisation.
Nothing here touches the network except the optional Groq romanisation of captions.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import re
import subprocess
import threading
from functools import lru_cache
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "cache"
ASS_DIR = CACHE_DIR / "ass"
ANALYSIS_DIR = CACHE_DIR / "analysis"
MUSIC_DIR = BASE_DIR / "music"
for _d in (ASS_DIR, ANALYSIS_DIR, MUSIC_DIR):
    _d.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger("clipper")
_NOWIN = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

STYLES = ("split", "facecam", "crop", "blur", "montage")
STYLE_LABELS = {
    "split": "Smart Split Screen", "facecam": "Facecam Overlay", "crop": "Smart Vertical Crop",
    "blur": "Cinematic Blur", "montage": "Highlight Montage",
}
FACECAM_STYLES = ("split", "facecam")

CAPTION_PRESETS = {
    "bold_pop":  {"label": "Bold Pop",  "font": "Arial Black",    "size": 74, "color": "#FFFFFF", "highlight": "#FFE11A", "outline": 6, "box": False, "upper": True},
    "neon":      {"label": "Neon Gamer", "font": "Impact",        "size": 88, "color": "#FFFFFF", "highlight": "#39FF88", "outline": 5, "box": False, "upper": True},
    "clean_box": {"label": "Clean Box", "font": "Segoe UI Black", "size": 62, "color": "#FFFFFF", "highlight": "#FF4D8D", "outline": 0, "box": True,  "upper": False},
    "minimal":   {"label": "Minimal",   "font": "Bahnschrift",    "size": 58, "color": "#FFFFFF", "highlight": "#FFFFFF", "outline": 3, "box": False, "upper": False},
}
CAPTION_FONTS = ("Arial Black", "Impact", "Segoe UI Black", "Bahnschrift", "Trebuchet MS", "Comic Sans MS", "Arial")
SIZE_FACTOR = {"s": 0.82, "m": 1.0, "l": 1.2}
POS_Y = {"top": 0.24, "middle": 0.50, "bottom": 0.70}

DEFAULT_STUDIO = {
    "style": "auto",              # auto = split when a facecam is found, else crop
    "adaptive_layout": True,      # Shorts use a scene-based layout unless a fixed layout is requested
    "highlights": True,           # pick the most exciting moments instead of back-to-back cuts
    "stt": "local",               # speech-to-text: local (private, on this PC) | groq (cloud Whisper large-v3-turbo)
    "follow_action": True,        # moving crop that follows the action (instead of one fixed window per clip)
    "ocr": True,                  # read on-screen game text (WASTED, VICTORY, MISSION PASSED...) as a moment signal
    "ai_rank": True,              # re-rank highlight candidates with an LLM (needs a Groq key); adds a virality score
    "trim_silence": True,         # cut dead air
    "zooms": True,                # gentle zoom on hype moments (always on for montage)
    "captions": True,
    "caption_preset": "bold_pop",
    "caption_font": "",           # "" = preset font
    "caption_size": "m",
    "caption_pos": "auto",
    "caption_highlight": "",      # "" = preset colour
    "caption_bold_keywords": True,
    "caption_box": None,          # None = preset default
    "caption_lang": "hinglish",   # hinglish | original | english
    "watermark": True,
    "normalize_audio": True,
    "music_enabled": False,
    "music_volume": 12,           # percent
}

KEYWORDS = {
    "kill", "killed", "headshot", "boom", "clutch", "win", "won", "dead", "died", "police", "wanted", "star", "stars",
    "run", "bhaag", "bhago", "mar", "maar", "gaya", "gayi", "bach", "bachao", "bhai", "omg", "wtf", "bro", "what",
    "kya", "nahi", "haha", "lol", "crazy", "insane", "op", "pro", "noob", "help", "fire", "shoot", "crash", "jump",
    "money", "paisa", "car", "gaadi", "chase", "escape", "finally", "yes", "no", "wait", "ruk", "abey", "arre", "oye",
}


# ---------------------------------------------------------------- small helpers
def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, **_NOWIN, **kw)


def _even(v: float) -> int:
    return max(2, int(round(v / 2.0)) * 2)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _hash_file(path: str) -> str:
    st = os.stat(path)
    h = hashlib.sha1(f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}".encode())
    return h.hexdigest()[:16]


def clean_settings(raw: dict | None, base: dict | None = None) -> dict:
    """Whitelist + validate studio settings."""
    s = dict(base or DEFAULT_STUDIO)
    raw = raw or {}
    if raw.get("style") in STYLES + ("auto",):
        s["style"] = raw["style"]
    for k in ("highlights", "ai_rank", "ocr", "follow_action", "trim_silence", "zooms", "captions", "caption_bold_keywords", "watermark", "adaptive_layout",
              "normalize_audio", "music_enabled"):
        if k in raw:
            s[k] = bool(raw[k])
    if raw.get("stt") in ("local", "groq"):
        s["stt"] = raw["stt"]
    if raw.get("caption_preset") in CAPTION_PRESETS:
        s["caption_preset"] = raw["caption_preset"]
    if raw.get("caption_font", None) is not None:
        s["caption_font"] = raw["caption_font"] if raw["caption_font"] in CAPTION_FONTS else ""
    if raw.get("caption_size") in SIZE_FACTOR:
        s["caption_size"] = raw["caption_size"]
    if raw.get("caption_pos") in ("auto", "top", "middle", "bottom"):
        s["caption_pos"] = raw["caption_pos"]
    if "caption_highlight" in raw:
        c = str(raw.get("caption_highlight") or "")
        s["caption_highlight"] = c.upper() if re.fullmatch(r"#[0-9A-Fa-f]{6}", c) else ""
    if "caption_box" in raw:
        s["caption_box"] = None if raw["caption_box"] is None else bool(raw["caption_box"])
    if raw.get("caption_lang") in ("hinglish", "original", "english"):
        s["caption_lang"] = raw["caption_lang"]
    if "music_volume" in raw:
        try:
            s["music_volume"] = int(_clamp(int(raw["music_volume"]), 0, 100))
        except (TypeError, ValueError):
            pass
    return s


def caption_style(s: dict) -> dict:
    p = dict(CAPTION_PRESETS.get(s.get("caption_preset"), CAPTION_PRESETS["bold_pop"]))
    if s.get("caption_font"):
        p["font"] = s["caption_font"]
    if s.get("caption_highlight"):
        p["highlight"] = s["caption_highlight"]
    if s.get("caption_box") is not None:
        p["box"] = bool(s["caption_box"])
    p["size"] = int(p["size"] * SIZE_FACTOR.get(s.get("caption_size", "m"), 1.0))
    return p


def music_file() -> Optional[Path]:
    for p in sorted(MUSIC_DIR.glob("bg.*")):
        if p.is_file() and p.stat().st_size > 0:
            return p
    return None


# ---------------------------------------------------------------- probing + facecam
def probe(path: str) -> dict:
    r = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
              "stream=width,height,r_frame_rate:format=duration", "-of", "json", path])
    j = json.loads(r.stdout.decode() or "{}")
    st = (j.get("streams") or [{}])[0]
    num, _, den = str(st.get("r_frame_rate", "30/1")).partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    return {"width": int(st.get("width") or 1280), "height": int(st.get("height") or 720),
            "fps": fps, "duration": float((j.get("format") or {}).get("duration") or 0)}


def out_fps(src_fps: float) -> int:
    return 60 if src_fps >= 50 else 30


def detect_facecam(path: str, duration: float) -> Optional[dict]:
    """Find a streamer webcam overlay: a face that stays in the same spot across the video.
    Returns {x, y, w, h} as fractions of the frame, or None."""
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError:
        return None
    from concurrent.futures import ThreadPoolExecutor
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    alt = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
    gw, gh = 1280, 720
    n = 16

    def grab(i):
        t = duration * (0.06 + 0.88 * i / (n - 1))
        r = _run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1", "-an",
                  "-vf", f"scale={gw}:{gh},format=gray", "-f", "rawvideo", "-"])
        b = r.stdout
        return np.frombuffer(b, dtype=np.uint8).reshape(gh, gw) if len(b) == gw * gh else None

    with ThreadPoolExecutor(max_workers=4) as ex:
        frames = [f for f in ex.map(grab, range(n)) if f is not None]
    if len(frames) < 6:
        return None
    faces = []
    for g in frames:                              # the webcam face is small: detect at full 1280x720
        fl = [tuple(int(v) for v in f) for f in casc.detectMultiScale(g, scaleFactor=1.1, minNeighbors=4, minSize=(28, 28))]
        fl += [tuple(int(v) for v in f) for f in alt.detectMultiScale(g, scaleFactor=1.1, minNeighbors=3, minSize=(28, 28))]
        faces.append(fl)
    pts = [(fi, x + w / 2, y + h / 2, w, h) for fi, fl in enumerate(faces) for (x, y, w, h) in fl if w < gw * 0.3]
    best = None
    for (_, cx, cy, _w, _h) in pts:
        mem = [p for p in pts if abs(p[1] - cx) < gw * 0.05 and abs(p[2] - cy) < gh * 0.07]
        cnt = len({p[0] for p in mem})
        if best is None or cnt > best[0]:
            best = (cnt, mem)
    if not best or best[0] < max(4, 0.3 * len(frames)):
        return None
    mem = best[1]
    med = lambda k: float(np.median([p[k] for p in mem]))  # noqa: E731
    cx, cy, fw, fh = med(1), med(2), med(3), med(4)

    # The overlay border is an edge that is there in (almost) every frame while gameplay changes.
    st = np.stack(frames).astype(np.float32)
    pex = np.percentile(np.abs(np.diff(st, axis=2)), 20, axis=0)   # vertical borders (gh, gw-1)
    pey = np.percentile(np.abs(np.diff(st, axis=1)), 20, axis=0)   # horizontal borders (gh-1, gw)

    def edge(profile, lo, hi):
        lo, hi = int(_clamp(lo, 0, len(profile) - 1)), int(_clamp(hi, 0, len(profile) - 1))
        if hi - lo < 3:
            return None
        seg = profile[lo:hi]
        k = int(np.argmax(seg))
        base = float(np.median(seg)) + 1e-3
        return lo + k if seg[k] > 3.0 * base and seg[k] > 6 else None

    r0, r1 = int(_clamp(cy - fh, 0, gh - 1)), int(_clamp(cy + fh, 1, gh))
    c0, c1 = int(_clamp(cx - fw, 0, gw - 1)), int(_clamp(cx + fw, 1, gw))
    colp = pex[r0:r1].mean(axis=0)
    rowp = pey[:, c0:c1].mean(axis=1)
    left = edge(colp, cx - 3.5 * fw, cx - 0.65 * fw)
    right = edge(colp, cx + 0.65 * fw, cx + 3.5 * fw)
    top = edge(rowp, cy - 3.0 * fh, cy - 0.65 * fh)
    bottom = edge(rowp, cy + 0.65 * fh, cy + 3.2 * fh)
    x0 = (left + 1) if left is not None else cx - 1.7 * fw
    x1 = (right + 1) if right is not None else cx + 1.7 * fw
    y0 = (top + 1) if top is not None else cy - 1.4 * fh
    y1 = (bottom + 1) if bottom is not None else cy + 1.6 * fh
    # snap to frame borders when close
    if x0 < gw * 0.04: x0 = 0
    if y0 < gh * 0.04: y0 = 0
    if x1 > gw * 0.96: x1 = gw
    if y1 > gh * 0.96: y1 = gh
    x0, y0, x1, y1 = _clamp(x0, 0, gw), _clamp(y0, 0, gh), _clamp(x1, 0, gw), _clamp(y1, 0, gh)
    bw, bh = x1 - x0, y1 - y0
    if bw < fw * 1.3 or bh < fh * 1.3 or (bw * bh) > 0.3 * gw * gh or not (0.5 < bw / max(1, bh) < 2.8):
        x0, x1 = _clamp(cx - 1.7 * fw, 0, gw), _clamp(cx + 1.7 * fw, 0, gw)
        y0, y1 = _clamp(cy - 1.4 * fh, 0, gh), _clamp(cy + 1.6 * fh, 0, gh)
        bw, bh = x1 - x0, y1 - y0
    return {"x": round(x0 / gw, 4), "y": round(y0 / gh, 4), "w": round(bw / gw, 4), "h": round(bh / gh, 4),
            "face": {"x": round((cx - fw / 2) / gw, 4), "y": round((cy - fh / 2) / gh, 4),
                     "w": round(fw / gw, 4), "h": round(fh / gh, 4)}}


def analyze_source(path: str) -> dict:
    """Probe + facecam detection, cached per file."""
    key = _hash_file(path)
    cp = ANALYSIS_DIR / f"{key}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            pass
    info = probe(path)
    try:
        info["facecam"] = detect_facecam(path, info["duration"])
    except Exception:
        logger.exception("facecam detection failed")
        info["facecam"] = None
    info["recommended_style"] = "split" if info["facecam"] else "crop"
    cp.write_text(json.dumps(info), encoding="utf-8")
    return info


def resolve_style(style: str, facecam: Optional[dict]) -> str:
    if style == "auto" or style not in STYLES:
        return "split" if facecam else "crop"
    if style in FACECAM_STYLES and not facecam:
        return "crop"                      # no webcam in this video: facecam layouts can't work
    return style


def facecam_visible(path: str, start: float, dur: float, facecam: dict) -> bool:
    """Check whether the source's webcam region shows a face during this clip."""
    import cv2
    import numpy as np

    cam = {k: int(facecam[k] * dim) for k, dim in (("x", 640), ("y", 360), ("w", 640), ("h", 360))}
    crop = f"crop={max(2, cam['w'] & ~1)}:{max(2, cam['h'] & ~1)}:{cam['x']}:{cam['y']}"
    result = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{min(dur, 35):.3f}", "-i", path, "-an",
                   "-vf", f"fps=1/2,scale=640:360,{crop},scale=192:128,format=gray", "-f", "rawvideo", "-"])
    if not result.stdout:
        return False
    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
    frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 128, 192)
    return sum(len(detector.detectMultiScale(f, scaleFactor=1.12, minNeighbors=3, minSize=(24, 24))) > 0
               for f in frames) >= max(1, math.ceil(len(frames) * .2))


# ---------------------------------------------------------------- audio + motion analysis
def _audio_db(path: str, start: float, dur: float, rate: int = 4000, hop: float = 0.1):
    """Loudness (dBFS) every `hop` seconds of [start, start+dur). dur<=0 = whole file."""
    import numpy as np  # type: ignore
    cmd = ["ffmpeg", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if dur > 0:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-i", path, "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    r = _run(cmd)
    a = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n = int(rate * hop)
    if a.size < n:
        return np.zeros(0, dtype=np.float32)
    a = a[: (a.size // n) * n].reshape(-1, n)
    rms = np.sqrt((a * a).mean(axis=1)) + 1e-6
    return 20 * np.log10(rms)


def _motion_per_second(path: str, duration: float):
    """Frame-difference energy per second, from keyframes only (fast)."""
    import numpy as np  # type: ignore
    r = _run(["ffmpeg", "-v", "error", "-skip_frame", "nokey", "-i", path, "-an",
              "-vf", "fps=1,scale=64:36,format=gray", "-f", "rawvideo", "-"])
    f = np.frombuffer(r.stdout, dtype=np.uint8)
    if f.size < 64 * 36 * 3:
        return np.zeros(int(duration) + 1, dtype=np.float32)
    f = f[: (f.size // (64 * 36)) * 64 * 36].reshape(-1, 36, 64).astype(np.float32)
    d = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
    return np.concatenate([[0.0], d]).astype(np.float32)


def frame_motion(path: str, start: float, dur: float) -> tuple[float, ...]:
    """Peak frame-to-frame change per second, sampled three times per second."""
    return _frame_motion(path, os.stat(path).st_mtime_ns, start, dur)


@lru_cache(maxsize=128)
def _frame_motion(path: str, mtime_ns: int, start: float, dur: float) -> tuple[float, ...]:
    import numpy as np

    r = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", path, "-an",
              "-vf", "fps=3,scale=96:54,format=gray", "-f", "rawvideo", "-"])
    pixels = np.frombuffer(r.stdout, dtype=np.uint8)
    if pixels.size < 2 * 96 * 54:
        return ()
    frames = pixels.reshape(-1, 54, 96).astype(np.int16)
    changes = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
    return tuple(round(float(max(changes[i:i + 3])), 2) for i in range(0, len(changes), 3))


def _to_coarse(db_f, hop_f: float, hop: float = 1.0):
    """Fine dB track -> coarser dB track (power average)."""
    import numpy as np  # type: ignore
    k = max(1, int(round(hop / hop_f)))
    n = (db_f.size // k) * k
    if n == 0:
        return db_f
    p = (10 ** (db_f[:n] / 10)).reshape(-1, k).mean(axis=1)
    return 10 * np.log10(p + 1e-12)


def _quietest(db_f, hop_f: float, lo: float, hi: float) -> float:
    """Time of the quietest moment (a pause between sentences) inside [lo, hi]."""
    import numpy as np  # type: ignore
    i0, i1 = max(0, int(lo / hop_f)), min(db_f.size, int(hi / hop_f) + 1)
    if i1 - i0 < 2:
        return lo
    return (i0 + int(np.argmin(db_f[i0:i1]))) * hop_f


def _scores(path: str, duration: float):
    """(fine dB track, 1 s dB track, 1 s excitement score) for a source video."""
    import numpy as np  # type: ignore
    hop_f = 0.25
    db_f = _audio_db(path, 0, 0, rate=4000, hop=hop_f)
    db = _to_coarse(db_f, hop_f, 1.0)
    if db.size < 4:
        return db_f, db, np.zeros(db.size, dtype=np.float32)
    mot = _motion_per_second(path, duration)
    n = db.size
    mot = np.resize(mot, n) if mot.size else np.zeros(n)

    def z(x):
        sd = float(x.std()) or 1.0
        return (x - float(x.mean())) / sd

    k = 31
    pad = np.pad(db, (k // 2, k // 2), mode="edge")
    local_med = np.array([np.median(pad[i:i + k]) for i in range(n)])
    excite = db - local_med
    score = 0.45 * z(db) + 0.85 * z(excite) + 0.35 * z(mot)
    score[db < np.percentile(db, 15)] -= 1.5
    return db_f, db, score


def score_timeline(path: str, duration: float) -> list[float]:
    """Excitement per second of the whole source (for the trim timeline), cached on disk."""
    cp = ANALYSIS_DIR / f"sc_{_hash_file(path)}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text())
        except Exception:
            pass
    _, _, score = _scores(path, duration)
    out = [round(float(x), 2) for x in score]
    cp.write_text(json.dumps(out))
    return out


def find_candidates(path: str, duration: float, secs: float, want: int, extra: float = 1.0) -> list[dict]:
    """Highlight candidates: [{start, end, score, hook, peak}], best first.
    Hook-first: the clip starts at a pause just before the action (never mid-word) and ends at a pause,
    so it opens on the strong moment and finishes cleanly. `extra` > 1 returns more candidates for re-ranking."""
    import numpy as np  # type: ignore
    ncand = max(1, int(round(want * extra)))
    import audience
    vid = audience.video_id(path)
    key = f"{_hash_file(path)}_{secs:.1f}_{ncand}_v4a{1 if audience.load(vid) else 0}"
    cp = ANALYSIS_DIR / f"hc_{key}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text())
        except Exception:
            pass
    hop_f = 0.25
    db_f, db, score = _scores(path, duration)
    aud, _ainfo = audience.boost_track(vid, duration, db.size)       # moments viewers point at in the comments
    if aud is not None:
        score = score + 1.8 * (aud / float(aud.max())) ** 0.7
    try:                                                   # the Review trim timeline reuses this
        (ANALYSIS_DIR / f"sc_{_hash_file(path)}.json").write_text(json.dumps([round(float(x), 2) for x in score]))
    except OSError:
        pass
    if db.size < secs * 2:
        return []
    n = db.size
    lo_t = min(30.0, duration * 0.03)
    hi_t = max(lo_t + secs, duration - 20.0)
    csum = np.concatenate([[0.0], np.cumsum(score)])

    def mean_score(a_, b_):
        a_, b_ = max(0, int(a_)), min(n, max(int(a_) + 1, int(b_)))
        return float((csum[b_] - csum[a_]) / max(1, b_ - a_))

    order = np.argsort(-score)
    chosen: list[dict] = []
    for p in order:
        if len(chosen) >= ncand * 2:
            break
        p = float(p)
        s_rough = _clamp(p - secs * 0.25, lo_t, hi_t - secs)
        # hook-first start: the pause right before the action
        s0 = _quietest(db_f, hop_f, max(lo_t, s_rough - 1.5), min(hi_t - secs, s_rough + 1.5))
        e_rough = s0 + secs
        if e_rough > duration:
            continue
        e0 = _quietest(db_f, hop_f, e_rough - 2.5, e_rough) + 0.15      # finish on a pause, never longer than asked
        e0 = min(e0, e_rough)
        if e0 - s0 < secs * 0.8 or not (s0 + 0.5 <= p <= e0 - 1.5):
            continue
        if any(not (e0 + 2 <= c["start"] or s0 >= c["end"] + 2) for c in chosen):
            continue
        w_mean = mean_score(s0, e0)
        if w_mean < -0.6:                                       # mostly dull - skip
            continue
        hook = mean_score(s0, s0 + 3)
        cs = w_mean + 0.6 * float(score[int(max(0, s0)):int(min(n, e0))].max()) + 0.5 * hook
        a_hit = 0.0 if aud is None else float(aud[int(max(0, s0)):int(min(n, e0))].max() / float(aud.max()))
        chosen.append({"start": round(s0, 2), "end": round(e0, 2), "score": round(cs, 3),
                       "hook": round(hook, 3), "peak": round(p, 1), "aud": round(a_hit, 2)})
    chosen.sort(key=lambda c: -c["score"])
    out = chosen[:ncand]
    cp.write_text(json.dumps(out))
    return out


def find_highlights(path: str, duration: float, secs: float, max_clips: int) -> list[tuple[float, float]]:
    """Most exciting, non-overlapping windows, chronologically ordered (heuristic ranking only)."""
    want = max_clips if max_clips > 0 else max(1, int(duration // secs))
    cands = find_candidates(path, duration, secs, want)[:want]
    return sorted((c["start"], c["end"]) for c in cands)


_ACT_CACHE: dict = {}


def window_activity(path: str, start: float, dur: float) -> dict:
    """How much actually happens on screen in a window: average frame-to-frame change, hard cuts, and the share of
    near-still moments. Talking over a calm picture scores low; chases, fights and fast play score high."""
    key = (path, round(start, 1), round(dur, 1))
    if key in _ACT_CACHE:
        return _ACT_CACHE[key]
    out = {"motion": 0.0, "cuts": 0, "still": 1.0}
    try:
        import numpy as np  # type: ignore
        r = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{min(dur, 60):.3f}", "-i", path, "-an",
                  "-vf", "fps=3,scale=96:54,format=gray", "-f", "rawvideo", "-"])
        f = np.frombuffer(r.stdout, dtype=np.uint8)
        n = f.size // (96 * 54)
        if n >= 6:
            f = f[: n * 96 * 54].reshape(n, 54, 96).astype(np.int16)
            d = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
            out = {"motion": round(float(d.mean()), 3), "cuts": int((d > 28).sum()), "still": round(float((d < 0.7).mean()), 3)}
    except Exception:
        logger.exception("window activity failed")
    _ACT_CACHE[key] = out
    return out


def llm_rank(items: list[dict], api_key: str) -> dict[int, dict]:
    """Ask the LLM to rate each candidate (hook, payoff, emotion, self-contained) from its transcript.
    items: [{id, text, hook, secs}] -> {id: {"score": 0-99, "reason": str}}. Empty dict when unavailable."""
    if not (api_key and str(api_key).startswith("gsk_")) or not items:
        return {}
    try:
        from groq import Groq  # type: ignore
        client = Groq(api_key=api_key, timeout=60, max_retries=0)
    except Exception:
        return {}
    out: dict[int, dict] = {}
    rubric = ("You pick the most viral YouTube Shorts from gameplay / streamer footage. Rate each candidate clip 0-99 on: "
              "1) HOOK: the first 3 seconds grab attention; 2) PAYOFF: something funny, shocking, skillful or dramatic "
              "actually happens; 3) EMOTION: strong reaction, hype, comedy; 4) SELF-CONTAINED: makes sense without "
              "context and ends cleanly. Penalise empty chatter, menus, loading, repeated filler and clips that start "
              "mid-sentence. Be discriminating: use the full range, average clips score 40-60. Transcripts may be Hindi/"
              "Hinglish; game_events_on_screen lists banners read from the video (WASTED, BUSTED, VICTORY, MISSION PASSED...), a strong sign that something notable happens; empty text means mostly gameplay sound, judge it by the audio-energy hint only. visual_activity (low/medium/high) says how much moves on screen: a lot of speech over a low-activity picture is just talking, so score it lower, while high activity with a strong audio hint usually means real action.  Return JSON "
              '{"clips":[{"id":<int>,"score":<int>,"reason":"<max 12 words>"}]} with one entry per candidate.\n')
    for i in range(0, len(items), 10):
        batch = items[i:i + 10]
        payload = [{"id": c["id"], "seconds": round(c["secs"]), "audio_energy_hint": round(c["hook"], 2),
                    "transcript": (c["text"] or "")[:700],
                    **({"visual_activity": c["visual"]} if c.get("visual") else {}),
                    **({"speech_words_per_sec": c["wps"]} if c.get("wps") is not None else {}),
                    **({"game_events_on_screen": c["events"]} if c.get("events") else {}),
                    **({"on_screen_text": c["on_screen"][:160]} if c.get("on_screen") else {})} for c in batch]
        prompt = rubric + json.dumps(payload, ensure_ascii=False)
        for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            try:
                r = client.chat.completions.create(model=model, temperature=0.2, response_format={"type": "json_object"},
                                                   messages=[{"role": "user", "content": prompt}])
                got = json.loads(r.choices[0].message.content or "{}").get("clips") or []
                for g in got:
                    try:
                        out[int(g["id"])] = {"score": max(0, min(99, int(g["score"]))), "reason": str(g.get("reason", ""))[:120]}
                    except (KeyError, TypeError, ValueError):
                        continue
                break
            except Exception:
                logger.exception("LLM ranking failed with %s", model)
                continue
    return out


def keep_segments(db, hop: float, dur: float, thresh: float, min_gap: float, pad: float = 0.18) -> list[tuple[float, float]]:
    """Segments of the clip to keep after cutting silences longer than min_gap seconds."""
    if db is None or len(db) == 0:
        return [(0.0, dur)]
    quiet = db < thresh
    cuts, i, n = [], 0, len(db)
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            a, b = i * hop, j * hop
            if b - a >= min_gap:
                cuts.append((a + pad, min(dur, b) - pad))
            i = j
        else:
            i += 1
    keep, t = [], 0.0
    for a, b in cuts:
        if a > t + 0.05:
            keep.append((t, a))
        t = max(t, b)
    if dur > t + 0.05:
        keep.append((t, dur))
    total = sum(b - a for a, b in keep)
    if not keep or total < dur * 0.5:          # never gut a clip
        return [(0.0, dur)]
    return [(round(a, 3), round(b, 3)) for a, b in keep]


def remap_time(t: float, keep: list[tuple[float, float]]) -> Optional[float]:
    """Source-clip time -> output time after silence cuts (None if t was cut)."""
    acc = 0.0
    for a, b in keep:
        if t < a:
            return None
        if t <= b:
            return acc + (t - a)
        acc += b - a
    return None


def retention_segments(db, hop: float, dur: float, words: list[dict], motion: tuple, edit: dict, trim: bool,
                       fps: int) -> list[tuple[float, float]]:
    """Cut only within the story, leaving the first-second hook and active gameplay intact."""
    cuts = list(edit.get("filler") or [])
    if trim:
        quiet_keep = keep_segments(db, hop, dur, thresh=-44, min_gap=1.2, pad=.15)
        for (_, a), (b, _) in zip(quiet_keep, quiet_keep[1:]):
            if motion and max(motion[int(a):math.ceil(b)], default=99) < 4:
                a = max([a, *(w["e"] + .1 for w in words if a <= w["s"] < b)])
                cuts.append((a, b))
    budget = min(dur * .30, max(0, dur - 10))
    keep = []
    last = 0
    for a, b in sorted(cuts):
        a = math.ceil(max(1.25, last + .25, a) * fps) / fps
        b = math.floor(min(dur - .65, b) * fps) / fps
        if (.48 <= b - a <= budget and not any(w["s"] < x < w["e"] for w in words for x in (a, b))
                and not any(a < t + 1.0 and b > t - .5 for t in edit.get("protected", ()))):
            keep.append((last, a))
            last = b
            budget -= b - a
    return keep + [(last, dur)]


def hype_peaks(db, hop: float, keep, limit: int) -> list[float]:
    """Loudest moments (output timeline), at least 4 s apart, clearly above the clip's median."""
    import numpy as np  # type: ignore
    if db is None or len(db) < 10:
        return []
    k = 5
    sm = np.convolve(db, np.ones(k) / k, mode="same")
    thr = float(np.median(sm)) + 6.0
    peaks = []
    for i in np.argsort(-sm):
        if sm[i] < thr or len(peaks) >= limit:
            break
        t = i * hop
        if t < 0.8:
            continue
        o = remap_time(t, keep)
        if o is None or any(abs(o - p) < 4.0 for p in peaks):
            continue
        peaks.append(round(float(o), 2))
    return sorted(peaks)


def action_center(path: str, start: float, dur: float, crop_frac: float, avoid: Optional[dict]) -> float:
    """Horizontal centre (0..1) of a crop window that keeps the most on-screen motion,
    gently biased toward the middle of the frame (where third-person characters are)."""
    try:
        import numpy as np  # type: ignore
    except ImportError:
        return 0.5
    if crop_frac >= 0.999:
        return 0.5
    r = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{min(dur, 60):.3f}", "-i", path, "-an",
              "-vf", "fps=2,scale=160:90,format=gray", "-f", "rawvideo", "-"])
    f = np.frombuffer(r.stdout, dtype=np.uint8)
    if f.size < 160 * 90 * 3:
        return 0.5
    f = f[: (f.size // (160 * 90)) * 160 * 90].reshape(-1, 90, 160).astype(np.int16)
    d = np.abs(np.diff(f, axis=0)).mean(axis=0)
    if avoid:
        x0, y0 = int(avoid["x"] * 160), int(avoid["y"] * 90)
        d[y0:y0 + int(avoid["h"] * 90) + 1, x0:x0 + int(avoid["w"] * 160) + 1] = 0
    col = d.sum(axis=0)
    cw = max(1, int(round(160 * crop_frac)))
    cs = np.concatenate([[0.0], np.cumsum(col)])
    sums = np.array([cs[i + cw] - cs[i] for i in range(0, 160 - cw + 1)])
    if sums.max() <= 0:
        return 0.5
    centers = (np.arange(sums.size) + cw / 2) / 160
    prior = np.exp(-((centers - 0.5) ** 2) / (2 * 0.18 ** 2))
    score = 0.65 * sums / sums.max() + 0.35 * prior
    return float(_clamp(centers[int(np.argmax(score))], crop_frac / 2, 1 - crop_frac / 2))


def action_track(path: str, start: float, dur: float, crop_frac: float, avoid: Optional[dict]) -> list[tuple[float, float]]:
    """Where the action is over time: [(source-clip time, crop centre 0..1)] once per second, smoothed so the
    crop glides (no jitter, no jumps). Empty when there is nothing to follow."""
    try:
        import numpy as np  # type: ignore
    except ImportError:
        return []
    if crop_frac >= 0.999 or dur < 4:
        return []
    r = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{min(dur, 120):.3f}", "-i", path, "-an",
              "-vf", "fps=4,scale=160:90,format=gray", "-f", "rawvideo", "-"])
    f = np.frombuffer(r.stdout, dtype=np.uint8)
    if f.size < 160 * 90 * 8:
        return []
    f = f[: (f.size // (160 * 90)) * 160 * 90].reshape(-1, 90, 160).astype(np.int16)
    d = np.abs(np.diff(f, axis=0)).astype(np.float32)
    secs = d.shape[0] // 4
    if secs < 3:
        return []
    d = d[: secs * 4].reshape(secs, 4, 90, 160).mean(axis=1)                 # motion map per second
    if avoid:
        x0, y0 = int(avoid["x"] * 160), int(avoid["y"] * 90)
        d[:, y0:y0 + int(avoid["h"] * 90) + 1, x0:x0 + int(avoid["w"] * 160) + 1] = 0
    cw = max(1, int(round(160 * crop_frac)))
    centers_grid = (np.arange(160 - cw + 1) + cw / 2) / 160
    prior = np.exp(-((centers_grid - 0.5) ** 2) / (2 * 0.18 ** 2))
    raw = []
    for m in d:
        col = m.sum(axis=0)
        cs = np.concatenate([[0.0], np.cumsum(col)])
        sums = cs[cw:cw + centers_grid.size] - cs[:centers_grid.size]
        if sums.max() <= 0:
            raw.append(0.5)
            continue
        raw.append(float(centers_grid[int(np.argmax(0.65 * sums / sums.max() + 0.35 * prior))]))
    c = np.array(raw, dtype=np.float32)
    k = 5                                                                       # median: ignore one-off flashes
    padded = np.pad(c, (k // 2, k // 2), mode="edge")
    c = np.array([np.median(padded[i:i + k]) for i in range(c.size)], dtype=np.float32)
    for _ in range(2):                                                          # zero-phase smoothing (forward + backward)
        for seq in (range(1, c.size), range(c.size - 2, -1, -1)):
            for i in seq:
                j = i - 1 if seq.step > 0 else i + 1
                c[i] = c[j] + 0.35 * (c[i] - c[j])
    out, cur = [], float(c[0])                                                  # follower: dead-zone + speed limit
    for i, tgt in enumerate(c):
        if abs(tgt - cur) > 0.03:
            cur += float(np.clip(tgt - cur, -0.06, 0.06))
        out.append((i + 0.5, float(_clamp(cur, crop_frac / 2, 1 - crop_frac / 2))))
    if max(x for _, x in out) - min(x for _, x in out) < 0.05:                  # barely moves: keep it fixed
        return []
    return out


def _crop_x_arg(src_w: int, cw: int, center: float, avoid: Optional[dict], track) -> str:
    """crop x option: a fixed pixel value, or a time expression gliding between the tracked positions."""
    if not track:
        return str(_crop_x(src_w, cw, center, avoid))
    pts = []
    for t, c in track:
        x = _crop_x(src_w, cw, c, avoid)
        if not pts or abs(x - pts[-1][1]) >= 10 or t - pts[-1][0] >= 4.0:
            pts.append((t, x))
    if track and (not pts or pts[-1][0] != track[-1][0]):
        pts.append((track[-1][0], _crop_x(src_w, cw, track[-1][1], avoid)))
    if len(pts) < 2:
        return str(pts[0][1] if pts else _crop_x(src_w, cw, center, avoid))
    e = f"{pts[-1][1]}"
    for (t0, x0), (t1, x1) in reversed(list(zip(pts[:-1], pts[1:]))):
        e = f"if(lt(t\\,{t1:.2f})\\,{x0}+({x1 - x0})*(t-{t0:.2f})/{max(0.01, t1 - t0):.2f}\\,{e})"
    return f"'if(lt(t\\,{pts[0][0]:.2f})\\,{pts[0][1]}\\,{e})'"


# ---------------------------------------------------------------- captions
_DEVA = re.compile(r"[\u0900-\u097F]")
_ARAB = re.compile(r"[\u0600-\u06FF]")
_whisper_lock = threading.Lock()

_V = {"अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au", "ऋ": "ri", "ऑ": "o"}
_M = {"ा": "a", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ृ": "ri", "ॉ": "o", "ॅ": "e"}
_C = {"क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n",
      "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
      "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "v", "श": "sh",
      "ष": "sh", "स": "s", "ह": "h", "क़": "q", "ख़": "kh", "ग़": "g", "ज़": "z", "ड़": "d", "ढ़": "rh", "फ़": "f"}


def translit_deva(word: str) -> str:
    """Rough Devanagari -> Roman (Hinglish) fallback when Groq isn't available."""
    out, i, chars = [], 0, list(word)
    while i < len(chars):
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < len(chars) else ""
        if nxt == "\u093c":                     # nukta
            ch, nxt = ch + nxt, (chars[i + 2] if i + 2 < len(chars) else "")
            i += 1
        if ch in _C:
            out.append(_C[ch])
            if nxt in _M:
                out.append(_M[nxt]); i += 1
            elif nxt == "\u094d":               # virama
                i += 1
            elif nxt and (nxt in _C or nxt in "ंँ"):
                out.append("a")
            elif not nxt:
                pass                            # schwa deletion at word end
            else:
                out.append("a")
        elif ch in _V:
            out.append(_V[ch])
        elif ch in "ंँ":
            out.append("n")
        elif ch == "ः":
            out.append("h")
        elif ch in _M:
            out.append(_M[ch])
        elif not _DEVA.match(ch):
            out.append(ch)
        i += 1
    return "".join(out)


def romanize_words(words: list[str], api_key: str) -> list[str]:
    need = [w for w in words if _DEVA.search(w) or _ARAB.search(w)]
    if not need:
        return words
    if api_key and str(api_key).startswith("gsk_"):
        try:
            from groq import Groq  # type: ignore
            client = Groq(api_key=api_key, timeout=40)
            prompt = ("Convert each Hindi/Urdu word to Hinglish (Hindi written in casual English letters, the way Indian "
                      "gamers type, e.g. 'bhai', 'kya', 'nahi', 'gaya'). Keep English words as they are. Return JSON "
                      '{"words": [...]} with EXACTLY the same number of items, same order.\n'
                      + json.dumps({"words": words}, ensure_ascii=False))
            for model in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
                try:
                    r = client.chat.completions.create(model=model, temperature=0.1, response_format={"type": "json_object"},
                                                       messages=[{"role": "user", "content": prompt}])
                    out = json.loads(r.choices[0].message.content or "{}").get("words") or []
                    if len(out) == len(words) and not any(_DEVA.search(str(x)) for x in out):
                        return [str(x).strip() or w for x, w in zip(out, words)]
                except Exception:
                    continue
        except Exception:
            logger.exception("caption romanisation via Groq failed")
    return [translit_deva(w) if _DEVA.search(w) else w for w in words]


def _groq_words(wav: Path, api_key: str) -> Optional[list[dict]]:
    """Word timestamps from Groq's hosted Whisper (large-v3-turbo). None when unavailable, so the caller falls back to local."""
    if not (api_key and str(api_key).startswith("gsk_")):
        return None
    try:
        from groq import Groq  # type: ignore
        client = Groq(api_key=api_key, timeout=90, max_retries=1)
        data = wav.read_bytes()
        for model in ("whisper-large-v3-turbo", "whisper-large-v3"):
            try:
                r = client.audio.transcriptions.create(file=(wav.name, data), model=model, response_format="verbose_json",
                                                       timestamp_granularities=["word"], temperature=0.0)
                raw = getattr(r, "words", None) or (r.get("words") if isinstance(r, dict) else None) or []
                words = []
                for w in raw:
                    g = (lambda k: w.get(k) if isinstance(w, dict) else getattr(w, k, None))
                    t = str(g("word") or "").strip()
                    if t:
                        words.append({"w": t, "s": round(float(g("start")), 3), "e": round(float(g("end")), 3)})
                return words
            except Exception:
                logger.exception("Groq transcription failed with %s", model)
    except Exception:
        logger.exception("Groq client unavailable")
    return None


def transcribe_words(path: str, start: float, dur: float, model_name: str, lang_mode: str,
                     api_key: str = "", engine: str = "local", editorial: bool = False) -> list[dict]:
    """Word-level transcript of one clip (clip-relative times), cached."""
    if lang_mode == "english":
        engine = "local"                                   # translate task only runs locally
    basis = f"{_hash_file(path)}|{start:.2f}|{dur:.2f}|{model_name}|{lang_mode}|{engine}"
    if editorial:
        basis += "|shorts-v1"
    key = hashlib.sha1(basis.encode()).hexdigest()[:20]
    cp = ANALYSIS_DIR / f"w_{key}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            pass
    wav = CACHE_DIR / f"_w_{key}.wav"
    r = _run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", path,
              "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav)])
    if r.returncode != 0 or not wav.exists():
        return []
    words = None
    if engine == "groq":
        words = _groq_words(wav, api_key)
        if words is not None:
            try:
                wav.unlink()
            except OSError:
                pass
    if words is None:
        try:
            import clipper  # lazy: shares the loaded Whisper model
            model = clipper.get_whisper(model_name)
            task = "translate" if lang_mode == "english" else "transcribe"
            opts = dict(beam_size=4 if editorial else 1, vad_filter=True, word_timestamps=True, task=task)
            if editorial:
                opts["condition_on_previous_text"] = False
            with _whisper_lock:
                segs, info = model.transcribe(str(wav), **opts)
                segs = list(segs)
                if task == "transcribe" and getattr(info, "language", "") == "ur":
                    segs, info = model.transcribe(str(wav), language="hi", **opts)
                    segs = list(segs)
            words = []
            for s in segs:
                if editorial and s.no_speech_prob > .6 and s.avg_logprob < -1:
                    continue
                for w in (s.words or []):
                    t = (w.word or "").strip()
                    if t:
                        words.append({"w": t, "s": round(float(w.start), 3), "e": round(float(w.end), 3)})
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
    if editorial:
        words = sorted((dict(w, s=max(0, w["s"]), e=min(dur, w["e"])) for w in words
                        if math.isfinite(w["s"]) and math.isfinite(w["e"]) and max(0, w["s"]) < min(dur, w["e"])),
                       key=lambda w: (w["s"], w["e"]))
    if lang_mode == "hinglish" and words:
        rom = romanize_words([w["w"] for w in words], api_key)
        for w, t in zip(words, rom):
            w["w"] = t
    cp.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    return words


def _ass_color(hex_rgb: str, alpha: int = 0) -> str:
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600); m = int((t % 3600) // 60); s = t - h * 3600 - m * 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _esc_ass(t: str) -> str:
    return t.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def _chunks(words: list[dict], max_words: int = 3, max_chars: int = 18) -> list[list[dict]]:
    out, cur = [], []
    for w in words:
        gap = (w["s"] - cur[-1]["e"]) if cur else 0
        if cur and (len(cur) >= max_words or gap > 0.6 or
                    sum(len(x["w"]) + 1 for x in cur) + len(w["w"]) > max_chars or
                    re.search(r"[.!?,]$", cur[-1]["w"])):
            out.append(cur); cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def quiet_caption_y(path: str, start: float, dur: float, crop_frac: float, center: float) -> Optional[float]:
    """Where on the vertical frame the captions hide the least: looks at the part of the picture that ends up in the
    Short and scores horizontal bands by how busy they are (HUD text, minimaps, health bars = lots of static edges;
    the action = lots of change). Returns a height fraction (0..1), or None to keep the default spot."""
    try:
        import numpy as np  # type: ignore
    except ImportError:
        return None
    x0 = _clamp(center - crop_frac / 2, 0.0, max(0.0, 1.0 - crop_frac))
    r = _run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{min(dur, 60):.3f}", "-i", path, "-an",
              "-vf", f"fps=2,crop=iw*{crop_frac:.4f}:ih:iw*{x0:.4f}:0,scale=108:192,format=gray",
              "-f", "rawvideo", "-"])
    f = np.frombuffer(r.stdout, dtype=np.uint8)
    n = f.size // (108 * 192)
    if n < 4:
        return None
    f = f[: n * 108 * 192].reshape(n, 192, 108).astype(np.float32)
    edge = (np.abs(np.diff(f, axis=1))[:, :, :-1] + np.abs(np.diff(f, axis=2))[:, :-1, :]).mean(axis=(0, 2))   # per row
    motion = np.abs(np.diff(f, axis=0)).mean(axis=(0, 2))                                                       # per row
    cands = [0.22, 0.30, 0.38, 0.46, 0.54, 0.62, 0.70, 0.76]          # never lower: the Shorts buttons/title live there
    def band(v, c):
        a, b = int((c - 0.045) * 192), int((c + 0.045) * 192)
        return float(v[a:b].mean())
    e = np.array([band(edge, c) for c in cands]); m = np.array([band(motion, c) for c in cands])
    e = e / max(e.max(), 1e-6); m = m / max(m.max(), 1e-6)
    cost = 0.55 * e + 0.45 * m + 0.12 * np.abs(np.array(cands) - 0.70) / 0.5
    best = int(np.argmin(cost)); base = cands.index(0.70)
    return None if cost[best] > cost[base] * 0.85 else cands[best]      # move only when clearly calmer than the default


def caption_y(style: str, pos: str, H: int, split_h: int, auto_y: Optional[float] = None) -> int:
    if pos in POS_Y:
        return int(H * POS_Y[pos])
    if style == "split":
        return split_h                       # sits on the seam between facecam and gameplay
    if auto_y:
        return int(H * auto_y)               # calmest band of this clip's picture (away from HUD / action)
    return int(H * 0.70)                     # above the Shorts UI, below the action


def build_ass(words: list[dict], s: dict, W: int, H: int, style: str, split_h: int, out_path: Path,
              auto_y: Optional[float] = None, retention: bool = False) -> Optional[Path]:
    """Animated captions: short 1-3 word phrases, the spoken word pops in the highlight colour."""
    if not words:
        return None
    cs = caption_style(s)
    scale = W / 1080.0
    fs = int(cs["size"] * scale)
    y = caption_y(style, s.get("caption_pos", "auto"), H, split_h, auto_y)
    hl = _ass_color(cs["highlight"])
    base_col = _ass_color(cs["color"])
    box = cs["box"]
    outline = max(1, int(cs["outline"] * scale)) if not box else max(6, int(14 * scale))
    border_style = 3 if box else 1
    back = _ass_color("#000000", 0x60 if box else 0x80)
    outline_col = _ass_color("#000000", 0x60) if box else _ass_color("#000000")
    header = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {W}\nPlayResY: {H}\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{cs['font']},{fs},{base_col},{base_col},{outline_col},{back},-1,0,0,0,100,100,1,0,"
        f"{border_style},{outline},{0 if box else max(1, int(3 * scale))},5,40,40,40,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    chunks = _chunks(words)
    for ci, ch in enumerate(chunks):
        c_end = ch[-1]["e"] + 0.25
        if ci + 1 < len(chunks):
            c_end = min(c_end, chunks[ci + 1][0]["s"])
        for wi, w in enumerate(ch):
            st = ch[0]["s"] if wi == 0 else w["s"]
            en = ch[wi + 1]["s"] if wi + 1 < len(ch) else c_end
            if en - st < 0.04:
                continue
            parts = []
            for wj, x in enumerate(ch):
                t = _esc_ass(x["w"].upper() if cs["upper"] else x["w"])
                plain = re.sub(r"[^\w]", "", x["w"].lower())
                if wj == wi:
                    pop = "\\fscx104\\fscy104\\t(0,90,\\fscx116\\fscy116)\\t(90,180,\\fscx110\\fscy110)" if cs["highlight"] != cs["color"] else ""
                    parts.append(f"{{\\c{hl}{pop}}}{t}{{\\r}}")
                elif s.get("caption_bold_keywords", True) and plain in KEYWORDS:
                    parts.append(f"{{\\c{hl}}}{t}{{\\r}}")
                else:
                    parts.append(t)
            fade = "\\fad(60,0)" if wi == 0 else ""
            fit = ""
            if retention:
                width = sum(len(x["w"]) + 1 for x in ch) * fs * .74
                fit = f"\\fs{max(26 * scale, min(fs, int(fs * W * .72 / max(width, 1)))):.0f}"
                # Preserve the reduced text size after each inline highlight reset.
                parts = [part.replace("{\\r}", "{\\r" + fit + "}") for part in parts]
            lines.append(f"Dialogue: 0,{_ass_time(st)},{_ass_time(en)},Cap,,0,0,0,,{{\\pos({int(W * (.46 if retention else .5))},{y}){fade}{fit}}}" + " ".join(parts))
    if not lines:
        return None
    out_path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def demo_words(dur: float) -> list[dict]:
    txt = "BHAI police aa gayi bhaag jaldi OMG headshot kya clutch tha yaar".split()
    step = max(0.3, min(0.42, dur / (len(txt) + 1)))
    out, t = [], 0.3
    for w in txt:
        if t + step > dur:
            break
        out.append({"w": w, "s": round(t, 2), "e": round(t + step * 0.9, 2)})
        t += step
    return out


# ---------------------------------------------------------------- filter graph
def _bold_font() -> Optional[str]:
    for c in ("C:/Windows/Fonts/arialbd.ttf", "/Library/Fonts/Arial Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(c):
            return c
    return None


def _ffesc(s: str) -> str:
    return s.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _zoom_expr(peaks: list[float], amp: float) -> str:
    if not peaks or amp <= 0:
        return ""
    return "1+" + "+".join(f"{amp}*exp(-pow((t-{p:.2f})/0.4\\,2))" for p in peaks)


def _zoomed(label_in: str, w: int, h: int, zexpr: str, label_out: str) -> str:
    if not zexpr:
        return f"[{label_in}]null[{label_out}];"
    return (f"[{label_in}]scale=w='trunc({w}*({zexpr})/2)*2':h=-2:eval=frame:flags=bicubic,"
            f"crop={w}:{h}[{label_out}];")


def _crop_x(src_w: int, cw: int, center: float, avoid: Optional[dict]) -> int:
    x = int(round(center * src_w - cw / 2))
    if avoid:
        ax0, ax1 = avoid["x"] * src_w, (avoid["x"] + avoid["w"]) * src_w
        if x < ax1 and x + cw > ax0:              # crop would show the original webcam: slide away
            left_ok = ax0 - cw >= 0
            right_ok = ax1 + cw <= src_w
            if ax0 > src_w / 2 and left_ok:
                x = min(x, int(ax0 - cw))
            elif right_ok:
                x = max(x, int(ax1))
    return int(_clamp(x, 0, src_w - cw)) // 2 * 2


def video_graph(style: str, src: dict, W: int, H: int, fps: int, facecam: Optional[dict], center: float,
                zexpr: str, select_expr: str, split_h: int, track=None, input_label="[0:v:0]") -> str:
    """Filter graph from [0:v:0] to [base] for the chosen layout."""
    sw, sh = src["width"], src["height"]
    head = f"{input_label}fps={fps}"
    if select_expr:
        head += f",select='{select_expr}',setpts=N/{fps}/TB"
    fc_px = None
    if facecam:
        fx, fy = int(facecam["x"] * sw), int(facecam["y"] * sh)
        fw, fh = _even(facecam["w"] * sw), _even(facecam["h"] * sh)
        fc_px = (int(_clamp(fx, 0, sw - fw)), int(_clamp(fy, 0, sh - fh)), min(fw, sw), min(fh, sh))

    if style == "blur":
        bw, bh = W // 4, H // 4
        return (f"{head},split=2[a][b];"
                f"[a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=6:2,"
                f"eq=brightness=-0.06:saturation=1.15,scale={W}:{H}[bg];"
                f"[b]scale={W}:-2:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2-{int(H * 0.04)},format=yuv420p[base];")

    if style == "split" and fc_px:
        fx, fy, fw, fh = fc_px
        top_h, game_h = split_h, H - split_h
        cam_ar = W / top_h
        cw2, ch2 = fw, _even(fw / cam_ar)
        if ch2 > fh:                               # webcam taller than the slot: trim width instead
            ch2, cw2 = fh, _even(fh * cam_ar)
        face = facecam.get("face") or {}
        fcy = (face.get("y", facecam["y"]) + face.get("h", 0) / 2) * sh
        cy0 = int(_clamp(fcy - ch2 * 0.45, fy, fy + fh - ch2))
        cx0 = int(_clamp(fx + (fw - cw2) / 2, 0, sw - cw2))
        g_ar = W / game_h
        gcw = min(sw, _even(sh * g_ar))
        gx = _crop_x_arg(sw, gcw, center, facecam, track)
        return (f"{head},split=2[a][b];"
                f"[a]crop={cw2}:{ch2}:{cx0}:{cy0},scale={W}:{top_h}:flags=lanczos,unsharp=5:5:0.6[cam];"
                f"[b]crop={gcw}:{sh}:{gx}:0,scale={W}:{game_h}:flags=lanczos[g0];"
                + _zoomed("g0", W, game_h, zexpr, "g")
                + f"[cam][g]vstack=inputs=2,drawbox=x=0:y={top_h - 3}:w={W}:h=6:color=black@0.55:t=fill,format=yuv420p[base];")

    # crop / facecam / montage share the action-following vertical crop
    cw = min(sw, _even(sh * W / H))
    gx = _crop_x_arg(sw, cw, center, facecam, track)
    g = (f"{head},split=2[a][b];" if (style == "facecam" and fc_px) else f"{head}[a];")
    g += f"[a]crop={cw}:{sh}:{gx}:0,scale={W}:{H}:flags=lanczos[g0];" + _zoomed("g0", W, H, zexpr, "g")
    if style == "facecam" and fc_px:
        fx, fy, fw, fh = fc_px
        box_w = _even(W * 0.40)
        box_h = _even(box_w * fh / fw)
        bord = max(4, W // 180)
        x = W - box_w - int(W * 0.04) - 2 * bord if facecam["x"] + facecam["w"] / 2 > 0.5 else int(W * 0.04)
        y = int(H * 0.14)
        g += (f"[b]crop={fw}:{fh}:{fx}:{fy},scale={box_w}:{box_h}:flags=lanczos,"
              f"pad=iw+{2 * bord}:ih+{2 * bord}:{bord}:{bord}:color=white@0.9[cam];"
              f"[g][cam]overlay={x}:{y},format=yuv420p[base];")
    else:
        g += "[g]format=yuv420p[base];"
    return g


def overlay_chain(watermark: str, W: int, H: int, ass_rel: Optional[str]) -> str:
    steps = []
    if ass_rel:
        steps.append(f"ass='{ass_rel}'")
    if watermark:
        font = _bold_font()
        fa = f":fontfile='{_ffesc(font)}'" if font else ""
        wf = CACHE_DIR / f"_wm_{hashlib.md5(watermark.encode('utf-8')).hexdigest()[:12]}.txt"
        if not wf.exists():
            wf.write_text(watermark, encoding="utf-8")
        fs = max(18, min(int(W * 0.036), int(W * 0.62 / (0.55 * max(1, len(watermark))))))
        steps.append(f"drawtext=textfile='{_ffesc(wf.as_posix())}':expansion=none:fontcolor=white@0.92:fontsize={fs}{fa}:"
                     f"x=(w-tw)/2:y={int(H * 0.085)}:shadowcolor=black@0.8:shadowx=2:shadowy=2")
    return ",".join(steps) or "null"


def audio_graph(select_expr: str, music: Optional[Path], music_vol: int, normalize: bool, copies: int = 1,
                input_label="[0:a:0]") -> str:
    """Audio chain ending in [aout] (and [aout2] for a second output file when copies == 2)."""
    a = f"{input_label}aresample=48000"
    if select_expr:
        a += f",aselect='{select_expr}',asetpts=N/SR/TB"
    a += "[a0];"
    last = "a0"
    if music:
        a += (f"[1:a:0]aresample=48000,volume={max(0, music_vol) / 100:.3f}[m];"
              f"[a0][m]amix=inputs=2:duration=first:normalize=0:dropout_transition=0[a1];")
        last = "a1"
    tail = "asplit=2[aout][aout2]" if copies == 2 else "anull[aout]"
    if normalize:
        a += f"[{last}]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,{tail};"
    else:
        a += f"[{last}]{tail};"
    return a


# ---------------------------------------------------------------- render
def plan_clip(path: str, start: float, dur: float, s: dict, src: dict, style: str,
              model_name: str = "base", api_key: str = "", words: Optional[list] = None,
              edit: Optional[dict] = None) -> dict:
    """All the analysis for one clip: silence cuts, hype peaks, action centre, caption words."""
    hop = 0.1
    trim = s.get("trim_silence", True) or style == "montage"
    db = _audio_db(path, start, dur, rate=8000, hop=hop)
    keep = [(0.0, dur)]
    if edit is not None:
        keep = retention_segments(db, hop, dur, words or [], frame_motion(path, start, dur), edit, trim, out_fps(src["fps"]))
    elif trim and db is not None and len(db):
        gap = 0.9 if style == "montage" else 1.6
        keep = keep_segments(db, hop, dur, thresh=-48.0 if style != "montage" else -38.0, min_gap=gap)
    zooms_on = style == "montage" or (s.get("zooms", True) and style != "blur")
    peaks = hype_peaks(db, hop, keep, 5 if style == "montage" else 3) if zooms_on else []
    amp = 0.14 if style == "montage" else 0.07
    W = 1080
    H = 1920
    split_h = int(H * 0.40)
    if style == "split":
        crop_frac = min(1.0, src["height"] * (W / (H - split_h)) / src["width"])
    else:
        crop_frac = min(1.0, src["height"] * W / H / src["width"])
    avoid = src.get("facecam") if edit is not None and style in FACECAM_STYLES else None
    center = 0.5 if style == "blur" else action_center(path, start, dur, crop_frac, avoid)
    track_out: list = []
    if style != "blur" and s.get("follow_action", True):
        try:
            for t, c in action_track(path, start, dur, crop_frac, avoid):
                o = remap_time(t, keep)                                  # source time -> output time (after silence cuts)
                if o is not None:
                    track_out.append((round(o, 2), c))
            if len(track_out) < 3:
                track_out = []
        except Exception:
            logger.exception("action track failed; using a fixed crop")
            track_out = []
    if words is None and s.get("captions", True):
        try:
            words = transcribe_words(path, start, dur, model_name, s.get("caption_lang", "hinglish"), api_key)
        except Exception:
            logger.exception("caption transcription failed")
            words = []
    out_words = []
    for w in (words or []):
        if edit is not None and not any(a - .001 <= w["s"] < w["e"] <= b + .001 for a, b in keep):
            continue
        a, b = remap_time(w["s"], keep), remap_time(w["e"], keep)
        if a is None and b is None:
            continue
        a = a if a is not None else max(0.0, (b or 0) - 0.25)
        b = b if b is not None else a + 0.25
        out_words.append({"w": w["w"], "s": a, "e": max(b, a + 0.08)})
    cap_y = None
    if out_words and s.get("caption_pos", "auto") == "auto" and style not in ("blur", "split") and crop_frac < 0.999:
        try:
            cap_y = quiet_caption_y(path, start, dur, crop_frac, float(center))
        except Exception:
            logger.exception("caption placement analysis failed")
    if edit is not None and style == "facecam" and cap_y and cap_y < .45:
        cap_y = None
    return {"keep": keep, "peaks": [float(p) for p in peaks], "amp": amp, "center": float(center), "track": track_out, "words": out_words, "cap_y": cap_y,
            "retention": edit is not None,
            "split_h": split_h, "out_dur": round(sum(b - a for a, b in keep), 3)}


def _select_expr(keep: list[tuple[float, float]], dur: float) -> str:
    if len(keep) == 1 and keep[0][0] <= 0.01 and keep[0][1] >= dur - 0.01:
        return ""
    return "+".join(f"between(t\\,{a:.3f}\\,{b:.3f})" for a, b in keep)


def _join_edits(keep: list[tuple[float, float]], audio: bool, fps: int) -> str:
    """Trim both streams at the same points, including inside audio packets."""
    n = len(keep)
    graph = f"[0:v:0]fps={fps},split={n}" + "".join(f"[iv{i}]" for i in range(n)) + ";"
    if audio:
        graph += f"[0:a:0]asplit={n}" + "".join(f"[ia{i}]" for i in range(n)) + ";"
    for i, (a, b) in enumerate(keep):
        where = f"start={a:.6f}:end={b:.6f}"
        graph += f"[iv{i}]trim={where},setpts=PTS-STARTPTS[ev{i}];"
        if audio:
            graph += f"[ia{i}]atrim={where},asetpts=PTS-STARTPTS[ea{i}];"
    graph += "".join(f"[ev{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[editv];"
    if audio:
        graph += "".join(f"[ea{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[edita];"
    return graph


_ENC_CACHE: dict = {}


def _bench(args: list[str]) -> Optional[float]:
    """Seconds to encode 4 s of 1080x1920 test video with `args`, or None if the encoder isn't usable."""
    t0 = time.time()
    r = _run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=30:d=4", "-pix_fmt", "yuv420p",
              *args, "-f", "null", "-"])
    return (time.time() - t0) if r.returncode == 0 else None


def hw_encoder() -> Optional[str]:
    """Fastest usable hardware H.264 encoder (nvenc / qsv / amf), or None. Benchmarked once and remembered:
    only used when it is clearly faster than x264 on this machine."""
    if "hw" in _ENC_CACHE:
        return _ENC_CACHE["hw"]
    cp = ANALYSIS_DIR / "encoder.json"
    try:
        _ENC_CACHE["hw"] = json.loads(cp.read_text()).get("hw")
        return _ENC_CACHE["hw"]
    except Exception:
        pass
    if os.environ.get("CLIPPER_HW_ENCODE", "auto").lower() in ("0", "off", "no", "false"):
        _ENC_CACHE["hw"] = None
        return None
    base = _bench(["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"])
    best, best_t = None, (base or 1e9) / 1.4          # must beat x264 by 40%
    for name, args in (("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "23", "-b:v", "0"]),
                       ("h264_qsv", ["-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]),
                       ("h264_amf", ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"])):
        t = _bench(args)
        if t is not None and t < best_t:
            best, best_t = name, t
    _ENC_CACHE["hw"] = best
    try:
        cp.write_text(json.dumps({"hw": best, "x264_s": base}))
    except OSError:
        pass
    logger.info("video encoder: %s (x264 benchmark %.1fs)", best or "libx264", base or -1)
    return best


def video_encoder(preset: str, crf: int) -> list[str]:
    hw = hw_encoder()
    tail = ["-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    if hw == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", str(crf), "-b:v", "0", *tail]
    if hw == "h264_qsv":
        return ["-c:v", "h264_qsv", "-global_quality", str(crf), "-preset", "veryfast", *tail]
    if hw == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf), *tail]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), *tail]



def render(path: str, start: float, dur: float, final: str, raw: Optional[str], s: dict, src: dict,
           style: str, plan: dict, watermark: str, scale: float = 1.0, preset: str = "veryfast",
           crf: int = 21, tag: str = "") -> bool:
    """One decode, one layout graph, up to two encodes (clean raw + captioned/watermarked final).
    Returns True if the output has audio."""
    import clipper  # lazy for has_audio
    W, H = _even(1080 * scale), _even(1920 * scale)
    split_h = _even(plan["split_h"] * scale)
    fps = out_fps(src["fps"]) if scale >= 0.99 else 30
    facecam = src.get("facecam") if style in FACECAM_STYLES else None
    sel = _select_expr(plan["keep"], dur)
    audio = clipper.has_audio(path)
    joined = plan.get("retention") and len(plan["keep"]) > 1
    prefix = _join_edits(plan["keep"], audio, fps) if joined else ""
    if joined:
        sel = ""
    zexpr = _zoom_expr(plan["peaks"], plan["amp"])
    graph = prefix + video_graph(style, src, W, H, fps, facecam, plan["center"], zexpr, sel, split_h,
                                 plan.get("track"), "[editv]" if joined else "[0:v:0]")
    ass_rel = None
    if s.get("captions", True) and plan["words"]:
        name = hashlib.md5(f"{final}|{tag}".encode()).hexdigest()[:16]
        p = build_ass(plan["words"], s, W, H, style, split_h, ASS_DIR / f"{name}.ass", plan.get("cap_y"), plan.get("retention", False))
        if p:
            ass_rel = p.relative_to(BASE_DIR).as_posix()
    wm = watermark if s.get("watermark", True) else ""
    graph += f"[base]setsar=1,split=2[r][f0];[f0]{overlay_chain(wm, W, H, ass_rel)}[f];" if raw else \
             f"[base]setsar=1,{overlay_chain(wm, W, H, ass_rel)}[f];"
    music = music_file() if (s.get("music_enabled") and audio) else None
    inputs = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", path]
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
    if audio:
        graph += audio_graph(sel, music, int(s.get("music_volume", 12)), bool(s.get("normalize_audio", True)),
                             copies=2 if raw else 1, input_label="[edita]" if joined else "[0:a:0]")
    graph = graph.rstrip(";")
    enc_v = video_encoder(preset, crf)
    a_codec = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    enc_a = ["-map", "[aout]", *a_codec] if audio else ["-an"]
    outs = []
    if raw:
        outs += ["-map", "[r]", *(["-map", "[aout2]", *a_codec] if audio else ["-an"]), *enc_v,
                 "-t", f"{plan['out_dur'] + 0.05:.3f}", raw]
    outs += ["-map", "[f]", *enc_a, *enc_v, "-t", f"{plan['out_dur'] + 0.05:.3f}", final]
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts", *inputs,
           "-filter_complex", graph, *outs]
    r = _run(cmd, cwd=str(BASE_DIR))
    if r.returncode != 0 or not os.path.exists(final):
        raise RuntimeError(f"clip cut failed: {r.stderr.decode(errors='ignore')[-600:]}")
    return audio


def render_preview(path: str, t: float, s: dict, src: dict, out: str, seconds: float = 5.0) -> dict:
    """A short, half-size sample made with the real render pipeline (uses demo captions)."""
    style = resolve_style(s.get("style", "auto"), src.get("facecam"))
    t = _clamp(t, 0, max(0.0, src["duration"] - seconds - 0.1))
    s2 = dict(s, trim_silence=False)
    plan = plan_clip(path, t, seconds, s2, src, style, words=demo_words(seconds) if s.get("captions", True) else [])
    plan["keep"] = [(0.0, seconds)]
    plan["out_dur"] = seconds
    if s.get("zooms", True) or style == "montage":
        plan["peaks"] = plan["peaks"] or [round(seconds * 0.55, 2)]
    render(path, t, seconds, out, None, s2, src, style, plan, s.get("_watermark", ""), scale=0.5,
           preset="ultrafast", crf=26, tag="preview")
    return {"style": style, "start": round(t, 2)}
