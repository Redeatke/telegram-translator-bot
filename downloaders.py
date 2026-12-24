"""
Media Downloaders Module
────────────────────────
Handles extraction, queuing, downloading, and uploading of media from:
- YouTube (direct yt-dlp + residential relay API fallback + pytubefix)
- Twitch clips
- Instagram (photos, reels, carousels)
- Threads (videos, photos)
- TikTok
- Reddit (videos, galleries)
- Generic yt-dlp supported platforms
"""
from __future__ import annotations

import os
import re
import json
import html
import time
import asyncio
import tempfile
import threading
import subprocess
import uuid
from typing import Optional
import ipaddress
import http.cookiejar
from urllib.parse import urljoin, urlparse
import card

import httpx
import yt_dlp
import yt_dlp.plugins
# Disable yt-dlp plugin auto-loading (bgutil spawns deno/node and stalls/OOMs on constrained container CPUs).
yt_dlp.plugins.load_plugins = lambda *a, **k: None
from yt_dlp.extractor.instagram import InstagramBaseIE
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo, InputFile
from telegram.ext import ContextTypes

from config import (
    IS_TERMUX,
    YOUTUBE_COOKIES_FILE,
    INSTAGRAM_COOKIES_FILE,
    LINKEDIN_COOKIES_FILE,
    INSTAGRAM_PROXY,
    get_instagram_proxy,
    INSTAGRAM_MAX_CONCURRENT,
    INSTAGRAM_REQUEST_DELAY,
    YOUTUBE_PROXY,
    get_youtube_proxy,
    YOUTUBE_RELAY_URL,
    LOCAL_BOT_API_URL,
    MAX_UPLOAD_SIZE_MB,
    MAX_VIDEO_DURATION,
    should_skip_message,
    safe_answer_query,
    is_maintenance_active_for_user,
    MAINTENANCE_NOTICE,
    is_downloader_enabled,
    get_download_mode,
    pending_downloads,
    store_pending_download,
    fmt_error,
    fmt_warning,
    classify_media_error,
    send_media_error_dm,
    YOUTUBE_URL_PATTERN,
    TWITCH_CLIP_PATTERN,
    TIKTOK_URL_PATTERN,
    INSTAGRAM_URL_PATTERN,
    INSTAGRAM_SHARE_URL_PATTERN,
    THREADS_URL_PATTERN,
    THREADS_CANONICAL_PATTERN,
    REDDIT_URL_PATTERN,
    LINKEDIN_URL_PATTERN,
    TWITTER_URL_PATTERN,
    media_cache,
    url_media_cache,
    logger,
)
from telethon_downloader import is_telethon_available, upload_media_via_telethon

# Patch Instagram extractor for photo carousels
_orig_ig_extract_product_media = InstagramBaseIE._extract_product_media

def _ig_extract_product_media_with_photos(self, product_media):
    result = _orig_ig_extract_product_media(self, product_media)
    if not result.get('formats'):
        thumbnails = result.get('thumbnails') or []
        if thumbnails:
            best = thumbnails[-1]
            result['formats'] = [{
                'url': best['url'],
                'format_id': 'image',
                'ext': 'jpg',
                'width': best.get('width'),
                'height': best.get('height'),
            }]
    return result

InstagramBaseIE._extract_product_media = _ig_extract_product_media_with_photos


def _media_url(match: re.Match) -> str:
    """Telegram also recognizes bare domains, but HTTP clients need a scheme."""
    url = match.group(0)
    return url if "://" in url else "https://" + url


def sanitize_instagram_url(url: str) -> str:
    """Normalize Instagram post/reel URL to a clean canonical format without tracking queries.

    A /share/<code> link is returned as a normalized share link, never as
    /p/<code>/: the share code is not a post shortcode. Share links must go
    through resolve_instagram_share_link before this flow treats them as a
    post (execute_instagram_download does that).
    """
    if not url:
        return ""
    m = INSTAGRAM_URL_PATTERN.search(url.strip())
    if m:
        shortcode = m.group(1)
        post_type = "reel" if "/reel/" in url.lower() or "/reels/" in url.lower() else "p"
        return f"https://www.instagram.com/{post_type}/{shortcode}/"
    share_url = extract_instagram_share_url(url)
    if share_url:
        return share_url
    return url.split("?")[0].split("#")[0]


def extract_instagram_share_url(value: str) -> Optional[str]:
    """Return the normalized share URL for an instagram.com/share/<code>
    link found in `value`, or None.

    The URL is rebuilt from the captured code on the real instagram.com
    host, so query/tracking params are dropped and a lookalike host in the
    input can never steer the resolver (or curl-x) anywhere else.
    """
    if not value:
        return None
    m = INSTAGRAM_SHARE_URL_PATTERN.search(value.strip())
    if not m:
        return None
    return f"https://www.instagram.com/share/{m.group(1)}/"


def find_instagram_link(text: str) -> Optional[str]:
    """Return the first Instagram post/reel or share link in a message.

    Canonical links come back as matched (execute_instagram_download
    sanitizes them, as before); share links come back normalized via
    extract_instagram_share_url. Profile/explore/login and other
    instagram.com paths are not claimed.
    """
    if not text:
        return None
    canonical = INSTAGRAM_URL_PATTERN.search(text)
    share = INSTAGRAM_SHARE_URL_PATTERN.search(text)
    if canonical and (not share or canonical.start() <= share.start()):
        return canonical.group(0)
    if share:
        return f"https://www.instagram.com/share/{share.group(1)}/"
    return None


# Browser User-Agent for share-link resolution (a real UA avoids bot-check
# walls on the redirect hops, same as the LinkedIn short-link resolver).
_INSTAGRAM_RESOLVE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# First path segments that are never a username in a /<user>/reel/<code>/
# redirect target.
_INSTAGRAM_RESERVED_PATH_SEGMENTS = {
    "accounts", "challenge", "direct", "explore", "reels", "share",
    "stories", "tv", "p", "reel",
}

_INSTAGRAM_CANONICAL_PATH = re.compile(
    r"^/(?:(?P<user>[A-Za-z0-9_.]+)/)?(?P<kind>p|reel|reels|tv)/(?P<code>[A-Za-z0-9_-]+)(?:/|$)",
    re.IGNORECASE,
)


