"""Unit tests for UserApplicationService authorization, controls, risk, reads, and audits."""

from __future__ import annotations

import inspect
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

import copytradeaster.application.service as service_module
from copytradeaster.application import models as m
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.trading_api import AsterError
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    RiskPolicy,
    Side,
)
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.storage.database import Database
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    NotificationOutboxRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from tests.conftest import FakeClock
from tests.support import FakeOnboarding, make_agent_validation
from tests.support import FakeRuntime as FakeRuntime

U1, U2, U3, U4, U5 = ("0x" + c * 40 for c in "12345")
PRESETS = (D("0.01"), D("0.02"), D("0.03"), D("0.05"))
SCOPE = HistoryScope("tg-7", "testnet")
BTC_KEY = PositionKey("BTCUSDT", PosSide.BOTH)
A, C, S, P = m.ConfirmationAction, m.CopyState, m.StatusState, m.PermissionsState
R, M, SYS, PP = m.StatusReason, m.StatusRemediation, m.SystemState, m.PositionProtectionState


def _creds(u: str = U1, s: str = U2, k: str = "private-key-value") -> m.DirectCredentialsInput:
    return m.DirectCredentialsInput(u, s, k)


def _val(**ov: Any) -> AgentValidation:
    base: dict[str, Any] = {
        "signer": U2,
        "expired_ms": 2_000_000_000_000,
        "ip_whitelist": "127.0.0.1/32",
        "checked_at": "2026-08-23T12:00:00+00:00",
    }
    res = make_agent_validation(**(base | ov))
    assert isinstance(res, AgentValidation)
    return res


def _prot(**ov: Any) -> ProtectiveOrder:
    g = ov.get
    return ProtectiveOrder(
        g("coid", "stop-coid"),
        g("order_id", 1),
        g("otype", "STOP_MARKET"),
        g("side", Side.SELL),
        g("stop_price", D("59000.0")),
        g("reduce_only", True),
        g("close_position", False),
        "CONTRACT_PRICE",
        g("orig_qty", D("0.002")),
    )


def _pos(
    key: PositionKey = BTC_KEY,
    qty: D = D("0.002"),
    entry: D = D("60000.0"),
    mark: D = D("61000.0"),
    liq: D = D("50000.0"),
    lev: int = 200,
    stop: ProtectiveOrder | None = None,
    tp: ProtectiveOrder | None = None,
    upnl: D = D("0"),
) -> PositionState:
    return PositionState(key, qty, entry, lev, mark, liq, stop, tp, unrealized_profit=upnl)


def _chk_risk(dto: Any, expected: D) -> None:
    assert dto.risk_percent == expected and dto.min == D("0.005") and dto.max == D("0.05")
    assert (
        dto.step == D("0.005") and dto.presets == PRESETS and dto.risk_base == "available_balance"
    )
    assert not hasattr(dto, "max_leverage") and not hasattr(dto, "max_entry_deviation_pct")


def _msgs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def _has(msgs: list[str], *needles: str) -> bool:
    return any(all(n in msg for n in needles) for msg in msgs)


async def _do_confirm(svc: UserApplicationService, uid: int, act: m.ConfirmationAction) -> Any:
    return await svc.confirm_action(uid, await svc.begin_confirmation(uid, act))


async def _assert_paused_pol(db: Database) -> None:
    pol = await SettingsRepo(db).get_policy("tg-7")
    assert pol is not None and pol.allow_new_entries is False


async def _rec(
    events: EventRepository,
    kind: str,
    ts: int,
    facts: dict[str, str],
    key: str,
    ref: str | None = "ref-1",
) -> None:
    await events.record(
        SCOPE,
        kind=kind,
        occurred_at=ts,
        recorded_at=ts,
        facts=facts,
        dedup_key=key,
        trade_ref=ref,
        notify_eligible=False,
    )


@pytest.fixture
async def environment(db: Database):
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", U1)
    users = TelegramUserRepo(db)
    await users.upsert(7, 700, account_id="tg-7")
    await users.upsert(99, 990, role="ADMIN")
    await users.upsert(100, 1000, role="ADMIN")
    settings = SettingsRepo(db)
    await settings.upsert_policy(
        RiskPolicy(D("0.01"), 3, D("0.02"), enabled=True, allow_new_entries=False), "tg-7"
    )
    t0 = datetime(2026, 8, 23, 11, 59, tzinfo=UTC).isoformat()
    await AgentValidationRepo(db).upsert("tg-7", validation=_val(checked_at=t0))
    await settings.set_flags({"ready": "true", "allow_new_entries": "true"})
    rt, onb, clk = FakeRuntime(db), FakeOnboarding(), FakeClock()
    svc = UserApplicationService(
        rt, admin_ids=[100], onboarding=onb, emergency_controller=rt.emergency_controller, clock=clk
    )
    return db, rt, onb, clk, svc


async def test_authorization_is_private_numeric_and_env_admin_authoritative(environment) -> None:
    _, _, _, _, svc = environment
    allowed = await svc.authorize(7, 700, "private")
    assert allowed.allowed and allowed.role is m.UserRole.USER
    for u, cid, ct in (
        (7, 701, "private"),
        (7, 700, "group"),
        (True, 700, "private"),
        (99, 990, "private"),
    ):
        assert not (await svc.authorize(u, cid, ct)).allowed
    admin = await svc.authorize(100, 1000, "private")
    assert admin.allowed and admin.role is m.UserRole.ADMIN
    assert not (await svc.authorize(100, 1001, "private")).allowed
    assert not (await svc.authorize(100, 1000, "group")).allowed
    with pytest.raises(m.AuthorizationError):
        await svc.dashboard(99)


async def test_access_request_is_durable_and_env_admin_approval_opens_menu_access(
    environment,
) -> None:
    _, _, _, _, svc = environment
    assert await svc.access_request(8) is None
    pending = await svc.submit_access_request(
        8, 800, username="bad-name", display_name="  Second\n Account  "
    )
    dup = await svc.submit_access_request(8, 800, username="ignored", display_name="Ignored")
    assert pending.status is m.AccessRequestStatus.PENDING and pending.created
    assert dup.request_id == pending.request_id and not dup.created
    assert pending.username is None and pending.display_name == "Second Account"
    assert (await svc.admin_dashboard(100)).pending_access_requests == 1
    assert (await svc.admin_access_requests(100)).items == (pending,)
    with pytest.raises(m.AuthorizationError):
        await svc.admin_decide_access(99, pending.request_id, approve=True)

    app = await svc.admin_decide_access(100, pending.request_id, approve=True)
    rep = await svc.admin_decide_access(100, pending.request_id, approve=False)
    assert app.status is m.AccessRequestStatus.APPROVED and app.decision_changed
    assert rep.status is m.AccessRequestStatus.APPROVED and not rep.decision_changed
    ctx = await svc.authorize(8, 800, "private")
    assert ctx.allowed and ctx.role is m.UserRole.USER
    assert (await svc.admin_dashboard(100)).pending_access_requests == 0


async def test_dashboard_status_risk_activity_and_notifications_are_safe(environment) -> None:
    db, rt, _, _, svc = environment
    facts = {"symbol": "BTCUSDT", "side": "LONG", "entry_qty": "0.016", "entry_price": "62400"}
    await _rec(
        EventRepository(db), "POSITION_OPENED", 1_700_000_000_000, facts, "evt:dashboard:opened"
    )
    await NotificationOutboxRepo(db).enqueue(
        "event-1", 7, 700, "status", "INFO", "safe text", account_id="tg-7"
    )

    dash = await svc.dashboard(7)
    assert dash.copy_state is C.PAUSED and dash.account_masked != U1
    assert dash.signer_masked == "0x2222…2222" and dash.risk_percent == D("0.01")

    st = await svc.status(7, refresh=True)
    assert st.positions_count == 0 and st.state is S.READY and st.aster_state is m.AsterState.OK
    assert st.permissions_state is P.VALID and st.reason is R.NONE and st.remediation is None
    assert any(a[0] == "refresh_snapshot" for a in rt.actions)

    _chk_risk(await svc.risk(7), D("0.01"))
    act = await svc.activity(7)
    it = act.items[0]
    assert it.title.splitlines()[0] == "Открыта BTCUSDT · LONG" and it.category.value == "trade"
    assert it.status.value == "completed" and it.remediation is None and act.filter.value == "all"
    assert "never-display" not in it.title
    notif = await svc.notification_settings(7)
    assert notif.pending == 1 and notif.last_delivery_at is None


