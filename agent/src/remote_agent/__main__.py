"""Agent entrypoint.

Starts the control (WebSocket) server, opens the Cloudflare tunnel pointing at it, mints
a one-time pairing secret, and prints a QR (tunnel URL + secret) to the console. The
phone scans it, sends `pair.hello`, and drives the laptop from there.

Run: `remote-agent` (after `pip install -e .`) or `python -m remote_agent`.

Two things happen here that are not about serving:

**The startup event fires here.** This process starting IS "the computer started" as far
as `engine/triggers.py` is concerned, and it is raised BEFORE the tunnel is opened —
deliberately, because the tunnel is the flakiest part of startup and a security alert
that only survives a successful tunnel is not a security alert. The notification is
queued in SQLite either way and delivered whenever a phone next pairs.

**Autostart is registered from here** (`--install-startup`). A startup trigger cannot
fire at all unless this agent runs at login, so the flag exists rather than leaving the
user a paragraph of instructions; `--startup-status` says plainly whether it is set, and
`--uninstall-startup` removes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import tomllib
from pathlib import Path

import qrcode

from . import paths
from .engine import facts
from .engine.memory import Memory
from .engine.ollama_client import OllamaClient
from .engine.triggers import Event, TriggerEngine
from .platform.base import PlatformController
from .security.pairing import PairingManager, ResumeManager
from .security.sessions import SessionManager
from .store.db import Store
from .stt.whisper import Transcriber
from .tools.browser import BrowserTool
from .transport.control import ControlServer, PortUnavailable
from .transport.tunnel_supervisor import TunnelSupervisor

log = logging.getLogger(__name__)

#: How often the idle loop wakes to check whether the window has asked it to quit.
_IDLE_TICK_S = 0.5


def _read_toml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        # A hand-edited override with a typo in it must not take the agent down; the
        # base config is still a working configuration.
        log.error("ignoring %s: %s", path, exc)
        return {}


def _merge(base: dict, override: dict) -> dict:
    """Two-level merge, which is the depth config.toml actually has."""
    merged = {key: dict(value) if isinstance(value, dict) else value
              for key, value in base.items()}
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def _config_sources() -> tuple[Path, Path]:
    """(base template, user overrides).

    Frozen, the template comes out of the bundle — so an upgrade ships a new one — and
    the overrides live in the writable data directory beside the store. From source both
    are the working directory, exactly as before.
    """
    return paths.bundled_file("config.toml"), paths.data_file("config.local.toml")


def _load_config() -> dict:
    """Base config with the user's overrides merged on top.

    Previously this returned `config.local.toml` INSTEAD of `config.toml` when it
    existed. That was wrong in a way the Settings tab makes easy to hit: the tab writes
    only the keys it changed, so saving one setting produced an override file that, on
    the next start, became the entire configuration — with the model names, ports and
    store path simply gone. Overrides now merge over the base, per key.
    """
    base_path, local_path = _config_sources()
    base = _read_toml(base_path)
    local = _read_toml(local_path)
    if not base and not local:
        raise SystemExit(
            f"No configuration found. Expected {base_path} "
            f"(and optionally {local_path})."
        )
    return _merge(base, local)


def _add_bin_to_path() -> None:
    """Prepends agent/bin/ (cloudflared.exe, ffmpeg.exe) to PATH, same directory/
    resolution convention as `cloudflared_path` in config.toml (relative to CWD; the
    installer bundles both binaries here — see docs/SETUP.md).

    faster-whisper's actual audio decode path (PyAV, statically-linked) doesn't shell
    out to ffmpeg.exe — confirmed by reading faster_whisper.audio.decode_audio, which
    uses `av.open()` directly. This is nonetheless still useful defensively (PyAV's
    bundled codecs don't cover every container/codec a phone might send) and matches
    docs/SETUP.md's explicit instruction, so bin/ goes on PATH regardless.
    """
    bin_dir = paths.bin_dir()
    if bin_dir is None:
        return
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    log.info("added %s to PATH", bin_dir)


def _print_qr(payload: str) -> None:
    """Render the pairing QR to the console, if there is one.

    In the packaged windowed build there is not: PyInstaller's `console=False` bootloader
    leaves `sys.stdout` as None, and `qrcode`'s ASCII renderer writes to it unconditionally.
    That is an AttributeError raised from deep inside startup, right after the tunnel comes
    up — which is a genuinely terrible place to die, because everything looks like it
    worked. The window has the QR drawn properly on its Pairing tab anyway, so there is
    nothing to lose by skipping it.
    """
    if sys.stdout is None:
        log.debug("no console to print the QR to (windowed build) — the window shows it")
        return
    # Windows consoles/redirected output often default to a legacy codepage (cp1252) that
    # can't encode the block characters qrcode's ASCII renderer uses — force UTF-8 so this
    # works both in a real terminal and when output is piped/redirected.
    if hasattr(sys.stdout, "reconfigure"):
        with contextlib.suppress(Exception):
            sys.stdout.reconfigure(encoding="utf-8")
    qr = qrcode.QRCode(border=1)
    qr.add_data(payload)
    qr.make(fit=True)
    try:
        qr.print_ascii(invert=True)  # renders in a terminal
    except (AttributeError, OSError, ValueError):
        # A closed or non-writable stdout must not take the agent down after the tunnel
        # has already succeeded.
        log.debug("could not print the QR to the console", exc_info=True)


def _startup_command() -> str:
    """The command Windows should run at login.

    Two shapes, because there are two ways this agent exists. Frozen (the installer's
    .exe) it is one path. From a source checkout it is an interpreter plus a module —
    and it must be launched WITH THE RIGHT WORKING DIRECTORY, because `_load_config`
    reads `config.local.toml`/`config.toml` relative to the CWD and `_add_bin_to_path`
    looks for `bin/cloudflared.exe` the same way. A Run entry without the `cd` starts the
    agent in `C:\\Windows\\system32` and it dies on a missing config file — which would
    look exactly like "the trigger doesn't work".
    """
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    return (
        f'cmd /c cd /d "{Path.cwd()}" && "{sys.executable}" -m remote_agent --minimized'
    )


def _handle_build_flags(argv: list[str]) -> int | None:
    """Flags the PACKAGING pipeline needs, handled before anything else starts.

    `--run-python <snippet>` executes a snippet in this process and exits. It exists for
    `installer/verify_build.py`, and it is the only way to ask the FROZEN exe whether it
    can actually import CTranslate2, generate the UI Automation wrapper, and so on —
    questions that cannot be answered from outside the binary, and whose answers differ
    from running the same code from source. Not a backdoor: it runs nothing that is not
    already in this executable, and only for whoever can already run the executable.

    `--install-browser` performs Playwright's one-time Chromium download, which the
    installer triggers post-install rather than bundling ~150MB that updates on its own
    schedule.
    """
    if "--run-python" in argv:
        index = argv.index("--run-python")
        if index + 1 >= len(argv):
            print("--run-python needs a snippet", file=sys.stderr)
            return 2
        exec(argv[index + 1], {"__name__": "__nebula_check__"})  # noqa: S102
        return 0

    if "--install-browser" in argv:
        import subprocess

        print("Downloading the browser component (Playwright Chromium)...", flush=True)
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True,
            # The return code is inspected below: a failed browser download is reported
            # and tolerated, not fatal. Only the browser tool needs it.
            check=False,
        )
        if result.returncode == 0:
            print("Browser component installed.")
            return 0
        # Not fatal, and said so: only the browser tool needs it, and the agent reports
        # its absence honestly if that tool is ever used.
        print("Couldn't install the browser component — the browser tool will be "
              "unavailable until it is. Everything else works.", file=sys.stderr)
        print(result.stderr[-800:], file=sys.stderr)
        return 0

    return None


def _handle_startup_flags(argv: list[str]) -> int | None:
    """Handles `--install-startup` / `--uninstall-startup` / `--startup-status`.

    Returns an exit code when one of them was given (the agent does NOT then serve), or
    None to carry on and start normally.
    """
    flags = {"--install-startup", "--uninstall-startup", "--startup-status"}
    given = [arg for arg in argv if arg in flags]
    if not given:
        return None

    controller = _make_controller()
    if given[0] == "--startup-status":
        if controller.runs_at_startup():
            print("This agent IS set to start when you log in.")
        else:
            print("This agent is NOT set to start when you log in.")
            print("Run `python -m remote_agent --install-startup` from the agent folder "
                  "to change that.")
        return 0

    if given[0] == "--uninstall-startup":
        ok = controller.set_run_at_startup(False)
        print("Removed the autostart entry." if ok else
              "Couldn't remove the autostart entry — see the log above.")
        return 0 if ok else 1

    command = _startup_command()
    ok = controller.set_run_at_startup(True, command)
    if not ok:
        print("Couldn't register autostart on this platform.", file=sys.stderr)
        print("Add this command to your startup items by hand instead:", file=sys.stderr)
        print(f"    {command}", file=sys.stderr)
        return 1
    print("This agent will now start when you log in:")
    print(f"    {command}")
    print("Undo with `python -m remote_agent --uninstall-startup`.")
    return 0


async def _fire_startup_trigger(store: Store, *, ui=None) -> None:
    """Raise the startup event. Never fatal: a failure here must not stop the agent from
    starting, because the agent starting is the more important of the two."""
    try:
        queued = await TriggerEngine(store).fire(Event.STARTUP)
    except Exception:
        log.exception("couldn't fire the startup trigger")
        return
    if queued:
        print(f"Startup trigger fired: {len(queued)} notification(s) queued for your "
              f"phone (delivered when it next connects).", flush=True)
        if ui is not None:
            with contextlib.suppress(Exception):
                ui.publish_notification(
                    "Startup alert queued",
                    f"{len(queued)} notification(s) waiting for your phone.",
                )


async def _prepare_memory(store: Store) -> None:
    """Load the user's facts file and clean up what earlier versions learned badly.

    Three things, in this order, and the order matters:

      1. **Purge unsupported aliases.** Facts learned under the old rule ("any resolution
         scoring 85 is worth remembering") are still in the database and still wrong —
         `'local disk f' -> 'Local Security Policy'` was a real row. The guard that should
         have stopped them is applied retroactively (`engine/memory.py`).
      2. **Expire stale provisional facts**, so a one-off mistranscription that was merely
         recorded eventually disappears on its own.
      3. **Load `nebula_facts.txt`** last, so the user's own statements are written after
         the cleanup and cannot be caught by it.

    Never fatal: a problem here must not stop the agent starting.
    """
    memory = Memory(store)
    try:
        purged = await memory.purge_unsupported()
        if purged:
            print(f"Forgot {len(purged)} thing(s) learned by an older, buggier rule:",
                  flush=True)
            for sentence in purged[:10]:
                print(f"  - {sentence}", flush=True)
        await memory.expire_provisional()
    except Exception:
        log.exception("memory maintenance failed")

    try:
        report = await facts.load(memory, facts.default_path(paths.data_dir()))
        if report.created:
            print(f"Created {report.path} — things you tell Nebula outright go there.",
                  flush=True)
        elif report.loaded:
            print(f"Loaded {report.loaded} fact(s) from {report.path}.", flush=True)
        for problem in report.problems:
            print(f"  {facts.FILENAME}: {problem}", flush=True)
    except Exception:
        log.exception("could not load the facts file")


def _make_controller() -> PlatformController:
    # Composition root: the only place outside platform/windows.py allowed to know which
    # concrete OS backend exists. Everything else talks to PlatformController.
    if sys.platform == "win32":
        from .platform.windows import WindowsController

        return WindowsController()
    raise RuntimeError(f"Unsupported platform: {sys.platform!r} (Windows only, for now)")


async def run_agent(cfg: dict, *, ui=None, stop_event=None) -> None:
    """The whole agent, once. Shared verbatim by the console and the desktop window.

    `ui` is an optional `desktop.runner.DesktopRunner`. When present the agent pushes the
    same facts it prints to the console at it as well, and hands it the collaborators the
    window's actions need. When absent this is exactly the behaviour that existed before
    the window did — there is deliberately no second startup path to drift.

    `stop_event` is a `threading.Event` the window sets on quit. It is polled rather than
    awaited because it is set from ANOTHER thread, and a `threading.Event` has no
    awaitable form; the poll interval only bounds how long quitting takes.
    """
    _add_bin_to_path()

    port = cfg["server"]["port"]
    cf_path = str(paths.bundled_file(cfg["tunnel"]["cloudflared_path"]))

    _report(ui, state="starting", detail="opening the store")
    store = Store(str(paths.data_file(cfg["store"]["db_path"])))
    await store.connect()

    # Before the tunnel, deliberately — see the module docstring.
    await _fire_startup_trigger(store, ui=ui)
    await _prepare_memory(store)

    controller = _make_controller()
    pairing = PairingManager(ttl_s=cfg["security"]["pairing_secret_ttl_s"])
    # Reconnect credentials, so a phone that already paired with THIS process can come
    # back without a trip to the laptop for a new QR (docs/SECURITY.md §2.2a). In
    # memory on purpose: it is worthless past the tunnel hostname it was issued under.
    resume = ResumeManager(
        ttl_s=float(cfg["security"].get("resume_token_ttl_s", 12 * 3600))
    )
    sessions = SessionManager(store, idle_timeout_s=cfg["security"]["session_idle_timeout_s"])
    transcriber = Transcriber(
        model_size=cfg["stt"]["model"],
        device=cfg["stt"]["device"],
        compute_type=cfg["stt"]["compute_type"],
        # "" in config means auto-detect; anything else forces that decode language.
        # Defaults to "en" when the key is absent so an older config file still gets the
        # fix rather than silently keeping the misdetection behavior.
        language=cfg["stt"].get("language", "en"),
        # Long utterances go to a bigger model; short ones don't pay for it. Defaults
        # keep the behaviour even for a config file written before this existed.
        long_model=cfg["stt"].get("long_model", "base"),
        long_utterance_s=float(cfg["stt"].get("long_utterance_s", 4.0)),
    )

    # One shared BrowserTool for the whole process (one desktop, one visible browser).
    # Constructed here rather than defaulted inside ControlServer so `control.stop()`'s
    # teardown and this entrypoint agree on which instance they own.
    browser = BrowserTool()

    ollama_client = OllamaClient(
        host=cfg["ollama"]["host"],
        model_fast=cfg["ollama"]["model_fast"],
        model_planner=cfg["ollama"]["model_planner"],
        keep_alive=cfg["ollama"].get("keep_alive", "30m"),
    )

    control = ControlServer(
        port=port,
        controller=controller,
        pairing=pairing,
        sessions=sessions,
        store=store,
        resume=resume,
        transcriber=transcriber,
        media_fps=cfg["media"]["fps"],
        media_max_width=cfg["media"]["max_width"],
        media_quality=cfg["media"]["quality"],
        media_format=cfg["media"]["codec"],
        cursor_fps=cfg["media"].get("cursor_fps", 30),
        ollama=ollama_client,
        browser=browser,
        engine_max_steps=cfg.get("engine", {}).get("max_steps", 6),
        confirm_timeout_s=cfg.get("engine", {}).get("confirm_timeout_s", 60.0),
    )
    if ui is not None:
        ui.attach(store=store, memory=control.memory, pairing=pairing, controller=controller)
        _report(
            ui, state="starting", detail="opening the tunnel",
            capture_backend=getattr(controller, "capture_backend", ""),
            ollama_models=f"{cfg['ollama']['model_fast']} · {cfg['ollama']['model_planner']}",
            whisper_model=str(cfg["stt"]["model"]),
            facts_path=str(facts.default_path(paths.data_dir())),
        )
        await ui.publish_memory_counts()

    ttl = cfg["security"]["pairing_secret_ttl_s"]

    async def _announce(url: str, restarted: bool) -> None:
        """Publish a pairing for a tunnel that has just come up.

        Called for the first tunnel AND for every replacement the supervisor opens, which
        is why it issues a fresh secret each time rather than reusing the startup one: a
        replacement tunnel is a different hostname, so it is a different pairing, and
        handing out a secret minted for a URL that no longer exists would be worse than
        useless.
        """
        secret = pairing.issue_secret()
        if restarted:
            print(f"\nThe tunnel was replaced: {url}", flush=True)
            print("The phone has to scan the new QR — a Quick Tunnel cannot keep its old "
                  "hostname, so there is nothing for it to reconnect to.", flush=True)
        else:
            print(f"Tunnel URL: {url}", flush=True)
        print("\nScan this QR with the phone app to pair:\n", flush=True)
        _print_qr(f"{url}|{secret}")
        print(f"\n(pairing secret expires in {ttl}s)\n", flush=True)

        if ui is not None:
            ui.publish_pairing(url, secret, ttl)
            _report(
                ui,
                state="waiting",
                detail=("the tunnel was replaced — scan the new QR"
                        if restarted else "waiting for the phone to pair"),
            )

    def _tunnel_lost(code: int | None) -> None:
        _report(ui, state="reconnecting",
                detail="the tunnel dropped (network change?) — restarting it")

    supervisor = TunnelSupervisor(
        local_port=port,
        cloudflared_path=cf_path,
        on_ready=_announce,
        on_lost=_tunnel_lost,
        timeout=cfg["tunnel"]["url_timeout_s"],
        dns_timeout=cfg["tunnel"].get("dns_timeout_s", 90.0),
        retry_attempts=cfg["tunnel"].get("retry_attempts", 5),
        retry_backoff_base_s=cfg["tunnel"].get("retry_backoff_base_s", 4.0),
        retry_backoff_max_s=cfg["tunnel"].get("retry_backoff_max_s", 32.0),
    )
    # Handed over BEFORE the tunnel is opened, so "Retry now" and "Restart tunnel" work
    # during the very retry sequence a user is most likely to want to interrupt.
    if ui is not None and hasattr(ui, "attach_tunnel"):
        ui.attach_tunnel(supervisor)

    # Everything below owns a resource. One try/finally, entered as soon as the store
    # exists, because the previous shape — teardown wrapped around the idle loop only —
    # leaked the control server and the store whenever startup was cancelled during the
    # tunnel retry sequence, which is exactly when a user presses Stop.
    try:
        await control.start()
        print(f"Control server listening on ws://localhost:{port}", flush=True)

        print("Starting Cloudflare tunnel...", flush=True)
        # Returns only once the URL has passed validation (a genuine
        # <words>.trycloudflare.com hostname, not e.g. api.trycloudflare.com) and is
        # confirmed DNS-resolvable — safe to print/QR-encode immediately.
        await supervisor.start()

        while True:
            # A short sleep rather than a long one so quitting from the tray is prompt:
            # `stop_event` is set from the UI thread and can only be noticed between
            # sleeps. Stop from the window ALSO cancels this task, which is what makes it
            # immediate during a tunnel retry rather than up to 32 seconds later.
            await asyncio.sleep(_IDLE_TICK_S)
            if stop_event is not None and stop_event.is_set():
                log.info("shutting down at the window's request")
                break
    except asyncio.CancelledError:
        log.info("the agent was asked to stop")
        raise
    finally:
        _report(ui, state="stopped", detail="shutting down")
        # Each guarded separately: a failure closing one must not strand the others, and
        # a half-torn-down agent is what leaves a cloudflared subprocess behind.
        for what, closer in (
            ("tunnel", supervisor.aclose()),
            ("control server", control.stop()),
            ("store", store.close()),
        ):
            try:
                await closer
            except Exception:
                log.warning("could not close the %s cleanly", what, exc_info=True)
def _report(ui, **fields) -> None:
    """Push a status update at the window, if there is one. Never raises: the agent must
    not be able to fail because the UI is unhappy."""
    if ui is None:
        return
    try:
        ui.publish_status(**fields)
    except Exception:
        log.debug("could not report status to the UI", exc_info=True)


async def _run() -> None:
    """The console path: configure logging, then run the agent."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    await run_agent(_load_config())


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    argv = sys.argv[1:]
    early_exit = _handle_build_flags(argv)
    if early_exit is not None:
        return early_exit
    early_exit = _handle_startup_flags(argv)
    if early_exit is not None:
        return early_exit

    # The window is the default, because that is what the product is. `--no-gui` keeps
    # the original console behaviour for headless use, over SSH, and for the live-check
    # scripts. `--minimized` starts in the tray, which is what the autostart entry uses:
    # a QR nobody scanned should not steal focus at every login.
    if "--no-gui" not in argv and "--console" not in argv:
        try:
            from .desktop.runner import run_desktop

            return run_desktop(_load_config(), start_hidden="--minimized" in argv)
        except ImportError:
            log.warning("no GUI available (tkinter missing) — falling back to the console")
        except Exception:
            log.exception("the window failed to start — falling back to the console")

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nShutting down.")
    except PortUnavailable as e:
        # Its own branch: this one is self-explanatory, and appending the cloudflared
        # hint to it would just be misleading.
        print(f"\nError: {e}", file=sys.stderr)
        return 1
    except (TimeoutError, RuntimeError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Is cloudflared present at the configured path? See docs/SETUP.md.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
