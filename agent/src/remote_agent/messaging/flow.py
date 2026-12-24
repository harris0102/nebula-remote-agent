"""The order of operations for sending a message — and the gate nothing gets past.

This module holds every decision; `whatsapp.py` holds every click. That split is what
makes the safety properties testable: the confidence rule, the confirmation gate, and the
"did it actually send" check are all exercised here against a fake `MessagingApp`, with
no desktop involved (tests/test_messaging.py).

The sequence, and why it is in this order:

  1. **Which app.** An unrecognized app name is a question, not a default (registry.py).
  2. **Is the app usable at all** — installed, signed in. Asked FIRST so "WhatsApp isn't
     installed" is said before the user is asked to approve a send that cannot happen.
  3. **Resolve the file**, through the same tag -> literal path -> fuzzy-name chain that
     opening a file uses (`engine/tags.py`, `engine/file_resolver.py`). Before the app is
     even opened: a file that can't be resolved is a question, and asking it costs
     nothing, whereas opening WhatsApp first would be a visible side effect of a command
     that was never going to complete.
  4. **Resolve the contact**, under `engine/matching.py`'s confidence rule — the same
     rule that refuses to choose between Teams and Steam, applied where a wrong choice
     matters most. "Connor Allan" and "Conor Allen" are a QUESTION.
  5. **Confirm.** `agent.confirm` with the resolved contact and the resolved file path
     shown as separate labelled facts, and an explicit approval required.
  6. **Send**, then **verify** by reading the message back out of the conversation.

Step 5 is not conditional on anything the model, the router, or this module decides on
the day: `security/tiers.py` classifies `send_message` as sensitive, and this module
reads that classification. There is deliberately no code path from a resolved contact to
a keystroke that does not pass through an approved confirmation — including the path a
saved workflow takes, since a workflow step re-enters the router and arrives here exactly
like a spoken command (that is why workflows store utterances, not resolved actions).

If no confirmation channel exists at all (`confirm=None` — a session that cannot ask),
the send is REFUSED. That is the fail-closed direction from SECURITY.md §4: an
unaskable question is not an implied yes.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..engine import file_resolver, matching
from ..engine import tags as tags_module
from ..platform.base import PlatformController
from ..security import tiers
from ..security.tiers import Tier
from ..store.db import Store
from . import registry
from .base import Contact, MessagingApp

log = logging.getLogger(__name__)

#: The action name this flow reports, and the key `security/tiers.py` classifies.
ACTION = "send_message"

# (action, prompt, details) -> approved. `details` is the labelled key/value facts the
# phone renders as rows — see shared/protocol/messages.py's AgentConfirm.
ConfirmFn = Callable[[str, str, dict[str, str]], Awaitable[bool]]
StatusFn = Callable[[str, str], Awaitable[None]]

MAX_CONTACT_CANDIDATES = 8
MAX_NAMED_ALTERNATIVES = 3

# Two contacts whose NAMES score at least this against EACH OTHER are confusable by
# construction — "Connor Allan" and "Conor Allen" score 90. See `resolve_contact`.
CONTACT_CONFUSABLE_SCORE = matching.STRONG_SCORE

_WORD_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def names_the_contact(query: str, name: str) -> bool:
    """Does every word the user said actually APPEAR in this contact's name?

    The extra condition contact resolution imposes on top of the shared confidence rule,
    and the reason is a measurement rather than a worry: on this codebase's own scorer,

        score("Connor Allan", "Conor Allen")      = 90.0
        score("Connor Allan", "Connor Mate IT Grp") = 85.5

    Both clear `STRONG_SCORE`, and with no other candidate in the list both are RESOLVED
    by `matching.decide` — which is correct for the case that rule was built for (a
    Whisper-mangled app name with nothing to be ambiguous between: "whazzap" -> WhatsApp)
    and catastrophic for this one. An app opening is a visible annoyance; a private file
    reaching a differently-spelled stranger cannot be taken back.

    So a person is only resolved when the user's words are PRESENT in the name, not
    merely similar to it. "Connor" names Connor Allan. "Connor Allan" does not name Conor
    Allen — one letter apart in speech is one letter apart in evidence, and the honest
    response to it is a question.

    Subset rather than equality, deliberately: people say a first name, or a first name
    and a surname, for a contact stored with a middle name or a suffix ("Jotter (You)").
    Saying fewer words than the contact has is normal; saying a word the contact does not
    have is not.
    """
    said = _words(query)
    have = set(_words(name))
    return bool(said) and all(word in have for word in said)


@dataclass(frozen=True)
class MessagingOutcome:
    """What the flow did, in the shape `engine/commands.py` turns into a `Handled`."""

    success: bool
    message: str  # spoken back verbatim
    data: dict = field(default_factory=dict)


def _outcome(success: bool, message: str, **data) -> MessagingOutcome:
    return MessagingOutcome(success, message, data)


class MessagingFlow:
    """One per command. Holds no state between sends."""

    def __init__(
        self,
        *,
        controller: PlatformController,
        store: Store,
        loop: asyncio.AbstractEventLoop,
        confirm: ConfirmFn | None = None,
        status: StatusFn | None = None,
        app_builder: Callable[[str, PlatformController], MessagingApp] = registry.build,
    ) -> None:
        self._controller = controller
        self._store = store
        self._loop = loop
        self._confirm = confirm
        self._status = status
        self._app_builder = app_builder

    async def _report(self, state: str, detail: str = "") -> None:
        if self._status is not None:
            await self._status(state, detail)

    # ---- entry point ---------------------------------------------------------

    async def send(
        self,
        *,
        contact_query: str,
        app_name: str | None = None,
        text: str | None = None,
        file_query: str | None = None,
        file_folder: str | None = None,
    ) -> MessagingOutcome:
        """Send `text` or the file described by `file_query` to `contact_query`.

        Exactly one of `text`/`file_query` is expected; both empty is a bug in the caller
        and is reported rather than guessed at.
        """
        if not contact_query.strip():
            return _outcome(False, "I'm not sure who to send that to.")
        if not text and not file_query:
            return _outcome(False, "I'm not sure what you want me to send.")

        app_key = registry.resolve(app_name)
        if app_key is None:
            known = ", ".join(registry.known_apps())
            return _outcome(
                False,
                f"I don't know how to send messages on {app_name}. I can use {known}.",
            )
        app = self._app_builder(app_key, self._controller)

        # 2. Can this app be used at all? Before anything visible happens.
        state = await self._loop.run_in_executor(None, app.check)
        if not state.ready:
            log.info("messaging: %s unavailable (%s)", app.display_name, state.availability)
            return _outcome(
                False,
                state.detail or f"I can't use {app.display_name} right now.",
                app=app_key, availability=state.availability.value,
            )

        # 3. The file, through tags -> literal path -> fuzzy name.
        attachment: Path | None = None
        if file_query:
            resolved, failure = await self._resolve_file(file_query, file_folder)
            if failure is not None:
                return failure
            attachment = resolved

        # 4. The app, then the contact.
        await self._report("running_tool", f"open_{app_key}")
        opened = await self._loop.run_in_executor(None, app.open)
        if not opened:
            return _outcome(False, opened.detail, app=app_key, failed_step=opened.step)

        await self._report("running_tool", "find_contact")
        contacts = await self._loop.run_in_executor(
            None, lambda: app.find_contacts(contact_query, limit=MAX_CONTACT_CANDIDATES)
        )
        contact, question = resolve_contact(contact_query, contacts, app.display_name)
        if contact is None:
            assert question is not None
            return _outcome(
                False, question, app=app_key,
                candidates=[c.name for c in contacts[:MAX_NAMED_ALTERNATIVES]],
            )

        # 5. The gate.
        approved = await self._require_approval(
            app=app, contact=contact, attachment=attachment, text=text
        )
        if not approved.ok:
            return _outcome(
                False, approved.message, app=app_key, contact=contact.name,
                confirmed=False,
            )

        # 6. Send, then verify.
        return await self._deliver(
            app=app, app_key=app_key, contact=contact, attachment=attachment, text=text
        )

    # ---- step 3: the file ----------------------------------------------------

    async def _resolve_file(
        self, file_query: str, folder: str | None
    ) -> tuple[Path | None, MessagingOutcome | None]:
        """The tag -> literal path -> fuzzy name chain, returning (path, failure).

        Tags first, for the same reason every other handler consults them first: a tag is
        the user having already stated exactly which file they mean, and an exact
        statement of intent must not lose to a similarity score. A tag whose file has
        gone is TERMINAL here — falling through to fuzzy search would attach a different
        file than the one the user named, which is precisely the mistake this feature
        cannot make.
        """
        query = " ".join(file_query.strip().split())
        tagged = await tags_module.resolve_tag(self._store, query)
        if tagged.status is tags_module.TagLookup.FOUND and tagged.path is not None:
            return tagged.path, None
        if tagged.status is tags_module.TagLookup.MISSING_FILE:
            return None, _outcome(
                False, tags_module.missing_file_message(tagged), tag=tagged.display_tag
            )

        literal = Path(query).expanduser()
        try:
            if literal.is_file():
                return literal.resolve(), None
        except OSError:
            pass

        resolution = await self._loop.run_in_executor(
            None, file_resolver.resolve, self._controller, query, folder
        )
        if resolution.resolved and resolution.path is not None:
            return resolution.path, None
        return None, _outcome(
            False,
            file_resolver.clarifying_question(query, resolution),
            ambiguous=resolution.outcome is file_resolver.Outcome.AMBIGUOUS,
            candidates=[p.name for p in resolution.candidates[:MAX_NAMED_ALTERNATIVES]],
        )

    # ---- step 5: the gate ----------------------------------------------------

    @dataclass(frozen=True)
    class _Approval:
        ok: bool
        message: str = ""

    async def _require_approval(
        self,
        *,
        app: MessagingApp,
        contact: Contact,
        attachment: Path | None,
        text: str | None,
    ) -> _Approval:
        """The mandatory confirmation. Everything here is written to be hard to skim past.

        The tier is READ, not assumed: `security/tiers.py` is the single place that says a
        send is sensitive, and this asks it. The `Tier.SAFE` branch below is unreachable
        today by construction and is written anyway, because the alternative — hardcoding
        "always confirm" — would make the classification decorative and let a future edit
        to the table silently do nothing.
        """
        what = attachment.name if attachment is not None else f'"{text}"'
        details = {
            "Send to": contact.described(),
            "Via": app.display_name,
        }
        if attachment is not None:
            details["File"] = attachment.name
            details["Full path"] = str(attachment)
        else:
            details["Message"] = str(text)

        prompt = (
            f"Send {what} to {contact.name} on {app.display_name}?"
            if attachment is None
            else f"Send the file {attachment.name} to {contact.name} on {app.display_name}?"
        )

        if tiers.classify_action(ACTION) is Tier.SAFE:  # pragma: no cover - see docstring
            return self._Approval(True)

        if self._confirm is None:
            log.warning("send refused: no confirmation channel available")
            return self._Approval(
                False,
                "I can't ask you to confirm this right now, and I won't send a message "
                "without your say-so — so I've stopped.",
            )

        await self._report("thinking", "awaiting_confirmation")
        approved = await self._confirm(ACTION, prompt, details)
        if not approved:
            log.info("send declined by the user (contact=%r)", contact.name)
            return self._Approval(False, "Okay, I won't send it.")
        return self._Approval(True)

    # ---- step 6: send and verify ---------------------------------------------

    async def _deliver(
        self,
        *,
        app: MessagingApp,
        app_key: str,
        contact: Contact,
        attachment: Path | None,
        text: str | None,
    ) -> MessagingOutcome:
        completed: list[str] = []

        await self._report("running_tool", "open_conversation")
        opened = await self._loop.run_in_executor(None, app.open_conversation, contact)
        if not opened:
            await self._loop.run_in_executor(None, app.close_transient_ui)
            return _outcome(False, opened.detail, app=app_key, contact=contact.name,
                            failed_step=opened.step)
        completed.append(opened.step)

        await self._report("running_tool", "send")
        if attachment is not None:
            sent = await self._loop.run_in_executor(None, app.send_file, attachment)
            needle = attachment.name
            described = f"{attachment.name} to {contact.name}"
        else:
            assert text is not None
            sent = await self._loop.run_in_executor(None, app.send_text, text)
            needle = text
            described = f"your message to {contact.name}"

        if not sent:
            await self._loop.run_in_executor(None, app.close_transient_ui)
            return _outcome(
                False,
                f"{sent.detail} Nothing was sent to {contact.name}.",
                app=app_key, contact=contact.name, failed_step=sent.step,
                completed_steps=completed,
            )
        completed.append(sent.step)

        await self._report("running_tool", "verify")
        verified = await self._loop.run_in_executor(None, app.verify_sent, needle)
        if verified:
            log.info("sent and verified: %s", described)
            return _outcome(
                True, f"Sent {described}.", app=app_key, contact=contact.name,
                verified=True, path=str(attachment) if attachment else None,
                completed_steps=completed + ["verify"],
            )

        # The honest middle state: the send steps succeeded, the read-back didn't confirm
        # it. Reported as neither a clean success nor a failure, because it is neither.
        log.warning("sent but not verified: %s", described)
        return _outcome(
            False,
            f"I sent {described}, but I couldn't see it in the conversation afterwards, "
            f"so please check {app.display_name} before relying on it.",
            app=app_key, contact=contact.name, verified=False,
            path=str(attachment) if attachment else None, completed_steps=completed,
        )


# ---------------------------------------------------------------------------
# Contact resolution — pure, so the rule that matters most is the easiest to test.
# ---------------------------------------------------------------------------


def resolve_contact(
    query: str, contacts: list[Contact], app_display_name: str = "the app"
) -> tuple[Contact | None, str | None]:
    """(contact, None) for a clear winner, or (None, question) for anything else.

    `engine/matching.py`'s confidence rule, unchanged and unweakened. The whole design of
    this feature rests on this function refusing to guess: a wrong app launch is a
    visible annoyance, a wrong file open is a quiet mistake on your own machine, and a
    wrong contact is a private file in a stranger's hands. So the same thresholds that
    ask "Teams or Steam?" ask "Connor Allan or Conor Allen?", and there is no branch here
    that returns a best guess.

    Note what the exact-match short-circuit inside `best_match` means in practice: saying
    a contact's FULL name, exactly as WhatsApp shows it, resolves immediately, because
    there is nothing left to be uncertain about. It is the partial name ("Connor") with
    two plausible owners that asks.

    On top of the shared rule this adds TWO conditions specific to people, because the
    shared rule's "plausible with no competition" clause — the one that rescues a
    Whisper-mangled "whazzap" into WhatsApp — is actively dangerous here. Measured on this
    scorer, "Connor Allan" scores 90 against "Conor Allen" and 85.5 against "Connor Mate
    IT Grp"; alone in a candidate list, either would otherwise be acted on. So:

      1. every word the user said must APPEAR in the contact's name (`names_the_contact`);
      2. no other plausible candidate may be confusable with the winner.

    Both produce a question, never a different answer. This is the one place in the
    codebase where the confidence rule is deliberately tightened rather than reused
    as-is, and the reason is that it is the one place where being wrong involves somebody
    else.
    """
    if not contacts:
        return None, (
            f"I couldn't find anyone called '{query}' in {app_display_name}."
        )

    result = matching.best_match(
        query, [(contact, contact.name) for contact in contacts],
        max_candidates=MAX_CONTACT_CANDIDATES,
    )

    if result.resolved and result.best is not None:
        winner = result.best

        # Condition one: the user's words must be IN the name, not just close to it.
        if not names_the_contact(query, winner.label):
            log.info("contact %r scored %.1f against %r but doesn't name them — asking",
                     query, winner.score, winner.label)
            return None, (
                f"The closest match for '{query}' is {winner.label}, which isn't quite "
                f"what you said — did you mean them?"
            )

        # Condition two: no OTHER plausible contact is confusable with the winner. Two
        # near-identical names are a question even when one of them scores better, since
        # the score gap between them is not evidence about which person was meant.
        twin = next(
            (
                scored
                for scored in result.candidates
                if scored.item is not winner.item
                and matching.score(winner.label, scored.label) >= CONTACT_CONFUSABLE_SCORE
            ),
            None,
        )
        if twin is not None:
            log.info("contact %r: %r and %r are too alike — asking",
                     query, winner.label, twin.label)
            return None, (
                f"I found two very similar contacts for '{query}': {winner.label} and "
                f"{twin.label}. Which one?"
            )

        log.info("contact %r -> %r (score %.1f)", query, winner.label, winner.score)
        return winner.item, None

    named = [scored.item.name for scored in result.candidates[:MAX_NAMED_ALTERNATIVES]]
    if result.confidence is matching.Confidence.AMBIGUOUS and named:
        if len(named) == 1:
            return None, f"I'm not sure — did you mean {named[0]}?"
        joined = ", ".join(named[:-1]) + f", or {named[-1]}"
        return None, (
            f"There's more than one match for '{query}': {joined}. Which one — and I'll "
            f"ask you to confirm before anything is sent."
        )

    offered = ", ".join(contact.name for contact in contacts[:MAX_NAMED_ALTERNATIVES])
    return None, (
        f"I couldn't find anyone called '{query}' in {app_display_name}"
        + (f" — the closest were {offered}." if offered else ".")
    )
