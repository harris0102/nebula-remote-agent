"""Tests for transport/tunnel.py — tunnel URL extraction/validation and the
DNS-readiness wait.

Regression coverage for a real bug: on a re-run, the agent handed the phone
`https://api.trycloudflare.com:0#` — a Cloudflare API endpoint that shows up in
cloudflared's own connection-setup log lines — instead of the actual Quick Tunnel
hostname. `SAMPLE_CLOUDFLARED_OUTPUT` below is reconstructed from real cloudflared Quick
Tunnel console output (the box-drawn "Visit it at" block plus the surrounding
registration/connection log lines that mention api.trycloudflare.com) and includes that
exact malformed value.
"""

from __future__ import annotations

import asyncio
import logging
import struct

import pytest

from remote_agent.transport import tunnel
from remote_agent.transport.tunnel import (
    _looks_like_transient_timeout,
    _wait_until_resolvable,
    extract_tunnel_url,
    start_tunnel,
)

# The exact failure signature from the real bug report: cloudflared's initial
# registration POST to api.trycloudflare.com timing out.
TRANSIENT_TIMEOUT_LINE = (
    'failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": '
    "context deadline exceeded (Client.Timeout exceeded while awaiting headers)"
)

REAL_TUNNEL_URL = "https://alpha-bravo-charlie-delta.trycloudflare.com"

# Reconstructed from real cloudflared Quick Tunnel console output: the startup
# registration lines mention api.trycloudflare.com, then the box-drawn block prints the
# actual tunnel hostname, then more connection-registration chatter follows. The debug
# line's `https://api.trycloudflare.com:0#` reproduces the exact bad value from the bug
# report (a metrics/registration address, not a URL meant for humans).
SAMPLE_CLOUDFLARED_OUTPUT = f"""\
2024-05-01T12:00:00Z INF Thank you for trying Cloudflare Tunnel. Doing so, without a Cloudflare account, is a quick way to experiment and try it out. However, be aware that these account-less Tunnels have no uptime guarantee. If you intend to use Tunnels in production you should use a pre-created named tunnel: https://developers.cloudflare.com/cloudflare-one/connections/connect-apps
2024-05-01T12:00:00Z INF Requesting new quick Tunnel on trycloudflare.com...
2024-05-01T12:00:01Z INF Requesting registration for api.trycloudflare.com
2024-05-01T12:00:01Z DBG cloudflared registration endpoint addr=https://api.trycloudflare.com:0#
2024-05-01T12:00:01Z INF Connecting to api.trycloudflare.com
2024-05-01T12:00:02Z INF +--------------------------------------------------------------------------------------------+
2024-05-01T12:00:02Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |
2024-05-01T12:00:02Z INF |  {REAL_TUNNEL_URL}                                    |
2024-05-01T12:00:02Z INF +--------------------------------------------------------------------------------------------+
2024-05-01T12:00:02Z INF Connection registered connIndex=0 connection=abc123 event=0 ip=198.41.200.13 location=SJC protocol=quic
"""


class TestExtractTunnelUrl:
    def test_picks_the_real_tunnel_url_from_full_sample_output(self):
        assert extract_tunnel_url(SAMPLE_CLOUDFLARED_OUTPUT) == REAL_TUNNEL_URL

    def test_rejects_the_api_registration_line_alone(self):
        line = "2024-05-01T12:00:01Z DBG cloudflared registration endpoint addr=https://api.trycloudflare.com:0#"
        assert extract_tunnel_url(line) is None

    def test_rejects_bare_api_subdomain(self):
        assert extract_tunnel_url("https://api.trycloudflare.com") is None

    def test_accepts_bare_real_tunnel_line(self):
        line = f"|  {REAL_TUNNEL_URL}                                    |"
        assert extract_tunnel_url(line) == REAL_TUNNEL_URL

    def test_rejects_url_with_port(self):
        assert extract_tunnel_url("https://alpha-bravo-charlie-delta.trycloudflare.com:0") is None

    def test_rejects_url_with_fragment(self):
        assert extract_tunnel_url("https://alpha-bravo-charlie-delta.trycloudflare.com#frag") is None

    def test_rejects_single_word_label_even_if_not_blocklisted(self):
        # Structural check: a genuine Quick Tunnel label is always multi-word-hyphenated.
        assert extract_tunnel_url("https://randomsingleword.trycloudflare.com") is None

    def test_rejects_other_known_non_tunnel_subdomains(self):
        assert extract_tunnel_url("https://www.trycloudflare.com") is None
        assert extract_tunnel_url("https://dash.trycloudflare.com") is None

    def test_rejects_non_trycloudflare_domain(self):
        assert extract_tunnel_url("https://alpha-bravo-charlie-delta.evil.com") is None

    def test_rejects_http_scheme(self):
        assert extract_tunnel_url("http://alpha-bravo-charlie-delta.trycloudflare.com") is None

    def test_rejects_url_with_path(self):
        assert extract_tunnel_url("https://alpha-bravo-charlie-delta.trycloudflare.com/x") is None

    def test_returns_none_for_output_with_no_url_at_all(self):
        assert extract_tunnel_url("2024-05-01T12:00:00Z INF nothing to see here\n") is None

    def test_finds_real_url_even_when_api_line_comes_after_it(self):
        text = (
            f"INF |  {REAL_TUNNEL_URL}  |\n"
            "DBG addr=https://api.trycloudflare.com:0#\n"
        )
        assert extract_tunnel_url(text) == REAL_TUNNEL_URL


