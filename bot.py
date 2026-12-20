import asyncio
import json
import logging
import os
import re
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
ENV_EXAMPLE = BASE / ".env.example"

# Load local .env first so DATA_DIR can be configured there or via host env vars
if (BASE / ".env").exists():
    load_dotenv(BASE / ".env")

_raw_data_dir = os.getenv("DATA_DIR", "").strip()
DATA_DIR = Path(_raw_data_dir).expanduser().resolve() if _raw_data_dir else BASE
if DATA_DIR != BASE:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

ENV_FILE = DATA_DIR / ".env"
if DATA_DIR != BASE and ENV_FILE.exists():
    load_dotenv(ENV_FILE, override=True)

PLACEHOLDER_TOKENS = {"paste-your-bot-token-here", "your-bot-token-here"}
PLACEHOLDER_CHANNEL_IDS = {0, 123456789012345678}

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if TOKEN in PLACEHOLDER_TOKENS:
    TOKEN = ""


def parse_channel_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if s.isdigit():
            cid = int(s)
            if cid not in PLACEHOLDER_CHANNEL_IDS and cid not in ids:
                ids.append(cid)
    return ids


def _clean_role_id(raw: str | None) -> str:
    s = str(raw or "").strip()
    return s if s.isdigit() else ""


_raw_channels = os.getenv("CHANNEL_IDS", "").strip() or os.getenv("CHANNEL_ID", "").strip()
CHANNEL_IDS: list[int] = parse_channel_ids(_raw_channels)
CHANNEL_ID: int = CHANNEL_IDS[0] if CHANNEL_IDS else 0
COUNTRY = os.getenv("STEAM_COUNTRY", "PH").strip().upper() or "PH"  # store region (prices/currency)
try:
    MIN_DISCOUNT = max(1, min(99, int(os.getenv("MIN_DISCOUNT", "50"))))  # only post deals >= this %
except ValueError:
    MIN_DISCOUNT = 50
try:
    CHECK_MINUTES = max(1.0, min(1440.0, float(os.getenv("CHECK_INTERVAL_MINUTES", "30"))))
except ValueError:
    CHECK_MINUTES = 30.0
try:
    MAX_PER_CHECK = max(1, min(200, int(os.getenv("MAX_DEALS_PER_CHECK", "50"))))
except ValueError:
    MAX_PER_CHECK = 50
try:
    EXPIRE_FALLBACK_HOURS = max(1, min(720, int(os.getenv("EXPIRE_FALLBACK_HOURS", "72"))))
except ValueError:
    EXPIRE_FALLBACK_HOURS = 72
try:
    MIN_REVIEWS = max(0, int(os.getenv("MIN_REVIEWS", "0")))
except ValueError:
    MIN_REVIEWS = 0
try:
    MIN_REVIEW_PERCENT = max(0, min(100, int(os.getenv("MIN_REVIEW_PERCENT", "0"))))
except ValueError:
    MIN_REVIEW_PERCENT = 0
try:
    MAX_PRICE = max(0.0, float(os.getenv("MAX_PRICE", "0")))
except ValueError:
    MAX_PRICE = 0.0
EXCLUDE_NSFW = os.getenv("EXCLUDE_NSFW", "false").strip().lower() in ("1", "true", "yes")
FREE_ROLE_ID = _clean_role_id(os.getenv("FREE_ROLE_ID", ""))
SALE_ROLE_ID = _clean_role_id(os.getenv("SALE_ROLE_ID", ""))
DEAL_ROLE_ID = _clean_role_id(os.getenv("DEAL_ROLE_ID", ""))
ITAD_API_KEY = os.getenv("ITAD_API_KEY", "").strip()


def make_http_session() -> aiohttp.ClientSession:
    """Create an aiohttp ClientSession with Happy Eyeballs enabled to avoid dead-IP SYN hangs."""
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(happy_eyeballs_delay=0.25))


def set_target_channels(ids: list[int]) -> list[int]:
    global CHANNEL_IDS, CHANNEL_ID
    dedup: list[int] = []
    for cid in ids:
        cid_int = int(cid)
        if cid_int > 0 and cid_int not in PLACEHOLDER_CHANNEL_IDS and cid_int not in dedup:
            dedup.append(cid_int)
    CHANNEL_IDS = dedup
    CHANNEL_ID = dedup[0] if dedup else 0
    return CHANNEL_IDS


def save_env_var(key: str, value: str) -> None:
    """Update or append KEY=value in .env safely without disturbing other entries."""
    clean_value = str(value).replace("\r", "").replace("\n", "").strip()
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    elif ENV_EXAMPLE.exists():
        lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()

    prefix = f"{key}="
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.strip().startswith(prefix):
            new_lines.append(f"{key}={clean_value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={clean_value}")

    content = "\n".join(new_lines) + "\n"
    tmp = ENV_FILE.with_suffix(".env.tmp")
    tmp.write_text(content, encoding="utf-8")
    try:
        os.replace(tmp, ENV_FILE)
    except PermissionError:
        # Windows antivirus / file indexer fallback
        ENV_FILE.write_text(content, encoding="utf-8")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    os.environ[key] = clean_value

STEAM_URL = "https://store.steampowered.com/api/featuredcategories"
STEAM_QUERY_URL = "https://api.steampowered.com/IStoreQueryService/Query/v1/"
STEAM_BROWSE_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_ASSET_CDN = "https://shared.akamai.steamstatic.com/store_item_assets/"
STEAM_URL_TYPES = {0: "app", 1: "sub", 2: "bundle"}
ITAD_LOOKUP_URL = "https://api.isthereanydeal.com/lookup/id/shop/61/v1"
ITAD_HISTORY_LOW_URL = "https://api.isthereanydeal.com/games/historylow/v1"
NSFW_CONTENT_DESCRIPTORS = {3, 4}  # 3 = Adult Only Sexual Content, 4 = Frequent Nudity/Sexual Content

SEEN_FILE = DATA_DIR / "seen_deals.json"              # posted deal/sale keys (auto-pruned)
SENT_FILE = DATA_DIR / "sent_messages.json"           # message records for auto-expiry & instant revert
WATCHLIST_FILE = DATA_DIR / "watchlist.json"          # per-user Steam game watchlist
CHANNEL_CONFIG_FILE = DATA_DIR / "channel_settings.json"  # per-channel overrides & role pings
SALES_FILE = DATA_DIR / "sales.json"                  # editable sale calendar
DEFAULT_SALES_FILE = BASE / "sales.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("steam-sale-bot")

# Concurrency guard so scheduled checks and manual dashboard triggers never overlap
_check_lock = asyncio.Lock()


def is_check_running() -> bool:
    return _check_lock.locked()

# Tracks latest Steam fetch status for the Web Dashboard
LAST_FETCH: dict = {
    "time": None,
    "ok": None,
    "total": 0,
    "catalog_total": 0,
    "new": 0,
    "titles": [],
    "error": None,
}

# ---------- prevent two copies running at once (a common cause of duplicate posts) ----------
_lock: socket.socket | None = None


def acquire_instance_lock(port: int = 47653, *, exit_on_busy: bool = True) -> bool:
    global _lock
    if _lock is not None:
        return True
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
        _lock = sock
        return True
    except OSError:
        sock.close()
        if exit_on_busy:
            sys.exit("Another copy of the bot is already running. Close it first, then start again.")
        return False


# ---------- helpers ----------
def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize naive datetimes to UTC."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_duration(delta: timedelta) -> str:
    total_seconds = int(delta.total_seconds())
    if total_seconds <= 0:
        return "Ended"
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if not days and minutes:
        parts.append(f"{minutes}m")
    return " ".join(parts) or "<1m"


def steam_item_url(item: dict) -> str:
    kind = STEAM_URL_TYPES.get(item.get("type", 0), "app")
    return f"https://store.steampowered.com/{kind}/{item['id']}"


def steamdb_item_url(item: dict) -> str:
    kind = STEAM_URL_TYPES.get(item.get("type", 0), "app")
    return f"https://steamdb.info/{kind}/{item['id']}/"


def is_free_to_keep(item: dict) -> bool:
    """Return True for genuine limited-time 100%-off free-to-keep Steam deals."""
    pct = item.get("discount_percent", 0) or 0
    if pct >= 100 and item.get("discounted", True):
        return True
    orig = item.get("original_price")
    final = item.get("final_price")
    if item.get("discounted") and isinstance(orig, (int, float)) and orig > 0 and final == 0:
        return True
    return False


def deal_seen_key(item: dict) -> str:
    """Stable deduplication key per game & sale window (rounded to day to ignore timestamp jitter)."""
    kind = item.get("type", 0)
    item_id = item["id"]
    exp_ts = item.get("discount_expiration")
    if isinstance(exp_ts, (int, float)) and exp_ts > 0:
        return f"deal:{kind}:{item_id}:{int(exp_ts) // 86400}"
    return f"deal:{kind}:{item_id}"


def prune_seen(seen: set[str], now: datetime) -> int:
    """Remove expired deal:*, watch:*, dm:*, and ended seasonal sale entries from seen_deals.json."""
    today_day = int(now.timestamp()) // 86400
    ended_sale_ids = {s["id"] for s in load_sales() if s["end"] <= now}
    expired: list[str] = []
    for key in seen:
        # Support legacy (deal:0:id:day), per-channel (ch:cid:deal:0:id:day), and DM (dm:uid:watch:id:day) keys
        core = key
        if core.startswith(("ch:", "dm:")):
            parts_prefix = core.split(":", 2)
            core = parts_prefix[2] if len(parts_prefix) == 3 else core
        parts = core.split(":")
        if len(parts) == 4 and parts[0] == "deal" and parts[3].isdigit():
            if int(parts[3]) < today_day:
                expired.append(key)
        elif len(parts) == 3 and parts[0] == "watch" and parts[2].isdigit():
            if int(parts[2]) < today_day:
                expired.append(key)
        elif len(parts) == 2 and parts[1] in ("announced", "ending") and parts[0] in ended_sale_ids:
            expired.append(key)
    for key in expired:
        seen.discard(key)
    return len(expired)


# ---------- sale calendar ----------
def _sales_source_path() -> Path | None:
    if SALES_FILE.exists():
        return SALES_FILE
    if DEFAULT_SALES_FILE.exists():
        return DEFAULT_SALES_FILE
    return None


def load_sales() -> list[dict]:
    """Reloaded on every check, so you can edit sales.json without restarting."""
    src = _sales_source_path()
    if src is None:
        log.warning("sales.json not found at %s", SALES_FILE)
        return []
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except Exception:
        log.exception("Could not read sales.json")
        return []

    sales = []
    for entry in raw:
        try:
            sales.append(
                {
                    "id": str(entry["id"]),
                    "name": str(entry["name"]),
                    "start": parse_iso_utc(entry["start"]),
                    "end": parse_iso_utc(entry["end"]),
                }
            )
        except Exception:
            log.warning("Skipping invalid sale entry in sales.json: %r", entry)
    return sales


def load_sales_raw() -> list[dict]:
    """Return normalized JSON-serializable seasonal sale entries sorted by start date."""
    sales = sorted(load_sales(), key=lambda s: s["start"])
    return [
        {
            "id": s["id"],
            "name": s["name"],
            "start": s["start"].isoformat(),
            "end": s["end"].isoformat(),
        }
        for s in sales
    ]


