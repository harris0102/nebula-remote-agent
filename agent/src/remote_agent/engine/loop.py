"""The Phase 4 engine loop: observe -> reason -> act -> observe.

Each iteration asks the model for exactly ONE next tool call (never a full multi-step
plan upfront) — the freshly-executed tool's result is folded into the context for the
NEXT call, so a command like "open my downloads folder and tell me the newest file"
genuinely lets Ollama see the `fs_list` observation before it decides what to say. This
also keeps the escalation ladder meaningful per PART 2's exact wording ("3B -> retry on
8B -> ask_user"): it operates per model CALL, not per command.

Routing (engine/router.py) picks ONE model tier for the whole command up front, based on
the transcript's shape; escalation is a separate, per-call fallback when that tier's
output fails schema validation (engine/tool_registry.py).

`control.stop` aborts this immediately, mid-step: `run()` is always awaited from inside
an `asyncio.Task` the caller (transport/control.py) can `.cancel()` — no try/except
around `asyncio.CancelledError` anywhere in this module swallows that.

Two observation sources are folded into every step's context beyond the tool results:

  * **the screen** (engine/screen_context.py), re-read each iteration because the plan's
    own previous step is usually what changed it — clicking "File" and then looking for
    "Save as..." only works if the menu that just opened is visible to the next call;
  * **learned memory** (engine/memory.py), selected for relevance to this specific
    command, because injecting everything ever learned would cost more prompt-eval time
    than the lookups it saves.

Both are filtered hard before they reach the prompt. Uncached prompt eval is ~45 tok/s
(3B) / ~15 tok/s (8B) on this hardware, so context is a latency budget, not a container.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..platform.base import PlatformController
from ..security import tiers
from ..store.db import Store
from ..tools import apps, filesystem
from ..tools import screen as screen_tools
from ..tools.base import ToolResult
from ..tools.browser import BrowserTool
from . import memory as memory_module
from . import router, screen_context, tool_registry
from .ollama_client import OllamaClient
from .session import SessionContext
from .tool_registry import ToolCall

log = logging.getLogger(__name__)

SayFn = Callable[[str], Awaitable[None]]
StatusFn = Callable[[str, str], Awaitable[None]]
# (action, prompt, details) -> approved. `details` are the same facts as `prompt`, as
# labelled rows the phone renders as a table — see shared/protocol/messages.py.
ConfirmFn = Callable[[str, str, dict[str, str]], Awaitable[bool]]

# Terminal ("no tool dispatch") outcomes that end the loop without an actual tool run.
_TERMINAL_TOOLS = tool_registry.TERMINAL_TOOLS

DEFAULT_MAX_STEPS = 6
_MAX_OBSERVATION_ITEMS = 8  # keep variable context ruthlessly short — see ollama_client.py
_MAX_OBSERVATION_CHARS = 500


def _summarize_data(data: Any) -> str:
    """Compresses a tool's `data` observation into a short line for the next model
    call's context — see ollama_client.py's docstring on why variable context must stay
    small (uncached prompt eval is slow, ~15-45 tok/s on this hardware)."""
    if not data:
        return ""
    if isinstance(data, dict) and "entries" in data:
        names = [e["name"] for e in data["entries"][:_MAX_OBSERVATION_ITEMS]]
        return " Files (newest first): " + ", ".join(names) if names else " (empty directory)"
    if isinstance(data, dict) and "text" in data:
        return " Content: " + str(data["text"])[:_MAX_OBSERVATION_CHARS]
    return ""


def _describe_for_confirm(call: ToolCall) -> tuple[str, dict[str, str]]:
    """(prompt, labelled details) for a sensitive tool call.

    The details are what the phone shows as separate rows, so the argument that actually
    matters is readable on its own line rather than buried in a sentence.
    """
    if call.tool == "fs_open":
        path = str(call.args.get("path"))
        return f"Open '{path}'?", {"Action": "Open a file", "Path": path}
    details = {"Action": call.tool}
    details.update({key: str(value) for key, value in call.args.items()})
    return f"Run {call.tool} with {call.args}?", details


@dataclass(frozen=True)
class LoopResult:
    """What actually happened — returned mainly so tests/benchmarks can assert on it
    without scraping side effects."""

    outcome: str  # "success" | "failure" | "ask_user" | "cannot_do" | "declined" | "unresolved"
    message: str
    answered_by: str  # "fast" | "planner" | "planner_escalated" | "ask_user"
    steps_run: int


class AgentLoop:
    def __init__(
        self,
        *,
        ollama: OllamaClient,
        controller: PlatformController,
        browser: BrowserTool,
        store: Store,
        session_context: SessionContext,
        pairing_id: int,
        session_token: str,
        say: SayFn,
        status: StatusFn,
        confirm: ConfirmFn,
        loop: asyncio.AbstractEventLoop,
        max_steps: int = DEFAULT_MAX_STEPS,
        memory: memory_module.Memory | None = None,
        screen_context_enabled: bool = True,
    ) -> None:
        self._ollama = ollama
        self._controller = controller
        self._browser = browser
        self._store = store
        self._session_context = session_context
        self._pairing_id = pairing_id
        self._session_token = session_token
        self._say = say
        self._status = status
        self._confirm = confirm
        self._loop = loop
        self._max_steps = max_steps
        self._memory = memory
        # Off switch for screen context. Enumeration is cheap relative to a model call,
        # but it is not free, and a command that has nothing to do with the screen
        # ("what time is it") should not pay for it — see `run`, which decides per
        # command rather than per step.
        self._screen_context_enabled = screen_context_enabled

    def _tier_label(self, model: str) -> str:
        return "fast" if model == self._ollama.model_fast else "planner"

    def _build_context(self, step_history: list[tuple[ToolCall, ToolResult]]) -> str:
        parts: list[str] = []
        last = self._session_context.last
        if last is not None:
            outcome = (
                "succeeded" if last.success else "failed" if last.success is False else "took no action"
            )
            parts.append(f'Previous command: "{last.transcript}" -> {last.action_name or "nothing"} ({outcome}).')
        for call, result in step_history:
            # FAILED is spelled out explicitly (not just left implicit in the message
            # text) so a step's failure can't be glossed over in the next call's
            # response — see the "don't present a partially-completed task as fully
            # done" fix in run() below, just above where step failures fold in here.
            outcome_tag = "" if result.success else "FAILED: "
            parts.append(
                f"Ran {call.tool}({call.args}) -> {outcome_tag}{result.message}.{_summarize_data(result.data)}"
            )
        return "\n".join(parts)

    async def _screen_block(self, command_text: str) -> str:
        """The filtered screen, as context for the next model call.

        Refreshed on every iteration rather than captured once, because the whole reason
        a multi-step plan needs the screen is that its own earlier steps CHANGED it: a
        plan that clicks "File" and then wants "Save as..." has to see the menu that the
        first click opened. Enumeration is ~120-280ms against model calls of 2-5s, so
        re-reading is the cheap half of the loop.

        Filtered against the ORIGINAL command, not the last step, so the ranking stays
        anchored to what the user actually asked for across the whole plan.
        """
        if not self._screen_context_enabled:
            return ""
        try:
            snapshot = await self._loop.run_in_executor(None, self._controller.read_screen)
            screen = await self._loop.run_in_executor(None, self._controller.screen_info)
        except Exception:
            log.debug("screen context unavailable for this step", exc_info=True)
            return ""
        if not snapshot.elements:
            return ""
        filtered = screen_context.filter_elements(
            snapshot.elements, command=command_text, screen=screen
        )
        return screen_context.render_for_model(filtered.elements, snapshot.window_title)

    async def _memory_block(self, command_text: str) -> str:
        """The few learned facts that bear on THIS command.

        Selective by construction — `Memory.relevant` scores every fact against the
        command and returns at most a handful within a character budget. Injecting
        everything learned would cost more prompt-eval time than the lookups the memory
        exists to skip (engine/memory.py's docstring has the arithmetic).
        """
        if self._memory is None:
            return ""
        facts = await self._memory.relevant(command_text)
        return memory_module.render_for_model(facts)

    async def _dispatch(self, call: ToolCall) -> ToolResult:
        if call.tool == "open_app":
            # The model picked the TOOL; which installed app the name refers to is still
            # resolved by the same ladder every other path uses (tools/apps.py), with
            # the fast model available for the disambiguation step. Without passing it
            # here, an ambiguous name reached from the engine would ask the user a
            # question the engine could have answered itself.
            return await apps.open_app(
                self._loop, self._controller, call.args,
                ollama=self._ollama, model=self._ollama.model_fast, memory=self._memory,
            )
        if call.tool == "fs_list":
            return await filesystem.fs_list(self._loop, self._controller, call.args)
        if call.tool == "fs_read":
            return await filesystem.fs_read(self._loop, self._controller, call.args)
        if call.tool == "fs_open":
            return await filesystem.fs_open(self._loop, self._controller, call.args)
        if call.tool == "browser_open":
            return await self._browser.open(call.args)
        if call.tool == "browser_navigate":
            return await self._browser.navigate(call.args)
        if call.tool == "browser_search":
            return await self._browser.search(call.args)
        if call.tool == "browser_click":
            return await self._browser.click(call.args)
        if call.tool == "browser_read_text":
            return await self._browser.read_text(call.args)
        if call.tool == "screen_read":
            return await screen_tools.screen_read(self._loop, self._controller)
        if call.tool == "screen_click":
            return await screen_tools.screen_click(self._loop, self._controller, call.args)
        raise AssertionError(f"no dispatcher registered for validated tool {call.tool!r}")

    async def _finish(
        self, command_text: str, *, tier_label: str, outcome: str, message: str, log_action: str
    ) -> LoopResult:
        await self._status("done", "")
        await self._say(message)
        await self._store.log_action(
            self._pairing_id,
            self._session_token,
            action=log_action,
            outcome=outcome,
            args={"tier": tier_label},
            transcript=command_text,
        )
        self._session_context.record(command_text, log_action, outcome == "success")
        return LoopResult(outcome=outcome, message=message, answered_by=tier_label, steps_run=0)

    async def run(self, command_text: str) -> LoopResult:
        tier = router.route(command_text, self._session_context)
        model = self._ollama.model_fast if tier == router.Tier.FAST else self._ollama.model_planner
        answered_by = self._tier_label(model)

        step_history: list[tuple[ToolCall, ToolResult]] = []
        executed_count = 0

        memory_block = await self._memory_block(command_text)

        while True:
            # Order matters for prompt-prefix caching (engine/ollama_client.py): the
            # stable system prompt comes first and never changes, then this variable
            # block. Within the block, memory is the most stable part (it changes only
            # when something is learned) and the screen the least, so they are ordered
            # most-stable-first — a longer shared prefix survives between the steps of
            # one command.
            blocks = [
                memory_block,
                await self._screen_block(command_text),
                self._build_context(step_history),
            ]
            context_block = "\n".join(block for block in blocks if block)
            await self._status("thinking", "")
            response = await self._ollama.plan_step(
                model=model, context_block=context_block, user_command=command_text
            )
            validation = tool_registry.parse_and_validate(response.raw_text)

            if not validation.valid:
                log.warning(
                    "plan validation failed (model=%s error=%s raw=%r)",
                    model, validation.error, response.raw_text[:200],
                )
                if model == self._ollama.model_fast:
                    model = self._ollama.model_planner
                    answered_by = "planner_escalated"
                    response = await self._ollama.plan_step(
                        model=model, context_block=context_block, user_command=command_text
                    )
                    validation = tool_registry.parse_and_validate(response.raw_text)

                if not validation.valid:
                    log.warning(
                        "plan validation failed after escalation (error=%s raw=%r)",
                        validation.error, response.raw_text[:200],
                    )
                    result = await self._finish(
                        command_text,
                        tier_label="ask_user",
                        outcome="unresolved",
                        message="I'm not sure how to do that — could you rephrase it?",
                        log_action="ask_user",
                    )
                    return LoopResult(
                        result.outcome, result.message, result.answered_by, executed_count
                    )

            call = validation.call
            assert call is not None

            if call.tool == "done":
                message = str(call.args.get("message", "Done."))
                result = await self._finish(
                    command_text, tier_label=answered_by, outcome="success",
                    message=message, log_action="done",
                )
                return LoopResult(result.outcome, result.message, result.answered_by, executed_count)

            if call.tool == "ask_user":
                question = str(call.args.get("question", "Could you clarify?"))
                result = await self._finish(
                    command_text, tier_label=answered_by, outcome="ask_user",
                    message=question, log_action="ask_user",
                )
                return LoopResult(result.outcome, result.message, result.answered_by, executed_count)

            if call.tool == "cannot_do":
                reason = str(call.args.get("reason", "I can't do that."))
                result = await self._finish(
                    command_text, tier_label=answered_by, outcome="cannot_do",
                    message=reason, log_action="cannot_do",
                )
                return LoopResult(result.outcome, result.message, result.answered_by, executed_count)

            assert call.tool not in _TERMINAL_TOOLS  # every terminal tool handled above

            if executed_count >= self._max_steps:
                result = await self._finish(
                    command_text, tier_label=answered_by, outcome="failure",
                    message="That's more steps than I can safely take at once — stopping there.",
                    log_action="step_cap_reached",
                )
                return LoopResult(result.outcome, result.message, result.answered_by, executed_count)

            if tiers.classify_tool(call.tool) == tiers.Tier.SENSITIVE:
                prompt, details = _describe_for_confirm(call)
                approved = await self._confirm(call.tool, prompt, details)
                if not approved:
                    # The user rejecting a confirmation is the clearest signal available
                    # that the plan was wrong — clearer than any inference the agent can
                    # make on its own. Recorded so a later command of the same shape sees
                    # "you declined this last time" in its context instead of proposing
                    # the same thing again.
                    if self._memory is not None:
                        await self._memory.learn_correction(
                            f"{memory_module.command_shape(command_text)} via {call.tool}",
                            "declined by the user — try a different approach",
                        )
                    result = await self._finish(
                        command_text, tier_label=answered_by, outcome="declined",
                        message="Okay, not doing that.", log_action=call.tool,
                    )
                    return LoopResult(result.outcome, result.message, result.answered_by, executed_count)

            await self._status("running_tool", call.tool)
            tool_result = await self._dispatch(call)
            executed_count += 1
            step_history.append((call, tool_result))

            await self._store.log_action(
                self._pairing_id, self._session_token,
                action=call.tool,
                outcome="success" if tool_result.success else "failure",
                args={**call.args, "tier": answered_by},
                transcript=command_text,
            )
            self._session_context.record(command_text, call.tool, tool_result.success)

            if not tool_result.success:
                if answered_by == "fast":
                    # Single-step commands: one failed action IS the whole failed
                    # command (engine/router.py only ever routes single-verb commands
                    # here) — nothing else to attempt, report it now.
                    await self._status("done", "")
                    await self._say(tool_result.message)
                    return LoopResult("failure", tool_result.message, answered_by, executed_count)
                # Multi-step (planner) commands: do NOT silently abort the whole
                # command here. Real-device testing found "open my downloads folder
                # and tell me the newest file" reporting only the newest file while
                # the folder-open step had failed, without ever mentioning it — a
                # partially-completed task presented as fully done. The failure is
                # already folded into step_history (appended above, same as a
                # success), so the NEXT model call sees it as an observation and can
                # respond honestly — e.g. "I couldn't open the folder, but the newest
                # file is X" — rather than the loop either hiding it or discarding
                # whatever DID succeed. Bounded by the same max_steps cap as any other
                # step, so a persistently-failing retry can't loop forever.
                continue

            if answered_by == "fast":
                # Real-hardware testing surfaced this: asking llama3.2:3b a FOLLOW-UP
                # "is the command done now?" call is unreliable — it re-issued the same
                # tool call again instead of recognizing completion, rather than
                # emitting "done" (this is a distinct failure mode from the ones
                # tool_registry validates against: the JSON is well-formed and the tool
                # is valid, it's just the wrong decision). The 3B was only ever
                # benchmarked as accurate at SELECTING one tool, not at that kind of
                # meta-judgment — and by construction (engine/router.py only routes
                # single-verb commands to the fast tier), one successful tool call IS
                # the whole command, so its own result message is the finished answer;
                # no second round-trip is needed or asked for. Multi-step commands
                # (routed to the planner tier, or escalated to it above) DO get the full
                # iterative treatment below — qwen3:8b was benchmarked reliable there.
                await self._status("done", "")
                await self._say(tool_result.message)
                await self._store.log_action(
                    self._pairing_id, self._session_token, action="done",
                    outcome="success", args={"tier": answered_by}, transcript=command_text,
                )
                return LoopResult("success", tool_result.message, answered_by, executed_count)

            # loop continues: next iteration's context_block includes this observation
