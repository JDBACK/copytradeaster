from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application.models import ValidationError
from copytradeaster.application.service import UserApplicationService
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo, TelegramUserRepo
from tests.support.fakes import FakeHistoryRuntime
from tests.unit.miniapp.conftest import miniapp_client, post_json

NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
USER_ID, OTHER_ID = 7, 8
SCOPE = HistoryScope("h1", "testnet")


async def _record(db: Database, scope: HistoryScope, kind: str, occurred_at: int, tag: str) -> None:
    await EventRepository(db).record(
        scope,
        kind=kind,
        occurred_at=occurred_at,
        recorded_at=occurred_at + 1,
        facts={"symbol": "BTCUSDT"},
        dedup_key=f"evt:{tag}",
    )


@pytest.fixture
async def feed_env(db: Database) -> Any:
    await AccountRepo(db).upsert("h1", "follower", "h1", "0x" + "11" * 20)
    await AccountRepo(db).upsert("h2", "follower", "h2", "0x" + "22" * 20)
    await TelegramUserRepo(db).upsert(USER_ID, 700, account_id="h1")
    await TelegramUserRepo(db).upsert(OTHER_ID, 800, account_id="h2")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 3, D("0.02"), enabled=True, allow_new_entries=True), "h1"
    )
    await SettingsRepo(db).set_flag("ready", "true")
    await SettingsRepo(db).set_flag("allow_new_entries", "true")
    svc = UserApplicationService(
        FakeHistoryRuntime(db, now=NOW), admin_ids=[100], clock=lambda: NOW, testnet_check=True
    )
    async with miniapp_client(app_double=svc) as test_client:
        yield db, svc, test_client


async def test_feed_first_page_pins_high_water_newest_first(feed_env: Any) -> None:
    db, service, _ = feed_env
    for i, kind in enumerate(["POSITION_OPENED", "PROTECTION_SET", "RISK_CHANGED"]):
        await _record(db, SCOPE, kind, i, f"pin:{i}")
    page = await service.activity_feed(USER_ID, limit=2)
    assert [i.kind for i in page.items] == ["RISK_CHANGED", "PROTECTION_SET"]
    assert (page.high_water, page.latest_seq) == (3, 3)
    assert page.next_cursor is not None and page.next_cursor.startswith("v1:")
    empty = await service.activity_feed(OTHER_ID)
    assert (empty.items, empty.high_water, empty.latest_seq, empty.next_cursor) == ((), 0, 0, None)


async def test_feed_second_page_excludes_between_inserts(feed_env: Any) -> None:
    db, service, _ = feed_env
    for i, kind in enumerate(["POSITION_OPENED", "PROTECTION_SET", "RISK_CHANGED", "COPY_PAUSED"]):
        await _record(db, SCOPE, kind, i, f"stable:{i}")
    first = await service.activity_feed(USER_ID, limit=2)
    assert [i.kind for i in first.items] == ["COPY_PAUSED", "RISK_CHANGED"]
    await _record(db, SCOPE, "POSITION_OPENED", 10, "stable:new1")
    await _record(db, SCOPE, "COPY_RESUMED", 11, "stable:new2")
    second = await service.activity_feed(USER_ID, cursor=first.next_cursor, limit=2)
    assert [i.kind for i in second.items] == ["PROTECTION_SET", "POSITION_OPENED"]
    assert (first.high_water, second.high_water, second.latest_seq, second.next_cursor) == (
        4,
        4,
        6,
        None,
    )


async def test_feed_late_backfill_invisible_until_refresh(feed_env: Any) -> None:
    db, service, _ = feed_env
    await _record(db, SCOPE, "POSITION_OPENED", 10, "backfill:old")
    await _record(db, SCOPE, "COPY_PAUSED", 30, "backfill:new")
    first = await service.activity_feed(USER_ID, limit=1)
    assert [i.kind for i in first.items] == ["COPY_PAUSED"]
    await _record(db, SCOPE, "RISK_CHANGED", 20, "backfill:late")
    second = await service.activity_feed(USER_ID, cursor=first.next_cursor, limit=2)
    assert [i.kind for i in second.items] == ["POSITION_OPENED"]
    assert (second.high_water, second.latest_seq) == (2, 3)
    fresh = await service.activity_feed(USER_ID, limit=10)
    assert [i.kind for i in fresh.items] == ["COPY_PAUSED", "RISK_CHANGED", "POSITION_OPENED"]
    assert (fresh.high_water, fresh.latest_seq) == (3, 3)


async def test_feed_legacy_bare_int_is_first_page(feed_env: Any) -> None:
    db, service, _ = feed_env
    for i, kind in enumerate(["POSITION_OPENED", "COPY_PAUSED"]):
        await _record(db, SCOPE, kind, i, f"legacy:{i}")
    for legacy in (0, 1, None, "1"):
        page = await service.activity_feed(USER_ID, cursor=legacy, limit=10)
        assert [i.kind for i in page.items] == ["COPY_PAUSED", "POSITION_OPENED"]
        assert (page.high_water, page.latest_seq) == (2, 2)


