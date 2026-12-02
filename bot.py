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
ENV_FILE = BASE / ".env"
ENV_EXAMPLE = BASE / ".env.example"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("steam-sale-bot")

if not ENV_FILE.exists():
    if ENV_EXAMPLE.exists():
        ENV_FILE.write_text(ENV_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        ENV_FILE.write_text(
            "DISCORD_TOKEN=paste-your-bot-token-here\n"
            "# Comma-separated channel IDs across one or more servers (optional — you can also use /addchannel in Discord)\n"
            "CHANNEL_IDS=\n"
            "STEAM_COUNTRY=PH\n"
            "MIN_DISCOUNT=50\n"
            "CHECK_INTERVAL_MINUTES=30\n"
            "MAX_DEALS_PER_CHECK=50\n",
            encoding="utf-8",
        )
    print(f"Created {ENV_FILE}. Please open it, paste your DISCORD_TOKEN (and optional CHANNEL_IDS), then run again.")
    if sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close...")
    sys.exit(1)

load_dotenv(ENV_FILE)

def parse_channel_ids(raw: str) -> list[int]:
    """Parse comma- or whitespace-separated numeric Discord channel IDs."""
    ids: list[int] = []
    for token in re.split(r"[\s,;]+", raw.strip()):
        if not token:
            continue
        if token.isdigit():
            cid = int(token)
            if cid not in ids:
                ids.append(cid)
        else:
            log.warning("Ignoring invalid channel ID in .env: %r", token)
    return ids


TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not TOKEN or TOKEN == "paste-your-bot-token-here":
    print(f"Please set a valid DISCORD_TOKEN in {ENV_FILE}, then run again.")
    if sys.stdin and sys.stdin.isatty():
        input("\nPress Enter to close...")
    sys.exit(1)

# Supports both CHANNEL_IDS=id1,id2,... and legacy CHANNEL_ID=id1
ENV_CHANNEL_IDS: list[int] = []
for _cid in parse_channel_ids(os.getenv("CHANNEL_ID", "")) + parse_channel_ids(os.getenv("CHANNEL_IDS", "")):
    if _cid not in ENV_CHANNEL_IDS:
        ENV_CHANNEL_IDS.append(_cid)

# Used only to migrate legacy single-channel entries in seen_deals.json / sent_messages.json / watchlist.json
LEGACY_CHANNEL_ID: int | None = ENV_CHANNEL_IDS[0] if ENV_CHANNEL_IDS else None

COUNTRY = os.getenv("STEAM_COUNTRY", "PH")              # store region (prices/currency)
MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "50"))     # only post deals >= this %
CHECK_MINUTES = float(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
MAX_PER_CHECK = int(os.getenv("MAX_DEALS_PER_CHECK", "50"))

STEAM_URL = "https://store.steampowered.com/api/featuredcategories"
STEAM_QUERY_URL = "https://api.steampowered.com/IStoreQueryService/Query/v1/"
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_ASSET_CDN = "https://shared.akamai.steamstatic.com/store_item_assets/"
STEAM_URL_TYPES = {0: "app", 1: "sub", 2: "bundle"}

CHANNELS_FILE = BASE / "channels.json"          # dynamically managed alert channels across servers
SEEN_FILE = BASE / "seen_deals.json"            # per-channel posted deal/sale keys (auto-pruned)
SENT_FILE = BASE / "sent_messages.json"         # message records (with channel_id) for auto-expiry & revert
WATCHLIST_FILE = BASE / "watchlist.json"        # per-server, per-user Steam game watchlist
SALES_FILE = BASE / "sales.json"                # your editable sale calendar

# Tracks latest Steam fetch status for the CLI UI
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
_lock = socket.socket()
try:
    _lock.bind(("127.0.0.1", 47653))
except OSError:
    sys.exit("Another copy of the bot is already running. Close it first, then start again.")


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


def deal_seen_key(item: dict) -> str:
    """Stable deduplication key per game & sale window (rounded to day to ignore timestamp jitter)."""
    kind = item.get("type", 0)
    item_id = item["id"]
    exp_ts = item.get("discount_expiration")
    if isinstance(exp_ts, (int, float)) and exp_ts > 0:
        return f"deal:{kind}:{item_id}:{int(exp_ts) // 86400}"
    return f"deal:{kind}:{item_id}"


def prune_seen(seen_by_channel: dict[str, set[str]], now: datetime) -> int:
    """Remove expired deal:* and watch:* entries whose expiration day has passed."""
    today_day = int(now.timestamp()) // 86400
    total_pruned = 0
    for seen in seen_by_channel.values():
        expired: list[str] = []
        for key in seen:
            parts = key.split(":")
            if len(parts) == 4 and parts[0] == "deal" and parts[3].isdigit():
                if int(parts[3]) < today_day:
                    expired.append(key)
            elif len(parts) == 3 and parts[0] == "watch" and parts[2].isdigit():
                if int(parts[2]) < today_day:
                    expired.append(key)
        for key in expired:
            seen.discard(key)
        total_pruned += len(expired)
    return total_pruned


# ---------- sale calendar ----------
def load_sales() -> list[dict]:
    """Reloaded on every check, so you can edit sales.json without restarting."""
    if not SALES_FILE.exists():
        log.warning("sales.json not found at %s", SALES_FILE)
        return []
    try:
        raw = json.loads(SALES_FILE.read_text(encoding="utf-8"))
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


def active_sale(now: datetime) -> dict | None:
    """Return only the latest currently active sale (by start time)."""
    active = [s for s in load_sales() if s["start"] <= now < s["end"]]
    if not active:
        return None
    return max(active, key=lambda s: s["start"])


# ---------- state ----------
def _atomic_write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _dedup_int_list(values) -> list[int]:
    out: list[int] = []
    if not isinstance(values, list):
        return out
    for v in values:
        try:
            iv = int(v)
            if iv not in out:
                out.append(iv)
        except (TypeError, ValueError):
            continue
    return out


def load_channel_config() -> dict[str, list[int]]:
    """Load dynamically managed channels from channels.json."""
    if not CHANNELS_FILE.exists():
        return {"channels": [], "removed_env": []}
    try:
        data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {"channels": _dedup_int_list(data), "removed_env": []}
        if isinstance(data, dict):
            return {
                "channels": _dedup_int_list(data.get("channels", [])),
                "removed_env": _dedup_int_list(data.get("removed_env", [])),
            }
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        log.warning("Could not read %s; using .env channel configuration only.", CHANNELS_FILE)
    return {"channels": [], "removed_env": []}


def save_channel_config(cfg: dict[str, list[int]]) -> None:
    payload = {
        "channels": _dedup_int_list(cfg.get("channels", [])),
        "removed_env": _dedup_int_list(cfg.get("removed_env", [])),
    }
    _atomic_write_json(CHANNELS_FILE, payload)


def get_active_channel_ids() -> list[int]:
    """Return all active alert channel IDs across servers (.env + channels.json)."""
    cfg = load_channel_config()
    removed = set(cfg["removed_env"])
    active: list[int] = []
    for cid in ENV_CHANNEL_IDS:
        if cid not in removed and cid not in active:
            active.append(cid)
    for cid in cfg["channels"]:
        if cid not in active:
            active.append(cid)
    return active


def add_channel_id(channel_id: int) -> bool:
    """Add a channel ID to active alert channels. Returns True if newly added."""
    already_active = channel_id in get_active_channel_ids()
    cfg = load_channel_config()
    if channel_id in cfg["removed_env"]:
        cfg["removed_env"].remove(channel_id)
    if channel_id not in cfg["channels"]:
        cfg["channels"].append(channel_id)
    save_channel_config(cfg)
    return not already_active


def remove_channel_id(channel_id: int) -> bool:
    """Remove a channel ID from active alert channels. Returns True if it was active."""
    was_active = channel_id in get_active_channel_ids()
    cfg = load_channel_config()
    if channel_id in cfg["channels"]:
        cfg["channels"].remove(channel_id)
    if channel_id in ENV_CHANNEL_IDS and channel_id not in cfg["removed_env"]:
        cfg["removed_env"].append(channel_id)
    save_channel_config(cfg)
    return was_active


def get_guild_channel_ids(guild: discord.Guild | None) -> list[int]:
    """Return configured alert channel IDs belonging to a specific Discord server."""
    if guild is None:
        return []
    result: list[int] = []
    for cid in get_active_channel_ids():
        ch = guild.get_channel_or_thread(cid)
        if ch is not None:
            result.append(cid)
    return result


def load_seen() -> dict[str, set[str]] | None:
    """Load per-channel seen keys. Returns None on read/parse error to avoid re-spamming."""
    if not SEEN_FILE.exists():
        return {}
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            result: dict[str, set[str]] = {}
            for cid, keys in data.items():
                if isinstance(keys, list):
                    result[str(cid)] = {str(k) for k in keys}
            return result
        if isinstance(data, list):
            # Migrate legacy single-channel list to the original configured channel
            keys_set = {str(k) for k in data}
            if LEGACY_CHANNEL_ID is not None:
                return {str(LEGACY_CHANNEL_ID): keys_set}
            active = get_active_channel_ids()
            if active:
                return {str(active[0]): keys_set}
            return {"_legacy": keys_set} if keys_set else {}
        raise TypeError(f"Unexpected seen_deals.json format: {type(data).__name__}")
    except (OSError, json.JSONDecodeError, TypeError):
        log.exception("Failed to read %s; skipping post cycle to prevent duplicate spam.", SEEN_FILE)
        return None


def save_seen(seen_by_channel: dict[str, set[str]]) -> None:
    payload = {
        str(cid): sorted(keys)
        for cid, keys in sorted(seen_by_channel.items())
        if keys
    }
    _atomic_write_json(SEEN_FILE, payload)


def load_sent_records() -> list[dict]:
    """Load tracked message records: [{'id': int, 'channel_id': int | None, 'expires_at': int | None}]."""
    if not SENT_FILE.exists():
        return []
    try:
        data = json.loads(SENT_FILE.read_text(encoding="utf-8"))
        records: dict[int, dict] = {}
        for entry in data:
            if isinstance(entry, int):
                records[entry] = {"id": entry, "channel_id": LEGACY_CHANNEL_ID, "expires_at": None}
            elif isinstance(entry, dict) and "id" in entry:
                mid = int(entry["id"])
                raw_cid = entry.get("channel_id")
                cid = int(raw_cid) if isinstance(raw_cid, (int, str)) and str(raw_cid).isdigit() else LEGACY_CHANNEL_ID
                exp = entry.get("expires_at")
                records[mid] = {
                    "id": mid,
                    "channel_id": cid,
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
            "channel_id": int(r["channel_id"]) if r.get("channel_id") is not None else None,
            "expires_at": r.get("expires_at"),
        }
        for r in records
    }
    _atomic_write_json(SENT_FILE, sorted(dedup.values(), key=lambda r: r["id"]))


