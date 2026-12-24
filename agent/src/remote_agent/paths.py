r"""Where Nebula's files live — which is a different answer frozen than from source.

Running from a checkout, every path in `config.toml` is relative to the working
directory and that is exactly right: the repo *is* the install. Frozen into the
installer's .exe, both halves of that assumption break.

**The working directory is not ours.** A Start-menu shortcut, a Run-key autostart entry
and a double-clicked desktop icon all launch the exe with different working directories,
and none of them is the install folder. Anything read as `Path("config.toml")` is then
read from `C:\Windows\system32` and is not there. This is the single most common way a
frozen app that works in development fails on a real machine, and it fails *silently* —
as a missing file, not as a packaging error.

**The install folder is not writable.** The default install is per-user, but the user is
offered an administrator install, and that one lands in `Program Files` where a
non-elevated agent cannot write its database. So the read-only payload and the
read-write state have to be two different places:

* `bundle_dir()` — PyInstaller's extraction directory (`sys._MEIPASS`). Read-only, thrown
  away and rebuilt on upgrade. The bundled `config.toml` template and `bin/` live here.
* `data_dir()` — `%LOCALAPPDATA%\Nebula`. Writable, and it SURVIVES upgrades, which is
  what makes it the right home for the store, the facts file and the user's setting
  overrides. An upgrade then picks up the new template while keeping their choices.

From source both collapse back to the working directory, so development and the tests
behave exactly as they did before.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "Nebula"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """Read-only files shipped inside the exe."""
    if is_frozen():
        # _MEIPASS is set by the bootloader; sys.executable's folder is the fallback for
        # a one-dir build whose bootloader did not set it.
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path.cwd()


def install_dir() -> Path:
    """The folder the exe itself sits in. Not guaranteed writable."""
    return Path(sys.executable).parent if is_frozen() else Path.cwd()


def data_dir() -> Path:
    """Read-write state that must survive an upgrade.

    `LOCALAPPDATA` rather than `APPDATA`: none of this is worth roaming to another
    machine — the database describes *this* desktop's apps, windows and drives.
    """
    if not is_frozen():
        return Path.cwd()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_file(name: str) -> Path:
    """Resolve a config value naming a writable file (the store, the facts file).

    An absolute path in `config.toml` is honoured as written — someone who typed a full
    path meant it. A relative one is taken against `data_dir()`.
    """
    candidate = Path(name)
    return candidate if candidate.is_absolute() else data_dir() / candidate


def bundled_file(name: str) -> Path:
    """Resolve a config value naming a shipped file (cloudflared.exe, ffmpeg.exe).

    Checks the bundle first, then the install folder, then `data_dir()`, so a user who
    drops a newer `cloudflared.exe` beside the exe gets theirs. Falls back to returning
    the value untouched, which leaves `PATH` lookup working for a bare name like
    `"cloudflared"`.
    """
    candidate = Path(name)
    if candidate.is_absolute():
        return candidate
    for base in (bundle_dir(), install_dir(), data_dir()):
        resolved = base / candidate
        if resolved.exists():
            return resolved
    return candidate


def bin_dir() -> Path | None:
    """The folder holding cloudflared.exe/ffmpeg.exe, or None if there isn't one."""
    for base in (bundle_dir(), install_dir(), data_dir()):
        candidate = base / "bin"
        if candidate.is_dir():
            return candidate
    return None
