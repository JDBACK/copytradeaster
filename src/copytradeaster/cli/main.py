"""CLI: init-db, import-wallet, approve-builder, run-bot, status, reconcile,
pause/resume, emergency-close-all, prove-builder-fee, backfill-income."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from copytradeaster.application.control import EmergencyController, EmergencyReport
from copytradeaster.application.control import build_close_plan as _build_close_plan
from copytradeaster.cli.telegram_users import (
    telegram_user_add,
    telegram_user_list,
    telegram_user_set_blocked,
)
from copytradeaster.cli.wallet import approve_builder, import_wallet, parse_wallet_file
from copytradeaster.config import Settings
from copytradeaster.storage.database import Database
from copytradeaster.storage.history import HistoryScope
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo

CommandHandler = Callable[[argparse.Namespace], Awaitable[int]]


def _disable_core_dumps() -> None:
    """Best-effort RLIMIT_CORE=0 hardening so process crashes never dump secrets."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copytradeaster",
        description="AsterDex V3 copy-trade bot: core engine and Telegram runtime",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create/migrate the SQLite database")

    p_telegram_user = sub.add_parser(
        "telegram-user", help="bootstrap the closed Telegram user allowlist"
    )
    telegram_user_sub = p_telegram_user.add_subparsers(dest="telegram_user_action", required=True)
    p_telegram_add = telegram_user_sub.add_parser(
        "add", help="add a USER by numeric Telegram user ID"
    )
    p_telegram_add.add_argument("user_id", help="positive numeric Telegram user ID")
    p_telegram_add.add_argument(
        "--chat-id",
        default=None,
        help="private chat ID (defaults to the Telegram user ID)",
    )
    telegram_user_sub.add_parser("list", help="list safe Telegram allowlist fields")
    for action, help_text in (
        ("block", "revoke Telegram access and notifications for one user"),
        ("unblock", "restore Telegram access and notifications for one user"),
    ):
        p_action = telegram_user_sub.add_parser(action, help=help_text)
        p_action.add_argument("user_id", help="positive numeric Telegram user ID")

    p_import = sub.add_parser("import-wallet", help="import wallet.txt blocks")
    p_import.add_argument("file", type=Path)
    p_import.add_argument("--wipe", action="store_true", help="replace credentials and address")

    p_approve = sub.add_parser("approve-builder", help="approveAgent+approveBuilder run")
    p_approve.add_argument("--accounts", default="all", help="all or comma-separated IDs")
    p_approve.add_argument("--max-fee-rate", default=None)

    sub.add_parser("run", help="run the core engine until Ctrl+C")
    sub.add_parser("run-bot", help="run the Stage 2 Telegram runtime until Ctrl+C")
    sub.add_parser("status", help="show engine status")
    p_reconcile = sub.add_parser("reconcile", help="force reconciliation sweep")
    p_reconcile.add_argument("--account", default=None)

    sub.add_parser("pause", help="block new entries on all followers")
    sub.add_parser("resume", help="allow new entries again")
    p_close = sub.add_parser("emergency-close-all", help="flatten every follower")
    p_close.add_argument("--yes", action="store_true", required=True)
    p_fee = sub.add_parser(
        "prove-builder-fee",
        help="measure the Builder fee source on a signed testnet account and stamp the policy",
    )
    p_fee.add_argument("--account", required=True, help="follower account id or label")
    p_fee.add_argument("--symbol", default="BTCUSDT")
    p_fee.add_argument("--quantity", default="0.001")
    p_fee.add_argument("--yes", action="store_true", required=True)
    p_backfill = sub.add_parser(
        "backfill-income",
        help="import income (commissions/funding) older than the live 7-day window",
    )
    p_backfill.add_argument("--account", required=True, help="follower account id or label")
    p_backfill.add_argument(
        "--days", type=int, default=30, help="how many days back from the live window to import"
    )
    return parser


