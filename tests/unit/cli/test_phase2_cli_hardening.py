from __future__ import annotations

import resource
from pathlib import Path
from types import SimpleNamespace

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
from copytradeaster.storage.repositories import AccountRepo, AgentValidationRepo, CredentialRepo
from tests.support.factories import TEST_KEY, TEST_USER_ADDR, make_agent_validation
from tests.unit.cli.conftest import run_cli, wallet_block


def test_sec18_disable_core_dumps_and_dead_code_removed(monkeypatch) -> None:
    recorded: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(resource, "setrlimit", lambda res, lim: recorded.append((res, lim)))
    cli_main._disable_core_dumps()
    assert recorded == [(resource.RLIMIT_CORE, (0, 0))]
    assert not hasattr(cli_main, "_CliEmergencyState")
    assert not hasattr(cli_main, "_domain_imports")
    assert len(cli_main.COMMAND_DISPATCH) == 13


def test_sec12_fee_rate_cap_and_safe_cli_summaries() -> None:
    assert validate_max_fee_rate("0.0001") == "0.0001"
    assert validate_max_fee_rate("0.001") == "0.001"
    for bad in ("0", "-0.0001", "0.0011", "0.01", "NaN", "Infinity", "abc", ""):
        with pytest.raises(ValueError):
            validate_max_fee_rate(bad)

    summary_ok = summarize_management_response({"code": 200, "signature": "0xsecret", "msg": "ok"})
    assert summary_ok == "code=200" and "0xsecret" not in summary_ok
    summary_err = summarize_management_response({"code": -1022, "msg": "Signature 0xdeadbeef"})
    assert summary_err == "code=-1022" and "0xdeadbeef" not in summary_err
    assert summarize_management_response({"status": "accepted"}) == "status=accepted"
    assert summarize_management_response({"signature": "0xsecret"}) == "status=ok"

    err_line = summarize_cli_error(RuntimeError("raw secret_key=0xabc123 https://host/ws/tok"))
    assert err_line == "RuntimeError" and "0xabc123" not in err_line and "tok" not in err_line


async def test_sec12_approve_builder_rejects_excessive_fee_before_network(
    cli_env, monkeypatch
) -> None:
    monkeypatch.setenv("CT_BUILDER_ADDRESS", TEST_USER_ADDR)
    monkeypatch.setenv("CT_BUILDER_NAME", "copytradeaster")
    monkeypatch.setenv("CT_DRY_RUN", "true")
    await cli_main._init_db()
    with pytest.raises(ValueError, match="0.001"):
        await run_cli("approve-builder", "--max-fee-rate", "0.01", "--accounts", "all")


async def test_sec03_prove_builder_fee_uses_is_testnet_not_url_substring(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    fake_cfg = SimpleNamespace(is_testnet=False, db_path=tmp_path / "m.sqlite3")
    monkeypatch.setattr(cli_main, "_load_settings", lambda: fake_cfg)
    assert await run_cli("prove-builder-fee", "--account", "f1", "--yes") == 2
    assert "testnet" in capsys.readouterr().err.lower()


async def test_b4_import_wallet_wipe_clears_validations_replaces_address_and_resets_history(
    cli_env, monkeypatch, capsys
) -> None:
    tmp_path, db_path = cli_env
    monkeypatch.setenv("CT_DRY_RUN", "true")
    await cli_main._init_db()
    old_addr, new_addr = "0x" + "11" * 20, "0x" + "22" * 20

    async with Database(db_path) as db:
        accounts = AccountRepo(db)
        await accounts.upsert("copyc1", "follower", "copyc1", old_addr)
        await accounts.set_builder_snapshot(
            "copyc1",
            builder_address=TEST_USER_ADDR,
            builder_name="copytradeaster",
            builder_max_fee_rate="0.0001",
            builder_agent_expires_at_ms=2_000_000_000_000,
            builder_verified_at="2026-09-01T00:00:00+00:00",
        )
        await CredentialRepo(db).put_encrypted("copyc1", b"old-blob")
        await AgentValidationRepo(db).upsert(
            "copyc1",
            validation=make_agent_validation(
                signer="0x" + "44" * 20,
                expired_ms=2_000_000_000_000,
                ip_whitelist="",
                checked_at="2026-09-01T00:00:00+00:00",
            ),
        )
        w = Window(1000, 2000)
        await HistoryRepository(db).commit_fills(
            HistoryScope("copyc1", "testnet"),
            "SOLUSDT",
            w,
            WindowRead((), (w,), (), (), 1),
            checked_at=2000,
        )

    wallet_file = tmp_path / "wallet_new.txt"
    wallet_file.write_text(
        wallet_block("copyc1", new_addr, "0x" + "55" * 20, TEST_KEY), encoding="utf-8"
    )
    assert await run_cli("import-wallet", str(wallet_file), "--wipe") == 0
    capsys.readouterr()

    async with Database(db_path) as db:
        acc = await AccountRepo(db).get("copyc1")
        assert acc is not None
        assert str(acc["user_address"]).lower() == new_addr.lower()
        assert acc["builder_address"] is None and acc["builder_verified_at"] is None
        assert await AgentValidationRepo(db).get("copyc1") is None
        assert not await HistoryRepository(db).coverage_complete(HistoryScope("copyc1", "testnet"))
        assert await CredentialRepo(db).get("copyc1") is not None
