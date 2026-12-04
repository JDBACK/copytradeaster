from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application import models as am
from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed, TradeResolutionDTO
from copytradeaster.history.reader import Window
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.history import HistoryRepository
from tests.unit.application import test_history_contracts as hc
from tests.unit.history.conftest import commit_fills, fill, project


@pytest.fixture
async def c2_env(db: Database):
    _, _, svc = await hc.init_history_env(db, include_other=False)
    return db, svc


def _two_trades(b: int, p: str = "110", pnl: str = "10") -> list[Any]:
    return [
        x for i in (0, 2) for x in (fill(b + i, "BUY", "1"), fill(b + i + 1, "SELL", "1", p, pnl))
    ]


async def _seed(
    db: Database, rows: list[Any], seeds: Any = None, *, commit: bool = True
) -> tuple[Any, ...]:
    stored = await hc.publish_episodes(db, project(rows, seeds), hc.SCOPE)
    if commit:
        win = Window(min(r.time for r in rows), max(r.time for r in rows))
        await commit_fills(HistoryRepository(db), hc.SCOPE, rows, win, checked_at=win.end + 1)
    return stored


async def test_hedge_overlap_returns_only_own_leg_with_roles(c2_env):
    db, svc = c2_env
    rows = [
        fill(101, "BUY", "2", leg="LONG"),
        fill(102, "SELL", "3", leg="SHORT"),
        fill(103, "SELL", "2", "140", "60", leg="LONG"),
    ]
    seeds = {PosSide.LONG: PositionSeed(D(0)), PosSide.SHORT: PositionSeed(D(0))}
    s_long, s_short = sorted(await _seed(db, rows, seeds), key=lambda s: s.episode.direction)
    assert (s_long.episode.direction, s_short.episode.direction) == ("long", "short")
    lp = await svc.trade_events(hc.USER_ID, s_long.episode.public_ref)
    sp = await svc.trade_events(hc.USER_ID, s_short.episode.public_ref)
    assert [(i.trade_id, i.role) for i in lp.fills] == [("101", "entry"), ("103", "exit")]
    assert [(i.trade_id, i.role) for i in sp.fills] == [("102", "entry")]
    assert all(i.position_side == "LONG" for i in lp.fills)
    assert all(i.position_side == "SHORT" for i in sp.fills)
    assert lp.fills[0].quantity == "2" and lp.fills[0].allocated_quantity == "2"


async def test_shared_flip_fill_splits_and_sums_to_source(c2_env):
    db, svc = c2_env
    s_long, s_short = await _seed(db, [fill(201, "BUY", "2"), fill(202, "SELL", "3", "110", "20")])
    lp = await svc.trade_events(hc.USER_ID, s_long.episode.public_ref)
    sp = await svc.trade_events(hc.USER_ID, s_short.episode.public_ref)
    fl = next(i for i in lp.fills if i.trade_id == "202")
    fs = next(i for i in sp.fills if i.trade_id == "202")
    assert fl.quantity == "3" and fl.allocated_quantity == "2" and fl.allocated_realized_pnl == "20"
    assert fs.quantity == "3" and fs.allocated_quantity == "1" and fs.allocated_realized_pnl == "0"
    assert D(fl.allocated_quantity) + D(fs.allocated_quantity) == D("3")


async def test_alias_and_canonical_share_family_events(c2_env):
    db, svc = c2_env
    target, alias = [s.episode.public_ref for s in await _seed(db, _two_trades(301))]
    await EpisodeRepository(db).merge_ref(hc.SCOPE, alias, target)
    await hc.record_event(db, "POSITION_OPENED", "evt:target", target)
    await hc.record_event(db, "POSITION_OPENED", "evt:alias", alias)
    via_t = await svc.trade_events(hc.USER_ID, target)
    via_a = await svc.trade_events(hc.USER_ID, alias)
    assert [i.event_ref for i in via_t.events] == [i.event_ref for i in via_a.events]
    assert len(via_t.events) == 2 and (await svc.trade(hc.USER_ID, alias)).trade.trade_ref == target


