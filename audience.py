"""Audience signals for a YouTube source video: moments viewers point at in the comments ("12:34 so funny")
and, when YouTube exposes it, the "Most replayed" heatmap. Public data only, fetched with yt-dlp and cached.

Used to nudge highlight scoring toward moments real people reacted to."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
CACHE = BASE_DIR / "cache" / "analysis"
CACHE.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger("clipper")

_TS = re.compile(r"(?<![\d:.])(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)(?![\d:])")
_busy: dict[str, threading.Event] = {}
_lock = threading.Lock()
MAX_COMMENTS = 400


def video_id(path_or_name) -> Optional[str]:
    m = re.search(r"\[([\w-]{11})\]", Path(str(path_or_name)).name)
    return m.group(1) if m else None


def _file(vid: str) -> Path:
    return CACHE / f"aud_{vid}.json"


def parse_timestamps(text: str, duration: float) -> list[float]:
    out = []
    for m in _TS.finditer(text or ""):
        h, mi, s = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
        t = h * 3600 + mi * 60 + s
        if 0 < t < duration:
            out.append(float(t))
    return out


def load(vid: Optional[str]) -> Optional[dict]:
    if not vid:
        return None
    try:
        return json.loads(_file(vid).read_text(encoding="utf-8"))
    except Exception:
        return None


def fetch(vid: str, force: bool = False) -> Optional[dict]:
    """Download the top comments (no video) and the replay heatmap; cache {comments:[{text,likes}], heatmap:[...]}."""
    if not vid:
        return None
    if not force:
        got = load(vid)
        if got is not None:
            return got
    with _lock:
        ev = _busy.get(vid)
        if ev is None:
            ev = _busy[vid] = threading.Event()
            mine = True
        else:
            mine = False
    if not mine:                                           # someone else is already fetching: wait for them
        ev.wait(120)
        return load(vid)
    try:
        import yt_dlp  # type: ignore
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True, "getcomments": True,
                "socket_timeout": 20, "retries": 2,
                "extractor_args": {"youtube": {"max_comments": [str(MAX_COMMENTS), "all", "0", "0"], "comment_sort": ["top"]}}}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        comments = [{"text": str(c.get("text") or "")[:600], "likes": int(c.get("like_count") or 0)}
                    for c in (info.get("comments") or [])]
        heat = [{"s": float(h["start_time"]), "e": float(h["end_time"]), "v": float(h["value"])}
                for h in (info.get("heatmap") or [])]
        data = {"comments": comments, "heatmap": heat, "views": info.get("view_count"), "duration": info.get("duration")}
        _file(vid).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        logger.info("audience signal %s: %d comments, %d heatmap points", vid, len(comments), len(heat))
        return data
    except Exception:
        logger.exception("could not fetch audience signal for %s", vid)
        return None
    finally:
        with _lock:
            _busy.pop(vid, None)
        ev.set()


def prefetch(vid: Optional[str]) -> None:
    """Start fetching in the background (called when a YouTube link is loaded)."""
    if vid and load(vid) is None:
        threading.Thread(target=fetch, args=(vid,), daemon=True, name=f"audience-{vid}").start()


def boost_track(vid: Optional[str], duration: float, n: int):
    """Per-second numpy array (length n): bigger where comments point at a timestamp or the replay heatmap peaks.
    Returns (array, info) or (None, None) when there is no usable signal."""
    import numpy as np  # type: ignore
    data = load(vid)
    if not data:
        return None, None
    b = np.zeros(n, dtype=np.float32)
    marks = 0
    for c in data.get("comments", []):
        ts = parse_timestamps(c.get("text", ""), duration)
        if not ts:
            continue
        w = 1.0 + math.log1p(max(0, int(c.get("likes", 0))))
        for t in set(ts):
            marks += 1
            i0, i1 = max(0, int(t) - 20), min(n, int(t) + 21)
            x = np.arange(i0, i1) - t
            b[i0:i1] += (w * np.exp(-(x * x) / (2 * 7.0 ** 2))).astype(np.float32)       # ±7 s bump around the stamp
    heat = data.get("heatmap") or []
    if heat:
        h = np.zeros(n, dtype=np.float32)
        for p in heat:
            i0, i1 = max(0, int(p["s"])), min(n, int(math.ceil(p["e"])))
            h[i0:i1] = max(float(p["v"]), 0.0)
        if h.max() > 0:
            b += (h / h.max()) * (b.max() * 0.6 + 1.0)
    if b.max() <= 0:
        return None, {"comments": len(data.get("comments", [])), "marks": 0, "heatmap": bool(heat)}
    return b, {"comments": len(data.get("comments", [])), "marks": marks, "heatmap": bool(heat)}
