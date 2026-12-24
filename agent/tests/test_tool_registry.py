"""Tests for engine/tool_registry.py — the model-output validator that is Phase 4's
core reliability mechanism. Covers valid parsing, the known llama3.2:3b failure modes
(string-instead-of-object args, markdown-fenced JSON, prose around JSON), unknown tools,
and bad/missing arg shapes."""

from __future__ import annotations

import json

from remote_agent.engine import tool_registry


class TestValidCalls:
    def test_simple_tool_no_args(self):
        result = tool_registry.parse_and_validate('{"tool": "browser_read_text", "args": {}}')
        assert result.valid
        assert result.call.tool == "browser_read_text"
        assert result.call.args == {}

    def test_tool_with_required_arg(self):
        result = tool_registry.parse_and_validate('{"tool": "open_app", "args": {"name": "chrome"}}')
        assert result.valid
        assert result.call.args == {"name": "chrome"}

    def test_terminal_tool_done(self):
        result = tool_registry.parse_and_validate(
            '{"tool": "done", "args": {"message": "The newest file is report.pdf."}}'
        )
        assert result.valid
        assert result.call.tool == "done"

    def test_markdown_fenced_json_is_extracted(self):
        raw = '```json\n{"tool": "open_app", "args": {"name": "notepad"}}\n```'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid
        assert result.call.args == {"name": "notepad"}

    def test_prose_around_json_is_extracted(self):
        raw = 'Sure, here you go:\n{"tool": "open_app", "args": {"name": "notepad"}}\nHope that helps!'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid

    def test_think_tags_are_stripped(self):
        raw = '<think>let me consider...</think>{"tool": "browser_read_text", "args": {}}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid

    def test_missing_args_key_defaults_to_empty_dict_when_tool_has_no_required_args(self):
        result = tool_registry.parse_and_validate('{"tool": "browser_read_text"}')
        assert result.valid
        assert result.call.args == {}

    def test_int_coerced_to_float_param(self):
        # No float params exist yet in the registry, but int->float coercion should be
        # robust for when one is added; verified indirectly is out of scope here — this
        # documents the intended behavior via a direct unit check on the validator.
        spec = tool_registry.ToolSpec(
            "fake_tool", "test", (tool_registry.ToolParam("amount", float),)
        )
        args, err = tool_registry._validate_args(spec, {"amount": 3})
        assert err is None
        assert args == {"amount": 3.0}


class TestKnownFailureModes:
    def test_bare_string_instead_of_json_object(self):
        # The exact llama3.2:3b failure mode named in the Phase 4 spec.
        result = tool_registry.parse_and_validate("open_app('Chrome')")
        assert result.valid is False
        assert result.error in ("not_json", "not_json_object")

    def test_args_is_a_string_not_an_object(self):
        raw = '{"tool": "open_app", "args": "name=Chrome"}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid is False
        assert result.error == "args_is_string"

    def test_action_call_syntax_as_args_string(self):
        raw = '{"tool": "open_app", "args": "open_app(\'Chrome\')"}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid is False
        assert result.error == "args_is_string"

    def test_completely_non_json_garbage(self):
        result = tool_registry.parse_and_validate("I will now open Chrome for you.")
        assert result.valid is False
        assert result.error == "not_json"

    def test_empty_string(self):
        result = tool_registry.parse_and_validate("")
        assert result.valid is False


class TestSchemaViolations:
    def test_unknown_tool_name(self):
        result = tool_registry.parse_and_validate('{"tool": "delete_everything", "args": {}}')
        assert result.valid is False
        assert result.error == "unknown_tool"

    def test_missing_required_arg(self):
        result = tool_registry.parse_and_validate('{"tool": "open_app", "args": {}}')
        assert result.valid is False
        assert result.error == "missing_arg:name"

    def test_unknown_extra_arg_rejected(self):
        raw = '{"tool": "open_app", "args": {"name": "chrome", "force": true}}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid is False
        assert result.error.startswith("unknown_args")

    def test_wrong_arg_type(self):
        raw = '{"tool": "open_app", "args": {"name": 42}}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid is False
        assert result.error == "bad_type:name"

    def test_bool_not_accepted_for_string_param(self):
        raw = '{"tool": "open_app", "args": {"name": true}}'
        result = tool_registry.parse_and_validate(raw)
        assert result.valid is False
        assert result.error == "bad_type:name"

    def test_missing_tool_name_key(self):
        result = tool_registry.parse_and_validate('{"args": {"name": "chrome"}}')
        assert result.valid is False
        assert result.error == "missing_tool_name"

    def test_top_level_list_is_bad_shape(self):
        result = tool_registry.parse_and_validate('[{"tool": "open_app", "args": {}}]')
        assert result.valid is False
        assert result.error == "not_json_object"


