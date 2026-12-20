import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import sys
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

BASE = Path(__file__).resolve().parent
WEB_DIR = BASE / "web"

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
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


# Discord OAuth2 settings (mandatory login gate)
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
USER_REQUEST_KEY = web.RequestKey("user", dict) if hasattr(web, "RequestKey") else "user"

# Default: persistent browser cookie (365 days) so Discord login is saved across browser & PC restarts.
# Set SESSION_PERSIST_DAYS=0 in .env if you want browser-session-only cookies instead.
try:
    SESSION_PERSIST_DAYS = max(0, int(os.getenv("SESSION_PERSIST_DAYS", "365")))
except ValueError:
    SESSION_PERSIST_DAYS = 365
SESSION_TOKEN_TTL = 86400 * SESSION_PERSIST_DAYS if SESSION_PERSIST_DAYS > 0 else 43200  # 12h max for browser session

# Recommended bot permissions: View Channel + Send Messages + Embed Links + Read Message History + Manage Messages + Mention Everyone
BOT_INVITE_PERMISSIONS = 274877975552

# ---------- in-memory log buffer for live dashboard logs ----------
LOG_BUFFER: deque[dict] = deque(maxlen=200)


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


def _is_cloud_env() -> bool:
    return any(os.getenv(k) for k in ("RENDER", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME", "DYNO", "KOYEB_APP_NAME"))


def _is_local_request(request: web.Request) -> bool:
    """Return True only when accessed directly from localhost (not via cloud/reverse proxy)."""
    if _is_cloud_env():
        return False
    if request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP"):
        return False
    remote = request.remote or ""
    return remote in ("127.0.0.1", "::1", "localhost")


def _oauth_configured() -> bool:
    return bool(
        DISCORD_CLIENT_ID.isdigit()
        and DISCORD_CLIENT_SECRET
        and DISCORD_CLIENT_SECRET not in ("paste_client_secret_here", "paste-your-client-secret-here")
    )


def _bot_invite_url() -> str | None:
    app_id = ""
    if bot.bot.user is not None:
        app_id = str(bot.bot.user.id)
    elif bot.TOKEN:
        app_id = _client_id_from_token(bot.TOKEN)
    elif DISCORD_CLIENT_ID.isdigit():
        app_id = DISCORD_CLIENT_ID
    if not app_id:
        return None
    params = urllib.parse.urlencode(
        {
            "client_id": app_id,
            "permissions": str(BOT_INVITE_PERMISSIONS),
            "scope": "bot applications.commands",
        }
    )
    return f"https://discord.com/oauth2/authorize?{params}"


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


def _set_session_cookie(resp: web.StreamResponse, request: web.Request, payload: dict) -> None:
    cookie_kwargs: dict = {
        "path": "/",
        "httponly": True,
        "samesite": "Lax",
        "secure": (request.headers.get("X-Forwarded-Proto", request.scheme) == "https"),
    }
    if SESSION_PERSIST_DAYS > 0:
        cookie_kwargs["max_age"] = SESSION_TOKEN_TTL
    resp.set_cookie(SESSION_COOKIE, _sign_session(payload), **cookie_kwargs)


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


async def _stop_scheduler_cleanly() -> None:
    if bot.check_sales.is_running():
        task = bot.check_sales.get_task()
        bot.check_sales.cancel()
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass


async def _run_bot_task() -> None:
    global _bot_error
    backoff = 5
    while True:
        _bot_error = None
        try:
            await bot.bot.start(bot.TOKEN)
            return  # Normal clean shutdown via bot.close()
        except asyncio.CancelledError:
            raise
        except discord.LoginFailure as exc:
            _bot_error = "Invalid Discord bot token. Paste a fresh token from the Discord Developer Portal."
            bot.log.error("Discord login failed: %s", exc)
            return
        except discord.PrivilegedIntentsRequired as exc:
            _bot_error = str(exc)
            bot.log.error("Privileged intents error: %s", exc)
            return
        except Exception as exc:
            _bot_error = f"{exc} (retrying in {backoff}s...)"
            bot.log.warning("Discord connection error (%s). Retrying in %ds...", exc, backoff)
            try:
                if not bot.bot.is_closed():
                    await bot.bot.close()
            except Exception:
                pass
            await _stop_scheduler_cleanly()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
            bot.reset_bot_client()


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
    await _stop_scheduler_cleanly()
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


# ---------- auth middleware (STRICT mandatory Discord OAuth2 gate) ----------
@web.middleware
async def auth_middleware(request: web.Request, handler):
    path = request.path

    # Public routes needed for healthcheck, browser icon, login gate UI, OAuth flow, and first-time OAuth setup
    if path in ("/", "/health", "/favicon.ico", "/favicon.png", "/api/auth/me", "/api/auth/setup") or path.startswith("/auth/"):
        return await handler(request)

    # Strictly require Discord OAuth2 configuration AND an authenticated Discord session for ALL /api/* calls
    if not _oauth_configured():
        return web.json_response(
            {
                "ok": False,
                "code": "oauth_not_configured",
                "error": "Discord Login must be configured and authorized before accessing the dashboard.",
            },
            status=401,
        )

    user = _get_session_user(request)
    if not user:
        return web.json_response(
            {
                "ok": False,
                "code": "login_required",
                "error": "Please sign in and authorize with Discord first.",
            },
            status=401,
        )

    request[USER_REQUEST_KEY] = user
    return await handler(request)


# ---------- OAuth2 handlers ----------
async def auth_me_handler(request: web.Request) -> web.Response:
    oauth_ready = _oauth_configured()
    user = _get_session_user(request) if oauth_ready else None
    resp = web.json_response(
        {
            "oauth_configured": oauth_ready,
            "logged_in": bool(user),
            "user": user,
            "session_persisted": SESSION_PERSIST_DAYS > 0,
            "session_persist_days": SESSION_PERSIST_DAYS,
            "client_id": DISCORD_CLIENT_ID if DISCORD_CLIENT_ID.isdigit() else "",
            "redirect_uri": _redirect_uri(request),
            "restricted_to_allowed_ids": bool(ALLOWED_DISCORD_IDS),
            "can_configure_oauth": (not oauth_ready) or _is_local_request(request),
        }
    )
    # Sliding refresh: keep the saved browser session alive across restarts without re-authenticating
    if user and SESSION_PERSIST_DAYS > 0:
        refreshed = dict(user)
        refreshed["exp"] = int(time.time()) + SESSION_TOKEN_TTL
        _set_session_cookie(resp, request, refreshed)
    return resp


async def auth_setup_handler(request: web.Request) -> web.Response:
    """Save Discord OAuth2 Client ID & Secret from the Login Gate (first-time setup or localhost owner)."""
    global DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET

    if _oauth_configured() and not _is_local_request(request):
        return web.json_response(
            {"ok": False, "error": "Discord OAuth2 is already configured. Update environment variables on your host to change it."},
            status=403,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    client_id = str(body.get("client_id", "")).strip() or DISCORD_CLIENT_ID
    client_secret = str(body.get("client_secret", "")).strip()
    allowed_raw = str(body.get("allowed_discord_ids", "")).strip()

    if not client_id.isdigit():
        return web.json_response(
            {"ok": False, "error": "Client ID must be the numeric Application ID from Discord Developer Portal."},
            status=400,
        )
    if not client_secret or len(client_secret) < 10 or "paste" in client_secret.lower():
        return web.json_response(
            {"ok": False, "error": "Please paste a valid Discord OAuth2 Client Secret."},
            status=400,
        )

    DISCORD_CLIENT_ID = client_id
    DISCORD_CLIENT_SECRET = client_secret
    bot.save_env_var("DISCORD_CLIENT_ID", client_id)
    bot.save_env_var("DISCORD_CLIENT_SECRET", client_secret)

    if allowed_raw:
        parsed_ids = [x.strip() for x in allowed_raw.split(",") if x.strip().isdigit()]
        if parsed_ids:
            ALLOWED_DISCORD_IDS.clear()
            ALLOWED_DISCORD_IDS.update(parsed_ids)
            bot.save_env_var("ALLOWED_DISCORD_IDS", ",".join(parsed_ids))

    bot.log.info("Saved Discord OAuth2 credentials (Client ID %s) to .env.", client_id)
    return web.json_response(
        {
            "ok": True,
            "message": "Discord OAuth2 saved! Click 'Continue with Discord' to authorize.",
        }
    )


async def auth_login_handler(request: web.Request) -> web.StreamResponse:
    if not _oauth_configured():
        raise web.HTTPFound("/?auth_error=oauth_not_configured")

    # Already authenticated in this browser — go straight to the dashboard
    if _get_session_user(request):
        raise web.HTTPFound("/")

    state = secrets.token_urlsafe(24)
    params = urllib.parse.urlencode(
        {
            "client_id": DISCORD_CLIENT_ID,
            "redirect_uri": _redirect_uri(request),
            "response_type": "code",
            "scope": "identify",
            "prompt": "consent",
            "state": state,
        }
    )
    resp = web.HTTPFound(f"https://discord.com/api/oauth2/authorize?{params}")
    resp.set_cookie(
        "oauth_state",
        state,
        path="/",
        max_age=300,
        httponly=True,
        samesite="Lax",
        secure=(request.headers.get("X-Forwarded-Proto", request.scheme) == "https"),
    )
    raise resp


async def auth_callback_handler(request: web.Request) -> web.StreamResponse:
    if not _oauth_configured():
        raise web.HTTPFound("/?auth_error=oauth_not_configured")

    error = request.query.get("error")
    if error:
        raise web.HTTPFound(f"/?auth_error={urllib.parse.quote(error)}")

    code = request.query.get("code", "")
    state = request.query.get("state", "")
    expected_state = request.cookies.get("oauth_state", "")
    if not code or not state or not expected_state or not secrets.compare_digest(state, expected_state):
        raise web.HTTPFound("/?auth_error=invalid_state")

    try:
        # Exchange authorization code for access token (with fast retry on flaky network edges)
        status, token_data = await _discord_rest_json(
            "POST",
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _redirect_uri(request),
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status != 200 or not isinstance(token_data, dict):
            err_detail = str(token_data.get("error", "")) if isinstance(token_data, dict) else ""
            bot.log.error("Discord OAuth token exchange failed: HTTP %d (%s)", status, err_detail)
            code_param = "invalid_client" if err_detail == "invalid_client" else "token_exchange_failed"
            raise web.HTTPFound(f"/?auth_error={code_param}")

        access_token = token_data.get("access_token")
        if not access_token:
            raise web.HTTPFound("/?auth_error=no_access_token")

        # Fetch authorized Discord user profile
        ustatus, user_data = await _discord_rest_json(
            "GET",
            f"{DISCORD_API}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if ustatus != 200 or not isinstance(user_data, dict):
            raise web.HTTPFound("/?auth_error=profile_fetch_failed")
    except web.HTTPException:
        raise
    except Exception:
        bot.log.exception("Discord OAuth callback error")
        raise web.HTTPFound("/?auth_error=oauth_exception")

    uid = str(user_data.get("id", ""))
    if ALLOWED_DISCORD_IDS:
        if uid not in ALLOWED_DISCORD_IDS:
            bot.log.warning("Unauthorized Discord login attempt by user ID %s (%s)", uid, user_data.get("username"))
            raise web.HTTPFound("/?auth_error=not_authorized")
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
        "authenticated_at": int(time.time()),
        "exp": int(time.time()) + SESSION_TOKEN_TTL,
    }
    resp = web.HTTPFound("/?auth=success")
    resp.del_cookie("oauth_state", path="/")
    _set_session_cookie(resp, request, session_payload)

    bot.log.info("Discord user '%s' (%s) authorized & logged in to Web Dashboard.", session_payload["username"], uid)
    # Automatically connect the bot upon login if a saved token is present and it isn't running yet
    if bot.TOKEN and _bot_state() in ("stopped", "error"):
        start_bot_background()
    raise resp


async def auth_logout_handler(request: web.Request) -> web.StreamResponse:
    if request.method == "POST":
        resp = web.json_response({"ok": True, "message": "Signed out."})
        resp.del_cookie(SESSION_COOKIE, path="/")
        return resp
    resp = web.HTTPFound("/")
    resp.del_cookie(SESSION_COOKIE, path="/")
    raise resp


async def _discord_rest_json(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    data: dict | None = None,
    timeout_s: float = 6.0,
    retries: int = 2,
) -> tuple[int, dict | list | None]:
    """Perform a Discord REST request with fast retry on stalled/dropped Cloudflare edges."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            async with bot.make_http_session() as session:
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    data=data,
                    timeout=aiohttp.ClientTimeout(total=timeout_s, sock_connect=3.0),
                ) as r:
                    try:
                        payload = await r.json()
                    except Exception:
                        payload = None
                    return r.status, payload
        except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(0.2)
    raise last_exc or TimeoutError("Discord request timed out")


# ---------- REST fallback for fetching Discord servers & channels ----------
async def _fetch_guilds_and_channels_rest() -> list[dict]:
    """Fetch guilds and text/announcement channels directly via Discord REST API if Gateway isn't ready yet."""
    if not bot.TOKEN:
        return []
    headers = {"Authorization": f"Bot {bot.TOKEN}"}
    guilds_out: list[dict] = []
    status, raw_guilds = await _discord_rest_json("GET", f"{DISCORD_API}/users/@me/guilds", headers=headers)
    if status != 200 or not isinstance(raw_guilds, list):
        return []

    for g in sorted(raw_guilds, key=lambda x: str(x.get("name", "")).lower()):
        gid = str(g.get("id", ""))
        if not gid:
            continue
        channels_out: list[dict] = []
        try:
            cstatus, raw_channels = await _discord_rest_json("GET", f"{DISCORD_API}/guilds/{gid}/channels", headers=headers)
            if cstatus == 200 and isinstance(raw_channels, list):
                categories = {
                    str(c["id"]): (c.get("name", ""), int(c.get("position", 0)))
                    for c in raw_channels
                    if c.get("type") == 4
                }
                text_like = [c for c in raw_channels if c.get("type") in (0, 5)]
                text_like.sort(
                    key=lambda c: (
                        categories.get(str(c.get("parent_id")), ("", -1))[1],
                        int(c.get("position", 0)),
                    )
                )
                for c in text_like:
                    cat_name = categories.get(str(c.get("parent_id")), ("", -1))[0]
                    channels_out.append(
                        {
                            "id": str(c["id"]),
                            "name": c.get("name", str(c["id"])),
                            "category": cat_name,
                            "can_embed": True,
                            "is_announcement": c.get("type") == 5,
                        }
                    )
        except Exception:
            pass
        guilds_out.append(
            {
                "id": gid,
                "name": g.get("name", f"Server {gid}"),
                "channels": channels_out,
            }
        )
    return guilds_out


# ---------- API handlers ----------
async def index_handler(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(WEB_DIR / "index.html")


async def favicon_png_handler(request: web.Request) -> web.StreamResponse:
    icon_path = WEB_DIR / "favicon.png"
    if not icon_path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(icon_path, headers={"Cache-Control": "public, max-age=86400"})


async def favicon_ico_handler(request: web.Request) -> web.StreamResponse:
    ico_path = WEB_DIR / "favicon.ico"
    if ico_path.exists():
        return web.FileResponse(ico_path, headers={"Cache-Control": "public, max-age=86400"})
    png_path = WEB_DIR / "favicon.png"
    if png_path.exists():
        return web.FileResponse(png_path, headers={"Cache-Control": "public, max-age=86400"})
    raise web.HTTPNotFound()


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "bot_state": _bot_state()})


async def status_handler(request: web.Request) -> web.Response:
    now = datetime.now(timezone.utc)
    sale = bot.active_sale(now)
    upcoming = sorted((s for s in bot.load_sales() if s["start"] > now), key=lambda s: s["start"])
    next_sale = upcoming[0] if upcoming else None
    watchlist = bot.load_watchlist()
    watched_list = [
        {
            "appid": aid,
            "name": info.get("name", f"App {aid}"),
            "watchers": len(info.get("watchers", [])),
            "entries": info.get("watchers", []),
        }
        for aid, info in watchlist.items()
        if info.get("watchers")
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
            "bot_invite_url": _bot_invite_url(),
            "redirect_uri": _redirect_uri(request),
            "guild_count": len(bot.bot.guilds) if bot.bot.is_ready() else 0,
            "has_token": bool(bot.TOKEN),
            "scheduler_running": bot.check_sales.is_running(),
            "check_running": bot.is_check_running(),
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
                "expire_fallback_hours": bot.EXPIRE_FALLBACK_HOURS,
                "min_reviews": bot.MIN_REVIEWS,
                "min_review_percent": bot.MIN_REVIEW_PERCENT,
                "max_price": bot.MAX_PRICE,
                "exclude_nsfw": bot.EXCLUDE_NSFW,
                "free_role_id": bot.FREE_ROLE_ID,
                "sale_role_id": bot.SALE_ROLE_ID,
                "deal_role_id": bot.DEAL_ROLE_ID,
                "has_itad_key": bool(bot.ITAD_API_KEY),
                "data_dir": str(bot.DATA_DIR),
            },
            "channel_settings": bot.load_channel_settings(),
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
            "logs": list(LOG_BUFFER)[-80:],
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

    # Verify token with Discord before saving (uses fast retry helper)
    try:
        status, bot_info = await _discord_rest_json(
            "GET",
            f"{DISCORD_API}/users/@me",
            headers={"Authorization": f"Bot {raw_token}"},
        )
        if status == 401:
            return web.json_response(
                {
                    "ok": False,
                    "error": "Invalid Discord bot token (401 Unauthorized). Reset & copy a fresh token from Discord Developer Portal.",
                },
                status=400,
            )
        if status != 200 or not isinstance(bot_info, dict):
            return web.json_response(
                {"ok": False, "error": f"Discord rejected token (HTTP {status})."},
                status=400,
            )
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
    return web.json_response(
        {
            "ok": True,
            "bot_name": bot_name,
            "bot_invite_url": _bot_invite_url(),
            "message": f"Token verified & saved! Connecting as {bot_name}...",
        }
    )


async def channels_handler(request: web.Request) -> web.Response:
    """List Discord servers and text channels the connected bot can post to (with REST fallback)."""
    if not bot.TOKEN:
        return web.json_response(
            {
                "ok": False,
                "error": "Add and verify your Discord bot token first.",
                "guilds": [],
                "bot_invite_url": _bot_invite_url(),
            },
            status=400,
        )

    guilds_out: list[dict] = []
    source = "gateway"

    if bot.bot.is_ready():
        for guild in sorted(bot.bot.guilds, key=lambda g: g.name.lower()):
            me = guild.me or (guild.get_member(bot.bot.user.id) if bot.bot.user else None)
            channels_out = []
            sorted_channels = sorted(
                guild.text_channels,
                key=lambda ch: (ch.category.position if ch.category else -1, ch.position),
            )
            for ch in sorted_channels:
                perms = ch.permissions_for(me) if me else None
                if perms and not (perms.view_channel and perms.send_messages):
                    continue
                channels_out.append(
                    {
                        "id": str(ch.id),
                        "name": ch.name,
                        "category": ch.category.name if ch.category else "",
                        "can_embed": bool(perms.embed_links) if perms else True,
                        "is_announcement": ch.type == discord.ChannelType.news,
                    }
                )
            guilds_out.append(
                {
                    "id": str(guild.id),
                    "name": guild.name,
                    "channels": channels_out,
                }
            )
    else:
        source = "rest"
        try:
            guilds_out = await _fetch_guilds_and_channels_rest()
        except Exception as exc:
            return web.json_response(
                {
                    "ok": False,
                    "error": f"Bot is still connecting and REST fetch failed: {exc}",
                    "guilds": [],
                    "bot_invite_url": _bot_invite_url(),
                },
                status=502,
            )

    return web.json_response(
        {
            "ok": True,
            "source": source,
            "bot_invite_url": _bot_invite_url(),
            "selected_channel_id": str(bot.CHANNEL_ID) if bot.CHANNEL_ID else "",
            "selected_channel_ids": [str(c) for c in bot.CHANNEL_IDS],
            "channel_settings": bot.load_channel_settings(),
            "guilds": guilds_out,
        }
    )


async def _resolve_channel_label(cid: int) -> tuple[bool, str, str | None]:
    """Validate that a channel ID is an accessible text/announcement channel. Returns (ok, label, err)."""
    if bot.bot.is_ready():
        ch = bot.bot.get_channel(cid)
        if ch is None:
            try:
                ch = await bot.bot.fetch_channel(cid)
            except discord.HTTPException:
                return False, "", f"Bot cannot access channel {cid}."
        if not isinstance(ch, discord.TextChannel):
            return False, "", f"Channel {cid} is not a text channel."
        return True, f"{ch.guild.name} / #{ch.name}", None

    # REST fallback when bot is still connecting
    if not bot.TOKEN:
        return False, "", "Bot token is not configured."
    try:
        async with bot.make_http_session() as session:
            async with session.get(
                f"{DISCORD_API}/channels/{cid}",
                headers={"Authorization": f"Bot {bot.TOKEN}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status != 200:
                    return False, "", f"Bot cannot access channel {cid} (HTTP {r.status})."
                data = await r.json()
                if data.get("type") not in (0, 5):
                    return False, "", f"Channel {cid} is not a text channel."
                return True, f"#{data.get('name', cid)}", None
    except Exception as exc:
        return False, "", f"Could not verify channel {cid}: {exc}"


async def set_channel_handler(request: web.Request) -> web.Response:
    """Select one or multiple target Discord alert channels across servers and persist to .env."""
    if not bot.TOKEN:
        return web.json_response(
            {"ok": False, "error": "Add and verify your Discord bot token before selecting channels."},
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
    dropped_stale: list[str] = []

    for item in raw_list:
        s = str(item).strip()
        if not s:
            continue
        if not s.isdigit():
            return web.json_response({"ok": False, "error": f"Invalid channel ID: {s!r}"}, status=400)
        cid = int(s)
        if cid in bot.PLACEHOLDER_CHANNEL_IDS:
            dropped_stale.append(s)
            continue
        if cid in valid_ids:
            continue
        ok, label, err = await _resolve_channel_label(cid)
        if ok:
            valid_ids.append(cid)
            labels.append(label)
        else:
            # If the user is saving multiple channels and an old/deleted ID was still in the list, drop the stale one
            # instead of blocking the new valid channel from being saved.
            if len(raw_list) > 1 and cid in bot.CHANNEL_IDS:
                dropped_stale.append(s)
                continue
            return web.json_response({"ok": False, "error": err or f"Bot cannot access channel {cid}."}, status=400)

    bot.set_target_channels(valid_ids)
    bot.save_env_var("CHANNEL_IDS", ",".join(str(c) for c in valid_ids))
    bot.save_env_var("CHANNEL_ID", str(valid_ids[0]) if valid_ids else "")
    bot.log.info("Updated target Discord channels (%d): %s", len(valid_ids), ", ".join(labels) or "none")

    msg = f"Saved {len(valid_ids)} channel(s): {', '.join(labels)}" if valid_ids else "Cleared all target channels."
    if dropped_stale:
        msg += f" (Cleaned up {len(dropped_stale)} inaccessible/placeholder channel ID(s).)"
    return web.json_response(
        {
            "ok": True,
            "channel_ids": [str(c) for c in valid_ids],
            "channel_labels": labels,
            "message": msg,
        }
    )


async def test_channel_handler(request: web.Request) -> web.Response:
    """Send a quick test embed to all selected Discord channels to verify bot permissions."""
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not connected to Discord yet."}, status=400)
    if not bot.CHANNEL_IDS:
        return web.json_response({"ok": False, "error": "Select at least one Discord channel first."}, status=400)

    sent_to: list[str] = []
    failed: list[str] = []
    embed = discord.Embed(
        title="✅ Steam Sale Bot Connected!",
        description=(
            "This channel is ready to receive Steam deal alerts.\n"
            f"Region: **{bot.COUNTRY}** · Min Discount: **{bot.MIN_DISCOUNT}%+** · "
            f"Check interval: **every {bot.CHECK_MINUTES:g}m**"
        ),
        color=0x3ECF8E,
    )
    embed.set_footer(text="Steam Sale Alert — Connection Test")

    for cid in list(bot.CHANNEL_IDS):
        ch = await bot._resolve_channel(cid)
        if ch is None:
            failed.append(str(cid))
            continue
        msg = await bot.safe_send(ch, embeds=[embed])
        if msg is not None:
            sent_to.append(f"{getattr(getattr(ch, 'guild', None), 'name', 'Server')} / #{getattr(ch, 'name', cid)}")
        else:
            failed.append(f"#{getattr(ch, 'name', cid)} (check Send Messages & Embed Links perms)")

    if sent_to:
        note = f"Sent test alert to: {', '.join(sent_to)}"
        if failed:
            note += f" | Failed: {', '.join(failed)}"
        return web.json_response({"ok": True, "message": note})
    return web.json_response(
        {"ok": False, "error": f"Could not post to selected channel(s): {', '.join(failed)}"},
        status=400,
    )


async def deals_handler(request: web.Request) -> web.Response:
    try:
        limit = int(request.query.get("limit", str(max(bot.MAX_PER_CHECK, 30))))
        limit = max(1, min(limit, 100))
    except ValueError:
        limit = 30

    min_disc_param = request.query.get("min_discount")
    min_disc = int(min_disc_param) if min_disc_param and min_disc_param.isdigit() else None
    search_param = request.query.get("search") or None

    now = datetime.now(timezone.utc)
    sale = bot.active_sale(now)
    try:
        deals = await bot.fetch_deals(limit=limit, min_discount=min_disc, search=search_param)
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
                "final_price": "FREE!" if bot.is_free_to_keep(d) else final_str,
                "duration": duration,
                "url": bot.steam_item_url(d),
                "steamdb_url": bot.steamdb_item_url(d),
                "header_image": d.get("header_image"),
                "review_count": d.get("review_count"),
                "review_percent": d.get("review_percent"),
                "review_label": d.get("review_label"),
                "is_free_to_keep": bot.is_free_to_keep(d),
                "is_all_time_low": bool(d.get("is_all_time_low")),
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
        await _stop_scheduler_cleanly()
        bot.log.info("Paused automatic Steam sale checks from Web Dashboard.")
        return web.json_response({"ok": True, "scheduler_running": False, "message": "Auto-check paused."})
    bot.check_sales.start()
    bot.log.info("Resumed automatic Steam sale checks from Web Dashboard.")
    return web.json_response({"ok": True, "scheduler_running": True, "message": "Auto-check resumed."})


async def check_now_handler(request: web.Request) -> web.Response:
    if not bot.bot.is_ready():
        return web.json_response({"ok": False, "error": "Bot is not connected to Discord yet."}, status=400)
    if not bot.CHANNEL_IDS:
        return web.json_response({"ok": False, "error": "Please select a Discord channel first."}, status=400)
    if bot.is_check_running():
        return web.json_response(
            {"ok": False, "error": "A Steam deal check is already in progress. Please wait a moment."},
            status=409,
        )
    bot.log.info("Manual check & post triggered from Web Dashboard.")
    await bot._run_check_sales_cycle()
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
    if not bot.CHANNEL_IDS:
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
        if "expire_fallback_hours" in body:
            bot.EXPIRE_FALLBACK_HOURS = max(1, min(720, int(body["expire_fallback_hours"])))
            bot.save_env_var("EXPIRE_FALLBACK_HOURS", str(bot.EXPIRE_FALLBACK_HOURS))
        if "min_reviews" in body:
            bot.MIN_REVIEWS = max(0, int(body["min_reviews"] or 0))
            bot.save_env_var("MIN_REVIEWS", str(bot.MIN_REVIEWS))
        if "min_review_percent" in body:
            bot.MIN_REVIEW_PERCENT = max(0, min(100, int(body["min_review_percent"] or 0)))
            bot.save_env_var("MIN_REVIEW_PERCENT", str(bot.MIN_REVIEW_PERCENT))
        if "max_price" in body:
            bot.MAX_PRICE = max(0.0, float(body["max_price"] or 0.0))
            bot.save_env_var("MAX_PRICE", f"{bot.MAX_PRICE:g}")
        if "exclude_nsfw" in body:
            bot.EXCLUDE_NSFW = bool(body["exclude_nsfw"])
            bot.save_env_var("EXCLUDE_NSFW", "true" if bot.EXCLUDE_NSFW else "false")
        if "free_role_id" in body:
            bot.FREE_ROLE_ID = bot._clean_role_id(body["free_role_id"])
            bot.save_env_var("FREE_ROLE_ID", bot.FREE_ROLE_ID)
        if "sale_role_id" in body:
            bot.SALE_ROLE_ID = bot._clean_role_id(body["sale_role_id"])
            bot.save_env_var("SALE_ROLE_ID", bot.SALE_ROLE_ID)
        if "deal_role_id" in body:
            bot.DEAL_ROLE_ID = bot._clean_role_id(body["deal_role_id"])
            bot.save_env_var("DEAL_ROLE_ID", bot.DEAL_ROLE_ID)
        if "itad_api_key" in body:
            val = str(body["itad_api_key"] or "").strip()
            if val or body.get("clear_itad_api_key"):
                bot.ITAD_API_KEY = val
                bot.save_env_var("ITAD_API_KEY", val)
    except (ValueError, TypeError) as exc:
        return web.json_response({"ok": False, "error": f"Invalid setting value: {exc}"}, status=400)

    bot.log.info(
        "Updated settings: country=%s, min=%d%%, max=%d, interval=%gm, min_reviews=%d, min_rev_pct=%d%%, max_price=%g, nsfw_excluded=%s",
        bot.COUNTRY,
        bot.MIN_DISCOUNT,
        bot.MAX_PER_CHECK,
        bot.CHECK_MINUTES,
        bot.MIN_REVIEWS,
        bot.MIN_REVIEW_PERCENT,
        bot.MAX_PRICE,
        bot.EXCLUDE_NSFW,
    )
    return web.json_response({"ok": True, "message": "Settings updated and saved to .env."})


# ---------- Seasonal Sales Calendar API (sales.json CRUD) ----------
async def sales_list_handler(request: web.Request) -> web.Response:
    now = datetime.now(timezone.utc)
    out = []
    for s in sorted(bot.load_sales(), key=lambda x: x["start"]):
        if s["start"] <= now < s["end"]:
            status = "live"
            rem = bot.format_duration(s["end"] - now)
        elif s["start"] > now:
            status = "upcoming"
            rem = bot.format_duration(s["start"] - now)
        else:
            status = "ended"
            rem = "Ended"
        out.append(
            {
                "id": s["id"],
                "name": s["name"],
                "start": s["start"].isoformat(),
                "end": s["end"].isoformat(),
                "duration": bot.format_duration(s["end"] - s["start"]),
                "status": status,
                "countdown": rem,
            }
        )
    return web.json_response({"ok": True, "sales": out})


async def sales_upsert_handler(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    name = str(body.get("name", "")).strip()
    start = str(body.get("start", "")).strip()
    end = str(body.get("end", "")).strip()
    sid = str(body.get("id", "")).strip()
    if not name or not start or not end:
        return web.json_response({"ok": False, "error": "Sale name, start, and end are required."}, status=400)

    existing = bot.load_sales_raw()
    new_entry = {"id": sid, "name": name, "start": start, "end": end}
    if sid:
        existing = [e for e in existing if e["id"] != sid]
    existing.append(new_entry)
    try:
        saved = bot.save_sales(existing)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    bot.log.info("Saved seasonal sale '%s' to sales.json.", name)
    return web.json_response({"ok": True, "sales": saved, "message": f"Saved seasonal sale '{name}'."})


async def sales_delete_handler(request: web.Request) -> web.Response:
    sid = request.match_info.get("sale_id", "").strip()
    existing = bot.load_sales_raw()
    remaining = [e for e in existing if e["id"] != sid]
    if len(remaining) == len(existing):
        return web.json_response({"ok": False, "error": f"Sale '{sid}' not found."}, status=404)
    saved = bot.save_sales(remaining)
    bot.log.info("Deleted seasonal sale '%s' from sales.json.", sid)
    return web.json_response({"ok": True, "sales": saved, "message": f"Deleted sale '{sid}'."})


# ---------- Interactive Watchlist & Steam Search API ----------
async def steam_search_handler(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    if len(q) < 2:
        return web.json_response({"ok": True, "items": []})
    try:
        items = await bot.search_steam_games(q, limit=10, timeout=6.0)
        return web.json_response({"ok": True, "items": items})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc), "items": []}, status=502)


async def watchlist_add_handler(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    query = str(body.get("appid") or body.get("query") or "").strip()
    if not query:
        return web.json_response({"ok": False, "error": "Game name or Steam App ID is required."}, status=400)

    try:
        found = await bot.search_steam_game(query)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"Steam lookup failed: {exc}"}, status=502)
    if not found:
        return web.json_response({"ok": False, "error": f"No Steam game found for '{query}'."}, status=404)

    session_user = request.get(USER_REQUEST_KEY) or {}
    uid_str = str(body.get("user_id") or session_user.get("id") or "").strip()
    if not uid_str.isdigit():
        return web.json_response({"ok": False, "error": "Could not determine Discord user ID."}, status=400)

    gid_raw = str(body.get("guild_id") or "").strip()
    guild_id = int(gid_raw) if gid_raw.isdigit() else None
    min_disc = int(body["min_discount"]) if body.get("min_discount") not in (None, "") else None
    max_price = float(body["max_price"]) if body.get("max_price") not in (None, "") else None
    dm = bool(body.get("dm", False))

    is_new, watcher = bot.add_watcher(
        found["id"],
        found["name"],
        int(uid_str),
        guild_id=guild_id,
        min_discount=min_disc,
        max_price=max_price,
        dm=dm,
    )
    verb = "Added" if is_new else "Updated"
    bot.log.info("%s '%s' (%s) in watchlist from Web Dashboard.", verb, found["name"], found["id"])
    return web.json_response(
        {
            "ok": True,
            "appid": str(found["id"]),
            "name": found["name"],
            "watcher": watcher,
            "message": f"{verb} '{found['name']}' in watchlist.",
        }
    )


async def watchlist_delete_handler(request: web.Request) -> web.Response:
    aid = request.match_info.get("appid", "").strip()
    uid_param = (request.query.get("user_id") or "").strip()
    uid = int(uid_param) if uid_param.isdigit() else None
    removed = bot.remove_watchlist_game(aid, user_id=uid)
    if not removed:
        return web.json_response({"ok": False, "error": f"App ID {aid} not found in watchlist."}, status=404)
    bot.log.info("Removed App ID %s from watchlist via Web Dashboard.", aid)
    return web.json_response({"ok": True, "message": f"Removed game ({aid}) from watchlist."})


# ---------- Per-Channel Settings & Guild Roles API ----------
async def guild_roles_handler(request: web.Request) -> web.Response:
    gid_str = request.match_info.get("guild_id", "").strip()
    if not gid_str.isdigit():
        return web.json_response({"ok": False, "error": "Invalid guild ID."}, status=400)
    gid = int(gid_str)
    roles_out: list[dict] = []

    if bot.bot.is_ready():
        guild = bot.bot.get_guild(gid)
        if guild is not None:
            for r in sorted(guild.roles, key=lambda x: x.position, reverse=True):
                if r.is_default() or r.managed:
                    continue
                roles_out.append({"id": str(r.id), "name": r.name, "color": f"#{r.color.value:06x}" if r.color.value else ""})
            return web.json_response({"ok": True, "roles": roles_out})

    if not bot.TOKEN:
        return web.json_response({"ok": False, "error": "Bot token not configured.", "roles": []}, status=400)
    try:
        status, raw_roles = await _discord_rest_json(
            "GET",
            f"{DISCORD_API}/guilds/{gid}/roles",
            headers={"Authorization": f"Bot {bot.TOKEN}"},
        )
        if status == 200 and isinstance(raw_roles, list):
            for r in sorted(raw_roles, key=lambda x: int(x.get("position", 0)), reverse=True):
                if str(r.get("id")) == str(gid) or r.get("managed"):
                    continue
                col = int(r.get("color", 0))
                roles_out.append({"id": str(r["id"]), "name": r.get("name", ""), "color": f"#{col:06x}" if col else ""})
        return web.json_response({"ok": True, "roles": roles_out})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc), "roles": []}, status=502)


async def channel_settings_get_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "channel_settings": bot.load_channel_settings()})


