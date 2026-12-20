# Steam Sale Discord Bot

Discord bot + Web Dashboard that tracks live Steam deals across the full Steam catalog, announces seasonal sales, supports per-user game watchlists with live Steam autocomplete, auto-removes expired deals, and persists all settings to `.env`.

## Quick Start (Web Dashboard)

No manual `.env` editing required — everything is configured and saved directly in the browser!

1. **Install Python 3.10+** (if not already installed): [python.org/downloads](https://www.python.org/downloads/).
2. **Start the system**:
   - **Windows**: Double-click `start.bat` (auto-sets up `.venv`, installs packages if needed, and launches the Web Dashboard + Discord bot).
   - **Direct / Cross-platform**:
     ```bash
     pip install -r requirements.txt
     python web_app.py
     ```
   Opens the Web Dashboard automatically at `http://localhost:8080` (you can also run `python bot.py`, which launches the same web server directly).
3. **Authorize with Discord** (required before entering the dashboard):
   - On first run on a new computer, the login screen asks for your **Discord Client ID** & **OAuth2 Client Secret** (from [Discord Developer Portal](https://discord.com/developers/applications) → your app → **OAuth2**; add `http://localhost:8080/auth/callback` under **Redirects**).
   - Click **Save & Enable Discord Login**, then **Authorize & Continue with Discord**.
   - Your Discord authentication is automatically saved in your browser (persistent 365-day sliding cookie), so next time you run `start.bat` it shows an authenticated indicator and goes straight into the dashboard without asking you to sign in again.
   - The first Discord account that signs in is automatically locked in as the dashboard owner (`ALLOWED_DISCORD_IDS`).
4. **Add Bot Token & Pick Servers/Channels**:
   - Paste your **Discord Bot Token** → click **Verify & Connect** (automatically saved to `.env`).
   - Pick any **Server** and **Text Channel** (you can add multiple channels across multiple servers) → saved automatically to `.env`.
   - Click **Send test alert** to confirm the bot can post embeds!

## Run 24/7 in the Cloud (Railway / Fly.io / Render / VPS)
1. Push this repo to GitHub (`.env` and runtime JSON files are gitignored automatically).
2. Deploy using the included `Dockerfile` or `Procfile` as a persistent service (see recommendations for always-on hosts vs free-tier sleep limits).
3. Set environment variables in your host:
   - `DISCORD_CLIENT_ID` & `DISCORD_CLIENT_SECRET` *(add `https://your-domain/auth/callback` as a Redirect URI in Discord Developer Portal → OAuth2)*
   - `ALLOWED_DISCORD_IDS` *(your Discord User ID so only you can access the dashboard)*
   - `DISCORD_TOKEN` & `CHANNEL_IDS` *(optional upfront — you can also set them inside the Web Dashboard after signing in; note that ephemeral cloud filesystems reset `.env` on redeploy unless you attach a persistent volume or set env vars in the host UI)*
   - *(Optional)* `STEAM_COUNTRY`, `MIN_DISCOUNT`, `MAX_DEALS_PER_CHECK`, `CHECK_INTERVAL_MINUTES`, `SESSION_SECRET`

## Discord Slash Commands
- `/deals` — Browse up to 50 live Steam deals with `◀ Prev` / `Next ▶` buttons
- `/nextsale` — Show the live or next upcoming Steam seasonal sale
- `/watch <game>` — Watch a Steam game (with live Steam autocomplete) and get pinged when it goes on sale
- `/unwatch <game>` — Remove a game from your watchlist
- `/watchlist` — View your watched Steam games
- `/revert` — Instantly delete all bot messages in the alert channel *(Manage Messages)*
- `/help` — Show all bot commands

## Technical Context
See [CONTEXT.md](CONTEXT.md) for the full architecture, Steam API details, JSON schemas, and design guardrails.
