"""Talks to the local Ollama server. See CLAUDE.md's Phase 4 spec — these numbers come
from real benchmarking on the target hardware (i7-1265U, 32GB, no GPU) and are
non-negotiable, not re-derived here:

  - `think=False` is ALWAYS passed. qwen3:8b with thinking on took 2m18s to answer
    "say hello"; with it off, 2.9s. Never construct a chat call without it.
  - llama3.2:3b ("fast") is ~1.5-2s warm, 100% accurate picking one tool from a visible
    list, but unreliable at multi-step planning and sometimes emits action strings
    ("open_app('Chrome')") instead of JSON objects — see tool_registry.py's validator,
    which is what actually guards against that, not this client.
  - qwen3:8b ("planner") is ~4-5s warm, consistent, and emits correct JSON for
    multi-step plans.
  - Prompt-prefix caching is up to 84x. Every request MUST be structured as
    [stable system prompt + tool list] then [variable context] then [user command], and
    the stable part's wording must never change or be regenerated — see SYSTEM_PROMPT
    below, a module-level constant computed once at import time.
  - Uncached prompt eval is slow (~45 tok/s on the 3B, ~15 tok/s on the 8B) — every
    token of variable context costs real time, so engine/loop.py keeps that block
    ruthlessly short (a handful of recent exchanges/observations, not full transcripts).

  - `format=` carries the real JSON SCHEMA for a tool call, not the string "json".
    `format="json"` only promises the output parses; it let the model invent argument
    names (`browser_search(url=...)`, `fs_open(default=...)` — both observed on real
    hardware). A schema makes those unemittable, and measured HERE it also cut
    generation time (3B: 10.5s -> 2.6s; 8B: 25.3s -> 7.2s on the same prompt), because
    a grammar-constrained sampler has far less to search. See
    engine/tool_registry.py's `tool_call_schema`.

A single `OllamaClient` wraps one persistent `ollama.AsyncClient`, reused across every
call so the connection (and, via Ollama's own `keep_alive`, the loaded model) stays warm
rather than being torn down between commands.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

import ollama

from . import tool_registry

# The sentinel option that lets `choose` decline rather than guess (see its docstring).
_NONE_CHOICE = "NONE OF THESE"

CHOOSE_PROMPT = (
    "You are helping a voice assistant pick which item the user meant. You are given "
    "the user's words and a list of real options. Choose the ONE option that best "
    "matches what they asked for, copied exactly as written. If none of them is a "
    "reasonable match, say so rather than picking the closest one — a wrong choice "
    "does the wrong thing to the user's computer, while declining just asks them."
)

SYSTEM_PROMPT = f"""You are the planning module of a voice-controlled Windows remote-\
control agent. You are given a user's spoken command plus, sometimes, observations from \
tools already run for this same command. Decide the SINGLE NEXT action to take.

Respond with ONLY one JSON object, no prose, no markdown code fences, no explanation, \
and never a bare string or function-call syntax like tool('arg') — always a JSON object \
with a "tool" key and an "args" object:

{{"tool": "<tool_name>", "args": {{...}}}}

Available tools:
{tool_registry.tools_prompt_block()}

