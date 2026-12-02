# Project Context — Steam Sale Discord Bot

This document provides complete technical context for developers and AI assistants working on this repository on any machine.

---

## 1. Overview
A Python (`3.10+`) Discord bot built with `discord.py`, `aiohttp`, and `python-dotenv` that:
- Monitors live Steam game discounts across the **full Steam Store catalog** (8,000+ discounted games) plus featured **Daily Deals** and **Specials**.
- Posts new deals to **multiple configured Discord channels across different servers** in clean 10-embed batches with prices, discount %, duration countdowns, and clickable Steam store links (`/app/`, `/sub/`, `/bundle/`).
- Announces major Steam seasonal sales from `sales.json` (start banner + 24-hour ending reminder) per channel.
- Auto-removes expired deal messages across all tracked channels and auto-prunes expired entries from `seen_deals.json`.
- Provides per-server, per-user game watchlists (`/watch` with live Steam autocomplete, `/unwatch`, `/watchlist`), channel management (`/addchannel`, `/removechannel`, `/channels`), a paginated `/deals` browser (`◀ Prev` / `Next ▶`), `/nextsale`, server-scoped `/revert`, and `/help`.
- Includes an interactive terminal CLI dashboard (`status`, `channels`, `add`, `remove`, `check`, `deals`, `revert`, `help`, `quit`) that automatically disables itself when run headless.

---

## 2. Repository & Runtime Files

### Committed Files
| File | Purpose |
| --- | --- |
| `bot.py` | Main bot application (Discord client, Steam API fetchers, scheduler, slash commands, CLI UI). |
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
| `channels.json` | Dynamically managed alert channel IDs across servers (combined with `.env` `CHANNEL_IDS` / `CHANNEL_ID`). |
| `seen_deals.json` | Per-channel deduplication keys for posted deals, seasonal banners, and watchlist pings (auto-pruned). |
| `sent_messages.json` | Tracked Discord message IDs, `channel_id`, and expiration timestamps for auto-removal and scoped `/revert`. |
| `watchlist.json` | Per-game list of watchers (`user_id` + `guild_id`) so pings only fire in the server where a user watched the game. |

---

## 3. Environment Configuration (`.env`)
| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_TOKEN` | Yes | — | Discord bot token from the Developer Portal. |
| `CHANNEL_IDS` | No | *(empty)* | Comma- or whitespace-separated Discord channel IDs across one or more servers. Can also be managed live via `/addchannel` & `/removechannel`. |
| `CHANNEL_ID` | No | *(empty)* | Legacy single-channel (or comma-separated) alias merged with `CHANNEL_IDS`. |
| `STEAM_COUNTRY` | No | `PH` | Steam store region/currency code (e.g. `PH`, `US`, `GB`). |
| `MIN_DISCOUNT` | No | `50` | Minimum discount percentage to post in scheduled deal alerts and `/deals`. |
| `CHECK_INTERVAL_MINUTES` | No | `30` | Minutes between scheduled `check_sales()` runs. |
| `MAX_DEALS_PER_CHECK` | No | `50` | Maximum number of new deals posted per check cycle per channel (chunked by 10 embeds/message). |

> If `.env` is missing on startup, `bot.py` auto-creates it from `.env.example` (or a default template) and exits with a prompt to fill in `DISCORD_TOKEN`.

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

### `channels.json`
```json
{
  "channels": [111111111111111111, 222222222222222222],
  "removed_env": []
}
```
Active alert channels are computed as `(ENV_CHANNEL_IDS - removed_env) ∪ channels`.

### `seen_deals.json`
Object mapping `channel_id` (as string) to a sorted list of seen keys:
```json
{
  "111111111111111111": [
    "deal:0:1091500:20798",
    "watch:208650:20794",
    "winter-2026:announced"
  ]
}
```
*(Backward-compatible with legacy single-channel string arrays, automatically migrated to the original configured channel.)*

### `sent_messages.json`
```json
[
  {
    "id": 1234567890123456789,
    "channel_id": 111111111111111111,
    "expires_at": 1796950800
  }
]
```
*(Backward-compatible with plain integer ID arrays and legacy records without `channel_id`.)*

### `watchlist.json`
```json
{
  "1091500": {
    "name": "Cyberpunk 2077",
    "watchers": [
      { "user_id": 111222333444555666, "guild_id": 999888777666555444 }
    ]
  }
}
```
*(Backward-compatible with legacy `"users": [int, ...]` lists.)*

---

## 6. Execution Flow & Guardrails

1. **Single-Instance Lock**: Binds `127.0.0.1:47653` at startup to prevent running duplicate bot processes.
2. **Instant Multi-Server Slash Command Sync**: On `on_ready()`, copies commands to each connected guild, syncs them immediately, clears stale remote global commands to prevent duplicates, and restores commands in memory so `on_guild_join()` syncs them immediately whenever the bot is invited to a new server.
3. **Scheduled Loop (`check_sales` → `run_check_cycle`)**:
   - Guarded by an `asyncio.Lock` to prevent overlapping manual (`/addchannel post_now:True` / CLI `check`) and scheduled runs.
   - Prunes expired `deal:*` / `watch:*` keys across all channel buckets in `seen_deals.json`.
   - Deletes expired bot messages per channel (`cleanup_expired_messages`).
   - Fetches current Steam deals (`fetch_deals`) and watchlist prices (`fetch_watchlist_prices`) **once per cycle**, then broadcasts independently to each configured channel.
   - Tracks `seen_deals.json` per channel so newly added channels receive current deals immediately, and permission/access failures in one server never block other servers.
   - Checks `watchlist.json` per channel and pings only watchers belonging to that channel's server (`guild_id`).
4. **Anti-Spam & Crash Safety**:
   - Deal keys round `discount_expiration` to the day (`exp_ts // 86400`) to ignore minor timestamp jitter.
   - All JSON state files are written atomically via `.json.tmp` + `os.replace()` using UTF-8.
   - If `seen_deals.json` is unreadable/corrupted, the check cycle is skipped rather than resetting state and re-spamming.
5. **Scoped Instant Revert (`revert_all_messages`)**:
   - In Discord, `/revert` only deletes bot messages and resets `seen_deals.json` for the current server's alert channel(s) (or a specific channel in that server), never touching other servers.
   - In the CLI, `revert` clears all configured channels, or `revert <channel_id>` clears a single channel.
