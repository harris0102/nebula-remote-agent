"""Live end-to-end check of everything this release fixed, on this machine.

    .venv/Scripts/python.exe scripts/live_final_check.py

Not a unit test: it drives the REAL `WindowsController` against the real desktop, the real
drive letters, the real app catalog and a real SQLite store. Everything here is a thing
that unit tests cannot honestly answer — whether "open this pc" really opens This PC on
this Windows build, whether the drive labels this machine has are what the resolver
thinks, whether the five regressed commands really reach a keystroke.

Nothing here is destructive. It opens Explorer windows and a Settings page, changes the
volume, and writes to a temporary database. It never sends a message and never touches
the user's real memory store.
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

from remote_agent.engine import facts as facts_module
from remote_agent.engine import fast_path, shell_targets
from remote_agent.engine import memory as memory_module
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.memory import Evidence, Kind, Memory
from remote_agent.engine.session import SessionContext
from remote_agent.platform.windows import WindowsController
from remote_agent.store.db import Store

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return ok


def info(text: str) -> None:
    print(f"  -> {text}")


class NoBrowser:
    async def search(self, args):
        raise AssertionError("the browser is not part of this check")

    async def open_result(self, args):
        raise AssertionError("the browser is not part of this check")


# ---------------------------------------------------------------------------


async def check_shell_targets(router: CommandRouter, controller, *, open_windows: bool):
    print("\n=== Shell locations and drives (Fix 1.2) ===")
    drives = controller.list_drives()
    info(f"drives on this machine: {', '.join(d.display() for d in drives)}")
    check("drives are enumerated live", bool(drives), f"{len(drives)} found")

    # Classification is deterministic and safe to check without opening anything.
    for phrase, expected in (
        ("open this pc", "this_pc"),
        ("open my pc", "this_pc"),
        ("this pc", "this_pc"),
        ("open the recycle bin", "recycle_bin"),
        ("open task manager", "task_manager"),
        ("open bluetooth settings", "settings_bluetooth"),
        ("open disk management", "disk_management"),
    ):
        from remote_agent.engine import intent as intent_module

        classification = intent_module.classify(phrase)
        target = str(classification.get("target", ""))
        location = shell_targets.classify(target)
        check(f"{phrase!r} classifies as a shell location",
              location is not None and location.value == expected,
              f"{location.value if location else None}")

    # Drives, against the letters this machine really has.
    letters = {d.letter for d in drives}
    for phrase in ("local disk E", "drive F", "new volume E", "the C drive"):
        letter = shell_targets.parse_drive_phrase(phrase).letter
        resolution = shell_targets.resolve_drive(phrase, drives)
        expected = letter in letters
        check(f"{phrase!r} resolves to a real drive" if expected
              else f"{phrase!r} is refused honestly",
              resolution.resolved == expected,
              f"{resolution.drive.display() if resolution.drive else resolution.detail}")

    # This machine has two volumes labelled "New Volume", so a bare label must ASK.
    duplicates = [d for d in drives if d.label.lower() == "new volume"]
    if len(duplicates) > 1:
        resolution = shell_targets.resolve_drive("new volume", drives)
        check("an ambiguous drive label asks instead of guessing",
              resolution.outcome is shell_targets.DriveOutcome.AMBIGUOUS,
              shell_targets.drive_question(resolution))

    # The old bug: these must NOT reach the app resolver.
    for phrase in ("open this pc", "open local disk f"):
        handled = await router.try_handle(phrase) if open_windows else None
        if handled is not None:
            check(f"{phrase!r} is handled as a location, not an app",
                  handled.action == "open_location", f"action={handled.action}")
            info(f"   said: {handled.message}")

    if open_windows:
        handled = await router.try_handle("open local disk E")
        check("'open local disk E' opened a real drive",
              handled is not None and handled.success,
              handled.message if handled else "not claimed")


async def check_regressed_commands(controller, *, execute: bool):
    print("\n=== The five regressed commands (Fix 1.5) ===")
    for said, expected in (
        ("Close", "close_window"),
        ("Close.", "close_window"),
        ("Maximize", "maximize_window"),
        ("Scroll down.", "scroll_down"),
        ("Go back.", "go_back"),
    ):
        result = fast_path.match(said)
        check(f"{said!r} reaches the fast path",
              result.matched and result.action.name == expected,
              result.action.name if result.action else "no match")

    if execute:
        # Only the harmless ones are actually executed live — "Close" would close whatever
        # window happens to be focused, which during a test run is this terminal.
        info("executing the two harmless ones against the real desktop")
        for said in ("Scroll down.", "Go back."):
            action = fast_path.match(said).action
            ok = fast_path.execute_sync(controller, action)
            check(f"{said!r} actually executed", ok, action.name)


async def check_facts_file(controller, store: Store):
    print("\n=== The facts file beats a fuzzy guess (Fix 1.3) ===")
    memory = Memory(store)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / facts_module.FILENAME
        check("a starter file is created", facts_module.write_starter(path))

        # A deliberately WRONG fact, so "the file won" is unambiguous: nothing else in
        # the system would ever produce this answer.
        path.write_text(
            "[aliases]\n"
            "chrome = Notepad\n"
            "jotter = my WhatsApp self-chat\n"
            "[drives]\n"
            "F = projects drive\n",
            encoding="utf-8",
        )
        report = await facts_module.load(memory, path, create=False)
        check("the file loads", report.loaded == 3, report.summary())
        check("a hand-written alias is applied at once",
              await memory.resolve_alias("chrome") == "Notepad")

        # Now let the agent try to learn the truth, repeatedly. The file must win.
        for _ in range(memory_module.PROMOTION_SIGHTINGS + 2):
            memory.begin_command(confidence=0.95)
            await memory.learn_alias("chrome", "Google Chrome")
        check("a guess cannot override a hand-written fact",
              await memory.resolve_alias("chrome") == "Notepad",
              f"resolved to {await memory.resolve_alias('chrome')!r}")

        fact = await memory.get(Kind.ALIAS, "chrome")
        check("and it is recorded as coming from the file",
              fact is not None and fact.evidence is Evidence.FACTS_FILE)


async def check_learning(store: Store, controller):
    print("\n=== Memory no longer poisons itself (Fix 1.1) ===")
    memory = Memory(store)
    catalog = controller.app_catalog()
    names = {entry.name for entry in catalog}
    info(f"real catalog: {len(catalog)} apps")

    # The exact pairs from the log, against the real catalog if those apps are installed.
    for spoken, resolved in (
        ("local disk f", "Local Security Policy"),
        ("all the local deaths", "MiniTool Partition Wizard"),
    ):
        present = resolved in names
        check(f"{spoken!r} -> {resolved!r} is refused"
              + ("" if present else " (app not installed here, guard checked directly)"),
              not memory_module.supports_alias(spoken, resolved))

    # A legitimate alias still learns, after enough consistent sightings.
    for index in range(memory_module.PROMOTION_SIGHTINGS):
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("whazzap", "WhatsApp")
        if index < memory_module.PROMOTION_SIGHTINGS - 1:
            check(f"after {index + 1} sighting(s) it is still provisional",
                  await memory.resolve_alias("whazzap") is None)
    check("after enough consistent sightings it is believed",
          await memory.resolve_alias("whazzap") == "WhatsApp")

    # And a rephrase takes it back.
    memory.begin_command(confidence=0.95)
    await memory.learn_alias("chrom", "Google Chrome")
    memory.begin_command(confidence=0.95)
    removed = await memory.retract_last_command("rephrased")
    check("a rephrase retracts what the last command taught", removed == 1)


async def check_transcription():
    print("\n=== Long-utterance transcription (Fix 1.4) ===")
    from remote_agent.stt.whisper import Transcriber

    corpus = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "audio" / "bench"
    transcriber = Transcriber()
    for name, expect_model in (("open_chrome", "tiny"), ("long_send_file", "base")):
        wav = corpus / f"{name}.wav"
        if not wav.exists():
            check(f"{name}.wav exists", False, "run scripts/make_bench_audio.ps1")
            continue
        audio = wav.read_bytes()
        size, duration = transcriber._model_for(audio)
        check(f"a {duration:.1f}s utterance routes to {expect_model!r}",
              size == expect_model, f"chose {size!r}")

    started = time.monotonic()
    result = transcriber.transcribe_sync((corpus / "long_send_file.wav").read_bytes())
    info(f"transcribed in {time.monotonic() - started:.2f}s using {result.model!r}: "
         f"{result.text!r}")
    check("the long utterance transcribes with a confidence score",
          result.confidence is not None, f"{result.confidence:.2f}")


async def check_dns(known_good: str | None):
    """Fix 1.7. Run this again with the VPN CONNECTED — that is the case it exists for.

    The property under test is not "DNS works", it is "the agent asks someone other than
    the OS resolver". With ProtonVPN up, the OS resolver was the VPN's (10.2.0.1) and it
    would not answer for a just-created trycloudflare.com host while `nslookup` against
    1.1.1.1 answered immediately.
    """
    from remote_agent.transport import tunnel

    print("\n=== Tunnel DNS (Fix 1.7) ===")
    loop = asyncio.get_running_loop()
    reachable = []
    for resolver in tunnel._PUBLIC_RESOLVERS:
        answer = await loop.run_in_executor(
            None, tunnel._resolves_via, resolver, "one.one.one.one", 3.0
        )
        info(f"{resolver}: {'answered' if answer else 'no answer' if answer is False else 'UNREACHABLE'}")
        if answer is not None:
            reachable.append(resolver)
    check("at least one public resolver is reachable", bool(reachable),
          "if none are, the agent falls back to the OS resolver — which is the bug")

    check("a name that does not exist is reported as unresolved",
          not await tunnel._resolvable_anywhere(
              "definitely-not-a-real-host-xyz.trycloudflare.com"),
          "otherwise the tunnel wait would pass instantly and always")
    check("a name that does exist resolves",
          await tunnel._resolvable_anywhere("one.one.one.one"))

    if known_good:
        resolved = await tunnel._resolvable_anywhere(known_good)
        check(f"the live tunnel host {known_good} resolves", resolved,
              "pass --tunnel-host with a hostname from a RUNNING agent")


async def check_capture(controller):
    print("\n=== Capture backend (Fix 1.8) ===")
    backend = controller.capture_backend
    info(f"backend: {backend}")
    check("the backend is named, whichever one is in use", bool(backend))
    if "mss" in backend:
        check("...and if it degraded, it says why", "—" in backend, backend)


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--open-windows", action="store_true",
                        help="actually open Explorer/Settings windows")
    parser.add_argument("--execute", action="store_true",
                        help="actually send the harmless keystrokes")
    parser.add_argument("--skip-whisper", action="store_true")
    parser.add_argument("--tunnel-host", default=None,
                        help="a hostname printed by a running agent, to resolve for real")
    args = parser.parse_args()

    controller = WindowsController()
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(Path(tmp) / "live.sqlite"))
        await store.connect()
        await store.add_pairing("live-check", "pk")
        router = CommandRouter(
            controller=controller, browser=NoBrowser(), store=store,
            session_context=SessionContext(), loop=asyncio.get_running_loop(),
            memory=Memory(store), pairing_id=1,
        )

        await check_shell_targets(router, controller, open_windows=args.open_windows)
        await check_regressed_commands(controller, execute=args.execute)
        await check_facts_file(controller, store)
        await check_learning(store, controller)
        if not args.skip_whisper:
            await check_transcription()
        await check_dns(args.tunnel_host)
        await check_capture(controller)
        await store.close()

    failed = [name for name, ok, _ in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