async def test_positions_service_mapping_and_safety_checks(environment) -> None:
    _, rt, _, _, svc = environment
    btc_stop = _prot(coid="btc-stop-coid", order_id=12345, close_position=True, orig_qty=D(0))
    btc_tp = _prot(
        coid="btc-tp-coid",
        order_id=12346,
        otype="TAKE_PROFIT_MARKET",
        stop_price=D("65000.0"),
        close_position=True,
        orig_qty=D(0),
    )
    eth_k, sol_k = PositionKey("ETHUSDT", PosSide.SHORT), PositionKey("SOLUSDT", PosSide.LONG)
    snap = {
        "positions": {
            BTC_KEY: _pos(BTC_KEY, stop=btc_stop, tp=btc_tp, upnl=D("2.0")),
            eth_k: _pos(
                eth_k, D("0.05"), D("3000.0"), D("2950.0"), D("3500.0"), 100, upnl=D("2.5")
            ),
            sol_k: _pos(sol_k, D("0.0"), D("150.0"), D("150.0"), D("0.0"), 50),
        },
        "open_orders": [],
    }
    rt.refresh_snapshot = rt.cached_snapshot = lambda _aid: snap

    res = await svc.positions(7, refresh=True)
    assert res.count == 2 and len(res.positions) == 2
    btc, eth = res.positions
    assert btc.symbol == "BTCUSDT" and btc.side == m.PositionSide.LONG and btc.qty == D("0.002")
    assert btc.entry_price == D("60000.0") and btc.mark_price == D("61000.0")
    assert (
        btc.unrealized_profit == D("2.0")
        and btc.leverage == 200
        and btc.protection_state == PP.PROTECTED
    )
    assert btc.stop_price == D("59000.0") and btc.take_profit_price == D("65000.0")
    assert btc.risk_to_stop_usdt == D("4.004")
    raw = repr(res)
    assert all(tok not in raw for tok in ("btc-stop-coid", "12345", "tg-7"))
    assert eth.symbol == "ETHUSDT" and eth.side == m.PositionSide.SHORT
    assert eth.protection_state == PP.MISSING_STOP and eth.risk_to_stop_usdt is None


async def test_positions_freshness_ttl_and_refresh_failure_fallback(environment) -> None:
    _, rt, _, clk, svc = environment
    stop = _prot(coid="btc-stop-coid", order_id=12345, close_position=True, orig_qty=D(0))
    st: dict[str, Any] = {
        "snap": {
            "positions": {BTC_KEY: _pos(BTC_KEY, stop=stop, upnl=D("2.0"))},
            "open_orders": [],
        },
        "at": None,
    }

    async def refresh_snap(_aid: str) -> Any:
        st["at"] = clk()
        return st["snap"], st["at"]

    async def cached_snap(_aid: str) -> Any:
        return st["snap"], st["at"]

    rt.refresh_snapshot, rt.cached_snapshot = refresh_snap, cached_snap
    fresh = await svc.positions(7, refresh=True)
    assert fresh.is_stale is False and fresh.positions[0].risk_to_stop_usdt == D("4.004")

    clk.advance(45)
    exp = await svc.positions(7, refresh=False)
    assert exp.is_stale is True and exp.snapshot_captured_at is not None
    assert exp.positions[0].risk_to_stop_usdt is None

    clk.advance(-45)

    async def fail_refresh(_aid: str) -> None:
        raise RuntimeError("aster transport is down")

    rt.refresh_snapshot = fail_refresh
    fb = await svc.positions(7, refresh=True)
    assert fb.is_stale is True and fb.message is not None
    assert fb.positions[0].risk_to_stop_usdt is None and fb.positions[0].symbol == "BTCUSDT"


async def test_positions_stop_validation_strict_side_and_coverage(environment) -> None:
    _, rt, _, _, svc = environment
    cases = [
        (_prot(side=Side.BUY), PP.UNCONFIRMED),
        (_prot(orig_qty=D("0")), PP.UNCONFIRMED),
        (_prot(orig_qty=D("0.001")), PP.PARTIAL_STOP),
        (_prot(orig_qty=D("0.002")), PP.PROTECTED),
    ]
    for stop, expected in cases:
        snap = {"positions": {BTC_KEY: _pos(BTC_KEY, stop=stop)}, "open_orders": []}
        rt.refresh_snapshot = rt.cached_snapshot = lambda _aid, s=snap: s
        dto = (await svc.positions(7, refresh=True)).positions[0]
        assert dto.protection_state is expected
        if expected is not PP.PROTECTED:
            assert dto.risk_to_stop_usdt is None


async def test_user_views_reflect_global_pause_even_with_active_account_policy(environment) -> None:
    db, _, _, _, svc = environment
    await SettingsRepo(db).patch_policy("tg-7", allow_new_entries=True)
    await SettingsRepo(db).set_flag("allow_new_entries", "false")
    dash, st = await svc.dashboard(7), await svc.status(7)
    assert (
        dash.copy_state is C.PAUSED
        and dash.message == "global pause is active"
        and st.copy_state is C.PAUSED
    )


async def test_status_cache_and_refresh_boundaries_are_explicit(environment) -> None:
    _, rt, _, _, svc = environment
    rt.actions.clear()
    await svc.status(7, refresh=False)
    assert any(a[0] == "cached_snapshot" for a in rt.actions)
    assert (
        not any(a[0] == "refresh_snapshot" for a in rt.actions) and rt.permission_refresh_calls == 0
    )
    await svc.status(7, refresh=True)
    assert any(a[0] == "refresh_snapshot" for a in rt.actions) and rt.permission_refresh_calls == 1


async def test_direct_connect_replacement_and_secret_safe_failures(environment) -> None:
    _, _, onb, _, svc = environment
    creds = _creds()
    with pytest.raises(m.ValidationError):
        await svc.connect_direct(7, creds)
    assert not onb.connected
    res = await svc.replace_direct(7, creds)
    assert res.paused and onb.replaced[0].signer_private_key == "private-key-value"
    assert "private-key-value" not in repr(res)


@pytest.mark.parametrize(
    "code",
    [
        OnboardingErrorCode.INVALID_INPUT,
        OnboardingErrorCode.AGENT_NOT_FOUND,
        OnboardingErrorCode.AGENT_SIGNER_MISMATCH,
        OnboardingErrorCode.AGENT_READ_PERMISSION,
        OnboardingErrorCode.AGENT_PERP_PERMISSION,
        OnboardingErrorCode.AGENT_WITHDRAW_PERMISSION,
        OnboardingErrorCode.AGENT_EXPIRED,
        OnboardingErrorCode.AGENT_IP_WHITELIST,
        OnboardingErrorCode.SIGNED_READ_FAILED,
        OnboardingErrorCode.ACCOUNT_NOT_FLAT,
        OnboardingErrorCode.OPEN_ORDERS_PRESENT,
        OnboardingErrorCode.POSITION_MODE_MISMATCH,
        OnboardingErrorCode.COMMIT_FAILED,
        OnboardingErrorCode.ACTIVATION_FAILED,
    ],
)
async def test_direct_connect_preserves_typed_onboarding_code_before_commit(
    environment, code
) -> None:
    db, _, onb, _, svc = environment
    await TelegramUserRepo(db).upsert(8, 800, role="USER")

    async def reject(_req: Any) -> None:
        raise OnboardingError(code)

    onb.onboard = reject
    with pytest.raises(m.OnboardingApplicationError) as exc:
        await svc.connect_direct(8, _creds(U3, U4, "fresh-secret"))
    assert (
        exc.value.code is code and onb.connected == [] and await AccountRepo(db).get("tg-8") is None
    )
    assert "fresh-secret" not in repr(exc.value)


async def test_connect_audit_keeps_typed_rejection_and_credentials_out_of_logs(
    environment, caplog
) -> None:
    db, _, onb, _, svc = environment
    await TelegramUserRepo(db).upsert(8, 800, role="USER")
    secret = "connect-audit-private-secret"

    async def reject(_req: Any) -> None:
        raise OnboardingError(OnboardingErrorCode.AGENT_NOT_FOUND)

    onb.onboard = reject
    with caplog.at_level("INFO"), pytest.raises(m.OnboardingApplicationError):
        await svc.connect_direct(8, _creds(U3, U4, secret))
    msgs = _msgs(caplog)
    assert _has(
        msgs,
        "onboarding_audit event=attempt mode=connect user_id=8 account_id=tg-8",
        "paused=unknown",
    )
    assert _has(
        msgs,
        "onboarding_audit event=rejected mode=connect",
        "category=validation",
        "code=agent_not_found",
        "result=rejected",
        "paused=unknown",
    )
    joined = "\n".join(msgs)
    assert all(tok not in joined for tok in (U3, U4, secret))


async def test_connect_replace_and_recovery_audits_are_distinct_and_paused(
    environment, caplog
) -> None:
    db, rt, _, _, svc = environment
    await TelegramUserRepo(db).upsert(8, 800, role="USER")
    with caplog.at_level("INFO"):
        assert (await svc.connect_direct(8, _creds(U3, U4, "fresh-audit-secret"))).paused is True
    assert _has(_msgs(caplog), "event=success mode=connect", "account_id=tg-8", "paused=true")

    caplog.clear()
    rt.follower_registry.account_ids.clear()
    rt.recover_runtime = True
    rec = _creds(U1, U2, "recovery-audit-secret")
    with caplog.at_level("INFO"):
        assert (await svc.connect_direct(7, rec)).paused is True
    assert _has(
        _msgs(caplog),
        "event=recovered mode=connect",
        "result=recovered",
        "account_id=tg-7",
        "paused=true",
    )

    caplog.clear()
    with caplog.at_level("INFO"):
        assert (await svc.replace_direct(7, rec)).paused is True
    msgs = _msgs(caplog)
    assert _has(msgs, "event=attempt mode=replace", "account_id=tg-7", "paused=unknown")
    assert _has(msgs, "event=success mode=replace", "account_id=tg-7", "paused=true")


