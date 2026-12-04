"""Derive protection events from confirmed order observations and the execution journal."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from copytradeaster.domain.coercion import parse_strict_decimal
from copytradeaster.domain.models import PosSide
from copytradeaster.domain.models import format_money as _money
from copytradeaster.storage.events import EventDraft
from copytradeaster.storage.history import HistoryRepository, HistoryScope

_PLACE_KINDS = {"PLACE_STOP": "stop", "PLACE_TP": "take_profit"}
_TERMINAL_PLACE_STATUS = frozenset({"CANCELED", "REJECTED", "EXPIRED"})
_TIME_SOURCES = frozenset({"observation", "command"})
BaselineKey = tuple[str | None, str]


@dataclass(frozen=True, slots=True)
class BaselineSlot:
    price: Decimal
    coid: str
    leg: PosSide | None = None
    command_key: str | None = None
    observed_at: int = 0


@dataclass(frozen=True, slots=True)
class ProtectionFact:
    coid: str
    kind: str
    status: str
    observed_at: int
    price: Decimal | None
    slot: str | None
    leg: PosSide | None = None
    command_key: str | None = None
    command_created_at: str | None = None
    time_source: str = "observation"


def _is_nonneg(value: object) -> bool:
    return type(value) is int and value >= 0


_REQUIRED_FACT_CHECKS: tuple[tuple[Callable[[ProtectionFact], bool], str], ...] = (
    (lambda f: f.kind in (*_PLACE_KINDS, "CANCEL_ORDER"), "unknown protection kind"),
    (lambda f: bool(f.coid), "protection order required"),
    (lambda f: _is_nonneg(f.observed_at), "protection time must be a nonnegative integer"),
    (
        lambda f: f.leg is None or isinstance(f.leg, PosSide),
        "protection leg must be a proven position side",
    ),
    (lambda f: f.command_key is None or bool(f.command_key), "protection command required"),
    (
        lambda f: f.command_created_at is None or isinstance(f.command_created_at, str),
        "protection command time must be text",
    ),
    (lambda f: f.time_source in _TIME_SOURCES, "protection time source must be explicit"),
)


async def _confirmed_cmd(commands, key: str | None):
    cmd = await commands.get(key) if key else None
    return cmd if cmd is not None and cmd["status"] == "CONFIRMED" else None


async def load_protection_facts(
    history: HistoryRepository,
    commands,
    scope: HistoryScope,
    symbol: str,
    start_ms: int,
    end_ms: int,
) -> tuple[dict[BaselineKey, BaselineSlot], list[ProtectionFact]]:
    """Assemble pre-window baseline and window protection facts from durable storage."""
    baseline: dict[BaselineKey, BaselineSlot] = {}
    for row in await history.latest_protection_places(scope, symbol, start_ms):
        ckey = row["command_key"]
        if (cmd := await _confirmed_cmd(commands, ckey)) is None:
            continue
        slot, price = _PLACE_KINDS.get(str(cmd["kind"])), _payload_price(cmd["payload"])
        if slot is None or price is None:
            continue
        coid = str(row["client_order_id"])
        if await history.protection_canceled_before(scope, symbol, coid, start_ms):
            continue
        leg = _payload_leg(cmd["payload"])
        key = (leg.value if leg else None, slot)
        baseline[key] = BaselineSlot(price, coid, leg, str(ckey), int(row["observed_at"]))
    facts: list[ProtectionFact] = []
    for row in await history.protection_observations(scope, symbol, start_ms, end_ms):
        kind, ckey = str(row["kind"]), row["command_key"]
        if (cmd := await _confirmed_cmd(commands, ckey)) is None:
            continue
        slot: str | None = None
        price: Decimal | None = None
        leg: PosSide | None = None
        if kind in _PLACE_KINDS:
            slot = _PLACE_KINDS.get(str(cmd["kind"]))
            if slot is None or slot != _PLACE_KINDS[kind]:
                continue
            coid = str(row["client_order_id"])
            price, leg = _payload_price(cmd["payload"]), _payload_leg(cmd["payload"])
        elif kind == "CANCEL_ORDER":
            coid = _payload_replaced(cmd["payload"]) or str(row["client_order_id"])
            if not coid:
                continue
            placed = await commands.by_client_order_id(scope.account_id, coid)
            if (
                placed is not None
                and placed["status"] == "CONFIRMED"
                and str(placed["kind"]) in _PLACE_KINDS
            ):
                slot = _PLACE_KINDS[str(placed["kind"])]
                price, leg = _payload_price(placed["payload"]), _payload_leg(placed["payload"])
        else:
            continue
        created = cmd["created_at"]
        ck, ct = (str(ckey) if ckey else None), (str(created) if created is not None else None)
        obs = int(row["observed_at"])
        facts.append(ProtectionFact(coid, kind, str(row["status"]), obs, price, slot, leg, ck, ct))
    return baseline, facts


def protection_events(
    symbol: str,
    baseline: Mapping[BaselineKey, BaselineSlot],
    facts: Sequence[ProtectionFact],
    *,
    recorded_at: int,
    notify_eligible: bool,
) -> list[EventDraft]:
    """Fold protection facts into drafts; a repeat fold is state-stable."""
    if not symbol:
        raise ValueError("protection symbol required")
    if not _is_nonneg(recorded_at):
        raise ValueError("recorded_at must be a nonnegative integer")
    state: dict[BaselineKey, BaselineSlot] = {}
    for key, held in baseline.items():
        leg_key, slot = _require_baseline_key(key)
        _require_level(held.price)
        if not held.coid:
            raise ValueError("baseline protection order required")
        if held.leg is not None and held.leg.value != leg_key:
            raise ValueError("baseline leg disagrees with its key")
        if held.command_key is not None and not held.command_key:
            raise ValueError("baseline protection command required")
        if not _is_nonneg(held.observed_at):
            raise ValueError("baseline protection time must be a nonnegative integer")
        state[(leg_key, slot)] = held

    drafts: list[EventDraft] = []

    def _emit(kind: str, f: ProtectionFact, slot: str, **extra: object) -> None:
        payload: dict[str, object] = {
            "symbol": symbol,
            "slot": slot,
            **extra,
            "leg": f.leg.value if f.leg is not None else None,
            "command_key": f.command_key,
            "command_created_at": f.command_created_at,
            "time_source": f.time_source,
        }
        dkey = f"evt:prot:{kind}:{symbol}:{f.coid}"
        drafts.append(
            EventDraft(kind, None, f.observed_at, recorded_at, payload, dkey, notify_eligible)
        )

    seen: set[str] = set()
    for f in sorted(
        facts,
        key=lambda item: (
            item.observed_at,
            item.command_created_at or "",
            0 if item.kind in _PLACE_KINDS else 1,
            item.coid,
        ),
    ):
        _require_fact(symbol, f)
        if f.kind in _PLACE_KINDS:
            if f.status in _TERMINAL_PLACE_STATUS or f.price is None or f.coid in seen:
                continue
            seen.add(f.coid)
            slot = _PLACE_KINDS[f.kind]
            key = (f.leg.value if f.leg is not None else None, slot)
            cur = state.get(key)
            if cur is None:
                _emit("PROTECTION_SET", f, slot, new_price=_money(f.price))
            elif cur.price != f.price:
                _emit(
                    "PROTECTION_CHANGED",
                    f,
                    slot,
                    old_price=_money(cur.price),
                    new_price=_money(f.price),
                )
            state[key] = BaselineSlot(f.price, f.coid, f.leg, f.command_key, f.observed_at)
            continue
        if f.slot is None or f.leg is None:
            continue
        key = (f.leg.value, f.slot)
        cur = state.get(key)
        if cur is None:
            if f.price is None:
                continue
            cur = state[key] = BaselineSlot(f.price, f.coid, f.leg, observed_at=f.observed_at)
        if cur.coid == f.coid:
            _emit("PROTECTION_UNCONFIRMED", f, f.slot, last_price=_money(cur.price))
            del state[key]
    return drafts


def _require_baseline_key(key: object) -> BaselineKey:
    if not isinstance(key, tuple) or len(key) != 2:
        raise ValueError("baseline protection key must be (leg, slot)")
    leg_key, slot = key
    if leg_key is not None:
        try:
            if not isinstance(leg_key, str) or not leg_key:
                raise ValueError
            PosSide(leg_key)
        except ValueError:
            raise ValueError("baseline leg must be a proven position side") from None
    if slot not in ("stop", "take_profit"):
        raise ValueError("unknown protection slot")
    return leg_key, slot


def _require_level(price: Decimal | None) -> Decimal:
    try:
        if not isinstance(price, Decimal):
            raise ValueError
        parsed = parse_strict_decimal(price, min_value=Decimal(0), inclusive_min=False)
    except (TypeError, ValueError):
        raise ValueError("protection price must be a positive Decimal") from None
    assert parsed is not None
    return parsed


def _require_fact(symbol: str, fact: ProtectionFact) -> None:
    del symbol
    for check, msg in _REQUIRED_FACT_CHECKS:
        if not check(fact):
            raise ValueError(msg)
    if fact.price is not None:
        _require_level(fact.price)
    if fact.kind in _PLACE_KINDS:
        if fact.slot is not None and fact.slot != _PLACE_KINDS[fact.kind]:
            raise ValueError("protection slot disagrees with its kind")
    elif fact.slot is not None and fact.slot not in ("stop", "take_profit"):
        raise ValueError("unknown protection slot")


def _parse_payload(payload: object) -> dict[str, object]:
    if not isinstance(payload, str):
        return {}
    try:
        data = json.loads(payload)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _payload_price(payload: object) -> Decimal | None:
    raw = _parse_payload(payload).get("stopPrice")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None
    try:
        return parse_strict_decimal(raw, min_value=Decimal(0), inclusive_min=False)
    except (TypeError, ValueError):
        return None


def _payload_leg(payload: object) -> PosSide | None:
    # Aster omits positionSide in one-way mode (BOTH); unparsable values stay None.
    raw = _parse_payload(payload).get("positionSide")
    if raw is None:
        return PosSide.BOTH
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return PosSide(raw.strip().upper())
    except ValueError:
        return None


def _payload_replaced(payload: object) -> str | None:
    replaced = _parse_payload(payload).get("origClientOrderId")
    return replaced if isinstance(replaced, str) and replaced else None
