# Security design

Nebula lets a phone control a computer over the internet. If the channel is compromised,
an attacker gets mouse, keyboard, screen and app control. This document describes what the
code does today, and says plainly what it does **not** do yet. To report a problem, see
[`SECURITY.md`](../SECURITY.md) in the repository root.

---

## 1. Threat model

| Asset | Threat | What protects it today |
|---|---|---|
| The laptop | Someone who learns the tunnel address | Nothing is acted on before a valid `pair.hello`; every later message needs a live session token |
| The pairing | A rogue phone pairs itself | Random one-time secret in the QR, 120 s lifetime, burnt on first use |
| The channel | Replay | `seq` must strictly increase; a repeat closes the connection |
| The channel | Eavesdropping on the internet path | TLS from the phone to Cloudflare, and Cloudflare's tunnel to the laptop. **Not end-to-end**, see §2.3 |
| Sensitive actions | A misheard command or a confused model | Safe/sensitive tiers with an approval on the phone (§3) |
| Other people's inboxes | A message or file sent to the wrong person | The approval names the contact and full path, contact matching is stricter than usual, and the send is read back (§3a) |

### What is not protected

- **Cloudflare can see the traffic.** TLS ends at Cloudflare's edge, and there is no
  application-level encryption on top.
- **The local network can reach the port.** The control server listens on all interfaces
  (`0.0.0.0`), not just loopback, so devices on the same network can connect to it directly,
  without TLS. They still have to pair. Block the port in Windows Firewall on networks you
  do not trust.
- **A paired phone has full control.** Mouse, keyboard and text input are "safe" tier and
  never ask. Anyone holding the unlocked, paired phone can do what you can do at the
  keyboard. The tiers protect against mistakes, not against a hostile paired phone.
- **A compromised laptop.** Local data, including the SQLite store, is not encrypted.

---

## 2. Layers

### 2.1 Pairing

The agent generates a random secret and shows it in the QR code together with the tunnel
address. The phone presents it in `pair.hello`. It expires after
`security.pairing_secret_ttl_s` (120 s by default), is compared in constant time, and is
burnt on first successful use.

### 2.2 Identity

`pair.hello` has a `pubkey` field and the store has a column for it, but **no key exchange
is implemented**: the phone sends a placeholder. A phone is identified by the credential it
holds, nothing more.

### 2.2a Reconnect tokens: coming back without a new QR

The QR secret is single-use, so on its own it would force a new scan for every reconnect,
even though a Quick Tunnel keeps its hostname for as long as the agent runs. A successful
pairing therefore also issues a **resume token** (`security/pairing.py`, `ResumeManager`),
which the phone stores with the address and presents as `pair.hello.resume`.

| Property | Why |
|---|---|
| **Never displayed** | Unlike the QR secret, nobody looking at the laptop can read it. |
| **Rotates on every use** | Accepting a token invalidates it, and `pair.ok` returns a new one. A captured token is good for one reconnect at most, and only until the real phone next reconnects. |
| **Dies with the agent** | It is held in memory, never in SQLite. After a restart the tunnel address is gone too, so a durable token would promise a reconnect that cannot happen. |
| **Expires** | `security.resume_token_ttl_s`, 12 hours by default. |

If both credentials fail, the phone gets one `pair.reject` that does not say which was
wrong. A stale resume token does not lock a phone out, because the QR secret is still tried.

A resume token authenticates a *re-pairing*. It is not a session and carries no authority of
its own.

### 2.3 Transport

The phone connects over `wss://` to Cloudflare, and `cloudflared` carries the traffic to the
laptop. Cloudflare terminates TLS, so it is a trusted party here. Encrypting payloads
between phone and agent is on the [roadmap](ROADMAP.md).

### 2.4 Session tokens

`pair.ok` issues a random session token. Every later message must carry it, on the same
connection that paired. It expires after `security.session_idle_timeout_s` (15 minutes)
without traffic. A missing or wrong token closes the connection.

### 2.5 Replay protection

`seq` must be strictly greater than the last one accepted on the connection. Anything else
is answered with an error and the connection is closed.

### 2.6 Input validation

- Every message is validated with pydantic. Malformed or unknown messages get an `error`
  reply and do nothing.
- **Key names come from a fixed vocabulary.** `input.key` accepts one printable character or
  a name in `CANONICAL_KEYS`. Anything else presses nothing. This matters because the input
  backend types an unrecognised name as literal text.
- `input.text` is capped at 4096 characters, and absolute pointer coordinates must be within
  0..1.

### 2.7 Lost phone

Stop the agent (tray menu, or **Stop** on the Status tab). That ends the session, drops
every resume token and closes the tunnel, so the phone has nothing left to reconnect to.
`ResumeManager.revoke_all()` and the `session.revoke` message exist, but **no button is
wired to them yet**.

### 2.8 Kill switch

`control.stop` cancels the running command and stops the screen stream. It is handled ahead
of any work in progress.

---

## 3. Command tiers

| Tier | What is in it | Handling |
|---|---|---|
| **safe** | Mouse, keyboard, text, volume, launching an app, browsing, listing and reading files, opening a file you named, reading the screen, clicking a named control, tags, memory, workflows | Runs directly |
| **sensitive** | Sending a message or file to another person, the **model** choosing a file to open, and any model tool or router action the classifier does not recognise | Needs `agent.confirm`, answered with `agent.confirm_reply {approved: true}` |

The classification lives in `agent/src/remote_agent/security/tiers.py`. It covers protocol
messages, model tool calls and the router's own actions, and anything unlisted counts as
sensitive. There is no tool for deleting files, running shell commands or installing
software.

**The model is treated as untrusted input.** Its output is validated against a JSON schema
and a fixed tool list, then classified by the agent. It can propose an action, but it cannot
approve one. Text it reads from web pages or the screen can still influence what it
*proposes*, which is why the approval is outside its reach.

### 3a. Sending a message is the sharpest case

Every other action affects this machine. A message puts a file or words in front of another
person and cannot be undone, so `send_message` has extra rules:

- **The approval shows the resolved contact and the full file path** as separate labelled
  rows. A wrong name on its own line is easier to catch than one inside a sentence.
- **Contact matching is stricter than app matching.** On this project's scorer "Connor
  Allan" scores 90.0 against "Conor Allen", which would be good enough to launch an app. A
  contact also needs every spoken word to appear in the name, and no other candidate that
  could be confused with it. Otherwise the agent asks.
- **No way to ask means no send.**
- **A saved workflow is not pre-approval.** Workflows store what you said and run it through
  the same router, so a send inside one still asks.
- **The send is verified** by reading the message back from the conversation. If that fails,
  the agent says it could not verify, not that it succeeded.

---

## 4. Rules for contributors

- **No raw endpoints.** Every action enters through the authenticated channel and passes the
  tier check. No debug backdoor, no temporary bypass.
- **The model has no authority.** Execution happens only after the agent's own check.
- **Never log secrets.** Pairing secrets, session tokens and resume tokens stay out of logs.
- **Fail closed.** If a token, `seq` or tier is in doubt, reject.

---

## 5. Not built yet

| Item | Today |
|---|---|
| End-to-end encryption between phone and agent | TLS to Cloudflare only |
| Key exchange and per-device identity | A placeholder field |
| Revoking one phone from the window | Stop the agent |
| Loopback-only listening | Listens on all interfaces |
| Tamper-evident audit log | A plain action log in SQLite |