async def test_unexpected_onboarding_failure_audit_has_type_without_payload(
    environment, caplog
) -> None:
    _, _, onb, _, svc = environment
    marker = "exchange raw payload should not be logged"

    async def fail(_req: Any, *, preflight: Any) -> None:
        raise RuntimeError(marker)

    onb.fail_replace, onb.replace = True, fail
    with caplog.at_level("INFO"), pytest.raises(m.ServiceUnavailableError):
        await svc.replace_direct(7, _creds(U1, U2, "unexpected-audit-secret"))
    msgs = _msgs(caplog)
    assert _has(
        msgs,
        "event=rejected mode=replace",
        "category=unexpected",
        "exception_type=RuntimeError",
        "paused=unknown",
    )
    joined = "\n".join(msgs)
    assert marker not in joined and "unexpected-audit-secret" not in joined


async def test_replacement_preflight_error_keeps_old_account_and_typed_code(environment) -> None:
    db, rt, onb, _, svc = environment

    async def reject(_req: Any) -> None:
        raise OnboardingError(OnboardingErrorCode.AGENT_NOT_FOUND)

    onb.preflight = reject
    with pytest.raises(m.OnboardingApplicationError) as exc:
        await svc.replace_direct(7, _creds(U1, U2, "replacement-secret"))
    assert exc.value.code is OnboardingErrorCode.AGENT_NOT_FOUND
    acc = await AccountRepo(db).get("tg-7")
    assert acc is not None and int(acc["enabled"]) == 1 and rt.events == [] and onb.replaced == []


async def test_direct_connect_recovers_committed_account_without_runtime(environment) -> None:
    _, rt, onb, _, svc = environment
    rt.follower_registry.account_ids.clear()
    rt.recover_runtime = True
    res = await svc.connect_direct(7, _creds(U1, U2, "not-recommitted"))
    assert res.paused is True and res.message == "account runtime recovered paused"
    assert not onb.connected and rt.follower_registry.get("tg-7") is not None


async def test_decimal_validation_and_pause_resume_confirmation(environment) -> None:
    _, rt, _, _, svc = environment
    bad: Any = 0.1
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=bad))
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("1.1")))

    assert (await svc.pause(7)).copy_state is C.PAUSED
    conf = await svc.begin_confirmation(7, A.RESUME)
    assert (await svc.confirm_action(7, conf)).copy_state is C.ACTIVE
    assert ("reconcile_account", "tg-7") in rt.actions
    with pytest.raises(m.ConfirmationExpiredError):
        await svc.confirm_action(7, conf)


async def test_control_audit_logs_safe_control_round_trips_and_states(environment, caplog) -> None:
    _, _, _, _, svc = environment
    caplog.clear()
    with caplog.at_level("INFO"):
        with pytest.raises(m.ValidationError):
            await svc.update_risk(
                7,
                m.RiskUpdateInput(
                    risk_percent=D("0.02"), max_leverage=5, max_entry_deviation_pct=D("0.03")
                ),
            )
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("0.04")))
        await svc.set_notifications(7, False)
        await svc.set_notifications(7, True)
        await svc.pause(7)
        await _do_confirm(svc, 7, A.RESUME)

    msgs = _msgs(caplog)
    risk_ok = [msg for msg in msgs if "control_audit action=update_risk result=success" in msg]
    assert (
        len(risk_ok) == 1
        and "changed_fields=risk_percent" in risk_ok[0]
        and "0.04" not in risk_ok[0]
    )
    notif_ok = [
        msg for msg in msgs if "control_audit action=set_notifications result=success" in msg
    ]
    assert _has(notif_ok, "state=disabled") and _has(notif_ok, "state=enabled")
    assert _has(msgs, "control_audit action=pause result=success", "state=paused")
    assert _has(msgs, "control_audit action=confirm_resume result=success", "state=resumed")


async def test_admin_control_audit_logs_terminal_state_and_safe_targets(
    environment, caplog
) -> None:
    db, _, _, _, svc = environment
    admin_id = next(iter(svc._admin_ids))
    t_uid = max(svc._admin_ids) + 1000
    a_uid, r_uid = t_uid + 1, t_uid + 2
    aid = str((await AccountRepo(db).get_all(role="follower"))[0]["id"])
    a_req = await svc.submit_access_request(a_uid, a_uid * 10, username=None, display_name=None)
    r_req = await svc.submit_access_request(r_uid, r_uid * 10, username=None, display_name=None)

    caplog.clear()
    with caplog.at_level("INFO"):
        await svc.admin_allow_user(admin_id, t_uid)
        await svc.admin_set_user_access(admin_id, t_uid, False)
        await svc.admin_set_user_access(admin_id, t_uid, True)
        await svc.admin_decide_access(admin_id, a_req.request_id, approve=True)
        await svc.admin_decide_access(admin_id, a_req.request_id, approve=False)
        await svc.admin_decide_access(admin_id, r_req.request_id, approve=False)
        await svc.admin_reconcile(admin_id, aid)
        await svc.admin_reconcile(admin_id)
        await svc.admin_pause(admin_id, await svc.begin_confirmation(admin_id, A.GLOBAL_PAUSE))
        await svc.admin_resume(admin_id, await svc.begin_confirmation(admin_id, A.GLOBAL_RESUME))
        await svc.admin_emergency(
            admin_id, await svc.begin_confirmation(admin_id, A.GLOBAL_EMERGENCY)
        )

    msgs = _msgs(caplog)
    assert _has(
        msgs,
        "control_audit action=admin_allow_user result=success",
        f"target_user_id={t_uid}",
        "changed_fields=access_enabled",
        "state=enabled",
    )
    set_ok = [
        msg for msg in msgs if "control_audit action=admin_set_user_access result=success" in msg
    ]
    assert _has(set_ok, f"target_user_id={t_uid}", "state=disabled") and _has(
        set_ok, f"target_user_id={t_uid}", "state=enabled"
    )
    dec_ok = [
        msg for msg in msgs if "control_audit action=admin_decide_access result=success" in msg
    ]
    app_ok = [msg for msg in dec_ok if f"target_user_id={a_uid}" in msg]
    rej_ok = [msg for msg in dec_ok if f"target_user_id={r_uid}" in msg]
    assert len(app_ok) == 2 and _has(
        app_ok, "state=approved", "changed_fields=status,access_enabled"
    )
    assert any("state=approved" in msg and "changed_fields=" not in msg for msg in app_ok)
    assert len(rej_ok) == 1 and "changed_fields=status state=rejected" in rej_ok[0]
    dec_att = [
        msg for msg in msgs if "control_audit action=admin_decide_access result=attempt" in msg
    ]
    assert len(dec_att) == 3 and all("target_user_id=" not in msg for msg in dec_att)
    assert all(
        f"target_user_id={rid}" not in msg
        for msg in dec_att
        for rid in (a_req.request_id, r_req.request_id)
    )
    rec_ok = [msg for msg in msgs if "control_audit action=admin_reconcile result=success" in msg]
    assert len(rec_ok) == 2 and _has(rec_ok, "state=account") and _has(rec_ok, "state=all")
    addr = (await AccountRepo(db).get(aid))["user_address"]
    assert all(aid not in msg and addr not in msg and "0x" not in msg for msg in rec_ok)
    for act, fields, st in (
        ("admin_pause", "allow_new_entries", "paused"),
        ("admin_resume", "allow_new_entries", "resumed"),
        ("admin_emergency", "allow_new_entries,emergency_active", "emergency"),
    ):
        assert _has(
            msgs,
            f"control_audit action={act} result=success",
            f"changed_fields={fields}",
            f"state={st}",
        )

    caplog.clear()
    bad_en: Any = "opaque token"
    with caplog.at_level("WARNING"), pytest.raises(m.ValidationError):
        await svc.admin_set_user_access(admin_id, t_uid, bad_en)
    rej = [
        msg
        for msg in _msgs(caplog)
        if "control_audit action=admin_set_user_access result=rejected" in msg
    ]
    assert (
        rej
        and _has(rej, "category=validation code=invalid_input")
        and all("opaque token" not in msg for msg in rej)
    )


async def test_control_audit_rejected_is_safe_and_logging_cannot_change_semantics(
    environment, caplog, monkeypatch
) -> None:
    _, _, _, _, svc = environment
    payload = "raw exchange payload private_key=never-log"

    async def fail_patch(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError(payload)

    monkeypatch.setattr(svc._settings, "patch_policy", fail_patch)
    with caplog.at_level("INFO"), pytest.raises(m.ServiceUnavailableError):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("0.02")))
    rej = [
        msg for msg in _msgs(caplog) if "control_audit action=update_risk result=rejected" in msg
    ]
    assert (
        rej
        and _has(rej, "category=service_unavailable code=service_unavailable")
        and payload not in "\n".join(rej)
    )

    def broken_audit(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("audit sink failure")

    monkeypatch.setattr(service_module, "log_control_audit", broken_audit)
    assert (await svc.set_notifications(7, False)).enabled is False
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("1.1")))


async def test_confirmation_is_ttl_bound_to_user_action_and_account(environment) -> None:
    _, _, _, clk, svc = environment
    with pytest.raises(m.AuthorizationError):
        await svc.begin_confirmation(7, A.EMERGENCY)
    with pytest.raises(m.AuthorizationError):
        await svc.confirm_action(7, m.Confirmation("forged", A.EMERGENCY, "tg-7"))
    conf = await svc.begin_confirmation(7, A.RESUME)
    with pytest.raises(m.AuthorizationError):
        await svc.confirm_action(
            7, m.Confirmation(conf.token, A.DISCONNECT, conf.account_id, conf.expires_at)
        )
    clk.advance(61)
    with pytest.raises(m.ConfirmationExpiredError):
        await svc.confirm_action(7, conf)


