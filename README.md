<p align="center">
  <img src="https://cdn.jsdelivr.net/gh/fyaz05/Resources@main/FileToLink/Thunder.jpg" alt="Thunder Logo" width="120">
  <h1 align="center">⚡ Thunder</h1>
</p>

<p align="center">
  <b>High-Performance Telegram File-to-Link Bot for Direct Links & Streaming</b>
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.15-blue?style=for-the-badge&logo=python" alt="Python Version"></a>
  <a href="https://github.com/rjriajul/wzgram"><img src="https://img.shields.io/badge/wzgram-red?style=for-the-badge" alt="wzgram"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/fyaz05/FileToLink?style=for-the-badge&color=green" alt="License"></a>
  <a href="https://t.me/Thunder_Updates"><img src="https://img.shields.io/badge/Telegram-Channel-blue?style=for-the-badge&logo=telegram" alt="Telegram Channel"></a>
</p>

<hr>

## 📑 Table of Contents

- [About The Project](#about-the-project)
- [How It Works](#how-it-works)
- [Features](#features)
- [Configuration](#configuration)
  - [Essential Configuration](#essential-configuration)
  - [Optional Configuration](#optional-configuration)
- [Usage and Commands](#usage-and-commands)
  - [Basic Usage](#basic-usage)
  - [Commands Reference](#commands-reference)
- [Advanced Feature Setup](#advanced-feature-setup)
  - [Token System](#token-system)
  - [Media Link Access](#media-link-access)
  - [URL Shortening](#url-shortening)
  - [Rate Limiting System](#rate-limiting-system)
- [Deployment Guide](#deployment-guide)
  - [Prerequisites](#prerequisites)
  - [Installation](#installation)
  - [Quick Deploy](#quick-deploy)
    - [Deploy to Koyeb](#deploy-to-koyeb)
    - [Deploy to Render](#deploy-to-render)
    - [Deploy to Railway](#deploy-to-railway)
    - [Deploy to Heroku](#deploy-to-heroku)
  - [Reverse Proxy Setup](#reverse-proxy-setup)
- [Support & Community](#support--community)
  - [Troubleshooting & FAQ](#troubleshooting--faq)
  - [Contributing](#contributing)
- [License](#license)
- [Acknowledgments](#acknowledgments)

<hr>

## About The Project

**Thunder** is a Telegram bot that turns files into high-speed direct links for streaming and downloading. Share files via HTTP(S) links without downloading them through Telegram first.

### 💡 Perfect For

- 🚀 Bypassing Telegram's built-in download speed limits
- ☁️ Unlimited cloud storage with fast streaming and download links
- 🎬 Content creators sharing media files
- 👥 Communities distributing resources
- 🎓 Educational platforms sharing materials

## How It Works

```
User Uploads File → Telegram Bot → Forwards to Channel → Generates Direct Link → Direct Download / Streaming
```

1. **Upload** → User sends any file to the bot.
2. **Store** → The bot forwards the file to your private storage channel (`BIN_CHANNEL`), where it is permanently saved to generate the link.
3. **Generate** → A unique, permanent link is created.
4. **Stream/Download** → Anyone with the link can stream or download the file directly in their browser.
5. **Balance** → Multi-client support distributes the load for high availability.

## Features

#### Core Functionality

- ✅ **Direct Link Generation** - Convert any Telegram file into a direct HTTP(S) link.
- ✅ **Permanent Links** - Links remain active as long as the file exists in the storage channel.
- ✅ **Browser Streaming & Downloading** - Stream media directly or download files at high speed without a Telegram client.
- ✅ **All File Types** - Supports video, audio, documents, images, and any other file format.
- ✅ **Batch Processing** - Generate links for multiple files at once with a single command.

#### Performance & Scalability

- ✅ **Multi-Client Support** - Distributes traffic across multiple Telegram bots to avoid limits and increase throughput.
- ✅ **Async Architecture** - Built with `aiohttp` and `asyncio` for non-blocking, high-performance operations.
- ✅ **MongoDB Integration** - Ensures persistent and reliable data storage.

#### Security & Control

- 🔐 **Token-Gated Links** - Time-limited tokens control who can generate links through the bot.
- 🛡️ **Admin Controls** - Full suite of commands for user and bot management.
- 👤 **User Authentication** - Require users to join a specific channel before they can use the bot.
- ✅ **Channel/Group Support** - Fully functional in private chats, groups, and channels.

#### Customization

- 🌍 **Custom Domain** - Serve files from your own domain for a professional look.
- 🔗 **URL Shortening** - Integrate with URL shortener services for clean, shareable links.
- 🎨 **Custom Templates** - Personalize messages sent by the bot to match your brand.
- 📈 **Media Info Display** - Shows file size, duration, and format details in the response message.

## Configuration

Process environment variables take precedence over `config.env` (set `CONFIG_FILE` for a
custom path; `/etc/secrets/config.env` is checked automatically if local `config.env` is
absent). On Heroku and container platforms, set individual config vars or pass a
base64-encoded `config.env` via `CONFIG_ENV_B64` (direct env vars still win).

### Essential Configuration

| Variable | Description | Example |
| :--- | :--- | :--- |
| `API_ID` | Telegram API ID | `12345678` |
| `API_HASH` | Telegram API Hash | `abc123def456` |
| `BOT_TOKEN` | Bot token from @BotFather | `123456:ABCdefGHI` |
| `BIN_CHANNEL` | Storage channel ID | `-1001234567890` |
| `OWNER_ID` | Owner user ID | `12345678` |
| `DATABASE_URL` | MongoDB connection | `mongodb+srv://...` |
| `FQDN` | Domain/IP address | `f2l.thunder.com` |
| `HAS_SSL` | HTTPS enabled | `True` or `False` |
| `PORT` | Server port | `8080` |
| `HIDE_PORT` | Hide port in URLs | `True` or `False` |

### Optional Configuration

The old names `NAME`, `CHANNEL`, `NO_PORT` and `SHORTEN_ENABLED` still work; the new ones are
`DATABASE_NAME`, `CHANNEL_LINKS`, `HIDE_PORT` and `SHORTEN_TOKEN_LINKS`.

<details>
<summary>Optional Configuration Details</summary>

| Variable | Description | Default |
| :--- | :--- | :--- |
| `MULTI_TOKEN1` | Additional bot token 1 (use MULTI_TOKEN1, MULTI_TOKEN2, etc.) | *(empty)* |
| `FORCE_CHANNEL_ID` | Required channel join | *(empty)* |
| `MAX_BATCH_FILES` | Maximum files in batch processing | `50` |
| `CHANNEL_LINKS` | Create links for files posted in channels where the bot is an admin | `False` |
| `BANNED_CHANNELS` | Blocked channel IDs | *(empty)* |
| `SLEEP_THRESHOLD` | Longest flood wait the Telegram library sleeps out itself, in seconds; some calls always allow 60 | `30` |
| `OPERATION_SETUP_DEADLINE` | Wall-clock limit for peer resolution, metadata fetch and the first media chunk | `360` |
| `STREAM_IDLE_TIMEOUT` | Abort a stream after this many seconds without progress; also caps a flood sleep, not the total download | `60` |
| `MAX_CONCURRENT_STREAMS_TOTAL` | Process-wide active stream cap; `auto` scales to token count (min `16`), numeric overrides, `0` disables; overflow returns `429 + Retry-After` | `auto` (`16` min) |
| `MAX_CONCURRENT_CLIENT_STARTUPS` | Concurrent secondary client starts at boot; `0` disables the bound | `4` |
| `WORKERS` | Async workers | `8` |
| `DATABASE_NAME` | MongoDB database name (unsafe chars become `_`) | `ThunderF2L` |
| `BIND_ADDRESS` | Bind address | `0.0.0.0` |
| `PING_INTERVAL` | Ping interval (seconds) | `840` |
| `CHANNEL_WATCH_INTERVAL` | Recheck storage-channel access this often, in seconds; `0` disables | `3600` |
| `TOKEN_ENABLED` | Enable tokens | `False` |
| `SHORTEN_TOKEN_LINKS` | URL shortening for tokens | `False` |
| `SHORTEN_MEDIA_LINKS` | URL shortening for media | `False` |
| `TOKEN_TTL_HOURS` | Token validity duration in hours | `24` |
| `URL_SHORTENER_API_KEY` | Shortener API key | *(empty)* |
| `URL_SHORTENER_SITE` | Shortener service | *(empty)* |
| `SET_COMMANDS` | Auto-set bot commands | `True` |
| `RATE_LIMIT_ENABLED` | Enable rate limiting | `False` |
| `MAX_FILES_PER_PERIOD` | Files per window | `2` |
| `RATE_LIMIT_PERIOD_MINUTES` | Time window | `1` |
| `MAX_QUEUE_SIZE` | Queue size | `100` |
| `MAX_QUEUE_PER_USER` | Queued requests per user, capped at `MAX_QUEUE_SIZE - 1`; channel posts are exempt | `10` |
| `GLOBAL_RATE_LIMIT` | Global limiting | `False` |
| `MAX_GLOBAL_REQUESTS_PER_MINUTE` | Global limit | `4` |
| `SELF_UPDATE_ENABLED` | Allow self-update; container images and Heroku dynos disable it | `True` (`False` in the image) |
| `UPSTREAM_REPO` | Git repo to self-update from; a missing checkout is initialised from it on first update | `""` (`https://github.com/fyaz05/FileToLink` in `config_sample.env`) |
| `UPSTREAM_BRANCH` | Branch `UPSTREAM_REPO` updates from | `main` |
| `CONFIG_FILE` | Custom path to a `config.env` file | `config.env` (or `/etc/secrets/config.env`) |
| `CONFIG_ENV_B64` | Base64-encoded `config.env` payload (direct env vars win) | *(empty)* |

</details>

### Streaming Dependency Settings

Read by wzgram from the environment; restart after changes. `WZGRAM_MAX_READ_AHEAD` accepts `auto` (resolved before wzgram import) or a positive integer; the other variables should be positive integers. Thunder validates `WZGRAM_MAX_READ_AHEAD` at startup; invalid `WZGRAM_DL_*` or `WZGRAM_UPLOAD_*` values fail inside wzgram when a transfer starts.

| Variable | Default | Effect |
| :--- | :--- | :--- |
| `WZGRAM_DL_POOL_BOT` | `5` | Media sessions requested per transfer and DC; each client/DC shares one pool across its active transfers, capped at `16` sessions. |
| `WZGRAM_DL_WORKERS_BOT` | `3` | Chunk workers per transfer, up to `WZGRAM_DL_POOL_BOT × WZGRAM_DL_WORKERS_BOT` and bounded by remaining chunks, assigned round-robin across the pool. |
| `WZGRAM_DL_RATE_BOT` | `16` | Initial `GetFile` requests/s per transfer; adapts up to `max(rate, 150)`. CDN redirects use a fixed bucket. |
| `WZGRAM_DL_BURST_BOT` | `8` | Burst size for the download buckets (adaptive `GetFile` and fixed CDN). |
| `WZGRAM_MAX_READ_AHEAD` | `auto` (`max(64, 16 × tokens)`) | 1 MiB read-ahead chunks shared process-wide by all clients; auto scales with token count before wzgram import. |

`save_file` shares the read-ahead budget (1 slot per 512 KiB), uses a fixed burst of `16`, and paces bot uploads with `WZGRAM_UPLOAD_RATE_BOT` and non-premium user uploads with `WZGRAM_UPLOAD_RATE_USER` (both default `32`; adapt up to `max(rate, 300)`); premium user sessions skip pacing.

Thunder uses `max_concurrent_transmissions=1000` and leaves wzgram `rate_limits` unset. Admission allows 8 streams per client (`503 + Retry-After`) and up to `MAX_CONCURRENT_STREAMS_TOTAL` process-wide (`429 + Retry-After`, `0` disables). With the 16-stream minimum cap, global `429` needs at least 3 active clients.

Requests for one file stay on the client that last served it while its load allows. If that client fails, or delivers nothing for 15 seconds (8 for a replacement), the stream continues on another client from the same byte. On a slow server link the wait is longer. A failed client is picked last for 60 seconds, and `resources.stream_failures` in `/status` counts failures per client since start.

**Tuning:** defaults scale with configured token count `N` (primary plus valid `MULTI_TOKEN` slots): stream cap `max(16, N)`, read-ahead `max(64, 16 × N)`. Set `auto` or leave unset for this; set a number to override. Each token sustains about `15 MiB/s`; size tokens to the link (`≈ link MiB/s / 15`). Short 4-chunk requests use ~3 read-ahead slots; long streams use ~15, so auto fits one long stream per token (`80`/`160`/`240`/`400`/`768` for 5/10/15/25/48 tokens).

## Usage and Commands

### Basic Usage

1. **Start** → Send `/start` to the bot.
2. **Authenticate** → Join required channels (if configured).
3. **Upload** → Send any media file.
4. **Receive** → Get a direct streaming and download link.
5. **Share** → Anyone can access the file via the link.

### Commands Reference

#### User Commands

| Command | Description |
| :--- | :--- |
| `/start` | Start the bot and get a welcome message. Also used for token activation. |
| `/link` | Generates a link. For batches, **reply to the first file** of a group and specify the count. **Example:** `/link 5` will process that file and the next four. |
| `/dc` | Get the data center (DC) of a user or file. Use `/dc id`, or reply to a file or user. |
| `/ping` | Check if the bot is online and measure response time. |
| `/about` | Get information about the bot. |
| `/help` | Show help and usage instructions. |

#### Admin Commands

| Command | Description |
| :--- | :--- |
| `/status` | Check bot status, uptime, and resource usage. |
| `/broadcast` | Send a message to all users (supports text, media, buttons). |
| `/stats` | View usage statistics and analytics. |
| `/ban` | Ban a user or channel (reply to message or use user/channel ID). |
| `/unban` | Unban a user or channel. |
| `/log` | Send bot logs. |
| `/restart` | Restart the bot. |
| `/shell` | Execute a shell command. |
| `/doctor` | Re-check the whole configuration without restarting. |
| `/users` | Show total number of users. |
| `/authorize` | Permanently authorize a user to use the bot (bypasses token system). |
| `/deauthorize` | Remove permanent authorization from a user. |
| `/listauth` | List all permanently authorized users. |

<details>
<summary><h4>BotFather Commands Setup</h4></summary>

```text
start - Initialize bot
link - Generate direct link
dc - Get data center info
ping - Check bot status
about - Bot information
help - Show help guide
status - [Admin] System status
stats - [Admin] Usage statistics
broadcast - [Admin] Message all users
ban - [Admin] Ban user
unban - [Admin] Unban user
users - [Admin] User count
authorize - [Admin] Grant access
deauthorize - [Admin] Revoke access
listauth - [Admin] List authorized
log - [Admin] Send bot logs
restart - [Admin] Restart the bot
shell - [Admin] Execute shell command
doctor - [Admin] Re-check the configuration without restarting
```

</details>

## Advanced Feature Setup

### Token System

`TOKEN_ENABLED` controls who may generate links through the bot. It does not
protect the generated media URLs: anyone who has a link can stream or download
the file (see [Media Link Access](#media-link-access)).

1. Set `TOKEN_ENABLED=True` in your `config.env`.
2. Users receive automatic tokens on first use.
3. Admins can grant permanent authorization with `/authorize` to bypass tokens.
4. Tokens include activation links.

### Media Link Access

Media URLs (`/d/<token>/<name>`, `/s/<token>/<name>`, `/w/<token>/<name>`, and
the older `/f/<hash>/<name>` / `/watch/f/<hash>/<name>` compatibility links)
have no authentication: possession of the URL is the only capability. Legacy
`/<hash><message-id>/...` and `/watch/<hash><message-id>/...` links were
removed and now return `404`.
`TOKEN_ENABLED`, `/authorize` and the URL shortener apply to link generation
inside the bot, not to media delivery. Download responses are long-lived
(`Cache-Control: public, max-age=31536000`, one year) and readable from any
origin (`Access-Control-Allow-Origin: *`); preview HTML is not cached. Treat
every link as a secret and share it only with the intended recipients.

Canonical metadata is cached per process for 10 minutes without refresh (4096
entries); reuse refreshes expiry. Run one bot process per database; another
process can serve a replaced message ID until its entry expires or refreshes.

Access checks are cached per process too. `/ban`, `/unban`, `/authorize` and
`/deauthorize` apply at once in the process that runs them; another process sees
a ban change within 60 seconds and an authorization change within 5 minutes. A
confirmed `FORCE_CHANNEL_ID` membership is reused for 5 minutes, so a user who
leaves keeps access that long; a refusal is always rechecked.

### URL Shortening

Configure URL shortening for cleaner links:

```env
SHORTEN_TOKEN_LINKS=True
SHORTEN_MEDIA_LINKS=True
URL_SHORTENER_API_KEY=your_api_key
URL_SHORTENER_SITE=shortener.example.com
```

Cloudflare JavaScript challenges are not solved; such shorteners fall back to the original URL.
Successful short links are reused for 24 hours per site, API key and URL; failures are retried.

### Rate Limiting System

Thunder uses a multi-tier rate limiting system:

#### **Priority Queue Architecture**

- **Owner Priority**: Bypasses all rate limits.
- **Authorized Users**: Dedicated priority queue, faster processing.
- **Regular Users**: Standard queue with fair scheduling.

#### **Multi-Level Rate Limiting**

- **Per-User Limits**: Configurable files per time window; every message requested in a `/link` batch counts, and the next request waits only if no slot is left.
- **Global Limits**: System-wide request throttling.
- **Sliding Window**: Time-based limiting with automatic cleanup.

#### **Smart Queue Management**

- **Automatic Re-queuing**: Rate-limited requests are re-queued; the next request within its limits runs first, so one over-limit user does not hold up the rest.
- **Queue Size Limits**: Configurable max queue size, in total and per user.
- **Flood Protection**: Guards against Telegram flood waits.

## Deployment Guide

Covers setup from prerequisites to production.

### Prerequisites

| Requirement | Description | Source |
| :--- | :--- | :--- |
| Python 3.15 | Programming language | [python.org](https://python.org) |
| MongoDB | Database | [mongodb.com](https://mongodb.com) |
| Telegram API | API credentials | [my.telegram.org](https://my.telegram.org/apps) |
| Bot Token | From @BotFather | [@BotFather](https://t.me/BotFather) |
| Public Server | VPS/Dedicated server | Any provider |
| Storage Channel | For file storage | Create in Telegram |

### Installation

#### Docker Installation (Recommended)

The image reads runtime environment variables; env files are excluded from the build.

```bash
# 1. Clone repository
git clone https://github.com/fyaz05/FileToLink.git
cd FileToLink

# 2. Set values in your shell or secret manager
export API_ID="12345678"
export API_HASH="your_api_hash"
export BOT_TOKEN="your_bot_token"
export BIN_CHANNEL="-1001234567890"
export OWNER_ID="12345678"
export DATABASE_URL="mongodb+srv://user:password@cluster.example.com/thunder"
export FQDN="bot.example.com"
export HAS_SSL="True"
export HIDE_PORT="True"
export PORT="8080"

# 3. Build and run; -e passes the current values without baking them into the image
docker build -t thunder .
docker run -d --stop-timeout 60 --name thunder -p 8080:8080 \
  -e API_ID -e API_HASH -e BOT_TOKEN -e BIN_CHANNEL -e OWNER_ID \
  -e DATABASE_URL -e FQDN -e HAS_SSL -e HIDE_PORT -e PORT thunder
```

On managed container platforms, set these values in platform config vars rather than
baking secrets into the repository or image. `--stop-timeout 60` gives the web server
and request executor time to drain (`docker stop` defaults to 10s).

Local runs use uid `10001`; Heroku assigns a different non-root UID. Logs and Telegram
sessions under `/tmp/thunder` are ephemeral. `SELF_UPDATE_ENABLED` defaults off and
the image lacks `.git`/Git, so redeploy instead of restarting to update.

For a source-only install (no `.git`), the first self-update creates a checkout from
`UPSTREAM_REPO`. Generated files (`config.env`, logs, sessions, venvs) are preserved;
local `.py` edits are replaced. Containers and dynos still require a redeploy.

<details>
<summary>Alternative: mount a local config.env</summary>

```bash
cp config_sample.env config.env
chmod 600 config.env
nano config.env

# Linux: only when host uid/gid 10001 is dedicated (no rootless/userns-remap).
sudo setfacl -m u:10001:r config.env
# If ACLs are unavailable, use the container's dedicated gid instead:
# sudo chgrp 10001 config.env
# chmod 640 config.env

docker run -d --stop-timeout 60 --name thunder -p 8080:8080 \
  -v "$PWD/config.env:/app/config.env:ro" thunder
```

PowerShell: `-v "${PWD}\config.env:/app/config.env:ro"`. Keep `config.env` private
from other local accounts; avoid `chmod 644` on shared hosts. The mounted file must
be readable by uid `10001`; environment variables avoid this permission constraint.

</details>

<details>
<summary>Alternative: generate a Docker environment file</summary>

`docker run --env-file` passes values verbatim (unlike Docker Compose's
`env_file`), so keep values bare with no trailing comments, as in
`config_sample.env`. For a file that still has quotes or inline comments,
generate a clean file with `python-dotenv`:

```bash
env_file=$(mktemp /tmp/thunder-docker.XXXXXX)
trap 'rm -f "$env_file"' EXIT
python3 -c "from dotenv import dotenv_values as d; [print(f'{k}={v}') for k, v in d('config.env').items() if v is not None]" > "$env_file"
docker run -d --stop-timeout 60 --name thunder -p 8080:8080 --env-file "$env_file" thunder
rm -f "$env_file"
trap - EXIT
```

Needs `python-dotenv` locally (`pip install python-dotenv`). Keep the generated file
outside the repository and remove it after Docker has read it.

</details>

<details>
<summary>Manual Installation</summary>

```bash
# 1. Clone repository
git clone https://github.com/fyaz05/FileToLink.git
cd FileToLink

# 2. Setup virtual environment
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure
cp config_sample.env config.env
nano config.env

# 5. Run bot
python -m Thunder
```

> **Tip:** Start with the essential config to get running, then add optional features.

</details>

## Quick Deploy

### Deploy to Koyeb

[![Deploy to Koyeb](https://www.koyeb.com/static/images/deploy/button.svg)](https://app.koyeb.com/deploy?type=docker&image=docker.io/fyaz05/thunder:latest&name=thunder&ports=8080;http;/&env[API_ID]=&env[API_HASH]=&env[BOT_TOKEN]=&env[BIN_CHANNEL]=&env[OWNER_ID]=&env[DATABASE_URL]=&env[FQDN]=)

To add more environment variables after deployment, use the Koyeb dashboard under **Settings** → **Environment Variables**.

### Deploy to Render

1. Open [Render Dashboard](https://dashboard.render.com) → **New** → **Web Service**
2. Choose **Existing Image**: `fyaz05/thunder:latest`
3. Add your environment variables (or upload `config.env` as a **Secret File** at `/etc/secrets/config.env`, or set `CONFIG_ENV_B64`)
4. Click **Deploy**

### Deploy to Railway

1. Open [Railway](https://railway.app) → **New Project** → **Deploy Service**
2. Choose **Docker Image**: `fyaz05/thunder:latest`
3. Add your environment variables
4. Click **Deploy**

### Deploy to Heroku

<a href="https://colab.research.google.com/github/fyaz05/Resources/blob/main/FileToLink/FileToLink_Heroku_Deploy.ipynb"><img src="https://colab.research.google.com/assets/colab-badge.svg" alt="Open In Colab" height="40"></a>

Deploy a branch or your own fork.
Manual steps below.

> **Note:** Cedar only; Fir does not support the `container` stack.

1. Install the [Heroku CLI](https://devcenter.heroku.com/articles/heroku-cli) and login.
2. Create a Cedar-generation app in the EU region (required for GDPR compliance):
   ```bash
   heroku create your-app-name --region eu
   heroku stack:set container
   ```
   Note the address `heroku create` prints; new apps get a random suffix, as in step 3.
3. Set config vars (changing one restarts the app; `PORT` is injected — do not set it):
   ```bash
   heroku config:set API_ID="your_id" API_HASH="your_hash" BOT_TOKEN="your_token" \
     BIN_CHANNEL="-100xxx" OWNER_ID="your_id" FQDN="your-app-name-1234567890ab.herokuapp.com" \
     HAS_SSL="True" HIDE_PORT="True"
   ```
   Or upload an entire local `config.env` (including MongoDB `&` URLs; Heroku's dynamic `PORT` still overrides `config.env`):
   ```bash
   heroku config:set CONFIG_ENV_B64="$(base64 < config.env | tr -d '\n')"
   ```
4. If setting vars individually, set `DATABASE_URL` via the Heroku Dashboard or API (ampersand in MongoDB URL causes shell issues).
5. Deploy with Git; `heroku.yml` builds the Dockerfile, and Heroku starts the image's `CMD`:
   ```bash
   heroku git:remote -a your-app-name
   git push heroku main
   ```
6. Scale the dyno:
   ```bash
   heroku ps:scale web=1
   ```
7. A dyno restart keeps the current image: there is no `.git`, so self-update is
   skipped. Push updated code and redeploy.

> **Heroku:** HTTPS via `FQDN` set to the address from `heroku domains` + `HAS_SSL=True` (`FQDN` is optional with [dyno metadata](https://devcenter.heroku.com/articles/dyno-metadata) enabled); `PORT` is injected, `USER`/`EXPOSE` ignored, UID is non-root. `SIGTERM`→`SIGKILL` is ~30s (R12): cleanup caps (~25s total incl. 2s DB + 2s shortener reserves) reduce risk, not eliminate it. `/tmp/thunder` is ephemeral. See [Configuration](#configuration).

## Reverse Proxy Setup

<details>
<summary>Reverse Proxy Guide</summary>

Sets up a secure **NGINX** reverse proxy for the streaming bot with **Cloudflare SSL**.

---

#### ✅ What You Need

- A **VPS or server** running Ubuntu/Debian with NGINX installed.
- Your **file streaming bot** running on a local port (e.g., `8080`).
- A **subdomain** (e.g., `f2l.thunder.com`) set up in **Cloudflare**.
- **Cloudflare Origin Certificate** files: `cert.pem` and `key.key`.

---

#### 🔐 Step 1: Configure Cloudflare

- **DNS**: Add an `A` record for your subdomain pointing to your server's IP. Ensure **Proxy Status** is **Proxied (orange cloud)**.
- **SSL**: In the **SSL/TLS** tab, set the encryption mode to **Full (strict)**.

---

#### 🛡️ Step 2: Set Up SSL Certificates on Server

Create a folder, place `cert.pem` and `key.key` inside, and secure the private key.

```bash
sudo mkdir -p /etc/ssl/cloudflare/f2l.thunder.com
# Move/copy your cert.pem and key.key files into this directory
sudo chmod 600 /etc/ssl/cloudflare/f2l.thunder.com/key.key
sudo chmod 644 /etc/ssl/cloudflare/f2l.thunder.com/cert.pem
```

---

#### 🛠️ Step 3: Create NGINX Configuration

Create `/etc/nginx/sites-available/f2l.thunder.conf` with the following, replacing `f2l.thunder.com` and `8080`:

```nginx
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name f2l.thunder.com;

    # SSL Configuration
    ssl_certificate     /etc/ssl/cloudflare/f2l.thunder.com/cert.pem;
    ssl_certificate_key /etc/ssl/cloudflare/f2l.thunder.com/key.key;

    # Basic security
    add_header X-Frame-Options DENY;
    add_header X-Content-Type-Options nosniff;

    location / {
        # Forward requests to your bot
        proxy_pass http://localhost:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # Settings for file streaming
        proxy_buffering off;
        proxy_request_buffering off;
        client_max_body_size 0;
    }
}

# Redirect HTTP to HTTPS
server {
    listen 80;
    listen [::]:80;
    server_name f2l.thunder.com;
    return 301 https://$host$request_uri;
}
```

---

#### 🔄 Step 4: Test and Apply Changes

Enable the configuration, test it, and reload NGINX.

```bash
sudo ln -s /etc/nginx/sites-available/f2l.thunder.conf /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

Your reverse proxy now streams files securely behind Cloudflare!

> **Caching note:** new routes separate disposition by path (`/d/` for
> `attachment`, `/s/` for `inline`, `/w/` for preview HTML), so proxies can
> cache by path without query strings. Only well-formed `video/*`, `audio/*`,
> and `image/*` types (excluding SVG and other `+xml` types) honor `inline`;
> unsafe, unknown, and missing types stay `attachment`. Older `/f/...`
> compatibility URLs still accept `?disposition=inline|attachment`, so if those
> are cached behind a CDN or proxy, keep the query string in the cache key.

</details>

## Support & Community

### Troubleshooting & FAQ

#### **Initial Setup**

**Q: Why isn't my bot responding after setup?**
A: Usually a configuration issue. Check:

1. **Verify config**: Set `API_ID`, `API_HASH`, `BOT_TOKEN`, `BIN_CHANNEL`, `DATABASE_URL`. Locally use `config.env`; containers use `CONFIG_ENV_B64` or `CONFIG_FILE`.
2. **Use environment settings**: Do not edit `vars.py` or `config_sample.env`. Process environment values always override `config.env`.
3. **Check Logs**: Review console logs on your server or host (Koyeb, Render, Heroku) for startup errors.

**Q: The bot reports a configuration problem and does not start. What now?**
A: Fix all listed problems at once. On a running bot, `/doctor` reruns the checks.
Run `python -m Thunder --check` to validate without serving; it excludes the public-URL probe.
Normal starts show problems unless `--verbose` is set.

Startup checks Telegram credentials, channel rights, database writes, owner ID,
secondary tokens, shortener, and the public `/status` reply after the server binds.
Unambiguous values are corrected and reported.

`/status` exposes cached startup counts only: `server.status` is `ready` or `degraded`,
and `configuration` has `passed`, `warnings`, `failures`, `indexes_ok`, `ready`, and
`degraded`. Any warning (including the optional shortener) or failed index build
degrades readiness.

**Q: What do I use for the `FQDN` variable?**
A: It's the public URL or IP address of your bot.

- **With a Domain**: Use your subdomain (e.g., `f2l.thunder.com`).
- **On Koyeb/Render/Heroku**: Use the public URL provided by the platform.
- **On a VPS**: Use your server's public IP address.

**Q: Why are my links not working on a VPS?**
A: The URL must include the port (e.g., `http://YOUR_VPS_IP:8080`). Set `HIDE_PORT=False` in `config.env` and allow traffic through that port on your server.

#### **Common Errors**

**Q: Why are my links showing a "Resource Not Found" error or not working?**
A: The bot can't access the file. Check:

1. **Invalid Token**: Your `BOT_TOKEN` or one of the `MULTI_TOKEN`s might be wrong; verify with @BotFather.
2. **Missing Admin Rights**: The bot and **all** your client accounts must be **administrators** in the `BIN_CHANNEL`.
3. **File Deleted**: The link breaks if the file was deleted from `BIN_CHANNEL`.

**Q: Why isn't video or audio playing correctly in my browser?**
A: Your browser likely doesn't support the file's audio or video format (codec). This is a browser limitation, not a bot issue.

- **Solution**: Copy the link and play it in a dedicated media player: **VLC Media Player**, **MX Player**, **PotPlayer**, **IINA**, or **MPV**.

**Q: Why does the bot sometimes become unresponsive?**
A: Likely a **Telegram Flood Wait**: Telegram temporarily limits accounts making too many requests. The bot pauses automatically and resumes once the limit lifts.

**Q: The log shows `Connection closed by the server` or `Waiting for N seconds`. Is something broken?**
A: Not if downloads work. Telegram is limiting downloads, or connections to it are dropping, and the bot retries.
Repeats are counted in one `Telegram repeats, last 60s: ...` line. If downloads are slow, use fewer
parallel connections and make sure no other deployment uses the same bot tokens.

**Q: On shutdown I see `Task was destroyed but it is pending!` — is something broken?**
A: Not if `✓ Database connection closed` printed first. The warning comes from
library session workers closing during teardown.

#### **Performance**

**Q: How can I fix slow download and streaming speeds?**
A: Try:

- **Add More Clients**: Best fix. Add `MULTI_TOKEN`s to distribute load and raise throughput.
- **Use DC4 Accounts**: Accounts from **Data Center 4 (DC4)** often have the fastest connection; check with `/dc`.
- **Upgrade Your Server**: A slow network bottlenecks speeds; consider a better VPS plan.

#### **Bot Usage**

**Q: How do I generate links for multiple files at once?**
A: `/link` processes files sent in sequence. **Reply to the first file** with the command and total count.

- **Example**: For 5 files, reply to the first with `/link 5`.

**Q: Can I mix tokens from different accounts and data centers?**
A: Yes. Mixing clients across accounts and data centers (DC1, DC4, DC5) improves performance and reliability.

### Contributing

Contributions welcome. To contribute:

1. Fork the repository.
2. Create a new feature branch (`git checkout -b feature/amazing-feature`).
3. Make your change and run the suite, linter, and type checker:
   ```bash
   pip install -r requirements-dev.txt
   python -m pytest -q -n auto
   python -m ruff check .
   python -m ty check
   ```
4. Commit your changes (`git commit -m 'Add some amazing feature'`).
5. Push to the branch (`git push origin feature/amazing-feature`).
6. Open a Pull Request.

CI runs the suite on Linux and Windows, type-checks with `ty` on Linux, then builds the image once all pass.

## License

Licensed under [Apache License 2.0](LICENSE).

## Acknowledgments

- [wzgram](https://github.com/rjriajul/wzgram) - Telegram MTProto API Framework
- [aiohttp](https://github.com/aio-libs/aiohttp) - Asynchronous HTTP Client/Server
- [PyMongo](https://github.com/mongodb/mongo-python-driver) - Asynchronous MongoDB Driver
- [WarpCrypto](https://github.com/rjriajul/warpcrypto) - High-performance cryptography library (Rust)

## ⚠️ Disclaimer

Not affiliated with Telegram. Use responsibly and in compliance with Telegram's Terms of Service and applicable local regulations.

---

<p align="center">
  <b>⭐ Star this project if you find it useful!</b><br>
  <a href="https://github.com/fyaz05/FileToLink/issues/new">Report Bug</a> •
  <a href="https://github.com/fyaz05/FileToLink/issues/new">Request Feature</a>
</p>
