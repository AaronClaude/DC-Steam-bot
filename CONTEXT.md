# Project Context — Steam Sale Discord Bot

This document provides complete technical context for developers and AI assistants working on this repository on any machine.

---

## 1. Overview
A Python (`3.10+`) Discord bot built with `discord.py`, `aiohttp`, and `python-dotenv` that:
- Monitors live Steam game discounts across the **full Steam Store catalog** (8,000+ discounted games) plus featured **Daily Deals** and **Specials**.
- Posts new deals to a configured Discord channel in clean 10-embed batches with prices, discount %, duration countdowns, and clickable Steam store links (`/app/`, `/sub/`, `/bundle/`).
- Announces major Steam seasonal sales from `sales.json` (start banner + 24-hour ending reminder).
- Auto-removes expired deal messages from Discord and auto-prunes expired entries from `seen_deals.json`.
- Provides per-user game watchlists (`/watch` with live Steam autocomplete, `/unwatch`, `/watchlist`), a paginated `/deals` browser (`◀ Prev` / `Next ▶`), `/nextsale`, `/revert`, and `/help`.
- Includes an interactive terminal CLI dashboard (`status`, `check`, `deals`, `revert`, `help`, `quit`) that automatically disables itself when run headless.

---

## 2. Repository & Runtime Files

### Committed Files
| File | Purpose |
| --- | --- |
| `bot.py` | Main bot application (Discord client, Steam API fetchers, scheduler, slash commands, CLI UI). |
| `web_app.py` | `aiohttp.web` server running the Web Dashboard + REST API alongside the Discord bot on `$PORT`. |
| `web/index.html` | Steam-themed responsive web dashboard UI (controls, live logs, settings, watchlist, live deals browser). |
| `Procfile` / `Dockerfile` | Ready-to-publish cloud deployment configs for Render, Railway, and Fly.io. |
| `start_web.bat` | Windows launcher that opens `http://localhost:8080` and starts `web_app.py`. |
| `sales.json` | Editable calendar of major Steam seasonal sales (hot-reloaded on every check). |
| `requirements.txt` | Python dependencies (`discord.py>=2.4`, `aiohttp>=3.9`, `python-dotenv>=1.0`). |
| `.env.example` | Safe environment template copied automatically to `.env` on first run on a new PC. |
| `start_bot.bat` | Windows launcher: checks Python, auto-installs `requirements.txt` if missing, runs `bot.py`, pauses on exit. |
| `.gitignore` | Prevents committing `.env`, runtime JSON state files, and Python cache/venv folders. |
| `README.md` | Quick-start setup guide and command list. |
| `CONTEXT.md` | This architecture and context reference. |

### Local / Ignored Runtime Files (Auto-Generated)
| File | Purpose |
| --- | --- |
| `.env` | **Secret** bot token and local config (never committed). |
| `seen_deals.json` | Deduplication keys for posted deals, seasonal banners, and watchlist pings (auto-pruned). |
| `sent_messages.json` | Tracked Discord message IDs + expiration timestamps for auto-removal and instant `/revert`. |
| `watchlist.json` | Per-game list of Discord user IDs watching that Steam App ID. |

---

## 3. Environment Configuration (`.env`)
| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_TOKEN` | Yes | — | Discord bot token from the Developer Portal. |
| `CHANNEL_ID` | Yes | — | Target Discord text channel ID (numeric). |
| `STEAM_COUNTRY` | No | `PH` | Steam store region/currency code (e.g. `PH`, `US`, `GB`). |
| `MIN_DISCOUNT` | No | `50` | Minimum discount percentage to post in scheduled deal alerts and `/deals`. |
| `CHECK_INTERVAL_MINUTES` | No | `30` | Minutes between scheduled `check_sales()` runs. |
| `MAX_DEALS_PER_CHECK` | No | `50` | Maximum number of new deals posted per check cycle (chunked by 10 embeds/message). |

> If `.env` is missing on startup, `bot.py` auto-creates it from `.env.example` and exits with a prompt to fill in `DISCORD_TOKEN` and `CHANNEL_ID`.

---

## 4. Steam APIs Used
1. **Full Catalog Specials** — `https://api.steampowered.com/IStoreQueryService/Query/v1/`
   - Paginates `only_specials=True`, `min_discount_percent=MIN_DISCOUNT`, `sort=11` (top-selling discounted games).
   - Provides `appid`, `name`, `best_purchase_option` (formatted & cent prices, `discount_pct`, `active_discounts[0].discount_end_date`), and `assets` header images.