async def test_confirmation_is_invalidated_by_credential_replacement(environment) -> None:
    _, rt, _, _, svc = environment
    conf = await svc.begin_confirmation(7, A.DISCONNECT)
    rt.account_version_value = "credentials-v2"
    with pytest.raises(m.ConfirmationExpiredError, match="account has changed"):
        await svc.confirm_action(7, conf)


async def test_emergency_disconnect_and_admin_controls_are_real_effects(environment) -> None:
    db, rt, _, _, svc = environment
    with pytest.raises(m.AuthorizationError):
        await svc.begin_confirmation(7, A.EMERGENCY)
    assert (
        not rt.emergency_controller.account_calls
        and await SettingsRepo(db).get_flag("emergency_active") is None
    )
    disc = await _do_confirm(svc, 7, A.DISCONNECT)
    assert rt.disconnect_called and disc.copy_state is C.EMPTY
    await svc.admin_emergency(100, await svc.begin_confirmation(100, A.GLOBAL_EMERGENCY))
    assert ("pause_entries",) in rt.actions and ("reopen_entries_while_paused",) in rt.actions
    assert rt.emergency_controller.global_calls
    with pytest.raises(m.AuthorizationError):
        await svc.begin_confirmation(7, A.GLOBAL_PAUSE)


async def test_missing_destructive_adapter_fails_closed(environment) -> None:
    db, rt, _, _, _ = environment
    no_em = FakeRuntime(db)
    no_em.follower_registry, no_em.settings, no_em.emergency_controller = (
        rt.follower_registry,
        rt.settings,
        None,
    )
    with pytest.raises(m.AuthorizationError):
        await UserApplicationService(no_em, admin_ids=[100]).begin_confirmation(7, A.EMERGENCY)
    assert not any(a[0] == "emergency" for a in no_em.actions)


async def test_confirmation_token_has_presenter_budget_and_is_single_use(environment) -> None:
    _, _, _, _, svc = environment
    confs = [await svc.begin_confirmation(7, act) for act in (A.RESUME, A.DISCONNECT)]
    assert all(
        len(c.token.encode()) <= 16 and c.token.isascii() and "private" not in repr(c).casefold()
        for c in confs
    )
    await svc.confirm_action(7, confs[0])
    with pytest.raises(m.ConfirmationExpiredError):
        await svc.confirm_action(7, confs[0])


async def test_stale_permission_refresh_is_signed_adapter_result_and_persisted(environment) -> None:
    db, rt, _, clk, svc = environment
    await AgentValidationRepo(db).upsert(
        "tg-7", validation=_val(checked_at="2026-08-23T11:00:00+00:00")
    )
    clk.value = datetime(2026, 8, 23, 12, 2, tzinfo=UTC)
    await _do_confirm(svc, 7, A.RESUME)
    row = await AgentValidationRepo(db).get("tg-7")
    assert (
        rt.permission_refresh_calls == 1
        and row is not None
        and row["checked_at"] == "2026-08-23T12:02:00+00:00"
    )


async def test_pause_missing_barrier_does_not_mutate_policy(environment) -> None:
    db, rt, _, _, svc = environment
    rt.pause_account = None
    with pytest.raises(m.ServiceUnavailableError):
        await svc.pause(7)
    await _assert_paused_pol(db)


async def test_global_pause_resume_are_durable_and_reopen_admission(environment) -> None:
    db, rt, _, _, svc = environment
    await svc.admin_pause(100, await svc.begin_confirmation(100, A.GLOBAL_PAUSE))
    assert await SettingsRepo(db).get_flag("allow_new_entries") == "false" and rt.admission_open
    assert rt.actions.index(("pause_entries",)) < rt.actions.index(("reopen_entries_while_paused",))
    assert ("resume_entries",) not in rt.actions

    await svc.admin_resume(100, await svc.begin_confirmation(100, A.GLOBAL_RESUME))
    assert await SettingsRepo(db).get_flag("allow_new_entries") == "true" and rt.admission_open
    assert ("resume_entries",) in rt.actions


async def test_resume_requires_confirmation_even_when_master_has_no_positions(environment) -> None:
    db, rt, _, _, svc = environment
    rt.master_has_positions = False
    await svc.pause(7)
    await _assert_paused_pol(db)
    with pytest.raises(m.ConfirmationExpiredError):
        await svc.resume(7)
    dash = await svc.resume(7, confirmation=await svc.begin_confirmation(7, A.RESUME))
    assert (
        dash.copy_state is C.ACTIVE
        and (await SettingsRepo(db).get_policy("tg-7")).allow_new_entries is True
    )


async def test_resume_safety_rejects_manual_or_external_state_without_reopen(environment) -> None:
    db, rt, _, _, svc = environment
    rt.fail_resume_safety = m.StaleOperationError("manual state")
    await svc.pause(7)
    with pytest.raises(m.StaleOperationError):
        await _do_confirm(svc, 7, A.RESUME)
    await _assert_paused_pol(db)
    assert not any(a[0] == "resume" for a in rt.actions)


async def test_resume_rechecks_global_pause_at_mutation_boundary(environment) -> None:
    db, rt, _, _, svc = environment
    await svc.pause(7)

    async def race(_aid: str, _snap: Any) -> None:
        await SettingsRepo(db).set_flag("allow_new_entries", "false")

    rt.validate_resume_safety = race
    with pytest.raises(m.ServiceUnavailableError, match="global pause"):
        await _do_confirm(svc, 7, A.RESUME)
    await _assert_paused_pol(db)
    assert not any(a[0] == "resume" for a in rt.actions)


async def test_resume_rejects_latched_global_gates_with_distinct_codes(environment) -> None:
    db, _, _, _, svc = environment
    await svc.pause(7)
    await SettingsRepo(db).set_flag("emergency_active", "true")
    with pytest.raises(m.GlobalEmergencyActiveError) as e1:
        await _do_confirm(svc, 7, A.RESUME)
    assert e1.value.public_code == "global_emergency_active"

    await SettingsRepo(db).set_flags({"emergency_active": "false", "allow_new_entries": "false"})
    with pytest.raises(m.GlobalPauseActiveError) as e2:
        await _do_confirm(svc, 7, A.RESUME)
    assert e2.value.public_code == "global_pause_active"


async def test_resume_rejects_credential_change_after_signed_checks(environment) -> None:
    db, rt, _, _, svc = environment
    await svc.pause(7)

    async def race(_aid: str, _snap: Any) -> None:
        rt.account_version_value = "credentials-v2"

    rt.validate_resume_safety = race
    with pytest.raises(m.StaleOperationError, match="credentials changed"):
        await _do_confirm(svc, 7, A.RESUME)
    await _assert_paused_pol(db)
    assert not any(a[0] == "resume" for a in rt.actions)


async def test_valid_testnet_permission_override_requires_explicit_adapter_flag(
    environment,
) -> None:
    db, rt, _, clk, svc = environment
    v = _val(ip_whitelist="", status="VALID_OVERRIDE", checked_at=clk.value.isoformat())
    await AgentValidationRepo(db).upsert("tg-7", validation=v)
    rt.permission_override = False
    await svc.pause(7)
    with pytest.raises(m.StaleOperationError):
        await _do_confirm(svc, 7, A.RESUME)
    rt.permission_override = True
    assert (await _do_confirm(svc, 7, A.RESUME)).copy_state is C.ACTIVE


@pytest.mark.parametrize(
    ("age", "err", "exc"),
    [
        pytest.param(timedelta(minutes=2), m.ServiceUnavailableError("down"), None, id="bounded"),
        pytest.param(
            timedelta(minutes=2), AsterError(-2015, "gone"), m.StaleOperationError, id="revoked"
        ),
        pytest.param(
            timedelta(days=2),
            m.ServiceUnavailableError("down"),
            m.ServiceUnavailableError,
            id="expired",
        ),
    ],
)
async def test_resume_testnet_override_cache_boundaries(
    environment, age: timedelta, err: Exception, exc: type[Exception] | None
) -> None:
    db, rt, _, clk, svc = environment
    v = _val(ip_whitelist="", status="VALID_OVERRIDE", checked_at=(clk.value - age).isoformat())
    await AgentValidationRepo(db).upsert("tg-7", validation=v)
    rt.permission_override, rt.permission_refresh_error = True, err
    await svc.pause(7)
    conf = await svc.begin_confirmation(7, A.RESUME)
    if exc is None:
        assert (
            await svc.resume(7, conf)
        ).copy_state is C.ACTIVE and rt.permission_refresh_calls == 1
    else:
        with pytest.raises(exc):
            await svc.resume(7, conf)
        await _assert_paused_pol(db)


async def test_disconnect_safety_failure_keeps_account_enabled_and_credentials(environment) -> None:
    db, rt, _, _, svc = environment
    rt.lifecycle.safe = False
    with pytest.raises(m.ServiceUnavailableError):
        await _do_confirm(svc, 7, A.DISCONNECT)
    acc = await AccountRepo(db).get("tg-7")
    assert acc is not None and int(acc["enabled"]) == 1
    await _assert_paused_pol(db)
    assert not rt.disconnect_called and not rt.lifecycle.unpublished


