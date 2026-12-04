from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application import models as am
from copytradeaster.application.service import UserApplicationService
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.history.reader import Window
from copytradeaster.storage import episodes as ep_mod
from copytradeaster.storage import events as ev_mod
from copytradeaster.storage import history as hist_mod
from copytradeaster.storage import repositories as repos
from copytradeaster.storage.database import Database
from tests.conftest import FakeClock
from tests.support import FakeHistoryRuntime, make_fill
from tests.unit.history.conftest import DAY, commit_fills, project

NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
BASE_MS = int(NOW.timestamp() * 1000)
USER_ID, OTHER_ID = 7, 8
USER_ADDRESS, OTHER_ADDRESS = "0x" + "11" * 20, "0x" + "22" * 20
SCOPE = hist_mod.HistoryScope("h1", "testnet")
_STOP_A = {"side": "SELL", "stop_price": "61900", "close_position": True}
_STOP = {**_STOP_A, "reduce_only": False, "orig_qty": "0"}
_POS_A = {"qty": "0.012", "entry_price": "62400", "mark_price": "63433.3", "leverage": 10}


async def init_history_env(
    db: Database,
    account_id: str = "h1",
    *,
    include_other: bool = True,
    runtime: Any = None,
    clock: Any = ...,
    testnet_check: bool | None = True,
) -> tuple[Database, Any, UserApplicationService]:
    await repos.AccountRepo(db).upsert(account_id, "follower", account_id, USER_ADDRESS)
    await repos.TelegramUserRepo(db).upsert(USER_ID, 700, account_id=account_id)
    if include_other:
        await repos.AccountRepo(db).upsert("h2", "follower", "h2", OTHER_ADDRESS)
        await repos.TelegramUserRepo(db).upsert(OTHER_ID, 800, account_id="h2")
    settings = repos.SettingsRepo(db)
    policy = RiskPolicy(D("0.01"), 3, D("0.02"), enabled=True, allow_new_entries=True)
    await settings.upsert_policy(policy, account_id)
    await settings.set_flag("ready", "true")
    await settings.set_flag("allow_new_entries", "true")
    rt: Any = FakeHistoryRuntime(db, now=NOW) if runtime is None else runtime
    clk = FakeClock(NOW) if clock is ... else clock
    svc = UserApplicationService(rt, admin_ids=[100], clock=clk, testnet_check=testnet_check)
    return db, rt, svc


async def publish_episodes(
    db: Database, episodes: Any, scope: hist_mod.HistoryScope = SCOPE, symbol: str = "BTCUSDT"
) -> tuple[Any, ...]:
    repo = ep_mod.EpisodeRepository(db)
    refs = [await repo.reserve_ref(scope, symbol, e.position_side, e.public_ref) for e in episodes]
    paired = [dataclasses.replace(e, public_ref=r) for e, r in zip(episodes, refs, strict=True)]
    return await repo.publish(scope, symbol, paired, {r: 0 for r in refs})


async def record_event(
    db: Database, kind: str, key: str, ref: str | None = None, occurred: int = 1
) -> None:
    kw: dict[str, Any] = {
        "kind": kind,
        "trade_ref": ref,
        "occurred_at": occurred,
        "recorded_at": occurred + 1,
        "facts": {"symbol": "BTCUSDT"},
        "dedup_key": key,
    }
    await ev_mod.EventRepository(db).record(SCOPE, **kw)


def _position(symbol: str = "BTCUSDT", **ov: Any) -> dict[str, Any]:
    return {"symbol": symbol, "unrealized_profit": "12.40", "stop": _STOP, **_POS_A, **ov}


async def seed_episodes(db: Database, account_id: str = "h1") -> tuple[Any, ...]:
    rows = [
        make_fill(1, "BUY", "2", "100", "0", t=BASE_MS - 2 * DAY),
        make_fill(2, "SELL", "2", "140", "60", t=BASE_MS - 2 * DAY + 3_600_000),
        make_fill(3, "BUY", "1", "100", "0", t=BASE_MS - DAY),
        make_fill(4, "SELL", "1", "110", "5", t=BASE_MS - DAY + 3_600_000),
    ]
    return await publish_episodes(db, project(rows), hist_mod.HistoryScope(account_id, "testnet"))


@pytest.fixture
async def history_env(db: Database):
    return await init_history_env(db)


