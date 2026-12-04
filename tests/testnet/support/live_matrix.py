"""Shared scratch-DB, polling, trading, and hard-audit harness for pre-mainnet live matrices."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.storage.database import Database

SYMBOL, QTY, PROD_DB = "BTCUSDT", D("0.002"), Path("data/copytrade.sqlite3")
SEED_TABLES = ("accounts", "credentials", "copy_settings", "agent_validations")


@dataclass(slots=True)
class LiveMatrixSession:
    settings: Settings
    followers: list[str]
    accounts: list[str]
    app: App
    audit: AsterClient
    audit_http: httpx.AsyncClient


def _req(
    sym: str, side: Side, kind: str, qty: D, pos_side: PosSide, coid: str, **kw: Any
) -> PlaceOrderRequest:
    return PlaceOrderRequest(
        sym, side, kind, qty, position_side=pos_side, new_client_order_id=coid[:36], **kw
    )


def settings_for(tmp_path: Path, name: str, **ov: Any) -> Settings:
    cfg = Settings(db_path=tmp_path / f"{name}.sqlite3", log_path=tmp_path / f"{name}.log", **ov)
    if "testnet" not in cfg.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {cfg.rest_base_url!r}")
    if cfg.dry_run:
        pytest.fail("live matrix refuses to run in dry_run: orders would be fake")
    return cfg


def copy_table(src: sqlite3.Connection, dst: sqlite3.Connection, table: str) -> int:
    q = "SELECT name FROM sqlite_master WHERE type='table'"
    if table not in {r[0] for r in src.execute(q)} or table not in {r[0] for r in dst.execute(q)}:
        return 0
    dst_cols = {r[1] for r in dst.execute(f"PRAGMA table_info({table})")}
    cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})") if r[1] in dst_cols]
    if not cols:
        return 0
    names, marks = ", ".join(f'"{c}"' for c in cols), ", ".join("?" for _ in cols)
    rows = src.execute(f"SELECT {names} FROM {table}").fetchall()
    if rows:
        dst.executemany(f'INSERT OR REPLACE INTO "{table}" ({names}) VALUES ({marks})', rows)
        dst.commit()
    return len(rows)


def seed_scratch(
    db_path: Path,
    max_followers: int = 2,
    *,
    prod_db: Path = PROD_DB,
    tables: tuple[str, ...] = SEED_TABLES,
) -> list[str]:
    if not prod_db.exists():
        pytest.skip(f"production DB {prod_db} is required to seed live credentials")
    with (
        contextlib.closing(sqlite3.connect(f"file:{prod_db}?mode=ro", uri=True)) as src,
        contextlib.closing(sqlite3.connect(db_path)) as dst,
    ):
        for table in tables:
            copy_table(src, dst, table)
        cols = {r[1] for r in dst.execute("PRAGMA table_info(accounts)")}
        mode = "AND COALESCE(execution_mode, 'REAL')='REAL'" if "execution_mode" in cols else ""
        sql = f"SELECT id FROM accounts WHERE role='follower' AND enabled=1 {mode} ORDER BY id"
        keep = [str(r[0]) for r in dst.execute(sql).fetchall()[:max_followers]]
        if not keep:
            pytest.skip("at least one imported REAL follower is required")
        marks = ",".join("?" for _ in ("main", *keep))
        dst.execute(f"UPDATE accounts SET enabled=0 WHERE id NOT IN ({marks})", ("main", *keep))
        dst.commit()
        return keep


async def prepare_scratch(
    tmp_path: Path, name: str, max_followers: int = 2, *, prod_db: Path = PROD_DB, **ov: Any
) -> tuple[Settings, list[str]]:
    cfg = settings_for(tmp_path, name, **ov)
    async with Database(cfg.db_path) as seed_db:
        await seed_db.migrate()
    return cfg, seed_scratch(Path(str(cfg.db_path)), max_followers, prod_db=prod_db)


async def wait_for(
    pred: Callable[[], Awaitable[bool]], timeout: float, what: str, interval: float = 1.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return
        await asyncio.sleep(interval)
    raise TimeoutError(f"timed out waiting for {what}")


async def wait_stable(
    check: Callable[[], Awaitable[tuple[bool, str]]],
    *,
    polls: int = 3,
    interval: float = 1.5,
    timeout: float = 90.0,
    what: str,
) -> None:
    deadline, stable, last = time.monotonic() + timeout, 0, ""
    while time.monotonic() < deadline:
        ok, detail = await check()
        stable, last = (stable + 1, last) if ok else (0, detail)
        if stable >= polls:
            return
        await asyncio.sleep(interval)
    raise TimeoutError(f"timed out waiting for stable {what}; last failing: {last}")


async def ready_flag(app: App) -> bool:
    return await app.settings.get_flag("ready") == "true"


async def position_side(client: AsterClient, account_id: str = "main") -> PosSide:
    return PosSide.LONG if await client.get_position_mode(account_id) else PosSide.BOTH


async def symbol_qty(client: AsterClient, account_id: str, symbol: str = SYMBOL) -> D:
    pos = await client.position_risk(account_id, symbol)
    return sum((p.position_amt for p in pos if p.symbol == symbol), D("0"))


async def leg_qty(client: AsterClient, account_id: str, leg: PosSide, symbol: str = SYMBOL) -> D:
    pos = await client.position_risk(account_id, symbol)
    return next(
        (p.position_amt for p in pos if p.symbol == symbol and p.position_side == leg), D(0)
    )


async def follower_stops(
    client: AsterClient, account_id: str, *, symbol: str = SYMBOL, leg: PosSide | None = None
) -> list[Any]:
    orders = await client.open_orders(account_id, symbol)
    return [
        o
        for o in orders
        if o.client_order_id.startswith("ct")
        and o.type.startswith("STOP")
        and (leg is None or o.position_side == leg)
    ]


async def open_master_leg(
    client: AsterClient,
    leg: PosSide,
    qty: D,
    tag: str,
    *,
    symbol: str = SYMBOL,
    stop_distance: D = D("1200"),
) -> dict[str, Any]:
    stamp, is_short = time.time_ns(), leg == PosSide.SHORT
    es, ss = (Side.SELL, Side.BUY) if is_short else (Side.BUY, Side.SELL)
    req = _req(symbol, es, "MARKET", qty, leg, f"{tag}-open-{stamp}", new_order_resp_type="RESULT")
    await client.place_order("main", req)
    risk = await client.position_risk("main", symbol)
    pos = next(
        p for p in risk if p.position_amt != 0 and (leg == PosSide.BOTH or p.position_side == leg)
    )
    lvl = (pos.entry_price + (stop_distance if is_short else -stop_distance)).quantize(D("0.1"))
    sq = abs(pos.position_amt) if leg != PosSide.BOTH else qty
    kw = {"stop_price": lvl, "reduce_only": leg == PosSide.BOTH, "working_type": "MARK_PRICE"}
    stop = await client.place_order(
        "main", _req(symbol, ss, "STOP_MARKET", sq, leg, f"{tag}-stop-{stamp}", **kw)
    )
    return {"position_side": leg, "stop_coid": stop.client_order_id, "stop_price": lvl}


async def open_master_long(
    client: AsterClient, pos_side: PosSide, tag: str, **kw: Any
) -> dict[str, Any]:
    return await open_master_leg(client, pos_side, kw.pop("qty", QTY), tag, **kw)


async def close_master_long(
    client: AsterClient, pos_side: PosSide, tag: str, *, symbol: str = SYMBOL
) -> None:
    if (qty := abs(await symbol_qty(client, "main", symbol))) == 0:
        return
    kw = {"reduce_only": pos_side == PosSide.BOTH, "new_order_resp_type": "RESULT"}
    coid = f"{tag}-close-{time.time_ns()}"
    await client.place_order("main", _req(symbol, Side.SELL, "MARKET", qty, pos_side, coid, **kw))


async def flatten_account(client: AsterClient, account_id: str, *, symbol: str = SYMBOL) -> None:
    for order in await client.open_orders(account_id, symbol):
        with contextlib.suppress(Exception):
            await client.cancel_order(
                account_id, symbol, orig_client_order_id=order.client_order_id
            )
    for pos in await client.position_risk(account_id, symbol):
        if pos.symbol == symbol and pos.position_amt != 0:
            side = Side.SELL if pos.position_amt > 0 else Side.BUY
            kw = {"reduce_only": pos.position_side.value == "BOTH", "new_order_resp_type": "RESULT"}
            coid = f"pm-flat-{account_id}-{time.time_ns()}"
            req = _req(symbol, side, "MARKET", abs(pos.position_amt), pos.position_side, coid, **kw)
            with contextlib.suppress(Exception):
                await client.place_order(account_id, req)


async def assert_flat(
    client: AsterClient, account_ids: Sequence[str], *, symbol: str = SYMBOL
) -> None:
    """Hard independent signed audit: every account must be flat with zero open orders."""
    for aid in account_ids:
        pos = await client.position_risk(aid, symbol)
        nz = [p for p in pos if p.symbol == symbol and p.position_amt != 0]
        assert not nz, f"{aid} not flat: {[(str(p.position_side), p.position_amt) for p in nz]}"
        orders = await client.open_orders(aid, symbol)
        assert not orders, (
            f"{aid} has leftover orders: {[(o.client_order_id, o.type) for o in orders]}"
        )


def audit_client(app: App, http: httpx.AsyncClient) -> AsterClient:
    """Separate HTTP transport sharing credential/nonce sequencing to prevent nonce reuse."""
    c = app.credentials
    return AsterClient(http, app.cfg.rest_base_url, app.limiter, c, c, app.nonces, dry_run=False)


async def flatten_audit_stop(
    app: App,
    audit: AsterClient,
    audit_http: httpx.AsyncClient,
    account_ids: Sequence[str],
    *,
    symbol: str = SYMBOL,
) -> None:
    """Best-effort flatten followed by hard signed flat audit and teardown."""
    with contextlib.suppress(Exception):
        for aid in account_ids:
            await flatten_account(app.master_client, aid, symbol=symbol)
    try:
        await assert_flat(audit, account_ids, symbol=symbol)
    finally:
        with contextlib.suppress(Exception):
            await app.stop()
        with contextlib.suppress(Exception):
            await audit_http.aclose()


async def start_app(settings: Settings) -> App:
    app = App(settings)
    await app.start()
    assert app._ready and app._stream_connect_count >= 1 and await ready_flag(app)
    return app


async def wait_followers_protected(
    app: App, followers: Sequence[str], *, symbol: str = SYMBOL, timeout: float = 120.0
) -> None:
    async def protected() -> bool:
        for aid in followers:
            if await symbol_qty(app.master_client, aid, symbol) == 0:
                return False
            if len(await follower_stops(app.master_client, aid, symbol=symbol)) != 1:
                return False
        return True

    await wait_for(protected, timeout, "followers open and protected")


@asynccontextmanager
async def live_matrix_session(
    tmp_path: Path,
    name: str,
    *,
    max_followers: int = 2,
    symbol: str = SYMBOL,
    start: bool = True,
    **ov: Any,
) -> AsyncIterator[LiveMatrixSession]:
    """Provision scratch DB, start App, open audit client, and enforce hard flat audit on exit."""
    cfg, followers = await prepare_scratch(tmp_path, name, max_followers, **ov)
    app = await start_app(cfg) if start else App(cfg)
    audit_http = httpx.AsyncClient(timeout=15.0)
    audit, accounts = audit_client(app, audit_http), ["main", *followers]
    try:
        yield LiveMatrixSession(cfg, followers, accounts, app, audit, audit_http)
    finally:
        await flatten_audit_stop(app, audit, audit_http, accounts, symbol=symbol)