def _instagram_canonical_from_resolved(final_url: str) -> Optional[str]:
    """Validate a share-link redirect target and return the sanitized
    canonical post/reel URL, or None.

    Only instagram.com hosts and /p/, /reel/, /reels/, /tv/ paths (with an
    optional username prefix, which Instagram sometimes redirects to) are
    accepted. Login/challenge pages, profiles, the home feed, another
    /share/ hop, and non-Instagram hosts all return None. The path is
    matched anchored, so a canonical-looking `next=` query param on a
    login wall is never mistaken for a resolved post.
    """
    try:
        parsed = urlparse(final_url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        return None
    m = _INSTAGRAM_CANONICAL_PATH.match(parsed.path or "")
    if not m:
        return None
    user = (m.group("user") or "").lower()
    if user and user in _INSTAGRAM_RESERVED_PATH_SEGMENTS:
        return None
    kind = "reel" if m.group("kind").lower() in ("reel", "reels") else "p"
    return f"https://www.instagram.com/{kind}/{m.group('code')}/"


def _instagram_resolve_cookies():
    """Load INSTAGRAM_COOKIES_FILE as httpx cookies for share-link resolve.

    Mirrors _linkedin_resolve_cookies: with cookies attached, Instagram
    serves the real post redirect instead of a login wall. Returns an
    httpx.Cookies object, or None when no usable cookies file exists.
    Never logs cookie values (only sessionid present/MISSING, like the
    config loader). Never raises.
    """
    path = INSTAGRAM_COOKIES_FILE
    if not path or not os.path.exists(path):
        return None
    try:
        jar = http.cookiejar.MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        names = {c.name for c in jar}
        if not names:
            return None
        logger.info(
            "Instagram cookies attached to share-link resolve "
            f"(sessionid={'present' if 'sessionid' in names else 'MISSING'})."
        )
        return httpx.Cookies(jar)
    except Exception as e:
        logger.warning(
            "Could not load Instagram cookies for share-link resolve: "
            f"{type(e).__name__}"
        )
        return None


# Link-preview crawler User-Agents for share-link resolution. Instagram
# often serves preview crawlers (the fetchers Facebook/Telegram use to
# build link previews) a redirect or an og:url page without a login
# wall, even from datacenter IPs where a browser UA with dead cookies
# gets walled. Tried without cookies, after the cookie attempt.
_INSTAGRAM_CRAWLER_HEADERS = (
    ("facebookexternalhit", {
        "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
        "Accept-Language": "en-US,en;q=0.9",
    }),
    ("TelegramBot", {
        "User-Agent": "TelegramBot (like TwitterBot)",
        "Accept-Language": "en-US,en;q=0.9",
    }),
)

# Embed-fix proxy hosts that may resolve /share/<code> server-side (the
# same hosts fetch_instagram_via_embed_proxy uses for canonical links).
_INSTAGRAM_SHARE_PROXY_HOSTS = ("www.ddinstagram.com", "instagramez.com")

_INSTAGRAM_OG_URL_RE = re.compile(
    r'<meta[^>]+property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\']'
    r'|<meta[^>]+content=["\']([^"\']+)["\'][^>]*property=["\']og:url["\']'
    r'|<link[^>]+rel=["\']canonical["\'][^>]*href=["\']([^"\']+)["\']'
    r'|<link[^>]+href=["\']([^"\']+)["\'][^>]*rel=["\']canonical["\']',
    re.IGNORECASE,
)


def _instagram_canonical_from_html(body: str) -> Optional[str]:
    """Canonical post/reel URL from og:url / canonical tags, or None.

    Preview-crawler responses often carry the real post URL in og:url
    even when the fetch itself does not redirect there. Candidates go
    through the same anchored validation as redirect targets, so a
    login wall's next= param or a non-Instagram og:url never counts.
    """
    if not body:
        return None
    for m in _INSTAGRAM_OG_URL_RE.finditer(body[:200_000]):
        candidate = next((g for g in m.groups() if g), None)
        if candidate:
            canonical = _instagram_canonical_from_resolved(
                html.unescape(candidate.strip())
            )
            if canonical:
                return canonical
    return None


def _instagram_canonical_from_proxy_url(final_url: str) -> Optional[str]:
    """Canonical URL from an embed-proxy redirect target, or None.

    ddinstagram/instagramez mirror the post path (/<kind>/<code>/), so a
    share link they resolve lands on their host with the real shortcode
    in the path; rebuild the instagram.com URL from kind + code. Only
    the two known proxy hosts are accepted.
    """
    try:
        parsed = urlparse(final_url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in _INSTAGRAM_SHARE_PROXY_HOSTS:
        return None
    m = _INSTAGRAM_CANONICAL_PATH.match(parsed.path or "")
    if not m:
        return None
    user = (m.group("user") or "").lower()
    if user and user in _INSTAGRAM_RESERVED_PATH_SEGMENTS:
        return None
    kind = "reel" if m.group("kind").lower() in ("reel", "reels") else "p"
    return f"https://www.instagram.com/{kind}/{m.group('code')}/"


async def _instagram_share_resolve_attempt(
    fetch_url, headers, use_cookies, timeout, head_first, injected_client
) -> Optional[str]:
    """One share-link resolution attempt; canonical URL or None.

    HEAD first when asked (the cookie attempt, matching the original
    resolver), then GET. A response counts when its final URL is a
    canonical post/reel (on instagram.com, or mirrored on an embed
    proxy host), or when its HTML carries a canonical og:url. Never
    raises; never logs cookie values or query parameters.
    """
    own_client = injected_client is None
    client = injected_client
    try:
        if own_client:
            client_kwargs = {
                "timeout": timeout,
                "follow_redirects": True,
                "max_redirects": 5,
                "headers": headers,
            }
            if use_cookies:
                client_kwargs["cookies"] = _instagram_resolve_cookies()
            # The Instagram egress proxy only applies to instagram.com
            # fetches, not to the embed-proxy hosts.
            if (urlparse(fetch_url).hostname or "").endswith("instagram.com"):
                proxy = get_instagram_proxy()
                if proxy:
                    client_kwargs["proxy"] = proxy
            client = httpx.AsyncClient(**client_kwargs)
        if head_first:
            try:
                head_resp = await client.head(fetch_url, headers=headers)
                if 200 <= head_resp.status_code < 400:
                    canonical = _instagram_canonical_from_resolved(
                        str(head_resp.url)
                    )
                    if canonical:
                        return canonical
                    # Non-canonical landing (login wall): fall through
                    # to GET, whose HTML may still carry og:url.
            except Exception:
                pass
        try:
            resp = await client.get(fetch_url, headers=headers)
        except Exception:
            return None
        if not (200 <= resp.status_code < 400):
            return None
        final_url = str(resp.url)
        canonical = _instagram_canonical_from_resolved(final_url)
        if canonical:
            return canonical
        canonical = _instagram_canonical_from_proxy_url(final_url)
        if canonical:
            return canonical
        try:
            body = resp.text
        except Exception:
            body = ""
        return _instagram_canonical_from_html(body)
    except Exception:
        return None
    finally:
        if own_client and client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def resolve_instagram_share_link(url: str, client=None) -> Optional[str]:
    """Resolve an instagram.com/share/<code> link to its canonical URL.

    Attempts, in order, stopping at the first that yields a canonical
    /p/ or /reel/ URL:
      1. Browser UA with INSTAGRAM_COOKIES attached (HEAD, then GET) —
         with a live session Instagram serves the real post redirect.
      2. Link-preview crawler UAs (facebookexternalhit, TelegramBot),
         no cookies — preview fetchers often get the redirect or an
         og:url page without a login wall, so this leg can succeed
         even when the session cookies are dead.
      3. Embed-fix proxies (ddinstagram, instagramez) handed the
         /share/<code> path — they may resolve it server-side and
         redirect to their mirror of the post path.
    Returns the sanitized canonical URL, or None on ANY failure: not a
    share link, network errors, login/challenge walls on every leg,
    private/expired links, non-canonical targets. Never raises. Only
    the normalized share URL, the sanitized canonical URL and the
    winning attempt's label are logged, never query parameters or
    cookie values. `client` is an injectable httpx-like client for
    tests (reused for every attempt, headers passed per request);
    when omitted a real httpx.AsyncClient is created per attempt.
    """
    share_url = extract_instagram_share_url(url or "")
    if not share_url:
        return None
    share_code = share_url.rstrip("/").rsplit("/", 1)[-1]

    # (label, fetch_url, headers, use_cookies, timeout, head_first)
    attempts = [
        ("cookies", share_url, _INSTAGRAM_RESOLVE_HEADERS, True, 10.0, True),
    ]
    for name, headers in _INSTAGRAM_CRAWLER_HEADERS:
        attempts.append(
            (f"crawler:{name}", share_url, headers, False, 6.0, False)
        )
    for host in _INSTAGRAM_SHARE_PROXY_HOSTS:
        attempts.append((
            f"proxy:{host}",
            f"https://{host}/share/{share_code}/",
            _INSTAGRAM_RESOLVE_HEADERS,
            False,
            6.0,
            False,
        ))

    for label, fetch_url, headers, use_cookies, timeout, head_first in attempts:
        canonical = await _instagram_share_resolve_attempt(
            fetch_url, headers, use_cookies, timeout, head_first, client
        )
        if canonical:
            logger.info(
                f"Resolved Instagram share link {share_url} to {canonical} "
                f"via {label}"
            )
            return canonical
    logger.info(
        f"Instagram share link {share_url} did not resolve to a post/reel "
        "(login wall, private/expired link, or non-post redirect; "
        "cookie, crawler and embed-proxy attempts all failed)."
    )
    return None

# ─── Download Safety: SSRF / Path-Traversal / Size Guards ────────────────────
# Direct user-supplied URLs used to be fetched with httpx follow_redirects=True
# and resp.content fully into RAM, with no host, size, or content-type check
# (SSRF to 169.254.169.254/localhost + OOM). Relay filenames were also used
# unsanitized. These helpers are the single place those checks live.

# Cap for direct (non-yt-dlp) downloads, e.g. /gif <url> and relay streams.
MAX_DIRECT_DOWNLOAD_BYTES = max(
    1, int(os.getenv("MAX_DIRECT_DOWNLOAD_MB", "50"))
) * 1024 * 1024

_DIRECT_VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".gif", ".webp", ".m4v")
_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain"}


def is_public_url(url: str) -> bool:
    """True only for http/https URLs to a non-private host.

    Blocks IP-literal private/loopback/link-local/reserved hosts and
    localhost names, and URLs with embedded credentials. Domain names are
    allowed (they are resolved by httpx at connect time); this does not
    fully mitigate DNS rebinding, but it blocks the direct IP-literal SSRF
    cases, which are the ones a chat user can reliably exploit.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower().strip().rstrip(".")
    if not host or host in _BLOCKED_HOSTNAMES:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a domain name — allowed; see docstring
    return bool(ip.is_global)


def safe_relay_filename(filename: str) -> str:
    """Sanitize a filename supplied by the relay (or any remote) for use
    under output_dir. Rejects traversal (../, absolute paths) and strips
    unsafe characters; falls back to a random name if nothing is left."""
    if not filename:
        return f"{uuid.uuid4().hex}.mp4"
    name = os.path.basename(str(filename).replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    if not name or name in (".", ".."):
        return f"{uuid.uuid4().hex}.mp4"
    if "." not in name:
        name += ".mp4"
    return name


def safe_join(output_dir: str, filename: str) -> str:
    """Join filename under output_dir, raising if it would escape that dir."""
    base = os.path.abspath(output_dir)
    target = os.path.abspath(os.path.join(base, filename))
    if os.path.commonpath([base, target]) != base:
        raise ValueError(f"Unsafe filename escapes output directory: {filename!r}")
    return target


async def _fetch_to_file_streaming(
    client, url: str, out_path: str, max_bytes: int,
    allowed_content_types: Optional[tuple] = None,
) -> bool:
    """Stream a URL to disk, aborting (and deleting the partial file) if it
    exceeds max_bytes. Returns False on non-200, wrong content-type, or error.
    """
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return False
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if allowed_content_types and ctype and not ctype.startswith(allowed_content_types):
                logger.warning(f"Rejected download with unexpected content-type {ctype!r} for {url}")
                return False
            total = 0
            with open(out_path, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Download exceeds {max_bytes} bytes")
                    f.write(chunk)
            return total > 0
    except Exception as e:
        logger.warning(f"Streaming download failed for {url}: {e}")
        try:
            if os.path.exists(out_path):
                os.unlink(out_path)
        except OSError:
            pass
        return False


def _generic_match_filter(info) -> Optional[str]:
    """yt-dlp match_filter: reject videos longer than MAX_VIDEO_DURATION
    before they are downloaded."""
    duration = (info or {}).get("duration")
    if duration and duration > MAX_VIDEO_DURATION:
        return f"Video duration {duration}s exceeds {MAX_VIDEO_DURATION}s limit"
    return None


# ─── Instagram Throttling & Rate-Limit Concurrency Guards ─────────────────────

_ig_semaphore: Optional[asyncio.Semaphore] = None
_ig_throttle_lock: Optional[asyncio.Lock] = None
_last_ig_request_time: float = 0.0

def _get_ig_semaphore() -> asyncio.Semaphore:
    global _ig_semaphore
    if _ig_semaphore is None:
        _ig_semaphore = asyncio.Semaphore(INSTAGRAM_MAX_CONCURRENT)
    return _ig_semaphore

def _get_ig_throttle_lock() -> asyncio.Lock:
    global _ig_throttle_lock
    if _ig_throttle_lock is None:
        _ig_throttle_lock = asyncio.Lock()
    return _ig_throttle_lock

async def _wait_for_instagram_slot() -> None:
    """Throttle Instagram requests to avoid hitting rate limits and 429 bans."""
    global _last_ig_request_time
    lock = _get_ig_throttle_lock()
    async with lock:
        now = time.time()
        elapsed = now - _last_ig_request_time
        if elapsed < INSTAGRAM_REQUEST_DELAY:
            delay = INSTAGRAM_REQUEST_DELAY - elapsed
            logger.info(f"Throttling Instagram request: waiting {delay:.2f}s...")
            await asyncio.sleep(delay)
        _last_ig_request_time = time.time()


# ─── URL to Telegram file_id Media Cache Helpers ──────────────────────────────

def get_canonical_media_cache_key(url: str, platform_name: str = "") -> Optional[str]:
    """Generate a stable, query-stripped cache key for media deduplication."""
    if not url:
        return None
    url_str = url.strip()

    # 1. Instagram: extract post/reel shortcode
    ig_match = INSTAGRAM_URL_PATTERN.search(url_str)
    if ig_match:
        return f"fid:ig:{ig_match.group(1)}"

    # 1b. Instagram share link with no canonical URL yet: no cache key.
    # The share code is not a shortcode, and keying the fallback below on
    # the share URL would store/serve media under the share code. Callers
    # resolve share links first, so the canonical shortcode keys the cache.
    if INSTAGRAM_SHARE_URL_PATTERN.search(url_str):
        return None

    # 2. TikTok: extract video or short ID
    tt_match = TIKTOK_URL_PATTERN.search(url_str)
    if tt_match:
        return f"fid:tt:{tt_match.group(1)}"

    # 3. Twitch: extract clip slug
    tw_match = TWITCH_CLIP_PATTERN.search(url_str)
    if tw_match:
        return f"fid:twitch:{tw_match.group(1)}"

    # 4. Twitter/X: extract tweet ID
    x_match = TWITTER_URL_PATTERN.search(url_str)
    if x_match:
        return f"fid:tw:{x_match.group(2)}"

    # 5. Threads: extract post slug
    th_match = THREADS_CANONICAL_PATTERN.search(url_str)
    if th_match:
        return f"fid:threads:{th_match.group(2)}"

    # 6. Fallback (e.g. Reddit or generic): strip query params and trailing slash
    clean = url_str.split("?")[0].split("#")[0].rstrip("/").lower()
    prefix = platform_name.lower().replace(" ", "_") if platform_name else "gen"
    return f"fid:{prefix}:{clean}"


async def send_cached_media(target_message, cached: dict, original_url: str, platform_name: str, status_msg=None) -> bool:
    """Send previously uploaded media using Telegram file_id. Returns True if sent successfully, False otherwise."""
    if not cached or not target_message:
        return False
    try:
        title = cached.get('title') or f"{platform_name} Media"
        uploader = cached.get('uploader') or platform_name
        caption = (
            f"<b>{html.escape(title)}</b>\n"
            f"👤 <i>Source: {html.escape(uploader)}</i>\n\n"
            f"🔗 <a href='{original_url}'>{platform_name} Link</a>"
        )
        if len(caption) > 1024:
            caption = caption[:1020] + "…"

        media_type = cached.get("type", "video")
        if media_type == "video":
            await target_message.reply_video(
                video=cached["file_id"],
                caption=caption,
                parse_mode="HTML",
                duration=cached.get("duration", 0),
                supports_streaming=True,
                reply_to_message_id=target_message.message_id
            )
        elif media_type == "photo":
            await target_message.reply_photo(
                photo=cached["file_id"],
                caption=caption,
                parse_mode="HTML",
                reply_to_message_id=target_message.message_id
            )
        elif media_type == "media_group":
            items = cached.get("items", [])
            if not items:
                return False
            media_group = []
            for i, it in enumerate(items):
                kw = {'caption': caption, 'parse_mode': 'HTML'} if i == 0 else {}
                if it.get("type") == "video":
                    media_group.append(InputMediaVideo(media=it["file_id"], **kw))
                else:
                    media_group.append(InputMediaPhoto(media=it["file_id"], **kw))
            await target_message.reply_media_group(media=media_group, reply_to_message_id=target_message.message_id)
        else:
            return False

        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass
        logger.info(f"Instant cache hit for {platform_name} media: {original_url}")
        return True
    except Exception as e:
        logger.warning(f"Failed to send cached media for {original_url} ({e}); falling back to fresh download.")
        return False


def cache_uploaded_media(cache_key: Optional[str], media_type: str, sent_message_or_list, title: str = "", uploader: str = "", duration: int = 0) -> None:
    """Store Telegram file_id in url_media_cache for instantaneous retrieval in future requests."""
    if not cache_key or not sent_message_or_list:
        return
    try:
        if media_type == "media_group":
            items = []
            msgs = sent_message_or_list if isinstance(sent_message_or_list, list) else [sent_message_or_list]
            for m in msgs:
                if getattr(m, 'video', None) and isinstance(getattr(m.video, 'file_id', None), str):
                    items.append({"type": "video", "file_id": m.video.file_id})
                elif getattr(m, 'photo', None) and isinstance(getattr(m.photo[-1], 'file_id', None), str):
                    items.append({"type": "photo", "file_id": m.photo[-1].file_id})
            if items:
                url_media_cache.set(cache_key, {
                    "type": "media_group",
                    "items": items,
                    "title": title,
                    "uploader": uploader,
                })
        elif media_type == "video":
            msg = sent_message_or_list
            if getattr(msg, 'video', None) and isinstance(getattr(msg.video, 'file_id', None), str):
                url_media_cache.set(cache_key, {
                    "type": "video",
                    "file_id": msg.video.file_id,
                    "title": title,
                    "uploader": uploader,
                    "duration": duration,
                })
        elif media_type == "photo":
            msg = sent_message_or_list
            if getattr(msg, 'photo', None) and isinstance(getattr(msg.photo[-1], 'file_id', None), str):
                url_media_cache.set(cache_key, {
                    "type": "photo",
                    "file_id": msg.photo[-1].file_id,
                    "title": title,
                    "uploader": uploader,
                })
    except Exception as e:
        logger.warning(f"Failed to cache uploaded media for {cache_key}: {e}")


BOT_API_SAFE_BYTES = 49 * 1024 * 1024


async def _send_media_file(
    target_message,
    filepath: str,
    *,
    media_kind: str = "video",
    caption: str = "",
    parse_mode: Optional[str] = "HTML",
    title: str = "",
    duration: int = 0,
    reply_to_message_id: Optional[int] = None,
):
    """Send a video, audio, or photo via Bot API, routing >49MB files through Telethon MTProto when available."""
    file_size = os.path.getsize(filepath)
    use_mtproto = (not LOCAL_BOT_API_URL) and (file_size > BOT_API_SAFE_BYTES) and is_telethon_available()
    is_audio = media_kind == "audio"

    if use_mtproto:
        await upload_media_via_telethon(
            chat_id=target_message.chat_id,
            file_path=filepath,
            caption=caption,
            reply_to_message_id=reply_to_message_id,
            is_audio=is_audio,
            title=title,
            duration=duration,
        )
        return None

    async def _via_bot_api():
        if media_kind == "photo":
            with open(filepath, "rb") as f:
                return await target_message.reply_photo(
                    photo=InputFile(f, filename=os.path.basename(filepath), read_file_handle=False),
                    caption=caption,
                    parse_mode=parse_mode,
                    reply_to_message_id=reply_to_message_id,
                    read_timeout=300,
                    write_timeout=300,
                )
        if is_audio:
            try:
                with open(filepath, "rb") as f:
                    return await target_message.reply_audio(
                        audio=InputFile(f, filename=os.path.basename(filepath), read_file_handle=False),
                        title=title,
                        caption=caption,
                        parse_mode=parse_mode,
                        duration=int(duration) if duration else None,
                        reply_to_message_id=reply_to_message_id,
                        read_timeout=300,
                        write_timeout=300,
                    )
            except Exception as upload_err:
                if any(m in str(upload_err).lower() for m in ("413", "too large", "too big", "entity")):
                    raise
                logger.warning(f"reply_audio failed ({upload_err}), attempting reply_document fallback...")
                with open(filepath, "rb") as f:
                    return await target_message.reply_document(
                        document=InputFile(f, filename=os.path.basename(filepath), read_file_handle=False),
                        caption=caption,
                        parse_mode=parse_mode,
                        reply_to_message_id=reply_to_message_id,
                        read_timeout=300,
                        write_timeout=300,
                    )
        try:
            with open(filepath, "rb") as f:
                return await target_message.reply_video(
                    video=InputFile(f, filename=os.path.basename(filepath), read_file_handle=False),
                    caption=caption,
                    parse_mode=parse_mode,
                    duration=int(duration) if duration else None,
                    supports_streaming=True,
                    reply_to_message_id=reply_to_message_id,
                    read_timeout=300,
                    write_timeout=300,
                )
        except Exception as upload_err:
            if any(m in str(upload_err).lower() for m in ("413", "too large", "too big", "entity")):
                raise
            logger.warning(f"reply_video failed ({upload_err}), attempting reply_document fallback...")
            with open(filepath, "rb") as f:
                return await target_message.reply_document(
                    document=InputFile(f, filename=os.path.basename(filepath), read_file_handle=False),
                    caption=caption,
                    parse_mode=parse_mode,
                    reply_to_message_id=reply_to_message_id,
                    read_timeout=300,
                    write_timeout=300,
                )

    try:
        return await _via_bot_api()
    except Exception as bot_err:
        err_low = str(bot_err).lower()
        if any(m in err_low for m in ("413", "too large", "too big", "entity")) and is_telethon_available():
            logger.warning(f"Bot API hit size limit ({bot_err}); retrying via Telethon MTProto...")
            await upload_media_via_telethon(
                chat_id=target_message.chat_id,
                file_path=filepath,
                caption=caption,
                reply_to_message_id=reply_to_message_id,
                is_audio=is_audio,
                title=title,
                duration=duration,
            )
            return None
        raise

try:
    from pytubefix import YouTube as PytubeFixYouTube
    has_pytubefix = True
except ImportError:
    has_pytubefix = False

async def download_youtube_via_relay(url: str, output_dir: str, quality=1080) -> dict:
    """Download a YouTube video via the home relay API. The relay runs on a
    residential IP and streams the file back to us."""
    relay_auth = os.getenv("RELAY_AUTH", "").strip()
    headers = {"Content-Type": "application/json"}
    if relay_auth:
        headers["Authorization"] = f"Bearer {relay_auth}"

    # ngrok free tier requires this header to skip the browser warning page
    headers["ngrok-skip-browser-warning"] = "true"

    logger.info(f"Requesting YouTube relay download: {url} via {YOUTUBE_RELAY_URL} (quality={quality})")

    async with httpx.AsyncClient(timeout=300) as client:
        # Step 1: Ask the relay to download the video
        resp = await client.post(
            f"{YOUTUBE_RELAY_URL}/download",
            json={"url": url, "quality": quality},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

        if "error" in data:
            raise Exception(f"Relay error: {data['error']}")

        download_path = data["download_url"]
        title = data.get("title", "Video")
        duration = data.get("duration", 0)

        # Validate the relay's download path: it must be a plain path on the
        # relay itself, not a full URL to somewhere else, and not traversal.
        if not isinstance(download_path, str) or not download_path.startswith("/"):
            raise Exception("Relay returned an invalid download path")
        if "://" in download_path or ".." in download_path.split("/"):
            raise Exception("Relay returned an unsafe download path")
        declared_size = data.get("file_size") or 0
        try:
            declared_size = int(declared_size)
        except (TypeError, ValueError):
            declared_size = 0
        _relay_cap = MAX_UPLOAD_SIZE_MB * 1024 * 1024
        if declared_size and declared_size > _relay_cap:
            raise Exception(f"Relay file too large ({declared_size} bytes)")

        # Step 2: Stream the file from the relay to local disk in 128KB chunks (zero RAM overhead)
        logger.info(f"Streaming file from relay: {download_path} ({data.get('file_size', 0)} bytes)")
        local_path = safe_join(output_dir, safe_relay_filename(data.get("filename") or "video.mp4"))

        async with client.stream("GET", f"{YOUTUBE_RELAY_URL}{download_path}", headers=headers) as file_resp:
            file_resp.raise_for_status()
            total = 0
            with open(local_path, "wb") as f:
                async for chunk in file_resp.aiter_bytes(chunk_size=128 * 1024):
                    total += len(chunk)
                    if total > _relay_cap:
                        raise Exception(f"Relay file exceeds {_relay_cap} bytes")
                    f.write(chunk)

        if not os.path.exists(local_path) or os.path.getsize(local_path) == 0:
            raise Exception("Relay returned empty file")

        logger.info(f"Relay download complete: {title} -> {local_path}")
        return {
            "filepath": local_path,
            "title": title,
            "duration": duration,
        }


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
             "-vn", "-c:a", "libmp3lame", "-b:a", f"{MP3_BITRATE_KBPS}k",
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


def _is_youtube_shorts_url(url: str) -> bool:
    """True for youtube.com/shorts/<id> links (not regular watch links)."""
    try:
        return "/shorts/" in urlparse(url).path.lower()
    except Exception:
        return "/shorts/" in str(url).lower()


def _youtube_effective_quality(url: str, quality) -> int:
    """Quality actually requested from yt-dlp.

    Shorts are capped at 480p: at 720p and 1080p the portrait file plus
    the merge does not finish inside the per-strategy timeout on the
    constrained host (0.1 vCPU / 256 MB), and the timed-out thread keeps
    running alongside the pytubefix fallback, which OOM-restarts the bot.
    Live tests 2026-12-20 timed out at both 1080p and 720p.
    """
    try:
        q_val = int(quality)
    except (ValueError, TypeError):
        q_val = 1080
    if _is_youtube_shorts_url(url):
        q_val = min(q_val, 480)
    return q_val


def _youtube_video_format(url: str, q_val: int):
    """(format selector, format_sort) for a video download at q_val.

    The selector carries an explicit height cap so format_sort is not the
    only thing keeping a 1080p request from pulling a taller stream. For
    portrait Shorts the cap is on the long side: 480p means 480x854.
    """
    if q_val > 1080:
        # 4K/2K: allow any video codec (VP9/AV1), YouTube has no AVC there.
        return (
            'bestvideo+bestaudio[format_note*=original][acodec^=mp4a]/'
            'bestvideo+bestaudio/'
            'best',
            [f'res:{q_val}', 'lang:original', 'fps', 'quality'],
        )
    max_height = (q_val * 16 + 8) // 9 if _is_youtube_shorts_url(url) else q_val
    return (
        f'bestvideo[vcodec^=avc][height<={max_height}]+bestaudio[format_note*=original][acodec^=mp4a]/'
        f'bestvideo[vcodec^=avc][height<={max_height}]+bestaudio[acodec^=mp4a]/'
        f'bestvideo[ext=mp4][height<={max_height}]+bestaudio[ext=m4a]/'
        'bestvideo+bestaudio/'
        'best[ext=mp4]/'
        'best',
        [f'res:{q_val}', 'lang:original', 'vcodec:avc', 'acodec:mp4a', 'fps'],
    )


def _youtube_client_opts(use_cookies: bool, cookies_file, q_val: int = 1080,
                         player_clients=None) -> dict:
    """Player-client options for one yt-dlp strategy.

    Do NOT force the android/ios clients: YouTube now requires a PO token
    for those clients (and does not accept account cookies with them), and
    the PO token provider is disabled on this host because it stalls/OOMs
    the 256 MB box. Forcing android/ios is what produced the
    thumbnails-only ("Only images/thumbnails available") failures, fresh
    cookies or not. Omitting player_client lets yt-dlp use its maintained
    default clients; the JS runtimes must be named or those defaults
    shrink and format solving fails.

    Live test 2026-12-20: default clients with no cookies got an explicit
    "Sign in to confirm you're not a bot" from this host's IP, so cookies
    are required here, and default clients with cookies timed out. The tv
    client is tried first with cookies: it historically avoids both the
    bot check and the web client's download throttling. 4K keeps its
    explicit web/tv/android list, since the logged-out defaults may not
    offer 4K formats.
    """
    if player_clients:
        opts = {'extractor_args': {'youtube': {'player_client': list(player_clients)}}}
    elif q_val > 1080 and not use_cookies:
        return {'extractor_args': {'youtube': {'player_client': ['web', 'tv', 'android']}}}
    else:
        opts = {}
    opts['js_runtimes'] = {'deno': {}, 'node': {}}
    if use_cookies and cookies_file and os.path.exists(cookies_file):
        opts['cookiefile'] = cookies_file
    return opts


def _youtube_strategy_plan(cookies_file, q_val: int = 1080) -> tuple:
    """Strategies to run, as (label, client_opts) pairs in order.

    With a cookie file: tv client with cookies first, then yt-dlp's
    default clients with cookies. The no-cookie strategy is dropped when
    cookies exist, since this host's IP is bot-flagged and it only burns
    time failing the sign-in check. Without cookies there is only the
    default-clients attempt. 4K keeps its explicit-client first strategy
    and always runs a second one.
    """
    has_cookies = bool(cookies_file and os.path.exists(cookies_file))
    if q_val > 1080:
        return (
            ('web/tv/android clients, no cookies',
             _youtube_client_opts(False, cookies_file, q_val)),
            ('default clients + cookies',
             _youtube_client_opts(True, cookies_file, q_val)),
        )
    if has_cookies:
        return (
            ('tv client + cookies',
             _youtube_client_opts(True, cookies_file, q_val, player_clients=['tv'])),
            ('default clients + cookies',
             _youtube_client_opts(True, cookies_file, q_val)),
        )
    return (
        ('default clients, no cookies',
         _youtube_client_opts(False, cookies_file, q_val)),
    )


# Per-strategy timeouts in seconds, by strategy position. The first
# (cookie) strategy gets the longest budget; the whole download is still
# capped at 300s by the caller, so later strategies get less.
_YOUTUBE_STRATEGY_TIMEOUTS = (150, 120)


async def _download_youtube_local(url: str, output_dir: str, quality=1080) -> dict:
    """Download a YouTube video directly on the local host with optimized mobile clients."""
    filename = f"{uuid.uuid4().hex}"
    output_template = os.path.join(output_dir, f"{filename}.%(ext)s")

    loop = asyncio.get_running_loop()

    # Adapt resource usage to the environment
    # 2 fragments even off Termux: the production host is 0.1 vCPU / 256 MB,
    # and 4 parallel fragment downloads plus the merge starve each other.
    _concurrent_frags = 2
    _sock_timeout = 15 if IS_TERMUX else 20
    _strategy_timeout = 60 if IS_TERMUX else 120

    def _run_single_strategy(opts, url, strategy_num, timeout=None):
        """Run a single yt-dlp strategy with a hard per-strategy timeout.

        Always logs elapsed time and download-progress milestones, so the
        Northflank logs show whether a slow strategy is stuck extracting,
        downloading (throttled), or merging, without needing YT_DEBUG.
        """
        import concurrent.futures
        budget = timeout or _strategy_timeout
        started = time.monotonic()
        milestones = set()

        def _progress_hook(status):
            if status.get('status') == 'downloading':
                total = status.get('total_bytes') or status.get('total_bytes_estimate')
                done = status.get('downloaded_bytes') or 0
                if total:
                    pct = int(done * 100 / total)
                    for mark in (25, 50, 75):
                        if pct >= mark and mark not in milestones:
                            milestones.add(mark)
                            logger.info(
                                f"yt-dlp strategy {strategy_num} progress {mark}% "
                                f"({done / 1048576:.1f}/{total / 1048576:.1f} MB, "
                                f"{time.monotonic() - started:.0f}s elapsed) for {url}"
                            )
            elif status.get('status') == 'finished':
                logger.info(
                    f"yt-dlp strategy {strategy_num} download finished, "
                    f"post-processing ({time.monotonic() - started:.0f}s elapsed) for {url}"
                )

        opts = dict(opts)
        opts['progress_hooks'] = [_progress_hook]

        def _inner():
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                logger.info(
                    f"yt-dlp strategy {strategy_num} selected format "
                    f"{info.get('format_id')} ext={info.get('ext')} "
                    f"height={info.get('height')} "
                    f"size={(info.get('filesize') or info.get('filesize_approx') or 0) / 1048576:.1f} MB "
                    f"protocol={info.get('protocol')} "
                    f"({time.monotonic() - started:.0f}s elapsed) for {url}"
                )
                filepath = ydl.prepare_filename(info)
                if not os.path.exists(filepath):
                    base = os.path.splitext(filepath)[0]
                    for ext in ['.mp3', '.m4a', '.mp4', '.webm', '.mkv']:
                        if os.path.exists(base + ext):
                            filepath = base + ext
                            break
                if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                    return {
                        'filepath': filepath,
                        'title': info.get('title', 'Video'),
                        'duration': info.get('duration', 0),
                    }
                return None

        # Use a dedicated thread with a non-blocking timeout guard (never wait on a hung thread)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(_inner)
        try:
            res = fut.result(timeout=budget)
            pool.shutdown(wait=False)
            logger.info(
                f"yt-dlp strategy {strategy_num} finished in "
                f"{time.monotonic() - started:.0f}s for {url}"
            )
            return res
        except concurrent.futures.TimeoutError:
            if fut.done() and not fut.exception():
                res = fut.result()
                pool.shutdown(wait=False)
                if res:
                    return res
            pool.shutdown(wait=False, cancel_futures=True)
            logger.warning(f"yt-dlp strategy {strategy_num} timed out after {budget}s for {url}")
            raise Exception(f"Strategy {strategy_num} timed out after {budget}s")
        except Exception:
            pool.shutdown(wait=False, cancel_futures=True)
            logger.info(
                f"yt-dlp strategy {strategy_num} failed after "
                f"{time.monotonic() - started:.0f}s for {url}"
            )
            raise

    def _download():
        logger.info(f"Downloading YouTube media: {url} (quality={quality})...")
        if IS_TERMUX:
            logger.info("Termux environment detected — using lightweight download settings.")

        is_audio = str(quality).lower() in ("audio", "mp3")
        yt_proxy = get_youtube_proxy()
        pytube_proxies = {"http": yt_proxy, "https": yt_proxy} if yt_proxy else None

        # ─── OPTION A: MP3 Audio Download (Dedicated Single Strategy) ───
        if is_audio:
            logger.info(f"Downloading YouTube audio: {url}...")
            # Pytubefix fast audio engine (strictly selects original/default audio track)
            if has_pytubefix:
                try:
                    logger.info(f"Using pytubefix fast audio engine for {url}...")
                    yt = PytubeFixYouTube(url, proxies=pytube_proxies) if pytube_proxies else PytubeFixYouTube(url)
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
                except Exception as pe:
                    logger.warning(f"pytubefix audio engine failed: {pe}, falling back to yt-dlp...")

            def _make_audio_opts(client_opts: dict) -> dict:
                opts = {
                    'outtmpl': output_template,
                    'format': 'bestaudio[format_note*=original]/bestaudio[language=original]/bestaudio[language=en]/bestaudio/best',
                    'format_sort': ['lang:original', 'ext:m4a:10', 'quality'],
                    'http_headers': {'Accept-Language': 'en-US,en;q=0.9'},
                    'source_address': '0.0.0.0',
                    'noplaylist': True,
                    'compat_opts': ['no-plugins'],
                    'postprocessors': [{
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': 'mp3',
                        'preferredquality': '320',
                    }],
                    'concurrent_fragment_downloads': _concurrent_frags,
                    'socket_timeout': _sock_timeout,
                    'retries': 1,
                    'extractor_retries': 0,
                    'quiet': not os.getenv('YT_DEBUG'),
                    'verbose': bool(os.getenv('YT_DEBUG')),
                }
                opts.update(client_opts)
                if yt_proxy:
                    opts['proxy'] = yt_proxy
                return opts

            last_audio_err = None
            for idx, (label, client_opts) in enumerate(
                _youtube_strategy_plan(YOUTUBE_COOKIES_FILE), start=1
            ):
                logger.info(f"YouTube audio strategy {idx}: {label}")
                try:
                    result = _run_single_strategy(
                        _make_audio_opts(client_opts), url, idx,
                        timeout=_YOUTUBE_STRATEGY_TIMEOUTS[min(idx - 1, 1)],
                    )
                    if result:
                        return result
                except Exception as ae:
                    last_audio_err = ae
                    logger.warning(f"yt-dlp audio strategy {idx} failed: {ae}")

            raise Exception(f"Failed to download YouTube audio: {last_audio_err or 'unknown error'}")

        # ─── OPTION B: Video Download (Dedicated Single Strategy) ───
        q_val = _youtube_effective_quality(url, quality)
        if _is_youtube_shorts_url(url) and str(q_val) != str(quality):
            logger.info(f"Shorts quality capped at {q_val}p (requested {quality}) for {url}")

        logger.info(f"Downloading YouTube video ({q_val}p): {url}...")
        fast_format, sort_list = _youtube_video_format(url, q_val)

        def _make_video_opts(client_opts: dict) -> dict:
            opts = {
                'outtmpl': output_template,
                'merge_output_format': 'mp4',
                'format': fast_format,
                'format_sort': sort_list,
                'http_headers': {'Accept-Language': 'en-US,en;q=0.9'},
                'source_address': '0.0.0.0',
                'noplaylist': True,
                'compat_opts': ['no-plugins'],
                'postprocessor_args': {'merger': ['-c:v', 'copy', '-c:a', 'aac']},
                'concurrent_fragment_downloads': _concurrent_frags,
                'socket_timeout': _sock_timeout,
                'retries': 1,
                'extractor_retries': 0,
                'quiet': not os.getenv('YT_DEBUG'),
                'verbose': bool(os.getenv('YT_DEBUG')),
            }
            opts.update(client_opts)
            if yt_proxy:
                opts['proxy'] = yt_proxy
            return opts

        last_err = None
        for idx, (label, client_opts) in enumerate(
            _youtube_strategy_plan(YOUTUBE_COOKIES_FILE, q_val), start=1
        ):
            logger.info(f"YouTube video strategy {idx}: {label} at {q_val}p")
            try:
                result = _run_single_strategy(
                    _make_video_opts(client_opts), url, idx,
                    timeout=_YOUTUBE_STRATEGY_TIMEOUTS[min(idx - 1, 1)],
                )
                if result:
                    return result
            except Exception as e:
                last_err = e
                logger.warning(f"yt-dlp video strategy {idx} failed: {e}")

        # Fallback to pytubefix for video (progressive only to ensure sound)
        if has_pytubefix:
            try:
                logger.info(f"Trying pytubefix video fallback for {url}...")
                yt = PytubeFixYouTube(url, proxies=pytube_proxies) if pytube_proxies else PytubeFixYouTube(url)
                stream = yt.streams.filter(progressive=True, file_extension='mp4').get_highest_resolution() or yt.streams.filter(progressive=True).get_highest_resolution()
                if stream:
                    fp = stream.download(output_path=output_dir, filename=f"{filename}.mp4")
                    return {
                        'filepath': fp,
                        'title': yt.title or 'Video',
                        'duration': yt.length or 0,
                    }
            except Exception as pe:
                logger.warning(f"pytubefix video fallback failed: {pe}")
                if not last_err:
                    last_err = pe

        raise Exception(str(last_err) if last_err else "Failed to download YouTube video after trying available engines.")

    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _download),
            timeout=300  # 5 minute hard cap on any single download
        )
    except asyncio.TimeoutError:
        raise Exception("YouTube download timed out after 5 minutes.")


async def download_youtube_video(url: str, output_dir: str, quality=1080) -> dict:
    """Download a YouTube video. Tries high-speed direct download on the hosting server first;
    falls back to residential home relay if blocked."""
    # Step 1: Direct fast download on host server (e.g. Northflank 1Gbps connection)
    try:
        logger.info(f"Attempting high-speed direct YouTube download on host: {url} (quality={quality})")
        return await _download_youtube_local(url, output_dir, quality=quality)
    except Exception as direct_err:
        logger.warning(f"Direct download attempt failed ({direct_err}).")

        # Step 2: Fallback to residential relay (Termux / Home PC) if configured
        if YOUTUBE_RELAY_URL:
            try:
                logger.info(f"Falling back to home relay: {url} via {YOUTUBE_RELAY_URL}")
                return await download_youtube_via_relay(url, output_dir, quality)
            except Exception as relay_err:
                logger.error(f"Home relay fallback also failed: {relay_err}")
                raise Exception(f"Download failed directly ({direct_err}) and via relay ({relay_err})")

        raise direct_err


# Download queue manager: limits concurrent heavy downloads to prevent server overload
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
_download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
_queued_downloads_count = 0
_active_yt_downloads = set()
_active_yt_downloads_lock = threading.Lock()


async def _safe_edit_status(status_msg, text: str) -> None:
    """Edit a status message, never raising.

    A failed edit must not turn a user-facing failure into a silent
    one (2026-11-24 live bug: unguarded edits in the failure branches
    could raise — e.g. status_msg None, or the message deleted — and
    the user was left stuck at "Looking for…" with no error).
    """
    if status_msg is None:
        return
    try:
        await status_msg.edit_text(text)
    except Exception:
        pass


async def execute_youtube_download(target_message, yt_url: str, context: ContextTypes.DEFAULT_TYPE, status_msg=None, quality=1080) -> None:
    """Execute download and upload for YouTube video or audio with queue management and memory streaming."""
    global _queued_downloads_count
    is_audio = str(quality).lower() in ("audio", "mp3")
    if is_audio:
        label = "audio (MP3)"
    elif str(quality) in ("2160", "4k", "4K"):
        label = "4K video"
    else:
        label = f"{quality}p"
    key = (target_message.chat_id, yt_url, str(quality))

    # Check-then-add must be atomic: with concurrent_updates=True two
    # handlers could both see the key as absent and start duplicate downloads.
    with _active_yt_downloads_lock:
        _duplicate = key in _active_yt_downloads
        if not _duplicate:
            _active_yt_downloads.add(key)
    if _duplicate:
        # Tell the user instead of returning silently (2026-11-24
        # live bug: a second /song resolving to the same YouTube URL
        # died here with no message while its status stayed
        # "Looking for…" forever).
        _dup_text = f"⏳ This {label} is already being fetched — one moment…"
        if status_msg is not None:
            await _safe_edit_status(status_msg, _dup_text)
        else:
            try:
                await target_message.reply_text(_dup_text)
            except Exception:
                pass
        return

    try:
        # If all download slots are currently occupied, notify user of queue position
        if _download_semaphore.locked():
            _queued_downloads_count += 1
            pos = _queued_downloads_count
            q_text = f"⏳ In download queue (position #{pos}). Waiting for other downloads to finish..."
            if not status_msg:
                status_msg = await target_message.reply_text(q_text)
            else:
                try:
                    await status_msg.edit_text(q_text)
                except Exception:
                    pass

        async with _download_semaphore:
            if _queued_downloads_count > 0:
                _queued_downloads_count = max(0, _queued_downloads_count - 1)

            if not status_msg:
                status_msg = await target_message.reply_text(f"⏳ Downloading YouTube {label}...")
            else:
                try:
                    await status_msg.edit_text(f"⏳ Downloading YouTube {label}...")
                except Exception:
                    pass

            with tempfile.TemporaryDirectory() as tmp_dir:
                result = await download_youtube_video(yt_url, tmp_dir, quality=quality)
                filepath = result['filepath']
                title = result['title']
                duration = result.get('duration', 0)

                # Check duration limit (30 mins = 1800s)
                if duration and duration > MAX_VIDEO_DURATION:
                    mins = duration // 60
                    secs = duration % 60
                    await _safe_edit_status(
                        status_msg,
                        fmt_warning(f"Media is too long ({mins}m {secs}s). Max allowed duration is 30 minutes.")
                    )
                    return

                # Check file size limit (Standard Telegram limit: 50 MB, Local Bot API / Telethon: up to 2000 MB)
                file_size = os.path.getsize(filepath)
                mb_size = file_size / (1024 * 1024)
                max_bytes = MAX_UPLOAD_SIZE_MB * 1024 * 1024

                # Fallback Step 1: If 4K exceeds size limit, fall back to 1080p
                if file_size > max_bytes and not is_audio and str(quality) in ("2160", "4k", "4K"):
                    logger.info(f"4K YouTube file ({mb_size:.1f} MB) exceeded {MAX_UPLOAD_SIZE_MB} MB limit; falling back to 1080p for {yt_url}")
                    try:
                        await status_msg.edit_text(f"⚠️ 4K exceeded {MAX_UPLOAD_SIZE_MB} MB — retrying at 1080p...")
                    except Exception:
                        pass
                    result = await download_youtube_video(yt_url, tmp_dir, quality=1080)
                    filepath = result['filepath']
                    title = result['title']
                    duration = result.get('duration', 0)
                    file_size = os.path.getsize(filepath)
                    mb_size = file_size / (1024 * 1024)

                # Fallback Step 2: If 1080p exceeds size limit, fall back to 720p
                if file_size > max_bytes and not is_audio and str(quality) in ("1080", "2160", "4k", "4K"):
                    logger.info(f"1080p YouTube file ({mb_size:.1f} MB) exceeded {MAX_UPLOAD_SIZE_MB} MB limit; falling back to 720p for {yt_url}")
                    try:
                        await status_msg.edit_text(f"⚠️ 1080p exceeded {MAX_UPLOAD_SIZE_MB} MB — retrying at 720p...")
                    except Exception:
                        pass
                    result = await download_youtube_video(yt_url, tmp_dir, quality=720)
                    filepath = result['filepath']
                    title = result['title']
                    duration = result.get('duration', 0)
                    file_size = os.path.getsize(filepath)
                    mb_size = file_size / (1024 * 1024)

                if file_size > max_bytes:
                    await _safe_edit_status(
                        status_msg,
                        fmt_warning(f"File is too large for Telegram ({mb_size:.1f} MB). Max limit is {MAX_UPLOAD_SIZE_MB} MB.")
                    )
                    return

                upload_note = " (large file, may take a moment)" if mb_size > 40 else ""
                await _safe_edit_status(status_msg, f"📤 Uploading to Telegram ({mb_size:.1f} MB){upload_note}...")

                if is_audio:
                    await context.bot.send_chat_action(
                        chat_id=target_message.chat_id, action="upload_document"
                    )
                    await _send_media_file(
                        target_message,
                        filepath,
                        media_kind="audio",
                        caption=f"🎵 {html.escape(title)}",
                        parse_mode="HTML",
                        title=title,
                        duration=int(duration) if duration else 0,
                    )
                else:
                    await context.bot.send_chat_action(
                        chat_id=target_message.chat_id, action="upload_video"
                    )
                    await _send_media_file(
                        target_message,
                        filepath,
                        media_kind="video",
                        caption=f"📹 {html.escape(title)}",
                        parse_mode="HTML",
                        title=title,
                        duration=int(duration) if duration else 0,
                    )

                try:
                    await status_msg.delete()
                except Exception:
                    pass

                logger.info(f"YouTube {'audio' if is_audio else 'video'} sent successfully: {title}")

    except yt_dlp.utils.DownloadError as e:
        error_str = str(e)
        logger.error(f"YouTube DownloadError for {yt_url}: {error_str}")
        error_lower = error_str.lower()
        # Every branch edits via the safe helper: an unguarded edit
        # here could itself raise (status deleted / None) and the user
        # would be left with a stuck status and no error at all.
        if 'is a live stream' in error_lower or 'live stream' in error_lower or 'is live' in error_lower:
            await _safe_edit_status(status_msg, fmt_warning("This is an active live stream and cannot be downloaded until it ends."))
        elif '429' in error_lower or 'too many requests' in error_lower:
            await _safe_edit_status(status_msg, fmt_warning("YouTube is temporarily rate-limiting requests. Please try again in a moment."))
        elif 'sign in to confirm' in error_lower or 'not a bot' in error_lower:
            await _safe_edit_status(status_msg, fmt_warning("YouTube blocked this server's request (bot verification required)."))
        elif 'private' in error_lower or 'unavailable' in error_lower:
            await _safe_edit_status(status_msg, fmt_error("This video is private or unavailable."))
        elif 'age' in error_lower:
            await _safe_edit_status(status_msg, fmt_error("This video is age-restricted and cannot be downloaded."))
        else:
            await _safe_edit_status(status_msg, fmt_error("Couldn't download this video."))
        await send_media_error_dm(context, target_message, yt_url, "YouTube", error_str)
    except Exception as e:
        error_str = str(e)
        logger.error(f"YouTube download failed for {yt_url}: {type(e).__name__}: {e}")
        error_lower = error_str.lower()
        if 'too large' in error_lower or '413' in error_lower or 'file is too big' in error_lower:
            try:
                await status_msg.edit_text(fmt_warning("This file exceeds Telegram's upload limits for this server."))
            except Exception:
                pass
        elif 'sign in to confirm' in error_lower or 'not a bot' in error_lower:
            try:
                await status_msg.edit_text(fmt_warning("YouTube blocked this server's request (bot verification required)."))
            except Exception:
                pass
        elif 'timed out' in error_lower:
            try:
                await status_msg.edit_text(fmt_warning("The request or upload timed out. Please try again."))
            except Exception:
                pass
        else:
            try:
                await status_msg.edit_text(fmt_error("Something went wrong processing this video."))
            except Exception:
                pass
        await send_media_error_dm(context, target_message, yt_url, "YouTube", error_str)
    finally:
        with _active_yt_downloads_lock:
            _active_yt_downloads.discard(key)


async def is_youtube_live(url: str) -> bool:
    """Check whether a YouTube URL is a currently-active live stream via a plain page fetch (fast, no yt-dlp/GetPOT involved)."""
    try:
        yt_proxy = get_youtube_proxy()
        client_kwargs = {"timeout": 8.0, "follow_redirects": True}
        if yt_proxy:
            client_kwargs["proxy"] = yt_proxy
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept-Language": "en-US"},
            )
            if resp.status_code == 200:
                return '"isLive":true' in resp.text
    except Exception as e:
        logger.warning(f"Failed to check live status for {url}: {e}")
    return False


async def handle_youtube_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect YouTube links in messages."""
    if not update.message or not update.message.text:
        return

    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML")
        return

    text = update.message.text.strip()
    match = YOUTUBE_URL_PATTERN.search(text)
    if not match:
        return

    if should_skip_message(update.message):
        return

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "youtube"):
        return

    yt_url = _media_url(match)
    logger.info(f"YouTube URL detected: {yt_url}")

    # If it's a Short, download directly without button
    if "/shorts/" in yt_url.lower():
        await execute_youtube_download(update.message, yt_url, context)
        return

    # Live streams can't be downloaded — ignore the link entirely rather than
    # showing a prompt that will just fail once clicked.
    if await is_youtube_live(yt_url):
        logger.info(f"Ignoring live YouTube stream: {yt_url}")
        return

    # For standard videos, offer quality choices + MP3 (4K, 1080p, 720p)
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⬇️ 4K", callback_data=f"ytdl:2160:{yt_url}"),
            InlineKeyboardButton("⬇️ 1080p", callback_data=f"ytdl:1080:{yt_url}"),
            InlineKeyboardButton("⬇️ 720p", callback_data=f"ytdl:720:{yt_url}"),
            InlineKeyboardButton("🎵 MP3", callback_data=f"ytdl:audio:{yt_url}"),
        ]
    ])

    caption = (
        f"📹 <b>YouTube Link Detected</b>\n"
        f"🔗 {yt_url}\n\n"
        f"<i>Choose a format to download:</i>"
    )

    thumbnail_url = None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get("https://www.youtube.com/oembed", params={"url": yt_url, "format": "json"})
            if resp.status_code == 200:
                thumbnail_url = resp.json().get("thumbnail_url")
    except Exception as e:
        logger.warning(f"Failed to fetch YouTube oEmbed thumbnail for {yt_url}: {e}")

    if thumbnail_url:
        try:
            await update.message.reply_photo(
                photo=thumbnail_url,
                caption=caption,
                parse_mode="HTML",
                reply_markup=keyboard,
                reply_to_message_id=update.message.message_id
            )
            return
        except Exception as e:
            logger.warning(f"Failed to send YouTube thumbnail preview, falling back to text: {e}")

    await update.message.reply_text(
        caption,
        parse_mode="HTML",
        reply_markup=keyboard,
        reply_to_message_id=update.message.message_id,
        disable_web_page_preview=True
    )


