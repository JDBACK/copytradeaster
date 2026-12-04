from __future__ import annotations

from decimal import Decimal as D
from unittest.mock import AsyncMock, Mock

import pytest

from copytradeaster.history.accounting import _merge_spans, _money_span, load_episode_money
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.history.reconcile import require_coverage
from copytradeaster.history.snapshot import PositionBoundary
from copytradeaster.history.sync import MAX_REQUEST_SPAN_MS, HistorySynchronizer
from copytradeaster.history.worker import HistoryJob, HistoryWorker
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from tests.support.factories import make_income_flow
from tests.unit.history import conftest as h

DAY, T0 = h.DAY, h.T0
SCOPE = HistoryScope("f1", "testnet")


def _sol_fill(tid, side, qty, price, pnl, t):
    return h.fill(tid, side, qty, price, pnl, sym="SOLUSDT", t=t, commission="0.05")


def _sol_flow(tran, trade, amount, t, kind="COMMISSION"):
    return make_income_flow(tran, trade, amount, t, sym="SOLUSDT", kind=kind)


def _sol_pos(qty):
    ep = "0" if qty == "0" else "100"
    return h.position(
        qty,
        symbol="SOLUSDT",
        update_time=T0,
        entry_price=ep,
        mark_price="100",
        leverage=5,
        unrealized_profit="0",
    )


async def _pub_sol(capture, row, win):
    b, a = h.boundary(row, T0 - 1500, T0 - 1400), h.boundary(row, T0 + 2500, T0 + 2600)
    await h.pub_reconciled(
        capture,
        SCOPE,
        row,
        symbol="SOLUSDT",
        window=win,
        before=b,
        after=a,
        cutoff=T0,
        recorded_at=T0 + 3000,
    )


async def test_b1_synchronizer_closes_multi_week_hiatus_gap_in_7d_chunks(db) -> None:
    await h.seed_accounts(db, "f1")
    history = HistoryRepository(db)
    old_w, new_w = Window(T0, T0 + DAY), Window(T0 + 17 * DAY, T0 + 18 * DAY)
    await h.commit_fills(history, SCOPE, [], old_w, symbol="SOLUSDT", checked_at=T0 + DAY)
    f = _sol_fill(1, "BUY", "2", "100", "0", T0 + 17 * DAY + 1000)
    await h.commit_fills(history, SCOPE, [f], new_w, symbol="SOLUSDT", checked_at=T0 + 18 * DAY)
    requested: list[Window] = []

    class _Reader:
        async def fills(self, _a, _s, w: Window, **_kw):
            requested.append(w)
            return WindowRead((), (w,), (), (), 1)

        async def income(self, _a, w: Window, **_kw):
            return WindowRead((), (w,), (), (), 1)

    sync, full = (
        HistorySynchronizer(_Reader(), history, clock_ms=lambda: T0 + 18 * DAY),
        Span(T0, T0 + 18 * DAY),
    )
    for _ in range(4):
        await sync.sync_fills(SCOPE, "SOLUSDT", full)

    s1 = T0 + DAY + 1
    e1 = s1 + MAX_REQUEST_SPAN_MS
    s2 = e1 + 1
    e2 = s2 + MAX_REQUEST_SPAN_MS
    expected = [Window(s1, e1), Window(s2, e2), Window(e2 + 1, T0 + 17 * DAY - 1)]
    assert len(requested) >= 3 and requested[:3] == expected
    assert all(w.end - w.start <= MAX_REQUEST_SPAN_MS for w in requested[:3])
    wins = await history.windows(SCOPE, "fills", "SOLUSDT")
    require_coverage(
        full, [(int(r["start_ms"]), int(r["end_ms"])) for r in wins if r["state"] == "complete"]
    )


