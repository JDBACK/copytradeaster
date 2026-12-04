"""Package F: hybrid REAL+SHADOW load gate (pre-mainnet, REAL testnet only)."""

from __future__ import annotations

import asyncio
import contextlib
import json as _json
import os
import re
import signal
import sys
import time
from dataclasses import replace
from decimal import ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    ActionKind,
    ExecutionAction,
    ExecutionPlan,
    PosSide,
    RiskPolicy,
    Side,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CommandRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
)
from copytradeaster.trading.executor import (
    Executor,
    MarketRecoveryContext,
    ResolutionOutcome,
    _resolve_exchange_outcome,
    resolve_boot_unknowns,
)

try:
    from tests.testnet.support import live_acceptance as _la
    from tests.testnet.support import live_matrix as _lm
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tests.testnet.support import live_acceptance as _la
    from tests.testnet.support import live_matrix as _lm

pytestmark = [
    pytest.mark.testnet,
    pytest.mark.skipif(
        os.getenv("CT_TESTNET") != "1" or os.getenv("CT_LOAD") != "1",
        reason="signed load requires CT_TESTNET=1 and CT_LOAD=1",
    ),
]

SYMBOL, QTY, STOP_DISTANCE = _lm.SYMBOL, D("0.004"), D("1500")
N_REAL_FOLLOWERS, N_SHADOW = 3, 10
STEP_TIMEOUT, RESTART_AT, SIGTERM_AT, SIGKILL_AT, CYCLES = 90.0, 30, 60, 80, 100
BALANCE_FLOOR_USDT = D("10")

_AMBIGUOUS_FAILURE_MARKERS = (
    "unknown",
    "timeout",
    "unresolved",
    "malformed",
    "runtimeerror",
    "traceback",
    "-1000",
    "-1006",
    "-1007",
    "503",
    "504",
)
_HTTP_5XX_RE = re.compile(r"http\D*5\d\d")
_CLASSIFIED_REJECT_RE = re.compile(r"aster:-\d+")
_DETERMINISTIC_VERDICT_PREFIXES = (
    "proven-not-executed:",
    "boot-proven-not-executed:",
    "boot-resolved:",
)


def _require_signed_load() -> None:
    if os.getenv("CT_TESTNET") != "1" or os.getenv("CT_LOAD") != "1":
        raise RuntimeError("signed load requires CT_TESTNET=1 and CT_LOAD=1")


def _settings_for(tmp_path: Path) -> Settings:
    _require_signed_load()
    settings = Settings(
        db_path=tmp_path / "hybrid-load.sqlite3",
        log_path=tmp_path / "hybrid-load.log",
        shadow_accounts_enabled=True,
        shadow_auto_trigger_conditionals=False,
    )
    settings.network_profile.require_testnet()
    if settings.dry_run:
        pytest.fail("load gate refuses to run in dry_run: orders would be fake")
    reference = Settings()
    assert settings.follower_snapshot_symbols == reference.follower_snapshot_symbols, (
        f"load gate requires the unmodified production snapshot scope, "
        f"got {settings.follower_snapshot_symbols!r} vs configured default "
        f"{reference.follower_snapshot_symbols!r}"
    )
    assert settings.follower_snapshot_symbols != [SYMBOL], (
        "load gate refuses single-symbol snapshot narrowing: production-equivalent scope required"
    )
    return settings


async def _seed_shadow_followers(db_path: Path, count: int = N_SHADOW) -> list[str]:
    async with Database(db_path) as db:
        await db.migrate()
        accounts, policies = AccountRepo(db), SettingsRepo(db)
        ids: list[str] = []
        policy = RiskPolicy(
            risk_percent=D("0.01"), max_leverage=20, max_entry_deviation_pct=D("0.01")
        )
        for index in range(1, count + 1):
            aid = f"shadow-{index:03d}"
            await accounts.upsert(aid, "follower", aid, f"shadow://{aid}", execution_mode="SHADOW")
            await policies.upsert_policy(policy, aid)
            ids.append(aid)
        return ids


async def _prepare_scratch(tmp_path: Path) -> tuple[Settings, list[str], list[str]]:
    settings = _settings_for(tmp_path)
    async with Database(settings.db_path) as seed_db:
        await seed_db.migrate()
    db_path = Path(str(settings.db_path))
    followers = _lm.seed_scratch(db_path, N_REAL_FOLLOWERS)
    shadows = await _seed_shadow_followers(db_path)
    return settings, followers, shadows