async def test_replacement_preflight_pause_safe_commit_and_runtime_cas(environment) -> None:
    db, rt, onb, _, svc = environment
    res = await svc.replace_direct(7, _creds())
    assert res.paused and onb.events == ["preflight", "replace"] and rt.lifecycle.published
    assert rt.events.index("safe") < rt.events.index("publish")
    await _assert_paused_pol(db)


async def test_replacement_failure_leaves_old_runtime_and_account_usable(environment) -> None:
    db, rt, onb, _, svc = environment
    onb.fail_replace = True
    with pytest.raises(m.ServiceUnavailableError):
        await svc.replace_direct(7, _creds())
    acc = await AccountRepo(db).get("tg-7")
    assert (
        acc is not None
        and int(acc["enabled"]) == 1
        and not rt.lifecycle.published
        and not rt.lifecycle.unpublished
    )


async def test_connect_fresh_account_and_recovery_rejection_are_explicit(environment) -> None:
    db, rt, onb, _, svc = environment
    await TelegramUserRepo(db).upsert(8, 800, role="USER")
    res = await svc.connect_direct(8, _creds(U3, U4, "fresh-secret"))
    assert res.account_id == "tg-8" and onb.connected[-1].telegram_user_id == 8
    rt.follower_registry.account_ids.clear()
    rt.recover_runtime = False
    with pytest.raises(m.ServiceUnavailableError):
        await svc.connect_direct(7, _creds(U1, U2, "retry-secret"))


async def test_connect_and_replace_validate_inputs_and_authority(environment) -> None:
    _, _, onb, _, svc = environment
    with pytest.raises(m.AuthorizationError):
        await svc.connect_direct(404, _creds("user", "signer", "key"))
    assert (await svc.connect_direct(100, _creds(U4, U5, "admin-key"))).account_id == "tg-100"
    bad: Any = object()
    with pytest.raises(m.ValidationError):
        await svc.connect_direct(7, bad)
    with pytest.raises(m.ValidationError):
        await svc.replace_direct(7, _creds(U3, U2, "key"))
    assert [r.telegram_user_id for r in onb.connected] == [100]


@pytest.mark.parametrize(
    "values",
    [
        m.RiskUpdateInput(risk_percent=D("0")),
        m.RiskUpdateInput(risk_percent=D("1.01")),
        m.RiskUpdateInput(risk_percent=D("0.004")),
        m.RiskUpdateInput(risk_percent=D("0.06")),
        m.RiskUpdateInput(risk_percent=D("0.012")),
        m.RiskUpdateInput(max_leverage=True),
        m.RiskUpdateInput(max_leverage=0),
        m.RiskUpdateInput(max_entry_deviation_pct=D("-0.1")),
        m.RiskUpdateInput(max_entry_deviation_pct=D("1.1")),
        m.RiskUpdateInput(risk_percent=D("NaN")),
    ],
)
async def test_risk_update_rejects_invalid_values(environment, values) -> None:
    _, _, _, _, svc = environment
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, values)


async def test_risk_update_empty_patch_and_missing_policy_are_safe(environment) -> None:
    db, _, _, _, svc = environment
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, m.RiskUpdateInput())
    await db.execute_write("DELETE FROM copy_settings WHERE account_id='tg-7'")
    with pytest.raises(m.ServiceUnavailableError, match="risk"):
        await svc.risk(7)


async def test_dashboard_status_degraded_disconnected_and_refresh_failure(environment) -> None:
    db, rt, _, _, svc = environment
    await SettingsRepo(db).set_flag("degraded_active", "true")
    deg = await svc.dashboard(7)
    assert deg.copy_state is C.DEGRADED and deg.message == "runtime requires attention"

    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-7'")
    dis = await svc.status(7)
    assert dis.copy_state is C.EMPTY and dis.state is S.BLOCKED
    assert dis.reason is R.ACCOUNT_DISCONNECTED and dis.remediation is M.OPEN_BOT

    await db.execute_write("UPDATE accounts SET enabled=1 WHERE id='tg-7'")
    await SettingsRepo(db).set_flag("degraded_active", "false")

    async def broken_refresh(_aid: str) -> None:
        raise RuntimeError("exchange down")

    rt.refresh_snapshot = broken_refresh
    ref = await svc.status(7, refresh=True)
    assert (
        ref.state is S.STALE and ref.reason is R.ASTER_UNAVAILABLE and ref.remediation is M.REFRESH
    )
    assert (
        ref.positions_count == 0
        and ref.snapshot_captured_at is None
        and ref.last_check_at is not None
    )


async def test_routine_master_reverification_is_not_a_user_facing_degradation(environment) -> None:
    db, _, _, _, svc = environment
    settings = SettingsRepo(db)
    await settings.set_flag("degraded", "periodic-snapshot")
    await settings.set_flags({"ready": "false", "heartbeat_at": str(int(time.time() * 1000))})
    dash = await svc.dashboard(7)
    assert dash.system_state is SYS.READY and dash.copy_state is not C.DEGRADED
    assert (await svc.positions(7)).is_stale is False and (
        await svc.status(7)
    ).system_state is SYS.READY

    await settings.set_flag("degraded", "sweep-failed:tg-7:timeout")
    fault = await svc.dashboard(7)
    assert fault.system_state is SYS.DEGRADED and fault.copy_state is C.DEGRADED
    assert fault.message == "runtime requires attention"
    await settings.set_flag("degraded", "")
    assert (await svc.dashboard(7)).system_state is SYS.DEGRADED


async def test_master_stream_blip_is_not_a_user_facing_fault(environment) -> None:
    db, _, _, _, svc = environment
    settings, now_ms = SettingsRepo(db), str(int(time.time() * 1000))
    for reason in (
        "stream-disconnected",
        "stream-reconnecting",
        "stream-startup-timeout",
        "master-changed-before-ready",
        "master-boundary-not-quiescent",
        "master-recovery:master-dirty:timeout",
    ):
        await settings.set_flag("degraded", reason)
        await settings.set_flags(
            {"degraded_since": now_ms, "ready": "false", "heartbeat_at": now_ms}
        )
        assert (await svc.dashboard(7)).system_state is SYS.READY, reason


async def test_aged_verification_evidence_does_not_paint_the_status_stale(environment) -> None:
    _, rt, _, clk, svc = environment
    base = await svc.status(7, refresh=True)
    assert base.state is S.READY and base.permissions_state is P.VALID

    async def cached_stamped(_aid: str) -> Any:
        return {"positions": {}, "open_orders": []}, datetime(2026, 8, 23, 12, 59, 45, tzinfo=UTC)

    rt.cached_snapshot = cached_stamped
    clk.value = datetime(2026, 8, 23, 13, 0, tzinfo=UTC)
    aged = await svc.status(7)
    assert aged.permissions_state is P.STALE and aged.state is S.READY
    assert aged.reason is R.NONE and aged.remediation is None

    def fail_refresh(_aid: str) -> None:
        raise m.ServiceUnavailableError("signed permission read failed")

    rt.refresh_agent_permission = fail_refresh
    failed = await svc.status(7, refresh=True)
    assert failed.state is S.STALE and failed.reason is R.PERMISSION_STALE


async def test_sustained_routine_window_finally_reads_as_degraded(environment) -> None:
    db, _, _, _, svc = environment
    settings, now_ms = SettingsRepo(db), int(time.time() * 1000)
    await settings.set_flag("degraded", "periodic-snapshot")
    await settings.set_flags(
        {"degraded_since": str(now_ms - 30_000), "ready": "false", "heartbeat_at": str(now_ms)}
    )
    dash = await svc.dashboard(7)
    assert dash.system_state is SYS.DEGRADED and dash.copy_state is C.DEGRADED
    assert (await svc.status(7)).system_state is SYS.DEGRADED


async def test_degraded_episode_clock_survives_rearming_but_not_recovery(environment) -> None:
    db, _, _, _, _ = environment
    settings, now_ms = SettingsRepo(db), int(time.time() * 1000)
    await settings.set_flag("degraded", "periodic-snapshot")
    assert int(str(await settings.get_flag("degraded_since"))) > now_ms - 5_000
    await settings.set_flag("degraded_since", str(now_ms - 60_000))
    await settings.set_flag("degraded", "master-dirty")
    assert str(await settings.get_flag("degraded_since")) == str(now_ms - 60_000)
    await settings.clear_degraded()
    assert await settings.get_flag("degraded_since") == ""
    await settings.set_flag("degraded", "master-dirty")
    assert int(str(await settings.get_flag("degraded_since"))) > now_ms - 5_000


async def test_system_state_handles_stale_bad_heartbeat_and_unknown_runtime(environment) -> None:
    db, rt, _, _, svc = environment
    await SettingsRepo(db).set_flags({"ready": "true", "heartbeat_at": "not-a-number"})
    assert (await svc.dashboard(7)).system_state.value == "stale"
    await SettingsRepo(db).set_flag("ready", "mystery")
    rt.ready = False
    assert (await svc.dashboard(7)).system_state.value == "unknown"
    await SettingsRepo(db).set_flag("ready", "false")
    assert (await svc.dashboard(7)).system_state.value == "unknown"


