"""C2 allocation index: published shares, scoped joins, stable paging."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projector import project_episodes
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.storage.episodes import (
    AllocatedFill,
    EpisodeRepository,
    EpisodeRevisionConflict,
)
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from tests.support.factories import make_fill


@pytest.fixture
async def env(db):
    for n in ("a", "b"):
        await db.execute_write(
            "INSERT INTO accounts(id,role,label,user_address) VALUES (?,'follower',?,?)", (n, n, n)
        )
    return db, EpisodeRepository(db), HistoryScope("a", "testnet")


def proj(rows, seeds=None):
    return project_episodes(
        rows,
        symbol="BTCUSDT",
        seeds=seeds or {PosSide.BOTH: PositionSeed(D(0))},
        reference=lambda f, d: f"trade-{f.trade_id}-{d}",
    )


async def publish(repo, scope, eps):
    refs = [await repo.reserve_ref(scope, "BTCUSDT", e.position_side, e.public_ref) for e in eps]
    return await repo.publish(
        scope,
        "BTCUSDT",
        [replace(e, public_ref=r) for e, r in zip(eps, refs, strict=True)],
        dict.fromkeys(refs, 0),
    )


async def commit(db, scope, rows):
    win = Window(min(r.time for r in rows), max(r.time for r in rows))
    return await HistoryRepository(db).commit_fills(
        scope, "BTCUSDT", win, WindowRead(tuple(rows), (win,), (), (), 1), checked_at=win.end + 1
    )


async def test_publish_indexes_exit_gross_pro_rata_with_exact_sum(env):
    db, repo, scope = env
    rows_in = [
        make_fill(1, "BUY", "2"),
        make_fill(2, "BUY", "1", "130"),
        make_fill(3, "SELL", "3", "140", "70"),
    ]
    (st,) = await publish(repo, scope, proj(rows_in))
    rows = await db.fetchall(
        "SELECT exchange_trade_id,role,allocated_qty,allocated_realized_gross "
        "FROM follower_episode_allocations WHERE trade_ref=? ORDER BY exchange_trade_id",
        (st.episode.public_ref,),
    )
    assert [(r["exchange_trade_id"], r["role"], r["allocated_qty"]) for r in rows] == [
        ("1", "entry", "2"),
        ("2", "entry", "1"),
        ("3", "exit", "3"),
    ]
    assert [D(str(r["allocated_realized_gross"])) for r in rows] == [0, 0, D("70")]


async def test_partial_exits_split_gross_and_sum_exactly(env):
    db, repo, scope = env
    rows = [
        make_fill(1, "BUY", "3"),
        make_fill(2, "SELL", "1", "110", "10"),
        make_fill(3, "SELL", "2", "120", "30"),
    ]
    (st,) = await publish(repo, scope, proj(rows))
    ref = st.episode.public_ref
    assert (await repo.list_allocated_fills(scope, [ref]))[0] == []
    await commit(db, scope, rows)
    shown, _ = await repo.list_allocated_fills(scope, [ref])
    exits = [i for i in shown if i.role == "exit"]
    assert [i.allocated_qty for i in exits] == [D("1"), D("2")]
    assert sum(i.allocated_realized_gross for i in exits) == D("40")
    assert all(i.allocated_realized_gross == 0 for i in shown if i.role == "entry")


async def test_unknown_role_carries_no_gross(env):
    db, repo, scope = env
    rows = [make_fill(1, "BUY", "2"), make_fill(2, "SELL", "2", "110", "20")]
    (ep,) = proj(rows, {PosSide.BOTH: PositionSeed(None, "unknown-position")})
    assert all(a.role == "unknown" for a in ep.allocations)
    (st,) = await publish(repo, scope, [ep])
    await commit(db, scope, rows)
    shown, _ = await repo.list_allocated_fills(scope, [st.episode.public_ref])
    assert len(shown) == 2 and all(i.allocated_realized_gross == 0 for i in shown)


async def test_hedge_legs_never_share_fills(env):
    db, repo, scope = env
    rows = [make_fill(1, "BUY", "2", leg="LONG"), make_fill(2, "SELL", "3", leg="SHORT")]
    eps = sorted(
        proj(rows, {PosSide.LONG: PositionSeed(D(0)), PosSide.SHORT: PositionSeed(D(0))}),
        key=lambda e: e.direction,
    )
    sl, ss = await publish(repo, scope, eps)
    await commit(db, scope, rows)
    lf, _ = await repo.list_allocated_fills(scope, [sl.episode.public_ref])
    sf, _ = await repo.list_allocated_fills(scope, [ss.episode.public_ref])
    assert [i.exchange_trade_id for i in lf] == ["1"] and lf[0].position_side == "LONG"
    assert [i.exchange_trade_id for i in sf] == ["2"] and sf[0].position_side == "SHORT"


async def test_shared_flip_fill_splits_and_sums_to_source(env):
    db, repo, scope = env
    rows = [make_fill(1, "BUY", "2"), make_fill(2, "SELL", "3", "110", "20")]
    sl, ss = await publish(repo, scope, proj(rows))
    await commit(db, scope, rows)
    lf, _ = await repo.list_allocated_fills(scope, [sl.episode.public_ref])
    sf, _ = await repo.list_allocated_fills(scope, [ss.episode.public_ref])
    a = next(i for i in lf if i.exchange_trade_id == "2")
    b = next(i for i in sf if i.exchange_trade_id == "2")
    assert (a.role, a.allocated_qty, a.allocated_realized_gross) == ("exit", D("2"), D("20"))
    assert (b.role, b.allocated_qty, b.allocated_realized_gross) == ("entry", D("1"), 0)
    assert a.allocated_qty + b.allocated_qty == D("3") and isinstance(a, AllocatedFill)


async def test_allocated_fills_are_owned_by_scope(env):
    db, repo, scope = env
    rows = [make_fill(1, "BUY", "1")]
    (st,) = await publish(repo, scope, proj(rows))
    await commit(db, scope, rows)
    assert (await repo.list_allocated_fills(HistoryScope("b", "testnet"), [st.episode.public_ref]))[
        0
    ] == []


async def test_revision_change_trips_page_conflict(env):
    db, repo, scope = env
    rows = [make_fill(1, "BUY", "1"), make_fill(2, "BUY", "1")]
    (st,) = await publish(repo, scope, proj(rows))
    await commit(db, scope, rows)
    ref = st.episode.public_ref
    _, cur = await repo.list_allocated_fills(scope, [ref], limit=1)
    assert cur is not None
    await repo.publish(scope, "BTCUSDT", [replace(st.episode, source="external")], {ref: 1})
    with pytest.raises(EpisodeRevisionConflict):
        await repo.list_allocated_fills(scope, [ref], cur, limit=1)


async def test_malformed_cursor_is_value_error(env):
    _, repo, scope = env
    (st,) = await publish(repo, scope, proj([make_fill(1, "BUY", "1")]))
    ref = st.episode.public_ref
    for args, kw in (([ref], {"cursor": "not-a-cursor"}), ([ref], {"limit": 0}), ([], {})):
        with pytest.raises(ValueError):
            await repo.list_allocated_fills(scope, args, **kw)


async def test_rebuild_refills_index_from_payloads(env):
    db, repo, scope = env
    (st,) = await publish(
        repo, scope, proj([make_fill(1, "BUY", "2"), make_fill(2, "SELL", "2", "140", "60")])
    )
    ref = st.episode.public_ref
    await db.execute_write("DELETE FROM follower_episode_allocations WHERE trade_ref=?", (ref,))
    assert (await repo.list_allocated_fills(scope, [ref]))[0] == []
    assert await repo.rebuild_allocations(scope, "BTCUSDT") == 2
    assert (await repo.list_allocated_fills(scope, [ref]))[0] == []
    cnt = await db.fetchall(
        "SELECT COUNT(*) AS n FROM follower_episode_allocations WHERE trade_ref=?", (ref,)
    )
    assert cnt[0]["n"] == 2


async def test_merge_drops_superseded_allocations(env):
    db, repo, scope = env
    rows = [
        make_fill(1, "BUY", "1"),
        make_fill(2, "SELL", "1", "110", "10"),
        make_fill(3, "BUY", "1"),
        make_fill(4, "SELL", "1", "110", "10"),
    ]
    a, b = await publish(repo, scope, proj(rows))
    await repo.merge_ref(scope, b.episode.public_ref, a.episode.public_ref)
    cnt = await db.fetchall(
        "SELECT COUNT(*) AS n FROM follower_episode_allocations WHERE trade_ref=?",
        (b.episode.public_ref,),
    )
    assert cnt[0]["n"] == 0
    assert await repo.alias_family(scope, a.episode.public_ref) == (
        a.episode.public_ref,
        b.episode.public_ref,
    )
