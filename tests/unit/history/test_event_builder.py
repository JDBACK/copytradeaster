from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.event_builder import episode_events
from copytradeaster.history.models import EpisodeTransition, PositionSeed, ProjectionResult
from copytradeaster.storage.events import StoredEvent, UserEvent
from copytradeaster.storage.history import HistoryScope
from tests.unit.history.conftest import FOUR_KINDS, fill, project_tx, repro_rows

RECORDED, ACCT, ENV = 1000, "acct", "testnet"
SCOPE = HistoryScope(ACCT, ENV)


def by_id(*fills):
    return {r.trade_id: r for r in fills}


def published(result):
    return {ep.public_ref: ep for ep in result.episodes}


def derive(
    old, result, fills, eligible=True, existing=(), recorded=RECORDED, floor=None, acct=ACCT
):
    return episode_events(
        old,
        result,
        fills,
        list(existing),
        account_id=acct,
        environment=ENV,
        notify_eligible=eligible,
        recorded_at=recorded,
        rollout_floor_ms=floor,
    )


def derive_rows(rows, old_rows=None, **kw):
    old = published(project_tx(old_rows)) if old_rows is not None else {}
    return derive(old, project_tx(rows), by_id(*rows), **kw)


def stored_row(seq, ref, kind, occurred, key, scope=SCOPE):
    ev = UserEvent(f"legacy-{seq}", kind, ref, occurred, occurred, {"symbol": "BTCUSDT"}, key, True)
    return StoredEvent(scope, ev, seq)


def persist(drafts, start=1):
    def _ev(i, d):
        return UserEvent(
            f"e{i}",
            d.kind,
            d.trade_ref,
            d.occurred_at,
            d.recorded_at,
            dict(d.facts),
            d.dedup_key,
            d.notify_eligible,
        )

    return [StoredEvent(SCOPE, _ev(start + i, d), start + i) for i, d in enumerate(drafts)]


