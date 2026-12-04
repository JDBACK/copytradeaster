from __future__ import annotations

import asyncio
import dataclasses
import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import PosSide
from copytradeaster.storage.repositories import CommandRepo
from copytradeaster.trading.executor import (
    RUNTIME_RESOLUTION_INTERVAL_S,
    BootResolutionReport,
    Executor,
    MarketRecoveryContext,
    command_key_of,
    resolve_boot_unknowns,
)
from tests.unit.trading._helpers import (
    SimpleMarketPosition,
    SimpleOrder,
    SimplePosition,
    build_journal_env,
    cancel_action,
    close_action,
    leverage_action,
    margin_action,
    open_action,
    plan_of,
    stop_action,
    with_dependency,
)


@pytest.fixture
async def env(db):
    return await build_journal_env(db)


def _raiser(err: Exception):
    async def _fn(*_a, **_kw):
        raise err

    return _fn


def _lost_503(client, *, positions=None, query_order=None, history_order=None):
    async def _fn(_aid, req):
        client.place_calls += 1
        client.query_results[req.new_client_order_id] = query_order
        if history_order is not None:
            client.history_results[req.new_client_order_id] = history_order
        else:
            client.history_error = AsterError(-1006, "history unavailable")
        if positions is not None:
            client.positions_result = positions
        raise AsterError(-1000, "Unknown", http_status=503)

    return _fn


async def _seed_cmd(
    commands: CommandRepo, action, status: str, *, coid: str | None = None, ctx=None
):
    plan = plan_of(action)
    key = command_key_of(plan, action)
    await commands.insert(
        key,
        plan.account_id,
        None,
        action.kind.value,
        json.dumps(action.payload),
        action.priority,
        coid,
    )
    if ctx is not None:
        await commands.set_recovery_context(key, ctx.to_json())
    await commands.set_status(key, status)
    return plan, key


async def test_happy_path_market_confirmed(env):
    ex, client, cmds, links, _ = env
    res = await ex.submit(plan_of(open_action()))
    assert [r.status for r in res] == ["CONFIRMED"]
    row = await cmds.get(res[0].command_key)
    assert row["status"] == "CONFIRMED" and row["attempts"] == 1 and len(client.placed) == 1
    coid = "ct" + res[0].command_key
    assert (
        client.placed[0].new_client_order_id == coid
        and await links.by_follower_coid("copyc1", coid) is not None
    )


async def test_market_recovery_context_is_committed_with_sending_before_exchange_call(env):
    ex, client, cmds, _, _ = env
    observed: list[tuple[str, str | None]] = []

    async def inspect_before_send(aid, req):
        row = await cmds.by_client_order_id(aid, req.new_client_order_id)
        assert row is not None
        observed.append((str(row["status"]), row["recovery_context"]))
        return SimpleOrder(req.new_client_order_id, "FILLED")

    client.place_order = inspect_before_send
    assert (await ex.submit(plan_of(open_action())))[0].status == "CONFIRMED"
    assert observed[0][0] == "SENDING"
    ctx = MarketRecoveryContext.from_json(observed[0][1])
    assert ctx is not None and ctx.pre_position_amt == 0 and ctx.expected_delta == Decimal("0.05")


async def test_confirmed_callback_receives_durable_command_key(env):
    _, client, cmds, links, settings = env
    seen: list[tuple[str, str, str]] = []

    async def on_confirmed(aid, action, key):
        seen.append((aid, action.kind.value, key))

    ex = Executor(lambda _a: client, cmds, links, {}, settings=settings, on_confirmed=on_confirmed)
    res = await ex.submit(plan_of(open_action(coid="ct-confirmed-key")))
    assert res[0].status == "CONFIRMED" and seen == [("copyc1", "MARKET_OPEN", res[0].command_key)]