class TestPublicDnsQueries:
    """The packets, checked without a network.

    The resolvability check no longer goes through the OS resolver, because on this
    machine the OS resolver was the bug: with ProtonVPN connected it could not resolve
    fresh tunnel hostnames while `nslookup` could. These pin the query it sends and the
    reply parsing instead.
    """

    def test_the_query_is_a_well_formed_a_record_lookup(self):
        packet = tunnel.build_dns_query("example.com", 0x1234)
        header = packet[:12]
        assert header[:2] == bytes([0x12, 0x34])  # our id, echoed in the reply
        assert header[2:4] == bytes([0x01, 0x00])  # standard query, recursion desired
        assert header[4:6] == bytes([0x00, 0x01])  # exactly one question
        # length-prefixed labels, zero terminator, then QTYPE=A QCLASS=IN
        assert packet[12:] == (
            bytes([7]) + b"example" + bytes([3]) + b"com" + bytes([0])
            + bytes([0, 1, 0, 1])
        )

    def test_a_reply_with_answers_is_counted(self):
        reply = struct.pack("!HHHHHH", 0x1234, 0x8180, 1, 2, 0, 0)
        assert tunnel.dns_answer_count(reply, 0x1234) == 2

    def test_nxdomain_is_not_an_answer(self):
        reply = struct.pack("!HHHHHH", 0x1234, 0x8183, 1, 0, 0, 0)  # RCODE 3
        assert tunnel.dns_answer_count(reply, 0x1234) is None

    def test_a_reply_to_someone_else_is_ignored(self):
        reply = struct.pack("!HHHHHH", 0x9999, 0x8180, 1, 1, 0, 0)
        assert tunnel.dns_answer_count(reply, 0x1234) is None

    def test_a_truncated_reply_is_ignored(self):
        assert tunnel.dns_answer_count(bytes([0x12, 0x34]), 0x1234) is None


