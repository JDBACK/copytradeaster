from __future__ import annotations

from decimal import Decimal as D

from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    Side,
    TargetPosition,
    TargetState,
)
from copytradeaster.trading.planner import build_plan
from tests.unit.trading._helpers import BTC_FILTERS

AK = ActionKind
KEY = PositionKey("BTCUSDT")


def _coid(kind, symbol, seq):
    return f"ct-{kind.value.lower()}-{symbol}-{seq}"


def _acct(positions=None, *, levs=None, margins=None) -> AccountState:
    return AccountState(
        "copyc1",
        D(1000),
        {p.key: p for p in (positions or [])},
        symbol_leverages=dict(levs or {}),
        symbol_margin_types=dict(margins or {}),
    )


def _pos(key, qty, lev=20, stop=None, tp=None, *, extra_stops=(), extra_tps=()) -> PositionState:
    return PositionState(
        key, D(qty), D(65000), lev, D(65000), D(30000), stop, tp, extra_stops, extra_tps
    )


def _prot(
    coid, sp, side=Side.SELL, otype="STOP_MARKET", *, qty="0.05", close_pos=None, wt="MARK_PRICE"
):
    cp = otype in {"STOP_MARKET", "TAKE_PROFIT_MARKET"} if close_pos is None else close_pos
    return ProtectiveOrder(coid, 1, otype, side, D(sp), not cp, cp, wt, D(qty))


def _tgt(qty, stop=None, tp=None, lev=20, *, key=KEY, **kw) -> TargetPosition:
    return TargetPosition(
        key, D(qty), None if stop is None else D(stop), None if tp is None else D(tp), lev, **kw
    )


TARGET_LONG = _tgt("0.05", 64500)


def _plan(actual, targets, flt=None):
    return build_plan(
        actual, TargetState("copyc1", targets), flt or {"BTCUSDT": BTC_FILTERS}, _coid
    )


def test_margin_mode_precedes_leverage_and_open():
    actual = _acct(levs={"BTCUSDT": 20}, margins={"BTCUSDT": "CROSSED"})
    actions = _plan(actual, [_tgt("0.05", 64500, lev=12, margin_type="ISOLATED")]).actions
    assert [a.kind for a in actions] == [
        AK.SET_MARGIN_TYPE,
        AK.SET_LEVERAGE,
        AK.MARKET_OPEN,
        AK.PLACE_STOP,
    ]
    assert actions[1].depends_on_action_id == actions[0].action_id
    assert actions[2].depends_on_action_id == actions[1].action_id
    assert actions[3].depends_on_action_id == actions[1].action_id


def test_margin_mode_mismatch_while_open_blocks_growth_but_preserves_stop():
    held = _pos(KEY, "0.03", stop=_prot("ct-old-stop", 64500))
    actual = _acct([held], levs={"BTCUSDT": 20}, margins={"BTCUSDT": "CROSSED"})
    actions = _plan(actual, [_tgt("0.05", 64000, margin_type="ISOLATED")]).actions
    assert all(a.kind not in {AK.SET_MARGIN_TYPE, AK.MARKET_OPEN} for a in actions)
    assert any(a.kind == AK.PLACE_STOP for a in actions)


class TestOpenRules:
    def test_open_with_stop(self):
        p = _plan(_acct(), [TARGET_LONG])
        assert [(a.kind, a.priority) for a in p.actions] == [
            (AK.SET_LEVERAGE, 0),
            (AK.MARKET_OPEN, 1),
            (AK.PLACE_STOP, 2),
        ]
        oa, sa = p.actions[1], p.actions[2]
        assert oa.payload == {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "MARKET",
            "quantity": "0.05",
            "newOrderRespType": "RESULT",
        }
        assert oa.client_order_id == "ct-market_open-BTCUSDT-1"
        assert sa.payload["type"] == "STOP_MARKET" and sa.payload["stopPrice"] == "64500"
        assert "quantity" not in sa.payload and "reduceOnly" not in sa.payload
        assert sa.payload["closePosition"] == "true" and sa.payload["workingType"] == "MARK_PRICE"

    def test_short_open_side_sell(self):
        p = _plan(_acct(), [_tgt("-0.05", 65500)])
        assert [a.kind for a in p.actions] == [AK.SET_LEVERAGE, AK.MARKET_OPEN, AK.PLACE_STOP]
        assert p.actions[1].payload["side"] == "SELL"

    def test_delta_smaller_than_step_is_noop_for_size(self):
        p = _plan(_acct([_pos(KEY, "0.0500")]), [_tgt("0.05009", 64500)])
        assert [a.kind for a in p.actions] == [AK.PLACE_STOP]

    def test_increase_existing_position(self):
        st = _pos(KEY, "0.02", stop=_prot("ct-old-stop", 64500, qty="0.02", close_pos=False))
        p = _plan(_acct([st]), [TARGET_LONG])
        assert [(a.kind, a.priority) for a in p.actions] == [
            (AK.MARKET_OPEN, 1),
            (AK.PLACE_STOP, 2),
            (AK.CANCEL_ORDER, 2),
        ]
        assert p.actions[1].payload["closePosition"] == "true"

    def test_increase_and_move_stop(self):
        st = _pos(KEY, "0.02", stop=_prot("ct-old-stop", 64500))
        seq = [(a.kind, a.priority) for a in _plan(_acct([st]), [_tgt("0.05", 64000)]).actions]
        assert seq == [(AK.MARKET_OPEN, 1), (AK.PLACE_STOP, 2), (AK.CANCEL_ORDER, 2)]
        kinds = [k for k, _ in seq]
        assert kinds.index(AK.PLACE_STOP) < kinds.index(AK.CANCEL_ORDER)

    def test_increase_keeps_unchanged_stop(self):
        p = _plan(_acct([_pos(KEY, "0.02", stop=_prot("ct-stop", 64500))]), [TARGET_LONG])
        assert [a.kind for a in p.actions] == [AK.MARKET_OPEN]


