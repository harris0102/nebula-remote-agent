"""PyInstaller entry script.

This file exists because of one specific, and specifically confusing, failure.

`remote_agent/__main__.py` is written the way a package entry module should be, with
relative imports (`from .engine import facts`). Python resolves those from the module's
`__package__`, and running `python -m remote_agent` sets that correctly. PyInstaller does
not: it executes the entry script as a top-level `__main__` with no package at all, so
every relative import in it raises

    ImportError: attempted relative import with no known parent package

...at startup, before anything the program does. The build itself succeeds, so nothing
about the packaging step hints at it — the exe simply fails to launch. It looked, in
`verify_build.py`, exactly like eleven separate missing native dependencies.

So the frozen entry point is this module instead. It is deliberately trivial: it imports
`remote_agent.__main__` by its ABSOLUTE name, which gives the package a real parent and
makes every relative import inside it resolve normally. All the actual logic stays in one
place, shared by `python -m remote_agent`, the `remote-agent` console script and the exe.
"""

from __future__ import annotations

import multiprocessing
import sys

if __name__ == "__main__":
    # Without this, any process the agent spawns (the executor pools that keep Whisper
    # and screen encoding off the event loop) re-runs the bootloader and starts a second
    # copy of the whole application, forever. It must come before anything else.
    multiprocessing.freeze_support()

    from remote_agent.__main__ import main

    sys.exit(main())
