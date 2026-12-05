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

if ENV_FILE.exists():
    load_dotenv(ENV_FILE)

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if TOKEN == "paste-your-bot-token-here":
    TOKEN = ""

def parse_channel_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if s.isdigit():
            cid = int(s)
            if cid not in ids:
                ids.append(cid)
    return ids


_raw_channels = os.getenv("CHANNEL_IDS", "").strip() or os.getenv("CHANNEL_ID", "").strip()
CHANNEL_IDS: list[int] = parse_channel_ids(_raw_channels)
CHANNEL_ID: int = CHANNEL_IDS[0] if CHANNEL_IDS else 0
COUNTRY = os.getenv("STEAM_COUNTRY", "PH")              # store region (prices/currency)
MIN_DISCOUNT = int(os.getenv("MIN_DISCOUNT", "50"))     # only post deals >= this %
CHECK_MINUTES = float(os.getenv("CHECK_INTERVAL_MINUTES", "30"))
MAX_PER_CHECK = int(os.getenv("MAX_DEALS_PER_CHECK", "50"))


def set_target_channels(ids: list[int]) -> list[int]:
    global CHANNEL_IDS, CHANNEL_ID
    dedup: list[int] = []
    for cid in ids:
        cid_int = int(cid)
        if cid_int > 0 and cid_int not in dedup:
            dedup.append(cid_int)
    CHANNEL_IDS = dedup
    CHANNEL_ID = dedup[0] if dedup else 0
    return CHANNEL_IDS


def save_env_var(key: str, value: str) -> None:
    """Update or append KEY=value in .env safely without disturbing other entries."""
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
            new_lines.append(f"{key}={value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={value}")

    tmp = ENV_FILE.with_suffix(".env.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.replace(tmp, ENV_FILE)
    os.environ[key] = value

STEAM_URL = "https://store.steampowered.com/api/featuredcategories"
STEAM_QUERY_URL = "https://api.steampowered.com/IStoreQueryService/Query/v1/"
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_ASSET_CDN = "https://shared.akamai.steamstatic.com/store_item_assets/"
STEAM_URL_TYPES = {0: "app", 1: "sub", 2: "bundle"}

SEEN_FILE = BASE / "seen_deals.json"            # posted deal/sale keys (auto-pruned)
SENT_FILE = BASE / "sent_messages.json"         # message records for auto-expiry & instant revert
WATCHLIST_FILE = BASE / "watchlist.json"        # per-user Steam game watchlist
SALES_FILE = BASE / "sales.json"                # your editable sale calendar

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("steam-sale-bot")
ENABLE_CLI = True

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
_lock: socket.socket | None = None


def acquire_instance_lock(port: int = 47653) -> None:
    global _lock
    if _lock is not None:
        return
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
        _lock = sock
    except OSError:
        sock.close()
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


def prune_seen(seen: set[str], now: datetime) -> int:
    """Remove expired deal:* and watch:* entries whose expiration day has passed."""
    today_day = int(now.timestamp()) // 86400
    expired: list[str] = []
    for key in seen:
        # Support both legacy keys (deal:0:id:day) and per-channel keys (ch:cid:deal:0:id:day)
        core = key
        if core.startswith("ch:"):
            parts_ch = core.split(":", 2)
            core = parts_ch[2] if len(parts_ch) == 3 else core
        parts = core.split(":")
        if len(parts) == 4 and parts[0] == "deal" and parts[3].isdigit():
            if int(parts[3]) < today_day:
                expired.append(key)
        elif len(parts) == 3 and parts[0] == "watch" and parts[2].isdigit():
            if int(parts[2]) < today_day:
                expired.append(key)
    for key in expired:
        seen.discard(key)
    return len(expired)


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


def load_watchlist() -> dict[str, dict]:
    """Load watchlist: {appid_str: {'name': str, 'users': [int, ...]}}."""
    if not WATCHLIST_FILE.exists():
        return {}
    try:
        data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError, TypeError):
        log.warning("Could not read %s; starting with empty watchlist.", WATCHLIST_FILE)
    return {}


def save_watchlist(watchlist: dict[str, dict]) -> None:
    _atomic_write_json(WATCHLIST_FILE, watchlist)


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
        log.error("Missing access to channel %s. Check the bot's permissions.", getattr(channel, "id", CHANNEL_ID))
    except discord.HTTPException:
        log.exception("Failed to send message")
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


async def _resolve_channel(cid: int):
    try:
        return bot.get_channel(cid) or await bot.fetch_channel(cid)
    except discord.HTTPException:
        log.warning("Cannot access channel %s", cid)
        return None