def save_sales(entries: list[dict]) -> list[dict]:
    """Validate and atomically persist seasonal sale entries to SALES_FILE."""
    cleaned: list[dict] = []
    seen_ids: set[str] = set()
    for entry in entries:
        sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(entry.get("id", "")).strip()).strip("-").lower()
        name = str(entry.get("name", "")).strip()
        if not name:
            raise ValueError("Sale name is required.")
        if not sid:
            sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-").lower() or f"sale-{len(cleaned)+1}"
        if sid in seen_ids:
            raise ValueError(f"Duplicate sale id: {sid}")
        start_dt = parse_iso_utc(str(entry.get("start", "")).strip())
        end_dt = parse_iso_utc(str(entry.get("end", "")).strip())
        if end_dt <= start_dt:
            raise ValueError(f"Sale '{name}' end date must be after start date.")
        seen_ids.add(sid)
        cleaned.append(
            {
                "id": sid,
                "name": name,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "_start_dt": start_dt,
            }
        )
    cleaned.sort(key=lambda s: s["_start_dt"])
    out = [{"id": s["id"], "name": s["name"], "start": s["start"], "end": s["end"]} for s in cleaned]
    _atomic_write_json(SALES_FILE, out)
    return out


def active_sale(now: datetime) -> dict | None:
    """Return only the latest currently active sale (by start time)."""
    active = [s for s in load_sales() if s["start"] <= now < s["end"]]
    if not active:
        return None
    return max(active, key=lambda s: s["start"])


# ---------- state ----------
def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.replace(tmp, path)
    except PermissionError:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_channel_settings() -> dict[str, dict]:
    """Load per-channel setting overrides: {channel_id_str: {...}}."""
    if not CHANNEL_CONFIG_FILE.exists():
        return {}
    try:
        data = json.loads(CHANNEL_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError, TypeError):
        log.warning("Could not read %s; using global defaults.", CHANNEL_CONFIG_FILE)
    return {}


def save_channel_settings(settings: dict[str, dict]) -> None:
    cleaned = {str(k): dict(v) for k, v in settings.items() if isinstance(v, dict) and v}
    _atomic_write_json(CHANNEL_CONFIG_FILE, cleaned)


def get_effective_channel_config(channel_id: int | str) -> dict:
    """Merge global defaults with per-channel overrides."""
    overrides = load_channel_settings().get(str(channel_id), {})
    eff_country = str(overrides.get("country") or "").strip().upper()[:2] or COUNTRY
    eff_min_disc = (
        max(1, min(99, int(overrides["min_discount"])))
        if overrides.get("min_discount") not in (None, "")
        else MIN_DISCOUNT
    )
    eff_min_rev = (
        max(0, int(overrides["min_reviews"]))
        if overrides.get("min_reviews") not in (None, "")
        else MIN_REVIEWS
    )
    eff_min_rev_pct = (
        max(0, min(100, int(overrides["min_review_percent"])))
        if overrides.get("min_review_percent") not in (None, "")
        else MIN_REVIEW_PERCENT
    )
    eff_max_price = (
        max(0.0, float(overrides["max_price"]))
        if overrides.get("max_price") not in (None, "")
        else MAX_PRICE
    )
    eff_exclude_nsfw = (
        bool(overrides["exclude_nsfw"])
        if overrides.get("exclude_nsfw") is not None
        else EXCLUDE_NSFW
    )
    eff_free_role = (
        _clean_role_id(overrides["free_role_id"])
        if "free_role_id" in overrides and overrides["free_role_id"] is not None
        else FREE_ROLE_ID
    )
    eff_sale_role = (
        _clean_role_id(overrides["sale_role_id"])
        if "sale_role_id" in overrides and overrides["sale_role_id"] is not None
        else SALE_ROLE_ID
    )
    eff_deal_role = (
        _clean_role_id(overrides["deal_role_id"])
        if "deal_role_id" in overrides and overrides["deal_role_id"] is not None
        else DEAL_ROLE_ID
    )
    return {
        "country": eff_country,
        "min_discount": eff_min_disc,
        "min_reviews": eff_min_rev,
        "min_review_percent": eff_min_rev_pct,
        "max_price": eff_max_price,
        "exclude_nsfw": eff_exclude_nsfw,
        "free_role_id": eff_free_role,
        "sale_role_id": eff_sale_role,
        "deal_role_id": eff_deal_role,
    }


def load_seen() -> set[str] | None:
    """Load seen keys. Returns None on read/parse error to avoid re-spamming."""
    if not SEEN_FILE.exists():
        return set()
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return set(data)
    except (OSError, json.JSONDecodeError, TypeError):
        log.exception("Failed to read %s; skipping post cycle to prevent duplicate spam.", SEEN_FILE)
        return None


def save_seen(seen: set[str]) -> None:
    _atomic_write_json(SEEN_FILE, sorted(seen))


def load_sent_records() -> list[dict]:
    """Load tracked message records: [{'id': int, 'channel_id': int | None, 'expires_at': int | None}]."""
    if not SENT_FILE.exists():
        return []
    try:
        data = json.loads(SENT_FILE.read_text(encoding="utf-8"))
        records: dict[int, dict] = {}
        for entry in data:
            if isinstance(entry, int):
                records[entry] = {"id": entry, "channel_id": CHANNEL_ID or None, "expires_at": None}
            elif isinstance(entry, dict) and "id" in entry:
                mid = int(entry["id"])
                exp = entry.get("expires_at")
                cid = entry.get("channel_id")
                records[mid] = {
                    "id": mid,
                    "channel_id": int(cid) if isinstance(cid, (int, float)) else (CHANNEL_ID or None),
                    "expires_at": int(exp) if isinstance(exp, (int, float)) else None,
                }
        return sorted(records.values(), key=lambda r: r["id"])
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        log.warning("Could not read %s; starting fresh message list.", SENT_FILE)
        return []


def save_sent_records(records: list[dict]) -> None:
    dedup = {
        int(r["id"]): {
            "id": int(r["id"]),
            "channel_id": r.get("channel_id"),
            "expires_at": r.get("expires_at"),
        }
        for r in records
    }
    _atomic_write_json(SENT_FILE, sorted(dedup.values(), key=lambda r: r["id"]))


def record_sent_message(msg_id: int, channel_id: int | None = None, expires_at: int | None = None) -> None:
    records = load_sent_records()
    records = [r for r in records if r["id"] != msg_id]
    records.append({"id": msg_id, "channel_id": channel_id or CHANNEL_ID or None, "expires_at": expires_at})
    save_sent_records(records)


def _normalize_watcher(raw) -> dict | None:
    """Normalize either a legacy integer user_id or a rich watcher dict."""
    if isinstance(raw, int):
        return {
            "user_id": raw,
            "guild_id": None,
            "channel_id": None,
            "min_discount": 0,
            "max_price": None,
            "dm": False,
        }
    if isinstance(raw, dict) and raw.get("user_id") is not None:
        try:
            uid = int(raw["user_id"])
        except (TypeError, ValueError):
            return None
        gid = raw.get("guild_id")
        cid = raw.get("channel_id")
        md = raw.get("min_discount")
        mp = raw.get("max_price")
        return {
            "user_id": uid,
            "guild_id": int(gid) if gid not in (None, "") else None,
            "channel_id": int(cid) if cid not in (None, "") else None,
            "min_discount": max(0, min(99, int(md))) if md not in (None, "") else 0,
            "max_price": max(0.0, float(mp)) if mp not in (None, "") else None,
            "dm": bool(raw.get("dm", False)),
        }
    return None


def load_watchlist() -> dict[str, dict]:
    """
    Load watchlist normalized to:
    {appid_str: {'name': str, 'watchers': [{'user_id', 'guild_id', 'channel_id', 'min_discount', 'max_price', 'dm'}]}}
    Backward-compatible with legacy {'users': [int, ...]} entries.
    """
    if not WATCHLIST_FILE.exists():
        return {}
    try:
        data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        normalized: dict[str, dict] = {}
        for aid, info in data.items():
            if not isinstance(info, dict):
                continue
            watchers: list[dict] = []
            seen_keys: set[tuple[int, int | None]] = set()
            raw_list = info.get("watchers") if isinstance(info.get("watchers"), list) else info.get("users", [])
            for raw_w in raw_list:
                w = _normalize_watcher(raw_w)
                if not w:
                    continue
                dedup_key = (w["user_id"], w["guild_id"])
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    watchers.append(w)
            if watchers:
                normalized[str(aid)] = {
                    "name": str(info.get("name") or f"App {aid}"),
                    "watchers": watchers,
                }
        return normalized
    except (OSError, json.JSONDecodeError, TypeError):
        log.warning("Could not read %s; starting with empty watchlist.", WATCHLIST_FILE)
    return {}


def save_watchlist(watchlist: dict[str, dict]) -> None:
    cleaned: dict[str, dict] = {}
    for aid, info in watchlist.items():
        watchers = [w for w in (_normalize_watcher(x) for x in info.get("watchers", [])) if w]
        if watchers:
            cleaned[str(aid)] = {"name": str(info.get("name") or f"App {aid}"), "watchers": watchers}
    _atomic_write_json(WATCHLIST_FILE, cleaned)


def add_watcher(
    appid: str | int,
    name: str,
    user_id: int,
    *,
    guild_id: int | None = None,
    channel_id: int | None = None,
    min_discount: int | None = None,
    max_price: float | None = None,
    dm: bool = False,
) -> tuple[bool, dict]:
    """Add or update a watcher entry for (appid, user_id, guild_id). Returns (is_new, watcher)."""
    aid = str(appid)
    watchlist = load_watchlist()
    entry = watchlist.setdefault(aid, {"name": name, "watchers": []})
    entry["name"] = name
    new_w = {
        "user_id": int(user_id),
        "guild_id": int(guild_id) if guild_id is not None else None,
        "channel_id": int(channel_id) if channel_id is not None else None,
        "min_discount": max(0, min(99, int(min_discount))) if min_discount else 0,
        "max_price": round(float(max_price), 2) if max_price is not None and float(max_price) > 0 else None,
        "dm": bool(dm),
    }
    for idx, existing in enumerate(entry["watchers"]):
        if existing["user_id"] == new_w["user_id"] and existing.get("guild_id") in (new_w["guild_id"], None):
            entry["watchers"][idx] = new_w
            save_watchlist(watchlist)
            return False, new_w
    entry["watchers"].append(new_w)
    save_watchlist(watchlist)
    return True, new_w


def remove_watcher(query: str, user_id: int, *, guild_id: int | None = None) -> str | None:
    """Remove a watched game for a user (scoped to guild_id when provided, falling back to any guild)."""
    watchlist = load_watchlist()
    q = query.strip().lower()
    for aid, info in list(watchlist.items()):
        if q != aid and q not in info.get("name", "").lower():
            continue
        matched = [
            w for w in info["watchers"]
            if w["user_id"] == user_id and (guild_id is None or w.get("guild_id") in (guild_id, None))
        ]
        if not matched:
            matched = [w for w in info["watchers"] if w["user_id"] == user_id]
        if matched:
            for m in matched:
                info["watchers"].remove(m)
            removed_name = info.get("name", f"App {aid}")
            if not info["watchers"]:
                del watchlist[aid]
            save_watchlist(watchlist)
            return removed_name
    return None


def remove_watchlist_game(appid: str | int, user_id: int | None = None) -> bool:
    """Remove an entire game (or one user from it) from watchlist.json (used by Web Dashboard)."""
    aid = str(appid)
    watchlist = load_watchlist()
    if aid not in watchlist:
        return False
    if user_id is None:
        del watchlist[aid]
    else:
        watchlist[aid]["watchers"] = [w for w in watchlist[aid]["watchers"] if w["user_id"] != user_id]
        if not watchlist[aid]["watchers"]:
            del watchlist[aid]
    save_watchlist(watchlist)
    return True


def get_user_watchlist(user_id: int, *, guild_id: int | None = None) -> list[dict]:
    """Return a user's watched games (in the current guild, DM entries, or legacy entries)."""
    watchlist = load_watchlist()
    out: list[dict] = []
    for aid, info in watchlist.items():
        for w in info["watchers"]:
            if w["user_id"] != user_id:
                continue
            if guild_id is not None and not w.get("dm") and w.get("guild_id") not in (None, guild_id):
                continue
            out.append({"appid": aid, "name": info["name"], **w})
    return sorted(out, key=lambda x: x["name"].lower())


