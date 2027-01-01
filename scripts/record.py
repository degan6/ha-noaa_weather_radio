"""Archive the live MP3 stream in five-minute Portland calendar slots."""
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import urlopen
from zoneinfo import ZoneInfo

import captions

ZONE = ZoneInfo("America/Los_Angeles")
ROOT = Path("/recordings")


def publish(now):
    cutoff = (now.date() - timedelta(days=2)).isoformat()
    active = now.replace(minute=now.minute // 5 * 5).strftime("%Y-%m-%dT%H-%M%z")
    clips = []
    for clip in sorted(ROOT.glob("*.mp3"), reverse=True):
        if clip.name[:10] < cutoff:
            clip.unlink()
        elif clip.stem != active and clip.stat().st_size:
            clips.append(clip.stem)
    temporary = ROOT / "index.tmp"
    temporary.write_text(json.dumps(clips))
    temporary.replace(ROOT / "index.json")


def record():
    with urlopen("http://icecast:8000/noaa", timeout=15) as stream:
        while True:
            now = datetime.now(ZONE)
            slot = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
            path = ROOT / slot.strftime("%Y-%m-%dT%H-%M%z.mp3")
            publish(now)
            with path.open("ab") as clip:
                while time.time() < slot.timestamp() + 300:
                    chunk = stream.read1(4096)
                    if not chunk:
                        return
                    clip.write(chunk)
                    captions.tap(chunk)


if __name__ == "__main__":
    if os.getenv("STUDIO_WHISPER_KEY"):
        captions.start()
    while True:
        publish(datetime.now(ZONE))
        try:
            record()
        except OSError as error:
            print(error, flush=True)
        time.sleep(3)
