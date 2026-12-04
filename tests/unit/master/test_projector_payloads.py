import asyncio
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from copytradeaster.domain.models import PositionKey, PositionState, PosSide
from copytradeaster.master.projector import MasterDelta, MasterProjector
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
)

BTC_BOTH = PositionKey("BTCUSDT", PosSide.BOTH)
_EV_A = {"s": "BTCUSDT", "c": "coid-1", "S": "BUY", "o": "MARKET", "ot": "MARKET", "q": "0.002"}
_EV_B = {"p": "0", "ap": "0", "sp": "0", "x": "NEW", "X": "NEW", "i": 100, "l": "0", "z": "0"}
_EV_C = {"L": "0", "N": "USDT", "n": "0", "R": False, "wt": "MARK_PRICE", "ps": "BOTH", "rp": "0"}


def order_trade(**o):
    base = {**_EV_A, **_EV_B, **_EV_C, **o}
    return {"e": "ORDER_TRADE_UPDATE", "E": base.get("E", 1000), "T": 999, "o": base}


def _fill(E, qty="0.002", S="BUY", ap="65000", **kw):
    q = kw.pop("q", qty)
    return order_trade(E=E, S=S, x="TRADE", X="FILLED", l=qty, z=qty, ap=ap, L=ap, q=q, **kw)


def stop_ev(E, x, c="ct-stop", i=101, sp="64000", ot="STOP_MARKET", **kw):
    return order_trade(E=E, o=ot, ot=ot, X=x, x=x, c=c, i=i, sp=sp, S="SELL", R=True, **kw)


def account_update(P=None, B=None, E=2000):
    return {
        "e": "ACCOUNT_UPDATE",
        "E": E,
        "T": 1999,
        "a": {"m": "ORDER", "B": B or [], "P": P or []},
    }


def position_payload(symbol="BTCUSDT", pa="0.002", ep="65000", ps="BOTH"):
    return {
        "s": symbol,
        "pa": pa,
        "ep": ep,
        "cr": "0",
        "up": "0",
        "mt": "cross",
        "iw": "0",
        "ps": ps,
    }


def _pos(**ov):
    base = {
        "symbol": "BTCUSDT",
        "position_amt": D("0.002"),
        "entry_price": D("65000"),
        "mark_price": D("65000"),
        "leverage": 5,
        "liquidation_price": D("30000"),
        "position_side": PosSide.BOTH,
    }
    return SimpleNamespace(**{**base, **ov})


def _ord(t, sp, ut=1, **ov):
    base = {
        "symbol": "BTCUSDT",
        "type": t,
        "stop_price": D(sp),
        "reduce_only": True,
        "close_position": False,
        "position_side": PosSide.BOTH,
        "client_order_id": f"ct-{t}",
        "order_id": 7,
        "side": "SELL",
        "working_type": "MARK_PRICE",
        "update_time": ut,
        "orig_qty": D("0.002"),
    }
    return SimpleNamespace(**{**base, **ov})


def _snap_client(
    positions=None,
    orders=None,
    *,
    server_time=2000,
    available=D("500"),
    on_balance=None,
    on_orders=None,
):
    bal = [] if available is None else [SimpleNamespace(asset="USDT", available_balance=available)]
    pos_list = [_pos()] if positions is None else positions
    ord_list = [] if orders is None else orders

    class _Client:
        async def server_time(self):
            return server_time

        async def balance(self, _aid):
            if on_balance is not None:
                await on_balance()
            return bal

        async def position_risk(self, _aid, symbol=None):
            del symbol
            return pos_list

        async def open_orders(self, _aid, symbol=None):
            if on_orders is not None:
                on_orders(symbol)
            return ord_list

    return _Client()


@pytest.fixture
async def deps(db):
    deltas: list[MasterDelta] = []

    async def on_delta(delta: MasterDelta) -> None:
        deltas.append(delta)

    proj = MasterProjector(
        MasterEventRepo(db), CopyTradeRepo(db), OrderLinkRepo(db), SettingsRepo(db), on_delta
    )
    return proj, deltas, db


