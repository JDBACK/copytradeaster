"""Phase 2 Track 2 regression tests for CLI hardening (B4, SEC-02/03/12/18, dispatch)."""

from __future__ import annotations

import resource
from pathlib import Path

import pytest

from copytradeaster.cli import main as cli_main
from copytradeaster.cli.wallet import (
    summarize_cli_error,
    summarize_management_response,
    validate_max_fee_rate,
)
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidation,
    AgentValidationRepo,
    CredentialRepo,
)


def test_sec18_disable_core_dumps_and_dead_code_removed(monkeypatch) -> None:
    """SEC-18 + cleanup: RLIMIT_CORE set to (0, 0); dead CLI classes/helpers deleted."""
    recorded: list[tuple[int, tuple[int, int]]] = []

    def fake_setrlimit(res: int, limits: tuple[int, int]) -> None:
        recorded.append((res, limits))

    monkeypatch.setattr(resource, "setrlimit", fake_setrlimit)
    cli_main._disable_core_dumps()
    assert recorded == [(resource.RLIMIT_CORE, (0, 0))]

    assert not hasattr(cli_main, "_CliEmergencyState")
    assert not hasattr(cli_main, "_domain_imports")
    assert len(cli_main.COMMAND_DISPATCH) == 13


def test_sec12_fee_rate_cap_and_safe_cli_summaries() -> None:
    """SEC-12: validate_max_fee_rate enforces (0, 0.001]; summaries omit raw payloads/secrets."""
    assert validate_max_fee_rate("0.0001") == "0.0001"
    assert validate_max_fee_rate("0.001") == "0.001"
    for bad in ("0", "-0.0001", "0.0011", "0.01", "NaN", "Infinity", "abc", ""):
        with pytest.raises(ValueError):
            validate_max_fee_rate(bad)

    summary_ok = summarize_management_response({"code": 200, "signature": "0xsecret", "msg": "ok"})
    assert summary_ok == "code=200"
    assert "0xsecret" not in summary_ok

    summary_err = summarize_management_response({"code": -1022, "msg": "Signature 0xdeadbeef"})
    assert summary_err == "code=-1022"
    assert "0xdeadbeef" not in summary_err

    assert summarize_management_response({"status": "accepted"}) == "status=accepted"
    assert summarize_management_response({"signature": "0xsecret"}) == "status=ok"

    err_line = summarize_cli_error(RuntimeError("raw secret_key=0xabc123 https://host/ws/tok"))
    assert err_line == "RuntimeError"
    assert "0xabc123" not in err_line and "tok" not in err_line


async def test_sec12_approve_builder_rejects_excessive_fee_before_network(
    tmp_path: Path, monkeypatch
) -> None:
    """SEC-12: approve-builder fails closed on --max-fee-rate > 0.001 before any exchange call."""
    monkeypatch.setenv("CT_DB_PATH", str(tmp_path / "cli.sqlite3"))
    monkeypatch.setenv("CT_ENCRYPTION_KEY", "11" * 32)
    monkeypatch.setenv("CT_BUILDER_ADDRESS", "0x" + "aa" * 20)
    monkeypatch.setenv("CT_BUILDER_NAME", "copytradeaster")
    monkeypatch.setenv("CT_DRY_RUN", "true")

    await cli_main._init_db()
    with pytest.raises(ValueError, match="0.001"):
        await cli_main._dispatch(
            cli_main.build_parser().parse_args(
                ["approve-builder", "--max-fee-rate", "0.01", "--accounts", "all"]
            )
        )


async def test_sec03_prove_builder_fee_uses_is_testnet_not_url_substring(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """SEC-03: prove-builder-fee checks cfg.is_testnet instead of URL substring matching."""
    from types import SimpleNamespace

    fake_cfg = SimpleNamespace(is_testnet=False, db_path=tmp_path / "m.sqlite3")
    monkeypatch.setattr(cli_main, "_load_settings", lambda: fake_cfg)
    rc = await cli_main._dispatch(
        cli_main.build_parser().parse_args(["prove-builder-fee", "--account", "f1", "--yes"])
    )
    assert rc == 2
    assert "testnet" in capsys.readouterr().err.lower()


async def test_b4_import_wallet_wipe_clears_validations_replaces_address_and_resets_history(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """B4 + B1: --wipe clears validations, replaces user_address, and resets history."""
    db_path = tmp_path / "wipe.sqlite3"
    monkeypatch.setenv("CT_DB_PATH", str(db_path))
    monkeypatch.setenv("CT_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.setenv("CT_DRY_RUN", "true")
    await cli_main._init_db()

    old_addr = "0x1111111111111111111111111111111111111111"
    new_addr = "0x2222222222222222222222222222222222222222"
    new_key = "0x" + "33" * 32

    async with Database(db_path) as db:
        await AccountRepo(db).upsert("copyc1", "follower", "copyc1", old_addr)
        await AccountRepo(db).set_builder_snapshot(
            "copyc1",
            builder_address="0x" + "aa" * 20,
            builder_name="copytradeaster",
            builder_max_fee_rate="0.0001",
            builder_agent_expires_at_ms=2_000_000_000_000,
            builder_verified_at="2026-09-01T00:00:00+00:00",
        )
        await CredentialRepo(db).put_encrypted("copyc1", b"old-blob")
        await AgentValidationRepo(db).upsert(
            "copyc1",
            validation=AgentValidation(
                signer_address="0x" + "44" * 20,
                can_read=True,
                can_perp_trade=True,
                can_withdraw=False,
                expired_ms=2_000_000_000_000,
                ip_whitelist="",
                status="VALID",
                checked_at="2026-09-01T00:00:00+00:00",
            ),
        )
        scope = HistoryScope("copyc1", "testnet")
        w = Window(1000, 2000)
        await HistoryRepository(db).commit_fills(
            scope, "SOLUSDT", w, WindowRead((), (w,), (), (), 1), checked_at=2000
        )

    wallet_file = tmp_path / "wallet_new.txt"
    wallet_file.write_text(
        f"copyc1\n\nevm adress: {new_addr}\n\napi wallet adress: 0x"
        + "55" * 20
        + f"\n\nprivte key: {new_key}\n",
        encoding="utf-8",
    )

    rc = await cli_main._dispatch(
        cli_main.build_parser().parse_args(["import-wallet", str(wallet_file), "--wipe"])
    )
    assert rc == 0
    capsys.readouterr()

    async with Database(db_path) as db:
        acc = await AccountRepo(db).get("copyc1")
        assert acc is not None
        assert str(acc["user_address"]).lower() == new_addr.lower()
        assert acc["builder_address"] is None
        assert acc["builder_verified_at"] is None
        assert await AgentValidationRepo(db).get("copyc1") is None
        assert (
            await HistoryRepository(db).coverage_complete(HistoryScope("copyc1", "testnet"))
            is False
        )
        assert await CredentialRepo(db).get("copyc1") is not None