async def _seed_shadow_leverage(app: App) -> None:
    await app.leverage.refresh_catalog()
    entry = app.leverage._candidate.get(SYMBOL)
    assert entry is not None, (
        f"leverage catalog has no candidate for {SYMBOL} after refresh; "
        "refusing to guess shadow leverage"
    )
    candidate = int(entry.leverage)
    assert candidate > 0, f"leverage catalog candidate for {SYMBOL} is not positive: {candidate!r}"
    slots = [fr.account_id for fr in app.followers if fr.execution_mode == "SHADOW"]
    assert slots, "no SHADOW followers to seed leverage for"
    for slot in slots:
        await app.shadow_exchange.set_leverage(slot, SYMBOL, candidate)
    for slot in slots:
        app.leverage.observe(slot, {SYMBOL: candidate})
    unready = [slot for slot in slots if not app.leverage.is_ready(slot, SYMBOL)]
    assert not unready, (
        f"shadow leverage still not ready after seeding candidate {candidate} "
        f"for {SYMBOL}: {unready[:5]} (of {len(unready)})"
    )


async def _boot(settings: Settings) -> App:
    app = App(settings)
    try:
        await app.start()
        assert app._ready and app._stream_connect_count >= 1
        assert await _lm.ready_flag(app)
        await _seed_shadow_leverage(app)
        return app
    except BaseException:
        await app.stop()
        raise


def _snap_down(value: D, tick: D) -> D:
    return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick


async def _submit_master_order(
    client: AsterClient, request: PlaceOrderRequest, retry_stats: dict[str, int]
) -> str:
    payload = {
        "symbol": request.symbol,
        "side": request.side.value,
        "type": request.type,
        "quantity": format(request.quantity or D(0), "f"),
        "positionSide": request.position_side.value,
    }
    kind = ActionKind.MARKET_OPEN if request.type == "MARKET" else ActionKind.PLACE_STOP
    before = sum(
        (
            p.position_amt
            for p in await client.position_risk("main", request.symbol)
            if p.position_side == request.position_side
        ),
        D(0),
    )
    delta = (request.quantity or D(0)) * (1 if request.side == Side.BUY else -1)
    context = MarketRecoveryContext(request.symbol, request.position_side, before, delta)
    current = request
    for attempt in range(3):
        try:
            order = await client.place_order("main", current)
            return order.client_order_id or current.new_client_order_id
        except Exception as exc:
            if not _la.unknown_outcome(exc):
                raise
            retry_stats["unknown_outcomes"] += 1
            res = await _resolve_exchange_outcome(
                client, "main", kind, payload, current.new_client_order_id, context
            )
            if res.outcome == ResolutionOutcome.FOUND:
                key = (
                    "resolved_by_position"
                    if res.observed_delta is not None
                    else "resolved_by_query"
                )
                retry_stats[key] += 1
                return current.new_client_order_id
            if res.outcome != ResolutionOutcome.PROVEN_NOT_EXECUTED or attempt == 2:
                raise RuntimeError(f"master outcome unresolved: {res.reason}") from exc
            retry_stats["retries"] += 1
            current = replace(request, new_client_order_id=f"hl-r{attempt + 2}-{time.time_ns()}")
    raise RuntimeError("master order retry loop exhausted")


async def _cancel_master_order(
    client: AsterClient, client_order_id: str, retry_stats: dict[str, int]
) -> None:
    for attempt in range(3):
        try:
            await client.cancel_order("main", SYMBOL, orig_client_order_id=client_order_id)
            return
        except AsterError as exc:
            if exc.code == -2011:
                return
            if not _la.unknown_outcome(exc):
                raise
            retry_stats["unknown_outcomes"] += 1
            await asyncio.sleep(0.5 * (attempt + 1))
            found = await client.query_order("main", SYMBOL, orig_client_order_id=client_order_id)
            if found is None or found.status in {"CANCELED", "EXPIRED", "FILLED"}:
                retry_stats["resolved_by_query"] += 1
                return
            retry_stats["retries"] += 1
    raise RuntimeError(f"could not cancel master order {client_order_id}")


async def _follower_state(app: App, want_open: bool, want_protection: bool | None = None) -> bool:
    await asyncio.gather(*(app.executor.wait_until_idle(fr.account_id) for fr in app.followers))
    if not app._ingest_queue.empty():
        return False
    prot_types = {"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"}
    for fr in app.followers:
        positions, orders = await asyncio.gather(
            fr.client.position_risk(fr.account_id, SYMBOL),
            fr.client.open_orders(fr.account_id, SYMBOL),
        )
        if any(p.position_amt != 0 for p in positions) != want_open:
            return False
        if (
            want_protection is not None
            and bool([o for o in orders if o.type in prot_types]) != want_protection
        ):
            return False
    return True


