from __future__ import annotations

from decimal import Decimal as D

import pytest

from copytradeaster.cli.main import (
    _import_wallet,
    _init_db,
    _load_settings,
    _set_pause,
    _status,
    _telegram_user_set_blocked,
    build_close_plan,
    build_parser,
)
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    Side,
    TargetPosition,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo, TelegramUserRepo
from tests.support.factories import TEST_USER_ADDR
from tests.unit.cli.conftest import run_cli, wallet_block

WALLET = wallet_block("main test", "0x" + "AA" * 20, "0x" + "BB" * 20, "0x" + "a1" * 32)


def _prot(coid: str, price: int, *, reduce_only: bool = False) -> ProtectiveOrder:
    return ProtectiveOrder(
        coid, 1, "STOP_MARKET", Side.SELL, D(price), reduce_only, not reduce_only, "MARK_PRICE"
    )


def _pos(
    key: PositionKey,
    qty: str,
    entry: int = 65000,
    lev: int = 20,
    liq: int = 30000,
    *,
    stop: ProtectiveOrder | None = None,
    extra_stops: tuple[ProtectiveOrder, ...] = (),
) -> PositionState:
    return PositionState(key, D(qty), D(entry), lev, D(entry), D(liq), stop, None, extra_stops)


async def test_init_db_creates_schema(cli_env):
    _, db_path = cli_env
    assert await _init_db() == 0 and db_path.exists()
    async with Database(db_path) as db:
        rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        assert "execution_commands" in {r["name"] for r in rows}


async def test_status_reports_state(cli_env, capsys):
    _, db_path = cli_env
    await _init_db()
    async with Database(db_path) as db:
        await SettingsRepo(db).set_flag("degraded", "copyc1:x")
    assert await _status() == 0
    out = capsys.readouterr().out
    assert "degraded=copyc1:x" in out
    assert "account main" not in out or "role=" in out


async def test_status_does_not_trust_stale_ready_flag(cli_env, capsys):
    _, db_path = cli_env
    await _init_db()
    async with Database(db_path) as db:
        settings = SettingsRepo(db)
        await settings.set_flag("ready", "true")
        await settings.set_flag("heartbeat_at", "1")
    assert await _status() == 0
    out = capsys.readouterr().out
    assert "ready=false" in out and "runtime=stale" in out


async def test_pause_resume_flags(cli_env, capsys):
    await _init_db()
    assert await _set_pause(True) == 0 and await _set_pause(False) == 0
    out = capsys.readouterr().out
    assert "paused" in out and "resumed" in out


def test_parser_requires_command():
    with pytest.raises(SystemExit):
        build_parser().parse_args([])


def test_load_settings_from_env(cli_env):
    assert str(_load_settings().db_path) == str(cli_env[1])


def test_build_close_plan_cancels_then_closes():
    key = PositionKey("BTCUSDT")
    pos = _pos(key, "0.05", stop=_prot("ct-s", 64000, reduce_only=True))
    actual = AccountState("copyc1", D(100), {key: pos})
    plan = build_close_plan("copyc1", actual, [TargetPosition(key, D(0), None, None, 20)])
    assert [(a.kind, a.priority) for a in plan.actions] == [
        ("CANCEL_ORDER", 1),
        ("MARKET_CLOSE", 2),
    ]
    close = plan.actions[1]
    assert (close.payload["quantity"], close.payload["side"], close.payload["reduceOnly"]) == (
        "0.05",
        "SELL",
        "true",
    )


def test_build_close_plan_hedge_side():
    key = PositionKey("BTCUSDT", PosSide.SHORT)
    actual = AccountState("c", D(10), {key: _pos(key, "1", entry=150, lev=10, liq=200)})
    plan = build_close_plan("c", actual, [TargetPosition(key, D(0), None, None, 10)])
    assert (plan.actions[0].payload["side"], plan.actions[0].payload["positionSide"]) == (
        "BUY",
        "SHORT",
    )


def test_build_close_plan_cancels_orphan_and_extra_protections():
    key = PositionKey("BTCUSDT")
    pos = _pos(
        key, "0", entry=0, liq=0, stop=_prot("ct-new", 64000), extra_stops=(_prot("ct-old", 64500),)
    )
    actual = AccountState("c", D(0), {key: pos})
    plan = build_close_plan(
        "c", actual, [TargetPosition(key, D(0), None, None, 20)], operation_id="emg-1", revision=2
    )
    assert {a.payload["origClientOrderId"] for a in plan.actions} == {"ct-new", "ct-old"}
    assert plan.operation_id == "emg-1"
    assert all(action.revision == 2 for action in plan.actions)


