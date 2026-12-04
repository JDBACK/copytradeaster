import asyncio
import time

import pytest

from copytradeaster.aster.user_stream import StreamEvent, UserStream

_EXPIRED = '{"e":"listenKeyExpired","E":5}'


async def _noop_event(_e) -> None:
    return None


class FakeClient:
    def __init__(self, listen_keys: list[str]) -> None:
        self._keys, self.keepalives = list(listen_keys), 0

    async def start_listen_key(self, _aid: str) -> str:
        if not self._keys:
            raise AssertionError("listen key exhausted")
        return self._keys.pop(0)

    async def keepalive_listen_key(self, _aid: str) -> None:
        self.keepalives += 1


class FakeWS:
    def __init__(self, messages: list, hang_forever: bool = True) -> None:
        self.messages, self.closed = list(messages), False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def send(self, msg):
        pass

    async def recv(self):
        if self.messages:
            return self.messages.pop(0)
        await asyncio.sleep(3600)


class FlakyFactory:
    def __init__(self, failures: int, sockets: list[FakeWS]) -> None:
        self.failures, self.sockets, self.urls = failures, sockets, []

    def __call__(self, url: str):
        self.urls.append(url)
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("boom")
        return self.sockets.pop(0) if self.sockets else FakeWS([])


def make_stream(client, factory, on_event=_noop_event, on_reconnect=None, **kw):
    return UserStream(
        client=client,
        account_id="main",
        ws_base=kw.pop("ws_base", "wss://stream.test/ws"),
        keepalive_min=kw.pop("keepalive_min", 50),
        on_event=on_event,
        on_reconnect=on_reconnect or (lambda: asyncio.sleep(0)),
        ws_factory=factory,
        backoff_base_s=kw.pop("backoff_base_s", 0.05),
        backoff_max_s=kw.pop("backoff_max_s", 0.2),
        max_session_s=kw.pop("max_session_s", 3600.0),
        **kw,
    )


async def _wait_until(pred, *, ticks: int = 200) -> None:
    for _ in range(ticks):
        if pred():
            return
        await asyncio.sleep(0.01)


async def _run_until(stream: UserStream, wait_coro, *, cancel: bool = False) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(stream.run(stop))
    try:
        await wait_coro
    finally:
        stop.set()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(task, timeout=2)


async def test_events_delivered_to_on_event():
    events, connected = [], []
    ws = FakeWS(
        [
            b'{"e":"ACCOUNT_UPDATE","E":1,"a":{"m":"ORDER","B":[],"P":[]}}',
            '{"e":"MARGIN_CALL","E":2,"cw":"1","p":[]}',
        ]
    )
    fac = FlakyFactory(0, [ws])

    async def collect(e: StreamEvent):
        events.append(e)

    async def conn():
        connected.append(1)

    await _run_until(
        make_stream(FakeClient(["lk1"]), fac, collect, on_connected=conn),
        _wait_until(lambda: len(events) >= 2),
    )
    assert [e.raw["e"] for e in events] == ["ACCOUNT_UPDATE", "MARGIN_CALL"]
    assert fac.urls == ["wss://stream.test/ws/lk1"]
    assert events[0].received_at > 0 and connected == [1]


async def test_receiver_buffers_frames_while_connected_boundary_runs():
    received, done = asyncio.Event(), asyncio.Event()

    async def collect(e: StreamEvent):
        assert e.raw["e"] == "ORDER_TRADE_UPDATE"
        received.set()

    async def conn():
        await asyncio.wait_for(received.wait(), timeout=0.5)
        done.set()

    ws = FakeWS(['{"e":"ORDER_TRADE_UPDATE","E":1,"o":{"x":"TRADE"}}'])
    st = make_stream(FakeClient(["lk1"]), FlakyFactory(0, [ws]), collect, on_connected=conn)
    await _run_until(st, asyncio.wait_for(done.wait(), timeout=1), cancel=True)


async def test_disconnect_callback_runs_before_reconnect_backoff():
    disc = asyncio.Event()

    async def on_disc():
        disc.set()

    st = make_stream(
        FakeClient(["lk1", "lk2"]),
        FlakyFactory(0, [FakeWS([_EXPIRED])]),
        on_disconnected=on_disc,
        backoff_base_s=1,
        backoff_max_s=1,
    )
    await _run_until(st, asyncio.wait_for(disc.wait(), timeout=0.5))