class TestWaitUntilResolvable:
    async def test_returns_once_dns_answers(self, monkeypatch):
        calls = {"n": 0}

        def fake_resolves(resolver, hostname, timeout):
            calls["n"] += 1
            return calls["n"] >= 3

        monkeypatch.setattr(tunnel, "_resolves_via", fake_resolves)
        monkeypatch.setattr(tunnel, "_FIRST_QUERY_DELAY_S", 0.0)

        await _wait_until_resolvable("x.trycloudflare.com", timeout=5, poll_interval=0)
        assert calls["n"] == 3

    async def test_raises_timeout_error_if_never_resolvable(self, monkeypatch):
        monkeypatch.setattr(tunnel, "_resolves_via", lambda *a: False)
        monkeypatch.setattr(tunnel, "_FIRST_QUERY_DELAY_S", 0.0)

        with pytest.raises(TimeoutError, match="did not become DNS-resolvable"):
            await _wait_until_resolvable("x.trycloudflare.com", timeout=0.05, poll_interval=0.01)

    async def test_the_timeout_message_names_the_real_causes(self, monkeypatch):
        # The previous message asserted this was "not a DNS, firewall, or antivirus
        # problem" — wrong twice over on this machine (Avast, then ProtonVPN). Naming the
        # things that have actually broken it is more useful than ruling them out.
        monkeypatch.setattr(tunnel, "_resolves_via", lambda *a: False)
        monkeypatch.setattr(tunnel, "_FIRST_QUERY_DELAY_S", 0.0)

        with pytest.raises(TimeoutError) as error:
            await _wait_until_resolvable("x.trycloudflare.com", timeout=0.05, poll_interval=0.01)
        message = str(error.value).lower()
        assert "vpn" in message
        assert "antivirus" in message

    async def test_the_system_resolver_is_the_fallback_when_public_dns_is_blocked(
        self, monkeypatch
    ):
        # A network that blocks outbound UDP 53 leaves the OS resolver as the only way to
        # ask. `None` from a public resolver means "couldn't reach it", which must not be
        # mistaken for "the name doesn't exist".
        monkeypatch.setattr(tunnel, "_resolves_via", lambda *a: None)
        monkeypatch.setattr(tunnel, "_FIRST_QUERY_DELAY_S", 0.0)

        async def fake_getaddrinfo(self, host, port):
            return [(2, 1, 6, "", ("1.2.3.4", 443))]

        monkeypatch.setattr(type(asyncio.get_event_loop()), "getaddrinfo", fake_getaddrinfo)
        await _wait_until_resolvable("x.trycloudflare.com", timeout=2, poll_interval=0)

    async def test_a_public_no_is_believed_without_asking_the_os(self, monkeypatch):
        # If public DNS was REACHED and said no, the OS resolver is not consulted — it is
        # the one that was wrong.
        asked_os = {"n": 0}

        async def fake_getaddrinfo(self, host, port):
            asked_os["n"] += 1
            return [(2, 1, 6, "", ("1.2.3.4", 443))]

        monkeypatch.setattr(tunnel, "_resolves_via", lambda *a: False)
        monkeypatch.setattr(tunnel, "_FIRST_QUERY_DELAY_S", 0.0)
        monkeypatch.setattr(type(asyncio.get_event_loop()), "getaddrinfo", fake_getaddrinfo)

        with pytest.raises(TimeoutError):
            await _wait_until_resolvable("x.trycloudflare.com", timeout=0.05, poll_interval=0.01)
        assert asked_os["n"] == 0


class _FakeStdout:
    def __init__(self, lines: list[bytes], *, repeat_last: bool = False) -> None:
        self._lines = list(lines)
        self._repeat_last = repeat_last

    async def readline(self) -> bytes:
        # A real yield point, so a caller looping on readline() (like start_tunnel's
        # _read_url) doesn't monopolize the event loop and starve asyncio.wait_for's
        # timeout callback — matters for the "never resolves, must time out" test below.
        await asyncio.sleep(0)
        if self._lines:
            return self._lines.pop(0)
        if self._repeat_last:
            return b"INF nothing useful, still running\n"
        return b""


class _FakeProcess:
    def __init__(self, lines: list[bytes], *, repeat_last: bool = False) -> None:
        self.stdout = _FakeStdout(lines, repeat_last=repeat_last)
        self.returncode: int | None = None
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        self.returncode = 0
        return 0