async def cleanup_expired_messages(now: datetime) -> int:
    """Auto-remove tracked deal messages whose discount_expiration has passed across all channels."""
    now_ts = int(now.timestamp())
    records = load_sent_records()
    expired = [r for r in records if isinstance(r.get("expires_at"), int) and r["expires_at"] <= now_ts]
    if not expired:
        return 0

    by_channel: dict[int, list[dict]] = {}
    for rec in expired:
        cid = rec.get("channel_id") or CHANNEL_ID
        if cid:
            by_channel.setdefault(int(cid), []).append(rec)

    total_deleted = 0
    total_failed = 0
    for cid, recs in by_channel.items():
        channel = await _resolve_channel(cid)
        if channel is None:
            continue
        partials = [channel.get_partial_message(r["id"]) for r in recs]
        d, f = await _delete_message_objects(channel, partials)
        total_deleted += d
        total_failed += f

    expired_ids = {r["id"] for r in expired}
    kept = [r for r in records if r["id"] not in expired_ids]
    save_sent_records(kept)

    if total_deleted or total_failed:
        log.info("Auto-removed %d expired deal message(s) (failed: %d).", total_deleted, total_failed)
    return total_deleted


async def revert_all_messages(reset_seen: bool = True) -> tuple[int, int]:
    """Delete all bot messages across all target channels at once (bulk delete + concurrent fallback)."""
    records = load_sent_records()
    channel_ids: set[int] = set(CHANNEL_IDS)
    for rec in records:
        if rec.get("channel_id"):
            channel_ids.add(int(rec["channel_id"]))

    if not channel_ids:
        if reset_seen:
            save_seen(set())
        save_sent_records([])
        return 0, 0

    total_deleted = 0
    total_failed = 0
    for cid in sorted(channel_ids):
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

    save_sent_records([])
    if reset_seen:
        save_seen(set())

    log.info("Revert complete across %d channel(s): %d deleted, %d failed (seen_deals reset=%s).", len(channel_ids), total_deleted, total_failed, reset_seen)
    return total_deleted, total_failed


# ---------- bot ----------
class SteamBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self._cli_task: asyncio.Task | None = None
        self._commands_synced = False

    async def setup_hook(self):
        if not check_sales.is_running():
            check_sales.start()


bot = SteamBot()


async def check_watchlist(channels: list, seen: set[str], deals_by_id: dict[int, dict], sale: dict | None, now: datetime) -> None:
    """Check user-watched Steam games and ping watchers across target channels when any go on sale."""
    watchlist = load_watchlist()
    active_entries = {aid: info for aid, info in watchlist.items() if info.get("users")}
    if not active_entries or not channels:
        return

    try:
        prices = await fetch_watchlist_prices(list(active_entries.keys()))
    except Exception:
        log.warning("Could not fetch watchlist prices right now.")
        return

    today_day = int(now.timestamp()) // 86400
    for aid_str, info in active_entries.items():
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
        mentions = " ".join(f"<@{uid}>" for uid in info["users"])
        msg_exp = int(exp_ts) if isinstance(exp_ts, (int, float)) and exp_ts > 0 else (int(sale["end"].timestamp()) if sale else None)
        for ch in channels:
            watch_key = f"ch:{ch.id}:watch:{aid}:{exp_day}"
            legacy_key = f"watch:{aid}:{exp_day}"
            if watch_key in seen or legacy_key in seen:
                continue
            if await safe_send(ch, content=f"🔔 Wishlist game on sale! {mentions}", embeds=[deal_embed(item, sale=sale, now=now)], expires_at=msg_exp):
                seen.add(watch_key)
                save_seen(seen)
                log.info("Pinged %d watcher(s) for %s (-%d%%) in #%s.", len(info["users"]), item["name"], pct, getattr(ch, "name", ch.id))