class TestPromptBlock:
    def test_tools_prompt_block_lists_every_registered_tool(self):
        block = tool_registry.tools_prompt_block()
        for name in tool_registry.TOOLS:
            assert name in block

    def test_terminal_tools_include_the_three_escape_hatches(self):
        assert tool_registry.TERMINAL_TOOLS == {"ask_user", "cannot_do", "done"}


# ---------------------------------------------------------------------------
# FIX 5: the JSON SCHEMA handed to Ollama's structured-output `format`.
#
# `format="json"` only promised valid JSON, which let the model invent argument names
# (`unknown_args:['url']` on browser_search, `unknown_args:['default']` on fs_open,
# both observed on real hardware). These tests pin the properties of the schema that
# make those unemittable, and that the validator remains a real second gate.
# ---------------------------------------------------------------------------


class TestToolCallSchema:
    def test_there_is_one_branch_per_registered_tool(self):
        branches = tool_registry.TOOL_CALL_SCHEMA["oneOf"]
        assert len(branches) == len(tool_registry.TOOLS)
        named = {b["properties"]["tool"]["const"] for b in branches}
        assert named == set(tool_registry.TOOLS)

    def test_every_branch_forbids_extra_arguments(self):
        # This is the property that makes an invented key impossible to emit.
        for branch in tool_registry.TOOL_CALL_SCHEMA["oneOf"]:
            assert branch["properties"]["args"]["additionalProperties"] is False
            assert branch["additionalProperties"] is False

    def test_browser_search_allows_only_query(self):
        # The exact observed failure: the model emitted `url` here.
        branch = next(
            b for b in tool_registry.TOOL_CALL_SCHEMA["oneOf"]
            if b["properties"]["tool"]["const"] == "browser_search"
        )
        assert set(branch["properties"]["args"]["properties"]) == {"query"}
        assert branch["properties"]["args"]["required"] == ["query"]

    def test_fs_open_allows_only_path(self):
        # The other observed failure: the model emitted `default` here.
        branch = next(
            b for b in tool_registry.TOOL_CALL_SCHEMA["oneOf"]
            if b["properties"]["tool"]["const"] == "fs_open"
        )
        assert set(branch["properties"]["args"]["properties"]) == {"path"}

    def test_a_no_arg_tool_has_an_empty_arg_object(self):
        branch = next(
            b for b in tool_registry.TOOL_CALL_SCHEMA["oneOf"]
            if b["properties"]["tool"]["const"] == "browser_read_text"
        )
        assert branch["properties"]["args"]["properties"] == {}
        assert branch["properties"]["args"]["required"] == []

    def test_schema_is_json_serializable(self):
        # It goes over the wire to Ollama; anything unserializable fails at runtime.
        assert json.loads(json.dumps(tool_registry.TOOL_CALL_SCHEMA))

    def test_schema_is_stable_across_calls(self):
        # It must be byte-identical between requests or Ollama's prompt-prefix cache
        # stops hitting (engine/ollama_client.py).
        assert json.dumps(tool_registry.tool_call_schema(), sort_keys=True) == json.dumps(
            tool_registry.TOOL_CALL_SCHEMA, sort_keys=True
        )


class TestPromptNamesExactArguments:
    def test_each_tool_line_states_its_allowed_keys(self):
        block = tool_registry.tools_prompt_block()
        assert '- open_app — args must be exactly {"name": <string>}' in block
        assert '- browser_search — args must be exactly {"query": <string>}' in block
        assert '- fs_open — args must be exactly {"path": <string>}' in block

    def test_no_arg_tools_say_so(self):
        assert "browser_read_text — args must be exactly {} (no arguments)" in (
            tool_registry.tools_prompt_block()
        )


class TestValidatorRemainsTheRealGate:
    """The schema constrains a component the agent does not control. CLAUDE.md's rule
    ("the model only suggests; the agent decides and gates") is not satisfied by
    trusting a promise made by the thing being gated, so these must still be rejected."""

    def test_an_invented_argument_is_still_rejected(self):
        result = tool_registry.parse_and_validate(
            '{"tool": "browser_search", "args": {"url": "https://x.com"}}'
        )
        assert result.valid is False
        assert "unknown_args" in result.error

    def test_the_other_observed_invention_is_still_rejected(self):
        result = tool_registry.parse_and_validate(
            '{"tool": "fs_open", "args": {"path": "downloads", "default": true}}'
        )
        assert result.valid is False
        assert "unknown_args" in result.error
