"""Tests for engine/loop.py — the observe/reason/act/observe engine loop: escalation
ladder (3B -> 8B -> ask_user), the step cap, the sensitive-action confirm gate, and
session-context / intra-command observation feedback. Uses a FakeOllama with
per-model-queued canned responses so no real Ollama server is needed here (a real
end-to-end run against the actual local server is in test_ollama_live.py)."""

from __future__ import annotations

import asyncio
import json

import pytest

from remote_agent.engine.loop import DEFAULT_MAX_STEPS, AgentLoop
from remote_agent.engine.session import SessionContext
from remote_agent.tools.base import ToolResult


class FakePlanResponse:
    def __init__(self, raw_text: str) -> None:
        self.raw_text = raw_text
        self.elapsed_s = 0.01


class FakeOllama:
    """Queues canned raw-text responses per model name; asserts if a call arrives with
    no queued response left, so a test that under-queues fails loudly rather than
    hanging."""

    def __init__(self, model_fast: str = "fast-model", model_planner: str = "planner-model") -> None:
        self.model_fast = model_fast
        self.model_planner = model_planner
        self.calls: list[tuple[str, str, str]] = []
        self._responses: dict[str, list[str]] = {}

    def queue(self, model: str, raw_text: str) -> None:
        self._responses.setdefault(model, []).append(raw_text)

    async def plan_step(self, *, model: str, context_block: str, user_command: str) -> FakePlanResponse:
        self.calls.append((model, context_block, user_command))
        queue = self._responses.get(model)
        if not queue:
            raise AssertionError(f"no queued FakeOllama response left for model {model!r}")
        return FakePlanResponse(queue.pop(0))


class FakeBrowserTool:
    """Minimal BrowserTool stand-in — records calls, never launches real Chromium."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    async def open(self, args: dict) -> ToolResult:
        self.opened.append(args["url"])
        return ToolResult(success=True, message=f"Opened {args['url']}.")

    async def navigate(self, args: dict) -> ToolResult:
        return await self.open(args)

    async def search(self, args: dict) -> ToolResult:
        return ToolResult(success=True, message=f"Searched for {args['query']}.")

    async def click(self, args: dict) -> ToolResult:
        return ToolResult(success=True, message=f"Clicked {args['description']}.")

    async def read_text(self, args: dict) -> ToolResult:
        return ToolResult(success=True, message="Read the page.", data={"text": "hello world"})


class Recorder:
    """Records say()/status() calls; used as the loop's callbacks."""

    def __init__(self) -> None:
        self.said: list[str] = []
        self.statuses: list[tuple[str, str]] = []

    async def say(self, text: str) -> None:
        self.said.append(text)

    async def status(self, state: str, message: str) -> None:
        self.statuses.append((state, message))


@pytest.fixture
def fake_ollama():
    return FakeOllama()


@pytest.fixture
def fake_browser():
    return FakeBrowserTool()


@pytest.fixture
def recorder():
    return Recorder()


def make_loop(*, ollama, controller, browser, store, recorder, confirm=None, max_steps=DEFAULT_MAX_STEPS,
              session_context=None, pairing_id=1):
    async def default_confirm(action, prompt, details):
        return True

    return AgentLoop(
        ollama=ollama,
        controller=controller,
        browser=browser,
        store=store,
        session_context=session_context or SessionContext(),
        pairing_id=pairing_id,
        session_token="tok",
        say=recorder.say,
        status=recorder.status,
        confirm=confirm or default_confirm,
        loop=asyncio.get_running_loop(),
        max_steps=max_steps,
    )