async def handle_youtube_download_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle 'Download Video / Audio' inline keyboard button presses."""
    query = update.callback_query
    if not query:
        return

    if is_maintenance_active_for_user(query.from_user.id):
        await safe_answer_query(query, "🚧 Bot is currently in maintenance mode. Please try again shortly!", show_alert=True)
        return

    await safe_answer_query(query)

    data = query.data
    if not data or not data.startswith("ytdl:"):
        return

    quality_str, _, yt_url = data[5:].partition(":")
    if quality_str == "summary":
        await query.answer("AI Summary feature has been removed.", show_alert=True)
        return

    if quality_str in ("audio", "mp3"):
        quality = "audio"
        logger.info(f"User clicked YouTube download button (MP3 audio) for: {yt_url}")
    elif quality_str in ("2160", "4k", "4K"):
        quality = 2160
        logger.info(f"User clicked YouTube download button (4K 2160p) for: {yt_url}")
    elif quality_str == "1080":
        quality = 1080
        logger.info(f"User clicked YouTube download button (1080p) for: {yt_url}")
    else:
        quality = 720
        logger.info(f"User clicked YouTube download button (720p) for: {yt_url}")

    # Re-check the downloader is still enabled for this chat and the URL is
    # really a YouTube link — a button press is not proof of either, and any
    # group member can press it.
    if not yt_url or not YOUTUBE_URL_PATTERN.search(yt_url):
        await safe_answer_query(query, "❌ Invalid YouTube link.", show_alert=True)
        return
    _chat_id = query.message.chat_id if query.message else None
    if _chat_id is not None and not is_downloader_enabled(_chat_id, "youtube"):
        await safe_answer_query(query, "❌ YouTube downloads are disabled in this chat.", show_alert=True)
        return

    key = (query.message.chat_id, yt_url, str(quality))
    with _active_yt_downloads_lock:
        _already_active = key in _active_yt_downloads
    if _already_active:
        try:
            await query.answer("⏳ This download is already in progress! Please wait a moment...", show_alert=True)
        except Exception:
            pass
        return

    status_msg = await query.message.reply_text("⏳ Starting YouTube download...")
    await execute_youtube_download(query.message, yt_url, context, status_msg=status_msg, quality=quality)


# ─── Twitch Clip Auto-Download ────────────────────────────────────────────────

async def download_twitch_clip(url: str, output_dir: str) -> dict:
    """Download a Twitch clip using yt-dlp. Returns dict with filepath, title, duration, uploader."""
    filename = f"{uuid.uuid4().hex}"
    output_template = os.path.join(output_dir, f"{filename}.%(ext)s")

    loop = asyncio.get_running_loop()

    def _download():
        logger.info(f"Downloading Twitch clip: {url}...")
        ydl_opts = {
            'outtmpl': output_template,
            'format': 'best[ext=mp4]/best',
            'socket_timeout': 20,
            'retries': 3,
            'quiet': True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filepath = ydl.prepare_filename(info)
            if not os.path.exists(filepath):
                base = os.path.splitext(filepath)[0]
                for ext in ['.mp4', '.mkv', '.webm']:
                    if os.path.exists(base + ext):
                        filepath = base + ext
                        break
            if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                return {
                    'filepath': filepath,
                    'title': info.get('title', 'Twitch Clip'),
                    'duration': info.get('duration', 0),
                    'uploader': info.get('uploader') or info.get('creator') or 'Twitch',
                }
        raise Exception("Failed to download Twitch clip.")

    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _download),
            timeout=180  # 3 minute cap for clips
        )
    except asyncio.TimeoutError:
        raise Exception("Twitch clip download timed out.")


async def handle_twitch_clip_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect Twitch clip links in messages and download/upload the clip."""
    if not update.message or not update.message.text:
        return

    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML")
        return

    text = update.message.text.strip()
    match = TWITCH_CLIP_PATTERN.search(text)
    if not match:
        return

    if should_skip_message(update.message):
        return

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "twitch"):
        return

    clip_url = _media_url(match)
    logger.info(f"Twitch Clip URL detected: {clip_url}")

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(clip_url, "twitch")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download Twitch Clip", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text(
            f"🎮 <b>Twitch Clip Detected</b>\n<code>{clip_url}</code>\n\n<i>Click below to download clip:</i>",
            parse_mode="HTML",
            reply_markup=kb,
            reply_to_message_id=update.message.message_id
        )
        return

    cache_key = get_canonical_media_cache_key(clip_url, "Twitch")
    if cache_key:
        cached = url_media_cache.get(cache_key)
        if cached and await send_cached_media(update.message, cached, clip_url, "Twitch"):
            return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="upload_video")
    except Exception:
        pass

    status_msg = await update.message.reply_text("⏳ Downloading Twitch clip...", reply_to_message_id=update.message.message_id)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            clip_info = await download_twitch_clip(clip_url, tmp_dir)
            filepath = clip_info['filepath']
            title = clip_info.get('title', 'Twitch Clip')
            uploader = clip_info.get('uploader', 'Twitch')
            duration = int(clip_info.get('duration', 0))

            file_size = os.path.getsize(filepath)
            if file_size > MAX_UPLOAD_SIZE_MB * 1024 * 1024:
                await status_msg.edit_text(
                    fmt_warning(f"This clip exceeds Telegram's {MAX_UPLOAD_SIZE_MB}MB bot upload limit ({file_size / (1024*1024):.1f}MB).")
                )
                return

            caption = (
                f"🎮 <b>{html.escape(title)}</b>\n"
                f"👤 <i>Channel: {html.escape(uploader)}</i>\n\n"
                f"🔗 <a href='{clip_url}'>Twitch Clip Link</a>"
            )

            await status_msg.edit_text("📤 Uploading clip to Telegram...")

            sent_msg = await _send_media_file(
                update.message,
                filepath,
                media_kind="video",
                caption=caption,
                parse_mode="HTML",
                title=title,
                duration=duration,
                reply_to_message_id=update.message.message_id,
            )
            cache_uploaded_media(cache_key, "video", sent_msg, title, uploader, duration)

            try:
                await status_msg.delete()
            except Exception:
                pass

    except Exception as e:
        error_msg = str(e)
        logger.error(f"Twitch clip download failed for {clip_url}: {type(e).__name__}: {e}")
        error_lower = error_msg.lower()
        if 'no longer available' in error_lower or 'deleted' in error_lower or '404' in error_lower:
            await status_msg.edit_text(fmt_error("This Twitch clip is deleted or no longer available."))
        elif 'private' in error_lower or 'unavailable' in error_lower:
            await status_msg.edit_text(fmt_error("This clip is private or restricted."))
        else:
            await status_msg.edit_text(fmt_error(classify_media_error(error_msg)), parse_mode="HTML")
        await send_media_error_dm(context, update.message, clip_url, "Twitch", error_msg)