async def _protection_complete(app: App) -> bool:
    for fr in app.followers:
        positions, orders = await asyncio.gather(
            fr.client.position_risk(fr.account_id, SYMBOL),
            fr.client.open_orders(fr.account_id, SYMBOL),
        )
        for pos in (p for p in positions if p.position_amt != 0):
            matching = [
                o
                for o in orders
                if o.type in {"STOP_MARKET", "STOP"}
                and o.client_order_id.startswith("ct")
                and o.position_side in {pos.position_side, PosSide.BOTH}
            ]
            if len(matching) != 1:
                return False
            prot = matching[0]
            if prot.type == "STOP_MARKET":
                if not prot.close_position:
                    return False
            elif prot.orig_qty != abs(pos.position_amt):
                return False
    return True


async def _wait_follower_state_with_recovery(
    app: App,
    *,
    want_open: bool,
    want_protection: bool | None,
    timeout: float,
    description: str,
    retry_stats: dict[str, int],
) -> None:
    started, recovered = time.monotonic(), False
    while time.monotonic() - started < timeout:
        if await _follower_state(app, want_open, want_protection):
            return
        if not recovered and time.monotonic() - started >= 8.0:
            mpos = [
                p
                for p in await app.master_client.position_risk("main", SYMBOL)
                if p.position_amt != 0
            ]
            if bool(mpos) == want_open:
                await app.projector.rebuild_full(app.master_client, "main")
                await app.reconciler.reconcile(
                    app.projector.state, reason=f"hybrid-load-authoritative:{description}"
                )
                retry_stats["authoritative_recoveries"] += 1
                recovered = True
        await asyncio.sleep(0.5)
    raise TimeoutError(f"timed out waiting for {description}")


def _mkt_req(
    side: Side, qty: D, pos_side: PosSide, coid: str, *, reduce_only: bool = False
) -> PlaceOrderRequest:
    return PlaceOrderRequest(
        symbol=SYMBOL,
        side=side,
        type="MARKET",
        quantity=qty,
        reduce_only=reduce_only,
        position_side=pos_side,
        new_order_resp_type="RESULT",
        new_client_order_id=coid[:36],
    )


async def _run_cycle(
    app: App,
    cycle: int,
    tag: str,
    quantity: D,
    tick_size: D,
    step_size: D,
    min_qty: D,
    pos_side: PosSide,
    hedge: bool,
    retry_stats: dict[str, int],
) -> None:
    main = app.master_client

    def _ns() -> str:
        return f"{time.time_ns() % 10**9:09d}"

    await _submit_master_order(
        main, _mkt_req(Side.BUY, quantity, pos_side, f"hl-{tag}-o{cycle}-{_ns()}"), retry_stats
    )

    async def _has_main() -> bool:
        return any(
            p.symbol == SYMBOL and p.position_amt != 0
            for p in await main.position_risk("main", SYMBOL)
        )

    await _lm.wait_for(_has_main, STEP_TIMEOUT, f"main open cycle {cycle}", interval=0.5)
    (pos,) = [p for p in await main.position_risk("main", SYMBOL) if p.position_amt != 0]
    stop_price = _snap_down(pos.entry_price - STOP_DISTANCE, tick_size)
    live_stop_coid = await _submit_master_order(
        main,
        PlaceOrderRequest(
            symbol=SYMBOL,
            side=Side.SELL,
            type="STOP_MARKET",
            quantity=abs(pos.position_amt),
            stop_price=stop_price,
            reduce_only=not hedge,
            position_side=pos_side,
            working_type="MARK_PRICE",
            new_client_order_id=f"hl-{tag}-s{cycle}-{_ns()}"[:36],
        ),
        retry_stats,
    )
    for stage, req in (
        ("open", None),
        (
            "reduce",
            _mkt_req(
                Side.SELL,
                _snap_down(abs(pos.position_amt) / 2, step_size),
                pos_side,
                f"hl-{tag}-r{cycle}-{_ns()}",
                reduce_only=not hedge,
            ),
        ),
        (
            "grow",
            _mkt_req(
                Side.BUY,
                _snap_down(abs(pos.position_amt) / 2, step_size),
                pos_side,
                f"hl-{tag}-g{cycle}-{_ns()}",
            ),
        ),
    ):
        if req is not None:
            assert req.quantity is not None and req.quantity >= min_qty, (
                f"resize half {req.quantity} (from {pos.position_amt}) floored below min_qty "
                f"{min_qty}: cycle {cycle} would submit dust"
            )
            await _submit_master_order(main, req, retry_stats)
        await _wait_follower_state_with_recovery(
            app,
            want_open=True,
            want_protection=True,
            timeout=STEP_TIMEOUT,
            description=f"follower {stage}/protection cycle {cycle}",
            retry_stats=retry_stats,
        )
        assert await _protection_complete(app), (
            f"incomplete follower protection after {stage}, cycle {cycle}"
        )

    (pos,) = [p for p in await main.position_risk("main", SYMBOL) if p.position_amt != 0]
    live_stop = next(
        (o for o in await main.open_orders("main", SYMBOL) if o.client_order_id == live_stop_coid),
        None,
    )
    assert live_stop is not None, f"master stop disappeared before cancel, cycle {cycle}"
    await _cancel_master_order(main, live_stop.client_order_id, retry_stats)
    await asyncio.sleep(0.5)
    await _submit_master_order(
        main,
        _mkt_req(
            Side.SELL,
            abs(pos.position_amt),
            pos_side,
            f"hl-{tag}-c{cycle}-{_ns()}",
            reduce_only=not hedge,
        ),
        retry_stats,
    )
    await _wait_follower_state_with_recovery(
        app,
        want_open=False,
        want_protection=False,
        timeout=STEP_TIMEOUT,
        description=f"follower flat cycle {cycle}",
        retry_stats=retry_stats,
    )
    assert not app._ingest_dropped, f"master ingest dropped {app._ingest_dropped} events"


