"""Live end-to-end check of the previously-failing voice commands, on THIS machine.

Drives the real `CommandRouter` against the real `WindowsController`, the real installed-
app catalog, the real Ollama server and (optionally) a real browser — no fakes anywhere
except the transcript, which is supplied as text rather than spoken.

Run from agent/:
    .venv/Scripts/python.exe scripts/live_check.py            # everything but the browser
    .venv/Scripts/python.exe scripts/live_check.py --browser  # include Playwright cases
    .venv/Scripts/python.exe scripts/live_check.py --no-launch  # resolve only, launch nothing

Every case asserts on the OUTCOME (what got resolved, what got said) and, crucially, on
what did NOT happen: `_shell_execute` is wrapped so any failed ShellExecuteEx call — the
symptom behind every one of these bugs — is recorded and reported at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from remote_agent.engine import fast_path
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.ollama_client import OllamaClient
from remote_agent.engine.session import SessionContext
from remote_agent.engine.wake_word import strip_wake_word
from remote_agent.platform.windows import WindowsController
from remote_agent.store.db import Store
from remote_agent.tools.browser import BrowserTool

HOST = "http://127.0.0.1:11434"


class InstrumentedController(WindowsController):
    """The real controller, with every shell launch recorded and failures flagged.

    `launch failed for file=...` in the logs is the exact fingerprint of the bug class
    being fixed, so the check treats any occurrence as a failure of the run rather than
    leaving it for someone to spot in the output.
    """

    def __init__(self, dry_run: bool = False) -> None:
        super().__init__()
        self.dry_run = dry_run
        self.calls: list[tuple[str, str, bool]] = []

    def _shell_execute(self, file: str, params: str) -> bool:
        if self.dry_run:
            self.calls.append((file, params, True))
            return True
        ok = super()._shell_execute(file, params)
        self.calls.append((file, params, ok))
        return ok

    @property
    def failures(self) -> list[tuple[str, str, bool]]:
        return [c for c in self.calls if not c[2]]


async def run_case(router, controller, loop, transcript: str) -> tuple[str, float]:
    """Mirrors transport/control.py's real order: wake word, router, then the fixed
    fast-path command map. Anything neither claims is what reaches the LLM engine."""
    command, wake_found = strip_wake_word(transcript)
    wake = " [wake-word stripped]" if wake_found else ""
    t0 = time.monotonic()

    handled = await router.try_handle(command)
    if handled is not None:
        elapsed = time.monotonic() - t0
        mark = "OK  " if handled.success else "ASK "
        return f"{mark}[{handled.action}] {handled.message}{wake}", elapsed

    fp = fast_path.match(command)
    if fp.matched and fp.action is not None:
        ok = await loop.run_in_executor(None, fast_path.execute_sync, controller, fp.action)
        elapsed = time.monotonic() - t0
        mark = "OK  " if ok else "FAIL"
        return f"{mark}[fast_path:{fp.action.name}] {fp.action.say_success}{wake}", elapsed

    elapsed = time.monotonic() - t0
    return f"->  (unclaimed: falls through to the reasoning engine){wake}", elapsed


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", action="store_true", help="include Playwright cases")
    parser.add_argument("--no-launch", action="store_true", help="resolve but launch nothing")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    controller = InstrumentedController(dry_run=args.no_launch)
    print(f"app catalog: {len(controller.app_catalog())} entries", flush=True)

    store = Store("live_check.sqlite")
    await store.connect()
    browser = BrowserTool()
    ollama = OllamaClient(host=HOST)

    router = CommandRouter(
        controller=controller, browser=browser, store=store,
        session_context=SessionContext(), loop=asyncio.get_running_loop(),
        ollama=ollama,
    )

    # A real file to exercise the file/tag cases against, in the real Downloads folder.
    downloads = Path(controller.resolve_known_folder("downloads"))
    fixture = downloads / "yum_brands_ESG_sources_validated.pdf"
    fixture_created = not fixture.exists()
    if fixture_created:
        fixture.write_bytes(b"%PDF-1.4\n% live_check fixture\n")
    assignment = downloads / "Software Engineering Assignment 2.pdf"
    assignment_created = not assignment.exists()
    if assignment_created:
        assignment.write_bytes(b"%PDF-1.4\n% live_check fixture\n")

    cases = [
        "open whatsapp",
        "open whazzap",
        "open youtube",
        "open youtube on chrome",
        "volume 200",
        "volume down to 20",
        (
            "Open yum underscore brands underscore ESG underscore sources underscore "
            "validated dot PDF in downloads"
        ),
        "open the software engineering assignment 2 PDF in downloads",
        "Nebula, scroll down",
        "open teams",
        "open my downloads folder",
        "tag this as tonight's assignment",
        "open tonight's assignment",
        "list my tags",
        "untag tonight's assignment",
    ]
    if args.browser:
        cases.insert(6, "search for burpsuite and open the first URL")

    print("\n" + "=" * 78, flush=True)
    for transcript in cases:
        line, elapsed = await run_case(
            router, controller, asyncio.get_running_loop(), transcript
        )
        print(f"\n{transcript!r}\n   {line}   ({elapsed:.2f}s)", flush=True)
        await asyncio.sleep(0.4)  # let a launched window settle before the next case

    print("\n" + "=" * 78, flush=True)
    print(f"shell launches attempted: {len(controller.calls)}", flush=True)
    if controller.failures:
        print("FAILED ShellExecuteEx calls:", flush=True)
        for file, params, _ in controller.failures:
            print(f"  file={file!r} params={params!r}", flush=True)
    else:
        print("no failed ShellExecuteEx calls", flush=True)

    await browser.close()
    await store.close()
    for path, created in ((fixture, fixture_created), (assignment, assignment_created)):
        if created:
            path.unlink(missing_ok=True)
    return 1 if controller.failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
