"""SQLite persistence for pairings, sessions, and the action log (aiosqlite, async).

Schema started tiny for Phase 1 (pairings, sessions) and grows a third table in Phase 3:
`action_log`, a durable audit trail of every executed action (fast-path today, tool
calls in Phase 4) — what ran, when, with what args, what happened. This is what "undo
that" will read from in Phase 4. Never logs secrets: args are the fast-path's own
plain-value parameters (app names, scroll direction, ...), nothing credential-shaped
ever flows through this path. Revocation (deleting a pairing row) is left for a later
phase but the schema already supports it.

A fourth table, `file_tags`, arrives with file tagging: a user-assigned label ("tonight's
assignment") mapped to an absolute file path, so "open tonight's assignment" resolves to
one exact file with no fuzzy matching and no guessing. Unlike `action_log` this is
durable *user data*, not an audit trail — it must survive restarts and re-pairings, which
is why it is keyed on the tag rather than on a pairing/session. Tags are stored
lowercased for lookup while the user's own capitalization is kept for reading back.

Three more tables arrive with named workflows and triggers. `workflows` +
`workflow_steps` hold a user-named SEQUENCE OF UTTERANCES ("my morning setup" -> "open
chrome", "open spotify", ...). Storing the spoken commands rather than resolved actions
is deliberate: a workflow re-enters the same router every voice command goes through, so
it inherits the confidence rule, the tag lookups and — critically — the confirmation gate
for anything sensitive. A workflow that stored resolved actions would be a way to
pre-authorize them, which is exactly what it must not be.

`triggers` maps an EVENT to an action to run when it happens (engine/triggers.py) — the
first thing in this system that acts without the user speaking. `notifications` is the
delivery queue behind it: the phone is reachable only over an active paired WebSocket, so
an alert raised while nothing is connected is stored here and flushed at the next
pairing, with `delivered_at` recording whether it ever actually arrived. That column is
the honesty mechanism — an undelivered row is visible as undelivered rather than being
assumed sent.

A fifth table, `memory`, arrives with auto-learning (engine/memory.py): environment facts
("this machine has no YouTube app"), resolved aliases ("whazzap" -> WhatsApp), the user's
corrections, and which tool sequence satisfied a kind of request. Like `file_tags` it is
durable user data rather than an audit trail, and like `file_tags` it is keyed on the fact
itself rather than on a pairing — what the agent learned about this computer does not stop
being true when the phone re-pairs. It stores REFERENCES and FACTS only: never a secret,
never a credential, never the contents of a file (engine/memory.py enforces that before
anything reaches this layer, and caps value length as a second guard).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pairings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_name TEXT NOT NULL,
    pubkey TEXT NOT NULL,
    paired_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    pairing_id INTEGER NOT NULL REFERENCES pairings(id),
    created_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS file_tags (
    tag TEXT PRIMARY KEY,          -- lowercased lookup key ("tonight's assignment")
    display_tag TEXT NOT NULL,     -- as the user said it, for speaking back
    path TEXT NOT NULL,            -- ABSOLUTE path; a relative one would rot instantly
    created_at REAL NOT NULL,
    used_at REAL                   -- last successful resolution, for "recent tags"
);

CREATE TABLE IF NOT EXISTS memory (
    kind TEXT NOT NULL,            -- "env" | "alias" | "correction" | "pattern"
    key TEXT NOT NULL,             -- normalized lookup key, unique within a kind
    value TEXT NOT NULL,           -- the fact itself: a name, a path, a tool sequence
    subject TEXT NOT NULL,         -- human phrasing, for relevance scoring + reading back
    hits INTEGER NOT NULL DEFAULT 0,     -- times this fact was used successfully
    failures INTEGER NOT NULL DEFAULT 0, -- times it was used and turned out wrong/stale
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    used_at REAL,
    -- "provisional" (seen, not yet trusted) | "promoted" (applied). See engine/memory.py:
    -- a fact is written on first sight and only ACTED ON once the user's own behaviour
    -- has backed it up. A one-off mistranscription therefore never becomes permanent.
    status TEXT NOT NULL DEFAULT 'provisional',
    -- How many separate commands have produced this same fact. The promotion counter.
    sightings INTEGER NOT NULL DEFAULT 1,
    -- What kind of evidence produced it, for `what have you learned` and for the audit
    -- the desktop UI shows: "fuzzy" | "model" | "confirmed" | "correction" | "facts_file".
    evidence TEXT NOT NULL DEFAULT 'fuzzy',
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS workflows (
    name TEXT PRIMARY KEY,         -- lowercased lookup key ("morning setup")
    display_name TEXT NOT NULL,    -- as the user said it, for speaking back
    created_at REAL NOT NULL,
    used_at REAL                   -- last time it was run
);

CREATE TABLE IF NOT EXISTS workflow_steps (
    workflow TEXT NOT NULL,        -- -> workflows.name
    position INTEGER NOT NULL,     -- 0-based; the order the user said them in
    command TEXT NOT NULL,         -- the UTTERANCE, re-run through the normal router
    PRIMARY KEY (workflow, position)
);

CREATE TABLE IF NOT EXISTS triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,           -- engine/triggers.py's Event value, e.g. "startup"
    action TEXT NOT NULL,          -- Action value, e.g. "notify_phone"
    payload TEXT NOT NULL,         -- JSON action arguments (a message, a workflow name)
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    last_fired_at REAL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,           -- what raised it, carried through to the phone
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,      -- when the EVENT happened, not when it was sent
    delivered_at REAL              -- NULL until a phone has actually received it
);

CREATE TABLE IF NOT EXISTS action_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pairing_id INTEGER NOT NULL REFERENCES pairings(id),
    session_token TEXT NOT NULL,
    action TEXT NOT NULL,          -- action name, e.g. "open_app", "scroll_down"
    args TEXT,                     -- JSON-encoded plain args (app name, direction, ...)
    transcript TEXT,               -- what was said (post-wake-word-strip), if voice-driven
    outcome TEXT NOT NULL,         -- "success" | "failure" | "no_match"
    created_at REAL NOT NULL
);
"""


