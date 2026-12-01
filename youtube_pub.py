"""YouTube Shorts auto-publishing: OAuth 2.0, resumable upload (videos.insert), upload queue + dashboard API.

Design notes
  * Talks to Google's REST endpoints with `requests` (already a dependency) - no extra packages.
  * Client ID/secret live in config.json (YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET) and are never sent to the browser.
  * OAuth tokens live in youtube_tokens.json (owner-only permissions where the OS supports it) and are never logged.
  * Upload records live in youtube_uploads.json, settings in youtube_settings.json.
  * One background worker uploads one clip at a time, honouring daily limit, minimum interval and retry settings.
"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests
import shorts
from flask import Blueprint, jsonify, redirect, render_template, request

log = logging.getLogger("clipper")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
# youtube.upload is the minimum to publish; youtube.readonly is only used to show the channel name/avatar.
CAP_PAUSE_S = 6 * 3600                # wait this long after YouTube says the channel's own upload limit is reached
SCOPE_EDIT = "https://www.googleapis.com/auth/youtube.force-ssl"      # lets the app edit title/category of videos already on the channel
SCOPE_ANALYTICS = "https://www.googleapis.com/auth/yt-analytics.readonly"   # watch time / retention per video
ANALYTICS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly", SCOPE_EDIT, SCOPE_ANALYTICS]

DEFAULT_SETTINGS = {
    "auto_upload": False,          # upload new clips by itself after each run
    "require_review": False,       # True = every Short needs the Review step (footage permission) before it can be queued
    "approval": "manual",          # "manual" = wait for Publish click, "auto" = upload without asking
    "privacy": "public",           # private | unlisted | public
    "allow_public": True,          # untick to force everything to stay private
    "schedule_enabled": False,
    "schedule_first": "",          # ISO time (UTC) of the first slot
    "schedule_every_min": 120,
    "max_per_day": 6,
    "min_interval_min": 10,
    "title_format": "{title}",
    "description_template": "{caption}\n\n{hashtags}",
    "hashtags": "",
    "smart_tags": True,            # add popular game / genre hashtags automatically
    "retries": 3,
    "retry_delay_min": 5,
    "credit_enabled": True,        # credit the original video's creator in every description
    "credit_name": "",             # manual override; blank = use the channel found when the link was loaded
    "credit_handle": "",           # e.g. @OriginalChannel
    "credit_url": "",              # manual link to the original video / channel
}
PRIVACY = ("private", "unlisted", "public")
STATUSES = ("pending", "uploading", "uploaded", "scheduled", "failed")

bp = Blueprint("youtube", __name__)
BASE_DIR_CACHE = Path(__file__).resolve().parent / "cache" / "analysis"
_lock = threading.RLock()
_wake = threading.Event()
_stats_lock = threading.Lock()
_editing: set[str] = set()
_states: dict[str, float] = {}          # oauth state -> created time
_ctx: dict = {}


def init(base_dir: Path, output_dir: Path, load_cfg, save_cfg) -> None:
    _ctx.update(base=Path(base_dir), out=Path(output_dir), load_cfg=load_cfg, save_cfg=save_cfg)
    _recover_stuck()
    threading.Thread(target=_worker, daemon=True, name="youtube-uploader").start()
    threading.Thread(target=_performance_worker, daemon=True, name="youtube-performance").start()


# ---------------------------------------------------------------- storage
def _path(name: str) -> Path:
    return _ctx["base"] / name


def _read(name: str, default):
    try:
        return json.loads(_path(name).read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(name: str, data, private: bool = False) -> None:
    p = _path(name)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if private:
        import secure
        secure.lock_file(tmp)          # owner-only (os.chmod does nothing useful on Windows)
    os.replace(tmp, p)


def get_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    s.update({k: v for k, v in _read("youtube_settings.json", {}).items() if k in DEFAULT_SETTINGS})
    return s


def _clean_settings(raw: dict) -> dict:
    s = get_settings()

    def i(key, lo, hi):
        try:
            s[key] = max(lo, min(hi, int(raw[key])))
        except (KeyError, TypeError, ValueError):
            pass

    def b(key):
        if key in raw:
            s[key] = bool(raw[key])

    def t(key, limit):
        if isinstance(raw.get(key), str):
            s[key] = raw[key].replace("\r", "")[:limit]

    for k in ("auto_upload", "allow_public", "schedule_enabled", "smart_tags", "credit_enabled", "require_review"):
        b(k)
    if raw.get("approval") in ("manual", "auto"):
        s["approval"] = raw["approval"]
    if raw.get("privacy") in PRIVACY:
        s["privacy"] = raw["privacy"]
    if isinstance(raw.get("schedule_first"), str):
        s["schedule_first"] = raw["schedule_first"][:40] if _parse_iso(raw["schedule_first"]) or not raw["schedule_first"] else s["schedule_first"]
    i("schedule_every_min", 5, 60 * 24 * 7)
    i("max_per_day", 1, 100)
    i("min_interval_min", 0, 24 * 60)
    i("retries", 0, 10)
    i("retry_delay_min", 1, 24 * 60)
    t("title_format", 200)
    t("description_template", 2000)
    t("hashtags", 300)
    t("credit_name", 100)
    t("credit_url", 300)
    if isinstance(raw.get("credit_handle"), str):
        h = re.sub(r"[^\w.\-]", "", raw["credit_handle"].strip().lstrip("@"))[:60]
        s["credit_handle"] = "@" + h if h else ""
    if s["credit_url"] and not re.match(r"https?://", s["credit_url"]):
        s["credit_url"] = ""
    s["credit_name"] = re.sub(r"[<>\n]", "", s["credit_name"]).strip()
    if s["privacy"] == "public" and not s["allow_public"]:
        s["privacy"] = "private"          # public needs explicit authorisation
    return s


def _parse_iso(v: str):
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _records() -> dict:
    p = _path("youtube_uploads.json")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        log.error("youtube_uploads.json is unreadable; trying the backup")
        try:
            return json.loads(_path("youtube_uploads.json.bak").read_text(encoding="utf-8"))
        except Exception:
            return {}


def _save_records(rec: dict) -> None:
    p = _path("youtube_uploads.json")
    try:                                                # keep one backup, refreshed at most every 10 minutes
        bak = _path("youtube_uploads.json.bak")
        if p.exists() and p.stat().st_size > 2 and (not bak.exists() or time.time() - bak.stat().st_mtime > 600):
            import shutil
            shutil.copy2(p, bak)
    except OSError:
        pass
    _write("youtube_uploads.json", rec)


def _update(cid: str, **fields) -> dict | None:
    with _lock:
        rec = _records()
        if cid not in rec:
            return None
        _apply_update(rec[cid], fields)
        _save_records(rec)
        return rec[cid]


def _apply_update(rec: dict, fields: dict) -> None:
    edited = any(k in fields and fields[k] != rec.get(k) for k in ("title", "description"))
    if edited and _requires_review(rec) and not rec.get("youtube_id"):
        rec.update(review=None, approved=False, publish_at=None, req_publish_at=None)
    rec.update(fields, updated_at=time.time())


def _requires_review(rec: dict) -> bool:
    if not get_settings().get("require_review"):
        return False                       # off by default: clips show the normal Upload / Schedule buttons
    return bool(rec.get("adaptive_shorts") or rec.get("is_short"))


def _revision(rec: dict) -> str:
    try:
        st = (_ctx["out"] / rec["file"]).stat()
        if not st.st_size:
            return ""
    except OSError:
        return ""
    fields = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, rec.get("title"), rec.get("description"))
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def _footage(rec: dict, meta: dict, *, inspect: bool = False) -> dict:
    ids = list(meta.get("source_ids") or [])
    source = meta.get("source_path") or Path(rec["file"]).parts[0]
    if not ids:
        ids = shorts.sources(source, _source_credit(meta))
    ids.append(f"run:{Path(rec['file']).parts[0]}")
    start = meta.get("source_start", meta.get("start_seconds"))
    length = meta.get("source_duration") or (meta.get("end_seconds", 0) - (start or 0)) or meta.get("duration")
    spans = meta.get("source_segments") or ([[start, start + length]] if start is not None and length and length > 0 else [])
    result = {"sources": ids, "spans": spans}
    if inspect:
        file = _ctx["out"] / rec["file"]
        with file.open("rb") as stream:
            result.update(size=file.stat().st_size, sha256=_file_digest(stream))
        raw = file.with_name(file.name.replace("_final.mp4", "_raw.mp4"))
        result["frames"] = (shorts.visual_fingerprint(raw) if raw.is_file() else []) or shorts.visual_fingerprint(file)
        if not result["frames"]:
            raise ValueError("No playable frames")
    return result


def _file_digest(stream) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


def _duplicate(rec: dict, all_records: dict) -> str:
    own = rec.get("footage") or {}
    if not own:
        return ""
    from itertools import chain

    for other in chain(all_records.values(), _read("youtube_footage_history.json", {}).values()):
        if rec["id"] == other["id"] and not other.get("archived"):
            continue
        if not other.get("youtube_id"):
            if other.get("status") not in ("pending", "uploading") or not other.get("approved"):
                continue
            review = other.get("review") or {}
            if _requires_review(other) and (not review.get("revision") or review["revision"] != _revision(other)):
                continue
        previous = other.get("footage")
        if not previous:
            try:
                previous = _footage(other, _clip_meta(other))
            except (OSError, ValueError):
                previous = {}
        if own.get("sha256") and not previous.get("sha256") and not other.get("archived"):
            file = _ctx["out"] / other["file"]
            try:
                if file.stat().st_size == own.get("size"):
                    with file.open("rb") as stream:
                        previous["sha256"] = _file_digest(stream)
            except OSError:
                pass
        if (own.get("sha256") and own["sha256"] == previous.get("sha256")
                or set(own.get("sources", ())).intersection(previous.get("sources", ()))
                and shorts.overlaps(own.get("spans", []), previous.get("spans", []))
                or shorts.matching_footage(own.get("frames", []), previous.get("frames", []))):
            return f'This Short duplicates or overlaps “{other.get("title") or other["id"]}”.'
    return ""


def _review_problem(rec: dict, all_records: dict) -> str:
    if not _requires_review(rec):
        return ""
    if rec["id"] in _editing:
        return "Wait for the current video edit to finish before publishing."
    review = rec.get("review") or {}
    if not review.get("basis") or not review.get("revision") or review["revision"] != _revision(rec):
        return "Review the current video and confirm footage permission before publishing or scheduling."
    return _duplicate(rec, all_records)


def begin_clip_edit(cid: str) -> bool:
    with _lock:
        rec = _records().get(cid)
        if cid in _editing or (rec and rec["status"] == "uploading"):
            return False
        _editing.add(cid)
        return True


def finish_clip_edit(cid: str, meta: dict | None, changed_cut: bool) -> None:
    with _lock:
        try:
            records = _records()
            rec = records.get(cid)
            if not meta or not rec or not _requires_review(rec) or rec.get("youtube_id"):
                return
            rec.update(review=None, approved=False, req_publish_at=None, publish_at=None, error=None,
                       duration=meta.get("duration"), footage=_footage(rec, meta), updated_at=time.time())
            if meta.get("adaptive_shorts"):
                rec["editorial"] = _editorial(meta)
                if changed_cut:
                    rec["title"], rec["description"] = build_metadata(meta, get_settings())
            _save_records(records)
        finally:
            _editing.discard(cid)


# ---------------------------------------------------------------- OAuth
def _client() -> tuple[str, str]:
    cfg = _ctx["load_cfg"]()
    return str(cfg.get("YOUTUBE_CLIENT_ID") or "").strip(), str(cfg.get("YOUTUBE_CLIENT_SECRET") or "").strip()


def _redirect_uri() -> str:
    """Always the same string, whichever address the page was opened from (localhost vs 127.0.0.1),
    because Google requires it to match the registered URI exactly. Override with YOUTUBE_REDIRECT_URI in config.json."""
    custom = str(_ctx["load_cfg"]().get("YOUTUBE_REDIRECT_URI") or "").strip()
    if custom:
        return custom
    port = request.host.rsplit(":", 1)[-1] if ":" in request.host else "80"
    return f"http://127.0.0.1:{port}/youtube/callback"


def _tokens() -> dict:
    return _read("youtube_tokens.json", {})


def _clear_tokens() -> None:
    try:
        _path("youtube_tokens.json").unlink()
    except OSError:
        pass


class YtError(Exception):
    def __init__(self, msg: str, retry: bool = True, pause_until: float = 0.0, fatal_auth: bool = False, cap: bool = False):
        super().__init__(msg)
        self.retry, self.pause_until, self.fatal_auth, self.cap = retry, pause_until, fatal_auth, cap


def _access_token() -> str:
    """Valid access token, refreshing it when it is about to expire."""
    with _lock:
        t = _tokens()
        if not t.get("refresh_token") and not t.get("access_token"):
            raise YtError("No YouTube channel is connected.", retry=False, fatal_auth=True)
        if t.get("access_token") and t.get("expires_at", 0) - 60 > time.time():
            return t["access_token"]
        cid, secret = _client()
        if not t.get("refresh_token") or not cid:
            raise YtError("YouTube connection expired. Please reconnect your channel.", retry=False, fatal_auth=True)
        try:
            r = requests.post(TOKEN_URL, data={"client_id": cid, "client_secret": secret,
                                               "refresh_token": t["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
        except requests.RequestException as e:
            raise YtError("Couldn't reach Google to refresh the login. Check your internet connection.") from e
        if r.status_code != 200:
            err = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}).get("error")
            if err in ("invalid_grant", "invalid_client", "unauthorized_client"):
                _clear_tokens()
                _write("youtube_state.json", {"revoked": True, "at": time.time()})
                raise YtError("Google access was revoked or expired. Please reconnect your YouTube channel.", retry=False, fatal_auth=True)
            raise YtError(f"Google refused to refresh the login ({r.status_code}).")
        j = r.json()
        t.update(access_token=j["access_token"], expires_at=time.time() + int(j.get("expires_in", 3600)))
        _write("youtube_tokens.json", t, private=True)
        return t["access_token"]


def _fetch_channel(access: str) -> dict:
    r = requests.get(CHANNELS_URL, params={"part": "snippet", "mine": "true"},
                     headers={"Authorization": f"Bearer {access}"}, timeout=30)
    if r.status_code != 200:
        raise YtError("Connected to Google, but couldn't read your YouTube channel. Make sure this account has a YouTube channel.", retry=False)
    items = r.json().get("items") or []
    if not items:
        raise YtError("This Google account has no YouTube channel. Create one at youtube.com first.", retry=False)
    sn = items[0]["snippet"]
    thumbs = sn.get("thumbnails", {})
    return {"id": items[0]["id"], "title": sn.get("title", ""),
            "thumbnail": (thumbs.get("default") or thumbs.get("medium") or {}).get("url", ""),
            "handle": sn.get("customUrl", "")}


def _channel_cached() -> dict | None:
    t = _tokens()
    return t.get("channel") if t else None


# ---------------------------------------------------------------- metadata
class _Safe(dict):
    def __missing__(self, k):
        return ""


def _tags_text(v) -> str:
    if isinstance(v, (list, tuple)):
        return " ".join(str(x) for x in v)
    return str(v or "")


def _fmt(template: str, **kw) -> str:
    try:
        return template.format_map(_Safe(**kw))
    except (ValueError, IndexError):
        return template


def _clean_title(s: str) -> str:
    s = re.sub(r"[<>]", "", " ".join(s.split()))
    if len(s) > 100:
        s = s[:99].rstrip() + "…"
    return s or "Clip"


def _detect_game_for_clip(clip: dict) -> dict:
    import clipper
    if clip.get("adaptive_shorts"):
        return clipper._verified_game(clip)
    src_title = (clip.get("source_credit") or {}).get("title") or clip.get("movie_name") or ""
    return clipper.detect_game(src_title, clip.get("chapter_title", ""), clip.get("fb_caption", ""), clip.get("transcript", ""))


def suggest_tags(*texts: str) -> list[str]:
    """Game-accurate, relevant hashtags (3-5 tags; never mixes GTA 6 into GTA 5)."""
    import clipper
    gi = clipper.detect_game(*texts)
    return list(gi.get("tags") or ["#GamingShorts", "#Gaming", "#Shorts"])[:5]


def _tag_ok(t: str) -> bool:
    return 2 < len(t) <= 24 and t.startswith("#") and re.fullmatch(r"#\w+", t) is not None


_SPAM_TAGS = {"#viral", "#trending", "#fyp", "#explore", "#hindirecap", "#movieexplained", "#moviescene"}


def merge_tags(clip: dict, settings: dict) -> str:
    """3-5 highly relevant, game-accurate hashtags (prioritizes clip-specific & game-specific tags)."""
    gi = _detect_game_for_clip(clip)
    forbidden = tuple(f.replace(" ", "") for f in (gi.get("forbidden") or ()))

    def keep(t: str) -> bool:
        if not _tag_ok(t):
            return False
        low = t.lower()
        if low in _SPAM_TAGS or re.fullmatch(r"#part\d+", low):
            return False
        return not any(low == f"#{fb}" or low.startswith(f"#{fb}_") for fb in forbidden)

    own = [t for t in _tags_text(clip.get("fb_hashtags")).split() if keep(t)]
    smart = [t for t in (gi.get("tags") or []) if keep(t)] if settings.get("smart_tags", True) else []
    extra = [t for t in settings.get("hashtags", "").split() if keep(t)]

    # Prefer clip's AI-generated relevant tags first, then game-specific tags, then user extras (3-5 total)
    order = own + smart + extra
    seen, out = set(), []
    for t in order:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    if len(out) < 3:
        for t in ("#GamingShorts", "#Gaming", "#Shorts"):
            if t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
            if len(out) >= 3:
                break
    return " ".join(out[:5])


def _source_credit(clip: dict) -> dict:
    """Original creator found when the YouTube link was loaded (saved on the clip, or looked up by video id)."""
    c = clip.get("source_credit")
    if isinstance(c, dict) and c:
        return c
    m = re.search(r"\[([\w-]{11})\]", str(clip.get("source_path") or ""))
    return (_read("source_credit.json", {}).get(m.group(1)) or {}) if m else {}


def build_credit(clip: dict, settings: dict) -> str:
    """'Original video' credit lines. Manual name/handle/link in the settings win over the auto-detected ones."""
    if not settings.get("credit_enabled", True):
        return ""
    auto = _source_credit(clip)
    name = (settings.get("credit_name") or auto.get("name") or "").strip()
    handle = (settings.get("credit_handle") or auto.get("handle") or "").strip()
    link = (settings.get("credit_url") or auto.get("video_url") or auto.get("channel_url") or "").strip()
    if not (name or handle):
        return ""
    who = " ".join(x for x in (name, handle if handle.lower() != name.lower() else "") if x)
    lines = [f"🎬 Original video by {who}"]
    if auto.get("title") and not settings.get("credit_url"):
        lines.append(f"📺 {auto['title']}")
    if link:
        lines.append(f"🔗 Watch the full video: {link}")
    lines.append("All credit to the original creator. Please support their channel! ❤️")
    return "\n".join(lines)


_LEGACY_TITLE_FMT = "{title} | {movie} Part {part} #Shorts"


def build_metadata(clip: dict, settings: dict) -> tuple[str, str]:
    if clip.get("adaptive_shorts"):
        import clipper

        credit = _source_credit(clip)
        creator = credit.get("name") or credit.get("handle")
        link = credit.get("video_url") or credit.get("channel_url")
        attribution = " · ".join(x for x in (creator, link) if x) if creator else ""
        tags = clipper._shorts_tags(clipper._verified_game(clip), (clip.get("virality") or {}).get("events") or [])
        desc = "\n\n".join(x for x in (clip.get("fb_caption"), attribution, tags) if x)
        return _clean_title(clip.get("chapter_title") or "Gameplay"), re.sub(r"[<>]", "", desc)[:4900]
    tags = merge_tags(clip, settings)
    credit = build_credit(clip, settings)
    kw = dict(title=clip.get("chapter_title") or f"Part {clip.get('index', '')}", movie=clip.get("movie_name", ""),
              part=clip.get("index", ""), caption=clip.get("fb_caption", ""), next=clip.get("next_part_text", ""),
              hashtags=tags, brand=clip.get("page_name", ""), credit=credit)
    tfmt = settings.get("title_format") or "{title}"
    # Avoid slapping legacy "| {movie} Part {part} #Shorts" bloat onto v2 curated titles
    if (clip.get("meta_version", 1) >= 2 or clip.get("title_candidates")) and tfmt == _LEGACY_TITLE_FMT:
        tfmt = "{title}"
    title = _clean_title(_fmt(tfmt, **kw))
    tpl = settings.get("description_template") or "{caption}\n\n{hashtags}"
    desc = re.sub(r"[<>]", "", _fmt(tpl, **kw)).strip()
    if credit and "{credit}" not in tpl:
        desc = (desc + "\n\n" + re.sub(r"[<>]", "", credit)).strip()
    if float(clip.get("duration") or 0) <= 60 and "#shorts" not in desc.lower() and "#gamingshorts" not in desc.lower():
        desc = (desc + "\n#Shorts").strip()
    return title, desc[:4900]


# ---------------------------------------------------------------- registering clips
def _editorial(clip: dict) -> dict:
    quality = clip.get("virality") or {}
    return {"style": clip.get("style"), "style_label": clip.get("style_label"),
            "moment": quality.get("kind"), "score": quality.get("score")}


def _rec_from_clip(movie_dir: str, clip: dict, approved: bool, aspect: str = "") -> tuple[str, dict]:
    idx = int(clip["index"])
    cid = f"{movie_dir}/clip_{idx:02d}"
    final = f"{movie_dir}/clip_{idx:02d}/clip_{idx:02d}_final.mp4"
    st = (_ctx["out"] / final)
    title, desc = build_metadata(clip, get_settings())
    record = {
        "id": cid, "movie": clip.get("movie_name", movie_dir), "index": idx, "title": title, "description": desc,
        "file": final, "thumb": f"{movie_dir}/clip_{idx:02d}/thumbnail.jpg", "duration": clip.get("duration"),
        "is_short": float(clip.get("duration") or 0) <= 60 and aspect != "16:9",
        "generated_at": st.stat().st_mtime if st.exists() else time.time(),
        "status": "pending", "approved": approved, "privacy": None, "publish_at": None,
        "youtube_id": None, "youtube_url": None, "error": None, "attempts": 0, "next_attempt": 0,
        "uploaded_at": None, "updated_at": time.time(),
    }
    if clip.get("adaptive_shorts"):
        record["adaptive_shorts"] = True
        record["editorial"] = _editorial(clip)
    if _requires_review(record):
        record.update(approved=False, footage=_footage(record, clip))
    return cid, record


def register_results(results: dict) -> int:
    """Called after a successful run: add its clips to the queue (auto-approved only if the user chose so)."""
    s = get_settings()
    approved = bool(s["auto_upload"] and s["approval"] == "auto")
    movie_dir = Path(results["output_root"]).name
    n = 0
    with _lock:
        rec = _records()
        for clip in results.get("clips", []):
            try:
                cid, r = _rec_from_clip(movie_dir, clip, approved, results.get("aspect", ""))
            except Exception:
                continue
            old = rec.get(cid)
            if old is None:
                rec[cid] = r
                n += 1
            elif old["status"] in ("pending", "failed") and not old.get("youtube_id"):
                if _requires_review(r):
                    review = old.get("review") or {}
                    if review.get("revision") and review["revision"] == _revision(old):
                        continue             # same reviewed file and text; keep its queue state and edits
                else:
                    r["approved"] = approved or (old["status"] == "pending" and old.get("approved", False))
                rec[cid] = r                      # re-created clip: refresh file/metadata, keep it queued
                n += 1
        _save_records(rec)
    if n:
        _wake.set()
    return n


def import_existing() -> int:
    """Pick up clips already on disk (older runs). They are never auto-approved."""
    n = 0
    with _lock:
        rec = _records()
        for meta in _ctx["out"].glob("*/clip_*/metadata.json"):
            movie_dir = meta.parent.parent.name
            try:
                clip = json.loads(meta.read_text(encoding="utf-8"))
                cid = f"{movie_dir}/clip_{int(clip['index']):02d}"
                if cid in rec:
                    continue
                aspect = ""
                if not clip.get("studio"):
                    import gaming

                    final = meta.parent / f"clip_{int(clip['index']):02d}_final.mp4"
                    info = gaming.probe(str(final))
                    aspect = "16:9" if info["width"] > info["height"] else "9:16"
                cid, r = _rec_from_clip(movie_dir, clip, False, aspect)
            except Exception:
                continue
            if cid not in rec and (_ctx["out"] / r["file"]).exists():
                rec[cid] = r
                n += 1
        if n:
            _save_records(rec)
    return n


# ---------------------------------------------------------------- upload
def _yt_error(r: requests.Response) -> YtError:
    try:
        err = r.json().get("error", {})
        reason = (err.get("errors") or [{}])[0].get("reason", "")
        text = err.get("message", "")
    except Exception:
        reason, text = "", r.text[:200]
    if r.status_code == 401:
        return YtError("YouTube rejected the login. Reconnect your channel.", retry=False, fatal_auth=True)
    if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
        return YtError("YouTube's daily upload quota is used up. It will retry automatically when the quota resets (midnight Pacific time).", pause_until=next_quota_reset() + 120)
    if reason == "uploadLimitExceeded":
        return YtError("YouTube's daily upload limit for this channel was reached (common for channels not verified by phone). "
                       "Uploads are paused and resume automatically; verify the channel at youtube.com/verify to raise the limit.",
                       pause_until=time.time() + CAP_PAUSE_S, cap=True)
    if reason in ("youtubeSignupRequired", "channelNotFound"):
        return YtError("This Google account has no YouTube channel. Create one at youtube.com first.", retry=False)
    if reason in ("forbidden", "insufficientPermissions", "forbiddenPrivacySetting"):
        return YtError("Google didn't grant permission to upload. Disconnect and reconnect, and allow video uploads.", retry=False, fatal_auth=True)
    if reason == "invalidPublishAt":
        return YtError("The scheduled publish time is invalid (it must be in the future).", retry=False)
    if r.status_code >= 500:
        return YtError("YouTube had a temporary problem. Will retry.")
    return YtError(f"YouTube refused the upload ({r.status_code}): {text[:160]}", retry=False)


def _insert(rec: dict, privacy: str, publish_at: str | None) -> dict:
    with (_ctx["out"] / rec["file"]).open("rb") as stream:
        if _requires_review(rec) and _file_digest(stream) != (rec.get("footage") or {}).get("sha256"):
            raise YtError("The video changed after review. Review the current version before publishing.", retry=False)
        return _send_upload(rec, privacy, publish_at, stream, os.fstat(stream.fileno()).st_size)


def _send_upload(rec: dict, privacy: str, publish_at: str | None, stream, size: int) -> dict:
    status = {"privacyStatus": "private" if publish_at else privacy, "selfDeclaredMadeForKids": False}
    if publish_at:
        status["publishAt"] = publish_at
    tags = [w.lstrip("#") for w in re.findall(r"#\w+", rec["description"])][:15]
    body = {"snippet": {"title": rec["title"], "description": rec["description"], "tags": tags, "categoryId": "20"}, "status": status}
    for attempt in (1, 2):                              # 2nd attempt after a forced token refresh
        token = _access_token()
        try:
            init = requests.post(UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"}, json=body,
                                 headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Length": str(size),
                                          "X-Upload-Content-Type": "video/mp4"}, timeout=60)
        except requests.RequestException as e:
            raise YtError("Couldn't reach YouTube. Check your internet connection.") from e
        if init.status_code == 401 and attempt == 1:
            t = _tokens()
            t["expires_at"] = 0
            _write("youtube_tokens.json", t, private=True)
            continue
        if init.status_code != 200:
            raise _yt_error(init)
        break
    loc = init.headers.get("Location")
    if not loc:
        raise YtError("YouTube didn't return an upload address. Will retry.")
    try:
        up = requests.put(loc, data=stream, headers={"Content-Length": str(size), "Content-Type": "video/mp4"}, timeout=(30, 1800))
    except requests.RequestException as e:
        raise YtError("The upload was interrupted (network problem). Will retry.") from e
    if up.status_code not in (200, 201):
        raise _yt_error(up)
    return up.json()


def _next_slot(settings: dict, rec_all: dict) -> str | None:
    if not settings["schedule_enabled"]:
        return None
    every = timedelta(minutes=settings["schedule_every_min"])
    slot = max(_parse_iso(settings["schedule_first"]) or datetime.now(timezone.utc), datetime.now(timezone.utc) + timedelta(minutes=15))
    for r in rec_all.values():
        d = _parse_iso(r["publish_at"]) if r.get("publish_at") else None
        if d and r["status"] in ("scheduled", "uploading") and d + every > slot:
            slot = d + every
    return slot.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


_DEVANAGARI = re.compile(r"[\u0900-\u097F]")


def _clip_meta(rec: dict) -> dict:
    p = _ctx["out"] / Path(rec["file"]).parent / "metadata.json"
    return json.loads(p.read_text(encoding="utf-8"))


def refresh_texts(ids: list[str] | None = None) -> dict:
    """Rebuild title/description of waiting clips: Hindi captions -> Hinglish, fresh hashtags."""
    import clipper
    s = get_settings()
    with _lock:
        rec_all = _records()
    targets = [r for r in rec_all.values() if r["status"] in ("pending", "failed") and not r.get("youtube_id") and (ids is None or r["id"] in ids)]
    metas, todo = {}, {}
    for r in targets:
        try:
            m = _clip_meta(r)
        except Exception:
            continue
        metas[r["id"]] = m
        if _DEVANAGARI.search(m.get("fb_caption", "") + m.get("next_part_text", "")):
            todo[r["id"]] = {"caption": m.get("fb_caption", ""), "next": m.get("next_part_text", "")}
    converted, warning = {}, None
    key = _ctx["load_cfg"]().get("GROQ_API_KEY")
    for i in range(0, len(todo), 8):                  # small batches keep the reply within limits
        part = dict(list(todo.items())[i:i + 8])
        try:
            converted.update(clipper.to_hinglish(part, key))
        except Exception as e:
            log.warning("hinglish conversion failed: %s", e)
            warning = clipper.friendly_error(e)
            break
    n = 0
    with _lock:
        rec_all = _records()
        for cid, m in metas.items():
            if cid not in rec_all:
                continue
            c = converted.get(cid)
            if c:
                m = dict(m, fb_caption=c["caption"], next_part_text=c["next"])
                try:                                    # keep the clip's own metadata in sync
                    (_ctx["out"] / Path(rec_all[cid]["file"]).parent / "metadata.json").write_text(json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
            title, desc = build_metadata(m, s)
            if rec_all[cid]["status"] != "uploading" and not rec_all[cid].get("youtube_id"):
                _apply_update(rec_all[cid], {"title": title, "description": desc})
            n += 1
        _save_records(rec_all)
    return {"updated": n, "converted": len(converted), "warning": warning}


def _upload_one(cid: str) -> None:
    s = get_settings()
    try:                                               # last safety net: never post Devanagari
        queued = _records().get(cid, {})
        if not _requires_review(queued) and _DEVANAGARI.search(queued.get("description", "")):
            refresh_texts([cid])
    except Exception:
        log.exception("pre-upload caption refresh failed")
    with _lock:
        rec_all = _records()
        rec = rec_all.get(cid)
        if not rec or rec["status"] != "pending" or not rec.get("approved"):
            return
        problem = _review_problem(rec, rec_all)
        if problem:
            rec.update(approved=False, req_publish_at=None, publish_at=None, error=problem, updated_at=time.time())
            _save_records(rec_all)
            return
        privacy = rec.get("privacy") or s["privacy"]
        authorized = bool(s["allow_public"] or rec.get("authorized"))
        if (privacy == "public" or rec.get("req_publish_at") or s["schedule_enabled"]) and not authorized:
            if privacy == "public":
                privacy = "private"
            publish_at = None                          # not authorised to go public later either
        else:
            publish_at = _next_slot(s, rec_all)
            want = _parse_iso(rec.get("req_publish_at") or "")
            if want:                                   # a time the user picked wins over automatic slots
                soon = datetime.now(timezone.utc) + timedelta(minutes=15)
                if want < soon + timedelta(minutes=2):  # too late to keep: take the next free slot of the schedule (never bunch clips)
                    want = _free_slot_after(rec_all, soon, exclude=cid)
                publish_at = want.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                rec["req_publish_at"] = publish_at
        rec.update(status="uploading", error=None, privacy=privacy, publish_at=publish_at,
                   attempts=rec.get("attempts", 0) + 1, started_at=time.time(), updated_at=time.time())
        _save_records(rec_all)
    try:
        f = _ctx["out"] / rec["file"]
        if not f.is_file() or f.stat().st_size == 0:
            raise YtError("The clip file is missing or empty. Re-create the clip.", retry=False)
        j = _insert(rec, privacy, publish_at)
        vid = j.get("id")
        _update(cid, status="scheduled" if publish_at else "uploaded", youtube_id=vid,
                youtube_url=f"https://youtube.com/shorts/{vid}" if rec.get("is_short") else f"https://youtu.be/{vid}",
                uploaded_at=time.time(), error=None)
        log.info("youtube upload ok: %s -> %s", cid, vid)
    except YtError as e:
        log.warning("youtube upload failed (%s): %s", cid, e)
        r = _records().get(cid, rec)
        if e.cap:                                       # the channel's own limit: keep it queued, pause everything, no retry burned
            _update(cid, status="pending", error=str(e), attempts=max(0, r.get("attempts", 1) - 1), next_attempt=e.pause_until)
            st = _read("youtube_state.json", {})
            st["cap_until"] = e.pause_until
            _write("youtube_state.json", st)
        elif e.retry and r.get("attempts", 1) <= s["retries"]:
            delay = s["retry_delay_min"] * 60 * (2 ** (r.get("attempts", 1) - 1))
            _update(cid, status="pending", error=str(e), next_attempt=max(time.time() + delay, e.pause_until))
        else:
            _update(cid, status="failed", error=str(e), approved=False)
        if e.fatal_auth:
            _write("youtube_state.json", {"revoked": True, "at": time.time()})
    except Exception as e:                     # never kill the worker
        log.exception("youtube upload crashed: %s", cid)
        _update(cid, status="failed", error="Unexpected error while uploading. See errors.log.", approved=False)


def _pt_shift(d: datetime) -> timedelta:
    """US Pacific offset from UTC at UTC time `d` (no tz database needed on Windows)."""
    y = d.year
    def nth_sunday(month, n):
        first = datetime(y, month, 1, tzinfo=timezone.utc)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    dst_start = nth_sunday(3, 2).replace(hour=10)      # 2 am PST
    dst_end = nth_sunday(11, 1).replace(hour=9)        # 2 am PDT
    return timedelta(hours=-7 if dst_start <= d < dst_end else -8)


def pt_day(ts: float):
    """The Pacific-time calendar day of a timestamp. YouTube's API quota resets at midnight Pacific, not local midnight."""
    d = datetime.fromtimestamp(ts, timezone.utc)
    return (d + _pt_shift(d)).date()


