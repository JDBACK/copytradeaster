"""Stage 3 Part 2 corrective: stale Builder attribution must not block risk reduction."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from copytradeaster.application.control import EmergencyController
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import AccountState, PositionKey, PositionState
from copytradeaster.storage.repositories import (
    CommandRepo,
    OrderLinkRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.builder_attribution import (
    BuilderAttributionProvider,
    is_builder_attribution_rejection,
)
from copytradeaster.trading.executor import Executor, command_key_of
from tests.support import FakeAccounts, FakeCreds
from tests.unit.trading._helpers import (
    BUILDER_A,
    CONFIG_FEE,
    NOW_MS,
    SIGNER_A,
    SIGNER_B,
    JournalClient,
    SimpleOrder,
    builder_provider,
    builder_row,
    close_action,
    direct_row,
    open_action,
    plan_of,
    seed_builder_db,
    stop_action,
    tp_action,
    valid_validation,
)


def _open(priority=1):
    return open_action(coid=None, resp=False, priority=priority)


def _close(priority=1):
    return close_action(coid=None, position_side=None, priority=priority)


def _stop(priority=1):
    return stop_action(coid=None, close_pos=True, priority=priority)


def _reject_first_builder_script(*, seen=None, expect_fee=False):
    async def script(_aid, req, n):
        if seen is not None:
            seen.append(req.builder)
        if n == 1:
            assert req.builder == BUILDER_A
            if expect_fee:
                assert req.fee_rate == Decimal(CONFIG_FEE)
            raise AsterError(-5026, "Fee rate exceeds maxFeeRate")
        assert req.builder is None
        if expect_fee:
            assert req.fee_rate is None
        return SimpleOrder(req.new_client_order_id or "", "FILLED")

    return script


@pytest.fixture
def exec_env(db):
    return db, CommandRepo(db), OrderLinkRepo(db), SettingsRepo(db)


def _make_ex(exec_env, rows=None, vals=None, creds=None, *, script=None):
    _, commands, links, settings = exec_env
    client = JournalClient(record_account=True)
    if script is not None:
        client.script = script
    accounts = FakeAccounts({"a": builder_row()} if rows is None else rows)
    prov = builder_provider(
        accounts,
        {"a": valid_validation()} if vals is None else vals,
        {"a": SIGNER_A} if creds is None else creds,
    )
    ex = Executor(
        lambda _aid: client,
        commands,
        links,
        {},
        settings=settings,
        attribution_provider=prov,
        builder_invalidator=accounts.clear_builder_snapshot,
    )
    return ex, prov, client, accounts, commands, settings


def _db_prov(accounts, validations):
    return BuilderAttributionProvider(
        accounts=accounts,
        validations=validations,
        credentials=FakeCreds({"a": SIGNER_A}),
        builder_address=BUILDER_A,
        builder_name="copytradeaster",
        max_fee_rate=CONFIG_FEE,
        clock_ms=lambda: NOW_MS,
    )


def _db_ex(db, accounts, prov, client):
    return Executor(
        lambda _aid: client,
        CommandRepo(db),
        OrderLinkRepo(db),
        {},
        settings=SettingsRepo(db),
        attribution_provider=prov,
        builder_invalidator=accounts.clear_builder_snapshot,
    )


class TestPredicate:
    def test_only_5026_is_builder_rejection(self):
        assert (
            is_builder_attribution_rejection(AsterError(-5026, "Fee rate exceeds maxFeeRate"))
            is True
        )
        errs = (
            AsterError(-1000, "unknown"),
            AsterError(-1006, "timeout"),
            AsterError(-1111, "filter"),
            AsterError(-2019, "margin"),
            ValueError("x"),
        )
        assert all(is_builder_attribution_rejection(e) is False for e in errs)


class TestCloseFallback:
    async def test_close_5026_then_direct(self, exec_env):
        ex, prov, client, accounts, commands, settings = _make_ex(
            exec_env, script=_reject_first_builder_script(expect_fee=True)
        )
        plan = plan_of(_close(), account_id="a")
        key = command_key_of(plan, plan.actions[0])
        res = await ex.submit(plan)
        assert (
            res[0].status == "CONFIRMED" and res[0].command_key == key and client.place_calls == 2
        )
        r1, r2 = client.placed[0][1], client.placed[1][1]
        assert (
            r1.builder == BUILDER_A
            and r2.builder is None
            and r1.new_client_order_id != r2.new_client_order_id
        )
        row = await commands.get(key)
        payload, blob = json.loads(row["payload"]), json.dumps(dict(row)).lower()
        assert int(row["attempts"]) == 2 and all(
            k not in payload for k in ("builder", "feeRate", "fee_rate")
        )
        assert "signature" not in blob and "private" not in blob
        degraded = await settings.get_flag("degraded")
        assert degraded is not None and "builder-rejected" in degraded
        assert (
            accounts._rows["a"]["identity_source"] == "builder"
            and accounts._rows["a"]["builder_address"] is None
        )
        assert (await prov.resolve("a")).kind.value == "BUILDER_UNAVAILABLE"

    async def test_non_builder_error_no_fallback_no_invalidation(self, exec_env):
        async def script(_aid, req, _n):
            assert req.builder == BUILDER_A
            raise AsterError(-1111, "filter reject")

        ex, prov, client, accounts, *_ = _make_ex(exec_env, script=script)
        res = await ex.submit(plan_of(_close(), account_id="a"))
        assert res[0].status == "FAILED" and client.place_calls == 1
        assert accounts._rows["a"]["builder_address"] == BUILDER_A
        assert (await prov.resolve("a")).kind.value == "BUILDER_VALID"


class TestEntryFailClosed:
    async def test_entry_5026_no_direct_and_next_blocked(self, exec_env):
        async def script(_aid, req, _n):
            assert req.builder == BUILDER_A
            raise AsterError(-5026, "Fee rate exceeds maxFeeRate")

        ex, prov, client, accounts, *_ = _make_ex(exec_env, script=script)
        res = await ex.submit(plan_of(_open(), account_id="a"))
        assert res[0].status == "FAILED" and client.place_calls == 1
        assert (
            accounts._rows["a"]["identity_source"] == "builder"
            and accounts._rows["a"]["builder_address"] is None
        )
        assert (await prov.resolve("a")).kind.value == "BUILDER_UNAVAILABLE"
        assert (await ex.submit(plan_of(_open(), account_id="a", operation_id="op2")))[
            0
        ].status == "FAILED"
        assert client.place_calls == 1


class TestStopTpFallback:
    @pytest.mark.parametrize("make", [_stop, tp_action], ids=["stop", "tp"])
    async def test_stop_tp_5026_then_direct(self, exec_env, make):
        ex, prov, client, *_ = _make_ex(exec_env, script=_reject_first_builder_script())
        res = await ex.submit(plan_of(make(), account_id="a"))
        assert res[0].status in ("CONFIRMED", "SUBMITTED") and client.place_calls == 2
        assert client.placed[0][1].builder == BUILDER_A and client.placed[1][1].builder is None
        assert (await prov.resolve("a")).kind.value == "BUILDER_UNAVAILABLE"


class TestPlanSnapshot:
    async def test_remaining_actions_go_direct_after_first_rejection(self, exec_env):
        b_calls: list[int] = []

        async def script(_aid, req, n):
            if req.builder is not None:
                b_calls.append(n)
                if len(b_calls) == 1:
                    raise AsterError(-5026, "Fee rate exceeds maxFeeRate")
                raise AssertionError("stale Builder reused after invalidation")
            return SimpleOrder(req.new_client_order_id or "", "FILLED")

        ex, _, client, *_ = _make_ex(exec_env, script=script)
        res = await ex.submit(plan_of(_close(), _stop(2), tp_action(priority=3), account_id="a"))
        assert [r.status for r in res] == ["CONFIRMED", "SUBMITTED", "SUBMITTED"]
        assert len(b_calls) == 1 and client.place_calls == 4
        assert all(req.builder is None and req.fee_rate is None for _, req in client.placed[1:])

    async def test_entry_late_in_same_plan_stays_blocked(self, exec_env):
        async def script(_aid, req, _n):
            if req.builder is not None:
                raise AsterError(-5026, "Fee rate exceeds maxFeeRate")
            return SimpleOrder(req.new_client_order_id or "", "FILLED")

        ex, _, client, *_ = _make_ex(exec_env, script=script)
        res = await ex.submit(plan_of(_close(1), _open(2), account_id="a"))
        assert (
            res[0].status == "CONFIRMED" and res[1].status == "FAILED" and client.place_calls == 2
        )


class TestUnknownAfterDirect:
    @staticmethod
    async def _reject_then_timeout(_aid, req, n):
        if n == 1:
            assert req.builder == BUILDER_A
            raise AsterError(-5026, "Fee rate exceeds maxFeeRate")
        assert req.builder is None
        raise AsterError(-1007, "transport timeout")

    async def test_direct_unknown_query_before_retry(self, exec_env):
        ex, _, client, _, commands, _ = _make_ex(exec_env, script=self._reject_then_timeout)
        client.query_found = True
        res = await ex.submit(plan_of(_close(), account_id="a"))
        assert res[0].status == "CONFIRMED" and client.place_calls == 2
        assert "resolved-unknown" in ((await commands.get(res[0].command_key))["last_error"] or "")

    async def test_direct_unknown_unresolved_never_gets_second_direct_retry(self, exec_env):
        ex, _, client, *_ = _make_ex(exec_env, script=self._reject_then_timeout)
        client.query_error = AsterError(-1006, "current query unavailable")
        client.history_error = AsterError(-1006, "history unavailable")
        res = await ex.submit(plan_of(_close(), account_id="a"))
        assert res[0].status == "UNKNOWN" and client.place_calls == 2
        assert [req.builder for _, req in client.placed] == [BUILDER_A, None]


class TestIsolation:
    async def test_other_accounts_untouched(self, exec_env):
        async def script(aid, req, _n):
            if aid == "a" and req.builder is not None:
                raise AsterError(-5026, "Fee rate exceeds maxFeeRate")
            return SimpleOrder(req.new_client_order_id or "", "FILLED")

        rows = {"a": builder_row(), "b": builder_row(), "c": direct_row()}
        vals = {"a": valid_validation(SIGNER_A), "b": valid_validation(SIGNER_B)}
        creds = {"a": SIGNER_A, "b": SIGNER_B, "c": SIGNER_A}
        ex, _, client, accounts, *_ = _make_ex(exec_env, rows, vals, creds, script=script)
        assert (await ex.submit(plan_of(_close(), account_id="a")))[0].status == "CONFIRMED"
        assert (
            accounts._rows["a"]["builder_address"] is None
            and accounts._rows["b"]["builder_address"] == BUILDER_A
        )
        assert (await ex.submit(plan_of(_close(), account_id="b", operation_id="op-b")))[
            0
        ].status == "CONFIRMED"
        assert client.placed[-1][1].builder == BUILDER_A
        assert (await ex.submit(plan_of(_close(), account_id="c", operation_id="op-c")))[
            0
        ].status == "CONFIRMED"
        assert client.placed[-1][1].builder is None


class TestRestartDurable:
    async def test_new_provider_after_invalidation_is_unavailable(self, db):
        accounts, validations = await seed_builder_db(db)
        assert (await _db_prov(accounts, validations).resolve("a")).kind.value == "BUILDER_VALID"
        client = JournalClient(record_account=True)
        client.script = _reject_first_builder_script()
        ex = _db_ex(db, accounts, _db_prov(accounts, validations), client)
        assert (await ex.submit(plan_of(_close(), account_id="a")))[0].status == "CONFIRMED"
        row = await accounts.get("a")
        assert str(row["identity_source"]) == "builder" and row["builder_address"] is None
        assert (
            await _db_prov(accounts, validations).resolve("a")
        ).kind.value == "BUILDER_UNAVAILABLE"


class TestIntegrationProductionComposition:
    async def test_desired_reduction_converges_via_direct(self, db):
        accounts, validations = await seed_builder_db(db)
        commands, client, seen = CommandRepo(db), JournalClient(record_account=True), []
        client.script = _reject_first_builder_script(seen=seen)
        ex = _db_ex(db, accounts, _db_prov(accounts, validations), client)
        plan = plan_of(_close(), account_id="a")
        key = command_key_of(plan, plan.actions[0])
        res = await ex.submit(plan)
        assert (
            res[0].status == "CONFIRMED" and res[0].command_key == key and seen == [BUILDER_A, None]
        )
        payload = json.loads((await commands.get(key))["payload"])
        assert "builder" not in payload and "feeRate" not in payload
        assert (await accounts.get_builder_snapshot("a"))["builder_address"] is None
        res2 = await ex.submit(plan)
        assert res2[0].status == "CONFIRMED" and res2[0].command_key == key


class TestEmergencyFallback:
    async def test_emergency_close_uses_same_safety_retry(self, exec_env):
        ex, _, client, accounts, *_ = _make_ex(exec_env, script=_reject_first_builder_script())
        key = PositionKey("BTCUSDT")
        pos = PositionState(
            key, Decimal("0.05"), Decimal(65000), 20, Decimal(65000), Decimal(30000)
        )
        open_st, flat_st = (
            AccountState("a", Decimal(100), {key: pos}, []),
            AccountState("a", Decimal(100), {}, []),
        )

        class _LC:
            runtime, calls = SimpleNamespace(account_id="a", client=client), 0

            async def snapshot(self):
                self.calls += 1
                return open_st if self.calls == 1 else flat_st

        @asynccontextmanager
        async def factory(_aid):
            yield _LC()

        class _State:
            async def pause_account(self, _aid): ...
            async def begin_global(self, _oid): ...
            async def record_result(self, _rep): ...

        class _Adapter:
            async def submit_under_mutation_lock(self, plan, *, client):
                return await ex.submit(plan, client=client)

        ctl = EmergencyController(
            lifecycle_factory=factory,
            executor=_Adapter(),
            state=_State(),
            max_passes=3,
            required_flat_proofs=1,
            pass_delay_s=0,
        )
        assert (await ctl.emergency_account("a")).success is True
        assert accounts._rows["a"]["builder_address"] is None and client.place_calls >= 2
        assert client.placed[0][1].builder == BUILDER_A and client.placed[1][1].builder is None


class TestTrustAfterInvalidation:
    async def test_service_trust_not_verified_after_clear(self, db):
        accounts, _ = await seed_builder_db(db, verified_at=datetime.now(UTC).isoformat())
        await TelegramUserRepo(db).upsert(7, 700, account_id="a")
        cfg = SimpleNamespace(
            builder_address=BUILDER_A, builder_name="copytradeaster", max_fee_rate=CONFIG_FEE
        )
        svc = UserApplicationService(
            SimpleNamespace(db=db, cfg=cfg, credentials=FakeCreds({"a": SIGNER_A})), admin_ids=[1]
        )
        assert await svc._builder_verified("a") is True
        await accounts.clear_builder_snapshot("a")
        row = await accounts.get("a")
        assert (
            str(row["identity_source"]) == "builder" and await svc._builder_verified("a") is False
        )
        dto = await svc.account_builder(7, refresh=False)
        assert dto.identity_source == "builder" and dto.builder_address_masked is None