class TestSingleStepFastPath:
    async def test_single_tool_finishes_without_a_second_model_call(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        # Real-hardware testing (see the Phase 4 build report) found llama3.2:3b
        # unreliable at a follow-up "are we done?" call — it re-issued the same tool
        # instead of recognizing completion. Since engine/router.py only ever routes
        # single-verb commands to the fast tier, one successful tool call finishes the
        # command using the tool's OWN result message — no second call is made.
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "open_app", "args": {"name": "chrome"}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("open chrome")

        assert controller.launched_apps == ["chrome"]
        assert result.outcome == "success"
        assert result.answered_by == "fast"
        assert recorder.said[-1] == "Opened chrome."
        assert recorder.statuses[-1] == ("done", "")
        assert len(fake_ollama.calls) == 1

    async def test_command_with_no_tool_needed_goes_straight_to_done(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "done", "args": {"message": "Already done."}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("do nothing")

        assert result.outcome == "success"
        assert result.steps_run == 0


class TestEscalationLadder:
    async def test_invalid_fast_output_escalates_to_planner(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        # The exact llama3.2:3b failure mode: an action string, not a JSON object.
        fake_ollama.queue(fake_ollama.model_fast, "open_app('Chrome')")
        fake_ollama.queue(fake_ollama.model_planner, '{"tool": "open_app", "args": {"name": "chrome"}}')
        fake_ollama.queue(fake_ollama.model_planner, '{"tool": "done", "args": {"message": "Opened chrome."}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("open chrome")

        assert controller.launched_apps == ["chrome"]
        assert result.answered_by == "planner_escalated"
        models_called = [c[0] for c in fake_ollama.calls]
        assert models_called[0] == fake_ollama.model_fast
        assert models_called[1] == fake_ollama.model_planner

    async def test_both_tiers_invalid_falls_back_to_ask_user(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, "not json at all")
        fake_ollama.queue(fake_ollama.model_planner, "still not json")

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("do something weird")

        assert result.outcome == "unresolved"
        assert result.answered_by == "ask_user"
        assert "rephrase" in recorder.said[-1].lower()
        assert controller.launched_apps == []


class TestStepCap:
    async def test_step_cap_stops_a_looping_plan(self, fake_ollama, controller, fake_browser, store, recorder):
        pairing_id = await store.add_pairing("phone", "pk")
        # The step cap only matters for the iterative (planner-tier) path — a fast-tier
        # command finishes after its one tool call regardless (see TestSingleStepFastPath),
        # so this uses a multi-step-shaped command ("and") to route to the planner tier,
        # then never emits "done" — a confused plan that would loop forever without a cap.
        for _ in range(4):
            fake_ollama.queue(fake_ollama.model_planner, '{"tool": "open_app", "args": {"name": "chrome"}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, max_steps=2)
        result = await loop.run("open chrome and keep opening chrome")

        assert len(controller.launched_apps) == 2
        assert result.steps_run == 2
        assert "stopping there" in recorder.said[-1].lower()


class TestTerminalTools:
    async def test_ask_user_ends_the_loop(self, fake_ollama, controller, fake_browser, store, recorder):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "ask_user", "args": {"question": "Which app?"}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("open the thing")

        assert result.outcome == "ask_user"
        assert recorder.said[-1] == "Which app?"

    async def test_cannot_do_ends_the_loop(self, fake_ollama, controller, fake_browser, store, recorder):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(
            fake_ollama.model_fast, '{"tool": "cannot_do", "args": {"reason": "I can\'t format your hard drive."}}'
        )

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("format my hard drive")

        assert result.outcome == "cannot_do"
        assert "format" in recorder.said[-1].lower()


class TestConfirmGate:
    async def test_sensitive_tool_approved_executes(
        self, fake_ollama, controller, fake_browser, store, recorder, tmp_path
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        # A REAL file: fs_open now checks the path exists before launching it, and falls
        # back to fuzzy filename resolution when it doesn't (tools/filesystem.py). A
        # made-up path would exercise that fallback instead of the confirm gate this
        # test is about.
        target = tmp_path / "file.txt"
        target.write_text("x", encoding="utf-8")
        fake_ollama.queue(
            fake_ollama.model_fast,
            json.dumps({"tool": "fs_open", "args": {"path": str(target)}}),
        )

        confirm_calls = []

        async def confirm(action, prompt, details):
            confirm_calls.append((action, prompt, details))
            return True

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, confirm=confirm)
        result = await loop.run("open that file")

        assert confirm_calls and confirm_calls[0][0] == "fs_open"
        assert controller.launched_apps == [str(target)]
        assert result.outcome == "success"

    async def test_sensitive_tool_declined_does_not_execute(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "fs_open", "args": {"path": "C:\\\\file.txt"}}')

        async def confirm(action, prompt, details):
            return False

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, confirm=confirm)
        result = await loop.run("open that file")

        assert controller.launched_apps == []
        assert result.outcome == "declined"
        assert "not doing" in recorder.said[-1].lower()

    async def test_safe_tool_never_calls_confirm(self, fake_ollama, controller, fake_browser, store, recorder):
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "open_app", "args": {"name": "chrome"}}')

        called = []

        async def confirm(action, prompt, details):
            called.append(action)
            return True

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, confirm=confirm)
        await loop.run("open chrome")

        assert called == []


class TestObservationFeedback:
    async def test_fs_list_observation_is_folded_into_next_call_context(
        self, fake_ollama, controller, fake_browser, store, recorder, tmp_path
    ):
        # The iterative observe-act-observe treatment (this test's whole point) only
        # applies on the planner tier now (see TestSingleStepFastPath) — this uses a
        # conjunction ("and") to route there, matching the roadmap's own two-step
        # golden path example ("open my downloads folder AND tell me the newest file").
        (tmp_path / "report.pdf").write_text("x")
        pairing_id = await store.add_pairing("phone", "pk")
        fake_ollama.queue(
            fake_ollama.model_planner, f'{{"tool": "fs_list", "args": {{"path": "{tmp_path.as_posix()}"}}}}'
        )
        fake_ollama.queue(fake_ollama.model_planner, '{"tool": "done", "args": {"message": "It is report.pdf."}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("list that folder and tell me the newest file")

        assert result.outcome == "success"
        second_call_context = fake_ollama.calls[1][1]
        assert "report.pdf" in second_call_context


class TestPartialFailureReporting:
    """Real-device testing found "open my downloads folder and tell me the newest
    file" reporting only the newest file — the folder-open step had failed silently,
    with no trace in the final answer. The loop must fold a failed step into context
    (rather than hard-aborting) so the model can report it honestly instead of the
    command looking fully done when it wasn't."""

    async def test_planner_tier_continues_after_a_failed_step_and_reports_it_honestly(
        self, fake_ollama, controller, fake_browser, store, recorder, tmp_path
    ):
        (tmp_path / "report.pdf").write_text("x")
        pairing_id = await store.add_pairing("phone", "pk")
        controller.launch_app_result = False  # the fs_open step will fail

        fake_ollama.queue(
            fake_ollama.model_planner, '{"tool": "fs_open", "args": {"path": "C:\\\\Downloads"}}'
        )
        fake_ollama.queue(
            fake_ollama.model_planner,
            f'{{"tool": "fs_list", "args": {{"path": "{tmp_path.as_posix()}"}}}}',
        )
        fake_ollama.queue(
            fake_ollama.model_planner,
            '{"tool": "done", "args": {"message": '
            '"I couldn\'t open the folder, but the newest file is report.pdf."}}',
        )

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("open that folder and tell me the newest file")

        # Didn't hard-abort after the fs_open failure — went on to fs_list and reached
        # "done", consuming all 3 queued responses.
        assert len(fake_ollama.calls) == 3
        assert result.outcome == "success"
        assert "couldn't open the folder" in result.message.lower()
        assert "report.pdf" in result.message

        # The failure was visible to the model for its next call, not silently dropped.
        third_call_context = fake_ollama.calls[2][1]
        assert "FAILED" in third_call_context

    async def test_fast_tier_still_hard_stops_on_failure(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        # Regression guard: continue-on-failure is planner-tier only — a single-step
        # (fast-tier) command failing is still the whole command failing, reported
        # immediately, with no further model calls.
        pairing_id = await store.add_pairing("phone", "pk")
        controller.launch_app_result = False
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "open_app", "args": {"name": "chrome"}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id)
        result = await loop.run("open chrome")

        assert result.outcome == "failure"
        assert len(fake_ollama.calls) == 1

    async def test_planner_tier_step_cap_still_bounds_repeated_failures(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        # A persistently-failing retry must still be bounded by max_steps, not loop
        # forever now that failures no longer hard-abort.
        pairing_id = await store.add_pairing("phone", "pk")
        controller.launch_app_result = False
        for _ in range(4):
            fake_ollama.queue(fake_ollama.model_planner, '{"tool": "fs_open", "args": {"path": "C:\\\\x"}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, max_steps=2)
        result = await loop.run("open that folder and open it again")

        assert result.steps_run == 2
        assert "stopping there" in recorder.said[-1].lower()


class TestSessionContextResolution:
    async def test_prior_exchange_is_folded_into_context(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")
        ctx = SessionContext()
        ctx.record("open chrome", "open_app", True)
        # "close it" contains a reference word ("it") with prior context available, so
        # engine/router.py routes this to the planner tier — see its own tests for the
        # rule; queue the response on the model that will actually be called.
        fake_ollama.queue(fake_ollama.model_planner, '{"tool": "done", "args": {"message": "Closed it."}}')

        loop = make_loop(ollama=fake_ollama, controller=controller, browser=fake_browser,
                          store=store, recorder=recorder, pairing_id=pairing_id, session_context=ctx)
        await loop.run("close it")

        first_call_context = fake_ollama.calls[0][1]
        assert "open chrome" in first_call_context


class TestCancellation:
    async def test_control_stop_cancels_the_loop_mid_step(
        self, fake_ollama, controller, fake_browser, store, recorder
    ):
        pairing_id = await store.add_pairing("phone", "pk")

        class SlowOllama(FakeOllama):
            async def plan_step(self, *, model, context_block, user_command):
                await asyncio.sleep(10)
                raise AssertionError("should have been cancelled before this returned")

        slow = SlowOllama()
        loop_obj = make_loop(ollama=slow, controller=controller, browser=fake_browser,
                              store=store, recorder=recorder, pairing_id=pairing_id)
        task = asyncio.ensure_future(loop_obj.run("open chrome"))
        await asyncio.sleep(0)  # let it start and suspend inside plan_step's sleep
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