@tasks.loop(minutes=CHECK_MINUTES)
async def check_sales():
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

    # Fetch Steam's full catalog + featured specials once per cycle
    deals: list[dict] = []
    try:
        deals = await fetch_deals()
    except Exception:
        log.exception("Could not fetch Steam deals")

    # Resolve all selected channels
    channels = []
    for cid in list(CHANNEL_IDS):
        ch = await _resolve_channel(cid)
        if ch is not None:
            channels.append(ch)
    if not channels:
        log.warning("Could not access any of the configured channels: %s", CHANNEL_IDS)
        return

    sid = sale["id"] if sale else None
    total_new_across_channels = 0

    for channel in channels:
        cid = channel.id
        ann_key = f"ch:{cid}:{sid}:announced" if sid else None
        end_key = f"ch:{cid}:{sid}:ending" if sid else None
        need_announce = bool(sid) and (ann_key not in seen) and (f"{sid}:announced" not in seen)
        need_ending = bool(sale) and (sale["end"] - now <= timedelta(hours=24)) and (end_key not in seen) and (f"{sid}:ending" not in seen)

        new_deals = [
            d for d in deals
            if f"ch:{cid}:{deal_seen_key(d)}" not in seen and deal_seen_key(d) not in seen
        ]
        total_new_across_channels = max(total_new_across_channels, len(new_deals))

        if not (need_announce or new_deals or need_ending):
            continue

        batch = new_deals[: max(0, MAX_PER_CHECK)]
        embed_queue: list[tuple[discord.Embed, str | None, int | None]] = []
        if need_announce:
            embed_queue.append((sale_embed(sale, now=now), ann_key, int(sale["end"].timestamp())))
        for item in batch:
            exp_ts = item.get("discount_expiration")
            item_exp = int(exp_ts) if isinstance(exp_ts, (int, float)) and exp_ts > 0 else (int(sale["end"].timestamp()) if sale else None)
            embed_queue.append((deal_embed(item, sale=sale, now=now), f"ch:{cid}:{deal_seen_key(item)}", item_exp))

        posted_deals = 0
        for i in range(0, len(embed_queue), 10):
            chunk = embed_queue[i : i + 10]
            embeds = [e for e, _, _ in chunk]
            exps = [exp for _, _, exp in chunk]
            chunk_exp = max(exps) if (exps and all(e is not None for e in exps)) else None
            if await safe_send(channel, embeds=embeds, expires_at=chunk_exp):
                for _, seen_key, _ in chunk:
                    if seen_key:
                        seen.add(seen_key)
                        if ":deal:" in seen_key:
                            posted_deals += 1
                save_seen(seen)
                if i + 10 < len(embed_queue):
                    await asyncio.sleep(0.5)
            else:
                break

        if posted_deals or need_announce:
            log.info(
                "Posted %d new Steam deal(s) to %s / #%s.",
                posted_deals,
                getattr(getattr(channel, "guild", None), "name", "Server"),
                getattr(channel, "name", cid),
            )

        if need_ending:
            if await safe_send(channel, embeds=[sale_embed(sale, ending=True, now=now)], expires_at=int(sale["end"].timestamp())):
                seen.add(end_key)
                save_seen(seen)
                log.info("Posted 24-hour ending reminder for %s to #%s.", sale["name"], getattr(channel, "name", cid))

    LAST_FETCH["new"] = total_new_across_channels
    log.info(
        "Check complete across %d channel(s): %d deals >= %d%% found, %d new (active seasonal sale: %s)",
        len(channels),
        len(deals),
        MIN_DISCOUNT,
        total_new_across_channels,
        sale["name"] if sale else "none",
    )

    watchlist = load_watchlist()
    if any(info.get("users") for info in watchlist.values()):
        deals_by_id = {int(d["id"]): d for d in deals if d.get("type", 0) == 0}
        await check_watchlist(channels, seen, deals_by_id, sale, now)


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
    watchlist = load_watchlist()
    entry = watchlist.setdefault(aid, {"name": found["name"], "users": []})
    entry["name"] = found["name"]
    if interaction.user.id not in entry["users"]:
        entry["users"].append(interaction.user.id)
        save_watchlist(watchlist)
        status = f"✅ Added **{found['name']}** to your watchlist! You'll be pinged when it goes on sale."
    else:
        status = f"ℹ️ You are already watching **{found['name']}**."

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
    removed_name = None

    for aid, info in list(watchlist.items()):
        if interaction.user.id not in info.get("users", []):
            continue
        if query == aid or query in info.get("name", "").lower():
            info["users"].remove(interaction.user.id)
            removed_name = info.get("name", f"App {aid}")
            if not info["users"]:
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
    watchlist = load_watchlist()
    choices: list[app_commands.Choice[str]] = []
    for aid, info in watchlist.items():
        if interaction.user.id not in info.get("users", []):
            continue
        name = info.get("name", f"App {aid}")
        if not q or q in name.lower() or q in aid:
            label = name[:100]
            choices.append(app_commands.Choice(name=label, value=aid))
        if len(choices) >= 25:
            break
    return choices


@bot.tree.command(name="watchlist", description="Show your watched Steam games")
async def watchlist_cmd(interaction: discord.Interaction):
    watchlist = load_watchlist()
    mine = [
        f"- **{info['name']}** (`{aid}`) — https://store.steampowered.com/app/{aid}"
        for aid, info in watchlist.items()
        if interaction.user.id in info.get("users", [])
    ]
    if not mine:
        await interaction.response.send_message("Your watchlist is empty. Use `/watch <game>` to add one!", ephemeral=True)
        return
    await interaction.response.send_message("**Your Watched Steam Games:**\n" + "\n".join(mine), ephemeral=True)


