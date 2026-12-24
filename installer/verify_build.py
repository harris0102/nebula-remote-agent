"""Smoke-tests the FROZEN exe, before it is wrapped in an installer.

    agent\\.venv\\Scripts\\python.exe installer\\verify_build.py

**Re-freeze after EVERY source change.** The exe embeds a copy of the source, so
changing `src/` and not rebuilding leaves a binary that runs the old code — with no
error, no warning, and every import check still passing. That happened: the desktop
lifecycle controls were added, the exe was not rebuilt, and the packaged app kept the
old behaviour. The last five checks below therefore ask the binary what it DOES, not
just what it can import, so a stale build fails here instead of in someone's hands.

This exists because `python -m remote_agent` working proves almost nothing about the
frozen build. PyInstaller finds imports by walking bytecode, so it reliably misses
compiled extensions loaded by a package's own loader, data files read by path at runtime,
and binaries that are not Python at all — and every one of those fails at RUNTIME, in the
frozen exe only. A build that "succeeded" can still be an exe that cannot load
CTranslate2, cannot see UI Automation, or has no `cloudflared.exe` to run.

So each check below imports or exercises one thing that has historically been missed, in
a subprocess of the real exe, and reports what actually happened. It does NOT open a
tunnel or pair a phone — it answers the question the installer step needs answered: *does
this binary contain everything it needs?*
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIST = ROOT / "agent" / "dist" / "Nebula"

#: (name, python snippet). Each snippet must print OK or raise. Run inside the frozen
#: exe's own interpreter via `--run-python`, so it sees exactly the frozen environment.
CHECKS: list[tuple[str, str]] = [
    (
        "the entry point starts at all",
        # FIRST, deliberately. If the frozen entry script cannot run, every other check
        # below fails with the same unrelated-looking error and the output reads as a
        # dozen missing dependencies. It happened: `__main__.py` was frozen directly, so
        # its relative imports had no parent package and the exe never started.
        "import remote_agent, remote_agent.__main__ as m; "
        "print('OK', bool(m.main))",
    ),
    (
        "paths resolve to the frozen locations",
        # The other silent frozen-only failure: reading config.toml relative to the
        # working directory, which is not the install folder when launched from a
        # shortcut. Assert the resolution actually lands on real files.
        "import sys; from remote_agent import paths; "
        "assert paths.is_frozen(); "
        "cfg = paths.bundled_file('config.toml'); "
        "assert cfg.exists(), f'config.toml not found at {cfg}'; "
        "assert paths.bin_dir() is not None, 'bin/ not found'; "
        "d = paths.data_dir(); assert d.is_dir(), d; "
        "print('OK', cfg.name, '/', d)",
    ),
    (
        "faster-whisper / CTranslate2",
        # The C++ extension and its DLLs — the single most common PyInstaller casualty
        # in this project's dependency set.
        "import ctranslate2, faster_whisper; "
        "print('OK', ctranslate2.__version__)",
    ),
    (
        "PyAV (FFmpeg bindings)",
        "import av; print('OK', av.__version__)",
    ),
    (
        "aiortc + pylibsrtp + cryptography",
        "import aiortc, pylibsrtp, cryptography; print('OK', cryptography.__version__)",
    ),
    (
        "comtypes UI Automation",
        # The reason screen understanding works at all. comtypes GENERATES a wrapper
        # module for the UIA type library and imports it by name; frozen, that has to
        # still be possible.
        "import comtypes.client; "
        "comtypes.CoInitialize(); "
        "m = comtypes.client.GetModule('UIAutomationCore.dll'); "
        "print('OK', bool(m.IUIAutomation))",
    ),
    (
        "bettercam (DirectX capture)",
        "import bettercam; print('OK')",
    ),
    (
        "pywinauto / win32",
        "import pywinauto, win32com, pythoncom; print('OK')",
    ),
    (
        "tkinter + the desktop UI",
        # The window is the product now, so a frozen build without Tk is not shippable.
        "import tkinter, tkinter.ttk; "
        "from remote_agent.desktop import theme, starfield, bridge; "
        "print('OK', theme.APP_NAME)",
    ),
    (
        "pystray + Pillow (tray icon)",
        "import pystray, PIL.Image, PIL.ImageDraw; print('OK')",
    ),
    (
        "the agent's own modules",
        "from remote_agent.engine import commands, memory, facts, shell_targets, triggers; "
        "from remote_agent.messaging import whatsapp, flow; "
        "from remote_agent.platform.windows import WindowsController; "
        "print('OK')",
    ),
    (
        "qrcode + rapidfuzz + aiosqlite + ollama",
        "import qrcode, rapidfuzz, aiosqlite, ollama; print('OK')",
    ),
    (
        # --- BEHAVIOUR, not just imports -------------------------------------------
        # These exist because of a real mistake: source was changed, the exe was NOT
        # re-frozen, and the packaged app silently kept the old behaviour. Import checks
        # all passed, because every import still worked — the binary was simply stale.
        # A frozen build must be asked what it actually DOES, not only what it can load.
        "the desktop lifecycle controls are present",
        "import tkinter as tk; "
        "from remote_agent.desktop.app import NebulaWindow; "
        "from remote_agent.desktop.bridge import UiBridge; "
        "root = tk.Tk(); root.withdraw(); "
        "w = NebulaWindow(UiBridge(), root=root, start_hidden=True, reduced_motion=True, "
        "  config={'ollama': {'model_fast': 'a', 'model_planner': 'b'}, "
        "          'stt': {'model': 'tiny'}, 'media': {'quality': 60, 'fps': 15}}); "
        "found = set(w._control_buttons); "
        "want = {'stop', 'start', 'restart', 'retry', 'newtunnel'}; "
        "assert found == want, f'missing controls: {want - found}'; "
        "print('OK', sorted(found))",
    ),
    (
        # The keyboard reached the desktop for the first time in this build. Both message
        # types existed from Phase 1 and were answered "not_implemented", so the phone's
        # panel sent messages the agent politely refused. A frozen build that quietly went
        # back to that would look identical from outside.
        "the keyboard actually reaches the desktop",
        "from remote_agent.transport.control import _NOT_IMPLEMENTED_TYPES as n, _Connection; "
        "from shared.protocol.messages import MsgType; "
        "assert MsgType.INPUT_KEY not in n, 'input.key is stubbed out again'; "
        "assert MsgType.INPUT_TEXT not in n, 'input.text is stubbed out again'; "
        "assert callable(_Connection._handle_key) and callable(_Connection._handle_text); "
        "print('OK')",
    ),
    (
        # The bug this pins shipped: the vocabulary said "escape", pynput calls it "esc",
        # and the key raised a ValueError inside an executor. Asserted against the pynput
        # that is actually FROZEN, which is the only one that matters here.
        "every key name resolves on the frozen pynput",
        "from pynput import keyboard as k; "
        "from shared.protocol.messages import CANONICAL_KEYS, normalize_key; "
        "names = {m.name for m in k.Key}; "
        "missing = sorted(n for n in CANONICAL_KEYS if n not in names); "
        "assert not missing, f'names pynput does not have: {missing}'; "
        "assert normalize_key('escape') == 'esc'; "
        "assert normalize_key('win') == 'cmd'; "
        "assert normalize_key('rm -rf /') is None; "
        "print('OK', len(CANONICAL_KEYS), 'keys')",
    ),
    (
        # Direct-touch pointer mode's messages. `input.mouse_click` had sat in
        # `_NOT_IMPLEMENTED_TYPES` since Phase 1 — exactly where `input.key` and
        # `input.text` used to be — so a frozen build that reverted would give the phone a
        # working mode toggle and a cursor that ignores it.
        "the absolute pointer direct-touch mode needs",
        "from remote_agent.transport.control import _NOT_IMPLEMENTED_TYPES as n, _Connection; "
        "from shared.protocol.messages import MsgType; "
        "assert MsgType.INPUT_MOUSE_CLICK not in n, 'input.mouse_click is stubbed again'; "
        "assert MsgType.INPUT_MOUSE_MOVE not in n, 'input.mouse_move is stubbed again'; "
        "assert callable(_Connection._handle_mouse_click); "
        "print('OK')",
    ),
    (
        # The soft reset. Asserted through the PORTABLE contract in platform/base.py plus
        # the Windows override, because "the method exists" and "it releases anything" are
        # different claims and only the second one helps a stuck desktop.
        "the soft reset releases what the desktop is holding",
        "from remote_agent.transport.control import _NOT_IMPLEMENTED_TYPES as n, _Connection; "
        "from remote_agent.platform.base import PlatformController; "
        "from remote_agent.platform.windows import WindowsController; "
        "from shared.protocol.messages import MsgType, SAFE_TYPES; "
        "assert MsgType.INPUT_RESET not in n, 'input.reset is stubbed out'; "
        "assert MsgType.INPUT_RESET in SAFE_TYPES; "
        "assert callable(_Connection._handle_input_reset); "
        "import types; released = []; "
        # The base implementation, run against a stand-in that records what it was asked
        # to release. Unbound-call rather than a subclass so this stays a single -c line.
        "PlatformController.reset_input(types.SimpleNamespace(mouse_up=released.append)); "
        "assert released == ['left', 'right', 'middle'], released; "
        "assert WindowsController.reset_input is not PlatformController.reset_input, "
        "  'Windows must also release the modifier keys'; "
        "print('OK', released)",
    ),
    (
        # Characters, all the way down to the library that presses them. The reported
        # symptom was "typing @ does nothing", and while the cause turned out to be above
        # this layer, a frozen pynput that cannot represent a shifted character would
        # produce the identical report — so the frozen one is asked directly.
        "every printable character can be typed by the frozen pynput",
        "from pynput.keyboard import KeyCode; "
        "from shared.protocol.messages import normalize_key; "
        "sample = \"@#$%&*()_-+=[]{};:'\\\"\\\\|/<>?~`!^,.0123456789\"; "
        "bad = [c for c in sample if KeyCode.from_char(c)._parameters(True) is None]; "
        "assert not bad, bad; "
        "unroutable = [c for c in sample if normalize_key(c) != c]; "
        "assert not unroutable, f'the key vocabulary rejects: {unroutable}'; "
        "print('OK', len(sample), 'characters')",
    ),
    (
        # Without this a phone can never come back to a still-running agent, which is the
        # whole point of the address book on the other side.
        "a paired phone can reconnect without a new QR",
        "from remote_agent.security.pairing import ResumeManager; "
        "m = ResumeManager(ttl_s=60); t = m.issue(1); "
        "assert m.consume(t) == 1, 'a fresh token was refused'; "
        "assert m.consume(t) is None, 'a spent token was accepted twice'; "
        "print('OK')",
    ),
    (
        # The address has to be copyable off the laptop, not only scannable.
        "the Pairing tab shows a copyable address",
        "import tkinter as tk; "
        "from remote_agent.desktop.app import NebulaWindow; "
        "from remote_agent.desktop.bridge import UiBridge; "
        "root = tk.Tk(); root.withdraw(); "
        "w = NebulaWindow(UiBridge(), root=root, start_hidden=True, reduced_motion=True, "
        "  config={'ollama': {'model_fast': 'a', 'model_planner': 'b'}, "
        "          'stt': {'model': 'tiny'}, 'media': {'quality': 60, 'fps': 15}}); "
        "w._on_status({'state': 'waiting', 'tunnel_url': 'https://probe.trycloudflare.com'}); "
        "assert w._pairing_url_var.get() == 'https://probe.trycloudflare.com', "
        "  w._pairing_url_var.get(); "
        "assert str(w._pairing_url_entry.cget('state')) == 'readonly'; "
        "print('OK')",
    ),
    (
        "the agent can be stopped and restarted",
        "from remote_agent.desktop.runner import DesktopRunner, _describe; "
        "need = ('start_agent', 'stop_agent', 'restart_agent', 'retry_tunnel_now', "
        "        'attach_tunnel'); "
        "missing = [n for n in need if not callable(getattr(DesktopRunner, n, None))]; "
        "assert not missing, f'missing: {missing}'; "
        "assert _describe(RuntimeError('x')) == 'RuntimeError: x'; "
        "print('OK', len(need), 'controls')",
    ),
    (
        "a dead tunnel restarts the tunnel, not the agent",
        "from remote_agent.transport.tunnel_supervisor import TunnelSupervisor; "
        "from remote_agent.transport.tunnel import TunnelControl, Tunnel; "
        "assert callable(TunnelSupervisor.restart) and callable(TunnelSupervisor.retry_now); "
        "assert callable(Tunnel.wait_closed); "
        "assert callable(TunnelControl.wait_backoff); "
        "print('OK')",
    ),
    (
        "the rate-limit guidance is current",
        # Pinned because the OLD message ("waiting a few minutes typically resolves it")
        # was actively misleading on this machine, and a stale exe would still say it.
        "from remote_agent.transport.tunnel import _TRANSIENT_TIMEOUT_HINT as h; "
        "low = h.lower(); "
        "assert 'switching wi-fi' in low or 'switching networks' in low, low[:120]; "
        "assert 'retry now' in low; "
        "print('OK')",
    ),
    (
        "a crash reports its real cause",
        # The old build said only "the agent stopped — see Activity", and the Activity
        # tab could not show the traceback either.
        # Every check runs as a semicolon-joined one-liner, so there is no try/except
        # available to produce a raised exception. The traceback is therefore built
        # directly — which exercises the same formatting path in `UiLogHandler.emit`,
        # since that is what receives `exc_info` either way.
        # No source-level assertion here: a frozen build ships no source, so
        # `inspect.getsource` has nothing to read and stalls. That the runner no longer
        # posts a fixed string is pinned in tests/test_desktop_lifecycle.py. What only
        # the binary can answer is whether the traceback survives the bridge, which is
        # where it was being dropped.
        "import logging, sys, types; "
        "from remote_agent.desktop.bridge import UiBridge, UiLogHandler; "
        "b = UiBridge(); h = UiLogHandler(b); "
        "log = logging.getLogger('frozen-check'); log.addHandler(h); log.propagate = False; "
        "log.setLevel(logging.INFO); "
        "frame = sys._getframe(); "
        "err = ValueError('distinctive'); "
        "err.__traceback__ = types.TracebackType(None, frame, frame.f_lasti, frame.f_lineno); "
        "log.error('stopped', exc_info=err); "
        "blob = chr(10).join(e.data.get('message','') for e in b.drain(500)); "
        "assert 'Traceback' in blob, 'the traceback was dropped: ' + blob[:200]; "
        "assert 'distinctive' in blob, blob[:200]; "
        "print('OK')",
    ),
    (
        "playwright",
        "import playwright; from playwright.async_api import async_playwright; print('OK')",
    ),
]

#: Files that must ship with the exe. Not importable, so nothing else would catch them.
#: PyInstaller 6 puts collected data under `_internal/` rather than beside the exe, which
#: is why these are not top-level paths — an earlier version of this list looked in the
#: wrong place and reported three perfectly-present files as missing.
CONTENTS = "_internal"
REQUIRED_FILES = [
    (f"{CONTENTS}/config.toml", "the base settings template, read via paths.bundled_file"),
    (f"{CONTENTS}/bin/cloudflared.exe",
     "no tunnel without it — the phone can never reach the agent"),
    (f"{CONTENTS}/bin/ffmpeg.exe", "faster-whisper's audio decoding fallback"),
]


def run_check(exe: Path, name: str, snippet: str, timeout: float = 120) -> tuple[bool, str]:
    """Run one snippet inside the frozen exe's interpreter."""
    try:
        result = subprocess.run(
            [str(exe), "--run-python", snippet],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout:.0f}s"
    output = (result.stdout or "").strip()
    if result.returncode == 0 and "OK" in output:
        return True, output.splitlines()[-1]
    detail = (result.stderr or output or "no output").strip().splitlines()
    return False, detail[-1] if detail else "failed with no output"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", type=Path, default=DEFAULT_DIST,
                        help="the PyInstaller output folder")
    args = parser.parse_args()

    exe = args.dist / "Nebula.exe"
    if not exe.exists():
        print(f"No frozen build at {exe}.")
        print("Build it first: .venv\\Scripts\\python.exe -m PyInstaller "
              "..\\installer\\nebula.spec --noconfirm")
        return 1

    print(f"Verifying {exe}\n")
    failures: list[str] = []

    print("Files that must ship alongside the exe:")
    for relative, why in REQUIRED_FILES:
        path = args.dist / relative
        # A zero-byte file is a real, observed state on this project: antivirus
        # quarantined cloudflared.exe down to nothing and the "file exists" check passed.
        ok = path.exists() and path.stat().st_size > 1024
        size = f"{path.stat().st_size:,}b" if path.exists() else "missing"
        print(f"  [{'ok' if ok else 'MISSING'}] {relative:<24} {size:>14}  — {why}")
        if not ok:
            failures.append(relative)

    print("\nNative dependencies, imported inside the frozen exe:")
    for name, snippet in CHECKS:
        ok, detail = run_check(exe, name, snippet)
        print(f"  [{'ok' if ok else 'FAIL'}] {name:<34} {detail[:80]}")
        if not ok:
            failures.append(name)

    print()
    if failures:
        print(f"{len(failures)} problem(s): {', '.join(failures)}")
        print("Do not ship this build. Add the missing package to installer/nebula.spec "
              "(`take(...)` for anything with compiled parts or data files) and rebuild.")
        return 1
    print("The frozen build has everything it needs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
