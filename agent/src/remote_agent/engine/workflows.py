"""Named sequences of commands — "Nebula, do my morning setup".

A workflow is stored as the USER'S OWN UTTERANCES, not as resolved actions, and that one
decision carries every property that matters:

  * **It cannot become a way to pre-authorize anything.** Running a workflow re-enters
    the same router a spoken command enters, so a step that sends a file still hits
    `messaging/flow.py`'s confirmation gate, still resolves its contact under the
    confidence rule, and still refuses when it can't decide. Saving a sequence records
    what to ask for, never permission to do it (docs/SECURITY.md §3 — the phone never
    decides tier and neither does a saved list).
  * **It stays correct as the machine changes.** "open chrome" resolved to a path in
    March is wrong after Chrome updates; "open chrome" re-resolved today is not.
  * **It is inspectable by voice.** "list my workflows" can read back the same words the
    user said, because they are what was stored.

The cost is that a step can fail at run time in ways it didn't when it was recorded, so
the honest reporting of a partial run is not a nicety here — it is the thing that makes
the design safe to use. `RunReport` therefore carries what completed, what failed, and
what was never attempted, and `run()` STOPS at the first failure rather than continuing:
a morning setup whose second step failed is not a morning setup with a gap, it is a
sequence whose remaining steps may well depend on the one that didn't happen.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..store.db import Store
from . import matching

log = logging.getLogger(__name__)

#: How many recent actions "remember this as ..." looks back over.
RECENT_ACTION_WINDOW = 25
#: And how many of them can become steps — a workflow is a routine, not a session log.
MAX_RECORDED_STEPS = 10
MAX_NAMED_ALTERNATIVES = 3

#: Actions that are ABOUT the agent rather than things it did to the machine. Replaying
#: them would be meaningless ("list my tags") or actively wrong ("remember this as ..."
#: recording itself), so they are never turned into steps.
_NOT_REPLAYABLE = frozenset({
    "workflow_create", "workflow_list", "workflow_delete", "workflow_run",
    "trigger_create", "trigger_list", "trigger_delete",
    "tag_list", "memory_list", "memory_forget", "memory_correct",
    "undo", "no_match", "ask_user", "cannot_do",
})


@dataclass(frozen=True)
class StepOutcome:
    index: int  # 1-based, as it is spoken back ("step 2 of 4")
    command: str
    success: bool
    message: str


@dataclass(frozen=True)
class RunReport:
    """What a run actually did. Deliberately keeps the steps that were never ATTEMPTED
    as well as the ones that ran — "3 of 5" is only meaningful alongside "and I stopped
    at step 3", which is what stops a partial run reading as a complete one."""

    name: str
    outcomes: tuple[StepOutcome, ...]
    skipped: tuple[str, ...]

    @property
    def failed(self) -> StepOutcome | None:
        return next((o for o in self.outcomes if not o.success), None)

    @property
    def completed(self) -> tuple[StepOutcome, ...]:
        return tuple(o for o in self.outcomes if o.success)

    @property
    def success(self) -> bool:
        return self.failed is None and bool(self.outcomes)

    def message(self) -> str:
        """What gets spoken. Names the failing step, what it was, and what did complete —
        in that order, because the failure is the part the user has to act on."""
        total = len(self.outcomes) + len(self.skipped)
        if not self.outcomes:
            return f"'{self.name}' has no steps to run."
        failure = self.failed
        if failure is None:
            return f"Done — ran all {total} steps of '{self.name}'."

        done = failure.index - 1
        parts = [
            (
                f"'{self.name}' stopped at step {failure.index} of {total} "
                f"(\"{failure.command}\"): {failure.message}"
            )
        ]
        if done:
            finished = ", ".join(f'"{o.command}"' for o in self.completed)
            parts.append(f"{done} step{'s' if done != 1 else ''} did run: {finished}.")
        else:
            parts.append("Nothing ran before that.")
        if self.skipped:
            parts.append(
                f"I didn't try the remaining {len(self.skipped)} "
                f"step{'s' if len(self.skipped) != 1 else ''}."
            )
        return " ".join(parts)


@dataclass(frozen=True)
class StepResult:
    """What a runner reports back for one step. Mirrors `commands.Handled`'s shape
    without importing it — `engine/commands.py` imports THIS module, not the reverse."""

    success: bool
    message: str


Runner = Callable[[str], Awaitable[StepResult]]


