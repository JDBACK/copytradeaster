"""Shared live acceptance helpers: SQLite backup, order recovery, polling, and Mini App stack."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from copytradeaster.app import App
from copytradeaster.application.adapters import AppStage2RuntimeAdapter, build_stage2_composition
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.requests import is_unknown_outcome as _is_unk
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import RiskPolicy, Side
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import SettingsRepo, SyncBasisRepo, TelegramUserRepo
from tests.testnet.support.app_live import arm_manual_master_admission

SYMBOL, TEST_USER_ID = "BTCUSDT", 900000001
DEFAULT_POLICY = RiskPolicy(D("0.01"), 20, D("1"))
_S_A = {"name": "live-acceptance", "follower": "copyc1", "symbol": SYMBOL}
_S_B = {"telegram_user_id": TEST_USER_ID, "composition": "service", "policy": DEFAULT_POLICY}
_F_K = ["require_bot_token", "require_existing_owner", "clear_journal", "with_notifier"]
_T_K = ["clear_basis", "arm_admission", "dev_unsigned"]
_STACK_OPTS: dict[str, Any] = {**_S_A, **_S_B, **dict.fromkeys(_F_K, False)}
_STACK_OPTS |= dict.fromkeys(_T_K, True)


def copy_sqlite(src: Path, dst: Path) -> None:
    os.close(os.open(dst, os.O_CREAT | os.O_WRONLY, 0o600))
    os.chmod(dst, 0o600)
    s, d = sqlite3.connect(f"file:{src}?mode=ro", uri=True), sqlite3.connect(dst)
    with contextlib.closing(s), contextlib.closing(d):
        s.backup(d)


def unknown_outcome(exc: Exception) -> bool:
    return isinstance(exc, TimeoutError) or (isinstance(exc, AsterError) and _is_unk(exc))


async def place(client: AsterClient, aid: str, req: PlaceOrderRequest, *, retries: int = 3) -> Any:
    """Submit signed order with query-before-retry recovery on unknown outcome."""
    for n in range(retries):
        try:
            return await client.place_order(aid, req)
        except Exception as exc:
            if not unknown_outcome(exc) or n == retries - 1:
                raise
            await asyncio.sleep(0.5 * (n + 1))
            coid = req.new_client_order_id
            if found := await client.query_order(aid, req.symbol, orig_client_order_id=coid):
                return found
    raise RuntimeError("unreachable")


async def flatten(
    client: AsterClient, aid: str, hedge: bool, prefix: str, *, symbol: str = SYMBOL
) -> None:
    ts = int(time.time() * 1000)
    for o in await client.open_orders(aid, symbol=symbol):
        with contextlib.suppress(Exception):
            await client.cancel_order(aid, symbol, orig_client_order_id=o.client_order_id)
    for i, p in enumerate(await client.position_risk(aid, symbol)):
        if p.position_amt == 0:
            continue
        side, coid = (Side.SELL if p.position_amt > 0 else Side.BUY), f"{prefix}-{ts}-{i}"[:36]
        kw = {"reduce_only": not hedge, "position_side": p.position_side}
        kw |= {"new_client_order_id": coid, "new_order_resp_type": "RESULT"}
        req = PlaceOrderRequest(symbol, side, "MARKET", abs(p.position_amt), **kw)
        with contextlib.suppress(Exception):
            await place(client, aid, req)


def leg_qtys(positions: Sequence[Any], *, symbol: str = SYMBOL) -> dict[str, D]:
    return {p.position_side.value: p.position_amt for p in positions if p.symbol == symbol}


async def _poll(client: AsterClient, aid: str, sym: str, check: Any, lbl: str, **kw: Any) -> Any:
    dl = time.monotonic() + kw.get("timeout_s", 90.0)
    iv, on_poll = kw.get("interval_s", 2.0), kw.get("on_poll")
    while True:
        qtys = leg_qtys(await client.position_risk(aid, sym), symbol=sym)
        ok, val = check(qtys)
        if ok:
            return val
        if time.monotonic() > dl:
            raise TimeoutError(f"{aid} did not settle {lbl}: {qtys}")
        if on_poll is not None:
            await on_poll()
        await asyncio.sleep(iv)


async def wait_flat(client: AsterClient, aid: str, *, symbol: str = SYMBOL, **kw: Any) -> None:
    await _poll(client, aid, symbol, lambda q: (not any(q.values()), None), "flat", **kw)


async def wait_qty(
    client: AsterClient, aid: str, expected: Any, *, symbol: str = SYMBOL, **kw: Any
) -> D:
    what = kw.pop("what", None)
    pred = expected if callable(expected) else (lambda t: t == expected)

    def _check(q: dict[str, D]) -> tuple[bool, D]:
        tot = sum((abs(v) for v in q.values()), D("0"))
        return pred(tot), tot

    return await _poll(client, aid, symbol, _check, f"at {what or expected}", **kw)


async def ensure_clean_accounts(
    client: AsterClient, accounts: Sequence[tuple[str, bool]], *, symbol: str = SYMBOL, **kw: Any
) -> None:
    prefix, attempts = kw.get("prefix", "pre"), kw.get("attempts", 3)
    for n in range(attempts + 1):
        if n > 0:
            for aid, _ in accounts:
                pos = [p for p in await client.position_risk(aid, symbol) if p.position_amt != 0]
                if pos or await client.open_orders(aid, symbol=symbol):
                    break
            else:
                return
        if n == attempts:
            names = "/".join(a for a, _ in accounts)
            pytest.fail(f"ambient residue: {names} not flat before acceptance")
        for aid, hedge in accounts:
            tag = f"{prefix}{'' if n == 0 else n + 1}-{aid}"
            await flatten(client, aid, hedge, tag, symbol=symbol)


async def _clear_basis(db: Database, follower: str, symbol: str) -> None:
    basis = SyncBasisRepo(db)
    for side in ("LONG", "SHORT", "BOTH"):
        await basis.clear(follower, symbol, side)


@asynccontextmanager
async def live_app_stack(tmp_path: Path, **opts: Any) -> AsyncIterator[dict[str, Any]]:
    """Isolated point-in-time DB copy + production App + Mini App TestClient stack."""
    if bad := set(opts) - set(_STACK_OPTS):
        raise TypeError(f"unexpected live_app_stack options: {sorted(bad)}")
    o = {**_STACK_OPTS, **opts}
    name, follower, sym, uid = o["name"], o["follower"], o["symbol"], o["telegram_user_id"]
    dev_kw = {"miniapp_dev_unsigned": True, "miniapp_dev_user_id": uid} if o["dev_unsigned"] else {}
    base = Settings(**dev_kw)
    if "testnet" not in base.rest_base_url.lower():
        pytest.fail(f"signed tests are restricted to testnet, got {base.rest_base_url!r}")
    if o["require_bot_token"] and base.telegram_bot_token is None:
        pytest.skip("real Telegram bot token required (.botkey)")
    if not base.db_path.exists():
        pytest.skip(f"source database required for isolated copy: {base.db_path}")
    db_copy = tmp_path / f"{name}.sqlite3"
    copy_sqlite(base.db_path, db_copy)
    cfg = base.model_copy(update={"db_path": db_copy, "log_path": tmp_path / f"{name}.log"})
    db = Database(cfg.db_path)
    app: App | None = None
    http_client: TestClient | None = None
    hm: bool | None = None
    hf: bool | None = None
    await db.connect()
    try:
        await db.migrate()
        notif = (
            NotificationRouter(db, admin_ids=cfg.telegram_admin_ids) if o["with_notifier"] else None
        )
        app = App(cfg, notifier=notif, db=db)
        await app.credentials.load()
        if {"main", follower} - set(app.credentials.account_ids()):
            pytest.skip(f"need main + {follower} imported in wallet.txt")
        await app.register_follower(follower)
        cli = app.master_client
        app._filters_cache.update((await cli.exchange_info(force=True)).tradable_filters())
        await app.leverage.refresh_catalog()
        await app.leverage.prepare_account(follower, [sym])
        srepo, users = SettingsRepo(app.db), TelegramUserRepo(app.db)
        fl = {"allow_new_entries": "true", "emergency_active": "false", "ready": "true"}
        await srepo.set_flags({**fl, "heartbeat_at": str(int(time.time() * 1000))})
        if o["policy"] is not None:
            await srepo.upsert_policy(o["policy"], follower)
        if o["require_existing_owner"]:
            owner = await users.by_account(follower)
            if owner is None or int(owner["telegram_user_id"]) != uid:
                pytest.skip(f"user {uid} must own {follower}")
        else:
            await users.upsert(uid, uid, account_id=follower, role="ADMIN", access_enabled=True)
        svc: Any = (
            build_stage2_composition(app).application
            if o["composition"] == "stage2"
            else UserApplicationService(
                AppStage2RuntimeAdapter(app), settings=srepo, admin_ids=(uid,)
            )
        )
        http_client = TestClient(TestServer(create_miniapp_app(cfg, svc)))
        await http_client.start_server()
        hm, hf = await cli.get_position_mode("main"), await cli.get_position_mode(follower)
        await ensure_clean_accounts(cli, [("main", hm), (follower, hf)], symbol=sym)
        if o["clear_basis"]:
            await _clear_basis(app.db, follower, sym)
        if o["clear_journal"]:
            await db.execute_write("DELETE FROM execution_commands WHERE account_id=?", (follower,))
        if o["arm_admission"]:
            await arm_manual_master_admission(app, cli)
        a = {"app": app, "client": cli, "http_client": http_client, "settings": cfg, "db": db}
        b = {"base_settings": base, "service": svc, "application": svc, "users": users}
        c = {"hedge_master": hm, "hedge_follower": hf, "follower": follower, "account_id": follower}
        yield {**a, **b, **c}
    finally:
        if app is not None and hm is not None and hf is not None:
            for aid, hedge, tag in (("main", hm, "post-m"), (follower, hf, "post-f")):
                with contextlib.suppress(Exception):
                    await flatten(app.master_client, aid, hedge, tag, symbol=sym)
            if o["clear_basis"]:
                with contextlib.suppress(Exception):
                    await _clear_basis(app.db, follower, sym)
        if http_client is not None:
            with contextlib.suppress(Exception):
                await http_client.close()
        if app is not None:
            with contextlib.suppress(Exception):
                await app.http.aclose()
        await db.close()