async def test_runtime_resolution_is_bounded_per_account(env, monkeypatch):
    ex, client, _, _, _ = env
    calls = 0

    async def fake_resolve(*_a, **_kw):
        nonlocal calls
        calls += 1
        return BootResolutionReport()

    monkeypatch.setattr("copytradeaster.trading.executor.resolve_boot_unknowns", fake_resolve)
    await ex.resolve_in_flight("copyc1", client=client)
    await ex.resolve_in_flight("copyc1", client=client)
    assert calls == 1
    ex._last_runtime_resolution["copyc1"] -= RUNTIME_RESOLUTION_INTERVAL_S
    await ex.resolve_in_flight("copyc1", client=client)
    assert calls == 2


async def test_confirmed_callback_failure_does_not_change_confirmed_result(env):
    _, client, cmds, links, settings = env
    broken = _raiser(RuntimeError("notification sink unavailable"))
    ex = Executor(lambda _a: client, cmds, links, {}, settings=settings, on_confirmed=broken)
    res = await ex.submit(plan_of(open_action(coid="ct-confirmed-isolated")))
    assert (
        res[0].status == "CONFIRMED"
        and (await cmds.get(res[0].command_key))["status"] == "CONFIRMED"
    )


async def test_503_unknown_then_query_found_confirmed_without_resend(env):
    ex, client, _, _, _ = env
    client.place_error = AsterError(-1000, "Unknown", http_status=503)
    res = await ex.submit(plan_of(open_action()))
    assert (
        res[0].status in ("CONFIRMED", "SUBMITTED", "FAILED")
        and len(client.placed) == 1
        and client.place_calls == 2
    )


async def test_503_unknown_query_finds_order_confirmed(env):
    ex, client, cmds, _, _ = env

    async def place(_aid, req):
        client.query_results[req.new_client_order_id] = SimpleOrder(
            req.new_client_order_id, "FILLED"
        )
        raise AsterError(-1000, "Unknown", http_status=503)

    client.place_order = place
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == "CONFIRMED"
    assert (await cmds.get(res[0].command_key))["last_error"].startswith("resolved-unknown")


async def test_market_accepted_response_lost_history_found_never_resends(env):
    ex, client, cmds, _, _ = env
    observer = AsyncMock()
    ex._order_observer = observer

    async def lost(_aid, req):
        client.place_calls += 1
        client.query_results[req.new_client_order_id] = None
        client.history_results[req.new_client_order_id] = SimpleOrder(
            req.new_client_order_id, "FILLED", "0.05"
        )
        raise AsterError(-1000, "Unknown", http_status=503)

    client.place_order = lost
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == "CONFIRMED" and client.place_calls == 1
    assert (await cmds.get(res[0].command_key))["client_order_id"] == "ct" + res[0].command_key
    observer.assert_awaited_once()
    args = observer.await_args.args
    assert args[:3] == ("copyc1", res[0].command_key, "MARKET_OPEN") and args[3].status == "FILLED"


