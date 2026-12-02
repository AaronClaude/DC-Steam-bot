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
   - **Windows**: Double-click `start_bot.bat` (auto-installs packages from `requirements.txt` if missing).
   - **Linux / macOS**:
     ```bash
     pip install -r requirements.txt
     python bot.py
     ```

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