@bot.tree.command(name="revert", description="Delete all bot sale messages in the alert channel at once")
@app_commands.checks.has_permissions(manage_messages=True)
async def revert_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    deleted, failed = await revert_all_messages(reset_seen=True)
    await interaction.followup.send(
        f"Reverted **{deleted}** message(s) (failed: {failed}). Seen cache reset.",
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
            "**/revert** — Delete all bot sale messages in the alert channel at once *(Manage Messages)*\n"
            "**/help** — Show this command list"
        ),
        color=0x66C0F4,
    )
    embed.set_footer(text=f"Region: {COUNTRY} • Min Discount: {MIN_DISCOUNT}%+ • Auto-check every {CHECK_MINUTES:g}m")
    await interaction.response.send_message(embed=embed)


# ---------- CLI UI ----------
def print_cli_dashboard() -> None:
    now = datetime.now(timezone.utc)
    sale = active_sale(now)
    tracked = len(load_sent_records())
    watched_games = sum(1 for info in load_watchlist().values() if info.get("users"))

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

    line = "=" * 62
    print(f"\n{line}")
    print("  STEAM SALE BOT — CLI DASHBOARD")
    print(line)
    print(f"  Bot User       : {bot.user}")
    print(f"  Channel ID     : {CHANNEL_ID}")
    print(f"  Region / Min % : {COUNTRY} / {MIN_DISCOUNT}%+ (max {MAX_PER_CHECK}, every {CHECK_MINUTES:g}m)")
    print(f"  Seasonal Sale  : {sale['name'] if sale else 'None active'}")
    print(f"  Fetched Data   : {fetch_status}")
    if LAST_FETCH["titles"]:
        print("  Top Fetched    :")
        for t in LAST_FETCH["titles"]:
            print(f"    - {t}")
    print(f"  Tracked Msgs   : {tracked} | Watched Games: {watched_games}")
    print("-" * 62)
    print("  Commands: [s]tatus | [c]heck | [d]eals | [r]evert | [h]elp | [q]uit")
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

        cmd = raw.strip().lower()
        if not cmd:
            continue
        if cmd in ("s", "status"):
            print_cli_dashboard()
        elif cmd in ("c", "check"):
            print("Running Steam check, cleanup & post cycle...")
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
            print("Reverting all bot messages in the channel...")
            deleted, failed = await revert_all_messages(reset_seen=True)
            print(f"Done! Reverted {deleted} message(s) (failed: {failed}). Seen deals reset.")
        elif cmd in ("h", "help"):
            print(
                "Commands:\n"
                "  status (s) - Show bot, fetched data & watchlist dashboard\n"
                "  check  (c) - Run Steam fetch, expired cleanup, watchlist & post cycle now\n"
                "  deals  (d) - Fetch & preview current Steam deals in terminal\n"
                "  revert (r) - Instantly delete ALL bot messages in the channel & reset cache\n"
                "  quit   (q) - Stop the bot"
            )
        elif cmd in ("q", "quit", "exit"):
            print("Shutting down bot...")
            await bot.close()
            break
        else:
            print(f"Unknown command: {cmd!r}. Type 'help' for options.")


@bot.event
async def on_ready():
    log.info("Logged in as %s", bot.user)
    if not bot._commands_synced:
        try:
            if bot.guilds:
                for guild in bot.guilds:
                    bot.tree.copy_global_to(guild=guild)
                    synced = await bot.tree.sync(guild=guild)
                    log.info("Synced %d slash command(s) instantly to '%s'.", len(synced), guild.name)
                bot.tree.clear_commands(guild=None)
                await bot.tree.sync()
            else:
                synced = await bot.tree.sync()
                log.info("Synced %d global slash command(s).", len(synced))
            bot._commands_synced = True
        except Exception:
            log.exception("Failed to sync slash commands")
    if ENABLE_CLI and (bot._cli_task is None or bot._cli_task.done()):
        bot._cli_task = asyncio.create_task(cli_loop())


def reset_bot_client() -> SteamBot:
    """Create a fresh SteamBot client with all slash commands & events attached (for reconnecting)."""
    global bot
    old_commands = list(bot.tree.get_commands())
    new_bot = SteamBot()
    for cmd in old_commands:
        new_bot.tree.add_command(cmd)
    new_bot.event(on_ready)
    bot = new_bot
    return bot


if __name__ == "__main__":
    acquire_instance_lock()
    try:
        if os.getenv("DISABLE_WEB", "").strip().lower() in ("1", "true", "yes"):
            if not TOKEN or not CHANNEL_ID:
                print(f"Please set DISCORD_TOKEN and CHANNEL_ID in {ENV_FILE}, or run without DISABLE_WEB to configure in the browser.")
                sys.exit(1)
            bot.run(TOKEN)
        else:
            sys.modules["bot"] = sys.modules["__main__"]
            import web_app

            web_app.run_server()
    except Exception:
        log.exception("Bot stopped due to an error.")
        if sys.stdin and sys.stdin.isatty():
            input("\nPress Enter to close...")
        raise