async def test_disconnect_during_connected_boundary_is_reported_before_boundary_finishes():
    disc, seen = asyncio.Event(), asyncio.Event()

    async def on_conn():
        await asyncio.wait_for(disc.wait(), timeout=0.5)
        seen.set()

    async def on_disc():
        disc.set()

    st = make_stream(
        FakeClient(["lk1"]),
        FlakyFactory(0, [FakeWS([_EXPIRED])]),
        on_connected=on_conn,
        on_disconnected=on_disc,
        backoff_base_s=1,
        backoff_max_s=1,
    )
    await _run_until(st, asyncio.wait_for(seen.wait(), timeout=1))


async def test_connected_boundary_failure_reports_disconnect_and_stops_admission_cycle():
    disc, stop = asyncio.Event(), asyncio.Event()

    async def on_conn():
        raise RuntimeError("snapshot unavailable")

    async def on_disc():
        disc.set()
        stop.set()

    st = make_stream(
        FakeClient(["lk1"]),
        FlakyFactory(0, [FakeWS([])]),
        on_connected=on_conn,
        on_disconnected=on_disc,
    )
    await asyncio.wait_for(st.run(stop), timeout=1)
    assert disc.is_set()


async def test_listen_key_expired_rotates_and_reconnects():
    events, rec = [], []
    fac = FlakyFactory(
        0,
        [
            FakeWS([_EXPIRED]),
            FakeWS(['{"e":"ACCOUNT_UPDATE","E":6,"a":{"m":"ORDER","B":[],"P":[]}}']),
        ],
    )

    async def collect(e: StreamEvent):
        events.append(e)

    st = make_stream(FakeClient(["lk-a", "lk-b"]), fac, collect, on_reconnect=lambda: rec.append(1))
    await _run_until(st, _wait_until(lambda: len(events) >= 2))
    assert fac.urls[0].endswith("/lk-a") and any(u.endswith("/lk-b") for u in fac.urls[1:]) and rec


async def test_backoff_grows_between_failures():
    attempts: list[float] = []

    def fail(_url: str):
        attempts.append(time.monotonic())
        raise ConnectionError("down")

    await _run_until(make_stream(FakeClient(["k"] * 50), fail), asyncio.sleep(0.6))
    assert len(attempts) >= 3
    gaps = [attempts[i + 1] - attempts[i] for i in range(len(attempts) - 1)]
    assert gaps[1] > gaps[0]


async def test_expiring_socket_does_not_reset_the_reconnect_backoff():
    opens: list[float] = []

    def exp(_url: str):
        opens.append(time.monotonic())
        return FakeWS([_EXPIRED])

    st = make_stream(FakeClient(["k"] * 50), exp, backoff_base_s=0.05, backoff_max_s=0.4)
    await _run_until(st, asyncio.sleep(1.0))
    assert len(opens) >= 3
    gaps = [b - a for a, b in zip(opens, opens[1:], strict=False)]
    assert gaps[-1] > gaps[0] * 2


async def test_stop_event_terminates_promptly():
    ws, stop = FakeWS([]), asyncio.Event()
    task = asyncio.create_task(make_stream(FakeClient(["lk1"]), FlakyFactory(0, [ws])).run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    t0 = time.monotonic()
    await asyncio.wait_for(task, timeout=2)
    assert time.monotonic() - t0 < 1.0 and ws.closed


async def test_stop_race_consumes_recv_exception() -> None:
    stop = asyncio.Event()

    class ClosingWS(FakeWS):
        recv_task: asyncio.Task | None = None

        async def recv(self):
            self.recv_task = asyncio.current_task()
            await stop.wait()
            raise ConnectionError("closed with stop")

    ws = ClosingWS([])
    task = asyncio.create_task(make_stream(FakeClient(["lk1"]), FlakyFactory(0, [ws])).run(stop))
    while ws.recv_task is None:
        await asyncio.sleep(0)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert ws.recv_task.done() and ws.recv_task._log_traceback is False


async def test_parent_cancellation_cancels_recv_child() -> None:
    started = asyncio.Event()

    class HangingWS(FakeWS):
        recv_task: asyncio.Task | None = None

        async def recv(self):
            self.recv_task = asyncio.current_task()
            started.set()
            await asyncio.sleep(3600)

    ws = HangingWS([])
    st = make_stream(FakeClient(["lk1"]), FlakyFactory(0, [ws]))
    await _run_until(st, asyncio.wait_for(started.wait(), timeout=1), cancel=True)
    assert ws.recv_task is not None and ws.recv_task.cancelled()


async def test_keepalive_sends_put():
    client, events = FakeClient(["lk1"]), []
    st = make_stream(
        client,
        FlakyFactory(0, [FakeWS([])]),
        events.append,
        ws_base="wss://s/ws",
        keepalive_min=0,
        backoff_base_s=0.05,
        backoff_max_s=0.1,
    )
    await _run_until(st, asyncio.sleep(0.15))
    assert client.keepalives >= 1
