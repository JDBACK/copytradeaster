"""Shared safe presenters and feed-cursor codecs over proven history facts."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from copytradeaster.application import models as m
from copytradeaster.domain.coercion import as_utc_datetime as as_utc_datetime
from copytradeaster.domain.models import format_money as _money
from copytradeaster.history.accounting import EpisodeMoney
from copytradeaster.history.models import Episode, TradeResolutionDTO
from copytradeaster.notifications.trade_cards import format_user_event
from copytradeaster.storage.episodes import AllocatedFill, EpisodeRepository, StoredEpisode
from copytradeaster.storage.events import EVENT_KINDS, StoredEvent
from copytradeaster.storage.history import HistoryScope

_SHARED = frozenset({"partial_history", "non_usdt_cost"})
_COMMISSION_ISSUES = _SHARED | {
    "income_incomplete",
    "fill_missing",
    "shared_fill_commission",
    "commission_missing",
    "commission_mismatch",
}
_FUNDING_ISSUES = _SHARED | {"income_incomplete", "funding_unattributed"}
_BUILDER_ISSUES = _SHARED | {"builder_unknown", "builder_unattributed", "builder_policy_conflict"}
_TRADE_FEED_KINDS = frozenset(
    {
        "POSITION_OPENED",
        "POSITION_INCREASED",
        "POSITION_REDUCED",
        "POSITION_CLOSED",
        "PROTECTION_SET",
        "PROTECTION_CHANGED",
        "PROTECTION_UNCONFIRMED",
    }
)
_SIDE_MAP = {"long": m.PositionSide.LONG, "short": m.PositionSide.SHORT}
_CURSOR_PREFIX = "v1:"
_CURSOR_FILTERS = frozenset({"all", "trade", "system"})


def _opt(value: Decimal | None) -> str | None:
    return None if value is None else _money(value)


def _as_dt(ms: int | None) -> datetime | None:
    if ms is None:
        return None
    if type(ms) is not int or ms < 0:
        raise ValueError("history time must be a nonnegative integer")
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def feed_kinds(activity_filter: m.ActivityFilter) -> list[str] | None:
    if activity_filter is m.ActivityFilter.TRADE:
        return sorted(_TRADE_FEED_KINDS)
    if activity_filter is m.ActivityFilter.SYSTEM:
        return sorted(EVENT_KINDS - _TRADE_FEED_KINDS)
    return None


def episode_side(direction: str) -> m.PositionSide | None:
    return _SIDE_MAP.get(direction)


def safe_symbol(payload: Mapping[str, Any]) -> str | None:
    if not isinstance(raw := payload.get("symbol"), str):
        return None
    s = raw.strip().upper()
    return s if s and len(s) <= 24 and all(c.isalnum() or c in "-_/" for c in s) else None


def payload_symbol(payload: Any) -> str | None:
    if isinstance(payload, str) and payload:
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return None
    return safe_symbol(payload) if isinstance(payload, Mapping) else None


def coerce_filter(value: Any) -> m.ActivityFilter:
    if isinstance(value, m.ActivityFilter):
        return value
    if isinstance(value, str):
        try:
            return m.ActivityFilter(value.strip().lower())
        except ValueError:
            pass
    raise m.ValidationError("activity filter is invalid")


def valid_limit(value: Any, default: int, label: str) -> int:
    lim = default if value is None else value
    if isinstance(lim, bool) or not isinstance(lim, int) or not 1 <= lim <= 50:
        raise m.ValidationError(f"{label} page limit is invalid")
    return lim


def encode_feed_cursor(scope: HistoryScope, flt: str, hw: int, occ: int, seq: int) -> str:
    body = {
        "filter": flt,
        "high_water": hw,
        "last_occurred_at": occ,
        "last_seq": seq,
        "scope": f"{scope.account_id}:{scope.environment}",
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")


def decode_feed_cursor(cursor: str) -> tuple[str, str, int, int, int]:
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise ValueError("feed cursor version is invalid")
    try:
        enc = cursor[len(_CURSOR_PREFIX) :]
        if not enc:
            raise ValueError
        data = json.loads(base64.urlsafe_b64decode(enc.encode("ascii")).decode())
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("feed cursor is invalid") from exc
    if not isinstance(data, dict):
        raise ValueError("feed cursor is invalid")
    sc, flt, hw, occ, seq = (
        data.get(k) for k in ("scope", "filter", "high_water", "last_occurred_at", "last_seq")
    )
    if not isinstance(sc, str) or ":" not in sc:
        raise ValueError("feed cursor scope is invalid")
    if not isinstance(flt, str) or flt not in _CURSOR_FILTERS:
        raise ValueError("feed cursor filter is invalid")
    if type(hw) is not int or hw < 0:
        raise ValueError("feed cursor high-water is invalid")
    if type(occ) is not int or occ < 0 or type(seq) is not int or seq < 1:
        raise ValueError("feed cursor position is invalid")
    if seq > hw:
        raise ValueError("feed cursor position is beyond the pinned snapshot")
    return sc, flt, hw, occ, seq


def parse_feed_cursor(
    cursor: int | str | None, scope: HistoryScope, flt: m.ActivityFilter
) -> tuple[int | None, int | None, int | None]:
    if (
        cursor is None
        or isinstance(cursor, int)
        or (isinstance(cursor, str) and cursor.isascii() and cursor.isdigit())
    ):
        if isinstance(cursor, bool) or (isinstance(cursor, int) and cursor < 0):
            raise m.ValidationError("feed cursor is invalid")
        return None, None, None
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise m.ValidationError("feed cursor is invalid")
    try:
        sc, c_flt, hw, occ, seq = decode_feed_cursor(cursor)
    except ValueError as exc:
        raise m.ValidationError(str(exc)) from exc
    if sc != f"{scope.account_id}:{scope.environment}":
        raise m.ValidationError("feed cursor scope mismatch")
    if c_flt != flt.value:
        raise m.ValidationError("feed cursor filter mismatch")
    return hw, occ, seq


def _comp(known: Decimal, relevant: frozenset[str], flat: frozenset[str]) -> m.MoneyComponent:
    own = tuple(sorted(flat & relevant))
    st = (
        m.MoneyState.COMPLETE
        if not own
        else (m.MoneyState.PARTIAL if known != 0 else m.MoneyState.UNAVAILABLE)
    )
    return m.MoneyComponent(_money(known), st, own)


def _money_view(
    money: EpisodeMoney, *, revision: int, as_of: datetime | None
) -> m.EpisodeMoneyView:
    flat = frozenset(money.issues)
    comm = _comp(money.commission, _COMMISSION_ISSUES, flat)
    fund = _comp(money.funding, _FUNDING_ISSUES, flat)
    bldr = _comp(money.builder, _BUILDER_ISSUES, flat)
    st = "net_complete" if money.net is not None else "gross_only"
    return m.EpisodeMoneyView(
        _money(money.gross), _opt(money.net), comm, fund, bldr, st, money.issues, as_of, revision
    )


def present_trade(
    ep: Episode,
    *,
    quantity_asset: str | None,
    money: EpisodeMoney | None = None,
    revision: int = 0,
    as_of: datetime | None = None,
) -> m.TradeListItem:
    closed = ep.closed_at is not None
    v = _money_view(money, revision=revision, as_of=as_of) if money is not None else None
    st = m.TradeState.CLOSED if closed else m.TradeState.OPEN
    ex_qty = _opt(ep.exit_qty if closed else ep.remaining_qty)
    rs = "gross_only" if v is None else v.result_state
    return m.TradeListItem(
        ep.public_ref,
        ep.symbol,
        quantity_asset,
        episode_side(ep.direction),
        st,
        m.EpisodeSource(ep.source),
        _as_dt(ep.opened_at),
        _as_dt(ep.closed_at),
        ex_qty,
        _money(ep.realized_pnl_gross),
        None if v is None else v.net,
        m.HistoryQuality(ep.quality),
        rs,
        v,
        _opt(ep.average_entry),
        _opt(ep.average_exit),
    )


def present_trade_detail(
    stored: StoredEpisode,
    *,
    quantity_asset: str | None,
    money: EpisodeMoney | None = None,
    as_of: datetime | None = None,
) -> m.TradeDetailDTO:
    ep = stored.episode
    t = present_trade(
        ep, quantity_asset=quantity_asset, money=money, revision=stored.revision, as_of=as_of
    )
    dur = (
        ep.closed_at - ep.opened_at
        if ep.opened_at is not None and ep.closed_at is not None
        else None
    )
    return m.TradeDetailDTO(
        t,
        _money(ep.entry_qty),
        _money(ep.exit_qty),
        _opt(ep.remaining_qty),
        _opt(ep.average_entry),
        _opt(ep.average_exit),
        dur,
        stored.revision,
        ep.position_side.value,
        t.result_state,
        t.money,
    )


def present_allocated_fill(r: AllocatedFill) -> m.FillFacts:
    return m.FillFacts(
        str(r.exchange_trade_id),
        str(r.order_id),
        r.side,
        _money(r.quantity),
        _money(r.price),
        _money(r.exchange_realized_pnl),
        _as_dt(r.occurred_at),
        _money(r.allocated_qty),
        r.role,
        _money(r.allocated_realized_gross),
        r.position_side,
    )


def present_event(
    stored: StoredEvent, *, money: EpisodeMoney | m.EpisodeMoneyView | None = None
) -> m.TradeEventItem:
    ev = stored.event
    v = _money_view(money, revision=0, as_of=None) if isinstance(money, EpisodeMoney) else money
    txt = format_user_event(ev, quantity_asset=ev.facts.get("quantity_asset"), money=v)
    return m.TradeEventItem(
        ev.event_ref, ev.kind, ev.trade_ref, _as_dt(ev.occurred_at), dict(ev.facts), txt
    )


def present_events(
    rows: Sequence[StoredEvent], money: Mapping[str, EpisodeMoney]
) -> tuple[m.TradeEventItem, ...]:
    return tuple(
        present_event(
            r,
            money=money.get(r.event.trade_ref)
            if r.event.kind == "POSITION_CLOSED" and r.event.trade_ref
            else None,
        )
        for r in rows
    )


@dataclass(frozen=True, slots=True)
class OwnedTradeRef:
    canonical_ref: str
    family_refs: tuple[str, ...]
    stored: StoredEpisode
    resolution: TradeResolutionDTO | None


async def resolve_owned_ref(
    episodes: EpisodeRepository, scope: HistoryScope, ref: str
) -> OwnedTradeRef | TradeResolutionDTO | None:
    if not isinstance(ref, str) or not ref:
        raise ValueError("trade reference is invalid")
    res = await episodes.get_resolution(scope, ref)
    if res is not None and res.kind == "split":
        targets = [
            t
            for t in dict.fromkeys(res.targets)
            if t != ref
            and (
                await episodes.get(scope, t) is not None
                or await episodes.get_resolution(scope, t) is not None
            )
        ]
        return replace(res, targets=tuple(targets))
    if (stored := await episodes.get(scope, ref)) is None:
        return None
    canon = stored.episode.public_ref
    return OwnedTradeRef(canon, await episodes.alias_family(scope, canon), stored, res)


def build_overview(
    summaries: Sequence[m.PositionSummaryDTO],
    *,
    available_usdt: Decimal | None,
    as_of: datetime | None,
    freshness: m.SnapshotFreshness,
) -> m.AccountOverview:
    cov = (
        m.RiskCoverage.COMPLETE
        if freshness is m.SnapshotFreshness.FRESH
        else m.RiskCoverage.PARTIAL
    )
    pnl = _money(sum((s.unrealized_profit for s in summaries), Decimal(0)))
    prot = sum(s.protection_state.value == "protected" for s in summaries)
    return m.AccountOverview(as_of, freshness, len(summaries), pnl, _opt(available_usdt), prot, cov)


def quantity_assets(
    symbols: Sequence[str], assets: Mapping[str, str | None]
) -> dict[str, str | None]:
    return {sym: assets.get(sym) for sym in symbols}


def risk_budget_steps(
    available: Decimal, *, min_percent: Decimal, max_percent: Decimal, step: Decimal
) -> tuple[m.RiskPreviewStep, ...]:
    if any(
        not isinstance(v, Decimal) or not v.is_finite()
        for v in (available, min_percent, max_percent, step)
    ):
        raise ValueError("risk preview inputs must be finite Decimals")
    if available < 0 or min_percent <= 0 or max_percent < min_percent or step <= 0:
        raise ValueError("risk preview range is invalid")
    steps, pct = [], min_percent
    while pct <= max_percent:
        steps.append(m.RiskPreviewStep(pct, available * pct))
        pct += step
    return tuple(steps)