# ─── Universal Generic Downloader (TikTok, Instagram, Reddit) ─────────────────

async def download_generic_media(url: str, output_dir: str, platform_name: str = "Media", cookiefile: str = None, proxy: str = None) -> dict:
    """Download video from TikTok, Instagram, Reddit, etc. using yt-dlp. Returns dict with filepath, title, duration, uploader."""
    filename = f"{uuid.uuid4().hex}"
    output_template = os.path.join(output_dir, f"{filename}.%(ext)s")

    loop = asyncio.get_running_loop()

    def _download():
        logger.info(f"Downloading {platform_name} video: {url}...")
        ydl_opts = {
            'outtmpl': output_template,
            # Prefer a direct progressive MP4 stream; fall back to merging best video+audio into MP4.
            # Explicitly avoid HLS-only selections that leave ffmpeg with a .m3u8 playlist file.
            'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/bestvideo+bestaudio/best',
            'format_sort': ['res:1080', 'ext:mp4:m4a'],
            'merge_output_format': 'mp4',
            'hls_prefer_native': False,   # use ffmpeg for HLS muxing — produces a proper MP4 on disk
            'socket_timeout': 20,
            'retries': 3,
            'quiet': True,
            'noplaylist': True,
            'max_filesize': MAX_UPLOAD_SIZE_MB * 1024 * 1024,
            'match_filter': _generic_match_filter,
        }
        if cookiefile and os.path.exists(cookiefile):
            ydl_opts['cookiefile'] = cookiefile
        if proxy:
            ydl_opts['proxy'] = proxy
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filepath = ydl.prepare_filename(info)
            if not os.path.exists(filepath):
                base = os.path.splitext(filepath)[0]
                for ext in ['.mp4', '.mkv', '.webm', '.jpg', '.png']:
                    if os.path.exists(base + ext):
                        filepath = base + ext
                        break
            if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                return {
                    'filepath': filepath,
                    'title': info.get('title') or f"{platform_name} Media",
                    'duration': info.get('duration', 0),
                    'uploader': info.get('uploader') or info.get('creator') or info.get('channel') or platform_name,
                }
        raise Exception(f"Failed to download {platform_name} media.")

    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _download),
            timeout=180
        )
    except asyncio.TimeoutError:
        original_error = Exception(f"{platform_name} download timed out.")
    except Exception as e:
        original_error = e
    # yt-dlp failed — try the curl-x mirror before giving up. YouTube is
    # excluded: curl-x does not cover it, and YouTube downloads work live
    # via the dedicated path. If the mirror also fails, the ORIGINAL error
    # is re-raised so the user sees exactly today's failure message.
    if "youtube.com" not in url and "youtu.be" not in url:
        try:
            logger.info(f"yt-dlp failed for {platform_name} ({original_error}); trying curl-x mirror for {url}...")
            return await download_via_curlx(url, output_dir, platform_name)
        except Exception as cx_err:
            logger.warning(f"curl-x mirror fallback failed for {url}: {cx_err}")
    raise original_error