async def channel_settings_save_handler(request: web.Request) -> web.Response:
    cid = request.match_info.get("channel_id", "").strip()
    if not cid.isdigit():
        return web.json_response({"ok": False, "error": "Invalid channel ID."}, status=400)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    all_cfg = bot.load_channel_settings()
    if body.get("reset"):
        all_cfg.pop(cid, None)
        bot.save_channel_settings(all_cfg)
        bot.log.info("Reset per-channel overrides for channel %s to global defaults.", cid)
        return web.json_response({"ok": True, "channel_settings": all_cfg, "message": "Channel reset to global defaults."})

    override: dict = {}
    try:
        if body.get("country") not in (None, ""):
            override["country"] = str(body["country"]).strip().upper()[:2]
        if body.get("min_discount") not in (None, ""):
            override["min_discount"] = max(1, min(99, int(body["min_discount"])))
        if body.get("min_reviews") not in (None, ""):
            override["min_reviews"] = max(0, int(body["min_reviews"]))
        if body.get("min_review_percent") not in (None, ""):
            override["min_review_percent"] = max(0, min(100, int(body["min_review_percent"])))
        if body.get("max_price") not in (None, ""):
            override["max_price"] = max(0.0, float(body["max_price"]))
        if body.get("exclude_nsfw") is not None:
            override["exclude_nsfw"] = bool(body["exclude_nsfw"])
        for rk in ("free_role_id", "sale_role_id", "deal_role_id"):
            if rk in body and body[rk] is not None:
                cleaned_rid = bot._clean_role_id(body[rk])
                if cleaned_rid:
                    override[rk] = cleaned_rid
    except (ValueError, TypeError) as exc:
        return web.json_response({"ok": False, "error": f"Invalid channel setting value: {exc}"}, status=400)

    if override:
        all_cfg[cid] = override
    else:
        all_cfg.pop(cid, None)
    bot.save_channel_settings(all_cfg)
    bot.log.info("Saved per-channel overrides for channel %s: %s", cid, override or "global defaults")
    return web.json_response(
        {
            "ok": True,
            "channel_settings": all_cfg,
            "effective": bot.get_effective_channel_config(cid),
            "message": f"Saved custom settings for channel {cid}.",
        }
    )


