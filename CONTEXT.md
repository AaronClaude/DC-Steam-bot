# Project Context — Steam Sale Discord Bot

This document provides complete technical context for developers and AI assistants working on this repository on any machine.

---

## 1. Overview
A Python (`3.10+`) Discord bot + Web Dashboard built with `discord.py`, `aiohttp`, and `python-dotenv` that:
- Monitors live Steam game discounts across the **full Steam Store catalog** (8,000+ discounted games), dedicated **100% Free-to-Keep giveaways**, and featured **Daily Deals / Specials**.
- Displays Steam review summaries, **SteamDB** price history links, and optional **IsThereAnyDeal (ITAD) All-Time Low** badges on embeds.
- Supports **multi-server / multi-channel posting** (`CHANNEL_IDS`) with **per-channel overrides** (`channel_settings.json`) for store region, minimum discount, shovelware/quality filters (`MIN_REVIEWS`, `MIN_REVIEW_PERCENT`, `MAX_PRICE`, `EXCLUDE_NSFW`), and Discord role pings (`FREE_ROLE_ID`, `SALE_ROLE_ID`, `DEAL_ROLE_ID`).
- Announces major Steam seasonal sales from `sales.json` (start banner + 24-hour ending reminder), editable directly inside the Web Dashboard.
- Auto-removes expired deal messages from Discord, trims individual expired embeds out of multi-embed batches, and auto-prunes expired entries from `seen_deals.json`.
- Provides per-guild isolated & DM-capable game watchlists (`/watch` with live Steam autocomplete, optional `min_discount`, `max_price`, and `dm` flag; paginated `/watchlist`; `/unwatch`), filterable `/deals`, on-demand `/price`, `/nextsale`, guild-scoped `/revert`, live Discord bot presence, and `/help`.
- Runs directly as a web-first application (`web_app.py` / `bot.py`), serving the mandatory Discord OAuth2-protected Web Dashboard and REST API alongside the Discord bot.

---

## 2. Repository & Runtime Files

### Committed Files
| File | Purpose |
| --- | --- |
| `web_app.py` | Main web entrypoint (`aiohttp.web` server running the OAuth2-protected Web Dashboard + REST API alongside the Discord bot on `$PORT`). |
| `bot.py` | Core Discord bot module (Discord client, Steam & ITAD API fetchers, scheduler, quality filters, watchlist, slash commands); running it directly launches `web_app.py`. |
| `web/index.html` | Responsive dark Web Dashboard UI (bot & channel setup, per-channel override & role modal, live logs, quality filters, seasonal sales editor, interactive watchlist, live deals grid). |
| `tests/` | `pytest` unit test suite covering core bot logic, filters, watchlist isolation, scoped revert, `DATA_DIR`, OAuth2 sessions, and REST API endpoints. |
| `Procfile` / `Dockerfile` | Ready-to-publish cloud deployment configs for Render, Railway, and Fly.io (supports `DATA_DIR` persistent volume mounts). |
| `start.bat` | Single Windows launcher that sets up `.venv` if needed and starts `web_app.py`. |
| `sales.json` | Default calendar of major Steam seasonal sales (hot-reloaded on every check and editable from the Web Dashboard). |
| `requirements.txt` | Python runtime dependencies (`discord.py>=2.4`, `aiohttp>=3.9`, `python-dotenv>=1.0`). |
| `.env.example` | Safe environment template used as fallback when saving settings to `.env`. |
| `.gitignore` | Prevents committing `.env`, runtime JSON state files, cache/temp files, and virtual environments. |
| `README.md` | Quick-start setup guide and command list. |
| `CONTEXT.md` | This architecture and context reference. |

### Local / Ignored Runtime Files (Stored in `DATA_DIR`, defaulting to repo root)
| File | Purpose |
| --- | --- |
| `.env` | **Secret** bot token, OAuth2 credentials, and global configuration (never committed). |
| `seen_deals.json` | Deduplication keys for posted deals, seasonal banners, and channel/DM watchlist pings (auto-pruned). |
| `sent_messages.json` | Tracked Discord message IDs, channel IDs, and expiration timestamps for auto-removal/trimming and `/revert`. |
| `watchlist.json` | Per-game watchers with guild isolation, target discount/price thresholds, and DM alert preference. |
| `channel_settings.json` | Per-channel overrides (region, discount, quality filters, role pings) overriding global `.env` defaults. |

---

