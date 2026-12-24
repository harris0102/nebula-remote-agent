"""Tests for triggers and phone notifications (engine/triggers.py + the delivery path).

This is the first thing the agent does without being asked, and the risk it carries is
not that it does something harmful — it is that it does NOTHING and says otherwise. So
most of these tests are about honesty:

  * an event we can't watch for yet is declined BY NAME, not misheard;
  * a notification is marked delivered only after a phone actually received it;
  * a queued backlog arrives oldest-first and is labelled as queued, with the time the
    EVENT happened rather than the time it was delivered.

`TestDeliveryOverTheWire` drives the real `_Connection` through pairing, which is the
only moment queued notifications can reach the phone at all.
"""

from __future__ import annotations

import json
import time

import pytest
from shared.protocol.messages import PROTOCOL_VERSION, MsgType

from remote_agent.engine.triggers import (
    Action,
    Event,
    TriggerEngine,
    match_event,
)


@pytest.fixture
def triggers(store):
    return TriggerEngine(store)


# ---------------------------------------------------------------------------
# Recognizing the event
# ---------------------------------------------------------------------------


class TestEventMatching:
    @pytest.mark.parametrize(
        "phrase",
        [
            "my computer starts", "my computer starts up", "my laptop turns on",
            "my pc starts", "windows starts", "my computer boots",
            "I turn on my computer", "my computer wakes up",
        ],
    )
    def test_startup_phrasings(self, phrase):
        event, supported = match_event(phrase)
        assert event is Event.STARTUP
        assert supported

    @pytest.mark.parametrize(
        "phrase,expected",
        [
            ("a download finishes", Event.DOWNLOAD_FINISHED),
            ("a file finishes downloading", Event.DOWNLOAD_FINISHED),
            ("an app opens", Event.APP_OPENED),
        ],
    )
    def test_designed_for_but_unsupported_events_are_still_recognized(self, phrase, expected):
        # Recognized so they can be declined by name — "I can't watch for that yet" is a
        # true answer; "I didn't catch that" blames the user for a missing feature.
        event, supported = match_event(phrase)
        assert event is expected
        assert not supported

    @pytest.mark.parametrize("phrase", ["the moon is full", "my cat sneezes"])
    def test_nonsense_matches_nothing(self, phrase):
        event, supported = match_event(phrase)
        assert event is None and not supported


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    async def test_creating_a_startup_trigger(self, triggers, store):
        ok, message = await triggers.create("my computer starts")
        assert ok
        rows = await store.list_triggers(Event.STARTUP.value)
        assert len(rows) == 1
        assert rows[0]["action"] == Action.NOTIFY_PHONE.value
        # The two real limitations are stated up front, not discovered later.
        assert "running" in message
        assert "waits until" in message

    async def test_creating_it_twice_does_not_duplicate(self, triggers, store):
        await triggers.create("my computer starts")
        ok, message = await triggers.create("when my computer boots")
        assert ok
        assert "already" in message
        assert len(await store.list_triggers(Event.STARTUP.value)) == 1

    async def test_a_custom_message_is_stored(self, triggers, store):
        await triggers.create("my computer starts", "Someone turned your laptop on")
        rows = await store.list_triggers(Event.STARTUP.value)
        assert rows[0]["payload"]["message"] == "Someone turned your laptop on"

    async def test_an_unsupported_event_is_declined_by_name(self, triggers, store):
        ok, message = await triggers.create("a download finishes")
        assert not ok
        assert "download finishing" in message
        assert await store.list_triggers() == []

    async def test_an_unrecognized_event_says_what_it_can_do(self, triggers):
        ok, message = await triggers.create("the moon is full")
        assert not ok
        assert "computer starts" in message

    async def test_deleting_a_trigger(self, triggers, store):
        await triggers.create("my computer starts")
        ok, message = await triggers.delete("my computer starts")
        assert ok
        assert "won't message you" in message
        assert await store.list_triggers() == []

    async def test_deleting_one_that_was_never_set(self, triggers):
        ok, message = await triggers.delete("my computer starts")
        assert not ok
        assert "wasn't set" in message

    async def test_listing_when_there_are_none(self, triggers):
        assert "don't have any triggers" in await triggers.list_message()

    async def test_listing_mentions_undelivered_backlog(self, triggers, store):
        await triggers.create("my computer starts")
        await triggers.fire(Event.STARTUP)
        message = await triggers.list_message()
        assert "computer starts" in message
        assert "waiting to reach your phone" in message


