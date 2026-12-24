"""Bound expensive media work across platforms on small containers."""
import asyncio
import logging
import os
from pathlib import Path
import signal
import sys

log = logging.getLogger(__name__)
slots = asyncio.Semaphore(max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "1"))))


async def run_extractor(callback, timeout=None):
    # Cancelling a Future cannot stop a running thread. Keep its permit
    # until the underlying work finishes, even when its caller times out.
    await slots.acquire()
    try:
        work = asyncio.get_running_loop().run_in_executor(None, callback)
    except BaseException:
        slots.release()
        raise

    def finished(future):
        slots.release()
        if not future.cancelled():
            future.exception()

    work.add_done_callback(finished)
    return await asyncio.wait_for(asyncio.shield(work), timeout)


def memory_pressure(root=Path("/sys/fs/cgroup")):
    """Return (working set, limit) in MiB, excluding reclaimable file cache."""
    try:
        limit = int((root / "memory.max").read_text())
        used = int((root / "memory.current").read_text())
        stats = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
        return (used - int(stats.get("inactive_file", 0))) // 2**20, limit // 2**20
    except (OSError, ValueError):
        return None


async def run_worker(command, payload, timeout):
    env = os.environ.copy()
    if env.get("LOW_MEMORY_MODE", "1") == "1":
        env.setdefault("NODE_OPTIONS", "--max-old-space-size=48")
    env["MALLOC_ARENA_MAX"] = "2"
    proc = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, env=env,
        start_new_session=os.name == "posix",
    )
    task = asyncio.create_task(proc.communicate(payload))
    peak = 0
    try:
        async with asyncio.timeout(timeout):
            while not task.done():
                sample = memory_pressure() if sys.platform == "linux" else None
                if sample:
                    used, limit = sample
                    peak = max(peak, used)
                    if used >= limit - min(24, limit // 10):
                        raise MemoryError(f"Stopping download at {used}/{limit} MiB")
                await asyncio.wait([task], timeout=0.25)
            await task
            if proc.returncode:
                raise RuntimeError(f"Download worker exited with code {proc.returncode}")
    finally:
        # A solver or ffmpeg may still be running after the worker exits.
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif proc.returncode is None:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await killer.wait()
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        await asyncio.gather(task, return_exceptions=True)
        await proc.wait()
        if peak:
            log.info("Download peak container working set: %s MiB", peak)