async def _run_app_process_worker(db_path_str: str) -> None:
    _require_signed_load()
    settings = Settings(
        db_path=Path(db_path_str),
        log_path=Path(db_path_str).with_suffix(".worker.log"),
        shadow_accounts_enabled=True,
        shadow_auto_trigger_conditionals=False,
    )
    app = App(settings)
    await app.start()
    await _seed_shadow_leverage(app)
    print("LOAD_APP_READY", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        with contextlib.suppress(Exception):
            await app.stop()


async def _run_kill_worker(db_path_str: str, coid: str) -> None:
    _require_signed_load()
    worker_settings = Settings()
    if "testnet" not in worker_settings.rest_base_url.lower():
        raise RuntimeError("load SIGKILL worker is restricted to testnet")
    async with Database(worker_settings.db_path) as source_db:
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
        journal = Database(Path(db_path_str))
        await journal.connect()
        await journal.migrate()
        hedge = await real.get_position_mode("main")

        class _HangAfterAccepted:
            async def position_risk(self, aid: str, symbol: str | None = None) -> Any:
                return await real.position_risk(aid, symbol)

            async def place_order(self, aid: str, req: PlaceOrderRequest) -> Any:
                await real.place_order(aid, req)
                await asyncio.sleep(3600)
                raise AssertionError("kill worker survived the UNKNOWN window")

        executor = Executor(
            lambda _aid: _HangAfterAccepted(),
            CommandRepo(journal),
            OrderLinkRepo(journal),
            {},
            settings=SettingsRepo(journal),
        )
        payload = {
            "symbol": SYMBOL,
            "side": "BUY",
            "type": "MARKET",
            "quantity": format(QTY, "f"),
            "newOrderRespType": "RESULT",
        }
        if hedge:
            payload["positionSide"] = PosSide.LONG.value
        action = ExecutionAction(ActionKind.MARKET_OPEN, SYMBOL, payload, coid, None, 1, revision=5)
        await executor.submit(ExecutionPlan("main", None, [action]))
    raise AssertionError("kill worker survived accepted MARKET")


async def _assert_flat_signed(client: AsterClient, account_ids: list[str]) -> None:
    for aid in account_ids:
        nz = [p for p in await client.position_risk(aid) if p.position_amt != 0]
        assert not nz, f"{aid} not flat: {[(str(p.position_side), p.position_amt) for p in nz]}"
        orders = await client.open_orders(aid)
        assert not orders, (
            f"{aid} has leftover orders: {[(o.client_order_id, o.type) for o in orders]}"
        )


def _fmt_metrics(snapshot: dict[str, Any]) -> str:
    def pct(s: dict[str, Any]) -> str:
        return (
            f"count={s.get('count')} p50={s.get('p50')} p95={s.get('p95')} "
            f"p99={s.get('p99')} max={s.get('max')}"
        )

    return (
        f"reconcile_duration_s[{pct(snapshot['reconcile_duration_s'])}] "
        f"follower_duration_s[{pct(snapshot['follower_duration_s'])}] "
        f"request_weight_per_min={snapshot['request_weight_per_min']}"
    )


def _classified_deterministic(error: str) -> bool:
    text = (error or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if _HTTP_5XX_RE.search(lowered) or any(m in lowered for m in _AMBIGUOUS_FAILURE_MARKERS):
        return False
    if lowered.startswith(_DETERMINISTIC_VERDICT_PREFIXES):
        return True
    return bool(_CLASSIFIED_REJECT_RE.search(lowered))


def _failed_rows_healed(
    failed_rows: Any, confirmed_rows: Any, *, flat_moot_accounts: frozenset[str] = frozenset()
) -> tuple[bool, str]:
    def _payload(row: Any) -> dict[str, Any]:
        try:
            parsed = _json.loads(str(row["payload"]))
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _intent(row: Any) -> tuple[str, str, str]:
        p = _payload(row)
        return (str(p.get("side", "")), str(p.get("positionSide", "")), str(p.get("leverage", "")))

    confirmed_keys = {
        (
            str(r["account_id"]),
            str(_payload(r).get("symbol", "")),
            str(r["kind"]),
            _intent(r),
            str(r["created_at"]),
        )
        for r in confirmed_rows
    }
    problems, moot = [], 0
    for row in failed_rows:
        err = str(row["last_error"] or "")
        sym = str(_payload(row).get("symbol", ""))
        key, intent = (str(row["account_id"]), sym, str(row["kind"])), _intent(row)
        det = _classified_deterministic(err)
        if det and any(
            c[0] == key[0]
            and c[1] == key[1]
            and c[2] == key[2]
            and c[3] == intent
            and c[4] >= str(row["created_at"])
            for c in confirmed_keys
        ):
            continue
        if key[2] == "MARKET_CLOSE" and key[0] in flat_moot_accounts and det:
            moot += 1
            continue
        problems.append(
            f"{row['account_id']}/{row['kind']}/{sym}: unhealed (classified={det}, "
            f"intent={intent}, after {row['created_at']}, err={err[:80]})"
        )
    if problems:
        return False, f"unhealed FAILED rows ({len(problems)}): {problems[:5]}"
    return (
        True,
        f"all {len(failed_rows)} FAILED rows healed by later CONFIRMED rows ({moot} moot-by-flat)",
    )


async def _signed_flat_real_accounts(app: App) -> frozenset[str]:
    flat: set[str] = set()
    real_ids = ["main"] + [fr.account_id for fr in app.followers if fr.execution_mode == "REAL"]
    for aid in real_ids:
        pos, orders = await asyncio.gather(
            app.master_client.position_risk(aid, SYMBOL), app.master_client.open_orders(aid, SYMBOL)
        )
        if not [p for p in pos if p.position_amt != 0] and not orders:
            flat.add(aid)
    return frozenset(flat)


async def _initial_flat_proof(settings: Settings) -> None:
    _require_signed_load()
    settings.network_profile.require_testnet()
    reader = App(settings)
    try:
        await reader.db.connect()
        await reader.credentials.load()
        rows = await reader.db.fetchall(
            "SELECT id FROM accounts WHERE enabled=1 AND execution_mode='REAL'"
        )
        await _assert_flat_signed(reader.master_client, [str(r["id"]) for r in rows])
    finally:
        await reader.stop()


async def _cleanup_signed(settings: Settings) -> None:
    _require_signed_load()
    settings.network_profile.require_testnet()
    cleanup = App(settings)
    try:
        await cleanup.db.connect()
        await cleanup.credentials.load()
        rows = await cleanup.db.fetchall(
            "SELECT id FROM accounts WHERE enabled=1 AND execution_mode='REAL'"
        )
        ids, errors = [str(r["id"]) for r in rows], []
        for aid in ids:
            try:
                await _lm.flatten_account(cleanup.master_client, aid, symbol=SYMBOL)
            except Exception:
                errors.append(aid)
        await _assert_flat_signed(cleanup.master_client, ids)
        if errors:
            raise AssertionError(f"cleanup mutations failed for {','.join(errors)}")
    finally:
        await cleanup.stop()


def _parse_load_phases() -> tuple[Any, int, int, int, int]:
    phases = {p.strip() for p in os.getenv("CT_LOAD_PHASES", "all").split(",")}
    for alias, members in (
        ("a", ("a1", "a2", "a3")),
        ("b", ("b1", "b2", "b3")),
        ("c", ("c1", "c2")),
        ("d", ("d1", "d2")),
    ):
        if alias in phases:
            phases.update(members)

    def _want(*names: str) -> bool:
        return "all" in phases or any(n in phases for n in names)

    scale = float(os.getenv("CT_LOAD_SCALE", "1.0"))
    r_at = max(2, round(RESTART_AT * scale))
    t_at = max(r_at + 1, round(SIGTERM_AT * scale))
    k_at = max(t_at + 1, round(SIGKILL_AT * scale))
    cycles = max(k_at + 1, round(CYCLES * scale))
    return _want, r_at, t_at, k_at, cycles


def _blocks(lo: int, hi: int, tag: str, size: int = 10) -> list[tuple[str, int, int]]:
    out, cur, i = [], lo, 1
    while cur <= hi:
        nxt = min(cur + size - 1, hi)
        out.append((f"{tag}{i}", cur, nxt))
        cur, i = nxt + 1, i + 1
    return out


async def _cmd_keys(app: App) -> set[str]:
    return {
        str(r["command_key"])
        for r in await app.db.fetchall("SELECT command_key FROM execution_commands")
    }


async def _wait_flat_load(app: App, desc: str, retry_stats: dict[str, int]) -> None:
    await _wait_follower_state_with_recovery(
        app,
        want_open=False,
        want_protection=False,
        timeout=STEP_TIMEOUT,
        description=desc,
        retry_stats=retry_stats,
    )


async def _assert_no_replay(app: App, keys_before: set[str], fills_before: int, label: str) -> None:
    assert await _cmd_keys(app) == keys_before, f"{label} replayed commands (duplicate mutations)"
    fills_after = len(await app.master_client.all_orders("main", SYMBOL, limit=1000))
    assert fills_after == fills_before, (
        f"{label} issued exchange orders: {fills_before} -> {fills_after}"
    )


async def test_hybrid_load_real_plus_shadow(tmp_path: Path) -> None:
    settings, followers, shadows = await _prepare_scratch(tmp_path)
    assert 3 <= len(followers) <= 5, (
        f"expected 3-5 REAL followers, got {len(followers)}: {followers}"
    )
    assert len(shadows) == N_SHADOW, f"expected {N_SHADOW} SHADOW slots, got {len(shadows)}"
    retry_stats = dict.fromkeys(
        (
            "unknown_outcomes",
            "resolved_by_query",
            "resolved_by_position",
            "partial_residuals",
            "retries",
            "authoritative_recoveries",
        ),
        0,
    )
    phase_metrics: list[str] = []
    _want, _restart_at, _sigterm_at, _sigkill_at, _cycles = _parse_load_phases()
    db_path_str = str(settings.db_path)

    await _initial_flat_proof(settings)
    app: App | None = None
    try:
        app = await _boot(settings)
        real_ids = [fr.account_id for fr in app.followers if fr.execution_mode == "REAL"]
        assert len(app.followers) == len(followers) + N_SHADOW
        for aid in ["main", *real_ids]:
            positions = await app.master_client.position_risk(aid, SYMBOL)
            orders = await app.master_client.open_orders(aid, SYMBOL)
            assert not [p for p in positions if p.position_amt != 0] and not orders, (
                f"preflight refused: {aid} is not flat/order-free "
                f"(positions={[str(p.position_amt) for p in positions]}, orders={len(orders)}); "
                "flatten testnet accounts before the load gate"
            )
        usdt = next(
            (b.balance for b in await app.master_client.balance("main") if b.asset == "USDT"),
            D("0"),
        )
        if usdt < BALANCE_FLOOR_USDT:
            pytest.skip(
                f"insufficient testnet balance for the load gate: measured {usdt} USDT "
                f"< {BALANCE_FLOOR_USDT} USDT floor on main"
            )
        filters = (await app.master_client.exchange_info(force=True)).tradable_filters()[SYMBOL]
        quantity = _snap_down(QTY, filters.step_size)
        assert quantity >= filters.min_qty, (
            f"quantity {quantity} below min_qty {filters.min_qty} (step {filters.step_size})"
        )
        pos_side = await _lm.position_side(app.master_client)
        hedge = pos_side == PosSide.LONG

        async def run_range(start: int, stop: int, tag: str) -> None:
            assert app is not None
            for cycle in range(start, stop + 1):
                await _run_cycle(
                    app,
                    cycle,
                    tag,
                    quantity,
                    filters.tick_size,
                    filters.step_size,
                    filters.min_qty,
                    pos_side,
                    hedge,
                    retry_stats,
                )

        for name, lo, hi in _blocks(1, _restart_at, "a"):
            if _want(name):
                await run_range(lo, hi, name)

        if _want("restart"):
            keys_before = await _cmd_keys(app)
            fills_before = len(await app.master_client.all_orders("main", SYMBOL, limit=1000))
            await app.stop()
            app = await _boot(settings)
            await _wait_flat_load(app, "resume converges flat after graceful restart", retry_stats)
            in_flight = await app.db.fetchall(
                "SELECT command_key FROM execution_commands "
                "WHERE status IN ('UNKNOWN','SENDING','SUBMITTED')"
            )
            assert not in_flight, (
                f"in-flight rows survived graceful restart: {[dict(r) for r in in_flight]}"
            )
            await _assert_no_replay(app, keys_before, fills_before, "graceful restart")
            phase_metrics.append(f"post-restart: {_fmt_metrics(app.metrics_snapshot())}")

        for name, lo, hi in _blocks(_restart_at + 1, _sigterm_at, "b"):
            if _want(name):
                await run_range(lo, hi, name)

        if _want("sigterm"):
            await _wait_flat_load(app, "flat before SIGTERM window", retry_stats)
            keys_before = await _cmd_keys(app)
            fills_before = len(await app.master_client.all_orders("main", SYMBOL, limit=1000))
            await app.stop()
            root = str(Path(__file__).resolve().parents[2])
            prev = os.environ.get("PYTHONPATH", "")
            sub_env = {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{prev}" if prev else root}
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).resolve()),
                "--load-app-process",
                db_path_str,
                env=sub_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                assert worker.stdout is not None
                deadline = time.monotonic() + STEP_TIMEOUT
                while True:
                    rem = deadline - time.monotonic()
                    assert rem > 0, "App worker failed to boot: LOAD_APP_READY not seen in time"
                    line = await asyncio.wait_for(worker.stdout.readline(), timeout=rem)
                    if not line:
                        pytest.fail("App worker stdout closed before LOAD_APP_READY")
                    if line.decode(errors="replace").strip() == "LOAD_APP_READY":
                        break
                worker.terminate()
                try:
                    await asyncio.wait_for(worker.wait(), timeout=30)
                except TimeoutError:
                    worker.kill()
                    await worker.wait()
                    pytest.fail("SIGTERM App worker did not exit after SIGTERM")
                assert worker.returncode == -signal.SIGTERM, (
                    f"SIGTERM worker exit {worker.returncode} is not SIGTERM"
                )
            finally:
                if worker.returncode is None:
                    worker.kill()
                    await worker.wait()
            app = await _boot(settings)
            await _wait_flat_load(app, "resume converges flat after SIGTERM", retry_stats)
            await _assert_no_replay(app, keys_before, fills_before, "SIGTERM recovery")
            phase_metrics.append(f"post-sigterm: {_fmt_metrics(app.metrics_snapshot())}")

        for name, lo, hi in _blocks(_sigterm_at + 1, _sigkill_at, "c"):
            if _want(name):
                await run_range(lo, hi, name)

        if _want("sigkill"):
            await _wait_flat_load(app, "flat before SIGKILL window", retry_stats)
            kill_coid = f"hl-kill-{time.time_ns() % 10**12:012d}"[:36]
            kill_t0_ms = time.time_ns() // 1_000_000 - 60_000
            await app.stop()
            root = str(Path(__file__).resolve().parents[2])
            prev = os.environ.get("PYTHONPATH", "")
            sub_env = {**os.environ, "PYTHONPATH": f"{root}{os.pathsep}{prev}" if prev else root}
            killer = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).resolve()),
                "--load-kill-worker",
                db_path_str,
                kill_coid,
                env=sub_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:

                async def _sending_visible() -> bool:
                    with contextlib.suppress(Exception):
                        async with Database(Path(db_path_str)) as db:
                            rows = await db.fetchall(
                                "SELECT command_key FROM execution_commands "
                                "WHERE status IN ('SENDING','UNKNOWN','SUBMITTED')"
                            )
                            return bool(rows)
                    return False

                deadline = time.monotonic() + STEP_TIMEOUT
                while time.monotonic() < deadline:
                    if await _sending_visible():
                        break
                    await asyncio.sleep(0.5)
                else:
                    pytest.fail("SIGKILL worker never reached the UNKNOWN window")
                killer.kill()
                await killer.wait()
                assert killer.returncode == -signal.SIGKILL, (
                    f"SIGKILL worker exit {killer.returncode} is not SIGKILL"
                )
                async with Database(Path(db_path_str)) as journal:
                    commands = CommandRepo(journal)
                    in_flight_rows = await commands.in_flight()
                    assert len(in_flight_rows) == 1, (
                        f"expected exactly one in-flight row after SIGKILL, "
                        f"got {len(in_flight_rows)}"
                    )
                    row = in_flight_rows[0]
                    assert row["status"] == "SENDING", (
                        f"unexpected in-flight status {row['status']}"
                    )
                    kill_row_coid = str(row["client_order_id"])
                    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as r_http:
                        r_client = AsterClient(
                            r_http,
                            app.cfg.rest_base_url,
                            RateLimits(
                                app.cfg.weight_limit_per_min,
                                app.cfg.orders_limit_per_min,
                                app.cfg.orders_limit_per_10s,
                            ),
                            app.credentials,
                            app.credentials,
                            NonceStore(journal),
                            dry_run=False,
                        )
                        report = await resolve_boot_unknowns(
                            lambda _aid: r_client, commands, OrderLinkRepo(journal)
                        )
                        if report.unresolved:
                            await asyncio.sleep(15)
                            report = await resolve_boot_unknowns(
                                lambda _aid: r_client, commands, OrderLinkRepo(journal)
                            )
                    assert report.confirmed == 1 and report.unresolved == 0, (
                        f"boot recovery must replay the same command_key once: {report!r}"
                    )
                    recovered = await commands.get(str(row["command_key"]))
                    assert recovered is not None and recovered["status"] == "CONFIRMED"
            finally:
                if killer.returncode is None:
                    killer.kill()
                    await killer.wait()
            app = await _boot(settings)
            matches = [
                o
                for o in await app.master_client.all_orders("main", SYMBOL, limit=1000)
                if o.client_order_id == kill_row_coid and o.update_time >= kill_t0_ms
            ]
            assert len(matches) == 1, (
                f"SIGKILL recovery must leave a single economic fill for {kill_row_coid}, "
                f"got {len(matches)}"
            )
            with contextlib.suppress(Exception):
                await _lm.flatten_account(app.master_client, "main", symbol=SYMBOL)
            await _wait_flat_load(app, "resume converges flat after SIGKILL", retry_stats)
            phase_metrics.append(f"post-sigkill: {_fmt_metrics(app.metrics_snapshot())}")

        for name, lo, hi in _blocks(_sigkill_at + 1, _cycles, "d"):
            if _want(name):
                await run_range(lo, hi, name)

        if _want("d"):
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as tail_http:
                tail_client = _lm.audit_client(app, tail_http)
                tail_report = await resolve_boot_unknowns(
                    lambda _aid: tail_client, CommandRepo(app.db), OrderLinkRepo(app.db)
                )
                phase_metrics.append(f"tail-resolve: {tail_report!r}")

        if _want("audit"):
            status_rows = await app.db.fetchall(
                "SELECT status, COUNT(*) AS n FROM execution_commands GROUP BY status"
            )
            counts = {str(r["status"]): int(r["n"]) for r in status_rows}
            stuck = {s: n for s, n in counts.items() if s in ("SENDING", "UNKNOWN", "SUBMITTED")}
            assert not stuck, f"unresolved journal rows remain: {stuck} (full counts: {counts})"
            failed_rows = await app.db.fetchall(
                "SELECT account_id, kind, payload, last_error, created_at "
                "FROM execution_commands WHERE status='FAILED' ORDER BY created_at"
            )
            confirmed_rows = await app.db.fetchall(
                "SELECT account_id, kind, payload, created_at FROM execution_commands "
                "WHERE status='CONFIRMED'"
            )
            healed_ok, healed_detail = _failed_rows_healed(failed_rows, confirmed_rows)
            if not healed_ok:
                moot_ids = await _signed_flat_real_accounts(app)
                healed_ok, healed_detail = _failed_rows_healed(
                    failed_rows, confirmed_rows, flat_moot_accounts=moot_ids
                )
                phase_metrics.append(f"healed-second-pass: {healed_detail}")
            assert healed_ok, healed_detail
            keys = [
                str(r["command_key"])
                for r in await app.db.fetchall("SELECT command_key FROM execution_commands")
            ]
            assert len(keys) == len(set(keys)), "duplicate command_key rows in the journal"
            assert not app._ingest_dropped, f"master ingest dropped {app._ingest_dropped} events"

            snapshot = app.metrics_snapshot()
            for series_key in ("reconcile_duration_s", "follower_duration_s"):
                series = snapshot.get(series_key)
                assert isinstance(series, dict), (
                    f"{series_key} missing from metrics snapshot: {snapshot!r}"
                )
                for q in ("p50", "p95", "p99"):
                    assert series.get(q) is not None, (
                        f"{series_key}.{q} is None; snapshot={_fmt_metrics(snapshot)}; "
                        f"phases={phase_metrics}"
                    )
                assert series.get("count", 0) > 0, (
                    f"{series_key} recorded zero samples; snapshot={_fmt_metrics(snapshot)}; "
                    f"phases={phase_metrics}"
                )
            assert isinstance(snapshot.get("request_weight_per_min"), int), (
                f"request_weight_per_min missing; snapshot={snapshot!r}"
            )
            phase_metrics.append(f"final: {_fmt_metrics(snapshot)}")
            print(f"LOAD_METRICS {_fmt_metrics(snapshot)}", flush=True)
    finally:
        try:
            if app is not None:
                await app.stop()
        finally:
            await _cleanup_signed(settings)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--load-kill-worker":
        asyncio.run(_run_kill_worker(sys.argv[2], sys.argv[3]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--load-app-process":
        asyncio.run(_run_app_process_worker(sys.argv[2]))
    else:
        raise SystemExit(
            "usage: test_pre_mainnet_load_live.py --load-app-process <db_path> | "
            "--load-kill-worker <db_path> <coid>"
        )
