# Security policy

Nebula gives a phone control of a computer, so security reports are taken seriously.

## Reporting a problem

Please do not open a public issue. Use GitHub's private reporting: open the **Security** tab
of this repository and choose **Report a vulnerability**.

Include what an attacker needs to start with, the steps to reproduce, and what they gain. Do
not include real pairing codes, tunnel addresses, contacts or logs with personal data.

Only the latest release is supported. This is a personal project, so there is no guaranteed
response time.

## Threat model in short

The main risk is someone on the internet reaching the laptop's control channel through its
tunnel address. These protections exist today:

- a random pairing secret that works once and expires after 2 minutes
- a reconnect token that changes on every use and is kept only in memory
- a session token on every message, and sequence numbers that must increase
- approval on the phone for sensitive actions, with unknown actions treated as sensitive
- a fixed list of key names and a cap on text length
- a language model that can only propose actions from a fixed list

These gaps are known, so they do not need a report:

- no end-to-end encryption: Cloudflare could read the traffic
- the control port listens on every network interface, not just loopback
- no button to revoke one phone: stopping the agent disconnects it
- a paired phone has full mouse and keyboard control
- the released binaries are not signed

The full design is in [docs/SECURITY.md](docs/SECURITY.md).

## Out of scope

Cloudflare's own service, denial of service, and attacks that need physical access to an
unlocked laptop or phone.