class TestReduceRules:
    def test_partial_close_keeps_protective(self):
        p = _plan(
            _acct([_pos(KEY, "0.10", stop=_prot("ct-old-stop", 64500))]), [_tgt("0.07", 64500)]
        )
        assert [(a.kind, a.priority) for a in p.actions] == [(AK.MARKET_CLOSE, 1)]
        pl = p.actions[0].payload
        assert pl["quantity"] == "0.03" and pl["reduceOnly"] == "true" and pl["side"] == "SELL"

    def test_flat_cancels_then_closes(self):
        st = _pos(
            KEY,
            "0.05",
            stop=_prot("ct-old-stop", 64500),
            tp=_prot("ct-old-tp", 70000, Side.BUY, "TAKE_PROFIT_MARKET"),
        )
        p = _plan(_acct([st]), [_tgt(0)])
        assert [(a.kind, a.priority) for a in p.actions] == [
            (AK.CANCEL_ORDER, 1),
            (AK.CANCEL_ORDER, 1),
            (AK.MARKET_CLOSE, 2),
        ]
        assert {a.payload["origClientOrderId"] for a in p.actions[:2]} == {
            "ct-old-stop",
            "ct-old-tp",
        }
        assert (
            p.actions[2].payload["quantity"] == "0.05"
            and p.actions[2].replaces_client_order_id is None
        )

    def test_flat_without_protection_closes_only(self):
        p = _plan(_acct([_pos(KEY, "0.05")]), [_tgt(0)])
        assert [(a.kind, a.priority) for a in p.actions] == [(AK.MARKET_CLOSE, 2)]


class TestStopReplacement:
    def test_place_new_before_cancel_old(self):
        p = _plan(
            _acct([_pos(KEY, "0.05", stop=_prot("ct-old-stop", 64500))]), [_tgt("0.05", 64000)]
        )
        assert [a.kind for a in p.actions] == [AK.PLACE_STOP, AK.CANCEL_ORDER]
        ns, co = p.actions
        assert ns.payload["stopPrice"] == "64000" and ns.priority == 1
        assert (
            co.payload["origClientOrderId"] == "ct-old-stop"
            and co.replaces_client_order_id == "ct-old-stop"
        )
        assert co.priority == 2 and co.depends_on_client_order_id == ns.client_order_id

    def test_one_tick_move_replaces_stop(self):
        p = _plan(
            _acct([_pos(KEY, "0.05", stop=_prot("ct-old-stop", 64500))]), [_tgt("0.05", "64500.1")]
        )
        kinds = [a.kind for a in p.actions]
        assert AK.PLACE_STOP in kinds and kinds.index(AK.PLACE_STOP) < kinds.index(AK.CANCEL_ORDER)

    def test_tp_replacement(self):
        st = _pos(KEY, "0.05", tp=_prot("ct-old-tp", 70000, Side.BUY, "TAKE_PROFIT_MARKET"))
        p = _plan(_acct([st]), [_tgt("0.05", None, 71000)])
        assert [a.kind for a in p.actions] == [AK.PLACE_TP, AK.CANCEL_ORDER]
        pl = p.actions[0].payload
        assert (
            pl["type"] == "TAKE_PROFIT_MARKET"
            and pl["stopPrice"] == "71000"
            and pl["side"] == "SELL"
        )

    def test_fixed_limit_stop_same_level_wrong_qty_is_replaced(self):
        st = _pos(KEY, "0.02", stop=_prot("ct-old-stop", 64500, otype="STOP", qty="0.02"))
        p = _plan(_acct([st]), [_tgt("0.05", 64500, stop_type="STOP")])
        assert [a.kind for a in p.actions] == [AK.MARKET_OPEN, AK.PLACE_STOP, AK.CANCEL_ORDER]
        assert p.actions[1].payload["quantity"] == "0.05"
        assert p.actions[2].depends_on_client_order_id == p.actions[1].client_order_id

    def test_fixed_limit_stop_partial_reduce_resizes_to_remainder(self):
        st = _pos(KEY, "0.10", stop=_prot("ct-old-stop", 64500, otype="STOP", qty="0.10"))
        p = _plan(_acct([st]), [_tgt("0.07", 64500, stop_type="STOP")])
        assert [a.kind for a in p.actions] == [AK.MARKET_CLOSE, AK.PLACE_STOP, AK.CANCEL_ORDER]
        assert p.actions[1].payload["quantity"] == "0.07"

    def test_working_type_mismatch_replaces_protection(self):
        st = _pos(KEY, "0.05", stop=_prot("ct-old-stop", 64500, wt="CONTRACT_PRICE"))
        assert [a.kind for a in _plan(_acct([st]), [TARGET_LONG]).actions] == [
            AK.PLACE_STOP,
            AK.CANCEL_ORDER,
        ]

    def test_market_protection_payload_is_close_position_in_hedge(self):
        target = _tgt("0.05", 64500, key=PositionKey("BTCUSDT", PosSide.LONG))
        stop = next(a for a in _plan(_acct(), [target]).actions if a.kind == AK.PLACE_STOP)
        assert stop.payload["closePosition"] == "true" and stop.payload["positionSide"] == "LONG"
        assert "quantity" not in stop.payload and "reduceOnly" not in stop.payload


