"""The command router — classifies an utterance, then runs the right handler.

This is the layer that was missing. Before it, `transport/control.py` went straight from
"here is a transcript" to `fast_path.match()` and, on a miss, to the LLM — and the fast
path's one broad `^open (.+)$` rule swallowed websites, files, browser actions and volume
levels alike, handing every one of them to `ShellExecuteEx` as an app name. Adding more
regexes to the fast path would not have fixed that; the missing step was deciding what
KIND of request it was before deciding how to do it.

    transcript
        -> undo?                       (unchanged, still first — engine/undo.py)
        -> engine/intent.py classify   (deterministic, microseconds, no model)
        -> the handler for that intent (this module)
        -> or None -> engine/loop.py   (the LLM, for genuinely open-ended commands)

Handlers are ordered cheapest-first internally too. `open <x>` consults, in order: tags
(the user already said exactly what this is), then the known-web-destination table, then
the app catalog with a confidence rule, and only then the model. Every one of those
layers can decline, and declining is a real outcome here — the router asks a question far
more readily than it acts on a weak match, because the failure this whole design guards
against is confident wrong action, not slow action.

`fast_path` is still consulted, unchanged, for the fixed single-verb commands it has
always owned (scroll, close, minimize, media keys). This module runs BEFORE it for the
intents it claims and defers to it otherwise, so nothing that worked before changes
shape.

Three later families join the same pattern, and each keeps its judgement OUT of this
file: sending a message routes to `messaging/flow.py` (which owns the confirmation gate),
a named workflow to `engine/workflows.py` (which re-enters this router per step, so a
saved sequence is never a pre-authorization), and a trigger to `engine/triggers.py`. What
lives here is the routing and the `Handled` shape, which is what keeps every intent's
outcome reported, logged and spoken the same way.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ..messaging.flow import MessagingFlow
from ..platform.base import AppEntry, PlatformController
from ..store.db import Store
from ..tools import apps as apps_tool
from ..tools import filesystem as fs_tool
from ..tools.base import ToolResult
from ..tools.browser import BrowserTool
from . import (
    app_resolver,
    element_resolver,
    file_resolver,
    screen_context,
    shell_targets,
    spoken,
    web_targets,
)
from . import intent as intent_module
from . import memory as memory_module
from . import tags as tags_module
from . import triggers as triggers_module
from . import workflows as workflows_module
from .intent import BrowserAction, Intent, MemoryAction, TagAction, TriggerAction, WorkflowAction
from .ollama_client import OllamaClient
from .session import SessionContext

log = logging.getLogger(__name__)

SayFn = Callable[[str], Awaitable[None]]
StatusFn = Callable[[str, str], Awaitable[None]]
# (action, prompt, details) -> approved. See shared/protocol/messages.py's AgentConfirm
# for why the details are separate from the prompt rather than concatenated into it.
ConfirmFn = Callable[[str, str, dict[str, str]], Awaitable[bool]]
# One workflow step that no handler here claimed — the caller (transport/control.py)
# supplies whatever it would have done with a spoken command that fell through.
FallbackFn = Callable[[str], Awaitable["Handled | None"]]

# System volume is a percentage; there is no 200%. Real-device testing saw "volume 200"
# fall through to the app launcher, so it is now claimed by the volume handler — which
# then has to decide what "200" means. Clamping to the maximum and SAYING SO is both
# honest and what the user wanted (as loud as it goes); silently setting 100 and
# reporting "volume set to 200" would not be.
MAX_VOLUME_PERCENT = 100


@dataclass(frozen=True)
class Handled:
    """What a handler did — the router logs and speaks from this, so every intent
    reports the same shape regardless of which subsystem did the work."""

    action: str  # action-log name, e.g. "open_app" (undo reads these — engine/undo.py)
    success: bool
    message: str  # spoken back verbatim
    data: dict | None = None


class CommandRouter:
    """One per connection. Holds the collaborators a handler might need; owns no state
    of its own beyond them, so it is cheap to construct and safe to rebuild per command
    if that ever becomes useful."""

    def __init__(
        self,
        *,
        controller: PlatformController,
        browser: BrowserTool,
        store: Store,
        session_context: SessionContext,
        loop: asyncio.AbstractEventLoop,
        ollama: OllamaClient | None = None,
        status: StatusFn | None = None,
        memory: memory_module.Memory | None = None,
        confirm: ConfirmFn | None = None,
        fallback: FallbackFn | None = None,
        pairing_id: int | None = None,
    ) -> None:
        self._controller = controller
        self._browser = browser
        self._store = store
        self._session = session_context
        self._loop = loop
        self._ollama = ollama
        self._status = status
        # Optional throughout: passing None gives exactly the pre-memory behaviour, which
        # is what keeps every existing test meaningful and what a first run looks like.
        self._memory = memory
        # The confirmation channel. None means this router CANNOT ask the user anything,
        # which is not the same as permission to proceed — `messaging/flow.py` refuses a
        # send outright in that case (docs/SECURITY.md §4, fail closed).
        self._confirm = confirm
        # What a workflow step falls through to when no handler here claims it. Supplied
        # by the caller so this module doesn't have to know about the fast path or the
        # reasoning engine, which sit on the other side of it in the ladder.
        self._fallback = fallback
        self._pairing_id = pairing_id
        self._workflows = workflows_module.Workflows(store)
        self._triggers = triggers_module.TriggerEngine(store)
        # Guards against a workflow that runs itself (directly or through another one).
        self._running_workflows: set[str] = set()

    # ---- helpers -------------------------------------------------------------

    @property
    def _choice_model(self) -> str | None:
        """Which model answers a disambiguation question. The FAST tier: picking one
        item from a visible list is exactly the task engine/ollama_client.py documents
        the 3B as reliable at, and it is the difference between a ~2s and a ~5s pause in
        front of a user waiting to hear what happened."""
        return self._ollama.model_fast if self._ollama is not None else None

    async def _report(self, state: str, detail: str = "") -> None:
        if self._status is not None:
            await self._status(state, detail)

    async def _resolve_browser(self, browser_name: str | None) -> AppEntry | None:
        """Spoken browser name -> the installed app to open it with, or None for "use
        the OS default".

        A named browser goes through the ordinary app catalog and confidence rule, so
        "open youtube on chrome" fails honestly when Chrome isn't installed rather than
        launching something Chrome-adjacent. The whole `AppEntry` comes back because
        passing a URL needs more than a target — see `launch_app_with_args`.
        """
        if browser_name is None:
            return None
        app_name = web_targets.lookup_browser(browser_name)
        if not app_name:  # "" (explicit default) or None (not a browser) -> OS default
            return None
        entry, _ = await apps_tool.resolve_app(
            self._loop, self._controller, app_name,
            ollama=self._ollama, model=self._choice_model, memory=self._memory,
        )
        return entry

    # ---- entry point ---------------------------------------------------------

    async def try_handle(
        self, command_text: str, *, skip_rules: tuple[str, ...] = ()
    ) -> Handled | None:
        """Classifies and runs `command_text`. Returns None when no handler claims it —
        the caller then falls through to the reasoning engine, exactly as before.

        `skip_rules` is passed straight to the classifier and exists for the one case a
        pure classifier can't settle on its own: "run my morning setup" is a workflow if
        that workflow exists and an app launch otherwise. The workflow handler answers
        that question against the store and, when there is no such workflow, re-enters
        here with the workflow rules excluded — the rest of the ladder unchanged.
        """
        classification = intent_module.classify(command_text, skip_rules=skip_rules)
        log.info(
            "intent=%s rule=%s slots=%s", classification.intent.value,
            classification.matched_rule, classification.slots,
        )

        handler = {
            Intent.TAG: self._handle_tag,
            Intent.VOLUME: self._handle_volume,
            Intent.WEB_DESTINATION: self._handle_web_destination,
            Intent.BROWSER_ACTION: self._handle_browser_action,
            Intent.FILE_OPEN: self._handle_file_open,
            Intent.FOLDER_OPEN: self._handle_folder_open,
            Intent.LAUNCH_APP: self._handle_launch_app,
            Intent.SCREEN_READ: self._handle_screen_read,
            Intent.CLICK_ELEMENT: self._handle_click_element,
            Intent.MEMORY: self._handle_memory,
            Intent.SHELL_LOCATION: self._handle_shell_location,
            Intent.SEND_MESSAGE: self._handle_send_message,
            Intent.WORKFLOW: self._handle_workflow,
            Intent.TRIGGER: self._handle_trigger,
        }.get(classification.intent)

        if handler is None:
            return None
        handled = await handler(classification)
        if handled is None:
            # A handler that DECLINES after consulting state it alone could consult (see
            # the docstring). Re-run the ladder without the rule that claimed it.
            rule_family = classification.matched_rule.split(".")[0]
            if rule_family and rule_family not in skip_rules:
                return await self.try_handle(
                    command_text, skip_rules=skip_rules + (rule_family,)
                )
            return None
        await self._learn_from(command_text, classification, handled)
        return handled

    # ---- handlers ------------------------------------------------------------

    async def _handle_volume(self, c) -> Handled:
        if c.get("mode") == "relative":
            direction = c.get("direction")
            key = "media_volume_up" if direction == "up" else "media_volume_down"
            await self._report("running_tool", f"volume_{direction}")
            await self._loop.run_in_executor(None, self._controller.key, key)
            return Handled(f"volume_{direction}", True, f"Volume {direction}.")

        percent = int(c.get("percent", 0))
        clamped = max(0, min(MAX_VOLUME_PERCENT, percent))
        await self._report("running_tool", "set_volume")
        ok = await self._loop.run_in_executor(None, self._controller.set_volume, clamped)
        if not ok:
            return Handled("set_volume", False, "I can't set the volume level on this machine.")
        if clamped != percent:
            return Handled(
                "set_volume", True,
                f"Volume only goes up to {MAX_VOLUME_PERCENT}, so I set it to the maximum.",
                {"percent": clamped, "requested": percent},
            )
        return Handled("set_volume", True, f"Volume set to {clamped} percent.",
                       {"percent": clamped})

    async def _handle_web_destination(self, c) -> Handled:
        url = str(c.get("url"))
        browser_name = c.get("browser")
        await self._report("running_tool", "browser_open")

        entry = await self._resolve_browser(browser_name)
        if entry is None and browser_name is not None and web_targets.lookup_browser(
            str(browser_name)
        ):
            # They named a real browser that isn't installed here. Say that rather than
            # quietly using a different one — "open it in Chrome" is a specific request.
            return Handled(
                "browser_open", False,
                f"I couldn't find {browser_name} on this machine.",
            )

        if entry is not None:
            # A named browser: hand it the URL as an argument so the page opens THERE,
            # not in whatever the OS considers default.
            ok = await self._loop.run_in_executor(
                None, self._controller.launch_app_with_args, entry, url
            )
            if ok:
                return Handled("browser_open", True,
                               f"Opening {c.get('destination')} in {entry.name}.",
                               {"url": url, "browser": entry.name})
            return Handled("browser_open", False,
                           f"I couldn't open {c.get('destination')} in {entry.name}.")

        # Default browser: the OS's own http(s) handler, via the same honest primitive.
        ok = await self._loop.run_in_executor(None, self._controller.launch_app_target, url)
        if ok:
            return Handled("browser_open", True, f"Opening {c.get('destination')}.",
                           {"url": url})
        return Handled("browser_open", False, f"I couldn't open {c.get('destination')}.")

    async def _handle_browser_action(self, c) -> Handled:
        action = c.get("action")

        if action is BrowserAction.SEARCH:
            query = str(c.get("query"))
            await self._report("running_tool", "browser_search")
            result = await self._browser.search({"query": query})
            return Handled("browser_search", result.success, result.message)

        if action is BrowserAction.OPEN_RESULT:
            await self._report("running_tool", "browser_open_result")
            result = await self._browser.open_result({"index": c.get("index", 1)})
            return Handled("browser_open_result", result.success, result.message)

        # SEARCH_AND_OPEN — one action, two Playwright calls. Reported as one outcome
        # because that is what the user asked for; a failure in either half is a failure
        # of the whole thing and is named as such rather than half-reported.
        query = str(c.get("query"))
        await self._report("running_tool", "browser_search")
        search_result = await self._browser.search({"query": query})
        if not search_result.success:
            return Handled("browser_search", False, search_result.message)

        await self._report("running_tool", "browser_open_result")
        open_result = await self._browser.open_result({"index": c.get("index", 1)})
        if not open_result.success:
            return Handled(
                "browser_search", False,
                f"I searched for {query}, but {open_result.message[0].lower()}"
                f"{open_result.message[1:]}",
            )
        return Handled(
            "browser_open_result", True,
            f"Searched for {query} and {open_result.message[0].lower()}"
            f"{open_result.message[1:]}",
        )

    async def _handle_folder_open(self, c) -> Handled:
        folder = str(c.get("folder"))
        await self._report("running_tool", "fs_open")
        result = await fs_tool.fs_open(self._loop, self._controller, {"path": folder})
        return Handled("fs_open", result.success, result.message, result.data)

    async def _handle_file_open(self, c) -> Handled:
        name = str(c.get("name"))
        folder = c.get("folder")

        # Tags first: an exact statement of intent outranks any similarity score.
        tagged = await self._open_if_tagged(name)
        if tagged is not None:
            return tagged

        await self._report("running_tool", "fs_open")
        result = await fs_tool.fs_open(
            self._loop, self._controller, {"path": name},
            folder=str(folder) if folder else None,
        )
        self._remember_opened_file(result)
        return Handled("fs_open", result.success, result.message, result.data)

    async def _handle_launch_app(self, c) -> Handled:
        name = str(c.get("name"))

        # Tags first, again: "open tonight's assignment" is spoken exactly like an app
        # name and there is no way to tell them apart syntactically — but if the user
        # has tagged that phrase, they have already said what it means.
        tagged = await self._open_if_tagged(name)
        if tagged is not None:
            return tagged

        await self._report("running_tool", "open_app")
        result = await apps_tool.open_app(
            self._loop, self._controller, {"name": name},
            ollama=self._ollama, model=self._choice_model, memory=self._memory,
        )
        return Handled("open_app", result.success, result.message, result.data)

    async def _handle_tag(self, c) -> Handled:
        action = c.get("action")

        if action is TagAction.LIST:
            return Handled("tag_list", True, await tags_module.list_tags_message(self._store))

        if action is TagAction.REMOVE:
            phrase = str(c.get("tag"))
            removed, message = await tags_module.remove_tag_message(self._store, phrase)
            if removed or self._memory is None:
                return Handled("tag_remove", removed, message)
            # "forget X" with no such tag: the user may well mean something the agent
            # LEARNED rather than something they tagged. Tags are tried first because an
            # explicit tag outranks an inference about the same phrase — but "there was
            # no such tag" is a dead end when a learned fact by that name does exist.
            forgotten, memory_message = await self._memory.forget(phrase)
            if forgotten:
                return Handled("memory_forget", True, memory_message)
            return Handled("tag_remove", False, message)

        tag = str(c.get("tag"))
        target = c.get("target")

        if target is None:
            # "tag this as X" — the file the session just opened.
            last = self._session.last_file
            if not last:
                return Handled(
                    "tag_set", False,
                    "I'm not sure which file you mean — open it first, then tag it.",
                )
            path = Path(last)
            if not await self._loop.run_in_executor(None, path.exists):
                return Handled("tag_set", False,
                               f"{path.name} isn't there any more, so I can't tag it.")
            return Handled("tag_set", True,
                           await tags_module.set_tag(self._store, tag, path))

        # "tag <partial filename> as X" — resolve the file first, under the same
        # confidence rule as opening one. Tagging the wrong file is quieter than opening
        # the wrong file and lasts longer, so this must not guess either.
        #
        # The target is put through the SAME two normalizations a file-open target gets
        # (spoken punctuation, then peeling off a stated location) rather than being
        # passed through whole. Skipping the second one is what made "tag the latest file
        # in my downloads as today's assignment" tag a file on the Desktop at 85.5: with
        # `folder` hardcoded to None, the words "in my downloads" were scored as part of
        # the file's NAME across every default folder instead of restricting where to
        # look. A stated folder constrains the search before any fuzzy matching happens
        # (engine/file_resolver.py's docstring has the full autopsy).
        name, folder = intent_module.split_folder(
            spoken.normalize_spoken_filename(str(target))
        )
        resolution = await self._loop.run_in_executor(
            None, file_resolver.resolve, self._controller, name, folder
        )
        if resolution.resolved and resolution.path is not None:
            return Handled(
                "tag_set", True,
                await tags_module.set_tag(self._store, tag, resolution.path),
            )
        return Handled(
            "tag_set", False, file_resolver.clarifying_question(name, resolution)
        )

    # ---- screen understanding -------------------------------------------------

    async def _screen_snapshot(self, command: str | None) -> tuple:
        """Enumerate the screen and filter it for `command`. Returns (snapshot, filtered).

        Enumeration is sync and takes ~120-280ms on this machine (platform/windows.py),
        so it goes through the executor like every other controller call — never on the
        event loop.
        """
        snapshot = await self._loop.run_in_executor(None, self._controller.read_screen)
        screen = await self._loop.run_in_executor(None, self._controller.screen_info)
        filtered = screen_context.filter_elements(
            snapshot.elements, command=command, screen=screen
        )
        log.info(
            "screen: %d element(s) -> %d after filtering (interactive=%d, widened=%s)",
            len(snapshot.elements), len(filtered.elements),
            filtered.stats.kept_interactive, filtered.widened,
        )
        return snapshot, filtered

    async def _handle_screen_read(self, c) -> Handled:
        await self._report("running_tool", "read_screen")
        snapshot, filtered = await self._screen_snapshot(None)
        message = screen_context.describe_for_user(snapshot, filtered.elements)
        return Handled(
            "read_screen", bool(filtered.elements), message,
            {"window": snapshot.window_title, "count": len(filtered.elements)},
        )

    async def _handle_click_element(self, c) -> Handled:
        """"Click the settings button" — resolve it semantically, or ask.

        The three outcomes are the confidence rule's, unchanged from app resolution
        (engine/element_resolver.py): a clear winner is clicked, a close call becomes a
        question, and nothing plausible is reported as not being there. There is no
        fourth branch where a best guess gets clicked, and that is the entire point —
        clicking the wrong control is silent, immediate, and sometimes destructive.
        """
        description = str(c.get("description"))
        await self._report("running_tool", "click_element")

        snapshot, filtered = await self._screen_snapshot(description)
        if not snapshot.elements:
            return Handled(
                "click_element", False,
                "I can't read what's on screen right now.",
            )

        resolution = element_resolver.resolve(description, filtered.elements)

        if resolution.resolved and resolution.element is not None:
            element = resolution.element
            ok = await self._loop.run_in_executor(
                None, self._controller.click_element_at, element
            )
            label = element.label()
            if ok:
                return Handled(
                    "click_element", True, f"Clicked {label}.",
                    {"element": label, "control_type": element.control_type},
                )
            return Handled("click_element", False, f"I found {label} but couldn't click it.")

        if resolution.outcome is element_resolver.Outcome.AMBIGUOUS:
            return Handled(
                "click_element", False,
                element_resolver.clarifying_question(description, resolution),
                {"ambiguous": True,
                 "candidates": [e.label() for e in resolution.candidates]},
            )

        return Handled(
            "click_element", False,
            element_resolver.not_found_message(description, snapshot.window_title),
        )

    # ---- system locations and drives ------------------------------------------

    async def _handle_shell_location(self, c) -> Handled | None:
        """"open this pc" / "open local disk E" / "bluetooth settings".

        Deterministic end to end: `engine/shell_targets.py` decides WHAT was asked for
        and the controller knows what that means here. No scoring is involved anywhere on
        this path, which is the point — these are the commands that have exact answers,
        and routing them through the app resolver is what produced "local disk f" ->
        Local Security Policy.

        Returns None only when the phrase turns out not to be a shell target after all
        (a drive-shaped phrase the classifier claimed optimistically), so the rest of the
        ladder still gets its turn.
        """
        target = str(c.get("target"))
        await self._report("running_tool", "open_location")
        result = await self._loop.run_in_executor(
            None, shell_targets.open_target, self._controller, target
        )

        if result.outcome is shell_targets.Outcome.NOT_MINE:
            return None
        return Handled(
            "open_location",
            result.outcome is shell_targets.Outcome.OPENED,
            result.message,
            {"target": result.target, "phrase": target},
        )

    # ---- messaging: the highest-consequence action in the system ----------------

    async def _handle_send_message(self, c) -> Handled:
        """"send the file tagged tonight's assignment to Connor Allan on WhatsApp".

        Every decision — which app, which file, which contact, and whether to send at all
        — belongs to `messaging/flow.py`, which is app-agnostic and where the confirmation
        gate lives. This handler's whole job is to hand over the slots and turn the result
        into a `Handled`, so that adding a second messaging app never touches this file.
        """
        flow = MessagingFlow(
            controller=self._controller,
            store=self._store,
            loop=self._loop,
            confirm=self._confirm,
            status=self._status,
        )
        outcome = await flow.send(
            contact_query=str(c.get("contact") or ""),
            app_name=c.get("app"),
            text=c.get("message"),
            file_query=c.get("file"),
            file_folder=c.get("folder"),
        )
        return Handled("send_message", outcome.success, outcome.message, outcome.data)

    # ---- workflows ---------------------------------------------------------------

    async def _handle_workflow(self, c) -> Handled | None:
        """Create/list/run/delete a named sequence.

        Returns None (rather than a failure) for a RUN of something that isn't a workflow,
        which is what lets `try_handle` re-classify "run my morning setup" as an app
        launch. An explicitly-named workflow ("run the workflow called X") does NOT get
        that treatment — the user said the word "workflow", so "you don't have one called
        X" is the answer, not a silent attempt to launch an app by that name.
        """
        action = c.get("action")

        if action is WorkflowAction.LIST:
            return Handled("workflow_list", True, await self._workflows.list_message())

        if action is WorkflowAction.DELETE:
            removed, message = await self._workflows.delete(str(c.get("name")))
            return Handled("workflow_delete", removed, message)

        if action is WorkflowAction.CREATE:
            steps = [str(step) for step in (c.get("steps") or [])]
            ok, message = await self._workflows.create(str(c.get("name")), steps)
            return Handled("workflow_create", ok, message)

        if action is WorkflowAction.CREATE_FROM_RECENT:
            if self._pairing_id is None:
                return Handled(
                    "workflow_create", False,
                    "I can't look back at what we just did in this session.",
                )
            ok, message = await self._workflows.create_from_recent(
                str(c.get("name")), self._pairing_id
            )
            return Handled("workflow_create", ok, message)

        return await self._run_workflow(c)

    async def _run_workflow(self, c) -> Handled | None:
        name = str(c.get("name"))
        workflow, question = await self._workflows.resolve(name)

        if workflow is None:
            if question is not None:
                return Handled("workflow_run", False, question)
            if c.matched_rule == "workflow.run_named":
                return Handled(
                    "workflow_run", False, f"You don't have a workflow called '{name}'."
                )
            return None  # not a workflow at all — let the rest of the ladder try

        key = str(workflow["name"])
        if key in self._running_workflows:
            # A workflow that runs itself, directly or through another one. Refused by
            # name rather than allowed to recurse until something else breaks.
            return Handled(
                "workflow_run", False,
                f"'{workflow['display_name']}' tries to run itself, so I stopped.",
            )

        await self._report("running_tool", "workflow_run")
        self._running_workflows.add(key)
        try:
            report = await self._workflows.run(workflow, self._run_step)
        finally:
            self._running_workflows.discard(key)

        return Handled(
            "workflow_run", report.success, report.message(),
            {
                "workflow": workflow["display_name"],
                "completed": [o.command for o in report.completed],
                "failed_step": report.failed.command if report.failed else None,
                "skipped": list(report.skipped),
            },
        )

    async def _run_step(self, command: str) -> workflows_module.StepResult:
        """One workflow step, through the ordinary ladder.

        A step is a COMMAND, not a pre-authorized action: it re-enters `try_handle`, so a
        step that sends a file reaches `messaging/flow.py` and its confirmation gate
        exactly as if it had just been spoken. That is the property that makes saving a
        sequence safe (engine/workflows.py's docstring).
        """
        handled = await self.try_handle(command)
        if handled is None and self._fallback is not None:
            handled = await self._fallback(command)
        if handled is None:
            return workflows_module.StepResult(
                False, f"I don't know how to do that step: {command}."
            )
        return workflows_module.StepResult(handled.success, handled.message)

    # ---- triggers ----------------------------------------------------------------

    async def _handle_trigger(self, c) -> Handled:
        """"message me on my phone whenever my computer starts"."""
        action = c.get("action")

        if action is TriggerAction.LIST:
            return Handled("trigger_list", True, await self._triggers.list_message())

        if action is TriggerAction.DELETE:
            removed, message = await self._triggers.delete(str(c.get("event")))
            return Handled("trigger_delete", removed, message)

        created, message = await self._triggers.create(
            str(c.get("event")), c.get("message") and str(c.get("message"))
        )
        return Handled("trigger_create", created, message)

    # ---- learned memory: inspect and correct -----------------------------------

    async def _handle_memory(self, c) -> Handled:
        """The guardrail made reachable by voice.

        Auto-learning that cannot be seen or undone is how an assistant becomes
        confidently wrong permanently — the user's only recourse would be finding and
        deleting a SQLite file. These four commands are what make the learning in
        `engine/memory.py` legitimate rather than merely convenient.
        """
        if self._memory is None:
            return Handled("memory", False, "I'm not keeping any memory at the moment.")

        action = c.get("action")

        if action is MemoryAction.LIST:
            about = c.get("about")
            message = await self._memory.describe(str(about) if about else None)
            return Handled("memory_list", True, message)

        if action is MemoryAction.FORGET_ALL:
            removed, message = await self._memory.forget_all()
            return Handled("memory_forget", removed > 0, message)

        if action is MemoryAction.FORGET:
            removed, message = await self._memory.forget(str(c.get("subject")))
            return Handled("memory_forget", removed > 0, message)

        return await self._apply_correction(str(c.get("correction")))

    async def _apply_correction(self, corrected: str) -> Handled:
        """"No, I meant WhatsApp" — learn it, then actually do it.

        Two halves, and the second is what makes this a command rather than a note. The
        correction is written against the phrase from the PREVIOUS command, so the next
        time that phrase is said it is an exact hit on the user's own answer rather than
        a fuzzy match on the agent's. Then the corrected command is executed, because a
        user who says "no, I meant X" is asking for X now, not filing a bug report.
        """
        assert self._memory is not None
        previous = self._session.last

        if previous is not None and previous.transcript:
            wrong_phrase = self._corrected_phrase(previous.transcript)
            if wrong_phrase:
                await self._memory.learn_correction(wrong_phrase, corrected)
                log.info("learned correction: %r -> %r", wrong_phrase, corrected)

        # Re-run as an ordinary command. `try_handle` re-enters the full ladder, and the
        # correction just written means the app resolver now hits it exactly.
        redo = await self.try_handle(f"open {corrected}")

        # If that landed on a real app, re-record the correction against the CATALOG's
        # name rather than the user's phrasing. Speech has no capitalization and the
        # classifier lowercases, so the correction would otherwise be stored as "spotify"
        # — functionally fine (every lookup is case-insensitive) but wrong the moment it
        # is read back to the user in "what have you learned".
        if redo is not None and redo.success and previous is not None:
            canonical = (redo.data or {}).get("app")
            wrong_phrase = self._corrected_phrase(previous.transcript or "")
            if canonical and wrong_phrase and canonical.lower() != corrected.lower():
                await self._memory.learn_correction(wrong_phrase, str(canonical))

        if redo is not None:
            return Handled(redo.action, redo.success, redo.message, redo.data)
        return Handled("memory_correct", True, f"Got it — {corrected} it is.")

    @staticmethod
    def _corrected_phrase(previous_transcript: str) -> str:
        """The part of the previous command the correction is ABOUT.

        The verb is not what was wrong — "open spotifer" was wrong about *spotifer*, not
        about *open* — so the target is what gets remembered. Falls back to the whole
        transcript when there is no recognizable verb, which is the safe direction: a
        slightly-too-broad correction key still produces the right answer, it just
        matches fewer future utterances.
        """
        classification = intent_module.classify(previous_transcript)
        for slot in ("name", "destination", "description", "target"):
            value = classification.get(slot)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return intent_module.normalize(previous_transcript)

    # ---- automatic learning ----------------------------------------------------

    async def _learn_from(self, command_text: str, classification, handled: Handled) -> None:
        """Write back whatever this command taught. Called for every handled command.

        Deliberately narrow. The temptation is to record everything that happened, which
        produces a log rather than a memory and then costs real latency to search. Only
        facts that will CHANGE a future decision are kept:

          * a folder alias's real path (machine-specific — OneDrive redirects several of
            them on this very machine, so the classic profile path is wrong here)
          * which browser actually opened a web destination
          * that a named app isn't installed but the same name IS a known website, which
            is the "no YouTube app, use the browser" fact in its useful form
          * the tool that satisfied this SHAPE of command

        Never raises: `Memory` swallows its own failures, and a learning bug must not be
        able to fail a command the user asked for.
        """
        if self._memory is None:
            return

        # A memory command teaches nothing about the world — recording "'forget
        # everything' is usually handled with memory_forget" would repopulate the store
        # the user just asked to empty, which is both useless and confusing to see in
        # the next "what have you learned".
        if classification.intent is Intent.MEMORY:
            return

        if handled.success:
            await self._memory.learn_pattern(
                memory_module.command_shape(command_text), handled.action
            )

        data = handled.data or {}

        if handled.action == "fs_open" and handled.success:
            folder = classification.get("folder")
            path = data.get("path")
            if folder and path:
                await self._memory.learn_folder_path(str(folder), str(path))

        if handled.action == "browser_open" and handled.success:
            browser = data.get("browser")
            if browser:
                await self._memory.learn_default_browser(str(browser))

        if handled.action == "open_app" and not handled.success:
            name = classification.get("name")
            # Normalized as well as raw: people say "open the youtube app", and it is
            # the stripped "youtube" that the web-destination table knows about. Missing
            # that is missing the whole point of the fact.
            spoken_name = (
                app_resolver.normalize_spoken_app_name(name) if isinstance(name, str) else ""
            )
            if isinstance(name, str) and (
                web_targets.lookup_web_target(name) or web_targets.lookup_web_target(spoken_name)
            ):
                # The one case where "you don't have that app" is genuinely actionable:
                # the name is also a website, so next time the answer is the browser.
                await self._memory.learn_missing_app(name)

    # ---- shared sub-steps ----------------------------------------------------

    async def _open_if_tagged(self, name: str) -> Handled | None:
        """Opens `name` if it is a known tag. Returns None if it isn't one, so the
        caller carries on down the ladder — a phrase that isn't a tag is not an error."""
        resolution = await tags_module.resolve_tag(self._store, name)

        if resolution.status is tags_module.TagLookup.NO_TAG:
            return None

        if resolution.status is tags_module.TagLookup.MISSING_FILE:
            # Deliberately terminal: the user named a tag, the tag exists, and its file
            # is gone. Falling through to fuzzy search here would answer a question they
            # didn't ask, possibly by opening a different file with a similar name.
            return Handled(
                "tag_open", False, tags_module.missing_file_message(resolution)
            )

        assert resolution.path is not None
        await self._report("running_tool", "fs_open")
        ok = await self._loop.run_in_executor(
            None, self._controller.launch_app_target, str(resolution.path)
        )
        if ok:
            self._session.record_file(str(resolution.path))
            return Handled(
                "fs_open", True, f"Opening {resolution.path.name}.",
                {"path": str(resolution.path), "tag": resolution.display_tag},
            )
        return Handled("fs_open", False, f"I couldn't open {resolution.path.name}.")

    def _remember_opened_file(self, result: ToolResult) -> None:
        """Records what was opened so a later "tag this as X" has a referent."""
        if result.success and isinstance(result.data, dict):
            path = result.data.get("path")
            if path:
                self._session.record_file(str(path))