async def test_b1_rebaseline_stale_flat_boundary_preserves_episodes_and_protects_open(db) -> None:
    await h.seed_accounts(db, "f1")
    history, episodes = HistoryRepository(db), EpisodeRepository(db)
    proj = HistoryProjection(history, episodes, EventRepository(db))
    cap = HistoryCapture(history, episodes, projection=proj, retention_ms=90 * DAY)
    flat, old_w = _sol_pos("0"), Window(T0 - 1000, T0)
    assert h.boundary(flat, T0, T0 + 10).symbol == "SOLUSDT"
    await h.commit_fills(history, SCOPE, [], old_w, symbol="SOLUSDT", checked_at=T0)
    await _pub_sol(cap, flat, old_w)
    assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None
    assert await cap.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 10 * DAY) is False
    assert await cap.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 95 * DAY) is False
    assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None

    post_w = Window(T0 + 94 * DAY, T0 + 95 * DAY)
    await h.commit_fills(history, SCOPE, [], post_w, symbol="SOLUSDT", checked_at=T0 + 95 * DAY)
    assert await cap.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 95 * DAY) is True
    assert await episodes.load_boundary(SCOPE, "SOLUSDT") is None

    f = _sol_fill(7, "BUY", "2", "100", "0", T0 - 500)
    await h.commit_fills(history, SCOPE, [f], old_w, symbol="SOLUSDT", checked_at=T0)
    await _pub_sol(cap, _sol_pos("2"), old_w)
    assert (
        await cap.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 120 * DAY) is False
    )
    assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None
    with pytest.raises(ValueError):
        PositionBoundary.from_positions(
            "SOLUSDT", [], request_started=T0, response_received=T0 + 10
        )


async def test_b1_worker_logs_error_class_and_safe_reason_without_dirty_dead_prop(caplog) -> None:
    assert not hasattr(HistoryWorker, "_dirty")
    sync = AsyncMock()
    sync.sync_fills.side_effect = RuntimeError("gap https://secret.example/ws/tok123")
    disc = AsyncMock(return_value=[HistoryJob(SCOPE, "SOLUSDT")])
    worker = HistoryWorker(disc, Mock(return_value=sync), clock_ms=lambda: 1_000)
    with caplog.at_level("WARNING"):
        await worker.run_once()
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "error=RuntimeError" in msg and "reason=" in msg
    assert "tok123" not in msg and "https://secret.example" not in msg


async def test_b5_mixed_open_and_closed_span_stays_unbounded_and_list_symbol_is_lazy(
    db, monkeypatch
) -> None:
    fills = [
        _sol_fill(1, "BUY", "1", "100", "0", T0),
        _sol_fill(2, "SELL", "1", "110", "10", T0 + 1_000),
        _sol_fill(3, "BUY", "2", "120", "0", T0 + 2_000),
    ]
    closed_ep, open_ep = h.project(fills, symbol="SOLUSDT", prefix="ref")
    assert closed_ep.closed_at == T0 + 1_000 and open_ep.closed_at is None
    assert _money_span([closed_ep, open_ep]) == (T0, None)
    assert _merge_spans([(T0, None), (T0 - 500, T0 + 2_000)]) == (T0 - 500, None)
    assert _merge_spans([(None, T0 + 5_000), (T0, T0 + 2_000)]) == (None, T0 + 5_000)

    await h.seed_accounts(db, "f1")
    ep_repo, history = EpisodeRepository(db), HistoryRepository(db)
    refs = await h.save_projected(ep_repo, SCOPE, "SOLUSDT", fills)
    win = Window(T0 - DAY, T0 + 2 * DAY)
    await h.commit_fills(history, SCOPE, fills, win, symbol="SOLUSDT", checked_at=T0 + DAY)
    comm = [
        _sol_flow(11, "1", "-0.05", T0),
        _sol_flow(12, "2", "-0.05", T0 + 1_000),
        _sol_flow(13, "2", "10", T0 + 1_000, "REALIZED_PNL"),
        _sol_flow(14, "3", "-0.05", T0 + 2_000),
    ]
    await h.commit_income(history, SCOPE, comm, win, checked_at=T0 + DAY)
    await db.execute_write(
        "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='f1'"
    )

    calls, orig = 0, ep_repo.list_symbol

    async def counting(*a, **kw):
        nonlocal calls
        calls += 1
        return await orig(*a, **kw)

    monkeypatch.setattr(ep_repo, "list_symbol", counting)
    batch = await load_episode_money(
        SCOPE, tuple(refs), history_repo=history, episodes_repo=ep_repo
    )
    assert calls == 0 and batch.money[refs[0]].commission == D("-0.10")
    assert batch.money[refs[1]].commission == D("-0.05")
    closed_only = await load_episode_money(
        SCOPE, (refs[0],), history_repo=history, episodes_repo=ep_repo
    )
    assert calls == 0 and closed_only.money[refs[0]].net == D("9.90")

    fund = [*comm, _sol_flow(15, "", "-0.25", T0 + 10_000, "FUNDING_FEE")]
    await h.commit_income(history, SCOPE, fund, win, checked_at=T0 + DAY)
    with_fund = await load_episode_money(
        SCOPE, tuple(refs), history_repo=history, episodes_repo=ep_repo
    )
    assert calls == 1 and with_fund.money[refs[1]].funding == D("-0.25")
