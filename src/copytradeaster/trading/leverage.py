"""RAM leverage control-plane: pre-provisioned follower leverage with zero hot-path I/O."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from copytradeaster.aster.trading_api import AsterError, is_unknown_outcome
from copytradeaster.logging_utils import error_category, get_logger

log = get_logger(__name__)
CATALOG_REFRESH_S, MAINTENANCE_INTERVAL_S = 300.0, 10.0
PREPARE_PACING_S, DEFAULT_CONCURRENCY = 0.25, 2


class LeverageError(RuntimeError):
    """Safe control-plane failure; details stay in local logs."""


def _err_cat(exc: BaseException) -> str:
    return (
        "aster"
        if isinstance(exc, AsterError) and not exc.code
        else error_category(exc, separator=":")
    )


def _pos_brackets(brackets: Iterable[Any]) -> list[Any]:
    return [b for b in brackets if type(b.initial_leverage) is int and b.initial_leverage > 0]


def _valid_brackets(response: Any) -> tuple[Any, ...]:
    if not (items := _pos_brackets(response.brackets)):
        raise LeverageError("empty leverage bracket")
    return tuple(
        sorted(
            items,
            key=lambda b: (
                b.notional_floor if b.notional_floor is not None else Decimal(0),
                b.notional_cap if b.notional_cap is not None else Decimal("Infinity"),
            ),
        )
    )


def _max_initial_leverage(response: Any) -> int:
    return max(b.initial_leverage for b in _valid_brackets(response))


def _max_leverage_for_notional(brackets: Iterable[Any], notional: Decimal) -> int | None:
    if not (items := _pos_brackets(brackets)):
        return None
    capped = [b for b in items if b.notional_cap is not None and b.notional_cap > 0]
    if not capped or notional <= 0:
        return max(b.initial_leverage for b in items)
    ordered = sorted(
        capped,
        key=lambda b: (b.notional_cap, b.notional_floor or Decimal(0)),
    )
    for b in ordered:
        if (b.notional_floor or Decimal(0)) <= notional <= b.notional_cap:
            return b.initial_leverage
    for b in ordered:
        if notional <= b.notional_cap:
            return b.initial_leverage
    return min(b.initial_leverage for b in ordered)


def _max_notional_for_leverage(brackets: Iterable[Any], leverage: int) -> Decimal | None:
    if leverage <= 0 or not (items := _pos_brackets(brackets)):
        return None
    if not (matching := [b for b in items if b.initial_leverage >= leverage]):
        return Decimal(0)
    if any(b.notional_cap is None for b in matching):
        return None
    caps = [b.notional_cap for b in matching if b.notional_cap is not None and b.notional_cap > 0]
    return max(caps) if caps else Decimal(0)


@dataclass(frozen=True, slots=True)
class CandidateLeverage:
    leverage: int
    observed_at: float
    revision: int


@dataclass(frozen=True, slots=True)
class ConfirmedLeverage:
    leverage: int
    confirmed_at: float
    catalog_revision: int
    sequence: int = -1


@dataclass(frozen=True, slots=True)
class PrepareReport:
    confirmed: dict[str, int]
    failed: dict[str, str]


class LeverageManager:
    """RAM control-plane for candidate and account-confirmed follower leverage."""

    def __init__(
        self,
        *,
        client_for: Callable[[str], Any],
        symbols: Collection[str],
        accounts: Callable[[], Collection[str]],
        catalog_account: str = "main",
        concurrency: int = DEFAULT_CONCURRENCY,
        refresh_after_s: float = CATALOG_REFRESH_S,
        maintenance_interval_s: float = MAINTENANCE_INTERVAL_S,
        pacing_s: float = PREPARE_PACING_S,
        mutation_context: Callable | None = None,
        operator_max_leverage: int | None = None,
    ) -> None:
        self._client_for, self._mutation_context = client_for, mutation_context
        self._operator_max_leverage, self._accounts = operator_max_leverage, accounts
        self._symbols = tuple(
            dict.fromkeys(sym for s in symbols if (sym := s.strip().upper()) and sym != "*")
        )
        self._dynamic_symbols: set[str] = set()
        self._catalog_account, self._refresh_after_s = catalog_account, refresh_after_s
        self._maintenance_interval_s, self._pacing_s = maintenance_interval_s, pacing_s
        self._candidate: dict[str, CandidateLeverage] = {}
        self._brackets: dict[str, tuple[Any, ...]] = {}
        self._confirmed: dict[tuple[str, str], ConfirmedLeverage] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._catalog_locks: dict[str, asyncio.Lock] = {}
        self._pending: set[tuple[str, str]] = set()
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._catalog_attempted_at: float | None = None
        self._revision = self._state_seq = 0

    def _next_revision(self) -> int:
        self._revision += 1
        return self._revision

    def _ceiling(self, cap: int) -> int:
        return min(cap, self._operator_max_leverage or cap)

    def _record_confirmed(self, aid: str, sym: str, lev: int, rev: int) -> int:
        self._state_seq += 1
        self._confirmed[(aid, sym)] = ConfirmedLeverage(lev, time.monotonic(), rev, self._state_seq)
        return lev

    def confirmed(self, account_id: str, symbol: str) -> int | None:
        return None if (it := self._confirmed.get((account_id, symbol))) is None else it.leverage

    def venue_max(self, symbol: str, *, notional: Decimal | None = None) -> int | None:
        """Cached exchange maximum leverage for ``symbol`` (optionally notional-tier aware)."""
        norm = symbol.strip().upper()
        if notional is not None and norm in self._brackets:
            if (tier := _max_leverage_for_notional(self._brackets[norm], notional)) is not None:
                return tier
        cand = self._candidate.get(norm)
        return cand.leverage if cand is not None else None

    def max_notional_for_leverage(self, symbol: str, leverage: int) -> Decimal | None:
        """Cached exchange maximum notional supporting ``leverage`` (None if unknown/uncapped)."""
        brackets = self._brackets.get(symbol.strip().upper())
        return _max_notional_for_leverage(brackets, leverage) if brackets else None

    def register_symbol(self, symbol: str) -> None:
        norm = str(symbol or "").strip().upper()
        if norm and norm != "*" and norm not in self._symbols:
            self._dynamic_symbols.add(norm)

    def tracked_symbols(self) -> tuple[str, ...]:
        if not self._dynamic_symbols:
            return self._symbols
        return tuple(dict.fromkeys([*self._symbols, *sorted(self._dynamic_symbols)]))

    async def ensure_symbol_max_leverage(
        self, symbol: str, *, notional: Decimal | None = None
    ) -> int | None:
        """Return cached venue max leverage or lazily fetch and cache ``leverageBracket``."""
        norm = str(symbol or "").strip().upper()
        if not norm or norm == "*":
            return None
        if norm in self._candidate:
            return self.venue_max(norm, notional=notional)
        self.register_symbol(norm)
        lock = self._catalog_locks.setdefault(norm, asyncio.Lock())
        async with lock:
            if norm not in self._candidate:
                await self.refresh_catalog([norm])
            return self.venue_max(norm, notional=notional)

    def is_ready(self, account_id: str, symbol: str) -> bool:
        """True when the confirmation belongs to the current catalog generation."""
        it, cand = self._confirmed.get((account_id, symbol)), self._candidate.get(symbol)
        return it is not None and cand is not None and it.catalog_revision == cand.revision

    def pending_count(self) -> int:
        return len(self._pending)

    def invalidate(self, account_id: str, symbol: str) -> None:
        self._confirmed.pop((account_id, symbol), None)

    def request_prepare(self, account_id: str, symbol: str) -> None:
        norm = str(symbol or "").strip().upper()
        if not norm or norm == "*":
            return
        self.register_symbol(norm)
        self._pending.add((account_id, norm))

    def observe(self, account_id: str, symbol_leverages: Mapping[str, int]) -> None:
        """Fold authoritative positionRisk leverages into confirmed RAM state without upshifting."""
        for sym, raw in symbol_leverages.items():
            lev = 0
            with contextlib.suppress(TypeError, ValueError):
                lev = int(raw)
            if lev <= 0:
                continue
            cur, cand = self._confirmed.get((account_id, sym)), self._candidate.get(sym)
            cand_rev = cand.revision if cand else -1
            if cur and cur.leverage == lev and cur.catalog_revision == cand_rev:
                continue
            rev = cand_rev if cand is not None and lev <= self._ceiling(cand.leverage) else -1
            self._record_confirmed(account_id, sym, lev, rev)

    async def refresh_catalog(self, symbols: Iterable[str] | None = None) -> None:
        """Stale-while-revalidate refresh of the global candidate leverage catalog."""
        raw = self.tracked_symbols() if symbols is None else symbols
        wanted = [sym for s in raw if (sym := str(s or "").strip().upper()) and sym != "*"]
        try:
            client = self._client_for(self._catalog_account)
        except Exception as exc:
            log.warning("leverage catalog client unavailable: %s", _err_cat(exc))
            self._catalog_attempted_at = time.monotonic()
            return
        for sym in wanted:
            try:
                async with self._sem:
                    resp = await client.leverage_bracket(self._catalog_account, sym)
                brackets = _valid_brackets(resp)
                maximum = max(b.initial_leverage for b in brackets)
            except Exception as exc:
                seeded = self._seed_candidate_from_observed_accounts(sym)
                msg = f"seeded={seeded.leverage}" if seeded is not None else "no fallback"
                log.warning("leverage catalog failed %s (%s; %s)", sym, _err_cat(exc), msg)
                await self._pace()
                continue
            cur = self._candidate.get(sym)
            rev = cur.revision if cur and cur.leverage == maximum else self._next_revision()
            if cur is not None and cur.leverage != maximum:
                log.info("leverage candidate revised %s: %s -> %s", sym, cur.leverage, maximum)
            self._brackets[sym] = brackets
            self._candidate[sym] = CandidateLeverage(maximum, time.monotonic(), rev)
            await self._pace()
        self._catalog_attempted_at = time.monotonic()

    def _seed_candidate_from_observed_accounts(self, symbol: str) -> CandidateLeverage | None:
        if symbol in self._candidate or not (aids := tuple(dict.fromkeys(self._accounts()))):
            return None
        obs = [self._confirmed.get((aid, symbol)) for aid in aids]
        valid = [it for it in obs if it is not None and it.leverage > 0]
        if len(valid) != len(aids) or len(vals := {it.leverage for it in valid}) != 1:
            return None
        if (lev := vals.pop()) < 2 and self._operator_max_leverage != 1:
            return None
        rev = self._next_revision()
        cand = self._candidate[symbol] = CandidateLeverage(lev, time.monotonic(), rev)
        for aid, it in zip(aids, valid, strict=True):
            self._state_seq += 1
            self._confirmed[(aid, symbol)] = ConfirmedLeverage(
                it.leverage, it.confirmed_at, rev, self._state_seq
            )
        return cand

    async def prepare_symbol(self, account_id: str, symbol: str) -> int:
        """Singleflight provision and confirm one (account, symbol) leverage."""
        self._state_seq += 1
        ticket = self._state_seq
        async with self._locks.setdefault((account_id, symbol), asyncio.Lock()):
            cand, cur = self._candidate.get(symbol), self._confirmed.get((account_id, symbol))
            if cand and cur and cur.catalog_revision == cand.revision and cur.sequence > ticket:
                return cur.leverage
            async with contextlib.AsyncExitStack() as stack:
                if self._mutation_context is not None:
                    await stack.enter_async_context(self._mutation_context(account_id))
                return await self._prepare_locked(account_id, symbol)

    async def _prepare_locked(self, aid: str, sym: str) -> int:
        if (cand := self._candidate.get(sym)) is None:
            await self.refresh_catalog([sym])
            cand = self._candidate.get(sym)
        if cand is None:
            raise LeverageError(f"{sym}: candidate unavailable")
        client = self._client_for(aid)
        if (obs := await self._observed_leverage(client, aid, sym)) is None:
            self.invalidate(aid, sym)
            raise LeverageError(f"{sym}: configuration unreadable")
        ceiling = self._ceiling(cand.leverage)
        if obs <= ceiling:
            self.observe(aid, {sym: obs})
            return obs
        try:
            async with self._sem:
                await client.set_leverage(aid, sym, ceiling)
            await self._pace()
        except Exception as exc:
            cat = _err_cat(exc)
            self.invalidate(aid, sym)
            if is_unknown_outcome(exc) if isinstance(exc, AsterError) else True:
                if (obs := await self._observed_leverage(client, aid, sym)) is None:
                    log.warning("leverage unknown read failed %s/%s (%s)", aid, sym, cat)
                    raise LeverageError(f"{sym}: outcome-unknown read failed") from exc
                if obs == ceiling:
                    return self._record_confirmed(aid, sym, ceiling, cand.revision)
            return await self._prepare_at_account_maximum(client, aid, sym, cand.revision, cat)
        return self._record_confirmed(aid, sym, ceiling, cand.revision)

    async def _prepare_at_account_maximum(
        self, client: Any, aid: str, sym: str, revision: int, first_cat: str
    ) -> int:
        try:
            async with self._sem:
                resp = await client.leverage_bracket(aid, sym)
            fb = min(_max_initial_leverage(resp), self._ceiling(self._candidate[sym].leverage))
            async with self._sem:
                await client.set_leverage(aid, sym, fb)
            await self._pace()
        except Exception as exc:
            cat = _err_cat(exc)
            log.warning("leverage prepare failed %s/%s (%s, %s)", aid, sym, first_cat, cat)
            raise LeverageError(f"{sym}: {cat}") from exc
        log.info("leverage prepared at account max %s/%s=%s", aid, sym, fb)
        return self._record_confirmed(aid, sym, fb, revision)

    async def _observed_leverage(self, client: Any, aid: str, sym: str) -> int | None:
        try:
            async with self._sem:
                rows = await client.position_risk(aid, sym)
        except Exception as exc:
            log.warning("positionRisk failed %s/%s: %s", aid, sym, _err_cat(exc))
            return None
        vals: set[int] = set()
        for row in rows:
            try:
                val = int(row.leverage)
            except (TypeError, ValueError, AttributeError):
                return None
            if val > 0:
                vals.add(val)
        return vals.pop() if len(vals) == 1 else None

    async def prepare_account(self, account_id: str, symbols: Collection[str]) -> PrepareReport:
        """Prepare every requested symbol under the shared bounded semaphore."""
        confirmed, failed = {}, {}
        for sym in symbols:
            try:
                confirmed[sym] = await self.prepare_symbol(account_id, sym)
            except LeverageError as exc:
                failed[sym] = str(exc).partition(": ")[2] or "unknown"
            await self._pace()
        return PrepareReport(confirmed, failed)

    async def _maintain_once(self) -> None:
        at, jitter = self._catalog_attempted_at, 0.8 + 0.4 * random.random()
        tracked = self.tracked_symbols()
        if not tracked or at is None or time.monotonic() - at >= self._refresh_after_s * jitter:
            await self.refresh_catalog()
        pending, self._pending = list(self._pending), set()
        tracked = self.tracked_symbols()
        unready = [(a, s) for a in self._accounts() for s in tracked if not self.is_ready(a, s)]
        if not (work := list(dict.fromkeys([*pending, *unready]))):
            return
        outs = await asyncio.gather(
            *(self.prepare_symbol(a, s) for a, s in work), return_exceptions=True
        )
        for (aid, sym), out in zip(work, outs, strict=True):
            if isinstance(out, BaseException) and not isinstance(out, LeverageError):
                log.error("leverage maintenance crashed %s/%s: %s", aid, sym, _err_cat(out))

    async def run(self, stop_event: asyncio.Event) -> None:
        """Background maintenance loop for catalog refresh and pending symbol prep."""
        log.info("leverage maintenance started (%d symbols)", len(self._symbols))
        while not stop_event.is_set():
            try:
                await self._maintain_once()
            except Exception as exc:
                log.error("leverage maintenance failed: %s", _err_cat(exc))
            with contextlib.suppress(TimeoutError):
                delay = self._maintenance_interval_s * (0.9 + 0.2 * random.random())
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
        log.info("leverage maintenance stopped")

    async def _pace(self) -> None:
        if self._pacing_s > 0:
            await asyncio.sleep(self._pacing_s)
