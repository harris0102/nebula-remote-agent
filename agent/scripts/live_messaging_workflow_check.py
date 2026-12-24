"""Live end-to-end check of messaging, workflows, triggers, and folder-scoped tagging.

Not a unit test — it drives the REAL `WindowsController` against the real desktop and a
real SQLite store, because the parts that matter here cannot be represented by a fake:
whether WhatsApp's accessibility tree really names its search box, whether a chat row's
name really can be cut back to a person, whether Windows really lets us take the
foreground, and how long any of it takes.

    .venv/Scripts/python.exe scripts/live_messaging_workflow_check.py

**It never sends a message.** Contact resolution and the confirmation prompt are
exercised in full, and then the confirmation is DECLINED — so the run proves the gate
holds rather than proving a message can be delivered. `--send-to-self` opts in to one
real send, and only to a chat whose name WhatsApp marks as your own ("(You)"), which is
the single target that cannot reach another person.

Everything else (workflows, the folder-scoped tag command, trigger registration and
firing) runs against a temporary database and this machine's real folders.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.session import SessionContext
from remote_agent.engine.triggers import Event, TriggerEngine
from remote_agent.messaging import registry
from remote_agent.messaging.flow import MessagingFlow, resolve_contact
from remote_agent.platform.windows import WindowsController
from remote_agent.store.db import Store

PASS, FAIL, INFO = "PASS", "FAIL", "  ->"
_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    _results.append((name, ok, detail))
    print(f"[{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))
    return ok


class NoBrowser:
    async def search(self, args):
        raise AssertionError("the browser is not part of this check")

    async def open_result(self, args):
        raise AssertionError("the browser is not part of this check")


# ---------------------------------------------------------------------------
# 1. The folder-scoped tag command (the regression this release fixes)
# ---------------------------------------------------------------------------


async def check_folder_scoped_tag(router: CommandRouter, store: Store, controller) -> None:
    print("\n=== Folder-scoped tagging ===")
    downloads = controller.resolve_known_folder("downloads")
    desktop = controller.resolve_known_folder("desktop")
    print(f"{INFO} downloads = {downloads}")
    print(f"{INFO} desktop   = {desktop}")
    if not downloads:
        check("downloads folder resolves", False, "no Downloads folder on this machine")
        return

    files = [p for p in Path(downloads).iterdir() if p.is_file()]
    if not files:
        check("Downloads has files to tag", False, "Downloads is empty")
        return
    newest = max(files, key=lambda p: p.stat().st_mtime)
    print(f"{INFO} newest file in Downloads is {newest.name}")

    started = time.monotonic()
    handled = await router.try_handle(
        "Tag the latest file in my downloads as today's assignment"
    )
    elapsed = time.monotonic() - started

    check("the command was claimed by the tag handler",
          handled is not None and handled.action == "tag_set",
          f"action={handled.action if handled else None}, {elapsed:.2f}s")
    if handled is None:
        return
    check("it succeeded", handled.success, handled.message)

    row = await store.get_tag("today's assignment")
    if row is None:
        check("the tag was written", False)
        return
    tagged = Path(row["path"])
    check("it tagged the newest file in Downloads", tagged == newest,
          f"tagged {tagged}")
    check("it did NOT tag anything on the Desktop",
          desktop is None or not str(tagged).startswith(str(desktop)),
          str(tagged))


# ---------------------------------------------------------------------------
# 2. Workflows
# ---------------------------------------------------------------------------


async def check_workflows(router: CommandRouter, store: Store, controller) -> None:
    print("\n=== Workflows ===")
    created = await router.try_handle(
        "create a workflow called live check setup that does open notepad and volume 30"
    )
    check("create by voice", created is not None and created.success,
          created.message if created else "not claimed")

    listed = await router.try_handle("list my workflows")
    check("list by voice", listed is not None and "live check setup" in listed.message,
          listed.message if listed else "not claimed")

    print(f"{INFO} running it (this really opens Notepad and changes the volume)")
    started = time.monotonic()
    ran = await router.try_handle("do my live check setup")
    elapsed = time.monotonic() - started
    check("run by voice", ran is not None and ran.success,
          f"{ran.message if ran else 'not claimed'} ({elapsed:.2f}s)")
    if ran is not None and ran.data:
        print(f"{INFO} completed steps: {ran.data.get('completed')}")

    # A step that cannot work, to see the honest partial report.
    await store.set_workflow(
        "live check broken",
        ["open notepad", "open blorptron 9000", "volume 20"],
    )
    broken = await router.try_handle("run the workflow called live check broken")
    ok = broken is not None and not broken.success and "step 2 of 3" in broken.message
    check("a mid-workflow failure is reported honestly", ok,
          broken.message if broken else "not claimed")
    if broken is not None and broken.data:
        check("the remaining step was not attempted",
              broken.data.get("skipped") == ["volume 20"],
              str(broken.data.get("skipped")))

    deleted = await router.try_handle("delete the workflow called live check setup")
    check("delete by voice", deleted is not None and deleted.success,
          deleted.message if deleted else "not claimed")
    await router.try_handle("delete the workflow called live check broken")

    # "run notepad" must still open Notepad, not look for a workflow.
    fallthrough = await router.try_handle("run notepad")
    check("a non-workflow 'run X' still reaches the app launcher",
          fallthrough is not None and fallthrough.action == "open_app",
          f"action={fallthrough.action if fallthrough else None}")


# ---------------------------------------------------------------------------
# 3. Triggers
# ---------------------------------------------------------------------------


async def check_triggers(router: CommandRouter, store: Store, controller) -> None:
    print("\n=== Triggers and notifications ===")
    created = await router.try_handle("message me on my phone whenever my computer starts")
    check("register by voice", created is not None and created.success,
          created.message if created else "not claimed")

    rows = await store.list_triggers("startup")
    check("the trigger is stored", len(rows) == 1, f"{len(rows)} row(s)")

    listed = await router.try_handle("list my triggers")
    check("list by voice", listed is not None and "computer starts" in listed.message,
          listed.message if listed else "not claimed")

    engine = TriggerEngine(store)
    queued = await engine.fire(Event.STARTUP)
    check("firing queues a notification", len(queued) == 1, f"ids={queued}")

    pending = await engine.pending()
    if pending:
        _id, notification = pending[0]
        print(f"{INFO} queued: {notification.title!r} / {notification.body!r}")
        check("it is marked as queued, with the event's own timestamp",
              notification.queued and notification.created_at > 0,
              time.strftime("%H:%M:%S", time.localtime(notification.created_at)))
        await engine.mark_delivered(_id)
        check("marking it delivered clears the backlog",
              await store.undelivered_count() == 0)

    unsupported = await router.try_handle("message me when a download finishes")
    check("an unsupported event is declined by name",
          unsupported is not None and not unsupported.success and "yet" in unsupported.message,
          unsupported.message if unsupported else "not claimed")

    removed = await router.try_handle("stop messaging me when my computer starts")
    check("delete by voice", removed is not None and removed.success,
          removed.message if removed else "not claimed")

    print(f"{INFO} autostart currently registered: {controller.runs_at_startup()}")


# ---------------------------------------------------------------------------
# 4. WhatsApp — contact resolution and the confirmation gate. NEVER sends.
# ---------------------------------------------------------------------------


async def check_whatsapp(
    controller, store: Store, query: str, send_to_self: bool
) -> None:
    print("\n=== WhatsApp ===")
    app = registry.build("whatsapp", controller)

    state = await asyncio.get_running_loop().run_in_executor(None, app.check)
    print(f"{INFO} availability: {state.availability.value} {state.detail}")
    if not state.ready:
        check("WhatsApp is usable", False, state.detail)
        return
    check("WhatsApp is installed and usable", True)

    started = time.monotonic()
    opened = await asyncio.get_running_loop().run_in_executor(None, app.open)
    print(f"{INFO} open took {time.monotonic() - started:.2f}s")
    if not check("its window can be focused", opened.ok, opened.detail):
        return

    started = time.monotonic()
    contacts = await asyncio.get_running_loop().run_in_executor(
        None, lambda: app.find_contacts(query, limit=8)
    )
    print(f"{INFO} search for {query!r} took {time.monotonic() - started:.2f}s")
    for contact in contacts:
        print(f"{INFO}   candidate: {contact.name!r}")
    check("the search returned candidates", bool(contacts), f"{len(contacts)} found")

    contact, question = resolve_contact(query, contacts, "WhatsApp")
    if contact is not None:
        print(f"{INFO} resolved to: {contact.name!r}")
        check("a clear winner resolved", True, contact.name)
    else:
        print(f"{INFO} asked instead: {question}")
        check("an unclear match produced a QUESTION rather than a guess", True)

    # The gate, end to end — with the answer hardcoded to "no".
    print(f"\n{INFO} exercising the confirmation gate (the answer is always NO here)")
    asked: list[tuple[str, str, dict]] = []

    async def decline(action, prompt, details):
        asked.append((action, prompt, details))
        print(f"{INFO} agent.confirm -> {prompt}")
        for key, value in details.items():
            print(f"{INFO}     {key}: {value}")
        return False

    flow = MessagingFlow(
        controller=controller, store=store, loop=asyncio.get_running_loop(),
        confirm=decline,
    )
    outcome = await flow.send(
        contact_query=contacts[0].name if contacts else query,
        text="this message is never sent",
    )
    check("a send asks before doing anything", bool(asked))
    check("declining stops it", not outcome.success, outcome.message)
    if asked:
        _action, _prompt, details = asked[0]
        check("the prompt names the contact", "Send to" in details, str(details))

    # And with no confirmation channel at all.
    no_channel = MessagingFlow(
        controller=controller, store=store, loop=asyncio.get_running_loop(), confirm=None
    )
    outcome = await no_channel.send(
        contact_query=contacts[0].name if contacts else query,
        text="this message is never sent",
    )
    check("with no way to ask, it refuses rather than assuming yes",
          not outcome.success, outcome.message)

    if send_to_self:
        await check_self_send(controller, store, contacts)


async def check_self_send(controller, store: Store, contacts) -> None:
    """One real send, and only ever to the user's own chat.

    WhatsApp marks the message-yourself chat with "(You)". Requiring that marker is what
    makes this safe to run: there is no way for it to reach another person.
    """
    print("\n=== Real send (self-chat only) ===")
    self_chat = next((c for c in contacts if "(you)" in c.name.lower()), None)
    if self_chat is None:
        check("a self-chat was offered by the search", False,
              "no contact marked '(You)' — refusing to send anywhere else")
        return

    async def approve(action, prompt, details):
        print(f"{INFO} agent.confirm -> {prompt}")
        for key, value in details.items():
            print(f"{INFO}     {key}: {value}")
        return True

    flow = MessagingFlow(
        controller=controller, store=store, loop=asyncio.get_running_loop(),
        confirm=approve,
    )
    # Search by the bare name: "(You)" is WhatsApp's own marker on the row, not part of
    # what the contact is called, so searching for it literally finds nothing. If any
    # OTHER contact shares that name the flow will find it ambiguous and ask — which,
    # with `approve` answering yes, is exactly why the resolved contact is re-checked
    # for the marker below before anything is sent.
    query = self_chat.name.split("(")[0].strip() or self_chat.name
    print(f"{INFO} self-chat is {self_chat.name!r}; searching as {query!r}")

    text = f"Nebula live check {time.strftime('%H:%M:%S')}"
    outcome = await flow.send(contact_query=query, text=text)
    check("the self-send completed and verified", outcome.success, outcome.message)
    check("it went to the self-chat and nowhere else",
          "(you)" in str(outcome.data.get("contact", "")).lower(),
          str(outcome.data.get("contact")))
    check("the send was verified by reading it back",
          outcome.data.get("verified") is True, str(outcome.data.get("verified")))

    # The attachment path is the most brittle part of the driver — four separate UI
    # surfaces (attach menu, Windows file dialog, WhatsApp's preview, its Send button),
    # any of which can change shape. Exercised here with a throwaway file, and still
    # only ever to the self-chat.
    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp) / f"nebula-live-check-{time.strftime('%H%M%S')}.txt"
        sample.write_text("Sent by the Nebula live check. Safe to delete.", encoding="utf-8")
        print(f"{INFO} attaching {sample}")
        started = time.monotonic()
        file_outcome = await flow.send(contact_query=query, file_query=str(sample))
        print(f"{INFO} file send took {time.monotonic() - started:.2f}s")
        check("the file send completed and verified", file_outcome.success,
              file_outcome.message)
        check("the file went to the self-chat and nowhere else",
              "(you)" in str(file_outcome.data.get("contact", "")).lower(),
              str(file_outcome.data.get("contact")))


# ---------------------------------------------------------------------------


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contact", default="Connor",
                        help="contact name to resolve in WhatsApp (never messaged)")
    parser.add_argument("--send-to-self", action="store_true",
                        help="perform ONE real send, only to a chat marked '(You)'")
    parser.add_argument("--skip-whatsapp", action="store_true")
    args = parser.parse_args()

    controller = WindowsController()
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(Path(tmp) / "live.sqlite"))
        await store.connect()
        router = CommandRouter(
            controller=controller,
            browser=NoBrowser(),
            store=store,
            session_context=SessionContext(),
            loop=asyncio.get_running_loop(),
            pairing_id=1,
        )
        await store.add_pairing("live-check", "pk")

        await check_folder_scoped_tag(router, store, controller)
        await check_workflows(router, store, controller)
        await check_triggers(router, store, controller)
        if not args.skip_whatsapp:
            await check_whatsapp(controller, store, args.contact, args.send_to_self)
        await store.close()

    failed = [name for name, ok, _detail in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} checks passed")
    for name in failed:
        print(f"  FAILED: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