async def download_video_source(url: str, output_dir: str) -> Optional[str]:
    """Download video from URL (Instagram, TikTok, Reddit, YouTube, or direct MP4 link) for GIF conversion.
    Returns the absolute path to the downloaded video file, or None if failed.
    """
    if not url:
        return None

    # 1. Direct video file URL — validated + streamed with a size cap.
    # Previously any URL was fetched with resp.content fully into RAM.
    clean_url = url.split("?")[0].lower()
    if clean_url.endswith(_DIRECT_VIDEO_EXTS):
        if not is_public_url(url):
            logger.warning(f"Rejected direct video URL with non-public host: {url}")
            return None
        try:
            ext = os.path.splitext(clean_url)[1] or ".mp4"
            out_path = os.path.join(output_dir, f"video_{uuid.uuid4().hex[:8]}{ext}")
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                if await _fetch_to_file_streaming(
                    client, url, out_path, MAX_DIRECT_DOWNLOAD_BYTES,
                    allowed_content_types=("video/", "image/", "application/octet-stream"),
                ):
                    return out_path
        except Exception as e:
            logger.warning(f"Direct video download failed ({e}), continuing fallback...")

    # 2. Twitter / X: Fast direct extraction of video MP4
    if TWITTER_URL_PATTERN.search(url):
        tw_match = TWITTER_URL_PATTERN.search(url)
        username, tweet_id = tw_match.groups()
        headers = {"User-Agent": "TelegramBot (like TwitterBot)"}
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                resp = await client.get(f"https://api.fxtwitter.com/{username}/status/{tweet_id}", headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    tweet = data.get("tweet") or {}
                    media = tweet.get("media") or {}
                    videos = media.get("videos") or []
                    if videos:
                        v_obj = videos[0]
                        v_url = v_obj.get("url")
                        variants = v_obj.get("variants") or []
                        mp4_variants = [v for v in variants if v.get("content_type") == "video/mp4" or ".mp4" in v.get("url", "")]
                        if mp4_variants:
                            mp4_variants.sort(key=lambda x: x.get("bitrate", 0), reverse=True)
                            v_url = mp4_variants[0].get("url") or v_url
                        if v_url and is_public_url(v_url):
                            out_path = os.path.join(output_dir, f"tw_{uuid.uuid4().hex[:8]}.mp4")
                            if await _fetch_to_file_streaming(
                                client, v_url, out_path, MAX_DIRECT_DOWNLOAD_BYTES,
                                allowed_content_types=("video/", "application/octet-stream"),
                            ):
                                return out_path
        except Exception as tw_err:
            logger.warning(f"Fast Twitter extraction failed for GIF ({tw_err}), falling back...")

    # 3. Instagram: Fast direct extraction of CDN video URL
    if INSTAGRAM_URL_PATTERN.search(url):
        clean_ig_url = sanitize_instagram_url(url)
        try:
            loop = asyncio.get_running_loop()
            ig_proxy = get_instagram_proxy()

            def _extract_ig():
                ydl_opts = {
                    'format': 'best',
                    'quiet': True,
                    'no_warnings': True,
                    'skip_download': True,
                    'socket_timeout': 20,
                }
                if ig_proxy:
                    ydl_opts['proxy'] = ig_proxy
                if INSTAGRAM_COOKIES_FILE and os.path.exists(INSTAGRAM_COOKIES_FILE):
                    ydl_opts['cookiefile'] = INSTAGRAM_COOKIES_FILE
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(clean_ig_url, download=False)
                    entries = info.get('entries') if info.get('_type') == 'playlist' else [info]
                    for e in entries:
                        if not e:
                            continue
                        item_url = e.get('url')
                        if not item_url and e.get('formats'):
                            item_url = e['formats'][-1].get('url')
                        if item_url and e.get('ext') != 'jpg':
                            return item_url
                return None

            video_cdn_url = await asyncio.wait_for(loop.run_in_executor(None, _extract_ig), timeout=35.0)
            if not video_cdn_url:
                fb_data = await fetch_instagram_via_embed_proxy(clean_ig_url)
                if fb_data and fb_data.get('items') and fb_data['items'][0].get('is_video'):
                    video_cdn_url = fb_data['items'][0]['url']
            if video_cdn_url:
                out_path = os.path.join(output_dir, f"ig_{uuid.uuid4().hex[:8]}.mp4")
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
                client_kwargs = {"timeout": 25.0, "follow_redirects": True}
                if ig_proxy:
                    client_kwargs["proxy"] = ig_proxy
                async with httpx.AsyncClient(**client_kwargs) as client:
                    if is_public_url(video_cdn_url) and await _fetch_to_file_streaming(
                        client, video_cdn_url, out_path, MAX_DIRECT_DOWNLOAD_BYTES,
                        allowed_content_types=("video/", "application/octet-stream"),
                    ):
                        return out_path
        except Exception as ig_err:
            logger.warning(f"Fast Instagram extraction failed for GIF ({ig_err}), falling back to yt-dlp...")

    # 4. Generic media download with safe timeout
    try:
        is_ig = bool(INSTAGRAM_URL_PATTERN.search(url))
        cookiefile = INSTAGRAM_COOKIES_FILE if is_ig else None
        proxy = get_instagram_proxy() if is_ig else None
        info = await asyncio.wait_for(
            download_generic_media(url, output_dir, platform_name="Video", cookiefile=cookiefile, proxy=proxy),
            timeout=75.0
        )
        return info.get("filepath")
    except Exception as e:
        logger.error(f"Failed to download video source from {url}: {e}")
        return None


async def execute_generic_media_download(target_message, url: str, platform_name: str, context: ContextTypes.DEFAULT_TYPE, status_msg=None, cookiefile: str = None, proxy: str = None) -> None:
    """Execute download and upload for generic media (TikTok, Instagram, Reddit)."""
    cache_key = get_canonical_media_cache_key(url, platform_name)
    if cache_key:
        cached = url_media_cache.get(cache_key)
        if cached and await send_cached_media(target_message, cached, url, platform_name, status_msg):
            return

    if not status_msg:
        status_msg = await target_message.reply_text(f"⏳ Downloading {platform_name} media...", reply_to_message_id=target_message.message_id)
    else:
        try:
            await status_msg.edit_text(f"⏳ Downloading {platform_name} media...")
        except Exception:
            pass  # e.g. text is already identical to the current status message

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            info = await download_generic_media(url, tmp_dir, platform_name, cookiefile=cookiefile, proxy=proxy)
            filepath = info['filepath']
            title = info.get('title', f'{platform_name} Media')
            uploader = info.get('uploader', platform_name)
            duration = int(info.get('duration', 0))

            file_size = os.path.getsize(filepath)
            if file_size > MAX_UPLOAD_SIZE_MB * 1024 * 1024:
                await status_msg.edit_text(
                    fmt_warning(f"This media exceeds Telegram's {MAX_UPLOAD_SIZE_MB}MB bot limit ({file_size / (1024*1024):.1f}MB).")
                )
                return

            caption = (
                f"<b>{html.escape(title)}</b>\n"
                f"👤 <i>Source: {html.escape(uploader)}</i>\n\n"
                f"🔗 <a href='{url}'>{platform_name} Link</a>"
            )

            await status_msg.edit_text("📤 Uploading to Telegram...")

            is_image = filepath.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))
            media_kind = "photo" if is_image else "video"
            sent_msg = await _send_media_file(
                target_message,
                filepath,
                media_kind=media_kind,
                caption=caption,
                parse_mode="HTML",
                title=title,
                duration=duration,
                reply_to_message_id=target_message.message_id,
            )
            cache_uploaded_media(cache_key, media_kind, sent_msg, title, uploader, duration)

            try:
                await status_msg.delete()
            except Exception:
                pass

    except Exception as e:
        error_msg = str(e)
        logger.error(f"{platform_name} download failed for {url}: {type(e).__name__}: {e}")
        try:
            await status_msg.edit_text(fmt_error(classify_media_error(
                error_msg,
                platform=platform_name,
                cookies_configured=bool(cookiefile and os.path.exists(cookiefile)),
            )), parse_mode="HTML")
        except Exception:
            pass
        await send_media_error_dm(context, target_message, url, platform_name, error_msg)


# ─── curl-x mirror fallback ──────────────────────────────────────────────────
# curl-x (curl-x.com) is a free, no-signup, no-API-key mirror: POST a public
# post URL to /api/extract and it returns JSON with every media item and
# direct CDN variant URLs. It covers Twitter/X, Instagram, Threads,
# Facebook, Reddit, TikTok, Bluesky, LinkedIn and Pinterest — notably
# LinkedIn and Threads, which Cobalt does not cover. It cannot fetch
# private/suspended posts (NOT_FOUND) and it does NOT cover YouTube.
# It is a fallback only: yt-dlp (and the per-site extractors) always run
# first, and if curl-x fails the caller's original error is re-raised, so
# the user sees exactly today's failure message. One attempt, no retries:
# on 429 we fail soft rather than hammering a shared rate limit
# (60 req/min overall, 20 req/min on /api/extract).

CURLX_EXTRACT_URL = "https://www.curl-x.com/api/extract"
CURLX_TIMEOUT_SECONDS = 10.0

_CURLX_CONTENT_TYPE_EXTS = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def _curlx_best_variant(item: dict) -> tuple:
    """Pick the best downloadable variant of one curl-x media item.

    Variants are already ordered best-first by curl-x; we still sort
    explicitly (highest bitrate, then largest frame) so a reordered
    response cannot hand us the smallest file. Returns (url, content_type)
    or (None, None).
    """
    variants = item.get("variants") or []
    best = None
    best_key = None
    for v in variants:
        if not isinstance(v, dict):
            continue
        v_url = (v.get("url") or "").strip()
        if not v_url or not is_public_url(v_url):
            continue
        ctype = (v.get("contentType") or "").split(";")[0].strip().lower()
        if not ctype.startswith(("video/", "image/")):
            continue
        try:
            bitrate = int(v.get("bitrate") or 0)
        except (TypeError, ValueError):
            bitrate = 0
        try:
            area = int(v.get("width") or 0) * int(v.get("height") or 0)
        except (TypeError, ValueError):
            area = 0
        key = (bitrate, area)
        if best is None or key > best_key:
            best, best_key = (v_url, ctype), key
    if best is None:
        return None, None
    return best


