from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.aster.models import OrderDTO, PositionDTO, UserTradeDTO
from copytradeaster.domain.models import PosSide
from copytradeaster.history.accounting import AccountingProof
from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.models import ImportDelta, PositionSeed
from copytradeaster.history.projector import project_episodes, project_with_transitions
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.history.snapshot import PositionBoundary
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import AccountRepo, CommandRepo, OrderLinkRepo
from tests.support.factories import make_fill, make_position
from tests.unit.aster.test_trading_api import ORDER_RESPONSE

DAY, T0, W0 = 86_400_000, 1_700_000_000_000, Window(0, 100)
ZERO_SEED = {PosSide.BOTH: PositionSeed(D(0))}
PROOF = AccountingProof(income_complete=True, builder_policy="included_in_commission")
FOUR_KINDS = ["POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "POSITION_CLOSED"]
_POS_DEFAULTS = {
    "entry_price": "100",
    "mark_price": "110",
    "leverage": 10,
    "margin_type": "cross",
    "unrealized_profit": "10",
}


def fill(id, side, qty, price="100", pnl="0", leg="BOTH", **ov: Any) -> UserTradeDTO:
    return make_fill(id, side, qty, price, pnl, leg=leg, **ov)


def repro_rows() -> list[UserTradeDTO]:
    return [
        fill(1, "BUY", "2"),
        fill(2, "BUY", "1", "130"),
        fill(3, "SELL", "1", "120", "10"),
        fill(4, "SELL", "2", "140", "60"),
    ]


def position(
    qty="1", *, symbol="BTCUSDT", update_time=50, position_side="BOTH", **ov
) -> PositionDTO:
    kw = {**_POS_DEFAULTS, "position_side": position_side, **ov}
    return make_position(symbol, qty, **kw).model_copy(update={"update_time": update_time})


def project(fills, seed=None, sources=None, *, symbol="BTCUSDT", prefix="trade"):
    return project_episodes(
        list(fills),
        symbol=symbol,
        seeds=dict(seed or ZERO_SEED),
        reference=lambda f, d: f"{prefix}-{f.trade_id}-{d}",
        order_sources=sources,
    )


def project_tx(fills, seed=None, *, symbol="BTCUSDT"):
    return project_with_transitions(
        list(fills),
        symbol=symbol,
        seeds=dict(seed or ZERO_SEED),
        reference=lambda f, d: f"trade-{f.trade_id}-{d}",
    )


def boundary(row=None, started=0, received=100, *, symbol="BTCUSDT") -> PositionBoundary:
    pos = row or position(symbol=symbol)
    return PositionBoundary.from_positions(
        pos.symbol, [pos], request_started=started, response_received=received
    )


def after_boundary(row=None, started=2200, received=2300) -> PositionBoundary:
    return boundary(row, started, received)


def hedge_boundary(update_time=50, started=0, received=100) -> PositionBoundary:
    rows = [position("0", position_side=s, update_time=update_time) for s in ("LONG", "SHORT")]
    return PositionBoundary.from_positions(
        "BTCUSDT", rows, request_started=started, response_received=received
    )


def make_order(order_id: int, coid: str, status: str = "NEW", **extra: Any) -> OrderDTO:
    return OrderDTO.model_validate(
        {**ORDER_RESPONSE, "orderId": order_id, "clientOrderId": coid, "status": status, **extra}
    )


def make_delta(changed=None, cov=None, revision=1, *, requests=0) -> ImportDelta:
    return ImportDelta(
        0 if changed is None else 1, changed, cov is not None, cov, 100, revision, requests=requests
    )


def capture_for(db, history, *, events=False, commands=False, **kw) -> HistoryCapture:
    ev = EventRepository(db) if events else None
    cmd = CommandRepo(db) if commands else None
    return HistoryCapture(history, EpisodeRepository(db), events=ev, commands=cmd, **kw)


async def pub_reconciled(
    capture, scope, row=None, *, window=W0, cutoff=100, symbol="BTCUSDT", **kw
):
    before = kw.pop("before", None) or boundary(row, symbol=symbol)
    after = kw.pop("after", None) or after_boundary(row)
    return await capture.publish_reconciled(
        scope, symbol, window, before=before, after=after, cutoff=cutoff, **kw
    )


async def commit_fills(history, scope, fills, window=W0, *, symbol="BTCUSDT", checked_at=3):
    read = WindowRead(tuple(fills), (window,), (), (), 1)
    return await history.commit_fills(scope, symbol, window, read, checked_at=checked_at)


async def commit_income(history, scope, flows, window=W0, *, checked_at=3):
    read = WindowRead(tuple(flows), (window,), (), (), 1)
    return await history.commit_income(scope, window, read, checked_at=checked_at)


async def link_order(db, history, scope, order_id, coid, **kw):
    kind, status = kw.get("kind", "MARKET_OPEN"), kw.get("status", "CONFIRMED")
    cmd_key = kw.get("key") or f"cmd-{coid}"
    body = json.dumps(kw.get("payload") or {"symbol": "BTCUSDT"})
    commands = CommandRepo(db)
    await db.execute_write(
        "INSERT OR IGNORE INTO copy_trades(trade_id,symbol,pos_side,opened_at)"
        " VALUES (7,'BTCUSDT','BOTH','t')"
    )
    await commands.insert(cmd_key, scope.account_id, None, kind, body, 1, coid)
    await commands.set_status(cmd_key, status)
    await history.observe_order(
        scope,
        make_order(order_id, coid),
        kind=kind,
        command_key=cmd_key,
        observed_at=kw.get("observed_at", 50),
    )
    await OrderLinkRepo(db).add(kw.get("trade_id", 7), scope.account_id, kind, coid)
    return commands


async def create_episode(repo: EpisodeRepository, scope: HistoryScope, anchor: str = "fill-1"):
    ref = await repo.reserve_ref(scope, "BTCUSDT", PosSide.BOTH, anchor)
    ep = replace(project([fill(1, "BUY", "1")])[0], public_ref=ref)
    return await repo.save(scope, ep, expected_revision=0)


async def save_projected(episodes, scope, symbol, rows, *, prefix="ref") -> list[str]:
    refs = []
    for ep in project(rows, symbol=symbol, prefix=prefix):
        ref = await episodes.reserve_ref(scope, symbol, ep.position_side, ep.public_ref)
        await episodes.save(scope, replace(ep, public_ref=ref), expected_revision=0)
        refs.append(ref)
    await episodes.rebuild_allocations(scope, symbol)
    return refs


class StaticSnapshots:
    def __init__(self, rows, *, account_id=None) -> None:
        self._rows, self._account_id = list(rows), account_id

    async def position_risk(self, account_id: str, symbol: str):
        if self._account_id is not None:
            assert account_id == self._account_id
        return list(self._rows)


class MutableFillReader:
    def __init__(self, rows=()) -> None:
        self.rows = list(rows)

    async def fills(self, account_id, symbol, window, request_budget=8):
        rows = tuple(
            r for r in self.rows if r.symbol == symbol and window.start <= r.time <= window.end
        )
        return WindowRead(rows, (window,), (), (), 1)


def manual_clock(values):
    it = iter(values)
    return lambda: next(it)


async def seed_accounts(db: Database, *names: str) -> None:
    for name in names:
        await AccountRepo(db).upsert(name, "follower", name, name)


@asynccontextmanager
async def open_history_db(tmp_path, name: str, *accounts: str):
    async with Database(tmp_path / name) as database:
        await database.migrate()
        await seed_accounts(database, *accounts)
        yield database


@pytest.fixture
async def storage(db: Database):
    await seed_accounts(db, "a", "b")
    return db, HistoryRepository(db), HistoryScope("a", "testnet")