def record_sent_message(channel_id: int, msg_id: int, expires_at: int | None = None) -> None:
    records = load_sent_records()
    records = [r for r in records if r["id"] != msg_id]
    records.append({"id": msg_id, "channel_id": channel_id, "expires_at": expires_at})
    save_sent_records(records)


def load_watchlist() -> dict[str, dict]:
    """Load watchlist: {appid_str: {'name': str, 'watchers': [{'user_id': int, 'guild_id': int | None}]}}."""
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
            seen_pairs: set[tuple[int, int | None]] = set()
            watchers: list[dict] = []
            for w in info.get("watchers", []):
                if isinstance(w, dict) and "user_id" in w:
                    try:
                        uid = int(w["user_id"])
                        raw_gid = w.get("guild_id")
                        gid = int(raw_gid) if raw_gid is not None else None
                    except (TypeError, ValueError):
                        continue
                    pair = (uid, gid)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        watchers.append({"user_id": uid, "guild_id": gid})
            # Backward-compatible migration from legacy "users": [uid, ...]
            for uid in info.get("users", []):
                try:
                    uid_int = int(uid)
                except (TypeError, ValueError):
                    continue
                pair = (uid_int, None)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    watchers.append({"user_id": uid_int, "guild_id": None})
            if watchers:
                normalized[str(aid)] = {
                    "name": str(info.get("name", f"App {aid}")),
                    "watchers": watchers,
                }
        return normalized
    except (OSError, json.JSONDecodeError, TypeError):
        log.warning("Could not read %s; starting with empty watchlist.", WATCHLIST_FILE)
    return {}


def save_watchlist(watchlist: dict[str, dict]) -> None:
    cleaned = {
        str(aid): {"name": str(info.get("name", f"App {aid}")), "watchers": info.get("watchers", [])}
        for aid, info in watchlist.items()
        if info.get("watchers")
    }
    _atomic_write_json(WATCHLIST_FILE, cleaned)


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


