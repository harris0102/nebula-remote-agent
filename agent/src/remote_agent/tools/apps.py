"""open_app — launches an application by SPOKEN name, via `PlatformController` only
(agent/CLAUDE.md's portability boundary: nothing here touches Windows directly).

The tool's job is no longer "hand a string to the OS and hope". It runs the layered
resolution ladder from engine/app_resolver.py — exact, then fuzzy with a confidence
rule, then (only if those genuinely can't decide) the LLM — and turns each possible
outcome into an honest `ToolResult`:

  * a clear match          -> launch it, report which app was launched
  * ambiguous or semantic  -> ask the local model to pick from the real candidates
  * the model declines     -> a QUESTION naming the alternatives, not a guess
  * nothing plausible      -> say so, with the name that wasn't found

The one thing it will not do is launch something the user didn't ask for. That was the
old behavior's real failure: `launch_app` ended in a literal ShellExecute of whatever
string arrived, so an unrecognized name became a launch attempt on a sentence.

Phase 5 adds a rung ABOVE all of these: `engine/memory.py`. A phrase the agent has
already resolved once ("whazzap") is looked up as an exact dictionary hit before any
scoring happens, which skips the phonetic matcher AND the ~2s model call that originally
resolved it. The learning is automatic — a resolution that cost fuzzy matching or a model
call is written back — and it is self-correcting in both directions: an alias pointing at
an app that has since been uninstalled is dropped at lookup rather than failing forever,
and a remembered "you don't have that app" is dropped the moment the app appears in the
catalog. Memory is optional everywhere here; passing `memory=None` gives exactly the
behaviour that existed before it.
"""

from __future__ import annotations

import asyncio
import logging

from ..engine import app_resolver
from ..engine import memory as memory_module
from ..engine.app_resolver import Outcome
from ..platform.base import AppEntry, PlatformController
from .base import ToolResult

log = logging.getLogger(__name__)

# What the escalating model is asked. Phrased as "which INSTALLED application" so the
# model picks from the list rather than proposing something plausible-but-absent.
_CHOICE_QUESTION = (
    'The user asked to open "{name}". Which of these installed applications did they mean?'
)


async def _catalog(
    loop: asyncio.AbstractEventLoop, controller: PlatformController
) -> tuple[AppEntry, ...]:
    # Building the catalog touches the registry, the filesystem and COM — sync and
    # potentially slow, so never on the event loop (agent/CLAUDE.md). The controller
    # caches it, so this is only expensive once.
    return await loop.run_in_executor(None, controller.app_catalog)


async def _from_memory(
    loop: asyncio.AbstractEventLoop,
    controller: PlatformController,
    name: str,
    catalog: tuple[AppEntry, ...],
    memory,
) -> AppEntry | None:
    """Layer 0: has this exact phrase been resolved before?

    The point of this rung is that it is FREE — a dictionary lookup instead of the
    phonetic scoring and possible model call that produced the answer the first time. It
    is also where a remembered fact gets checked against reality: if the alias names an
    app that is no longer installed, the fact is stale, and the honest response is to
    forget it and let the full ladder run again rather than to keep resolving to
    something that cannot be launched.
    """
    if memory is None:
        return None

    remembered = await memory.resolve_alias(name)
    if remembered is None:
        return None

    entry = app_resolver.find_by_name(catalog, remembered)
    if entry is not None:
        await memory.note_success(memory_module.Kind.ALIAS, name)
        log.info("app %r -> %r from memory (no scoring, no model)", name, entry.name)
        return entry

    dropped = await memory.note_failure(memory_module.Kind.ALIAS, name)
    log.info(
        "remembered alias %r -> %r is stale (not in the catalog)%s",
        name, remembered, " — forgotten" if dropped else "",
    )
    return None


async def _learn_from_resolution(
    name: str,
    entry: AppEntry | None,
    resolution,
    catalog,
    memory,
    evidence: memory_module.Evidence | None = None,
) -> None:
    """Write back what this resolution taught, if anything.

    Two lessons are worth keeping and one is not. A successful resolution that required
    fuzzy matching or the model is worth an alias — that is the work being saved next
    time. A resolution that found NOTHING is worth an environment fact, because "there is
    no YouTube app on this machine" is the thing that lets a later command go straight to
    the browser instead of failing the same way again. An exact match teaches nothing:
    the catalog already says it.
    """
    if memory is None:
        return

    if entry is not None:
        if app_resolver.normalize_spoken_app_name(name) != entry.name.strip().lower():
            # WHICH rung produced this matters now. A similarity score and a model pick
            # are both the agent's own inference, so both are recorded provisionally and
            # need the user's behaviour to back them up before they are acted on
            # (engine/memory.py). Passing the evidence through is what lets that layer
            # tell them apart from a correction.
            await memory.learn_alias(
                name, entry.name,
                evidence=evidence or memory_module.Evidence.FUZZY,
            )
        # The app exists. If we had previously learned it did NOT, that fact is now
        # false — drop it rather than letting it contradict the catalog forever.
        await memory.forget_env_missing_app(name)
        return

    if resolution.outcome is Outcome.NONE and not resolution.candidates:
        await memory.learn_missing_app(name)


