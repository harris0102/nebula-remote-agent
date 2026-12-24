"""Real end-to-end tests against the ACTUAL local Ollama server (not mocked) — required
by the Phase 4 spec ("run at least one real end-to-end test against the actual local
Ollama"). Skips the whole module if Ollama isn't reachable (e.g. CI, a machine without
it installed) rather than failing — this is a real-environment smoke test, not a unit
test, and DELIBERATELY talks to whatever models config.toml names (this hardware's
benchmark used llama3.2:3b/qwen3:8b — see the Phase 4 build report for the numbers).
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from remote_agent.engine import tool_registry
from remote_agent.engine.loop import AgentLoop
from remote_agent.engine.ollama_client import OllamaClient
from remote_agent.engine.session import SessionContext

_HOST = "http://127.0.0.1:11434"
_MODEL_FAST = "llama3.2:3b"
_MODEL_PLANNER = "qwen3:8b"


def _ollama_reachable() -> bool:
    try:
        resp = httpx.get(f"{_HOST}/api/tags", timeout=3.0)
        if resp.status_code != 200:
            return False
        names = {m["name"] for m in resp.json().get("models", [])}
        return _MODEL_FAST in names and _MODEL_PLANNER in names
    except Exception:  # noqa: BLE001 — reachability probe: any failure means "skip", not a bug to narrow
        return False


pytestmark = pytest.mark.skipif(
    not _ollama_reachable(),
    reason=f"local Ollama server not reachable at {_HOST}, or {_MODEL_FAST}/{_MODEL_PLANNER} not pulled",
)


class TestRealOllamaThinkFalse:
    async def test_planner_model_answers_fast_with_thinking_off(self):
        # The exact regression this guards: qwen3:8b with think=True took 2m18s to
        # answer "say hello"; with think=False (always sent — see ollama_client.py),
        # 2.9s WARM. The very first call to a model Ollama hasn't loaded recently pays a
        # real (and highly variable) weight-load cost that has nothing to do with
        # thinking — so this warms the model up with one untimed call first, matching
        # how the original benchmark measured "warm" latency, then times a second call.
        client = OllamaClient(host=_HOST, model_fast=_MODEL_FAST, model_planner=_MODEL_PLANNER)
        await client.plan_step(model=_MODEL_PLANNER, context_block="", user_command="say hello")

        t0 = time.monotonic()
        response = await client.plan_step(
            model=_MODEL_PLANNER, context_block="", user_command="say hello"
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 30.0, f"took {elapsed:.1f}s warm — thinking may not actually be off"
        assert response.raw_text  # got *something* back

    async def test_fast_model_returns_valid_json_for_a_simple_command(self):
        client = OllamaClient(host=_HOST, model_fast=_MODEL_FAST, model_planner=_MODEL_PLANNER)
        response = await client.plan_step(
            model=_MODEL_FAST, context_block="", user_command="open chrome"
        )
        result = tool_registry.parse_and_validate(response.raw_text)
        assert result.valid, f"raw model output failed validation: {response.raw_text!r} (error={result.error})"
        assert result.call.tool == "open_app"


class TestRealEngineLoopEndToEnd:
    async def test_single_step_command_via_real_ollama(self, store, controller):
        from tests.test_loop import FakeBrowserTool, Recorder

        pairing_id = await store.add_pairing("phone", "pk")
        client = OllamaClient(host=_HOST, model_fast=_MODEL_FAST, model_planner=_MODEL_PLANNER)
        recorder = Recorder()

        async def confirm(action, prompt, details):
            return True

        loop = AgentLoop(
            ollama=client, controller=controller, browser=FakeBrowserTool(), store=store,
            session_context=SessionContext(), pairing_id=pairing_id, session_token="tok",
            say=recorder.say, status=recorder.status, confirm=confirm,
            loop=asyncio.get_running_loop(), max_steps=4,
        )
        result = await loop.run("open notepad")

        assert result.answered_by in ("fast", "planner_escalated")
        assert controller.launched_apps == ["notepad"], (
            f"real model didn't resolve to open_app(notepad): {recorder.said}"
        )
