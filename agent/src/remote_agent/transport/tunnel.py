"""Cloudflare Quick Tunnel launcher.

Starts `cloudflared tunnel --url http://localhost:<port>` as a subprocess and extracts the
public `https://<random-words>.trycloudflare.com` URL it prints. This is the rendezvous: the
laptop connects OUT to Cloudflare, Cloudflare routes phone traffic back IN — no public IP,
no port forwarding. Works no matter what network the phone is on (cellular, home/café
Wi-Fi, tethered) and through the laptop's NAT — the two need not share a network.

The URL changes on every restart; that's fine — it's carried in the pairing QR each
session (see security/pairing.py and __main__.py).

Requires the cloudflared binary. In dev, point CLOUDFLARED_PATH at agent/bin/cloudflared(.exe).
The installer bundles it later.

cloudflared's stdout/stderr is noisy and contains other Cloudflare hostnames that are NOT
the tunnel URL — notably `api.trycloudflare.com`, which appears in cloudflared's own
connection-setup/registration log lines, not as the box-drawn "Visit it at" line. Matching
the first bare `https://*.trycloudflare.com` substring picks that up by mistake and hands
the phone a URL that will never resolve to the tunnel. See `extract_tunnel_url` below.

**Tunnel creation itself can fail transiently.** Observed in the wild:
`failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": context
deadline exceeded (Client.Timeout exceeded while awaiting headers)` — cloudflared's very
first request to register the tunnel timing out. This is NOT DNS, a firewall, or antivirus
(confirmed: the endpoint is reachable, TLS handshakes cleanly, consecutive requests during
diagnosis hit different Cloudflare edge datacenters per CF-RAY) — it's route instability
and/or rate limiting from frequent tunnel creation during development. `start_tunnel`
retries the whole attempt (fresh cloudflared process each time) with exponential backoff
rather than failing on the first hiccup, and surfaces cloudflared's *actual* output lines
on failure instead of just a line count.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import socket
import struct
from dataclasses import dataclass, field
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# Any bare `https://...trycloudflare.com...`-shaped substring in a log line — deliberately
# broad (this is just candidate-finding; `extract_tunnel_url` below does the real
# validation). Stops at whitespace or `|` since cloudflared box-draws the URL line as
# `| https://foo.trycloudflare.com |`.
_CANDIDATE_RE = re.compile(r"https://[^\s|]+trycloudflare\.com[^\s|]*")

# Cloudflare subdomains under trycloudflare.com that are never a Quick Tunnel hostname.
# "api" is the one that actually bit us (it shows up in cloudflared's own connection-setup
# log lines); the rest are defensive.
_NON_TUNNEL_SUBDOMAINS = {"api", "www", "dash", "help", "developers", "blog", "status"}

# A genuine Quick Tunnel hostname label is cloudflared's randomly-generated multi-word
# slug (e.g. "alpha-bravo-charlie-delta") — always 2+ lowercase alphanumeric words
# joined by hyphens. Known static subdomains like "api" are always a single word with no
# hyphen, so this structural check alone would reject them even without the blocklist
# above; keep both for defense in depth.
_TUNNEL_LABEL_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")

_TRYCLOUDFLARE_SUFFIX = ".trycloudflare.com"

# The exact failure signature seen in the wild: cloudflared's initial registration POST to
# api.trycloudflare.com timing out. Route instability / rate limiting, not DNS/firewall/AV
# (see module docstring) — when we see this, tell the user so instead of a bare error.
_TRANSIENT_TIMEOUT_MARKERS = (
    "context deadline exceeded",
    "client.timeout exceeded while awaiting headers",
)

_TRANSIENT_TIMEOUT_HINT = (
    "This is usually transient Cloudflare route instability or rate limiting from "
    "frequent tunnel creation. On this machine the reliable fix is SWITCHING WI-FI "
    "NETWORKS (or tethering to a phone) rather than waiting — the limit appears to be "
    "tied to the public IP, so a new address clears it immediately while sitting still "
    "on the same one can stay blocked. Waiting a few minutes sometimes works too. "
    "Use Restart, or Retry now, after switching. If it persists on every network, check "
    "the things that HAVE broken this before here: antivirus HTTPS inspection (Avast "
    "quarantined cloudflared.exe to 0 bytes), and a VPN whose resolver can't see fresh "
    "tunnel hostnames."
)

# What to say when the NAME never resolves, as opposed to the tunnel never registering.
# The previous message asserted this was "not a DNS, firewall, or antivirus problem",
# which was wrong twice over on this very machine: Avast's HTTPS inspection broke the
# tunnel API and truncated cloudflared.exe, and ProtonVPN's resolver could not resolve
# fresh tunnel hostnames at all. Naming the real causes is more useful than ruling them
# out on the agent's behalf.
_DNS_FAILURE_HINT = (
    "The tunnel was created but its hostname never appeared in DNS. Known causes on this "
    "project: a VPN whose DNS resolver can't resolve fresh trycloudflare.com names "
    "(ProtonVPN's 10.2.0.1 did exactly this — try disconnecting it, or check whether "
    "`nslookup <host> 1.1.1.1` succeeds while the agent fails); antivirus HTTPS "
    "inspection interfering with cloudflared; or a network that blocks outbound DNS."
)


def extract_tunnel_url(text: str) -> str | None:
    """Finds and validates a genuine Quick Tunnel URL in a blob of cloudflared output.

    Returns the canonical `https://<hostname>` URL (rebuilt from parsed components, so any
    trailing junk cloudflared's box-drawing characters left attached is discarded) or None
    if nothing in `text` looks like a real tunnel URL. Validates:
      - scheme is https
      - hostname ends in `.trycloudflare.com` (and isn't the bare apex domain)
      - hostname's label is NOT a known non-tunnel subdomain (e.g. "api")
      - hostname's label matches the generated multi-word-slug shape
      - no port, no fragment, no path/query beyond root
    """
    for candidate in _CANDIDATE_RE.findall(text):
        url = _validate_candidate(candidate)
        if url is not None:
            return url
    return None


def _validate_candidate(candidate: str) -> str | None:
    if "#" in candidate:
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None

    if parts.scheme != "https":
        return None

    hostname = parts.hostname  # lower-cased by urlsplit
    if not hostname or not hostname.endswith(_TRYCLOUDFLARE_SUFFIX):
        return None

    label = hostname[: -len(_TRYCLOUDFLARE_SUFFIX)]
    if not label or label in _NON_TUNNEL_SUBDOMAINS:
        return None
    if not _TUNNEL_LABEL_RE.match(label):
        return None

    if parts.port is not None:
        return None
    if parts.path not in ("", "/"):
        return None
    if parts.query:
        return None

    return f"https://{hostname}"


def _looks_like_transient_timeout(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _TRANSIENT_TIMEOUT_MARKERS)


# Public resolvers, queried DIRECTLY over UDP rather than through the OS.
#
# Root-caused on this machine: with ProtonVPN connected, the OS resolver is the VPN's own
# (10.2.0.1) and it would not resolve freshly-minted tunnel hostnames — while `nslookup`,
# which talks to a resolver of its own choosing, answered immediately. The agent therefore
# timed out waiting for a name that was perfectly resolvable, and blamed the tunnel.
#
# Asking 1.1.1.1 and 8.8.8.8 ourselves sidesteps the whole class of problem (a VPN
# resolver, a captive-portal resolver, an ISP resolver with aggressive negative caching)
# with no new dependency: a DNS A query is ~30 lines of struct packing, and pulling in
# dnspython for it would violate the pinned-components rule for no benefit.
_PUBLIC_RESOLVERS = ("1.1.1.1", "8.8.8.8")
_DNS_PORT = 53
_DNS_QUERY_TIMEOUT_S = 3.0

# A short pause before the FIRST query. Asking about a hostname that does not exist yet
# teaches every resolver in the path a negative answer, and some of them cache it for
# longer than this agent is willing to wait. Better to arrive slightly late than to
# poison the lookup and then poll a cached NXDOMAIN.
_FIRST_QUERY_DELAY_S = 2.0


def build_dns_query(hostname: str, query_id: int) -> bytes:
    """A minimal DNS A-record query packet.

    Header is ID / flags / QDCOUNT / ANCOUNT / NSCOUNT / ARCOUNT; flags `0x0100` is
    "standard query, recursion desired". The question is the hostname as length-prefixed
    labels, a zero terminator, then QTYPE=A(1) and QCLASS=IN(1).
    """
    header = struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    question = b"".join(
        bytes([len(label)]) + label.encode("ascii")
        for label in hostname.strip(".").split(".")
        if label
    ) + b"\x00"
    return header + question + struct.pack("!HH", 1, 1)


def dns_answer_count(response: bytes, query_id: int) -> int | None:
    """How many answers `response` carries, or None if it isn't a usable reply to us.

    None covers three different "don't trust this" cases — too short, not our query id,
    or a non-zero RCODE — and the caller treats all of them as "not resolved yet" rather
    than as an error, because during the window this function exists for they are all
    normal.
    """
    if len(response) < 12:
        return None
    reply_id, flags, _qd, answers, _ns, _ar = struct.unpack("!HHHHHH", response[:12])
    if reply_id != query_id:
        return None
    if flags & 0x000F:  # RCODE != NOERROR (NXDOMAIN is 3)
        return None
    return answers


def _resolves_via(resolver: str, hostname: str, timeout: float) -> bool | None:
    """Ask ONE public resolver whether `hostname` has an A record.

    SYNC — called in an executor. Returns True/False for a real answer, or None when the
    resolver could not be reached at all (UDP 53 blocked, no route), which the caller
    must not confuse with "the name doesn't exist".
    """
    query_id = random.randint(0, 0xFFFF)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(build_dns_query(hostname, query_id), (resolver, _DNS_PORT))
            response, _addr = sock.recvfrom(2048)
    except OSError:
        return None
    answers = dns_answer_count(response, query_id)
    if answers is None:
        return False
    return answers > 0


async def _resolvable_anywhere(hostname: str) -> bool:
    """True if the name resolves via a public resolver, or failing that, via the OS.

    Public resolvers are asked first and the OS is the FALLBACK, which is the opposite of
    the obvious ordering and is the fix: the OS resolver is the one that was wrong. It is
    still consulted, because a network that blocks outbound UDP 53 (some corporate
    Wi-Fi, some VPN configurations) leaves it as the only way to ask at all.
    """
    loop = asyncio.get_running_loop()
    reachable_resolver = False
    for resolver in _PUBLIC_RESOLVERS:
        answer = await loop.run_in_executor(
            None, _resolves_via, resolver, hostname, _DNS_QUERY_TIMEOUT_S
        )
        if answer is None:
            continue  # couldn't reach this resolver — try the next
        reachable_resolver = True
        if answer:
            return True

    if reachable_resolver:
        return False  # public DNS was reached and says no. Believe it.

    try:
        await loop.getaddrinfo(hostname, 443)
    except OSError:
        return False
    log.info("public resolvers were unreachable; fell back to the system resolver")
    return True


async def _wait_until_resolvable(
    hostname: str,
    *,
    timeout: float,
    poll_interval: float = 1.0,
) -> None:
    """Polls DNS for `hostname` until it resolves or `timeout` elapses.

    Freshly-minted Cloudflare Quick Tunnel hostnames can take a few seconds to become
    resolvable after cloudflared prints them. Scanning the QR before that happens hands
    the phone a "Failed host lookup" error for no good reason — wait it out here instead.

    Queries public resolvers directly rather than the OS one (see `_PUBLIC_RESOLVERS` for
    the VPN failure this fixes), after a short delay so the first query doesn't teach the
    path a negative answer it will then cache.
    """
    loop = asyncio.get_running_loop()
    await asyncio.sleep(_FIRST_QUERY_DELAY_S)
    deadline = loop.time() + timeout

    while loop.time() < deadline:
        if await _resolvable_anywhere(hostname):
            return
        await asyncio.sleep(poll_interval)

    raise TimeoutError(
        f"Tunnel URL https://{hostname} did not become DNS-resolvable within "
        f"{timeout:.0f}s. {_DNS_FAILURE_HINT}"
    )


class TunnelControl:
    """Lets something outside the retry loop interrupt the wait between attempts.

    The backoff is 4/8/16/32s, which is the right shape when the cause is Cloudflare
    being briefly unhappy and the wrong shape entirely when the user has just fixed the
    problem themselves. The fix that actually works here is switching networks, and
    having done so there is nothing left to wait for — so `retry_now()` collapses the
    remaining wait rather than making them sit through a backoff computed for a
    condition that no longer holds.

    `retry_now()` is safe to call from another thread (the Tk UI thread does), which is
    why it goes through `call_soon_threadsafe` rather than touching the Event directly:
    `asyncio.Event` is not thread-safe, and setting it from outside the loop is exactly
    the kind of race that shows up once a month and never in a test.
    """

    def __init__(self) -> None:
        self._skip = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def retry_now(self) -> None:
        """Skip the rest of the current backoff. Callable from any thread."""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._skip.set)
        else:
            self._skip.set()

    async def wait_backoff(self, seconds: float) -> bool:
        """Sleep for `seconds`. Returns True if `retry_now()` cut it short."""
        self._skip.clear()
        try:
            await asyncio.wait_for(self._skip.wait(), timeout=seconds)
        except TimeoutError:
            return False
        self._skip.clear()
        return True


@dataclass
class Tunnel:
    url: str
    _proc: asyncio.subprocess.Process
    _seen_lines: list[str] = field(default_factory=list, repr=False)

    async def close(self) -> None:
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except TimeoutError:
                self._proc.kill()

    async def wait_closed(self) -> int:
        """Block until cloudflared exits, and return its exit code.

        This is how a network change is noticed. cloudflared holds long-lived QUIC
        connections to Cloudflare's edge; changing Wi-Fi pulls the address out from
        under them and the process gives up and exits. Nothing else in the agent is
        watching for that, which is why the whole process used to die with it.
        """
        return await self._proc.wait()

    @property
    def alive(self) -> bool:
        return self._proc.returncode is None


class _TunnelAttemptFailed(Exception):
    """One attempt (one cloudflared process, start to finish) failed to produce a valid,
    live tunnel URL. Carries the raw output lines cloudflared actually printed so the
    caller can surface them — never just a line count."""

    def __init__(self, message: str, seen_lines: list[str]) -> None:
        super().__init__(message)
        self.seen_lines = seen_lines


async def _attempt_tunnel(
    local_port: int,
    resolved_path: str,
    timeout: float,
) -> tuple[str, asyncio.subprocess.Process, list[str]]:
    """One attempt: spawn cloudflared, read its output until a valid tunnel URL appears
    or `timeout` elapses. Raises `_TunnelAttemptFailed` (with the output seen so far) on
    either cloudflared exiting early or the timeout — never swallows the real cause."""
    proc = await asyncio.create_subprocess_exec(
        resolved_path,
        "tunnel",
        "--url",
        f"http://localhost:{local_port}",
        "--no-autoupdate",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,  # cloudflared prints the URL to stderr
    )

    seen_lines: list[str] = []

    async def _read_url() -> str:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:  # EOF → process died before printing a valid URL
                raise _TunnelAttemptFailed(
                    "cloudflared exited before emitting a valid tunnel URL", seen_lines
                )
            decoded = line.decode(errors="ignore")
            seen_lines.append(decoded)
            url = extract_tunnel_url(decoded)
            if url is not None:
                return url
            # A rejected candidate (e.g. api.trycloudflare.com) is expected noise, not an
            # error — keep reading rather than giving up or, worse, using it anyway.
            if _CANDIDATE_RE.search(decoded):
                log.debug("ignoring non-tunnel trycloudflare.com URL in cloudflared output: %r",
                          decoded.strip())

    try:
        url = await asyncio.wait_for(_read_url(), timeout=timeout)
    except TimeoutError:
        proc.terminate()
        raise _TunnelAttemptFailed(
            f"timed out after {timeout:.0f}s waiting for a valid Cloudflare tunnel URL",
            seen_lines,
        ) from None

    return url, proc, seen_lines


def _log_attempt_failure(attempt: int, retry_attempts: int, error: _TunnelAttemptFailed) -> None:
    log.warning("tunnel attempt %d/%d failed: %s", attempt, retry_attempts, error)
    real_lines = [line.strip() for line in error.seen_lines if line.strip()]
    if real_lines:
        log.warning("cloudflared output from this attempt:")
        for line in real_lines:
            log.warning("  %s", line)
    else:
        log.warning("cloudflared produced no output before failing.")

    haystack = " ".join([str(error), *real_lines])
    if _looks_like_transient_timeout(haystack):
        log.warning(_TRANSIENT_TIMEOUT_HINT)


async def start_tunnel(
    local_port: int,
    cloudflared_path: str = "cloudflared",
    timeout: float = 30.0,
    dns_timeout: float = 90.0,
    retry_attempts: int = 5,
    retry_backoff_base_s: float = 2.0,
    retry_backoff_max_s: float = 30.0,
    control: TunnelControl | None = None,
) -> Tunnel:
    """Launch a Quick Tunnel to http://localhost:<local_port> and return its public URL.

    Retries the whole attempt (a fresh cloudflared process each time) up to
    `retry_attempts` times with exponential backoff (`retry_backoff_base_s * 2**(n-1)`,
    capped at `retry_backoff_max_s`) before giving up — tunnel creation itself can fail
    transiently (route instability / rate limiting; see module docstring), and that's a
    resilience problem, not a configuration one. Each failed attempt's actual cloudflared
    output is logged, never just a line count.

    The returned URL has already been validated (see `extract_tunnel_url`) and confirmed
    DNS-resolvable — callers may print/QR-encode it immediately.

    `control` lets the caller collapse the wait between attempts (`retry_now()`), which
    is what the window's "Retry now" button does. **Cancelling the task running this
    function aborts immediately**, mid-backoff included — that is how Stop is instant
    rather than "instant once the current 32-second sleep finishes".

    Raises RuntimeError if every attempt fails, or TimeoutError if a URL was obtained but
    never became resolvable within `dns_timeout` seconds.
    """
    # asyncio's Windows subprocess creation (CreateProcess) does not reliably resolve a
    # relative path against the cwd the way a shell would — resolve it ourselves so a
    # config-relative "bin/cloudflared.exe" works regardless of platform.
    resolved_path = cloudflared_path
    if os.sep in cloudflared_path or "/" in cloudflared_path:
        resolved_path = os.path.abspath(cloudflared_path)

    # Always present, so the retry loop has one code path. A caller that never calls
    # `retry_now()` gets exactly the old behaviour: `wait_backoff` waits out the timeout.
    if control is None:
        control = TunnelControl()
    control.bind(asyncio.get_running_loop())

    url: str | None = None
    proc: asyncio.subprocess.Process | None = None
    seen_lines: list[str] = []
    last_error: _TunnelAttemptFailed | None = None

    for attempt in range(1, retry_attempts + 1):
        log.info("starting Cloudflare tunnel (attempt %d/%d)...", attempt, retry_attempts)
        try:
            url, proc, seen_lines = await _attempt_tunnel(local_port, resolved_path, timeout)
            break
        except _TunnelAttemptFailed as e:
            last_error = e
            _log_attempt_failure(attempt, retry_attempts, e)
            if attempt < retry_attempts:
                backoff = min(retry_backoff_base_s * (2 ** (attempt - 1)), retry_backoff_max_s)
                log.info("retrying in %.0fs (Retry now skips the wait)...", backoff)
                if await control.wait_backoff(backoff):
                    log.info("skipping the rest of the backoff — retrying immediately")

    if url is None or proc is None:
        raise RuntimeError(
            f"Could not establish a Cloudflare tunnel after {retry_attempts} attempts. "
            f"Last error: {last_error}"
        )

    hostname = urlsplit(url).hostname
    assert hostname is not None  # guaranteed by extract_tunnel_url's validation
    log.info("tunnel URL extracted: %s — waiting for it to become resolvable...", url)
    try:
        await _wait_until_resolvable(hostname, timeout=dns_timeout)
    except TimeoutError:
        proc.terminate()
        raise
    log.info("tunnel is live: %s", url)

    return Tunnel(url=url, _proc=proc, _seen_lines=seen_lines)
