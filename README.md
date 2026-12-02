# Steam Sale Discord Bot

Discord bot that tracks live Steam deals across the full Steam catalog, posts to multiple channels across different Discord servers, announces seasonal sales, supports per-server/per-user game watchlists with live Steam autocomplete, auto-removes expired deals, and includes an interactive CLI dashboard.

## Setup on a New Computer

1. **Clone the repository**
   ```bash
   git clone <your-repo-url>
   cd <repo-folder>
   ```

2. **Configure `.env`**
   - Copy `.env.example` to `.env` (or double-click `start_bot.bat` once to auto-create `.env`).
   - Open `.env` and fill in your `DISCORD_TOKEN`.
   - *(Optional)* Set `CHANNEL_IDS=111111111111111111,222222222222222222` (comma-separated channel IDs across any number of servers; single `CHANNEL_ID=...` is still supported). You can also add/remove channels live inside Discord using `/addchannel` and `/removechannel`.
   - *(Optional)* Adjust `STEAM_COUNTRY`, `MIN_DISCOUNT`, `CHECK_INTERVAL_MINUTES`, and `MAX_DEALS_PER_CHECK`.

3. **Run the bot**
   - **Windows**: Double-click `start_bot.bat` (auto-installs packages from `requirements.txt` if missing).
   - **Linux / macOS**:
     ```bash
     pip install -r requirements.txt
     python bot.py
     ```

4. **Use across multiple servers & channels**
   - Invite the bot to each Discord server where you want alerts (with **Send Messages**, **Embed Links**, and **Manage Messages** permissions in the target channels).
   - Slash commands sync automatically when the bot joins a new server.
   - Run `/addchannel` in each channel where you want Steam deals posted (pass `post_now: True` to post current deals immediately), or list their IDs in `CHANNEL_IDS` in `.env`.

## Discord Slash Commands
- `/deals` — Browse up to 50 live Steam deals with `◀ Prev` / `Next ▶` buttons
- `/nextsale` — Show the live or next upcoming Steam seasonal sale
- `/watch <game>` — Watch a Steam game (with live Steam autocomplete) and get pinged in that server when it goes on sale
- `/unwatch <game>` — Remove a game from your watchlist in that server
- `/watchlist` — View your watched Steam games in that server
- `/addchannel [channel] [post_now]` — Add a channel in the current server to receive Steam sale alerts *(Manage Channels)*
- `/removechannel [channel]` — Remove a channel in the current server from Steam sale alerts *(Manage Channels)*
- `/channels` — List configured alert channels in the current server
- `/revert [channel]` — Instantly delete all bot messages in this server's alert channel(s) without affecting other servers *(Manage Messages)*
- `/help` — Show all bot commands

## CLI Commands
Type in the bot terminal: `status` (`s`), `channels` (`ch`), `add <channel_id>`, `remove <channel_id>`, `check` (`c`), `deals` (`d`), `revert [channel_id]` (`r`), `help` (`h`), `quit` (`q`).

## Technical Context
See [CONTEXT.md](CONTEXT.md) for the full architecture, Steam API details, JSON schemas, and design guardrails.
