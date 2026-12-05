import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import urllib.parse
import webbrowser
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import discord
from aiohttp import web

import bot

# Disable terminal stdin CLI loop when running via the Web Dashboard
bot.ENABLE_CLI = False

BASE = Path(__file__).resolve().parent
WEB_DIR = BASE / "web"

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
AUTO_START_BOT = os.getenv("AUTO_START_BOT", "true").strip().lower() not in ("0", "false", "no")

def _client_id_from_token(token: str) -> str:
    """Derive the Discord Application/Client ID automatically from a Discord Bot Token."""
    if not token or "." not in token:
        return ""
    part = token.split(".", 1)[0]
    part += "=" * (-len(part) % 4)
    try:
        decoded = base64.b64decode(part).decode("ascii").strip()
        return decoded if decoded.isdigit() else ""
    except Exception:
        return ""


# Discord OAuth2 settings
DISCORD_API = "https://discord.com/api/v10"
_env_client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
DISCORD_CLIENT_ID = _env_client_id if _env_client_id.isdigit() else _client_id_from_token(bot.TOKEN)
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "").strip()
ALLOWED_DISCORD_IDS = {
    x.strip() for x in os.getenv("ALLOWED_DISCORD_IDS", "").split(",") if x.strip().isdigit()
}
AUTO_LOCK_FIRST_USER = os.getenv("AUTO_LOCK_FIRST_USER", "true").strip().lower() not in ("0", "false", "no")
_env_session_secret = os.getenv("SESSION_SECRET", "").strip()
if not _env_session_secret:
    _env_session_secret = secrets.token_hex(32)
    try:
        bot.save_env_var("SESSION_SECRET", _env_session_secret)
    except Exception:
        pass
SESSION_SECRET = _env_session_secret
SESSION_COOKIE = "steam_bot_session"
SESSION_TTL_SECONDS = 86400 * 7  # 7 days

# ---------- in-memory log buffer for live dashboard logs ----------
LOG_BUFFER: deque[dict] = deque(maxlen=150)


class MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        LOG_BUFFER.append(
            {
                "time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
                "level": record.levelname,
                "message": self.format(record),
            }
        )


_mem_handler = MemoryLogHandler()
_mem_handler.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger("steam-sale-bot").addHandler(_mem_handler)

_bot_task: asyncio.Task | None = None
_bot_error: str | None = None


def _oauth_configured() -> bool:
    return bool(
        DISCORD_CLIENT_ID.isdigit()
        and DISCORD_CLIENT_SECRET
        and DISCORD_CLIENT_SECRET != "paste_client_secret_here"
    )


def _redirect_uri(request: web.Request) -> str:
    if DISCORD_REDIRECT_URI:
        return DISCORD_REDIRECT_URI
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}/auth/callback"


# ---------- signed session cookies ----------
def _sign_session(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_session(cookie_val: str | None) -> dict | None:
    if not cookie_val or "." not in cookie_val:
        return None
    b64, sig = cookie_val.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict) or data.get("exp", 0) < time.time():
            return None
        if ALLOWED_DISCORD_IDS and str(data.get("id")) not in ALLOWED_DISCORD_IDS:
            return None
        return data
    except Exception:
        return None


def _get_session_user(request: web.Request) -> dict | None:
    return _verify_session(request.cookies.get(SESSION_COOKIE))


# ---------- bot lifecycle helpers ----------
def _bot_state() -> str:
    if not bot.TOKEN:
        return "no_token"
    if _bot_task is None:
        return "stopped"
    if _bot_task.done():
        return "error" if _bot_error else "stopped"
    if bot.bot.is_ready():
        return "online"
    return "connecting"


async def _run_bot_task() -> None:
    global _bot_error
    _bot_error = None
    try:
        await bot.bot.start(bot.TOKEN)
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        _bot_error = str(exc)
        bot.log.exception("Discord bot stopped with error")


