"""Master WebSocket frame parsers and event handlers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import TYPE_CHECKING

from copytradeaster.domain.models import PositionKey, PositionState, PosSide, ProtectiveOrder, Side
from copytradeaster.logging_utils import get_logger

if TYPE_CHECKING:
    from copytradeaster.master.projector import MasterProjector

log = get_logger(__name__)
PROTECTIVE_ORDER_TYPES = ("STOP_MARKET", "TAKE_PROFIT_MARKET", "STOP", "TAKE_PROFIT")
PROTECTIVE_EXEC_TYPES = ("NEW", "CANCELED", "EXPIRED")
_KNOWN_EXEC = frozenset({"NEW", "CANCELED", "CALCULATED", "EXPIRED", "TRADE", "AMENDMENT"})
_POS_SIDES, _SIDES, _ZERO = {m.value: m for m in PosSide}, {m.value: m for m in Side}, Decimal(0)


def event_identity(raw: dict) -> tuple[str, int, str, str]:
    et, ts = str(raw.get("e", "")), int(raw.get("E", 0))
    payload = json.dumps(raw, sort_keys=True, separators=(",", ":"))
    if et == "ORDER_TRADE_UPDATE":
        o = raw.get("o", {})
        # Aster trade id t distinguishes partial fills of one order within the same ms E.
        key = f"{et}:{ts}:{o.get('i')}:{o.get('x')}:{o.get('t')}"
    else:
        key = f"{et}:{ts}:{hashlib.sha256(payload.encode()).hexdigest()}"
    return et, ts, key, payload


_SYMBOL_EXTRACTORS: dict[str, Callable[[dict], set[str]]] = {
    "ORDER_TRADE_UPDATE": lambda r: {s} if (s := str(r.get("o", {}).get("s", ""))) else set(),
    "ACCOUNT_UPDATE": lambda r: {str(p["s"]) for p in r.get("a", {}).get("P", []) if p.get("s")},
    "ACCOUNT_CONFIG_UPDATE": lambda r: {s} if (s := str(r.get("ac", {}).get("s", ""))) else set(),
}


def symbols_for_raw(raw: dict) -> frozenset[str]:
    """Extract affected master symbols for dirty/recovery diagnostics."""
    fn = _SYMBOL_EXTRACTORS.get(str(raw.get("e", "")))
    return frozenset((fn(raw) if fn is not None else set()) or {"*"})


async def _apply_fill(proj: MasterProjector, sym: str, ps: PosSide, o: dict, event_id: int) -> bool:
    last_qty = Decimal(str(o.get("l", "0")))
    # Aster S is order side: LONG BUY opens/SELL closes; SHORT SELL opens/BUY closes.
    direction = 1 if str(o.get("S", "BUY")) == "BUY" else -1
    key = PositionKey(sym, ps)
    cur = proj.state.positions.get(key)
    old_qty = cur.qty if cur is not None else _ZERO
    new_qty = old_qty + direction * last_qty
    flipped = old_qty != 0 and old_qty * new_qty < 0
    active = await proj._trades.active_trade(sym, ps.value)
    if flipped and active is not None:
        await proj._trades.close_trade(int(active["trade_id"]))
        active = None
    if (old_qty == 0 or flipped) and active is None:
        await proj._trades.open_trade(sym, ps.value, event_id, direction=1 if new_qty > 0 else -1)
    elif new_qty == 0 and active is not None:
        await proj._trades.close_trade(int(active["trade_id"]))
    if cur is not None and (new_qty == 0 or flipped):
        cur.stop = cur.take_profit = None
    # Aster L is this fill's price; ap is cumulative order average and must not re-average fills.
    fill_price = Decimal(str(o.get("L") or o.get("ap") or "0"))
    if cur is None:
        proj.state.positions[key] = PositionState(key, new_qty, fill_price, 0, fill_price, _ZERO)
    else:
        cur.qty = new_qty
        growing = new_qty * old_qty >= 0 and abs(new_qty) > abs(old_qty) and fill_price > 0
        if flipped:
            cur.entry_price = fill_price
        elif growing and (total := abs(old_qty) + last_qty) > 0:
            cur.entry_price = (abs(old_qty) * cur.entry_price + last_qty * fill_price) / total
    if proj._au_drift.get(key) == new_qty:
        proj._au_drift.pop(key, None)
    return True


async def _update_protective(
    proj: MasterProjector, sym: str, ps: PosSide, ot: str, st: str, coid: str, o: dict
) -> bool:
    key, slot = PositionKey(sym, ps), "stop" if ot in ("STOP_MARKET", "STOP") else "take_profit"
    pos = proj.state.positions.get(key)
    cur: ProtectiveOrder | None = getattr(pos, slot) if pos else None
    if st in ("CANCELED", "EXPIRED"):
        if cur is not None and cur.client_order_id == coid:
            setattr(pos, slot, None)
            log.info("master %s removed (%s)", slot, sym)
            return True
        return False
    if st != "NEW":
        return False
    head = (coid, int(o.get("i", 0)), ot, _SIDES.get(str(o.get("S", "SELL")), Side.SELL))
    sp, q = Decimal(str(o.get("sp", "0"))), Decimal(str(o.get("q", "0")))
    wt = str(o.get("wt", "CONTRACT_PRICE"))
    prot = ProtectiveOrder(*head, sp, bool(o.get("R", False)), bool(o.get("cp", False)), wt, q)
    blank = PositionState(key, _ZERO, _ZERO, 0, _ZERO, _ZERO)
    pos = pos or proj.state.positions.setdefault(key, blank)
    setattr(pos, slot, prot)
    log.info("master %s placed (%s @ %s)", slot, sym, prot.stop_price)
    return True


async def handle_order_update(
    proj: MasterProjector, raw: dict, event_id: int
) -> tuple[frozenset[str], str | None]:
    o = raw["o"]
    sym, ex = str(o.get("s", "")), str(o.get("x", ""))
    ot, st = str(o.get("ot", "")), str(o.get("X", ""))
    coid, ps = str(o.get("c", "")), _POS_SIDES.get(str(o.get("ps", "BOTH")), PosSide.BOTH)
    changed = False
    if ex == "TRADE":
        changed = await _apply_fill(proj, sym, ps, o, event_id)
    elif ex in PROTECTIVE_EXEC_TYPES and ot in PROTECTIVE_ORDER_TYPES:
        changed = await _update_protective(proj, sym, ps, ot, st, coid, o)
    emit = frozenset({sym}) if (changed or ex == "TRADE") and sym else frozenset()
    rebuild = (
        ex == "CALCULATED"
        or st in {"NEW_INSURANCE", "NEW_ADL"}
        or coid.startswith(("autoclose-", "adl_autoclose"))
        or (bool(ex) and ex not in _KNOWN_EXEC)
    )
    return emit, (f"position-changing-order:{ex}" if rebuild else None)


async def handle_account_update(
    proj: MasterProjector, raw: dict, _event_id: int
) -> tuple[frozenset[str], str | None]:
    a = raw.get("a", {})
    for b in a.get("B", []):
        if str(b.get("a")) == "USDT":
            proj.state.available_usdt = Decimal(str(b.get("wb", "0")))
    # Aster ACCOUNT_UPDATE can arrive ~7ms before matching TRADE; track drift without mutating qty.
    for p in a.get("P", []):
        sym = str(p.get("s", ""))
        key = PositionKey(sym, _POS_SIDES.get(str(p.get("ps", "BOTH")), PosSide.BOTH))
        qty = Decimal(str(p.get("pa", "0")))
        proj_q = pos.qty if (pos := proj.state.positions.get(key)) is not None else _ZERO
        if proj_q != qty:
            log.warning("master drift %s/%s: %s != %s", sym, key.pos_side.value, proj_q, qty)
            if sym:
                proj._au_drift[key] = qty
        else:
            proj._au_drift.pop(key, None)
    return frozenset(), None


async def handle_config_update(
    proj: MasterProjector, raw: dict, _event_id: int
) -> tuple[frozenset[str], str | None]:
    emit: frozenset[str] = frozenset()
    if (ac := raw.get("ac")) is not None:
        sym, lev, changed = str(ac.get("s", "")), int(ac.get("l", 0)), False
        for key, pos in proj.state.positions.items():
            if key.symbol == sym:
                pos.leverage, changed = lev, True
        if changed and sym:
            emit = frozenset({sym})
    if (ai := raw.get("ai")) is not None and bool(ai.get("d")):
        log.warning("position mode switch detected - full rebuild required")
    return emit, "account-config-update"


async def handle_margin_call(
    proj: MasterProjector, raw: dict, _event_id: int
) -> tuple[frozenset[str], str | None]:
    log.critical("MARGIN CALL: %s", json.dumps(raw))
    await proj._settings.set_flag("degraded", f"margin_call:{raw.get('E', '')}")
    return frozenset(), "margin_call"


type _Handler = Callable[[MasterProjector, dict, int], Awaitable[tuple[frozenset[str], str | None]]]
EVENT_HANDLERS: dict[str, _Handler] = {
    "ORDER_TRADE_UPDATE": handle_order_update,
    "ACCOUNT_UPDATE": handle_account_update,
    "ACCOUNT_CONFIG_UPDATE": handle_config_update,
    "MARGIN_CALL": handle_margin_call,
}
