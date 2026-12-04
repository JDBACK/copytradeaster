from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from copytradeaster.application import models as am
from copytradeaster.application import trade_views as tv
from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed
from copytradeaster.storage.episodes import AllocatedFill, StoredEpisode
from copytradeaster.storage.events import StoredEvent, UserEvent
from copytradeaster.storage.history import HistoryScope
from tests.unit.history.conftest import FOUR_KINDS, fill, project

_TRADE_KINDS = {*FOUR_KINDS, "PROTECTION_SET", "PROTECTION_CHANGED", "PROTECTION_UNCONFIRMED"}
_SYS_A = {"HISTORY_CORRECTED", "RISK_CHANGED", "COPY_PAUSED", "COPY_RESUMED"}
_SYSTEM_KINDS = {*_SYS_A, "CONNECTIVITY_LOST", "CONNECTIVITY_RESTORED", "ENTRY_SKIPPED"}
_BASE_SUMMARY = am.PositionSummaryDTO(
    "BTCUSDT",
    am.PositionSide.LONG,
    D("0.012"),
    D("62400"),
    D("63433.3"),
    D("12.40"),
    20,
    am.PositionProtectionState.PROTECTED,
)


def summary(**ov: Any) -> am.PositionSummaryDTO:
    return replace(_BASE_SUMMARY, **ov) if ov else _BASE_SUMMARY


def test_open_trade_card_uses_remainder_and_no_net():
    (ep,) = project([fill(1, "BUY", "2")])
    item = tv.present_trade(ep, quantity_asset="BTC")
    assert item.state.value == "open" and item.side is am.PositionSide.LONG
    assert item.executed_qty == "2" and item.realized_pnl_gross_usdt == "0"
    assert item.net_pnl_usdt is None and item.quality.value == "complete"
    assert item.quantity_asset == "BTC" and item.closed_at is None
    assert item.opened_at == datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=1)


def test_closed_trade_card_uses_exit_total_and_duration():
    episodes = project([fill(1, "BUY", "2"), fill(2, "SELL", "2", "140", "60")])
    closed = next(ep for ep in episodes if ep.closed_at is not None)
    item = tv.present_trade(closed, quantity_asset=None)
    assert item.state.value == "closed" and item.executed_qty == "2"
    assert item.realized_pnl_gross_usdt == "60" and item.quantity_asset is None
    detail = tv.present_trade_detail(StoredEpisode(closed, 3), quantity_asset=None)
    assert detail.trade.trade_ref == closed.public_ref and detail.result_state == "gross_only"
    assert (detail.entry_qty, detail.exit_qty, detail.remaining_qty) == ("2", "2", "0")
    assert detail.average_entry == "100" and detail.average_exit == "140"
    assert detail.duration_ms == 1 and detail.revision == 3


def test_unknown_direction_and_partial_quality_stay_honest():
    (ep,) = project([fill(1, "BUY", "2")], seed=None)
    assert tv.episode_side(ep.direction) in (am.PositionSide.LONG, None)
    assert tv.present_trade(ep, quantity_asset="BTC").source.value == "unknown"


def test_partial_placeholder_reports_proven_remainder():
    (ep,) = project([], seed={PosSide.BOTH: PositionSeed(D(2), "placeholder")}, sources={})
    item = tv.present_trade(ep, quantity_asset="BTC")
    assert item.executed_qty == "2" and item.quality.value == "partial_history"
    assert item.side is am.PositionSide.LONG and item.opened_at is None


def test_unproven_remainder_stays_none_not_zero():
    (ep,) = project([fill(1, "BUY", "2")])
    item = tv.present_trade(replace(ep, remaining_qty=None), quantity_asset="BTC")
    assert item.state.value == "open" and item.executed_qty is None


