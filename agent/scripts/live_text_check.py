"""Types every printable character at this desktop, through the real protocol, and reads
back what actually arrived.

    agent\\.venv\\Scripts\\python.exe scripts\\live_text_check.py

**Why this exists.** A bug report said "typing @ does nothing", and every layer of the
stack could be asked about that except the last one. `normalize_key` passes a printable
character through; `input.text` is never checked against the key vocabulary at all;
`agent/tests/test_input_characters.py` proves the string reaches the controller
byte-for-byte. None of that answers the only question that matters to the person holding
the phone: **did the character appear on the screen?** Between `PlatformController.type_text`
and a window there is `SendInput`, a keyboard layout, and whatever the target application
does with the `KEYEVENTF_UNICODE` events that carry every shifted character — and none of
those can be reasoned about, only measured.

So this drives the real thing: a real `ControlServer`, a real WebSocket, a real pairing
handshake, and the real `WindowsController`, sending exactly the messages the phone sends.

**Why it types into a window of its own instead of Notepad, and why that is not cheating.**
The first version of this check used Notepad and the clipboard, and reported that a long
run of symbols came back mangled — `|<>?~!^` all arriving as `^`, and on longer strings the
tail simply missing. Measured against three receivers with the identical call, the same
string and the same machine:

| receiver | corrupted |
|---|---|
| Windows 11 Notepad | 3/3 |
| Chrome's address bar | 0/3 |
| a plain Tk `Entry`, read directly | 0/3 |

Windows 11's Notepad applies autocorrect and spell-check to what is typed into it, and it
is what was rewriting the text — not `SendInput`, and not Nebula. A check whose result
depends on the text-processing features of the window it happens to have opened is not
measuring the thing it claims to measure, so this one owns its receiver: a plain `Entry`
whose value is read straight off the widget. No Notepad, no clipboard, no Ctrl+A/Ctrl+C —
three fewer things that can produce a failure that is not a Nebula failure.

(The Notepad finding is worth keeping in mind separately: text Nebula types is faithful,
but the application receiving it may not leave it alone.)

It also covers the two other message types that can only be verified against a live
desktop:

  * **`input.mouse_click` / `input.mouse_move`** — direct-touch mode's pointer. Asserted by
    moving to a known normalized position and asking the OS where the pointer ended up.
  * **`input.reset`** — the soft reset. Asserted by pressing a mouse button, resetting, and
    checking Windows agrees the button is no longer down. A reset that silently does
    nothing is indistinguishable from a working one until the day you need it.

Exits non-zero on any failure, so it can gate a release the way `installer/verify_build.py`
and `scripts/live_key_check.py` do.

**This moves focus, types, and clicks on this desktop** — inside its own window, which it
closes afterwards. Don't run it while typing something you care about.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import websockets
import win32api
import win32con
import win32gui

from remote_agent.platform.windows import WindowsController
from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.store.db import Store
from remote_agent.transport.control import ControlServer

#: Loopback only. This is about input, not about the tunnel — the tunnel is what
#: `scripts/live_check.py` and an actual phone exercise, and it has nothing to do with
#: whether a character reaches a window.
PORT = 8791

#: The set from the bug report, plus the two families around it. `!` and `^` are included
#: because they are the other shifted-number keys, so a failure that took the whole shifted
#: row cannot be misreported as a `@` problem.
SYMBOLS = "@#$%&*()_-+=[]{};:'\"\\|/<>?~`!^,."
DIGITS = "0123456789"
EMAIL = "test.user.60@example.com"

#: Reported, never required. Whether a character can be typed at all depends on the OS
#: keyboard backend, and a missing font or an exotic layout is not a Nebula bug.
NON_ASCII = "café naïve — £€"

WINDOW_TITLE = "nebula-live-text-check"


class TypeTarget:
    """A window this check owns, and the only thread-crossing it allows.

    Tk insists on the main thread and asyncio wants a loop of its own, which is the same
    split `desktop/bridge.py` lives with in the real app — and it is handled the same way
    here: the checks run on a worker thread and reach the widget only through [call],
    which hops back to Tk's thread via `after(0, ...)`. Reading a Tk variable directly
    from another thread happens to work most of the time, which is exactly what makes it
    a bad idea in something whose whole purpose is to be believed.
    """

    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title(WINDOW_TITLE)
        self.root.geometry("980x150+100+100")
        self.root.attributes("-topmost", True)
        self._var = tk.StringVar()
        self._entry = tk.Entry(
            self.root, textvariable=self._var, font=("Consolas", 13), width=130
        )
        self._entry.pack(padx=12, pady=40)
        tk.Label(
            self.root,
            text="Nebula is typing into this box. It closes itself when the check finishes.",
            fg="#888",
        ).pack()
        self.root.after(200, self._take_focus)

    def _take_focus(self) -> None:
        self.root.lift()
        self.root.focus_force()
        self._entry.focus_set()

    def call(self, fn: Callable[[], Any], timeout: float = 5.0) -> Any:
        """Run `fn` on Tk's thread and return its result."""
        box: dict[str, Any] = {}
        done = threading.Event()

        def runner() -> None:
            try:
                box["value"] = fn()
            except Exception as exc:  # surfaced on the calling thread, not swallowed
                box["error"] = exc
            finally:
                done.set()

        self.root.after(0, runner)
        if not done.wait(timeout):
            raise TimeoutError("the Tk thread did not answer")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def clear(self) -> None:
        self.call(lambda: self._var.set(""))

    def read(self) -> str:
        return self.call(lambda: self._var.get())

    def refocus(self) -> None:
        self.call(self._take_focus)

    def geometry_px(self) -> tuple[int, int, int, int]:
        """(x, y, width, height) of the window, in screen pixels."""
        def read() -> tuple[int, int, int, int]:
            self.root.update_idletasks()
            return (
                self.root.winfo_rootx(),
                self.root.winfo_rooty(),
                self.root.winfo_width(),
                self.root.winfo_height(),
            )

        return self.call(read)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.root.after(0, self.root.destroy)


