from __future__ import annotations

from decimal import Decimal as D

from copytradeaster.history.accounting import load_episode_money
from copytradeaster.history.reader import Window
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from tests.support.factories import make_income_flow
from tests.unit.history import conftest as h

DAY, T0 = h.DAY, h.T0
SCOPE = HistoryScope("f1", "testnet")
OPEN_LAG_MS = 650  # Aster commission flow timestamp can precede its fill


async def _publish(db: Database, *, flow_lag_ms: int) -> tuple[HistoryRepository, str]:
    await h.seed_accounts(db, "f1")
    rows = [
        h.fill(1, "BUY", "1", "100", "0", t=T0),
        h.fill(2, "SELL", "1", "110", "10", t=T0 + 3_600_000),
    ]
    (ref,) = await h.save_projected(EpisodeRepository(db), SCOPE, "BTCUSDT", rows)
    history, win = HistoryRepository(db), Window(T0 - DAY, T0 + 2 * DAY)
    await h.commit_fills(history, SCOPE, rows, win, checked_at=T0)
    flows = [
        make_income_flow(11, "1", "-0.1", T0 - flow_lag_ms),
        make_income_flow(12, "2", "-0.1", T0 + 3_600_000 - flow_lag_ms),
        make_income_flow(13, "2", "10", T0 + 3_600_000 - flow_lag_ms, kind="REALIZED_PNL"),
    ]
    await h.commit_income(history, SCOPE, flows, win, checked_at=T0)
    return history, ref


class SpanRecordingRepository(HistoryRepository):
    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self.cashflow_bounds: list[tuple[int | None, int | None]] = []
        self.window_bounds: list[tuple[int | None, int | None]] = []

    async def cashflows_for_symbols(self, scope, symbols, *, start_ms=None, end_ms=None):
        self.cashflow_bounds.append((start_ms, end_ms))
        return await super().cashflows_for_symbols(scope, symbols, start_ms=start_ms, end_ms=end_ms)

    async def windows(self, scope, stream, symbol, *, start_ms=None, end_ms=None):
        self.window_bounds.append((start_ms, end_ms))
        return await super().windows(scope, stream, symbol, start_ms=start_ms, end_ms=end_ms)


class TestAccountingBounds:
    async def test_commission_before_the_episode_open_still_counts(self, db: Database) -> None:
        history, ref = await _publish(db, flow_lag_ms=OPEN_LAG_MS)
        batch = await load_episode_money(
            SCOPE, (ref,), history_repo=history, episodes_repo=EpisodeRepository(db)
        )
        m = batch.money[ref]
        assert m.issues == () and m.commission == D("-0.2") and m.net == D("9.8")

    async def test_the_read_asks_for_bounded_scans(self, db: Database) -> None:
        _, ref = await _publish(db, flow_lag_ms=OPEN_LAG_MS)
        history = SpanRecordingRepository(db)
        await load_episode_money(
            SCOPE, (ref,), history_repo=history, episodes_repo=EpisodeRepository(db)
        )
        ((cf_start, cf_end),) = history.cashflow_bounds
        assert cf_start == T0 - OPEN_LAG_MS
        assert T0 + 3_600_000 - OPEN_LAG_MS <= cf_end <= T0 + 3_600_000
        assert history.window_bounds == [(T0 - OPEN_LAG_MS, T0 + 3_600_000)]

    async def test_unrelated_history_outside_the_span_never_reaches_the_accountant(
        self, db: Database
    ) -> None:
        history, ref = await _publish(db, flow_lag_ms=OPEN_LAG_MS)
        episodes = EpisodeRepository(db)
        base = await load_episode_money(SCOPE, (ref,), history_repo=history, episodes_repo=episodes)
        old_win = Window(T0 - 400 * DAY, T0 - 399 * DAY)
        old_fills = [
            h.fill(91, "BUY", "1", "50", "0", t=T0 - 400 * DAY + 1),
            h.fill(92, "SELL", "1", "60", "10", t=T0 - 400 * DAY + 2),
        ]
        await h.commit_fills(history, SCOPE, old_fills, old_win, checked_at=T0 - 400 * DAY)
        old_flows = [
            make_income_flow(191, "91", "-0.5", T0 - 400 * DAY + 1),
            make_income_flow(192, "92", "-0.5", T0 - 400 * DAY + 2),
        ]
        await h.commit_income(history, SCOPE, old_flows, old_win, checked_at=T0 - 400 * DAY)
        rec = SpanRecordingRepository(db)
        after = await load_episode_money(SCOPE, (ref,), history_repo=rec, episodes_repo=episodes)
        assert after.money == base.money and after.proof == base.proof
        start, _ = rec.cashflow_bounds[0]
        assert start is not None and start > T0 - 400 * DAY + 2
