import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

import bot
import web_app


@pytest.fixture
def isolated_data_dir(tmp_path, monkeypatch):
    """Redirect all bot state files into an isolated temporary directory."""
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    monkeypatch.setattr(bot, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(bot, "SEEN_FILE", tmp_path / "seen_deals.json")
    monkeypatch.setattr(bot, "SENT_FILE", tmp_path / "sent_messages.json")
    monkeypatch.setattr(bot, "WATCHLIST_FILE", tmp_path / "watchlist.json")
    monkeypatch.setattr(bot, "CHANNEL_CONFIG_FILE", tmp_path / "channel_settings.json")
    monkeypatch.setattr(bot, "SALES_FILE", tmp_path / "sales.json")
    monkeypatch.setattr(bot, "DEFAULT_SALES_FILE", tmp_path / "default_sales.json")
    # Save default globals & restore after test
    monkeypatch.setattr(bot, "CHANNEL_IDS", [111, 222])
    monkeypatch.setattr(bot, "CHANNEL_ID", 111)
    monkeypatch.setattr(bot, "COUNTRY", "PH")
    monkeypatch.setattr(bot, "MIN_DISCOUNT", 50)
    monkeypatch.setattr(bot, "MIN_REVIEWS", 0)
    monkeypatch.setattr(bot, "MIN_REVIEW_PERCENT", 0)
    monkeypatch.setattr(bot, "MAX_PRICE", 0.0)
    monkeypatch.setattr(bot, "EXCLUDE_NSFW", False)
    monkeypatch.setattr(bot, "FREE_ROLE_ID", "")
    monkeypatch.setattr(bot, "SALE_ROLE_ID", "")
    monkeypatch.setattr(bot, "DEAL_ROLE_ID", "")
    monkeypatch.setattr(bot, "ITAD_API_KEY", "")
    return tmp_path


# ---------- 1. Core helpers, dedupe, and expiry ----------
def test_parse_iso_utc_and_format_duration():
    dt = bot.parse_iso_utc("2026-12-17T18:00:00")
    assert dt.tzinfo == timezone.utc
    assert bot.format_duration(timedelta(days=2, hours=3, minutes=45)) == "2d 3h"
    assert bot.format_duration(timedelta(hours=4, minutes=12)) == "4h 12m"
    assert bot.format_duration(timedelta(seconds=30)) == "<1m"
    assert bot.format_duration(timedelta(seconds=-5)) == "Ended"


def test_deal_seen_key_and_prune_seen(isolated_data_dir):
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    bot.save_sales([
        {
            "id": "past-sale",
            "name": "Past Sale",
            "start": "2026-11-01T00:00:00+00:00",
            "end": "2026-11-10T00:00:00+00:00",
        },
        {
            "id": "active-sale",
            "name": "Active Sale",
            "start": "2026-12-17T00:00:00+00:00",
            "end": "2027-01-04T00:00:00+00:00",
        },
    ])
    yesterday_day = int((now - timedelta(days=2)).timestamp()) // 86400
    future_day = int((now + timedelta(days=2)).timestamp()) // 86400

    seen = {
        f"deal:0:10:{yesterday_day}",
        f"ch:111:deal:0:11:{yesterday_day}",
        f"ch:111:deal:0:12:{future_day}",
        f"dm:999:watch:570:{yesterday_day}",
        f"dm:999:watch:571:{future_day}",
        "ch:111:past-sale:announced",
        "ch:111:active-sale:announced",
    }
    pruned = bot.prune_seen(seen, now)
    assert pruned == 4
    assert f"ch:111:deal:0:12:{future_day}" in seen
    assert f"dm:999:watch:571:{future_day}" in seen
    assert "ch:111:active-sale:announced" in seen


def test_embed_expiration_and_sale_alert_detection():
    created = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    item = {
        "id": 1091500,
        "type": 0,
        "name": "Cyberpunk 2077",
        "discounted": True,
        "discount_percent": 60,
        "original_price": 259900,
        "final_price": 103960,
        "currency": "PHP",
        "discount_expiration": 1800000000,
        "review_count": 650000,
        "review_percent": 85,
        "review_label": "Very Positive",
        "is_all_time_low": True,
    }
    emb = bot.deal_embed(item, now=created)
    assert bot._is_sale_alert_embed(emb) is True
    assert bot._embed_expiration_ts(emb, created) == 1800000000
    assert "steamdb.info/app/1091500/" in emb.description
    assert "All-Time Low" in emb.description
    assert "Very Positive" in emb.description
    assert emb.color.value == 0xF5B700

    # Fallback expiry when no explicit end time is in embed
    undated = discord.Embed(title="No date", description="**-50% off**")
    undated.set_footer(text="Steam Sale Alert")
    assert bot._embed_expiration_ts(undated, created) == int(created.timestamp()) + bot.EXPIRE_FALLBACK_HOURS * 3600


# ---------- 2. Free-to-Keep & Quality Filtering ----------
def test_free_to_keep_and_quality_filters():
    deals = [
        {
            "id": 1,
            "type": 0,
            "name": "Free Giveaway Indie",
            "discounted": True,
            "discount_percent": 100,
            "original_price": 499,
            "final_price": 0,
            "review_count": 5,
            "review_percent": 50,
            "is_nsfw": False,
        },
        {
            "id": 2,
            "type": 0,
            "name": "Shovelware Game",
            "discounted": True,
            "discount_percent": 90,
            "original_price": 500,
            "final_price": 50,
            "review_count": 3,
            "review_percent": 40,
            "is_nsfw": False,
        },
        {
            "id": 3,
            "type": 0,
            "name": "Great RPG",
            "discounted": True,
            "discount_percent": 65,
            "original_price": 200000,
            "final_price": 70000,
            "review_count": 5000,
            "review_percent": 94,
            "is_nsfw": False,
        },
        {
            "id": 4,
            "type": 0,
            "name": "Adult Title",
            "discounted": True,
            "discount_percent": 80,
            "original_price": 10000,
            "final_price": 2000,
            "review_count": 1200,
            "review_percent": 91,
            "is_nsfw": True,
        },
    ]
    assert bot.is_free_to_keep(deals[0]) is True
    assert bot.is_free_to_keep(deals[1]) is False

    # Free-to-keep bypasses review/price caps, shovelware & NSFW are filtered out
    res = bot.filter_deals(
        deals,
        min_discount=50,
        min_reviews=100,
        min_review_percent=75,
        max_price=800.0,
        exclude_nsfw=True,
    )
    ids = [d["id"] for d in res]
    assert ids == [1, 3]

    # Free-to-keep embed styling
    free_emb = bot.deal_embed(deals[0])
    assert "FREE TO KEEP" in free_emb.title
    assert "FREE TO KEEP!" in free_emb.description
    assert free_emb.color.value == 0x3ECF8E


# ---------- 3. Watchlist Migration, Guild Scoping, Thresholds & DM ----------
def test_watchlist_legacy_migration_and_thresholds(isolated_data_dir):
    # Write legacy format using "users"
    bot.WATCHLIST_FILE.write_text(
        json.dumps({"570": {"name": "Dota 2", "users": [1001, 1002]}}),
        encoding="utf-8",
    )
    loaded = bot.load_watchlist()
    assert len(loaded["570"]["watchers"]) == 2
    assert loaded["570"]["watchers"][0]["user_id"] == 1001
    assert loaded["570"]["watchers"][0]["dm"] is False

    # Add rich watcher with min_discount, max_price, dm
    is_new, w = bot.add_watcher(
        1091500, "Cyberpunk 2077", 2001, guild_id=900, min_discount=50, max_price=1200.0, dm=True
    )
    assert is_new is True
    assert bot.watcher_matches_price(w, discount_percent=40, final_cents=100000) is False
    assert bot.watcher_matches_price(w, discount_percent=50, final_cents=150000) is False
    assert bot.watcher_matches_price(w, discount_percent=50, final_cents=110000) is True

    # Updating existing entry for same (user, guild) returns is_new=False
    is_new2, w2 = bot.add_watcher(
        1091500, "Cyberpunk 2077", 2001, guild_id=900, min_discount=60, max_price=900.0, dm=False
    )
    assert is_new2 is False
    assert w2["min_discount"] == 60
    assert w2["dm"] is False

    # Guild isolation in get_user_watchlist
    bot.add_watcher(730, "Counter-Strike", 2001, guild_id=901, dm=False)
    g900_items = bot.get_user_watchlist(2001, guild_id=900)
    assert [i["appid"] for i in g900_items] == ["1091500"]

    # Remove watcher
    assert bot.remove_watcher("Cyberpunk", 2001, guild_id=900) == "Cyberpunk 2077"
    assert bot.get_user_watchlist(2001, guild_id=900) == []


def test_check_watchlist_guild_isolation_and_dm(isolated_data_dir):
    # User A watches in Guild 1; User B watches via DM
    bot.add_watcher(1091500, "Cyberpunk 2077", 1111, guild_id=1, min_discount=50, dm=False)
    bot.add_watcher(1091500, "Cyberpunk 2077", 2222, guild_id=2, min_discount=50, dm=True)

    ch_g1 = SimpleNamespace(id=101, name="deals-g1", guild=SimpleNamespace(id=1, name="Guild 1", get_member=lambda _: None))
    ch_g2 = SimpleNamespace(id=202, name="deals-g2", guild=SimpleNamespace(id=2, name="Guild 2", get_member=lambda _: None))

    sent_channels = []
    sent_dms = []

    async def fake_safe_send(ch, *, content=None, embeds=None, expires_at=None):
        sent_channels.append((ch.id, content))
        return SimpleNamespace(id=999)

    fake_user = SimpleNamespace(send=AsyncMock(side_effect=lambda **kw: sent_dms.append(kw)))
    fake_prices = {
        "1091500": {
            "discount_percent": 60,
            "currency": "PHP",
            "initial": 259900,
            "final": 103960,
            "initial_formatted": "PHP 2,599.00",
            "final_formatted": "PHP 1,039.60",
        }
    }

    seen = set()
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

    async def run():
        with (
            patch.object(bot, "fetch_watchlist_prices", AsyncMock(return_value=fake_prices)),
            patch.object(bot, "safe_send", side_effect=fake_safe_send),
            patch.object(bot.bot, "get_user", return_value=fake_user),
        ):
            await bot.check_watchlist([ch_g1, ch_g2], seen, {}, None, now)

    asyncio.run(run())
    # Only Guild 1 channel should be pinged for user 1111; Guild 2 must NOT be leaked to!
    assert len(sent_channels) == 1
    assert sent_channels[0][0] == 101
    assert "<@1111>" in sent_channels[0][1]
    assert "<@2222>" not in sent_channels[0][1]
    # User 2222 received a DM
    assert len(sent_dms) == 1
    assert any(k.startswith("dm:2222:watch:1091500:") for k in seen)


# ---------- 4. Per-Channel Settings & Scoped Revert ----------
def test_per_channel_effective_config(isolated_data_dir):
    bot.save_channel_settings({
        "111": {"country": "US", "min_discount": 75, "min_reviews": 250, "free_role_id": "999888777"}
    })
    cfg_111 = bot.get_effective_channel_config(111)
    cfg_222 = bot.get_effective_channel_config(222)
    assert cfg_111["country"] == "US"
    assert cfg_111["min_discount"] == 75
    assert cfg_111["min_reviews"] == 250
    assert cfg_111["free_role_id"] == "999888777"
    assert cfg_222["country"] == "PH"
    assert cfg_222["min_discount"] == 50


def test_scoped_revert_preserves_other_channels(isolated_data_dir):
    bot.save_sent_records([
        {"id": 1001, "channel_id": 111, "expires_at": None},
        {"id": 2002, "channel_id": 222, "expires_at": None},
    ])
    bot.save_seen({
        "ch:111:deal:0:10:20000",
        "ch:222:deal:0:10:20000",
        "dm:555:watch:10:20000",
    })

    async def fake_resolve(cid):
        class FakeChan:
            def __init__(self, cid):
                self.id = cid
            def get_partial_message(self, mid):
                return SimpleNamespace(id=mid, created_at=datetime.now(timezone.utc))
            async def history(self, limit=100):
                if False:
                    yield None
        return FakeChan(cid)

    async def run():
        with (
            patch.object(bot, "_resolve_channel", side_effect=fake_resolve),
            patch.object(bot, "_delete_message_objects", AsyncMock(return_value=(1, 0))),
        ):
            return await bot.revert_all_messages(reset_seen=True, channel_ids=[111])

    deleted, failed = asyncio.run(run())
    assert deleted == 1
    assert failed == 0
    # Channel 222 records & seen keys must still be intact!
    recs = bot.load_sent_records()
    assert [r["id"] for r in recs] == [2002]
    seen_after = bot.load_seen()
    assert "ch:111:deal:0:10:20000" not in seen_after
    assert "ch:222:deal:0:10:20000" in seen_after
    assert "dm:555:watch:10:20000" in seen_after


# ---------- 5. DealsPaginatorView on_timeout edits message ----------
def test_paginator_timeout_edits_message():
    async def run():
        view = bot.DealsPaginatorView([{"id": 1, "name": "Test", "discount_percent": 50}], None, datetime.now(timezone.utc))
        fake_msg = SimpleNamespace(edit=AsyncMock())
        view.message = fake_msg
        await view.on_timeout()
        fake_msg.edit.assert_awaited_once_with(view=view)
        assert all(c.disabled for c in view.children if isinstance(c, discord.ui.Button))

    asyncio.run(run())


# ---------- 6. Web App OAuth2, Session Signing, Lock Guard & CRUD APIs ----------
def test_web_app_auth_and_crud_apis(isolated_data_dir, monkeypatch):
    monkeypatch.setattr(web_app, "DISCORD_CLIENT_ID", "123456789012345678")
    monkeypatch.setattr(web_app, "DISCORD_CLIENT_SECRET", "super_secret_oauth_value")
    monkeypatch.setattr(web_app, "ALLOWED_DISCORD_IDS", {"424242"})
    monkeypatch.setattr(web_app, "SESSION_SECRET", "test-session-secret-key")
    monkeypatch.setattr(web_app, "AUTO_START_BOT", False)
    monkeypatch.setenv("OPEN_BROWSER", "false")

    valid_cookie = web_app._sign_session({
        "id": "424242",
        "username": "Owner",
        "avatar_url": "",
        "exp": int(time.time()) + 3600,
    })

    async def run():
        app = web_app.create_app()
        async with TestClient(TestServer(app)) as client:
            # 1) Unauthenticated request to protected API is blocked, while public favicon is served
            r = await client.get("/api/sales")
            assert r.status == 401
            r_fav = await client.get("/favicon.png")
            assert r_fav.status == 200
            r_ico = await client.get("/favicon.ico")
            assert r_ico.status == 200

            # 2) OAuth login uses minimal scope='identify' and sets Secure cookie over HTTPS
            r_login = await client.get(
                "/auth/login",
                headers={"X-Forwarded-Proto": "https"},
                allow_redirects=False,
            )
            assert r_login.status == 302
            loc = r_login.headers["Location"]
            assert "scope=identify" in loc
            assert "guilds" not in loc
            assert "Secure" in r_login.headers.get("Set-Cookie", "")

            cookies = {web_app.SESSION_COOKIE: valid_cookie}

            # 3) Sales Calendar CRUD
            r_add = await client.post(
                "/api/sales",
                cookies=cookies,
                json={
                    "name": "Test Autumn Sale",
                    "start": "2027-11-20T18:00:00+00:00",
                    "end": "2027-11-27T18:00:00+00:00",
                },
            )
            assert r_add.status == 200
            d_add = await r_add.json()
            assert d_add["ok"] is True

            r_list = await client.get("/api/sales", cookies=cookies)
            d_list = await r_list.json()
            assert len(d_list["sales"]) == 1
            sid = d_list["sales"][0]["id"]

            r_del = await client.delete(f"/api/sales/{sid}", cookies=cookies)
            assert r_del.status == 200
            assert (await r_del.json())["sales"] == []

            # 4) Watchlist Add & Delete via Web API
            with patch.object(bot, "search_steam_game", AsyncMock(return_value={"id": 1091500, "name": "Cyberpunk 2077"})):
                r_w = await client.post(
                    "/api/watchlist",
                    cookies=cookies,
                    json={"query": "Cyberpunk 2077", "min_discount": 60, "max_price": 1000, "dm": True},
                )
                assert r_w.status == 200
                dw = await r_w.json()
                assert dw["ok"] is True
                assert dw["watcher"]["min_discount"] == 60
                assert dw["watcher"]["dm"] is True

            r_wd = await client.delete("/api/watchlist/1091500", cookies=cookies)
            assert r_wd.status == 200
            assert bot.load_watchlist() == {}

            # 5) Per-Channel Settings API
            r_cs = await client.post(
                "/api/channels/111/settings",
                cookies=cookies,
                json={"country": "US", "min_discount": 70, "free_role_id": "555666777"},
            )
            assert r_cs.status == 200
            dcs = await r_cs.json()
            assert dcs["effective"]["country"] == "US"
            assert dcs["effective"]["free_role_id"] == "555666777"

            # 6) Check-now lock guard returns 409 when a cycle is already running
            with (
                patch.object(bot.bot, "is_ready", return_value=True),
                patch.object(bot, "is_check_running", return_value=True),
            ):
                r_chk = await client.post("/api/actions/check", cookies=cookies)
                assert r_chk.status == 409

    asyncio.run(run())


# ---------- 7. Cycle Orchestration: Free-to-Keep, Role Pings, Presence & Watchlist Paginator ----------
def test_check_sales_cycle_free_priority_role_pings_and_presence(isolated_data_dir):
    bot.save_sales([
        {
            "id": "winter-test",
            "name": "Steam Winter Sale Test",
            "start": "2020-01-01T00:00:00+00:00",
            "end": "2035-01-01T00:00:00+00:00",
        }
    ])
    bot.save_channel_settings({
        "111": {
            "country": "US",
            "min_discount": 50,
            "free_role_id": "10001",
            "sale_role_id": "10002",
            "deal_role_id": "10003",
        }
    })
    bot.CHANNEL_IDS = [111]

    ch1 = SimpleNamespace(id=111, name="deals", guild=SimpleNamespace(id=1, name="Test Guild"))
    sent_payloads = []
    presence_calls = []

    async def fake_safe_send(ch, *, content=None, embeds=None, expires_at=None):
        sent_payloads.append({"channel_id": ch.id, "content": content, "embeds": embeds or []})
        return SimpleNamespace(id=500 + len(sent_payloads))

    sample_deals = [
        {
            "id": 9001,
            "type": 0,
            "name": "Free Epic Game",
            "discounted": True,
            "discount_percent": 100,
            "original_price": 1999,
            "final_price": 0,
            "currency": "US",
            "_tag": "🎁 FREE TO KEEP",
            "review_count": 200,
            "review_percent": 90,
            "review_label": "Very Positive",
        },
        {
            "id": 9002,
            "type": 0,
            "name": "Discounted RPG",
            "discounted": True,
            "discount_percent": 75,
            "original_price": 5999,
            "final_price": 1499,
            "currency": "US",
            "review_count": 5000,
            "review_percent": 95,
            "review_label": "Overwhelmingly Positive",
        },
    ]

    async def run():
        with (
            patch.object(bot, "_resolve_channel", AsyncMock(return_value=ch1)),
            patch.object(bot, "cleanup_expired_messages", AsyncMock(return_value=0)),
            patch.object(bot, "fetch_deals", AsyncMock(return_value=sample_deals)),
            patch.object(bot, "safe_send", side_effect=fake_safe_send),
            patch.object(bot.bot, "is_ready", return_value=True),
            patch.object(bot.bot, "is_closed", return_value=False),
            patch.object(bot.bot, "change_presence", AsyncMock(side_effect=lambda **kw: presence_calls.append(kw))),
        ):
            await bot._run_check_sales_cycle()

    asyncio.run(run())
    # Expect 3 messages: seasonal sale banner, priority free-to-keep alert, regular deal alert
    assert len(sent_payloads) == 3
    assert sent_payloads[0]["content"] == "<@&10002>"
    assert "Steam Winter Sale Test" in sent_payloads[0]["embeds"][0].title
    assert "<@&10001>" in sent_payloads[1]["content"]
    assert "FREE TO KEEP" in sent_payloads[1]["embeds"][0].title
    assert sent_payloads[2]["content"] == "<@&10003>"
    assert "Discounted RPG" in sent_payloads[2]["embeds"][0].title
    # Presence updated with live seasonal sale name
    assert len(presence_calls) == 1
    assert "Steam Winter Sale Test" in presence_calls[0]["activity"].name


def test_watchlist_paginator_long_list_and_itad_low():
    entries = [
        {"appid": str(1000 + i), "name": f"Steam Game Number {i}", "min_discount": 50, "max_price": 999.0, "dm": i % 2 == 0}
        for i in range(30)
    ]

    async def run():
        view = bot.WatchlistPaginatorView(entries, per_page=10)
        assert view.total_pages == 3
        emb = view.current_embed()
        assert len(emb.description) < 2000
        fake_msg = SimpleNamespace(edit=AsyncMock())
        view.message = fake_msg
        await view.on_timeout()
        fake_msg.edit.assert_awaited_once_with(view=view)

    asyncio.run(run())

    deals = [{"id": 1091500, "type": 0, "final_price": 999, "discount_percent": 75}]
    bot._apply_itad_info(deals, {1091500: {"amount_cents": 1200, "currency": "USD", "cut": 70}})
    assert deals[0]["is_all_time_low"] is True

