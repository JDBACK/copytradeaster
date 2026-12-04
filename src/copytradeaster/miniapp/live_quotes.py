"""Presentation-only mark-price quote stream, REST fallback, and cadence coalescer."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.logging_utils import get_logger

log = get_logger(__name__)
MARKET_BACKOFF_INITIAL_S, MARKET_BACKOFF_MAX_S = 1.0, 30.0
LIVE_MARK_ACK_TIMEOUT_S, MARK_FALLBACK_INTERVAL_S = 10.0, 3.0
MARK_FALLBACK_FRESH_S, MARK_FRAME_FRESH_S = 12.0, 5.0
# Coalesce per-symbol mark invalidations so client DTO reads converge over slow tunnels.
MARK_RENDER_CADENCE_S = 1.0


def _ts(at: float | None) -> float:
    return time.monotonic() if at is None else at


def _fresh(stamp: float | None, now: float, window_s: float) -> bool:
    return stamp is not None and now - stamp <= window_s


def _norm_syms(symbols: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(s for raw in symbols if (s := str(raw).strip().upper()) and s != "*"))


async def cancel_tasks(tasks: Sequence[asyncio.Task[Any]]) -> None:
    for t in tasks:
        if not t.done():
            t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _sleep_or_stop(stop: asyncio.Event, timeout: float) -> bool:
    try:
        await asyncio.wait_for(stop.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False


def _mark_prices(payload: str | bytes, whitelist: set[str]) -> dict[str, Decimal]:
    allowed = {str(s).strip().upper() for s in whitelist}
    try:
        raw = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
    except (TypeError, ValueError, UnicodeDecodeError):
        return {}
    raw = raw["data"] if isinstance(raw, dict) and "data" in raw else raw
    prices: dict[str, Decimal] = {}
    for item in raw if isinstance(raw, list) else [raw]:
        if isinstance(item, dict) and (sym := str(item.get("s") or "").strip().upper()) in allowed:
            with contextlib.suppress(InvalidOperation, ValueError):
                if (price := Decimal(str(item.get("p") or ""))).is_finite() and price > 0:
                    prices[sym] = price
    return prices


class MarkQuoteMixin:
    """Shared mark-price WS stream, REST fallback, and trailing cadence flush."""

    app: Any
    _stop: asyncio.Event
    _market_ws_factory: Callable[[str], Any]
    _quotes_live: bool = False
    _marks_flushed_at: float = 0.0
    _flush_timer: asyncio.TimerHandle | None = None

    def _init_quote_state(self) -> None:
        self._market_frames: dict[str, float] = {}
        self._fallback_quotes_at: dict[str, float] = {}
        self._pending_marks: dict[str, Decimal] = {}
        self._marks_flushed_at, self._quotes_live, self._flush_timer = 0.0, False, None

    def _timing(self, name: str) -> float:
        mod = sys.modules.get(type(self).__module__)
        return float(getattr(mod, name, globals()[name]))

    def _publish_all_health(self) -> None:
        raise NotImplementedError

    def _ensure_quotes(self) -> MarkQuoteMixin:
        return self

    def cancel_flush_timer(self) -> None:
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def _stamp_quotes(self, attr: str, prices: Mapping[str, Decimal], at: float | None) -> None:
        stamp = _ts(at)
        self.__dict__.setdefault(attr, {}).update({str(s).strip().upper(): stamp for s in prices})

    def _record_fallback_quotes(
        self, prices: Mapping[str, Decimal], *, at: float | None = None
    ) -> None:
        self._stamp_quotes("_fallback_quotes_at", prices, at)

    def _queue_mark_prices(self, prices: Mapping[str, Decimal], *, at: float | None = None) -> None:
        if not prices:
            return
        cadence, stamp = self._timing("MARK_RENDER_CADENCE_S"), _ts(at)
        pending = self.__dict__.setdefault("_pending_marks", {})
        pending.update({str(s).strip().upper(): p for s, p in prices.items()})
        if (elapsed := stamp - self._marks_flushed_at) >= cadence:
            self._flush_mark_prices(at=stamp)
        elif self._flush_timer is None or self._flush_timer.cancelled():
            with contextlib.suppress(RuntimeError):
                delay = max(0.0, cadence - elapsed)
                self._flush_timer = asyncio.get_running_loop().call_later(
                    delay, self._flush_mark_prices
                )

    def _flush_mark_prices(self, *, at: float | None = None) -> None:
        self.cancel_flush_timer()
        if not (pending := self.__dict__.get("_pending_marks")):
            return
        self._pending_marks, self._marks_flushed_at = {}, _ts(at)
        self.app.follower_snapshots.apply_mark_prices(pending)

    def _quote_symbols(self) -> list[str]:
        """Configured symbols plus any active master/follower dynamic position symbols."""
        raw: list[str] = list(getattr(getattr(self.app, "cfg", None), "symbol_whitelist", ()) or ())
        m_state = getattr(getattr(self.app, "projector", None), "state", None)
        for key, pos in (getattr(m_state, "positions", None) or {}).items():
            if getattr(pos, "qty", 0) != 0 and (sym := getattr(key, "symbol", None)):
                raw.append(str(sym))
        snaps = getattr(self.app, "follower_snapshots", None)
        if callable(active_fn := getattr(snaps, "active_symbols", None)):
            raw.extend(sorted(active_fn()))
        return _norm_syms(raw)

    def _needs_fallback_symbols(self, *, at: float | None = None) -> list[str]:
        now, win = _ts(at), self._timing("MARK_FRAME_FRESH_S")
        frames = self.__dict__.setdefault("_market_frames", {})
        return [s for s in self._quote_symbols() if not _fresh(frames.get(s), now, win)]

    def _unhealthy_quote_symbols(self, *, at: float | None = None) -> list[str]:
        now, win = _ts(at), self._timing("MARK_FALLBACK_FRESH_S")
        fallback = self.__dict__.setdefault("_fallback_quotes_at", {})
        return [
            s for s in self._needs_fallback_symbols(at=now) if not _fresh(fallback.get(s), now, win)
        ]

    _silent_symbols = _unhealthy_quote_symbols

    def _refresh_quote_health(self) -> None:
        if (live := not self._unhealthy_quote_symbols()) != self._quotes_live:
            self._quotes_live = live
            self._publish_all_health()

    def _log_quote_err(self, label: str, exc: Exception) -> None:
        (log.debug if self._quotes_live else log.warning)(
            "%s failed class=%s", label, type(exc).__name__
        )

    async def _run_market_stream(self) -> None:
        backoff, url = (
            self._timing("MARKET_BACKOFF_INITIAL_S"),
            self.app.cfg.ws_user_base.rstrip("/"),
        )
        while not self._stop.is_set():
            wl_list = self._quote_symbols()
            if not wl_list:
                self._refresh_quote_health()
                if await _sleep_or_stop(self._stop, self._timing("MARK_FALLBACK_INTERVAL_S")):
                    break
                continue
            subscribed, sub_id = set(wl_list), 1

            async def _sub(ws: Any, syms: list[str], sub_set: set[str] = subscribed) -> None:
                nonlocal sub_id
                params = [f"{s.lower()}@markPrice@1s" for s in syms]
                await ws.send(json.dumps({"method": "SUBSCRIBE", "params": params, "id": sub_id}))
                sub_id += 1
                sub_set.update(syms)

            try:
                async with self._market_ws_factory(url) as ws:
                    await _sub(ws, wl_list)
                    deadline = time.monotonic() + self._timing("LIVE_MARK_ACK_TIMEOUT_S")
                    while not self._stop.is_set():
                        if added := [s for s in self._quote_symbols() if s not in subscribed]:
                            await _sub(ws, added)
                        rem = deadline - time.monotonic()
                        rt, st = (
                            asyncio.create_task(ws.recv()),
                            asyncio.create_task(self._stop.wait()),
                        )
                        try:
                            done, _ = (
                                await asyncio.wait(
                                    {rt, st}, timeout=rem, return_when=asyncio.FIRST_COMPLETED
                                )
                                if rem > 0
                                else (set(), set())
                            )
                        finally:
                            await cancel_tasks((rt, st))
                        if st in done:
                            return
                        if rt not in done:
                            raise TimeoutError("mark-price stream produced no frame")
                        wl = set(self._quote_symbols())
                        if added_post := sorted(wl - subscribed):
                            await _sub(ws, added_post)
                        if prices := _mark_prices(rt.result(), wl):
                            self._stamp_quotes("_market_frames", prices, None)
                            self._refresh_quote_health()
                            self._queue_mark_prices(prices)
                            backoff = self._timing("MARKET_BACKOFF_INITIAL_S")
                        deadline = time.monotonic() + self._timing("LIVE_MARK_ACK_TIMEOUT_S")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log_quote_err("mark-price stream", exc)
            finally:
                self.__dict__.setdefault("_market_frames", {}).clear()
                self._flush_mark_prices()
                self._refresh_quote_health()
            if self._stop.is_set() or await _sleep_or_stop(self._stop, backoff):
                break
            backoff = min(backoff * 2, self._timing("MARKET_BACKOFF_MAX_S"))

    async def _run_mark_fallback(self) -> None:
        while not self._stop.is_set():
            if needed := self._needs_fallback_symbols():
                fetch = getattr(getattr(self.app, "master_client", None), "mark_prices", None)
                try:
                    if fetch is not None and (prices := await fetch(list(needed))):
                        self._record_fallback_quotes(prices)
                        self._queue_mark_prices(prices)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log_quote_err("mark-price fallback", exc)
                self._refresh_quote_health()
            if await _sleep_or_stop(self._stop, self._timing("MARK_FALLBACK_INTERVAL_S")):
                return