def watcher_matches_price(watcher: dict, discount_percent: int, final_cents: int | None) -> bool:
    """Return True if a watched game's current discount & price satisfy the watcher's thresholds."""
    if discount_percent <= 0:
        return False
    min_disc = int(watcher.get("min_discount") or 0)
    if min_disc > 0 and discount_percent < min_disc:
        return False
    max_p = watcher.get("max_price")
    if max_p is not None and max_p > 0:
        if final_cents is None or (final_cents / 100.0) > float(max_p):
            return False
    return True


# ---------- steam ----------
def money(cents: int, currency: str) -> str:
    return f"{currency} {cents / 100:,.2f}"


def _build_query_header(assets: dict | None) -> str | None:
    if not isinstance(assets, dict):
        return None
    fmt = assets.get("asset_url_format")
    img = assets.get("header") or assets.get("main_capsule") or assets.get("small_capsule")
    if fmt and img:
        return STEAM_ASSET_CDN + fmt.replace("${FILENAME}", img)
    return None


def _extract_store_query_item(it: dict, country: str) -> dict | None:
    bo = it.get("best_purchase_option") or {}
    pct = bo.get("discount_pct", 0) or 0
    item_id = it.get("appid") or it.get("id")
    if item_id is None:
        return None
    orig_cents = int(bo["original_price_in_cents"]) if bo.get("original_price_in_cents") not in (None, "") else None
    final_cents = int(bo["final_price_in_cents"]) if bo.get("final_price_in_cents") not in (None, "") else None
    active_discounts = bo.get("active_discounts") or []
    exp_ts = active_discounts[0].get("discount_end_date") if active_discounts else None

    reviews = (it.get("reviews") or {}).get("summary_filtered") or {}
    review_count = int(reviews.get("review_count") or 0)
    review_percent = int(reviews.get("percent_positive") or 0) if review_count > 0 else None
    review_label = reviews.get("review_score_label") if review_count > 0 else None

    desc_ids = it.get("content_descriptorids") or []
    is_nsfw = bool(set(desc_ids) & NSFW_CONTENT_DESCRIPTORS)

    item = {
        "id": int(item_id),
        "type": int(it.get("item_type", 0)),
        "name": it.get("name", "Steam Deal"),
        "discounted": bool(pct > 0),
        "discount_percent": int(pct),
        "currency": country,
        "original_price": orig_cents,
        "final_price": final_cents,
        "formatted_original_price": bo.get("formatted_original_price"),
        "formatted_final_price": bo.get("formatted_final_price"),
        "discount_expiration": exp_ts,
        "header_image": _build_query_header(it.get("assets")),
        "review_count": review_count,
        "review_percent": review_percent,
        "review_label": review_label,
        "is_nsfw": is_nsfw,
    }
    if is_free_to_keep(item):
        item["_tag"] = "🎁 FREE TO KEEP"
    return item


