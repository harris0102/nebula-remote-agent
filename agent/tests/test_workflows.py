"""Tests for named workflows (engine/workflows.py + the router's workflow handler).

Two properties get the most attention, because they are the two ways a saved sequence
could quietly become dangerous or dishonest:

  * **A saved step is not a pre-authorized action.** A workflow stores utterances and
    re-runs them through the ordinary router, so a step that sends a file still hits the
    confirmation gate. `TestSensitiveStepsStillConfirm` asserts that directly, including
    the case where the user declines mid-workflow.
  * **A partial run never reads as a complete one.** `TestMidWorkflowFailure` asserts the
    report names the failing step, what did complete, and what was never attempted.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine import workflows as workflows_module
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.session import SessionContext
from remote_agent.engine.workflows import StepResult, Workflows
from remote_agent.platform.base import AppEntry

CATALOG = (
    AppEntry("Google Chrome", "aumid:chrome", "apps_folder", exec_target="C:/chrome.exe"),
    AppEntry("Spotify", "C:/spotify.exe", "app_paths"),
    AppEntry("Notepad", "C:/notepad.exe", "app_paths"),
)


class FakeBrowser:
    async def search(self, args):
        from remote_agent.tools.base import ToolResult

        return ToolResult(True, "Searched.")

    async def open_result(self, args):
        from remote_agent.tools.base import ToolResult

        return ToolResult(True, "Opened.")


@pytest.fixture
def workflows(store):
    return Workflows(store)


@pytest.fixture
def router(controller, store):
    controller.apps = CATALOG
    return CommandRouter(
        controller=controller,
        browser=FakeBrowser(),
        store=store,
        session_context=SessionContext(),
        loop=asyncio.get_event_loop(),
        pairing_id=1,
    )


class ScriptedRunner:
    """A workflow runner with a per-command verdict, so a test can fail exactly one
    step without needing the machine to actually fail."""

    def __init__(self, failures: dict[str, str] | None = None) -> None:
        self.failures = failures or {}
        self.ran: list[str] = []

    async def __call__(self, command: str) -> StepResult:
        self.ran.append(command)
        if command in self.failures:
            return StepResult(False, self.failures[command])
        return StepResult(True, f"Did {command}.")


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


class TestStorage:
    async def test_create_then_get(self, workflows, store):
        ok, message = await workflows.create("morning setup", ["open chrome", "open spotify"])
        assert ok
        assert "2 steps" in message
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome", "open spotify"]

    async def test_lookup_is_case_and_punctuation_insensitive(self, workflows, store):
        await workflows.create("Morning Setup", ["open chrome"])
        assert await store.get_workflow("morning setup.") is not None

    async def test_the_users_own_wording_is_kept(self, workflows, store):
        await workflows.create("Morning Setup", ["open chrome"])
        row = await store.get_workflow("morning setup")
        assert row["display_name"] == "Morning Setup"

    async def test_redefining_replaces_the_steps_wholesale(self, workflows, store):
        await workflows.create("morning setup", ["a", "b", "c"])
        await workflows.create("morning setup", ["x"])
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["x"], "orphaned steps survived a redefinition"

    async def test_creating_with_no_steps_is_refused_with_a_usable_hint(self, workflows):
        ok, message = await workflows.create("morning setup", [])
        assert not ok
        assert "morning setup" in message

    async def test_delete_reports_whether_there_was_anything_to_delete(self, workflows):
        await workflows.create("morning setup", ["open chrome"])
        assert (await workflows.delete("morning setup"))[0] is True
        assert (await workflows.delete("morning setup"))[0] is False

    async def test_delete_removes_the_steps_too(self, workflows, store):
        await workflows.create("morning setup", ["open chrome"])
        await workflows.delete("morning setup")
        await workflows.create("morning setup", ["open spotify"])
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open spotify"]

    async def test_list_message_names_them_with_step_counts(self, workflows):
        await workflows.create("morning setup", ["open chrome", "open spotify"])
        await workflows.create("shutdown", ["close everything"])
        message = await workflows.list_message()
        assert "morning setup (2 steps)" in message
        assert "shutdown (1 step)" in message

    async def test_list_message_when_there_are_none(self, workflows):
        assert "haven't saved any" in await workflows.list_message()


class TestResolution:
    async def test_an_exact_name_resolves(self, workflows):
        await workflows.create("morning setup", ["open chrome"])
        workflow, question = await workflows.resolve("morning setup")
        assert question is None
        assert workflow["display_name"] == "morning setup"

    async def test_a_near_name_resolves_under_the_confidence_rule(self, workflows):
        await workflows.create("morning setup", ["open chrome"])
        workflow, _question = await workflows.resolve("morning set up")
        assert workflow is not None

    async def test_nothing_close_is_reported_as_no_workflow_at_all(self, workflows):
        await workflows.create("morning setup", ["open chrome"])
        workflow, question = await workflows.resolve("notepad")
        # (None, None) is distinct from (None, question) — it is what lets the router
        # re-classify the utterance as something else entirely.
        assert workflow is None and question is None


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


class TestRunning:
    async def test_every_step_runs_in_order(self, workflows, store):
        await workflows.create("morning setup", ["open chrome", "open spotify", "volume 30"])
        runner = ScriptedRunner()
        report = await workflows.run(await workflows.get("morning setup"), runner)

        assert runner.ran == ["open chrome", "open spotify", "volume 30"]
        assert report.success
        assert "all 3 steps" in report.message()

    async def test_running_updates_used_at(self, workflows, store):
        await workflows.create("morning setup", ["open chrome"])
        await workflows.run(await workflows.get("morning setup"), ScriptedRunner())
        row = await store.get_workflow("morning setup")
        assert row["used_at"] is not None


class TestMidWorkflowFailure:
    """The honest-reporting requirement, in detail."""

    @pytest.fixture
    async def report(self, workflows):
        await workflows.create(
            "morning setup",
            ["open chrome", "open spotify", "open my email", "volume 30"],
        )
        runner = ScriptedRunner({"open spotify": "Spotify isn't installed."})
        return await workflows.run(await workflows.get("morning setup"), runner), runner

    async def test_it_stops_rather_than_continuing_past_the_failure(self, report):
        _report, runner = report
        assert runner.ran == ["open chrome", "open spotify"]

    async def test_the_run_is_not_reported_as_success(self, report):
        run_report, _runner = report
        assert not run_report.success

    async def test_the_message_names_the_failing_step_and_why(self, report):
        run_report, _runner = report
        message = run_report.message()
        assert "step 2 of 4" in message
        assert "open spotify" in message
        assert "Spotify isn't installed." in message

    async def test_the_message_says_what_did_complete(self, report):
        run_report, _runner = report
        message = run_report.message()
        assert "open chrome" in message
        assert "1 step did run" in message

    async def test_the_message_says_what_was_never_attempted(self, report):
        run_report, _runner = report
        assert "remaining 2 steps" in run_report.message()

    async def test_a_failure_on_the_first_step_says_nothing_ran(self, workflows):
        await workflows.create("morning setup", ["open chrome", "open spotify"])
        runner = ScriptedRunner({"open chrome": "Chrome isn't installed."})
        run_report = await workflows.run(await workflows.get("morning setup"), runner)
        assert "Nothing ran before that." in run_report.message()

    async def test_a_failed_run_does_not_update_used_at(self, workflows, store):
        await workflows.create("morning setup", ["open chrome"])
        runner = ScriptedRunner({"open chrome": "nope"})
        await workflows.run(await workflows.get("morning setup"), runner)
        row = await store.get_workflow("morning setup")
        assert row["used_at"] is None


# ---------------------------------------------------------------------------
# From the action log
# ---------------------------------------------------------------------------


class TestCreateFromRecent:
    async def test_recent_successful_commands_become_steps_in_order(self, workflows, store):
        pairing_id = await store.add_pairing("phone", "pk")
        for transcript in ("open chrome", "open spotify", "volume 30"):
            await store.log_action(pairing_id, "tok", action="open_app",
                                   outcome="success", transcript=transcript)

        ok, _message = await workflows.create_from_recent("morning setup", pairing_id)
        assert ok
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome", "open spotify", "volume 30"]

    async def test_failed_commands_are_not_recorded(self, workflows, store):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "tok", action="open_app", outcome="success",
                               transcript="open chrome")
        await store.log_action(pairing_id, "tok", action="open_app", outcome="failure",
                               transcript="open spofity")
        await store.log_action(pairing_id, "tok", action="open_app", outcome="success",
                               transcript="open spotify")

        await workflows.create_from_recent("morning setup", pairing_id)
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome", "open spotify"]

    async def test_agent_management_commands_are_not_replayable(self, workflows, store):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "tok", action="open_app", outcome="success",
                               transcript="open chrome")
        await store.log_action(pairing_id, "tok", action="tag_list", outcome="success",
                               transcript="list my tags")
        await store.log_action(pairing_id, "tok", action="workflow_list", outcome="success",
                               transcript="list my workflows")

        await workflows.create_from_recent("morning setup", pairing_id)
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome"]

    async def test_a_repeated_command_collapses(self, workflows, store):
        pairing_id = await store.add_pairing("phone", "pk")
        for transcript in ("open chrome", "open chrome", "open spotify"):
            await store.log_action(pairing_id, "tok", action="open_app",
                                   outcome="success", transcript=transcript)
        await workflows.create_from_recent("morning setup", pairing_id)
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome", "open spotify"]

    async def test_nothing_to_save_says_so(self, workflows, store):
        pairing_id = await store.add_pairing("phone", "pk")
        ok, message = await workflows.create_from_recent("morning setup", pairing_id)
        assert not ok
        assert "run the commands first" in message


# ---------------------------------------------------------------------------
# Through the router, by voice
# ---------------------------------------------------------------------------


class TestByVoice:
    async def test_create_list_run_delete(self, router, controller, store):
        created = await router.try_handle(
            "create a workflow called morning setup that does open chrome and open spotify"
        )
        assert created.success, created.message

        listed = await router.try_handle("list my workflows")
        assert "morning setup" in listed.message

        ran = await router.try_handle("do my morning setup")
        assert ran.success, ran.message
        assert controller.launched_apps == ["aumid:chrome", "C:/spotify.exe"]

        deleted = await router.try_handle("delete the workflow called morning setup")
        assert deleted.success
        assert "haven't saved any" in (await router.try_handle("list my workflows")).message

    async def test_remember_this_as_builds_from_the_action_log(self, router, store):
        pairing_id = 1
        await store.add_pairing("phone", "pk")
        for transcript in ("open chrome", "open spotify"):
            await store.log_action(pairing_id, "tok", action="open_app",
                                   outcome="success", transcript=transcript)

        handled = await router.try_handle("remember this as my morning setup")
        assert handled.success, handled.message
        row = await store.get_workflow("morning setup")
        assert row["steps"] == ["open chrome", "open spotify"]

    async def test_running_a_workflow_that_does_not_exist_falls_through_to_the_app(
        self, router, controller
    ):
        # "run notepad" is not a workflow, and must still open Notepad.
        handled = await router.try_handle("run notepad")
        assert handled.success, handled.message
        assert controller.launched_apps == ["C:/notepad.exe"]

    async def test_an_explicitly_named_missing_workflow_says_so(self, router):
        handled = await router.try_handle("run the workflow called evening wind down")
        assert not handled.success
        assert "evening wind down" in handled.message

    async def test_a_failing_step_is_reported_through_the_router(
        self, router, controller, store
    ):
        await router.try_handle(
            "create a workflow called morning setup that does open chrome, "
            "open blorptron and open spotify"
        )
        handled = await router.try_handle("do my morning setup")

        assert not handled.success
        assert "step 2 of 3" in handled.message
        assert handled.data["completed"] == ["open chrome"]
        assert handled.data["failed_step"] == "open blorptron"
        assert handled.data["skipped"] == ["open spotify"]
        # And the third step really was not run.
        assert controller.launched_apps == ["aumid:chrome"]

    async def test_a_workflow_that_runs_itself_is_refused(self, router, store):
        await store.set_workflow("morning setup", ["do my morning setup"])
        handled = await router.try_handle("do my morning setup")
        assert not handled.success
        assert "tries to run itself" in handled.message

    async def test_a_step_no_layer_claims_fails_by_name(self, router, store):
        await store.set_workflow("odd", ["florble the wibbit"])
        handled = await router.try_handle("run the workflow called odd")
        assert not handled.success
        assert "florble the wibbit" in handled.message


class TestSensitiveStepsStillConfirm:
    """Saving a sequence does not grant blanket permission."""

    @pytest.fixture
    def send_router(self, controller, store, tmp_path):
        from test_messaging import Approvals, FakeMessagingApp

        folder = tmp_path / "Downloads"
        folder.mkdir()
        (folder / "Software Engineering Assignment 2.pdf").write_text("x", encoding="utf-8")
        controller.known_folders = {"downloads": str(folder), "download": str(folder)}
        controller.apps = CATALOG

        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)

        import remote_agent.engine.commands as commands_module

        original = commands_module.MessagingFlow

        def patched(**kwargs):
            kwargs["app_builder"] = lambda key, ctrl: app
            return original(**kwargs)

        commands_module.MessagingFlow = patched
        router = CommandRouter(
            controller=controller,
            browser=FakeBrowser(),
            store=store,
            session_context=SessionContext(),
            loop=asyncio.get_event_loop(),
            confirm=approvals,
            pairing_id=1,
        )
        yield router, app, approvals
        commands_module.MessagingFlow = original

    async def test_a_send_inside_a_workflow_still_asks(self, send_router, store):
        router, app, approvals = send_router
        await store.set_workflow(
            "send homework",
            ["open chrome", "send the assignment 2 pdf in downloads to Connor Allan"],
        )

        handled = await router.try_handle("run the workflow called send homework")

        assert approvals.calls, "a workflow step sent without asking"
        assert handled.success
        assert app.sent_files

    async def test_declining_inside_a_workflow_stops_it_and_says_so(
        self, send_router, store
    ):
        router, app, approvals = send_router
        approvals.approve = False
        await store.set_workflow(
            "send homework",
            [
                "open chrome",
                "send the assignment 2 pdf in downloads to Connor Allan",
                "open spotify",
            ],
        )

        handled = await router.try_handle("run the workflow called send homework")

        assert not app.anything_sent
        assert not handled.success
        assert "step 2 of 3" in handled.message
        assert handled.data["skipped"] == ["open spotify"]


class TestStepSplitting:
    @pytest.mark.parametrize(
        "spoken,expected",
        [
            ("open chrome, open spotify and open my email",
             ["open chrome", "open spotify", "open my email"]),
            ("open chrome then open spotify", ["open chrome", "open spotify"]),
            ("open chrome and then open spotify", ["open chrome", "open spotify"]),
            ("open chrome", ["open chrome"]),
        ],
    )
    def test_split_steps(self, spoken, expected):
        from remote_agent.engine.intent import split_steps

        assert split_steps(spoken) == expected


class TestRunReportShape:
    def test_an_empty_workflow_says_so(self):
        report = workflows_module.RunReport("empty", (), ())
        assert "no steps" in report.message()
