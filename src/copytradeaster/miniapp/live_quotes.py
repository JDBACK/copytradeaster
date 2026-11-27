"""Presentation-only mark-price quote stream, REST fallback, and cadence coalescer."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)

MARKET_BACKOFF_MAX_S = 30.0
MARKET_BACKOFF_INITIAL_S = 1.0
LIVE_MARK_ACK_TIMEOUT_S = 10.0
MARK_FALLBACK_INTERVAL_S = 3.0
MARK_FALLBACK_FRESH_S = 12.0
# A streaming symbol delivers roughly one mark frame per second, so five
# silent seconds mean that symbol's quotes stopped flowing.
MARK_FRAME_FRESH_S = 5.0
# Mark frames are coalesced per symbol and published to the UI at most once
# per window. Without it a whitelist of N symbols re-invalidated every client
# resource N times a second, which is faster than a client's own weak DTO read
# (measured ~0.9s over the tunnel): the response was always fenced by the next
# quote, so the DTO starved and the client looped without ever converging.
MARK_RENDER_CADENCE_S = 1.0


@dataclass(frozen=True, slots=True)
class MarkQuoteTimings:
    ack_timeout_s: float = LIVE_MARK_ACK_TIMEOUT_S
    backoff_initial_s: float = MARKET_BACKOFF_INITIAL_S
    backoff_max_s: float = MARKET_BACKOFF_MAX_S
    fallback_interval_s: float = MARK_FALLBACK_INTERVAL_S
    fallback_fresh_s: float = MARK_FALLBACK_FRESH_S
    frame_fresh_s: float = MARK_FRAME_FRESH_S
    render_cadence_s: float = MARK_RENDER_CADENCE_S


def _fresh(stamp: float | None, now: float, window_s: float) -> bool:
    """Whether a per-symbol quote stamp is still inside its freshness window."""
    return stamp is not None and now - stamp <= window_s


def _normalize_symbols(symbols: Sequence[str]) -> list[str]:
    return list(
        dict.fromkeys(
            sym for symbol in symbols if (sym := str(symbol).strip().upper()) and sym != "*"
        )
    )


def _mark_prices(payload: str | bytes, whitelist: set[str]) -> dict[str, Decimal]:
    normalized_whitelist = {str(symbol).strip().upper() for symbol in whitelist}
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    try:
        raw = json.loads(payload)
    except (TypeError, ValueError, UnicodeDecodeError):
        return {}
    if isinstance(raw, dict) and "data" in raw:
        raw = raw["data"]
    items = raw if isinstance(raw, list) else [raw]
    prices: dict[str, Decimal] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("s") or "").strip().upper()
        if symbol not in normalized_whitelist:
            continue
        try:
            price = Decimal(str(item.get("p") or ""))
        except (InvalidOperation, ValueError):
            continue
        if price.is_finite() and price > 0:
            prices[symbol] = price
    return prices


class MarkPriceCoordinator:
    """Manage shared mark-price stream, proactive REST fallback, and trailing flush."""

    def __init__(
        self,
        *,
        timings: Callable[[], MarkQuoteTimings] = MarkQuoteTimings,
    ) -> None:
        self._timings = timings
        # Quotes are tracked per symbol, never as one global flag: a symbol
        # that keeps streaming must not mark another symbol's dead feed as
        # healthy, nor keep the REST fallback idle for it.
        self.market_frames: dict[str, float] = {}
        self.fallback_quotes_at: dict[str, float] = {}
        self.pending_marks: dict[str, Decimal] = {}
        self.marks_flushed_at: float = 0.0
        self.quotes_live: bool = False
        self._flush_timer: asyncio.TimerHandle | None = None

    def cancel_flush_timer(self) -> None:
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def record_market_frames(
        self, prices: Mapping[str, Decimal], *, at: float | None = None
    ) -> None:
        """Stamp streamed quotes per symbol: a frame proves only its own symbol."""
        stamp = time.monotonic() if at is None else at
        for symbol in prices:
            self.market_frames[str(symbol).strip().upper()] = stamp

    def record_fallback_quotes(
        self, prices: Mapping[str, Decimal], *, at: float | None = None
    ) -> None:
        stamp = time.monotonic() if at is None else at
        for symbol in prices:
            self.fallback_quotes_at[str(symbol).strip().upper()] = stamp

    def queue_mark_prices(
        self,
        prices: Mapping[str, Decimal],
        *,
        apply_fn: Callable[[dict[str, Decimal]], Any],
        at: float | None = None,
    ) -> None:
        """Coalesce quotes per symbol and publish at most once per cadence.

        When a quote arrives inside the cadence window, a single trailing
        timer guarantees it flushes once the cadence elapses even if no
        subsequent frame arrives.
        """
        if not prices:
            return
        cadence = self._timings().render_cadence_s
        stamp = time.monotonic() if at is None else at
        self.pending_marks = {
            **self.pending_marks,
            **{str(symbol).strip().upper(): price for symbol, price in prices.items()},
        }
        elapsed = stamp - self.marks_flushed_at
        if elapsed >= cadence:
            self.flush_mark_prices(apply_fn=apply_fn, at=stamp)
            return
        if self._flush_timer is None or self._flush_timer.cancelled():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            delay = max(0.0, cadence - elapsed)
            self._flush_timer = loop.call_later(
                delay,
                self._flush_from_timer,
                apply_fn,
            )

    def _flush_from_timer(self, apply_fn: Callable[[dict[str, Decimal]], Any]) -> None:
        self._flush_timer = None
        self.flush_mark_prices(apply_fn=apply_fn)

    def flush_mark_prices(
        self,
        *,
        apply_fn: Callable[[dict[str, Decimal]], Any],
        at: float | None = None,
    ) -> None:
        """Publish the coalesced quotes and re-invalidate the UI once."""
        self.cancel_flush_timer()
        if not self.pending_marks:
            return
        prices = self.pending_marks
        self.pending_marks = {}
        self.marks_flushed_at = time.monotonic() if at is None else at
        apply_fn(prices)

    def needs_fallback_symbols(
        self, whitelist: Sequence[str], *, at: float | None = None
    ) -> list[str]:
        """Symbols without a fresh WS mark frame (5s window) needing REST fallback.

        Intentionally checks ONLY stream freshness so fallback polls proactively
        at the 3s cadence while the WS feed is silent instead of waiting until
        the 12s health deadline expires.
        """
        stamp = time.monotonic() if at is None else at
        frame_window = self._timings().frame_fresh_s
        return [
            symbol
            for symbol in _normalize_symbols(whitelist)
            if not _fresh(self.market_frames.get(symbol), stamp, frame_window)
        ]

    def unhealthy_quote_symbols(
        self, whitelist: Sequence[str], *, at: float | None = None
    ) -> list[str]:
        """Symbols with no fresh quote from either WS stream (5s) or REST fallback (12s)."""
        stamp = time.monotonic() if at is None else at
        timings = self._timings()
        unhealthy: list[str] = []
        for symbol in _normalize_symbols(whitelist):
            streamed = _fresh(self.market_frames.get(symbol), stamp, timings.frame_fresh_s)
            fetched = _fresh(self.fallback_quotes_at.get(symbol), stamp, timings.fallback_fresh_s)
            if not streamed and not fetched:
                unhealthy.append(symbol)
        return unhealthy

    def refresh_health(self, whitelist: Sequence[str], *, on_change: Callable[[], None]) -> bool:
        """Update quote health from ``unhealthy_quote_symbols``; notify on transition."""
        live = not self.unhealthy_quote_symbols(whitelist)
        if live == self.quotes_live:
            return False
        self.quotes_live = live
        on_change()
        return True

    async def run_market_stream(
        self,
        *,
        ws_user_base: str,
        whitelist_fn: Callable[[], Sequence[str]],
        stop: asyncio.Event,
        ws_factory: Callable[[str], Any],
        apply_fn: Callable[[dict[str, Decimal]], Any],
        on_health_change: Callable[[], None],
    ) -> None:
        timings = self._timings()
        backoff = timings.backoff_initial_s
        url = ws_user_base.rstrip("/")
        while not stop.is_set():
            whitelist = _normalize_symbols(whitelist_fn())
            if not whitelist:
                self.refresh_health(whitelist, on_change=on_health_change)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._timings().fallback_interval_s)
                    break
                except TimeoutError:
                    continue
            params = [f"{symbol.lower()}@markPrice@1s" for symbol in whitelist]
            subscribed = set(whitelist)
            subscribe_id = 1
            try:
                async with ws_factory(url) as ws:
                    await ws.send(
                        json.dumps({"method": "SUBSCRIBE", "params": params, "id": subscribe_id})
                    )
                    timings = self._timings()
                    deadline = time.monotonic() + timings.ack_timeout_s
                    while not stop.is_set():
                        current_list = _normalize_symbols(whitelist_fn())
                        added = [sym for sym in current_list if sym not in subscribed]
                        if added:
                            subscribe_id += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "method": "SUBSCRIBE",
                                        "params": [f"{s.lower()}@markPrice@1s" for s in added],
                                        "id": subscribe_id,
                                    }
                                )
                            )
                            subscribed.update(added)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("mark-price stream produced no frame")
                        receive = asyncio.create_task(ws.recv())
                        stopping = asyncio.create_task(stop.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {receive, stopping},
                                timeout=remaining,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for task in (receive, stopping):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(receive, stopping, return_exceptions=True)
                        if stopping in done:
                            return
                        if receive not in done:
                            raise TimeoutError("mark-price stream produced no frame")
                        current_whitelist = set(_normalize_symbols(whitelist_fn()))
                        new_after_recv = sorted(current_whitelist - subscribed)
                        if new_after_recv:
                            subscribe_id += 1
                            await ws.send(
                                json.dumps(
                                    {
                                        "method": "SUBSCRIBE",
                                        "params": [
                                            f"{s.lower()}@markPrice@1s" for s in new_after_recv
                                        ],
                                        "id": subscribe_id,
                                    }
                                )
                            )
                            subscribed.update(new_after_recv)
                        prices = _mark_prices(receive.result(), current_whitelist)
                        timings = self._timings()
                        if prices:
                            self.record_market_frames(prices)
                            self.refresh_health(
                                tuple(current_whitelist), on_change=on_health_change
                            )
                            self.queue_mark_prices(prices, apply_fn=apply_fn)
                            backoff = timings.backoff_initial_s
                        deadline = time.monotonic() + timings.ack_timeout_s
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self.quotes_live:
                    log.debug("mark-price stream failed class=%s", type(exc).__name__)
                else:
                    log.warning("mark-price stream failed class=%s", type(exc).__name__)
            finally:
                self.market_frames.clear()
                self.flush_mark_prices(apply_fn=apply_fn)
                self.refresh_health(whitelist_fn(), on_change=on_health_change)
            if stop.is_set():
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
                break
            except TimeoutError:
                pass
            timings = self._timings()
            backoff = min(backoff * 2, timings.backoff_max_s)

    async def run_mark_fallback(
        self,
        *,
        whitelist_fn: Callable[[], Sequence[str]],
        stop: asyncio.Event,
        fetch_fn: Callable[[Sequence[str]], Any],
        apply_fn: Callable[[dict[str, Decimal]], Any],
        on_health_change: Callable[[], None],
    ) -> None:
        """Proactively poll REST marks for symbols lacking a fresh WS frame."""
        while not stop.is_set():
            whitelist = whitelist_fn()
            needed = self.needs_fallback_symbols(whitelist)
            if needed:
                try:
                    prices = await fetch_fn(needed)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self.quotes_live:
                        log.debug("mark-price fallback failed class=%s", type(exc).__name__)
                    else:
                        log.warning("mark-price fallback failed class=%s", type(exc).__name__)
                else:
                    if prices:
                        self.record_fallback_quotes(prices)
                        self.queue_mark_prices(prices, apply_fn=apply_fn)
                self.refresh_health(whitelist, on_change=on_health_change)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._timings().fallback_interval_s)
                return
            except TimeoutError:
                pass


__all__ = [
    "LIVE_MARK_ACK_TIMEOUT_S",
    "MARK_FALLBACK_FRESH_S",
    "MARK_FALLBACK_INTERVAL_S",
    "MARK_FRAME_FRESH_S",
    "MARK_RENDER_CADENCE_S",
    "MARKET_BACKOFF_INITIAL_S",
    "MARKET_BACKOFF_MAX_S",
    "MarkPriceCoordinator",
    "MarkQuoteTimings",
    "_fresh",
    "_mark_prices",
]