# ---------------------------------------------------------------------------
# Firing
# ---------------------------------------------------------------------------


class TestFiring:
    async def test_firing_queues_a_notification(self, triggers, store):
        await triggers.create("my computer starts")
        queued = await triggers.fire(Event.STARTUP)

        assert len(queued) == 1
        pending = await store.pending_notifications()
        assert pending[0]["event"] == "startup"
        assert pending[0]["title"]

    async def test_firing_with_no_trigger_does_nothing(self, triggers, store):
        assert await triggers.fire(Event.STARTUP) == []
        assert await store.pending_notifications() == []

    async def test_the_custom_message_becomes_the_title(self, triggers, store):
        await triggers.create("my computer starts", "Someone turned your laptop on")
        await triggers.fire(Event.STARTUP)
        pending = await store.pending_notifications()
        assert pending[0]["title"] == "Someone turned your laptop on"

    async def test_firing_records_when_the_trigger_last_fired(self, triggers, store):
        await triggers.create("my computer starts")
        await triggers.fire(Event.STARTUP)
        rows = await store.list_triggers(Event.STARTUP.value)
        assert rows[0]["last_fired_at"] is not None

    async def test_a_notification_stays_undelivered_until_marked(self, triggers, store):
        await triggers.create("my computer starts")
        await triggers.fire(Event.STARTUP)
        assert await store.undelivered_count() == 1

        pending = await triggers.pending()
        await triggers.mark_delivered(pending[0][0])
        assert await store.undelivered_count() == 0
        assert await store.pending_notifications() == []

    async def test_the_backlog_is_oldest_first(self, triggers, store):
        for index in range(3):
            await store.enqueue_notification(
                "startup", f"boot {index}", created_at=time.time() - (10 - index)
            )
        pending = await triggers.pending()
        assert [n.title for _id, n in pending] == ["boot 0", "boot 1", "boot 2"]

    async def test_queued_notifications_carry_the_event_time_not_the_send_time(
        self, triggers, store
    ):
        happened_at = time.time() - 4 * 3600
        await store.enqueue_notification("startup", "Your computer started",
                                         created_at=happened_at)
        _id, notification = (await triggers.pending())[0]
        assert notification.queued is True
        assert abs(notification.created_at - happened_at) < 1
        payload = notification.to_payload()
        assert payload["queued"] is True
        assert payload["created_at"] == int(happened_at * 1000)


# ---------------------------------------------------------------------------
# Delivery over the real connection
# ---------------------------------------------------------------------------


def _pair_message(secret: str) -> str:
    return json.dumps({
        "v": PROTOCOL_VERSION, "type": "pair.hello", "id": "m1", "seq": 1,
        "ts": 0, "data": {"secret": secret, "device_name": "phone", "pubkey": "pk"},
    })