def next_quota_reset() -> float:
    """Timestamp of the next midnight Pacific time (when the YouTube API quota refills)."""
    now = datetime.now(timezone.utc)
    for k in (0, 1, 2):
        cand_day = pt_day(now.timestamp()) + timedelta(days=k + 1)
        mid = datetime(cand_day.year, cand_day.month, cand_day.day, tzinfo=timezone.utc)
        mid -= _pt_shift(mid + timedelta(hours=8))
        if mid > now:
            return mid.timestamp()
    return now.timestamp() + 3600


def _worker() -> None:
    last_start = 0.0
    while True:
        _wake.wait(timeout=5)
        _wake.clear()
        try:
            if not _tokens():
                continue
            s = get_settings()
            now = time.time()
            if now - last_start < s["min_interval_min"] * 60:
                continue
            if now < float(_read("youtube_state.json", {}).get("cap_until") or 0):
                continue                                   # channel upload cap: wait instead of failing every queued clip
            rec = _records()
            today = pt_day(now)
            done_today = sum(1 for r in rec.values() if r.get("uploaded_at") and pt_day(r["uploaded_at"]) == today)
            if done_today >= s["max_per_day"]:
                continue
            if any(r["status"] == "uploading" for r in rec.values()):
                continue
            due = sorted((r for r in rec.values() if r["status"] == "pending" and r.get("approved")
                          and r["id"] not in _editing and r.get("next_attempt", 0) <= now),
                         key=lambda r: (r.get("req_publish_at") or "9", r.get("generated_at", 0)))
            if due:
                last_start = time.time()
                _upload_one(due[0]["id"])
                _wake.set()
        except Exception:
            log.exception("youtube worker loop error")


