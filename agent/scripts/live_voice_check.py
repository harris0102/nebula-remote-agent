"""The fullest live check available without a phone: real WAV audio in over the real
WebSocket protocol, real Whisper, real intent routing, real Windows actions out.

Starts an actual `ControlServer` on a local port, connects a real WebSocket client,
completes a real `pair.hello` handshake, then sends recorded utterances as real binary
voice-audio messages (docs/PROTOCOL.md "Voice audio (binary)") and prints the
`agent.transcript` / `agent.status` / `agent.say` messages that come back.

This is the layer the unit tests deliberately fake, so it is the only thing that proves
transcription, wake-word stripping, intent classification and execution actually line up
on real speech rather than on strings a test wrote.

Run from agent/: `.venv/Scripts/python.exe scripts/live_voice_check.py [--no-launch]`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import websockets
from live_check import InstrumentedController
from shared.protocol.messages import AudioMessageFormat, pack_audio_message

from remote_agent.engine.ollama_client import OllamaClient
from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.store.db import Store
from remote_agent.stt.whisper import Transcriber
from remote_agent.transport.control import ControlServer

PORT = 8791
CORPUS = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "audio" / "bench"

# Recorded utterances covering the previously-failing commands. Names are the fixture
# stems produced by scripts/make_bench_audio.ps1.
UTTERANCES = [
    "open_whatsapp",
    "open_whazzap",
    "open_youtube",
    "open_youtube_on_chrome",
    "volume_200",
    "volume_down_to_20",
    "nebula_scroll_down",
    "spoken_pdf",
    "partial_pdf",
    "open_teams",
    "open_downloads",
]


def envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps(
        {
            "v": 1, "type": type_, "id": str(uuid4()),
            "seq": seq, "ts": int(time.time() * 1000), "session": session, "data": data,
        }
    )


async def collect(ws, timeout: float = 90.0) -> list[dict]:
    """Reads messages until the agent reports it's done (or times out)."""
    messages: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.monotonic())
        except TimeoutError:
            break
        if isinstance(raw, (bytes, bytearray)):
            continue  # a video frame; not what this check is about
        msg = json.loads(raw)
        messages.append(msg)
        if msg["type"] == "agent.say":
            return messages
    return messages


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-launch", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    controller = InstrumentedController(dry_run=args.no_launch)
    store = Store("live_voice_check.sqlite")
    await store.connect()
    pairing = PairingManager(ttl_s=600)

    server = ControlServer(
        port=PORT,
        controller=controller,
        pairing=pairing,
        sessions=SessionManager(store, idle_timeout_s=900),
        store=store,
        transcriber=Transcriber(model_size="tiny", device="cpu", compute_type="int8"),
        ollama=OllamaClient(host="http://127.0.0.1:11434"),
        autostart_video=False,  # this check is about voice, not the frame pump
    )
    await server.start()
    print(f"control server up on ws://127.0.0.1:{PORT}", flush=True)
    print(f"app catalog: {len(controller.app_catalog())} entries\n", flush=True)

    # A real file in the real Downloads folder for the partial-name and spoken-filename
    # cases to resolve against, created only if it isn't already there and removed again
    # afterwards — the check must not depend on, or disturb, what the user happens to
    # have downloaded.
    downloads = Path(controller.resolve_known_folder("downloads"))
    fixtures = [
        downloads / "Software Engineering Assignment 2.pdf",
        downloads / "yum_brands_ESG_sources_validated.pdf",
    ]
    created = [f for f in fixtures if not f.exists()]
    for f in created:
        f.write_bytes(b"%PDF-1.4 live_voice_check fixture")

    secret = pairing.issue_secret()
    failures: list[str] = []

    async with websockets.connect(f"ws://127.0.0.1:{PORT}") as ws:
        await ws.send(
            envelope(
                "pair.hello",
                {"secret": secret, "device_name": "live-voice-check", "pubkey": "pk"},
                seq=0,
            )
        )
        pair_ok = json.loads(await ws.recv())
        assert pair_ok["type"] == "pair.ok", pair_ok
        print(f"paired: capabilities={pair_ok['data']['capabilities']}\n", flush=True)
        print("=" * 78, flush=True)

        for stem in UTTERANCES:
            wav = CORPUS / f"{stem}.wav"
            if not wav.is_file():
                print(f"\n{stem}: MISSING fixture — run scripts/make_bench_audio.ps1")
                failures.append(stem)
                continue

            t0 = time.monotonic()
            await ws.send(
                pack_audio_message(
                    sample_rate=16000, channels=1,
                    format=AudioMessageFormat.WAV_PCM16,
                    audio_bytes=wav.read_bytes(),
                )
            )
            messages = await collect(ws)
            elapsed = time.monotonic() - t0

            transcript = next(
                (m["data"]["text"] for m in messages if m["type"] == "agent.transcript"), None
            )
            said = next(
                (m["data"]["text"] for m in messages if m["type"] == "agent.say"), None
            )
            statuses = [m["data"]["state"] for m in messages if m["type"] == "agent.status"]

            print(f"\n[{stem}]  ({elapsed:.2f}s)", flush=True)
            print(f"   heard : {transcript!r}", flush=True)
            print(f"   said  : {said!r}", flush=True)
            print(f"   status: {' -> '.join(statuses)}", flush=True)
            if said is None:
                failures.append(f"{stem}: no agent.say")
            elif "couldn't find" in said or "didn't catch" in said:
                failures.append(f"{stem}: {said}")
            await asyncio.sleep(0.5)

    print("\n" + "=" * 78, flush=True)
    print(f"shell launches attempted: {len(controller.calls)}", flush=True)
    if controller.failures:
        print("FAILED ShellExecuteEx calls:", flush=True)
        for file, params, _ in controller.failures:
            print(f"  file={file!r} params={params!r}", flush=True)
            failures.append(f"shell launch failed: {file}")
    else:
        print("no failed ShellExecuteEx calls", flush=True)

    await server.stop()
    await store.close()
    for f in created:
        f.unlink(missing_ok=True)
    if failures:
        print(f"\nFAILURES: {failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