def test_fill_and_event_presenters_keep_ids_and_kinds():
    af = AllocatedFill(
        "ref-1", "1", "1", "BUY", "BOTH", D("2"), D("100"), D("0"), 1, "entry", D("2"), D("0")
    )
    f = tv.present_allocated_fill(af)
    assert (f.trade_id, f.order_id, f.side, f.quantity) == ("1", "1", "BUY", "2")
    assert f.allocated_quantity == "2" and f.role == "entry"
    assert f.allocated_realized_pnl == "0" and f.position_side == "BOTH"
    ev = UserEvent("e1", "POSITION_OPENED", "t1", 60000, 61000, {"symbol": "BTCUSDT"}, "k", True)
    item = tv.present_event(StoredEvent(HistoryScope("a", "testnet"), ev, seq=7))
    assert item.event_ref == "e1" and item.kind == "POSITION_OPENED"
    assert item.occurred_at == datetime(1970, 1, 1, 0, 1, tzinfo=UTC)


def test_overview_aggregates_proven_snapshot_only():
    missing = am.PositionProtectionState.MISSING_STOP
    rows = [
        summary(),
        summary(symbol="ETHUSDT", unrealized_profit=D("-2.40")),
        summary(symbol="SOLUSDT", protection_state=missing),
    ]
    as_of = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    ov = tv.build_overview(
        rows, available_usdt=D("1240"), as_of=as_of, freshness=am.SnapshotFreshness.FRESH
    )
    assert ov.unrealized_pnl_usdt == "22.4" and ov.available_usdt == "1240"
    assert ov.risk_coverage.value == "complete"


def test_overview_stale_marks_partial_and_missing_available():
    ov = tv.build_overview(
        [summary()], available_usdt=None, as_of=None, freshness=am.SnapshotFreshness.STALE
    )
    assert ov.risk_coverage.value == "partial" and ov.available_usdt is None and ov.as_of is None


def test_feed_kinds_split_trade_and_system():
    assert set(tv.feed_kinds(am.ActivityFilter.TRADE) or ()) == _TRADE_KINDS
    assert set(tv.feed_kinds(am.ActivityFilter.SYSTEM) or ()) == _SYSTEM_KINDS
    assert tv.feed_kinds(am.ActivityFilter.ALL) is None
    assert tv.quantity_assets(["BTCUSDT", "ETHUSDT"], {"BTCUSDT": "BTC"}) == {
        "BTCUSDT": "BTC",
        "ETHUSDT": None,
    }


def test_bad_history_time_rejected():
    (ep,) = project([fill(1, "BUY", "2")])
    with pytest.raises(ValueError, match="nonnegative integer"):
        tv.present_trade(replace(ep, opened_at=-1), quantity_asset=None)


def test_risk_budget_steps_cover_the_whole_grid_exactly():
    steps = tv.risk_budget_steps(
        D("1240"), min_percent=D("0.005"), max_percent=D("0.05"), step=D("0.005")
    )
    assert len(steps) == 10
    assert (steps[0].risk_percent, steps[0].budget_usdt) == (D("0.005"), D("6.200"))
    assert (steps[-1].risk_percent, steps[-1].budget_usdt) == (D("0.05"), D("62.000"))
    assert next(s for s in steps if s.risk_percent == D("0.02")).budget_usdt == D("24.80")


@pytest.mark.parametrize(
    ("available", "minimum", "maximum", "step"),
    [
        (D("NaN"), D("0.005"), D("0.05"), D("0.005")),
        (D("-1"), D("0.005"), D("0.05"), D("0.005")),
        (D("1240"), D("0.05"), D("0.005"), D("0.005")),
        (D("1240"), D("0.005"), D("0.05"), D("0")),
    ],
    ids=["nan_available", "negative_available", "inverted_bounds", "zero_step"],
)
def test_risk_budget_steps_reject_invalid_ranges(available, minimum, maximum, step):
    with pytest.raises(ValueError):
        tv.risk_budget_steps(available, min_percent=minimum, max_percent=maximum, step=step)