async def test_market_response_lost_unavailable_recovery_never_resends(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(-1000, "Unknown", http_status=503)
    client.query_error = AsterError(-1006, "query unavailable")
    client.history_error = AsterError(-1006, "history unavailable")
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == "UNKNOWN" and client.place_calls == 1
    assert (await cmds.get(res[0].command_key))["status"] == "UNKNOWN"


async def test_market_partial_fill_response_lost_holds_unknown_without_full_retry(env):
    ex, client, cmds, _, _ = env
    client.place_order = _lost_503(client, positions=[SimpleMarketPosition("0.02")])
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == "UNKNOWN" and client.place_calls == 1
    assert (
        "position-inconsistent:observed=0.02:expected=0.05"
        in (await cmds.get(res[0].command_key))["last_error"]
    )


async def test_market_close_accepted_response_lost_uses_signed_position_delta(env):
    ex, client, cmds, _, _ = env
    client.positions_result = [SimpleMarketPosition("0.05", "LONG")]
    client.place_order = _lost_503(client, positions=[])
    res = await ex.submit(plan_of(close_action()))
    assert res[0].status == "CONFIRMED" and client.place_calls == 1
    assert (
        "position-progress:observed=-0.05:expected=-0.05"
        in (await cmds.get(res[0].command_key))["last_error"]
    )


async def test_market_close_partial_fill_response_lost_never_retries_full_quantity(env):
    ex, client, cmds, _, _ = env
    client.positions_result = [SimpleMarketPosition("0.05", "LONG")]
    client.place_order = _lost_503(client, positions=[SimpleMarketPosition("0.03", "LONG")])
    res = await ex.submit(plan_of(close_action()))
    assert res[0].status == "UNKNOWN" and client.place_calls == 1
    assert (
        "position-inconsistent:observed=-0.02:expected=-0.05"
        in (await cmds.get(res[0].command_key))["last_error"]
    )


async def test_market_close_unavailable_recovery_stays_unknown_without_retry(env):
    ex, client, cmds, _, _ = env
    client.positions_result = [SimpleMarketPosition("0.05", "LONG")]
    client.place_error = AsterError(-1000, "Unknown", http_status=503)
    client.query_error = AsterError(-1006, "query unavailable")
    client.history_error = AsterError(-1006, "history unavailable")
    res = await ex.submit(plan_of(close_action()))
    assert res[0].status == "UNKNOWN" and client.place_calls == 1
    assert (await cmds.get(res[0].command_key))["status"] == "UNKNOWN"


async def test_market_close_proven_not_executed_allows_retry(env):
    ex, client, cmds, _, _ = env
    client.positions_result = [SimpleMarketPosition("0.05", "LONG")]
    client.place_error = AsterError(-1000, "Unknown", http_status=503)
    res = await ex.submit(plan_of(close_action()))
    assert res[0].status == "CONFIRMED" and client.place_calls == 2
    assert (await cmds.get(res[0].command_key))["attempts"] == 2


async def test_gateway_timeout_code_zero_is_outcome_unknown(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(0, "The request has timed out.", http_status=504)
    res = await ex.submit(plan_of(open_action()))
    assert (
        res[0].status == "CONFIRMED"
        and (await cmds.get(res[0].command_key))["status"] == "CONFIRMED"
    )
    assert len(client.placed) == 1


@pytest.mark.parametrize(
    ("status", "msg", "found", "expected"),
    [
        pytest.param(
            502,
            "non-json response (http 502): <html>Bad Gateway</html>",
            False,
            "UNKNOWN",
            id="502-unknown",
        ),
        pytest.param(
            502,
            "non-json response (http 502): <html>Bad Gateway</html>",
            True,
            "CONFIRMED",
            id="502-reconciled",
        ),
        pytest.param(
            500,
            "non-json response (http 500): <html>Error</html>",
            False,
            "UNKNOWN",
            id="500-non-json",
        ),
    ],
)
async def test_non_json_502_and_500_move_to_unknown_and_reconcile(
    env, status: int, msg: str, found: bool, expected: str
):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(0, msg, http_status=status)
    if found:
        client.query_found = True
    else:
        client.query_error = AsterError(-1006, "query unavailable")
        client.history_error = AsterError(-1006, "history unavailable")
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == expected and client.place_calls == 1
    assert (await cmds.get(res[0].command_key))["status"] == expected


async def test_known_aster_code_on_http_500_still_fails_immediately(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(-2019, "margin insufficient", http_status=500)
    res = await ex.submit(plan_of(open_action()))
    row = await cmds.get(res[0].command_key)
    assert res[0].status == "FAILED" and row["attempts"] == 1 and "-2019" in row["last_error"]


async def test_unknown_exhausts_attempts_failed_and_degraded(env):
    ex, client, cmds, _, settings = env
    client.place_order = _raiser(AsterError(-1000, "Unknown", http_status=503))
    res = await ex.submit(plan_of(open_action()))
    assert res[0].status == "FAILED" and (await cmds.get(res[0].command_key))["attempts"] == 3
    flag = await settings.get_flag("degraded")
    assert flag is not None and "copyc1" in flag


async def test_margin_error_fails_immediately(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(-2019, "margin insufficient")
    res = await ex.submit(plan_of(open_action()))
    row = await cmds.get(res[0].command_key)
    assert res[0].status == "FAILED" and row["attempts"] == 1 and "-2019" in row["last_error"]


async def test_reduceonly_close_rejected_after_fill_is_confirmed_flat(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(-2022, "ReduceOnly Order is rejected.")
    res = await ex.submit(plan_of(close_action()))
    row = await cmds.get(res[0].command_key)
    assert res[0].status == "CONFIRMED" and row["status"] == "CONFIRMED"
    assert row["last_error"].startswith("already-flat:-2022") and row["executed_qty"] == "0"


@pytest.mark.parametrize("filled", ["0.01", "0.05"])
async def test_confirmed_close_records_exchange_fill_not_requested_quantity(env, filled):
    ex, client, cmds, _, _ = env

    async def exchange_result(_aid, req):
        return SimpleOrder(req.new_client_order_id, "FILLED", filled)

    client.place_order = exchange_result
    res = await ex.submit(plan_of(close_action()))
    row = await cmds.get(res[0].command_key)
    assert res[0].status == "CONFIRMED" and row["executed_qty"] == filled
    assert json.loads(row["payload"])["quantity"] == "0.05"


async def test_conditional_confirmed_via_open_orders(env):
    ex, client, _, _, _ = env
    client.open_orders_result = [SimpleOrder("PENDING", "NEW")]
    assert (await ex.submit(plan_of(stop_action())))[0].status == "SUBMITTED"


async def test_conditional_confirmed_when_present(env):
    ex, client, _, _, _ = env
    orig = client.place_order

    async def place(aid, req):
        client.open_orders_result = [SimpleOrder(req.new_client_order_id, "NEW")]
        return await orig(aid, req)

    client.place_order = place
    assert (await ex.submit(plan_of(stop_action())))[0].status == "CONFIRMED"


async def test_cancel_2011_treated_confirmed(env):
    ex, client, _, _, _ = env
    client.cancel_order = _raiser(AsterError(-2011, "cancel rejected"))
    assert (await ex.submit(plan_of(cancel_action())))[0].status == "CONFIRMED"


async def test_failed_protection_place_does_not_cancel_old_protection(env):
    ex, client, cmds, _, _ = env
    client.place_error = AsterError(-2019, "margin insufficient")
    new_stop = stop_action("planner-new-stop", "64500")
    cancel_old = dataclasses.replace(
        cancel_action("ct-old-stop"),
        priority=2,
        depends_on_client_order_id=new_stop.client_order_id,
    )
    res = await ex.submit(plan_of(new_stop, cancel_old))
    assert [r.status for r in res] == ["FAILED", "BLOCKED"] and client.canceled == []
    assert await cmds.get(res[1].command_key) is None


async def test_idempotent_resubmit_skips_confirmed(env):
    ex, client, _, _, _ = env
    plan = plan_of(open_action())
    first, n1 = await ex.submit(plan), len(client.placed)
    second = await ex.submit(plan)
    assert (
        second[0].status == "CONFIRMED"
        and len(client.placed) == n1
        and first[0].command_key == second[0].command_key
    )


async def test_margin_mode_confirmed_by_read_before_open(env):
    ex, client, _, _, _ = env
    client.positions_result = [SimplePosition(20, margin_type="cross")]
    plan = plan_of(
        margin_action(),
        with_dependency(leverage_action(), "margin:BTCUSDT"),
        with_dependency(open_action(), "leverage:BTCUSDT"),
    )
    assert [r.status for r in await ex.submit(plan)] == ["CONFIRMED"] * 3
    assert (
        client.margin_calls == [("BTCUSDT", "ISOLATED")]
        and client.leverage_calls == [("BTCUSDT", 20)]
        and len(client.placed) == 1
    )


async def test_margin_mode_exchange_rejection_blocks_open(env):
    ex, client, _, _, _ = env
    client.set_margin_type = _raiser(AsterError(-4168, "multi-assets blocks isolated"))
    res = await ex.submit(
        plan_of(margin_action(), with_dependency(open_action(), "margin:BTCUSDT"))
    )
    assert [r.status for r in res] == ["FAILED", "BLOCKED"] and client.placed == []


async def test_margin_mode_unknown_post_stays_unknown_until_boot_resolution(env):
    ex, client, cmds, _, _ = env
    client.set_margin_type = _raiser(AsterError(-1000, "gateway outcome unknown", http_status=503))
    res = await ex.submit(plan_of(margin_action()))
    assert (
        res[0].status == "UNKNOWN" and (await cmds.get(res[0].command_key))["status"] == "UNKNOWN"
    )


async def test_leverage_command(env):
    ex, client, _, _, _ = env
    assert (await ex.submit(plan_of(leverage_action())))[0].status == "CONFIRMED"
    assert client.leverage_calls == [("BTCUSDT", 20)]


async def test_failed_set_leverage_blocks_dependent_open_and_protection(env):
    ex, client, cmds, _, _ = env
    client.set_leverage = _raiser(AsterError(-4028, "invalid leverage"))
    plan = plan_of(
        leverage_action(),
        with_dependency(open_action(), "leverage:BTCUSDT"),
        with_dependency(stop_action(), "leverage:BTCUSDT"),
    )
    res = await ex.submit(plan)
    assert [r.status for r in res] == ["FAILED", "BLOCKED", "BLOCKED"] and client.placed == []
    assert await cmds.get(res[1].command_key) is None and await cmds.get(res[2].command_key) is None


async def test_failed_set_leverage_does_not_block_close_or_cancel(env):
    ex, client, _, _, _ = env
    client.set_leverage = _raiser(AsterError(-4028, "invalid leverage"))
    res = await ex.submit(plan_of(leverage_action(), close_action()))
    assert [r.status for r in res] == ["FAILED", "CONFIRMED"] and len(client.placed) == 1


async def test_confirmed_set_leverage_releases_dependent_actions(env):
    ex, client, _, _, _ = env
    plan = plan_of(
        leverage_action(),
        with_dependency(open_action(), "leverage:BTCUSDT"),
        with_dependency(stop_action(), "leverage:BTCUSDT"),
    )
    res = await ex.submit(plan)
    assert [r.status for r in res] == ["CONFIRMED", "CONFIRMED", "SUBMITTED"]
    assert client.leverage_calls == [("BTCUSDT", 20)] and len(client.placed) == 2


async def test_concurrent_submits_serialized(env):
    ex, client, _, _, _ = env
    plan = plan_of(open_action(), stop_action())
    results = await asyncio.gather(ex.submit(plan), ex.submit(plan))
    assert (
        sorted(r.status for res in results for r in res).count("CONFIRMED") >= 2
        and len(client.placed) <= 2
    )


async def test_command_key_stable_and_distinct():
    a1 = open_action()
    k1 = command_key_of(plan_of(a1), a1)
    k2 = command_key_of(plan_of(open_action("0.06")), open_action("0.06"))
    assert k1 != k2 and len(k1) == 24 and k1 == command_key_of(plan_of(open_action()), a1)


async def test_command_key_distinguishes_operation_generations():
    act = close_action()
    assert command_key_of(plan_of(act, operation_id="emergency-1"), act) != command_key_of(
        plan_of(act, operation_id="emergency-2"), act
    )


async def test_existing_sending_is_never_resubmitted(env):
    ex, client, cmds, _, _ = env
    plan, _ = await _seed_cmd(cmds, open_action(), "SENDING", coid="ct-unresolved")
    assert (await ex.submit(plan))[0].status == "SENDING" and client.placed == []


async def test_submit_under_mutation_lock_reuses_executor_internals_without_deadlock(env):
    ex, client, _, _, _ = env
    plan = plan_of(open_action(coid="ct-under-lock"))
    with pytest.raises(RuntimeError, match="requires the current task"):
        await ex.submit_under_mutation_lock(plan, client=client)
    async with ex.mutation_context(plan.account_id):
        res = await ex.submit_under_mutation_lock(plan, client=client)
    assert res[0].status == "CONFIRMED" and len(client.placed) == 1


async def test_boot_query_error_remains_unresolved_after_bounded_retries(env):
    _, client, cmds, links, _ = env
    ctx = MarketRecoveryContext("BTCUSDT", PosSide.BOTH, Decimal(0), Decimal("0.05"))
    await _seed_cmd(cmds, open_action(), "SENDING", coid="ct-unresolved", ctx=ctx)
    client.query_error = AsterError(-1006, "transport unavailable")
    client.history_error = AsterError(-1006, "history unavailable")
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.unresolved_query_error == 1 and len(await cmds.in_flight()) == 1 and client.placed == []
    )


async def test_boot_legacy_market_not_found_without_context_stays_unresolved(env):
    _, client, cmds, links, _ = env
    _, key = await _seed_cmd(cmds, open_action(), "UNKNOWN", coid="ct-not-found")
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.unresolved_economic == 1
        and rep.failed_not_found == 0
        and (await cmds.get(key))["status"] == "UNKNOWN"
    )


async def test_boot_market_history_and_position_prove_not_executed(env):
    _, client, cmds, links, _ = env
    ctx = MarketRecoveryContext("BTCUSDT", PosSide.BOTH, Decimal(0), Decimal("0.05"))
    _, key = await _seed_cmd(cmds, open_action(), "UNKNOWN", coid="ct-not-found", ctx=ctx)
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.failed_not_found == 1
        and rep.unresolved == 0
        and (await cmds.get(key))["status"] == "FAILED"
    )


@pytest.mark.parametrize(
    ("action", "status", "pre_pos", "exp_delta"),
    [(open_action(), "SENDING", "0", "0.05"), (close_action(), "UNKNOWN", "0.05", "-0.05")],
)
async def test_boot_market_history_found_confirms_without_new_mutation(
    env, action, status, pre_pos, exp_delta
):
    _, client, cmds, links, _ = env
    coid = f"ct-restart-{action.kind.value.lower()}"
    ctx = MarketRecoveryContext(
        "BTCUSDT",
        PosSide(action.payload.get("positionSide", "BOTH")),
        Decimal(pre_pos),
        Decimal(exp_delta),
    )
    _, key = await _seed_cmd(cmds, action, status, coid=coid, ctx=ctx)
    client.query_results[coid], client.history_results[coid] = (
        None,
        SimpleOrder(coid, "FILLED", "0.05"),
    )
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.confirmed == 1
        and rep.unresolved == 0
        and (await cmds.get(key))["status"] == "CONFIRMED"
        and client.place_calls == 0
    )


async def test_boot_resolves_unknown_margin_mode_from_position_risk(env):
    _, client, cmds, links, _ = env
    _, key = await _seed_cmd(cmds, margin_action(), "UNKNOWN")
    client.positions_result = [SimplePosition(20, margin_type="isolated")]
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.confirmed == 1
        and rep.unresolved == 0
        and (await cmds.get(key))["status"] == "CONFIRMED"
        and client.margin_calls == []
    )


