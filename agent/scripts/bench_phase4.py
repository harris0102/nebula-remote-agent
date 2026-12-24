"""Phase 4 benchmark — required by CLAUDE.md's Phase 4 spec: real, reported numbers for
(a) a fast-path command, (b) a single-step command via the 3B, (c) a multi-step command
via the 8B, (d) an escalation case, plus the 3B's validation-failure rate across a set of
realistic single-step commands. Hits the ACTUAL local Ollama server — not mocked.

Run from agent/: `.venv/Scripts/python.exe scripts/bench_phase4.py`
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from remote_agent.engine import fast_path, tool_registry
from remote_agent.engine.loop import AgentLoop
from remote_agent.engine.ollama_client import OllamaClient
from remote_agent.engine.session import SessionContext
from remote_agent.platform.base import (
    CursorInfo,
    Frame,
    PlatformController,
    ScreenInfo,
)
from remote_agent.store.db import Store

_HOST = "http://127.0.0.1:11434"
_MODEL_FAST = "llama3.2:3b"
_MODEL_PLANNER = "qwen3:8b"


class BenchController(PlatformController):
    """Same shape as tests/conftest.py's FakeController — no real OS side effects."""

    def __init__(self) -> None:
        self.launched_apps: list[str] = []
        self.keys: list[tuple[str, list[str]]] = []
        self.scrolls: list[tuple[int, int]] = []

    @property
    def os_name(self) -> str:
        return "bench"

    def screen_info(self) -> ScreenInfo:
        return ScreenInfo(width=1920, height=1080)

    def capture(self) -> Frame:
        return Frame(width=1, height=1, data=b"\x00\x00\x00\x00")

    def move_mouse(self, nx: float, ny: float) -> None:
        pass

    def click(self, button: str, nx: float, ny: float) -> None:
        pass

    def get_cursor_position(self) -> CursorInfo:
        return CursorInfo(x=0.5, y=0.5, shape="arrow")

    def move_mouse_relative(self, dx: float, dy: float) -> None:
        pass

    def mouse_down(self, button: str) -> None:
        pass

    def mouse_up(self, button: str) -> None:
        pass

    def double_click(self, button: str) -> None:
        pass

    def scroll(self, dx: int, dy: int) -> None:
        self.scrolls.append((dx, dy))

    def key(self, key: str, mods: list[str] | None = None) -> None:
        self.keys.append((key, list(mods) if mods else []))

    def type_text(self, text: str) -> None:
        pass

    def launch_app(self, name: str) -> bool:
        self.launched_apps.append(name)
        return True


class FakeBrowserTool:
    async def open(self, args):
        return None

    async def navigate(self, args):
        return None

    async def search(self, args):
        return None

    async def click(self, args):
        return None

    async def read_text(self, args):
        return None


REALISTIC_COMMANDS = [
    "open chrome",
    "open notepad",
    "launch spotify",
    "search for the weather",
    "read this page",
    "list my downloads folder",
    "close this",
    "open the settings app",
    "read the file readme.txt",
    "open task manager",
    "search for python tutorials",
    "read the current page",
    "open file explorer",
    "list files in documents",
    "open control panel",
]


async def bench_fast_path() -> float:
    controller = BenchController()
    result = fast_path.match("scroll down")
    assert result.matched
    t0 = time.monotonic()
    fast_path.execute_sync(controller, result.action)
    return time.monotonic() - t0


async def bench_validation_rate(client: OllamaClient) -> tuple[int, int, list[tuple[str, float, bool, str]]]:
    # Warm the model up first — the first call on a machine that hasn't used this model
    # recently pays a weight-load cost unrelated to inference speed (see
    # test_ollama_live.py's own warm-up fix for the same reason).
    await client.plan_step(model=_MODEL_FAST, context_block="", user_command="open chrome")

    rows: list[tuple[str, float, bool, str]] = []
    failures = 0
    for command in REALISTIC_COMMANDS:
        t0 = time.monotonic()
        response = await client.plan_step(model=_MODEL_FAST, context_block="", user_command=command)
        elapsed = time.monotonic() - t0
        validation = tool_registry.parse_and_validate(response.raw_text)
        if not validation.valid:
            failures += 1
        rows.append((command, elapsed, validation.valid, validation.error or ""))
    return failures, len(REALISTIC_COMMANDS), rows


async def bench_single_step(client: OllamaClient, store: Store) -> float:
    controller = BenchController()
    pairing_id = await store.add_pairing("bench", "pk")

    async def say(_text: str) -> None:
        pass

    async def status(_state: str, _message: str) -> None:
        pass

    async def confirm(_action: str, _prompt: str) -> bool:
        return True

    loop = AgentLoop(
        ollama=client, controller=controller, browser=FakeBrowserTool(), store=store,
        session_context=SessionContext(), pairing_id=pairing_id, session_token="bench",
        say=say, status=status, confirm=confirm, loop=asyncio.get_running_loop(), max_steps=4,
    )
    t0 = time.monotonic()
    result = await loop.run("open notepad")
    elapsed = time.monotonic() - t0
    print(f"    -> answered_by={result.answered_by} outcome={result.outcome} apps={controller.launched_apps}")
    return elapsed