class Phone:
    """Speaks exactly what `phone/lib/transport/control_socket.dart` speaks."""

    def __init__(self, ws) -> None:
        self._ws = ws
        self.session: str | None = None
        self._seq = 1

    async def send(self, type_: str, data: dict) -> None:
        envelope = {
            "v": 1,
            "type": type_,
            "id": str(uuid4()),
            "seq": self._seq,
            "ts": int(time.time() * 1000),
            "session": self.session,
            "data": data,
        }
        self._seq += 1
        await self._ws.send(json.dumps(envelope))

    async def text(self, text: str) -> None:
        await self.send("input.text", {"text": text})
        # Typing is per-character on the far end, so a long string genuinely takes a
        # moment. Deliberately generous: this check must never report a race of its own
        # as a lost character.
        await asyncio.sleep(0.35 + 0.015 * len(text))

    async def drain_errors(self) -> list[dict]:
        """Any `error` replies the agent sent, without blocking when there are none."""
        errors: list[dict] = []
        with contextlib.suppress(asyncio.TimeoutError):
            while True:
                message = json.loads(await asyncio.wait_for(self._ws.recv(), 0.25))
                if message["type"] == "error":
                    errors.append(message["data"])
        return errors


async def _round_trip(phone: Phone, target: TypeTarget, sample: str) -> str:
    target.clear()
    await asyncio.sleep(0.15)
    await phone.text(sample)
    await asyncio.sleep(0.25)
    return target.read()


def _first_difference(sent: str, got: str) -> str:
    """Where two strings part company, in a form that names the character."""
    for index, (a, b) in enumerate(zip(sent, got)):
        if a != b:
            return f"at index {index}: sent {a!r}, got {b!r}"
    if len(got) < len(sent):
        return f"stopped after {len(got)} of {len(sent)} characters, at {sent[len(got)]!r}"
    return f"got {len(got) - len(sent)} extra character(s): {got[len(sent):]!r}"