## 3. Environment Configuration (`.env`)
| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_TOKEN` | Yes | — | Discord bot token from the Developer Portal (configurable in Web Dashboard). |
| `CHANNEL_IDS` / `CHANNEL_ID` | Yes | — | Comma-separated Discord text/announcement channel IDs. |
| `DISCORD_CLIENT_ID` | Yes | — | Discord OAuth2 Application ID for mandatory Web Dashboard login. |
| `DISCORD_CLIENT_SECRET` | Yes | — | Discord OAuth2 Client Secret. |
| `ALLOWED_DISCORD_IDS` | No | *(auto-locks first user)* | Comma-separated Discord User IDs permitted to access the dashboard. |
| `SESSION_SECRET` | No | *(auto-generated)* | HMAC signing secret for persistent dashboard session cookies. |
| `STEAM_COUNTRY` | No | `PH` | Default Steam store region/currency code (e.g. `PH`, `US`, `GB`). |
| `MIN_DISCOUNT` | No | `50` | Default minimum discount percentage (1–99). |
| `CHECK_INTERVAL_MINUTES` | No | `30` | Minutes between scheduled `check_sales()` runs. |
| `MAX_DEALS_PER_CHECK` | No | `50` | Maximum number of regular new deals posted per channel per cycle (100% Free-to-Keep deals always post first). |
| `EXPIRE_FALLBACK_HOURS` | No | `72` | Fallback auto-delete age (hours) when Steam omits an exact end timestamp. |
| `MIN_REVIEWS` | No | `0` | Minimum Steam review count required to post a paid deal (`0` = disabled). |
| `MIN_REVIEW_PERCENT` | No | `0` | Minimum positive review percentage (`0`–`100`, `0` = disabled). |
| `MAX_PRICE` | No | `0` | Maximum final price cap in store currency (`0` = disabled). |
| `EXCLUDE_NSFW` | No | `false` | Exclude Adult-Only / Frequent Sexual Content (`content_descriptorids` 3 & 4). |
| `FREE_ROLE_ID` / `SALE_ROLE_ID` / `DEAL_ROLE_ID` | No | — | Optional global Discord role IDs to mention on free games, seasonal sales, or deals. |
| `ITAD_API_KEY` | No | — | Optional IsThereAnyDeal API key enabling `🏆 All-Time Low!` badges. |
| `DATA_DIR` | No | *(repo root)* | Persistent volume directory (e.g. `/data`) for `.env` and all runtime JSON files in cloud hosts. |

---

## 4. External APIs Used
1. **Full Catalog Specials & Reviews** — `https://api.steampowered.com/IStoreQueryService/Query/v1/`
   - Requests `include_assets`, `include_basic_info`, and `include_reviews`.
   - Also runs a dedicated `min_discount_percent: 99` query to reliably capture limited-time **100% Free-to-Keep** giveaways.
2. **Featured Categories** — `https://store.steampowered.com/api/featuredcategories`
   - Merged with full catalog results to capture `cat_dailydeal` (`🔥 Daily Deal`), featured bundles (`/bundle/`), and packages (`/sub/`).
3. **Live Autocomplete Search** — `https://store.steampowered.com/api/storesearch/`
   - Powers `/watch`, `/price`, and the Web Dashboard's watchlist search box.
4. **App Details & Price Lookup** — `https://api.steampowered.com/IStoreBrowseService/GetItems/v1/` & `https://store.steampowered.com/api/appdetails`
   - Powers `/price <game>` (price, discount countdown, Steam reviews & assets in one call with `appdetails` fallback) and batch watchlist price checks (25 App IDs per call).
5. **SteamDB & Optional IsThereAnyDeal**
   - Every embed includes a direct `https://steamdb.info/{type}/{id}/` link.
   - When `ITAD_API_KEY` is set, batches `POST /lookup/id/shop/61/v1` + `POST /games/historylow/v1` (cached 30 min in memory) to badge all-time lows.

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

### `seen_deals.json`
Sorted list of strings:
- `ch:{cid}:deal:{type}:{id}:{expiration_day}` (or legacy `deal:{type}:{id}:{expiration_day}`)
- `ch:{cid}:watch:{appid}:{expiration_day}` and `dm:{uid}:watch:{appid}:{expiration_day}`
- `ch:{cid}:{sale_id}:announced`, `ch:{cid}:{sale_id}:ending`

### `sent_messages.json`
```json
[
  { "id": 1234567890123456789, "channel_id": 987654321098765432, "expires_at": 1796950800 }
]
```

### `watchlist.json`
```json
{
  "1091500": {
    "name": "Cyberpunk 2077",
    "watchers": [
      {
        "user_id": 111222333444555666,
        "guild_id": 777888999000111222,
        "channel_id": 555666777888999000,
        "min_discount": 50,
        "max_price": 1000.0,
        "dm": false
      }
    ]
  }
}
```
*(Backward-compatible with legacy `{"users": [111222333]}` entries.)*

### `channel_settings.json`
```json
{
  "987654321098765432": {
    "country": "US",
    "min_discount": 70,
    "min_reviews": 100,
    "min_review_percent": 75,
    "exclude_nsfw": true,
    "free_role_id": "222333444555666777"
  }
}
```

---

## 6. Execution Flow & Guardrails
1. **Single-Instance Lock & Concurrency Guard**: Binds `127.0.0.1:47653` locally to prevent duplicate processes, and guards `_run_check_sales_cycle()` with `_check_lock = asyncio.Lock()` so manual dashboard checks and scheduled runs never race.
2. **Instant Slash Command Sync & Live Presence**: On `on_ready()` and `on_guild_join()`, syncs commands per guild immediately and updates `discord.Activity` with live seasonal sale or catalog deal counts.
3. **Scheduled Loop (`check_sales`)**:
   - Prunes expired keys from `seen_deals.json` and trims/deletes expired Discord embeds (`cleanup_expired_messages`).
   - Groups target channels by effective `country` (fetches Steam once per unique region), then applies each channel's effective quality filters, posts priority **100% Free-to-Keep** alerts, regular deal batches (10 embeds/message), and seasonal sale banners/reminders with optional role pings.
   - Evaluates `watchlist.json` with per-watcher `min_discount` / `max_price` thresholds, sending DMs for `dm=True` watchers and strictly guild-scoped channel pings for server watchers.
4. **Scoped Revert (`revert_all_messages`)**:
   - Slash command `/revert` scopes deletion and cache resets strictly to the invoking guild's alert channel(s). Dashboard **Revert all messages** reverts all configured channels.
5. **Crash Safety**: All JSON state files and `.env` are written atomically via `.tmp` + `os.replace()` using UTF-8.