class TestTransitions:
    def test_open_emits_its_own_quantity_and_price_with_stable_key(self):
        rows = [fill(1, "BUY", "2")]
        (d,) = derive_rows(rows)
        assert d.kind == "POSITION_OPENED" and d.notify_eligible is True
        assert d.occurred_at == 1 and d.recorded_at == RECORDED
        assert d.dedup_key == f"hist1:fill:{ACCT}:{ENV}:BTCUSDT:1:entry:0"
        assert d.facts["symbol"] == "BTCUSDT" and d.facts["direction"] == "long"
        assert d.facts["entry_qty"] == "2" and d.facts["entry_price"] == "100"
        assert d.facts["quality"] == "complete" and d.facts["source"] == "unknown"
        assert [x.dedup_key for x in derive_rows(rows, eligible=False)] == [d.dedup_key]

    def test_repeat_projection_emits_nothing(self):
        rows = [fill(1, "BUY", "2")]
        assert derive_rows(rows, rows) == []

    def test_increase_emits_added_quantity_with_fill_price(self):
        first, second = fill(1, "BUY", "2"), fill(2, "BUY", "1", "130")
        (d,) = derive_rows([first, second], [first])
        assert d.kind == "POSITION_INCREASED" and d.occurred_at == 2
        assert d.facts["added_qty"] == "1" and d.facts["price"] == "130"
        assert d.facts["remaining_qty"] == "3"
        assert d.dedup_key == f"hist1:fill:{ACCT}:{ENV}:BTCUSDT:2:entry:0"

    def test_partial_reduction_emits_own_gross_and_remainder(self):
        rows = [fill(1, "BUY", "2"), fill(2, "BUY", "1", "130"), fill(3, "SELL", "1", "120", "10")]
        (d,) = derive_rows(rows, rows[:2])
        assert d.kind == "POSITION_REDUCED" and d.occurred_at == 3
        assert d.facts["closed_qty"] == "1" and d.facts["close_price"] == "120"
        assert d.facts["realized_gross"] == "10" and d.facts["remaining_qty"] == "2"

    def test_full_close_emits_open_and_single_close_with_result(self):
        opened, closed = derive_rows([fill(1, "BUY", "2"), fill(2, "SELL", "2", "140", "60")])
        assert opened.kind == "POSITION_OPENED" and closed.kind == "POSITION_CLOSED"
        assert opened.trade_ref == closed.trade_ref
        assert opened.facts["entry_qty"] == "2" and opened.facts["entry_price"] == "100"
        assert closed.facts["realized_gross"] == "60" and closed.facts["duration_ms"] == 1
        assert closed.facts["entry_price"] == "100" and closed.facts["exit_price"] == "140"
        assert closed.dedup_key == f"hist1:fill:{ACCT}:{ENV}:BTCUSDT:2:exit:0"

    def test_close_after_earlier_publication_emits_only_close(self):
        buy, sell = fill(1, "BUY", "2"), fill(2, "SELL", "2", "140", "60")
        (d,) = derive_rows([buy, sell], [buy])
        assert d.kind == "POSITION_CLOSED" and d.occurred_at == 2

    def test_flip_closes_old_and_opens_new_without_guessed_link(self):
        buy, over = fill(1, "BUY", "2"), fill(2, "SELL", "3", "110", "20")
        drafts = derive_rows([buy, over], [buy])
        assert sorted(d.kind for d in drafts) == ["POSITION_CLOSED", "POSITION_OPENED"]
        opened = next(d for d in drafts if d.kind == "POSITION_OPENED")
        closed = next(d for d in drafts if d.kind == "POSITION_CLOSED")
        assert opened.trade_ref != closed.trade_ref and opened.facts["direction"] == "short"
        assert opened.dedup_key == f"hist1:fill:{ACCT}:{ENV}:BTCUSDT:2:entry:0"
        assert closed.dedup_key == f"hist1:fill:{ACCT}:{ENV}:BTCUSDT:2:exit:0"

    def test_repro_batch_yields_open_increase_reduce_close(self):
        opened, increased, reduced, closed = derive_rows(repro_rows())
        assert [d.kind for d in (opened, increased, reduced, closed)] == FOUR_KINDS
        assert (opened.facts["entry_qty"], opened.facts["entry_price"]) == ("2", "100")
        assert (increased.facts["added_qty"], increased.facts["price"]) == ("1", "130")
        assert reduced.facts["realized_gross"] == "10" and reduced.facts["remaining_qty"] == "2"
        assert closed.facts["entry_qty"] == "3" and closed.facts["realized_gross"] == "70"

    def test_sequential_publications_match_single_batch(self):
        rows = repro_rows()
        batch = derive_rows(rows)
        seq = [
            d for w in range(1, 5) for d in derive_rows(rows[:w], rows[: w - 1] if w > 1 else None)
        ]
        assert [(d.kind, d.dedup_key) for d in seq] == [(d.kind, d.dedup_key) for d in batch]
        assert [d.facts for d in seq] == [d.facts for d in batch]