async def fill_open(deps, E=1000):
    proj, _, _ = deps
    await proj.apply_raw(_fill(E))
    return proj


def _attach_critical(proj: MasterProjector) -> list[str]:
    reasons: list[str] = []

    async def on_critical(reason: str) -> None:
        reasons.append(reason)

    proj._on_critical = on_critical
    return reasons


class TestOrderTradeUpdate:
    async def test_fill_zero_to_qty_opens_trade_and_position(self, deps):
        proj, deltas, db = deps
        await fill_open(deps)
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")
        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None and trade["status"] == "OPEN"
        assert deltas and "BTCUSDT" in deltas[0].changed_symbols

    async def test_fill_to_zero_closes_trade(self, deps):
        proj, _, db = deps
        await fill_open(deps)
        await proj.apply_raw(_fill(1001, "0.002", "SELL", "65500", rp="-1.5"))
        assert proj.state.positions[BTC_BOTH].qty == 0
        assert await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH") is None

    async def test_reopen_same_symbol_new_trade_id(self, deps):
        proj, _, db = deps
        await fill_open(deps)
        await proj.apply_raw(order_trade(E=1001, S="SELL", x="TRADE", l="0.002", ap="65500"))
        await proj.apply_raw(order_trade(E=1002, x="TRADE", l="0.001", ap="65000"))
        first = await db.fetchone("SELECT MIN(trade_id) AS t FROM copy_trades")
        active = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert active["trade_id"] > first["t"]

    async def test_new_conditional_places_stop(self, deps):
        proj, _, _ = deps
        await proj.apply_raw(stop_ev(1003, "NEW", wt="MARK_PRICE"))
        pos = proj.state.positions.get(BTC_BOTH)
        assert pos is not None and pos.stop is not None
        assert pos.stop.client_order_id == "ct-stop" and pos.stop.stop_price == D("64000")

    async def test_cancel_plus_new_replaces_stop(self, deps):
        proj, _, _ = deps
        await proj.apply_raw(stop_ev(1003, "NEW", c="ct-old", i=101, sp="64000"))
        await proj.apply_raw(stop_ev(1004, "NEW", c="ct-new", i=102, sp="64500"))
        pos = proj.state.positions[BTC_BOTH]
        assert pos.stop.client_order_id == "ct-new" and pos.stop.stop_price == D("64500")
        await proj.apply_raw(stop_ev(1005, "CANCELED", c="ct-old", i=101, sp="64000"))
        assert proj.state.positions[BTC_BOTH].stop.client_order_id == "ct-new"

    @pytest.mark.parametrize(
        "ot,slot,x_end,sp",
        [
            pytest.param("STOP_MARKET", "stop", "CANCELED", "64000", id="cancel-stop"),
            pytest.param("STOP_MARKET", "stop", "EXPIRED", "64000", id="expired-stop-bug01"),
            pytest.param(
                "TAKE_PROFIT_MARKET", "take_profit", "EXPIRED", "70000", id="expired-tp-bug01"
            ),
        ],
    )
    async def test_cancel_or_expired_removes_protective(self, deps, ot, slot, x_end, sp):
        proj, deltas, _ = deps
        await proj.apply_raw(stop_ev(1003, "NEW", c="ct-prot", i=101, sp=sp, ot=ot))
        assert getattr(proj.state.positions[BTC_BOTH], slot) is not None
        await proj.apply_raw(stop_ev(1004, x_end, c="ct-prot", i=101, sp=sp, ot=ot))
        assert getattr(proj.state.positions[BTC_BOTH], slot) is None
        assert len(deltas) == 2 and deltas[1].changed_symbols == frozenset({"BTCUSDT"})


