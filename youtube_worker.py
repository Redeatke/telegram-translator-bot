"""One isolated YouTube attempt. Keep the Telegram application out of this process."""
import logging
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Optional


logger = logging.getLogger(__name__)


def download(url, opts):
    import yt_dlp
    import yt_dlp.plugins
    yt_dlp.plugins.load_plugins = lambda *a, **k: None
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        base = Path(ydl.prepare_filename(info)).with_suffix("")
        extensions = [".mp3"] if opts.get("postprocessors") else [".mp4", ".webm", ".mkv"]
        for ext in extensions:
            path = base.with_suffix(ext)
            if path.is_file() and path.stat().st_size:
                return dict(filepath=str(path), title=info.get("title") or "Video",
                            duration=info.get("duration") or 0)
    raise RuntimeError("No completed media file")


# MP3 bitrate for audio downloads (2026-11-25: Red asked for 320 kbps —
# the ~130 kbps raw YouTube stream sounded bad). YouTube's own audio
# streams top out around 160 kbps Opus / 128 kbps AAC, so 320 kbps
# cannot add detail that isn't in the source — but it guarantees a
# genuine MP3 file, which matters because the pytubefix fast path just
# saves YouTube's raw stream with an .mp3 filename and never re-encodes.
MP3_BITRATE_KBPS = 320
# Hard cap on the re-encode step: the whole download already has a
# 300s outer cap, and libmp3lame on a 0.1 vCPU box is slow — a re-encode
# that would blow the budget must fail fast and fall back to the raw
# file instead of failing the whole download.
_MP3_REENCODE_TIMEOUT_SECONDS = 120


def _reencode_to_mp3_320(src_path: str) -> Optional[str]:
    """Re-encode an audio file to a genuine 320 kbps MP3 with ffmpeg.

    Returns the path of the new file, or None when ffmpeg is missing
    or the re-encode fails for any reason — the caller then keeps the
    raw downloaded file, so the send never fails because of the
    re-encode. When a new file is returned the caller owns deleting
    the source file. Runs synchronously: callers run it inside the
    download executor thread, never on the event loop.
    """
    if not src_path or not os.path.exists(src_path):
        return None
    dst_path = os.path.splitext(src_path)[0] + "_320.mp3"
    if os.path.abspath(dst_path) == os.path.abspath(src_path):
        return None
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src_path,
             "-vn", "-threads", "1", "-c:a", "libmp3lame", "-b:a", f"{MP3_BITRATE_KBPS}k",
             dst_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=_MP3_REENCODE_TIMEOUT_SECONDS, check=False,
        )
    except FileNotFoundError:
        logger.warning("ffmpeg not found — sending audio without 320 kbps re-encode")
        return None
    except subprocess.TimeoutExpired:
        logger.warning("ffmpeg 320 kbps re-encode timed out — sending original audio file")
        _remove_quietly(dst_path)
        return None
    except Exception as e:
        logger.warning(f"ffmpeg 320 kbps re-encode failed ({e}) — sending original audio file")
        _remove_quietly(dst_path)
        return None
    if proc.returncode != 0 or not os.path.exists(dst_path) or os.path.getsize(dst_path) == 0:
        logger.warning("ffmpeg 320 kbps re-encode failed — sending original audio file")
        _remove_quietly(dst_path)
        return None
    return dst_path


def _remove_quietly(path: str) -> None:
    """Best-effort file removal, never raising."""
    try:
        os.remove(path)
    except OSError:
        pass


def pytube(url, opts):
    from pytubefix import YouTube as PytubeFixYouTube
    output_dir, filename = os.path.split(opts["outtmpl"].split(".%(ext)s")[0])
    proxy = opts.get("proxy")
    pytube_proxies = {"http": proxy, "https": proxy} if proxy else None
    yt = PytubeFixYouTube(url, proxies=pytube_proxies) if pytube_proxies else PytubeFixYouTube(url)
    if opts.get("postprocessors"):
        audio_streams = yt.streams.filter(only_audio=True)
        stream = None
        if audio_streams:
            orig_candidates = [s for s in audio_streams if getattr(s, 'is_default_audio_track', False)]
            if not orig_candidates:
                orig_candidates = [s for s in audio_streams if 'original' in str(getattr(s, 'audio_track_name_regionalized', '') or '').lower()]
            if not orig_candidates:
                orig_candidates = [s for s in audio_streams if str(getattr(s, 'audio_track_language_id', '') or '').lower().startswith('en')]
            candidates = orig_candidates if orig_candidates else list(audio_streams)
            candidates.sort(key=lambda s: int(str(s.abr or 0).replace('kbps', '') or 0) if str(s.abr or 0).replace('kbps', '').isdigit() else 0, reverse=True)
            stream = candidates[0]
        if stream:
            fp = stream.download(output_path=output_dir, filename=f"{filename}.mp3")
            if os.path.exists(fp) and os.path.getsize(fp) > 0:
                # The raw stream is Opus/AAC merely named .mp3 —
                # re-encode it to a genuine 320 kbps MP3. If the
                # re-encode fails, send the raw file instead.
                encoded = _reencode_to_mp3_320(fp)
                if encoded:
                    _remove_quietly(fp)
                    fp = encoded
                return {
                    'filepath': fp,
                    'title': yt.title or 'Audio',
                    'duration': yt.length or 0,
                }
    else:
        stream = yt.streams.filter(progressive=True, file_extension='mp4').get_highest_resolution() or yt.streams.filter(progressive=True).get_highest_resolution()
        if stream:
            fp = stream.download(output_path=output_dir, filename=f"{filename}.mp4")
            return {
                'filepath': fp,
                'title': yt.title or 'Video',
                'duration': yt.length or 0,
            }
    raise RuntimeError("No playable stream")


if __name__ == "__main__":
    request = json.load(sys.stdin.buffer)
    try:
        engine = pytube if request["pytube"] else download
        result = engine(request["url"], request["opts"])
    except Exception as exc:
        result = {"error": str(exc)[:1000]}
    Path(request["result"]).write_text(json.dumps(result), encoding="utf-8")
