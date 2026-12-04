"""Unit tests for Phase 3 testnet provisioning, cloning, and soak observer helpers."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AccountRepo, AgentValidationRepo, SettingsRepo
from copytradeaster.trading.builder_attribution import AttributionKind, BuilderAttributionProvider
from tests.conftest import make_settings
from tests.support.factories import (
    make_agent_dto,
    make_agent_validation,
    make_balance_dto,
    make_builder_dto,
)

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
BUILDER_ADDR = "0x" + "bb" * 20


def _load(name: str):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


async def _ret(val=None):
    return val


async def _seed_builder(
    db: Database,
    creds: SqliteCredentials,
    aid: str,
    user: str,
    skey: str,
    *,
    main_key=None,
    fee_pol=False,
) -> None:
    await creds.import_identity(aid, user, skey, "follower", aid, main_private_key_hex=main_key)
    exp = int(time.time() * 1000) + 86_400_000
    extra = ", builder_fee_policy='included_in_commission'" if fee_pol else ""
    await db.execute_write(
        "UPDATE accounts SET identity_source='builder', builder_address=?, "
        "builder_name='copytradeaster', builder_max_fee_rate='0.0001', "
        "builder_agent_expires_at_ms=?, builder_verified_at='2026-09-01T00:00:00+00:00'"
        f"{extra} WHERE id=?",
        (BUILDER_ADDR, exp, aid),
    )
    val = make_agent_validation(
        signer=creds.identity(aid).signer,
        expired_ms=exp,
        ip_whitelist="",
        checked_at="2026-09-01T00:00:00+00:00",
    )
    await AgentValidationRepo(db).upsert(aid, val)


async def _assert_builder_valid(db: Database, creds: SqliteCredentials, aid: str) -> None:
    prov = BuilderAttributionProvider(
        accounts=AccountRepo(db),
        validations=AgentValidationRepo(db),
        credentials=creds,
        builder_address=BUILDER_ADDR,
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
    )
    assert (await prov.resolve(aid)).kind == AttributionKind.BUILDER_VALID


async def test_clone_account_into_target_preserves_policy_risk_base_and_agent_validation(
    tmp_path: Path,
):
    prov, key = _load("provision_scale_testnet"), bytes.fromhex("22" * 32)
    src_p, dst_p = tmp_path / "src.sqlite3", tmp_path / "dst.sqlite3"
    async with Database(src_p) as src:
        await src.migrate()
        creds = SqliteCredentials(src, key)
        await creds.load()
        await _seed_builder(
            src,
            creds,
            "copyc2",
            "0x" + "11" * 20,
            "0x" + "33" * 32,
            main_key="0x" + "44" * 32,
            fee_pol=True,
        )
        await SettingsRepo(src).upsert_policy(
            RiskPolicy(Decimal("0.02"), 15, Decimal("0.05"), enabled=True, allow_new_entries=True),
            "copyc2",
            risk_base="wallet_balance",
        )
    async with Database(dst_p) as dst:
        await dst.migrate()
        assert (await prov._clone_account_into_target(dst, src_p, "copyc2")).status == "cloned"
        pol = await SettingsRepo(dst).get_policy("copyc2")
        assert pol is not None and (
            pol.risk_percent,
            pol.max_leverage,
            pol.max_entry_deviation_pct,
        ) == (
            Decimal("0.02"),
            15,
            Decimal("0.05"),
        )
        raw = await dst.fetchone("SELECT risk_base FROM copy_settings WHERE account_id='copyc2'")
        assert raw is not None and raw["risk_base"] == "wallet_balance"
        val = await AgentValidationRepo(dst).get("copyc2")
        assert val is not None and val["status"] == "VALID" and bool(val["can_perp_trade"])
        dst_creds = SqliteCredentials(dst, key)
        await dst_creds.load()
        await _assert_builder_valid(dst, dst_creds, "copyc2")


async def test_provision_one_follower_persists_agent_validation_and_deviation(
    db: Database, monkeypatch: pytest.MonkeyPatch
):
    prov, key_hex = _load("provision_scale_testnet"), "ab" * 32
    cfg = make_settings(
        encryption_key=key_hex,
        builder_address=BUILDER_ADDR,
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
    )
    creds = SqliteCredentials(db, bytes.fromhex(key_hex))
    await creds.load()
    exp = int(time.time() * 1000) + 180 * 86_400_000
    monkeypatch.setattr(prov, "_approve_agent_with_retry", lambda *_a, **_kw: _ret())
    monkeypatch.setattr(
        prov, "_claim_faucet_with_retry", lambda *_a, **_kw: _ret({"claimed": True})
    )
    client = SimpleNamespace(
        balance=lambda _a: _ret([make_balance_dto()]),
        agent=lambda a: _ret(
            make_agent_dto(
                agentAddress=creds.identity(a).signer,
                agentName=f"ct-{a}",
                expired=exp,
                ipWhitelist="",
            )
        ),
        builder=lambda a: _ret(
            [make_builder_dto(userAddress=creds.identity(a).user, builderAddress=BUILDER_ADDR)]
        ),
        get_position_mode=lambda _a: _ret(True),
        set_position_mode=lambda _a, _d: _ret(),
        get_multi_assets_mode=lambda _a: _ret(False),
    )
    out = await prov._provision_one_follower(
        account_id="scale-001",
        cfg=cfg,
        db=db,
        creds=creds,
        client=client,
        http=SimpleNamespace(),
        limiter=SimpleNamespace(),
        want_dual=True,
        start_paused=False,
        semaphore=asyncio.Semaphore(1),
        max_entry_deviation_pct=Decimal("0.05"),
    )
    assert out.status == "provisioned" and out.builder_verified
    val = await AgentValidationRepo(db).get("scale-001")
    assert val is not None and val["status"] == "VALID"
    assert (bool(val["can_read"]), bool(val["can_perp_trade"]), bool(val["can_withdraw"])) == (
        True,
        True,
        False,
    )
    pol = await SettingsRepo(db).get_policy("scale-001")
    assert pol is not None and pol.max_entry_deviation_pct == Decimal("0.05")
    await _assert_builder_valid(db, creds, "scale-001")


def test_provisioner_cli_defaults_and_hybrid_observer_poll_scaling():
    prov, hybrid = _load("provision_scale_testnet"), _load("hybrid_load_test")
    assert prov._parser().parse_args([]).max_entry_deviation_pct == Decimal("0.05")
    assert prov._parser().parse_args(
        ["--max-entry-deviation-pct", "0.03"]
    ).max_entry_deviation_pct == Decimal("0.03")
    assert [hybrid._observer_poll_interval(n) for n in (1, 5, 10, 30)] == [0.5, 0.5, 2.5, 7.5]


async def test_hybrid_clone_real_accounts_preserves_builder_and_validations(tmp_path: Path):
    hybrid, key_hex = _load("hybrid_load_test"), "cd" * 32
    cfg = make_settings(encryption_key=key_hex, builder_address=BUILDER_ADDR)
    src_p, run_p = tmp_path / "source.sqlite3", tmp_path / "run.sqlite3"
    async with Database(src_p) as src:
        await src.migrate()
        creds = SqliteCredentials(src, bytes.fromhex(key_hex))
        await creds.load()
        await creds.import_identity("main", "0x" + "aa" * 20, "0x" + "11" * 32, "master", "main")
        await _seed_builder(src, creds, "scale-001", "0x" + "22" * 20, "0x" + "33" * 32)
    await hybrid._clone_real_accounts(cfg, src_p, run_p)
    async with Database(run_p) as run_db:
        run_creds = SqliteCredentials(run_db, bytes.fromhex(key_hex))
        await run_creds.load()
        await _assert_builder_valid(run_db, run_creds, "scale-001")


async def test_hybrid_follower_state_short_circuits_on_first_mismatch():
    hybrid, queried = _load("hybrid_load_test"), []
    client = SimpleNamespace(
        position_risk=lambda aid, _s: _ret(queried.append(aid) or []),
        open_orders=lambda _a, _s: _ret([]),
    )
    app = SimpleNamespace(
        followers=[
            SimpleNamespace(account_id=f"f{i}", lock=asyncio.Lock(), client=client)
            for i in range(1, 31)
        ],
        executor=SimpleNamespace(wait_until_idle=lambda _a: _ret()),
        _ingest_queue=asyncio.Queue(),
    )
    assert await hybrid._follower_state(app, want_open=True, want_protection=True) is False
    assert queried == ["f1"]


async def test_wait_follower_state_tracks_unmatched_and_uses_scoped_recovery(
    monkeypatch: pytest.MonkeyPatch,
):
    hybrid = _load("hybrid_load_test")
    monkeypatch.setattr(hybrid, "_observer_poll_interval", lambda _n: 0.01)
    pos_calls, scopes, f2_ready, t = [], [], False, [0.0]

    async def pos_risk(aid: str, _s: str):
        pos_calls.append(aid)
        return [SimpleNamespace(position_amt=Decimal("1"))] if (aid == "f1" or f2_ready) else []

    async def reconcile(_s, *, reason: str, snapshot_scope=None):
        nonlocal f2_ready
        scopes.append(snapshot_scope)
        f2_ready = True

    async def fast_sleep(_sec: float) -> None:
        t[0] += 9.0

    client = SimpleNamespace(
        position_risk=pos_risk,
        open_orders=lambda aid, _s: _ret(
            [SimpleNamespace(type="STOP_MARKET")] if (aid == "f1" or f2_ready) else []
        ),
    )
    app = SimpleNamespace(
        followers=[
            SimpleNamespace(account_id=a, lock=asyncio.Lock(), client=client) for a in ("f1", "f2")
        ],
        executor=SimpleNamespace(wait_until_idle=lambda _a: _ret()),
        projector=SimpleNamespace(state=SimpleNamespace(), rebuild_full=lambda _m, _a: _ret()),
        reconciler=SimpleNamespace(reconcile=reconcile),
        _ingest_queue=asyncio.Queue(),
    )
    monkeypatch.setattr(hybrid, "time", SimpleNamespace(monotonic=lambda: t[0]))
    monkeypatch.setattr(hybrid.asyncio, "sleep", fast_sleep)
    stats = {"authoritative_recoveries": 0}
    main_c = SimpleNamespace(
        position_risk=lambda _a, _s: _ret([SimpleNamespace(position_amt=Decimal("1"))])
    )
    await hybrid._wait_follower_state_with_recovery(
        app,
        main_c,
        want_open=True,
        want_protection=True,
        timeout=60.0,
        description="test-open",
        retry_stats=stats,
        symbol="SOLUSDT",
    )
    assert stats["authoritative_recoveries"] == 1 and scopes == [{"SOLUSDT"}]
    assert pos_calls == ["f1", "f2", "f2", "f2", "f1", "f2"]


async def test_flatten_account_skips_second_open_orders_when_already_flat():
    hybrid, calls = _load("hybrid_load_test"), []
    client = SimpleNamespace(
        open_orders=lambda _a: _ret(calls.append("open_orders") or []),
        position_risk=lambda _a: _ret(calls.append("position_risk") or []),
    )
    await hybrid._flatten_account(client, "f1", "clean")
    assert calls == ["open_orders", "position_risk"]