class TestPolicyAndValidation:
    def test_stale_fact_at_fresh_frontier_is_recorded_without_push(self):
        drafts = derive_rows(repro_rows(), recorded=10_000_000)
        assert [d.kind for d in drafts] == FOUR_KINDS and [d.notify_eligible for d in drafts] == [
            False
        ] * 4

    def test_future_fact_never_pushes(self):
        (d,) = derive_rows([fill(1, "BUY", "2")], recorded=0)
        assert d.kind == "POSITION_OPENED" and d.notify_eligible is False

    def test_rollout_floor_silences_older_facts_only(self):
        drafts = derive_rows(repro_rows(), floor=3)
        assert [d.notify_eligible for d in drafts] == [False, False, True, True]

    def test_legacy_lineage_is_rederived_and_linked_silently(self):
        rows = repro_rows()
        res = project_tx(rows)
        ref = res.episodes[0].public_ref
        legacy = [
            stored_row(1, ref, "POSITION_OPENED", 1, f"evt:open:{ref}"),
            stored_row(2, ref, "POSITION_CLOSED", 4, f"evt:close:{ref}"),
        ]
        drafts = derive(published(res), res, by_id(*rows), existing=legacy)
        assert [d.kind for d in drafts] == [*FOUR_KINDS, "HISTORY_CORRECTED"]
        assert (drafts[0].facts["entry_qty"], drafts[0].facts["entry_price"]) == ("2", "100")
        corr = drafts[-1]
        assert corr.trade_ref == ref and corr.notify_eligible is False
        assert corr.occurred_at == 4 and corr.recorded_at == RECORDED
        assert corr.dedup_key == f"hist1:corrected:{ACCT}:{ENV}:BTCUSDT:{ref}"
        assert corr.facts["symbol"] == "BTCUSDT" and corr.facts["superseded_count"] == 2
        assert "legacy-1" in corr.facts["superseded_event_refs"]

    def test_correction_links_only_once(self):
        rows = repro_rows()
        res = project_tx(rows)
        ref = res.episodes[0].public_ref
        legacy = [stored_row(1, ref, "POSITION_OPENED", 1, f"evt:open:{ref}")]
        first = derive(published(res), res, by_id(*rows), existing=legacy)
        assert first[-1].kind == "HISTORY_CORRECTED"
        again = derive(published(res), res, by_id(*rows), existing=[*legacy, *persist(first[-1:])])
        assert [d.kind for d in again] == FOUR_KINDS

    def test_modern_rows_make_republish_a_noop(self):
        rows = repro_rows()
        res = project_tx(rows)
        drafts = derive({}, res, by_id(*rows))
        assert derive(published(res), res, by_id(*rows), existing=persist(drafts)) == []

    @pytest.mark.parametrize(
        ("rows", "seed", "eligible"),
        [
            ([], {PosSide.BOTH: PositionSeed(D(2), "placeholder")}, True),
            ([fill(1, "BUY", "2")], {PosSide.BOTH: PositionSeed(None, "unknown-position")}, False),
        ],
        ids=["placeholder_without_fills", "unknown_seed_allocations"],
    )
    def test_unanchored_seeds_emit_nothing(self, rows, seed, eligible):
        res = project_tx(rows, seed)
        assert res.transitions == ()
        if not rows:
            assert len(res.episodes) == 1 and res.episodes[0].allocations == ()
        assert derive({}, res, by_id(*rows), eligible=eligible) == []

    @pytest.mark.parametrize(
        ("case", "match"),
        [
            ("bad_rollout_floor", "rollout_floor_ms"),
            ("bad_scope", "scope"),
            ("foreign_scope", "scope mismatch"),
            ("missing_fill", "proven fact"),
            ("bad_recorded_at", "recorded_at"),
            ("scope_change", "scope"),
            ("orphan_transition", "without a projected episode"),
        ],
    )
    def test_invalid_inputs_rejected(self, case, match):
        rows = [fill(1, "BUY", "2")]
        res, ep = project_tx(rows), project_tx(rows).episodes[0]
        m = by_id(*rows)
        foreign = stored_row(
            1, ep.public_ref, "POSITION_OPENED", 1, "evt:open:x", HistoryScope("other", ENV)
        )
        moved = ProjectionResult((replace(ep, symbol="ETHUSDT"),), res.transitions)
        tx = EpisodeTransition(
            "ghost", "BTCUSDT", PosSide.BOTH, 9, 9, "entry", 9, D(1), D(1), D(100), D(0)
        )
        actions = {
            "bad_rollout_floor": lambda: derive({}, res, m, floor=-1),
            "bad_scope": lambda: derive({}, res, m, acct=""),
            "foreign_scope": lambda: derive({}, res, m, existing=[foreign]),
            "missing_fill": lambda: derive({}, res, {}),
            "bad_recorded_at": lambda: derive({}, res, m, recorded=-1),
            "scope_change": lambda: derive({ep.public_ref: ep}, moved, m),
            "orphan_transition": lambda: derive(
                {}, ProjectionResult((), (tx,)), by_id(fill(9, "BUY", "1"))
            ),
        }
        with pytest.raises(ValueError, match=match):
            actions[case]()
