from __future__ import annotations

from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import PositionSeed
from tests.unit.history.conftest import fill, project, repro_rows


class TestProjector:
    async def test_increase_partial_close_and_final_close_aggregate_own_result(self):
        (ep,) = project(repro_rows(), sources={n: "copy" for n in range(1, 5)})
        assert ep.average_entry == D(110) and ep.average_exit == D(400) / D(3)
        assert ep.realized_pnl_gross == D(70) and ep.remaining_qty == 0
        assert ep.closed_at == 4 and ep.source == "copy"
        assert [a.role for a in ep.allocations] == ["entry", "entry", "exit", "exit"]

    def test_flip_splits_quantity_and_assigns_realized_pnl_only_to_closed_leg(self):
        long, short = project([fill(1, "BUY", "2"), fill(2, "SELL", "3", "110", "20")])
        assert long.exit_qty == D(2) and long.realized_pnl_gross == D(20)
        assert short.entry_qty == D(1) and short.remaining_qty == D(1)
        assert short.direction == "short" and short.realized_pnl_gross == 0
        assert long.public_ref != short.public_ref
        assert long.allocations[-1].quantity + short.allocations[0].quantity == D(3)

    def test_hedge_short_buy_is_reduction_not_new_long(self):
        rows = [fill(1, "SELL", "2", leg="SHORT"), fill(2, "BUY", "1", "90", "10", leg="SHORT")]
        (ep,) = project(rows, {PosSide.SHORT: PositionSeed(D(0))})
        assert ep.direction == "short" and ep.remaining_qty == D(1) and ep.exit_qty == D(1)

    def test_hedge_legs_remain_independent(self):
        rows = [fill(1, "BUY", "2", leg="LONG"), fill(2, "SELL", "3", leg="SHORT")]
        seeds = {PosSide.LONG: PositionSeed(D(0)), PosSide.SHORT: PositionSeed(D(0))}
        assert {e.direction: e.remaining_qty for e in project(rows, seeds)} == {
            "long": D(2),
            "short": D(3),
        }

    def test_projection_still_requires_fills_of_the_seeded_book(self):
        with pytest.raises(ValueError, match="no authoritative seed"):
            project([fill(1, "BUY", "1", leg="LONG")])

    def test_known_existing_seed_partial_until_flat_then_next_episode_complete(self):
        rows = [fill(1, "SELL", "2", "110", "20"), fill(2, "BUY", "1")]
        first, second = project(rows, {PosSide.BOTH: PositionSeed(D(2), "placeholder")})
        assert first.public_ref == "placeholder" and first.opened_at is None
        assert first.average_entry is None and first.quality == "partial_history"
        assert first.closed_at == 1 and second.quality == "complete"

    def test_unknown_seed_never_guesses_flat_from_equal_buys_and_sells(self):
        rows = [fill(1, "BUY", "2"), fill(2, "SELL", "2", "110", "20")]
        (ep,) = project(rows, {PosSide.BOTH: PositionSeed(None, "unknown-position")})
        assert ep.remaining_qty is None and ep.closed_at is None
        assert ep.entry_qty == 0 and ep.exit_qty == 0 and ep.realized_pnl_gross == D(20)
        assert all(a.role == "unknown" for a in ep.allocations)

    def test_sort_and_deduplicate_without_double_counting(self):
        a, b = fill(1, "BUY", "2"), fill(2, "SELL", "1", "110", "10")
        assert project([b, a, a]) == project([a, b])

    @pytest.mark.parametrize(
        "rows",
        [[fill(1, "BUY", "1", pnl="2")], [fill(1, "BUY", "1"), fill(1, "BUY", "2")]],
        ids=["opening_with_pnl", "conflicting_duplicate_id"],
    )
    def test_inconsistent_facts_rejected(self, rows):
        with pytest.raises(ValueError):
            project(rows)

    def test_hedge_overclose_requires_gap_reconciliation(self):
        with pytest.raises(ValueError, match="gap"):
            project([fill(1, "SELL", "2", leg="LONG")], {PosSide.LONG: PositionSeed(D(0))})

    def test_copy_external_mix_and_unknown_stay_honest(self):
        rows = [fill(1, "BUY", "1"), fill(2, "BUY", "1")]
        assert project(rows, sources={1: "copy", 2: "external"})[0].source == "mixed"
        assert project(rows, sources={1: "copy"})[0].source == "unknown"
