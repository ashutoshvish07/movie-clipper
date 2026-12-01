"""Schedule manager — persistent post schedule + Facebook scheduling.

Stores schedule.json:
{
  "clips": [
    {
      "clip_id": "movie/clip_01",
      "movie": "...",
      "index": 1,
      "title": "...",
      "caption": "...",
      "scheduled_time": "2026-06-02 10:00",
      "scheduled_unix": 1717322400,
      "fb_video_id": null,
      "status": "scheduled | posted | failed | pending",
      "platform": "facebook",
      "error": null,
      "updated_at": 1717100000
    }
  ]
}
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import social

logger = logging.getLogger("scheduler")

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
SCHEDULE_PATH = BASE_DIR / "schedule.json"

_lock = threading.Lock()

# Minimum lead time for Facebook scheduled posts
FB_MIN_LEAD_SECONDS = 12 * 60       # 12 minutes (Graph wants >=10)
FB_MAX_LEAD_SECONDS = 6 * 30 * 24 * 60 * 60  # ~6 months


# ----------------------------------------------------------------------------
# Schedule store
# ----------------------------------------------------------------------------
def _load() -> dict:
    if not SCHEDULE_PATH.exists():
        return {"clips": []}
    try:
        return json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"clips": []}


def _save(d: dict) -> None:
    SCHEDULE_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def load_schedule() -> list[dict]:
    with _lock:
        return _load().get("clips", [])


def upsert_entry(entry: dict) -> None:
    """Insert or update by clip_id."""
    with _lock:
        d = _load()
        for i, c in enumerate(d["clips"]):
            if c.get("clip_id") == entry.get("clip_id"):
                d["clips"][i] = entry
                _save(d)
                return
        d["clips"].append(entry)
        _save(d)


def remove_entry(clip_id: str) -> bool:
    with _lock:
        d = _load()
        before = len(d["clips"])
        d["clips"] = [c for c in d["clips"] if c.get("clip_id") != clip_id]
        _save(d)
        return len(d["clips"]) < before


def get_entry(clip_id: str) -> Optional[dict]:
    for c in load_schedule():
        if c.get("clip_id") == clip_id:
            return c
    return None


# ----------------------------------------------------------------------------
# Discover all processed clips
# ----------------------------------------------------------------------------
def list_all_clips() -> list[dict]:
    """Walk output/ and return one dict per fully-produced clip."""
    out: list[dict] = []
    if not OUTPUT_DIR.exists():
        return out
    schedule_by_id = {c["clip_id"]: c for c in load_schedule()}

    for movie_dir in sorted(OUTPUT_DIR.iterdir(), key=lambda p: p.name):
        if not movie_dir.is_dir():
            continue
        for clip_dir in sorted(movie_dir.iterdir(), key=lambda p: p.name):
            if not clip_dir.is_dir() or not clip_dir.name.startswith("clip_"):
                continue
            meta_path = clip_dir / "metadata.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            final = clip_dir / f"{clip_dir.name}_final.mp4"
            if not final.exists():
                continue
            thumb = clip_dir / "thumbnail.jpg"
            clip_id = f"{movie_dir.name}/{clip_dir.name}"
            sched = schedule_by_id.get(clip_id)
            out.append({
                "clip_id": clip_id,
                "movie": movie_dir.name,
                "movie_display": movie_dir.name.replace("_", " "),
                "clip_dir": clip_dir.name,
                "index": meta.get("index"),
                "title": meta.get("chapter_title", clip_dir.name),
                "hook": meta.get("hook", ""),
                "caption": meta.get("caption", ""),
                "hashtags": meta.get("hashtags", ""),
                "next_part_text": meta.get("next_part_text", ""),
                "duration": meta.get("duration", 0),
                "start_time": meta.get("start_time"),
                "end_time": meta.get("end_time"),
                "video_url": f"/output/{movie_dir.name}/{clip_dir.name}/{final.name}",
                "thumbnail_url": f"/output/{movie_dir.name}/{clip_dir.name}/thumbnail.jpg" if thumb.exists() else None,
                "schedule": sched,  # may be None
            })
    return out


# ----------------------------------------------------------------------------
# Time helpers
# ----------------------------------------------------------------------------
def parse_dt(date_str: str, time_str: str) -> datetime:
    """Parse 'YYYY-MM-DD' + 'HH:MM' (24h) into a local-time datetime."""
    return datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def fmt_pretty(dt: datetime) -> str:
    return dt.strftime("%b %d, %Y at %I:%M %p")


# ----------------------------------------------------------------------------
# Scheduling actions
# ----------------------------------------------------------------------------
def _find_files_for(clip_id: str) -> tuple[Optional[Path], Optional[Path], Optional[dict]]:
    parts = clip_id.split("/")
    if len(parts) != 2:
        return None, None, None
    movie, cdir = parts
    clip_dir = OUTPUT_DIR / movie / cdir
    final = clip_dir / f"{cdir}_final.mp4"
    thumb = clip_dir / "thumbnail.jpg"
    meta_path = clip_dir / "metadata.json"
    meta = None
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = None
    return (final if final.exists() else None,
            thumb if thumb.exists() else None,
            meta)


def schedule_clip(
    clip_id: str,
    when: datetime,
    page_id: str,
    access_token: str,
    platform: str = "facebook",
) -> dict:
    """Upload + schedule a single clip. Returns the saved entry."""
    final, thumb, meta = _find_files_for(clip_id)
    if not final:
        return {"ok": False, "error": f"final video not found for {clip_id}"}

    now = time.time()
    unix = int(when.timestamp())
    lead = unix - int(now)
    if lead < FB_MIN_LEAD_SECONDS:
        return {"ok": False, "error": f"scheduled time must be at least {FB_MIN_LEAD_SECONDS // 60} minutes in the future"}
    if lead > FB_MAX_LEAD_SECONDS:
        return {"ok": False, "error": "scheduled time cannot be more than ~6 months ahead"}

    entry = {
        "clip_id": clip_id,
        "movie": clip_id.split("/")[0],
        "index": (meta or {}).get("index"),
        "title": (meta or {}).get("chapter_title", clip_id),
        "caption": (meta or {}).get("caption", ""),
        "scheduled_time": fmt_dt(when),
        "scheduled_unix": unix,
        "fb_video_id": None,
        "status": "pending",
        "platform": platform,
        "error": None,
        "updated_at": int(now),
    }
    upsert_entry(entry)

    if platform != "facebook":
        entry["status"] = "failed"
        entry["error"] = f"platform '{platform}' not yet supported"
        upsert_entry(entry)
        return {"ok": False, "error": entry["error"], "entry": entry}

    if not page_id or not access_token:
        # No credentials yet — keep as 'pending' so the user sees the slot
        entry["status"] = "pending"
        entry["error"] = "Facebook credentials missing in config.json"
        upsert_entry(entry)
        return {"ok": False, "error": entry["error"], "entry": entry}

    try:
        # Compose visible caption from caption + next-part tease + hashtags
        desc = social.build_fb_description(meta or {})
        resp = social.upload_video(
            page_id=page_id,
            access_token=access_token,
            video_path=str(final),
            caption=desc,
            thumbnail_path=str(thumb) if thumb else None,
            scheduled_publish_time=unix,
        )
        entry["fb_video_id"] = resp.get("id")
        entry["status"] = "scheduled"
        entry["error"] = None
        upsert_entry(entry)
        return {"ok": True, "entry": entry}
    except Exception as e:
        entry["status"] = "failed"
        entry["error"] = str(e)
        upsert_entry(entry)
        logger.error("schedule_clip %s failed: %s", clip_id, e)
        return {"ok": False, "error": str(e), "entry": entry}


def bulk_schedule(
    clip_ids: list[str],
    start_dt: datetime,
    interval_days: int,
    page_id: str,
    access_token: str,
    platform: str = "facebook",
) -> list[dict]:
    """Schedule a list of clip_ids spaced `interval_days` apart starting at start_dt."""
    interval_days = max(0, int(interval_days))
    results: list[dict] = []
    for i, clip_id in enumerate(clip_ids):
        when = start_dt + timedelta(days=i * interval_days) if interval_days > 0 else start_dt
        res = schedule_clip(clip_id, when, page_id, access_token, platform=platform)
        results.append({"clip_id": clip_id, "scheduled_time": fmt_dt(when), **res})
    return results


def cancel_scheduled(clip_id: str, page_id: str, access_token: str) -> dict:
    """Delete the scheduled FB video (if any) and remove the local entry."""
    entry = get_entry(clip_id)
    if not entry:
        return {"ok": False, "error": "not in schedule"}
    fb_id = entry.get("fb_video_id")
    if fb_id and page_id and access_token:
        try:
            import requests
            r = requests.delete(
                f"https://graph.facebook.com/v19.0/{fb_id}",
                params={"access_token": access_token},
                timeout=30,
            )
            if r.status_code >= 400:
                j = {}
                try:
                    j = r.json()
                except Exception:
                    pass
                msg = (j.get("error") or {}).get("message") or f"HTTP {r.status_code}"
                # Even if FB-side delete fails, still remove the local entry so the UI clears
                remove_entry(clip_id)
                return {"ok": False, "error": f"FB delete failed: {msg}", "local_removed": True}
        except Exception as e:
            remove_entry(clip_id)
            return {"ok": False, "error": str(e), "local_removed": True}
    removed = remove_entry(clip_id)
    return {"ok": removed}
