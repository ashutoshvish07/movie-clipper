"""Small security helpers for the local app."""
from __future__ import annotations

import getpass
import os
import subprocess
import sys

_NOWIN = 0x08000000 if sys.platform == "win32" else 0


def lock_file(path) -> None:
    """Make a secrets file readable/writable only by the current user.
    Windows: drop inherited permissions (which let every local user read it) and grant just this user.
    Elsewhere: chmod 600. Never raises."""
    try:
        if sys.platform == "win32":
            user = os.environ.get("USERNAME") or getpass.getuser()
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                           capture_output=True, timeout=15, creationflags=_NOWIN)
        else:
            os.chmod(path, 0o600)
    except Exception:
        pass


ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def host_ok(host_header: str) -> bool:
    """True when the Host header names this machine (blocks DNS-rebinding pages that point their own domain at 127.0.0.1)."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):                       # [::1]:5000
        h = h.split("]")[0] + "]"
    else:
        h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return h in ALLOWED_HOSTS
