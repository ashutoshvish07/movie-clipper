"""Movie queue CLI.

Usage:
    python queue.py add "movie.mp4" --platform facebook --duration 7
    python queue.py add-folder ./movies --platform reels --duration 1
    python queue.py run
    python queue.py status
    python queue.py clear
    python queue.py remove 3
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
QUEUE_PATH = BASE_DIR / "queue.json"

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".flv"}


def _load() -> dict:
    if not QUEUE_PATH.exists():
        return {"items": []}
    try:
        return json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"items": []}


def _save(q: dict) -> None:
    QUEUE_PATH.write_text(json.dumps(q, ensure_ascii=False, indent=2), encoding="utf-8")


def _item(movie: str, platform: str, duration: float | None) -> dict:
    return {
        "movie": str(Path(movie).resolve()),
        "platform": platform,
        "duration": duration,
        "status": "pending",
        "added_at": time.time(),
    }


def cmd_add(args) -> int:
    if not Path(args.movie).exists():
        print(f"[!] file not found: {args.movie}")
        return 1
    q = _load()
    q["items"].append(_item(args.movie, args.platform, args.duration))
    _save(q)
    print(f"[+] queued: {args.movie}  (platform={args.platform}, duration={args.duration})")
    print(f"    queue size: {len(q['items'])}")
    return 0


def cmd_add_folder(args) -> int:
    p = Path(args.folder)
    if not p.is_dir():
        print(f"[!] not a folder: {p}")
        return 1
    files = sorted([f for f in p.iterdir() if f.suffix.lower() in VIDEO_EXTS])
    if not files:
        print(f"[!] no supported videos in {p}")
        return 1
    q = _load()
    for f in files:
        q["items"].append(_item(str(f), args.platform, args.duration))
    _save(q)
    print(f"[+] queued {len(files)} file(s) from {p}")
    return 0


def cmd_status(args) -> int:
    q = _load()
    items = q["items"]
    if not items:
        print("(queue is empty)")
        return 0
    counts = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    print(f"Queue: {len(items)} item(s)  —  " + ", ".join(f"{k}: {v}" for k, v in counts.items()))
    print("-" * 80)
    for i, it in enumerate(items):
        flag = {"pending": "•", "running": "›", "done": "✓", "failed": "✗"}.get(it["status"], "?")
        name = Path(it["movie"]).name
        extras = f"[{it['platform']}"
        if it.get("duration"):
            extras += f", {it['duration']}min"
        extras += "]"
        line = f"{i+1:>3}. {flag} {name:<48} {extras:<22} {it['status']}"
        if it.get("error"):
            line += f"  ← {it['error'][:80]}"
        print(line)
    return 0


def cmd_clear(args) -> int:
    _save({"items": []})
    print("[~] queue cleared")
    return 0


def cmd_remove(args) -> int:
    q = _load()
    idx = args.index - 1
    if idx < 0 or idx >= len(q["items"]):
        print(f"[!] index out of range (1..{len(q['items'])})")
        return 1
    removed = q["items"].pop(idx)
    _save(q)
    print(f"[-] removed: {Path(removed['movie']).name}")
    return 0


def cmd_run(args) -> int:
    q = _load()
    items = q["items"]
    if not items:
        print("(queue is empty)")
        return 0

    # Defer the import so `queue.py status/add/clear` works even if heavy deps aren't installed
    import clipper  # type: ignore

    todo = [it for it in items if it["status"] != "done"]
    if not todo:
        print("Nothing to run — every queued item is already done.")
        return 0
    print(f"Running {len(todo)} item(s)…\n")

    for n, it in enumerate(todo):
        i_global = items.index(it)
        print(f"\n>>> Movie {n+1} of {len(todo)} (queue #{i_global+1}): {Path(it['movie']).name}")
        it["status"] = "running"
        _save(q)
        overrides = {}
        if it.get("platform"):
            overrides["platform"] = it["platform"]
        if it.get("duration"):
            overrides["max_scene_minutes"] = float(it["duration"])
            overrides["min_scene_minutes"] = max(0.5, float(it["duration"]) - 1)
        try:
            res = clipper.process_movie(it["movie"], overrides=overrides)
            it["status"] = "done"
            it["clips"] = res.get("total_clips")
            it["output"] = res.get("output_root")
        except Exception as e:
            it["status"] = "failed"
            it["error"] = str(e)
            print(f"[!] failed: {e}")
        _save(q)
    print("\nQueue run finished.")
    return 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="queue", description="Movie processing queue")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="queue a single movie")
    p_add.add_argument("movie")
    p_add.add_argument("--platform", default="facebook",
                       choices=["facebook", "reels", "youtube", "shorts", "default"])
    p_add.add_argument("--duration", type=float, default=None,
                       help="clip length cap in minutes")
    p_add.set_defaults(func=cmd_add)

    p_addf = sub.add_parser("add-folder", help="queue every video in a folder")
    p_addf.add_argument("folder")
    p_addf.add_argument("--platform", default="facebook",
                        choices=["facebook", "reels", "youtube", "shorts", "default"])
    p_addf.add_argument("--duration", type=float, default=None)
    p_addf.set_defaults(func=cmd_add_folder)

    p_run = sub.add_parser("run", help="process every pending item")
    p_run.set_defaults(func=cmd_run)

    p_st = sub.add_parser("status", help="show queue contents")
    p_st.set_defaults(func=cmd_status)

    p_cl = sub.add_parser("clear", help="empty the queue")
    p_cl.set_defaults(func=cmd_clear)

    p_rm = sub.add_parser("remove", help="remove an item by position (1-based)")
    p_rm.add_argument("index", type=int)
    p_rm.set_defaults(func=cmd_remove)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(_main())
