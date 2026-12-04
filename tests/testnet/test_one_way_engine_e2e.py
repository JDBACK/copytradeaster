"""Signed ONE_WAY, external-close, margin-mode, and HEDGE fixed-protection E2E on testnet."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import ROUND_FLOOR
from decimal import Decimal as D

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
    SymbolFilters,
)
from copytradeaster.master.projector import MasterDelta, MasterProjector, MasterState
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    MasterEventRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)
from copytradeaster.trading.coordinator import Coordinator, FollowerRuntime
from copytradeaster.trading.executor import Executor, resolve_boot_unknowns
from copytradeaster.trading.leverage import LeverageManager
from tests.testnet.support.live_acceptance import flatten, place
from tests.testnet.support.live_matrix import assert_flat, symbol_qty, wait_for

pytestmark = pytest.mark.testnet

SYMBOL, FOLLOWER = "BTCUSDT", "copyc1"
_COND_TYPES = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}


def _snap(value: D, tick: D) -> D:
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


def _make_coordinator(
    db: Database,
    client: AsterClient,
    filters: dict[str, SymbolFilters],
    leverage: LeverageManager,
    basis: SyncBasisRepo | None = None,
) -> Coordinator:
    srepo = SettingsRepo(db)
    executor = Executor(lambda _a: client, CommandRepo(db), OrderLinkRepo(db), {}, settings=srepo)
    return Coordinator(
        [FollowerRuntime(FOLLOWER, client, None)],
        srepo,
        executor,
        CopyTradeRepo(db),
        OrderLinkRepo(db),
        lambda: filters,
        app_flags=srepo,
        symbol_whitelist=[SYMBOL],
        fee_buffer_pct=D("0.001"),
        working_type="MARK_PRICE",
        basis=basis or SyncBasisRepo(db),
        leverage=leverage,
    )


async def _drive(
    client: AsterClient, proj: MasterProjector, coord: Coordinator, scope: set[str] | None = None
) -> int:
    state = await proj.rebuild_full(client, "main")
    kw = {"snapshot_scope": scope} if scope is not None else {}
    return await coord.recompute_follower(
        coord.followers[0], MasterDelta(frozenset({SYMBOL}), state), **kw
    )


async def _conds(client: AsterClient, aid: str = FOLLOWER, prefix: str = "") -> list:
    return [
        o
        for o in await client.open_orders(aid, symbol=SYMBOL)
        if o.type in _COND_TYPES and o.type.startswith(prefix)
    ]


async def _is_protected(client: AsterClient, aid: str = FOLLOWER) -> bool:
    return await symbol_qty(client, aid) > 0 and bool(await _conds(client, aid))


async def _is_flat(client: AsterClient, aid: str = FOLLOWER) -> bool:
    return await symbol_qty(client, aid) == 0


async def _usdt(client: AsterClient, aid: str, default: D = D(0)) -> D:
    return next(
        (b.available_balance for b in await client.balance(aid) if b.asset == "USDT"), default
    )


async def _pos_row(
    client: AsterClient, aid: str, pside: PosSide | None = PosSide.BOTH, *, pos_only: bool = False
):
    rows = await client.position_risk(aid, SYMBOL)
    return next(
        r
        for r in rows
        if (pside is None or r.position_side == pside)
        and (r.position_amt > 0 if pos_only else (r.position_amt != 0 if pside is None else True))
    )


def _master_pos(state: MasterState) -> list:
    return [p for k, p in state.positions.items() if k.symbol == SYMBOL and p.qty != 0]


class _Orders:
    def __init__(self, client: AsterClient):
        self.client = client

    async def mkt(self, aid: str, side: Side, qty: D, coid: str, ro: bool = False):
        req = PlaceOrderRequest(
            SYMBOL,
            side,
            "MARKET",
            qty,
            reduce_only=ro,
            position_side=PosSide.BOTH,
            new_order_resp_type="RESULT",
            new_client_order_id=coid[:36],
        )
        return await place(self.client, aid, req)

    async def cond(
        self, side: Side, qty: D, sp: D, coid: str, kind: str = "STOP_MARKET", aid: str = "main"
    ):
        req = PlaceOrderRequest(
            SYMBOL,
            side,
            kind,
            qty,
            stop_price=sp,
            reduce_only=True,
            position_side=PosSide.BOTH,
            working_type="MARK_PRICE",
            new_order_resp_type="ACK",
            new_client_order_id=coid[:36],
        )
        return await place(self.client, aid, req)


def _master_event(e: int, fields: dict) -> dict:
    o = {"s": SYMBOL, "p": "0", "i": e, "N": "USDT", "n": "0", "wt": "MARK_PRICE", "ps": "BOTH"}
    return {"e": "ORDER_TRADE_UPDATE", "E": e, "T": e, "o": {**o, "rp": "0", **fields}}


def _master_trade(base: int, offset: int, qty: str, price: str, side: str = "BUY") -> dict:
    e = base + offset
    f = {"c": f"m-{e}", "S": side, "o": "MARKET", "q": qty, "ap": price, "sp": "0"}
    return _master_event(
        e, {**f, "x": "TRADE", "X": "FILLED", "l": qty, "z": qty, "L": price, "R": False}
    )


def _master_prot(
    base: int, offset: int, coid: str, otype: str, sp: str, qty: str, side: str = "SELL"
) -> dict:
    f = {"c": coid, "S": side, "o": otype, "ot": otype, "q": qty, "ap": "0", "sp": sp}
    rest = {"x": "NEW", "X": "NEW", "l": "0", "z": "0", "L": "0", "R": True, "cp": False}
    return _master_event(base + offset, {**f, **rest})


async def _apply_hedge_step(
    client: AsterClient,
    coord: Coordinator,
    pside: PosSide,
    sign: D,
    close_side: Side,
    mark: D,
    stop_level: D,
    master_abs: D,
):
    key = PositionKey(SYMBOL, pside)
    stop = ProtectiveOrder(
        f"master-{pside.value}",
        1,
        "STOP",
        close_side,
        stop_level,
        False,
        False,
        "MARK_PRICE",
        orig_qty=master_abs,
    )
    pos = PositionState(
        key, master_abs * sign, mark, 20, mark, D(0), stop=stop, margin_type="CROSSED"
    )
    await coord.on_master_delta(
        MasterDelta(
            frozenset({SYMBOL}), MasterState(available_usdt=D("100000"), positions={key: pos})
        )
    )
    leg = await _pos_row(client, FOLLOWER, pside)
    order = next(
        o
        for o in await client.open_orders(FOLLOWER, SYMBOL)
        if o.type == "STOP" and o.position_side == pside
    )
    return leg, order


@asynccontextmanager
async def _one_way_session(
    client: AsterClient, prefix: str, base: int, *, assert_clean: bool = False
) -> AsyncIterator[None]:
    accounts = ("main", FOLLOWER)
    orig_hedge = {a: await client.get_position_mode(a) for a in accounts}
    try:
        for aid in accounts:
            if orig_hedge[aid]:
                await client.set_position_mode(aid, False)
            await flatten(client, aid, False, f"{prefix}-pre-{aid}-{base}", symbol=SYMBOL)
        yield
    finally:
        for aid in accounts:
            with contextlib.suppress(Exception):
                await flatten(client, aid, False, f"{prefix}-clean-{aid}-{base}", symbol=SYMBOL)
        if assert_clean:
            await assert_flat(client, accounts)
        for aid in accounts:
            if orig_hedge[aid]:
                if assert_clean:
                    await client.set_position_mode(aid, True)
                else:
                    with contextlib.suppress(Exception):
                        await client.set_position_mode(aid, True)


@pytest.fixture
async def stack(tmp_path):
    settings = Settings()
    if "testnet" not in settings.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {settings.rest_base_url!r}")
    async with (
        Database(settings.db_path) as db_main,
        Database(tmp_path / "one-way-engine.sqlite3") as db,
        httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as http,
    ):
        await db_main.migrate()
        creds = SqliteCredentials(db_main, settings.encryption_key_bytes())
        await creds.load()
        if {"main", FOLLOWER} - set(creds.account_ids()):
            pytest.skip("need main + copyc1 imported - run import-wallet first")
        await db.migrate()
        for acc in await db_main.fetchall("SELECT id, role, label, user_address FROM accounts"):
            row = (
                acc["id"],
                acc["role"],
                f"{acc['label']} (isolated)",
                f"{acc['user_address']}-isolated",
            )
            await db.execute_write(
                "INSERT OR IGNORE INTO accounts(id, role, label, user_address) VALUES (?,?,?,?)",
                row,
            )
        limiter = RateLimits(
            settings.weight_limit_per_min,
            settings.orders_limit_per_min,
            settings.orders_limit_per_10s,
        )
        client = AsterClient(
            http, settings.rest_base_url, limiter, creds, creds, NonceStore(db_main)
        )
        filters = (await client.exchange_info(force=True)).tradable_filters()
        lev = LeverageManager(
            client_for=lambda _a: client,
            symbols=[SYMBOL],
            accounts=lambda: [],
            catalog_account="main",
            pacing_s=0.0,
        )
        coord = _make_coordinator(db, client, filters, lev)

        async def on_delta(delta):
            await proj.refresh_mark_prices(client, "main", delta.changed_symbols)
            await coord.on_master_delta(delta)

        proj = MasterProjector(
            MasterEventRepo(db), CopyTradeRepo(db), OrderLinkRepo(db), SettingsRepo(db), on_delta
        )
        srepo = SettingsRepo(db)
        await lev.refresh_catalog()
        await lev.prepare_account(FOLLOWER, [SYMBOL])
        await srepo.set_flags({"allow_new_entries": "true", "emergency_active": "false"})
        await srepo.upsert_policy(RiskPolicy(D("0.01"), 20, D("1")), FOLLOWER)
        yield {
            "settings": settings,
            "db": db,
            "client": client,
            "coordinator": coord,
            "projector": proj,
            "filters": filters,
            "leverage": lev,
        }


async def test_one_way_full_engine_signed_cycle(stack):
    client, proj, coord = stack["client"], stack["projector"], stack["coordinator"]
    filters: SymbolFilters = stack["filters"][SYMBOL]
    tick, step, base, orders = (
        filters.tick_size,
        filters.step_size,
        int(time.time() * 1000),
        _Orders(client),
    )
    run_started = datetime.now(UTC).isoformat()

    async def wait_until(predicate, timeout_s: float, what: str, *, rebuilds: int = 1) -> None:
        for attempt in range(rebuilds + 1):
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if await predicate():
                    return
                await asyncio.sleep(1.0)
            if attempt < rebuilds:
                await _drive(client, proj, coord)
        raise TimeoutError(f"timed out waiting for {what}")

    async with _one_way_session(client, "owe2e", base):
        await asyncio.sleep(0.5)
        assert await _is_flat(client)

        fr_usdt, m_usdt = await _usdt(client, FOLLOWER, D("10")), await _usdt(client, "main")
        m_row = next(
            (p for p in await client.position_risk("main", SYMBOL) if p.symbol == SYMBOL), None
        )
        m_mark = m_row.mark_price if m_row and m_row.mark_price > 0 else D("65000")
        m_lev = int(m_row.leverage) if m_row and int(m_row.leverage) > 0 else 1
        policy = await SettingsRepo(stack["db"]).get_policy(FOLLOWER)
        assert policy is not None
        est_fr = _snap(fr_usdt * policy.risk_percent / D("500"), step)
        desired = max(_snap(est_fr * D("20"), step), step * 5)
        max_aff = _snap(m_usdt * D(m_lev) * D("0.5") / m_mark, step)
        min_shape = max(est_fr + step, step * 5)
        if max_aff < min_shape:
            pytest.skip(
                "master Testnet balance cannot safely shape the mandatory dust scenario "
                f"(safe_qty={max_aff}, required={min_shape})"
            )
        open_qty = min(desired, max_aff)
        await orders.mkt("main", Side.BUY, open_qty, f"owe2e-open-{base}")
        master_qty = await symbol_qty(client, "main")
        assert master_qty > 0
        entry = (await _pos_row(client, "main", None)).entry_price
        await proj.apply_raw(_master_trade(base, 1, str(master_qty), str(entry)))

        stop_a = _snap(entry - D("500"), tick)
        await orders.cond(Side.SELL, master_qty, stop_a, f"owe2e-sla-{base}")
        await proj.apply_raw(
            _master_prot(base, 2, f"m-sla-{base}", "STOP_MARKET", str(stop_a), str(master_qty))
        )
        await wait_until(lambda: _is_protected(client), 45, "follower entry", rebuilds=2)

        prot = await _conds(client)
        assert all(o.reduce_only and o.position_side == PosSide.BOTH for o in prot), prot
        old_stop = next(o.stop_price for o in prot if o.type.startswith("STOP"))
        assert abs(await symbol_qty(client, FOLLOWER)) >= filters.min_qty

        stop_b = _snap(entry - D("800"), tick)
        await orders.cond(Side.SELL, master_qty, stop_b, f"owe2e-slb-{base}")
        await proj.apply_raw(
            _master_prot(base, 3, f"m-slb-{base}", "STOP_MARKET", str(stop_b), str(master_qty))
        )

        async def stop_replaced() -> bool:
            stops = await _conds(client, FOLLOWER, "STOP")
            return len(stops) == 1 and stops[0].stop_price == stop_b

        await wait_until(stop_replaced, 45, "follower stop replacement", rebuilds=2)

        part = _snap(master_qty * D("0.5"), step)
        await orders.mkt("main", Side.SELL, part, f"owe2e-part-{base}", ro=True)
        master_left = await symbol_qty(client, "main")
        qty_before = abs(await symbol_qty(client, FOLLOWER))
        await proj.apply_raw(_master_trade(base, 4, str(part), str(entry), side="SELL"))
        expected_target = (qty_before * abs(master_left) / master_qty).quantize(
            step, rounding=ROUND_FLOOR
        )

        async def reduced() -> bool:
            return abs(await symbol_qty(client, FOLLOWER)) == expected_target

        await wait_until(reduced, 45, "follower partial reduction", rebuilds=2)

        assert expected_target > 0, "phase-3 reduction must leave a non-dust leg"
        dust_left = step
        assert dust_left < abs(master_left) < open_qty, (open_qty, master_left, step)
        await orders.mkt(
            "main", Side.SELL, abs(master_left) - dust_left, f"owe2e-dust-{base}", ro=True
        )
        master_left = _master_pos(await proj.rebuild_full(client, "main"))[0].qty
        assert abs(master_left - dust_left) < step, (master_left, dust_left)

        await wait_until(lambda: _is_flat(client), 45, "dust-target intentional flat", rebuilds=1)
        for _ in range(2):
            await proj.rebuild_full(client, "main")
            await asyncio.sleep(1.0)
            assert await _is_flat(client), "intentional flat must survive reconciliation"
        assert not await _conds(client)

        try:
            await orders.mkt("main", Side.SELL, dust_left * 2, f"owe2e-flip-{base}")
        except AsterError as exc:
            pytest.fail(f"flip order rejected: {exc}")
        flipped = _master_pos(await proj.rebuild_full(client, "main"))
        assert len(flipped) == 1 and flipped[0].qty < 0, f"master did not actually flip: {flipped}"
        mark_now = flipped[0].mark_price or entry

        short_stop_lvl = _snap(mark_now + D("400"), tick)
        await orders.cond(Side.BUY, abs(flipped[0].qty), short_stop_lvl, f"owe2e-ss-{base}")
        mpos = _master_pos(await proj.rebuild_full(client, "main"))[0]
        await proj.apply_raw(
            _master_prot(
                base, 46, f"m-ss-{base}", "STOP_MARKET", str(short_stop_lvl), str(abs(mpos.qty))
            )
        )

        async def flipped_short() -> bool:
            return await symbol_qty(client, FOLLOWER) < 0

        await wait_until(flipped_short, 60, "follower SHORT after flip", rebuilds=2)
        short_stop = await _conds(client, FOLLOWER, "STOP")
        assert len(short_stop) == 1 and short_stop[0].stop_price == short_stop_lvl

        m_short = await symbol_qty(client, "main") < 0
        tp_side = Side.BUY if m_short else Side.SELL
        tp_lvl = _snap(
            (mark_now if m_short else entry) + (D("-900") if m_short else D("900")), tick
        )
        tp_qty = abs(await symbol_qty(client, "main"))
        await orders.cond(tp_side, tp_qty, tp_lvl, f"owe2e-tp-{base}", "TAKE_PROFIT_MARKET")
        await proj.apply_raw(
            _master_prot(
                base,
                5,
                f"m-tp-{base}",
                "TAKE_PROFIT_MARKET",
                str(tp_lvl),
                str(tp_qty),
                tp_side.value,
            )
        )

        async def tp_placed() -> bool:
            tps = await _conds(client, FOLLOWER, "TAKE_PROFIT")
            return len(tps) == 1 and tps[0].stop_price == tp_lvl

        await wait_until(tp_placed, 45, "follower TP placement", rebuilds=2)

        await orders.mkt("main", tp_side, tp_qty, f"owe2e-close-{base}", ro=True)
        await proj.apply_raw(_master_trade(base, 6, str(tp_qty), str(entry), tp_side.value))

        async def both_flat() -> bool:
            return (
                await _is_flat(client, "main")
                and await _is_flat(client)
                and not await _conds(client)
            )

        await wait_until(both_flat, 60, "master+follower flat without orders", rebuilds=2)
        assert await client.open_orders(FOLLOWER) == []

        rows = await CommandRepo(stack["db"]).recent(10_000)
        own = [
            r for r in rows if r["account_id"] == FOLLOWER and str(r["created_at"]) >= run_started
        ]
        assert own, "engine must have issued commands for the follower"
        statuses = {str(r["status"]) for r in own}
        assert not (statuses & {"FAILED", "UNKNOWN", "BLOCKED"}), statuses
        for row in own:
            payload = json.loads(str(row["payload"]))
            if str(row["kind"]) == "MARKET_CLOSE":
                assert payload.get("reduceOnly") == "true" and "positionSide" not in payload
            if str(row["kind"]) in ("PLACE_STOP", "PLACE_TP"):
                assert payload.get("closePosition") == "true"
                assert not ({"quantity", "reduceOnly", "positionSide"} & payload.keys())
        kinds = {str(r["kind"]) for r in own}
        assert {"MARKET_OPEN", "PLACE_STOP", "MARKET_CLOSE", "PLACE_TP"} <= kinds, kinds
        assert old_stop > 0


async def test_external_follower_close_stays_flat_until_next_master_episode(stack):
    client, proj, coord = stack["client"], stack["projector"], stack["coordinator"]
    filters: SymbolFilters = stack["filters"][SYMBOL]
    db, base, orders = stack["db"], int(time.time() * 1000), _Orders(client)

    async def drive(active: Coordinator = coord) -> int:
        return await _drive(client, proj, active, {SYMBOL})

    async def wait_driven(predicate, what: str, *, active: Coordinator = coord) -> None:
        async def step() -> bool:
            if await predicate():
                return True
            await drive(active)
            return False

        await wait_for(step, 60.0, what, interval=1.0)

    async def open_master_with_stop(open_qty: D, tag: str) -> None:
        await orders.mkt("main", Side.BUY, open_qty, f"ext-m-{tag}-{base}")
        mpos = await _pos_row(client, "main", pos_only=True)
        stop = _snap(
            mpos.entry_price - max(mpos.entry_price * D("0.01"), filters.tick_size * 10),
            filters.tick_size,
        )
        await orders.cond(Side.SELL, mpos.position_amt, stop, f"ext-m-stop-{tag}-{base}")

    async with _one_way_session(client, "ext", base, assert_clean=True):
        m_flat = await _pos_row(client, "main")
        mark = m_flat.mark_price
        open_qty = max(
            filters.min_qty,
            _snap(filters.min_notional / mark + filters.step_size, filters.step_size),
            filters.step_size,
        )
        affordable = _snap(
            await _usdt(client, "main") * D(max(m_flat.leverage, 1)) * D("0.25") / mark,
            filters.step_size,
        )
        if affordable < open_qty:
            pytest.skip(
                "master Testnet balance cannot safely fund external-close scenario "
                f"(safe_qty={affordable}, required={open_qty})"
            )

        await open_master_with_stop(open_qty, "open")
        await drive()
        await wait_driven(lambda: _is_protected(client), "initial follower entry")
        trade = await CopyTradeRepo(db).active_trade(SYMBOL, PosSide.BOTH.value)
        assert trade is not None
        first_id = int(trade["trade_id"])
        opens_sql = (
            "SELECT COUNT(*) AS n FROM execution_commands"
            " WHERE account_id=? AND trade_id=? AND kind='MARKET_OPEN'"
        )
        opens_before = await db.fetchone(opens_sql, (FOLLOWER, first_id))
        assert opens_before is not None and int(opens_before["n"]) >= 1

        follower_qty = abs(await symbol_qty(client, FOLLOWER))
        await orders.mkt(FOLLOWER, Side.SELL, follower_qty, f"ext-user-close-{base}", ro=True)
        await wait_driven(lambda: _is_flat(client), "manual follower flat")
        await drive()
        assert await _is_flat(client) and not await _conds(client)

        for _ in range(3):
            await drive()
            await asyncio.sleep(1)
            assert await _is_flat(client)
        basis = SyncBasisRepo(db)
        blocked = await basis.get(FOLLOWER, SYMBOL, PosSide.BOTH.value)
        assert blocked is not None and int(blocked["episode_trade_id"]) == first_id
        assert int(blocked["external_close_blocked"]) == 1
        opens_after = await db.fetchone(opens_sql, (FOLLOWER, first_id))
        assert opens_after is not None and int(opens_after["n"]) == int(opens_before["n"])

        await orders.mkt(FOLLOWER, Side.BUY, follower_qty, f"ext-user-reopen-{base}")
        assert await symbol_qty(client, FOLLOWER) > 0
        await drive()
        await wait_driven(lambda: _is_flat(client), "manual follower reopen re-flattened")
        assert not await _conds(client)
        close_proof = await db.fetchone(
            "SELECT executed_qty FROM execution_commands"
            " WHERE account_id=? AND trade_id=? AND kind='MARKET_CLOSE'"
            " AND status='CONFIRMED' ORDER BY rowid DESC LIMIT 1",
            (FOLLOWER, first_id),
        )
        assert close_proof is not None and D(str(close_proof["executed_qty"])) >= follower_qty

        restarted = _make_coordinator(db, client, stack["filters"], stack["leverage"], basis)
        await drive(restarted)
        assert await _is_flat(client)

        for order in await client.open_orders("main", symbol=SYMBOL):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=order.client_order_id)
        old_m_qty = abs(await symbol_qty(client, "main"))
        await orders.mkt("main", Side.SELL, old_m_qty, f"ext-m-close-{base}", ro=True)
        await drive(restarted)
        assert await CopyTradeRepo(db).active_trade(SYMBOL, PosSide.BOTH.value) is None

        await open_master_with_stop(open_qty, "reopen")
        await drive(restarted)

        async def reentered() -> bool:
            return await symbol_qty(client, FOLLOWER) > 0

        await wait_driven(reentered, "new-episode follower entry", active=restarted)
        second = await CopyTradeRepo(db).active_trade(SYMBOL, PosSide.BOTH.value)
        assert second is not None and int(second["trade_id"]) != first_id


async def test_margin_mode_mirrors_master_and_isolated_collateral_is_double_stop_risk(stack):
    client, proj, coord = stack["client"], stack["projector"], stack["coordinator"]
    db, filters = stack["db"], stack["filters"][SYMBOL]
    base, orders, accounts = int(time.time() * 1000), _Orders(client), ("main", FOLLOWER)
    orig_hedge = {a: await client.get_position_mode(a) for a in accounts}
    orig_margin: dict[str, str] = {}
    for acc in accounts:
        modes = {str(p.margin_type).upper() for p in await client.position_risk(acc, SYMBOL)}
        if len(modes) != 1:
            pytest.fail(f"inconsistent initial margin types for {acc}: {modes}")
        orig_margin[acc] = next(iter(modes))
    orig_multi = {a: await client.get_multi_assets_mode(a) for a in accounts}

    async def drive() -> None:
        await _drive(client, proj, coord, {SYMBOL})

    try:
        for acc in accounts:
            await flatten(client, acc, orig_hedge[acc], f"mode-pre-{acc}-{base}", symbol=SYMBOL)
            if orig_hedge[acc]:
                await client.set_position_mode(acc, False)
            assert not any(p.position_amt != 0 for p in await client.position_risk(acc))
            assert not await client.open_orders(acc)
            if orig_multi[acc]:
                await client.set_multi_assets_mode(acc, False)
                assert not await client.get_multi_assets_mode(acc)

        for idx, desired in enumerate(("ISOLATED", "CROSSED")):
            opposite = "CROSSED" if desired == "ISOLATED" else "ISOLATED"
            for acc, mode in (("main", desired), (FOLLOWER, opposite)):
                await client.set_margin_type(acc, SYMBOL, mode)
                obs = (await _pos_row(client, acc)).margin_type.upper()
                assert obs in ({"CROSS", "CROSSED"} if mode == "CROSSED" else {mode})

            m_flat = await _pos_row(client, "main")
            mark = m_flat.mark_price
            open_qty = max(
                filters.min_qty,
                _snap(filters.min_notional / mark + filters.step_size, filters.step_size),
            )
            assert open_qty * mark / D(max(m_flat.leverage, 1)) < await _usdt(client, "main") * D(
                "0.25"
            )
            await orders.mkt("main", Side.BUY, open_qty, f"mode-m-open-{base}-{idx}")
            m_pos = await _pos_row(client, "main", pos_only=True)
            stop = _snap(m_pos.entry_price * D("0.97"), filters.tick_size)
            assert stop < m_pos.mark_price
            await orders.cond(Side.SELL, m_pos.position_amt, stop, f"mode-m-stop-{base}-{idx}")

            async def opened() -> bool:
                await drive()
                return await _is_protected(client)

            try:
                await wait_for(opened, 90.0, f"open/protect in {desired} mode", interval=1.0)
            except TimeoutError:
                pytest.fail(f"real follower did not open/protect in {desired} mode")

            f_pos = await _pos_row(client, FOLLOWER, pos_only=True)
            assert f_pos.margin_type.upper() in (
                {"CROSS", "CROSSED"} if desired == "CROSSED" else {"ISOLATED"}
            )
            assert f_pos.liquidation_price < stop * D("0.995")
            if desired == "ISOLATED":
                assert f_pos.isolated_margin is not None
                loss = f_pos.position_amt * abs(f_pos.entry_price - stop) * D("1.001")
                assert f_pos.isolated_margin >= D(2) * loss
                cap = int(f_pos.entry_price // (D(2) * abs(f_pos.entry_price - stop) * D("1.001")))
                assert f_pos.leverage <= cap
                print(
                    f"LIVE {desired}: leverage={f_pos.leverage} "
                    f"isolatedMargin={f_pos.isolated_margin} required={D(2) * loss} "
                    f"liquidationPrice={f_pos.liquidation_price} stop={stop}"
                )
            else:
                print(
                    f"LIVE {desired}: leverage={f_pos.leverage} "
                    f"liquidationPrice={f_pos.liquidation_price} stop={stop}"
                )

            journal = await db.fetchall(
                "SELECT rowid, command_key, kind, status FROM execution_commands"
                " WHERE account_id=? ORDER BY rowid",
                (FOLLOWER,),
            )
            kinds = [str(r["kind"]) for r in journal]
            assert kinds.count("SET_MARGIN_TYPE") == idx + 1, kinds
            mode_ids = [int(r["rowid"]) for r in journal if r["kind"] == "SET_MARGIN_TYPE"]
            open_ids = [int(r["rowid"]) for r in journal if r["kind"] == "MARKET_OPEN"]
            assert len(open_ids) == idx + 1 and mode_ids[-1] < open_ids[-1]
            assert all(str(r["status"]) == "CONFIRMED" for r in journal)

            latest = next(r for r in reversed(journal) if r["kind"] == "SET_MARGIN_TYPE")
            await CommandRepo(db).set_status(str(latest["command_key"]), "UNKNOWN")
            res = await resolve_boot_unknowns(
                lambda _a: client, CommandRepo(db), only_account=FOLLOWER
            )
            assert res.confirmed == 1 and res.unresolved == 0
            for _ in range(2):
                await drive()
            repeated = await db.fetchall(
                "SELECT kind FROM execution_commands WHERE account_id=? ORDER BY rowid", (FOLLOWER,)
            )
            assert [str(r["kind"]) for r in repeated] == kinds
            assert await symbol_qty(client, FOLLOWER) == f_pos.position_amt

            for acc, tag in (
                ("main", f"mode-m-end-{base}-{idx}"),
                (FOLLOWER, f"mode-f-end-{base}-{idx}"),
            ):
                await flatten(client, acc, False, tag, symbol=SYMBOL)
                await drive()
            await assert_flat(client, accounts)
    finally:
        for acc in accounts:
            with contextlib.suppress(Exception):
                await flatten(client, acc, False, f"mode-final-{acc}-{base}", symbol=SYMBOL)
            await assert_flat(client, [acc])
            old = orig_margin[acc].upper()
            await client.set_margin_type(acc, SYMBOL, "CROSSED" if old == "CROSS" else old)
            if orig_multi[acc]:
                assert not any(p.position_amt != 0 for p in await client.position_risk(acc))
                assert not await client.open_orders(acc)
                await client.set_multi_assets_mode(acc, True)
                assert await client.get_multi_assets_mode(acc)
            if orig_hedge[acc]:
                await client.set_position_mode(acc, True)


async def test_hedge_fixed_protection_resizes_long_and_short(stack):
    client, coord = stack["client"], stack["coordinator"]
    filters: SymbolFilters = stack["filters"][SYMBOL]
    trades, test_trade_ids = CopyTradeRepo(stack["db"]), []
    await SettingsRepo(stack["db"]).upsert_policy(RiskPolicy(D("0.05"), 20, D("1")), FOLLOWER)
    orig_hedge = await client.get_position_mode(FOLLOWER)
    await flatten(client, FOLLOWER, orig_hedge, f"hedge-pre-{int(time.time())}", symbol=SYMBOL)
    if not orig_hedge:
        await client.set_position_mode(FOLLOWER, True)

    try:
        for pside, sign, close_side in (
            (PosSide.LONG, D(1), Side.SELL),
            (PosSide.SHORT, D(-1), Side.BUY),
        ):
            await flatten(
                client, FOLLOWER, True, f"hedge-leg-{pside.value}-{int(time.time())}", symbol=SYMBOL
            )
            if (active := await trades.active_trade(SYMBOL, pside.value)) is not None:
                await trades.close_trade(int(active["trade_id"]))
            test_trade_ids.append(
                await trades.open_trade(SYMBOL, pside.value, None, direction=int(sign))
            )
            await SyncBasisRepo(stack["db"]).bump_revision(
                FOLLOWER, SYMBOL, pside.value, f"signed-hedge-seed-{time.time_ns()}"
            )
            mark = (await _pos_row(client, FOLLOWER, pside)).mark_price
            stop_lvl = _snap(mark - D("1000") if sign > 0 else mark + D("1000"), filters.tick_size)
            args = (client, coord, pside, sign, close_side, mark, stop_lvl)

            p1, s1 = await _apply_hedge_step(*args, D(1))
            assert p1.position_amt * sign > 0
            a1 = abs(p1.position_amt)
            assert s1.orig_qty == a1 and s1.working_type == "MARK_PRICE"

            p2, s2 = await _apply_hedge_step(*args, D("0.5"))
            a2 = abs(p2.position_amt)
            assert D(0) < a2 < a1 and s2.orig_qty == a2 and s2.stop_price == stop_lvl

            p3, s3 = await _apply_hedge_step(*args, D(1))
            a3 = abs(p3.position_amt)
            assert a3 > a2 and s3.orig_qty == a3 and s3.stop_price == stop_lvl
            assert s3.client_order_id != s2.client_order_id
    finally:
        await flatten(client, FOLLOWER, True, f"hedge-clean-{int(time.time())}", symbol=SYMBOL)
        for trade_id in test_trade_ids:
            await trades.close_trade(trade_id)
        if not orig_hedge:
            await client.set_position_mode(FOLLOWER, False)