async def test_import_wallet_end_to_end(cli_env, capsys):
    wallet = cli_env[0] / "wallet.txt"
    wallet.write_text(WALLET)
    assert await _import_wallet(wallet) == 0
    out = capsys.readouterr().out
    assert "role=master" in out and "a1a1" not in out
    assert await _import_wallet(wallet) == 0


def test_parser_telegram_user_commands() -> None:
    parser = build_parser()
    add = parser.parse_args(["telegram-user", "add", "123", "--chat-id", "456"])
    assert (add.command, add.telegram_user_action, add.user_id, add.chat_id) == (
        "telegram-user",
        "add",
        "123",
        "456",
    )
    assert parser.parse_args(["telegram-user", "list"]).telegram_user_action == "list"
    block = parser.parse_args(["telegram-user", "block", "123"])
    unblock = parser.parse_args(["telegram-user", "unblock", "123"])
    assert block.user_id == unblock.user_id == "123"


@pytest.mark.parametrize(
    ("user_id", "chat_id"),
    [("0", None), ("-1", None), ("not-an-int", None), ("123", "0"), ("123", "no")],
)
async def test_telegram_user_add_rejects_invalid_ids(cli_env, user_id, chat_id, capsys):
    extra = [] if chat_id is None else ["--chat-id", chat_id]
    assert await run_cli("telegram-user", "add", user_id, *extra) == 2
    assert "positive integer" in capsys.readouterr().err


async def test_telegram_user_rejects_invalid_boolean_and_unknown_block_target(cli_env, capsys):
    assert await _telegram_user_set_blocked("123", blocked="false") == 2
    assert "boolean" in capsys.readouterr().err
    assert await _telegram_user_set_blocked("123", blocked=True) == 2
    assert "not found" in capsys.readouterr().err


async def test_telegram_user_add_defaults_chat_and_is_idempotent(cli_env, capsys):
    _, db_path = cli_env
    assert await run_cli("telegram-user", "add", "123") == 0
    assert "added telegram user 123" in capsys.readouterr().out
    async with Database(db_path) as db:
        first = await TelegramUserRepo(db).get(123)
    assert first is not None and (first["chat_id"], first["role"], first["account_id"]) == (
        123,
        "USER",
        None,
    )

    assert await run_cli("telegram-user", "add", "123") == 0
    assert "already present telegram user 123" in capsys.readouterr().out
    async with Database(db_path) as db:
        second = await TelegramUserRepo(db).get(123)
    assert second is not None and dict(second)["created_at"] == dict(first)["created_at"]
    assert (second["chat_id"], second["role"], second["account_id"]) == (123, "USER", None)


async def test_telegram_user_add_preserves_existing_role_and_account(cli_env, capsys):
    _, db_path = cli_env
    await _init_db()
    async with Database(db_path) as db:
        await AccountRepo(db).upsert("copyc1", "follower", "copyc1", TEST_USER_ADDR)
        users = TelegramUserRepo(db)
        await users.upsert(700, 7_700, role="ADMIN")
        await users.upsert(701, 7_701, account_id="copyc1")
        await users.set_notifications_enabled(701, False)
        before = await users.get(701)

    assert await run_cli("telegram-user", "add", "700") == 0
    assert await run_cli("telegram-user", "add", "701") == 0
    capsys.readouterr()

    async with Database(db_path) as db:
        users = TelegramUserRepo(db)
        after_admin, after_user = await users.get(700), await users.get(701)
    assert before is not None and after_user is not None and after_admin is not None
    assert after_admin["role"] == "ADMIN"
    assert (after_user["account_id"], after_user["chat_id"]) == ("copyc1", 7_701)
    assert after_user["notifications_enabled"] == before["notifications_enabled"] == 0
    assert after_user["blocked_at"] == before["blocked_at"]


async def test_telegram_user_list_is_safe_and_block_unblock_is_idempotent(cli_env, capsys):
    _, db_path = cli_env
    await _init_db()
    assert await run_cli("telegram-user", "add", "900") == 0
    capsys.readouterr()
    assert await run_cli("telegram-user", "block", "900") == 0
    assert await run_cli("telegram-user", "block", "900") == 0
    assert await run_cli("telegram-user", "list") == 0
    output = capsys.readouterr().out
    for expected in (
        "user_id=900",
        "chat_id=900",
        "role=USER",
        "account=-",
        "access=off",
        "notifications=off",
        "blocked=yes",
    ):
        assert expected in output
    assert "private-key-value" not in output and "0xsecret" not in output

    assert await run_cli("telegram-user", "unblock", "900") == 0
    assert await run_cli("telegram-user", "unblock", "900") == 0
    capsys.readouterr()
    async with Database(db_path) as db:
        row = await TelegramUserRepo(db).get(900)
    assert row is not None
    assert (row["access_enabled"], row["notifications_enabled"], row["blocked_at"]) == (1, 1, None)