async def _fetch_store_query(session: aiohttp.ClientSession, limit: int) -> tuple[list[dict], int]:
    """Fetch discounted games from the full Steam Store catalog via IStoreQueryService."""
    results: list[dict] = []
    catalog_total = 0
    start = 0
    page_size = min(100, max(limit, 50))

    while len(results) < limit:
        count = min(page_size, limit - len(results))
        payload = {
            "query": {
                "start": start,
                "count": count,
                "sort": 11,  # Top selling / popular discounted games
                "filters": {
                    "price_filters": {
                        "only_specials": True,
                        "min_discount_percent": MIN_DISCOUNT,
                    },
                    "type_filters": {"include_games": True},
                },
            },
            "context": {"language": "english", "country_code": COUNTRY, "steam_realm": 1},
            "data_request": {"include_assets": True, "include_basic_info": True},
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
            bo = it.get("best_purchase_option") or {}
            pct = bo.get("discount_pct", 0)
            if not pct or pct < MIN_DISCOUNT:
                continue
            item_id = it.get("appid") or it.get("id")
            if item_id is None:
                continue
            active_discounts = bo.get("active_discounts") or []
            exp_ts = active_discounts[0].get("discount_end_date") if active_discounts else None
            results.append(
                {
                    "id": item_id,
                    "type": it.get("item_type", 0),
                    "name": it.get("name", "Steam Deal"),
                    "discounted": True,
                    "discount_percent": pct,
                    "currency": COUNTRY,
                    "original_price": int(bo["original_price_in_cents"]) if bo.get("original_price_in_cents") else None,
                    "final_price": int(bo["final_price_in_cents"]) if bo.get("final_price_in_cents") else None,
                    "formatted_original_price": bo.get("formatted_original_price"),
                    "formatted_final_price": bo.get("formatted_final_price"),
                    "discount_expiration": exp_ts,
                    "header_image": _build_query_header(it.get("assets")),
                }
            )

        start += len(store_items)
        if len(store_items) < count:
            break

    return results, catalog_total


async def fetch_deals(limit: int | None = None) -> list[dict]:
    fetch_limit = max(limit or MAX_PER_CHECK, 50)
    params = {"cc": COUNTRY, "l": "english"}
    try:
        async with aiohttp.ClientSession() as session:
            # 1) Full Steam catalog search (thousands of active sales)
            query_items, catalog_total = await _fetch_store_query(session, limit=fetch_limit)

            # 2) Featured categories (adds Daily Deal tags & featured bundles)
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
                            featured_items.append(item)
            except Exception:
                log.warning("Could not fetch featuredcategories; using full store query results only.")

        # Deduplicate by (type, id), keeping Daily Deal tags and highest discount
        unique: dict[tuple[int, int], dict] = {}
        for item in featured_items + query_items:
            item_id = item.get("id")
            if item_id is None:
                continue
            if not item.get("discounted") or item.get("discount_percent", 0) < MIN_DISCOUNT:
                continue
            key = (item.get("type", 0), item_id)
            if key not in unique:
                unique[key] = item
            else:
                existing = unique[key]
                if item.get("discount_percent", 0) > existing.get("discount_percent", 0):
                    if existing.get("_tag") and not item.get("_tag"):
                        item["_tag"] = existing["_tag"]
                    unique[key] = item
                else:
                    if item.get("_tag") and not existing.get("_tag"):
                        existing["_tag"] = item["_tag"]
                    if item.get("discount_expiration") and not existing.get("discount_expiration"):
                        existing["discount_expiration"] = item["discount_expiration"]

        deals = sorted(unique.values(), key=lambda i: i.get("discount_percent", 0), reverse=True)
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


async def search_steam_games(query: str, limit: int = 10, timeout: float = 2.5) -> list[dict]:
    """Live Steam store search returning real matching games with ID, name, and price."""
    term = query.strip()
    if not term:
        return []

    m = re.search(r"/app/(\d+)", term)
    appid = m.group(1) if m else (term if term.isdigit() else None)

    async with aiohttp.ClientSession() as session:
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
    async with aiohttp.ClientSession() as session:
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
    pct = item.get("discount_percent", 0)

    fmt_orig = item.get("formatted_original_price")
    fmt_final = item.get("formatted_final_price")
    if fmt_orig and fmt_final:
        desc = f"~~{fmt_orig}~~ → **{fmt_final}**  (-{pct}%)"
    elif isinstance(orig, (int, float)) and isinstance(final, (int, float)):
        desc = f"~~{money(int(orig), cur)}~~ → **{money(int(final), cur)}**  (-{pct}%)"
    elif fmt_final:
        desc = f"**{fmt_final}**  (-{pct}%)"
    elif isinstance(final, (int, float)):
        desc = f"**{money(int(final), cur)}**  (-{pct}%)"
    else:
        desc = f"**-{pct}% off**"

    exp_ts = item.get("discount_expiration")
    if isinstance(exp_ts, (int, float)) and exp_ts > 0:
        exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
        remaining = format_duration(exp_dt - now)
        desc += f"\n⏳ Duration: **{remaining} left** (ends <t:{int(exp_ts)}:F>, <t:{int(exp_ts)}:R>)"
    elif sale is not None:
        total_dur = format_duration(sale["end"] - sale["start"])
        remaining = format_duration(sale["end"] - now)
        end_ts = int(sale["end"].timestamp())
        desc += (
            f"\n⏳ Sale duration: **{total_dur}** · **{remaining} left** "
            f"(ends <t:{end_ts}:F>, <t:{end_ts}:R>)"
        )

    item_url = steam_item_url(item)
    desc += f"\n🔗 [View on Steam]({item_url})"

    title = item.get("name", "Steam Deal")
    if item.get("_tag"):
        title = f"{item['_tag']} — {title}"

    embed = discord.Embed(
        title=title,
        url=item_url,
        description=desc,
        color=0x1B2838,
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


# ---------- messaging & cleanup ----------
def format_channel_label(channel_or_id) -> str:
    """Human-readable label for logs and CLI (e.g. '#steam-deals (Server A) [12345]')."""
    if isinstance(channel_or_id, int):
        ch = bot.get_channel(channel_or_id)
        if ch is None:
            return f"Channel [{channel_or_id}]"
        channel_or_id = ch
    name = getattr(channel_or_id, "name", None)
    guild = getattr(channel_or_id, "guild", None)
    cid = getattr(channel_or_id, "id", channel_or_id)
    if name and guild:
        return f"#{name} ({guild.name}) [{cid}]"
    if name:
        return f"#{name} [{cid}]"
    return f"Channel [{cid}]"


def check_channel_permissions(channel) -> list[str]:
    """Return list of missing Discord permissions required to post deals in a channel."""
    guild = getattr(channel, "guild", None)
    me = guild.me if guild is not None else None
    if me is None or not hasattr(channel, "permissions_for"):
        return []
    perms = channel.permissions_for(me)
    missing: list[str] = []
    if not perms.view_channel:
        missing.append("View Channel")
    can_send = perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages
    if not can_send:
        missing.append("Send Messages in Threads" if isinstance(channel, discord.Thread) else "Send Messages")
    if not perms.embed_links:
        missing.append("Embed Links")
    return missing


async def resolve_channel(channel_id: int):
    """Fetch a Discord channel from cache or API, returning None on error."""
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.NotFound:
        log.warning(
            "Channel %s not found (deleted?). Remove it with /removechannel or CLI 'remove %s'.",
            channel_id,
            channel_id,
        )
    except discord.Forbidden:
        log.warning("No access to channel %s. Check bot permissions or server membership.", channel_id)
    except discord.HTTPException:
        log.exception("Cannot access channel %s", channel_id)
    return None


async def safe_send(
    channel,
    *,
    content: str | None = None,
    embeds: list[discord.Embed] | None = None,
    expires_at: int | None = None,
) -> discord.Message | None:
    try:
        msg = await channel.send(content=content, embeds=embeds or [])
        record_sent_message(channel.id, msg.id, expires_at=expires_at)
        return msg
    except discord.Forbidden:
        log.error("Missing access to %s. Check the bot's permissions.", format_channel_label(channel))
    except discord.HTTPException:
        log.exception("Failed to send message to %s", format_channel_label(channel))
    return None


async def _delete_message_objects(channel, messages: list) -> tuple[int, int]:
    """Delete messages using bulk delete (<14d) with concurrent individual fallback."""
    if not messages:
        return 0, 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=14) + timedelta(minutes=5)
    bulk_msgs = [m for m in messages if m.created_at > cutoff]
    old_msgs = [m for m in messages if m.created_at <= cutoff]

    deleted = 0
    remaining: list = list(old_msgs)

    if len(bulk_msgs) >= 2 and hasattr(channel, "delete_messages"):
        for i in range(0, len(bulk_msgs), 100):
            chunk = bulk_msgs[i : i + 100]
            try:
                await channel.delete_messages(chunk)
                deleted += len(chunk)
            except discord.HTTPException:
                remaining.extend(chunk)
    else:
        remaining.extend(bulk_msgs)

    failed = 0
    if remaining:
        async def _del_one(m) -> bool:
            try:
                await m.delete()
                return True
            except discord.NotFound:
                return True
            except discord.HTTPException:
                return False

        results = await asyncio.gather(*(_del_one(m) for m in remaining))
        deleted += sum(1 for ok in results if ok)
        failed = sum(1 for ok in results if not ok)

    return deleted, failed


async def cleanup_expired_messages(now: datetime) -> int:
    """Auto-remove tracked deal messages whose discount_expiration has passed across all channels."""
    now_ts = int(now.timestamp())
    records = load_sent_records()
    expired = [r for r in records if isinstance(r.get("expires_at"), int) and r["expires_at"] <= now_ts]
    if not expired:
        return 0

    by_channel: dict[int | None, list[dict]] = {}
    for rec in expired:
        by_channel.setdefault(rec.get("channel_id"), []).append(rec)

    removed_ids: set[int] = set()
    total_deleted = 0
    total_failed = 0

    for cid, group in by_channel.items():
        if cid is None:
            removed_ids.update(r["id"] for r in group)
            continue

        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except discord.NotFound:
                log.info("Channel %s no longer exists; dropping %d expired tracked record(s).", cid, len(group))
                removed_ids.update(r["id"] for r in group)
                continue
            except discord.HTTPException:
                log.warning("Cannot access channel %s for expired-deal cleanup.", cid)
                continue

        if not hasattr(channel, "get_partial_message"):
            removed_ids.update(r["id"] for r in group)
            continue

        partials = [channel.get_partial_message(r["id"]) for r in group]
        deleted, failed = await _delete_message_objects(channel, partials)
        total_deleted += deleted
        total_failed += failed
        removed_ids.update(r["id"] for r in group)

    if removed_ids:
        kept = [r for r in records if r["id"] not in removed_ids]
        save_sent_records(kept)

    if total_deleted or total_failed:
        log.info("Auto-removed %d expired deal message(s) (failed: %d).", total_deleted, total_failed)
    return total_deleted


async def revert_all_messages(
    channel_ids: list[int] | None = None,
    reset_seen: bool = True,
) -> tuple[int, int, int]:
    """Delete all bot messages in target channels at once (bulk delete + concurrent fallback).

    If channel_ids is None, reverts all active alert channels (plus any tracked channels).
    Returns (deleted_count, failed_count, channels_processed).
    """
    records = load_sent_records()
    if channel_ids is None:
        target_cids = list(get_active_channel_ids())
        for rec in records:
            cid = rec.get("channel_id")
            if isinstance(cid, int) and cid not in target_cids:
                target_cids.append(cid)
    else:
        target_cids = list(dict.fromkeys(channel_ids))

    if not target_cids:
        return 0, 0, 0

    records_by_channel: dict[int, list[dict]] = {}
    for rec in records:
        cid = rec.get("channel_id")
        if isinstance(cid, int):
            records_by_channel.setdefault(cid, []).append(rec)

    total_deleted = 0
    total_failed = 0
    reverted_cids: set[int] = set()

    for cid in target_cids:
        channel = await resolve_channel(cid)
        if channel is None or not hasattr(channel, "get_partial_message"):
            continue

        targets: dict[int, discord.Message | discord.PartialMessage] = {}
        for rec in records_by_channel.get(cid, []):
            mid = rec["id"]
            targets[mid] = channel.get_partial_message(mid)

        if bot.user is not None and hasattr(channel, "history"):
            try:
                async for msg in channel.history(limit=100):
                    if msg.author.id == bot.user.id:
                        targets[msg.id] = msg
            except discord.HTTPException:
                log.warning("Could not read channel history for %s; reverting tracked IDs only.", format_channel_label(channel))

        if targets:
            deleted, failed = await _delete_message_objects(channel, list(targets.values()))
            total_deleted += deleted
            total_failed += failed
        reverted_cids.add(cid)

    if reverted_cids:
        kept_records = [r for r in records if r.get("channel_id") not in reverted_cids]
        save_sent_records(kept_records)

        if reset_seen:
            seen_by_channel = load_seen()
            if seen_by_channel is not None:
                for cid in reverted_cids:
                    seen_by_channel.pop(str(cid), None)
                if channel_ids is None:
                    seen_by_channel.pop("_legacy", None)
                save_seen(seen_by_channel)

    log.info(
        "Revert complete across %d channel(s): %d deleted, %d failed (seen_deals reset=%s).",
        len(reverted_cids),
        total_deleted,
        total_failed,
        reset_seen,
    )
    return total_deleted, total_failed, len(reverted_cids)


# ---------- bot ----------
class SteamBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self._cli_task: asyncio.Task | None = None
        self._commands_synced = False
        self._check_lock: asyncio.Lock | None = None
        self._saved_global_cmds: list = []

    def get_check_lock(self) -> asyncio.Lock:
        if self._check_lock is None:
            self._check_lock = asyncio.Lock()
        return self._check_lock

    async def setup_hook(self):
        self._check_lock = asyncio.Lock()
        if not check_sales.is_running():
            check_sales.start()


bot = SteamBot()


async def check_watchlist_for_channel(
    channel,
    seen_by_channel: dict[str, set[str]],
    ch_seen: set[str],
    active_entries: dict[str, dict],
    prices: dict[str, dict],
    deals_by_id: dict[int, dict],
    sale: dict | None,
    now: datetime,
    accept_legacy: bool = False,
) -> int:
    """Ping watchers in this server when any of their watched Steam games go on sale."""
    channel_guild_id = channel.guild.id if getattr(channel, "guild", None) else None
    today_day = int(now.timestamp()) // 86400
    pings_sent = 0

    for aid_str, info in active_entries.items():
        watcher_ids = sorted(
            {
                w["user_id"]
                for w in info.get("watchers", [])
                if (channel_guild_id is not None and w.get("guild_id") == channel_guild_id)
                or (w.get("guild_id") is None and accept_legacy)
            }
        )
        if not watcher_ids:
            continue

        po = prices.get(aid_str)
        if not po:
            continue
        pct = po.get("discount_percent", 0)
        if pct <= 0:
            continue

        aid = int(aid_str)
        matched = deals_by_id.get(aid)
        exp_ts = matched.get("discount_expiration") if matched else None
        exp_day = (int(exp_ts) // 86400) if isinstance(exp_ts, (int, float)) and exp_ts > 0 else today_day
        watch_key = f"watch:{aid}:{exp_day}"
        if watch_key in ch_seen:
            continue

        item = {
            "id": aid,
            "type": 0,
            "name": info.get("name", f"App {aid}"),
            "_tag": "⭐ Wishlist Alert",
            "discounted": True,
            "discount_percent": pct,
            "currency": po.get("currency", COUNTRY),
            "original_price": po.get("initial"),
            "final_price": po.get("final"),
            "formatted_original_price": po.get("initial_formatted"),
            "formatted_final_price": po.get("final_formatted"),
            "discount_expiration": exp_ts,
            "header_image": f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{aid}/header.jpg",
        }
        mentions = " ".join(f"<@{uid}>" for uid in watcher_ids)
        msg_exp = int(exp_ts) if isinstance(exp_ts, (int, float)) and exp_ts > 0 else (int(sale["end"].timestamp()) if sale else None)
        if await safe_send(
            channel,
            content=f"🔔 Wishlist game on sale! {mentions}",
            embeds=[deal_embed(item, sale=sale, now=now)],
            expires_at=msg_exp,
        ):
            ch_seen.add(watch_key)
            save_seen(seen_by_channel)
            pings_sent += 1
            log.info("Pinged %d watcher(s) for %s (-%d%%) in %s.", len(watcher_ids), item["name"], pct, format_channel_label(channel))
    return pings_sent


async def run_check_cycle(only_channel_ids: list[int] | None = None) -> dict:
    """Run Steam deal fetch, expired-message cleanup, seasonal banners, and watchlist alerts."""
    async with bot.get_check_lock():
        now = datetime.now(timezone.utc)
        sale = active_sale(now)
        sid = sale["id"] if sale else None

        seen_by_channel = load_seen()
        if seen_by_channel is None:
            return {"channels": 0, "channels_updated": 0, "posted_deals": 0, "posted_messages": 0}

        # Auto-prune expired seen_deals.json entries across all channels
        pruned = prune_seen(seen_by_channel, now)
        if pruned:
            save_seen(seen_by_channel)
            log.info("Auto-pruned %d expired entry/entries from seen_deals.json.", pruned)

        # Auto-remove expired deal messages across all tracked channels
        await cleanup_expired_messages(now)

        active_channels = get_active_channel_ids()
        if only_channel_ids is not None:
            target_channels = [cid for cid in dict.fromkeys(only_channel_ids) if cid in active_channels]
        else:
            target_channels = active_channels

        if not target_channels:
            log.info("No alert channels configured. Set CHANNEL_IDS in .env or use /addchannel in Discord.")
            return {"channels": 0, "channels_updated": 0, "posted_deals": 0, "posted_messages": 0}

        # Always check Steam's full catalog + featured specials ONCE for all channels
        deals: list[dict] = []
        try:
            deals = await fetch_deals()
        except Exception:
            log.exception("Could not fetch Steam deals")

        unique_new_keys: set[str] = set()
        for cid in target_channels:
            ch_seen = seen_by_channel.get(str(cid), set())
            for d in deals:
                k = deal_seen_key(d)
                if k not in ch_seen:
                    unique_new_keys.add(k)
        LAST_FETCH["new"] = len(unique_new_keys)

        log.info(
            "Check complete: %d deals >= %d%% found, %d new across %d channel(s) (active seasonal sale: %s)",
            len(deals),
            MIN_DISCOUNT,
            len(unique_new_keys),
            len(target_channels),
            sale["name"] if sale else "none",
        )

        # Fetch watchlist prices ONCE for all servers/channels
        watchlist = load_watchlist()
        active_watch_entries = {aid: info for aid, info in watchlist.items() if info.get("watchers")}
        watch_prices: dict[str, dict] = {}
        if active_watch_entries:
            try:
                watch_prices = await fetch_watchlist_prices(list(active_watch_entries.keys()))
            except Exception:
                log.warning("Could not fetch watchlist prices right now.")

        deals_by_id = {int(d["id"]): d for d in deals if d.get("type", 0) == 0}
        total_posted_deals = 0
        total_posted_msgs = 0
        channels_updated = 0

        for cid in target_channels:
            ch_seen = seen_by_channel.setdefault(str(cid), set())
            need_announce = bool(sale) and (f"{sid}:announced" not in ch_seen)
            need_ending = bool(sale) and (sale["end"] - now <= timedelta(hours=24)) and (f"{sid}:ending" not in ch_seen)
            new_deals = [d for d in deals if deal_seen_key(d) not in ch_seen]

            if not (need_announce or new_deals or need_ending or watch_prices):
                continue

            channel = await resolve_channel(cid)
            if channel is None or not hasattr(channel, "send"):
                if channel is not None:
                    log.warning("Channel %s is not a sendable text channel; skipping.", cid)
                continue

            ch_label = format_channel_label(channel)

            # 1) Send seasonal banner (if needed) + new deals, chunked by Discord's 10-embed limit
            batch = new_deals[: max(0, MAX_PER_CHECK)]
            embed_queue: list[tuple[discord.Embed, str | None, int | None]] = []
            if need_announce:
                embed_queue.append((sale_embed(sale, now=now), f"{sid}:announced", int(sale["end"].timestamp())))
            for item in batch:
                exp_ts = item.get("discount_expiration")
                item_exp = (
                    int(exp_ts)
                    if isinstance(exp_ts, (int, float)) and exp_ts > 0
                    else (int(sale["end"].timestamp()) if sale else None)
                )
                embed_queue.append((deal_embed(item, sale=sale, now=now), deal_seen_key(item), item_exp))

            posted_deals = 0
            posted_msgs = 0
            for i in range(0, len(embed_queue), 10):
                chunk = embed_queue[i : i + 10]
                embeds = [e for e, _, _ in chunk]
                exps = [exp for _, _, exp in chunk]
                chunk_exp = max(exps) if (exps and all(e is not None for e in exps)) else None
                if await safe_send(channel, embeds=embeds, expires_at=chunk_exp):
                    posted_msgs += 1
                    for _, seen_key, _ in chunk:
                        if seen_key:
                            ch_seen.add(seen_key)
                            if seen_key.startswith("deal:"):
                                posted_deals += 1
                    save_seen(seen_by_channel)
                    if i + 10 < len(embed_queue):
                        await asyncio.sleep(0.5)
                else:
                    break

            if posted_deals or (need_announce and f"{sid}:announced" in ch_seen):
                log.info("Posted %d new Steam deal(s) across %d message(s) to %s.", posted_deals, posted_msgs, ch_label)
                total_posted_deals += posted_deals
                total_posted_msgs += posted_msgs
                channels_updated += 1

            # 2) One-time "ends in 24 hours" reminder for an active seasonal sale
            if need_ending:
                if await safe_send(
                    channel,
                    embeds=[sale_embed(sale, ending=True, now=now)],
                    expires_at=int(sale["end"].timestamp()),
                ):
                    ch_seen.add(f"{sid}:ending")
                    save_seen(seen_by_channel)
                    total_posted_msgs += 1
                    log.info("Posted 24-hour ending reminder for %s to %s.", sale["name"], ch_label)

            # 3) Check member wishlist games for this server and ping watchers if on sale
            if watch_prices:
                pings = await check_watchlist_for_channel(
                    channel=channel,
                    seen_by_channel=seen_by_channel,
                    ch_seen=ch_seen,
                    active_entries=active_watch_entries,
                    prices=watch_prices,
                    deals_by_id=deals_by_id,
                    sale=sale,
                    now=now,
                    accept_legacy=(LEGACY_CHANNEL_ID == cid) or (len(active_channels) == 1),
                )
                total_posted_msgs += pings

        if total_posted_deals == 0 and total_posted_msgs == 0:
            log.info("Nothing new to post across %d channel(s).", len(target_channels))

        return {
            "channels": len(target_channels),
            "channels_updated": channels_updated,
            "posted_deals": total_posted_deals,
            "posted_messages": total_posted_msgs,
        }


@tasks.loop(minutes=CHECK_MINUTES)
async def check_sales():
    await run_check_cycle()


@check_sales.before_loop
async def before_check():
    await bot.wait_until_ready()


# ---------- slash commands ----------
@bot.tree.command(name="deals", description="Browse current top Steam deals with Prev/Next buttons")
async def deals_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    try:
        deals = await fetch_deals(limit=50)
    except Exception:
        log.exception("Fetch failed")
        await interaction.followup.send("Couldn't reach Steam right now. Try again later.")
        return
    if not deals:
        await interaction.followup.send(f"No deals of {MIN_DISCOUNT}%+ right now.")
        return
    view = DealsPaginatorView(deals, sale=sale, now=now, per_page=5)
    await interaction.followup.send(embeds=view.current_embeds(), view=view)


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


def _user_watches_in_guild(watchers: list[dict], user_id: int, guild_id: int | None) -> bool:
    return any(w["user_id"] == user_id and w.get("guild_id") in (guild_id, None) for w in watchers)


@bot.tree.command(name="watch", description="Watch a Steam game and get pinged when it goes on sale")
@app_commands.describe(game="Start typing a Steam game name (autocomplete searches Steam live)")
async def watch_cmd(interaction: discord.Interaction, game: str):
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
    guild_id = interaction.guild_id
    watchlist = load_watchlist()
    entry = watchlist.setdefault(aid, {"name": found["name"], "watchers": []})
    entry["name"] = found["name"]
    watchers = entry.setdefault("watchers", [])

    exact_exists = any(w["user_id"] == interaction.user.id and w.get("guild_id") == guild_id for w in watchers)
    legacy_entry = next((w for w in watchers if w["user_id"] == interaction.user.id and w.get("guild_id") is None), None)

    if exact_exists:
        status = f"ℹ️ You are already watching **{found['name']}** in this server."
    elif legacy_entry is not None and guild_id is not None:
        legacy_entry["guild_id"] = guild_id
        save_watchlist(watchlist)
        status = f"ℹ️ You are already watching **{found['name']}** (linked to this server)."
    else:
        watchers.append({"user_id": interaction.user.id, "guild_id": guild_id})
        save_watchlist(watchlist)
        status = f"✅ Added **{found['name']}** to your watchlist! You'll be pinged in this server when it goes on sale."

    if interaction.guild is not None and not get_guild_channel_ids(interaction.guild):
        status += "\n⚠️ *No alert channel is configured in this server yet — an admin can run `/addchannel` to enable alerts here.*"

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
    embed = discord.Embed(
        title=found["name"],
        url=url,
        description=f"{status}{price_line}\n🔗 [View on Steam]({url})",
        color=0x66C0F4,
    )
    if found.get("header_image"):
        embed.set_image(url=found["header_image"])
    await interaction.followup.send(embed=embed, ephemeral=True)


@watch_cmd.autocomplete("game")
async def watch_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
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


@bot.tree.command(name="unwatch", description="Remove a Steam game from your watchlist")
@app_commands.describe(game="Pick a game from your watchlist")
async def unwatch_cmd(interaction: discord.Interaction, game: str):
    watchlist = load_watchlist()
    query = game.strip().lower()
    guild_id = interaction.guild_id
    removed_name = None

    for aid, info in list(watchlist.items()):
        watchers = info.get("watchers", [])
        if not _user_watches_in_guild(watchers, interaction.user.id, guild_id):
            continue
        if query == aid or query in info.get("name", "").lower():
            info["watchers"] = [
                w
                for w in watchers
                if not (w["user_id"] == interaction.user.id and w.get("guild_id") in (guild_id, None))
            ]
            removed_name = info.get("name", f"App {aid}")
            if not info["watchers"]:
                del watchlist[aid]
            save_watchlist(watchlist)
            break

    if removed_name:
        await interaction.response.send_message(f"Removed **{removed_name}** from your watchlist.", ephemeral=True)
    else:
        await interaction.response.send_message(f"Couldn't find **{game}** in your watchlist.", ephemeral=True)


@unwatch_cmd.autocomplete("game")
async def unwatch_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    q = current.strip().lower()
    guild_id = interaction.guild_id
    watchlist = load_watchlist()
    choices: list[app_commands.Choice[str]] = []
    for aid, info in watchlist.items():
        if not _user_watches_in_guild(info.get("watchers", []), interaction.user.id, guild_id):
            continue
        name = info.get("name", f"App {aid}")
        if not q or q in name.lower() or q in aid:
            label = name[:100]
            choices.append(app_commands.Choice(name=label, value=aid))
        if len(choices) >= 25:
            break
    return choices


@bot.tree.command(name="watchlist", description="Show your watched Steam games in this server")
async def watchlist_cmd(interaction: discord.Interaction):
    watchlist = load_watchlist()
    guild_id = interaction.guild_id
    mine = [
        f"- **{info['name']}** (`{aid}`) — https://store.steampowered.com/app/{aid}"
        for aid, info in watchlist.items()
        if _user_watches_in_guild(info.get("watchers", []), interaction.user.id, guild_id)
    ]
    if not mine:
        await interaction.response.send_message("Your watchlist is empty. Use `/watch <game>` to add one!", ephemeral=True)
        return
    await interaction.response.send_message("**Your Watched Steam Games:**\n" + "\n".join(mine), ephemeral=True)


@bot.tree.command(name="addchannel", description="Add a channel in this server to receive Steam sale alerts")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(
    channel="Text channel to receive alerts (defaults to the current channel)",
    post_now="Post current Steam deals to this channel right away (default: False)",
)
async def addchannel_cmd(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
    post_now: bool = False,
):
    target = channel or interaction.channel
    if not isinstance(target, (discord.TextChannel, discord.Thread)) or target.guild.id != interaction.guild_id:
        await interaction.response.send_message("❌ Please choose a text channel or thread in this server.", ephemeral=True)
        return

    added = add_channel_id(target.id)
    missing = check_channel_permissions(target)
    perm_note = (
        f"\n⚠️ I'm missing permission(s) in {target.mention}: **{', '.join(missing)}**."
        if missing
        else ""
    )

    if post_now:
        await interaction.response.defer(ephemeral=True)
        prefix = f"✅ Added {target.mention} to Steam sale alerts." if added else f"ℹ️ {target.mention} is already configured."
        if missing:
            await interaction.followup.send(f"{prefix}{perm_note}\nGrant those permissions, then run again or wait for the next check.", ephemeral=True)
            return
        result = await run_check_cycle(only_channel_ids=[target.id])
        await interaction.followup.send(
            f"{prefix}\nPosted **{result['posted_deals']}** deal(s) across **{result['posted_messages']}** message(s).",
            ephemeral=True,
        )
        return

    if added:
        msg = f"✅ Added {target.mention} to Steam sale alerts! Deals will post automatically every **{CHECK_MINUTES:g}m**.{perm_note}"
    else:
        msg = f"ℹ️ {target.mention} is already receiving Steam sale alerts.{perm_note}"
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="removechannel", description="Remove a channel in this server from Steam sale alerts")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(channel="Channel to stop receiving alerts (defaults to the current channel)")
async def removechannel_cmd(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    target = channel or interaction.channel
    if target is None or getattr(getattr(target, "guild", None), "id", None) != interaction.guild_id:
        await interaction.response.send_message("❌ Please choose a channel in this server.", ephemeral=True)
        return

    if remove_channel_id(target.id):
        await interaction.response.send_message(f"🗑️ Removed {target.mention} from Steam sale alerts.", ephemeral=True)
    else:
        await interaction.response.send_message(f"ℹ️ {target.mention} is not currently configured for Steam sale alerts.", ephemeral=True)


@bot.tree.command(name="channels", description="List Steam sale alert channels configured in this server")
@app_commands.guild_only()
async def channels_cmd(interaction: discord.Interaction):
    guild_cids = get_guild_channel_ids(interaction.guild)
    if not guild_cids:
        await interaction.response.send_message(
            "No alert channels are configured in this server yet. An admin can run `/addchannel` to add one!",
            ephemeral=True,
        )
        return

    records = load_sent_records()
    counts: dict[int, int] = {}
    for rec in records:
        cid = rec.get("channel_id")
        if isinstance(cid, int):
            counts[cid] = counts.get(cid, 0) + 1

    lines = []
    for cid in guild_cids:
        ch = interaction.guild.get_channel_or_thread(cid) if interaction.guild else None
        missing = check_channel_permissions(ch) if ch is not None else []
        status = f"⚠️ Missing: {', '.join(missing)}" if missing else "✅ Ready"
        tracked = counts.get(cid, 0)
        lines.append(f"- <#{cid}> (`{cid}`) — {status} • {tracked} tracked msg(s)")

    embed = discord.Embed(
        title=f"📢 Alert Channels — {interaction.guild.name if interaction.guild else 'This Server'}",
        description="\n".join(lines),
        color=0x66C0F4,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="revert", description="Delete all bot sale messages in this server's alert channel(s)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(channel="Specific channel to revert (defaults to all alert channels in this server)")
async def revert_cmd(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    await interaction.response.defer(ephemeral=True)
    if channel is not None:
        if channel.guild.id != interaction.guild_id:
            await interaction.followup.send("❌ You can only revert channels in this server.", ephemeral=True)
            return
        target_cids = [channel.id]
    else:
        target_cids = get_guild_channel_ids(interaction.guild)
        if not target_cids:
            await interaction.followup.send(
                "No alert channels are configured in this server. Specify a channel or add one with `/addchannel`.",
                ephemeral=True,
            )
            return

    deleted, failed, processed = await revert_all_messages(channel_ids=target_cids, reset_seen=True)
    ch_mentions = ", ".join(f"<#{cid}>" for cid in target_cids)
    await interaction.followup.send(
        f"Reverted **{deleted}** message(s) across {processed} channel(s) ({ch_mentions}; failed: {failed}). "
        f"Seen cache reset for those channel(s).",
        ephemeral=True,
    )


@bot.tree.command(name="help", description="View all Steam Sale Bot commands")
async def help_cmd(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎮 Steam Sale Bot — Commands",
        description=(
            "**/deals** — Browse current top Steam deals with `◀ Prev` / `Next ▶` buttons\n"
            "**/nextsale** — Show the live or next upcoming Steam seasonal sale\n"
            "**/watch `<game>`** — Watch a Steam game (name, App ID, or URL) and get pinged when it goes on sale\n"
            "**/unwatch `<game>`** — Remove a Steam game from your watchlist\n"
            "**/watchlist** — View all Steam games you're currently watching\n"
            "**/addchannel `[channel]` `[post_now]`** — Add a channel to receive Steam sale alerts *(Manage Channels)*\n"
            "**/removechannel `[channel]`** — Stop sending Steam sale alerts to a channel *(Manage Channels)*\n"
            "**/channels** — List alert channels configured in this server\n"
            "**/revert `[channel]`** — Delete bot sale messages in this server's alert channel(s) *(Manage Messages)*\n"
            "**/help** — Show this command list"
        ),
        color=0x66C0F4,
    )
    embed.set_footer(text=f"Region: {COUNTRY} • Min Discount: {MIN_DISCOUNT}%+ • Auto-check every {CHECK_MINUTES:g}m")
    await interaction.response.send_message(embed=embed)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ You don't have the required server permissions to use this command."
    elif isinstance(error, app_commands.NoPrivateMessage):
        msg = "❌ This command can only be used inside a Discord server."
    else:
        log.exception("Unhandled slash command error: %s", error)
        msg = "❌ Something went wrong while running that command."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


# ---------- CLI UI ----------
def print_cli_channels() -> None:
    active_cids = get_active_channel_ids()
    print(f"\nConnected Servers ({len(bot.guilds)}):")
    if bot.guilds:
        for g in bot.guilds:
            print(f"  - {g.name} [{g.id}]")
    else:
        print("  (none)")

    print(f"\nConfigured Alert Channels ({len(active_cids)}):")
    if active_cids:
        for cid in active_cids:
            ch = bot.get_channel(cid)
            label = format_channel_label(ch if ch is not None else cid)
            extra = ""
            if ch is None:
                extra = " (not cached / check access)"
            else:
                missing = check_channel_permissions(ch)
                if missing:
                    extra = f" [MISSING PERMS: {', '.join(missing)}]"
            print(f"  - {label}{extra}")
    else:
        print("  (none — use /addchannel in Discord, CLI 'add <channel_id>', or CHANNEL_IDS in .env)")


def print_cli_dashboard() -> None:
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    tracked = len(load_sent_records())
    watched_games = sum(1 for info in load_watchlist().values() if info.get("watchers"))
    active_cids = get_active_channel_ids()

    if LAST_FETCH["ok"] is True:
        ts = LAST_FETCH["time"].astimezone().strftime("%Y-%m-%d %H:%M:%S")
        cat_str = f" / {LAST_FETCH['catalog_total']:,} total on Steam" if LAST_FETCH.get("catalog_total") else ""
        fetch_status = (
            f"YES ({LAST_FETCH['total']} fetched{cat_str}, "
            f"{LAST_FETCH['new']} new) at {ts}"
        )
    elif LAST_FETCH["ok"] is False:
        ts = LAST_FETCH["time"].astimezone().strftime("%Y-%m-%d %H:%M:%S")
        fetch_status = f"FAILED ({LAST_FETCH['error']}) at {ts}"
    else:
        fetch_status = "Waiting for first fetch..."

    line = "=" * 66
    print(f"\n{line}")
    print("  STEAM SALE BOT — CLI DASHBOARD")
    print(line)
    print(f"  Bot User       : {bot.user}")
    print(f"  Servers        : {len(bot.guilds)}")
    print(f"  Alert Channels : {len(active_cids)} configured")
    for cid in active_cids:
        ch = bot.get_channel(cid)
        print(f"    - {format_channel_label(ch if ch is not None else cid)}")
    if not active_cids:
        print("    (none — set CHANNEL_IDS in .env or run /addchannel in Discord)")
    print(f"  Region / Min % : {COUNTRY} / {MIN_DISCOUNT}%+ (max {MAX_PER_CHECK}, every {CHECK_MINUTES:g}m)")
    print(f"  Seasonal Sale  : {sale['name'] if sale else 'None active'}")
    print(f"  Fetched Data   : {fetch_status}")
    if LAST_FETCH["titles"]:
        print("  Top Fetched    :")
        for t in LAST_FETCH["titles"]:
            print(f"    - {t}")
    print(f"  Tracked Msgs   : {tracked} | Watched Games: {watched_games}")
    print("-" * 66)
    print("  Commands: [s]tatus | [ch]annels | add/remove <id> | [c]heck | [d]eals | [r]evert [id] | [h]elp | [q]uit")
    print(line)


async def cli_loop() -> None:
    if not sys.stdin or not sys.stdin.isatty():
        return
    await bot.wait_until_ready()
    await asyncio.sleep(1.0)  # let initial check log settle
    print_cli_dashboard()

    while not bot.is_closed():
        try:
            raw = await asyncio.to_thread(input, "\nsteam-bot> ")
        except (EOFError, KeyboardInterrupt):
            break

        parts = raw.strip().split()
        if not parts:
            continue
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else None

        if cmd in ("s", "status"):
            print_cli_dashboard()
        elif cmd in ("ch", "channels"):
            print_cli_channels()
        elif cmd in ("add", "addchannel"):
            if not arg or not arg.isdigit():
                print("Usage: add <channel_id>")
                continue
            cid = int(arg)
            if add_channel_id(cid):
                ch = await resolve_channel(cid)
                print(f"Added alert channel: {format_channel_label(ch if ch is not None else cid)}")
            else:
                print(f"Channel {cid} is already configured.")
        elif cmd in ("rm", "remove", "removechannel"):
            if not arg or not arg.isdigit():
                print("Usage: remove <channel_id>")
                continue
            cid = int(arg)
            if remove_channel_id(cid):
                print(f"Removed alert channel {cid}.")
            else:
                print(f"Channel {cid} was not configured.")
        elif cmd in ("c", "check"):
            print("Running Steam check, cleanup & post cycle across all configured channels...")
            await check_sales.coro()
            print_cli_dashboard()
        elif cmd in ("d", "deals"):
            print("Fetching live Steam deals (preview only, not posting)...")
            try:
                deals = await fetch_deals()
                if not deals:
                    print(f"Fetched OK, but 0 deals >= {MIN_DISCOUNT}% found.")
                else:
                    show = min(len(deals), max(MAX_PER_CHECK, 10))
                    print(f"Fetched {len(deals)} deals >= {MIN_DISCOUNT}% (showing top {show}):")
                    for i, d in enumerate(deals[:show], 1):
                        cur = d.get("currency") or COUNTRY
                        final = d.get("final_price")
                        price_str = d.get("formatted_final_price") or (
                            money(int(final), cur) if isinstance(final, (int, float)) else "N/A"
                        )
                        print(f"  {i:2d}. {d.get('name')} | {price_str} (-{d.get('discount_percent', 0)}%) | {steam_item_url(d)}")
            except Exception as exc:
                print(f"Fetch failed: {exc}")
        elif cmd in ("r", "revert"):
            if arg is not None:
                if not arg.isdigit():
                    print("Usage: revert [channel_id]")
                    continue
                target_cid = int(arg)
                print(f"Reverting all bot messages in channel {target_cid}...")
                deleted, failed, processed = await revert_all_messages(channel_ids=[target_cid], reset_seen=True)
                print(f"Done! Reverted {deleted} message(s) in {processed} channel(s) (failed: {failed}). Seen cache reset for {target_cid}.")
            else:
                print("Reverting all bot messages across all configured channels...")
                deleted, failed, processed = await revert_all_messages(reset_seen=True)
                print(f"Done! Reverted {deleted} message(s) across {processed} channel(s) (failed: {failed}). Seen deals reset.")
        elif cmd in ("h", "help"):
            print(
                "Commands:\n"
                "  status   (s)         - Show bot, servers, channels, fetched data & watchlist dashboard\n"
                "  channels (ch)        - List connected servers and configured alert channels\n"
                "  add <channel_id>     - Add a Discord channel ID to receive alerts\n"
                "  remove <channel_id>  - Remove a Discord channel ID from alerts\n"
                "  check    (c)         - Run Steam fetch, expired cleanup, watchlist & post cycle now\n"
                "  deals    (d)         - Fetch & preview current Steam deals in terminal\n"
                "  revert   (r) [id]    - Delete ALL bot messages in all channels (or one channel ID) & reset cache\n"
                "  quit     (q)         - Stop the bot"
            )
        elif cmd in ("q", "quit", "exit"):
            print("Shutting down bot...")
            await bot.close()
            break
        else:
            print(f"Unknown command: {cmd!r}. Type 'help' for options.")


async def _sync_guild_commands(guild: discord.Guild) -> int:
    if not bot.tree.get_commands() and bot._saved_global_cmds:
        for cmd in bot._saved_global_cmds:
            bot.tree.add_command(cmd)
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    log.info("Synced %d slash command(s) instantly to '%s' (%s).", len(synced), guild.name, guild.id)
    return len(synced)


@bot.event
async def on_guild_join(guild: discord.Guild):
    log.info("Joined server '%s' (%s).", guild.name, guild.id)
    try:
        await _sync_guild_commands(guild)
    except Exception:
        log.exception("Failed to sync slash commands to newly joined server '%s' (%s).", guild.name, guild.id)


@bot.event
async def on_guild_remove(guild: discord.Guild):
    log.info("Removed from server '%s' (%s).", guild.name, guild.id)


@bot.event
async def on_ready():
    active_cids = get_active_channel_ids()
    log.info(
        "Logged in as %s (in %d server(s), %d alert channel(s) configured)",
        bot.user,
        len(bot.guilds),
        len(active_cids),
    )
    if not active_cids:
        log.warning("No alert channels configured yet. Set CHANNEL_IDS in .env or run /addchannel in any Discord server.")
    if not bot._commands_synced:
        try:
            bot._saved_global_cmds = list(bot.tree.get_commands())
            for guild in bot.guilds:
                try:
                    await _sync_guild_commands(guild)
                except Exception:
                    log.exception("Failed to sync slash commands to '%s' (%s).", guild.name, guild.id)
            # Clear remote global commands to prevent duplicate commands, then restore in memory for on_guild_join
            bot.tree.clear_commands(guild=None)
            await bot.tree.sync()
            for cmd in bot._saved_global_cmds:
                bot.tree.add_command(cmd)
            bot._commands_synced = True
        except Exception:
            log.exception("Failed to sync slash commands")
    if bot._cli_task is None or bot._cli_task.done():
        bot._cli_task = asyncio.create_task(cli_loop())


if __name__ == "__main__":
    try:
        bot.run(TOKEN)
    except Exception:
        log.exception("Bot stopped due to an error.")
        if sys.stdin and sys.stdin.isatty():
            input("\nPress Enter to close...")
        raise
