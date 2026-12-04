"""Package A: pre-mainnet UNKNOWN live matrix (marker `testnet`)."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    Side,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    CommandRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
)
from copytradeaster.trading.executor import Executor, command_key_of, resolve_boot_unknowns

try:
    from tests.testnet.support import live_matrix as _lm
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.environ.get("CT_TESTNET") != "1", reason="signed testnet runs require CT_TESTNET=1"
    ),
]

SYMBOL, QTY, QTY_RED = _lm.SYMBOL, _lm.QTY, D("0.001")


@pytest.fixture(scope="module")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    return Settings(
        log_path=tmp_path_factory.mktemp("pre-mainnet-unknown-logs") / "copytradeaster.log"
    )


@pytest.fixture
async def creds(settings: Settings) -> AsyncIterator[SqliteCredentials]:
    if not settings.db_path.exists():
        pytest.skip("no accounts imported - run import-wallet first")
    source = Database(settings.db_path)
    await source.connect()
    try:
        c = SqliteCredentials(source, settings.encryption_key_bytes())
        await c.load()
        if not c.account_ids():
            pytest.skip("no accounts imported - run import-wallet first")
        yield c
    finally:
        await source.close()


@pytest.fixture
async def journal(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(tmp_path / "pre-mainnet-unknown.sqlite3")
    await database.connect()
    await database.migrate()
    yield database
    await database.close()


@pytest.fixture
async def clients(
    settings: Settings, creds: SqliteCredentials, journal: Database
) -> AsyncIterator[dict[str, AsterClient]]:
    settings.network_profile.require_testnet()
    http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    limiter = RateLimits(
        settings.weight_limit_per_min, settings.orders_limit_per_min, settings.orders_limit_per_10s
    )
    main = AsterClient(http, settings.rest_base_url, limiter, creds, creds, NonceStore(journal))
    try:
        yield {"main": main}
    finally:
        await http.aclose()


async def _btc_position(client: AsterClient, aid: str = "main", symbol: str = SYMBOL) -> D:
    for p in await client.position_risk(aid, symbol):
        if p.position_side.value in ("BOTH", "LONG"):
            return p.position_amt
    return D(0)


async def _open_long_real(
    client: AsterClient, hedge: bool, qty: D, tag: str, aid: str = "main"
) -> None:
    await client.place_order(
        aid,
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.BUY,
            type="MARKET",
            quantity=qty,
            position_side=PosSide.LONG if hedge else PosSide.BOTH,
            new_client_order_id=f"{tag}-{int(time.time() * 1000)}"[:36],
            new_order_resp_type="RESULT",
        ),
    )


def _market_action(
    kind: ActionKind,
    planner_coid: str,
    hedge: bool,
    revision: int = 0,
    *,
    symbol: str = SYMBOL,
    qty: D = QTY,
) -> ExecutionAction:
    is_close = kind == ActionKind.MARKET_CLOSE
    payload = {
        "symbol": symbol,
        "side": "SELL" if is_close else "BUY",
        "type": "MARKET",
        "quantity": format(qty, "f"),
        "newOrderRespType": "RESULT",
    }
    if hedge:
        payload["positionSide"] = PosSide.LONG.value
    elif is_close:
        payload["reduceOnly"] = "true"
    return ExecutionAction(
        kind=kind,
        symbol=symbol,
        payload=payload,
        client_order_id=planner_coid,
        replaces_client_order_id=None,
        priority=1,
        revision=revision,
    )


def _executor(client: Any, journal: Database) -> Executor:
    return Executor(
        lambda _aid: client,
        CommandRepo(journal),
        OrderLinkRepo(journal),
        {},
        settings=SettingsRepo(journal),
    )


class _FaultClient:
    def __init__(
        self,
        real: AsterClient,
        *,
        hide_query: bool = False,
        query_err: Exception | None = None,
        history_err: Exception | None = None,
        pos_err_after_place: Exception | None = None,
        drop_first_send: bool = False,
        lost_response: bool = True,
        concurrent_reduce: tuple[bool, D] | None = None,
    ) -> None:
        self._real = real
        self._hide_query, self._query_err, self._history_err = hide_query, query_err, history_err
        self._pos_err, self._drop_first = pos_err_after_place, drop_first_send
        self._lost_resp, self._concurrent_reduce = lost_response, concurrent_reduce
        self.place_calls, self.send_attempts, self.real_sends = 0, 0, 0
        self.accepted_coid, self._armed = "", False

    async def position_risk(self, aid: str, symbol: str | None = None) -> Any:
        if self._armed and self._pos_err is not None:
            raise self._pos_err
        return await self._real.position_risk(aid, symbol)

    async def place_order(self, aid: str, req: PlaceOrderRequest) -> Any:
        self.send_attempts += 1
        if self._drop_first and self.send_attempts == 1:
            raise TimeoutError("injected pre-send transport loss")
        self.place_calls += 1
        self.real_sends += 1
        accepted = await self._real.place_order(aid, req)
        self.accepted_coid = accepted.client_order_id
        self._armed = True
        if self._concurrent_reduce is not None:
            hedge, red_qty = self._concurrent_reduce
            await self._real.place_order(
                aid,
                PlaceOrderRequest(
                    symbol=SYMBOL,
                    side=Side.SELL,
                    type="MARKET",
                    quantity=red_qty,
                    position_side=PosSide.LONG if hedge else PosSide.BOTH,
                    reduce_only=not hedge,
                    new_client_order_id=f"a6-external-{time.time_ns()}"[:36],
                    new_order_resp_type="RESULT",
                ),
            )
        if self._lost_resp:
            raise AsterError(-1000, "injected lost response", http_status=503)
        return accepted

    async def query_order(self, aid: str, symbol: str, **kwargs: Any) -> Any:
        if self._query_err is not None:
            raise self._query_err
        if self._hide_query:
            return None
        return await self._real.query_order(aid, symbol, **kwargs)

    async def query_order_history(self, aid: str, symbol: str, *, orig_client_order_id: str) -> Any:
        if self._history_err is not None:
            raise self._history_err
        return await self._real.query_order_history(
            aid, symbol, orig_client_order_id=orig_client_order_id
        )


async def test_close_response_lost_resolves_via_real_history_once(
    clients: dict[str, AsterClient], creds: SqliteCredentials, journal: Database
) -> None:
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed UNKNOWN recovery")
    real = clients["main"]
    await _lm.flatten_account(real, "main")
    hedge = bool(await real.get_position_mode("main"))
    stamp = time.time_ns()
    await _open_long_real(real, hedge, QTY, f"a1-open-{stamp}"[-20:])
    assert await _btc_position(real) == QTY

    wrapped = _FaultClient(real, hide_query=True)
    plan = ExecutionPlan(
        "main", None, [_market_action(ActionKind.MARKET_CLOSE, f"a1-close-{stamp}", hedge, 1)]
    )
    try:
        result = await _executor(wrapped, journal).submit(plan)
        assert result[0].status == "CONFIRMED" and wrapped.place_calls == 1
        row = await CommandRepo(journal).get(result[0].command_key)
        assert row is not None and row["client_order_id"] == wrapped.accepted_coid
        assert "history:FILLED" in str(row["last_error"])
        history = await real.query_order_history(
            "main", SYMBOL, orig_client_order_id=wrapped.accepted_coid
        )
        assert history is not None and history.executed_qty == QTY
        assert await _btc_position(real) == 0
    finally:
        await _lm.flatten_account(real, "main")
        await _lm.assert_flat(real, ["main"])


async def test_open_all_recovery_reads_down_holds_unknown_without_retry(
    clients: dict[str, AsterClient], creds: SqliteCredentials, journal: Database
) -> None:
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed UNKNOWN recovery")
    real = clients["main"]
    await _lm.flatten_account(real, "main")
    hedge = bool(await real.get_position_mode("main"))
    stamp = time.time_ns()

    wrapped = _FaultClient(
        real,
        query_err=AsterError(-1000, "injected current-order outage", http_status=503),
        history_err=AsterError(-1006, "injected history outage"),
        pos_err_after_place=AsterError(-1006, "injected position outage"),
    )
    executor = _executor(wrapped, journal)
    action = _market_action(ActionKind.MARKET_OPEN, f"a2-open-{stamp}", hedge, 2)
    plan = ExecutionPlan("main", None, [action])
    expected_coid = "ct" + command_key_of(plan, action)
    try:
        result = await executor.submit(plan)
        assert result[0].status == "UNKNOWN" and wrapped.place_calls == 1
        row = await CommandRepo(journal).get(result[0].command_key)
        assert row is not None and row["status"] == "UNKNOWN"
        assert row["client_order_id"] == expected_coid == wrapped.accepted_coid
        assert "unavailable" in str(row["last_error"])
        changed = replace(
            action, revision=action.revision + 1, payload={**action.payload, "quantity": "0.003"}
        )
        blocked = await executor.submit(replace(plan, actions=[changed]))
        assert blocked[0].status == "BLOCKED" and wrapped.place_calls == 1
        assert (await CommandRepo(journal).get(row["command_key"]))["status"] == "UNKNOWN"
        assert (
            await real.query_order_history(
                "main", SYMBOL, orig_client_order_id=wrapped.accepted_coid
            )
            is not None
        )
        recovery = await resolve_boot_unknowns(
            lambda _: real, CommandRepo(journal), OrderLinkRepo(journal)
        )
        assert recovery.unresolved == 0
        assert (await CommandRepo(journal).get(row["command_key"]))["status"] == "CONFIRMED"
        assert wrapped.place_calls == 1
    finally:
        await _lm.flatten_account(real, "main")
        await _lm.assert_flat(real, ["main"])


async def test_partial_close_response_lost_confirms_by_real_position_delta(
    clients: dict[str, AsterClient], creds: SqliteCredentials, journal: Database
) -> None:
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed UNKNOWN recovery")
    real = clients["main"]
    await _lm.flatten_account(real, "main")
    hedge = bool(await real.get_position_mode("main"))
    stamp = time.time_ns()
    await _open_long_real(real, hedge, QTY, f"a3-open-{stamp}"[-20:])
    assert await _btc_position(real) == QTY

    wrapped = _FaultClient(
        real, hide_query=True, history_err=AsterError(-1006, "injected history outage")
    )
    action = _market_action(ActionKind.MARKET_CLOSE, f"a3-pclose-{stamp}", hedge, 3, qty=QTY_RED)
    try:
        result = await _executor(wrapped, journal).submit(ExecutionPlan("main", None, [action]))
        assert result[0].status == "CONFIRMED" and wrapped.place_calls == 1
        row = await CommandRepo(journal).get(result[0].command_key)
        assert row is not None and "position-progress" in str(row["last_error"])
        assert await _btc_position(real) == QTY - QTY_RED
    finally:
        await _lm.flatten_account(real, "main")
        await _lm.assert_flat(real, ["main"])


async def test_proven_not_executed_retries_exactly_once_with_new_coid(
    clients: dict[str, AsterClient], creds: SqliteCredentials, journal: Database
) -> None:
    aid, symbol, qty = "copyc3", "ETHUSDT", D("0.02")
    if aid not in creds.account_ids():
        pytest.skip(f"{aid} credentials are required for signed UNKNOWN recovery")
    real = clients["main"]
    await _lm.flatten_account(real, aid, symbol=symbol)
    hedge = bool(await real.get_position_mode(aid))
    stamp = time.time_ns()

    wrapped = _FaultClient(real, drop_first_send=True, lost_response=False)
    action = _market_action(
        ActionKind.MARKET_OPEN, f"a4-open-{stamp}", hedge, 4, symbol=symbol, qty=qty
    )
    plan = ExecutionPlan(aid, None, [action])
    first_coid = "ct" + command_key_of(plan, action)
    try:
        result = await _executor(wrapped, journal).submit(plan)
        assert result[0].status == "CONFIRMED"
        assert wrapped.send_attempts == 2 and wrapped.real_sends == 1
        row = await CommandRepo(journal).get(result[0].command_key)
        assert row is not None and row["attempts"] == 2
        final_coid = str(row["client_order_id"])
        assert final_coid == first_coid + "r2"
        history = await real.query_order_history(aid, symbol, orig_client_order_id=final_coid)
        assert history is not None and history.executed_qty == qty
        assert await real.query_order_history(aid, symbol, orig_client_order_id=first_coid) is None
        assert await _btc_position(real, aid, symbol) == qty
    finally:
        await _lm.flatten_account(real, aid, symbol=symbol)
        await _lm.assert_flat(real, [aid], symbol=symbol)


async def _run_a5_sigkill_worker(journal_path: str) -> None:
    if os.getenv("CT_TESTNET") != "1":
        raise RuntimeError("signed worker requires CT_TESTNET=1")
    worker_settings = Settings()
    if "testnet" not in worker_settings.rest_base_url.lower():
        raise RuntimeError("A5 SIGKILL worker is restricted to testnet")
    source_db = Database(worker_settings.db_path)
    await source_db.connect()
    try:
        worker_creds = SqliteCredentials(source_db, worker_settings.encryption_key_bytes())
        await worker_creds.load()
        if "main" not in worker_creds.account_ids():
            raise RuntimeError("main credentials are required")
        http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
        limiter = RateLimits(
            worker_settings.weight_limit_per_min,
            worker_settings.orders_limit_per_min,
            worker_settings.orders_limit_per_10s,
        )
        real = AsterClient(
            http,
            worker_settings.rest_base_url,
            limiter,
            worker_creds,
            worker_creds,
            NonceStore(source_db),
        )
        journal = Database(Path(journal_path))
        await journal.connect()
        await journal.migrate()
        hedge = await real.get_position_mode("main")

        class _DieAfterAccepted:
            async def position_risk(self, aid: str, symbol: str | None = None) -> Any:
                return await real.position_risk(aid, symbol)

            async def place_order(self, aid: str, req: PlaceOrderRequest) -> Any:
                await real.place_order(aid, req)
                os.kill(os.getpid(), signal.SIGKILL)
                raise AssertionError("SIGKILL returned")

        action = _market_action(ActionKind.MARKET_OPEN, "a5-sigkill", hedge, 5)
        await _executor(_DieAfterAccepted(), journal).submit(ExecutionPlan("main", None, [action]))
    finally:
        await source_db.close()
    raise AssertionError("worker survived accepted MARKET")


async def test_sigkill_in_unknown_window_boot_resolves_without_second_order(
    clients: dict[str, AsterClient], creds: SqliteCredentials, tmp_path: Path
) -> None:
    if "main" not in creds.account_ids():
        pytest.skip("main credentials are required for signed SIGKILL recovery")
    real = clients["main"]
    await _lm.flatten_account(real, "main")
    journal_path = tmp_path / "a5-unknown-sigkill.sqlite3"
    try:
        root = str(Path(__file__).resolve().parents[2])
        prev = os.environ.get("PYTHONPATH", "")
        sub_env = {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{prev}" if prev else root}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            __file__,
            "--a5-sigkill-worker",
            str(journal_path),
            env=sub_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=60)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            pytest.fail("A5 SIGKILL worker timed out")
        assert proc.returncode == -signal.SIGKILL

        async with Database(journal_path) as journal:
            commands = CommandRepo(journal)
            in_flight = await commands.in_flight()
            assert len(in_flight) == 1
            row = in_flight[0]
            assert row["status"] == "SENDING" and row["recovery_context"]
            coid = str(row["client_order_id"])
            matches_before = [
                o
                for o in await real.all_orders("main", SYMBOL, limit=1000)
                if o.client_order_id == coid
            ]
            history_before = await real.query_order_history(
                "main", SYMBOL, orig_client_order_id=coid
            )
            assert history_before is not None and history_before.executed_qty == QTY
            report = await resolve_boot_unknowns(lambda _: real, commands, OrderLinkRepo(journal))
            assert report.confirmed == 1 and report.unresolved == 0
            recovered = await commands.get(str(row["command_key"]))
            assert recovered is not None and recovered["status"] == "CONFIRMED"
            history_after = await real.query_order_history(
                "main", SYMBOL, orig_client_order_id=coid
            )
            assert history_after is not None and history_after.order_id == history_before.order_id
            matches = [
                o
                for o in await real.all_orders("main", SYMBOL, limit=1000)
                if o.client_order_id == coid
            ]
            assert len(matches) == len(matches_before)
            assert await _btc_position(real) == QTY
    finally:
        await _lm.flatten_account(real, "main")
        await _lm.assert_flat(real, ["main"])


async def test_partial_position_progress_with_hidden_history_stays_unknown(
    clients: dict[str, AsterClient], creds: SqliteCredentials, journal: Database
) -> None:
    if "main" not in creds.account_ids():
        pytest.skip("main credentials required")
    real = clients["main"]
    await _lm.assert_flat(real, ["main"])
    hedge = bool(await real.get_position_mode("main"))

    wrapper = _FaultClient(
        real,
        hide_query=True,
        history_err=AsterError(-1006, "injected history outage"),
        concurrent_reduce=(hedge, QTY_RED),
    )
    executor = _executor(wrapper, journal)
    action = _market_action(ActionKind.MARKET_OPEN, f"a6-{time.time_ns()}", hedge)
    plan = ExecutionPlan("main", None, [action])
    try:
        result = (await executor.submit(plan))[0]
        assert await _btc_position(real) == QTY - QTY_RED
        assert result.status == "UNKNOWN"
        blocked = await executor.submit(replace(plan, actions=[replace(action, revision=1)]))
        assert blocked[0].status == "BLOCKED" and wrapper.place_calls == 1
        recovered = await resolve_boot_unknowns(
            lambda _: real, CommandRepo(journal), OrderLinkRepo(journal)
        )
        assert recovered.unresolved == 0
        assert (await CommandRepo(journal).get(result.command_key))["status"] == "CONFIRMED"
        assert wrapper.place_calls == 1
    finally:
        await _lm.flatten_account(real, "main")
        await _lm.assert_flat(real, ["main"])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--a5-sigkill-worker":
        asyncio.run(_run_a5_sigkill_worker(sys.argv[2]))
    else:
        raise SystemExit(
            "usage: test_pre_mainnet_unknown_live.py --a5-sigkill-worker <journal_path>"
        )