def _recover_stuck() -> None:
    """A crash mid-upload leaves 'uploading' records behind - put them back in the queue."""
    with _lock:
        rec = _records()
        changed = False
        for r in rec.values():
            if r["status"] == "uploading":
                r.update(status="pending", error="Interrupted by an app restart.", next_attempt=0)
                changed = True
        if changed:
            _save_records(rec)


# ---------------------------------------------------------------- performance insights
def refresh_video_stats() -> dict:
    """Read view / like / comment counts of uploaded videos (needs only the read-only scope already granted)."""
    with _lock:
        ids = {r["youtube_id"]: cid for cid, r in _records().items() if r.get("youtube_id")}
    if not ids:
        return {"updated": 0}
    access = _access_token()
    got: dict[str, dict] = {}
    keys = list(ids)
    for i in range(0, len(keys), 50):
        try:
            r = requests.get(VIDEOS_URL, params={"part": "statistics", "id": ",".join(keys[i:i + 50])},
                             headers={"Authorization": f"Bearer {access}"}, timeout=30)
        except requests.RequestException as e:
            raise YtError("Couldn't reach YouTube. Check your internet connection.") from e
        if r.status_code != 200:
            raise YtError(f"YouTube refused the statistics request ({r.status_code}).", retry=False)
        for it in r.json().get("items", []):
            st = it.get("statistics", {})
            got[it["id"]] = {"views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                             "comments": int(st.get("commentCount", 0)), "at": time.time()}
    with _lock:
        rec = _records()
        n = 0
        for yid, st in got.items():
            cid = ids.get(yid)
            if cid in rec and rec[cid].get("youtube_id") == yid:
                rec[cid]["stats"] = st
                n += 1
        _save_records(rec)
    return {"updated": n}


def _median(xs: list[float]) -> float:
    xs = sorted(xs)
    if not xs:
        return 0.0
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _published_at(rec: dict) -> datetime | None:
    when = _parse_iso(rec.get("publish_at") or "")
    if when:
        return when
    if rec.get("uploaded_at") and rec.get("privacy") in ("public", "unlisted"):
        return datetime.fromtimestamp(rec["uploaded_at"], timezone.utc)
    return None


def _save_shorts_feedback(records: dict) -> dict:
    """Use channel retention and engagement to nudge choices between comparable edits."""
    groups: dict[str, dict] = {"length": {}, "layout": {}, "moment": {}}
    now = datetime.now(timezone.utc)
    count = 0
    for r in records.values():
        published = _published_at(r)
        a, profile = r.get("analytics") or {}, r.get("editorial") or {}
        duration = float(r.get("duration") or 0)
        engaged = a.get("engaged_views") or 0
        if (not r.get("youtube_id") or not profile or not published or not r.get("adaptive_shorts")
                or (now - published).days < 3 or engaged < 100 or a.get("avg_pct") is None
                or not 9.9 <= duration <= 35.2):
            continue
        retention = min(130, a["avg_pct"])
        engagement = min(12, 100 * (a.get("likes", 0) + a.get("comments", 0) + 2 * a.get("shares", 0)) / engaged)
        curve = a.get("retention") or {}
        opening = min(1.3, curve.get("first_second", 1.0))
        quality = retention + engagement + 10 * (opening - 1)
        for kind, key in (("length", shorts.length_bucket(duration)), ("layout", profile.get("style")),
                          ("moment", profile.get("moment"))):
            if key:
                groups[kind].setdefault(key, []).append(quality)
        count += 1
    feedback = {}
    for kind, groups_by_value in groups.items():
        medians = {k: _median(values) for k, values in groups_by_value.items() if len(values) >= 3}
        if len(medians) >= 2:
            baseline = _median(list(medians.values()))
            feedback[kind] = {k: round(max(-3, min(3, (v - baseline) / 5)), 1) for k, v in medians.items()}
    feedback["samples"] = count
    import clipper

    clipper._atomic_write(BASE_DIR_CACHE / "shorts_feedback.json", json.dumps(feedback))
    return feedback


def insights() -> dict:
    """What worked: median views/day grouped by layout, length, AI score and posting time (from saved stats)."""
    rows = []
    records = _records()
    for cid, r in records.items():
        st = r.get("stats")
        if not (r.get("youtube_id") and st and r.get("is_short")):
            continue
        try:
            m = _clip_meta(r)
        except Exception:
            m = {}
        pub = _published_at(r)
        if not pub or pub > datetime.now(timezone.utc):
            continue                                        # not public yet
        days = max(1.0, (datetime.now(timezone.utc) - pub).total_seconds() / 86400) if pub else 1.0
        profile = r.get("editorial") or {}
        dur = float(r.get("duration") or m.get("duration") or 0)
        vir = profile.get("score", (m.get("virality") or {}).get("score"))
        hour = pub.astimezone().hour if pub else None
        an = r.get("analytics") or {}
        angle = next((c.get("angle") for c in (m.get("title_candidates") or []) if isinstance(c, dict) and c.get("title") == r.get("title")),
                     None) or m.get("hook_type") or "Older engine"
        rows.append({"id": cid, "title": r.get("title", ""), "views": st["views"], "vpd": st["views"] / days,
                     "likes": st["likes"], "style": profile.get("style_label") or m.get("style_label") or "Classic / older engine", "dur": dur,
                     "vir": vir, "hour": hour, "aud": (m.get("virality") or {}).get("aud", 0) or 0,
                     "pct": an.get("avg_pct"), "subs": an.get("subs", 0), "angle": angle,
                     "engaged": an.get("engaged_views"), "shares": an.get("shares"), "seconds": an.get("avg_sec"),
                     "first_second": (an.get("retention") or {}).get("first_second")})

    def bucket_len(d):
        return "under 20 s" if d < 20 else "20-30 s" if d < 30 else "30-45 s" if d < 45 else "45-60 s" if d <= 60 else "over 60 s"

    def bucket_vir(v):
        return "no AI score" if v is None else "AI score 0-39" if v < 40 else "AI score 40-59" if v < 60 else "AI score 60+"

    def bucket_hour(h):
        return "unknown" if h is None else "night (0-6)" if h < 6 else "morning (6-12)" if h < 12 else "afternoon (12-17)" if h < 17 else "evening (17-24)"

    def group(keyf):
        g: dict[str, list[dict]] = {}
        for x in rows:
            g.setdefault(keyf(x), []).append(x)
        out = []
        for k, v in g.items():
            pcts = [x["pct"] for x in v if x["pct"] is not None]
            out.append({"name": k, "n": len(v), "median_vpd": round(_median([x["vpd"] for x in v]), 1),
                        "median_views": int(_median([x["views"] for x in v])),
                        "median_pct": round(_median(pcts), 1) if pcts else None})
        return sorted(out, key=lambda x: -x["median_vpd"])

    dims = {"layout": group(lambda x: x["style"]), "length": group(lambda x: bucket_len(x["dur"])),
            "ai_score": group(lambda x: bucket_vir(x["vir"])), "posting_time": group(lambda x: bucket_hour(x["hour"])),
            "viewers_pick": group(lambda x: "viewers' pick" if x["aud"] >= 0.35 else "not a viewers' pick"),
            "title_style": group(lambda x: x["angle"])}
    tips = []
    labels = {"title_style": "Title style", "layout": "Layout", "length": "Length", "ai_score": "AI score", "posting_time": "Posting time", "viewers_pick": "Comment-picked moments"}
    for k, g in dims.items():
        ok = [x for x in g if x["n"] >= 2 and x["name"] not in ("no AI score", "unknown")]
        if len(ok) >= 2 and ok[-1]["median_vpd"] > 0 and ok[0]["median_vpd"] >= 3 and ok[0]["median_vpd"] >= ok[-1]["median_vpd"] * 1.3:
            tips.append(f"{labels[k]}: “{ok[0]['name']}” gets about {ok[0]['median_vpd'] / max(ok[-1]['median_vpd'], 0.1):.1f}× the daily views of “{ok[-1]['name']}”.")
    top = sorted(rows, key=lambda x: -x["vpd"])[:5]
    have_pct = [x["pct"] for x in rows if x["pct"] is not None]
    watch_time = [x["seconds"] for x in rows if x["seconds"] is not None]
    opening = [100 * x["first_second"] for x in rows if x["first_second"] is not None]
    _save_style_hints(rows)
    return {"count": len(rows), "analytics": bool(have_pct), "median_pct": round(_median(have_pct), 1) if have_pct else None, "total_views": sum(x["views"] for x in rows),
            "engaged_views": sum(x["engaged"] or 0 for x in rows) if any(x["engaged"] is not None for x in rows) else None,
            "shares": sum(x["shares"] or 0 for x in rows) if any(x["shares"] is not None for x in rows) else None,
            "median_seconds": round(_median(watch_time), 1) if watch_time else None,
            "first_second_pct": round(_median(opening), 1) if opening else None,
            "median_views": int(_median([x["views"] for x in rows])), "dims": dims, "tips": tips,
            "top": [{"title": x["title"], "views": x["views"], "vpd": round(x["vpd"], 1), "style": x["style"]} for x in top],
            "enough": len(rows) >= 8}


def _save_style_hints(rows: list[dict]) -> None:
    """Which title styles earned more on THIS channel, for the title generator to lean on. Needs enough evidence:
    3+ videos in a style and a clear gap, otherwise no hint is written (never guess from noise)."""
    try:
        import clipper
        keyed: dict[str, list[dict]] = {}
        rev = {v: k for k, v in clipper._ANGLE_LABELS.items()}
        for x in rows:
            k = rev.get(x["angle"])
            if k:
                keyed.setdefault(k, []).append(x)
        use_pct = sum(1 for x in rows if x["pct"] is not None) >= max(6, int(len(rows) * 0.6))
        score = {k: _median([(x["pct"] if use_pct else x["vpd"]) for x in v if (x["pct"] is not None or not use_pct)] or [0])
                 for k, v in keyed.items() if len(v) >= 3}
        hints = {}
        if len(score) >= 2:
            lo, hi = min(score.values()), max(score.values())
            if hi > 0 and hi >= lo * 1.25 and (hi - lo >= (5 if use_pct else 1)):
                hints = {"best": [k for k, v in score.items() if v >= hi * 0.92], "worst": [k for k, v in score.items() if v <= lo * 1.08 and v < hi * 0.8],
                         "metric": "average % watched" if use_pct else "views per day", "n": sum(len(keyed[k]) for k in score)}
        (BASE_DIR_CACHE / "style_hints.json").write_text(json.dumps(hints), encoding="utf-8")
    except Exception:
        log.exception("style hints failed")


# ---------------------------------------------------------------- views
def _view(r: dict) -> dict:
    v = dict(r)
    v.pop("footage", None)
    review = v.pop("review", None) or {}
    v["review_required"] = _requires_review(r)
    v["review_ready"] = not v["review_required"] or bool(r["id"] not in _editing and review.get("revision")
                                                        and review["revision"] == _revision(r))
    if v["status"] == "pending" and v.get("approved") and v.get("req_publish_at"):
        v["status"] = "scheduled"                  # chosen time is set; the file uploads in the background
        v["queued"] = True
        v["publish_at"] = v["req_publish_at"]
    if v["status"] == "scheduled" and not v.get("queued"):
        d = _parse_iso(v.get("publish_at") or "")
        if d and d <= datetime.now(timezone.utc):
            v["status"] = "uploaded"
    v["video_url"] = f"/output/{v['file']}"
    v["thumb_url"] = f"/output/{v['thumb']}"
    if v["status"] == "scheduled":
        v["publishing"] = "Scheduled"
    elif v["status"] == "uploaded":
        v["publishing"] = (v.get("privacy") or "private").capitalize()
    else:
        v["publishing"] = "—"
    return v


def _stats(views: list[dict]) -> dict:
    out = {"total": len(views)}
    for s in STATUSES:
        out[s] = sum(1 for v in views if v["status"] == s)
    return out


def quota_info(rec=None) -> dict:
    """Uploads used in the current quota day (Pacific), the limit, when it refills, and how many queued clips
    cannot be uploaded before their publish time at this pace (each upload costs 1,600 of the 10,000 daily units)."""
    rec = rec if rec is not None else _records()
    mx = get_settings()["max_per_day"]
    now = time.time()
    today = pt_day(now)
    used = sum(1 for r in rec.values() if r.get("uploaded_at") and pt_day(r["uploaded_at"]) == today)
    reset = next_quota_reset()
    q = sorted((r for r in rec.values() if r["status"] == "pending" and r.get("approved") and not r.get("youtube_id")),
               key=lambda r: (r.get("req_publish_at") or "9", r.get("generated_at", 0)))
    late, late_ids, free, slot_start, nxt = 0, [], max(0, mx - used), now, reset
    for r in q:
        if free <= 0:
            slot_start, nxt, free = nxt, nxt + 86400, mx
        free -= 1
        when = _parse_iso(r["req_publish_at"]) if r.get("req_publish_at") else None
        if when and slot_start > when.timestamp() - 600:
            late += 1
            late_ids.append(r["id"])
    return {"used": used, "max": mx, "resets_at": next_quota_reset(), "queued": len(q), "late": late, "late_ids": late_ids}


def _can_analytics(t: dict) -> bool:
    return SCOPE_ANALYTICS in str(t.get("scope") or "").split()


def refresh_analytics() -> dict:
    """Average % watched, average watch time and subscribers gained per video (YouTube Analytics API).
    This is the real quality signal: views alone don't show whether people stayed."""
    t = _tokens()
    if not _can_analytics(t):
        raise YtError("Allow 'view YouTube Analytics' by reconnecting your channel first.", retry=False)
    with _lock:
        records = _records()
        now = datetime.now(timezone.utc)
        active = {r["youtube_id"]: (cid, r) for cid, r in records.items() if r.get("youtube_id")
                  and (published := _published_at(r)) and published <= now}
        ids = {yid: cid for yid, (cid, _) in active.items()}
    if not ids:
        return {"analytics_updated": 0}
    access = _access_token()
    got: dict[str, dict] = {}
    keys = list(ids)
    start = datetime.fromtimestamp(min((r.get("uploaded_at") or time.time()) for _, r in active.values()) - 86400 * 3,
                                   timezone.utc).strftime("%Y-%m-%d")
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for i in range(0, len(keys), 100):
        try:
            r = requests.get(ANALYTICS_URL, headers={"Authorization": f"Bearer {access}"}, timeout=40, params={
                "ids": "channel==MINE", "startDate": start, "endDate": end, "dimensions": "video",
                "metrics": "views,engagedViews,averageViewDuration,averageViewPercentage,estimatedMinutesWatched,likes,comments,shares,subscribersGained",
                "filters": "video==" + ",".join(keys[i:i + 100]), "maxResults": 200, "sort": "-views"})
        except requests.RequestException as e:
            raise YtError("Couldn't reach YouTube. Check your internet connection.") from e
        if r.status_code == 403 and ("accessNotConfigured" in r.text or "SERVICE_DISABLED" in r.text or "has not been used" in r.text):
            raise YtError("Turn on the 'YouTube Analytics API' for your Google Cloud project (APIs & Services > Library), then try again.", retry=False)
        if r.status_code in (401, 403):
            raise YtError("Google didn't allow reading analytics. Reconnect the channel and allow 'view YouTube Analytics'.", retry=False)
        if r.status_code != 200:
            raise YtError(f"YouTube refused the analytics request ({r.status_code}).", retry=False)
        j = r.json()
        cols = [c["name"] for c in j.get("columnHeaders", [])]
        for row in j.get("rows", []):
            d = dict(zip(cols, row))
            got[d["video"]] = {"views": int(d.get("views", 0)), "engaged_views": int(d.get("engagedViews", 0)),
                               "avg_sec": round(float(d.get("averageViewDuration", 0)), 1),
                               "avg_pct": round(float(d.get("averageViewPercentage", 0)), 1),
                               "minutes": float(d.get("estimatedMinutesWatched", 0)),
                               "likes": int(d.get("likes", 0)), "comments": int(d.get("comments", 0)), "shares": int(d.get("shares", 0)),
                               "subs": int(d.get("subscribersGained", 0)), "at": time.time()}
    curves = _refresh_retention(access, start, end, active, got)
    with _lock:
        rec = _records()
        n = 0
        for yid, a in got.items():
            cid = ids.get(yid)
            if cid in rec and rec[cid].get("youtube_id") == yid:
                prev = rec[cid].get("analytics") or {}
                rec[cid]["analytics"] = {**prev, **a, **({"retention": curves[yid]} if yid in curves else {})}
                n += 1
        _save_records(rec)
        _save_shorts_feedback(rec)
    return {"analytics_updated": n}


def _refresh_retention(access: str, start: str, end: str, active: dict, analytics: dict) -> dict:
    """Fetch a bounded set of per-video curves for first-second retention and replays."""
    eligible = [(yid, r) for yid, (_, r) in active.items() if r.get("is_short") and r.get("duration")
                and analytics.get(yid, {}).get("engaged_views", 0) >= 100]
    eligible.sort(key=lambda pair: ((pair[1].get("analytics") or {}).get("retention") or {}).get("at", 0))
    out = {}
    for yid, r in eligible[:6]:
        old = (r.get("analytics") or {}).get("retention") or {}
        if time.time() - old.get("at", 0) < 2 * 86400:
            continue
        try:
            response = requests.get(ANALYTICS_URL, headers={"Authorization": f"Bearer {access}"}, timeout=15, params={
                "ids": "channel==MINE", "startDate": start, "endDate": end, "dimensions": "elapsedVideoTimeRatio",
                "metrics": "audienceWatchRatio", "filters": f"video=={yid}", "sort": "elapsedVideoTimeRatio",
            })
            if response.status_code != 200:
                break
            rows = response.json().get("rows") or []
            data = {"at": time.time()}
            if rows:
                opening = min(rows, key=lambda row: abs(row[0] * r["duration"] - 1))
                data.update(first_second=opening[1], finish=rows[-1][1], peak=max(row[1] for row in rows))
            out[yid] = data
        except (requests.RequestException, ValueError, TypeError):
            log.warning("Could not fetch the YouTube retention curve for %s", yid)
            break
    return out


def _performance_worker() -> None:
    """Refresh while the app is running without holding up publishing."""
    while True:
        time.sleep(15 * 60)
        try:
            if not _tokens() or time.time() - _read("youtube_performance.json", {}).get("at", 0) < 6 * 3600:
                continue
            if not any(r.get("is_short") and r.get("youtube_id") and _published_at(r) for r in _records().values()):
                continue
            with _stats_lock:
                refresh_video_stats()
                if _can_analytics(_tokens()):
                    refresh_analytics()
                _write("youtube_performance.json", {"at": time.time()})
        except Exception:
            log.warning("Background YouTube performance refresh failed", exc_info=True)


def _can_edit(t: dict) -> bool:
    granted = str(t.get("scope") or "").split()
    return SCOPE_EDIT in granted or "https://www.googleapis.com/auth/youtube" in granted


# ---------------------------------------------------------------- fix videos that are already on the channel
_fix = {"running": False, "total": 0, "done": 0, "ok": 0, "failed": [], "msg": "", "log": []}


def _yt_update_snippet(access: str, yid: str, title: str, desc: str, category: str = "20") -> None:
    """Change title / description / category of a video that is already on YouTube (needs the edit permission).
    The update call replaces the whole snippet, so everything else is read first and sent back unchanged."""
    h = {"Authorization": f"Bearer {access}"}
    r = requests.get(VIDEOS_URL, params={"part": "snippet", "id": yid}, headers=h, timeout=30)
    if r.status_code != 200:
        raise YtError(f"Couldn't read the video ({r.status_code}).", retry=False)
    items = r.json().get("items") or []
    if not items:
        raise YtError("The video isn't on the channel any more.", retry=False)
    sn = items[0]["snippet"]
    new = {"title": title[:100], "description": desc[:4900], "categoryId": category,
           "tags": [w.lstrip("#") for w in re.findall(r"#\w+", desc)][:15]}
    for k in ("defaultLanguage", "defaultAudioLanguage"):
        if sn.get(k):
            new[k] = sn[k]
    r = requests.put(VIDEOS_URL, params={"part": "snippet"}, json={"id": yid, "snippet": new}, headers=h, timeout=30)
    if r.status_code == 403:
        raise YtError("Google didn't allow editing. Reconnect the channel and allow 'manage your YouTube videos'.", retry=False)
    if r.status_code != 200:
        raise YtError(f"YouTube refused the edit ({r.status_code}): {r.text[:120]}", retry=False)


def _regen_record(cid: str) -> None:
    """Fresh AI title/description for a clip, saved to the record (local only)."""
    import clipper
    rec = _records()[cid]
    clip_dir = (_ctx["out"] / Path(rec["file"]).parent).resolve()
    movie_dir = cid.split("/")[0]
    sib = [r for k, r in _records().items() if k != cid and k.startswith(movie_dir + "/")]
    cfg = _ctx["load_cfg"]()
    models = ([cfg["groq_model"]] + clipper.DEFAULT_GROQ_MODELS) if cfg.get("groq_model") else None
    res = clipper.regenerate_clip_metadata(clip_dir, cfg.get("GROQ_API_KEY", ""), models=models,
                                           sibling_titles=[r.get("title", "") for r in sib if r.get("title")],
                                           sibling_openers=[clipper._opener(r["description"]) for r in sib if r.get("description")])
    title, desc = build_metadata(res["metadata"], get_settings())
    _update(cid, title=title, description=desc)


def _fix_worker(ids: list[str], regen: bool) -> None:
    import clipper
    try:
        for cid in ids:
            rec = _records().get(cid)
            if not rec or not rec.get("youtube_id"):
                _fix["done"] += 1
                continue
            try:
                if regen:
                    try:
                        meta = _clip_meta(rec)
                    except Exception:
                        meta = {}
                    if (meta.get("meta_version") or 0) < 3:               # already made with the new generator -> keep
                        _regen_record(cid)
                rec = _records()[cid]
                _yt_update_snippet(_access_token(), rec["youtube_id"], rec["title"], rec["description"])
                _update(cid, synced_at=time.time())
                _fix["ok"] += 1
            except Exception as e:  # noqa: BLE001
                log.warning("fix published %s: %s", cid, e)
                _fix["failed"].append({"id": cid, "error": str(e)[:160]})
                if isinstance(e, YtError) and "allow editing" in str(e):
                    break
            _fix["done"] += 1
            _fix["msg"] = f"{_fix['done']} / {_fix['total']}"
    finally:
        _fix["running"] = False
        _fix["msg"] = f"Done: {_fix['ok']} updated" + (f", {len(_fix['failed'])} failed" if _fix["failed"] else "")


@bp.route("/youtube/fix-published", methods=["POST"])
def fix_published():
    """Rewrite title/description with the new generator and set the Gaming category on videos already on YouTube."""
    if not _tokens():
        return jsonify({"ok": False, "error": "Connect your YouTube channel first."}), 400
    if not _can_edit(_tokens()):
        return jsonify({"ok": False, "need_permission": True,
                        "error": "The app needs one more permission to edit videos already on YouTube. Reconnect your channel and tick it."}), 403
    if _fix["running"]:
        return jsonify({"ok": False, "error": "Already running."}), 409
    body = request.get_json(silent=True) or {}
    ids = [cid for cid, r in sorted(_records().items(), key=lambda kv: kv[1].get("uploaded_at") or 0)
           if r.get("youtube_id") and r["status"] in ("uploaded", "scheduled")]
    _fix.update(running=True, total=len(ids), done=0, ok=0, failed=[], msg=f"0 / {len(ids)}")
    threading.Thread(target=_fix_worker, args=(ids, body.get("regenerate", True) is not False), daemon=True, name="yt-fix").start()
    return jsonify({"ok": True, "total": len(ids)})


@bp.route("/youtube/regen-waiting", methods=["POST"])
def regen_waiting():
    """New AI titles/descriptions for clips that are NOT on YouTube yet (failed / pending). Local only."""
    if _fix["running"]:
        return jsonify({"ok": False, "error": "Already running."}), 409
    ids = [cid for cid, r in _records().items() if r["status"] in ("failed", "pending") and not r.get("youtube_id")]
    _fix.update(running=True, total=len(ids), done=0, ok=0, failed=[], msg=f"0 / {len(ids)}")

    def run():
        try:
            for cid in ids:
                try:
                    try:
                        v = (_clip_meta(_records()[cid]) or {}).get("meta_version") or 0
                    except Exception:
                        v = 0
                    if v < 3:
                        _regen_record(cid)
                    _fix["ok"] += 1
                except Exception as e:  # noqa: BLE001
                    _fix["failed"].append({"id": cid, "error": str(e)[:160]})
                _fix["done"] += 1
        finally:
            _fix["running"] = False
            _fix["msg"] = f"Done: {_fix['ok']} of {len(ids)}"
    threading.Thread(target=run, daemon=True, name="yt-regen").start()
    return jsonify({"ok": True, "total": len(ids)})


@bp.route("/youtube/fix-status")
def fix_status():
    return jsonify({"ok": True, **{k: _fix[k] for k in ("running", "total", "done", "ok", "failed", "msg")}})


def status_payload() -> dict:
    cid, secret = _client()
    t = _tokens()
    state = _read("youtube_state.json", {})
    return {
        "configured": bool(cid and secret),
        "connected": bool(t.get("refresh_token") or t.get("access_token")),
        "revoked": bool(state.get("revoked")) and not t,
        "channel": t.get("channel") if t else None,
        "redirect_uri": _redirect_uri(),
        "settings": get_settings(),
        "quota": quota_info(),
        "can_edit": _can_edit(t),
        "can_analytics": _can_analytics(t),
        "paused_until": (lambda c: c if c > time.time() else 0)(float(state.get("cap_until") or 0)),
    }


# ---------------------------------------------------------------- routes
@bp.route("/publish")
def page():
    import_existing()
    return render_template("publish.html", cfg=_ctx["load_cfg"]())


@bp.route("/youtube/status")
def status():
    return jsonify(status_payload())


@bp.route("/youtube/credentials", methods=["POST"])
def credentials():
    d = request.get_json(silent=True) or {}
    cid, secret = str(d.get("client_id", "")).strip(), str(d.get("client_secret", "")).strip()
    if not cid or not secret:
        return jsonify({"ok": False, "error": "Both the Client ID and Client Secret are required."}), 400
    if not cid.endswith(".apps.googleusercontent.com"):
        return jsonify({"ok": False, "error": "That doesn't look like a Google OAuth Client ID (it should end in .apps.googleusercontent.com)."}), 400
    _ctx["save_cfg"]({"YOUTUBE_CLIENT_ID": cid, "YOUTUBE_CLIENT_SECRET": secret})
    return jsonify({"ok": True})


@bp.route("/youtube/connect")
def connect():
    cid, secret = _client()
    if not (cid and secret):
        return redirect("/publish?yt=nocreds")
    now = time.time()
    for k in [k for k, v in _states.items() if now - v > 600]:
        _states.pop(k, None)
    state = secrets.token_urlsafe(24)
    _states[state] = now
    q = urlencode({"client_id": cid, "redirect_uri": _redirect_uri(), "response_type": "code", "scope": " ".join(SCOPES),
                   "access_type": "offline", "prompt": "consent", "state": state})
    return redirect(f"{AUTH_URL}?{q}")


@bp.route("/youtube/callback")
def callback():
    if request.args.get("error"):
        return redirect("/publish?yt=denied")
    state = request.args.get("state", "")
    if _states.pop(state, None) is None or not request.args.get("code"):
        return redirect("/publish?yt=badstate")
    cid, secret = _client()
    try:
        r = requests.post(TOKEN_URL, data={"code": request.args["code"], "client_id": cid, "client_secret": secret,
                                           "redirect_uri": _redirect_uri(), "grant_type": "authorization_code"}, timeout=30)
        if r.status_code != 200:
            log.warning("youtube token exchange failed: %s", r.json().get("error") if r.headers.get("content-type", "").startswith("application/json") else r.status_code)
            return redirect("/publish?yt=exchange")
        j = r.json()
        if "https://www.googleapis.com/auth/youtube.upload" not in j.get("scope", ""):
            return redirect("/publish?yt=scope")
        tok = {"access_token": j["access_token"], "refresh_token": j.get("refresh_token") or _tokens().get("refresh_token"),
               "expires_at": time.time() + int(j.get("expires_in", 3600)), "scope": j.get("scope", "")}
        tok["channel"] = _fetch_channel(tok["access_token"])
    except YtError as e:
        return redirect("/publish?yt=nochannel")
    except Exception:
        log.exception("youtube oauth callback failed")
        return redirect("/publish?yt=exchange")
    with _lock:
        _write("youtube_tokens.json", tok, private=True)
        _write("youtube_state.json", {})
    _wake.set()
    return redirect("/publish?yt=connected")


@bp.route("/youtube/disconnect", methods=["POST"])
def disconnect():
    t = _tokens()
    tok = t.get("refresh_token") or t.get("access_token")
    if tok:
        try:
            requests.post(REVOKE_URL, data={"token": tok}, timeout=15)
        except requests.RequestException:
            pass
    _clear_tokens()
    _write("youtube_state.json", {})
    return jsonify({"ok": True})


@bp.route("/youtube/settings", methods=["POST"])
def settings_save():
    s = _clean_settings(request.get_json(silent=True) or {})
    old = get_settings()
    _write("youtube_settings.json", s)
    _wake.set()
    updated = None
    if any(old.get(k) != s.get(k) for k in ("credit_enabled", "credit_name", "credit_handle", "credit_url")):
        try:                                          # waiting clips pick up the new credit right away
            updated = refresh_texts()["updated"]
        except Exception:
            log.exception("could not re-apply credit to waiting clips")
    return jsonify({"ok": True, "settings": s, "updated": updated})


@bp.route("/youtube/insights")
def insights_route():
    return jsonify({"ok": True, **insights()})


@bp.route("/youtube/stats/refresh", methods=["POST"])
def stats_refresh():
    if not _stats_lock.acquire(blocking=False):
        return jsonify(ok=False, error="A YouTube statistics refresh is already running."), 409
    try:
        try:
            res = refresh_video_stats()
        except YtError as e:
            return jsonify({"ok": False, "error": str(e)}), 502
        except Exception:
            log.exception("stats refresh failed")
            return jsonify({"ok": False, "error": "Could not read statistics from YouTube."}), 500
        if _can_analytics(_tokens()):
            try:
                res.update(refresh_analytics())
            except YtError as e:
                res["analytics_error"] = str(e)
            except Exception:
                log.exception("analytics refresh failed")
                res["analytics_error"] = "Could not read analytics from YouTube."
        else:
            res["analytics_error"] = "Reconnect with YouTube Analytics permission to read retention and engaged views."
    finally:
        _stats_lock.release()
    return jsonify({"ok": True, **res, **insights()})


@bp.route("/youtube/uploads")
def uploads():
    views = [_view(r) for r in _records().values()]
    stats = _stats(views)
    st, day = request.args.get("status", ""), request.args.get("date", "")
    if st in STATUSES:
        views = [v for v in views if v["status"] == st]
    if day:
        views = [v for v in views if datetime.fromtimestamp(v.get("generated_at", 0)).strftime("%Y-%m-%d") == day]
    views.sort(key=lambda v: v.get("generated_at", 0), reverse=True)
    return jsonify({"ok": True, "stats": stats, "items": views, "quota": quota_info()})


def _delete_clip_files(rec: dict):
    """Delete the clip's folder from output/ (video, thumbnail, metadata). True, or a message on failure.
    Only ever touches output/<movie>/clip_NN; the movie folder goes too once no clips are left in it."""
    import shutil
    out = _ctx["out"].resolve()
    clip_dir = (out / Path(rec["file"]).parent).resolve()
    if clip_dir.parent.parent != out or not clip_dir.name.startswith("clip_"):
        return "Refusing to delete: the clip path looks wrong."
    try:
        if clip_dir.exists():
            shutil.rmtree(clip_dir)
        movie_dir = clip_dir.parent
        if movie_dir.exists() and not any(p.name.startswith("clip_") for p in movie_dir.iterdir()):
            shutil.rmtree(movie_dir)
    except PermissionError:
        return "Windows says the file is in use (a preview or another program may have it open). Close it and try again."
    except OSError as e:
        log.warning("clip delete failed: %s", e)
        return "Couldn't delete the clip files. See errors.log."
    return True


KEEP_DAYS = 7


def storage_report(keep_days: int = KEEP_DAYS) -> dict:
    """What can be freed safely: clip videos of Shorts that are already on YouTube (older than `keep_days`),
    and old downloaded source videos. Thumbnails and details stay."""
    out = _ctx["out"].resolve()
    cutoff = time.time() - keep_days * 86400
    clips, total = [], 0
    for cid, r in _records().items():
        if not r.get("youtube_id") or r.get("files_removed") or (r.get("uploaded_at") or time.time()) > cutoff:
            continue
        d = (out / Path(r["file"]).parent).resolve()
        if d.parent.parent != out or not d.name.startswith("clip_") or not d.exists():
            continue
        files = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm")]
        sz = sum(p.stat().st_size for p in files)
        if sz:
            clips.append({"id": cid, "bytes": sz})
            total += sz
    up = _ctx["base"] / "uploads"
    srcs = sorted((p for p in up.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)[1:] if up.exists() else []
    src_bytes = sum(p.stat().st_size for p in srcs)
    return {"keep_days": keep_days, "clips": len(clips), "clip_bytes": total, "sources": len(srcs), "source_bytes": src_bytes,
            "_clips": clips, "_sources": [str(p) for p in srcs]}


@bp.route("/youtube/storage")
def storage_route():
    r = storage_report()
    return jsonify({"ok": True, **{k: v for k, v in r.items() if not k.startswith("_")}})


@bp.route("/youtube/storage/free", methods=["POST"])
def storage_free():
    body = request.get_json(silent=True) or {}
    r = storage_report()
    freed, n = 0, 0
    out = _ctx["out"].resolve()
    if body.get("clips", True):
        with _lock:
            rec = _records()
            for c in r["_clips"]:
                x = rec.get(c["id"])
                if not x:
                    continue
                d = (out / Path(x["file"]).parent).resolve()
                for p in list(d.iterdir()):
                    if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm"):
                        try:
                            freed += p.stat().st_size
                            p.unlink()
                        except OSError:
                            pass
                x["files_removed"] = True
                n += 1
            _save_records(rec)
    if body.get("sources"):
        for sp in r["_sources"]:
            try:
                freed += os.path.getsize(sp)
                os.unlink(sp)
            except OSError:
                pass
    return jsonify({"ok": True, "freed": freed, "clips": n})


def _check_when(v):
    """(iso, error) for an optional user-picked publish time."""
    if not v:
        return None, None
    d = _parse_iso(str(v))
    if not d:
        return None, "That date/time isn't valid."
    now = datetime.now(timezone.utc)
    if d < now + timedelta(minutes=10):
        return None, "Pick a time at least 10 minutes from now."
    if d > now + timedelta(days=700):
        return None, "YouTube can't schedule that far ahead."
    return d.strftime("%Y-%m-%dT%H:%M:%S.000Z"), None


@bp.route("/youtube/schedule", methods=["POST"])
def schedule_bulk():
    """Schedule many waiting clips at once: [{id, publish_at}, ...]."""
    if not _tokens():
        return jsonify({"ok": False, "error": "Connect your YouTube channel first."}), 400
    items = (request.get_json(silent=True) or {}).get("items") or []
    done = 0
    errors = []
    with _lock:
        rec = _records()
        for it in items[:200]:
            r = rec.get(str(it.get("id")))
            when, err = _check_when(it.get("publish_at"))
            if not r or err or not when or r["status"] not in ("pending", "failed") or r.get("youtube_id"):
                continue
            problem = _review_problem(r, rec)
            if problem:
                errors.append({"id": r["id"], "error": problem})
                continue
            r.update(status="pending", approved=True, error=None, next_attempt=0, attempts=0, authorized=True,
                     req_publish_at=when, publish_at=when, updated_at=time.time())
            done += 1
        moved = []
        for _ in range(6):
            step = _autofit(rec)
            if not step:
                break
            moved += step
        _save_records(rec)
    _wake.set()
    return jsonify({"ok": True, "scheduled": done, "skipped": len(items) - done, "blocked": errors,
                    "moved": len(moved), "quota": quota_info()})


def _slot_pattern(rec: dict) -> list[tuple[int, int]]:
    """The daily publish times (UTC hour, minute) this channel already uses: the most common ones."""
    from collections import Counter
    tod = Counter()
    for r in rec.values():
        d = _parse_iso(r.get("req_publish_at") or r.get("publish_at") or "")
        if d:
            tod[(d.hour, d.minute)] += 1
    return sorted(t for t, _ in tod.most_common(max(1, get_settings()["max_per_day"]))) or [(3, 30), (7, 0), (10, 0), (13, 0), (15, 30), (17, 30)]


def _taken_times(rec: dict, exclude: str = "") -> set:
    out = set()
    for k, r in rec.items():
        d = _parse_iso(r.get("req_publish_at") or r.get("publish_at") or "")
        if d and k != exclude:
            out.add(d.replace(second=0, microsecond=0))
    return out


def _free_slot_after(rec: dict, after: datetime, exclude: str = "") -> datetime:
    """First unused slot of the usual daily pattern that is later than `after`."""
    taken, pat = _taken_times(rec, exclude), _slot_pattern(rec)
    day = after.replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(400):
        for h, m in pat:
            cand = day.replace(hour=h, minute=m)
            if cand > after and cand not in taken:
                return cand
        day += timedelta(days=1)
    return after + timedelta(days=1)


def _autofit(rec: dict) -> list[dict]:
    """Move queued clips that can't be uploaded before their set time to free slots after the last scheduled one.
    Caller holds the lock and saves. Returns what moved."""
    late = list(quota_info(rec)["late_ids"])
    moved = []
    for cid in sorted(late, key=lambda c: rec[c].get("req_publish_at") or ""):
        taken = _taken_times(rec, cid)
        last = max(taken) if taken else datetime.now(timezone.utc)
        when = _free_slot_after(rec, last, exclude=cid).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rec[cid].update(req_publish_at=when, publish_at=when, updated_at=time.time())
        moved.append({"id": cid, "publish_at": when})
    return moved


@bp.route("/youtube/fix-late", methods=["POST"])
@bp.route("/youtube/autofit", methods=["POST"])
def fix_late():
    """Re-plan the queue so every clip can be uploaded before its publish time."""
    with _lock:
        rec = _records()
        moved = []
        for _ in range(6):                  # a moved clip can push others; repeat until the plan fits
            step = _autofit(rec)
            if not step:
                break
            moved += step
        if moved:
            _save_records(rec)
        qi = quota_info(rec)
    _wake.set()
    return jsonify({"ok": True, "moved": len(moved), "items": moved, "quota": qi})


@bp.route("/youtube/refresh-text", methods=["POST"])
def refresh_text_route():
    r = refresh_texts()
    return jsonify({"ok": True, **r})


@bp.route("/youtube/uploads/<path:cid>/metadata", methods=["GET", "POST"])
def upload_metadata(cid: str):
    rec = _records().get(cid)
    if not rec:
        return jsonify({"ok": False, "error": "That clip isn't in the list any more."}), 404
    try:
        meta = _clip_meta(rec)
    except Exception:
        meta = {}
    if request.method == "GET":
        tags = meta.get("fb_hashtags") or " ".join(re.findall(r"#\w+", rec.get("description") or "")[:5])
        return jsonify({
            "ok": True,
            "id": cid,
            "title": rec.get("title") or meta.get("chapter_title") or "",
            "description": rec.get("description") or meta.get("fb_caption") or "",
            "caption": meta.get("fb_caption") or "",
            "hashtags": tags,
            "title_candidates": meta.get("title_candidates") or [],
            "recommended_title": meta.get("recommended_title") or "",
            "description_options": meta.get("description_options") or [],
            "hook_type": meta.get("hook_type") or "",
            "title_reason": meta.get("title_reason") or "",
            "detected_game": meta.get("detected_game") or _detect_game_for_clip({**meta, "movie_name": rec.get("movie", "")})["name"],
            "status": rec.get("status"),
            "youtube_id": rec.get("youtube_id"),
            "verified_tags": bool(meta.get("adaptive_shorts")),
        })

    if rec.get("status") == "uploading":
        return jsonify({"ok": False, "error": "Wait for the active upload to finish before editing."}), 409
    body = request.get_json(silent=True) or {}
    new_title = _clean_title(str(body.get("title") or rec.get("title") or ""))
    new_desc = re.sub(r"[<>]", "", str(body.get("description") if body.get("description") is not None else rec.get("description") or "")).strip()[:4900]
    raw_tags = str(body.get("hashtags") if body.get("hashtags") is not None else meta.get("fb_hashtags") or "")
    import clipper
    gi = _detect_game_for_clip({**meta, "movie_name": rec.get("movie", "")})
    clean_tags = (clipper._shorts_tags(gi, (meta.get("virality") or {}).get("events") or [])
                  if meta.get("adaptive_shorts") else clipper._clean_hashtags(raw_tags, gi, {}) if raw_tags.strip() else "")
    if clean_tags:
        # Ensure description carries the edited 3-5 hashtags if user edited the hashtag field
        lines = [ln for ln in new_desc.splitlines() if not (ln.strip().startswith("#") and all(w.startswith("#") for w in ln.split()))]
        if meta.get("adaptive_shorts"):
            lines = [re.sub(r"#\w+", "", ln).strip() for ln in lines]
        new_desc = ("\n".join(lines).strip() + "\n\n" + clean_tags).strip()[:4900]

    updated_rec = _update(cid, title=new_title, description=new_desc)
    if meta:
        meta["chapter_title"] = new_title
        meta["recommended_title"] = new_title
        if clean_tags:
            meta["fb_hashtags"] = clean_tags
        if body.get("caption"):
            meta["fb_caption"] = str(body["caption"]).strip()
        try:
            (_ctx["out"] / Path(rec["file"]).parent / "metadata.json").write_text(
                json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass
    return jsonify({"ok": True, "title": new_title, "description": new_desc, "hashtags": clean_tags,
                    "item": _view(updated_rec) if updated_rec else None})


@bp.route("/youtube/uploads/<path:cid>/review", methods=["GET", "POST"])
def review_short(cid: str):
    rec = _records().get(cid)
    if not rec or not _requires_review(rec) or rec.get("youtube_id") or rec["status"] not in ("pending", "failed") or cid in _editing:
        return jsonify(ok=False, error="This Short is unavailable for review."), 409
    revision = _revision(rec)
    if not revision:
        return jsonify(ok=False, error="The current video is missing. Re-create the Short before review."), 409
    try:
        meta = _clip_meta(rec)
    except (OSError, ValueError):
        return jsonify(ok=False, error="The clip metadata is missing or unreadable."), 409
    if request.method == "GET":
        return jsonify(ok=True, revision=revision, title=rec["title"], description=rec["description"],
                       credit=_source_credit(meta), score=meta.get("virality") or {},
                       video_url=f"/output/{rec['file']}?v={revision}")
    body = request.get_json(silent=True) or {}
    basis = body.get("basis")
    reference = " ".join(str(body.get("reference") or "").split())[:400]
    if (body.get("reviewed") is not True or basis not in ("owned", "permission", "license")
            or (basis != "owned" and not reference)):
        return jsonify(ok=False, error="Confirm review and record your permission or license reference."), 400
    if body.get("revision") != revision:
        return jsonify(ok=False, error="The clip changed. Reopen review to see its current version."), 409
    try:
        footage = _footage(rec, meta, inspect=True)
    except (OSError, ValueError):
        return jsonify(ok=False, error="Could not read the video for review."), 409
    with _lock:
        all_records = _records()
        current = all_records.get(cid)
        if (not current or current.get("youtube_id") or current["status"] not in ("pending", "failed") or cid in _editing
                or revision != _revision(current)):
            return jsonify(ok=False, error="The clip changed. Reopen review to see its current version."), 409
        candidate = dict(current, footage=footage)
        problem = _duplicate(candidate, all_records)
        if problem:
            return jsonify(ok=False, error=problem), 409
        settings = get_settings()
        automatic = bool(settings["auto_upload"] and settings["approval"] == "auto")
        current.update(footage=footage, review={"revision": revision, "basis": basis, "reference": reference, "at": time.time()},
                       status="pending", approved=automatic or current.get("approved", False), error=None, updated_at=time.time())
        if automatic:
            current.update(next_attempt=0, attempts=0)
        _save_records(all_records)
    _wake.set()
    return jsonify(ok=True, queued=bool(current["approved"]))


@bp.route("/youtube/uploads/<path:cid>/regenerate-metadata", methods=["POST"])
def regenerate_metadata_route(cid: str):
    rec = _records().get(cid)
    if not rec:
        return jsonify({"ok": False, "error": "That clip isn't in the list any more."}), 404
    if rec.get("status") == "uploading":
        return jsonify({"ok": False, "error": "Wait for the active upload to finish first."}), 409
    clip_dir = (_ctx["out"] / Path(rec["file"]).parent).resolve()
    if not clip_dir.exists():
        return jsonify({"ok": False, "error": "Clip folder was not found on disk."}), 404
    import clipper
    movie_dir = cid.split("/")[0]
    sibling_titles = [
        r.get("title", "") for k, r in _records().items()
        if k != cid and k.startswith(movie_dir + "/") and r.get("title")
    ]
    sibling_openers = []
    for k, r in _records().items():
        if k != cid and k.startswith(movie_dir + "/") and r.get("description"):
            sibling_openers.append(clipper._opener(r["description"]))
    cfg = _ctx["load_cfg"]()
    models = ([cfg["groq_model"]] + clipper.DEFAULT_GROQ_MODELS) if cfg.get("groq_model") else None
    try:
        res = clipper.regenerate_clip_metadata(clip_dir, cfg.get("GROQ_API_KEY", ""), models=models, sibling_titles=sibling_titles,
                                               sibling_openers=sibling_openers)
    except Exception as e:
        log.exception("regenerate metadata failed for %s", cid)
        return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 500
    meta = res["metadata"]
    title, desc = build_metadata(meta, get_settings())
    updated_rec = _update(cid, title=title, description=desc)
    return jsonify({
        "ok": True,
        "title": title,
        "description": desc,
        "hashtags": meta.get("fb_hashtags") or "",
        "title_candidates": meta.get("title_candidates") or [],
        "recommended_title": meta.get("recommended_title") or "",
        "description_options": meta.get("description_options") or [],
        "hook_type": meta.get("hook_type") or "",
        "title_reason": meta.get("title_reason") or "",
        "detected_game": meta.get("detected_game") or "",
        "warnings": res.get("warnings") or [],
        "item": _view(updated_rec) if updated_rec else None,
    })


@bp.route("/youtube/uploads/<path:cid>/<action>", methods=["POST"])
def upload_action(cid: str, action: str):
    rec = _records().get(cid)
    if not rec:
        return jsonify({"ok": False, "error": "That clip isn't in the list any more."}), 404
    body = request.get_json(silent=True) or {}
    if action == "delete":
        if rec["status"] == "uploading":
            return jsonify({"ok": False, "error": "It's uploading right now - wait for it to finish."}), 409
        with _lock:
            r = _records()
            rec = r.get(cid)
            if not rec or rec["status"] == "uploading" or cid in _editing:
                return jsonify(ok=False, error="This clip is unavailable for deletion."), 409
            if rec.get("youtube_id") and _requires_review(rec):
                history = _read("youtube_footage_history.json", {})
                footage = rec.get("footage")
                if not footage:
                    try:
                        footage = _footage(rec, _clip_meta(rec))
                    except (OSError, ValueError):
                        footage = {}
                history[rec["youtube_id"]] = dict(id=cid, youtube_id=rec["youtube_id"], title=rec["title"],
                                                  footage=footage, archived=True)
                _write("youtube_footage_history.json", history)
            removed = _delete_clip_files(rec)
            if removed is not True:
                return jsonify({"ok": False, "error": removed}), 500
            r.pop(cid, None)
            _save_records(r)
        return jsonify({"ok": True})
    if action in ("publish", "retry"):
        if rec["status"] in ("uploaded", "scheduled", "uploading") and rec.get("youtube_id"):
            return jsonify({"ok": False, "error": "This clip is already on YouTube."}), 409
        if not _tokens():
            return jsonify({"ok": False, "error": "Connect your YouTube channel first."}), 400
        privacy = body.get("privacy") if body.get("privacy") in PRIVACY else None
        when, err = _check_when(body.get("publish_at"))
        if err:
            return jsonify({"ok": False, "error": err}), 400
        with _lock:
            records = _records()
            current = records.get(cid)
            if not current or current.get("youtube_id") or current["status"] not in ("pending", "failed"):
                return jsonify(ok=False, error="This clip is already publishing or unavailable."), 409
            problem = _review_problem(current, records)
            if problem:
                return jsonify(ok=False, error=problem), 409
            current.update(status="pending", approved=True, error=None, next_attempt=0, attempts=0,
                           privacy=privacy, authorized=bool(privacy or when), req_publish_at=when, updated_at=time.time())
            _save_records(records)
        _wake.set()
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Unknown action."}), 400
