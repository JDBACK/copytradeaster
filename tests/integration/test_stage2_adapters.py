from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from copytradeaster.app import App
from copytradeaster.application.adapters import build_stage2_composition
from copytradeaster.application.models import ActivityFilter
from copytradeaster.application.trade_views import feed_kinds
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import AccountRepo
from tests.conftest import make_settings


async def test_real_app_composition_exposes_stage2_adapters(db: Database, tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, name="stage2-composition", encryption_key="11" * 32)
    app = App(cfg, db=db)
    try:
        composition = build_stage2_composition(app, admin_ids=[])
        assert composition.runtime.testnet is True
        assert composition.runtime.ready is False
        assert composition.application is not None
        assert await composition.runtime.is_account_registered("tg-missing") is False
    finally:
        await app.stop()


async def test_real_feed_page_filters_kinds_in_sql_before_limit(db: Database) -> None:
    events = EventRepository(db)
    scope = HistoryScope("acct-1", "testnet")
    await AccountRepo(db).upsert("acct-1", "follower", "acct-1", "0x" + "1" * 40)
    base_ms = int(datetime(2026, 9, 2, 10, 0, tzinfo=UTC).timestamp() * 1000)

    specs = [(f"trd-{i:02d}", "POSITION_CLOSED") for i in range(14)] + [
        (f"sys-{i:02d}", "ENTRY_SKIPPED") for i in range(14)
    ]
    for pos, (name, kind) in enumerate(specs):
        await events.record(
            scope,
            kind=kind,
            occurred_at=base_ms + pos,
            recorded_at=base_ms + pos,
            facts={"symbol": "BTCUSDT"},
            dedup_key=f"feed:{name}",
            trade_ref="ref-1" if kind == "POSITION_CLOSED" else None,
            notify_eligible=False,
        )

    limit = 11
    unfiltered, pinned = await events.list_feed_page(scope, high_water=None, limit=limit)
    assert len(unfiltered) == limit
    assert {row.event.kind for row in unfiltered} == {"ENTRY_SKIPPED"}

    trade, _ = await events.list_feed_page(
        scope, kinds=feed_kinds(ActivityFilter.TRADE), high_water=pinned, limit=limit
    )
    assert len(trade) == limit, "trade rows beyond the general window were hidden"
    assert {row.event.kind for row in trade} == {"POSITION_CLOSED"}

    system, _ = await events.list_feed_page(
        scope, kinds=feed_kinds(ActivityFilter.SYSTEM), high_water=pinned, limit=limit
    )
    assert len(system) == limit
    assert {row.event.kind for row in system} == {"ENTRY_SKIPPED"}

    every = await events.list_owned(scope)
    assert len(every) == 28
    for activity_filter in (ActivityFilter.TRADE, ActivityFilter.SYSTEM):
        kinds = feed_kinds(activity_filter)
        assert kinds is not None
        selected, _ = await events.list_feed_page(scope, kinds=kinds, limit=200)
        assert {row.event.event_ref for row in selected} == {
            row.event.event_ref for row in every if row.event.kind in kinds
        }
