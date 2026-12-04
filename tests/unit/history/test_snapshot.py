from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.snapshot import infer_starting_seeds
from tests.unit.history import conftest as h


def _snap(row=None):
    return h.boundary(row or h.position(update_time=10), started=99, received=100)


class TestSnapshot:
    def test_unchanged_position_brackets_history_cutoff(self):
        before = _snap()
        before.prove_unchanged(replace(before, request_started=2200, response_received=2201), 100)

    def test_round_trip_same_quantity_but_new_update_time_rejected(self):
        before = _snap()
        after = replace(
            _snap(h.position(update_time=120)), request_started=2200, response_received=2201
        )
        with pytest.raises(HistoryReconciliationError, match="changed"):
            before.prove_unchanged(after, 100)

    def test_missing_timestamp_cannot_certify_snapshot(self):
        with pytest.raises(HistoryReconciliationError):
            _snap(h.position(update_time=None))

    def test_future_cutoff_not_yet_elapsed_rejected(self):
        before = _snap()
        with pytest.raises(HistoryReconciliationError, match="bracketed"):
            before.prove_unchanged(replace(before, request_started=200, response_received=201), 100)

    def test_seed_inferred_only_as_quantity_preserves_unknown_entry_for_nonzero_start(self):
        rows = [h.fill(1, "SELL", "1", pnl="10")]
        seeds = infer_starting_seeds(_snap(), h.W0, rows, placeholder_ref=lambda _l: "existing")
        assert seeds[PosSide.BOTH].quantity == D(2) and seeds[PosSide.BOTH].public_ref == "existing"

    def test_duplicate_fill_does_not_change_inferred_start(self):
        t = h.fill(1, "BUY", "1")
        seeds = infer_starting_seeds(_snap(), h.W0, [t, t], placeholder_ref=lambda _l: "x")
        assert seeds[PosSide.BOTH].quantity == 0

    def test_other_position_mode_book_fills_stay_out_of_the_walk(self):
        rows = [
            h.fill(1, "BUY", "1"),
            h.fill(2, "BUY", "2", leg="LONG"),
            h.fill(3, "SELL", "2", "110", "10", leg="LONG"),
        ]
        hb = h.hedge_boundary(started=99, received=100)
        seeds = infer_starting_seeds(hb, h.W0, rows, placeholder_ref=lambda _l: "existing")
        assert {leg: s.quantity for leg, s in seeds.items()} == {
            PosSide.LONG: D(0),
            PosSide.SHORT: D(0),
        }

    def test_foreign_symbol_fill_still_refuses_the_walk(self):
        rows = [h.fill(1, "BUY", "1", sym="ETHUSDT")]
        with pytest.raises(HistoryReconciliationError, match="symbol"):
            infer_starting_seeds(_snap(), h.W0, rows, placeholder_ref=lambda _l: "x")