class TestDedupAndOrder:
    async def test_duplicate_event_ignored(self, deps):
        proj, _, db = deps
        raw = order_trade(E=1000, x="TRADE", l="0.002", ap="65000")
        await proj.apply_raw(raw)
        await proj.apply_raw(raw)
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM master_events"))["n"] == 1

    async def test_out_of_order_trade_applied_not_dropped(self, deps):
        proj, _, _ = deps
        await proj.apply_raw(order_trade(E=2000, x="TRADE", l="0.002", ap="65000"))
        await proj.apply_raw(order_trade(E=1500, x="TRADE", l="0.002", ap="65000"))
        assert proj.state.positions[BTC_BOTH].qty == D("0.004")

    async def test_out_of_order_non_trade_ignored(self, deps):
        proj, _, _ = deps
        await proj.apply_raw(
            order_trade(E=2000, x="NEW", ot="STOP_MARKET", c="ct-a", i=11, sp="64000")
        )
        await proj.apply_raw(
            order_trade(E=1500, x="NEW", ot="STOP_MARKET", c="ct-b", i=12, sp="63000")
        )
        pos = proj.state.positions.get(BTC_BOTH)
        assert pos is not None and pos.stop is not None and pos.stop.stop_price == D("64000")

    async def test_same_ms_partial_fills_both_applied(self, deps):
        proj, _, _ = deps
        await proj.apply_raw(order_trade(E=3000, x="TRADE", l="0.001", ap="65000", t=1))
        await proj.apply_raw(order_trade(E=3000, x="TRADE", l="0.001", ap="65001", t=2))
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")

    async def test_same_ms_distinct_account_updates_both_applied_dup_deduped(self, deps):
        proj, _, db = deps
        f1 = account_update(B=[{"a": "USDT", "wb": "100.0"}], E=3000)
        f2 = account_update(B=[{"a": "USDT", "wb": "250.5"}], E=3000)
        f2_dup = {
            "a": {"P": [], "B": [{"wb": "250.5", "a": "USDT"}], "m": "ORDER"},
            "T": 1999,
            "E": 3000,
            "e": "ACCOUNT_UPDATE",
        }
        for frame in (f1, f2, f2_dup):
            await proj.apply_raw(frame)
        assert proj.state.available_usdt == D("250.5")
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM master_events"))["n"] == 2

    async def test_same_ms_distinct_config_updates_both_applied_dup_deduped(self, deps):
        proj, _, db = deps
        await proj.apply_raw(order_trade(E=1000, s="BTCUSDT", x="TRADE", l="0.01", ap="65000", t=1))
        await proj.apply_raw(order_trade(E=1001, s="ETHUSDT", x="TRADE", l="0.1", ap="3000", t=2))
        c1 = {"e": "ACCOUNT_CONFIG_UPDATE", "E": 3000, "ac": {"s": "BTCUSDT", "l": 12}}
        c2 = {"e": "ACCOUNT_CONFIG_UPDATE", "E": 3000, "ac": {"s": "ETHUSDT", "l": 7}}
        c2_dup = {"ac": {"l": 7, "s": "ETHUSDT"}, "E": 3000, "e": "ACCOUNT_CONFIG_UPDATE"}
        for frame in (c1, c2, c2_dup):
            await proj.apply_raw(frame)
        assert proj.state.positions[BTC_BOTH].leverage == 12
        assert proj.state.positions[PositionKey("ETHUSDT", PosSide.BOTH)].leverage == 7
        sql = "SELECT COUNT(*) AS n FROM master_events WHERE event_type='ACCOUNT_CONFIG_UPDATE'"
        assert (await db.fetchone(sql))["n"] == 2

    async def test_delayed_trade_after_authoritative_snapshot_is_not_reapplied(self, deps):
        proj, _, _ = deps
        await proj.rebuild_full(_snap_client(), "main")
        await proj.apply_raw(_fill(1000, t=44))
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")

    async def test_frame_received_during_rebuild_keeps_previous_generation(self, deps):
        proj, _, _ = deps
        started, release = asyncio.Event(), asyncio.Event()

        async def _hold():
            started.set()
            await release.wait()

        prev_gen = proj.generation
        rebuild = asyncio.create_task(proj.rebuild_full(_snap_client(on_balance=_hold), "main"))
        await started.wait()
        recv_gen = proj.generation
        assert recv_gen == prev_gen
        release.set()
        await rebuild
        assert proj.generation == prev_gen + 1
        await proj.apply_raw(_fill(3000, t=45), generation=recv_gen)
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")

    async def test_server_cutoff_is_inclusive_when_local_clock_is_behind(self, deps, monkeypatch):
        proj, _, _ = deps
        monkeypatch.setattr("copytradeaster.master.projector.time.time", lambda: 1.0)
        await proj.rebuild_full(_snap_client(), "main")
        await proj.apply_raw(_fill(2000, t=46))
        assert proj.state.positions[BTC_BOTH].qty == D("0.002")
        assert proj.dirty_symbols == frozenset({"BTCUSDT"})


