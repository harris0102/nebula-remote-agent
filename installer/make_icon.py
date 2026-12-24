"""Generates `nebula.ico` for the frozen exe and the installer.

Reuses the phone's launcher mark so the two platforms carry the same identity — one
drawing, two outputs. Run from the repo root:

    agent\\.venv\\Scripts\\python.exe installer\\make_icon.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "phone" / "tool"))

from make_icons import draw_mark  # noqa: E402  (path set above)

#: Every size Windows asks for. Shipping all of them stops the taskbar and the installer
#: from scaling one bitmap badly — a 16px icon downsampled from 256 is mush.
SIZES = (16, 24, 32, 48, 64, 128, 256)


def main() -> int:
    target = ROOT / "installer" / "nebula.ico"
    images = [draw_mark(size) for size in SIZES]
    images[0].save(target, format="ICO", sizes=[(s, s) for s in SIZES],
                   append_images=images[1:])
    print(f"wrote {target} ({', '.join(str(s) for s in SIZES)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
