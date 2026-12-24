"""Measures what screen understanding actually costs on this machine.

Three numbers, because three different claims need evidence:

  1. **Enumeration** — how long `get_screen_elements()` takes against the real
     foreground window. This is the price of not being blind, paid on every command that
     touches the screen, and it has to be small next to a 2-5s model call.
  2. **Token cost of the filtered context** — how many tokens the filtered screen adds
     to a prompt, and therefore how many seconds of prompt eval it buys at this
     hardware's measured ~45 tok/s (3B) / ~15 tok/s (8B). The unfiltered figure is
     printed alongside it, because the whole design rests on the gap between them.
  3. **End-to-end "click the settings button"** — semantic path versus the coordinate
     path it replaces, so the added latency is stated rather than assumed.

Run it with a real window focused (a browser or Settings works well):

    .venv/Scripts/python.exe scripts/bench_screen.py
    .venv/Scripts/python.exe scripts/bench_screen.py --command "click the settings button"
    .venv/Scripts/python.exe scripts/bench_screen.py --click   # actually performs the click

Without `--click` nothing on the machine is touched: the click is resolved and timed up
to the point of acting, then not acted on. That is deliberate — a benchmark you can't run
casually because it clicks things is a benchmark nobody runs.
"""

from __future__ import annotations

import argparse
import io
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# Windows consoles default to cp1252 and real UI labels contain emoji.
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from remote_agent.engine import element_resolver, screen_context
from remote_agent.platform.windows import WindowsController

# Measured on this hardware and recorded in engine/ollama_client.py. Used here to turn a
# token count into the number that actually matters to a user: seconds of silence.
TOK_PER_S = {"llama3.2:3b": 45.0, "qwen3:8b": 15.0}


def timed(fn, repeats: int):
    """Returns (result, [durations]). The first call is reported separately by callers
    where it includes one-off setup — per-thread COM init and the UIA client cost ~0.5s
    once and nothing afterwards, and averaging that in would misreport steady state."""
    durations = []
    result = None
    for _ in range(repeats):
        start = time.perf_counter()
        result = fn()
        durations.append(time.perf_counter() - start)
    return result, durations


def summarize(name: str, durations: list[float]) -> None:
    print(
        f"  {name:<34} first {durations[0] * 1000:7.1f}ms   "
        f"warm median {statistics.median(durations[1:] or durations) * 1000:7.1f}ms   "
        f"warm max {max(durations[1:] or durations) * 1000:7.1f}ms"
    )


