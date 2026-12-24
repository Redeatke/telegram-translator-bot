import asyncio
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import media_limits as limits


class MediaLimitsTest(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_keeps_slot_until_thread_exits(self):
        gate = threading.Event()
        with patch.object(limits, "slots", asyncio.Semaphore(1)):
            try:
                with self.assertRaises(TimeoutError):
                    await limits.run_extractor(lambda: gate.wait(5), 0.05)
                second = asyncio.create_task(limits.run_extractor(lambda: 42))
                await asyncio.sleep(0.05)
                self.assertFalse(second.done())
            finally:
                gate.set()
            self.assertEqual(await asyncio.wait_for(second, 2), 42)

    async def test_timeout_kills_descendants(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "finished"
            child = "import time,sys; time.sleep(1.5); open(sys.argv[1], 'w').close()"
            parent = ("import subprocess,sys,time; "
                      "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); "
                      "open(sys.argv[2]+'.started','w').close(); time.sleep(20)")
            with self.assertRaises(TimeoutError):
                await limits.run_worker([sys.executable, "-c", parent, child, str(marker)], b"", 1)
            self.assertTrue(marker.with_suffix(".started").exists())
            await asyncio.sleep(1.7)
            self.assertFalse(marker.exists())

    async def test_pressure_stops_worker(self):
        with patch.object(limits, "memory_pressure", return_value=(240, 256)), \
             patch.object(sys, "platform", "linux"):
            with self.assertRaises(MemoryError):
                await limits.run_worker([sys.executable, "-c", "import time; time.sleep(10)"], b"", 3)

    def test_reclaimable_cache_does_not_trigger_cutoff(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "memory.current").write_text(str(250 << 20))
            (root / "memory.stat").write_text(f"inactive_file {60 << 20}\n")
            (root / "memory.max").write_text(str(256 << 20))
            self.assertEqual(limits.memory_pressure(root), (190, 256))
            (root / "memory.max").write_text("max")
            self.assertIsNone(limits.memory_pressure(root))

    async def test_retry_uses_fresh_files_and_another_client(self):
        import json
        import downloaders as media
        attempts = []

        async def fake_worker(command, payload, timeout):
            request = json.loads(payload)
            opts = request["opts"]
            attempts.append(opts)
            if len(attempts) == 1:
                Path(opts["outtmpl"].replace("%(ext)s", "mp4.part")).touch()
                raise TimeoutError
            self.assertFalse(list(Path(folder).glob("*.part")))
            Path(request["result"]).write_text('{"filepath":"ok.mp4"}')

        with tempfile.TemporaryDirectory() as folder, patch.object(media, "run_worker", fake_worker), \
             patch.object(media, "YOUTUBE_COOKIES_FILE", __file__), \
             patch.dict("os.environ", LOW_MEMORY_MODE="1"):
            result = await media._download_youtube_local("https://youtu.be/jNQXAC9IVRw", folder)
        self.assertEqual(result["filepath"], "ok.mp4")
        self.assertEqual(attempts[0]["extractor_args"]["youtube"]["player_skip"], ["js"])
        self.assertNotEqual(attempts[0]["extractor_args"], attempts[1]["extractor_args"])
        self.assertEqual(attempts[1]["js_runtimes"], {})
        self.assertNotEqual(attempts[0]["outtmpl"], attempts[1]["outtmpl"])

    async def test_memory_cutoff_skips_retry(self):
        import downloaders as media
        with tempfile.TemporaryDirectory() as folder, patch.object(
                media, "run_worker", side_effect=MemoryError) as worker:
            with self.assertRaises(MemoryError):
                await media._download_youtube_local("https://youtu.be/jNQXAC9IVRw", folder)
            worker.assert_awaited_once()
