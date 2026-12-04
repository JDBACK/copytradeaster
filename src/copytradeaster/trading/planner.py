"""Pure planner: (actual state, target state) -> minimal ExecutionPlan DAG."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Final

from copytradeaster.domain import models as dm
from copytradeaster.risk.engine import floor_to_step

DEFAULT_WORKING_TYPE: Final = "MARK_PRICE"
DEFAULT_MARGIN_SYNC_MIN_DELTA_USDT: Final = Decimal("1.0")
MIN_PROPORTIONAL_MARGIN_SYNC_DELTA_USDT: Final = Decimal("0.10")
PROPORTIONAL_MARGIN_SYNC_FRACTION: Final = Decimal("0.02")
_ZERO, _LIMIT_BUFFER = Decimal(0), Decimal("0.0005")
_MARKET_PROTECTIVE = frozenset({"STOP_MARKET", "TAKE_PROFIT_MARKET"})
_LIMIT_PROTECTIVE = frozenset({"STOP", "TAKE_PROFIT"})
_SIDE_MAP = {
    dm.PosSide.LONG: (dm.Side.BUY, dm.Side.SELL),
    dm.PosSide.SHORT: (dm.Side.SELL, dm.Side.BUY),
}


def _side(pos_side: dm.PosSide, sign: int, *, closing: bool = False) -> dm.Side:
    if pair := _SIDE_MAP.get(pos_side):
        return pair[1 if closing else 0]
    buy_side = (sign <= 0) if closing else (sign > 0)
    return dm.Side.BUY if buy_side else dm.Side.SELL


def _act(
    kind: dm.ActionKind,
    symbol: str,
    payload: dict[str, str],
    priority: int,
    coid: str | None = None,
    replaces: str | None = None,
    **kw: Any,
) -> dm.ExecutionAction:
    return dm.ExecutionAction(kind, symbol, payload, coid, replaces, priority, **kw)


def _order_payload(
    symbol: str,
    side: dm.Side,
    order_type: str,
    quantity: Decimal | None,
    pos_side: dm.PosSide,
    *,
    closing: bool,
    stop_price: Decimal | None = None,
    working_type: str | None = None,
    limit_price: Decimal | None = None,
    close_position: bool = False,
) -> dict[str, str]:
    resp = "RESULT" if order_type == "MARKET" else "ACK"
    payload = {"symbol": symbol, "side": side.value, "type": order_type, "newOrderRespType": resp}
    for k, v in (("quantity", quantity), ("stopPrice", stop_price), ("price", limit_price)):
        if v is not None:
            payload[k] = format(v, "f")
    if working_type is not None:
        payload["workingType"] = working_type
    if close_position:
        payload["closePosition"] = "true"
    if pos_side != dm.PosSide.BOTH:
        payload["positionSide"] = pos_side.value
    elif closing and not close_position:
        payload["reduceOnly"] = "true"
    return payload


class _SeqIds:
    def __init__(self, factory: Callable[[dm.ActionKind, str, int], str]) -> None:
        self._factory, self.seq = factory, 0

    def next(self, kind: dm.ActionKind, symbol: str) -> str:
        self.seq += 1
        return self._factory(kind, symbol, self.seq)


def effective_margin_sync_min_delta(
    configured_min_usdt: Decimal, actual_collateral_usdt: Decimal
) -> Decimal:
    """Scale isolated-margin sync deadband proportionally on small accounts."""
    if configured_min_usdt <= _ZERO:
        return _ZERO
    if actual_collateral_usdt <= _ZERO:
        return configured_min_usdt
    prop = floor_to_step(
        actual_collateral_usdt * PROPORTIONAL_MARGIN_SYNC_FRACTION, Decimal("0.01")
    )
    return min(configured_min_usdt, max(MIN_PROPORTIONAL_MARGIN_SYNC_DELTA_USDT, prop))


def quantize_price_to_tick(price: Decimal, tick: Decimal, *, round_up: bool = False) -> Decimal:
    """Snap a positive price onto the exchange tick_size grid without crossing the trigger side."""
    if tick <= 0:
        return price
    steps = (price / tick).to_integral_value(rounding=ROUND_CEILING if round_up else ROUND_FLOOR)
    return tick if steps <= 0 else steps * tick


def _level_equal(a: Decimal | None, b: Decimal | None, tick: Decimal) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if tick <= 0:
        return a == b
    return (a / tick).to_integral_value() == (b / tick).to_integral_value()


def _protection_matches(
    cur: Any, otype: str, side: dm.Side, lvl: Decimal, qty: Decimal, wt: str, f: dm.SymbolFilters
) -> bool:
    if (
        cur is None
        or not _level_equal(cur.stop_price, lvl, f.tick_size)
        or cur.type != otype
        or cur.side != side
        or cur.working_type != wt
    ):
        return False
    if otype in _MARKET_PROTECTIVE:
        # Aster responses normalize closePosition=true together with reduceOnly=true.
        return cur.close_position
    if cur.close_position:
        return False
    # Aster normalizes accepted HEDGE fixed conditionals to reduceOnly=true in responses.
    return abs(cur.orig_qty - qty) < f.step_size


def _cancel(
    sym: str, coid: str, prio: int, ps: dm.PosSide = dm.PosSide.BOTH, dep: str | None = None
) -> dm.ExecutionAction:
    p = {"symbol": sym, "origClientOrderId": coid}
    return _act(
        dm.ActionKind.CANCEL_ORDER,
        sym,
        p,
        prio,
        replaces=coid,
        depends_on_client_order_id=dep,
        position_side=ps,
    )


def _close(
    sym: str, ps: dm.PosSide, sign: int, qty: Decimal, ids: _SeqIds, prio: int
) -> dm.ExecutionAction:
    p = _order_payload(sym, _side(ps, sign, closing=True), "MARKET", qty, ps, closing=True)
    return _act(dm.ActionKind.MARKET_CLOSE, sym, p, prio, ids.next(dm.ActionKind.MARKET_CLOSE, sym))


def _plan_for_target(
    actual_pos: dm.PositionState | None,
    target: dm.TargetPosition,
    filters: dm.SymbolFilters,
    ids: _SeqIds,
    working_type: str,
    prerequisite_action_id: str | None = None,
    margin_sync_min_delta_usdt: Decimal = DEFAULT_MARGIN_SYNC_MIN_DELTA_USDT,
) -> list[dm.ExecutionAction]:
    actions: list[dm.ExecutionAction] = []
    sym, ps = target.key.symbol, target.key.pos_side
    aqty = actual_pos.qty if actual_pos is not None else _ZERO
    aabs, tabs, asign = abs(aqty), abs(target.qty), (1 if aqty > 0 else -1)

    if target.qty == 0:
        if actual_pos is not None:
            prots = (
                actual_pos.stop,
                actual_pos.take_profit,
                *actual_pos.extra_stops,
                *actual_pos.extra_tps,
            )
            actions.extend(_cancel(sym, p.client_order_id, 1, ps) for p in prots if p is not None)
            if aabs > 0:
                actions.append(_close(sym, ps, asign, aabs, ids, 2))
        return actions

    if aabs > 0 and ps == dm.PosSide.BOTH and aqty * target.qty < 0:
        return [_close(sym, ps, asign, aabs, ids, 1)]

    if actual_pos is None:
        actual_pos = dm.PositionState(target.key, _ZERO, _ZERO, target.leverage, _ZERO, _ZERO)

    moved = False
    if tabs - aabs >= filters.step_size:
        dsign = 1 if target.qty >= 0 else -1
        p = _order_payload(sym, _side(ps, dsign), "MARKET", tabs - aabs, ps, closing=False)
        coid = ids.next(dm.ActionKind.MARKET_OPEN, sym)
        actions.append(
            _act(
                dm.ActionKind.MARKET_OPEN,
                sym,
                p,
                1,
                coid,
                depends_on_action_id=prerequisite_action_id,
            )
        )
        moved = True
    elif tabs > 0 and aabs - tabs >= filters.step_size:
        actions.append(_close(sym, ps, asign, aabs - tabs, ids, 1))
        moved = True

    coll = dm.isolated_collateral(actual_pos)
    is_iso = actual_pos.margin_type == "ISOLATED" or (
        actual_pos.margin_type is None and target.margin_type == "ISOLATED"
    )
    if (
        not moved
        and aabs > 0
        and target.target_isolated_margin is not None
        and coll is not None
        and is_iso
    ):
        mdelta = target.target_isolated_margin - coll
        abs_d = floor_to_step(abs(mdelta), Decimal("0.01"))
        min_d = effective_margin_sync_min_delta(margin_sync_min_delta_usdt, coll)
        if abs_d >= min_d and abs_d > _ZERO:
            ap: dict[str, str] = {
                "symbol": sym,
                "amount": dm.format_money(abs_d),
                "type": "1" if mdelta > 0 else "2",
            }
            if ps != dm.PosSide.BOTH:
                ap["positionSide"] = ps.value
            actions.append(_act(dm.ActionKind.ADJUST_MARGIN, sym, ap, 1, position_side=ps))

    prio = 2 if moved else 1
    qsign = 1 if (aqty if aabs > 0 else target.qty) >= 0 else -1
    cside = _side(ps, qsign, closing=True)
    specs = (
        (dm.ActionKind.PLACE_STOP, target.stop_price, target.stop_type, actual_pos.stop),
        (dm.ActionKind.PLACE_TP, target.tp_price, target.tp_type, actual_pos.take_profit),
    )
    for kind, wanted, otype, cur in specs:
        if wanted is None:
            if cur is not None:
                actions.append(_cancel(sym, cur.client_order_id, 1, ps))
            continue
        is_stop = kind == dm.ActionKind.PLACE_STOP
        round_up = (cside == dm.Side.BUY) if is_stop else (cside == dm.Side.SELL)
        wanted = quantize_price_to_tick(wanted, filters.tick_size, round_up=round_up)
        if _protection_matches(cur, otype, cside, wanted, tabs, working_type, filters):
            continue
        lpx = None
        if otype in _LIMIT_PROTECTIVE:
            raw = (
                wanted - wanted * _LIMIT_BUFFER
                if cside == dm.Side.SELL
                else wanted + wanted * _LIMIT_BUFFER
            )
            lpx = (raw / filters.tick_size).to_integral_value() * filters.tick_size
        is_mkt = otype in _MARKET_PROTECTIVE
        p = _order_payload(
            sym,
            cside,
            otype,
            None if is_mkt else tabs,
            ps,
            closing=otype in _LIMIT_PROTECTIVE,
            stop_price=wanted,
            working_type=working_type,
            limit_price=lpx,
            close_position=is_mkt,
        )
        dep_aid = prerequisite_action_id if aabs == 0 else None
        pa = _act(kind, sym, p, prio, ids.next(kind, sym), depends_on_action_id=dep_aid)
        actions.append(pa)
        if cur is not None:
            actions.append(_cancel(sym, cur.client_order_id, max(prio, 2), ps, pa.client_order_id))

    canceling = {
        a.payload.get("origClientOrderId") for a in actions if a.kind == dm.ActionKind.CANCEL_ORDER
    }
    for extra in (*actual_pos.extra_stops, *actual_pos.extra_tps):
        if extra is not None and extra.client_order_id not in canceling:
            actions.append(_cancel(sym, extra.client_order_id, 1, ps))
    return actions


def build_plan(
    actual: dm.AccountState,
    target: dm.TargetState,
    filters_by_symbol: dict[str, dm.SymbolFilters],
    client_order_id_for: Callable[[dm.ActionKind, str, int], str],
    working_type: str = DEFAULT_WORKING_TYPE,
    *,
    margin_sync_min_delta_usdt: Decimal = DEFAULT_MARGIN_SYNC_MIN_DELTA_USDT,
) -> dm.ExecutionPlan:
    """Compute a minimal prioritized ExecutionPlan DAG from actual to target state."""
    ids, actions = _SeqIds(client_order_id_for), []
    ceilings: dict[str, int] = {}
    desired_modes: dict[str, set[str]] = {}
    for tp in target.targets:
        if tp.qty != 0 and tp.leverage > 0:
            ceilings[tp.key.symbol] = min(ceilings.get(tp.key.symbol, tp.leverage), tp.leverage)
        if tp.qty != 0 and tp.margin_type is not None:
            desired_modes.setdefault(tp.key.symbol, set()).add(tp.margin_type)
    known_lev, known_margin = dict(actual.symbol_leverages), dict(actual.symbol_margin_types)
    occupied = {p.key.symbol for p in actual.positions.values() if p.qty != 0}
    for sym in occupied:
        if sym not in known_margin:
            modes = {
                p.margin_type
                for p in actual.positions.values()
                if p.key.symbol == sym and p.qty != 0 and p.margin_type is not None
            }
            if len(modes) == 1:
                known_margin[sym] = modes.pop()
    conflicting = {sym for sym, modes in desired_modes.items() if len(modes) != 1}
    for sym in ceilings:
        if sym not in known_lev:
            vals = {
                p.leverage
                for p in actual.positions.values()
                if p.key.symbol == sym and p.leverage > 0
            }
            if len(vals) == 1:
                known_lev[sym] = vals.pop()
    emitted_lev, emitted_margin = set(), set()
    for orig in target.targets:
        sym = orig.key.symbol
        if (filters := filters_by_symbol.get(sym)) is None:
            continue
        tp = replace(orig, leverage=ceilings.get(sym, orig.leverage))
        apos = actual.positions.get(tp.key)
        mismatch = tp.margin_type is not None and known_margin.get(sym) != tp.margin_type
        blocked = sym in conflicting or (mismatch and sym in occupied)
        cur_abs = abs(apos.qty) if apos is not None else _ZERO
        if blocked and abs(tp.qty) > cur_abs:
            tp = replace(tp, qty=apos.qty if apos is not None else _ZERO)
        mid: str | None = None
        if tp.qty != 0 and mismatch and not blocked:
            mid = f"margin:{sym}"
            if sym not in emitted_margin:
                emitted_margin.add(sym)
                mp = {"symbol": sym, "marginType": tp.margin_type}
                actions.append(_act(dm.ActionKind.SET_MARGIN_TYPE, sym, mp, 0, action_id=mid))
        lid: str | None = None
        if tp.qty != 0 and tp.leverage > 0 and known_lev.get(sym) != tp.leverage and not blocked:
            lid = f"leverage:{sym}"
            if sym not in emitted_lev:
                emitted_lev.add(sym)
                lp = {"symbol": sym, "leverage": str(tp.leverage)}
                actions.append(
                    _act(
                        dm.ActionKind.SET_LEVERAGE,
                        sym,
                        lp,
                        0,
                        action_id=lid,
                        depends_on_action_id=mid,
                    )
                )
        actions.extend(
            _plan_for_target(
                apos,
                tp,
                filters,
                ids,
                working_type,
                prerequisite_action_id=lid or mid,
                margin_sync_min_delta_usdt=margin_sync_min_delta_usdt,
            )
        )
    actions.sort(key=lambda a: a.priority)
    return dm.ExecutionPlan(account_id=target.account_id, trade_id=None, actions=actions)
