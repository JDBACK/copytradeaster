"""Symbol alias parsing, live ratio latching, and payload scaling for Signal Bridge."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from copytradeaster.bridge.protocol import BridgeEventPayload, BridgePositionPayload
from copytradeaster.domain.models import PositionKey, PosSide
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import CopyTradeRepo, SettingsRepo

log = get_logger(__name__)
_ALIAS_RATIO_QUANT = Decimal("0.0001")
_ALIAS_RATIO_MIN_FACTOR = Decimal("0.85")
_ALIAS_RATIO_MAX_FACTOR = Decimal("1.15")
_ALIAS_RATIOS_FLAG_KEY = "bridge_episode_alias_ratios_json"


@dataclass(frozen=True, slots=True)
class BridgeSymbolAlias:
    """Explicit symbol/price alias applied when the source symbol is unlisted on AsterDex."""

    target_symbol: str
    price_divisor: Decimal = Decimal("1")


def parse_bridge_symbol_aliases(raw: str) -> dict[str, BridgeSymbolAlias]:
    """Parse ``SRC:DST[:PRICE_DIVISOR]`` alias rules (e.g. ``SP500USDT:SPYUSDT:10``)."""
    aliases: dict[str, BridgeSymbolAlias] = {}
    text = (raw or "").strip()
    if not text:
        return aliases
    for entry in text.split(","):
        part = entry.strip()
        if not part:
            continue
        fields = [f.strip() for f in part.split(":")]
        if len(fields) not in (2, 3):
            raise ValueError(
                f"invalid CT_BRIDGE_SYMBOL_ALIASES entry {part!r}; "
                "expected SRC:DST or SRC:DST:PRICE_DIVISOR"
            )
        src, dst = fields[0].upper(), fields[1].upper()
        if not src or not dst or src == dst:
            raise ValueError(f"invalid CT_BRIDGE_SYMBOL_ALIASES symbols in {part!r}")
        if len(fields) == 3:
            try:
                divisor = Decimal(fields[2])
            except InvalidOperation as exc:
                raise ValueError(
                    f"invalid price divisor in CT_BRIDGE_SYMBOL_ALIASES {part!r}"
                ) from exc
            if not divisor.is_finite() or divisor <= 0:
                raise ValueError(
                    f"price divisor must be positive in CT_BRIDGE_SYMBOL_ALIASES {part!r}"
                )
        else:
            divisor = Decimal("1")
        aliases[src] = BridgeSymbolAlias(target_symbol=dst, price_divisor=divisor)
    return aliases


def resolve_alias(
    symbol: str,
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    known_symbols_provider: Callable[[], Collection[str]] | None,
) -> tuple[str, Decimal]:
    sym = symbol.strip().upper()
    alias = symbol_aliases.get(sym)
    if alias is None:
        return sym, Decimal("1")
    if known_symbols_provider is not None:
        known = {s.strip().upper() for s in known_symbols_provider() if s}
        if known and (sym in known or alias.target_symbol not in known):
            return sym, Decimal("1")
    return alias.target_symbol, alias.price_divisor


async def load_persisted_alias_ratios(
    settings: SettingsRepo | None,
    trades: CopyTradeRepo,
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    existing: dict[PositionKey, Decimal],
) -> None:
    """Restore episode-latched alias ratios for still-open episodes from SQLite."""
    if settings is None or not symbol_aliases:
        return
    try:
        raw = await settings.get_flag(_ALIAS_RATIOS_FLAG_KEY)
    except Exception as exc:
        log.warning("failed loading persisted alias ratios: %s", exc)
        return
    if not raw:
        return
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return
    if not isinstance(parsed, dict):
        return
    for raw_key, raw_val in parsed.items():
        if not isinstance(raw_key, str) or ":" not in raw_key:
            continue
        sym, side_str = raw_key.rsplit(":", 1)
        try:
            pos_side = PosSide(side_str)
            ratio = Decimal(str(raw_val))
        except (ValueError, InvalidOperation):
            continue
        if not ratio.is_finite() or ratio <= 0:
            continue
        key = PositionKey(symbol=sym, pos_side=pos_side)
        if key in existing:
            continue
        try:
            active = await trades.active_trade(sym, pos_side.value)
        except Exception:
            active = None
        if active is not None:
            existing[key] = ratio


async def persist_alias_ratios(
    settings: SettingsRepo | None,
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    ratios: Mapping[PositionKey, Decimal],
) -> None:
    if settings is None or not symbol_aliases:
        return
    payload = {
        f"{k.symbol}:{k.pos_side.value}": format(v, "f")
        for k, v in sorted(ratios.items(), key=lambda kv: (kv[0].symbol, kv[0].pos_side.value))
    }
    await settings.set_flag(_ALIAS_RATIOS_FLAG_KEY, json.dumps(payload, sort_keys=True))


async def fetch_alias_marks(
    positions: Collection[BridgePositionPayload],
    *,
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    known_symbols_provider: Callable[[], Collection[str]] | None,
    live_mark_provider: Callable[[str], Awaitable[Decimal | None]] | None,
    reset_keys: Collection[PositionKey],
    staged_ratios: Mapping[PositionKey, Decimal],
) -> dict[str, Decimal]:
    """Fetch live venue mark prices for unlatched or reset aliased target symbols."""
    if live_mark_provider is None or not symbol_aliases or not positions:
        return {}
    needed_targets: set[str] = set()
    for item in positions:
        target, _ = resolve_alias(item.symbol, symbol_aliases, known_symbols_provider)
        if target == item.symbol:
            continue
        pos_side = PosSide.LONG if item.pos_side == "LONG" else PosSide.SHORT
        key = PositionKey(symbol=target, pos_side=pos_side)
        if key not in staged_ratios or key in reset_keys:
            needed_targets.add(target)
    marks: dict[str, Decimal] = {}
    for target in sorted(needed_targets):
        try:
            px = await live_mark_provider(target)
        except Exception as exc:
            log.warning("alias live mark fetch failed for %s: %s", target, exc)
            continue
        if px is not None and px.is_finite() and px > 0:
            marks[target] = px
    return marks


def alias_position(
    item: BridgePositionPayload,
    *,
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    known_symbols_provider: Callable[[], Collection[str]] | None,
    prefetched_marks: Mapping[str, Decimal],
    reset_keys: Collection[PositionKey],
    staged_ratios: dict[PositionKey, Decimal],
) -> BridgePositionPayload:
    target, fallback_divisor = resolve_alias(item.symbol, symbol_aliases, known_symbols_provider)
    if target == item.symbol and fallback_divisor == Decimal("1"):
        return item
    pos_side = PosSide.LONG if item.pos_side == "LONG" else PosSide.SHORT
    key = PositionKey(symbol=target, pos_side=pos_side)
    if key in reset_keys:
        staged_ratios.pop(key, None)
    divisor = staged_ratios.get(key)
    if divisor is None:
        venue_mark = prefetched_marks.get(target)
        if venue_mark is not None and venue_mark > 0 and item.mark_price > 0:
            candidate = (item.mark_price / venue_mark).quantize(
                _ALIAS_RATIO_QUANT, rounding=ROUND_HALF_UP
            )
            lo = fallback_divisor * _ALIAS_RATIO_MIN_FACTOR
            hi = fallback_divisor * _ALIAS_RATIO_MAX_FACTOR
            if lo <= candidate <= hi:
                divisor = candidate
                log.info(
                    "latched alias ratio %s->%s (%s): %s (leader=%s venue=%s)",
                    item.symbol,
                    target,
                    pos_side.value,
                    divisor,
                    item.mark_price,
                    venue_mark,
                )
            else:
                log.warning(
                    "alias live ratio %s->%s=%s outside sanity band [%s, %s]; "
                    "latching fallback %s for episode",
                    item.symbol,
                    target,
                    candidate,
                    lo,
                    hi,
                    fallback_divisor,
                )
                divisor = fallback_divisor
        else:
            log.info(
                "latched fallback alias ratio %s->%s (%s): %s",
                item.symbol,
                target,
                pos_side.value,
                fallback_divisor,
            )
            divisor = fallback_divisor
        staged_ratios[key] = divisor

    def _scale_px(v: Decimal | None) -> Decimal | None:
        return (v / divisor) if v is not None else None

    return item.model_copy(
        update={
            "symbol": target,
            "qty": item.qty * divisor,
            "entry_price": item.entry_price / divisor,
            "mark_price": item.mark_price / divisor,
            "tp_price": _scale_px(item.tp_price),
            "sl_price": _scale_px(item.sl_price),
            "est_liq_price": _scale_px(item.est_liq_price),
        }
    )


def alias_events(
    events: list[BridgeEventPayload],
    symbol_aliases: Mapping[str, BridgeSymbolAlias],
    known_symbols_provider: Callable[[], Collection[str]] | None,
) -> list[BridgeEventPayload]:
    if not symbol_aliases or not events:
        return events
    out: list[BridgeEventPayload] = []
    for ev in events:
        target, _ = resolve_alias(ev.symbol, symbol_aliases, known_symbols_provider)
        out.append(ev.model_copy(update={"symbol": target}) if target != ev.symbol else ev)
    return out