Rules:
- If the command is already fully satisfied by the observations so far (including a \
command that needed no tool at all), respond with the "done" tool and put the answer to \
speak back to the user in "message".
- If the command is ambiguous or you need more information before acting, use "ask_user" \
rather than guessing.
- If no available tool can accomplish the command, or it's unsafe/out of scope, use \
"cannot_do" rather than inventing a tool.
- Never invent a tool name not listed above, and never invent an argument name: each \
tool above states its allowed argument keys exactly, and those are the only keys \
permitted in "args".
- If an earlier step in this command is marked FAILED in the observations above, do \
not silently ignore it and do not pretend the command fully succeeded — either try a \
different way to accomplish that part, or when you use "done", say plainly what didn't \
work alongside anything that did (e.g. "I couldn't open the folder, but the newest \
file is report.pdf").
- Output ONLY the JSON object. Nothing before it, nothing after it."""


@dataclass(frozen=True)
class PlanResponse:
    raw_text: str
    elapsed_s: float


class OllamaClient:
    """Reuses one `ollama.AsyncClient` across every call — never construct a new client
    per request. `model_fast`/`model_planner` are configurable (config.toml [ollama])."""

    def __init__(
        self,
        host: str,
        model_fast: str = "llama3.2:3b",
        model_planner: str = "qwen3:8b",
        keep_alive: str = "30m",
    ) -> None:
        self._client = ollama.AsyncClient(host=host)
        self.model_fast = model_fast
        self.model_planner = model_planner
        self._keep_alive = keep_alive

    async def plan_step(
        self, *, model: str, context_block: str, user_command: str
    ) -> PlanResponse:
        """One chat call asking for exactly the next tool call. `context_block` is the
        ONLY thing that varies request-to-request besides the command itself — the
        system prompt (persona + full tool list) is a fixed string reused verbatim every
        time, so its tokens are the cacheable prefix (see module docstring)."""
        user_content = f"{context_block}\n\nCommand: {user_command}" if context_block else f"Command: {user_command}"

        t0 = time.monotonic()
        response = await self._client.chat(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            think=False,  # non-negotiable — see module docstring
            # The real schema, not "json" — see the module docstring and
            # engine/tool_registry.py. tool_registry still validates the result: this
            # constrains a component the agent doesn't control, it doesn't replace the
            # agent's own gate.
            format=tool_registry.TOOL_CALL_SCHEMA,
            keep_alive=self._keep_alive,
        )
        elapsed = time.monotonic() - t0
        return PlanResponse(raw_text=response.message.content or "", elapsed_s=elapsed)

    async def choose(
        self, *, model: str, question: str, options: list[str], allow_none: bool = True
    ) -> str | None:
        """Picks ONE of `options`, or None. Used when a deterministic layer has already
        decided it cannot choose — an ambiguous app name (engine/app_resolver.py) or a
        semantic one ("open my code editor") that no fuzzy score can reach.

        The answer is schema-constrained to an `enum` of the exact options, so the model
        cannot answer with something that isn't on the list, cannot reword an option, and
        cannot return prose. That matters more here than in `plan_step`: the caller maps
        the returned string straight back to a catalog entry, and a near-miss spelling
        would simply fail to resolve.

        `allow_none` adds an explicit "none of these" choice. Offering it is what keeps
        this from being a forced guess — the whole point of escalating is that the right
        answer may not be in the list, and a model with no way to say so will pick the
        least-wrong option every time.
        """
        if not options:
            return None
        choices = [*options, _NONE_CHOICE] if allow_none else list(options)
        schema = {
            "type": "object",
            "properties": {"choice": {"type": "string", "enum": choices}},
            "required": ["choice"],
            "additionalProperties": False,
        }
        numbered = "\n".join(f"- {option}" for option in options)
        content = (
            f"{question}\n\nOptions:\n{numbered}\n\n"
            'Reply with {"choice": "<exactly one option, copied verbatim>"}'
            + (f' or {{"choice": "{_NONE_CHOICE}"}} if none of them fit.' if allow_none else ".")
        )
        response = await self._client.chat(
            model=model,
            messages=[{"role": "system", "content": CHOOSE_PROMPT},
                      {"role": "user", "content": content}],
            think=False,
            format=schema,
            keep_alive=self._keep_alive,
        )
        raw = (response.message.content or "").strip()
        try:
            choice = json.loads(raw).get("choice")
        except (json.JSONDecodeError, AttributeError, ValueError):
            return None
        if not isinstance(choice, str) or choice == _NONE_CHOICE:
            return None
        # Never trust the echo: only a verbatim option is accepted back.
        return choice if choice in options else None
