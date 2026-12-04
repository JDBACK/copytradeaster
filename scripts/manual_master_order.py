"""Manual master actions for reproducible testnet smoke runs.

Commands: open <SYM> <QTY> <STOP%> [long|short] | open-nostop <SYM> <QTY> [long|short]
  set-stop|move-stop|set-tp|move-tp <SYM> <PRICE> | partial-close <SYM> <PCT> | close <SYM>
"""

from __future__ import annotations

import asyncio
import secrets
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _common as _cm  # noqa: E402
import httpx  # noqa: E402

from copytradeaster.aster.trading_api import AsterClient  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.domain.models import PosSide, Side, SymbolFilters  # noqa: E402


def _order_marker() -> str:
    # Aster rejects repeated clientOrderId with -4015 when price stays unchanged.
    return secrets.token_hex(4)


async def _get_filters(client: AsterClient, sym: str) -> SymbolFilters:
    filters = (await client.exchange_info()).tradable_filters()
    if sym not in filters:
        raise SystemExit(f"no filters for {sym}")
    return filters[sym]


async def _positions_of(client: AsterClient, sym: str) -> list:
    return [p for p in await client.position_risk("main", sym) if p.position_amt != 0]


async def _fallback_price(sym: str) -> Decimal:
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.get(
            f"{Settings().rest_base_url}/fapi/v3/ticker/price", params={"symbol": sym}
        )
        if resp.status_code != 200:
            raise SystemExit(f"ticker price HTTP {resp.status_code} for {sym}: {resp.text[:160]}")
        data = resp.json()
        raw = data.get("price") if isinstance(data, dict) else None
        try:
            price = Decimal(str(raw)) if raw is not None else Decimal(0)
        except InvalidOperation as exc:
            raise SystemExit(f"invalid ticker price for {sym}: {data!r}") from exc
        if not price.is_finite() or price <= 0:
            raise SystemExit(f"missing or non-positive ticker price for {sym}: {data!r}")
        return price


async def _place_protective(
    client: AsterClient, sym: str, pos, kind: str, price: Decimal, tick: Decimal
) -> None:
    pq = price.quantize(tick)
    coid = f"manual-{kind}-{int(pq)}-{_order_marker()}"
    req = _cm.order_req(
        sym,
        _cm.close_side(pos.position_amt),
        kind,
        abs(Decimal(str(pos.position_amt))),
        pos.position_side,
        coid,
        stop_p=pq,
    )
    await client.place_order("main", req)


async def cmd_open(
    client: AsterClient, sym: str, qty: Decimal, stop_pct: Decimal | None, direction: str
) -> None:
    flt, short = await _get_filters(client, sym), direction == "short"
    marks = await client.position_risk("main", sym)
    price = next(
        (Decimal(str(m.mark_price)) for m in marks if m.mark_price), None
    ) or await _fallback_price(sym)
    ps = PosSide.SHORT if short else PosSide.LONG
    stop = None
    if stop_pct is not None:
        factor = (Decimal(1) + stop_pct / 100) if short else (Decimal(1) - stop_pct / 100)
        stop = (price * factor).quantize(flt.tick_size)
    coid = f"manual-open-{int(price)}-{_order_marker()}"
    await client.place_order(
        "main", _cm.order_req(sym, Side.SELL if short else Side.BUY, "MARKET", qty, ps, coid)
    )
    if stop is not None:
        pos = SimpleNamespace(position_amt=-qty if short else qty, position_side=ps)
        await _place_protective(client, sym, pos, "STOP_MARKET", stop, flt.tick_size)
    tail = f", stop {stop}" if stop is not None else ", NO STOP"
    print(f"opened {sym} {qty} {'SHORT' if short else 'LONG'} @~{price}{tail}")


async def cmd_set_protective(
    client: AsterClient, sym: str, price: Decimal, kind: str, label: str, replace: bool
) -> None:
    flt = await _get_filters(client, sym)
    olds = [o for o in await client.open_orders("main", symbol=sym) if o.type == kind]
    if olds and not replace:
        raise SystemExit(f"{label} already exists: {olds[0].client_order_id}")
    if not olds and replace:
        raise SystemExit(f"no {kind} to move")
    if not (poss := await _positions_of(client, sym)):
        raise SystemExit(f"no open position on {sym}")
    await _place_protective(client, sym, poss[0], kind, price, flt.tick_size)
    if olds:
        await client.cancel_order("main", sym, orig_client_order_id=olds[0].client_order_id)
    print(f"{'moved' if replace else 'set'} {label} to {price}")


async def cmd_partial_close(client: AsterClient, sym: str, pct: Decimal) -> None:
    flt, poss = await _get_filters(client, sym), await _positions_of(client, sym)
    if not poss:
        raise SystemExit("no position to reduce")
    pos = poss[0]
    qty = ((abs(Decimal(str(pos.position_amt))) * pct / 100) // flt.step_size) * flt.step_size
    if qty < flt.min_qty:
        raise SystemExit(f"partial size {qty} is below min step {flt.step_size}; increase pct")
    req = _cm.order_req(
        sym, _cm.close_side(pos.position_amt), "MARKET", qty, pos.position_side, f"manual-pc-{pct}"
    )
    await client.place_order("main", req)
    print(f"partial close {pct}% -> {qty}")


async def cmd_close(client: AsterClient, sym: str) -> None:
    for o in await client.open_orders("main", symbol=sym):
        await client.cancel_order("main", sym, orig_client_order_id=o.client_order_id)
    for pos in await _positions_of(client, sym):
        qty, ps = abs(Decimal(str(pos.position_amt))), pos.position_side
        req = _cm.order_req(
            sym, _cm.close_side(pos.position_amt), "MARKET", qty, ps, f"manual-close-{ps.value}"
        )
        await client.place_order("main", req)
    print(f"closed {sym}")


async def main() -> None:
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    cmd, sym, rest = sys.argv[1], sys.argv[2], sys.argv[3:]
    cfg = _cm.require_testnet(Settings(), "manual_master_order.py", use_system_exit=True)
    async with _cm.open_aster_client(cfg, timeout_s=20.0) as (_db, _c, _h, client):
        if cmd == "open":
            await cmd_open(
                client,
                sym,
                Decimal(rest[0]),
                Decimal(rest[1]),
                rest[2] if len(rest) > 2 else "long",
            )
        elif cmd == "open-nostop":
            await cmd_open(
                client, sym, Decimal(rest[0]), None, rest[1] if len(rest) > 1 else "long"
            )
        elif cmd in ("set-stop", "move-stop", "set-tp", "move-tp"):
            is_s = cmd.endswith("stop")
            kind, lbl = ("STOP_MARKET", "stop") if is_s else ("TAKE_PROFIT_MARKET", "TP")
            await cmd_set_protective(
                client, sym, Decimal(rest[0]), kind, lbl, cmd.startswith("move")
            )
        elif cmd == "partial-close":
            await cmd_partial_close(client, sym, Decimal(rest[0]))
        elif cmd == "close":
            await cmd_close(client, sym)
        else:
            print(__doc__)
            raise SystemExit(2)


if __name__ == "__main__":
    asyncio.run(main())
