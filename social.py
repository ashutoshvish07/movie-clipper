"""Facebook Graph API video upload.

Posts a video to a Page using the resumable upload API isn't required for
short clips — the simple `videos` endpoint with multipart form data works
fine for files under ~1 GB.

If `scheduled_publish_time` (unix seconds, at least 10 minutes in the future)
is supplied, Facebook saves it as a scheduled post; otherwise it goes live
immediately.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger("social")

GRAPH = "https://graph-video.facebook.com/v19.0"
GRAPH_HTTP = "https://graph.facebook.com/v19.0"

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
_cfg_lock = threading.Lock()


# ----------------------------------------------------------------------------
# Config IO (preserves all other keys + formatting)
# ----------------------------------------------------------------------------
def _read_cfg() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_cfg(cfg: dict) -> None:
    with _cfg_lock:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------
# Token inspection + exchange
# ----------------------------------------------------------------------------
def debug_token(token: str, app_id: str, app_secret: str) -> dict:
    """Inspect a token using Graph's debug_token endpoint.

    Returns the `data` payload (with keys like `is_valid`, `type`,
    `expires_at`, `data_access_expires_at`, `scopes`, `error`) — or {} on
    network failure.
    """
    if not all([token, app_id, app_secret]):
        return {}
    try:
        r = requests.get(
            "https://graph.facebook.com/v19.0/debug_token",
            params={
                "input_token": token,
                "access_token": f"{app_id}|{app_secret}",
            },
            timeout=15,
        )
        return (r.json() or {}).get("data") or {}
    except Exception as e:
        logger.error("debug_token failed: %s", e)
        return {}


def get_long_lived_token(short_token: str) -> Optional[str]:
    """Exchange a short-lived USER token for a long-lived (~60-day) USER token.

    Reads FB_APP_ID / FB_APP_SECRET from config.json.
    Returns the new access_token string, or None on failure.
    """
    cfg = _read_cfg()
    app_id = (cfg.get("FB_APP_ID") or "").strip()
    app_secret = (cfg.get("FB_APP_SECRET") or "").strip()
    if not (short_token and app_id and app_secret):
        logger.error("get_long_lived_token: missing token/app_id/app_secret")
        return None

    url = "https://graph.facebook.com/v25.0/oauth/access_token"
    params = {
        "grant_type": "fb_exchange_token",
        "client_id": app_id,
        "client_secret": app_secret,
        "fb_exchange_token": short_token,
    }
    try:
        r = requests.get(url, params=params, timeout=15)
        j = r.json() or {}
        if "access_token" in j:
            return j["access_token"]
        logger.error("get_long_lived_token error response: %s", j)
        return None
    except Exception as e:
        logger.error("get_long_lived_token exception: %s", e)
        return None


def get_page_access_token(user_token: str, page_id: str) -> Optional[str]:
    """Given a long-lived USER token, fetch the matching PAGE token.

    Page tokens derived from a long-lived user token DO NOT EXPIRE.
    """
    if not user_token or not page_id:
        return None
    try:
        r = requests.get(
            f"https://graph.facebook.com/v19.0/{page_id}",
            params={"fields": "access_token,name", "access_token": user_token},
            timeout=15,
        )
        j = r.json() or {}
        if "access_token" in j:
            return j["access_token"]
        logger.error("get_page_access_token error: %s", j)
        return None
    except Exception as e:
        logger.error("get_page_access_token exception: %s", e)
        return None


# ----------------------------------------------------------------------------
# Auto-refresh orchestrator — run at startup
# ----------------------------------------------------------------------------
def auto_refresh_token(verbose: bool = True) -> dict:
    """Ensure FB_ACCESS_TOKEN is long-lived (and a Page token if FB_PAGE_ID set).

    Behaviour:
      - No token / no app creds → noop with explanation.
      - Token already a PAGE token with no expiry → noop.
      - Token expired → can't refresh (need a fresh short-lived token from the
        Graph API Explorer); reports the issue clearly.
      - USER token, short-lived OR <30d left → exchange for long-lived USER.
      - If FB_PAGE_ID set → derive PAGE token (never expires).
      - Saves the new token back to config.json on success.

    Returns dict with `ok`, `action`, `type`, `expires_at`, `message`.
    """
    def _say(msg: str) -> None:
        if verbose:
            print(f"[fb] {msg}")

    cfg = _read_cfg()
    token = (cfg.get("FB_ACCESS_TOKEN") or "").strip()
    app_id = (cfg.get("FB_APP_ID") or "").strip()
    app_secret = (cfg.get("FB_APP_SECRET") or "").strip()
    page_id = (cfg.get("FB_PAGE_ID") or "").strip()

    if not token:
        return {"ok": False, "action": "noop", "message": "No FB_ACCESS_TOKEN in config"}
    if not (app_id and app_secret):
        _say("FB_APP_ID / FB_APP_SECRET not set — skipping token refresh")
        return {"ok": False, "action": "noop",
                "message": "FB_APP_ID / FB_APP_SECRET not set in config"}

    # 1) Inspect current token
    info = debug_token(token, app_id, app_secret)
    if not info:
        return {"ok": False, "action": "debug_failed",
                "message": "Couldn't inspect token (check FB_APP_ID/FB_APP_SECRET)"}

    is_valid = bool(info.get("is_valid"))
    expires_at = int(info.get("expires_at") or 0)  # 0 = never
    token_type = (info.get("type") or "").upper()  # USER | PAGE | SYSTEM_USER

    now = int(time.time())
    days_left = ((expires_at - now) / 86400) if expires_at else None
    pretty_expiry = "never" if expires_at == 0 else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires_at))

    if not is_valid:
        err_msg = ""
        try:
            err_msg = (info.get("error") or {}).get("message", "")
        except Exception:
            pass
        _say(f"Token is expired/invalid ({err_msg or 'no detail'}) — cannot refresh")
        _say("→ Generate a fresh short-lived token in Graph API Explorer, paste it into config, then restart.")
        return {"ok": False, "action": "expired", "type": token_type,
                "expires_at": expires_at, "message": err_msg or "token invalid"}

    # Required scopes for video upload / scheduled posts.
    # `publish_video` is deprecated — modern Pages API uses `pages_manage_posts`.
    REQUIRED_SCOPES = {"pages_manage_posts", "pages_read_engagement"}
    have_scopes = set(info.get("scopes") or [])
    missing_scopes = REQUIRED_SCOPES - have_scopes
    if missing_scopes:
        _say(f"⚠ token is MISSING required scopes: {sorted(missing_scopes)}")
        _say("  → Posts/uploads will fail until you regenerate a token with these scopes.")

    # 2) Already a non-expiring PAGE token? done.
    if token_type == "PAGE" and expires_at == 0:
        _say(f"PAGE token already non-expiring (scopes: {len(have_scopes)})")
        return {"ok": True, "action": "noop", "type": "PAGE",
                "expires_at": 0, "scopes": sorted(have_scopes), "missing_scopes": sorted(missing_scopes),
                "message": "Page token already non-expiring"}

    # 2b) PAGE token that IS expiring — we can't re-exchange a Page token.
    if token_type == "PAGE" and expires_at:
        _say(f"⚠ PAGE token EXPIRES {pretty_expiry}  ({(days_left or 0):.1f} days left)")
        _say("  → Page tokens derived from a SHORT-lived user token inherit that expiry.")
        _say("  → To make it permanent: paste a fresh USER token in config.json, restart.")
        return {"ok": True, "action": "noop", "type": "PAGE",
                "expires_at": expires_at, "expires_human": pretty_expiry,
                "scopes": sorted(have_scopes), "missing_scopes": sorted(missing_scopes),
                "message": f"Page token expires {pretty_expiry} — replace USER token to get non-expiring"}

    new_token = token
    new_type = token_type

    # 3) USER token: if short-lived or close to expiry, exchange for long-lived
    if token_type == "USER" and (days_left is None or days_left < 30):
        _say(f"Exchanging short-lived USER token (expires {pretty_expiry}) for long-lived…")
        ll = get_long_lived_token(token)
        if not ll:
            return {"ok": False, "action": "exchange_failed", "type": token_type,
                    "expires_at": expires_at, "message": "fb_exchange_token returned no token"}
        new_token = ll
        new_type = "USER"
        info2 = debug_token(new_token, app_id, app_secret)
        expires_at = int((info2 or {}).get("expires_at") or 0)
        pretty_expiry = "never" if expires_at == 0 else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires_at))
        _say(f"Long-lived USER token acquired (expires {pretty_expiry})")

    # 4) If FB_PAGE_ID present, upgrade to PAGE token (no expiry)
    if page_id:
        page_token = get_page_access_token(new_token, page_id)
        if page_token:
            new_token = page_token
            new_type = "PAGE"
            info3 = debug_token(new_token, app_id, app_secret)
            expires_at = int((info3 or {}).get("expires_at") or 0)
            pretty_expiry = "never" if expires_at == 0 else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires_at))
            _say(f"Derived non-expiring PAGE token for page {page_id}")
        else:
            _say(f"Could not derive PAGE token (check that FB_PAGE_ID {page_id} is correct + you admin it)")

    # 5) Save back if changed
    if new_token != cfg.get("FB_ACCESS_TOKEN"):
        cfg["FB_ACCESS_TOKEN"] = new_token
        _write_cfg(cfg)
        _say(f"Saved new {new_type} token to config.json  (expires: {pretty_expiry})")

    return {
        "ok": True,
        "action": "refreshed",
        "type": new_type,
        "expires_at": expires_at,
        "expires_human": pretty_expiry,
        "message": "Token refreshed",
    }


def build_fb_description(clip: dict) -> str:
    """Compose the visible FB caption: caption + next-part tease + hashtags."""
    parts: list[str] = []
    cap = (clip.get("caption") or "").strip()
    if cap:
        parts.append(cap)
    nxt = (clip.get("next_part_text") or "").strip()
    if nxt:
        parts.append(nxt)
    tags = (clip.get("hashtags") or "").strip()
    if tags:
        parts.append(tags)
    return "\n\n".join(parts)


def upload_video(
    page_id: str,
    access_token: str,
    video_path: str,
    caption: str,
    thumbnail_path: Optional[str] = None,
    scheduled_publish_time: Optional[int] = None,
) -> dict:
    """Upload one video to a Facebook Page.

    Returns the Graph API response dict (contains `id` on success).
    Raises RuntimeError on failure.
    """
    if not page_id or not access_token:
        raise RuntimeError("Missing FB_PAGE_ID or FB_ACCESS_TOKEN in config.json")
    if not os.path.exists(video_path):
        raise FileNotFoundError(video_path)

    url = f"{GRAPH}/{page_id}/videos"
    data = {
        "access_token": access_token,
        "description": caption or "",
    }
    if scheduled_publish_time:
        data["published"] = "false"
        data["scheduled_publish_time"] = str(int(scheduled_publish_time))

    files = {"source": open(video_path, "rb")}
    thumb_handle = None
    try:
        if thumbnail_path and os.path.exists(thumbnail_path):
            thumb_handle = open(thumbnail_path, "rb")
            files["thumb"] = thumb_handle

        resp = requests.post(url, data=data, files=files, timeout=600)
        try:
            payload = resp.json()
        except Exception:
            payload = {"raw": resp.text}
        if resp.status_code >= 400 or "error" in payload:
            logger.error("FB upload failed (%s): %s", resp.status_code, payload)
            err = payload.get("error", {})
            raise RuntimeError(err.get("message") or f"HTTP {resp.status_code}")
        return payload
    finally:
        for h in files.values():
            try:
                h.close()
            except Exception:
                pass
        if thumb_handle:
            try:
                thumb_handle.close()
            except Exception:
                pass


def schedule_times(count: int, start_offset_days: int = 1, hour: int = 18) -> list[int]:
    """Return unix timestamps — one per day, starting `start_offset_days` ahead."""
    now = datetime.now(timezone.utc)
    base = (now + timedelta(days=start_offset_days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    return [int((base + timedelta(days=i)).timestamp()) for i in range(count)]


# ----------------------------------------------------------------------------
# YouTube — Data API v3, installed-app OAuth
# ----------------------------------------------------------------------------
def upload_youtube(
    video_path: str,
    title: str,
    description: str,
    tags: Optional[list[str]] = None,
    privacy: str = "unlisted",
    category_id: str = "24",  # Entertainment
    thumbnail_path: Optional[str] = None,
) -> dict:
    """Upload a video to the authenticated YouTube channel.

    Requires `youtube_client_secret.json` (OAuth Desktop client) in the project
    root. First call opens a browser; the resulting token is cached in
    `youtube_token.json`.
    """
    try:
        from googleapiclient.discovery import build  # type: ignore
        from googleapiclient.http import MediaFileUpload  # type: ignore
        from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
        from google.auth.transport.requests import Request  # type: ignore
        from google.oauth2.credentials import Credentials  # type: ignore
    except Exception as e:
        raise RuntimeError(
            "Install google-api-python-client + google-auth-oauthlib "
            f"to enable YouTube uploads ({e})"
        )

    if not os.path.exists(video_path):
        raise FileNotFoundError(video_path)

    SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
    base = Path(__file__).resolve().parent
    token_path = base / "youtube_token.json"
    secret_path = base / "youtube_client_secret.json"

    creds = None
    if token_path.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        except Exception:
            creds = None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secret_path.exists():
                raise RuntimeError(
                    "Place youtube_client_secret.json (OAuth desktop client) in "
                    "the project root, then re-run."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {
        "snippet": {
            "title": (title or "Untitled")[:100],
            "description": (description or "")[:4900],
            "tags": (tags or [])[:30],
            "categoryId": category_id,
        },
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_path, chunksize=8 * 1024 * 1024, resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    video_id = resp.get("id")

    if thumbnail_path and os.path.exists(thumbnail_path) and video_id:
        try:
            youtube.thumbnails().set(videoId=video_id, media_body=thumbnail_path).execute()
        except Exception as e:
            logger.error("youtube thumbnail set failed: %s", e)

    return {"id": video_id, "url": f"https://youtu.be/{video_id}" if video_id else None}


# ----------------------------------------------------------------------------
# Multi-platform router
# ----------------------------------------------------------------------------
def upload_to_platforms(
    clip: dict,
    cfg: dict,
    output_root: str,
    scheduled_time: Optional[int] = None,
) -> dict:
    """Honor config.platforms.* — upload to each platform whose enabled=true."""
    results: dict = {}
    platforms = cfg.get("platforms") or {}
    out_root = Path(output_root)
    final = out_root / clip["final_rel"]
    thumb = out_root / clip["thumbnail_rel"]
    caption = build_fb_description(clip)
    title = clip.get("chapter_title", "Clip")

    # Facebook
    fb_cfg = platforms.get("facebook") or {}
    if fb_cfg.get("enabled"):
        page_id = cfg.get("FB_PAGE_ID")
        token = cfg.get("FB_ACCESS_TOKEN")
        if page_id and token:
            try:
                resp = upload_video(
                    page_id=page_id, access_token=token,
                    video_path=str(final), caption=caption,
                    thumbnail_path=str(thumb) if thumb.exists() else None,
                    scheduled_publish_time=scheduled_time,
                )
                results["facebook"] = {"ok": True, "post_id": resp.get("id")}
            except Exception as e:
                results["facebook"] = {"ok": False, "error": str(e)}
        else:
            results["facebook"] = {"ok": False, "error": "missing credentials"}

    # YouTube
    yt_cfg = platforms.get("youtube") or {}
    if yt_cfg.get("enabled"):
        try:
            resp = upload_youtube(
                video_path=str(final),
                title=title,
                description=caption,
                tags=[clip.get("page_name", "")] if clip.get("page_name") else None,
                thumbnail_path=str(thumb) if thumb.exists() else None,
            )
            results["youtube"] = {"ok": True, "video_id": resp.get("id"), "url": resp.get("url")}
        except Exception as e:
            results["youtube"] = {"ok": False, "error": str(e)}

    return results


def upload_clip_record(
    clip: dict,
    page_id: str,
    access_token: str,
    output_root: str,
    scheduled_time: Optional[int] = None,
) -> dict:
    """Upload a clip dict (from process_movie results). Returns status dict."""
    out_root = Path(output_root)
    final = out_root / clip["final_rel"]
    thumb = out_root / clip["thumbnail_rel"]
    try:
        resp = upload_video(
            page_id=page_id,
            access_token=access_token,
            video_path=str(final),
            caption=build_fb_description(clip),
            thumbnail_path=str(thumb) if thumb.exists() else None,
            scheduled_publish_time=scheduled_time,
        )
        return {"ok": True, "post_id": resp.get("id"), "scheduled_for": scheduled_time}
    except Exception as e:
        return {"ok": False, "error": str(e)}
