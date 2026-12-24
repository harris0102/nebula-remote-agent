"""Sending messages and files through a desktop messaging app, by GUI automation.

WhatsApp has no automation API for personal accounts, so "send this file to Connor" is
driven the way a person would drive it: focus the window, search for the contact, pick the
right one, attach, send. That makes it the most dangerous thing in this system — the
failure mode is not "nothing happens", it is a private file arriving at a stranger — so
the layering here exists to keep the dangerous part small and the deciding part testable.

    base.py       the contract a messaging app implements (open, find contacts, send,
                  verify) — no WhatsApp, no Windows, nothing app-specific
    whatsapp.py   the one implementation, driving WhatsApp Desktop through
                  PlatformController's accessibility layer
    registry.py   spoken app name -> implementation
    flow.py       the ORDER of operations, the confidence rule, and the confirmation
                  gate — app-agnostic, so a second app inherits every safety property
                  by implementing base.py and nothing else

Everything that decides lives in `flow.py`; everything that clicks lives in
`whatsapp.py`. Adding Telegram means writing a second driver, not touching the gate.
"""
