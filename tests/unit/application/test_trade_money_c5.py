from __future__ import annotations

from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application.models import TradeUnavailableError
from copytradeaster.domain.models import PosSide
from copytradeaster.history.accounting import account_episodes, load_episode_money
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.reader import Window
from copytradeaster.storage import episodes as ep_mod
from copytradeaster.storage import history as hist_mod
from copytradeaster.storage.database import Database
from tests.support import make_fill as fill
from tests.support import make_income_flow as flow
from tests.unit.application import test_history_contracts as hc
from tests.unit.history.conftest import DAY, PROOF, commit_fills, commit_income, project

HOUR = 3_600_000
T0 = hc.BASE_MS - 2 * DAY


@pytest.fixture
async def money_env(db: Database):
    return await hc.init_history_env(db)


def _window(t0: int, t1: int) -> Window:
    end = t1 + DAY
    return Window(max(max(t0 - DAY, 0), end - 7 * DAY), end)


def _pair() -> tuple[list[Any], list[Any]]:
    rows = [fill(1, "BUY", "1", t=T0), fill(2, "SELL", "1", "110", "10", t=T0 + HOUR)]
    return rows, [flow(1, "1", t=T0), flow(2, "2", t=T0 + HOUR)]


async def _seed_money(
    db: Database, rows: list[Any], flows: list[Any] | None = None, **kw: Any
) -> tuple[Any, ...]:
    proj = project(rows, kw.get("seeds"), prefix=kw.get("prefix", "ep"))
    stored = await hc.publish_episodes(db, proj, hc.SCOPE)
    fwin = kw.get("window") or _window(min(r.time for r in rows), max(r.time for r in rows))
    hist = hist_mod.HistoryRepository(db)
    await commit_fills(hist, hc.SCOPE, rows, fwin, checked_at=fwin.end)
    if flows is not None:
        iwin = kw.get("income_window") or fwin
        await commit_income(hist, hc.SCOPE, flows, iwin, checked_at=iwin.end)
    return stored


async def test_full_proof_net_set_and_matches_accountant(money_env):
    db, _, svc = money_env
    rows, flows = _pair()
    (stored,) = await _seed_money(db, rows, flows, prefix="full")
    ref = stored.episode.public_ref
    expected = account_episodes([stored.episode], rows, flows, proof=PROOF)[ref]
    assert expected.net is not None and expected.issues == ()
    (item,) = (await svc.trades(hc.USER_ID, period="all")).items
    assert item.trade_ref == ref and item.realized_pnl_gross_usdt == "10"
    assert item.net_pnl_usdt is not None and D(item.net_pnl_usdt) == expected.net
    assert item.result_state == "net_complete" and item.quantity_asset == "BTC"
    m = item.money
    assert m is not None and m.net == item.net_pnl_usdt and m.gross == "10" and m.issues == ()
    assert m.commission.known_amount == "-0.2" and m.commission.state.value == "complete"
    assert m.funding.state.value == "complete" and m.builder.state.value == "complete"
    detail = await svc.trade(hc.USER_ID, ref)
    assert detail.trade.net_pnl_usdt == item.net_pnl_usdt and detail.result_state == "net_complete"
    assert detail.money is not None and detail.money.net == item.net_pnl_usdt
    assert detail.revision == stored.revision and detail.money.revision == stored.revision


async def test_partial_proof_null_without_invented_zero(money_env):
    db, _, svc = money_env
    rows, _ = _pair()
    (stored,) = await _seed_money(db, rows, prefix="part")
    ref = stored.episode.public_ref
    (item,) = (await svc.trades(hc.USER_ID, period="all")).items
    assert item.trade_ref == ref and item.realized_pnl_gross_usdt == "10"
    assert item.net_pnl_usdt is None and item.result_state == "gross_only"
    assert item.money is not None and item.money.net is None and item.money.gross == "10"
    assert "income_incomplete" in item.money.issues
    detail = await svc.trade(hc.USER_ID, ref)
    assert detail.trade.net_pnl_usdt is None and detail.result_state == "gross_only"
    assert detail.money is not None and detail.money.net is None


