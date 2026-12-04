"""Pure follower quantity projection from fills and authoritative starting seeds."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal, localcontext
from typing import Literal

from copytradeaster.aster.models import UserTradeDTO
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.history import models as hm

ZERO = Decimal(0)


def project_with_transitions(
    fills: Sequence[UserTradeDTO],
    *,
    symbol: str,
    seeds: Mapping[PosSide, hm.PositionSeed],
    reference: Callable[[UserTradeDTO, str], str],
    order_sources: Mapping[int, hm.TradeSource] | None = None,
) -> hm.ProjectionResult:
    """Project episodes and per-allocation transitions in stable (occurred_at, trade_id) order."""
    if PosSide.BOTH in seeds and len(seeds) > 1:
        raise ValueError("mixed position modes require an explicit boundary")
    sources = order_sources or {}
    seen: dict[int, UserTradeDTO] = {}
    active: dict[PosSide, hm.Episode] = {}
    quantities = {leg: seed.quantity for leg, seed in seeds.items()}
    completed: list[hm.Episode] = []
    transitions: list[hm.EpisodeTransition] = []
    for leg, seed in seeds.items():
        if leg != PosSide.BOTH and seed.quantity is not None and seed.quantity < 0:
            raise ValueError("hedge seed quantity must be nonnegative")
        if seed.quantity != ZERO:
            qty = None if seed.quantity is None else abs(seed.quantity)
            active[leg] = hm.Episode(
                seed.public_ref or "",
                symbol,
                leg,
                _direction(leg, seed.quantity),
                None,
                None,
                qty,
                quality="partial_history",
            )
    with localcontext(prec=80):
        for fill in sorted(fills, key=lambda f: (f.time, f.trade_id)):
            if fill.symbol != symbol or fill.position_side not in seeds:
                raise ValueError("fill scope has no authoritative seed")
            if fill.trade_id in seen:
                if seen[fill.trade_id] != fill:
                    raise ValueError("conflicting fill identity")
                continue
            seen[fill.trade_id] = fill
            leg = fill.position_side
            quantity = quantities[leg]
            src = sources.get(fill.order_id, "unknown")
            if quantity is None:
                ep = active[leg]
                active[leg] = replace(
                    ep,
                    realized_pnl_gross=ep.realized_pnl_gross + fill.realized_pnl,
                    source=_source(ep, src),
                    allocations=ep.allocations + (_alloc(fill, fill.qty, "unknown"),),
                )
                continue
            delta = fill.qty if fill.side == Side.BUY else -fill.qty
            if leg == PosSide.SHORT:
                delta = -delta
            if leg != PosSide.BOTH and quantity + delta < ZERO:
                raise ValueError("hedge reduction exceeds known quantity; history has a gap")
            closing = quantity != ZERO and (quantity > ZERO) != (delta > ZERO)
            close_qty = min(abs(quantity), fill.qty) if closing else ZERO
            entry_qty = fill.qty - close_qty
            if not closing and fill.realized_pnl != ZERO:
                raise ValueError("realized PnL on entry contradicts known starting position")
            if closing:
                ep, rem = active[leg], abs(quantity) - close_qty
                if close_qty != ZERO:
                    gross = (
                        fill.realized_pnl
                        if close_qty == fill.qty
                        else fill.realized_pnl * close_qty / fill.qty
                    )
                    transitions.append(_transition(ep, fill, "exit", close_qty, rem, gross))
                ep = replace(
                    ep,
                    remaining_qty=rem,
                    exit_qty=ep.exit_qty + close_qty,
                    exit_quote=ep.exit_quote + close_qty * fill.price,
                    realized_pnl_gross=ep.realized_pnl_gross + fill.realized_pnl,
                    source=_source(ep, src),
                    closed_at=fill.time if rem == ZERO else None,
                    allocations=ep.allocations + (_alloc(fill, close_qty, "exit"),),
                )
                if rem == ZERO:
                    completed.append(ep)
                    del active[leg]
                else:
                    active[leg] = ep
            if entry_qty:
                if leg not in active:
                    direction = _direction(leg, delta)
                    active[leg] = hm.Episode(
                        reference(fill, direction), symbol, leg, direction, fill.time, None, ZERO
                    )
                ep = active[leg]
                rem = (ep.remaining_qty or ZERO) + entry_qty
                transitions.append(_transition(ep, fill, "entry", entry_qty, rem, ZERO))
                active[leg] = replace(
                    ep,
                    remaining_qty=rem,
                    entry_qty=ep.entry_qty + entry_qty,
                    entry_quote=ep.entry_quote + entry_qty * fill.price,
                    source=_source(ep, src),
                    allocations=ep.allocations + (_alloc(fill, entry_qty, "entry"),),
                )
            quantities[leg] = quantity + delta
    all_eps = completed + list(active.values())
    episodes = tuple(
        sorted(all_eps, key=lambda e: (-1 if e.opened_at is None else e.opened_at, e.public_ref))
    )
    ordered = tuple(sorted(transitions, key=lambda t: (t.occurred_at, t.trade_id)))
    return hm.ProjectionResult(episodes, ordered)


def project_episodes(
    fills: Sequence[UserTradeDTO],
    *,
    symbol: str,
    seeds: Mapping[PosSide, hm.PositionSeed],
    reference: Callable[[UserTradeDTO, str], str],
    order_sources: Mapping[int, hm.TradeSource] | None = None,
) -> tuple[hm.Episode, ...]:
    """Project episodes without returning transitions."""
    return project_with_transitions(
        fills, symbol=symbol, seeds=seeds, reference=reference, order_sources=order_sources
    ).episodes


def _direction(leg: PosSide, qty: Decimal | None) -> Literal["long", "short", "unknown"]:
    return "unknown" if qty is None else ("short" if leg == PosSide.SHORT or qty < ZERO else "long")


def _alloc(
    fill: UserTradeDTO, qty: Decimal, role: Literal["entry", "exit", "unknown"]
) -> hm.FillAllocation:
    return hm.FillAllocation(fill.trade_id, fill.order_id, qty, role, fill.time)


def _transition(
    ep: hm.Episode,
    fill: UserTradeDTO,
    role: Literal["entry", "exit"],
    qty: Decimal,
    rem: Decimal | None,
    gross: Decimal,
) -> hm.EpisodeTransition:
    f = fill
    return hm.EpisodeTransition(
        ep.public_ref,
        ep.symbol,
        ep.position_side,
        f.trade_id,
        f.order_id,
        role,
        f.time,
        qty,
        rem,
        f.price,
        gross,
    )


def _source(ep: hm.Episode, new: hm.TradeSource) -> hm.TradeSource:
    if not ep.allocations:
        return new if ep.quality == "complete" else "unknown"
    return "unknown" if "unknown" in (ep.source, new) else (new if ep.source == new else "mixed")
