"""Coordinator routing tests: fan-out, error isolation, pause, margins, and ref preservation."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

import pytest

from copytradeaster.app import App
from copytradeaster.domain.models import (
    AccountState,
    ActionKind,
    ExecutionAction,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SkipReason,
    TargetPosition,
    TargetState,
)
from copytradeaster.master.projector import MasterState
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.risk.account_budget import reserve_account_budget
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.post_execution import canonical_target, persist_refs
from tests.unit.trading._helpers import (
    FakeLevClient,
    FakeOrder,
    RoutingClient,
    StatefulRoutingClient,
    build_coordinator_env,
    delta_of,
    filters_provider,
    make_lev_manager,
    master_state,
)

BTC = PositionKey("BTCUSDT")


@pytest.fixture
async def env(db):
    return await build_coordinator_env(db)


def _single_coord(db, fr, *, leverage=None, notifs=None, symbols=None):
    settings = SettingsRepo(db)
    ex = Executor(lambda _a: fr.client, CommandRepo(db), OrderLinkRepo(db), {}, settings=settings)

    async def notify(text: str) -> None:
        if notifs is not None:
            notifs.append(text)

    return Coordinator(
        [fr],
        settings,
        ex,
        CopyTradeRepo(db),
        OrderLinkRepo(db),
        filters_provider,
        settings,
        symbols or ["BTCUSDT"],
        D("0.001"),
        "MARK_PRICE",
        on_notify=notify if notifs is not None else None,
        leverage=leverage,
    )


@pytest.fixture
async def managed_env(db):
    fake = RoutingClient()
    fake.flat_leverage = 0
    fr = FollowerRuntime("copyc1", fake, None)
    await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xu")
    await SettingsRepo(db).upsert_policy(RiskPolicy(D("0.01"), 20, D("0.01")), "copyc1")
    lev_clients = {"main": FakeLevClient(), "copyc1": FakeLevClient()}
    mgr = make_lev_manager(lev_clients, symbols=["BTCUSDT"])
    notifs: list[str] = []
    coord = _single_coord(db, fr, leverage=mgr, notifs=notifs, symbols=["BTCUSDT", "ETHUSDT"])
    return coord, mgr, lev_clients, fr, db, notifs


def _lifecycle_app(coord, db):
    app = App.__new__(App)
    app.follower_registry, app.executor, app.coordinator, app.commands = (
        coord.registry,
        coord._executor,
        coord,
        CommandRepo(db),
    )
    return app


def _prot(coid, sp, side=Side.SELL, otype="STOP_MARKET", *, close_pos=False):
    return ProtectiveOrder(coid, 1, otype, side, D(sp), True, close_pos, "MARK_PRICE")


def _pos(key, qty, *, lev=20, stop=None, margin_type="CROSSED"):
    return PositionState(
        key, D(qty), D("65000"), lev, D("65000"), D("30000"), stop=stop, margin_type=margin_type
    )


async def _targets(coord, db, master, actual, **kw):
    return await coord.targets_for(
        "copyc1", master, actual, await SettingsRepo(db).get_policy("copyc1"), **kw
    )


async def _ref_abs(basis):
    return D(str((await basis.get("copyc1", "BTCUSDT", "BOTH"))["master_ref_abs"]))


async def _setup_grow_suppressed(env, *, margin_type="cross"):
    coord, followers, db, _ = env
    basis = SyncBasisRepo(db)
    coord._basis, fr = basis, followers[0]
    fr.client = StatefulRoutingClient()
    fr.client.positions[BTC] = {
        "qty": D("0.010"),
        "entry": D("65000"),
        "leverage": 20,
        "stop": D("64500"),
        "margin_type": margin_type,
    }
    await basis.upsert_ref("copyc1", "BTCUSDT", "BOTH", D("0.18"))
    return coord, fr, basis


async def test_fanout_all_followers_receive_plan(env):
    coord, followers, _, _ = env
    await coord.on_master_delta(delta_of(master_state()))
    assert all(len(fr.client.placed) >= 2 for fr in followers)
    assert [p for p in followers[0].client.placed if p["type"] == "MARKET"][0][
        "quantity"
    ] == "0.019"


async def test_runtime_entry_admission_blocks_open_but_not_user_pause_state(env):
    coord, followers, _, _ = env
    coord._entry_admission = lambda: False
    await coord.on_master_delta(delta_of(master_state()))
    assert all(fr.client.placed == [] for fr in followers)
    followers[0].client.positions[BTC] = {"qty": D("0.05"), "stop": D("64500")}
    await coord.on_master_delta(delta_of(MasterState(D(1), {})))
    assert any(o["type"] == "MARKET" for o in followers[0].client.placed)


async def test_production_recompute_uses_exchange_symbol_maximum(env):
    coord, followers, _, _ = env
    client, calls = followers[0].client, []

    async def max_lev(aid: str, sym: str) -> int:
        calls.append((aid, sym))
        return 200

    client.max_leverage = max_lev
    await coord.on_master_delta(delta_of(master_state(leverage=20)))
    assert calls == [("copyc1", "BTCUSDT")] and client.leverage_calls == [("BTCUSDT", 44)]


async def test_targets_public_seam_uses_client_maximum_when_supplied(env):
    coord, followers, db, _ = env
    client, calls = followers[0].client, []

    async def max_lev(_aid: str, sym: str) -> int:
        calls.append(sym)
        return 200

    client.max_leverage = max_lev
    targets, _ = await _targets(
        coord,
        db,
        master_state(leverage=20),
        AccountState("copyc1", D("1000"), {}, []),
        client=client,
    )
    assert calls == ["BTCUSDT"] and targets and targets[0].leverage == 44


@pytest.mark.parametrize(
    ("master_qty", "stop", "expected_qty"),
    [(-D("1"), D("64500"), D("0")), (D("1"), D("60000"), D("0.001"))],
)
async def test_leverage_failure_does_not_block_existing_close_or_reduction(
    env, master_qty, stop, expected_qty
):
    coord, followers, db, _ = env
    client, calls = followers[0].client, []

    async def unavailable(_aid: str, sym: str) -> int:
        calls.append(sym)
        raise AssertionError("leverage lookup must not run for close/reduction")

    client.max_leverage = unavailable
    actual = AccountState("copyc1", D("1000"), {BTC: _pos(BTC, "0.1", lev=7)}, [])
    targets, _ = await _targets(
        coord, db, master_state(qty=master_qty, stop=stop), actual, client=client
    )
    assert calls == [] and targets and targets[0].qty == expected_qty and targets[0].leverage == 7


async def test_fanout_freshness_is_captured_once_for_slow_followers(env):
    coord, followers, _, notifs = env
    coord._stale_master_ms = 1
    for fr in followers:
        orig = fr.client.balance

        async def slow(aid, orig=orig):
            await asyncio.sleep(0.01)
            return await orig(aid)

        fr.client.balance = slow
    state = master_state()
    state.event_time = int(time.time() * 1000)
    await coord.on_master_delta(delta_of(state))
    assert not any("STALE_MASTER" in n for n in notifs) and all(
        len(f.client.placed) >= 2 for f in followers
    )


async def test_hot_add_during_fanout_is_visible_only_to_next_generation(env):
    coord, followers, db, _ = env
    entered, release, orig = asyncio.Event(), asyncio.Event(), followers[0].client.balance

    async def blocking(aid):
        entered.set()
        await release.wait()
        return await orig(aid)

    followers[0].client.balance = blocking
    new_rt = FollowerRuntime("copyc5", RoutingClient(), None)
    await AccountRepo(db).upsert("copyc5", "follower", "copyc5", "0xcopyc5")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy("0.01", 20, "0.01", allow_new_entries=False), "copyc5"
    )
    gen = asyncio.create_task(coord.on_master_delta(delta_of(master_state())))
    await entered.wait()
    await coord.registry.publish_new(new_rt)
    release.set()
    await gen
    assert new_rt.client.placed == []
    await coord.on_master_delta(delta_of(master_state()))
    await SettingsRepo(db).patch_policy("copyc5", allow_new_entries=True)
    await coord.on_master_delta(delta_of(master_state()))
    assert len(new_rt.client.placed) >= 2


async def test_replacement_during_generation_keeps_old_client_for_old_plan(env):
    coord, _, _, _ = env
    old_rt = coord.registry.get("copyc1")
    assert old_rt is not None
    old_client, new_client = old_rt.client, RoutingClient()
    entered, release, orig = asyncio.Event(), asyncio.Event(), old_client.place_order

    async def blocking(aid, req):
        entered.set()
        await release.wait()
        return await orig(aid, req)

    old_client.place_order, coord._executor._on_confirmed = blocking, None
    gen = asyncio.create_task(coord.on_master_delta(delta_of(master_state())))
    await entered.wait()
    await coord.registry.publish_replacement(
        FollowerRuntime("copyc1", new_client, None), expected=old_rt
    )
    release.set()
    await gen
    assert old_client.placed and new_client.placed == []


async def test_pause_barrier_waits_for_active_generation_and_closes_admission(env):
    coord, followers, _, _ = env
    first = followers[0].client
    entered, release, orig = asyncio.Event(), asyncio.Event(), first.balance

    async def blocking(aid):
        entered.set()
        await release.wait()
        return await orig(aid)

    first.balance, coord._executor._on_confirmed = blocking, None
    gen = asyncio.create_task(coord.on_master_delta(delta_of(master_state())))
    await entered.wait()
    pause = asyncio.create_task(coord.pause_barrier(timeout_s=1))
    await asyncio.sleep(0)
    assert not pause.done()
    release.set()
    await gen
    await pause
    before = [len(f.client.placed) for f in followers]
    await coord.on_master_delta(delta_of(master_state()))
    assert [len(f.client.placed) for f in followers] == before
    await coord.resume_after_pause()


async def test_postfill_drain_rejects_a_late_confirmation(env):
    coord, _, _, _ = env
    coord._last_master_state = master_state()
    action = ExecutionAction(
        ActionKind.MARKET_CLOSE, "BTCUSDT", {"symbol": "BTCUSDT"}, "late", None, 1
    )

    async def late():
        await asyncio.sleep(0)
        await coord.on_command_confirmed("copyc1", action)

    t = asyncio.create_task(late())
    await coord.drain_postfill_tasks(timeout_s=0.1)
    await t
    assert coord._postfill_tasks == set()


async def test_postfill_skips_stale_cached_master_state(env):
    coord, _, _, _ = env
    action = ExecutionAction(
        ActionKind.MARKET_OPEN, "BTCUSDT", {"symbol": "BTCUSDT"}, "fresh-open", None, 1
    )
    coord._last_master_state, coord._last_master_state_at = master_state(), time.monotonic() - 60.0
    await coord.on_command_confirmed("copyc1", action)
    assert coord._postfill_tasks == set()
    coord._last_master_state_at = time.monotonic()
    coord._last_postfill_recompute.clear()
    await coord.on_command_confirmed("copyc1", action)
    assert len(coord._postfill_tasks) == 1
    await coord.drain_postfill_tasks(timeout_s=10)
    assert coord._postfill_tasks == set()


@pytest.mark.parametrize(
    ("setup_kind", "match"),
    [
        pytest.param("nonflat", "not flat", id="nonflat"),
        pytest.param("open_orders", "open orders", id="open-orders"),
        pytest.param("inflight", "in-flight", id="inflight-command"),
    ],
)
async def test_safe_remove_rejects_unsafe_follower(env, setup_kind, match):
    coord, followers, db, _ = env
    app = _lifecycle_app(coord, db)
    if setup_kind == "nonflat":
        followers[0].client.positions[BTC] = {"qty": D("0.1")}
    elif setup_kind == "open_orders":
        followers[0].client.positions[BTC] = {"qty": D(0), "stop": D(64000)}
    else:
        cmds = CommandRepo(db)
        await cmds.insert(
            "inflight-remove", "copyc1", None, "MARKET_OPEN", "{}", 1, "ct-inflight-remove"
        )
        await cmds.set_status("inflight-remove", "SENDING")
    with pytest.raises(RuntimeError, match=match):
        await app.unregister_follower("copyc1")
    assert coord.registry.get("copyc1") is not None


async def test_one_follower_failure_isolated(env):
    coord, followers, _, _ = env
    followers[2].client.balance = lambda _aid: (_ for _ in ()).throw(RuntimeError("boom"))
    await coord.on_master_delta(delta_of(master_state()))
    assert all(len(fr.client.placed) >= 2 for i, fr in enumerate(followers) if i != 2)


async def test_three_consecutive_errors_set_degraded(env):
    coord, followers, db, _ = env
    followers[3].client.balance = lambda _aid: (_ for _ in ()).throw(RuntimeError("boom"))
    for _ in range(3):
        await coord.on_master_delta(delta_of(master_state()))
    flag = await SettingsRepo(db).get_flag("degraded")
    assert flag is not None and "copyc4" in flag


async def test_recompute_error_notifications_are_thresholded_and_reopen_after_recovery(env):
    coord, followers, _, notifs = env

    def boom(_aid):
        raise RuntimeError("boom")

    followers[3].client.balance, d = boom, delta_of(master_state())
    for _ in range(5):
        await coord.on_master_delta(d)
    assert len([n for n in notifs if "Сверка follower copyc4" in n]) == 2
    followers[3].client.balance = RoutingClient().balance
    await coord.on_master_delta(d)
    followers[3].client.balance = boom
    await coord.on_master_delta(d)
    assert len([n for n in notifs if "Сверка follower copyc4" in n]) == 3


async def test_pause_blocks_open_but_not_close(env):
    coord, followers, db, notifs = env
    policy = RiskPolicy(D("0.01"), 20, D("0.01"), allow_new_entries=False)
    for fr in followers:
        await SettingsRepo(db).upsert_policy(policy, fr.account_id)
    await coord.on_master_delta(delta_of(master_state()))
    assert all(len(fr.client.placed) == 0 for fr in followers) and notifs == []
    followers[0].client.positions[BTC] = {"qty": D("0.05"), "stop": D(64500)}
    await coord.on_master_delta(delta_of(MasterState(D(1), {})))
    assert "MARKET" in [p["type"] for p in followers[0].client.placed]


async def test_disabled_follower_untouched(env):
    coord, followers, db, _ = env
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 20, D("0.01"), enabled=False), "copyc1"
    )
    await coord.on_master_delta(delta_of(master_state()))
    assert len(followers[0].client.placed) == 0 and len(followers[1].client.placed) >= 2


async def test_whitelist_symbols_only(env):
    coord, followers, _, _ = env
    sol = PositionKey("SOLUSDT")
    await coord.on_master_delta(
        delta_of(MasterState(D(1), {sol: PositionState(sol, D(10), D(150), 20, D(150), D(100))}))
    )
    assert all(len(fr.client.placed) == 0 for fr in followers)


async def test_no_stop_skip_notification(env):
    coord, followers, _, notifs = env
    await coord.on_master_delta(delta_of(master_state(stop=None)))
    assert any("защитного стопа" in n for n in notifs) and all(
        len(fr.client.placed) == 0 for fr in followers
    )


async def test_structured_skip_event_has_explicit_account_and_safe_text(env):
    coord, followers, _, _ = env
    events: list[NotificationEvent] = []

    class _Collector:
        async def emit(self, ev: NotificationEvent) -> None:
            events.append(ev)

    coord._on_notify, coord._notifier = None, _Collector()
    state = master_state(stop=None)
    state.event_time = 101
    await coord.on_master_delta(delta_of(state))
    first_n = len(events)
    state.event_time = 202
    await coord.on_master_delta(delta_of(state))
    assert events and len(events) == first_n
    assert all(ev.account_id in {f.account_id for f in followers} for ev in events)
    assert all(ev.kind == "copy.skip" and ev.severity == NotificationSeverity.INFO for ev in events)
    assert all(
        "защитного стопа" in ev.text and "[" not in ev.text and "]" not in ev.text for ev in events
    )


async def test_entry_skipped_hook_receives_stable_attempt_and_survives_failure(env):
    coord, followers, _, _ = env
    calls: list[tuple] = []

    async def hook(*args):
        calls.append(args)

    coord.set_entry_skipped_hook(hook)
    state = master_state(stop=None)
    state.event_time = 101
    await coord.on_master_delta(delta_of(state))
    assert calls and all(c[1] == "BTCUSDT" and c[4] == "BOTH" for c in calls)
    assert {c[0] for c in calls} <= {f.account_id for f in followers}
    first = list(calls)
    state.event_time = 202
    await coord.on_master_delta(delta_of(state))
    assert [c[3] for c in calls] == [c[3] for c in first] * 2

    async def failing(*_a):
        raise RuntimeError("feed down")

    coord.set_entry_skipped_hook(failing)
    state.event_time = 303
    await coord.on_master_delta(delta_of(state))
    assert all(len(fr.client.placed) == 0 for fr in followers)


async def test_actionable_skip_notifies_again_for_a_new_master_episode(env):
    coord, followers, db, _ = env
    events: list[NotificationEvent] = []

    class _Collector:
        async def emit(self, ev: NotificationEvent) -> None:
            events.append(ev)

    coord._on_notify, coord._notifier = None, _Collector()
    trades, state = CopyTradeRepo(db), master_state(stop=None)
    t1 = await trades.open_trade("BTCUSDT", "BOTH", None)
    await coord.on_master_delta(delta_of(state))
    await coord.on_master_delta(delta_of(state))
    assert len(events) == len(followers)
    await trades.close_trade(t1)
    t2 = await trades.open_trade("BTCUSDT", "BOTH", None)
    await coord.on_master_delta(delta_of(state))
    assert t2 != t1 and len(events) == 2 * len(followers)
    assert {e.event_key for e in events[: len(followers)]}.isdisjoint(
        {e.event_key for e in events[len(followers) :]}
    )


async def test_structured_notifier_failure_does_not_block_fanout(env):
    coord, followers, _, _ = env

    class _Broken:
        async def emit(self, _ev):
            raise RuntimeError("notification enqueue unavailable")

    coord._on_notify, coord._notifier = None, _Broken()
    await coord.on_master_delta(delta_of(master_state()))
    assert all(len(f.client.placed) >= 2 for f in followers)


async def test_self_stop_blocks_reentry_until_new_episode(env):
    coord, followers, db, _ = env
    fr = followers[1]
    tid = await CopyTradeRepo(db).open_trade("BTCUSDT", "BOTH", None)
    await OrderLinkRepo(db).add(tid, "copyc2", "PLACE_STOP", "ct-ep-stop")
    fr.client.query_results["ct-ep-stop"] = FakeOrder(
        "STOP_MARKET", D(64500), BTC, coid="ct-ep-stop", status="FILLED"
    )
    await coord.on_master_delta(delta_of(master_state()))
    assert len(fr.client.placed) == 0 and len(followers[0].client.placed) >= 2
    active = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
    await CopyTradeRepo(db).close_trade(int(active["trade_id"]))
    await coord.on_master_delta(delta_of(master_state()))
    assert len(fr.client.placed) >= 2


async def test_stale_master_blocks_new_entry(env):
    coord, followers, _, notifs = env
    state = master_state()
    state.event_time = int(time.time() * 1000) - 60_000
    await coord.on_master_delta(delta_of(state))
    assert all(len(fr.client.placed) == 0 for fr in followers) and any(
        "сигнал мастера устарел" in n for n in notifs
    )


async def test_stale_master_blocks_growth(env):
    coord, followers, _, _ = env
    fr = followers[0]
    fr.client.positions[BTC] = {"qty": D("0.05"), "stop": D(64500)}
    await coord.on_master_delta(delta_of(master_state(qty=D("0.05"))))
    fr.client.placed.clear()
    grown = master_state(qty=D("0.06"))
    grown.event_time = int(time.time() * 1000) - 60_000
    await coord.on_master_delta(delta_of(grown))
    assert all(p["type"] != "MARKET" for p in fr.client.placed)


async def test_fresh_master_still_enters(env):
    coord, followers, _, _ = env
    state = master_state()
    state.event_time = int(time.time() * 1000)
    await coord.on_master_delta(delta_of(state))
    assert any(len(fr.client.placed) >= 2 for fr in followers)


async def test_master_tp_copied_to_follower(env):
    coord, followers, _, _ = env
    fr = followers[0]
    fr.client.positions[BTC] = {"qty": D("0.05"), "stop": D(64500)}
    state = master_state(qty=D("0.05"), stop=D(64500))
    state.positions[BTC].take_profit = _prot("m-tp", "65500", otype="TAKE_PROFIT_MARKET")
    state.event_time = int(time.time() * 1000)
    await coord.on_master_delta(delta_of(state))
    assert any(p["type"] == "TAKE_PROFIT_MARKET" for p in fr.client.placed)


async def test_own_tp_fill_blocks_reentry(env):
    coord, followers, db, notifs = env
    fr = followers[1]
    tid = await CopyTradeRepo(db).open_trade("BTCUSDT", "BOTH", None)
    await OrderLinkRepo(db).add(tid, "copyc2", "PLACE_TP", "ct-ep-tp")
    fr.client.query_results["ct-ep-tp"] = FakeOrder(
        "TAKE_PROFIT_MARKET", D(65500), BTC, coid="ct-ep-tp", status="FILLED"
    )
    await coord.on_master_delta(delta_of(master_state()))
    assert len(fr.client.placed) == 0 and not any("OWN_PROTECTIVE_FILLED" in n for n in notifs)


async def test_limit_flavor_stop_mirrored(env):
    coord, followers, _, _ = env
    fr = followers[0]
    fr.client.positions[BTC] = {"qty": D("0.05"), "stop": D(64500)}
    state = master_state(qty=D("0.05"), stop=D(64600))
    object.__setattr__(state.positions[BTC].stop, "type", "STOP")
    state.event_time = int(time.time() * 1000)
    await coord.on_master_delta(delta_of(state))
    stops = [p for p in fr.client.placed if p["type"] in ("STOP_MARKET", "STOP")]
    assert stops and stops[-1]["type"] == "STOP"


async def test_snapshot_preserves_flat_symbol_leverage(db):
    fr = FollowerRuntime("copyc1", RoutingClient(), None)
    fr.client.positions = {BTC: {"qty": D(0), "leverage": "100"}}
    snap = await _single_coord(db, fr).snapshot_follower(fr)
    assert snap.symbol_leverages == {"BTCUSDT": 100} and snap.positions == {}


async def test_snapshot_preserves_margin_mode_and_omits_conflicting_hedge_rows(db):
    fake = RoutingClient()
    lk, sk = PositionKey("BTCUSDT", PosSide.LONG), PositionKey("BTCUSDT", PosSide.SHORT)
    fake.positions = {
        lk: {"qty": D(0), "leverage": 20, "margin_type": "cross"},
        sk: {"qty": D(0), "leverage": 20, "margin_type": "isolated"},
    }
    fr = FollowerRuntime("copyc1", fake, None)
    snap = await _single_coord(db, fr).snapshot_follower(fr)
    assert (
        snap.positions[lk].margin_type == "CROSSED" and snap.positions[sk].margin_type == "ISOLATED"
    )
    assert snap.symbol_margin_types == {}


async def test_unknown_master_margin_mode_skips_new_entry(env):
    coord, followers, db, _ = env
    master = master_state()
    master.positions[BTC].margin_type = None
    actual = AccountState("copyc1", D("1000"), {}, symbol_margin_types={"BTCUSDT": "CROSSED"})
    targets, skips = await _targets(coord, db, master, actual)
    assert targets == [] and any(s.reason is SkipReason.MARGIN_TYPE_UNKNOWN for s in skips)
    assert followers[0].client.placed == []


@pytest.mark.parametrize("short_qty, expected_skips", [(D("1"), 2), (D("0"), 1)])
async def test_conflicting_master_hedge_margin_modes_skip_new_entry(env, short_qty, expected_skips):
    coord, followers, db, _ = env
    master = master_state()
    lk, sk = PositionKey("BTCUSDT", PosSide.LONG), PositionKey("BTCUSDT", PosSide.SHORT)
    master.positions[lk] = master.positions.pop(BTC)
    master.positions[lk].key = lk
    master.positions[sk] = _pos(
        sk, short_qty, stop=_prot("m-short-stop", "65500", Side.BUY), margin_type="ISOLATED"
    )
    actual = AccountState("copyc1", D("1000"), {}, symbol_margin_types={"BTCUSDT": "CROSSED"})
    targets, skips = await _targets(coord, db, master, actual)
    assert (
        targets == []
        and sum(s.reason is SkipReason.MARGIN_TYPE_UNKNOWN for s in skips) == expected_skips
    )
    assert followers[0].client.placed == []


async def test_isolated_entry_caps_leverage_for_double_fee_buffered_stop_risk(env):
    coord, _, db, _ = env
    master = master_state(stop=D("63000"), leverage=20)
    master.positions[BTC].margin_type = "ISOLATED"
    actual = AccountState("copyc1", D("1000"), {}, symbol_margin_types={"BTCUSDT": "ISOLATED"})
    targets, skips = await _targets(coord, db, master, actual)
    assert (
        skips == []
        and targets
        and targets[0].margin_type == "ISOLATED"
        and targets[0].leverage == 16
    )


async def test_isolated_entry_rejects_when_one_x_cannot_cover_double_stop_loss(env):
    coord, _, db, _ = env
    master = master_state(stop=D("30000"), leverage=20)
    master.positions[BTC].margin_type = "ISOLATED"
    actual = AccountState("copyc1", D("1000"), {}, symbol_margin_types={"BTCUSDT": "ISOLATED"})
    targets, skips = await _targets(coord, db, master, actual)
    assert targets == [] and any(s.reason is SkipReason.INSUFFICIENT_MARGIN for s in skips)


async def test_isolated_growth_downshifts_leverage_before_market_open(env):
    coord, _, db, _ = env
    coord._basis = SyncBasisRepo(db)
    await coord._basis.upsert_ref("copyc1", "BTCUSDT", "BOTH", D("1"))
    master = master_state(qty=D("2"), stop=D("63000"))
    master.positions[BTC].margin_type = "ISOLATED"
    fpos = _pos(BTC, "0.01", stop=_prot("ct-existing-stop", "63000"), margin_type="ISOLATED")
    actual = AccountState(
        "copyc1",
        D("10000"),
        {BTC: fpos},
        symbol_margin_types={"BTCUSDT": "ISOLATED"},
        symbol_leverages={"BTCUSDT": 20},
    )
    targets, skips = await _targets(coord, db, master, actual)
    assert skips == [] and targets[0].qty > D("0.01") and targets[0].leverage == 16
    plan = build_plan(
        actual, TargetState("copyc1", targets), filters_provider(), coord._coid_factory()
    )
    lev_a = next(a for a in plan.actions if a.kind is ActionKind.SET_LEVERAGE)
    grow_a = next(a for a in plan.actions if a.kind is ActionKind.MARKET_OPEN)
    assert lev_a.payload["leverage"] == "16" and grow_a.depends_on_action_id == lev_a.action_id


async def test_open_growth_is_clamped_until_follower_mode_matches_master(env):
    coord, followers, db, _ = env
    coord._basis = SyncBasisRepo(db)
    await coord._basis.upsert_ref("copyc1", "BTCUSDT", "BOTH", D("1"))
    fr = followers[0]
    fr.client.positions[BTC] = {
        "qty": D("0.01"),
        "entry": D("65000"),
        "leverage": 20,
        "stop": D("64500"),
        "margin_type": "cross",
    }
    actual = await coord.snapshot_follower(fr)
    master = master_state(qty=D("2"), stop=D("64500"), leverage=20)
    master.positions[BTC].margin_type = "ISOLATED"
    targets, skips = await _targets(coord, db, master, actual)
    assert targets and targets[0].qty == D("0.01") and targets[0].margin_type == "ISOLATED"
    assert any(s.reason is SkipReason.MARGIN_TYPE_MISMATCH for s in skips)


async def test_mode_mismatch_with_other_hedge_leg_still_cancels_flat_orphan_protection(env):
    coord, _, db, _ = env
    lk, sk = PositionKey("BTCUSDT", PosSide.LONG), PositionKey("BTCUSDT", PosSide.SHORT)
    orphan = PositionState(
        lk, D(0), D(0), 20, D(65000), D(0), stop=_prot("ct-orphan-stop", "64500", close_pos=True)
    )
    actual = AccountState(
        "copyc1",
        D("1000"),
        {lk: orphan, sk: _pos(sk, "0.01")},
        symbol_leverages={"BTCUSDT": 20},
        symbol_margin_types={"BTCUSDT": "CROSSED"},
    )
    master = master_state()
    mpos = master.positions.pop(BTC)
    mpos.key, mpos.margin_type = lk, "ISOLATED"
    master.positions[lk] = mpos
    targets, skips = await _targets(coord, db, master, actual)
    assert any(s.reason is SkipReason.MARGIN_TYPE_MISMATCH for s in skips)
    assert next(t for t in targets if t.key == lk).qty == D(0)
    plan = build_plan(
        actual,
        TargetState("copyc1", targets),
        filters_provider(),
        coord._coid_factory(),
        working_type="MARK_PRICE",
    )
    assert any(
        a.kind is ActionKind.CANCEL_ORDER and a.payload.get("origClientOrderId") == "ct-orphan-stop"
        for a in plan.actions
    )
    assert not any(a.kind is ActionKind.SET_MARGIN_TYPE for a in plan.actions)


async def test_entry_skipped_when_leverage_not_ready(managed_env):
    coord, mgr, _, fr, _, notifs = managed_env
    await coord.on_master_delta(delta_of(master_state(leverage=20)))
    assert (
        fr.client.placed == []
        and any("не подготовлено" in n for n in notifs)
        and ("copyc1", "BTCUSDT") in mgr._pending
    )


async def test_ready_manager_sizes_entry_without_network_reads(managed_env):
    coord, mgr, lev_clients, fr, _, _ = managed_env
    await mgr.refresh_catalog()
    mgr.observe("copyc1", {"BTCUSDT": 200})
    assert mgr.is_ready("copyc1", "BTCUSDT")
    await coord.on_master_delta(delta_of(master_state(leverage=20)))
    assert "MARKET" in [p["type"] for p in fr.client.placed] and fr.client.leverage_calls == [
        ("BTCUSDT", 44)
    ]
    assert lev_clients["copyc1"].bracket_calls == [] and lev_clients["copyc1"].set_calls == []


async def test_increase_clamped_while_not_ready_keeps_reductions(managed_env):
    coord, mgr, lev_clients, fr, db, _ = managed_env
    await mgr.refresh_catalog()
    mgr.observe("copyc1", {"BTCUSDT": 200})
    lev_clients["main"] = lev_clients.pop("copyc1")
    lev_clients["main"].account_max = 100
    await mgr.refresh_catalog()
    assert not mgr.is_ready("copyc1", "BTCUSDT")
    fr.client.positions = {BTC: {"qty": D("0.001"), "stop": D(64500)}}

    class _StubBasis:
        async def get(self, *_a):
            return {"master_ref_abs": "1"}

    coord._basis = _StubBasis()
    master = master_state(qty=D("2"), stop=D(64500))
    master.event_time = int(time.time() * 1000)
    actual = await coord.snapshot_follower(fr)
    mgr.invalidate("copyc1", "BTCUSDT")
    targets, skips = await _targets(coord, db, master, actual)
    assert (
        skips == []
        and targets
        and targets[0].qty == D("0.001")
        and targets[0].preserve_master_ref is True
    )
    assert ("copyc1", "BTCUSDT") in mgr._pending


async def test_grow_suppressed_during_close_only_preserves_master_ref_for_entry_pass(env):
    coord, fr, basis = await _setup_grow_suppressed(env)
    coord._entry_admission = lambda: False
    master = master_state(qty=D("0.36"), stop=D("64500"))
    master.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(master))
    assert [p for p in fr.client.placed if p["type"] == "MARKET"] == [] and await _ref_abs(
        basis
    ) == D("0.18")
    coord._entry_admission = lambda: True
    master.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(master))
    mkts = [p for p in fr.client.placed if p["type"] == "MARKET"]
    assert len(mkts) == 1 and mkts[0]["side"] == "BUY" and mkts[0]["quantity"] == "0.009"
    assert fr.client.positions[BTC]["qty"] == D("0.019") and await _ref_abs(basis) == D("0.36")


async def test_grow_suppressed_with_stop_move_still_preserves_master_ref(env):
    coord, fr, basis = await _setup_grow_suppressed(env)
    coord._entry_admission = lambda: False
    master = master_state(qty=D("0.36"), stop=D("64600"))
    master.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(master))
    assert [p for p in fr.client.placed if p["type"] == "MARKET"] == []
    assert any(p["type"] == "STOP_MARKET" for p in fr.client.placed) and await _ref_abs(basis) == D(
        "0.18"
    )
    fr.client.placed.clear()
    coord._entry_admission = lambda: True
    master.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(master))
    mkts = [p for p in fr.client.placed if p["type"] == "MARKET"]
    assert (
        len(mkts) == 1
        and mkts[0]["side"] == "BUY"
        and fr.client.positions[BTC]["qty"] == D("0.024")
    )
    assert await _ref_abs(basis) == D("0.36")


async def test_grow_suppressed_by_stale_master_preserves_ref_and_avoids_false_halving(env):
    coord, fr, basis = await _setup_grow_suppressed(env)
    stale = master_state(qty=D("0.36"), stop=D("64500"))
    stale.event_time = int((time.time() - 30) * 1000)
    await coord.recompute_follower(fr, delta_of(stale))
    assert [p for p in fr.client.placed if p["type"] == "MARKET"] == [] and await _ref_abs(
        basis
    ) == D("0.18")
    reduced = master_state(qty=D("0.18"), stop=D("64500"))
    reduced.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(reduced))
    assert [p for p in fr.client.placed if p["type"] == "MARKET"] == [] and fr.client.positions[
        BTC
    ]["qty"] == D("0.010")
    fresh = master_state(qty=D("0.36"), stop=D("64500"))
    fresh.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(fresh))
    mkts = [p for p in fr.client.placed if p["type"] == "MARKET"]
    assert len(mkts) == 1 and mkts[0]["side"] == "BUY" and mkts[0]["quantity"] == "0.009"
    assert fr.client.positions[BTC]["qty"] == D("0.019") and await _ref_abs(basis) == D("0.36")


async def test_grow_suppressed_by_margin_mismatch_or_leverage_not_ready_preserves_ref(
    env, managed_env
):
    coord, fr, basis = await _setup_grow_suppressed(env)
    m_iso = master_state(qty=D("0.36"), stop=D("64500"), leverage=20)
    m_iso.positions[BTC].margin_type = "ISOLATED"
    m_iso.event_time = int(time.time() * 1000)
    await coord.recompute_follower(fr, delta_of(m_iso))
    assert [p for p in fr.client.placed if p["type"] == "MARKET"] == [] and await _ref_abs(
        basis
    ) == D("0.18")

    m_coord, _, _, m_fr, m_db, _ = managed_env
    m_basis = SyncBasisRepo(m_db)
    m_coord._basis, m_fr.client = m_basis, StatefulRoutingClient()
    m_fr.client.positions[BTC] = {"qty": D("0.010"), "entry": D("65000"), "stop": D("64500")}
    await m_basis.upsert_ref("copyc1", "BTCUSDT", "BOTH", D("0.18"))
    m_lev = master_state(qty=D("0.36"), stop=D("64500"))
    m_lev.event_time = int(time.time() * 1000)
    await m_coord.recompute_follower(m_fr, delta_of(m_lev))
    assert [p for p in m_fr.client.placed if p["type"] == "MARKET"] == [] and await _ref_abs(
        m_basis
    ) == D("0.18")


async def test_account_budget_zero_allowed_grow_preserves_ref_and_canonical_target_ignores_flag(db):
    t_false = TargetPosition(
        BTC, D("0.010"), D("64500"), None, 20, margin_type="CROSSED", preserve_master_ref=False
    )
    t_true = TargetPosition(
        BTC, D("0.010"), D("64500"), None, 20, margin_type="CROSSED", preserve_master_ref=True
    )
    assert canonical_target(t_false) == canonical_target(t_true)
    master = master_state(qty=D("0.36"), stop=D("64500"))
    grow = TargetPosition(BTC, D("0.019"), D("64500"), None, 20, margin_type="CROSSED")
    act_no_stop = AccountState(
        "copyc1", D("1000"), {BTC: _pos(BTC, "0.010")}, equity_usdt=D("1000")
    )
    clamped = reserve_account_budget(
        act_no_stop,
        [grow],
        master.positions,
        filters_provider(),
        max_total_risk_pct=D("0.05"),
        fee_buffer_pct=D("0.001"),
    )
    assert (
        len(clamped) == 1
        and clamped[0].qty == D("0.010")
        and clamped[0].preserve_master_ref is True
    )
    act_stop = AccountState(
        "copyc1",
        D("1000"),
        {BTC: _pos(BTC, "0.010", stop=_prot("ct-stop", "64500", close_pos=True))},
        equity_usdt=D("1000"),
    )
    allowed = reserve_account_budget(
        act_stop,
        [grow],
        master.positions,
        filters_provider(),
        max_total_risk_pct=D("0.05"),
        fee_buffer_pct=D("0.001"),
    )
    assert allowed[0].qty == D("0.019") and allowed[0].preserve_master_ref is False
    basis = SyncBasisRepo(db)
    await basis.upsert_ref("copyc1", "BTCUSDT", "BOTH", D("0"))
    await persist_refs("copyc1", [t_true], failed=False, master=master, basis=basis)
    assert await _ref_abs(basis) == D("0.36")
