"""What Nebula learns by itself, and — just as importantly — what it is allowed to
forget, correct, and be asked about.

The agent already resolves a spoken name to an app through a ladder of increasing cost
(engine/app_resolver.py): exact, then fuzzy, then a local model call. That ladder runs
from scratch every single time. Saying "whazzap" on Tuesday costs the same phonetic
matching it cost on Monday, and "open my code editor" pays a ~2s model call every time
even though the answer has never once been different. This module is the observation
that the answer is worth keeping.

Four kinds of fact, and the reason each one is worth a row:

  ENV         what is true about THIS machine. "There is no YouTube app here, use the
              browser." The real path Downloads resolves to. Which browser actually
              opened. Facts the agent had to discover by trying, and would otherwise
              rediscover by failing again.
  ALIAS       a spoken phrase that has already been resolved once. Stored so the SECOND
              "whazzap" is an exact dictionary hit — no fuzzy scoring, no model call, no
              confidence rule to get wrong. This is the single biggest latency win here
              and it is entirely free after the first time.
  CORRECTION  the user pushing back — declining a confirmation, or saying "no, I meant
              X". A correction outranks anything the agent worked out for itself, because
              it is the one input that is definitionally right.
  PATTERN     which action satisfied a kind of request, so the planner can be told "last
              time this shape of command was handled with browser_search" instead of
              rediscovering it.

**What may be learned at all, and on what evidence.** This is the part that had to be
rewritten, because the original rule — "remember any resolution that cost fuzzy matching
or a model call" — treated the agent's own confidence as evidence about the user. Real
logs show what that produces:

    "local disk f"          -> Local Security Policy       (85.5)  -> learned, permanently
    "all the local deaths"  -> MiniTool Partition Wizard   (85.5)  -> learned, permanently

The second is a MISTRANSCRIPTION. It was never a thing the user said, and it is now a
permanent fact about them. And the session log shows the user immediately rephrasing —
"local disk f", then "local disc e", then "open new volume E" — which is a person telling
you, as clearly as behaviour can, that the first answer was wrong. The agent learned from
it anyway, because nothing was listening to the behaviour.

So learning now depends on what the USER did, not on what the matcher scored:

  * **Strong evidence commits immediately.** A correction ("no, I meant X") is
    definitionally right. An action the user explicitly confirmed is nearly as good. A
    fact from the user's own `nebula_facts.txt` outranks everything (`engine/facts.py`).
  * **A similarity score commits nothing.** A fuzzy or model-assisted resolution is
    written as PROVISIONAL: recorded so a repetition can be recognized, but never applied.
    It is promoted only after `PROMOTION_SIGHTINGS` separate commands produce the same
    answer without the user pushing back. One-off mistranscriptions never get there, and
    `expire_provisional` eventually deletes them.
  * **Negative signals retract.** An immediate rephrase, a declined confirmation, a stop,
    or an undo all mean the last answer was wrong — `retract_last_command` deletes what
    that command wrote, including a fact written seconds earlier.
  * **Two guards run before any of that.** The spoken phrase must share a real word with
    what it supposedly means (`supports_alias` — the same reasoning as contact
    resolution, and the check that rejects "local disk f" -> "Local Security Policy"), and
    the utterance must be short and confidently transcribed. A nine-word sentence heard at
    low confidence is not a nickname.

Three further rules keep this from becoming a liability:

**Only relevant facts are injected.** Dumping everything learned into the prompt would
undo the entire point: uncached prompt eval is ~45 tok/s on the 3B and ~15 tok/s on the
8B (engine/ollama_client.py), so a hundred remembered facts would cost more time than the
lookups they replace. `relevant()` scores facts against the CURRENT command and returns a
handful, hard-capped by characters as well as by count.

**Memory is inspectable and correctable.** "What have you learned", "forget that X",
"no, I meant Y" are first-class commands (engine/intent.py -> engine/commands.py). This
is the guardrail, not a nicety: silent auto-learning with no way to see or fix it is how
an assistant becomes confidently wrong forever, and the user's only recourse would be
deleting a database file they don't know exists.

**Stale facts correct themselves.** A fact that fails in practice is not retried
indefinitely. `note_failure` counts, and at `MAX_FAILURES` the fact is deleted so the
full resolution ladder runs again and can learn the new truth. Facts that can be checked
directly are checked instead of counted: an "app missing" fact is dropped the moment the
app shows up in the catalog, and an alias pointing at an app that is no longer installed
is dropped at lookup time.

**Never secrets.** Values are references and facts — an app name, a folder path, a tool
name. `_is_storable` refuses anything credential-shaped or long enough to be content
rather than a reference, and nothing in this module ever writes what a file CONTAINS.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from enum import Enum

from ..store.db import Store
from . import app_resolver, matching
from .phonetics import phonetic_key

log = logging.getLogger(__name__)


class Kind(str, Enum):
    ENV = "env"
    ALIAS = "alias"
    CORRECTION = "correction"
    PATTERN = "pattern"


class Evidence(str, Enum):
    """WHY a fact is believed. This, not a similarity score, decides whether it is acted
    on — see the module docstring."""

    FACTS_FILE = "facts_file"  # the user wrote it down themselves — outranks everything
    CORRECTION = "correction"  # "no, I meant X" — definitionally right
    CONFIRMED = "confirmed"  # the user approved the action this came from
    OBSERVED = "observed"  # the agent read it off this machine (a real path, a catalog)
    EXACT = "exact"  # the name matched exactly; nothing was inferred
    MODEL = "model"  # the local model picked it from real candidates
    FUZZY = "fuzzy"  # a similarity score picked it — the weakest evidence there is


class Status(str, Enum):
    PROVISIONAL = "provisional"  # recorded, NOT applied
    PROMOTED = "promoted"  # applied


#: Evidence strong enough to act on the first time it is seen.
#:
#: The line is between an INFERENCE about what the user meant and a direct OBSERVATION.
#: "This machine's Downloads folder is at <path>" and "the browser that actually opened
#: was Chrome" are things the agent read off the machine — they are as true as anything
#: it can know, and holding them provisionally would only mean rediscovering them. What
#: needs the provisional treatment is the other kind: "when you said X you meant Y", which
#: is a guess about a person, and the one the logs show going wrong.
STRONG_EVIDENCE = frozenset({
    Evidence.FACTS_FILE, Evidence.CORRECTION, Evidence.CONFIRMED,
    Evidence.OBSERVED, Evidence.EXACT,
})

#: Evidence that is the agent's own guess about the user's vocabulary. Only these go
#: through the provisional/promotion cycle.
INFERRED_EVIDENCE = frozenset({Evidence.FUZZY, Evidence.MODEL})

#: How many separate commands must produce the same weak-evidence answer before it is
#: acted on. Three: two is a coincidence a single repeated mistranscription can reach
#: (the log shows the same misheard phrase twice in a row), three means a habit.
PROMOTION_SIGHTINGS = 3

#: A provisional fact nobody has repeated in this long is deleted. Long enough that a
#: genuine weekly habit survives, short enough that a mistranscription does not become
#: furniture.
PROVISIONAL_TTL_S = 30 * 24 * 3600

#: An utterance longer than this is a sentence, not a nickname. "Open the software
#: engineering assignment 2 PDF in downloads" is a request; it is not what the user calls
#: something, and storing it as an alias fills the table with rows that can never match
#: again.
MAX_ALIAS_WORDS = 4

#: Below this, the transcript is too garbled to learn a nickname from. Learning from a
#: guess is how "all the local deaths" became a permanent fact.
#:
#: Deliberately LOW, and calibrated rather than picked. Measured over the real fixture
#: corpus, the signal is much weaker on short utterances than it looks: correctly heard
#: commands score 0.42 ("volume up"), 0.48 ("go back") and 0.52 ("scroll down"), while
#: genuinely misheard ones score 0.46 ("Nebula Poss" for "pause") and 0.48 ("Open Crow"
#: for "open chrome"). Those populations overlap — a two-word utterance simply does not
#: carry enough tokens for the average log-probability to separate them.
#:
#: So this is a floor against clearly-garbled audio, not a quality gate, and it is not
#: the main protection: `supports_alias` (does the phrase share anything with what it
#: supposedly means) and the promotion cycle (has the same answer recurred) do the real
#: work. Setting it high enough to be a quality gate would refuse to learn from perfectly
#: good short commands, which is most of them.
MIN_TRANSCRIPTION_CONFIDENCE = 0.35

# How many consecutive failures a fact gets before it is dropped and relearned. Two, not
# one: a single failure is often the world being temporarily odd (an app mid-update, a
# file open in another program), while twice in a row is the fact being wrong.
MAX_FAILURES = 2

# Injection budget. Five facts and ~320 characters is roughly 80 tokens — under two
# seconds of prompt eval on the 3B, which is the most this feature may cost the thing it
# exists to speed up.
MAX_INJECTED_FACTS = 5
MAX_INJECTED_CHARS = 320

# A fact must be at least this related to the command to be worth its tokens.
RELEVANCE_FLOOR = 60.0

# A value longer than this is content, not a reference — and this module stores
# references. Also a blunt second guard against a file's text ever reaching the database.
MAX_VALUE_CHARS = 200

# Anything matching this is refused outright, whatever the caller thought it was doing.
_SECRET_RE = re.compile(
    r"(password|passwd|secret|api[\s_-]?key|access[\s_-]?token|bearer\s|credential|"
    r"private[\s_-]?key|-----BEGIN|ssh-rsa|client[\s_-]?secret|auth[\s_-]?token)",
    re.IGNORECASE,
)
# A long unbroken run of mixed-case alphanumerics with no spaces is what a token looks
# like and what almost no legitimate remembered value looks like.
_TOKENISH_RE = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")

_PUNCT_RE = re.compile(r"[^\w\s'-]+")

# Key prefix for "this app is not installed here" facts. Namespaced so an app called
# "downloads" can never collide with the remembered path of the Downloads folder.
_MISSING_APP_PREFIX = "missing app"


def _folder_key(alias: str) -> str:
    """The storage key for a remembered folder path.

    Normalized THROUGH the prefix for the same reason `_missing_app_key` is: `get()`
    normalizes whatever it is handed, and `normalize_key` strips punctuation — so a key
    built as `f"folder:{...}"` was written with a colon and looked up without one. The
    fact was stored correctly and could never be read back.
    """
    return normalize_key(f"folder {alias}")


def _missing_app_key(name: str) -> str:
    """The storage key for a missing-app fact.

    Built through `normalize_key` INCLUDING the prefix, so it is idempotent: `get()`
    normalizes whatever it is handed, and a key containing punctuation the normalizer
    strips (a colon, say) would be stored under one spelling and looked up under
    another — silently, and only for this one fact kind.
    """
    return normalize_key(f"{_MISSING_APP_PREFIX} {name}")


@dataclass(frozen=True)
class Fact:
    kind: Kind
    key: str
    value: str
    subject: str  # human phrasing, e.g. "whazzap" or "no YouTube app"
    hits: int = 0
    failures: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    used_at: float | None = None
    status: Status = Status.PROMOTED
    sightings: int = 1
    evidence: Evidence = Evidence.FUZZY

    @property
    def applied(self) -> bool:
        """Whether this fact is actually acted on, as opposed to merely recorded."""
        return self.status is Status.PROMOTED

    def sentence(self) -> str:
        """One line, as the agent would say or show it."""
        if self.kind is Kind.ALIAS:
            return f'"{self.subject}" means {self.value}'
        if self.kind is Kind.CORRECTION:
            return f'you corrected "{self.subject}" to {self.value}'
        if self.kind is Kind.PATTERN:
            return f'"{self.subject}" is usually handled with {self.value}'
        return f"{self.subject}: {self.value}"


def normalize_key(text: str) -> str:
    """The lookup form of a spoken phrase: lowercased, punctuation-free, collapsed.

    Speech has no capitalization and Whisper's is arbitrary, so "WhatsApp" and "whatsapp"
    must be the same key — the same reasoning as `store/db.py:_tag_key`, applied to
    aliases instead of tags.
    """
    return " ".join(_PUNCT_RE.sub(" ", text.strip().lower()).split())


def _is_storable(value: str, subject: str) -> bool:
    """Whether this is a fact at all, as opposed to a secret or a chunk of content."""
    if not value.strip():
        return False
    if len(value) > MAX_VALUE_CHARS:
        return False
    blob = f"{subject} {value}"
    if _SECRET_RE.search(blob) or _TOKENISH_RE.search(value):
        log.info("refused to remember a credential-shaped value for %r", subject)
        return False
    return True


_WORD_RE = re.compile(r"[a-z0-9]+")

# Words that carry no identifying information, so sharing one is not evidence that a
# phrase and an app name are about the same thing.
_STOPWORDS = frozenset({
    "the", "a", "an", "my", "this", "that", "and", "or", "of", "for", "to", "in", "on",
    "open", "start", "launch", "run", "go", "show", "please", "app", "application",
    "program", "windows", "microsoft", "new", "local",
})


def _content_words(text: str) -> set[str]:
    return {
        word for word in _WORD_RE.findall(text.lower())
        if len(word) >= 3 and word not in _STOPWORDS
    }


def supports_alias(spoken: str, resolved: str) -> bool:
    """Does `spoken` share a real word with what it supposedly means?

    The guard that had to exist, and the one that rejects both of the poisoned facts from
    the log. "local disk f" and "Local Security Policy" share only "local", a stopword
    here precisely because it is generic; "all the local deaths" and "MiniTool Partition
    Wizard" share nothing at all. Both scored 85.5 — which says the strings look alike,
    not that they mean the same thing.

    A genuine alias survives easily, because a nickname is nearly always a fragment of
    the real name: "whazzap"/"WhatsApp" (phonetic, no shared word — see below), "chrome"/
    "Google Chrome", "vs code"/"Visual Studio Code".

    Three ways to be supported, because a real alias arises in three ways:

      * a **shared word** — "chrome"/"Google Chrome", "vs code"/"Visual Studio Code";
      * a **phonetic** match, on the whole name or on one of its words. "whazzap" shares
        no spelled word with "WhatsApp" and is a perfectly good alias; so is "whazzap" ->
        "WhatsApp Desktop", which is why each word of the target is tried as well as the
        whole. That channel is exactly what `engine/matching.py` added phonetics for, and
        it is a far narrower claim than "these two strings scored 85";
      * a **description** — "my code editor" -> Visual Studio Code. By construction a
        description shares nothing with the name (nothing IS called "my code editor"),
        which is precisely why only the model can resolve one. Refusing to learn those
        would throw away the most expensive resolutions the agent ever makes.

    A description is still only ever PROVISIONAL evidence, so it takes several consistent
    commands to be acted on — the promotion rule, not this guard, is what protects
    against a model's one-off free association.

    None of the three re-admits the poisoned facts. "local disk f" and "Local Security
    Policy" share only the stopword "local", sound nothing alike, and "disk" is not a
    category noun; "all the local deaths" and "MiniTool Partition Wizard" share nothing
    at all.
    """
    said = _content_words(spoken)
    means = _content_words(resolved)
    if said & means:
        return True
    if not said or not means:
        return False

    spoken_key = phonetic_key(normalize_key(spoken))
    if matching.score(spoken_key, phonetic_key(normalize_key(resolved))) >= matching.STRONG_SCORE:
        return True
    if any(
        matching.score(spoken_key, phonetic_key(word)) >= matching.STRONG_SCORE
        for word in means
    ):
        return True

    return app_resolver.is_description(spoken)


def is_learnable_utterance(spoken: str, confidence: float | None) -> tuple[bool, str]:
    """Whether an utterance is the kind of thing a nickname can be learned from.

    Returns (ok, why-not). Two cheap refusals that between them cover most of the noise:
    a long utterance is a request rather than a name, and a low-confidence transcript is
    Whisper guessing. `confidence is None` means the caller could not tell, which is
    treated as unlearnable for weak evidence — the whole point is that uncertainty must
    not accumulate into permanence.
    """
    words = normalize_key(spoken).split()
    if not words:
        return False, "empty"
    if len(words) > MAX_ALIAS_WORDS:
        return False, f"{len(words)} words — a request, not a name"
    if confidence is None:
        return False, "no transcription confidence available"
    if confidence < MIN_TRANSCRIPTION_CONFIDENCE:
        return False, f"transcription confidence {confidence:.2f} too low"
    return True, ""


#: How alike two consecutive utterances must be to count as a second attempt at the same
#: goal. Measured on this codebase's scorer against the real log sequence: "local disk f"
#: vs "local disc e" scores 83.3, while genuinely different commands sit far below —
#: "open chrome" vs "open spotify" is 52.2 and "close" vs "scroll down" is 40.0. Seventy
#: sits in the empty space between the two populations.
REPHRASE_SCORE = 70.0

#: And how soon it has to arrive. A similar command an hour later is a habit, not a
#: correction.
REPHRASE_WINDOW_S = 90.0


def looks_like_rephrase(previous: str, current: str, *, gap_s: float = 0.0) -> bool:
    """Is `current` a second attempt at the same thing `previous` asked for?

    This is the negative signal the original design had no way to see, and the logs show
    it plainly:

        "local disk f"      -> resolved to Local Security Policy, and LEARNED
        "local disc e"      -> resolved to Local Security Policy, and LEARNED
        "open new volume E" -> what the user actually wanted, all along

    A person saying nearly the same thing again, seconds later, is telling you the first
    answer was wrong. That is stronger evidence than any score the matcher produced in
    favour of it — so it retracts, rather than merely failing to reinforce.

    An exact repeat counts too: nobody says the same command twice in ten seconds because
    the first one worked.
    """
    if gap_s > REPHRASE_WINDOW_S:
        return False
    before, after = normalize_key(previous), normalize_key(current)
    if not before or not after:
        return False
    if before == after:
        return True
    return matching.score(before, after) >= REPHRASE_SCORE


def _to_fact(row: dict) -> Fact:
    return Fact(
        kind=Kind(row["kind"]),
        key=row["key"],
        value=row["value"],
        subject=row["subject"],
        hits=row["hits"],
        failures=row["failures"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        used_at=row["used_at"],
        status=Status(row.get("status", Status.PROMOTED.value)),
        sightings=int(row.get("sightings", 1)),
        evidence=Evidence(row.get("evidence", Evidence.FUZZY.value)),
    )


def _forget_matches(phrase_key: str, subject: str) -> bool:
    """Whether "forget <phrase>" should remove the fact about `subject`.

    Containment in either direction, plus a strict per-WORD fallback — and the fallback
    is strict for a reason found in live testing. The obvious version, a single
    `matching.score(phrase, subject) >= STRONG_SCORE`, scored 86 for "my browser thing
    means Google Chrome" against the unrelated fact "default browser", because the
    scorer's partial matching rewards the one shared token "browser". Forgetting is the
    user's correction mechanism; a correction that silently deletes a second, unrelated
    fact is worse than one that occasionally fails to fire and has to be repeated.

    So a fuzzy match now requires EVERY meaningful word of the subject to appear in what
    the user said. "default browser" fails on "default"; "the whazzap alias" still
    removes the fact about "whazzap".
    """
    subject_key = normalize_key(subject)
    if not subject_key:
        return False
    if subject_key == phrase_key:
        return True
    if phrase_key in subject_key or subject_key in phrase_key:
        return True

    phrase_words = phrase_key.split()
    subject_words = [word for word in subject_key.split() if len(word) >= 3]
    if not subject_words or not phrase_words:
        return False
    return all(
        any(matching.score(word, spoken) >= matching.STRONG_SCORE for spoken in phrase_words)
        for word in subject_words
    )

class Memory:
    """The learning layer. One per agent process; wraps `Store` and adds the policy.

    Every write is best-effort and silent: learning must never be able to fail a command
    the user asked for. A database error while remembering that "whazzap" means WhatsApp
    is logged and swallowed — the app still opened, which is what was asked.
    """

    def __init__(self, store: Store) -> None:
        self._store = store
        # What the CURRENT and PREVIOUS commands wrote, so a negative signal can undo it.
        # Two lists rather than one because the signals arrive at different times: a
        # declined confirmation retracts the command in flight, while an immediate
        # rephrase ("local disk f" ... "local disc e") retracts the one before it.
        self._current_writes: list[tuple[Kind, str]] = []
        self._previous_writes: list[tuple[Kind, str]] = []
        # The transcription confidence of the utterance being handled, so the learning
        # calls buried several layers down don't each have to be handed it.
        self._confidence: float | None = None

    # ---- the command window ------------------------------------------------------

    def begin_command(self, confidence: float | None = None) -> None:
        """Start a new command window. Everything learned from here on is attributable to
        THIS utterance, which is what makes retraction possible."""
        self._previous_writes = self._current_writes
        self._current_writes = []
        self._confidence = confidence

    async def retract_last_command(self, reason: str) -> int:
        """Delete whatever the PREVIOUS command taught. Returns how many facts went.

        Called when the user's next action says the previous answer was wrong: an
        immediate rephrase of the same goal, an undo. The log's own sequence — "local disk
        f", then "local disc e", then "open new volume E" — is three attempts at one goal,
        and the first two each wrote a permanent fact.
        """
        return await self._retract(self._previous_writes, reason)

    async def retract_current_command(self, reason: str) -> int:
        """Delete whatever the command IN FLIGHT taught — a declined confirmation, a stop.
        The user rejected the action, so the resolution behind it is not evidence."""
        return await self._retract(self._current_writes, reason)

    async def _retract(self, writes: list[tuple[Kind, str]], reason: str) -> int:
        if not writes:
            return 0
        removed = 0
        for kind, key in list(writes):
            try:
                # A fact the user has CONFIRMED or corrected is not retracted by a later
                # negative signal about a different command — strong evidence outranks an
                # inference about it.
                existing = await self._store.get_memory(kind.value, key)
                if existing and Evidence(existing["evidence"]) in STRONG_EVIDENCE:
                    continue
                if await self._store.delete_memory(kind.value, key):
                    removed += 1
            except Exception:
                log.debug("could not retract %s/%s", kind.value, key, exc_info=True)
        writes.clear()
        if removed:
            log.info("retracted %d just-learned fact(s): %s", removed, reason)
        return removed

    # ---- writing ---------------------------------------------------------------

    async def _put(
        self,
        kind: Kind,
        key: str,
        value: str,
        subject: str,
        *,
        evidence: Evidence = Evidence.FUZZY,
    ) -> bool:
        """Write or reinforce a fact, and promote it if the evidence now justifies that.

        Strong evidence is applied immediately. Everything else is recorded as
        provisional and promoted only once `PROMOTION_SIGHTINGS` separate commands have
        produced the same answer — see the module docstring for why the agent's own
        confidence is not allowed to be the deciding input.
        """
        if not key or not _is_storable(value, subject):
            return False

        # A fact the user wrote down is not overwritable by anything the agent worked out
        # for itself. This is the guarantee `engine/facts.py` makes, and it has to be
        # enforced on the WRITE — otherwise the next fuzzy resolution of the same phrase
        # would quietly replace the hand-written value and the user would have no way to
        # tell. Only the file itself may change what the file said.
        if evidence is not Evidence.FACTS_FILE:
            try:
                existing = await self._store.get_memory(kind.value, key)
            except Exception:  # noqa: BLE001 - a store read failing here must not
                # abort a facts-file load; treating it as "no existing row" is the
                # safe reading, since the file is the authority either way.
                existing = None
            if existing and existing.get("evidence") == Evidence.FACTS_FILE.value:
                log.info(
                    "kept the hand-written fact for %r (%s) over %s",
                    key, existing["value"], evidence.value,
                )
                return False

        strong = evidence in STRONG_EVIDENCE
        status = Status.PROMOTED if strong else Status.PROVISIONAL
        try:
            sightings = await self._store.put_memory(
                kind.value, key, value, subject,
                status=status.value, evidence=evidence.value,
            )
            if not strong and sightings >= PROMOTION_SIGHTINGS:
                await self._store.promote_memory(kind.value, key)
                log.info("promoted %s %r -> %r after %d sightings",
                         kind.value, key, value, sightings)
                strong = True
        except Exception:
            log.warning("failed to remember %s/%s", kind.value, key, exc_info=True)
            return False

        self._current_writes.append((kind, key))
        log.info("%s %s: %s -> %s (%s, %s)",
                 "learned" if strong else "noted", kind.value, key, value,
                 evidence.value, "applied" if strong else "provisional")
        return True

    async def learn_alias(
        self,
        spoken: str,
        resolved_name: str,
        *,
        evidence: Evidence = Evidence.FUZZY,
        confidence: float | None = None,
    ) -> bool:
        """"whazzap" -> "WhatsApp", if there is any reason to believe it.

        Three refusals before anything is written, and each one blocks a fact that is
        currently in the database of the machine this was developed on:

          1. **Nothing to learn.** The spoken phrase already IS the name.
          2. **Unsupported.** The phrase shares no real word and doesn't sound like the
             name (`supports_alias`). This is what rejects "local disk f" ->
             "Local Security Policy" and "all the local deaths" -> "MiniTool Partition
             Wizard", both learned at a bare 85.5.
          3. **Not a nickname.** A long or low-confidence utterance
             (`is_learnable_utterance`). Applies only to weak evidence — if the user
             CORRECTED you, they said what they meant however long it took.

        Everything that survives is still only provisional unless the evidence is strong.
        """
        key = normalize_key(spoken)
        if not key or key == normalize_key(resolved_name):
            return False

        if not supports_alias(spoken, resolved_name):
            log.info("refused to learn %r -> %r: the two share nothing but a score",
                     spoken, resolved_name)
            return False

        if evidence not in STRONG_EVIDENCE:
            ok, why = is_learnable_utterance(
                spoken, confidence if confidence is not None else self._confidence
            )
            if not ok:
                log.info("refused to learn %r -> %r: %s", spoken, resolved_name, why)
                return False

        return await self._put(
            Kind.ALIAS, key, resolved_name, spoken.strip(), evidence=evidence
        )

    async def learn_env(
        self, key: str, value: str, subject: str, *, evidence: Evidence = Evidence.OBSERVED
    ) -> bool:
        """A fact about this machine: a real folder path, the browser that actually
        opened, an app that isn't installed.

        `OBSERVED` by default because that is what these are — the agent read them off the
        machine rather than inferring them about the user, so they are applied at once
        (see `STRONG_EVIDENCE`).
        """
        return await self._put(Kind.ENV, normalize_key(key), value, subject, evidence=evidence)

    async def learn_correction(self, wrong: str, right: str) -> bool:
        """The user saying what they actually meant.

        Written as BOTH a correction (so it can be listed and explained back) and an
        alias (so the next identical utterance is an exact hit and never reaches the
        matcher that got it wrong). Recording only the correction would preserve the
        evidence and change nothing about the behaviour.
        """
        key = normalize_key(wrong)
        if not key:
            return False
        stored = await self._put(
            Kind.CORRECTION, key, right, wrong.strip(), evidence=Evidence.CORRECTION
        )
        if stored:
            await self._put(
                Kind.ALIAS, key, right, wrong.strip(), evidence=Evidence.CORRECTION
            )
        return stored

    # Environment facts get named helpers rather than raw `learn_env` calls, because
    # each one has a matching INVALIDATION and the two belong side by side — a fact
    # nobody can un-learn is exactly the "confidently wrong forever" failure this module
    # is supposed to prevent.

    async def learn_missing_app(self, name: str) -> bool:
        """Remember that a named app isn't installed here.

        The useful form of "there is no YouTube app" is not the absence itself but what
        to do instead, so that is what gets stored — the fact is injected into the
        planner's context verbatim, and "use the browser" is the part that changes the
        next decision.
        """
        clean = name.strip()
        if not clean:
            return False
        return await self._put(
            Kind.ENV,
            _missing_app_key(clean),
            "not installed on this machine — open it in the browser instead",
            clean,
            evidence=Evidence.OBSERVED,
        )

    async def forget_env_missing_app(self, name: str) -> bool:
        """Drop a "not installed" fact because the app has just been found.

        This is the self-correcting half, and it is a direct CHECK rather than a failure
        count: the catalog containing the app is proof the fact is false, and proof
        should not have to fail twice before it is believed.
        """
        key = _missing_app_key(name)
        try:
            removed = await self._store.delete_memory(Kind.ENV.value, key)
        except Exception:
            log.debug("could not drop stale missing-app fact", exc_info=True)
            return False
        if removed:
            log.info("%r is installed after all — dropped the 'not installed' fact", name)
        return removed

    async def is_app_missing(self, name: str) -> bool:
        fact = await self.get(Kind.ENV, _missing_app_key(name))
        return fact is not None

    async def learn_folder_path(self, alias: str, path: str) -> bool:
        """The REAL path a spoken folder name resolves to on this account. Worth keeping
        because it is machine-specific and non-obvious — OneDrive redirects Documents,
        Desktop and Pictures away from the classic profile path on this very machine."""
        return await self._put(
            Kind.ENV, _folder_key(alias), path, f"{alias.strip()} folder",
            evidence=Evidence.OBSERVED,
        )

    async def learn_default_browser(self, browser_name: str) -> bool:
        return await self._put(
            Kind.ENV, "default browser", browser_name.strip(), "default browser",
            evidence=Evidence.OBSERVED,
        )

    async def learn_pattern(self, command_shape: str, action: str) -> bool:
        """Which action satisfied this SHAPE of request. The shape, not the exact
        sentence: "open X" and "open Y" are the same lesson, and storing every literal
        transcript would be a log, not a memory."""
        key = normalize_key(command_shape)
        return await self._put(
            Kind.PATTERN, key, action, command_shape.strip(), evidence=Evidence.OBSERVED
        )

    # ---- reading ---------------------------------------------------------------

    async def get(self, kind: Kind, key: str) -> Fact | None:
        try:
            row = await self._store.get_memory(kind.value, normalize_key(key))
        except Exception:
            log.warning("memory lookup failed for %s/%s", kind.value, key, exc_info=True)
            return None
        return _to_fact(row) if row else None

    async def resolve_alias(self, spoken: str) -> str | None:
        """The exact-hit fast path — PROMOTED facts only.

        A provisional fact is deliberately not applied. It exists so that a repetition can
        be recognized and counted, not so it can act; applying it would be exactly the
        old behaviour, with an extra column. Corrections win over ordinary aliases,
        because a correction is the user's own statement and an alias is the agent's
        inference.
        """
        key = normalize_key(spoken)
        for kind in (Kind.CORRECTION, Kind.ALIAS):
            fact = await self.get(kind, key)
            if fact is not None and fact.applied:
                return fact.value
        return None

    async def all_facts(self, kind: Kind | None = None) -> list[Fact]:
        try:
            rows = await self._store.list_memory(kind.value if kind else None)
        except Exception:
            log.warning("memory listing failed", exc_info=True)
            return []
        return [_to_fact(row) for row in rows]

    # ---- relevance-based injection ---------------------------------------------

    def _relevance(self, fact: Fact, command: str, command_key: str) -> float:
        """How much this fact has to do with what was just said.

        Substring containment first and at full marks: if the command literally contains
        the phrase the fact is about, relatedness is not in question. Otherwise the same
        fuzzy scorer everything else in this codebase uses, applied both to the whole
        command and to each of its words — a fact about "whazzap" must be found by the
        command "open whazzap", where the whole-string score is diluted by the verb.
        """
        subject_key = normalize_key(fact.subject)
        if not subject_key:
            return 0.0
        if subject_key in command_key:
            return 100.0

        best = matching.score(command, fact.subject)

        # A single word is held to a much higher bar than the whole command. Short words
        # score spuriously well against each other on the phonetic channel — "what"
        # scores 77 against "whazzap" — and a per-word floor low enough to be useful for
        # the whole command would inject a fact about WhatsApp into "what time is it".
        # Only a near-exact word counts, which is the case worth having anyway: "open
        # whazzap", where the whole-string score is diluted by the verb.
        for word in command_key.split():
            if len(word) < 3:
                continue
            word_score = matching.score(word, fact.subject)
            if word_score >= matching.STRONG_SCORE:
                best = max(best, word_score)
        return best

    async def relevant(
        self, command: str, *, limit: int = MAX_INJECTED_FACTS
    ) -> list[Fact]:
        """The facts worth spending context on for THIS command.

        Sorted by relevance, then by how well the fact has served in the past — a fact
        used successfully ten times is a better bet than one learned yesterday and never
        confirmed. Hard-capped by count AND by characters, because the cap is a latency
        budget and a few unusually long values could blow it while staying under the count.
        """
        if not command.strip():
            return []
        command_key = normalize_key(command)
        # Provisional facts are excluded here for the same reason `resolve_alias` excludes
        # them: putting an unverified guess in the planner's context IS acting on it.
        scored = [
            (fact, self._relevance(fact, command, command_key))
            for fact in await self.all_facts()
            if fact.applied
        ]
        chosen = sorted(
            (pair for pair in scored if pair[1] >= RELEVANCE_FLOOR),
            key=lambda pair: (-pair[1], -pair[0].hits, -pair[0].updated_at),
        )

        out: list[Fact] = []
        budget = MAX_INJECTED_CHARS
        for fact, _score in chosen[: limit * 2]:
            line = fact.sentence()
            if len(line) > budget:
                continue
            out.append(fact)
            budget -= len(line)
            if len(out) >= limit:
                break
        return out

    # ---- staleness ---------------------------------------------------------------

    async def note_success(self, kind: Kind, key: str) -> None:
        try:
            await self._store.note_memory_use(kind.value, normalize_key(key), success=True)
        except Exception:
            log.debug("could not record memory success", exc_info=True)

    async def note_failure(self, kind: Kind, key: str) -> bool:
        """Records that a fact didn't work out. Returns True if it was DROPPED as a
        result — the caller can then say so, or simply carry on and let the full
        resolution ladder relearn the truth."""
        normalized = normalize_key(key)
        try:
            failures = await self._store.note_memory_use(
                kind.value, normalized, success=False
            )
        except Exception:
            log.debug("could not record memory failure", exc_info=True)
            return False
        if failures >= MAX_FAILURES:
            await self._store.delete_memory(kind.value, normalized)
            log.info(
                "dropped stale %s fact %r after %d consecutive failures",
                kind.value, normalized, failures,
            )
            return True
        return False

    # ---- facts the user wrote down themselves (engine/facts.py) --------------------

    async def learn_from_facts_file(
        self, kind: Kind, key: str, value: str, subject: str
    ) -> bool:
        """Store a fact from `nebula_facts.txt`. Applied immediately, and permanently.

        No guards run here, and that is deliberate: `supports_alias` and the promotion
        cycle exist to stop the AGENT believing its own guesses, and this is not a guess —
        it is the user stating something. "jotter = my WhatsApp self-chat" shares no word
        with anything and is exactly the kind of fact only a person can supply.

        An earlier spoken CORRECTION about the same phrase is cleared. Both are the user
        speaking, so the question is only which statement is current — and editing the
        file is the later, more deliberate one. Without this, a correction made weeks ago
        would keep shadowing a line the user has just rewritten, since `resolve_alias`
        consults corrections first.
        """
        if kind is Kind.ALIAS:
            try:
                await self._store.delete_memory(Kind.CORRECTION.value, key)
            except Exception:
                log.debug("could not clear a superseded correction for %r", key, exc_info=True)
        return await self._put(kind, key, value, subject, evidence=Evidence.FACTS_FILE)

    async def forget_from_facts_file(self) -> int:
        """Remove every fact that came from the file, so a reload can replace them.

        Scoped to `FACTS_FILE` evidence, so deleting a line from the file forgets that
        fact and nothing else — what the agent learned for itself is not collateral.
        """
        removed = 0
        for fact in await self.all_facts():
            if fact.evidence is not Evidence.FACTS_FILE:
                continue
            try:
                if await self._store.delete_memory(fact.kind.value, fact.key):
                    removed += 1
            except Exception:
                log.debug("could not clear %s/%s", fact.kind.value, fact.key, exc_info=True)
        return removed

    # ---- maintenance, run at startup ---------------------------------------------

    async def purge_unsupported(self) -> list[str]:
        """Delete already-learned aliases that the current guard would have refused.

        The upgrade path. Facts learned under the old "any resolution worth 85 is worth
        remembering" rule are still in the database, still promoted, and still wrong —
        `supports_alias` is the check that should have stopped them, so it is applied
        retroactively. Returns what went, so the desktop UI and the log can say.

        Facts the user themselves supplied or corrected are never touched: the guard is
        about the agent's inferences, not about the user's statements.
        """
        removed: list[str] = []
        for fact in await self.all_facts(Kind.ALIAS) + await self.all_facts(Kind.CORRECTION):
            if fact.evidence in STRONG_EVIDENCE:
                continue
            if supports_alias(fact.subject, fact.value):
                continue
            try:
                if await self._store.delete_memory(fact.kind.value, fact.key):
                    removed.append(fact.sentence())
            except Exception:
                log.debug("could not purge %s/%s", fact.kind.value, fact.key, exc_info=True)
        if removed:
            log.warning("purged %d unsupported learned fact(s): %s",
                        len(removed), "; ".join(removed))
        return removed

    async def expire_provisional(self, ttl_s: float = PROVISIONAL_TTL_S) -> int:
        """Drop provisional facts nobody has repeated in `ttl_s`. This is how a one-off
        mistranscription disappears without anyone having to notice it."""
        try:
            removed = await self._store.delete_provisional_before(now() - ttl_s)
        except Exception:
            log.debug("could not expire provisional facts", exc_info=True)
            return 0
        if removed:
            log.info("expired %d provisional fact(s) nobody repeated", removed)
        return removed

    # ---- inspection and correction (the guardrail) --------------------------------

    async def forget(self, phrase: str) -> tuple[int, str]:
        """Forgets whatever `phrase` names. Returns (count removed, what to say).

        Matches on the fact's SUBJECT rather than requiring an exact key, because the
        user will say "forget that whazzap thing", not the normalized key the agent filed
        it under. A fuzzy match is safe here in a way it is not when ACTING: the worst
        outcome is that the agent relearns something it already knew.
        """
        phrase_key = normalize_key(phrase)
        if not phrase_key:
            return 0, "Forget what?"

        facts = await self.all_facts()
        targets = [fact for fact in facts if _forget_matches(phrase_key, fact.subject)]
        if not targets:
            return 0, f"I hadn't learned anything about {phrase}."

        for fact in targets:
            await self._store.delete_memory(fact.kind.value, fact.key)
        if len(targets) == 1:
            return 1, f"Forgotten — I no longer know that {targets[0].sentence()}."
        # NAME what went, rather than counting it. Forgetting is the correction
        # mechanism; if it ever removes more than the user meant, the only way they can
        # notice is if it says what it removed.
        listed = "; ".join(fact.sentence() for fact in targets)
        return len(targets), f"Forgotten {len(targets)} things: {listed}."

    async def forget_all(self) -> tuple[int, str]:
        try:
            removed = await self._store.clear_memory()
        except Exception:
            log.warning("failed to clear memory", exc_info=True)
            return 0, "I couldn't clear what I've learned."
        if not removed:
            return 0, "I hadn't learned anything yet."
        return removed, f"Forgotten everything I'd learned — {removed} things."

    async def describe(self, about: str | None = None, limit: int = 6) -> str:
        """A spoken answer to "what have you learned".

        Bounded and summarized rather than exhaustive, for the same reason
        `screen_context.describe_for_user` is: this is read ALOUD. The count of what
        wasn't read out is part of the answer — it tells the user there is more to ask
        about without making them listen to it.
        """
        facts = await self.all_facts()
        if about:
            about_key = normalize_key(about)
            facts = [
                fact for fact in facts
                if about_key in normalize_key(fact.subject)
                or matching.score(about_key, fact.subject) >= matching.MODERATE_SCORE
            ]
            if not facts:
                return f"I haven't learned anything about {about}."

        if not facts:
            return (
                "I haven't learned anything yet — I pick things up as you use me, "
                "like what you call your apps."
            )

        facts.sort(key=lambda fact: (fact.status is Status.PROVISIONAL, -fact.hits,
                                     -fact.updated_at))
        shown = [
            fact.sentence() + ("" if fact.applied else " (not sure yet)")
            for fact in facts[:limit]
        ]
        remaining = len(facts) - len(shown)
        body = "; ".join(shown)
        if remaining > 0:
            return f"I've learned {len(facts)} things. The main ones: {body}; and {remaining} more."
        if len(facts) == 1:
            return f"One thing so far: {body}."
        return f"I've learned {len(facts)} things: {body}."


# ---------------------------------------------------------------------------
# Rendering for the model
# ---------------------------------------------------------------------------


def render_for_model(facts: list[Fact]) -> str:
    """The injected block. Deliberately phrased as things ALREADY KNOWN rather than as
    instructions: the planner should treat them as observations it can use or ignore,
    exactly like a tool result, not as rules it must obey. A remembered fact that has
    gone stale should lose to what the model can see, and framing it as an order would
    invert that."""
    if not facts:
        return ""
    lines = ["Things I've learned about this machine and user:"]
    lines += [f"- {fact.sentence()}." for fact in facts]
    return "\n".join(lines)


def command_shape(command_text: str) -> str:
    """The reusable SHAPE of a command — its first two words, roughly.

    "open spotify" and "open chrome" share a shape; remembering each in full would be a
    transcript log rather than a lesson. Two words is enough to separate "open x" from
    "search for x" from "what's on ..." without collapsing everything into its verb.
    """
    words = normalize_key(command_text).split()
    return " ".join(words[:2])


def now() -> float:
    return time.time()
