from __future__ import annotations

import dataclasses
from decimal import Decimal as D

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projector import project_episodes
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.notifications.money import SqliteEpisodeMoneyReader
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import AccountRepo
from tests.support import make_fill, make_income_flow

DAY, T0, SCOPE = 86_400_000, 1_700_000_000_000, HistoryScope("f1", "testnet")


async def _store(db: Database, *, with_income: bool) -> str:
    rows = [
        make_fill(1, "BUY", "1", "100", "0", time=T0),
        make_fill(2, "SELL", "1", "110", "10", time=T0 + 3_600_000),
    ]
    (projected,) = project_episodes(
        rows,
        symbol="BTCUSDT",
        seeds={PosSide.BOTH: PositionSeed(D(0))},
        reference=lambda f, d: f"ref-{f.trade_id}-{d}",
    )
    await AccountRepo(db).upsert("f1", "follower", "f1", "0xabc")
    episodes, history = EpisodeRepository(db), HistoryRepository(db)
    ref = await episodes.reserve_ref(SCOPE, "BTCUSDT", PosSide.BOTH, projected.public_ref)
    stored = await episodes.save(
        SCOPE, dataclasses.replace(projected, public_ref=ref), expected_revision=0
    )
    await episodes.rebuild_allocations(SCOPE, "BTCUSDT")
    window = Window(T0 - DAY, T0 + 2 * DAY)
    await history.commit_fills(
        SCOPE, "BTCUSDT", window, WindowRead(tuple(rows), (window,), (), (), 2), checked_at=T0
    )
    if with_income:
        flows = (
            make_income_flow(11, "1", "-0.1", T0),
            make_income_flow(12, "2", "-0.1", T0 + 3_600_000),
        )
        await history.commit_income(
            SCOPE, window, WindowRead(flows, (window,), (), (), 1), checked_at=T0
        )
    return stored.episode.public_ref


def _reader(db: Database) -> SqliteEpisodeMoneyReader:
    return SqliteEpisodeMoneyReader(EpisodeRepository(db), HistoryRepository(db))


async def test_proven_costs_produce_the_net_the_accountant_returns(db: Database) -> None:
    ref = await _store(db, with_income=True)
    money = (await _reader(db).money_for(SCOPE, ref)).get(ref)
    assert money is not None and money.result_state == "net_complete"
    assert D(money.gross) == D("10") and D(money.net) == D("9.8")
    assert money.commission.known_amount == "-0.2"


async def test_missing_income_keeps_the_gap_instead_of_inventing_a_net(db: Database) -> None:
    ref = await _store(db, with_income=False)
    money = (await _reader(db).money_for(SCOPE, ref)).get(ref)
    assert money is not None and money.result_state == "gross_only"
    assert money.net is None and "income_incomplete" in money.issues


async def test_an_unknown_ref_reads_as_nothing(db: Database) -> None:
    assert await _reader(db).money_for(SCOPE, "nope") == {}
