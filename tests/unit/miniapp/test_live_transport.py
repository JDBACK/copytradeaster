from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import copytradeaster.miniapp.live as live_module
from copytradeaster.aster.user_stream import StreamEvent
from copytradeaster.domain.models import AccountState, PositionKey, PositionState, PosSide
from copytradeaster.miniapp.live import (
    LiveGrant,
    LiveTicketStore,
    MiniAppLiveHub,
    MiniAppLiveRuntime,
    _mark_prices,
)
from copytradeaster.trading.snapshots import FollowerSnapshotStore
from tests.unit.miniapp.conftest import make_live_runtime


def streaming_frames(*symbols: str) -> dict[str, float]:
    return {s: time.monotonic() for s in symbols}


def _drain(q: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


def _pos(
    key: PositionKey, qty: str, entry: str, mark: str, liq: str, upnl: str = "0", *, lev: int = 20
) -> PositionState:
    return PositionState(
        key,
        Decimal(qty),
        Decimal(entry),
        lev,
        Decimal(mark),
        Decimal(liq),
        unrealized_profit=Decimal(upnl),
    )


class _ScriptedWS:
    def __init__(
        self,
        frames: list[str] | None = None,
        *,
        opens: list[float] | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self.frames, self.opens, self.started = list(frames or ()), opens, started
        self.closes, self.recv_count, self.sent, self.recv_task = 0, 0, [], None

    async def __aenter__(self) -> _ScriptedWS:
        if self.opens is not None:
            self.opens.append(time.monotonic())
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        self.closes += 1
        return False

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def recv(self) -> str:
        self.recv_task = asyncio.current_task()
        if self.started is not None:
            self.started.set()
        if self.frames:
            self.recv_count += 1
            return self.frames.pop(0)
        await asyncio.sleep(3600)
        return ""


async def _run_briefly(
    coro: Coroutine[Any, Any, Any], wait: float = 0.2, *, expect_cancel: bool = False
) -> None:
    task = asyncio.create_task(coro)
    await asyncio.sleep(wait)
    task.cancel()
    if expect_cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _run_fallback(
    live: MiniAppLiveRuntime,
    mp: pytest.MonkeyPatch,
    wait: float = 0.2,
    *,
    expect_cancel: bool = False,
) -> None:
    mp.setattr(live_module, "MARK_FALLBACK_INTERVAL_S", 0.05)
    await _run_briefly(live._run_mark_fallback(), wait=wait, expect_cancel=expect_cancel)


async def test_live_ticket_is_single_use_and_expires() -> None:
    now = [100.0]
    store, grant = LiveTicketStore(ttl_s=5.0, clock=lambda: now[0]), LiveGrant(7, "follower-7")
    first = await store.issue(grant)
    assert await store.consume(first) == grant and await store.consume(first) is None
    expired = await store.issue(grant)
    now[0] = 106.0
    assert await store.consume(expired) is None


async def test_live_ticket_uses_miniapp_access_not_notification_block_state() -> None:
    class Users:
        access_enabled = 1

        async def get(self, user_id: int) -> dict[str, Any]:
            assert user_id == 7
            return {
                "telegram_user_id": 7,
                "account_id": "follower-7",
                "access_enabled": self.access_enabled,
                "blocked_at": "2026-09-10T00:00:00+00:00",
            }

    follower, users = object(), Users()
    live = object.__new__(MiniAppLiveRuntime)
    live._users, live.tickets = users, LiveTicketStore()
    live.app = SimpleNamespace(
        follower_registry=SimpleNamespace(get=lambda aid: follower if aid == "follower-7" else None)
    )
    issued = await live.issue_ticket(7)
    assert issued is not None and await live.consume_ticket(issued["ticket"]) == LiveGrant(
        7, "follower-7"
    )
    users.access_enabled = 0
    assert await live.issue_ticket(7) is None


def test_live_hub_is_account_scoped_and_latest_wins_when_client_is_slow() -> None:
    hub = MiniAppLiveHub(queue_max=1)
    account_a, initial_a = hub.subscribe("a")
    account_b, _ = hub.subscribe("b")
    assert initial_a["revision"] == 0
    hub.publish_health("a", "reconnecting")
    hub.publish_health("a", "live")
    assert account_a.qsize() == 1 and account_b.empty()
    latest = account_a.get_nowait()
    assert latest["health"] == "live" and latest["revision"] == 2


def test_live_hub_stamps_events_with_the_process_epoch() -> None:
    hub = MiniAppLiveHub()
    queue, initial = hub.subscribe("a")
    assert initial["epoch"]
    hub.publish_health("a", "live")
    published = queue.get_nowait()
    assert published["epoch"] == initial["epoch"] and published["revision"] == 1
    _, restarted = MiniAppLiveHub().subscribe("a")
    assert restarted["epoch"] != initial["epoch"] and restarted["revision"] == 0


def test_mark_price_parser_is_decimal_whitelisted_and_secret_free() -> None:
    payload = '[{"s":"BTCUSDT","p":"65432.10"},{"s":"ETHUSDT","p":"0"},{"s":"OTHER","p":"9"}]'
    assert _mark_prices(payload, {"BTCUSDT", "ETHUSDT"}) == {"BTCUSDT": Decimal("65432.10")}


def test_snapshot_store_mark_update_preserves_rest_capture_age_and_advances_revision() -> None:
    captured = datetime(2026, 9, 10, 3, 0, tzinfo=UTC)
    published = captured + timedelta(seconds=1)
    store, key = FollowerSnapshotStore(clock=lambda: captured), PositionKey("BTCUSDT", PosSide.LONG)
    state = AccountState(
        "follower-1",
        Decimal("1000"),
        {key: _pos(key, "0.01", "60000", "61000", "50000", "10", lev=5)},
        equity_usdt=Decimal("1010"),
    )
    first = store.publish(state, captured_at=captured)
    (quote,) = store.apply_mark_prices({"BTCUSDT": Decimal("62000")}, published_at=published)
    assert (quote.revision, quote.captured_at, quote.published_at, quote.source) == (
        first.revision + 1,
        captured,
        published,
        "mark-price",
    )
    assert quote.state.positions[key].unrealized_profit == Decimal("20")
    assert quote.state.equity_usdt == Decimal("1020")


def test_snapshot_store_skips_zero_qty_hedge_legs_on_mark_updates() -> None:
    captured = datetime(2026, 9, 10, 3, 0, tzinfo=UTC)
    store = FollowerSnapshotStore(clock=lambda: captured)
    lk, sk = PositionKey("SOLUSDT", PosSide.LONG), PositionKey("SOLUSDT", PosSide.SHORT)
    flat_short = _pos(sk, "0", "0", "71.0", "0")
    first = store.publish(
        AccountState(
            "copyc2",
            Decimal("640"),
            {lk: _pos(lk, "0", "0", "71.0", "0"), sk: flat_short},
            equity_usdt=Decimal("640"),
        ),
        captured_at=captured,
    )
    emitted: list[int] = []
    store.subscribe(lambda rec: emitted.append(rec.revision))
    assert store.apply_mark_prices({"SOLUSDT": Decimal("72.5")}) == () and emitted == []
    cur = store.get("copyc2")
    assert cur is not None and cur.revision == first.revision

    second = store.publish(
        AccountState(
            "copyc2",
            Decimal("630"),
            {lk: _pos(lk, "2", "72.0", "72.0", "50.0"), sk: flat_short},
            equity_usdt=Decimal("630"),
        ),
        captured_at=captured,
    )
    (quote,) = store.apply_mark_prices({"SOLUSDT": Decimal("73.0")})
    assert quote.revision == second.revision + 1 and quote.state.equity_usdt == Decimal("632.0")
    assert (quote.state.positions[lk].mark_price, quote.state.positions[lk].unrealized_profit) == (
        Decimal("73.0"),
        Decimal("2.0"),
    )
    assert (quote.state.positions[sk].mark_price, quote.state.positions[sk].unrealized_profit) == (
        Decimal("71.0"),
        Decimal("0"),
    )


async def test_follower_live_burst_coalesces_to_one_post_boundary_rest_refresh() -> None:
    calls = 0

    class Coordinator:
        async def snapshot_follower(self, _rt: Any) -> None:
            nonlocal calls
            calls += 1

    class BurstStream:
        def __init__(self, **kw: Any) -> None:
            self.on_event, self.on_connected = kw["on_event"], kw["on_connected"]

        async def run(self, stop: asyncio.Event) -> None:
            await self.on_connected()
            for _ in range(20):
                await self.on_event(StreamEvent(raw={"e": "ACCOUNT_UPDATE"}, received_at=0.0))
            await asyncio.sleep(0.3)
            stop.set()

    rt = SimpleNamespace(account_id="follower-1", client=object())
    live = make_live_runtime(
        market_frames=streaming_frames("BTCUSDT"),
        coordinator=Coordinator(),
        registry=SimpleNamespace(get=lambda aid: rt if aid == "follower-1" else None),
    )
    live._user_stream_factory = BurstStream
    await live._run_follower(rt, asyncio.Event())
    assert calls == 2


async def test_slow_boundary_after_a_dead_socket_never_reads_live() -> None:
    release, started = asyncio.Event(), asyncio.Event()

    class Coordinator:
        async def snapshot_follower(self, _rt: Any) -> None:
            started.set()
            await release.wait()

    class DyingStream:
        def __init__(self, **kw: Any) -> None:
            self.on_connected, self.on_disconnected = kw["on_connected"], kw["on_disconnected"]

        async def run(self, _stop: asyncio.Event) -> None:
            boundary = asyncio.create_task(self.on_connected())
            await asyncio.sleep(0)
            await self.on_disconnected()
            await boundary

    hub = MiniAppLiveHub()
    queue, _ = hub.subscribe("follower-1")
    rt = SimpleNamespace(account_id="follower-1", client=object())
    live = make_live_runtime(
        hub=hub,
        quotes_live=True,
        coordinator=Coordinator(),
        registry=SimpleNamespace(get=lambda aid: rt if aid == "follower-1" else None),
    )
    live._user_stream_factory = DyingStream
    task = asyncio.create_task(live._run_follower(rt, asyncio.Event()))
    await asyncio.wait_for(started.wait(), timeout=1)
    release.set()
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert live._private_health.get("follower-1") is False
    assert [e for e in _drain(queue) if e.get("health") == "live"] == []


async def test_market_stream_parent_cancellation_cleans_recv_child() -> None:
    started = asyncio.Event()
    ws = _ScriptedWS(started=started)
    live = make_live_runtime(ws_factory=lambda _url: ws)
    task = asyncio.create_task(live._run_market_stream())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.recv_task is not None and ws.recv_task.cancelled()
    assert (
        ws.sent and '"method": "SUBSCRIBE"' in ws.sent[0] and "btcusdt@markPrice@1s" in ws.sent[0]
    )


async def test_silent_mark_stream_is_not_claimed_live(monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _ScriptedWS()
    live = make_live_runtime(private_health={"a": True}, ws_factory=lambda _url: ws)
    monkeypatch.setattr(live_module, "LIVE_MARK_ACK_TIMEOUT_S", 0.05)
    await _run_briefly(live._run_market_stream(), wait=0.3, expect_cancel=True)
    assert live._market_frames == {} and live._quotes_live is False
    assert ws.closes >= 1 and live.hub._health.get("a") != "live"


async def test_subscription_ack_alone_never_claims_live_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, applied = _ScriptedWS([json.dumps({"id": 1, "result": None})]), []
    live = make_live_runtime(
        private_health={"a": True}, apply_mark_prices=applied.append, ws_factory=lambda _u: ws
    )
    queue, _ = live.hub.subscribe("a")
    monkeypatch.setattr(live_module, "LIVE_MARK_ACK_TIMEOUT_S", 0.05)
    await _run_briefly(live._run_market_stream(), wait=0.3, expect_cancel=True)
    assert (
        ws.recv_count == 1
        and applied == []
        and live._market_frames == {}
        and live._quotes_live is False
    )
    assert [e for e in _drain(queue) if e.get("health") == "live"] == []


async def test_rest_mark_fallback_keeps_quotes_live_without_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied, requested = [], []

    async def mark_prices(symbols: list[str]) -> dict[str, Decimal]:
        requested.append(list(symbols))
        return {"BTCUSDT": Decimal("70000.5")}

    live = make_live_runtime(
        private_health={"a": True}, apply_mark_prices=applied.append, mark_prices=mark_prices
    )
    await _run_fallback(live, monkeypatch, wait=0.25, expect_cancel=True)
    assert (
        requested
        and requested[0] == ["BTCUSDT"]
        and applied
        and applied[0] == {"BTCUSDT": Decimal("70000.5")}
    )
    assert live._quotes_live is True and live.hub._health.get("a") == "live"


async def test_mark_fallback_stands_down_while_stream_frames_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def mark_prices(symbols: list[str]) -> dict[str, Decimal]:
        calls.append(list(symbols))
        return {"BTCUSDT": Decimal("70001")}

    live = make_live_runtime(
        market_frames=streaming_frames("BTCUSDT"), quotes_live=True, mark_prices=mark_prices
    )
    await _run_fallback(live, monkeypatch, expect_cancel=True)
    assert calls == []


def test_mark_frames_coalesce_per_symbol_and_hold_the_render_cadence() -> None:
    applied: list[dict[str, Decimal]] = []
    live = make_live_runtime(apply_mark_prices=applied.append)
    live._queue_mark_prices({"BTCUSDT": Decimal("70000")}, at=100.0)
    assert applied == [{"BTCUSDT": Decimal("70000")}]
    live._queue_mark_prices({"ETHUSDT": Decimal("3000")}, at=100.4)
    live._queue_mark_prices({"BTCUSDT": Decimal("70001")}, at=100.9)
    assert len(applied) == 1
    live._queue_mark_prices({"ETHUSDT": Decimal("3001")}, at=101.0)
    assert len(applied) == 2 and applied[-1] == {
        "BTCUSDT": Decimal("70001"),
        "ETHUSDT": Decimal("3001"),
    }


async def test_partial_mark_feed_falls_back_only_for_the_silent_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested, applied = [], []

    async def mark_prices(symbols: list[str]) -> dict[str, Decimal]:
        requested.append(list(symbols))
        return {"ETHUSDT": Decimal("3000")}

    live = make_live_runtime(
        whitelist=["BTCUSDT", "ETHUSDT"],
        market_frames=streaming_frames("BTCUSDT"),
        private_health={"a": True},
        apply_mark_prices=applied.append,
        mark_prices=mark_prices,
    )
    await _run_fallback(live, monkeypatch)
    assert requested and all(row == ["ETHUSDT"] for row in requested)
    assert applied and applied[0] == {"ETHUSDT": Decimal("3000")}
    assert (
        live._quotes_live is True
        and live.hub._health.get("a") == "live"
        and live._silent_symbols() == []
    )


async def test_streaming_symbol_never_masks_a_dead_one(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[list[str]] = []

    async def mark_prices(symbols: list[str]) -> dict[str, Decimal]:
        requested.append(list(symbols))
        return {"BTCUSDT": Decimal("70000")}

    frames = streaming_frames("BTCUSDT", "ETHUSDT")
    frames["ETHUSDT"] = time.monotonic() - live_module.MARK_FRAME_FRESH_S - 1.0
    live = make_live_runtime(
        whitelist=["BTCUSDT", "ETHUSDT"],
        market_frames=frames,
        private_health={"a": True},
        quotes_live=True,
        mark_prices=mark_prices,
    )
    live.hub.publish_health("a", "live")
    await _run_fallback(live, monkeypatch)
    assert requested and all(row == ["ETHUSDT"] for row in requested)
    assert live._silent_symbols() == ["ETHUSDT"] and live._quotes_live is False
    assert live.hub._health.get("a") == "reconnecting"


async def test_mark_frame_from_the_stream_claims_live_quotes() -> None:
    ws = _ScriptedWS(
        [
            json.dumps({"id": 1, "result": None}),
            json.dumps({"e": "markPriceUpdate", "s": "BTCUSDT", "p": "70000.5"}),
        ]
    )
    applied: list[dict[str, Decimal]] = []
    live = make_live_runtime(
        private_health={"a": True}, apply_mark_prices=applied.append, ws_factory=lambda _u: ws
    )
    queue, _ = live.hub.subscribe("a")
    await _run_briefly(live._run_market_stream(), wait=0.2, expect_cancel=True)
    assert applied == [{"BTCUSDT": Decimal("70000.5")}]
    assert [e for e in _drain(queue) if e.get("health") == "live"]


async def test_silent_stream_backs_off_instead_of_reconnecting_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens: list[float] = []
    live = make_live_runtime(ws_factory=lambda _u: _ScriptedWS(opens=opens))
    monkeypatch.setattr(live_module, "LIVE_MARK_ACK_TIMEOUT_S", 0.01)
    monkeypatch.setattr(live_module, "MARKET_BACKOFF_INITIAL_S", 0.02)
    monkeypatch.setattr(live_module, "MARKET_BACKOFF_MAX_S", 0.16)
    await _run_briefly(live._run_market_stream(), wait=0.6, expect_cancel=True)
    assert len(opens) >= 3
    gaps = [later - earlier for earlier, later in zip(opens, opens[1:], strict=False)]
    assert gaps[-1] > gaps[0] * 2