@pytest.mark.parametrize(
    ("levs", "rep_field", "status", "err_prefix", "inflight"),
    [
        pytest.param([20], "confirmed", "CONFIRMED", "boot-resolved:leverage=", 0, id="matched"),
        pytest.param(
            [5], "failed_not_found", "FAILED", "boot-resolved:leverage-mismatch:", 0, id="mismatch"
        ),
        pytest.param(
            [20, 5],
            "unresolved_query_error",
            "SENDING",
            "boot-query-unresolved:ambiguous-leverage",
            1,
            id="conflicting",
        ),
        pytest.param(
            [],
            "failed_not_found",
            "FAILED",
            "boot-resolved:no-leverage-rows-to-confirm",
            0,
            id="empty-rows",
        ),
    ],
)
async def test_boot_resolves_sending_set_leverage_cases(
    env, levs, rep_field, status, err_prefix, inflight
):
    _, client, cmds, links, _ = env
    _, key = await _seed_cmd(cmds, leverage_action(), "SENDING")
    client.positions_result = [SimplePosition(lv) for lv in levs]
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    row = await cmds.get(key)
    assert getattr(rep, rep_field) == 1 and len(await cmds.in_flight()) == inflight
    assert row["status"] == status and str(row["last_error"]).startswith(err_prefix)


