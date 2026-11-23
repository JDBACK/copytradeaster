"""Phase 2 Track 2 regression tests for B1 (hiatus gap/re-baseline/logs) and B5 (PnL spans)."""

from __future__ import annotations

import dataclasses
from decimal import Decimal as D
from unittest.mock import AsyncMock, Mock

import pytest

from copytradeaster.aster.models import IncomeDTO, PositionDTO, UserTradeDTO
from copytradeaster.domain.models import PosSide
from copytradeaster.history.accounting import (
    _merge_spans,
    _money_span,
    load_episode_money,
)
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.projector import project_episodes
from copytradeaster.history.reader import Span, Window, WindowRead
from copytradeaster.history.reconcile import require_coverage
from copytradeaster.history.snapshot import PositionBoundary
from copytradeaster.history.sync import MAX_REQUEST_SPAN_MS, HistorySynchronizer
from copytradeaster.history.worker import HistoryJob, HistoryWorker
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import AccountRepo

DAY = 86_400_000
T0 = 1_700_000_000_000
SCOPE = HistoryScope("f1", "testnet")


def _fill(tid: int, side: str, qty: str, price: str, pnl: str, t: int) -> UserTradeDTO:
    return UserTradeDTO(
        id=tid,
        orderId=tid,
        symbol="SOLUSDT",
        side=side,
        positionSide="BOTH",
        qty=qty,
        price=price,
        quoteQty=str(D(qty) * D(price)),
        realizedPnl=pnl,
        commission="0.05",
        commissionAsset="USDT",
        time=t,
    )


def _flow(tran: int, trade: str, amount: str, t: int, kind: str = "COMMISSION") -> IncomeDTO:
    return IncomeDTO(
        symbol="SOLUSDT",
        incomeType=kind,
        income=amount,
        asset="USDT",
        time=t,
        tranId=str(tran),
        tradeId=trade,
    )


