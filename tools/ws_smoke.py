# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""A scripted voice device for proving a server: connect over wss:// with the certificate pin, say hello, press
talk, stream a WAV (16 kHz mono) as mic frames, and report what the server heard, said and sent.

    VOICE_DEVICE_TOKEN=... python tools/ws_smoke.py --server wss://<host>:8776 \
        --pin <sha256> --name voice-mac --wav tests/prompts/capital-of-australia.wav

The token comes from VOICE_DEVICE_TOKEN. Exits 0 when a reply was heard and spoken."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import wave

import aiohttp

from homespeak.voice import protocol
from homespeak.voice.tls import client_ssl


async def run(a) -> int:
    with wave.open(a.wav) as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            sys.exit("the WAV must be 16 kHz mono 16-bit")
        pcm = w.readframes(w.getnframes()) + b"\0" * (protocol.FRAME_BYTES * 75)     # 1.5 s of silence after
    token = os.environ.get("VOICE_DEVICE_TOKEN", "")
    if not token:
        sys.exit("VOICE_DEVICE_TOKEN is not set")
    url = f"{a.server.rstrip('/')}/v1/device?name={a.name}"
    got: dict = {"heard": "", "reply": "", "speaker_frames": 0, "messages": []}
    t0 = time.monotonic()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=client_ssl(a.pin))) as http:
        async with http.ws_connect(url, headers={"Authorization": f"Bearer {token}"}, heartbeat=20) as ws:
            await ws.send_str(protocol.msg("hello", proto=protocol.PROTO, fw="ws-smoke", mute=False,
                                           caps={"wake_words": [], "sounds": [], "generated": [], "speaker": True,
                                                 "aec": False, "display": True}))
            turn = None

            async def stream(turn_no: int) -> None:
                for seq, f in enumerate(protocol.frames(pcm)):
                    await ws.send_bytes(protocol.pack_audio(protocol.KIND_MIC, turn_no, seq & 0xFFFF, f))
                    await asyncio.sleep(protocol.FRAME_MS / 1000)

            streamer = None
            deadline = time.monotonic() + a.timeout
            while time.monotonic() < deadline:
                try:
                    m = await ws.receive(timeout=deadline - time.monotonic())
                except asyncio.TimeoutError:
                    break
                if m.type == aiohttp.WSMsgType.BINARY:
                    got["speaker_frames"] += 1
                    continue
                if m.type != aiohttp.WSMsgType.TEXT:
                    print(f"link closed: {m.type} {m.extra or ''}")
                    break
                d = json.loads(m.data)
                t = d.get("t") or d.get("type")
                got["messages"].append(t)
                if t == "welcome":
                    print(f"welcome after {time.monotonic() - t0:.1f} s: proto {d.get('proto')}")
                    await ws.send_str(protocol.msg("wake", word="push_to_talk", score=1.0, at=0))
                elif t == "turn_start" and turn is None:
                    turn = d["turn"]
                    streamer = asyncio.create_task(stream(turn))
                elif t == "heard" and d.get("final"):
                    got["heard"] = d.get("text", "")
                elif t == "reply" and d.get("text"):
                    got["reply"] = d["text"]
                elif t in ("reply_end", "turn_end", "turn_error"):
                    if t == "turn_error":
                        got["error"] = d
                    if t == "reply_end" or t == "turn_end":
                        await asyncio.sleep(0.5)
                        break
            if streamer:
                streamer.cancel()
            await ws.close()
    print(f"heard: {got['heard']!r}\nreply: {got['reply']!r}\nspeaker frames: {got['speaker_frames']}\n"
          f"messages: {', '.join(dict.fromkeys(got['messages']))}\ntook {time.monotonic() - t0:.1f} s")
    return 0 if got["reply"] and got["speaker_frames"] > 0 and "error" not in got else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", required=True)
    ap.add_argument("--pin", required=True)
    ap.add_argument("--name", default="voice-mac")
    ap.add_argument("--wav", default="tests/prompts/capital-of-australia.wav")
    ap.add_argument("--timeout", type=float, default=45)
    sys.exit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