async def test_activity_paging_validation_and_notification_toggle(environment) -> None:
    db, _, _, clk, svc = environment
    events, base_ms = EventRepository(db), clk.ms() - 600_000
    for i in range(11):
        await _rec(
            events,
            "POSITION_OPENED",
            base_ms + i,
            {"symbol": "BTCUSDT", "side": "LONG", "entry_qty": "0.1"},
            f"evt:page:{i}",
        )
    p0, p1 = await svc.activity(7), await svc.activity(7, page=1)
    assert (
        p0.has_next
        and p1.has_previous
        and p1.page == 1
        and len(p0.items) == 10
        and len(p1.items) == 1
    )
    it = p0.items[0]
    assert it.category.value == "trade" and it.title.splitlines()[0] == "Открыта BTCUSDT · LONG"
    assert it.status.value == "completed" and it.symbol == "BTCUSDT"
    bad: Any = svc
    for kw in ({"page": -1}, {"page": True}, {"filter": "invalid_filter"}):
        with pytest.raises(m.ValidationError):
            await bad.activity(7, **kw)
    assert (await svc.set_notifications(7, False)).enabled is False
    assert (await svc.notification_settings(7)).enabled is False
    with pytest.raises(m.ValidationError):
        await bad.set_notifications(7, "false")


async def test_activity_safe_mapping_filters_and_sorts(environment) -> None:
    db, _, _, clk, svc = environment
    events, base = EventRepository(db), clk.ms() - 1_800_000
    specs: list[tuple[str, str, dict[str, str], str | None]] = [
        (
            "trade-open",
            "POSITION_OPENED",
            {"symbol": "BTCUSDT", "side": "LONG", "entry_qty": "0.016", "entry_price": "62400"},
            "ref-open",
        ),
        (
            "trade-stop",
            "PROTECTION_SET",
            {"symbol": "BTCUSDT", "slot": "stop", "new_price": "61500"},
            "ref-open",
        ),
        (
            "trade-close",
            "POSITION_CLOSED",
            {
                "symbol": "ETHUSDT",
                "side": "SHORT",
                "entry_price": "2600",
                "exit_price": "2550",
                "realized_gross": "5.5",
            },
            "ref-close",
        ),
        ("sys-risk", "RISK_CHANGED", {"risk_percent": "0.02", "previous_percent": "0.01"}, None),
        ("sys-pause", "COPY_PAUSED", {"symbol": "BTCUSDT"}, None),
        ("sys-skip", "ENTRY_SKIPPED", {"symbol": "SOLUSDT", "reason": "ENTRY_DEVIATION"}, None),
    ]
    for i, (name, kind, facts, ref) in enumerate(specs):
        await _rec(events, kind, base + i * 60_000, facts, f"evt:safe:{name}", ref)

    all_p = await svc.activity(7)
    assert all_p.filter.value == "all" and all_p.page == 0 and all_p.has_next is False
    assert [i.title.splitlines()[0] for i in all_p.items] == [
        "Вход SOLUSDT пропущен",
        "Копирование приостановлено. Открытые позиции и защита продолжают работать.",
        "Риск на сделку изменён: 1,0% → 2,0%",
        "Закрыта ETHUSDT · SHORT",
        "Стоп BTCUSDT установлен: 61 500",
        "Открыта BTCUSDT · LONG",
    ]
    trd_p, sys_p = await svc.activity(7, filter="trade"), await svc.activity(7, filter="system")
    assert {i.category for i in trd_p.items} == {m.ActivityCategory.TRADE} and all(
        i.symbol for i in trd_p.items
    )
    assert trd_p.filter.value == "trade" and {i.category for i in sys_p.items} == {
        m.ActivityCategory.SYSTEM
    }
    assert [i.title for i in (await svc.activity(7, filter="trade")).items] == [
        i.title for i in trd_p.items
    ]
    forbidden = (
        "ref-open",
        "ref-close",
        "evt:safe:",
        "dedup_key",
        "tg-7",
        U1,
        U2,
        "client_order_id",
        "nonce",
    )
    for it in all_p.items:
        assert it.status.value == "completed" and it.remediation is None
        assert all(tok not in (it.title or "") for tok in forbidden)


async def test_activity_pagination_boundary(environment) -> None:
    db, _, _, clk, svc = environment
    events, base_ms = EventRepository(db), clk.ms() - 3_600_000
    for i in range(25):
        await _rec(
            events,
            "POSITION_OPENED",
            base_ms + i,
            {"symbol": "BTCUSDT", "side": "LONG", "entry_qty": "0.1"},
            f"evt:pg:{i:02d}",
        )
    pages = [await svc.activity(7, page=p) for p in range(4)]
    assert [(p.has_next, p.has_previous, len(p.items)) for p in pages] == [
        (True, False, 10),
        (True, True, 10),
        (False, True, 5),
        (False, True, 0),
    ]
    seen = [
        it.symbol
        for p in pages[:3]
        for it in p.items
        if it.category is m.ActivityCategory.TRADE
        and it.status.value == "completed"
        and it.title.splitlines()[0] == "Открыта BTCUSDT · LONG"
    ]
    assert seen == ["BTCUSDT"] * 25


async def test_activity_category_filter_paginates_the_filtered_set(environment) -> None:
    db, _, _, clk, svc = environment
    events, base_ms = EventRepository(db), clk.ms() - 7_200_000
    specs = [(f"sys-{i:02d}", "ENTRY_SKIPPED") for i in range(14)] + [
        (f"trd-{i:02d}", "POSITION_OPENED") for i in range(14)
    ]
    for pos, (name, kind) in enumerate(specs):
        is_sys = kind == "ENTRY_SKIPPED"
        extra = (
            {"reason": f"ENTRY_DEVIATION_{pos:02d}"}
            if is_sys
            else {"side": "LONG", "entry_qty": "0.1"}
        )
        await _rec(
            events,
            kind,
            base_ms + pos * 60_000,
            {"symbol": "BTCUSDT", **extra},
            f"evt:cat:{name}",
            None if is_sys else "ref-1",
        )

    async def collect(flt: str) -> list[Any]:
        out: list[Any] = []
        for page in range(20):
            res = await svc.activity(7, page=page, filter=flt)
            if flt != "all":
                exp = m.ActivityCategory.TRADE if flt == "trade" else m.ActivityCategory.SYSTEM
                assert {i.category for i in res.items} <= {exp}
            out.extend(res.items)
            if not res.has_next:
                return out
        raise AssertionError("pagination did not terminate")

    all_it, trd_it, sys_it = await collect("all"), await collect("trade"), await collect("system")
    s0, s1 = (
        await svc.activity(7, page=0, filter="system"),
        await svc.activity(7, page=1, filter="system"),
    )
    t0, t1 = (
        await svc.activity(7, page=0, filter="trade"),
        await svc.activity(7, page=1, filter="trade"),
    )
    assert (
        len(s0.items) == 10
        and s0.has_next
        and len(s1.items) == 4
        and not s1.has_next
        and s1.has_previous
    )
    assert len(t0.items) == 10 and t0.has_next and len(t1.items) == 4 and not t1.has_next

    all_k = [(i.title, i.occurred_at) for i in all_it]
    trd_k, sys_k = (
        {(i.title, i.occurred_at) for i in trd_it},
        {(i.title, i.occurred_at) for i in sys_it},
    )
    assert (
        len(all_it) == len(set(all_k)) == 28
        and len(trd_it) == len(trd_k) == 14
        and len(sys_it) == len(sys_k) == 14
    )
    assert trd_k | sys_k == set(all_k) and not (trd_k & sys_k)
    assert {i.category for i in trd_it} == {m.ActivityCategory.TRADE} and {
        i.category for i in sys_it
    } == {m.ActivityCategory.SYSTEM}
    assert all(i.title.splitlines()[0] == "Открыта BTCUSDT · LONG" for i in trd_it)
    assert all(i.title.startswith("Вход BTCUSDT пропущен") for i in sys_it)
    for items in (all_it, trd_it, sys_it):
        stamps = [i.occurred_at for i in items]
        assert stamps == sorted(stamps, reverse=True)


async def test_permission_refresh_failures_and_expiry_fail_closed(environment) -> None:
    db, rt, _, _, svc = environment
    await svc.pause(7)
    conf = await svc.begin_confirmation(7, A.RESUME)
    rt.refresh_agent_permission = lambda _aid: _val(signer="")
    await AgentValidationRepo(db).upsert(
        "tg-7", validation=_val(checked_at="2026-08-23T11:00:00+00:00")
    )
    with pytest.raises(m.StaleOperationError):
        await svc.confirm_action(7, conf)

    await AgentValidationRepo(db).upsert("tg-7", validation=_val(expired_ms=1))

    def fail_perm(_aid: str) -> None:
        raise m.ServiceUnavailableError("signed read unavailable")

    rt.refresh_agent_permission = fail_perm
    with pytest.raises(m.ServiceUnavailableError):
        await _do_confirm(svc, 7, A.RESUME)


async def test_resume_runtime_failure_rolls_policy_back(environment) -> None:
    db, rt, _, _, svc = environment
    await svc.pause(7)
    rt.fail_resume = True
    with pytest.raises(m.ServiceUnavailableError):
        await _do_confirm(svc, 7, A.RESUME)
    await _assert_paused_pol(db)