def _tag_key(tag: str) -> str:
    """The lookup form of a tag: lowercased, whitespace-collapsed, trailing punctuation
    dropped. Speech has no capitalization and Whisper's is arbitrary, so "Tonight's
    Assignment" and "tonight's assignment" must be the same tag — but the user's own
    wording is stored alongside (`display_tag`) so it can be read back as they said it."""
    return " ".join(tag.strip().lower().split()).strip(".,!?;:")


_MEMORY_COLUMNS = (
    "kind, key, value, subject, hits, failures, created_at, updated_at, used_at, "
    "status, sightings, evidence"
)


def _memory_row(row) -> dict[str, Any]:
    return {
        "kind": row[0], "key": row[1], "value": row[2], "subject": row[3],
        "hits": row[4], "failures": row[5], "created_at": row[6],
        "updated_at": row[7], "used_at": row[8],
        "status": row[9], "sightings": row[10], "evidence": row[11],
    }


class Store:
    """Async wrapper around the agent's SQLite database.

    Not thread-safe beyond aiosqlite's own guarantees; the agent is single-process
    asyncio, so a single shared connection is fine.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.executescript(_SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        """Add columns that later versions introduced, to a database that predates them.

        `CREATE TABLE IF NOT EXISTS` does nothing to a table that already exists, so a
        schema change needs this. Every migration here is additive with a DEFAULT, which
        is what lets an old row keep working without a rewrite.

        Existing `memory` rows default to **promoted**, because they were being acted on
        before this column existed and silently demoting them would look like amnesia.
        The garbage among them is dealt with by evidence, not by default:
        `engine/memory.py`'s `purge_unsupported` re-checks every promoted alias against
        the guard that should have stopped it being learned in the first place.
        """
        additions = {
            "memory": [
                ("status", "TEXT NOT NULL DEFAULT 'promoted'"),
                ("sightings", "INTEGER NOT NULL DEFAULT 1"),
                ("evidence", "TEXT NOT NULL DEFAULT 'fuzzy'"),
            ],
        }
        for table, columns in additions.items():
            cur = await self._c.execute(f"PRAGMA table_info({table})")
            existing = {row[1] for row in await cur.fetchall()}
            for name, definition in columns:
                if name in existing:
                    continue
                await self._c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                log.info("migrated %s: added column %s", table, name)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Store.connect() must be awaited before use")
        return self._conn

    # ---- pairings ----
    async def add_pairing(self, device_name: str, pubkey: str) -> int:
        cur = await self._c.execute(
            "INSERT INTO pairings (device_name, pubkey, paired_at) VALUES (?, ?, ?)",
            (device_name, pubkey, time.time()),
        )
        await self._c.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    # ---- sessions ----
    async def add_session(self, token: str, pairing_id: int) -> None:
        now = time.time()
        await self._c.execute(
            "INSERT INTO sessions (token, pairing_id, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?)",
            (token, pairing_id, now, now),
        )
        await self._c.commit()

    async def get_session(self, token: str) -> dict[str, Any] | None:
        cur = await self._c.execute(
            "SELECT token, pairing_id, created_at, last_seen_at FROM sessions WHERE token = ?",
            (token,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return {
            "token": row[0],
            "pairing_id": row[1],
            "created_at": row[2],
            "last_seen_at": row[3],
        }

    async def touch_session(self, token: str) -> None:
        await self._c.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE token = ?",
            (time.time(), token),
        )
        await self._c.commit()

    async def delete_session(self, token: str) -> None:
        await self._c.execute("DELETE FROM sessions WHERE token = ?", (token,))
        await self._c.commit()

    # ---- action log (Phase 3 groundwork for Phase 4's "undo that") ----
    async def log_action(
        self,
        pairing_id: int,
        session_token: str,
        action: str,
        outcome: str,
        args: dict[str, Any] | None = None,
        transcript: str | None = None,
    ) -> int:
        """Persists one executed (or attempted) action. `outcome` is
        "success" | "failure" | "no_match". `args` must never contain secrets —
        it's a plain dict of the action's own parameters (app name, direction, ...),
        JSON-encoded as-is."""
        cur = await self._c.execute(
            "INSERT INTO action_log "
            "(pairing_id, session_token, action, args, transcript, outcome, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                pairing_id,
                session_token,
                action,
                json.dumps(args) if args is not None else None,
                transcript,
                outcome,
                time.time(),
            ),
        )
        await self._c.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def get_recent_actions(
        self, pairing_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        cur = await self._c.execute(
            "SELECT id, pairing_id, session_token, action, args, transcript, outcome, created_at "
            "FROM action_log WHERE pairing_id = ? ORDER BY id DESC LIMIT ?",
            (pairing_id, limit),
        )
        rows = await cur.fetchall()
        return [
            {
                "id": row[0],
                "pairing_id": row[1],
                "session_token": row[2],
                "action": row[3],
                "args": json.loads(row[4]) if row[4] is not None else None,
                "transcript": row[5],
                "outcome": row[6],
                "created_at": row[7],
            }
            for row in rows
        ]

    # ---- file tags (Feature B) ----
    async def set_tag(self, tag: str, path: str) -> None:
        """Points `tag` at `path`, replacing any previous target for that tag.

        Re-tagging is an UPSERT rather than an error: "tag this as tonight's assignment"
        said twice on two different days means the second one, and refusing the second
        would be pedantry the user has no way to resolve by voice.
        """
        key = _tag_key(tag)
        await self._c.execute(
            "INSERT INTO file_tags (tag, display_tag, path, created_at, used_at) "
            "VALUES (?, ?, ?, ?, NULL) "
            "ON CONFLICT(tag) DO UPDATE SET display_tag=excluded.display_tag, "
            "path=excluded.path, created_at=excluded.created_at",
            (key, tag.strip(), path, time.time()),
        )
        await self._c.commit()

    async def get_tag(self, tag: str) -> dict[str, Any] | None:
        """The row for `tag`, or None. Does NOT check that the path still exists — that
        is the caller's job, because "the tagged file is gone" and "there is no such
        tag" are different things to tell the user (engine/tags.py)."""
        cur = await self._c.execute(
            "SELECT tag, display_tag, path, created_at, used_at FROM file_tags WHERE tag = ?",
            (_tag_key(tag),),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return {
            "tag": row[0], "display_tag": row[1], "path": row[2],
            "created_at": row[3], "used_at": row[4],
        }

    async def touch_tag(self, tag: str) -> None:
        await self._c.execute(
            "UPDATE file_tags SET used_at = ? WHERE tag = ?", (time.time(), _tag_key(tag))
        )
        await self._c.commit()

    async def list_tags(self) -> list[dict[str, Any]]:
        """All tags, most recently created first.

        `rowid` breaks ties because `time.time()` has ~15ms resolution on Windows, so
        several tags created in quick succession genuinely share a timestamp — without
        a second key their order would be whatever SQLite happened to return.
        """
        cur = await self._c.execute(
            "SELECT tag, display_tag, path, created_at, used_at FROM file_tags "
            "ORDER BY created_at DESC, rowid DESC"
        )
        rows = await cur.fetchall()
        return [
            {
                "tag": row[0], "display_tag": row[1], "path": row[2],
                "created_at": row[3], "used_at": row[4],
            }
            for row in rows
        ]

    async def delete_tag(self, tag: str) -> bool:
        """Removes `tag`. Returns whether there was anything to remove, so the caller
        can say "removed it" or "there was no such tag" honestly."""
        cur = await self._c.execute("DELETE FROM file_tags WHERE tag = ?", (_tag_key(tag),))
        await self._c.commit()
        return cur.rowcount > 0

    # ---- workflows (engine/workflows.py owns the policy; this is just storage) ----
    async def set_workflow(self, name: str, steps: list[str]) -> None:
        """Stores `name` -> `steps`, replacing any previous definition wholesale.

        Replacement rather than merge, and for the same reason re-tagging replaces: the
        user redefining a workflow by voice means the new one, and there is no way to
        express "merge these" out loud. The steps are deleted first so a redefinition to
        FEWER steps can't leave orphaned trailing rows behind.
        """
        key = _tag_key(name)
        now = time.time()
        await self._c.execute(
            "INSERT INTO workflows (name, display_name, created_at, used_at) "
            "VALUES (?, ?, ?, NULL) "
            "ON CONFLICT(name) DO UPDATE SET display_name=excluded.display_name, "
            "created_at=excluded.created_at",
            (key, name.strip(), now),
        )
        await self._c.execute("DELETE FROM workflow_steps WHERE workflow = ?", (key,))
        await self._c.executemany(
            "INSERT INTO workflow_steps (workflow, position, command) VALUES (?, ?, ?)",
            [(key, i, command) for i, command in enumerate(steps)],
        )
        await self._c.commit()

    async def get_workflow(self, name: str) -> dict[str, Any] | None:
        key = _tag_key(name)
        cur = await self._c.execute(
            "SELECT name, display_name, created_at, used_at FROM workflows WHERE name = ?",
            (key,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        cur = await self._c.execute(
            "SELECT command FROM workflow_steps WHERE workflow = ? ORDER BY position",
            (key,),
        )
        steps = [r[0] for r in await cur.fetchall()]
        return {
            "name": row[0], "display_name": row[1], "created_at": row[2],
            "used_at": row[3], "steps": steps,
        }

    async def list_workflows(self) -> list[dict[str, Any]]:
        """Every workflow with its steps, most recently created first (`rowid` breaks
        ties for the same reason `list_tags` uses it)."""
        cur = await self._c.execute(
            "SELECT name, display_name, created_at, used_at FROM workflows "
            "ORDER BY created_at DESC, rowid DESC"
        )
        rows = await cur.fetchall()
        cur = await self._c.execute(
            "SELECT workflow, command FROM workflow_steps ORDER BY workflow, position"
        )
        steps: dict[str, list[str]] = {}
        for workflow, command in await cur.fetchall():
            steps.setdefault(workflow, []).append(command)
        return [
            {
                "name": row[0], "display_name": row[1], "created_at": row[2],
                "used_at": row[3], "steps": steps.get(row[0], []),
            }
            for row in rows
        ]

    async def touch_workflow(self, name: str) -> None:
        await self._c.execute(
            "UPDATE workflows SET used_at = ? WHERE name = ?", (time.time(), _tag_key(name))
        )
        await self._c.commit()

    async def delete_workflow(self, name: str) -> bool:
        """Removes `name` and its steps. Returns whether there was anything to remove."""
        key = _tag_key(name)
        cur = await self._c.execute("DELETE FROM workflows WHERE name = ?", (key,))
        await self._c.execute("DELETE FROM workflow_steps WHERE workflow = ?", (key,))
        await self._c.commit()
        return cur.rowcount > 0

    # ---- triggers (engine/triggers.py owns the policy) ----
    async def add_trigger(self, event: str, action: str, payload: dict[str, Any]) -> int:
        cur = await self._c.execute(
            "INSERT INTO triggers (event, action, payload, enabled, created_at, last_fired_at) "
            "VALUES (?, ?, ?, 1, ?, NULL)",
            (event, action, json.dumps(payload), time.time()),
        )
        await self._c.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def list_triggers(
        self, event: str | None = None, *, enabled_only: bool = True
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, event, action, payload, enabled, created_at, last_fired_at FROM triggers"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if event is not None:
            clauses.append("event = ?")
            params.append(event)
        if enabled_only:
            clauses.append("enabled = 1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        cur = await self._c.execute(sql, tuple(params))
        return [
            {
                "id": row[0], "event": row[1], "action": row[2],
                "payload": json.loads(row[3]), "enabled": bool(row[4]),
                "created_at": row[5], "last_fired_at": row[6],
            }
            for row in await cur.fetchall()
        ]

    async def delete_trigger(self, trigger_id: int) -> bool:
        cur = await self._c.execute("DELETE FROM triggers WHERE id = ?", (trigger_id,))
        await self._c.commit()
        return cur.rowcount > 0

    async def note_trigger_fired(self, trigger_id: int) -> None:
        await self._c.execute(
            "UPDATE triggers SET last_fired_at = ? WHERE id = ?", (time.time(), trigger_id)
        )
        await self._c.commit()

    # ---- notification queue (engine/triggers.py + transport/control.py) ----
    async def enqueue_notification(
        self, event: str, title: str, body: str = "", created_at: float | None = None
    ) -> int:
        """Stores one notification as UNDELIVERED. `created_at` defaults to now but is
        overridable so a notification raised before the store was reachable still carries
        the time the event actually happened."""
        cur = await self._c.execute(
            "INSERT INTO notifications (event, title, body, created_at, delivered_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (event, title, body, created_at if created_at is not None else time.time()),
        )
        await self._c.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    async def pending_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        """Undelivered notifications, OLDEST first — a backlog is read in the order the
        events happened, not newest-first like a listing."""
        cur = await self._c.execute(
            "SELECT id, event, title, body, created_at FROM notifications "
            "WHERE delivered_at IS NULL ORDER BY created_at, id LIMIT ?",
            (limit,),
        )
        return [
            {"id": row[0], "event": row[1], "title": row[2], "body": row[3],
             "created_at": row[4]}
            for row in await cur.fetchall()
        ]

    async def mark_notification_delivered(self, notification_id: int) -> None:
        """Called only AFTER the send actually returned — a notification is not delivered
        because we tried, it is delivered because the socket accepted it."""
        await self._c.execute(
            "UPDATE notifications SET delivered_at = ? WHERE id = ?",
            (time.time(), notification_id),
        )
        await self._c.commit()

    async def undelivered_count(self) -> int:
        cur = await self._c.execute(
            "SELECT COUNT(*) FROM notifications WHERE delivered_at IS NULL"
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    # ---- learned memory (engine/memory.py owns the policy; this is just storage) ----
    async def put_memory(
        self,
        kind: str,
        key: str,
        value: str,
        subject: str,
        *,
        status: str = "provisional",
        evidence: str = "fuzzy",
    ) -> int:
        """Writes or reinforces one learned fact. Returns its sighting count afterwards.

        An UPSERT that PRESERVES `created_at`, `hits` and `failures` when the value is
        unchanged, and resets `failures` when the value changes — re-learning the same
        thing shouldn't look like a brand-new fact, but correcting a fact should clear the
        bad record that made it look unreliable.

        `sightings` increments only when the SAME value is seen again, which is what makes
        it evidence of a repeated observation rather than a write counter. A changed value
        resets it to 1: the old agreement is about a different fact.

        Status only ever moves UP here (provisional -> promoted). A fact backed by strong
        evidence arrives promoted; one backed by a similarity score arrives provisional and
        is promoted by `engine/memory.py` when the sightings justify it. A later weak
        sighting must not quietly demote a fact the user themselves confirmed.
        """
        now = time.time()
        await self._c.execute(
            "INSERT INTO memory (kind, key, value, subject, hits, failures, "
            "created_at, updated_at, used_at, status, sightings, evidence) "
            "VALUES (?, ?, ?, ?, 0, 0, ?, ?, NULL, ?, 1, ?) "
            "ON CONFLICT(kind, key) DO UPDATE SET "
            "  value=excluded.value, subject=excluded.subject, updated_at=excluded.updated_at, "
            "  failures=CASE WHEN memory.value = excluded.value THEN memory.failures ELSE 0 END, "
            "  sightings=CASE WHEN memory.value = excluded.value "
            "                 THEN memory.sightings + 1 ELSE 1 END, "
            "  status=CASE WHEN memory.status = 'promoted' OR excluded.status = 'promoted' "
            "              THEN 'promoted' ELSE excluded.status END, "
            "  evidence=excluded.evidence",
            (kind, key, value, subject, now, now, status, evidence),
        )
        await self._c.commit()
        row = await self.get_memory(kind, key)
        return int(row["sightings"]) if row else 1

    async def promote_memory(self, kind: str, key: str, evidence: str | None = None) -> None:
        """Marks a fact as trusted enough to act on."""
        if evidence is None:
            await self._c.execute(
                "UPDATE memory SET status = 'promoted', updated_at = ? "
                "WHERE kind = ? AND key = ?",
                (time.time(), kind, key),
            )
        else:
            await self._c.execute(
                "UPDATE memory SET status = 'promoted', evidence = ?, updated_at = ? "
                "WHERE kind = ? AND key = ?",
                (evidence, time.time(), kind, key),
            )
        await self._c.commit()

    async def delete_provisional_before(self, cutoff: float) -> int:
        """Drops provisional facts last reinforced before `cutoff`.

        This is how a one-off mistranscription disappears on its own. A fact nobody has
        repeated in weeks is not a fact about this user; it is a thing that happened once.
        """
        cur = await self._c.execute(
            "DELETE FROM memory WHERE status = 'provisional' AND updated_at < ?", (cutoff,)
        )
        await self._c.commit()
        return cur.rowcount

    async def get_memory(self, kind: str, key: str) -> dict[str, Any] | None:
        cur = await self._c.execute(
            f"SELECT {_MEMORY_COLUMNS} FROM memory WHERE kind = ? AND key = ?",
            (kind, key),
        )
        row = await cur.fetchone()
        return _memory_row(row) if row is not None else None

    async def list_memory(
        self, kind: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """All learned facts, most recently updated first. `rowid` breaks ties for the
        same reason `list_tags` uses it: `time.time()` has ~15ms resolution on Windows, so
        facts learned in one command genuinely share a timestamp."""
        sql = f"SELECT {_MEMORY_COLUMNS} FROM memory"
        params: list[Any] = []
        if kind is not None:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY updated_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        cur = await self._c.execute(sql, tuple(params))
        return [_memory_row(row) for row in await cur.fetchall()]

    async def note_memory_use(self, kind: str, key: str, *, success: bool) -> int:
        """Records that a fact was USED, and how it went. Returns the fact's failure
        count afterwards, which is what `engine/memory.py` reads to decide a stale fact
        has failed often enough to be dropped rather than repeatedly retried."""
        now = time.time()
        if success:
            await self._c.execute(
                "UPDATE memory SET hits = hits + 1, failures = 0, used_at = ? "
                "WHERE kind = ? AND key = ?",
                (now, kind, key),
            )
        else:
            await self._c.execute(
                "UPDATE memory SET failures = failures + 1, used_at = ? "
                "WHERE kind = ? AND key = ?",
                (now, kind, key),
            )
        await self._c.commit()
        row = await self.get_memory(kind, key)
        return int(row["failures"]) if row else 0

    async def delete_memory(self, kind: str, key: str) -> bool:
        cur = await self._c.execute(
            "DELETE FROM memory WHERE kind = ? AND key = ?", (kind, key)
        )
        await self._c.commit()
        return cur.rowcount > 0

    async def clear_memory(self, kind: str | None = None) -> int:
        if kind is None:
            cur = await self._c.execute("DELETE FROM memory")
        else:
            cur = await self._c.execute("DELETE FROM memory WHERE kind = ?", (kind,))
        await self._c.commit()
        return cur.rowcount

