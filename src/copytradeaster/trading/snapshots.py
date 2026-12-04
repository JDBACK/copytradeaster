"""Process-local follower snapshot store shared by engine and Mini App presentation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal

from copytradeaster.domain.models import AccountState, PositionState, PosSide
from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
ACCOUNT_RESOURCES = frozenset({"dashboard", "positions", "status"})
QUOTE_RESOURCES = frozenset({"dashboard", "positions"})


@dataclass(frozen=True, slots=True)
class SnapshotPublication:
    account_id: str
    state: AccountState
    captured_at: datetime
    published_at: datetime
    revision: int
    resources: frozenset[str]
    source: str


SnapshotListener = Callable[[SnapshotPublication], None]


class FollowerSnapshotStore:
    """Latest-wins in-memory follower snapshot store with monotonic revisions."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._entries: dict[str, SnapshotPublication] = {}
        self._listeners: set[SnapshotListener] = set()

    def get(self, account_id: str) -> SnapshotPublication | None:
        return self._entries.get(account_id)

    def active_symbols(self) -> set[str]:
        """Return uppercase symbols of all non-zero follower positions currently cached."""
        return {
            sym
            for rec in self._entries.values()
            for key, pos in rec.state.positions.items()
            if pos.qty != 0 and (sym := str(key.symbol or "").strip().upper()) and sym != "*"
        }

    def _emit(self, rec: SnapshotPublication) -> SnapshotPublication:
        self._entries[rec.account_id] = rec
        for fn in tuple(self._listeners):
            try:
                fn(rec)
            except Exception:
                log.exception("follower snapshot listener failed account_id=%s", rec.account_id)
        return rec

    def publish(
        self,
        state: AccountState,
        *,
        captured_at: datetime | None = None,
        source: str = "rest",
        resources: frozenset[str] = ACCOUNT_RESOURCES,
    ) -> SnapshotPublication:
        now, prev = self._clock(), self._entries.get(state.account_id)
        rev = 1 if prev is None else prev.revision + 1
        rec = SnapshotPublication(
            state.account_id, state, captured_at or now, now, rev, resources, source
        )
        return self._emit(rec)

    def apply_mark_prices(
        self, prices: Mapping[str, Decimal], *, published_at: datetime | None = None
    ) -> tuple[SnapshotPublication, ...]:
        """Apply public mark quotes to open display positions without refreshing REST age."""
        quotes = {
            str(s).strip().upper(): p
            for s, p in prices.items()
            if isinstance(p, Decimal) and p.is_finite() and p > 0
        }
        if not quotes:
            return ()
        now, changed = published_at or self._clock(), []
        for aid, prev in tuple(self._entries.items()):
            positions, eq_delta, dirty = dict(prev.state.positions), Decimal(0), False
            for key, pos in prev.state.positions.items():
                mark = quotes.get(key.symbol.upper())
                if pos.qty == 0 or mark is None or mark == pos.mark_price:
                    continue
                upnl = _unrealized(pos, mark)
                eq_delta += upnl - pos.unrealized_profit
                positions[key] = replace(pos, mark_price=mark, unrealized_profit=upnl)
                dirty = True
            if not dirty:
                continue
            eq = None if prev.state.equity_usdt is None else prev.state.equity_usdt + eq_delta
            st = replace(prev.state, positions=positions, equity_usdt=eq)
            rec = SnapshotPublication(
                aid, st, prev.captured_at, now, prev.revision + 1, QUOTE_RESOURCES, "mark-price"
            )
            changed.append(self._emit(rec))
        return tuple(changed)

    def republish(
        self, account_id: str, *, resources: frozenset[str], source: str
    ) -> SnapshotPublication | None:
        if (prev := self._entries.get(account_id)) is None:
            return None
        now, rev = self._clock(), prev.revision + 1
        rec = SnapshotPublication(
            account_id, prev.state, prev.captured_at, now, rev, resources, source
        )
        return self._emit(rec)

    def discard(self, account_id: str) -> None:
        self._entries.pop(account_id, None)

    def subscribe(self, listener: SnapshotListener) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)


def _unrealized(pos: PositionState, mark: Decimal) -> Decimal:
    s = pos.key.pos_side
    q = -abs(pos.qty) if s == PosSide.SHORT else (abs(pos.qty) if s == PosSide.LONG else pos.qty)
    return q * (mark - pos.entry_price)
