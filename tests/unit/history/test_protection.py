from __future__ import annotations

from decimal import Decimal as D

import pytest

from copytradeaster.domain.models import PosSide
from copytradeaster.history.protection import BaselineSlot, ProtectionFact, protection_events

RECORDED = 5000
BASE_FACTS = {
    "symbol": "BTCUSDT",
    "slot": "stop",
    "command_key": "cmd-place",
    "command_created_at": "2026-09-01T00:00:00+00:00",
    "time_source": "observation",
}


def _pf(coid, kind, status, at, price, slot_name, leg=None, cmd=None, created=None, **kw):
    return ProtectionFact(
        coid,
        kind,
        status,
        at,
        D(price) if price else None,
        slot_name,
        leg=leg,
        command_key=cmd,
        command_created_at=created,
        **kw,
    )


def place(
    coid, kind="PLACE_STOP", price="100", at=60, status="NEW", leg=PosSide.BOTH, command="cmd-place"
):
    sn = "stop" if kind == "PLACE_STOP" else "take_profit"
    return _pf(coid, kind, status, at, price, sn, leg, command, "2026-09-01T00:00:00+00:00")


def cancel(coid, slot_name="stop", price="100", at=70, leg=PosSide.BOTH, command="cmd-cancel"):
    return _pf(
        coid,
        "CANCEL_ORDER",
        "CANCELED",
        at,
        price,
        slot_name,
        leg,
        command,
        "2026-09-01T00:00:01+00:00",
    )


def slot(price, coid, leg=PosSide.BOTH, command="cmd-place"):
    return (leg.value, "stop"), BaselineSlot(
        D(price), coid, leg=leg, command_key=command, observed_at=10
    )


def derive(baseline, facts, eligible=True):
    return protection_events(
        "BTCUSDT", dict(baseline), facts, recorded_at=RECORDED, notify_eligible=eligible
    )


def _bad_pf(kind="PLACE_STOP", slot_name="stop", leg=PosSide.BOTH, **kw):
    return _pf("ct-x", kind, "NEW", 60, "100", slot_name, leg, **kw)


def _bs(coid, leg=PosSide.BOTH):
    return BaselineSlot(D(100), coid, leg=leg)