def main() -> int:
    _disable_core_dumps()
    parser = build_parser()
    args = parser.parse_args()
    try:
        return asyncio.run(_dispatch(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1


async def _dispatch(args: argparse.Namespace) -> int:
    handler = COMMAND_DISPATCH.get(args.command)
    if handler is None:
        print(f"unknown command {args.command}", file=sys.stderr)
        return 2
    return await handler(args)


def _load_settings() -> Settings:
    return Settings()


async def _init_db() -> int:
    cfg = _load_settings()
    async with Database(cfg.db_path) as db:
        applied = await db.migrate()
    print(f"database ready at {cfg.db_path} (migrations applied: {applied})")
    return 0


async def _telegram_user_add(user_id: object, chat_id: object | None = None) -> int:
    return await telegram_user_add(user_id, chat_id, load_settings=_load_settings)


async def _telegram_user_list() -> int:
    return await telegram_user_list(load_settings=_load_settings)


async def _telegram_user_set_blocked(user_id: object, *, blocked: bool) -> int:
    return await telegram_user_set_blocked(user_id, blocked=blocked, load_settings=_load_settings)


async def _dispatch_telegram_user(args: argparse.Namespace) -> int:
    action = args.telegram_user_action
    if action == "add":
        return await _telegram_user_add(args.user_id, args.chat_id)
    if action == "list":
        return await _telegram_user_list()
    if action == "block":
        return await _telegram_user_set_blocked(args.user_id, blocked=True)
    if action == "unblock":
        return await _telegram_user_set_blocked(args.user_id, blocked=False)
    print("error: unknown telegram-user action", file=sys.stderr)
    return 2


async def _import_wallet(path: Path, wipe: bool = False) -> int:
    return await import_wallet(path, wipe=wipe, load_settings=_load_settings)


async def _approve_builder(accounts: str, max_fee_rate: str | None) -> int:
    return await approve_builder(accounts, max_fee_rate, load_settings=_load_settings)


async def _run() -> int:
    from copytradeaster.app import App

    app = App(_load_settings())
    await app.run_until_stopped()
    return 0


async def _run_bot() -> int:
    """Run the bounded Stage 2 process; Bot API access starts inside polling."""
    from copytradeaster.application.engine import build_stage2_process

    process = build_stage2_process(_load_settings())
    await process.run()
    return 0


async def _status() -> int:
    cfg = _load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        settings = SettingsRepo(db)
        stored_ready = await settings.get_flag("ready")
        heartbeat_raw = await settings.get_flag("heartbeat_at")
        heartbeat_at = int(heartbeat_raw) if heartbeat_raw and heartbeat_raw.isdigit() else 0
        heartbeat_age_ms = max(int(time.time() * 1000) - heartbeat_at, 0)
        stale_after_ms = max(2 * cfg.reconcile_interval_s, 30) * 1000
        fresh = heartbeat_at > 0 and heartbeat_age_ms <= stale_after_ms
        ready = stored_ready == "true" and fresh
        runtime_state = "ready" if ready else ("stale" if stored_ready == "true" else "stopped")
        degraded_active = await settings.get_flag("degraded_active")
        degraded_reason = await settings.get_flag("degraded_reason")
        paused = await settings.get_flag("allow_new_entries")
        print(
            f"ready={'true' if ready else 'false'} runtime={runtime_state} "
            f"heartbeat_age_ms={heartbeat_age_ms if heartbeat_at else '-'} "
            f"degraded={degraded_reason if degraded_active == 'true' else '-'} "
            f"allow_new_entries={paused if paused is not None else 'true'}"
        )
        trades = await db.fetchall(
            "SELECT * FROM copy_trades WHERE status='OPEN' ORDER BY trade_id"
        )
        for t in trades:
            print(f"trade #{t['trade_id']} {t['symbol']} {t['pos_side']} opened {t['opened_at']}")
        commands = await db.fetchall(
            "SELECT * FROM execution_commands ORDER BY updated_at DESC LIMIT 10"
        )
        for c in commands:
            print(
                f"cmd {c['command_key']} {c['kind']} {c['status']} "
                f"attempts={c['attempts']} {c['last_error'] or ''}"
            )
        accounts = await db.fetchall("SELECT id, role, label, enabled FROM accounts ORDER BY id")
        for a in accounts:
            print(f"account {a['id']} role={a['role']} enabled={a['enabled']}")
    return 0


async def _load_app_followers(app: Any) -> None:
    accounts = await app.db.fetchall(
        "SELECT * FROM accounts WHERE role='follower' AND enabled=1 ORDER BY id"
    )
    for row in accounts:
        await app.follower_registry.publish_new(app.runtime_for_row(row))


async def _reconcile(account: str | None) -> int:
    from copytradeaster.app import App

    cfg = _load_settings()
    if cfg.master_source == "signal_bridge":
        print(
            "refusing: CLI reconcile is unavailable when CT_MASTER_SOURCE=signal_bridge "
            "(no Aster 'main' master wallet; live reconciliation runs inside run-bot).",
            file=sys.stderr,
        )
        return 2
    app = App(cfg)
    try:
        await app.db.connect()
        await app.db.migrate()
        await app.credentials.load()
        await _load_app_followers(app)
        exchange = await app.master_client.exchange_info(force=True)
        app._filters_cache = exchange.tradable_filters()
        await app.projector.rebuild_full(app.master_client, "main")
        ids = [account] if account else None
        report = await app.reconciler.reconcile(app.projector.state, account_ids=ids, reason="cli")
        for aid, created in report.per_account.items():
            print(f"{aid}: commands created: {created}")
    finally:
        await app.stop()
    return 0


async def _backfill_income(account: str, days: int) -> int:
    """One resumable pass over income windows the live worker never reaches."""
    from copytradeaster.app import App
    from copytradeaster.history.backfill import backfill_income
    from copytradeaster.history.reader import HistoryReader

    if not 1 <= days <= 365:
        print("refusing: --days must be between 1 and 365", file=sys.stderr)
        return 2
    app = App(_load_settings())
    try:
        await app.db.connect()
        await app.db.migrate()
        await app.credentials.load()
        row = await app.db.fetchone(
            "SELECT id, role FROM accounts WHERE id=? OR label=?", (account, account)
        )
        if row is None or str(row["role"]) != "follower":
            print(f"unknown follower account {account!r}", file=sys.stderr)
            return 2
        account_id = str(row["id"])
        scope = HistoryScope(account_id, app.cfg.network_profile.name.lower())
        now_ms = int(time.time() * 1000)
        await _load_app_followers(app)
        reader = HistoryReader(app._client_for(account_id))
        report = await backfill_income(
            reader,
            app.history,
            scope,
            start_ms=now_ms - (7 + days) * 86_400_000,
            end_ms=now_ms,
            now_ms=now_ms,
        )
        for step in report.steps:
            print(
                f"income window {step.start_ms}-{step.end_ms} rows={step.rows} "
                f"requests={step.requests} complete={step.complete}"
            )
        print(
            f"covered {report.covered_from_ms}-{report.covered_to_ms} rows={report.rows} "
            f"requests={report.requests} stopped_at={report.stopped_at_ms} "
            f"reason={report.reason}"
        )
        return 0 if report.stopped_at_ms is None else 1
    finally:
        await app.stop()


async def _prove_builder_fee(account: str, symbol: str, quantity: str) -> int:
    """Measure the Builder fee on a signed testnet account; stamp it only on proof."""
    from copytradeaster.app import App
    from copytradeaster.history.builder_fee_proof import (
        BuilderFeeProofError,
        measure_builder_fee_policy,
        policy_stamp,
    )

    cfg = _load_settings()
    if not cfg.is_testnet:
        print("refusing: builder-fee proof is a testnet measurement", file=sys.stderr)
        return 2
    builder_address = str(cfg.builder_address or "").strip()
    if not builder_address.startswith("0x"):
        print("refusing: CT_BUILDER_ADDRESS is not configured", file=sys.stderr)
        return 2
    app = App(cfg)
    try:
        await app.db.connect()
        await app.db.migrate()
        await app.credentials.load()
        row = await app.db.fetchone(
            "SELECT id, label, identity_source FROM accounts WHERE id=? OR label=?",
            (account, account),
        )
        if row is None:
            print(f"unknown account {account!r}", file=sys.stderr)
            return 2
        account_id = str(row["id"])
        if str(row["identity_source"] or "") != "builder":
            print(
                f"account {account_id} is not a Builder account; nothing to measure",
                file=sys.stderr,
            )
            return 2
        client = app._client_for(account_id)
        builders = await client.builder(account_id)
        if not any(
            str(entry.builder_address or "").casefold() == builder_address.casefold()
            for entry in builders
        ):
            print(
                f"account {account_id} has not approved builder {builder_address[:10]}…",
                file=sys.stderr,
            )
            return 2
        hedge = await client.get_position_mode(account_id)
        try:
            proof = await measure_builder_fee_policy(
                client=client,
                account_id=account_id,
                symbol=symbol,
                quantity=Decimal(quantity),
                builder_address=builder_address,
                fee_rate=Decimal(cfg.max_fee_rate),
                hedge=hedge,
            )
        except BuilderFeeProofError as exc:
            print(f"measurement failed: {exc}", file=sys.stderr)
            return 1
        print(
            f"policy={proof.policy} attributed={proof.attributed_rate} "
            f"control={proof.control_rate} feeRate={proof.fee_rate} "
            f"fills={proof.attributed_fills}/{proof.control_fills} "
            f"income={','.join(proof.income_types)}"
        )
        print(f"detail: {proof.detail}")
        if proof.policy != "included_in_commission" or not proof.matches_fee_rate:
            print("policy not stamped: the measurement did not prove the expected delta")
            return 1
        stamp = policy_stamp(proof, app.cfg.network_profile.name.lower())
        await AccountRepo(app.db).set_builder_fee_policy(account_id, stamp)
        print(f"stamped account_id={account_id} policy={stamp}")
        return 0
    finally:
        await app.stop()


async def _set_pause(paused: bool) -> int:
    cfg = _load_settings()
    async with Database(cfg.db_path) as db:
        await db.migrate()
        settings = SettingsRepo(db)
        await settings.set_flag("allow_new_entries", "false" if paused else "true")
        if not paused:
            await settings.set_flag("emergency_active", "false")
    print("paused" if paused else "resumed")
    return 0


async def _emergency_close_all() -> int:
    from copytradeaster.app import App
    from copytradeaster.application.adapters import AppEmergencyStateAdapter

    app = App(_load_settings())
    try:
        await app.db.connect()
        await app.db.migrate()
        await app.credentials.load()
        await _load_app_followers(app)
        exchange = await app.master_client.exchange_info(force=True)
        app._filters_cache = exchange.tradable_filters()
        controller = EmergencyController(
            lifecycle_factory=app.follower_lifecycle,
            executor=app.executor,
            state=AppEmergencyStateAdapter(app),
        )
        report = await controller.emergency_global(
            follower.account_id for follower in app.followers
        )
        _print_emergency_report(report)
        return 0 if report.success else 1
    finally:
        await app.stop()


def build_close_plan(*args: Any, **kwargs: Any) -> Any:
    """Compatibility export; implementation lives in application.control."""
    return _build_close_plan(*args, **kwargs)


def _print_emergency_report(report: EmergencyReport) -> None:
    for account in report.accounts:
        status = "flat" if account.success else f"failed:{account.failure.value}"
        print(
            f"[{account.account_id}] emergency {status}; "
            f"passes={account.passes} flat_proofs={account.flat_proofs}"
        )
    if report.success:
        print(
            f"emergency operation {report.operation_id}: flat verified twice; entries remain paused"
        )
    else:
        print(f"emergency operation {report.operation_id}: FAILED; entries remain paused")


async def _cmd_init_db(_args: argparse.Namespace) -> int:
    return await _init_db()


async def _cmd_import_wallet(args: argparse.Namespace) -> int:
    return await _import_wallet(args.file, wipe=args.wipe)


async def _cmd_approve_builder(args: argparse.Namespace) -> int:
    return await _approve_builder(args.accounts, args.max_fee_rate)


async def _cmd_run(_args: argparse.Namespace) -> int:
    return await _run()


async def _cmd_run_bot(_args: argparse.Namespace) -> int:
    return await _run_bot()


async def _cmd_status(_args: argparse.Namespace) -> int:
    return await _status()


async def _cmd_reconcile(args: argparse.Namespace) -> int:
    return await _reconcile(args.account)


async def _cmd_pause(_args: argparse.Namespace) -> int:
    return await _set_pause(True)


async def _cmd_resume(_args: argparse.Namespace) -> int:
    return await _set_pause(False)


async def _cmd_emergency_close_all(args: argparse.Namespace) -> int:
    if not args.yes:
        print("refusing without --yes", file=sys.stderr)
        return 2
    return await _emergency_close_all()


async def _cmd_backfill_income(args: argparse.Namespace) -> int:
    return await _backfill_income(args.account, args.days)


async def _cmd_prove_builder_fee(args: argparse.Namespace) -> int:
    if not args.yes:
        print("refusing without --yes", file=sys.stderr)
        return 2
    return await _prove_builder_fee(args.account, args.symbol, args.quantity)


COMMAND_DISPATCH: dict[str, CommandHandler] = {
    "init-db": _cmd_init_db,
    "telegram-user": _dispatch_telegram_user,
    "import-wallet": _cmd_import_wallet,
    "approve-builder": _cmd_approve_builder,
    "run": _cmd_run,
    "run-bot": _cmd_run_bot,
    "status": _cmd_status,
    "reconcile": _cmd_reconcile,
    "pause": _cmd_pause,
    "resume": _cmd_resume,
    "emergency-close-all": _cmd_emergency_close_all,
    "backfill-income": _cmd_backfill_income,
    "prove-builder-fee": _cmd_prove_builder_fee,
}

__all__ = [
    "COMMAND_DISPATCH",
    "build_close_plan",
    "build_parser",
    "main",
    "parse_wallet_file",
]


if __name__ == "__main__":
    raise SystemExit(main())
