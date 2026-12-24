"""Nebula's desktop window — the agent with a face.

    theme.py      the palette and type, shared with the phone's identity
    starfield.py  the animated cosmic background, as a Tk canvas painter
    bridge.py     the thread-safe seam between Tk's loop and the agent's asyncio loop
    app.py        the window itself: status, pairing, memory, activity, settings
    runner.py     starts both loops and routes the actions the UI can request

Nothing in `remote_agent` outside this package imports it, and the agent runs identically
with `--no-gui`. See `app.py`'s docstring for why the toolkit is Tkinter.
"""
