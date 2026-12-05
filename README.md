# Steam Sale Discord Bot

Discord bot that tracks live Steam deals across the full Steam catalog, announces seasonal sales, supports per-user game watchlists with live Steam autocomplete, auto-removes expired deals, and includes an interactive CLI dashboard.

## Setup on a New Computer

1. **Clone the repository**
   ```bash
   git clone <your-repo-url>
   cd <repo-folder>
   ```

2. **Configure `.env`**
   - Copy `.env.example` to `.env` (or double-click `start_bot.bat` once to auto-create `.env`).
   - Open `.env` and fill in your `DISCORD_TOKEN` and `CHANNEL_ID`.
   - *(Optional)* Adjust `STEAM_COUNTRY`, `MIN_DISCOUNT`, `CHECK_INTERVAL_MINUTES`, and `MAX_DEALS_PER_CHECK`.

3. **Run the bot**
   - **Web Dashboard + Bot (Recommended — Windows)**: Double-click `start_web.bat` (opens `http://localhost:8080` and runs the Discord bot).
   - **Terminal CLI + Bot (Windows)**: Double-click `start_bot.bat`.
   - **Linux / macOS**:
     ```bash
     pip install -r requirements.txt
     python web_app.py   # Web Dashboard + Bot on http://localhost:8080
     # or: python bot.py # Terminal CLI + Bot
     ```

## Publish Online (Render / Railway / Fly.io)
1. Push this repo to GitHub (`.env` is gitignored automatically).
2. Connect the repo as a **Web Service** on [Render](https://render.com), [Railway](https://railway.app), or [Fly.io](https://fly.io) — `Procfile` and `Dockerfile` are already included.
3. Set environment variables in your host's dashboard:
   - `DISCORD_CLIENT_ID` & `DISCORD_CLIENT_SECRET` *(enables **Sign in with Discord** OAuth2 login; add `https://your-site/auth/callback` as a Redirect URI in Discord Developer Portal → OAuth2)*
   - `ALLOWED_DISCORD_IDS` *(recommended: your Discord User ID so only you are authorized)*
   - `DISCORD_TOKEN` & `CHANNEL_ID` *(optional upfront — you can also paste your Bot Token and select your Server/Channel directly inside the Web Dashboard after logging in!)*
   - *(Optional)* `STEAM_COUNTRY`, `MIN_DISCOUNT`, `MAX_DEALS_PER_CHECK`, `CHECK_INTERVAL_MINUTES`, `SESSION_SECRET`
4. Open your published URL anytime to sign in with Discord, paste/verify your bot token, pick your server & channel, browse live Steam deals, trigger **Check & Post Now**, or **Revert All Messages**.

## Discord Slash Commands
- `/deals` — Browse up to 50 live Steam deals with `◀ Prev` / `Next ▶` buttons
- `/nextsale` — Show the live or next upcoming Steam seasonal sale
- `/watch <game>` — Watch a Steam game (with live Steam autocomplete) and get pinged when it goes on sale
- `/unwatch <game>` — Remove a game from your watchlist
- `/watchlist` — View your watched Steam games
- `/revert` — Instantly delete all bot messages in the alert channel *(Manage Messages)*
- `/help` — Show all bot commands

## CLI Commands
Type in the bot terminal: `status` (`s`), `check` (`c`), `deals` (`d`), `revert` (`r`), `help` (`h`), `quit` (`q`).

## Technical Context
See [CONTEXT.md](CONTEXT.md) for the full architecture, Steam API details, JSON schemas, and design guardrails.
