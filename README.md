# 🌐 Telegram Translation Bot

A feature-rich Telegram bot that auto-translates messages using either a **free engine** (Google Translate) or an **AI engine** (via [OpenRouter](https://openrouter.ai) — access to 100+ models including Gemini, Claude, Llama, and more).

## Features

- 🌍 **Auto-translate** in private chats — just send any text
- 🔀 **Dual engines** — Free (Google Translate) or AI (OpenRouter)
- 🏳️ **Language flags** — visual flag emojis for detected languages
- 📝 **/tr command** — translate in groups by replying to messages
- ⚡ **Smart fallback** — if AI fails, falls back to free engine
- 👮 **Group moderation** — /ban, /promote, /demote for admins
- 📨 **/report** — users can report bugs to bot admins
- 🎨 **Styled card UI** — clean Unicode box-drawing message layout

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure `.env`

```env
TELEGRAM_BOT_TOKEN=your_bot_token_here

# OpenRouter (optional — enables AI engine)
OPENROUTER_API_KEY=sk-or-v1-your_key_here
OPENROUTER_MODEL=google/gemini-2.5-flash

# Admin user IDs (comma-separated Telegram user IDs)
# These users receive /report messages and can use admin commands
ADMIN_USER_IDS=123456789,987654321

# YouTube OAuth (see step 3 below — recommended for reliable downloads)
YOUTUBE_OAUTH_DATA=<base64 token from setup_oauth.py>

# YouTube Data API v3 key (optional — enables reliable song search via /song)
# Without it, song search uses yt-dlp, which YouTube blocks from datacenter IPs.
# Create one at console.cloud.google.com (enable YouTube Data API v3, then
# Credentials -> Create credentials -> API key). Free quota: ~100 searches/day.
YOUTUBE_API_KEY=<your-youtube-data-api-v3-key>

# Auto-pinger (optional — keeps free-tier hosts awake)
PING_URL=https://your-service-url.onrender.com
PING_INTERVAL=60
```

Get your OpenRouter key at [openrouter.ai](https://openrouter.ai).

### 3. Set up YouTube OAuth (one-time, recommended)

YouTube requires authentication for reliable video downloads. Run this locally once:

```bash
python setup_oauth.py
```

It opens YouTube's TV/device OAuth flow — no cookies, no headless browser.
After you sign in, copy the printed `YOUTUBE_OAUTH_DATA` value and add it to
your Render environment variables. yt-dlp will auto-refresh the token on every
download, so you should not need to run this again for months.

> ⚠️ Use a **dedicated Google account** for this — not your personal one.
> Disable 2FA on that account before running the script.

### 4. Run

```bash
python bot.py
```


## Commands

| Command | Description |
|---------|-------------|
| `/start` | Start bot, see current settings |
| `/tr` | Translate text or reply to a message |
| `/target <code>` | Set target language (e.g. `/target es`) |
| `/engine` | Toggle between AI and Free engines |
| `/status` | View your settings and premium status |
| `/help` | Full command list with language codes |
| `/report <text>` | Report a bug to bot admins |
| `/ban` | Ban a user (admin only) |
| `/promote` | Promote to admin (admin only) |
| `/demote` | Demote an admin (admin only) |

## Supported Models (via OpenRouter)

Set `OPENROUTER_MODEL` in `.env` to any model slug from [openrouter.ai/models](https://openrouter.ai/models):

- `google/gemini-2.5-flash` (default — fast & cheap)
- `anthropic/claude-sonnet-4`
- `meta-llama/llama-4-scout`
- `openai/gpt-4o`
- And 100+ more

## Northflank free plan

Use Python 3.12 as in the Docker image. Keep `MAX_CONCURRENT_DOWNLOADS=1`
and `LOW_MEMORY_MODE=1` (the defaults) for 0.1 vCPU / 256 MiB.
The shared queue covers YouTube requests and the main yt-dlp extraction
paths. YouTube attempts run in separate processes. On Linux with cgroup v2,
the worker stops when the sampled working set reaches 232 MiB on a 256 MiB
container. Brief spikes between samples can still exceed the limit.

Low-memory mode skips yt-dlp's JavaScript solver. Some videos or qualities
may be unavailable. The existing pytubefix and configured relay fallbacks
still apply. On larger hosts, install a supported JS runtime and set
`LOW_MEMORY_MODE=0` to allow solving. Keep the bot token and cookies in
runtime secrets.

Run the offline tests and optional public-link check from the repository root.
The live check downloads temporary files and uses ffprobe. It never sends
Telegram messages. The second YouTube check simulates the first client's
failure and reserves 56 MiB to approximate a busier bot.

```sh
docker build -t telegram-free-test .
docker run --rm telegram-free-test python -m unittest discover -s tests -p '*_test.py'
docker run --init --rm --cpus=0.1 --memory=256m --memory-swap=256m -e PYTHONPATH=/app telegram-free-test python tests/live_media.py
```