2. **Featured Categories** — `https://store.steampowered.com/api/featuredcategories`
   - Merged with full catalog results to capture `cat_dailydeal` (tagged `🔥 Daily Deal`), featured bundles (`/bundle/`), and packages (`/sub/`).
3. **Live Autocomplete Search** — `https://store.steampowered.com/api/storesearch/`
   - Used by `/watch` autocomplete (2.5s timeout to stay within Discord's 3s autocomplete limit).
4. **App Details & Watchlist Prices** — `https://store.steampowered.com/api/appdetails`
   - Used to verify exact Steam App IDs and batch-check `price_overview` (up to 25 App IDs per request) for `watchlist.json`.

---

## 5. Local JSON Schemas

### `sales.json`
```json
[
  {
    "id": "winter-2026",
    "name": "Steam Winter Sale 2026",
    "start": "2026-12-17T18:00:00+00:00",
    "end": "2027-01-04T18:00:00+00:00"
  }
]
```
*(Naive ISO timestamps are automatically normalized to UTC.)*

### `seen_deals.json`
Sorted list of strings:
- `deal:{type}:{id}:{expiration_day}` (or `deal:{type}:{id}` if no expiration)
- `watch:{appid}:{expiration_day}`
- `{sale_id}:announced`, `{sale_id}:ending`

### `sent_messages.json`
```json
[
  { "id": 1234567890123456789, "expires_at": 1796950800 }
]
```
*(Backward-compatible with plain integer ID arrays.)*

### `watchlist.json`
```json
{
  "1091500": {
    "name": "Cyberpunk 2077",
    "users": [111222333444555666]
  }
}
```

---

## 6. Execution Flow & Guardrails

1. **Single-Instance Lock**: Binds `127.0.0.1:47653` at startup to prevent running duplicate bot processes.
2. **Instant Slash Command Sync**: On `on_ready()`, copies commands to each connected guild, syncs them immediately, and clears stale global commands to prevent duplicates.
3. **Scheduled Loop (`check_sales`)**:
   - Prunes expired `deal:*` / `watch:*` keys from `seen_deals.json`.
   - Deletes expired bot messages from Discord (`cleanup_expired_messages`).
   - Fetches current Steam deals (`fetch_deals`), filters out already-seen keys, and sends up to `MAX_DEALS_PER_CHECK` new deals chunked into 10-embed messages (`0.5s` delay between chunks).
   - Posts one-time seasonal sale launch banner and 24-hour ending reminder if a `sales.json` entry is active (picks latest `start` if overlapping).
   - Checks `watchlist.json` and pings watching users when any watched game has `discount_percent > 0`.
4. **Anti-Spam & Crash Safety**:
   - Deal keys round `discount_expiration` to the day (`exp_ts // 86400`) to ignore minor timestamp jitter.
   - All JSON state files are written atomically via `.json.tmp` + `os.replace()` using UTF-8.
   - If `seen_deals.json` is unreadable/corrupted, the check cycle is skipped rather than resetting state and re-spamming.
5. **Instant Revert (`revert_all_messages`)**:
   - Combines tracked IDs from `sent_messages.json` with the last 100 bot-authored messages in channel history.
   - Uses Discord bulk delete (`channel.delete_messages`) for messages `< 14` days old and concurrent individual deletes as fallback, then resets `sent_messages.json` and `seen_deals.json`.