async def _fetch_store_query(
    session: aiohttp.ClientSession,
    limit: int,
    *,
    country: str | None = None,
    min_discount: int | None = None,
    exclude_nsfw: bool = False,
    sort: int = 11,
) -> tuple[list[dict], int]:
    """Fetch discounted games from the full Steam Store catalog via IStoreQueryService."""
    eff_country = (country or COUNTRY).upper()
    eff_min = MIN_DISCOUNT if min_discount is None else int(min_discount)
    # Steam ignores min_discount_percent when set to 100; cap API filter at 99 and filter exact >= eff_min locally
    api_min = max(1, min(99, eff_min))
    results: list[dict] = []
    catalog_total = 0
    start = 0
    page_size = min(100, max(limit, 50))

    while len(results) < limit:
        count = min(page_size, limit - len(results))
        filters: dict = {
            "price_filters": {
                "only_specials": True,
                "min_discount_percent": api_min,
            },
            "type_filters": {"include_games": True},
        }
        if exclude_nsfw:
            filters["content_descriptors_excluded"] = sorted(NSFW_CONTENT_DESCRIPTORS)

        payload = {
            "query": {
                "start": start,
                "count": count,
                "sort": sort,  # 11 = Top selling / popular discounted games
                "filters": filters,
            },
            "context": {"language": "english", "country_code": eff_country, "steam_realm": 1},
            "data_request": {"include_assets": True, "include_basic_info": True, "include_reviews": True},
        }
        async with session.get(
            STEAM_QUERY_URL,
            params={"input_json": json.dumps(payload)},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as r:
            r.raise_for_status()
            data = await r.json()

        resp = data.get("response", {})
        catalog_total = resp.get("metadata", {}).get("total_matching_records", catalog_total)
        store_items = resp.get("store_items", [])
        if not store_items:
            break

        for it in store_items:
            parsed = _extract_store_query_item(it, eff_country)
            if parsed is None or parsed["discount_percent"] < eff_min:
                continue
            results.append(parsed)

        start += len(store_items)
        if len(store_items) < count:
            break

    return results, catalog_total


async def _fetch_free_to_keep(
    session: aiohttp.ClientSession,
    *,
    country: str | None = None,
    exclude_nsfw: bool = False,
) -> list[dict]:
    """Dedicated fast query for 100%-off limited-time Free-to-Keep Steam giveaways."""
    try:
        items, _ = await _fetch_store_query(
            session,
            limit=30,
            country=country,
            min_discount=99,
            exclude_nsfw=exclude_nsfw,
            sort=11,
        )
        free_items = []
        for it in items:
            if is_free_to_keep(it):
                it["_tag"] = "🎁 FREE TO KEEP"
                free_items.append(it)
        return free_items
    except Exception:
        log.warning("Could not fetch 100%% free-to-keep query; continuing with main catalog.")
        return []


def filter_deals(
    deals: list[dict],
    *,
    min_discount: int = 0,
    min_reviews: int = 0,
    min_review_percent: int = 0,
    max_price: float = 0.0,
    exclude_nsfw: bool = False,
    search: str | None = None,
) -> list[dict]:
    """Filter deals by discount, review quality, max price, NSFW flag, and search keyword."""
    q = (search or "").strip().lower()
    out: list[dict] = []
    for d in deals:
        pct = int(d.get("discount_percent") or 0)
        if pct < min_discount:
            continue
        if exclude_nsfw and d.get("is_nsfw"):
            continue
        if q:
            hay = f"{d.get('name', '')} {d.get('_tag', '')}".lower()
            if q not in hay:
                continue
        # 100% Free-to-Keep giveaways bypass review/price thresholds so genuine free games are never hidden
        if is_free_to_keep(d):
            out.append(d)
            continue
        if min_reviews > 0:
            rc = d.get("review_count")
            if rc is None or int(rc) < min_reviews:
                continue
        if min_review_percent > 0:
            rp = d.get("review_percent")
            if rp is None or int(rp) < min_review_percent:
                continue
        if max_price > 0:
            fp = d.get("final_price")
            if fp is None or (float(fp) / 100.0) > max_price:
                continue
        out.append(d)
    return out


_ITAD_CACHE: dict[tuple[str, int], tuple[float, dict]] = {}
_ITAD_CACHE_TTL = 1800.0  # 30 minutes


async def fetch_itad_historical_lows(appids: list[int], country: str | None = None) -> dict[int, dict]:
    """
    Optional IsThereAnyDeal API v2 historical low lookup for Steam App IDs.
    Returns {appid: {'amount': float, 'currency': str, 'cut': int}} when ITAD_API_KEY is configured.
    """
    if not ITAD_API_KEY or not appids:
        return {}
    eff_country = (country or COUNTRY).upper()
    now_mono = asyncio.get_running_loop().time()
    out: dict[int, dict] = {}
    missing: list[int] = []

    for aid in dict.fromkeys(int(a) for a in appids if a):
        cached = _ITAD_CACHE.get((eff_country, aid))
        if cached and (now_mono - cached[0]) < _ITAD_CACHE_TTL:
            if cached[1]:
                out[aid] = cached[1]
        else:
            missing.append(aid)

    if not missing:
        return out

    try:
        async with make_http_session() as session:
            # Step 1: Map Steam app/{id} -> ITAD UUID
            shop_keys = [f"app/{aid}" for aid in missing[:100]]
            async with session.post(
                ITAD_LOOKUP_URL,
                params={"key": ITAD_API_KEY},
                json=shop_keys,
                timeout=aiohttp.ClientTimeout(total=6),
            ) as r:
                if r.status != 200:
                    return out
                lookup_map = await r.json()
            if not isinstance(lookup_map, dict):
                return out

            uuid_to_aid: dict[str, int] = {}
            for aid in missing[:100]:
                gid = lookup_map.get(f"app/{aid}")
                if isinstance(gid, str) and gid:
                    uuid_to_aid[gid] = aid
                else:
                    _ITAD_CACHE[(eff_country, aid)] = (now_mono, {})

            if not uuid_to_aid:
                return out

            # Step 2: Fetch historical lows for mapped ITAD UUIDs
            async with session.post(
                ITAD_HISTORY_LOW_URL,
                params={"key": ITAD_API_KEY, "country": eff_country},
                json=list(uuid_to_aid.keys()),
                timeout=aiohttp.ClientTimeout(total=6),
            ) as r:
                if r.status != 200:
                    return out
                low_list = await r.json()
            if not isinstance(low_list, list):
                return out

            for entry in low_list:
                gid = entry.get("id")
                aid = uuid_to_aid.get(gid)
                if aid is None:
                    continue
                low_all = entry.get("low") or {}
                price_obj = low_all.get("price") or {}
                amount = price_obj.get("amount")
                amount_int = price_obj.get("amountInt")
                cur = price_obj.get("currency") or eff_country
                cut = low_all.get("cut")
                if amount is not None or amount_int is not None:
                    info = {
                        "amount": float(amount) if amount is not None else float(amount_int) / 100.0,
                        "amount_cents": int(amount_int) if amount_int is not None else int(round(float(amount) * 100)),
                        "currency": str(cur),
                        "cut": int(cut or 0),
                    }
                    _ITAD_CACHE[(eff_country, aid)] = (now_mono, info)
                    out[aid] = info
                else:
                    _ITAD_CACHE[(eff_country, aid)] = (now_mono, {})
    except Exception:
        log.debug("ITAD historical low lookup skipped/failed.", exc_info=True)
    return out


def _apply_itad_info(deals: list[dict], itad_map: dict[int, dict]) -> None:
    for d in deals:
        if d.get("type", 0) != 0:
            continue
        info = itad_map.get(int(d["id"]))
        if not info:
            continue
        d["itad_low_cents"] = info["amount_cents"]
        d["itad_low_currency"] = info["currency"]
        d["itad_low_cut"] = info["cut"]
        fp = d.get("final_price")
        pct = int(d.get("discount_percent") or 0)
        if fp is not None and info["amount_cents"] > 0 and fp <= info["amount_cents"]:
            d["is_all_time_low"] = True
        elif info["cut"] > 0 and pct >= info["cut"]:
            d["is_all_time_low"] = True
        else:
            d["is_all_time_low"] = False


async def fetch_deals(
    limit: int | None = None,
    *,
    country: str | None = None,
    min_discount: int | None = None,
    min_reviews: int | None = None,
    min_review_percent: int | None = None,
    max_price: float | None = None,
    exclude_nsfw: bool | None = None,
    search: str | None = None,
    include_free: bool = True,
    include_itad: bool = True,
    update_last_fetch: bool = True,
) -> list[dict]:
    eff_country = (country or COUNTRY).upper()
    eff_min_disc = MIN_DISCOUNT if min_discount is None else int(min_discount)
    eff_min_rev = MIN_REVIEWS if min_reviews is None else int(min_reviews)
    eff_min_rev_pct = MIN_REVIEW_PERCENT if min_review_percent is None else int(min_review_percent)
    eff_max_price = MAX_PRICE if max_price is None else float(max_price)
    eff_exclude_nsfw = EXCLUDE_NSFW if exclude_nsfw is None else bool(exclude_nsfw)

    target_limit = max(limit or MAX_PER_CHECK, 50)
    # Fetch extra headroom when quality/search filters are active so we still return plenty of results
    has_extra_filters = bool(eff_min_rev > 0 or eff_min_rev_pct > 0 or eff_max_price > 0 or (search or "").strip())
    query_limit = min(200, target_limit * 2) if has_extra_filters else target_limit
    params = {"cc": eff_country, "l": "english"}

    try:
        async with make_http_session() as session:
            # 1) Full Steam catalog search (thousands of active sales) + reviews
            query_items, catalog_total = await _fetch_store_query(
                session,
                limit=query_limit,
                country=eff_country,
                min_discount=eff_min_disc,
                exclude_nsfw=eff_exclude_nsfw,
            )

            # 2) Dedicated 100%-off Free-to-Keep giveaway check
            free_items = (
                await _fetch_free_to_keep(session, country=eff_country, exclude_nsfw=eff_exclude_nsfw)
                if include_free
                else []
            )

            # 3) Featured categories (adds Daily Deal tags & featured bundles)
            featured_items: list[dict] = []
            try:
                async with session.get(STEAM_URL, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    r.raise_for_status()
                    data = await r.json()
                for key, section in data.items():
                    if not isinstance(section, dict):
                        continue
                    sec_id = section.get("id")
                    if key in ("specials", "top_sellers", "new_releases") or sec_id == "cat_dailydeal":
                        tag = "🔥 Daily Deal" if sec_id == "cat_dailydeal" else None
                        for raw_item in section.get("items", []):
                            item = dict(raw_item)
                            if tag:
                                item["_tag"] = tag
                            if is_free_to_keep(item):
                                item["_tag"] = "🎁 FREE TO KEEP"
                            featured_items.append(item)
            except Exception:
                log.warning("Could not fetch featuredcategories; using full store query results only.")

        # Deduplicate by (type, id), keeping Free-to-Keep / Daily Deal tags, review data, and highest discount
        unique: dict[tuple[int, int], dict] = {}
        for item in free_items + query_items + featured_items:
            item_id = item.get("id")
            if item_id is None:
                continue
            if not item.get("discounted") or item.get("discount_percent", 0) < eff_min_disc:
                continue
            key = (int(item.get("type", 0)), int(item_id))
            if key not in unique:
                unique[key] = item
            else:
                existing = unique[key]
                # Prefer higher discount, while merging rich metadata (reviews, tag, expiration)
                if item.get("discount_percent", 0) > existing.get("discount_percent", 0):
                    for meta_k in ("_tag", "discount_expiration", "review_count", "review_percent", "review_label", "is_nsfw"):
                        if existing.get(meta_k) and not item.get(meta_k):
                            item[meta_k] = existing[meta_k]
                    unique[key] = item
                else:
                    if item.get("_tag") and (not existing.get("_tag") or is_free_to_keep(item)):
                        existing["_tag"] = item["_tag"]
                    for meta_k in ("discount_expiration", "review_count", "review_percent", "review_label", "is_nsfw"):
                        if item.get(meta_k) and not existing.get(meta_k):
                            existing[meta_k] = item[meta_k]

        filtered = filter_deals(
            list(unique.values()),
            min_discount=eff_min_disc,
            min_reviews=eff_min_rev,
            min_review_percent=eff_min_rev_pct,
            max_price=eff_max_price,
            exclude_nsfw=eff_exclude_nsfw,
            search=search,
        )

        # Sort: 100% Free-to-Keep first, then highest discount %, then most reviewed
        deals = sorted(
            filtered,
            key=lambda i: (1 if is_free_to_keep(i) else 0, i.get("discount_percent", 0), i.get("review_count") or 0),
            reverse=True,
        )

        # Optional ITAD All-Time Low enrichment for top results
        if include_itad and ITAD_API_KEY and deals:
            appids = [int(d["id"]) for d in deals[:target_limit] if d.get("type", 0) == 0]
            itad_map = await fetch_itad_historical_lows(appids, country=eff_country)
            _apply_itad_info(deals, itad_map)

        if update_last_fetch:
            LAST_FETCH.update(
                {
                    "time": datetime.now(timezone.utc),
                    "ok": True,
                    "total": len(deals),
                    "catalog_total": catalog_total,
                    "titles": [f"{d.get('name', 'Unknown')} (-{d.get('discount_percent', 0)}%)" for d in deals[:5]],
                    "error": None,
                }
            )
        return deals
    except Exception as exc:
        if update_last_fetch:
            LAST_FETCH.update(
                {
                    "time": datetime.now(timezone.utc),
                    "ok": False,
                    "total": 0,
                    "catalog_total": 0,
                    "new": 0,
                    "titles": [],
                    "error": str(exc),
                }
            )
        raise


async def fetch_game_price_details(query: str, *, country: str | None = None) -> dict | None:
    """Fetch complete price, sale end date, review score, and optional ITAD historical low for /price <game>."""
    eff_country = (country or COUNTRY).upper()
    found = await search_steam_game(query)
    if not found:
        return None
    aid = int(found["id"])
    item: dict = {
        "id": aid,
        "type": 0,
        "name": found["name"],
        "header_image": found.get("header_image") or f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg",
        "currency": eff_country,
        "discounted": False,
        "discount_percent": 0,
        "is_free_game": False,
    }

    async with make_http_session() as session:
        # 1) Modern IStoreBrowseService returns pricing, exact sale end date, reviews & assets in one call
        browse_ok = False
        try:
            payload = {
                "ids": [{"appid": aid}],
                "context": {"language": "english", "country_code": eff_country, "steam_realm": 1},
                "data_request": {"include_assets": True, "include_basic_info": True, "include_reviews": True},
            }
            async with session.get(
                STEAM_BROWSE_URL,
                params={"input_json": json.dumps(payload)},
                timeout=aiohttp.ClientTimeout(total=12),
            ) as r:
                if r.status == 200:
                    bdata = await r.json()
                    store_items = bdata.get("response", {}).get("store_items") or []
                    if store_items:
                        raw_it = store_items[0]
                        parsed = _extract_store_query_item(raw_it, eff_country)
                        if parsed:
                            item.update(parsed)
                            item["is_free_game"] = bool(raw_it.get("is_free"))
                            browse_ok = True
        except Exception:
            log.debug("IStoreBrowseService failed in fetch_game_price_details for %s", aid, exc_info=True)

        # 2) Fallback to appdetails if IStoreBrowseService didn't return pricing
        if not browse_ok or (item.get("final_price") is None and not item.get("is_free_game")):
            try:
                async with session.get(
                    STEAM_APPDETAILS_URL,
                    params={"appids": str(aid), "cc": eff_country, "l": "english"},
                    timeout=aiohttp.ClientTimeout(total=12),
                ) as r:
                    if r.status == 200:
                        data = await r.json()
                        entry = data.get(str(aid), {})
                        if entry.get("success") and isinstance(entry.get("data"), dict):
                            d = entry["data"]
                            item["name"] = d.get("name") or item["name"]
                            item["header_image"] = d.get("header_image") or item["header_image"]
                            item["is_free_game"] = bool(d.get("is_free"))
                            po = d.get("price_overview")
                            if isinstance(po, dict):
                                item["currency"] = po.get("currency", eff_country)
                                item["original_price"] = po.get("initial")
                                item["final_price"] = po.get("final")
                                item["formatted_original_price"] = po.get("initial_formatted")
                                item["formatted_final_price"] = po.get("final_formatted")
                                item["discount_percent"] = int(po.get("discount_percent") or 0)
                                item["discounted"] = item["discount_percent"] > 0
                                if is_free_to_keep(item):
                                    item["_tag"] = "🎁 FREE TO KEEP"
            except Exception:
                log.debug("appdetails failed in fetch_game_price_details for %s", aid, exc_info=True)

    # 3) Optional ITAD historical low
    if ITAD_API_KEY:
        itad_map = await fetch_itad_historical_lows([aid], country=eff_country)
        _apply_itad_info([item], itad_map)

    return item


async def search_steam_games(query: str, limit: int = 10, timeout: float = 2.5) -> list[dict]:
    """Live Steam store search returning real matching games with ID, name, and price."""
    term = query.strip()
    if not term:
        return []

    m = re.search(r"/app/(\d+)", term)
    appid = m.group(1) if m else (term if term.isdigit() else None)

    async with make_http_session() as session:
        if appid:
            async with session.get(
                STEAM_APPDETAILS_URL,
                params={"appids": appid, "cc": COUNTRY, "l": "english"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as r:
                r.raise_for_status()
                data = await r.json()
            entry = data.get(str(appid), {})
            if entry.get("success") and isinstance(entry.get("data"), dict):
                d = entry["data"]
                po = d.get("price_overview") or {}
                price = (
                    {"currency": po.get("currency", COUNTRY), "initial": po.get("initial"), "final": po.get("final")}
                    if po
                    else None
                )
                return [
                    {
                        "id": int(appid),
                        "name": d.get("name", f"App {appid}"),
                        "price": price,
                        "header_image": d.get("header_image"),
                    }
                ]
            return []

        async with session.get(
            STEAM_SEARCH_URL,
            params={"term": term, "l": "english", "cc": COUNTRY},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            r.raise_for_status()
            data = await r.json()

        results = []
        for it in data.get("items", [])[:limit]:
            aid = it.get("id")
            if aid is None:
                continue
            results.append(
                {
                    "id": int(aid),
                    "name": it.get("name", f"App {aid}"),
                    "price": it.get("price"),
                    "header_image": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg",
                }
            )
        return results


async def search_steam_game(query: str) -> dict | None:
    """Fetch a single verified Steam game by name, App ID, or Store URL."""
    matches = await search_steam_games(query, limit=1, timeout=15.0)
    return matches[0] if matches else None


async def fetch_watchlist_prices(appids: list[str]) -> dict[str, dict]:
    """Fetch current price_overview for a list of Steam App IDs in one batch."""
    if not appids:
        return {}
    results: dict[str, dict] = {}
    async with make_http_session() as session:
        for i in range(0, len(appids), 25):
            chunk = appids[i : i + 25]
            async with session.get(
                STEAM_APPDETAILS_URL,
                params={"appids": ",".join(chunk), "cc": COUNTRY, "filters": "price_overview"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                r.raise_for_status()
                data = await r.json()
            for aid, payload in data.items():
                if payload.get("success") and isinstance(payload.get("data"), dict):
                    po = payload["data"].get("price_overview")
                    if isinstance(po, dict):
                        results[str(aid)] = po
    return results


# ---------- embeds & UI ----------
def deal_embed(item: dict, sale: dict | None = None, now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    cur = item.get("currency") or COUNTRY
    orig = item.get("original_price")
    final = item.get("final_price")
    pct = int(item.get("discount_percent") or 0)
    free_keep = is_free_to_keep(item)

    fmt_orig = item.get("formatted_original_price")
    fmt_final = item.get("formatted_final_price")
    if free_keep:
        orig_str = fmt_orig or (money(int(orig), cur) if isinstance(orig, (int, float)) and orig > 0 else None)
        desc = f"~~{orig_str}~~ → **FREE TO KEEP!** (-100%)" if orig_str else "**FREE TO KEEP!** (-100%)"
    elif pct > 0 and fmt_orig and fmt_final:
        desc = f"~~{fmt_orig}~~ → **{fmt_final}**  (-{pct}%)"
    elif pct > 0 and isinstance(orig, (int, float)) and isinstance(final, (int, float)):
        desc = f"~~{money(int(orig), cur)}~~ → **{money(int(final), cur)}**  (-{pct}%)"
    elif fmt_final:
        desc = f"**{fmt_final}**" + (f"  (-{pct}%)" if pct > 0 else "")
    elif isinstance(final, (int, float)):
        desc = f"**{money(int(final), cur)}**" + (f"  (-{pct}%)" if pct > 0 else "")
    elif item.get("is_free_game"):
        desc = "**Free to Play**"
    elif pct > 0:
        desc = f"**-{pct}% off**"
    else:
        desc = "Price unavailable on Steam"

    if item.get("is_all_time_low"):
        desc += "\n🏆 **All-Time Low!**"
    elif item.get("itad_low_cents") is not None and item.get("itad_low_cut"):
        low_str = money(int(item["itad_low_cents"]), item.get("itad_low_currency") or cur)
        desc += f"\n📉 Historical Low: **{low_str}** (-{item['itad_low_cut']}%)"

    rev_count = item.get("review_count")
    rev_pct = item.get("review_percent")
    rev_label = item.get("review_label")
    if rev_count and rev_label:
        pct_part = f"{rev_pct}% of " if rev_pct is not None else ""
        desc += f"\n⭐ **{rev_label}** ({pct_part}{int(rev_count):,} reviews)"

    exp_ts = item.get("discount_expiration")
    if isinstance(exp_ts, (int, float)) and exp_ts > 0:
        exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
        remaining = format_duration(exp_dt - now)
        desc += f"\n⏳ Duration: **{remaining} left** (ends <t:{int(exp_ts)}:F>, <t:{int(exp_ts)}:R>)"
    elif sale is not None and pct > 0:
        total_dur = format_duration(sale["end"] - sale["start"])
        remaining = format_duration(sale["end"] - now)
        end_ts = int(sale["end"].timestamp())
        desc += (
            f"\n⏳ Sale duration: **{total_dur}** · **{remaining} left** "
            f"(ends <t:{end_ts}:F>, <t:{end_ts}:R>)"
        )

    item_url = steam_item_url(item)
    db_url = steamdb_item_url(item)
    desc += f"\n🔗 [View on Steam]({item_url}) · 📊 [Price History (SteamDB)]({db_url})"

    title = item.get("name", "Steam Deal")
    tag = item.get("_tag") or ("🎁 FREE TO KEEP" if free_keep else None)
    if tag:
        title = f"{tag} — {title}"

    color = 0x3ECF8E if free_keep else (0xF5B700 if item.get("is_all_time_low") else 0x1B2838)
    embed = discord.Embed(
        title=title[:256],
        url=item_url,
        description=desc,
        color=color,
    )
    if item.get("header_image"):
        embed.set_image(url=item["header_image"])
    embed.set_footer(text="Steam Sale Alert")
    return embed


def sale_embed(sale: dict, ending: bool = False, now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    end_ts = int(sale["end"].timestamp())
    total_dur = format_duration(sale["end"] - sale["start"])
    remaining = format_duration(sale["end"] - now)
    if ending:
        title = f"⏰ {sale['name']} ends in 24 hours!"
        desc = (
            f"Last chance to grab your wishlist: **{remaining} left** — "
            f"ends <t:{end_ts}:F> (<t:{end_ts}:R>)."
        )
    else:
        title = f"🎉 {sale['name']} is LIVE!"
        desc = (
            f"Duration: **{total_dur}** ({remaining} left) — runs until <t:{end_ts}:F> (<t:{end_ts}:R>).\n"
            f"Top deals below ⬇️"
        )
    return discord.Embed(
        title=title, description=desc, url="https://store.steampowered.com/specials", color=0x66C0F4
    )


class DealsPaginatorView(discord.ui.View):
    """Interactive Prev/Next button paginator for /deals (5 deals per page)."""

    def __init__(self, deals: list[dict], sale: dict | None, now: datetime, per_page: int = 5):
        super().__init__(timeout=300)
        self.deals = deals
        self.sale = sale
        self.now = now
        self.per_page = per_page
        self.page = 0
        self.total_pages = max(1, (len(deals) + per_page - 1) // per_page)
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.total_pages - 1
        self.page_btn.label = f"Page {self.page + 1}/{self.total_pages} ({len(self.deals)} deals)"

    def current_embeds(self) -> list[discord.Embed]:
        start = self.page * self.per_page
        chunk = self.deals[start : start + self.per_page]
        return [deal_embed(d, sale=self.sale, now=self.now) for d in chunk]

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        self._sync_buttons()
        await interaction.response.edit_message(embeds=self.current_embeds(), view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self.total_pages - 1:
            self.page += 1
        self._sync_buttons()
        await interaction.response.edit_message(embeds=self.current_embeds(), view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class WatchlistPaginatorView(discord.ui.View):
    """Paginated embed view for /watchlist so long watchlists never hit Discord's 2,000-char limit."""

    def __init__(self, entries: list[dict], per_page: int = 10):
        super().__init__(timeout=300)
        self.entries = entries
        self.per_page = per_page
        self.page = 0
        self.total_pages = max(1, (len(entries) + per_page - 1) // per_page)
        self.message: discord.Message | None = None
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.total_pages - 1
        self.page_btn.label = f"Page {self.page + 1}/{self.total_pages} ({len(self.entries)} games)"

    def current_embed(self) -> discord.Embed:
        start = self.page * self.per_page
        chunk = self.entries[start : start + self.per_page]
        lines: list[str] = []
        for item in chunk:
            aid = item["appid"]
            url = f"https://store.steampowered.com/app/{aid}"
            tags: list[str] = []
            if item.get("min_discount"):
                tags.append(f"≥{item['min_discount']}% off")
            if item.get("max_price"):
                tags.append(f"≤{COUNTRY} {item['max_price']:,.2f}")
            tags.append("DM" if item.get("dm") else "Channel ping")
            meta = f" · _{', '.join(tags)}_" if tags else ""
            lines.append(f"• **[{item['name']}]({url})** (`{aid}`){meta}")
        embed = discord.Embed(
            title=f"⭐ Your Watched Steam Games ({len(self.entries)})",
            description="\n".join(lines) or "No games watched.",
            color=0x66C0F4,
        )
        embed.set_footer(text="Use /watch to add or update alerts • /unwatch to remove")
        return embed

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    @discord.ui.button(label="Page 1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def page_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self.total_pages - 1:
            self.page += 1
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.current_embed(), view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


# ---------- messaging & cleanup ----------
async def safe_send(
    channel,
    *,
    content: str | None = None,
    embeds: list[discord.Embed] | None = None,
    expires_at: int | None = None,
) -> discord.Message | None:
    try:
        msg = await channel.send(content=content, embeds=embeds or [])
        record_sent_message(msg.id, channel_id=getattr(channel, "id", None), expires_at=expires_at)
        return msg
    except discord.Forbidden:
        log.error(
            "Missing permission in channel %s. Ensure the bot has View Channel, Send Messages, and Embed Links.",
            getattr(channel, "id", CHANNEL_ID),
        )
    except discord.HTTPException:
        log.exception("Failed to send message")
    return None


_EMBED_END_TS_RE = re.compile(r"ends\s+<t:(\d+):F>")


def _is_sale_alert_embed(embed: discord.Embed) -> bool:
    footer_text = (embed.footer.text or "").strip() if embed.footer else ""
    if footer_text == "Steam Sale Alert":
        return True
    if embed.url == "https://store.steampowered.com/specials":
        return True
    return False


def _embed_expiration_ts(embed: discord.Embed, created_at: datetime) -> int:
    desc = embed.description or ""
    m = _EMBED_END_TS_RE.search(desc)
    if m:
        return int(m.group(1))
    return int(created_at.timestamp()) + int(EXPIRE_FALLBACK_HOURS * 3600)


async def _delete_message_objects_detailed(channel, messages: list) -> tuple[set[int], set[int]]:
    """Delete messages using bulk delete (<14d) with concurrent fallback. Returns (deleted_ids, failed_ids)."""
    if not messages:
        return set(), set()

    cutoff = datetime.now(timezone.utc) - timedelta(days=14) + timedelta(minutes=5)
    bulk_msgs = [m for m in messages if m.created_at > cutoff]
    old_msgs = [m for m in messages if m.created_at <= cutoff]

    deleted_ids: set[int] = set()
    failed_ids: set[int] = set()
    remaining: list = list(old_msgs)

    if len(bulk_msgs) >= 2 and hasattr(channel, "delete_messages"):
        for i in range(0, len(bulk_msgs), 100):
            chunk = bulk_msgs[i : i + 100]
            try:
                await channel.delete_messages(chunk)
                deleted_ids.update(m.id for m in chunk)
            except discord.HTTPException:
                remaining.extend(chunk)
    else:
        remaining.extend(bulk_msgs)

    if remaining:
        async def _del_one(m) -> tuple[int, bool]:
            try:
                await m.delete()
                return m.id, True
            except discord.NotFound:
                return m.id, True
            except discord.HTTPException:
                return m.id, False

        results = await asyncio.gather(*(_del_one(m) for m in remaining))
        for mid, ok in results:
            if ok:
                deleted_ids.add(mid)
            else:
                failed_ids.add(mid)

    return deleted_ids, failed_ids


async def _delete_message_objects(channel, messages: list) -> tuple[int, int]:
    """Delete messages using bulk delete (<14d) with concurrent individual fallback."""
    deleted_ids, failed_ids = await _delete_message_objects_detailed(channel, messages)
    return len(deleted_ids), len(failed_ids)


async def _resolve_channel(cid: int):
    try:
        return bot.get_channel(cid) or await bot.fetch_channel(cid)
    except discord.HTTPException:
        log.warning("Cannot access channel %s", cid)
        return None


async def cleanup_expired_messages(now: datetime) -> int:
    """
    Auto-remove or trim expired sale posts across all target channels:
    1) Scans recent bot sale messages in Discord so even untracked / older posts expire reliably.
       - If all embeds in a batch have expired (or aged past EXPIRE_FALLBACK_HOURS), deletes the message.
       - If only some embeds in a batch expired, edits the message to remove the expired ones immediately.
    2) Deletes any older tracked messages in sent_messages.json whose expires_at <= now.
    3) Keeps failed deletions in sent_messages.json so they retry automatically on the next cycle.
    """
    now_ts = int(now.timestamp())
    records = load_sent_records()
    records_by_id: dict[int, dict] = {r["id"]: dict(r) for r in records}

    channel_ids: set[int] = set(CHANNEL_IDS)
    for rec in records:
        cid = rec.get("channel_id")
        if cid:
            channel_ids.add(int(cid))

    if not channel_ids:
        return 0

    total_deleted = 0
    total_trimmed = 0
    total_failed = 0
    handled_ids: set[int] = set()

    for cid in sorted(channel_ids):
        channel = await _resolve_channel(cid)
        if channel is None:
            continue

        to_delete: dict[int, discord.Message | discord.PartialMessage] = {}

        # 1) Inspect recent bot sale messages in the channel directly
        if bot.user is not None:
            try:
                async for msg in channel.history(limit=100):
                    if msg.author.id != bot.user.id:
                        continue
                    # Skip slash-command replies (e.g., /deals, /help)
                    if getattr(msg, "interaction_metadata", None) is not None or getattr(msg, "interaction", None) is not None:
                        continue
                    if not msg.embeds or not any(_is_sale_alert_embed(e) for e in msg.embeds):
                        continue

                    active_embeds: list[discord.Embed] = []
                    active_exps: list[int] = []
                    expired_count = 0
                    for emb in msg.embeds:
                        if not _is_sale_alert_embed(emb):
                            active_embeds.append(emb)
                            continue
                        exp_ts = _embed_expiration_ts(emb, msg.created_at)
                        if exp_ts <= now_ts:
                            expired_count += 1
                        else:
                            active_embeds.append(emb)
                            active_exps.append(exp_ts)

                    if expired_count == 0:
                        continue

                    handled_ids.add(msg.id)
                    if not active_embeds:
                        to_delete[msg.id] = msg
                    else:
                        # Trim expired deals out of a multi-embed batch while keeping active deals live
                        try:
                            await msg.edit(embeds=active_embeds)
                            total_trimmed += 1
                            next_exp = min(active_exps) if active_exps else (int(msg.created_at.timestamp()) + int(EXPIRE_FALLBACK_HOURS * 3600))
                            records_by_id[msg.id] = {"id": msg.id, "channel_id": cid, "expires_at": next_exp}
                        except discord.NotFound:
                            records_by_id.pop(msg.id, None)
                        except discord.HTTPException:
                            total_failed += 1
            except discord.HTTPException:
                log.warning("Could not read history for channel %s during expiry check; using tracked IDs only.", cid)

        # 2) Also delete any older tracked messages in sent_messages.json whose expires_at has passed
        for mid, rec in list(records_by_id.items()):
            if mid in handled_ids:
                continue
            rec_cid = rec.get("channel_id") or CHANNEL_ID
            if rec_cid != cid:
                continue
            exp_val = rec.get("expires_at")
            if isinstance(exp_val, int) and exp_val <= now_ts:
                to_delete[mid] = channel.get_partial_message(mid)

        if to_delete:
            del_ids, fail_ids = await _delete_message_objects_detailed(channel, list(to_delete.values()))
            total_deleted += len(del_ids)
            total_failed += len(fail_ids)
            for mid in del_ids:
                records_by_id.pop(mid, None)

    save_sent_records(list(records_by_id.values()))

    if total_deleted or total_trimmed or total_failed:
        log.info(
            "Auto-cleaned expired sales: %d message(s) deleted, %d batch(es) trimmed (failed: %d).",
            total_deleted,
            total_trimmed,
            total_failed,
        )
    return total_deleted + total_trimmed


def _role_mention(role_id: str | None) -> str:
    rid = _clean_role_id(role_id)
    return f"<@&{rid}>" if rid else ""


def _prune_seen_for_channels(seen: set[str], target_channel_ids: set[int]) -> set[str]:
    """Remove only seen keys belonging to target_channel_ids (preserving other channels' cache)."""
    prefixes = tuple(f"ch:{cid}:" for cid in target_channel_ids)
    kept = {k for k in seen if not k.startswith(prefixes)}
    # If all configured channels were reverted, also drop legacy unscoped deal/sale keys
    if not (set(CHANNEL_IDS) - target_channel_ids):
        kept = {k for k in kept if k.startswith(("ch:", "dm:"))}
    return kept


async def revert_all_messages(reset_seen: bool = True, channel_ids: list[int] | set[int] | None = None) -> tuple[int, int]:
    """
    Delete all bot messages in target channels (bulk delete + concurrent fallback).
    When channel_ids is provided, scopes deletion and cache reset strictly to those channels.
    """
    records = load_sent_records()
    scoped = channel_ids is not None
    if scoped:
        target_cids: set[int] = {int(c) for c in channel_ids if int(c) > 0}
    else:
        target_cids = set(CHANNEL_IDS)
        for rec in records:
            if rec.get("channel_id"):
                target_cids.add(int(rec["channel_id"]))

    if not target_cids:
        if not scoped:
            if reset_seen:
                save_seen(set())
            save_sent_records([])
        return 0, 0

    total_deleted = 0
    total_failed = 0
    for cid in sorted(target_cids):
        channel = await _resolve_channel(cid)
        if channel is None:
            continue
        targets: dict[int, discord.Message | discord.PartialMessage] = {}
        for rec in records:
            if (rec.get("channel_id") or CHANNEL_ID) == cid:
                mid = rec["id"]
                targets[mid] = channel.get_partial_message(mid)

        if bot.user is not None:
            try:
                async for msg in channel.history(limit=100):
                    if msg.author.id == bot.user.id:
                        targets[msg.id] = msg
            except discord.HTTPException:
                log.warning("Could not read history for channel %s; reverting tracked IDs only.", cid)

        if targets:
            d, f = await _delete_message_objects(channel, list(targets.values()))
            total_deleted += d
            total_failed += f

    if scoped:
        remaining_records = [r for r in records if (r.get("channel_id") or CHANNEL_ID) not in target_cids]
        save_sent_records(remaining_records)
        if reset_seen:
            seen = load_seen()
            if seen is not None:
                save_seen(_prune_seen_for_channels(seen, target_cids))
    else:
        save_sent_records([])
        if reset_seen:
            save_seen(set())

    log.info(
        "Revert complete across %d channel(s): %d deleted, %d failed (scoped=%s, seen_deals reset=%s).",
        len(target_cids),
        total_deleted,
        total_failed,
        scoped,
        reset_seen,
    )
    return total_deleted, total_failed


async def update_bot_presence(catalog_total: int | None = None, sale: dict | None = None) -> None:
    """Update Discord bot status activity with live seasonal sale or catalog deal count."""
    if bot.is_closed() or not bot.is_ready():
        return
    now = datetime.now(timezone.utc)
    active = sale if sale is not None else active_sale(now)
    cat = catalog_total if catalog_total is not None else int(LAST_FETCH.get("catalog_total") or 0)
    if active:
        rem = format_duration(active["end"] - now)
        text = f"{active['name']} · {rem} left"
    elif cat > 0:
        text = f"{cat:,} Steam deals ({MIN_DISCOUNT}%+ off)"
    else:
        text = f"Steam deals ({MIN_DISCOUNT}%+ off) · /deals"
    try:
        await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=text[:128]))
    except Exception:
        log.debug("Could not update bot presence.", exc_info=True)


# ---------- bot ----------
class SteamBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self._commands_synced = False

    async def login(self, token: str) -> None:
        # Enable Happy Eyeballs + bounded login timeout so dead/stalled Cloudflare IPs never hang login for 5 minutes
        last_exc: Exception | None = None
        for attempt in range(1, 4):
            if (
                self.http.connector is discord.utils.MISSING
                or self.http.connector is None
                or self.http.connector.closed
            ):
                self.http.connector = aiohttp.TCPConnector(limit=0, happy_eyeballs_delay=0.25)
            try:
                await asyncio.wait_for(super().login(token), timeout=8.0)
                return
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                last_exc = exc
                log.warning("Discord login attempt %d/3 stalled or failed (%s); retrying...", attempt, exc or "timeout")
                try:
                    await self.http.close()
                except Exception:
                    pass
                self.http.connector = discord.utils.MISSING
                if attempt < 3:
                    await asyncio.sleep(0.5)
        if last_exc is not None:
            raise last_exc

    async def setup_hook(self):
        if not check_sales.is_running():
            check_sales.start()

    async def on_ready(self):
        if self.is_closed() or self is not bot:
            return
        log.info("Logged in as %s", self.user)
        if not self._commands_synced:
            try:
                _ensure_canonical_commands(self.tree)
                if self.guilds:
                    for guild in list(self.guilds):
                        if self.is_closed() or self is not bot:
                            return
                        self.tree.copy_global_to(guild=guild)
                        synced = await self.tree.sync(guild=guild)
                        log.info("Synced %d slash command(s) instantly to '%s'.", len(synced), guild.name)
                    if self.is_closed() or self is not bot:
                        return
                    # Clear global commands on Discord to avoid duplicates, then restore them in memory
                    self.tree.clear_commands(guild=None)
                    await self.tree.sync()
                    _ensure_canonical_commands(self.tree)
                else:
                    synced = await self.tree.sync()
                    log.info("Synced %d global slash command(s).", len(synced))
                self._commands_synced = True
            except Exception:
                if not self.is_closed() and self is bot:
                    log.exception("Failed to sync slash commands")
        await update_bot_presence()

    async def on_guild_join(self, guild: discord.Guild):
        if self.is_closed() or self is not bot:
            return
        log.info("Joined new Discord server '%s' (%s). Syncing slash commands...", guild.name, guild.id)
        try:
            _ensure_canonical_commands(self.tree)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash command(s) to newly joined server '%s'.", len(synced), guild.name)
        except Exception:
            if not self.is_closed() and self is bot:
                log.exception("Failed to sync slash commands to '%s'", guild.name)


bot = SteamBot()


async def check_watchlist(channels: list, seen: set[str], deals_by_id: dict[int, dict], sale: dict | None, now: datetime) -> None:
    """
    Check user-watched Steam games and notify matching watchers:
    - Respects per-watcher min_discount and max_price thresholds.
    - Supports direct DM alerts (dm=True) without pinging in public channels.
    - Scopes channel pings strictly to the watcher's own Discord guild so watchers never leak across servers.
    """
    watchlist = load_watchlist()
    active_entries = {aid: info for aid, info in watchlist.items() if info.get("watchers")}
    if not active_entries:
        return

    try:
        prices = await fetch_watchlist_prices(list(active_entries.keys()))
    except Exception:
        log.warning("Could not fetch watchlist prices right now.")
        return

    today_day = int(now.timestamp()) // 86400
    unique_guild_ids = {getattr(getattr(ch, "guild", None), "id", None) for ch in channels}

    for aid_str, info in active_entries.items():
        po = prices.get(aid_str)
        if not po:
            continue
        pct = int(po.get("discount_percent") or 0)
        if pct <= 0:
            continue
        final_cents = po.get("final")

        aid = int(aid_str)
        matched = deals_by_id.get(aid)
        exp_ts = matched.get("discount_expiration") if matched else None
        exp_day = (int(exp_ts) // 86400) if isinstance(exp_ts, (int, float)) and exp_ts > 0 else today_day

        item = {
            "id": aid,
            "type": 0,
            "name": info.get("name", f"App {aid}"),
            "_tag": "🎁 FREE TO KEEP" if pct >= 100 else "⭐ Wishlist Alert",
            "discounted": True,
            "discount_percent": pct,
            "currency": po.get("currency", COUNTRY),
            "original_price": po.get("initial"),
            "final_price": final_cents,
            "formatted_original_price": po.get("initial_formatted"),
            "formatted_final_price": po.get("final_formatted"),
            "discount_expiration": exp_ts,
            "header_image": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg",
        }
        if matched:
            for meta_k in ("review_count", "review_percent", "review_label", "is_all_time_low", "itad_low_cents", "itad_low_currency", "itad_low_cut"):
                if matched.get(meta_k) is not None:
                    item[meta_k] = matched[meta_k]

        fallback_exp = int(now.timestamp()) + int(EXPIRE_FALLBACK_HOURS * 3600)
        msg_exp = (
            int(exp_ts)
            if isinstance(exp_ts, (int, float)) and exp_ts > 0
            else (int(sale["end"].timestamp()) if sale else fallback_exp)
        )
        embed = deal_embed(item, sale=sale, now=now)

        matching_watchers = [
            w for w in info["watchers"] if watcher_matches_price(w, pct, final_cents)
        ]
        if not matching_watchers:
            continue

        # 1) DM alerts for watchers who opted into DMs
        for w in matching_watchers:
            if not w.get("dm"):
                continue
            uid = w["user_id"]
            dm_key = f"dm:{uid}:watch:{aid}:{exp_day}"
            if dm_key in seen:
                continue
            try:
                user = bot.get_user(uid) or await bot.fetch_user(uid)
                await user.send(content=f"🔔 **Wishlist Alert:** **{item['name']}** is on sale (-{pct}%)!", embed=embed)
                seen.add(dm_key)
                save_seen(seen)
                log.info("Sent wishlist DM to user %s for %s (-%d%%).", uid, item["name"], pct)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not DM user %s for watchlist alert on %s (DMs may be closed).", uid, item["name"])

        # 2) Per-guild channel pings (strictly scoped so watchers in Server A are never pinged in Server B)
        for ch in channels:
            ch_guild = getattr(ch, "guild", None)
            ch_gid = getattr(ch_guild, "id", None)
            guild_user_ids: list[int] = []
            for w in matching_watchers:
                if w.get("dm"):
                    continue
                uid = w["user_id"]
                wgid = w.get("guild_id")
                if wgid is not None:
                    if wgid == ch_gid and uid not in guild_user_ids:
                        guild_user_ids.append(uid)
                else:
                    # Legacy entry without guild_id: only ping if single-guild or member is in this guild
                    in_guild = bool(ch_guild and ch_guild.get_member(uid))
                    if (len(unique_guild_ids) <= 1 or in_guild) and uid not in guild_user_ids:
                        guild_user_ids.append(uid)

            if not guild_user_ids:
                continue

            watch_key = f"ch:{ch.id}:watch:{aid}:{exp_day}"
            legacy_key = f"watch:{aid}:{exp_day}"
            if watch_key in seen or legacy_key in seen:
                continue

            mentions = " ".join(f"<@{uid}>" for uid in guild_user_ids)
            if await safe_send(ch, content=f"🔔 Wishlist game on sale! {mentions}", embeds=[embed], expires_at=msg_exp):
                seen.add(watch_key)
                save_seen(seen)
                log.info(
                    "Pinged %d watcher(s) for %s (-%d%%) in %s / #%s.",
                    len(guild_user_ids),
                    item["name"],
                    pct,
                    getattr(ch_guild, "name", "Server"),
                    getattr(ch, "name", ch.id),
                )


async def _run_check_sales_cycle() -> None:
    async with _check_lock:
        if not CHANNEL_IDS:
            log.info("No target Discord channel selected yet. Pick one or more in the Web Dashboard.")
            return

        now = datetime.now(timezone.utc)
        sale = active_sale(now)

        seen = load_seen()
        if seen is None:
            return

        # Auto-prune expired seen_deals.json entries
        pruned = prune_seen(seen, now)
        if pruned:
            save_seen(seen)
            log.info("Auto-pruned %d expired entry/entries from seen_deals.json.", pruned)

        # Auto-remove expired deal messages across all channels
        await cleanup_expired_messages(now)

        # Resolve all selected channels & their effective per-channel configurations
        channels = []
        channel_cfgs: dict[int, dict] = {}
        for cid in list(CHANNEL_IDS):
            ch = await _resolve_channel(cid)
            if ch is not None:
                channels.append(ch)
                channel_cfgs[ch.id] = get_effective_channel_config(ch.id)
        if not channels:
            log.warning("Could not access any of the configured channels: %s", CHANNEL_IDS)
            return

        # Fetch Steam once per unique store region (using lowest min_discount needed for that region)
        region_min_disc: dict[str, int] = {}
        for cfg in channel_cfgs.values():
            reg = cfg["country"]
            region_min_disc[reg] = min(region_min_disc.get(reg, cfg["min_discount"]), cfg["min_discount"])

        deals_by_region: dict[str, list[dict]] = {}
        for reg, min_d in region_min_disc.items():
            try:
                deals_by_region[reg] = await fetch_deals(
                    limit=max(MAX_PER_CHECK, 50),
                    country=reg,
                    min_discount=min_d,
                    min_reviews=0,
                    min_review_percent=0,
                    max_price=0.0,
                    exclude_nsfw=False,
                    include_free=True,
                    update_last_fetch=(reg == COUNTRY or len(region_min_disc) == 1),
                )
            except Exception:
                log.exception("Could not fetch Steam deals for region %s", reg)
                deals_by_region[reg] = []

        sid = sale["id"] if sale else None
        total_new_across_channels = 0
        fallback_exp = int(now.timestamp()) + int(EXPIRE_FALLBACK_HOURS * 3600)

        for channel in channels:
            cid = channel.id
            cfg = channel_cfgs[cid]
            region_deals = deals_by_region.get(cfg["country"], [])
            filtered_deals = filter_deals(
                region_deals,
                min_discount=cfg["min_discount"],
                min_reviews=cfg["min_reviews"],
                min_review_percent=cfg["min_review_percent"],
                max_price=cfg["max_price"],
                exclude_nsfw=cfg["exclude_nsfw"],
            )

            ann_key = f"ch:{cid}:{sid}:announced" if sid else None
            end_key = f"ch:{cid}:{sid}:ending" if sid else None
            need_announce = bool(sid) and (ann_key not in seen) and (f"{sid}:announced" not in seen)
            need_ending = (
                bool(sale)
                and (sale["end"] - now <= timedelta(hours=24))
                and (end_key not in seen)
                and (f"{sid}:ending" not in seen)
            )

            new_deals = [
                d for d in filtered_deals
                if f"ch:{cid}:{deal_seen_key(d)}" not in seen and deal_seen_key(d) not in seen
            ]
            free_deals = [d for d in new_deals if is_free_to_keep(d)]
            paid_deals = [d for d in new_deals if not is_free_to_keep(d)]
            total_new_across_channels = max(total_new_across_channels, len(new_deals))

            if not (need_announce or new_deals or need_ending):
                continue

            # 1) Seasonal sale launch banner (with optional sale_role_id mention)
            if need_announce:
                sale_ping = _role_mention(cfg.get("sale_role_id"))
                if await safe_send(
                    channel,
                    content=sale_ping or None,
                    embeds=[sale_embed(sale, now=now)],
                    expires_at=int(sale["end"].timestamp()),
                ):
                    seen.add(ann_key)
                    save_seen(seen)
                    log.info("Announced %s in #%s.", sale["name"], getattr(channel, "name", cid))

            # 2) Priority 100%-off Free-to-Keep alerts (never truncated by MAX_PER_CHECK, optional free_role_id ping)
            if free_deals:
                free_ping = _role_mention(cfg.get("free_role_id"))
                free_header = f"🎁 **FREE TO KEEP on Steam!** {free_ping}".strip()
                for i in range(0, len(free_deals), 10):
                    fchunk = free_deals[i : i + 10]
                    fembeds = [deal_embed(item, sale=sale, now=now) for item in fchunk]
                    fexps = [
                        int(item["discount_expiration"])
                        if isinstance(item.get("discount_expiration"), (int, float)) and item["discount_expiration"] > 0
                        else (int(sale["end"].timestamp()) if sale else fallback_exp)
                        for item in fchunk
                    ]
                    if await safe_send(
                        channel,
                        content=free_header if i == 0 else None,
                        embeds=fembeds,
                        expires_at=min(fexps) if fexps else fallback_exp,
                    ):
                        for item in fchunk:
                            seen.add(f"ch:{cid}:{deal_seen_key(item)}")
                        save_seen(seen)
                        log.info(
                            "Posted %d FREE-TO-KEEP Steam game(s) to %s / #%s.",
                            len(fchunk),
                            getattr(getattr(channel, "guild", None), "name", "Server"),
                            getattr(channel, "name", cid),
                        )
                        if i + 10 < len(free_deals):
                            await asyncio.sleep(0.5)
                    else:
                        break

            # 3) Regular discounted deal batches (up to MAX_PER_CHECK, optional deal_role_id ping on first batch)
            batch = paid_deals[: max(0, MAX_PER_CHECK)]
            embed_queue: list[tuple[discord.Embed, str, int]] = []
            for item in batch:
                exp_ts = item.get("discount_expiration")
                item_exp = (
                    int(exp_ts)
                    if isinstance(exp_ts, (int, float)) and exp_ts > 0
                    else (int(sale["end"].timestamp()) if sale else fallback_exp)
                )
                embed_queue.append((deal_embed(item, sale=sale, now=now), f"ch:{cid}:{deal_seen_key(item)}", item_exp))

            deal_ping = _role_mention(cfg.get("deal_role_id"))
            posted_deals = 0
            for i in range(0, len(embed_queue), 10):
                chunk = embed_queue[i : i + 10]
                embeds = [e for e, _, _ in chunk]
                exps = [exp for _, _, exp in chunk]
                chunk_exp = min(exps) if exps else fallback_exp
                if await safe_send(
                    channel,
                    content=(deal_ping if i == 0 and deal_ping else None),
                    embeds=embeds,
                    expires_at=chunk_exp,
                ):
                    for _, seen_key, _ in chunk:
                        seen.add(seen_key)
                        posted_deals += 1
                    save_seen(seen)
                    if i + 10 < len(embed_queue):
                        await asyncio.sleep(0.5)
                else:
                    break

            if posted_deals:
                log.info(
                    "Posted %d new Steam deal(s) to %s / #%s.",
                    posted_deals,
                    getattr(getattr(channel, "guild", None), "name", "Server"),
                    getattr(channel, "name", cid),
                )

            # 4) 24-hour seasonal sale ending reminder
            if need_ending:
                sale_ping = _role_mention(cfg.get("sale_role_id"))
                if await safe_send(
                    channel,
                    content=sale_ping or None,
                    embeds=[sale_embed(sale, ending=True, now=now)],
                    expires_at=int(sale["end"].timestamp()),
                ):
                    seen.add(end_key)
                    save_seen(seen)
                    log.info("Posted 24-hour ending reminder for %s to #%s.", sale["name"], getattr(channel, "name", cid))

        LAST_FETCH["new"] = total_new_across_channels
        primary_deals = deals_by_region.get(COUNTRY) or next(iter(deals_by_region.values()), [])
        log.info(
            "Check complete across %d channel(s): %d deals found, %d new (active seasonal sale: %s)",
            len(channels),
            len(primary_deals),
            total_new_across_channels,
            sale["name"] if sale else "none",
        )

        watchlist = load_watchlist()
        if any(info.get("watchers") for info in watchlist.values()):
            deals_by_id = {int(d["id"]): d for d in primary_deals if d.get("type", 0) == 0}
            await check_watchlist(channels, seen, deals_by_id, sale, now)

        await update_bot_presence(sale=sale)


@tasks.loop(minutes=CHECK_MINUTES)
async def check_sales():
    try:
        await _run_check_sales_cycle()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Unexpected error during scheduled check_sales cycle; will retry next interval.")


@check_sales.before_loop
async def before_check():
    # Wait safely until the current bot client is initialized and ready (avoids RuntimeError on reconnect)
    while not bot.is_ready():
        if bot.is_closed():
            await asyncio.sleep(0.5)
            continue
        try:
            await bot.wait_until_ready()
        except RuntimeError:
            await asyncio.sleep(0.5)


# ---------- slash commands ----------
async def _steam_game_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    term = current.strip()
    if len(term) < 2:
        return []
    try:
        matches = await search_steam_games(term, limit=15, timeout=2.5)
    except Exception:
        return []

    choices: list[app_commands.Choice[str]] = []
    for item in matches:
        label = item["name"]
        price = item.get("price")
        if isinstance(price, dict) and isinstance(price.get("final"), int):
            cur = price.get("currency") or COUNTRY
            initial = price.get("initial") or price["final"]
            final = price["final"]
            if initial > final and initial > 0:
                pct = round((1 - final / initial) * 100)
                label = f"{label} ({money(final, cur)}, -{pct}%)"
            else:
                label = f"{label} ({money(final, cur)})"
        if len(label) > 100:
            label = label[:97] + "..."
        choices.append(app_commands.Choice(name=label, value=str(item["id"])))
    return choices


@bot.tree.command(name="deals", description="Browse current top Steam deals with optional filters")
@app_commands.describe(
    min_discount="Minimum discount % (1-100, use 100 for free-to-keep games)",
    search="Filter deals by title or keyword (e.g. 'resident', 'daily')",
    max_price="Maximum final price in store currency",
)
async def deals_cmd(
    interaction: discord.Interaction,
    min_discount: app_commands.Range[int, 1, 100] | None = None,
    search: str | None = None,
    max_price: app_commands.Range[float, 0.0, 100000.0] | None = None,
):
    await interaction.response.defer()
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    cfg = get_effective_channel_config(interaction.channel_id) if interaction.channel_id else {}
    eff_country = cfg.get("country", COUNTRY)
    eff_min = min_discount if min_discount is not None else cfg.get("min_discount", MIN_DISCOUNT)
    try:
        deals = await fetch_deals(
            limit=50,
            country=eff_country,
            min_discount=eff_min,
            min_reviews=cfg.get("min_reviews", MIN_REVIEWS) if min_discount is None and not search else 0,
            min_review_percent=cfg.get("min_review_percent", MIN_REVIEW_PERCENT) if min_discount is None and not search else 0,
            max_price=max_price if max_price is not None else cfg.get("max_price", MAX_PRICE),
            exclude_nsfw=cfg.get("exclude_nsfw", EXCLUDE_NSFW),
            search=search,
            update_last_fetch=False,
        )
    except Exception:
        log.exception("Fetch failed")
        await interaction.followup.send("Couldn't reach Steam right now. Try again later.")
        return

    if not deals:
        filter_bits = [f"{eff_min}%+ off"]
        if search:
            filter_bits.append(f'matching "{search}"')
        if max_price is not None and max_price > 0:
            filter_bits.append(f"≤ {eff_country} {max_price:,.2f}")
        await interaction.followup.send(f"No Steam deals found ({', '.join(filter_bits)}) right now.")
        return

    view = DealsPaginatorView(deals, sale=sale, now=now, per_page=5)
    filter_parts: list[str] = []
    if min_discount is not None:
        filter_parts.append(f"≥{min_discount}% off")
    if search:
        filter_parts.append(f'search: "{search}"')
    if max_price is not None and max_price > 0:
        filter_parts.append(f"≤{eff_country} {max_price:,.2f}")
    header = f"🔎 Filters: {' · '.join(filter_parts)}" if filter_parts else None
    msg = await interaction.followup.send(content=header, embeds=view.current_embeds(), view=view, wait=True)
    view.message = msg


@bot.tree.command(name="price", description="Look up a Steam game's live price, discount, reviews, and SteamDB link")
@app_commands.describe(game="Start typing a Steam game name, App ID, or Store URL")
async def price_cmd(interaction: discord.Interaction, game: str):
    await interaction.response.defer()
    cfg = get_effective_channel_config(interaction.channel_id) if interaction.channel_id else {}
    eff_country = cfg.get("country", COUNTRY)
    try:
        item = await fetch_game_price_details(game, country=eff_country)
    except Exception:
        log.exception("Steam price lookup failed for %r", game)
        await interaction.followup.send("Couldn't reach Steam right now. Try again later.")
        return
    if not item:
        await interaction.followup.send(f"No Steam game found matching **{game}**.")
        return
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    embed = deal_embed(item, sale=sale, now=now)
    embed.set_footer(text=f"Steam Price Check • Region: {eff_country}")
    await interaction.followup.send(embed=embed)


price_cmd.autocomplete("game")(_steam_game_autocomplete)


@bot.tree.command(name="nextsale", description="Show the live or next Steam sale")
async def nextsale_cmd(interaction: discord.Interaction):
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    if sale:
        remaining = format_duration(sale["end"] - now)
        await interaction.response.send_message(
            f"**{sale['name']}** is live now! **{remaining} left** — ends <t:{int(sale['end'].timestamp())}:R>."
        )
        return
    upcoming = sorted((s for s in load_sales() if s["start"] > now), key=lambda s: s["start"])
    if upcoming:
        s = upcoming[0]
        duration = format_duration(s["end"] - s["start"])
        await interaction.response.send_message(
            f"Next: **{s['name']}** ({duration}) starts <t:{int(s['start'].timestamp())}:F> "
            f"(<t:{int(s['start'].timestamp())}:R>)."
        )
    else:
        await interaction.response.send_message("No upcoming sales in sales.json. Add some!")


@bot.tree.command(name="watch", description="Watch a Steam game and get notified when it hits your target sale")
@app_commands.describe(
    game="Start typing a Steam game name (autocomplete searches Steam live)",
    min_discount="Optional minimum discount % to trigger alert (e.g. 50)",
    max_price="Optional maximum price in store currency (e.g. 1000)",
    dm="Send alert via direct message instead of pinging in this server",
)
async def watch_cmd(
    interaction: discord.Interaction,
    game: str,
    min_discount: app_commands.Range[int, 1, 99] | None = None,
    max_price: app_commands.Range[float, 0.01, 100000.0] | None = None,
    dm: bool = False,
):
    await interaction.response.defer(ephemeral=True)
    try:
        found = await search_steam_game(game)
    except Exception:
        log.exception("Steam search failed for %r", game)
        await interaction.followup.send("Couldn't search Steam right now. Try again later.", ephemeral=True)
        return
    if not found:
        await interaction.followup.send(f"No Steam game found matching **{game}**.", ephemeral=True)
        return

    aid = str(found["id"])
    is_new, watcher = add_watcher(
        aid,
        found["name"],
        interaction.user.id,
        guild_id=interaction.guild_id,
        channel_id=interaction.channel_id,
        min_discount=min_discount,
        max_price=max_price,
        dm=dm,
    )

    pref_bits: list[str] = []
    if watcher.get("min_discount"):
        pref_bits.append(f"≥{watcher['min_discount']}% off")
    if watcher.get("max_price"):
        pref_bits.append(f"≤{COUNTRY} {watcher['max_price']:,.2f}")
    pref_bits.append("via **DM**" if watcher.get("dm") else "via **channel ping**")
    pref_str = f" ({', '.join(pref_bits)})"

    if is_new:
        status = f"✅ Added **{found['name']}** to your watchlist{pref_str}!"
    else:
        status = f"🔄 Updated your watchlist alert for **{found['name']}**{pref_str}."

    price_line = ""
    try:
        prices = await fetch_watchlist_prices([aid])
        po = prices.get(aid)
        if po:
            if po.get("discount_percent", 0) > 0:
                price_line = (
                    f"\n🔥 **On sale right now:** "
                    f"~~{po.get('initial_formatted', '')}~~ → **{po.get('final_formatted', '')}** (-{po['discount_percent']}%)"
                )
            elif po.get("final_formatted"):
                price_line = f"\n💰 Current price: **{po['final_formatted']}** (not on sale yet)"
    except Exception:
        pass

    url = f"https://store.steampowered.com/app/{aid}"
    db_url = f"https://steamdb.info/app/{aid}/"
    embed = discord.Embed(
        title=found["name"],
        url=url,
        description=f"{status}{price_line}\n🔗 [View on Steam]({url}) · 📊 [Price History (SteamDB)]({db_url})",
        color=0x66C0F4,
    )
    if found.get("header_image"):
        embed.set_image(url=found["header_image"])
    await interaction.followup.send(embed=embed, ephemeral=True)


watch_cmd.autocomplete("game")(_steam_game_autocomplete)


@bot.tree.command(name="unwatch", description="Remove a Steam game from your watchlist")
@app_commands.describe(game="Pick a game from your watchlist")
async def unwatch_cmd(interaction: discord.Interaction, game: str):
    removed_name = remove_watcher(game, interaction.user.id, guild_id=interaction.guild_id)
    if removed_name:
        await interaction.response.send_message(f"Removed **{removed_name}** from your watchlist.", ephemeral=True)
    else:
        await interaction.response.send_message(f"Couldn't find **{game}** in your watchlist.", ephemeral=True)


@unwatch_cmd.autocomplete("game")
async def unwatch_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    q = current.strip().lower()
    entries = get_user_watchlist(interaction.user.id, guild_id=interaction.guild_id)
    choices: list[app_commands.Choice[str]] = []
    seen_aids: set[str] = set()
    for item in entries:
        aid = item["appid"]
        if aid in seen_aids:
            continue
        name = item["name"]
        if not q or q in name.lower() or q in aid:
            choices.append(app_commands.Choice(name=name[:100], value=aid))
            seen_aids.add(aid)
        if len(choices) >= 25:
            break
    return choices


@bot.tree.command(name="watchlist", description="Show your watched Steam games")
async def watchlist_cmd(interaction: discord.Interaction):
    entries = get_user_watchlist(interaction.user.id, guild_id=interaction.guild_id)
    if not entries:
        await interaction.response.send_message("Your watchlist is empty. Use `/watch <game>` to add one!", ephemeral=True)
        return
    view = WatchlistPaginatorView(entries, per_page=10)
    if view.total_pages == 1:
        await interaction.response.send_message(embed=view.current_embed(), ephemeral=True)
    else:
        await interaction.response.send_message(embed=view.current_embed(), view=view, ephemeral=True)
        try:
            view.message = await interaction.original_response()
        except discord.HTTPException:
            pass


@bot.tree.command(name="revert", description="Delete bot sale messages in this server's alert channel(s)")
@app_commands.checks.has_permissions(manage_messages=True)
async def revert_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    target_cids: list[int] = []
    if interaction.guild is not None:
        guild_channel_ids = {ch.id for ch in interaction.guild.text_channels}
        target_cids = [cid for cid in CHANNEL_IDS if cid in guild_channel_ids]
        if not target_cids and interaction.channel_id:
            target_cids = [interaction.channel_id]
    elif interaction.channel_id:
        target_cids = [interaction.channel_id]

    deleted, failed = await revert_all_messages(reset_seen=True, channel_ids=target_cids)
    await interaction.followup.send(
        f"Reverted **{deleted}** message(s) across **{len(target_cids)}** channel(s) in this server (failed: {failed}). Seen cache for this server reset.",
        ephemeral=True,
    )


@bot.tree.command(name="help", description="View all Steam Sale Bot commands")
async def help_cmd(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎮 Steam Sale Bot — Commands",
        description=(
            "**/deals `[min_discount]` `[search]` `[max_price]`** — Browse live Steam deals with `◀ Prev` / `Next ▶` buttons\n"
            "**/price `<game>`** — Check any Steam game's live price, reviews & SteamDB history\n"
            "**/nextsale** — Show the live or next upcoming Steam seasonal sale\n"
            "**/watch `<game>` `[min_discount]` `[max_price]` `[dm]`** — Watch a game with optional target discount/price & DM alerts\n"
            "**/unwatch `<game>`** — Remove a Steam game from your watchlist\n"
            "**/watchlist** — View your watched Steam games (paginated)\n"
            "**/revert** — Delete bot sale messages in this server's alert channel(s) *(Manage Messages)*\n"
            "**/help** — Show this command list"
        ),
        color=0x66C0F4,
    )
    embed.set_footer(text=f"Region: {COUNTRY} • Min Discount: {MIN_DISCOUNT}%+ • Auto-check every {CHECK_MINUTES:g}m")
    await interaction.response.send_message(embed=embed)


# Snapshot all slash commands so reconnects and new guilds never lose commands
CANONICAL_COMMANDS = list(bot.tree.get_commands())


async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        msg = "You need the **Manage Messages** permission to use this command."
    else:
        log.exception("Slash command error in /%s", getattr(interaction.command, "name", "?"), exc_info=error)
        msg = "Something went wrong while running that command. Please try again."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


bot.tree.on_error = on_app_command_error


def _ensure_canonical_commands(tree: app_commands.CommandTree) -> None:
    existing = {c.name for c in tree.get_commands()}
    for cmd in CANONICAL_COMMANDS:
        if cmd.name not in existing:
            tree.add_command(cmd)
    tree.on_error = on_app_command_error


def reset_bot_client() -> SteamBot:
    """Create a fresh SteamBot client with all slash commands & error handlers attached (for reconnecting)."""
    global bot
    new_bot = SteamBot()
    _ensure_canonical_commands(new_bot.tree)
    bot = new_bot
    return bot


if __name__ == "__main__":
    sys.modules["bot"] = sys.modules["__main__"]
    import web_app

    web_app.run_server()
