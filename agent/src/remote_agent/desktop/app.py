"""Nebula's desktop window — the agent, with a face.

Until now the agent was a console printing an ASCII QR code, which is fine for a
developer and unusable as a product: there is no way to see what it has learned, no way
to correct it, no way to tell whether it is live, and no way to run it in the background
without a terminal window sitting on the taskbar. This is the same agent with all of that
exposed.

**Toolkit: Tkinter, from the standard library.** The reasoning is in
`docs/COMPONENTS.md`, but in short: this process already carries faster-whisper,
bettercam, Playwright and aiortc, and it has to be frozen into an installer by
PyInstaller. Adding Qt (~60MB, a licence question, and a notoriously fiddly freeze) or a
webview stack (a second runtime, a second UI language) to draw six panels would be the
largest dependency in the project for the least essential feature. Tk ships with Python,
freezes cleanly, and its canvas is retained-mode — which is exactly what the animated
background needs to be cheap (`starfield.py`). The cost is that it looks like Tk unless
it is styled deliberately, so it is styled deliberately (`theme.py`).

**The GUI never blocks the asyncio loop.** Tk owns the main thread; the agent runs its
own loop in a second thread; everything between them crosses through `bridge.py`. See
that module for why the obvious shortcut (pumping Tk from an asyncio task) is a trap.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import tkinter as tk
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from ..engine import facts as facts_module
from ..engine.memory import Status
from .bridge import DRAIN_INTERVAL_MS, UiBridge
from .starfield import Starfield
from .theme import (
    APP_NAME,
    FONT_BODY,
    FONT_HEADING,
    FONT_MONO,
    FONT_SMALL,
    FONT_TITLE,
    PALETTE,
    TAGLINE,
    state_color,
)

log = logging.getLogger(__name__)

#: How many activity lines the Logs tab keeps. Enough to see a whole session's shape,
#: bounded so a day-long run doesn't grow without limit.
MAX_LOG_LINES = 2000

#: QR modules are drawn as flat rectangles on a canvas rather than rendered to a PhotoImage
#: — one fewer image dependency in the frozen build, and it scales crisply.
QR_QUIET_ZONE = 2


@dataclass
class AgentView:
    """Everything the UI knows about the agent. Plain data, updated only from events, so
    the UI never reaches into agent objects across the thread boundary."""

    state: str = "starting"
    detail: str = ""
    tunnel_url: str = ""
    pairing_payload: str = ""
    pairing_secret_ttl: int = 0
    device: str = ""
    paired_at: float = 0.0
    capture_backend: str = ""
    ollama_models: str = ""
    whisper_model: str = ""
    facts_path: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    agent_running: bool = True


class NebulaWindow:
    """The Tk application. Constructed on the main thread; owns every widget."""

    def __init__(
        self,
        bridge: UiBridge,
        *,
        config: dict[str, Any],
        on_quit=None,
        start_hidden: bool = False,
        reduced_motion: bool = False,
        root: tk.Misc | None = None,
    ) -> None:
        """`root` exists for tests. Tk keeps interpreter-global state, so creating and
        destroying several `Tk()` instances in one process is unreliable; a test suite
        therefore shares one and hands it in, and this window then knows not to destroy
        something it did not create."""
        self._bridge = bridge
        self._config = config
        self._on_quit = on_quit
        self._view = AgentView()
        self._reduced_motion = reduced_motion
        self._tray = None
        self._closing = False

        self._owns_root = root is None
        self.root = tk.Tk() if root is None else root
        self.root.title(f"{APP_NAME} — {TAGLINE}")
        self.root.configure(bg=PALETTE.void)
        self.root.geometry("980x680")
        self.root.minsize(760, 520)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self._apply_styles()
        self._build()
        self._start_tray()

        if start_hidden:
            self.root.withdraw()
            self._starfield.stop()

        self.root.after(DRAIN_INTERVAL_MS, self._drain)

    # ---- styling -------------------------------------------------------------

    def _apply_styles(self) -> None:
        """Tk's default theme is grey and beveled. `clam` is the one built-in theme whose
        element layouts actually respect the colours it is given, which is what makes a
        dark palette possible without shipping a custom theme."""
        style = ttk.Style(self.root)
        with contextlib.suppress(tk.TclError):
            style.theme_use("clam")

        style.configure(".", background=PALETTE.panel, foreground=PALETTE.text,
                        fieldbackground=PALETTE.raised, borderwidth=0, font=FONT_BODY)
        style.configure("TFrame", background=PALETTE.panel)
        style.configure("Void.TFrame", background=PALETTE.void)
        style.configure("TLabel", background=PALETTE.panel, foreground=PALETTE.text)
        style.configure("Muted.TLabel", foreground=PALETTE.muted)
        style.configure("Faint.TLabel", foreground=PALETTE.faint, font=FONT_SMALL)
        style.configure("Heading.TLabel", font=FONT_HEADING, foreground=PALETTE.text)
        style.configure("Title.TLabel", font=FONT_TITLE, foreground=PALETTE.text,
                        background=PALETTE.void)

        style.configure("TNotebook", background=PALETTE.void, borderwidth=0, tabmargins=0)
        style.configure("TNotebook.Tab", background=PALETTE.deep, foreground=PALETTE.muted,
                        padding=(18, 9), borderwidth=0, font=FONT_BODY)
        style.map("TNotebook.Tab",
                  background=[("selected", PALETTE.panel)],
                  foreground=[("selected", PALETTE.text)])

        style.configure("TButton", background=PALETTE.raised, foreground=PALETTE.text,
                        padding=(12, 6), borderwidth=0)
        style.map("TButton",
                  background=[("active", PALETTE.accent_dim), ("pressed", PALETTE.accent)])
        style.configure("Accent.TButton", background=PALETTE.accent, foreground="#ffffff")
        style.map("Accent.TButton", background=[("active", PALETTE.accent_dim)])

        style.configure("Treeview", background=PALETTE.raised, fieldbackground=PALETTE.raised,
                        foreground=PALETTE.text, borderwidth=0, rowheight=26)
        style.configure("Treeview.Heading", background=PALETTE.deep,
                        foreground=PALETTE.muted, borderwidth=0, font=FONT_SMALL)
        style.map("Treeview", background=[("selected", PALETTE.accent_dim)])
        style.configure("TCheckbutton", background=PALETTE.panel, foreground=PALETTE.text)
        style.configure("TCombobox", fieldbackground=PALETTE.raised, background=PALETTE.raised)

    # ---- layout --------------------------------------------------------------

    def _build(self) -> None:
        # The starfield canvas fills the window; every panel is placed on top of it, so
        # the cosmic background is genuinely behind the UI rather than beside it.
        self._canvas = tk.Canvas(self.root, bg=PALETTE.void, highlightthickness=0, bd=0)
        self._canvas.pack(fill="both", expand=True)
        self._starfield = Starfield(
            self._canvas, width=980, height=680, reduced_motion=self._reduced_motion
        )
        self._starfield.build()
        self._starfield.start()
        self._canvas.bind("<Configure>", self._on_resize)

        shell = ttk.Frame(self._canvas, style="Void.TFrame", padding=(18, 14))
        self._shell_window = self._canvas.create_window(
            0, 0, anchor="nw", window=shell, width=980, height=680
        )

        header = ttk.Frame(shell, style="Void.TFrame")
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text=APP_NAME, style="Title.TLabel").pack(side="left")
        self._status_dot = tk.Canvas(header, width=12, height=12, bg=PALETTE.void,
                                     highlightthickness=0)
        self._status_dot.pack(side="right", padx=(8, 2), pady=6)
        self._dot = self._status_dot.create_oval(2, 2, 11, 11, fill=PALETTE.warn, outline="")
        self._status_label = ttk.Label(header, text="starting…", style="Muted.TLabel")
        self._status_label.configure(background=PALETTE.void)
        self._status_label.pack(side="right")

        self._tabs = ttk.Notebook(shell)
        self._tabs.pack(fill="both", expand=True)
        self._tabs.bind("<<NotebookTabChanged>>", lambda _e: self._starfield.nudge(0.25))

        self._build_status_tab()
        self._build_pairing_tab()
        self._build_memory_tab()
        self._build_logs_tab()
        self._build_settings_tab()

    def _on_resize(self, event) -> None:
        self._canvas.coords(self._shell_window, 0, 0)
        self._canvas.itemconfigure(self._shell_window, width=event.width, height=event.height)
        self._starfield.resize(event.width, event.height)

    def _card(self, parent, title: str) -> ttk.Frame:
        outer = ttk.Frame(parent, padding=14)
        outer.pack(fill="x", pady=(0, 10))
        ttk.Label(outer, text=title, style="Heading.TLabel").pack(anchor="w", pady=(0, 8))
        return outer

    # ---- status --------------------------------------------------------------

    def _build_status_tab(self) -> None:
        tab = ttk.Frame(self._tabs, padding=14)
        self._tabs.add(tab, text="  Status  ")

        card = self._card(tab, "Connection")
        self._status_rows: dict[str, ttk.Label] = {}
        for key, label in (
            ("state", "State"),
            ("tunnel", "Tunnel"),
            ("device", "Paired device"),
            ("capture", "Screen capture"),
            ("models", "Models"),
        ):
            row = ttk.Frame(card)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label, style="Muted.TLabel", width=16).pack(side="left")
            value = ttk.Label(row, text="—")
            value.pack(side="left", fill="x", expand=True)
            self._status_rows[key] = value

        # Two rows, because these are two different kinds of thing and mixing them
        # invites pressing the wrong one. The top row runs the agent; the bottom row is
        # everything that only reads.
        control_row = ttk.Frame(tab)
        control_row.pack(fill="x", pady=(8, 2))
        self._control_buttons: dict[str, ttk.Button] = {}
        for key, label, action, hint in (
            ("stop", "Stop", "stop_agent",
             "Stops the agent now, including mid-retry."),
            ("start", "Start", "start_agent",
             "Starts the agent again."),
            ("restart", "Restart", "restart_agent",
             "Stop and start — reloads everything."),
            ("retry", "Retry now", "retry_tunnel_now",
             "Skip the rest of the tunnel backoff and try again immediately."),
            ("newtunnel", "New tunnel", "restart_tunnel",
             "Throw away this tunnel and get a new one — the fix after switching Wi-Fi."),
        ):
            button = ttk.Button(control_row, text=label,
                                command=lambda a=action: self._request(a))
            button.pack(side="left", padx=(0, 6))
            _Tooltip(button, hint)
            self._control_buttons[key] = button

        # Says out loud what Restart/New tunnel cost, because it is not obvious and the
        # consequence lands on the phone rather than here.
        ttk.Label(
            tab,
            text="A new tunnel means a new address — the phone has to scan the QR again.",
            style="Muted.TLabel",
            wraplength=520,
        ).pack(fill="x", pady=(0, 8))

        actions = ttk.Frame(tab)
        actions.pack(fill="x", pady=(0, 10))
        ttk.Button(actions, text="Copy tunnel URL",
                   command=self._copy_tunnel).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="Open the facts file",
                   command=self._open_facts_file).pack(side="left")

        self._counts_card = self._card(tab, "What Nebula knows")
        self._counts_label = ttk.Label(self._counts_card, text="—", style="Muted.TLabel")
        self._counts_label.pack(anchor="w")

    # ---- pairing -------------------------------------------------------------

    def _build_pairing_tab(self) -> None:
        tab = ttk.Frame(self._tabs, padding=14)
        self._tabs.add(tab, text="  Pairing  ")

        ttk.Label(
            tab,
            text="Scan this with the Nebula app to pair. The code changes every time the "
                 "agent restarts.",
            style="Muted.TLabel", wraplength=680,
        ).pack(anchor="w", pady=(0, 10))

        # The QR and the address it encodes, side by side. The QR is the fast path; the
        # text beside it is the one that survives the phone not being in the room —
        # selectable and copyable, so the address can be pasted into the phone's URL bar
        # or saved somewhere. It is deliberately the URL alone, WITHOUT the pairing
        # secret: the secret is single-use and expires in minutes, so a copied
        # `url|secret` would be a credential that is stale before it is useful, while the
        # URL stays valid for as long as this agent keeps running.
        body = ttk.Frame(tab)
        body.pack(anchor="w", fill="x")

        self._qr_canvas = tk.Canvas(body, width=320, height=320, bg="#ffffff",
                                    highlightthickness=0, bd=0)
        self._qr_canvas.pack(side="left", anchor="n")

        beside = ttk.Frame(body, padding=(14, 0, 0, 0))
        beside.pack(side="left", anchor="n", fill="x", expand=True)
        ttk.Label(beside, text="This computer's address", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(
            beside,
            text="Paste this into the phone's Connect screen instead of scanning. It stays "
                 "the same until the agent restarts or the tunnel is replaced.",
            style="Muted.TLabel", wraplength=300,
        ).pack(anchor="w", pady=(4, 8))

        # A read-only Entry rather than a Label: a Label's text cannot be selected, and
        # "copyable" has to mean copyable by hand too, not only by the button.
        self._pairing_url_var = tk.StringVar(value="waiting for the tunnel…")
        self._pairing_url_entry = ttk.Entry(
            beside, textvariable=self._pairing_url_var, state="readonly", width=40
        )
        self._pairing_url_entry.pack(anchor="w", fill="x")
        ttk.Button(beside, text="Copy address",
                   command=self._copy_tunnel).pack(anchor="w", pady=(8, 0))

        self._qr_hint = ttk.Label(tab, text="Waiting for the tunnel…", style="Faint.TLabel")
        self._qr_hint.pack(anchor="w", pady=(8, 10))

        ttk.Button(tab, text="New pairing code", style="Accent.TButton",
                   command=self._repair).pack(anchor="w")

    def _draw_qr(self, payload: str) -> None:
        """Render the pairing payload as real QR modules on the canvas.

        Drawn as rectangles rather than as a generated image: the frozen build then needs
        no image codec for this, and the result stays crisp at any size.
        """
        self._qr_canvas.delete("all")
        if not payload:
            return
        try:
            import qrcode

            code = qrcode.QRCode(border=QR_QUIET_ZONE)
            code.add_data(payload)
            code.make(fit=True)
            matrix = code.get_matrix()
        except Exception:
            log.warning("could not render the pairing QR", exc_info=True)
            self._qr_hint.configure(text="Couldn't render the QR — the URL is on Status.")
            return

        size = int(self._qr_canvas["width"])
        modules = len(matrix)
        scale = max(1, size // modules)
        offset = (size - modules * scale) // 2
        for y, row in enumerate(matrix):
            for x, filled in enumerate(row):
                if not filled:
                    continue
                self._qr_canvas.create_rectangle(
                    offset + x * scale, offset + y * scale,
                    offset + (x + 1) * scale, offset + (y + 1) * scale,
                    fill="#000000", outline="",
                )

    # ---- memory --------------------------------------------------------------

    def _build_memory_tab(self) -> None:
        tab = ttk.Frame(self._tabs, padding=14)
        self._tabs.add(tab, text="  Memory  ")

        ttk.Label(
            tab,
            text="Everything Nebula has worked out for itself. Provisional entries are "
                 "recorded but NOT acted on until they've been seen enough times — that "
                 "is what stops a mishearing becoming permanent.",
            style="Muted.TLabel", wraplength=880,
        ).pack(anchor="w", pady=(0, 10))

        columns = ("status", "kind", "subject", "value", "evidence", "seen")
        self._memory_tree = ttk.Treeview(tab, columns=columns, show="headings", height=14)
        for column, heading, width in (
            ("status", "Status", 90), ("kind", "Kind", 80),
            ("subject", "When you say", 220), ("value", "Nebula understands", 260),
            ("evidence", "Because", 100), ("seen", "Seen", 50),
        ):
            self._memory_tree.heading(column, text=heading)
            self._memory_tree.column(column, width=width, anchor="w")
        self._memory_tree.pack(fill="both", expand=True)
        self._memory_tree.tag_configure("provisional", foreground=PALETTE.muted)
        self._memory_tree.tag_configure("promoted", foreground=PALETTE.text)

        actions = ttk.Frame(tab)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Button(actions, text="Refresh", command=self._refresh_memory).pack(side="left")
        ttk.Button(actions, text="Forget selected",
                   command=self._forget_selected).pack(side="left", padx=8)
        ttk.Button(actions, text="Promote selected",
                   command=self._promote_selected).pack(side="left")
        ttk.Button(actions, text="Edit the facts file", style="Accent.TButton",
                   command=self._open_facts_file).pack(side="right")
        ttk.Label(
            actions,
            text="Facts you write yourself always win.",
            style="Faint.TLabel",
        ).pack(side="right", padx=10)

    # ---- logs ----------------------------------------------------------------

    def _build_logs_tab(self) -> None:
        tab = ttk.Frame(self._tabs, padding=14)
        self._tabs.add(tab, text="  Activity  ")

        self._log_text = tk.Text(
            tab, bg=PALETTE.raised, fg=PALETTE.text, insertbackground=PALETTE.text,
            font=FONT_MONO, wrap="word", borderwidth=0, highlightthickness=0,
            padx=10, pady=8, state="disabled",
        )
        scroll = ttk.Scrollbar(tab, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self._log_text.pack(fill="both", expand=True)

        for level, color in (
            ("DEBUG", PALETTE.faint), ("INFO", PALETTE.muted),
            ("WARNING", PALETTE.warn), ("ERROR", PALETTE.bad),
            ("CRITICAL", PALETTE.bad), ("HEARD", PALETTE.cyan), ("DID", PALETTE.good),
        ):
            self._log_text.tag_configure(level, foreground=color)

        controls = ttk.Frame(tab)
        controls.pack(fill="x", pady=(8, 0))
        self._autoscroll = tk.BooleanVar(value=True)
        ttk.Checkbutton(controls, text="Follow", variable=self._autoscroll).pack(side="left")
        ttk.Button(controls, text="Clear", command=self._clear_log).pack(side="right")

    # ---- settings ------------------------------------------------------------

    def _build_settings_tab(self) -> None:
        tab = ttk.Frame(self._tabs, padding=14)
        self._tabs.add(tab, text="  Settings  ")

        ttk.Label(
            tab,
            text="Changes are written to config.local.toml and take effect the next time "
                 "Nebula starts.",
            style="Muted.TLabel", wraplength=880,
        ).pack(anchor="w", pady=(0, 12))

        self._settings_vars: dict[str, tk.Variable] = {}
        grid = ttk.Frame(tab)
        grid.pack(fill="x")

        def row(key: str, label: str, values: list[str], current: str) -> None:
            line = ttk.Frame(grid)
            line.pack(fill="x", pady=4)
            ttk.Label(line, text=label, style="Muted.TLabel", width=22).pack(side="left")
            var = tk.StringVar(value=current)
            ttk.Combobox(line, textvariable=var, values=values, state="readonly",
                         width=28).pack(side="left")
            self._settings_vars[key] = var

        ollama = self._config.get("ollama", {})
        stt = self._config.get("stt", {})
        media = self._config.get("media", {})
        row("ollama.model_fast", "Fast model",
            ["llama3.2:3b", "qwen3:4b", "phi4-mini"], str(ollama.get("model_fast", "")))
        row("ollama.model_planner", "Planner model",
            ["qwen3:8b", "llama3.1:8b", "qwen3:14b"], str(ollama.get("model_planner", "")))
        row("stt.model", "Whisper model",
            ["tiny", "base", "small", "medium"], str(stt.get("model", "tiny")))
        row("media.quality", "Capture quality",
            ["40", "50", "60", "70", "80", "90"], str(media.get("quality", 60)))
        row("media.fps", "Frames per second",
            ["5", "10", "15", "20", "24"], str(media.get("fps", 15)))

        toggles = ttk.Frame(tab)
        toggles.pack(fill="x", pady=(14, 0))
        self._autostart_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            toggles, text="Start Nebula when I log in (needed for startup alerts)",
            variable=self._autostart_var, command=self._toggle_autostart,
        ).pack(anchor="w", pady=3)
        self._reduced_var = tk.BooleanVar(value=self._reduced_motion)
        ttk.Checkbutton(
            toggles, text="Reduced motion (still background)",
            variable=self._reduced_var, command=self._toggle_reduced_motion,
        ).pack(anchor="w", pady=3)

        ttk.Button(tab, text="Save settings", style="Accent.TButton",
                   command=self._save_settings).pack(anchor="w", pady=(16, 0))
        self._settings_note = ttk.Label(tab, text="", style="Faint.TLabel")
        self._settings_note.pack(anchor="w", pady=(6, 0))

    # ---- tray ----------------------------------------------------------------

    def _start_tray(self) -> None:
        """A tray icon so the window can be closed without stopping the agent.

        Runs on its own thread because pystray's backends own a message loop of their
        own; every callback marshals back to Tk with `after`, which is the only
        thread-safe way into a Tk widget.
        """
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:  # noqa: BLE001 - the tray is optional; ANY import
            # failure here (missing package, no display, a broken backend) must
            # degrade to "no tray icon", never stop the window opening.
            log.info("no tray icon available (pystray/Pillow missing)")
            return

        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((6, 6, 58, 58), fill=(124, 92, 255, 255))
        draw.ellipse((22, 20, 42, 40), fill=(10, 13, 28, 255))
        draw.ellipse((40, 12, 50, 22), fill=(223, 228, 255, 255))

        menu = pystray.Menu(
            pystray.MenuItem("Open Nebula", lambda: self.root.after(0, self.show)),
            pystray.MenuItem("Pairing code",
                             lambda: self.root.after(0, lambda: self._show_tab(1))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda: self.root.after(0, self.quit)),
        )
        self._tray = pystray.Icon(APP_NAME, image, APP_NAME, menu)
        threading.Thread(target=self._tray.run, name="nebula-tray", daemon=True).start()

    def _show_tab(self, index: int) -> None:
        self.show()
        with contextlib.suppress(tk.TclError):
            self._tabs.select(index)

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self._starfield.start()

    def hide_to_tray(self) -> None:
        """Closing the window hides it — the agent is a background service, and quitting
        it by accident would silently stop the phone working. Quit is on the tray menu,
        where it is deliberate."""
        if self._tray is None:
            self.quit()
            return
        self.root.withdraw()
        self._starfield.stop()  # invisible animation is pure cost

    def quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._starfield.stop()
        if self._tray is not None:
            with contextlib.suppress(Exception):
                self._tray.stop()
        if self._on_quit is not None:
            with contextlib.suppress(Exception):
                self._on_quit()
        if self._owns_root:
            with contextlib.suppress(tk.TclError):
                self.root.destroy()
        else:
            # A borrowed root belongs to whoever made it; tear down only our own widgets.
            with contextlib.suppress(tk.TclError):
                self._canvas.destroy()

    # ---- the event pump ------------------------------------------------------

    def _drain(self) -> None:
        """Apply everything the agent has posted since the last tick."""
        try:
            for event in self._bridge.drain():
                handler = {
                    "status": self._on_status,
                    "log": self._on_log,
                    "pairing": self._on_pairing,
                    "memory": self._on_memory,
                    "notify": self._on_notify,
                }.get(event.kind)
                if handler is not None:
                    handler(event.data)
        except Exception:
            log.debug("UI drain failed", exc_info=True)
        finally:
            if not self._closing:
                self.root.after(DRAIN_INTERVAL_MS, self._drain)

    def _on_status(self, data: dict) -> None:
        view = self._view
        for key in ("state", "detail", "tunnel_url", "device", "capture_backend",
                    "ollama_models", "whisper_model", "facts_path", "agent_running"):
            if key in data:
                setattr(view, key, data[key])
        if "counts" in data:
            view.counts = data["counts"]
        self._sync_control_buttons()

        self._status_label.configure(text=f"{view.state}{' · ' + view.detail if view.detail else ''}")
        self._status_dot.itemconfigure(self._dot, fill=state_color(view.state))
        self._starfield.set_state(view.state)

        self._status_rows["state"].configure(text=view.state + (f" — {view.detail}" if view.detail else ""))
        self._status_rows["tunnel"].configure(text=view.tunnel_url or "not up yet")
        self._pairing_url_var.set(view.tunnel_url or "waiting for the tunnel…")
        self._status_rows["device"].configure(text=view.device or "nothing paired yet")
        self._status_rows["capture"].configure(text=view.capture_backend or "—")
        self._status_rows["models"].configure(text=view.ollama_models or "—")
        if view.counts:
            self._counts_label.configure(
                text=", ".join(f"{value} {name}" for name, value in view.counts.items())
            )

    def _on_pairing(self, data: dict) -> None:
        payload = data.get("payload", "")
        self._view.pairing_payload = payload
        self._draw_qr(payload)
        ttl = data.get("ttl", 0)
        self._qr_hint.configure(
            text=f"Valid for {ttl}s. If it expires, click 'New pairing code'."
            if ttl else "Scan to pair."
        )
        self._starfield.nudge()

    def _on_log(self, data: dict) -> None:
        level = data.get("level", "INFO")
        message = data.get("message", "")
        logger = data.get("logger", "")
        logger = logger.removeprefix("remote_agent.")
        self._append_log(f"{logger}  {message}", level)

    def _on_notify(self, data: dict) -> None:
        self._append_log(data.get("title", ""), "DID")
        self._starfield.nudge(0.8)

    def _append_log(self, line: str, tag: str) -> None:
        self._log_text.configure(state="normal")
        self._log_text.insert("end", line.rstrip() + "\n", tag)
        # Trim from the top so a long session can't grow without bound.
        if int(self._log_text.index("end-1c").split(".")[0]) > MAX_LOG_LINES:
            self._log_text.delete("1.0", f"{MAX_LOG_LINES // 4}.0")
        self._log_text.configure(state="disabled")
        if self._autoscroll.get():
            self._log_text.see("end")

    def _clear_log(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")

    def _on_memory(self, data: dict) -> None:
        rows = data.get("rows", [])
        self._memory_tree.delete(*self._memory_tree.get_children())
        for row in rows:
            provisional = row["status"] != Status.PROMOTED.value
            self._memory_tree.insert(
                "", "end",
                iid=f"{row['kind']}::{row['key']}",
                values=(
                    "recorded" if provisional else "in use",
                    row["kind"], row["subject"], row["value"],
                    row["evidence"], row["sightings"],
                ),
                tags=("provisional" if provisional else "promoted",),
            )

    # ---- actions (all marshalled onto the agent's loop) -----------------------

    def _selected_facts(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for iid in self._memory_tree.selection():
            kind, _, key = iid.partition("::")
            out.append((kind, key))
        return out

    def _refresh_memory(self) -> None:
        self._request("refresh_memory")

    def _forget_selected(self) -> None:
        selected = self._selected_facts()
        if not selected:
            return
        if not messagebox.askyesno(
            APP_NAME, f"Forget {len(selected)} thing(s) Nebula learned?"
        ):
            return
        self._request("forget_facts", facts=selected)

    def _promote_selected(self) -> None:
        selected = self._selected_facts()
        if selected:
            self._request("promote_facts", facts=selected)

    def _repair(self) -> None:
        self._request("new_pairing")

    def _copy_tunnel(self) -> None:
        if not self._view.tunnel_url:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self._view.tunnel_url)
        self._starfield.nudge(0.3)

    def _open_facts_file(self) -> None:
        path = self._view.facts_path or str(facts_module.default_path())
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            if not Path(path).exists():
                facts_module.write_starter(Path(path))
            webbrowser.open(path)
        except Exception:
            log.warning("could not open %s", path, exc_info=True)
            messagebox.showerror(APP_NAME, f"Couldn't open {path}")

    def _toggle_autostart(self) -> None:
        self._request("set_autostart", enabled=bool(self._autostart_var.get()))

    def _toggle_reduced_motion(self) -> None:
        self._reduced_motion = bool(self._reduced_var.get())
        self._starfield.reduced_motion = self._reduced_motion
        self._starfield.stop()
        self._starfield.build()
        self._starfield.start()
        self._request("set_reduced_motion", enabled=self._reduced_motion)

    def _save_settings(self) -> None:
        values = {key: var.get() for key, var in self._settings_vars.items()}
        self._request("save_settings", values=values)
        self._settings_note.configure(
            text="Saved to config.local.toml — restart Nebula to apply."
        )

    def _sync_control_buttons(self) -> None:
        """Enable only what can actually do something right now.

        A Stop button that does nothing because the agent is already stopped teaches
        people that the buttons are unreliable, which then makes the ones that DO work
        untrustworthy too. The tunnel controls need a running agent to act on.
        """
        buttons = getattr(self, "_control_buttons", None)
        if not buttons:
            return
        running = bool(self._view.agent_running)
        for key, button in buttons.items():
            wanted = running if key != "start" else not running
            with contextlib.suppress(tk.TclError):
                button.state(["!disabled"] if wanted else ["disabled"])

    def _request(self, action: str, **payload) -> None:
        """UI -> agent. The handler is registered by `runner.py`; the UI itself holds no
        coroutine, which is what keeps this module free of agent internals."""
        handler = getattr(self, "_action_handler", None)
        if handler is None:
            log.debug("no action handler for %r yet", action)
            return
        handler(action, payload)

    def set_action_handler(self, handler) -> None:
        self._action_handler = handler

    # ---- run -----------------------------------------------------------------

    def run(self) -> None:
        self.root.mainloop()


class _Tooltip:
    """A hover hint for a button.

    Five lifecycle buttons is more than fits comfortably in their labels, and the
    difference between "Restart" (reload everything) and "New tunnel" (keep the agent,
    replace the tunnel) is exactly the sort of thing someone needs to read once. Tk has
    no tooltip widget, so this is the standard borderless `Toplevel` recipe.

    Every Tk call is guarded: a tooltip is a nicety, and a torn-down widget racing a
    scheduled `after` must never be able to raise into the event loop.
    """

    DELAY_MS = 450

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self._widget = widget
        self._text = text
        self._tip: tk.Toplevel | None = None
        self._after: str | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        with contextlib.suppress(tk.TclError):
            self._after = self._widget.after(self.DELAY_MS, self._show)

    def _cancel(self) -> None:
        if self._after is not None:
            with contextlib.suppress(tk.TclError):
                self._widget.after_cancel(self._after)
            self._after = None

    def _show(self) -> None:
        if self._tip is not None:
            return
        try:
            x = self._widget.winfo_rootx()
            y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
            tip = tk.Toplevel(self._widget)
            tip.wm_overrideredirect(True)  # no title bar, no border
            tip.wm_geometry(f"+{x}+{y}")
            tk.Label(
                tip, text=self._text, justify="left", wraplength=280,
                background=PALETTE.panel, foreground=PALETTE.text,
                relief="solid", borderwidth=1, padx=8, pady=5,
            ).pack()
            self._tip = tip
        except tk.TclError:
            self._tip = None

    def _hide(self, _event=None) -> None:
        self._cancel()
        tip, self._tip = self._tip, None
        if tip is not None:
            with contextlib.suppress(tk.TclError):
                tip.destroy()