async def test_shared_flip_across_pages_counts_commission_once(money_env):
    db, _, svc = money_env
    rows = [
        fill(1, "BUY", "1", t=T0),
        fill(2, "SELL", "2", "110", "10", t=T0 + HOUR),
        fill(3, "BUY", "1", "100", "5", t=T0 + 2 * HOUR),
    ]
    flows = [flow(i, str(i), t=r.time) for i, r in enumerate(rows, 1)]
    refs = {s.episode.public_ref for s in await _seed_money(db, rows, flows, prefix="flip")}
    first = await svc.trades(hc.USER_ID, period="all", limit=1)
    assert first.next_cursor is not None and len(first.items) == 1
    p0 = first.items[0]
    assert p0.money is not None and p0.net_pnl_usdt is not None
    assert "shared_fill_commission" not in p0.money.issues
    second = await svc.trades(hc.USER_ID, period="all", limit=1, cursor=first.next_cursor)
    assert len(second.items) == 1
    both = (*first.items, *second.items)
    assert {i.trade_ref for i in both} == refs
    assert sum((D(i.money.commission.known_amount) for i in both), D(0)) == D("-0.3")
    assert {i.money.commission.known_amount for i in both} == {"-0.15"}


async def test_funding_without_unique_leg_stays_unattributed(money_env):
    db, _, svc = money_env
    t0 = hc.BASE_MS - 4 * DAY
    rows = [
        fill(1, "BUY", "2", t=t0, leg="LONG"),
        fill(2, "SELL", "2", t=t0 + DAY, leg="SHORT"),
        fill(3, "SELL", "2", "140", "60", t=t0 + 2 * DAY, leg="LONG"),
        fill(4, "BUY", "2", "100", "10", t=t0 + 3 * DAY, leg="SHORT"),
    ]
    f_at = t0 + DAY + HOUR
    flows = [flow(i, str(i), t=r.time) for i, r in enumerate(rows, 1)] + [
        flow(5, "", "-2", t=f_at, kind="FUNDING_FEE")
    ]
    seeds = {PosSide.LONG: PositionSeed(D(0)), PosSide.SHORT: PositionSeed(D(0))}
    stored = await _seed_money(db, rows, flows, seeds=seeds, prefix="hedge")
    page = await svc.trades(hc.USER_ID, period="all")
    assert len(page.items) == 2
    for item in page.items:
        assert item.money is not None and item.money.funding.known_amount == "0"
        assert "funding_unattributed" in item.money.issues
        assert item.net_pnl_usdt is None and item.result_state == "gross_only"
    for s in stored:
        assert (
            s.episode.closed_at is not None and s.episode.opened_at <= f_at <= s.episode.closed_at
        )
        detail = await svc.trade(hc.USER_ID, s.episode.public_ref)
        assert detail.money is not None and "funding_unattributed" in detail.money.issues
        assert detail.trade.net_pnl_usdt is None


async def test_trade_hides_foreign_money_ref(money_env):
    db, _, svc = money_env
    rows, flows = _pair()
    (stored,) = await _seed_money(db, rows, flows, prefix="own")
    assert (await svc.trades(hc.OTHER_ID, period="all")).items == ()
    with pytest.raises(TradeUnavailableError):
        await svc.trade(hc.OTHER_ID, stored.episode.public_ref)


async def test_mixed_batch_keeps_settled_episode_net_complete_when_newer_close_lacks_income(
    money_env,
):
    db, _, svc = money_env
    t_old, t_new_o, t_new_c = T0 + HOUR, T0 + 2 * HOUR, T0 + 3 * HOUR
    rows = [
        fill(1, "BUY", "1", "100", "0", t=T0),
        fill(2, "SELL", "1", "110", "10", t=t_old),
        fill(3, "BUY", "1", "100", "0", t=t_new_o),
        fill(4, "SELL", "1", "105", "5", t=t_new_c),
    ]
    old_s, new_s = await _seed_money(
        db,
        rows,
        [flow(1, "1", "-0.1", t=T0), flow(2, "2", "-0.1", t=t_old)],
        window=Window(T0 - 1_000, t_new_c + 1_000),
        income_window=Window(T0 - 1_000, t_old + 1_000),
    )
    o_ref, n_ref = old_s.episode.public_ref, new_s.episode.public_ref
    by_ref = {i.trade_ref: i for i in (await svc.trades(hc.USER_ID, period="all")).items}
    assert set(by_ref) == {o_ref, n_ref}
    ov, nv = by_ref[o_ref], by_ref[n_ref]
    assert ov.result_state == "net_complete" and ov.net_pnl_usdt == "9.8"
    assert ov.money is not None and ov.money.issues == ()
    assert nv.result_state == "gross_only" and nv.net_pnl_usdt is None
    assert nv.money is not None and "income_incomplete" in nv.money.issues
    hrepo, erepo = hist_mod.HistoryRepository(db), ep_mod.EpisodeRepository(db)
    batch = await load_episode_money(
        hc.SCOPE, (o_ref, n_ref), history_repo=hrepo, episodes_repo=erepo
    )
    assert batch.proof.income_complete is False
    assert batch.money[o_ref].net == D("9.8") and batch.money[o_ref].issues == ()
    assert batch.money[n_ref].net is None and "income_incomplete" in batch.money[n_ref].issues