class TestDeliveryOverTheWire:
    async def test_a_queued_notification_is_delivered_on_pairing(
        self, server, make_connection, pairing, store
    ):
        await TriggerEngine(store).create("my computer starts")
        await TriggerEngine(store).fire(Event.STARTUP)

        conn, ws = make_connection()
        secret = pairing.issue_secret()
        await conn.handle_message(_pair_message(secret))

        notifies = [m for m in ws.sent if m["type"] == MsgType.AGENT_NOTIFY.value]
        assert len(notifies) == 1
        assert notifies[0]["data"]["event"] == "startup"
        assert notifies[0]["data"]["queued"] is True
        # And it is marked delivered — a second pairing must not repeat it.
        assert await store.undelivered_count() == 0

    async def test_it_is_not_delivered_twice(self, server, make_connection, pairing, store):
        await TriggerEngine(store).create("my computer starts")
        await TriggerEngine(store).fire(Event.STARTUP)

        conn, ws = make_connection()
        await conn.handle_message(_pair_message(pairing.issue_secret()))
        assert [m for m in ws.sent if m["type"] == MsgType.AGENT_NOTIFY.value]

        conn2, ws2 = make_connection()
        await conn2.handle_message(_pair_message(pairing.issue_secret()))
        assert [m for m in ws2.sent if m["type"] == MsgType.AGENT_NOTIFY.value] == []

    async def test_pairing_with_nothing_queued_sends_no_notifications(
        self, server, make_connection, pairing
    ):
        conn, ws = make_connection()
        await conn.handle_message(_pair_message(pairing.issue_secret()))
        assert [m for m in ws.sent if m["type"] == MsgType.AGENT_NOTIFY.value] == []

    async def test_the_phone_cannot_send_a_notification_back(
        self, server, make_connection, pairing
    ):
        conn, ws = make_connection()
        await conn.handle_message(_pair_message(pairing.issue_secret()))
        token = next(m for m in ws.sent if m["type"] == "pair.ok")["data"]["session"]

        await conn.handle_message(json.dumps({
            "v": PROTOCOL_VERSION, "type": "agent.notify", "id": "m2", "seq": 2,
            "ts": 0, "session": token,
            "data": {"event": "startup", "title": "spoofed"},
        }))
        error = ws.sent[-1]
        assert error["type"] == "error"
        assert error["data"]["code"] == "unexpected_direction"


# ---------------------------------------------------------------------------
# By voice, through the router
# ---------------------------------------------------------------------------


class TestByVoice:
    @pytest.fixture
    def router(self, controller, store):
        import asyncio

        from remote_agent.engine.commands import CommandRouter
        from remote_agent.engine.session import SessionContext

        return CommandRouter(
            controller=controller, browser=None, store=store,
            session_context=SessionContext(), loop=asyncio.get_event_loop(),
            pairing_id=1,
        )

    async def test_the_requirements_own_sentence(self, router, store):
        handled = await router.try_handle(
            "message me on my phone whenever my computer starts"
        )
        assert handled.action == "trigger_create"
        assert handled.success, handled.message
        assert len(await store.list_triggers("startup")) == 1

    async def test_listing_triggers_by_voice(self, router):
        await router.try_handle("notify me when my computer starts")
        listed = await router.try_handle("list my triggers")
        assert "computer starts" in listed.message

    async def test_deleting_a_trigger_by_voice(self, router, store):
        await router.try_handle("notify me when my computer starts")
        handled = await router.try_handle("stop messaging me when my computer starts")
        assert handled.success
        assert await store.list_triggers() == []

    async def test_an_unsupported_event_is_declined_honestly(self, router, store):
        handled = await router.try_handle("message me when a download finishes")
        assert not handled.success
        assert "yet" in handled.message
        assert await store.list_triggers() == []


# ---------------------------------------------------------------------------
# Running at login
# ---------------------------------------------------------------------------


class TestRunAtStartup:
    def test_the_controller_reports_registration(self, controller):
        assert controller.runs_at_startup() is False
        assert controller.set_run_at_startup(True, "run-me.exe") is True
        assert controller.runs_at_startup() is True
        assert controller.startup_command == "run-me.exe"

    def test_unregistering(self, controller):
        controller.set_run_at_startup(True, "run-me.exe")
        controller.set_run_at_startup(False)
        assert controller.runs_at_startup() is False

    def test_registering_is_refused_honestly_when_unsupported(self, controller):
        controller.set_run_at_startup_result = False
        assert controller.set_run_at_startup(True, "run-me.exe") is False
        assert controller.runs_at_startup() is False

    def test_the_default_controller_reports_no_support(self):
        # A PlatformController without autostart support says "not registered" rather
        # than pretending — the entrypoint prints manual instructions in that case.
        from remote_agent.platform.base import PlatformController

        assert PlatformController.set_run_at_startup(object(), True, "x") is False
        assert PlatformController.runs_at_startup(object()) is False

    def test_the_startup_command_carries_a_working_directory(self):
        # The Run entry must cd first: the agent reads config.toml relative to the CWD,
        # so a bare interpreter invocation starts in system32 and dies on a missing file.
        from remote_agent.__main__ import _startup_command

        command = _startup_command()
        assert "remote_agent" in command
        assert "cd /d" in command or command.endswith('"')
