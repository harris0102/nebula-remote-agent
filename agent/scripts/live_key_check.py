"""Proves the two system keys actually DO something on this desktop.

    agent\\.venv\\Scripts\\python.exe scripts\\live_key_check.py

The phone's Windows and Alt+Tab buttons are the one part of the keyboard feature that
cannot be verified by a unit test or by reading pynput's source. `WindowsController.key`
resolves a name with `getattr(pynput.keyboard.Key, name)` and presses whatever it finds —
so a name that resolves to the wrong key, or to nothing, produces a button that looks
correct at every layer and does nothing on the machine. The only way to know is to press
it and look at what the desktop did.

So this script asks the OS two questions it can answer for itself:

  * **Windows key** — after pressing `cmd`, is the foreground window owned by
    `StartMenuExperienceHost.exe` (Windows 11's Start menu) or one of its relatives? It
    presses Escape afterwards, so running this does not leave a menu open.
  * **Alt+Tab** — does the foreground window HANDLE change? Not the title, which two
    Explorer windows can share, and not a screenshot, which proves nothing about focus.
    It needs a second window to switch to, and says so rather than silently passing when
    there is only one.

Exits non-zero if either key did nothing, so it can gate a release the same way
`installer/verify_build.py` does.
"""

from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import win32api
import win32con
import win32gui
import win32process

from remote_agent.platform.windows import WindowsController
from shared.protocol.messages import normalize_key, normalize_mods

#: Windows 11 hosts the Start menu in its own process; 10 used ShellExperienceHost, and
#: the search flyout that Win can raise instead lives in SearchHost/SearchApp. Any of them
#: means the key worked — the point is that the shell reacted, not which surface it chose
#: to show. `explorer.exe` is deliberately NOT here: an ordinary Explorer window happening
#: to take focus would then pass a check that proved nothing.
START_MENU_PROCESSES = {
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "searchapp.exe",
}


def foreground_process() -> str:
    """Lowercased exe name of whatever currently has focus, or '' if it cannot be read."""
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        return ""
    try:
        _thread, pid = win32process.GetWindowThreadProcessId(hwnd)
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        try:
            return Path(win32process.GetModuleFileNameEx(handle, 0)).name.lower()
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return ""


def describe_foreground() -> tuple[int, str, str]:
    hwnd = win32gui.GetForegroundWindow()
    title = win32gui.GetWindowText(hwnd) if hwnd else ""
    return hwnd, title, foreground_process()


def count_alt_tab_windows() -> int:
    """How many windows Alt+Tab could plausibly switch between.

    Alt+Tab with exactly one candidate is a no-op, and a check that passes only because
    the desktop happened to be busy is worse than no check — so this is measured and
    reported rather than assumed.
    """
    windows: list[int] = []

    def visit(hwnd: int, _param) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        if win32gui.GetParent(hwnd):
            return True
        if not win32gui.GetWindowText(hwnd):
            return True
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if style & win32con.WS_EX_TOOLWINDOW:
            return True
        windows.append(hwnd)
        return True

    win32gui.EnumWindows(visit, None)
    return len(windows)


def check_vocabulary() -> list[str]:
    """The protocol layer, before any key is pressed.

    A wrong canonical name here is the failure mode this whole script exists to catch, so
    it is asserted explicitly rather than left implicit in whether the desktop reacted.
    """
    failures = []
    if normalize_key("cmd") != "cmd":
        failures.append("normalize_key('cmd') did not survive normalization")
    if normalize_key("win") != "cmd":
        failures.append("the 'win' alias no longer maps to 'cmd'")
    if normalize_key("tab") != "tab":
        failures.append("normalize_key('tab') is wrong")
    if normalize_mods(["alt"]) != ["alt"]:
        failures.append("normalize_mods(['alt']) is wrong")
    return failures


def check_windows_key(controller: WindowsController) -> tuple[bool, str]:
    # Dismiss anything the shell already has open. Win TOGGLES the Start/Search surface,
    # so running this with one already up reads as "nothing happened" — which is exactly
    # how a previous aborted run made a working key look broken.
    controller.key("esc")
    time.sleep(0.6)

    before = describe_foreground()
    if before[2] in START_MENU_PROCESSES:
        return False, (
            f"the shell surface ({before[2]}) is still open and would not dismiss — "
            "close it by hand and run this again"
        )

    controller.key("cmd")
    time.sleep(1.2)  # the shell animates; asking too early reads the old foreground
    hwnd, title, process = describe_foreground()

    opened = process in START_MENU_PROCESSES and hwnd != before[0]
    # Put the desktop back how it was either way.
    controller.key("esc")
    time.sleep(0.4)

    detail = f"foreground {before[2] or '?'} -> {process or '?'} ({title or 'untitled'!r})"
    return opened, detail


def check_alt_tab(controller: WindowsController) -> tuple[bool, str]:
    candidates = count_alt_tab_windows()
    if candidates < 2:
        return False, (
            f"only {candidates} switchable window(s) open — Alt+Tab has nowhere to go. "
            "Open a second window and run this again."
        )

    before_hwnd, before_title, _ = describe_foreground()
    controller.key("tab", ["alt"])
    time.sleep(1.0)
    after_hwnd, after_title, _ = describe_foreground()

    switched = after_hwnd != before_hwnd
    # Switch back, so the check leaves the desktop as it found it.
    controller.key("tab", ["alt"])
    time.sleep(0.6)

    return switched, (
        f"{candidates} switchable windows; foreground {before_title or 'untitled'!r} "
        f"-> {after_title or 'untitled'!r}"
    )


def main() -> int:
    # Window titles are arbitrary user text and a real one on this machine contains U+25D0,
    # which a cp1252 console cannot encode — printing the result must not be the thing that
    # fails the check.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")

    print("Live key check — this WILL move focus on this desktop.\n")

    failures = check_vocabulary()
    print(f"  [{'ok' if not failures else 'FAIL'}] the protocol key vocabulary")
    for problem in failures:
        print(f"        {problem}")

    controller = WindowsController()

    print("\n  pressing the Windows key…")
    ok_win, detail = check_windows_key(controller)
    print(f"  [{'ok' if ok_win else 'FAIL'}] Windows key opens the Start menu — {detail}")

    print("\n  pressing Alt+Tab…")
    ok_tab, detail = check_alt_tab(controller)
    print(f"  [{'ok' if ok_tab else 'FAIL'}] Alt+Tab switches window — {detail}")

    print()
    if failures or not ok_win or not ok_tab:
        print("Something did not do what the phone's buttons claim it does.")
        return 1
    print("Both system keys work on this machine.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