class Workflows:
    """Policy around `store/db.py`'s `workflows` tables."""

    def __init__(self, store: Store) -> None:
        self._store = store

    # ---- create ---------------------------------------------------------------

    async def create(self, name: str, steps: list[str]) -> tuple[bool, str]:
        clean = [" ".join(step.split()) for step in steps if step.strip()]
        if not name.strip():
            return False, "I need a name for that workflow."
        if not clean:
            return False, (
                f"I didn't catch any steps for '{name}'. Try \"create a workflow called "
                f"{name} that does\" and then the commands, separated by 'and'."
            )
        await self._store.set_workflow(name, clean)
        log.info("workflow %r saved with %d step(s)", name, len(clean))
        listed = ", ".join(f'"{step}"' for step in clean)
        return True, f"Saved '{name.strip()}' with {len(clean)} steps: {listed}."

    async def create_from_recent(
        self, name: str, pairing_id: int, *, limit: int = MAX_RECORDED_STEPS
    ) -> tuple[bool, str]:
        """"remember this as my morning setup" — build the steps from what just happened.

        Reads `action_log`, which already records every executed command with the
        transcript that produced it, so nothing new has to be recorded "just in case" and
        the feature works for a sequence the user didn't plan to save when they ran it.

        Only SUCCESSFUL, replayable steps are kept. A failed command is not part of a
        routine the user wants repeated, and consecutive duplicates (a command retried
        after a mishearing) collapse to one — replaying a retry would open the same app
        twice.
        """
        rows = await self._store.get_recent_actions(pairing_id, limit=RECENT_ACTION_WINDOW)
        steps: list[str] = []
        for row in reversed(rows):  # get_recent_actions is newest-first
            if row["outcome"] != "success" or row["action"] in _NOT_REPLAYABLE:
                continue
            transcript = (row["transcript"] or "").strip()
            if not transcript:
                continue
            if steps and steps[-1].lower() == transcript.lower():
                continue
            steps.append(transcript)

        steps = steps[-limit:]
        if not steps:
            return False, (
                "I don't have anything recent to save — run the commands first, then "
                "tell me to remember them."
            )
        return await self.create(name, steps)

    # ---- read -----------------------------------------------------------------

    async def get(self, name: str) -> dict | None:
        return await self._store.get_workflow(name)

    async def resolve(self, name: str) -> tuple[dict | None, str | None]:
        """(workflow, None) for a clear match, (None, question) when several are close,
        or (None, None) when nothing plausible matches at all.

        The third outcome is distinct on purpose: "no such workflow" is what lets
        `engine/commands.py` re-classify "run my morning setup" as something else
        entirely rather than insisting it was a workflow that has gone missing.
        """
        exact = await self._store.get_workflow(name)
        if exact is not None:
            return exact, None

        rows = await self._store.list_workflows()
        if not rows:
            return None, None

        result = matching.best_match(name, [(row, row["display_name"]) for row in rows])
        if result.resolved and result.best is not None:
            return result.best.item, None
        if result.confidence is matching.Confidence.AMBIGUOUS:
            named = [scored.item["display_name"] for scored in
                     result.candidates[:MAX_NAMED_ALTERNATIVES]]
            joined = ", ".join(named[:-1]) + f", or {named[-1]}" if len(named) > 1 else named[0]
            return None, f"I have more than one workflow like that: {joined}. Which one?"
        return None, None

    async def list_message(self) -> str:
        rows = await self._store.list_workflows()
        if not rows:
            return "You haven't saved any workflows yet."
        described = [
            f"{row['display_name']} ({len(row['steps'])} step"
            f"{'s' if len(row['steps']) != 1 else ''})"
            for row in rows
        ]
        if len(described) == 1:
            return f"You have one workflow: {described[0]}."
        return f"You have {len(described)} workflows: " + ", ".join(described) + "."

    async def describe(self, name: str) -> str:
        row = await self._store.get_workflow(name)
        if row is None:
            return f"You don't have a workflow called '{name}'."
        steps = ", ".join(f'"{step}"' for step in row["steps"])
        return f"'{row['display_name']}' runs: {steps}."

    # ---- delete ---------------------------------------------------------------

    async def delete(self, name: str) -> tuple[bool, str]:
        removed = await self._store.delete_workflow(name)
        if removed:
            return True, f"Deleted the workflow '{name.strip()}'."
        return False, f"You don't have a workflow called '{name.strip()}'."

    # ---- run ------------------------------------------------------------------

    async def run(self, workflow: dict, runner: Runner) -> RunReport:
        """Run each step through `runner`, stopping at the first failure.

        `runner` is supplied by the caller and is what re-enters the ordinary command
        ladder — this module deliberately cannot execute anything itself, which is what
        guarantees a saved step gets exactly the same treatment (including the
        confirmation gate) as a spoken one.
        """
        name = workflow["display_name"]
        steps: list[str] = list(workflow["steps"])
        outcomes: list[StepOutcome] = []

        for index, command in enumerate(steps, start=1):
            log.info("workflow %r step %d/%d: %r", name, index, len(steps), command)
            result = await runner(command)
            outcomes.append(StepOutcome(index, command, result.success, result.message))
            if not result.success:
                skipped = tuple(steps[index:])
                log.warning("workflow %r failed at step %d (%r): %s",
                            name, index, command, result.message)
                return RunReport(name, tuple(outcomes), skipped)

        await self._store.touch_workflow(workflow["name"])
        return RunReport(name, tuple(outcomes), ())
