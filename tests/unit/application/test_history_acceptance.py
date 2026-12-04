from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from copytradeaster.application.models import TradeUnavailableError
from copytradeaster.domain.models import PosSide
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window
from copytradeaster.notifications.delivery import recover_user_events_durable
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.storage import episodes as ep_mod
from copytradeaster.storage import events as ev_mod
from copytradeaster.storage import history as hist_mod
from copytradeaster.storage.database import Database
from tests.support import make_fill
from tests.unit.application import test_history_contracts as hc
from tests.unit.history.conftest import FOUR_KINDS, ZERO_SEED, commit_fills

FLOOR_MS = int(datetime(2026, 9, 5, 12, 0, tzinfo=UTC).timestamp() * 1000)


async def _recover(db: Database, scope: hist_mod.HistoryScope):
    router = NotificationRouter(db, admin_ids=[100])
    return await recover_user_events_durable(
        db, router, ev_mod.EventRepository(db), [scope], rollout_floor_ms=FLOOR_MS
    )


@pytest.fixture
async def accepted_trade(db: Database):
    _, _, svc = await hc.init_history_env(db)
    hist = hist_mod.HistoryRepository(db)
    live = (
        make_fill(1, "BUY", "2", "100", "0", t=FLOOR_MS - 3000),
        make_fill(2, "BUY", "1", "130", "0", t=FLOOR_MS - 2000),
        make_fill(3, "SELL", "1", "140", "10", t=FLOOR_MS - 1000),
        make_fill(4, "SELL", "2", "140", "60", t=FLOOR_MS),
    )
    win = Window(FLOOR_MS - 5000, FLOOR_MS)
    await commit_fills(hist, hc.SCOPE, live, win, checked_at=3)
    proj = HistoryProjection(hist, ep_mod.EpisodeRepository(db), ev_mod.EventRepository(db))
    kw = {"seeds": ZERO_SEED, "ending": {PosSide.BOTH: D(0)}, "recorded_at": FLOOR_MS + 1}
    (stored,) = await proj.publish_window(hc.SCOPE, "BTCUSDT", win, notify_eligible=True, **kw)
    return db, svc, stored.episode.public_ref


async def test_all_surfaces_share_one_ref_and_facts(accepted_trade):
    db, svc, ref = accepted_trade
    (item,) = (await svc.trades(hc.USER_ID, period="all")).items
    detail = await svc.trade(hc.USER_ID, ref)
    items = (await svc.activity_feed(hc.USER_ID)).items
    feed = next(i for i in items if i.kind == "POSITION_CLOSED")
    report = await _recover(db, hc.SCOPE)
    row = await db.fetchone("SELECT * FROM notification_outbox WHERE kind='user.POSITION_CLOSED'")
    assert report.recovered == 4
    assert item.trade_ref == detail.trade.trade_ref == feed.trade_ref == row["trade_ref"] == ref
    assert item.executed_qty == detail.trade.executed_qty == "3"
    assert detail.average_entry == "110" and detail.average_exit == "140"
    assert item.realized_pnl_gross_usdt == detail.trade.realized_pnl_gross_usdt == "70"
    assert feed.facts["realized_gross"] == "70"
    assert feed.facts["entry_price"] == "110" and feed.facts["exit_price"] == "140"
    stored_kinds = {r.event.kind for r in await ev_mod.EventRepository(db).list_owned(hc.SCOPE)}
    assert stored_kinds == set(FOUR_KINDS)


async def test_foreign_user_sees_nothing_on_any_surface(accepted_trade):
    db, svc, ref = accepted_trade
    assert (await svc.trades(hc.OTHER_ID)).items == ()
    with pytest.raises(TradeUnavailableError):
        await svc.trade(hc.OTHER_ID, ref)
    assert (await svc.activity_feed(hc.OTHER_ID)).items == ()
    assert (await _recover(db, hist_mod.HistoryScope("h2", "testnet"))).recovered == 0
