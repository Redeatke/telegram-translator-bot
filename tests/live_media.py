"""Opt-in live smoke test. Downloads public samples without contacting Telegram."""
import asyncio
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

import bot  # Load the same application dependencies as the service.
import downloaders
from media_limits import memory_pressure, run_worker


async def check(url, download):
    with tempfile.TemporaryDirectory() as directory:
        result = await download(url, directory)
        output = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
            "-of", "json", result["filepath"],
        ])
        info = json.loads(output)
        kinds = {stream["codec_type"] for stream in info["streams"]}
        if not {"video", "audio"} <= kinds or float(info["format"]["duration"]) <= 0:
            raise RuntimeError(f"Invalid media for {url}")
        print(url, info["format"]["duration"], "seconds", flush=True)


async def force_retry(command, payload, timeout):
    opts = json.loads(payload)["opts"]
    if opts.get("extractor_args", {}).get("youtube", {}).get("player_client") == ["tv"]:
        raise RuntimeError("Simulated missing direct stream")
    return await run_worker(command, payload, timeout)


async def main():
    print("Initial working set and limit (MiB)", memory_pressure(), flush=True)
    await check("https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4",
                downloaders.download_generic_media)
    await check("https://youtu.be/jNQXAC9IVRw", downloaders.download_youtube_video)
    # Simulate additional resident memory from an active Telegram session.
    reserve = bytearray(56 * 1024 * 1024)
    print("Loaded working set and limit (MiB)", memory_pressure(), flush=True)
    with tempfile.TemporaryDirectory() as folder, patch.object(downloaders, "run_worker", force_retry):
        cookies = Path(folder) / "empty.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        with patch.object(downloaders, "YOUTUBE_COOKIES_FILE", str(cookies)):
            await check("https://www.youtube.com/shorts/jNQXAC9IVRw", downloaders.download_youtube_video)
    del reserve


if __name__ == "__main__":
    asyncio.run(main())
