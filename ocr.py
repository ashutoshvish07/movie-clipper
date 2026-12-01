"""On-screen text reading (Windows built-in OCR, runs offline on this PC, English).

Samples frames from a candidate clip window, reads big text such as WASTED / BUSTED / MISSION PASSED / VICTORY
and turns it into 'game events' that boost a moment's score. Nothing is downloaded or sent anywhere."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
CACHE = BASE_DIR / "cache" / "analysis"
CACHE.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger("clipper")
_NOWIN = 0x08000000 if sys.platform == "win32" else 0

# label -> (regex on UPPER-CASED text, weight). Higher weight = a bigger "something happened" moment.
EVENTS: list[tuple[str, str, float]] = [
    ("WASTED", r"\bWASTED\b", 3.0), ("BUSTED", r"\bBUSTED\b", 3.0), ("YOU DIED", r"\bYOU DIED\b", 3.0),
    ("MISSION PASSED", r"MISSION\s*(PASSED|COMPLETE)", 2.5), ("MISSION FAILED", r"MISSION\s*FAILED", 2.5),
    ("VICTORY", r"\bVICTORY\b|\bYOU WIN\b|WINNER\s*WINNER|CHICKEN\s*DINNER|\bCHAMPION\b", 3.0),
    ("DEFEAT", r"\bDEFEAT(ED)?\b|\bGAME\s*OVER\b|\bYOU LOSE\b", 2.0),
    ("ELIMINATED", r"\bELIMINATED\b|\bKNOCKED\s*(DOWN|OUT)\b|\bSQUAD\s*WIPE|\bTEAM\s*WIPE", 2.5),
    ("KILL STREAK", r"\b(DOUBLE|TRIPLE|QUADRA|PENTA)\s*KILL\b|\bKILLING\s*SPREE\b|\bRAMPAGE\b|\bUNSTOPPABLE\b|\bACE\b", 3.0),
    ("HEADSHOT", r"\bHEAD\s*SHOT\b", 2.0), ("CLUTCH", r"\bCLUTCH\b", 2.5), ("MVP", r"\bMVP\b", 1.5),
    ("LEVEL UP", r"\bLEVEL\s*UP\b|\bRANK\s*UP\b|\bPROMOTED\b", 1.5),
    ("ACHIEVEMENT", r"\bACHIEVEMENT\b|\bTROPHY\b|\bUNLOCKED\b", 1.5),
    ("BOSS", r"\bBOSS\b.*\b(DEFEATED|DOWN)\b|\bBOSS\s*FIGHT\b", 2.5),
    ("WANTED", r"\bWANTED\s*LEVEL\b|\bLOST\s*THE\s*COPS\b|\bEVADED\b|\bESCAPED\b", 1.5),
    ("CHASE", r"\bCHASE\b|\bPURSUIT\b", 1.0),
]
_COMPILED = [(lab, re.compile(rx), w) for lab, rx, w in EVENTS]

_PS = r'''
param([string]$List, [string]$Out)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result }
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) { exit 3 }
$res = @()
foreach ($p in (Get-Content -LiteralPath $List -Encoding UTF8)) {
  if (-not $p) { continue }
  try {
    $f = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
    $s = Await ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $d = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $b = Await ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $r = Await ($engine.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult])
    $res += [pscustomobject]@{ f = [string]$p; t = [string]$r.Text }
    $s.Dispose()
  } catch { $res += [pscustomobject]@{ f = [string]$p; t = "" } }
}
ConvertTo-Json -InputObject @($res) -Compress | Out-File -LiteralPath $Out -Encoding UTF8
'''

_avail: Optional[bool] = None


def available() -> bool:
    """True on Windows with the OCR engine for a user language (checked once)."""
    global _avail
    if _avail is None:
        _avail = False
        if sys.platform == "win32" and shutil.which("powershell"):
            try:
                tmp = Path(tempfile.mkdtemp(prefix="ocrchk_"))
                ps, lst, out = tmp / "o.ps1", tmp / "l.txt", tmp / "o.json"
                ps.write_text(_PS, encoding="utf-8-sig")
                lst.write_text("", encoding="utf-8")
                r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps), "-List", str(lst), "-Out", str(out)],
                                   capture_output=True, timeout=60, creationflags=_NOWIN)
                _avail = r.returncode == 0
                shutil.rmtree(tmp, ignore_errors=True)
            except Exception:
                _avail = False
        logger.info("on-screen text reading (Windows OCR): %s", "available" if _avail else "not available")
    return bool(_avail)


def read_images(paths: list[str]) -> dict[str, str]:
    """OCR a list of image files -> {path: text}. One PowerShell process for the whole batch."""
    if not paths or not available():
        return {}
    tmp = Path(tempfile.mkdtemp(prefix="ocr_"))
    try:
        ps, lst, out = tmp / "o.ps1", tmp / "l.txt", tmp / "o.json"
        ps.write_text(_PS, encoding="utf-8-sig")
        norm = {os.path.normpath(str(p)): str(p) for p in paths}          # WinRT needs backslash paths
        lst.write_text("\n".join(norm), encoding="utf-8")
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps), "-List", str(lst), "-Out", str(out)],
                       capture_output=True, timeout=max(60, len(paths) * 3), creationflags=_NOWIN)
        data = json.loads(out.read_text(encoding="utf-8-sig") or "[]")
        if isinstance(data, dict):                       # Windows PowerShell wraps arrays as {"value": [...], "Count": n}
            data = data.get("value") or ([data] if "f" in data else [])
        return {norm.get(os.path.normpath(d["f"]), d["f"]): (d.get("t") or "") for d in data}
    except Exception:
        logger.exception("OCR batch failed")
        return {}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def match_events(text: str) -> list[tuple[str, float]]:
    up = re.sub(r"\s+", " ", (text or "").upper())
    return [(lab, w) for lab, rx, w in _COMPILED if rx.search(up)]


def scan_window(video: str, start: float, dur: float, step: float = 1.0) -> dict:
    """Read the text on frames of one window. Returns {"events": [{label, t, w}], "text": "..."} (cached).
    Times are relative to the window start."""
    key = hashlib.sha1(f"{video}|{os.path.getmtime(video):.0f}|{start:.2f}|{dur:.2f}|{step}".encode()).hexdigest()[:20]
    cp = CACHE / f"ocr_{key}.json"
    if cp.exists():
        try:
            return json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            pass
    res = {"events": [], "text": ""}
    if not available():
        return res
    tmp = Path(tempfile.mkdtemp(prefix="ocrf_"))
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", video, "-an",
                        "-vf", f"fps={1.0 / step:.4f},scale=1280:-2", "-q:v", "3", str(tmp / "f_%04d.jpg")],
                       capture_output=True, timeout=120, creationflags=_NOWIN)
        frames = sorted(tmp.glob("f_*.jpg"))
        texts = read_images([str(p) for p in frames])
        seen, words = set(), []
        for i, p in enumerate(frames):
            t = texts.get(str(p), "")
            for lab, w in match_events(t):
                if lab not in seen:
                    seen.add(lab)
                    res["events"].append({"label": lab, "t": round(i * step, 1), "w": w})
            if t.strip():
                words.append(t.strip())
        res["text"] = " | ".join(words)[:500]
    except Exception:
        logger.exception("OCR scan failed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        cp.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return res
