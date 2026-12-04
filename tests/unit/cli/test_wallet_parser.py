from __future__ import annotations

from pathlib import Path

from copytradeaster.cli.main import parse_wallet_file
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AccountRepo
from tests.unit.cli.conftest import wallet_block

WALLET_FIXTURE = (
    wallet_block(
        "main test",
        "0xAAAA1111aaaa2222bbbb3333cccc4444dddd5555",
        "0x66667777eeee8888ffff00001111222233334444",
        "0x" + "aa" * 32,
    )
    + "\n"
    + wallet_block(
        "copyc1",
        "0xBBBB1111aaaa2222bbbb3333cccc4444dddd5555",
        "0x66668888eeee8888ffff00001111222233334444",
        "0x" + "bb" * 32,
        main_key="0x" + "cc" * 32,
    )
)


def test_parse_five_blocks_with_typo(tmp_path: Path):
    p = tmp_path / "wallet.txt"
    p.write_text(WALLET_FIXTURE + "\n" + wallet_block("copyc2", "0xC", "0xD", "0xdd"))
    blocks = parse_wallet_file(p)
    assert len(blocks) == 3
    main = blocks[0]
    assert main["label"] == "main test"
    assert main["user"] == "0xAAAA1111aaaa2222bbbb3333cccc4444dddd5555"
    assert main["signer_address"] == "0x66667777eeee8888ffff00001111222233334444"
    assert main["signer_key"].startswith("0xaaa")
    assert "main_key" not in main
    assert blocks[1]["label"] == "copyc1"
    assert blocks[1]["main_key"].startswith("0xccc")


def test_role_detection_main_prefix():
    assert "main test".lower().startswith("main")
    assert not "copyc1".lower().startswith("main")


async def test_import_wallet_roundtrip(tmp_path: Path, db: Database):
    p = tmp_path / "wallet.txt"
    p.write_text(WALLET_FIXTURE)
    blocks = parse_wallet_file(p)
    creds = SqliteCredentials(db, bytes(range(32)))

    async def import_once() -> None:
        for block in blocks:
            label = block["label"]
            role = "master" if label.lower().startswith("main") else "follower"
            await creds.import_identity(
                account_id="main" if role == "master" else label,
                user=block["user"],
                signer_private_key_hex=block["signer_key"],
                role=role,
                label=label,
                main_private_key_hex=block.get("main_key"),
            )

    await import_once()
    assert len(await AccountRepo(db).get_all()) == len(blocks) == 2
    first_count = len(creds.account_ids())
    await import_once()
    assert len(creds.account_ids()) == first_count
    assert len(await AccountRepo(db).get_all()) == len(blocks)