async def test_b1_synchronizer_closes_multi_week_hiatus_gap_in_7d_chunks(tmp_path) -> None:
    """B1: interior hiatus gap between two complete windows closes oldest-first in <=7d steps."""
    async with Database(tmp_path / "b1_gap.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("f1", "follower", "f1", "0x" + "1" * 40)
        history = HistoryRepository(db)

        # Two disjoint complete windows separated by a 16-day hiatus.
        old_w = Window(T0, T0 + DAY)
        new_w = Window(T0 + 17 * DAY, T0 + 18 * DAY)
        await history.commit_fills(
            SCOPE, "SOLUSDT", old_w, WindowRead((), (old_w,), (), (), 1), checked_at=T0 + DAY
        )
        post_fill = _fill(1, "BUY", "2", "100", "0", T0 + 17 * DAY + 1000)
        await history.commit_fills(
            SCOPE,
            "SOLUSDT",
            new_w,
            WindowRead((post_fill,), (new_w,), (), (), 1),
            checked_at=T0 + 18 * DAY,
        )

        requested: list[Window] = []

        class _Reader:
            async def fills(self, _account_id: str, _symbol: str, window: Window, **_kw):
                requested.append(window)
                return WindowRead((), (window,), (), (), 1)

            async def income(self, _account_id: str, window: Window, **_kw):
                return WindowRead((), (window,), (), (), 1)

        sync = HistorySynchronizer(_Reader(), history, clock_ms=lambda: T0 + 18 * DAY)
        full_range = Span(T0, T0 + 18 * DAY)

        # Iteratively close the 16-day gap: 7d + 7d + 2d = 3 bounded chunks, never deadlocking!
        for _ in range(4):
            await sync.sync_fills(SCOPE, "SOLUSDT", full_range)

        assert len(requested) >= 3
        # First 3 requests walk the interior gap oldest-first in <=7d chunks.
        gap_start_1 = T0 + DAY + 1
        gap_end_1 = gap_start_1 + MAX_REQUEST_SPAN_MS
        gap_start_2 = gap_end_1 + 1
        gap_end_2 = gap_start_2 + MAX_REQUEST_SPAN_MS
        gap_start_3 = gap_end_2 + 1
        assert requested[0] == Window(gap_start_1, gap_end_1)
        assert requested[1] == Window(gap_start_2, gap_end_2)
        assert requested[2] == Window(gap_start_3, T0 + 17 * DAY - 1)
        assert all(w.end - w.start <= MAX_REQUEST_SPAN_MS for w in requested[:3])

        # Coverage is now contiguous from T0 to T0 + 18d -> require_coverage passes!
        windows = await history.windows(SCOPE, "fills", "SOLUSDT")
        complete = [
            (int(r["start_ms"]), int(r["end_ms"])) for r in windows if r["state"] == "complete"
        ]
        require_coverage(Span(T0, T0 + 18 * DAY), complete)


async def test_b1_rebaseline_stale_flat_boundary_preserves_episodes_and_protects_open(
    tmp_path,
) -> None:
    """B1: stale flat boundary re-baselines cleanly; non-flat boundary refuses reset."""
    async with Database(tmp_path / "b1_rebaseline.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("f1", "follower", "f1", "0x" + "1" * 40)
        history = HistoryRepository(db)
        episodes = EpisodeRepository(db)
        events = EventRepository(db)
        capture = HistoryCapture(
            history,
            episodes,
            projection=HistoryProjection(history, episodes, events),
            retention_ms=90 * DAY,
        )

        # Publish one historical closed episode + flat boundary at T0.
        flat_row = PositionDTO.model_validate(
            {
                "symbol": "SOLUSDT",
                "positionAmt": "0",
                "entryPrice": "0",
                "markPrice": "100",
                "unRealizedProfit": "0",
                "leverage": 5,
                "liquidationPrice": "0",
                "marginType": "cross",
                "positionSide": "BOTH",
                "updateTime": T0,
            }
        )
        flat_boundary = PositionBoundary.from_positions(
            "SOLUSDT", [flat_row], request_started=T0, response_received=T0 + 10
        )
        old_w = Window(T0 - 1000, T0)
        await history.commit_fills(
            SCOPE,
            "SOLUSDT",
            old_w,
            WindowRead((), (old_w,), (), (), 1),
            checked_at=T0,
        )
        await capture.publish_reconciled(
            SCOPE,
            "SOLUSDT",
            old_w,
            before=PositionBoundary.from_positions(
                "SOLUSDT", [flat_row], request_started=T0 - 1500, response_received=T0 - 1400
            ),
            after=PositionBoundary.from_positions(
                "SOLUSDT", [flat_row], request_started=T0 + 2500, response_received=T0 + 2600
            ),
            cutoff=T0,
            recorded_at=T0 + 3000,
        )
        assert flat_boundary.symbol == "SOLUSDT"
        assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None

        # Within retention (or without a post-hiatus frontier gap) -> does NOT rebaseline.
        assert (
            await capture.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 10 * DAY)
            is False
        )
        assert (
            await capture.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 95 * DAY)
            is False
        )
        assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None

        # New post-hiatus frontier window >90d later with flat boundary -> re-baselines cleanly!
        post_w = Window(T0 + 94 * DAY, T0 + 95 * DAY)
        await history.commit_fills(
            SCOPE,
            "SOLUSDT",
            post_w,
            WindowRead((), (post_w,), (), (), 1),
            checked_at=T0 + 95 * DAY,
        )
        assert (
            await capture.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 95 * DAY)
            is True
        )
        assert await episodes.load_boundary(SCOPE, "SOLUSDT") is None

        # Non-flat boundary older than retention (with gap) -> MUST stay fail-closed.
        open_row = PositionDTO.model_validate(
            {
                "symbol": "SOLUSDT",
                "positionAmt": "2",
                "entryPrice": "100",
                "markPrice": "100",
                "unRealizedProfit": "0",
                "leverage": 5,
                "liquidationPrice": "0",
                "marginType": "cross",
                "positionSide": "BOTH",
                "updateTime": T0,
            }
        )
        open_fill = _fill(7, "BUY", "2", "100", "0", T0 - 500)
        await history.commit_fills(
            SCOPE,
            "SOLUSDT",
            old_w,
            WindowRead((open_fill,), (old_w,), (), (), 1),
            checked_at=T0,
        )
        await capture.publish_reconciled(
            SCOPE,
            "SOLUSDT",
            old_w,
            before=PositionBoundary.from_positions(
                "SOLUSDT", [open_row], request_started=T0 - 1500, response_received=T0 - 1400
            ),
            after=PositionBoundary.from_positions(
                "SOLUSDT", [open_row], request_started=T0 + 2500, response_received=T0 + 2600
            ),
            cutoff=T0,
            recorded_at=T0 + 3000,
        )
        assert (
            await capture.rebaseline_stale_flat_boundary(SCOPE, "SOLUSDT", now_ms=T0 + 120 * DAY)
            is False
        )
        assert await episodes.load_boundary(SCOPE, "SOLUSDT") is not None

        # Hard invariant: PositionBoundary.from_positions stays fail-closed on empty rows.
        with pytest.raises(ValueError):
            PositionBoundary.from_positions(
                "SOLUSDT", [], request_started=T0, response_received=T0 + 10
            )


async def test_b1_worker_logs_error_class_and_safe_reason_without_dirty_dead_prop(caplog) -> None:
    """B1: HistoryWorker logs exception class + secret-safe reason; dead _dirty property gone."""
    assert not hasattr(HistoryWorker, "_dirty")

    sync = AsyncMock()
    sync.sync_fills.side_effect = RuntimeError("gap https://secret.example/ws/tok123")
    worker = HistoryWorker(
        AsyncMock(return_value=[HistoryJob(SCOPE, "SOLUSDT")]),
        Mock(return_value=sync),
        clock_ms=lambda: 1_000,
    )
    with caplog.at_level("WARNING"):
        await worker.run_once()
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "error=RuntimeError" in messages
    assert "reason=" in messages
    assert "tok123" not in messages
    assert "https://secret.example" not in messages


