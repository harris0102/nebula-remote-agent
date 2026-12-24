"""Tests for engine/router.py — the rule-based (not model-based) tier routing. Covers
each rule named in its docstring: conjunctions, bare "and", and referential pronouns
needing prior session context."""

from __future__ import annotations

from remote_agent.engine.router import Tier, route
from remote_agent.engine.session import SessionContext


class TestSimpleRoutesFast:
    def test_single_imperative_verb(self):
        assert route("open chrome", SessionContext()) == Tier.FAST

    def test_single_step_search(self):
        assert route("search for weather", SessionContext()) == Tier.FAST

    def test_empty_text(self):
        assert route("", SessionContext()) == Tier.FAST

    def test_reference_word_with_no_prior_context_stays_fast(self):
        # "it"/"that" only forces PLANNER when there's something in session context to
        # resolve them against — with none, there's nothing extra to reason about.
        assert route("open that", SessionContext()) == Tier.FAST


class TestConjunctionRoutesPlanner:
    def test_and_then(self):
        assert route("open chrome and then search for cats", SessionContext()) == Tier.PLANNER

    def test_then(self):
        assert route("open chrome then search for cats", SessionContext()) == Tier.PLANNER

    def test_after_that(self):
        assert route("open downloads, after that read the newest file", SessionContext()) == Tier.PLANNER


class TestBareAndRoutesPlanner:
    def test_two_clauses_joined_by_and(self):
        assert route("open chrome and search for cats", SessionContext()) == Tier.PLANNER

    def test_and_inside_a_single_argument_still_routes_planner(self):
        # A known, documented over-approximation (see router.py docstring): "and" is
        # treated as a structural signal, not disambiguated from an argument's own
        # content. Erring toward the more capable model on ambiguity is the safe side.
        assert route("search for salt and pepper", SessionContext()) == Tier.PLANNER


class TestReferenceWithContextRoutesPlanner:
    def test_pronoun_with_prior_exchange(self):
        ctx = SessionContext()
        ctx.record("open chrome", "open_app", True)
        assert route("close it", ctx) == Tier.PLANNER

    def test_the_second_one_with_prior_exchange(self):
        ctx = SessionContext()
        ctx.record("list downloads", "fs_list", True)
        assert route("open the second one", ctx) == Tier.PLANNER

    def test_again_with_prior_exchange(self):
        ctx = SessionContext()
        ctx.record("scroll down", "scroll_down", True)
        assert route("do that again", ctx) == Tier.PLANNER
