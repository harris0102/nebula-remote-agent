"""What the engine loop puts in front of the model, and what it deliberately leaves out.

Every token in this block is prompt-eval time on a model that manages ~45 tok/s (3B) /
~15 tok/s (8B) uncached, so "what goes in the context" is a latency decision as much as a
capability one. These tests pin both halves: the screen and the relevant learned facts DO
reach the planner, and everything else does not.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from remote_agent.engine.loop import AgentLoop
from remote_agent.engine.memory import Memory
from remote_agent.engine.session import SessionContext
from remote_agent.platform.base import ScreenElement
from tests.test_loop import FakeBrowserTool, FakeOllama, Recorder


def element(name: str, control_type: str = "button", top: int = 100) -> ScreenElement:
    return ScreenElement(
        name=name, control_type=control_type,
        left=100, top=top, right=260, bottom=top + 40, interactive=True,
    )


@pytest.fixture
def parts(controller, store):
    return controller, store, FakeOllama(), FakeBrowserTool(), Recorder()


def build(parts, *, memory=None, screen_context_enabled=True, pairing_id=1):
    controller, store, ollama, browser, recorder = parts

    async def confirm(action, prompt, details):
        return True

    return AgentLoop(
        ollama=ollama,
        controller=controller,
        browser=browser,
        store=store,
        session_context=SessionContext(),
        pairing_id=pairing_id,
        session_token="tok",
        say=recorder.say,
        status=recorder.status,
        confirm=confirm,
        loop=asyncio.get_running_loop(),
        memory=memory,
        screen_context_enabled=screen_context_enabled,
    )


def contexts(ollama) -> list[str]:
    return [context for _model, context, _command in ollama.calls]


class TestScreenContextReachesThePlanner:
    async def test_the_filtered_screen_is_in_the_first_call(self, parts, store):
        controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        controller.window_title = "Settings"
        controller.screen_elements = [element("Bluetooth"), element("Network", top=200)]
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts).run("turn off bluetooth")

        assert "Bluetooth" in contexts(ollama)[0]
        assert "Settings" in contexts(ollama)[0]

    async def test_the_screen_is_re_read_between_steps(self, parts, store):
        # The whole reason a multi-step plan needs the screen is that its own earlier
        # step changed it: click "File", then look for the "Save as..." that just
        # appeared. A snapshot taken once at the start cannot express that.
        controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        controller.screen_elements = [element("File")]
        ollama.queue(ollama.model_planner, '{"tool": "screen_click", "args": {"description": "File"}}')
        ollama.queue(ollama.model_planner, '{"tool": "done", "args": {"message": "ok"}}')

        loop_under_test = build(parts)

        original_read = controller.read_screen

        def read_then_change():
            snapshot = original_read()
            # The menu that the click opened.
            controller.screen_elements = [element("Save as...")]
            return snapshot

        controller.read_screen = read_then_change

        await loop_under_test.run("click file and then save as")

        assert "File" in contexts(ollama)[0]
        assert "Save as..." in contexts(ollama)[1]

    async def test_a_blind_controller_adds_nothing(self, parts, store):
        # PlatformController's default is an empty tuple. That must cost no tokens at
        # all, not an empty "Screen:" header the model has to read past.
        controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        controller.screen_elements = []
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts).run("do a thing")

        assert "Screen" not in contexts(ollama)[0]

    async def test_it_can_be_switched_off(self, parts, store):
        controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        controller.screen_elements = [element("Bluetooth")]
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts, screen_context_enabled=False).run("do a thing")

        assert "Bluetooth" not in contexts(ollama)[0]


class TestMemoryContextIsSelective:
    async def test_a_relevant_fact_is_injected(self, parts, store):
        _controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        memory = Memory(store)
        await memory.learn_missing_app("YouTube")
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts, memory=memory).run("open youtube")

        assert "YouTube" in contexts(ollama)[0]
        assert "browser" in contexts(ollama)[0]

    async def test_an_irrelevant_fact_is_not_injected(self, parts, store):
        # The point of the relevance filter. A hundred remembered facts injected into
        # every prompt would cost more time than the lookups memory exists to skip.
        _controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        memory = Memory(store)
        await memory.learn_alias("whazzap", "WhatsApp")
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts, memory=memory).run("what time is it")

        assert "WhatsApp" not in contexts(ollama)[0]

    async def test_no_memory_adds_nothing(self, parts, store):
        _controller, _store, ollama, _browser, _recorder = parts
        await store.add_pairing("phone", "pk")
        ollama.queue(ollama.model_fast, '{"tool": "done", "args": {"message": "ok"}}')

        await build(parts, memory=None).run("open whazzap")

        assert "learned" not in contexts(ollama)[0].lower()


class TestDeclinedConfirmationsAreRemembered:
    async def test_declining_records_a_correction(self, parts, store, tmp_path):
        controller, _store, ollama, _browser, _recorder = parts
        pairing_id = await store.add_pairing("phone", "pk")
        memory = Memory(store)
        risky = tmp_path / "risky.exe"
        risky.write_bytes(b"MZ")
        ollama.queue(
            ollama.model_fast,
            json.dumps({"tool": "fs_open", "args": {"path": str(risky)}}),
        )

        async def decline(action, prompt, details):
            return False

        loop_under_test = AgentLoop(
            ollama=ollama, controller=controller, browser=FakeBrowserTool(), store=store,
            session_context=SessionContext(), pairing_id=pairing_id, session_token="tok",
            say=parts[4].say, status=parts[4].status, confirm=decline,
            loop=asyncio.get_running_loop(), memory=memory,
        )
        await loop_under_test.run("open that risky file")

        facts = await memory.all_facts()
        assert any("declined" in fact.value for fact in facts)