def start_bot_background() -> bool:
    global _bot_task
    if not bot.TOKEN:
        return False
    if _bot_task is not None and not _bot_task.done():
        return False
    if bot.bot.is_closed():
        bot.reset_bot_client()
    _bot_task = asyncio.create_task(_run_bot_task())
    return True


async def restart_bot_with_token(new_token: str) -> None:
    global _bot_task, _bot_error
    if bot.check_sales.is_running():
        bot.check_sales.cancel()
    if _bot_task is not None and not _bot_task.done():
        if not bot.bot.is_closed():
            await bot.bot.close()
        _bot_task.cancel()
        try:
            await _bot_task
        except asyncio.CancelledError:
            pass
    bot.TOKEN = new_token
    _bot_error = None
    bot.reset_bot_client()
    _bot_task = asyncio.create_task(_run_bot_task())


# ---------- auth middleware ----------
@web.middleware
async def auth_middleware(request: web.Request, handler):
    path = request.path

    # Always allow healthcheck, OAuth routes, auth-status check, and the HTML shell
    if path in ("/", "/health", "/api/auth/me") or path.startswith("/auth/"):
        return await handler(request)

    # 1) If Discord OAuth2 is configured, require a verified Discord session for all /api/* calls
    if _oauth_configured():
        user = _get_session_user(request)
        if not user:
            return web.json_response(
                {"ok": False, "error": "Please sign in with Discord first."},
                status=401,
            )
        request["user"] = user
        return await handler(request)

    # 2) Otherwise fall back to optional DASHBOARD_PASSWORD (HTTP Basic Auth)
    if DASHBOARD_PASSWORD:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
                _, password = decoded.split(":", 1)
                if secrets.compare_digest(password, DASHBOARD_PASSWORD):
                    return await handler(request)
            except Exception:
                pass
        return web.Response(
            status=401,
            text="Authentication required. Enter any username and your DASHBOARD_PASSWORD.",
            headers={"WWW-Authenticate": 'Basic realm="Steam Sale Bot Dashboard"'},
        )

    return await handler(request)


# ---------- OAuth2 handlers ----------
async def auth_me_handler(request: web.Request) -> web.Response:
    user = _get_session_user(request)
    return web.json_response(
        {
            "oauth_configured": _oauth_configured(),
            "logged_in": bool(user),
            "user": user,
            "redirect_uri": _redirect_uri(request),
            "restricted_to_allowed_ids": bool(ALLOWED_DISCORD_IDS),
        }
    )


async def auth_login_handler(request: web.Request) -> web.StreamResponse:
    if not _oauth_configured():
        return web.Response(
            status=400,
            text="Discord OAuth2 is not configured. Set DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET in .env.",
        )
    state = secrets.token_urlsafe(24)
    params = urllib.parse.urlencode(
        {
            "client_id": DISCORD_CLIENT_ID,
            "redirect_uri": _redirect_uri(request),
            "response_type": "code",
            "scope": "identify",
            "state": state,
        }
    )
    resp = web.HTTPFound(f"https://discord.com/api/oauth2/authorize?{params}")
    resp.set_cookie("oauth_state", state, max_age=300, httponly=True, samesite="Lax")
    return resp


