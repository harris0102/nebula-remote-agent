"""fs_list / fs_read / fs_open — filesystem tools.

Listing/reading are pure `pathlib`/`os` (already cross-platform, no `PlatformController`
needed for the actual file I/O — agent/CLAUDE.md only requires routing through the
controller for things that are genuinely OS-specific). Opening a path in its default
app/Explorer IS OS-specific (what "open" means varies by OS), so `fs_open` delegates to
`PlatformController.launch_app`.

All three tools resolve a common-folder ALIAS first (e.g. `path="downloads"`) via
`PlatformController.resolve_known_folder` before treating `path` as a literal
filesystem path. This is what lets the model say `fs_list(path="downloads")` instead of
having to guess a real path like `C:\\Users\\<user>\\Downloads` — a guess that's wrong
the moment a folder is redirected (confirmed on real hardware: OneDrive moves Documents/
Desktop/Pictures out from under the classic profile path). See
`platform/windows.py:resolve_known_folder` for the real `SHGetKnownFolderPath`-backed
resolution; on a controller without it (the `PlatformController` default), alias
strings just fall through and are treated as literal paths, same as before.

`fs_open` additionally accepts a PARTIAL or approximate name. A user asking for "the
Software Engineering assignment 2 PDF" has told you enough to find the file but not
enough to name it, and demanding the exact filename by voice is not a usable interface.
So when `path` doesn't exist as given, it is matched against the real directory listing
via engine/file_resolver.py — under the same confidence rule as app resolution: a clear
winner opens, anything close or weak comes back as a QUESTION naming the real
candidates. It never opens a "best guess" file, because opening the wrong document is
both silent and easy to miss.

All calls are synchronous (file stat/read) and MUST be invoked via
`loop.run_in_executor` (agent/CLAUDE.md's async-everywhere rule) — never called directly
from a coroutine.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..engine import file_resolver
from ..platform.base import PlatformController
from .base import ToolResult

_MAX_LIST_ENTRIES = 50
_MAX_READ_CHARS = 4000


def _resolve_path(controller: PlatformController, raw_path: str) -> str:
    resolved = controller.resolve_known_folder(raw_path)
    return resolved if resolved is not None else raw_path


def _list_dir_sync(path: str) -> list[dict]:
    p = Path(path).expanduser()
    if not p.is_dir():
        raise NotADirectoryError(f"not a directory: {path}")
    entries = []
    for child in p.iterdir():
        try:
            stat = child.stat()
        except OSError:
            continue
        entries.append(
            {"name": child.name, "is_dir": child.is_dir(), "modified": stat.st_mtime}
        )
    entries.sort(key=lambda e: e["modified"], reverse=True)
    return entries[:_MAX_LIST_ENTRIES]


def _read_file_sync(path: str) -> str:
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"not a file: {path}")
    text = p.read_text(encoding="utf-8", errors="replace")
    return text[:_MAX_READ_CHARS]


async def fs_list(
    loop: asyncio.AbstractEventLoop, controller: PlatformController, args: dict
) -> ToolResult:
    path = _resolve_path(controller, args["path"])
    try:
        entries = await loop.run_in_executor(None, _list_dir_sync, path)
    except OSError as e:
        return ToolResult(success=False, message=f"Couldn't list {path}: {e}")

    if not entries:
        return ToolResult(success=True, message=f"{path} is empty.", data={"entries": []})
    newest = entries[0]
    return ToolResult(
        success=True,
        message=f"{path} has {len(entries)} item(s); newest is {newest['name']}.",
        data={"entries": entries},
    )


async def fs_read(
    loop: asyncio.AbstractEventLoop, controller: PlatformController, args: dict
) -> ToolResult:
    path = _resolve_path(controller, args["path"])
    try:
        text = await loop.run_in_executor(None, _read_file_sync, path)
    except OSError as e:
        return ToolResult(success=False, message=f"Couldn't read {path}: {e}")
    return ToolResult(success=True, message=f"Read {path}.", data={"text": text})


async def fs_open(
    loop: asyncio.AbstractEventLoop,
    controller: PlatformController,
    args: dict,
    *,
    folder: str | None = None,
) -> ToolResult:
    """Opens a file or folder. `path` may be a real path, a known-folder alias, or a
    partial/approximate filename (see the module docstring). `folder` scopes a partial
    match to one spoken location ("in downloads") — without it, the standard folders are
    searched."""
    raw = args["path"]
    path = _resolve_path(controller, raw)

    if await loop.run_in_executor(None, _exists_sync, path):
        ok = await loop.run_in_executor(None, controller.launch_app_target, path)
        if ok:
            return ToolResult(success=True, message=f"Opened {Path(path).name or path}.",
                              data={"path": path})
        return ToolResult(success=False, message=f"Couldn't open {path}.")

    # Not a literal path — treat it as a description of a file and go looking.
    resolution = await loop.run_in_executor(
        None, file_resolver.resolve, controller, raw, folder
    )
    if resolution.resolved and resolution.path is not None:
        target = str(resolution.path)
        ok = await loop.run_in_executor(None, controller.launch_app_target, target)
        if ok:
            return ToolResult(success=True, message=f"Opened {resolution.path.name}.",
                              data={"path": target})
        return ToolResult(
            success=False, message=f"I found {resolution.path.name} but couldn't open it."
        )

    return ToolResult(
        success=False,
        message=file_resolver.clarifying_question(raw, resolution),
        data={
            "ambiguous": resolution.outcome is file_resolver.Outcome.AMBIGUOUS,
            "candidates": [p.name for p in resolution.candidates[:5]],
        },
    )


def _exists_sync(path: str) -> bool:
    try:
        return Path(path).expanduser().exists()
    except OSError:
        return False