class TestStartTunnel:
    async def test_picks_real_url_and_skips_api_line(self, monkeypatch):
        lines = [line.encode() + b"\n" for line in SAMPLE_CLOUDFLARED_OUTPUT.splitlines()]
        fake_proc = _FakeProcess(lines)

        async def fake_create_subprocess_exec(*args, **kwargs):
            return fake_proc

        monkeypatch.setattr(
            tunnel.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
        )
        # DNS-readiness is exercised separately in TestWaitUntilResolvable; keep this test
        # focused on URL extraction by making the wait a no-op.
        async def fake_wait_until_resolvable(hostname, *, timeout, poll_interval=1.0):
            return None

        monkeypatch.setattr(tunnel, "_wait_until_resolvable", fake_wait_until_resolvable)

        result = await start_tunnel(local_port=8765, cloudflared_path="cloudflared", timeout=5)
        assert result.url == REAL_TUNNEL_URL

    async def test_raises_runtime_error_after_exhausting_all_retries(self, monkeypatch):
        # cloudflared keeps running and keeps printing (the api.trycloudflare.com line,
        # then unrelated chatter) but never emits a genuine tunnel URL before the timeout,
        # on every single attempt.
        bad_only = ["DBG addr=https://api.trycloudflare.com:0#\n"]
        lines = [line.encode() for line in bad_only]
        procs: list[_FakeProcess] = []

        async def fake_create_subprocess_exec(*args, **kwargs):
            proc = _FakeProcess(lines, repeat_last=True)
            procs.append(proc)
            return proc

        monkeypatch.setattr(
            tunnel.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
        )

        with pytest.raises(RuntimeError, match="Could not establish a Cloudflare tunnel"):
            await start_tunnel(
                local_port=8765,
                cloudflared_path="cloudflared",
                timeout=0.1,
                retry_attempts=3,
                retry_backoff_base_s=0,
                retry_backoff_max_s=0,
            )
        # Every attempt got a fresh process, and each was terminated on its own timeout.
        assert len(procs) == 3
        assert all(p.terminated for p in procs)

    async def test_surfaces_actual_cloudflared_output_lines_on_failure(self, monkeypatch, caplog):
        # The exact real-world failure: cloudflared prints its "Thank you..." banner,
        # then the actual failure line, then exits (EOF) — never a URL.
        lines = [
            b"INF Thank you for trying Cloudflare Tunnel.\n",
            b"INF Requesting new quick Tunnel on trycloudflare.com...\n",
            (TRANSIENT_TIMEOUT_LINE + "\n").encode(),
        ]
        fake_proc = _FakeProcess(lines)

        async def fake_create_subprocess_exec(*args, **kwargs):
            return fake_proc

        monkeypatch.setattr(
            tunnel.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
        )


        caplog.set_level(logging.WARNING, logger="remote_agent.transport.tunnel")

        with pytest.raises(RuntimeError):
            await start_tunnel(
                local_port=8765,
                cloudflared_path="cloudflared",
                timeout=5,
                retry_attempts=1,
                retry_backoff_base_s=0,
            )

        logged = "\n".join(caplog.messages)
        # The real failure line must appear verbatim — never just a line count.
        assert TRANSIENT_TIMEOUT_LINE in logged
        assert "saw 3 output lines" not in logged  # the old, swallowed-cause message

    async def test_logs_actionable_hint_on_transient_timeout_signature(self, monkeypatch, caplog):
        lines = [(TRANSIENT_TIMEOUT_LINE + "\n").encode()]
        fake_proc = _FakeProcess(lines)

        async def fake_create_subprocess_exec(*args, **kwargs):
            return fake_proc

        monkeypatch.setattr(
            tunnel.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
        )


        caplog.set_level(logging.WARNING, logger="remote_agent.transport.tunnel")

        with pytest.raises(RuntimeError):
            await start_tunnel(
                local_port=8765,
                cloudflared_path="cloudflared",
                timeout=5,
                retry_attempts=1,
                retry_backoff_base_s=0,
            )

        logged = "\n".join(caplog.messages)
        assert "route instability" in logged or "rate limiting" in logged
        assert "DNS" not in logged.split("route instability")[0]  # hint, not a DNS red herring

    async def test_retries_and_succeeds_after_transient_failures(self, monkeypatch):
        # First two attempts fail (cloudflared exits immediately, as in the real bug);
        # the third succeeds. This is the actual resilience behavior being tested.
        good_lines = [line.encode() + b"\n" for line in SAMPLE_CLOUDFLARED_OUTPUT.splitlines()]
        bad_lines = [(TRANSIENT_TIMEOUT_LINE + "\n").encode()]

        attempts = {"n": 0}

        async def fake_create_subprocess_exec(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return _FakeProcess(list(bad_lines))
            return _FakeProcess(list(good_lines))

        monkeypatch.setattr(
            tunnel.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
        )

        async def fake_wait_until_resolvable(hostname, *, timeout, poll_interval=1.0):
            return None

        monkeypatch.setattr(tunnel, "_wait_until_resolvable", fake_wait_until_resolvable)

        result = await start_tunnel(
            local_port=8765,
            cloudflared_path="cloudflared",
            timeout=1,
            retry_attempts=5,
            retry_backoff_base_s=0,
            retry_backoff_max_s=0,
        )

        assert result.url == REAL_TUNNEL_URL
        assert attempts["n"] == 3


class TestLooksLikeTransientTimeout:
    def test_matches_the_exact_reported_failure_line(self):
        assert _looks_like_transient_timeout(TRANSIENT_TIMEOUT_LINE) is True

    def test_matches_case_insensitively(self):
        assert _looks_like_transient_timeout(TRANSIENT_TIMEOUT_LINE.upper()) is True

    def test_does_not_match_unrelated_failures(self):
        assert _looks_like_transient_timeout("cloudflared: command not found") is False
        assert _looks_like_transient_timeout("connection refused") is False
