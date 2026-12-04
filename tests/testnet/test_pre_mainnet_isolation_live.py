"""Package D: failure-isolation live matrix (pre-mainnet, REAL testnet only)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.storage.database import Database
from copytradeaster.trading.leverage import _max_initial_leverage
from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

SYMBOL, QTY = _lm.SYMBOL, _lm.QTY
WANT_FOLLOWERS = ("copyc1", "copyc2", "copyc3")
_DIAG_CTX: dict[str, Any] = {"app": None, "audit": None, "notified": None, "followers": ()}


def _seed_scratch_named(db_path: Path) -> list[str]:
    if not _lm.PROD_DB.exists():
        pytest.skip("production DB data/copytrade.sqlite3 is required to seed live credentials")
    with (
        contextlib.closing(sqlite3.connect(f"file:{_lm.PROD_DB}?mode=ro", uri=True)) as src,
        contextlib.closing(sqlite3.connect(db_path)) as dst,
    ):
        for table in _lm.SEED_TABLES:
            _lm.copy_table(src, dst, table)
        cols = {row[1] for row in dst.execute("PRAGMA table_info(accounts)")}
        mode = "AND COALESCE(execution_mode, 'REAL') = 'REAL'" if "execution_mode" in cols else ""
        rows = dst.execute(
            f"SELECT id FROM accounts WHERE role = 'follower' AND enabled = 1 {mode} ORDER BY id"
        ).fetchall()
        missing = [fid for fid in WANT_FOLLOWERS if fid not in {str(r[0]) for r in rows}]
        if missing:
            pytest.skip(f"need imported REAL followers {missing} - run import-wallet first")
        wanted = ",".join("?" for _ in ("main", *WANT_FOLLOWERS))
        dst.execute(
            f"UPDATE accounts SET enabled = 0 WHERE id NOT IN ({wanted})", ("main", *WANT_FOLLOWERS)
        )
        dst.commit()
        return list(WANT_FOLLOWERS)


async def _prepare_scratch(tmp_path: Path, name: str) -> tuple[Settings, list[str]]:
    settings = _lm.settings_for(tmp_path, name)
    async with Database(settings.db_path) as seed_db:
        await seed_db.migrate()
    return settings, _seed_scratch_named(Path(str(settings.db_path)))


async def _diag_snapshot() -> str:
    try:
        app, audit = _DIAG_CTX.get("app"), _DIAG_CTX.get("audit")
        notified, followers = _DIAG_CTX.get("notified") or [], _DIAG_CTX.get("followers") or ()
        if app is None or audit is None:
            return "diag-unbound"
        parts: list[str] = []
        for label, fn in (
            ("ready", lambda: app.settings.get_flag("ready")),
            ("entry_admitted", lambda: asyncio.sleep(0, result=bool(app._master_entry_admitted()))),
        ):
            try:
                parts.append(f"{label}={await fn()}")
            except Exception as exc:
                parts.append(f"{label}=? ({type(exc).__name__})")
        for aid in ["main", *followers]:
            try:
                qty: object = await _lm.symbol_qty(audit, aid)
            except Exception as exc:
                qty = f"? ({type(exc).__name__})"
            extra: list[str] = []
            if aid == "main":
                try:
                    extra.append(f"orders={len(await audit.open_orders('main', SYMBOL))}")
                except Exception as exc:
                    extra.append(f"orders=? ({type(exc).__name__})")
            else:
                try:
                    extra.append(f"stops={len(await _lm.follower_stops(audit, aid))}")
                except Exception as exc:
                    extra.append(f"stops=? ({type(exc).__name__})")
                try:
                    lev: object = app.leverage.confirmed(aid, SYMBOL)
                except Exception:
                    lev = None
                if lev is None:
                    try:
                        rows = await audit.position_risk(aid, SYMBOL)
                        lev = next(
                            (r.leverage for r in rows if r.symbol == SYMBOL and r.leverage), "?"
                        )
                    except Exception as exc:
                        lev = f"? ({type(exc).__name__})"
                extra.append(f"leverage={lev}")
            parts.append(f"{aid}:qty={qty} {' '.join(extra)}")
        tail = [
            f"{getattr(e, 'kind', '?')}|{getattr(e, 'event_key', '?')}"
            for e in notified
            if getattr(e, "account_id", None) in set(followers)
        ][-8:]
        parts.append(f"records=[{'; '.join(tail) if tail else 'none'}]")
        return " ".join(parts)
    except Exception as exc:
        return f"diag-unavailable ({type(exc).__name__})"


async def _wait_for_diag(pred: Any, timeout: float, what: str) -> None:
    try:
        await _lm.wait_for(pred, timeout, what)
    except TimeoutError as exc:
        raise TimeoutError(f"{exc}; diag: {await _diag_snapshot()}") from exc


async def _wait_stable_diag(check: Any, *, timeout: float = 60.0, what: str) -> None:
    try:
        await _lm.wait_stable(check, timeout=timeout, what=what)
    except TimeoutError as exc:
        raise TimeoutError(f"{exc}; diag: {await _diag_snapshot()}") from exc


async def _open_master_long(client: Any, position_side: PosSide, tag: str) -> dict[str, Any]:
    stamp = time.time_ns()
    await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.BUY,
            type="MARKET",
            quantity=QTY,
            position_side=position_side,
            new_client_order_id=f"{tag}-open-{stamp}"[:36],
            new_order_resp_type="RESULT",
        ),
    )
    risk = await client.position_risk("main", SYMBOL)
    pos = next(p for p in risk if p.position_amt != 0)
    mark = next((p.mark_price for p in risk if p.mark_price > 0), pos.entry_price)
    stop_level = (pos.entry_price - max(D("1200"), (mark * D("0.02")).quantize(D("0.1")))).quantize(
        D("0.1")
    )
    stop = await client.place_order(
        "main",
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.SELL,
            type="STOP_MARKET",
            quantity=QTY,
            stop_price=stop_level,
            reduce_only=position_side == PosSide.BOTH,
            position_side=position_side,
            working_type="MARK_PRICE",
            new_client_order_id=f"{tag}-stop-{stamp}"[:36],
        ),
    )
    return {"position_side": position_side, "stop_coid": stop.client_order_id}


async def _close_master(
    client: Any, position_side: PosSide, tag: str, stop_coid: str | None = None
) -> None:
    if stop_coid is not None:
        with contextlib.suppress(Exception):
            await client.cancel_order("main", SYMBOL, orig_client_order_id=stop_coid)
    await _lm.close_master_long(client, position_side, tag)


async def _wait_protected(app: App, followers: list[str], timeout: float = 120.0) -> None:
    async def ok() -> bool:
        for aid in followers:
            if await _lm.symbol_qty(app.master_client, aid) == 0:
                return False
            if len(await _lm.follower_stops(app.master_client, aid)) != 1:
                return False
        return True

    await _wait_for_diag(ok, timeout, "followers protected from real WS event")


async def _wait_flat(app: App, followers: list[str], timeout: float = 120.0) -> None:
    async def ok() -> bool:
        return all([await _lm.symbol_qty(app.master_client, aid) == 0 for aid in followers])

    await _wait_for_diag(ok, timeout, "followers flat after master close")


async def _failure_evidence(app: App, account_id: str) -> tuple[bool, str]:
    rows = await app.db.fetchall(
        "SELECT status FROM execution_commands WHERE account_id = ? "
        "AND status IN ('FAILED','UNKNOWN')",
        (account_id,),
    )
    degraded = await app.settings.get_flag("degraded_reason") or ""
    if rows or account_id in degraded:
        return True, f"journal-failures={len(rows)} degraded={degraded!r}"
    return False, f"no journal failures and degraded={degraded!r}"


@contextmanager
def _fault_client(app: App, aid: str, methods: tuple[str, ...], err: AsterError) -> Iterator[Any]:
    runtime = app.follower_registry.get(aid)
    assert runtime is not None, f"{aid} runtime missing from follower_registry"
    target = runtime.client
    originals = {name: getattr(target, name) for name in methods}
    for name, orig in originals.items():

        async def _wrapped(account_id: str, *args: Any, _orig: Any = orig, **kwargs: Any) -> Any:
            if account_id == aid:
                raise err
            return await _orig(account_id, *args, **kwargs)

        setattr(target, name, _wrapped)
    try:
        yield target
    finally:
        for name, orig in originals.items():
            setattr(target, name, orig)


@asynccontextmanager
async def _iso_session(
    tmp_path: Path, name: str
) -> AsyncIterator[tuple[App, Any, Any, list[str], list[Any]]]:
    settings, followers = await _prepare_scratch(tmp_path, name)
    assert followers == list(WANT_FOLLOWERS)
    notified: list[Any] = []

    async def _record(event: Any) -> None:
        notified.append(event)

    app, started = App(settings, notifier=_record), False
    audit_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    audit = None
    try:
        await app.start()
        started = True
        client, audit = app.master_client, _lm.audit_client(app, audit_http)
        _DIAG_CTX.update(app=app, audit=audit, notified=notified, followers=tuple(followers))
        for aid in ["main", *followers]:
            await _lm.flatten_account(client, aid)
        await _wait_for_diag(lambda: _lm.ready_flag(app), 90, "READY after pre-flatten")
        yield app, client, audit, followers, notified
    finally:
        if started and audit is not None:
            await _lm.flatten_audit_stop(app, audit, audit_http, ["main", *followers])
        else:
            with contextlib.suppress(Exception):
                await audit_http.aclose()
        with contextlib.suppress(Exception):
            await app.http.aclose()
        with contextlib.suppress(Exception):
            await app.db.close()


async def _check_healed(audit: Any, followers: list[str]) -> tuple[bool, str]:
    failures = []
    for aid in followers:
        if await _lm.symbol_qty(audit, aid) == 0:
            failures.append(f"{aid} flat after heal")
        if len(await _lm.follower_stops(audit, aid)) != 1:
            failures.append(f"{aid} stops != 1 after heal")
    return (not failures, "; ".join(failures))


async def test_isolation_follower2_transport_fault(tmp_path: Path) -> None:
    async with _iso_session(tmp_path, "iso_d1") as (app, client, audit, followers, _notified):
        pos_side = await _lm.position_side(client)
        err = AsterError(-1003, "injected-429(copyc2)", 429)
        with _fault_client(app, "copyc2", ("place_order", "cancel_order"), err):
            opened_a = await _open_master_long(client, pos_side, "pm-d1a")
            await _wait_protected(app, ["copyc1", "copyc3"])

            async def _open_iso() -> tuple[bool, str]:
                failures = []
                for aid in ("copyc1", "copyc3"):
                    if await _lm.symbol_qty(audit, aid) == 0:
                        failures.append(f"{aid} flat under fault")
                    if len(await _lm.follower_stops(audit, aid)) != 1:
                        failures.append(f"{aid} stops != 1 under fault")
                if await _lm.symbol_qty(audit, "copyc2") != 0:
                    failures.append("copyc2 opened despite 429 fault")
                ok, detail = await _failure_evidence(app, "copyc2")
                if not ok:
                    failures.append(f"no failure evidence for copyc2 ({detail})")
                return (not failures, "; ".join(failures))

            await _wait_stable_diag(_open_iso, what="F1 open-cycle isolation")
            await _close_master(client, pos_side, "pm-d1a", opened_a["stop_coid"])
            await _wait_flat(app, ["copyc1", "copyc3"])

            async def _close_iso() -> tuple[bool, str]:
                failures = [
                    f"{aid} not flat after close under fault"
                    for aid in ("copyc1", "copyc3")
                    if await _lm.symbol_qty(audit, aid) != 0
                ]
                if await _lm.symbol_qty(audit, "copyc2") != 0:
                    failures.append("copyc2 non-flat despite never opening")
                return (not failures, "; ".join(failures))

            await _wait_stable_diag(_close_iso, what="F1 close-cycle isolation")

        await app.reconcile_follower("copyc2", reason="pm-d1-heal")
        opened_b = await _open_master_long(client, pos_side, "pm-d1b")
        await _wait_protected(app, followers)
        await _wait_stable_diag(
            lambda: _check_healed(audit, followers), what="F1 full convergence after heal"
        )
        await _close_master(client, pos_side, "pm-d1b", opened_b["stop_coid"])


async def test_isolation_follower3_permission_fault(tmp_path: Path) -> None:
    async with _iso_session(tmp_path, "iso_d2") as (app, client, audit, followers, _notified):
        pos_side = await _lm.position_side(client)
        err = AsterError(-2015, "injected-permission(copyc3)", 401)
        methods = ("place_order", "cancel_order", "position_risk", "open_orders")
        with _fault_client(app, "copyc3", methods, err):
            opened_a = await _open_master_long(client, pos_side, "pm-d2a")
            await _wait_protected(app, ["copyc1", "copyc2"])

            async def _f2_iso() -> tuple[bool, str]:
                failures = []
                for aid in ("copyc1", "copyc2"):
                    if await _lm.symbol_qty(audit, aid) == 0:
                        failures.append(f"{aid} flat under fault")
                    if len(await _lm.follower_stops(audit, aid)) != 1:
                        failures.append(f"{aid} stops != 1 under fault")
                if await _lm.symbol_qty(audit, "copyc3") != 0:
                    failures.append("copyc3 opened despite permission fault")
                if await audit.open_orders("copyc3", SYMBOL):
                    failures.append("copyc3 holds orders despite permission fault")
                ok, detail = await _failure_evidence(app, "copyc3")
                if not ok:
                    failures.append(f"no failure evidence for copyc3 ({detail})")
                return (not failures, "; ".join(failures))

            await _wait_stable_diag(_f2_iso, what="F2 permission isolation")
            await _close_master(client, pos_side, "pm-d2a", opened_a["stop_coid"])
            await _wait_flat(app, ["copyc1", "copyc2"])

        await app.reconcile_follower("copyc3", reason="pm-d2-heal")
        opened_b = await _open_master_long(client, pos_side, "pm-d2b")
        await _wait_protected(app, followers)
        await _wait_stable_diag(
            lambda: _check_healed(audit, followers), what="F2 full convergence after heal"
        )
        await _close_master(client, pos_side, "pm-d2b", opened_b["stop_coid"])


def _copy_skip_records(events: list[Any], account_id: str) -> list[str]:
    return [
        str(getattr(e, "event_key", ""))
        for e in events
        if getattr(e, "kind", None) == "copy.skip"
        and getattr(e, "account_id", None) == account_id
        and f":{SYMBOL}:" in str(getattr(e, "event_key", ""))
    ]


def _account_records_dump(events: list[Any], account_id: str) -> str:
    rows = [
        f"{getattr(e, 'kind', '?')}|{getattr(e, 'event_key', '?')}"
        for e in events
        if getattr(e, "account_id", None) == account_id
    ]
    return "; ".join(rows) if rows else "no records at all"


async def test_isolation_insufficient_margin(tmp_path: Path) -> None:
    baseline_leverage: int | None = None
    async with _iso_session(tmp_path, "iso_d3") as (app, client, audit, followers, notified):
        window_start = len(notified)
        recompute_attempts: dict[str, int] = {}
        original_recompute = app.coordinator._recompute_follower

        async def _counting_recompute(fr: Any, delta: Any, *args: Any, **kwargs: Any) -> Any:
            recompute_attempts[fr.account_id] = recompute_attempts.get(fr.account_id, 0) + 1
            return await original_recompute(fr, delta, *args, **kwargs)

        app.coordinator._recompute_follower = _counting_recompute
        try:
            pos_side = await _lm.position_side(client)
            for row in await client.position_risk("copyc1", SYMBOL):
                if row.symbol == SYMBOL and row.leverage:
                    baseline_leverage = int(row.leverage)
                    break
            bracket_max = _max_initial_leverage(await client.leverage_bracket("copyc1", SYMBOL))
            if bracket_max <= 30:
                pytest.skip(f"bracket max {bracket_max} cannot force a leverage transition")
            await client.set_leverage("copyc1", SYMBOL, bracket_max)
            err = AsterError(-1003, "injected-levdeny(copyc1)", 429)
            with _fault_client(app, "copyc1", ("set_leverage",), err) as target_c1:
                opened_a = await _open_master_long(client, pos_side, "pm-d3a")
                await _wait_protected(app, ["copyc2", "copyc3"])

                async def _f3_iso() -> tuple[bool, str]:
                    failures = []
                    for aid in ("copyc2", "copyc3"):
                        if await _lm.symbol_qty(audit, aid) == 0:
                            failures.append(f"{aid} flat under leverage fault")
                        if len(await _lm.follower_stops(audit, aid)) != 1:
                            failures.append(f"{aid} stops != 1 under leverage fault")
                    if await _lm.symbol_qty(audit, "copyc1") != 0:
                        failures.append("copyc1 opened despite leverage denial")
                    window = notified[window_start:]
                    skips = _copy_skip_records(window, "copyc1")
                    attempts = recompute_attempts.get("copyc1", 0)
                    rows = await app.db.fetchall(
                        "SELECT kind, status FROM execution_commands WHERE account_id = ?",
                        ("copyc1",),
                    )
                    kinds = [(str(r["kind"]), str(r["status"])) for r in rows]
                    failed_setlev = [k for k in kinds if k == ("SET_LEVERAGE", "FAILED")]
                    mkt_kinds = {"MARKET_OPEN", "MARKET_CLOSE", "PLACE_STOP", "PLACE_TP"}
                    market_rows = [k for k in kinds if k[0] in mkt_kinds]
                    degraded = await app.settings.get_flag("degraded_reason") or ""
                    exec_deg = [
                        str(getattr(e, "event_key", ""))
                        for e in window
                        if getattr(e, "kind", None) == "execution.degraded"
                        and getattr(e, "account_id", None) == "copyc1"
                    ]
                    if not (
                        failed_setlev and ("copyc1" in degraded or exec_deg) and not market_rows
                    ):
                        failures.append(
                            f"copyc1 shows no executor denial (skips={len(skips)} rows={kinds} "
                            f"degraded={degraded!r} recompute_attempts={attempts}; "
                            f"copyc1 records: {_account_records_dump(window, 'copyc1')})"
                        )
                    if not await _lm.ready_flag(app):
                        failures.append("app not READY/healthy during fault window")
                    detail = (
                        f"executor-denial skips={len(skips)} setlev_fail={len(failed_setlev)} "
                        f"market_rows={len(market_rows)} recompute_attempts={attempts}"
                    )
                    return (not failures, "; ".join(failures) if failures else detail)

                await _wait_stable_diag(_f3_iso, what="F3 leverage-denial isolation")
                await _close_master(client, pos_side, "pm-d3a", opened_a["stop_coid"])
                await _wait_flat(app, ["copyc2", "copyc3"])

                async def _f3_close() -> tuple[bool, str]:
                    failures = [
                        f"{aid} not flat after close under fault"
                        for aid in WANT_FOLLOWERS
                        if await _lm.symbol_qty(audit, aid) != 0
                    ]
                    return (not failures, "; ".join(failures))

                await _wait_stable_diag(_f3_close, what="F3 close-cycle isolation")

            await app.reconcile_follower("copyc1", reason="pm-d3-heal")
            await _close_master(client, pos_side, "pm-d3a", opened_a["stop_coid"])
            opened_b = await _open_master_long(client, pos_side, "pm-d3b")
            await _wait_protected(app, followers)
            await _wait_stable_diag(
                lambda: _check_healed(audit, followers),
                what="F3 fresh-cycle convergence after heal",
            )
            await _close_master(client, pos_side, "pm-d3b", opened_b["stop_coid"])

            copy_usdt = next((b for b in await client.balance("copyc1") if b.asset == "USDT"), None)
            if copy_usdt is None or copy_usdt.available_balance < D("500"):
                pytest.skip("copyc1 equity too small for steady-state 1x sizing")
            await client.set_leverage("copyc1", SYMBOL, 1)
            setlev_posts: list[int] = []
            orig_setlev = target_c1.set_leverage

            async def _counting_setlev(aid: str, sym: str, lev: int) -> Any:
                if aid == "copyc1":
                    setlev_posts.append(lev)
                return await orig_setlev(aid, sym, lev)

            target_c1.set_leverage = _counting_setlev
            try:
                opened_c = await _open_master_long(client, pos_side, "pm-d3c")
                await _wait_protected(app, followers)

                async def _f3_steady() -> tuple[bool, str]:
                    failures = []
                    if await _lm.symbol_qty(audit, "copyc1") == 0:
                        failures.append("copyc1 flat at steady 1x")
                    if setlev_posts:
                        failures.append(f"maintenance upshifted 1x: {setlev_posts}")
                    return (not failures, "; ".join(failures))

                await _wait_stable_diag(_f3_steady, what="F3 steady-state 1x convergence")
                await _close_master(client, pos_side, "pm-d3c", opened_c["stop_coid"])
            finally:
                target_c1.set_leverage = orig_setlev
        finally:
            with contextlib.suppress(Exception):
                app.coordinator._recompute_follower = original_recompute
            if baseline_leverage is not None:
                with contextlib.suppress(Exception):
                    await app.master_client.set_leverage("copyc1", SYMBOL, baseline_leverage)