async def bench_multi_step(client: OllamaClient, store: Store, tmp_dir: Path) -> float:
    controller = BenchController()
    pairing_id = await store.add_pairing("bench-multi", "pk")
    (tmp_dir / "report.pdf").write_text("x")

    async def say(_text: str) -> None:
        pass

    async def status(_state: str, _message: str) -> None:
        pass

    async def confirm(_action: str, _prompt: str) -> bool:
        return True

    loop = AgentLoop(
        ollama=client, controller=controller, browser=FakeBrowserTool(), store=store,
        session_context=SessionContext(), pairing_id=pairing_id, session_token="bench-multi",
        say=say, status=status, confirm=confirm, loop=asyncio.get_running_loop(), max_steps=4,
    )
    command = f"list {tmp_dir.as_posix()} and tell me the newest file"
    t0 = time.monotonic()
    result = await loop.run(command)
    elapsed = time.monotonic() - t0
    print(f"    -> answered_by={result.answered_by} outcome={result.outcome} message={result.message!r}")
    return elapsed


async def bench_escalation(client: OllamaClient) -> tuple[float, bool]:
    # A genuine escalation only happens when the 3B's own output fails validation — not
    # something we can force deterministically. This measures the REAL escalation path
    # (fast call, then a planner call chained on) either way: if the fast call happens to
    # validate, this still reports the two-call worst-case latency shape by chaining a
    # planner call afterward, clearly labeled below.
    t0 = time.monotonic()
    fast_response = await client.plan_step(
        model=_MODEL_FAST, context_block="", user_command="do the thing with the stuff from before"
    )
    fast_valid = tool_registry.parse_and_validate(fast_response.raw_text).valid
    if not fast_valid:
        await client.plan_step(
            model=_MODEL_PLANNER, context_block="", user_command="do the thing with the stuff from before"
        )
        return time.monotonic() - t0, True

    # No natural failure this run — still report the two-call latency shape explicitly.
    await client.plan_step(
        model=_MODEL_PLANNER, context_block="", user_command="do the thing with the stuff from before"
    )
    return time.monotonic() - t0, False


async def main() -> None:
    import tempfile

    client = OllamaClient(host=_HOST, model_fast=_MODEL_FAST, model_planner=_MODEL_PLANNER)

    print("=== warm-up (both models — excluded from all timings below) ===")
    t0 = time.monotonic()
    await client.plan_step(model=_MODEL_FAST, context_block="", user_command="say hello")
    print(f"    3B warm-up: {time.monotonic() - t0:.2f}s")
    t0 = time.monotonic()
    await client.plan_step(model=_MODEL_PLANNER, context_block="", user_command="say hello")
    print(f"    8B warm-up: {time.monotonic() - t0:.2f}s")

    print("\n=== (a) fast-path command (\"scroll down\", no model) ===")
    fast_path_s = await bench_fast_path()
    print(f"    {fast_path_s * 1000:.2f} ms")

    print("\n=== validation-failure rate (3B, 15 realistic single-step commands) ===")
    failures, total, rows = await bench_validation_rate(client)
    for command, elapsed, valid, error in rows:
        mark = "OK" if valid else f"INVALID ({error})"
        print(f"    {elapsed:5.2f}s  {mark:30s}  {command!r}")
    print(f"    -> {failures}/{total} failed validation ({100 * failures / total:.1f}%)")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "bench.sqlite"
        store = Store(str(db_path))
        await store.connect()

        print("\n=== (b) single-step command via the 3B (\"open notepad\") ===")
        single_s = await bench_single_step(client, store)
        print(f"    {single_s:.2f} s")

        print("\n=== (c) multi-step command via the 8B (\"list <dir> and tell me the newest file\") ===")
        multi_s = await bench_multi_step(client, store, tmp_path)
        print(f"    {multi_s:.2f} s")

        await store.close()

    print("\n=== (d) escalation case (fast call -> planner call, chained) ===")
    escalation_s, real_escalation = await bench_escalation(client)
    label = "real validation failure" if real_escalation else "no natural failure this run — reporting the two-call shape"
    print(f"    {escalation_s:.2f} s ({label})")

    print("\n=== summary ===")
    print(f"  (a) fast-path:      {fast_path_s * 1000:.2f} ms")
    print(f"  (b) single-step 3B: {single_s:.2f} s")
    print(f"  (c) multi-step 8B:  {multi_s:.2f} s")
    print(f"  (d) escalation:     {escalation_s:.2f} s ({'real' if real_escalation else 'forced-shape'})")
    print(f"  3B validation failure rate: {failures}/{total} ({100 * failures / total:.1f}%)")


if __name__ == "__main__":
    asyncio.run(main())