async def resolve_app(
    loop: asyncio.AbstractEventLoop,
    controller: PlatformController,
    name: str,
    *,
    ollama=None,
    model: str | None = None,
    memory=None,
) -> tuple[AppEntry | None, app_resolver.AppResolution]:
    """Runs the full ladder and returns `(entry_to_launch_or_None, resolution)`.

    Split out from `open_app` so other callers that need an app resolved WITHOUT
    launching it — resolving which browser to use for a web destination, for instance —
    get the identical confidence behavior rather than a second, subtly different copy.
    """
    catalog = await _catalog(loop, controller)

    remembered = await _from_memory(loop, controller, name, catalog, memory)
    if remembered is not None:
        return remembered, app_resolver.AppResolution(
            app_resolver.Outcome.RESOLVED, remembered, (remembered,), "remembered"
        )

    resolution = app_resolver.resolve(name, catalog)
    if resolution.resolved:
        await _learn_from_resolution(name, resolution.entry, resolution, catalog, memory)
        return resolution.entry, resolution

    # The catalog couldn't decide. Before escalating or asking, consult the controller's
    # CURATED alias table — an exact, hand-written answer that outranks an inconclusive
    # similarity score.
    #
    # This ordering is a bug fix. The alias table was only ever reached when the catalog
    # matched *nothing at all*, so a phrase that fuzzy-matched something irrelevant
    # (`Outcome.AMBIGUOUS`) became a question while the exact answer sat unread one layer
    # away. "this pc" did precisely that. Nothing is LEARNED from an alias hit: the table
    # is already the fast path, so an alias row would only duplicate it.
    alias_target = await loop.run_in_executor(None, controller.resolve_app_alias, name)
    if alias_target:
        log.info("app %r -> %r via the controller's curated alias table", name, alias_target)
        entry = AppEntry(name=name.strip(), target=alias_target, source="alias")
        return entry, app_resolver.AppResolution(
            app_resolver.Outcome.RESOLVED, entry, (entry,), "curated alias"
        )

    if ollama is None or model is None or not resolution.candidates:
        await _learn_from_resolution(name, None, resolution, catalog, memory)
        return None, resolution

    chosen_name = await ollama.choose(
        model=model,
        question=_CHOICE_QUESTION.format(name=name),
        options=[entry.name for entry in resolution.candidates],
    )
    if chosen_name is None:
        log.info("LLM declined to pick an app for %r", name)
        return None, resolution

    entry = app_resolver.find_by_name(catalog, chosen_name)
    if entry is None:
        # `choose` already constrains the answer to the offered list, so this means the
        # catalog changed underneath us. Decline rather than improvise.
        log.warning("LLM chose %r which is no longer in the catalog", chosen_name)
        return None, resolution

    # The model SUGGESTS; the agent decides (CLAUDE.md's security rule). When the user
    # NAMED an app, a pick unrelated to that name is the model free-associating, not
    # resolving — see app_resolver.is_description.
    if not app_resolver.pick_is_plausible(name, entry):
        log.info(
            "LLM suggested %r for named app %r — too unrelated to launch unasked",
            entry.name, name,
        )
        return None, app_resolver.AppResolution(
            resolution.outcome, None, resolution.candidates, resolution.detail,
            suggestion=entry,
        )

    log.info("app %r -> %r via LLM escalation", name, entry.name)
    # The expensive path just produced an answer; NOTING it is what will stop the next
    # identical phrase from paying for the same model call — once the user's behaviour
    # has confirmed it. A model pick is still an inference, so it starts provisional.
    await _learn_from_resolution(
        name, entry, resolution, catalog, memory, memory_module.Evidence.MODEL
    )
    return entry, resolution


async def open_app(
    loop: asyncio.AbstractEventLoop,
    controller: PlatformController,
    args: dict,
    *,
    ollama=None,
    model: str | None = None,
    memory=None,
) -> ToolResult:
    name = args["name"]
    entry, resolution = await resolve_app(
        loop, controller, name, ollama=ollama, model=model, memory=memory
    )

    if entry is not None:
        ok = await loop.run_in_executor(None, controller.launch_app_target, entry.target)
        if ok:
            return ToolResult(success=True, message=f"Opened {entry.name}.",
                              data={"app": entry.name})
        # Resolution was fine, launching wasn't. If that resolution came from memory,
        # the remembered answer is what failed in practice — count it, so an alias that
        # keeps failing is dropped instead of being retried forever.
        if memory is not None:
            await memory.note_failure(memory_module.Kind.ALIAS, name)
        return ToolResult(success=False, message=f"I found {entry.name} but couldn't start it.")

    if resolution.suggestion is not None:
        # The model had an idea; it just wasn't good enough to act on unasked.
        return ToolResult(
            success=False,
            message=app_resolver.not_installed_message(name, resolution.suggestion),
            data={"suggestion": resolution.suggestion.name},
        )

    if resolution.outcome is Outcome.NONE and not resolution.candidates:
        # Nothing in the catalog resembled it. Fall back to the controller's own
        # resolution ONCE — it knows curated shell aliases ("settings", "my pc",
        # "recycle bin") that are not applications and so are not in any catalog.
        ok = await loop.run_in_executor(None, controller.launch_app, name)
        if ok:
            return ToolResult(success=True, message=f"Opened {name}.", data={"app": name})
        return ToolResult(success=False, message=f"I couldn't find an app called {name}.")

    # Ambiguous, or the model declined: ask, never guess (engine/matching.py).
    return ToolResult(
        success=False,
        message=app_resolver.clarifying_question(name, resolution),
        data={"ambiguous": True, "candidates": [e.name for e in resolution.candidates[:5]]},
    )
