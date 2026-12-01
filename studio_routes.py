"""Routes for the Gaming Shorts studio: source analysis, real preview renders, studio settings,
background music, and per-clip regeneration."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

import clipper
import gaming

bp = Blueprint("studio", __name__)
_ctx: dict = {}
_preview_lock = threading.Lock()
_regen_lock = threading.Lock()
_regen_jobs: dict[str, dict] = {}
MUSIC_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".flac"}


def init(get_source, is_busy, load_cfg, save_cfg_keys, output_dir: Path) -> None:
    _ctx.update(get_source=get_source, is_busy=is_busy, load_cfg=load_cfg, save=save_cfg_keys, out=output_dir)
    (output_dir / "_preview").mkdir(parents=True, exist_ok=True)


def _settings() -> dict:
    return gaming.clean_settings(_ctx["load_cfg"]().get("studio") or {})


def _source() -> tuple[str | None, dict]:
    path, meta = _ctx["get_source"]()
    if not path or not os.path.exists(path):
        return None, meta or {}
    return path, meta or {}


# ---------------------------------------------------------------- settings + music
@bp.route("/studio/settings", methods=["GET"])
def get_settings():
    m = gaming.music_file()
    return jsonify({
        "ok": True, "settings": _settings(),
        "styles": [{"id": k, "label": v, "needs_facecam": k in gaming.FACECAM_STYLES} for k, v in gaming.STYLE_LABELS.items()],
        "presets": {k: {kk: vv for kk, vv in v.items()} for k, v in gaming.CAPTION_PRESETS.items()},
        "fonts": list(gaming.CAPTION_FONTS),
        "music": {"present": bool(m), "name": m.name if m else None, "size": m.stat().st_size if m else 0},
    })


@bp.route("/studio/settings", methods=["POST"])
def save_settings():
    s = gaming.clean_settings(request.get_json(silent=True) or {}, _settings())
    _ctx["save"]({"studio": s})
    return jsonify({"ok": True, "settings": s})


@bp.route("/studio/music", methods=["POST"])
def upload_music():
    f = request.files.get("music")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "Choose an audio file."}), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in MUSIC_EXTS:
        return jsonify({"ok": False, "error": "Use an MP3, M4A, AAC, WAV, OGG or FLAC file."}), 400
    for old in gaming.MUSIC_DIR.glob("bg.*"):
        try:
            old.unlink()
        except OSError:
            pass
    dest = gaming.MUSIC_DIR / f"bg{ext}"
    f.save(str(dest))
    if dest.stat().st_size > 40 * 1024 * 1024:
        dest.unlink()
        return jsonify({"ok": False, "error": "That audio file is over 40 MB."}), 400
    r = gaming._run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                     "-of", "csv=p=0", str(dest)])
    if not r.stdout.strip():
        dest.unlink()
        return jsonify({"ok": False, "error": "That file has no audio track."}), 400
    return jsonify({"ok": True, "name": f.filename[:80]})


@bp.route("/studio/music", methods=["DELETE"])
def delete_music():
    for old in gaming.MUSIC_DIR.glob("bg.*"):
        try:
            old.unlink()
        except OSError:
            pass
    return jsonify({"ok": True})


# ---------------------------------------------------------------- source
@bp.route("/source/info")
def source_info():
    path, meta = _source()
    if not path:
        return jsonify({"ok": False, "error": "No video loaded yet. Paste a YouTube link first."}), 404
    try:
        a = gaming.analyze_source(path)
    except Exception as e:
        clipper.logger.exception("source analysis failed")
        return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 500
    v = int(os.stat(path).st_mtime)
    return jsonify({"ok": True, "title": meta.get("title") or Path(path).stem, "filename": Path(path).name,
                    "duration": a["duration"], "width": a["width"], "height": a["height"], "fps": round(a["fps"], 2),
                    "facecam": a.get("facecam"), "recommended_style": a.get("recommended_style"),
                    "video_url": f"/source/video?v={v}", "frame_url": f"/source/frame?v={v}",
                    "size": os.path.getsize(path)})


@bp.route("/source/video")
def source_video():
    path, _ = _source()
    if not path:
        return jsonify({"ok": False, "error": "No video loaded."}), 404
    return send_file(path, mimetype="video/mp4", conditional=True)


@bp.route("/source/frame")
def source_frame():
    path, _ = _source()
    if not path:
        return jsonify({"ok": False, "error": "No video loaded."}), 404
    a = gaming.analyze_source(path)
    try:
        t = float(request.args.get("t", a["duration"] * 0.3))
    except ValueError:
        t = a["duration"] * 0.3
    t = max(0.0, min(a["duration"] - 0.5, t))
    out = _ctx["out"] / "_preview" / f"frame_{hashlib.md5(f'{path}|{t:.1f}'.encode()).hexdigest()[:12]}.jpg"
    if not out.exists():
        r = gaming._run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
                         "-vf", "scale=960:-2", "-q:v", "4", str(out)])
        if r.returncode != 0 or not out.exists():
            return jsonify({"ok": False, "error": "Couldn't read a frame from the video."}), 500
    return send_file(str(out), mimetype="image/jpeg", max_age=3600)


@bp.route("/source/preview", methods=["POST"])
def source_preview():
    """Render a real 5-second, half-size sample with the chosen layout and caption style."""
    path, _ = _source()
    if not path:
        return jsonify({"ok": False, "error": "Paste a YouTube link first."}), 400
    if _ctx["is_busy"]():
        return jsonify({"ok": False, "error": "Clips are being created right now - previews are paused until it finishes."}), 409
    body = request.get_json(silent=True) or {}
    s = gaming.clean_settings(body.get("settings") or {}, _settings())
    cfg = _ctx["load_cfg"]()
    s["_watermark"] = (str(body.get("watermark") or cfg.get("watermark_text") or cfg.get("page_name") or "")).strip()[:40] \
        if s.get("watermark", True) else ""
    a = gaming.analyze_source(path)
    try:
        t = float(body.get("t", a["duration"] * 0.3))
    except (TypeError, ValueError):
        t = a["duration"] * 0.3
    key = hashlib.md5(json.dumps([path, round(t, 1), s], sort_keys=True).encode()).hexdigest()[:16]
    out = _ctx["out"] / "_preview" / f"p_{key}.mp4"
    if not _preview_lock.acquire(timeout=1):
        return jsonify({"ok": False, "error": "Another preview is rendering - try again in a moment."}), 429
    try:
        info = {"style": gaming.resolve_style(s.get("style", "auto"), a.get("facecam"))}
        if not out.exists():
            info = gaming.render_preview(path, t, s, a, str(out))
        _cleanup_previews()
    except Exception as e:
        clipper.logger.exception("preview render failed")
        return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 500
    finally:
        _preview_lock.release()
    return jsonify({"ok": True, "url": f"/output/_preview/{out.name}", "style": info["style"],
                    "style_label": gaming.STYLE_LABELS[info["style"]]})


def _cleanup_previews(keep: int = 24) -> None:
    files = sorted((_ctx["out"] / "_preview").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files[keep:]:
        try:
            p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- regenerate one clip
_ID = re.compile(r"^[\w\-. ]+/clip_\d{2,3}$")


def _clip_dir(cid: str) -> Path | None:
    if not _ID.match(cid or ""):
        return None
    d = (_ctx["out"] / cid).resolve()
    try:
        d.relative_to(_ctx["out"].resolve())
    except ValueError:
        return None
    return d if (d / "metadata.json").exists() else None


@bp.route("/clips/regenerate", methods=["POST"])
def regenerate():
    body = request.get_json(silent=True) or {}
    cid = str(body.get("id") or "")
    d = _clip_dir(cid)
    if not d:
        return jsonify({"ok": False, "error": "That clip wasn't found."}), 404
    style = body.get("style")
    cut = None
    if body.get("start") is not None and body.get("duration") is not None:
        try:
            cut = (float(body["start"]), float(body["duration"]))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Start and length must be numbers."}), 400
        if not (0 <= cut[0] < 86400 and 5 <= cut[1] <= 300):
            return jsonify({"ok": False, "error": "Clip length must be between 5 and 300 seconds."}), 400
    if style not in gaming.STYLES and not (cut and not style):
        return jsonify({"ok": False, "error": "Pick a layout."}), 400
    if _ctx["is_busy"]():
        return jsonify({"ok": False, "error": "Clips are being created right now - try again when it finishes."}), 409
    job = _regen_jobs.get(cid)
    if job and job["state"] in ("queued", "running"):
        return jsonify({"ok": False, "error": "This clip is already being re-made."}), 409
    import youtube_pub
    if not youtube_pub.begin_clip_edit(cid):
        return jsonify(ok=False, error="This clip is being edited or uploaded. Wait for it to finish."), 409
    on_yt = bool((youtube_pub._records().get(cid) or {}).get("youtube_id"))
    _regen_jobs[cid] = {"state": "queued", "style": style, "at": time.time()}

    def work():
        with _regen_lock:                                   # one re-render at a time (CPU heavy)
            _regen_jobs[cid]["state"] = "running"
            meta = None
            try:
                meta = clipper.regenerate_clip(d, style or "", None, *(cut or (None, None)))
                _regen_jobs[cid].update(state="done", style=meta["style"], style_label=meta["style_label"],
                                        duration=meta["duration"], start_time=meta.get("start_time"), v=int(time.time()))
            except Exception as e:
                clipper.logger.exception("regenerate failed for %s", cid)
                msg = str(e) if isinstance(e, clipper.UserError) else clipper.friendly_error(e)
                _regen_jobs[cid].update(state="error", error=msg)
            finally:
                youtube_pub.finish_clip_edit(cid, meta, bool(cut))
    threading.Thread(target=work, daemon=True).start()
    return jsonify({"ok": True, "state": "queued",
                    "note": "This clip is already on YouTube; the new version is only saved on this computer." if on_yt else ""})


def _clip_source(cid: str):
    d = _clip_dir(cid)
    if not d:
        return None, None, None
    try:
        m = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
    except Exception:
        return None, None, None
    p = m.get("source_path")
    return d, m, (p if p and os.path.exists(p) else None)


@bp.route("/clips/timeline")
def clip_timeline():
    """Excitement-per-second of the clip's source video + the clip's current cut, for the trim editor."""
    d, m, p = _clip_source(request.args.get("id", ""))
    if not d:
        return jsonify({"ok": False, "error": "That clip wasn't found."}), 404
    if not p:
        return jsonify({"ok": False, "error": "The original video is no longer on this computer."}), 410
    try:
        total = clipper.get_duration(p)
        scores = gaming.score_timeline(p, total)
    except Exception as e:
        clipper.logger.exception("timeline failed")
        return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 500
    return jsonify({"ok": True, "duration": total, "scores": scores,
                    "start": float(m.get("source_start", 0)), "length": float(m.get("source_duration", m.get("duration", 30))),
                    "virality": m.get("virality")})


@bp.route("/clips/source")
def clip_source_video():
    from flask import send_file
    d, m, p = _clip_source(request.args.get("id", ""))
    if not p:
        return jsonify({"ok": False}), 404
    return send_file(p, conditional=True, mimetype="video/mp4")


@bp.route("/clips/regenerate/status")
def regenerate_status():
    cid = request.args.get("id", "")
    return jsonify({"ok": True, **(_regen_jobs.get(cid) or {"state": "none"})})


@bp.route("/clips/info")
def clip_info():
    """Current metadata for a set of clips (after regeneration the results page refreshes from here)."""
    ids = [i for i in request.args.get("ids", "").split(",") if i][:200]
    out = {}
    for cid in ids:
        d = _clip_dir(cid)
        if not d:
            continue
        try:
            m = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        out[cid] = {"style": m.get("style"), "style_label": m.get("style_label"), "duration": m.get("duration"),
                    "can_regenerate": bool(m.get("source_path") and os.path.exists(m["source_path"])),
                    "facecam": m.get("facecam")}
    return jsonify({"ok": True, "clips": out})