async def test_resume_rejects_account_disabled_or_runtime_removed_during_checks(
    environment,
) -> None:
    db, rt, _, _, svc = environment
    await svc.pause(7)

    async def disable(aid: str, _snap: Any) -> None:
        await db.execute_write("UPDATE accounts SET enabled=0 WHERE id=?", (aid,))

    rt.validate_resume_safety = disable
    with pytest.raises(m.AuthorizationError, match="disconnected"):
        await _do_confirm(svc, 7, A.RESUME)

    await db.execute_write("UPDATE accounts SET enabled=1 WHERE id='tg-7'")
    rt.follower_registry.account_ids.add("tg-7")

    async def remove_rt(_aid: str, _snap: Any) -> None:
        rt.follower_registry.account_ids.clear()

    rt.validate_resume_safety = remove_rt
    with pytest.raises(m.StaleOperationError, match="runtime changed"):
        await _do_confirm(svc, 7, A.RESUME)


async def test_confirmation_shape_owner_action_and_token_errors(environment) -> None:
    _, _, _, _, svc = environment
    conf = await svc.begin_confirmation(7, A.RESUME)
    bad_svc: Any = svc
    for bad in (
        object(),
        m.Confirmation("", conf.action, conf.account_id),
        m.Confirmation("x" * 17, conf.action, conf.account_id),
    ):
        with pytest.raises(m.ConfirmationExpiredError):
            await bad_svc.confirm_action(7, bad)
    own = await svc.begin_confirmation(7, A.DISCONNECT)
    with pytest.raises(m.AuthorizationError):
        await svc.confirm_action(8, own)
    with pytest.raises(m.AuthorizationError):
        await svc.confirm_action(
            7, m.Confirmation(own.token, own.action, "tg-other", own.expires_at)
        )


async def test_admin_reconcile_and_confirmation_required_paths(environment) -> None:
    db, rt, _, _, svc = environment
    assert (await svc.admin_dashboard(100)).accounts_count == 1
    await svc.admin_reconcile(100, "tg-7")
    await svc.admin_reconcile(100)
    assert ("reconcile_account", "tg-7") in rt.actions and ("reconcile_all",) in rt.actions
    with pytest.raises(m.ValidationError):
        await svc.admin_reconcile(100, "not-follower")
    for call in (svc.admin_pause, svc.admin_resume, svc.admin_emergency):
        with pytest.raises(m.ConfirmationExpiredError):
            await call(100)
    rt.emergency_controller.success = False
    with pytest.raises(m.ServiceUnavailableError):
        await svc.admin_emergency(100, await svc.begin_confirmation(100, A.GLOBAL_EMERGENCY))
    assert await SettingsRepo(db).get_flag("allow_new_entries") == "false"


async def test_admin_user_and_follower_pages_are_bounded_and_idempotent(environment) -> None:
    db, rt, _, _, svc = environment
    users = TelegramUserRepo(db)
    for target in range(200, 212):
        await users.upsert(target, target)
    p0, p1 = await svc.admin_users(100), await svc.admin_users(100, page=1)
    assert len(p0.items) == 10 and p0.has_next and p1.has_previous

    await svc.admin_allow_user(100, 999)
    await svc.admin_allow_user(100, 999)
    assert (await users.get(999))["role"] == "USER"
    await svc.admin_set_user_access(100, 999, False)
    assert (
        not (await svc.authorize(999, 999, "private")).allowed
        and (await users.get(999))["notifications_enabled"] == 1
    )
    await svc.admin_set_user_access(100, 999, True)
    assert (await svc.authorize(999, 999, "private")).allowed
    with pytest.raises(m.ValidationError):
        await svc.admin_set_user_access(100, 100, False)
    with pytest.raises(m.AuthorizationError):
        await svc.admin_allow_user(7, 998)
    bad: Any = svc
    with pytest.raises(m.ValidationError):
        await bad.admin_allow_user(100, True)

    fol = (await svc.admin_followers(100)).items
    assert (
        len(fol) == 1
        and fol[0].account_id == "tg-7"
        and fol[0].owner_user_id == 7
        and fol[0].copy_state is C.PAUSED
    )
    assert fol[0].account_masked != (await AccountRepo(db).get("tg-7"))["user_address"]
    rt.follower_registry.account_ids.clear()
    assert (await svc.admin_followers(100)).items[0].copy_state is C.DEGRADED


async def test_dashboard_read_rejects_broken_reverse_ownership(environment) -> None:
    _, _, _, _, svc = environment

    class _BrokenUsers:
        async def get(self, uid: int) -> dict[str, Any]:
            return {
                "telegram_user_id": uid,
                "chat_id": 700,
                "account_id": "tg-7",
                "role": "USER",
                "notifications_enabled": 1,
            }

        async def by_account(self, aid: str) -> dict[str, Any]:
            return {"telegram_user_id": 99, "account_id": aid, "role": "USER"}

    svc._users = _BrokenUsers()
    with pytest.raises(m.AuthorizationError):
        await svc.dashboard(7)


async def test_admin_follower_list_paginates_thirty_accounts(environment) -> None:
    db, rt, _, _, svc = environment
    accs, users, settings = AccountRepo(db), TelegramUserRepo(db), SettingsRepo(db)
    for i in range(29):
        uid, aid = 2000 + i, f"tg-{2000 + i}"
        await accs.upsert(aid, "follower", aid, f"0x{uid:040x}")
        await users.upsert(uid, uid, account_id=aid)
        await settings.upsert_policy(RiskPolicy(D("0.01"), 3, D("0.02")), aid)
        rt.follower_registry.account_ids.add(aid)
    pages = [await svc.admin_followers(100, page=p) for p in range(3)]
    assert [(len(p.items), p.has_previous, p.has_next) for p in pages] == [
        (10, False, True),
        (10, True, True),
        (10, True, False),
    ]


async def test_service_constructor_admin_parser_and_testnet_guards(environment) -> None:
    _, rt, _, _, _ = environment
    bad_none: Any = None
    bad_admins: Any = [True]
    for args, kw in (
        ((bad_none,), {}),
        ((rt,), {"confirmation_ttl_seconds": 0}),
        ((rt,), {"permission_ttl_seconds": 0}),
        ((rt,), {"activity_page_size": 101}),
        ((rt,), {"admin_ids": bad_admins}),
        ((rt,), {"admin_ids": "[100, nope]"}),
    ):
        with pytest.raises(ValueError):
            UserApplicationService(*args, **kw)
    assert UserApplicationService._parse_admin_ids("[100, 100, 101]", rt) == [100, 101]
    with pytest.raises(m.ServiceUnavailableError):
        await UserApplicationService(rt, testnet_check=False).connect_direct(
            7, _creds("u", "s", "k")
        )
    rt.cfg = SimpleNamespace(
        rest_base_url="https://not-testnet.example", ws_user_base="wss://not-testnet.example/ws"
    )
    with pytest.raises(m.ServiceUnavailableError):
        await UserApplicationService(rt).pause(7)
    del rt.cfg
    rt.testnet = False
    with pytest.raises(m.ServiceUnavailableError):
        await UserApplicationService(rt).pause(7)


async def test_authorize_database_error_and_context_ownership_fail_closed(
    environment, monkeypatch
) -> None:
    db, _, _, _, svc = environment

    async def broken_get(_uid: int) -> None:
        raise RuntimeError("database down")

    with monkeypatch.context() as mp:
        mp.setattr(svc._users, "get", broken_get)
        with pytest.raises(
            m.ServiceUnavailableError, match="authorization backend unavailable"
        ) as exc:
            await svc.authorize(7, 700, "private")
        assert "database down" not in str(exc.value)
    bad: Any = svc
    with pytest.raises(m.AuthorizationError):
        await bad.dashboard(True)
    with pytest.raises(m.AuthorizationError):
        await svc.admin_dashboard(7)
    await db.execute_write("UPDATE accounts SET execution_mode='SHADOW' WHERE id='tg-7'")
    with pytest.raises(m.ServiceUnavailableError, match="REAL"):
        await svc.risk(7)
    await db.execute_write("UPDATE accounts SET execution_mode='REAL' WHERE id='tg-7'")


async def test_system_ready_paths_and_normalized_datetime_shapes(environment) -> None:
    db, rt, _, _, svc = environment
    await db.execute_write("DELETE FROM app_state WHERE key IN ('ready', 'heartbeat_at')")
    assert (await svc.dashboard(7)).system_state.value == "ready"
    await SettingsRepo(db).set_flags(
        {"ready": "true", "heartbeat_at": str(int(datetime.now(UTC).timestamp() * 1000))}
    )
    assert (await svc.dashboard(7)).system_state.value == "ready"

    class _BrokenSettings:
        async def get_flag(self, _k: str) -> None:
            raise RuntimeError("flag store down")

    assert (
        await UserApplicationService(rt, settings=_BrokenSettings())._system_state()
    ).value == "unknown"
    snap = {"positions": [{"qty": "1"}, {"qty": "bad"}, {"position_amt": "0"}]}
    rt.snapshot_follower = rt.refresh_snapshot = lambda _aid: snap
    assert (await svc.status(7, refresh=True)).positions_count == 2