class TestProtectionEvents:
    def test_first_placement_sets_level_with_stable_key(self):
        (d,) = derive({}, [place("ct-s1")])
        assert d.kind == "PROTECTION_SET" and d.trade_ref is None and d.notify_eligible is True
        assert d.occurred_at == 60 and d.recorded_at == RECORDED
        assert d.dedup_key == "evt:prot:PROTECTION_SET:BTCUSDT:ct-s1"
        assert d.facts == {**BASE_FACTS, "new_price": "100", "leg": "BOTH"}

    def test_same_price_replacement_is_silent_but_price_move_changes(self):
        first, base = derive({}, [place("ct-s1")]), dict([slot("100", "ct-s1")])
        assert derive(base, [place("ct-s2", at=70)]) == []
        (changed,) = derive(base, [place("ct-s2", price="110", at=70)])
        assert changed.kind == "PROTECTION_CHANGED" and changed.facts["leg"] == "BOTH"
        assert (changed.facts["old_price"], changed.facts["new_price"]) == ("100", "110")
        assert first[0].dedup_key != changed.dedup_key

    def test_replace_pair_emits_single_change_and_stale_cancel_is_silent(self):
        (changed,) = derive(dict([slot("100", "ct-s1")]), [place("ct-s2", price="110", at=70)])
        assert changed.kind == "PROTECTION_CHANGED"
        assert derive(dict([slot("110", "ct-s2")]), [cancel("ct-s1", at=80)]) == []

    def test_cancel_of_tracked_order_without_replacement_unconfirms(self):
        (d,) = derive(dict([slot("100", "ct-s1")]), [cancel("ct-s1", at=80)])
        assert d.kind == "PROTECTION_UNCONFIRMED" and d.occurred_at == 80
        assert d.facts["last_price"] == "100" and d.facts["leg"] == "BOTH"

    def test_linked_cancel_seeds_baseline_from_replaced_command(self):
        (d,) = derive({}, [cancel("ct-old", price="90", at=80)])
        assert d.kind == "PROTECTION_UNCONFIRMED" and d.facts["last_price"] == "90"

    def test_unattributed_cancel_and_failed_placement_emit_nothing(self):
        ghost = ProtectionFact("ct-ghost", "CANCEL_ORDER", "CANCELED", 70, None, None)
        assert derive({}, [ghost]) == []
        assert derive({}, [place("ct-bad", status="REJECTED")]) == []
        assert derive({}, [place("ct-free", price=None)]) == []

    def test_unknown_leg_cancel_never_claims_tracked_slot(self):
        base = dict([slot("100", "ct-s1")])
        ghost = ProtectionFact("ct-ghost", "CANCEL_ORDER", "CANCELED", 80, D(100), "stop")
        assert ghost.leg is None and derive(base, [ghost]) == []
        (changed,) = derive(base, [place("ct-s2", price="110", at=90)])
        assert changed.kind == "PROTECTION_CHANGED" and changed.facts["old_price"] == "100"

    def test_legs_converge_independently(self):
        p_long = place("ct-long", price="90", at=60, leg=PosSide.LONG)
        p_short = place("ct-short", price="110", at=61, leg=PosSide.SHORT)
        drafts = derive({}, [p_long, p_short])
        assert [d.kind for d in drafts] == ["PROTECTION_SET", "PROTECTION_SET"]
        assert [(d.facts["leg"], d.facts["new_price"]) for d in drafts] == [
            ("LONG", "90"),
            ("SHORT", "110"),
        ]
        base = dict([slot("90", "ct-long", PosSide.LONG), slot("110", "ct-short", PosSide.SHORT)])
        (changed,) = derive(base, [place("ct-long2", price="95", at=70, leg=PosSide.LONG)])
        assert changed.kind == "PROTECTION_CHANGED"
        assert changed.facts == {**BASE_FACTS, "old_price": "90", "new_price": "95", "leg": "LONG"}

    def test_slots_are_independent_and_take_profit_supported(self):
        (taken,) = derive({}, [place("ct-t1", kind="PLACE_TP", price="120")])
        assert taken.kind == "PROTECTION_SET" and taken.facts["slot"] == "take_profit"
        tp = place("ct-t1", kind="PLACE_TP", price="120", at=70)
        drafts = derive(dict([slot("100", "ct-s1")]), [tp])
        assert len(drafts) == 1 and drafts[0].facts["slot"] == "take_profit"

    def test_repeat_fold_is_stable_and_eligible_is_caller_policy(self):
        facts = [place("ct-s1"), place("ct-s2", price="110", at=70)]
        first, second = derive({}, facts), derive({}, facts, eligible=False)
        assert [d.dedup_key for d in first] == [d.dedup_key for d in second]
        assert all(d.notify_eligible is False for d in second)
        assert [d.kind for d in first] == ["PROTECTION_SET", "PROTECTION_CHANGED"]

    @pytest.mark.parametrize(
        ("case", "ov", "match"),
        [
            ("empty_symbol", {"symbol": ""}, "symbol"),
            ("neg_recorded_at", {"recorded_at": -1}, "recorded_at"),
            ("bad_kind", {"facts": [_bad_pf("MARKET_OPEN", None, None)]}, "protection kind"),
            ("neg_time", {"facts": [place("ct-x", at=-1)]}, "protection time"),
            ("zero_price", {"facts": [place("ct-x", price="0")]}, "positive Decimal"),
            ("empty_base_coid", {"baseline": {("BOTH", "stop"): _bs("")}}, "baseline"),
            ("bad_base_key", {"baseline": {"stop": _bs("ct-s1")}}, r"\(leg, slot\)"),
            (
                "bad_base_leg",
                {"baseline": {("LONG", "stop"): _bs("ct-s1", PosSide.SHORT)}},
                "baseline leg",
            ),
            ("unproven_leg", {"facts": [place("ct-x", leg="LONG")]}, "proven position side"),
            ("slot_disagrees", {"facts": [_bad_pf(slot_name="take_profit")]}, "slot disagrees"),
            ("bad_time_src", {"facts": [_bad_pf(time_source="invented")]}, "time source"),
        ],
    )
    def test_invalid_inputs_rejected(self, case, ov, match):
        base = {
            "symbol": "BTCUSDT",
            "baseline": {},
            "facts": [],
            "recorded_at": RECORDED,
            "notify_eligible": True,
        }
        with pytest.raises(ValueError, match=match):
            protection_events(**{**base, **ov})