class TestLeverageRule:
    def test_leverage_mismatch_emits_set_leverage_first(self):
        p = _plan(_acct([_pos(KEY, "0.05", lev=10)]), [_tgt("0.05")])
        assert p.actions[0].kind == AK.SET_LEVERAGE and p.actions[0].priority == 0
        assert p.actions[0].payload == {"symbol": "BTCUSDT", "leverage": "20"}

    def test_no_set_leverage_when_equal(self):
        assert _plan(_acct([_pos(KEY, "0.05", lev=20)]), [_tgt("0.05")]).actions == []

    def test_new_position_sets_target_leverage(self):
        assert any(
            a.kind == AK.SET_LEVERAGE and a.payload["leverage"] == "20"
            for a in _plan(_acct(), [TARGET_LONG]).actions
        )

    def test_zero_target_leverage_emits_nothing(self):
        assert all(
            a.kind != AK.SET_LEVERAGE for a in _plan(_acct(), [_tgt("0.05", 64500, lev=0)]).actions
        )

    def test_preconfigured_flat_symbol_skips_set_leverage(self):
        kinds = [a.kind for a in _plan(_acct(levs={"BTCUSDT": 20}), [TARGET_LONG]).actions]
        assert AK.SET_LEVERAGE not in kinds and AK.MARKET_OPEN in kinds

    def test_flat_symbol_wrong_leverage_still_sets(self):
        actions = _plan(_acct(levs={"BTCUSDT": 10}), [TARGET_LONG]).actions
        assert actions[0].kind == AK.SET_LEVERAGE and actions[0].payload["leverage"] == "20"

    def test_set_leverage_wires_dependency_ids_to_entry_and_protection(self):
        by_kind = {a.kind: a for a in _plan(_acct(levs={"BTCUSDT": 10}), [TARGET_LONG]).actions}
        sa = by_kind[AK.SET_LEVERAGE]
        assert sa.action_id == "leverage:BTCUSDT" and sa.depends_on_action_id is None
        assert by_kind[AK.MARKET_OPEN].depends_on_action_id == "leverage:BTCUSDT"
        assert by_kind[AK.PLACE_STOP].depends_on_action_id == "leverage:BTCUSDT"

    def test_close_targets_never_carry_dependency(self):
        p = _plan(_acct([_pos(KEY, "0.05", lev=20)]), [_tgt(0)])
        assert all(a.kind != AK.SET_LEVERAGE and a.depends_on_action_id is None for a in p.actions)