class TestAccountUpdate:
    async def test_balance_applied_positions_informational(self, deps):
        proj, _, _ = deps
        n_before = len(proj.state.positions)
        au = account_update(
            B=[{"a": "USDT", "wb": "1234.5", "cw": "1200", "bc": "0"}],
            P=[position_payload(pa="0.003", ep="64900")],
        )
        await proj.apply_raw(au)
        assert proj.state.available_usdt == D("1234.5") and len(proj.state.positions) == n_before

    async def test_zero_position_au_does_not_close_episode(self, deps):
        proj, _, db = deps
        await fill_open(deps)
        await proj.apply_raw(account_update(P=[position_payload(pa="0")], E=2001))
        trade = await CopyTradeRepo(db).active_trade("BTCUSDT", "BOTH")
        assert trade is not None and trade["status"] == "OPEN"


class TestConfigUpdate:
    async def test_leverage_change(self, deps):
        proj, _, _ = deps
        await fill_open(deps)
        await proj.apply_raw(
            {"e": "ACCOUNT_CONFIG_UPDATE", "E": 3000, "T": 2999, "ac": {"s": "BTCUSDT", "l": 10}}
        )
        assert proj.state.positions[BTC_BOTH].leverage == 10

    async def test_hedge_leverage_change_updates_both_legs_and_requests_rebuild(self, deps):
        proj, _, _ = deps
        reasons = _attach_critical(proj)
        await proj.apply_raw(_fill(1000, "0.002", "BUY", ps="LONG", t=80))
        await proj.apply_raw(_fill(1001, "0.003", "SELL", ps="SHORT", t=81))
        reasons.clear()
        await proj.apply_raw(
            {"e": "ACCOUNT_CONFIG_UPDATE", "E": 3000, "ac": {"s": "BTCUSDT", "l": 10}}
        )
        assert proj.state.positions[PositionKey("BTCUSDT", PosSide.LONG)].leverage == 10
        assert proj.state.positions[PositionKey("BTCUSDT", PosSide.SHORT)].leverage == 10
        assert reasons == ["account-config-update"]

    async def test_position_mode_change_requests_authoritative_rebuild(self, deps):
        proj, _, _ = deps
        reasons = _attach_critical(proj)
        await proj.apply_raw({"e": "ACCOUNT_CONFIG_UPDATE", "E": 3001, "ai": {"d": True}})
        assert reasons == ["account-config-update"]


class TestMarginCall:
    async def test_margin_call_sets_degraded_flag(self, deps):
        proj, _, db = deps
        await proj.apply_raw(
            {"e": "MARGIN_CALL", "E": 4000, "cw": "100", "p": [position_payload(pa="0.002")]}
        )
        flag = await SettingsRepo(db).get_flag("degraded")
        assert flag is not None and flag.startswith("margin_call")

    async def test_margin_call_requests_immediate_authoritative_rebuild(self, deps):
        proj, _, _ = deps
        reasons = _attach_critical(proj)
        await proj.apply_raw({"e": "MARGIN_CALL", "E": 4001, "cw": "100", "p": []})
        assert reasons == ["margin_call"]

    async def test_calculated_autoclose_requests_immediate_rebuild(self, deps):
        proj, _, _ = deps
        reasons = _attach_critical(proj)
        body = {
            "s": "BTCUSDT",
            "c": "autoclose-123",
            "x": "CALCULATED",
            "X": "NEW_ADL",
            "o": "MARKET",
            "ot": "MARKET",
            "ps": "BOTH",
        }
        await proj.apply_raw({"e": "ORDER_TRADE_UPDATE", "E": 4002, "o": body})
        assert reasons == ["position-changing-order:CALCULATED"]


