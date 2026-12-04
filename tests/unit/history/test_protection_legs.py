from __future__ import annotations

import json

from copytradeaster.domain.models import PosSide
from copytradeaster.history.protection import load_protection_facts, protection_events
from copytradeaster.storage.repositories import CommandRepo
from tests.unit.history.conftest import make_order

SYMBOL, RECORDED = "BTCUSDT", 5000
FIRSTS = (("LONG", 11, "90", "ct-l1"), ("SHORT", 21, "110", "ct-s1"))
SECONDS = (("LONG", 13, "100", "ct-l2"), ("SHORT", 23, "120", "ct-s2"))


async def _place(cmds, history, scope, oid, coid, price, at, *, leg=None):
    k = f"k-{coid}"
    body = {"symbol": SYMBOL, "stopPrice": price, **({"positionSide": leg} if leg else {})}
    await cmds.insert(k, "a", None, "PLACE_STOP", json.dumps(body), 1, coid)
    await cmds.set_status(k, "CONFIRMED")
    await history.observe_order(
        scope, make_order(oid, coid), kind="PLACE_STOP", command_key=k, observed_at=at
    )


async def _cancel_cmd(cmds, key, replaced, *, status="CONFIRMED"):
    body = json.dumps({"symbol": SYMBOL, "origClientOrderId": replaced})
    await cmds.insert(key, "a", None, "CANCEL_ORDER", body, 1, None)
    await cmds.set_status(key, status)


async def _cancel(cmds, history, scope, oid, coid, at):
    k = f"k-x-{coid}"
    await _cancel_cmd(cmds, k, coid)
    ord_ = make_order(oid, coid, "CANCELED")
    await history.observe_order(scope, ord_, kind="CANCEL_ORDER", command_key=k, observed_at=at)


def _drafts(baseline, facts):
    return protection_events(SYMBOL, baseline, facts, recorded_at=RECORDED, notify_eligible=True)


class TestProtectionLegs:
    async def test_long_stop_90_and_short_stop_110_yield_two_sets(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        await _place(cmds, history, scope, 11, "ct-long", "90", 60, leg="LONG")
        await _place(cmds, history, scope, 12, "ct-short", "110", 61, leg="SHORT")
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 0, 100)
        assert base == {}
        assert [(f.leg, str(f.price)) for f in facts] == [
            (PosSide.LONG, "90"),
            (PosSide.SHORT, "110"),
        ]
        drafts = _drafts(base, facts)
        assert [d.kind for d in drafts] == ["PROTECTION_SET", "PROTECTION_SET"]
        assert [(d.facts["leg"], d.facts["new_price"]) for d in drafts] == [
            ("LONG", "90"),
            ("SHORT", "110"),
        ]
        assert all(d.trade_ref is None for d in drafts)

    async def test_replace_then_cancel_on_both_legs(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        for leg, oid, price, coid in FIRSTS:
            await _place(cmds, history, scope, oid, coid, price, 60, leg=leg)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 0, 65)
        assert base == {}
        first = [(d.kind, d.facts["leg"], d.facts["new_price"]) for d in _drafts(base, facts)]
        assert first == [("PROTECTION_SET", "LONG", "90"), ("PROTECTION_SET", "SHORT", "110")]

        for leg, oid, price, coid in SECONDS:
            await _place(cmds, history, scope, oid, coid, price, 70, leg=leg)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 65, 75)
        assert set(base) == {("LONG", "stop"), ("SHORT", "stop")}
        chg = [
            (d.kind, d.facts["leg"], d.facts["old_price"], d.facts["new_price"])
            for d in _drafts(base, facts)
        ]
        assert chg == [
            ("PROTECTION_CHANGED", "LONG", "90", "100"),
            ("PROTECTION_CHANGED", "SHORT", "110", "120"),
        ]

        for _, oid, _, coid in FIRSTS:
            await _cancel(cmds, history, scope, oid, coid, 80)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 75, 85)
        assert [f.coid for f in facts] == ["ct-l1", "ct-s1"] and _drafts(base, facts) == []

        for _, oid, _, coid in SECONDS:
            await _cancel(cmds, history, scope, oid, coid, 90)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 85, 95)
        last = [(d.kind, d.facts["leg"], d.facts["last_price"]) for d in _drafts(base, facts)]
        assert last == [
            ("PROTECTION_UNCONFIRMED", "LONG", "100"),
            ("PROTECTION_UNCONFIRMED", "SHORT", "120"),
        ]

    async def test_baseline_after_mutable_row_updated_by_cancel(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        await _place(cmds, history, scope, 11, "ct-l1", "90", 10, leg="LONG")
        await _cancel(cmds, history, scope, 11, "ct-l1", 20)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 30, 40)
        assert base == {} and facts == [] and _drafts(base, facts) == []
        assert await history.protection_canceled_before(scope, SYMBOL, "ct-l1", 30) is True

    async def test_cancel_with_unknown_leg_claims_no_replacement(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        await _place(cmds, history, scope, 11, "ct-s1", "100", 10)
        await _cancel(cmds, history, scope, 99, "ct-ghost", 55)
        base, facts = await load_protection_facts(history, cmds, scope, SYMBOL, 50, 60)
        assert list(base) == [("BOTH", "stop")]
        assert len(facts) == 1 and facts[0].leg is None and facts[0].slot is None
        assert _drafts(base, facts) == []

    async def test_baseline_partitions_stop_by_command_leg(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        for oid, coid, price, at, leg in (
            (11, "ct-long", "90", 10, "LONG"),
            (12, "ct-short", "110", 20, "SHORT"),
            (13, "ct-both", "100", 30, None),
            (14, "ct-long2", "95", 40, "LONG"),
        ):
            await _place(cmds, history, scope, oid, coid, price, at, leg=leg)
        rows = await history.latest_protection_places(scope, SYMBOL, 100)
        assert {(r["leg"], r["client_order_id"]) for r in rows} == {
            ("LONG", "ct-long2"),
            ("SHORT", "ct-short"),
            ("BOTH", "ct-both"),
        }

    async def test_confirmed_cancel_command_without_observation_excludes_baseline(self, storage):
        db, history, scope = storage
        cmds = CommandRepo(db)
        await _place(cmds, history, scope, 11, "ct-s1", "100", 10)
        horizon = 4_000_000_000_000
        assert await history.protection_canceled_before(scope, SYMBOL, "ct-s1", horizon) is False
        await _cancel_cmd(cmds, "k-x-draft", "ct-s1", status="PENDING")
        assert await history.protection_canceled_before(scope, SYMBOL, "ct-s1", horizon) is False
        await cmds.set_status("k-x-draft", "CONFIRMED")
        assert await history.protection_canceled_before(scope, SYMBOL, "ct-s1", horizon) is True
        base, _ = await load_protection_facts(history, cmds, scope, SYMBOL, horizon, horizon)
        assert base == {}
