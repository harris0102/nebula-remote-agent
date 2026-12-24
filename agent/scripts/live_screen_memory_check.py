"""Live end-to-end check of screen understanding and learned memory, on this machine.

Not a unit test — it drives the REAL `WindowsController` against real windows and a real
SQLite store, because everything interesting about these two features is in the parts a
fake controller cannot represent: whether Windows' accessibility layer actually names the
control the user would say, whether the filter's idea of "decorative" matches a real
application's tree, and whether a remembered alias really does skip the expensive rung.

    .venv/Scripts/python.exe scripts/live_screen_memory_check.py

It opens Notepad (a small, predictable, harmless window), reads it, resolves a click
without performing it by default, and exercises the memory commands against a temporary
database. Pass --click to let it actually click, and --keep-db to inspect what was
learned afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from remote_agent.engine import fast_path, intent, screen_context
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.memory import Kind, Memory
from remote_agent.engine.session import SessionContext
from remote_agent.platform.windows import WindowsController
from remote_agent.store.db import Store
from remote_agent.tools import apps as apps_tool


class NoBrowser:
    async def search(self, args):
        raise AssertionError("the browser is not part of this check")


def heading(text: str) -> None:
    print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    return ok


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", default="notepad")
    parser.add_argument("--expect-title", default="Notepad")
    parser.add_argument("--click", action="store_true")
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args()

    controller = WindowsController()
    loop = asyncio.get_running_loop()

    db_path = Path(tempfile.gettempdir()) / f"nebula_livecheck_{int(time.time())}.sqlite"
    store = Store(str(db_path))
    await store.connect()
    memory = Memory(store)
    router = CommandRouter(
        controller=controller, browser=NoBrowser(), store=store,
        session_context=SessionContext(), loop=loop, memory=memory,
    )

    results: list[bool] = []

    # ---------------------------------------------------------------- screen
    heading(f"1. Bring {args.app!r} to the front and read it")
    await loop.run_in_executor(None, controller.launch_app, args.app)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if args.expect_title.lower() in controller.foreground_window_title().lower():
            break
        await asyncio.sleep(0.2)
    await asyncio.sleep(1.0)
    title = controller.foreground_window_title()
    print(f"  foreground window: {title!r}")
    # NOT a hard failure. Windows will not let a newly launched app steal the foreground
    # from a full-screen one, so on a machine with (say) a full-screen browser open, the
    # requested app opens BEHIND it. That is a real property of the desktop, not a defect
    # in screen understanding — and reading whatever is actually in front is still a
    # valid exercise of every layer under test. What would be dishonest is reporting a
    # pass for having read a window nobody asked about, so it is called out.
    focused_target = args.expect_title.lower() in title.lower()
    if not focused_target:
        print(
            f"  NOTE: {args.app!r} did not take the foreground (something full-screen is "
            f"in the way). Continuing against the window that IS in front."
        )

    started = time.perf_counter()
    snapshot = await loop.run_in_executor(None, controller.read_screen)
    elapsed_ms = (time.perf_counter() - started) * 1000
    print(f"  enumeration: {elapsed_ms:.0f}ms, {len(snapshot.elements)} raw elements")
    results.append(check("the accessibility layer reported something", bool(snapshot.elements)))

    heading("2. \"what's on my screen\"")
    spoken = "what's on my screen"
    handled = await router.try_handle(spoken)
    print(f"  classified as {intent.classify(spoken).intent.value}")
    print(f"  said: {handled.message}")
    results.append(check("answered without the model", handled is not None and handled.action == "read_screen"))
    results.append(check(
        "named the window that is actually in front",
        title.split(" - ")[0][:20].lower() in handled.message.lower(),
    ))

    heading("3. \"click the <something> button\" — resolution, and the refusal case")
    screen = controller.screen_info()
    filtered = screen_context.filter_elements(
        snapshot.elements, command="click the file button", screen=screen
    )
    block = screen_context.render_for_model(filtered.elements, snapshot.window_title)
    print(f"  filtered to {len(filtered.elements)} elements, "
          f"{screen_context.estimate_tokens(block)} tokens:")
    for line in block.splitlines()[1:]:
        print(f"    {line}")

    nonsense = await router.try_handle("click the xylophone button")
    results.append(check(
        "a control that isn't there is refused, not guessed",
        nonsense is not None and not nonsense.success,
        nonsense.message if nonsense else "",
    ))

    if args.click:
        # Deliberately NOT "the highest-ranked element" — on a video player that is
        # "Dislike this video", and a check that has side effects the user has to undo
        # is a check nobody runs twice. A settings/menu button is the safe universal
        # target: it opens something, which is visible proof the click landed, and
        # Escape puts it back.
        clicked = await router.try_handle("click the settings button")
        results.append(check("clicked a real control", clicked.success, clicked.message))
        await asyncio.sleep(0.6)
        after = await loop.run_in_executor(None, controller.read_screen)
        print(f"  screen after the click: {len(after.elements)} elements "
              f"(was {len(snapshot.elements)}) — a change here is the click landing")
        await loop.run_in_executor(None, controller.key, "esc")
    else:
        print("  (skipping the real click — pass --click to perform it)")

    # ---------------------------------------------------------------- memory
    heading("4. Learn an alias, then resolve by it")
    catalog = await loop.run_in_executor(None, controller.app_catalog)
    print(f"  installed-app catalog: {len(catalog)} entries")

    await memory.learn_alias("my browser thing", "Google Chrome")
    resolved = await memory.resolve_alias("my browser thing")
    results.append(check("alias resolves exactly", resolved == "Google Chrome", str(resolved)))

    listed = await router.try_handle("what have you learned")
    print(f"  said: {listed.message}")
    results.append(check("memory is inspectable by voice", "my browser thing" in listed.message))

    heading("5. Correct a wrong memory entry")
    await memory.learn_alias("my music thing", "Windows Media Player")
    before = await memory.resolve_alias("my music thing")
    await memory.learn_correction("my music thing", "Spotify")
    after = await memory.resolve_alias("my music thing")
    print(f"  before correction: {before!r}   after: {after!r}")
    results.append(check("a correction overrides the inferred alias", after == "Spotify"))

    forgotten = await router.try_handle("forget that my browser thing means Google Chrome")
    print(f"  said: {forgotten.message}")
    results.append(check(
        "forgetting works and sticks",
        forgotten.success and await memory.resolve_alias("my browser thing") is None,
    ))

    heading("6. Stale facts correct themselves")
    await memory.learn_alias("my chat thing", "SomeAppThatIsNotInstalled")
    entry, _ = await apps_tool.resolve_app(
        loop, controller, "my chat thing", memory=memory
    )
    fact = await memory.get(Kind.ALIAS, "my chat thing")
    results.append(check(
        "an alias to an uninstalled app is not resolved and is marked failed",
        entry is None and (fact is None or fact.failures > 0),
    ))

    # ------------------------------------------------------------- fast path
    heading("7. \"close\" and friends now hit the fast path")
    for said in ("close", "Close.", "closing", "close the window", "click", "refresh", "copy"):
        result = fast_path.match(said)
        name = result.action.name if result.matched else None
        classification = intent.classify(said)
        print(f"  {said!r:22} -> fast_path={name or 'NO MATCH':14} intent={classification.intent.value}")
        results.append(check(f"{said!r} is claimed without the model", result.matched))

    await store.close()
    if not args.keep_db:
        db_path.unlink(missing_ok=True)
    else:
        print(f"\n  learned-memory database kept at {db_path}")

    heading("SUMMARY")
    passed = sum(1 for r in results if r)
    print(f"  {passed}/{len(results)} checks passed")
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    asyncio.run(main())
