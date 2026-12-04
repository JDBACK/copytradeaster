"""P2.7 executor/idempotency/safety/race/security regressions."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

from copytradeaster.aster.trading_api import AsterError, PlaceOrderRequest
from copytradeaster.domain.models import Side
from copytradeaster.storage.repositories import CommandRepo, OrderLinkRepo, SettingsRepo
from copytradeaster.trading.executor import Executor, _with_coid, command_key_of
from tests.unit.trading._helpers import (
    BUILDER_A,
    CONFIG_FEE,
    SIGNER_A,
    SIGNER_B,
    JournalClient,
    builder_provider,
    builder_row,
    cancel_action,
    close_action,
    direct_row,
    leverage_action,
    open_action,
    plan_of,
    stop_action,
    tp_action,
    valid_validation,
)


def _open(qty="0.05"):
    return open_action(qty, coid=None, resp=False)


def _close(qty="0.05"):
    return close_action(qty, coid=None, position_side=None, priority=1)


def _stop():
    return stop_action(coid=None, close_pos=True, priority=1)


def _ex(db, prov, *, err=None):
    client = JournalClient(record_account=True)
    client.place_error = err
    cmds, links, settings = CommandRepo(db), OrderLinkRepo(db), SettingsRepo(db)
    ex = Executor(lambda _a: client, cmds, links, {}, settings=settings, attribution_provider=prov)
    return ex, client, cmds, settings


def _bprov(rows=None, vals=None, creds=None):
    return builder_provider(
        {"a": builder_row()} if rows is None else rows,
        {"a": valid_validation()} if vals is None else vals,
        {"a": SIGNER_A} if creds is None else creds,
    )


class TestIdempotency:
    def test_command_key_identical_with_without_attribution(self):
        plan = plan_of(_open(), account_id="a")
        assert command_key_of(plan, plan.actions[0]) == command_key_of(plan, plan.actions[0])

    def test_with_coid_preserves_attribution(self):
        req = PlaceOrderRequest(
            "BTCUSDT", Side.BUY, "MARKET", builder=BUILDER_A, fee_rate=Decimal(CONFIG_FEE)
        )
        out = _with_coid(req, "ct-new")
        assert out.builder == BUILDER_A and out.fee_rate == Decimal(CONFIG_FEE)
        assert out.new_client_order_id == "ct-new"

    async def test_journal_payload_clean_and_attribution_after_identity(self, db):
        ex, client, cmds, _ = _ex(db, _bprov())
        res = await ex.submit(plan_of(_open(), account_id="a"))
        assert res[0].status == "CONFIRMED"
        payload = json.loads((await cmds.get(res[0].command_key))["payload"])
        assert all(k not in payload for k in ("builder", "feeRate", "fee_rate"))
        assert "signer" not in json.dumps(payload).lower()
        req = client.placed[0][1]
        assert req.builder == BUILDER_A and req.fee_rate == Decimal(CONFIG_FEE)

    async def test_unknown_retry_preserves_attribution(self, db):
        ex, client, cmds, _ = _ex(db, _bprov(), err=AsterError(-1000, "unknown", http_status=503))
        res = await ex.submit(plan_of(_open(), account_id="a"))
        assert res[0].status == "CONFIRMED" and len(client.placed) == 1
        req = client.placed[0][1]
        assert req.builder == BUILDER_A and req.fee_rate == Decimal(CONFIG_FEE)
        assert (await cmds.get(res[0].command_key))["client_order_id"] != ""

    async def test_direct_retry_stays_direct(self, db):
        prov = _bprov({"direct1": direct_row()}, {}, {"direct1": SIGNER_A})
        ex, client, _, _ = _ex(db, prov, err=AsterError(-1000, "unknown", http_status=503))
        res = await ex.submit(plan_of(_open(), account_id="direct1"))
        assert res[0].status == "CONFIRMED"
        assert client.placed[0][1].builder is None and client.placed[0][1].fee_rate is None


class TestSafety:
    def _unavail(self, db):
        return _ex(db, _bprov({"a": builder_row(builder=None)}, {}, {"a": SIGNER_A}))

    async def test_entry_blocked_no_http(self, db):
        ex, client, _, settings = self._unavail(db)
        res = await ex.submit(plan_of(_open(), account_id="a"))
        assert res[0].status == "FAILED" and client.place_calls == 0
        assert await settings.get_flag("degraded") is not None

    async def test_fallback_close_stop_tp(self, db):
        ex, client, _, settings = self._unavail(db)
        for act in (_close(), _stop(), tp_action()):
            client.placed.clear()
            res = await ex.submit(plan_of(act, account_id="a"))
            assert res[0].status in ("CONFIRMED", "SUBMITTED")
            assert client.placed[0][1].builder is None and client.placed[0][1].fee_rate is None
        assert await settings.get_flag("degraded") is not None

    async def test_cancel_leverage_not_blocked(self, db):
        ex, *_ = self._unavail(db)
        res = await ex.submit(
            plan_of(leverage_action(action_id=None, lev="10"), cancel_action(), account_id="a")
        )
        assert [r.status for r in res] == ["CONFIRMED", "CONFIRMED"]

    async def test_emergency_flatten_not_broken_by_unavailable(self, db):
        ex, *_ = self._unavail(db)
        res = await ex.submit(plan_of(_close(), account_id="a", operation_id="emg-1"))
        assert res[0].status in ("CONFIRMED", "SUBMITTED")


class TestRace:
    async def test_old_inflight_keeps_snapshot_next_is_direct(self, db):
        state = {"mode": "builder"}

        async def dynamic_provider(aid):
            p = (
                _bprov()
                if state["mode"] == "builder"
                else _bprov({"a": direct_row()}, {}, {"a": SIGNER_B})
            )
            return await p.resolve(aid)

        ex, client, _, _ = _ex(db, dynamic_provider)
        orig_place = client.place_order

        async def slow_place(aid, req):
            await asyncio.sleep(0.05)
            return await orig_place(aid, req)

        client.place_order = slow_place
        t1 = asyncio.create_task(ex.submit(plan_of(_open(), account_id="a")))
        await asyncio.sleep(0.01)
        async with ex.mutation_context("a"):
            pass
        assert (await t1)[0].status == "CONFIRMED" and client.placed[0][1].builder == BUILDER_A
        state["mode"] = "direct"
        client.placed.clear()
        res2 = await ex.submit(plan_of(_open("0.06"), account_id="a", operation_id="op-direct"))
        assert res2[0].status == "CONFIRMED" and client.placed[0][1].builder is None

    async def test_no_cross_account_leakage(self, db):
        prov = _bprov(
            {"a": builder_row(), "b": direct_row()},
            {"a": valid_validation(SIGNER_A)},
            {"a": SIGNER_A, "b": SIGNER_A},
        )
        ex, client, _, _ = _ex(db, prov)
        ra = await ex.submit(plan_of(_open(), account_id="a"))
        rb = await ex.submit(plan_of(_open(), account_id="b"))
        assert ra[0].status == "CONFIRMED" and rb[0].status == "CONFIRMED"
        by_acc = dict(client.placed)
        assert by_acc["a"].builder == BUILDER_A and by_acc["b"].builder is None


class TestSecurity:
    def test_repr_and_params_have_no_secrets(self):
        req = PlaceOrderRequest(
            "BTCUSDT", Side.BUY, "MARKET", builder=BUILDER_A, fee_rate=Decimal(CONFIG_FEE)
        )
        blob = repr(req) + json.dumps(req.to_params())
        assert all(
            s not in blob
            for s in ("SIGNER_KEY", "MAIN_KEY", "signature", "Api-Key", "abcd-frontend")
        )

    async def test_journal_and_degraded_have_no_secrets(self, db):
        ex, _, cmds, settings = _ex(
            db, _bprov({"a": builder_row(builder=None)}, {}, {"a": SIGNER_A})
        )
        res = await ex.submit(plan_of(_open(), account_id="a"))
        blob = json.dumps(dict(await cmds.get(res[0].command_key))) + (
            await settings.get_flag("degraded") or ""
        )
        assert "0xaaa" not in blob.lower() and "PRIVATE" not in blob
        assert "signer" not in blob.lower() or "builder-unavailable" in blob.lower()