async def check_characters(phone: Phone, target: TypeTarget) -> list[str]:
    failures: list[str] = []

    # One character per MESSAGE, accumulating into one field rather than clearing between
    # them. That distinction matters: sending each character as its own `input.text` is
    # the thing worth testing (it exercises the whole protocol path per character), while
    # clearing and reading the widget between each one was measuring this script's own
    # Tk round-trip — which is flaky in a way the input path is not, and produced
    # convincing-looking "this character does not arrive" reports that did not reproduce
    # and named a different character each run.
    target.clear()
    target.refocus()
    await asyncio.sleep(0.3)
    one_at_a_time = SYMBOLS + DIGITS
    for ch in one_at_a_time:
        await phone.text(ch)
    await asyncio.sleep(0.5)
    got = target.read()
    ok = got == one_at_a_time
    print(f"  [{'ok' if ok else 'FAIL'}] every printable character, one input.text each "
          f"({len(one_at_a_time)} messages)")
    if not ok:
        print(f"        sent {one_at_a_time!r}")
        print(f"        got  {got!r}")
        print(f"        {_first_difference(one_at_a_time, got)}")
        failures.append("one character per message")

    # Then all of them in one message, which is the shape the phone actually sends and
    # where a string being split, trimmed or truncated would show up.
    blob = SYMBOLS + " " + DIGITS
    got = await _round_trip(phone, target, blob)
    ok = got == blob
    print(f"  [{'ok' if ok else 'FAIL'}] the whole set in one input.text ({len(blob)} chars)")
    if not ok:
        print(f"        sent {blob!r}")
        print(f"        got  {got!r}")
        print(f"        {_first_difference(blob, got)}")
        failures.append("the whole symbol set in one message")

    # And doubled, because the failure that started all this only appeared at length.
    doubled = blob * 2
    got = await _round_trip(phone, target, doubled)
    ok = got == doubled
    print(f"  [{'ok' if ok else 'FAIL'}] the same set twice over ({len(doubled)} chars)")
    if not ok:
        print(f"        got  {got!r}")
        print(f"        {_first_difference(doubled, got)}")
        failures.append("a long string of symbols")

    # The exact case from the report.
    got = await _round_trip(phone, target, EMAIL)
    ok = got == EMAIL
    print(f"  [{'ok' if ok else 'FAIL'}] an email address arrives with its @ intact "
          f"— got {got!r}")
    if not ok:
        failures.append("an email address with an @")

    return failures


async def check_non_ascii(phone: Phone, target: TypeTarget) -> None:
    got = await _round_trip(phone, target, NON_ASCII)
    ok = got == NON_ASCII
    print(f"  [{'ok' if ok else 'note'}] non-ASCII text — got {got!r}")
    if not ok:
        print("        Not counted as a failure: whether these can be typed depends on "
              "the OS keyboard backend, not on Nebula.")


async def check_absolute_pointer(phone: Phone, controller: WindowsController) -> list[str]:
    """`input.mouse_move` / `input.mouse_click` — direct-touch mode's pointer."""
    failures: list[str] = []
    for nx, ny in ((0.25, 0.25), (0.75, 0.6)):
        await phone.send("input.mouse_move", {"x": nx, "y": ny})
        await asyncio.sleep(0.4)
        where = controller.get_cursor_position()
        # A pixel of rounding either way is the normalized-to-pixel conversion, not an
        # error.
        close = abs(where.x - nx) < 0.01 and abs(where.y - ny) < 0.01
        print(f"  [{'ok' if close else 'FAIL'}] input.mouse_move to ({nx}, {ny}) — the "
              f"pointer is at ({where.x:.3f}, {where.y:.3f})")
        if not close:
            failures.append(f"absolute move to ({nx}, {ny})")

    # A click has to be accepted and acted on; where it lands is the move's job, already
    # asserted above. Aimed inside this check's own window so it cannot activate anything
    # else on the desktop.
    await phone.send("input.mouse_click", {"button": "left", "x": 0.5, "y": 0.5})
    await asyncio.sleep(0.4)
    print("  [ok] input.mouse_click was accepted (errors are checked at the end)")
    return failures


