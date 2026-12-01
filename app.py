"""Movie → social clips — Flask app (7-stage pipeline)."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# ----------------------------------------------------------------------------
# Auto-install deps on first run
# ----------------------------------------------------------------------------
def _ensure_deps() -> None:
    try:
        import flask  # noqa
        import faster_whisper  # noqa
        import groq  # noqa
        import scenedetect  # noqa
        import cv2  # noqa
        import PIL  # noqa
        import tqdm  # noqa
        import requests  # noqa
        import psutil  # noqa
        return
    except ImportError:
        pass
    print("[setup] Installing dependencies...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")])


_ensure_deps()

import logging  # noqa: E402

from flask import (  # noqa: E402
    Flask, Response, jsonify, render_template, request, send_from_directory,
)
from werkzeug.utils import secure_filename  # noqa: E402

import secure  # noqa: E402
import clipper  # noqa: E402
import gaming  # noqa: E402
import studio_routes  # noqa: E402
import youtube_pub  # noqa: E402

# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "output"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024 * 1024  # 50 GB
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True


@app.before_request
def _local_only_guard():
    """This app controls a YouTube channel and local files, so only the user's own pages may talk to it:
    - the Host header must be this machine (stops DNS-rebinding),
    - requests started by another website are refused (stops cross-site form posts / image GETs),
    - the Google sign-in return (/youtube/callback) is the one legitimate cross-site navigation."""
    if not secure.host_ok(request.host):
        return jsonify({"ok": False, "error": "Blocked: this app only answers on localhost."}), 403
    if request.path == "/youtube/callback":
        return None
    # A page the user is simply navigating to (e.g. the redirect back from Google after sign-in) is harmless:
    # another site can't read it. Everything else started by another site (fetch, images, form posts) is refused.
    top_nav = (request.method == "GET" and request.headers.get("Sec-Fetch-Mode") == "navigate"
               and request.headers.get("Sec-Fetch-Dest") == "document")
    if request.headers.get("Sec-Fetch-Site", "same-origin") == "cross-site" and not top_nav:
        return jsonify({"ok": False, "error": "Blocked: cross-site request."}), 403
    origin = request.headers.get("Origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        from urllib.parse import urlparse
        if not secure.host_ok(urlparse(origin).netloc):
            return jsonify({"ok": False, "error": "Blocked: request from another site."}), 403
    return None


@app.after_request
def _no_cache(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


_state_lock = threading.Lock()
_cfg_write_lock = threading.Lock()
_state = {
    "uploaded_path": None,
    "processing": False,
    "done": False,
    "error": None,
    "results": None,
    "progress": {"step": "idle", "percent": 0, "message": ""},
    "source_title": None,
}


CREDIT_FILE = BASE_DIR / "source_credit.json"


def _credit_store() -> dict:
    try:
        return json.loads(CREDIT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_credit(vid: str, credit: dict) -> None:
    """Remember who made the original video (by YouTube id) so descriptions can credit them."""
    if not vid or not credit:
        return
    try:
        d = _credit_store()
        d[vid] = credit
        CREDIT_FILE.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _credit_from_info(info: dict) -> dict:
    import re as _r
    uid = str(info.get("uploader_id") or "")
    handle = uid if uid.startswith("@") else ""
    if not handle:
        m = _r.search(r"/(@[\w.\-]+)", str(info.get("uploader_url") or info.get("channel_url") or ""))
        handle = m.group(1) if m else ""
    return {"name": str(info.get("channel") or info.get("uploader") or "")[:100], "handle": handle[:61],
            "channel_url": str(info.get("channel_url") or info.get("uploader_url") or "")[:300],
            "video_url": str(info.get("webpage_url") or "")[:300], "title": str(info.get("title") or "")[:200],
            "video_id": str(info.get("id") or "")[:11], "game": _clean_text(info.get("game"), 60)}


def _credit_for_path(path) -> dict:
    import re as _r
    m = _r.search(r"\[([\w-]{11})\]", Path(path).name) if path else None
    return _credit_store().get(m.group(1), {}) if m else {}


def _restore_source() -> None:
    """After a restart, keep using the last downloaded video (so previews/regeneration still work)."""
    try:
        vids = [p for p in UPLOAD_DIR.iterdir() if p.is_file() and p.suffix.lower() in clipper.VIDEO_EXTS]
    except OSError:
        return
    if vids:
        p = max(vids, key=lambda x: x.stat().st_mtime)
        _state["uploaded_path"] = str(p)
        import re as _re
        _state["source_title"] = _re.sub(r"\s*\[[\w-]{6,}\]$", "", p.stem)
        _state["source_credit"] = _credit_for_path(p)


_restore_source()
_subscribers: "set[queue.Queue]" = set()


def _push_progress(payload: dict) -> None:
    with _state_lock:
        _state["progress"] = payload
        subs = list(_subscribers)
    for q in subs:                      # every open tab gets every event
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass


def _load_config() -> dict:
    try:
        with open(BASE_DIR / "config.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_PLACEHOLDERS = {"", "your_key_here", "xxx", "todo"}


def _has_value(v) -> bool:
    if v is None:
        return False
    s = str(v).strip()
    return bool(s) and s.lower() not in _PLACEHOLDERS


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    with _state_lock:
        if not _state["processing"]:    # reloading the page mid-run must not reset a live job
            _state["done"] = False
            _state["error"] = None
            _state["results"] = None
            _state["progress"] = {"step": "idle", "percent": 0, "message": ""}
    cfg = _load_config()
    warn = []
    if not _has_value(cfg.get("GROQ_API_KEY")):
        warn.append("GROQ_API_KEY missing — captions will fall back.")
    return render_template("index.html", warnings=warn, cfg=cfg)


PUBLIC_CFG_KEYS = ("page_name", "watermark_text", "clip_duration_minutes")


def _clean_text(v, limit: int = 40) -> str:
    """Single line, no control characters, trimmed, length-limited."""
    v = "".join(ch for ch in str(v or "") if ch.isprintable())
    return " ".join(v.split())[:limit]


def _save_cfg_keys(updates: dict) -> None:
    """Merge keys into config.json atomically (used for the YouTube client credentials)."""
    with _cfg_write_lock:
        cfg = _load_config()
        cfg.update(updates)
        tmp = BASE_DIR / "config.json.tmp"
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        secure.lock_file(tmp)
        os.replace(tmp, BASE_DIR / "config.json")


youtube_pub.init(BASE_DIR, OUTPUT_DIR, _load_config, _save_cfg_keys)
studio_routes.init(lambda: (_state["uploaded_path"], {"title": _state.get("source_title")}),
                   lambda: bool(_state["processing"]), _load_config, _save_cfg_keys, OUTPUT_DIR)
app.register_blueprint(studio_routes.bp)
app.register_blueprint(youtube_pub.bp)


@app.route("/config", methods=["GET"])
def get_config():
    cfg = _load_config()
    out = {k: cfg.get(k) for k in PUBLIC_CFG_KEYS}      # never expose API keys / tokens
    out["groq_configured"] = _has_value(cfg.get("GROQ_API_KEY"))
    return jsonify(out)


@app.route("/config", methods=["POST"])
def save_config():
    """Save branding (page name + watermark) to config.json."""
    data = request.get_json(silent=True) or {}
    name = _clean_text(data.get("page_name"))
    if not name:
        return jsonify({"ok": False, "error": "Brand name can't be empty."}), 400
    wm = _clean_text(data.get("watermark_text")) or name
    with _cfg_write_lock:
        cfg = _load_config()
        cfg["page_name"] = name
        cfg["watermark_text"] = wm
        tmp = BASE_DIR / "config.json.tmp"
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        secure.lock_file(tmp)
        os.replace(tmp, BASE_DIR / "config.json")
    return jsonify({"ok": True, "page_name": name, "watermark_text": wm})


def _sanitize_overrides(raw: dict) -> dict:
    """Whitelist + range-check what the browser may override for one run."""
    out: dict = {}

    def num(key, lo, hi, cast=float):
        try:
            if raw.get(key) is not None:
                out[key] = cast(min(hi, max(lo, cast(raw[key]))))
        except (TypeError, ValueError):
            pass

    num("clip_duration_seconds", 5, 300)
    num("clip_duration_minutes", 0.5, 60)
    num("max_clips", 1, 100, int)
    if raw.get("whisper_model") in ("auto", "tiny", "base", "small", "medium", "large-v3"):
        out["whisper_model"] = raw["whisper_model"]
    if raw.get("aspect") in ("9:16", "16:9"):
        out["aspect"] = raw["aspect"]
    if raw.get("reel_fit") in ("blur", "crop"):
        out["reel_fit"] = raw["reel_fit"]
    if isinstance(raw.get("adaptive_shorts"), bool):
        out["adaptive_shorts"] = raw["adaptive_shorts"]
    if isinstance(raw.get("studio"), dict):
        out["studio"] = gaming.clean_settings(raw["studio"])
    for k, limit in (("movie_name", 80), ("page_name", 40), ("watermark_text", 40),
                     ("verified_game", 60), ("verified_creator", 100)):
        v = _clean_text(raw.get(k), limit)
        if v:
            out[k] = v
    return out


@app.errorhandler(Exception)
def _any_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        if e.code == 413:
            return jsonify({"ok": False, "error": "That file is too large for the upload limit."}), 413
        if request.path.startswith(("/upload", "/youtube", "/process", "/config", "/detect")):
            return jsonify({"ok": False, "error": f"{e.name}: {e.description}"}), e.code or 500
        return e
    clipper.logger.exception("unhandled error on %s %s", request.method, request.path)
    return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 500


@app.route("/upload", methods=["POST"])
def upload():
    f = request.files.get("movie")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "No file provided"}), 400
    with _state_lock:
        if _state["processing"]:
            return jsonify({"ok": False, "error": "A job is running — wait for it to finish."}), 409
    safe = secure_filename(Path(f.filename).name) or "movie.mp4"
    if Path(safe).suffix.lower() not in clipper.VIDEO_EXTS:
        return jsonify({"ok": False, "error": "Unsupported file type."}), 400
    for old in UPLOAD_DIR.iterdir():
        try:
            old.unlink()
        except OSError:
            pass
    dest = UPLOAD_DIR / safe
    f.save(str(dest))

    try:
        duration = clipper.get_duration(str(dest))
    except Exception as e:
        try:
            dest.unlink()
        except OSError:
            pass
        clipper.logger.error("rejected upload %s: %s", safe, e)
        return jsonify({"ok": False, "error": clipper.friendly_error(e)}), 400

    with _state_lock:
        _state["uploaded_path"] = str(dest)
        _state["source_title"] = Path(safe).stem
        _state["source_credit"] = {}
        _state["done"] = False
        _state["error"] = None
        _state["results"] = None

    return jsonify({
        "ok": True,
        "filename": safe,
        "size": dest.stat().st_size,
        "duration": duration,
    })


def _ensure_ytdlp():
    try:
        import yt_dlp  # noqa
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "yt-dlp"])
    import yt_dlp
    return yt_dlp


@app.route("/youtube", methods=["POST"])
def youtube():
    """Download a YouTube video (<=720p mp4) into uploads/ and make it the active source."""
    import re
    from urllib.parse import urlparse
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not re.fullmatch(
            r"(www\.|m\.|music\.)?(youtube\.com|youtu\.be)", host):
        return jsonify({"ok": False, "error": "Please paste a valid YouTube link."}), 400
    with _state_lock:
        if _state["processing"]:
            return jsonify({"ok": False, "error": "Already processing"}), 409
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/live/|/embed/)([\w-]{11})", url)
    vid = m.group(1) if m else None
    if vid:
        for p in UPLOAD_DIR.iterdir():
            if p.is_file() and f"[{vid}]" in p.name and p.suffix.lower() in clipper.VIDEO_EXTS and p.stat().st_size > 0:
                try:
                    duration = clipper.get_duration(str(p))
                except Exception:
                    continue
                title = re.sub(r"\s*\[[\w-]{6,}\]$", "", p.stem)
                try:
                    import audience
                    audience.prefetch(vid)
                except Exception:
                    pass
                with _state_lock:
                    _state["uploaded_path"] = str(p)
                    _state["source_title"] = title
                    _state["source_credit"] = _credit_for_path(p)
                    _state["done"] = False
                    _state["error"] = None
                    _state["results"] = None
                return jsonify({"ok": True, "filename": p.name, "size": p.stat().st_size, "duration": duration,
                                "title": title, "cached": True})
    try:
        yt_dlp = _ensure_ytdlp()
        for old in UPLOAD_DIR.iterdir():
            try:
                old.unlink()
            except OSError:
                pass
        opts = {
            "format": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]/b",
            "merge_output_format": "mp4",
            "outtmpl": str(UPLOAD_DIR / "%(title).80B [%(id)s].%(ext)s"),
            "noplaylist": True,
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 3,
            "concurrent_fragment_downloads": 4,
            "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
            "quiet": True,
            "no_warnings": True,
            "windowsfilenames": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        cands = [p for p in UPLOAD_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"]
        if not cands:
            cands = [p for p in UPLOAD_DIR.iterdir() if p.is_file()]
        if not cands:
            raise RuntimeError("Download finished but no file was produced.")
        dest = max(cands, key=lambda p: p.stat().st_size)
    except Exception as e:
        clipper.logger.exception("youtube download failed: %s", url)
        return jsonify({"ok": False, "error": clipper.friendly_error(e), "detail": str(e)[:300]}), 500

    _save_credit(str(info.get("id") or vid or ""), _credit_from_info(info))
    try:
        import audience
        audience.prefetch(str(info.get("id") or vid or ""))          # comments/replay data, in the background
    except Exception:
        pass
    try:
        duration = clipper.get_duration(str(dest))
    except Exception:
        duration = 0.0
    with _state_lock:
        _state["uploaded_path"] = str(dest)
        _state["source_title"] = info.get("title") or dest.stem
        _state["source_credit"] = _credit_from_info(info)
        _state["done"] = False
        _state["error"] = None
        _state["results"] = None
    return jsonify({"ok": True, "filename": dest.name, "size": dest.stat().st_size,
                    "duration": duration, "title": info.get("title", "")})


@app.route("/source/credit")
def source_credit():
    with _state_lock:
        c = dict(_state.get("source_credit") or {})
    return jsonify({"ok": True, "credit": c})


@app.route("/detect-movie-name", methods=["POST"])
def detect_movie_name():
    data = request.get_json(silent=True) or {}
    filename = data.get("filename") or ""
    if not filename:
        with _state_lock:
            up = _state.get("uploaded_path")
        if up:
            filename = Path(up).name
    cleaned = clipper.clean_movie_name(filename) if filename else "Movie"
    return jsonify({"ok": True, "movie_name": cleaned, "filename": filename})


@app.route("/process", methods=["POST"])
def process():
    overrides = _sanitize_overrides(request.get_json(silent=True) or {})

    with _state_lock:
        if _state["processing"]:
            return jsonify({"ok": False, "error": "Already processing"}), 409
        path = _state["uploaded_path"]
        if not path or not os.path.exists(path):
            return jsonify({"ok": False, "error": "Please upload a movie or paste a YouTube link first."}), 400
        _state["processing"] = True
        _state["done"] = False
        _state["error"] = None
        _state["results"] = None
        if _state.get("source_credit"):
            overrides = dict(overrides, source_credit=_state["source_credit"])
        _state["overrides"] = overrides

    problem = None
    if not clipper.check_ffmpeg():
        problem = "FFmpeg isn't installed (or isn't on PATH). Install FFmpeg, then restart the app."
    else:
        try:
            if shutil.disk_usage(BASE_DIR).free < 2 * 1024 ** 3:
                problem = "Less than 2 GB of disk space is free. Free some space (old runs are in the output/ folder) and retry."
        except OSError:
            pass
    if problem:
        with _state_lock:
            _state["processing"] = False
            _state["error"] = problem
        return jsonify({"ok": False, "error": problem}), 500

    with _state_lock:
        _state["job_id"] = my_id = int(time.time() * 1000)

    def _cb(payload: dict) -> None:
        if my_id in _cancelled:                    # the user cancelled: stop at the next progress report
            raise clipper.UserError("Cancelled.")
        if _state.get("job_id") == my_id:
            _push_progress(payload)

    def _worker(movie_path: str) -> None:
        try:
            results = clipper.process_movie(movie_path, progress_cb=_cb, overrides=overrides)
            if my_id in _cancelled:
                return
            with _state_lock:
                _state["results"] = results
                _state["done"] = True
            print("\n" + "=" * 60)
            try:
                queued = youtube_pub.register_results(results)
                if queued:
                    clipper.logger.info("youtube: %d clip(s) added to the publish queue", queued)
            except Exception:
                clipper.logger.exception("could not add clips to the YouTube queue")
            print(f"Pipeline complete — {results['movie_name']}")
            print(f"  Clips:    {results['total_clips']}")
            print(f"  Runtime:  {results['total_duration'] / 60:.1f} min")
            print(f"  Output:   {results['output_root']}")
            print("=" * 60 + "\n")
        except Exception as e:
            if my_id in _cancelled:
                clipper.logger.info("job %s cancelled", my_id)
                return
            clipper.logger.exception("pipeline failed for %s", movie_path)
            msg = clipper.friendly_error(e)
            with _state_lock:
                _state["error"] = msg
            _push_progress({"step": "error", "percent": 0, "message": msg,
                            "detail": f"{e.__class__.__name__}: {str(e)[:300]}"})
        finally:
            if my_id in _cancelled:
                return
            with _state_lock:
                _state["processing"] = False
                failed = _state["error"] is not None
            if not failed:
                _push_progress({"step": "complete", "percent": 100, "message": "done"})

    threading.Thread(target=_worker, args=(path,), daemon=True).start()
    return jsonify({"ok": True})


_cancelled: set = set()


@app.route("/process/cancel", methods=["POST"])
def cancel_job():
    """Stop the running clip job: frees the page at once and stops its ffmpeg helpers. The job's own thread
    ends at its next progress report (a long silent step may finish in the background, but its result is ignored)."""
    with _state_lock:
        if not _state["processing"]:
            return jsonify({"ok": False, "error": "Nothing is running."}), 409
        _cancelled.add(_state.get("job_id"))
        _state["processing"] = False
        _state["done"] = False
        _state["error"] = None
        _state["progress"] = {"step": "idle", "percent": 0, "message": ""}
    killed = 0
    try:
        import psutil
        for ch in psutil.Process().children(recursive=True):
            if ch.name().lower().startswith(("ffmpeg", "ffprobe")):
                try:
                    ch.kill()
                    killed += 1
                except psutil.Error:
                    pass
    except Exception:
        clipper.logger.exception("could not stop helper processes")
    _push_progress({"step": "error", "percent": 0, "message": "Cancelled. You can start again."})
    return jsonify({"ok": True, "stopped_helpers": killed})


@app.route("/progress")
def progress():
    def stream():
        q: queue.Queue = queue.Queue(maxsize=500)
        with _state_lock:
            _subscribers.add(q)
            current = dict(_state["progress"])
            done = _state["done"]
            err = _state["error"]
        try:
            yield from _stream_body(q, current, done, err)
        finally:
            with _state_lock:
                _subscribers.discard(q)

    def _stream_body(q, current, done, err):
        yield f"data: {json.dumps(current)}\n\n"
        if err:
            yield f"data: {json.dumps({'step': 'error', 'percent': 0, 'message': err})}\n\n"
            return
        if done:
            yield f"data: {json.dumps({'step': 'complete', 'percent': 100, 'message': 'done'})}\n\n"
            return
        last_hb = time.time()
        while True:
            try:
                evt = q.get(timeout=10)
                yield f"data: {json.dumps(evt)}\n\n"
                if evt.get("step") in ("complete", "error"):
                    return
            except queue.Empty:
                if time.time() - last_hb > 9:
                    yield ": keepalive\n\n"
                    last_hb = time.time()
                with _state_lock:
                    if not _state["processing"] and (_state["done"] or _state["error"]):
                        final = {
                            "step": "complete" if _state["done"] else "error",
                            "percent": 100 if _state["done"] else 0,
                            "message": _state["error"] or "done",
                        }
                        yield f"data: {json.dumps(final)}\n\n"
                        return

    return Response(stream(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.route("/status")
def status():
    with _state_lock:
        return jsonify({
            "processing": _state["processing"],
            "done": _state["done"],
            "error": _state["error"],
            "progress": _state["progress"],
            "has_results": _state["results"] is not None,
        })


def _runs_on_disk() -> list[dict]:
    """Every output folder that holds finished clips, newest first."""
    runs = []
    for d in OUTPUT_DIR.iterdir():
        if not d.is_dir() or d.name.startswith(("_", ".")):
            continue
        metas = list(d.glob("clip_*/metadata.json"))
        if metas:
            runs.append({"dir": d.name, "count": len(metas), "mtime": max(m.stat().st_mtime for m in metas)})
    runs.sort(key=lambda r: r["mtime"], reverse=True)
    return runs


def _clip_aspect(p: Path) -> str:
    try:
        i = gaming.probe(str(p))
        return "9:16" if i["height"] > i["width"] else "16:9"
    except Exception:
        return "9:16"


def _results_from_disk(dirname: str) -> dict | None:
    d = (OUTPUT_DIR / dirname).resolve()
    try:
        d.relative_to(OUTPUT_DIR.resolve())
    except ValueError:
        return None
    if not d.is_dir():
        return None
    clips = []
    for mp in sorted(d.glob("clip_*/metadata.json")):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            continue
        cd = mp.parent
        idx = int(m.get("index") or cd.name.split("_")[-1])
        final = cd / f"clip_{idx:02d}_final.mp4"
        if not final.exists():
            continue
        raw = cd / f"clip_{idx:02d}_raw.mp4"
        rel = lambda p: p.relative_to(OUTPUT_DIR).as_posix()  # noqa: E731
        v = int(final.stat().st_mtime)
        clips.append({**m, "id": f"{d.name}/{cd.name}", "v": v,
                      "final_url": f"/output/{rel(final)}", "raw_url": f"/output/{rel(raw)}" if raw.exists() else None,
                      "thumbnail_url": f"/output/{rel(cd / 'thumbnail.jpg')}",
                      "can_regenerate": bool(m.get("source_path") and os.path.exists(m["source_path"]))})
    if not clips:
        return None
    clips.sort(key=lambda c: c["index"])
    first = clips[0]
    return {"movie_name": first.get("movie_name") or dirname, "safe_name": d.name, "page_name": first.get("page_name") or "",
            "total_clips": len(clips), "clips": clips, "output_root": str(d), "warnings": [],
            "aspect": _clip_aspect(OUTPUT_DIR / first["final_url"].replace("/output/", "", 1)),
            "total_duration": 0, "elapsed_seconds": 0}


@app.route("/results")
def results():
    with _state_lock:
        data = _state["results"]
        err = _state["error"]
    runs = _runs_on_disk()
    want = request.args.get("run") or (data or {}).get("safe_name") or (runs[0]["dir"] if runs else None)
    disk = _results_from_disk(want) if want else None
    if disk and data and data.get("safe_name") == want:
        disk["warnings"] = data.get("warnings") or []
        disk["elapsed_seconds"] = data.get("elapsed_seconds", 0)
        disk["total_duration"] = data.get("total_duration", 0)
    if not disk:
        return render_template("index.html", error=err or "No clips yet — create some first.", warnings=[], cfg=_load_config())
    return render_template("results.html", data=disk, runs=runs, cfg=_load_config(),
                           styles=gaming.STYLE_LABELS, facecam_styles=list(gaming.FACECAM_STYLES))


@app.route("/output/<path:subpath>")
def serve_output(subpath: str):
    """Range-aware file serving (HTML5 video seek works)."""
    return send_from_directory(str(OUTPUT_DIR), subpath, conditional=True)


@app.route("/download/<path:subpath>")
def download_output(subpath: str):
    return send_from_directory(str(OUTPUT_DIR), subpath, as_attachment=True)


# ----------------------------------------------------------------------------
# Entrypoint
# ----------------------------------------------------------------------------
def _open_browser() -> None:
    time.sleep(1.2)
    try:
        webbrowser.open("http://localhost:5000")
    except Exception:
        pass


if __name__ == "__main__":
    if not clipper.check_ffmpeg():
        print("\n[!] WARNING: FFmpeg not found on PATH. Install FFmpeg first.\n")
    cfg = _load_config()
    if not _has_value(cfg.get("GROQ_API_KEY")):
        print("[!] GROQ_API_KEY missing in config.json — captions will fall back.")

    if not os.environ.get("WERKZEUG_RUN_MAIN"):
        threading.Thread(target=_open_browser, daemon=True).start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