@pytest.mark.parametrize("bad", ["bogus", "7x", "v1:", "v1:!!!", "v2:abc", "", 1.5, True, -1])
async def test_feed_invalid_cursor_fails_closed(feed_env: Any, bad: Any) -> None:
    with pytest.raises(ValidationError):
        await feed_env[1].activity_feed(USER_ID, cursor=bad)


async def test_feed_tampered_cursor_fails_closed(feed_env: Any) -> None:
    db, service, _ = feed_env
    for i, kind in enumerate(["POSITION_OPENED", "COPY_PAUSED"]):
        await _record(db, SCOPE, kind, i, f"tamper:{i}")
    first = await service.activity_feed(USER_ID, limit=1)
    assert first.next_cursor is not None
    tampered = first.next_cursor[:-1] + ("A" if not first.next_cursor.endswith("A") else "B")
    for uid, kw in (
        (USER_ID, {"cursor": tampered}),
        (USER_ID, {"cursor": first.next_cursor, "filter": "trade"}),
        (OTHER_ID, {"cursor": first.next_cursor}),
    ):
        with pytest.raises(ValidationError):
            await service.activity_feed(uid, **kw)


async def test_feed_repository_validates_page_bounds(feed_env: Any) -> None:
    events = EventRepository(feed_env[0])
    for kw in (
        {"high_water": -1},
        {"high_water": 5, "last_occurred_at": 1, "last_seq": 9},
        {"last_occurred_at": 1, "last_seq": None},
        {"kinds": ["NOPE"]},
    ):
        with pytest.raises(ValueError):
            await events.list_feed_page(SCOPE, **kw)


async def test_feed_http_round_trip_pins_snapshot(feed_env: Any) -> None:
    db, _, c = feed_env
    for i, kind in enumerate(["POSITION_OPENED", "PROTECTION_SET", "RISK_CHANGED", "COPY_PAUSED"]):
        await _record(db, SCOPE, kind, i, f"http:{i}")
    st, body = await post_json(c, "activity/feed", {"limit": 2}, user_id=USER_ID)
    assert st == 200 and [i["kind"] for i in body["items"]] == ["COPY_PAUSED", "RISK_CHANGED"]
    assert (body["high_water"], body["latest_seq"]) == (4, 4)
    cursor = body["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("v1:")

    await _record(db, SCOPE, "POSITION_OPENED", 10, "http:new1")
    await _record(db, SCOPE, "COPY_RESUMED", 11, "http:new2")
    st, body = await post_json(c, "activity/feed", {"cursor": cursor, "limit": 2}, user_id=USER_ID)
    assert st == 200 and [i["kind"] for i in body["items"]] == ["PROTECTION_SET", "POSITION_OPENED"]
    assert (body["high_water"], body["latest_seq"], body["next_cursor"]) == (4, 6, None)

    st, body = await post_json(c, "activity/feed", {"limit": 2}, user_id=USER_ID)
    assert st == 200 and body["high_water"] == 6
    assert [i["kind"] for i in body["items"]] == ["COPY_RESUMED", "POSITION_OPENED"]


async def test_feed_http_invalid_cursor_is_400(feed_env: Any) -> None:
    db, _, c = feed_env
    await _record(db, SCOPE, "POSITION_OPENED", 0, "http:bad:0")
    await _record(db, SCOPE, "COPY_PAUSED", 1, "http:bad:1")
    st, body = await post_json(c, "activity/feed", {"limit": 1}, user_id=USER_ID)
    assert st == 200
    cursor = body["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("v1:")
    tampered = cursor[:-1] + ("A" if not cursor.endswith("A") else "B")
    for bad in ("bogus", "7x", "v1:!!!", tampered, "v2:abc"):
        st, err = await post_json(c, "activity/feed", {"cursor": bad}, user_id=USER_ID)
        assert st == 400 and err["error"] == "invalid_input"
    assert (
        await post_json(c, "activity/feed", {"cursor": cursor, "filter": "trade"}, user_id=USER_ID)
    )[0] == 400
    for legacy in (0, 2, "0"):
        assert (await post_json(c, "activity/feed", {"cursor": legacy}, user_id=USER_ID))[0] == 200


async def test_feed_concurrent_sibling_scope_stays_isolated(feed_env: Any) -> None:
    db, service, _ = feed_env
    await asyncio.gather(
        _record(db, SCOPE, "POSITION_OPENED", 0, "iso:h1"),
        _record(db, HistoryScope("h2", "testnet"), "COPY_PAUSED", 0, "iso:h2"),
    )
    assert [i.kind for i in (await service.activity_feed(USER_ID)).items] == ["POSITION_OPENED"]
    assert [i.kind for i in (await service.activity_feed(OTHER_ID)).items] == ["COPY_PAUSED"]