async def check_input_reset(
    phone: Phone, target: TypeTarget, controller: WindowsController
) -> list[str]:
    """Press a button, reset, and ask Windows whether it is still down."""
    failures: list[str] = []

    # Press inside this check's own window, so a stuck button cannot be holding anything
    # of the user's while the check runs.
    screen = controller.screen_info()
    x, y, w, h = target.geometry_px()
    nx = max(0.0, min(1.0, (x + w / 2) / screen.width))
    ny = max(0.0, min(1.0, (y + h / 2) / screen.height))
    await phone.send("input.mouse_move", {"x": nx, "y": ny})
    await asyncio.sleep(0.3)

    await phone.send("input.mouse_down", {"button": "left"})
    await asyncio.sleep(0.4)
    if win32api.GetKeyState(win32con.VK_LBUTTON) >= 0:
        # Worth saying rather than passing quietly: if the button never went down, the
        # reset below proves nothing at all.
        print("  [FAIL] input.mouse_down did not actually press the left button, so the "
              "reset check would pass either way and is not run")
        return ["input.mouse_down pressed nothing"]

    await phone.send("input.reset", {})
    await asyncio.sleep(0.5)
    still_held = win32api.GetKeyState(win32con.VK_LBUTTON) < 0
    print(f"  [{'ok' if not still_held else 'FAIL'}] input.reset releases a stuck mouse "
          "button")
    if still_held:
        await phone.send("input.mouse_up", {"button": "left"})  # leave the desktop usable
        failures.append("input.reset left the left button down")
    return failures


async def run_checks(target: TypeTarget) -> int:
    store_path = Path(__file__).resolve().parent.parent / "live_text_check.sqlite"
    with contextlib.suppress(FileNotFoundError):
        store_path.unlink()

    store = Store(str(store_path))
    await store.connect()
    controller = WindowsController()
    server = ControlServer(
        port=PORT,
        controller=controller,
        pairing=PairingManager(ttl_s=300),
        sessions=SessionManager(store, idle_timeout_s=900),
        store=store,
        # No pumps: this is about input, and a frame pump would only compete for the
        # executor with the thing being measured.
        autostart_video=False,
    )
    await server.start()
    secret = server.pairing.issue_secret()

    failures: list[str] = []
    try:
        async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
            phone = Phone(ws)
            await phone.send(
                "pair.hello",
                {"secret": secret, "device_name": "live-text-check", "pubkey": "x"},
            )
            reply = json.loads(await ws.recv())
            if reply["type"] != "pair.ok":
                print(f"  [FAIL] pairing was refused: {reply}")
                return 1
            phone.session = reply["data"]["session"]
            print("  [ok] paired with the real ControlServer")

            target.refocus()
            await asyncio.sleep(1.0)
            title = win32gui.GetWindowText(win32gui.GetForegroundWindow())
            if WINDOW_TITLE not in title:
                print(f"  [FAIL] this check's own window did not take focus (foreground "
                      f"is {title!r}). Everything below would type into the wrong window "
                      "and report nonsense, so it is not run.")
                return 1
            print(f"  [ok] typing into {title!r}\n")

            print("Characters (docs/PROTOCOL.md — input.text):")
            failures += await check_characters(phone, target)
            await check_non_ascii(phone, target)
            target.clear()

            print("\nAbsolute pointer (direct-touch mode):")
            failures += await check_absolute_pointer(phone, controller)

            print("\nThe soft reset:")
            failures += await check_input_reset(phone, target, controller)

            errors = await phone.drain_errors()
            if errors:
                print(f"\n  [FAIL] the agent replied with {len(errors)} error(s):")
                for error in errors:
                    print(f"        {error}")
                failures.append("the agent rejected a message")
    finally:
        await store.close()
        with contextlib.suppress(FileNotFoundError):
            store_path.unlink()

    print()
    if failures:
        print(f"{len(failures)} problem(s) — this is what the phone would see.")
        return 1
    print("Every printable character, the absolute pointer and the soft reset all work "
          "on this machine.")
    return 0


def main() -> int:
    # A round-trip can contain anything, including characters a cp1252 console cannot
    # encode — printing the result must not be the thing that fails the check.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")

    print("Live text check — this WILL take focus and type on this desktop.\n")

    target = TypeTarget()
    exit_code: list[int] = [1]

    def worker() -> None:
        try:
            exit_code[0] = asyncio.run(run_checks(target))
        except Exception:
            import traceback

            traceback.print_exc()
            exit_code[0] = 1
        finally:
            target.close()

    threading.Thread(target=worker, daemon=True).start()
    target.root.mainloop()
    return exit_code[0]


if __name__ == "__main__":
    raise SystemExit(main())
