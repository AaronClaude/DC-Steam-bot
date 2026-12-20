# Steam Sale Discord Bot

> **An all-in-one Discord bot and OAuth2-protected Web Dashboard that automatically tracks live Steam deals, 100% Free-to-Keep giveaways, seasonal sales, and per-user game watchlists across multiple Discord servers.**

---

## What It Does
- **Full-Catalog Steam Deal Alerts**: Monitors thousands of live Steam specials, Daily Deals, and **100% Free-to-Keep** giveaways, posting clean embeds with Steam review scores, **SteamDB** price history links, optional **IsThereAnyDeal All-Time Low** badges, and countdown timers.
- **Smart Auto-Expiry**: Automatically deletes expired deal posts and trims individual expired embeds out of multi-deal batches.
- **Multi-Server & Per-Channel Controls**: Post to multiple channels across multiple servers with per-channel store regions (`PH`, `US`, `GB`, etc.), quality/shovelware filters (`MIN_REVIEWS`, `MIN_REVIEW_PERCENT`, `MAX_PRICE`, `EXCLUDE_NSFW`), and Discord role pings (`Free-to-Keep`, `Seasonal Sales`, `Deals`).
- **Browser Dashboard**: Configure everything in your browser (Discord OAuth2 login, bot token, server/channel picker, role pings, quality filters, seasonal sales calendar editor, interactive watchlist, live logs, and live deals grid) — no manual `.env` editing required.

---

## How to Run

### Option 1: Windows (One-Click)
1. Install **Python 3.10+** from [python.org/downloads](https://www.python.org/downloads/) *(check **"Add Python to PATH"**)*.
2. Double-click **`start.bat`**.
   - Automatically creates `.venv`, installs dependencies from `requirements.txt`, starts the bot + Web Dashboard, and opens `http://localhost:8080` in your browser.

### Option 2: Cross-Platform (Windows / macOS / Linux)
```bash
pip install -r requirements.txt
python web_app.py
```
Then open **`http://localhost:8080`** in your browser *(running `python bot.py` launches the exact same web server + bot)*.

### Option 3: Cloud 24/7 (Railway / Fly.io / Render / Docker)
1. Push this repo to GitHub (`.env` and runtime JSON state files are automatically gitignored).
2. Deploy using the included **`Dockerfile`** or **`Procfile`** as a persistent web service.
3. Attach a persistent volume (e.g., `/data`) and set these environment variables in your host:
   - `DATA_DIR=/data` *(persists `.env`, `sales.json`, `watchlist.json`, `channel_settings.json`, `seen_deals.json`, and `sent_messages.json` across redeploys)*
   - `DISCORD_CLIENT_ID` & `DISCORD_CLIENT_SECRET` *(add `https://your-domain/auth/callback` under **OAuth2 → Redirects** in the Discord Developer Portal)*
   - `ALLOWED_DISCORD_IDS` *(your Discord User ID so only you can access the dashboard)*
   - *(Optional upfront — or configure inside the Web Dashboard)* `DISCORD_TOKEN`, `CHANNEL_IDS`, `STEAM_COUNTRY`, `MIN_DISCOUNT`, `MAX_DEALS_PER_CHECK`, `CHECK_INTERVAL_MINUTES`, `EXPIRE_FALLBACK_HOURS`, `MIN_REVIEWS`, `MIN_REVIEW_PERCENT`, `MAX_PRICE`, `EXCLUDE_NSFW`, `FREE_ROLE_ID`, `SALE_ROLE_ID`, `DEAL_ROLE_ID`, `ITAD_API_KEY`, `SESSION_SECRET`

---

## How to Use

### 1. First-Time Browser Setup (`http://localhost:8080`)
1. **Authorize with Discord**:
   - In the [Discord Developer Portal](https://discord.com/developers/applications) → your app → **OAuth2**, add `http://localhost:8080/auth/callback` under **Redirects**, then copy your **Client ID** and **Client Secret**.
   - Paste them on the login gate → click **Save & Enable Discord Login** → **Authorize & Continue with Discord**.
   - Your login stays saved in your browser (365-day sliding cookie), and the first Discord account to sign in is automatically locked in as the dashboard owner (`ALLOWED_DISCORD_IDS`).
2. **Connect Your Bot**:
   - In **01 Bot Token**, paste your Discord Bot Token (from Developer Portal → **Bot → Reset Token**; *no privileged intents required*) and click **Verify & Connect**.
3. **Invite & Pick Channels**:
   - Click **Invite bot ↗** in **02 Servers & Channels** to add the bot to your Discord server(s), then pick any server & text/announcement channel and click **Add channel**.
   - Click the **`⚙`** icon on any saved channel chip to customize per-channel store regions, quality filters, or server role pings.
   - Click **Send test alert** or **Check & post now** to verify everything works!

### 2. Discord Slash Commands
| Command | Description |
| --- | --- |
| `/deals [min_discount] [search] [max_price]` | Browse up to 50 live Steam deals with optional filters and `◀ Prev` / `Next ▶` buttons |
| `/price <game>` | Look up any Steam game's live price, discount, countdown, Steam reviews & SteamDB history |
| `/nextsale` | Show the currently active or next upcoming Steam seasonal sale |
| `/watch <game> [min_discount] [max_price] [dm]` | Watch a Steam game (live Steam autocomplete) with optional discount/price target and DM alerts |
| `/unwatch <game>` | Remove a Steam game from your watchlist |
| `/watchlist` | View your watched Steam games in a paginated embed |
| `/revert` | Delete bot sale messages in the current server's alert channel(s) *(requires Manage Messages)* |
| `/help` | Show all available commands |

### 3. Dashboard Tools
- **Settings & Quality Filters**: Tune store region, minimum discount, minimum Steam review count/score, price cap, NSFW exclusion, global role pings, and optional IsThereAnyDeal API key.
- **Seasonal Sales Calendar**: View, add, or delete major Steam seasonal sales (`sales.json`) directly in the browser.
- **Member Watchlist**: Search Steam games, add alerts with target thresholds/DM mode, or remove watched titles.
- **Live Sales**: Browse and filter current live Steam discounts with review scores, Free-to-Keep / All-Time Low badges, and SteamDB links.

---

## Running Tests
```bash
pytest -v
```

## Technical Context
See [CONTEXT.md](CONTEXT.md) for the full architecture, Steam/ITAD API details, JSON schemas, and design guardrails.
