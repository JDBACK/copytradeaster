from __future__ import annotations

from pathlib import Path

import pytest

from copytradeaster.cli.main import _dispatch, build_parser
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.storage.database import Database
from tests.support.factories import TEST_KEY, TEST_SIGNER_B, TEST_USER_ADDR

TESTNET_BASE = "https://fapi.asterdex-testnet.com"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    db_path = tmp_path / "cli.sqlite3"
    monkeypatch.setenv("CT_DB_PATH", str(db_path))
    monkeypatch.setenv("CT_ENCRYPTION_KEY", "ab" * 32)
    monkeypatch.setenv("CT_REST_BASE_URL", TESTNET_BASE)
    return tmp_path, db_path


async def run_cli(*argv: str) -> int:
    return await _dispatch(build_parser().parse_args(list(argv)))


def wallet_block(
    label: str, user: str, signer: str, key: str, *, main_key: str | None = None
) -> str:
    lines = [label, f"evm adress: {user}", f"api wallet adress: {signer}", f"privte key: {key}"]
    if main_key is not None:
        lines.append(f"main privte key: {main_key}")
    return "\n\n".join(lines) + "\n"


async def seed_cli_accounts(db_path: Path, *, follower_main_key: str | None = None) -> None:
    async with Database(db_path) as db:
        await db.migrate()
        creds = SqliteCredentials(db, bytes.fromhex("ab" * 32))
        await creds.import_identity(
            "main", TEST_SIGNER_B, "0x" + "11" * 32, "master", "main test", "0x" + "55" * 32
        )
        await creds.import_identity(
            "copyc1", TEST_USER_ADDR, TEST_KEY, "follower", "copyc1", follower_main_key
        )