async def _curlx_extract(url: str, client=None) -> Optional[dict]:
    """Extract a post's media via the curl-x mirror.

    Returns {'items': [{'url', 'is_video', 'content_type'}], 'title',
    'uploader', 'platform', 'url'} or None on ANY failure (rate limit,
    private post, malformed response, timeout, unsupported URL). Never
    raises — callers treat None as "mirror unavailable" and fall back to
    their own error. `client` is an injectable httpx client (tests).
    """
    try:
        own_client = False
        if client is None:
            client = httpx.AsyncClient(timeout=CURLX_TIMEOUT_SECONDS,
                                       follow_redirects=True)
            own_client = True
        try:
            resp = await client.post(
                CURLX_EXTRACT_URL,
                json={"url": url},
                headers={"Content-Type": "application/json"},
            )
        finally:
            if own_client:
                try:
                    await client.aclose()
                except Exception:
                    pass  # a close failure must never kill a good extract
        if resp.status_code != 200:
            try:
                code = (resp.json() or {}).get("code") or resp.status_code
            except Exception:
                code = resp.status_code
            logger.warning(f"curl-x extract failed for {url}: HTTP {resp.status_code} ({code})")
            return None
        try:
            data = resp.json()
        except Exception:
            logger.warning(f"curl-x extract returned unparseable JSON for {url}")
            return None
        if not isinstance(data, dict) or data.get("error"):
            code = data.get("code") if isinstance(data, dict) else "non-dict"
            logger.warning(f"curl-x extract error for {url}: {code}")
            return None
        items = []
        for item in data.get("media") or []:
            if not isinstance(item, dict):
                continue
            item_type = (item.get("type") or "").lower()
            is_video = item_type in ("video", "gif")
            v_url, ctype = _curlx_best_variant(item)
            if not v_url:
                continue
            items.append({"url": v_url, "is_video": is_video, "content_type": ctype})
        if not items:
            logger.info(f"curl-x extract found no media for {url}")
            return None
        return {
            "items": items,
            "title": (data.get("text") or data.get("author") or "Media"),
            "uploader": data.get("author") or data.get("platform") or "Media",
            "platform": data.get("platform") or "",
            "url": data.get("tweetUrl") or url,
        }
    except Exception as e:
        logger.warning(f"curl-x extract failed for {url}: {type(e).__name__}: {e}")
        return None


async def download_via_curlx(url: str, output_dir: str, platform_name: str = "Media", client=None) -> dict:
    """Download a post's primary media item via the curl-x mirror.

    Same result shape as download_generic_media
    ({'filepath', 'title', 'duration', 'uploader'}) so callers can use it
    interchangeably. Only the first media item is downloaded — the generic
    path sends a single file. Raises on any failure; callers fall back to
    their original error.
    """
    data = await _curlx_extract(url, client=client)
    if not data or not data.get("items"):
        raise Exception(f"curl-x found no media for this {platform_name} link.")
    item = data["items"][0]
    ext = _CURLX_CONTENT_TYPE_EXTS.get(
        item.get("content_type") or "",
        ".mp4" if item.get("is_video") else ".jpg")
    out_path = os.path.join(output_dir, f"curlx_{uuid.uuid4().hex[:8]}{ext}")
    max_bytes = MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if client is None:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as dl_client:
            ok = await _fetch_to_file_streaming(
                dl_client, item["url"], out_path, max_bytes,
                allowed_content_types=("video/", "image/", "application/octet-stream"),
            )
    else:
        ok = await _fetch_to_file_streaming(
            client, item["url"], out_path, max_bytes,
            allowed_content_types=("video/", "image/", "application/octet-stream"),
        )
    if not ok or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        raise Exception(f"curl-x download failed for this {platform_name} link.")
    return {
        "filepath": out_path,
        "title": data.get("title") or f"{platform_name} Media",
        "duration": 0,
        "uploader": data.get("uploader") or platform_name,
    }


async def fetch_instagram_via_embed_proxy(url: str) -> Optional[dict]:
    """Fallback extractor for Instagram reels and posts using embed fixers (ddinstagram, instagramez).
    Extracts direct CDN media streams and OpenGraph metadata when direct scraping gets 429'd or blocked.
    """
    m = INSTAGRAM_URL_PATTERN.search(url.strip())
    if not m:
        return None
    shortcode = m.group(1)
    is_reel = "/reel/" in url.lower() or "/reels/" in url.lower()
    path_type = "reel" if is_reel else "p"

    proxy_urls = [
        f"https://www.ddinstagram.com/{path_type}/{shortcode}/",
        f"https://instagramez.com/{path_type}/{shortcode}/",
    ]

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        for target_url in proxy_urls:
            try:
                resp = await client.get(target_url, headers=headers)
                if resp.status_code != 200:
                    continue
                html_text = resp.text

                # 1. Look for og:video / og:video:secure_url / twitter:player:stream
                video_match = (
                    re.search(r'<meta\s+(?:property|name)=["\'](?:og:video(?::secure_url)?|twitter:player:stream)["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                    or re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\'](?:og:video(?::secure_url)?|twitter:player:stream)["\']', html_text, re.IGNORECASE)
                )

                # 2. Look for og:image / twitter:image
                image_match = (
                    re.search(r'<meta\s+(?:property|name)=["\'](?:og:image|twitter:image)["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                    or re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\'](?:og:image|twitter:image)["\']', html_text, re.IGNORECASE)
                )

                # 3. Look for og:title and og:description
                title_match = (
                    re.search(r'<meta\s+(?:property|name)=["\']og:title["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                    or re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\']og:title["\']', html_text, re.IGNORECASE)
                )
                desc_match = (
                    re.search(r'<meta\s+(?:property|name)=["\'](?:og:description|description)["\']\s+content=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                    or re.search(r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\'](?:og:description|description)["\']', html_text, re.IGNORECASE)
                )

                items = []
                base_url = str(resp.url)
                if video_match:
                    v_url = urljoin(base_url, html.unescape(video_match.group(1).strip()))
                    items.append({'url': v_url, 'is_video': True})
                elif image_match:
                    img_url = urljoin(base_url, html.unescape(image_match.group(1).strip()))
                    items.append({'url': img_url, 'is_video': False})
                else:
                    continue

                raw_title = html.unescape(title_match.group(1).strip()) if title_match else ""
                raw_desc = html.unescape(desc_match.group(1).strip()) if desc_match else ""
                title = raw_desc or raw_title or "Instagram Post"
                uploader = raw_title if (raw_title and raw_desc and raw_title != raw_desc) else "Instagram"

                logger.info(f"Embed proxy extracted media from {target_url} for {shortcode}")
                return {
                    'items': items,
                    'title': title,
                    'uploader': uploader,
                }
            except Exception as e:
                logger.warning(f"Error querying embed proxy {target_url}: {e}")
                continue

    return None


async def execute_instagram_download(target_message, url: str, context: ContextTypes.DEFAULT_TYPE, status_msg=None) -> None:
    """Download and upload Instagram media, including photo-only and multi-item carousel posts.

    A /share/<code> link (auto-download or a stored pending-download URL,
    both land here) is resolved to its canonical /p/ or /reel/ URL before
    anything treats it as a post, so the share code never reaches the
    cache key, the embed proxy, or yt-dlp as a shortcode. Resolution
    tries cookies, then link-preview crawler UAs, then the embed-fix
    proxies; if every leg fails the user gets an honest error instead
    of silence. (curl-x rejects /share/ URLs outright — verified live
    2026-12-11 — so it is not a fallback here.)
    """
    prefetched_data = None
    share_url = None
    if not INSTAGRAM_URL_PATTERN.search(url or ""):
        share_url = extract_instagram_share_url(url or "")

    if share_url:
        # Show progress before resolving: the cache check needs the
        # canonical URL, which only exists after the redirect resolves.
        if not status_msg:
            status_msg = await target_message.reply_text("⏳ Downloading Instagram media...", reply_to_message_id=target_message.message_id)
        else:
            try:
                await status_msg.edit_text("⏳ Downloading Instagram media...")
            except Exception:
                pass  # e.g. text is already identical to the current status message

        resolved_url = await resolve_instagram_share_link(share_url)
        if resolved_url:
            url = resolved_url
        else:
            error_text = (
                "I couldn't open that Instagram share link. It may be private or "
                "expired, or Instagram blocked the request. Try sharing the direct "
                "instagram.com/reel/ or instagram.com/p/ link instead."
            )
            logger.error(f"Instagram share link could not be resolved: {share_url}")
            try:
                await status_msg.edit_text(fmt_error(error_text), parse_mode="HTML")
            except Exception:
                pass
            await send_media_error_dm(context, target_message, share_url, "Instagram", error_text)
            return
    else:
        url = sanitize_instagram_url(url)

    cache_key = get_canonical_media_cache_key(url, "Instagram")
    if cache_key:
        cached = url_media_cache.get(cache_key)
        if cached and await send_cached_media(target_message, cached, url, "Instagram", status_msg):
            return

    if not status_msg:
        status_msg = await target_message.reply_text("⏳ Downloading Instagram media...", reply_to_message_id=target_message.message_id)
    elif not share_url:
        try:
            await status_msg.edit_text("⏳ Downloading Instagram media...")
        except Exception:
            pass  # e.g. text is already identical to the current status message

    sem = _get_ig_semaphore()
    if sem.locked():
        try:
            await status_msg.edit_text("⏳ Queued for Instagram download...")
        except Exception:
            pass

    async with sem:
        await _wait_for_instagram_slot()
        try:
            await status_msg.edit_text("⏳ Downloading Instagram media...")
        except Exception:
            pass

        try:
            loop = asyncio.get_running_loop()

            def _extract(proxy: Optional[str]):
                ydl_opts = {
                    'format': 'best',
                    'quiet': True,
                    'no_warnings': True,
                    'skip_download': True,
                    'socket_timeout': 20,
                }
                if proxy:
                    ydl_opts['proxy'] = proxy
                if INSTAGRAM_COOKIES_FILE and os.path.exists(INSTAGRAM_COOKIES_FILE):
                    ydl_opts['cookiefile'] = INSTAGRAM_COOKIES_FILE
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    entries = info.get('entries') if info.get('_type') == 'playlist' else [info]
                    items = []
                    for e in entries:
                        if not e:
                            continue
                        item_url = e.get('url')
                        if not item_url:
                            formats = e.get('formats') or []
                            if formats:
                                item_url = formats[-1].get('url')
                        if not item_url:
                            continue
                        items.append({'url': item_url, 'is_video': e.get('ext') != 'jpg'})
                    return {
                        'items': items,
                        'title': info.get('title') or 'Instagram Post',
                        'uploader': info.get('channel') or info.get('uploader') or 'Instagram',
                    }

            # prefetched_data is set only when an unresolved share link was
            # already extracted via the curl-x fallback above; the normal
            # yt-dlp / embed-proxy / curl-x chain is then skipped and the
            # upload below runs on those items.
            data = prefetched_data
            active_proxy = None
            max_attempts = 2
            for attempt in range(max_attempts if data is None else 0):
                active_proxy = get_instagram_proxy()
                try:
                    data = await asyncio.wait_for(
                        loop.run_in_executor(None, lambda p=active_proxy: _extract(p)),
                        timeout=45
                    )
                    break
                except Exception as extract_err:
                    err_str = str(extract_err).lower()
                    is_rate_limited = "429" in err_str or "too many requests" in err_str or "timed out" in err_str or "timeout" in err_str
                    if is_rate_limited and attempt < max_attempts - 1:
                        backoff = 3.0 * (attempt + 1)
                        logger.warning(
                            f"Instagram rate limit or timeout on attempt {attempt + 1}. "
                            f"Backing off {backoff:.1f}s before retry..."
                        )
                        await asyncio.sleep(backoff)
                        continue

                    # Direct yt-dlp extraction failed (e.g. 429 datacenter IP block or restriction).
                    # Fall back to embed proxy (ddinstagram / instagramez)
                    logger.info(f"Direct Instagram extraction failed ({extract_err}). Trying embed proxy fallback for {url}...")
                    try:
                        fallback_data = await fetch_instagram_via_embed_proxy(url)
                        if fallback_data and fallback_data.get('items'):
                            logger.info(f"Successfully extracted media via embed proxy fallback for {url}")
                            data = fallback_data
                            break
                    except Exception as fb_err:
                        logger.warning(f"Embed proxy fallback error for {url}: {fb_err}")

                    # Last resort: the curl-x mirror (no login, no cookies).
                    try:
                        curlx_data = await _curlx_extract(url)
                        if curlx_data and curlx_data.get('items'):
                            logger.info(f"Successfully extracted media via curl-x fallback for {url}")
                            data = curlx_data
                            break
                    except Exception as cx_err:
                        logger.warning(f"curl-x fallback error for {url}: {cx_err}")

                    raise extract_err

            if not data or not data.get('items'):
                raise Exception("No media found in this post.")

            items = data['items']

            title_escaped = html.escape(str(data.get('title') or 'Instagram Post'))
            uploader_escaped = html.escape(str(data.get('uploader') or 'Instagram'))
            caption = f"<b>{title_escaped}</b>\n👤 <i>Source: {uploader_escaped}</i>\n\n🔗 <a href='{url}'>Instagram Link</a>"
            if len(caption) > 1024:
                caption = caption[:1020] + "…"

            await status_msg.edit_text("📤 Uploading to Telegram...")

            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            client_kwargs = {"timeout": 60.0, "follow_redirects": True}
            if active_proxy:
                client_kwargs["proxy"] = active_proxy

            # ── Single Video Stream (direct CDN stream without re-invoking yt-dlp) ──
            if len(items) == 1 and items[0]['is_video']:
                v_url = items[0]['url']
                with tempfile.TemporaryDirectory() as tmp_dir:
                    tmp_video_path = os.path.join(tmp_dir, f"ig_{uuid.uuid4().hex[:8]}.mp4")
                    file_size = 0
                    async with httpx.AsyncClient(**client_kwargs) as client:
                        async with client.stream("GET", v_url, headers=headers) as resp:
                            resp.raise_for_status()
                            with open(tmp_video_path, "wb") as f:
                                async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                                    f.write(chunk)
                                    file_size += len(chunk)
                                    if file_size > MAX_UPLOAD_SIZE_MB * 1024 * 1024:
                                        break

                    if file_size > MAX_UPLOAD_SIZE_MB * 1024 * 1024:
                        await status_msg.edit_text(
                            fmt_warning(f"This video exceeds Telegram's {MAX_UPLOAD_SIZE_MB}MB limit ({file_size / (1024*1024):.1f}MB).")
                        )
                        return

                    if not os.path.exists(tmp_video_path) or os.path.getsize(tmp_video_path) == 0:
                        raise Exception("Downloaded Instagram video file is empty.")

                    sent_msg = await _send_media_file(
                        target_message,
                        tmp_video_path,
                        media_kind="video",
                        caption=caption,
                        parse_mode="HTML",
                        title=data.get('title') or 'Instagram Video',
                        reply_to_message_id=target_message.message_id,
                    )
                    cache_uploaded_media(cache_key, "video", sent_msg, data.get('title'), data.get('uploader'))

            # ── Photos or Multi-item Carousel ──
            else:
                media_items = []
                async with httpx.AsyncClient(**client_kwargs) as client:
                    for item in items[:10]:
                        try:
                            resp = await client.get(item['url'], headers=headers)
                            if resp.status_code == 200 and len(resp.content) <= MAX_UPLOAD_SIZE_MB * 1024 * 1024:
                                media_items.append({'bytes': resp.content, 'is_video': item['is_video']})
                        except Exception as fetch_err:
                            logger.warning(f"Failed to fetch Instagram media item: {fetch_err}")

                if not media_items:
                    raise Exception("Failed to download any media from this post.")

                if len(media_items) == 1:
                    m = media_items[0]
                    if m['is_video']:
                        sent_msg = await target_message.reply_video(
                            video=m['bytes'], caption=caption, parse_mode="HTML",
                            supports_streaming=True, reply_to_message_id=target_message.message_id
                        )
                        cache_uploaded_media(cache_key, "video", sent_msg, data.get('title'), data.get('uploader'))
                    else:
                        sent_msg = await target_message.reply_photo(
                            photo=m['bytes'], caption=caption, parse_mode="HTML",
                            reply_to_message_id=target_message.message_id
                        )
                        cache_uploaded_media(cache_key, "photo", sent_msg, data.get('title'), data.get('uploader'))
                else:
                    media_group = []
                    for i, m in enumerate(media_items):
                        kwargs = {'caption': caption, 'parse_mode': 'HTML'} if i == 0 else {}
                        if m['is_video']:
                            media_group.append(InputMediaVideo(media=m['bytes'], **kwargs))
                        else:
                            media_group.append(InputMediaPhoto(media=m['bytes'], **kwargs))
                    sent_msgs = await target_message.reply_media_group(media=media_group, reply_to_message_id=target_message.message_id)
                    cache_uploaded_media(cache_key, "media_group", sent_msgs, data.get('title'), data.get('uploader'))

            try:
                await status_msg.delete()
            except Exception:
                pass

        except Exception as e:
            logger.error(f"Instagram download failed for {url}: {type(e).__name__}: {e}")
            try:
                await status_msg.edit_text(fmt_error(classify_media_error(str(e))), parse_mode="HTML")
            except Exception:
                pass
            await send_media_error_dm(context, target_message, url, "Instagram", str(e))