# ---------- app lifecycle ----------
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
    await _stop_scheduler_cleanly()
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
    app.router.add_get("/favicon.png", favicon_png_handler)
    app.router.add_get("/favicon.ico", favicon_ico_handler)
    app.router.add_get("/health", health_handler)

    # Discord OAuth2 routes
    app.router.add_get("/api/auth/me", auth_me_handler)
    app.router.add_post("/api/auth/setup", auth_setup_handler)
    app.router.add_get("/auth/login", auth_login_handler)
    app.router.add_get("/auth/callback", auth_callback_handler)
    app.router.add_get("/auth/logout", auth_logout_handler)
    app.router.add_post("/auth/logout", auth_logout_handler)

    # Dashboard & Bot Control API (all protected by mandatory Discord OAuth2)
    app.router.add_get("/api/status", status_handler)
    app.router.add_get("/api/deals", deals_handler)
    app.router.add_post("/api/bot/token", set_token_handler)
    app.router.add_post("/api/bot/start", bot_start_handler)
    app.router.add_post("/api/bot/toggle-scheduler", scheduler_toggle_handler)
    app.router.add_get("/api/channels", channels_handler)
    app.router.add_post("/api/channels", set_channel_handler)
    app.router.add_post("/api/channel", set_channel_handler)
    app.router.add_get("/api/channels/settings", channel_settings_get_handler)
    app.router.add_post("/api/channels/{channel_id}/settings", channel_settings_save_handler)
    app.router.add_get("/api/guilds/{guild_id}/roles", guild_roles_handler)
    app.router.add_get("/api/sales", sales_list_handler)
    app.router.add_post("/api/sales", sales_upsert_handler)
    app.router.add_delete("/api/sales/{sale_id}", sales_delete_handler)
    app.router.add_get("/api/steam/search", steam_search_handler)
    app.router.add_post("/api/watchlist", watchlist_add_handler)
    app.router.add_delete("/api/watchlist/{appid}", watchlist_delete_handler)
    app.router.add_post("/api/actions/check", check_now_handler)
    app.router.add_post("/api/actions/test-channel", test_channel_handler)
    app.router.add_post("/api/actions/cleanup", cleanup_handler)
    app.router.add_post("/api/actions/revert", revert_handler)
    app.router.add_post("/api/settings", settings_handler)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def _check_port_free(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((check_host, port))
            return True
        except OSError:
            return False


def _disable_windows_quick_edit() -> None:
    """Disable Windows console QuickEdit mode so clicking inside the CMD window never freezes the server."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_QUICK_EDIT_MODE = 0x0040
            ENABLE_EXTENDED_FLAGS = 0x0080
            new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
            kernel32.SetConsoleMode(handle, new_mode)
    except Exception:
        pass


def run_server() -> None:
    _disable_windows_quick_edit()
    if not _is_cloud_env():
        if not bot.acquire_instance_lock(exit_on_busy=False):
            print(f"Steam Sale Bot is already running at http://localhost:{PORT}")
            sys.exit(0)
        if not _check_port_free(HOST, PORT):
            sys.exit(
                f"Port {PORT} is already in use on this computer.\n"
                f"Close the other app using port {PORT}, or set PORT=8081 in .env (and add http://localhost:8081/auth/callback in Discord OAuth2)."
            )

    print(f"Steam Sale Bot Web Dashboard running at http://localhost:{PORT}")
    if _oauth_configured():
        print("Discord OAuth2 Login: REQUIRED (enabled)")
    else:
        print("Discord OAuth2 Login: REQUIRED (open http://localhost:%d to enter your Discord Client ID & Secret)" % PORT)
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    run_server()