class TestRebuildFull:
    async def test_failed_snapshot_keeps_previous_generation_and_master_dirty(self, deps):
        proj, _, _ = deps
        prev_state, prev_gen = proj.state, proj.generation

        async def _boom():
            raise RuntimeError("snapshot unavailable")

        with pytest.raises(RuntimeError, match="snapshot unavailable"):
            await proj.rebuild_full(_snap_client(on_balance=_boom), "main")
        assert proj.state is prev_state and proj.generation == prev_gen
        assert proj.dirty_symbols == frozenset({"*"})

    async def test_snapshot_backfills_legacy_zero_direction(self, deps):
        proj, _, db = deps
        trade_id = await CopyTradeRepo(db).open_trade("BTCUSDT", "BOTH", None, direction=0)
        await proj.rebuild_full(_snap_client(), "main")
        row = await db.fetchone("SELECT direction FROM copy_trades WHERE trade_id=?", (trade_id,))
        assert int(row["direction"]) == 1

    async def test_rest_snapshot(self, deps):
        proj, _, _ = deps
        req_syms: list[str | None] = []
        pos_dto = _pos(
            mark_price=D("65500"),
            margin_type="isolated",
            isolated_margin=D("12.5"),
            un_realized_profit=D("1"),
        )
        ords = [
            _ord("STOP_MARKET", "64000", 1),
            _ord("TAKE_PROFIT_MARKET", "70000", 2),
            _ord("MARKET", "0", 0),
        ]
        state = await proj.rebuild_full(
            _snap_client([pos_dto], ords, on_orders=req_syms.append), "main"
        )
        assert state.available_usdt == D("500") and req_syms == ["BTCUSDT"]
        pos = state.positions[BTC_BOTH]
        assert pos.qty == D("0.002") and pos.leverage == 5
        assert pos.margin_type == "ISOLATED" and pos.isolated_margin == D("12.5")
        assert pos.stop is not None and pos.stop.stop_price == D("64000")
        assert pos.take_profit is not None and pos.take_profit.stop_price == D("70000")

    async def test_refresh_mark_prices_updates_authoritative_margin_mode(self, deps):
        proj, _, _ = deps
        proj.state.positions[BTC_BOTH] = PositionState(
            BTC_BOTH, D("0.002"), D("65000"), 5, D("65000"), D("30000"), margin_type="CROSSED"
        )
        dto = _pos(
            mark_price=D("65500"),
            leverage=15,
            margin_type=" isolated ",
            isolated_margin=D("8"),
            un_realized_profit=D("0"),
        )

        class _Client:
            async def position_risk(self, account_id, symbol=None):
                assert account_id == "main" and symbol == "BTCUSDT"
                return [dto]

        await proj.refresh_mark_prices(_Client(), "main", {"BTCUSDT"})
        pos = proj.state.positions[BTC_BOTH]
        assert pos.mark_price == D("65500") and pos.leverage == 15
        assert pos.margin_type == "ISOLATED" and pos.isolated_margin == D("8")

    async def test_flat_snapshot_does_not_require_open_order_history(self, deps):
        proj, _, _ = deps
        flat = _pos(position_amt=D(0), entry_price=D(0), liquidation_price=D(0))

        def _forbid(_sym):
            raise AssertionError("flat master must not request order history")

        state = await proj.rebuild_full(_snap_client([flat], on_orders=_forbid), "main")
        assert state.available_usdt == D("500") and state.positions == {}

    async def test_hedge_protection_without_reduce_only_is_recovered(self, deps):
        proj, _, _ = deps
        pos_dto = _pos(mark_price=D("65500"), position_side=PosSide.LONG)
        stop_dto = _ord(
            "STOP_MARKET",
            "64000",
            1,
            reduce_only=False,
            position_side=PosSide.LONG,
            client_order_id="hedge-stop",
        )
        state = await proj.rebuild_full(_snap_client([pos_dto], [stop_dto]), "main")
        pos = state.positions[PositionKey("BTCUSDT", PosSide.LONG)]
        assert pos.stop is not None and pos.stop.client_order_id == "hedge-stop"

    async def test_missing_event_time_after_snapshot_marks_dirty_and_critical(self, deps):
        proj, deltas, _ = deps
        reasons = _attach_critical(proj)
        await proj.rebuild_full(_snap_client([]), "main")
        raw = order_trade(E=0, x="TRADE", l="0.002", ap="65000")
        raw.pop("E", None)
        await proj.apply_raw(raw)
        assert "BTCUSDT" in proj.dirty_symbols
        assert reasons == ["stale-event-after-snapshot"]
        assert deltas == []