# ─── Threads Media Handler ─────────────────────────────────────────────────────
# Threads has no yt-dlp extractor and its post pages are login-walled for normal
# browsers, but they're still server-rendered (with the same private media schema
# Instagram uses) for the Googlebot crawler. We scrape that rendering directly.

_THREADS_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


def _match_json_bracket(text: str, open_idx: int) -> int:
    """Given the index of an opening '{' or '[' in `text`, return the index just
    past its matching closing bracket, respecting JSON string/escape state."""
    open_ch = text[open_idx]
    close_ch = '}' if open_ch == '{' else ']'
    depth = 0
    in_string = False
    escape = False
    for i in range(open_idx, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return i + 1
    raise ValueError("No matching bracket found")


_THREADS_CODE_FIELD = re.compile(r'"code":"([^"]+)"')


def _find_in_post_scope(text: str, marker: str, idx_code: int, code: str, radius: int = 200000) -> int:
    """Return the occurrence of `marker` closest to idx_code that still belongs to
    *this* post, or -1 if none does.

    A video post's own cover-frame thumbnail (`image_versions2`) always sits a few
    characters from its "code" field, while the actual `video_versions` can be tens
    of thousands of characters away on the other side of an inlined DASH manifest --
    so nearest-by-distance alone would wrongly pick the thumbnail. Instead we require
    that no *other* post's "code" field falls between idx_code and the candidate,
    which keeps the search anchored to this post's own slice of the page no matter
    how far apart its fields land.
    """
    lo, hi = max(0, idx_code - radius), min(len(text), idx_code + radius)
    candidates = sorted(
        (m.start() + lo for m in re.finditer(re.escape(marker), text[lo:hi])),
        key=lambda p: abs(p - idx_code)
    )
    for pos in candidates:
        seg_start, seg_end = (idx_code, pos) if pos > idx_code else (pos, idx_code)
        if all(m.group(1) == code for m in _THREADS_CODE_FIELD.finditer(text, seg_start, seg_end)):
            return pos
    return -1


def _find_carousel_media_array(text: str, idx_code: int, radius: int = 200000):
    """Return (arr_start, arr_end) for this post's own `carousel_media` array, or
    None if it has none.

    Carousel items carry their own "code" fields (each is individually
    addressable), so `_find_in_post_scope`'s foreign-code check can't be used here
    -- it would reject the real array because of its own nested codes. Instead we
    rely on this schema's fixed field order: the array closes immediately before
    this post's own "code" field, separated only by a comma.
    """
    lo = max(0, idx_code - radius)
    candidates = sorted(
        (m.start() + lo for m in re.finditer(r'"carousel_media":\[', text[lo:idx_code])),
        key=lambda p: idx_code - p
    )
    for pos in candidates:
        arr_start = pos + len('"carousel_media":')
        try:
            arr_end = _match_json_bracket(text, arr_start)
        except ValueError:
            continue
        if text[arr_end:idx_code] == ',':
            return arr_start, arr_end
    return None


def _parse_threads_page(text: str, code: str) -> dict:
    """Pull the media items, caption, and author for one Threads post out of its
    Googlebot-rendered page HTML."""
    idx_code = text.find(f'"code":"{code}"')
    if idx_code == -1:
        raise Exception("This post isn't available (it may be private, deleted, or region-locked).")

    def _media_from_item(item: dict) -> dict | None:
        vv = item.get("video_versions")
        if vv:
            return {"url": vv[0]["url"], "is_video": True}
        iv2 = item.get("image_versions2")
        if iv2 and iv2.get("candidates"):
            return {"url": iv2["candidates"][0]["url"], "is_video": False}
        return None

    items = []
    carousel_bounds = _find_carousel_media_array(text, idx_code)
    if carousel_bounds:
        arr_start, arr_end = carousel_bounds
        carousel = json.loads(text[arr_start:arr_end])
        for entry in carousel:
            media = _media_from_item(entry)
            if media:
                items.append(media)
        caption_scope_end = arr_start
    else:
        # A video post always carries its own cover-frame image_versions2 too, so
        # video takes priority whenever both are present -- it's the real content.
        vid_pos = _find_in_post_scope(text, '"video_versions":[', idx_code, code)
        if vid_pos != -1:
            arr_start = vid_pos + len('"video_versions":')
            video_versions = json.loads(text[arr_start:_match_json_bracket(text, arr_start)])
            if video_versions:
                items.append({"url": video_versions[0]["url"], "is_video": True})
        else:
            img_pos = _find_in_post_scope(text, '"image_versions2":{', idx_code, code)
            if img_pos != -1:
                obj_start = img_pos + len('"image_versions2":')
                image_versions2 = json.loads(text[obj_start:_match_json_bracket(text, obj_start)])
                if image_versions2.get("candidates"):
                    items.append({"url": image_versions2["candidates"][0]["url"], "is_video": False})
        caption_scope_end = idx_code

    title = None
    cap_pos = _find_in_post_scope(text, '"caption":{"text":"', caption_scope_end, code)
    if cap_pos != -1:
        obj_start = cap_pos + len('"caption":')
        try:
            caption = json.loads(text[obj_start:_match_json_bracket(text, obj_start)])
            title = caption.get("text")
        except Exception:
            pass

    return {"items": items, "title": title}


async def download_threads_media(url: str) -> dict:
    """Fetch a Threads post's media items by scraping its Googlebot-rendered page.

    `url` may be a full post link or a short /share/ or /t/ link -- either way,
    the username and post code are read off the final redirected URL rather
    than the input, since share links carry no username of their own.
    """
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": _THREADS_UA})
    resolved_url = str(resp.url)
    if "error=invalid_post" in resolved_url or resp.status_code == 404:
        raise Exception("This post isn't available (it may be private, deleted, or region-locked).")
    canonical = THREADS_CANONICAL_PATTERN.search(resolved_url)
    if not canonical:
        raise Exception("This post isn't available (it may be private, deleted, or region-locked).")
    username, code = canonical.group(1), canonical.group(2)
    data = _parse_threads_page(resp.text, code)
    data["uploader"] = username
    data["url"] = resolved_url.split("?")[0]
    return data


async def execute_threads_download(target_message, url: str, context: ContextTypes.DEFAULT_TYPE, status_msg=None) -> None:
    """Download and upload Threads media, including photo-only and multi-item posts."""
    if not status_msg:
        status_msg = await target_message.reply_text("⏳ Downloading Threads media...", reply_to_message_id=target_message.message_id)
    else:
        try:
            await status_msg.edit_text("⏳ Downloading Threads media...")
        except Exception:
            pass

    try:
        try:
            data = await download_threads_media(url)
        except Exception as th_err:
            # Threads extractor failed — try the curl-x mirror before
            # giving up. Its items are in the same shape
            # ({'url', 'is_video'}) the upload code below expects.
            logger.info(f"Threads extractor failed ({th_err}); trying curl-x mirror for {url}...")
            curlx_data = await _curlx_extract(url)
            if curlx_data and curlx_data.get("items"):
                logger.info(f"Successfully extracted Threads media via curl-x fallback for {url}")
                data = {
                    "items": curlx_data["items"],
                    "title": curlx_data.get("title") or curlx_data.get("uploader") or "Threads Post",
                    "uploader": curlx_data.get("uploader") or "Threads",
                    "url": curlx_data.get("url") or url,
                }
            else:
                raise
        items = data["items"]
        if not items:
            raise Exception("No media found in this post.")

        caption_text = html.escape(data["title"]) if data.get("title") else html.escape(data["uploader"])
        caption = (
            f"{caption_text}\n"
            f"👤 <i>Source: @{html.escape(data['uploader'])}</i>\n\n"
            f"🔗 <a href='{data['url']}'>Threads Link</a>"
        )
        if len(caption) > 1024:
            caption = caption[:1020] + "…"

        await status_msg.edit_text("📤 Uploading to Telegram...")

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        media_items = []
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for item in items[:10]:
                try:
                    resp = await client.get(item['url'], headers=headers)
                    if resp.status_code == 200 and len(resp.content) <= 50 * 1024 * 1024:
                        media_items.append({'bytes': resp.content, 'is_video': item['is_video']})
                except Exception as fetch_err:
                    logger.warning(f"Failed to fetch Threads media item: {fetch_err}")

        if not media_items:
            raise Exception("Failed to download any media from this post.")

        if len(media_items) == 1:
            m = media_items[0]
            if m['is_video']:
                await target_message.reply_video(
                    video=m['bytes'], caption=caption, parse_mode="HTML",
                    supports_streaming=True, reply_to_message_id=target_message.message_id
                )
            else:
                await target_message.reply_photo(
                    photo=m['bytes'], caption=caption, parse_mode="HTML",
                    reply_to_message_id=target_message.message_id
                )
        else:
            media_group = []
            for i, m in enumerate(media_items):
                kwargs = {'caption': caption, 'parse_mode': 'HTML'} if i == 0 else {}
                if m['is_video']:
                    media_group.append(InputMediaVideo(media=m['bytes'], **kwargs))
                else:
                    media_group.append(InputMediaPhoto(media=m['bytes'], **kwargs))
            await target_message.reply_media_group(media=media_group, reply_to_message_id=target_message.message_id)

        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Threads download failed for {url}: {type(e).__name__}: {e}")
        try:
            await status_msg.edit_text(fmt_error(classify_media_error(str(e))), parse_mode="HTML")
        except Exception:
            pass
        await send_media_error_dm(context, target_message, url, "Threads", str(e))


async def handle_threads_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect Threads links."""
    if not update.message or not update.message.text: return
    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML"); return

    text = update.message.text.strip()
    match = THREADS_URL_PATTERN.search(text)
    if not match: return
    if should_skip_message(update.message): return
    url = _media_url(match)

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "threads"):
        return

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(url, "Threads")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download Threads Media", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text("🧵 <b>Threads Link Detected</b>\n<i>Click below to download:</i>", parse_mode="HTML", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    await execute_threads_download(update.message, url, context)


async def handle_tiktok_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect TikTok links."""
    if not update.message or not update.message.text: return
    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML"); return

    text = update.message.text.strip()
    match = TIKTOK_URL_PATTERN.search(text)
    if not match: return
    if should_skip_message(update.message): return
    url = _media_url(match)

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "tiktok"):
        return

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(url, "TikTok")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download TikTok Video", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text("🎵 <b>TikTok Link Detected</b>\n<i>Click below to download:</i>", parse_mode="HTML", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    await execute_generic_media_download(update.message, url, "TikTok", context)