async def auth_callback_handler(request: web.Request) -> web.StreamResponse:
    if not _oauth_configured():
        return web.Response(status=400, text="Discord OAuth2 is not configured.")

    error = request.query.get("error")
    if error:
        return web.HTTPFound(f"/?auth_error={urllib.parse.quote(error)}")

    code = request.query.get("code", "")
    state = request.query.get("state", "")
    expected_state = request.cookies.get("oauth_state", "")
    if not code or not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return web.HTTPFound("/?auth_error=invalid_state")

    try:
        async with aiohttp.ClientSession() as session:
            # Exchange authorization code for access token
            async with session.post(
                f"{DISCORD_API}/oauth2/token",
                data={
                    "client_id": DISCORD_CLIENT_ID,
                    "client_secret": DISCORD_CLIENT_SECRET,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": _redirect_uri(request),
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status != 200:
                    bot.log.error("Discord OAuth token exchange failed: HTTP %d", r.status)
                    return web.HTTPFound("/?auth_error=token_exchange_failed")
                token_data = await r.json()

            access_token = token_data.get("access_token")
            if not access_token:
                return web.HTTPFound("/?auth_error=no_access_token")

            # Fetch authorized Discord user profile
            async with session.get(
                f"{DISCORD_API}/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status != 200:
                    return web.HTTPFound("/?auth_error=profile_fetch_failed")
                user_data = await r.json()
    except Exception:
        bot.log.exception("Discord OAuth callback error")
        return web.HTTPFound("/?auth_error=oauth_exception")

    uid = str(user_data.get("id", ""))
    if ALLOWED_DISCORD_IDS:
        if uid not in ALLOWED_DISCORD_IDS:
            bot.log.warning("Unauthorized Discord login attempt by user ID %s (%s)", uid, user_data.get("username"))
            return web.HTTPFound("/?auth_error=not_authorized")
    elif AUTO_LOCK_FIRST_USER and uid.isdigit():
        ALLOWED_DISCORD_IDS.add(uid)
        bot.save_env_var("ALLOWED_DISCORD_IDS", uid)
        bot.log.info("Auto-authorized first Discord login '%s' (%s) as dashboard owner.", user_data.get("username"), uid)

    avatar_hash = user_data.get("avatar")
    avatar_url = (
        f"https://cdn.discordapp.com/avatars/{uid}/{avatar_hash}.png?size=64"
        if avatar_hash
        else "https://cdn.discordapp.com/embed/avatars/0.png"
    )
    session_payload = {
        "id": uid,
        "username": user_data.get("global_name") or user_data.get("username") or "Discord User",
        "avatar_url": avatar_url,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    resp = web.HTTPFound("/")
    resp.del_cookie("oauth_state")
    resp.set_cookie(
        SESSION_COOKIE,
        _sign_session(session_payload),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=(request.headers.get("X-Forwarded-Proto", request.scheme) == "https"),
    )
    bot.log.info("Discord user '%s' (%s) logged in to Web Dashboard.", session_payload["username"], uid)
    # Automatically connect the bot upon login if a saved token is present and it isn't running yet
    if bot.TOKEN and _bot_state() in ("stopped", "error"):
        start_bot_background()
    return resp


async def auth_logout_handler(request: web.Request) -> web.StreamResponse:
    if request.method == "POST":
        resp = web.json_response({"ok": True, "message": "Logged out."})
    else:
        resp = web.HTTPFound("/")
    resp.del_cookie(SESSION_COOKIE)
    return resp


# ---------- API handlers ----------
async def index_handler(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(WEB_DIR / "index.html")


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "bot_state": _bot_state()})


async def status_handler(request: web.Request) -> web.Response:
    now = datetime.now(timezone.utc)
    sale = bot.active_sale(now)
    upcoming = sorted((s for s in bot.load_sales() if s["start"] > now), key=lambda s: s["start"])
    next_sale = upcoming[0] if upcoming else None
    watchlist = bot.load_watchlist()
    watched_list = [
        {"appid": aid, "name": info.get("name", f"App {aid}"), "watchers": len(info.get("users", []))}
        for aid, info in watchlist.items()
        if info.get("users")
    ]

    last_fetch = dict(bot.LAST_FETCH)
    if isinstance(last_fetch.get("time"), datetime):
        last_fetch["time"] = last_fetch["time"].isoformat()

    channel_labels: list[str] = []
    if bot.bot.is_ready():
        for cid in bot.CHANNEL_IDS:
            ch = bot.bot.get_channel(cid)
            if ch is not None and hasattr(ch, "guild"):
                channel_labels.append(f"{ch.guild.name} / #{ch.name}")
            else:
                channel_labels.append(str(cid))

    return web.json_response(
        {
            "bot_state": _bot_state(),
            "bot_user": str(bot.bot.user) if bot.bot.user else None,
            "bot_error": _bot_error,
            "has_token": bool(bot.TOKEN),
            "scheduler_running": bot.check_sales.is_running(),
            "password_protected": bool(DASHBOARD_PASSWORD) or _oauth_configured(),
            "oauth_configured": _oauth_configured(),
            "config": {
                "channel_id": str(bot.CHANNEL_ID) if bot.CHANNEL_ID else "",
                "channel_ids": [str(c) for c in bot.CHANNEL_IDS],
                "channel_label": ", ".join(channel_labels) if channel_labels else None,
                "channel_labels": channel_labels,
                "country": bot.COUNTRY,
                "min_discount": bot.MIN_DISCOUNT,
                "check_minutes": bot.CHECK_MINUTES,
                "max_per_check": bot.MAX_PER_CHECK,
            },
            "active_sale": (
                {
                    "id": sale["id"],
                    "name": sale["name"],
                    "start": sale["start"].isoformat(),
                    "end": sale["end"].isoformat(),
                    "remaining": bot.format_duration(sale["end"] - now),
                }
                if sale
                else None
            ),
            "next_sale": (
                {
                    "id": next_sale["id"],
                    "name": next_sale["name"],
                    "start": next_sale["start"].isoformat(),
                    "end": next_sale["end"].isoformat(),
                    "duration": bot.format_duration(next_sale["end"] - next_sale["start"]),
                }
                if next_sale
                else None
            ),
            "last_fetch": last_fetch,
            "tracked_messages": len(bot.load_sent_records()),
            "seen_count": len(bot.load_seen() or set()),
            "watchlist": watched_list,
            "logs": list(LOG_BUFFER)[-60:],
        }
    )


async def set_token_handler(request: web.Request) -> web.Response:
    """Validate a Discord Bot Token against Discord API, save to .env, and connect the bot."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    raw_token = str(body.get("token", "")).strip().strip('"').strip("'")
    if raw_token.lower().startswith("bot "):
        raw_token = raw_token[4:].strip()
    if not raw_token:
        return web.json_response({"ok": False, "error": "Please enter a Discord bot token."}, status=400)

    # Verify token with Discord before saving
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{DISCORD_API}/users/@me",
                headers={"Authorization": f"Bot {raw_token}"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status == 401:
                    return web.json_response(
                        {"ok": False, "error": "Invalid Discord bot token (401 Unauthorized). Reset & copy a fresh token from Discord Developer Portal."},
                        status=400,
                    )
                if r.status != 200:
                    return web.json_response(
                        {"ok": False, "error": f"Discord rejected token (HTTP {r.status})."},
                        status=400,
                    )
                bot_info = await r.json()
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"Could not reach Discord to verify token: {exc}"}, status=502)

    if not bot_info.get("bot"):
        return web.json_response(
            {"ok": False, "error": "That looks like a user token, not a Discord Bot token."},
            status=400,
        )

    global DISCORD_CLIENT_ID
    bot.save_env_var("DISCORD_TOKEN", raw_token)
    if not DISCORD_CLIENT_ID and str(bot_info.get("id", "")).isdigit():
        DISCORD_CLIENT_ID = str(bot_info["id"])
        bot.save_env_var("DISCORD_CLIENT_ID", DISCORD_CLIENT_ID)
    await restart_bot_with_token(raw_token)
    bot_name = bot_info.get("username", "Discord Bot")
    bot.log.info("Verified & saved new Discord bot token for '%s'. Reconnecting...", bot_name)
    return web.json_response({"ok": True, "bot_name": bot_name, "message": f"Token verified! Connecting as {bot_name}..."})


async def channels_handler(request: web.Request) -> web.Response:
    """List Discord servers and text channels the connected bot can post to."""
    if not bot.bot.is_ready():
        return web.json_response(
            {"ok": False, "error": "Discord bot is not connected yet. Add/verify your bot token first.", "guilds": []},
            status=400,
        )

    guilds_out = []
    for guild in sorted(bot.bot.guilds, key=lambda g: g.name.lower()):
        me = guild.me
        channels_out = []
        for ch in guild.text_channels:
            perms = ch.permissions_for(me) if me else None
            if perms and not (perms.view_channel and perms.send_messages):
                continue
            channels_out.append(
                {
                    "id": str(ch.id),
                    "name": ch.name,
                    "category": ch.category.name if ch.category else "",
                }
            )
        guilds_out.append(
            {
                "id": str(guild.id),
                "name": guild.name,
                "channels": channels_out,
            }
        )

    return web.json_response(
        {
            "ok": True,
            "selected_channel_id": str(bot.CHANNEL_ID) if bot.CHANNEL_ID else "",
            "selected_channel_ids": [str(c) for c in bot.CHANNEL_IDS],
            "guilds": guilds_out,
        }
    )


async def set_channel_handler(request: web.Request) -> web.Response:
    """Select one or multiple target Discord alert channels across servers and persist to .env."""
    if not bot.bot.is_ready():
        return web.json_response(
            {"ok": False, "error": "Discord bot must be connected first before selecting channels."},
            status=400,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    raw_list = body.get("channel_ids")
    if raw_list is None:
        single = str(body.get("channel_id", "")).strip()
        raw_list = [single] if single else []

    if not isinstance(raw_list, list):
        return web.json_response({"ok": False, "error": "channel_ids must be a list."}, status=400)

    valid_ids: list[int] = []
    labels: list[str] = []
    for item in raw_list:
        s = str(item).strip()
        if not s.isdigit():
            return web.json_response({"ok": False, "error": f"Invalid channel ID: {s!r}"}, status=400)
        cid = int(s)
        if cid in valid_ids:
            continue
        ch = bot.bot.get_channel(cid)
        if ch is None:
            try:
                ch = await bot.bot.fetch_channel(cid)
            except discord.HTTPException:
                return web.json_response({"ok": False, "error": f"Bot cannot access channel {cid}."}, status=400)
        if not isinstance(ch, discord.TextChannel):
            return web.json_response({"ok": False, "error": f"Channel {cid} is not a text channel."}, status=400)
        valid_ids.append(cid)
        labels.append(f"{ch.guild.name} / #{ch.name}")

    bot.set_target_channels(valid_ids)
    bot.save_env_var("CHANNEL_IDS", ",".join(str(c) for c in valid_ids))
    bot.save_env_var("CHANNEL_ID", str(valid_ids[0]) if valid_ids else "")
    bot.log.info("Updated target Discord channels (%d): %s", len(valid_ids), ", ".join(labels) or "none")
    return web.json_response(
        {
            "ok": True,
            "channel_ids": [str(c) for c in valid_ids],
            "channel_labels": labels,
            "message": (
                f"Saved {len(valid_ids)} channel(s): {', '.join(labels)}"
                if valid_ids
                else "Cleared all target channels."
            ),
        }
    )


async def deals_handler(request: web.Request) -> web.Response:
    try:
        limit = int(request.query.get("limit", str(max(bot.MAX_PER_CHECK, 30))))
        limit = max(1, min(limit, 100))
    except ValueError:
        limit = 30

    now = datetime.now(timezone.utc)
    sale = bot.active_sale(now)
    try:
        deals = await bot.fetch_deals(limit=limit)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc), "deals": []}, status=502)

    formatted = []
    for d in deals[:limit]:
        cur = d.get("currency") or bot.COUNTRY
        orig = d.get("original_price")
        final = d.get("final_price")
        orig_str = d.get("formatted_original_price") or (
            bot.money(int(orig), cur) if isinstance(orig, (int, float)) else None
        )
        final_str = d.get("formatted_final_price") or (
            bot.money(int(final), cur) if isinstance(final, (int, float)) else None
        )
        exp_ts = d.get("discount_expiration")
        if isinstance(exp_ts, (int, float)) and exp_ts > 0:
            exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
            duration = bot.format_duration(exp_dt - now)
        elif sale:
            duration = bot.format_duration(sale["end"] - now)
        else:
            duration = None

        formatted.append(
            {
                "id": d.get("id"),
                "name": d.get("name", "Steam Deal"),
                "tag": d.get("_tag"),
                "discount_percent": d.get("discount_percent", 0),
                "original_price": orig_str,
                "final_price": final_str,
                "duration": duration,
                "url": bot.steam_item_url(d),
                "header_image": d.get("header_image"),
            }
        )

    return web.json_response(
        {
            "ok": True,
            "count": len(formatted),
            "catalog_total": bot.LAST_FETCH.get("catalog_total", 0),
            "deals": formatted,
        }
    )


async def bot_start_handler(request: web.Request) -> web.Response:
    if not bot.TOKEN:
        return web.json_response({"ok": False, "error": "Please enter a valid Discord bot token first."}, status=400)
    if _bot_state() in ("online", "connecting"):
        if not bot.check_sales.is_running():
            bot.check_sales.start()
            bot.log.info("Resumed scheduled Steam sale checks from Web Dashboard.")
            return web.json_response({"ok": True, "message": "Scheduler resumed."})
        return web.json_response({"ok": True, "message": "Bot is already running."})

    start_bot_background()
    bot.log.info("Starting Discord bot from Web Dashboard...")
    return web.json_response({"ok": True, "message": "Bot starting..."})


async def scheduler_toggle_handler(request: web.Request) -> web.Response:
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not online yet."}, status=400)
    if bot.check_sales.is_running():
        bot.check_sales.cancel()
        bot.log.info("Paused automatic Steam sale checks from Web Dashboard.")
        return web.json_response({"ok": True, "scheduler_running": False, "message": "Auto-check paused."})
    bot.check_sales.start()
    bot.log.info("Resumed automatic Steam sale checks from Web Dashboard.")
    return web.json_response({"ok": True, "scheduler_running": True, "message": "Auto-check resumed."})


async def check_now_handler(request: web.Request) -> web.Response:
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not connected to Discord yet."}, status=400)
    if not bot.CHANNEL_ID:
        return web.json_response({"ok": False, "error": "Please select a Discord channel first."}, status=400)
    bot.log.info("Manual check & post triggered from Web Dashboard.")
    await bot.check_sales.coro()
    return web.json_response(
        {
            "ok": True,
            "message": f"Check complete: {bot.LAST_FETCH.get('total', 0)} fetched, {bot.LAST_FETCH.get('new', 0)} new.",
        }
    )


async def cleanup_handler(request: web.Request) -> web.Response:
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not connected to Discord yet."}, status=400)
    now = datetime.now(timezone.utc)
    seen = bot.load_seen()
    pruned = 0
    if seen is not None:
        pruned = bot.prune_seen(seen, now)
        if pruned:
            bot.save_seen(seen)
    removed = await bot.cleanup_expired_messages(now)
    return web.json_response(
        {
            "ok": True,
            "removed_messages": removed,
            "pruned_seen": pruned,
            "message": f"Removed {removed} expired message(s) and pruned {pruned} old cache key(s).",
        }
    )


async def revert_handler(request: web.Request) -> web.Response:
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not connected to Discord yet."}, status=400)
    if not bot.CHANNEL_ID:
        return web.json_response({"ok": False, "error": "No Discord channel selected."}, status=400)
    bot.log.info("Revert all messages triggered from Web Dashboard.")
    deleted, failed = await bot.revert_all_messages(reset_seen=True)
    return web.json_response(
        {
            "ok": True,
            "deleted": deleted,
            "failed": failed,
            "message": f"Reverted {deleted} message(s) (failed: {failed}). Seen cache reset.",
        }
    )


async def settings_handler(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    try:
        if "country" in body and str(body["country"]).strip():
            bot.COUNTRY = str(body["country"]).strip().upper()[:2]
            bot.save_env_var("STEAM_COUNTRY", bot.COUNTRY)
        if "min_discount" in body:
            bot.MIN_DISCOUNT = max(1, min(99, int(body["min_discount"])))
            bot.save_env_var("MIN_DISCOUNT", str(bot.MIN_DISCOUNT))
        if "max_per_check" in body:
            bot.MAX_PER_CHECK = max(1, min(200, int(body["max_per_check"])))
            bot.save_env_var("MAX_DEALS_PER_CHECK", str(bot.MAX_PER_CHECK))
        if "check_minutes" in body:
            new_min = max(1.0, min(1440.0, float(body["check_minutes"])))
            bot.CHECK_MINUTES = new_min
            bot.save_env_var("CHECK_INTERVAL_MINUTES", f"{new_min:g}")
            bot.check_sales.change_interval(minutes=new_min)
    except (ValueError, TypeError) as exc:
        return web.json_response({"ok": False, "error": f"Invalid setting value: {exc}"}, status=400)

    bot.log.info(
        "Updated settings from Web Dashboard: country=%s, min=%d%%, max=%d, interval=%gm",
        bot.COUNTRY,
        bot.MIN_DISCOUNT,
        bot.MAX_PER_CHECK,
        bot.CHECK_MINUTES,
    )
    return web.json_response({"ok": True, "message": "Settings updated and saved to .env."})


# ---------- app lifecycle ----------
def _is_cloud_env() -> bool:
    return any(os.getenv(k) for k in ("RENDER", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME", "DYNO", "KOYEB_APP_NAME"))


async def _open_browser_soon() -> None:
    await asyncio.sleep(0.8)
    webbrowser.open(f"http://localhost:{PORT}")


async def on_startup(app: web.Application) -> None:
    if AUTO_START_BOT and bot.TOKEN:
        start_bot_background()
    if not _is_cloud_env() and os.getenv("OPEN_BROWSER", "true").strip().lower() not in ("0", "false", "no"):
        asyncio.create_task(_open_browser_soon())


async def on_cleanup(app: web.Application) -> None:
    global _bot_task
    if bot.check_sales.is_running():
        bot.check_sales.cancel()
    if not bot.bot.is_closed():
        await bot.bot.close()
    if _bot_task is not None and not _bot_task.done():
        _bot_task.cancel()
        try:
            await _bot_task
        except asyncio.CancelledError:
            pass


def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_handler)

    # Discord OAuth2 routes
    app.router.add_get("/api/auth/me", auth_me_handler)
    app.router.add_get("/auth/login", auth_login_handler)
    app.router.add_get("/auth/callback", auth_callback_handler)
    app.router.add_get("/auth/logout", auth_logout_handler)
    app.router.add_post("/auth/logout", auth_logout_handler)

    # Dashboard & Bot Control API
    app.router.add_get("/api/status", status_handler)
    app.router.add_get("/api/deals", deals_handler)
    app.router.add_post("/api/bot/token", set_token_handler)
    app.router.add_post("/api/bot/start", bot_start_handler)
    app.router.add_post("/api/bot/toggle-scheduler", scheduler_toggle_handler)
    app.router.add_get("/api/channels", channels_handler)
    app.router.add_post("/api/channels", set_channel_handler)
    app.router.add_post("/api/channel", set_channel_handler)
    app.router.add_post("/api/actions/check", check_now_handler)
    app.router.add_post("/api/actions/cleanup", cleanup_handler)
    app.router.add_post("/api/actions/revert", revert_handler)
    app.router.add_post("/api/settings", settings_handler)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def run_server() -> None:
    print(f"Steam Sale Bot Web Dashboard running at http://localhost:{PORT}")
    if _oauth_configured():
        print("Discord OAuth2 Login: ENABLED")
    elif DASHBOARD_PASSWORD:
        print("Dashboard Password Protection: ENABLED")
    else:
        print("Auth: OFF (set DISCORD_CLIENT_ID & DISCORD_CLIENT_SECRET in .env to enable Discord Login)")
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    run_server()