async def test_dashboard_policy_emergency_and_unconnected_admin_views(environment) -> None:
    db, _, _, _, svc = environment
    assert (await svc.dashboard(100)).message == "account is not connected"
    await SettingsRepo(db).patch_policy("tg-7", enabled=False, allow_new_entries=True)
    assert (await svc.dashboard(7)).copy_state is C.BLOCKED
    await SettingsRepo(db).patch_policy("tg-7", enabled=True, allow_new_entries=True)
    await SettingsRepo(db).set_flag("emergency_active", "true")
    em = await svc.dashboard(7)
    assert em.copy_state is C.PAUSED and em.message == "global emergency is active"


async def test_permission_summary_missing_pending_and_refresh_validation(environment) -> None:
    db, rt, _, _, svc = environment
    await db.execute_write("DELETE FROM agent_validations WHERE account_id='tg-7'")
    assert (await svc.dashboard(7)).permission.warning == "permission_check_unavailable"
    await AgentValidationRepo(db).upsert(
        "tg-7",
        validation=_val(can_read=False, ip_whitelist="", status="PENDING", checked_at="not-a-date"),
    )
    pend = await svc.dashboard(7)
    assert (
        pend.permission.warning == "permission_check_pending"
        and pend.permission.whitelist_ok is None
    )
    rt.refresh_agent_permission = lambda _aid: _val(can_read=False)
    blk = await svc.status(7, refresh=True)
    assert blk.state is S.BLOCKED and blk.permissions_state is P.BLOCKED
    assert blk.reason is R.PERMISSION_INVALID and blk.remediation is M.OPEN_BOT


async def test_risk_success_updates_each_field_and_invalid_storage_is_typed(environment) -> None:
    _, _, _, _, svc = environment
    with pytest.raises(m.ValidationError):
        await svc.update_risk(
            7,
            m.RiskUpdateInput(
                risk_percent=D("0.02"), max_leverage=5, max_entry_deviation_pct=D("0.03")
            ),
        )
    _chk_risk(await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("0.02"))), D("0.02"))
    assert (await svc.risk(7)).risk_percent == D("0.02")

    class _InvalidSettings:
        async def get_policy(self, _aid: str) -> SimpleNamespace:
            return SimpleNamespace(
                risk_percent="not-decimal", max_entry_deviation_pct="0.1", max_leverage=3
            )

    with pytest.raises(m.ValidationError):
        await UserApplicationService(svc._runtime, settings=_InvalidSettings()).risk(7)


async def test_onboarding_result_validation_and_notification_failures(environment) -> None:
    db, _, onb, _, svc = environment
    await TelegramUserRepo(db).upsert(8, 800, role="USER")
    orig_onboard = onb.onboard

    async def return_unpaused(req: Any) -> Any:
        r = await orig_onboard(req)
        return type(r)(
            r.account_id,
            r.masked_user_address,
            r.masked_signer_address,
            r.position_mode,
            r.balance_assets,
            r.position_count,
            r.available_usdt,
            paused=False,
        )

    onb.onboard = return_unpaused
    with pytest.raises(m.ValidationError):
        await svc.connect_direct(8, _creds(U3, "s", "k"))
    onb.onboard = orig_onboard

    class _BrokenOutbox:
        async def counts_for_user(self, _uid: int) -> None:
            raise RuntimeError("outbox down")

    with pytest.raises(m.ServiceUnavailableError):
        await UserApplicationService(svc._runtime, outbox=_BrokenOutbox()).notification_settings(7)
    await db.execute_write(
        "UPDATE telegram_users SET notifications_enabled=1 WHERE telegram_user_id=7"
    )


async def test_confirm_account_version_unavailable_disconnect_and_emergency_failures(
    environment,
) -> None:
    db, rt, _, _, svc = environment
    conf = await svc.begin_confirmation(7, A.DISCONNECT)
    rt.account_version = lambda _aid: None
    with pytest.raises(m.ConfirmationExpiredError, match="version"):
        await svc.confirm_action(7, conf)
    rt.account_version, rt.commit_disconnect = lambda _aid: "credentials-v1", lambda _aid: False
    with pytest.raises(m.ServiceUnavailableError):
        await _do_confirm(svc, 7, A.DISCONNECT)
    acc = await AccountRepo(db).get("tg-7")
    assert acc is not None and int(acc["enabled"]) == 1


async def test_global_resume_rolls_back_flag_and_confirmation_unknown_action(environment) -> None:
    db, rt, _, _, svc = environment
    orig_resume = rt.resume_entries

    async def broken_resume() -> None:
        raise RuntimeError("admission unavailable")

    rt.resume_entries = broken_resume
    await svc.admin_pause(100, await svc.begin_confirmation(100, A.GLOBAL_PAUSE))
    with pytest.raises(m.ServiceUnavailableError):
        await svc.admin_resume(100, await svc.begin_confirmation(100, A.GLOBAL_RESUME))
    assert await SettingsRepo(db).get_flag("allow_new_entries") == "false"
    rt.resume_entries = orig_resume

    conf = await svc.begin_confirmation(100, A.GLOBAL_PAUSE)
    bad_act: Any = "not-action"
    with pytest.raises(m.ConfirmationExpiredError):
        await svc.confirm_action(100, m.Confirmation(conf.token, bad_act, None, conf.expires_at))


async def test_miniapp_session_unexpected_log_omits_exception_payload(
    environment, caplog, monkeypatch
) -> None:
    _, _, _, _, svc = environment
    secret = "remote-response-secret-must-not-be-logged"

    async def broken_row(_aid: str) -> None:
        raise RuntimeError(secret)

    monkeypatch.setattr(svc, "_account_row", broken_row)
    with caplog.at_level("ERROR"), pytest.raises(m.ServiceUnavailableError):
        await svc.miniapp_session(7)
    joined = "\n".join(_msgs(caplog))
    assert "miniapp_session failed class=RuntimeError" in joined and secret not in joined


def test_service_public_surface_matches_application_protocol() -> None:
    proto = {
        n
        for n, _ in inspect.getmembers(m.ApplicationProtocol, inspect.isfunction)
        if not n.startswith("_")
    }
    impl = {
        n
        for n, _ in inspect.getmembers(UserApplicationService, inspect.iscoroutinefunction)
        if not n.startswith("_")
    }
    assert impl == proto
    assert all(
        not hasattr(UserApplicationService, name)
        for name in ("emergency", "start_emergency", "disconnect")
    )


@pytest.mark.parametrize(
    "raw",
    [
        D("0.004"),
        D("0.055"),
        D("0.06"),
        D("0.012"),
        D("0.007"),
        D("0.011"),
        D("NaN"),
        D("Infinity"),
        D("-Infinity"),
    ],
)
async def test_risk_p24_rejects_out_of_policy_values(environment, raw: D) -> None:
    _, _, _, _, svc = environment
    with pytest.raises(m.ValidationError):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=raw))


@pytest.mark.parametrize("raw", [0.02, True, False, None, [0.02], {"v": 1}])
async def test_risk_p24_rejects_non_decimal_inputs(environment, raw: Any) -> None:
    _, _, _, _, svc = environment
    with pytest.raises((m.ValidationError, m.ServiceUnavailableError)):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=raw))


async def test_risk_p24_policy_round_trip_and_audit(environment, caplog) -> None:
    db, _, _, _, svc = environment
    _chk_risk(await svc.risk(7), D("0.01"))
    for bad in (
        m.RiskUpdateInput(risk_percent=D("0.02"), max_leverage=10),
        m.RiskUpdateInput(risk_percent=D("0.02"), max_entry_deviation_pct=D("0.01")),
    ):
        with pytest.raises(m.ValidationError):
            await svc.update_risk(7, bad)
    for raw in ("0.005", "0.05", "0.015", "0.03"):
        assert (await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D(raw)))).risk_percent == D(
            raw
        )
        assert (await svc.risk(7)).risk_percent == D(raw)
    row = await db.fetchone("SELECT * FROM copy_settings WHERE account_id='tg-7'")
    assert row is not None and D(row["risk_percent"]) == D("0.03") and int(row["max_leverage"]) == 3
    assert D(row["max_entry_deviation_pct"]) == D("0.02")

    caplog.clear()
    with caplog.at_level("INFO"):
        await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("0.02")))
    msgs = _msgs(caplog)
    assert _has(msgs, "control_audit action=update_risk result=attempt")
    ok = [msg for msg in msgs if "control_audit action=update_risk result=success" in msg]
    assert len(ok) == 1 and "changed_fields=risk_percent" in ok[0]


async def test_pause_records_system_event_in_feed(environment) -> None:
    _, _, _, _, svc = environment
    await svc.pause(7)
    assert "COPY_PAUSED" in [i.kind for i in (await svc.activity_feed(7)).items]


async def test_resume_records_system_event_in_feed(environment) -> None:
    _, _, _, _, svc = environment
    await svc.pause(7)
    await svc.resume(7, confirmation=await svc.begin_confirmation(7, A.RESUME))
    kinds = [i.kind for i in (await svc.activity_feed(7)).items]
    assert "COPY_PAUSED" in kinds and "COPY_RESUMED" in kinds


async def test_update_risk_records_percent_change_in_feed(environment) -> None:
    _, _, _, _, svc = environment
    await svc.update_risk(7, m.RiskUpdateInput(risk_percent=D("0.02")))
    (it,) = [i for i in (await svc.activity_feed(7)).items if i.kind == "RISK_CHANGED"]
    assert it.facts["risk_percent"] == "0.02" and it.facts["previous_percent"] == "0.01"