async def test_revision_change_mid_paging_returns_history_page_changed(c2_env):
    db, svc = c2_env
    (stored,) = await _seed(db, [fill(401, "BUY", "1"), fill(402, "BUY", "1")])
    ref = stored.episode.public_ref
    first = await svc.trade_events(hc.USER_ID, ref, fills_limit=1, events_limit=50)
    assert len(first.fills) == 1 and first.fills_cursor is not None
    assert first.next_fills_cursor == first.fills_cursor
    changed = replace(stored.episode, source="external")
    await EpisodeRepository(db).publish(hc.SCOPE, "BTCUSDT", [changed], {ref: 1})
    with pytest.raises(am.HistoryPageChangedError) as exc_info:
        await svc.trade_events(hc.USER_ID, ref, fills_cursor=first.fills_cursor)
    assert exc_info.value.public_code == "history_page_changed"


async def test_legacy_cursor_pages_events_only(c2_env):
    db, svc = c2_env
    (stored,) = await _seed(db, [fill(501, "BUY", "2"), fill(502, "SELL", "2", "140", "60")])
    ref = stored.episode.public_ref
    await hc.record_event(db, "POSITION_OPENED", "evt:first", ref, 1)
    await hc.record_event(db, "POSITION_OPENED", "evt:second", ref, 2)
    first = await svc.trade_events(hc.USER_ID, ref, limit=1)
    assert len(first.events) == 1 and first.next_cursor is not None
    assert first.next_events_cursor == first.next_cursor and first.fills_cursor is not None
    assert [i.trade_id for i in first.fills] == ["501"]
    rest = await svc.trade_events(hc.USER_ID, ref, fills_cursor=first.fills_cursor, limit=50)
    assert [i.trade_id for i in rest.fills] == ["502"]
    second = await svc.trade_events(hc.USER_ID, ref, cursor=int(first.next_cursor), limit=1)
    assert len(second.events) == 1 and second.next_cursor is None
    assert [i.event_ref for i in first.events] != [i.event_ref for i in second.events]


async def test_split_ref_is_explicit_not_silent(c2_env):
    db, svc = c2_env
    stored = await _seed(db, _two_trades(601), commit=False)
    refs = [s.episode.public_ref for s in stored]
    res = TradeResolutionDTO("old-split", "split", tuple(refs), "review", 2)
    eps, revs = [s.episode for s in stored], {r: 1 for r in refs}
    current = await EpisodeRepository(db).publish(
        hc.SCOPE, "BTCUSDT", eps, revs, resolutions=[res], now_ms=hc.BASE_MS
    )
    assert len(current) == 2
    with pytest.raises(am.TradeSplitError) as exc_info:
        await svc.trade_events(hc.USER_ID, "old-split")
    assert exc_info.value.public_code == "trade_split"


async def test_foreign_and_missing_refs_stay_indistinguishable(c2_env):
    db, svc = c2_env
    for ref, kw in (("missing-ref", {}), ("x", {"fills_cursor": "bogus-cursor"})):
        with pytest.raises(am.TradeUnavailableError):
            await svc.trade_events(hc.USER_ID, ref, **kw)
    for ref, kw in (("", {}), ("x", {"fills_limit": 51})):
        with pytest.raises(am.ValidationError):
            await svc.trade_events(hc.USER_ID, ref, **kw)
    (stored,) = await _seed(db, [fill(701, "BUY", "1")])
    with pytest.raises(am.ValidationError):
        await svc.trade_events(hc.USER_ID, stored.episode.public_ref, fills_cursor="bogus")


async def test_n4_long_alias_family_pages_all_events_once(c2_env):
    db, svc = c2_env
    target, alias = [s.episode.public_ref for s in await _seed(db, _two_trades(801, "100", "0"))]
    await EpisodeRepository(db).merge_ref(hc.SCOPE, alias, target)
    for idx in range(251):
        ref = alias if idx % 2 else target
        await hc.record_event(db, "POSITION_OPENED", f"evt:{idx}", ref, idx + 1)
    cursor, refs = None, []
    while True:
        page = await svc.trade_events(
            hc.USER_ID, alias, events_cursor=cursor, events_limit=50, fills_limit=1
        )
        refs.extend(i.event_ref for i in page.events)
        assert len(page.fills) == 1
        if (cursor := page.next_events_cursor) is None:
            break
    assert len(refs) == len(set(refs)) == 251
