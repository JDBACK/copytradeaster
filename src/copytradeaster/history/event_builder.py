"""Derive immutable user events from confirmed episode transitions."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal

from copytradeaster.aster.models import UserTradeDTO
from copytradeaster.domain.models import format_money
from copytradeaster.history.models import (
    LIVE_ELIGIBLE_MS,
    Episode,
    EpisodeTransition,
    FillAllocation,
    ProjectionResult,
)
from copytradeaster.storage.events import EventDraft, StoredEvent

_TRANSITION_PREFIX = "hist1:fill:"
_CORRECTION_PREFIX = "hist1:corrected:"
_LEGACY_PREFIX = "evt:"
_POSITION_KINDS = frozenset(
    {"POSITION_OPENED", "POSITION_INCREASED", "POSITION_REDUCED", "POSITION_CLOSED"}
)
_CORRECTION_REASON = "legacy evt:* interpretation superseded by deterministic transition events"


def episode_events(
    previous: Mapping[str, Episode],
    result: ProjectionResult,
    fills: Mapping[int, UserTradeDTO],
    existing: Sequence[StoredEvent],
    *,
    account_id: str,
    environment: str,
    notify_eligible: bool,
    recorded_at: int,
    rollout_floor_ms: int | None = None,
) -> list[EventDraft]:
    """Translate uncovered projection transitions and legacy lineages into event drafts."""
    if type(recorded_at) is not int or recorded_at < 0:
        raise ValueError("recorded_at must be a nonnegative integer")
    if not account_id or not environment:
        raise ValueError("event scope requires account_id and environment")
    if rollout_floor_ms is not None and (type(rollout_floor_ms) is not int or rollout_floor_ms < 0):
        raise ValueError("rollout_floor_ms must be None or a nonnegative integer")
    episodes = {ep.public_ref: ep for ep in result.episodes}
    if any(t.ref not in episodes for t in result.transitions):
        raise ValueError("transition without a projected episode")
    if any(
        s.scope.account_id != account_id or s.scope.environment != environment for s in existing
    ):
        raise ValueError("stored event scope mismatch")

    legacy_by_trade: dict[str, list[StoredEvent]] = {}
    modern_by_trade: set[str] = set()
    corrected_trades: set[str] = set()
    for s in sorted(existing, key=lambda item: item.seq):
        ev = s.event
        if ev.trade_ref is None:
            continue
        if ev.kind in _POSITION_KINDS and ev.dedup_key.startswith(_LEGACY_PREFIX):
            legacy_by_trade.setdefault(ev.trade_ref, []).append(s)
        elif ev.dedup_key.startswith(_TRANSITION_PREFIX):
            modern_by_trade.add(ev.trade_ref)
        elif ev.dedup_key.startswith(_CORRECTION_PREFIX):
            corrected_trades.add(ev.trade_ref)

    indexed = _index_transitions(result.transitions)
    scope_tag = f"{account_id}:{environment}"
    drafts: list[EventDraft] = []
    for episode in result.episodes:
        ref = episode.public_ref
        stored = previous.get(ref)
        if stored is not None and (
            stored.symbol != episode.symbol or stored.position_side != episode.position_side
        ):
            raise ValueError("episode identity changed scope")
        superseded = legacy_by_trade.get(ref, ())
        forced = bool(superseded) and ref not in modern_by_trade
        if not forced and stored is not None:
            covered = _allocation_identities(stored.allocations)
            had_entry = any(a.role == "entry" for a in stored.allocations)
        else:
            covered, had_entry = set(), False
        entries_emitted = 0
        for transition, seq in indexed.get(ref, ()):
            if (transition.trade_id, transition.role, seq) in covered:
                if transition.role == "entry":
                    entries_emitted += 1
                continue
            fill = fills.get(transition.trade_id)
            if fill is None or fill.symbol != transition.symbol:
                raise ValueError("allocated fill is not a proven fact")
            eligible = (
                notify_eligible
                and (rollout_floor_ms is None or transition.occurred_at >= rollout_floor_ms)
                and 0 <= recorded_at - transition.occurred_at <= LIVE_ELIGIBLE_MS
            )
            drafts.append(
                _transition_draft(
                    episode,
                    transition,
                    seq,
                    opened=not had_entry and entries_emitted == 0,
                    eligible=eligible,
                    recorded_at=recorded_at,
                    scope_tag=scope_tag,
                )
            )
            if transition.role == "entry":
                entries_emitted += 1
        if superseded and ref not in corrected_trades:
            refs = sorted({s.event.event_ref for s in superseded})
            drafts.append(
                _make_draft(
                    "HISTORY_CORRECTED",
                    episode,
                    max(s.event.occurred_at for s in superseded),
                    recorded_at,
                    {
                        "symbol": episode.symbol,
                        "reason": _CORRECTION_REASON,
                        "superseded_event_refs": json.dumps(refs, separators=(",", ":")),
                        "superseded_count": len(refs),
                    },
                    f"{_CORRECTION_PREFIX}{scope_tag}:{episode.symbol}:{ref}",
                    False,
                )
            )
    return drafts


def _index_transitions(
    transitions: Sequence[EpisodeTransition],
) -> dict[str, list[tuple[EpisodeTransition, int]]]:
    counts: Counter[tuple[str, int, str]] = Counter()
    indexed: dict[str, list[tuple[EpisodeTransition, int]]] = {}
    for t in transitions:
        marker = (t.ref, t.trade_id, t.role)
        indexed.setdefault(t.ref, []).append((t, counts[marker]))
        counts[marker] += 1
    return indexed


def _allocation_identities(allocations: Sequence[FillAllocation]) -> set[tuple[int, str, int]]:
    counts: Counter[tuple[int, str]] = Counter()
    covered: set[tuple[int, str, int]] = set()
    for a in allocations:
        marker = (a.trade_id, a.role)
        covered.add((a.trade_id, a.role, counts[marker]))
        counts[marker] += 1
    return covered


def _make_draft(
    kind: str,
    episode: Episode,
    occurred_at: int,
    recorded_at: int,
    facts: dict[str, object],
    dedup_key: str,
    eligible: bool,
) -> EventDraft:
    return EventDraft(
        kind, episode.public_ref, occurred_at, recorded_at, facts, dedup_key, eligible
    )


def _transition_draft(
    episode: Episode,
    t: EpisodeTransition,
    seq: int,
    *,
    opened: bool,
    eligible: bool,
    recorded_at: int,
    scope_tag: str,
) -> EventDraft:
    base: dict[str, object] = {
        "symbol": episode.symbol,
        "direction": episode.direction,
        "side": episode.position_side.value,
        "quality": episode.quality,
        "source": episode.source,
    }
    occurred_at = t.occurred_at
    if t.role == "entry" and opened:
        kind = "POSITION_OPENED"
        extra: dict[str, object] = {
            "entry_qty": _money(t.qty),
            "entry_price": _money(t.price),
            "remaining_qty": _maybe_money(t.remainder),
        }
    elif t.role == "entry":
        kind = "POSITION_INCREASED"
        extra = {
            "added_qty": _money(t.qty),
            "price": _money(t.price),
            "remaining_qty": _maybe_money(t.remainder),
            "entry_qty": _money(episode.entry_qty),
        }
    elif t.remainder == 0:
        kind = "POSITION_CLOSED"
        occurred_at = episode.closed_at if episode.closed_at is not None else t.occurred_at
        extra = {
            "entry_qty": _money(episode.entry_qty),
            "entry_price": _maybe_money(episode.average_entry),
            "exit_qty": _money(episode.exit_qty),
            "exit_price": _maybe_money(episode.average_exit),
            "realized_gross": _money(episode.realized_pnl_gross),
            "duration_ms": occurred_at - episode.opened_at
            if episode.opened_at is not None
            else None,
        }
    else:
        kind = "POSITION_REDUCED"
        extra = {
            "closed_qty": _money(t.qty),
            "close_price": _money(t.price),
            "remaining_qty": _maybe_money(t.remainder),
            "realized_gross": _money(t.closed_gross),
        }
    key = f"{_TRANSITION_PREFIX}{scope_tag}:{t.symbol}:{t.trade_id}:{t.role}:{seq}"
    return _make_draft(kind, episode, occurred_at, recorded_at, {**base, **extra}, key, eligible)


def _money(value: Decimal) -> str:
    return format_money(value, strip_zeros=False)


def _maybe_money(value: Decimal | None) -> str | None:
    return _money(value) if value is not None else None