async def test_b5_mixed_open_and_closed_span_stays_unbounded_and_list_symbol_is_lazy(
    tmp_path,
) -> None:
    """B5: mixed open+closed keeps None upper bound; list_symbol skipped without funding."""
    # Direct unit test on _money_span & _merge_spans.
    closed_ep, open_ep = project_episodes(
        [
            _fill(1, "BUY", "1", "100", "0", T0),
            _fill(2, "SELL", "1", "110", "10", T0 + 1_000),
            _fill(3, "BUY", "2", "120", "0", T0 + 2_000),
        ],
        symbol="SOLUSDT",
        seeds={PosSide.BOTH: PositionSeed(D(0))},
        reference=lambda f, d: f"ref-{f.trade_id}-{d}",
    )
    assert closed_ep.closed_at == T0 + 1_000 and open_ep.closed_at is None
    assert _money_span([closed_ep, open_ep]) == (T0, None)
    assert _merge_spans([(T0, None), (T0 - 500, T0 + 2_000)]) == (T0 - 500, None)
    assert _merge_spans([(None, T0 + 5_000), (T0, T0 + 2_000)]) == (None, T0 + 5_000)

    # End-to-end load_episode_money proof:
    async with Database(tmp_path / "b5.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("f1", "follower", "f1", "0x" + "1" * 40)
        episodes_repo = EpisodeRepository(db)
        history = HistoryRepository(db)

        refs: list[str] = []
        for ep in (closed_ep, open_ep):
            ref = await episodes_repo.reserve_ref(SCOPE, "SOLUSDT", PosSide.BOTH, ep.public_ref)
            await episodes_repo.save(
                SCOPE, dataclasses.replace(ep, public_ref=ref), expected_revision=0
            )
            refs.append(ref)
        await episodes_repo.rebuild_allocations(SCOPE, "SOLUSDT")

        win = Window(T0 - DAY, T0 + 2 * DAY)
        fills = (
            _fill(1, "BUY", "1", "100", "0", T0),
            _fill(2, "SELL", "1", "110", "10", T0 + 1_000),
            _fill(3, "BUY", "2", "120", "0", T0 + 2_000),
        )
        await history.commit_fills(
            SCOPE, "SOLUSDT", win, WindowRead(fills, (win,), (), (), 3), checked_at=T0 + DAY
        )

        # Case 1: Only COMMISSION + REALIZED_PNL -> list_symbol MUST NOT be called!
        comm_only = (
            _flow(11, "1", "-0.05", T0),
            _flow(12, "2", "-0.05", T0 + 1_000),
            _flow(13, "2", "10", T0 + 1_000, kind="REALIZED_PNL"),
            _flow(14, "3", "-0.05", T0 + 2_000),
        )
        await history.commit_income(
            SCOPE, win, WindowRead(comm_only, (win,), (), (), 4), checked_at=T0 + DAY
        )

        list_symbol_calls = 0
        orig_list_symbol = episodes_repo.list_symbol

        async def counting_list_symbol(*args, **kwargs):
            nonlocal list_symbol_calls
            list_symbol_calls += 1
            return await orig_list_symbol(*args, **kwargs)

        await db.execute_write(
            "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='f1'"
        )
        episodes_repo.list_symbol = counting_list_symbol  # type: ignore[method-assign]
        batch_no_funding = await load_episode_money(
            SCOPE, tuple(refs), history_repo=history, episodes_repo=episodes_repo
        )
        assert list_symbol_calls == 0
        assert batch_no_funding.money[refs[0]].commission == D("-0.10")
        assert batch_no_funding.money[refs[1]].commission == D("-0.05")
        closed_only = await load_episode_money(
            SCOPE, (refs[0],), history_repo=history, episodes_repo=episodes_repo
        )
        assert list_symbol_calls == 0
        assert closed_only.money[refs[0]].net == D("9.90")

        # Case 2: Add FUNDING_FEE occurring AFTER closed_ep.closed_at (T0 + 10_000).
        # Because open_ep keeps span_end=None, this funding MUST be loaded & attributed to open_ep!
        with_funding = (
            *comm_only,
            _flow(15, "", "-0.25", T0 + 10_000, kind="FUNDING_FEE"),
        )
        await history.commit_income(
            SCOPE, win, WindowRead(with_funding, (win,), (), (), 5), checked_at=T0 + DAY
        )
        batch_with_funding = await load_episode_money(
            SCOPE, tuple(refs), history_repo=history, episodes_repo=episodes_repo
        )
        assert list_symbol_calls == 1
        assert batch_with_funding.money[refs[1]].funding == D("-0.25")