def token_line(label: str, text: str) -> None:
    tokens = screen_context.estimate_tokens(text)
    costs = "   ".join(
        f"{model.split(':')[0]} {tokens / rate:5.2f}s" for model, rate in TOK_PER_S.items()
    )
    print(f"  {label:<34} {tokens:5d} tokens ({len(text):5d} chars)  ->  prompt eval: {costs}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--command", default="click the settings button")
    parser.add_argument(
        "--app",
        help=(
            "launch this app first and wait for it to come to the front, so the "
            "benchmark measures a REAL application window rather than whatever terminal "
            "happens to be focused (which is a handful of elements and proves nothing)"
        ),
    )
    parser.add_argument("--settle", type=float, default=2.5,
                        help="seconds to let the launched app finish painting")
    parser.add_argument(
        "--expect-title",
        help=(
            "wait until the foreground window title contains this. Needed because an "
            "app that opens BEHIND the current window leaves the benchmark measuring "
            "the wrong thing while looking like it worked"
        ),
    )
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument(
        "--click", action="store_true",
        help="actually perform the resolved click (off by default — see the docstring)",
    )
    args = parser.parse_args()

    controller = WindowsController()
    screen = controller.screen_info()

    if args.app:
        before = controller.foreground_window_title()
        launched = controller.launch_app(args.app)
        print(f"launching {args.app!r}: {'ok' if launched else 'FAILED'}")
        # Poll for the foreground window to actually change rather than sleeping a fixed
        # amount and hoping: an app that is already running comes to the front in
        # milliseconds, a cold start can take seconds, and measuring the wrong window is
        # worse than waiting.
        wanted = (args.expect_title or "").lower()
        deadline = time.monotonic() + args.settle * 4
        while time.monotonic() < deadline:
            title = controller.foreground_window_title()
            if wanted:
                if wanted in title.lower():
                    break
            elif title not in ("", before):
                break
            time.sleep(0.1)
        time.sleep(args.settle)
        final = controller.foreground_window_title()
        if wanted and wanted not in final.lower():
            print(
                f"  WARNING: {args.app!r} did not come to the front "
                f"(foreground is {final[:60]!r}) — measuring that instead"
            )

    print(f"screen {screen.width}x{screen.height}")
    print(f"command under test: {args.command!r}\n")

    print("1. ENUMERATION (real foreground window, UIA cached bulk fetch)")
    snapshot, durations = timed(controller.read_screen, args.repeats)
    summarize("read_screen()", durations)
    print(f"  window: {snapshot.window_title[:70]!r}")
    print(f"  raw elements reported by UIA: {len(snapshot.elements)}\n")

    print("2. FILTERING + TOKEN COST")
    filtered, filter_durations = timed(
        lambda: screen_context.filter_elements(
            snapshot.elements, command=args.command, screen=screen
        ),
        args.repeats,
    )
    summarize("filter_elements()", filter_durations)
    stats = filtered.stats
    print(
        f"  {stats.total} raw -> {len(filtered.elements)} kept "
        f"({stats.kept_interactive} interactive, {stats.kept_static} static)"
        f"{'  [WIDENED]' if filtered.widened else ''}"
    )
    print(
        "  dropped: "
        f"invisible={stats.dropped_invisible} disabled={stats.dropped_disabled} "
        f"offscreen={stats.dropped_offscreen} decorative={stats.dropped_decorative} "
        f"unnamed={stats.dropped_unnamed} duplicate={stats.dropped_duplicate} "
        f"irrelevant={stats.dropped_irrelevant} truncated={stats.dropped_truncated}"
    )

    unfiltered_block = screen_context.render_for_model(
        snapshot.elements, snapshot.window_title
    )
    filtered_block = screen_context.render_for_model(
        filtered.elements, snapshot.window_title
    )
    token_line("unfiltered (what we DON'T send)", unfiltered_block)
    token_line("filtered (what we DO send)", filtered_block)
    print()
    print(filtered_block)
    print()

    print("3. END TO END: semantic click vs the coordinate path it replaces")

    def semantic():
        snap = controller.read_screen()
        kept = screen_context.filter_elements(
            snap.elements, command=args.command, screen=screen
        ).elements
        return element_resolver.resolve(args.command, kept)

    resolution, semantic_durations = timed(semantic, args.repeats)
    summarize("resolve only (no click)", semantic_durations)
    print(f"  outcome: {resolution.outcome.value} — {resolution.detail}")
    if resolution.element is not None:
        element = resolution.element
        print(
            f"  target: {element.label()!r} ({element.control_type}) "
            f"at {element.center} "
        )

    # The coordinate path: what the agent did before it could see anything. Timed
    # honestly — it really is nearly free, which is exactly why it was tempting, and
    # exactly why it clicked the wrong thing.
    def coordinate():
        controller.screen_info()

    _, coord_durations = timed(coordinate, args.repeats)
    summarize("coordinate path (blind)", coord_durations)

    semantic_ms = statistics.median(semantic_durations[1:] or semantic_durations) * 1000
    coord_ms = statistics.median(coord_durations[1:] or coord_durations) * 1000
    print(
        f"\n  semantic click costs {semantic_ms - coord_ms:.0f}ms more than a blind "
        f"coordinate click, and knows what it is clicking."
    )

    if args.click and resolution.element is not None:
        start = time.perf_counter()
        ok = controller.click_element_at(resolution.element)
        print(
            f"\n  performed the click: {'ok' if ok else 'FAILED'} "
            f"in {(time.perf_counter() - start) * 1000:.1f}ms"
        )
    elif args.click:
        print("\n  nothing resolved clearly enough to click — refused, as designed.")


if __name__ == "__main__":
    main()