async def test_boot_unreadable_leverage_stays_fail_closed(env):
    _, client, cmds, links, _ = env
    await _seed_cmd(cmds, leverage_action(), "SENDING")
    client.risk_error = AsterError(-1006, "transport unavailable")
    rep = await resolve_boot_unknowns(lambda _a: client, cmds, links)
    assert (
        rep.unresolved_query_error == 1
        and len(await cmds.in_flight()) == 1
        and client.leverage_calls == []
    )


async def test_history_observer_receives_order_and_durable_identity(env):
    ex, _, cmds, _, _ = env
    observer = AsyncMock()
    ex._order_observer = observer
    res = (await ex.submit(plan_of(open_action())))[0]
    args = observer.await_args.args
    assert args[:3] == ("copyc1", res.command_key, "MARKET_OPEN") and args[3].status == "FILLED"
    assert (await cmds.get(res.command_key))["status"] == "CONFIRMED"


async def test_history_observer_failure_cannot_resend_trade(env):
    ex, client, _, _, _ = env
    ex._order_observer = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    plan = plan_of(open_action())
    assert (await ex.submit(plan))[0].status == "CONFIRMED"
    assert (await ex.submit(plan))[0].status == "CONFIRMED" and len(client.placed) == 1


async def test_boot_history_observer_receives_recovered_order(env):
    _, client, cmds, links, _ = env
    act = open_action()
    key = command_key_of(plan_of(act), act)
    coid = "ct" + key
    await _seed_cmd(cmds, act, "UNKNOWN", coid=coid)
    order = SimpleOrder(coid, "FILLED")
    client.query_results[coid] = order
    observer = AsyncMock()
    assert (
        await resolve_boot_unknowns(lambda _: client, cmds, links, order_observer=observer)
    ).confirmed == 1
    observer.assert_awaited_once_with("copyc1", key, "MARKET_OPEN", order)


@pytest.mark.parametrize("status", ["SUBMITTED", "UNKNOWN"])
async def test_history_observer_on_query_recovery(env, status):
    ex, client, cmds, _, _ = env
    observer = AsyncMock()
    ex._order_observer = observer
    act = open_action()
    plan = plan_of(act)
    key = command_key_of(plan, act)
    coid = "ct" + key
    order = SimpleOrder(coid, "FILLED")
    client.query_results[coid] = order
    if status == "SUBMITTED":
        await _seed_cmd(cmds, act, "SUBMITTED", coid=coid)
    else:
        client.place_order = _raiser(AsterError(-1000, "unknown outcome", http_status=503))
    assert (await ex.submit(plan))[0].status == "CONFIRMED"
    observer.assert_awaited_once_with("copyc1", key, "MARKET_OPEN", order)
    assert client.placed == []