async def test_trades_lists_closed_newest_first_with_stable_cursor(history_env):
    db, _, svc = history_env
    older, newer = await seed_episodes(db)
    o_ref, n_ref = older.episode.public_ref, newer.episode.public_ref
    page = await svc.trades(USER_ID)
    assert [i.trade_ref for i in page.items] == [n_ref, o_ref]
    assert page.next_cursor is None and page.coverage_complete is False
    assert page.coverage_from is None and page.as_of == NOW
    item = page.items[0]
    assert item.symbol == "BTCUSDT" and item.quantity_asset == "BTC"
    assert item.side.value == "LONG" and item.state.value == "closed"
    assert item.executed_qty == "1" and item.realized_pnl_gross_usdt == "5"
    assert item.net_pnl_usdt is None and item.quality.value == "complete"
    first = await svc.trades(USER_ID, limit=1)
    assert [i.trade_ref for i in first.items] == [n_ref] and first.next_cursor is not None
    second = await svc.trades(USER_ID, limit=1, cursor=first.next_cursor)
    assert [i.trade_ref for i in second.items] == [o_ref] and second.next_cursor is None


async def test_trades_isolates_accounts(history_env):
    db, _, svc = history_env
    await seed_episodes(db, "h1")
    await seed_episodes(db, "h2")
    mine, theirs = await svc.trades(USER_ID), await svc.trades(OTHER_ID)
    assert len(mine.items) == 2 and len(theirs.items) == 2
    assert {i.trade_ref for i in mine.items}.isdisjoint({i.trade_ref for i in theirs.items})


async def test_trades_rejects_invalid_input(history_env):
    _, _, svc = history_env
    for bad in ({"period": "1y"}, {"cursor": "nope"}, {"limit": 0}, {"symbol": ""}):
        with pytest.raises(am.ValidationError):
            await svc.trades(USER_ID, **bad)
    with pytest.raises(am.AuthorizationError):
        await svc.trades(999)


async def test_trade_resolves_closed_with_breakdown(history_env):
    db, _, svc = history_env
    older, _ = await seed_episodes(db)
    detail = await svc.trade(USER_ID, older.episode.public_ref)
    assert detail.trade.state.value == "closed" and detail.revision == 1
    assert detail.position_side == "BOTH" and detail.result_state == "gross_only"
    assert (detail.entry_qty, detail.exit_qty, detail.trade.quantity_asset) == ("2", "2", "BTC")


async def test_trade_hides_foreign_and_missing_refs(history_env):
    db, _, svc = history_env
    older, _ = await seed_episodes(db)
    ref = older.episode.public_ref
    for uid, target in ((USER_ID, "missing-ref"), (USER_ID, f"{ref}-foreign"), (OTHER_ID, ref)):
        with pytest.raises(am.TradeUnavailableError):
            await svc.trade(uid, target)
    with pytest.raises(am.ValidationError):
        await svc.trade(USER_ID, "")


async def test_trade_events_returns_fills_and_event_page(history_env):
    db, _, svc = history_env
    older, _ = await seed_episodes(db)
    ref = older.episode.public_ref
    opened, closed = older.episode.opened_at or 0, older.episode.closed_at or BASE_MS
    rows = [make_fill(1, "BUY", "2", t=opened), make_fill(2, "SELL", "2", "140", "60", t=closed)]
    win = Window(max(opened - 3_600_000, 0), closed + 3_600_000)
    await commit_fills(
        hist_mod.HistoryRepository(db), SCOPE, rows, win, checked_at=closed + 3_600_001
    )
    await record_event(db, "POSITION_OPENED", "evt:open:test", ref, 1)
    await record_event(db, "POSITION_CLOSED", "evt:close:test", ref, 2)
    page = await svc.trade_events(USER_ID, ref)
    assert [f.trade_id for f in page.fills] == ["1", "2"] and page.next_cursor is None
    assert [e.kind for e in page.events] == ["POSITION_OPENED", "POSITION_CLOSED"]
    first = await svc.trade_events(USER_ID, ref, limit=1)
    assert [e.kind for e in first.events] == ["POSITION_OPENED"] and first.next_cursor is not None
    second = await svc.trade_events(USER_ID, ref, cursor=int(first.next_cursor), limit=1)
    assert [e.kind for e in second.events] == ["POSITION_CLOSED"] and second.next_cursor is None
    with pytest.raises(am.TradeUnavailableError):
        await svc.trade_events(USER_ID, "missing-ref")
    with pytest.raises(am.ValidationError):
        await svc.trade_events(USER_ID, ref, cursor=-1)