async def handle_instagram_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect Instagram links."""
    if not update.message or not update.message.text: return
    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML"); return

    text = update.message.text.strip()
    # Canonical /p//reel/ links and app /share/ links. A share link is
    # stored/passed as the normalized share URL; execute_instagram_download
    # resolves it to the canonical URL (including from the pending-download
    # button), so the share code is never treated as a shortcode.
    url = find_instagram_link(text)
    if not url: return
    if should_skip_message(update.message): return

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "instagram"):
        return

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(url, "Instagram")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download Instagram Media", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text("📸 <b>Instagram Link Detected</b>\n<i>Click below to download:</i>", parse_mode="HTML", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    await execute_instagram_download(update.message, url, context)


async def handle_reddit_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect Reddit links. Downloads video if present, or sends a dark Reddit Card for text posts."""
    if not update.message or not update.message.text: return
    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML"); return

    text = update.message.text.strip()
    match = REDDIT_URL_PATTERN.search(text)
    if not match: return
    if should_skip_message(update.message): return
    raw_url = _media_url(match)

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "reddit"):
        return

    logger.info(f"Reddit link detected: {raw_url}")

    # Resolve share link / mobile redirect to canonical URL
    browser_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
    canonical_url = raw_url
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, headers=browser_headers) as client:
            resp = await client.get(raw_url)
            final_url = str(resp.url).split("?")[0]
            if "/comments/" in final_url:
                canonical_url = final_url
            elif "/s/" in raw_url and resp.text:
                m_canon = re.search(r'<link rel="canonical" href="([^"]+)"', resp.text) or re.search(r'property="og:url" content="([^"]+)"', resp.text)
                if m_canon:
                    canonical_url = m_canon.group(1).split("?")[0]
    except Exception as e:
        logger.warning(f"Failed to resolve Reddit redirect for {raw_url}: {e}")

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(canonical_url, "Reddit")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download Reddit Media / Card", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text("🤖 <b>Reddit Link Detected</b>\n<i>Click below to process:</i>", parse_mode="HTML", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    cache_key = get_canonical_media_cache_key(canonical_url, "Reddit")
    if cache_key:
        cached = url_media_cache.get(cache_key)
        if cached and await send_cached_media(update.message, cached, canonical_url, "Reddit"):
            return

    status_msg = await update.message.reply_text("⏳ Processing Reddit link...", reply_to_message_id=update.message.message_id)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            # 1. Attempt yt-dlp media download first
            try:
                info = await download_generic_media(canonical_url, tmp_dir, "Reddit")
                filepath = info["filepath"]
                if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                    file_size = os.path.getsize(filepath)
                    if file_size > 50 * 1024 * 1024:
                        await status_msg.edit_text(fmt_warning(f"This video exceeds Telegram's 50MB bot limit ({file_size / (1024*1024):.1f}MB)."))
                        return

                    title = info.get("title", "Reddit Video")
                    uploader = info.get("uploader", "Reddit")
                    duration = int(info.get("duration", 0))

                    caption = (
                        f"🤖 <b>{html.escape(title)}</b>\n"
                        f"👤 <i>Source: {html.escape(uploader)}</i>\n\n"
                        f"🔗 <a href='{canonical_url}'>Reddit Link</a>"
                    )

                    await status_msg.edit_text("📤 Uploading video to Telegram...")
                    with open(filepath, "rb") as video_file:
                        sent_msg = await update.message.reply_video(
                            video=video_file,
                            caption=caption,
                            parse_mode="HTML",
                            duration=duration,
                            supports_streaming=True,
                            reply_to_message_id=update.message.message_id
                        )
                    cache_uploaded_media(cache_key, "video", sent_msg, title, uploader, duration)
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass
                    return
            except Exception as dl_err:
                logger.info(f"yt-dlp video download not applicable for Reddit URL ({dl_err}). Generating Reddit Card...")

            # 2. Extract complete Reddit metadata and attached image URLs via multi-source resolution
            subreddit = "r/reddit"
            author = "user"
            title = "Reddit Post"
            selftext = ""
            score = 0
            num_comments = 0
            image_urls = []

            m_sub = re.search(r'r/([A-Za-z0-9_]+)', canonical_url)
            if m_sub:
                subreddit = f"r/{m_sub.group(1)}"

            browser_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}

            # Source A: Query Official Reddit oEmbed API for guaranteed Title & Author
            try:
                oembed_url = f"https://www.reddit.com/oembed?url={canonical_url}"
                async with httpx.AsyncClient(timeout=5.0) as client:
                    o_resp = await client.get(oembed_url, headers=browser_headers)
                    if o_resp.status_code == 200:
                        o_data = o_resp.json()
                        if o_data.get("title"):
                            title = html.unescape(o_data["title"].strip())
                        if o_data.get("author_name"):
                            author = o_data["author_name"].strip()
            except Exception as oe_err:
                logger.warning(f"Reddit oEmbed error: {oe_err}")

            # Source B: Query old.reddit.com for images, full selftext body, upvotes, and comments
            old_url = re.sub(r'https?://(?:www\.|old\.)?reddit\.com', 'https://old.reddit.com', canonical_url)
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.get(old_url, headers=browser_headers, follow_redirects=True)
                    if resp.status_code == 200:
                        html_text = resp.text
                        m_post = re.search(r'<div[^>]*id="siteTable"[^>]*>(.*?)<div[^>]*class="[^"]*commentarea', html_text, re.DOTALL)
                        target_html = m_post.group(1) if m_post else html_text

                        if author == "user":
                            m_author = re.search(r'data-author="([^"]+)"', target_html) or re.search(r'class="author[^"]*"[^>]*>([^<]+)<', target_html)
                            if m_author:
                                author = m_author.group(1).strip()

                        if title == "Reddit Post":
                            m_title = re.search(r'<a[^>]*class="title[^"]*"[^>]*>([^<]+)<', target_html)
                            if m_title:
                                title = html.unescape(m_title.group(1).strip())

                        m_score = re.search(r'data-score="(\d+)"', target_html) or re.search(r'<div[^>]*class="score unvoted"[^>]*title="(\d+)"', target_html)
                        if m_score:
                            score = int(m_score.group(1))

                        m_comments = re.search(r'(\d+)\s+comments', target_html)
                        if m_comments:
                            num_comments = int(m_comments.group(1))

                        # Extract image URLs (i.redd.it, preview.redd.it, i.imgur.com)
                        imgs = re.findall(r'href="(https://(?:i|preview)\.redd\.it/[^"]+\.(?:jpg|jpeg|png|gif|webp))"', target_html, re.IGNORECASE)
                        if not imgs:
                            imgs = re.findall(r'href="(https://i\.imgur\.com/[^"]+\.(?:jpg|jpeg|png|gif|webp))"', target_html, re.IGNORECASE)
                        if not imgs:
                            m_exp = re.search(r'data-url="(https://(?:i|preview)\.redd\.it/[^"]+)"', target_html)
                            if m_exp: imgs = [m_exp.group(1)]

                        for img_u in imgs:
                            clean_u = html.unescape(img_u)
                            if clean_u not in image_urls:
                                image_urls.append(clean_u)

                        m_selftext = re.search(r'<div[^>]*class="[^"]*usertext-body[^"]*"[^>]*>(.*?)</div>', target_html, re.DOTALL)
                        if m_selftext:
                            raw_md = m_selftext.group(1)
                            raw_md = re.sub(r'</p>\s*<p>', '\n\n', raw_md)
                            clean_body = re.sub(r'<[^>]+>', '', raw_md).strip()
                            selftext = html.unescape(clean_body)
            except Exception as r_err:
                logger.warning(f"old.reddit.com metadata extraction error: {r_err}")

            # Source C: Fallback to TelegramBot headers if selftext or score/comments still missing
            if not selftext or score == 0:
                try:
                    bot_headers = {"User-Agent": "TelegramBot (like TwitterBot)"}
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        r_bot = await client.get(canonical_url, headers=bot_headers, follow_redirects=True)
                        if r_bot.status_code == 200:
                            bot_html = r_bot.text
                            if title == "Reddit Post":
                                m_bt = re.search(r'<title>(.*?)\s*:\s*(r/[A-Za-z0-9_]+)</title>', bot_html, re.IGNORECASE)
                                if m_bt: title = m_bt.group(1).strip()

                            m_meta = re.search(r'<meta [^>]*content="(\d+\s+votes?,\s*\d+\s+comments?\.[^"]*)"', bot_html, re.IGNORECASE)
                            if m_meta:
                                meta_str = m_meta.group(1)
                                m_parsed = re.search(r'(\d+)\s+votes?,\s*(\d+)\s+comments?\.\s*(.*)', meta_str, re.DOTALL)
                                if m_parsed:
                                    if score == 0: score = int(m_parsed.group(1))
                                    if num_comments == 0: num_comments = int(m_parsed.group(2))
                                    if not selftext: selftext = m_parsed.group(3).strip()

                            if not image_urls:
                                m_og_img = re.search(r'<meta [^>]*property="og:image" content="([^"]+)"', bot_html)
                                if m_og_img and "share.redd.it" not in m_og_img.group(1):
                                    image_urls.append(html.unescape(m_og_img.group(1)))
                except Exception as b_err:
                    logger.warning(f"TelegramBot HTML fallback error: {b_err}")

            # 3. If image post: download and send photo(s)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Open Reddit Post", url=canonical_url)]])
            if image_urls:
                try:
                    photo_bytes_list = []
                    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                        for img_link in image_urls[:8]:
                            try:
                                p_resp = await client.get(img_link, headers=browser_headers)
                                if p_resp.status_code == 200:
                                    photo_bytes_list.append(p_resp.content)
                            except Exception as p_err:
                                logger.warning(f"Failed to fetch Reddit photo {img_link}: {p_err}")

                    if photo_bytes_list:
                        caption = (
                            f"🤖 <b>{html.escape(title)}</b>\n"
                            f"👤 <i>Posted by u/{html.escape(author)} in {html.escape(subreddit)}</i>\n\n"
                            f"🔗 <a href='{canonical_url}'>View on Reddit</a>"
                        )
                        if len(caption) > 1024:
                            caption = caption[:1020] + "…"

                        if len(photo_bytes_list) == 1:
                            await update.message.reply_photo(
                                photo=photo_bytes_list[0],
                                caption=caption,
                                parse_mode="HTML",
                                reply_markup=kb,
                                reply_to_message_id=update.message.message_id
                            )
                        else:
                            media_group = [InputMediaPhoto(media=photo_bytes_list[0], caption=caption, parse_mode="HTML")] + [
                                InputMediaPhoto(media=pb) for pb in photo_bytes_list[1:]
                            ]
                            await update.message.reply_media_group(
                                media=media_group,
                                reply_to_message_id=update.message.message_id
                            )
                        try:
                            await status_msg.delete()
                        except Exception:
                            pass
                        return
                except Exception as img_send_err:
                    logger.error(f"Failed to send Reddit photo: {img_send_err}")

            # 4. If text post (or image download failed): generate & send Dark Reddit Card
            reddit_data = {
                "subreddit": subreddit,
                "author": author,
                "title": title,
                "body": selftext,
                "score": score,
                "num_comments": num_comments,
                "url": canonical_url,
            }

            card_key = f"reddit:card:{canonical_url}"
            card_png = media_cache.get(card_key)
            if not card_png:
                card_png = card.generate_reddit_card(reddit_data)
                media_cache.set(card_key, card_png)

            await update.message.reply_photo(
                photo=card_png,
                caption=f"🤖 <b>From {html.escape(subreddit)} on Reddit</b>\n\n🔗 <a href='{canonical_url}'>View Post</a>",
                parse_mode="HTML",
                reply_markup=kb,
                reply_to_message_id=update.message.message_id
            )
            try:
                await status_msg.delete()
            except Exception:
                pass

    except Exception as e:
        logger.error(f"Reddit message handler failed: {e}")
        try:
            await status_msg.edit_text(fmt_error("Failed to process Reddit link."))
        except Exception:
            pass
        await send_media_error_dm(context, update.message, canonical_url, "Reddit", str(e))


_LINKEDIN_SHORT_HOSTS = {"lnkd.in", "www.lnkd.in"}

# Browser User-Agent for short-link resolution (lnkd.in is a plain redirector,
# but a real UA avoids bot-check walls on the redirect hops).
_LINKEDIN_RESOLVE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def _linkedin_post_kind(url: str) -> str:
    """Classify a resolved linkedin.com URL: "post", "login", or "other".

    "post": /posts/<anything> or /feed/update/<anything> — ANY shape,
    not just the strict activity-<10+ digits> form the old gate demanded.
    Shares (/feed/update/urn:li:share:...), bare slugs and short ids are
    real post URLs; the download engines sort out whether media exists.
    "login": LinkedIn's login / checkpoint / auth pages — the link could
    not be opened as a post at all (datacenter IPs get walled here).
    "other": profiles, companies, jobs, articles, home feed, etc.
    """
    try:
        path = urlparse(url).path or ""
    except Exception:
        return "other"
    first = path.strip("/").split("/", 1)[0].lower() if path.strip("/") else ""
    if first in ("checkpoint", "login", "uas", "authwall"):
        return "login"
    if path.startswith("/posts/") and len(path) > len("/posts/"):
        return "post"
    if path.startswith("/feed/update/") and len(path) > len("/feed/update/"):
        return "post"
    return "other"


def _linkedin_resolve_cookies():
    """Load LINKEDIN_COOKIES_FILE as httpx cookies for short-link resolve.

    The resolver previously sent NO cookies, so LinkedIn answered the
    anonymous request from a datacenter IP with a login/challenge page
    and the link was rejected as "not a video post" — even though the
    post has a video and cookies are configured. With cookies attached,
    the redirect lands on the real post instead. Returns an
    httpx.Cookies object, or None when no usable cookies file exists.
    Never logs cookie values (only li_at present/MISSING, like the
    config loader). Never raises.
    """
    path = LINKEDIN_COOKIES_FILE
    if not path or not os.path.exists(path):
        return None
    try:
        jar = http.cookiejar.MozillaCookieJar(path)
        jar.load(ignore_discard=True, ignore_expires=True)
        names = {c.name for c in jar}
        if not names:
            return None
        logger.info(
            "LinkedIn cookies attached to short-link resolve "
            f"(li_at={'present' if 'li_at' in names else 'MISSING'})."
        )
        return httpx.Cookies(jar)
    except Exception as e:
        logger.warning(
            "Could not load LinkedIn cookies for short-link resolve: "
            f"{type(e).__name__}"
        )
        return None


async def resolve_linkedin_short_link(url: str, client=None) -> Optional[str]:
    """Resolve a lnkd.in short link to its final linkedin.com post URL.

    HEAD first (follow_redirects=True, max 5 redirects, 10s timeout), GET
    fallback when HEAD fails. The request carries LINKEDIN_COOKIES when
    configured, so LinkedIn serves the real post instead of a login wall.
    Returns:
      - the final URL (query/fragment stripped) when it lands on a
        LinkedIn post — ANY /posts/... or /feed/update/... shape, not
        just the strict activity-<id> form,
      - None when resolution itself failed (timeout, HTTP error, redirect
        loop) OR the redirect landed on a LinkedIn login/checkpoint page
        (the link could not be opened as a post),
      - "" when it resolved fine but is NOT a LinkedIn post (profile,
        company page, jobs, article, home feed, non-LinkedIn host, ...).
    Never raises. Only the stripped URL is logged — never query
    parameters, never cookie values.
    `client` is an injectable httpx-like client for tests; when omitted a
    real httpx.AsyncClient is created and closed here.
    """
    own_client = client is None
    try:
        if own_client:
            client = httpx.AsyncClient(
                timeout=10.0, follow_redirects=True, max_redirects=5,
                headers=_LINKEDIN_RESOLVE_HEADERS,
                cookies=_linkedin_resolve_cookies(),
            )
        final_url = None
        try:
            resp = await client.head(url)
            if 200 <= resp.status_code < 400:
                final_url = str(resp.url)
        except Exception:
            final_url = None
        if final_url is None:
            try:
                resp = await client.get(url)
                if 200 <= resp.status_code < 400:
                    final_url = str(resp.url)
            except Exception:
                return None
        if not final_url:
            return None
        clean = final_url.split("?")[0].split("#")[0]
        host = urlparse(clean).netloc.lower()
        if host not in ("linkedin.com", "www.linkedin.com"):
            logger.info("lnkd.in short link resolved to a non-LinkedIn host; ignoring.")
            return ""
        kind = _linkedin_post_kind(clean)
        if kind == "post":
            logger.info("Resolved lnkd.in short link to a LinkedIn post.")
            return clean
        if kind == "login":
            logger.info("lnkd.in short link resolved to a LinkedIn login page; treating as unreachable.")
            return None
        logger.info("lnkd.in short link resolved to a LinkedIn page that is not a post; ignoring.")
        return ""
    except Exception as e:
        logger.warning(f"Failed to resolve lnkd.in short link: {e}")
        return None
    finally:
        if own_client and client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def handle_linkedin_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-detect LinkedIn post links (video posts only, public posts).

    Mirrors handle_tiktok_message: the generic yt-dlp path
    (download_generic_media via execute_generic_media_download) does the
    work — LinkedIn ships a yt-dlp extractor (LinkedInIE), so no
    platform-specific extraction is needed. lnkd.in short links (the form
    LinkedIn's app share hands out) are resolved to the real post URL
    first — the resolver sends LINKEDIN_COOKIES when configured, so a
    login wall doesn't masquerade as "not a video post"; any resolved
    /posts/... or /feed/update/... URL is attempted, and only clearly
    non-post pages are refused with a friendly message. When
    LINKEDIN_COOKIES is configured (LINKEDIN_COOKIES env var or
    linkedin_cookies.txt, same format as Instagram's), the cookies are
    passed to yt-dlp so logged-in-only posts can download; otherwise a
    999/login-wall error says cookies may help. Cookie contents are
    never logged or shown.
    """
    if not update.message or not update.message.text: return
    user = update.effective_user
    if user and is_maintenance_active_for_user(user.id):
        await update.message.reply_text(MAINTENANCE_NOTICE, parse_mode="HTML"); return

    text = update.message.text.strip()
    match = LINKEDIN_URL_PATTERN.search(text)
    if not match: return
    if should_skip_message(update.message): return
    url = _media_url(match)

    chat_id = update.effective_chat.id
    if not is_downloader_enabled(chat_id, "linkedin"):
        return

    # lnkd.in short links: resolve to the real post URL before anything
    # else, so the button and the downloader both see the real URL.
    if urlparse(url).netloc.lower() in _LINKEDIN_SHORT_HOSTS:
        resolved = await resolve_linkedin_short_link(url)
        if resolved is None:
            await update.message.reply_text(
                fmt_error("I couldn't open that LinkedIn link — it may have expired, or LinkedIn didn't answer. Try sharing the full linkedin.com post link instead."),
                parse_mode="HTML",
                reply_to_message_id=update.message.message_id,
            )
            return
        if resolved == "":
            await update.message.reply_text(
                fmt_error("That LinkedIn link doesn't point to a video post I can download. I can only download videos from public LinkedIn posts."),
                parse_mode="HTML",
                reply_to_message_id=update.message.message_id,
            )
            return
        url = resolved

    cookiefile = LINKEDIN_COOKIES_FILE if (LINKEDIN_COOKIES_FILE and os.path.exists(LINKEDIN_COOKIES_FILE)) else None

    auto_dl = get_download_mode(chat_id)
    if not auto_dl:
        short_id = store_pending_download(url, "LinkedIn")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download LinkedIn Video", callback_data=f"dlmed:{short_id}")]])
        await update.message.reply_text("💼 <b>LinkedIn Link Detected</b>\n<i>Click below to download:</i>", parse_mode="HTML", reply_markup=kb, reply_to_message_id=update.message.message_id)
        return

    await execute_generic_media_download(update.message, url, "LinkedIn", context, cookiefile=cookiefile)


async def handle_pending_download_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle download buttons created in button-prompt mode (dlmed:<short_id>)."""
    query = update.callback_query
    if not query:
        return

    if is_maintenance_active_for_user(query.from_user.id):
        await safe_answer_query(query, "🚧 Bot is currently in maintenance mode. Please try again shortly!", show_alert=True)
        return

    await safe_answer_query(query)
    data = query.data
    if not data or not data.startswith("dlmed:"): return
    short_id = data[6:]
    item = pending_downloads.get(short_id)
    if not item:
        await query.message.reply_text(fmt_error("Download link expired. Please post the link again."))
        return
    url = item["url"]
    platform = item["platform"]
    # Re-check the platform is still enabled for this chat — settings may
    # have changed since the button was shown.
    _platform_key = platform.lower().split("/")[0].strip()
    if _platform_key in ("x",):
        _platform_key = "twitter"
    _chat_id = query.message.chat_id if query.message else None
    if _chat_id is not None and _platform_key in (
        "youtube", "twitter", "twitch", "tiktok", "instagram", "threads", "reddit", "linkedin",
    ) and not is_downloader_enabled(_chat_id, _platform_key):
        await query.message.reply_text(fmt_error(f"{platform} downloads are disabled in this chat."))
        return
    status_msg = await query.message.reply_text(f"⏳ Starting {platform} download...")
    if platform == "Instagram":
        await execute_instagram_download(query.message, url, context, status_msg=status_msg)
    elif platform == "Threads":
        await execute_threads_download(query.message, url, context, status_msg=status_msg)
    else:
        _cookiefile = None
        if platform == "LinkedIn" and LINKEDIN_COOKIES_FILE and os.path.exists(LINKEDIN_COOKIES_FILE):
            _cookiefile = LINKEDIN_COOKIES_FILE
        await execute_generic_media_download(query.message, url, platform, context, status_msg=status_msg, cookiefile=_cookiefile)