class TestHedgeLegFills:
    async def test_long_leg_sell_fill_closes_not_reopens(self, deps):
        proj, _, db = deps
        key = PositionKey("BTCUSDT", PosSide.LONG)
        await proj.apply_raw(_fill(1000, "0.002", "BUY", ps="LONG"))
        assert proj.state.positions[key].qty == D("0.002")
        await proj.apply_raw(
            account_update(E=2000, P=[position_payload(pa="0", ep="65000", ps="LONG")])
        )
        proj._dirty_symbols.clear()
        await proj.apply_raw(_fill(2001, "0.002", "SELL", "65500", q="0", ps="LONG"))
        assert proj.state.positions[key].qty == 0
        assert await CopyTradeRepo(db).active_trade("BTCUSDT", "LONG") is None

    async def test_short_leg_open_and_close(self, deps):
        proj, _, db = deps
        key = PositionKey("BTCUSDT", PosSide.SHORT)
        await proj.apply_raw(_fill(1000, "0.002", "SELL", ps="SHORT"))
        assert proj.state.positions[key].qty == D("-0.002")
        await proj.apply_raw(_fill(2001, "0.002", "BUY", "64800", q="0", ps="SHORT"))
        assert proj.state.positions[key].qty == 0
        assert await CopyTradeRepo(db).active_trade("BTCUSDT", "SHORT") is None


class TestAccountUpdateBeforeTradeRace:
    async def test_au_before_trade_same_timestamp_heals_without_critical_dirty_event(self, deps):
        proj, deltas, _ = deps
        reasons, ts = _attach_critical(proj), 1_795_417_971_665
        base = {
            "E": ts,
            "s": "SOLUSDT",
            "i": 101,
            "c": "soak-open-1",
            "S": "BUY",
            "q": "0.36",
            "ps": "LONG",
        }
        await proj.apply_raw(
            order_trade(**base, x="NEW", X="NEW", l="0", z="0", ap="0", L="0", t=0)
        )
        assert proj.dirty_symbols == frozenset()
        await proj.apply_raw(
            account_update(E=ts, P=[position_payload("SOLUSDT", "0.36", "72.0", "LONG")])
        )
        assert proj.dirty_symbols == frozenset({"SOLUSDT"}) and reasons == []
        await proj.apply_raw(
            order_trade(
                **base, x="TRADE", X="FILLED", l="0.36", z="0.36", ap="72.0", L="72.0", t=9001
            )
        )
        assert reasons == [] and proj.dirty_symbols == frozenset()
        assert proj.state.positions[PositionKey("SOLUSDT", PosSide.LONG)].qty == D("0.36")
        assert len(deltas) == 1 and deltas[0].changed_symbols == frozenset({"SOLUSDT"})

    async def test_au_drift_stays_dirty_fail_closed_when_trade_is_dropped(self, deps):
        proj, deltas, _ = deps
        await proj.apply_raw(
            account_update(E=5_000, P=[position_payload("SOLUSDT", "0.36", "72.0", "LONG")])
        )
        assert proj.dirty_symbols == frozenset({"SOLUSDT"}) and deltas == []
        await proj.rebuild_full(_snap_client([], [], server_time=6_000, available=None), "main")
        assert proj.dirty_symbols == frozenset()
