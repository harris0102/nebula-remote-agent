"""The tool schema registry + model-output validator — Phase 4's core reliability
mechanism (CLAUDE.md's Phase 4 spec: "this is the core reliability mechanism").

Every tool Ollama can call is declared here once: name, description, and a typed arg
schema. `tools_prompt_block()` renders that registry into the STABLE part of the system
prompt (see ollama_client.py) so it never changes wording between calls — required for
prompt-prefix caching to actually hit.

`parse_and_validate()` is the gate between "the model said something" and "the agent
executes something": it never trusts model output. It handles, explicitly:
  - non-JSON output (prose, markdown-fenced JSON, garbage)
  - the observed llama3.2:3b failure mode of emitting an action STRING instead of a
    JSON object (e.g. "open_app('Chrome')") — rejected by name (`args_is_string` /
    `not_json_object`), never silently coerced/parsed-as-code (no eval, ever)
  - unknown tool names
  - missing required args / unknown extra args / wrong arg types

`tool_call_schema()` renders the SAME registry into a real JSON Schema, handed to Ollama
as its structured-output `format`. This closes a gap `format="json"` never could:
`format="json"` only guarantees the output PARSES as JSON, so the model was free to
invent argument names inside it, and did — real-device logs show `unknown_args:['url']`
on `browser_search` and `unknown_args:['default']` on `fs_open`. Those were caught by the
validator below and turned into a wasted round-trip plus an escalation. With a per-tool
schema (`oneOf` over the tools, each with `additionalProperties: false` and its own
required args), an invented key is not something the sampler can emit at all — the
grammar has no path to it. Measured on this machine, constraining the schema also made
generation FASTER, not slower: llama3.2:3b went 10.5s -> 2.6s and qwen3:8b 25.3s -> 7.2s
on the same prompt, because the grammar collapses the search space.

`parse_and_validate` stays exactly as it was and is still called on every response. The
schema is an upstream guarantee from a component the agent does not control; the
validator is the agent's own check, and CLAUDE.md's security rule ("the Ollama model only
*suggests*; the agent decides and gates") is not satisfied by trusting a guarantee made
by the very thing being gated. Belt and braces, deliberately.

Three pseudo-tools are terminal (they end the engine loop rather than dispatching to a
real tool module) and are declared in this same registry so the model sees them as
first-class options, never something to fall back to only when everything else fails:
`ask_user`, `cannot_do`, `done` (see engine/loop.py).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Schema declaration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolParam:
    name: str
    type: type  # one of str, int, float, bool
    required: bool = True
    description: str = ""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: tuple[ToolParam, ...] = ()
    terminal: bool = False  # ends the loop instead of dispatching to a tool module


TOOLS: dict[str, ToolSpec] = {
    "open_app": ToolSpec(
        "open_app",
        "Launch or focus a desktop APPLICATION by its common name (e.g. 'chrome', "
        "'notepad', 'file explorer', 'settings', 'task manager'). NOT for folders — "
        "'downloads', 'documents', 'desktop', 'pictures', 'music', 'videos' and similar "
        "user folders are not applications; use fs_open/fs_list/fs_read for those.",
        (ToolParam("name", str),),
    ),
    "browser_open": ToolSpec(
        "browser_open",
        "Open a URL in the browser (starts the browser if it isn't running yet).",
        (ToolParam("url", str),),
    ),
    "browser_navigate": ToolSpec(
        "browser_navigate",
        "Navigate the already-open browser tab to a URL.",
        (ToolParam("url", str),),
    ),
    "browser_search": ToolSpec(
        "browser_search",
        "Search the web for a query in the browser.",
        (ToolParam("query", str),),
    ),
    "browser_click": ToolSpec(
        "browser_click",
        "Click a visible element on the current page identified by its text/label.",
        (ToolParam("description", str),),
    ),
    "browser_read_text": ToolSpec(
        "browser_read_text",
        "Read the visible text content of the current browser page (use this to OBSERVE "
        "page content before deciding the next step).",
        (),
    ),
    "fs_list": ToolSpec(
        "fs_list",
        "List files/FOLDERS in a directory, newest first, with modification times "
        "(use this to OBSERVE what's on disk, e.g. to find 'the newest file'). `path` "
        "accepts a real filesystem path OR one of the common folder names: downloads, "
        "documents, desktop, pictures, music, videos — no need to guess a real path "
        "for those, they're resolved for you.",
        (ToolParam("path", str),),
    ),
    "fs_read": ToolSpec(
        "fs_read",
        "Read the text content of a file. `path` accepts a real filesystem path OR "
        "one of: downloads, documents, desktop, pictures, music, videos.",
        (ToolParam("path", str),),
    ),
    "fs_open": ToolSpec(
        "fs_open",
        "Open a specific file or FOLDER path in its default application/Explorer — "
        "this is how to fulfil 'open my downloads folder' etc. `path` accepts a real "
        "filesystem path OR one of: downloads, documents, desktop, pictures, music, "
        "videos (resolved to the real path for you — never guess one).",
        (ToolParam("path", str),),
    ),
    "screen_read": ToolSpec(
        "screen_read",
        "Look at what is currently on the user's screen — the focused window's title and "
        "its labelled controls (buttons, links, text fields, menu items). Use this to "
        "OBSERVE the screen before deciding what to click, or to answer a question about "
        "what is displayed.",
        (),
    ),
    "screen_click": ToolSpec(
        "screen_click",
        "Click a control on the user's screen by its visible label (e.g. 'Settings', "
        "'Sign in'). Only use a label that appears in the screen observation — if the "
        "control you want isn't listed, use screen_read first or ask_user.",
        (ToolParam("description", str),),
    ),
    "ask_user": ToolSpec(
        "ask_user",
        "Use this when the command is ambiguous or you need more information before "
        "acting — asks the user a clarifying question instead of guessing.",
        (ToolParam("question", str),),
        terminal=True,
    ),
    "cannot_do": ToolSpec(
        "cannot_do",
        "Use this when no available tool can accomplish the command, or it's unsafe/out "
        "of scope — refuses cleanly instead of inventing a tool or hallucinating success.",
        (ToolParam("reason", str),),
        terminal=True,
    ),
    "done": ToolSpec(
        "done",
        "Use this once the command has been fully satisfied by the observations so far "
        "(including a command that needed no tool at all) — 'message' is what gets "
        "spoken back to the user.",
        (ToolParam("message", str),),
        terminal=True,
    ),
}

TERMINAL_TOOLS = frozenset(name for name, spec in TOOLS.items() if spec.terminal)

_TYPE_NAMES = {str: "string", int: "integer", float: "number", bool: "boolean"}


def tools_prompt_block() -> str:
    """Renders the registry into a stable text block for the system prompt. Computed
    once at import time (see ollama_client.SYSTEM_PROMPT) — never regenerated per-call,
    so its tokens stay a cacheable prefix.

    Each tool's line states its allowed argument keys EXACTLY, as a literal JSON object
    shape rather than a prose description. The schema (`tool_call_schema`) already makes
    a wrong key unemittable, but a model that has been SHOWN the right key spends its
    first attempt on the right answer instead of being steered onto it — the observed
    `browser_search(url=...)` and `fs_open(default=...)` inventions were both cases where
    the prompt named the tool but never named its arguments.
    """
    lines = []
    for spec in TOOLS.values():
        if spec.params:
            shape = ", ".join(
                '"' + p.name + '": <' + _TYPE_NAMES[p.type] + ">"
                + ("" if p.required else " (optional)")
                for p in spec.params
            )
            arg_desc = "{" + shape + "}"
        else:
            arg_desc = "{} (no arguments)"
        lines.append("- " + spec.name + " — args must be exactly " + arg_desc
                     + ". " + spec.description)
    return "\n".join(lines)


_JSON_SCHEMA_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


def tool_schema(spec: ToolSpec) -> dict[str, Any]:
    """JSON Schema for ONE tool call. `additionalProperties: false` on `args` is the
    whole point — it is what makes an invented argument name unrepresentable."""
    properties = {
        param.name: {
            "type": _JSON_SCHEMA_TYPES[param.type],
            **({"description": param.description} if param.description else {}),
        }
        for param in spec.params
    }
    return {
        "type": "object",
        "properties": {
            "tool": {"const": spec.name},
            "args": {
                "type": "object",
                "properties": properties,
                "required": [p.name for p in spec.params if p.required],
                "additionalProperties": False,
            },
        },
        "required": ["tool", "args"],
        "additionalProperties": False,
    }


def tool_call_schema() -> dict[str, Any]:
    """JSON Schema for "one valid tool call", as a `oneOf` over every registered tool.

    A single flat schema with `tool: {"enum": [...]}` and a free-form `args` object would
    constrain the tool NAME but not its arguments — precisely the half that was going
    wrong. Branching per tool ties each name to its own arg shape, so the only thing the
    model can emit for `browser_search` is `{"query": <string>}`.
    """
    return {"oneOf": [tool_schema(spec) for spec in TOOLS.values()]}


# Computed once at import time. Like the prompt block, this must be byte-identical
# between calls for Ollama's prompt-prefix cache to keep hitting.
TOOL_CALL_SCHEMA = tool_call_schema()


# ---------------------------------------------------------------------------
# Model output -> validated tool call(s)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    call: ToolCall | None = None
    error: str | None = None  # "not_json" | "bad_shape" | "unknown_tool" |
    # "args_is_string" | "bad_args" | error detail string


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
_FIRST_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _strip_think_tags(text: str) -> str:
    # Belt-and-braces: even with think=False some models occasionally still wrap a
    # residual <think>...</think> block. Strip it before attempting JSON parsing.
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def _extract_json_object(raw_text: str) -> Any | None:
    text = _strip_think_tags(raw_text)
    text = _FENCE_RE.sub("", text).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    # Some models add preamble/trailing prose around the JSON object; grab the first
    # brace-delimited substring and try again rather than giving up immediately.
    m = _FIRST_OBJECT_RE.search(text)
    if m is None:
        return None
    try:
        return json.loads(m.group(0))
    except (json.JSONDecodeError, ValueError):
        return None


def _validate_args(spec: ToolSpec, raw_args: Any) -> tuple[dict[str, Any] | None, str | None]:
    # This is the exact failure mode named in the Phase 4 spec: a model emitting
    # something like "open_app('Chrome')" as the *value* of "args" instead of an
    # object. Reject by name — never attempt to parse/eval it as a call.
    if isinstance(raw_args, str):
        return None, "args_is_string"
    if raw_args is None:
        raw_args = {}
    if not isinstance(raw_args, dict):
        return None, "bad_args"

    known = {p.name: p for p in spec.params}
    unknown_keys = set(raw_args) - set(known)
    if unknown_keys:
        return None, f"unknown_args:{sorted(unknown_keys)}"

    result: dict[str, Any] = {}
    for param in spec.params:
        if param.name not in raw_args:
            if param.required:
                return None, f"missing_arg:{param.name}"
            continue
        value = raw_args[param.name]
        # bool is a subclass of int in Python — check it first so a stray bool value
        # isn't silently accepted for an int/float param.
        if param.type is bool:
            if not isinstance(value, bool):
                return None, f"bad_type:{param.name}"
        elif param.type in (int, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None, f"bad_type:{param.name}"
            value = param.type(value)
        elif not isinstance(value, param.type):
            return None, f"bad_type:{param.name}"
        result[param.name] = value
    return result, None


def parse_and_validate(raw_text: str) -> ValidationResult:
    """Validates ONE step's worth of model output (engine/loop.py asks for exactly one
    next action per call — see its module docstring). Never raises; never executes
    anything — this is pure parsing + schema checking."""
    obj = _extract_json_object(raw_text)
    if obj is None:
        return ValidationResult(valid=False, error="not_json")
    if not isinstance(obj, dict):
        return ValidationResult(valid=False, error="not_json_object")

    tool_name = obj.get("tool")
    if not isinstance(tool_name, str):
        return ValidationResult(valid=False, error="missing_tool_name")

    spec = TOOLS.get(tool_name)
    if spec is None:
        return ValidationResult(valid=False, error="unknown_tool")

    args, err = _validate_args(spec, obj.get("args"))
    if err is not None:
        return ValidationResult(valid=False, error=err)

    assert args is not None
    return ValidationResult(valid=True, call=ToolCall(tool=tool_name, args=args))
