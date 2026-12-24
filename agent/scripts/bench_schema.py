"""Live check of FIX 5: schema-constrained tool-call output from the real Ollama server.

Real-device logs showed the model inventing argument names inside otherwise-valid JSON —
`unknown_args:['url']` on `browser_search`, `unknown_args:['default']` on `fs_open` —
because `format="json"` only ever promised that the output would PARSE. This runs the
commands most likely to provoke that, on both model tiers, and reports:

  * how many responses failed `tool_registry.parse_and_validate` at all,
  * how many failed specifically with an invented argument name,
  * and the latency, since constraining the grammar was expected to make generation
    faster rather than slower.

Run from agent/: `.venv/Scripts/python.exe scripts/bench_schema.py`
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from remote_agent.engine import tool_registry
from remote_agent.engine.ollama_client import OllamaClient

HOST = "http://127.0.0.1:11434"
MODELS = ("llama3.2:3b", "qwen3:8b")

# Weighted toward the tools that actually went wrong: browser_search (the model wanted
# to pass a `url`) and fs_open (it wanted a `default`).
COMMANDS = [
    "search the web for burp suite",
    "search for the weather in London",
    "look up how to reverse a list in python",
    "open my downloads folder",
    "open the newest file in downloads",
    "open notepad",
    "open the report.pdf on my desktop",
    "go to youtube.com",
    "read what's on the page",
    "what time is it",
]


async def run_model(client: OllamaClient, model: str) -> dict:
    rows = []
    for command in COMMANDS:
        t0 = time.monotonic()
        response = await client.plan_step(model=model, context_block="", user_command=command)
        elapsed = time.monotonic() - t0
        validation = tool_registry.parse_and_validate(response.raw_text)
        rows.append(
            {
                "command": command,
                "raw": response.raw_text.strip(),
                "valid": validation.valid,
                "error": validation.error,
                "tool": validation.call.tool if validation.call else None,
                "elapsed": elapsed,
            }
        )
        status = "ok " if validation.valid else "BAD"
        detail = validation.call.tool if validation.call else validation.error
        print(f"  {status} {elapsed:5.2f}s  {command[:42]:<44} -> {detail}", flush=True)
    return {
        "model": model,
        "rows": rows,
        "invalid": sum(1 for r in rows if not r["valid"]),
        "unknown_args": sum(1 for r in rows if r["error"] and "unknown_args" in r["error"]),
        "mean_s": statistics.mean(r["elapsed"] for r in rows),
    }


async def main() -> int:
    client = OllamaClient(host=HOST)
    results = []
    for model in MODELS:
        print(f"\n=== {model} (schema-constrained format) ===", flush=True)
        results.append(await run_model(client, model))

    print("\n================ SUMMARY ================")
    print(f"{'model':<14}{'invalid':>9}{'unknown_args':>14}{'mean':>8}")
    for res in results:
        print(
            f"{res['model']:<14}{res['invalid']:>4}/{len(res['rows']):<4}"
            f"{res['unknown_args']:>9}/{len(res['rows']):<4}{res['mean_s']:7.2f}s"
        )
    total_unknown = sum(r["unknown_args"] for r in results)
    print(
        f"\ninvented argument names across {len(MODELS) * len(COMMANDS)} calls: {total_unknown}"
    )
    return 1 if total_unknown else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