class TestHedgeMode:
    LONG_KEY, SHORT_KEY = (
        PositionKey("BTCUSDT", PosSide.LONG),
        PositionKey("BTCUSDT", PosSide.SHORT),
    )

    def test_hedge_open_carries_position_side(self):
        lev_a, open_a, stop_a = _plan(_acct(), [_tgt("0.05", 64500, key=self.LONG_KEY)]).actions
        assert lev_a.kind == AK.SET_LEVERAGE
        assert open_a.payload["positionSide"] == "LONG" and "reduceOnly" not in open_a.payload
        assert stop_a.payload["positionSide"] == "LONG" and "reduceOnly" not in stop_a.payload
        assert stop_a.payload["side"] == "SELL"

    def test_hedge_short_open_sells(self):
        _, open_a, stop_a = _plan(_acct(), [_tgt("0.05", 65500, key=self.SHORT_KEY)]).actions
        assert open_a.payload["side"] == "SELL" and open_a.payload["positionSide"] == "SHORT"
        assert stop_a.payload["side"] == "BUY"

    def test_hedge_close_no_reduce_only(self):
        ca = _plan(_acct([_pos(self.LONG_KEY, "0.05")]), [_tgt(0, key=self.LONG_KEY)]).actions[-1]
        assert ca.kind == AK.MARKET_CLOSE and ca.payload["positionSide"] == "LONG"
        assert ca.payload["side"] == "SELL" and "reduceOnly" not in ca.payload

    def test_hedge_partial_reduce_absolute(self):
        a = _plan(
            _acct([_pos(self.SHORT_KEY, "0.10")]), [_tgt("0.07", key=self.SHORT_KEY)]
        ).actions[0]
        assert a.kind == AK.MARKET_CLOSE and a.payload["side"] == "BUY"
        assert a.payload["quantity"] == "0.03" and a.payload["positionSide"] == "SHORT"


class TestIdempotency:
    def test_matching_state_empty_plan_three_times(self):
        actual = _acct([_pos(KEY, "0.05", stop=_prot("ct-stop", 64500))])
        for _ in range(3):
            assert _plan(actual, [TARGET_LONG]).actions == []

    def test_sign_flip_closes_full(self):
        p = _plan(_acct([_pos(KEY, "0.05")]), [_tgt("-0.02", 66000)])
        assert [a.kind for a in p.actions] == [AK.MARKET_CLOSE] and p.actions[0].payload[
            "quantity"
        ] == "0.05"

    def test_unknown_symbol_skipped(self):
        assert _plan(_acct(), [_tgt("1", key=PositionKey("SOLUSDT"))]).actions == []


class TestDuplicateProtectionConvergence:
    def test_extra_stale_stop_canceled_even_when_target_matches(self):
        st = _pos(
            KEY,
            "0.05",
            stop=_prot("ct-new-stop", 64000),
            extra_stops=(_prot("ct-old-stop", 64500),),
        )
        p = _plan(_acct([st]), [_tgt("0.05", 64000)])
        assert [(a.kind, a.priority) for a in p.actions] == [(AK.CANCEL_ORDER, 1)]
        assert p.actions[0].payload["origClientOrderId"] == "ct-old-stop"

    def test_extras_canceled_alongside_normal_replacement_without_double_cancel(self):
        st = _pos(
            KEY,
            "0.05",
            stop=_prot("ct-newest-stop", 63500),
            extra_stops=(_prot("ct-stale-1", 64500), _prot("ct-stale-2", 65000)),
        )
        p = _plan(_acct([st]), [_tgt("0.05", 63000)])
        places = [a for a in p.actions if a.kind == AK.PLACE_STOP]
        cancels = [a for a in p.actions if a.kind == AK.CANCEL_ORDER]
        assert len(places) == 1 and places[0].payload["stopPrice"] == "63000"
        assert {a.payload["origClientOrderId"] for a in cancels} == {
            "ct-newest-stop",
            "ct-stale-1",
            "ct-stale-2",
        }
        assert sum(1 for a in cancels if a.depends_on_client_order_id is not None) == 1

    def test_extra_tp_canceled_even_when_target_matches(self):
        tp = _prot("ct-new-tp", 70000, Side.SELL, "TAKE_PROFIT_MARKET")
        ex_tp = (_prot("ct-old-tp", 71000, Side.SELL, "TAKE_PROFIT_MARKET"),)
        p = _plan(_acct([_pos(KEY, "0.05", tp=tp, extra_tps=ex_tp)]), [_tgt("0.05", None, 70000)])
        assert [(a.kind, a.priority) for a in p.actions] == [(AK.CANCEL_ORDER, 1)]
        assert p.actions[0].payload["origClientOrderId"] == "ct-old-tp"

    def test_flat_leg_cancels_picked_and_extra_protection(self):
        st = _pos(
            KEY,
            "0",
            tp=_prot("ct-orphan-tp", 70000, Side.BUY, "TAKE_PROFIT_MARKET"),
            extra_stops=(_prot("ct-orphan-stop-b", 64500),),
            extra_tps=(_prot("ct-orphan-tp-b", 70500, Side.BUY, "TAKE_PROFIT_MARKET"),),
        )
        p = _plan(_acct([st]), [_tgt(0)])
        cancels = {a.payload["origClientOrderId"] for a in p.actions if a.kind == AK.CANCEL_ORDER}
        assert cancels == {"ct-orphan-stop-b", "ct-orphan-tp", "ct-orphan-tp-b"}
