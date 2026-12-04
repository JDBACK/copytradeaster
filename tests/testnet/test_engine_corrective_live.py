"""Corrective qualification over signed Testnet state (never mainnet)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from copytradeaster.app import App
from copytradeaster.aster.trading_api import AsterClient, AsterError, PlaceOrderRequest
from copytradeaster.domain.models import (
    ActionKind,
    PosSide,
    RiskPolicy,
    Side,
    SkipReason,
    TargetState,
)
from copytradeaster.master.projector import MasterDelta
from copytradeaster.trading.planner import build_plan
from copytradeaster.trading.reconciler import ReconcileReport
from tests.testnet.support.live_matrix import audit_client, flatten_account, prepare_scratch

pytestmark = pytest.mark.testnet
SYMBOLS = ("BTCUSDT", "ETHUSDT")


async def _open_positions(client: AsterClient, aid: str) -> list:
    return [p for p in await client.position_risk(aid) if p.position_amt]


@dataclass
class Campaign:
    app: App
    http: httpx.AsyncClient
    followers: list[str]
    output: Path
    evidence: dict = field(default_factory=dict)

    @property
    def audit(self) -> AsterClient:
        return audit_client(self.app, self.http)

    async def quiesce(self) -> None:
        await self.app.coordinator.pause_barrier()
        for name in ("_sweep_task", "_master_recovery_task", "_leverage_task"):
            if (task := getattr(self.app, name, None)) is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                setattr(self.app, name, None)
        await self.app.settings.set_flag("allow_new_entries", "true")
        assert self.app._stream_connected

    async def restart(self, **cfg_updates) -> None:
        cfg = self.app.cfg.model_copy(update=cfg_updates) if cfg_updates else self.app.cfg
        await self.app.stop()
        self.app = App(cfg)
        await self.app.start()
        await self.quiesce()

    async def refresh(self, settle_attempts: int = 6):
        for _ in range(max(1, settle_attempts)):
            try:
                published = await self.app._establish_master_boundary("corrective-settle")
            except RuntimeError:
                published = False
            if published and self.app._master_entry_admitted():
                return self.app.projector.state
            await asyncio.sleep(2.0)
        return self.app.projector.state

    async def recompute(self, runtime=None, *, state=None) -> int:
        state = state if state is not None else await self.refresh()
        runtime = runtime or self.app.follower_registry.get(self.followers[0])
        assert runtime is not None
        return await self.app.coordinator._recompute_follower(
            runtime, MasterDelta(frozenset({"*"}), state), master_fresh=True
        )

    async def settled_targets(self, aid, *, attempts: int = 12):
        last = None
        for _ in range(max(1, attempts)):
            master, actual = await self.refresh(), await self.snapshot()
            runtime = self.app.follower_registry.get(aid)
            policy = await self.app.settings.get_policy(aid)
            targets, skips = await self.app.coordinator.targets_for(
                aid, master, actual, policy, client=runtime.client
            )
            last = (master, actual, targets, skips)
            if not any(s.reason == SkipReason.PAUSED for s in skips):
                return last
            await asyncio.sleep(2.0)
        assert last is not None
        return last

    async def snapshot(self):
        runtime = self.app.follower_registry.get(self.followers[0])
        assert runtime is not None
        return await self.app.coordinator.snapshot_follower(runtime)

    async def converge(self) -> None:
        zeros = 0
        for _ in range(20):
            zeros = zeros + 1 if await self.recompute() == 0 else 0
            if zeros == 3:
                return
            await asyncio.sleep(1)
        raise AssertionError("three authoritative zero-action evaluations were not reached")

    async def open_master(self, symbol: str, leg: PosSide, distance_pct: D) -> None:
        filters = self.app._filters_cache[symbol]
        qty = max(filters.min_qty, D("0.002") if symbol == "BTCUSDT" else D("0.02"))
        stamp, is_long = str(time.time_ns()), leg == PosSide.LONG
        await self.audit.place_order(
            "main",
            PlaceOrderRequest(
                symbol,
                Side.BUY if is_long else Side.SELL,
                "MARKET",
                qty,
                position_side=leg,
                new_client_order_id=f"corrective-open-{stamp}"[:36],
                new_order_resp_type="RESULT",
            ),
        )
        pos = next(
            p
            for p in await self.audit.position_risk("main", symbol)
            if p.position_side == leg and p.position_amt != 0
        )
        raw = pos.mark_price * (D(1) - distance_pct if is_long else D(1) + distance_pct)
        rounding = ROUND_FLOOR if is_long else ROUND_CEILING
        level = (raw / filters.tick_size).to_integral_value(rounding=rounding) * filters.tick_size
        await self.audit.place_order(
            "main",
            PlaceOrderRequest(
                symbol,
                Side.SELL if is_long else Side.BUY,
                "STOP_MARKET",
                stop_price=level,
                close_position=True,
                position_side=leg,
                working_type="MARK_PRICE",
                new_client_order_id=f"corrective-stop-{stamp}"[:36],
            ),
        )

    def save(self) -> None:
        self.output.write_text(json.dumps(self.evidence, indent=2, default=str) + "\n")


async def _flat_proof(client: AsterClient, accounts: list[str]) -> dict:
    proof = {}
    for aid in accounts:
        positions, orders = await _open_positions(client, aid), await client.open_orders(aid)
        proof[aid] = {"positions": len(positions), "orders": len(orders)}
        assert not positions and not orders, (
            f"{aid}: expected initially/finally flat, got {proof[aid]}"
        )
    return proof


async def _cleanup(case: Campaign, accounts: list[str]) -> None:
    await case.app.stop()
    await case.app.db.connect()
    for attempt in range(3):
        for aid in accounts:
            for order in await case.audit.open_orders(aid):
                with contextlib.suppress(AsterError):
                    await case.audit.cancel_order(
                        aid, order.symbol, orig_client_order_id=order.client_order_id
                    )
            for pos in await _open_positions(case.audit, aid):
                req = PlaceOrderRequest(
                    pos.symbol,
                    Side.SELL if pos.position_amt > 0 else Side.BUY,
                    "MARKET",
                    abs(pos.position_amt),
                    position_side=pos.position_side,
                    reduce_only=pos.position_side == PosSide.BOTH,
                    new_client_order_id=f"corrective-flat-{time.time_ns()}"[:36],
                    new_order_resp_type="RESULT",
                )
                with contextlib.suppress(AsterError):
                    await case.audit.place_order(aid, req)
        try:
            case.evidence["final_flat"] = await _flat_proof(case.audit, accounts)
            await asyncio.sleep(1)
            case.evidence["final_flat_second"] = await _flat_proof(case.audit, accounts)
            return
        except AssertionError:
            if attempt == 2:
                raise
            await asyncio.sleep(1)


@pytest.fixture
async def campaign(tmp_path):
    settings, followers = await prepare_scratch(
        tmp_path,
        "engine-corrective",
        max_followers=2,
        symbol_whitelist=list(SYMBOLS),
        follower_snapshot_symbols=[],
        operator_max_leverage=20,
        max_total_risk_pct=D("0.04"),
    )
    settings.network_profile.require_testnet()
    http = httpx.AsyncClient(timeout=15)
    case = Campaign(App(settings), http, followers, tmp_path / "evidence.json")
    accounts, owned, original_leverage = ["main", *followers], False, {}
    try:
        await case.app.db.connect()
        await case.app.credentials.load()
        case.evidence["initial_flat"] = await _flat_proof(case.audit, accounts)
        owned = True
        for aid in followers:
            for symbol in SYMBOLS:
                rows = await case.audit.position_risk(aid, symbol)
                values = {int(p.leverage) for p in rows if int(p.leverage) > 0}
                if len(values) == 1:
                    original_leverage[(aid, symbol)] = values.pop()
            await case.app.settings.upsert_policy(RiskPolicy(D("0.02"), 20, D("0.05")), aid)
        await case.app.start()
        await case.quiesce()
        for aid in followers:
            prepared = await case.app.leverage.prepare_account(aid, SYMBOLS)
            assert not prepared.failed, prepared.failed
        yield case
    finally:
        try:
            if owned:
                await _cleanup(case, accounts)
                for (aid, symbol), leverage in original_leverage.items():
                    await case.audit.set_leverage(aid, symbol, leverage)
            else:
                await case.app.stop()
        finally:
            case.save()
            await http.aclose()
            await case.app.db.close()


async def test_shared_hedge_leverage_rejection_retry_and_worker_restart(campaign):
    c = campaign
    await c.open_master("BTCUSDT", PosSide.LONG, D("0.06"))
    await c.open_master("BTCUSDT", PosSide.SHORT, D("0.01"))
    state, actual, targets, _ = await c.settled_targets(c.followers[0])
    runtime = c.app.follower_registry.get(c.followers[0])
    live_targets = [t for t in targets if t.qty != 0]
    c.evidence["asymmetric_targets"] = [(t.key.pos_side, t.qty, t.leverage) for t in targets]
    ceilings = [
        min(
            20,
            int(
                p.mark_price // (abs(p.mark_price - p.stop.stop_price) + p.mark_price * D("0.015"))
            ),
        )
        for p in state.positions.values()
        if p.qty and p.stop is not None
    ]
    c.evidence["individual_stop_ceilings"] = ceilings
    if len(live_targets) != 2 or len(set(ceilings)) != 2:
        pytest.skip("balance/configuration did not exercise asymmetric ceilings; see evidence")
    plan = build_plan(
        actual,
        TargetState(runtime.account_id, targets),
        c.app._filters_cache,
        lambda _k, _s, n: f"ct-corrective-{n}",
    )
    leverages = [a for a in plan.actions if a.kind == ActionKind.SET_LEVERAGE]
    assert len(leverages) == 1
    wanted = min(ceilings)
    assert leverages[0].payload["leverage"] == str(wanted)

    class RejectedLeverage:
        def __init__(self, inner):
            self.inner, self.attempts = inner, 0

        def __getattr__(self, name):
            return getattr(self.inner, name)

        async def set_leverage(self, *args):
            self.attempts += 1
            raise AsterError(-4028, "injected authoritative leverage rejection")

    fault = RejectedLeverage(runtime.client)
    rejected_runtime = replace(runtime, client=fault)
    assert await c.recompute(rejected_runtime) > 0 and await c.recompute(rejected_runtime) > 0
    assert fault.attempts == 2 and not await _open_positions(c.audit, runtime.account_id)
    await c.converge()
    before = await c.snapshot()
    assert len([p for p in before.positions.values() if p.qty]) == 2
    assert before.symbol_leverages["BTCUSDT"] == wanted
    for _ in range(2):
        await c.app.leverage._maintain_once()
    assert (await c.snapshot()).symbol_leverages["BTCUSDT"] == wanted

    await c.restart()
    await c.converge()
    after = await c.snapshot()
    assert after.symbol_leverages["BTCUSDT"] == wanted
    assert {k: p.qty for k, p in after.positions.items() if p.qty} == {
        k: p.qty for k, p in before.positions.items() if p.qty
    }
    c.evidence["leverage_before_after_restart"] = [wanted, after.symbol_leverages["BTCUSDT"]]


@pytest.mark.parametrize("constraint", ["risk", "margin"])
async def test_account_budget_on_two_real_symbols(campaign, constraint):
    c, aid = campaign, campaign.followers[0]
    if constraint == "margin":
        c.app.coordinator._operator_max_leverage = c.app.leverage._operator_max_leverage = 2
        risk, distance = D("0.01"), D("0.01")
    else:
        risk, distance = D("0.03"), D("0.03")
    await c.app.settings.upsert_policy(RiskPolicy(risk, 20, D("0.05")), aid)
    await c.app.leverage.prepare_account(aid, SYMBOLS)
    for symbol in SYMBOLS:
        await c.open_master(symbol, PosSide.LONG, distance)
    master, before, targets, skips = await c.settled_targets(aid)
    c.evidence["budget_targets"] = [(t.key.symbol, t.qty, t.leverage) for t in targets]
    assert not skips, skips
    nonzero = [t for t in targets if t.qty]
    assert len(nonzero) == 2, "both real symbols are required for this gate"
    fee_pct = c.app.cfg.fee_buffer_pct
    risk_sum = sum(
        (
            abs(t.qty)
            * (
                abs(master.positions[t.key].mark_price - t.stop_price)
                + master.positions[t.key].mark_price * fee_pct
            )
            for t in nonzero
        ),
        D(0),
    )
    margin_sum = sum(
        (abs(t.qty) * master.positions[t.key].mark_price / t.leverage for t in nonzero), D(0)
    )
    assert risk_sum <= before.equity_usdt * c.app.cfg.max_total_risk_pct
    assert margin_sum <= before.available_usdt * D("0.8")
    if constraint == "risk":
        assert risk * 2 > c.app.cfg.max_total_risk_pct
    else:
        assert margin_sum > before.available_usdt * D("0.6"), "margin clamp was not exercised"
    planned = {t.key: abs(t.qty) for t in nonzero}
    await c.recompute(state=master)
    after = await c.snapshot()
    for key, quantity in planned.items():
        leg = after.positions[key]
        assert D(0) < abs(leg.qty) <= quantity and leg.stop is not None and leg.stop.close_position
    c.evidence["budget"] = {
        "planned_stop_risk": risk_sum,
        "planned_margin": margin_sum,
        "equity": before.equity_usdt,
        "available": before.available_usdt,
        "signed_quantities": {str(k): p.qty for k, p in after.positions.items() if p.qty},
    }


async def test_shared_liquidation_quote_uses_mark_geometry(campaign):
    c = campaign
    await c.open_master("BTCUSDT", PosSide.LONG, D("0.03"))
    await c.open_master("BTCUSDT", PosSide.SHORT, D("0.02"))
    await c.converge()
    legs = [p for p in (await c.snapshot()).positions.values() if p.qty]
    assert len(legs) == 2 and all(p.stop is not None for p in legs)
    observed = []
    for leg in legs:
        liq, mark, stop = leg.liquidation_price, leg.mark_price, leg.stop.stop_price
        short = leg.key.pos_side == PosSide.SHORT
        adverse = liq > 0 and (liq >= mark if short else liq <= mark)
        expected = adverse and (liq <= stop * D("1.005") if short else liq >= stop * D("0.995"))
        assert c.app.coordinator._liquidation_violated(leg, stop) == expected
        observed.append(
            {
                "leg": leg.key.pos_side,
                "entry": leg.entry_price,
                "mark": mark,
                "liquidation": liq,
                "stop": stop,
                "violation": expected,
            }
        )
    c.evidence["liquidation_geometry"] = observed
    if not any(row["liquidation"] > 0 for row in observed):
        pytest.skip("exchange exposed no nonzero liquidation geometry; see signed evidence")


async def test_real_registration_cap_is_atomic_and_boot_keeps_close_only_accounts(campaign):
    c = campaign
    if len(c.followers) < 2:
        pytest.skip("two provisioned REAL followers required for the registration race")
    registry = c.app.follower_registry
    for aid in c.followers:
        await registry.unpublish(aid, expected=registry.get(aid))
    registry._max_real_followers = 1
    results = await asyncio.gather(
        *(c.app.register_follower(aid) for aid in c.followers), return_exceptions=True
    )
    assert sum(isinstance(r, ValueError) for r in results) == len(c.followers) - 1
    assert len(registry.snapshot()) == 1
    winner = registry.snapshot()[0]
    await c.open_master("BTCUSDT", PosSide.LONG, D("0.03"))
    await c.recompute(winner)
    before = await _open_positions(c.audit, winner.account_id)
    assert before, "a real protected position is required to test close-only boot"
    original_qty = sum((abs(p.position_amt) for p in before), D(0))

    await c.restart(max_followers=1)
    assert len(c.app.followers) == len(c.followers) and not c.app._master_entry_admitted()
    for runtime in c.app.followers:
        await c.recompute(runtime)
        live = await _open_positions(c.audit, runtime.account_id)
        if runtime.account_id == winner.account_id:
            assert D(0) < sum((abs(p.position_amt) for p in live), D(0)) <= original_qty
        else:
            assert not live
    await flatten_account(c.audit, "main")
    for runtime in c.app.followers:
        await c.recompute(runtime)
        assert not await _open_positions(c.audit, runtime.account_id)
    c.evidence["cap"] = {
        "configured": 1,
        "retained_at_boot": len(c.app.followers),
        "new_entries": 0,
    }


async def test_full_reconcile_health_after_saturated_journal(campaign):
    c, aid = campaign, campaign.followers[0]
    async with c.app.db.transaction() as conn:
        await conn.executemany(
            "INSERT INTO execution_commands("
            "command_key,account_id,kind,payload,status,created_at,updated_at) "
            "VALUES(?,?,'PLACE_STOP','{}','CONFIRMED','2000-01-01','2000-01-01')",
            [(f"corrective-history-{i}", aid) for i in range(10001)],
        )
    await c.open_master("BTCUSDT", PosSide.LONG, D("0.03"))
    before = len(await c.app.commands.recent(10000))
    count = await c.recompute()
    after = len(await c.app.commands.recent(10000))
    assert before == after == 10000 and count > 0
    c.evidence["saturation"] = {
        "bounded_before": before,
        "bounded_after": after,
        "evaluated_actions": count,
    }
    for _ in range(20):
        counts = {r.account_id: await c.recompute(r) for r in c.app.followers}
        if all(v == 0 for v in counts.values()):
            break
        await asyncio.sleep(1)
    else:
        raise AssertionError("followers did not converge to an empty evaluated plan")
    await c.app.leverage._maintain_once()
    await c.app.settings.set_flag("degraded", "corrective-health-proof")
    await c.app._publish_master_ready(
        was_ready=True, stream_epoch=c.app._stream_epoch, event_seq=c.app._master_event_seq
    )
    assert await c.app.settings.get_flag("degraded_reason") == "corrective-health-proof"
    assert await c.app._sweep_hold_reason(ReconcileReport(per_account=counts)) is None
    assert (
        await c.app._sweep_hold_reason(ReconcileReport(per_account=counts, authoritative=False))
        == "scoped-snapshot"
    )
    await c.app.coordinator.resume_after_pause()
    try:
        for _ in range(5):
            await c.app._establish_master_boundary("corrective-authoritative-proof")
            if await c.app.settings.get_flag("degraded_reason") == "":
                break
            await asyncio.sleep(1)
        else:
            raise AssertionError("authoritative zero-action boundary did not clear degraded")
    finally:
        await c.app.coordinator.pause_barrier()