async def test_activity_feed_filters_and_reports_high_water(history_env):
    db, _, svc = history_env
    kinds = ["POSITION_OPENED", "PROTECTION_SET", "RISK_CHANGED", "COPY_PAUSED"]
    rev = list(reversed(kinds))
    for idx, kind in enumerate(kinds):
        await record_event(db, kind, f"evt:{idx}", occurred=idx)
    page = await svc.activity_feed(USER_ID)
    assert [i.kind for i in page.items] == rev
    assert (page.high_water, page.latest_seq, page.next_cursor, page.pending) == (4, 4, None, ())
    assert [i.kind for i in (await svc.activity_feed(USER_ID, filter="trade")).items] == rev[2:]
    sys_page = await svc.activity_feed(USER_ID, filter=am.ActivityFilter.SYSTEM)
    assert [i.kind for i in sys_page.items] == rev[:2]
    first = await svc.activity_feed(USER_ID, limit=2)
    assert first.next_cursor is not None and first.next_cursor.startswith("v1:")
    assert [i.kind for i in first.items] == rev[:2] and (first.high_water, first.latest_seq) == (
        4,
        4,
    )
    second = await svc.activity_feed(USER_ID, cursor=first.next_cursor, limit=2)
    assert [i.kind for i in second.items] == rev[2:]
    assert second.high_water == 4 and second.next_cursor is None
    with pytest.raises(am.ValidationError):
        await svc.activity_feed(USER_ID, filter="bogus")


async def test_activity_feed_reports_pending_operations(history_env):
    db, _, svc = history_env
    commands = repos.CommandRepo(db)
    for key, kind, sym, coid, status in (
        ("cmd-1", "PLACE_STOP", "BTCUSDT", "ct-1", "SUBMITTED"),
        ("cmd-2", "MARKET_CLOSE", "ETHUSDT", "ct-2", "UNKNOWN"),
    ):
        await commands.insert(key, "h1", None, kind, json.dumps({"symbol": sym}), 1, coid)
        await commands.set_status(key, status)
    page = await svc.activity_feed(USER_ID)
    assert [(i.symbol, i.operation, i.state) for i in page.pending] == [
        ("BTCUSDT", "protection", "pending"),
        ("ETHUSDT", "exit", "unknown"),
    ]
    assert all(i.age_seconds == 0 for i in page.pending)


async def test_dashboard_overview_reflects_fresh_snapshot(history_env):
    _, rt, svc = history_env
    p_b = _position(symbol="ETHUSDT", unrealized_profit="-2.40", stop=None)
    rt.snapshot = {"positions": {"a": _position(), "b": p_b}, "available_usdt": "1240"}
    rt.snapshot_at = NOW
    ov = (await svc.dashboard(USER_ID, refresh=False)).overview
    assert ov is not None and ov.open_count == 2 and ov.protected_count == 1
    assert ov.unrealized_pnl_usdt == "10" and ov.available_usdt == "1240"
    assert ov.freshness.value == "fresh" and ov.risk_coverage.value == "complete"


async def test_dashboard_overview_marks_stale_and_missing(history_env):
    _, rt, svc = history_env
    rt.snapshot = {"positions": {"a": _position()}, "available_usdt": "1240"}
    rt.snapshot_at = NOW - timedelta(seconds=3600)
    ov = (await svc.dashboard(USER_ID, refresh=False)).overview
    assert ov is not None and ov.freshness.value == "stale" and ov.risk_coverage.value == "partial"
    rt.snapshot, rt.snapshot_at = None, None
    assert (await svc.dashboard(USER_ID, refresh=False)).overview is None


async def test_snapshot_refresh_is_singleflight(history_env):
    _, rt, svc = history_env
    rt.release.clear()
    first, second = [asyncio.ensure_future(svc._snapshot("h1", refresh=True)) for _ in range(2)]
    for _ in range(20):
        await asyncio.sleep(0)
        if rt.refresh_calls:
            break
    assert rt.refresh_calls == 1
    rt.release.set()
    assert await first == await second and rt.refresh_calls == 1


async def test_quantity_assets_default_to_none_without_runtime_support(history_env):
    _, rt, svc = history_env
    rt.symbol_assets = None
    assert await svc._quantity_assets("h1", ["BTCUSDT"]) == {"BTCUSDT": None}
    assert await svc._quantity_assets("h1", []) == {}
