"""Recorder audio tap, a rolling caption window and a local clip cache."""

import asyncio
import base64
import json
import logging
import os
import queue
import re
import threading
import time
from collections import deque
from contextlib import suppress
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve, broadcast
from websockets.exceptions import ConnectionClosed

RECORDINGS = Path("/recordings")
STUDIO = "192.168.4.98:9000"
chunks = queue.Queue(maxsize=64)


def tap(data):
    # Never let captioning stall the MP3 writer.
    with suppress(queue.Full):
        chunks.put_nowait((time.monotonic(), data))


def start():
    threading.Thread(target=asyncio.run, args=(main(),), daemon=True).start()


async def feed(process):
    while True:
        at, data = await asyncio.to_thread(chunks.get, True, 15)
        if time.monotonic() - at < 3:
            process.stdin.write(data)
            await process.stdin.drain()


MODEL = "whisper-large-v3-turbo"
VOCABULARY = (
    "NOAA Weather Radio KIG98, Portland, Oregon. Willamette Valley, Columbia River "
    "Gorge, Cascades, Cape Shoalwater, Cape Falcon, Astoria. Snow level, wind "
    "gusts, seas, swell, ebb current, knots, nautical miles."
)
KEY = os.getenv("STUDIO_WHISPER_KEY", "")
AUTH = {"Authorization": "Bearer " + KEY}
CACHE = RECORDINGS / "transcripts"
SLOT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-0[78]00")
recent = deque(maxlen=10)
viewers = set()
available = set()


def snapshot():
    return json.dumps(
        {"live": [row for row in recent if time.time() - row["at"] < 100]}
    )


async def viewer(ws):
    if ws.request.path != "/captions":
        return await ws.close(1008)
    viewers.add(ws)
    try:
        await ws.send(snapshot())
        async for slot in ws:
            if not isinstance(slot, str) or not SLOT.fullmatch(slot):
                return await ws.close(1008)
            path = CACHE / (slot + ".json")
            if slot in available and path.exists():
                await ws.send(path.read_text())
            else:
                await ws.send(json.dumps({"slot": slot, "segments": None}))
            await asyncio.sleep(0.25)
    except ConnectionClosed:
        pass
    finally:
        viewers.discard(ws)


async def archive():
    CACHE.mkdir(exist_ok=True)
    failed = {}
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        while True:
            try:
                index = json.loads((RECORDINGS / "index.json").read_text())
                slots = [s for s in index if SLOT.fullmatch(s)]
                available.clear()
                available.update(slots)
                for path in CACHE.glob("*.json"):
                    if SLOT.fullmatch(path.stem) and path.stem not in available:
                        path.unlink()
                failed = {
                    k: v
                    for k, v in failed.items()
                    if k in available and v > time.time()
                }
                for slot in slots:
                    target = CACHE / (slot + ".json")
                    source = RECORDINGS / (slot + ".mp3")
                    if slot in failed or (
                        target.exists()
                        and target.stat().st_mtime >= source.stat().st_mtime
                    ):
                        continue
                    try:
                        clip = source.read_bytes()
                        result = await client.post(
                            f"http://{STUDIO}/v1/audio/transcriptions",
                            headers=AUTH,
                            data={
                                "model": MODEL,
                                "language": "en",
                                "beam": "1",
                                "prompt": VOCABULARY,
                                "response_format": "verbose_json",
                            },
                            files={"file": ("clip.mp3", clip)},
                            timeout=180,
                        )
                        if result.status_code == 429:
                            # The shared file API is busy. Leave the newest clip first.
                            await asyncio.sleep(12)
                            break
                        segments = [
                            {"start": round(s["start"], 2), "text": s["text"].strip()}
                            for s in result.raise_for_status().json()["segments"]
                            if s["text"].strip()
                        ]
                        tmp = target.with_suffix(".tmp")
                        tmp.write_text(json.dumps({"slot": slot, "segments": segments}))
                        tmp.replace(target)
                        failed.pop(slot, None)
                    except Exception:
                        failed[slot] = time.time() + 600
                        raise
                    break  # Recheck for a newly completed clip before continuing backfill.
                else:
                    await asyncio.sleep(20)
                await asyncio.sleep(6)
            except Exception:
                logging.exception("Recording transcription failed")
                await asyncio.sleep(10)


async def event(ws, wanted):
    async with asyncio.timeout(25):
        while True:
            message = json.loads(await ws.recv())
            if message["type"] == wanted:
                return message
            if message["type"] == "error" or message["type"].endswith(".failed"):
                raise RuntimeError(message.get("error"))


async def stream(ws):
    await event(ws, "session.created")
    audio = {
        "format": {"type": "audio/pcm", "rate": 24000},
        "turn_detection": None,
        "transcription": {"model": MODEL, "language": "en", "prompt": VOCABULARY},
    }
    await ws.send(
        json.dumps(
            {
                "type": "session.update",
                "session": {"type": "transcription", "audio": {"input": audio}},
            }
        )
    )
    await event(ws, "session.updated")
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        "mp3",
        "-probesize",
        "4096",
        "-analyzeduration",
        "0",
        "-i",
        "pipe:0",
        "-ar",
        "24000",
        "-ac",
        "1",
        "-f",
        "s16le",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    pump = asyncio.create_task(feed(process))
    try:
        while True:
            # Prefer a pause after three seconds. Cap continuous speech at seven.
            for frame in range(1, 71):
                pcm = await asyncio.wait_for(process.stdout.readexactly(4800), 15)
                await ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(pcm).decode(),
                        }
                    )
                )
                if (
                    frame >= 30
                    and sum(map(abs, memoryview(pcm).cast("h"))) < 2400 * 350
                ):
                    break
            ended = time.time()
            await ws.send('{"type":"input_audio_buffer.commit"}')
            result = await event(
                ws, "conversation.item.input_audio_transcription.completed"
            )
            text = result["transcript"].strip()
            if text:
                recent.append({"at": round(ended, 3), "text": text})
                broadcast(viewers, snapshot())
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()


async def live():
    while True:
        try:
            async with connect(
                f"ws://{STUDIO}/v1/realtime?intent=transcription",
                additional_headers=AUTH,
                proxy=None,
            ) as ws:
                await stream(ws)
        except Exception:
            logging.exception("Restarting live captions")
            await asyncio.sleep(5)


async def main():
    async with serve(
        viewer,
        "0.0.0.0",
        8891,
        max_size=64,
        compression=None,
        origins=["https://same.degan.org", "http://192.168.4.250:8190", None],
    ):
        await asyncio.gather(live(), archive())
