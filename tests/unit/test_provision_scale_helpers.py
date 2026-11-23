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

from copytradeaster.aster.models import AgentDTO, BalanceDTO, BuilderDTO
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    SettingsRepo,
)
from copytradeaster.trading.builder_attribution import (
    AttributionKind,
    BuilderAttributionProvider,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _load_script(name: str):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def test_clone_account_into_target_preserves_policy_risk_base_and_agent_validation(
    tmp_path: Path,
):
    provisioner = _load_script("provision_scale_testnet")
    key = bytes.fromhex("22" * 32)
    src_path = tmp_path / "src.sqlite3"
    dst_path = tmp_path / "dst.sqlite3"

    src_db = Database(src_path)
    await src_db.connect()
    await src_db.migrate()
    try:
        creds = SqliteCredentials(src_db, key)
        await creds.load()
        await creds.import_identity(
            account_id="copyc2",
            user="0x" + "11" * 20,
            signer_private_key_hex="0x" + "33" * 32,
            role="follower",
            label="copyc2",
            main_private_key_hex="0x" + "44" * 32,
        )
        expiry_ms = int(time.time() * 1000) + 86_400_000
        await src_db.execute_write(
            "UPDATE accounts SET identity_source='builder', builder_address=?, "
            "builder_name='copytradeaster', builder_max_fee_rate='0.0001', "
            "builder_agent_expires_at_ms=?, builder_verified_at='2026-09-01T00:00:00+00:00', "
            "builder_fee_policy='included_in_commission' WHERE id='copyc2'",
            ("0x" + "bb" * 20, expiry_ms),
        )
        await SettingsRepo(src_db).upsert_policy(
            RiskPolicy(
                risk_percent=Decimal("0.02"),
                max_leverage=15,
                max_entry_deviation_pct=Decimal("0.05"),
                enabled=True,
                allow_new_entries=True,
            ),
            "copyc2",
            risk_base="wallet_balance",
        )
        signer_addr = creds.identity("copyc2").signer
        await AgentValidationRepo(src_db).upsert(
            "copyc2",
            AgentValidation(
                signer_address=signer_addr,
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                expired_ms=expiry_ms,
                ip_whitelist="",
                status="VALID",
                checked_at="2026-09-01T00:00:00+00:00",
                last_error_code=None,
            ),
        )
    finally:
        await src_db.close()

    dst_db = Database(dst_path)
    await dst_db.connect()
    await dst_db.migrate()
    try:
        outcome = await provisioner._clone_account_into_target(dst_db, src_path, "copyc2")
        assert outcome.status == "cloned"

        policy = await SettingsRepo(dst_db).get_policy("copyc2")
        assert policy is not None
        assert policy.risk_percent == Decimal("0.02")
        assert policy.max_leverage == 15
        assert policy.max_entry_deviation_pct == Decimal("0.05")
        raw_settings = await dst_db.fetchone(
            "SELECT risk_base FROM copy_settings WHERE account_id='copyc2'"
        )
        assert raw_settings is not None and raw_settings["risk_base"] == "wallet_balance"

        validation = await AgentValidationRepo(dst_db).get("copyc2")
        assert validation is not None
        assert validation["status"] == "VALID"
        assert bool(validation["can_perp_trade"]) is True

        dst_creds = SqliteCredentials(dst_db, key)
        await dst_creds.load()
        provider = BuilderAttributionProvider(
            accounts=AccountRepo(dst_db),
            validations=AgentValidationRepo(dst_db),
            credentials=dst_creds,
            builder_address="0x" + "bb" * 20,
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
        )
        decision = await provider.resolve("copyc2")
        assert decision.kind == AttributionKind.BUILDER_VALID
    finally:
        await dst_db.close()


async def test_provision_one_follower_persists_agent_validation_and_deviation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    provisioner = _load_script("provision_scale_testnet")
    key_hex = "ab" * 32
    builder_addr = "0x" + "bb" * 20
    cfg = Settings(
        _env_file=None,
        encryption_key=key_hex,
        builder_address=builder_addr,
        builder_name="copytradeaster",
        max_fee_rate="0.0001",
        rest_base_url="https://fapi.asterdex-testnet.com",
    )
    db = Database(tmp_path / "prov.sqlite3")
    await db.connect()
    await db.migrate()
    try:
        creds = SqliteCredentials(db, bytes.fromhex(key_hex))
        await creds.load()
        expiry_ms = int(time.time() * 1000) + 180 * 86_400_000

        async def _fake_approve(*_args, **_kwargs):
            return None

        async def _fake_faucet(*_args, **_kwargs):
            return {"claimed": True}

        monkeypatch.setattr(provisioner, "_approve_agent_with_retry", _fake_approve)
        monkeypatch.setattr(provisioner, "_claim_faucet_with_retry", _fake_faucet)

        class _FakeClient:
            async def balance(self, _aid: str):
                return [
                    BalanceDTO(
                        asset="USDT",
                        balance=Decimal("1000"),
                        crossWalletBalance=Decimal("1000"),
                        crossUnPnl=Decimal("0"),
                        availableBalance=Decimal("1000"),
                        maxWithdrawAmount=Decimal("1000"),
                    )
                ]

            async def agent(self, aid: str) -> AgentDTO:
                return AgentDTO(
                    agentAddress=creds.identity(aid).signer,
                    agentName=f"ct-{aid}",
                    expired=expiry_ms,
                    ipWhitelist="",
                    canRead=True,
                    canSpotTrade=False,
                    canPerpTrade=True,
                    canWithdraw=False,
                )

            async def builder(self, aid: str) -> list[BuilderDTO]:
                return [
                    BuilderDTO(
                        userAddress=creds.identity(aid).user,
                        builderAddress=builder_addr,
                        builderName="copytradeaster",
                        maxFeeRate="0.0001",
                    )
                ]

            async def get_position_mode(self, _aid: str) -> bool:
                return True

            async def set_position_mode(self, _aid: str, _dual: bool) -> None:
                return None

            async def get_multi_assets_mode(self, _aid: str) -> bool:
                return False

        outcome = await provisioner._provision_one_follower(
            account_id="scale-001",
            cfg=cfg,
            db=db,
            creds=creds,
            client=_FakeClient(),
            http=None,  # type: ignore[arg-type]
            limiter=None,  # type: ignore[arg-type]
            want_dual=True,
            start_paused=False,
            semaphore=asyncio.Semaphore(1),
            max_entry_deviation_pct=Decimal("0.05"),
        )
        assert outcome.status == "provisioned"
        assert outcome.builder_verified is True

        validation = await AgentValidationRepo(db).get("scale-001")
        assert validation is not None
        assert validation["status"] == "VALID"
        assert bool(validation["can_read"]) is True
        assert bool(validation["can_perp_trade"]) is True
        assert bool(validation["can_withdraw"]) is False

        policy = await SettingsRepo(db).get_policy("scale-001")
        assert policy is not None
        assert policy.max_entry_deviation_pct == Decimal("0.05")

        # Boot-time BuilderAttributionProvider resolves BUILDER_VALID directly from the DB.
        provider = BuilderAttributionProvider(
            accounts=AccountRepo(db),
            validations=AgentValidationRepo(db),
            credentials=creds,
            builder_address=builder_addr,
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
        )
        decision = await provider.resolve("scale-001")
        assert decision.kind == AttributionKind.BUILDER_VALID
    finally:
        await db.close()


def test_provisioner_cli_defaults_and_hybrid_observer_poll_scaling():
    provisioner = _load_script("provision_scale_testnet")
    hybrid = _load_script("hybrid_load_test")

    args = provisioner._parser().parse_args([])
    assert args.max_entry_deviation_pct == Decimal("0.05")
    custom = provisioner._parser().parse_args(["--max-entry-deviation-pct", "0.03"])
    assert custom.max_entry_deviation_pct == Decimal("0.03")

    assert hybrid._observer_poll_interval(1) == 0.5
    assert hybrid._observer_poll_interval(5) == 0.5
    assert hybrid._observer_poll_interval(10) == 2.5
    assert hybrid._observer_poll_interval(30) == 7.5


async def test_hybrid_clone_real_accounts_preserves_builder_and_validations(tmp_path: Path):
    hybrid = _load_script("hybrid_load_test")
    key_hex = "cd" * 32
    cfg = Settings(
        _env_file=None,
        encryption_key=key_hex,
        builder_address="0x" + "bb" * 20,
        rest_base_url="https://fapi.asterdex-testnet.com",
    )
    src_path = tmp_path / "source.sqlite3"
    run_path = tmp_path / "run.sqlite3"

    src_db = Database(src_path)
    await src_db.connect()
    await src_db.migrate()
    try:
        creds = SqliteCredentials(src_db, bytes.fromhex(key_hex))
        await creds.load()
        await creds.import_identity(
            account_id="main",
            user="0x" + "aa" * 20,
            signer_private_key_hex="0x" + "11" * 32,
            role="master",
            label="main",
        )
        await creds.import_identity(
            account_id="scale-001",
            user="0x" + "22" * 20,
            signer_private_key_hex="0x" + "33" * 32,
            role="follower",
            label="scale-001",
        )
        expiry_ms = int(time.time() * 1000) + 86_400_000
        await src_db.execute_write(
            "UPDATE accounts SET identity_source='builder', builder_address=?, "
            "builder_name='copytradeaster', builder_max_fee_rate='0.0001', "
            "builder_agent_expires_at_ms=?, builder_verified_at='2026-09-01T00:00:00+00:00' "
            "WHERE id='scale-001'",
            ("0x" + "bb" * 20, expiry_ms),
        )
        await AgentValidationRepo(src_db).upsert(
            "scale-001",
            AgentValidation(
                signer_address=creds.identity("scale-001").signer,
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                expired_ms=expiry_ms,
                ip_whitelist="",
                status="VALID",
                checked_at="2026-09-01T00:00:00+00:00",
                last_error_code=None,
            ),
        )
    finally:
        await src_db.close()

    await hybrid._clone_real_accounts(cfg, src_path, run_path)

    run_db = Database(run_path)
    await run_db.connect()
    try:
        run_creds = SqliteCredentials(run_db, bytes.fromhex(key_hex))
        await run_creds.load()
        provider = BuilderAttributionProvider(
            accounts=AccountRepo(run_db),
            validations=AgentValidationRepo(run_db),
            credentials=run_creds,
            builder_address="0x" + "bb" * 20,
            builder_name="copytradeaster",
            max_fee_rate="0.0001",
        )
        decision = await provider.resolve("scale-001")
        assert decision.kind == AttributionKind.BUILDER_VALID
    finally:
        await run_db.close()


async def test_hybrid_follower_state_short_circuits_on_first_mismatch():
    hybrid = _load_script("hybrid_load_test")
    queried: list[str] = []

    class _Client:
        async def position_risk(self, aid: str, _symbol: str):
            queried.append(aid)
            return []

        async def open_orders(self, _aid: str, _symbol: str):
            return []

    class _Executor:
        async def wait_until_idle(self, _aid: str):
            return None

    client = _Client()
    app = SimpleNamespace(
        followers=[
            SimpleNamespace(account_id=f"f{i}", lock=asyncio.Lock(), client=client)
            for i in range(1, 31)
        ],
        executor=_Executor(),
        _ingest_queue=asyncio.Queue(),
    )
    matched = await hybrid._follower_state(app, want_open=True, want_protection=True)
    assert matched is False
    # Short-circuited on f1 instead of burning 30 follower queries.
    assert queried == ["f1"]


async def test_wait_follower_state_tracks_unmatched_and_uses_scoped_recovery(
    monkeypatch: pytest.MonkeyPatch,
):
    hybrid = _load_script("hybrid_load_test")
    monkeypatch.setattr(hybrid, "_observer_poll_interval", lambda _n: 0.01)

    position_calls: list[str] = []
    reconcile_scopes: list[object] = []

    class _Pos:
        def __init__(self, amt: Decimal) -> None:
            self.position_amt = amt

    class _Order:
        type = "STOP_MARKET"

    f2_ready = False

    class _Client:
        async def position_risk(self, aid: str, _symbol: str):
            position_calls.append(aid)
            if aid == "f1" or f2_ready:
                return [_Pos(Decimal("1"))]
            return []

        async def open_orders(self, aid: str, _symbol: str):
            if aid == "f1" or f2_ready:
                return [_Order()]
            return []

    class _Executor:
        async def wait_until_idle(self, _aid: str):
            return None

    class _Projector:
        state = SimpleNamespace()

        async def rebuild_full(self, _main, _aid: str):
            return None

    class _Reconciler:
        async def reconcile(self, _state, *, reason: str, snapshot_scope=None):
            nonlocal f2_ready
            del reason
            reconcile_scopes.append(snapshot_scope)
            f2_ready = True

    class _MainClient:
        async def position_risk(self, _aid: str, _symbol: str):
            return [_Pos(Decimal("1"))]

    client = _Client()
    app = SimpleNamespace(
        followers=[
            SimpleNamespace(account_id="f1", lock=asyncio.Lock(), client=client),
            SimpleNamespace(account_id="f2", lock=asyncio.Lock(), client=client),
        ],
        executor=_Executor(),
        projector=_Projector(),
        reconciler=_Reconciler(),
        _ingest_queue=asyncio.Queue(),
    )
    t = [0.0]

    async def _fast_sleep(_sec: float) -> None:
        t[0] += 9.0

    monkeypatch.setattr(hybrid, "time", SimpleNamespace(monotonic=lambda: t[0]))
    monkeypatch.setattr(hybrid.asyncio, "sleep", _fast_sleep)
    stats = {"authoritative_recoveries": 0}
    await hybrid._wait_follower_state_with_recovery(
        app,
        _MainClient(),
        want_open=True,
        want_protection=True,
        timeout=60.0,
        description="test-open",
        retry_stats=stats,
        symbol="SOLUSDT",
    )
    assert stats["authoritative_recoveries"] == 1
    assert reconcile_scopes == [{"SOLUSDT"}]
    # f1 matched on poll 1; poll 2 only re-checked f2 (still pending -> triggers recovery);
    # poll 3 re-checked only f2 (now matched) -> final full confirmation of f1 & f2.
    assert position_calls == ["f1", "f2", "f2", "f2", "f1", "f2"]


async def test_flatten_account_skips_second_open_orders_when_already_flat():
    hybrid = _load_script("hybrid_load_test")
    calls: list[str] = []

    class _FlatClient:
        async def open_orders(self, _aid: str):
            calls.append("open_orders")
            return []

        async def position_risk(self, _aid: str):
            calls.append("position_risk")
            return []

    await hybrid._flatten_account(_FlatClient(), "f1", "clean")
    assert calls == ["open_orders", "position_risk"]
